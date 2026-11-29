// ===================================================================== accounts sidebar
function dayChange(name) {
  // change since the last snapshot of the previous day (Fidelity's "Today's gain/loss")
  const {dates, series} = S.eq; const v = series[name]; if (!v) return null;
  let i = v.length - 1; while (i >= 0 && v[i] == null) i--; if (i < 1) return null;
  const today = dates[i].slice(0, 10); let j = i - 1;
  while (j >= 0 && (v[j] == null || dates[j].slice(0, 10) === today)) j--;
  if (j < 0) return null;
  const dep = S.eq.deposits?.[name], tw = S.eq.twr?.[name];
  const flow = dep && dep[i] != null && dep[j] != null ? dep[i] - dep[j] : 0;   // today's contribution isn't a gain
  return {abs: v[i] - v[j] - flow, pct: tw && tw[i] && tw[j] ? tw[i] / tw[j] - 1 : (v[i] - flow) / v[j] - 1};
}

function renderAccounts() {
  const bs = bots(), bm = S.sum.benchmark;
  $("#acct-asof").textContent = bs[0]?.as_of ? "as of " + bs[0].as_of : "";
  let h = `<button class="acct" data-acct="all" aria-pressed="${S.acct === "all"}"><span class="bar"></span>
    <div><div class="nm">All accounts</div><div class="sub">Compare ${bs.length} bots</div></div><div></div></button>`;
  for (const b of bs) {
    const gain = b.gain ?? b.equity - b.starting_cash;
    h += `<button class="acct" data-acct="${esc(b.name)}" aria-pressed="${S.acct === b.name}"><span class="bar"></span>
      <div><div class="nm"><span class="dot" style="background:${botColor(b.name)}"></span>${esc(b.name)}</div>
        <div class="sub">${b.use_ai ? "Rules + " + esc(b.model || "AI") : "Rules only"}</div></div>
      <div><div class="val num">${money(b.equity)}</div><div class="chg num">${gl(gain, `${smoney(gain, 0)} (${pct(b.total_return)})`)}</div></div></button>`;
  }
  if (bm) h += `<div class="acct bench"><span class="bar"></span>
      <div><div class="nm"><span class="dash"></span>${esc(S.sum.benchmark_symbol)} buy &amp; hold</div><div class="sub">Benchmark</div></div>
      <div><div class="val num">${gl(bm.total_return, pct(bm.total_return))}</div><div class="chg muted">since start</div></div></div>`;
  $("#accts").innerHTML = h;
}
$("#accts").addEventListener("click", e => {
  const b = e.target.closest("button[data-acct]"); if (!b) return;
  S.acct = b.dataset.acct; store("acct", S.acct); renderAll();
  b.scrollIntoView({behavior: "smooth", inline: "nearest", block: "nearest"});
});

