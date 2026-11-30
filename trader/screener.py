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
    # every stock listed on Nasdaq, NYSE and AMEX, with market cap, price and sector (Nasdaq's public screener)
    "us_all": ("All US-listed stocks", [("json", "https://api.nasdaq.com/api/screener/stocks?tableonly=true&limit=25&download=true")]),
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

VALUE_DEFAULTS = {
    "enabled": True,
    "min_market_cap": 300_000_000,   # $300M and up: small caps included, micro caps out
    "min_price": 5.0,
    "min_dollar_volume": 5_000_000,  # smaller companies trade less; $5M a day is still tradeable
    "max_ps": 2.0,                   # price-to-sales under 2
    "min_current_ratio": 1.2,        # current assets cover short-term bills with room to spare
    "max_debt_equity": 1.0,          # debt no bigger than shareholders' equity
    "min_roe_financials": 8.0,       # banks/insurers: current ratio and debt/equity don't apply; need ROE >= 8%
    "require_profit": True,          # positive net margin over the last 12 months
    "fundamentals_pool": 120,        # check fundamentals for this many of the best uptrends (1 Finnhub call each, cached a week)
    "size": 12,
    "exclude": [],
}


def value_settings_of(cfg: dict) -> dict:
    """value_screen settings; swap rules (max_changes, keep_rank, sector limit, AI review, auto-apply,
    schedule) come from screener: unless value_screen sets its own."""
    base = settings_of(cfg)
    s = {k: base[k] for k in ("max_changes", "keep_rank", "max_per_sector", "ai_review", "ai_pool", "auto_apply",
                              "min_vol", "pinned_vol")}
    s.update(VALUE_DEFAULTS)
    s.update({k: v for k, v in (cfg.get("value_screen") or {}).items() if v is not None})
    s["universe"] = ["us_all"]
    s["extra"] = []
    return s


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


def _num(v) -> float | None:
    """'$1,234.5' / '1234' / 1234 -> 1234.5; blanks and 'NA' -> None."""
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).replace("$", "").replace(",", "").strip())
    except ValueError:
        return None


def parse_json_members(text: str) -> list[dict]:
    """Any JSON reply that contains a list of rows with a "symbol" field (e.g. Nasdaq's list API)."""
    best = []

    def walk(x):
        nonlocal best
        if isinstance(x, list) and x and all(isinstance(r, dict) for r in x[:5]) and "symbol" in x[0]:
            rows = [{"symbol": _yahoo_symbol(str(r["symbol"]).strip()),
                     "name": str(r.get("companyName") or r.get("name") or "").strip(),
                     "sector": str(r.get("sector") or "").strip(),
                     **({"market_cap": _num(r.get("marketCap"))} if r.get("marketCap") not in (None, "") else {}),
                     **({"last": _num(r.get("lastsale") or r.get("lastSale"))} if (r.get("lastsale") or r.get("lastSale")) else {})}
                    for r in x if r.get("symbol") and len(str(r["symbol"]).strip()) <= 8]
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
            need = 1000 if name == "us_all" else 50       # a short reply means a truncated or changed page
            if len(members) < need:
                raise ValueError(f"only found {len(members)} members (expected {need}+)")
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
    h = h[h > 0]                 # Yahoo sometimes has a 0 or negative price for a day: bad data, not a real price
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
    vol_3m = float(rets.iloc[-63:].std() * math.sqrt(252))
    if not math.isfinite(vol_3m) or vol_3m <= 0:
        row.update(qualifies=False, eligible=False, why=["price history too patchy to measure (bad data from Yahoo)"])
        return row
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


# =========================================================================== fundamentals (value list)
FUND_CACHE = RUNS_DIR / "fundamentals.json"
FUND_KEYS = ("psTTM", "psAnnual", "currentRatioQuarterly", "currentRatioAnnual", "totalDebt/totalEquityQuarterly",
             "totalDebt/totalEquityAnnual", "netProfitMarginTTM", "netProfitMarginAnnual", "roeTTM", "roeRfy",
             "marketCapitalization")
_NAME_SKIP = re.compile(r"\b(warrants?|rights?|units?|preferred|depositary|notes due|acquisition corp)\b", re.I)


