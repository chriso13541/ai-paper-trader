"""Dashboard API over the SQLite files in runs/.

Read-only, except for two control endpoints (start a backtest, reset live
balances). Those are only safe because the server binds to 127.0.0.1 by default.
"""
from __future__ import annotations

import ipaddress
import json
import logging
import math
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import Response, FileResponse, PlainTextResponse
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parent.parent
RUNS = ROOT / "runs"
STATIC = Path(__file__).resolve().parent / "static"
sys.path.insert(0, str(ROOT))

import requests  # noqa: E402

from trader import jobs as jobs_mod  # noqa: E402
from trader.cli import (create_forward, installed_models, list_forwards, parse_contrib, reset_live,  # noqa: E402
                         schedule_status, set_live_contributions, stop_forward)
from trader.config import load_config  # noqa: E402
from trader import compute  # noqa: E402
from trader.strategy import tactical_rules  # noqa: E402

app = FastAPI(title="ai-paper-trader")
log = logging.getLogger("trader.web")

# IP allowlist (set by `trader serve --allow ...` via TRADER_ALLOW). Loopback is always allowed.
# The check uses the TCP peer address, not X-Forwarded-For, so a client can't spoof its way in;
# behind Caddy the peer is the Caddy box, and Caddy itself enforces the VPN-only rule.
_ALLOW = [ipaddress.ip_network(x.strip(), strict=False)
          for x in os.environ.get("TRADER_ALLOW", "").split(",") if x.strip() and x.strip() != "any"]
_ANY = os.environ.get("TRADER_ALLOW", "").strip() == "any"
_warned: set[str] = set()


@app.middleware("http")
async def ip_allowlist(request: Request, call_next):
    if not _ANY:
        host = request.client.host if request.client else ""
        try:
            ip = ipaddress.ip_address(host)
            ok = ip.is_loopback or any(ip in n for n in _ALLOW)
        except ValueError:
            ok = False
        if not ok:
            if host not in _warned:  # tell the operator which address to allow
                _warned.add(host)
                print(f"[dashboard] blocked request from {host} (not in --allow list)", flush=True)
            return PlainTextResponse("403 forbidden\n", status_code=403)
    return await call_next(request)


def _con(run: str) -> sqlite3.Connection:
    valid = {p.stem: p for p in RUNS.glob("*.db")}
    if run not in valid:
        raise HTTPException(404, f"unknown run {run}")
    # read-write handle + query_only (a pure mode=ro handle can't use the WAL index of a DB being written)
    con = sqlite3.connect(valid[run], timeout=15, check_same_thread=False)
    con.execute("PRAGMA query_only=1")
    con.execute("PRAGMA busy_timeout=15000")
    con.row_factory = sqlite3.Row
    return con


def _rows(con, q, args=()):
    return [dict(r) for r in con.execute(q, args).fetchall()]


def _meta(con, k, default=None):
    r = con.execute("SELECT value FROM meta WHERE key=?", (k,)).fetchone()
    return json.loads(r[0]) if r else default


@app.get("/api/health")
def health():
    from trader import API_VERSION
    return {"ok": True, "api_version": API_VERSION, "pid": os.getpid()}


@app.exception_handler(sqlite3.OperationalError)
async def sqlite_busy(request: Request, exc: sqlite3.OperationalError):
    # a run is mid-write: tell the page to retry instead of failing the view
    return PlainTextResponse(f"busy: {exc}", status_code=503)


NO_CACHE = {"Cache-Control": "no-cache"}   # always revalidate: a new version shows up on the next load


@app.get("/static/css/app.css")
def app_css():
    return FileResponse(STATIC / "css" / "app.css", media_type="text/css", headers=NO_CACHE)


@app.get("/static/app.js")
def app_js():
    """The page script. It's kept as several files in web/static/js/ (edit those) and joined here in
    file-name order into ONE script, so it behaves exactly like a single <script> block."""
    parts = []
    for f in sorted((STATIC / "js").glob("*.js")):
        parts.append(f"// ===== {f.name} =====\n" + f.read_text())
    return Response("\n".join(parts), media_type="application/javascript", headers=NO_CACHE)


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html", headers=NO_CACHE)


def _prompt_count(con) -> int:
    try:
        return con.execute("SELECT COUNT(*) FROM reviews WHERE prompt IS NOT NULL").fetchone()[0]
    except Exception:   # run made before prompts were saved
        return 0


@app.get("/api/runs")
def runs():
    out = []
    RUNS.mkdir(exist_ok=True)
    for p in sorted(RUNS.glob("*.db"), key=lambda p: (p.stem != "live", -p.stat().st_mtime)):
        try:
            con = _con(p.stem)
            out.append({"name": p.stem, "mode": _meta(con, "mode"), "start": _meta(con, "start"),
                        "end": _meta(con, "end"), "synthetic": _meta(con, "synthetic", False),
                        "contributions": _meta(con, "contributions"),
                        "end_date": _meta(con, "end_date"), "fwd_status": _meta(con, "status"),
                        "model": _meta(con, "model"), "variant": _meta(con, "variant"), "compute": _meta(con, "compute"),
                        "prompts": _prompt_count(con),
                        "status": _meta(con, "status"), "modified": p.stat().st_mtime,
                        **(_bt_brief(con) if _meta(con, "mode") == "backtest" else {})})
        except Exception:
            continue
    return out


def _bt_brief(con) -> dict:
    """What a backtest card needs without loading the whole run: progress, final returns, settings."""
    out = {"progress": _meta(con, "progress"), "pid": _meta(con, "pid")}
    try:
        bots = _rows(con, "SELECT name, use_ai, starting_cash, model FROM bots ORDER BY use_ai, name")
        out["bots"], res, bench = [], {}, None
        for b in bots:
            eq = _eq_rows(con, b["name"], b["starting_cash"])
            out["bots"].append({"name": b["name"], "use_ai": bool(b["use_ai"]), "starting_cash": b["starting_cash"]})
            if eq:
                last = eq[-1]
                res[b["name"]] = {"return": last["twr"] - 1, "equity": last["equity"], "deposits": last["deposits"]}
                if bench is None and last["benchmark"] is not None:
                    bench = _bench_twr(eq)[-1] - 1
        out["results"], out["bench_return"] = res, bench
        tr = con.execute("SELECT COUNT(*) FROM trades").fetchone()[0]
        out["trades"] = tr
    except Exception:
        pass
    return out


