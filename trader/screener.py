"""Weekly screener: rank a big universe with the bot's own entry rules and suggest watchlist changes.

The tactical bot only ever looks at its watchlist. This widens what it can find without making live
checks slower: once a week (or on demand) it downloads a year of prices for every stock in the chosen
indexes in one batch, applies the same rules the bot buys on (uptrend, 3-month momentum, RSI), ranks
the ones that pass by risk-adjusted momentum, has the AI read each top pick's news and veto anything
whose momentum isn't a real trend (a pending buyout, a one-off jump, trouble), and proposes swaps:
a few weak names out, strong approved ones in.

Nothing changes until you approve it in the dashboard (or `trader screen --apply`), unless you set
screener.auto_apply. Stocks the bots hold are never dropped. The approved list is stored in
runs/settings.json and used by live checks, previews, research and forward tests; backtests keep using
config.yaml's list, because a list picked with today's prices would let a backtest see the future.

Index member lists come from Wikipedia's constituent tables (Nasdaq-100: Nasdaq's own list first),
refreshed monthly and cached in runs/universe/. If one index can't be fetched the others still get
screened. Yahoo prices only: no Finnhub calls.
"""
from __future__ import annotations

import copy
import datetime as dt
import hashlib
import html
import html.parser
import json
import logging
import math
import re
import time
import urllib.request

import numpy as np
import pandas as pd

from .config import CACHE_DIR, RUNS_DIR

log = logging.getLogger(__name__)

UNIVERSES = {
    # label, then where to get the member list, tried in order: ("html", Wikipedia page with a
    # constituents table) or ("json", an API reply with a list of {"symbol": ...} rows)
    "sp500": ("S&P 500 (large caps)", [("html", "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies")]),
    "nasdaq100": ("Nasdaq-100", [("json", "https://api.nasdaq.com/api/quote/list-type/nasdaq100"),
                                 ("html", "https://en.wikipedia.org/wiki/Nasdaq-100")]),
    "sp400": ("S&P 400 (mid caps)", [("html", "https://en.wikipedia.org/wiki/List_of_S%26P_400_companies")]),
    "sp600": ("S&P 600 (small caps)", [("html", "https://en.wikipedia.org/wiki/List_of_S%26P_600_companies")]),
}
UNIVERSE_DIR = RUNS_DIR / "universe"
SCREEN_DIR = RUNS_DIR / "screener"
LATEST = SCREEN_DIR / "latest.json"
REFRESH_DAYS = 30

DEFAULTS = {
    "enabled": True,
    "universe": ["sp500", "nasdaq100"],
    "extra": [],                 # always include these tickers too
    "exclude": [],               # never suggest these
    "size": None,                # watchlist size to aim for (default: the current list's size)
    "max_changes": 4,            # at most this many swaps per screen, and per 7 days for automatic changes
    "max_per_sector": 3,         # never more than this many watchlist stocks from one sector (0 = no limit)
    "keep_rank": 40,             # a listed name that still qualifies stays while it ranks in the top N
    "min_price": 5.0,
    "min_dollar_volume": 20_000_000,   # 20-day average $ traded per day
    "min_vol": 0.15,             # volatility floor for the score (a nearly flat stock can't top the ranking)
    "pinned_vol": 0.06,          # under this 3-month volatility the price is "pinned" (e.g. a pending buyout): rejected
    "ai_review": True,           # the AI reads each pick's news and can veto it (never adds names)
    "ai_pool": 8,                # how many top-ranked new names it reviews (vetoed ones are replaced by the next)
    "auto_apply": False,
    "day": "sun",
    "time": "18:00",
}
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def settings_of(cfg: dict) -> dict:
    s = dict(DEFAULTS)
    s.update({k: v for k, v in (cfg.get("screener") or {}).items() if v is not None})
    s["universe"] = [u for u in (s["universe"] or []) if u in UNIVERSES] or ["sp500"]
    return s


