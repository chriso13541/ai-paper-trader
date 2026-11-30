// ---------------------------------------------------------------- running now + commands
const ago = s => s < 60 ? `${s}s` : s < 3600 ? `${Math.floor(s / 60)}m ${s % 60}s` : `${Math.floor(s / 3600)}h ${Math.floor(s % 3600 / 60)}m`;
let lastRunning = new Set();
async function pollStatus() {
  let st, jobs;
  try { [st, jobs] = await Promise.all([api("/api/status", 1), api("/api/jobs", 1)]); }
  catch (e) { clearTimeout(S.jobTimer); S.jobTimer = setTimeout(pollStatus, 8000); return; }
  S.status = st; S.jobs = jobs;
  renderLiveStrip();
  const running = jobs.filter(j => j.running);
  const btRunning = st.backtests.filter(b => b.running && !running.some(j => j.run === b.name));   // started from the terminal
  const n = running.length + btRunning.length;
  $("#runpill").classList.toggle("hide", n === 0);
  $("#runcount").innerHTML = `${n}<span class="long"> running</span>`;
  renderStatus(st, running, btRunning, jobs.filter(j => !j.running).slice(0, 8));
  renderResearchRefresh();
  // a job just finished: refresh the run list so new previews/backtests appear
  const now = new Set(running.map(j => j.id));
  if ([...lastRunning].some(id => !now.has(id))) { const cur = S.run; await loadRuns(); loadReplays(); if (cur && S.runs.some(r => r.name === cur)) { S.run = cur; $("#run").value = cur; } }
  lastRunning = now;
  clearTimeout(S.jobTimer);
  S.jobTimer = setTimeout(pollStatus, n || S.tab === "tools" ? 3000 : 30000);
}

