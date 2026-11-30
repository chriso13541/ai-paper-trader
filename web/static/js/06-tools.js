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


// ---------------------------------------------------------------- watchlist + screener
let WL = null, wlTimer = null, WL_LIST = "main";
const fundTxt = f => [f.ps != null ? `P/S ${f.ps.toFixed(2)}` : null, f.current_ratio != null ? `current ratio ${f.current_ratio.toFixed(2)}` : null,
  f.debt_equity != null ? `debt/equity ${f.debt_equity.toFixed(2)}` : null, f.net_margin != null ? `net margin ${f.net_margin.toFixed(1)}%` : null,
  f.roe != null ? `ROE ${f.roe.toFixed(0)}%` : null].filter(Boolean).map(esc).join(" · ");
const fmtUsd = v => !v ? "–" : v >= 1e9 ? `$${(v / 1e9).toFixed(1)}B` : `$${Math.round(v / 1e6)}M`;
const pc1 = v => v == null ? "–" : pct(v, 1);
async function wlPost(path, body) {
  const r = await fetch(path, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body || {})});
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.detail || `failed (${r.status})`);
  return j;
}
async function renderWatchlist() {
  try { WL = await api(`/api/watchlist?list=${WL_LIST}`, 1); } catch (e) { $("#wl-active").innerHTML = `<div class="loss">${esc(String(e))}</div>`; return; }
  const isV = WL_LIST === "value";
  $("#wl-title").textContent = isV ? "Value watchlist" : "Tactical watchlist";
  $("#wl-about-value").style.display = isV ? "" : "none";
  $("#wl-about-main").style.display = isV ? "none" : "";
  $("#wl-vbots").textContent = (WL.value_bots || []).join(", ") || "ai-value (add it to bots: in config.yaml)";
  $("#wl-reset").textContent = isV ? "Clear list" : "Reset to config.yaml";
  const held = new Set(WL.held), cfgSet = new Set(WL.config_list);
  $("#wl-active").innerHTML = !WL.active.length ? `<div class="muted" style="font-size:13.5px">Empty: <b>Run screen now</b> fills it (the first screen adds up to 12 stocks at once).</div>` : `<div style="font-size:13px;margin-bottom:8px">${WL.active.length} stocks · set by <b>${esc(WL.source)}</b>${WL.applied ? " · " + esc(WL.applied.slice(0, 16).replace("T", " ")) : ""}</div>
    <div class="wl-chips">${WL.active.map(x => held.has(x)
      ? `<span class="wl-chip locked${cfgSet.has(x) ? "" : " new"}" title="the bot holds it, so it stays until sold">${esc(x)} <span class="tag">held</span></span>`
      : `<span class="wl-chip${cfgSet.has(x) ? "" : " new"}">${esc(x)}<button data-wlrm="${esc(x)}" aria-label="Remove ${esc(x)}" title="Remove ${esc(x)}">×</button></span>`).join("")}</div>
    ${WL.source !== "config.yaml" && WL.config_list.length ? `<div class="muted" style="font-size:12.5px;margin-top:8px">Highlighted = not on config.yaml's list (${esc(WL.config_list.join(", "))}).</div>` : ""}`;
  const sc = {...WL.screener, ...WL.schedule}, days = {mon: "Monday", tue: "Tuesday", wed: "Wednesday", thu: "Thursday", fri: "Friday", sat: "Saturday", sun: "Sunday"};
  $("#wl-sched").innerHTML = !sc.enabled ? "Weekly screen is off (screener.enabled: false)." :
    `Screens every ${days[String(sc.day).slice(0, 3).toLowerCase()] || sc.day} at ${esc(sc.time)} ET across ${(sc.universe || []).map(u => esc(WL.universes[u] || u)).join(" + ")}` +
    (WL.scheduled ? "" : " <b>once scheduled checks are turned on</b>") +
    (sc.auto_apply ? ", and applies its suggestions automatically." : ". Suggestions wait for your approval below.") +
    (WL.log.length ? `<details style="margin-top:8px"><summary>Change history</summary><div style="margin-top:6px">${WL.log.map(e =>
      `<div>${esc(e.at.slice(0, 16).replace("T", " "))} · ${esc(e.by)}: ${[...e.added.map(a => "+" + a), ...e.removed.map(d => "−" + d)].map(esc).join(" ") || "reset"}</div>`).join("")}</div></details>` : "");
  renderScreen();
  clearTimeout(wlTimer);
  if (WL.running) wlTimer = setTimeout(() => { if (S.toolsGroup === "watchlist" && S.tab === "tools") renderWatchlist(); }, 4000);
}
function renderScreen() {
  const el = $("#wl-screenbody"), L = WL.latest;
  $("#wl-screen").disabled = !!WL.running;
  $("#wl-screen").textContent = WL.running ? "Screening…" : "Run screen now";
  let banner = "";
  if (WL.running) {
    const tail = (WL.running.log || []).filter(x => x.trim() && !x.startsWith("$ ")).slice(-1)[0] || "starting…";
    banner = `<div style="font-size:14px;margin-bottom:12px;padding:10px 12px;border:1px solid var(--border);border-radius:8px;background:var(--surface-2)">
      <b>Screening now.</b> Downloading a year of prices for every stock takes a few minutes.
      <div class="muted num" style="font-size:13px;margin-top:4px">${esc(tail)}</div>${L ? `<div class="muted" style="font-size:12.5px;margin-top:4px">The previous screen below will be replaced.</div>` : ""}</div>`;
    if (!L) { el.innerHTML = banner; return; }
  }
  if (!L) { $("#wl-when").textContent = ""; el.innerHTML = `<div class="muted">No screen yet. <b>Run screen now</b> to rank ${WL.screener.universe.map(u => esc(WL.universes[u] || u)).join(" + ")} with the bot's entry rules.</div>`; return; }
  $("#wl-when").textContent = `${L.date.slice(0, 16).replace("T", " ")} · prices ${L.prices_as_of || "?"}`;
  const c = L.counts, cur = new Set(WL.active);
  const badge = {pending: `<span class="sbadge pending">! Waiting for approval</span>`, applied: `<span class="sbadge applied">✓ Applied</span>`,
    dismissed: `<span class="sbadge">Dismissed</span>`, "no changes": `<span class="sbadge applied">✓ No changes needed</span>`}[L.status] || "";
  const funnel = `<div class="funnel">${badge}<span><b>${c.scanned}</b> scanned</span><span class="ar">→</span><span><b>${c.with_data}</b> with prices</span>
    <span class="ar">→</span><span><b>${c.liquid}</b> liquid</span><span class="ar">→</span>${L.fundamentals ? `<span><b>${L.fundamentals.uptrends}</b> in an uptrend</span><span class="ar">→</span><span><b>${L.fundamentals.checked}</b> fundamentals checked</span><span class="ar">→</span><span><b>${c.qualified}</b> pass P/S, balance sheet and profit</span>` : `<span><b>${c.qualified}</b> pass the bot's entry rules</span>`}</div>` +
    (L.universe_failed || []).map(f => `<div class="verdict near" style="margin:-6px 0 12px"><span class="ic">!</span><span><b>Not included this time:</b> ${esc(f)}</span></div>`).join("");
  const pending = L.status === "pending";
  // after the fact, show what was really applied (unticked suggestions appear faded)
  const done = L.applied || null;
  const tick = (sym, kind) => pending ? "checked" : `disabled ${!done || (done[kind] || []).includes(sym) ? (L.status === "applied" ? "checked" : "") : ""}`;
  const addRow = a => `<label><input type="checkbox" data-wladd="${esc(a.symbol)}" ${tick(a.symbol, "adds")}>
    <span><span class="sy">${esc(a.symbol)}</span> <span class="muted">#${a.rank}</span> ${esc((a.name || "").slice(0, 38))}</span>
    <span class="dt">3m ${pc1(a.ret_3m)} · 6m ${pc1(a.ret_6m)} · RSI ${Math.round(a.rsi14)} · ${fmtUsd(a.dollar_volume)}/day${a.sector ? " · " + esc(a.sector) : ""}</span>
    ${a.fundamentals ? `<span class="dt">${fundTxt(a.fundamentals)}</span>` : ""}
    ${a.ai ? `<span class="dt ai-ok">✓ AI: ${esc(a.ai.reason)}</span>` : ""}</label>`;
  const dropRow = d => `<label><input type="checkbox" data-wldrop="${esc(d.symbol)}" ${tick(d.symbol, "drops")}>
    <span class="sy">${esc(d.symbol)}</span><span class="dt">${esc(d.why)}</span></label>`;
  const swap = (L.adds.length || L.drops.length) ? `<div class="swap">
      <div><h3>Take off (${L.drops.length})</h3>${L.drops.map(dropRow).join("") || `<div class="muted" style="font-size:13px">Nothing: the list has room.</div>`}</div>
      <div><h3>Put on (${L.adds.length})</h3>${L.adds.map(addRow).join("")}</div></div>
    ${pending ? `<div class="rs-row" style="margin-top:6px"><button class="btn primary" id="wl-apply">Apply selected</button><button class="btn" id="wl-dismiss">Dismiss</button>
      <span class="muted" style="font-size:12.5px" id="wl-balance">Untick anything you'd rather keep or skip.</span></div>` : ""}`
    : `<div style="font-size:14px">The current list is still among the strongest names; nothing to swap.</div>`;
  const ar = L.ai_review;
  const aiBox = !ar ? `<div class="muted" style="font-size:12.5px;margin-top:10px">AI review was off for this screen: picks are by the numbers only.</div>`
    : ar.error ? `<div class="verdict near" style="margin-top:12px"><span class="ic">!</span><span><b>AI review failed:</b> ${esc(ar.error)}.
        These suggestions are by the numbers only${L.held_back ? ", so they weren't applied automatically" : ""}.</span></div>`
    : `<div class="ai-sum"><div style="font-size:13.5px"><b>AI review</b> <span class="muted">· ${esc(ar.model)} on ${esc(ar.server || "?")} · ${ar.seconds}s</span>:
        read the news on the top ${ar.reviewed} new names, approved ${ar.approved}${ar.rejected.length ? `, vetoed ${ar.rejected.length}` : ""}.</div>
        ${ar.rejected.map(x => `<div class="veto"><span class="ic">✕</span><span><b>${esc(x.symbol)}</b> <span class="muted">#${x.rank}${x.name ? " · " + esc(x.name.slice(0, 32)) : ""}</span><br>${esc(x.reason)}
          ${Array.isArray(x.headlines) && x.headlines.length ? `<details><summary>headlines it saw</summary>${x.headlines.map(h => `<div class="muted">${esc((h.published || "").slice(0, 10))} · ${esc(h.title || "")}</div>`).join("")}</details>` : ""}</span></div>`).join("")}</div>`;
  const skipped = (L.sector_skipped || []).length ? `<details style="margin-top:10px"><summary>Skipped for the sector limit (${L.sector_skipped.length})</summary>
    <div style="font-size:13px;margin-top:6px">${L.sector_skipped.map(x => `<div><b>${esc(x.symbol)}</b> <span class="muted">#${x.rank}</span> · ${esc(x.why)}</div>`).join("")}</div></details>` : "";
  const ab = L.auto_budget;
  const held = L.held_back ? `<div class="verdict near" style="margin-top:10px"><span class="ic">!</span><span>${esc(L.held_back)}</span></div>` : "";
  const budget = ab ? `<div class="muted" style="font-size:12.5px;margin-top:8px">Automatic swaps in the last 7 days: ${ab.used_7d + ((L.applied && L.status === "applied" && L.applied.adds) ? L.applied.adds.length : 0)} of ${ab.limit}.</div>` : "";
  const top = `<details style="margin-top:14px"${pending ? "" : " open"}><summary>Top ${L.top.length} by risk-adjusted momentum</summary>
    <table class="t" style="margin-top:8px"><thead><tr><th>#</th><th>Stock</th><th class="r">3 months</th><th class="r">6 months</th><th class="r">RSI</th><th class="r">$ traded/day</th>${L.fundamentals ? `<th class="r">P/S</th><th class="r">Current ratio</th><th class="r">Debt/equity</th>` : ""}<th>Sector</th></tr></thead><tbody>
    ${L.top.map(r => `<tr class="${cur.has(r.symbol) ? "onlist" : ""}"><td class="num">${r.rank}</td><td><span class="sym">${esc(r.symbol)}</span> <span class="desc">${esc((r.name || "").slice(0, 32))}${cur.has(r.symbol) ? " · on the list" : ""}</span></td>
      <td class="r num">${pc1(r.ret_3m)}</td><td class="r num">${pc1(r.ret_6m)}</td><td class="r num">${Math.round(r.rsi14)}</td><td class="r num">${fmtUsd(r.dollar_volume)}</td>${L.fundamentals ? ["ps", "current_ratio", "debt_equity"].map(k => `<td class="r num">${r.fundamentals?.[k] != null ? r.fundamentals[k].toFixed(2) : "–"}</td>`).join("") : ""}<td class="desc">${esc(r.sector || "")}</td></tr>`).join("")}
    </tbody></table><div class="muted" style="font-size:12.5px;margin-top:6px">Ranked by 3-month return divided by volatility, so a steady climber outranks a lottery ticket. Every stock here passes the same rules the bot buys on: price above the 50-day average, 50-day above the 200-day, 3-month momentum above the minimum, RSI under 75, plus at least $${(WL.screener.min_price)} a share and ${fmtUsd(WL.screener.min_dollar_volume)} traded a day.</div></details>`;
  const now = `<details style="margin-top:8px"><summary>How the current list scored</summary><table class="t" style="margin-top:8px"><tbody>
    ${(L.current_rows || []).map(r => `<tr><td class="sym">${esc(r.symbol)}</td><td class="r num">${pc1(r.ret_3m)}</td>
      <td class="desc">${(L.held || []).includes(r.symbol) ? "held · " : ""}${r.rank ? `#${r.rank} of ${c.qualified}` : esc((r.why || ["no data"]).join("; "))}</td></tr>`).join("")}</tbody></table></details>`;
  el.innerHTML = banner + funnel + swap + held + budget + aiBox + skipped + top + now;
}
document.addEventListener("change", e => {
  if (!e.target.matches("[data-wladd], [data-wldrop]") || !WL) return;
  const a = $$("[data-wladd]:checked").length, d = $$("[data-wldrop]:checked").length, n = WL.active.length + a - d;
  $("#wl-balance").innerHTML = a === d ? "Untick anything you'd rather keep or skip."
    : `<b>The list will go from ${WL.active.length} to ${n} stocks</b> (${a} on, ${d} off).`;
});
document.addEventListener("click", async e => {
  const rm = e.target.closest("[data-wlrm]");
  if (rm) {
    try { await wlPost(`/api/watchlist/apply?list=${WL_LIST}`, {remove: [rm.dataset.wlrm]}); $("#wl-msg").innerHTML = `<span class="muted">Removed ${esc(rm.dataset.wlrm)}.</span>`; }
    catch (x) { $("#wl-msg").innerHTML = `<span class="loss">${esc(x.message)}</span>`; }
    return renderWatchlist();
  }
  if (e.target.id === "wl-apply") {
    const add = $$("[data-wladd]:checked").map(x => x.dataset.wladd), remove = $$("[data-wldrop]:checked").map(x => x.dataset.wldrop);
    if (!add.length && !remove.length) return;
    try { await wlPost(`/api/watchlist/apply?list=${WL_LIST}`, {add, remove}); } catch (x) { alertBox(x.message); }
    return renderWatchlist();
  }
  if (e.target.id === "wl-dismiss") { await wlPost(`/api/watchlist/dismiss?list=${WL_LIST}`); return renderWatchlist(); }
});
function alertBox(msg) { $("#wl-msg").innerHTML = `<span class="loss">${esc(msg)}</span>`; }
$("#wl-add").onclick = async () => {
  const v = $("#wl-sym").value.trim().toUpperCase(); if (!v) return;
  try { await wlPost(`/api/watchlist/apply?list=${WL_LIST}`, {add: [v]}); $("#wl-sym").value = ""; $("#wl-msg").innerHTML = `<span class="muted">Added ${esc(v)}. It's bought only if it passes the entry rules at a check.</span>`; }
  catch (x) { alertBox(x.message); }
  renderWatchlist();
};
$("#wl-sym").addEventListener("keydown", e => { if (e.key === "Enter") $("#wl-add").click(); });
$("#wl-reset").onclick = async () => {
  if (!confirm(WL_LIST === "value" ? "Clear the value list? The next screen fills it again. Stocks the bots hold keep getting managed until they're sold."
               : "Go back to config.yaml's watchlist? Stocks the bots hold keep getting managed until they're sold.")) return;
  await wlPost(`/api/watchlist/reset?list=${WL_LIST}`);
  $("#wl-msg").innerHTML = `<span class="muted">${WL_LIST === "value" ? "Value list cleared." : "Back to config.yaml's list."}</span>`; renderWatchlist();
};
$("#wl-screen").onclick = async () => {
  const r = await fetch("/api/jobs/screen", {method: "POST"});
  if (!r.ok) { const j = await r.json().catch(() => ({})); alertBox(j.detail || "couldn't start"); }
  setTimeout(renderWatchlist, 600);
};

