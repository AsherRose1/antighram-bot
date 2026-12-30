"""
Auth, rate-limit, security-header, and API tests for the Telegram Mini App.
"""

import asyncio
import hashlib
import hmac
import json
import os
from pathlib import Path
import stat
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace
from urllib.parse import urlencode

from aiohttp.test_utils import TestClient, TestServer

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456789:TEST_TOKEN_NOT_REAL_123456789012345")
os.environ.setdefault("TELEGRAM_ALLOWED_CHAT_IDS", "424242")

from agy_bot import session as session_mod
from agy_bot.config import redact_secrets
from agy_bot.webapp import server as server_mod
from agy_bot.webapp.auth import (
    MAX_INIT_DATA_BYTES,
    DeleteNonceStore,
    extract_tma_header,
    validate_init_data,
)
from agy_bot.webapp.ratelimit import RateLimiter, resolve_client_ip
from agy_bot.webapp.server import (
    CSP_POLICY,
    DashboardServer,
    QuotaCache,
    validate_bind_host,
)

TEST_SECRET_KEY = hmac.new(b"WebAppData", b"unit-test-token", hashlib.sha256).digest()
TEST_USER_ID = 424242
TEST_ORIGIN = "https://ag.rose.opik.net"
TEST_CONV_ID = "11111111-2222-3333-4444-555555555555"


def make_init_data(
    *,
    user_id=TEST_USER_ID,
    auth_date=None,
    chat_type="private",
    chat=None,
    secret_key=TEST_SECRET_KEY,
    extra=None,
    user_obj=None,
) -> str:
    pairs = {
        "auth_date": str(int(time.time() if auth_date is None else auth_date)),
        "user": json.dumps(
            user_obj if user_obj is not None else {"id": user_id, "first_name": "Tester"}
        ),
    }
    if chat_type is not None:
        pairs["chat_type"] = chat_type
    if chat is not None:
        pairs["chat"] = json.dumps(chat)
    if extra:
        pairs.update(extra)
    dcs = "\n".join(f"{k}={pairs[k]}" for k in sorted(pairs.keys()))
    sig = hmac.new(secret_key, dcs.encode("utf-8"), hashlib.sha256).hexdigest()
    return urlencode({**pairs, "hash": sig})


