"""
Unit tests for /history (Telegram) and Mini App chat-history endpoints.
"""

import hashlib
import hmac
import json
import os
from pathlib import Path
import stat
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode

from aiohttp.test_utils import TestClient, TestServer

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456789:TEST_TOKEN_NOT_REAL_123456789012345")
os.environ.setdefault("TELEGRAM_ALLOWED_CHAT_IDS", "424242")

from agy_bot import main as main_mod
from agy_bot import session as session_mod
from agy_bot.conversation import history as hist_mod
from agy_bot.handlers import conversations as conv_mod
from agy_bot.handlers import routing as routing_mod
from agy_bot.webapp import server as server_mod
from agy_bot.webapp.server import DashboardServer, QuotaCache

TEST_SECRET_KEY = hmac.new(b"WebAppData", b"unit-test-token", hashlib.sha256).digest()
TEST_USER_ID = 424242
OTHER_USER_ID = 999999
TEST_ORIGIN = "https://ag.rose.opik.net"
TOKEN_SAMPLE = "123456789:TEST_TOKEN_NOT_REAL_123456789012345"


def _uuid(n: int) -> str:
    return f"{n:08x}-1111-2222-3333-444444444444"


def _make_init_data(user_id=TEST_USER_ID, auth_date=None) -> str:
    pairs = {
        "auth_date": str(int(time.time() if auth_date is None else auth_date)),
        "chat_type": "private",
        "user": json.dumps({"id": user_id, "first_name": "Tester"}),
    }
    dcs = "\n".join(f"{k}={pairs[k]}" for k in sorted(pairs.keys()))
    sig = hmac.new(TEST_SECRET_KEY, dcs.encode("utf-8"), hashlib.sha256).hexdigest()
    return urlencode({**pairs, "hash": sig})


