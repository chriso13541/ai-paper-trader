// ===================================================================== tools
let MODELS = null;
document.addEventListener("change", e => { if (e.target.name === "use_ai" && e.target.form?.id === "btform") $("#btmodel").disabled = $("#btcompute").disabled = !e.target.checked; });
const modelLabel = m => `${m.name} · ${m.size_gb} GB${m.params ? " · " + m.params : ""}` +
  (m.capabilities.length && !m.capabilities.includes("tools") ? " · no tool calling" : "") +
  (m.size_gb > (MODELS?.budget_gb || 11) ? " · ⚠ too big for 16 GB" : "");
async function loadModels() {
  MODELS = await api("/api/models").catch(() => ({ollama: false, models: [], default: S.cfg?.model, live: null, budget_gb: 11}));
  const opts = (sel, first) => modelOptions(MODELS.models, sel, first);
  const eff = MODELS.live || MODELS.default;
  await loadCompute();
  $("#fwdmodel").innerHTML = opts(null, `Same as the live account (${eff})`);
  $("#livemodel").innerHTML = opts(MODELS.live, `Config default (${MODELS.default})`);
  $("#modelnow").textContent = `Live account: ${eff}${MODELS.live ? "" : " (config default)"} on ${MODELS.server || "?"}`;
  const missing = MODELS.ollama && !MODELS.models.some(m => m.name === eff);
  $("#modelwarn").innerHTML = !MODELS.ollama ? `The active compute server <b>${esc(MODELS.server || "")}</b> isn't reachable, so this list is empty.`
    : missing ? `⚠ <b>${esc(eff)}</b> isn't installed on <b>${esc(MODELS.server)}</b>. Pick another model, or run <code>ollama pull ${esc(eff)}</code> on that machine.` : "";
  $("#modeltable").innerHTML = MODELS.models.length ? `<table class="t stack"><thead><tr><th>Model</th><th class="r">Size</th><th>Params</th><th>Quant</th><th>Capabilities</th><th>Updated</th></tr></thead><tbody>` +
    MODELS.models.map(m => `<tr><td class="first"><b>${esc(m.name)}</b>${m.name === MODELS.default ? ' <span class="pill">config default</span>' : ""}${m.name === MODELS.live ? ' <span class="pill approve">live</span>' : ""}</td>
      <td class="r num" data-l="Size">${m.size_gb} GB${m.size_gb > MODELS.budget_gb ? " ⚠" : ""}</td><td data-l="Params">${esc(m.params || "")}</td>
      <td data-l="Quant">${esc(m.quant || "")}</td><td data-l="Capabilities">${esc(m.capabilities.join(", "))}</td><td data-l="Updated">${esc(m.modified)}</td></tr>`).join("") +
    "</tbody></table>" : `<div class="empty">No models found.</div>`;
}
function fillReplayRuns() {
  const rs = (S.runs || []).filter(r => r.prompts > 0);
  $("#replayrun").innerHTML = rs.length ? rs.map(r => `<option value="${esc(r.name)}">${esc(r.name)}${r.model ? " · " + esc(r.model) : ""} (${r.prompts} reviews)</option>`).join("")
    : `<option value="">No runs with saved prompts yet</option>`;
}
async function loadReplays() {
  const rs = await api("/api/replays").catch(() => []);
  const pc = v => v == null ? "–" : Math.round(v * 100) + "%";
  const vt = o => Object.entries(o || {}).map(([k, n]) => `${n} ${k}`).join(", ");
  $("#replaytable").innerHTML = rs.length ? `<table class="t stack"><thead><tr><th>Original → replay</th><th class="r">Proposals</th><th>Verdicts</th><th class="r">Same verdict</th><th class="r">Right after 20 days</th><th></th></tr></thead><tbody>` +
    rs.map(r => `<tr><td class="first"><b>${esc(r.original_model)}</b> → <b>${esc(r.replay_model)}</b><div class="muted" style="font-size:12px">${esc(r.file)}</div></td>
      <td class="r num" data-l="Proposals">${r.proposals}</td>
      <td data-l="Verdicts">${esc(vt(r.original_verdicts))}<br>${esc(vt(r.replay_verdicts))}</td>
      <td class="r num" data-l="Same verdict">${pc(r.agreement)}</td>
      <td class="r num" data-l="Right after 20 days">${pc(r.original_hit_rate)} → ${pc(r.replay_hit_rate)}</td>
      <td data-l=""><a class="btn" href="/api/replays/${encodeURIComponent(r.file)}">CSV</a></td></tr>`).join("") + "</tbody></table>"
    : `<div class="empty">No replays yet.</div>`;
}
$("#replayform").onsubmit = async e => {
  e.preventDefault(); const f = e.target;
  if (!f.run.value || !f.model.value) { $("#replaymsg").textContent = "Pick a run and a model."; return; }
  $("#replaymsg").textContent = "Starting…";
  const r = await fetch("/api/replay", {method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({run: f.run.value, model: f.model.value, compute: f.compute.value || null, limit: Number(f.limit.value) || null})});
  const j = await r.json();
  $("#replaymsg").textContent = r.ok ? "Started. Progress is shown under Running now; results appear below when it finishes."
    : `Error: ${j.detail?.[0]?.msg || j.detail}`;
  pollStatus();
};
function modelOptions(models, sel, first) {
  const chat = (models || []).filter(m => m.chat);
  return (first ? `<option value="">${esc(first)}</option>` : "") +
    chat.map(m => `<option value="${esc(m.name)}"${m.name === sel ? " selected" : ""}>${esc(modelLabel(m))}</option>`).join("") +
    (sel && !chat.some(m => m.name === sel) ? `<option value="${esc(sel)}" selected>${esc(sel)} (not on this server)</option>` : "");
}
// model list for a form's chosen compute server (backtest + replay forms)
async function fillServerModels(sel) {
  const target = $(sel.dataset.models), keep = target.value;
  const req = target.dataset.req = String(Number(target.dataset.req || 0) + 1);
  const r = await api(`/api/models?server=${encodeURIComponent(sel.value)}`).catch(() => ({models: [], ollama: false}));
  if (target.dataset.req !== req) return;   // a newer request for this list won
  const want = keep || (target.id === "btmodel" ? (MODELS?.live || MODELS?.default) : null);
  target.innerHTML = r.ollama ? modelOptions(r.models, want, target.id === "replaymodel" ? "Pick a model…" : null)
    : `<option value="">${esc(sel.value)} is offline</option>`;
  if (target.id === "btmodel") $("#modelname").textContent = r.ollama
    ? "The AI bot is reviewed by this model on this server. Each review takes a while, so backtests with AI are slower."
    : `${sel.value} isn't reachable right now. Pick another compute server, or wake that machine.`;
}
document.addEventListener("change", e => { if (e.target.classList?.contains("computepick")) fillServerModels(e.target); });
let COMPUTE = null;
async function loadCompute() {
  COMPUTE = await api("/api/compute").catch(() => null);
  if (!COMPUTE) { $("#computetable").innerHTML = `<div class="empty">Couldn't load compute servers.</div>`; return; }
  $("#computefallback").checked = COMPUTE.fallback;
  $("#hostkey").innerHTML = `This trading host's key: <code>${esc(COMPUTE.host_fingerprint)}</code> (nodes show it under <code>python computenode info</code>)`;
  const loaded = s => s.loaded.length ? s.loaded.map(m => `${esc(m.name)} (${m.vram_gb} GB)`).join(", ") : "none";
  const hw = s => (s.system?.gpus || []).map(g => esc(g.name) + (g.vram_total_gb ? ` ${g.vram_total_gb} GB` : g.unified_memory_gb ? ` ${g.unified_memory_gb} GB` : "")).join(", ");
  const sec = s => s.kind === "node" ? `<span title="${esc(s.fingerprint)}">🔒 ${esc((s.fingerprint || "unpaired").slice(0, 19))}…</span>` : `<span style="color:var(--loss)">⚠ plain Ollama, no auth</span>`;
  $("#computetable").innerHTML = !COMPUTE.servers.length
    ? `<div class="empty">No compute servers yet. On a machine with Ollama run <code>python computenode serve</code>, then add it below.</div>`
    : `<table class="t stack"><thead><tr><th>Server</th><th>Status</th><th class="r">Models</th><th>Loaded now</th><th></th></tr></thead><tbody>` +
    COMPUTE.servers.map(s => `<tr><td class="first"><b>${esc(s.name)}</b>${s.name === COMPUTE.active ? ' <span class="pill approve">active</span>' : ""}
        <div class="muted" style="font-size:12px">${esc(s.url)}${s.note ? " · " + esc(s.note) : ""}${hw(s) ? " · " + hw(s) : ""}</div>
        <div class="muted" style="font-size:12px">${sec(s)}${s.source === "config" ? " · from config.yaml" : ""}</div></td>
      <td data-l="Status">${s.key_changed
          ? `<span style="display:inline-flex;gap:6px;align-items:center;color:var(--loss)"><span class="bad-dot"></span><b>Key changed</b></span>
             <div style="font-size:12px">Pinned <code>${esc(s.fingerprint)}</code><br>Node now <code>${esc(s.new_fingerprint)}</code><br>
             Approve only if you reinstalled that node. Compare with <code>python computenode info</code> there.</div>`
          : `<span style="display:inline-flex;gap:6px;align-items:center"><span class="${s.reachable ? "ok-dot" : "bad-dot"}"></span>${s.reachable ? `Online · ${s.latency_ms} ms` : "Offline"}</span>
             <div class="muted" style="font-size:12px">${s.reachable ? "Ollama " + esc(s.version || "") : esc(s.error || "")}</div>`}</td>
      <td class="r num" data-l="Models">${s.reachable ? s.models : "–"}</td>
      <td data-l="Loaded now">${s.reachable ? loaded(s) : "–"}</td>
      <td data-l=""><div class="srv-actions">
        ${s.key_changed ? `<button class="btn primary" data-srvtrust="${esc(s.name)}" data-fp="${esc(s.new_fingerprint)}">Trust new key</button>` : ""}
        ${s.name !== COMPUTE.active && !s.key_changed ? `<button class="btn" data-srvuse="${esc(s.name)}">Make active</button>` : ""}
        ${s.source === "dashboard" ? `<button class="btn" data-srvdel="${esc(s.name)}" data-confirm="Remove ${esc(s.name)}? The node is told to forget this host too.">Delete</button>` : ""}</div></td></tr>`).join("") +
    "</tbody></table>";
  $("#computeprefer").innerHTML = Object.entries(COMPUTE.tasks || {}).map(([t, label]) =>
    `<label>${esc(label)}<select class="run" data-prefer="${esc(t)}" style="max-width:none;width:100%">
      <option value="">Active server${COMPUTE.active ? " (" + esc(COMPUTE.active) + ")" : ""}</option>
      ${COMPUTE.servers.map(s => `<option value="${esc(s.name)}"${COMPUTE.prefer?.[t] === s.name ? " selected" : ""}>${esc(s.name)}${s.reachable ? "" : " · offline"}</option>`).join("")}</select></label>`).join("");
  for (const sel of document.querySelectorAll(".computepick")) {
    const keep = sel.value || COMPUTE.active;
    sel.innerHTML = COMPUTE.servers.map(s => `<option value="${esc(s.name)}"${s.name === keep ? " selected" : ""}>${esc(s.name)}${s.name === COMPUTE.active ? " (active)" : ""}${s.reachable ? "" : " · offline"}</option>`).join("");
    fillServerModels(sel);
  }
}
document.addEventListener("click", async e => {
  const use = e.target.closest("[data-srvuse]"), del = e.target.closest("[data-srvdel]"), tr = e.target.closest("[data-srvtrust]");
  if (tr) {
    if (!confirm(`Trust ${tr.dataset.srvtrust}'s NEW key?\n\n${tr.dataset.fp}\n\nOnly do this if you reinstalled that node and \`python computenode info\` there shows exactly this fingerprint.`)) return;
    const r = await fetch("/api/compute/trust", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({name: tr.dataset.srvtrust, fingerprint: tr.dataset.fp})});
    const j = await r.json();
    $("#computemsg").innerHTML = r.ok ? `Now trusting <b>${esc(j.name)}</b>'s new key <code>${esc(j.new)}</code>.` : `Error: ${esc(j.detail)}`;
    loadCompute(); return;
  }
  if (!use && !del) return;
  if (del && !confirm(del.dataset.confirm)) return;
  const r = use ? await fetch("/api/compute/active", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({name: use.dataset.srvuse})})
                : await fetch(`/api/compute/servers/${encodeURIComponent(del.dataset.srvdel)}`, {method: "DELETE"});
  const j = await r.json();
  $("#computemsg").innerHTML = !r.ok ? `Error: ${esc(j.detail)}` : use
    ? `Live checks now use <b>${esc(j.active)}</b>.` + (j.live_model_installed ? "" : ` ⚠ The live model <b>${esc(j.live_model)}</b> isn't installed there: pick another one under AI model, or run <code>ollama pull ${esc(j.live_model)}</code> on it.`)
    : `Removed ${esc(j.removed)}.` + (j.node_forgot_us ? " The node forgot this host too." : " (The node was offline, so it still lists this host: run <code>python computenode trust remove</code> there if you like.)");
  await loadModels(); pollStatus();
});
$("#computerefresh").onclick = () => loadCompute();
document.addEventListener("change", async e => {
  const sel = e.target.closest("[data-prefer]"); if (!sel) return;
  const r = await fetch("/api/compute/prefer", {method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({task: sel.dataset.prefer, name: sel.value || null})});
  const j = await r.json();
  $("#computemsg").textContent = r.ok ? `${sel.closest("label").firstChild.textContent.trim()}: ${j.name || "active server"}.` : `Error: ${j.detail}`;
});
$("#computefallback").onchange = async e => {
  await fetch("/api/compute/fallback", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({on: e.target.checked})});
  $("#computemsg").textContent = `Fallback ${e.target.checked ? "on" : "off"}.`;
};
$("#computeform").onsubmit = async e => {
  e.preventDefault(); const f = e.target;
  $("#computemsg").textContent = "Contacting and pairing…";
  const r = await fetch("/api/compute/servers", {method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({name: f.name.value.trim(), url: f.url.value.trim(), note: f.note.value.trim()})});
  const j = await r.json();
  if (!r.ok) { $("#computemsg").textContent = `Error: ${j.detail?.[0]?.msg || j.detail}`; return; }
  $("#computemsg").innerHTML = j.kind === "node"
    ? `Paired with <b>${esc(j.node_name || j.name)}</b> and pinned its key <code>${esc(j.fingerprint)}</code>. Check it matches <code>python computenode info</code> on that machine.`
      + (j.status?.reachable ? ` ${j.status.models} models available.` : ` (Ollama there isn't answering yet.)`)
    : `Added <b>${esc(j.name)}</b> as a plain Ollama server. ⚠ ${esc(j.warning || "")}`;
  f.reset(); loadCompute();
};
$("#modelform").onsubmit = async e => {
  e.preventDefault();
  const r = await fetch("/api/live/model", {method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({model: e.target.model.value || null})});
  const j = await r.json();
  $("#modelmsg").textContent = r.ok ? `Saved. The live account now uses ${j.effective} from the next check.` : `Error: ${j.detail}`;
  await loadModels(); pollStatus();
};