# =========================================================================== universe (index members)
class _Tables(html.parser.HTMLParser):
    """Collects every <table> as rows of cell text (enough for Wikipedia's constituent tables)."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables, self._stack = [], []

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self._stack.append({"id": dict(attrs).get("id") or "", "rows": [], "row": None, "cell": None})
        elif not self._stack:
            return
        elif tag == "tr":
            self._stack[-1]["row"] = []
        elif tag in ("td", "th") and self._stack[-1]["row"] is not None:
            self._stack[-1]["cell"] = []
        elif tag == "br" and self._stack[-1]["cell"] is not None:
            self._stack[-1]["cell"].append(" ")

    def handle_endtag(self, tag):
        if not self._stack:
            return
        t = self._stack[-1]
        if tag in ("td", "th") and t["cell"] is not None and t["row"] is not None:
            t["row"].append(" ".join("".join(t["cell"]).split()))
            t["cell"] = None
        elif tag == "tr" and t["row"] is not None:
            if t["row"]:
                t["rows"].append(t["row"])
            t["row"] = None
        elif tag == "table":
            self.tables.append(self._stack.pop())

    def handle_data(self, data):
        if self._stack and self._stack[-1]["cell"] is not None:
            self._stack[-1]["cell"].append(data)


def _yahoo_symbol(s: str) -> str:
    return s.strip().upper().replace(".", "-").replace("/", "-")


def parse_members(page: str) -> list[dict]:
    """The constituents table: the one with a Symbol/Ticker column and the most rows."""
    p = _Tables()
    p.feed(page)
    best = []
    for t in p.tables:
        if not t["rows"]:
            continue
        head = [re.sub(r"\[[^\]]*\]", "", h).strip().lower() for h in t["rows"][0]]   # drop footnote marks
        sym_i = next((i for i, h in enumerate(head) if h in ("symbol", "ticker", "ticker symbol", "stock symbol")), None)
        if sym_i is None:
            continue
        name_i = next((i for i, h in enumerate(head) if h in ("security", "company", "company name", "name")), None)
        sec_i = next((i for i, h in enumerate(head) if "sector" in h or "industry" in h), None)
        out = []
        for r in t["rows"][1:]:
            if len(r) <= sym_i:
                continue
            cell = re.sub(r"\[[^\]]*\]", "", r[sym_i])
            sym = cell.split()[0] if cell.split() else ""
            if not sym or not all(c.isalnum() or c in ".-/" for c in sym) or len(sym) > 8:
                continue
            out.append({"symbol": _yahoo_symbol(sym),
                        "name": r[name_i] if name_i is not None and len(r) > name_i else "",
                        "sector": r[sec_i] if sec_i is not None and len(r) > sec_i else ""})
        if len(out) > len(best) or (len(out) == len(best) and t["id"] == "constituents"):
            best = out
    return best


def parse_json_members(text: str) -> list[dict]:
    """Any JSON reply that contains a list of rows with a "symbol" field (e.g. Nasdaq's list API)."""
    best = []

    def walk(x):
        nonlocal best
        if isinstance(x, list) and x and all(isinstance(r, dict) for r in x[:5]) and "symbol" in x[0]:
            rows = [{"symbol": _yahoo_symbol(str(r["symbol"])),
                     "name": str(r.get("companyName") or r.get("name") or ""), "sector": str(r.get("sector") or "")}
                    for r in x if r.get("symbol") and len(str(r["symbol"])) <= 8]
            if len(rows) > len(best):
                best = rows
        elif isinstance(x, dict):
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)
    walk(json.loads(text))
    return best


def _fetch(url: str) -> str:
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) ai-paper-trader/1.0 (screener; personal use)",
        "Accept": "application/json, text/html;q=0.9, */*;q=0.5"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8", "replace")


def universe(name: str, refresh: bool = False) -> tuple[list[dict], str]:
    """Members of one index, from the monthly cache or its sources (tried in order). Returns (members, note)."""
    label, sources = UNIVERSES[name]
    UNIVERSE_DIR.mkdir(parents=True, exist_ok=True)
    path = UNIVERSE_DIR / f"{name}.json"
    cached = None
    if path.exists():
        try:
            cached = json.loads(path.read_text())
        except ValueError:
            cached = None
    fresh = cached and (time.time() - cached.get("fetched", 0)) < REFRESH_DAYS * 86400
    if cached and fresh and not refresh:
        return cached["members"], f"{label}: {len(cached['members'])} stocks (list from {cached['date']})"
    errors = []
    for kind, url in sources:
        try:
            text = _fetch(url)
            members = parse_json_members(text) if kind == "json" else parse_members(text)
            if len(members) < 50:
                raise ValueError(f"only found {len(members)} members")
            path.write_text(json.dumps({"fetched": time.time(), "date": dt.date.today().isoformat(),
                                        "source": url, "members": members}))
            return members, f"{label}: {len(members)} stocks (list refreshed today)"
        except Exception as e:
            errors.append(f"{url.split('/')[2]}: {type(e).__name__}: {str(e)[:100]}")
    if cached:
        log.warning("couldn't refresh %s (%s); using the list from %s", name, "; ".join(errors), cached["date"])
        return cached["members"], f"{label}: {len(cached['members'])} stocks (refresh failed, list from {cached['date']})"
    raise RuntimeError(f"Couldn't get the {label} member list ({'; '.join(errors)})")


