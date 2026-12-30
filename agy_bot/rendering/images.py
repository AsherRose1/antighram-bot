"""
Artifact (image and document) detection, deduplication, and sending.
"""

import hashlib
import html
import os
import re
import urllib.parse
from typing import List, Optional

from telegram.ext import Application
from telegram.constants import ParseMode

from agy_bot.config import redact_secrets
from agy_bot.rendering.markdown import markdown_to_html, format_footer
from agy_bot.rendering.text import split_markdown_chunks
from agy_bot.rendering.thinking import _retry_after_seconds


IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
DOCUMENT_EXTENSIONS = {
    ".apk", ".aab", ".zip", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".7z",
    ".pdf", ".txt", ".md", ".csv", ".json", ".xml", ".html", ".svg",
    ".epub", ".docx", ".xlsx", ".pptx",
}
ARTIFACT_EXTENSIONS = IMAGE_EXTENSIONS | DOCUMENT_EXTENSIONS
# Extensions eligible for automatic fallback scan / tool-event scan (avoids spamming
# source/intermediate .txt/.md/.json/.xml files that were merely inspected or built).
FALLBACK_DOCUMENT_EXTENSIONS = {
    ".apk", ".aab", ".zip", ".pdf", ".epub", ".docx", ".xlsx", ".pptx",
}
EVENT_ARTIFACT_EXTENSIONS = IMAGE_EXTENSIONS | FALLBACK_DOCUMENT_EXTENSIONS

MAX_PHOTO_BYTES = 10 * 1024 * 1024
MAX_DOCUMENT_BYTES = 50 * 1024 * 1024

_SKIP_SCAN_DIRS = {"node_modules", "venv", ".venv", "__pycache__", "build"}

