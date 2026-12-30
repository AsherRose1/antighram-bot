"""
ThinkingBubble: managed Telegram native draft streaming for print-mode runs.

Uses Telegram's native draft streaming so agy progress appears as a special
ephemeral Thinking box rather than an edited normal message:

1. Preferred: ``sendRichMessageDraft`` (via ``bot.do_api_request``) with a
   ``<tg-thinking>`` block containing the current status and elapsed seconds,
   plus a safely escaped truncated streamed-text preview when available.
2. Fallback (remembered process-wide on rejection/unsupported): plain
   ``bot.send_message_draft`` starting with empty text (native "Thinking..."
   placeholder), followed by throttled status text updates.
3. Last resort (only if draft streaming entirely fails): the legacy
   edited-message bubble so the user is never left without a progress indicator.

Drafts pass ``can_stop=True`` and ``keep_on_stop=False`` and register in an
in-memory ``(chat_id, draft_id)`` active-run registry so
``stopped_message_generation`` updates can abort the matching run via the same
stop path as ``/stop``.
"""

import asyncio
import datetime
import html
import re
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, Optional, Tuple

from telegram import error as tg_error
from telegram.constants import ParseMode

from agy_bot.config import log, redact_secrets

DEFAULT_EDIT_INTERVAL = 3.0
DEFAULT_MIN_EDIT_INTERVAL = 1.5
DEFAULT_KEEPALIVE_INTERVAL = 20.0  # Well before Telegram's ~30s draft expiry.
MAX_CONSECUTIVE_EDIT_ERRORS = 5
MAX_DRAFT_LEN = 3500  # Well under Telegram's 4096-character limit.
MAX_THINKING_LABEL_LEN = 240
MAX_STREAM_PREVIEW_CHARS = 900

_HTML_TAG_RE = re.compile(r"<[^>]+>")

_DRAFT_ID_LOCK = threading.Lock()
_DRAFT_ID_SEQ = secrets.randbelow(0x3FFFFFFF) + 1

_RICH_DRAFT_UNSUPPORTED = False


@dataclass
class ActiveDraft:
    chat_id: int
    draft_id: int
    session: Any
    bubble: "ThinkingBubble"


_ACTIVE_DRAFTS: Dict[Tuple[int, int], ActiveDraft] = {}


def next_draft_id() -> int:
    """Return a unique positive non-zero 32-bit draft_id."""
    global _DRAFT_ID_SEQ
    with _DRAFT_ID_LOCK:
        val = _DRAFT_ID_SEQ
        _DRAFT_ID_SEQ = (val % 0x7FFFFFFF) + 1
        return val


def is_rich_draft_supported() -> bool:
    return not _RICH_DRAFT_UNSUPPORTED


def mark_rich_draft_unsupported() -> None:
    global _RICH_DRAFT_UNSUPPORTED
    _RICH_DRAFT_UNSUPPORTED = True


def reset_rich_draft_support() -> None:
    """Reset the process-wide rich-draft flag (intended for tests)."""
    global _RICH_DRAFT_UNSUPPORTED
    _RICH_DRAFT_UNSUPPORTED = False


def register_active_draft(
    chat_id: int,
    draft_id: int,
    session: Any,
    bubble: "ThinkingBubble",
) -> None:
    _ACTIVE_DRAFTS[(chat_id, draft_id)] = ActiveDraft(
        chat_id=chat_id,
        draft_id=draft_id,
        session=session,
        bubble=bubble,
    )


def unregister_active_draft(
    chat_id: int,
    draft_id: int,
    bubble: Optional["ThinkingBubble"] = None,
) -> None:
    key = (chat_id, draft_id)
    entry = _ACTIVE_DRAFTS.get(key)
    if entry is None:
        return
    if bubble is not None and entry.bubble is not bubble:
        return
    _ACTIVE_DRAFTS.pop(key, None)


