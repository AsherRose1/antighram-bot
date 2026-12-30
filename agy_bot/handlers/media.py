"""
agy_bot/handlers/media.py — Document and photo forwarding to agy.

Accepts documents and photos from allowlisted private chats only, downloads
them via streaming into a workspace-confined inbox directory (.antighram-inbox)
with sanitized unique filenames and mode 0600, enforces Telegram's 50 MB limit
before and during download, rejects sensitive filenames/extensions and secret
file contents (reusing helpers in agy_bot.rendering.images), and forwards only
the saved absolute path plus the caption/default instruction to agy.
"""

import asyncio
import datetime
import mimetypes
import os
import re
import secrets
import stat
import time
import urllib.parse
from typing import Optional, Sequence, Tuple

import httpx
from telegram import Update, error as tg_error
from telegram.ext import ContextTypes

from agy_bot.agy.print_mode import handle_print_message
from agy_bot.config import log, redact_secrets
from agy_bot.rendering.images import (
    IMAGE_EXTENSIONS,
    MAX_DOCUMENT_BYTES,
    is_sensitive_path,
    is_within_workspace,
    sniff_file_for_secrets,
)
from agy_bot.rendering.text import update_allowed
from agy_bot.session import SESSIONS, ChatSession, save_sessions
from agy_bot.workspace.history import remember_workspace
from agy_bot.workspace.resolver import get_default_workspace

INBOX_DIR_NAME = ".antighram-inbox"
DOWNLOAD_CHUNK_SIZE = 65536
MEDIA_DOWNLOAD_TIMEOUT = int(os.environ.get("AGY_MEDIA_DOWNLOAD_TIMEOUT", "120"))
_MAX_STEM_LEN = 80
_MAX_EXT_LEN = 16
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


class MediaError(Exception):
    """Error carrying a safe, user-facing message (never contains secrets)."""


class MediaTooLargeError(MediaError):
    pass


class MediaRejectedError(MediaError):
    pass


def _too_large_message() -> str:
    mb = MAX_DOCUMENT_BYTES // (1024 * 1024)
    return f"⚠️ File is too large (exceeds the {mb} MB limit)."


def pick_largest_photo(photos: Sequence):
    """Select the largest PhotoSize by pixel area, breaking ties by file_size."""
    if not photos:
        return None
    return max(
        photos,
        key=lambda p: (
            (getattr(p, "width", 0) or 0) * (getattr(p, "height", 0) or 0),
            getattr(p, "file_size", 0) or 0,
        ),
    )


def sanitize_filename(raw_name: str, fallback: str = "file") -> str:
    """Return a safe single-component filename free of traversal and special chars."""
    name = (raw_name or "").replace("\x00", "").strip()
    parts = [p for p in re.split(r"[/\\]+", name) if p and p not in (".", "..")]
    base = parts[-1] if parts else ""
    base = _SAFE_NAME_RE.sub("_", base)
    base = re.sub(r"_+", "_", base)
    base = base.lstrip(".-_")
    if not base:
        base = fallback

    stem, ext = os.path.splitext(base)
    if ext:
        ext = ext[:_MAX_EXT_LEN]
        if not ext.startswith(".") or not re.fullmatch(r"\.[A-Za-z0-9]+", ext):
            ext = ""
    stem = stem.strip(".-_")[:_MAX_STEM_LEN]
    if not stem:
        stem = fallback
    return f"{stem}{ext}"


def ensure_inbox_dir(workspace: str) -> Tuple[str, str]:
    """Ensure `<workspace>/.antighram-inbox` exists, is not a symlink, and is confined."""
    if not workspace:
        raise MediaError("⚠️ No active workspace is configured.")
    workspace_real = os.path.realpath(os.path.abspath(workspace))
    if not os.path.isdir(workspace_real):
        raise MediaError("⚠️ Current workspace directory does not exist.")

    inbox_path = os.path.join(workspace_real, INBOX_DIR_NAME)
    if os.path.islink(inbox_path):
        raise MediaError("⚠️ Workspace inbox path is a symlink; refusing to write.")

    os.makedirs(inbox_path, mode=0o700, exist_ok=True)
    if os.path.islink(inbox_path):
        raise MediaError("⚠️ Workspace inbox path is a symlink; refusing to write.")

    inbox_real = os.path.realpath(inbox_path)
    if not is_within_workspace(inbox_real, workspace_real):
        raise MediaError("⚠️ Workspace inbox escapes the current workspace; refusing to write.")

    if os.name == "posix":
        try:
            os.chmod(inbox_real, 0o700)
        except OSError:
            pass

    return workspace_real, inbox_real


