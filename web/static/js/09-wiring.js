// ===================================================================== wiring
$("#run").onchange = e => { S.run = e.target.value; store("run", S.run); S.range = "ALL"; loadRun().then(renderLiveStrip);
  if (S.tab === "tools") $("#dl-tools").innerHTML = dlButtons(S.run); };
$("#refresh").onclick = () => loadRuns();
let rt; addEventListener("resize", () => { clearTimeout(rt); rt = setTimeout(() => S.eq && S.tab === "summary" && drawChart(), 150); });
switchTab(S.tab);
loadControls().catch(e => console.warn(e));
checkHealth();
loadRuns().catch(e => { $("#banner").innerHTML = `<div class="banner warn">Couldn't load data: ${esc(e.message)}</div>`; });