def get_active_draft(chat_id: int, draft_id: int) -> Optional[ActiveDraft]:
    return _ACTIVE_DRAFTS.get((chat_id, draft_id))


def clear_active_drafts() -> None:
    """Clear the active-draft registry (intended for tests)."""
    _ACTIVE_DRAFTS.clear()


def _retry_after_seconds(exc: tg_error.RetryAfter) -> float:
    ra = exc.retry_after
    if isinstance(ra, datetime.timedelta):
        return max(0.0, ra.total_seconds())
    try:
        return max(0.0, float(ra))
    except (TypeError, ValueError):
        return 1.0


def _is_chat_level_bad_request(exc: Exception) -> bool:
    low = str(exc).lower()
    return any(
        needle in low
        for needle in (
            "chat not found",
            "peer_id_invalid",
            "bot was blocked",
            "user is deactivated",
            "message thread not found",
        )
    )


def _is_stop_param_bad_request(exc: Exception) -> bool:
    low = str(exc).lower()
    return "can_stop" in low or "keep_on_stop" in low


def html_to_plain(text: Optional[str]) -> str:
    """Strip simple HTML tags and unescape entities into plain text."""
    if not text:
        return ""
    return html.unescape(_HTML_TAG_RE.sub("", text)).strip()


def truncate_html_escaped_tail(raw: str, max_escaped_len: int) -> str:
    """Return the escaped tail of ``raw`` fitting within ``max_escaped_len``."""
    if max_escaped_len <= 0 or not raw:
        return ""

    # Trim raw window first for speed, keeping enough characters to fill budget.
    window = raw[-max(MAX_STREAM_PREVIEW_CHARS, max_escaped_len):]
    prefix = "… " if len(raw) > len(window) else ""
    escaped = html.escape(window, quote=False)
    if len(prefix) + len(escaped) <= max_escaped_len:
        return prefix + escaped

    prefix = "… "
    if max_escaped_len <= len(prefix):
        return ""
    target = max_escaped_len - len(prefix)

    lo, hi = 1, min(len(window), target)
    best = 0
    while lo <= hi:
        mid = (lo + hi) // 2
        if len(html.escape(window[-mid:], quote=False)) <= target:
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    if best <= 0:
        return ""
    return prefix + html.escape(window[-best:], quote=False)


def _quote_markdown_lines(raw_text: str, max_total_len: int) -> str:
    """HTML-escape ``raw_text`` and prefix each line with ``> `` within budget."""
    if max_total_len <= 2 or not raw_text:
        return ""
    lines = raw_text.splitlines()
    if not lines:
        return ""
    kept = []
    used = 0
    for line in reversed(lines):
        escaped_line = html.escape(line, quote=False)
        piece = f"> {escaped_line}"
        extra = len(piece) + (1 if kept else 0)
        if used + extra > max_total_len:
            if not kept:
                avail = max_total_len - 2
                tail_esc = truncate_html_escaped_tail(line, avail)
                if tail_esc:
                    kept.append(f"> {tail_esc}")
            break
        kept.append(piece)
        used += extra
    kept.reverse()
    return "\n".join(kept)


def format_rich_draft(
    status_html: Optional[str],
    streamed_text: str,
    elapsed_seconds: int,
    max_len: int = MAX_DRAFT_LEN,
) -> str:
    """Format an InputRichMessage markdown payload with a ``<tg-thinking>`` block."""
    plain_status = " ".join(html_to_plain(status_html).split())
    if plain_status:
        max_status = max(16, MAX_THINKING_LABEL_LEN - len(f" · {elapsed_seconds}s"))
        if len(plain_status) > max_status:
            plain_status = plain_status[: max_status - 1].rstrip() + "…"
        thinking_label = f"{plain_status} · {elapsed_seconds}s"
    else:
        thinking_label = f"Thinking · {elapsed_seconds}s"

    escaped_label = html.escape(thinking_label, quote=False)
    head = f"<tg-thinking>{escaped_label}</tg-thinking>"

    clean = (streamed_text or "").strip()
    if not clean:
        return head[:max_len]

    preview_budget = max_len - len(head) - 2  # "\n\n"
    if preview_budget < 20:
        return head[:max_len]

    raw_tail = clean[-MAX_STREAM_PREVIEW_CHARS:]
    if len(clean) > MAX_STREAM_PREVIEW_CHARS:
        raw_tail = "… " + raw_tail

    quoted = _quote_markdown_lines(raw_tail, preview_budget)
    if not quoted:
        return head[:max_len]

    out = f"{head}\n\n{quoted}"
    if len(out) > max_len:
        return head[:max_len]
    return out