async function loadControls() {
  const cfg = S.cfg = await api("/api/config");
  const inputs = vals => cfg.bots.map(b => `<label>${esc(b.name)} starting cash<input type="number" inputmode="decimal" min="500" step="100" name="cash_${esc(b.name)}" value="${vals[b.name] ?? b.starting_cash}"></label>`).join("");
  $("#btcash").innerHTML = inputs({});
  const f = $("#btform"); f.start.value = cfg.backtest.start; f.end.value = cfg.backtest.end;
  const t = cfg.tactical || {buffer: 0, confirm: 1, cooldown: 0};
  $("#btexits").innerHTML = `<option value="current">Current: sell ${t.buffer ? `${Math.round(t.buffer * 100)}% below` : "below"} the 50-day avg` +
    `${t.confirm > 1 ? ` for ${t.confirm} closes` : ""}${t.cooldown ? `, ${t.cooldown}-day re-entry cool-down` : ""}</option>` +
    `<option value="classic">Classic: sell on the first close below the 50-day avg, no cool-down</option>`;
  f.exit_rules.value = cfg.backtest.exit_rules || "current";
  f.options.checked = cfg.backtest.options !== false;
  const ai = cfg.ai || {};
  $("#aisettings").textContent = `Trade reviews: temperature ${ai.temperature ?? "default"}${ai.seed != null ? `, seed ${ai.seed}` : ""}` +
    `${ai.min_confidence ? `, approvals under ${ai.min_confidence} confidence count as rejects` : ", no minimum confidence"}` +
    `${ai.log_prompts === false ? ", prompts not saved" : ", every prompt saved"}. Change these under ai: in config.yaml.` +
    (cfg.options && !cfg.options.enabled ? " Options are turned off." : cfg.options?.min_account ? ` Options only above $${cfg.options.min_account.toLocaleString()}.` : "");
  await loadModels();
  const live = {}; try { (await api("/api/run/live/summary")).bots.forEach(b => live[b.name] = b.starting_cash); } catch (e) {}
  $("#livecash").innerHTML = inputs(live);
  const dflt = Object.values(cfg.contributions || {})[0] || {amount: 0, frequency: "monthly", day: 1};
  for (const f of [$("#btform"), $("#liveform")]) { f.c_amount.value = dflt.amount; f.c_frequency.value = dflt.frequency; f.c_day.value = dflt.day; syncDay(f); }
  // the backtest form remembers what you used last time
  try {
    const last = JSON.parse(store("btform") || "null");
    if (last) { const b = $("#btform");
      for (const [k, v] of Object.entries(last)) { const el = b.elements[k]; if (!el) continue;
        if (el.tagName === "SELECT" && ![...el.options].some(o => o.value === v)) { if (k !== "model") continue; el.insertAdjacentHTML("beforeend", `<option value="${esc(v)}">${esc(v)}</option>`); }
        el.type === "checkbox" ? el.checked = v : el.value = v; }
      syncDay(b); fillServerModels($("#btcompute")); }
  } catch (e) {}
  await loadLiveContribution();
  loadReplays();
  $("#fwdcash").innerHTML = cfg.bots.map(b => `<label><span style="display:flex;gap:6px;align-items:center;color:var(--text)"><input type="checkbox" name="use_${esc(b.name)}" checked> ${esc(b.name)}</span>
    <input type="number" inputmode="decimal" min="500" step="100" name="cash_${esc(b.name)}" value="${b.starting_cash}"></label>`).join("");
  const fe = $("#fwdform").end; const d = new Date(); d.setDate(d.getDate() + 30); fe.value = d.toISOString().slice(0, 10);
  $("#fwdform").addEventListener("change", () => syncDay($("#fwdform")));
  syncDay($("#fwdform"));
  loadForwards();
  pollStatus();
}
async function loadForwards() {
  const fw = await api("/api/forward").catch(() => []);
  $("#fwdlist").innerHTML = fw.map(f => {
    const act = f.status === "active";
    return `<div class="fwd"><div class="top"><b>${esc(f.name)}</b>
        <span class="state ${act ? "running" : "done"}">${act ? "active" : "finished"}</span>
        <button class="btn" style="padding:4px 10px;font-size:13px" data-view="${esc(f.run)}">View</button>
        ${act ? `<button class="btn danger" style="padding:4px 10px;font-size:13px" data-fwdstop="${esc(f.name)}">End now</button>` : ""}</div>
      <div class="muted" style="font-size:13px">${esc(f.start || "starts at the next check")} → ${esc(f.end_date)}${act ? ` · ${tradingDaysLeft(f.end_date)} trading days left` : ""}
        · contributions: ${esc(contribLabel(Object.values(f.contributions || {})[0]))}</div>
      ${(f.bots_summary || []).map(b => `<div class="r"><span><span class="dot" style="background:${botColor(b.name)}"></span> ${esc(b.name)} <span class="muted">from ${money(b.starting_cash, 0)}</span></span>
        <span class="num"><b>${money(b.equity)}</b> ${gl(b.gain ?? 0, pct(b.total_return))}</span></div>`).join("")}
      ${f.benchmark_return != null ? `<div class="muted" style="font-size:12.5px">SPY over the same period: ${pct(f.benchmark_return)}</div>` : ""}</div>`;
  }).join("") || `<div class="muted" style="font-size:14px;margin-bottom:10px">No forward tests yet.</div>`;
}
document.addEventListener("click", async e => {
  const b = e.target.closest("[data-fwdstop]"); if (!b) return;
  if (!confirm(`End forward test "${b.dataset.fwdstop}" now? Its results are kept.`)) return;
  await fetch(`/api/forward/${encodeURIComponent(b.dataset.fwdstop)}/stop`, {method: "POST"}); loadForwards(); loadRuns();
});
$("#fwdform").onsubmit = async e => {
  e.preventDefault(); const f = e.target;
  const bots = S.cfg.bots.filter(b => f["use_" + b.name].checked).map(b => b.name);
  if (!bots.length) { $("#fwdmsg").textContent = "Pick at least one bot."; return; }
  const r = await fetch("/api/forward", {method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({name: f.name.value.trim(), end: f.end.value, cash: cashFrom(f), bots, contribution: contribFrom(f),
                          model: f.model.value || null})});
  const j = await r.json();
  $("#fwdmsg").textContent = r.ok ? `Created "${j.name}". It starts trading at the next live check.` : `Error: ${typeof j.detail === "string" ? j.detail : JSON.stringify(j.detail)}`;
  if (r.ok) { f.reset(); syncDay(f); loadForwards(); loadRuns(); }
};

