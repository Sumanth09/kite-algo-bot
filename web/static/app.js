// Upstox Algo Bot dashboard — vanilla JS control panel.
const $ = (id) => document.getElementById(id);
const api = async (path, method = "GET", body = null) => {
  const opts = { method, headers: { "Content-Type": "application/json" } };
  if (body) opts.body = JSON.stringify(body);
  const r = await fetch(path, opts);
  return r.json();
};
const fmt = (n, d = 0) => (n == null ? "—" : Number(n).toLocaleString("en-IN", { maximumFractionDigits: d }));
const cls = (n) => (n > 0 ? "pos" : n < 0 ? "neg" : "");
function toast(msg) {
  const t = $("toast"); t.textContent = msg; t.style.display = "block";
  clearTimeout(window._tt); window._tt = setTimeout(() => (t.style.display = "none"), 3500);
}

let selectedStyle = "intraday";
let btChart = null;

// ---------- tabs ----------
document.querySelectorAll(".tab").forEach((tab) => {
  tab.onclick = () => {
    document.querySelectorAll(".tab").forEach((t) => t.classList.remove("active"));
    document.querySelectorAll(".view").forEach((v) => v.classList.remove("active"));
    tab.classList.add("active");
    $("view-" + tab.dataset.view).classList.add("active");
  };
});

// ---------- setup ----------
async function loadConfig() {
  const c = await api("/api/config");
  selectedStyle = c.style || "intraday";
  applyStyleToggle();
  $("cfgCapital").value = c.capital ?? 200000;
  const preset = c.universe_preset || "custom";
  $("cfgUniversePreset").value = preset;
  $("cfgUniverse").value = (c.universe || []).join(", ");
  updateUniverseControl();
  const us = c._universe_status || {};
  $("universeStatus").textContent = preset === "custom"
    ? `Custom universe · ${(c.universe || []).length} symbols`
    : `${(c.universe || []).length} constituents · ${us.source || "NSE index feed"}${us.updated_at ? " · updated " + us.updated_at : ""}${us.warning ? " · NSE temporarily unavailable; using cached membership" : ""}`;
  $("cfgRiskPer").value = c.risk?.max_risk_per_trade_pct ?? 0.5;
  $("cfgDailyLoss").value = c.risk?.max_daily_loss_pct ?? 3;
  $("cfgMaxPos").value = c.risk?.max_open_positions ?? 4;
  $("cfgMinScore").value = c.scoring?.min_score_to_trade ?? 65;
  $("cfgMinFinal").value = c.decision?.min_final_score ?? 60;
  $("cfgEvents").checked = c.events?.enabled ?? true;
  $("cfgInter").checked = c.intermarket?.enabled ?? true;
  renderStrategies(c._strategy_list || []);
  $("styleBadge").textContent = "style: " + selectedStyle;
}

function updateUniverseControl() {
  const custom = $("cfgUniversePreset").value === "custom";
  $("customUniverseWrap").style.display = custom ? "block" : "none";
  if (custom) $("universeStatus").textContent = `Custom universe · ${$("cfgUniverse").value.split(",").map(s => s.trim()).filter(Boolean).length} symbols`;
}
$("cfgUniversePreset").onchange = updateUniverseControl;

function applyStyleToggle() {
  const savedInterval = selectedStyle === "swing" ? "day" : "minute";
  if ($("btDataInterval")) $("btDataInterval").value = savedInterval;
  if ($("histInterval")) $("histInterval").value = savedInterval;
  document.querySelectorAll("#styleToggle button").forEach((b) =>
    b.classList.toggle("on", b.dataset.style === selectedStyle));
  $("styleHint").textContent = selectedStyle === "swing"
    ? "Swing: daily candles, CNC delivery, positions held for days–weeks (3 swing strategies)."
    : "Intraday: minute candles, MIS, auto square-off same day (7 intraday strategies).";
  document.querySelectorAll("#stratList .strat").forEach((el) => {
    const ok = el.dataset.styles.split(",").includes(selectedStyle);
    el.style.opacity = ok ? "1" : "0.35";
  });
}
document.querySelectorAll("#styleToggle button").forEach((b) => {
  b.onclick = () => { selectedStyle = b.dataset.style; applyStyleToggle(); };
});
$("btStyle").onchange = () => {
  const style = $("btStyle").value || selectedStyle;
  const interval = style === "swing" ? "day" : "minute";
  $("btDataInterval").value = interval;
  $("histInterval").value = interval;
};

