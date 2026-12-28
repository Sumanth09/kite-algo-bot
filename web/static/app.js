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
let lastScannerRefresh = 0;
let lastIntelRefresh = 0;

// ---------- tabs ----------
document.querySelectorAll(".tab").forEach((tab) => {
  tab.onclick = () => {
    document.querySelectorAll(".tab").forEach((t) => t.classList.remove("active"));
    document.querySelectorAll(".view").forEach((v) => v.classList.remove("active"));
    tab.classList.add("active");
    if (tab.dataset.view) {
      $("view-" + tab.dataset.view).classList.add("active");
      if (tab.dataset.view === "research") loadKnowledge();
    }
  };
});

// ---------- public market research ----------
async function loadKnowledge() {
  const btn = $("btnKnowledgeRefresh");
  if (btn) { btn.disabled = true; btn.textContent = "Refreshing…"; }
  try {
    const s = await api("/api/knowledge/status");
    const recent = s.recent || [];
    const sources = s.sources || [];
    const lessons = s.official_lessons || [];
    const enabled = !!s.enabled;
    const tiles = [
      ["Research layer", enabled ? "Enabled" : "Disabled"],
      ["Public items cached", fmt(s.community_items)],
      ["Sources configured", fmt(s.source_count)],
      ["Last refresh", s.last_refresh ? new Date(s.last_refresh).toLocaleString("en-IN") : "Not yet"]
    ];
    $("knowledgeMetrics").innerHTML = tiles.map(([label,value]) =>
      '<div class="intel-tile blue"><strong>' + safeCell(value) + '</strong><span>' + label + '</span></div>'
    ).join("");
    $("knowledgeStatus").textContent = (s.mode || "Unknown mode") +
      " · Execution authority: " + (s.execution_authority ? "enabled" : "disabled") +
      " · Public research is advisory only; it cannot create orders or override risk controls.";
    $("knowledgeSources").innerHTML = sources.length
      ? '<ul>' + sources.map(x => '<li>' + safeCell(x) + '</li>').join("") + '</ul>'
      : "No sources are currently configured.";
    $("knowledgeLessons").innerHTML = lessons.length
      ? lessons.map(x => '<p><strong>' + safeCell(x.name) + '</strong> — ' + safeCell(x.lesson) +
          ' <a href="' + safeCell(x.url) + '" target="_blank" rel="noopener">Official reference</a></p>').join("")
      : "No official references available.";
    $("knowledgeRecent").innerHTML = recent.length
      ? '<tr><th>Source</th><th>Discussion</th><th>Published</th><th>Type</th></tr>' +
        recent.slice(0,30).map(x => '<tr><td>' + safeCell(x.source) + '</td><td><a href="' +
          safeCell(x.url) + '" target="_blank" rel="noopener">' + safeCell(x.title) +
          '</a><div class="muted">' + safeCell(x.summary || "") + '</div></td><td>' +
          safeCell(x.published || "—") + '</td><td>' + (x.risk_topic ? "Risk topic" : "General") +
          '</td></tr>').join("")
      : '<tr><td class="muted">No public items cached yet.</td></tr>';
    $("knowledgeErrors").textContent = (s.last_errors || []).length
      ? "Source availability notes: " + s.last_errors.join(" · ")
      : "";
  } catch (e) {
    $("knowledgeStatus").textContent = "Could not load research status: " + (e.message || e);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "Refresh research"; }
  }
}
if ($("btnKnowledgeRefresh")) $("btnKnowledgeRefresh").onclick = async () => {
  const btn = $("btnKnowledgeRefresh");
  btn.disabled = true; btn.textContent = "Refreshing…";
  try {
    const r = await api("/api/knowledge/refresh", "POST", {});
    toast(r.error || (r.ok === false ? "Refresh did not complete." : "Research refresh requested."));
  } catch (e) { toast("Research refresh failed: " + (e.message || e)); }
  await loadKnowledge();
};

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

