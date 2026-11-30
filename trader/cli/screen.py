"""`trader screen` (weekly watchlist screen) and `trader watchlist` (show / change the active list)."""
from __future__ import annotations

from .. import screener


def _pct(v):
    return "    –" if v is None else f"{v:+6.1%}"


def _money(v):
    return "–" if not v else (f"${v / 1e9:.1f}B" if v >= 1e9 else f"${v / 1e6:.0f}M")


def cmd_screen(cfg, args):
    unis = [u.strip() for u in (args.universe or "").split(",") if u.strip()] or None
    bad = [u for u in unis or [] if u not in screener.UNIVERSES]
    if bad:
        raise SystemExit(f"unknown universe {', '.join(bad)} (choose from {', '.join(screener.UNIVERSES)})")
    try:
        r = screener.run(cfg, refresh_universe=args.refresh, universes=unis, ai=False if args.no_ai else None)
    except RuntimeError as e:
        raise SystemExit(str(e))
    c = r["counts"]
    print(f"\nPrices as of {r['prices_as_of']} · {c['scanned']} scanned → {c['with_data']} with data → "
          f"{c['liquid']} liquid → {c['qualified']} pass the bot's entry rules  ({r['seconds']}s)")
    for f in r.get("universe_failed") or []:
        print(f"⚠ Not included this time: {f}")
    print("\nTop qualifiers (ranked by 3-month return per unit of volatility):")
    print("   #  symbol  3m      6m      RSI  $/day   name")
    for x in r["top"][:15]:
        mark = "*" if x["symbol"] in r["current"] else " "
        print(f"  {x['rank']:>2}{mark} {x['symbol']:<7}{_pct(x['ret_3m'])} {_pct(x['ret_6m'])}  {x['rsi14']:>4.0f}  "
              f"{_money(x['dollar_volume']):>6}  {(x.get('name') or '')[:34]}")
    print("  (* = already on the watchlist)")
    print("\nCurrent watchlist:")
    for x in r["current_rows"]:
        tag = "held" if x["symbol"] in r["held"] else (f"#{x['rank']}" if x.get("rank") else "fails: " + "; ".join(x.get("why") or ["no data"]))
        print(f"   {x['symbol']:<7}{_pct(x.get('ret_3m'))}  {tag[:90]}")
    ar = r.get("ai_review")
    if ar and ar.get("error"):
        print(f"\n⚠ AI review failed: {ar['error']}\n  The suggestions below are by the numbers only.")
    elif ar:
        print(f"\nAI review ({ar['model']} on {ar['server']}, {ar['seconds']}s): {ar['approved']} of {ar['reviewed']} new names approved")
        for x in ar["rejected"]:
            print(f"   ✕ {x['symbol']:<7} #{x.get('rank')}: {x['reason'][:150]}")
    if r.get("sector_skipped"):
        print("\nSkipped for the sector limit:")
        for x in r["sector_skipped"][:6]:
            print(f"   · {x['symbol']:<7} #{x['rank']}: {x['why']}")
    if not r["adds"] and not r["drops"]:
        print("\nNo changes suggested: the list is still among the strongest names.")
        return
    print("\nSuggested changes:")
    for d in r["drops"]:
        print(f"   - {d['symbol']:<7} {d['why'][:110]}")
    for a in r["adds"]:
        print(f"   + {a['symbol']:<7} #{a['rank']}, 3m {a['ret_3m']:+.1%}, RSI {a['rsi14']:.0f}  {(a.get('name') or '')[:40]}")
        if a.get("ai"):
            print(f"             AI: {a['ai']['reason'][:140]}")
    b = r.get("auto_budget")
    if r["status"] == "applied" and b:
        ap = r.get("applied") or {}
        print("\nApplied automatically: " + " ".join(["+" + a for a in ap.get("adds", [])] + ["-" + d for d in ap.get("drops", [])]))
    if r.get("held_back"):
        print(("" if r["status"] == "applied" else "\n") + r["held_back"])
    if b:
        done = len((r.get("applied") or {}).get("adds", [])) if r["status"] == "applied" else 0
        print(f"Automatic swaps in the last 7 days: {b['used_7d'] + done} of {b['limit']}.")
    if r["status"] == "applied":
        return
    if args.apply:
        new = screener.apply(cfg, [a["symbol"] for a in r["adds"]], [d["symbol"] for d in r["drops"]], source="you (command line)")
        print(f"\nApplied. Watchlist is now: {', '.join(new)}")
    else:
        print("\nNothing changed yet. Approve in the dashboard (Tools → Watchlist) or run `python -m trader screen --apply`.")


def cmd_watchlist(cfg, args):
    act = args.action or "show"
    if act == "show":
        from ..compute import load_settings
        s = load_settings()
        w = s.get("watchlist") or {}
        cur = screener.active_watchlist(cfg)
        held = screener.held_symbols()
        print("Active tactical watchlist" + (f", last changed by {w.get('source')} at {w.get('applied', '')[:16].replace('T', ' ')}:" if w else " (config.yaml's list):"))
        print("   " + ", ".join(f"{x}{' (held)' if x in held else ''}" for x in cur))
        if w:
            print("config.yaml list: " + ", ".join(cfg.get("_config_watchlist") or cfg["tactical"]["watchlist"]))
        lt = screener.latest()
        if lt:
            print(f"Last screen: {lt['date'][:16].replace('T', ' ')} · {lt['status']}"
                  + (f" · suggests +{', +'.join(a['symbol'] for a in lt['adds'])} -{', -'.join(d['symbol'] for d in lt['drops'])}"
                     if lt["status"] == "pending" else ""))
        log_ = (s.get("watchlist_log") or [])[:5]
        if log_:
            print("Recent changes:")
        for e in log_:
            ch = " ".join([f"+{a}" for a in e["added"]] + [f"-{d}" for d in e["removed"]])
            print(f"   {e['at'][:16].replace('T', ' ')}  {e['by']}" + (f": {ch}" if ch else ""))
    elif act == "reset":
        print("Back to config.yaml's list: " + ", ".join(screener.reset(cfg)))
    elif act in ("add", "remove"):
        if not args.symbols:
            raise SystemExit(f"which ticker(s)? e.g. `python -m trader watchlist {act} PLTR`")
        syms = [x.upper() for x in args.symbols]
        new = screener.apply(cfg, syms if act == "add" else [], syms if act == "remove" else [], source="you (command line)")
        held = [x for x in syms if act == "remove" and x in new]
        if held:
            print(f"Kept {', '.join(held)}: the bot holds it, so it stays until sold.")
        print("Watchlist is now: " + ", ".join(new))
    elif act == "apply":
        lt = screener.latest()
        if not lt or lt.get("status") != "pending":
            raise SystemExit("No pending screen suggestions. Run `python -m trader screen` first.")
        new = screener.apply(cfg, [a["symbol"] for a in lt["adds"]], [d["symbol"] for d in lt["drops"]], source="you (command line)")
        print("Applied. Watchlist is now: " + ", ".join(new))