class TestAuthAndRateLimit(unittest.TestCase):
    def test_valid_init_data_variants(self):
        now = time.time()
        for ct in ("private", "sender", None):
            raw = make_init_data(auth_date=now, chat_type=ct)
            res = validate_init_data(raw, TEST_SECRET_KEY, {TEST_USER_ID}, now=now)
            self.assertTrue(res.ok, ct)
            self.assertEqual(res.user_id, TEST_USER_ID)
            self.assertIsNone(res.error)

    def test_header_extraction(self):
        self.assertEqual(extract_tma_header("tma abc=1"), "abc=1")
        self.assertIsNone(extract_tma_header(None))
        self.assertIsNone(extract_tma_header("Bearer abc=1"))
        self.assertIsNone(extract_tma_header("tma   "))

    def test_rejects_bad_auth_cases(self):
        now = time.time()
        # Empty / oversized
        self.assertEqual(
            validate_init_data("", TEST_SECRET_KEY, {TEST_USER_ID}, now=now).error,
            "unauthorized",
        )
        big = "a=" + ("x" * (MAX_INIT_DATA_BYTES + 10))
        self.assertEqual(
            validate_init_data(big, TEST_SECRET_KEY, {TEST_USER_ID}, now=now).error,
            "unauthorized",
        )
        # Duplicate keys
        valid = make_init_data(auth_date=now)
        self.assertEqual(
            validate_init_data(valid + "&auth_date=1", TEST_SECRET_KEY, {TEST_USER_ID}, now=now).error,
            "unauthorized",
        )
        # Wrong key / tampered hash
        wrong_sig = make_init_data(auth_date=now, secret_key=b"wrong" * 8)
        self.assertEqual(
            validate_init_data(wrong_sig, TEST_SECRET_KEY, {TEST_USER_ID}, now=now).error,
            "unauthorized",
        )
        # Uppercase hash rejected
        parts = valid.rsplit("hash=", 1)
        upper_hash = parts[0] + "hash=" + parts[1].upper()
        self.assertEqual(
            validate_init_data(upper_hash, TEST_SECRET_KEY, {TEST_USER_ID}, now=now).error,
            "unauthorized",
        )
        # Future auth_date > 60s
        fut = make_init_data(auth_date=now + 61)
        self.assertEqual(
            validate_init_data(fut, TEST_SECRET_KEY, {TEST_USER_ID}, now=now).error,
            "unauthorized",
        )
        # Expired auth_date > 3600s
        exp = make_init_data(auth_date=now - 3601)
        self.assertEqual(
            validate_init_data(exp, TEST_SECRET_KEY, {TEST_USER_ID}, now=now).error,
            "auth_expired",
        )
        # Disallowed user ID
        other = make_init_data(user_id=999999, auth_date=now)
        self.assertEqual(
            validate_init_data(other, TEST_SECRET_KEY, {TEST_USER_ID}, now=now).error,
            "unauthorized",
        )
        # Disallowed chat_type
        for bad_ct in ("group", "supergroup", "channel"):
            raw = make_init_data(auth_date=now, chat_type=bad_ct)
            self.assertEqual(
                validate_init_data(raw, TEST_SECRET_KEY, {TEST_USER_ID}, now=now).error,
                "unauthorized",
            )
        # Bool user.id rejected
        bool_uid = make_init_data(auth_date=now, user_obj={"id": True})
        self.assertEqual(
            validate_init_data(bool_uid, TEST_SECRET_KEY, {1}, now=now).error,
            "unauthorized",
        )
        # Empty allowlist rejected (fail-closed)
        self.assertEqual(
            validate_init_data(valid, TEST_SECRET_KEY, set(), now=now).error,
            "unauthorized",
        )

    def test_delete_nonce_store(self):
        store = DeleteNonceStore(ttl_seconds=60)
        nonce, ttl = store.issue(TEST_USER_ID, TEST_CONV_ID, now=100.0)
        self.assertEqual(len(nonce), 32)
        self.assertEqual(ttl, 60)
        # Wrong user / wrong conv fail without burning
        self.assertFalse(store.consume(nonce, 999, TEST_CONV_ID, now=101.0))
        self.assertFalse(store.consume(nonce, TEST_USER_ID, "other-id", now=101.0))
        # Valid once, then replay rejected
        self.assertTrue(store.consume(nonce, TEST_USER_ID, TEST_CONV_ID, now=102.0))
        self.assertFalse(store.consume(nonce, TEST_USER_ID, TEST_CONV_ID, now=103.0))
        # Expired rejected
        n2, _ = store.issue(TEST_USER_ID, TEST_CONV_ID, now=200.0)
        self.assertFalse(store.consume(n2, TEST_USER_ID, TEST_CONV_ID, now=261.0))

    def test_xff_trust_and_rate_limiter(self):
        self.assertEqual(
            resolve_client_ip("100.87.119.10", "9.9.9.9, 203.0.113.5", "100.87.119.10"),
            "203.0.113.5",
        )
        self.assertEqual(
            resolve_client_ip("198.51.100.7", "203.0.113.5", "100.87.119.10"),
            "198.51.100.7",
        )
        rl = RateLimiter({"read": 2}, window_seconds=60)
        self.assertTrue(rl.check("read", "1.1.1.1", now=1))
        self.assertTrue(rl.check("read", "1.1.1.1", now=2))
        self.assertFalse(rl.check("read", "1.1.1.1", now=3))
        self.assertTrue(rl.check("read", "1.1.1.1", now=62))

    def test_bind_host_and_empty_allowlist_guards(self):
        for bad in ("", "0.0.0.0", "::", "*"):
            with self.assertRaises(ValueError):
                validate_bind_host(bad)
        self.assertEqual(validate_bind_host("100.117.122.120"), "100.117.122.120")
        with self.assertRaises(ValueError):
            DashboardServer(secret_key=TEST_SECRET_KEY, allowed_chat_ids=set())

    def test_redact_tma_header(self):
        self.assertNotIn("secret_hash", redact_secrets("Authorization: tma user=1&hash=secret_hash"))


