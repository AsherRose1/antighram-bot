"""
Conversation tracking, persistence, and Telegram inline markup.
"""

from datetime import datetime
import html
import json
import os
import re
import time
from typing import Dict, List, Optional, Tuple

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from agy_bot.config import get_brain_dir, log, redact_secrets
from agy_bot.workspace.browse_token import safe_callback_data


CONVERSATION_HISTORY_FILE = os.path.expanduser("~/.antighram-conversations.json")
BRAIN_DIR = get_brain_dir()
HISTORY_PAGE_SIZE = 6
MAX_HISTORY_ITEMS = 100
_MAX_TG_MESSAGE_LEN = 3900

# Conversation IDs are UUIDs; accept a full ID or a hex prefix of one.
# Anything else is rejected before it reaches argv or session state.
_CONV_ID_RE = re.compile(r"^[0-9a-fA-F][0-9a-fA-F-]{3,35}$")


def valid_conv_id_or_prefix(value: str) -> bool:
    return bool(isinstance(value, str) and _CONV_ID_RE.match(value) and not value.endswith("-"))


def clean_prompt_preview(text: str, max_len: int = 35) -> str:
    """Clean and redact prompt string for display as a button label or preview snippet."""
    if not text or not isinstance(text, str):
        return "Untitled Conversation"

    # Redact before stripping/truncating so partial tokens cannot slip past regexes.
    cleaned = redact_secrets(text)
    cleaned = re.sub(r"<[^>]+>", "", cleaned)
    cleaned = " ".join(cleaned.split()).strip()

    if not cleaned:
        return "Untitled Conversation"

    if len(cleaned) > max_len:
        return cleaned[: max_len - 1] + "…"
    return cleaned


def parse_cli_modified(value: Optional[str]) -> float:
    """Parse `agy conversations list` timestamp (`YYYY-MM-DD HH:MM`) into epoch seconds."""
    if not value or not isinstance(value, str):
        return 0.0
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d %H:%M").timestamp()
    except ValueError:
        return 0.0


def format_conversation_time(ts: Optional[float]) -> str:
    """Format epoch seconds in local `YYYY-MM-DD HH:MM` matching agy CLI output."""
    if not isinstance(ts, (int, float)) or isinstance(ts, bool) or ts <= 0:
        return ""
    try:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
    except (OSError, OverflowError, ValueError):
        return ""


def _numeric_ts(entry: dict) -> float:
    for key in ("updated_at", "created_at"):
        val = entry.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
            return float(val)
    return 0.0


def _pick_title(meta_title: Optional[str], fallback_title: Optional[str], conv_id: str) -> str:
    for candidate in (meta_title, fallback_title):
        if candidate and isinstance(candidate, str):
            stripped = candidate.strip()
            if stripped and stripped not in ("Untitled Conversation", "(untitled)"):
                return clean_prompt_preview(stripped, max_len=80)
    return conv_id[:8]


def _normalize_conv_entry(
    *,
    conv_id: str,
    title: str,
    workspace: str,
    model: Optional[str],
    modified: Optional[str],
    sort_ts: float,
    size: Optional[str],
    status: Optional[str],
    active_conv_id: Optional[str],
) -> dict:
    ws = workspace if isinstance(workspace, str) else ""
    model_str = model.strip() if isinstance(model, str) and model.strip() else None
    ws_name = os.path.basename(ws.rstrip("/")) if ws else ""
    mod_display = modified if isinstance(modified, str) and modified.strip() else (format_conversation_time(sort_ts) or None)
    return {
        "id": conv_id,
        "title": title,
        "workspace": ws,
        "workspace_name": ws_name,
        "model": model_str,
        "modified": mod_display,
        "updated_at": sort_ts if sort_ts > 0 else None,
        "size": size if isinstance(size, str) and size.strip() else None,
        "status": status if isinstance(status, str) and status.strip() else None,
        "is_active": bool(active_conv_id and active_conv_id == conv_id),
    }


def load_conversations() -> List[dict]:
    """Load conversation records from JSON file."""
    if not os.path.exists(CONVERSATION_HISTORY_FILE):
        return []

    try:
        with open(CONVERSATION_HISTORY_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, list):
                return data
    except Exception as e:
        log.warning(f"Failed to load conversations from {CONVERSATION_HISTORY_FILE}: {e}")

    return []


