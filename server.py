"""
Self-contained, multi-threaded HTTP server for the Sandbox Visualization and Evaluation Suite.
Built on Python standard library http.server + socketserver with zero external web framework dependencies.
"""

from concurrent.futures import ThreadPoolExecutor
import datetime
import errno
import gzip
import hashlib
import http.server
import json
import logging
import mimetypes
import os
import re
from pathlib import Path
import shutil
import signal
import socket
import socketserver
import sys
import tempfile
import threading
import time
import urllib.parse
from typing import Any, Callable, Dict, List, Optional

from core._bootstrap import ensure_viz_package

APP_DIR = ensure_viz_package()

from viz.core.config import VizConfig
from viz.core.overlay import RequestOverlay, current_overlay, request_overlay_scope, reset_overlay, set_overlay
from viz.core.paths import is_hub_dir
from viz.core.synthetic_ensemble import SyntheticEnsembleConfig
from viz.core.workspace import HubContext, HubManager
from viz.remote.s3 import S3Error
from viz.remote.sync import current_season
from viz.remote.transports import TransportError
from viz.web.auth import (
    RequestIdentity,
    auth_public_info,
    generate_session_id,
    hash_identity,
    is_https_request,
    make_session_cookie_header,
    make_user_cookie_header,
    make_user_cookie_value,
    resolve_proxy_header_user,
    safe_local_redirect,
    resolve_request_identity,
)
from viz.web.bundle import (
    BundleStats,
    RateLimitExceededError,
    SlidingWindowLimiter,
    StorageBudgetExceededError,
    UploadConflictError,
    UploadIncompatibleError,
    UploadTimeoutError,
    UploadTooLargeError,
    UploadValidationError,
    compact_uploaded_csvs,
    extract_model_vzb1_stream,
    extract_vzb1_stream,
    validate_extracted_hub,
)
from viz.web.sessions import is_private_hub_id
from viz.web.user_models import (
    ingest_uploaded_model,
    validate_metadata_yaml_text,
    validate_model_id,
)

WEB_CSP_POLICY = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; "
    "font-src 'self'; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "frame-ancestors 'self'; "
    "base-uri 'self'; "
    "form-action 'self'"
)


def _env_truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


VERBOSE_LOGGING = _env_truthy("VIZ_VERBOSE")

