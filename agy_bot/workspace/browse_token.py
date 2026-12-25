"""
Browse token cache: short random tokens mapped to filesystem paths (LRU).
"""

from collections import OrderedDict
import os
import secrets
from typing import Optional

MAX_BROWSE_TOKENS = 2000
BROWSE_CACHE: "OrderedDict[str, str]" = OrderedDict()


def get_browse_token(path: str) -> str:
    path = os.path.abspath(
        os.path.expanduser(path)
    )
    for token, p in list(BROWSE_CACHE.items()):
        if p == path:
            BROWSE_CACHE.move_to_end(token)
            return token
    while len(BROWSE_CACHE) >= MAX_BROWSE_TOKENS:
        BROWSE_CACHE.popitem(last=False)
    token = secrets.token_hex(4)
    BROWSE_CACHE[token] = path
    return token


def safe_callback_data(prefix: str, value: str, max_bytes: int = 64) -> Optional[str]:
    """Return f'{prefix}{value}' if its UTF-8 encoding fits Telegram's limit."""
    data = f"{prefix}{value}"
    if len(data.encode("utf-8")) <= max_bytes:
        return data
    return None