def save_conversations(convos: List[dict]) -> None:
    """Save conversation records to JSON file."""
    try:
        tmp_file = f"{CONVERSATION_HISTORY_FILE}.tmp"
        with open(tmp_file, "w", encoding="utf-8") as f:
            json.dump(convos[:50], f, indent=2, ensure_ascii=False)
        os.chmod(tmp_file, 0o600)
        os.replace(tmp_file, CONVERSATION_HISTORY_FILE)
    except Exception as e:
        log.warning(f"Failed to save conversations to {CONVERSATION_HISTORY_FILE}: {e}")


def record_conversation(
    chat_id: int,
    conv_id: str,
    prompt: str,
    workspace: str,
    model: Optional[str] = None,
) -> None:
    """Record or update a conversation in the persistent history store."""
    if not conv_id:
        return

    convos = load_conversations()
    now = time.time()

    existing_idx = None
    for idx, c in enumerate(convos):
        if c.get("id") == conv_id:
            existing_idx = idx
            break

    if existing_idx is not None:
        entry = convos.pop(existing_idx)
        entry["updated_at"] = now
        entry["workspace"] = workspace
        if model:
            entry["model"] = model
        if not entry.get("title") or entry.get("title") == "Untitled Conversation":
            entry["title"] = clean_prompt_preview(prompt)
        convos.insert(0, entry)
    else:
        entry = {
            "id": conv_id,
            "chat_id": chat_id,
            "title": clean_prompt_preview(prompt),
            "workspace": workspace,
            "model": model,
            "created_at": now,
            "updated_at": now,
        }
        convos.insert(0, entry)

    save_conversations(convos)


def discover_brain_conversations(limit: int = 10) -> List[dict]:
    """Scan local brain directory for existing agy conversations."""
    if not os.path.exists(BRAIN_DIR) or not os.path.isdir(BRAIN_DIR):
        return []

    discovered = []
    try:
        entries = []
        for name in os.listdir(BRAIN_DIR):
            full_path = os.path.join(BRAIN_DIR, name)
            if os.path.isdir(full_path) and not name.startswith("."):
                try:
                    mtime = os.path.getmtime(full_path)
                    entries.append((mtime, name, full_path))
                except OSError:
                    continue

        entries.sort(key=lambda x: x[0], reverse=True)

        for mtime, conv_id, path in entries[:limit]:
            transcript_path = os.path.join(path, ".system_generated", "logs", "transcript.jsonl")
            prompt_preview = "Untitled Conversation"
            if os.path.exists(transcript_path):
                try:
                    with open(transcript_path, "r", encoding="utf-8", errors="replace") as f:
                        for line in f:
                            row = json.loads(line)
                            if row.get("type") == "USER_INPUT":
                                prompt_preview = clean_prompt_preview(row.get("content", ""))
                                break
                except Exception:
                    pass

            discovered.append(
                {
                    "id": conv_id,
                    "title": prompt_preview,
                    "workspace": "",
                    "model": None,
                    "created_at": mtime,
                    "updated_at": mtime,
                }
            )
    except Exception as e:
        log.warning(f"Error discovering brain conversations: {e}")

    return discovered