function renderStatus(st, running, btRunning, finished) {
  const sch = st.schedule, up = (sch.upcoming || [])[0], nx = up || sch.next_check;
  const nextTxt = nx ? new Date(nx.at).toLocaleString(undefined, {weekday: "short", hour: "numeric", minute: "2-digit"}) : "–";
  const on = sch.loaded, svc = sch.mode === "service";
  const times = (sch.check_times || []).join(" / ") || "scheduled";
  const schedNote = svc ? (sch.enabled && !sch.service_running ? "⚠ Turned on, but the scheduler service isn't running. Start it (see install-services)."
      : !sch.service_running ? "The scheduler service isn't running yet: python -m trader install-services" : `Runs the ${times} ET checks automatically`)
    : sch.supported ? `Runs the ${times} ET checks automatically` : "Not available here";
  const cp = st.compute || {};
  const aiLine = st.ollama ? (cp.has_model ? `Ready on <b>${esc(cp.name)}</b>` : `<b>${esc(cp.name)}</b> ${cp.reachable ? "doesn't have this model" : "is offline"}: using <b>${esc(cp.fallback_to || "?")}</b> (fallback)`)
    : !cp.name ? `No compute servers yet: add one below. Until then the AI bot skips new trades.`
    : `<b>${esc(cp.name)}</b> is offline${cp.reachable ? " or doesn't have this model" : ""}. The AI bot will skip new trades; exits still run.`;
  $("#statusrow").innerHTML = `
    <div class="stat"><span class="k">Scheduled live checks</span>
      <span class="v"><span class="${on ? "ok-dot" : svc && sch.enabled ? "bad-dot" : "off-dot"}"></span>${on ? "On" : svc ? (sch.enabled ? "On, service not running" : "Off") : sch.installed ? "Installed, not loaded" : "Off"}</span>
      <span class="s">${on ? `Next: ${esc(nextTxt)} · ${esc(nx?.label || "")} <a href="#" data-goto-schedule>schedule</a>` : schedNote}</span>
      ${sch.supported ? (on || (svc && sch.enabled) ? `<button class="btn" data-job="schedule_off" data-confirm="Turn off the scheduled live checks?">Turn off</button>`
                            : `<button class="btn primary" data-job="schedule_on">Turn on</button>`) : ""}
      <code style="font-size:11.5px">python -m trader ${on || (svc && sch.enabled) ? "uninstall-schedule" : svc ? "install-schedule" : "install-schedule --activate"}</code></div>
    <div class="stat"><span class="k">Last live check</span>
      <span class="v">${st.last_live_check ? esc(st.last_live_check) + " ET" : "None yet"}</span>
      <span class="s">${st.last_live_check ? "Snapshot time of the latest check" : "The first check runs at the next scheduled time"}</span></div>
    <div class="stat"><span class="k">AI model</span>
      <span class="v"><span class="${st.ollama ? "ok-dot" : "bad-dot"}"></span>${esc(st.model)}</span>
      <span class="s" style="margin-top:-2px">live account · from ${esc(st.model_source || "config.yaml")}</span>
      <span class="s">${aiLine}</span></div>`;
  $("#statusasof").textContent = "updated " + new Date().toLocaleTimeString(undefined, {hour: "numeric", minute: "2-digit", second: "2-digit"});

  const btProg = name => st.backtests.find(b => b.name === name)?.progress;
  const progBar = p => p ? `<div class="prog"><div style="width:${(100 * p.done / p.total).toFixed(1)}%"></div></div>
      <div class="meta">${p.done} / ${p.total} trading days · simulating ${esc(p.date)} · ${(100 * p.done / p.total).toFixed(0)}%</div>` : "";
  const jobHTML = (j, live) => `<div class="job"><div class="top"><span class="nm">${esc(j.label)}</span>
      <span class="state ${j.state}">${j.state}</span>
      ${live ? `<button class="btn" style="padding:4px 10px;font-size:13px" data-stop="${esc(j.id)}">Stop</button>` : ""}
      ${j.run && S.runs.some(r => r.name === j.run) ? `<button class="btn" style="padding:4px 10px;font-size:13px" data-view="${esc(j.run)}">View results</button>` : ""}
      ${j.run && !live && j.state !== "failed" && S.runs.some(r => r.name === j.run) ? `<a class="btn" style="padding:4px 10px;font-size:13px;text-decoration:none" href="/api/run/${encodeURIComponent(j.run)}/csv/trades">⬇ Trades CSV</a>` : ""}</div>
    <div class="meta"><code>${esc(j.command)}</code> · ${live ? "running for" : "took"} ${ago(j.elapsed_s)}</div>
    ${j.kind === "backtest" && live ? progBar(btProg(j.run)) : ""}
    <div class="term mini" data-autobottom>${j.log.length ? logHTML(j.log, {mini: true}) : '<div class="ln"><span class="no"></span><span class="tx muted">waiting for output…</span></div>'}</div>
    <div style="margin-top:8px"><button class="btn sm" data-log="${esc(j.id)}" data-title="${esc(j.label)}">Open full log</button></div></div>`;
  $("#runningjobs").innerHTML = running.map(j => jobHTML(j, true)).join("") +
    btRunning.map(b => `<div class="job"><div class="top"><span class="nm">Backtest ${esc(b.start)} → ${esc(b.end)}</span>
      <span class="state running">running</span><button class="btn" style="padding:4px 10px;font-size:13px" data-view="${esc(b.name)}">View results</button></div>
      <div class="meta">Started from the terminal · ${esc(b.name)}</div>${progBar(b.progress)}</div>`).join("") ||
    `<div class="muted" style="font-size:14px">Nothing running right now.</div>`;
  $("#recentjobs").innerHTML = finished.map(j => jobHTML(j, false)).join("") || `<div class="muted" style="font-size:14px;padding:6px 0">None yet.</div>`;
  $$(".term.mini[data-autobottom]").forEach(el => el.scrollTop = el.scrollHeight);
  const nRun = running.length + btRunning.length;
  $("#nav-running").textContent = nRun; $("#nav-running").classList.toggle("hide", !nRun);
  renderBacktests();
  // mirror the latest result of each command under its button
  $$("[data-out]").forEach(el => {
    const j = S.jobs.find(x => x.kind === el.dataset.out);
    const line = j && (j.state === "failed" ? [...j.log].reverse().find(l => /fail|error|refus|outside|no price/i.test(l)) : null) || j?.log.slice(-1)[0] || "";
    el.innerHTML = !j ? "" : `<span class="state ${j.state}">${j.state}</span> <span class="muted">${esc(line)}</span>` +
      (j.kind === "preview" && j.state === "done" ? ` <button class="btn" style="padding:3px 10px;font-size:13px;margin-left:4px" data-view="preview">View preview</button>` : "");
  });
}

