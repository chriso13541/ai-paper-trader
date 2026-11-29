"""Compute node for the AI paper trader. Copy this `computenode` folder to any machine with Ollama.

    pip install cryptography                 (the only dependency)
    python computenode init                  name it, pick the port (default 11500)
    python computenode serve                 run it (or: install-service)
    python computenode info                  fingerprint, trusted hosts, Ollama status
    python computenode pair [--minutes 10]   let one more trading host pair
    python computenode trust list | remove <name or fingerprint>
    python computenode install-service       start it at boot (systemd / OpenRC / cron / launchd / Windows)

The first trading host that pairs is trusted automatically (TOFU). After that, pairing is closed
until you run `pair` here. Ollama can stay on 127.0.0.1; only this service needs the network.
"""
import argparse
import json
import os
import socket
import sys
import time
from pathlib import Path

# runnable as `python path/to/computenode ...` as well as `python -m computenode ...`
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from computenode import protocol as P  # noqa: E402
from computenode.node import NodeServer, Ollama, State, __version__, home  # noqa: E402

HERE = Path(__file__).resolve().parent


def cmd_init(st: State, a):
    changes = {k: v for k, v in (("name", a.name), ("port", a.port), ("listen", a.listen), ("ollama", a.ollama)) if v}
    if changes:
        st.set_config(**changes)
    ident = st.identity()
    c = st.config()
    print(f"Node '{c['name']}' in {st.root}\n  listens on {c['listen']}:{c['port']}, Ollama at {c['ollama']}\n"
          f"  fingerprint {ident.fingerprint}")


def _ollama_line(c) -> str:
    try:
        code, v = Ollama(c["ollama"]).call("GET", "/api/version", timeout=3)
        _, tags = Ollama(c["ollama"]).call("GET", "/api/tags", timeout=5)
        ms = [m["name"] for m in json.loads(tags).get("models", [])]
        return f"Ollama {json.loads(v).get('version')} at {c['ollama']}: {', '.join(ms) or 'no models (ollama pull ...)'}"
    except Exception as e:
        return f"Ollama NOT reachable at {c['ollama']} ({type(e).__name__}). Start Ollama on this machine."


def cmd_info(st: State, a):
    ident, c = st.identity(), st.config()
    ip = _lan_ip()
    print(f"Node:        {c['name']}  (ai-trader-node {__version__})\n"
          f"Fingerprint: {ident.fingerprint}\n"
          f"Address:     http://{ip}:{c['port']}   (listening on {c['listen']})\n"
          f"Ollama:      {_ollama_line(c)}\n"
          f"Pairing:     " + {"first-use": "open: the first trading host to add this node is trusted",
                                "window": f"open until {time.strftime('%H:%M', time.localtime(c['pairing_until']))} (one host)",
                                None: "closed (run `pair` to let another host in)"}[st.pairing_open()])
    hosts = st.trusted()
    print(f"Trusted hosts ({len(hosts)}):" + ("" if hosts else " none yet"))
    for t in hosts:
        print(f"  {t['name']:<20} {t['fingerprint']}  added {t['added']} from {t['from']}")
    print(f"\nOn the trading host: Tools -> Compute servers -> Add, URL http://{ip}:{c['port']}\n"
          f"Check that the fingerprint the dashboard shows matches the one above.")


def cmd_pair(st: State, a):
    st.set_config(pairing_until=time.time() + 60 * a.minutes)
    print(f"Pairing open for {a.minutes} min, for one trading host. Add this node from the dashboard now.\n"
          f"Node fingerprint: {st.identity().fingerprint}")


def cmd_trust(st: State, a):
    if a.action == "remove":
        gone = st.remove_host(a.match or "")
        print("\n".join(f"Removed {t['name']} {t['fingerprint']}" for t in gone) or "No match.")
        return
    for t in st.trusted():
        print(f"{t['name']:<20} {t['fingerprint']}  added {t['added']} from {t['from']}")


def cmd_serve(st: State, a):
    srv = NodeServer(st)
    c = st.config()
    print(f"ai-trader-node {__version__} '{c['name']}' on {c['listen']}:{c['port']}  fingerprint {srv.ident.fingerprint}\n"
          f"{_ollama_line(c)}\nPairing: {st.pairing_open() or 'closed'}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


def _lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.0.2.1", 9))      # no packet is sent; just picks the outgoing interface
        return s.getsockname()[0]
    except Exception:
        return "this-machine"


def cmd_install_service(st: State, a):
    from computenode import service
    service.install(st, a.init, a.user, HERE)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="computenode", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--home", help=f"state folder (default {home()})")
    sub = ap.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("init", help="create the key and set name/port/Ollama URL")
    i.add_argument("--name"); i.add_argument("--port", type=int); i.add_argument("--listen")
    i.add_argument("--ollama", help="Ollama URL on this machine (default http://127.0.0.1:11434)")
    sub.add_parser("serve", help="run the node")
    sub.add_parser("info", help="fingerprint, address, trusted hosts, Ollama status")
    p = sub.add_parser("pair", help="let one more trading host pair")
    p.add_argument("--minutes", type=int, default=10)
    t = sub.add_parser("trust", help="list or remove trusted trading hosts")
    t.add_argument("action", choices=["list", "remove"], nargs="?", default="list")
    t.add_argument("match", nargs="?", help="host name or fingerprint (prefix ok)")
    s = sub.add_parser("install-service", help="start the node at boot")
    s.add_argument("--init", choices=["auto", "systemd", "openrc", "cron", "launchd", "windows"], default="auto")
    s.add_argument("--user", help="Linux: user to run as (default: you)")
    a = ap.parse_args(argv)
    st = State(Path(a.home) if a.home else None)
    {"init": cmd_init, "serve": cmd_serve, "info": cmd_info, "pair": cmd_pair, "trust": cmd_trust,
     "install-service": cmd_install_service}[a.cmd](st, a)


if __name__ == "__main__":
    main()
