"""Unit tests for native draft ThinkingBubble, stopped_message_generation, and print_mode."""

import asyncio
import datetime
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from telegram import Update, error as tg_error
from telegram.ext import ApplicationHandlerStop

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456789:TEST_TOKEN_NOT_REAL_123456789012345")
os.environ.setdefault("TELEGRAM_ALLOWED_CHAT_IDS", "424242")

from agy_bot.agy import print_mode
from agy_bot.handlers import session_cmds
from agy_bot.rendering.thinking import (
    MAX_CONSECUTIVE_EDIT_ERRORS,
    MAX_DRAFT_LEN,
    ThinkingBubble,
    clear_active_drafts,
    format_html_status,
    format_rich_draft,
    get_active_draft,
    is_rich_draft_supported,
    next_draft_id,
    reset_rich_draft_support,
)
from agy_bot.session import ChatSession


class _FakeClock:
    def __init__(self, start=0.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds: float):
        self.now += seconds


class DraftLifecycleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        reset_rich_draft_support()
        clear_active_drafts()

    def tearDown(self):
        reset_rich_draft_support()
        clear_active_drafts()

    def test_unique_nonzero_draft_ids(self):
        ids = {next_draft_id() for _ in range(500)}
        self.assertEqual(len(ids), 500)
        self.assertTrue(all(isinstance(i, int) and i > 0 and i <= 0x7FFFFFFF for i in ids))

    def test_format_rich_and_html_escape_and_cap_length(self):
        evil_status = "⚡ <b>Running:</b> <code>echo &lt;/tg-thinking&gt;</code>"
        evil_stream = ("<tg-thinking>" * 300) + ("\nline < b & c" * 200)

        rich = format_rich_draft(evil_status, evil_stream, 7)
        self.assertTrue(rich.startswith("<tg-thinking>"))
        self.assertEqual(rich.count("<tg-thinking>"), 1)
        self.assertEqual(rich.count("</tg-thinking>"), 1)
        self.assertIn("· 7s</tg-thinking>", rich)
        self.assertLessEqual(len(rich), MAX_DRAFT_LEN)

        html_text, parse_mode = format_html_status(evil_status, evil_stream, 7)
        self.assertEqual(parse_mode, "HTML")
        self.assertLessEqual(len(html_text), MAX_DRAFT_LEN)
        self.assertIn("<blockquote>", html_text)
        self.assertTrue(html_text.endswith("</blockquote>"))
        self.assertNotIn("<tg-thinking>", html_text)

    async def test_rich_draft_streams_status_elapsed_and_can_stop(self):
        clock = _FakeClock(10.0)
        status = {"html": None, "stream": ""}
        rich_calls = []

        async def do_api_request(endpoint, api_kwargs=None):
            rich_calls.append((endpoint, api_kwargs))
            return True

        bot = SimpleNamespace(
            do_api_request=AsyncMock(side_effect=do_api_request),
            send_message_draft=AsyncMock(return_value=True),
            send_message=AsyncMock(),
            edit_message_text=AsyncMock(),
            delete_message=AsyncMock(),
        )
        session = ChatSession(chat_id=424242, workspace="/tmp")
        bubble = ThinkingBubble(
            bot,
            424242,
            session=session,
            edit_interval=0.1,
            min_edit_interval=0.05,
            keepalive_interval=20.0,
            render_fn=lambda e: format_html_status(status["html"], status["stream"], e),
            rich_render_fn=lambda e: format_rich_draft(status["html"], status["stream"], e),
            clock=clock,
        )

        did = await bubble.start()
        self.assertEqual(did, bubble.draft_id)
        self.assertEqual(bubble.mode, "rich")
        self.assertIsNotNone(get_active_draft(424242, bubble.draft_id))
        self.assertEqual(rich_calls[0][0], "sendRichMessageDraft")
        kw0 = rich_calls[0][1]
        self.assertEqual(kw0["chat_id"], 424242)
        self.assertEqual(kw0["draft_id"], bubble.draft_id)
        self.assertTrue(kw0["can_stop"])
        self.assertFalse(kw0["keep_on_stop"])
        self.assertEqual(kw0["rich_message"], {"markdown": "<tg-thinking>Thinking · 0s</tg-thinking>"})

        # Before elapsed advances, no extra update fires.
        await asyncio.sleep(0.03)
        self.assertEqual(len(rich_calls), 1)

        # Status change + elapsed tick updates the same draft_id.
        status["html"] = "⚡ <b>Running:</b> <code>ls -la</code>"
        status["stream"] = "Checking <files>..."
        clock.advance(4.0)
        bubble.notify()
        await asyncio.sleep(0.1)
        self.assertGreaterEqual(len(rich_calls), 2)
        kw1 = rich_calls[1][1]
        self.assertEqual(kw1["draft_id"], bubble.draft_id)
        self.assertTrue(kw1["can_stop"])
        self.assertFalse(kw1["keep_on_stop"])
        md1 = kw1["rich_message"]["markdown"]
        self.assertIn("<tg-thinking>⚡ Running: ls -la · 4s</tg-thinking>", md1)
        self.assertIn("&lt;files&gt;", md1)

        task = bubble.task
        await bubble.finish_delete()
        await bubble.finish_delete()  # idempotent
        self.assertTrue(task.done())
        self.assertIsNone(bubble.task)
        self.assertIsNone(get_active_draft(424242, bubble.draft_id))
        bot.send_message_draft.assert_not_awaited()
        bot.send_message.assert_not_awaited()
        bot.edit_message_text.assert_not_awaited()
        bot.delete_message.assert_not_awaited()

    async def test_rich_rejection_falls_back_to_plain_empty_then_status_and_remembers(self):
        clock = _FakeClock(0.0)
        plain_calls = []

        async def plain_draft(**kw):
            plain_calls.append(kw)
            return True

        bot = SimpleNamespace(
            do_api_request=AsyncMock(side_effect=tg_error.BadRequest("Method not supported")),
            send_message_draft=AsyncMock(side_effect=plain_draft),
            send_message=AsyncMock(),
            edit_message_text=AsyncMock(),
            delete_message=AsyncMock(),
        )
        session = ChatSession(chat_id=424242, workspace="/tmp")
        bubble = ThinkingBubble(
            bot,
            424242,
            session=session,
            edit_interval=0.08,
            min_edit_interval=0.04,
            keepalive_interval=20.0,
            render_fn=lambda e: format_html_status("📖 <b>Reading:</b> <code>a.py</code>", "", e),
            clock=clock,
        )
        await bubble.start()
        self.assertEqual(bubble.mode, "plain")
        self.assertFalse(is_rich_draft_supported())
        # First plain draft must be empty text (native Thinking placeholder) with can_stop=True.
        self.assertEqual(plain_calls[0]["text"], "")
        self.assertIsNone(plain_calls[0].get("parse_mode"))
        self.assertEqual(plain_calls[0]["api_kwargs"], {"can_stop": True, "keep_on_stop": False})

        # Next tick sends status text update on the same draft_id.
        clock.advance(2.0)
        await asyncio.sleep(0.14)
        self.assertGreaterEqual(len(plain_calls), 2)
        self.assertEqual(plain_calls[1]["draft_id"], bubble.draft_id)
        self.assertIn("Reading:", plain_calls[1]["text"])
        self.assertIn("2s", plain_calls[1]["text"])
        self.assertEqual(plain_calls[1]["parse_mode"], "HTML")
        self.assertEqual(plain_calls[1]["api_kwargs"], {"can_stop": True, "keep_on_stop": False})
        await bubble.finish_delete()

        # Second run in the same process skips sendRichMessageDraft completely.
        bot.do_api_request.reset_mock()
        plain_calls.clear()
        bubble2 = ThinkingBubble(bot, 424242, session=session, edit_interval=5.0, clock=clock)
        await bubble2.start()
        bot.do_api_request.assert_not_awaited()
        self.assertEqual(bubble2.mode, "plain")
        self.assertEqual(plain_calls[0]["text"], "")
        self.assertNotEqual(bubble2.draft_id, bubble.draft_id)
        await bubble2.finish_delete()
        bot.send_message.assert_not_awaited()

    async def test_plain_draft_retries_without_stop_params_if_rejected(self):
        calls = []

        async def plain_draft(**kw):
            calls.append(dict(kw))
            if kw.get("api_kwargs"):
                raise tg_error.BadRequest("Unknown parameter can_stop")
            return True

        bot = SimpleNamespace(
            do_api_request=AsyncMock(side_effect=tg_error.EndPointNotFound("404")),
            send_message_draft=AsyncMock(side_effect=plain_draft),
            send_message=AsyncMock(),
            edit_message_text=AsyncMock(),
            delete_message=AsyncMock(),
        )
        bubble = ThinkingBubble(bot, 424242, edit_interval=5.0)
        await bubble.start()
        self.assertEqual(bubble.mode, "plain")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["api_kwargs"], {"can_stop": True, "keep_on_stop": False})
        self.assertNotIn("api_kwargs", calls[1])
        await bubble.finish_delete()
        bot.send_message.assert_not_awaited()

    async def test_keepalive_refreshes_before_30s_expiry_even_when_unchanged(self):
        clock = _FakeClock(0.0)
        rich_calls = []

        bot = SimpleNamespace(
            do_api_request=AsyncMock(side_effect=lambda ep, api_kwargs=None: (rich_calls.append(api_kwargs) or True)),
            send_message_draft=AsyncMock(),
            send_message=AsyncMock(),
            edit_message_text=AsyncMock(),
            delete_message=AsyncMock(),
        )
        bubble = ThinkingBubble(
            bot,
            424242,
            edit_interval=0.05,
            min_edit_interval=0.02,
            keepalive_interval=20.0,
            # Static renderer so content never changes on its own.
            rich_render_fn=lambda e: "<tg-thinking>Still thinking</tg-thinking>",
            clock=clock,
        )
        await bubble.start()
        self.assertEqual(len(rich_calls), 1)

        # Advance 10s: unchanged and under keepalive -> no-op suppressed.
        clock.advance(10.0)
        await asyncio.sleep(0.12)
        self.assertEqual(len(rich_calls), 1)

        # Advance past 20s (well before Telegram's 30s expiry) -> keepalive refreshes!
        clock.advance(10.5)
        await asyncio.sleep(0.12)
        self.assertEqual(len(rich_calls), 2)
        self.assertEqual(rich_calls[1]["draft_id"], bubble.draft_id)
        await bubble.finish_delete()

    async def test_notify_throttling_coalesces_updates(self):
        status = {"label": "initial"}
        rich_calls = []

        bot = SimpleNamespace(
            do_api_request=AsyncMock(side_effect=lambda ep, api_kwargs=None: (
                rich_calls.append(api_kwargs["rich_message"]["markdown"]) or True
            )),
            send_message_draft=AsyncMock(),
            send_message=AsyncMock(),
            edit_message_text=AsyncMock(),
            delete_message=AsyncMock(),
        )
        bubble = ThinkingBubble(
            bot,
            424242,
            edit_interval=5.0,
            min_edit_interval=0.08,
            keepalive_interval=20.0,
            rich_render_fn=lambda e: f"<tg-thinking>{status['label']} · {e}s</tg-thinking>",
        )
        await bubble.start()
        status["label"] = "step1"
        bubble.notify()
        await asyncio.sleep(0.02)
        status["label"] = "step2"
        bubble.notify()
        await asyncio.sleep(0.14)
        await bubble.finish_delete()

        # Initial + one coalesced update showing step2.
        self.assertEqual(len(rich_calls), 2)
        self.assertIn("step2", rich_calls[1])

    async def test_handles_retry_after_timedelta_and_int(self):
        clock = _FakeClock(0.0)
        call_count = 0

        async def rich_side_effect(ep, api_kwargs=None):
            nonlocal call_count
            call_count += 1
            if call_count == 2:
                raise tg_error.RetryAfter(datetime.timedelta(seconds=5))
            if call_count == 3:
                raise tg_error.RetryAfter(3)
            return True

        bot = SimpleNamespace(
            do_api_request=AsyncMock(side_effect=rich_side_effect),
            send_message_draft=AsyncMock(),
            send_message=AsyncMock(),
            edit_message_text=AsyncMock(),
            delete_message=AsyncMock(),
        )
        bubble = ThinkingBubble(
            bot,
            424242,
            edit_interval=0.08,
            min_edit_interval=0.04,
            keepalive_interval=20.0,
            clock=clock,
        )
        await bubble.start()
        self.assertEqual(call_count, 1)
        clock.advance(2.0)
        await asyncio.sleep(0.14)
        self.assertEqual(call_count, 2)
        self.assertAlmostEqual(bubble._backoff_until, 7.5, places=3)

        # Still inside backoff -> no extra call.
        clock.advance(2.0)  # now = 4.0
        await asyncio.sleep(0.12)
        self.assertEqual(call_count, 2)

        # Integer RetryAfter form.
        clock.advance(4.0)  # now = 8.0
        await bubble._do_rich_update("<tg-thinking>Thinking · 8s</tg-thinking>")
        self.assertEqual(call_count, 3)
        self.assertAlmostEqual(bubble._backoff_until, 11.5, places=3)
        await bubble.finish_delete()

    async def test_fallback_to_edited_bubble_only_when_all_drafts_fail(self):
        clock = _FakeClock(0.0)
        edits = []
        deleted = []
        bot = SimpleNamespace(
            do_api_request=AsyncMock(side_effect=tg_error.BadRequest("no rich")),
            send_message_draft=AsyncMock(side_effect=tg_error.BadRequest("no drafts")),
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=101)),
            edit_message_text=AsyncMock(side_effect=lambda **kw: edits.append(kw)),
            delete_message=AsyncMock(side_effect=lambda **kw: deleted.append(kw)),
        )
        session = ChatSession(chat_id=424242, workspace="/tmp")
        bubble = ThinkingBubble(
            bot,
            424242,
            session=session,
            edit_interval=0.08,
            min_edit_interval=0.04,
            clock=clock,
        )
        mid = await bubble.start()
        self.assertEqual(mid, 101)
        self.assertEqual(bubble.mode, "bubble")
        self.assertIsNone(get_active_draft(424242, bubble.draft_id))
        bot.send_message.assert_awaited_once_with(424242, "Thinking · 0s", parse_mode=None)

        clock.advance(3.0)
        await asyncio.sleep(0.14)
        self.assertGreaterEqual(len(edits), 1)
        self.assertEqual(edits[0]["text"], "Thinking · 3s")

        await bubble.finish_delete()
        await bubble.finish_delete()
        self.assertEqual(deleted, [{"chat_id": 424242, "message_id": 101}])

    async def test_caps_consecutive_draft_errors_and_handles_start_race(self):
        clock = _FakeClock(0.0)
        bot = SimpleNamespace(
            do_api_request=AsyncMock(side_effect=[True] + [tg_error.NetworkError("boom")] * MAX_CONSECUTIVE_EDIT_ERRORS),
            send_message_draft=AsyncMock(),
            send_message=AsyncMock(),
            edit_message_text=AsyncMock(),
            delete_message=AsyncMock(),
        )
        bubble = ThinkingBubble(bot, 424242, edit_interval=5.0, clock=clock)
        await bubble.start()
        for _ in range(MAX_CONSECUTIVE_EDIT_ERRORS):
            clock.advance(1.0)
            await bubble._do_rich_update("<tg-thinking>x</tg-thinking>")
        self.assertFalse(bubble._editable)
        await bubble.finish_delete()

        # Race: finish_delete while rich draft start is in flight -> no task, unregistered.
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_rich(ep, api_kwargs=None):
            started.set()
            await release.wait()
            return True

        bot_race = SimpleNamespace(
            do_api_request=AsyncMock(side_effect=slow_rich),
            send_message_draft=AsyncMock(),
            send_message=AsyncMock(),
            edit_message_text=AsyncMock(),
            delete_message=AsyncMock(),
        )
        session = ChatSession(chat_id=424242, workspace="/tmp")
        b_race = ThinkingBubble(bot_race, 424242, session=session)
        start_task = asyncio.create_task(b_race.start())
        await started.wait()
        await b_race.finish_delete()
        release.set()
        self.assertIsNone(await start_task)
        self.assertIsNone(b_race.task)
        self.assertIsNone(get_active_draft(424242, b_race.draft_id))
        bot_race.delete_message.assert_not_awaited()


class StoppedMessageGenerationHandlerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        reset_rich_draft_support()
        clear_active_drafts()
        session_cmds.SESSIONS.clear()

    def tearDown(self):
        reset_rich_draft_support()
        clear_active_drafts()
        session_cmds.SESSIONS.clear()

    def _stopped_update(self, chat_id: int, draft_id: int, *, chat_type="private", from_user=None):
        payload = {
            "chat": {"id": chat_id, "type": chat_type},
            "draft_id": draft_id,
        }
        if from_user is not None:
            payload["from"] = from_user
        return Update.de_json(
            {"update_id": 99, "stopped_message_generation": payload},
            None,
        )

    async def test_allowlisted_matching_draft_triggers_shared_stop_path(self):
        bot = SimpleNamespace(
            do_api_request=AsyncMock(return_value=True),
            send_message_draft=AsyncMock(),
            send_message=AsyncMock(),
            edit_message_text=AsyncMock(),
            delete_message=AsyncMock(),
        )
        child = SimpleNamespace(pid=55555, isalive=MagicMock(return_value=False), terminate=MagicMock(), close=MagicMock())
        session = ChatSession(chat_id=424242, workspace="/tmp", busy=True, print_child=child)
        bubble = ThinkingBubble(bot, 424242, session=session, edit_interval=5.0)
        await bubble.start()

        update = self._stopped_update(424242, bubble.draft_id)
        with patch.object(session_cmds, "request_print_stop", wraps=session_cmds.request_print_stop) as spy_stop, \
             patch.object(session_cmds, "kill_print_child", return_value=False) as spy_kill:
            with self.assertRaises(ApplicationHandlerStop):
                await session_cmds.on_stopped_message_generation(update, SimpleNamespace())

        spy_stop.assert_called_once_with(session)
        spy_kill.assert_called_once_with(session)
        self.assertTrue(bubble.closed)
        self.assertIsNone(bubble.task)
        self.assertIsNone(get_active_draft(424242, bubble.draft_id))

    async def test_unauthorized_chat_and_unauthorized_from_do_nothing(self):
        bot = SimpleNamespace(
            do_api_request=AsyncMock(return_value=True),
            send_message_draft=AsyncMock(),
            send_message=AsyncMock(),
            edit_message_text=AsyncMock(),
            delete_message=AsyncMock(),
        )
        session = ChatSession(chat_id=424242, workspace="/tmp", busy=True)
        bubble = ThinkingBubble(bot, 424242, session=session, edit_interval=5.0)
        await bubble.start()

        # Unauthorized chat_id.
        bad_chat = self._stopped_update(999999, bubble.draft_id)
        with patch.object(session_cmds, "request_print_stop") as spy_stop:
            with self.assertRaises(ApplicationHandlerStop):
                await session_cmds.on_stopped_message_generation(bad_chat, SimpleNamespace())
            # Authorized chat_id but non-private chat_type.
            group_upd = self._stopped_update(424242, bubble.draft_id, chat_type="group")
            with self.assertRaises(ApplicationHandlerStop):
                await session_cmds.on_stopped_message_generation(group_upd, SimpleNamespace())
            # Authorized chat_id but unauthorized from.id.
            bad_from = self._stopped_update(424242, bubble.draft_id, from_user={"id": 888888})
            with self.assertRaises(ApplicationHandlerStop):
                await session_cmds.on_stopped_message_generation(bad_from, SimpleNamespace())
            # Missing chat.type with mismatched from.id must still be denied.
            no_type = Update.de_json(
                {
                    "update_id": 99,
                    "stopped_message_generation": {
                        "chat": {"id": 424242},
                        "from": {"id": 888888},
                        "draft_id": bubble.draft_id,
                    },
                },
                None,
            )
            with self.assertRaises(ApplicationHandlerStop):
                await session_cmds.on_stopped_message_generation(no_type, SimpleNamespace())

        spy_stop.assert_not_called()
        self.assertFalse(bubble.closed)
        self.assertIsNotNone(get_active_draft(424242, bubble.draft_id))
        await bubble.finish_delete()

    async def test_mismatched_draft_id_does_nothing(self):
        bot = SimpleNamespace(
            do_api_request=AsyncMock(return_value=True),
            send_message_draft=AsyncMock(),
            send_message=AsyncMock(),
            edit_message_text=AsyncMock(),
            delete_message=AsyncMock(),
        )
        session = ChatSession(chat_id=424242, workspace="/tmp", busy=True)
        bubble = ThinkingBubble(bot, 424242, session=session, edit_interval=5.0)
        await bubble.start()

        wrong_upd = self._stopped_update(424242, bubble.draft_id + 123)
        bool_upd = self._stopped_update(424242, True)  # type: ignore[arg-type]
        with patch.object(session_cmds, "request_print_stop") as spy_stop:
            with self.assertRaises(ApplicationHandlerStop):
                await session_cmds.on_stopped_message_generation(wrong_upd, SimpleNamespace())
            with self.assertRaises(ApplicationHandlerStop):
                await session_cmds.on_stopped_message_generation(bool_upd, SimpleNamespace())

        spy_stop.assert_not_called()
        self.assertFalse(bubble.closed)
        await bubble.finish_delete()

    async def test_non_stopped_update_passes_through(self):
        normal = Update.de_json(
            {
                "update_id": 100,
                "message": {
                    "message_id": 1,
                    "date": 1700000000,
                    "chat": {"id": 424242, "type": "private"},
                    "text": "hello",
                },
            },
            None,
        )
        # Must return normally without raising ApplicationHandlerStop.
        result = await session_cmds.on_stopped_message_generation(normal, SimpleNamespace())
        self.assertIsNone(result)

    async def test_cmd_stop_uses_shared_request_print_stop(self):
        msg = SimpleNamespace(reply_text=AsyncMock())
        update = SimpleNamespace(
            effective_chat=SimpleNamespace(id=424242, type="private"),
            message=msg,
        )
        session = ChatSession(chat_id=424242, workspace="/tmp", busy=True)
        session_cmds.SESSIONS[424242] = session
        with patch.object(session_cmds, "request_print_stop", return_value="stopping") as spy:
            await session_cmds.cmd_stop(update, SimpleNamespace())
        spy.assert_called_once_with(session)
        msg.reply_text.assert_awaited_once_with("🛑 Stopping current request…")


class PrintModeDraftIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        reset_rich_draft_support()
        clear_active_drafts()
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = self.tmp.name

    def tearDown(self):
        reset_rich_draft_support()
        clear_active_drafts()
        self.tmp.cleanup()

    def _make_app(self, do_api_request=None, send_message_draft=None, send_message=None,
                  edit_message_text=None, delete_message=None):
        bot = SimpleNamespace(
            send_chat_action=AsyncMock(),
            do_api_request=do_api_request or AsyncMock(return_value=True),
            send_message_draft=send_message_draft or AsyncMock(return_value=True),
            send_message=send_message or AsyncMock(return_value=SimpleNamespace(message_id=42)),
            edit_message_text=edit_message_text or AsyncMock(),
            delete_message=delete_message or AsyncMock(),
        )
        return SimpleNamespace(bot=bot), bot

    async def test_success_streams_draft_and_finalizes_without_edit_or_delete(self):
        call_order = []

        async def do_api(endpoint, api_kwargs=None):
            call_order.append(("draft", endpoint, api_kwargs["rich_message"]["markdown"]))
            return True

        app, bot = self._make_app(do_api_request=AsyncMock(side_effect=do_api))
        session = ChatSession(chat_id=424242, workspace=self.ws)

        def fake_sync(sess, prompt, event_cb, raw_sink):
            event_cb({"event": "init"})
            event_cb({
                "event": "step_update",
                "step_update": {"state": "ACTIVE", "step_type": "tool", "tool_name": "run_command"},
            })
            return [{"event": "result", "result": {"response": "All done!", "model": "test-model"}}]

        async def fake_send_final(app_, cid, response, model, duration, images=None):
            call_order.append(("final", response))

        with patch.object(print_mode, "run_stream_print_mode_sync", side_effect=fake_sync), \
             patch.object(print_mode, "send_final_response", side_effect=fake_send_final), \
             patch.object(print_mode, "find_involved_images", return_value=[]):
            await print_mode.handle_print_message(app, session, "hello")

        self.assertEqual(call_order[0][0], "draft")
        self.assertEqual(call_order[0][1], "sendRichMessageDraft")
        self.assertIn("<tg-thinking>Thinking · 0s</tg-thinking>", call_order[0][2])
        self.assertEqual(call_order[-1], ("final", "All done!"))
        bot.send_message.assert_not_awaited()
        bot.edit_message_text.assert_not_awaited()
        bot.delete_message.assert_not_awaited()
        self.assertFalse(session.busy)
        self.assertIsNone(session.print_task)

    async def test_stop_sends_new_message_not_edit(self):
        app, bot = self._make_app()
        session = ChatSession(chat_id=424242, workspace=self.ws)

        def fake_sync(sess, prompt, event_cb, raw_sink):
            sess.print_stop_requested = True
            return []

        with patch.object(print_mode, "run_stream_print_mode_sync", side_effect=fake_sync):
            await print_mode.handle_print_message(app, session, "long task")

        bot.do_api_request.assert_awaited()
        bot.edit_message_text.assert_not_awaited()
        bot.delete_message.assert_not_awaited()
        bot.send_message.assert_awaited_once_with(
            chat_id=424242,
            text="🛑 Stopped.",
            parse_mode=None,
        )
        self.assertFalse(session.busy)
        self.assertFalse(session.print_stop_requested)

    async def test_early_stop_sends_no_draft_or_message(self):
        app, bot = self._make_app()
        session = ChatSession(chat_id=424242, workspace=self.ws, print_stop_requested=True)

        await print_mode.handle_print_message(app, session, "cancelled early")
        bot.do_api_request.assert_not_awaited()
        bot.send_message_draft.assert_not_awaited()
        bot.send_message.assert_not_awaited()
        bot.edit_message_text.assert_not_awaited()
        self.assertFalse(session.busy)

    async def test_timeout_and_stop_race_finalize_via_send_message(self):
        app, bot = self._make_app()
        session = ChatSession(chat_id=424242, workspace=self.ws)

        def fake_timeout(sess, prompt, event_cb, raw_sink):
            raise TimeoutError("agy exceeded limit")

        with patch.object(print_mode, "run_stream_print_mode_sync", side_effect=fake_timeout):
            await print_mode.handle_print_message(app, session, "slow")

        bot.edit_message_text.assert_not_awaited()
        self.assertIn("agy exceeded limit", bot.send_message.await_args.kwargs["text"])
        self.assertFalse(session.busy)

        bot.send_message.reset_mock()

        def fake_timeout_with_stop(sess, prompt, event_cb, raw_sink):
            sess.print_stop_requested = True
            raise TimeoutError("agy exceeded limit")

        with patch.object(print_mode, "run_stream_print_mode_sync", side_effect=fake_timeout_with_stop):
            await print_mode.handle_print_message(app, session, "slow")

        bot.edit_message_text.assert_not_awaited()
        self.assertEqual(bot.send_message.await_args.kwargs["text"], "🛑 Stopped.")
        self.assertFalse(session.busy)

    async def test_exception_sends_redacted_error_via_send_message(self):
        secret = "123456789:TEST_TOKEN_NOT_REAL_123456789012345"
        app, bot = self._make_app()
        session = ChatSession(chat_id=424242, workspace=self.ws)

        def fake_boom(sess, prompt, event_cb, raw_sink):
            raise RuntimeError(f"boom {secret}")

        with patch.object(print_mode, "run_stream_print_mode_sync", side_effect=fake_boom):
            await print_mode.handle_print_message(app, session, "boom")

        sent = bot.send_message.await_args.kwargs["text"]
        bot.edit_message_text.assert_not_awaited()
        self.assertIn("agy error", sent)
        self.assertNotIn(secret, sent)
        self.assertFalse(session.busy)

    async def test_no_result_sends_new_message(self):
        app, bot = self._make_app()
        session = ChatSession(chat_id=424242, workspace=self.ws)

        with patch.object(print_mode, "run_stream_print_mode_sync", return_value=[]):
            await print_mode.handle_print_message(app, session, "empty")

        sent = bot.send_message.await_args.kwargs["text"]
        bot.edit_message_text.assert_not_awaited()
        self.assertIn("no result was returned", sent)
        self.assertFalse(session.busy)

    async def test_no_result_redacts_secrets_in_tail(self):
        secret = "123456789:TEST_TOKEN_NOT_REAL_123456789012345"
        app, bot = self._make_app()
        session = ChatSession(chat_id=424242, workspace=self.ws)

        def fake_sync(sess, prompt, event_cb, raw_sink):
            raw_sink.append(f"error calling https://api.telegram.org/bot{secret}/sendMessage")
            return []

        with patch.object(print_mode, "run_stream_print_mode_sync", side_effect=fake_sync):
            await print_mode.handle_print_message(app, session, "empty")

        sent = bot.send_message.await_args.kwargs["text"]
        self.assertNotIn(secret, sent)
        self.assertIn("[REDACTED_TOKEN]", sent)

    async def test_cancelled_task_cleans_up_registry_and_resets_busy(self):
        app, bot = self._make_app()
        session = ChatSession(chat_id=424242, workspace=self.ws)
        entered = asyncio.Event()

        async def hang(*args, **kwargs):
            entered.set()
            await asyncio.sleep(10)

        loop = asyncio.get_running_loop()
        with patch.object(loop, "run_in_executor", side_effect=hang):
            task = asyncio.create_task(print_mode.handle_print_message(app, session, "hang"))
            await entered.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        bot.delete_message.assert_not_awaited()
        self.assertFalse(session.busy)
        self.assertIsNone(session.print_task)
        from agy_bot.rendering import thinking as thinking_mod
        self.assertEqual(thinking_mod._ACTIVE_DRAFTS, {})


if __name__ == "__main__":
    unittest.main()
