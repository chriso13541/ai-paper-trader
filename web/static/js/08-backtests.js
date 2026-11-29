// ---------------------------------------------------------------- backtest runs
let BTF = "all";
$("#btfilter").addEventListener("click", e => { const b = e.target.closest("button[data-f]"); if (!b) return;
  BTF = b.dataset.f; $$("#btfilter button").forEach(x => x.setAttribute("aria-pressed", String(x === b))); renderBacktests(); });
$("#btsearch").addEventListener("input", () => renderBacktests());
const fmtDate = d => d ? new Date(d + "T12:00:00").toLocaleDateString(undefined, {month: "short", day: "numeric", year: "numeric"}) : "?";
const spanDays = (a, b) => a && b ? Math.round((new Date(b) - new Date(a)) / 864e5) : null;
function btState(x) {
  if (x.pending) return "starting";
  if (x.live?.running || x.job?.running) return "running";
  if (x.job?.state === "failed" && (!x.r?.status || x.r.status === "running")) return "failed";
  if (x.r?.status === "stopped") return "stopped";
  if (x.r?.status === "done") return "done";
  if (x.r?.status === "running") return "interrupted";
  return x.r?.status || "done";
}
function renderBacktests() {
  const list = $("#btlist"); if (!list) return;
  const runs = (S.runs || []).filter(r => r.mode === "backtest"), jobs = S.jobs || [], live = S.status?.backtests || [];
  const jobFor = n => jobs.find(j => j.kind === "backtest" && j.run === n);
  const items = [
    ...jobs.filter(j => j.kind === "backtest" && j.running && !runs.some(r => r.name === j.run)).map(j => ({pending: true, name: j.run, job: j})),
    ...runs.map(r => ({r, name: r.name, job: jobFor(r.name), live: live.find(b => b.name === r.name)}))];
  items.forEach(x => x.state = btState(x));
  const nRunning = items.filter(x => ["running", "starting"].includes(x.state)).length;
  $("#nav-bt").textContent = nRunning; $("#nav-bt").classList.toggle("hide", !nRunning);
  const q = ($("#btsearch").value || "").toLowerCase();
  const shown = items.filter(x => (BTF === "all" || (BTF === "running" ? ["running", "starting"].includes(x.state) : !["running", "starting"].includes(x.state)))
      && (!q || `${x.name} ${x.r?.model || ""} ${x.r?.compute || ""}`.toLowerCase().includes(q)))
    .sort((a, b) => (["running", "starting"].includes(b.state) - ["running", "starting"].includes(a.state)));
  if (!shown.length) { list.innerHTML = `<div class="empty">${items.length ? "No backtests match." : "No backtests yet. Start one with the form."}</div>`; return; }
  list.innerHTML = shown.map(x => {
    const r = x.r || {}, v = r.variant || {}, st = x.state, run = st === "running" || st === "starting";
    const tags = [];
    if (r.model) tags.push(`<span class="tag ai">🧠 ${esc(r.model)}${r.compute ? " · " + esc(r.compute) : ""}</span>`);
    else if (!x.pending) tags.push(`<span class="tag">rules only</span>`);
    if (r.bots?.length) { const c = [...new Set(r.bots.map(b => b.starting_cash))]; tags.push(`<span class="tag">${c.length === 1 ? money(c[0], 0) + " each" : r.bots.map(b => `${esc(b.name)} ${money(b.starting_cash, 0)}`).join(" · ")}</span>`); }
    const cb = Object.values(r.contributions || {})[0];
    if (cb?.amount) tags.push(`<span class="tag">+${money(cb.amount, 0)} ${esc(cb.frequency)}</span>`);
    if (v.options === false) tags.push(`<span class="tag">no options</span>`);
    if (v.exit_rules === "classic") tags.push(`<span class="tag">classic exits</span>`);
    else if (v.exit_rules) tags.push(`<span class="tag">exit ${Math.round((v.trend_exit_buffer || 0) * 100)}% / ${v.trend_exit_confirm_days}d · cool-down ${v.reentry_cooldown_days}d</span>`);
    if (r.synthetic) tags.push(`<span class="tag warn">synthetic data</span>`);
    const p = x.live?.progress || r.progress;
    let prog = "";
    if (run) {
      const f = p ? p.done / p.total : 0, eta = p && p.done ? p.elapsed_s / p.done * (p.total - p.done) : null;
      prog = `<div class="prog" role="progressbar" aria-valuenow="${Math.round(f * 100)}" aria-valuemin="0" aria-valuemax="100"><div style="width:${(f * 100).toFixed(1)}%"></div></div>
        <div class="pmeta">${p ? `<span><b>${Math.round(f * 100)}%</b> · day ${p.done} of ${p.total}</span><span>simulating ${esc(p.date)}</span><span>${ago(p.elapsed_s)} so far</span>${eta != null && p.done > 1 ? `<span>about ${ago(Math.round(eta))} left</span>` : ""}`
          : `<span>${x.pending ? "Downloading prices and setting up…" : "Starting…"}</span>`}</div>`;
    }
    const res = r.results || {}, names = Object.keys(res);
    let tiles = "";
    if (names.length) {
      const best = names.reduce((a, b) => (res[b].return > res[a].return ? b : a));
      const clearWin = names.length > 1 && names.every(n => n === best || res[best].return - res[n].return > 1e-4);
      tiles = `<div class="res">` + (r.bots || []).filter(b => res[b.name]).map((b, i) => { const o = res[b.name];
        return `<div class="${clearWin && b.name === best && !run ? "win" : ""}" ${clearWin && b.name === best && !run ? 'title="Best return in this run"' : ""}><span class="k"><span class="dot-s" style="background:${css(SERIES[i % SERIES.length])}"></span>${esc(b.name)}${b.use_ai ? " · AI" : ""}</span>
          <span class="v">${gl(o.return, pct(o.return))}</span><span class="s">${money(o.equity)} from ${money(o.deposits, 0)}${run ? " · so far" : ""}</span></div>`; }).join("") +
        (r.bench_return != null ? `<div><span class="k"><span class="dash"></span>SPY buy &amp; hold</span><span class="v">${gl(r.bench_return, pct(r.bench_return))}</span><span class="s">same deposits${run ? " · so far" : ""}</span></div>` : "") + `</div>`;
      if (res.ai && res.rules && !run) {
        const d = res.ai.return - res.rules.return;
        tiles += `<div class="pmeta"><span>AI vs rules: ${gl(d, (d >= 0 ? "+" : "−") + Math.abs(d * 100).toFixed(2) + " pts")}</span>${r.trades != null ? `<span>${r.trades} trades</span>` : ""}</div>`;
      }
    }
    const when = r.start ? `${fmtDate(r.start)} → ${fmtDate(r.end)} · ${spanDays(r.start, r.end)} days` : "";
    const acts = [];
    if (!x.pending) acts.push(`<button class="btn sm primary" data-view="${esc(x.name)}">View results</button>`);
    if (run && x.job) acts.push(`<button class="btn sm danger" data-stop="${esc(x.job.id)}">Stop</button>`);
    if (x.job) acts.push(`<button class="btn sm" data-log="${esc(x.job.id)}" data-title="${esc("Backtest " + x.name)}">${run ? "Live log" : "Log"}</button>`);
    if (!run && !x.pending) acts.push(`<a class="btn sm" href="/api/run/${encodeURIComponent(x.name)}/csv/trades">⬇ Trades CSV</a>`,
      `<a class="btn sm" href="/api/run/${encodeURIComponent(x.name)}/export">⬇ Everything (.zip)</a>`);
    if (!x.pending) acts.push(`<button class="btn sm" data-reuse="${esc(x.name)}" title="Fill the form with this run's settings">↺ Use these settings</button>`);
    if (run && !x.job) acts.push(`<span class="muted" style="font-size:12.5px;align-self:center">started from the terminal</span>`);
    return `<div class="btc ${run ? "running" : ""}"><div class="h"><span class="nm">${esc(x.name)}</span><span class="state ${st === "starting" ? "running" : st}">${st}</span><span class="when">${when}</span></div>
      ${tags.length ? `<div class="tags">${tags.join("")}</div>` : ""}${prog}${tiles}<div class="acts">${acts.join("")}</div></div>`;
  }).join("");
}
document.addEventListener("click", e => {
  const b = e.target.closest("[data-reuse]"); if (!b) return;
  const r = (S.runs || []).find(x => x.name === b.dataset.reuse); if (!r) return;
  const f = $("#btform"), v = r.variant || {};
  f.start.value = r.start; f.end.value = r.end; f.name.value = "";
  (r.bots || []).forEach(bt => { const el = f.elements["cash_" + bt.name]; if (el) el.value = bt.starting_cash; });
  const c = Object.values(r.contributions || {})[0] || {amount: 0, frequency: "monthly", day: 1};
  f.c_amount.value = c.amount || 0; f.c_frequency.value = c.frequency || "monthly"; f.c_day.value = c.day || 1; syncDay(f);
  f.options.checked = v.options !== false; f.exit_rules.value = v.exit_rules || "current";
  f.use_ai.checked = !!r.model; $("#btmodel").disabled = $("#btcompute").disabled = !r.model;
  if (r.compute && [...f.compute.options].some(o => o.value === r.compute)) f.compute.value = r.compute;
  if (r.model) { if (![...f.model.options].some(o => o.value === r.model)) f.model.insertAdjacentHTML("beforeend", `<option value="${esc(r.model)}">${esc(r.model)}</option>`); f.model.value = r.model; }
  $("#btmsg").textContent = `Filled in from ${r.name}. Change anything (another model, say) and start.`;
  $("#btformcard").scrollIntoView({behavior: "smooth", block: "start"});
});

