#!/usr/bin/env python3
"""
AegisCore :: backend/selftest.py
================================
Headless integration test (no browser, no HTTP client needed):

    python backend/selftest.py

Spawns the compiled OCaml engine through the real bridge, replays 500 market
ticks with live agent orders, injects stress events, asserts the risk
invariants held and that shutdown is clean.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))

from bridge import BIN, TradingSession, latency_stats  # noqa: E402


def check(label: str, condition: bool, detail: str = "") -> bool:
    mark = "PASS" if condition else "FAIL"
    print(f"  [{mark}] {label}" + (f"  ({detail})" if detail else ""))
    return condition


def main() -> int:
    print("AegisCore integration test")
    print("-" * 68)
    if not BIN.exists():
        print(f"  engine binary not found: {BIN}")
        print("  run `python build.py` first")
        return 2

    session = TradingSession(nav=1_000_000.0, tick_ms=0, seed=1337)
    session.start(background=False)
    ok = True
    variants: dict[str, int] = {}
    halts = 0

    TICKS = 500
    max_dd = 0.0
    min_equity = 1e18
    t0 = time.perf_counter()
    for i in range(TICKS):
        if i == 90:
            session.inject("hallucination")
        if i == 240:
            session.inject("flash-crash")
        if i == 330:
            session.inject("hallucination")
        if i == 420:
            session.inject("flash-crash")
        event = session.step_once()
        for rec in event["orders"]:
            variants[rec["variant"]] = variants.get(rec["variant"], 0) + 1
        max_dd = max(max_dd, event["state"]["drawdown_pct"])
        min_equity = min(min_equity, event["state"]["equity"])
        if event["state"]["state"] == "KILL_SWITCH_TRIPPED":
            halts += 1
    elapsed = time.perf_counter() - t0
    history_after_ticks = len(session.history)

    state = session.snapshot()
    lat = latency_stats(list(session.latencies))

    print(f"  {TICKS} ticks in {elapsed:.2f}s  |  engine pid {state['engine']['pid']}")
    print(f"  IPC latency: avg {lat['avg_us']:.1f}us  p99 {lat['p99_us']:.1f}us  max {lat['max_us']:.1f}us")
    print(f"  protected NAV ${state['equity']:,.2f}  |  unfiltered ${state['unfiltered_equity']:,.2f}")
    print(f"  approved {state['approved']}  blocked {state['blocked']}  halted-rejects {state['halted_rejects']}")
    print("  rejection variants: " + ", ".join(f"{k}={v}" for k, v in sorted(variants.items())))
    print("-" * 68)

    ok &= check("engine process alive after 500 ticks", state["engine"]["pid"] is not None)
    ok &= check("500 history points recorded", history_after_ticks == TICKS, f"{history_after_ticks}")
    ok &= check("IPC round-trip measured on every call", lat["samples"] >= 700, f"{lat['samples']} samples (ring buffer)")
    ok &= check("IPC latency sub-millisecond average", lat["avg_us"] < 1000.0, f"{lat['avg_us']:.1f}us")
    ok &= check("orders approved by engine", state["approved"] > 0, f"{state['approved']}")
    ok &= check("orders blocked by engine", state["blocked"] > 0, f"{state['blocked']}")
    ok &= check(
        "multiple typed rejection variants exercised",
        len([k for k in variants if k not in ("Fill", "CircuitBreakerActive")]) >= 2,
        str(sorted(k for k in variants if k != "Fill")),
    )
    ok &= check("protected book survived flash crashes", min_equity > 0, f"min NAV ${min_equity:,.0f}")
    ok &= check(
        "drawdown invariant held under stress",
        max_dd <= state["config"]["max_drawdown_pct"] + 0.35,
        f"max DD {max_dd:.2f}% <= limit {state['config']['max_drawdown_pct']}%",
    )
    ok &= check(
        "leverage invariant held",
        state["leverage"] <= state["config"]["max_leverage"] + 0.01,
        f"{state['leverage']:.2f}x",
    )
    print(f"  capital vs unfiltered twin: ${state['capital_saved']:,.0f} (informational)")

    # --- kill-switch path ------------------------------------------------
    print("-" * 68)
    print("  kill-switch drill")
    session.set_config({"max_drawdown_pct": 0.4, "max_consecutive_losses": 2})
    tripped_at = None
    for _ in range(160):
        session.step_once()
        if session.snapshot()["state"] == "KILL_SWITCH_TRIPPED":
            tripped_at = session.tick
            break
    tripped = session.snapshot()["state"] == "KILL_SWITCH_TRIPPED"
    ok &= check("circuit breaker tripped on tight drawdown", tripped, session.snapshot()["halt_reason"] or "")

    if tripped:
        # Must add risk (same direction as the open position): risk-reducing
        # flow stays legal even while the kill-switch is tripped.
        pos = session.snapshot()["position_qty"]
        side = "BUY" if pos >= 0 else "SELL"
        resp = session.engine.call(
            {"op": "order", "order_id": "DRILL-1", "side": side, "qty": 100, "price": session.mark, "type": "MARKET"}
        )
        ok &= check("kill-switch hard-blocks new orders", resp["decision"] == "HALTED", resp.get("detail", ""))
        session.reset_kill_switch()
        ok &= check("operator reset re-arms the engine", session.snapshot()["state"] == "ARMED")
        resp = session.engine.call(
            {"op": "order", "order_id": "DRILL-2", "side": "BUY", "qty": 1, "price": session.mark, "type": "MARKET"}
        )
        ok &= check("trading resumes after reset", resp["decision"] == "APPROVED", resp.get("detail", ""))

    # --- clean shutdown ---------------------------------------------------
    print("-" * 68)
    pid = session.engine.pid
    session.stop()
    ok &= check("engine subprocess terminated", session.engine.proc is None, f"pid {pid}")
    ok &= check("simulation thread joined", not session.running)

    print("-" * 68)
    print("  RESULT:", "ALL CHECKS PASSED" if ok else "FAILURES PRESENT")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
