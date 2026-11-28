"""
AegisCore :: backend/cloud_session.py
=====================================
Stateless session core for serverless deployments.

Every HTTP request carries the whole session (market, agent, twin and the
OCaml risk snapshot). The handler spawns the engine, replays exactly one tick
through stateless `eval` calls, and hands back the new session. Nothing is
stored server-side, so any invocation on any instance produces the same result
for the same input session — cold start or not.

The returned `state` payload mirrors bridge.TradingSession.snapshot() so the
same frontend renders both modes.
"""

from __future__ import annotations

import time
from typing import Any, Dict, Optional, Tuple

from agent_sim import CALM, DEFAULT_CONFIG, MarketSim, QuantAgent, UnfilteredAgent
from engine_client import EphemeralEngine, engine_info

SESSION_VERSION = 1
MAX_LAT_SAMPLES = 40

Event = Dict[str, Any]
Session = Dict[str, Any]


# ---------------------------------------------------------------------------
# Session construction / validation
# ---------------------------------------------------------------------------


def new_session(seed: int = 7, nav: float = 1_000_000.0) -> Session:
    market = MarketSim(seed=seed)
    agent = QuantAgent(seed=seed)
    twin = UnfilteredAgent(nav)
    return {
        "v": SESSION_VERSION,
        "seed": market.seed,
        "nav": nav,
        "tick": 0,
        "risk": None,
        "market": market.to_dict(),
        "agent": agent.to_dict(),
        "twin": twin.to_dict(),
        "lat": [],
        "started": time.time(),
        "resets": 0,
    }


def normalize(session: Optional[dict], seed: int = 7) -> Session:
    """Accept a client-supplied session defensively."""
    if not isinstance(session, dict) or session.get("v") != SESSION_VERSION:
        return new_session(seed=seed)
    required = ("market", "agent", "twin")
    if any(not isinstance(session.get(key), dict) for key in required):
        return new_session(seed=seed)
    session.setdefault("risk", None)
    session.setdefault("lat", [])
    session.setdefault("tick", 0)
    session.setdefault("resets", 0)
    session.setdefault("started", time.time())
    if not isinstance(session["lat"], list):
        session["lat"] = []
    return session


def _latency_block(values: list[float]) -> dict:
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


# ---------------------------------------------------------------------------
# Engine snapshot plumbing
# ---------------------------------------------------------------------------


def ensure_risk(engine: EphemeralEngine, session: Session) -> None:
    if session.get("risk") is None:
        resp = engine.eval(None, {"kind": "init", "nav": session["nav"], "config": DEFAULT_CONFIG})
        session["risk"] = resp["new_state"]


