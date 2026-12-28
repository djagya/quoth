"""The memory page and its read-only API, behind Cloudflare Access or on loopback.

With an AccessVerifier every request except ``GET /health`` must carry a valid Access token;
without one the server binds loopback only (development). Only a fixed route table is
dispatched, and the page is three fixed files. Every response carries the same strict headers
(no-store, CSP self only, no framing, no referrer), errors included. No request body is logged.
"""
from __future__ import annotations

import json
import re
import sys
import threading
from http import HTTPStatus
from pathlib import Path
from socketserver import ThreadingMixIn
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

from ..assets import memory_page_dir
from .access import AccessDenied, AccessVerifier
from .memory import MemoryViewError, MemoryViews

PREFIX = "/api/memory/v1"
CLAIM_PATH = re.compile(r"^/memory/claims/([1-9][0-9]{0,11})$")
CORE_VERSION_PATH = re.compile(r"^/memory/core/versions/([1-9][0-9]{0,11})$")
MEMORY_FILTERS = frozenset(("status", "kind", "authority", "q", "added", "review", "offset", "limit"))
MAX_BODY = 65536
MAX_HTTP_REQUESTS = 8
PAGES = {"/": "index.html", "/boot.js": "boot.js", "/control.css": "control.css"}
CONTENT_TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
                 ".css": "text/css; charset=utf-8"}
HEADERS = [("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff"),
           ("Content-Security-Policy",
            "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"),
           ("Referrer-Policy", "no-referrer")]


LOOPBACK_HOSTS = {"127.0.0.1", "localhost"}


class APIError(Exception):
    def __init__(self, status: int, code: str):
        self.status, self.code = status, code


class ControlApp:
    def __init__(self, *, access: AccessVerifier | None = None, memory: MemoryViews | None = None):
        self.access = access
        # Read-only memory views (ledger, core, ask, episodes, health); each source is optional
        # and reports itself unconfigured instead of guessing.
        self.memory = memory or MemoryViews()

    @staticmethod
    def _body(env: dict, allowed: set[str], optional: frozenset[str] | set[str] = frozenset()) -> dict:
        if env.get("CONTENT_TYPE", "").split(";")[0].strip() != "application/json":
            raise APIError(400, "invalid_content_type")
        try:
            length = int(env.get("CONTENT_LENGTH") or "0")
        except ValueError:
            raise APIError(400, "invalid_length") from None
        if length > MAX_BODY:
            raise APIError(413, "too_large")
        if length <= 0:
            raise APIError(400, "invalid_body")
        try:
            body = json.loads(env["wsgi.input"].read(length))
        except (ValueError, UnicodeError):
            raise APIError(400, "invalid_body") from None
        if not isinstance(body, dict) or not allowed <= set(body) or set(body) - allowed - optional:
            raise APIError(400, "invalid_fields")
        return body

    def _dispatch(self, method: str, path: str, env: dict):
        if path == "/health" and method == "GET":
            return 200, {"status": "ready"}
        if self.access is not None:
            try:
                self.access.verify(env.get("HTTP_CF_ACCESS_JWT_ASSERTION"))
            except AccessDenied as exc:
                raise APIError(exc.status, exc.code) from None
        elif env.get("HTTP_HOST", "").partition(":")[0].lower() not in LOOPBACK_HOSTS:
            raise APIError(403, "host_not_allowed")  # DNS rebinding: a foreign name pointed at this machine
        if path in PAGES and method == "GET":
            return 200, (memory_page_dir() / PAGES[path]).read_bytes()
        if not path.startswith(PREFIX) or env.get("QUERY_STRING") or not path[len(PREFIX):].startswith("/memory/"):
            raise APIError(404, "not_found")
        try:
            return self._memory(method, path[len(PREFIX):], env)
        except MemoryViewError as exc:
            raise APIError(exc.status, exc.code) from None

    def _memory(self, method: str, route: str, env: dict):
        """Read-only memory routes. POST only carries filters or a query; nothing is written."""
        memory = self.memory
        if route == "/memory/sources" and method == "GET":
            return 200, memory.sources()
        if route == "/memory/claims" and method == "POST":
            return 200, memory.claims(self._body(env, set(), MEMORY_FILTERS))
        match = CLAIM_PATH.fullmatch(route)
        if match and method == "GET":
            return 200, memory.claim(int(match.group(1)))
        if route == "/memory/queue" and method == "GET":
            return 200, memory.queue()
        if route == "/memory/core" and method == "GET":
            return 200, memory.core()
        match = CORE_VERSION_PATH.fullmatch(route)
        if match and method == "GET":
            return 200, memory.core_version(int(match.group(1)))
        if route == "/memory/ask" and method == "POST":
            return 200, memory.ask(self._body(env, {"text"}))
        if route == "/memory/episodes" and method == "POST":
            return 200, memory.episodes(self._body(env, {"query"}, {"k"}))
        if route == "/memory/sidecar" and method == "GET":
            return 200, memory.sidecar_health()
        if route == "/memory/refresh" and method == "GET":
            return 200, memory.refresh()
        raise APIError(404, "not_found")

    def __call__(self, env, start_response):
        path, method = env.get("PATH_INFO", ""), env.get("REQUEST_METHOD", "")
        content_type = "application/json; charset=utf-8"
        try:
            status, value = self._dispatch(method, path, env)
            if isinstance(value, bytes):
                content_type = CONTENT_TYPES[Path(PAGES[path]).suffix]
        except APIError as exc:
            status, value = exc.status, {"error": {"code": exc.code, "retryable": status_retryable(exc.status)}}
        except (ValueError, TypeError, KeyError, TimeoutError):
            status, value = 400, {"error": {"code": "invalid_request", "retryable": False}}
        except Exception:
            status, value = 500, {"error": {"code": "internal_error", "retryable": False}}
        payload = value if isinstance(value, bytes) else b"" if value is None else json.dumps(
            value, ensure_ascii=False, separators=(",", ":")).encode()
        start_response(f"{status} {HTTPStatus(status).phrase}", [
            ("Content-Type", content_type), ("Content-Length", str(len(payload))), *HEADERS])
        return [payload]