def create_unique_inbox_file(
    inbox_real: str,
    workspace_real: str,
    clean_name: str,
) -> Tuple[str, int]:
    """Atomically create a unique mode-0600 file inside inbox_real (no overwrite, no symlink)."""
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    open_flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)

    for _ in range(8):
        unique_name = f"{stamp}-{secrets.token_hex(6)}-{clean_name}"
        candidate = os.path.join(inbox_real, unique_name)
        if os.path.islink(candidate):
            continue
        if not is_within_workspace(candidate, workspace_real) or not is_within_workspace(candidate, inbox_real):
            raise MediaError("⚠️ Refusing to write outside the workspace inbox.")
        try:
            fd = os.open(candidate, open_flags, 0o600)
        except FileExistsError:
            continue
        if os.name == "posix":
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                os.close(fd)
                _safe_unlink(candidate)
                raise
        real_candidate = os.path.realpath(candidate)
        if not is_within_workspace(real_candidate, workspace_real) or not is_within_workspace(real_candidate, inbox_real):
            os.close(fd)
            _safe_unlink(candidate)
            raise MediaError("⚠️ Refusing to write outside the workspace inbox.")
        return real_candidate, fd

    raise MediaError("⚠️ Could not allocate a unique filename in the workspace inbox.")


def _safe_unlink(path: Optional[str]) -> None:
    if not path:
        return
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    except OSError as exc:
        log.debug("Could not remove partial/rejected upload: %s", redact_secrets(str(exc)))


def build_media_prompt(saved_path: str, media_kind: str, caption: str) -> str:
    """Build the agy prompt referencing only the saved absolute path and instruction."""
    label = "photo" if media_kind == "photo" else "document"
    cleaned_caption = (caption or "").strip()
    if cleaned_caption:
        return (
            f"The user sent a {label} saved at {saved_path}.\n\n"
            f"User instruction:\n{cleaned_caption}"
        )
    if label == "photo":
        return (
            f"The user sent a photo saved at {saved_path}. "
            "Inspect it and help with or describe what is shown."
        )
    return (
        f"The user sent a document saved at {saved_path}. "
        "Inspect it and help with it."
    )


def _derive_remote_basename(file_path: str) -> str:
    parsed = urllib.parse.urlparse(file_path or "")
    path_part = urllib.parse.unquote(parsed.path or "")
    parts = [p for p in re.split(r"[/\\]+", path_part) if p and p not in (".", "..")]
    return parts[-1] if parts else ""


def _resolve_filename(
    media_kind: str,
    raw_name: str,
    tg_file_path: str,
    mime_type: Optional[str],
) -> str:
    """Validate sensitive raw names and return a sanitized filename."""
    if raw_name and is_sensitive_path(raw_name):
        raise MediaRejectedError(
            "⚠️ Refusing to forward this file: sensitive filename or extension detected."
        )

    remote_base = _derive_remote_basename(tg_file_path)

    if media_kind == "photo":
        ext = os.path.splitext(remote_base)[1].lower()
        if ext not in IMAGE_EXTENSIONS:
            ext = ".jpg"
        clean = sanitize_filename(f"photo{ext}", fallback="photo.jpg")
    else:
        chosen = raw_name.strip() if raw_name else ""
        if not chosen and remote_base:
            if is_sensitive_path(remote_base):
                raise MediaRejectedError(
                    "⚠️ Refusing to forward this file: sensitive filename or extension detected."
                )
            chosen = remote_base
        if not chosen:
            guessed = mimetypes.guess_extension(mime_type or "") or ""
            if guessed and is_sensitive_path(f"document{guessed}"):
                guessed = ""
            chosen = f"document{guessed}"
        clean = sanitize_filename(chosen, fallback="document")

    if is_sensitive_path(clean):
        raise MediaRejectedError(
            "⚠️ Refusing to forward this file: sensitive filename or extension detected."
        )
    return clean


def _is_allowed_download_url(url: str, bot=None) -> bool:
    parsed = urllib.parse.urlparse(url or "")
    if parsed.scheme == "https" and parsed.netloc:
        return True
    if parsed.scheme == "http" and parsed.netloc:
        base_url = getattr(bot, "base_file_url", None) if bot is not None else None
        if isinstance(base_url, str) and base_url.startswith("http://") and url.startswith(base_url):
            return True
    return False


async def _stream_local_to_file(
    src_path: str,
    dest_file,
    max_bytes: int,
) -> int:
    st = os.stat(src_path)
    if not stat.S_ISREG(st.st_mode):
        raise MediaError("⚠️ Telegram returned an unsupported local file path.")
    if st.st_size > max_bytes:
        raise MediaTooLargeError(_too_large_message())

    total = 0

    def _copy_sync() -> int:
        nonlocal total
        with open(src_path, "rb") as src:
            while True:
                chunk = src.read(DOWNLOAD_CHUNK_SIZE)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise MediaTooLargeError(_too_large_message())
                dest_file.write(chunk)
        dest_file.flush()
        return total

    return await asyncio.to_thread(_copy_sync)


