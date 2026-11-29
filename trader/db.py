"""SQLite store. One .db file per run (each backtest, plus live.db)."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS bots (name TEXT PRIMARY KEY, use_ai INTEGER, starting_cash REAL, model TEXT);
CREATE TABLE IF NOT EXISTS equity (
  bot TEXT, date TEXT, equity REAL, cash REAL, core REAL, tactical REAL, options REAL, benchmark REAL,
  PRIMARY KEY (bot, date));
CREATE TABLE IF NOT EXISTS trades (
  id INTEGER PRIMARY KEY AUTOINCREMENT, bot TEXT, date TEXT, key TEXT, kind TEXT, side TEXT,
  qty REAL, price REAL, fees REAL, bucket TEXT, realized_pnl REAL, reason TEXT,
  mandatory INTEGER, ai_verdict TEXT, ai_reasoning TEXT);
CREATE TABLE IF NOT EXISTS decisions (
  id INTEGER PRIMARY KEY AUTOINCREMENT, bot TEXT, date TEXT, action TEXT, key TEXT, kind TEXT,
  bucket TEXT, notional REAL, rationale TEXT, signals TEXT, mandatory INTEGER,
  verdict TEXT, size_scale REAL, confidence REAL, reasoning TEXT,
  executed_qty REAL, block_reason TEXT,
  underlying TEXT, direction INTEGER, ref_price REAL, fwd_ret_20d REAL);
CREATE TABLE IF NOT EXISTS reviews (
  id INTEGER PRIMARY KEY AUTOINCREMENT, bot TEXT, date TEXT, model TEXT, market_view TEXT,
  latency_s REAL, error TEXT, thinking TEXT, raw TEXT, prompt TEXT, server TEXT);
CREATE TABLE IF NOT EXISTS state (bot TEXT PRIMARY KEY, json TEXT);
CREATE TABLE IF NOT EXISTS prices (date TEXT, symbol TEXT, close REAL, PRIMARY KEY (date, symbol));
CREATE TABLE IF NOT EXISTS cashflows (
  id INTEGER PRIMARY KEY AUTOINCREMENT, bot TEXT, date TEXT, amount REAL, kind TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS research_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT, date TEXT, check_label TEXT, model TEXT, tickers TEXT,
  trail TEXT, tool_calls INTEGER, latency_s REAL, error TEXT, market TEXT, packet TEXT);
CREATE TABLE IF NOT EXISTS opinions (
  id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER, date TEXT, ticker TEXT, stance TEXT,
  conviction REAL, summary TEXT, changed INTEGER, json TEXT, ref_price REAL, fwd_5d REAL, fwd_20d REAL);
CREATE TABLE IF NOT EXISTS research_articles (
  id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER, date TEXT, title TEXT, publisher TEXT, via TEXT,
  published TEXT, url TEXT, summary TEXT, phase TEXT, found_by TEXT, cited_by TEXT);
CREATE TABLE IF NOT EXISTS narratives (
  id INTEGER PRIMARY KEY AUTOINCREMENT, bot TEXT, date TEXT, check_label TEXT, model TEXT,
  latency_s REAL, json TEXT);
"""


def remove_db(path: Path):
    """Delete a SQLite database AND its -wal/-shm/-journal side files. Deleting only the .db and then
    creating a new one with the same name makes SQLite pick up the old run's WAL files, which shows up
    as "sqlite3.OperationalError: disk I/O error"."""
    for suffix in ("", "-wal", "-shm", "-journal"):
        try:
            Path(str(path) + suffix).unlink()
        except FileNotFoundError:
            pass


def copy_db(src: Path, dst: Path):
    """Consistent copy of a live WAL-mode database (includes changes still in its -wal file)."""
    remove_db(dst)
    s = sqlite3.connect(src, timeout=30)
    d = sqlite3.connect(dst)
    try:
        s.backup(d)
    finally:
        d.close()
        s.close()


