"""Bundle a run into one zip: SUMMARY.md (read first) + a CSV per table + config.

Made to be uploaded to a chat for review: one file, plain text, no binaries.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import sqlite3
import zipfile
from pathlib import Path

from .config import RUNS_DIR

TABLES = {
    # name: (query, note) -- plain tables; trades / daily_performance / prices are built in trades.py
    "fills": ("SELECT * FROM trades ORDER BY date, id", "every individual buy/sell order (the raw fills)"),
    "decisions": ("SELECT * FROM decisions ORDER BY date, id",
                  "every proposal: algorithm rationale, AI verdict/reasoning, risk block, 20-day outcome"),
    "equity_snapshots": ("SELECT * FROM equity ORDER BY date, bot", "raw snapshots (every live check / every backtest day)"),
    "narratives": ("SELECT * FROM narratives ORDER BY id", "plain-English plan written after each check"),
    "reviews": ("SELECT id, bot, date, model, server, market_view, latency_s, error, substr(thinking,1,4000) AS thinking "
                "FROM reviews ORDER BY id", "LLM review calls (raw output omitted, thinking truncated)"),
    "cashflows": ("SELECT * FROM cashflows ORDER BY date, id", "recurring contributions deposited"),
    "opinions": ("SELECT id, run_id, date, ticker, stance, conviction, changed, summary, ref_price, fwd_5d, fwd_20d, json "
                 "FROM opinions ORDER BY id", "AI research opinions per ticker over time, graded at 5/20 days"),
    "research_runs": ("SELECT * FROM research_runs ORDER BY id", "what the AI looked up at each check (tool trail)"),
    "research_articles": ("SELECT * FROM research_articles ORDER BY run_id, id",
                          "every article research pulled: source feed, publisher, link, which lookup found it, who cited it"),
    "bots": ("SELECT * FROM bots", "starting balances"),
}
DERIVED = {
    "trades": "ONE ROW PER TRADE (first buy -> fully sold, or still open): entry/exit dates and prices, holding days, "
              "P&L $ and %, exit rule, AI verdict at entry, underlying + benchmark move over the same window, "
              "best/worst point during the hold",
    "daily_performance": "one row per bot per day: value, money put in, gain, time-weighted return, day return, "
                         "drawdown, benchmark value/return, excess return",
    "prices": "daily closes for every symbol (one column each), to compare trades against history",
}
CSV_NAMES = list(DERIVED) + list(TABLES)


def table_csv(con, name: str) -> tuple[list, list]:
    """(columns, rows) for any exportable table, derived or plain."""
    from .trades import daily_performance, prices_wide, round_trips
    if name in ("trades", "daily_performance"):
        rows = round_trips(con) if name == "trades" else daily_performance(con)
        if not rows:
            return [], []
        cols = [k for k in dict.fromkeys(k for r in rows for k in r) if not k.startswith("_")]   # union of keys
        return cols, [[r.get(c) for c in cols] for r in rows]
    if name == "prices":
        return prices_wide(con)
    if name in TABLES:
        return _rows(con, TABLES[name][0])
    raise KeyError(name)


def _rows(con, q):
    try:
        cur = con.execute(q)
    except sqlite3.OperationalError:  # table missing in older runs
        return [], []
    return [d[0] for d in cur.description], cur.fetchall()


def _csv(cols, rows) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(cols)
    w.writerows(rows)
    return buf.getvalue()


def _pct(v, d=1):
    return "n/a" if v is None else f"{v * 100:+.{d}f}%"


def _summary_md(run: str, con, summary: dict, score: dict) -> str:
    L = [f"# Run: {run}", "",
         f"- mode: {summary.get('mode')}  ·  start: {summary.get('start')}  ·  exported: {dt.datetime.now():%Y-%m-%d %H:%M}",
         f"- synthetic prices: {summary.get('synthetic')}", ""]
    L += ["## Performance", "",
          "Return = time-weighted (contributions excluded). Gain = end value minus everything put in.", "",
          "| bot | start $ | contributed $ | end $ | gain $ | return | max DD | Sharpe | trades | closed | win rate | realized core | realized tactical | realized options |",
          "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for b in summary["bots"]:
        r = b.get("realized_by_bucket", {})
        name = b["name"] + (" (AI)" if b["use_ai"] else "")
        sharpe = "n/a" if b.get("sharpe") is None else round(b["sharpe"], 2)
        win = "n/a" if b["win_rate"] is None else f"{b['win_rate']:.0%}"
        L.append(f"| {name} | {b['starting_cash']:,.0f} | {b.get('contributed', 0):,.0f} | {b['equity']:,.2f} | "
                 f"{b.get('gain', b['equity'] - b['starting_cash']):,.2f} | "
                 f"{_pct(b['total_return'], 2)} | {_pct(-b['max_drawdown'])} | {sharpe} | "
                 f"{b['trades']} | {b['closed_trades']} | {win} | "
                 f"{r.get('core', 0):,.0f} | {r.get('tactical', 0):,.0f} | {r.get('options', 0):,.0f} |")
    bm = summary.get("benchmark")
    if bm:
        bs = "n/a" if bm.get("sharpe") is None else round(bm["sharpe"], 2)
        L.append(f"| {summary['benchmark_symbol']} buy&hold (same deposits) | | | {bm.get('equity', 0):,.2f} | "
                 f"{bm.get('gain', 0):,.2f} | {_pct(bm['total_return'], 2)} | "
                 f"{_pct(-bm['max_drawdown'])} | {bs} | | | | | | |")
    L += ["", "## Current allocation", ""]
    for b in summary["bots"]:
        a = b.get("allocation", {})
        tot = sum(v or 0 for v in a.values()) or 1
        L.append(f"- **{b['name']}**: " + ", ".join(f"{k} {100 * (v or 0) / tot:.0f}% (${v or 0:,.0f})" for k, v in a.items()))

    L += ["", "## AI scorecard (discretionary BUYs, underlying move over next 20 trading days)", "",
          "| bot | verdict | n | pending | avg 20d move | went right way | avg confidence |", "|---|---|---|---|---|---|---|"]
    for r in score["by_verdict"]:
        hit = "n/a" if r["hit_rate"] is None else f"{r['hit_rate']:.0%}"
        conf = "n/a" if r["avg_conf"] is None else round(r["avg_conf"], 2)
        L.append(f"| {r['bot']} | {r['verdict']} | {r['n']} | {r['pending']} | {_pct(r['avg_fwd'], 2)} | {hit} | {conf} |")
    for l in score["llm"]:
        L.append(f"\nLLM: {l['bot']} made {l['calls']} review calls, avg {l['avg_latency'] or 0:.1f}s, {l['errors']} errors")

    # realized P&L by sleeve + exit reason
    L += ["", "## Realized P&L by bot / sleeve / exit reason", "",
          "| bot | sleeve | exit reason | trades | total P&L | avg P&L |", "|---|---|---|---|---|---|"]
    cols, rows = _rows(con, """
        SELECT bot, bucket,
          CASE WHEN reason LIKE 'Trailing stop%' THEN 'trailing stop'
               WHEN reason LIKE 'Trend break%' THEN 'trend break'
               WHEN reason LIKE 'Take profit%' THEN 'take profit'
               WHEN reason LIKE 'Stop loss%' THEN 'option stop loss'
               WHEN reason LIKE 'Close before expiry%' THEN 'pre-expiry close'
               WHEN reason LIKE 'Option expired%' THEN 'expired'
               WHEN reason LIKE 'AI suggested%' THEN 'AI early close'
               WHEN reason LIKE 'Rebalance%' THEN 'rebalance'
               ELSE reason END AS why,
          COUNT(*), SUM(realized_pnl), AVG(realized_pnl)
        FROM trades WHERE realized_pnl IS NOT NULL GROUP BY 1,2,3 ORDER BY 1,2,5""")
    for r in rows:
        L.append(f"| {r[0]} | {r[1]} | {r[2]} | {r[3]} | {r[4]:,.0f} | {r[5]:,.0f} |")

    from .trades import round_trips, summarize
    trips = round_trips(con)
    st = summarize(trips)
    if st:
        L += ["", "## Closed trades by bot / sleeve (see trades.csv for every trade)", "",
              "| bot | sleeve | trades | win rate | total P&L | avg return | avg win | avg loss | avg days held | beat benchmark |",
              "|---|---|---|---|---|---|---|---|---|---|"]
        f0 = lambda v, f: "n/a" if v is None else f.format(v)
        for r in st:
            L.append(f"| {r['bot']} | {r['sleeve']} | {r['trades']} | {r['win_rate']:.0%} | {r['total_pnl']:,.0f} | "
                     f"{f0(r['avg_return_pct'], '{:+.1%}')} | {f0(r['avg_win'], '{:,.0f}')} | {f0(r['avg_loss'], '{:,.0f}')} | "
                     f"{f0(r['avg_holding_days'], '{:.0f}')} | {r['beat_benchmark_rate']:.0%} |")
    opn = [t for t in trips if t["status"] == "open"]
    if opn:
        L.append(f"\nOpen at the end: {len(opn)} positions, unrealized P&L {sum(t.get('unrealized_pnl') or 0 for t in opn):,.0f}")

    for title, order in (("Biggest winners", "DESC"), ("Biggest losers", "ASC")):
        L += ["", f"## {title} (realized)", "", "| bot | date | instrument | P&L | reason |", "|---|---|---|---|---|"]
        _, rows = _rows(con, f"SELECT bot, date, key, realized_pnl, reason FROM trades WHERE realized_pnl IS NOT NULL "
                             f"ORDER BY realized_pnl {order} LIMIT 8")
        for r in rows:
            L.append(f"| {r[0]} | {r[1]} | {r[2]} | {r[3]:,.0f} | {str(r[4])[:90]} |")

    _, rows = _rows(con, "SELECT bot, date, check_label, json FROM narratives ORDER BY id DESC LIMIT 6")
    if rows:
        L += ["", "## Latest plans", ""]
        for bot, date, chk, js in rows:
            p = json.loads(js or "{}")
            L.append(f"**{bot} · {date} · {chk}**: {p.get('headline', '')}")
            for k in ("buying", "selling", "skipped"):
                for it in p.get(k, []):
                    L.append(f"  - {k}: {it.get('instrument')}: {it.get('why')}")
            L.append("")

    L += ["", "## Files", ""] + [f"- `{n}.csv`: {note}" for n, note in DERIVED.items()] + \
         [f"- `{n}.csv`: {note}" for n, (_, note) in TABLES.items()] + \
         ["- `config.json`: the config.yaml in effect for this run"]
    return "\n".join(L) + "\n"


def export_run(run: str, out_dir: Path | None = None) -> Path:
    # imported here to reuse the dashboard's stats code without a hard dependency at import time
    from web.server import scorecard, summary

    db = RUNS_DIR / f"{run}.db"
    if not db.exists():
        avail = ", ".join(p.stem for p in sorted(RUNS_DIR.glob("*.db")))
        raise SystemExit(f"no run named '{run}'. Available: {avail or '(none)'}")
    con = sqlite3.connect(db, timeout=15)
    con.execute("PRAGMA query_only=1")
    out_dir = out_dir or (RUNS_DIR / "exports")
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M")
    path = out_dir / f"{run}_{stamp}.zip"

    summ, score = summary(run), scorecard(run)
    cfg_row = con.execute("SELECT value FROM meta WHERE key='config'").fetchone()
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(f"{run}/SUMMARY.md", _summary_md(run, con, summ, score))
        z.writestr(f"{run}/summary.json", json.dumps({"summary": summ, "scorecard": score}, indent=1, default=str))
        for name in CSV_NAMES:
            cols, rows = table_csv(con, name)
            if cols:
                z.writestr(f"{run}/{name}.csv", _csv(cols, rows))
        if cfg_row:
            z.writestr(f"{run}/config.json", json.dumps(json.loads(cfg_row[0]), indent=1))
        prompts = prompts_jsonl(con)
        if prompts:
            z.writestr(f"{run}/prompts.jsonl", prompts)
    return path


def prompts_jsonl(con) -> str:
    """One JSON line per AI trade review: the exact prompt sent and the model's raw answer."""
    try:
        rows = con.execute("SELECT id, bot, date, model, latency_s, error, prompt, raw FROM reviews "
                           "WHERE prompt IS NOT NULL ORDER BY id").fetchall()
    except sqlite3.OperationalError:   # run made before prompts were logged
        return ""
    out = []
    for i, bot, date, model, lat, err, prompt, raw in rows:
        try:
            p = json.loads(prompt)
        except Exception:
            p = prompt
        out.append(json.dumps({"review_id": i, "bot": bot, "date": date, "model": model, "latency_s": lat,
                               "error": err, "prompt": p, "response": raw}, default=str))
    return "\n".join(out) + ("\n" if out else "")


