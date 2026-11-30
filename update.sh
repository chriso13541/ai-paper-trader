#!/usr/bin/env bash
# Update ai-paper-trader in place and restart whatever runs here.
#
#   ./update.sh                  pull the latest from GitHub (git pull --ff-only)
#   ./update.sh update.zip       or apply an update zip (the ones with an ai-paper-trader/ folder inside)
#
# Works on the server (Linux: dashboard + scheduler services) and on compute nodes (macOS launchd or
# Linux systemd), and on a machine that runs both. What it does:
#   1. waits for running jobs (live checks, research, screens) to finish, so nothing restarts mid-trade
#   2. updates the code, installs any new Python packages into ./venv, removes files that moved
#   3. checks the new code actually loads; if it doesn't, puts the old code back and restarts nothing
#   4. restarts the services that exist here and checks they came back
#
# Options:  --no-restart   update only      --no-wait   don't wait for running jobs
#           --force        both of those skips (use with care during market hours)
set -euo pipefail

CALLER_DIR="$(pwd)"
cd "$(dirname "$0")"
ROOT="$(pwd)"
PY="$ROOT/venv/bin/python"
ZIP="" ; RESTART=1 ; WAIT=1
for a in "$@"; do
  case "$a" in
    --no-restart) RESTART=0 ;;
    --no-wait) WAIT=0 ;;
    --force) WAIT=0 ;;
    -h|--help) sed -n '2,18p' "$0"; exit 0 ;;
    *.zip) case "$a" in /*) ZIP="$a" ;; *) ZIP="$CALLER_DIR/$a" ;; esac ;;   # relative to where you ran it
    *) echo "unknown option: $a (see ./update.sh --help)"; exit 2 ;;
  esac
done

if [ -t 1 ]; then B=$'\e[1m'; G=$'\e[32m'; Y=$'\e[33m'; R=$'\e[31m'; N=$'\e[0m'; else B=""; G=""; Y=""; R=""; N=""; fi
step() { echo "${B}==> $*${N}"; }
ok()   { echo "    ${G}✓${N} $*"; }
warn() { echo "    ${Y}!${N} $*"; }
die()  { echo "    ${R}✕ $*${N}"; exit 1; }

OS="$(uname -s)"
NODE_LABEL="net.generative-systems.ai-trader-node"
has_unit() { command -v systemctl >/dev/null 2>&1 && systemctl list-unit-files "$1.service" 2>/dev/null | grep -q "^$1.service"; }
SERVER=0 ; NODE=""
if has_unit ai-trader-dashboard || has_unit ai-trader-scheduler; then SERVER=1; fi
if has_unit ai-trader-node; then NODE="systemd"; fi
if [ "$OS" = "Darwin" ] && [ -f "$HOME/Library/LaunchAgents/$NODE_LABEL.plist" ]; then NODE="launchd"; fi
echo "${B}ai-paper-trader update${N} · $ROOT · $( [ $SERVER = 1 ] && echo "server" )$( [ $SERVER = 1 ] && [ -n "$NODE" ] && echo " + " )$( [ -n "$NODE" ] && echo "compute node ($NODE)" )$( [ $SERVER = 0 ] && [ -z "$NODE" ] && echo "no services installed here" )"

# ---------------------------------------------------------------- 1. wait for running jobs
if [ -x "$PY" ] && [ $WAIT = 1 ] && [ -d "$ROOT/runs" ]; then
  step "Checking for running jobs"
  waited=0
  while :; do
    running="$("$PY" - 2>/dev/null <<'PYEOF' || true
from trader import jobs
r = [j for j in jobs.list_jobs() if j["running"] and j["kind"] not in ("backtest", "replay")]
print("; ".join("%s (%d min)" % (j["label"], j["elapsed_s"] // 60) for j in r))
PYEOF
)"
    [ -z "$running" ] && break
    if [ $waited -ge 45 ]; then die "still running after 45 min: $running. Rerun with --no-wait to update anyway."; fi
    [ $waited = 0 ] && warn "waiting for: $running (Ctrl-C to cancel, or rerun with --no-wait)"
    sleep 60; waited=$((waited + 1))
  done
  ok "nothing running that an update could interrupt (backtests keep running on the old code; that's fine)"
fi

# ---------------------------------------------------------------- 2. update the code
step "Updating the code"
OLD_REV="" ; BACKUP=""
if [ -n "$ZIP" ]; then
  [ -f "$ZIP" ] || die "no such file: $ZIP"
  command -v unzip >/dev/null 2>&1 || die "unzip isn't installed (sudo apt install unzip)"
  TMP="$(mktemp -d)"
  unzip -q "$ZIP" -d "$TMP"
  SRC="$TMP/ai-paper-trader"; [ -d "$SRC" ] || SRC="$TMP"
  [ -d "$SRC/trader" ] || [ -d "$SRC/web" ] || [ -d "$SRC/computenode" ] || [ -f "$SRC/config.yaml" ] \
    || die "that zip doesn't look like an ai-paper-trader update (no trader/, web/ or computenode/ inside)"
  BACKUP="$(mktemp -d)"
  ( cd "$SRC" && find . -type f ) | while read -r f; do
    if [ -f "$ROOT/$f" ]; then mkdir -p "$BACKUP/$(dirname "$f")"; cp -p "$ROOT/$f" "$BACKUP/$f"; fi
  done
  ( cd "$SRC" && find . -type f ) > "$BACKUP/.files"
  cp -R "$SRC"/. "$ROOT"/
  rm -rf "$TMP"
  ok "applied $(wc -l < "$BACKUP/.files" | tr -d ' ') file(s) from $(basename "$ZIP")"
elif [ -d .git ]; then
  OLD_REV="$(git rev-parse --short HEAD)"
  if ! git diff --quiet || ! git diff --cached --quiet; then
    warn "you have local changes to tracked files:"; git status --short | grep -v '^??' | sed 's/^/      /'
    die "commit or stash them first (git stash), then rerun. Your config.local.yaml and runs/ are untracked, so they're fine."
  fi
  git pull --ff-only --quiet || die "git pull failed (diverged from GitHub?). Nothing was changed."
  NEW_REV="$(git rev-parse --short HEAD)"
  if [ "$OLD_REV" = "$NEW_REV" ]; then ok "already up to date ($NEW_REV)"; else
    ok "$OLD_REV → $NEW_REV"; git log --oneline "$OLD_REV..$NEW_REV" | head -8 | sed 's/^/      /'; fi
else
  die "not a git checkout and no zip given: run ./update.sh path/to/update.zip"
fi

rollback() {
  if [ -n "$OLD_REV" ]; then git reset --hard --quiet "$OLD_REV"; warn "rolled the code back to $OLD_REV"
  elif [ -n "$BACKUP" ]; then
    while read -r f; do if [ -f "$BACKUP/$f" ]; then cp -p "$BACKUP/$f" "$ROOT/$f"; else rm -f "$ROOT/$f"; fi; done < "$BACKUP/.files"
    warn "put the previous versions of those files back"
  fi
}

# ---------------------------------------------------------------- 3. packages + cleanup
step "Python packages"
if [ ! -x "$PY" ]; then python3 -m venv venv; ok "created venv/"; fi
"$PY" -m pip install --quiet --disable-pip-version-check -r requirements.txt \
  || { rollback; die "pip install failed (see above). Code rolled back, nothing restarted."; }
[ -f computenode/requirements.txt ] && "$PY" -m pip install --quiet --disable-pip-version-check -r computenode/requirements.txt || true
ok "requirements installed"

# files that moved in past updates (a leftover would shadow the new version)
if [ -f trader/cli.py ] && [ -d trader/cli ]; then
  if [ -d .git ] && git ls-files --error-unmatch trader/cli.py >/dev/null 2>&1; then
    warn "trader/cli.py is still in your GitHub repo (it was replaced by the trader/cli/ folder). It's harmless, but"
    warn "remove it on the machine you push from: git rm trader/cli.py && git commit -m 'remove old cli.py' && git push"
  else
    rm -f trader/cli.py; ok "removed old trader/cli.py (now the trader/cli/ package)"
  fi
fi
find trader web computenode -name __pycache__ -type d -prune -exec rm -rf {} + 2>/dev/null || true

# ---------------------------------------------------------------- 4. does the new code load?
step "Checking the new code"
if ! out="$("$PY" - 2>&1 <<'PYEOF'
import compileall, sys
if not compileall.compile_dir("trader", quiet=1) or not compileall.compile_dir("web", quiet=1) \
        or not compileall.compile_dir("computenode", quiet=1):
    sys.exit("syntax error in the new code")
from trader.config import load_config
cfg = load_config()                       # config.yaml + config.local.yaml must still parse and validate
import trader.cli, web.server             # noqa: F401  (imports everything the services use)
from trader import API_VERSION
print(f"code loads, config OK, API version {API_VERSION}")
PYEOF
)"; then
  echo "$out" | tail -5 | sed 's/^/      /'
  rollback
  die "the new code doesn't load, so nothing was restarted (the running services still have the old code)."
fi
ok "$out"
[ -n "$BACKUP" ] && rm -rf "$BACKUP"

# ---------------------------------------------------------------- 5. restart + verify
if [ $RESTART = 0 ]; then step "Done (not restarted: --no-restart)"; exit 0; fi
SUDO=""; [ "$(id -u)" != 0 ] && SUDO="sudo"
if [ $SERVER = 1 ]; then
  step "Restarting the dashboard and scheduler"
  units=""; for u in ai-trader-dashboard ai-trader-scheduler; do has_unit "$u" && units="$units $u"; done
  $SUDO systemctl restart $units
  PORT="$("$PY" -c 'from trader.config import load_config; print(load_config()["dashboard"].get("port", 8050))' 2>/dev/null || echo 8050)"
  WANT="$("$PY" -c 'from trader import API_VERSION; print(API_VERSION)')"
  got=""
  for i in $(seq 1 30); do
    got="$(curl -s --max-time 2 "http://127.0.0.1:$PORT/api/health" 2>/dev/null | "$PY" -c 'import json,sys; print(json.load(sys.stdin).get("api_version",""))' 2>/dev/null || true)"
    [ -n "$got" ] && break; sleep 1
  done
  if [ "$got" = "$WANT" ]; then ok "dashboard is up on :$PORT with the new code (API $got)"
  elif [ -n "$got" ]; then warn "dashboard answered with API $got, expected $WANT: check 'systemctl status ai-trader-dashboard'"
  else warn "dashboard didn't answer on :$PORT within 30s: sudo journalctl -u ai-trader-dashboard -n 30"; fi
  if has_unit ai-trader-scheduler; then
    if systemctl is-active --quiet ai-trader-scheduler; then ok "scheduler running"; else warn "scheduler isn't running: sudo journalctl -u ai-trader-scheduler -n 30"; fi
  fi
fi
if [ "$NODE" = "systemd" ]; then
  step "Restarting the compute node"
  $SUDO systemctl restart ai-trader-node
  sleep 2; systemctl is-active --quiet ai-trader-node && ok "compute node running" || warn "compute node isn't running: sudo journalctl -u ai-trader-node -n 30"
elif [ "$NODE" = "launchd" ]; then
  step "Restarting the compute node"
  launchctl kickstart -k "gui/$(id -u)/$NODE_LABEL" 2>/dev/null \
    || { launchctl bootout "gui/$(id -u)/$NODE_LABEL" 2>/dev/null || true; launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/$NODE_LABEL.plist"; }
  code=""
  for i in $(seq 1 15); do code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 2 http://127.0.0.1:11500/v1/hello 2>/dev/null || true)"; [ "$code" != "000" ] && [ -n "$code" ] && break; sleep 1; done
  if [ -n "$code" ] && [ "$code" != "000" ]; then ok "compute node answering on :11500"; else warn "compute node not answering on :11500: tail -30 $ROOT/node.log"; fi
fi
if [ $SERVER = 0 ] && [ -z "$NODE" ]; then step "Done. No services are installed here, so nothing to restart."; exit 0; fi
step "${G}Update finished${N}"
[ $SERVER = 1 ] && echo "    Hard-refresh the dashboard in your browser (Ctrl+Shift+R) to load the new page."
exit 0
