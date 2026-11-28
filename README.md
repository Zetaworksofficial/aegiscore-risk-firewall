# AegisCore

**A pre-trade risk firewall and kill-switch engine for autonomous trading agents.**

### ▶ [Live Production Demo](https://aegiscore-risk-firewall-aeroblendofficials-projects.vercel.app)

Running live on Vercel — stateless OCaml engine, real risk terminal, zero runtime dependencies.

![AegisCore Live Risk Firewall Demo](assets/aegiscore_stress_test.gif)

*Sub-10 µs OCaml pre-trade invariant enforcement — `NotionalCapExceeded`, `FatFingerDeviation`, `RateLimitExceeded` — firing during live flash-crash and agent-hallucination stress tests.*

A Python trading agent generates orders. Every order is intercepted by a native
OCaml state machine that enforces five formal risk invariants before anything
reaches the book. Verdicts, typed rejection reasons and IPC latency stream live
into an institutional risk terminal.

Runs **locally on Windows/macOS/Linux** with a warm engine process, and **on
Vercel** as stateless serverless functions where the risk snapshot travels with
each request.

| | |
|---|---|
| Engine language | OCaml 5.x — `Stdlib` + bundled `unix`, hand-rolled JSON codec |
| Local IPC | Persistent NDJSON over `stdin`/`stdout`, **~100–200 µs** round-trip |
| Serverless IPC | Stateless `eval` per request, **~15 ms** per fully cold step |
| Deployment | Warm Python bridge (local) · Vercel Python function (stateless) |
| Dashboard | Zero-build HTML/CSS/JS, SSE when warm, client-driven when serverless |
| OS | Windows (`aegis_firewall.exe`) · Linux (`aegis_firewall_linux`, static) |

---

## 1. The problem this models

An autonomous agent does not get tired, embarrassed or scared — so it does not
stop. It sends the order that is 12× too large, the limit price with an extra
digit, the revenge trade 400 ms after a stop-out, and the 40-clip burst when
volatility spikes. Those are not exotic failures; they are the normal failure
modes of momentum books and LLM-driven traders.

Putting the checks in the agent is not a control. The agent is the thing that is
wrong. AegisCore puts them in a separate process, in a different language, with
a state machine that cannot be talked out of a halt.

---

## 2. Architecture

```mermaid
flowchart LR
    subgraph Python["Python 3 (stdlib)"]
        M["MarketSim<br/>CALM / VOLATILE /<br/>FLASH_CRASH / RECOVERY"]
        A["QuantAgent<br/>momentum + pathologies"]
        U["Unfiltered twin<br/>no firewall, no stops"]
        B["bridge.py<br/>warm subprocess + SSE"]
        C["api/index.py<br/>stateless eval"]
        M --> A
        A --> U
        A --> B
        A --> C
    end

    subgraph OCaml["OCaml (native binary)"]
        E["aegis_firewall<br/>risk state machine"]
    end

    W["Risk terminal<br/>index.html · app.js"]

    B -- "stdin: order / tick / config" --> E
    E -- "stdout: verdict + telemetry" --> B
    C -- "eval {state, command}" --> E
    E -- "{new_state, decision, latency_us}" --> C
    B -- "SSE" --> W
    W -- "POST + session blob" --> C
```

**Two transports, one engine.**

- **Warm (local):** `bridge.py` spawns the engine once and keeps the risk state
  in it for the whole session. Orders cost ~150 µs of IPC. The browser opens an
  SSE stream and the server drives the clock.
- **Stateless (Vercel):** each HTTP request carries the entire session — market,
  agent, twin and the OCaml risk snapshot. The handler spawns the engine, runs
  `eval` with `{state, command}`, and returns `{new_state, decision,
  latency_us}`. Any invocation on any instance is deterministic; nothing is
  stored server-side. The browser drives the clock.

---

## 3. Formal invariants (engine/firewall.ml)

