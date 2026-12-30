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

from typing import List, Optional, Tuple

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
    error as tg_error,
)
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

from agy_bot.config import AGY_BIN, child_env, kill_process_group, log, redact_secrets
from agy_bot.session import (
    SESSIONS,
    ChatSession,
    get_chat_lock,
    save_sessions,
    teardown_session,
)
from agy_bot.rendering.text import update_allowed
from agy_bot.workspace.resolver import get_default_workspace
from agy_bot.conversation.history import (
    HISTORY_PAGE_SIZE,
    MAX_HISTORY_ITEMS,
    discover_brain_conversations,
    load_conversations,
    merge_conversations,
    render_conversations_markup,
    save_conversations,
    valid_conv_id_or_prefix,
)


def _find_local_meta(saved: List[dict], conv_id: str, chat_id: Optional[int]) -> Optional[dict]:
    for c in saved:
        if not isinstance(c, dict) or c.get("id") != conv_id:
            continue
        if chat_id is not None and c.get("chat_id") not in (None, chat_id):
            continue
        return c
    return None


async def load_merged_conversations(
    workspace: str,
    *,
    chat_id: Optional[int] = None,
    active_conv_id: Optional[str] = None,
    limit: int = MAX_HISTORY_ITEMS,
    fetch_fn=None,
) -> Tuple[List[dict], int, Optional[str]]:
    """Load merged chat history (CLI-first with local JSON + brain fallback)."""
    saved_local = load_conversations()
    cli_convos: Optional[List[dict]] = None
    brain_convos: Optional[List[dict]] = None
    warning: Optional[str] = None
    fetcher = fetch_saved_conversations if fetch_fn is None else fetch_fn

    try:
        cli_convos = await fetcher(workspace)
    except Exception as exc:
        warning = redact_secrets(str(exc))[:200] or "agy CLI unavailable"
        log.warning("Conversation CLI list failed: %s", warning)
        brain_convos = discover_brain_conversations(limit=max(limit, 50))

    items, total = merge_conversations(
        saved_local,
        cli_convos=cli_convos,
        brain_convos=brain_convos,
        chat_id=chat_id,
        active_conv_id=active_conv_id,
        limit=limit,
    )
    return items, total, warning


async def validate_conversation_for_switch(
    conv_id: str,
    workspace: str,
    *,
    chat_id: Optional[int] = None,
    fetch_fn=None,
) -> Tuple[bool, Optional[dict], Optional[dict]]:
    """Check whether `conv_id` currently exists before switching.

    When `agy conversations list` succeeds, it is authoritative so externally
    deleted/stale IDs are rejected. If CLI listing fails, falls back to local
    JSON and brain discovery.

    Returns (exists, local_meta, cli_entry).
    """
    saved_local = load_conversations()
    matched_meta = _find_local_meta(saved_local, conv_id, chat_id)
    fetcher = fetch_saved_conversations if fetch_fn is None else fetch_fn

    try:
        cli_saved = await fetcher(workspace)
    except Exception as exc:
        log.warning(
            "Could not validate conv %s via CLI: %s",
            conv_id[:12],
            redact_secrets(str(exc))[:200],
        )
        known_ids = {
            c.get("id")
            for c in saved_local
            if isinstance(c, dict)
            and c.get("id")
            and (chat_id is None or c.get("chat_id") in (None, chat_id))
        }
        known_ids.update(
            c.get("id") for c in discover_brain_conversations(limit=50) if c.get("id")
        )
        return conv_id in known_ids, matched_meta, None

    cli_entry = next((c for c in cli_saved if c.get("id") == conv_id), None)
    return cli_entry is not None, matched_meta, cli_entry


def _parse_page_arg(raw: str) -> Optional[int]:
    if not raw or not raw.isdigit():
        return None
    return int(raw)


def _page_for_conv(convos: List[dict], conv_id: Optional[str]) -> int:
    if not conv_id:
        return 0
    for idx, c in enumerate(convos):
        if c.get("id") == conv_id:
            return idx // HISTORY_PAGE_SIZE
    return 0


async def _edit_history_message(query, text: str, markup: InlineKeyboardMarkup, context_label: str) -> None:
    try:
        await query.edit_message_text(
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
        )
    except tg_error.BadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            log.warning("Failed to edit message in %s: %s", context_label, redact_secrets(str(exc)))
    except Exception as exc:
        log.warning("Unexpected error in %s: %s", context_label, redact_secrets(str(exc)))


