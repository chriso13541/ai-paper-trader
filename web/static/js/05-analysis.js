// ---------------------------------------------------------------- analysis
function pill(v) {
  const icon = {approve: "✓", reduce: "↓", reject: "✕", mandatory: "■", auto: "→"}[v] || "";
  return `<span class="pill ${esc(v)}">${icon} ${esc(v)}</span>`;
}
const CSVS = [["trades", "Trades (one row per trade)"], ["daily_performance", "Daily performance"], ["fills", "Fills (every order)"],
              ["prices", "Price history"], ["decisions", "Decisions"], ["opinions", "AI opinions"]];
const dlButtons = run => CSVS.map(([n, l], i) => `<a class="btn ${i === 0 ? "primary" : ""}" style="padding:6px 12px;font-size:13px" href="/api/run/${encodeURIComponent(run)}/csv/${n}">⬇ ${l}</a>`).join("") +
  `<a class="btn" style="padding:6px 12px;font-size:13px" href="/api/run/${encodeURIComponent(run)}/export">⬇ Everything (zip)</a>`;
let tripf = "closed";
async function renderTrips() {
  $("#dl-analysis").innerHTML = dlButtons(S.run);
  const q = single() ? `?bot=${encodeURIComponent(S.acct)}` : "";
  const {trades, summary} = await api(`/api/run/${S.run}/roundtrips${q}`);
  $("#tripsum").innerHTML = summary.length ? `<table class="t stack"><thead><tr><th>Bot · sleeve</th><th class="r">Closed trades</th><th class="r">Win rate</th><th class="r">Total P&amp;L</th>
      <th class="r">Avg return</th><th class="r">Avg win / loss</th><th class="r">Avg days held</th><th class="r">Beat ${esc(S.sum.benchmark_symbol)}</th></tr></thead><tbody>` +
    summary.map(r => `<tr><td class="first"><b>${esc(r.bot)}</b> · ${esc(r.sleeve)}</td><td class="r num" data-l="Closed trades">${r.trades}</td>
      <td class="r num" data-l="Win rate">${Math.round(r.win_rate * 100)}%</td><td class="r num" data-l="Total P&L">${gl(r.total_pnl, smoney(r.total_pnl, 0))}</td>
      <td class="r num" data-l="Avg return">${r.avg_return_pct == null ? "–" : gl(r.avg_return_pct, pct(r.avg_return_pct, 1))}</td>
      <td class="r num" data-l="Avg win / loss">${r.avg_win == null ? "–" : smoney(r.avg_win, 0)} / ${r.avg_loss == null ? "–" : smoney(r.avg_loss, 0)}</td>
      <td class="r num" data-l="Avg days held">${r.avg_holding_days == null ? "–" : r.avg_holding_days.toFixed(0)}</td>
      <td class="r num" data-l="Beat benchmark">${Math.round(r.beat_benchmark_rate * 100)}%</td></tr>`).join("") + "</tbody></table>" : "";
  let t = trades.filter(x => tripf === "all" || x.status === tripf).reverse();
  const bk = S.sum.benchmark_symbol.toLowerCase() + "_move_pct";
  $("#trips").innerHTML = t.length ? `<table class="t stack"><thead><tr><th>Trade</th><th>Entry → exit</th><th class="r">Days</th><th class="r">Entry / exit price</th>
      <th class="r">P&amp;L</th><th>Exit rule</th><th class="r">Stock move</th><th class="r">${esc(S.sum.benchmark_symbol)} move</th><th class="r">Best / worst</th></tr></thead><tbody>` +
    t.slice(0, 400).map(x => `<tr><td class="first"><b>${esc(x.instrument)}</b><div class="desc">${single() ? "" : esc(x.bot) + " · "}${esc(x.sleeve)}${x.ai_verdict_at_entry && !["auto","mandatory"].includes(x.ai_verdict_at_entry) ? " · AI: " + esc(x.ai_verdict_at_entry) : ""}</div></td>
      <td class="nw" data-l="Entry → exit">${esc(x.entry_date.slice(0, 10))}<div class="desc">→ ${x.status === "open" ? "<i>still open</i>" : esc(x.exit_date.slice(0, 10))}</div></td>
      <td class="r num" data-l="Days held">${x.holding_days ?? "–"}</td>
      <td class="r num nw" data-l="Entry / exit price">${money(x.avg_entry_price)}<div class="desc">→ ${x.status === "open" ? money(x.last_price) + " now" : money(x.avg_exit_price)}</div></td>
      <td class="r num nw" data-l="P&L">${gl(x.total_pnl, smoney(x.total_pnl))}<div class="desc">${x.return_pct == null ? "" : gl(x.return_pct, pct(x.return_pct, 1))}</div></td>
      <td data-l="Exit rule">${x.status === "open" ? '<span class="muted">open</span>' : esc(x.exit_rule)}</td>
      <td class="r num" data-l="Stock move">${x.underlying_move_pct == null ? "–" : pct(x.underlying_move_pct, 1)}</td>
      <td class="r num" data-l="Benchmark move">${x[bk] == null ? "–" : pct(x[bk], 1)}</td>
      <td class="r num nw" data-l="Best / worst">${x.best_point_pct == null ? "–" : pct(x.best_point_pct, 1) + " / " + pct(x.worst_point_pct, 1)}</td></tr>`).join("") +
    "</tbody></table>" + (t.length > 400 ? `<p class="note">Showing the latest 400. The CSV has all ${t.length}.</p>` : "")
    : `<div class="empty">No ${tripf === "all" ? "" : tripf + " "}trades yet.</div>`;
}
$("#tripfilter").onclick = e => { const c = e.target.closest(".chip"); if (!c) return; tripf = c.dataset.f;
  $$("#tripfilter .chip").forEach(x => x.setAttribute("aria-pressed", x === c)); renderTrips(); };

