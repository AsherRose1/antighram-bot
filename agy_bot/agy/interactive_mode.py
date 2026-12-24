"""
Interactive PTY mode: spawn, screen rendering, reader loop, quiet-screen handler.
"""

import asyncio
import html
import re
import time
from typing import List, Optional

from agy_bot import pty_compat
import pyte
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application
from telegram.constants import ParseMode

from agy_bot.config import log, AGY_BIN, PTY_ROWS, PTY_COLS, QUIET_SECONDS, POLL_TIMEOUT, child_env
from agy_bot.session import ChatSession, PendingPermission, save_sessions
from agy_bot.rendering.text import split_html_escaped, split_text


def spawn_interactive_agy(
    workspace: str,
    model: Optional[str],
    resume: bool = False,
    conversation_id: Optional[str] = None,
):

    args = []

    if model:
        args.append(f"--model={model}")

    if conversation_id:
        args.append(f"--conversation={conversation_id}")
    elif resume:
        args.append("--continue")

    return pty_compat.spawn(
        AGY_BIN,
        args=args,
        cwd=workspace,
        timeout=None,
        encoding="utf-8",
        codec_errors="replace",
        dimensions=(
            PTY_ROWS,
            PTY_COLS,
        ),
        env=child_env(),
    )


def render_screen_text(
    screen: pyte.Screen,
) -> List[str]:

    lines = list(
        screen.display
    )

    while (
        lines
        and not lines[-1].strip()
    ):

        lines.pop()

    return lines


def find_new_lines(
    previous: List[str],
    current: List[str],
) -> List[str]:

    common = 0

    for a, b in zip(
        previous,
        current,
    ):

        if a == b:
            common += 1
        else:
            break

    return current[common:]


_PROCEED_LINE_RE = re.compile(
    r"^[\s│┃╭╮╰╯┌┐└┘├┤─►▸>●•*?-]*Do you want to proceed\?\s*$",
    re.IGNORECASE,
)
_REQUESTING_LINE_RE = re.compile(
    r"^[\s│┃╭╮╰╯┌┐└┘├┤─►▸>●•*?-]*Requesting permission for:\s*(.+)$",
    re.IGNORECASE,
)
_OPTION_LINE_RE = re.compile(r"^\s*[│┃]?\s*[>►▸]?\s*(\d+)\.\s+(.*\S)\s*$")


def parse_permission_prompt(
    lines: List[str],
) -> Optional[PendingPermission]:
    # Active prompts render at the bottom of the screen; ignore scrollback.
    tail_start = max(0, len(lines) - 25)
    proceed_lines = [
        i for i in range(tail_start, len(lines))
        if _PROCEED_LINE_RE.match(lines[i])
    ]

    if not proceed_lines:
        return None

    proceed_idx = proceed_lines[-1]

    # Require a "Requesting permission for:" label immediately above this
    # prompt (last match in a bounded window), never from earlier screen text.
    label_start = max(0, proceed_idx - 15)
    action = None
    for line in reversed(lines[label_start:proceed_idx]):
        match = _REQUESTING_LINE_RE.match(line)
        if match:
            action = match.group(1).strip()[:500]
            break

    if not action:
        return None

    # Parse only contiguous numbered options right below the prompt line.
    options = []
    seen = set()
    started = False

    for line in lines[proceed_idx + 1:]:
        if not line.strip():
            if started:
                break
            continue

        match = _OPTION_LINE_RE.match(line)
        if not match:
            break

        started = True
        number = int(match.group(1))
        label = match.group(2).strip()

        if not (1 <= number <= 9) or number in seen or not label:
            break

        seen.add(number)
        options.append((number, label[:200]))

    if len(options) < 2 or len(options) > 9:
        return None

    options.sort()

    return PendingPermission(
        action=action,
        options=options,
    )


async def interactive_reader_loop(
    app: Application,
    session: ChatSession,
):

    loop = asyncio.get_running_loop()

    state = session.interactive

    if not state:
        return

    child = state.child

    try:

        while True:

            try:

                chunk = await loop.run_in_executor(
                    None,
                    child.read_nonblocking,
                    4096,
                    POLL_TIMEOUT,
                )

                if chunk:

                    state.stream.feed(
                        chunk
                    )

                    state.last_data_at = (
                        time.time()
                    )

                    state.dirty = True

            except pty_compat.TIMEOUT:
                pass

            except pty_compat.EOF:

                await app.bot.send_message(
                    session.chat_id,
                    "⚠️ agy process exited.\n"
                    "Use /interactive to relaunch.",
                )

                session.interactive = None
                session.mode = "print"
                save_sessions()

                return

            idle_for = (
                time.time()
                - state.last_data_at
            )

            if (
                state.dirty
                and idle_for >= QUIET_SECONDS
            ):

                try:
                    await handle_quiet_screen(
                        app,
                        session,
                    )
                except Exception:
                    log.exception(
                        "Failed to handle quiet screen"
                    )

                state.dirty = False

    except asyncio.CancelledError:
        return

    except Exception:

        log.exception(
            "Interactive reader crashed"
        )


async def handle_quiet_screen(
    app: Application,
    session: ChatSession,
):

    state = session.interactive

    if not state:
        return

    current_lines = render_screen_text(
        state.screen
    )

    permission = parse_permission_prompt(
        current_lines
    )

    if permission and (
        state.pending is None
        or state.pending.action != permission.action
        or state.pending.options != permission.options
    ):

        state.pending = permission

        buttons = []

        for number, label in (
            permission.options
        ):

            buttons.append(
                [
                    InlineKeyboardButton(
                        f"{number}. {label[:50]}",
                        callback_data=(
                            f"perm:"
                            f"{permission.nonce}:"
                            f"{number}"
                        ),
                    )
                ]
            )

        try:
            await app.bot.send_message(
                session.chat_id,
                (
                    "🔐 <b>agy wants to:</b>\n\n"
                    + html.escape(
                        permission.action
                    )
                    + "\n\n"
                    "Choose an option:"
                ),
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(
                    buttons
                ),
            )
        except Exception:
            log.exception("Failed to send permission prompt")
            state.pending = None
            return

        state.last_display_lines = (
            current_lines
        )

        return

    if (
        permission
        and state.pending is not None
    ):

        state.last_display_lines = (
            current_lines
        )

        return

    new_lines = find_new_lines(
        state.last_display_lines,
        current_lines,
    )

    state.last_display_lines = (
        current_lines
    )

    state.pending = None

    text = "\n".join(
        new_lines
    ).strip()

    if text:

        for escaped_chunk in split_html_escaped(
            text,
            max_len=3800,
        ):
            try:
                await app.bot.send_message(
                    session.chat_id,
                    escaped_chunk,
                    parse_mode=ParseMode.HTML,
                )
            except Exception as exc:
                log.warning("HTML send failed in interactive mode (%s); falling back to plain text", exc)
                for plain_chunk in split_text(text, max_len=3800):
                    try:
                        await app.bot.send_message(
                            session.chat_id,
                            plain_chunk,
                            parse_mode=None,
                        )
                    except Exception:
                        log.exception("Plain-text fallback failed in interactive mode")
                break