async def _stream_url_to_file(
    url: str,
    dest_file,
    max_bytes: int,
    timeout: float,
    bot=None,
) -> int:
    if not _is_allowed_download_url(url, bot=bot):
        raise MediaError("⚠️ Telegram returned an unsupported download URL.")

    httpx_timeout = httpx.Timeout(timeout, connect=min(20.0, timeout))
    total = 0
    async with httpx.AsyncClient(
        timeout=httpx_timeout,
        follow_redirects=False,
    ) as client:
        async with client.stream(
            "GET",
            url,
            headers={"Accept-Encoding": "identity"},
        ) as resp:
            resp.raise_for_status()
            content_length = resp.headers.get("content-length")
            if content_length is not None:
                try:
                    declared = int(content_length.strip())
                except ValueError:
                    declared = None
                if declared is not None and declared > max_bytes:
                    raise MediaTooLargeError(_too_large_message())

            async for chunk in resp.aiter_bytes(chunk_size=DOWNLOAD_CHUNK_SIZE):
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_bytes:
                    raise MediaTooLargeError(_too_large_message())
                dest_file.write(chunk)
            dest_file.flush()
    return total


async def _stream_download_to_file(
    file_path: str,
    dest_file,
    max_bytes: int,
    timeout: float,
    bot=None,
) -> int:
    if not file_path or not isinstance(file_path, str):
        raise MediaError("⚠️ Telegram did not return a download path for this file.")
    parsed = urllib.parse.urlparse(file_path)
    if parsed.scheme == "" and os.path.isabs(file_path):
        return await _stream_local_to_file(file_path, dest_file, max_bytes)
    return await _stream_url_to_file(file_path, dest_file, max_bytes, timeout, bot=bot)


async def download_and_validate_media(
    bot,
    *,
    workspace: str,
    media_kind: str,
    file_id: Optional[str],
    raw_name: str = "",
    mime_type: Optional[str] = None,
    declared_size: Optional[int] = None,
    max_bytes: int = MAX_DOCUMENT_BYTES,
    timeout: float = MEDIA_DOWNLOAD_TIMEOUT,
) -> str:
    """Validate, stream-download into workspace inbox (0600), and secret-sniff a file.

    Returns the canonical absolute path inside `<workspace>/.antighram-inbox`.
    Raises MediaError with a safe user-facing message on any rejection or failure,
    leaving no partial or rejected files on disk.
    """
    if not file_id or not isinstance(file_id, str) or not file_id.strip():
        raise MediaError("⚠️ This attachment is missing a file identifier and cannot be downloaded.")

    if declared_size is not None and declared_size > max_bytes:
        raise MediaTooLargeError(_too_large_message())

    # Reject sensitive filenames/extensions before contacting Telegram's file API.
    if media_kind == "document" and raw_name and is_sensitive_path(raw_name):
        log.warning("Rejected uploaded document due to sensitive filename")
        raise MediaRejectedError(
            "⚠️ Refusing to forward this file: sensitive filename or extension detected."
        )

    try:
        tg_file = await asyncio.wait_for(bot.get_file(file_id), timeout=timeout)
    except asyncio.TimeoutError:
        raise MediaError("⏱️ Timed out requesting file info from Telegram. Please try again.")
    except tg_error.BadRequest as exc:
        low = str(exc).lower()
        if "too big" in low or "file size" in low:
            raise MediaError(
                "⚠️ Telegram refused to download this file because it exceeds the Bot API download limit."
            )
        log.warning("Telegram get_file rejected attachment: %s", redact_secrets(str(exc)))
        raise MediaError("⚠️ Telegram rejected the download request for this file.")
    except tg_error.TimedOut:
        raise MediaError("⏱️ Timed out requesting file info from Telegram. Please try again.")
    except Exception as exc:
        log.warning("Telegram get_file failed: %s", redact_secrets(str(exc)))
        raise MediaError("⚠️ Could not retrieve file metadata from Telegram. Please try again.")

    remote_size = getattr(tg_file, "file_size", None)
    if remote_size is not None and remote_size > max_bytes:
        raise MediaTooLargeError(_too_large_message())

    tg_file_path = getattr(tg_file, "file_path", None) or ""
    if not tg_file_path:
        raise MediaError("⚠️ Telegram did not return a download path for this file.")

    clean_name = _resolve_filename(media_kind, raw_name, tg_file_path, mime_type)

    saved_path: Optional[str] = None
    fd: Optional[int] = None
    dest_file = None
    completed = False

    try:
        workspace_real, inbox_real = ensure_inbox_dir(workspace)
        saved_path, fd = create_unique_inbox_file(inbox_real, workspace_real, clean_name)
        dest_file = os.fdopen(fd, "wb")
        fd = None

        total = await asyncio.wait_for(
            _stream_download_to_file(
                tg_file_path,
                dest_file,
                max_bytes=max_bytes,
                timeout=timeout,
                bot=bot,
            ),
            timeout=timeout,
        )
        dest_file.close()
        dest_file = None

        if media_kind == "photo" and total == 0:
            raise MediaError("⚠️ Downloaded photo was empty. Please try sending it again.")

        secret_reason = await asyncio.to_thread(
            sniff_file_for_secrets,
            saved_path,
            filename=raw_name or clean_name,
            mime_type=mime_type,
        )
        if secret_reason:
            log.warning("Rejected uploaded %s: detected %s", media_kind, secret_reason)
            raise MediaRejectedError(
                f"⚠️ Refusing to forward this file: content appears to contain {secret_reason}."
            )

        completed = True
        return saved_path
    except MediaError:
        raise
    except (asyncio.TimeoutError, httpx.TimeoutException, tg_error.TimedOut):
        raise MediaError("⏱️ File download timed out. Please try again.")
    except OSError as exc:
        log.warning("Disk error saving uploaded %s: %s", media_kind, redact_secrets(str(exc)))
        raise MediaError(
            "⚠️ Could not save the file to workspace disk (check free space and permissions)."
        )
    except httpx.HTTPError as exc:
        log.warning("HTTP error downloading uploaded %s: %s", media_kind, redact_secrets(str(exc)))
        raise MediaError("⚠️ Could not download the file from Telegram. Please try again.")
    except Exception as exc:
        log.warning("Unexpected error downloading uploaded %s: %s", media_kind, redact_secrets(str(exc)))
        raise MediaError("⚠️ Could not download or validate the file. Please try again.")
    finally:
        if dest_file is not None:
            try:
                dest_file.close()
            except Exception:
                pass
        if fd is not None:
            try:
                os.close(fd)
            except Exception:
                pass
        if not completed:
            _safe_unlink(saved_path)