function renderStrategies(list) {
  $("stratList").innerHTML = list.map((s) => `
    <div class="strat" data-styles="${s.styles.join(",")}">
      <input type="checkbox" style="width:auto" data-strat="${s.name}" ${s.enabled ? "checked" : ""}/>
      <span>${s.name}</span>
      <span class="styles">${s.styles.join(" · ")}</span>
    </div>`).join("");
  applyStyleToggle();
}

function collectPatch() {
  const stratsEnabled = {};
  document.querySelectorAll("#stratList input[data-strat]").forEach((c) => {
    stratsEnabled[c.dataset.strat] = c.checked;
  });
  return {
    style: selectedStyle,
    capital: Number($("cfgCapital").value),
    universe_preset: $("cfgUniversePreset").value === "custom" ? "" : $("cfgUniversePreset").value,
    universe: $("cfgUniversePreset").value === "custom" ? $("cfgUniverse").value.split(",").map((s) => s.trim()).filter(Boolean) : [],
    risk: {
      max_risk_per_trade_pct: Number($("cfgRiskPer").value),
      max_daily_loss_pct: Number($("cfgDailyLoss").value),
      max_open_positions: Number($("cfgMaxPos").value),
    },
    scoring: { min_score_to_trade: Number($("cfgMinScore").value) },
    decision: { min_final_score: Number($("cfgMinFinal").value) },
    events: { enabled: $("cfgEvents").checked },
    intermarket: { enabled: $("cfgInter").checked },
    strategies_enabled: stratsEnabled,
  };
}

$("btnApply").onclick = async () => {
  await api("/api/config", "POST", { patch: collectPatch() });
  $("styleBadge").textContent = "style: " + selectedStyle;
  $("setupMsg").textContent = "Applied (session).";
  toast("Settings applied for this session.");
};
$("btnSave").onclick = async () => {
  await api("/api/config", "POST", { patch: collectPatch() });
  await api("/api/config/save", "POST");
  $("setupMsg").textContent = "Saved to config.yaml.";
  toast("Saved to config.yaml.");
};

// ---------- Upstox OAuth ----------
async function refreshUpstoxConnection() {
  const status = $("authStatus");
  if (!status) return;
  try {
    const r = await api("/api/auth/status");
    if (r.connected) {
      $("btnAuthUrl").textContent = "Reconnect Upstox";
      status.innerHTML = `<span class="pos">● Upstox is connected${r.user ? " as " + r.user : ""}.</span>`;
    } else {
      $("btnAuthUrl").textContent = "Connect Upstox";
      status.innerHTML = `<span class="muted">● ${r.message || "Upstox is not connected."}</span>`;
    }
  } catch (e) {
    status.textContent = "Unable to check Upstox connection status right now.";
  }
}
window.addEventListener("focus", refreshUpstoxConnection);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) refreshUpstoxConnection();
});

$("btnAuthUrl").onclick = async () => {
  const r = await api("/api/auth/url");
  $("authUrlBox").innerHTML = r.ok
    ? `<a href="${r.url}" target="_blank" rel="noopener">Continue to Upstox login ↗</a>`
    : `<span class="neg">${r.error}</span>`;
  if (r.ok) {
    $("authStatus").textContent = "Waiting for Upstox authorization…";
    window.open(r.url, "_blank", "noopener");
  }
};

