"""
Print mode: run agy via stream-json and stream status updates to Telegram.
"""

import asyncio
from collections import deque
import html
import json
import os
import signal
import time

from agy_bot import pty_compat
from telegram.ext import Application
from telegram.constants import ChatAction, ParseMode

from agy_bot.config import (
    log, AGY_BIN, PRINT_TIMEOUT, PRINT_TOTAL_TIMEOUT,
    SKIP_PERMISSIONS, child_env, redact_secrets,
)
from agy_bot.session import ChatSession, save_sessions
from agy_bot.rendering.text import strip_ansi, split_text
from agy_bot.rendering.images import find_involved_images, send_final_response
from agy_bot.rendering.thinking import (
    ThinkingBubble,
    format_html_status,
    format_rich_draft,
)
from agy_bot.agy.status import status_from_event
from agy_bot.conversation.history import record_conversation


def run_stream_print_mode_sync(
    session: ChatSession,
    prompt: str,
    event_callback=None,
    raw_sink=None,
):
    """
    Run agy using stream-json.

    event_callback receives each decoded event.
    raw_sink, when provided, collects non-JSON output lines for diagnostics.
    """

    cmd = [
        AGY_BIN,
        "--output-format",
        "stream-json",
    ]

    if SKIP_PERMISSIONS:
        cmd.append("--dangerously-skip-permissions")

    if session.model:

        cmd.append(f"--model={session.model}")

    if session.conversation_id:

        cmd.append(f"--conversation={session.conversation_id}")

    # Pass via --print=... so prompts starting with '-' are never parsed as flags.
    cmd.append(f"--print={prompt}")

    if session.print_stop_requested:
        return []

    log.info(
        "Starting agy stream-json"
    )

    child = pty_compat.spawn(
        cmd[0],
        args=cmd[1:],
        cwd=session.workspace,
        timeout=PRINT_TIMEOUT,
        encoding="utf-8",
        codec_errors="replace",
        env=child_env(),
    )

    # Expose the child so /stop can kill it mid-run. Do not reset
    # print_stop_requested here: an early /stop may have fired during spawn.
    session.print_child = child
    if session.print_stop_requested:
        try:
            child.close(force=True)
        except Exception:
            pass
        if session.print_child is child:
            session.print_child = None
        return []
    deadline = time.monotonic() + PRINT_TOTAL_TIMEOUT

    events = deque(maxlen=200)
    last_result_event = None

    buffer = ""
    timed_out = False

    try:

        while True:

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                raise TimeoutError(
                    f"agy exceeded the total time limit of "
                    f"{PRINT_TOTAL_TIMEOUT} seconds."
                )

            try:

                chunk = child.read_nonblocking(
                    size=65536,
                    timeout=min(PRINT_TIMEOUT, remaining),
                )

                if not chunk:
                    continue

                buffer += chunk
                if len(buffer) > 2 * 1024 * 1024:
                    # Drop oldest partial line if agy emits unbounded non-newline output.
                    buffer = buffer[-(1024 * 1024):]

                while "\n" in buffer:

                    line, buffer = (
                        buffer.split(
                            "\n",
                            1,
                        )
                    )

                    line = (
                        strip_ansi(line)
                        .strip()
                    )

                    if not line:
                        continue

                    try:

                        event = json.loads(
                            line
                        )

                        events.append(
                            event
                        )
                        if event.get("event") == "result" or event.get("response") is not None:
                            last_result_event = event

                        if event_callback:
                            event_callback(
                                event
                            )

                    except json.JSONDecodeError:

                        if raw_sink is not None:
                            raw_sink.append(line)

                        log.debug(
                            "Non-JSON agy output: %s",
                            line,
                        )

            except pty_compat.TIMEOUT:
                timed_out = True
                raise

            except pty_compat.EOF:

                break

    finally:

        # Handle a final line without newline.
        if buffer.strip():

            try:

                event = json.loads(
                    strip_ansi(
                        buffer
                    ).strip()
                )

                events.append(
                    event
                )
                if event.get("event") == "result" or event.get("response") is not None:
                    last_result_event = event

                if event_callback:
                    event_callback(
                        event
                    )

            except Exception:
                tail = strip_ansi(buffer).strip()
                if tail and raw_sink is not None:
                    raw_sink.append(tail)

        # Kill the whole process group on timeout/stop so tool subprocesses die too.
        if (timed_out or session.print_stop_requested) and os.name == "posix":
            pid = getattr(child, "pid", None)
            if pid:
                try:
                    pgid = os.getpgid(pid)
                    if os.name != "posix" or pgid != os.getpgid(0):
                        os.killpg(pgid, signal.SIGKILL if timed_out else signal.SIGTERM)
                except Exception:
                    pass

        try:
            child.close(
                force=True
            )
        except Exception:
            pass

        if session.print_child is child:
            session.print_child = None

    result_list = list(events)
    if last_result_event is not None and last_result_event not in result_list:
        result_list.append(last_result_event)
    return result_list


