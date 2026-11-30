"""`trader backtest` and `trader replay`."""
from __future__ import annotations

import os
import signal
import sys
import time

from .. import compute
from ..config import all_symbols, CACHE_DIR, RUNS_DIR
from ..data import MarketData
from ..db import DB, remove_db
from ..engine import BotRunner, contribution_label
from ..options import BacktestOptions
from .common import _alive, _narrator, _reviewer, check_model, log, parse_cash, parse_contrib, pick_compute, usd, with_compute, with_model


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
    from ..strategy import tactical_rules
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
        if b.get("watchlist") not in (None, "main"):
            # its list is picked from today's fundamentals: replaying it in the past would see the future
            print(f"   {b['name']}: skipped in backtests (it trades the screened {b['watchlist']} list, "
                  "which is picked with today's data)")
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
    from ..replay import replay
    server = pick_compute(cfg, args.compute)
    check_model(cfg, args.model, server)
    replay(cfg, args.run, args.model, bot=args.bot, limit=args.limit, server=server)