# ===========================================================================
# research export: what the AI read, what it concluded, and which articles it leaned on
def _j(v, default=None):
    try:
        return json.loads(v) if v else default
    except (TypeError, ValueError):
        return default


def _packet_articles(packet: dict | None) -> list[dict]:
    """Runs saved before articles were logged: rebuild the list from the saved baseline packet
    (ticker headlines kept title, publisher and date only; market headlines kept their links)."""
    if not packet:
        return []
    out = []
    for h in (packet.get("market") or {}).get("headlines") or []:
        out.append({**h, "found_by": ["market headlines"], "phase": "baseline"})
    for t, d in (packet.get("tickers") or {}).items():
        for h in d.get("headlines") or []:
            out.append({**h, "found_by": [f"news {t}"], "phase": "baseline"})
    return out


def research_data(con, days: int | None = None) -> list[dict]:
    """Every research run (newest last) with its opinions and articles, optionally only the last `days` days."""
    if not con.execute("SELECT 1 FROM sqlite_master WHERE name='research_runs'").fetchone():
        return []
    q, a = "SELECT * FROM research_runs", ()
    if days:
        q, a = q + " WHERE date >= ?", ((dt.date.today() - dt.timedelta(days=int(days))).isoformat(),)
    con.row_factory = sqlite3.Row
    runs = [dict(r) for r in con.execute(q + " ORDER BY id", a)]
    has_arts = bool(con.execute("SELECT 1 FROM sqlite_master WHERE name='research_articles'").fetchone())
    for r in runs:
        r["trail"] = _j(r.get("trail"), []) or []
        r["tickers"] = _j(r.get("tickers"), []) or []
        r["market"] = _j(r.get("market"))
        packet = _j(r.pop("packet", None))
        r["opinions"] = [dict(o, note=_j(o["json"], {})) for o in
                         con.execute("SELECT * FROM opinions WHERE run_id=? AND ticker != '_MARKET' ORDER BY id", (r["id"],))]
        arts = [dict(x) for x in con.execute("SELECT * FROM research_articles WHERE run_id=? ORDER BY id", (r["id"],))] \
            if has_arts else []
        for x in arts:
            x["found_by"], x["cited_by"] = _j(x["found_by"], []), _j(x["cited_by"], [])
        if not arts:
            arts = _packet_articles(packet)
            if arts:
                from .research import cited_by
                cited_by(arts, {"tickers": [o["note"] for o in r["opinions"]]})
                r["articles_rebuilt"] = True
        r["articles"] = arts
    con.row_factory = None
    return runs