logging.basicConfig(
    level=logging.INFO if VERBOSE_LOGGING else logging.ERROR,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("viz.server")

NEXT_DIR = APP_DIR / "next"  # sole frontend served at /next/ (/ redirects there)
_FALLBACK_SERVER_CFG = VizConfig(APP_DIR, app_dir=APP_DIR).get_server_config()
MAX_JSON_BODY_BYTES = 1 * 1024 * 1024  # 1 MB cap on POST JSON payloads
_MAX_ENSEMBLE_CREATE_PER_MIN = 20
_ENSEMBLE_LIMITER = SlidingWindowLimiter(_MAX_ENSEMBLE_CREATE_PER_MIN, window_seconds=60.0)


def _check_ensemble_create_rate(client_ip: str, *, now: Optional[float] = None) -> bool:
    """Sliding-window per-IP rate limit for web-mode synthetic ensemble creation."""
    return _ENSEMBLE_LIMITER.check_and_record(client_ip, now=now)

HUB_MANAGER: Optional[HubManager] = None


class _BodyTooLargeError(Exception):
    """Raised when an incoming HTTP body exceeds MAX_JSON_BODY_BYTES."""


def _build_default_hub_manager() -> HubManager:
    mode = os.environ.get("VIZ_MODE", "local").strip().lower() or "local"
    data_dir_env = os.environ.get("VIZ_DATA_DIR", "").strip()
    data_dir = Path(data_dir_env).expanduser().resolve() if data_dir_env else None
    env_hub = os.environ.get("VIZ_HUB_DIR", "").strip()
    if env_hub:
        hub_path = Path(env_hub).expanduser()
        if is_hub_dir(hub_path):
            return HubManager(data_dir=data_dir, mode=mode, cli_hubs=[hub_path], include_enclosing=False)
        logger.warning("VIZ_HUB_DIR='%s' is not a valid hub directory; starting without it.", env_hub)
        return HubManager(data_dir=data_dir, mode=mode, cli_hubs=None, include_enclosing=False)
    return HubManager(data_dir=data_dir, mode=mode, cli_hubs=None, include_enclosing=True)


def init_hub_manager(
    data_dir: Optional[Path] = None,
    mode: Optional[str] = None,
    cli_hubs: Optional[List[Path]] = None,
    include_enclosing: bool = True,
) -> HubManager:
    global HUB_MANAGER
    resolved_mode = (mode or os.environ.get("VIZ_MODE", "local")).strip().lower() or "local"
    if data_dir is None:
        env_data = os.environ.get("VIZ_DATA_DIR", "").strip()
        if env_data:
            data_dir = Path(env_data).expanduser().resolve()
    HUB_MANAGER = HubManager(
        data_dir=data_dir,
        mode=resolved_mode,
        cli_hubs=cli_hubs,
        include_enclosing=include_enclosing,
    )
    SandboxRequestHandler.hub_manager = HUB_MANAGER
    return HUB_MANAGER


# Built lazily (first request or `run_server`) rather than at import, so importing this module never
# touches the filesystem and a bad VIZ_* setting is reported by `run_server` as a clean error.
_HUB_MANAGER_INIT_LOCK = threading.Lock()


def _ensure_hub_manager() -> HubManager:
    global HUB_MANAGER
    if HUB_MANAGER is not None:
        return HUB_MANAGER
    with _HUB_MANAGER_INIT_LOCK:
        if HUB_MANAGER is None:
            HUB_MANAGER = _build_default_hub_manager()
            SandboxRequestHandler.hub_manager = HUB_MANAGER
    return HUB_MANAGER


class SandboxRequestHandler(http.server.SimpleHTTPRequestHandler):
    """Custom request handler with multi-hub REST API routing and static file delivery."""

    hub_manager: Optional[HubManager] = HUB_MANAGER
    log_requests: bool = VERBOSE_LOGGING

    def __init__(self, *args, **kwargs):
        self._cache_control_override: Optional[str] = None
        self._is_private_response: bool = False
        self._set_cookies: List[str] = []
        self._identity_cached: Optional[RequestIdentity] = None
        self._overlay_token: Any = None
        super().__init__(*args, directory=str(NEXT_DIR), **kwargs)

    def log_message(self, format: str, *args: Any) -> None:
        if self.log_requests:
            super().log_message(format, *args)

    def setup(self):
        try:
            self.request.settimeout(5.0)
        except Exception:
            pass
        super().setup()

    def _mgr(self) -> HubManager:
        mgr = self.hub_manager or HUB_MANAGER
        if mgr is None:
            mgr = _ensure_hub_manager()
        return mgr

    def _server_config(self) -> dict:
        try:
            cfg = self._mgr().get_server_config()
            if cfg is not None:
                return cfg
        except Exception:
            pass
        return _FALLBACK_SERVER_CFG

    def _client_ip(self) -> str:
        mgr = self._mgr()
        wcfg = getattr(mgr, "web_config", None)
        hops = wcfg.trusted_proxy_hops if (mgr.mode == "web" and wcfg is not None) else 0
        if hops > 0:
            if hasattr(self.headers, "get_all"):
                xff_vals = self.headers.get_all("X-Forwarded-For") or []
            else:
                raw_xff = self.headers.get("X-Forwarded-For")
                xff_vals = [raw_xff] if raw_xff else []
            joined = ",".join(v for v in xff_vals if v)
            if joined:
                parts = [p.strip() for p in joined.split(",") if p.strip()]
                if parts:
                    return parts[-hops] if len(parts) >= hops else parts[0]
        return self.client_address[0] if self.client_address else "unknown"

    def _request_identity(self) -> RequestIdentity:
        if self._identity_cached is None:
            mgr = self._mgr()
            if mgr.mode == "web" and getattr(mgr, "web_config", None) is not None:
                self._identity_cached = resolve_request_identity(self.headers, mgr.web_config)
            else:
                self._identity_cached = RequestIdentity(sid=None, sid_hash="", user=None)
        return self._identity_cached

    def _ensemble_owner_for_request(self, identity: Optional[RequestIdentity] = None) -> Optional[str]:
        mgr = self._mgr()
        if mgr.mode != "web":
            return None
        ident = identity if identity is not None else self._request_identity()
        if ident.user is not None:
            return f"user:{ident.user.user_hash}"
        if ident.sid_hash:
            return f"sid:{ident.sid_hash}"
        return ""

    def _add_set_cookie(self, value: str) -> None:
        self._set_cookies.append(value)

    def end_headers(self):
        mgr = self._mgr()
        origin = self.headers.get("Origin")
        cors_emitted = False
        if mgr.mode == "web":
            wcfg = getattr(mgr, "web_config", None)
            allowed = list(wcfg.allowed_origins) if wcfg else []
            if origin and origin.rstrip("/") in [a.rstrip("/") for a in allowed]:
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
                cors_emitted = True
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "SAMEORIGIN")
            self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
            self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
            self.send_header("Content-Security-Policy", WEB_CSP_POLICY)
            if wcfg is not None and is_https_request(self.headers, wcfg):
                self.send_header("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        else:
            server_cfg = self._server_config()
            allowed = server_cfg.get("allowed_origins", ["*"])
            if "*" in allowed:
                self.send_header("Access-Control-Allow-Origin", "*")
                cors_emitted = True
            elif origin:
                origin_clean = origin.rstrip("/")
                is_match = False
                for a in allowed:
                    a_clean = a.rstrip("/")
                    if origin_clean == a_clean or a_clean == "*":
                        is_match = True
                        break
                    if ("localhost" in a_clean or "127.0.0.1" in a_clean) and (
                        origin_clean.startswith("http://localhost:") or origin_clean.startswith("http://127.0.0.1:")
                    ):
                        is_match = True
                        break
                if is_match:
                    self.send_header("Access-Control-Allow-Origin", origin)
                    self.send_header("Vary", "Origin")
                    cors_emitted = True

        if cors_emitted or getattr(self, "command", "") == "OPTIONS":
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header(
                "Access-Control-Allow-Headers",
                "Content-Type, X-Viz-Hub, X-Viz-Upload, X-Viz-Hub-Name, X-Viz-Model-Name, X-Viz-Storage-Tier",
            )
        for cookie_hdr in self._set_cookies:
            self.send_header("Set-Cookie", cookie_hdr)
        self._set_cookies.clear()
        cc = "private, no-store" if self._is_private_response else (self._cache_control_override or "no-cache, no-store, must-revalidate")
        self._cache_control_override = None
        if self._is_private_response:
            self.send_header("Vary", "Cookie")
        self.send_header("Cache-Control", cc)
        super().end_headers()

    def do_OPTIONS(self):
        self.send_response(200)
        self.end_headers()

    def do_GET(self):
        req_path = urllib.parse.urlparse(self.path).path
        srv = getattr(self, "server", None)
        # Probes and static files (the app shell and its ES modules) are cheap and must keep working
        # under API load, so only /api/* requests go through admission control.
        is_light = req_path in ("/healthz", "/readyz") or not req_path.startswith("/api/")
        acquired = True
        client_key = None
        if not is_light and hasattr(srv, "acquire_api_slot"):
            client_key = self._admission_client_key()
            acquired = srv.acquire_api_slot(timeout=0.5, client_key=client_key)
            if not acquired:
                self._send_busy()
                return
        try:
            self._overlay_token = set_overlay(RequestOverlay(owner_key=self._ensemble_owner_for_request()))
            self._route_get()
        except (BrokenPipeError, ConnectionResetError):
            logger.debug("Client disconnected during GET %s", self.path)
        except Exception as exc:
            logger.exception("Internal error processing GET %s: %s", self.path, exc)
            self._send_json(
                {"error": "Internal server error", "detail": "An internal error occurred while processing the request."},
                status=500,
            )
        finally:
            if self._overlay_token is not None:
                reset_overlay(self._overlay_token)
                self._overlay_token = None
            if not is_light and acquired and hasattr(srv, "release_api_slot"):
                srv.release_api_slot(client_key=client_key)

    def do_POST(self):
        srv = getattr(self, "server", None)
        acquired = True
        client_key = None
        if hasattr(srv, "acquire_api_slot"):
            client_key = self._admission_client_key()
            acquired = srv.acquire_api_slot(timeout=0.5, client_key=client_key)
            if not acquired:
                self._send_busy()
                return
        try:
            self._overlay_token = set_overlay(RequestOverlay(owner_key=self._ensemble_owner_for_request()))
            self._route_post()
        except (BrokenPipeError, ConnectionResetError):
            logger.debug("Client disconnected during POST %s", self.path)
        except _BodyTooLargeError as exc:
            self._send_json({"error": str(exc)}, status=413)
        except Exception as exc:
            logger.exception("Internal error processing POST %s: %s", self.path, exc)
            self._send_json(
                {"error": "Internal server error", "detail": "An internal error occurred while processing the POST request."},
                status=500,
            )
        finally:
            if self._overlay_token is not None:
                reset_overlay(self._overlay_token)
                self._overlay_token = None
            if acquired and hasattr(srv, "release_api_slot"):
                srv.release_api_slot(client_key=client_key)

    def _admission_client_key(self) -> Optional[str]:
        """Per-client admission key (web mode only): the trusted client IP."""
        try:
            mgr = self._mgr()
            if mgr.mode != "web":
                return None
            return self._client_ip()
        except Exception:
            return None

    def _send_busy(self):
        body = json.dumps({"error": "Server busy; please retry shortly."}).encode("utf-8")
        self.send_response(503)
        self.send_header("Content-Type", "application/json")
        self.send_header("Retry-After", "1")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _refresh_ephem_cookie(self, identity: RequestIdentity, mgr: HubManager) -> None:
        if self._set_cookies or not identity.sid or mgr.web_config is None:
            return
        self._add_set_cookie(
            make_session_cookie_header(
                identity.sid,
                secure=is_https_request(self.headers, mgr.web_config),
                max_age=mgr.web_config.ephem_ttl_seconds,
            )
        )

    def _require_local_mutation(self, action: str) -> bool:
        """Gate persistent/server-mutating endpoints to local mode unless an authenticated session allows them."""
        if self._mgr().mode != "local":
            self._send_json({"error": f"{action} is disabled in web mode"}, status=403)
            return False
        return True

    def _requested_hub_id(self, query: dict, allow_hub_param: bool = True) -> Optional[str]:
        ws = query.get("workspace", [""])[0].strip()
        if ws:
            return ws
        hdr = (self.headers.get("X-Viz-Hub") or "").strip()
        if hdr:
            return hdr
        if allow_hub_param:
            h = query.get("hub", [""])[0].strip()
            if h:
                return h
        return None

    def _bind_request_overlay(self, ctx: Optional[HubContext], mgr: HubManager) -> None:
        if self._overlay_token is not None:
            reset_overlay(self._overlay_token)
            self._overlay_token = None
        if ctx is None or mgr.mode != "web":
            return
        owner_key = self._ensemble_owner_for_request()
        if mgr.user_models is None:
            self._overlay_token = set_overlay(RequestOverlay(owner_key=owner_key, hub_id=ctx.hub_id))
            return
        identity = self._request_identity()
        overlay = mgr.user_models.overlay_for(ctx.hub_id, identity)
        if overlay.owner_key != owner_key:
            overlay = overlay.with_owner(owner_key)
        self._overlay_token = set_overlay(overlay)
        if overlay.has_models:
            self._is_private_response = True
            if any(ent.tier == "ephem" for ent in overlay.models.values()):
                self._refresh_ephem_cookie(identity, mgr)

    def _resolve_ctx(self, query: dict, allow_hub_param: bool = True) -> Optional[HubContext]:
        mgr = self._mgr()
        req_id = self._requested_hub_id(query, allow_hub_param=allow_hub_param)
        if req_id and is_private_hub_id(req_id):
            if mgr.mode != "web" or mgr.web_store is None:
                return None
            identity = self._request_identity()
            res = mgr.web_store.authorize_and_resolve(req_id, identity)
            if res is None:
                return None
            rec, storage_root = res
            self._is_private_response = True
            if req_id.startswith("ephem_"):
                self._refresh_ephem_cookie(identity, mgr)
            ctx = mgr.get_private_context(rec, storage_root)
            self._bind_request_overlay(ctx, mgr)
            return ctx
        ctx = mgr.get_context(req_id)
        if ctx is not None and mgr.mode == "web":
            if ctx.loader.ensemble_mgr.has_scoped_ensembles():
                self._is_private_response = True
                self._refresh_ephem_cookie(self._request_identity(), mgr)
            self._bind_request_overlay(ctx, mgr)
        return ctx

    def _check_same_origin_post(self) -> bool:
        """Reject cross-origin POST requests in web mode via Sec-Fetch-Site and Origin checks."""
        mgr = self._mgr()
        if mgr.mode != "web":
            return True
        sfs = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sfs and sfs not in ("same-origin", "none"):
            self._send_json({"error": "Cross-origin POST rejected"}, status=403)
            return False
        origin = (self.headers.get("Origin") or "").strip()
        if origin:
            origin_clean = origin.rstrip("/")
            wcfg = getattr(mgr, "web_config", None)
            allowed = [a.rstrip("/") for a in (wcfg.allowed_origins if wcfg else ())]
            if origin_clean not in allowed:
                parsed = urllib.parse.urlsplit(origin_clean)
                host = (self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or "").strip()
                expected_scheme = "https" if (wcfg is not None and is_https_request(self.headers, wcfg)) else "http"
                same_host = bool(
                    host
                    and parsed.netloc.lower() == host.lower()
                    and parsed.scheme in ("http", "https")
                    and (parsed.scheme == expected_scheme or parsed.hostname in ("127.0.0.1", "localhost"))
                )
                if not same_host:
                    self._send_json({"error": "Cross-origin POST rejected"}, status=403)
                    return False
        return True

    def _require_json_post(self) -> Optional[dict]:
        if not self.headers.get("Content-Type", "").startswith("application/json"):
            self._send_json({"error": "This endpoint requires 'Content-Type: application/json'"}, status=415)
            return None
        return self._read_json_body()

    def _require_ctx(self, query: dict, allow_hub_param: bool = True) -> Optional[HubContext]:
        req_id = self._requested_hub_id(query, allow_hub_param=allow_hub_param)
        ctx = self._resolve_ctx(query, allow_hub_param=allow_hub_param)
        if ctx is None:
            self._send_hub_not_found(req_id)
            return None
        return ctx

    def _read_json_body(self) -> dict:
        """Safely parse JSON request body with strict byte-size cap."""
        raw_len = self.headers.get("Content-Length", "0")
        try:
            content_length = int(raw_len)
        except ValueError:
            return {}
        if content_length <= 0:
            return {}
        if content_length > MAX_JSON_BODY_BYTES:
            # Drain modest over-limit bodies in small chunks so HTTP clients receive the 413 cleanly
            # rather than hitting a TCP RST; drop huge bodies immediately with Connection: close.
            self.close_connection = True
            if content_length <= 4 * MAX_JSON_BODY_BYTES:
                remaining = content_length
                while remaining > 0:
                    chunk = self.rfile.read(min(remaining, 65536))
                    if not chunk:
                        break
                    remaining -= len(chunk)
            raise _BodyTooLargeError(
                f"Request body too large ({content_length} bytes; limit is {MAX_JSON_BODY_BYTES} bytes)"
            )
        try:
            body_bytes = self.rfile.read(content_length)
            return json.loads(body_bytes.decode("utf-8"))
        except Exception as exc:
            logger.warning("Failed to parse JSON body: %s", exc)
            return {}

    def _route_post(self):
        if not self._check_same_origin_post():
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        if path == "/auth/logout":
            self._handle_auth_logout(self._mgr())
            return
        if path.startswith("/api/web/"):
            self._route_web_post(path, query)
            return
        # Requiring a JSON content type forces a CORS preflight, so other sites open in the
        # browser cannot submit state-changing requests to this local server
        if path.startswith(("/api/ensemble/", "/api/remote/", "/api/workspace/", "/api/cache/", "/api/briefing/")) and not self.headers.get("Content-Type", "").startswith("application/json"):
            self._send_json({"error": "This endpoint requires 'Content-Type: application/json'"}, status=415)
            return
        if path.startswith("/api/workspace/"):
            self._route_workspace_post(path)
            return
        if path.startswith("/api/remote/"):
            if not self._require_local_mutation("Remote hub actions"):
                return
            mgr = self._mgr()
            req_id = self._requested_hub_id(query, allow_hub_param=False)
            ctx = mgr.get_context(req_id)
            if req_id and ctx is None:
                self._send_hub_not_found(req_id)
                return
            remote_mgr = ctx.remote_mgr if ctx is not None else mgr.shared_remote_mgr
            self._route_remote_post(remote_mgr, path)
            return
        if path == "/api/cache/refresh":
            if not self._require_local_mutation("Cache refresh"):
                return
            ctx = self._require_ctx(query)
            if ctx is not None:
                self._handle_cache_refresh(ctx)
        elif path == "/api/cache/clear":
            if not self._require_local_mutation("Cache clear"):
                return
            ctx = self._require_ctx(query)
            if ctx is not None:
                self._handle_cache_refresh(ctx, clear=True)
        elif path == "/api/briefing/refresh":
            if not self._require_local_mutation("Briefing feed refresh"):
                return
            self._handle_briefing_refresh()
        elif path == "/api/ensemble/preview":
            ctx = self._require_ctx(query)
            if ctx is not None:
                self._handle_ensemble_preview(ctx)
        elif path == "/api/ensemble/create":
            ctx = self._require_ctx(query)
            if ctx is not None:
                self._handle_ensemble_create(ctx)
        elif path == "/api/ensemble/save":
            if not self._require_local_mutation("Saving synthetic ensembles"):
                return
            ctx = self._require_ctx(query)
            if ctx is not None:
                self._handle_ensemble_save(ctx)
        elif path in ("/api/ensemble/delete", "/api/ensemble/remove"):
            ctx = self._require_ctx(query)
            if ctx is not None:
                self._handle_ensemble_delete(ctx)
        else:
            self._send_json({"error": f"POST endpoint '{path}' not found"}, status=404)

    def _route_get(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        mgr = self._mgr()

        # Health & readiness probes (fast, zero disk/hub load)
        if path == "/healthz":
            self._send_json({"ok": True, "mode": mgr.mode})
        elif path == "/readyz":
            self._handle_readyz(mgr)
        elif path == "/api/web/status":
            self._handle_web_status(mgr)
        elif path == "/auth/login":
            self._handle_auth_login(mgr, query)
        elif path == "/auth/logout":
            if mgr.mode == "web":
                self._send_json(
                    {"error": "Method Not Allowed", "detail": "Sign out must use HTTP POST."},
                    status=405,
                    extra_headers={"Allow": "POST"},
                )
            else:
                self._handle_auth_logout(mgr)
        # Static frontend
        elif path == "/favicon.ico":
            self._serve_file(NEXT_DIR / "favicon.ico", "image/x-icon")
        elif path == "/next" or path.startswith("/next/"):
            self._serve_dir(path, "/next", NEXT_DIR)
        # Workspace endpoints
        elif path == "/api/workspace":
            self._send_json(mgr.workspace_summary(requested_hub_id=self._requested_hub_id(query)))
        elif path == "/api/workspace/browse":
            if mgr.mode != "local":
                self._send_json({"error": "Local workspace browsing is disabled in web mode"}, status=403)
                return
            try:
                self._send_json(mgr.browse_directory(query.get("path", [""])[0]))
            except FileNotFoundError as exc:
                self._send_json({"error": str(exc)}, status=404)
            except PermissionError as exc:
                self._send_json({"error": str(exc)}, status=403)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=400)
        # Next & core API routes
        elif path.startswith("/api/next/"):
            self._handle_next_api(path, query)
        elif path == "/api/status":
            self._handle_status(query)
        elif path == "/api/metadata":
            ctx = self._require_ctx(query)
            if ctx is not None:
                self._handle_metadata(ctx)
        elif path in ("/api/ensemble/list", "/api/ensembles"):
            ctx = self._require_ctx(query)
            if ctx is not None:
                self._handle_ensemble_list(ctx)
        elif path == "/api/forecast":
            ctx = self._require_ctx(query)
            if ctx is not None:
                self._handle_forecast(ctx, query)
        elif path == "/api/metrics":
            ctx = self._require_ctx(query)
            if ctx is not None:
                self._handle_metrics(ctx, query)
        elif path == "/api/spatial":
            ctx = self._require_ctx(query)
            if ctx is not None:
                self._handle_spatial(ctx, query)
        elif path == "/api/heatmap":
            ctx = self._require_ctx(query)
            if ctx is not None:
                self._handle_heatmap(ctx, query)
        elif path in ("/api/model-details", "/api/model_details", "/api/model_detail"):
            ctx = self._require_ctx(query)
            if ctx is not None:
                self._handle_model_details(ctx, query)
        elif path == "/api/surveillance":
            ctx = self._require_ctx(query)
            if ctx is not None:
                self._handle_surveillance(ctx, query)
        elif path == "/api/season-curves":
            ctx = self._require_ctx(query)
            if ctx is not None:
                self._handle_season_curves(ctx, query)
        elif path == "/api/peaks":
            ctx = self._require_ctx(query)
            if ctx is not None:
                self._handle_peaks(ctx, query)
        elif path == "/api/peak-map":
            ctx = self._require_ctx(query)
            if ctx is not None:
                self._handle_peak_map(ctx, query)
        elif path == "/api/remote/hubs":
            mgr = self._mgr()
            req_id = self._requested_hub_id(query, allow_hub_param=False)
            ctx = mgr.get_context(req_id)
            if req_id and ctx is None:
                self._send_hub_not_found(req_id)
                return
            remote_mgr = ctx.remote_mgr if ctx is not None else mgr.shared_remote_mgr
            raw_hubs = remote_mgr.list_hubs()
            batch = remote_mgr.batch_status()
            if mgr.mode == "web":
                sanitized_hubs = []
                for h in raw_hubs:
                    item = {k: v for k, v in h.items() if k not in ("local_path", "cache_path", "warnings", "pending", "job")}
                    if isinstance(h.get("job"), dict):
                        j = {k: v for k, v in h["job"].items() if k not in ("error", "traceback")}
                        if h["job"].get("error"):
                            j["error"] = "Sync temporarily unavailable"
                        item["job"] = j
                    sanitized_hubs.append(item)
                raw_hubs = sanitized_hubs
                if isinstance(batch, dict):
                    batch = {k: v for k, v in batch.items() if k != "errors"}
            self._send_json({
                "hubs": raw_hubs,
                "busy": remote_mgr.is_busy(),
                "current_season": current_season(),
                "settings": {} if mgr.mode == "web" else remote_mgr.store.get_settings(),
                "auto_updating": False if mgr.mode == "web" else bool(getattr(mgr, "local_auto_updater", None) and mgr.local_auto_updater.is_running),
                "batch": batch,
            })
        elif path == "/api/remote/job":
            mgr = self._mgr()
            if mgr.mode == "web":
                self._send_json({"error": "Remote sync job details are disabled in web mode"}, status=403)
                return
            req_id = self._requested_hub_id(query, allow_hub_param=False)
            ctx = mgr.get_context(req_id)
            if req_id and ctx is None:
                self._send_hub_not_found(req_id)
                return
            remote_mgr = ctx.remote_mgr if ctx is not None else mgr.shared_remote_mgr
            hub_id = query.get("hub", [""])[0]
            self._send_json({
                "job": remote_mgr.get_job(hub_id),
                "hub": next((h for h in remote_mgr.list_hubs() if h["id"] == hub_id), None),
            })
        elif path == "/api/remote/warnings":
            mgr = self._mgr()
            if mgr.mode == "web":
                self._send_json({"error": "Remote sync warnings are disabled in web mode"}, status=403)
                return
            req_id = self._requested_hub_id(query, allow_hub_param=False)
            ctx = mgr.get_context(req_id)
            if req_id and ctx is None:
                self._send_hub_not_found(req_id)
                return
            remote_mgr = ctx.remote_mgr if ctx is not None else mgr.shared_remote_mgr
            hub_id = query.get("hub", [""])[0]
            if remote_mgr.store.get_spec(hub_id) is None:
                self._send_json({"error": f"Unknown hub '{hub_id}'"}, status=404)
            else:
                self._send_json({"hub": hub_id, "warnings": remote_mgr.warnings(hub_id)})
        elif path in ("/api/cache/refresh", "/api/cache/clear"):
            self._send_json(
                {"error": "Method Not Allowed", "detail": "Cache refresh and clear operations must use HTTP POST."},
                status=405,
            )
        elif path == "/" or not path or path == "/index.html":
            # viz next is the sole frontend; / redirects to /next/ preserving query parameters.
            self.send_response(302)
            self.send_header("Location", "/next/" + (f"?{parsed.query}" if parsed.query else ""))
            self.end_headers()
        else:
            self.send_error(404, "File not found")

    # ---- static serving helper for /next/ ----
    def _serve_dir(self, path: str, prefix: str, root: Path):
        qs = urllib.parse.urlparse(self.path).query
        q_suffix = f"?{qs}" if qs else ""
        if path == prefix:
            self.send_response(301)
            self.send_header("Location", prefix + "/" + q_suffix)
            self.end_headers()
            return
        rel = urllib.parse.unquote(path[len(prefix) + 1:])
        norm_rel = rel.lstrip("/")
        if self._mgr().mode == "web" and (
            norm_rel == "tests" or norm_rel.startswith("tests/")
            or norm_rel == "dev" or norm_rel.startswith("dev/")
        ):
            self.send_error(404, "File not found")
            return
        root_resolved = root.resolve()
        target = (root_resolved / rel).resolve() if rel else root_resolved
        if target != root_resolved and root_resolved not in target.parents:
            self.send_error(404, "File not found")
            return
        if target.is_dir():
            if not path.endswith("/"):
                self.send_response(301)
                self.send_header("Location", path + "/" + q_suffix)
                self.end_headers()
                return
            target = (target / "index.html").resolve()
        if root_resolved not in target.parents or not target.is_file():
            self.send_error(404, "File not found")
            return
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        suffix = target.suffix.lower()
        if suffix in (".js", ".mjs"):
            ctype = "text/javascript"
        elif suffix == ".svg":
            ctype = "image/svg+xml"
        elif suffix == ".ico":
            ctype = "image/x-icon"
        elif suffix == ".png":
            ctype = "image/png"
        if ctype.startswith("text/") or ctype in ("application/json", "image/svg+xml"):
            ctype += "; charset=utf-8"
        self._serve_file(target, ctype)

    def _route_workspace_post(self, path: str):
        mgr = self._mgr()
        if mgr.mode != "local":
            self._send_json({"error": "Local workspace actions are disabled in web mode"}, status=403)
            return
        body = self._read_json_body()
        try:
            if path == "/api/workspace/inspect":
                self._send_json(mgr.inspect_path(str(body.get("path", ""))))
            elif path == "/api/workspace/add":
                res = mgr.add_local_hub(
                    str(body.get("path", "")),
                    label=body.get("label"),
                    activate=bool(body.get("activate", True)),
                )
                self._send_json(res)
            elif path == "/api/workspace/activate":
                hub_id = str(body.get("id") or body.get("hub") or "").strip()
                self._send_json(mgr.activate_hub(hub_id))
            elif path == "/api/workspace/remove":
                hub_id = str(body.get("id") or body.get("hub") or "").strip()
                self._send_json(mgr.remove_local_hub(hub_id, clear_cache=bool(body.get("clear_cache", False))))
            elif path == "/api/workspace/pick-dir":
                self._send_json(mgr.pick_native_directory(initial_dir=body.get("initial_dir")))
            elif path == "/api/workspace/target-aliases":
                hub_id = str(body.get("hub_id") or body.get("hub") or body.get("id") or "").strip()
                target_id = str(body.get("target_id") or body.get("target") or "").strip()
                concept_id = body.get("concept_id") if "concept_id" in body else body.get("concept")
                self._send_json(mgr.set_target_alias(hub_id, target_id, concept_id))
            else:
                self._send_json({"error": f"POST endpoint '{path}' not found"}, status=404)
        except KeyError as exc:
            self._send_json({"error": str(exc).strip("'")}, status=404)
        except PermissionError as exc:
            self._send_json({"error": str(exc)}, status=403)
        except ValueError as exc:
            self._send_json({"error": str(exc)}, status=400)

    def _handle_next_api(self, path: str, query: dict):
        name = path[len("/api/next/"):]
        mgr = self._mgr()
        if name == "catalog":
            cat = mgr.catalog.build_catalog()
            self._send_json(cat, etag=self._weak_etag(f"cat|{cat.get('stamp')}|{mgr.mode}"))
            return
        if name == "globe":
            globe = mgr.catalog.build_globe()
            self._send_json(globe, etag=self._weak_etag(f"globe|{globe.get('stamp')}|{mgr.mode}"))
            return
        if name == "briefing":
            place = query.get("place", [""])[0].strip() or None
            payload = mgr.briefings.build_briefing(place)
            meta = payload.get("meta") or {}
            fs = payload.get("feed_status") or {}
            resolved_k = (payload.get("place") or {}).get("key") or place or ""
            etag = self._weak_etag(f"briefing|{resolved_k}|{meta.get('cache_stamp')}|{fs.get('refreshing')}|{mgr.mode}")
            self._send_json(payload, etag=etag)
            return
        if name == "briefing/status":
            self._send_json(mgr.briefing_feeds.get_status())
            return
        if name.startswith("indicators/"):
            from viz.core.indicators import api as indicators_api
            store = getattr(mgr, "indicators", None)
            payload, status = indicators_api.handle(store, name[len("indicators/"):], query)
            snap_v = payload.get("version") if isinstance(payload, dict) else None
            etag = None
            if status == 200 and snap_v is not None and name != "indicators/status":
                # series rows carry age_days, so their tag also turns over with the date
                day = datetime.date.today().isoformat() if name == "indicators/series" else ""
                etag = self._weak_etag(f"ind|{snap_v}|{day}|{name}|{urllib.parse.urlencode(sorted((k, v) for k, vs in query.items() for v in vs))}")
            self._send_json(payload, status=status, etag=etag)
            return
        if name == "manifest":
            req_id = self._requested_hub_id(query)
            identity = self._request_identity()
            private_ws = (
                mgr.web_store.list_for_identity(identity)
                if (mgr.mode == "web" and mgr.web_store is not None)
                else {"all": []}
            )
            if mgr.mode == "web" and (identity.sid_hash or identity.user or private_ws["all"]):
                self._is_private_response = True

            ctx = self._resolve_ctx(query)
            if not req_id and ctx is None and mgr.mode == "web" and private_ws["all"]:
                # If no public hubs are synced yet on web startup, open caller's most recent upload
                newest = private_ws["all"][-1]["id"]
                ctx = self._resolve_ctx({"workspace": [newest]})

            if req_id and ctx is None:
                self._send_hub_not_found(req_id)
                return

            ws_hubs = mgr.workspace_hubs_brief()
            if private_ws["all"]:
                active_hub_id = ctx.hub_id if ctx is not None else None
                for pw in private_ws["all"]:
                    ws_hubs.append({
                        "id": pw["id"],
                        "label": pw["label"],
                        "active": pw["id"] == active_hub_id,
                        "exists": True,
                        "kind": pw["kind"],
                        "tier": pw["tier"],
                        "state": pw["state"],
                        "ttl_seconds_remaining": pw["ttl_seconds_remaining"],
                    })

            if ctx is None:
                self._send_json({
                    "empty": True,
                    "mode": mgr.mode,
                    "hub": None,
                    "hub_id": None,
                    "workspace": mgr.workspace_summary(),
                    "workspace_hubs": ws_hubs,
                    "targets": [],
                    "default_target": None,
                    "baseline": None,
                    "recommended": [],
                    "locations": [],
                    "seasons": [],
                    "models": [],
                    "hubs": [],
                    "latest": {"date": None, "season": None},
                    "truth": {},
                })
                return
            man = ctx.next_data.manifest()
            man["empty"] = False
            man["mode"] = mgr.mode
            man["hub_id"] = ctx.hub_id
            man["hub"] = ctx.display_label
            if ctx.description:
                man["hub_description"] = ctx.description
            else:
                man.pop("hub_description", None)
            if mgr.mode == "local":
                man["hub_path"] = str(ctx.base_dir)
            else:
                man.pop("hub_path", None)
            man["workspace_hubs"] = ws_hubs
            priv_sig = ",".join(pw["id"] for pw in private_ws["all"])
            man_etag = self._weak_etag(
                f"man|{man.get('stamp')}|{mgr.mode}|{ctx.hub_id}|{len(ws_hubs)}|{priv_sig}"
            )
            self._send_json(man, etag=man_etag)
            return

        ctx = self._require_ctx(query)
        if ctx is None:
            return
        def_loc = self._default_location(ctx)
        if name == "fan":
            target = query.get("target", [ctx.config.get_default_target()])[0]
            season = query.get("season", [""])[0]
            location = query.get("location", [def_loc])[0] or def_loc
            dims = self._extract_dims(ctx, target, query)
            raw_ver = query.get("v", ["2"])[0].strip()
            try:
                ver = int(raw_ver)
            except ValueError:
                ver = 2
            if not season:
                self._send_json({"error": "Missing 'season' parameter"}, status=400)
                return
            payload = ctx.next_data.fan(target, season, location, dims=dims, version=ver)
            if payload is None:
                self._send_json({"error": f"No forecast rounds in season '{season}'"}, status=404)
                return
            stamp = ctx.next_data._stamp()
            fan_etag = self._weak_etag(f"fan|{ver}|{target}|{season}|{location}|{sorted((dims or {}).items())}|{stamp}")
            self._send_bytes(payload, "application/octet-stream", etag=fan_etag)
        elif name == "trajectories":
            target = query.get("target", [ctx.config.get_default_target()])[0]
            season = query.get("season", [""])[0].strip() or None
            location = query.get("location", [def_loc])[0] or def_loc
            ref_date = query.get("date", [""])[0].strip()
            if not ref_date:
                self._send_json({"error": "Missing 'date' parameter"}, status=400)
                return
            models_param = query.get("models", [""])[0]
            models = [m.strip() for m in models_param.split(",") if m.strip()] or None
            dims = self._extract_dims(ctx, target, query)
            payload = ctx.next_data.trajectories(target, season, location, ref_date, models=models, dims=dims)
            if payload is None:
                self._send_json({"error": "No trajectory samples found for the requested slice"}, status=404)
                return
            self._send_bytes(payload, "application/octet-stream")
        elif name == "pmf":
            target = query.get("target", [ctx.config.get_default_target()])[0]
            season = query.get("season", [ctx.loader.get_latest_season()])[0]
            location = query.get("location", [def_loc])[0] or def_loc
            ref_date = query.get("date", [""])[0].strip() or None
            models_param = query.get("models", [""])[0]
            models = [m.strip() for m in models_param.split(",") if m.strip()] or None
            dims = self._extract_dims(ctx, target, query)
            self._send_json(ctx.next_data.pmf(target, season, location, round_date=ref_date, models=models, dims=dims))
        elif name == "asof":
            season = query.get("season", [""])[0]
            if not season:
                self._send_json({"error": "Missing 'season' parameter"}, status=400)
                return
            target = query.get("target", [ctx.config.get_default_target()])[0]
            self._send_json(ctx.next_data.asof(target, season, query.get("location", [def_loc])[0] or def_loc))
        elif name == "heatmap":
            # /api/heatmap, plus the evaluation window: horizons=0,1 and dates=<rounds in scope>
            self._handle_heatmap(ctx, query, next_api=True)
        elif name == "spatial":
            # /api/spatial with values unrounded (proportions would round to 0.0)
            self._handle_spatial(ctx, query, precise=True)
        elif name == "surveillance":
            # /api/surveillance with the as-of series unrounded
            self._handle_surveillance(ctx, query, precise=True)
        elif name == "metrics":
            # /api/metrics, plus horizons=0,1 to score only those horizons (relative WIS computed on them)
            try:
                horizons = self._parse_horizons(query)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=400)
                return
            self._handle_metrics(ctx, query, horizons=horizons)
        elif name == "sample-scores":
            try:
                horizons = self._parse_horizons(query)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=400)
                return
            self._handle_sample_scores(ctx, query, horizons=horizons)
        elif name == "model-locations":
            try:
                horizons = self._parse_horizons(query)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=400)
                return
            self._handle_model_locations(ctx, query, horizons=horizons)
        elif name == "group-scores":
            # per place (group=location) or per forecast round (group=reference_date): each group's own
            # pairwise relative WIS for every model in scope (place wins, rank over time)
            try:
                horizons = self._parse_horizons(query)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=400)
                return
            self._handle_group_scores(ctx, query, horizons=horizons)
        else:
            self._send_json({"error": f"Unknown endpoint '{path}'"}, status=404)

    @staticmethod
    def _default_location(ctx: HubContext) -> str:
        try:
            return ctx.loader.get_geo_graph().default_location()
        except Exception:
            return "US"

    @staticmethod
    def _extract_dims(ctx: HubContext, target: str, query: dict) -> Optional[Dict[str, str]]:
        extra_defs = ctx.config.get_extra_task_ids(target)
        out: Dict[str, str] = {}
        raw_dims = query.get("dims", [""])[0].strip()
        if raw_dims:
            for item in raw_dims.split(","):
                if ":" in item:
                    k, v = item.split(":", 1)
                    if k.strip() and v.strip():
                        out[k.strip()] = v.strip()
        for col in extra_defs:
            val = query.get(col, [""])[0].strip()
            if val:
                out[col] = val
        return out or None

    @staticmethod
    def _weak_etag(seed: str) -> str:
        return f'W/"{hashlib.sha1(seed.encode("utf-8")).hexdigest()[:16]}"'

    @staticmethod
    def _etag_matches(header_val: Optional[str], etag: str) -> bool:
        if not header_val:
            return False
        raw = header_val.strip()
        if raw == "*":
            return True
        norm = etag[2:] if etag.startswith("W/") else etag
        for part in raw.split(","):
            tok = part.strip()
            tok_norm = tok[2:] if tok.startswith("W/") else tok
            if tok == etag or tok_norm == norm:
                return True
        return False

    def _send_bytes(
        self,
        raw_bytes: bytes,
        content_type: str,
        status: int = 200,
        *,
        etag: Optional[str] = None,
        allow_gzip: bool = True,
        cache_control: Optional[str] = None,
        extra_headers: Optional[Dict[str, str]] = None,
    ):
        cc = cache_control or "no-cache"
        eff_etag = None if self._is_private_response else etag
        if status == 200 and eff_etag is not None:
            if self._etag_matches(self.headers.get("If-None-Match"), eff_etag):
                self._cache_control_override = cc
                self.send_response(304)
                self.send_header("ETag", eff_etag)
                self.send_header("Vary", "Accept-Encoding")
                self.end_headers()
                return
            self._cache_control_override = cc

        body = raw_bytes
        use_gzip = False
        if allow_gzip and len(raw_bytes) > 1024:
            accept_enc = (self.headers.get("Accept-Encoding") or "").lower()
            if "gzip" in accept_enc:
                body = gzip.compress(raw_bytes, compresslevel=6)
                use_gzip = True

        self.send_response(status)
        self.send_header("Content-Type", content_type)
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        if eff_etag is not None and status == 200:
            self.send_header("ETag", eff_etag)
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_json(
        self,
        data: Any,
        status: int = 200,
        *,
        etag: Optional[str] = None,
        extra_headers: Optional[Dict[str, str]] = None,
    ):
        self._send_bytes(
            json.dumps(data).encode("utf-8"),
            "application/json",
            status=status,
            etag=etag,
            extra_headers=extra_headers,
        )

    def _send_hub_not_found(self, req_id: Optional[str]):
        msg = f"Unknown workspace hub '{req_id}'" if req_id else "No hub configured"
        hdrs = {"X-Viz-Hub-Gone": "1"} if req_id else None
        self._send_json({"error": msg}, status=404, extra_headers=hdrs)

    def _handle_readyz(self, mgr: HubManager):
        synced = mgr.remote_store.synced_hub_ids()
        require_hub = (
            mgr.web_config.readyz_require_hub
            if (mgr.mode == "web" and mgr.web_config is not None)
            else _env_truthy("VIZ_READYZ_REQUIRE_HUB")
        )
        if mgr.mode == "web" and require_hub and not synced:
            self._send_json({"ready": False, "mode": mgr.mode, "hubs_synced": 0}, status=503)
            return
        self._send_json({
            "ready": True,
            "mode": mgr.mode,
            "hubs_synced": len(synced),
        })

    def _web_hub_labels(self, mgr: HubManager, workspaces: Dict[str, Any]) -> Dict[str, str]:
        labels: Dict[str, str] = {}
        try:
            for spec in mgr.remote_store.hub_specs():
                labels[f"remote_{spec.id}"] = spec.label or spec.short_label or spec.id
        except Exception:
            pass
        for w in (workspaces or {}).get("all") or []:
            if w.get("id"):
                labels[str(w["id"])] = str(w.get("label") or w["id"])
        return labels

    def _web_inventory_payload(self, mgr: HubManager, identity: RequestIdentity) -> Dict[str, Any]:
        assert mgr.web_store is not None
        workspaces = mgr.web_store.list_for_identity(identity)
        hub_labels = self._web_hub_labels(mgr, workspaces)
        uploaded_models = (
            mgr.user_models.list_for_identity(identity, hub_labels=hub_labels)
            if mgr.user_models is not None
            else []
        )
        return {"workspaces": workspaces, "uploaded_models": uploaded_models, "hub_labels": hub_labels}

    def _handle_web_status(self, mgr: HubManager):
        if mgr.mode != "web" or mgr.web_config is None or mgr.web_store is None or mgr.web_scheduler is None:
            self._send_json({"error": "Web status is only available in web mode"}, status=404)
            return
        self._is_private_response = True
        identity = self._request_identity()
        cfg = mgr.web_config
        inv = self._web_inventory_payload(mgr, identity)
        workspaces = inv["workspaces"]
        uploaded_models = inv["uploaded_models"]
        if (workspaces.get("ephemeral") or any(m.get("tier") == "ephem" for m in uploaded_models)) and identity.sid:
            self._refresh_ephem_cookie(identity, mgr)
        self._send_json({
            "mode": "web",
            "auth": auth_public_info(identity.user, cfg),
            "limits": {
                "max_compressed_bytes": cfg.max_compressed_bytes,
                "max_uncompressed_bytes": cfg.max_uncompressed_bytes,
                "max_files": cfg.max_files,
                "ephem_ttl_seconds": cfg.ephem_ttl_seconds,
                "ephem_max_hubs_per_session": cfg.ephem_max_hubs_per_session,
                "ephem_max_models_per_session": cfg.ephem_max_models_per_session,
                "user_quota_bytes": cfg.user_quota_bytes,
                "user_max_hubs": cfg.user_max_hubs,
                "user_max_models": cfg.user_max_models,
                "user_cold_after_seconds": cfg.user_cold_after_seconds,
            },
            "workspaces": workspaces,
            "uploaded_models": uploaded_models,
            "scheduler": mgr.web_scheduler.get_telemetry(),
            "briefings": mgr.briefing_feeds.get_status(),
        })

    def _route_web_post(self, path: str, query: dict):
        mgr = self._mgr()
        if mgr.mode != "web" or mgr.web_config is None or mgr.web_store is None or mgr.web_rate_limiter is None:
            self._send_json({"error": "Web workspace actions are only available in web mode"}, status=403)
            return
        self._is_private_response = True
        if path == "/api/web/upload":
            self._handle_web_upload(mgr)
            return
        if path == "/api/web/upload-model":
            self._handle_web_upload_model(mgr, query)
            return
        if path in ("/api/web/models/metadata", "/api/web/models/delete", "/api/web/workspaces/delete"):
            body = self._require_json_post()
            if body is None:
                return
            if path == "/api/web/models/metadata":
                self._handle_web_model_metadata(mgr, body)
            elif path == "/api/web/models/delete":
                self._handle_web_model_delete(mgr, body)
            else:
                self._handle_web_delete(mgr, body)
            return
        self._send_json({"error": f"POST endpoint '{path}' not found"}, status=404)

    def _receive_vzb1_upload(
        self,
        mgr: HubManager,
        *,
        persistent_err: str,
        process_fn: Callable[[Path, RequestIdentity, str, str, bool, int, Any], Dict[str, Any]],
        precheck_fn: Optional[Callable[[], Any]] = None,
        staging_prefix: str = "viz-up-",
    ) -> None:
        """Shared streaming VZB1 upload pipeline handling auth/limits, cookies, staging, and HTTP error mapping."""
        cfg = mgr.web_config
        limiter = mgr.web_rate_limiter
        assert cfg is not None and limiter is not None

        if self.headers.get("X-Viz-Upload") != "1":
            self._send_json({"error": "Missing required X-Viz-Upload header"}, status=400)
            return
        ctype = (self.headers.get("Content-Type") or "").lower()
        if not ctype.startswith("application/octet-stream"):
            self._send_json({"error": "Upload requires 'Content-Type: application/octet-stream'"}, status=415)
            return

        tier = (self.headers.get("X-Viz-Storage-Tier") or "ephem").strip().lower()
        if tier not in ("ephem", "persistent"):
            tier = "ephem"
        identity = self._request_identity()
        if tier == "persistent" and identity.user is None:
            self._send_json({"error": persistent_err}, status=401)
            return

        raw_len = (self.headers.get("Content-Length") or "").strip()
        try:
            content_length = int(raw_len)
        except ValueError:
            self._send_json({"error": "Valid Content-Length header is required"}, status=411)
            return
        if content_length <= 0:
            self._send_json({"error": "Empty upload body"}, status=400)
            return
        if content_length > cfg.max_compressed_bytes:
            self.close_connection = True
            self._send_json(
                {"error": f"Compressed upload exceeds {cfg.max_compressed_bytes // (1024 * 1024)} MB limit"},
                status=413,
            )
            return

        pre_data = None
        if precheck_fn is not None:
            ok, pre_data = precheck_fn()
            if not ok:
                return

        client_ip = self._client_ip()
        try:
            limiter.acquire(client_ip)
        except RateLimitExceededError as exc:
            self._send_json({"error": str(exc)}, status=429)
            return

        minted_sid: Optional[str] = None
        if tier == "ephem" and not identity.sid:
            minted_sid = generate_session_id()
            identity = RequestIdentity(
                sid=minted_sid,
                sid_hash=hash_identity(f"sid:{minted_sid}"),
                user=identity.user,
            )

        staging_base = (mgr.data_dir / ".staging") if tier == "persistent" else (cfg.scratch_dir / ".staging")
        staging_dir: Optional[Path] = None
        is_gzip = "gzip" in (self.headers.get("Content-Encoding") or "").lower()

        try:
            try:
                self.request.settimeout(60.0)
            except Exception:
                pass
            staging_base.mkdir(parents=True, exist_ok=True, mode=0o700)
            staging_dir = Path(tempfile.mkdtemp(prefix=staging_prefix, dir=str(staging_base)))
            response_payload = process_fn(staging_dir, identity, tier, client_ip, is_gzip, content_length, pre_data)
            if minted_sid is not None:
                self._add_set_cookie(
                    make_session_cookie_header(
                        minted_sid,
                        secure=is_https_request(self.headers, cfg),
                        max_age=cfg.ephem_ttl_seconds,
                    )
                )
            elif tier == "ephem" and identity.sid is not None:
                self._add_set_cookie(
                    make_session_cookie_header(
                        identity.sid,
                        secure=is_https_request(self.headers, cfg),
                        max_age=cfg.ephem_ttl_seconds,
                    )
                )
            self._send_json(response_payload, status=201)
        except UploadConflictError as exc:
            self.close_connection = True
            self._send_json({"error": str(exc)}, status=409)
        except StorageBudgetExceededError as exc:
            self.close_connection = True
            self._send_json({"error": str(exc)}, status=507)
        except RateLimitExceededError as exc:
            self.close_connection = True
            self._send_json({"error": str(exc)}, status=429)
        except UploadTooLargeError as exc:
            self.close_connection = True
            self._send_json({"error": str(exc)}, status=413)
        except UploadTimeoutError as exc:
            self.close_connection = True
            self._send_json({"error": str(exc)}, status=408)
        except UploadValidationError as exc:
            self.close_connection = True
            self._send_json({"error": str(exc)}, status=400)
        except UploadIncompatibleError as exc:
            payload: Dict[str, Any] = {"error": str(exc)}
            if exc.suggested_hub:
                payload["suggested_hub"] = exc.suggested_hub
            self._send_json(payload, status=422)
        except OSError as exc:
            if exc.errno == errno.ENOSPC:
                self.close_connection = True
                self._send_json({"error": "Insufficient upload storage space available on server."}, status=507)
            else:
                logger.exception("OS error during web upload: %s", exc)
                self._send_json({"error": "Upload failed due to a server storage error."}, status=500)
        finally:
            try:
                self.request.settimeout(5.0)
            except Exception:
                pass
            limiter.release()
            if staging_dir is not None and staging_dir.exists():
                shutil.rmtree(staging_dir, ignore_errors=True)

    def _handle_web_upload(self, mgr: HubManager):
        cfg = mgr.web_config
        store = mgr.web_store
        assert cfg is not None and store is not None
        raw_name = (self.headers.get("X-Viz-Hub-Name") or "").strip()
        hub_name = urllib.parse.unquote(raw_name)[:80] if raw_name else ""

        def _process(staging_dir, identity, tier, client_ip, is_gzip, content_length, _unused):
            stats = extract_vzb1_stream(
                self.rfile, content_length, staging_dir, cfg, is_gzip=is_gzip, sock=self.request
            )
            info = validate_extracted_hub(staging_dir)
            compacted_bytes = compact_uploaded_csvs(staging_dir)
            compacted_stats = BundleStats(
                compressed_bytes=stats.compressed_bytes,
                uncompressed_bytes=stats.uncompressed_bytes,
                extracted_bytes=compacted_bytes,
                file_count=stats.file_count,
            )
            summary = store.save_uploaded_hub(
                staging_dir,
                hub_name,
                info,
                compacted_stats,
                identity,
                tier=tier,
                client_ip_hash=hash_identity(f"ip:{client_ip}"),
            )
            inv = self._web_inventory_payload(mgr, identity)
            return {
                "ok": True,
                "hub": summary,
                "workspaces": inv["workspaces"],
                "uploaded_models": inv["uploaded_models"],
            }

        self._receive_vzb1_upload(
            mgr,
            persistent_err="Sign in via SSO before saving persistent hubs",
            process_fn=_process,
            staging_prefix="viz-up-",
        )

    def _handle_web_upload_model(self, mgr: HubManager, query: dict):
        cfg = mgr.web_config
        um_store = mgr.user_models
        assert cfg is not None and um_store is not None

        def _precheck():
            req_hub_id = self._requested_hub_id(query)
            ctx = self._resolve_ctx({"workspace": [req_hub_id]} if req_hub_id else {})
            if ctx is None or not ctx.hub_id:
                self._send_hub_not_found(req_hub_id)
                return False, None
            raw_model_name = urllib.parse.unquote((self.headers.get("X-Viz-Model-Name") or "").strip())
            try:
                model_id = validate_model_id(raw_model_name)
            except UploadValidationError as exc:
                self._send_json({"error": str(exc)}, status=400)
                return False, None
            return True, (ctx, model_id)

        def _process(staging_dir, identity, tier, client_ip, is_gzip, content_length, pre_data):
            ctx, model_id = pre_data
            staging_base = staging_dir.parent
            out_dir: Optional[Path] = None
            try:
                out_dir = Path(tempfile.mkdtemp(prefix="viz-um-out-", dir=str(staging_base)))
                extract_model_vzb1_stream(
                    self.rfile, content_length, staging_dir, cfg, is_gzip=is_gzip, sock=self.request
                )
                existing_models = set(ctx.loader.scan_models().keys())
                if model_id.lower() in {m.lower() for m in existing_models}:
                    raise UploadConflictError(
                        f"A model named '{model_id}' already exists in {ctx.display_label}. Rename your model to upload it."
                    )
                model_info = ingest_uploaded_model(staging_dir, out_dir, model_id=model_id, ctx=ctx, mgr=mgr)
                summary = um_store.save_model(
                    out_dir,
                    hub_id=ctx.hub_id,
                    model_info=model_info,
                    identity=identity,
                    tier=tier,
                    client_ip_hash=hash_identity(f"ip:{client_ip}"),
                    existing_model_ids=existing_models,
                )
                inv = self._web_inventory_payload(mgr, identity)
                return {
                    "ok": True,
                    "hub_id": ctx.hub_id,
                    "hub_label": ctx.display_label,
                    "model": {**summary, "hub_label": ctx.display_label},
                    "warnings": model_info.get("warnings") or [],
                    "uploaded_models": inv["uploaded_models"],
                }
            finally:
                if out_dir is not None and out_dir.exists():
                    shutil.rmtree(out_dir, ignore_errors=True)

        self._receive_vzb1_upload(
            mgr,
            persistent_err="Sign in via SSO before saving persistent models",
            process_fn=_process,
            precheck_fn=_precheck,
            staging_prefix="viz-um-",
        )

    def _handle_web_model_metadata(self, mgr: HubManager, body: dict):
        if mgr.user_models is None or mgr.web_store is None:
            self._send_json({"error": "Single-model uploads are only available in web mode"}, status=403)
            return
        hub_id = str(body.get("hub_id") or body.get("hub") or body.get("workspace") or "").strip()
        model_id = str(body.get("model_id") or body.get("model") or "").strip()
        content = body.get("content")
        if not hub_id or not model_id:
            self._send_json({"error": "Both 'hub_id' and 'model_id' are required"}, status=400)
            return

        try:
            validate_metadata_yaml_text(content)
            clean_mid = validate_model_id(model_id)
        except UploadTooLargeError as exc:
            self._send_json({"error": str(exc)}, status=413)
            return
        except UploadValidationError as exc:
            self._send_json({"error": str(exc)}, status=400)
            return
        except UploadIncompatibleError as exc:
            self._send_json({"error": str(exc)}, status=422)
            return

        identity = self._request_identity()
        summary = mgr.user_models.attach_metadata(hub_id, clean_mid, content, identity)
        if summary is not None:
            ctx = self._resolve_ctx({"workspace": [hub_id]})
            details = ctx.loader.get_model_details(clean_mid) if ctx is not None else None
            inv = self._web_inventory_payload(mgr, identity)
            if hub_id.startswith("ephem_") or summary.get("tier") == "ephem":
                self._refresh_ephem_cookie(identity, mgr)
            self._send_json({
                "ok": True,
                "hub_id": hub_id,
                "model_id": clean_mid,
                "model": {**summary, "hub_label": inv["hub_labels"].get(hub_id, hub_id)},
                "details": details,
                "uploaded_models": inv["uploaded_models"],
            })
            return

        # Also support attaching/replacing .yml for models inside a caller-owned private uploaded hub
        if is_private_hub_id(hub_id):
            ctx = self._resolve_ctx({"workspace": [hub_id]})
            if ctx is not None:
                res = mgr.web_store.write_hub_metadata(hub_id, identity, clean_mid, content, ctx.loader)
                if res is not None:
                    ctx.next_data.invalidate()
                    details = ctx.loader.get_model_details(clean_mid)
                    if details is not None:
                        details["can_edit_metadata"] = True
                    self._send_json({
                        "ok": True,
                        "hub_id": hub_id,
                        "model_id": clean_mid,
                        "details": details,
                    })
                    return

        self._send_json({"error": f"Uploaded model '{clean_mid}' not found on hub '{hub_id}'"}, status=404)

    def _handle_web_model_delete(self, mgr: HubManager, body: dict):
        if mgr.user_models is None or mgr.web_store is None:
            self._send_json({"error": "Single-model uploads are only available in web mode"}, status=403)
            return
        hub_id = str(body.get("hub_id") or body.get("hub") or body.get("workspace") or "").strip()
        model_id = str(body.get("model_id") or body.get("model") or "").strip()
        if not hub_id or not model_id:
            self._send_json({"error": "Both 'hub_id' and 'model_id' are required"}, status=400)
            return
        identity = self._request_identity()
        try:
            deleted = mgr.user_models.delete_model(hub_id, model_id, identity)
        except UploadValidationError as exc:
            self._send_json({"error": str(exc)}, status=400)
            return
        if not deleted:
            self._send_json({"error": f"Uploaded model '{model_id}' not found"}, status=404)
            return
        inv = self._web_inventory_payload(mgr, identity)
        self._send_json({
            "ok": True,
            "hub_id": hub_id,
            "removed": model_id,
            "uploaded_models": inv["uploaded_models"],
        })

    def _send_redirect(self, location: str) -> None:
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _handle_auth_login(self, mgr: HubManager, query: dict):
        """
        Exchange a proxy-authenticated request for the signed `viz_user` session cookie.

        Only this path is placed behind oauth2-proxy (`auth-url`), which adds the shared proxy secret to
        authenticated requests. Every other path stays anonymous-friendly and recognizes signed-in users
        by the cookie, which is how "browse anonymously, sign in to save hubs" works behind ingress-nginx.
        """
        self._is_private_response = True
        cfg = mgr.web_config
        if mgr.mode != "web" or cfg is None or not (cfg.trust_proxy_auth and cfg.proxy_secret):
            self._send_json({"error": "Sign-in is not configured on this server"}, status=404)
            return
        user = resolve_proxy_header_user(self.headers, cfg)
        if user is None:
            self._send_json({"error": "Sign-in did not complete; please try again."}, status=401)
            return
        value = make_user_cookie_value(user, cfg)
        if value is None:
            self._send_json({"error": "Sign-in is not configured on this server"}, status=404)
            return
        self._add_set_cookie(
            make_user_cookie_header(value, secure=is_https_request(self.headers, cfg), max_age=cfg.user_session_seconds)
        )
        self._send_redirect(safe_local_redirect((query.get("rd") or [""])[0]))

    def _handle_auth_logout(self, mgr: HubManager):
        self._is_private_response = True
        cfg = mgr.web_config
        if mgr.mode != "web" or cfg is None:
            self._send_redirect("/next/")
            return
        self._add_set_cookie(make_user_cookie_header("", secure=is_https_request(self.headers, cfg), max_age=0))
        self._send_redirect(cfg.sso_logout_url or "/next/")

    def _handle_web_delete(self, mgr: HubManager, body: dict):
        hub_id = str(body.get("id") or body.get("hub") or "").strip()
        if not hub_id or not is_private_hub_id(hub_id):
            self._send_json({"error": "Valid uploaded hub id is required"}, status=400)
            return
        identity = self._request_identity()
        deleted = mgr.web_store.delete_workspace(hub_id, identity)
        if not deleted:
            self._send_json({"error": f"Uploaded hub '{hub_id}' not found"}, status=404)
            return
        inv = self._web_inventory_payload(mgr, identity)
        self._send_json({
            "ok": True,
            "removed": hub_id,
            "workspaces": inv["workspaces"],
            "uploaded_models": inv["uploaded_models"],
        })

    def _serve_file(self, file_path: Path, content_type: str):
        if not file_path.exists():
            self.send_error(404, "File not found")
            return
        st = file_path.stat()
        etag = f'W/"{st.st_mtime_ns:x}-{st.st_size:x}"'
        base_type = content_type.split(";", 1)[0].strip().lower()
        allow_gzip = base_type.startswith("text/") or base_type in (
            "application/json",
            "image/svg+xml",
            "application/javascript",
        )
        immutable = file_path.suffix.lower() in (".woff2", ".ico", ".png", ".svg") or (
            file_path.suffix == ".json" and "geo" in file_path.parts
        )
        cache_control = "public, max-age=3600" if immutable else "no-cache"
        if not self._is_private_response and self._etag_matches(self.headers.get("If-None-Match"), etag):
            self._cache_control_override = cache_control
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Vary", "Accept-Encoding")
            self.end_headers()
            return
        with open(file_path, "rb") as f:
            content = f.read()
        self._send_bytes(
            content,
            content_type,
            status=200,
            etag=etag,
            allow_gzip=allow_gzip,
            cache_control=cache_control,
        )

    def _handle_status(self, query: dict):
        mgr = self._mgr()
        req_id = self._requested_hub_id(query)
        ctx = self._resolve_ctx(query)
        if req_id and ctx is None:
            self._send_hub_not_found(req_id)
            return
        if ctx is None:
            self._send_json({
                "status": "ok",
                "mode": mgr.mode,
                "hub": None,
                "hub_id": None,
                "models_count": 0,
                "production_models": [],
                "local_test_models": [],
                "hub_models": [],
                "validation_warnings": [],
            })
            return
        models = ctx.loader.scan_models()
        warnings = ctx.loader.get_validation_warnings()
        self._send_json({
            "status": "ok",
            "mode": mgr.mode,
            "hub": ctx.display_label if mgr.mode != "local" else ctx.base_dir.name,
            "hub_id": ctx.hub_id,
            "hub_label": ctx.display_label,
            "models_count": len(models),
            "production_models": [m for m, v in models.items() if not v["is_local"] and v.get("source") != "hub"],
            "local_test_models": [m for m, v in models.items() if v["is_local"]],
            "hub_models": [m for m, v in models.items() if v.get("source") == "hub"],
            "validation_warnings": warnings,
        })

    def _handle_cache_refresh(self, ctx: HubContext, clear: bool = False):
        if clear:
            ctx.loader.cache_mgr.clear_cache()
        ctx.invalidate_all()
        if clear:
            count = ctx.loader.cache_mgr.warmup_cache(include_remote_models=False)
            rebuilt = count
        else:
            stats = ctx.loader.cache_mgr.refresh_local_cache()
            count = stats["models_total"]
            rebuilt = stats["rebuilt"]
        ctx.loader.scan_models(force_refresh=True)
        self._send_json({
            "status": "ok",
            "message": "Parquet cache successfully cleared and rebuilt" if clear else "Parquet cache successfully refreshed",
            "models_cached": count,
            "rebuilt": rebuilt,
        })

    def _handle_briefing_refresh(self):
        from viz.core.briefing_feeds import FEED_SPECS
        body = self._read_json_body()
        if not isinstance(body, dict):
            self._send_json({"error": "Invalid JSON body"}, status=400)
            return
        feeds = body.get("feeds")
        if feeds is not None:
            if not isinstance(feeds, list) or any(str(f) not in FEED_SPECS for f in feeds):
                self._send_json({"error": "Unknown or invalid feed id in 'feeds'"}, status=400)
                return
            feeds = [str(f) for f in feeds]
        force = bool(body.get("force", True))
        mgr = self._mgr()
        started = mgr.briefing_feeds.start_refresh(feed_ids=feeds, force=force)
        self._send_json(
            {"started": started, "status": mgr.briefing_feeds.get_status()},
            status=202,
        )

    def _handle_model_details(self, ctx: HubContext, query: dict):
        model_id = query.get("model", query.get("model_id", [""]))[0].strip()
        if not model_id:
            self._send_json({"error": "Missing 'model' or 'model_id' parameter"}, status=400)
            return

        details = ctx.loader.get_model_details(model_id)
        if details is None:
            self._send_json({"error": f"Model '{model_id}' not found"}, status=404)
            return

        if (
            self._mgr().mode == "web"
            and is_private_hub_id(ctx.hub_id)
            and details.get("source") in ("repo", "local")
        ):
            details["can_edit_metadata"] = True

        self._send_json(details)

    def _handle_metadata(self, ctx: HubContext):
        models = ctx.loader.scan_models()
        locations = ctx.loader.get_locations()

        # Model forecast dates
        model_dates_set = set()
        for m_info in models.values():
            model_dates_set.update(m_info.get("dates", []))

        # Official Hub round dates
        hub_seasons = ctx.loader.get_hub_seasons()
        hub_dates_set = set()
        for h_dates in hub_seasons.values():
            hub_dates_set.update(h_dates)

        # Historical surveillance dates
        adm_df = ctx.loader.get_admissions_ground_truth(as_polars=True)
        surv_dates_set = set()
        if adm_df is not None and not adm_df.is_empty():
            surv_dates_set.update(adm_df["target_end_date"].to_list())

        all_dates_set = model_dates_set | hub_dates_set | surv_dates_set
        sorted_dates = sorted(list(all_dates_set), reverse=True)

        # Build date_info map for UI date picker with fast O(1) set membership
        model_dates_sets = {m: set(m_info.get("dates", [])) for m, m_info in models.items()}
        date_info = {}
        for d in sorted_dates:
            s = ctx.loader.get_flu_season_for_date(d)
            m_count = sum(1 for m_set in model_dates_sets.values() if d in m_set)
            date_info[d] = {
                "date": d,
                "season": s,
                "model_count": m_count,
                "has_models": m_count > 0,
                "is_hub_round": d in hub_dates_set,
                "has_truth": d in surv_dates_set,
            }

        # Dynamic recommended models and targets from config / hub
        recommended = ctx.config.get_recommended_models([m for m, v in models.items() if v.get("source") != "hub"])
        # Season peak targets are not selectable weekly targets; they are offered through `peak_targets`
        targets = ctx.config.get_weekly_targets()
        peak_targets = {}
        for t in targets:
            companions = ctx.loader.peaks.targets(t)
            if companions and ctx.loader.peaks.is_available(t):
                peak_targets[t] = companions

        sorted_seasons = ctx.loader.get_all_seasons()
        forecast_seasons = ctx.loader.get_forecast_seasons()
        season_summaries = ctx.loader.get_season_summaries()
        sorted_families = ctx.loader.get_all_families()
        latest_date = ctx.loader.get_latest_reference_date()
        latest_season = ctx.loader.get_latest_season()
        targets_meta = {t: ctx.config.get_target_metadata(t) for t in targets}
        for companions in peak_targets.values():
            for t in companions.values():
                targets_meta[t] = {**ctx.config.get_target_metadata(t), "is_peak": True}

        if self._mgr().mode != "local":
            exposed_models = {
                mid: {k: v for k, v in m_info.items() if k != "path"}
                for mid, m_info in models.items()
            }
        else:
            exposed_models = models

        self._send_json({
            "models": exposed_models,
            "recommended_models": recommended,
            "locations": list(locations.values()),
            "dates": sorted_dates,
            "forecast_dates": sorted(list(model_dates_set), reverse=True),
            "date_info": date_info,
            "seasons": sorted_seasons,
            "forecast_seasons": forecast_seasons,
            "season_summaries": season_summaries,
            "families": sorted_families,
            "targets": targets,
            "targets_meta": targets_meta,
            "peak_targets": peak_targets,
            "latest_date": latest_date,
            "latest_season": latest_season,
            "default_target": ctx.config.get_default_target(),
            "default_baseline": ctx.config.get_default_baseline(
                [m for m, v in models.items() if v.get("source") != "hub"] or list(models.keys())
            ),
            "remote_hubs": [
                {k: h.get(k) for k in ("id", "label", "short_label", "synced", "enabled", "latest_round",
                                       "latest_round_models", "last_sync", "models", "pending", "peak_outdated")}
                for h in ctx.remote_mgr.list_hubs()
            ],
            "truth_info": ctx.loader.get_truth_info(),
        })

    def _handle_forecast(self, ctx: HubContext, query: dict):
        target = query.get("target", [ctx.config.get_default_target()])[0]
        def_loc = self._default_location(ctx)
        location = query.get("location", [def_loc])[0] or def_loc
        ref_date = query.get("date", [""])[0]
        models_param = query.get("models", [""])[0]
        model_ids = [m.strip() for m in models_param.split(",") if m.strip()]

        if not ref_date:
            self._send_json({"error": "Missing 'date' parameter"}, status=400)
            return

        truth = ctx.loader.get_ground_truth_series(target, location, ref_date)
        surveillance = ctx.loader.get_surveillance_streams(target, location, ref_date)

        model_results = []
        for mid in model_ids:
            fan_data = ctx.loader.get_model_fan_data(mid, target, location, ref_date)
            if fan_data:
                model_results.append(fan_data)

        # Season peak markers for the same round (only for targets with peak companions)
        peaks = None
        if location not in ("states", "all"):
            try:
                peaks = ctx.loader.peaks.round_overlay(target, location, ref_date, model_ids)
            except Exception as exc:
                logger.warning("Peak overlay failed: %s", exc)

        self._send_json({
            "target": target,
            "location": location,
            "reference_date": ref_date,
            "truth": truth,
            "surveillance": surveillance,
            "models": model_results,
            "peaks": peaks,
        })

    def _handle_peaks(self, ctx: HubContext, query: dict):
        """Season Peak view: one round's peak forecasts, their evolution over the season, and peak skill."""
        target = query.get("target", [ctx.config.get_default_target()])[0]
        def_loc = self._default_location(ctx)
        location = query.get("location", [def_loc])[0] or def_loc
        if location in ("states", "all"):
            location = def_loc
        ref_date = query.get("date", [""])[0]
        models_param = query.get("models", [""])[0]
        if models_param.strip().lower() == "all":
            # every known model (what /next/ asks for when no selected model forecasts peaks)
            model_ids = list(ctx.loader.scan_models().keys())
        else:
            model_ids = [m.strip() for m in models_param.split(",") if m.strip()]
        scope = query.get("skill_scope", ["location"])[0]
        common = query.get("common", ["0"])[0].lower() in ("1", "true", "yes")
        if not ref_date:
            self._send_json({"error": "Missing 'date' parameter"}, status=400)
            return
        if scope not in ("location", "states"):
            self._send_json({"error": "skill_scope must be 'location' or 'states'"}, status=400)
            return
        view = ctx.loader.peaks.season_view(target, location, ref_date, model_ids, scope, common)
        # fallback=all (added for /next/): when none of the listed models forecast this round's peak, answer
        # for every known model instead, in the same request; the response says so with "fallback": true
        if (query.get("fallback", [""])[0] == "all" and model_ids and view.get("available")
                and not any(m.get("has_round") and (m.get("timing") or m.get("size")) for m in view.get("models", []))):
            view = ctx.loader.peaks.season_view(target, location, ref_date, list(ctx.loader.scan_models().keys()), scope, common)
            view["fallback"] = True
        self._send_json(view)

    def _handle_peak_map(self, ctx: HubContext, query: dict):
        target = query.get("target", [ctx.config.get_default_target()])[0]
        ref_date = query.get("date", [""])[0]
        model_id = query.get("model", [""])[0].strip()
        if not ref_date or not model_id:
            self._send_json({"error": "Missing 'date' or 'model' parameter"}, status=400)
            return
        self._send_json(ctx.loader.peaks.map_layer(target, ref_date, model_id))

    def _handle_surveillance(self, ctx: HubContext, query: dict, precise: bool = False):
        target = query.get("target", [ctx.config.get_default_target()])[0]
        def_loc = self._default_location(ctx)
        location = query.get("location", [def_loc])[0] or def_loc
        models = ctx.loader.scan_models()
        dates = [m.get("max_date") for m in models.values() if m.get("max_date")]
        fallback_date = max(dates) if dates else "2024-01-13"
        ref_date = query.get("date", [fallback_date])[0]
        surv = ctx.loader.get_surveillance_streams(target, location, ref_date, precise=precise)
        self._send_json(surv)

    def _handle_spatial(self, ctx: HubContext, query: dict, precise: bool = False):
        target = query.get("target", [ctx.config.get_default_target()])[0]
        ref_date = query.get("date", [""])[0]
        models_param = query.get("models", [""])[0]
        horizon_param = query.get("horizon", ["all"])[0]

        model_ids = [m.strip() for m in models_param.split(",") if m.strip()]
        if not model_ids:
            model_ids = list(ctx.loader.scan_models().keys())

        if not ref_date:
            self._send_json({"error": "Missing 'date' parameter"}, status=400)
            return

        spatial_data = ctx.loader.get_spatial_data(target, ref_date, model_ids, horizon=horizon_param, precise=precise)
        self._send_json(spatial_data)

    def _handle_heatmap(self, ctx: HubContext, query: dict, next_api: bool = False):
        mode = query.get("mode", [""])[0].strip() or None
        rows = query.get("rows", [""])[0].strip() or None
        cols = query.get("cols", [""])[0].strip() or None
        location = query.get("location", query.get("loc", ["states"]))[0].strip() or "states"
        target = query.get("target", [ctx.config.get_default_target()])[0].strip()
        metric = query.get("metric", ["rate"])[0].strip()
        ref_date = query.get("date", [""])[0].strip() or None
        season = query.get("season", [""])[0].strip() or None
        horizon = query.get("horizon", ["1"])[0].strip()
        model_id = query.get("model", [""])[0].strip() or None
        models_param = query.get("models", [""])[0].strip()
        sort_by = query.get("sort_by", ["hhs_region"])[0].strip()
        normalize = query.get("normalize", ["none"])[0].strip()
        include_inactive_param = query.get("include_inactive", ["0"])[0].strip().lower()
        include_inactive = include_inactive_param in ("1", "true", "yes")
        fair = query.get("fair", ["0"])[0].strip().lower() in ("1", "true", "yes")
        compact_param = query.get("compact", [""])[0].strip().lower()
        compact = compact_param in ("1", "true", "yes") if compact_param else bool(next_api)

        model_ids = [m.strip() for m in models_param.split(",") if m.strip()] if models_param else None

        try:
            heatmap_data = ctx.loader.get_heatmap_data(
                mode=mode,
                rows=rows,
                cols=cols,
                target=target,
                metric=metric,
                location=location,
                reference_date=ref_date,
                season=season,
                horizon=horizon,
                model_id=model_id,
                model_ids=model_ids,
                sort_by=sort_by,
                normalize=normalize,
                include_inactive=include_inactive,
                fair=fair,
                compact=compact,
                **(self._heatmap_scope(query) if next_api else {}),
            )
            self._send_json(heatmap_data)
        except Exception as exc:
            logger.exception("Heatmap API generation error: %s", exc)
            self._send_json({"error": "Internal server error"}, status=500)

    @staticmethod
    def _heatmap_scope(query: dict) -> dict:
        """next/'s evaluation window for /api/next/heatmap: horizons=0,1, dates=2025-11-01,… (rounds), weeks=a-b, phase."""
        out = {}
        raw_h = query.get("horizons", [""])[0].strip()
        if raw_h and raw_h.lower() != "all":
            out["horizons"] = sorted({int(h) for h in raw_h.split(",") if h.strip().lstrip("-").isdigit()}) or None
        raw_d = query.get("dates", [""])[0].strip()
        if raw_d:
            out["dates"] = [d.strip() for d in raw_d.split(",") if d.strip()] or None
        # the window on each forecast's target week (score views), as /api/next/metrics' weeks / phase
        raw_w = query.get("weeks", [""])[0].strip()
        if re.fullmatch(r"\d{1,2}[-:]\d{1,2}", raw_w):
            out["weeks"] = raw_w
        raw_p = query.get("phase", [""])[0].strip().lower()
        if raw_p in ("pre", "peak", "post"):
            out["phase"] = raw_p
        return out

    def _handle_season_curves(self, ctx: HubContext, query: dict):
        """Truth curves per season for one location, aligned by season week, with peak/pre/post phases."""
        target = query.get("target", [ctx.config.get_default_target()])[0]
        def_loc = self._default_location(ctx)
        location = query.get("location", [def_loc])[0] or def_loc
        if location in ("states", "all"):
            location = def_loc
        seasons_param = query.get("seasons", [""])[0]
        seasons = [s.strip() for s in seasons_param.split(",") if s.strip()] or ctx.loader.get_forecast_seasons()
        self._send_json(ctx.loader.get_season_curves(target, location, seasons))

    @staticmethod
    def _parse_horizons(query: dict) -> Optional[List[int]]:
        raw = query.get("horizons", [""])[0].strip()
        if not raw or raw.lower() == "all":
            return None
        try:
            return sorted({int(h) for h in raw.split(",") if h.strip()}) or None
        except ValueError as exc:
            raise ValueError(f"Invalid horizons '{raw}' (expected e.g. '0,1')") from exc

    def _parse_eval_params(
        self,
        ctx: HubContext,
        query: dict,
        *,
        horizons: Optional[List[int]] = None,
        location_override: Optional[str] = None,
        ensure_model: Optional[str] = None,
    ):
        from viz.core.evaluation import EvaluationParams

        target = query.get("target", [ctx.config.get_default_target()])[0]
        loc_param = location_override if location_override is not None else query.get("location", ["all"])[0]
        date_param = query.get("date", ["all"])[0]
        season_param = query.get("season", [""])[0].strip()
        models_param = query.get("models", [""])[0]
        baseline_param = query.get("baseline", [""])[0].strip()
        fair_flag = query.get("fair", ["false"])[0].lower() in ["true", "1", "yes"]
        weeks_param = query.get("weeks", [""])[0].strip() or None
        phase_param = query.get("phase", [""])[0].strip() or None

        model_ids = [m.strip() for m in models_param.split(",") if m.strip()] if models_param else None
        if ensure_model and model_ids and "all" not in [m.lower() for m in model_ids] and ensure_model not in model_ids:
            model_ids.append(ensure_model)
        dims = self._extract_dims(ctx, target, query)

        return EvaluationParams(
            target=target,
            location=loc_param,
            date=date_param,
            season=season_param,
            models=model_ids,
            baseline=baseline_param if baseline_param else None,
            fair=fair_flag,
            weeks=weeks_param,
            phase=phase_param,
            horizons=horizons,
            dims=dims,
        )

    def _handle_metrics(self, ctx: HubContext, query: dict, horizons: Optional[List[int]] = None):
        params = self._parse_eval_params(ctx, query, horizons=horizons)
        try:
            result = ctx.eval_engine.evaluate(params)
            self._send_json(result.to_dict())
        except ValueError as exc:
            self._send_json({"error": str(exc)}, status=400)
        except Exception as exc:
            logger.exception("Metrics evaluation error: %s", exc)
            self._send_json({"error": "Internal server error"}, status=500)

    def _handle_sample_scores(self, ctx: HubContext, query: dict, horizons: Optional[List[int]] = None):
        params = self._parse_eval_params(ctx, query, horizons=horizons)
        try:
            self._send_json(ctx.eval_engine.evaluate_samples(params))
        except ValueError as exc:
            self._send_json({"error": str(exc)}, status=400)
        except Exception as exc:
            logger.exception("Sample scores evaluation error: %s", exc)
            self._send_json({"error": "Internal server error"}, status=500)

    def _handle_model_locations(self, ctx: HubContext, query: dict, horizons: Optional[List[int]] = None):
        model_id = query.get("model", [""])[0].strip()
        if not model_id:
            self._send_json({"error": "Missing 'model' parameter"}, status=400)
            return
        params = self._parse_eval_params(
            ctx,
            query,
            horizons=horizons,
            location_override="all",
            ensure_model=model_id,
        )
        try:
            self._send_json(ctx.eval_engine.evaluate_model_locations(model_id, params))
        except ValueError as exc:
            self._send_json({"error": str(exc)}, status=400)
        except Exception as exc:
            logger.exception("Model locations evaluation error: %s", exc)
            self._send_json({"error": "Internal server error"}, status=500)

    def _handle_group_scores(self, ctx: HubContext, query: dict, horizons: Optional[List[int]] = None):
        group = query.get("group", ["location"])[0].strip()
        if group not in ("location", "reference_date"):
            self._send_json({"error": "group must be 'location' or 'reference_date'"}, status=400)
            return
        params = self._parse_eval_params(ctx, query, horizons=horizons)
        try:
            self._send_json(ctx.eval_engine.evaluate_groups(params, group))
        except ValueError as exc:
            self._send_json({"error": str(exc)}, status=400)
        except Exception as exc:
            logger.exception("Group scores evaluation error: %s", exc)
            self._send_json({"error": "Internal server error"}, status=500)

    def _route_remote_post(self, remote_mgr: Any, path: str):
        """Hub sync endpoints. Only these (user-initiated) calls ever reach the network."""
        body = self._read_json_body()
        hub_id = str(body.get("hub", "")).strip()
        try:
            if path == "/api/remote/add":
                source = str(body.get("source") or body.get("bucket") or "").strip()
                transport = body.get("transport")
                branch = str(body.get("branch") or "main").strip() or "main"
                result = remote_mgr.add_hub(source, body.get("label"), transport=transport, branch=branch)
                self._send_json(result, status=200 if result.get("ok") else 422)
            elif path == "/api/remote/check":
                self._send_json(remote_mgr.check(hub_id))
            elif path == "/api/remote/sync":
                seasons = body.get("seasons")
                seasons = [str(x) for x in seasons] if isinstance(seasons, list) else None
                self._send_json({"job": remote_mgr.start_sync(hub_id, seasons)})
            elif path == "/api/remote/cancel":
                self._send_json({"cancelled": remote_mgr.cancel(hub_id)})
            elif path == "/api/remote/remove":
                remote_mgr.remove(hub_id)
                self._send_json({"status": "ok", "removed": hub_id})
            elif path == "/api/remote/toggle":
                remote_mgr.set_enabled(hub_id, bool(body.get("enabled", True)))
                self._send_json({"status": "ok", "hub": hub_id, "enabled": bool(body.get("enabled", True))})
            elif path == "/api/remote/auto-update":
                enabled = bool(body.get("enabled", False))
                settings = remote_mgr.store.set_auto_update_daily(enabled)
                updater = getattr(self._mgr(), "local_auto_updater", None)
                if enabled and updater is not None:
                    updater.wake()
                self._send_json({
                    "ok": True,
                    "settings": settings,
                    "auto_updating": bool(updater and updater.is_running),
                })
            elif path == "/api/remote/sync-all":
                req_hubs = body.get("hubs")
                req_hubs = [str(x).strip() for x in req_hubs if str(x).strip()] if isinstance(req_hubs, list) else None
                self._send_json({"batch": remote_mgr.start_sync_all(req_hubs)})
            elif path == "/api/remote/cancel-all":
                cancelled = remote_mgr.cancel_all()
                self._send_json({"cancelled": cancelled, "batch": remote_mgr.batch_status()})
            else:
                self._send_json({"error": f"POST endpoint '{path}' not found"}, status=404)
        except KeyError as exc:
            self._send_json({"error": str(exc).strip("'")}, status=404)
        except ValueError as exc:
            self._send_json({"error": str(exc)}, status=400)
        except RuntimeError as exc:
            self._send_json({"error": str(exc)}, status=409)
        except (S3Error, TransportError) as exc:
            self._send_json({"error": str(exc)}, status=502)

    def _handle_ensemble_list(self, ctx: HubContext):
        """List all registered session and persisted synthetic ensembles."""
        if self._mgr().mode == "web":
            self._is_private_response = True
        ensembles = ctx.loader.ensemble_mgr.list_ensembles()
        self._send_json({"status": "ok", "ensembles": ensembles})

    def _handle_ensemble_preview(self, ctx: HubContext):
        """Compute pre-flight task overlap and date alignment for candidate ensemble."""
        body = self._read_json_body()
        try:
            cfg = SyntheticEnsembleConfig.from_dict(body)
            if self._mgr().mode == "web":
                self._is_private_response = True
                n_models = len(set(cfg.state_models + cfg.national_models)) if cfg.spatial_split else len(cfg.models)
                if n_models > 30:
                    self._send_json(
                        {"valid": False, "error": "Web synthetic ensembles support at most 30 constituent models."},
                        status=400,
                    )
                    return
            preview = ctx.loader.ensemble_mgr.preview_ensemble(cfg)
            self._send_json(preview)
        except ValueError as exc:
            self._send_json({"valid": False, "error": str(exc)}, status=400)
        except Exception as exc:
            logger.exception("Error during ensemble preview: %s", exc)
            self._send_json({"valid": False, "error": "Unable to preview ensemble configuration."}, status=400)

    def _handle_ensemble_create(self, ctx: HubContext):
        """Register a new session synthetic ensemble."""
        body = self._read_json_body()
        name = str(body.get("name", "")).strip()
        if not name:
            self._send_json({"error": "Ensemble name cannot be empty"}, status=400)
            return

        method = str(body.get("method", "median")).lower()
        if method not in ("median", "mean"):
            self._send_json({"error": f"Invalid method '{method}'. Must be 'median' or 'mean'."}, status=400)
            return

        spatial_split = bool(body.get("spatial_split", False))
        missing_policy = str(body.get("missing_policy", "flexible")).lower()
        if missing_policy not in ("flexible", "strict"):
            missing_policy = "flexible"

        if spatial_split:
            state_models = [str(m).strip() for m in body.get("state_models", []) if str(m).strip()]
            national_models = [str(m).strip() for m in body.get("national_models", []) if str(m).strip()]
            if not state_models or not national_models:
                self._send_json({"error": "Spatial split requires at least one state model and one national model."}, status=400)
                return
            models = sorted(list(set(state_models + national_models)))
        else:
            models = [str(m).strip() for m in body.get("models", []) if str(m).strip()]
            if len(models) < 2:
                self._send_json({"error": "An ensemble requires at least 2 constituent models."}, status=400)
                return
            state_models = []
            national_models = []

        mgr = self._mgr()
        is_web = mgr.mode == "web"
        known = ctx.loader.scan_models()
        synth_constituents = [m for m in models if (known.get(m) or {}).get("source") == "synthetic"]
        if synth_constituents:
            self._send_json(
                {"error": "Synthetic ensembles cannot be used as ensemble constituents."},
                status=400,
            )
            return
        if is_web:
            self._is_private_response = True
            if not _check_ensemble_create_rate(self._client_ip()):
                self._send_json({"error": "Too many ensembles created recently; please wait a minute and try again."}, status=429)
                return
            if len(models) > 30:
                self._send_json({"error": "Web synthetic ensembles support at most 30 constituent models."}, status=400)
                return
            unknown = [m for m in models if m not in known]
            if unknown:
                self._send_json({"error": f"Unknown constituent model(s): {', '.join(unknown[:3])}"}, status=400)
                return

        cfg = SyntheticEnsembleConfig(
            id=str(body.get("id", "")).strip(),
            name=name,
            method=method,
            models=models,
            spatial_split=spatial_split,
            state_models=state_models,
            national_models=national_models,
            missing_policy=missing_policy,
            description=str(body.get("description", "")).strip(),
        )

        minted_sid: Optional[str] = None
        reg_owner = self._ensemble_owner_for_request()
        if is_web and mgr.web_config is not None:
            ident = self._request_identity()
            if ident.user is None and not ident.sid:
                minted_sid = generate_session_id()
                reg_owner = f"sid:{hash_identity(f'sid:{minted_sid}')}"
            elif ident.sid:
                self._refresh_ephem_cookie(ident, mgr)

        try:
            with request_overlay_scope(current_overlay().with_owner(reg_owner)):
                registered = ctx.loader.register_synthetic_ensemble(cfg)
            if not is_web:
                ctx.eval_engine.clear_cache()
                if body.get("save_to_disk"):
                    ctx.loader.save_synthetic_ensemble(registered.id)

            if minted_sid is not None and mgr.web_config is not None:
                self._add_set_cookie(
                    make_session_cookie_header(
                        minted_sid,
                        secure=is_https_request(self.headers, mgr.web_config),
                        max_age=mgr.web_config.ephem_ttl_seconds,
                    )
                )

            self._send_json({
                "status": "ok",
                "ensemble": registered.to_dict(),
            })
        except ValueError as exc:
            self._send_json({"error": str(exc)}, status=400)
        except Exception as exc:
            logger.exception("Error creating synthetic ensemble: %s", exc)
            self._send_json({"error": "Internal server error"}, status=500)

    def _handle_ensemble_save(self, ctx: HubContext):
        """Persist a registered synthetic ensemble to local-output/synthetic/<id>/."""
        body = self._read_json_body()
        ensemble_id = str(body.get("ensemble_id", "")).strip()
        if not ensemble_id:
            self._send_json({"error": "Missing 'ensemble_id' parameter"}, status=400)
            return

        try:
            res = ctx.loader.save_synthetic_ensemble(ensemble_id)
            ctx.eval_engine.clear_cache()
            self._send_json(res)
        except Exception as exc:
            logger.exception("Error persisting synthetic ensemble: %s", exc)
            self._send_json({"error": "Internal server error"}, status=500)

    def _handle_ensemble_delete(self, ctx: HubContext):
        """Remove a synthetic ensemble from active registry and disk."""
        is_web = self._mgr().mode == "web"
        if is_web:
            self._is_private_response = True
        body = self._read_json_body()
        ensemble_id = str(body.get("ensemble_id", "")).strip()
        if not ensemble_id:
            self._send_json({"error": "Missing 'ensemble_id' parameter"}, status=400)
            return

        try:
            removed = ctx.loader.remove_synthetic_ensemble(ensemble_id)
            if not is_web:
                ctx.eval_engine.clear_cache()
            if removed:
                self._send_json({"status": "ok", "ensemble_id": ensemble_id})
            else:
                self._send_json({"error": f"Ensemble '{ensemble_id}' not found"}, status=404)
        except Exception as exc:
            logger.exception("Error deleting synthetic ensemble: %s", exc)
            self._send_json({"error": "Internal server error"}, status=500)