def _first(m: dict, *keys):
    for k in keys:
        v = m.get(k)
        if isinstance(v, (int, float)) and not (isinstance(v, float) and math.isnan(v)):
            return float(v)
    return None


def fundamentals(symbols: list[str], max_calls: int) -> tuple[dict, int, list[str]]:
    """Finnhub basic financials for each symbol, cached for 7 days in runs/fundamentals.json.
    Returns ({symbol: metrics}, calls made, errors)."""
    from . import finnhub
    try:
        cache = json.loads(FUND_CACHE.read_text())
    except (OSError, ValueError):
        cache = {}
    out, calls, errors = {}, 0, []
    fresh = (dt.date.today() - dt.timedelta(days=7)).isoformat()
    for sym in symbols:
        c = cache.get(sym)
        if c and c.get("at", "") >= fresh:
            out[sym] = c["m"]
            continue
        if calls >= max_calls or not finnhub.api_key():
            continue
        try:
            m = finnhub.metrics(sym)
            calls += 1
            out[sym] = {k: m.get(k) for k in FUND_KEYS if k in m}
            cache[sym] = {"at": dt.date.today().isoformat(), "m": out[sym]}
        except Exception as e:
            calls += 1
            errors.append(f"{sym}: {str(e)[:80]}")
            if "401" in str(e) or "no Finnhub API key" in str(e):
                break
    try:
        FUND_CACHE.parent.mkdir(parents=True, exist_ok=True)
        FUND_CACHE.write_text(json.dumps(cache))
    except OSError:
        pass
    return out, calls, errors


def value_check(m: dict | None, sector: str, vs: dict) -> tuple[dict, list[str]]:
    """Price-to-sales, balance sheet and profitability. Returns (facts, reasons it fails)."""
    if m is None:
        return {}, ["no fundamentals checked (outside the top uptrends this week, or Finnhub unavailable)"]
    ps = _first(m, "psTTM", "psAnnual")
    cr = _first(m, "currentRatioQuarterly", "currentRatioAnnual")
    de = _first(m, "totalDebt/totalEquityQuarterly", "totalDebt/totalEquityAnnual")
    nm = _first(m, "netProfitMarginTTM", "netProfitMarginAnnual")
    roe = _first(m, "roeTTM", "roeRfy")
    facts = {"ps": ps, "current_ratio": cr, "debt_equity": de, "net_margin": nm, "roe": roe}
    why = []
    if ps is None:
        why.append("no price-to-sales data")
    elif ps <= 0 or ps > vs["max_ps"]:
        why.append(f"price-to-sales {ps:.1f} (max {vs['max_ps']:g})")
    fin = any(w in (sector or "").lower() for w in ("financ", "bank", "insur"))
    if fin:
        if roe is None or roe < vs["min_roe_financials"]:
            why.append(f"financial company with ROE {'unknown' if roe is None else f'{roe:.0f}%'} "
                       f"(needs {vs['min_roe_financials']:g}%+; current ratio and debt/equity don't apply to banks/insurers)")
    else:
        if cr is None:
            why.append("no balance-sheet data (current ratio)")
        elif cr < vs["min_current_ratio"]:
            why.append(f"current ratio {cr:.2f} (min {vs['min_current_ratio']:g}): thin cover for short-term bills")
        if de is not None and de > vs["max_debt_equity"]:
            why.append(f"debt/equity {de:.2f} (max {vs['max_debt_equity']:g})")
    if vs["require_profit"] and (nm is None or nm <= 0):
        why.append("not profitable over the last 12 months" if nm is not None else "no profit-margin data")
    return facts, why


