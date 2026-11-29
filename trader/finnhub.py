"""Finnhub: a second news source (company + market news) and earnings dates.

Free key at https://finnhub.io (60 calls/min, personal use). Put it in config.local.yaml:

    data:
      finnhub:
        api_key: YOUR_KEY

or set the FINNHUB_API_KEY environment variable. Without a key everything here quietly does nothing
and the research step uses Yahoo alone, exactly as before.

Read-only, live mode only (no historical news for backtests), never raises out of the public helpers
except FinnhubError from the low-level calls, which the callers catch.
"""
from __future__ import annotations

import collections
import datetime as dt
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger(__name__)
BASE = "https://finnhub.io/api/v1"
PER_MINUTE = 55                 # stay a little under the free tier's 60/min


class FinnhubError(Exception):
    pass


# --------------------------------------------------------------------------- settings
_SETTINGS: dict | None = None


def settings() -> dict:
    """data.finnhub from config.yaml + config.local.yaml (read once per process)."""
    global _SETTINGS
    if _SETTINGS is None:
        try:
            from .config import load_config
            _SETTINGS = dict((load_config().get("data") or {}).get("finnhub") or {})
        except Exception as e:
            log.debug("finnhub settings unavailable: %s", e)
            _SETTINGS = {}
    return _SETTINGS


def configure(cfg: dict) -> None:
    """Use this config's data.finnhub section (CLI and tests pass theirs explicitly)."""
    global _SETTINGS
    _SETTINGS = dict((cfg.get("data") or {}).get("finnhub") or {})


def api_key() -> str | None:
    return (os.environ.get("FINNHUB_API_KEY") or settings().get("api_key") or "").strip() or None


def enabled(what: str = "news") -> bool:
    """what: news | earnings. Needs a key, data.finnhub.enabled (default on) and that feature (default on)."""
    s = settings()
    return bool(api_key()) and s.get("enabled", True) is not False and s.get(what, True) is not False


def status() -> str:
    if not api_key():
        return "no key (add data.finnhub.api_key to config.local.yaml, or set FINNHUB_API_KEY)"
    if not enabled("news") and not enabled("earnings"):
        return "key set but turned off (data.finnhub.enabled: false)"
    on = [w for w in ("news", "earnings") if enabled(w)]
    return "on: " + ", ".join(on)


# --------------------------------------------------------------------------- HTTP
_lock = threading.Lock()
_calls: collections.deque = collections.deque()


def _throttle():
    with _lock:
        now = time.monotonic()
        while _calls and now - _calls[0] > 60:
            _calls.popleft()
        if len(_calls) >= PER_MINUTE:
            wait = 60 - (now - _calls[0]) + 0.05
            log.info("finnhub: pausing %.1fs to stay under the rate limit", wait)
            time.sleep(max(0.0, wait))
        _calls.append(time.monotonic())