def _port_is_free(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind((host, port))
            return True
        except OSError:
            return False


def _next_free_port(host: str, start: int) -> Optional[int]:
    for candidate in range(start, min(start + 100, 65536)):
        if _port_is_free(host, candidate):
            return candidate
    return None


class BoundedThreadingTCPServer(socketserver.ThreadingTCPServer):
    """ThreadingTCPServer with reserved health-probe headroom and API admission control."""

    request_queue_size = 64

    def __init__(
        self,
        server_address,
        RequestHandlerClass,
        *,
        max_workers: int = 32,
        max_per_client: int = 0,
    ):
        api_cap = max(4, int(max_workers))
        self._api_max = api_cap
        # 0 disables the per-client cap; otherwise one client (IP) may hold at most this many API slots,
        # so a single caller issuing expensive queries cannot make the API return 503 for everyone.
        self._per_client_max = max(0, int(max_per_client))
        self._client_active: Dict[str, int] = {}
        self._api_max_waiting = 4
        self._api_active = 0
        self._api_waiting = 0
        self._api_cond = threading.Condition()
        # Bound queued waiting connections alongside worker threads so abusive slow-loris bursts shed cleanly
        self._queue_sem = threading.Semaphore(api_cap + 24)
        # Keep 12 threads beyond api_cap + wait queue so /healthz and /readyz never starve
        self._executor = ThreadPoolExecutor(max_workers=api_cap + 12, thread_name_prefix="viz-http")
        super().__init__(server_address, RequestHandlerClass)

    def acquire_api_slot(self, *, timeout: float = 0.5, client_key: Optional[str] = None) -> bool:
        with self._api_cond:
            if client_key is not None and self._per_client_max > 0:
                if self._client_active.get(client_key, 0) >= self._per_client_max:
                    return False
            if self._api_active < self._api_max:
                self._api_active += 1
                self._note_client(client_key, +1)
                return True
            if self._api_waiting >= self._api_max_waiting:
                return False
            self._api_waiting += 1
            end = time.monotonic() + max(0.0, timeout)
            try:
                while self._api_active >= self._api_max:
                    rem = end - time.monotonic()
                    if rem <= 0:
                        return False
                    self._api_cond.wait(timeout=rem)
                if client_key is not None and self._per_client_max > 0:
                    if self._client_active.get(client_key, 0) >= self._per_client_max:
                        return False
                self._api_active += 1
                self._note_client(client_key, +1)
                return True
            finally:
                self._api_waiting -= 1

    def _note_client(self, client_key: Optional[str], delta: int) -> None:
        # Caller holds self._api_cond.
        if client_key is None or self._per_client_max <= 0:
            return
        n = self._client_active.get(client_key, 0) + delta
        if n > 0:
            self._client_active[client_key] = n
        else:
            self._client_active.pop(client_key, None)

    def release_api_slot(self, *, client_key: Optional[str] = None) -> None:
        with self._api_cond:
            if self._api_active > 0:
                self._api_active -= 1
            self._note_client(client_key, -1)
            self._api_cond.notify()

    def process_request(self, request, client_address):
        if not self._queue_sem.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            self._executor.submit(self.process_request_thread, request, client_address)
        except RuntimeError:
            self._queue_sem.release()
            self.shutdown_request(request)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._queue_sem.release()

    def server_close(self):
        try:
            super().server_close()
        finally:
            self._executor.shutdown(wait=False, cancel_futures=True)


def run_server(
    port: Optional[int] = None,
    host: Optional[str] = None,
    hubs: Optional[List[str]] = None,
    mode: Optional[str] = None,
    data_dir: Optional[str] = None,
    no_auto_hub: bool = False,
    verbose: Optional[bool] = None,
):
    """Launch the threaded HTTP server with transparent cache warmup."""
    effective_verbose = VERBOSE_LOGGING if verbose is None else bool(verbose)
    SandboxRequestHandler.log_requests = effective_verbose
    logging.getLogger().setLevel(logging.INFO if effective_verbose else logging.ERROR)
    try:
        if hubs or mode is not None or data_dir is not None or no_auto_hub:
            cli_paths = [Path(h) for h in hubs] if hubs else None
            d_dir = Path(data_dir).expanduser().resolve() if data_dir else None
            init_hub_manager(
                data_dir=d_dir,
                mode=mode,
                cli_hubs=cli_paths,
                include_enclosing=not no_auto_hub,
            )
        else:
            _ensure_hub_manager()
    except ValueError as exc:
        # Invalid configuration (e.g. a malformed VIZ_* environment variable): one clear line, no traceback.
        sys.stderr.write(f"\nERROR: {exc}\n\n")
        sys.exit(1)

    mgr = HUB_MANAGER
    assert mgr is not None
    active_ctx = mgr.get_context(None)

    # SO_REUSEADDR lets a restart reuse a port stuck in TIME_WAIT on macOS/Linux. On Windows it
    # would instead let a second server bind a port that is already in use, so it stays off there.
    BoundedThreadingTCPServer.allow_reuse_address = sys.platform != "win32"
    BoundedThreadingTCPServer.daemon_threads = True

    server_cfg = active_ctx.config.get_server_config() if active_ctx else _FALLBACK_SERVER_CFG
    env_port = os.environ.get("VIZ_PORT", "").strip()
    env_host = os.environ.get("VIZ_HOST", "").strip()
    final_port = port if port is not None else (int(env_port) if env_port.isdigit() else server_cfg["port"])
    final_host = host if host is not None else (env_host or ("0.0.0.0" if mgr.mode == "web" else server_cfg["host"]))
    web_mode = mgr.mode == "web" and mgr.web_config is not None
    max_workers = mgr.web_config.max_workers if web_mode else 32
    max_per_client = mgr.web_config.max_concurrent_per_client if web_mode else 0

    try:
        httpd = BoundedThreadingTCPServer(
            (final_host, final_port),
            SandboxRequestHandler,
            max_workers=max_workers,
            max_per_client=max_per_client,
        )
    except OSError as exc:
        if exc.errno not in (errno.EADDRINUSE, 10048):  # 10048 = WSAEADDRINUSE
            raise
        suggestion = _next_free_port(final_host, final_port + 1)
        launcher = "run.bat" if sys.platform == "win32" else "./run.sh"
        hub_desc = str(active_ctx.base_dir) if active_ctx else "standalone workspace"
        sys.stderr.write(
            f"\nERROR: port {final_port} on {final_host} is already in use, probably by another viz server.\n"
            f"Nothing was started. Anything answering at http://{final_host}:{final_port} is that other server,\n"
            f"not this hub ({hub_desc}).\n"
        )
        if suggestion:
            sys.stderr.write(f"Start on a free port instead:  {launcher} {suggestion}\n\n")
        sys.exit(1)

    # Start background daemons (web ephemeral reaper + hub auto-sync, or local daily auto-updater)
    if mgr.mode == "web":
        if mgr.web_store is not None:
            mgr.web_store.start()
        if mgr.web_scheduler is not None:
            mgr.web_scheduler.start()
    elif mgr.mode == "local" and getattr(mgr, "local_auto_updater", None) is not None:
        mgr.local_auto_updater.start()
    if getattr(mgr, "indicators", None) is not None:
        mgr.indicators.start_maintenance()

    # Warm up Parquet cache in background thread when an active hub is present
    if active_ctx is not None:
        def _warmup_background(ctx_to_warm: HubContext):
            try:
                ctx_to_warm.loader.cache_mgr.warmup_cache()
            except Exception as exc:
                logger.warning("Background cache warmup error: %s", exc)

        threading.Thread(target=_warmup_background, args=(active_ctx,), daemon=True).start()

    if threading.current_thread() is threading.main_thread():
        def _on_sigterm(_signum, _frame):
            threading.Thread(target=httpd.shutdown, daemon=True).start()

        try:
            signal.signal(signal.SIGTERM, _on_sigterm)
        except (ValueError, OSError):
            pass

    hub_banner = (
        f"{active_ctx.display_label}" + (f" ({active_ctx.base_dir})" if mgr.mode == "local" else "")
        if active_ctx is not None
        else ("Public hubs auto-syncing (web mode)" if mgr.mode == "web" else "None (open UI to connect a local hub)")
    )

    with httpd:
        print(f"\n========================================================")
        print(f"  viz — Hubverse Visualization & Evaluation Server")
        print(f"  Mode:    {mgr.mode}")
        print(f"  URL:     http://{final_host}:{final_port}")
        print(f"  Hub:     {hub_banner}")
        print(f"  Data:    {mgr.data_dir}")
        print(f"  Engine:  Polars (Vectorized SIMD) + Parquet Acceleration")
        print(f"  Serving: {NEXT_DIR}")
        print(f"  Press Ctrl+C to terminate.")
        print(f"========================================================\n", flush=True)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nShutting down server...")
        finally:
            if mgr.mode == "web":
                if mgr.web_scheduler is not None:
                    mgr.web_scheduler.stop()
                if mgr.web_store is not None:
                    mgr.web_store.stop()
            elif mgr.mode == "local" and getattr(mgr, "local_auto_updater", None) is not None:
                mgr.local_auto_updater.stop()
            httpd.server_close()


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="viz — Hubverse Forecast Visualizer & Evaluator")
    parser.add_argument("--hub", action="append", default=None, help="Path to a local Hubverse hub (repeatable)")
    parser.add_argument("--port", type=int, default=None, help="Port to bind (default from config or 8501)")
    parser.add_argument("--host", type=str, default=None, help="Host interface (default: 127.0.0.1)")
    parser.add_argument("--mode", choices=["local", "web"], default=None, help="Runtime mode: local (default) or web")
    parser.add_argument("--data-dir", type=str, default=None, help="Override directory for workspace & caches")
    parser.add_argument("--no-auto-hub", action="store_true", help="Do not auto-register an enclosing parent hub")
    parser.add_argument("-v", "--verbose", action="store_true", default=None, help="Log HTTP requests and diagnostic info to the terminal")
    args = parser.parse_args()
    run_server(
        port=args.port,
        host=args.host,
        hubs=args.hub,
        mode=args.mode,
        data_dir=args.data_dir,
        no_auto_hub=args.no_auto_hub,
        verbose=args.verbose,
    )