// ---------------------------------------------------------------- schedule
let SC = null;
const scKind = {check: "Trading check", premarket: "Pre-market", screen: "Screen"};
function scWhen(iso) {
  const d = new Date(iso), now = new Date(), mins = Math.round((d - now) / 60000);
  const day = d.toDateString() === now.toDateString() ? "Today" : d.toDateString() === new Date(now.getTime() + 864e5).toDateString() ? "Tomorrow"
    : d.toLocaleDateString(undefined, {weekday: "short", month: "short", day: "numeric"});
  const rel = mins < 60 ? `in ${mins} min` : mins < 48 * 60 ? `in ${Math.floor(mins / 60)} h ${mins % 60} min` : `in ${Math.round(mins / 1440)} days`;
  return `${day} ${esc(iso.slice(11, 16))}<span class="in">${rel}</span>`;
}
async function renderSchedule(keepForm) {
  try { SC = await api("/api/schedule", 1); } catch (e) { $("#sc-next").innerHTML = `<span class="loss">${esc(String(e))}</span>`; return; }
  $("#sc-state").innerHTML = SC.enabled ? `<span class="ok-dot"></span>Scheduled checks are on` : `<span class="off-dot"></span>Scheduled checks are off: nothing runs by itself (turn on in Overview)`;
  $("#sc-next").innerHTML = SC.upcoming.map(e => `<div class="sc-ev"><span class="when">${scWhen(e.at)}</span>
      <span><span class="sc-kind ${esc(e.kind)}">${esc(scKind[e.kind] || e.kind)}</span></span>
      <span>${esc(e.label)}${e.note ? ` <span class="muted">· ${esc(e.note)}</span>` : ""}</span></div>`).join("") || `<div class="muted">Nothing scheduled.</div>`;
  $("#sc-cal").innerHTML = SC.calendar.length ? "<b>Coming up on the market calendar:</b><br>" + SC.calendar.map(esc).join("<br>") : "";
  $("#sc-src").textContent = SC.edited ? `using your edits (saved ${(SC.updated || "").slice(0, 16).replace("T", " ")})` : "using config.yaml";
  $("#sc-reset").disabled = !SC.edited;
  if (!keepForm) scFill(SC.schedule);
}
function scRow(c) {
  return `<tr><td><input type="time" step="60" value="${esc(c.time)}" data-f="time" aria-label="Check time"></td>
    <td><input type="text" value="${esc(c.label)}" data-f="label" maxlength="40" aria-label="Check name"></td>
    <td class="c"><input type="checkbox" data-f="deep" ${c.deep ? "checked" : ""} aria-label="Deep research"></td>
    <td class="c"><input type="radio" name="sc-close" data-f="close" ${c.close ? "checked" : ""} aria-label="Pre-close check"></td>
    <td class="c"><button class="btn sm" data-scrm aria-label="Remove this check" title="Remove">×</button></td></tr>`;
}
function scFill(s) {
  $("#sc-checks").innerHTML = s.checks.map(scRow).join("");
  $("#sc-pm-on").checked = s.premarket.enabled; $("#sc-pm-time").value = s.premarket.time;
  $("#sc-scr-day").innerHTML = Object.entries(SC.days).map(([k, v]) => `<option value="${k}" ${k === s.screen.day ? "selected" : ""}>${v}</option>`).join("");
  $("#sc-scr-on").checked = s.screen.enabled; $("#sc-scr-time").value = s.screen.time;
  $("#sc-win").value = s.window_minutes;
  $("#sc-msg").innerHTML = "";
}
function scRead() {
  return {
    checks: $$("#sc-checks tr").map(tr => ({time: tr.querySelector("[data-f=time]").value, label: tr.querySelector("[data-f=label]").value,
      deep: tr.querySelector("[data-f=deep]").checked, close: tr.querySelector("[data-f=close]").checked})),
    premarket: {enabled: $("#sc-pm-on").checked, time: $("#sc-pm-time").value},
    screen: {enabled: $("#sc-scr-on").checked, day: $("#sc-scr-day").value, time: $("#sc-scr-time").value},
    window_minutes: +$("#sc-win").value,
  };
}
$("#sc-addcheck").onclick = () => {
  const rows = scRead().checks, last = rows.filter(r => !r.close).map(r => r.time).sort().pop() || "10:00";
  const [h, m] = last.split(":").map(Number), t = `${String(Math.min(h + 1, 15)).padStart(2, "0")}:${String(m).padStart(2, "0")}`;
  const closeRow = $$("#sc-checks tr").find(tr => tr.querySelector("[data-f=close]").checked);
  closeRow ? closeRow.insertAdjacentHTML("beforebegin", scRow({time: t, label: "", deep: false, close: false}))
           : $("#sc-checks").insertAdjacentHTML("beforeend", scRow({time: t, label: "", deep: false, close: false}));
};
document.addEventListener("click", e => { const b = e.target.closest("[data-scrm]"); if (b) b.closest("tr").remove(); });
$("#sc-save").onclick = async () => {
  const msg = $("#sc-msg"), btn = $("#sc-save"); btn.disabled = true;
  try {
    const r = await fetch("/api/schedule", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(scRead())});
    const j = await r.json().catch(() => ({}));
    if (!r.ok) {
      const errs = j.detail?.errors || [j.detail || `failed (${r.status})`];
      msg.innerHTML = `<div class="verdict near"><span class="ic">!</span><span><b>Not saved.</b><br>${errs.map(esc).join("<br>")}</span></div>`;
      return;
    }
    msg.innerHTML = `<span class="gain">✓ Saved. The scheduler picks it up within a minute; no restart needed.</span>`;
    await renderSchedule(false); msg.innerHTML = `<span class="gain">✓ Saved. The scheduler picks it up within a minute; no restart needed.</span>`;
    pollStatus();
  } finally { btn.disabled = false; }
};
$("#sc-undo").onclick = () => SC && scFill(SC.schedule);
$("#sc-reset").onclick = async () => {
  if (!confirm("Go back to the schedule in config.yaml?")) return;
  await fetch("/api/schedule", {method: "DELETE"}); await renderSchedule(false);
  $("#sc-msg").innerHTML = `<span class="muted">Back to config.yaml's schedule.</span>`; pollStatus();
};

$("#wl-lists").onclick = e => {
  const b = e.target.closest("button[data-list]"); if (!b || b.dataset.list === WL_LIST) return;
  WL_LIST = b.dataset.list;
  $$("#wl-lists button").forEach(x => x.setAttribute("aria-pressed", x === b));
  $("#wl-msg").innerHTML = ""; $("#wl-screenbody").innerHTML = ""; renderWatchlist();
};
