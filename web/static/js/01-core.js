// ===================================================================== helpers
const $ = s => document.querySelector(s);
const $$ = s => [...document.querySelectorAll(s)];
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const css = n => getComputedStyle(document.documentElement).getPropertyValue(n).trim();
const money = (v, d = 2) => v == null || isNaN(v) ? "–" : (v < 0 ? "−$" : "$") + Math.abs(v).toLocaleString(undefined, {minimumFractionDigits: d, maximumFractionDigits: d});
const smoney = (v, d = 2) => v == null || isNaN(v) ? "–" : (v > 0 ? "+" : v < 0 ? "−" : "") + "$" + Math.abs(v).toLocaleString(undefined, {minimumFractionDigits: d, maximumFractionDigits: d});
const pct = (v, d = 2) => { if (v == null || isNaN(v)) return "–"; const r = +(v * 100).toFixed(d);   // sign from the rounded value: no "−0.0%"
  return (r > 0 ? "+" : r < 0 ? "−" : "") + Math.abs(r).toFixed(d) + "%"; };
const cls = v => v == null || Math.abs(v) < 1e-9 ? "flat" : v > 0 ? "gain" : "loss";
const arrow = v => v == null || Math.abs(v) < 1e-9 ? "" : v > 0 ? "▲ " : "▼ ";
const gl = (v, txt) => `<span class="${cls(v)}">${arrow(v)}${txt}</span>`;      // never color alone: arrow + sign
const store = (k, v) => { try { if (v === undefined) return localStorage.getItem("pt_" + k); localStorage.setItem("pt_" + k, v); } catch (e) { return null; } };
const SERIES = ["--series-1", "--series-2", "--series-3", "--series-4"];
const SLEEVES = [["core", "Core (safe)", "--series-1"], ["tactical", "Tactical stocks", "--series-2"],
                 ["options", "Options", "--series-3"], ["cash", "Cash", "--neutral"]];
const PAGE_API_VERSION = 18;   // must match trader/__init__.py API_VERSION
async function api(p, tries = 3) {
  for (let i = 0; ; i++) {
    let r;
    try { r = await fetch(p); } catch (e) { setConn(false); if (i + 1 >= tries) throw e; await new Promise(z => setTimeout(z, 800 * (i + 1))); continue; }
    setConn(true);
    if (r.status === 503 && i + 1 < tries) { await new Promise(z => setTimeout(z, 600 * (i + 1))); continue; }   // a run is mid-write
    if (!r.ok) throw new Error(`${p} → ${r.status}`);
    return r.json();
  }
}
let connOK = true, versionMsg = "";
function setConn(ok) { if (ok === connOK) return; connOK = ok; renderConn(); }
function renderConn() {
  const el = $("#conn");
  const msg = !connOK ? `<b>Can't reach the dashboard server.</b> Retrying… If it doesn't come back, check <code>runs/dashboard.log</code> on the Mac.`
            : versionMsg;
  el.innerHTML = msg ? `<div class="banner warn">${msg}</div>` : "";
}
async function checkHealth() {
  try {
    const h = await (await fetch("/api/health")).json();
    setConn(true);
    versionMsg = (h.api_version || 0) < PAGE_API_VERSION ?
      `<b>The dashboard server is running older code than this page.</b> Restart it so they match:
       <code>launchctl kickstart -k gui/$(id -u)/net.generative-systems.aipapertrader.dashboard</code>` : "";
  } catch (e) {
    try { const r = await fetch("/api/runs"); versionMsg = r.ok ? `<b>The dashboard server is running older code than this page.</b> Restart it:
       <code>launchctl kickstart -k gui/$(id -u)/net.generative-systems.aipapertrader.dashboard</code>` : versionMsg; setConn(r.ok); }
    catch (e2) { setConn(false); }
  }
  renderConn();
  setTimeout(checkHealth, connOK ? 30000 : 5000);
}

const QS = new URLSearchParams(location.search);   // ?run= ?acct= ?tab= ?theme= (handy for phone bookmarks)
const S = { run: null, runs: [], sum: null, eq: null, pos: null, trades: null, tab: QS.get("tab") || store("tab") || "summary",
            acct: QS.get("acct") || store("acct") || "all", range: "ALL", mode: null, actf: "all", cfg: null, timer: null, jobTimer: null };
const bots = () => S.sum?.bots || [];
const bot = name => bots().find(b => b.name === name);
const botColor = name => css(SERIES[Math.max(0, bots().findIndex(b => b.name === name)) % SERIES.length]);
const single = () => S.acct !== "all" && bot(S.acct);
const contribLabel = c => !c || !c.amount ? "None" :
  `${money(c.amount, 0)} ${c.frequency === "monthly" ? `monthly (day ${c.day})` : c.frequency}`;

// ===================================================================== theme
const ICON_SUN = '<circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/>';
const ICON_MOON = '<path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/>';
const isDark = () => document.documentElement.dataset.theme ? document.documentElement.dataset.theme === "dark"
                                                            : matchMedia("(prefers-color-scheme: dark)").matches;