_SENSITIVE_DIR_NAMES = {".ssh", ".gnupg", ".aws", ".git", ".kube", ".netrc", ".docker"}
_SENSITIVE_EXTENSIONS = {
    ".pem", ".key", ".jks", ".keystore", ".p12", ".pfx", ".crt", ".der",
    ".csr", ".ppk", ".kdbx", ".ovpn", ".gpg", ".asc", ".age", ".env",
    ".sqlite", ".sqlite3", ".db",
}
_SENSITIVE_EXACT_NAMES = {
    ".antighram-config.json",
    ".antighram-sessions.json",
    ".antighram-workspaces.json",
    ".antighram-conversations.json",
    ".npmrc",
    ".pypirc",
    ".git-credentials",
    ".htpasswd",
    "authorized_keys",
    "known_hosts",
    "kubeconfig",
    "credentials",
}
_SENSITIVE_PREFIXES = (".env", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519")
_SENSITIVE_MULTI_EXT_RE = re.compile(
    r"(?:^|\.)(?:env|pem|jks|keystore|p12|pfx|ppk|kdbx)(?:\.|$)",
    re.IGNORECASE,
)
_SENSITIVE_NAME_RE = re.compile(
    r"(^|[^a-z0-9])"
    r"(secret|secrets|credential|credentials|password|passwords|passwd|"
    r"private[_-]?key|api[_-]?key|auth[_-]?token|access[_-]?token|"
    r"bot[_-]?token|refresh[_-]?token|keystore|service[_-]?account|"
    r"kubeconfig|authorized_keys|known_hosts|token|tokens|session|sessions|cookies?)"
    r"([^a-z0-9]|$)",
    re.IGNORECASE,
)

def _ext_pattern(extensions) -> str:
    return "|".join(
        re.escape(ext.lstrip("."))
        for ext in sorted(extensions, key=lambda s: (-len(s), s))
    )

_ARTIFACT_EXT_RE = _ext_pattern(ARTIFACT_EXTENSIONS)
_EVENT_EXT_RE = _ext_pattern(EVENT_ARTIFACT_EXTENSIONS)


def is_sensitive_path(path: str, workspace_real: Optional[str] = None) -> bool:
    """Return True if path looks like a secret, key, credential, or .env file."""
    check_path = path
    if workspace_real:
        try:
            check_path = os.path.relpath(path, workspace_real)
        except ValueError:
            return True

    parts = [p for p in re.split(r"[/\\]+", check_path) if p and p != "."]
    if not parts:
        return True

    # Check every directory component for sensitive hidden dirs / .env dirs
    for part in parts[:-1]:
        low = part.lower()
        if low in _SENSITIVE_DIR_NAMES or low.startswith(".env"):
            return True

    basename = parts[-1]
    base_low = basename.lower()
    if base_low in _SENSITIVE_EXACT_NAMES or base_low in _SENSITIVE_DIR_NAMES:
        return True
    if base_low.startswith(_SENSITIVE_PREFIXES):
        return True
    if os.path.splitext(base_low)[1] in _SENSITIVE_EXTENSIONS:
        return True
    if _SENSITIVE_MULTI_EXT_RE.search(base_low):
        return True
    if _SENSITIVE_NAME_RE.search(base_low):
        return True
    return False


def is_within_workspace(path: str, workspace_real: str) -> bool:
    """Return True iff resolved `path` is strictly inside resolved `workspace_real`."""
    if not path or not workspace_real:
        return False
    root = os.path.realpath(os.path.abspath(workspace_real))
    target = os.path.realpath(os.path.abspath(path))
    try:
        return os.path.commonpath([target, root]) == root and target != root
    except ValueError:
        return False


_TEXT_LIKE_EXTENSIONS = {
    ".txt", ".md", ".json", ".csv", ".tsv", ".xml", ".html", ".htm",
    ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".log",
    ".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx",
    ".sh", ".bash", ".zsh", ".env", ".properties", ".sql", ".svg",
    ".go", ".rs", ".java", ".kt", ".c", ".h", ".cpp", ".hpp",
    ".rb", ".php", ".tf", ".tfvars", ".gradle", ".lock", ".pem", ".key",
}

_TEXT_LIKE_MIMES = {
    "application/json",
    "application/xml",
    "application/x-yaml",
    "application/yaml",
    "application/javascript",
    "application/x-javascript",
    "application/x-sh",
    "application/x-shellscript",
    "application/x-httpd-php",
    "application/toml",
    "application/sql",
    "application/x-pem-file",
    "application/pkcs8",
}

_PRIVATE_KEY_PATTERNS = (
    (
        re.compile(rb"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
        "private key",
    ),
    (
        re.compile(rb"PuTTY-User-Key-File-\d+"),
        "private key",
    ),
)

_SECRET_TEXT_PATTERNS = (
    # Telegram bot tokens (reuse the project's canonical pattern from config.py).
    (re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{25,}\b"), "bot token"),
    # Cloud / API tokens with distinctive prefixes.
    (re.compile(r"\b(?:AKIA|ASIA|AGPA|AIDA|AROA|AIPA|ANPA|ANVA)[0-9A-Z]{16}\b"), "cloud access key"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}\b"), "API token"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}\b"), "API token"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"), "API key"),
    (re.compile(r"\bsk-(?:proj-|ant-api\d+-|live_|test_)?[A-Za-z0-9_-]{20,}\b"), "API key"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"), "API token"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"), "JWT token"),
    # High-signal env/config assignments (skip obvious placeholders).
    (
        re.compile(
            r"(?im)^\s*(?:export\s+)?"
            r"(?:TELEGRAM_BOT_TOKEN|AWS_SECRET_ACCESS_KEY|PRIVATE_KEY|"
            r"API_KEY|API_SECRET|SECRET_KEY|ACCESS_TOKEN|AUTH_TOKEN|"
            r"REFRESH_TOKEN|CLIENT_SECRET|BOT_TOKEN|DB_PASSWORD|"
            r"DATABASE_PASSWORD|PASSWORD|PASSWD)"
            r"\s*[:=]\s*['\"]?"
            r"(?!(?:<|\$\{|your[_-]|example|placeholder|changeme|xxx+|\*+|none\b|null\b|true\b|false\b))"
            r"([^\s'\"#,;]{12,})"
        ),
        "credential assignment",
    ),
)

_MAX_SECRET_SCAN_BYTES = 2 * 1024 * 1024
_SECRET_SCAN_CHUNK = 64 * 1024
_SECRET_SCAN_OVERLAP = 512


def _looks_text_like(sample: bytes, filename: str = "", mime_type: Optional[str] = None) -> bool:
    ext = os.path.splitext((filename or "").lower())[1]
    if ext in _TEXT_LIKE_EXTENSIONS:
        return True
    mime = (mime_type or "").split(";", 1)[0].strip().lower()
    if mime.startswith("text/") or mime in _TEXT_LIKE_MIMES:
        return True
    if not sample or b"\x00" in sample:
        return False
    # Check if sample is mostly printable UTF-8 text.
    try:
        text = sample.decode("utf-8", errors="ignore")
    except Exception:
        return False
    if not text:
        return False
    printable = sum(1 for ch in text if ch.isprintable() or ch in "\r\n\t")
    return (printable / len(text)) >= 0.9


def sniff_secret_content(
    data: bytes,
    filename: str = "",
    mime_type: Optional[str] = None,
    *,
    force_text: bool = False,
) -> Optional[str]:
    """Inspect bytes for obvious private keys or secret tokens.

    Returns a safe category label if sensitive material is detected, or None.
    Never returns or logs the matched secret value.
    """
    if not data:
        return None

    for pattern, label in _PRIVATE_KEY_PATTERNS:
        if pattern.search(data):
            return label

    if not force_text and not _looks_text_like(data, filename=filename, mime_type=mime_type):
        return None

    text = data.decode("utf-8", errors="ignore")
    if '"service_account"' in text and '"private_key"' in text:
        return "service account credentials"

    for pattern, label in _SECRET_TEXT_PATTERNS:
        if pattern.search(text):
            return label
    return None


def sniff_file_for_secrets(
    path: str,
    filename: str = "",
    mime_type: Optional[str] = None,
) -> Optional[str]:
    """Scan a file (bounded, overlapping chunks) for obvious secret material.

    Returns a safe category label if detected, or None.
    """
    try:
        size = os.path.getsize(path)
    except OSError:
        return None
    if size <= 0:
        return None

    with open(path, "rb") as f:
        head = f.read(_SECRET_SCAN_CHUNK)
        is_text = _looks_text_like(head, filename=filename or path, mime_type=mime_type)
        found = sniff_secret_content(head, filename=filename or path, mime_type=mime_type, force_text=is_text)
        if found or not is_text:
            return found

        scanned = len(head)
        overlap = head[-_SECRET_SCAN_OVERLAP:] if len(head) > _SECRET_SCAN_OVERLAP else head
        while scanned < _MAX_SECRET_SCAN_BYTES:
            chunk = f.read(_SECRET_SCAN_CHUNK)
            if not chunk:
                break
            scanned += len(chunk)
            found = sniff_secret_content(
                overlap + chunk,
                filename=filename or path,
                mime_type=mime_type,
                force_text=True,
            )
            if found:
                return found
            overlap = chunk[-_SECRET_SCAN_OVERLAP:] if len(chunk) > _SECRET_SCAN_OVERLAP else chunk

        # Also inspect the tail of large text-like files so secrets appended at EOF are caught.
        if size > scanned:
            f.seek(max(0, size - _SECRET_SCAN_CHUNK))
            tail = f.read(_SECRET_SCAN_CHUNK)
            found = sniff_secret_content(
                tail,
                filename=filename or path,
                mime_type=mime_type,
                force_text=True,
            )
            if found:
                return found
    return None


def get_image_file_hash(path: str) -> Optional[str]:
    try:
        with open(path, "rb") as f:
            return hashlib.md5(f.read(1024 * 1024)).hexdigest()
    except Exception:
        return None


def find_involved_images(
    text_content: str,
    workspace: str,
    started_at: Optional[float] = None,
    conversation_id: Optional[str] = None,
    events: Optional[List[dict]] = None,
) -> List[str]:
    """
    Detect image and document artifacts (e.g., .png, .apk, .zip, .pdf, .txt, .md)
    produced or referenced during an agy run.
    Confines every candidate strictly inside workspace after symlink resolution,
    rejects sensitive files (.env, keys, secrets, credentials), and enforces
    Telegram's 50 MB bot document limit.
    Prioritizes explicit references in text/events, and falls back to
    filesystem scan only if nothing was explicitly referenced.
    Deduplicates artifacts by canonical path AND content hash.
    """
    from agy_bot.config import log

    found_paths: List[str] = []
    seen_canonical = set()
    seen_hashes = set()

    if not workspace:
        return found_paths
    workspace_real = os.path.realpath(os.path.abspath(workspace))

    def add_if_valid(candidate: str, allowed_exts=ARTIFACT_EXTENSIONS) -> bool:
        if not candidate:
            return False
        candidate = candidate.strip().strip("'\"`<>")
        if candidate.startswith("file://"):
            candidate = candidate[7:]
        candidate = urllib.parse.unquote(candidate)
        if "\x00" in candidate:
            return False
        candidate = os.path.expanduser(candidate)

        if os.path.isabs(candidate):
            p = os.path.abspath(candidate)
        else:
            p = os.path.abspath(os.path.join(workspace, candidate))

        try:
            if not os.path.isfile(p):
                return False
            ext = os.path.splitext(p)[1].lower()
            if ext not in allowed_exts:
                return False
            real = os.path.realpath(p)
            # Resolve symlinks first, then confine strictly to workspace.
            if not is_within_workspace(real, workspace_real):
                return False
            # Re-check resolved extension too (blocks symlink tricks like x.png -> .env).
            real_ext = os.path.splitext(real)[1].lower()
            if real_ext not in allowed_exts:
                return False
            if is_sensitive_path(real, workspace_real) or is_sensitive_path(p, workspace_real):
                log.info("Skipping sensitive artifact path: %s", os.path.basename(real))
                return False
            size = os.path.getsize(real)
            if size <= 0:
                return False
            if size > MAX_DOCUMENT_BYTES:
                log.warning(
                    "Skipping artifact %s: size %d exceeds Telegram %d-byte limit",
                    os.path.basename(real),
                    size,
                    MAX_DOCUMENT_BYTES,
                )
                return False
            if real not in seen_canonical:
                secret_reason = sniff_file_for_secrets(real, filename=os.path.basename(real))
                if secret_reason:
                    log.warning(
                        "Skipping artifact %s: content appears to contain %s",
                        os.path.basename(real),
                        secret_reason,
                    )
                    return False
                fhash = get_image_file_hash(real)
                if fhash and fhash in seen_hashes:
                    return False
                if fhash:
                    seen_hashes.add(fhash)
                seen_canonical.add(real)
                found_paths.append(real)
                return True
        except (OSError, ValueError):
            pass
        return False

    # 1. Regex for markdown images and links
    md_matches = re.findall(r'!\[.*?\]\((?:file://)?([^\s\)]+)\)', text_content or "")
    for m in md_matches:
        add_if_valid(m, ARTIFACT_EXTENSIONS)

    link_matches = re.findall(
        rf'\[.*?\]\((?:file://)?([^\s\)]+\.(?:{_ARTIFACT_EXT_RE}))\)',
        text_content or "",
        re.IGNORECASE,
    )
    for m in link_matches:
        add_if_valid(m, ARTIFACT_EXTENSIONS)

    # 2. General path mentions in final text response
    path_matches = re.findall(
        rf'(?:file://)?([a-zA-Z0-9_\-\.\\/~]+\.(?:{_ARTIFACT_EXT_RE}))',
        text_content or "",
        re.IGNORECASE,
    )
    for m in path_matches:
        add_if_valid(m, ARTIFACT_EXTENSIONS)

    # 3. Tool events inspection (images + deliverable binary/doc artifacts only)
    if events:
        event_pat = re.compile(
            rf'(?:file://)?([a-zA-Z0-9_\-\.\\/~]+\.(?:{_EVENT_EXT_RE}))',
            re.IGNORECASE,
        )

        def scan_obj(obj):
            if isinstance(obj, str):
                for match in event_pat.findall(obj):
                    add_if_valid(match, EVENT_ARTIFACT_EXTENSIONS)
            elif isinstance(obj, dict):
                for v in obj.values():
                    scan_obj(v)
            elif isinstance(obj, list):
                for v in obj:
                    scan_obj(v)

        for ev in events:
            scan_obj(ev)

    # If explicit artifacts were found in the text response or tool events, return them immediately.
    # This prevents scouring the disk and sending duplicate copies or intermediate debug files.
    if found_paths:
        return found_paths

    # 4. Fallback: Check for newly created images or build deliverables inside the workspace only.
    if started_at is not None:
        threshold = started_at - 3.0
        dirs_to_check = [workspace_real]

        for base_dir in dirs_to_check:
            if not os.path.isdir(base_dir):
                continue
            for root, dirs, files in os.walk(base_dir):
                dirs[:] = [
                    d for d in dirs
                    if not d.startswith(".") and d.lower() not in _SKIP_SCAN_DIRS
                ]
                rel_depth = os.path.relpath(root, base_dir).count(os.sep)
                if rel_depth > 3:
                    dirs.clear()

                for fname in files:
                    ext = os.path.splitext(fname)[1].lower()
                    if ext in EVENT_ARTIFACT_EXTENSIONS:
                        fpath = os.path.join(root, fname)
                        try:
                            if os.path.getmtime(fpath) >= threshold:
                                add_if_valid(fpath, EVENT_ARTIFACT_EXTENSIONS)
                        except OSError:
                            pass

    return found_paths


import asyncio
from telegram import error as tg_error

async def send_images(
    app: Application,
    chat_id: int,
    image_paths: List[str],
):
    from agy_bot.config import log

    for img_path in image_paths:
        if not os.path.isfile(img_path):
            continue

        basename = os.path.basename(img_path)
        real_path = os.path.realpath(img_path)
        real_basename = os.path.basename(real_path)
        ext = os.path.splitext(real_path)[1].lower()
        if (
            ext not in ARTIFACT_EXTENSIONS
            or is_sensitive_path(basename)
            or is_sensitive_path(real_basename)
        ):
            log.warning("Refusing to send sensitive or disallowed file: %s", basename)
            continue

        secret_reason = await asyncio.to_thread(
            sniff_file_for_secrets,
            real_path,
            filename=real_basename,
        )
        if secret_reason:
            log.warning(
                "Refusing to send artifact %s: content appears to contain %s",
                basename,
                secret_reason,
            )
            continue

        is_image = ext in IMAGE_EXTENSIONS
        max_retries = 3
        force_document = (not is_image) or (ext in (".webp", ".gif"))

        for attempt in range(max_retries):
            try:
                size = os.path.getsize(real_path)
                if size <= 0 or size > MAX_DOCUMENT_BYTES:
                    log.warning(
                        "Skipping %s: size %d out of allowed bounds (1..%d bytes)",
                        basename,
                        size,
                        MAX_DOCUMENT_BYTES,
                    )
                    break
                if not force_document and size <= MAX_PHOTO_BYTES:
                    with open(real_path, "rb") as f:
                        await app.bot.send_photo(
                            chat_id=chat_id,
                            photo=f,
                            caption=basename,
                        )
                else:
                    if not is_image or ext in (".webp", ".gif"):
                        caption = basename
                    else:
                        caption = f"{basename} (full resolution)"
                    with open(real_path, "rb") as f:
                        await app.bot.send_document(
                            chat_id=chat_id,
                            document=f,
                            filename=basename,
                            caption=caption,
                        )
                break
            except tg_error.BadRequest as exc:
                if not force_document:
                    log.warning("send_photo rejected %s (%s); retrying as document", basename, redact_secrets(str(exc)))
                    force_document = True
                    continue
                log.warning("Could not send artifact %s as document: %s", basename, redact_secrets(str(exc)))
                break
            except tg_error.RetryAfter as exc:
                delay = _retry_after_seconds(exc) + 0.5
                log.warning("Rate limited sending artifact %s; sleeping %.1f s", basename, delay)
                await asyncio.sleep(delay)
            except (tg_error.TimedOut, tg_error.NetworkError) as exc:
                if attempt < max_retries - 1:
                    backoff = 2.0 * (attempt + 1)
                    log.warning(
                        "Transient error sending artifact %s (%s); retrying in %.1fs (attempt %d/%d)",
                        basename,
                        redact_secrets(str(exc)),
                        backoff,
                        attempt + 1,
                        max_retries,
                    )
                    await asyncio.sleep(backoff)
                else:
                    log.warning("Could not send artifact %s after %d attempts: %s", basename, max_retries, redact_secrets(str(exc)))
            except Exception as exc:
                log.warning("Could not send artifact %s: %s", basename, redact_secrets(str(exc)))
                break


async def send_final_response(
    app: Application,
    chat_id: int,
    response: str,
    model: Optional[str],
    duration: Optional[float],
    images: Optional[List[str]] = None,
):
    from agy_bot.rendering.markdown import response_html
    from agy_bot.config import log

    chunks = split_markdown_chunks(
        response.strip(),
        3500,
    )

    async def _safe_send(formatted_html: str, raw_text: str):
        html_sent = False
        max_retries = 3

        for attempt in range(max_retries):
            try:
                await app.bot.send_message(
                    chat_id,
                    formatted_html,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                )
                html_sent = True
                break
            except tg_error.RetryAfter as exc:
                delay = _retry_after_seconds(exc) + 0.5
                log.warning("Rate limited sending HTML message; sleeping %.1f s", delay)
                await asyncio.sleep(delay)
            except (tg_error.TimedOut, tg_error.NetworkError) as exc:
                if attempt < max_retries - 1:
                    backoff = 1.5 * (attempt + 1)
                    log.warning(
                        "Telegram HTML send transient network error (%s); retrying in %.1fs (attempt %d/%d)",
                        redact_secrets(str(exc)),
                        backoff,
                        attempt + 1,
                        max_retries,
                    )
                    await asyncio.sleep(backoff)
                else:
                    log.warning(
                        "Telegram HTML send timed out/failed after %d attempts (%s); falling back to plain text",
                        max_retries,
                        redact_secrets(str(exc)),
                    )
                    break
            except tg_error.BadRequest as exc:
                log.warning("Telegram HTML parse/formatting error (%s); falling back to plain text", redact_secrets(str(exc)))
                break
            except Exception as exc:
                log.warning("Telegram HTML send unexpected error (%s); falling back to plain text", redact_secrets(str(exc)))
                break

        if html_sent:
            return

        for attempt in range(max_retries):
            try:
                await app.bot.send_message(
                    chat_id,
                    raw_text,
                    parse_mode=None,
                    disable_web_page_preview=True,
                )
                return
            except tg_error.RetryAfter as exc:
                delay = _retry_after_seconds(exc) + 0.5
                log.warning("Rate limited sending plain text message; sleeping %.1f s", delay)
                await asyncio.sleep(delay)
            except (tg_error.TimedOut, tg_error.NetworkError) as exc:
                if attempt < max_retries - 1:
                    backoff = 1.5 * (attempt + 1)
                    log.warning(
                        "Telegram plain text send transient network error (%s); retrying in %.1fs (attempt %d/%d)",
                        redact_secrets(str(exc)),
                        backoff,
                        attempt + 1,
                        max_retries,
                    )
                    await asyncio.sleep(backoff)
                else:
                    log.error(
                        "Telegram plain text send failed after %d attempts: %s",
                        max_retries,
                        redact_secrets(str(exc)),
                    )
                    raise
            except Exception as exc:
                log.error("Telegram plain text send failed: %s", redact_secrets(str(exc)))
                raise

    def _ensure_html_chunks(raw_chunk: str, formatted: str):
        """Re-split if HTML escaping/markup pushed a chunk past Telegram's 4096 cap."""
        if len(formatted) <= 4096:
            return [(formatted, raw_chunk)]
        from agy_bot.rendering.text import split_html_escaped
        escaped_parts = split_html_escaped(raw_chunk, max_len=3800)
        return [(p, html.unescape(p)) for p in escaped_parts]

    # Normal case.
    if len(chunks) == 1:
        formatted = response_html(
            response,
            model,
            duration,
        )

        raw_with_footer = response.strip()
        if model or duration:
            footer = f"\n\n— {model or 'default'}"
            if duration:
                footer += f" ({duration:.1f}s)"
            raw_with_footer += footer

        for fmt_part, raw_part in _ensure_html_chunks(raw_with_footer, formatted):
            await _safe_send(fmt_part, raw_part)
        if images:
            await send_images(app, chat_id, images)
        return

    # Long response.
    for index, chunk in enumerate(chunks):
        formatted = markdown_to_html(chunk)
        raw_chunk = chunk

        if index == len(chunks) - 1:
            formatted += (
                "\n\n"
                + format_footer(model, duration)
            )
            if model or duration:
                raw_chunk += f"\n\n— {model or 'default'}"
                if duration:
                    raw_chunk += f" ({duration:.1f}s)"

        for fmt_part, raw_part in _ensure_html_chunks(raw_chunk, formatted):
            await _safe_send(fmt_part, raw_part)

    if images:
        await send_images(app, chat_id, images)

