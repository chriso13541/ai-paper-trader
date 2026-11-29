"""Command line entry point.

  python -m trader check                       # verify yfinance + Ollama
  python -m trader backtest [--no-ai] [--cash 25000 | --cash ai=5000 --cash rules=10000]
  python -m trader live                        # one check now (10:00 / 12:00 / 15:50 ET)
  python -m trader live --loop                 # stay running, do every check each weekday
  python -m trader live --reset --cash 5000    # archive live run, restart with new balances
  python -m trader install-schedule            # macOS launchd job for all checks
  python -m trader serve                       # dashboard at http://127.0.0.1:8050
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import os
import plistlib
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo

from . import compute
from .broker import Portfolio
from .config import CACHE_DIR, ROOT, RUNS_DIR, all_symbols, load_config
from .data import MarketData
from .db import DB, copy_db, remove_db
from .engine import BotRunner, contribution_label
from .llm import LLMReviewer
from .options import BacktestOptions, LiveOptions

log = logging.getLogger("trader")
ET = ZoneInfo("America/New_York")
LIVE_DB = RUNS_DIR / "live.db"
MARKET_OPEN, MARKET_CLOSE = dt.time(9, 30), dt.time(16, 0)


def _reviewer(cfg, anonymize: bool, model: str | None = None, required: bool = True):
    """Trade reviewer. `model` = a bot's own model (bots[].model in config.yaml) to A/B test models.
    required=True (backtests): stop if no compute server can run the model.
    required=False (live checks): carry on. The AI bot then fails safe at review time (no new trades),
    while rule-based exits and the rules bot run as normal."""
    ai = {**cfg["ai"], "model": model or cfg["ai"]["model"]}
    rv = LLMReviewer(ai, anonymize=anonymize)
    if not rv.available():
        where = ai.get("compute") or compute.active_name() or "no compute server configured"
        if required:
            log.error("No compute server can run %s right now (server: %s).\n"
                      "  Check `python -m trader compute`, run `ollama pull %s` on the compute server, or use --no-ai.",
                      ai["model"], where, ai["model"])
            sys.exit(2)
        log.warning("AI offline (%s on %s): the AI bot will skip new trades this check; exits still run.",
                    ai["model"], where)
    return rv


def installed_models(cfg, server: str | None = None) -> list[dict]:
    """Models installed on a compute server (default: the active one). [] if it's unreachable."""
    try:
        return compute.models(compute.get(server, cfg))
    except KeyError:
        return []


def with_model(cfg, model: str | None):
    """Copy of cfg whose default AI model is `model` (bots with their own `model:` keep it)."""
    if not model:
        return cfg
    return {**cfg, "ai": {**cfg["ai"], "model": model}}


def check_model(cfg, model: str | None, server: str | None = None):
    if not model:
        return
    try:
        srv = compute.get(server, cfg)
    except KeyError as e:
        raise SystemExit(e.args[0])
    names = [m["name"] for m in installed_models(cfg, srv.name)]
    if names and model not in names and f"{model}:latest" not in names:
        raise SystemExit(f"model '{model}' isn't installed on compute server '{srv.name}'. "
                         f"Installed: {', '.join(names)}  (on that machine: ollama pull {model})")


def pick_compute(cfg, name: str | None) -> str:
    """Validate a --compute name (default: the active server) and return it."""
    try:
        return compute.get(name, cfg).name
    except KeyError as e:
        raise SystemExit((e.args[0] if e.args else str(e)))


def with_compute(cfg, name: str | None):
    """Copy of cfg whose AI calls are pinned to compute server `name` (None = follow the active server)."""
    return {**cfg, "ai": {**cfg["ai"], "compute": name}} if name else cfg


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
        print(f" {mark} {st['name']:<12} {st['url']:<30} {kind:<28} {info}")
    if sts:
        print("\n* = active. Switch: compute use NAME   Add: compute add NAME URL   Remove: compute remove NAME")


def cmd_models(cfg, args):
    srv = compute.get(getattr(args, "compute", None), cfg)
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


def _narrator(cfg, anonymize: bool = False):
    """LLM used only for the plain-English plan. Missing Ollama just means no narrative."""
    rv = LLMReviewer(cfg["ai"], anonymize=anonymize)
    if rv.available():
        return rv
    log.warning("AI offline: skipping plan narratives")
    return None


def print_narrative(nar: dict | None, indent: str = "      "):
    if not nar:
        return
    print(f"{indent}📝 {nar.get('headline', '')}")
    for key, label in (("buying", "Buying"), ("selling", "Selling"), ("skipped", "Skipped")):
        for it in nar.get(key, []):
            print(f"{indent}   {label} {it.get('instrument')}: {it.get('why')}")
    for it in nar.get("holding", []):
        print(f"{indent}   Holding {it.get('instrument')}: {it.get('note')}")
    if nar.get("watching"):
        print(f"{indent}   Watching: {nar['watching']}")
    if nar.get("risk_note"):
        print(f"{indent}   Risk: {nar['risk_note']}")


# ---------------------------------------------------------------------------
# starting cash
def parse_cash(items: list[str] | None, cfg: dict) -> dict[str, float]:
    """Resolve each bot's starting cash.

    Priority: --cash name=amount  >  --cash amount  >  bots[].starting_cash  >  starting_cash
    """
    names = [b["name"] for b in cfg["bots"]]
    out = {b["name"]: float(b.get("starting_cash", cfg["starting_cash"])) for b in cfg["bots"]}
    per_bot = {}
    for item in items or []:
        for part in str(item).split(","):
            part = part.strip().replace("$", "").replace("_", "")
            if not part:
                continue
            if "=" in part:
                k, v = part.split("=", 1)
                if k not in names:
                    raise SystemExit(f"--cash: unknown bot '{k}' (bots: {', '.join(names)})")
                per_bot[k] = float(v)
            else:
                out = {n: float(part) for n in names}
    out.update(per_bot)
    for k, v in out.items():
        if v < 500:
            raise SystemExit(f"starting cash for {k} must be at least $500 (got {v:,.0f})")
    return out


FREQS = ("monthly", "biweekly", "weekly")


def usd(v: float) -> str:
    return f"{'-' if v < 0 else ''}${abs(v):,.2f}"


