"""
agy_bot/webapp/server.py — In-process aiohttp dashboard server for Telegram Mini App.

Security invariants:
  - Never imports or handles the raw Telegram bot token; receives only the
    precomputed HMAC-SHA256 secret key.
  - Refuses to start with an empty allowlist (fail-closed) or wildcard bind host.
  - All /api/* endpoints require valid `Authorization: tma <initData>`, return
    `Cache-Control: no-store`, and enforce per-IP rate limits.
  - Non-GET requests with a mismatched Origin header are rejected (403).
  - Never serves arbitrary files; static assets are whitelisted.
  - Never logs Authorization headers, raw initData, or tokens.
"""

import asyncio
import ipaddress
import json
import os
from pathlib import Path
import time
from typing import Any, Dict, FrozenSet, List, Optional, Set, Tuple, Union

from aiohttp import web

from agy_bot.config import log, redact_secrets
from agy_bot.conversation.history import (
    MAX_HISTORY_ITEMS,
    load_conversations,
    save_conversations,
)
from agy_bot.handlers.conversations import (
    _run_agy_conversations,
    fetch_saved_conversations,
    load_merged_conversations,
    valid_conv_id_or_prefix,
    validate_conversation_for_switch,
)
from agy_bot.handlers.models import validate_model_name
from agy_bot.health.health import probe_system_health
from agy_bot.models.models import MODELS_CACHE, fetch_available_models
from agy_bot.session import (
    SESSIONS,
    ChatSession,
    get_chat_lock,
    save_sessions,
    teardown_session,
)
from agy_bot.usage.usage import fetch_usage_data
from agy_bot.webapp.auth import (
    DEFAULT_MAX_AUTH_AGE_SECONDS,
    DeleteNonceStore,
    extract_tma_header,
    validate_init_data,
)
from agy_bot.webapp.ratelimit import RateLimiter, resolve_client_ip
from agy_bot.workspace.history import get_recent_workspaces, remember_workspace
from agy_bot.workspace.resolver import get_default_workspace

MAX_BODY_BYTES = 16 * 1024
QUOTA_STALE_SECONDS = 60.0
QUOTA_REFRESH_TIMEOUT = 10.0

CSP_POLICY = (
    "default-src 'none'; "
    "script-src 'self' https://telegram.org; "
    "style-src 'self'; "
    "connect-src 'self'; "
    "img-src 'self' data:; "
    "frame-ancestors https://web.telegram.org https://webk.telegram.org https://webz.telegram.org"
)

STATIC_CONTENT_TYPES = {
    "index.html": "text/html; charset=utf-8",
    "app.js": "application/javascript; charset=utf-8",
    "app.css": "text/css; charset=utf-8",
}

DEFAULT_STATIC_DIR = Path(__file__).resolve().parents[2] / "webapp" / "static"

_USER_KEY = web.RequestKey("webapp_user", dict)
_CLIENT_IP_KEY = web.RequestKey("webapp_client_ip", str)


def validate_bind_host(host: str) -> str:
    """Validate webapp bind host. Rejects empty and wildcard addresses."""
    cleaned = (host or "").strip()
    if not cleaned:
        raise ValueError("WEBAPP_BIND_HOST must not be empty")
    if cleaned.lower() in ("*", "0.0.0.0", "::", "[::]"):
        raise ValueError(
            f"Refusing to bind Mini App server to wildcard address {cleaned!r}; "
            "bind only to the Tailscale IP."
        )
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError as exc:
        raise ValueError(f"WEBAPP_BIND_HOST must be an IP address: {cleaned!r}") from exc
    if addr.is_unspecified:
        raise ValueError(
            f"Refusing to bind Mini App server to unspecified address {cleaned!r}."
        )
    return cleaned


def _is_within_root(target: str, root: str) -> bool:
    """Return True iff realpath `target` is equal to or inside realpath `root`."""
    try:
        return os.path.commonpath([root, target]) == root
    except ValueError:
        return False


