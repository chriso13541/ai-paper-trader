"""`trader compute`, `trader models`, `trader model`: compute servers and AI models."""
from __future__ import annotations

from .. import compute
from ..db import DB
from .common import check_model, installed_models, LIVE_DB, parse_cash, parse_contrib
from .live import reset_live


def cmd_compute(cfg, args):
    """List / add / remove / switch compute servers and manage node keys."""
    act = args.action or "list"
    try:
        if act == "use":
            compute.set_active(args.name, cfg)
            print(f"Active compute server: {args.name}. Live checks use it from the next model call.")
        elif act == "add":
            if not (args.name and args.url):
                raise SystemExit("usage: python -m trader compute add NAME URL   e.g. compute add macbook http://192.168.1.217:11500")
            r = compute.add_server(args.name, args.url, args.note or "", cfg)
            if r["kind"] == "node":
                print(f"Paired with node '{r['node_name']}' as {r['name']}. Pinned its key (trust on first use):\n"
                      f"  {r['fingerprint']}\nCompare with `python computenode info` on that machine.")
            else:
                print(f"Added {r['name']} (Ollama {r['ollama_version']}). WARNING: {r['warning']}")
            if not compute.load_settings().get("active") and compute.active_name(cfg) == r["name"]:
                compute.set_active(r["name"], cfg)
        elif act == "remove":
            r = compute.remove_server(args.name, cfg)
            print(f"Removed {args.name}." + (" The node forgot this host too." if r["node_forgot_us"] else ""))
        elif act == "trust":
            r = compute.trust_new_key(args.name, args.url, cfg)   # 2nd positional = expected fingerprint (optional)
            print(f"{r['name']}: now trusting {r['new']} (was {r['old'] or 'nothing'}).")
        elif act == "prefer":
            if not args.name:
                raise SystemExit("usage: python -m trader compute prefer TASK SERVER   (TASK: research, review or plans; "
                                 "SERVER 'active' to clear)")
            srv = None if (args.url or "active") == "active" else args.url
            compute.set_preferred(args.name, srv, cfg)
            print(f"{compute.TASKS[args.name]} will go to {srv or 'the active server'} first.")
        elif act == "fallback":
            on = (args.name or "").lower() in ("on", "true", "yes", "1")
            compute.update_settings(fallback=on)
            print(f"Fallback {'on' if on else 'off'}.")
        elif act == "key":
            ident = compute.host_identity()
            print(f"This trading host's key: {ident.fingerprint}\n(nodes list it under `python computenode info`)")
            return
        elif act != "list":
            raise SystemExit(f"unknown action {act}")
    except (KeyError, ValueError, compute.NodeError) as e:
        raise SystemExit(e.args[0] if e.args else str(e))
    active = compute.active_name(cfg)
    sts = compute.all_status(cfg)
    print(f"\nCompute servers (fallback {'on' if compute.fallback_enabled(cfg) else 'off'}):" + ("" if sts else
          "  none yet.\n  On each machine with Ollama: python computenode serve   then here: python -m trader compute add NAME http://IP:11500"))
    for st in sts:
        mark = "*" if st["name"] == active else " "
        if st["key_changed"]:
            info = (f"KEY CHANGED: pinned {st['fingerprint']}, node now {st['new_fingerprint']}. "
                    f"If you reinstalled it: python -m trader compute trust {st['name']} {st['new_fingerprint']}")
        elif st["reachable"]:
            loaded = ", ".join(f"{m['name']} ({m['vram_gb']} GB)" for m in st["loaded"]) or "nothing loaded"
            info = f"online  Ollama {st['version']}, {st['models']} models, {st['latency_ms']} ms, {loaded}"
        else:
            info = f"OFFLINE {st['error']}"
        kind = "node " + (st["fingerprint"][:19] + "…" if st["fingerprint"] else "(unpaired)") if st["kind"] == "node" else "ollama (no auth)"
        uses = [compute.TASKS[t].lower() for t in compute.TASKS if compute.preferred(t, cfg) == st["name"]]
        print(f" {mark} {st['name']:<12} {st['url']:<30} {kind:<28} {info}" + (f"  [preferred for {', '.join(uses)}]" if uses else ""))
    if sts:
        print("\n* = active. Switch: compute use NAME   Add: compute add NAME URL   Remove: compute remove NAME")


def cmd_models(cfg, args):
    try:
        srv = compute.get(getattr(args, "compute", None), cfg)
    except KeyError as e:
        raise SystemExit(e.args[0])
    ms = installed_models(cfg, srv.name)
    print(f"compute server: {srv.name} ({srv.base})")
    if not ms:
        print("  It isn't reachable (or has no models). See `python -m trader compute`.")
        return
    live = DB(LIVE_DB).get_meta("model") if LIVE_DB.exists() else None
    print(f"config default: {cfg['ai']['model']}   live account: {live or '(config default)'}\n")
    for m in ms:
        tag = []
        if m["name"] == cfg["ai"]["model"]:
            tag.append("config default")
        if m["name"] == live:
            tag.append("live")
        print(f"  {m['name']:<28} {m['size_gb']:>5} GB  {m['params'] or '':>7}  {','.join(m['capabilities']):<34} {' / '.join(tag)}")


def cmd_model(cfg, args):
    """Show or set the live account's AI model (stored in the live run, not config.yaml)."""
    if not LIVE_DB.exists():
        reset_live(cfg, parse_cash(None, cfg), parse_contrib(None, cfg))
    db = DB(LIVE_DB)
    if args.clear:
        db.set_meta("model", None)
    elif args.set:
        check_model(cfg, args.set)
        db.set_meta("model", args.set)
    db.commit()
    m = db.get_meta("model")
    print(f"Live account AI model: {m or cfg['ai']['model'] + ' (config default)'}")