def parse_contrib(items: list[str] | None, cfg: dict, frequency: str | None = None,
                  day: int | None = None, base: dict | None = None) -> dict[str, dict]:
    """Resolve each bot's contribution schedule.

    Priority: --contribute name=amount > --contribute amount > `base` (e.g. what the live account
    already uses) > bots[].contribution > contributions in config.yaml.
    """
    g = cfg.get("contributions") or {}
    names = [b["name"] for b in cfg["bots"]]
    out = {}
    for b in cfg["bots"]:
        c = {"amount": float(g.get("amount", 0) or 0), "frequency": g.get("frequency", "monthly"),
             "day": int(g.get("day", 1) or 1)}
        if isinstance(b.get("contribution"), (int, float)):
            c["amount"] = float(b["contribution"])
        elif isinstance(b.get("contribution"), dict):
            c.update(b["contribution"])
        if base and b["name"] in base:
            c.update(base[b["name"]])
        out[b["name"]] = c
    for item in items or []:
        for part in str(item).split(","):
            part = part.strip().replace("$", "").replace("_", "")
            if not part:
                continue
            if "=" in part:
                k, v = part.split("=", 1)
                if k not in names:
                    raise SystemExit(f"--contribute: unknown bot '{k}' (bots: {', '.join(names)})")
                out[k]["amount"] = float(v)
            else:
                for n in names:
                    out[n]["amount"] = float(part)
    for c in out.values():
        if frequency:
            c["frequency"] = frequency
        if day:
            c["day"] = day
        if c["frequency"] not in FREQS:
            raise SystemExit(f"contribution frequency must be one of {', '.join(FREQS)}")
        if not 1 <= int(c["day"]) <= 31:
            raise SystemExit("contribution day must be 1-31")
        if c["amount"] < 0 or c["amount"] > 1_000_000:
            raise SystemExit("contribution amount must be between 0 and 1,000,000")
    return out


# ---------------------------------------------------------------------------
def cmd_check(cfg, args):
    ok = True
    try:
        md = MarketData.from_yfinance([cfg["benchmark"]], start=str(dt.date.today() - dt.timedelta(days=10)), live=True)
        print(f"[ok] yfinance: {cfg['benchmark']} last price {md.price(cfg['benchmark'], md.last_date()):.2f} "
              f"on {md.last_date().date()}")
    except Exception as e:
        ok = False
        print(f"[fail] yfinance: {e}")
    live_model = DB(LIVE_DB).get_meta("model") if LIVE_DB.exists() else None
    model = live_model or cfg["ai"]["model"]
    active = compute.active_name(cfg)
    for st in compute.all_status(cfg):
        tag = " (active)" if st["name"] == active else ""
        if not st["reachable"]:
            print(f"[{'fail' if tag else 'warn'}] compute {st['name']}{tag} {st['url']}: {st['error']}")
            ok = ok and not tag
            continue
        has = compute.has_model(compute.get(st["name"], cfg), model, max_age=0)
        print(f"[{'ok' if has else 'warn'}] compute {st['name']}{tag} {st['url']}: Ollama {st['version']}, "
              f"{st['latency_ms']} ms, " + (f"{model} ready" if has else f"no {model} (on that machine: ollama pull {model})"))
        if tag and not has:
            ok = False
    if not compute.available(model, cfg=cfg):
        print(f"[fail] no compute server can run {model} right now: the AI bot would skip new trades")
    sys.exit(0 if ok else 1)


# ---------------------------------------------------------------------------
CLASSIC_EXITS = {"trend_exit_buffer": 0.0, "trend_exit_confirm_days": 1, "reentry_cooldown_days": 0}


def backtest_variant(cfg, options=None, exit_rules=None) -> tuple[dict, dict]:
    """Apply the backtest-only switches (options on/off, current vs classic exit rules).
    Returns (cfg for this run, a description saved with the run)."""
    bt = cfg.get("backtest", {})
    options = bt.get("options", True) if options is None else options
    exit_rules = exit_rules or bt.get("exit_rules", "current")
    if exit_rules not in ("current", "classic"):
        raise SystemExit("exit rules must be 'current' or 'classic'")
    cfg = {**cfg, "options": {**cfg["options"]}, "tactical": {**cfg["tactical"]}}
    if not options:
        cfg["options"]["enabled"] = False
    if exit_rules == "classic":
        cfg["tactical"].update(CLASSIC_EXITS)
    from .strategy import tactical_rules
    tr = tactical_rules(cfg)
    return cfg, {"options": bool(cfg["options"].get("enabled", True)), "exit_rules": exit_rules,
                 "trend_exit_buffer": tr["buffer"], "trend_exit_confirm_days": tr["confirm"],
                 "reentry_cooldown_days": tr["cooldown"],
                 "min_confidence": float(cfg["ai"].get("min_confidence", 0) or 0)}


def variant_label(v: dict | None) -> str:
    if not v:
        return ""
    bits = []
    if not v.get("options", True):
        bits.append("no options")
    bits.append("classic exits" if v.get("exit_rules") == "classic" else
                f"exit {v['trend_exit_buffer']:.0%}/{v['trend_exit_confirm_days']}d, cool-down {v['reentry_cooldown_days']}d")
    if v.get("min_confidence"):
        bits.append(f"min confidence {v['min_confidence']:.2f}")
    return ", ".join(bits)


def _alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except (PermissionError, ValueError, TypeError):
        return True