class TestDashboardAPI(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = os.path.realpath(self._tmp.name)
        self.ws_a = os.path.join(self.root, "ws_a")
        self.ws_b = os.path.join(self.root, "ws_b")
        os.makedirs(self.ws_a)
        os.makedirs(self.ws_b)

        # Separate outside directory and symlink escape
        self._outside_tmp = tempfile.TemporaryDirectory()
        self.outside_dir = os.path.realpath(self._outside_tmp.name)
        os.symlink(self.outside_dir, os.path.join(self.root, "escape_link"))

        self.sessions_file = Path(self.root) / "sessions.json"
        self.conv_file = Path(self.root) / "conversations.json"
        self.ws_hist_file = Path(self.root) / "workspaces.json"
        self.cfg_file = Path(self.root) / "config.json"

        self._orig_sessions = dict(session_mod.SESSIONS)
        session_mod.SESSIONS.clear()
        session_mod.SESSIONS[TEST_USER_ID] = session_mod.ChatSession(
            chat_id=TEST_USER_ID,
            workspace=self.ws_a,
            model="gemini-test",
            conversation_id=TEST_CONV_ID,
        )

        self._patches = [
            patch.object(session_mod, "SESSION_STATE_FILE", self.sessions_file),
            patch("agy_bot.conversation.history.CONVERSATION_HISTORY_FILE", str(self.conv_file)),
            patch("agy_bot.workspace.history.WORKSPACE_HISTORY_FILE", self.ws_hist_file),
            patch("agy_bot.config.CONFIG_FILE", self.cfg_file),
        ]
        for p in self._patches:
            p.start()

        self.conv_file.write_text(
            json.dumps(
                [
                    {
                        "id": TEST_CONV_ID,
                        "chat_id": TEST_USER_ID,
                        "title": "Throwaway Test Conv",
                        "workspace": self.ws_a,
                        "model": "gemini-test",
                    }
                ]
            ),
            encoding="utf-8",
        )

        self.dashboard = DashboardServer(
            secret_key=TEST_SECRET_KEY,
            allowed_chat_ids={TEST_USER_ID},
            allowed_origin=TEST_ORIGIN,
            trusted_proxy="100.87.119.10",
            auth_max_age=3600,
            browse_root=self.root,
            quota_cache=QuotaCache(timeout_seconds=0.2),
        )
        self.client = TestClient(TestServer(self.dashboard.app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.dashboard.quota_cache.cancel()
        await self.client.close()
        for p in reversed(self._patches):
            p.stop()
        session_mod.SESSIONS.clear()
        session_mod.SESSIONS.update(self._orig_sessions)
        self._tmp.cleanup()
        self._outside_tmp.cleanup()

    def _auth_headers(self, **kwargs):
        return {
            "Authorization": "tma " + make_init_data(**kwargs),
            "Origin": TEST_ORIGIN,
        }

    async def test_static_and_security_headers(self):
        resp = await self.client.get("/")
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.headers.get("Content-Security-Policy"), CSP_POLICY)
        self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(resp.headers.get("Referrer-Policy"), "no-referrer")
        self.assertNotIn("X-Frame-Options", resp.headers)
        body = await resp.text()
        self.assertIn("https://telegram.org/js/telegram-web-app.js", body)

        for asset in ("/app.js", "/app.css", "/static/index.html"):
            r = await self.client.get(asset)
            self.assertEqual(r.status, 200, asset)
        for bad in ("/static/config.py", "/static/../agy_bot/config.py"):
            r = await self.client.get(bad)
            self.assertEqual(r.status, 404, bad)

    async def test_auth_401_and_expired_and_origin_403_and_body_cap_413(self):
        r = await self.client.get("/api/state")
        self.assertEqual(r.status, 401)
        self.assertEqual(r.headers.get("Cache-Control"), "no-store")
        self.assertEqual((await r.json()).get("error"), "unauthorized")

        r_exp = await self.client.get(
            "/api/state",
            headers={"Authorization": "tma " + make_init_data(auth_date=time.time() - 4000)},
        )
        self.assertEqual(r_exp.status, 401)
        self.assertEqual((await r_exp.json()).get("error"), "auth_expired")

        r_origin = await self.client.post(
            "/api/model",
            headers={**self._auth_headers(), "Origin": "https://evil.example"},
            json={"model": None},
        )
        self.assertEqual(r_origin.status, 403)

        r_big = await self.client.post(
            "/api/model",
            headers={**self._auth_headers(), "Content-Type": "application/json"},
            data=("{" + '"x":"' + ("a" * 20000) + '"}').encode("utf-8"),
        )
        self.assertEqual(r_big.status, 413)

    async def test_state_is_non_blocking(self):
        async def slow_usage(workspace, timeout=10.0):
            await asyncio.sleep(5.0)
            return {"groups": []}

        with patch.object(server_mod, "fetch_usage_data", side_effect=slow_usage):
            t0 = time.monotonic()
            r = await self.client.get("/api/state", headers=self._auth_headers())
            elapsed = time.monotonic() - t0
            self.assertEqual(r.status, 200)
            self.assertLess(elapsed, 0.5)
            data = await r.json()
            self.assertEqual(data["session"]["workspace"], self.ws_a)
            self.assertTrue(data["quota"]["refreshing"])
            await self.dashboard.quota_cache.cancel()

    async def test_quota_refresh_single_flight_and_timeout(self):
        calls = 0

        async def fake_usage(workspace, timeout=10.0):
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.05)
            return {"groups": [{"name": "G", "buckets": []}]}

        with patch.object(server_mod, "fetch_usage_data", side_effect=fake_usage):
            r1, r2 = await asyncio.gather(
                self.client.post("/api/quota/refresh", headers=self._auth_headers()),
                self.client.post("/api/quota/refresh", headers=self._auth_headers()),
            )
            self.assertEqual(r1.status, 200)
            self.assertEqual(r2.status, 200)
            self.assertEqual(calls, 1)

        with patch.object(
            server_mod,
            "fetch_usage_data",
            side_effect=RuntimeError("Timed out querying agy usage"),
        ):
            r_to = await self.client.post("/api/quota/refresh", headers=self._auth_headers())
            self.assertEqual(r_to.status, 504)
            payload = await r_to.json()
            self.assertIsNotNone(payload["quota"]["data"])

    async def test_model_catalog_and_busy_guard(self):
        fake_groups = {
            "gemini": {
                "slug": "gemini",
                "name": "Gemini",
                "variants": [{"id": "gemini-pro", "variant": "Pro", "label": "Pro", "full_name": "Gemini (Pro)"}],
            }
        }
        with patch.object(
            server_mod,
            "fetch_available_models",
            AsyncMock(return_value=(fake_groups, ["gemini"])),
        ), patch.object(
            server_mod,
            "validate_model_name",
            AsyncMock(side_effect=lambda m: ("gemini-pro", None) if m == "gemini-pro" else (None, "unknown")),
        ):
            r_list = await self.client.get("/api/models", headers=self._auth_headers())
            self.assertEqual(r_list.status, 200)
            self.assertEqual((await r_list.json())["groups"][0]["slug"], "gemini")

            r_bad = await self.client.post("/api/model", headers=self._auth_headers(), json={"model": "nope"})
            self.assertEqual(r_bad.status, 400)

            r_ok = await self.client.post("/api/model", headers=self._auth_headers(), json={"model": "gemini-pro"})
            self.assertEqual(r_ok.status, 200)
            self.assertEqual((await r_ok.json())["session"]["model"], "gemini-pro")
            mode = stat.S_IMODE(self.sessions_file.stat().st_mode)
            self.assertEqual(mode, 0o600)

            session_mod.SESSIONS[TEST_USER_ID].busy = True
            r_busy = await self.client.post("/api/model", headers=self._auth_headers(), json={"model": None})
            self.assertEqual(r_busy.status, 409)

    async def test_workspace_traversal_and_switch(self):
        r_ok = await self.client.get(
            f"/api/workspaces?path={self.root}",
            headers=self._auth_headers(),
        )
        self.assertEqual(r_ok.status, 200)
        names = [d["name"] for d in (await r_ok.json())["directories"]]
        self.assertIn("ws_a", names)
        self.assertIn("ws_b", names)
        self.assertNotIn("escape_link", names)

        for escape in (
            f"{self.root}/../",
            self.outside_dir,
            os.path.join(self.root, "escape_link"),
            "relative/path",
        ):
            r_esc = await self.client.get(f"/api/workspaces?path={escape}", headers=self._auth_headers())
            self.assertEqual(r_esc.status, 403, escape)
            r_set_esc = await self.client.post(
                "/api/workspace", headers=self._auth_headers(), json={"path": escape}
            )
            self.assertEqual(r_set_esc.status, 403, escape)

        r_sw = await self.client.post(
            "/api/workspace", headers=self._auth_headers(), json={"path": self.ws_b}
        )
        self.assertEqual(r_sw.status, 200)
        self.assertEqual((await r_sw.json())["session"]["workspace"], self.ws_b)
        self.assertEqual(stat.S_IMODE(self.sessions_file.stat().st_mode), 0o600)

        session_mod.SESSIONS[TEST_USER_ID].busy = True
        r_busy = await self.client.post(
            "/api/workspace", headers=self._auth_headers(), json={"path": self.ws_a}
        )
        self.assertEqual(r_busy.status, 409)

    async def test_conversation_select_and_delete_nonce_flow(self):
        fake_saved = [
            {
                "id": TEST_CONV_ID,
                "size": "12.0 KB",
                "modified": "2026-12-24 20:00",
                "status": "idle",
                "title": "Throwaway Test Conv",
            }
        ]
        with patch.object(
            server_mod,
            "fetch_saved_conversations",
            AsyncMock(return_value=fake_saved),
        ), patch.object(
            server_mod,
            "_run_agy_conversations",
            AsyncMock(return_value=(0, "deleted")),
        ) as mock_clean:
            # Select null (new chat) then select back
            r_new = await self.client.post(
                "/api/conversations/select",
                headers=self._auth_headers(),
                json={"conversation_id": None},
            )
            self.assertEqual(r_new.status, 200)
            self.assertIsNone((await r_new.json())["session"]["conversation_id"])

            r_sel = await self.client.post(
                "/api/conversations/select",
                headers=self._auth_headers(),
                json={"conversation_id": TEST_CONV_ID},
            )
            self.assertEqual(r_sel.status, 200)
            self.assertEqual((await r_sel.json())["session"]["conversation_id"], TEST_CONV_ID)

            # Delete intent issues 128-bit nonce
            r_intent = await self.client.post(
                f"/api/conversations/{TEST_CONV_ID}/delete-intent",
                headers=self._auth_headers(),
            )
            self.assertEqual(r_intent.status, 200)
            nonce = (await r_intent.json())["nonce"]
            self.assertEqual(len(nonce), 32)

            # Wrong nonce -> 403
            r_bad = await self.client.delete(
                f"/api/conversations/{TEST_CONV_ID}",
                headers=self._auth_headers(),
                json={"nonce": "0" * 32},
            )
            self.assertEqual(r_bad.status, 403)
            mock_clean.assert_not_awaited()

            # Busy -> 409 without burning valid nonce
            session_mod.SESSIONS[TEST_USER_ID].busy = True
            r_busy = await self.client.delete(
                f"/api/conversations/{TEST_CONV_ID}",
                headers=self._auth_headers(),
                json={"nonce": nonce},
            )
            self.assertEqual(r_busy.status, 409)
            session_mod.SESSIONS[TEST_USER_ID].busy = False

            # Valid delete clears active session & persists 0600
            r_del = await self.client.delete(
                f"/api/conversations/{TEST_CONV_ID}",
                headers=self._auth_headers(),
                json={"nonce": nonce},
            )
            self.assertEqual(r_del.status, 200)
            payload = await r_del.json()
            self.assertTrue(payload["cleared_active"])
            self.assertIsNone(payload["session"]["conversation_id"])
            mock_clean.assert_awaited_once()
            self.assertEqual(stat.S_IMODE(self.sessions_file.stat().st_mode), 0o600)

            # Replay nonce -> 403
            r_replay = await self.client.delete(
                f"/api/conversations/{TEST_CONV_ID}",
                headers=self._auth_headers(),
                json={"nonce": nonce},
            )
            self.assertEqual(r_replay.status, 403)

    async def test_failed_auth_rate_limit(self):
        for i in range(10):
            r = await self.client.get("/api/state")
            self.assertEqual(r.status, 401, i)
        r11 = await self.client.get("/api/state")
        self.assertEqual(r11.status, 429)
        r12 = await self.client.get("/api/state", headers=self._auth_headers())
        self.assertEqual(r12.status, 429)

    async def test_model_reset_and_active_delete_close_interactive_session(self):
        sess = session_mod.SESSIONS[TEST_USER_ID]
        fake_interactive = SimpleNamespace(child=SimpleNamespace(), reader_task=None)
        sess.mode = "interactive"
        sess.interactive = fake_interactive

        with patch.object(server_mod, "teardown_session") as teardown_mock:
            r_reset = await self.client.post(
                "/api/model",
                headers=self._auth_headers(),
                json={"model": None},
            )
            self.assertEqual(r_reset.status, 200)
            body = await r_reset.json()
            self.assertTrue(body["exited_interactive"])
            self.assertEqual(body["session"]["mode"], "print")
            self.assertIsNone(sess.interactive)
            teardown_mock.assert_called_once_with(sess)

        sess.mode = "interactive"
        sess.interactive = fake_interactive
        sess.conversation_id = TEST_CONV_ID
        fake_saved = [
            {
                "id": TEST_CONV_ID,
                "size": "12.0 KB",
                "modified": "2026-12-24 20:00",
                "status": "idle",
                "title": "Throwaway Test Conv",
            }
        ]
        with patch.object(server_mod, "fetch_saved_conversations", AsyncMock(return_value=fake_saved)), \
             patch.object(server_mod, "_run_agy_conversations", AsyncMock(return_value=(0, "deleted"))), \
             patch.object(server_mod, "teardown_session") as teardown_mock:
            r_intent = await self.client.post(
                f"/api/conversations/{TEST_CONV_ID}/delete-intent",
                headers=self._auth_headers(),
            )
            nonce = (await r_intent.json())["nonce"]
            r_del = await self.client.delete(
                f"/api/conversations/{TEST_CONV_ID}",
                headers=self._auth_headers(),
                json={"nonce": nonce},
            )
            self.assertEqual(r_del.status, 200)
            body = await r_del.json()
            self.assertTrue(body["cleared_active"])
            self.assertTrue(body["exited_interactive"])
            self.assertEqual(body["session"]["mode"], "print")
            self.assertIsNone(sess.interactive)
            teardown_mock.assert_called_once_with(sess)


if __name__ == "__main__":
    unittest.main()
