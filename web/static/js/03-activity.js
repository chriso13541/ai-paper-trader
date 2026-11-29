// ---------------------------------------------------------------- activity
const fmtQty = q => (+q).toLocaleString(undefined, {maximumFractionDigits: 4});
const hasTime = ts => ts && ts.length > 10 && /\d\d:\d\d/.test(ts.slice(11, 16));
function fmtTime(ts) {
  if (!hasTime(ts)) return "";
  const [h, m] = ts.slice(11, 16).split(":").map(Number);
  return `${(h % 12) || 12}:${String(m).padStart(2, "0")} ${h < 12 ? "AM" : "PM"}`;
}
const fmtDay = (ts, long) => new Date(ts.slice(0, 10) + "T12:00:00").toLocaleDateString(undefined,
  long ? {weekday: "long", month: "long", day: "numeric", year: "numeric"} : {weekday: "short", month: "short", day: "numeric"});
const fmtWhen = ts => fmtDay(ts) + (hasTime(ts) ? " · " + fmtTime(ts) : "");
const cap = s => s ? s[0].toUpperCase() + s.slice(1) : s;

function actTitle(x) {
  if (x.type === "DEPOSIT") return {ic: '<div class="ic dep">+</div>', t1: "Contribution", t2: `Added to cash${x.note ? " · " + esc(x.note) : ""}`};
  const opt = x.kind === "option", parts = x.key.split(" ");
  const verb = x.type === "BUY" ? "Bought" : x.type === "EXPIRE" ? "Expired" : "Sold";
  const unit = opt ? (x.qty === 1 ? "contract" : "contracts") : (x.qty === 1 ? "share" : "shares");
  const desc = opt ? `${parts[0]} ${parts[2].endsWith("C") ? "call" : "put"} $${parts[2].slice(0, -1)} · exp ${parts[1]}` : x.key;
  const ic = x.type === "BUY" ? '<div class="ic buy">B</div>' : x.type === "EXPIRE" ? '<div class="ic exp">X</div>' : '<div class="ic sell">S</div>';
  return {ic, t1: `${verb} ${esc(desc)}`, t2: `${fmtQty(x.qty)} ${unit} @ ${money(x.price)} · ${esc(x.bucket)}`};
}

// compact row for the Summary "Recent activity" card, now with date + time
function actRow(x, showBot) {
  const t = actTitle(x);
  return `<div class="act">${t.ic}<div><div class="t1">${t.t1}</div>
      <div class="t2">${t.t2}${showBot ? ` · <span class="dot" style="background:${botColor(x.bot)}"></span> ${esc(x.bot)}` : ""}</div>
      <div class="when2">${esc(fmtWhen(x.date))}${x.check && x.type !== "DEPOSIT" ? " · " + esc(x.check) : ""}</div></div>
    <div class="amt num">${x.type === "DEPOSIT" ? `<span class="gain">+${money(x.amount)}</span>` : money(Math.abs(x.amount))}
      ${x.realized_pnl != null ? `<div class="t2">${gl(x.realized_pnl, smoney(x.realized_pnl))}</div>` : ""}</div></div>`;
}
function acctActivity() { return (S.act || []).filter(x => !single() || x.bot === S.acct); }
function renderRecent() {
  const t = acctActivity().slice(0, 6);
  $("#recent").innerHTML = t.length ? t.map(x => actRow(x, !single())).join("") : `<div class="empty">No activity yet.</div>`;
}

let actRangeSel = "ALL";
function filteredActivity() {
  let t = acctActivity();
  if (actRangeSel !== "ALL" && t.length) {
    const last = new Date((t[0].date || "").slice(0, 10) + "T12:00:00"), c = new Date(last);
    if (actRangeSel === "YTD") c.setMonth(0, 1); else c.setDate(c.getDate() - ({"1W": 7, "1M": 30, "3M": 91})[actRangeSel]);
    const iso = c.toISOString().slice(0, 10);
    t = t.filter(x => x.date.slice(0, 10) >= iso);
  }
  const ty = $("#acttype").value, sl = $("#actsleeve").value, q = $("#actq").value.trim().toUpperCase();
  if (ty === "pnl") t = t.filter(x => x.realized_pnl != null);
  else if (ty === "ai") t = t.filter(x => x.ai_verdict && !["auto", "mandatory"].includes(x.ai_verdict));
  else if (ty !== "all") t = t.filter(x => x.type === ty);
  if (sl !== "all") t = t.filter(x => x.bucket === sl);
  if (q) t = t.filter(x => (x.key || "").toUpperCase().includes(q));
  return t;
}