def _daily_last(rows: list[dict], key: str) -> list[float]:
    """Live runs have several snapshots per day; stats use the last one of each day."""
    by_day = {}
    for r in rows:
        by_day[r["date"][:10]] = r[key]
    return list(by_day.values())


def _stats(values: list[float]) -> dict:
    if len(values) < 2:
        return {"max_drawdown": 0.0, "sharpe": None, "volatility": None}
    peak, mdd, rets = values[0], 0.0, []
    for i, v in enumerate(values):
        peak = max(peak, v)
        mdd = max(mdd, 1 - v / peak if peak else 0)
        if i:
            rets.append(v / values[i - 1] - 1)
    mean = sum(rets) / len(rets)
    sd = math.sqrt(sum((r - mean) ** 2 for r in rets) / max(len(rets) - 1, 1))
    return {"max_drawdown": mdd, "sharpe": (mean / sd * math.sqrt(252)) if sd > 0 and len(rets) >= 10 else None,
            "volatility": sd * math.sqrt(252)}


def _eq_rows(con, bot: str, starting_cash: float) -> list[dict]:
    """Equity rows with deposits/twr filled in (older runs predate contributions)."""
    cols = {r[1] for r in con.execute("PRAGMA table_info(equity)")}
    extra = ", deposits, twr" if {"deposits", "twr"} <= cols else ""
    rows = _rows(con, f"SELECT date, equity, cash, core, tactical, options, benchmark{extra} "
                      "FROM equity WHERE bot=? ORDER BY date", (bot,))
    for r in rows:
        r["deposits"] = r.get("deposits") or starting_cash
        r["twr"] = r.get("twr") or (r["equity"] / starting_cash if starting_cash else 1.0)
    return rows


def _bench_twr(rows: list[dict]) -> list[float]:
    """Benchmark time-weighted index: its $ value grows with the same deposits, so strip those out."""
    out, idx = [], 1.0
    for i, r in enumerate(rows):
        if i and rows[i - 1]["benchmark"] and r["benchmark"] is not None:
            flow = r["deposits"] - rows[i - 1]["deposits"]
            idx *= (r["benchmark"] - flow) / rows[i - 1]["benchmark"]
        out.append(idx)
    return out


@app.get("/api/run/{run}/summary")
def summary(run: str):
    con = _con(run)
    bots = _rows(con, "SELECT * FROM bots ORDER BY use_ai, name")
    cfg = _meta(con, "config") or {}
    contrib = _meta(con, "contributions") or {}
    out = {"run": run, "mode": _meta(con, "mode"), "start": _meta(con, "start"), "status": _meta(con, "status"),
           "synthetic": _meta(con, "synthetic", False), "benchmark_symbol": cfg.get("benchmark", "SPY"),
           "checks": [c["time"] for c in cfg.get("live", {}).get("checks", [])], "bots": [], "benchmark": None,
           "contributions": contrib, "end_date": _meta(con, "end_date"), "name": _meta(con, "name")}
    bench = None
    for b in bots:
        eq = _eq_rows(con, b["name"], b["starting_cash"])
        base = {"name": b["name"], "use_ai": bool(b["use_ai"]), "model": b["model"], "starting_cash": b["starting_cash"],
                "contribution": contrib.get(b["name"])}
        if not eq:
            out["bots"].append({**base, "equity": b["starting_cash"], "deposits": b["starting_cash"], "gain": 0.0,
                                "contributed": 0.0, "total_return": 0.0, "as_of": None,
                                "trades": 0, "closed_trades": 0, "win_rate": None, "realized_by_bucket": {},
                                "allocation": {"cash": b["starting_cash"]}, "max_drawdown": 0, "sharpe": None})
            continue
        if bench is None and eq[-1]["benchmark"] is not None:
            # return over EVERY snapshot (live runs have several a day: collapsing to one per day
            # first made a one-day-old account compare a single point with itself -> 0.00%),
            # risk stats on the last value of each day
            bt = _bench_twr(eq)
            daily = list({r["date"][:10]: v for r, v in zip(eq, bt)}.values())
            bench = {"total_return": bt[-1] - 1, "equity": eq[-1]["benchmark"],
                     "gain": eq[-1]["benchmark"] - eq[-1]["deposits"], "deposits": eq[-1]["deposits"], **_stats(daily)}
        last = eq[-1]
        tr = con.execute("SELECT COUNT(*) n, SUM(fees) fees FROM trades WHERE bot=?", (b["name"],)).fetchone()
        closed = _rows(con, "SELECT realized_pnl FROM trades WHERE bot=? AND realized_pnl IS NOT NULL", (b["name"],))
        wins = sum(1 for r in closed if r["realized_pnl"] > 0)
        by_bucket = {r["bucket"]: r["pnl"] for r in _rows(
            con, "SELECT bucket, SUM(realized_pnl) pnl FROM trades WHERE bot=? AND realized_pnl IS NOT NULL GROUP BY bucket", (b["name"],))}
        out["bots"].append({
            **base, "equity": last["equity"], "as_of": last["date"],
            "deposits": last["deposits"], "contributed": last["deposits"] - b["starting_cash"],
            "gain": last["equity"] - last["deposits"],
            "total_return": last["twr"] - 1,            # time-weighted: deposits don't count as performance
            "trades": tr["n"], "fees": tr["fees"] or 0.0,
            "closed_trades": len(closed), "win_rate": wins / len(closed) if closed else None,
            "realized_by_bucket": by_bucket,
            "allocation": {k: last[k] for k in ("core", "tactical", "options", "cash")},
            **_stats(_daily_last(eq, "twr")),
        })
    out["benchmark"] = bench
    return out


