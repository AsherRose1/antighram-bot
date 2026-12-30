"""
Central configuration: env vars, paths, and timeouts.
"""

import asyncio
import hashlib
import hmac
import os
import json
import logging
import re
import signal
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

# ============================================================================
# LOGGING
# ============================================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

log = logging.getLogger("antighram-bot")

# httpx logs full request URLs, which embed the bot token; keep it quiet.
logging.getLogger("httpx").setLevel(logging.WARNING)

# ============================================================================
# CORE SETTINGS
# ============================================================================

BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]

_BOT_URL_TOKEN_RE = re.compile(r"\bbot\d+:[A-Za-z0-9_-]{20,}\b")
_RAW_TOKEN_RE = re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{25,}\b")
_TMA_AUTH_RE = re.compile(r"(?i)\btma\s+\S+")


def redact_secrets(text: str) -> str:
    """Scrub Telegram bot tokens and Mini App initData headers."""
    if not text:
        return text
    if BOT_TOKEN:
        text = text.replace(BOT_TOKEN, "[REDACTED_TOKEN]")
    text = _BOT_URL_TOKEN_RE.sub("bot[REDACTED_TOKEN]", text)
    text = _RAW_TOKEN_RE.sub("[REDACTED_TOKEN]", text)
    text = _TMA_AUTH_RE.sub("tma [REDACTED_INITDATA]", text)
    return text


_WEBAPP_SECRET_KEY = hmac.new(
    b"WebAppData",
    BOT_TOKEN.encode("utf-8"),
    hashlib.sha256,
).digest()


def get_webapp_secret_key() -> bytes:
    """Return the precomputed HMAC-SHA256 secret key for Telegram Mini App initData."""
    return _WEBAPP_SECRET_KEY


class _SecretRedactingFilter(logging.Filter):
    """Ensure bot tokens can never reach logs/journald via any record."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
            redacted = redact_secrets(msg)
            if redacted != msg:
                record.msg = redacted
                record.args = ()
            if record.exc_info and not record.exc_text:
                formatter = logging.Formatter()
                record.exc_text = formatter.formatException(record.exc_info)
            if record.exc_text:
                record.exc_text = redact_secrets(record.exc_text)
        except Exception:
            pass
        return True


for _handler in logging.getLogger().handlers:
    _handler.addFilter(_SecretRedactingFilter())


def get_brain_dir() -> str:
    """Resolve the agy brain directory (prefers antigravity-cli on CLI installs)."""
    env_dir = os.environ.get("AGY_BRAIN_DIR", "").strip()
    if env_dir:
        return os.path.expanduser(env_dir)
    cli_dir = os.path.expanduser("~/.gemini/antigravity-cli/brain")
    ide_dir = os.path.expanduser("~/.gemini/antigravity-ide/brain")
    if os.path.isdir(cli_dir):
        return cli_dir
    if os.path.isdir(ide_dir):
        return ide_dir
    return cli_dir


async def kill_process_group(proc, wait_timeout: float = 3.0) -> None:
    """Kill an asyncio subprocess's entire process group and reap it."""
    if proc is None:
        return
    if os.name == "posix" and getattr(proc, "pid", None):
        try:
            pgid = os.getpgid(proc.pid)
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=wait_timeout)
            return
        except asyncio.TimeoutError:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except ProcessLookupError:
                pass
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
    else:
        try:
            proc.kill()
        except Exception:
            pass
    try:
        await asyncio.wait_for(proc.wait(), timeout=wait_timeout)
    except Exception:
        pass

AGY_BIN = os.environ.get(
    "AGY_BIN",
    "agy",
)

CONFIG_FILE = Path(
    os.path.expanduser(
        "~/.antighram-config.json"
    )
)

WORKSPACE_HISTORY_FILE = Path(
    os.path.expanduser(
        "~/.antighram-workspaces.json"
    )
)

def _parse_allowed_chat_ids(raw: str) -> set:
    """Parse TELEGRAM_ALLOWED_CHAT_IDS. Fail-closed: anything that does
    not yield at least one valid numeric ID yields an empty set, which
    denies everyone and makes main() refuse to start."""
    ids = set()
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            ids.add(int(part))
        except ValueError:
            # Do not log the value itself; it is config, not a secret,
            # but there is no reason to echo it into the journal.
            log.error(
                "Ignoring non-numeric entry in "
                "TELEGRAM_ALLOWED_CHAT_IDS."
            )
    return ids


ALLOWED_CHAT_IDS = _parse_allowed_chat_ids(
    os.environ.get("TELEGRAM_ALLOWED_CHAT_IDS", "")
)

