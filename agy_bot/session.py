"""
Session state: dataclasses and global SESSIONS registry.
"""

import asyncio
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import pyte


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


SESSIONS: Dict[int, ChatSession] = {}


def teardown_session(old: "ChatSession"):
    """Cancel reader task and close PTY child for an existing session."""
    if old and old.interactive:
        if old.interactive.reader_task:
            old.interactive.reader_task.cancel()
        try:
            old.interactive.child.close(force=True)
        except Exception:
            pass