def _download(symbols: list[str], chunk: int = 100) -> tuple[pd.DataFrame, pd.DataFrame]:
    """~14 months of daily closes + volumes for every symbol (cached for the day)."""
    import yfinance as yf

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    digest = hashlib.md5(",".join(sorted(symbols)).encode()).hexdigest()[:8]
    base = CACHE_DIR / f"screen_{dt.date.today()}_{digest}"
    cp, vp = base.with_name(base.name + "_close.csv"), base.with_name(base.name + "_vol.csv")
    if cp.exists() and vp.exists():
        return pd.read_csv(cp, index_col=0, parse_dates=True), pd.read_csv(vp, index_col=0, parse_dates=True)
    start = dt.date.today() - dt.timedelta(days=430)
    closes, vols = [], []
    for i in range(0, len(symbols), chunk):
        part = symbols[i:i + chunk]
        print(f"  prices {i + 1}-{i + len(part)} of {len(symbols)}...", flush=True)
        for attempt in range(2):
            try:
                raw = yf.download(part, start=start, auto_adjust=True, progress=False, group_by="column", threads=True)
                break
            except Exception as e:
                if attempt:
                    log.warning("price download failed for %d symbols: %s", len(part), e)
                    raw = None
                time.sleep(3)
        if raw is None or raw.empty:
            continue
        if isinstance(raw.columns, pd.MultiIndex):
            closes.append(raw["Close"])
            vols.append(raw["Volume"])
        else:
            closes.append(raw[["Close"]].rename(columns={"Close": part[0]}))
            vols.append(raw[["Volume"]].rename(columns={"Volume": part[0]}))
    if not closes:
        raise RuntimeError("Yahoo returned no prices for the screen (network problem?)")
    c = pd.concat(closes, axis=1).sort_index()
    v = pd.concat(vols, axis=1).sort_index()
    c.index = pd.to_datetime(c.index).tz_localize(None).normalize()
    v.index = pd.to_datetime(v.index).tz_localize(None).normalize()
    c.to_csv(cp)
    v.to_csv(vp)
    return c, v


# =========================================================================== scoring
def _rsi(h: pd.Series, n: int = 14) -> float:
    d = h.diff().dropna().iloc[-(n * 5):]
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean().iloc[-1]
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean().iloc[-1]
    return 100.0 if dn == 0 else float(100 - 100 / (1 + up / dn))


def evaluate(sym: str, h: pd.Series, vol: pd.Series | None, t: dict, s: dict) -> dict:
    """The bot's own entry checks for one stock, plus liquidity and a momentum score."""
    h = h.dropna()
    row = {"symbol": sym}
    if len(h) < 210:
        row.update(qualifies=False, eligible=False, why=["less than ~10 months of price history"])
        return row
    px = float(h.iloc[-1])
    sma50, sma200 = float(h.iloc[-50:].mean()), float(h.iloc[-200:].mean())
    ret_1m = px / float(h.iloc[-21]) - 1
    ret_3m = px / float(h.iloc[-63]) - 1
    ret_6m = px / float(h.iloc[-126]) - 1 if len(h) >= 126 else None
    rets = np.log(h).diff().dropna()
    vol_3m = float(rets.iloc[-63:].std() * math.sqrt(252)) or 1e-9
    rsi = _rsi(h)
    dv = None
    if vol is not None:
        v = vol.reindex(h.index).iloc[-20:]
        dv = float((h.iloc[-20:] * v).mean()) if v.notna().any() else None
    why, liquid = [], True
    if px < s["min_price"]:
        why.append(f"price ${px:.2f} under ${s['min_price']:g}")
        liquid = False
    if dv is not None and dv < s["min_dollar_volume"]:
        why.append(f"only ${dv / 1e6:.1f}M traded a day (min ${s['min_dollar_volume'] / 1e6:g}M)")
        liquid = False
    if not px > sma50:
        why.append("price below its 50-day average")
    if not sma50 > sma200:
        why.append("50-day average below the 200-day")
    if ret_3m < t["min_momentum_3m"]:
        why.append(f"3-month momentum {ret_3m:+.1%} under {t['min_momentum_3m']:.0%}")
    if rsi >= 75:
        why.append(f"RSI {rsi:.0f}: overbought")
    if vol_3m < float(s.get("pinned_vol") or 0):
        why.append(f"price pinned: only {vol_3m:.0%} volatility over 3 months, so it's barely moving "
                   "(typical of a pending buyout at a fixed price): no room to trend")
    row.update(price=round(px, 2), ret_1m=round(ret_1m, 4), ret_3m=round(ret_3m, 4),
               ret_6m=round(ret_6m, 4) if ret_6m is not None else None, rsi14=round(rsi, 1),
               vol_3m=round(vol_3m, 3), dollar_volume=round(dv) if dv else None,
               pct_from_high=round(px / float(h.iloc[-252:].max()) - 1, 4),
               # risk-adjusted momentum: return per unit of volatility, so a steady climber outranks a lottery ticket.
               # Volatility is floored (default 15%/yr): a stock pinned near a buyout price barely moves, and a
               # tiny gain divided by near-zero volatility would otherwise rank first.
               score=round(ret_3m / max(vol_3m, float(s.get("min_vol") or 0)), 3),
               eligible=liquid, qualifies=not why, why=why)
    return row


