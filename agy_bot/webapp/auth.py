"""
agy_bot/webapp/auth.py — Telegram Mini App initData validation and delete nonces.

This module never imports or receives the raw Telegram bot token. It accepts
only the precomputed HMAC-SHA256 secret key: HMAC(b"WebAppData", bot_token).
"""

from dataclasses import dataclass
import hashlib
import hmac
import json
import re
import secrets
import time
from typing import Dict, FrozenSet, Optional, Set, Tuple, Union
from urllib.parse import parse_qsl

MAX_INIT_DATA_BYTES = 8192
MAX_FUTURE_SKEW_SECONDS = 60
DEFAULT_MAX_AUTH_AGE_SECONDS = 3600
DELETE_NONCE_TTL_SECONDS = 60
MAX_PENDING_NONCES = 256

_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
_DIGITS_RE = re.compile(r"^[0-9]+$")
_ALLOWED_CHAT_TYPES = frozenset({"sender", "private"})


@dataclass(frozen=True)
class AuthResult:
    ok: bool
    user_id: Optional[int] = None
    username: Optional[str] = None
    first_name: Optional[str] = None
    auth_date: Optional[int] = None
    error: Optional[str] = None  # "unauthorized" | "auth_expired"


def extract_tma_header(auth_header: Optional[str]) -> Optional[str]:
    """Extract raw initData from `Authorization: tma <initData>`.

    Returns None if the header is missing, malformed, or uses another scheme.
    """
    if not auth_header or not isinstance(auth_header, str):
        return None
    parts = auth_header.split(" ", 1)
    if len(parts) != 2:
        return None
    scheme, raw_init_data = parts[0], parts[1].strip()
    if scheme != "tma" or not raw_init_data:
        return None
    return raw_init_data