def _get(path: str, **params):
    key = api_key()
    if not key:
        raise FinnhubError("no Finnhub API key")
    _throttle()
    url = f"{BASE}{path}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"X-Finnhub-Token": key, "User-Agent": "ai-paper-trader"})
    try:
        with urllib.request.urlopen(req, timeout=12) as r:
            return json.loads(r.read().decode("utf-8") or "null")
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", "replace")[:160]
        except Exception:
            pass
        if e.code == 401:
            raise FinnhubError("Finnhub rejected the API key (401): check data.finnhub.api_key") from None
        if e.code == 403:
            raise FinnhubError(f"Finnhub: this endpoint isn't on your plan (403) {body}") from None
        if e.code == 429:
            raise FinnhubError("Finnhub rate limit hit (429): too many calls this minute") from None
        raise FinnhubError(f"Finnhub HTTP {e.code} {body}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise FinnhubError(f"Finnhub unreachable: {getattr(e, 'reason', e)}") from None
    except json.JSONDecodeError:
        raise FinnhubError("Finnhub returned something that isn't JSON") from None


# --------------------------------------------------------------------------- news
def _article(it: dict, cutoff: float) -> dict | None:
    title = (it.get("headline") or "").strip()
    ts = it.get("datetime")
    if not title or not ts:
        return None
    ts = float(ts)
    if ts < cutoff:
        return None
    return {"title": title[:200],
            "publisher": it.get("source") or None,
            "published": dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M"),
            "summary": (it.get("summary") or "")[:280] or None,
            "url": it.get("url") or None,
            "via": "Finnhub",
            "_ts": ts}


def company_news(symbol: str, lookback_days: int = 7, limit: int = 10) -> list[dict]:
    """Newest-first articles for one ticker. Raises FinnhubError."""
    today = dt.date.today()
    raw = _get("/company-news", symbol=symbol.upper(),
               **{"from": (today - dt.timedelta(days=lookback_days)).isoformat(), "to": today.isoformat()})
    if not isinstance(raw, list):
        raise FinnhubError(f"unexpected company-news reply: {str(raw)[:120]}")
    cutoff = time.time() - lookback_days * 86400
    arts = [a for a in (_article(it, cutoff) for it in raw) if a]
    arts.sort(key=lambda a: -a["_ts"])
    return arts[:limit]


_GENERAL: dict = {}


def market_news(lookback_days: int = 7, limit: int = 20) -> list[dict]:
    """General market news, newest first; cached for 10 minutes. Raises FinnhubError."""
    hit = _GENERAL.get("general")
    if hit and time.time() - hit[0] < 600:
        arts = hit[1]
    else:
        raw = _get("/news", category="general")
        if not isinstance(raw, list):
            raise FinnhubError(f"unexpected news reply: {str(raw)[:120]}")
        cutoff = time.time() - lookback_days * 86400
        arts = sorted((a for a in (_article(it, cutoff) for it in raw) if a), key=lambda a: -a["_ts"])
        _GENERAL["general"] = (time.time(), arts)
    return arts[:limit]


# --------------------------------------------------------------------------- earnings
_EARN: dict = {}


def earnings(symbol: str, today: dt.date | None = None) -> dict | None:
    """Next earnings for a ticker: {"date", "hour" (bmo/amc/dmh), "eps_estimate", "revenue_estimate"},
    or None if none is scheduled in the next ~4 months (ETFs never have one). Cached per day.
    Raises FinnhubError."""
    today = today or dt.date.today()
    key = (symbol.upper(), today)
    if key in _EARN:
        return _EARN[key]
    raw = _get("/calendar/earnings", symbol=symbol.upper(),
               **{"from": today.isoformat(), "to": (today + dt.timedelta(days=120)).isoformat()})
    rows = (raw or {}).get("earningsCalendar") if isinstance(raw, dict) else None
    if rows is None:
        raise FinnhubError(f"unexpected earnings reply: {str(raw)[:120]}")
    best = None
    for r in rows:
        try:
            d = dt.date.fromisoformat(str(r.get("date"))[:10])
        except ValueError:
            continue
        if d >= today and (best is None or d < best["date"]):
            best = {"date": d, "hour": r.get("hour") or None,
                    "eps_estimate": r.get("epsEstimate"), "revenue_estimate": r.get("revenueEstimate")}
    _EARN[key] = best
    return best


# --------------------------------------------------------------------------- merging
def _norm(title: str) -> str:
    return "".join(ch for ch in title.lower() if ch.isalnum())[:70]


def merge(*groups: list[dict], limit: int = 6) -> list[dict]:
    """Combine article lists from different sources: drop duplicates (same headline), then take turns
    between sources so neither crowds the other out, newest first within each source."""
    seen, lists = set(), []
    for g in groups:
        keep = []
        for a in g or []:
            k = _norm(a.get("title") or "")
            if k and k not in seen:
                seen.add(k)
                keep.append(a)
        lists.append(keep)
    out, i = [], 0
    while len(out) < limit and any(i < len(lst) for lst in lists):
        for lst in lists:
            if i < len(lst) and len(out) < limit:
                out.append(lst[i])
        i += 1
    return [{k: v for k, v in a.items() if not k.startswith("_")} for a in out]


STOP = {"the", "and", "for", "with", "from", "today", "news", "stock", "stocks", "market", "markets",
        "about", "what", "this", "that", "week", "latest"}


def matching(arts: list[dict], query: str) -> list[dict]:
    """General-news articles that mention the query's meaningful words (Finnhub has no search endpoint)."""
    words = [w for w in "".join(c if c.isalnum() else " " for c in query.lower()).split()
             if len(w) > 2 and w not in STOP]
    if not words:
        return arts
    return [a for a in arts
            if any(w in f"{a.get('title', '')} {a.get('summary') or ''}".lower() for w in words)]
