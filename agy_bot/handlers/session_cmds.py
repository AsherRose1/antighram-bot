"""
agy_bot/handlers/session_cmds.py — Session lifecycle commands.

/start, /new, /stop, the plain-text message router, and fallback handlers.
"""

import asyncio
import html
import os
import signal
import sys
import time

from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

from agy_bot.config import SLEEP_ENABLED, log
from agy_bot.session import (
    SESSIONS, ChatSession, teardown_session,
    kill_print_child, save_sessions,
)
from agy_bot.rendering.text import update_allowed
from agy_bot.handlers.models import validate_model_name
from agy_bot.workspace.history import remember_workspace
from agy_bot.workspace.resolver import get_default_workspace, resolve_target_workspace
from agy_bot.agy.print_mode import handle_print_message

IS_WINDOWS = sys.platform == "win32"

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
        "• /conversations — View & resume previous chats\n"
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
# /STOP
# ============================================================================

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
    if session.busy or session.print_child:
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
            # at /stop time; never kill a run started after this stop.
            async def _force_kill(child_ref, pgid_ref):
                await asyncio.sleep(3)
                # Escalate against the captured process group even if
                # the leader already died on SIGTERM (or the print
                # loop cleared print_child): a descendant ignoring
                # SIGTERM must not survive /stop. The pgid was
                # captured at /stop time, so this can never target a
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
            await update.message.reply_text(
                "🛑 Stopping current request…"
            )
        elif session.print_task and not session.print_task.done():
            # Early /stop before print_child was assigned: keep busy=True
            # and print_stop_requested=True so run_stream_print_mode_sync
            # aborts before spawning and finally clears busy.
            await update.message.reply_text(
                "🛑 Stopping current request…"
            )
        else:
            session.busy = False
            session.print_stop_requested = False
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


async def cmd_sleep(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    chat_id = update_allowed(update)
    if chat_id is None:
        return

    if not SLEEP_ENABLED:
        await update.message.reply_text(
            "💤 /sleep is disabled. Set AGY_ENABLE_SLEEP=1 to enable host suspend."
        )
        return

    await update.message.reply_text(
        "💤 <b>Putting laptop to sleep...</b>\n\n"
        "⚠️ <i>Note: The Telegram bot will go offline while the laptop is suspended. "
        "To wake it back up, press the power button or open the laptop lid.</i>",
        parse_mode=ParseMode.HTML,
    )

    if IS_WINDOWS:
        suspend_cmd = [
            "rundll32.exe",
            "powrprof.dll,SetSuspendState",
            "0,1,0",
        ]
    else:
        suspend_cmd = ["systemctl", "suspend"]

    async def _do_suspend():
        await asyncio.sleep(1.2)
        try:
            proc = await asyncio.create_subprocess_exec(
                *suspend_cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            await proc.communicate()
        except Exception as e:
            log.error(f"Failed to put laptop to sleep: {e}")

    asyncio.create_task(_do_suspend())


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
        "Only text messages and commands are supported right now "
        "(photos, documents, stickers, and voice notes aren't forwarded to agy)."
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
                + str(exc)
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