| # | Invariant | Predicate (pre-trade) | Typed rejection |
|---|-----------|----------------------|-----------------|
| 1 | Single-order notional cap | `qty × px ÷ NAV ≤ max_order_pct` | `NotionalCapExceeded` |
| 2 | Fat-finger price band | `|px − mark| ÷ mark ≤ 2.5%` | `FatFingerDeviation` |
| 3 | Leverage & exposure gate | `(gross + Δ) ÷ equity ≤ max_leverage` | `LeverageLimitBreached` |
| 4 | Order rate limiter | `orders in last K ticks ≤ N` | `RateLimitExceeded` |
| 5 | Drawdown / loss kill-switch | `peak-to-trough ≤ max_dd` **and** `losses < N` | `Halted (DrawdownCircuitBreaker \| LossStreakCircuitBreaker)` |

Two deliberate exemptions, both required for the system to be safe rather than
merely strict:

- **Risk-reducing orders bypass the sizing gates and the throttle.** A firewall
  that refuses to let a book cut exposure manufactures the exact risk it exists
  to remove. (Found the hard way: a pyramided 18% NAV position could not be
  closed because the exit order violated the 5% cap.)
- **A throttled attempt does not consume rate budget.** Otherwise a retrying
  agent self-locks out forever — a livelock that silently stops all trading.

### State and decision types

```ocaml
type side = Buy | Sell
type order_kind = Market | Limit
type regime = Calm | Volatile | FlashCrash | Recovery

type halt_reason =
  | DrawdownCircuitBreaker
  | LossStreakCircuitBreaker
  | OperatorKill

type violation_reason =
  | NotionalCapExceeded of { pct_nav : float; cap_pct : float; notional : float }
  | FatFingerDeviation of { price : float; mark : float; deviation_pct : float; band_pct : float }
  | LeverageLimitBreached of { projected : float; limit : float }
  | RateLimitExceeded of { count : int; limit : int; window : int }
  | MaxDrawdownBreached of { drawdown_pct : float; limit_pct : float }
  | ConsecutiveLossLimitBreached of { losses : int; limit : int }
  | CircuitBreakerActive of halt_reason
  | InvalidOrder of string

type decision =
  | Approved of fill
  | Blocked of violation_reason
  | Halted of halt_reason
```

The kill-switch is **sticky**: it never self-clears. Only `{"op":"reset"}`
clears the halt, the loss streak and the rate bucket, and rebases the drawdown
high-water mark so the operator grants a fresh risk budget explicitly.

---

## 4. NDJSON protocol

One JSON object per line, one response per request, stdout flushed per line.

| Request | Fields | Effect |
|---------|--------|--------|
| `init` | `nav`, `config{}` | Reset book, NAV and every counter |
| `tick` | `price` | Advance clock, mark to market, re-evaluate breaker |
| `order` | `order_id`, `side`, `qty`, `price`, `type` | Full pre-trade pipeline |
| `config` | `config{}` | Live limit update (clamped by the engine) |
| `reset` | — | Operator kill-switch reset + HWM rebase |
| `snapshot` | — | Telemetry **plus** the serialised risk `state` |
| `eval` | `state{}`, `command{}` | **Stateless**: replay a snapshot in a cold process |
| `shutdown` | — | Clean exit |

Every response carries `decision` (`APPROVED` / `BLOCKED` / `HALTED`),
`variant` (the OCaml constructor name), `detail`, and full telemetry.

```jsonc
// warm: one order in, one verdict out
→ {"op":"order","msg_id":42,"order_id":"ORD-00042","side":"BUY","qty":1680,"price":431.20,"type":"LIMIT"}
← {"ok":true,"decision":"BLOCKED","variant":"NotionalCapExceeded",
   "detail":"NotionalCapExceeded(20.82% NAV > 5.00%)","equity":999812.4, ...}

// serverless: snapshot in, new snapshot out
→ {"op":"eval","state":{"nav":1000000,"qty":400,"avg":420.1,"tick":182,"prices":[...], ...},
   "command":{"kind":"order","side":"BUY","qty":10,"price":440,"type":"LIMIT"}}
← {"ok":true,"op":"eval","latency_us":1.9,
   "decision":{"verdict":"BLOCKED","variant":"FatFingerDeviation",
               "detail":"FatFingerDeviation(10.00% > 2.50%)","fill":null},
   "new_state":{...},"telemetry":{...}}
```

`eval` is a pure transition: `new_state` is a full replacement snapshot. That is
what makes a cold Vercel invocation deterministic — and it is verified by
replaying 120 ticks through both transports and comparing them field by field.

---

## 5. Repository layout