def _research_md(run: str, runs: list[dict], days) -> str:
    from .research import cite_matches
    span = f"last {days} days" if days else "all research"
    L = [f"# Research export: {run} ({span})", "",
         f"{len(runs)} research run(s), {sum(len(r['opinions']) for r in runs)} ticker opinions, "
         f"{sum(len(r['articles']) for r in runs)} articles pulled.", "",
         "For each run: the market view, every opinion with the articles it cited, then every article the model",
         "was given or looked up. **via** is the feed it came through (Yahoo / Finnhub), **publisher** the outlet.",
         "Opinions cite headlines by title; a ✓ in the article list marks one that an opinion cited.", ""]
    for r in sorted(runs, key=lambda r: (r.get('date') or '', r['id']), reverse=True):   # newest first
        L += [f"## {r['date']} · {r.get('check_label') or ''}", "",
              f"Model {r.get('model') or '?'} · {r.get('tool_calls') or 0} lookups · {r.get('latency_s') or '?'} s"
              f" · focus: {', '.join(r['tickers'])}"]
        if r.get("error"):
            L.append(f"\n> Problem during this run: {r['error']}")
        m = r.get("market") or {}
        if m:
            L += ["", f"**Market: {m.get('stance', '?')}.** {m.get('summary', '')}"]
            if m.get("themes"):
                L.append("Themes: " + "; ".join(m["themes"]))
        by_title = {}
        for a in r["articles"]:
            by_title.setdefault(a.get("title"), a)
        L += ["", "### Opinions", ""]
        for o in r["opinions"]:
            n = o["note"] or {}
            ch = f" ↺ changed: {n.get('change_reason')}" if o.get("changed") else ""
            L.append(f"- **{o['ticker']}** {o['stance']} ({round((o.get('conviction') or 0) * 100)}%): {o.get('summary') or ''}{ch}")
            for kp in n.get("key_points") or []:
                L.append(f"  - {kp}")
            for rk in n.get("risks") or []:
                L.append(f"  - risk: {rk}")
            cited = [a for a in r["articles"] if o["ticker"] in (a.get("cited_by") or [])]
            for a in cited:
                link = f" <{a['url']}>" if a.get("url") else ""
                L.append(f"  - source: {a.get('title')} ({a.get('publisher') or '?'} via {a.get('via') or '?'}){link}")
            unmatched = [c for c in n.get("sources") or [] if not any(cite_matches(c, a.get("title") or "") for a in cited)]
            for c in unmatched:
                L.append(f"  - source (as the model wrote it, not matched to a pulled article): {c}")
        if not r["opinions"]:
            L.append("- (no opinions written)")
        L += ["", f"### Articles ({len(r['articles'])})" + (" (rebuilt from the saved packet of an older run: some links may be missing)" if r.get("articles_rebuilt") else ""), "",
              "| ✓ | Published | Via | Publisher | Headline | Found by |", "|---|---|---|---|---|---|"]
        for a in sorted(r["articles"], key=lambda a: a.get("published") or "", reverse=True):
            title = (a.get("title") or "").replace("|", "/")
            if a.get("url"):
                title = f"[{title}]({a['url']})"
            L.append(f"| {'✓' if a.get('cited_by') else ''} | {a.get('published') or ''} | {a.get('via') or ''} | "
                     f"{(a.get('publisher') or '').replace('|', '/')} | {title} | {', '.join(a.get('found_by') or [])} |")
        L.append("")
    return "\n".join(L) + "\n"