@app.get("/api/run/{run}/equity")
def equity(run: str):
    con = _con(run)
    cash = {r["name"]: r["starting_cash"] for r in _rows(con, "SELECT name, starting_cash FROM bots")}
    per = {b: _eq_rows(con, b, c) for b, c in cash.items()}
    dates = sorted({r["date"] for rows in per.values() for r in rows})
    idx = {d: i for i, d in enumerate(dates)}
    blank = lambda: [None] * len(dates)
    series, twr, deposits, bench_val, ratio = {}, {}, {}, {}, blank()
    for b, rows in per.items():
        if not rows:
            continue
        series[b], twr[b], deposits[b], bench_val[b] = blank(), blank(), blank(), blank()
        for r in rows:
            i = idx[r["date"]]
            series[b][i], twr[b][i], deposits[b][i], bench_val[b][i] = r["equity"], r["twr"], r["deposits"], r["benchmark"]
        if all(x is None for x in ratio):
            for r, v in zip(rows, _bench_twr(rows)):
                ratio[idx[r["date"]]] = v
    return {"dates": dates, "series": series, "twr": twr, "deposits": deposits, "bench_value": bench_val,
            "starting_cash": {k: cash[k] for k in series}, "benchmark_ratio": ratio}


@app.get("/api/run/{run}/cashflows")
def cashflows(run: str, bot: str | None = None):
    con = _con(run)
    if not con.execute("SELECT 1 FROM sqlite_master WHERE name='cashflows'").fetchone():
        return []
    q, a = "SELECT * FROM cashflows", []
    if bot:
        q, a = q + " WHERE bot=?", [bot]
    return _rows(con, q + " ORDER BY date DESC, id DESC LIMIT 2000", a)


@app.get("/api/run/{run}/trades")
def trades(run: str, bot: str | None = None, limit: int = 500):
    con = _con(run)
    q, a = "SELECT * FROM trades", []
    if bot:
        q, a = q + " WHERE bot=?", [bot]
    return _rows(con, q + " ORDER BY date DESC, id DESC LIMIT ?", (*a, min(limit, 5000)))


@app.get("/api/run/{run}/decisions")
def decisions(run: str, bot: str | None = None, limit: int = 500, discretionary: bool = False):
    con = _con(run)
    where, a = [], []
    if bot:
        where.append("bot=?"); a.append(bot)
    if discretionary:
        where.append("mandatory=0")
    q = "SELECT * FROM decisions" + (" WHERE " + " AND ".join(where) if where else "")
    rows = _rows(con, q + " ORDER BY date DESC, id DESC LIMIT ?", (*a, min(limit, 5000)))
    for r in rows:
        r["signals"] = json.loads(r["signals"] or "{}")
    return rows


@app.get("/api/run/{run}/scorecard")
def scorecard(run: str):
    """Grade each bot's discretionary BUY calls by what the market did over the next 20 trading days."""
    con = _con(run)
    rows = _rows(con, """
        SELECT bot, verdict, COUNT(*) n, AVG(fwd_ret_20d) avg_fwd,
               AVG(CASE WHEN fwd_ret_20d > 0 THEN 1.0 ELSE 0.0 END) hit_rate,
               AVG(confidence) avg_conf, SUM(fwd_ret_20d IS NULL) pending
        FROM decisions WHERE action='BUY' AND mandatory=0 GROUP BY bot, verdict ORDER BY bot, verdict""")
    lat = _rows(con, "SELECT bot, COUNT(*) calls, AVG(latency_s) avg_latency, SUM(error IS NOT NULL) errors FROM reviews GROUP BY bot")
    return {"by_verdict": rows, "llm": lat}


@app.get("/api/run/{run}/positions")
def positions(run: str):
    con = _con(run)
    out = {}
    for r in _rows(con, "SELECT bot, json FROM state"):
        st = json.loads(r["json"])
        ps = []
        for p in st.get("positions", {}).values():
            mult = 100 if p["kind"] == "option" else 1
            ps.append({**p, "value": p["qty"] * p["last_price"] * mult,
                       "pnl_pct": (p["last_price"] / p["avg_cost"] - 1) if p["avg_cost"] else 0})
        out[r["bot"]] = {"cash": st["cash"], "positions": sorted(ps, key=lambda x: -x["value"])}
    return out


@app.get("/api/run/{run}/reviews")
def reviews(run: str, limit: int = 100):
    con = _con(run)
    return _rows(con, "SELECT id, bot, date, model, market_view, latency_s, error, thinking FROM reviews "
                      "ORDER BY date DESC, id DESC LIMIT ?", (min(limit, 1000),))


@app.get("/api/run/{run}/export")
def export(run: str):
    _con(run)  # validates the name
    from trader.export import export_run
    path = export_run(run)
    return FileResponse(path, media_type="application/zip", filename=path.name)


@app.get("/api/run/{run}/research/export")
def research_export(run: str, days: int = 0):
    """Zip of the AI's research (RESEARCH.md + articles/opinions/lookups CSVs). days=0 means everything."""
    _con(run)  # validates the name
    from trader.export import export_research
    try:
        path = export_research(run, days if days > 0 else None)
    except SystemExit as e:
        raise HTTPException(404, str(e))
    return FileResponse(path, media_type="application/zip", filename=path.name)


@app.get("/api/finnhub/usage")
def finnhub_usage():
    """Finnhub calls vs the free plan's per-minute limit (read from the shared usage log)."""
    from trader import finnhub
    finnhub._SETTINGS = None   # re-read config each time, so a newly added key shows up without a restart
    return finnhub.usage()