// ---------- persistent Upstox historical data ----------
function localIsoDate(d) {
  const x = new Date(d.getTime() - d.getTimezoneOffset() * 60000);
  return x.toISOString().slice(0, 10);
}
function initHistoryDates() {
  const today = new Date();
  const start = new Date(today); start.setDate(start.getDate() - 30);
  $("histStart").value = localIsoDate(start);
  $("histEnd").value = localIsoDate(today);
  $("btStart").value = localIsoDate(start);
  $("btEnd").value = localIsoDate(today);
}
function renderHistoryStatus(s) {
  const p = s.progress || {};
  const cache = s.cache || {};
  $("histProgress").textContent = p.running
    ? `Downloading ${p.processed || 0}/${p.total || 0}: ${p.stage || "Starting"} · ${fmt(p.saved_candles || 0)} candles saved`
    : `${fmt(cache.total_candles || 0)} candles stored · ${(cache.datasets || []).length} symbol/interval datasets · ${cache.storage || "local storage"}`;
  if (s.error) $("histMsg").textContent = s.error;
  const table = $("histTable");
  table.replaceChildren();
  const head = document.createElement("tr");
  ["Symbol", "Interval", "Candles", "From", "To"].forEach((v) => {
    const th = document.createElement("th"); th.textContent = v; head.appendChild(th);
  });
  table.appendChild(head);
  (cache.datasets || []).forEach((d) => {
    const tr = document.createElement("tr");
    [d.symbol, d.interval, fmt(d.candles), d.from || "—", d.to || "—"].forEach((v) => {
      const td = document.createElement("td"); td.textContent = v; tr.appendChild(td);
    });
    table.appendChild(tr);
  });
  if (!(cache.datasets || []).length) {
    const tr = document.createElement("tr"), td = document.createElement("td");
    td.colSpan = 5; td.textContent = "No saved historical candles yet."; tr.appendChild(td); table.appendChild(tr);
  }
}
async function refreshHistoryStatus() {
  try {
    const s = await api("/api/history/status");
    renderHistoryStatus(s);
    $("btnHistoryDownload").disabled = !!s.running;
    if (s.running) setTimeout(refreshHistoryStatus, 2500);
  } catch (e) { $("histMsg").textContent = "Historical-data cache status will be available after the safe restart."; }
}
$("btnHistoryRefresh").onclick = refreshHistoryStatus;
$("btnHistoryDownload").onclick = async () => {
  const symbols = $("histSymbols").value.split(",").map((v) => v.trim()).filter(Boolean);
  const body = {
    start_date: $("histStart").value, end_date: $("histEnd").value,
    interval: $("histInterval").value, symbols: symbols.length ? symbols : null,
  };
  $("histMsg").textContent = "Starting Upstox historical download…";
  $("btStart").value = body.start_date;
  $("btEnd").value = body.end_date;
  $("btDataInterval").value = body.interval;
  $("btnHistoryDownload").disabled = true;
  try {
    const r = await api("/api/history/download", "POST", body);
    if (!r.ok) {
      $("histMsg").textContent = r.error || "Could not start download.";
      $("btnHistoryDownload").disabled = false;
      return;
    }
    $("histMsg").textContent = "Download started. You can continue using the dashboard.";
    refreshHistoryStatus();
  } catch (e) {
    $("histMsg").textContent = "Historical download request failed.";
    $("btnHistoryDownload").disabled = false;
  }
};