class DB:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.con = sqlite3.connect(path, timeout=30)
        self.con.row_factory = sqlite3.Row
        # WAL: the dashboard can read while a bot or backtest is writing, without "database is locked"
        self.con.execute("PRAGMA journal_mode=WAL")
        self.con.execute("PRAGMA synchronous=NORMAL")
        self.con.execute("PRAGMA busy_timeout=30000")
        self.con.executescript(SCHEMA)
        # migrate runs made before contributions existed
        cols = {r[1] for r in self.con.execute("PRAGMA table_info(equity)")}
        for col in ("deposits", "twr"):
            if col not in cols:
                self.con.execute(f"ALTER TABLE equity ADD COLUMN {col} REAL")
        if "packet" not in {r[1] for r in self.con.execute("PRAGMA table_info(research_runs)")}:
            self.con.execute("ALTER TABLE research_runs ADD COLUMN packet TEXT")   # what the model was handed
        rcols = {r[1] for r in self.con.execute("PRAGMA table_info(reviews)")}
        if "prompt" not in rcols:
            self.con.execute("ALTER TABLE reviews ADD COLUMN prompt TEXT")   # exact prompt sent (ai.log_prompts)
        if "server" not in rcols:
            self.con.execute("ALTER TABLE reviews ADD COLUMN server TEXT")   # compute server that answered
        self.con.commit()

    def commit(self):
        self.con.commit()

    # meta / state ------------------------------------------------------------
    def set_meta(self, k, v):
        self.con.execute("REPLACE INTO meta VALUES (?,?)", (k, json.dumps(v, default=str)))

    def get_meta(self, k, default=None):
        r = self.con.execute("SELECT value FROM meta WHERE key=?", (k,)).fetchone()
        return json.loads(r[0]) if r else default

    def save_state(self, bot, d: dict):
        self.con.execute("REPLACE INTO state VALUES (?,?)", (bot, json.dumps(d)))

    def load_state(self, bot):
        r = self.con.execute("SELECT json FROM state WHERE bot=?", (bot,)).fetchone()
        return json.loads(r[0]) if r else None

    # writes ------------------------------------------------------------------
    def add_bot(self, name, use_ai, cash, model):
        self.con.execute("INSERT OR IGNORE INTO bots VALUES (?,?,?,?)", (name, int(use_ai), cash, model))
        if model:  # keep the label current when the model is switched (starting cash never changes here)
            self.con.execute("UPDATE bots SET model=? WHERE name=? AND use_ai=1", (model, name))

    def snapshot(self, bot, date, pf, bench):
        self.con.execute(
            "REPLACE INTO equity (bot,date,equity,cash,core,tactical,options,benchmark,deposits,twr) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (bot, date, pf.equity(), pf.cash, pf.bucket_value("core"), pf.bucket_value("tactical"),
             pf.bucket_value("options"), bench, pf.deposits, pf.twr))

    def cashflow(self, bot, date, amount, kind="contribution", note=None):
        self.con.execute("INSERT INTO cashflows (bot,date,amount,kind,note) VALUES (?,?,?,?,?)",
                         (bot, date, amount, kind, note))

    def trade(self, bot, fill, reason, mandatory, verdict=None, reasoning=None):
        self.con.execute(
            "INSERT INTO trades (bot,date,key,kind,side,qty,price,fees,bucket,realized_pnl,reason,"
            "mandatory,ai_verdict,ai_reasoning) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (bot, fill.ts, fill.key, fill.kind, fill.side, fill.qty, fill.price, fill.fees, fill.bucket,
             fill.realized_pnl, reason, int(mandatory), verdict, reasoning))

    def decision(self, bot, date, prop, dec, executed_qty, block, ref_price):
        direction = -1 if (prop.kind == "option" and prop.key.endswith("P")) else 1
        if prop.action == "SELL":
            direction = -direction  # a good sell is followed by the price falling
        self.con.execute(
            "INSERT INTO decisions (bot,date,action,key,kind,bucket,notional,rationale,signals,mandatory,"
            "verdict,size_scale,confidence,reasoning,executed_qty,block_reason,underlying,direction,ref_price)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (bot, date, prop.action, prop.key, prop.kind, prop.bucket, prop.notional, prop.rationale,
             json.dumps(prop.signals, default=str), int(prop.mandatory), dec.get("verdict"),
             dec.get("size_scale"), dec.get("confidence"), dec.get("reasoning"),
             executed_qty, block, prop.underlying, direction, ref_price))

    def review(self, bot, date, model, rv):
        self.con.execute(
            "INSERT INTO reviews (bot,date,model,market_view,latency_s,error,thinking,raw,prompt,server) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (bot, date, model, rv.get("market_view"), rv.get("latency_s"), rv.get("error"),
             rv.get("thinking"), rv.get("raw"), rv.get("prompt"), rv.get("server")))

    def narrative(self, bot, date, check, model, nar: dict):
        lat = nar.pop("_latency_s", None)
        self.con.execute("INSERT INTO narratives (bot,date,check_label,model,latency_s,json) VALUES (?,?,?,?,?,?)",
                         (bot, date, check, model, lat, json.dumps(nar)))

    # prices (so exports can compare every trade with the actual price history) ------
    def store_prices(self, md, as_of):
        """Live/forward: the latest price of every symbol, keyed by trading day."""
        import pandas as pd
        d = pd.Timestamp(as_of).date().isoformat()
        rows = [(d, s, float(v)) for s, v in md.closes.loc[:pd.Timestamp(as_of)].iloc[-1].items() if v == v]
        self.con.executemany("REPLACE INTO prices VALUES (?,?,?)", rows)

    def store_price_history(self, md, start, end):
        """Backtest: daily closes for the whole window (plus a month before, for context)."""
        import pandas as pd
        w = md.closes.loc[pd.Timestamp(start) - pd.Timedelta(days=31): pd.Timestamp(end)]
        rows = [(d.date().isoformat(), s, float(v)) for d, r in w.iterrows() for s, v in r.items() if v == v]
        self.con.executemany("REPLACE INTO prices VALUES (?,?,?)", rows)

    # research ----------------------------------------------------------------
    def save_research(self, date, check, model, res: dict, md, as_of) -> int:
        notes = res.get("notes") or {}
        cur = self.con.execute(
            "INSERT INTO research_runs (date,check_label,model,tickers,trail,tool_calls,latency_s,error,market,packet) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (date, check, model, json.dumps(res.get("tickers")), json.dumps(res.get("trail")),
             res.get("tool_calls"), res.get("latency_s"), res.get("error"), json.dumps(notes.get("market")),
             json.dumps(res.get("packet"), default=str)[:200000] if res.get("packet") else None))
        rid = cur.lastrowid
        arts = res.get("articles") or []
        if arts:
            from .research import cited_by
            cited_by(arts, notes)
            self.con.executemany(
                "INSERT INTO research_articles (run_id,date,title,publisher,via,published,url,summary,phase,found_by,cited_by) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                [(rid, date, a.get("title"), a.get("publisher"), a.get("via"), a.get("published"), a.get("url"),
                  a.get("summary"), a.get("phase"), json.dumps(a.get("found_by") or []), json.dumps(a.get("cited_by") or []))
                 for a in arts])
        m = notes.get("market")
        if m:
            self.con.execute("INSERT INTO opinions (run_id,date,ticker,stance,conviction,summary,changed,json) "
                             "VALUES (?,?,?,?,?,?,?,?)",
                             (rid, date, "_MARKET", m.get("stance"), None, m.get("summary"),
                              int(bool(m.get("changed_from_last"))), json.dumps(m)))
        for n in notes.get("tickers", []):
            ref = md.price(n["ticker"], as_of) if md.has(n["ticker"]) else None
            self.con.execute("INSERT INTO opinions (run_id,date,ticker,stance,conviction,summary,changed,json,ref_price) "
                             "VALUES (?,?,?,?,?,?,?,?,?)",
                             (rid, date, n["ticker"], n["stance"], n["conviction"], n.get("summary"),
                              int(bool(n.get("changed_from_last"))), json.dumps(n), ref))
        return rid

    def previous_opinions(self) -> dict:
        """Latest opinion per ticker (and the market), to show the model what it thought last time."""
        rows = self.con.execute(
            "SELECT ticker, date, stance, conviction, summary FROM opinions "
            "WHERE id IN (SELECT MAX(id) FROM opinions GROUP BY ticker)").fetchall()
        return {r["ticker"]: {"date": r["date"], "stance": r["stance"], "conviction": r["conviction"],
                              "summary": r["summary"]} for r in rows}

    def score_opinions(self, md) -> int:
        """Grade stances by what the price did 5 and 20 trading days later."""
        rows = self.con.execute("SELECT id, date, ticker, ref_price, fwd_5d, fwd_20d FROM opinions "
                                "WHERE ticker != '_MARKET' AND ref_price IS NOT NULL AND fwd_20d IS NULL").fetchall()
        n = 0
        for r in rows:
            if not md.has(r["ticker"]):
                continue
            s = md.closes[r["ticker"]].dropna()
            after = s.loc[s.index > r["date"][:10]]
            upd = {}
            if r["fwd_5d"] is None and len(after) >= 5:
                upd["fwd_5d"] = float(after.iloc[4]) / r["ref_price"] - 1
            if len(after) >= 20:
                upd["fwd_20d"] = float(after.iloc[19]) / r["ref_price"] - 1
            if upd:
                self.con.execute(f"UPDATE opinions SET {', '.join(k + '=?' for k in upd)} WHERE id=?",
                                 (*upd.values(), r["id"]))
                n += 1
        self.commit()
        return n

    # scoring -----------------------------------------------------------------
    def score_decisions(self, md, horizon: int = 20):
        """Fill in what each proposal's underlying did over the next `horizon` trading days.

        This is how you grade the AI: did the trades it rejected go on to lose money,
        and the ones it approved go on to make money?
        """
        rows = self.con.execute(
            "SELECT id, date, underlying, direction, ref_price FROM decisions WHERE fwd_ret_20d IS NULL").fetchall()
        n = 0
        for r in rows:
            if not md.has(r["underlying"]) or not r["ref_price"]:
                continue
            s = md.closes[r["underlying"]].dropna()
            after = s.loc[s.index > r["date"]]
            if len(after) < horizon:
                continue
            fwd = (float(after.iloc[horizon - 1]) / r["ref_price"] - 1) * r["direction"]
            self.con.execute("UPDATE decisions SET fwd_ret_20d=? WHERE id=?", (fwd, r["id"]))
            n += 1
        self.commit()
        return n