def run_backtest(cfg, start, end, name=None, no_ai=False, synthetic=False, cash=None, contrib=None, model=None,
                 options=None, exit_rules=None, server=None):
    server = None if no_ai else pick_compute(cfg, server)   # pinned for the whole run (fallback still applies)
    if model and not no_ai:
        check_model(cfg, model, server)
    cfg = with_compute(with_model(cfg, model), server)
    cfg, variant = backtest_variant(cfg, options, exit_rules)
    syms = all_symbols(cfg)
    md = (MarketData.synthetic(syms, start, end) if synthetic
          else MarketData.from_yfinance(syms, start, end, cache_dir=CACHE_DIR))
    opts = BacktestOptions(md, r=cfg["backtest"]["risk_free_rate"], spread_pct=cfg["risk"]["option_spread_pct"])
    cash_map = cash or parse_cash(None, cfg)
    contrib_map = contrib or parse_contrib(None, cfg)

    name = name or f"backtest_{start}_{end}{'_synthetic' if synthetic else ''}"
    path = RUNS_DIR / f"{name}.db"
    if path.exists():
        try:     # don't pull the file out from under a backtest of the same name that's still going
            old = DB(path)
            pid, status = old.get_meta("pid"), old.get_meta("status")
            old.con.close()
        except Exception:
            pid, status = None, None
        if status == "running" and pid and pid != os.getpid() and _alive(pid):
            raise SystemExit(f"A backtest named '{name}' is still running (pid {pid}). Stop it first "
                             "(Tools -> Running now -> Stop) or pick another name.")
    remove_db(path)          # an earlier run with this name: drop it with its -wal/-shm files
    db = DB(path)
    for k, v in {"mode": "backtest", "start": start, "end": end, "synthetic": bool(synthetic),
                 "contributions": contrib_map, "model": None if no_ai else cfg["ai"]["model"],
                 "variant": variant, "compute": server, "config": cfg, "status": "running"}.items():
        db.set_meta(k, v)
    db.commit()

    nar = None
    if cfg["ai"].get("narrate_in_backtest") and not no_ai:
        nar = _narrator(cfg, anonymize=cfg["ai"].get("anonymize_in_backtest", True))
    runners = []
    for b in cfg["bots"]:
        if no_ai and b["use_ai"]:
            continue
        rv = _reviewer(cfg, cfg["ai"].get("anonymize_in_backtest", True), b.get("model")) if b["use_ai"] else None
        runners.append(BotRunner(b["name"], b["use_ai"], cfg, md, opts, db, rv,
                                 starting_cash=cash_map[b["name"]], narrator=nar,
                                 contribution=contrib_map[b["name"]]))

    days = md.trading_days(start, end)
    if not days:
        log.error("no trading days in range")
        sys.exit(1)
    bench = cfg["benchmark"]
    bench0 = md.price(bench, days[0])
    every = max(1, int(cfg["backtest"]["decide_every_days"]))
    t0 = time.time()
    print(f"Backtesting {len(days)} trading days -> {path.name}")
    print(f"  rules: {variant_label(variant)}")
    if server:
        print(f"  AI on compute server: {server} ({compute.get(server, cfg).base})"
              + (", falls back to others if it's unreachable" if compute.fallback_enabled(cfg) else ""))
    for r in runners:
        c = contribution_label(r.contribution)
        print(f"  {r.name}: starting with ${r.starting_cash:,.2f}{' (AI review)' if r.use_ai else ''}"
              f"{'' if c == 'none' else ', contributing ' + c}")
    db.set_meta("pid", os.getpid())

    def _stop(signum, frame):  # dashboard "Stop" button / Ctrl-C: keep what's done, mark it stopped
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, _stop)
    try:
        for i, d in enumerate(days):
            decision = (i % every == 0)
            bpx = md.price(bench, d)
            ratio = bpx / bench0
            for r in runners:
                r.step(d, decision, bpx, narrate=decision)
            if decision or i == len(days) - 1:
                db.set_meta("progress", {"done": i + 1, "total": len(days), "date": str(d.date()),
                                         "elapsed_s": round(time.time() - t0)})
            db.commit()
            if decision and (i // every) % 10 == 0:
                line = "  ".join(f"{r.name}={r.pf.twr - 1:+.1%}" for r in runners)
                print(f"  {d.date()}  {line}  {bench}={ratio - 1:+.1%}  ({time.time() - t0:.0f}s)", flush=True)
    except KeyboardInterrupt:
        db.set_meta("status", "stopped")
        db.score_decisions(md)
        db.store_price_history(md, start, end)
        db.commit()
        where = f" at {d.date()}" if "d" in locals() else ""
        print(f"\nStopped{where}. Partial results kept in {path.name}.")
        return
    n = db.score_decisions(md)
    db.store_price_history(md, start, end)
    db.set_meta("status", "done")
    db.commit()
    print("\nFinal:")
    for r in runners:
        eq = r.pf.equity()
        put_in = f"${r.pf.deposits:,.0f} put in" if r.pf.deposits != r.starting_cash else f"${r.starting_cash:,.0f}"
        print(f"  {r.name:>10}: {put_in} -> ${eq:,.2f}  (gain {usd(eq - r.pf.deposits)}, "
              f"time-weighted return {r.pf.twr - 1:+.2%})")
    print(f"  {bench + ' hold':>10}: {ratio - 1:+.2%}")
    print(f"Scored {n} decisions. View: python -m trader serve")


def cmd_backtest(cfg, args):
    run_backtest(cfg, args.start or cfg["backtest"]["start"], args.end or cfg["backtest"]["end"],
                 name=args.name, no_ai=args.no_ai, synthetic=args.synthetic, cash=parse_cash(args.cash, cfg),
                 contrib=parse_contrib(args.contribute, cfg, args.contribute_frequency, args.contribute_day),
                 model=args.model, options=False if args.no_options else None, exit_rules=args.exit_rules,
                 server=args.compute)


def cmd_replay(cfg, args):
    from .replay import replay
    server = pick_compute(cfg, args.compute)
    check_model(cfg, args.model, server)
    replay(cfg, args.run, args.model, bot=args.bot, limit=args.limit, server=server)


# ---------------------------------------------------------------------------
# live
def checks(cfg) -> list[dict]:
    out = []
    for c in cfg["live"]["checks"]:
        hh, mm = map(int, c["time"].split(":"))
        out.append({**c, "t": dt.time(hh, mm)})
    return sorted(out, key=lambda c: c["t"])


def match_check(cfg, now: dt.datetime) -> dict:
    """Which configured check does a run at `now` (ET) belong to?"""
    win = cfg["live"].get("window_minutes", 45)
    cs = checks(cfg)
    best = min(cs, key=lambda c: abs((now - now.replace(hour=c["t"].hour, minute=c["t"].minute)).total_seconds()))
    off = abs((now - now.replace(hour=best["t"].hour, minute=best["t"].minute)).total_seconds()) / 60
    if off <= win:
        return best
    # manual run between checks: treat as end-of-day only if it's after the last check
    return {"time": now.strftime("%H:%M"), "label": "manual check",
            "close": now.time() >= cs[-1]["t"]}


def reset_live(cfg, cash_map: dict[str, float], contrib_map: dict | None = None) -> Path | None:
    """Archive the current live run (kept for the dashboard) and start fresh balances."""
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    archived = None
    if LIVE_DB.exists():
        archived = RUNS_DIR / f"live_archived_{dt.datetime.now(ET):%Y%m%d_%H%M%S}.db"
        shutil.move(LIVE_DB, archived)
    db = DB(LIVE_DB)
    db.set_meta("mode", "live")
    db.set_meta("config", cfg)
    db.set_meta("contributions", contrib_map or parse_contrib(None, cfg))
    for b in cfg["bots"]:
        db.add_bot(b["name"], b["use_ai"], cash_map[b["name"]], cfg["ai"]["model"] if b["use_ai"] else None)
    db.commit()
    return archived


def live_once(cfg, args, check: dict | None = None, db_path: Path = LIVE_DB, preview: bool = False):
    """One check: load data once, research once, then trade the main live account and every
    active forward test (each with its own balances and end date)."""
    now = dt.datetime.now(ET)
    if not args.force and not preview:
        if now.weekday() >= 5:
            print("Weekend - market closed, nothing to do.")
            return
        if not (MARKET_OPEN <= now.time() <= dt.time(16, 15)):
            print(f"{now:%H:%M} ET is outside market hours (9:30-16:00). Use --force to run anyway.")
            return
    check = check or ({"time": now.strftime("%H:%M"), "label": "preview (not a real trade, live account untouched)",
                       "close": True} if preview else match_check(cfg, now))

    syms = all_symbols(cfg)
    md = MarketData.from_yfinance(syms, start=str(now.date() - dt.timedelta(days=30)), live=True)
    last = md.last_date().date()
    if last != now.date() and not args.force and not preview:
        print(f"No price bar for {now.date()} (latest {last}) - market holiday? Skipping.")
        return
    as_of = md.last_date()
    ts = f"{last.isoformat()} {now:%H:%M}" if not preview else f"{last.isoformat()} preview"
    opts = LiveOptions(md, r=cfg["backtest"]["risk_free_rate"])

    if not db_path.exists():
        reset_live(cfg, parse_cash(getattr(args, "cash", None), cfg),
                   parse_contrib(getattr(args, "contribute", None), cfg))
        if preview:
            shutil.move(LIVE_DB, db_path)
    main = DB(db_path)
    cfg = with_model(cfg, main.get_meta("model"))   # set from the dashboard or `trader model --set`
    main.set_meta("config", cfg)
    if preview:
        main.set_meta("mode", "preview")
        main.set_meta("preview_of", str(last))

    print(f"== {ts} ET · {check['label']}" + (f" · using prices from {last}" if last != now.date() else ""))
    nar = _narrator(cfg) if cfg["ai"].get("narrate", True) and not args.no_ai else None
    notes, research = run_research_step(cfg, args, main, md, as_of, ts, check, preview, have_llm=nar is not None)

    accounts = [("Live account" if not preview else "Preview", main)]
    if not preview:
        for name, fdb in active_forwards(last):
            accounts.append((f"Forward test '{name}'", fdb))
            if research and research.get("notes"):
                fdb.save_research(ts, check["label"].split(":")[0], cfg["ai"]["model"], research, md, as_of)
    for title, db in accounts:
        if len(accounts) > 1:
            print(f"  -- {title}")
        run_account(with_model(cfg, db.get_meta("model")) if db is not main else cfg,
                    args, db, md, opts, as_of, ts, check, notes, nar)
        db.store_prices(md, as_of)
        db.commit()


def run_account(cfg, args, db, md, opts, as_of, ts, check, notes, nar):
    """Trade one live-data account (main live, preview copy, or a forward test)."""
    bpx = md.price(cfg["benchmark"], as_of)
    if db.get_meta("start") is None:
        db.set_meta("start", str(pd_date(as_of)))
        db.set_meta("bench_price0", bpx)
    ratio = bpx / db.get_meta("bench_price0")
    stored_cash = {r["name"]: r["starting_cash"] for r in db.con.execute("SELECT name, starting_cash FROM bots")}
    default_cash = parse_cash(None, cfg)
    contrib_map = parse_contrib(None, cfg, base=db.get_meta("contributions") or {})
    only = db.get_meta("bots")  # forward tests can run a subset of bots
    for b in cfg["bots"]:
        if (args.no_ai and b["use_ai"]) or (only and b["name"] not in only):
            continue
        st = db.load_state(b["name"])
        pf = Portfolio.from_dict(st) if st else None
        rv = _reviewer(cfg, anonymize=False, model=b.get("model"), required=False) if b["use_ai"] else None
        r = BotRunner(b["name"], b["use_ai"], cfg, md, opts, db, rv, portfolio=pf, fetch_news=notes is None,
                      starting_cash=stored_cash.get(b["name"], default_cash[b["name"]]), narrator=nar,
                      contribution=contrib_map[b["name"]])
        if b["use_ai"]:
            r.research = notes
        res = r.step(as_of, True, bpx, ts=ts, check=f"{check['label']} ({check['time']} ET)",
                     end_of_day=bool(check.get("close")))
        db.commit()
        if res.get("deposited"):
            print(f"   {res['bot']}: + ${res['deposited']:,.2f} contribution deposited")
        print(f"   {res['bot']}: ${res['equity']:,.2f} (gain {usd(res['equity'] - res['deposits'])}, "
              f"return {res['twr'] - 1:+.2%}), {res['executed']}/{res['proposals']} proposals executed")
        if res.get("market_view"):
            print(f"      AI view: {res['market_view']}")
        print_narrative(res.get("narrative"))
    n = db.score_decisions(md)
    n2 = db.score_opinions(md)
    if n or n2:
        print(f"   Scored {n} older decisions and {n2} research opinions against what happened next.")
    print(f"   {cfg['benchmark']} since start: {ratio - 1:+.2%}")


def pd_date(as_of) -> dt.date:
    import pandas as pd
    return pd.Timestamp(as_of).date()


# ---------------------------------------------------------------------------
# forward tests: extra named runs on live data, each with its own balances and end date
FWD_RE = r"^[A-Za-z0-9_\-]{1,40}$"


def fwd_path(name: str) -> Path:
    return RUNS_DIR / f"fwd_{name}.db"


def create_forward(cfg, name: str, end: dt.date, cash_map: dict, contrib_map: dict,
                   bots: list[str] | None = None, model: str | None = None) -> Path:
    check_model(cfg, model)
    import re
    if not re.match(FWD_RE, name):
        raise SystemExit("forward test name: letters, numbers, - and _ only (max 40)")
    today = dt.datetime.now(ET).date()
    if end < today:
        raise SystemExit("end date is in the past")
    path = fwd_path(name)
    if path.exists():
        raise SystemExit(f"a forward test named '{name}' already exists")
    names = [b["name"] for b in cfg["bots"]]
    bots = bots or names
    if set(bots) - set(names):
        raise SystemExit(f"unknown bots: {set(bots) - set(names)}")
    db = DB(path)
    for k, v in {"mode": "forward", "name": name, "end_date": end.isoformat(), "created": today.isoformat(),
                 "status": "active", "bots": bots, "contributions": contrib_map, "config": cfg,
                 "model": model}.items():
        db.set_meta(k, v)
    for b in cfg["bots"]:
        if b["name"] in bots:
            db.add_bot(b["name"], b["use_ai"], cash_map[b["name"]],
                       (b.get("model") or model or cfg["ai"]["model"]) if b["use_ai"] else None)
    db.commit()
    return path


def list_forwards() -> list[dict]:
    out = []
    for p in sorted(RUNS_DIR.glob("fwd_*.db")):
        db = DB(p)
        out.append({"name": db.get_meta("name") or p.stem[4:], "run": p.stem, "status": db.get_meta("status"),
                    "end_date": db.get_meta("end_date"), "created": db.get_meta("created"),
                    "start": db.get_meta("start"), "bots": db.get_meta("bots"),
                    "contributions": db.get_meta("contributions")})
        db.con.close()
    return out


def active_forwards(today: dt.date):
    """Forward tests that should trade today; ones past their end date are marked finished."""
    for p in sorted(RUNS_DIR.glob("fwd_*.db")):
        db = DB(p)
        name = db.get_meta("name") or p.stem[4:]
        if db.get_meta("status") != "active":
            continue
        end = dt.date.fromisoformat(db.get_meta("end_date"))
        if today > end:
            db.set_meta("status", "finished")
            db.set_meta("finished_on", end.isoformat())
            db.commit()
            print(f"  -- Forward test '{name}' finished on {end} (results kept)")
            continue
        yield name, db


def stop_forward(name: str) -> None:
    p = fwd_path(name)
    if not p.exists():
        raise SystemExit(f"no forward test named '{name}'")
    db = DB(p)
    today = dt.datetime.now(ET).date().isoformat()
    db.set_meta("status", "finished")
    db.set_meta("finished_on", today)
    if (db.get_meta("end_date") or today) > today:
        db.set_meta("end_date", today)
    db.commit()


def cmd_forward(cfg, args):
    if args.action == "start":
        if not args.name or not args.end:
            raise SystemExit("usage: trader forward start NAME --end YYYY-MM-DD [--cash ..] [--contribute ..] [--bots ai,rules]")
        bots = [b.strip() for b in args.bots.split(",")] if args.bots else None
        path = create_forward(cfg, args.name, dt.date.fromisoformat(args.end), parse_cash(args.cash, cfg),
                              parse_contrib(args.contribute, cfg, args.contribute_frequency, args.contribute_day), bots,
                              model=args.model)
        print(f"Forward test '{args.name}' created ({path.name}). It trades at every live check through {args.end}.")
    elif args.action == "stop":
        stop_forward(args.name)
        print(f"Forward test '{args.name}' stopped. Its results stay in the dashboard.")
    else:
        fw = list_forwards()
        if not fw:
            print("No forward tests. Start one: python -m trader forward start NAME --end 2026-12-31 --cash 5000")
        for f in fw:
            print(f"{f['name']:<20} {f['status']:<9} {f.get('start') or 'not started':<12} -> {f['end_date']}  bots: {', '.join(f['bots'] or [])}")


def run_research_step(cfg, args, db, md, as_of, ts, check, preview, have_llm) -> dict | None:
    """AI research before the bots run. Returns the notes (or None if off/unavailable/failed)."""
    from .research import ResearchDesk, Sources, focus_tickers
    rcfg = cfg.get("research") or {}
    if not rcfg.get("enabled") or args.no_ai or not have_llm or not any(b["use_ai"] for b in cfg["bots"]):
        return None, None
    full = preview or check.get("time") in rcfg.get("full_checks", ["10:00"])
    budget = int(rcfg.get("max_tool_calls_full" if full else "max_tool_calls_update", 6 if full else 3))
    pfs = [Portfolio.from_dict(st) for b in cfg["bots"] if b["use_ai"] and (st := db.load_state(b["name"]))]
    if not preview:  # forward tests' holdings deserve research too
        for p in RUNS_DIR.glob("fwd_*.db"):
            fdb = DB(p)
            if fdb.get_meta("status") == "active":
                pfs += [Portfolio.from_dict(st) for b in cfg["bots"] if b["use_ai"] and (st := fdb.load_state(b["name"]))]
    tickers = focus_tickers(cfg, md, as_of, pfs, int(rcfg.get("focus_max_tickers", 10)))
    print(f"   🔎 Research ({'deep' if full else 'quick update'}, up to {budget} lookups): {', '.join(tickers)}")
    desk = ResearchDesk(cfg["ai"], rcfg)
    res = desk.run(Sources(md, as_of, int(rcfg.get("news_lookback_days", 7))), tickers,
                   db.previous_opinions(), budget, f"{check['label']} ({check['time']} ET)")
    db.save_research(ts, check["label"].split(":")[0], cfg["ai"]["model"], res, md, as_of)
    db.commit()
    notes = res.get("notes")
    if not notes:
        print(f"      research failed ({res.get('error')}); the reviewer falls back to raw headlines")
        return None, res
    m = notes.get("market") or {}
    print(f"      Looked up: {', '.join(t['tool'] + '(' + ', '.join(str(v) for v in t['args'].values()) + ')' for t in res['trail']) or 'baseline only'}"
          f"  [{res['latency_s']}s]")
    print(f"      Market: {m.get('stance', '?')}: {m.get('summary', '')}")
    for n in notes["tickers"]:
        if n.get("changed_from_last"):
            print(f"      ↺ {n['ticker']} now {n['stance']} ({n['conviction']:.2f}): {n.get('change_reason', '')}")
    return notes, res


def _pctf(v) -> str:
    return "?" if v is None else f"{v:+.1%}"


def cmd_research(cfg, args):
    """Run the AI research step right now, without trading: same news sources, model and prompts as a
    live check. Saved to the live account's Research tab as a "Manual refresh", and printed in full so
    you can see exactly what the model had to work with."""
    from .research import ResearchDesk, Sources, baseline_packet, focus_tickers
    if not LIVE_DB.exists():
        raise SystemExit("No live account yet. Run `python -m trader preview` (or wait for the first live check) first.")
    rcfg = cfg.get("research") or {}
    db = DB(LIVE_DB)
    cfg = with_model(cfg, db.get_meta("model"))
    now = dt.datetime.now(ET)
    try:
        md = MarketData.from_yfinance(all_symbols(cfg), start=str(now.date() - dt.timedelta(days=30)), live=True)
        as_of, last = md.last_date(), md.last_date().date()
    except Exception as e:
        raise SystemExit(f"Couldn't get prices from Yahoo Finance ({type(e).__name__}). Check the internet connection, "
                         "or run `python -m trader news` to see which Yahoo source fails.")
    if args.tickers:
        tickers = [t.strip().upper() for t in args.tickers.split(",") if t.strip()][:12]
    else:
        pfs = [Portfolio.from_dict(st) for b in cfg["bots"] if b["use_ai"] and (st := db.load_state(b["name"]))]
        tickers = focus_tickers(cfg, md, as_of, pfs, int(rcfg.get("focus_max_tickers", 10)))
    budget = int(rcfg.get("max_tool_calls_update" if args.quick else "max_tool_calls_full", 3 if args.quick else 8))
    srv = compute.available(cfg["ai"]["model"])
    if not srv:
        raise SystemExit(f"No compute server can run {cfg['ai']['model']} right now (python -m trader compute).")
    print(f"Research refresh · {cfg['ai']['model']} on {srv.name} · {'quick' if args.quick else 'deep'}, up to {budget} lookups"
          f" · prices as of {last}\nTickers: {', '.join(tickers)}\n")
    src = Sources(md, as_of, int(rcfg.get("news_lookback_days", 7)))

    print("== What the model is handed up front (baseline packet)")
    pk = baseline_packet(src, tickers)          # cached in `src`, so the run below reuses it
    mk = pk["market"]
    for name in ("S&P 500", "Nasdaq-100", "Russell 2000"):
        v = mk.get(name) or {}
        if v:
            print(f"   {name}: " + ", ".join(f"{k} {x:+.1%}" if isinstance(x, float) and k.startswith("ret") else f"{k} {x}"
                                               for k, x in v.items()))
    for name in ("VIX (fear gauge)", "10y Treasury yield x10"):
        v = mk.get(name) or {}
        print(f"   {name}: {v.get('error') or v.get('level')}")
    print(f"   Market headlines: {len(mk.get('headlines') or [])}")
    for h in (mk.get("headlines") or [])[:3]:
        print(f"      · {h.get('title')}")
    for t, d in pk["tickers"].items():
        pr = d.get("price") or {}
        hl = d.get("headlines") or []
        print(f"   {t}: price {pr.get('price', pr.get('error', '?'))}, 5d {_pctf(pr.get('ret_5d'))}, "
              f"next earnings {(d.get('earnings') or {}).get('next_earnings') or '?'}, {len(hl)} headline(s)")
        for h in hl:
            print(f"      · {h.get('published') or '?'} {h.get('title')}")

    print("\n== Research (the model picks what else to look up, then writes its notes)")
    desk = ResearchDesk(cfg["ai"], rcfg)
    ts = f"{last.isoformat()} {now:%H:%M}"
    res = desk.run(src, tickers, db.previous_opinions(), budget, f"manual refresh ({now:%H:%M} ET)")
    res["packet"] = pk
    db.save_research(ts, "Manual refresh", cfg["ai"]["model"], res, md, as_of)
    db.commit()
    for t in res.get("trail") or []:
        print(f"   🔎 {t['tool']}({', '.join(f'{k}={v}' for k, v in t['args'].items())}) -> "
              f"{'ok' if t['ok'] else 'FAILED'}, {t.get('items', 0)} item(s)")
        for line in (t.get("preview") or [])[:4]:
            print(f"        {line}")
    if not res.get("trail"):
        print("   (no extra lookups: it worked from the baseline packet only)")
    notes = res.get("notes")
    if not notes:
        raise SystemExit(f"\nResearch failed: {res.get('error')}")
    m = notes.get("market") or {}
    print(f"\n== Its view  [{res['latency_s']}s]" + (f"  (partial: {res['error']})" if res.get("error") else ""))
    print(f"   Market: {m.get('stance', '?').upper()}: {m.get('summary', '')}")
    for n in notes["tickers"]:
        ch = f"  ↺ changed: {n.get('change_reason')}" if n.get("changed_from_last") else ""
        print(f"   {n['ticker']:<6} {n['stance']:<8} {n['conviction']:.2f}  {n.get('summary', '')}{ch}")
    print("\nSaved to the live account's Research tab as 'Manual refresh'. No trades were made.")


def cmd_news(cfg, args):
    """Test every research source against Yahoo right now and say plainly what works."""
    import yfinance as yf
    from .research import Sources
    tickers = [t.upper() for t in (args.tickers or [cfg["benchmark"], cfg["tactical"]["watchlist"][0]])]
    look = int(cfg.get("research", {}).get("news_lookback_days", 7))
    print(f"yfinance {yf.__version__}, news lookback {look} days, tickers: {', '.join(tickers)}\n")
    try:
        md = MarketData.from_yfinance(sorted(set(tickers) | {cfg["benchmark"]}),
                                      start=str(dt.date.today() - dt.timedelta(days=30)), live=True)
        print(f"[ok]   prices: {cfg['benchmark']} {md.price(cfg['benchmark'], md.last_date()):.2f} "
              f"on {md.last_date().date()}")
    except Exception as e:
        print(f"[FAIL] prices: {type(e).__name__}: {e}")
        md = MarketData.synthetic(tickers, str(dt.date.today() - dt.timedelta(days=30)), str(dt.date.today()))
    src = Sources(md, pd_date(dt.date.today()), look)
    working = 0
    for t in tickers:
        try:
            raw = yf.Ticker(t).get_news(count=10) or []
            newest = max(((it.get("content") or it).get("pubDate") or "" for it in raw), default="")
            raw_txt = f"{len(raw)} from Yahoo" + (f", newest {newest[:16]}" if newest else "")
        except Exception as e:
            raw, raw_txt = [], f"Yahoo error {type(e).__name__}: {str(e)[:120]}"
        r = src.get_news(t)
        arts = r.get("articles", [])
        working += bool(arts)
        tag = "ok" if arts else "FAIL"
        print(f"[{tag:<4}] news {t}: {len(arts)} usable ({raw_txt[:160]})"
              + (f"  {r['error'][:120]}" if r.get("error") and "error" not in raw_txt else ""))
        for a in arts[:2]:
            print(f"         {a.get('published') or '?':<16} {a['title'][:90]}")
        if raw and not arts:
            print("         Yahoo returned items but none were usable: all older than the lookback, or a new format")
    s2 = src.search_news("stock market today")
    print(f"[{'ok' if s2.get('articles') else 'FAIL':<4}] market headlines: {len(s2.get('articles', []))}"
          + (f"  {s2['error']}" if s2.get("error") else ""))
    e = src.get_earnings(tickers[-1])
    print(f"[{'FAIL' if e.get('error') else 'ok':<4}] earnings {tickers[-1]}: "
          + (e.get("error") or f"next {e.get('next_earnings')}"))
    a = src.get_analyst_actions(tickers[-1])
    print(f"[{'FAIL' if a.get('error') else 'ok':<4}] analyst actions {tickers[-1]}: "
          + (a.get("error") or f"{len(a.get('actions', []))} in 30 days"))
    m = src.get_market_overview()
    vix = m.get("VIX (fear gauge)", {})
    print(f"[{'FAIL' if vix.get('error') else 'ok':<4}] VIX: {vix.get('error') or vix.get('level')}")
    if not working:
        print("\nNo news at all. If the errors mention 429 / Too Many Requests, Yahoo is rate-limiting this IP: "
              "wait an hour and try again. Otherwise update yfinance: pip install -U yfinance")
        sys.exit(1)
    print("\nNews sources are working. Full dry run of a live check (AI + research, live balances untouched): "
          "python -m trader preview")


def cmd_preview(cfg, args):
    """Run one check right now on a COPY of the live account. Works any time, even with the market closed."""
    path = RUNS_DIR / "preview.db"
    if LIVE_DB.exists():
        copy_db(LIVE_DB, path)
    else:
        remove_db(path)
    args.force = True
    live_once(cfg, args, db_path=path, preview=True)
    print("\nPreview saved as run 'preview' in the dashboard. The live account was not changed.")


def cmd_export(cfg, args):
    from .export import export_run
    runs = sorted(RUNS_DIR.glob("*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not runs:
        raise SystemExit("no runs yet")
    names = args.runs or ([r.stem for r in runs] if args.all else [runs[0].stem])
    for n in names:
        p = export_run(n, Path(args.out) if args.out else None)
        print(f"{n} -> {p}  ({p.stat().st_size / 1024:.0f} KB)")
    print("Upload the .zip to the chat. SUMMARY.md inside is the quick read; the CSVs have every row.")


def set_live_contributions(cfg, contrib_map: dict[str, dict]) -> dict:
    """Change the live account's contribution schedule without resetting it."""
    if not LIVE_DB.exists():
        reset_live(cfg, parse_cash(None, cfg), contrib_map)
        return contrib_map
    db = DB(LIVE_DB)
    db.set_meta("contributions", contrib_map)
    db.commit()
    return contrib_map


def cmd_contribution(cfg, args):
    current = DB(LIVE_DB).get_meta("contributions") if LIVE_DB.exists() else None
    if not (args.set or args.frequency or args.day):
        c = parse_contrib(None, cfg, base=current or {})
        for k, v in c.items():
            print(f"{k}: {contribution_label(v)}")
        print("Change with: python -m trader contribution --set 300  (or --set ai=300, --frequency biweekly)")
        return
    new = parse_contrib(args.set, cfg, args.frequency, args.day, base=current or {})
    set_live_contributions(cfg, new)
    for k, v in new.items():
        print(f"{k}: {contribution_label(v)}")
    print("Saved to the live account. It takes effect at the next check.")


def cmd_live(cfg, args):
    if args.reset:
        cash = parse_cash(args.cash, cfg)
        contrib = parse_contrib(args.contribute, cfg, args.contribute_frequency, args.contribute_day)
        arch = reset_live(cfg, cash, contrib)
        print("Live bots reset: " + ", ".join(f"{k} ${v:,.2f} (contributions: {contribution_label(contrib[k])})"
                                              for k, v in cash.items()))
        if arch:
            print(f"Previous live run archived as {arch.name} (still viewable in the dashboard).")
        return
    if not args.loop:
        return live_once(cfg, args)
    cs = checks(cfg)
    print("Looping. Checks each weekday (ET): " + ", ".join(c["time"] for c in cs) + ". Ctrl-C to stop.")
    while True:
        now = dt.datetime.now(ET)
        upcoming = []
        for add in range(0, 8):
            day = now.date() + dt.timedelta(days=add)
            if day.weekday() >= 5:
                continue
            for c in cs:
                t = dt.datetime.combine(day, c["t"], tzinfo=ET)
                if t > now:
                    upcoming.append((t, c))
        t, c = min(upcoming, key=lambda x: x[0])
        print(f"next: {t:%a %Y-%m-%d %H:%M} ET ({c['label'].split(':')[0]})", flush=True)
        time.sleep(max(1, (t - dt.datetime.now(ET)).total_seconds()))
        try:
            live_once(cfg, args, check=c)
        except Exception:
            log.exception("check failed; will retry at the next one")


# ---------------------------------------------------------------------------
SCHEDULE_LABEL = "net.generative-systems.aipapertrader"


def _launchctl(*a) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *a], capture_output=True, text=True)


SCHED_STATE = RUNS_DIR / "scheduler.json"


def use_launchd() -> bool:
    """macOS keeps the old launchd schedule; everywhere else the `scheduler` service runs the checks."""
    return sys.platform == "darwin" and shutil.which("launchctl") is not None


def next_check(cfg, now=None):
    now = now or dt.datetime.now(ET)
    for add in range(0, 8):
        day = now.date() + dt.timedelta(days=add)
        if day.weekday() >= 5:
            continue
        for c in checks(cfg):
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
    return {"mode": "service", "supported": True, "enabled": enabled, "service_running": alive,
            "installed": alive, "loaded": enabled and alive, "last": st.get("last"),
            "next_check": {"at": t.isoformat(), "label": c["label"].split(":")[0], "time": c["time"]} if t else None}


def schedule_status(cfg) -> dict:
    """Are scheduled checks on, and when is the next one? (launchd on macOS, the scheduler service elsewhere)"""
    if not use_launchd():
        return _service_schedule_status(cfg)
    plist = Path.home() / "Library" / "LaunchAgents" / f"{SCHEDULE_LABEL}.plist"
    loaded = None
    if shutil.which("launchctl"):
        loaded = _launchctl("print", f"gui/{os.getuid()}/{SCHEDULE_LABEL}").returncode == 0
    now = dt.datetime.now(ET)
    nxt = None
    for add in range(0, 8):
        day = now.date() + dt.timedelta(days=add)
        if day.weekday() >= 5:
            continue
        for c in checks(cfg):
            t = dt.datetime.combine(day, c["t"], tzinfo=ET)
            if t > now:
                nxt = {"at": t.isoformat(), "label": c["label"].split(":")[0], "time": c["time"]}
                break
        if nxt:
            break
    return {"mode": "launchd", "installed": plist.exists(), "loaded": loaded, "plist": str(plist), "next_check": nxt,
            "supported": shutil.which("launchctl") is not None}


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
    from . import jobs
    if args.once:
        st = _service_schedule_status(cfg)
        print(json.dumps(st, indent=1))
        return
    print(f"Scheduler started (pid {os.getpid()}). Checks Mon-Fri at "
          + ", ".join(c["time"] for c in checks(cfg)) + " ET. Turn on/off from the dashboard.", flush=True)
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
        due = None
        if now.weekday() < 5:
            for c in checks(cfg):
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


# ---------------------------------------------------------------------------
def main(argv=None):
    ap = argparse.ArgumentParser(prog="trader", description="AI paper-trading sandbox")
    ap.add_argument("--config", help="path to config.yaml")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)
    cash_help = "starting cash: '25000' for every bot, or 'ai=5000' per bot (repeatable)"

    sub.add_parser("check", help="verify yfinance + Ollama")

    b = sub.add_parser("backtest", help="replay history")
    b.add_argument("--start"); b.add_argument("--end"); b.add_argument("--name")
    b.add_argument("--no-ai", action="store_true", help="run only bots that don't use the LLM")
    b.add_argument("--synthetic", action="store_true", help="random-walk prices, no internet needed")
    b.add_argument("--cash", action="append", help=cash_help)
    contrib_help = "recurring contribution: '300' for every bot, or 'ai=300' per bot (repeatable); 0 = off"
    b.add_argument("--contribute", action="append", help=contrib_help)
    b.add_argument("--contribute-frequency", choices=FREQS)
    b.add_argument("--contribute-day", type=int, help="day of month for monthly contributions")
    b.add_argument("--model", help="AI model for this run, e.g. qwen3.5:9b (default: ai.model in config.yaml)")
    b.add_argument("--compute", help="compute server for the AI (default: the active one, see `trader compute`)")
    b.add_argument("--no-options", action="store_true", help="don't trade options in this backtest")
    b.add_argument("--exit-rules", choices=["current", "classic"],
                   help="current = tactical settings in config.yaml; classic = the original exits "
                        "(sell on the first close below the 50-day avg, no cool-down)")

    rp = sub.add_parser("replay", help="re-send a run's saved AI reviews to another model and compare verdicts")
    rp.add_argument("run", help="run name, e.g. ytd2026-qwen35")
    rp.add_argument("--model", required=True, help="installed model to compare, e.g. qwen3:8b")
    rp.add_argument("--bot", help="only this bot's reviews (default: all AI bots)")
    rp.add_argument("--limit", type=int, help="only the first N reviews (quick test)")
    rp.add_argument("--compute", help="compute server to run the replay model on (default: the active one)")

    co = sub.add_parser("compute", help="compute servers: the machines that run the AI models")
    co.add_argument("action", nargs="?", choices=["list", "use", "add", "remove", "trust", "fallback", "key"], default="list")
    co.add_argument("name", nargs="?", help="server name (or on/off for fallback)")
    co.add_argument("url", nargs="?", help="add: node URL, e.g. http://192.168.1.217:11500. "
                                           "trust: the new fingerprint you expect (optional)")
    co.add_argument("--note", help="for add: a short description")

    sc = sub.add_parser("scheduler", help="Linux: stay running and start the live checks at their times "
                                          "(run it as a service; see install-services)")
    sc.add_argument("--once", action="store_true", help="print what it would do next and exit")

    isv = sub.add_parser("install-services", help="Linux: write systemd / OpenRC / cron files for the "
                                                  "dashboard and scheduler")
    isv.add_argument("--init", choices=["auto", "systemd", "openrc", "cron"], default="auto")
    isv.add_argument("--user", help="user the services run as (default: you)")

    lv = sub.add_parser("live", help="paper-trade on live data")
    lv.add_argument("--loop", action="store_true", help="stay running and do every check each weekday")
    lv.add_argument("--no-ai", action="store_true")
    lv.add_argument("--force", action="store_true", help="run even if the market looks closed")
    lv.add_argument("--reset", action="store_true", help="archive the live run and restart with --cash balances")
    lv.add_argument("--cash", action="append", help=cash_help + " (used with --reset, or on the very first run)")
    lv.add_argument("--contribute", action="append", help=contrib_help + " (used with --reset)")
    lv.add_argument("--contribute-frequency", choices=FREQS)
    lv.add_argument("--contribute-day", type=int)

    co = sub.add_parser("contribution", help="show or change the live account's recurring contribution")
    co.add_argument("--set", action="append", help="'300' for every bot or 'ai=300' (repeatable); 0 = off")
    co.add_argument("--frequency", choices=FREQS)
    co.add_argument("--day", type=int, help="day of month for monthly")

    pv = sub.add_parser("preview", help="one check right now on a copy of the live account (safe any time)")
    pv.add_argument("--no-ai", action="store_true")
    pv.add_argument("--cash", action="append", help=cash_help + " (only if there's no live account yet)")

    ex = sub.add_parser("export", help="zip a run (SUMMARY.md + CSVs) for review/upload")
    ex.add_argument("runs", nargs="*", help="run name(s), e.g. live backtest_2023-01-01_2025-12-31 (default: newest)")
    ex.add_argument("--all", action="store_true", help="export every run")
    ex.add_argument("--out", help="output folder (default runs/exports)")

    fw = sub.add_parser("forward", help="forward tests: extra named runs on live data with their own balance and end date")
    fw.add_argument("action", choices=["start", "stop", "list"])
    fw.add_argument("name", nargs="?")
    fw.add_argument("--end", help="last trading day, YYYY-MM-DD")
    fw.add_argument("--cash", action="append", help=cash_help)
    fw.add_argument("--contribute", action="append", help=contrib_help)
    fw.add_argument("--contribute-frequency", choices=FREQS)
    fw.add_argument("--contribute-day", type=int)
    fw.add_argument("--bots", help="comma-separated subset, e.g. ai (default: all bots)")
    fw.add_argument("--model", help="AI model for this forward test's AI bots (default: config ai.model)")

    rs = sub.add_parser("research", help="run the AI research step now (no trading) and show everything it saw")
    rs.add_argument("--quick", action="store_true", help="quick update budget instead of a deep run")
    rs.add_argument("--tickers", help="comma list instead of the usual focus tickers, e.g. NVDA,AAPL")
    nw = sub.add_parser("news", help="test the research news sources against Yahoo right now")
    nw.add_argument("tickers", nargs="*", help="tickers to test (default: SPY + first watchlist stock)")
    mp = sub.add_parser("models", help="list the AI models installed on a compute server")
    mp.add_argument("--compute", help="server name (default: the active one)")
    mo = sub.add_parser("model", help="show or set the live account's AI model (no config edit needed)")
    mo.add_argument("--set", help="installed model name, e.g. qwen3.5:9b")
    mo.add_argument("--clear", action="store_true", help="go back to ai.model in config.yaml")

    sch = sub.add_parser("install-schedule", help="macOS launchd job for the live checks")
    sch.add_argument("--print-only", action="store_true", help="write the plist into scripts/ instead")
    sch.add_argument("--activate", action="store_true", help="also load it with launchctl (turn it on now)")
    sub.add_parser("uninstall-schedule", help="turn off and remove the scheduled checks")

    allow_help = "client IP or CIDR allowed to connect (repeatable); required for non-localhost --host"
    s = sub.add_parser("serve", help="web dashboard")
    s.add_argument("--host", help="default: dashboard.host in config.yaml")
    s.add_argument("--port", type=int, help="default: dashboard.port in config.yaml")
    s.add_argument("--allow", action="append", help=allow_help)

    d = sub.add_parser("install-dashboard", help="macOS launchd job that keeps the dashboard running")
    d.add_argument("--host"); d.add_argument("--port", type=int)
    d.add_argument("--allow", action="append", help=allow_help)

    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("yfinance").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    cfg = load_config(args.config)
    compute.configure(cfg)
    {"check": cmd_check, "backtest": cmd_backtest, "live": cmd_live, "preview": cmd_preview, "export": cmd_export,
     "contribution": cmd_contribution, "forward": cmd_forward, "models": cmd_models, "model": cmd_model,
     "replay": cmd_replay, "news": cmd_news, "research": cmd_research, "compute": cmd_compute, "scheduler": cmd_scheduler,
     "install-services": cmd_install_services,
     "install-schedule": cmd_install_schedule, "uninstall-schedule": cmd_uninstall_schedule,
     "install-dashboard": cmd_install_dashboard,
     "serve": cmd_serve}[args.cmd](cfg, args)


if __name__ == "__main__":
    main()