def format_html_status(
    status_html: Optional[str],
    streamed_text: str,
    elapsed_seconds: int,
    max_len: int = MAX_DRAFT_LEN,
) -> Tuple[str, Optional[str]]:
    """Format an HTML status message for plain drafts and fallback bubbles."""
    clean = (streamed_text or "").strip()
    if clean:
        header = status_html or "💭 <b>Thinking</b>"
        prefix = f"{header}\n<i>{elapsed_seconds}s</i>\n\n<blockquote>"
        suffix = "</blockquote>"
        budget = max_len - len(prefix) - len(suffix)
        if budget >= 20:
            raw_tail = clean[-MAX_STREAM_PREVIEW_CHARS:]
            if len(clean) > MAX_STREAM_PREVIEW_CHARS:
                escaped_tail = truncate_html_escaped_tail("… " + raw_tail, budget)
            else:
                escaped_tail = truncate_html_escaped_tail(raw_tail, budget)
            if escaped_tail:
                return (f"{prefix}{escaped_tail}{suffix}", ParseMode.HTML)

    if status_html:
        candidate = f"{status_html}\n<i>Thinking · {elapsed_seconds}s</i>"
        if len(candidate) <= max_len:
            return (candidate, ParseMode.HTML)
        plain = " ".join(html_to_plain(status_html).split())
        label = f"{plain} · {elapsed_seconds}s" if plain else f"Thinking · {elapsed_seconds}s"
        return (label[:max_len], None)

    return (f"Thinking · {elapsed_seconds}s", None)


def _default_render(elapsed_seconds: int) -> Tuple[str, Optional[str]]:
    return format_html_status(None, "", elapsed_seconds)


