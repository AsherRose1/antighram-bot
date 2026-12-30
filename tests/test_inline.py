"""Inline mode tests: allowlist gate, quota card, handler answers."""

import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456789:TEST_TOKEN_NOT_REAL_123456789012345")
os.environ.setdefault("TELEGRAM_ALLOWED_CHAT_IDS", "424242")

from agy_bot.handlers import inline as inline_mod


def fake_update(user_id, query=""):
    q = SimpleNamespace(
        query=query,
        from_user=SimpleNamespace(id=user_id),
        answer=AsyncMock(),
    )
    return SimpleNamespace(inline_query=q), q


def fake_context():
    ctx = MagicMock()
    ctx.application.bot_data = {}
    return ctx


class InlineGateTests(unittest.IsolatedAsyncioTestCase):
    def test_allowed(self):
        self.assertTrue(inline_mod.inline_user_allowed(424242))

    def test_denied(self):
        self.assertFalse(inline_mod.inline_user_allowed(999999))
        self.assertFalse(inline_mod.inline_user_allowed(None))

    async def test_non_allowlisted_gets_empty_personal_uncached(self):
        update, q = fake_update(999999, "status")
        await inline_mod.on_inline_query(update, fake_context())
        q.answer.assert_awaited_once_with([], cache_time=0, is_personal=True)

    async def test_allowlisted_status_cards(self):
        update, q = fake_update(424242, "status")
        orig = inline_mod._quota_data
        inline_mod._quota_data = AsyncMock(return_value={
            "groups": [{"name": "Gemini", "buckets": [
                {"name": "5-hour", "remaining_fraction": 0.5,
                 "reset_time": "2999-01-01T06:22:00Z"},
            ]}],
        })
        try:
            await inline_mod.on_inline_query(update, fake_context())
        finally:
            inline_mod._quota_data = orig
        args, kwargs = q.answer.await_args
        self.assertEqual(kwargs, {"cache_time": 0, "is_personal": True})
        self.assertEqual([r.id for r in args[0]], ["quota", "session", "health"])

    async def test_prompt_result_first_for_text_query(self):
        update, q = fake_update(424242, "what is 2+2?")
        orig = inline_mod._quota_data
        inline_mod._quota_data = AsyncMock(return_value=None)
        try:
            await inline_mod.on_inline_query(update, fake_context())
        finally:
            inline_mod._quota_data = orig
        results = q.answer.await_args[0][0]
        self.assertEqual(results[0].id, "prompt")
        self.assertIsNotNone(results[0].reply_markup)


class QuotaCardTests(unittest.TestCase):
    def test_resets_first_format(self):
        text = inline_mod.render_quota_card({
            "groups": [{"name": "Gemini", "buckets": [
                {"name": "Weekly", "remaining_fraction": 1.0,
                 "reset_time": "2999-12-31T18:59:00Z"},
            ]}],
        })
        # resets ... · 100%, reset before percentage
        self.assertRegex(text, r"resets [^·]+· 100%")

    def test_missing_reset_time(self):
        text = inline_mod.render_quota_card({
            "groups": [{"name": "Gemini", "buckets": [
                {"name": "5-hour", "remaining_fraction": 0.25},
            ]}],
        })
        self.assertIn("25%", text)


class InlineDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def test_format_inline_response_never_splits_html_entities(self):
        import re
        response = "<&>" * 2000
        html_text, raw_full = inline_mod._format_inline_response("check", response)
        self.assertLessEqual(len(html_text), inline_mod._MAX_INLINE_TEXT)
        self.assertIn("<&>", raw_full)
        # No dangling '&' outside valid HTML entities.
        stripped = re.sub(r"&(?:lt|gt|amp|quot|#x27);", "", html_text)
        self.assertNotIn("&", stripped)

    async def test_deliver_fallback_chunks_without_splitting_entities_and_plain_fallback(self):
        import re
        sent = []

        async def fake_send(**kw):
            sent.append(kw)
            if len(sent) == 1 and kw.get("parse_mode") == "HTML":
                raise RuntimeError("bad html")

        ctx = MagicMock()
        ctx.bot.send_message = AsyncMock(side_effect=fake_send)
        raw = "<&>" * 2500
        html_text, raw_full = inline_mod._format_inline_response("prompt", raw)
        await inline_mod._deliver(ctx, 424242, None, html_text, raw_fallback=raw_full)
        self.assertGreaterEqual(len(sent), 2)
        # First HTML attempt failed, so the immediate retry fell back to plain text.
        self.assertEqual(sent[0]["parse_mode"], "HTML")
        self.assertIsNone(sent[1]["parse_mode"])
        for call in sent[2:]:
            if call.get("parse_mode") == "HTML":
                stripped = re.sub(r"&(?:lt|gt|amp|quot|#x27);", "", call["text"])
                self.assertNotIn("&", stripped)


if __name__ == "__main__":
    unittest.main()