// ===================================================================== summary
function renderSummary() {
  const b = single();
  // hero
  if (b) {
    const gain = b.gain ?? b.equity - b.starting_cash, d = dayChange(b.name);
    $("#herocard").innerHTML = `<div class="hero">
        <div class="label">${esc(b.name)} · ${b.use_ai ? "Rules + AI reviewer" : "Rules only"}</div>
        <div class="big num">${money(b.equity)}</div>
        <div class="changes">
          <div><span class="k">Today's gain/loss</span><span class="v num">${d ? gl(d.abs, `${smoney(d.abs)} (${pct(d.pct)})`) : "–"}</span></div>
          <div><span class="k">Total gain/loss</span><span class="v num">${gl(gain, `${smoney(gain)} (${pct(b.total_return)})`)}</span></div>
          <div><span class="k">vs ${esc(S.sum.benchmark_symbol)}</span><span class="v num">${S.sum.benchmark ? gl(b.total_return - S.sum.benchmark.total_return, pct(b.total_return - S.sum.benchmark.total_return)) : "–"}</span></div>
        </div></div>
      <div class="stats">
        <div><div class="k">Money put in</div><div class="v num">${money(b.deposits ?? b.starting_cash, 0)}</div></div>
        <div><div class="k">Contributions</div><div class="v num" style="font-size:14px">${esc(contribLabel(b.contribution))}</div></div>
        <div><div class="k">Cash available</div><div class="v num">${money(b.allocation?.cash)}</div></div>
        <div><div class="k">Max drawdown</div><div class="v num">${pct(-b.max_drawdown, 1)}</div></div>
        <div><div class="k">Sharpe</div><div class="v num">${b.sharpe == null ? "–" : b.sharpe.toFixed(2)}</div></div>
        <div><div class="k">Trades</div><div class="v num">${b.trades}</div></div>
        <div><div class="k">Win rate</div><div class="v num">${b.win_rate == null ? "–" : (b.win_rate * 100).toFixed(0) + "%"}</div></div>
      </div>`;
    $("#herocard").classList.remove("hide"); $("#tiles").classList.add("hide");
  } else {
    $("#herocard").classList.add("hide"); $("#tiles").classList.remove("hide");
    const bm = S.sum.benchmark;
    $("#tiles").innerHTML = bots().map(x => {
      const gain = x.gain ?? x.equity - x.starting_cash;
      return `<div class="card tile" data-acct="${esc(x.name)}" role="button" tabindex="0">
        <div class="nm"><span class="dot" style="background:${botColor(x.name)}"></span>${esc(x.name)} <span class="muted" style="font-weight:400">· ${x.use_ai ? "AI" : "rules"}</span></div>
        <div class="big num">${money(x.equity)}</div>
        <div class="row"><span class="muted">Total</span><span class="num">${gl(gain, `${smoney(gain, 0)} (${pct(x.total_return)})`)}</span></div>
        <div class="row"><span class="muted">Max drawdown</span><span class="num">${pct(-x.max_drawdown, 1)}</span></div>
        <div class="row"><span class="muted">Trades · win rate</span><span class="num">${x.trades} · ${x.win_rate == null ? "–" : (x.win_rate * 100).toFixed(0) + "%"}</span></div></div>`;
    }).join("") + (bm ? `<div class="card tile static">
        <div class="nm"><span class="dash"></span>${esc(S.sum.benchmark_symbol)} buy &amp; hold</div>
        <div class="big num">${gl(bm.total_return, pct(bm.total_return))}</div>
        <div class="row"><span class="muted">Max drawdown</span><span class="num">${pct(-bm.max_drawdown, 1)}</span></div>
        <div class="row"><span class="muted">Sharpe</span><span class="num">${bm.sharpe == null ? "–" : bm.sharpe.toFixed(2)}</span></div></div>` : "");
  }
  $("#charttitle").textContent = b ? "Balance history" : "Performance comparison";
  renderModeButtons(); drawChart(); renderEqTable(); renderAlloc(); renderRecent(); renderLatestPlan();
}
$("#tiles").addEventListener("click", e => { const t = e.target.closest("[data-acct]"); if (t) { S.acct = t.dataset.acct; store("acct", S.acct); renderAll(); } });
$("#tiles").addEventListener("keydown", e => { if (e.key === "Enter") e.target.click(); });
$$("[data-goto]").forEach(b => b.onclick = () => switchTab(b.dataset.goto));

// ---------------------------------------------------------------- chart
const cashDiffers = () => new Set(Object.values(S.eq?.starting_cash || {})).size > 1;
const effMode = () => S.mode || (!single() && cashDiffers() ? "pct" : single() ? "usd" : "pct");
function renderModeButtons() {
  $$("#mode button").forEach(x => x.setAttribute("aria-pressed", x.dataset.m === effMode()));
  $$("#range button").forEach(x => x.setAttribute("aria-pressed", x.dataset.r === S.range));
}
$("#mode").onclick = e => { const x = e.target.closest("button"); if (!x) return; S.mode = x.dataset.m; renderModeButtons(); drawChart(); };
$("#range").onclick = e => { const x = e.target.closest("button"); if (!x) return; S.range = x.dataset.r; renderModeButtons(); drawChart(); };

function rangeStart(dates) {
  if (S.range === "ALL" || !dates.length) return 0;
  const last = new Date(dates[dates.length - 1].slice(0, 10) + "T00:00:00");
  const c = new Date(last);
  if (S.range === "YTD") c.setMonth(0, 1);
  else c.setDate(c.getDate() - ({"1W": 7, "1M": 30, "3M": 91, "1Y": 365})[S.range]);
  const iso = c.toISOString().slice(0, 10);
  const i = dates.findIndex(d => d.slice(0, 10) >= iso);
  return Math.max(0, i);
}