document.addEventListener("click", async e => {
  const jb = e.target.closest("[data-job]"), sb = e.target.closest("[data-stop]"), vb = e.target.closest("[data-view]");
  if (jb) {
    if (jb.dataset.confirm && !confirm(jb.dataset.confirm)) return;
    jb.disabled = true;
    const r = await fetch(`/api/jobs/${jb.dataset.job}`, {method: "POST"});
    if (!r.ok) { const j = await r.json(); alert(j.detail || "Couldn't start that"); }
    jb.disabled = false; pollStatus();
  } else if (sb) {
    if (!confirm("Stop this job? Anything finished so far is kept.")) return;
    await fetch(`/api/jobs/${encodeURIComponent(sb.dataset.stop)}/stop`, {method: "POST"}); pollStatus();
  } else if (vb) {
    await loadRuns(); if (S.runs.some(r => r.name === vb.dataset.view)) { S.run = vb.dataset.view; store("run", S.run); $("#run").value = S.run; await loadRun(); switchTab("summary"); }
  }
});
$("#runpill").onclick = () => { switchTab("tools"); setToolsGroup("overview"); };
document.addEventListener("click", e => { if (e.target.closest("[data-goto-schedule]")) { e.preventDefault(); setToolsGroup("schedule"); } });

// ---------------------------------------------------------------- research refresh
let RS_DEPTH = "deep", RS_LAST = null;
$("#rs-depth").addEventListener("click", e => { const b = e.target.closest("button[data-d]"); if (!b) return;
  RS_DEPTH = b.dataset.d; $$("#rs-depth button").forEach(x => x.setAttribute("aria-pressed", String(x === b))); });
$("#rs-go").onclick = async () => {
  const btn = $("#rs-go"); btn.disabled = true;
  const r = await fetch("/api/research", {method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({deep: RS_DEPTH !== "quick", premarket: RS_DEPTH === "premarket", tickers: $("#rs-tickers").value.trim() || null})});
  const j = await r.json(); btn.disabled = false;
  if (!r.ok) { $("#rs-status").innerHTML = `<span class="loss">${esc(j.detail?.[0]?.msg || j.detail)}</span>`; return; }
  RS_LAST = j.job.id; pollStatus();
};
function renderResearchRefresh() {
  const el = $("#rs-status"); if (!el) return;
  const j = (S.jobs || []).find(x => x.kind === "research" || x.kind === "premarket");
  if (!j) { el.innerHTML = ""; return; }
  const logBtn = `<button class="btn sm" data-log="${esc(j.id)}" data-title="${esc(j.label)}">${j.running ? "Live log" : "Full log"}</button>`;
  if (j.running) {
    const last = [...j.log].reverse().find(l => l.trim() && !/^INFO/.test(l)) || "starting…";
    el.innerHTML = `<span class="spin" aria-hidden="true"></span><b>Researching…</b><span class="muted">${ago(j.elapsed_s)} · ${esc(last.trim().slice(0, 110))}</span>${logBtn}`;
    $("#rs-go").disabled = true;
  } else {
    $("#rs-go").disabled = false;
    const ok = j.state === "done";
    const fail = [...j.log].reverse().find(l => /failed|error|No compute/i.test(l));
    el.innerHTML = `<span class="state ${j.state}">${j.state}</span><span>${esc(j.label)} · took ${ago(j.elapsed_s)}</span>
      ${!ok && fail ? `<span class="loss">${esc(fail.trim().slice(0, 140))}</span>` : ""}${logBtn}
      ${ok && S.run !== "live" ? `<button class="btn sm primary" data-view-research="1">Show it (live account)</button>` : ""}`;
  }
  // a refresh just finished: reload the research view
  if (RS_LAST === j.id && !j.running) {
    RS_LAST = null;
    if (S.run === "live" && S.tab === "research") renderResearch();
  }
}
document.addEventListener("click", async e => {
  if (!e.target.closest("[data-view-research]")) return;
  await loadRuns(); S.run = "live"; store("run", "live"); $("#run").value = "live"; await loadRun(); switchTab("research");
});

