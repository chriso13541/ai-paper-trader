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