function niceTicks(lo, hi, n) {
  const span = hi - lo || 1, step0 = span / n, mag = 10 ** Math.floor(Math.log10(step0));
  const step = [1, 2, 2.5, 5, 10].map(m => m * mag).find(s => s >= step0);
  const out = []; for (let v = Math.ceil(lo / step) * step; v <= hi + 1e-9; v += step) out.push(v); return out;
}

function drawChart() {
  const host = $("#chart"), tip = $("#tip");
  host.querySelector("svg")?.remove(); host.querySelector(".empty")?.remove();
  const {dates: allDates, series, starting_cash, benchmark_ratio, twr, deposits, bench_value} = S.eq;
  const b = single();
  if (!allDates.length) {
    host.insertAdjacentHTML("beforeend", `<div class="empty">No history yet. The chart fills in after the first check.</div>`);
    $("#legend").innerHTML = ""; return;
  }
  const i0 = rangeStart(allDates), dates = allDates.slice(i0);
  const P = effMode() === "pct";
  const names = b ? [b.name] : Object.keys(series);
  // % mode = time-weighted return over the selected range, so contributions never look like gains
  const firstOf = arr => { for (const x of arr) if (x != null) return x; return null; };
  const cashRef = b ? starting_cash[b.name] : Object.values(starting_cash)[0];
  const refBot = b ? b.name : Object.keys(series)[0];
  const lines = names.map(n => {
    const v = series[n].slice(i0), t = (twr?.[n] || series[n].map(x => x == null ? null : x / starting_cash[n])).slice(i0);
    const t0 = firstOf(t) || 1;
    return {name: n, color: b ? css("--line") : botColor(n), dash: false, w: b ? 2.5 : 2,
            v: P ? t.map(x => x == null ? null : x / t0 - 1) : v};
  });
  const br = benchmark_ratio.slice(i0); const br0 = firstOf(br) || 1;
  const bv = (bench_value?.[refBot] || benchmark_ratio.map(r => r == null ? null : r * cashRef)).slice(i0);
  lines.push({name: S.sum.benchmark_symbol + " buy & hold", color: css("--bench"), dash: true, w: 1.75,
              v: P ? br.map(r => r == null ? null : r / br0 - 1) : bv});
  // "Money put in" step line when there are contributions (single account, $ view)
  const dep = deposits?.[refBot]?.slice(i0);
  const hasFlows = dep && new Set(dep.filter(x => x != null)).size > 1;
  if (!P && b && hasFlows)
    lines.push({name: "Money put in", color: css("--text-2"), dash: true, w: 1.25, step: true, dots: true, v: dep});
  $("#legend").innerHTML = lines.map(l => `<span>${l.dots ? '<span class="dash" style="border-top-style:dotted;border-color:var(--text-2)"></span>' : l.dash ? '<span class="dash"></span>' : `<span class="dot" style="background:${l.color}"></span>`}${esc(l.name)}${
    !P && l.dash && !l.step ? ` <span class="muted">(${hasFlows ? "same deposits" : "as if " + money(cashRef, 0)})</span>` : ""}</span>`).join("") +
    (P && S.range !== "ALL" ? `<span class="muted">% change over the selected range</span>` : "");

  const W = Math.max(300, host.clientWidth - 12), narrow = W < 560;
  const H = narrow ? 230 : 320, m = {t: 14, r: narrow ? 12 : 16, b: 26, l: narrow ? 52 : 66};
  const iw = W - m.l - m.r, ih = H - m.t - m.b;
  const all = lines.flatMap(l => l.v.filter(x => x != null));
  let lo = Math.min(...all), hi = Math.max(...all);
  const pad = (hi - lo) * .08 || (P ? .01 : 50); lo -= pad; hi += pad;
  const n = dates.length;
  const x = i => m.l + (n === 1 ? iw / 2 : i / (n - 1) * iw);
  const y = v => m.t + (1 - (v - lo) / (hi - lo)) * ih;
  const axis = v => P ? pct(v, 0) : money(v, 0);
  let g = "";
  for (const t of niceTicks(lo, hi, narrow ? 4 : 6)) {
    g += `<line x1="${m.l}" x2="${m.l + iw}" y1="${y(t)}" y2="${y(t)}" stroke="${css("--grid")}"/>`;
    g += `<text x="${m.l - 8}" y="${y(t) + 4}" text-anchor="end">${axis(t)}</text>`;
  }
  const ticks = Math.min(narrow ? 4 : 7, n);
  for (let k = 0; k < ticks; k++) {
    const i = Math.round(k * (n - 1) / Math.max(ticks - 1, 1));
    const d = dates[i], lbl = S.range === "1W" || S.range === "1M" ? d.slice(5, 10) : d.slice(0, 7);
    g += `<text x="${x(i)}" y="${H - 7}" text-anchor="${k === 0 ? "start" : k === ticks - 1 ? "end" : "middle"}">${lbl}</text>`;
  }
  const zero = P ? 0 : (!hasFlows && (b || !cashDiffers()) ? cashRef : null);
  if (zero != null && zero > lo && zero < hi)
    g += `<line x1="${m.l}" x2="${m.l + iw}" y1="${y(zero)}" y2="${y(zero)}" stroke="${css("--neutral")}" stroke-dasharray="2 4"/>`;
  // single account: soft area fill under the line, Fidelity-style
  if (b) {
    const l = lines[0]; let d = "", first = null, last = null;
    l.v.forEach((v, i) => { if (v == null) return; d += (first == null ? "M" : "L") + x(i).toFixed(1) + "," + y(v).toFixed(1); if (first == null) first = i; last = i; });
    if (first != null) {
      g += `<defs><linearGradient id="fill" x1="0" x2="0" y1="0" y2="1"><stop offset="0" stop-color="${l.color}" stop-opacity=".18"/><stop offset="1" stop-color="${l.color}" stop-opacity="0"/></linearGradient></defs>`;
      g += `<path d="${d}L${x(last)},${m.t + ih}L${x(first)},${m.t + ih}Z" fill="url(#fill)"/>`;
    }
  }
  for (const l of [...lines].reverse()) {
    let d = "", pen = false, prev = null;
    l.v.forEach((v, i) => { if (v == null) { pen = false; return; }
      if (l.step && pen && prev != null) d += "L" + x(i).toFixed(1) + "," + y(prev).toFixed(1);   // stair-step for deposits
      d += (pen ? "L" : "M") + x(i).toFixed(1) + "," + y(v).toFixed(1); pen = true; prev = v; });
    g += `<path d="${d}" fill="none" stroke="${l.color}" stroke-width="${l.w}" stroke-linejoin="round" stroke-linecap="round" ${l.dots ? 'stroke-dasharray="1.5 3.5"' : l.dash ? 'stroke-dasharray="5 4"' : ""}/>`;
    if (n === 1 && l.v[0] != null) g += `<circle cx="${x(0)}" cy="${y(l.v[0])}" r="4" fill="${l.color}"/>`;
  }
  g += `<g id="hov" style="display:none"><line id="xh" y1="${m.t}" y2="${m.t + ih}" stroke="${css("--text-2")}" stroke-width="1" stroke-dasharray="3 3"/>` +
       lines.map((l, k) => `<circle id="hd${k}" r="5" fill="${l.color}" stroke="${css("--surface")}" stroke-width="2"/>`).join("") + `</g>`;
  g += `<rect id="hit" x="${m.l}" y="${m.t}" width="${iw}" height="${ih}" fill="transparent"/>`;
  const NS = "http://www.w3.org/2000/svg", svg = document.createElementNS(NS, "svg");
  svg.setAttribute("viewBox", `0 0 ${W} ${H}`); svg.setAttribute("height", H);
  svg.setAttribute("role", "img"); svg.setAttribute("aria-label", "Account value over time compared with the benchmark");
  svg.innerHTML = g; host.appendChild(svg);

  const hov = svg.querySelector("#hov"), hit = svg.querySelector("#hit");
  const show = ev => {
    const r = svg.getBoundingClientRect(), px = (ev.clientX - r.left) * (W / r.width);
    const i = Math.max(0, Math.min(n - 1, Math.round((px - m.l) / iw * (n - 1))));
    hov.style.display = ""; const xh = svg.querySelector("#xh"); xh.setAttribute("x1", x(i)); xh.setAttribute("x2", x(i));
    lines.forEach((l, k) => { const c = svg.querySelector("#hd" + k); if (l.v[i] == null) { c.style.display = "none"; return; }
      c.style.display = ""; c.setAttribute("cx", x(i)); c.setAttribute("cy", y(l.v[i])); });
    tip.innerHTML = `<div class="muted" style="margin-bottom:4px">${esc(dates[i])}</div>` + lines.map(l =>
      `<div class="r"><span>${l.dash ? '<span class="dash"></span>' : `<span class="dot" style="background:${l.color}"></span>`} ${esc(l.name)}</span><b class="num">${P ? pct(l.v[i]) : money(l.v[i])}</b></div>`).join("");
    tip.style.display = "block";
    const left = x(i) / W * r.width + 6;
    tip.style.left = Math.max(4, Math.min(left > r.width * .55 ? left - tip.offsetWidth - 14 : left + 14, r.width - tip.offsetWidth)) + "px";
    tip.style.top = "8px";
  };
  const hide = () => { hov.style.display = "none"; tip.style.display = "none"; };
  hit.addEventListener("pointermove", show); hit.addEventListener("pointerdown", show);
  hit.addEventListener("pointerleave", hide);
}

