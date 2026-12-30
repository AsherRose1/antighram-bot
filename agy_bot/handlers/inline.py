"""
agy_bot/handlers/inline.py — Telegram inline mode (@bot query anywhere).

Security model: inline queries carry no chat, so authorization is by
from_user.id against the same allowlist (for a private chat the chat ID
equals the user ID). Non-allowlisted users always get empty results.
All answers are is_personal=True, cache_time=0, so nothing is shared
or cached server-side by Telegram.

Empty/"status" query -> quota / session / health cards (tap to send).
Any other query -> "Ask agy" article; when chosen (requires inline
feedback enabled in @BotFather), the prompt runs in the current
session and the inline message is edited with the answer. If the
inline message cannot be edited, the answer goes to the bot's
private chat instead.
"""

import asyncio
import html
import os
import time
from datetime import datetime, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InputTextMessageContent,
    Update,
)
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

from agy_bot.config import ALLOWED_CHAT_IDS, log, redact_secrets
from agy_bot.health.health import probe_system_health
from agy_bot.rendering.text import split_html_escaped
from agy_bot.session import SESSIONS, ChatSession, save_sessions
from agy_bot.usage.usage import fetch_usage_data, make_progress_bar
from agy_bot.workspace.resolver import get_default_workspace

# Keep strong references to background prompt tasks.
_BACKGROUND_TASKS = set()

_STATUS_KEYWORDS = {"status", "quota", "session", "health", "usage"}
_MAX_INLINE_TEXT = 3900


def inline_user_allowed(user_id: Optional[int]) -> bool:
    """Fail-closed: only allowlisted user IDs may use inline mode."""
    return user_id is not None and user_id in ALLOWED_CHAT_IDS


def _display_tz():
    name = os.environ.get("AGY_DISPLAY_TIMEZONE", "America/New_York")
    try:
        return ZoneInfo(name)
    except Exception:
        return timezone.utc


def format_reset_time(reset_time) -> str:
    """'resets 1:22 AM' (within 24h) or 'resets Dec 31, 1:59 PM'."""
    if not reset_time:
        return ""
    try:
        dt = datetime.fromisoformat(str(reset_time).replace("Z", "+00:00"))
    except ValueError:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    local = dt.astimezone(_display_tz())
    within_day = dt.timestamp() - time.time() < 24 * 3600
    if within_day:
        return "resets " + local.strftime("%-I:%M %p")
    return "resets " + local.strftime("%b %-d, %-I:%M %p")


def render_quota_card(data: Optional[dict]) -> str:
    lines = ["📊 <b>Quota</b>"]
    groups = (data or {}).get("groups") or []
    if not groups:
        raw = (data or {}).get("raw_text") or "No quota data available."
        lines.append(f"<pre>{html.escape(str(raw)[:1500])}</pre>")
        return "\n".join(lines)
    for group in groups:
        for b in group.get("buckets") or []:
            name = b.get("name") or "Limit"
            try:
                frac = float(b.get("remaining_fraction"))
            except (TypeError, ValueError):
                frac = 0.0
            frac = max(0.0, min(1.0, frac))
            pct = int(round(frac * 100))
            emoji = "🟢" if pct >= 50 else ("🟡" if pct >= 20 else "🔴")
            reset = format_reset_time(b.get("reset_time"))
            if not reset:
                desc = b.get("description") or ""
                if "refresh in" in desc:
                    reset = "refreshes in" + desc.split("refresh in", 1)[1].rstrip(".")
                elif frac >= 0.999:
                    reset = "fully available"
            head = f"{reset} · {pct}%" if reset else f"{pct}%"
            lines.append(
                f"{emoji} <b>{html.escape(str(name))}:</b> {html.escape(head)}"
            )
            lines.append(f"<code>[{make_progress_bar(frac)}]</code>")
    return "\n".join(lines)


def render_session_card(session: Optional[ChatSession]) -> str:
    if session is None:
        return (
            "💬 <b>Session</b>\n"
            f"• Workspace: <code>{html.escape(get_default_workspace())}</code>\n"
            "• No active session yet"
        )
    conv = session.conversation_id
    conv_label = f"{conv[:8]}…" if conv else "none (fresh)"
    state = "⏳ busy" if session.busy else "🟢 idle"
    return (
        "💬 <b>Session</b>\n"
        f"• Workspace: <code>{html.escape(session.workspace)}</code>\n"
        f"• Model: <code>{html.escape(session.model or 'default')}</code>\n"
        f"• Conversation: <code>{html.escape(conv_label)}</code>\n"
        f"• Mode: {html.escape(session.mode)} · {state}"
    )


