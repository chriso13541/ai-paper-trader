"""Background jobs started from the dashboard (backtests, checks, previews, schedule changes).

Each job is a `python -m trader ...` subprocess in its own process group, logged to
runs/jobs/<id>.log, and recorded in runs/jobs.json, so the list survives a dashboard
restart. Only the fixed commands in COMMANDS can be started: the browser never
sends a command line.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

from .config import ROOT, RUNS_DIR

REG = RUNS_DIR / "jobs.json"
LOGS = RUNS_DIR / "jobs"
EXIT_MARK = "__TRADER_EXIT__"

# kind -> (label, base argv after `python -m trader`, only one at a time?)
COMMANDS = {
    "check":         ("Health check", ["check"], True),
    "preview":       ("Preview a check", ["preview"], True),
    "live":          ("Live check now", ["live"], True),
    "export_all":    ("Export all runs", ["export", "--all"], True),
    "schedule_on":   ("Turn on scheduled checks", ["install-schedule", "--activate"], True),
    "schedule_off":  ("Turn off scheduled checks", ["uninstall-schedule"], True),
    "backtest":      ("Backtest", ["backtest"], False),
    "replay":        ("Replay AI reviews", ["replay"], False),
    "news":          ("Test news sources", ["news"], False),
    "research":      ("Research refresh", ["research"], True),
    "screen":        ("Watchlist screen", ["screen"], True),
    "premarket":     ("Pre-market research", ["research", "--premarket"], True),
}
# jobs that write to live.db must never overlap each other
LIVE_WRITERS = {"live", "schedule_on", "research", "premarket"}

# Hard wall-clock limits. A job past its limit is stopped, so a compute node that stalls or drops off
# Wi-Fi can't leave a live check hanging (and blocking the next one). Each model call already has its
# own read timeout and deadline; this is the backstop. None = no limit (backtests can take hours).
MAX_MINUTES = {"check": 5, "news": 5, "preview": 45, "live": 40, "research": 30, "export_all": 15,
               "schedule_on": 5, "schedule_off": 5, "screen": 30, "premarket": 30, "backtest": None, "replay": None}


def _limit(kind: str) -> float | None:
    try:
        from .config import load_config
        over = (load_config().get("jobs") or {}).get("max_minutes") or {}
    except Exception:
        over = {}
    return over.get(kind, MAX_MINUTES.get(kind))


def _load() -> list[dict]:
    try:
        return json.loads(REG.read_text())
    except Exception:
        return []


def _save(jobs: list[dict]):
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    tmp = REG.with_suffix(".tmp")
    tmp.write_text(json.dumps(jobs[-60:], indent=1))
    tmp.replace(REG)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # reap our own finished children so they don't linger as zombies
    try:
        done, _ = os.waitpid(pid, os.WNOHANG)
        return done == 0
    except ChildProcessError:
        return True


def _tail(path: Path, n: int = 8) -> tuple[list[str], int | None]:
    try:
        lines = path.read_text(errors="replace").splitlines()
    except FileNotFoundError:
        return [], None
    code = None
    if lines and lines[-1].startswith(EXIT_MARK):
        try:
            code = int(lines[-1].split()[-1])
        except ValueError:
            code = -1
        lines = lines[:-1]
    return lines[-n:], code


def status(job: dict, tail: int = 8) -> dict:
    lines, code = _tail(LOGS / f"{job['id']}.log", tail)
    running = code is None and _alive(job["pid"])
    if running:
        state = "running"
    elif job.get("timed_out"):
        state = "timed out"
    elif job.get("stopped"):
        state = "stopped"
    elif code is None:
        state = "interrupted"   # process vanished without writing an exit code
    else:
        state = "done" if code == 0 else "failed"
    return {**job, "state": state, "running": running, "returncode": code, "log": lines,
            "elapsed_s": round((time.time() if running else job.get("ended", time.time())) - job["started"])}


def _kill(pid: int):
    try:
        os.killpg(pid, signal.SIGTERM)          # whole group: sh + python
    except ProcessLookupError:
        return
    for _ in range(20):                         # give it 10 s to save what it has, then force it
        time.sleep(0.5)
        if not _alive(pid):
            return
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def list_jobs(tail: int = 8) -> list[dict]:
    jobs = _load()
    out, changed = [], False
    for j in jobs:
        lim = _limit(j["kind"])
        if lim and not j.get("timed_out") and _alive(j["pid"]) and time.time() - j["started"] > lim * 60:
            with open(LOGS / f"{j['id']}.log", "a") as f:
                f.write(f"\nTIMED OUT: still running after {lim:g} minutes, so it was stopped "
                        f"(limit for '{j['kind']}' jobs; change it under jobs: max_minutes in config.yaml).\n")
            _kill(j["pid"])
            j["timed_out"], j["ended"], changed = True, time.time(), True
        s = status(j, tail)
        if not s["running"] and "ended" not in j:
            j["ended"] = time.time()
            changed = True
        out.append(s)
    if changed:
        _save(jobs)
    return list(reversed(out))


def start(kind: str, extra: list[str] | None = None, label: str | None = None, run: str | None = None) -> dict:
    if kind not in COMMANDS:
        raise ValueError(f"unknown command {kind}")
    base_label, argv, single = COMMANDS[kind]
    running = [j for j in list_jobs() if j["running"]]
    if single and any(j["kind"] == kind for j in running):
        raise RuntimeError(f"'{base_label}' is already running")
    if kind in LIVE_WRITERS and any(j["kind"] in LIVE_WRITERS for j in running):
        raise RuntimeError("a live check is already running")
    LOGS.mkdir(parents=True, exist_ok=True)
    jid = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
    log = LOGS / f"{jid}.log"
    # nice 10: background runs yield CPU to the dashboard (Ollama itself is a separate process)
    cmd = ["nice", "-n", "10", sys.executable, "-u", "-m", "trader", *argv, *(extra or [])]
    # run under sh so the exit code lands in the log even if the dashboard restarts meanwhile
    shell = " ".join(_q(c) for c in cmd) + f' ; echo "{EXIT_MARK} $?"'
    with open(log, "w") as f:
        f.write("$ python -m trader " + " ".join(argv + (extra or [])) + "\n")
        f.flush()
        p = subprocess.Popen(["/bin/sh", "-c", shell], cwd=ROOT, stdout=f, stderr=subprocess.STDOUT,
                             start_new_session=True, env={**os.environ, "PYTHONUNBUFFERED": "1"})
    job = {"id": jid, "kind": kind, "label": label or base_label, "pid": p.pid, "started": time.time(),
           "command": "python -m trader " + " ".join(argv + (extra or [])), "run": run}
    jobs = _load()
    jobs.append(job)
    _save(jobs)
    return status(job)


def stop(jid: str) -> dict:
    jobs = _load()
    for j in jobs:
        if j["id"] == jid:
            if _alive(j["pid"]):
                try:
                    os.killpg(j["pid"], signal.SIGTERM)  # whole group: sh + python
                except ProcessLookupError:
                    pass
            j["stopped"] = True
            j["ended"] = time.time()
            _save(jobs)
            return status(j)
    raise KeyError(jid)


def full_log(jid: str) -> str:
    if not all(c.isalnum() or c == "-" for c in jid):
        raise KeyError(jid)
    p = LOGS / f"{jid}.log"
    if not p.exists():
        raise KeyError(jid)
    return p.read_text(errors="replace").replace(EXIT_MARK, "exit code:")


def _q(s: str) -> str:
    return "'" + s.replace("'", "'\"'\"'") + "'"