def merge_conversations(
    saved: List[dict],
    cli_convos: Optional[List[dict]] = None,
    brain_convos: Optional[List[dict]] = None,
    *,
    chat_id: Optional[int] = None,
    active_conv_id: Optional[str] = None,
    limit: int = MAX_HISTORY_ITEMS,
) -> Tuple[List[dict], int]:
    """Merge CLI, local JSON, and brain conversation records, newest first.

    When `cli_convos` is not None (CLI listing succeeded), CLI is authoritative
    for which conversations exist while local JSON enriches title/workspace/model.
    When `cli_convos` is None (CLI unavailable), falls back to local JSON + brain.

    Returns (sliced_conversations, total_count_before_limit).
    """
    meta_by_id: Dict[str, dict] = {}
    for c in saved or []:
        if not isinstance(c, dict):
            continue
        cid = c.get("id")
        if not cid or not isinstance(cid, str):
            continue
        if chat_id is not None and c.get("chat_id") not in (None, chat_id):
            continue
        prev = meta_by_id.get(cid)
        if prev is None or _numeric_ts(c) >= _numeric_ts(prev):
            meta_by_id[cid] = c

    merged: List[dict] = []
    seen = set()

    if cli_convos is not None:
        for c in cli_convos:
            if not isinstance(c, dict):
                continue
            cid = c.get("id")
            if not cid or not isinstance(cid, str) or cid in seen:
                continue
            seen.add(cid)
            meta = meta_by_id.get(cid, {})
            cli_ts = parse_cli_modified(c.get("modified"))
            meta_ts = _numeric_ts(meta)
            sort_ts = max(cli_ts, meta_ts)
            merged.append(
                _normalize_conv_entry(
                    conv_id=cid,
                    title=_pick_title(meta.get("title"), c.get("title"), cid),
                    workspace=meta.get("workspace") or "",
                    model=meta.get("model"),
                    modified=c.get("modified"),
                    sort_ts=sort_ts,
                    size=c.get("size"),
                    status=c.get("status"),
                    active_conv_id=active_conv_id,
                )
            )
    else:
        for cid, meta in meta_by_id.items():
            if cid in seen:
                continue
            seen.add(cid)
            sort_ts = _numeric_ts(meta)
            merged.append(
                _normalize_conv_entry(
                    conv_id=cid,
                    title=_pick_title(meta.get("title"), None, cid),
                    workspace=meta.get("workspace") or "",
                    model=meta.get("model"),
                    modified=None,
                    sort_ts=sort_ts,
                    size=None,
                    status="saved",
                    active_conv_id=active_conv_id,
                )
            )
        for c in brain_convos or []:
            if not isinstance(c, dict):
                continue
            cid = c.get("id")
            if not cid or not isinstance(cid, str) or cid in seen:
                continue
            seen.add(cid)
            sort_ts = _numeric_ts(c)
            merged.append(
                _normalize_conv_entry(
                    conv_id=cid,
                    title=_pick_title(None, c.get("title"), cid),
                    workspace="",
                    model=None,
                    modified=None,
                    sort_ts=sort_ts,
                    size=None,
                    status="brain",
                    active_conv_id=active_conv_id,
                )
            )

    merged.sort(key=lambda item: (-(item.get("updated_at") or 0.0), item["id"]))
    total = len(merged)
    if limit and limit > 0:
        return merged[:limit], total
    return merged, total


def get_recent_conversations(chat_id: Optional[int] = None, limit: int = 8) -> List[dict]:
    """Get recent conversations from local store + brain fallback, newest first."""
    saved = load_conversations()
    brain = discover_brain_conversations(limit=max(limit, 50))
    convos, _ = merge_conversations(
        saved,
        cli_convos=None,
        brain_convos=brain,
        chat_id=chat_id,
        limit=limit,
    )
    return convos