async def cmd_conversations(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    chat_id = update_allowed(update)
    if chat_id is None or not update.message:
        return

    session = SESSIONS.get(chat_id)
    current_conv_id = session.conversation_id if session else None
    workspace = session.workspace if session else get_default_workspace()

    convos, total, warning = await load_merged_conversations(
        workspace,
        chat_id=chat_id,
        active_conv_id=current_conv_id,
    )
    tg_warning = "Using local cache — agy CLI list unavailable" if warning else None
    text, markup = render_conversations_markup(
        chat_id=chat_id,
        current_conv_id=current_conv_id,
        convos=convos,
        total=total,
        page=0,
        warning=tg_warning,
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

    data = query.data or ""
    is_readonly = (
        data == "conv_refresh"
        or data.startswith("conv_refresh:")
        or data.startswith("conv_page:")
    )

    if session.busy and not is_readonly:
        await query.answer(
            "A request is still running. Use /stop first.",
            show_alert=True,
        )
        return

    if data.startswith("conv_page:"):
        page = _parse_page_arg(data.split(":", 1)[1].strip())
        if page is None:
            await query.answer("Invalid page.", show_alert=True)
            return
        convos, total, warning = await load_merged_conversations(
            session.workspace,
            chat_id=chat_id,
            active_conv_id=session.conversation_id,
        )
        total_pages = max(1, (len(convos) + HISTORY_PAGE_SIZE - 1) // HISTORY_PAGE_SIZE)
        clamped = max(0, min(page, total_pages - 1))
        await query.answer(f"Page {clamped + 1}/{total_pages}")
        tg_warning = "Using local cache — agy CLI list unavailable" if warning else None
        text, markup = render_conversations_markup(
            chat_id=chat_id,
            current_conv_id=session.conversation_id,
            convos=convos,
            total=total,
            page=clamped,
            warning=tg_warning,
        )
        await _edit_history_message(query, text, markup, "conv_page")
        return

    if data == "conv_new":
        lock = get_chat_lock(chat_id)
        if lock.locked():
            await query.answer(
                "A request is still running. Use /stop first.",
                show_alert=True,
            )
            return
        async with lock:
            if session.busy:
                await query.answer(
                    "A request is still running. Use /stop first.",
                    show_alert=True,
                )
                return
            if session.conversation_id is None and not session.interactive and session.mode != "interactive":
                await query.answer("Already in a fresh chat context!")
                return
            if session.interactive or session.mode == "interactive":
                teardown_session(session)
                session.interactive = None
                session.mode = "print"
            session.conversation_id = None
            save_sessions()

        await query.answer("Started new chat!")
        convos, total, warning = await load_merged_conversations(
            session.workspace,
            chat_id=chat_id,
            active_conv_id=None,
        )
        tg_warning = "Using local cache — agy CLI list unavailable" if warning else None
        text, markup = render_conversations_markup(
            chat_id=chat_id,
            current_conv_id=None,
            convos=convos,
            total=total,
            page=0,
            warning=tg_warning,
            footer_html="\n\n✨ <i>New chat activated! Next message will start fresh.</i>",
        )
        await _edit_history_message(query, text, markup, "conv_new")
        return

    if data == "conv_refresh" or data.startswith("conv_refresh:"):
        page = 0
        if ":" in data:
            parsed = _parse_page_arg(data.split(":", 1)[1].strip())
            if parsed is not None:
                page = parsed
        await query.answer("Refreshed!")
        convos, total, warning = await load_merged_conversations(
            session.workspace,
            chat_id=chat_id,
            active_conv_id=session.conversation_id,
        )
        tg_warning = "Using local cache — agy CLI list unavailable" if warning else None
        text, markup = render_conversations_markup(
            chat_id=chat_id,
            current_conv_id=session.conversation_id,
            convos=convos,
            total=total,
            page=page,
            warning=tg_warning,
        )
        await _edit_history_message(query, text, markup, "conv_refresh")
        return

    if data.startswith("conv:"):
        conv_id = data.split(":", 1)[1].strip()
        if not valid_conv_id_or_prefix(conv_id):
            await query.answer("Invalid conversation ID.", show_alert=True)
            return
        if session.conversation_id == conv_id:
            await query.answer("This conversation is already active!")
            return

        exists, matched, cli_entry = await validate_conversation_for_switch(
            conv_id,
            session.workspace,
            chat_id=chat_id,
        )
        if not exists:
            await query.answer(
                "This conversation no longer exists. Refresh /history.",
                show_alert=True,
            )
            return

        lock = get_chat_lock(chat_id)
        if lock.locked():
            await query.answer(
                "A request is still running. Use /stop first.",
                show_alert=True,
            )
            return

        mode_note = ""
        ws_info = ""
        async with lock:
            if session.busy:
                await query.answer(
                    "A request is still running. Use /stop first.",
                    show_alert=True,
                )
                return
            if session.interactive or session.mode == "interactive":
                teardown_session(session)
                session.interactive = None
                session.mode = "print"
                mode_note = "\nℹ️ Interactive session closed; run /interactive to resume this conversation."

            session.conversation_id = conv_id
            if matched and matched.get("workspace") and os.path.isdir(matched["workspace"]):
                session.workspace = matched["workspace"]
                ws_info = f"\n📂 Workspace: <code>{html.escape(session.workspace)}</code>"
            save_sessions()

        await query.answer("Active conversation switched!")
        title = (
            (matched.get("title") if matched else None)
            or (cli_entry.get("title") if cli_entry else None)
            or conv_id[:8]
        )
        title = redact_secrets(str(title))
        convos, total, warning = await load_merged_conversations(
            session.workspace,
            chat_id=chat_id,
            active_conv_id=session.conversation_id,
        )
        tg_warning = "Using local cache — agy CLI list unavailable" if warning else None
        footer = (
            "\n\n✅ <b>Active conversation switched!</b>\n"
            f"<b>{html.escape(title)}</b> (<code>{html.escape(conv_id[:8])}</code>)"
            f"{ws_info}{mode_note}"
        )
        text, markup = render_conversations_markup(
            chat_id=chat_id,
            current_conv_id=session.conversation_id,
            convos=convos,
            total=total,
            page=_page_for_conv(convos, session.conversation_id),
            warning=tg_warning,
            footer_html=footer,
        )
        await _edit_history_message(query, text, markup, "conv select")
        return

    await query.answer("Invalid conversation action.", show_alert=True)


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
            f"<code>{html.escape(redact_secrets(str(exc)))}</code>",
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
            rc, output = 1, redact_secrets(str(exc))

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
