"""Regression tests for security hardening and resource-cleanup fixes."""

import asyncio
import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456789:TEST_TOKEN_NOT_REAL_123456789012345")
os.environ.setdefault("TELEGRAM_ALLOWED_CHAT_IDS", "424242")

from agy_bot.handlers import browse as browse_mod
from agy_bot.handlers import models as models_mod
from agy_bot.handlers import modes as modes_mod
from agy_bot.rendering import text as text_mod
from agy_bot.session import SESSIONS, ChatSession
from agy_bot.workspace.browse_token import BROWSE_CACHE
from gui import env_store


class AuthBoolTests(unittest.TestCase):
    def test_chat_allowed_rejects_booleans(self):
        with patch.object(text_mod, "ALLOWED_CHAT_IDS", {0, 1}):
            self.assertFalse(text_mod.chat_allowed(True, "private"))
            self.assertFalse(text_mod.chat_allowed(False, "private"))
            self.assertTrue(text_mod.chat_allowed(1, "private"))


class HandlerCleanupAndSecurityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.orig_sessions = dict(SESSIONS)
        SESSIONS.clear()

    def tearDown(self):
        SESSIONS.clear()
        SESSIONS.update(self.orig_sessions)

    async def test_cmd_models_cancels_spinner_and_redacts_error(self):
        secret = "123456789:TEST_TOKEN_NOT_REAL_123456789012345"
        status_msg = SimpleNamespace(edit_text=AsyncMock())
        msg = SimpleNamespace(reply_text=AsyncMock(return_value=status_msg))
        update = SimpleNamespace(
            effective_chat=SimpleNamespace(id=424242, type="private"),
            callback_query=None,
            message=msg,
        )
        ctx = SimpleNamespace(bot=SimpleNamespace(send_chat_action=AsyncMock()))
        created_tasks = []
        orig_create_task = asyncio.create_task

        def track_task(coro):
            t = orig_create_task(coro)
            created_tasks.append(t)
            return t

        with patch.object(models_mod, "MODELS_CACHE", {"timestamp": 0.0, "groups": {}, "group_order": []}), \
             patch.object(models_mod, "fetch_available_models", AsyncMock(side_effect=RuntimeError(f"fail {secret}"))), \
             patch.object(models_mod.asyncio, "create_task", side_effect=track_task):
            await models_mod.cmd_models(update, ctx)

        self.assertEqual(len(created_tasks), 1)
        self.assertTrue(created_tasks[0].done())
        final_text = status_msg.edit_text.await_args_list[-1].args[0]
        self.assertNotIn(secret, final_text)
        self.assertIn("[REDACTED_TOKEN]", final_text)

    async def test_cmd_interactive_cleans_up_child_and_redacts_error(self):
        secret = "123456789:TEST_TOKEN_NOT_REAL_123456789012345"
        session = ChatSession(chat_id=424242, workspace="/tmp")
        SESSIONS[424242] = session
        fake_child = SimpleNamespace(close=MagicMock(), pid=None)
        msg = SimpleNamespace(reply_text=AsyncMock())
        update = SimpleNamespace(
            effective_chat=SimpleNamespace(id=424242, type="private"),
            message=msg,
        )
        ctx = SimpleNamespace(application=SimpleNamespace())

        with patch.object(modes_mod, "spawn_interactive_agy", return_value=fake_child), \
             patch.object(modes_mod, "save_sessions", side_effect=RuntimeError(f"boom {secret}")):
            await modes_mod.cmd_interactive(update, ctx)

        fake_child.close.assert_called_once_with(force=True)
        self.assertIsNone(session.interactive)
        self.assertEqual(session.mode, "print")
        err_text = msg.reply_text.await_args.args[0]
        self.assertNotIn(secret, err_text)
        self.assertIn("[REDACTED_TOKEN]", err_text)

    async def test_browse_mount_rejects_non_dev_paths(self):
        BROWSE_CACHE["badtok"] = "/tmp/not-a-device"
        BROWSE_CACHE["travtok"] = "/dev/../tmp/evil"
        try:
            for tok in ("badtok", "travtok"):
                query = SimpleNamespace(
                    data=f"br:mnt:{tok}",
                    answer=AsyncMock(),
                    message=SimpleNamespace(reply_text=AsyncMock()),
                )
                update = SimpleNamespace(
                    effective_chat=SimpleNamespace(id=424242, type="private"),
                    callback_query=query,
                )
                with patch.object(browse_mod.asyncio, "create_subprocess_exec", AsyncMock()) as exec_mock:
                    await browse_mod.on_browse_callback(update, SimpleNamespace())
                exec_mock.assert_not_awaited()
                query.answer.assert_awaited_once_with("Invalid block device path.", show_alert=True)
        finally:
            BROWSE_CACHE.pop("badtok", None)
            BROWSE_CACHE.pop("travtok", None)


class EnvStorePermissionTests(unittest.TestCase):
    def test_write_env_sets_0600_mode(self):
        if os.name != "posix":
            self.skipTest("POSIX permissions test")
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            with patch.object(env_store, "ENV_FILE", env_path):
                env_store.write_env("DUMMY_KEY", "dummy_value")
                self.assertEqual(stat.S_IMODE(env_path.stat().st_mode), 0o600)
                env_store.write_env("DUMMY_KEY", "updated")
                self.assertEqual(stat.S_IMODE(env_path.stat().st_mode), 0o600)


if __name__ == "__main__":
    unittest.main()