@app.get("/api/run/{run}/research")
def research(run: str, history: int = 20):
    """Latest research run, every ticker's current opinion + stance history, market view history."""
    con = _con(run)
    if not con.execute("SELECT 1 FROM sqlite_master WHERE name='research_runs'").fetchone():
        return {"runs": [], "opinions": [], "market": []}
    has_arts = bool(con.execute("SELECT 1 FROM sqlite_master WHERE name='research_articles'").fetchone())
    runs = _rows(con, "SELECT r.*, (SELECT COUNT(*) FROM opinions o WHERE o.run_id = r.id AND o.ticker != '_MARKET') AS n_opinions"
                      + (", (SELECT COUNT(*) FROM research_articles a WHERE a.run_id = r.id) AS n_articles" if has_arts else "")
                      + " FROM research_runs r ORDER BY r.id DESC LIMIT 40")
    for i, r in enumerate(runs):
        for k in ("tickers", "trail", "market"):
            r[k] = json.loads(r[k] or "null")
        pk = r.pop("packet", None)
        r["packet"] = json.loads(pk) if (pk and i == 0) else None      # only the newest run's packet: it's big
    ops = _rows(con, "SELECT id, run_id, date, ticker, stance, conviction, summary, changed, json, ref_price, fwd_5d, fwd_20d "
                     "FROM opinions ORDER BY id")
    by = {}
    for o in ops:
        o["note"] = json.loads(o.pop("json") or "{}")
        by.setdefault(o["ticker"], []).append(o)
    latest_run = runs[0]["id"] if runs else None
    opinions = []
    for t, hist in by.items():
        if t == "_MARKET":
            continue
        cur = hist[-1]
        changes = [h for h in hist if h["changed"]]
        opinions.append({"ticker": t, "current": cur, "in_latest_run": cur["run_id"] == latest_run,
                         "history": [{k: h[k] for k in ("date", "stance", "conviction", "changed", "summary")}
                                     for h in hist[-history:]],
                         "last_change": changes[-1]["date"] if changes else None, "count": len(hist)})
    order = {"bullish": 0, "bearish": 1, "neutral": 2}
    opinions.sort(key=lambda o: (not o["in_latest_run"], order.get(o["current"]["stance"], 3), -(o["current"]["conviction"] or 0)))
    market = [{"date": h["date"], "stance": h["stance"], "summary": h["summary"], "note": h["note"], "changed": h["changed"]}
              for h in by.get("_MARKET", [])[-history:]]
    return {"runs": runs, "opinions": opinions, "market": market}


@app.get("/api/run/{run}/research/score")
def research_score(run: str):
    """Were the opinions right? Bullish should be followed by gains, bearish by losses."""
    con = _con(run)
    if not con.execute("SELECT 1 FROM sqlite_master WHERE name='opinions'").fetchone():
        return []
    return _rows(con, """
        SELECT stance, COUNT(*) n,
          SUM(fwd_5d IS NOT NULL) scored_5d, AVG(fwd_5d) avg_5d,
          AVG(CASE WHEN fwd_5d IS NULL THEN NULL
                   WHEN stance='bullish' THEN fwd_5d > 0 WHEN stance='bearish' THEN fwd_5d < 0
                   ELSE ABS(fwd_5d) < 0.02 END) hit_5d,
          SUM(fwd_20d IS NOT NULL) scored_20d, AVG(fwd_20d) avg_20d,
          AVG(CASE WHEN fwd_20d IS NULL THEN NULL
                   WHEN stance='bullish' THEN fwd_20d > 0 WHEN stance='bearish' THEN fwd_20d < 0
                   ELSE ABS(fwd_20d) < 0.04 END) hit_20d,
          AVG(conviction) avg_conv
        FROM opinions WHERE ticker != '_MARKET' GROUP BY stance
        ORDER BY CASE stance WHEN 'bullish' THEN 0 WHEN 'bearish' THEN 1 ELSE 2 END""")


@app.get("/api/run/{run}/csv/{name}")
def csv_download(run: str, name: str):
    from trader.export import CSV_NAMES, _csv, table_csv
    if name not in CSV_NAMES:
        raise HTTPException(404, f"unknown table {name}; options: {', '.join(CSV_NAMES)}")
    cols, rows = table_csv(_con(run), name)
    return PlainTextResponse(_csv(cols, rows) if cols else "", media_type="text/csv",
                             headers={"Content-Disposition": f'attachment; filename="{run}_{name}.csv"'})


@app.get("/api/run/{run}/activity")
def activity_feed(run: str, bot: str | None = None):
    from trader.trades import activity
    con = _con(run)
    checks = ((_meta(con, "config") or {}).get("live") or {}).get("checks") or []
    rows = activity(con, checks)
    if bot:
        rows = [r for r in rows if r["bot"] == bot]
    return rows


@app.get("/api/run/{run}/roundtrips")
def roundtrips(run: str, bot: str | None = None):
    from trader.trades import round_trips, summarize
    trips = [{k: v for k, v in t.items() if not k.startswith("_")} for t in round_trips(_con(run))]
    if bot:
        trips = [t for t in trips if t["bot"] == bot]
    return {"trades": trips, "summary": summarize(trips)}


@app.get("/api/run/{run}/narratives")
def narratives(run: str, bot: str | None = None, limit: int = 50, latest: bool = False):
    con = _con(run)
    if not con.execute("SELECT 1 FROM sqlite_master WHERE name='narratives'").fetchone():
        return []
    if latest:
        rows = _rows(con, "SELECT * FROM narratives WHERE id IN (SELECT MAX(id) FROM narratives GROUP BY bot) ORDER BY bot")
    else:
        q, a = "SELECT * FROM narratives", []
        if bot:
            q, a = q + " WHERE bot=?", [bot]
        rows = _rows(con, q + " ORDER BY id DESC LIMIT ?", (*a, min(limit, 500)))
    for r in rows:
        r["plan"] = json.loads(r.pop("json") or "{}")
    return rows


# ---------------------------------------------------------------------------
# controls
@app.get("/api/config")
def config():
    cfg = load_config()
    return {"bots": [{"name": b["name"], "use_ai": b["use_ai"],
                      "starting_cash": b.get("starting_cash", cfg["starting_cash"])} for b in cfg["bots"]],
            "backtest": {"start": cfg["backtest"]["start"], "end": cfg["backtest"]["end"],
                         "options": cfg["backtest"].get("options", True),
                         "exit_rules": cfg["backtest"].get("exit_rules", "current")},
            "tactical": tactical_rules(cfg),
            "ai": {"min_confidence": float(cfg["ai"].get("min_confidence", 0) or 0),
                   "temperature": cfg["ai"].get("temperature"), "seed": cfg["ai"].get("seed"),
                   "log_prompts": cfg["ai"].get("log_prompts", True)},
            "options": {"enabled": cfg["options"].get("enabled", True),
                        "min_account": float(cfg["options"].get("min_account", 0) or 0)},
            "checks": cfg["live"]["checks"], "model": cfg["ai"]["model"],
            "contributions": parse_contrib(None, cfg)}