def paginate_conversations(
    convos: List[dict],
    page: int = 0,
    page_size: int = HISTORY_PAGE_SIZE,
) -> Tuple[List[dict], int, int]:
    """Slice conversations into a clamped page. Returns (items, page, total_pages)."""
    size = max(1, int(page_size))
    total_pages = max(1, (len(convos) + size - 1) // size)
    safe_page = max(0, min(int(page), total_pages - 1))
    start = safe_page * size
    return convos[start : start + size], safe_page, total_pages


def _format_history_entry_html(idx: int, c: dict) -> str:
    cid = c.get("id", "")
    title = html.escape(c.get("title") or cid[:8])
    is_active = bool(c.get("is_active"))
    marker = "● " if is_active else ""
    active_badge = " <i>[active]</i>" if is_active else ""
    lines = [f"{idx}. {marker}<b>{title}</b>{active_badge}"]

    meta_parts = []
    if c.get("modified"):
        meta_parts.append(f"🕒 {html.escape(c['modified'])}")
    if c.get("workspace_name"):
        meta_parts.append(f"📂 <code>{html.escape(c['workspace_name'])}</code>")
    if c.get("model"):
        meta_parts.append(f"🤖 <code>{html.escape(c['model'])}</code>")
    if c.get("size"):
        meta_parts.append(html.escape(c["size"]))
    if meta_parts:
        lines.append("   " + " · ".join(meta_parts))

    lines.append(f"   ID: <code>{html.escape(cid[:8])}</code>")
    return "\n".join(lines)


def render_conversations_markup(
    chat_id: int,
    current_conv_id: Optional[str] = None,
    *,
    convos: Optional[List[dict]] = None,
    total: Optional[int] = None,
    page: int = 0,
    page_size: int = HISTORY_PAGE_SIZE,
    warning: Optional[str] = None,
    footer_html: str = "",
) -> Tuple[str, InlineKeyboardMarkup]:
    """Render paginated chat history list and inline keyboard buttons."""
    if convos is None:
        items = get_recent_conversations(chat_id=chat_id, limit=MAX_HISTORY_ITEMS)
        for item in items:
            item["is_active"] = bool(current_conv_id and item.get("id") == current_conv_id)
    else:
        items = convos

    total_count = total if isinstance(total, int) and total >= len(items) else len(items)
    page_items, safe_page, total_pages = paginate_conversations(
        items, page=page, page_size=page_size
    )

    active_display = (
        f"<code>{html.escape(current_conv_id[:8])}…</code>"
        if current_conv_id
        else "<i>None (fresh chat)</i>"
    )

    page_meta = f" · Page {safe_page + 1}/{total_pages}" if total_pages > 1 else ""
    count_meta = f" ({total_count} total)" if total_count else ""
    header = (
        f"<b>Chat History</b>{page_meta}{count_meta}\n"
        f"Active: {active_display}"
    )
    if total_count > len(items):
        header += f"\n<i>Showing newest {len(items)} of {total_count}.</i>"
    if warning:
        header += f"\n<i>({html.escape(warning)})</i>"

    buttons = []
    entry_blocks: List[str] = []
    start_idx = safe_page * max(1, int(page_size))

    for offset, c in enumerate(page_items):
        idx = start_idx + offset + 1
        c_id = c.get("id", "")
        is_active = bool(current_conv_id and current_conv_id == c_id)
        entry_blocks.append(_format_history_entry_html(idx, {**c, "is_active": is_active}))

        if not valid_conv_id_or_prefix(c_id):
            continue
        cb_data = safe_callback_data("conv:", c_id)
        if not cb_data:
            continue

        title = c.get("title") or c_id[:8]
        max_title_len = 24 if is_active else 34
        title_display = title if len(title) <= max_title_len else title[: max_title_len - 1] + "…"
        prefix = f"● {idx}. " if is_active else f"{idx}. "
        suffix = " [active]" if is_active else ""
        buttons.append([InlineKeyboardButton(f"{prefix}{title_display}{suffix}", callback_data=cb_data)])

    if total_pages > 1:
        nav_row = []
        if safe_page > 0:
            nav_row.append(
                InlineKeyboardButton("◀️ Prev", callback_data=f"conv_page:{safe_page - 1}")
            )
        nav_row.append(
            InlineKeyboardButton(f"{safe_page + 1}/{total_pages}", callback_data=f"conv_page:{safe_page}")
        )
        if safe_page < total_pages - 1:
            nav_row.append(
                InlineKeyboardButton("Next ▶️", callback_data=f"conv_page:{safe_page + 1}")
            )
        buttons.append(nav_row)

    control_row = [
        InlineKeyboardButton("➕ New Chat", callback_data="conv_new"),
        InlineKeyboardButton("🔄 Refresh", callback_data=f"conv_refresh:{safe_page}"),
    ]
    buttons.append(control_row)

    if entry_blocks:
        body = "\n\n".join(entry_blocks)
        hint = "<i>Tap a conversation below to reopen it, or <b>➕ New Chat</b>:</i>"
        text = f"{header}\n\n{body}\n\n{hint}"
    else:
        text = f"{header}\n\n<i>No saved conversations yet. Send a message to start one!</i>"

    if footer_html:
        text += footer_html

    if len(text) > _MAX_TG_MESSAGE_LEN:
        reserve = len(footer_html) + 64
        allowed_len = max(200, _MAX_TG_MESSAGE_LEN - reserve)
        base = text[: len(text) - len(footer_html)] if footer_html else text
        text = base[:allowed_len].rstrip() + "\n…" + footer_html

    return text, InlineKeyboardMarkup(buttons)