def status_retryable(status):
    return status in {429, 503}


class QuietHandler(WSGIRequestHandler):
    timeout = 30  # seconds a client may stay silent before its connection, and its request slot, is closed

    def parse_request(self):
        if self.raw_requestline and not self.raw_requestline.strip():  # a blank request line: http.server would close without a word
            self.requestline, self.command = "", None  # what send_error reads, which parse_request has not set yet
            return self._refuse(HTTPStatus.BAD_REQUEST, "Bad request syntax")
        if not super().parse_request():
            return False
        if self.request_version < "HTTP/1.0":  # HTTP/0.9, and a bare `GET /`
            return self._refuse(HTTPStatus.HTTP_VERSION_NOT_SUPPORTED, "HTTP/0.9 is not supported")
        return True

    def _refuse(self, status, message):
        self.request_version = "HTTP/1.0"  # answer with a status line (a 0.9 reply has no headers to follow)
        self.send_error(status, message)
        return False

    def end_headers(self):
        # Only http.server's own error pages (400, 414, 431, 505) pass here; the app sends HEADERS itself.
        for name, value in HEADERS:
            self.send_header(name, value)
        super().end_headers()

    def log_message(self, format, *args):
        # Never log raw paths, query strings, headers or bodies.
        pass


class BoundedThreadingWSGIServer(ThreadingMixIn, WSGIServer):
    """Threaded WSGI with a hard cap before a request thread is created."""

    daemon_threads = True

    def __init__(self, *args, **kwargs):
        self._request_slots = threading.BoundedSemaphore(MAX_HTTP_REQUESTS)
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address):
        if not self._request_slots.acquire(blocking=False):
            payload = b'{"error":{"code":"server_busy","retryable":true}}'
            response = (b"HTTP/1.1 503 Service Unavailable\r\n"
                        b"Content-Type: application/json; charset=utf-8\r\n" +
                        b"".join(f"{name}: {value}\r\n".encode() for name, value in HEADERS) +
                        b"Connection: close\r\nContent-Length: " + str(len(payload)).encode() +
                        b"\r\n\r\n" + payload)
            try:
                getattr(request, "sendall")(response)
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._request_slots.release()
            raise

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], (TimeoutError, ConnectionError)):  # an idle or vanished client: closed, quietly
            super().handle_error(request, client_address)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._request_slots.release()


def serve(app: ControlApp, host: str = "127.0.0.1", port: int = 17889):
    with make_server(host, port, app, server_class=BoundedThreadingWSGIServer,
                     handler_class=QuietHandler) as server:
        server.serve_forever()
