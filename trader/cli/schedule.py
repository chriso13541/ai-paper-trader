"""Scheduled checks: the Linux scheduler service, macOS launchd, and service installers."""
from __future__ import annotations

import datetime as dt
import json
import os
import plistlib
import shutil
import subprocess
import sys
import time
from pathlib import Path

from .. import compute
from ..config import load_config, ROOT, RUNS_DIR
from .common import checks, ET, log


# ---------------------------------------------------------------------------
SCHEDULE_LABEL = "net.generative-systems.aipapertrader"


def _launchctl(*a) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *a], capture_output=True, text=True)


SCHED_STATE = RUNS_DIR / "scheduler.json"


def use_launchd() -> bool:
    """macOS keeps the old launchd schedule; everywhere else the `scheduler` service runs the checks."""
    return sys.platform == "darwin" and shutil.which("launchctl") is not None


def next_check(cfg, now=None):
    """The next trading check (holidays skipped, early closes applied)."""
    from ..timetable import day_plan
    now = now or dt.datetime.now(ET)
    for add in range(0, 10):
        day = now.date() + dt.timedelta(days=add)
        for c in day_plan(cfg, day)["checks"]:
            t = dt.datetime.combine(day, c["t"], tzinfo=ET)
            if t > now:
                return t, c
    return None, None


def _sched_state() -> dict:
    try:
        return json.loads(SCHED_STATE.read_text())
    except Exception:
        return {}


def _service_schedule_status(cfg) -> dict:
    st = _sched_state()
    alive = False
    if st.get("pid") and time.time() - st.get("heartbeat", 0) < 120:
        try:
            os.kill(int(st["pid"]), 0)
            alive = True
        except ProcessLookupError:
            pass
        except PermissionError:
            alive = True
    enabled = bool(compute.load_settings().get("schedule_enabled", False))
    t, c = next_check(cfg)
    from ..timetable import upcoming
    return {"mode": "service", "supported": True, "enabled": enabled, "service_running": alive,
            "installed": alive, "loaded": enabled and alive, "last": st.get("last"),
            "next_check": {"at": t.isoformat(), "label": c["label"].split(":")[0], "time": c["time"]} if t else None,
            "upcoming": upcoming(cfg, dt.datetime.now(ET), 4),
            "check_times": [c["time"] for c in checks(cfg)]}


def schedule_status(cfg) -> dict:
    """Are scheduled checks on, and when is the next one? (launchd on macOS, the scheduler service elsewhere)"""
    if not use_launchd():
        return _service_schedule_status(cfg)
    plist = Path.home() / "Library" / "LaunchAgents" / f"{SCHEDULE_LABEL}.plist"
    loaded = None
    if shutil.which("launchctl"):
        loaded = _launchctl("print", f"gui/{os.getuid()}/{SCHEDULE_LABEL}").returncode == 0
    from ..timetable import upcoming
    t, c = next_check(cfg)
    nxt = {"at": t.isoformat(), "label": c["label"].split(":")[0], "time": c["time"]} if t else None
    return {"mode": "launchd", "installed": plist.exists(), "loaded": loaded, "plist": str(plist), "next_check": nxt,
            "supported": shutil.which("launchctl") is not None,
            "upcoming": upcoming(cfg, dt.datetime.now(ET), 4), "check_times": [c["time"] for c in checks(cfg)]}


def cmd_uninstall_schedule(cfg, args):
    if not use_launchd():
        compute.update_settings(schedule_enabled=False)
        print("Scheduled checks turned off (the scheduler service keeps running and just waits).")
        return
    plist = Path.home() / "Library" / "LaunchAgents" / f"{SCHEDULE_LABEL}.plist"
    if not shutil.which("launchctl"):
        raise SystemExit("launchctl not found: scheduled checks are macOS-only")
    r = _launchctl("bootout", f"gui/{os.getuid()}/{SCHEDULE_LABEL}")
    print("Scheduled checks turned off." if r.returncode == 0 else "Schedule wasn't loaded.")
    if plist.exists():
        plist.unlink()
        print(f"Removed {plist}")


