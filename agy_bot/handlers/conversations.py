"""
agy_bot/handlers/conversations.py — /conversations list & resume,
/delete conversation deletion.
"""

import asyncio
import html
import os
import re
import secrets
import time

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
    error as tg_error,
)
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

from agy_bot.config import AGY_BIN, child_env, kill_process_group, log
from agy_bot.session import SESSIONS, ChatSession, save_sessions, teardown_session
from agy_bot.rendering.text import update_allowed
from agy_bot.workspace.resolver import get_default_workspace
from agy_bot.conversation.history import (
    discover_brain_conversations,
    render_conversations_markup,
    load_conversations,
    save_conversations,
)


async def cmd_conversations(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    chat_id = update_allowed(update)
    if chat_id is None or not update.message:
        return

    session = SESSIONS.get(chat_id)
    current_conv_id = session.conversation_id if session else None

    text, markup = render_conversations_markup(
        chat_id=chat_id,
        current_conv_id=current_conv_id,
    )

    await update.message.reply_text(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=markup,
    )


async def on_conversation_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    query = update.callback_query
    if not query:
        return

    chat_id = update_allowed(update)
    if chat_id is None:
        await query.answer("Unauthorized", show_alert=True)
        return

    session = SESSIONS.get(chat_id)
    if not session:
        session = ChatSession(
            chat_id=chat_id,
            workspace=get_default_workspace(),
        )
        SESSIONS[chat_id] = session

    data = query.data

    if session.busy and data != "conv_refresh":
        await query.answer(
            "A request is still running. Use /stop first.",
            show_alert=True,
        )
        return

    if data == "conv_new":
        if session.conversation_id is None:
            await query.answer("Already in a fresh chat context!")
            return
        await query.answer("Started new chat!")

        if session.interactive:
            from agy_bot.session import teardown_session
            teardown_session(session)
            session.interactive = None
            session.mode = "print"
        session.conversation_id = None
        save_sessions()

        text, markup = render_conversations_markup(
            chat_id=chat_id,
            current_conv_id=None,
        )
        try:
            await query.edit_message_text(
                text + "\n\n✨ <i>New chat activated! Next message will start fresh.</i>",
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
            )
        except tg_error.BadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                log.warning(f"Failed to edit message in conv_new: {exc}")
        except Exception as exc:
            log.warning(f"Unexpected error in conv_new: {exc}")
        return

    if data == "conv_refresh":
        await query.answer("Refreshed!")
        text, markup = render_conversations_markup(
            chat_id=chat_id,
            current_conv_id=session.conversation_id,
        )
        try:
            await query.edit_message_text(
                text,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
            )
        except tg_error.BadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                log.warning(f"Failed to edit message in conv_refresh: {exc}")
        except Exception as exc:
            log.warning(f"Unexpected error in conv_refresh: {exc}")
        return

    if data.startswith("conv:"):
        conv_id = data.split(":", 1)[1].strip()
        if not valid_conv_id_or_prefix(conv_id):
            await query.answer("Invalid conversation ID.", show_alert=True)
            return
        if session.conversation_id == conv_id:
            await query.answer("This conversation is already active!")
            return

        convos = load_conversations()
        matched = next((c for c in convos if c.get("id") == conv_id), None)
        known_ids = {c.get("id") for c in convos if c.get("id")}
        if conv_id not in known_ids:
            known_ids.update(c.get("id") for c in discover_brain_conversations(limit=50))
        if conv_id not in known_ids:
            try:
                saved = await fetch_saved_conversations(session.workspace)
                known_ids.update(c.get("id") for c in saved)
            except Exception as exc:
                log.warning("Could not validate conv %s: %s", conv_id[:12], exc)
        if conv_id not in known_ids:
            await query.answer("Unknown conversation. Refresh /conversations.", show_alert=True)
            return

        mode_note = ""
        if session.interactive or session.mode == "interactive":
            teardown_session(session)
            session.interactive = None
            session.mode = "print"
            mode_note = "\nℹ️ Interactive session closed; run /interactive to resume this conversation."

        session.conversation_id = conv_id
        ws_info = ""
        if matched and matched.get("workspace") and os.path.isdir(matched["workspace"]):
            session.workspace = matched["workspace"]
            ws_info = f"\n📂 Workspace: <code>{html.escape(session.workspace)}</code>"
        save_sessions()
        await query.answer("Active conversation switched!")

        text, markup = render_conversations_markup(
            chat_id=chat_id,
            current_conv_id=session.conversation_id,
        )
        try:
            await query.edit_message_text(
                text + f"\n\n✅ <b>Active conversation switched!</b>{ws_info}{mode_note}",
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
            )
        except tg_error.BadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                log.warning(f"Failed to edit message in conv select: {exc}")
        except Exception as exc:
            log.warning(f"Unexpected error in conv select: {exc}")
        return


# ============================================================================
# /DELETE
# ============================================================================
#
# Deletion is permanent (agy conversations clean has no undo), so every
# path goes through a confirmation button carrying a one-time nonce with
# an expiry, same pattern as the permission flow. The pending entry is
# popped on first use: a stale or replayed button can never delete.

DELETE_CONFIRM_TTL = 600  # seconds

# nonce -> {"chat_id", "conv_id", "title", "created_at"}
_pending_deletes = {}

# Conversation IDs are UUIDs; accept a full ID or a hex prefix of one.
# Anything else is rejected before it reaches argv (single element, no
# shell, but validate anyway so flags can never be smuggled in).
_CONV_ID_RE = re.compile(r"^[0-9a-fA-F][0-9a-fA-F-]{3,35}$")

# One row of `agy conversations list`:
#   <uuid>  608.0 KB  2026-12-24 19:52  idle    Tell me about...
_LIST_ROW_RE = re.compile(
    r"^([0-9a-fA-F-]{36})\s+"
    r"(\d+(?:\.\d+)?\s*[KMGT]?B)\s+"
    r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2})\s+"
    r"(\S+)\s+"
    r"(.*)$"
)


