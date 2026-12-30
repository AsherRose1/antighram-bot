"""
Directory browser markup builder with pagination and hidden-dir toggle.
"""

import html
import math
import os
from typing import Dict, List, Optional, Tuple

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from agy_bot.workspace.browse_token import get_browse_token

PAGE_SIZE = 20


def build_browse_markup(
    current_path: str,
    nav_history: Dict[int, List[str]],
    chat_id: Optional[int] = None,
    page: int = 0,
    show_hidden: bool = False,
) -> Tuple[str, InlineKeyboardMarkup]:

    current_path = os.path.abspath(
        os.path.expanduser(current_path)
    )
    parent_path = os.path.dirname(current_path)

    curr_token = get_browse_token(current_path)
    parent_token = get_browse_token(parent_path)

    subdirs: List[Tuple[str, bool]] = []
    try:
        entries = sorted(
            os.scandir(current_path),
            key=lambda e: e.name.lower(),
        )
        for entry in entries:
            try:
                is_sym = entry.is_symlink()
                # Follow symlinks so symlinked directories are visible;
                # broken symlinks raise OSError and are skipped cleanly.
                if entry.is_dir(follow_symlinks=True):
                    if (
                        not show_hidden
                        and entry.name.startswith(".")
                        and entry.name not in (".config", ".gemini")
                    ):
                        continue
                    subdirs.append((entry.name, is_sym))
            except (PermissionError, OSError):
                continue
    except Exception as exc:
        return (
            f"⚠️ Could not read directory: {html.escape(str(exc))}",
            InlineKeyboardMarkup([]),
        )

    total_pages = max(1, math.ceil(len(subdirs) / PAGE_SIZE))
    page = max(0, min(page, total_pages - 1))
    page_items = subdirs[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]

    buttons = []

    # Row 1: Navigation controls (Up, Back/Prev, Set Active)
    control_row = []
    if parent_path and parent_path != current_path:
        control_row.append(
            InlineKeyboardButton(
                "⬆️ Up",
                callback_data=f"br:nav:{parent_token}",
            )
        )

    prev_path = None
    if chat_id and chat_id in nav_history:
        for p in reversed(nav_history[chat_id]):
            if p != current_path and os.path.isdir(p):
                prev_path = p
                break

    if prev_path:
        prev_token = get_browse_token(prev_path)
        prev_name = (
            os.path.basename(prev_path.rstrip("/"))
            or "/"
        )
        control_row.append(
            InlineKeyboardButton(
                f"⬅️ {prev_name[:12]}",
                callback_data=f"br:back:{prev_token}",
            )
        )

    control_row.append(
        InlineKeyboardButton(
            "🎯 Set Active",
            callback_data=f"br:sel:{curr_token}",
        )
    )
    buttons.append(control_row)

    # Row 2: Action buttons
    hid_flag = "0" if show_hidden else "1"
    hid_label = "🙈 Hide ." if show_hidden else "👁 Show ."
    action_row = [
        InlineKeyboardButton(
            "🚀 Launch agy",
            callback_data=f"br:agy:{curr_token}",
        ),
        InlineKeyboardButton(
            "💾 Volumes",
            callback_data="br:vols:all",
        ),
        InlineKeyboardButton(
            "⭐ Set Default",
            callback_data=f"br:def:{curr_token}",
        ),
        InlineKeyboardButton(
            hid_label,
            callback_data=f"br:h{hid_flag}:{curr_token}",
        ),
    ]
    buttons.append(action_row)

    # Row 3+: Subdirectories (2 per row)
    subdir_rows = []
    current_row = []
    for sub, is_sym in page_items:
        sub_path = os.path.join(current_path, sub)
        sub_token = get_browse_token(sub_path)
        icon = "🔗" if is_sym else "📁"
        current_row.append(
            InlineKeyboardButton(
                f"{icon} {sub[:18]}",
                callback_data=f"br:nav:{sub_token}",
            )
        )
        if len(current_row) == 2:
            subdir_rows.append(current_row)
            current_row = []
    if current_row:
        subdir_rows.append(current_row)

    buttons.extend(subdir_rows)

    # Pagination controls when more than one page
    if total_pages > 1:
        h_bit = "1" if show_hidden else "0"
        pg_row = []
        if page > 0:
            pg_row.append(
                InlineKeyboardButton(
                    "◀️ Prev",
                    callback_data=f"br:p{page - 1}h{h_bit}:{curr_token}",
                )
            )
        pg_row.append(
            InlineKeyboardButton(
                f"{page + 1}/{total_pages}",
                callback_data=f"br:p{page}h{h_bit}:{curr_token}",
            )
        )
        if page + 1 < total_pages:
            pg_row.append(
                InlineKeyboardButton(
                    "Next ▶️",
                    callback_data=f"br:p{page + 1}h{h_bit}:{curr_token}",
                )
            )
        buttons.append(pg_row)

    hidden_note = " (incl. hidden)" if show_hidden else ""
    page_note = f" • Page {page + 1}/{total_pages}" if total_pages > 1 else ""
    text = (
        f"📂 <b>Directory Browser</b>\n\n"
        f"📍 <code>{html.escape(current_path)}</code>\n\n"
        f"Subdirectories: {len(subdirs)}{hidden_note}{page_note}\n"
        f"<i>Tap a folder to navigate, or tap an action button above:</i>"
    )

    return text, InlineKeyboardMarkup(buttons)