function actDetail(x) {
  if (x.type === "DEPOSIT") return `<div class="adetail"><div><h4>Contribution</h4><div class="kv">
      <span>When</span><span>${esc(fmtWhen(x.date))}</span><span>Amount</span><span class="gain">+${money(x.amount)}</span>
      <span>Cash after</span><span>${money(x.cash_after)}</span></div></div>
      <div><h4>What happens next</h4><p>New cash goes into the core ETFs (up to their targets) at the next check. It's never counted as a gain.</p></div></div>`;
  const s = x.signals || {}, op = x.opinion, tr = x.trip, mult = x.multiplier || 1;
  const sigRows = [["Price", s.price != null ? money(s.price) : null], ["1-day", s.ret_1d != null ? pct(s.ret_1d, 1) : null],
                   ["1-month", s.ret_1m != null ? pct(s.ret_1m, 1) : null], ["3-month", s.ret_3m != null ? pct(s.ret_3m, 1) : null],
                   ["RSI (14)", s.rsi14], ["50 / 200-day avg", s.sma50 != null ? `${money(s.sma50)} / ${money(s.sma200)}` : null],
                   ["Days to expiry", s.dte], ["P&L when sold", s.pnl_pct != null ? pct(s.pnl_pct, 1) : null]].filter(r => r[1] != null);
  const aiShown = x.ai_verdict && !["auto"].includes(x.ai_verdict);
  return `<div class="adetail">
    <div><h4>Order</h4><div class="kv">
      <span>When</span><span>${esc(fmtWhen(x.date))}${hasTime(x.date) ? " ET" : ""}</span>
      <span>Check</span><span>${esc(cap(x.check || ""))}</span>
      <span>Account</span><span>${esc(x.bot)}</span>
      <span>Quantity</span><span>${fmtQty(x.qty)}${mult > 1 ? ` × ${mult}` : ""}</span>
      <span>Price</span><span>${money(x.price)}</span>
      <span>Value</span><span>${money(x.gross)}</span>
      <span>Fees</span><span>${money(x.fees)}</span>
      <span>Cash ${x.type === "BUY" ? "spent" : "received"}</span><span>${money(Math.abs(x.amount))}</span>
      <span>Cash after</span><span>${money(x.cash_after)}</span>
      <span>Position after</span><span>${x.position_after ? fmtQty(x.position_after) + (mult > 1 ? " contracts" : " shares") : "closed"}</span>
      ${x.realized_pnl != null ? `<span>Realized P&amp;L</span><span>${gl(x.realized_pnl, smoney(x.realized_pnl))}</span>` : ""}</div></div>
    <div><h4>Why: ${x.mandatory ? "rule-based exit" : "algorithm"}</h4><p>${esc(x.reason || "–")}</p>
      ${aiShown ? `<h4 style="margin-top:12px">AI reviewer ${pill(x.ai_verdict)} ${x.ai_confidence != null ? `<span class="muted" style="text-transform:none;letter-spacing:0">confidence ${Math.round(x.ai_confidence * 100)}%</span>` : ""}</h4>
        <p>${x.mandatory ? "Rule-based exits run regardless of the AI." : esc(x.ai_reasoning || "–")}</p>` : ""}</div>
    ${sigRows.length ? `<div><h4>Signals at the time</h4><div class="kv">${sigRows.map(([k, v]) => `<span>${k}</span><span>${esc(String(v))}</span>`).join("")}</div></div>` : ""}
    ${op ? `<div><h4>AI research view on ${esc(x.underlying)}</h4><p>${stance(op.stance)} <span class="muted">conviction ${Math.round((op.conviction || 0) * 100)}% · ${esc(op.date)}</span></p>
      <p style="margin-top:6px">${esc(op.summary || "")}</p></div>` : ""}
    ${tr ? `<div><h4>This trade overall</h4><div class="kv">
      <span>Status</span><span>${tr.status === "open" ? "Still open" : "Closed"}</span>
      <span>Opened</span><span>${esc(fmtWhen(tr.entry_date))}</span>
      ${tr.status === "closed" ? `<span>Closed</span><span>${esc(fmtWhen(tr.exit_date))}</span><span>Exit rule</span><span>${esc(tr.exit_rule || "")}</span>` : ""}
      <span>Days held</span><span>${tr.holding_days ?? "–"}</span>
      <span>Total P&amp;L</span><span>${gl(tr.total_pnl, smoney(tr.total_pnl))} ${tr.return_pct != null ? `(${pct(tr.return_pct, 1)})` : ""}</span></div></div>` : ""}
  </div>`;
}