def parse_conversations_list(output: str):
    """Parse `agy conversations list` output into dicts, newest first."""
    convos = []
    for line in output.splitlines():
        m = _LIST_ROW_RE.match(line.strip())
        if not m:
            continue
        convos.append(
            {
                "id": m.group(1),
                "size": m.group(2),
                "modified": m.group(3),
                "status": m.group(4),
                "title": m.group(5).strip() or "(untitled)",
            }
        )
    convos.sort(key=lambda c: c["modified"], reverse=True)
    return convos


def valid_conv_id_or_prefix(value: str) -> bool:
    return bool(_CONV_ID_RE.match(value)) and not value.endswith("-")


async def _run_agy_conversations(args, workspace: str, timeout: float):
    """Run `agy conversations <args>`; return (returncode, combined output)."""
    proc = await asyncio.create_subprocess_exec(
        AGY_BIN,
        "conversations",
        *args,
        cwd=workspace if workspace and os.path.isdir(workspace) else None,
        env=child_env(),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=(os.name == "posix"),
    )
    try:
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(), timeout=timeout
        )
    except asyncio.TimeoutError:
        await kill_process_group(proc)
        raise RuntimeError(
            f"agy conversations {' '.join(args)} timed out after {timeout:.0f}s"
        )
    out = stdout.decode("utf-8", errors="replace").strip()
    err = stderr.decode("utf-8", errors="replace").strip()
    combined = "\n".join(part for part in (out, err) if part)
    return proc.returncode, combined


async def fetch_saved_conversations(workspace: str):
    """All saved conversations via the CLI, newest first. Raises on error."""
    rc, output = await _run_agy_conversations(
        ["list", "--limit", "0", "--sort", "age"], workspace, timeout=30.0
    )
    if rc != 0:
        raise RuntimeError(output[-500:] or f"agy exited with code {rc}")
    return parse_conversations_list(output)