$("btnLoadTradeHistory").onclick = async () => {
  const btn = $("btnLoadTradeHistory"); btn.disabled = true; btn.textContent = "Loading archive…";
  try {
    const rows = await api("/api/trades/history");
    $("historicalTrades").innerHTML = tradeTable(rows);
    $("tradeHistoryCount").textContent = ` · ${rows.length} historical trades across all symbols`;
    btn.textContent = "Refresh historical trades";
  } catch (e) {
    $("historicalTrades").innerHTML = `<tr><td class="muted">Could not load trade history.</td></tr>`;
    btn.textContent = "Retry loading history";
  } finally { btn.disabled = false; }
};

function tradeTable(trades) {
  if (!trades || !trades.length) return `<tr><td class="muted">No trades yet.</td></tr>`;
  const head = `<tr><th>date</th><th>symbol</th><th>side</th><th>strategy</th><th>shares</th><th>entry</th><th>exit</th><th>gross P&amp;L</th><th>charges</th><th>net P&amp;L</th><th>exit reason</th></tr>`;
  const rows = trades.slice().reverse().map((t) =>
    `<tr><td>${t.trade_date || (t.exit_time || "").slice(0, 10)}</td><td>${t.symbol}</td><td><span class="pill ${(t.side || "").toLowerCase()}">${t.side}</span></td>
      <td>${t.strategy}</td><td>${t.qty}</td><td>${fmt(t.entry, 2)}</td><td>${fmt(t.exit, 2)}</td>
      <td class="${cls(t.gross_pnl)}">${fmt(t.gross_pnl, 2)}</td><td>${fmt(t.charges_est, 2)}</td>
      <td class="${cls(t.net_pnl)}">${fmt(t.net_pnl, 2)}</td><td class="muted">${t.exit_reason}</td></tr>`).join("");
  return head + rows;
}