class TestHistoryMergeAndFormatting(unittest.TestCase):
    def test_bot_commands_registers_history(self):
        names = [cmd.command for cmd in main_mod.BOT_COMMANDS]
        self.assertIn("history", names)

    def test_merge_cli_authoritative_ordering_and_scoping(self):
        cid_old = _uuid(1)
        cid_new = _uuid(2)
        cid_stale = _uuid(3)
        cid_other_user = _uuid(4)

        saved = [
            {
                "id": cid_old,
                "chat_id": TEST_USER_ID,
                "title": "Old task",
                "workspace": "/home/u/proj-old",
                "model": "gemini-old",
                "updated_at": 1700000000.0,
            },
            {
                "id": cid_stale,
                "chat_id": TEST_USER_ID,
                "title": "Deleted externally",
                "workspace": "/home/u/stale",
                "model": "gemini-stale",
                "updated_at": 1790000000.0,
            },
            {
                "id": cid_other_user,
                "chat_id": OTHER_USER_ID,
                "title": "Other user secret title",
                "workspace": "/home/other/secret-ws",
                "model": "other-model",
                "updated_at": 1790000000.0,
            },
        ]
        cli = [
            {
                "id": cid_old,
                "size": "12.0 KB",
                "modified": "2026-12-20 10:00",
                "status": "idle",
                "title": "CLI old title",
            },
            {
                "id": cid_new,
                "size": "48.0 KB",
                "modified": "2026-12-30 05:30",
                "status": "idle",
                "title": "Newest CLI task",
            },
            {
                "id": cid_other_user,
                "size": "4.0 KB",
                "modified": "2026-12-25 12:00",
                "status": "idle",
                "title": "CLI neutral title",
            },
        ]

        items, total = hist_mod.merge_conversations(
            saved,
            cli_convos=cli,
            chat_id=TEST_USER_ID,
            active_conv_id=cid_new,
            limit=50,
        )
        self.assertEqual(total, 3)
        self.assertEqual([i["id"] for i in items], [cid_new, cid_other_user, cid_old])
        self.assertTrue(items[0]["is_active"])
        self.assertFalse(items[2]["is_active"])
        self.assertEqual(items[2]["workspace_name"], "proj-old")
        self.assertEqual(items[2]["model"], "gemini-old")
        # Stale local-only entry excluded when CLI succeeded.
        self.assertNotIn(cid_stale, [i["id"] for i in items])
        # Other user's local metadata must not leak onto CLI entry.
        self.assertEqual(items[1]["title"], "CLI neutral title")
        self.assertEqual(items[1]["workspace"], "")
        self.assertIsNone(items[1]["model"])

    def test_merge_fallback_sorts_saved_and_brain_newest_first(self):
        cid_saved_old = _uuid(10)
        cid_brain_new = _uuid(11)
        cid_saved_mid = _uuid(12)

        saved = [
            {"id": cid_saved_old, "chat_id": TEST_USER_ID, "title": "Saved old", "updated_at": 100.0},
            {"id": cid_saved_mid, "chat_id": TEST_USER_ID, "title": "Saved mid", "updated_at": 200.0},
        ]
        brain = [
            {"id": cid_brain_new, "title": "Brain newest", "updated_at": 300.0},
        ]

        items, total = hist_mod.merge_conversations(
            saved,
            cli_convos=None,
            brain_convos=brain,
            chat_id=TEST_USER_ID,
            limit=50,
        )
        self.assertEqual(total, 3)
        self.assertEqual([i["id"] for i in items], [cid_brain_new, cid_saved_mid, cid_saved_old])
        self.assertIsNotNone(items[0]["modified"])

    def test_redacts_secrets_before_truncation(self):
        raw = f"Check this token {TOKEN_SAMPLE} and trailing text that exceeds limit"
        preview = hist_mod.clean_prompt_preview(raw, max_len=35)
        self.assertNotIn(TOKEN_SAMPLE, preview)
        self.assertIn("[REDACTED_TOKEN]", preview)

    def test_render_html_escaping_metadata_pagination_and_callback_limits(self):
        convos = []
        for idx in range(14):
            convos.append(
                {
                    "id": _uuid(100 + idx),
                    "title": f"<script>alert({idx})</script> Conv & {idx}",
                    "workspace": f"/home/u/ws<x>_{idx}",
                    "workspace_name": f"ws<x>_{idx}",
                    "model": "gemini<pro>" if idx == 0 else None,
                    "modified": f"2026-12-{30 - idx:02d} 05:00",
                    "updated_at": 1800000000.0 - idx * 60,
                    "size": "10.0 KB",
                    "status": "idle",
                    "is_active": idx == 0,
                }
            )
        # Also include an invalid ID to ensure no button is emitted for it.
        convos.append(
            {
                "id": "bad;id/../../etc",
                "title": "Invalid ID entry",
                "workspace": "",
                "workspace_name": "",
                "model": None,
                "modified": "2026-12-01 01:00",
                "updated_at": 100.0,
                "size": None,
                "status": "saved",
                "is_active": False,
            }
        )

        text_p0, markup_p0 = hist_mod.render_conversations_markup(
            chat_id=TEST_USER_ID,
            current_conv_id=convos[0]["id"],
            convos=convos,
            total=len(convos),
            page=0,
            warning="<raw>warn</raw>",
        )
        self.assertLessEqual(len(text_p0), 4096)
        self.assertIn("Page 1/3", text_p0)
        self.assertIn("15 total", text_p0)
        self.assertIn("&lt;script&gt;", text_p0)
        self.assertNotIn("<script>", text_p0)
        self.assertIn("&lt;x&gt;", text_p0)
        self.assertIn("gemini&lt;pro&gt;", text_p0)
        self.assertIn("[active]", text_p0)
        self.assertIn("2026-12-30 05:00", text_p0)
        self.assertIn("&lt;raw&gt;warn&lt;/raw&gt;", text_p0)

        all_cbs = [btn.callback_data for row in markup_p0.inline_keyboard for btn in row]
        for cb in all_cbs:
            self.assertLessEqual(len(cb.encode("utf-8")), 64, cb)
        self.assertIn("conv_page:1", all_cbs)
        self.assertNotIn("conv_page:-1", all_cbs)
        self.assertIn("conv_refresh:0", all_cbs)
        self.assertIn("conv_new", all_cbs)

        # Page 2 clamps gracefully for out-of-range page=99 and skips invalid ID button.
        text_p2, markup_p2 = hist_mod.render_conversations_markup(
            chat_id=TEST_USER_ID,
            current_conv_id=convos[0]["id"],
            convos=convos,
            total=len(convos),
            page=99,
        )
        self.assertIn("Page 3/3", text_p2)
        p2_cbs = [btn.callback_data for row in markup_p2.inline_keyboard for btn in row]
        self.assertIn("conv_page:1", p2_cbs)
        self.assertNotIn("conv_page:3", p2_cbs)
        self.assertFalse(any("bad;id" in cb for cb in p2_cbs))