// ---------- backtest ----------
$("btnBacktest").onclick = async () => {
  const r = await api("/api/backtest", "POST", {
    style: $("btStyle").value || null, days: Number($("btDays").value), walkforward: $("btWf").checked,
    data_source: $("btDataSource").value, data_interval: $("btDataInterval").value,
    data_start: $("btStart").value || null, data_end: $("btEnd").value || null,
  });
  if (!r.ok) return toast(r.error || "Could not start.");
  $("btResults").style.display = "none";
  $("btProgressCard").style.display = "block";
  $("btMsg").textContent = "Running…"; $("btnBacktest").disabled = true;
  $("btnCancelBacktest").style.display = "inline-block"; $("btnCancelBacktest").disabled = false;
  pollBacktest();
};
function renderBacktestProgress(p = {}) {
  $("btProgressCard").style.display = "block";
  const pct = Math.max(0, Math.min(100, Number(p.percent || 0)));
  $("btPercent").textContent = pct + "%";
  $("btProgressBar").style.width = pct + "%";
  $("btStage").textContent = p.stage || "Starting";
  $("btProgressDetail").textContent = p.detail || "";
  const eta = p.estimated_remaining_seconds == null ? NaN : Number(p.estimated_remaining_seconds);
  if (p.stage === "Completed") {
    $("btEta").textContent = "Backtest completed";
  } else if (p.stage === "Cancelled" || p.stage === "Failed") {
    $("btEta").textContent = "No completion estimate";
  } else if (Number.isFinite(eta) && eta >= 0 && p.total > 0) {
    const mins = Math.floor(eta / 60), secs = eta % 60;
    $("btEta").textContent = `Estimated time remaining: ${mins > 0 ? mins + "m " : ""}${secs}s (simulation phase)`;
  } else {
    $("btEta").textContent = p.stage === "Simulating strategy" ? "Estimated time remaining: calibrating…" : "Estimated time remaining: calculating workload…";
  }
  $("btCounts").textContent = p.total ? `Processed ${fmt(p.processed)} / ${fmt(p.total)} bar-events` : "Preparing workload…";
  $("btUpdated").textContent = p.updated_at ? "Updated " + p.updated_at.replace("T", " ") : "Waiting for update";
  const activity = $("btActivity");
  activity.replaceChildren();
  (p.activity || []).slice().reverse().forEach((item) => {
    const tr = document.createElement("tr");
    const time = document.createElement("td");
    const stage = document.createElement("td");
    const message = document.createElement("td");
    time.textContent = (item.time || "").replace("T", " ");
    stage.textContent = item.stage || "";
    message.textContent = item.message || "";
    tr.append(time, stage, message);
    activity.appendChild(tr);
  });
  if (!activity.children.length) {
    const tr = document.createElement("tr"), td = document.createElement("td");
    td.className = "muted"; td.textContent = "Waiting for activity…"; tr.appendChild(td); activity.appendChild(tr);
  }
}
async function pollBacktest() {
  try {
    const s = await api("/api/backtest/status");
    renderBacktestProgress(s.progress);
    if (s.running) { setTimeout(pollBacktest, 800); return; }
    $("btnBacktest").disabled = false;
    $("btnCancelBacktest").style.display = "none";
    if (s.error) { $("btMsg").textContent = "Error: " + s.error; return; }
    if (s.result) { $("btMsg").textContent = "Done " + s.result.finished_at; renderBacktest(s.result); }
  } catch (e) {
    $("btMsg").textContent = "Unable to refresh backtest status; retrying…";
    setTimeout(pollBacktest, 2000);
  }
}
$("btnCancelBacktest").onclick = async () => {
  if (!confirm("Stop the current backtest? Partial results will be discarded.")) return;
  $("btnCancelBacktest").disabled = true;
  $("btMsg").textContent = "Cancelling backtest…";
  try { const r = await api("/api/backtest/cancel", "POST", {}); if (!r.ok) { toast(r.error || "Could not cancel backtest."); $("btnCancelBacktest").disabled = false; return; } pollBacktest(); }
  catch (e) { toast("Cancellation request failed."); $("btnCancelBacktest").disabled = false; }
};
function renderBacktest(res) {
  $("btResults").style.display = "block";
  const m = res.metrics;
  const cards = [
    ["Trades", fmt(m.trades)], ["Win %", fmt(m.win_rate, 1)],
    ["Net P&L", fmt(m.net_pnl, 0), cls(m.net_pnl)], ["Profit factor", fmt(m.profit_factor, 2)],
    ["Expectancy", fmt(m.expectancy, 0), cls(m.expectancy)], ["Avg win", fmt(m.avg_win, 0)],
    ["Avg loss", fmt(m.avg_loss, 0)], ["Max DD %", fmt(m.max_drawdown_pct, 2)],
  ];
  $("btMetrics").innerHTML = cards.map(([l, v, c]) =>
    `<div class="card metric"><div class="v ${c || ""}">${v}</div><div class="l">${l}</div></div>`).join("");

  $("btComparisonNote").textContent = res.comparison_note || "Strategies with completed trades are shown below.";
  const entries = Object.entries(res.by_strategy || {}).sort((a, b) => (b[1].net_pnl || 0) - (a[1].net_pnl || 0));
  const rows = entries.map(([n, s]) =>
    `<tr><td>${n}</td><td>${s.bars_checked ?? 0}</td><td>${s.signals_generated ?? 0}</td><td>${s.signals_allowed ?? 0}</td><td>${s.signals_blocked ?? 0}</td><td>${s.risk_rejections ?? 0}</td><td>${s.entries_filled ?? 0}</td><td>${s.trades ?? 0}</td><td>${fmt(s.win_rate, 1)}</td><td class="${cls(s.net_pnl)}">${fmt(s.net_pnl, 0)}</td><td>${fmt(s.profit_factor, 2)}</td></tr>`).join("");
  $("btStratTable").innerHTML = `<tr><th>strategy</th><th>bars checked</th><th>signals</th><th>score passed</th><th>score blocked</th><th>risk rejected</th><th>entries</th><th>trades</th><th>win%</th><th>net</th><th>PF</th></tr>${rows}`;

  $("btTrades").innerHTML = tradeTable(res.trades);
  drawEquity(res.equity_curve);
}
function drawEquity(curve) {
  if (typeof Chart === "undefined") return;
  const ctx = $("btChart").getContext("2d");
  if (btChart) btChart.destroy();
  btChart = new Chart(ctx, {
    type: "line",
    data: { labels: curve.map((_, i) => i), datasets: [{ data: curve, borderColor: "#2f81f7",
      backgroundColor: "rgba(47,129,247,.1)", fill: true, pointRadius: 0, borderWidth: 2 }] },
    options: { plugins: { legend: { display: false } }, scales: {
      x: { display: false }, y: { ticks: { color: "#8b98a9" }, grid: { color: "#2a3242" } } } },
  });
}