async function renderAnalysis() {
  renderTrips().catch(e => $("#trips").innerHTML = `<div class="empty">Couldn't build trades: ${esc(e.message)}</div>`);
  const sc = await api(`/api/run/${S.run}/scorecard`);
  const rows = sc.by_verdict.filter(r => !single() || r.bot === S.acct);
  $("#score").innerHTML = rows.length ? `<table class="t stack"><thead><tr><th>Bot · verdict</th><th class="r">Calls</th><th class="r">Avg 20-day move</th><th class="r">Went right way</th><th class="r">Avg confidence</th></tr></thead><tbody>` +
    rows.map(r => { const sc2 = r.n - r.pending; return `<tr><td class="first"><b>${esc(r.bot)}</b> ${pill(r.verdict)}</td>
      <td class="r num" data-l="Calls">${r.n}${r.pending ? ` <span class="muted">(${r.pending} pending)</span>` : ""}</td>
      <td class="r num" data-l="Avg 20-day move">${sc2 ? gl(r.avg_fwd, pct(r.avg_fwd)) : "–"}</td>
      <td class="r num" data-l="Went right way">${sc2 ? (r.hit_rate * 100).toFixed(0) + "%" : "–"}</td>
      <td class="r num" data-l="Avg confidence">${r.avg_conf == null ? "–" : r.avg_conf.toFixed(2)}</td></tr>`; }).join("") + "</tbody></table>" +
    (sc.llm.length ? `<p class="note">${sc.llm.map(l => `${esc(l.bot)}: ${l.calls} AI reviews, avg ${(l.avg_latency || 0).toFixed(1)}s, ${l.errors} errors`).join(" · ")}</p>` : "")
    : `<div class="empty">No discretionary buys yet.</div>`;
  const q = single() ? `bot=${encodeURIComponent(S.acct)}&` : "";
  const d = await api(`/api/run/${S.run}/decisions?${q}discretionary=${$("#disc").checked}&limit=600`);
  $("#decisions").innerHTML = d.length ? `<table class="t stack"><thead><tr><th>Decision</th><th class="r">Size</th><th>Verdict</th><th class="r">Conf.</th><th>Why</th><th class="r">Done</th><th class="r">20d after</th></tr></thead><tbody>` +
    d.map(r => `<tr><td class="first"><div class="desc">${esc(r.date)}${single() ? "" : " · " + esc(r.bot)}</div><b>${r.action === "BUY" ? "Buy" : "Sell"} ${esc(r.key)}</b> <span class="desc">· ${esc(r.bucket)}</span></td>
      <td class="r num" data-l="Size">${money(r.notional, 0)}</td>
      <td data-l="Verdict">${pill(r.verdict)}</td>
      <td class="r num" data-l="Confidence">${r.confidence == null ? "–" : r.confidence.toFixed(2)}</td>
      <td class="wide" data-l="Why"><div class="reason clamp">${esc(r.rationale)}${r.reasoning ? `<br><b>→</b> ${esc(r.reasoning)}` : ""}${r.block_reason ? `<br><i>Blocked: ${esc(r.block_reason)}</i>` : ""}</div></td>
      <td class="r" data-l="Executed">${r.executed_qty ? "Yes" : "No"}</td>
      <td class="r num" data-l="20 days after">${r.fwd_ret_20d == null ? "–" : gl(r.fwd_ret_20d, pct(r.fwd_ret_20d))}</td></tr>`).join("") + "</tbody></table>"
    : `<div class="empty">No decisions yet.</div>`;
  wireClamp($("#decisions"));
}
$("#disc").onchange = renderAnalysis;

// ===================================================================== tabs
function switchTab(t) {
  S.tab = t; store("tab", t);
  $$("#tabs button").forEach(b => b.setAttribute("aria-selected", b.dataset.tab === t));
  $$("[data-panel]").forEach(p => p.classList.toggle("hide", p.dataset.panel !== t));
  $("#tabs [aria-selected=true]")?.scrollIntoView({inline: "nearest", block: "nearest"});
  if (S.sum) (t === "summary" ? renderSummary() : renderTab());
  if (t === "tools" && S.cfg) { pollStatus(); loadForwards(); }
  if (t === "tools" && S.toolsGroup === "watchlist" && typeof renderWatchlist === "function") renderWatchlist();
  if (t === "tools" && S.toolsGroup === "schedule" && typeof renderSchedule === "function") renderSchedule();
  if (t === "tools" && S.run) $("#dl-tools").innerHTML = dlButtons(S.run);
  window.scrollTo({top: 0});
}
function renderTab() {
  ({positions: renderPositions, activity: renderActivity, plans: renderPlansTab, research: renderResearch, analysis: renderAnalysis, tools: () => {}})[S.tab]?.();
}
$("#tabs").onclick = e => { const b = e.target.closest("button[data-tab]"); if (b) switchTab(b.dataset.tab); };