class Contribution(BaseModel):
    amount: float = Field(ge=0, le=1_000_000)
    frequency: str = Field(default="monthly", pattern="^(monthly|biweekly|weekly)$")
    day: int = Field(default=1, ge=1, le=31)


class BacktestReq(BaseModel):
    start: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    end: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    cash: dict[str, float]
    contribution: Contribution | None = None
    model: str | None = Field(default=None, max_length=120)
    use_ai: bool = True
    name: str | None = None
    synthetic: bool = False
    options: bool = True
    exit_rules: str = Field(default="current", pattern="^(current|classic)$")
    compute: str | None = Field(default=None, max_length=40)


@app.post("/api/backtest")
def start_backtest(req: BacktestReq):
    cfg = load_config()
    names = {b["name"] for b in cfg["bots"]}
    if set(req.cash) - names:
        raise HTTPException(400, f"unknown bots: {set(req.cash) - names}")
    if any(v < 500 or v > 10_000_000 for v in req.cash.values()):
        raise HTTPException(400, "starting cash must be between $500 and $10,000,000")
    name = req.name or f"bt_{req.start}_{req.end}_" + "_".join(f"{k}{int(v)}" for k, v in sorted(req.cash.items()))
    if not re.fullmatch(r"[A-Za-z0-9_\-]{1,80}", name) or name.startswith(("live", "preview")):
        raise HTTPException(400, "name may only use letters, numbers, - and _ (and can't start with 'live' or 'preview')")
    if any(j["running"] and j.get("run") == name for j in jobs_mod.list_jobs()):
        raise HTTPException(409, f"{name} is already running")
    extra = ["--start", req.start, "--end", req.end, "--name", name] + [f"--cash={k}={v:g}" for k, v in req.cash.items()]
    if req.contribution:
        c = req.contribution
        extra += [f"--contribute={c.amount:g}", "--contribute-frequency", c.frequency, "--contribute-day", str(c.day)]
    if req.use_ai:
        srv = _require_server(cfg, req.compute)
        extra += ["--compute", srv]
        if req.model:
            _require_model(cfg, req.model, srv)
            extra += ["--model", req.model]
    if not req.use_ai:
        extra.append("--no-ai")
    if req.synthetic:
        extra.append("--synthetic")
    if not req.options:
        extra.append("--no-options")
    extra += ["--exit-rules", req.exit_rules]
    tags = ([req.model] if req.model and req.use_ai else []) + ([f"on {req.compute}"] if req.compute and req.use_ai else []) + ([] if req.options else ["no options"]) + \
           (["classic exits"] if req.exit_rules == "classic" else [])
    job = jobs_mod.start("backtest", extra, run=name,
                         label=f"Backtest {req.start} → {req.end}" + "".join(f" · {t}" for t in tags))
    return {"name": name, "job": job}


class ResearchReq(BaseModel):
    deep: bool = True
    tickers: str | None = Field(default=None, max_length=200, pattern=r"^[A-Za-z0-9.,^\- ]*$")
    premarket: bool = False


@app.post("/api/research")
def refresh_research(req: ResearchReq):
    """Run the AI research step now on the live account: same sources, model and prompts as a live
    check, but no trading. Results show in the Research tab as a 'Manual refresh'."""
    t = ",".join(x.strip().upper() for x in (req.tickers or "").replace(" ", ",").split(",") if x.strip())
    extra = (["--quick"] if not req.deep and not req.premarket else []) + (["--tickers", t] if t else [])
    kind = "premarket" if req.premarket else "research"
    mode = "pre-market" if req.premarket else ("deep" if req.deep else "quick")
    try:
        job = jobs_mod.start(kind, extra, run="live", label=f"Research refresh ({mode}{': ' + t if t else ''})")
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    return {"job": job}


class ReplayReq(BaseModel):
    run: str = Field(pattern=r"^[A-Za-z0-9_\-]{1,80}$")
    model: str = Field(max_length=120)
    bot: str | None = Field(default=None, max_length=40)
    limit: int | None = Field(default=None, ge=1, le=10000)
    compute: str | None = Field(default=None, max_length=40)


@app.post("/api/replay")
def start_replay(req: ReplayReq):
    cfg = load_config()
    con = _con(req.run)
    if not _prompt_count(con):
        raise HTTPException(400, f"{req.run} has no saved prompts (runs made before prompt logging can't be replayed)")
    srv = _require_server(cfg, req.compute)
    _require_model(cfg, req.model, srv)
    extra = [req.run, "--model", req.model, "--compute", srv]
    if req.bot:
        extra += ["--bot", req.bot]
    if req.limit:
        extra += ["--limit", str(req.limit)]
    job = jobs_mod.start("replay", extra, run=req.run, label=f"Replay {req.run} with {req.model} on {srv}")
    return {"job": job}


@app.get("/api/replays")
def replays():
    """Finished replay CSVs, newest first, with a small summary of each."""
    import csv as _csv
    out = []
    for p in sorted((RUNS / "exports").glob("replay_*.csv"), key=lambda p: -p.stat().st_mtime):
        try:
            with open(p, newline="") as f:
                rows = list(_csv.DictReader(f))
        except Exception:
            continue
        if not rows:
            continue
        def rate(col):
            v = [r[col] == "True" for r in rows if r.get(col) in ("True", "False")]
            return round(sum(v) / len(v), 3) if v else None
        def tally(col):
            c = {}
            for r in rows:
                c[r[col]] = c.get(r[col], 0) + 1
            return c
        out.append({"file": p.name, "modified": p.stat().st_mtime, "proposals": len(rows),
                    "original_model": rows[0].get("original_model"), "replay_model": rows[0].get("replay_model"),
                    "original_verdicts": tally("original_verdict"), "replay_verdicts": tally("replay_verdict"),
                    "agreement": round(sum(r["agree"] == "True" for r in rows) / len(rows), 3),
                    "original_hit_rate": rate("original_right"), "replay_hit_rate": rate("replay_right")})
    return out[:30]