class ThinkingBubble:
    """Lifecycle manager for native Telegram draft streaming with safe fallback."""

    def __init__(
        self,
        bot,
        chat_id: int,
        *,
        session: Any = None,
        draft_id: Optional[int] = None,
        message_thread_id: Optional[int] = None,
        edit_interval: float = DEFAULT_EDIT_INTERVAL,
        min_edit_interval: float = DEFAULT_MIN_EDIT_INTERVAL,
        keepalive_interval: float = DEFAULT_KEEPALIVE_INTERVAL,
        render_fn: Optional[Callable[[int], Tuple[str, Optional[str]]]] = None,
        rich_render_fn: Optional[Callable[[int], str]] = None,
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ) -> None:
        self._bot = bot
        self._chat_id = chat_id
        self._session = session
        if draft_id is not None:
            if not isinstance(draft_id, int) or isinstance(draft_id, bool) or draft_id == 0:
                raise ValueError("draft_id must be a non-zero integer")
            self._draft_id = draft_id
        else:
            self._draft_id = next_draft_id()
        self._message_thread_id = message_thread_id

        self._edit_interval = max(0.05, float(edit_interval))
        self._min_edit_interval = max(0.0, min(float(min_edit_interval), self._edit_interval))
        self._keepalive_interval = max(0.05, float(keepalive_interval))
        self._render = render_fn or _default_render
        self._rich_render_fn = rich_render_fn
        self._clock = clock
        self._sleep = sleep_fn

        self._started: Optional[float] = None
        self._last_attempt_time: float = 0.0
        self._last_sent_time: float = 0.0
        self._last_check_time: float = 0.0
        self._backoff_until: float = 0.0
        self._last_rendered: Any = None
        self._consecutive_errors = 0

        self._mode: Optional[str] = None  # "rich" | "plain" | "bubble"
        self._send_stop_params = True
        self._registered = False
        self.message_id: Optional[int] = None
        self._closed = False
        self._editable = True
        self._wake = asyncio.Event()
        self._task: Optional[asyncio.Task] = None

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def task(self) -> Optional[asyncio.Task]:
        return self._task

    @property
    def draft_id(self) -> int:
        return self._draft_id

    @property
    def mode(self) -> Optional[str]:
        return self._mode

    def elapsed_seconds(self) -> int:
        if self._started is None:
            return 0
        return max(0, int(self._clock() - self._started))

    def notify(self) -> None:
        """Signal that rendered content may have changed (throttled)."""
        if not self._closed:
            self._wake.set()

    def _render_rich(self, elapsed: int) -> str:
        if self._rich_render_fn is not None:
            return self._rich_render_fn(elapsed)[:MAX_DRAFT_LEN]
        text, _ = self._render(elapsed)
        return format_rich_draft(text, "", elapsed)

    def _register(self) -> None:
        if self._session is not None and not self._registered:
            register_active_draft(self._chat_id, self._draft_id, self._session, self)
            self._registered = True

    def _unregister(self) -> None:
        if self._registered:
            unregister_active_draft(self._chat_id, self._draft_id, bubble=self)
            self._registered = False

    def _rich_api_kwargs(self, rich_markdown: str) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "chat_id": self._chat_id,
            "draft_id": self._draft_id,
            "rich_message": {"markdown": rich_markdown},
            "can_stop": True,
            "keep_on_stop": False,
        }
        if self._message_thread_id is not None:
            payload["message_thread_id"] = self._message_thread_id
        return payload

    async def _send_rich_draft(self, rich_markdown: str) -> Any:
        return await self._bot.do_api_request(
            "sendRichMessageDraft",
            api_kwargs=self._rich_api_kwargs(rich_markdown),
        )

    async def _send_plain_draft(
        self,
        text: str,
        parse_mode: Optional[str],
    ) -> Any:
        kwargs: Dict[str, Any] = {
            "chat_id": self._chat_id,
            "draft_id": self._draft_id,
            "text": text,
        }
        if self._message_thread_id is not None:
            kwargs["message_thread_id"] = self._message_thread_id
        if parse_mode is not None:
            kwargs["parse_mode"] = parse_mode
        if self._send_stop_params:
            kwargs["api_kwargs"] = {
                "can_stop": True,
                "keep_on_stop": False,
            }
        try:
            return await self._bot.send_message_draft(**kwargs)
        except tg_error.BadRequest as exc:
            if self._send_stop_params and _is_stop_param_bad_request(exc):
                log.debug(
                    "sendMessageDraft rejected stop params (%s); retrying without them",
                    redact_secrets(str(exc)),
                )
                self._send_stop_params = False
                kwargs.pop("api_kwargs", None)
                return await self._bot.send_message_draft(**kwargs)
            raise

    def _mark_sent(self, now: float, rendered: Any) -> None:
        self._last_rendered = rendered
        self._last_attempt_time = now
        self._last_sent_time = now
        self._last_check_time = now
        self._consecutive_errors = 0

    def _mark_backoff(self, now: float, delay: float) -> None:
        self._backoff_until = now + delay
        self._last_attempt_time = now
        self._last_check_time = now

    async def start(self) -> Optional[int]:
        """Start native Thinking draft (or fallback) and launch the ticker task."""
        if self._closed or self._task is not None:
            return self.message_id if self._mode == "bubble" else self._draft_id

        self._started = self._clock()
        self._register()

        try:
            # 1) Preferred: native rich draft with <tg-thinking>.
            if is_rich_draft_supported() and callable(getattr(self._bot, "do_api_request", None)):
                rich_md = self._render_rich(0)
                now = self._clock()
                try:
                    ok = await self._send_rich_draft(rich_md)
                    if ok is False:
                        log.debug("sendRichMessageDraft returned False; falling back to plain draft")
                    else:
                        if self._closed:
                            self._unregister()
                            return None
                        self._mode = "rich"
                        self._mark_sent(self._clock(), ("rich", rich_md))
                        self._task = asyncio.create_task(self._ticker_loop())
                        return self._draft_id
                except tg_error.RetryAfter as exc:
                    if self._closed:
                        self._unregister()
                        return None
                    delay = _retry_after_seconds(exc) + 0.5
                    self._mode = "rich"
                    self._last_rendered = None
                    self._last_sent_time = now
                    self._mark_backoff(now, delay)
                    log.debug("Rich draft rate limited on start; backing off %.1fs", delay)
                    self._task = asyncio.create_task(self._ticker_loop())
                    return self._draft_id
                except (tg_error.EndPointNotFound, tg_error.BadRequest) as exc:
                    if not _is_chat_level_bad_request(exc):
                        mark_rich_draft_unsupported()
                    log.debug(
                        "sendRichMessageDraft rejected (%s); falling back to plain draft",
                        redact_secrets(str(exc)),
                    )
                except (tg_error.TimedOut, tg_error.NetworkError) as exc:
                    log.debug(
                        "sendRichMessageDraft transient error (%s); trying plain draft",
                        redact_secrets(str(exc)),
                    )
                except Exception as exc:
                    log.debug(
                        "sendRichMessageDraft failed (%s); trying plain draft",
                        redact_secrets(str(exc)),
                    )

            if self._closed:
                self._unregister()
                return None

            # 2) Plain draft fallback: empty text first for native "Thinking..." placeholder.
            if callable(getattr(self._bot, "send_message_draft", None)):
                now = self._clock()
                try:
                    ok = await self._send_plain_draft("", None)
                    if ok is False:
                        log.debug("send_message_draft returned False; falling back to message bubble")
                    else:
                        if self._closed:
                            self._unregister()
                            return None
                        self._mode = "plain"
                        self._mark_sent(self._clock(), ("plain", "", None))
                        self._task = asyncio.create_task(self._ticker_loop())
                        return self._draft_id
                except tg_error.RetryAfter as exc:
                    if self._closed:
                        self._unregister()
                        return None
                    delay = _retry_after_seconds(exc) + 0.5
                    self._mode = "plain"
                    self._last_rendered = None
                    self._last_sent_time = now
                    self._mark_backoff(now, delay)
                    log.debug("Plain draft rate limited on start; backing off %.1fs", delay)
                    self._task = asyncio.create_task(self._ticker_loop())
                    return self._draft_id
                except Exception as exc:
                    log.debug(
                        "send_message_draft failed (%s); falling back to message bubble",
                        redact_secrets(str(exc)),
                    )

            if self._closed:
                self._unregister()
                return None

            # 3) Last resort: legacy edited-message bubble.
            self._unregister()
            text, parse_mode = self._render(0)
            try:
                msg = await self._bot.send_message(
                    self._chat_id,
                    text,
                    parse_mode=parse_mode,
                )
            except Exception as exc:
                log.debug(
                    "Could not send fallback Thinking bubble: %s",
                    redact_secrets(str(exc)),
                )
                return None

            msg_id = getattr(msg, "message_id", None)
            if msg_id is None:
                return None

            # Guard against finish_* being called while send_message was in flight.
            if self._closed:
                await self._safe_delete(msg_id)
                return None

            self._mode = "bubble"
            self.message_id = msg_id
            self._mark_sent(self._clock(), ("bubble", text, parse_mode))
            self._task = asyncio.create_task(self._ticker_loop())
            return self.message_id
        except asyncio.CancelledError:
            self._unregister()
            raise

    async def _ticker_loop(self) -> None:
        try:
            while not self._closed and self._editable and self._mode is not None:
                if self._mode == "bubble" and self.message_id is None:
                    break

                now = self._clock()
                event_pending = self._wake.is_set()

                if event_pending:
                    next_allowed = max(
                        self._last_attempt_time + self._min_edit_interval,
                        self._backoff_until,
                    )
                else:
                    idle_due = self._last_check_time + self._edit_interval
                    if self._mode in ("rich", "plain"):
                        keepalive_due = self._last_sent_time + self._keepalive_interval
                        idle_due = min(idle_due, keepalive_due)
                    next_allowed = max(idle_due, self._backoff_until)

                wait_for = next_allowed - now
                if wait_for > 0:
                    if event_pending:
                        await self._sleep(wait_for)
                        continue
                    try:
                        await asyncio.wait_for(self._wake.wait(), timeout=wait_for)
                        continue
                    except asyncio.TimeoutError:
                        pass

                if self._closed or not self._editable or self._mode is None:
                    break
                if self._mode == "bubble" and self.message_id is None:
                    break

                self._wake.clear()
                now = self._clock()
                elapsed = self.elapsed_seconds()
                force_keepalive = (
                    self._mode in ("rich", "plain")
                    and (now - self._last_sent_time) >= self._keepalive_interval
                )

                if self._mode == "rich":
                    rich_md = self._render_rich(elapsed)
                    rendered = ("rich", rich_md)
                    if rendered == self._last_rendered and not force_keepalive:
                        self._last_check_time = now
                        continue
                    await self._do_rich_update(rich_md)
                elif self._mode == "plain":
                    text, parse_mode = self._render(elapsed)
                    text = text[:MAX_DRAFT_LEN]
                    rendered = ("plain", text, parse_mode)
                    if rendered == self._last_rendered and not force_keepalive:
                        self._last_check_time = now
                        continue
                    await self._do_plain_update(text, parse_mode)
                else:
                    text, parse_mode = self._render(elapsed)
                    rendered = ("bubble", text, parse_mode)
                    if rendered == self._last_rendered:
                        self._last_check_time = now
                        continue
                    await self._do_edit(text, parse_mode)
        except asyncio.CancelledError:
            return

    def _handle_update_error(self, now: float, label: str, exc: Exception) -> None:
        self._consecutive_errors += 1
        self._mark_backoff(now, self._edit_interval)
        log.debug("%s failed: %s", label, redact_secrets(str(exc)))
        if self._consecutive_errors >= MAX_CONSECUTIVE_EDIT_ERRORS:
            self._editable = False

    async def _do_rich_update(self, rich_markdown: str) -> None:
        if self._closed or not self._editable:
            return
        now = self._clock()
        try:
            ok = await self._send_rich_draft(rich_markdown)
            if ok is False:
                self._consecutive_errors += 1
                self._mark_backoff(now, self._edit_interval)
                if self._consecutive_errors >= MAX_CONSECUTIVE_EDIT_ERRORS:
                    self._editable = False
                return
            self._mark_sent(now, ("rich", rich_markdown))
        except tg_error.RetryAfter as exc:
            delay = _retry_after_seconds(exc) + 0.5
            self._mark_backoff(now, delay)
            log.debug("Rich draft rate limited; backing off %.1fs", delay)
        except tg_error.EndPointNotFound as exc:
            mark_rich_draft_unsupported()
            self._mode = "plain"
            self._last_rendered = None
            self._last_attempt_time = now
            self._last_check_time = now
            log.debug(
                "sendRichMessageDraft unsupported mid-run (%s); switching to plain draft",
                redact_secrets(str(exc)),
            )
        except Exception as exc:
            self._handle_update_error(now, "Rich draft update", exc)

    async def _do_plain_update(self, text: str, parse_mode: Optional[str]) -> None:
        if self._closed or not self._editable:
            return
        now = self._clock()
        try:
            ok = await self._send_plain_draft(text, parse_mode)
            if ok is False:
                self._consecutive_errors += 1
                self._mark_backoff(now, self._edit_interval)
                if self._consecutive_errors >= MAX_CONSECUTIVE_EDIT_ERRORS:
                    self._editable = False
                return
            self._mark_sent(now, ("plain", text, parse_mode))
        except tg_error.RetryAfter as exc:
            delay = _retry_after_seconds(exc) + 0.5
            self._mark_backoff(now, delay)
            log.debug("Plain draft rate limited; backing off %.1fs", delay)
        except Exception as exc:
            self._handle_update_error(now, "Plain draft update", exc)

    async def _do_edit(self, text: str, parse_mode: Optional[str]) -> None:
        msg_id = self.message_id
        if msg_id is None or self._closed or not self._editable:
            return

        now = self._clock()
        try:
            await self._bot.edit_message_text(
                chat_id=self._chat_id,
                message_id=msg_id,
                text=text,
                parse_mode=parse_mode,
            )
            self._mark_sent(now, ("bubble", text, parse_mode))
        except tg_error.RetryAfter as exc:
            delay = _retry_after_seconds(exc) + 0.5
            self._mark_backoff(now, delay)
            log.debug("Thinking bubble rate limited; backing off %.1fs", delay)
        except tg_error.BadRequest as exc:
            low = str(exc).lower()
            if "message is not modified" in low:
                self._mark_sent(now, ("bubble", text, parse_mode))
            elif (
                "message to edit not found" in low
                or "message can't be edited" in low
                or "message identifier is not specified" in low
            ):
                log.debug(
                    "Thinking bubble no longer editable (%s); stopping updates",
                    redact_secrets(str(exc)),
                )
                self._editable = False
                self.message_id = None
            else:
                self._handle_update_error(now, "Thinking bubble edit", exc)
        except (tg_error.TimedOut, tg_error.NetworkError) as exc:
            self._handle_update_error(now, "Thinking bubble transient edit", exc)
        except Exception as exc:
            self._handle_update_error(now, "Thinking bubble edit", exc)

    async def stop_task(self) -> None:
        """Idempotently unregister the draft and cancel/await the ticker task."""
        self._closed = True
        self._unregister()
        self._wake.set()
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass

    async def _safe_delete(self, msg_id: int) -> None:
        try:
            await self._bot.delete_message(
                chat_id=self._chat_id,
                message_id=msg_id,
            )
        except Exception as exc:
            log.debug(
                "Could not delete Thinking bubble: %s",
                redact_secrets(str(exc)),
            )

    async def finish_delete(self) -> None:
        """Stop updates and clean up (deletes only a fallback bubble, idempotent)."""
        await self.stop_task()
        if self._mode != "bubble":
            return
        msg_id = self.message_id
        self.message_id = None
        if msg_id is not None:
            await self._safe_delete(msg_id)

    async def finish_replace(
        self,
        text: str,
        parse_mode: Optional[str] = None,
    ) -> bool:
        """Stop updates and replace a fallback bubble if one exists (idempotent).

        In native draft modes, drafts are ephemeral previews rather than sent
        messages, so this stops/unregisters the draft and returns False so the
        caller sends the Stopped/error notice via ``send_message``.
        """
        await self.stop_task()
        if self._mode != "bubble":
            return False
        msg_id = self.message_id
        self.message_id = None
        if msg_id is None:
            return False
        try:
            await self._bot.edit_message_text(
                chat_id=self._chat_id,
                message_id=msg_id,
                text=text,
                parse_mode=parse_mode,
            )
            return True
        except tg_error.BadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return True
            log.debug(
                "Could not replace Thinking bubble: %s",
                redact_secrets(str(exc)),
            )
            return False
        except Exception as exc:
            log.debug(
                "Could not replace Thinking bubble: %s",
                redact_secrets(str(exc)),
            )
            return False