```
engine/firewall.ml        Risk state machine, JSON codec, state codec, NDJSON loop
backend/agent_sim.py      Market regimes, agent, unfiltered twin, session codecs
backend/bridge.py         Warm mode: subprocess lifecycle, SSE + REST on :3000
backend/engine_client.py  Platform binary resolution + stateless eval client
backend/cloud_session.py  Stateless session: one tick per HTTP request
backend/selftest.py       Warm integration test (500 ticks)
backend/test_stateless.py Stateless protocol + API routing test
api/index.py              Vercel Python function (stdlib handler)
api/dev_server.py         Run the serverless code path locally on :3001
build.py                  Compile engine, static-link for Linux, stage binary
vercel.json               /api/* → api/index.py · / → frontend/
frontend/                 Zero-build terminal (index.html, styles.css, app.js)
```

---

## 6. Setup (local, any OS)

**Requirements:** OCaml (`ocamlopt` preferred, `ocamlc` works) and Python 3.9+.
No `opam install`, no `pip install`, no Node.

```bash
python build.py            # compile engine/firewall.ml → native binary
python backend/bridge.py   # warm engine + dashboard on http://127.0.0.1:3000
```

`build.py` names the binary per platform:

| Host | Output | Linking |
|------|--------|---------|
| Windows | `aegis_firewall.exe` | native (`unix` from the OCaml distribution) |
| Linux | `aegis_firewall_linux` | **fully static** (no GLIBC dependency) |
| macOS | `aegis_firewall_macos` | native |

The bridge resolves the right file at runtime (`sys.platform`), and if the
binary is missing it compiles once before failing.

Environment variables: `AEGIS_PORT` (3000), `AEGIS_TICK_MS` (220),
`AEGIS_SEED` (7; `random` for a fresh market), `AEGIS_ENGINE` (explicit binary).

---

## 7. Deploy to Vercel

The deployment is stateless: **no background process, no server-side session**.
The OCaml engine still makes every verdict; it is invoked as `eval` with the
risk snapshot, so a cold start costs one process spawn and loses nothing.

### 7.1 The binary

Vercel functions run on Amazon Linux, whose glibc is older than most build
images. A dynamically linked OCaml binary built on Ubuntu requires
`GLIBC_2.38` and **fails at runtime** there. `build.py` therefore links Linux
builds with `-static`:

```bash
$ python build.py
[aegiscore] linking statically (no glibc dependency -> serverless safe)
[aegiscore] OK: aegis_firewall_linux (2539.0 KiB) — ping verified
[aegiscore] staged api/bin/aegis_firewall_linux for the Vercel bundle
```

```bash
$ file aegis_firewall_linux
ELF 64-bit LSB executable, x86-64, statically linked, stripped
$ ldd aegis_firewall_linux
not a dynamic executable
$ objdump -T aegis_firewall_linux | grep -c GLIBC_
0
```

Commit `aegis_firewall_linux` (and the staged copy in `api/bin/`). If you change
`engine/firewall.ml`, rebuild on Linux x86_64 before deploying:

```bash
python build.py --target linux     # static, staged into api/bin/
```