@app.get("/api/replays/{file}")
def replay_file(file: str):
    if not re.fullmatch(r"replay_[A-Za-z0-9_.\-]+\.csv", file):
        raise HTTPException(400, "bad file name")
    p = RUNS / "exports" / file
    if not p.exists():
        raise HTTPException(404, "not found")
    return FileResponse(p, media_type="text/csv", filename=file)


# ---------------------------------------------------------------------------
# jobs: every terminal command has a button
@app.get("/api/jobs")
def jobs():
    return jobs_mod.list_jobs()


@app.post("/api/jobs/{kind}")
def start_job(kind: str):
    if kind == "backtest":
        raise HTTPException(400, "use /api/backtest")
    try:
        return jobs_mod.start(kind)
    except ValueError as e:
        raise HTTPException(404, str(e))
    except RuntimeError as e:
        raise HTTPException(409, str(e))


@app.post("/api/jobs/{jid}/stop")
def stop_job(jid: str):
    try:
        return jobs_mod.stop(jid)
    except KeyError:
        raise HTTPException(404, "no such job")


@app.get("/api/jobs/{jid}/log")
def job_log(jid: str, download: bool = False):
    try:
        text = jobs_mod.full_log(jid)
    except KeyError:
        raise HTTPException(404, "no such job")
    hdr = {"Content-Disposition": f'attachment; filename="{jid}.log"'} if download else {}
    return PlainTextResponse(text, headers=hdr)


@app.get("/api/status")
def status():
    """Everything that's 'running': schedule, last/next live check, backtests, LLM availability."""
    cfg = load_config()
    live_model = _live_model()
    cfg = {**cfg, "ai": {**cfg["ai"], "model": live_model or cfg["ai"]["model"]}}
    out = {"schedule": schedule_status(cfg), "backtests": [], "last_live_check": None, "ollama": False,
           "model": cfg["ai"]["model"], "model_source": "live setting" if live_model else "config.yaml"}
    live = RUNS / "live.db"
    if live.exists():
        try:
            con = _con("live")
            r = con.execute("SELECT MAX(date) FROM equity").fetchone()
            out["last_live_check"] = r[0] if r else None
        except Exception:
            pass
    for p in RUNS.glob("*.db"):
        try:
            con = _con(p.stem)
            if _meta(con, "mode") != "backtest" or _meta(con, "status") != "running":
                continue
            pid = _meta(con, "pid")
            alive = False
            if pid:
                try:
                    os.kill(int(pid), 0)
                    alive = True
                except (ProcessLookupError, ValueError):
                    pass
                except PermissionError:
                    alive = True
            out["backtests"].append({"name": p.stem, "running": alive, "progress": _meta(con, "progress"),
                                     "start": _meta(con, "start"), "end": _meta(con, "end")})
        except Exception:
            continue
    out["ollama"] = _ollama_ok(cfg)
    out["compute"] = _COMPUTE_CACHE.get("active")
    return out


_COMPUTE_CACHE: dict = {"t": 0.0, "ok": False, "active": None}


def _ollama_ok(cfg) -> bool:
    """Can the active compute server run the live model right now? Cached 15 s with short timeouts,
    so a slow or sleeping compute server never slows the dashboard down."""
    import time
    if time.time() - _COMPUTE_CACHE["t"] < 15:
        return _COMPUTE_CACHE["ok"]
    compute.configure(cfg)
    try:
        srv = compute.get(cfg=cfg)
    except KeyError:
        _COMPUTE_CACHE.update(t=time.time(), ok=False, active={"name": None, "url": None, "reachable": False,
                              "error": "no compute servers yet", "has_model": False, "fallback_to": None})
        return False
    st = compute.status(srv, timeout=1)
    ok = st["reachable"] and compute.has_model(srv, cfg["ai"]["model"], max_age=15)
    via = None
    if not ok:   # would fallback rescue it?
        alt = compute.available(cfg["ai"]["model"], cfg=cfg) if compute.fallback_enabled(cfg) else None
        via = alt.name if alt else None
    _COMPUTE_CACHE.update(t=time.time(), ok=ok or bool(via), active={
        "name": srv.name, "url": srv.base, "reachable": st["reachable"], "error": st["error"],
        "has_model": ok, "fallback_to": via})
    return ok or bool(via)


class ForwardReq(BaseModel):
    name: str = Field(pattern=r"^[A-Za-z0-9_\-]{1,40}$")
    end: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    cash: dict[str, float]
    contribution: Contribution | None = None
    bots: list[str] | None = None
    model: str | None = Field(default=None, max_length=120)


@app.get("/api/forward")
def forwards():
    out = []
    for f in list_forwards():
        try:
            s = summary(f["run"])
            f["bots_summary"] = [{k: b.get(k) for k in ("name", "equity", "gain", "total_return", "as_of", "starting_cash")}
                                 for b in s["bots"]]
            f["benchmark_return"] = (s.get("benchmark") or {}).get("total_return")
        except Exception:
            f["bots_summary"] = []
        out.append(f)
    return out


@app.post("/api/forward")
def start_forward(req: ForwardReq):
    import datetime as _dt
    cfg = load_config()
    names = [b["name"] for b in cfg["bots"]]
    cash = {n: float(req.cash.get(n, cfg["starting_cash"])) for n in names}
    if any(v < 500 or v > 10_000_000 for v in cash.values()):
        raise HTTPException(400, "starting cash must be between $500 and $10,000,000")
    contrib = parse_contrib(None, cfg)
    if req.contribution:
        contrib = {k: req.contribution.model_dump() for k in contrib}
    try:
        if req.model:
            _require_model(cfg, req.model)
        p = create_forward(cfg, req.name, _dt.date.fromisoformat(req.end), cash, contrib, req.bots or None,
                           model=req.model or None)
    except SystemExit as e:
        raise HTTPException(400, str(e))
    return {"run": p.stem, "name": req.name}