def cmd_install_schedule(cfg, args):
    """Write a launchd agent that runs `trader live` at every configured check, Mon-Fri.
    Times are converted from ET to this Mac's local time zone."""
    if not use_launchd():
        compute.update_settings(schedule_enabled=True)
        st = _service_schedule_status(cfg)
        nx = st["next_check"]
        print(f"Scheduled checks turned ON: Mon-Fri at {', '.join(c['time'] for c in checks(cfg))} ET"
              + (f" (next: {nx['at'][:16].replace('T', ' ')} ET)" if nx else "") + ".")
        if not st["service_running"]:
            print("Note: the scheduler service isn't running, so nothing will happen yet.\n"
                  "  Start it with `python -m trader install-services` (or run `python -m trader scheduler`).")
        return
    local_tz = dt.datetime.now().astimezone().tzinfo
    label = SCHEDULE_LABEL
    intervals = []
    for c in checks(cfg):
        et = dt.datetime.combine(dt.date.today(), c["t"], tzinfo=ET)
        loc = et.astimezone(local_tz)
        for wd in range(1, 6):  # launchd: 1=Mon .. 5=Fri
            intervals.append({"Weekday": wd, "Hour": loc.hour, "Minute": loc.minute})
    log_path = str(RUNS_DIR / "live.log")
    plist = {
        "Label": label,
        "ProgramArguments": [sys.executable, "-m", "trader", "live"],
        "WorkingDirectory": str(ROOT),
        "StartCalendarInterval": intervals,
        "StandardOutPath": log_path, "StandardErrorPath": log_path,
        "EnvironmentVariables": {"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
    }
    agents = Path.home() / "Library" / "LaunchAgents"
    dest = agents / f"{label}.plist" if agents.exists() and not args.print_only else ROOT / "scripts" / f"{label}.plist"
    dest.parent.mkdir(parents=True, exist_ok=True)
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    with open(dest, "wb") as f:
        plistlib.dump(plist, f)
    times = sorted({f"{i['Hour']:02d}:{i['Minute']:02d}" for i in intervals})
    print(f"Wrote {dest}")
    if getattr(args, "activate", False):
        if not shutil.which("launchctl"):
            raise SystemExit("launchctl not found: scheduled checks are macOS-only")
        _launchctl("bootout", f"gui/{os.getuid()}/{label}")
        r = _launchctl("bootstrap", f"gui/{os.getuid()}", str(dest))
        if r.returncode != 0:
            raise SystemExit(f"launchctl bootstrap failed: {r.stderr.strip() or r.stdout.strip()}")
        print(f"Scheduled checks are ON: Mon-Fri at {', '.join(c['time'] for c in checks(cfg))} ET. Log: {log_path}")
        return
    print(f"Runs Mon-Fri at {', '.join(times)} local time ({', '.join(c['time'] for c in checks(cfg))} ET).")
    print(f"Log: {log_path}\n\nActivate it with:\n"
          f"  launchctl bootout gui/$(id -u) {dest} 2>/dev/null; launchctl bootstrap gui/$(id -u) {dest}\n"
          "Keep the Mac awake at those times (or schedule wake: sudo pmset repeat wakeorpoweron MTWRF 09:55:00).\n"
          "Ollama must be running too (the Ollama menu-bar app starts it at login).\n"
          "Re-run this command after changing the check times in config.yaml.")


def cmd_scheduler(cfg, args):
    """Long-running: starts `trader live` at each check time (Mon-Fri, ET), as a dashboard job so it
    shows under Running now. On/off is a setting (dashboard button or install-/uninstall-schedule), so
    the service itself can stay enabled. If the machine was down at a check time, it catches up as long
    as it's still within live.window_minutes of that check."""
    from .. import jobs, screener
    from ..timetable import day_plan
    if args.once:
        st = _service_schedule_status(cfg)
        print(json.dumps(st, indent=1))
        return
    print(f"Scheduler started (pid {os.getpid()}). Checks on trading days at "
          + ", ".join(c["time"] for c in checks(cfg)) + " ET (holidays skipped, early closes handled). "
          "Times are editable in Tools -> Schedule; turn on/off from the dashboard.", flush=True)
    last_note = None
    while True:
        try:
            cfg = load_config(args.config)     # pick up edited check times without a restart
            compute.configure(cfg)
        except Exception as e:
            log.error("config.yaml problem, keeping the previous one: %s", e)
        now = dt.datetime.now(ET)
        win = dt.timedelta(minutes=int(cfg["live"].get("window_minutes", 45)))
        state = _sched_state()
        done = {k: v for k, v in state.get("done", {}).items() if k[:10] >= str(now.date() - dt.timedelta(days=7))}
        enabled = bool(compute.load_settings().get("schedule_enabled", False))
        try:
            jobs.list_jobs()          # enforces job time limits even when nobody has the dashboard open
        except Exception as e:
            log.warning("job check failed: %s", e)
        due = None
        plan = day_plan(cfg, now.date())          # holidays: no checks; early closes: pre-close check moved
        if plan["checks"]:
            for c in plan["checks"]:
                t = dt.datetime.combine(now.date(), c["t"], tzinfo=ET)
                key = f"{now.date()} {c['time']}"
                if t <= now <= t + win and key not in done:
                    due = (key, c)
        if due and enabled:
            key, c = due
            try:
                j = jobs.start("live", label=f"Scheduled check · {c['label'].split(':')[0]} ({c['time']} ET)", run="live")
                done[key] = {"job": j["id"], "started": now.isoformat(timespec="seconds")}
                state["last"] = {"check": key, "job": j["id"], "at": now.isoformat(timespec="seconds")}
                print(f"{now:%a %Y-%m-%d %H:%M} ET: started {c['label'].split(':')[0]} check (job {j['id']})", flush=True)
            except RuntimeError as e:   # a live check is already running: try again shortly
                if last_note != str(e):
                    print(f"{now:%H:%M} ET: waiting - {e}", flush=True)
                    last_note = str(e)
        # pre-market research (default 9:00 ET) on trading days: no trades, it sets up the 10:00 check
        if enabled and plan["premarket"] and state.get("premarket_last") != now.date().isoformat():
            hh, mm = plan["premarket"]["t"].hour, plan["premarket"]["t"].minute
            start = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if start <= now < now.replace(hour=9, minute=30, second=0, microsecond=0):
                try:
                    j = jobs.start("premarket", label=f"Pre-market research ({hh:02d}:{mm:02d} ET)")
                    state["premarket_last"] = now.date().isoformat()
                    print(f"{now:%a %Y-%m-%d %H:%M} ET: started pre-market research (job {j['id']})", flush=True)
                except RuntimeError as e:
                    if last_note != str(e):
                        print(f"{now:%H:%M} ET: pre-market research waiting - {e}", flush=True)
                        last_note = str(e)
        # weekly watchlist screen (default Sunday 18:00 ET); suggestions wait for approval unless auto_apply
        if enabled and screener.due(cfg, now, state.get("screen_last")):
            try:
                j = jobs.start("screen", label="Weekly watchlist screen")
                state["screen_last"] = now.isoformat(timespec="seconds")
                print(f"{now:%a %Y-%m-%d %H:%M} ET: started the weekly watchlist screen (job {j['id']})", flush=True)
            except RuntimeError as e:
                if last_note != str(e):
                    print(f"{now:%H:%M} ET: screen waiting - {e}", flush=True)
                    last_note = str(e)
        t_next, c_next = next_check(cfg, now)
        state.update(pid=os.getpid(), heartbeat=time.time(), enabled=enabled, done=done,
                     next=t_next.isoformat() if t_next else None)
        tmp = SCHED_STATE.with_suffix(".tmp")
        RUNS_DIR.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(state, indent=1))
        tmp.replace(SCHED_STATE)
        wait = (t_next - dt.datetime.now(ET)).total_seconds() if t_next else 60
        time.sleep(max(1.0, min(30.0, wait)))