async def on_media(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    """Handle incoming photo and document messages from allowlisted private chats."""
    chat_id = update_allowed(update)
    if chat_id is None or not update.message:
        return

    msg = update.message
    session = SESSIONS.get(chat_id)
    if not session:
        session = ChatSession(
            chat_id=chat_id,
            workspace=get_default_workspace(),
        )
        SESSIONS[chat_id] = session
        save_sessions()

    if session.mode == "interactive":
        if not session.interactive or not session.interactive.child:
            await msg.reply_text(
                "⚠️ Interactive session is not running. Use /interactive again."
            )
            return
    elif session.busy:
        await msg.reply_text(
            "⏳ I'm still working on your previous request."
        )
        return

    photos = getattr(msg, "photo", None)
    document = getattr(msg, "document", None)

    if document is not None:
        media_kind = "document"
        file_id = getattr(document, "file_id", None)
        raw_name = getattr(document, "file_name", None) or ""
        mime_type = getattr(document, "mime_type", None)
        declared_size = getattr(document, "file_size", None)
    elif photos:
        media_kind = "photo"
        best = pick_largest_photo(photos)
        file_id = getattr(best, "file_id", None) if best is not None else None
        raw_name = ""
        mime_type = "image/jpeg"
        declared_size = getattr(best, "file_size", None) if best is not None else None
    else:
        await msg.reply_text("⚠️ Could not find a supported photo or document attachment.")
        return

    try:
        saved_path = await download_and_validate_media(
            context.bot,
            workspace=session.workspace,
            media_kind=media_kind,
            file_id=file_id,
            raw_name=raw_name,
            mime_type=mime_type,
            declared_size=declared_size,
        )
    except MediaError as exc:
        await msg.reply_text(str(exc))
        return

    prompt = build_media_prompt(saved_path, media_kind, getattr(msg, "caption", None) or "")

    if session.mode == "interactive":
        if not session.interactive or not session.interactive.child:
            _safe_unlink(saved_path)
            await msg.reply_text(
                "⚠️ Interactive session is not running. Use /interactive again."
            )
            return
        try:
            session.interactive.child.send(prompt + "\r")
            session.interactive.dirty = True
            session.interactive.last_data_at = time.time()
        except Exception as exc:
            await msg.reply_text(
                "⚠️ Could not send message to agy:\n" + redact_secrets(str(exc))
            )
        return

    if session.busy:
        _safe_unlink(saved_path)
        await msg.reply_text(
            "⏳ I'm still working on your previous request."
        )
        return

    remember_workspace(session.workspace)

    from agy_bot.handlers.session_cmds import _BACKGROUND_TASKS

    session.busy = True
    session.print_stop_requested = False
    task = asyncio.create_task(
        handle_print_message(
            context.application,
            session,
            prompt,
        )
    )
    session.print_task = task
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)