@app.post("/api/forward/{name}/stop")
def end_forward(name: str):
    try:
        stop_forward(name)
    except SystemExit as e:
        raise HTTPException(404, str(e))
    return {"stopped": name}


class ResetReq(BaseModel):
    cash: dict[str, float]
    confirm: str
    contribution: Contribution | None = None


def _require_model(cfg, name: str, server: str | None = None):
    srv = _require_server(cfg, server)
    names = [m["name"] for m in installed_models(cfg, srv)]
    if names and name not in names:
        raise HTTPException(400, f"model '{name}' isn't installed on {srv}. On that machine run: ollama pull {name}")


def _require_server(cfg, name: str | None) -> str:
    try:
        return compute.get(name, cfg).name
    except KeyError as e:
        raise HTTPException(400, (e.args[0] if e.args else str(e)))


def _live_model():
    live = RUNS / "live.db"
    if not live.exists():
        return None
    try:
        return _meta(_con("live"), "model")
    except Exception:
        return None


@app.get("/api/models")
def models(server: str | None = None):
    """Models installed on a compute server (default: the active one) for the pickers,
    plus which model each place uses."""
    cfg = load_config()
    if server is None and not compute.servers(cfg):
        srv, ms = None, []
    else:
        srv = _require_server(cfg, server)
        ms = installed_models(cfg, srv)
    return {"ollama": bool(ms), "models": ms, "default": cfg["ai"]["model"], "live": _live_model(),
            "server": srv, "active": compute.active_name(cfg),
            "budget_gb": 11}  # roughly what macOS lets the GPU use on a 16 GB Mac


# ---------------------------------------------------------------------------
# compute servers
@app.get("/api/compute")
def compute_list():
    cfg = load_config()
    compute.configure(cfg)
    return {"active": compute.active_name(cfg), "fallback": compute.fallback_enabled(cfg),
            "host_fingerprint": compute.host_identity().fingerprint, "servers": compute.all_status(cfg),
            "prefer": {t: compute.preferred(t, cfg) for t in compute.TASKS}, "tasks": compute.TASKS}


class ComputeUse(BaseModel):
    name: str = Field(max_length=40)


@app.post("/api/compute/active")
def compute_use(req: ComputeUse):
    cfg = load_config()
    _require_server(cfg, req.name)
    compute.set_active(req.name, cfg)
    _COMPUTE_CACHE["t"] = 0
    lm = _live_model() or cfg["ai"]["model"]
    has = compute.has_model(compute.get(req.name, cfg), lm, max_age=0)
    return {"active": req.name, "live_model": lm, "live_model_installed": has}


class ComputeAdd(BaseModel):
    name: str = Field(pattern=r"^[A-Za-z0-9_.\-]{1,40}$")
    url: str = Field(max_length=200)
    note: str = Field(default="", max_length=120)


@app.post("/api/compute/servers")
def compute_add(req: ComputeAdd):
    cfg = load_config()
    try:
        r = compute.add_server(req.name, req.url, req.note, cfg)
    except ValueError as e:
        raise HTTPException(400, str(e))
    _COMPUTE_CACHE["t"] = 0
    return {**r, "status": compute.status(compute.get(req.name, cfg), timeout=3)}


class TrustReq(BaseModel):
    name: str = Field(max_length=40)
    fingerprint: str = Field(max_length=80)   # the new key the user looked at and approved


@app.post("/api/compute/trust")
def compute_trust(req: TrustReq):
    """Approve a node's new key (after a reinstall). Must match the fingerprint shown to the user."""
    cfg = load_config()
    try:
        r = compute.trust_new_key(req.name, req.fingerprint, cfg)
    except (KeyError, ValueError, compute.NodeError) as e:
        raise HTTPException(400, e.args[0] if e.args else str(e))
    _COMPUTE_CACHE["t"] = 0
    return r


@app.delete("/api/compute/servers/{name}")
def compute_remove(name: str):
    cfg = load_config()
    try:
        r = compute.remove_server(name, cfg)
    except (KeyError, ValueError) as e:
        raise HTTPException(400, (e.args[0] if e.args else str(e)))
    _COMPUTE_CACHE["t"] = 0
    return r


class PreferReq(BaseModel):
    task: str = Field(pattern="^(research|review|plans)$")
    name: str | None = Field(default=None, max_length=40)


# ---------------------------------------------------------------------------- schedule
def _schedule_payload():
    import datetime as _dt
    from zoneinfo import ZoneInfo
    from trader import timetable
    cfg = load_config()
    st = compute.load_settings()
    ov = st.get("schedule") or {}
    now = _dt.datetime.now(ZoneInfo("America/New_York"))
    return {"schedule": timetable.from_config(cfg), "defaults": timetable.from_config(load_config(schedule_edits=False)),
            "edited": bool(ov), "updated": ov.get("updated"), "enabled": bool(st.get("schedule_enabled")),
            "upcoming": timetable.upcoming(cfg, now, 10), "calendar": timetable.calendar_notes(now.date()),
            "now": now.isoformat(timespec="minutes"), "days": timetable.DAY_NAMES,
            "rules": {"min_gap": timetable.MIN_GAP_MIN, "close_lead": timetable.CLOSE_LEAD_MIN}}


@app.get("/api/schedule")
def get_schedule():
    """When everything runs: the editable schedule, config.yaml's defaults, and the next events."""
    return _schedule_payload()


@app.post("/api/schedule")
async def save_schedule(request: Request):
    """Save schedule edits (checked first). The scheduler picks them up within a minute, no restart."""
    import datetime as _dt
    from trader import timetable
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, "expected JSON")
    if not isinstance(body, dict):
        raise HTTPException(400, "expected a schedule object")
    clean, errors = timetable.validate(body)
    if errors:
        raise HTTPException(400, {"errors": errors})
    clean["updated"] = _dt.datetime.now().isoformat(timespec="seconds")
    compute.update_settings(schedule=clean)
    return _schedule_payload()


@app.delete("/api/schedule")
def reset_schedule():
    """Forget the dashboard edits: config.yaml's schedule applies again."""
    compute.update_settings(schedule=None)
    return _schedule_payload()


