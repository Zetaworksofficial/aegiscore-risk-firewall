"""
AegisCore :: backend/bridge.py
==============================
Owns the OCaml firewall subprocess, drives the simulation loop, measures exact
IPC round-trip latency and serves the dashboard over REST + Server-Sent Events.

Run:
    python backend/bridge.py                # http://127.0.0.1:3000
    AEGIS_PORT=8787 python backend/bridge.py

The HTTP layer is Python's standard library (http.server) on purpose: zero
third-party packages, so `pip install` can never be the reason a demo fails.
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))

from agent_sim import (  # noqa: E402
    CALM,
    DEFAULT_CONFIG,
    MarketSim,
    Order,
    QuantAgent,
    UnfilteredAgent,
)
from engine_client import EphemeralEngine, engine_info, resolve as resolve_engine  # noqa: E402

_INFO = engine_info()
BIN_NAME = _INFO["binary"] or ("aegis_firewall.exe" if os.name == "nt" else "aegis_firewall_linux")
BIN = Path(_INFO["path"]) if _INFO["path"] else ROOT / BIN_NAME
FRONTEND = ROOT / "frontend"

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".json": "application/json",
}


# ---------------------------------------------------------------------------
# IPC client
# ---------------------------------------------------------------------------


class FirewallProcess:
    """Persistent NDJSON client for the compiled OCaml binary."""

    def __init__(self) -> None:
        self.proc: subprocess.Popen | None = None
        self.lock = threading.Lock()
        self.msg_id = 0
        self.starts = 0
        self.stderr_tail: deque[str] = deque(maxlen=60)

    @property
    def pid(self) -> int | None:
        return self.proc.pid if self.proc and self.proc.poll() is None else None

    def ensure_running(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            return
        # Resolves per platform (aegis_firewall.exe / aegis_firewall_linux) and
        # builds it locally only when it is genuinely missing.
        binary = resolve_engine()
        self.proc = subprocess.Popen(
            [str(binary)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            cwd=str(ROOT),
        )
        self.starts += 1
        threading.Thread(target=self._drain_stderr, args=(self.proc,), daemon=True).start()

    def _drain_stderr(self, proc: subprocess.Popen) -> None:
        if proc.stderr is None:
            return
        for line in proc.stderr:
            line = line.strip()
            if line:
                self.stderr_tail.append(line)

    def call(self, payload: dict) -> dict:
        """Send one request, read one response, return it with `_ipc_us` set."""
        with self.lock:
            self.ensure_running()
            assert self.proc is not None
            assert self.proc.stdin is not None and self.proc.stdout is not None
            self.msg_id += 1
            payload = dict(payload)
            payload["msg_id"] = self.msg_id
            wire = json.dumps(payload, separators=(",", ":"))
            t0 = time.perf_counter_ns()
            try:
                self.proc.stdin.write(wire + "\n")
                self.proc.stdin.flush()
                line = self.proc.stdout.readline()
            except (BrokenPipeError, OSError) as exc:
                raise RuntimeError(f"IPC pipe failure: {exc}") from exc
            elapsed_us = (time.perf_counter_ns() - t0) / 1000.0
            if not line:
                tail = " | ".join(self.stderr_tail) or "no stderr"
                raise RuntimeError(f"OCaml engine closed the stream ({tail})")
            try:
                resp = json.loads(line)
            except json.JSONDecodeError as exc:
                raise RuntimeError(f"malformed engine response: {line[:200]}") from exc
            resp["_ipc_us"] = elapsed_us
            return resp

    def close(self) -> None:
        proc = self.proc
        self.proc = None
        if proc is None:
            return
        try:
            if proc.poll() is None and proc.stdin is not None:
                proc.stdin.write('{"op":"shutdown"}\n')
                proc.stdin.flush()
                if proc.stdout is not None:
                    proc.stdout.readline()
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    if stream:
                        stream.close()
                except Exception:
                    pass


# ---------------------------------------------------------------------------
# Simulation session
# ---------------------------------------------------------------------------


def latency_stats(values: list[float]) -> dict:
    if not values:
        return {"last_us": 0.0, "avg_us": 0.0, "p99_us": 0.0, "min_us": 0.0, "max_us": 0.0, "samples": 0}
    ordered = sorted(values)
    n = len(ordered)
    return {
        "last_us": round(values[-1], 1),
        "avg_us": round(sum(ordered) / n, 1),
        "p99_us": round(ordered[min(n - 1, int(n * 0.99))], 1),
        "min_us": round(ordered[0], 1),
        "max_us": round(ordered[-1], 1),
        "samples": n,
    }


def stateless_eval(state: dict | None, command: dict) -> dict:
    """Cold-start path used by the serverless handler (api/index.py).

    Spawns the OCaml binary, replays `command` against the supplied risk
    snapshot, and returns `{new_state, decision, latency_us}`. No state survives
    the call, so a Vercel cold start loses nothing.
    """
    with EphemeralEngine() as engine:
        return engine.eval(state, command)


class TradingSession:
    """One live trading session: market -> agent -> OCaml firewall -> tape."""

    def __init__(
        self,
        nav: float = 1_000_000.0,
        tick_ms: int = 220,
        seed: int | None = None,
    ) -> None:
        self.nav = nav
        self.tick_ms = tick_ms
        self.config = dict(DEFAULT_CONFIG)
        self.market = MarketSim(seed=seed)
        self.agent = QuantAgent(seed=seed)
        self.reckless = UnfilteredAgent(nav)
        self.engine = FirewallProcess()

        self.lock = threading.RLock()
        self.history: deque[dict] = deque(maxlen=1500)
        self.tape: deque[dict] = deque(maxlen=300)
        self.blocked_markers: deque[dict] = deque(maxlen=200)
        self.latencies: deque[float] = deque(maxlen=800)
        self.risk_events: deque[dict] = deque(maxlen=80)
        self.subscribers: set[queue.Queue] = set()

        self.running = False
        self.thread: threading.Thread | None = None
        self.started_at = time.time()
        self.last_error: str | None = None
        self.last_tick: dict = {}
        self.tick = 0
        self.mark = self.market.price
        self.blocked_total = 0
        self.approved_total = 0
        self.session_log: deque[str] = deque(maxlen=40)
        self._was_halted = False

    # -- lifecycle ----------------------------------------------------------
    def start(self, background: bool = True) -> None:
        """Attach the engine. `background=False` leaves stepping to the caller
        (used by the headless integration test)."""
        resp = self.engine.call({"op": "init", "nav": self.nav, "config": self.config})
        self.last_tick = resp
        self._log(f"engine online pid={self.engine.pid} nav=${self.nav:,.0f}")
        self.running = True
        self._was_halted = False
        if background:
            self.thread = threading.Thread(target=self._loop, daemon=True, name="aegis-sim")
            self.thread.start()

    def stop(self) -> None:
        self.running = False
        if self.thread is not None:
            self.thread.join(timeout=2.5)
        self.engine.close()
        self._log("engine shutdown")

    def _loop(self) -> None:
        while self.running:
            t0 = time.perf_counter()
            try:
                self.step_once()
            except Exception as exc:  # keep the UI alive and surface the fault
                self.last_error = str(exc)
                self._log(f"error: {exc}")
                time.sleep(0.5)
            elapsed = (time.perf_counter() - t0) * 1000.0
            time.sleep(max(0.0, (self.tick_ms - elapsed) / 1000.0))

    def _log(self, message: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        self.session_log.append(f"{stamp}  {message}")

    # -- one simulation cycle ----------------------------------------------
    def step_once(self) -> dict:
        price = self.market.step()
        tick_resp = self.engine.call({"op": "tick", "price": round(price, 4)})
        self.latencies.append(tick_resp["_ipc_us"])
        self.tick = int(tick_resp.get("tick", self.tick + 1))
        self.mark = price

        nav = float(tick_resp.get("equity", self.nav))
        pos = float(tick_resp.get("position_qty", 0.0))
        avg = float(tick_resp.get("position_avg", 0.0))
        halted = tick_resp.get("state") == "KILL_SWITCH_TRIPPED"

        proposals: list[Order] = self.agent.decide(
            tick=self.tick,
            price=price,
            pos_qty=pos,
            pos_avg=avg,
            nav=nav,
            regime=tick_resp.get("regime", CALM),
            consecutive_losses=int(tick_resp.get("consecutive_losses", 0)),
            halted=halted,
        )

        latest = tick_resp
        records: list[dict] = []
        blocked_this_tick: list[dict] = []

        for order in proposals:
            resp = self.engine.call(
                {
                    "op": "order",
                    "order_id": order.order_id,
                    "side": order.side,
                    "qty": order.qty,
                    "price": order.price,
                    "type": order.kind,
                }
            )
            self.latencies.append(resp["_ipc_us"])
            latest = resp
            self.reckless.apply(order, price)

            decision = resp.get("decision", "ERROR")
            if decision == "APPROVED":
                self.approved_total += 1
            else:
                self.blocked_total += 1
                self.agent.note_rejection(resp.get("variant", ""))
                marker = {
                    "t": self.tick,
                    "equity": round(float(resp.get("equity", nav)), 2),
                    "detail": resp.get("detail", ""),
                }
                self.blocked_markers.append(marker)
                blocked_this_tick.append(marker)

            record = {
                "seq": self.tick * 100 + len(records),
                "tick": self.tick,
                "order_id": order.order_id,
                "side": order.side,
                "qty": order.qty,
                "price": round(order.price, 2),
                "kind": order.kind,
                "intent": order.intent,
                "tag": order.tag,
                "decision": decision,
                "variant": resp.get("variant", ""),
                "detail": resp.get("detail", ""),
                "latency_us": round(resp["_ipc_us"], 1),
                "equity": round(float(resp.get("equity", nav)), 2),
                "mark": round(price, 4),
                "regime": resp.get("regime", CALM),
            }
            with self.lock:
                self.tape.appendleft(record)
            records.append(record)

            if decision == "HALTED":
                self.risk_events.append(
                    {
                        "t": self.tick,
                        "kind": "KILL_SWITCH",
                        "detail": resp.get("detail", ""),
                    }
                )

        protected = float(latest.get("equity", nav))
        reckless_equity = self.reckless.equity(price)
        point = {
            "t": self.tick,
            "protected": round(protected, 2),
            "unfiltered": round(reckless_equity, 2),
            "dd": round(float(latest.get("drawdown_pct", 0.0)), 3),
            "mark": round(price, 4),
            "regime": latest.get("regime", CALM),
            "state": latest.get("state", "ARMED"),
            "blocked": len(blocked_this_tick),
            "approved": len(records) - len(blocked_this_tick),
        }
        with self.lock:
            self.history.append(point)
            self.last_tick = latest

        halted_now = latest.get("state") == "KILL_SWITCH_TRIPPED"
        if halted_now and not self._was_halted:
            self._log(f"KILL-SWITCH TRIPPED: {latest.get('halt_reason')} - awaiting operator reset")
        elif self._was_halted and not halted_now:
            self._log("kill-switch cleared, engine ARMED")
        self._was_halted = halted_now

        event = {
            "state": self.snapshot(),
            "point": point,
            "orders": records,
            "markers": blocked_this_tick,
        }
        self.broadcast("tick", event)
        return event

    # -- pub/sub ------------------------------------------------------------
    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=128)
        with self.lock:
            self.subscribers.add(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self.lock:
            self.subscribers.discard(q)

    def broadcast(self, event: str, payload: dict) -> None:
        wire = f"event: {event}\ndata: {json.dumps(payload, separators=(',', ':'))}\n\n"
        with self.lock:
            targets = list(self.subscribers)
        for q in targets:
            try:
                q.put_nowait(wire)
            except queue.Full:
                pass

    # -- snapshots ----------------------------------------------------------
    def snapshot(self) -> dict:
        with self.lock:
            latest = self.last_tick
            history = list(self.history)
            markers = list(self.blocked_markers)
            lat = latency_stats(list(self.latencies))
        protected = float(latest.get("equity", self.nav))
        reckless = self.reckless.equity(self.mark)
        cfg = latest.get("config", self.config)
        return {
            "tick": self.tick,
            "tick_ms": self.tick_ms,
            "initial_nav": self.nav,
            "mark": round(self.mark, 4),
            "regime": latest.get("regime", CALM),
            "state": latest.get("state", "ARMED"),
            "halt_reason": latest.get("halt_reason"),
            "equity": round(protected, 2),
            "unfiltered_equity": round(reckless, 2),
            "capital_saved": round(protected - reckless, 2),
            "drawdown_pct": round(float(latest.get("drawdown_pct", 0.0)), 3),
            "consecutive_losses": int(latest.get("consecutive_losses", 0)),
            "leverage": round(float(latest.get("leverage", 0.0)), 3),
            "gross_exposure": round(float(latest.get("gross_exposure", 0.0)), 2),
            "net_exposure": round(float(latest.get("net_exposure", 0.0)), 2),
            "position_qty": float(latest.get("position_qty", 0.0)),
            "position_avg": round(float(latest.get("position_avg", 0.0)), 3),
            "realized_pnl": round(float(latest.get("realized_pnl", 0.0)), 2),
            "unrealized_pnl": round(float(latest.get("unrealized_pnl", 0.0)), 2),
            "approved": int(latest.get("approved", 0)),
            "blocked": int(latest.get("blocked", 0)),
            "halted_rejects": int(latest.get("halted_rejects", 0)),
            "wins": int(latest.get("wins", 0)),
            "losses": int(latest.get("losses", 0)),
            "resets": int(latest.get("resets", 0)),
            "history_points": len(history),
            "markers": len(markers),
            "config": cfg,
            "latency": lat,
            "engine": {
                "binary": BIN_NAME,
                "pid": self.engine.pid,
                "protocol": "NDJSON stdin/stdout (warm, persistent)",
                "starts": self.engine.starts,
                "compiler": "ocamlopt (native)",
            },
            "agent": {
                "orders_sent": self.agent.orders_sent,
                "fills": self.reckless.fills,
                "burst_active": self.agent.burst_ticks > 0,
                "unfiltered_equity": round(reckless, 2),
                "unfiltered_orders": self.reckless.orders,
                "blown": self.reckless.blown,
            },
            "risk_events": list(self.risk_events)[-8:],
            "log": list(self.session_log)[-8:],
            "uptime_s": round(time.time() - self.started_at, 1),
            "error": self.last_error,
        }

    def bootstrap(self) -> dict:
        with self.lock:
            history = list(self.history)
            tape = list(self.tape)[:120]
            markers = list(self.blocked_markers)
        return {
            "state": self.snapshot(),
            "history": history,
            "orders": tape,
            "markers": markers,
            "tick_ms": self.tick_ms,
        }

    # -- operator commands --------------------------------------------------
    def set_config(self, patch: dict) -> dict:
        clean: dict[str, float | int] = {}
        numeric = {
            "max_order_pct",
            "max_deviation_pct",
            "max_leverage",
            "max_drawdown_pct",
            "fee_bps",
        }
        integral = {"max_consecutive_losses", "rate_limit", "rate_window"}
        for key, value in (patch or {}).items():
            try:
                if key in numeric:
                    clean[key] = float(value)
                elif key in integral:
                    clean[key] = int(float(value))
            except (TypeError, ValueError):
                continue
        if not clean:
            return {"ok": False, "error": "no valid risk parameters supplied"}
        resp = self.engine.call({"op": "config", "config": clean})
        with self.lock:
            self.last_tick = resp
            merged = resp.get("config")
            if isinstance(merged, dict):
                self.config = merged
        self._log("risk limits updated: " + ", ".join(f"{k}={v}" for k, v in clean.items()))
        self.broadcast("config", {"state": self.snapshot(), "applied": clean})
        return {"ok": True, "applied": clean, "config": self.config}

    def reset_kill_switch(self) -> dict:
        resp = self.engine.call({"op": "reset"})
        with self.lock:
            self.last_tick = resp
        self._log("operator reset: kill-switch cleared, high-water mark rebased")
        detail = "operator reset acknowledged · kill-switch cleared · high-water mark rebased"
        state = self.snapshot()
        self.broadcast("reset", {"state": state, "detail": detail})
        return {"ok": True, "detail": detail, "state": state}

    def inject(self, kind: str) -> dict:
        if kind in ("flash-crash", "flash_crash"):
            self.market.inject_flash_crash(12)
            self._log("stress test: flash crash injected (12 ticks, -1.6%/tick gap regime)")
        elif kind in ("hallucination", "burst"):
            self.agent.trigger_burst(12)
            self._log("stress test: agent hallucination burst armed (12 ticks)")
        else:
            return {"ok": False, "error": f"unknown injection '{kind}'"}
        payload = {"ok": True, "kind": kind, "state": self.snapshot()}
        self.broadcast("inject", payload)
        return payload


# ---------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------

SESSION: TradingSession


class Handler(BaseHTTPRequestHandler):
    server_version = "AegisCore/1.0"
    protocol_version = "HTTP/1.1"

    # quieter logging
    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        if os.environ.get("AEGIS_VERBOSE"):
            super().log_message(fmt, *args)

    # -- helpers ------------------------------------------------------------
    def _send_bytes(self, body: bytes, content_type: str, status: int = 200) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_json(self, payload: dict | list, status: int = 200) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self._send_bytes(body, "application/json; charset=utf-8", status)

    def _read_json(self) -> dict:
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

    def _serve_static(self, path: str) -> None:
        rel = "index.html" if path in ("", "/") else path.lstrip("/")
        target = (FRONTEND / rel).resolve()
        if FRONTEND.resolve() not in target.parents and target != FRONTEND.resolve():
            self._send_bytes(b"forbidden", "text/plain", 403)
            return
        if not target.is_file():
            self._send_bytes(b"not found", "text/plain", 404)
            return
        body = target.read_bytes()
        ctype = CONTENT_TYPES.get(target.suffix.lower(), "application/octet-stream")
        self._send_bytes(body, ctype)

    # -- routes -------------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/api/stream":
            self._stream()
            return
        if path == "/api/state":
            self._send_json(SESSION.snapshot())
            return
        if path == "/api/health":
            self._send_json(
                {
                    "ok": True,
                    "mode": "warm",
                    "engine_pid": SESSION.engine.pid,
                    "running": SESSION.running,
                    "tick": SESSION.tick,
                    "error": SESSION.last_error,
                }
            )
            return
        if path == "/api/history":
            limit = int((parse_qs(parsed.query).get("limit") or ["400"])[0])
            with SESSION.lock:
                data = list(SESSION.history)[-max(1, min(limit, 1500)):]
            self._send_json({"history": data, "markers": list(SESSION.blocked_markers)})
            return
        if path == "/api/orders":
            limit = int((parse_qs(parsed.query).get("limit") or ["120"])[0])
            with SESSION.lock:
                data = list(SESSION.tape)[: max(1, min(limit, 300))]
            self._send_json({"orders": data})
            return
        if path.startswith("/api/"):
            self._send_json({"error": "unknown endpoint"}, 404)
            return
        self._serve_static(path)

    def do_HEAD(self) -> None:  # noqa: N802
        self.do_GET()

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path == "/api/config":
            result = SESSION.set_config(self._read_json())
            self._send_json(result, 200 if result.get("ok") else 400)
            return
        if path == "/api/reset":
            self._send_json(SESSION.reset_kill_switch())
            return
        if path.startswith("/api/inject/"):
            kind = path.rsplit("/", 1)[-1]
            result = SESSION.inject(kind)
            self._send_json(result, 200 if result.get("ok") else 400)
            return
        self._send_json({"error": "unknown endpoint"}, 404)

    # -- SSE ----------------------------------------------------------------
    def _stream(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.close_connection = True
        q = SESSION.subscribe()
        try:
            self.wfile.write(b"retry: 2000\n\n")
            boot = json.dumps(SESSION.bootstrap(), separators=(",", ":"))
            self.wfile.write(f"event: bootstrap\ndata: {boot}\n\n".encode("utf-8"))
            self.wfile.flush()
            while SESSION.running:
                try:
                    message = q.get(timeout=12)
                except queue.Empty:
                    message = ": heartbeat\n\n"
                self.wfile.write(message.encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            SESSION.unsubscribe(q)


def make_server(port: int) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    server.daemon_threads = True
    return server


def main() -> int:
    global SESSION
    port = int(os.environ.get("AEGIS_PORT", "3000"))
    tick_ms = int(os.environ.get("AEGIS_TICK_MS", "220"))
    # Deterministic replay by default so the demo always tells the same risk
    # story; AEGIS_SEED=random yields a fresh market each boot.
    seed_env = os.environ.get("AEGIS_SEED", "7")
    seed = None if seed_env.lower() in ("random", "none", "") else int(seed_env)
    SESSION = TradingSession(tick_ms=tick_ms, seed=seed)

    print("=" * 68)
    print("  AegisCore :: Pre-Trade Risk Firewall & Kill-Switch Engine")
    print("=" * 68)
    print(f"  engine     : {BIN}")
    print(f"  protocol   : NDJSON over stdin/stdout (persistent session)")
    print(f"  dashboard  : http://127.0.0.1:{port}")
    print("  controls   : POST /api/config | /api/reset | /api/inject/<kind>")
    print("  stop       : Ctrl+C")
    print("=" * 68, flush=True)

    try:
        SESSION.start()
    except Exception as exc:
        print(f"[aegiscore] fatal: {exc}")
        return 1

    server = make_server(port)
    try:
        server.serve_forever(poll_interval=0.3)
    except KeyboardInterrupt:
        print("\n[aegiscore] shutting down...")
    finally:
        server.shutdown()
        server.server_close()
        SESSION.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