def _serialize_session(chat_id: int) -> dict:
    session = SESSIONS.get(chat_id)
    default_ws = get_default_workspace()
    if not session:
        return {
            "has_session": False,
            "workspace": default_ws,
            "default_workspace": default_ws,
            "model": None,
            "mode": "print",
            "conversation_id": None,
            "busy": False,
        }
    return {
        "has_session": True,
        "workspace": session.workspace,
        "default_workspace": default_ws,
        "model": session.model,
        "mode": session.mode,
        "conversation_id": session.conversation_id,
        "busy": bool(session.busy),
    }


class QuotaCache:
    """Single-flight non-blocking quota cache with timeout protection."""

    def __init__(self, timeout_seconds: float = QUOTA_REFRESH_TIMEOUT) -> None:
        self._timeout = timeout_seconds
        self.data: Optional[dict] = None
        self.fetched_at: Optional[float] = None
        self.last_error: Optional[str] = None
        self._task: Optional[asyncio.Task] = None

    def snapshot(self) -> dict:
        now = time.time()
        age = round(max(0.0, now - self.fetched_at), 1) if self.fetched_at is not None else None
        return {
            "data": self.data,
            "fetched_at": self.fetched_at,
            "age_seconds": age,
            "stale": self.fetched_at is None or (now - self.fetched_at) > QUOTA_STALE_SECONDS,
            "refreshing": bool(self._task and not self._task.done()),
            "last_error": self.last_error,
        }

    async def _run_refresh(self, workspace: str) -> dict:
        try:
            data = await fetch_usage_data(workspace, timeout=self._timeout)
            self.data = data
            self.fetched_at = time.time()
            self.last_error = None
            return self.snapshot()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.last_error = redact_secrets(str(exc))[:300] or "usage_refresh_failed"
            raise

    def ensure_background_refresh(self, workspace: str) -> None:
        """Kick off a background refresh if stale and not already running."""
        now = time.time()
        if self._task and not self._task.done():
            return
        if self.fetched_at is not None and (now - self.fetched_at) <= QUOTA_STALE_SECONDS:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self._safe_bg_refresh(workspace))
        self._task = task

    async def _safe_bg_refresh(self, workspace: str) -> None:
        try:
            await self._run_refresh(workspace)
        except Exception as exc:
            log.warning("Background quota refresh failed: %s", redact_secrets(str(exc)))

    async def refresh_now(self, workspace: str) -> dict:
        """Single-flight explicit refresh: await existing task or start one."""
        if self._task and not self._task.done():
            await asyncio.shield(self._task)
            if self.last_error:
                raise RuntimeError(self.last_error)
            return self.snapshot()
        task = asyncio.create_task(self._run_refresh(workspace))
        self._task = task
        return await task

    async def cancel(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass


class DashboardServer:
    """Encapsulates routes, middleware, caches, and lifecycle for the Mini App."""

    def __init__(
        self,
        *,
        secret_key: bytes,
        allowed_chat_ids: Union[Set[int], FrozenSet[int]],
        allowed_origin: str = "",
        trusted_proxy: str = "",
        auth_max_age: int = DEFAULT_MAX_AUTH_AGE_SECONDS,
        browse_root: Optional[str] = None,
        static_dir: Optional[Path] = None,
        rate_limiter: Optional[RateLimiter] = None,
        nonce_store: Optional[DeleteNonceStore] = None,
        quota_cache: Optional[QuotaCache] = None,
    ) -> None:
        if not allowed_chat_ids:
            raise ValueError(
                "Refusing to initialize Mini App server with an empty allowlist."
            )
        if not secret_key:
            raise ValueError(
                "Refusing to initialize Mini App server without a precomputed secret key."
            )

        self._secret_key = bytes(secret_key)
        self.allowed_chat_ids: FrozenSet[int] = frozenset(allowed_chat_ids)
        self.allowed_origin = (allowed_origin or "").strip().rstrip("/")
        self.trusted_proxy = (trusted_proxy or "").strip()
        self.auth_max_age = int(auth_max_age)
        self.browse_root = os.path.realpath(
            os.path.expanduser(browse_root if browse_root else "~")
        )
        self.static_dir = Path(static_dir) if static_dir else DEFAULT_STATIC_DIR
        self.rate_limiter = rate_limiter or RateLimiter()
        self.nonce_store = nonce_store or DeleteNonceStore()
        self.quota_cache = quota_cache or QuotaCache()
        self.runner: Optional[web.AppRunner] = None
        self.site: Optional[web.TCPSite] = None
        self.app = self._build_app()

    def _build_app(self) -> web.Application:
        app = web.Application(
            client_max_size=MAX_BODY_BYTES,
            middlewares=[
                self._security_headers_middleware,
                self._api_guard_middleware,
            ],
        )
        app.router.add_get("/", self.handle_index)
        app.router.add_get("/app.js", self.handle_static_named)
        app.router.add_get("/app.css", self.handle_static_named)
        app.router.add_get("/static/{name}", self.handle_static_param)
        app.router.add_get("/favicon.ico", self.handle_favicon)

        app.router.add_get("/api/state", self.handle_state)
        app.router.add_post("/api/quota/refresh", self.handle_quota_refresh)
        app.router.add_get("/api/models", self.handle_models_get)
        app.router.add_post("/api/model", self.handle_model_set)
        app.router.add_get("/api/conversations", self.handle_conversations_get)
        app.router.add_post("/api/conversations/select", self.handle_conversation_select)
        app.router.add_post("/api/conversations/{id}/delete-intent", self.handle_delete_intent)
        app.router.add_delete("/api/conversations/{id}", self.handle_conversation_delete)
        app.router.add_get("/api/workspaces", self.handle_workspaces_get)
        app.router.add_post("/api/workspace", self.handle_workspace_set)
        return app

    @staticmethod
    def _json_response(data: Any, status: int = 200, headers: Optional[dict] = None) -> web.Response:
        resp_headers = {"Cache-Control": "no-store"}
        if headers:
            resp_headers.update(headers)
        return web.json_response(data, status=status, headers=resp_headers)

    @classmethod
    def _json_error(cls, error: str, status: int, detail: Optional[str] = None, headers: Optional[dict] = None) -> web.Response:
        payload: Dict[str, Any] = {"error": error}
        if detail:
            payload["detail"] = detail
        return cls._json_response(payload, status=status, headers=headers)

    def _expected_origin(self, request: web.Request) -> str:
        if self.allowed_origin:
            return self.allowed_origin
        scheme = request.scheme
        if self.trusted_proxy and request.remote == self.trusted_proxy:
            fwd_proto = request.headers.get("X-Forwarded-Proto", "").split(",", 1)[0].strip()
            if fwd_proto in ("http", "https"):
                scheme = fwd_proto
        return f"{scheme}://{request.host}"

    def _client_ip(self, request: web.Request) -> str:
        return resolve_client_ip(
            peer_ip=request.remote,
            x_forwarded_for=request.headers.get("X-Forwarded-For"),
            trusted_proxy=self.trusted_proxy,
        )

    @web.middleware
    async def _security_headers_middleware(self, request: web.Request, handler):
        is_api = request.path.startswith("/api/")
        try:
            resp = await handler(request)
        except web.HTTPRequestEntityTooLarge:
            resp = self._json_error("payload_too_large", status=413)
        except web.HTTPException as exc:
            if is_api:
                resp = self._json_error(
                    exc.reason.lower().replace(" ", "_") if exc.reason else "http_error",
                    status=exc.status,
                )
            else:
                raise
        except Exception as exc:
            log.error(
                "WebApp unhandled error on %s %s: %s",
                request.method,
                request.path,
                redact_secrets(str(exc)),
            )
            resp = self._json_error("internal_error", status=500)

        resp.headers["Content-Security-Policy"] = CSP_POLICY
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        # Explicitly do NOT set X-Frame-Options (frame-ancestors governs Telegram Web framing).
        if "X-Frame-Options" in resp.headers:
            del resp.headers["X-Frame-Options"]
        if is_api:
            resp.headers["Cache-Control"] = "no-store"
        return resp

    @web.middleware
    async def _api_guard_middleware(self, request: web.Request, handler):
        if not request.path.startswith("/api/"):
            return await handler(request)

        client_ip = self._client_ip(request)
        request[_CLIENT_IP_KEY] = client_ip

        # Origin check on non-GET requests (CSRF defense in depth).
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("Origin")
            if origin is not None:
                expected = self._expected_origin(request)
                if origin.rstrip("/") != expected.rstrip("/"):
                    log.warning("WebApp rejected mismatched Origin from %s", client_ip)
                    return self._json_error("origin_mismatch", status=403)

        # Fail fast if IP is already locked out due to failed auth attempts.
        if self.rate_limiter.is_limited("auth_fail", client_ip):
            return self._json_error(
                "rate_limited",
                status=429,
                headers={"Retry-After": "60"},
            )

        raw_init_data = extract_tma_header(request.headers.get("Authorization"))
        auth = validate_init_data(
            raw_init_data,
            secret_key=self._secret_key,
            allowed_chat_ids=self.allowed_chat_ids,
            max_age=self.auth_max_age,
        )
        if not auth.ok:
            still_ok = self.rate_limiter.record("auth_fail", client_ip)
            log.warning(
                "WebApp auth rejected (%s) ip=%s path=%s",
                auth.error,
                client_ip,
                request.path,
            )
            if not still_ok:
                return self._json_error(
                    "rate_limited",
                    status=429,
                    headers={"Retry-After": "60"},
                )
            return self._json_error(auth.error or "unauthorized", status=401)

        bucket = "read" if request.method in ("GET", "HEAD") else "mutation"
        if not self.rate_limiter.check(bucket, client_ip):
            return self._json_error(
                "rate_limited",
                status=429,
                headers={"Retry-After": "60"},
            )

        request[_USER_KEY] = {
            "id": auth.user_id,
            "username": auth.username,
            "first_name": auth.first_name,
            "auth_date": auth.auth_date,
        }
        return await handler(request)

    async def _read_json_body(self, request: web.Request) -> Tuple[Optional[dict], Optional[web.Response]]:
        raw = await request.read()
        if len(raw) > MAX_BODY_BYTES:
            return None, self._json_error("payload_too_large", status=413)
        if not raw:
            return {}, None
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None, self._json_error("invalid_json", status=400)
        if not isinstance(data, dict):
            return None, self._json_error("invalid_json", status=400)
        return data, None

    def _serve_static(self, filename: str) -> web.Response:
        content_type = STATIC_CONTENT_TYPES.get(filename)
        if not content_type:
            return web.Response(status=404, text="Not found")
        target = (self.static_dir / filename).resolve()
        if not _is_within_root(str(target), str(self.static_dir.resolve())):
            return web.Response(status=404, text="Not found")
        if not target.is_file():
            return web.Response(status=404, text="Not found")
        data = target.read_bytes()
        return web.Response(
            body=data,
            headers={
                "Content-Type": content_type,
                "Cache-Control": "no-cache",
            },
        )

    async def handle_index(self, request: web.Request) -> web.Response:
        return self._serve_static("index.html")

    async def handle_static_named(self, request: web.Request) -> web.Response:
        name = request.path.lstrip("/")
        return self._serve_static(name)

    async def handle_static_param(self, request: web.Request) -> web.Response:
        name = request.match_info.get("name", "")
        return self._serve_static(name)

    async def handle_favicon(self, request: web.Request) -> web.Response:
        return web.Response(status=204)

    def _build_health_payload(self) -> dict:
        sys_health = probe_system_health()
        degraded_reasons: List[str] = []
        if not sys_health.get("agy_available"):
            degraded_reasons.append("agy missing")
        if not self.allowed_chat_ids:
            degraded_reasons.append("allowlist empty")
        if sys_health["total_gb"] > 0 and (
            sys_health["free_gb"] < 2.0 or sys_health["used_pct"] >= 90.0
        ):
            degraded_reasons.append("low disk")
        if sys_health["load1"] > max(2.0, sys_health["cpu_count"] * 2.0):
            degraded_reasons.append("high load")
        return {
            **sys_health,
            "status": "degraded" if degraded_reasons else "healthy",
            "degraded_reasons": degraded_reasons,
            "active_sessions": len(SESSIONS),
        }

    def _active_workspace(self, user_id: int) -> str:
        session = SESSIONS.get(user_id)
        if session and session.workspace and os.path.isdir(session.workspace):
            return session.workspace
        return get_default_workspace()

    async def handle_state(self, request: web.Request) -> web.Response:
        user = request[_USER_KEY]
        user_id = user["id"]
        ws = self._active_workspace(user_id)
        # Never blocks on quota refresh; kicks off background refresh if >60s old.
        self.quota_cache.ensure_background_refresh(ws)
        return self._json_response(
            {
                "user": {
                    "id": user_id,
                    "username": user.get("username"),
                    "first_name": user.get("first_name"),
                },
                "session": _serialize_session(user_id),
                "quota": self.quota_cache.snapshot(),
                "health": self._build_health_payload(),
                "server_time": time.time(),
            }
        )

    async def handle_quota_refresh(self, request: web.Request) -> web.Response:
        user_id = request[_USER_KEY]["id"]
        ws = self._active_workspace(user_id)
        try:
            snap = await self.quota_cache.refresh_now(ws)
        except Exception as exc:
            err = redact_secrets(str(exc))[:300] or "usage_refresh_failed"
            status = 504 if "timed out" in err.lower() else 502
            return self._json_response(
                {
                    "error": "quota_refresh_failed",
                    "detail": err,
                    "quota": self.quota_cache.snapshot(),
                },
                status=status,
            )
        return self._json_response({"quota": snap})

    async def handle_models_get(self, request: web.Request) -> web.Response:
        user_id = request[_USER_KEY]["id"]
        force = request.query.get("refresh", "") in ("1", "true", "yes")
        groups, order = await fetch_available_models(force=force)
        ordered_groups = [groups[slug] for slug in order if slug in groups]
        session = SESSIONS.get(user_id)
        return self._json_response(
            {
                "current_model": session.model if session else None,
                "groups": ordered_groups,
                "fetched_at": MODELS_CACHE.get("timestamp") or None,
            }
        )

    async def handle_model_set(self, request: web.Request) -> web.Response:
        user_id = request[_USER_KEY]["id"]
        body, err_resp = await self._read_json_body(request)
        if err_resp is not None:
            return err_resp
        assert body is not None

        if "model" not in body:
            return self._json_error("missing_model", status=400)
        raw_model = body["model"]
        if raw_model is not None and not isinstance(raw_model, str):
            return self._json_error("invalid_model", status=400)

        target_model: Optional[str]
        if raw_model is None or raw_model.strip().lower() in (
            "",
            "reset",
            "default",
            "none",
            "unset",
            "off",
        ):
            target_model = None
        else:
            canonical, err = await validate_model_name(raw_model.strip())
            if err:
                return self._json_error("invalid_model", status=400, detail=err)
            target_model = canonical

        lock = get_chat_lock(user_id)
        if lock.locked():
            return self._json_error("busy", status=409)

        async with lock:
            session = SESSIONS.get(user_id)
            if session and session.busy:
                return self._json_error("busy", status=409)
            exited_interactive = False
            if not session:
                session = ChatSession(
                    chat_id=user_id,
                    workspace=get_default_workspace(),
                    model=target_model,
                )
                SESSIONS[user_id] = session
            else:
                if target_model is None and (session.interactive or session.mode == "interactive"):
                    # Mirror Telegram /model reset: a live interactive child keeps the old model.
                    teardown_session(session)
                    session.interactive = None
                    session.mode = "print"
                    exited_interactive = True
                session.model = target_model
            save_sessions()
            if session.mode == "interactive" and session.interactive and target_model:
                try:
                    session.interactive.child.send(f"/model {target_model}\r")
                except Exception:
                    pass

        return self._json_response(
            {
                "session": _serialize_session(user_id),
                "exited_interactive": exited_interactive,
            }
        )

    async def _list_merged_conversations(self, user_id: int) -> Tuple[List[dict], int, Optional[str]]:
        session = SESSIONS.get(user_id)
        active_id = session.conversation_id if session else None
        workspace = self._active_workspace(user_id)
        return await load_merged_conversations(
            workspace,
            chat_id=user_id,
            active_conv_id=active_id,
            limit=MAX_HISTORY_ITEMS,
            fetch_fn=fetch_saved_conversations,
        )

    async def handle_conversations_get(self, request: web.Request) -> web.Response:
        user_id = request[_USER_KEY]["id"]
        convos, total, warning = await self._list_merged_conversations(user_id)
        session = SESSIONS.get(user_id)
        payload: Dict[str, Any] = {
            "active_conversation_id": session.conversation_id if session else None,
            "conversations": convos,
            "total": total,
        }
        if warning:
            payload["warning"] = warning
        return self._json_response(payload)

    async def handle_conversation_select(self, request: web.Request) -> web.Response:
        user_id = request[_USER_KEY]["id"]
        body, err_resp = await self._read_json_body(request)
        if err_resp is not None:
            return err_resp
        assert body is not None

        if "conversation_id" not in body:
            return self._json_error("missing_conversation_id", status=400)
        conv_id = body["conversation_id"]
        if conv_id is not None and not isinstance(conv_id, str):
            return self._json_error("invalid_conversation_id", status=400)
        if isinstance(conv_id, str):
            conv_id = conv_id.strip()
            if not conv_id:
                conv_id = None
            elif not valid_conv_id_or_prefix(conv_id):
                return self._json_error("invalid_conversation_id", status=400)

        existing = SESSIONS.get(user_id)
        if conv_id is not None and existing and existing.conversation_id == conv_id:
            return self._json_response(
                {
                    "session": _serialize_session(user_id),
                    "exited_interactive": False,
                    "already_active": True,
                }
            )

        matched_meta = None
        if conv_id is not None:
            exists, matched_meta, _ = await validate_conversation_for_switch(
                conv_id,
                self._active_workspace(user_id),
                chat_id=user_id,
                fetch_fn=fetch_saved_conversations,
            )
            if not exists:
                return self._json_error("conversation_not_found", status=404)

        lock = get_chat_lock(user_id)
        if lock.locked():
            return self._json_error("busy", status=409)

        async with lock:
            session = SESSIONS.get(user_id)
            if session and session.busy:
                return self._json_error("busy", status=409)
            if not session:
                session = ChatSession(
                    chat_id=user_id,
                    workspace=get_default_workspace(),
                )
                SESSIONS[user_id] = session

            if conv_id is not None and session.conversation_id == conv_id:
                return self._json_response(
                    {
                        "session": _serialize_session(user_id),
                        "exited_interactive": False,
                        "already_active": True,
                    }
                )

            exited_interactive = False
            if session.interactive or session.mode == "interactive":
                teardown_session(session)
                session.interactive = None
                session.mode = "print"
                exited_interactive = True

            session.conversation_id = conv_id
            if matched_meta and matched_meta.get("workspace"):
                ws_real = os.path.realpath(matched_meta["workspace"])
                if os.path.isdir(ws_real) and _is_within_root(ws_real, self.browse_root):
                    session.workspace = ws_real
            save_sessions()

        return self._json_response(
            {
                "session": _serialize_session(user_id),
                "exited_interactive": exited_interactive,
            }
        )

    async def handle_delete_intent(self, request: web.Request) -> web.Response:
        user_id = request[_USER_KEY]["id"]
        conv_id = request.match_info.get("id", "").strip()
        if not valid_conv_id_or_prefix(conv_id):
            return self._json_error("invalid_conversation_id", status=400)

        session = SESSIONS.get(user_id)
        if session and session.busy:
            return self._json_error("busy", status=409)

        ws = self._active_workspace(user_id)
        try:
            saved = await fetch_saved_conversations(ws)
        except Exception as exc:
            return self._json_error(
                "list_failed",
                status=502,
                detail=redact_secrets(str(exc))[:300],
            )

        matched = next((c for c in saved if c["id"] == conv_id), None)
        if matched is None:
            return self._json_error("conversation_not_found", status=404)

        nonce, ttl = self.nonce_store.issue(user_id=user_id, conv_id=conv_id)
        return self._json_response(
            {
                "nonce": nonce,
                "conversation_id": conv_id,
                "title": matched.get("title") or conv_id[:8],
                "modified": matched.get("modified"),
                "size": matched.get("size"),
                "expires_in": ttl,
                "is_active": bool(session and session.conversation_id == conv_id),
            }
        )

    async def handle_conversation_delete(self, request: web.Request) -> web.Response:
        user_id = request[_USER_KEY]["id"]
        conv_id = request.match_info.get("id", "").strip()
        if not valid_conv_id_or_prefix(conv_id):
            return self._json_error("invalid_conversation_id", status=400)

        body, err_resp = await self._read_json_body(request)
        if err_resp is not None:
            return err_resp
        assert body is not None

        nonce = body.get("nonce")
        if not isinstance(nonce, str) or not nonce.strip():
            return self._json_error("invalid_nonce", status=403)
        nonce = nonce.strip()

        lock = get_chat_lock(user_id)
        if lock.locked():
            return self._json_error("busy", status=409)

        async with lock:
            session = SESSIONS.get(user_id)
            if session and session.busy:
                return self._json_error("busy", status=409)

            # Consume nonce only after passing busy check so busy does not burn it.
            if not self.nonce_store.consume(nonce, user_id=user_id, conv_id=conv_id):
                return self._json_error("invalid_nonce", status=403)

            ws = self._active_workspace(user_id)
            try:
                rc, output = await _run_agy_conversations(
                    ["clean", "--yes", conv_id],
                    ws,
                    timeout=60.0,
                )
            except Exception as exc:
                rc, output = 1, redact_secrets(str(exc))

            if rc != 0:
                log.warning(
                    "WebApp delete failed for %s rc=%s: %s",
                    conv_id[:12],
                    rc,
                    redact_secrets(output)[:400],
                )
                return self._json_error(
                    "delete_failed",
                    status=502,
                    detail=redact_secrets(output)[-400:] or "unknown error",
                )

            save_conversations(
                [c for c in load_conversations() if c.get("id") != conv_id]
            )
            cleared_active = False
            exited_interactive = False
            if session and session.conversation_id == conv_id:
                # Mirror Telegram /delete: close a live interactive PTY running the deleted conversation.
                if session.interactive or session.mode == "interactive":
                    teardown_session(session)
                    session.interactive = None
                    session.mode = "print"
                    exited_interactive = True
                session.conversation_id = None
                save_sessions()
                cleared_active = True

        return self._json_response(
            {
                "deleted": conv_id,
                "cleared_active": cleared_active,
                "exited_interactive": exited_interactive,
                "session": _serialize_session(user_id),
            }
        )

    def _resolve_sandboxed_dir(self, raw_path: Optional[str]) -> Tuple[Optional[str], Optional[web.Response]]:
        if not raw_path or not isinstance(raw_path, str):
            return None, self._json_error("invalid_path", status=400)
        expanded = os.path.expanduser(raw_path.strip())
        if not expanded:
            return None, self._json_error("invalid_path", status=400)
        if not os.path.isabs(expanded):
            return None, self._json_error("path_outside_root", status=403)
        resolved = os.path.realpath(expanded)
        if not _is_within_root(resolved, self.browse_root):
            return None, self._json_error("path_outside_root", status=403)
        if not os.path.exists(resolved):
            return None, self._json_error("not_found", status=404)
        if not os.path.isdir(resolved):
            return None, self._json_error("not_a_directory", status=400)
        return resolved, None

    async def handle_workspaces_get(self, request: web.Request) -> web.Response:
        user_id = request[_USER_KEY]["id"]
        raw_path = request.query.get("path", "").strip()
        show_hidden = request.query.get("hidden", "") in ("1", "true", "yes")

        if raw_path:
            current_dir, err_resp = self._resolve_sandboxed_dir(raw_path)
            if err_resp is not None:
                return err_resp
            assert current_dir is not None
        else:
            candidate = os.path.realpath(self._active_workspace(user_id))
            if os.path.isdir(candidate) and _is_within_root(candidate, self.browse_root):
                current_dir = candidate
            else:
                current_dir = self.browse_root

        subdirs: List[dict] = []
        try:
            entries = sorted(os.scandir(current_dir), key=lambda e: e.name.lower())
            for entry in entries:
                if not show_hidden and entry.name.startswith(".") and entry.name not in (".config", ".gemini"):
                    continue
                try:
                    is_sym = entry.is_symlink()
                    if not entry.is_dir(follow_symlinks=True):
                        continue
                    real_entry = os.path.realpath(entry.path)
                    if not _is_within_root(real_entry, self.browse_root):
                        continue
                    subdirs.append(
                        {
                            "name": entry.name,
                            "path": real_entry,
                            "is_symlink": is_sym,
                        }
                    )
                except (PermissionError, OSError):
                    continue
        except (PermissionError, OSError) as exc:
            return self._json_error(
                "cannot_read_directory",
                status=403,
                detail=redact_secrets(str(exc)),
            )

        parent_candidate = os.path.dirname(current_dir)
        parent = (
            parent_candidate
            if parent_candidate != current_dir and _is_within_root(parent_candidate, self.browse_root)
            else None
        )

        recent = []
        for item in get_recent_workspaces():
            p = item.get("path", "")
            if not p:
                continue
            rp = os.path.realpath(p)
            if os.path.isdir(rp) and _is_within_root(rp, self.browse_root):
                recent.append(
                    {
                        "name": item.get("name") or os.path.basename(rp.rstrip("/")) or rp,
                        "path": rp,
                        "last_used": item.get("last_used"),
                    }
                )

        default_ws_real = os.path.realpath(get_default_workspace())
        default_ws_out = default_ws_real if _is_within_root(default_ws_real, self.browse_root) else None
        session = SESSIONS.get(user_id)

        return self._json_response(
            {
                "root": self.browse_root,
                "current": current_dir,
                "parent": parent,
                "active_workspace": session.workspace if session else None,
                "default_workspace": default_ws_out,
                "show_hidden": show_hidden,
                "directories": subdirs,
                "recent": recent,
            }
        )

    async def handle_workspace_set(self, request: web.Request) -> web.Response:
        user_id = request[_USER_KEY]["id"]
        body, err_resp = await self._read_json_body(request)
        if err_resp is not None:
            return err_resp
        assert body is not None

        resolved, path_err = self._resolve_sandboxed_dir(body.get("path"))
        if path_err is not None:
            return path_err
        assert resolved is not None

        lock = get_chat_lock(user_id)
        if lock.locked():
            return self._json_error("busy", status=409)

        detached_conversation = None
        exited_interactive = False
        async with lock:
            old = SESSIONS.get(user_id)
            if old and old.busy:
                return self._json_error("busy", status=409)
            if old:
                detached_conversation = old.conversation_id
                exited_interactive = bool(old.mode == "interactive" or old.interactive)
            model = old.model if old else None
            teardown_session(old)
            SESSIONS[user_id] = ChatSession(
                chat_id=user_id,
                workspace=resolved,
                model=model,
            )
            save_sessions()
            remember_workspace(resolved)

        return self._json_response(
            {
                "session": _serialize_session(user_id),
                "detached_conversation": detached_conversation,
                "exited_interactive": exited_interactive,
            }
        )

    async def start(self, host: str, port: int) -> None:
        safe_host = validate_bind_host(host)
        self.runner = web.AppRunner(self.app, access_log=None)
        await self.runner.setup()
        self.site = web.TCPSite(self.runner, host=safe_host, port=int(port))
        await self.site.start()
        log.info(
            "Mini App dashboard server listening on http://%s:%s (browse_root=%s)",
            safe_host,
            port,
            self.browse_root,
        )

    async def stop(self) -> None:
        await self.quota_cache.cancel()
        if self.runner is not None:
            await self.runner.cleanup()
            self.runner = None
            self.site = None
            log.info("Mini App dashboard server stopped.")
