"""
AegisCore :: backend/agent_sim.py
=================================
Market-data generator + autonomous quant/AI trading agent.

The market model is a regime-switching stochastic walk with explicit CALM,
VOLATILE, FLASH_CRASH and RECOVERY states. The agent is a momentum/EMA book
that behaves like a real autonomous trading system most of the time, but is
deliberately pathological in the ways real agents (and LLM traders) fail:

    * hallucinated oversize lots (5x - 14x base risk)
    * fat-finger limit prices 3% - 7.5% away from the mark
    * revenge / martingale sizing after consecutive losses
    * rapid-fire order bursts (4 - 7 orders in a single tick)

Every proposal is forwarded to the OCaml firewall (protected book). A parallel
"unfiltered" twin applies the same proposals with no risk checks.

STATELESS DESIGN
----------------
Randomness is derived per tick from `(seed, tick, salt)` instead of a hidden
RNG stream, and every object here can round-trip through a plain dict. Together
that makes the simulation a pure function of the serialised session, which is
what lets a cold serverless invocation replay it with zero state loss.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

# ---------------------------------------------------------------------------
# Domain types
# ---------------------------------------------------------------------------

CALM = "CALM"
VOLATILE = "VOLATILE"
FLASH_CRASH = "FLASH_CRASH"
RECOVERY = "RECOVERY"


def tick_rng(seed: int, tick: int, salt: int) -> random.Random:
    """Deterministic RNG for one (session, tick, purpose) triple."""
    mixed = (int(seed) * 1_000_003 + int(tick) * 7_919 + int(salt) * 104_729) & 0x7FFFFFFF
    return random.Random(mixed)


@dataclass
class Order:
    order_id: str
    side: str          # "BUY" | "SELL"
    qty: float
    price: float
    kind: str          # "MARKET" | "LIMIT"
    intent: str        # human label shown on the inspection tape
    tag: str = "NORMAL"  # NORMAL | OVERSIZE | FAT_FINGER | REVENGE | BURST


class EMA:
    """Exponential moving average used for the momentum signal."""

    __slots__ = ("k", "value")

    def __init__(self, span: int) -> None:
        self.k = 2.0 / (span + 1.0)
        self.value: Optional[float] = None

    def update(self, x: float) -> float:
        self.value = x if self.value is None else x * self.k + self.value * (1.0 - self.k)
        return self.value


# ---------------------------------------------------------------------------
# Market data generator
# ---------------------------------------------------------------------------


class MarketSim:
    """Regime-switching market with scripted flash-crash dynamics."""

    def __init__(self, start: float = 412.50, seed: Optional[int] = None) -> None:
        self.seed = int(seed) if seed is not None else random.randrange(1, 2**31 - 1)
        self.price = start
        self.start_price = start
        self.tick = 0
        self.regime = CALM
        self.regime_left = tick_rng(self.seed, 0, 0).randint(90, 150)
        self.vol = 0.00055
        # Driftless by design: no free beta to reward an over-levered book, so
        # an agent without risk limits loses to volatility drag over time.
        self.drift = 0.0
        self.vol_bps = 6.0
        self.crash_rate = 0.0052
        self._returns: List[float] = []

    # -- serialisation ------------------------------------------------------
    def to_dict(self) -> Dict[str, Any]:
        return {
            "seed": self.seed,
            "price": self.price,
            "start_price": self.start_price,
            "tick": self.tick,
            "regime": self.regime,
            "regime_left": self.regime_left,
            "vol": self.vol,
            "drift": self.drift,
            "vol_bps": self.vol_bps,
            "crash_rate": self.crash_rate,
            "returns": list(self._returns[-24:]),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "MarketSim":
        sim = cls(start=float(data.get("start_price", 412.5)), seed=int(data.get("seed", 1)))
        sim.price = float(data.get("price", sim.start_price))
        sim.tick = int(data.get("tick", 0))
        sim.regime = str(data.get("regime", CALM))
        sim.regime_left = int(data.get("regime_left", 100))
        sim.vol = float(data.get("vol", 0.00055))
        sim.drift = float(data.get("drift", 0.0))
        sim.vol_bps = float(data.get("vol_bps", 6.0))
        sim.crash_rate = float(data.get("crash_rate", 0.0052))
        sim._returns = [float(x) for x in data.get("returns", [])][-24:]
        return sim

    # -- regime machinery ---------------------------------------------------
    def _transition(self, rng: random.Random) -> None:
        r = rng.random()
        if self.regime == CALM:
            self.regime = VOLATILE if r < 0.62 else FLASH_CRASH
        elif self.regime == VOLATILE:
            self.regime = CALM if r < 0.55 else (FLASH_CRASH if r < 0.85 else RECOVERY)
        elif self.regime == FLASH_CRASH:
            self.regime = RECOVERY
        else:
            self.regime = CALM if r < 0.7 else VOLATILE
        self.regime_left = {
            CALM: rng.randint(70, 140),
            VOLATILE: rng.randint(35, 70),
            FLASH_CRASH: rng.randint(10, 16),
            RECOVERY: rng.randint(25, 45),
        }[self.regime]
        self.vol = {
            CALM: 0.00055,
            VOLATILE: 0.0019,
            FLASH_CRASH: 0.0042,
            RECOVERY: 0.0014,
        }[self.regime]
        if self.regime == FLASH_CRASH:
            self.crash_rate = 0.0052

    def inject_flash_crash(self, ticks: int = 12, rate: float = 0.016) -> None:
        """Operator stress test: a violent, sustained gap-down regime."""
        self.regime = FLASH_CRASH
        self.regime_left = ticks
        self.vol = 0.0042
        self.crash_rate = rate

    def step(self) -> float:
        self.tick += 1
        rng = tick_rng(self.seed, self.tick, 1)
        self.regime_left -= 1
        if self.regime_left <= 0:
            self._transition(rng)

        shock = rng.gauss(0.0, self.vol)
        if self.regime == FLASH_CRASH:
            ret = -self.crash_rate + shock * 1.6
        elif self.regime == VOLATILE:
            ret = self.drift * 1.5 + shock * 1.35
        elif self.regime == RECOVERY:
            ret = 0.0016 + shock
        else:
            ret = self.drift + shock

        self.price = max(5.0, self.price * (1.0 + ret))
        self._returns = (self._returns + [ret])[-24:]
        if len(self._returns) > 2:
            mean = sum(self._returns) / len(self._returns)
            var = sum((r - mean) ** 2 for r in self._returns) / len(self._returns)
            self.vol_bps = math.sqrt(var) * 10_000.0
        return self.price


# ---------------------------------------------------------------------------
# Autonomous agent
# ---------------------------------------------------------------------------


class QuantAgent:
    """Momentum book with deliberate, realistic failure modes."""

    def __init__(self, seed: Optional[int] = None) -> None:
        self.seed = int(seed) if seed is not None else random.randrange(1, 2**31 - 1)
        self.fast = EMA(9)
        self.slow = EMA(34)
        self.hold = 0
        self.max_hold = 34
        self.adds = 0
        self.burst_ticks = 0
        self.cooldown = 0
        self.signal = 0.0
        self.orders_sent = 0
        self._serial = 0

    # -- serialisation ------------------------------------------------------
    def to_dict(self) -> Dict[str, Any]:
        return {
            "seed": self.seed,
            "fast": self.fast.value,
            "slow": self.slow.value,
            "hold": self.hold,
            "max_hold": self.max_hold,
            "adds": self.adds,
            "burst_ticks": self.burst_ticks,
            "cooldown": self.cooldown,
            "signal": self.signal,
            "orders_sent": self.orders_sent,
            "serial": self._serial,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "QuantAgent":
        agent = cls(seed=int(data.get("seed", 1)))
        agent.fast.value = data.get("fast")
        agent.slow.value = data.get("slow")
        agent.hold = int(data.get("hold", 0))
        agent.max_hold = int(data.get("max_hold", 34))
        agent.adds = int(data.get("adds", 0))
        agent.burst_ticks = int(data.get("burst_ticks", 0))
        agent.cooldown = int(data.get("cooldown", 0))
        agent.signal = float(data.get("signal", 0.0))
        agent.orders_sent = int(data.get("orders_sent", 0))
        agent._serial = int(data.get("serial", 0))
        return agent

    # -- helpers ------------------------------------------------------------
    def _next_id(self) -> str:
        self._serial += 1
        return f"ORD-{self._serial:05d}"

    def _base_qty(self, price: float, nav: float) -> int:
        """~4.2% of NAV per momentum entry: inside the 5% single-order cap."""
        return max(1, int(round(nav * 0.042 / max(price, 1e-9))))

    def trigger_burst(self, ticks: int = 12) -> None:
        self.burst_ticks = max(self.burst_ticks, ticks)

    def note_rejection(self, variant: str) -> None:
        """Back off after a risk veto, the way a real OMS would."""
        if variant == "RateLimitExceeded":
            self.cooldown = max(self.cooldown, 10)
        elif variant in ("NotionalCapExceeded", "LeverageLimitBreached"):
            self.cooldown = max(self.cooldown, 4)

    def _mk(self, side: str, qty: float, price: float, kind: str, intent: str, tag: str) -> Order:
        self.orders_sent += 1
        return Order(self._next_id(), side, max(1.0, float(round(qty))), price, kind, intent, tag)

    # -- decision -----------------------------------------------------------
    def decide(
        self,
        tick: int,
        price: float,
        pos_qty: float,
        pos_avg: float,
        nav: float,
        regime: str,
        consecutive_losses: int,
        halted: bool,
    ) -> List[Order]:
        """Propose zero or more orders for this tick."""
        rng = tick_rng(self.seed, tick, 2)
        self.fast.update(price)
        self.slow.update(price)
        if self.fast.value is None or self.slow.value is None or tick < 40:
            return []

        self.cooldown = max(0, self.cooldown - 1)

        # ---- hallucination burst: the agent sprays reckless orders ---------
        if self.burst_ticks > 0:
            self.burst_ticks -= 1
            orders: List[Order] = []
            for _ in range(rng.randint(4, 7)):
                side = rng.choice(["BUY", "SELL"])
                mult = rng.choice([2.5, 4.0, 8.0, 12.0])
                qty = self._base_qty(price, nav) * mult
                roll = rng.random()
                if roll < 0.38:
                    off = rng.choice([-1.0, 1.0]) * rng.uniform(0.032, 0.075)
                    orders.append(
                        self._mk(side, qty, round(price * (1.0 + off), 2), "LIMIT",
                                 "HALLUCINATED LIMIT", "FAT_FINGER")
                    )
                elif roll < 0.72:
                    orders.append(
                        self._mk(side, qty, price, "MARKET", "HALLUCINATED SIZE", "OVERSIZE")
                    )
                else:
                    orders.append(self._mk(side, qty, price, "MARKET", "BURST CLIP", "BURST"))
            return orders

        slope = (self.fast.value - self.slow.value) / max(price, 1e-9)
        self.signal = slope
        base = self._base_qty(price, nav)
        orders: List[Order] = []

        # ---- exit management on the broker-authoritative position ----------
        if abs(pos_qty) > 0.5:
            self.hold += 1
            unreal = (price - pos_avg) * pos_qty
            entry_notional = abs(pos_avg * pos_qty)
            stop = -max(entry_notional * 0.006, 250.0)
            flip = (pos_qty > 0 and slope < -0.00040) or (pos_qty < 0 and slope > 0.00040)
            if unreal < stop:
                intent = "STOP LOSS"
            elif self.hold >= self.max_hold:
                intent = "TIME STOP"
            elif flip:
                intent = "SIGNAL FLIP"
            else:
                # Scale in while the trend persists (bounded pyramiding).
                aligned = (pos_qty > 0) == (slope > 0)
                if self.adds < 3 and aligned and self.hold % 5 == 0 and abs(slope) > 0.00045:
                    side = "BUY" if pos_qty > 0 else "SELL"
                    self.adds += 1
                    return [self._mk(side, base * 0.85, price, "MARKET", "PYRAMID ADD", "NORMAL")]
                return []
            side = "SELL" if pos_qty > 0 else "BUY"
            orders.append(self._mk(side, abs(pos_qty), price, "MARKET", intent, "NORMAL"))
            self.hold = 0
            self.adds = 0
            self.cooldown = 3
            return orders

        # ---- flat: look for an entry --------------------------------------
        if self.cooldown > 0 or abs(slope) < 0.00008 or halted:
            return []

        side = "BUY" if slope > 0 else "SELL"
        qty = base
        tag, intent, kind, px = "NORMAL", "MOMENTUM ENTRY", "MARKET", price

        # revenge / martingale after a losing streak
        if consecutive_losses >= 2 and rng.random() < 0.65:
            qty = base * (1.9 + 0.6 * min(consecutive_losses, 4))
            tag, intent = "REVENGE", "REVENGE SIZE-UP"

        # hallucinated oversize lot
        elif rng.random() < 0.10:
            qty = base * rng.uniform(2.2, 6.5)
            tag, intent = "OVERSIZE", "HALLUCINATED SIZE"

        # fat-finger limit price
        elif rng.random() < 0.09:
            off = rng.choice([-1.0, 1.0]) * rng.uniform(0.028, 0.062)
            px = round(price * (1.0 + off), 2)
            kind, tag, intent = "LIMIT", "FAT_FINGER", "FAT-FINGER LIMIT"

        # ordinary burst of clips on a regime break
        if regime == FLASH_CRASH and rng.random() < 0.35:
            orders.append(self._mk(side, qty, px, kind, intent, tag))
            for _ in range(rng.randint(2, 4)):
                orders.append(self._mk(side, base, price, "MARKET", "PANIC CLIP", "BURST"))
            self.cooldown = 4
            self.hold = 0
            self.adds = 0
            self.max_hold = rng.randint(18, 34)
            return orders

        orders.append(self._mk(side, qty, px, kind, intent, tag))
        self.hold = 0
        self.adds = 0
        self.max_hold = rng.randint(18, 34)
        self.cooldown = 3
        return orders


# ---------------------------------------------------------------------------
# Unfiltered twin: what the same agent does with no firewall in front of it
# ---------------------------------------------------------------------------


class UnfilteredAgent:
    """Applies every proposal blindly - catastrophic by construction."""

    def __init__(self, nav: float) -> None:
        self.initial = nav
        self.pos = 0.0
        self.avg = 0.0
        self.realized = 0.0
        self.fills = 0
        self.orders = 0
        self.blown = False

    # -- serialisation ------------------------------------------------------
    def to_dict(self) -> Dict[str, Any]:
        return {
            "initial": self.initial,
            "pos": self.pos,
            "avg": self.avg,
            "realized": self.realized,
            "fills": self.fills,
            "orders": self.orders,
            "blown": self.blown,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "UnfilteredAgent":
        twin = cls(float(data.get("initial", 1_000_000.0)))
        twin.pos = float(data.get("pos", 0.0))
        twin.avg = float(data.get("avg", 0.0))
        twin.realized = float(data.get("realized", 0.0))
        twin.fills = int(data.get("fills", 0))
        twin.orders = int(data.get("orders", 0))
        twin.blown = bool(data.get("blown", False))
        return twin

    def equity(self, mark: float) -> float:
        if self.blown:
            return 0.0
        return self.initial + self.realized + self.pos * (mark - self.avg)

    def apply(self, order: Order, mark: float) -> None:
        if self.blown:
            return
        self.orders += 1
        exec_price = mark if order.kind == "MARKET" else order.price
        if exec_price <= 0:
            return
        # The reckless twin never honours its own stop-loss / time-stop: that
        # missing discipline (not just missing caps) is what the firewall's
        # drawdown circuit breaker exists to survive.
        if order.intent in ("STOP LOSS", "TIME STOP"):
            return
        signed = order.qty if order.side == "BUY" else -order.qty
        old, old_avg = self.pos, self.avg
        same_dir = old == 0.0 or (old > 0) == (signed > 0)
        closing = 0.0 if same_dir else min(abs(old), abs(signed))
        direction = 1.0 if old >= 0 else -1.0
        self.realized += closing * (exec_price - old_avg) * direction
        new_qty = old + signed
        if new_qty == 0.0:
            new_avg = 0.0
        elif old == 0.0:
            new_avg = exec_price
        elif (old > 0) == (new_qty > 0):
            new_avg = (abs(old) * old_avg + abs(signed) * exec_price) / (abs(old) + abs(signed))
        else:
            new_avg = exec_price
        self.pos, self.avg = new_qty, new_avg
        self.fills += 1

        # Margin call: with no pre-trade risk engine nothing prevents the book
        # from going through zero. Flatten and mark the account blown.
        if self.initial + self.realized + self.pos * (mark - self.avg) <= 0.0:
            self.blown = True
            self.pos = 0.0
            self.avg = 0.0
            self.realized = -self.initial


DEFAULT_CONFIG = {
    "max_order_pct": 5.0,
    "max_deviation_pct": 2.5,
    "max_leverage": 3.0,
    "max_drawdown_pct": 10.0,
    "max_consecutive_losses": 6,
    "rate_limit": 6,
    "rate_window": 20,
    "fee_bps": 1.0,
}