# ---------------------------------------------------------------------------- watchlist + screener
_SYM = re.compile(r"^[A-Z0-9][A-Z0-9.\-]{0,9}$")


def _syms(xs) -> list[str]:
    out = []
    for x in xs or []:
        x = str(x).strip().upper()
        if not _SYM.match(x):
            raise HTTPException(400, f"'{x}' doesn't look like a ticker")
        out.append(x)
    return out


@app.get("/api/watchlist")
def watchlist(which: str = Query("main", alias="list")):
    """One watchlist (main or value): its stocks, where they came from, the latest screen and its suggestions."""
    from trader import screener
    if which not in screener.LISTS:
        raise HTTPException(400, f"unknown list '{which}'")
    lst = which
    cfg = load_config()
    st = compute.load_settings()
    w = st.get(screener._KEY[lst]) or {}
    s = screener.settings_of(cfg) if lst == "main" else screener.value_settings_of(cfg)
    running = [j for j in jobs_mod.list_jobs() if j["kind"] == "screen" and j["running"]]
    value_bots = [b["name"] for b in cfg["bots"] if b.get("watchlist") == "value"]
    return {"list": lst, "lists": screener.LISTS, "value_bots": value_bots,
            "active": screener.active_watchlist(cfg, lst), "config_list": screener._config_list(cfg, lst),
            "source": w.get("source") or ("config.yaml" if lst == "main" else "empty: filled by its first screen"),
            "applied": w.get("applied"),
            "held": sorted(screener.held_symbols()),
            "log": [e for e in (st.get("watchlist_log") or []) if e.get("list", "main") == lst][:12],
            "latest": screener.latest(lst), "running": running[0] if running else None,
            "screener": {k: s.get(k) for k in ("enabled", "universe", "day", "time", "auto_apply", "max_changes", "min_price",
                                               "min_dollar_volume", "min_market_cap", "max_ps", "min_current_ratio",
                                               "max_debt_equity", "require_profit")},
            "schedule": {k: screener.settings_of(cfg)[k] for k in ("enabled", "day", "time")},
            "universes": {k: v[0] for k, v in screener.UNIVERSES.items()},
            "scheduled": bool(st.get("schedule_enabled"))}


class WatchlistChange(BaseModel):
    add: list[str] = []
    remove: list[str] = []


def _lst(name: str) -> str:
    from trader import screener
    if name not in screener.LISTS:
        raise HTTPException(400, f"unknown list '{name}'")
    return name


@app.post("/api/watchlist/apply")
def watchlist_apply(req: WatchlistChange, which: str = Query("main", alias="list")):
    """Approve screen suggestions (or any hand edit): `remove` comes off, `add` goes on. Held stocks stay."""
    from trader import screener
    lst = _lst(which)
    add, rem = _syms(req.add), _syms(req.remove)
    if not add and not rem:
        raise HTTPException(400, "nothing to change")
    held = screener.held_symbols()
    return {"active": screener.apply(load_config(), add, rem, lst=lst), "kept_held": [r for r in rem if r in held]}


@app.post("/api/watchlist/reset")
def watchlist_reset(which: str = Query("main", alias="list")):
    from trader import screener
    return {"active": screener.reset(load_config(), _lst(which))}


@app.post("/api/watchlist/dismiss")
def watchlist_dismiss(which: str = Query("main", alias="list")):
    from trader import screener
    screener.dismiss(_lst(which))
    return {"ok": True}


@app.post("/api/compute/prefer")
def compute_prefer(req: PreferReq):
    try:
        compute.set_preferred(req.task, req.name or None, load_config())
    except (KeyError, ValueError) as e:
        raise HTTPException(400, e.args[0] if e.args else str(e))
    return {"task": req.task, "name": req.name or None}


class FallbackReq(BaseModel):
    on: bool


@app.post("/api/compute/fallback")
def compute_fallback(req: FallbackReq):
    compute.update_settings(fallback=req.on)
    _COMPUTE_CACHE["t"] = 0
    return {"fallback": req.on}


class ModelReq(BaseModel):
    model: str | None = Field(default=None, max_length=120)


@app.post("/api/live/model")
def set_live_model(req: ModelReq):
    """Choose the live account's AI model (research, reviewer, plans). None = config default."""
    cfg = load_config()
    if req.model:
        _require_model(cfg, req.model)
    if not (RUNS / "live.db").exists():
        reset_live(cfg, {b["name"]: float(b.get("starting_cash", cfg["starting_cash"])) for b in cfg["bots"]},
                   parse_contrib(None, cfg))
    from trader.db import DB
    db = DB(RUNS / "live.db")
    db.set_meta("model", req.model or None)
    db.commit()
    return {"live": req.model or None, "effective": req.model or cfg["ai"]["model"]}


@app.get("/api/live/contribution")
def get_live_contribution():
    cfg = load_config()
    live = RUNS / "live.db"
    base = None
    if live.exists():
        base = _meta(_con("live"), "contributions")
    return parse_contrib(None, cfg, base=base or {})


@app.post("/api/live/contribution")
def set_live_contribution(c: Contribution):
    """Change the recurring contribution on the live account without resetting it (applies to every bot)."""
    cfg = load_config()
    new = {b["name"]: c.model_dump() for b in cfg["bots"]}
    set_live_contributions(cfg, new)
    return new


@app.post("/api/live/reset")
def live_reset(req: ResetReq):
    if req.confirm != "RESET":
        raise HTTPException(400, "type RESET to confirm")
    cfg = load_config()
    full = {b["name"]: float(b.get("starting_cash", cfg["starting_cash"])) for b in cfg["bots"]}
    for k, v in req.cash.items():
        if k not in full:
            raise HTTPException(400, f"unknown bot {k}")
        if v < 500 or v > 10_000_000:
            raise HTTPException(400, "starting cash must be between $500 and $10,000,000")
        full[k] = float(v)
    contrib = parse_contrib(None, cfg)
    if req.contribution:
        contrib = {k: req.contribution.model_dump() for k in contrib}
    arch = reset_live(cfg, full, contrib)
    return {"reset": True, "cash": full, "archived": arch.stem if arch else None}