# =========================================================================== the screen
def run(cfg: dict, refresh_universe: bool = False, universes: list[str] | None = None, ai: bool | None = None,
        lst: str = "main") -> dict:
    value = lst == "value"
    s = value_settings_of(cfg) if value else settings_of(cfg)
    if ai is not None:
        s["ai_review"] = ai
    if universes and not value:
        s["universe"] = [u for u in universes if u in UNIVERSES] or s["universe"]
    t = cfg["tactical"]
    base = _config_list(cfg, lst)
    current = active_watchlist(cfg, lst)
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
        if value:   # broad market: listed operating companies of a tradeable size only
            before = len(ms)
            ms = [m for m in ms if (m.get("market_cap") or 0) >= s["min_market_cap"] and (m.get("last") or 0) >= s["min_price"]
                  and re.fullmatch(r"[A-Z]{1,5}(-[A-Z])?", m["symbol"]) and not _NAME_SKIP.search(m.get("name") or "")]
            note = f"{note}; {len(ms)} worth ${s['min_market_cap'] / 1e6:,.0f}M+ and over ${s['min_price']:g} (of {before})"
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
    if value:   # the value list looks for stocks the main list doesn't already cover
        skip |= set(active_watchlist(cfg))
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
    fund_note = None
    if value:
        # value + quality: fundamentals for the best uptrends (and the current list), then keep only passers
        want = [r["symbol"] for r in qual[:int(s["fundamentals_pool"])]] + [c for c in current if c not in
                                                                             {r["symbol"] for r in qual[:int(s["fundamentals_pool"])]}]
        print(f"Checking fundamentals (price-to-sales, balance sheet, profit) for {len(want)} uptrending stocks...", flush=True)
        fm, calls, ferr = fundamentals(want, int(s["fundamentals_pool"]) + len(current))
        passed = []
        for r in rows:
            if r["symbol"] not in fm and r["symbol"] not in want:
                continue
            facts, why = value_check(fm.get(r["symbol"]), r.get("sector") or (members.get(r["symbol"]) or {}).get("sector", ""), s)
            r["fundamentals"] = facts
            if why:
                r["why"] = list(r.get("why") or []) + why
                r["qualifies"] = False
            elif r.get("qualifies"):
                passed.append(r)
        fund_note = {"checked": len(want), "finnhub_calls": calls, "errors": ferr[:5],
                     "passed": len(passed), "uptrends": len(qual)}
        if not fm and ferr:
            raise RuntimeError("Couldn't get any fundamentals from Finnhub: " + "; ".join(ferr[:3]))
        qual = sorted(passed, key=lambda r: -r["score"])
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
        # review enough names to fill what's needed even after a few vetoes (an empty list needs `size`)
        need = size if not current else int(s["max_changes"])
        pool = cands[:max(1, int(s["ai_pool"]), need + 4)]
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
    max_changes = size if not current else int(s["max_changes"])    # an empty list gets filled in one go
    for r in cands:
        if len(adds) >= max_changes:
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
        "list": lst, "list_name": LISTS[lst], "fundamentals": fund_note,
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
    (SCREEN_DIR / f"screen{'' if lst == 'main' else '_' + lst}_{dt.datetime.now():%Y%m%d_%H%M}.json").write_text(json.dumps(out, indent=1))
    _latest_path(lst).write_text(json.dumps(out, indent=1))
    # auto-apply only when the AI review ran cleanly (or is turned off), and at most max_changes automatic
    # swaps per 7 days however often the screen runs; anything held back waits for you on the Watchlist page
    if s["auto_apply"] and (adds or drops):
        used = recent_auto_swaps(lst=lst)
        budget = max(0, (size if not current else int(s["max_changes"])) - used)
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
            apply(cfg, a_, d_, source="screener (auto)", lst=lst)
            out["status"] = "applied"
            out["applied"] = {"adds": a_, "drops": d_, "at": dt.datetime.now().isoformat(timespec="seconds")}
            if len(take) < len(pairs):
                out["held_back"] = (f"Applied {len(take)} of {len(pairs)} swaps automatically (limit {s['max_changes']} "
                                    f"per 7 days, {used} already used). The rest weren't applied.")
        _latest_path(lst).write_text(json.dumps(out, indent=1))
    return out


# =========================================================================== the lists
# "main": the tactical watchlist the rules and ai bots trade (settings["watchlist"]["tactical"]; falls back to
#         config.yaml's tactical.watchlist). "value": the broad-market value + quality + momentum list that the
#         ai-value bot trades (settings["value_watchlist"]["tactical"]; starts empty, filled by its screen).
LISTS = {"main": "Main list", "value": "Value list"}
_KEY = {"main": "watchlist", "value": "value_watchlist"}


def _latest_path(lst: str = "main"):
    return LATEST if lst == "main" else SCREEN_DIR / f"latest_{lst}.json"


