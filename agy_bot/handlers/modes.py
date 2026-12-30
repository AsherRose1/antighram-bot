"""
agy_bot/handlers/modes.py — Mode switching: /help, /interactive, /plain,
/debug, and permission-button callbacks.
"""

import asyncio
import html
import time

import pyte
from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

from agy_bot.config import log, redact_secrets
from agy_bot.session import SESSIONS, InteractiveState, save_sessions, teardown_session
from agy_bot.rendering.text import split_text, update_allowed
from agy_bot.agy.interactive_mode import (
    spawn_interactive_agy,
    interactive_reader_loop,
    render_screen_text,
)


# ============================================================================
# /HELP
# ============================================================================

async def cmd_help(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    chat_id = update_allowed(update)
    if chat_id is None:
        return

    text = (
        "🤖 <b>Antighram Bot Commands</b>\n\n"
        "<b>System &amp; Health:</b>\n"
        "• /health — Check service, bot and system health\n\n"
        "<b>Chat &amp; Conversations:</b>\n"
        "• /new (or /newchat) — Start fresh chat &amp; reset context\n"
        "• /conversations (or /history) — List recent chats &amp; resume\n"
        "• /delete <code>[id]</code> — Delete a saved conversation (asks to confirm)\n\n"
        "<b>Workspace &amp; Navigation:</b>\n"
        "• /pwd — Show current &amp; default workspace\n"
        "• /cd <code>&lt;path&gt;</code> — Change current workspace directory\n"
        "• /default <code>[path]</code> — View or set permanent default workspace\n"
        "• /set_default <code>&lt;path&gt;</code> — Save directory as permanent default\n"
        "• /browse <code>[path]</code> — Interactive visual folder browser\n"
        "• /volumes — External drives &amp; storage volumes\n"
        "• /workspaces — Switch recent workspaces with buttons\n\n"
        "<b>Terminal &amp; Control:</b>\n"
        "• /sh <code>&lt;cmd&gt;</code> — Run command in desktop shell\n"
        "• /interactive — Live approval mode for agy\n"
        "• /plain — Switch back to print/streaming mode\n"
        "• /stop — Interrupt current command or session\n"
        "\n"
        "<b>Model Management:</b>\n"
        "• /models — List and select models with one click\n"
        "• /model <code>&lt;name&gt;</code> — Set active AI model\n"
        "• /usage — Check model quotas, limits &amp; visual reset timers\n\n"
        "💡 <i>Tip: Tap the <b>[/]</b> button next to your chat bar (or type <code>/</code>) to auto-populate any command directly into your text box!</i>"
    )

    markup = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🩺 /health", callback_data="hact:health"),
            InlineKeyboardButton("💬 /new", callback_data="hact:new"),
            InlineKeyboardButton("📜 /history", callback_data="hact:history"),
        ],
        [
            InlineKeyboardButton("📍 /pwd", callback_data="hact:pwd"),
            InlineKeyboardButton("📂 /workspaces", callback_data="hact:workspaces"),
            InlineKeyboardButton("🤖 /models", callback_data="hact:models"),
        ],
        [
            InlineKeyboardButton("📊 /usage", callback_data="hact:usage"),
            InlineKeyboardButton("🛑 /stop", callback_data="hact:stop"),
        ],
    ])

    target_msg = update.effective_message or update.message
    await target_msg.reply_text(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=markup,
    )


# ============================================================================
# /INTERACTIVE
# ============================================================================