def _delete_confirmation(conv: dict, chat_id: int, session):
    """Build (text, markup) for the delete-confirmation prompt."""
    # Drop expired pendings so the dict cannot grow unbounded.
    now = time.time()
    for nonce in [
        n
        for n, p in _pending_deletes.items()
        if now - p["created_at"] > DELETE_CONFIRM_TTL
    ]:
        _pending_deletes.pop(nonce, None)

    nonce = secrets.token_hex(4)
    _pending_deletes[nonce] = {
        "chat_id": chat_id,
        "conv_id": conv["id"],
        "title": conv["title"],
        "created_at": now,
    }

    active_note = ""
    if session and session.conversation_id == conv["id"]:
        active_note = (
            "\n\n⚠️ <b>This is your active conversation.</b> Deleting it "
            "clears the session binding; your next message starts fresh."
        )
    elif conv.get("status") == "active":
        active_note = (
            "\n\n⚠️ This conversation is marked <b>active</b> in another "
            "agy process."
        )

    text = (
        "🗑 <b>Delete this conversation permanently?</b>\n\n"
        f"<b>{html.escape(conv['title'])}</b>\n"
        f"ID: <code>{html.escape(conv['id'])}</code>\n"
        f"Modified: {html.escape(conv['modified'])} · "
        f"{html.escape(conv['size'])}"
        f"{active_note}\n\n"
        "<i>This cannot be undone. Workspace files are not touched.</i>"
    )
    markup = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "🗑 Delete", callback_data=f"delconf:{nonce}:yes"
                ),
                InlineKeyboardButton(
                    "Cancel", callback_data=f"delconf:{nonce}:no"
                ),
            ]
        ]
    )
    return text, markup


