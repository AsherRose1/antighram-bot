"""
agy_bot/handlers/shell.py — /sh desktop shell execution.
"""

import asyncio
import html
import sys
import time

from telegram import Update
from telegram.constants import ChatAction, ParseMode
from telegram.ext import ContextTypes

from agy_bot.rendering.text import split_html_escaped, split_text, update_allowed
from agy_bot.rendering.images import find_involved_images, send_images
from agy_bot.workspace.resolver import get_default_workspace
from agy_bot.session import SESSIONS
from agy_bot.config import child_env, kill_process_group, redact_secrets

IS_WINDOWS = sys.platform == "win32"
SH_MAX_STREAM_BYTES = 512 * 1024  # 512 KB cap per stream


async def _read_bounded(stream, limit: int):
    """Read up to `limit` bytes while draining the rest to avoid pipe deadlock."""
    chunks = []
    total = 0
    truncated = False
    while True:
        data = await stream.read(65536)
        if not data:
            break
        if total < limit:
            remaining = limit - total
            if len(data) > remaining:
                chunks.append(data[:remaining])
                total = limit
                truncated = True
            else:
                chunks.append(data)
                total += len(data)
        else:
            truncated = True
    return b"".join(chunks), truncated


async def cmd_sh(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    chat_id = update_allowed(update)
    if chat_id is None or not update.message:
        return

    command = " ".join(context.args or []).strip()

    if not command:
        await update.message.reply_text(
            "💻 <b>Desktop Terminal</b>\n\n"
            "Usage: <code>/sh &lt;command&gt;</code>\n"
            "Example: <code>/sh git status</code>\n"
            "Example: <code>/sh ls -la</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    session = SESSIONS.get(chat_id)
    cwd = (
        session.workspace
        if session
        else get_default_workspace()
    )

    trimmed = command.strip()
    if trimmed == "cd" or trimmed.startswith("cd "):
        target = trimmed[3:].strip() or "~"
        await update.message.reply_text(
            f"💡 <i>Tip:</i> Running <code>cd</code> in a subshell won't persist.\n"
            f"Use <code>/cd {html.escape(target)}</code> to change the bot workspace!",
            parse_mode=ParseMode.HTML,
        )

    await context.bot.send_chat_action(
        chat_id,
        ChatAction.TYPING,
    )

    started_wall_clock = time.time()

    try:

        proc = await asyncio.create_subprocess_shell(
            command,
            cwd=cwd,
            env=child_env(),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=(not IS_WINDOWS),
            # Force bash only on POSIX; on Windows let the default shell handle it
            **({} if IS_WINDOWS else {"executable": "/bin/bash"}),
        )

        try:
            (stdout, out_trunc), (stderr, err_trunc), _rc = await asyncio.wait_for(
                asyncio.gather(
                    _read_bounded(proc.stdout, SH_MAX_STREAM_BYTES),
                    _read_bounded(proc.stderr, SH_MAX_STREAM_BYTES),
                    proc.wait(),
                ),
                timeout=60.0,
            )
        except asyncio.TimeoutError:
            await kill_process_group(proc)
            await update.message.reply_text(
                "⏱️ Command timed out after 60 seconds."
            )
            return

        out_str = stdout.decode(
            "utf-8",
            errors="replace",
        ).strip()
        if out_trunc:
            out_str += "\n… [stdout truncated at 512 KB]"

        err_str = stderr.decode(
            "utf-8",
            errors="replace",
        ).strip()
        if err_trunc:
            err_str += "\n… [stderr truncated at 512 KB]"

        combined = []
        if out_str:
            combined.append(out_str)
        if err_str:
            combined.append(f"[stderr]\n{err_str}")

        output = "\n\n".join(combined).strip() or "(no output)"
        status_icon = (
            "✅"
            if proc.returncode == 0
            else f"⚠️ (exit {proc.returncode})"
        )

        shown_cmd = command if len(command) <= 200 else command[:199] + "…"
        shown_cwd = cwd if len(cwd) <= 200 else "…" + cwd[-199:]
        header = (
            f"{status_icon} <code>$ {html.escape(shown_cmd)}</code>\n"
            f"📂 <code>{html.escape(shown_cwd)}</code>\n\n"
        )

        first_limit = max(500, 3950 - len(header) - len("<pre></pre>"))
        escaped_chunks = split_html_escaped(output, max_len=min(3500, first_limit))

        async def _send_sh_chunk(html_msg: str, raw_fallback: str):
            try:
                await update.message.reply_text(
                    html_msg,
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                for p in split_text(raw_fallback, max_len=3800):
                    await update.message.reply_text(p, parse_mode=None)

        if escaped_chunks:
            await _send_sh_chunk(
                header + f"<pre>{escaped_chunks[0]}</pre>",
                f"{status_icon} $ {shown_cmd}\n{cwd}\n\n{html.unescape(escaped_chunks[0])}",
            )
            for chunk in escaped_chunks[1:]:
                await _send_sh_chunk(
                    f"<pre>{chunk}</pre>",
                    html.unescape(chunk),
                )

        sh_images = find_involved_images(
            text_content=output,
            workspace=cwd,
            started_at=started_wall_clock,
        )
        if sh_images:
            await send_images(context.application, chat_id, sh_images)

    except Exception as exc:

        await update.message.reply_text(
            f"⚠️ Error executing command:\n{html.escape(redact_secrets(str(exc)))}",
            parse_mode=ParseMode.HTML,
        )