if not ALLOWED_CHAT_IDS:
    log.error(
        "TELEGRAM_ALLOWED_CHAT_IDS is empty, unset, or unparseable. "
        "Allowlist is fail-closed: everyone is denied and the bot "
        "will refuse to start."
    )

PRINT_TIMEOUT = int(
    os.environ.get(
        "AGY_PRINT_TIMEOUT",
        "300",
    )
)

# Total wall-clock cap for one print-mode run (PRINT_TIMEOUT above is the
# per-chunk inactivity timeout). Default 30 minutes.
PRINT_TOTAL_TIMEOUT = int(
    os.environ.get(
        "AGY_PRINT_TOTAL_TIMEOUT",
        "1800",
    )
)

# Print mode passes --dangerously-skip-permissions by default: without it,
# headless agy auto-denies shell/write tools (it cannot prompt), which
# removes the bot's core function. Set AGY_SKIP_PERMISSIONS=0 to opt out
# (e.g. if permissions.allow rules in agy settings.json cover your tools).
SKIP_PERMISSIONS = os.environ.get(
    "AGY_SKIP_PERMISSIONS", "1"
).strip().lower() not in ("0", "false", "no", "off")

SESSION_STATE_FILE = Path(
    os.path.expanduser(
        os.environ.get(
            "AGY_SESSION_STATE_FILE",
            "~/.antighram-sessions.json",
        )
    )
)


def child_env() -> dict:
    """Environment for child processes (agy, /sh, helpers).

    Strips every TELEGRAM_* variable so the bot token and allowlist can
    never leak into a child (and from there into tool output / prompts).
    """
    return {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("TELEGRAM_")
    }

# Optional Telegram Mini App dashboard server settings
WEBAPP_ENABLED = os.environ.get(
    "WEBAPP_ENABLED", "false"
).strip().lower() in ("1", "true", "yes", "on")

WEBAPP_BIND_HOST = os.environ.get(
    "WEBAPP_BIND_HOST", "100.117.122.120"
).strip()

WEBAPP_PORT = int(
    os.environ.get("WEBAPP_PORT", "8765")
)

WEBAPP_URL = os.environ.get("WEBAPP_URL", "").strip()

WEBAPP_ORIGIN = os.environ.get("WEBAPP_ORIGIN", "").strip()

WEBAPP_TRUSTED_PROXY = os.environ.get(
    "WEBAPP_TRUSTED_PROXY", ""
).strip()

WEBAPP_AUTH_MAX_AGE = int(
    os.environ.get("WEBAPP_AUTH_MAX_AGE", "3600")
)

WEBAPP_BROWSE_ROOT = os.path.realpath(
    os.path.expanduser(
        os.environ.get("WEBAPP_BROWSE_ROOT", "~").strip() or "~"
    )
)

QUIET_SECONDS = 1.5
POLL_TIMEOUT = 0.3

PTY_ROWS = 400
PTY_COLS = 200

import time
BOT_START_TIME = time.time()

# ============================================================================
# CONFIG FILE I/O
# ============================================================================

def load_bot_config() -> dict:
    try:
        if CONFIG_FILE.exists():
            with open(
                CONFIG_FILE,
                "r",
                encoding="utf-8",
            ) as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
    except Exception:
        log.exception(
            "Could not load bot config"
        )
    return {}


def save_bot_config(config: dict):
    try:
        CONFIG_FILE.parent.mkdir(
            parents=True,
            exist_ok=True,
        )
        tmp = CONFIG_FILE.with_suffix(
            ".tmp"
        )
        with open(
            tmp,
            "w",
            encoding="utf-8",
        ) as f:
            json.dump(
                config,
                f,
                indent=2,
            )
        os.chmod(tmp, 0o600)
        tmp.replace(CONFIG_FILE)
    except Exception:
        log.exception(
            "Could not save bot config"
        )


def get_notification_chat_ids() -> set:
    # Only notify currently allowlisted chats; removed IDs must not keep
    # receiving online/offline alerts from stale config entries.
    return set(ALLOWED_CHAT_IDS)


def remember_chat_id(chat_id: int):
    try:
        if chat_id not in ALLOWED_CHAT_IDS:
            return
        config = load_bot_config()
        saved = config.get("known_chat_ids", [])
        known = {
            cid for cid in (saved if isinstance(saved, list) else [])
            if cid in ALLOWED_CHAT_IDS
        }
        changed = len(known) != len(saved if isinstance(saved, list) else [])
        if chat_id not in known:
            known.add(chat_id)
            changed = True
        if changed:
            config["known_chat_ids"] = list(known)
            save_bot_config(config)
    except Exception:
        pass

