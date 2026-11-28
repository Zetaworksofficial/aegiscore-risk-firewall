#!/usr/bin/env python3
"""
AegisCore :: api/dev_server.py
==============================
Run the *serverless* code path locally, without Vercel:

    python api/dev_server.py         # http://127.0.0.1:3001

It serves frontend/ statically and forwards /api/* to the same `handle_request`
function that api/index.py exposes to Vercel, so the deployment behaviour can be
exercised end-to-end before pushing.
"""

from __future__ import annotations

import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
for _path in (str(HERE), str(ROOT), str(ROOT / "backend")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import index  # noqa: E402  (same-directory module)

FRONTEND = ROOT / "frontend"
CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".json": "application/json",
}


class Handler(BaseHTTPRequestHandler):
    server_version = "AegisCore-DevServerless/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        if os.environ.get("AEGIS_VERBOSE"):
            super().log_message(fmt, *args)

    def _send_bytes(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_json(self, status: int, payload: dict) -> None:
        self._send_bytes(status, json.dumps(payload, separators=(",", ":")).encode(), "application/json")

    def _static(self, path: str) -> None:
        rel = "index.html" if path in ("", "/") else path.lstrip("/")
        target = (FRONTEND / rel).resolve()
        if FRONTEND.resolve() not in target.parents and target != FRONTEND.resolve():
            self._send_bytes(403, b"forbidden", "text/plain")
            return
        if not target.is_file():
            self._send_bytes(404, b"not found", "text/plain")
            return
        ctype = CONTENT_TYPES.get(target.suffix.lower(), "application/octet-stream")
        self._send_bytes(200, target.read_bytes(), ctype)

    def _api(self, method: str, path: str, body: dict) -> None:
        try:
            status, payload = index.handle_request(method, path, body)
        except Exception as exc:
            status, payload = 500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:300]}
        self._send_json(status, payload)

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path.startswith("/api/"):
            self._api("GET", path, {})
        else:
            self._static(path)

    def do_HEAD(self) -> None:  # noqa: N802
        self.do_GET()

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        body: dict = {}
        if length > 0:
            try:
                parsed = json.loads(self.rfile.read(length).decode("utf-8"))
                body = parsed if isinstance(parsed, dict) else {}
            except (json.JSONDecodeError, UnicodeDecodeError):
                body = {}
        if path.startswith("/api/"):
            self._api("POST", path, body)
        else:
            self._send_json(404, {"ok": False, "error": "not found"})


def main() -> int:
    port = int(os.environ.get("AEGIS_SERVERLESS_PORT", "3001"))
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    server.daemon_threads = True
    print("=" * 68)
    print("  AegisCore :: serverless code path (local)")
    print("=" * 68)
    print(f"  dashboard : http://127.0.0.1:{port}")
    print("  api       : api/index.py :: handle_request (stateless eval)")
    print("=" * 68, flush=True)
    try:
        server.serve_forever(poll_interval=0.3)
    except KeyboardInterrupt:
        print("\n[aegiscore] stopping dev server")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
