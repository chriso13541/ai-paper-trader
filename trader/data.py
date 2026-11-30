"""Market data: yfinance (real) or synthetic (offline testing).

Everything downstream asks for data "as of" a date, so a backtest can never
peek at tomorrow's prices.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import logging
from pathlib import Path

import numpy as np
import pandas as pd

log = logging.getLogger(__name__)

WARMUP_DAYS = 420  # calendar days of history before start, for SMA200 etc.


class MarketData:
    def __init__(self, closes: pd.DataFrame, live: bool = False):
        closes = closes.sort_index()
        closes.index = pd.to_datetime(closes.index).tz_localize(None).normalize()
        self.closes = closes.ffill()
        self.live = live

    # -- constructors -----------------------------------------------------
    @classmethod
    def from_yfinance(cls, symbols, start: str, end: str | None = None,
                      cache_dir: Path | None = None, live: bool = False) -> "MarketData":
        import yfinance as yf

        fetch_start = (pd.Timestamp(start) - pd.Timedelta(days=WARMUP_DAYS)).date()
        fetch_end = (pd.Timestamp(end) + pd.Timedelta(days=1)).date() if end else None
        cache = None
        if cache_dir and not live:
            cache_dir.mkdir(parents=True, exist_ok=True)
            digest = hashlib.md5(",".join(sorted(symbols)).encode()).hexdigest()[:8]
            key = f"closes_{fetch_start}_{fetch_end}_{digest}.csv"
            cache = cache_dir / key
            if cache.exists():
                log.info("loading cached prices %s", cache.name)
                return cls(pd.read_csv(cache, index_col=0, parse_dates=True), live=live)

        log.info("downloading %d symbols from yfinance...", len(symbols))
        raw = yf.download(list(symbols), start=fetch_start, end=fetch_end,
                          auto_adjust=True, progress=False, group_by="column", threads=True)
        closes = (raw["Close"] if isinstance(raw.columns, pd.MultiIndex)
                  else raw[["Close"]].rename(columns={"Close": list(symbols)[0]}))
        if not isinstance(closes, pd.DataFrame):
            closes = closes.to_frame(symbols[0])
        missing = [s for s in symbols if s not in closes.columns or closes[s].dropna().empty]
        if missing:
            log.warning("no data for: %s (they will be skipped)", ", ".join(missing))
        closes = closes.dropna(how="all")
        if cache is not None:
            closes.to_csv(cache)
        return cls(closes, live=live)

    @classmethod
    def synthetic(cls, symbols, start: str, end: str, seed: int = 7) -> "MarketData":
        """Correlated random walks. Only for testing the plumbing offline."""
        rng = np.random.default_rng(seed)
        idx = pd.bdate_range(pd.Timestamp(start) - pd.Timedelta(days=WARMUP_DAYS), end)
        n = len(idx)
        market = rng.normal(0.0003, 0.010, n)
        out = {}
        for s in symbols:
            beta = rng.uniform(0.2, 1.6)
            drift = rng.normal(0.0002, 0.0004)
            idio = rng.uniform(0.004, 0.025)
            if s in ("SGOV",):
                rets = np.full(n, 0.04 / 252)
            elif s in ("BND",):
                rets = rng.normal(0.00012, 0.003, n)
            else:
                rets = drift + beta * market + rng.normal(0, idio, n)
            start_px = rng.uniform(15, 400)
            out[s] = start_px * np.exp(np.cumsum(rets))
        return cls(pd.DataFrame(out, index=idx))

    # -- queries ----------------------------------------------------------
    def has(self, symbol: str) -> bool:
        return symbol in self.closes.columns and not self.closes[symbol].dropna().empty

    def history(self, symbol: str, as_of, n: int | None = None) -> pd.Series:
        s = self.closes[symbol].loc[: pd.Timestamp(as_of)].dropna()
        return s.iloc[-n:] if n else s

    def price(self, symbol: str, as_of) -> float | None:
        if not self.has(symbol):
            return None
        s = self.history(symbol, as_of)
        return float(s.iloc[-1]) if len(s) else None

    def trading_days(self, start, end=None) -> list[pd.Timestamp]:
        idx = self.closes.index
        idx = idx[idx >= pd.Timestamp(start)]
        if end:
            idx = idx[idx <= pd.Timestamp(end)]
        return list(idx)

    def last_date(self) -> pd.Timestamp:
        return self.closes.index[-1]


def recent_news(symbol: str, limit: int = 3) -> list[str]:
    """Latest headlines (live mode only), each tagged with its source: Finnhub first when it has a key
    (Yahoo fills any gap), otherwise Yahoo. Used by the AI review when no research notes are available.
    Never raises."""
    from . import finnhub

    def yahoo():
        import yfinance as yf
        heads = []
        for it in (yf.Ticker(symbol).news or [])[:limit + 2]:
            c = it.get("content", it)
            title = c.get("title")
            if title:
                pub = c.get("pubDate") or c.get("providerPublishTime") or ""
                heads.append({"title": title, "published": str(pub)[:10] if pub else None, "via": "Yahoo"})
        return heads

    fh, groups = None, []
    if finnhub.enabled("news"):
        try:
            fh = finnhub.company_news(symbol, 7, 50)
        except Exception as e:
            log.debug("finnhub news fetch failed for %s: %s", symbol, e)
    primary = fh is not None and finnhub.primary()
    if primary:
        groups.append(fh)
    if not primary or len(fh) < limit:
        try:
            groups.append(yahoo())
        except Exception as e:  # network hiccups shouldn't kill a run
            log.debug("yahoo news fetch failed for %s: %s", symbol, e)
    if fh is not None and not primary:
        groups.append([a for a in fh if not finnhub.is_yahoo_repost(a)] if groups and groups[0] else fh)
    out = []
    for a in finnhub.merge(*groups, limit=limit, interleave=not primary):
        day = (a.get("published") or "")[:10]
        out.append(f"{a['title']} ({day}, {a['via']})" if day else f"{a['title']} ({a['via']})")
    return out


_EARN: dict = {}


def next_earnings(symbol: str) -> dt.date | None:
    """Next earnings date: Finnhub's calendar first (with a key), then Yahoo. Live mode only (there's
    no history for backtests). Cached per symbol for the day. None if unknown, an ETF, or neither answered."""
    key = (symbol, dt.date.today())
    if key in _EARN:
        return _EARN[key]
    from . import finnhub
    nxt = None
    today = today_et()
    if finnhub.enabled("earnings"):
        try:
            e = finnhub.earnings(symbol, today)
            nxt = e["date"] if e else None
        except Exception as e:
            log.debug("finnhub earnings lookup failed for %s: %s", symbol, e)
    if nxt is None:
        try:
            import yfinance as yf
            cal = yf.Ticker(symbol).calendar or {}
            for d in cal.get("Earnings Date") or []:
                d = d if isinstance(d, dt.date) else dt.date.fromisoformat(str(d)[:10])
                if d >= today:
                    nxt = d
                    break
        except Exception as e:
            log.debug("yahoo earnings lookup failed for %s: %s", symbol, e)
    _EARN[key] = nxt
    return nxt


def today_et() -> dt.date:
    try:
        from zoneinfo import ZoneInfo
        return dt.datetime.now(ZoneInfo("America/New_York")).date()
    except Exception:
        return dt.date.today()


# --------------------------------------------------------------------------- pre-market
FUTURES = {"ES=F": "S&P 500 futures", "NQ=F": "Nasdaq-100 futures", "RTY=F": "Russell 2000 futures"}


def _et_index(idx):
    import pandas as pd
    idx = pd.DatetimeIndex(idx)
    if idx.tz is None:
        idx = idx.tz_localize("UTC")
    return idx.tz_convert("America/New_York")


def premarket_from_bars(close, volume, symbols, today: dt.date, prev_close: dict | None = None) -> dict:
    """Pre-market picture from 5-minute bars that include extended hours.
    close/volume: DataFrames (columns = symbols, index = bar times). For each symbol: the last price
    before 9:30 today, the previous session's close (from `prev_close` if given, else the last regular-hours
    bar of the previous day), the gap between them, and the shares traded before the open."""
    out = {}
    if close is None or len(close) == 0:
        return out
    close = close.copy()
    close.index = _et_index(close.index)
    vol = None
    if volume is not None and len(volume):
        vol = volume.copy()
        vol.index = _et_index(vol.index)
    open_t = dt.time(9, 30)
    for sym in symbols:
        if sym not in close.columns:
            out[sym] = {"status": "no data"}
            continue
        s = close[sym].dropna()
        days = s.index.date
        pre = s[(days == today) & (s.index.time < open_t)]
        prev_days = sorted({d for d in days if d < today})
        pc = (prev_close or {}).get(sym)
        if pc is None and prev_days:
            from .market_calendar import early_close
            last_day = s[days == prev_days[-1]]
            close_t = early_close(prev_days[-1]) or dt.time(16, 0)     # half days close at 1:00 PM
            reg = last_day[(last_day.index.time >= open_t) & (last_day.index.time < close_t)]
            pc = float(reg.iloc[-1]) if len(reg) else float(last_day.iloc[-1])
        if not len(pre):
            out[sym] = {"status": "no pre-market trades yet", "prev_close": round(pc, 2) if pc else None}
            continue
        px = float(pre.iloc[-1])
        row = {"prev_close": round(pc, 2) if pc else None, "pre_price": round(px, 2),
               "gap_pct": round(px / pc - 1, 4) if pc else None, "last_trade": pre.index[-1].strftime("%H:%M")}
        if vol is not None and sym in vol.columns:
            v = vol[sym]
            pv = int(v[(v.index.date == today) & (v.index.time < open_t)].fillna(0).sum())
            if pv > 0:     # Yahoo's extended-hours bars often report 0 volume: then it's unknown, not "none"
                row["pre_volume"] = pv
        out[sym] = row
    return out


def premarket_quotes(symbols: list[str], today: dt.date | None = None, prev_close: dict | None = None) -> dict:
    """Live pre-market prices for stocks + index futures from Yahoo (5-minute bars incl. extended hours).
    Returns {"as_of", "stocks": {sym: {...}}, "futures": {name: {...}}}. Raises if Yahoo returns nothing."""
    import yfinance as yf
    from zoneinfo import ZoneInfo
    now = dt.datetime.now(ZoneInfo("America/New_York"))
    today = today or now.date()
    syms = sorted(set(symbols))
    raw = yf.download(syms + list(FUTURES), period="5d", interval="5m", prepost=True, progress=False,
                      group_by="column", auto_adjust=False, threads=True)
    if raw is None or raw.empty:
        raise RuntimeError("Yahoo returned no intraday prices")
    close = raw["Close"] if "Close" in raw else raw
    volume = raw["Volume"] if "Volume" in raw else None
    stocks = premarket_from_bars(close, volume, syms, today, prev_close)
    fut = premarket_from_bars(close, None, list(FUTURES), today)
    return {"as_of": now.strftime("%Y-%m-%d %H:%M ET"), "date": today.isoformat(), "stocks": stocks,
            "futures": {FUTURES[k]: {kk: vv for kk, vv in v.items() if kk != "pre_volume"} for k, v in fut.items()}}
