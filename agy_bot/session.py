"""
Session state: dataclasses, global SESSIONS registry, persistence.
"""

import asyncio
import json
import os
import secrets
import signal
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import pyte

from agy_bot.config import ALLOWED_CHAT_IDS, SESSION_STATE_FILE, log


@dataclass
class PendingPermission:
    action: str
    options: List[Tuple[int, str]]
    # Random per-prompt token embedded in callback_data; a button from an
    # earlier prompt cannot answer a later one.
    nonce: str = field(default_factory=lambda: secrets.token_hex(4))
    created_at: float = field(default_factory=time.time)


@dataclass
class InteractiveState:
    child: Any
    screen: pyte.Screen
    stream: pyte.Stream

    last_data_at: float = field(
        default_factory=time.time
    )

    dirty: bool = True

    last_display_lines: List[str] = field(
        default_factory=list
    )

    pending: Optional[PendingPermission] = None

    reader_task: Optional[asyncio.Task] = None


@dataclass
class ChatSession:
    chat_id: int
    workspace: str

    mode: str = "print"

    model: Optional[str] = None

    conversation_id: Optional[str] = None

    busy: bool = False

    interactive: Optional[InteractiveState] = None

    # Live print-mode child (pty_compat spawn), so /stop can kill it.
    print_child: Any = None
    print_stop_requested: bool = False
    print_task: Optional[asyncio.Task] = None


SESSIONS: Dict[int, ChatSession] = {}
_CHAT_LOCKS: Dict[int, asyncio.Lock] = {}


def get_chat_lock(chat_id: int) -> asyncio.Lock:
    """Return the shared per-chat asyncio.Lock for session mutations."""
    lock = _CHAT_LOCKS.get(chat_id)
    if lock is None:
        lock = asyncio.Lock()
        _CHAT_LOCKS[chat_id] = lock
    return lock


def save_sessions():
    """Persist restorable session fields (atomic write). Best-effort."""
    try:
        data = {
            str(s.chat_id): {
                "workspace": s.workspace,
                "model": s.model,
                "conversation_id": s.conversation_id,
                # A PTY cannot survive a restart; interactive restores
                # as print and the user re-runs /interactive.
                "mode": "print" if s.mode == "interactive" else s.mode,
            }
            for s in SESSIONS.values()
        }
        SESSION_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = SESSION_STATE_FILE.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.chmod(tmp, 0o600)
        tmp.replace(SESSION_STATE_FILE)
    except Exception:
        log.exception("Could not save session state")


def load_sessions() -> int:
    """Restore sessions saved by save_sessions(). Returns count restored."""
    try:
        if not SESSION_STATE_FILE.exists():
            return 0
        with open(SESSION_STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return 0
        count = 0
        dirty = False
        for chat_id_str, fields in data.items():
            if not isinstance(fields, dict):
                dirty = True
                continue
            workspace = fields.get("workspace")
            if not isinstance(workspace, str) or not workspace or not os.path.isdir(workspace):
                dirty = True
                continue
            try:
                chat_id = int(chat_id_str)
            except (TypeError, ValueError):
                dirty = True
                continue
            if chat_id not in ALLOWED_CHAT_IDS:
                dirty = True
                continue
            raw_model = fields.get("model")
            if raw_model is not None and (not isinstance(raw_model, str) or not raw_model.strip()):
                dirty = True
                model = None
            else:
                model = raw_model.strip() if isinstance(raw_model, str) else None
            raw_conv_id = fields.get("conversation_id")
            if raw_conv_id is not None and (not isinstance(raw_conv_id, str) or not raw_conv_id.strip()):
                dirty = True
                conv_id = None
            else:
                conv_id = raw_conv_id.strip() if isinstance(raw_conv_id, str) else None
            raw_mode = fields.get("mode", "print")
            if raw_mode not in ("print", "interactive"):
                dirty = True
            SESSIONS[chat_id] = ChatSession(
                chat_id=chat_id,
                workspace=workspace,
                mode="print",
                model=model,
                conversation_id=conv_id,
            )
            count += 1
        if dirty:
            save_sessions()
        if count:
            log.info("Restored %d session(s) from state file", count)
        return count
    except Exception:
        log.exception("Could not load session state")
        return 0


def kill_print_child(session: "ChatSession") -> bool:
    """Terminate the live print-mode child, if any. Returns True if sent."""
    child = session.print_child if session else None
    if not child:
        return False
    session.print_stop_requested = True
    pid = getattr(child, "pid", None)
    # Prefer SIGTERM to the child's process group so tool subprocesses
    # agy spawned die too; the print loop's finally closes the PTY.
    if pid and os.name == "posix":
        try:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
            return True
        except Exception:
            pass
    try:
        child.terminate(force=True)
        return True
    except Exception:
        pass
    try:
        child.close(force=True)
        return True
    except Exception:
        return False


def teardown_session(old: "ChatSession"):
    """Cancel reader task and close PTY children for an existing session."""
    if not old:
        return
    if old.print_child:
        kill_print_child(old)
    if old.interactive:
        if old.interactive.reader_task:
            old.interactive.reader_task.cancel()
        child = old.interactive.child
        pid = getattr(child, "pid", None)
        if pid and os.name == "posix":
            try:
                os.killpg(os.getpgid(pid), signal.SIGTERM)
            except Exception:
                pass
        try:
            child.close(force=True)
        except Exception:
            pass
