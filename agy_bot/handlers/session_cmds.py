"""
agy_bot/handlers/session_cmds.py — Session lifecycle commands.

/start, /new, /stop, the plain-text message router, and fallback handlers.
"""

import asyncio
from collections.abc import Mapping
import html
import os
import signal
import time

from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import ApplicationHandlerStop, ContextTypes

from agy_bot.config import ALLOWED_CHAT_IDS, redact_secrets
from agy_bot.session import (
    SESSIONS, ChatSession, teardown_session,
    kill_print_child, save_sessions,
)
from agy_bot.rendering.text import chat_allowed, update_allowed
from agy_bot.rendering.thinking import get_active_draft
from agy_bot.handlers.models import validate_model_name
from agy_bot.workspace.history import remember_workspace
from agy_bot.workspace.resolver import get_default_workspace, resolve_target_workspace
from agy_bot.agy.print_mode import handle_print_message

# Keep strong references to background print-mode tasks so Python cannot
# garbage-collect them mid-run.
_BACKGROUND_TASKS = set()


# ============================================================================
# /START
# ============================================================================

async def cmd_start(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    chat = getattr(update, "effective_chat", None)
    msg = update.message
    if not chat or not msg:
        return
    chat_id = update_allowed(update)
    if chat_id is None:
        if chat.type == "private":
            await msg.reply_text("Not authorized for this bot.")
        return

    args = context.args or []

    raw_ws = args[0] if args else None
    if raw_ws:
        resolved, attempted = resolve_target_workspace(raw_ws, os.path.expanduser("~"))
        if not resolved or not os.path.isdir(resolved):
            await msg.reply_text(
                f"⚠️ Directory does not exist (not created):\n"
                f"<code>{html.escape(attempted or raw_ws)}</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        workspace = resolved
    else:
        workspace = get_default_workspace()
        os.makedirs(workspace, exist_ok=True)

    raw_model = " ".join(args[1:]).strip() if len(args) > 1 else None
    model = None
    if raw_model:
        canonical, err = await validate_model_name(raw_model)
        if err:
            await msg.reply_text(err)
            return
        model = canonical

    remember_workspace(workspace)

    old = SESSIONS.get(chat_id)

    if old and old.busy:
        await msg.reply_text(
            "⏳ A request is still running. Use /stop first."
        )
        return

    # Stop previous interactive session.
    teardown_session(old)

    SESSIONS[chat_id] = ChatSession(
        chat_id=chat_id,
        workspace=workspace,
        model=model,
    )
    save_sessions()

    message = (
        "✅ <b>Session ready</b>\n\n"
        f"📂 <code>{html.escape(workspace)}</code>\n"
    )

    if model:

        message += (
            f"🤖 <code>{html.escape(model)}</code>\n"
        )

    message += (
        "\n"
        "Mode: <b>PRINT</b>\n"
        "Normal messages run through headless agy "
        "with automatic tool approval.\n\n"
        "• /new — Start a new chat context\n"
        "• /conversations (or /history) — View & resume previous chats\n"
        "• /browse or /workspaces — Switch folders\n"
        "• /cd &lt;path&gt; &amp; /pwd — Directory navigation\n"
        "• /default — View or set default workspace\n"
        "• /sh &lt;cmd&gt; — Run desktop terminal commands\n"
        "• /interactive — Live approval mode\n"
        "• /help — Full command list"
    )

    await update.message.reply_text(
        message,
        parse_mode=ParseMode.HTML,
    )


# ============================================================================
# /NEW (START NEW CONVERSATION)
# ============================================================================

async def cmd_new(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    chat_id = update_allowed(update)
    if chat_id is None or not update.message:
        return

    session = SESSIONS.get(chat_id)
    if session and session.busy:
        await update.message.reply_text(
            "⏳ A request is still running. Use /stop first, then /new."
        )
        return
    if not session:
        session = ChatSession(
            chat_id=chat_id,
            workspace=get_default_workspace(),
        )
        SESSIONS[chat_id] = session

    if session.interactive:
        teardown_session(session)
        session.interactive = None
        session.mode = "print"

    old_conv_id = session.conversation_id
    session.conversation_id = None
    save_sessions()

    text = (
        "✨ <b>New chat started!</b>\n\n"
        f"📂 Workspace: <code>{html.escape(session.workspace)}</code>\n"
    )
    if session.model:
        text += f"🤖 Model: <code>{html.escape(session.model)}</code>\n"
    if old_conv_id:
        text += f"Detached previous conversation: <code>{html.escape(old_conv_id[:8])}…</code>\n"

    text += "\n<i>Your next message will start a fresh conversation.</i>"

    await update.message.reply_text(
        text,
        parse_mode=ParseMode.HTML,
    )


# ============================================================================
# /STOP & NATIVE DRAFT STOP BUTTON
# ============================================================================


def _is_valid_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def request_print_stop(session: ChatSession) -> str:
    """Stop an active print-mode run with captured-child/pgid SIGKILL escalation.

    Returns:
        "stopping"  if a live child was signaled or an early print_task is active
        "no_child"  if the session appeared busy with no live child or task
        "idle"      if no print-mode run is active
    """
    if not (session.busy or session.print_child):
        return "idle"

    session.print_stop_requested = True
    target_child = session.print_child
    target_pid = getattr(target_child, "pid", None) if target_child else None
    target_pgid = None
    if target_pid and os.name == "posix":
        try:
            target_pgid = os.getpgid(target_pid)
        except Exception:
            target_pgid = None

    killed = kill_print_child(session)
    if killed and target_child is not None:
        # Escalate to SIGKILL only for the exact child/pgid captured
        # at stop time; never kill a run started after this stop.
        async def _force_kill(child_ref, pgid_ref):
            await asyncio.sleep(3)
            # Escalate against the captured process group even if
            # the leader already died on SIGTERM (or the print
            # loop cleared print_child): a descendant ignoring
            # SIGTERM must not survive stop. The pgid was
            # captured at stop time, so this can never target a
            # run started after this stop.
            if pgid_ref and os.name == "posix":
                try:
                    if pgid_ref == os.getpgid(0):
                        return
                    os.killpg(pgid_ref, 0)
                except ProcessLookupError:
                    return
                except PermissionError:
                    pass  # group exists, just not ours to signal-check
                except Exception:
                    pass
                else:
                    try:
                        os.killpg(pgid_ref, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    except Exception:
                        pass
                    return
            if session.print_child is not child_ref:
                return
            if hasattr(child_ref, "isalive") and not child_ref.isalive():
                return
            try:
                child_ref.close(force=True)
            except Exception:
                pass

        kill_task = asyncio.create_task(_force_kill(target_child, target_pgid))
        _BACKGROUND_TASKS.add(kill_task)
        kill_task.add_done_callback(_BACKGROUND_TASKS.discard)
        return "stopping"

    if session.print_task and not session.print_task.done():
        # Early stop before print_child was assigned: keep busy=True
        # and print_stop_requested=True so run_stream_print_mode_sync
        # aborts before spawning and finally clears busy.
        return "stopping"

    session.busy = False
    session.print_stop_requested = False
    return "no_child"


async def on_stopped_message_generation(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    """Handle Telegram's ``stopped_message_generation`` update from draft Stop buttons.

    PTB 22.8 does not expose a typed field for this update, so it lands in
    ``update.api_kwargs``. Non-matching updates return immediately so normal
    handlers continue processing them.
    """
    api_kwargs = getattr(update, "api_kwargs", None)
    if not isinstance(api_kwargs, Mapping) or "stopped_message_generation" not in api_kwargs:
        return

    payload = api_kwargs.get("stopped_message_generation")
    if not isinstance(payload, Mapping):
        raise ApplicationHandlerStop

    chat = payload.get("chat")
    if not isinstance(chat, Mapping):
        raise ApplicationHandlerStop
    chat_id = chat.get("id")
    chat_type = chat.get("type")
    if not _is_valid_int(chat_id) or not chat_allowed(chat_id, chat_type):
        raise ApplicationHandlerStop

    # If sender info is included by Telegram, verify it is also allowlisted
    # and matches the private chat_id (drafts only exist in private chats).
    sender = payload.get("from")
    if isinstance(sender, Mapping):
        sender_id = sender.get("id")
        if sender_id is not None:
            if not _is_valid_int(sender_id) or sender_id not in ALLOWED_CHAT_IDS:
                raise ApplicationHandlerStop
            if sender_id != chat_id:
                raise ApplicationHandlerStop
    eff_user = getattr(update, "effective_user", None)
    if eff_user is not None:
        eff_uid = getattr(eff_user, "id", None)
        if not _is_valid_int(eff_uid) or eff_uid not in ALLOWED_CHAT_IDS:
            raise ApplicationHandlerStop
        if eff_uid != chat_id:
            raise ApplicationHandlerStop

    draft_id = payload.get("draft_id")
    if not _is_valid_int(draft_id) or draft_id == 0:
        raise ApplicationHandlerStop

    entry = get_active_draft(chat_id, draft_id)
    if entry is None or entry.bubble.closed:
        raise ApplicationHandlerStop

    # Trigger stop synchronously before awaiting stop_task so a race with
    # run completion cannot accidentally stop a newly started next run.
    if entry.session is not None and not entry.session.print_stop_requested:
        request_print_stop(entry.session)
    await entry.bubble.stop_task()
    raise ApplicationHandlerStop


async def cmd_stop(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    chat_id = update_allowed(update)
    if chat_id is None or not update.message:
        return

    session = SESSIONS.get(chat_id)

    if not session:

        await update.message.reply_text(
            "No active session."
        )

        return

    # Mid-run print mode: kill the child, keep the session.
    # handle_print_message clears busy/print_child in its finally.
    status = request_print_stop(session)
    if status == "stopping":
        await update.message.reply_text(
            "🛑 Stopping current request…"
        )
        return
    if status == "no_child":
        await update.message.reply_text(
            "🛑 Stopped (no live child process found)."
        )
        return

    # Interactive: end the PTY, keep workspace/model/conversation.
    if session.interactive:
        teardown_session(session)
        session.interactive = None
        session.mode = "print"
        save_sessions()
        await update.message.reply_text(
            "🛑 Interactive session stopped. Back to print mode."
        )
        return

    # Idle: clear the session entirely (previous behaviour).
    SESSIONS.pop(chat_id, None)
    teardown_session(session)
    save_sessions()

    await update.message.reply_text(
        "🛑 Session stopped."
    )


# ============================================================================
# NORMAL TEXT & FALLBACKS
# ============================================================================

async def on_unknown_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    chat_id = update_allowed(update)
    if chat_id is None or not update.message:
        return
    await update.message.reply_text(
        "Unknown command. Tap /help to see available commands."
    )


async def on_unsupported_message(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    chat_id = update_allowed(update)
    if chat_id is None or not update.message:
        return
    await update.message.reply_text(
        "Only text messages, commands, photos, and documents are supported right now "
        "(stickers and voice notes aren't forwarded to agy)."
    )


async def on_text(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    chat_id = update_allowed(update)
    if chat_id is None or not update.message:
        return

    session = SESSIONS.get(
        chat_id
    )

    if not session:
        # Auto-create (e.g. first message after a restart with no
        # persisted session) instead of demanding /start.
        session = ChatSession(
            chat_id=chat_id,
            workspace=get_default_workspace(),
        )
        SESSIONS[chat_id] = session
        save_sessions()

    text = (
        update.message.text
        or ""
    ).strip()

    if not text:
        return

    # ---------------------------------------------------------------
    # Interactive mode
    # ---------------------------------------------------------------

    if session.mode == "interactive":

        if (
            not session.interactive
            or not session.interactive.child
        ):

            await update.message.reply_text(
                "⚠️ Interactive session is not "
                "running. Use /interactive again."
            )

            return

        try:

            session.interactive.child.send(
                text + "\r"
            )

            session.interactive.dirty = True

            session.interactive.last_data_at = (
                time.time()
            )

        except Exception as exc:

            await update.message.reply_text(
                "⚠️ Could not send message "
                "to agy:\n"
                + redact_secrets(str(exc))
            )

        return

    # ---------------------------------------------------------------
    # Print mode
    # ---------------------------------------------------------------

    if session.busy:

        await update.message.reply_text(
            "⏳ I'm still working on your "
            "previous request."
        )

        return

    remember_workspace(
        session.workspace
    )

    # Set busy before create_task so two back-to-back updates in the same
    # event-loop tick cannot both spawn concurrent agy runs.
    session.busy = True
    session.print_stop_requested = False
    task = asyncio.create_task(
        handle_print_message(
            context.application,
            session,
            text,
        )
    )
    session.print_task = task
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)
