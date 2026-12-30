"""
agy_bot/handlers/usage.py — /usage quota display and refresh callback.
"""

import html

from telegram import Update
from telegram.constants import ChatAction, ParseMode
from telegram.ext import ContextTypes

from agy_bot.config import redact_secrets
from agy_bot.session import SESSIONS
from agy_bot.rendering.text import update_allowed
from agy_bot.workspace.resolver import get_default_workspace
from agy_bot.usage.usage import fetch_usage_data, render_usage_display
from agy_bot.handlers.models import cmd_models


async def cmd_usage(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    chat_id = update_allowed(update)
    if chat_id is None or not update.message:
        return

    session = SESSIONS.get(chat_id)
    workspace = (
        session.workspace
        if session
        else get_default_workspace()
    )

    await context.bot.send_chat_action(
        chat_id,
        ChatAction.TYPING,
    )

    status_msg = await update.message.reply_text(
        "<code>⠋</code> Fetching model usage &amp; quota…",
        parse_mode=ParseMode.HTML,
    )

    try:
        data = await fetch_usage_data(
            workspace
        )
        text, markup = render_usage_display(
            data
        )
        await status_msg.edit_text(
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
        )
    except Exception as exc:
        await status_msg.edit_text(
            f"⚠️ Error fetching usage:\n{html.escape(redact_secrets(str(exc)))}",
            parse_mode=ParseMode.HTML,
        )


async def on_usage_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):

    query = update.callback_query

    if not query.data or not query.data.startswith("usage:"):
        await query.answer()
        return

    action = query.data.split(":", 1)[1]
    chat_id = update_allowed(update)
    if chat_id is None:
        await query.answer("Not authorized.", show_alert=True)
        return

    session = SESSIONS.get(chat_id)
    workspace = (
        session.workspace
        if session
        else get_default_workspace()
    )

    if action == "refresh":
        await query.answer(
            "Refreshing quota...",
            show_alert=False,
        )
        try:
            data = await fetch_usage_data(
                workspace
            )
            text, markup = render_usage_display(
                data
            )
            await query.edit_message_text(
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
            )
        except Exception as exc:
            # Already answered above; report via message edit instead.
            try:
                await query.edit_message_text(
                    f"⚠️ Refresh failed: {html.escape(redact_secrets(str(exc)))}",
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                pass

    elif action == "models":
        await cmd_models(
            update,
            context,
        )