def held_symbols() -> set[str]:
    """Underlying tickers of every non-core position in the live account and forward tests."""
    from .broker import Portfolio
    from .db import DB
    out = set()
    paths = [RUNS_DIR / "live.db"] + sorted(RUNS_DIR.glob("fwd_*.db"))
    for p in paths:
        if not p.exists():
            continue
        try:
            db = DB(p)
            for (bot,) in db.con.execute("SELECT name FROM bots"):
                st = db.load_state(bot)
                if st:
                    for pos in Portfolio.from_dict(st).positions.values():
                        if pos.bucket != "core":
                            out.add(pos.key.split()[0])
        except Exception as e:
            log.debug("couldn't read holdings from %s: %s", p, e)
    return out


# =========================================================================== AI review of the picks
REVIEW_SCHEMA = {
    "type": "object",
    "properties": {"reviews": {"type": "array", "items": {
        "type": "object",
        "properties": {"ticker": {"type": "string"},
                       "decision": {"type": "string", "enum": ["approve", "reject"]},
                       "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                       "reason": {"type": "string", "minLength": 5, "maxLength": 400}},
        "required": ["ticker", "decision", "confidence", "reason"]}}},
    "required": ["reviews"],
}

REVIEW_PROMPT = """You review stocks that a momentum screener wants to ADD to a trading watchlist.
Every stock below already passed the numbers: uptrend (price above its 50-day average, 50-day above
the 200-day), positive 3-month momentum, RSI under 75, liquid. A trend-following bot may later buy
them and hold for weeks while the trend continues. You only see each stock's numbers and recent
headlines; you are not predicting prices.

Your job is to catch cases where the momentum is NOT a real, continuing trend. REJECT a stock when
its headlines or numbers show any of these:
- it is being acquired / taken private / merging at a fixed price (the price is capped at the deal price)
- the move is one jump from a single event (buyout rumor, FDA decision, earnings gap, index inclusion)
  rather than a steady trend: e.g. most of the 3-month gain came in the last month with nothing behind it
- bankruptcy, delisting, going-concern doubts, fraud, SEC or accounting investigations, a halted trading
- a reverse split, spin-off or special dividend that makes the price history misleading
APPROVE otherwise. Headlines that say nothing relevant are NOT a reason to reject: no news is fine.
Sector balance and position limits are handled by separate rules: do NOT reject a stock because of its
sector, other holdings, industry, or valuation. Judge each stock only on its own news and numbers.

Return one review per ticker, using the ticker exactly as given. "reason": 1-2 plain sentences citing
the headline or number you relied on. "confidence": 0-1, how sure you are of the decision."""


def _live_model(cfg: dict) -> str:
    """The live account's model (set in the dashboard), else ai.model."""
    p = RUNS_DIR / "live.db"
    if p.exists():
        try:
            from .db import DB
            m = DB(p).get_meta("model")
            if m:
                return m
        except Exception:
            pass
    return cfg["ai"]["model"]


def ai_review(cfg: dict, cands: list[dict], current_rows: list[dict] | None = None) -> dict:
    """Ask the model to approve or veto each candidate, given its numbers and recent headlines.
    Returns {"model", "server", "seconds", "reviews": {ticker: {...}}}. Raises on any failure, and the
    caller treats a failure as "nothing approved automatically"."""
    from . import compute
    from .llm import sampling
    from .research import Sources
    t0 = time.time()
    rcfg = cfg.get("research") or {}
    src = Sources(None, dt.date.today(), int(rcfg.get("news_lookback_days", 7)))
    items = []
    for r in cands:
        news = src.get_news(r["symbol"], 4)
        items.append({
            "ticker": r["symbol"], "name": r.get("name") or "", "sector": r.get("sector") or "",
            "rank": r.get("rank"), "price": r.get("price"),
            "return_1m": r.get("ret_1m"), "return_3m": r.get("ret_3m"), "return_6m": r.get("ret_6m"),
            "rsi14": r.get("rsi14"), "volatility_3m_annual": r.get("vol_3m"), "below_52w_high": r.get("pct_from_high"),
            "share_of_3m_gain_in_last_month": (round(r["ret_1m"] / r["ret_3m"], 2)
                                               if r.get("ret_1m") is not None and r.get("ret_3m") else None),
            "headlines": [{k: a.get(k) for k in ("published", "publisher", "title")}
                          for a in news.get("articles") or []] or "no recent headlines found",
        })
    user = ("Candidates to add (best-ranked first):\n" + json.dumps(items, indent=1)
            + "\n\nReview every candidate on its own news and numbers.")
    model = _live_model(cfg)
    ai = cfg["ai"]
    body = {"model": model, "think": False, "format": REVIEW_SCHEMA,
            "messages": [{"role": "system", "content": REVIEW_PROMPT}, {"role": "user", "content": user}],
            "options": {**sampling(ai, 0.0), "num_ctx": 8192}}
    msg = compute.chat(body, float(ai.get("timeout_s", 180)), float(ai.get("deadline_s", 600)),
                       server=ai.get("compute") or compute.preferred("research", cfg), cfg=cfg)
    if msg.get("_schema_errors"):
        raise ValueError("the reply didn't match the review format: " + "; ".join(msg["_schema_errors"][:3]))
    out = json.loads(msg["content"])
    reviews = {}
    for rv in out.get("reviews") or []:
        t = _yahoo_symbol(str(rv.get("ticker", "")))
        if t:
            reviews[t] = {"decision": rv["decision"], "confidence": rv.get("confidence"), "reason": rv.get("reason", "")}
    return {"model": model, "server": msg.get("_server"), "seconds": round(time.time() - t0, 1), "reviews": reviews,
            "headlines": {i["ticker"]: i["headlines"] for i in items}}


# =========================================================================== the screen
def run(cfg: dict, refresh_universe: bool = False, universes: list[str] | None = None, ai: bool | None = None) -> dict:
    s = settings_of(cfg)
    if ai is not None:
        s["ai_review"] = ai
    if universes:
        s["universe"] = [u for u in universes if u in UNIVERSES] or s["universe"]
    t = cfg["tactical"]
    base = list(cfg.get("_config_watchlist") or t["watchlist"])
    current = active_watchlist(cfg)
    size = int(s["size"] or len(current) or len(base) or 12)
    t0 = time.time()

    members, notes = {}, []
    failed = []
    for u in s["universe"]:
        try:
            ms, note = universe(u, refresh_universe)
        except RuntimeError as e:            # one index unavailable: screen the others, say so
            failed.append(str(e))
            print(f"  skipping: {e}", flush=True)
            continue
        for m in ms:
            members.setdefault(m["symbol"], {**m, "index": []})["index"].append(u)
        notes.append(note)
    if not notes:
        raise RuntimeError("Couldn't get any index member list: " + " | ".join(failed))
    for sym in s["extra"]:
        members.setdefault(_yahoo_symbol(sym), {"symbol": _yahoo_symbol(sym), "name": "", "sector": "", "index": ["extra"]})
    for sym in current:   # always score the current list, even names outside the indexes
        members.setdefault(sym, {"symbol": sym, "name": "", "sector": "", "index": ["watchlist"]})
    skip = set(cfg["core"]["targets"]) | {cfg["benchmark"]} | {_yahoo_symbol(x) for x in s["exclude"]}
    syms = sorted(m for m in members if m not in skip)
    print(f"Screening {len(syms)} stocks: " + "; ".join(notes), flush=True)
    closes, vols = _download(syms)

    rows = []
    for sym in syms:
        if sym not in closes.columns:
            rows.append({"symbol": sym, "qualifies": False, "eligible": False, "why": ["no price data from Yahoo"]})
            continue
        r = evaluate(sym, closes[sym], vols[sym] if sym in vols.columns else None, t, s)
        r.update(name=members[sym].get("name", ""), sector=members[sym].get("sector", ""), index=members[sym]["index"])
        rows.append(r)
    qual = sorted((r for r in rows if r["qualifies"]), key=lambda r: -r["score"])
    for i, r in enumerate(qual, 1):
        r["rank"] = i
    by = {r["symbol"]: r for r in rows}
    held = held_symbols()

    # ---- proposal: swap weak listed names for strong new ones, at most max_changes, held names never dropped,
    # and never more than max_per_sector stocks from one sector (counted here in code, not by the AI)
    cap = int(s.get("max_per_sector") or 0)

    def sec(sym):
        return ((by.get(sym) or {}).get("sector") or (members.get(sym) or {}).get("sector") or "").strip()

    def weakness(sym):
        r = by.get(sym) or {}
        if not r.get("qualifies"):
            return (0, r.get("score") if r.get("score") is not None else -99)
        return (1, -r["rank"])     # qualifies: lower rank = weaker
    crowd = {}                     # sectors already over the limit: their weakest non-held names can be swapped out
    if cap:
        groups: dict = {}
        for c in current:
            if sec(c):
                groups.setdefault(sec(c), []).append(c)
        for sname, ms in groups.items():
            if len(ms) > cap:
                for c in sorted((c for c in ms if c not in held), key=weakness)[:len(ms) - cap]:
                    crowd[c] = f"sector limit: {len(ms)} {sname} stocks on the list (max {cap}), and this is the weakest of them"
    weak = sorted((c for c in current if c not in held and (c in crowd or
                   not (by.get(c) or {}).get("qualifies") or by[c]["rank"] > s["keep_rank"])), key=weakness)
    sector_skipped = []
    cands = [r for r in qual if r["symbol"] not in current]
    if cap:   # don't spend AI reviews on names whose sector is already full of stocks that are staying
        staying: dict = {}
        for c in current:
            if c not in weak and sec(c):
                staying[sec(c)] = staying.get(sec(c), 0) + 1
        keep_c = []
        for r in cands:
            if sec(r["symbol"]) and staying.get(sec(r["symbol"]), 0) >= cap:
                sector_skipped.append({"symbol": r["symbol"], "rank": r["rank"], "sector": sec(r["symbol"]),
                                       "why": f"{sec(r['symbol'])} already has {staying[sec(r['symbol'])]} stocks on the list (max {cap})"})
            else:
                keep_c.append(r)
        cands = keep_c
    review, rejected = None, []
    if s["ai_review"] and cands:
        pool = cands[:max(1, int(s["ai_pool"]))]
        print(f"AI review of the top {len(pool)} new names (reading their news)...", flush=True)
        try:
            review = ai_review(cfg, pool)
            for r in pool:
                # fail safe: a stock the AI didn't answer for isn't added
                r["ai"] = review["reviews"].get(r["symbol"]) or {"decision": "reject", "confidence": None,
                                                               "reason": "the AI didn't return a review for it"}
                r["headlines"] = review["headlines"].get(r["symbol"])
            rejected = [r for r in pool if r["ai"]["decision"] != "approve"]
            cands = [r for r in pool if r["ai"]["decision"] == "approve"]
        except Exception as e:
            review = {"error": f"{type(e).__name__}: {str(e)[:200]}"}
            print(f"  AI review failed ({review['error']}): suggestions are by the numbers only and wait for your approval",
                  flush=True)
    adds, drops, pairs = [], [], []

    def count(sname, drop_next=None):
        return (sum(1 for c in current if c not in drops and c != drop_next and sec(c) == sname)
                + sum(1 for a in adds if sec(a) == sname))
    room = max(0, size - len(current))
    for r in cands:
        if len(adds) >= s["max_changes"]:
            break
        sym, sname = r["symbol"], sec(r["symbol"])
        if room > 0:
            if cap and sname and count(sname) >= cap:
                sector_skipped.append({"symbol": sym, "rank": r["rank"], "sector": sname,
                                       "why": f"{sname} would have {count(sname) + 1} stocks (max {cap})"})
                continue
            adds.append(sym)
            pairs.append((sym, None))
            room -= 1
        elif weak:
            out_ = weak[0]
            if cap and sname and count(sname, out_) >= cap:
                # swapping out a weak name from the same sector keeps the count level
                same = next((w for w in weak if sec(w) == sname), None)
                if same is not None and count(sname, same) < cap:
                    out_ = same
                else:
                    sector_skipped.append({"symbol": sym, "rank": r["rank"], "sector": sname,
                                           "why": f"{sname} would have {count(sname, out_) + 1} stocks (max {cap})"})
                    continue
            weak.remove(out_)
            drops.append(out_)
            adds.append(sym)
            pairs.append((sym, out_))
        else:
            break
    extra_drop = len(current) + len(adds) - len(drops) - size
    while extra_drop > 0 and weak:            # list is bigger than the target size: trim the weakest
        drops.append(weak.pop(0))
        extra_drop -= 1

    def drop_reason(sym):
        r = by.get(sym) or {}
        if sym in crowd and r.get("qualifies"):
            return crowd[sym]
        if r.get("qualifies"):
            return f"still qualifies but ranks #{r['rank']} of {len(qual)}, outside the top {s['keep_rank']}"
        return "; ".join(r.get("why") or ["no data"])
    keep = [c for c in current if c not in drops]
    proposed = keep + adds
    out = {
        "date": dt.datetime.now().isoformat(timespec="seconds"),
        "prices_as_of": str(closes.index.max().date()) if len(closes) else None,
        "universe": s["universe"], "universe_notes": notes, "universe_failed": failed,
        "counts": {"scanned": len(syms), "with_data": sum(1 for r in rows if "price" in r),
                   "liquid": sum(1 for r in rows if r.get("eligible")), "qualified": len(qual)},
        "settings": {k: s[k] for k in ("size", "max_changes", "keep_rank", "min_price", "min_dollar_volume")} | {"size": size},
        "current": current, "config_list": base, "held": sorted(held & set(current)),
        "proposed": proposed,
        "adds": [by[a] for a in adds],
        "drops": [{"symbol": d, "why": drop_reason(d), **{k: (by.get(d) or {}).get(k) for k in ("ret_3m", "score", "rank", "price")}}
                  for d in drops],
        "current_rows": [by.get(c) or {"symbol": c} for c in current],
        "top": qual[:30],
        "sector_skipped": sector_skipped[:12],
        "sectors": {c: sec(c) for c in set(current) | set(adds)},
        "ai_review": None if review is None else {
            k: review.get(k) for k in ("model", "server", "seconds", "error")} | {
            "reviewed": len(review.get("reviews") or {}), "approved": len(cands) if not review.get("error") else None,
            "rejected": [{"symbol": r["symbol"], "rank": r.get("rank"), "name": r.get("name"), "sector": r.get("sector"),
                          "ret_3m": r.get("ret_3m"), **r["ai"], "headlines": r.get("headlines")} for r in rejected]},
        "seconds": round(time.time() - t0, 1),
        "status": "pending" if (adds or drops) else "no changes",
    }
    SCREEN_DIR.mkdir(parents=True, exist_ok=True)
    (SCREEN_DIR / f"screen_{dt.datetime.now():%Y%m%d_%H%M}.json").write_text(json.dumps(out, indent=1))
    LATEST.write_text(json.dumps(out, indent=1))
    # auto-apply only when the AI review ran cleanly (or is turned off), and at most max_changes automatic
    # swaps per 7 days however often the screen runs; anything held back waits for you on the Watchlist page
    if s["auto_apply"] and (adds or drops):
        used = recent_auto_swaps()
        budget = max(0, int(s["max_changes"]) - used)
        out["auto_budget"] = {"used_7d": used, "limit": int(s["max_changes"]), "left": budget}
        if (review or {}).get("error"):
            out["held_back"] = "Not applied automatically because the AI review failed; approve by hand or rerun."
        elif budget <= 0:
            out["held_back"] = (f"Not applied automatically: the screener already made {used} automatic swap(s) in the "
                                f"last 7 days (limit {s['max_changes']}). Approve by hand if you want them now.")
        else:
            take = pairs[:budget]
            a_ = [a for a, _ in take]
            d_ = [d for _, d in take if d]
            if len(take) == len(pairs):           # everything fits: include any size trims too
                d_ = list(drops)
            apply(cfg, a_, d_, source="screener (auto)")
            out["status"] = "applied"
            out["applied"] = {"adds": a_, "drops": d_, "at": dt.datetime.now().isoformat(timespec="seconds")}
            if len(take) < len(pairs):
                out["held_back"] = (f"Applied {len(take)} of {len(pairs)} swaps automatically (limit {s['max_changes']} "
                                    f"per 7 days, {used} already used). The rest weren't applied.")
        LATEST.write_text(json.dumps(out, indent=1))
    return out


def recent_auto_swaps(days: int = 7) -> int:
    """How many names the screener added automatically in the last `days` days (manual approvals don't count)."""
    from .compute import load_settings
    cutoff = (dt.datetime.now() - dt.timedelta(days=days)).isoformat(timespec="seconds")
    return sum(len(e.get("added") or []) for e in load_settings().get("watchlist_log") or []
               if str(e.get("by", "")).startswith("screener (auto)") and str(e.get("at", "")) >= cutoff)


# =========================================================================== the active list
def active_watchlist(cfg: dict) -> list[str]:
    from .compute import load_settings
    w = (load_settings().get("watchlist") or {}).get("tactical")
    return list(w) if w else list(cfg.get("_config_watchlist") or cfg["tactical"]["watchlist"])


def effective(cfg: dict) -> dict:
    """cfg with the approved tactical watchlist (live checks, previews, research, forward tests).
    Keeps config.yaml's list under _config_watchlist."""
    out = copy.deepcopy(cfg)
    out["_config_watchlist"] = list(cfg.get("_config_watchlist") or cfg["tactical"]["watchlist"])
    out["tactical"]["watchlist"] = active_watchlist(cfg)
    return out


def latest() -> dict | None:
    try:
        return json.loads(LATEST.read_text())
    except (OSError, ValueError):
        return None


def _log_change(s: dict, entry: dict):
    s.setdefault("watchlist_log", []).insert(0, entry)
    s["watchlist_log"] = s["watchlist_log"][:30]


def apply(cfg: dict, adds: list[str], drops: list[str], source: str = "you (dashboard)") -> list[str]:
    """Approve changes: drops come off the active list, adds go on. Held stocks are never dropped."""
    from .compute import _edit_settings
    held = held_symbols()
    adds = [_yahoo_symbol(a) for a in adds if a]
    drops = [_yahoo_symbol(d) for d in drops if d and _yahoo_symbol(d) not in held]
    result = {}

    def edit(s):
        cur = list((s.get("watchlist") or {}).get("tactical") or
                   cfg.get("_config_watchlist") or cfg["tactical"]["watchlist"])
        new = [c for c in cur if c not in drops] + [a for a in adds if a not in cur]
        s["watchlist"] = {"tactical": new, "applied": dt.datetime.now().isoformat(timespec="seconds"), "source": source}
        _log_change(s, {"at": s["watchlist"]["applied"], "by": source,
                        "added": [a for a in adds if a not in cur], "removed": [d for d in drops if d in cur]})
        result["list"] = new
    _edit_settings(edit)
    lt = latest()
    if lt and lt.get("status") == "pending":
        lt["status"] = "applied"
        lt["applied"] = {"adds": adds, "drops": drops, "at": dt.datetime.now().isoformat(timespec="seconds")}
        LATEST.write_text(json.dumps(lt, indent=1))
    return result["list"]


def reset(cfg: dict) -> list[str]:
    from .compute import _edit_settings

    def edit(s):
        if s.get("watchlist"):
            _log_change(s, {"at": dt.datetime.now().isoformat(timespec="seconds"), "by": "reset to config.yaml",
                            "added": [], "removed": []})
        s.pop("watchlist", None)
    _edit_settings(edit)
    return list(cfg.get("_config_watchlist") or cfg["tactical"]["watchlist"])


def dismiss() -> None:
    lt = latest()
    if lt and lt.get("status") == "pending":
        lt["status"] = "dismissed"
        LATEST.write_text(json.dumps(lt, indent=1))


def due(cfg: dict, now: dt.datetime, last_run: str | None) -> bool:
    """Is the weekly screen due? (configured day + time, ET, not yet run this week)"""
    s = settings_of(cfg)
    if not s["enabled"]:
        return False
    try:
        day = DAYS.index(str(s["day"]).lower()[:3])
        hh, mm = (int(x) for x in str(s["time"]).split(":"))
    except (ValueError, TypeError):
        day, hh, mm = 6, 18, 0
    week_start = (now - dt.timedelta(days=now.weekday())).date()
    slot = dt.datetime.combine(week_start + dt.timedelta(days=day), dt.time(hh, mm), tzinfo=now.tzinfo)
    return now >= slot and (not last_run or last_run < slot.isoformat())
