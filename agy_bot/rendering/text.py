"""
Text utilities: ANSI stripping, text splitting, chat authorization.
"""

import html
import re
from typing import List, Optional

from agy_bot.config import ALLOWED_CHAT_IDS, remember_chat_id


def chat_allowed(chat_id: Optional[int], chat_type: Optional[str] = None) -> bool:
    # Fail-closed: an empty allowlist denies everyone.
    if not isinstance(chat_id, int) or isinstance(chat_id, bool):
        return False
    if chat_type is not None and chat_type != "private":
        return False
    allowed = chat_id in ALLOWED_CHAT_IDS
    if allowed:
        remember_chat_id(chat_id)
    return allowed


def update_allowed(update) -> Optional[int]:
    """Return authorized private chat_id from an Update, or None."""
    chat = getattr(update, "effective_chat", None)
    if chat is None:
        return None
    if chat_allowed(chat.id, getattr(chat, "type", None)):
        return chat.id
    return None


def strip_ansi(text: str) -> str:
    ansi = re.compile(
        r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])"
    )
    return ansi.sub("", text or "")


def split_text(
    text: str,
    max_len: int = 3500,
) -> List[str]:

    if len(text) <= max_len:
        return [text]

    chunks = []
    remaining = text

    while len(remaining) > max_len:

        cut = remaining.rfind(
            "\n",
            0,
            max_len,
        )

        if cut < max_len // 2:

            cut = remaining.rfind(
                " ",
                0,
                max_len,
            )

        if cut < max_len // 2:
            cut = max_len

        chunks.append(
            remaining[:cut].rstrip()
        )

        remaining = (
            remaining[cut:]
            .lstrip()
        )

    if remaining:
        chunks.append(remaining)

    return chunks


def split_html_escaped(
    text: str,
    max_len: int = 3800,
) -> List[str]:
    """Split raw text so each html.escape()'d chunk is at most max_len chars.

    Splitting before escaping guarantees HTML entities (e.g. &amp;) are never
    cut across messages and avoids Telegram's 4096-character limit overflow.
    """
    if not text:
        return []

    chunks: List[str] = []
    remaining = text

    while remaining:
        escaped_full = html.escape(remaining, quote=False)
        if len(escaped_full) <= max_len:
            chunks.append(escaped_full)
            break

        # Binary search for the largest raw prefix whose escaped form fits.
        lo, hi = 1, min(len(remaining), max_len)
        best = 1
        while lo <= hi:
            mid = (lo + hi) // 2
            if len(html.escape(remaining[:mid], quote=False)) <= max_len:
                best = mid
                lo = mid + 1
            else:
                hi = mid - 1

        cut = best
        nl = remaining.rfind("\n", 0, cut)
        if nl >= cut // 2:
            cut = nl + 1
        else:
            sp = remaining.rfind(" ", 0, cut)
            if sp >= cut // 2:
                cut = sp + 1

        part = remaining[:cut].rstrip()
        if part:
            chunks.append(html.escape(part, quote=False))
        remaining = remaining[cut:].lstrip()

    return chunks


def split_markdown_chunks(
    text: str,
    max_len: int = 3500,
) -> List[str]:
    """Split Markdown on line boundaries without leaving unclosed code fences."""
    if not text:
        return []
    if len(text) <= max_len:
        return [text]

    fence_re = re.compile(r"^[ \t]*```([^\n]*)$")
    lines = text.splitlines(keepends=True)
    chunks: List[str] = []
    cur: List[str] = []
    cur_len = 0
    open_fence_lang: Optional[str] = None

    def flush():
        nonlocal cur, cur_len
        if not cur:
            return
        body = "".join(cur).rstrip("\n")
        if open_fence_lang is not None:
            body += "\n```"
        if body:
            chunks.append(body)
        cur = []
        cur_len = 0
        if open_fence_lang is not None:
            reopen = f"```{open_fence_lang}\n"
            cur.append(reopen)
            cur_len = len(reopen)

    for line in lines:
        stripped = line.rstrip("\r\n")
        m = fence_re.match(stripped)
        reserve = 4 if open_fence_lang is not None else 0

        if len(line) > max_len - 16:
            # Single overlong line: flush current, hard-split the line safely.
            if cur and not (len(cur) == 1 and open_fence_lang is not None):
                flush()
            for part in split_text(stripped, max_len=max(100, max_len - 32)):
                body = f"```{open_fence_lang}\n{part}\n```" if open_fence_lang is not None else part
                chunks.append(body)
            if open_fence_lang is not None:
                cur = [f"```{open_fence_lang}\n"]
                cur_len = len(cur[0])
            else:
                cur = []
                cur_len = 0
            continue

        if cur_len + len(line) + reserve > max_len and cur:
            flush()

        cur.append(line)
        cur_len += len(line)

        if m:
            if open_fence_lang is None:
                open_fence_lang = m.group(1).strip()
            else:
                open_fence_lang = None

    if cur:
        body = "".join(cur).rstrip("\n")
        # Ignore empty reopen-only trailing chunk.
        if open_fence_lang is not None and body.strip() == f"```{open_fence_lang}":
            pass
        elif body:
            if open_fence_lang is not None:
                body += "\n```"
            chunks.append(body)

    return chunks