async function pollStatus() {
  try {
    const s = await api("/api/status");
    const active = s.session && s.session.active;
    const starting = !!(s.session && (s.session.starting || s.session.status === "starting"));
    const failed = s.session && s.session.status === "failed";
    const sessionState = active ? "Running" : starting ? "Starting" : failed ? "Failed" : "Stopped";
    $("sessionBadge").innerHTML = `<span class="dot ${active ? "on" : "off"}"></span> ${sessionState}${active ? (" · " + (s.session.mode || "paper") + " · " + (s.session.style || "")) : ""}`;
    const scheduler = s.scheduler || {};
    const schedulerParts = [
      scheduler.enabled ? `Enabled · ${scheduler.start_time || "09:10"} IST` : "Disabled",
      `Mode: ${scheduler.mode || "paper"}`,
      `Scheduler: ${scheduler.running ? "running" : "not running"}`,
      scheduler.last_started_date ? `Last started: ${scheduler.last_started_date}` : "Not started today",
      `Daily engine runs: ${s.daily_session_count ?? 0}`,
    ];
    if (scheduler.last_error) schedulerParts.push(`Waiting/retry: ${scheduler.last_error}`);
    const sp = s.session_progress || {};
    if (starting || active || failed) schedulerParts.push(`${sessionState}: ${sp.stage || s.session.status || ""}${sp.detail ? " — " + sp.detail : ""}${sp.total ? " (" + (sp.processed || 0) + "/" + sp.total + ")" : ""}`);
    $("schedulerStatus").textContent = schedulerParts.join(" · ");
    $("btnStop").disabled = !(active || starting);
    $("btnStart").disabled = !!(active || starting);
    const pct = Math.max(0, Math.min(100, Number(sp.percent ?? (active ? 100 : 0))));
    $("sesProgress").style.width = pct + "%";
    const progressDetail = sp.detail || sp.stage || (active ? "Paper session running" : "Waiting for session");
    const countDetail = sp.total ? " · " + (sp.processed || 0) + "/" + sp.total : "";
    const updatedDetail = sp.updated_at ? " · Updated " + sp.updated_at.replace("T", " ") : "";
    $("sesProgressText").textContent = sessionState + " · Overall startup " + pct + "% · " + (sp.stage || "Idle") + " — " + progressDetail + countDetail + updatedDetail;

    $("killBox").innerHTML = s.kill_switch
      ? `<span class="pill block">KILL SWITCH: ${s.kill_switch}</span>` : "";

    const d = s.data;
    const rd = s.runtime_diagnostics || {};
    const sd = s.strategy_diagnostics || {};
    const scanParts = [
      `Completed candles received: ${rd.bars_received ?? 0}`,
      `Symbols evaluated: ${rd.symbols_evaluated ?? 0}`,
      `Time blocked: ${rd.time_blocked ?? 0}`,
      `Already positioned: ${rd.position_blocked ?? 0}`,
      `Last candle: ${rd.last_bar_at || "not yet"}`,
      `Last symbol: ${rd.last_symbol || "—"}`,
      `Live-priced symbols: ${d?.symbols_with_prices ?? 0}/${d?.registered_symbols ?? 0}`,
      `Live ticks ingested: ${d?.live_ticks_received ?? 0}`,
      `Last quote batch rows: ${d?.last_poll_rows ?? 0}`,
      `Unmapped quote rows: ${d?.unmapped_quote_rows ?? 0}`,
      `Last live tick: ${d?.last_live_tick_at || "not yet"} ${d?.last_live_tick_symbol || ""}`,
      `Timeframe: ${d?.bar_interval || "—"}`,
    ];
    $("scanSummary").textContent = scanParts.join(" · ");
    if (Date.now() - lastScannerRefresh > 10000) {
      lastScannerRefresh = Date.now();
      api("/api/scanner").then((rows) => renderScanner(rows, rd)).catch(() => {});
    }
    if (Date.now() - lastIntelRefresh > 15000) {
      lastIntelRefresh = Date.now();
      api("/api/intelligence").then(renderIntelligence).catch(() => {});
    }
    const stratRows = Object.entries(sd).map(([name, v]) =>
      `<tr><td>${name}</td><td>${v.bars_checked ?? 0}</td><td>${v.no_signal ?? 0}</td><td>${v.signals_generated ?? 0}</td><td>${v.signals_allowed ?? 0}</td><td>${v.signals_blocked ?? 0}</td><td>${v.risk_rejections ?? 0}</td><td>${v.entries_filled ?? 0}</td><td>${v.errors ?? 0}</td></tr>`).join("");
    $("liveStrategyDiagnostics").innerHTML = `<tr><th>Strategy</th><th>Bars checked</th><th>No signal</th><th>Signals</th><th>Allowed</th><th>Blocked</th><th>Risk rejected</th><th>Fills</th><th>Errors</th></tr>${stratRows || `<tr><td colspan="9" class="muted">No strategy diagnostics available.</td></tr>`}`;
    if (d && d.data_feed === "live") {
      const conn = d.ws_connected ? `<span class="pos">● live quote polling connected</span>` : `<span class="neg">● live quote polling disconnected</span>`;
      const chips = Object.entries(d.ltps || {}).map(([k, v]) => `${k} ${fmt(v, 2)}`).join(" · ");
      $("feedStatus").innerHTML = `${conn} &nbsp; <span class="muted">${chips}</span>`;
    } else if (active) {
      $("feedStatus").innerHTML = `<span class="muted">● simulated feed</span>`;
    } else {
      $("feedStatus").innerHTML = "";
    }

    const totalPnl = Number(s.realized_pnl || 0) + Number(s.unrealized_pnl || 0);
    const m = [
      ["Total P&L", fmt(totalPnl, 0), cls(totalPnl)],
      ["Gross realized", fmt(s.gross_pnl, 2), cls(s.gross_pnl)],
      ["Charges", fmt(s.estimated_charges, 2)],
      ["Net realized", fmt(s.net_pnl ?? s.realized_pnl, 2), cls(s.net_pnl ?? s.realized_pnl)],
      ["Equity", fmt(s.equity, 0)], ["Unrealized", fmt(s.unrealized_pnl, 0), cls(s.unrealized_pnl)],
      ["Open risk", fmt(s.open_risk, 0)],
    ];
    $("liveMetrics").innerHTML = m.map(([l, v, c]) =>
      `<div class="card metric"><div class="v ${c || ""}">${v}</div><div class="l">${l}</div></div>`).join("");

    const pos = s.positions || [];
    $("livePositions").innerHTML = pos.length
      ? `<tr><th>Stock</th><th>Buy / Sell</th><th>Shares</th><th>Entry price</th><th>Current price</th><th>Stop-loss price</th><th>Target price</th><th>Current profit / loss</th></tr>` +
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

function renderIntelligence(data) {
  if (!data) return;
  const blocked = Number(data.time_blocked || 0);
  const evals = Number(data.evaluated_symbols || 0);
  const decisionCount = Number(data.decision_evaluations || 0);
  const ready = (data.opportunities || []).length;
  const tiles = [
    ["Stocks priced", fmt(data.feed?.priced_symbols) + "/" + fmt(data.feed?.registered_symbols), "blue"],
    ["Bars processed", fmt(evals), "purple"],
    ["Time-window blocked", fmt(blocked), "amber"],
    ["Trade-ready now", fmt(ready), ready ? "green" : "slate"]
  ];
  $("intelMetrics").innerHTML = tiles.map(([label, value, color]) =>
    '<div class="intel-tile ' + color + '"><strong>' + value + '</strong><span>' + label + '</span></div>').join("");
  const note = data.time_window_closed
    ? "Entry window closed: market data can continue updating, but fresh entries are disabled."
    : decisionCount
      ? fmt(decisionCount) + " logged strategy decisions are available for analysis."
      : "No strategy decision records in this session yet; this is different from having no live prices.";
  $("intelOpportunities").innerHTML = (data.opportunities || []).length
    ? '<tr><th>Stock</th><th>Signal</th><th>Strategy</th><th>Score</th></tr>' +
      data.opportunities.map(r => '<tr><td><b>' + safeCell(r.symbol) + '</b></td><td><span class="pill ' + String(r.signal).toLowerCase() + '">' + safeCell(r.signal) + '</span></td><td>' + safeCell(r.strategy) + '</td><td>' + fmt(r.score,1) + '</td></tr>').join("")
    : '<tr><td class="muted">' + safeCell(note) + '</td></tr>';
  const strategies = data.strategies || [];
  $("intelStrategies").innerHTML = '<tr><th>Strategy</th><th>Evaluated</th><th>Trades</th><th>Win %</th><th>Net P&amp;L</th><th>PF</th></tr>' +
    (strategies.length ? strategies.map(s => '<tr><td><b>' + safeCell(s.strategy) + '</b></td><td>' + fmt(s.evaluated) + '</td><td>' + fmt(s.trades) + '</td><td>' + (s.win_rate == null ? "—" : fmt(s.win_rate,1)+"%") + '</td><td class="' + cls(s.net_pnl) + '">' + fmt(s.net_pnl,0) + '</td><td>' + (s.profit_factor == null ? "—" : s.profit_factor) + '</td></tr>').join("") : '<tr><td colspan="6" class="muted">No strategy records yet.</td></tr>');
  const feed = data.feed || {};
  $("intelFeed").textContent = "Upstox " + (feed.connected ? "connected" : "disconnected") + " · " + fmt(feed.ticks) + " ticks · Last tick " + (feed.last_tick_at || "not yet") + (feed.last_tick_symbol ? " (" + feed.last_tick_symbol + ")" : "") + " · Unmapped quotes " + fmt(feed.unmapped_rows) + " · " + fmt(data.closed_trades) + " closed trades today · Net P&L ₹" + fmt(data.net_pnl,0);
}
function safeCell(value) {
  return String(value ?? "—").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
}

function renderScanner(rows, diagnostics = {}) {
  if (!Array.isArray(rows)) return;
  const timeBlocked = Number(diagnostics.time_blocked || 0) > 0;
  const viewRows = rows.map((r) => r.status === "WAITING" && timeBlocked
    ? { ...r, status: "TIME BLOCKED", reason: "Stock evaluated; entry window is closed, so new trades are disabled now." }
    : r);
  const ready = viewRows.filter((r) => r.status === "BUY READY").length;
  const blocked = viewRows.filter((r) => r.status === "BLOCKED").length;
  const timeClosed = viewRows.filter((r) => r.status === "TIME BLOCKED").length;
  const priced = viewRows.filter((r) => r.price != null).length;
  $("scannerSummary").textContent = `${viewRows.length} stocks in configured universe · ${priced} with live prices · ${ready} BUY-ready · ${blocked} rejected by filters · ${timeClosed} evaluated outside entry window. Updates every 10 seconds.`;
  const head = `<tr><th>Stock</th><th>Live price</th><th>Signal</th><th>Status</th><th>Strategy</th><th>Score</th><th>Why / rejection reason</th></tr>`;
  const ordered = viewRows.slice().sort((a, b) => (a.status === "BUY READY" ? -1 : b.status === "BUY READY" ? 1 : (b.score ?? -1) - (a.score ?? -1)));
  const body = ordered.map((r) => {
    const statusClass = r.status === "BUY READY" ? "pos" : (r.status === "BLOCKED" || r.status === "TIME BLOCKED") ? "neg" : "muted";
    const safe = (v) => String(v ?? "—").replace(/[&<>"']/g, (c) => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;", "'":"&#39;"}[c]));
    return `<tr><td>${safe(r.symbol)}</td><td>${fmt(r.price, 2)}</td><td>${safe(r.signal)}</td><td class="${statusClass}">${safe(r.status)}</td><td>${safe(r.strategy)}</td><td>${fmt(r.score, 1)}</td><td class="muted">${safe(r.reason)}</td></tr>`;
  }).join("");
  $("liveScanner").innerHTML = head + (body || `<tr><td colspan="7" class="muted">No scanner results yet.</td></tr>`);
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


async function pollIntelligent() {
  try {
    const s = await api("/api/intelligent/status");
    const totalPnl = Number(s.realized_pnl || 0) + Number(s.unrealized_pnl || 0);
    const tiles = [["Total P&L", "₹" + fmt(totalPnl,2), cls(totalPnl)],["Available cash", "₹" + fmt(s.available_cash,0)],["Invested in open stocks", "₹" + fmt(s.invested_value,0)],["Virtual equity", "₹" + fmt(s.equity,0)],["Open P&L", "₹" + fmt(s.unrealized_pnl,0)],["Gross realized", "₹" + fmt(s.gross_pnl,2), cls(s.gross_pnl)],["Charges", "₹" + fmt(s.estimated_charges,2)],["Net realized", "₹" + fmt(s.net_pnl ?? s.realized_pnl,2), cls(s.net_pnl ?? s.realized_pnl)],["Closed trades", fmt(s.closed_trades)]];
    $("intelligentMetrics").innerHTML = tiles.map(([l,v,c]) => '<div class="intel-tile blue"><strong class="' + (c || '') + '">' + safeCell(v) + '</strong><span>' + l + '</span></div>').join("");
    const scan=s.scanner||{}, diag=s.diagnostics||{}, prog=s.scan_progress||{};
    const regimeLabel = ({uptrend:"Bullish trend",downtrend:"Bearish trend",range:"Sideways",high_volatility:"High volatility",unknown:"Waiting for market data"})[s.market_regime] || "Waiting for market data";
    $("intelligentStatus").textContent = "Scanner: " + (scan.status||s.status||"starting") + " · Market: " + regimeLabel + " · Entry cutoff: " + (s.entry_cutoff||"14:45") + " · Square-off: " + (s.square_off_time||"15:10") + " · Paper only";
    const coverage = Math.max(0, Math.min(100, Number(prog.coverage_pct||0)));
    $("intelligentProgressBar").style.width = coverage + "%";
    $("intelligentProgressPct").textContent = coverage.toFixed(1) + "%";
    $("intelligentProgressText").textContent = fmt(prog.symbols_covered) + " of " + fmt(prog.symbols_total) + " stocks checked · Currently checking: " + (prog.last_symbol||"waiting");
    const scanTiles = [["Bars evaluated",fmt(prog.bars_evaluated)], ["Setups found",fmt(prog.setups_seen)], ["Filtered / rejected",fmt(prog.rejected)], ["No setup",fmt(prog.no_setup)], ["Paper entries",fmt(prog.accepted_entries)], ["Open positions",fmt((s.positions||[]).length)]];
    $("intelligentScanMetrics").innerHTML = scanTiles.map(([label,value]) => '<div class="intel-tile slate"><strong>' + safeCell(value) + '</strong><span>' + label + '</span></div>').join("");
    const last = diag.last_rejection;
    $("intelligentLastAction").textContent = last ? "Latest rejection: " + last.symbol + " — " + last.reason : "No rejected setup recorded yet.";
    const pos=s.positions||[];
    $("intelligentPositions").innerHTML=pos.length?'<tr><th>Stock</th><th>Qty</th><th>Entry</th><th>LTP</th><th>Unrealized P&amp;L</th><th>Stop</th><th>Target</th><th>Strategy</th></tr>'+pos.map(p=>{const qty=Number(p.qty)||0,entry=Number(p.entry)||0,ltp=Number(p.last_price)||0;const pnl=(String(p.side||"BUY").toUpperCase()==="SELL"?entry-ltp:ltp-entry)*qty;return '<tr><td>'+safeCell(p.symbol)+'</td><td>'+fmt(qty)+'</td><td>'+fmt(entry,2)+'</td><td>'+fmt(ltp,2)+'</td><td class="'+cls(pnl)+'">₹'+fmt(pnl,2)+'</td><td>'+fmt(p.stop,2)+'</td><td>'+fmt(p.target,2)+'</td><td>'+safeCell(p.strategy)+'</td></tr>';}).join(""):'<tr><td class="muted">No open intelligent-engine positions.</td></tr>';
    const cand=s.candidates||[];
    $("intelligentCandidates").innerHTML=cand.length?'<tr><th>Stock</th><th>Price</th><th>Score</th><th>Setup</th><th>Decision</th><th>Time</th></tr>'+cand.map(p=>'<tr><td>'+safeCell(p.symbol)+'</td><td>'+fmt(p.price,2)+'</td><td>'+fmt(p.score,1)+'</td><td>'+safeCell(p.strategy)+'</td><td>'+safeCell(p.decision||"shortlisted")+'</td><td>'+safeCell(p.timestamp||"—")+'</td></tr>').join(""):'<tr><td class="muted">No qualifying setups yet. The scanner is still checking all available stocks; see progress and recent activity above.</td></tr>';
    const activity=diag.activity||[];
    $("intelligentActivity").innerHTML=activity.length?'<tr><th>Time</th><th>Stock</th><th>Stage</th><th>Reason / setup</th><th>Score</th></tr>'+activity.map(a=>'<tr><td>'+safeCell((a.timestamp||"").replace("T"," ").slice(0,19))+'</td><td>'+safeCell(a.symbol)+'</td><td>'+safeCell(a.stage)+'</td><td>'+safeCell(a.reason||"—")+'</td><td>'+fmt(a.score,1)+'</td></tr>').join(""):'<tr><td class="muted">No scan activity recorded yet. Waiting for the next completed stock candles.</td></tr>';
    const trades=s.trades||[];
    $("intelligentTrades").innerHTML=trades.length?'<tr><th>Closed</th><th>Stock</th><th>Qty</th><th>Entry</th><th>Exit</th><th>Gross P&amp;L</th><th>Charges</th><th>Net P&amp;L</th><th>Setup</th><th>Reason</th></tr>'+trades.slice().reverse().map(t=>'<tr><td>'+safeCell(t.closed_at)+'</td><td>'+safeCell(t.symbol)+'</td><td>'+fmt(t.qty)+'</td><td>'+fmt(t.entry,2)+'</td><td>'+fmt(t.exit,2)+'</td><td class="'+cls(t.gross_pnl)+'">₹'+fmt(t.gross_pnl,2)+'</td><td>₹'+fmt(t.charges_est,2)+'</td><td class="'+cls(t.net_pnl)+'">₹'+fmt(t.net_pnl,2)+'</td><td>'+safeCell(t.strategy)+'</td><td>'+safeCell(t.exit_reason)+'</td></tr>').join(""):'<tr><td class="muted">No closed trades yet.</td></tr>';
    const ad = s.adaptive || {};
    const md = s.market_regime_detail || {};
    $("adaptiveEngineStatus").textContent = ["Regime: " + (s.market_regime || "unknown"), "Index: " + (md.index || "—"), "ADX: " + fmt(md.adx, 1), "ATR%: " + fmt(md.atr_pct, 3), "Entry threshold: " + fmt(ad.entry_threshold, 0), "Preferred setup: " + (ad.preferred_strategy || "—"), "Minimum sample: " + fmt(ad.minimum_trades_before_learning) + " trades", "Risk limits adaptive: no"].join(" · ");
    const perf = ad.performance || {};
    const perfRows = Object.entries(perf).flatMap(([regime, strategies]) => Object.entries(strategies).map(([name, v]) => ({regime, name, ...v})));
    $("adaptivePerformance").innerHTML = perfRows.length ? '<tr><th>Regime</th><th>Strategy</th><th>Trades</th><th>Win %</th><th>Net P&amp;L</th></tr>' + perfRows.map(v => '<tr><td>' + safeCell(v.regime) + '</td><td>' + safeCell(v.name) + '</td><td>' + fmt(v.trades) + '</td><td>' + (v.win_rate == null ? '—' : fmt(v.win_rate, 1) + '%') + '</td><td>₹' + fmt(v.net_pnl, 2) + '</td></tr>').join("") : '<tr><td class="muted">Learning begins after adaptive-engine paper trades close.</td></tr>';
    const ai=s.ai_advisor||{};
    $("geminiAdvisorStatus").textContent = ai.configured
      ? "Google Gemini · "+(ai.model||"default model")+" · "+ai.status+" · GEMINI PRIMARY DIRECTIONAL DECISION · submitted "+fmt(ai.submitted)+" · completed "+fmt(ai.completed)+" · queued "+fmt(ai.queued)+" · today "+fmt(ai.daily_requests)+"/"+fmt(ai.daily_limit)+" calls · timeouts "+fmt(ai.timeouts)+" · errors "+fmt(ai.errors)+(ai.last_error ? " · Last error: "+ai.last_error : "")
      : "Google Gemini selected · awaiting GEMINI_API_KEY server environment variable · no AI calls are being made yet. The paper engine continues normally.";
    const aiRows=ai.recent||[];
    $("geminiAdvisorTable").innerHTML=aiRows.length
      ? '<tr><th>Analysed</th><th>Stock</th><th>Setup</th><th>Direction</th><th>Rise %</th><th>Fall %</th><th>Confidence</th><th>Horizon</th><th>Verdict</th><th>Reason</th></tr>'+aiRows.map(a=>'<tr><td>'+safeCell((a.analysed_at||"").replace("T"," ").slice(0,19))+'</td><td>'+safeCell(a.symbol)+'</td><td>'+safeCell(a.strategy)+'</td><td>'+safeCell(a.direction||'—')+'</td><td>'+fmt(a.probabilities?.rise,1)+'%</td><td>'+fmt(a.probabilities?.fall,1)+'%</td><td>'+fmt(a.confidence)+'%</td><td>'+fmt(a.horizon_minutes)+'m</td><td>'+safeCell(a.verdict)+'</td><td class="muted">'+safeCell((a.reasons||[]).join("; "))+'</td></tr>').join("")
      : '<tr><td class="muted">'+(ai.configured?"Waiting for the next qualifying setup and Gemini response.":"Add GEMINI_API_KEY to enable Gemini assessments.")+'</td></tr>';
    const primary=await api("/api/status");
    $("intelligentComparison").textContent="Primary engine: "+(primary.session?.status||"unknown")+" · Primary realized P&L today ₹"+fmt(primary.daily_realized_pnl,2)+" · Intelligent cumulative realized P&L ₹"+fmt(s.realized_pnl,2)+" · Intelligent open positions "+pos.length+". Compare matching dates and starting capital; primary figure is daily while intelligent figure is cumulative.";
  } catch(e) { $("intelligentStatus").textContent="Unable to refresh intelligent engine: "+(e.message||e); }
}

loadConfig();
loadKnowledge();
initHistoryDates();
pollIntelligent();
setInterval(pollIntelligent, 5000);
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
