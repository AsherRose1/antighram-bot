"""
Text utilities: ANSI stripping, text splitting, chat authorization.
"""

import html
import re
from typing import List, Optional

from agy_bot.config import ALLOWED_CHAT_IDS, remember_chat_id


def chat_allowed(chat_id: Optional[int], chat_type: Optional[str] = None) -> bool:
    # Fail-closed: an empty allowlist denies everyone.
    if chat_id is None:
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
