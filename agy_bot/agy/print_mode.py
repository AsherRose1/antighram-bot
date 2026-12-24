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
from telegram import error as tg_error
from telegram.ext import Application
from telegram.constants import ChatAction, ParseMode

from agy_bot.config import (
    log, AGY_BIN, PRINT_TIMEOUT, PRINT_TOTAL_TIMEOUT,
    SKIP_PERMISSIONS, child_env,
)
from agy_bot.session import ChatSession, save_sessions
from agy_bot.rendering.text import strip_ansi, split_text
from agy_bot.rendering.images import find_involved_images, send_final_response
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
                    os.killpg(os.getpgid(pid), signal.SIGKILL if timed_out else signal.SIGTERM)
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


async def handle_print_message(
    app: Application,
    session: ChatSession,
    text: str,
):

    session.busy = True

    started = time.monotonic()
    started_wall_clock = time.time()

    status_message = None
    event_queue = asyncio.Queue()
    streamed_text = ""
    current_status = "🚀 <b>Starting agy…</b>"

    def event_callback(
        event
    ):
        try:
            event_queue.put_nowait(
                event
            )
        except Exception:
            pass

    async def status_worker():
        nonlocal status_message, streamed_text, current_status

        last_rendered_text = None
        last_edit_time = 0.0

        while True:
            try:
                event = await asyncio.wait_for(
                    event_queue.get(),
                    timeout=0.3,
                )
                events = [event]
                while not event_queue.empty():
                    try:
                        events.append(event_queue.get_nowait())
                    except asyncio.QueueEmpty:
                        break

                for ev in events:
                    new_st = status_from_event(ev)
                    if new_st:
                        current_status = new_st

                    step = ev.get("step_update", {})
                    delta = step.get("text_delta")
                    if delta:
                        streamed_text += delta
                        if len(streamed_text) > 2000:
                            streamed_text = streamed_text[-2000:]
            except asyncio.TimeoutError:
                pass

            now = time.monotonic()
            # Enforce at least 1.0s interval between Telegram message edits
            if now - last_edit_time < 1.0:
                continue

            if streamed_text.strip():
                clean = streamed_text.strip()
                if len(clean) > 900:
                    preview = "… " + clean[-900:]
                else:
                    preview = clean
                display_text = (
                    f"{current_status}\n\n"
                    f"<blockquote>{html.escape(preview)}</blockquote>"
                )
            else:
                display_text = current_status

            if display_text == last_rendered_text:
                continue

            try:
                if status_message is None:
                    status_message = await app.bot.send_message(
                        session.chat_id,
                        display_text,
                        parse_mode=ParseMode.HTML,
                    )
                else:
                    await app.bot.edit_message_text(
                        chat_id=session.chat_id,
                        message_id=status_message.message_id,
                        text=display_text,
                        parse_mode=ParseMode.HTML,
                    )
                last_rendered_text = display_text
                last_edit_time = now
            except tg_error.RetryAfter as exc:
                last_edit_time = now + exc.retry_after
                log.debug("Status update rate limited: sleeping %s s", exc.retry_after)
            except Exception as exc:
                log.debug("Status update edit failed: %s", exc)

    status_task = asyncio.create_task(
        status_worker()
    )

    try:

        await app.bot.send_chat_action(
            session.chat_id,
            ChatAction.TYPING,
        )

        loop = asyncio.get_running_loop()

        raw_lines = deque(maxlen=20)

        events = await loop.run_in_executor(
            None,
            run_stream_print_mode_sync,
            session,
            text,
            event_callback,
            raw_lines,
        )

        # Give queued events a moment to be consumed.
        await asyncio.sleep(
            0.1
        )

        if session.print_stop_requested:
            status_task.cancel()
            try:
                await status_task
            except asyncio.CancelledError:
                pass
            if status_message:
                try:
                    await app.bot.edit_message_text(
                        chat_id=session.chat_id,
                        message_id=status_message.message_id,
                        text="🛑 Stopped.",
                    )
                except Exception:
                    pass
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

            tail = "\n".join(list(raw_lines)[-10:]).strip()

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

            status_task.cancel()
            try:
                await status_task
            except asyncio.CancelledError:
                pass

            if status_message:

                try:
                    await app.bot.edit_message_text(
                        chat_id=session.chat_id,
                        message_id=(
                            status_message.message_id
                        ),
                        text=message,
                        parse_mode=ParseMode.HTML,
                    )
                except Exception:
                    try:
                        await app.bot.send_message(
                            chat_id=session.chat_id,
                            text=message,
                            parse_mode=ParseMode.HTML,
                        )
                    except Exception:
                        await app.bot.send_message(
                            chat_id=session.chat_id,
                            text=(
                                "⚠️ agy finished, but no result was returned."
                                + ("\n\n" + tail[-1500:] if tail else "")
                            )[:3900],
                            parse_mode=None,
                        )
            else:
                try:
                    await app.bot.send_message(
                        chat_id=session.chat_id,
                        text=message,
                        parse_mode=ParseMode.HTML,
                    )
                except Exception:
                    await app.bot.send_message(
                        chat_id=session.chat_id,
                        text=(
                            "⚠️ agy finished, but no result was returned."
                            + ("\n\n" + tail[-1500:] if tail else "")
                        )[:3900],
                        parse_mode=None,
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

        # Cancel status worker before deleting message
        status_task.cancel()
        try:
            await status_task
        except asyncio.CancelledError:
            pass

        # ---------------------------------------------------------------
        # Delete the temporary status message.
        # ---------------------------------------------------------------

        if status_message:

            try:

                await app.bot.delete_message(
                    chat_id=session.chat_id,
                    message_id=(
                        status_message.message_id
                    ),
                )

            except Exception:
                pass

            status_message = None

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
            return

        if isinstance(exc, TimeoutError) and str(exc):
            timeout_text = "⏱ " + str(exc)
        else:
            timeout_text = (
                "⏱ agy produced no output for "
                f"{PRINT_TIMEOUT} seconds (inactivity timeout)."
            )

        if status_message:

            try:

                await app.bot.edit_message_text(
                    chat_id=session.chat_id,
                    message_id=(
                        status_message.message_id
                    ),
                    text=timeout_text,
                )

            except Exception:
                pass

        else:

            await app.bot.send_message(
                session.chat_id,
                timeout_text,
            )

    except Exception as exc:

        if session.print_stop_requested:
            return

        log.exception(
            "Print-mode request failed"
        )

        if status_message:

            try:

                await app.bot.edit_message_text(
                    chat_id=session.chat_id,
                    message_id=(
                        status_message.message_id
                    ),
                    text=(
                        "⚠️ agy error:\n"
                        + str(exc)
                    ),
                )

            except Exception:
                pass

        else:

            await app.bot.send_message(
                session.chat_id,
                "⚠️ agy error:\n"
                + str(exc),
            )

    finally:

        status_task.cancel()

        try:
            await status_task
        except asyncio.CancelledError:
            pass

        session.busy = False
        session.print_child = None
        session.print_stop_requested = False
        session.print_task = None
