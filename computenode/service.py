"""Start the compute node at boot/login. Writes the files and prints the commands that need
admin rights; nothing privileged is done for you."""
from __future__ import annotations

import getpass
import os
import plistlib
import subprocess
import sys
from pathlib import Path

LABEL = "net.generative-systems.ai-trader-node"


def detect() -> str:
    if sys.platform == "darwin":
        return "launchd"
    if sys.platform == "win32":
        return "windows"
    if Path("/run/systemd/system").exists():
        return "systemd"
    if Path("/sbin/openrc-run").exists() or Path("/run/openrc").exists():
        return "openrc"
    return "cron"


def install(st, init: str, user: str | None, pkg_dir: Path):
    init = detect() if init == "auto" else init
    if init == "launchd" and sys.platform != "darwin":
        raise SystemExit("launchd is macOS only")
    if init == "windows" and sys.platform != "win32":
        print("(writing the Windows files from a non-Windows machine: paths below are this machine's)\n")
    py, pkg, root = sys.executable, str(pkg_dir), str(st.root)
    st.root.mkdir(parents=True, exist_ok=True)
    st.identity()          # make sure the key exists before the service starts
    out = st.root / "service"
    out.mkdir(exist_ok=True)
    user = user or getpass.getuser()
    env = f"AT_NODE_HOME={root}"
    port = st.config()["port"]

    if init == "systemd":
        f = out / "ai-trader-node.service"
        f.write_text(f"""[Unit]
Description=AI paper trader compute node
After=network-online.target ollama.service
Wants=network-online.target

[Service]
User={user}
Environment={env} PYTHONUNBUFFERED=1 AT_NODE_QUIET=1
ExecStart={py} {pkg} serve
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
""")
        print(f"Wrote {f}\n  sudo cp {f} /etc/systemd/system/\n  sudo systemctl daemon-reload\n"
              f"  sudo systemctl enable --now ai-trader-node\nLogs: journalctl -u ai-trader-node -f")
    elif init == "openrc":
        f = out / "ai-trader-node"
        f.write_text(f"""#!/sbin/openrc-run
description="AI paper trader compute node"
supervisor=supervise-daemon
command="{py}"
command_args="{pkg} serve"
command_user="{user}"
output_log="{root}/node.log"
error_log="{root}/node.log"
respawn_delay=5
respawn_max=0
export {env} PYTHONUNBUFFERED=1 AT_NODE_QUIET=1

depend() {{
    need net
    after ollama
}}
""")
        f.chmod(0o755)
        print(f"Wrote {f}\n  sudo cp {f} /etc/init.d/\n  sudo rc-update add ai-trader-node default && "
              f"sudo rc-service ai-trader-node start\nLog: {root}/node.log")
    elif init == "cron":
        f = out / "ai-trader-node-run.sh"
        f.write_text(f"""#!/bin/sh
# keeps one compute node running; started by cron @reboot (flock: a second copy exits)
export {env} PYTHONUNBUFFERED=1 AT_NODE_QUIET=1
exec flock -n "{root}/.node.lock" sh -c 'while true; do "{py}" "{pkg}" serve >> "{root}/node.log" 2>&1; sleep 5; done'
""")
        f.chmod(0o755)
        print(f"Wrote {f}\n  (crontab -l 2>/dev/null; echo '@reboot {f}') | crontab -\n  {f} &      # start now\n"
              f"Log: {root}/node.log")
    elif init == "launchd":
        dest = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
        dest.parent.mkdir(parents=True, exist_ok=True)
        with open(dest, "wb") as fh:
            plistlib.dump({"Label": LABEL, "ProgramArguments": [py, pkg, "serve"],
                           "EnvironmentVariables": {"AT_NODE_HOME": root, "PYTHONUNBUFFERED": "1", "AT_NODE_QUIET": "1"},
                           "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 5,
                           "StandardOutPath": f"{root}/node.log", "StandardErrorPath": f"{root}/node.log"}, fh)
        uid = os.getuid()
        subprocess.run(["launchctl", "bootout", f"gui/{uid}/{LABEL}"], capture_output=True)
        r = subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(dest)], capture_output=True, text=True)
        print(f"Wrote {dest}" + (" and started it." if r.returncode == 0 else f"\n  launchctl failed: {r.stderr.strip()}") +
              f"\nLog: {root}/node.log\nStop: launchctl bootout gui/{uid}/{LABEL}\n"
              "Keep the Mac awake while it serves (on the charger): sudo pmset -c sleep 0 disksleep 0")
    elif init == "windows":
        pyw = str(Path(py).with_name("pythonw.exe")) if Path(py).with_name("pythonw.exe").exists() else py
        bat = out / "ai-trader-node.cmd"
        bat.write_text(f'@echo off\r\nset AT_NODE_HOME={root}\r\nset AT_NODE_QUIET=1\r\n'
                       f'"{pyw}" "{pkg}" serve >> "{root}\\node.log" 2>&1\r\n')
        print(f"Wrote {bat}\nIn an admin PowerShell:\n"
              f'  schtasks /Create /TN "AI trader compute node" /TR "\\"{bat}\\"" /SC ONLOGON /RL LIMITED /F\n'
              f'  New-NetFirewallRule -DisplayName "AI trader compute node" -Direction Inbound -Protocol TCP '
              f'-LocalPort {port} -Action Allow -Profile Private\n'
              f'  schtasks /Run /TN "AI trader compute node"\n'
              "It starts when you log in, like the Ollama app. Log: " + f"{root}\\node.log")
    else:
        raise SystemExit(f"unknown init {init}")
    print(f"\nNode fingerprint: {st.identity().fingerprint}  (port {port})")