def render_health_card() -> str:
    h = probe_system_health()
    return (
        "🩺 <b>Health</b>\n"
        f"• Uptime: <code>{h['uptime_formatted']}</code>\n"
        f"• {h['rss_label']}: <code>{h['rss_mb']} MB</code>\n"
        f"• Load: <code>{h['load1']:.2f}, {h['load5']:.2f}, {h['load15']:.2f}</code>\n"
        f"• Disk: <code>{h['free_gb']} GB free</code> ({h['used_pct']}% used)"
    )


async def _quota_data(context, workspace: str) -> Optional[dict]:
    """Cache-first quota fetch; inline queries must answer fast."""
    server = context.application.bot_data.get("webapp_server")
    cache = getattr(server, "quota_cache", None)
    if cache is not None:
        snap = cache.snapshot()
        if snap.get("data"):
            cache.ensure_background_refresh(workspace)
            return snap["data"]
        try:
            snap = await asyncio.wait_for(cache.refresh_now(workspace), timeout=12)
            return snap.get("data")
        except Exception as exc:
            log.warning("Inline quota refresh failed: %s", redact_secrets(str(exc)))
            return None
    try:
        return await fetch_usage_data(workspace, timeout=12)
    except Exception as exc:
        log.warning("Inline quota fetch failed: %s", redact_secrets(str(exc)))
        return None


def _article(result_id: str, title: str, description: str, text: str,
             reply_markup=None) -> InlineQueryResultArticle:
    return InlineQueryResultArticle(
        id=result_id,
        title=title,
        description=description,
        input_message_content=InputTextMessageContent(
            text[:_MAX_INLINE_TEXT],
            parse_mode=ParseMode.HTML,
        ),
        reply_markup=reply_markup,
    )


