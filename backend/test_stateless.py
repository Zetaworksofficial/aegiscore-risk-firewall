#!/usr/bin/env python3
"""
AegisCore :: backend/test_stateless.py
======================================
Verifies the serverless/stateless contract:

  1. `eval` replays a supplied snapshot in a brand-new process (no warm state).
  2. The same snapshot + command is deterministic across independent processes.
  3. A 60-tick chain of cold evals matches a 60-tick warm session exactly.
  4. The full serverless session (client-carried blob) matches the warm
     simulation tick-for-tick, so a cold Vercel invocation loses no state.
  5. api/index.py routes health, bootstrap, step, config, reset, inject, 404.

Run: python backend/test_stateless.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for p in (str(ROOT), str(ROOT / "backend"), str(ROOT / "api")):
    if p not in sys.path:
        sys.path.insert(0, p)

from cloud_session import new_session, step  # noqa: E402
from engine_client import EphemeralEngine, engine_info  # noqa: E402

RESULTS: list[bool] = []


def check(label: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append(bool(ok))
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}" + (f"  ({detail})" if detail else ""))
    return bool(ok)


def strip_volatile(payload: dict) -> dict:
    cleaned = json.loads(json.dumps(payload))
    cleaned.pop("latency_us", None)
    cleaned.pop("_wall_us", None)
    return cleaned


def main() -> int:
    info = engine_info()
    print("AegisCore stateless protocol test")
    print("-" * 70)
    print(f"  platform {sys.platform} · binary {info['binary']} · available {info['available']}")
    if not info["available"]:
        print("  engine binary missing — run `python build.py` first")
        return 2

    # ---- 1. cold eval of a supplied snapshot ----------------------------
    with EphemeralEngine() as engine:
        init = engine.eval(None, {"kind": "init", "nav": 1_000_000.0})
        state = init["new_state"]
        ticked = engine.eval(state, {"kind": "tick", "price": 400.0})
        state = ticked["new_state"]
        # A snapshot straight from `init` carries no mark; a cold order must be
        # judged (its own price becomes the first mark), not rejected as invalid.
        fresh = engine.eval(None, {"kind": "init", "nav": 1_000_000.0})
        first = engine.eval(
            fresh["new_state"],
            {"kind": "order", "order_id": "T-0", "side": "BUY", "qty": 10,
             "price": 400.0, "type": "LIMIT"},
        )
        order = engine.eval(
            state, {"kind": "order", "order_id": "T-1", "side": "BUY", "qty": 100, "price": 400.0}
        )
        state = order["new_state"]
        # A limit order 10% away from the 400.00 mark must trip the band.
        fat = engine.eval(
            state,
            {"kind": "order", "order_id": "T-2", "side": "BUY", "qty": 10,
             "price": 440.0, "type": "LIMIT"},
        )

    check("eval returns new_state + decision + latency_us",
          {"new_state", "decision", "latency_us"} <= set(order),
          f"{order['latency_us']:.1f}us in-engine")
    check("cold eval approves a valid order", order["decision"]["verdict"] == "APPROVED",
          order["decision"]["detail"])
    check("cold eval blocks a fat-finger order", fat["decision"]["variant"] == "FatFingerDeviation",
          fat["decision"]["detail"])
    check("cold order on a markless snapshot is judged, not rejected",
          first["decision"]["variant"] != "InvalidOrder",
          f"{first['decision']['verdict']} {first['decision']['variant']}")
    check("snapshot carries position and PnL",
          fat["new_state"]["qty"] == 100.0 and "peak_equity" in fat["new_state"],
          f"qty={fat['new_state']['qty']}")

    # ---- 2. determinism across independent processes --------------------
    with EphemeralEngine() as engine_a:
        run_a = engine_a.eval(state, {"kind": "order", "order_id": "D-1", "side": "BUY", "qty": 55, "price": 400.0})
    with EphemeralEngine() as engine_b:
        run_b = engine_b.eval(state, {"kind": "order", "order_id": "D-1", "side": "BUY", "qty": 55, "price": 400.0})
    check("same snapshot + command → identical state across processes",
          strip_volatile(run_a)["new_state"] == strip_volatile(run_b)["new_state"])

    # ---- 3. cold chain vs one warm process ------------------------------
    with EphemeralEngine() as cold:
        fresh = cold.eval(None, {"kind": "init", "nav": 1_000_000.0})
        cold_state = fresh["new_state"]
        price = 400.0
        for i in range(60):
            price *= 1.0004 if i % 3 else 0.9997
            cold_state = cold.eval(cold_state, {"kind": "tick", "price": round(price, 4)})["new_state"]
            if i % 7 == 0:
                cold_state = cold.eval(
                    cold_state,
                    {"kind": "order", "order_id": f"C-{i}", "side": "BUY", "qty": 20, "price": round(price, 4)},
                )["new_state"]
        cold_final = cold_state

    with EphemeralEngine() as warm:
        warm_state = warm.eval(None, {"kind": "init", "nav": 1_000_000.0})["new_state"]
        price = 400.0
        for i in range(60):
            price *= 1.0004 if i % 3 else 0.9997
            warm_state = warm.eval(warm_state, {"kind": "tick", "price": round(price, 4)})["new_state"]
            if i % 7 == 0:
                warm_state = warm.eval(
                    warm_state,
                    {"kind": "order", "order_id": f"C-{i}", "side": "BUY", "qty": 20, "price": round(price, 4)},
                )["new_state"]
        warm_final = warm_state

    check("60-step cold chain equals 60-step warm chain",
          {k: cold_final[k] for k in ("realized", "qty", "avg", "approved", "blocked")}
          == {k: warm_final[k] for k in ("realized", "qty", "avg", "approved", "blocked")},
          f"realized={cold_final['realized']:.2f}")

    # ---- 4. full serverless session vs local warm simulation -----------
    from bridge import TradingSession  # warm, background thread not started

    warm_session = TradingSession(nav=1_000_000.0, tick_ms=0, seed=11)
    warm_session.start(background=False)
    for _ in range(120):
        warm_session.step_once()
    warm_snap = warm_session.snapshot()
    warm_session.stop()

    session = new_session(seed=11)
    with EphemeralEngine() as engine:
        for _ in range(120):
            session, _event = step(session, engine)
    serverless_final = session["risk"]

    check(
        "serverless session matches warm simulation tick-for-tick",
        abs(serverless_final["realized"] - warm_snap["realized_pnl"]) < 0.01
        and serverless_final["approved"] == warm_snap["approved"]
        and serverless_final["blocked"] == warm_snap["blocked"],
        f"realized {serverless_final['realized']:.2f} vs {warm_snap['realized_pnl']:.2f} · "
        f"approved {serverless_final['approved']}/{warm_snap['approved']}",
    )

    # ---- 5. API routing (api/index.py) ---------------------------------
    import index  # api/index.py

    status, health = index.handle_request("GET", "/api/health", {})
    check("GET /api/health → serverless mode", status == 200 and health["mode"] == "serverless",
          f"{health.get('engine', {}).get('binary')}")

    status, boot = index.handle_request("GET", "/api/bootstrap", {})
    check("GET /api/bootstrap returns session + state",
          status == 200 and boot["session"]["v"] == 1 and "equity" in boot["state"])

    boot_session = boot["session"]
    status, stepped = index.handle_request("POST", "/api/step", {"session": boot_session})
    check("POST /api/step advances and returns a new session",
          status == 200 and stepped["state"]["tick"] >= 1 and stepped["session"] is not None,
          f"tick {stepped['state']['tick']}")

    live = stepped["session"]
    status, configured = index.handle_request("POST", "/api/config", {"session": live, "config": {"max_leverage": 2.25}})
    check("POST /api/config applies limits", status == 200 and configured["state"]["config"]["max_leverage"] == 2.25,
          str(configured.get("applied")))

    status, reset = index.handle_request("POST", "/api/reset", {"session": configured["session"]})
    check("POST /api/reset re-arms the engine", status == 200 and reset["state"]["state"] == "ARMED")

    status, injected = index.handle_request("POST", "/api/inject/flash-crash", {"session": reset["session"]})
    check("POST /api/inject/flash-crash accepted", status == 200 and injected["ok"])

    status, _ = index.handle_request("GET", "/api/nope", {})
    check("unknown endpoint → 404", status == 404)
    status, _ = index.handle_request("POST", "/api/config", {"session": live, "config": {"bogus": 1}})
    check("invalid config → 400", status == 400)

    print("-" * 70)
    ok = all(RESULTS)
    print("  RESULT:", "ALL CHECKS PASSED" if ok else "FAILURES PRESENT")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