async def cmd_interactive(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    chat_id = update_allowed(update)
    if chat_id is None or not update.message:
        return

    from agy_bot.config import PTY_ROWS, PTY_COLS

    session = SESSIONS.get(
        chat_id
    )

    if not session:

        await update.message.reply_text(
            "No session yet. Use /start first."
        )

        return

    if session.busy:
        await update.message.reply_text(
            "⏳ A request is still running. Use /stop first, then /interactive."
        )
        return

    if session.mode == "interactive":

        await update.message.reply_text(
            "Already in interactive mode."
        )

        return

    child = None
    try:

        child = spawn_interactive_agy(
            session.workspace,
            session.model,
            conversation_id=session.conversation_id,
            resume=False,
        )

        screen = pyte.Screen(
            PTY_COLS,
            PTY_ROWS,
        )

        stream = pyte.Stream(
            screen
        )

        session.interactive = InteractiveState(
            child=child,
            screen=screen,
            stream=stream,
        )

        session.mode = "interactive"
        save_sessions()

        session.interactive.reader_task = (
            asyncio.create_task(
                interactive_reader_loop(
                    context.application,
                    session,
                )
            )
        )

        await update.message.reply_text(
            "🔐 <b>Interactive mode</b>\n\n"
            "agy is now running as a persistent "
            "terminal session.\n\n"
            "Permission requests will appear "
            "as Telegram buttons.\n\n"
            "Use /plain to return to print mode.",
            parse_mode=ParseMode.HTML,
        )

    except Exception as exc:

        if child is not None and (session.interactive is None or session.interactive.child is child):
            if session.interactive is not None and session.interactive.child is child:
                teardown_session(session)
            else:
                try:
                    child.close(force=True)
                except Exception:
                    pass
            session.interactive = None
            session.mode = "print"

        log.exception(
            "Could not start interactive mode"
        )

        await update.message.reply_text(
            "⚠️ Could not start interactive mode:\n"
            + redact_secrets(str(exc))
        )


# ============================================================================
# /PLAIN
# ============================================================================

async def cmd_plain(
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

        await update.message.reply_text(
            "No active session."
        )

        return

    if session.mode != "interactive":

        await update.message.reply_text(
            "Already in print mode."
        )

        return

    if session.interactive:
        teardown_session(session)

    session.interactive = None
    session.mode = "print"
    save_sessions()

    await update.message.reply_text(
        "✅ Back to <b>print mode</b>.",
        parse_mode=ParseMode.HTML,
    )


# ============================================================================
# /DEBUG
# ============================================================================

async def cmd_debug(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    chat_id = update_allowed(update)
    if chat_id is None or not update.message:
        return

    session = SESSIONS.get(
        chat_id
    )

    if (
        not session
        or session.mode != "interactive"
        or not session.interactive
    ):

        await update.message.reply_text(
            "Debug is only available "
            "in interactive mode."
        )

        return

    text = "\n".join(
        render_screen_text(
            session.interactive.screen
        )
    )

    if not text:
        text = "(blank screen)"

    for chunk in split_text(
        text
    ):

        await update.message.reply_text(
            html.escape(chunk),
            parse_mode=ParseMode.HTML,
        )


# ============================================================================
# PERMISSION CALLBACK
# ============================================================================

async def on_permission_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    query = update.callback_query

    # Authorize the presser (chat the button was pressed in), never an
    # ID carried inside callback_data.
    chat_id = update_allowed(update)
    if chat_id is None:
        await query.answer("Not authorized.", show_alert=True)
        return

    try:
        _, nonce, choice_str = query.data.split(":")
        choice = int(choice_str)
    except (ValueError, AttributeError):
        await query.answer("Invalid permission button.", show_alert=True)
        return

    session = SESSIONS.get(chat_id)

    if (
        not session
        or session.mode != "interactive"
        or not session.interactive
        or not session.interactive.pending
    ):
        await query.answer(
            "This permission request is no longer active.",
            show_alert=True,
        )
        try:
            await query.edit_message_text(
                "This permission request is no longer active."
            )
        except Exception:
            pass
        return

    pending = session.interactive.pending

    # Stale button from an earlier prompt, or an expired prompt.
    if nonce != pending.nonce or (time.time() - pending.created_at > 600):
        await query.answer(
            "This permission request has expired or was superseded.",
            show_alert=True,
        )
        return

    options = dict(pending.options)
    if choice not in options:
        await query.answer("Invalid choice.", show_alert=True)
        return

    label = options[choice]

    try:
        session.interactive.child.send(f"{choice}\r")
        session.interactive.pending = None
        session.interactive.dirty = True
        session.interactive.last_data_at = time.time()
        await query.answer()
        await query.edit_message_text(
            f"✅ Selected: {choice}. {label}"
        )
    except Exception as exc:
        await query.answer(
            "Could not send selection.", show_alert=True
        )
        try:
            await query.edit_message_text(
                "⚠️ Could not send selection:\n" + redact_secrets(str(exc))
            )
        except Exception:
            pass
