// ---------------------------------------------------------------- plans
function planHTML(n, withBot = true) {
  const p = n.plan || {};
  const list = (title, kind, items, f = "why") => items?.length ? `<div class="sec ${kind}">${title}</div><ul>${items.map(i => `<li><b>${esc(i.instrument)}</b>: ${esc(i[f])}</li>`).join("")}</ul>` : "";
  return `${withBot ? `<div class="who"><span class="dot" style="background:${botColor(n.bot)}"></span>${esc(n.bot)}</div>` : ""}
    <div class="when">${esc(n.date)} ET · ${esc((n.check_label || "").split(":")[0].split("(")[0])}</div>
    <p class="headline">${esc(p.headline)}</p>
    ${list("▲ Buying", "buy", p.buying)}${list("▼ Selling", "sell", p.selling)}${list("Skipped", "other", p.skipped)}${list("Holding", "other", p.holding, "note")}
    ${p.watching ? `<div class="sec other">Watching</div><p>${esc(p.watching)}</p>` : ""}
    ${p.risk_note ? `<div class="sec other">Risk</div><p>${esc(p.risk_note)}</p>` : ""}`;
}
async function renderLatestPlan() {
  const rows = (await api(`/api/run/${S.run}/narratives?latest=true`)).filter(n => !single() || n.bot === S.acct);
  $("#latestplan").classList.toggle("hide", !rows.length);
  const order = bots().map(b => b.name); rows.sort((a, b) => order.indexOf(a.bot) - order.indexOf(b.bot));
  $("#plans").innerHTML = rows.map(n => `<div class="plan">${planHTML(n, !single())}</div>`).join("");
}
async function renderPlansTab() {
  const q = single() ? `bot=${encodeURIComponent(S.acct)}&` : "";
  const [rows, views] = await Promise.all([api(`/api/run/${S.run}/narratives?${q}limit=150`), api(`/api/run/${S.run}/reviews?limit=150`)]);
  $("#planhist").innerHTML = rows.map(n => `<div class="plan plan-hist">${planHTML(n, !single())}</div>`).join("") ||
    `<div class="empty">No plans yet. They're written after every live check (and in backtests if <code>ai.narrate_in_backtest</code> is on).</div>`;
  const v = views.filter(r => !single() || r.bot === S.acct);
  $("#views").innerHTML = v.map(r => `<div class="plan-hist"><div class="when">${esc(r.date)} · ${esc(r.model)} · ${r.latency_s}s</div>
      <p style="margin:0">${r.error ? `<i>Error: ${esc(r.error)}</i>` : esc(r.market_view)}</p>
      ${r.thinking ? `<details><summary>Model's thinking</summary><div class="reason">${esc(r.thinking)}</div></details>` : ""}</div>`).join("") ||
    `<div class="empty">No AI reviews in this view.</div>`;
}

// ---------------------------------------------------------------- research
const GLYPH = {bullish: "▲", bearish: "▼", neutral: "●", risk_on: "▲", risk_off: "▼"};
const SLABEL = {bullish: "Bullish", bearish: "Bearish", neutral: "Neutral", risk_on: "Risk-on", risk_off: "Risk-off"};
const stance = st => `<span class="stance ${esc(st)}">${GLYPH[st] || "●"} ${SLABEL[st] || esc(st)}</span>`;
const timeline = hist => `<div class="tl">${hist.map(h => `<i class="${esc(h.stance)}${h.changed ? " chg" : ""}"
  title="${esc(h.date)} · ${esc(SLABEL[h.stance] || h.stance)}${h.conviction != null ? " · conviction " + Math.round(h.conviction * 100) + "%" : ""}${h.changed ? " · changed" : ""}">${GLYPH[h.stance] || "●"}</i>`).join("")}</div>`;
let R = null, opf = "latest";
async function renderResearch() {
  renderNewsSources();
  R = await api(`/api/run/${S.run}/research`);
  const score = await api(`/api/run/${S.run}/research/score`).catch(() => []);
  // market
  const m = R.market[R.market.length - 1];
  $("#mkt-when").textContent = m ? `${m.date} ET` : "";
  $("#mkt").innerHTML = m ? `<div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-bottom:8px">${stance(m.stance)}
      ${m.changed ? `<span class="muted" style="font-size:13px">changed: ${esc(m.note?.change_reason || "")}</span>` : ""}</div>
      <p style="margin:0 0 10px;font-size:15px">${esc(m.summary)}</p>
      ${(m.note?.themes || []).length ? `<div class="chips" style="margin-bottom:12px">${m.note.themes.map(t => `<span class="chip" style="cursor:default">${esc(t)}</span>`).join("")}</div>` : ""}
      <div class="muted" style="font-size:12.5px;margin-bottom:4px">Market stance over time</div>${timeline(R.market)}`
    : `<div class="empty">No research yet. It runs at every live check, or right now with <b>Tools → Run preview</b>.</div>`;
  renderOpinions();
  // accuracy
  $("#opscore").innerHTML = score.length ? `<table class="t stack"><thead><tr><th>Stance</th><th class="r">Opinions</th><th class="r">Avg 5-day move</th><th class="r">Right at 5 days</th><th class="r">Avg 20-day move</th><th class="r">Right at 20 days</th></tr></thead><tbody>` +
    score.map(r => `<tr><td class="first">${stance(r.stance)}</td><td class="r num" data-l="Opinions">${r.n}</td>
      <td class="r num" data-l="Avg 5-day move">${r.scored_5d ? gl(r.avg_5d, pct(r.avg_5d)) : "–"}</td>
      <td class="r num" data-l="Right at 5 days">${r.scored_5d ? Math.round(r.hit_5d * 100) + "% of " + r.scored_5d : "pending"}</td>
      <td class="r num" data-l="Avg 20-day move">${r.scored_20d ? gl(r.avg_20d, pct(r.avg_20d)) : "–"}</td>
      <td class="r num" data-l="Right at 20 days">${r.scored_20d ? Math.round(r.hit_20d * 100) + "% of " + r.scored_20d : "pending"}</td></tr>`).join("") + "</tbody></table>"
    : `<div class="empty">Nothing to grade yet.</div>`;
  // trail
  const label = t => ({get_news: "news", search_news: "search", get_earnings: "earnings", get_analyst_actions: "analysts", get_price_stats: "price"}[t.tool] || t.tool) +
    " " + Object.values(t.args || {}).map(v => typeof v === "string" && v.includes(" ") ? `"${v}"` : v).join(" ");
  const lk = t => {
    const pv = t.preview || [];
    return `<details class="lk ${t.ok ? "" : "bad"}"><summary>${esc(label(t))} <span class="n">${t.ok ? (t.items != null ? `· ${t.items}` : "") : "· failed"}</span></summary>
      ${pv.length ? `<ul>${pv.map(l => `<li>${esc(l)}</li>`).join("")}</ul>` : `<div class="muted" style="font-size:12.5px;margin:6px 0">No preview saved for this lookup (older run).</div>`}</details>`;
  };
  const pctS = v => v == null ? "–" : pct(v, 1);
  // one headline: date · publisher · title, with a small tag for the feed it came through (Yahoo / Finnhub)
  const headLi = x => `<li>${esc(x.published || "")} ${x.publisher ? "· " + esc(x.publisher) + " · " : ""}${esc(x.title)}${x.via ? ` <span class="via via-${esc(x.via.toLowerCase())}">${esc(x.via)}</span>` : ""}</li>`;
  const packetHTML = pk => {
    if (!pk) return "";
    const mk = pk.market || {};
    const idx = ["S&P 500", "Nasdaq-100", "Russell 2000"].filter(n => mk[n]).map(n => `${n} ${pctS(mk[n].ret_5d)} 5d`).join(" · ");
    const vix = mk["VIX (fear gauge)"]?.level;
    const tk = Object.entries(pk.tickers || {}).map(([t, d]) => {
      const p = d.price || {}, h = d.headlines || [];
      const g = d.premarket;
      const gap = g ? (g.gap_pct != null ? ` · <b class="${g.gap_pct >= 0 ? "gain" : "loss"}">pre-market ${pctS(g.gap_pct)}</b>${g.pre_volume != null ? ` <span class="muted">(${Number(g.pre_volume).toLocaleString()} sh)</span>` : ""}` : ` · pre-market: ${esc(g.status || "–")}`) : "";
      return `<div class="tk"><b>${esc(t)}</b> <span class="muted">${p.price != null ? money(p.price) : esc(p.error || "")} · 1d ${pctS(p.ret_1d)} · 5d ${pctS(p.ret_5d)} · 1m ${pctS(p.ret_1m)}${p.rsi14 != null ? ` · RSI ${p.rsi14}` : ""}${d.earnings?.next_earnings ? ` · earnings ${esc(d.earnings.next_earnings)}` : ""}</span>${gap}
        ${h.length ? `<ul>${h.map(headLi).join("")}</ul>` : `<div class="loss" style="font-size:12.5px">no headlines in the lookback window</div>`}</div>`;
    }).join("");
    const pm = pk.premarket;
    const pmHTML = !pm ? "" : `<div style="font-size:13px;margin-top:8px"><b>Before the open</b> <span class="muted">(as of ${esc(pm.as_of || "?")})</span>:
      ${Object.entries(pm.index_futures || {}).map(([n, v]) => `${esc(n)} <b class="${(v.gap_pct || 0) >= 0 ? "gain" : "loss"}">${v.gap_pct != null ? pctS(v.gap_pct) : esc(v.status || "–")}</b>`).join(" · ")}
      ${Object.keys(pm.biggest_gaps_elsewhere_on_the_lists || {}).length ? `<div class="muted">Also moving: ${Object.entries(pm.biggest_gaps_elsewhere_on_the_lists).map(([t, v]) => `${esc(t)} ${pctS(v.gap_pct)}`).join(" · ")}</div>` : ""}</div>`;
    return `<details class="pk"${pm ? " open" : ""}><summary>What it was handed up front (baseline packet)</summary>
      <div class="muted" style="font-size:13px;margin-top:6px">${esc(idx)}${vix != null ? ` · VIX ${vix}` : ""} · ${(mk.headlines || []).length} market headlines</div>${pmHTML}
      ${(mk.headlines || []).length ? `<ul>${mk.headlines.slice(0, 8).map(headLi).join("")}</ul>` : ""}${tk}</details>`;
  };
  $("#trail").innerHTML = R.runs.slice(0, 12).map((r, i) => `<div style="padding:10px 0;border-bottom:1px solid var(--grid)">
      <div style="display:flex;justify-content:space-between;gap:10px;flex-wrap:wrap"><b style="font-size:14px">${esc(r.date)} · ${esc(r.check_label || "")}</b>
        <span class="muted" style="font-size:12.5px">${r.tool_calls || 0} lookups${r.n_articles ? ` · ${r.n_articles} articles` : ""} · ${r.latency_s ?? "–"}s${r.model ? " · " + esc(r.model) : ""}</span></div>
      ${r.error ? `<div class="${r.n_opinions ? "muted" : "loss"}" style="font-size:13px">${r.n_opinions ? `Partial (${r.n_opinions} opinions written)` : "Failed"}:
        ${esc(r.error.replace(/ReadTimeout[^;]*/g, "the model went silent for too long (read timeout)"))}</div>` : ""}
      <div>${(r.trail || []).map(lk).join(" ") || `<span class="muted" style="font-size:13px">Baseline packet only (no extra lookups).</span>`}</div>
      <div class="muted" style="font-size:12.5px;margin-top:5px">Focus: ${esc((r.tickers || []).join(", "))}</div>
      ${i === 0 ? packetHTML(r.packet) : ""}</div>`).join("") ||
    `<div class="empty">No research runs yet. Use Refresh research above.</div>`;
  const lastRun = R.runs[0];
  $("#rs-last").textContent = lastRun ? `last run ${lastRun.date} · ${lastRun.check_label || ""}` : "";
}
function renderOpinions() {
  if (!R) return;
  const weekAgo = new Date(Date.now() - 7 * 864e5).toISOString().slice(0, 10);
  let ops = R.opinions;
  if (opf === "latest") ops = ops.filter(o => o.in_latest_run);
  if (opf === "changed") ops = ops.filter(o => o.last_change && o.last_change.slice(0, 10) >= weekAgo);
  $("#opinions").innerHTML = ops.map(o => {
    const c = o.current, n = c.note || {}, conv = c.conviction ?? 0;
    const outcome = c.fwd_5d != null || c.fwd_20d != null ? `<div><h4>What happened next</h4>${c.fwd_5d != null ? `5 days: ${gl(c.fwd_5d, pct(c.fwd_5d))}` : ""}
      ${c.fwd_20d != null ? ` · 20 days: ${gl(c.fwd_20d, pct(c.fwd_20d))}` : ""}</div>` : "";
    return `<div class="op"><div class="row1" data-op="${esc(o.ticker)}">
        <span class="tk">${esc(o.ticker)}</span>
        <span>${stance(c.stance)}<div style="display:flex;align-items:center;gap:6px;margin-top:5px" title="conviction"><div class="conv"><div style="width:${Math.round(conv * 100)}%"></div></div><span class="muted" style="font-size:11.5px">${Math.round(conv * 100)}%</span></div></span>
        <span class="sum">${esc(c.summary)}${o.last_change ? `<div class="chgnote">↺ changed ${esc(o.last_change)}${n.changed_from_last && n.change_reason ? `: ${esc(n.change_reason)}` : ""}</div>` : ""}</span>
        <span class="tlw">${timeline(o.history)}</span></div>
      <div class="more hide" id="op-${esc(o.ticker)}">
        ${(n.key_points || []).length ? `<div><h4>Key points</h4><ul>${n.key_points.map(x => `<li>${esc(x)}</li>`).join("")}</ul></div>` : ""}
        ${(n.risks || []).length ? `<div><h4>Risks</h4><ul>${n.risks.map(x => `<li>${esc(x)}</li>`).join("")}</ul></div>` : ""}
        ${n.next_catalyst ? `<div><h4>Next catalyst</h4>${esc(n.next_catalyst)}</div>` : ""}
        ${(n.sources || []).length ? `<div><h4>Sources it cited</h4><ul>${n.sources.map(x => `<li class="muted">${esc(x)}</li>`).join("")}</ul></div>` : ""}
        ${outcome}
        <div><h4>Opinion history</h4><ul>${[...o.history].reverse().slice(0, 8).map(h => `<li><span class="muted">${esc(h.date)}</span> ${stance(h.stance)} ${esc(h.summary || "")}</li>`).join("")}</ul></div>
      </div></div>`;
  }).join("") || `<div class="empty">${R.opinions.length ? "Nothing matches this filter." : "No opinions yet."}</div>`;
}
$("#opinions").addEventListener("click", e => { const r = e.target.closest("[data-op]"); if (r) $("#op-" + CSS.escape(r.dataset.op))?.classList.toggle("hide"); });
$("#opfilter").onclick = e => { const c = e.target.closest(".chip"); if (!c) return; opf = c.dataset.f;
  $$("#opfilter .chip").forEach(x => x.setAttribute("aria-pressed", x === c)); renderOpinions(); };


// ---------------------------------------------------------------- news sources + Finnhub usage
async function renderNewsSources() {
  const el = $("#fh"); if (!el) return;
  let u;
  try { u = await api("/api/finnhub/usage", 1); } catch { el.innerHTML = `<div class="muted">Couldn't load usage.</div>`; return; }
  const lim = u.plan_limit_reported || u.plan_limit;
  // describe the setup as it actually is: Finnhub main + Yahoo fallback, take turns, or Yahoo alone
  const yDesc = !u.key_set || !u.news_on
    ? "Main news source: ticker headlines, news search, market headlines. Also analyst upgrades/downgrades" + (u.earnings_on && u.key_set ? "." : " and earnings dates.")
    : u.primary
      ? "Fallback: only asked when Finnhub fails or has too few articles. Still used for analyst upgrades/downgrades, and to top up news searches (Finnhub has no search)."
      : "Shares the news with Finnhub, taking turns. Also analyst upgrades/downgrades.";
  const yahoo = `<div class="src-row"><span class="nm">Yahoo</span><span class="ds">${yDesc} No key, no published limit.</span></div>`;
  const fDesc = !u.news_on ? "Earnings dates only (news turned off in config)."
    : u.primary ? "Main news source: company news, market headlines" + (u.earnings_on ? ", earnings dates." : ".")
    : "Shares the news with Yahoo, taking turns" + (u.earnings_on ? "; earnings dates." : ".");
  if (!u.key_set) {
    el.innerHTML = yahoo + `<div class="src-row"><span class="nm">Finnhub</span><span class="ds">Off: no key. Add it to <code>config.local.yaml</code>
      under <code>data: finnhub: api_key:</code> for a second news source and better earnings dates (free plan: ${lim} calls a minute).</span></div>`;
    $("#fh-when").textContent = "";
    return;
  }
  const w = Math.min(100, u.last_minute / lim * 100), cap = Math.min(100, u.our_limit / lim * 100);
  const icon = {ok: "✓", near: "!", over: "✕", idle: "·", unknown: "?"}[u.verdict] || "·";
  const word = {ok: "Within the free plan", near: "Close to the limit", over: "Went over the limit", idle: "No calls yet", unknown: "Unknown"}[u.verdict] || "";
  el.innerHTML = `<div class="src-row"><span class="nm">Finnhub</span><span class="ds">${fDesc}</span>
    <div class="meter" role="img" aria-label="${u.last_minute} of ${lim} calls in the last minute">
      <div class="track"><div class="fill" style="width:${w}%"></div><div class="cap" style="left:calc(${cap}% - 1px)" title="the bot pauses at ${u.our_limit} a minute"></div></div>
      <div class="lbl"><span>${u.last_minute} calls in the last minute</span><span>plan limit ${lim}/min · bot pauses at ${u.our_limit}</span></div></div>
    <div class="fh-stats">
      <div><b>${u.busiest_minute_today} / ${lim}</b><span>busiest minute today${u.busiest_minute_at ? " (" + esc(u.busiest_minute_at) + ")" : ""}</span></div>
      <div><b>${u.today}</b><span>calls today</span></div>
      <div><b>${u.last_7_days}</b><span>last 7 days</span></div>
      <div><b class="${u.rate_limited_today ? "loss" : ""}">${u.rate_limited_today}</b><span>refused (over limit) today</span></div></div>
    <div class="verdict ${esc(u.verdict)}"><span class="ic">${icon}</span><span><b>${word}.</b> ${esc(u.message || "")}</span></div></div>` + yahoo;
  $("#fh-when").textContent = u.last_call ? `last call ${u.last_call.slice(5, 16)}` : "";
}
setInterval(() => { if (S.tab === "research" && !document.hidden) renderNewsSources(); }, 15000);

let rxDays = 7;
$("#rx-days").onclick = e => {
  const b = e.target.closest("button[data-days]"); if (!b) return;
  rxDays = +b.dataset.days;
  $$("#rx-days button").forEach(x => x.setAttribute("aria-pressed", x === b));
};
$("#rx-go").onclick = async () => {
  const btn = $("#rx-go"), st = $("#rx-status");
  btn.disabled = true; st.innerHTML = `<span class="muted">Building the zip…</span>`;
  try {
    const r = await fetch(`/api/run/${encodeURIComponent(S.run)}/research/export?days=${rxDays}`);
    if (!r.ok) { const j = await r.json().catch(() => ({})); st.innerHTML = `<span class="loss">${esc(j.detail || "Export failed (" + r.status + ")")}</span>`; return; }
    const name = (r.headers.get("Content-Disposition") || "").match(/filename="?([^";]+)/)?.[1] || "research.zip";
    const url = URL.createObjectURL(await r.blob());
    const a = Object.assign(document.createElement("a"), {href: url, download: name});
    document.body.append(a); a.click(); a.remove(); setTimeout(() => URL.revokeObjectURL(url), 5000);
    st.innerHTML = `<span class="gain">Downloaded ${esc(name)}</span>`;
  } catch (e) { st.innerHTML = `<span class="loss">${esc(String(e))}</span>`; }
  finally { btn.disabled = false; }
};
