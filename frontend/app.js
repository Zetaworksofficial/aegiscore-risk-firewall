/* ==========================================================================
   AegisCore — dashboard controller
   Vanilla JS. Consumes SSE from the Python bridge, renders the tape, the
   equity/drawdown chart and pushes operator risk-limit changes into OCaml.
   ========================================================================== */

(() => {
  "use strict";

  const MAX_POINTS = 720;
  const MAX_ROWS = 90;

  const $ = (id) => document.getElementById(id);
  const MONO = "'JetBrains Mono', ui-monospace, SFMono-Regular, Menlo, monospace";

  const state = {
    snap: null,
    history: [],
    markers: [],
    counts: {},
    chart: null,
    fallback: false,
    lastTick: 0,
    tickMs: 220,
    lastSliderAt: 0,
    streamOpen: false,
    mode: "warm", // warm (SSE + background sim) | serverless (client-carried session)
    startedAt: Date.now(),
  };

  // Serverless mode: the browser owns the session blob and posts it back.
  let session = null;
  let stepTimer = null;

  /* ------------------------------------------------------------ formatting */

  const fmtUsd = (v) => {
    const n = Number(v) || 0;
    const sign = n < 0 ? "-" : "";
    return `${sign}$${Math.abs(Math.round(n)).toLocaleString("en-US")}`;
  };

  const fmtSignedUsd = (v) => {
    const n = Number(v) || 0;
    const sign = n > 0 ? "+" : n < 0 ? "-" : "";
    return `${sign}$${Math.abs(Math.round(n)).toLocaleString("en-US")}`;
  };

  const fmtPct = (v, digits = 2) => {
    const n = Number(v) || 0;
    const sign = n > 0 ? "+" : "";
    return `${sign}${n.toFixed(digits)}%`;
  };

  const fmtUs = (v) => {
    const n = Number(v) || 0;
    return n >= 1000 ? `${(n / 1000).toFixed(2)}ms` : `${n.toFixed(1)}µs`;
  };

  const fmtInt = (v) => Math.round(Number(v) || 0).toLocaleString("en-US");

  const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));

  /* --------------------------------------------------------------- ribbon */

  function renderTelemetry(s) {
    if (!s) return;

    const tripped = s.state === "KILL_SWITCH_TRIPPED";
    const badge = $("status");
    badge.dataset.state = tripped ? "KILL_SWITCH_TRIPPED" : state.streamOpen ? "ARMED" : "DISCONNECTED";
    $("status-text").textContent = tripped
      ? "KILL-SWITCH TRIPPED"
      : state.streamOpen
        ? "ARMED"
        : "RECONNECTING";

    $("tick").textContent = fmtInt(s.tick);
    const regime = $("regime");
    regime.textContent = String(s.regime || "CALM").replace("_", " ");
    regime.dataset.regime = s.regime || "CALM";

    const lat = s.latency || {};
    $("ipc-last").textContent = lat.last_us ? fmtUs(lat.last_us) : "— µs";
    $("ipc-sub").textContent = `avg ${lat.avg_us ? fmtUs(lat.avg_us) : "—"} · p99 ${
      lat.p99_us ? fmtUs(lat.p99_us) : "—"
    }`;

    const initial = s.initial_nav || 1000000;
    const dp = ((s.equity - initial) / initial) * 100;
    const du = ((s.unfiltered_equity - initial) / initial) * 100;

    $("nav-protected").textContent = fmtUsd(s.equity);
    const pSub = $("nav-protected-sub");
    pSub.textContent = `${fmtPct(dp)} session`;
    pSub.className = `sub mono ${dp >= 0 ? "is-good" : "is-bad"}`;

    const blown = Boolean(s.agent && s.agent.blown);
    $("nav-unfiltered").textContent = fmtUsd(s.unfiltered_equity);
    const uSub = $("nav-unfiltered-sub");
    uSub.textContent = blown ? "account blown · margin call" : `${fmtPct(du)} session`;
    uSub.className = `sub mono ${blown || du < 0 ? "is-bad" : ""}`;

    const saved = s.capital_saved || 0;
    const savedEl = $("capital-saved");
    savedEl.textContent = fmtSignedUsd(saved);
    savedEl.className = `value mono ${saved >= 0 ? "good" : "bad"}`;
    $("capital-saved-sub").textContent =
      saved >= 0 ? "protected vs unfiltered" : "unfiltered ahead";

    $("drawdown").textContent = `${(s.drawdown_pct || 0).toFixed(2)}%`;
    $("drawdown").className = `value mono ${s.drawdown_pct > 0.75 * (s.config?.max_drawdown_pct || 10) ? "bad" : ""}`;
    $("drawdown-sub").textContent = `limit ${(s.config?.max_drawdown_pct || 0).toFixed(1)}%`;

    $("loss-streak").textContent = fmtInt(s.consecutive_losses);
    $("loss-streak-sub").textContent = `limit ${s.config?.max_consecutive_losses ?? "—"}`;

    $("leverage").textContent = `${(s.leverage || 0).toFixed(2)}x`;
    $("leverage-sub").textContent = `limit ${(s.config?.max_leverage || 0).toFixed(2)}x`;

    $("foot-mark").textContent = `$${(s.mark || 0).toFixed(2)}`;
    const pos = s.position_qty || 0;
    $("foot-position").textContent =
      Math.abs(pos) < 0.5 ? "flat" : `${pos > 0 ? "+" : ""}${fmtInt(pos)} @ ${(s.position_avg || 0).toFixed(2)}`;
    $("foot-gross").textContent = fmtUsd(s.gross_exposure);
    const realized = s.realized_pnl || 0;
    $("foot-realized").textContent = fmtSignedUsd(realized);
    $("foot-blocks").textContent = fmtInt(s.blocked);
    $("foot-rate").textContent = `${(1000 / state.tickMs).toFixed(1)} Hz`;

    $("eng-binary").textContent = s.engine?.binary || "aegis_firewall";
    $("eng-pid").textContent = s.engine?.pid ?? "—";
    $("eng-p99").textContent = s.latency?.p99_us ? fmtUs(s.latency.p99_us) : "—";
    $("eng-approved").textContent = fmtInt(s.approved);
    $("eng-blocked").textContent = fmtInt(s.blocked);
    $("tape-count").textContent = `${fmtInt(s.approved + s.blocked)} orders`;

    const pill = $("config-state");
    if (s.error) {
      pill.textContent = "FAULT";
      pill.className = "pill is-error";
    } else {
      pill.textContent = state.streamOpen ? "LIVE" : "SYNC";
      pill.className = `pill ${state.streamOpen ? "is-active" : ""}`;
    }

    const transport =
      state.mode === "serverless"
        ? "serverless eval"
        : state.streamOpen
          ? "stream live"
          : "stream idle";
    $("footer-status").textContent = s.error
      ? `engine fault: ${s.error}`
      : `${transport} · tick ${fmtInt(s.tick)} · ${
          s.engine?.pid != null ? `pid ${s.engine.pid}` : s.engine?.binary || "engine"
        }`;

    syncControls(s.config);
    renderInvariants();
  }

  /* ----------------------------------------------------------- invariants */

  const INVARIANT_KEYS = [
    "NotionalCapExceeded",
    "FatFingerDeviation",
    "LeverageLimitBreached",
    "RateLimitExceeded",
    "CircuitBreakerActive",
  ];

  function renderInvariants() {
    for (const key of INVARIANT_KEYS) {
      const node = document.querySelector(`[data-count="${key}"]`);
      if (!node) continue;
      const count = state.counts[key] || 0;
      node.textContent = fmtInt(count);
      node.closest("li")?.classList.toggle("is-hot", count > 0);
    }
  }

  /* ----------------------------------------------------------------- tape */

  function verdictClass(decision) {
    if (decision === "APPROVED") return "approved";
    if (decision === "HALTED") return "halted";
    return "blocked";
  }

  function cell(text, className) {
    const td = document.createElement("td");
    td.textContent = text;
    if (className) td.className = className;
    return td;
  }

  function buildRow(o) {
    const tr = document.createElement("tr");
    const vClass = verdictClass(o.decision);
    tr.className = `row-${vClass}`;

    tr.appendChild(cell(fmtInt(o.tick), "cell-strong"));
    tr.appendChild(cell(o.order_id));
    tr.appendChild(cell(o.intent, `intent ${o.tag && o.tag !== "NORMAL" ? "is-risky" : ""}`));

    const side = o.side === "SELL" ? "SELL" : "BUY";
    tr.appendChild(cell(`${side} ${fmtInt(o.qty)} @ $${Number(o.price).toFixed(2)}`, "cell-strong"));

    const verdictTd = document.createElement("td");
    const span = document.createElement("span");
    span.className = `verdict verdict-${vClass}`;
    span.textContent = o.decision === "APPROVED" ? "APPROVED" : o.decision === "HALTED" ? "HALTED" : "BLOCKED";
    verdictTd.appendChild(span);
    tr.appendChild(verdictTd);

    tr.appendChild(
      cell(o.decision === "APPROVED" ? o.variant : o.detail || o.variant, `variant ${
        o.decision === "APPROVED" ? "" : "is-blocked"
      }`),
    );
    tr.appendChild(cell(Number(o.latency_us || 0).toFixed(1), "td-lat"));
    return tr;
  }

  function pushOrders(orders) {
    if (!Array.isArray(orders) || orders.length === 0) return;
    const body = $("tape-body");
    const empty = body.querySelector(".tape-empty");
    if (empty) empty.remove();

    for (const o of orders) {
      body.insertBefore(buildRow(o), body.firstChild);
      if (o.variant && o.variant !== "Fill") {
        state.counts[o.variant] = (state.counts[o.variant] || 0) + 1;
      }
    }
    while (body.children.length > MAX_ROWS) body.removeChild(body.lastChild);
    renderInvariants();
  }

  function resetTape() {
    const body = $("tape-body");
    body.innerHTML = "";
    const tr = document.createElement("tr");
    tr.className = "tape-empty";
    const td = document.createElement("td");
    td.colSpan = 7;
    td.textContent = "listening for agent proposals…";
    tr.appendChild(td);
    body.appendChild(tr);
  }

  /* ---------------------------------------------------------------- chart */

  function initChart() {
    if (typeof window.Chart === "undefined") {
      state.fallback = true;
      $("chart-empty").textContent = "CHART LIBRARY OFFLINE · CANVAS FALLBACK";
      window.addEventListener("resize", () => drawFallback());
      return;
    }

    const ctx = $("equity-chart").getContext("2d");
    state.chart = new Chart(ctx, {
      type: "line",
      data: {
        datasets: [
          {
            label: "Firewall-protected NAV",
            data: [],
            borderColor: "#10B981",
            backgroundColor: "rgba(16,185,129,0.05)",
            borderWidth: 1.6,
            pointRadius: 0,
            tension: 0.12,
            yAxisID: "y",
          },
          {
            label: "Unfiltered agent NAV",
            data: [],
            borderColor: "#38BDF8",
            borderDash: [4, 3],
            borderWidth: 1.2,
            pointRadius: 0,
            tension: 0.12,
            yAxisID: "y",
          },
          {
            label: "Protected drawdown",
            data: [],
            borderColor: "rgba(239,68,68,0.85)",
            backgroundColor: "rgba(239,68,68,0.10)",
            borderWidth: 1,
            pointRadius: 0,
            fill: "origin",
            tension: 0.1,
            yAxisID: "y1",
          },
          {
            label: "OCaml block",
            data: [],
            borderColor: "#EF4444",
            backgroundColor: "#EF4444",
            pointStyle: "rectRot",
            pointRadius: 3,
            pointHoverRadius: 4,
            showLine: false,
            yAxisID: "y",
          },
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        animation: false,
        parsing: false,
        normalized: true,
        interaction: { mode: "nearest", intersect: false },
        layout: { padding: { top: 6, right: 2, bottom: 0, left: 0 } },
        plugins: {
          legend: { display: false },
          tooltip: {
            backgroundColor: "#0F1318",
            borderColor: "#2B333D",
            borderWidth: 1,
            titleColor: "#7D8590",
            bodyColor: "#E6EDF3",
            titleFont: { family: MONO, size: 10 },
            bodyFont: { family: MONO, size: 11 },
            displayColors: false,
            callbacks: {
              title: (items) => `TICK ${items[0].parsed.x}`,
              label: (item) => {
                if (item.datasetIndex === 2) return `DRAWDOWN ${item.parsed.y.toFixed(2)}%`;
                if (item.datasetIndex === 3) return `BLOCK @ ${fmtUsd(item.parsed.y)}`;
                return `${item.dataset.label}: ${fmtUsd(item.parsed.y)}`;
              },
            },
          },
        },
        scales: {
          x: {
            type: "linear",
            grid: { color: "#1F262E", tickLength: 0 },
            border: { color: "#1F262E" },
            ticks: {
              color: "#59626D",
              maxTicksLimit: 9,
              font: { family: MONO, size: 9 },
              callback: (v) => String(Math.round(v)),
            },
          },
          y: {
            position: "left",
            grid: { color: "#1F262E", tickLength: 0 },
            border: { display: false },
            ticks: {
              color: "#7D8590",
              font: { family: MONO, size: 9 },
              maxTicksLimit: 6,
              callback: (v) => `$${(v / 1e6).toFixed(2)}M`,
            },
          },
          y1: {
            position: "right",
            beginAtZero: true,
            grid: { display: false },
            border: { display: false },
            ticks: {
              color: "#7D8590",
              font: { family: MONO, size: 9 },
              maxTicksLimit: 5,
              callback: (v) => `${Number(v).toFixed(1)}%`,
            },
          },
        },
      },
    });
  }

  function updateChart() {
    const chart = state.chart;
    if (state.fallback) {
      drawFallback();
      return;
    }
    if (!chart) return;

    const pts = state.history;
    chart.data.datasets[0].data = pts.map((p) => ({ x: p.t, y: p.protected }));
    chart.data.datasets[1].data = pts.map((p) => ({ x: p.t, y: p.unfiltered }));
    chart.data.datasets[2].data = pts.map((p) => ({ x: p.t, y: p.dd }));
    chart.data.datasets[3].data = state.markers.map((m) => ({ x: m.t, y: m.equity }));
    chart.update("none");
  }

  /* Canvas fallback used when the CDN chart library is unreachable. */
  function drawFallback() {
    const canvas = $("equity-chart");
    if (!canvas) return;
    const wrap = canvas.parentElement;
    const dpr = window.devicePixelRatio || 1;
    const w = wrap.clientWidth - 32;
    const h = wrap.clientHeight - 20;
    if (w <= 0 || h <= 0) return;
    canvas.width = w * dpr;
    canvas.height = h * dpr;
    canvas.style.width = `${w}px`;
    canvas.style.height = `${h}px`;

    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);

    const pts = state.history;
    if (pts.length < 2) return;

    const xs = pts.map((p) => p.t);
    const xMin = xs[0];
    const xMax = xs[xs.length - 1];
    const ys = pts.flatMap((p) => [p.protected, p.unfiltered]);
    let yMin = Math.min(...ys);
    let yMax = Math.max(...ys);
    const pad = (yMax - yMin) * 0.08 || 1000;
    yMin -= pad;
    yMax += pad;

    const px = (t) => ((t - xMin) / Math.max(1, xMax - xMin)) * (w - 8) + 4;
    const py = (v) => h - ((v - yMin) / Math.max(1, yMax - yMin)) * (h - 8) - 4;

    ctx.strokeStyle = "#1F262E";
    ctx.lineWidth = 1;
    for (let i = 1; i < 5; i += 1) {
      const y = (h / 5) * i;
      ctx.beginPath();
      ctx.moveTo(0, y);
      ctx.lineTo(w, y);
      ctx.stroke();
    }

    const line = (key, color, dashed) => {
      ctx.beginPath();
      pts.forEach((p, i) => {
        const x = px(p.t);
        const y = py(p[key]);
        if (i === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      });
      ctx.strokeStyle = color;
      ctx.lineWidth = 1.4;
      ctx.setLineDash(dashed ? [4, 3] : []);
      ctx.stroke();
      ctx.setLineDash([]);
    };

    line("unfiltered", "#38BDF8", true);
    line("protected", "#10B981", false);

    ctx.fillStyle = "#EF4444";
    for (const m of state.markers) {
      ctx.fillRect(px(m.t) - 2, py(m.equity) - 2, 4, 4);
    }
  }

  /* ------------------------------------------------------------- controls */

  const SLIDERS = [
    { id: "max-leverage", key: "max_leverage", out: "out-leverage", fmt: (v) => `${v.toFixed(2)}x` },
    { id: "max-drawdown", key: "max_drawdown_pct", out: "out-drawdown", fmt: (v) => `${v.toFixed(2)}%` },
    { id: "max-deviation", key: "max_deviation_pct", out: "out-deviation", fmt: (v) => `${v.toFixed(2)}%` },
    { id: "max-order", key: "max_order_pct", out: "out-order", fmt: (v) => `${v.toFixed(1)}%` },
  ];

  function syncControls(cfg) {
    if (!cfg) return;
    // Do not fight the operator while they are dragging.
    if (Date.now() - state.lastSliderAt < 1400) return;
    for (const s of SLIDERS) {
      const input = $(s.id);
      const value = Number(cfg[s.key]);
      if (!input || !Number.isFinite(value)) continue;
      if (Math.abs(Number(input.value) - value) > 1e-9) input.value = String(value);
      $(s.out).textContent = s.fmt(value);
    }
  }

  async function post(url, body) {
    const payload = { ...(body || {}) };
    if (state.mode === "serverless" && session) payload.session = session;
    const res = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await res.json().catch(() => ({}));
    if (data.session) session = data.session;
    if (data.state) applySnapshot(data.state);
    if (!res.ok) throw new Error(data.error || `${res.status}`);
    return data;
  }

  function setEventLog(text, tone = "") {
    const node = $("event-log");
    node.textContent = text;
    node.className = `event-log mono ${tone ? `is-${tone}` : ""}`;
  }

  let configTimer = null;

  function wireControls() {
    for (const s of SLIDERS) {
      const input = $(s.id);
      if (!input) continue;

      input.addEventListener("input", () => {
        state.lastSliderAt = Date.now();
        $(s.out).textContent = s.fmt(Number(input.value));
      });

      input.addEventListener("change", () => {
        state.lastSliderAt = Date.now();
        clearTimeout(configTimer);
        const payload = { [s.key]: Number(input.value) };
        configTimer = setTimeout(async () => {
          try {
            const res = await post("/api/config", payload);
            setEventLog(
              `${s.key} → ${s.fmt(Number(input.value))} pushed to OCaml${res.ok ? "" : " (rejected)"}`,
            );
          } catch (err) {
            setEventLog(`config push failed: ${err.message}`, "danger");
          }
        }, 160);
      });
    }

    const actions = [
      { id: "btn-crash", url: "/api/inject/flash-crash", label: "Flash crash injected · 14 ticks" },
      { id: "btn-hallucination", url: "/api/inject/hallucination", label: "Hallucination burst armed · 12 ticks" },
    ];

    for (const action of actions) {
      const btn = $(action.id);
      btn?.addEventListener("click", async () => {
        btn.disabled = true;
        try {
          await post(action.url);
          setEventLog(action.label, "alert");
        } catch (err) {
          setEventLog(`injection failed: ${err.message}`, "danger");
        } finally {
          setTimeout(() => {
            btn.disabled = false;
          }, 700);
        }
      });
    }

    $("btn-reset")?.addEventListener("click", async () => {
      const btn = $("btn-reset");
      btn.disabled = true;
      try {
        const res = await post("/api/reset");
        if (res.state) {
          state.snap = res.state;
          renderTelemetry(res.state);
        }
        setEventLog("Operator reset sent · kill-switch cleared · HWM rebased");
      } catch (err) {
        setEventLog(`reset failed: ${err.message}`, "danger");
      } finally {
        setTimeout(() => {
          btn.disabled = false;
        }, 600);
      }
    });

    document.addEventListener("keydown", (e) => {
      const tag = (e.target.tagName || "").toLowerCase();
      if (tag === "input" || tag === "textarea" || e.metaKey || e.ctrlKey) return;
      const map = { f: "btn-crash", h: "btn-hallucination", r: "btn-reset" };
      const id = map[e.key.toLowerCase()];
      if (id) {
        e.preventDefault();
        $(id)?.click();
      }
    });
  }

  /* ------------------------------------------------------------- snapshot */

  function applySnapshot(s) {
    if (!s) return;
    state.snap = s;
    const period = Number(s.tick_ms);
    if (Number.isFinite(period) && period > 0) state.tickMs = period;
    renderTelemetry(s);
  }

  function applyHistory(history) {
    state.history = (history || []).slice(-MAX_POINTS);
    $("chart-empty").classList.toggle("is-hidden", state.history.length > 0);
    updateChart();
  }

  function handleTick(payload) {
    if (!payload) return;
    if (payload.state) applySnapshot(payload.state);

    if (payload.point) {
      state.history.push(payload.point);
      if (state.history.length > MAX_POINTS) state.history.shift();
      $("chart-empty").classList.add("is-hidden");
    }

    if (Array.isArray(payload.markers) && payload.markers.length) {
      state.markers.push(...payload.markers);
      if (state.markers.length > 160) state.markers = state.markers.slice(-160);
    }

    pushOrders(payload.orders);
    updateChart();
  }

  /* ------------------------------------------------------------------ SSE */

  function connect() {
    if (typeof EventSource === "undefined") {
      setEventLog("EventSource unsupported by this browser", "danger");
      return;
    }

    const es = new EventSource("/api/stream");

    es.addEventListener("open", () => {
      state.streamOpen = true;
      if (state.snap) renderTelemetry(state.snap);
    });

    es.addEventListener("bootstrap", (event) => {
      const data = JSON.parse(event.data);
      state.streamOpen = true;
      state.counts = {};
      state.markers = data.markers || [];
      if (data.state) applySnapshot({ ...data.state, tick_ms: data.tick_ms });
      setEventLog("bootstrap complete · engine state replayed");

      resetTape();
      // Tape arrives newest-first: feed it oldest-first so the newest ends on top.
      pushOrders((data.orders || []).slice().reverse());
      applyHistory(data.history || []);
    });

    es.addEventListener("tick", (event) => {
      state.streamOpen = true;
      handleTick(JSON.parse(event.data));
    });

    for (const name of ["reset", "config", "inject"]) {
      es.addEventListener(name, (event) => {
        const data = JSON.parse(event.data);
        if (data.state) applySnapshot(data.state);
      });
    }

    es.addEventListener("error", () => {
      state.streamOpen = false;
      if (state.snap) renderTelemetry(state.snap);
      $("footer-status").textContent = "stream interrupted · retrying";
    });
  }

  /* --------------------------------------------------------------- boot */

  function clockTick() {
    const elapsed = Math.floor((Date.now() - state.startedAt) / 1000);
    const hh = String(Math.floor(elapsed / 3600)).padStart(2, "0");
    const mm = String(Math.floor((elapsed % 3600) / 60)).padStart(2, "0");
    const ss = String(elapsed % 60).padStart(2, "0");
    $("clock").textContent = `${hh}:${mm}:${ss}`;
  }

  /* ------------------------------------------------------- serverless mode */

  async function startServerless(health) {
    state.mode = "serverless";
    state.streamOpen = true;
    try {
      const boot = await fetch("/api/bootstrap").then((r) => r.json());
      if (!boot.ok) throw new Error(boot.error || "bootstrap failed");
      session = boot.session;
      state.tickMs = Number(boot.tick_ms || health?.tick_ms) || state.tickMs;
      applySnapshot(boot.state);
      resetTape();
      pushOrders((boot.orders || []).slice());
      applyHistory(boot.history || []);
      setEventLog("serverless session · risk state carried per request");
      serverlessStep();
    } catch (err) {
      setEventLog(`serverless bootstrap failed: ${err.message}`, "danger");
      $("footer-status").textContent = "serverless bootstrap failed";
    }
  }

  async function serverlessStep() {
    if (state.mode !== "serverless") return;
    try {
      const res = await fetch("/api/step", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ session }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || !data.ok) throw new Error(data.error || `HTTP ${res.status}`);
      if (data.session) session = data.session;
      state.streamOpen = true;
      handleTick(data);
    } catch (err) {
      state.streamOpen = false;
      if (state.snap) renderTelemetry(state.snap);
      $("footer-status").textContent = `serverless error: ${err.message}`;
    } finally {
      if (state.mode === "serverless") {
        stepTimer = setTimeout(serverlessStep, Math.max(120, state.tickMs));
      }
    }
  }

  async function boot() {
    resetTape();
    initChart();
    wireControls();
    clockTick();
    setInterval(clockTick, 1000);

    let health = null;
    try {
      health = await fetch("/api/health").then((r) => r.json());
    } catch {
      health = null;
    }

    if (health && health.mode === "serverless") {
      await startServerless(health);
      return;
    }

    state.mode = "warm";
    try {
      const s = await fetch("/api/state").then((r) => r.json());
      s.tick_ms = s.tick_ms || state.tickMs;
      applySnapshot(s);
    } catch {
      setEventLog("bridge unreachable · start backend/bridge.py", "danger");
    }
    connect();
  }

  document.addEventListener("DOMContentLoaded", boot);
})();
