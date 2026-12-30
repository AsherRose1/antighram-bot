"""
agy_bot/handlers/routing.py — Callback-query router, help-action dispatcher,
and the global error handler.
"""

from telegram import Update
from telegram.ext import ContextTypes

from agy_bot.config import ALLOWED_CHAT_IDS, log, redact_secrets
from agy_bot.rendering.text import update_allowed
from agy_bot.handlers import browse, conversations, models, usage, workspace
from agy_bot.handlers import modes, session_cmds
from agy_bot.health.health import cmd_health, on_health_callback


async def on_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):

    query = update.callback_query
    if not query or not query.data:
        if query:
            await query.answer()
        return

    # Inline-mode placeholder button: lives in whatever chat the inline
    # result was sent to, so authorize the presser, not the chat.
    if query.data == "inline:noop":
        presser = query.from_user.id if query.from_user else None
        await query.answer(
            "Working…" if presser in ALLOWED_CHAT_IDS else ""
        )
        return

    if update_allowed(update) is None:
        await query.answer("Not authorized.", show_alert=True)
        return

    if query.data.startswith("hact:"):
        await on_help_action_callback(
            update,
            context,
        )
        return

    if query.data.startswith("workspace:"):
        await workspace.on_workspace_callback(
            update,
            context,
        )
        return

    if query.data.startswith("mgrp:"):
        await models.on_model_group_callback(
            update,
            context,
        )
        return

    if query.data == "mhome":
        await models.on_model_home_callback(
            update,
            context,
        )
        return

    if query.data == "mrefresh":
        await models.on_model_refresh_callback(
            update,
            context,
        )
        return

    if query.data.startswith("model:"):
        await models.on_model_callback(
            update,
            context,
        )
        return

    if query.data.startswith("br:"):
        await browse.on_browse_callback(
            update,
            context,
        )
        return

    if query.data.startswith("perm:"):
        await modes.on_permission_callback(
            update,
            context,
        )
        return

    if query.data.startswith("usage:"):
        await usage.on_usage_callback(
            update,
            context,
        )
        return

    if query.data.startswith("health:"):
        await on_health_callback(
            update,
            context,
        )
        return

    if query.data.startswith(("delpick:", "delconf:")):
        await conversations.on_delete_callback(
            update,
            context,
        )
        return

    if (
        query.data.startswith(("conv:", "conv_page:", "conv_refresh:"))
        or query.data in ("conv_new", "conv_refresh")
    ):
        await conversations.on_conversation_callback(
            update,
            context,
        )
        return

    await query.answer("Button action not recognized.", show_alert=True)


async def on_help_action_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    query = update.callback_query
    if not query:
        return

    chat_id = update_allowed(update)
    if chat_id is None:
        await query.answer("Not authorized.", show_alert=True)
        return

    action = query.data.split(":", 1)[1] if ":" in query.data else ""
    # cmd_models answers the callback itself; answering here too would
    # be a double-answer. Every other action is a plain command handler.
    if action != "models":
        await query.answer()
    fake_update = Update(
        update_id=update.update_id,
        message=query.message,
        callback_query=query,
    )

    if action == "health":
        await cmd_health(fake_update, context)
    elif action == "new":
        await session_cmds.cmd_new(fake_update, context)
    elif action == "history":
        await conversations.cmd_conversations(fake_update, context)
    elif action == "pwd":
        await workspace.cmd_pwd(fake_update, context)
    elif action == "workspaces":
        await workspace.cmd_workspaces(fake_update, context)
    elif action == "models":
        await models.cmd_models(fake_update, context)
    elif action == "usage":
        await usage.cmd_usage(fake_update, context)
    elif action == "stop":
        await session_cmds.cmd_stop(fake_update, context)


def _summarize_update(update: object) -> str:
    """Return non-sensitive metadata for logging; never include prompt text."""
    if update is None:
        return "(none)"
    uid = getattr(update, "update_id", None)
    chat = getattr(update, "effective_chat", None)
    cid = getattr(chat, "id", None)
    if getattr(update, "callback_query", None) is not None:
        kind = "callback_query"
    elif getattr(update, "message", None) is not None:
        kind = "message"
    elif getattr(update, "edited_message", None) is not None:
        kind = "edited_message"
    else:
        kind = type(update).__name__
    return f"update_id={uid} chat_id={cid} type={kind}"


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    """Handle uncaught errors and suppress verbose traces for transient network hiccups."""
    import traceback
    from telegram import error as tg_error

    summary = _summarize_update(update)
    err = context.error
    if isinstance(err, (tg_error.NetworkError, tg_error.TimedOut)):
        log.warning(
            "Telegram network transient error (%s): %s",
            summary,
            redact_secrets(str(err)),
        )
        return
    if isinstance(err, tg_error.BadRequest) and "message is not modified" in str(err).lower():
        return
    if err is not None:
        tb = "".join(traceback.format_exception(type(err), err, err.__traceback__))
        log.error(
            "Telegram error (%s):\n%s",
            summary,
            redact_secrets(tb),
        )
    else:
        log.error("Telegram error (%s): (no exception)", summary)