function renderEqTable() {
  const {dates, series, benchmark_ratio} = S.eq, names = single() ? [S.acct] : Object.keys(series);
  const step = Math.max(1, Math.floor(dates.length / 80));
  let h = `<thead><tr><th>Date</th>${names.map(n => `<th class="r">${esc(n)}</th>`).join("")}<th class="r">${esc(S.sum.benchmark_symbol)} return</th></tr></thead><tbody>`;
  for (let i = dates.length - 1; i >= 0; i -= step)
    h += `<tr><td>${esc(dates[i])}</td>${names.map(n => `<td class="r num">${money(series[n][i])}</td>`).join("")}<td class="r num">${pct(benchmark_ratio[i] == null ? null : benchmark_ratio[i] - 1)}</td></tr>`;
  $("#eqtable").innerHTML = h + "</tbody>";
}

// ---------------------------------------------------------------- allocation
function renderAlloc() {
  const list = single() ? [single()] : bots();
  $("#alloc").innerHTML = list.map(b => {
    const a = b.allocation || {}, tot = SLEEVES.reduce((s, p) => s + (a[p[0]] || 0), 0) || 1;
    return `${list.length > 1 ? `<div style="font-weight:700;margin-top:6px">${esc(b.name)}</div>` : ""}
      <div class="bar" role="img" aria-label="${SLEEVES.map(p => `${p[1]} ${Math.round(100 * (a[p[0]] || 0) / tot)}%`).join(", ")}">
        ${SLEEVES.filter(p => a[p[0]] > 0).map(p => `<div style="flex:${a[p[0]]};background:${css(p[2])}"></div>`).join("")}</div>
      ${list.length === 1 ? `<table class="t" style="font-size:14px"><tbody>${SLEEVES.map(p => `<tr>
        <td style="border:0;padding:5px 0"><span class="sw" style="background:${css(p[2])}"></span>${p[1]}</td>
        <td class="r num" style="border:0;padding:5px 0">${money(a[p[0]] || 0)}</td>
        <td class="r num muted" style="border:0;padding:5px 0 5px 12px;width:52px">${Math.round(100 * (a[p[0]] || 0) / tot)}%</td></tr>`).join("")}</tbody></table>` :
      `<div class="muted" style="font-size:12.5px;display:flex;flex-wrap:wrap;gap:2px 12px">${SLEEVES.map(p => `<span><span class="sw" style="background:${css(p[2])}"></span>${p[1]} ${Math.round(100 * (a[p[0]] || 0) / tot)}%</span>`).join("")}</div>`}`;
  }).join("");
}