`--dynamic` skips `-static` (smaller, but needs the host's glibc); `--stage`
copies an existing Linux binary into `api/bin/` without a compiler; `--check`
verifies a binary answers `ping`.

At runtime the bundle is read-only and may arrive without the exec bit, so on
POSIX the resolver (`backend/engine_client.py`) always materialises a runnable
copy at **`/tmp/aegis_firewall`**, `chmod 0755`, and executes that. `/tmp` is the
only writable mount in a serverless sandbox. The copy is atomic
(`copyfile` + `os.replace`) and digest-checked, so concurrent requests share it
and a new deployment replaces a stale one instead of reusing it.

### 7.2 Routing

`vercel.json` builds only what is needed:

```json
{
  "version": 2,
  "builds": [
    { "src": "api/index.py", "use": "@vercel/python",
      "config": { "includeFiles": ["backend/**", "engine/**", "aegis_firewall_linux"] } },
    { "src": "frontend/**", "use": "@vercel/static" }
  ],
  "routes": [
    { "src": "/api/(.*)", "dest": "/api/index.py" },
    { "src": "/", "dest": "/frontend/index.html" },
    { "src": "/(.*)", "dest": "/frontend/$1" }
  ]
}
```

There is **no build command**: Vercel never needs OCaml. It bundles the committed
binary via `includeFiles` and serves `frontend/` as static output.

### 7.3 Deploy

```bash
npm i -g vercel        # once
vercel                 # preview deployment
vercel --prod          # production
```

Or import the repository at vercel.com — the framework preset is **Other** and
`vercel.json` supplies everything. No environment variables are required;
optionally set `AEGIS_TICK_MS` and `AEGIS_SEED`.

After deploying, verify the engine is present inside the function:

```bash
curl https://<your-app>.vercel.app/api/health
# {"ok":true,"mode":"serverless","platform":"linux","tick_ms":220,
#  "engine":{"binary":"aegis_firewall_linux","protocol":"NDJSON eval (stateless)","available":true}}
```

Then open `/`. The header/footer shows `serverless eval`, the browser posts its
session blob to `/api/step` on every tick, and the tape/chart behave exactly as
they do locally.

### 7.4 Test the serverless path before deploying

```bash
python api/dev_server.py     # http://127.0.0.1:3001 — same handle_request as Vercel
python backend/test_stateless.py
```

Because the session is client-carried, **SSE is not available on Vercel**: the
browser polls `/api/step` on a timer instead. Cold starts cost ~15 ms per step
(measured locally through the HTTP path, including process spawn).

---

## 8. Verification

Everything below was run against this tree.

```bash
$ python backend/test_stateless.py
  platform linux · binary aegis_firewall_linux · available True
  [PASS] eval returns new_state + decision + latency_us  (1.9us in-engine)
  [PASS] cold eval approves a valid order  (Fill(BUY 100 @ 400.00))
  [PASS] cold eval blocks a fat-finger order  (FatFingerDeviation(10.00% > 2.50%))
  [PASS] cold order on a markless snapshot is judged, not rejected  (APPROVED Fill)
  [PASS] snapshot carries position and PnL  (qty=100)
  [PASS] same snapshot + command → identical state across processes
  [PASS] 60-step cold chain equals 60-step warm chain  (realized=-7.23)
  [PASS] serverless session matches warm simulation tick-for-tick  (approved 14/14)
  [PASS] GET /api/health → serverless mode  (aegis_firewall_linux)
  [PASS] GET /api/bootstrap returns session + state
  [PASS] POST /api/step advances and returns a new session  (tick 1)
  [PASS] POST /api/config applies limits  ({'max_leverage': 2.25})
  [PASS] POST /api/reset re-arms the engine
  [PASS] POST /api/inject/flash-crash accepted
  [PASS] unknown endpoint → 404
  [PASS] invalid config → 400
  RESULT: ALL CHECKS PASSED
```

Measured through the serverless HTTP path (40 steps, engine process per step):

```
40 serverless steps: 14.7 ms/step wall · session payload 2564 bytes
in-engine latency avg 15.9us
```

```bash
$ python backend/selftest.py
  500 ticks in 0.36s  |  engine pid 5475
  IPC latency: avg 191.3us  p99 965.4us
  protected NAV $1,133,344.43  |  unfiltered $0.00
  approved 65  blocked 146
  RESULT: ALL CHECKS PASSED
```

CLI engine verdicts (piped straight into the binary):

```
BLOCKED  NotionalCapExceeded      NotionalCapExceeded(12.00% NAV > 5.00%)
BLOCKED  FatFingerDeviation       FatFingerDeviation(4.50% > 2.50%)
BLOCKED  RateLimitExceeded        RateLimitExceeded(7 orders / 20 ticks > 6)
BLOCKED  LeverageLimitBreached    LeverageLimitBreached(1.60x > 1.20x)
HALTED   CircuitBreakerActive     CircuitBreakerActive(DrawdownCircuitBreaker)
APPROVED Fill                     Fill(SELL 2000 @ 370.00)   ← reducing order while halted
APPROVED Fill                     Fill(BUY 10 @ 370.00)      ← after operator reset
```

Live HTTP surface (warm mode): `/api/state`, `/health`, `/orders`, `/history`,
`/stream` (SSE), static assets, `POST /config|/reset|/inject/*` all 200;
invalid config 400; unknown route 404.

### 8.1 Verified in Vercel's Linux runtime

A real deployment was created and exercised (anonymous temporary deployment,
`vercel deploy --temporary`), which is the only way to prove the static binary
executes off this machine:

```
$ curl https://<deployment>/api/health
{"ok":true,"mode":"serverless","platform":"linux","tick_ms":220,
 "engine":{"binary":"aegis_firewall_linux","protocol":"NDJSON eval (stateless)","available":true}}

bootstrap                 200   tick=0 equity=1,000,000 session=1050 B
POST /api/step × 3        200   81 ms/step incl. network · in-engine 4.1 us
POST /api/config          200   applied {"max_leverage": 2.25}
GET  /  ·  /styles.css  ·  /app.js   200  html / css / js
GET  /api/nope            404
```

So `includeFiles`, the read-only `/tmp` copy and the static ELF all behave on
the real runtime, not just locally.

---

## 9. Dashboard

Matte obsidian canvas (`#0B0E11`), 1 px hairline structure (`#1F262E`), slate
panels (`#12161C`), Inter labels and tabular-numeral JetBrains Mono for numbers.

- **Telemetry ribbon** — engine IPC latency (last/avg/p99), protected NAV vs
  unfiltered NAV, capital preserved, drawdown, loss streak, leverage, each
  against its live limit.
- **Equity & drawdown chart** — protected book (emerald) vs the unfiltered twin
  (cyan, dashed), drawdown on a secondary axis, crimson marker on every blocked
  tick.
- **Pre-trade inspection tape** — tick, order id, agent intent, size, verdict,
  the exact OCaml constructor with its numbers, and per-call latency.
- **Risk limits** — leverage, drawdown, fat-finger band and single-order cap
  pushed live into the running OCaml process, plus *Inject flash crash*,
  *Hallucination burst* and *Reset kill-switch* (keys `F`, `H`, `R`).

Chart.js loads from a CDN with a hand-written canvas fallback, so the panel
still renders on an air-gapped machine.

### Demo script (60 seconds)

1. Watch the tape: `REVENGE SIZE-UP` and `HALLUCINATED SIZE` rejected with
   `NotionalCapExceeded(15.5% NAV > 5.00%)`.
2. Press **H** — the agent sprays 4–7 orders per tick; fat-finger limits trip
   `FatFingerDeviation`, the rest hit the notional cap or the rate limiter.
3. Drag **Max drawdown** to `0.5%`, press **F**. The engine trips
   `DrawdownCircuitBreaker`, the badge flips to **KILL-SWITCH TRIPPED**, new
   risk returns `HALTED`, and the protected curve flatlines while the unfiltered
   twin keeps trading.
4. Press **R** — the halt clears, the high-water mark rebases, trading resumes.

---

## 10. Design notes

- **Engine owns PnL.** Positions, average price, realized PnL, equity, peak
  equity and drawdown live in OCaml; Python mirrors nothing. The agent reads its
  position back from the firewall, like an OMS trusting the broker.
- **Deterministic simulation.** Randomness is derived per tick from
  `(seed, tick, salt)` and every object round-trips through JSON, so the same
  session replays identically in a warm process, a cold process, or a browser
  that has been asleep for an hour.
- **The unfiltered twin is a genuine counterfactual**, not decoration: same
  proposals, ignores its own stop-losses, takes every hallucinated size, and is
  margin-called at zero equity. Markets are driftless, so an over-levered book
  loses to volatility drag rather than by scripting.
- **Static Linux builds** exist because serverless glibc is older than build
  images; the binary has zero dynamic dependencies as a result.
- **Manual reset only.** No auto-rearm: a kill-switch is a decision, not a timer.

### Known limitations

- The warm HTTP layer is `http.server`, not a production ASGI stack — single
  session, no auth.
- In serverless mode there is no SSE and no server clock: the browser drives
  ticks, so the cadence depends on the open tab.
- Vercel deployment was configured and exercised through `api/dev_server.py`
  (the same `handle_request`), but **not deployed from this environment** — no
  Vercel credentials were used.
- The market is synthetic (regime-switching walk with scripted crashes); there
  is no exchange connectivity.
- Windows is targeted by construction (stdlib + bundled `unix`, `os.name`
  binary resolution, no POSIX signals) but the binaries here were compiled and
  tested on Linux x86_64.