SERVICES = {"dashboard": ("serve", "AI paper trader: dashboard"),
            "scheduler": ("scheduler", "AI paper trader: scheduled live checks")}


def detect_init() -> str:
    if Path("/run/systemd/system").exists():
        return "systemd"
    if Path("/sbin/openrc-run").exists() or Path("/usr/sbin/openrc-run").exists() or Path("/run/openrc").exists():
        return "openrc"
    return "cron"


def cmd_install_services(cfg, args):
    """Write service files for the dashboard + scheduler into deploy/ and print how to install them.
    Nothing is installed automatically (that needs root)."""
    if use_launchd():
        raise SystemExit("On macOS use install-dashboard and install-schedule (launchd).")
    import getpass
    init = detect_init() if args.init == "auto" else args.init
    user = args.user or getpass.getuser()
    py, root, runs = sys.executable, str(ROOT), str(RUNS_DIR)
    out = ROOT / "deploy" / init
    out.mkdir(parents=True, exist_ok=True)
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    names = []
    for key, (cmd, desc) in SERVICES.items():
        name = f"ai-trader-{key}"
        names.append(name)
        if init == "systemd":
            # KillMode=process: restarting the dashboard must not kill backtests/checks it started
            (out / f"{name}.service").write_text(f"""[Unit]
Description={desc}
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User={user}
WorkingDirectory={root}
ExecStart={py} -m trader {cmd}
Environment=PYTHONUNBUFFERED=1
Restart=always
RestartSec=5
KillMode=process

[Install]
WantedBy=multi-user.target
""")
        elif init == "openrc":
            f = out / name
            f.write_text(f"""#!/sbin/openrc-run
description="{desc}"
supervisor=supervise-daemon
command="{py}"
command_args="-m trader {cmd}"
command_user="{user}"
directory="{root}"
output_log="{runs}/{key}.log"
error_log="{runs}/{key}.log"
respawn_delay=5
respawn_max=0
export PYTHONUNBUFFERED=1

depend() {{
    need net
    after net-online
}}
""")
            f.chmod(0o755)
    if init == "cron":
        sh = out / "ai-trader-run.sh"
        sh.write_text(f"""#!/bin/sh
# Keeps one `python -m trader $1` running (restarts it if it exits). Started from cron @reboot.
# flock makes a second copy exit straight away, so it's safe to run more than once.
cd "{root}" || exit 1
exec flock -n "{runs}/.$1.lock" sh -c 'while true; do PYTHONUNBUFFERED=1 "{py}" -m trader "$0" >> "{runs}/$0.log" 2>&1; sleep 5; done' "$1"
""")
        sh.chmod(0o755)
        (out / "crontab.txt").write_text("".join(f"@reboot {sh} {c}\n" for c, _ in SERVICES.values()))

    print(f"Init system: {init}   user: {user}   python: {py}\nWrote files to {out}/\n")
    if init == "systemd":
        print("Install and start (needs sudo):\n"
              f"  sudo cp {out}/*.service /etc/systemd/system/\n"
              "  sudo systemctl daemon-reload\n"
              f"  sudo systemctl enable --now {' '.join(names)}\n"
              "Logs: journalctl -u ai-trader-scheduler -f      Restart dashboard: sudo systemctl restart ai-trader-dashboard")
    elif init == "openrc":
        print("Install and start (needs root):\n"
              f"  sudo cp {out}/ai-trader-* /etc/init.d/\n"
              + "".join(f"  sudo rc-update add {n} default && sudo rc-service {n} start\n" for n in names)
              + f"Logs: {runs}/dashboard.log, {runs}/scheduler.log      Restart dashboard: sudo rc-service ai-trader-dashboard restart")
    else:
        print("No systemd or OpenRC found, so this uses cron @reboot (works with sysvinit/runit too):\n"
              f"  (crontab -l 2>/dev/null; cat {out}/crontab.txt) | crontab -\n"
              f"  {out}/ai-trader-run.sh serve &  {out}/ai-trader-run.sh scheduler &     # start now without rebooting\n"
              f"Logs: {runs}/serve.log, {runs}/scheduler.log")
    print("\nThen turn the checks on from the dashboard (Tools -> Turn on), or: python -m trader install-schedule")
