"""`trader serve` and the macOS dashboard launch agent."""
from __future__ import annotations

import os
import plistlib
import sys
from pathlib import Path

from ..config import ROOT, RUNS_DIR
from .schedule import use_launchd


def _dash_opts(cfg, args):
    d = cfg.get("dashboard", {})
    host = args.host or d.get("host", "127.0.0.1")
    port = args.port or d.get("port", 8050)
    allow = args.allow if args.allow is not None else [str(a) for a in d.get("allow", [])]
    return host, port, allow


def cmd_serve(cfg, args):
    import uvicorn
    args.host, args.port, allow_list = _dash_opts(cfg, args)
    allow = ",".join(allow_list)
    if args.host not in ("127.0.0.1", "localhost", "::1") and not allow:
        raise SystemExit(
            "Refusing to listen on the network without an allowlist: the dashboard can start "
            "backtests and reset the live bots.\n"
            "  Set dashboard.allow in config.local.yaml (copy config.local.example.yaml), "
            "or pass --allow <IP or CIDR> (repeatable), or --allow any.")
    os.environ["TRADER_ALLOW"] = allow
    print(f"Dashboard: http://{args.host}:{args.port}")
    if allow:
        print(f"Allowed clients: localhost, {allow}")
    # proxy_headers=False: client IP = the actual TCP peer, so X-Forwarded-For can't bypass the allowlist
    workers = int(cfg.get("dashboard", {}).get("workers", 2))
    # 2 worker processes: if one is ever stuck on a slow request, the other keeps serving pages.
    # Bot runs are never inside these processes: backtests/checks are separate `python -m trader` jobs.
    uvicorn.run("web.server:app", host=args.host, port=args.port, log_level="warning", proxy_headers=False,
                workers=workers, timeout_keep_alive=10)


def cmd_install_dashboard(cfg, args):
    """launchd agent that keeps the dashboard running (starts at login, restarts if it dies).
    It runs plain `trader serve`, so host/port/allow come from config.yaml (restart it after edits)."""
    if not use_launchd():
        raise SystemExit("On Linux use `python -m trader install-services` (dashboard + scheduler).")
    host, port, allow = _dash_opts(cfg, args)
    if host not in ("127.0.0.1", "localhost") and not allow:
        raise SystemExit("Set dashboard.allow in config.local.yaml (your Caddy box) when using a non-localhost host.")
    label = "net.generative-systems.aipapertrader.dashboard"
    prog = [sys.executable, "-m", "trader", "serve"]
    for flag, val, default in (("--host", args.host, None), ("--port", args.port, None)):
        if val is not None:
            prog += [flag, str(val)]
    for a in args.allow or []:
        prog += ["--allow", a]
    print(f"Dashboard will listen on {host}:{port}, allowing localhost + {', '.join(allow) or 'nothing else'}")
    log_path = str(RUNS_DIR / "dashboard.log")
    plist = {"Label": label, "ProgramArguments": prog, "WorkingDirectory": str(ROOT),
             "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 5, "ProcessType": "Interactive",
             "StandardOutPath": log_path, "StandardErrorPath": log_path}
    agents = Path.home() / "Library" / "LaunchAgents"
    dest = agents / f"{label}.plist" if agents.exists() else ROOT / "scripts" / f"{label}.plist"
    dest.parent.mkdir(parents=True, exist_ok=True)
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    with open(dest, "wb") as f:
        plistlib.dump(plist, f)
    print(f"Wrote {dest}\nCommand: {' '.join(prog)}\nLog: {log_path}\n\nActivate it with:\n"
          f"  launchctl bootout gui/$(id -u) {dest} 2>/dev/null; launchctl bootstrap gui/$(id -u) {dest}\n"
          "Stop it with:\n"
          f"  launchctl bootout gui/$(id -u) {dest}")