def state_payload(telemetry: dict, session: Session, twin: UnfilteredAgent) -> dict:
    protected = float(telemetry.get("equity", session["nav"]))
    reckless = twin.equity(float(telemetry.get("mark", 0.0)))
    agent = QuantAgent.from_dict(session["agent"])
    info = engine_info()
    return {
        "mode": "serverless",
        "tick": int(telemetry.get("tick", session.get("tick", 0))),
        "tick_ms": int(session.get("tick_ms", 220)),
        "initial_nav": float(telemetry.get("initial_nav", session["nav"])),
        "mark": round(float(telemetry.get("mark", 0.0)), 4),
        "regime": telemetry.get("regime", CALM),
        "state": telemetry.get("state", "ARMED"),
        "halt_reason": telemetry.get("halt_reason"),
        "equity": round(protected, 2),
        "unfiltered_equity": round(reckless, 2),
        "capital_saved": round(protected - reckless, 2),
        "drawdown_pct": round(float(telemetry.get("drawdown_pct", 0.0)), 3),
        "consecutive_losses": int(telemetry.get("consecutive_losses", 0)),
        "leverage": round(float(telemetry.get("leverage", 0.0)), 3),
        "gross_exposure": round(float(telemetry.get("gross_exposure", 0.0)), 2),
        "net_exposure": round(float(telemetry.get("net_exposure", 0.0)), 2),
        "position_qty": float(telemetry.get("position_qty", 0.0)),
        "position_avg": round(float(telemetry.get("position_avg", 0.0)), 3),
        "realized_pnl": round(float(telemetry.get("realized_pnl", 0.0)), 2),
        "unrealized_pnl": round(float(telemetry.get("unrealized_pnl", 0.0)), 2),
        "approved": int(telemetry.get("approved", 0)),
        "blocked": int(telemetry.get("blocked", 0)),
        "halted_rejects": int(telemetry.get("halted_rejects", 0)),
        "wins": int(telemetry.get("wins", 0)),
        "losses": int(telemetry.get("losses", 0)),
        "resets": int(telemetry.get("resets", 0)),
        "history_points": 0,
        "markers": 0,
        "config": telemetry.get("config", DEFAULT_CONFIG),
        "latency": _latency_block(session.get("lat", [])),
        "engine": {
            "binary": info["binary"] or "aegis_firewall_linux",
            "pid": None,
            "protocol": "NDJSON eval (stateless)",
            "starts": 0,
            "compiler": "ocamlopt (native, static)",
        },
        "agent": {
            "orders_sent": agent.orders_sent,
            "fills": twin.fills,
            "burst_active": agent.burst_ticks > 0,
            "unfiltered_equity": round(reckless, 2),
            "unfiltered_orders": twin.orders,
            "blown": twin.blown,
        },
        "risk_events": [],
        "log": [],
        "uptime_s": round(time.time() - float(session.get("started", time.time())), 1),
        "error": None,
    }


def _record_latency(session: Session, samples: list[float]) -> None:
    values = list(session.get("lat", [])) + samples
    session["lat"] = values[-MAX_LAT_SAMPLES:]


# ---------------------------------------------------------------------------
# Transitions
# ---------------------------------------------------------------------------


def step(session: Session, engine: EphemeralEngine) -> Tuple[Session, Event]:
    """Advance exactly one tick. Pure with respect to the passed session."""
    session = normalize(session, seed=int(session.get("seed", 7)))
    ensure_risk(engine, session)

    market = MarketSim.from_dict(session["market"])
    agent = QuantAgent.from_dict(session["agent"])
    twin = UnfilteredAgent.from_dict(session["twin"])

    price = market.step()
    tick_resp = engine.eval(session["risk"], {"kind": "tick", "price": round(price, 4)})
    risk = tick_resp["new_state"]
    telemetry = tick_resp["telemetry"]
    latencies = [float(tick_resp.get("latency_us", 0.0))]

    position = float(telemetry.get("position_qty", 0.0))
    avg = float(telemetry.get("position_avg", 0.0))
    nav = float(telemetry.get("equity", session["nav"]))
    halted = telemetry.get("state") == "KILL_SWITCH_TRIPPED"

    proposals = agent.decide(
        tick=int(telemetry.get("tick", session.get("tick", 0) + 1)),
        price=price,
        pos_qty=position,
        pos_avg=avg,
        nav=nav,
        regime=telemetry.get("regime", CALM),
        consecutive_losses=int(telemetry.get("consecutive_losses", 0)),
        halted=halted,
    )

    records: list[dict] = []
    markers: list[dict] = []
    for order in proposals:
        resp = engine.eval(
            risk,
            {
                "kind": "order",
                "order_id": order.order_id,
                "side": order.side,
                "qty": order.qty,
                "price": order.price,
                "type": order.kind,
            },
        )
        risk = resp["new_state"]
        telemetry = resp["telemetry"]
        latencies.append(float(resp.get("latency_us", 0.0)))
        twin.apply(order, price)

        decision = resp.get("decision") or {}
        verdict = decision.get("verdict", "ERROR")
        if verdict != "APPROVED":
            agent.note_rejection(decision.get("variant", ""))

        record = {
            "seq": int(telemetry.get("tick", 0)) * 100 + len(records),
            "tick": int(telemetry.get("tick", 0)),
            "order_id": order.order_id,
            "side": order.side,
            "qty": order.qty,
            "price": round(order.price, 2),
            "kind": order.kind,
            "intent": order.intent,
            "tag": order.tag,
            "decision": verdict,
            "variant": decision.get("variant", ""),
            "detail": decision.get("detail", ""),
            "latency_us": round(float(resp.get("latency_us", 0.0)), 1),
            "equity": round(float(telemetry.get("equity", nav)), 2),
            "mark": round(price, 4),
            "regime": telemetry.get("regime", CALM),
        }
        records.append(record)
        if verdict != "APPROVED":
            markers.append({"t": record["tick"], "equity": record["equity"], "detail": record["detail"]})

    session["risk"] = risk
    session["market"] = market.to_dict()
    session["agent"] = agent.to_dict()
    session["twin"] = twin.to_dict()
    session["tick"] = int(telemetry.get("tick", session.get("tick", 0) + 1))
    _record_latency(session, latencies)

    protected = float(telemetry.get("equity", nav))
    point = {
        "t": session["tick"],
        "protected": round(protected, 2),
        "unfiltered": round(twin.equity(price), 2),
        "dd": round(float(telemetry.get("drawdown_pct", 0.0)), 3),
        "mark": round(price, 4),
        "regime": telemetry.get("regime", CALM),
        "state": telemetry.get("state", "ARMED"),
        "blocked": len(markers),
        "approved": len(records) - len(markers),
    }

    event = {
        "state": state_payload(telemetry, session, twin),
        "point": point,
        "orders": records,
        "markers": markers,
    }
    return session, event