async def on_inline_query(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.inline_query
    if query is None:
        return
    user_id = query.from_user.id if query.from_user else None
    if not inline_user_allowed(user_id):
        # Empty, personal, uncached: leak nothing, not even existence of data.
        await query.answer([], cache_time=0, is_personal=True)
        return

    session = SESSIONS.get(user_id)
    workspace = session.workspace if session else get_default_workspace()
    text = (query.query or "").strip()

    results = []
    if text and text.lower() not in _STATUS_KEYWORDS:
        # Reply markup is required for Telegram to include
        # inline_message_id in the chosen-result update, which is how
        # the answer gets edited into this message.
        markup = InlineKeyboardMarkup(
            [[InlineKeyboardButton("⏳ Working…", callback_data="inline:noop")]]
        )
        results.append(_article(
            "prompt",
            f"Ask agy: {text[:60]}",
            "Runs in current workspace/session; answer edits this message",
            f"🤖 <b>Asking agy…</b>\n{html.escape(text[:1000])}",
            reply_markup=markup,
        ))

    quota_text = render_quota_card(await _quota_data(context, workspace))
    results.append(_article("quota", "📊 Quota", "5-hour + weekly limits",
                            quota_text))
    results.append(_article("session", "💬 Session",
                            "Workspace / model / conversation",
                            render_session_card(session)))
    results.append(_article("health", "🩺 Health", "Uptime / RSS / load",
                            render_health_card()))

    await query.answer(results, cache_time=0, is_personal=True)


def _extract_response(events) -> tuple:
    """Return (response_text, conversation_id) from stream-json events."""
    result = None
    for event in reversed(events):
        if event.get("event") == "result":
            result = event.get("result")
            break
    if not result:
        for event in reversed(events):
            if event.get("response") is not None:
                result = event
                break
    if not result:
        return "⚠️ agy finished, but no result was returned.", None
    response = str(result.get("response") or "")
    err = result.get("error")
    if err:
        err_text = err.get("message") or err.get("error") or str(err) \
            if isinstance(err, dict) else str(err)
        err_text = str(err_text).strip()
        if err_text:
            response = (response.rstrip() + "\n\n⚠️ agy error: " + err_text) \
                if response.strip() else "⚠️ agy error: " + err_text
    if not response.strip():
        response = "agy completed the request but returned no response text."
    return response, result.get("conversation_id")


async def _deliver(context, user_id: int, inline_message_id, text: str, *, raw_fallback: Optional[str] = None):
    """Edit the inline message; fall back to the bot's private chat."""
    if inline_message_id:
        try:
            await context.bot.edit_message_text(
                inline_message_id=inline_message_id,
                text=text[:_MAX_INLINE_TEXT],
                parse_mode=ParseMode.HTML,
            )
            return
        except Exception as exc:
            log.warning("Inline edit failed, falling back to private chat: %s",
                        redact_secrets(str(exc)))
    # Private-chat fallback: split safely without slicing HTML entities.
    if raw_fallback is not None:
        chunks = split_html_escaped(raw_fallback, max_len=_MAX_INLINE_TEXT)
    elif len(text) <= _MAX_INLINE_TEXT:
        chunks = [text]
    else:
        chunks = split_html_escaped(html.unescape(text), max_len=_MAX_INLINE_TEXT)
    for chunk in chunks:
        try:
            await context.bot.send_message(
                chat_id=user_id, text=chunk, parse_mode=ParseMode.HTML,
            )
        except Exception:
            await context.bot.send_message(
                chat_id=user_id, text=html.unescape(chunk)[:_MAX_INLINE_TEXT], parse_mode=None,
            )


def _format_inline_response(prompt: str, response: str) -> tuple[str, str]:
    """Return (html_text, raw_text) fitting within _MAX_INLINE_TEXT without splitting HTML entities."""
    head_raw = f"🤖 {prompt[:500]}\n\n"
    full_raw = head_raw + response
    head_html = f"🤖 {html.escape(prompt[:500])}\n\n"
    suffix = "\n… (truncated)"
    html_full = head_html + html.escape(response)
    if len(html_full) <= _MAX_INLINE_TEXT:
        return html_full, full_raw

    budget = max(0, _MAX_INLINE_TEXT - len(head_html) - len(suffix))
    lo, hi = 0, min(len(response), budget)
    best = 0
    while lo <= hi:
        mid = (lo + hi) // 2
        if len(html.escape(response[:mid])) <= budget:
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    return head_html + html.escape(response[:best]) + suffix, full_raw


async def _run_inline_prompt(context, session: ChatSession, prompt: str,
                             inline_message_id):
    from agy_bot.agy.print_mode import run_stream_print_mode_sync
    from agy_bot.conversation.history import record_conversation

    try:
        loop = asyncio.get_running_loop()
        events = await loop.run_in_executor(
            None, run_stream_print_mode_sync, session, prompt, None, None,
        )
        if session.print_stop_requested:
            await _deliver(context, session.chat_id, inline_message_id,
                           "🛑 Stopped.")
            return
        response, conversation_id = _extract_response(events)
        if conversation_id:
            session.conversation_id = conversation_id
            save_sessions()
            record_conversation(
                chat_id=session.chat_id,
                conv_id=conversation_id,
                prompt=prompt,
                workspace=session.workspace,
                model=session.model,
            )
        text, raw_full = _format_inline_response(prompt, response)
        await _deliver(context, session.chat_id, inline_message_id, text, raw_fallback=raw_full)
    except Exception as exc:
        log.exception("Inline prompt failed")
        try:
            await _deliver(
                context, session.chat_id, inline_message_id,
                "⚠️ agy error:\n" + html.escape(redact_secrets(str(exc))[:1000]),
            )
        except Exception:
            pass
    finally:
        session.busy = False
        session.print_child = None
        session.print_stop_requested = False
        session.print_task = None


async def on_chosen_inline_result(update: Update,
                                  context: ContextTypes.DEFAULT_TYPE):
    chosen = update.chosen_inline_result
    if chosen is None:
        return
    user_id = chosen.from_user.id if chosen.from_user else None
    if not inline_user_allowed(user_id):
        return
    if chosen.result_id != "prompt":
        return
    prompt = (chosen.query or "").strip()
    if not prompt:
        return

    session = SESSIONS.get(user_id)
    if session is None:
        session = ChatSession(chat_id=user_id, workspace=get_default_workspace())
        SESSIONS[user_id] = session
        save_sessions()

    if session.busy or session.mode == "interactive":
        reason = ("⏳ Busy with a previous request — inline prompt not run."
                  if session.busy else
                  "⚠️ Interactive session active — inline prompt not run. "
                  "Use /plain first.")
        await _deliver(context, user_id, chosen.inline_message_id, reason)
        try:
            await context.bot.send_message(chat_id=user_id, text=reason)
        except Exception:
            pass
        return

    # Set busy before create_task (same race guard as on_text).
    session.busy = True
    session.print_stop_requested = False
    task = asyncio.create_task(
        _run_inline_prompt(context, session, prompt, chosen.inline_message_id)
    )
    session.print_task = task
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)
