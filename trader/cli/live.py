"""Live checks, previews, research refresh, news test, health check, exports, live contributions."""
from __future__ import annotations

import datetime as dt
import shutil
import sys
import time
from pathlib import Path

from .. import compute, finnhub
from ..broker import Portfolio
from ..config import all_symbols, RUNS_DIR
from ..data import MarketData
from ..db import copy_db, DB, remove_db
from ..engine import BotRunner, contribution_label
from ..options import LiveOptions
from .common import _narrator, _pctf, _reviewer, checks, ET, LIVE_DB, log, MARKET_OPEN, match_check, parse_cash, parse_contrib, pd_date, print_narrative, usd, with_model
from .forward import active_forwards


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
    if finnhub.api_key():
        try:
            n = len(finnhub.company_news(cfg["benchmark"], 7, 50))
            print(f"[ok] finnhub: {finnhub.status()} ({n} {cfg['benchmark']} articles this week)")
        except Exception as e:
            print(f"[warn] finnhub: {e} (research falls back to Yahoo alone)")
    else:
        print(f"[info] finnhub: {finnhub.status()}; news comes from Yahoo only")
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

    from ..screener import held_symbols
    syms = all_symbols(cfg, held_symbols())   # holdings too, even if the screener took them off the list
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
    # idempotency: each scheduled check runs once per day. Recorded when it STARTS, so a check that
    # stalled or was stopped partway can't be re-run into placing the same trades twice.
    if not preview and check.get("label") != "manual check":
        key = f"{last} {check['time']}"
        done = main.get_meta("checks_done") or {}
        if key in done and not args.force:
            print(f"The {check['time']} ET check for {last} already ran (started {done[key]}). "
                  "Not running it twice; use --force to override.")
            return
        done[key] = now.strftime("%H:%M:%S")
        main.set_meta("checks_done", dict(sorted(done.items())[-60:]))
        main.commit()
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
        from ..screener import bot_config
        bcfg = bot_config(cfg, b)       # a bot with `watchlist: value` buys from the value list
        r = BotRunner(b["name"], b["use_ai"], bcfg, md, opts, db, rv, portfolio=pf, fetch_news=notes is None,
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


def run_research_step(cfg, args, db, md, as_of, ts, check, preview, have_llm) -> dict | None:
    """AI research before the bots run. Returns the notes (or None if off/unavailable/failed)."""
    from ..research import ResearchDesk, Sources, focus_tickers
    rcfg = cfg.get("research") or {}
    if not rcfg.get("enabled") or args.no_ai or not have_llm or not any(b["use_ai"] for b in cfg["bots"]):
        return None, None
    pm = db.get_meta("premarket") or {}
    pm_today = pm if (pm.get("date") == dt.datetime.now(ET).date().isoformat() and pm.get("ok")) else None
    # the pre-market run already did today's deep research, so the morning check only needs an update
    full = preview or (check.get("time") in rcfg.get("full_checks", ["10:00"]) and not pm_today)
    budget = int(rcfg.get("max_tool_calls_full" if full else "max_tool_calls_update", 6 if full else 3))
    pfs = [Portfolio.from_dict(st) for b in cfg["bots"] if b["use_ai"] and (st := db.load_state(b["name"]))]
    if not preview:  # forward tests' holdings deserve research too
        for p in RUNS_DIR.glob("fwd_*.db"):
            fdb = DB(p)
            if fdb.get_meta("status") == "active":
                pfs += [Portfolio.from_dict(st) for b in cfg["bots"] if b["use_ai"] and (st := fdb.load_state(b["name"]))]
    tickers = focus_tickers(cfg, md, as_of, pfs, int(rcfg.get("focus_max_tickers", 10)))
    print(f"   🔎 Research ({'deep' if full else 'quick update' + (' after the pre-market run' if pm_today else '')}, "
          f"up to {budget} lookups): {', '.join(tickers)}")
    desk = ResearchDesk(cfg["ai"], rcfg)
    res = desk.run(Sources(md, as_of, int(rcfg.get("news_lookback_days", 7))), tickers,
                   db.previous_opinions(), budget, f"{check['label']} ({check['time']} ET)")
    db.save_research(ts, check["label"].split(":")[0], cfg["ai"]["model"], res, md, as_of)
    db.commit()
    notes = res.get("notes")
    if not notes:
        print(f"      research failed ({res.get('error')}); the reviewer falls back to raw headlines")
        return None, res
    if pm_today and check.get("time", "99") < "12:00":
        notes["premarket"] = pm_today     # the trade review sees how each stock traded before the open
    m = notes.get("market") or {}
    print(f"      Looked up: {', '.join(t['tool'] + '(' + ', '.join(str(v) for v in t['args'].values()) + ')' for t in res['trail']) or 'baseline only'}"
          f"  [{res['latency_s']}s]")
    print(f"      Market: {m.get('stance', '?')}: {m.get('summary', '')}")
    for n in notes["tickers"]:
        if n.get("changed_from_last"):
            print(f"      ↺ {n['ticker']} now {n['stance']} ({n['conviction']:.2f}): {n.get('change_reason', '')}")
    return notes, res


def fetch_premarket(cfg, md, now) -> dict:
    """Pre-market prices for everything the bots might touch today, plus index futures."""
    from .. import market_calendar
    from ..data import premarket_quotes
    from ..screener import held_symbols
    today = now.date()
    if not market_calendar.is_trading_day(today):
        why = market_calendar.holiday_name(today) or "a weekend"
        print(f"⚠ Today is {why}: the market is closed, so there's no real pre-market. Using the latest prices anyway.\n")
    elif now.time() >= dt.time(9, 30):
        print(f"⚠ It's {now:%H:%M} ET: the market is already open, so these are the last pre-open prices.\n")
    # stocks the bots could trade today; core ETFs and the benchmark move with the market (the futures cover that)
    syms = sorted(set(all_symbols(cfg, held_symbols())) - set(cfg["core"]["targets"]) - {cfg["benchmark"]})
    # yesterday's official close from the daily prices, when they don't already include today
    prev = {}
    if md.last_date().date() < today:
        for sym_ in syms:
            p = md.price(sym_, md.last_date())
            if p:
                prev[sym_] = float(p)
    try:
        return {**premarket_quotes(syms, today, prev), "exclude": sorted(set(cfg["core"]["targets"]) | {cfg["benchmark"]})}
    except Exception as e:
        raise SystemExit(f"Couldn't get pre-market prices from Yahoo ({type(e).__name__}: {str(e)[:120]}).")


def print_premarket(pm: dict, focus: list[str]):
    print(f"== Pre-market as of {pm['as_of']}")
    for name, v in (pm.get("futures") or {}).items():
        print(f"   {name:<22} " + (f"{v['gap_pct']:+.2%}" if v.get("gap_pct") is not None else v.get("status", "?")))
    rows = sorted(((t, v) for t, v in (pm.get("stocks") or {}).items() if v.get("gap_pct") is not None),
                  key=lambda kv: -abs(kv[1]["gap_pct"]))
    for t, v in rows[:12]:
        star = "*" if t in focus else " "
        vol = f"{v['pre_volume']:>9,} sh" if v.get("pre_volume") else "         "
        print(f"  {star}{t:<7} {v['gap_pct']:+6.2%}  {v['prev_close']:>9.2f} → {v['pre_price']:<9.2f} "
              f"{vol}  (last trade {v.get('last_trade', '?')})")
    quiet = [t for t, v in (pm.get("stocks") or {}).items() if v.get("gap_pct") is None]
    if quiet:
        print(f"   no pre-market trades yet: {', '.join(sorted(quiet)[:15])}{' …' if len(quiet) > 15 else ''}")
    print("   (* = researched in depth this run)\n")


def cmd_research(cfg, args):
    """Run the AI research step right now, without trading: same news sources, model and prompts as a
    live check. Saved to the live account's Research tab as a "Manual refresh", and printed in full so
    you can see exactly what the model had to work with."""
    from ..research import ResearchDesk, Sources, baseline_packet, focus_tickers
    if not LIVE_DB.exists():
        raise SystemExit("No live account yet. Run `python -m trader preview` (or wait for the first live check) first.")
    rcfg = cfg.get("research") or {}
    db = DB(LIVE_DB)
    cfg = with_model(cfg, db.get_meta("model"))
    now = dt.datetime.now(ET)
    try:
        from ..screener import held_symbols
        md = MarketData.from_yfinance(all_symbols(cfg, held_symbols()), start=str(now.date() - dt.timedelta(days=30)), live=True)
        as_of, last = md.last_date(), md.last_date().date()
    except Exception as e:
        raise SystemExit(f"Couldn't get prices from Yahoo Finance ({type(e).__name__}). Check the internet connection, "
                         "or run `python -m trader news` to see which Yahoo source fails.")
    if args.tickers:
        tickers = [t.strip().upper() for t in args.tickers.split(",") if t.strip()][:12]
    else:
        pfs = [Portfolio.from_dict(st) for b in cfg["bots"] if b["use_ai"] and (st := db.load_state(b["name"]))]
        tickers = focus_tickers(cfg, md, as_of, pfs, int(rcfg.get("focus_max_tickers", 10)))
    pm_mode = bool(getattr(args, "premarket", False))
    quick = args.quick and not pm_mode
    budget = int(rcfg.get("max_tool_calls_update" if quick else "max_tool_calls_full", 3 if quick else 8))
    srv = compute.available(cfg["ai"]["model"])
    if not srv:
        raise SystemExit(f"No compute server can run {cfg['ai']['model']} right now (python -m trader compute).")
    premarket = None
    if pm_mode:
        premarket = fetch_premarket(cfg, md, now)
    kind = "pre-market" if pm_mode else ("quick" if quick else "deep")
    print(f"Research refresh · {cfg['ai']['model']} on {srv.name} · {kind}, up to {budget} lookups"
          f" · prices as of {last}\nTickers: {', '.join(tickers)}\n")
    if premarket:
        print_premarket(premarket, tickers)
    src = Sources(md, as_of, int(rcfg.get("news_lookback_days", 7)), premarket=premarket)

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
    for h in (mk.get("headlines") or [])[:4]:
        print(f"      · {(h.get('via') or ''):<7} {h.get('title')}")
    for t, d in pk["tickers"].items():
        pr = d.get("price") or {}
        hl = d.get("headlines") or []
        print(f"   {t}: price {pr.get('price', pr.get('error', '?'))}, 5d {_pctf(pr.get('ret_5d'))}, "
              f"next earnings {(d.get('earnings') or {}).get('next_earnings') or '?'}, {len(hl)} headline(s)")
        for h in hl:
            print(f"      · {h.get('published') or '?'} {(h.get('via') or ''):<7} {h.get('title')}")

    print("\n== Research (the model picks what else to look up, then writes its notes)")
    desk = ResearchDesk(cfg["ai"], rcfg)
    # date the run by today (not the last price bar) so the pre-market run sorts with today's checks
    ts = f"{(now.date() if pm_mode else last).isoformat()} {now:%H:%M}"
    label = "Pre-market" if pm_mode else "Manual refresh"
    res = desk.run(src, tickers, db.previous_opinions(), budget,
                   f"pre-market ({now:%H:%M} ET, before the 9:30 open)" if pm_mode else f"manual refresh ({now:%H:%M} ET)")
    res["packet"] = pk
    db.save_research(ts, label, cfg["ai"]["model"], res, md, as_of)
    if premarket:
        # the 10:00 check picks this up: its research becomes a quick update and the trade review sees the gaps
        db.set_meta("premarket", {**premarket, "ok": bool(res.get("notes"))})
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
    print(f"\nSaved to the live account's Research tab as '{label}'. No trades were made."
          + (" The 10:00 check builds on it." if pm_mode else ""))


def cmd_news(cfg, args):
    """Test every research source against Yahoo right now and say plainly what works."""
    import yfinance as yf
    from ..research import Sources
    tickers = [t.upper() for t in (args.tickers or [cfg["benchmark"], cfg["tactical"]["watchlist"][0]])]
    look = int(cfg.get("research", {}).get("news_lookback_days", 7))
    print(f"yfinance {yf.__version__}, news lookback {look} days, tickers: {', '.join(tickers)}")
    print(f"finnhub: {finnhub.status()}\n")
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
        per = ", ".join(f"{k} {v}" for k, v in (r.get("sources") or {}).items())
        print(f"[{tag:<4}] news {t}: {len(arts)} usable" + (f" (merged from {per})" if per else "") + f"  [{raw_txt[:120]}]"
              + (f"  {r['error'][:120]}" if r.get("error") and "error" not in raw_txt else ""))
        for err in r.get("source_errors") or []:
            print(f"         {err[:150]}")
        for a in arts[:4]:
            print(f"         {a.get('published') or '?':<16} {(a.get('via') or ''):<8} {a['title'][:84]}")
        if raw and not arts:
            print("         Yahoo returned items but none were usable: all older than the lookback, or a new format")
    s2 = src.market_headlines()
    per = ", ".join(f"{k} {v}" for k, v in (s2.get("sources") or {}).items())
    print(f"[{'ok' if s2.get('articles') else 'FAIL':<4}] market headlines: {len(s2.get('articles', []))}"
          + (f" (from {per})" if per else "") + (f"  {s2['error']}" if s2.get("error") else ""))
    e = src.get_earnings(tickers[-1])
    print(f"[{'FAIL' if e.get('error') else 'ok':<4}] earnings {tickers[-1]}: "
          + (e.get("error") or f"next {e.get('next_earnings')}"
             + (f" {e['timing']}" if e.get("timing") else "") + f" (from {e.get('earnings_source') or 'nobody'})"))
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
    from ..export import export_research, export_run
    if args.research:
        for n in args.runs or ["live"]:
            p = export_research(n, args.days, Path(args.out) if args.out else None)
            print(f"{n} research -> {p}  ({p.stat().st_size / 1024:.0f} KB)")
        print("RESEARCH.md inside is the readable version; articles.csv has every article with its link and source.")
        return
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