// ---------- session (paper/live) ----------
function updateModeHint() {
  const feed = $("sesData").value, mode = $("sesMode").value;
  $("simOpts").style.display = feed === "sim" ? "flex" : "none";
  let msg, warn = false;
  if (feed === "sim" && mode === "paper") msg = "Offline demo: synthetic data, simulated fills.";
  else if (feed === "sim" && mode === "live") { msg = "⚠ Live orders need the Upstox live data feed — switch data feed to Live."; warn = true; }
  else if (feed === "live" && mode === "paper") msg = "Real Upstox market data → simulated fills (no real orders). Safe way to watch the bot live.";
  else { msg = "⚠ REAL market data AND REAL orders. Requires mode=live + ALLOW_LIVE=true + valid token."; warn = true; }
  $("modeHint").innerHTML = warn ? `<span class="neg">${msg}</span>` : msg;
}
$("sesData").onchange = updateModeHint;
$("sesMode").onchange = updateModeHint;

$("btnUpstoxTest").onclick = async () => {
  $("upstoxTestMsg").textContent = "Testing…";
  const r = await api("/api/upstox/test");
  if (!r.ok) { $("upstoxTestMsg").innerHTML = `<span class="neg">${r.error}</span>`; return; }
  const chips = Object.entries(r.ltps || {}).map(([k, v]) => `${k} ${fmt(v, 2)}`).join(" · ");
  $("upstoxTestMsg").innerHTML = `<span class="pos">Connected to Upstox as ${r.user}.</span> ${chips}`;
};

$("btnStart").onclick = async () => {
  const feed = $("sesData").value, mode = $("sesMode").value;
  if (feed === "live" && mode === "paper" && !confirm("Connect to the LIVE Upstox market feed? No real orders will be placed; fills are simulated.")) return;
  const r = await api("/api/session/start", "POST", {
    mode, data_feed: feed, style: $("sesStyle").value || null,
    days: Number($("sesDays").value), speed: Number($("sesSpeed").value),
  });
  if (!r.ok) return toast(r.error || "Could not start.");
  toast(`Session started — ${r.mode} on ${r.data_feed} data.`);
};
$("btnStop").onclick = async () => { await api("/api/session/stop", "POST"); toast("Stopping…"); };

function tradeTable(trades) {
  if (!trades || !trades.length) return `<tr><td class="muted">No trades yet.</td></tr>`;
  const head = `<tr><th>symbol</th><th>side</th><th>strat</th><th>qty</th><th>entry</th><th>exit</th><th>reason</th><th>net</th></tr>`;
  const rows = trades.slice().reverse().map((t) =>
    `<tr><td>${t.symbol}</td><td><span class="pill ${t.side.toLowerCase()}">${t.side}</span></td>
      <td>${t.strategy}</td><td>${t.qty}</td><td>${fmt(t.entry, 2)}</td><td>${fmt(t.exit, 2)}</td>
      <td class="muted">${t.exit_reason}</td><td class="${cls(t.net_pnl)}">${fmt(t.net_pnl, 0)}</td></tr>`).join("");
  return head + rows;
}