def snapshot(session: Session, engine: EphemeralEngine) -> Tuple[Session, dict]:
    """No-op telemetry read (used for bootstrap / inject responses)."""
    session = normalize(session, seed=int(session.get("seed", 7)))
    ensure_risk(engine, session)
    resp = engine.eval(session["risk"], {"kind": "noop"})
    session["risk"] = resp["new_state"]
    twin = UnfilteredAgent.from_dict(session["twin"])
    return session, state_payload(resp["telemetry"], session, twin)


def apply_config(session: Session, patch: dict, engine: EphemeralEngine) -> Tuple[Session, dict, dict]:
    session = normalize(session, seed=int(session.get("seed", 7)))
    ensure_risk(engine, session)
    clean: dict[str, float | int] = {}
    numeric = {"max_order_pct", "max_deviation_pct", "max_leverage", "max_drawdown_pct", "fee_bps"}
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
        return session, {"ok": False, "error": "no valid risk parameters supplied"}, {}
    resp = engine.eval(session["risk"], {"kind": "config", "config": clean})
    session["risk"] = resp["new_state"]
    twin = UnfilteredAgent.from_dict(session["twin"])
    return session, {"ok": True, "applied": clean}, state_payload(resp["telemetry"], session, twin)


def reset(session: Session, engine: EphemeralEngine) -> Tuple[Session, dict]:
    session = normalize(session, seed=int(session.get("seed", 7)))
    ensure_risk(engine, session)
    resp = engine.eval(session["risk"], {"kind": "reset"})
    session["risk"] = resp["new_state"]
    session["resets"] = int(session.get("resets", 0)) + 1
    twin = UnfilteredAgent.from_dict(session["twin"])
    return session, state_payload(resp["telemetry"], session, twin)


def inject(session: Session, kind: str, engine: EphemeralEngine) -> Tuple[Session, dict, dict]:
    session = normalize(session, seed=int(session.get("seed", 7)))
    market = MarketSim.from_dict(session["market"])
    agent = QuantAgent.from_dict(session["agent"])
    if kind in ("flash-crash", "flash_crash"):
        market.inject_flash_crash(12)
    elif kind in ("hallucination", "burst"):
        agent.trigger_burst(12)
    else:
        return session, {"ok": False, "error": f"unknown injection '{kind}'"}, {}
    session["market"] = market.to_dict()
    session["agent"] = agent.to_dict()
    session, state = snapshot(session, engine)
    return session, {"ok": True, "kind": kind}, state