const cashFrom = f => Object.fromEntries(S.cfg.bots.map(b => [b.name, Number(f["cash_" + b.name].value)]));
const contribFrom = (f, p = "c_") => ({amount: Number(f[p + "amount"].value) || 0, frequency: f[p + "frequency"].value, day: Number(f[p + "day"].value) || 1});
async function loadLiveContribution() {
  try {
    const c = await api("/api/live/contribution"), first = Object.values(c)[0];
    const f = $("#contribform"); f.amount.value = first.amount; f.frequency.value = first.frequency; f.day.value = first.day; syncDay(f);
    $("#contribnow").textContent = "Live account: " + contribLabel(first);
  } catch (e) {}
}
function syncDay(f) { const p = f.amount ? "" : "c_"; const d = f[p + "day"]?.closest("label"); if (d) d.style.display = f[p + "frequency"].value === "monthly" ? "" : "none"; }
["#contribform", "#btform", "#liveform"].forEach(id => { const f = $(id); f.addEventListener("change", () => syncDay(f)); });
$("#contribform").onsubmit = async e => {
  e.preventDefault();
  const r = await fetch("/api/live/contribution", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(contribFrom(e.target, ""))});
  const j = await r.json();
  $("#contribmsg").textContent = r.ok ? `Saved: ${contribLabel(Object.values(j)[0])} per bot. It takes effect at the next live check.` : `Error: ${JSON.stringify(j.detail)}`;
  loadLiveContribution(); if (S.run === "live") loadRun();
};
$("#btform").onsubmit = async e => {
  e.preventDefault(); const f = e.target, cash = cashFrom(f);
  store("btform", JSON.stringify(Object.fromEntries([...f.elements].filter(x => x.name && x.name !== "name")
    .map(x => [x.name, x.type === "checkbox" ? x.checked : x.value]))));
  if (!f.use_ai.checked) S.cfg.bots.filter(b => b.use_ai).forEach(b => delete cash[b.name]);
  $("#btmsg").textContent = "Starting…";
  const r = await fetch("/api/backtest", {method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({start: f.start.value, end: f.end.value, cash, use_ai: f.use_ai.checked, name: f.name.value.trim() || null,
                          model: f.use_ai.checked ? (f.model.value || null) : null,
                          options: f.options.checked, exit_rules: f.exit_rules.value,
                          compute: f.use_ai.checked ? (f.compute.value || null) : null,
                          contribution: contribFrom(f)})});
  const j = await r.json();
  $("#btmsg").textContent = r.ok ? `Started ${j.name}. Its progress is in Backtest runs.` : `Error: ${j.detail?.[0]?.msg || j.detail}`;
  await pollStatus(); setTimeout(async () => { await loadRuns(); renderBacktests(); }, 4000);
};
$("#liveform").onsubmit = async e => {
  e.preventDefault(); const f = e.target;
  const r = await fetch("/api/live/reset", {method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({cash: cashFrom(f), confirm: f.confirm.value.trim().toUpperCase(), contribution: contribFrom(f)})});
  const j = await r.json();
  if (!r.ok) { $("#livemsg").textContent = `Error: ${j.detail}`; return; }
  f.confirm.value = "";
  $("#livemsg").textContent = `Reset: ${Object.entries(j.cash).map(([k, v]) => `${k} ${money(v, 0)}`).join(", ")}${j.archived ? ` · old run saved as ${j.archived}` : ""}.`;
  store("run", "live"); loadRuns();
};
$("#export").onclick = () => { if (S.run) location.href = `/api/run/${encodeURIComponent(S.run)}/export`; };
// ---------------------------------------------------------------- always-visible live balances
let liveSum = null, liveFetched = 0;
async function renderLiveStrip() {
  const el = $("#livestrip");
  if (S.run === "live" || !S.runs.some(r => r.name === "live")) { el.classList.add("hide"); return; }
  if (Date.now() - liveFetched > 30000) {
    try { liveSum = await api("/api/run/live/summary", 1); liveFetched = Date.now(); } catch (e) { return; }
  }
  if (!liveSum) return;
  el.classList.remove("hide");
  el.innerHTML = `<div class="t"><span>Live accounts</span><button class="btn" style="padding:3px 10px;font-size:12.5px" data-view="live">View</button></div>` +
    liveSum.bots.map(b => `<div class="r"><span><span class="dot" style="background:${botColor(b.name)}"></span> ${esc(b.name)}</span>
      <span class="num"><b>${money(b.equity)}</b> ${gl(b.gain ?? 0, pct(b.total_return))}</span></div>`).join("") +
    `<div class="muted" style="font-size:12px">${liveSum.bots[0]?.as_of ? "as of " + esc(liveSum.bots[0].as_of) + " ET" : "waiting for the first check"} · only resets when you reset it</div>`;
}