def validate_init_data(
    raw_init_data: Optional[str],
    secret_key: bytes,
    allowed_chat_ids: Union[Set[int], FrozenSet[int]],
    max_age: int = DEFAULT_MAX_AUTH_AGE_SECONDS,
    now: Optional[float] = None,
) -> AuthResult:
    """Validate Telegram Mini App initData against secret_key and allowlist.

    Checks:
      - Non-empty, <= 8KB UTF-8
      - Strict query-string parsing with no duplicate keys
      - `hash` is 64-char lowercase hex
      - HMAC-SHA256 matches sorted `data_check_string` using precomputed key
      - `auth_date` is strict integer, not > 60s in the future, not older than max_age
      - `user` is valid JSON object with integer `id` in allowed_chat_ids
      - `chat_type` (when present) is "sender" or "private" only
      - `chat` (when present) has type "sender"/"private" (if set) and matching id for private
    """
    if not allowed_chat_ids or not secret_key:
        return AuthResult(ok=False, error="unauthorized")

    if not raw_init_data or not isinstance(raw_init_data, str):
        return AuthResult(ok=False, error="unauthorized")

    encoded_len = len(raw_init_data.encode("utf-8", errors="surrogatepass"))
    if encoded_len == 0 or encoded_len > MAX_INIT_DATA_BYTES:
        return AuthResult(ok=False, error="unauthorized")

    try:
        qsl = parse_qsl(raw_init_data, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        return AuthResult(ok=False, error="unauthorized")

    if not qsl:
        return AuthResult(ok=False, error="unauthorized")

    pairs: Dict[str, str] = {}
    for k, v in qsl:
        if k in pairs:
            return AuthResult(ok=False, error="unauthorized")
        pairs[k] = v

    received_hash = pairs.pop("hash", None)
    if not received_hash or not _HASH_RE.match(received_hash):
        return AuthResult(ok=False, error="unauthorized")

    data_check_string = "\n".join(
        f"{k}={pairs[k]}" for k in sorted(pairs.keys())
    )
    computed_hash = hmac.new(
        secret_key,
        data_check_string.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(computed_hash, received_hash):
        return AuthResult(ok=False, error="unauthorized")

    auth_date_str = pairs.get("auth_date")
    if not auth_date_str or not _DIGITS_RE.match(auth_date_str):
        return AuthResult(ok=False, error="unauthorized")

    try:
        auth_date = int(auth_date_str)
    except ValueError:
        return AuthResult(ok=False, error="unauthorized")

    ts_now = time.time() if now is None else float(now)
    if auth_date > ts_now + MAX_FUTURE_SKEW_SECONDS:
        return AuthResult(ok=False, error="unauthorized")
    if ts_now - auth_date > max_age:
        return AuthResult(ok=False, error="auth_expired")

    if "chat_type" in pairs and pairs["chat_type"] not in _ALLOWED_CHAT_TYPES:
        return AuthResult(ok=False, error="unauthorized")

    user_raw = pairs.get("user")
    if not user_raw:
        return AuthResult(ok=False, error="unauthorized")
    try:
        user_obj = json.loads(user_raw)
    except (ValueError, TypeError):
        return AuthResult(ok=False, error="unauthorized")

    if not isinstance(user_obj, dict):
        return AuthResult(ok=False, error="unauthorized")

    user_id = user_obj.get("id")
    if type(user_id) is not int:  # reject bool and non-int
        return AuthResult(ok=False, error="unauthorized")

    if user_id not in allowed_chat_ids:
        return AuthResult(ok=False, error="unauthorized")

    if "chat" in pairs:
        try:
            chat_obj = json.loads(pairs["chat"])
        except (ValueError, TypeError):
            return AuthResult(ok=False, error="unauthorized")
        if not isinstance(chat_obj, dict):
            return AuthResult(ok=False, error="unauthorized")
        c_type = chat_obj.get("type")
        if c_type is not None and c_type not in _ALLOWED_CHAT_TYPES:
            return AuthResult(ok=False, error="unauthorized")
        if c_type == "private":
            c_id = chat_obj.get("id")
            if type(c_id) is not int or c_id != user_id:
                return AuthResult(ok=False, error="unauthorized")

    username = user_obj.get("username")
    if username is not None and not isinstance(username, str):
        username = None
    first_name = user_obj.get("first_name")
    if first_name is not None and not isinstance(first_name, str):
        first_name = None

    return AuthResult(
        ok=True,
        user_id=user_id,
        username=username,
        first_name=first_name,
        auth_date=auth_date,
        error=None,
    )


@dataclass(frozen=True)
class _NonceEntry:
    user_id: int
    conv_id: str
    expires_at: float


class DeleteNonceStore:
    """Server-issued 128-bit single-use delete nonces bound to (user_id, conv_id)."""

    def __init__(
        self,
        ttl_seconds: float = DELETE_NONCE_TTL_SECONDS,
        max_entries: int = MAX_PENDING_NONCES,
    ) -> None:
        self._ttl = ttl_seconds
        self._max_entries = max_entries
        self._entries: Dict[str, _NonceEntry] = {}

    def _prune(self, now: float) -> None:
        expired = [k for k, v in self._entries.items() if now > v.expires_at]
        for k in expired:
            self._entries.pop(k, None)
        while len(self._entries) >= self._max_entries:
            oldest_key = min(self._entries, key=lambda k: self._entries[k].expires_at)
            self._entries.pop(oldest_key, None)

    def issue(self, user_id: int, conv_id: str, now: Optional[float] = None) -> Tuple[str, int]:
        """Issue a new 128-bit nonce bound to (user_id, conv_id). Returns (nonce, ttl_sec)."""
        ts_now = time.monotonic() if now is None else float(now)
        self._prune(ts_now)
        nonce = secrets.token_hex(16)  # 128 bits
        self._entries[nonce] = _NonceEntry(
            user_id=user_id,
            conv_id=conv_id,
            expires_at=ts_now + self._ttl,
        )
        return nonce, int(self._ttl)

    def consume(
        self,
        nonce: Optional[str],
        user_id: int,
        conv_id: str,
        now: Optional[float] = None,
    ) -> bool:
        """Verify and consume a single-use nonce bound to (user_id, conv_id).

        Returns True once if valid and unbound expired; False otherwise.
        """
        if not nonce or not isinstance(nonce, str):
            return False
        ts_now = time.monotonic() if now is None else float(now)
        entry = self._entries.get(nonce)
        if entry is None:
            return False
        if ts_now > entry.expires_at:
            self._entries.pop(nonce, None)
            return False
        if entry.user_id != user_id or not hmac.compare_digest(entry.conv_id, conv_id):
            return False
        self._entries.pop(nonce, None)
        return True