async def cmd_delete(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    chat_id = update_allowed(update)
    if chat_id is None or not update.message:
        return

    session = SESSIONS.get(chat_id)
    if session and session.busy:
        await update.message.reply_text(
            "⏳ A request is still running. Use /stop first, then /delete."
        )
        return

    workspace = session.workspace if session else get_default_workspace()
    args = context.args or []

    if len(args) > 1:
        await update.message.reply_text(
            "Usage: /delete — pick from a list, or /delete <id-or-prefix>."
        )
        return

    try:
        convos = await fetch_saved_conversations(workspace)
    except Exception as exc:
        await update.message.reply_text(
            "⚠️ Could not list conversations:\n"
            f"<code>{html.escape(str(exc))}</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    if args:
        wanted = args[0].strip()
        if not valid_conv_id_or_prefix(wanted):
            await update.message.reply_text(
                "That doesn't look like a conversation ID or prefix. "
                "Use /delete with no arguments to pick from a list."
            )
            return
        matches = [
            c for c in convos if c["id"].lower().startswith(wanted.lower())
        ]
        if not matches:
            await update.message.reply_text(
                f"No saved conversation matches <code>{html.escape(wanted)}</code>.",
                parse_mode=ParseMode.HTML,
            )
            return
        if len(matches) > 1:
            lines = "\n".join(
                f"• <code>{html.escape(c['id'])}</code> — "
                f"{html.escape(c['title'])}"
                for c in matches[:10]
            )
            await update.message.reply_text(
                "That prefix matches more than one conversation; "
                f"use a longer prefix:\n{lines}",
                parse_mode=ParseMode.HTML,
            )
            return
        text, markup = _delete_confirmation(matches[0], chat_id, session)
        await update.message.reply_text(
            text, parse_mode=ParseMode.HTML, reply_markup=markup
        )
        return

    if not convos:
        await update.message.reply_text("No saved conversations to delete.")
        return

    buttons = []
    for c in convos[:10]:
        is_active = bool(session and session.conversation_id == c["id"])
        label = f"🗑 {c['title']}"
        if is_active:
            label += " [active]"
        label += f" · {c['modified'][5:]} · {c['size']}"
        if len(label) > 60:
            label = label[:59] + "…"
        buttons.append(
            [InlineKeyboardButton(label, callback_data=f"delpick:{c['id']}")]
        )

    await update.message.reply_text(
        "🗑 <b>Delete a conversation</b>\n\n"
        "Tap one to delete it. You'll be asked to confirm — "
        "deletion is permanent.\n\n"
        f"<i>Showing {min(len(convos), 10)} of {len(convos)}, newest first. "
        "For an older one: /delete &lt;id-or-prefix&gt; "
        "(IDs are in /conversations).</i>",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(buttons),
    )


async def on_delete_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    query = update.callback_query
    if not query:
        return

    # Authorize the presser, never an ID carried inside callback_data.
    chat_id = update_allowed(update)
    if chat_id is None:
        await query.answer("Not authorized.", show_alert=True)
        return

    session = SESSIONS.get(chat_id)
    data = query.data or ""

    if data.startswith("delpick:"):
        conv_id = data.split(":", 1)[1].strip()
        if not valid_conv_id_or_prefix(conv_id):
            await query.answer("Invalid conversation.", show_alert=True)
            return
        if session and session.busy:
            await query.answer(
                "A request is still running. Use /stop first.",
                show_alert=True,
            )
            return
        workspace = session.workspace if session else get_default_workspace()
        try:
            convos = await fetch_saved_conversations(workspace)
        except Exception as exc:
            await query.answer("Could not list conversations.", show_alert=True)
            log.warning(f"delete pick list failed: {exc}")
            return
        matched = next((c for c in convos if c["id"] == conv_id), None)
        if matched is None:
            await query.answer(
                "That conversation no longer exists.", show_alert=True
            )
            return
        text, markup = _delete_confirmation(matched, chat_id, session)
        await query.answer()
        try:
            await query.edit_message_text(
                text, parse_mode=ParseMode.HTML, reply_markup=markup
            )
        except tg_error.BadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                log.warning(f"Failed to edit message in delpick: {exc}")
        return

    if data.startswith("delconf:"):
        try:
            _, nonce, action = data.split(":")
        except ValueError:
            await query.answer("Invalid button.", show_alert=True)
            return

        # Check validity and busy BEFORE popping so tapping Delete while busy
        # does not burn the confirmation nonce.
        pending = _pending_deletes.get(nonce)
        if (
            pending is None
            or pending["chat_id"] != chat_id
            or time.time() - pending["created_at"] > DELETE_CONFIRM_TTL
        ):
            _pending_deletes.pop(nonce, None)
            await query.answer(
                "This confirmation has expired. Run /delete again.",
                show_alert=True,
            )
            return

        if action == "yes" and session and session.busy:
            await query.answer(
                "A request is still running. Use /stop first, then tap Delete again.",
                show_alert=True,
            )
            return

        # One-time: pop before acting so replays/stale buttons are inert.
        pending = _pending_deletes.pop(nonce, None)
        if pending is None:
            await query.answer(
                "This confirmation has expired. Run /delete again.",
                show_alert=True,
            )
            return

        if action != "yes":
            await query.answer("Cancelled.")
            try:
                await query.edit_message_text(
                    "Deletion cancelled — nothing was deleted."
                )
            except Exception:
                pass
            return

        conv_id = pending["conv_id"]
        workspace = session.workspace if session else get_default_workspace()
        await query.answer("Deleting…")
        try:
            rc, output = await _run_agy_conversations(
                ["clean", "--yes", conv_id], workspace, timeout=60.0
            )
        except Exception as exc:
            rc, output = 1, str(exc)

        if rc != 0:
            log.warning(f"agy conversations clean failed rc={rc}: {output[:500]}")
            try:
                await query.edit_message_text(
                    "⚠️ Delete failed:\n"
                    f"<code>{html.escape(output[-800:] or 'unknown error')}</code>",
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                pass
            return

        # Drop it from the bot's own history so /conversations does not
        # offer a ghost, and unbind the session if it was active.
        save_conversations(
            [c for c in load_conversations() if c.get("id") != conv_id]
        )
        cleared = ""
        if session and session.conversation_id == conv_id:
            # Mirror the conversation-switch path: a live interactive
            # PTY would otherwise keep running (and re-saving) the
            # deleted conversation.
            note = ""
            if session.interactive or session.mode == "interactive":
                teardown_session(session)
                session.interactive = None
                session.mode = "print"
                note = " Interactive session closed."
            session.conversation_id = None
            save_sessions()
            cleared = (
                "\n\nThat was your active conversation; the session is "
                "cleared and your next message starts fresh." + note
            )

        try:
            await query.edit_message_text(
                "🗑 <b>Deleted:</b> "
                f"{html.escape(pending['title'])}\n"
                f"<code>{html.escape(conv_id)}</code>{cleared}",
                parse_mode=ParseMode.HTML,
            )
        except Exception as exc:
            log.warning(f"Failed to edit message after delete: {exc}")
        return