def _config_list(cfg: dict, lst: str = "main") -> list[str]:
    if lst != "main":
        return []
    return list(cfg.get("_config_watchlist") or cfg["tactical"]["watchlist"])


def recent_auto_swaps(days: int = 7, lst: str = "main") -> int:
    """How many names the screener added automatically to this list in the last `days` days
    (manual approvals don't count)."""
    from .compute import load_settings
    cutoff = (dt.datetime.now() - dt.timedelta(days=days)).isoformat(timespec="seconds")
    return sum(len(e.get("added") or []) for e in load_settings().get("watchlist_log") or []
               if str(e.get("by", "")).startswith("screener (auto)") and str(e.get("at", "")) >= cutoff
               and e.get("list", "main") == lst)


def active_watchlist(cfg: dict, lst: str = "main") -> list[str]:
    from .compute import load_settings
    w = (load_settings().get(_KEY[lst]) or {}).get("tactical")
    return list(w) if w else _config_list(cfg, lst)


def effective(cfg: dict) -> dict:
    """cfg with the approved watchlists (live checks, previews, research, forward tests).
    Keeps config.yaml's list under _config_watchlist and the value list under _value_watchlist."""
    out = copy.deepcopy(cfg)
    out["_config_watchlist"] = _config_list(cfg)
    out["tactical"]["watchlist"] = active_watchlist(cfg)
    out["_value_watchlist"] = active_watchlist(cfg, "value")
    return out


def bot_config(cfg: dict, bot: dict) -> dict:
    """The config one bot trades with: a bot with `watchlist: value` buys from the value list instead."""
    lst = bot.get("watchlist")
    if lst not in (None, "main") and lst in LISTS:
        out = copy.deepcopy(cfg)
        out["tactical"]["watchlist"] = list(cfg.get(f"_{lst}_watchlist") or active_watchlist(cfg, lst))
        return out
    return cfg


def latest(lst: str = "main") -> dict | None:
    try:
        return json.loads(_latest_path(lst).read_text())
    except (OSError, ValueError):
        return None


def _log_change(s: dict, entry: dict):
    s.setdefault("watchlist_log", []).insert(0, entry)
    s["watchlist_log"] = s["watchlist_log"][:40]


def apply(cfg: dict, adds: list[str], drops: list[str], source: str = "you (dashboard)", lst: str = "main") -> list[str]:
    """Approve changes: drops come off the list, adds go on. Held stocks are never dropped."""
    from .compute import _edit_settings
    held = held_symbols()
    adds = [_yahoo_symbol(a) for a in adds if a]
    drops = [_yahoo_symbol(d) for d in drops if d and _yahoo_symbol(d) not in held]
    result = {}

    def edit(s):
        cur = list((s.get(_KEY[lst]) or {}).get("tactical") or _config_list(cfg, lst))
        new = [c for c in cur if c not in drops] + [a for a in adds if a not in cur]
        s[_KEY[lst]] = {"tactical": new, "applied": dt.datetime.now().isoformat(timespec="seconds"), "source": source}
        _log_change(s, {"at": s[_KEY[lst]]["applied"], "by": source, "list": lst,
                        "added": [a for a in adds if a not in cur], "removed": [d for d in drops if d in cur]})
        result["list"] = new
    _edit_settings(edit)
    lt = latest(lst)
    if lt and lt.get("status") == "pending":
        lt["status"] = "applied"
        lt["applied"] = {"adds": adds, "drops": drops, "at": dt.datetime.now().isoformat(timespec="seconds")}
        _latest_path(lst).write_text(json.dumps(lt, indent=1))
    return result["list"]


def reset(cfg: dict, lst: str = "main") -> list[str]:
    from .compute import _edit_settings

    def edit(s):
        if s.get(_KEY[lst]):
            _log_change(s, {"at": dt.datetime.now().isoformat(timespec="seconds"), "list": lst,
                            "by": "reset to config.yaml" if lst == "main" else "cleared",
                            "added": [], "removed": []})
        s.pop(_KEY[lst], None)
    _edit_settings(edit)
    return _config_list(cfg, lst)


def dismiss(lst: str = "main") -> None:
    lt = latest(lst)
    if lt and lt.get("status") == "pending":
        lt["status"] = "dismissed"
        _latest_path(lst).write_text(json.dumps(lt, indent=1))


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