def export_research(run: str = "live", days: int | None = None, out_dir: Path | None = None) -> Path:
    """Zip of the AI's research: RESEARCH.md (readable), articles.csv (every article pulled, with links,
    source feed and who cited it), opinions.csv, lookups.csv, runs.csv."""
    db = RUNS_DIR / f"{run}.db"
    if not db.exists():
        raise SystemExit(f"no run named '{run}'")
    con = sqlite3.connect(db, timeout=15)
    con.execute("PRAGMA query_only=1")
    runs = research_data(con, days)
    con.close()
    if not runs:
        raise SystemExit(f"no research in '{run}'" + (f" in the last {days} days" if days else ""))
    out_dir = out_dir or (RUNS_DIR / "exports")
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"research_{run}_{dt.datetime.now():%Y%m%d_%H%M}.zip"
    base = f"research_{run}"
    arts_cols = ["run_id", "date", "check", "cited", "cited_by", "via", "publisher", "published", "title", "url",
                 "summary", "phase", "found_by"]
    arts_rows = [[r["id"], r["date"], r.get("check_label"), "yes" if a.get("cited_by") else "", ", ".join(a.get("cited_by") or []),
                  a.get("via"), a.get("publisher"), a.get("published"), a.get("title"), a.get("url"), a.get("summary"),
                  {"baseline": "handed up front", "lookup": "model looked it up"}.get(a.get("phase"), a.get("phase")),
                  "; ".join(a.get("found_by") or [])] for r in runs for a in r["articles"]]
    op_cols = ["run_id", "date", "check", "ticker", "stance", "conviction", "changed", "change_reason", "summary",
               "key_points", "risks", "next_catalyst", "sources_cited", "fwd_5d", "fwd_20d"]
    op_rows = [[r["id"], r["date"], r.get("check_label"), o["ticker"], o["stance"], o.get("conviction"),
                "yes" if o.get("changed") else "", (o["note"] or {}).get("change_reason") if o.get("changed") else "",
                o.get("summary"), " | ".join((o["note"] or {}).get("key_points") or []),
                " | ".join((o["note"] or {}).get("risks") or []), (o["note"] or {}).get("next_catalyst"),
                " | ".join((o["note"] or {}).get("sources") or []), o.get("fwd_5d"), o.get("fwd_20d")]
               for r in runs for o in r["opinions"]]
    lk_cols = ["run_id", "date", "check", "tool", "args", "ok", "items", "preview"]
    lk_rows = [[r["id"], r["date"], r.get("check_label"), t.get("tool"), json.dumps(t.get("args")), t.get("ok"),
                t.get("items"), " || ".join(t.get("preview") or [])] for r in runs for t in r["trail"]]
    run_cols = ["run_id", "date", "check", "model", "focus", "lookups", "latency_s", "articles", "opinions",
                "market_stance", "market_summary", "error"]
    run_rows = [[r["id"], r["date"], r.get("check_label"), r.get("model"), ", ".join(r["tickers"]), r.get("tool_calls"),
                 r.get("latency_s"), len(r["articles"]), len(r["opinions"]), (r.get("market") or {}).get("stance"),
                 (r.get("market") or {}).get("summary"), r.get("error")] for r in runs]
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(f"{base}/RESEARCH.md", _research_md(run, runs, days))
        z.writestr(f"{base}/articles.csv", _csv(arts_cols, arts_rows))
        z.writestr(f"{base}/opinions.csv", _csv(op_cols, op_rows))
        z.writestr(f"{base}/lookups.csv", _csv(lk_cols, lk_rows))
        z.writestr(f"{base}/runs.csv", _csv(run_cols, run_rows))
    return path