class TestHistoryTelegramHandlers(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = os.path.realpath(self._tmp.name)
        self.ws_a = os.path.join(self.root, "ws_a")
        self.ws_b = os.path.join(self.root, "ws_b")
        os.makedirs(self.ws_a)
        os.makedirs(self.ws_b)
        self.sessions_file = Path(self.root) / "sessions.json"
        self.conv_file = Path(self.root) / "conversations.json"

        self.orig_sessions = dict(session_mod.SESSIONS)
        session_mod.SESSIONS.clear()
        self.cid1 = _uuid(1)
        self.cid2 = _uuid(2)
        self.cid_stale = _uuid(3)

        self.conv_file.write_text(
            json.dumps(
                [
                    {
                        "id": self.cid1,
                        "chat_id": TEST_USER_ID,
                        "title": "First",
                        "workspace": self.ws_a,
                        "model": "gemini-a",
                        "updated_at": 1700000000.0,
                    },
                    {
                        "id": self.cid2,
                        "chat_id": TEST_USER_ID,
                        "title": "Second",
                        "workspace": self.ws_b,
                        "model": "gemini-b",
                        "updated_at": 1700000100.0,
                    },
                    {
                        "id": self.cid_stale,
                        "chat_id": TEST_USER_ID,
                        "title": "Stale",
                        "workspace": self.ws_a,
                        "model": None,
                        "updated_at": 1700000200.0,
                    },
                ]
            ),
            encoding="utf-8",
        )
        self.sess = session_mod.ChatSession(
            chat_id=TEST_USER_ID,
            workspace=self.ws_a,
            conversation_id=self.cid1,
        )
        session_mod.SESSIONS[TEST_USER_ID] = self.sess

        self._patches = [
            patch.object(session_mod, "SESSION_STATE_FILE", self.sessions_file),
            patch.object(hist_mod, "CONVERSATION_HISTORY_FILE", str(self.conv_file)),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        session_mod.SESSIONS.clear()
        session_mod.SESSIONS.update(self.orig_sessions)
        self._tmp.cleanup()

    def _callback_update(self, data: str, chat_id: int = TEST_USER_ID, chat_type: str = "private"):
        query = SimpleNamespace(
            data=data,
            from_user=SimpleNamespace(id=chat_id),
            message=SimpleNamespace(chat=SimpleNamespace(id=chat_id, type=chat_type)),
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        return (
            SimpleNamespace(
                effective_chat=SimpleNamespace(id=chat_id, type=chat_type),
                effective_user=SimpleNamespace(id=chat_id),
                callback_query=query,
            ),
            query,
        )

    async def test_unauthorized_and_group_chat_rejected(self):
        msg = SimpleNamespace(reply_text=AsyncMock())
        bad_update = SimpleNamespace(
            effective_chat=SimpleNamespace(id=OTHER_USER_ID, type="private"),
            message=msg,
        )
        await conv_mod.cmd_conversations(bad_update, SimpleNamespace())
        msg.reply_text.assert_not_awaited()

        upd, q = self._callback_update(f"conv:{self.cid2}", chat_id=OTHER_USER_ID)
        await routing_mod.on_callback(upd, SimpleNamespace())
        q.answer.assert_awaited_once_with("Not authorized.", show_alert=True)
        self.assertEqual(self.sess.conversation_id, self.cid1)

        grp_upd, grp_q = self._callback_update(f"conv:{self.cid2}", chat_id=TEST_USER_ID, chat_type="group")
        await conv_mod.on_conversation_callback(grp_upd, SimpleNamespace())
        grp_q.answer.assert_awaited_once_with("Unauthorized", show_alert=True)
        self.assertEqual(self.sess.conversation_id, self.cid1)

    async def test_stale_invalid_and_busy_callbacks_are_safe(self):
        fake_cli = [
            {"id": self.cid1, "size": "1 KB", "modified": "2026-12-29 10:00", "status": "idle", "title": "First"},
            {"id": self.cid2, "size": "2 KB", "modified": "2026-12-30 10:00", "status": "idle", "title": "Second"},
        ]
        with patch.object(conv_mod, "fetch_saved_conversations", AsyncMock(return_value=fake_cli)):
            # Invalid ID rejected
            upd_bad, q_bad = self._callback_update("conv:../../etc")
            await conv_mod.on_conversation_callback(upd_bad, SimpleNamespace())
            q_bad.answer.assert_awaited_once_with("Invalid conversation ID.", show_alert=True)
            self.assertEqual(self.sess.conversation_id, self.cid1)

            # Stale ID (in JSON but deleted from CLI) rejected
            upd_stale, q_stale = self._callback_update(f"conv:{self.cid_stale}")
            await conv_mod.on_conversation_callback(upd_stale, SimpleNamespace())
            q_stale.answer.assert_awaited_once_with(
                "This conversation no longer exists. Refresh /history.",
                show_alert=True,
            )
            self.assertEqual(self.sess.conversation_id, self.cid1)

            # Malformed page rejected
            upd_pg, q_pg = self._callback_update("conv_page:notanumber")
            await routing_mod.on_callback(upd_pg, SimpleNamespace())
            q_pg.answer.assert_awaited_once_with("Invalid page.", show_alert=True)

            # Busy blocks switch and conv_new, but allows conv_page and conv_refresh
            self.sess.busy = True
            self.sess.mode = "interactive"
            self.sess.interactive = SimpleNamespace(child=SimpleNamespace(), reader_task=None)
            with patch.object(conv_mod, "teardown_session") as td_mock:
                upd_sw, q_sw = self._callback_update(f"conv:{self.cid2}")
                await conv_mod.on_conversation_callback(upd_sw, SimpleNamespace())
                q_sw.answer.assert_awaited_once_with(
                    "A request is still running. Use /stop first.",
                    show_alert=True,
                )
                upd_new, q_new = self._callback_update("conv_new")
                await conv_mod.on_conversation_callback(upd_new, SimpleNamespace())
                q_new.answer.assert_awaited_once_with(
                    "A request is still running. Use /stop first.",
                    show_alert=True,
                )
                td_mock.assert_not_called()
                self.assertEqual(self.sess.conversation_id, self.cid1)

                upd_r, q_r = self._callback_update("conv_refresh:0")
                await routing_mod.on_callback(upd_r, SimpleNamespace())
                q_r.answer.assert_awaited_once_with("Refreshed!")
                q_r.edit_message_text.assert_awaited_once()

                upd_p, q_p = self._callback_update("conv_page:0")
                await routing_mod.on_callback(upd_p, SimpleNamespace())
                q_p.answer.assert_awaited_once_with("Page 1/1")
                q_p.edit_message_text.assert_awaited_once()

    async def test_valid_switch_closes_interactive_and_confirms(self):
        fake_cli = [
            {"id": self.cid1, "size": "1 KB", "modified": "2026-12-29 10:00", "status": "idle", "title": "First"},
            {"id": self.cid2, "size": "2 KB", "modified": "2026-12-30 10:00", "status": "idle", "title": "Second"},
        ]
        self.sess.mode = "interactive"
        self.sess.interactive = SimpleNamespace(child=SimpleNamespace(), reader_task=None)

        with patch.object(conv_mod, "fetch_saved_conversations", AsyncMock(return_value=fake_cli)), \
             patch.object(conv_mod, "teardown_session") as td_mock:
            upd, q = self._callback_update(f"conv:{self.cid2}")
            await conv_mod.on_conversation_callback(upd, SimpleNamespace())

        td_mock.assert_called_once_with(self.sess)
        self.assertIsNone(self.sess.interactive)
        self.assertEqual(self.sess.mode, "print")
        self.assertEqual(self.sess.conversation_id, self.cid2)
        self.assertEqual(self.sess.workspace, self.ws_b)
        self.assertEqual(stat.S_IMODE(self.sessions_file.stat().st_mode), 0o600)
        edited_text = q.edit_message_text.await_args.args[0]
        self.assertIn("Active conversation switched!", edited_text)
        self.assertIn("Interactive session closed", edited_text)

    async def test_pagination_callback_navigates_pages(self):
        fake_cli = [
            {
                "id": _uuid(200 + i),
                "size": "1 KB",
                "modified": f"2026-12-{30 - i:02d} 08:00",
                "status": "idle",
                "title": f"Task {i}",
            }
            for i in range(9)
        ]
        with patch.object(conv_mod, "fetch_saved_conversations", AsyncMock(return_value=fake_cli)):
            upd, q = self._callback_update("conv_page:1")
            await routing_mod.on_callback(upd, SimpleNamespace())

        q.answer.assert_awaited_once_with("Page 2/2")
        edited = q.edit_message_text.await_args.args[0]
        self.assertIn("Page 2/2", edited)
        self.assertIn("Task 8", edited)
        self.assertNotIn("Task 0", edited)


class TestWebAppHistoryAPI(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = os.path.realpath(self._tmp.name)
        self.ws_a = os.path.join(self.root, "ws_a")
        self.ws_b = os.path.join(self.root, "ws_b")
        os.makedirs(self.ws_a)
        os.makedirs(self.ws_b)
        self._outside = tempfile.TemporaryDirectory()
        self.outside_ws = os.path.realpath(self._outside.name)

        self.sessions_file = Path(self.root) / "sessions.json"
        self.conv_file = Path(self.root) / "conversations.json"

        self.cid1 = _uuid(1)
        self.cid2 = _uuid(2)
        self.cid_stale = _uuid(3)
        self.cid_outside = _uuid(4)

        self._orig_sessions = dict(session_mod.SESSIONS)
        session_mod.SESSIONS.clear()
        session_mod.SESSIONS[TEST_USER_ID] = session_mod.ChatSession(
            chat_id=TEST_USER_ID,
            workspace=self.ws_a,
            conversation_id=self.cid1,
        )

        self._patches = [
            patch.object(session_mod, "SESSION_STATE_FILE", self.sessions_file),
            patch.object(hist_mod, "CONVERSATION_HISTORY_FILE", str(self.conv_file)),
        ]
        for p in self._patches:
            p.start()

        self.conv_file.write_text(
            json.dumps(
                [
                    {
                        "id": self.cid1,
                        "chat_id": TEST_USER_ID,
                        "title": "First",
                        "workspace": self.ws_a,
                        "model": "gemini-a",
                        "updated_at": 1700000000.0,
                    },
                    {
                        "id": self.cid2,
                        "chat_id": TEST_USER_ID,
                        "title": "Second",
                        "workspace": self.ws_b,
                        "model": "gemini-b",
                        "updated_at": 1700000100.0,
                    },
                    {
                        "id": self.cid_stale,
                        "chat_id": TEST_USER_ID,
                        "title": "Stale deleted",
                        "workspace": self.ws_a,
                        "model": None,
                        "updated_at": 1700000200.0,
                    },
                    {
                        "id": self.cid_outside,
                        "chat_id": TEST_USER_ID,
                        "title": "Outside WS",
                        "workspace": self.outside_ws,
                        "model": None,
                        "updated_at": 1700000300.0,
                    },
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
        self._outside.cleanup()

    def _auth_headers(self, user_id=TEST_USER_ID, origin=TEST_ORIGIN):
        return {
            "Authorization": "tma " + _make_init_data(user_id=user_id),
            "Origin": origin,
        }

    async def test_history_endpoint_auth_and_ordering(self):
        # Unauthenticated and non-allowlisted rejected
        r_no = await self.client.get("/api/conversations")
        self.assertEqual(r_no.status, 401)
        self.assertEqual(r_no.headers.get("Cache-Control"), "no-store")

        r_other = await self.client.get(
            "/api/conversations", headers=self._auth_headers(user_id=OTHER_USER_ID)
        )
        self.assertEqual(r_other.status, 401)

        fake_cli = [
            {"id": self.cid1, "size": "1 KB", "modified": "2026-12-28 09:00", "status": "idle", "title": "First"},
            {"id": self.cid2, "size": "2 KB", "modified": "2026-12-30 09:00", "status": "idle", "title": "Second"},
            {"id": self.cid_outside, "size": "3 KB", "modified": "2026-12-29 09:00", "status": "idle", "title": "Outside WS"},
        ]
        with patch.object(server_mod, "fetch_saved_conversations", AsyncMock(return_value=fake_cli)):
            r = await self.client.get("/api/conversations", headers=self._auth_headers())
            self.assertEqual(r.status, 200)
            self.assertEqual(r.headers.get("Cache-Control"), "no-store")
            data = await r.json()
            self.assertEqual(data["total"], 3)
            self.assertEqual(
                [c["id"] for c in data["conversations"]],
                [self.cid2, self.cid_outside, self.cid1],
            )
            self.assertEqual(data["conversations"][0]["workspace_name"], "ws_b")
            self.assertEqual(data["conversations"][0]["model"], "gemini-b")
            self.assertTrue(data["conversations"][2]["is_active"])
            self.assertNotIn(self.cid_stale, [c["id"] for c in data["conversations"]])

        # CLI failure falls back to local JSON with redacted warning
        with patch.object(
            server_mod,
            "fetch_saved_conversations",
            AsyncMock(side_effect=RuntimeError(f"cli down {TOKEN_SAMPLE}")),
        ):
            r_fb = await self.client.get("/api/conversations", headers=self._auth_headers())
            self.assertEqual(r_fb.status, 200)
            data_fb = await r_fb.json()
            self.assertNotIn(TOKEN_SAMPLE, data_fb.get("warning", ""))
            self.assertIn("[REDACTED_TOKEN]", data_fb.get("warning", ""))
            self.assertGreaterEqual(len(data_fb["conversations"]), 1)

    async def test_select_auth_stale_busy_noop_and_interactive_teardown(self):
        # Unauthenticated & bad Origin rejected
        r_no = await self.client.post("/api/conversations/select", json={"conversation_id": self.cid2})
        self.assertEqual(r_no.status, 401)
        r_orig = await self.client.post(
            "/api/conversations/select",
            headers=self._auth_headers(origin="https://evil.example"),
            json={"conversation_id": self.cid2},
        )
        self.assertEqual(r_orig.status, 403)

        fake_cli = [
            {"id": self.cid1, "size": "1 KB", "modified": "2026-12-28 09:00", "status": "idle", "title": "First"},
            {"id": self.cid2, "size": "2 KB", "modified": "2026-12-30 09:00", "status": "idle", "title": "Second"},
            {"id": self.cid_outside, "size": "3 KB", "modified": "2026-12-29 09:00", "status": "idle", "title": "Outside WS"},
        ]
        sess = session_mod.SESSIONS[TEST_USER_ID]
        fake_interactive = SimpleNamespace(child=SimpleNamespace(), reader_task=None)
        sess.mode = "interactive"
        sess.interactive = fake_interactive

        with patch.object(server_mod, "fetch_saved_conversations", AsyncMock(return_value=fake_cli)), \
             patch.object(server_mod, "teardown_session") as td_mock:
            # Re-selecting active conversation is a safe no-op (keeps interactive PTY alive).
            r_same = await self.client.post(
                "/api/conversations/select",
                headers=self._auth_headers(),
                json={"conversation_id": self.cid1},
            )
            self.assertEqual(r_same.status, 200)
            body_same = await r_same.json()
            self.assertTrue(body_same["already_active"])
            self.assertFalse(body_same["exited_interactive"])
            td_mock.assert_not_called()

            # Invalid ID -> 400
            r_bad = await self.client.post(
                "/api/conversations/select",
                headers=self._auth_headers(),
                json={"conversation_id": "bad!id"},
            )
            self.assertEqual(r_bad.status, 400)

            # Stale ID -> 404 (even though present in local JSON)
            r_stale = await self.client.post(
                "/api/conversations/select",
                headers=self._auth_headers(),
                json={"conversation_id": self.cid_stale},
            )
            self.assertEqual(r_stale.status, 404)

            # Busy -> 409 without teardown
            sess.busy = True
            r_busy = await self.client.post(
                "/api/conversations/select",
                headers=self._auth_headers(),
                json={"conversation_id": self.cid2},
            )
            self.assertEqual(r_busy.status, 409)
            td_mock.assert_not_called()
            sess.busy = False

            # Switching to valid conversation closes live interactive PTY & updates workspace inside root.
            r_ok = await self.client.post(
                "/api/conversations/select",
                headers=self._auth_headers(),
                json={"conversation_id": self.cid2},
            )
            self.assertEqual(r_ok.status, 200)
            body_ok = await r_ok.json()
            self.assertTrue(body_ok["exited_interactive"])
            self.assertEqual(body_ok["session"]["mode"], "print")
            self.assertEqual(body_ok["session"]["conversation_id"], self.cid2)
            self.assertEqual(body_ok["session"]["workspace"], self.ws_b)
            td_mock.assert_called_once_with(sess)
            self.assertEqual(stat.S_IMODE(self.sessions_file.stat().st_mode), 0o600)

            # Switching to conversation with workspace outside browse_root keeps current workspace.
            r_out = await self.client.post(
                "/api/conversations/select",
                headers=self._auth_headers(),
                json={"conversation_id": self.cid_outside},
            )
            self.assertEqual(r_out.status, 200)
            self.assertEqual((await r_out.json())["session"]["workspace"], self.ws_b)


if __name__ == "__main__":
    unittest.main()