function renderActivity() {
  $$("#actrange button").forEach(b => b.setAttribute("aria-pressed", b.dataset.r === actRangeSel));
  const t = filteredActivity();
  // totals for the filtered list
  const fills = t.filter(x => x.type !== "DEPOSIT");
  const bought = fills.filter(x => x.type === "BUY").reduce((a, x) => a + x.gross, 0);
  const sold = fills.filter(x => x.type !== "BUY").reduce((a, x) => a + x.gross, 0);
  const real = fills.reduce((a, x) => a + (x.realized_pnl || 0), 0);
  const fees = fills.reduce((a, x) => a + (x.fees || 0), 0);
  const dep = t.filter(x => x.type === "DEPOSIT").reduce((a, x) => a + x.amount, 0);
  $("#actstats").innerHTML = [["Orders", fills.length], ["Bought", money(bought, 0)], ["Sold", money(sold, 0)],
    ["Realized P&L", gl(real, smoney(real, 0))], ["Fees", money(fees)], ["Contributions", money(dep, 0)]]
    .map(([k, v]) => `<div><div class="k">${k}</div><div class="v num">${v}</div></div>`).join("");
  let h = "", day = null;
  const byDay = {};
  for (const x of t) { const d = x.date.slice(0, 10); (byDay[d] = byDay[d] || []).push(x); }
  for (const x of t.slice(0, 500)) {
    const d = x.date.slice(0, 10);
    if (d !== day) {
      day = d; const n = byDay[d].filter(y => y.type !== "DEPOSIT").length, r = byDay[d].reduce((a, y) => a + (y.realized_pnl || 0), 0);
      h += `<div class="aday"><span>${esc(fmtDay(d, true))}</span><span>${n} order${n === 1 ? "" : "s"}${r ? ` · realized ${smoney(r, 0)}` : ""}</span></div>`;
    }
    const tt = actTitle(x);
    h += `<div class="arow" data-act="${esc(String(x.id))}">
        <div class="when">${hasTime(x.date) ? esc(fmtTime(x.date)) : esc(fmtDay(x.date))}<div class="c">${esc(x.type === "DEPOSIT" ? "contribution" : x.check || "")}</div></div>
        ${tt.ic}
        <div style="min-width:0"><div class="t1">${tt.t1}</div><div class="t2">${tt.t2}${single() ? "" : ` · <span class="dot" style="background:${botColor(x.bot)}"></span> ${esc(x.bot)}`}${
          x.ai_verdict && !["auto", "mandatory"].includes(x.ai_verdict) ? ` · AI ${esc(x.ai_verdict)}` : x.mandatory ? " · rule exit" : ""}</div></div>
        <div class="amt num">${x.type === "DEPOSIT" ? `<span class="gain">+${money(x.amount)}</span>` : (x.type === "BUY" ? "−" : "+") + money(Math.abs(x.amount))}
          <div class="t2">${x.realized_pnl != null ? gl(x.realized_pnl, smoney(x.realized_pnl)) : "cash " + money(x.cash_after, 0)}</div></div>
        <span class="chev">▶</span></div>
      <div class="hide" id="ad-${esc(String(x.id))}"></div>`;
  }
  $("#activity").innerHTML = h || `<div class="empty">${(S.act || []).length ? "Nothing matches these filters." : "No activity yet."}</div>` +
    (t.length > 500 ? "" : "");
  if (t.length > 500) $("#activity").insertAdjacentHTML("beforeend", `<p class="note">Showing the latest 500 of ${t.length}. Narrow the filters or download the list.</p>`);
}
$("#activity").addEventListener("click", e => {
  const r = e.target.closest(".arow"); if (!r) return;
  const box = $("#ad-" + CSS.escape(r.dataset.act)); if (!box) return;
  if (box.classList.contains("hide")) {
    const x = (S.act || []).find(y => String(y.id) === r.dataset.act);
    box.innerHTML = x ? actDetail(x) : ""; box.classList.remove("hide"); r.classList.add("open");
  } else { box.classList.add("hide"); r.classList.remove("open"); }
});
$("#actrange").onclick = e => { const b = e.target.closest("button"); if (!b) return; actRangeSel = b.dataset.r; renderActivity(); };
["#acttype", "#actsleeve"].forEach(id => $(id).onchange = renderActivity);
$("#actq").oninput = () => { clearTimeout(S.actq); S.actq = setTimeout(renderActivity, 150); };
$("#actcsv").onclick = () => {
  const t = filteredActivity();
  const cols = ["date", "check", "bot", "type", "key", "bucket", "qty", "price", "gross", "fees", "amount", "realized_pnl",
                "cash_after", "position_after", "ai_verdict", "ai_confidence", "reason", "ai_reasoning"];
  const q = v => v == null ? "" : /[",\n]/.test(String(v)) ? `"${String(v).replace(/"/g, '""')}"` : String(v);
  const csv = [cols.join(","), ...t.map(x => cols.map(c => q(c === "key" && x.type === "DEPOSIT" ? "Contribution" : x[c])).join(","))].join("\n");
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([csv], {type: "text/csv"}));
  a.download = `${S.run}_activity${single() ? "_" + S.acct : ""}.csv`; a.click(); URL.revokeObjectURL(a.href);
};
function wireClamp(root) { root.querySelectorAll(".clamp").forEach(el => el.onclick = () => el.classList.toggle("clamp")); }

// ---------------------------------------------------------------- positions
function renderPositions() {
  const list = single() ? [S.acct] : bots().map(b => b.name);
  let h = "";
  for (const name of list) {
    const d = S.pos[name]; if (!d) continue;
    const b = bot(name), eq = b?.equity || 1;
    const rows = d.positions.map(p => ({...p, mult: p.kind === "option" ? 100 : 1}))
      .map(p => ({...p, cost: p.qty * p.avg_cost * p.mult, gain: p.value - p.qty * p.avg_cost * p.mult}));
    const tv = rows.reduce((s, p) => s + p.value, 0), tg = rows.reduce((s, p) => s + p.gain, 0), tc = rows.reduce((s, p) => s + p.cost, 0);
    h += `${list.length > 1 ? `<h3 style="margin:${h ? "26px" : "4px"} 0 8px;display:flex;align-items:center;gap:8px;font-size:15px"><span class="dot" style="background:${botColor(name)}"></span>${esc(name)}</h3>` : ""}
      <div class="tscroll"><table class="t stack"><thead><tr><th>Symbol</th><th class="r">Last price</th><th class="r">Total gain/loss</th>
        <th class="r">Current value</th><th class="r">% of account</th><th class="r">Quantity</th><th class="r">Avg cost</th><th class="r">Cost basis</th></tr></thead><tbody>`;
    for (const [key, label] of [["core", "Core (safe)"], ["tactical", "Tactical stocks"], ["options", "Options"]]) {
      const grp = rows.filter(p => p.bucket === key); if (!grp.length) continue;
      h += `<tr class="group"><td colspan="8">${label}</td></tr>`;
      for (const p of grp) {
        const opt = p.kind === "option", parts = p.key.split(" ");
        const sym = opt ? parts[0] : p.key, desc = opt ? `${parts[2].endsWith("C") ? "Call" : "Put"} ${parts[2].slice(0, -1)} · exp ${parts[1]}` : `Opened ${p.opened}`;
        h += `<tr><td class="first"><div class="sym">${esc(sym)}</div><div class="desc">${esc(desc)}</div></td>
          <td class="r num" data-l="Last price">${money(p.last_price)}</td>
          <td class="r num" data-l="Total gain/loss">${gl(p.gain, smoney(p.gain))}<div class="desc">${gl(p.pnl_pct, pct(p.pnl_pct))}</div></td>
          <td class="r num" data-l="Current value"><b>${money(p.value)}</b></td>
          <td class="r num" data-l="% of account">${(100 * p.value / eq).toFixed(1)}%</td>
          <td class="r num" data-l="Quantity">${fmtQty(p.qty)}${opt ? " ct" : ""}</td>
          <td class="r num" data-l="Avg cost">${money(p.avg_cost)}</td>
          <td class="r num" data-l="Cost basis">${money(p.cost)}</td></tr>`;
      }
    }
    h += `<tr class="group"><td colspan="8" style="display:revert">Cash · ${money(d.cash)}</td></tr>
      <tr><td class="first"><b>Account total</b></td><td data-l=""></td>
        <td class="r num" data-l="Total gain/loss">${gl(tg, smoney(tg))}<div class="desc">${tc ? gl(tg / tc, pct(tg / tc)) : ""}</div></td>
        <td class="r num" data-l="Current value"><b>${money(tv + d.cash)}</b></td><td class="r num" data-l="% of account">100%</td><td></td><td></td>
        <td class="r num" data-l="Cost basis">${money(tc)}</td></tr></tbody></table></div>`;
  }
  $("#positions").innerHTML = h || `<div class="empty">No positions yet.</div>`;
  $("#pos-asof").textContent = bots()[0]?.as_of ? "Prices as of " + bots()[0].as_of : "";
}