// ---------------------------------------------------------------- tools sub-sections
function setToolsGroup(g) {
  if (!$(`#toolsnav [data-group="${g}"]`)) g = "overview";
  S.toolsGroup = g; store("toolsgroup", g);
  $$("#toolsnav button").forEach(b => b.setAttribute("aria-selected", String(b.dataset.group === g)));
  $$("#toolsbody [data-group]").forEach(el => el.classList.toggle("gone", el.dataset.group !== g));
  if (g === "watchlist" && typeof renderWatchlist === "function" && S.tab === "tools") renderWatchlist();
  if (g === "schedule" && typeof renderSchedule === "function" && S.tab === "tools") renderSchedule();
}
$("#toolsnav").addEventListener("click", e => { const b = e.target.closest("button[data-group]"); if (b) setToolsGroup(b.dataset.group); });
setToolsGroup(store("toolsgroup") || "overview");

// ---------------------------------------------------------------- logs
function logKinds(lines) {
  let tb = false;
  return lines.map((l, i) => {
    if (i === 0 && l.startsWith("$ ")) return "cmdline";
    if (/^exit code:\s*0\s*$/.test(l)) return "exit0";
    if (/^exit code:/.test(l)) return "exitn";
    if (/^Traceback /.test(l)) { tb = true; return "err"; }
    if (tb) { if (/^\s/.test(l)) return "err"; tb = false; return "err"; }   // the exception line closes it
    if (/\[FAIL\]|\bERROR\b|Error:|Exception|\bfailed\b|refus|disk I\/O/i.test(l) && !/\[ok/.test(l)) return "err";
    if (/\bWARNING\b|⚠|\[warn\]/i.test(l)) return "warn";
    if (/^\[ok|\bok\]|✓|^Scored |Started |^Paired /.test(l)) return "ok";
    if (/^(Final:|Results|Backtesting |== )/.test(l.trim())) return "head";
    if (/^INFO\b/.test(l)) return "info";
    return "";
  });
}
function logHTML(lines, {mini = false, query = "", errsOnly = false} = {}) {
  const kinds = logKinds(lines), q = query.trim().toLowerCase();
  const rx = q ? new RegExp(q.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"), "gi") : null;
  let out = "";
  lines.forEach((l, i) => {
    const k = kinds[i];
    if (errsOnly && !["err", "warn", "exitn"].includes(k)) return;
    if (q && !l.toLowerCase().includes(q)) return;
    let tx = esc(l) || " ";
    if (rx) tx = tx.replace(rx, m => `<mark>${m}</mark>`);
    out += `<div class="ln ${k}"><span class="no">${mini ? "" : i + 1}</span><span class="tx">${tx}</span></div>`;
  });
  return out || `<div class="ln"><span class="no"></span><span class="tx muted">${q || errsOnly ? "No matching lines." : "Empty."}</span></div>`;
}
let LV = null;
async function openLog(jid, title) {
  closeLog();
  const back = document.createElement("div");
  back.className = "lv-back";
  back.innerHTML = `<div class="lv" role="dialog" aria-modal="true" aria-label="Log: ${esc(title)}">
    <div class="lv-h"><h3>${esc(title)}</h3><span class="state" id="lvstate"></span>
      <button class="btn sm" data-lv="copy">Copy</button>
      <a class="btn sm" href="/api/jobs/${encodeURIComponent(jid)}/log?download=true">Download</a>
      <button class="btn sm" data-lv="close" aria-label="Close log">✕</button></div>
    <div class="lv-bar"><input type="search" placeholder="Search the log" data-lv="q" aria-label="Search the log">
      <label><input type="checkbox" data-lv="errs"> Errors &amp; warnings only</label>
      <label><input type="checkbox" data-lv="wrap" checked> Wrap lines</label>
      <label><input type="checkbox" data-lv="follow" checked> Follow new output</label></div>
    <div class="term" id="lvterm"><div class="ln"><span class="no"></span><span class="tx muted">Loading…</span></div></div>
    <div class="lv-f"><span class="counts" id="lvcounts"></span><span id="lvupd"></span></div></div>`;
  document.body.appendChild(back);
  document.body.style.overflow = "hidden";
  LV = {jid, back, text: "", timer: null};
  const term = back.querySelector("#lvterm"), opt = n => back.querySelector(`[data-lv="${n}"]`);
  const draw = () => {
    const lines = LV.text.replace(/\n$/, "").split("\n"), kinds = logKinds(lines);
    const atBottom = term.scrollHeight - term.scrollTop - term.clientHeight < 40;
    term.classList.toggle("nowrap", !opt("wrap").checked);
    term.innerHTML = logHTML(lines, {query: opt("q").value, errsOnly: opt("errs").checked});
    const n = t => kinds.filter(k => k === t).length;
    back.querySelector("#lvcounts").innerHTML = `<span>${lines.length} lines</span>` +
      (n("err") ? `<span class="loss">${n("err")} error line${n("err") === 1 ? "" : "s"}</span>` : "") + (n("warn") ? `<span style="color:var(--series-4)">${n("warn")} warning${n("warn") === 1 ? "" : "s"}</span>` : "");
    if (opt("follow").checked && (atBottom || !LV.drawn)) term.scrollTop = term.scrollHeight;
    LV.drawn = true;
  };
  const load = async () => {
    try {
      const r = await fetch(`/api/jobs/${encodeURIComponent(jid)}/log`);
      const t = await r.text();
      if (!LV || LV.jid !== jid) return;
      if (t !== LV.text) { LV.text = t; draw(); }
      const job = (S.jobs || []).find(j => j.id === jid);
      const stEl = back.querySelector("#lvstate");
      if (job) { stEl.className = `state ${job.state}`; stEl.textContent = job.state; }
      back.querySelector("#lvupd").textContent = (job?.running ? "Live · updates every 2 s · " : "") +
        "fetched " + new Date().toLocaleTimeString(undefined, {hour: "numeric", minute: "2-digit", second: "2-digit"});
      if (job?.running) LV.timer = setTimeout(load, 2000);
    } catch (e) { if (LV) LV.timer = setTimeout(load, 4000); }
  };
  back.addEventListener("input", e => { if (e.target.dataset.lv) draw(); });
  back.addEventListener("click", async e => {
    if (e.target === back || e.target.closest('[data-lv="close"]')) return closeLog();
    if (e.target.closest('[data-lv="copy"]')) { try { await navigator.clipboard.writeText(LV.text); e.target.textContent = "Copied"; } catch (x) {} }
  });
  opt("q").focus();
  load();
}
function closeLog() {
  if (!LV) return;
  clearTimeout(LV.timer); LV.back.remove(); LV = null; document.body.style.overflow = "";
}
document.addEventListener("keydown", e => { if (e.key === "Escape" && LV) closeLog(); });
document.addEventListener("click", e => { const b = e.target.closest("[data-log]"); if (b) openLog(b.dataset.log, b.dataset.title || "Log"); });

