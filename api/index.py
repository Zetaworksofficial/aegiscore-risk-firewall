"""
AegisCore :: api/index.py
=========================
Vercel Python function (zero third-party dependencies).

Deployment is stateless: the browser keeps the session blob and posts it back
with every request, so any invocation on any warm or cold instance reproduces
the exact same risk trajectory. The OCaml engine is still the only component
that decides a verdict — it is invoked through `eval`, which takes the risk
snapshot as an argument.

Routing (see vercel.json):
    /api/*   -> this function
    /        -> frontend/ static assets

Locally, `python api/dev_server.py` runs this exact code path on port 3001.
"""

from __future__ import annotations

import json
import os
import sys
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
for _path in (str(ROOT), str(ROOT / "backend")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from cloud_session import (  # noqa: E402
    apply_config,
    inject,
    new_session,
    normalize,
    reset,
    snapshot,
    step,
)
from engine_client import EphemeralEngine, engine_info  # noqa: E402

TICK_MS = int(os.environ.get("AEGIS_TICK_MS", "220"))
SEED_ENV = os.environ.get("AEGIS_SEED", "7")
try:
    DEFAULT_SEED = int(SEED_ENV)
except ValueError:
    DEFAULT_SEED = 7


def _bootstrap() -> dict:
    session = new_session(seed=DEFAULT_SEED)
    with EphemeralEngine() as engine:
        session, state = snapshot(session, engine)
    state["tick_ms"] = TICK_MS
    return {
        "ok": True,
        "mode": "serverless",
        "tick_ms": TICK_MS,
        "session": session,
        "state": state,
        "history": [],
        "orders": [],
        "markers": [],
    }


def handle_request(method: str, path: str, body: dict) -> tuple[int, dict]:
    """Pure routing layer — also exercised directly by the test suite."""
    path = (path or "/").rstrip("/") or "/"
    method = (method or "GET").upper()

    if path == "/api/health" and method in ("GET", "HEAD"):
        info = engine_info()
        return 200, {
            "ok": info["available"],
            "mode": "serverless",
            "platform": info["platform"],
            "tick_ms": TICK_MS,
            "engine": {
                "binary": info["binary"],
                "protocol": "NDJSON eval (stateless)",
                "available": info["available"],
            },
            "error": None if info["available"] else "engine binary missing from bundle",
        }

    if path in ("/api/bootstrap", "/api/state") and method in ("GET", "HEAD", "POST"):
        try:
            return 200, _bootstrap()
        except Exception as exc:  # surface a safe diagnostic, never a stack trace
            return 500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:300]}

    session = normalize(body.get("session") if isinstance(body, dict) else None, seed=DEFAULT_SEED)

    if path == "/api/step" and method == "POST":
        with EphemeralEngine() as engine:
            session, event = step(session, engine)
        return 200, {"ok": True, "mode": "serverless", "session": session, **event}

    if path == "/api/config" and method == "POST":
        patch = body.get("config") if isinstance(body.get("config"), dict) else body
        with EphemeralEngine() as engine:
            session, result, state = apply_config(session, patch, engine)
        if not result.get("ok"):
            return 400, {"ok": False, "error": result.get("error", "invalid config"), "session": session}
        return 200, {"ok": True, "session": session, "state": state, "applied": result.get("applied", {})}

    if path == "/api/reset" and method == "POST":
        with EphemeralEngine() as engine:
            session, state = reset(session, engine)
        return 200, {
            "ok": True,
            "session": session,
            "state": state,
            "detail": "operator reset acknowledged · kill-switch cleared · high-water mark rebased",
        }

    if path.startswith("/api/inject/") and method == "POST":
        kind = path.rsplit("/", 1)[-1]
        with EphemeralEngine() as engine:
            session, result, state = inject(session, kind, engine)
        if not result.get("ok"):
            return 400, {"ok": False, "error": result.get("error", "unknown injection"), "session": session}
        return 200, {"ok": True, "session": session, "state": state, "kind": kind}

    if path.startswith("/api/"):
        return 404, {"ok": False, "error": f"unknown endpoint {path}"}

    return 404, {
        "ok": False,
        "error": "this function only serves /api/*; static assets are served by the frontend",
    }


class handler(BaseHTTPRequestHandler):
    """Vercel Python runtime entrypoint (BaseHTTPRequestHandler contract)."""

    server_version = "AegisCore-Serverless/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        if os.environ.get("AEGIS_VERBOSE"):
            super().log_message(fmt, *args)

    def _read_body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            value = json.loads(raw.decode("utf-8"))
            return value if isinstance(value, dict) else {}
        except (json.JSONDecodeError, UnicodeDecodeError):
            return {}

    def _send(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _dispatch(self, method: str) -> None:
        parsed = urlparse(self.path)
        body = self._read_body() if method == "POST" else {}
        try:
            status, payload = handle_request(method, parsed.path, body)
        except Exception as exc:
            status, payload = 500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:300]}
        self._send(status, payload)

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_HEAD(self) -> None:  # noqa: N802
        self._dispatch("HEAD")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")