async def _finish_with_notice(
    bot,
    chat_id: int,
    bubble: ThinkingBubble,
    text: str,
    *,
    parse_mode=None,
    fallback_plain: str | None = None,
) -> None:
    """Stop the Thinking draft/bubble and deliver a Stopped/error notice.

    In native draft mode ``finish_replace`` returns False, so the notice is
    sent via a fresh ``send_message``. In fallback-bubble mode the existing
    message is edited in place when possible.
    """
    replaced = await bubble.finish_replace(text, parse_mode=parse_mode)
    if replaced:
        return
    try:
        await bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode=parse_mode,
        )
    except Exception:
        if parse_mode is None and fallback_plain is None:
            raise
        await bot.send_message(
            chat_id=chat_id,
            text=(fallback_plain if fallback_plain is not None else text)[:3900],
            parse_mode=None,
        )


async def handle_print_message(
    app: Application,
    session: ChatSession,
    text: str,
):

    session.busy = True

    started = time.monotonic()
    started_wall_clock = time.time()

    loop = asyncio.get_running_loop()
    streamed_text = ""
    current_status = None

    def _render_status(elapsed: int):
        return format_html_status(current_status, streamed_text, elapsed)

    def _render_rich_status(elapsed: int):
        return format_rich_draft(current_status, streamed_text, elapsed)

    bubble = ThinkingBubble(
        app.bot,
        session.chat_id,
        session=session,
        render_fn=_render_status,
        rich_render_fn=_render_rich_status,
    )

    def _handle_event(ev):
        nonlocal streamed_text, current_status
        changed = False
        ev_type = ev.get("event")
        if ev_type not in ("init", "result"):
            new_st = status_from_event(ev)
            if new_st and new_st != current_status:
                current_status = new_st
                changed = True
        step = ev.get("step_update", {})
        delta = step.get("text_delta")
        if delta:
            streamed_text += delta
            if len(streamed_text) > 2000:
                streamed_text = streamed_text[-2000:]
            changed = True
        if changed:
            bubble.notify()

    def event_callback(event):
        try:
            loop.call_soon_threadsafe(_handle_event, event)
        except Exception:
            pass

    try:
        if session.print_stop_requested:
            return

        await app.bot.send_chat_action(
            session.chat_id,
            ChatAction.TYPING,
        )

        if session.print_stop_requested:
            return

        await bubble.start()

        if session.print_stop_requested:
            await _finish_with_notice(app.bot, session.chat_id, bubble, "🛑 Stopped.")
            return

        raw_lines = deque(maxlen=20)

        events = await loop.run_in_executor(
            None,
            run_stream_print_mode_sync,
            session,
            text,
            event_callback,
            raw_lines,
        )

        # Let any callbacks scheduled via call_soon_threadsafe settle.
        await asyncio.sleep(0)

        if session.print_stop_requested:
            await _finish_with_notice(app.bot, session.chat_id, bubble, "🛑 Stopped.")
            return

        # ---------------------------------------------------------------
        # Find final result.
        # ---------------------------------------------------------------

        result = None

        for event in reversed(
            events
        ):

            if event.get(
                "event"
            ) == "result":

                result = event.get(
                    "result"
                )

                break

        if not result:

            # Fallback: some versions may return the result-like
            # object directly.
            for event in reversed(
                events
            ):

                if (
                    event.get("response")
                    is not None
                ):

                    result = event
                    break

        local_duration = (
            time.monotonic()
            - started
        )

        if not result:

            tail = redact_secrets("\n".join(list(raw_lines)[-10:]).strip())

            log.warning(
                "No result event from agy. Non-JSON output tail:\n%s",
                tail or "(no non-JSON output captured)",
            )

            message = (
                "⚠️ agy finished, "
                "but no result was returned."
            )

            if tail:
                snippet = tail[-1500:]
                message += (
                    "\n\n<pre>"
                    + html.escape(snippet)
                    + "</pre>"
                )
            if len(message) > 4000:
                message = (
                    "⚠️ agy finished, but no result was returned.\n\n"
                    "<pre>" + html.escape(tail[-800:]) + "</pre>"
                )

            plain_fallback = (
                "⚠️ agy finished, but no result was returned."
                + ("\n\n" + tail[-1500:] if tail else "")
            )[:3900]
            await _finish_with_notice(
                app.bot,
                session.chat_id,
                bubble,
                message,
                parse_mode=ParseMode.HTML,
                fallback_plain=plain_fallback,
            )

            return

        # ---------------------------------------------------------------
        # Conversation ID.
        # ---------------------------------------------------------------

        conversation_id = (
            result.get(
                "conversation_id"
            )
        )

        if conversation_id:
            session.conversation_id = conversation_id
            save_sessions()
            record_conversation(
                chat_id=session.chat_id,
                conv_id=conversation_id,
                prompt=text,
                workspace=session.workspace,
                model=session.model,
            )

        # ---------------------------------------------------------------
        # Response.
        # ---------------------------------------------------------------

        response = (
            result.get(
                "response"
            )
            or ""
        )

        result_error = result.get("error")
        if result_error:
            if isinstance(result_error, dict):
                err_text = (
                    result_error.get("message")
                    or result_error.get("error")
                    or str(result_error)
                )
            else:
                err_text = str(result_error)
            err_text = err_text.strip()
            if err_text:
                if str(response).strip():
                    response = (
                        str(response).rstrip()
                        + "\n\n⚠️ agy error: "
                        + err_text
                    )
                else:
                    response = "⚠️ agy error: " + err_text

        # ---------------------------------------------------------------
        # Duration.
        # ---------------------------------------------------------------

        agy_duration = result.get(
            "duration_seconds"
        )

        try:

            duration = (
                float(agy_duration)
                if agy_duration is not None
                else local_duration
            )

        except (
            TypeError,
            ValueError,
        ):

            duration = local_duration

        # ---------------------------------------------------------------
        # Model.
        # ---------------------------------------------------------------

        model = (
            result.get("model")
            or result.get("model_name")
            or session.model
            or "default"
        )

        # ---------------------------------------------------------------
        # Empty response.
        # ---------------------------------------------------------------

        if not str(response).strip():

            denied = result.get(
                "denied_actions"
            )

            if denied:

                response = (
                    "agy completed the request, "
                    "but did not produce a final "
                    "text response.\n\n"
                    "Denied actions:\n"
                    + "\n".join(
                        f"- {item}"
                        for item in denied
                    )
                )

            else:

                response = (
                    "agy completed the request "
                    "but returned no response text."
                )

        # Stop draft updates or remove a fallback Thinking bubble.
        await bubble.finish_delete()

        # ---------------------------------------------------------------
        # Detect any involved screenshots / images
        # ---------------------------------------------------------------

        images = find_involved_images(
            text_content=str(response),
            workspace=session.workspace,
            started_at=started_wall_clock,
            conversation_id=conversation_id,
            events=events,
        )

        # ---------------------------------------------------------------
        # Send final formatted response.
        # ---------------------------------------------------------------

        try:
            await send_final_response(
                app,
                session.chat_id,
                str(response),
                str(model),
                duration,
                images=images,
            )
        except Exception as send_exc:
            log.exception(
                "send_final_response failed, attempting emergency raw text delivery: %s",
                send_exc,
            )
            raw_resp = str(response).strip() or "⚠️ (empty response from agy)"
            for chunk in split_text(raw_resp, 3500):
                await app.bot.send_message(
                    chat_id=session.chat_id,
                    text=chunk,
                    parse_mode=None,
                    disable_web_page_preview=True,
                )

    except (pty_compat.TIMEOUT, TimeoutError) as exc:

        if session.print_stop_requested:
            await _finish_with_notice(app.bot, session.chat_id, bubble, "🛑 Stopped.")
            return

        if isinstance(exc, TimeoutError) and str(exc):
            timeout_text = "⏱ " + str(exc)
        else:
            timeout_text = (
                "⏱ agy produced no output for "
                f"{PRINT_TIMEOUT} seconds (inactivity timeout)."
            )

        await _finish_with_notice(app.bot, session.chat_id, bubble, timeout_text)

    except Exception as exc:

        if session.print_stop_requested:
            await _finish_with_notice(app.bot, session.chat_id, bubble, "🛑 Stopped.")
            return

        log.exception(
            "Print-mode request failed"
        )

        error_text = "⚠️ agy error:\n" + redact_secrets(str(exc))[:3500]
        await _finish_with_notice(app.bot, session.chat_id, bubble, error_text)

    finally:

        await bubble.finish_delete()

        session.busy = False
        session.print_child = None
        session.print_stop_requested = False
        session.print_task = None