async function pollStatus() {
  try {
    const s = await api("/api/status");
    const active = s.session && s.session.active;
    $("sessionBadge").innerHTML = `<span class="dot ${active ? "on" : "off"}"></span> ${active ? (s.session.mode + " · " + (s.session.style || "")) : "idle"}`;
    const scheduler = s.scheduler || {};
    const schedulerParts = [
      scheduler.enabled ? `Enabled · ${scheduler.start_time || "09:10"} IST` : "Disabled",
      `Mode: ${scheduler.mode || "paper"}`,
      `Scheduler: ${scheduler.running ? "running" : "not running"}`,
      scheduler.last_started_date ? `Last started: ${scheduler.last_started_date}` : "Not started today",
    ];
    if (scheduler.last_error) schedulerParts.push(`Waiting/retry: ${scheduler.last_error}`);
    $("schedulerStatus").textContent = schedulerParts.join(" · ");
    $("btnStop").disabled = !active;
    $("btnStart").disabled = !!active;
    $("sesProgress").style.width = Math.round((s.progress || 0) * 100) + "%";

    $("killBox").innerHTML = s.kill_switch
      ? `<span class="pill block">KILL SWITCH: ${s.kill_switch}</span>` : "";

    const d = s.data;
    if (d && d.data_feed === "live") {
      const conn = d.ws_connected ? `<span class="pos">● websocket connected</span>` : `<span class="neg">● websocket down</span>`;
      const chips = Object.entries(d.ltps || {}).map(([k, v]) => `${k} ${fmt(v, 2)}`).join(" · ");
      $("feedStatus").innerHTML = `${conn} &nbsp; <span class="muted">${chips}</span>`;
    } else if (active) {
      $("feedStatus").innerHTML = `<span class="muted">● simulated feed</span>`;
    } else {
      $("feedStatus").innerHTML = "";
    }

    const m = [
      ["Equity", fmt(s.equity, 0)], ["Realized", fmt(s.realized_pnl, 0), cls(s.realized_pnl)],
      ["Unrealized", fmt(s.unrealized_pnl, 0), cls(s.unrealized_pnl)], ["Open risk", fmt(s.open_risk, 0)],
    ];
    $("liveMetrics").innerHTML = m.map(([l, v, c]) =>
      `<div class="card metric"><div class="v ${c || ""}">${v}</div><div class="l">${l}</div></div>`).join("");

    const pos = s.positions || [];
    $("livePositions").innerHTML = pos.length
      ? `<tr><th>sym</th><th>side</th><th>qty</th><th>entry</th><th>px</th><th>stop</th><th>target</th><th>uPnL</th></tr>` +
        pos.map((p) => `<tr><td>${p.symbol}</td><td><span class="pill ${p.side.toLowerCase()}">${p.side}</span></td>
          <td>${p.qty}</td><td>${fmt(p.entry, 2)}</td><td>${fmt(p.price, 2)}</td><td>${fmt(p.stop, 2)}</td>
          <td>${fmt(p.target, 2)}</td><td class="${cls(p.unrealized)}">${fmt(p.unrealized, 0)}</td></tr>`).join("")
      : `<tr><td class="muted">No open positions.</td></tr>`;

    if (active || pos.length || s.trades_count) {
      const [dec, tr] = await Promise.all([api("/api/decisions?limit=40"), api("/api/trades")]);
      renderDecisions(dec);
      $("liveTrades").innerHTML = tradeTable(tr);
    }
  } catch (e) { /* ignore transient */ }
  setTimeout(pollStatus, 1500);
}

function renderDecisions(dec) {
  if (!dec || !dec.length) { $("liveDecisions").innerHTML = `<tr><td class="muted">No decisions yet.</td></tr>`; return; }
  const head = `<tr><th>sym</th><th>strat</th><th></th><th>final</th><th>scores (t/e/x/l/r/rk)</th><th>reason</th></tr>`;
  const rows = dec.map((d) => {
    const sc = d.scores || {};
    const s6 = `${fmt(sc.technical)}/${fmt(sc.event)}/${fmt(sc.intermarket)}/${fmt(sc.liquidity)}/${fmt(sc.regime)}/${fmt(sc.risk)}`;
    const verdict = d.trade_allowed ? `<span class="pill allow">ALLOW</span>` : `<span class="pill block">BLOCK</span>`;
    const reason = (d.rejection_reasons || []).join("; ");
    return `<tr><td>${d.symbol}</td><td>${d.strategy}</td><td>${verdict}</td>
      <td>${fmt(d.final_score, 1)}</td><td class="scores">${s6}</td><td class="muted">${reason}</td></tr>`;
  }).join("");
  $("liveDecisions").innerHTML = head + rows;
}

loadConfig();
initHistoryDates();
refreshHistoryStatus();
refreshUpstoxConnection();
updateModeHint();
api("/api/backtest/status").then((s) => {
  if (s.running || s.result || s.error) {
    $("btnBacktest").disabled = !!s.running;
    $("btnCancelBacktest").style.display = s.running ? "inline-block" : "none";
    pollBacktest();
  }
}).catch(() => {});
pollStatus();