function applyTheme(t) {
  if (t) document.documentElement.dataset.theme = t;
  $("#themeicon").innerHTML = isDark() ? ICON_SUN : ICON_MOON;
  document.querySelectorAll('meta[name="theme-color"]').forEach(m => m.content = css("--surface"));
}
$("#theme").onclick = () => { const t = isDark() ? "light" : "dark"; store("theme", t); applyTheme(t); if (S.sum) renderAll(); };
if (QS.get("theme")) store("theme", QS.get("theme"));
applyTheme(store("theme"));
matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => { if (!store("theme")) { applyTheme(); if (S.sum) renderAll(); } });

// ===================================================================== loading
async function loadRuns() {
  S.runs = await api("/api/runs");
  try { renderBacktests(); } catch (e) {}
  try { fillReplayRuns(); } catch (e) {}
  const sel = $("#run");
  const mTag = r => (r.model && r.mode === "backtest" ? ` · ${r.model}` : "") + vTag(r);
  const vTag = r => { const v = r.variant; if (!v || r.mode !== "backtest") return "";
    return (v.options === false ? " · no options" : "") + (v.exit_rules === "classic" ? " · classic exits" : ""); };
  const cTag = r => { const c = Object.values(r.contributions || {})[0];
    return c && c.amount ? ` · +$${Math.round(c.amount)}/${c.frequency === "monthly" ? "mo" : c.frequency === "biweekly" ? "2wk" : "wk"}` : ""; };
  const fmtEnd = d => d ? new Date(d + "T12:00:00").toLocaleDateString(undefined, {month: "short", day: "numeric", year: "numeric"}) : "";
  const label = r => (r.name === "live" ? "Live paper trading" : r.mode === "preview" ? `Preview (${r.name})` :
                     r.mode === "forward" ? `Forward test · ${r.name.slice(4)} (${r.fwd_status === "active" ? "ends" : "ended"} ${fmtEnd(r.end_date)})` :
                     r.name.startsWith("live_archived") ? `Archived live · ${r.name.slice(14)}` : `Backtest · ${r.name}`) + mTag(r) + cTag(r);
  sel.innerHTML = S.runs.map(r => `<option value="${esc(r.name)}">${esc(label(r))}</option>`).join("");
  if (!S.runs.length) {
    $("#banner").innerHTML = `<div class="banner">No runs yet. Start a backtest from <b>Tools</b>, or run <code>python -m trader live</code>.</div>`;
    switchTab("tools"); return;
  }
  const want = QS.get("run") || store("run");
  S.run = S.runs.some(r => r.name === want) ? want : S.runs[0].name;
  sel.value = S.run;
  await loadRun();
}

async function loadRun() {
  const r = S.run;
  let sum, eq, pos, trades, flows;
  try {
    [sum, eq] = await Promise.all([api(`/api/run/${r}/summary`), api(`/api/run/${r}/equity`)]);
  } catch (e) {
    if (!S.sum) $("#banner").innerHTML = `<div class="banner warn">Couldn't load this run yet (${esc(e.message)}). Retrying…</div>`;
    clearTimeout(S.retry); S.retry = setTimeout(loadRun, 5000); return;   // keep showing the last good data
  }
  // secondary data: a failure here shouldn't blank the page
  const opt = await Promise.allSettled([api(`/api/run/${r}/positions`), api(`/api/run/${r}/activity`)]);
  let act;
  [pos, act] = opt.map((x, i) => x.status === "fulfilled" ? x.value : [S.pos || {}, S.act || []][i]);
  if (r !== S.run) return;
  Object.assign(S, {sum, eq, pos, act});
  if (S.acct !== "all" && !bot(S.acct)) S.acct = "all";
  const isLive = sum.mode === "live";
  $("#banner").innerHTML =
    sum.mode === "preview" ? `<div class="banner warn"><b>Preview:</b> one check run on a copy of the live account. None of this happened in the live run.</div>` :
    sum.mode === "forward" ? `<div class="banner"><b>Forward test "${esc(sum.name)}"</b>: live data, its own balances.
      ${sum.status === "active" ? `Started ${esc(sum.start || "at the next check")}, runs through <b>${esc(sum.end_date)}</b> (${tradingDaysLeft(sum.end_date)} trading days left).`
                                 : `Finished on ${esc(sum.end_date)}. Results are frozen.`}</div>` :
    sum.synthetic ? `<div class="banner warn"><b>Synthetic prices.</b> This run tests the plumbing, not the strategy. Results mean nothing.</div>` :
    sum.status === "running" ? `<div class="banner">This backtest is still running. The page refreshes every 10 seconds.</div>` :
    isLive && !bots()[0]?.as_of ? `<div class="banner">Live accounts are set up. The first check runs at ${esc((sum.checks || [])[0] || "10:00")} ET on the next trading day.</div>` : "";
  renderAll();
  clearInterval(S.timer);
  if (isLive || sum.status === "running") S.timer = setInterval(() => loadRun().catch(() => {}), isLive ? 60000 : 10000);
}

function tradingDaysLeft(end) {
  let n = 0; const d = new Date(), e = new Date(end + "T23:59:00");
  for (d.setHours(12); d <= e; d.setDate(d.getDate() + 1)) if (d.getDay() % 6) n++;
  return n;
}

function renderAll() {
  renderAccounts();
  if (S.tab === "summary") renderSummary();
  else renderTab();
}

