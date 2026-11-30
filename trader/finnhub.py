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


# --------------------------------------------------------------------------- usage + rate limit
# Every call is logged in runs/api_usage.sqlite, shared by all processes (scheduled checks, research refreshes,
# previews), so the per-minute limit holds across all of them together and the dashboard can show usage.
PLAN_LIMIT = 60                 # free plan: 60 calls/minute
_lock = threading.Lock()
_calls: collections.deque = collections.deque()      # in-memory fallback if the usage file can't be used


def per_minute() -> int:
    """How many calls per minute we allow ourselves: data.finnhub.per_minute (default 55, a little under
    the free plan's 60 so a burst from two processes at once can't tip over)."""
    try:
        return max(1, int(settings().get("per_minute", PER_MINUTE)))
    except (TypeError, ValueError):
        return PER_MINUTE


def plan_limit() -> int:
    try:
        return max(1, int(settings().get("plan_limit", PLAN_LIMIT)))
    except (TypeError, ValueError):
        return PLAN_LIMIT


def _usage_path():
    from .config import RUNS_DIR
    return RUNS_DIR / "api_usage.sqlite"   # not .db: every runs/*.db is listed as a run


def _usage_db():
    import sqlite3
    path = _usage_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=10, isolation_level=None)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE IF NOT EXISTS calls (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, provider TEXT, "
                "endpoint TEXT, status INTEGER, remaining INTEGER, plan_limit INTEGER)")
    con.execute("CREATE INDEX IF NOT EXISTS calls_ts ON calls (provider, ts)")
    return con


def _reserve(endpoint: str) -> int | None:
    """Wait until a call fits under per_minute() across every process, then log it. Returns the row id
    (to fill in the status afterwards), or None if the usage file isn't usable (in-memory limit instead)."""
    limit = per_minute()
    try:
        con = _usage_db()
    except Exception as e:
        log.debug("finnhub usage file unavailable (%s): per-process limit only", e)
        _throttle_memory(limit)
        return None
    try:
        while True:
            con.execute("BEGIN IMMEDIATE")
            now = time.time()
            n, oldest = con.execute("SELECT COUNT(*), MIN(ts) FROM calls WHERE provider='finnhub' AND ts > ?",
                                    (now - 60,)).fetchone()
            if n < limit:
                rid = con.execute("INSERT INTO calls (ts, provider, endpoint) VALUES (?, 'finnhub', ?)",
                                  (now, endpoint)).lastrowid
                if rid % 200 == 0:   # keep about two weeks
                    con.execute("DELETE FROM calls WHERE ts < ?", (now - 15 * 86400,))
                con.execute("COMMIT")
                return rid
            con.execute("ROLLBACK")
            wait = max(0.05, (oldest + 60) - now + 0.05)
            log.info("finnhub: %d calls in the last minute (limit %d): pausing %.1fs", n, limit, wait)
            time.sleep(min(wait, 61))
    finally:
        con.close()


def _finish(rid: int | None, status: int, headers=None):
    if rid is None:
        return
    rem = lim = None
    if headers is not None:
        try:
            rem = int(headers.get("X-Ratelimit-Remaining")) if headers.get("X-Ratelimit-Remaining") else None
            lim = int(headers.get("X-Ratelimit-Limit")) if headers.get("X-Ratelimit-Limit") else None
        except (TypeError, ValueError):
            pass
    try:
        con = _usage_db()
        con.execute("UPDATE calls SET status=?, remaining=?, plan_limit=? WHERE id=?", (status, rem, lim, rid))
        con.close()
    except Exception as e:
        log.debug("finnhub usage update failed: %s", e)


def _throttle_memory(limit: int):
    with _lock:
        now = time.monotonic()
        while _calls and now - _calls[0] > 60:
            _calls.popleft()
        if len(_calls) >= limit:
            wait = 60 - (now - _calls[0]) + 0.05
            log.info("finnhub: pausing %.1fs to stay under the rate limit", wait)
            time.sleep(max(0.0, wait))
        _calls.append(time.monotonic())


def usage() -> dict:
    """What the dashboard shows: calls in the last minute vs the plan, busiest minute today, today's
    total, rate-limit errors, and a plain verdict. Never raises."""
    out = {"key_set": bool(api_key()), "status": status(), "primary": enabled("news") and primary(),
           "news_on": enabled("news"), "earnings_on": enabled("earnings"),
           "plan_limit": plan_limit(), "our_limit": per_minute(),
           "last_minute": 0, "busiest_minute_today": 0, "busiest_minute_at": None, "today": 0, "last_7_days": 0,
           "rate_limited_today": 0, "errors_today": 0, "last_call": None, "remaining": None, "by_endpoint_today": {}}
    path = _usage_path()
    if not path.exists():
        out["verdict"], out["message"] = "idle", "No Finnhub calls yet."
        return out
    try:
        con = _usage_db()
        now = time.time()
        start = dt.datetime.combine(dt.date.today(), dt.time()).timestamp()
        q = lambda sql, *a: con.execute(sql, a).fetchone()
        out["last_minute"] = q("SELECT COUNT(*) FROM calls WHERE provider='finnhub' AND ts > ?", now - 60)[0]
        out["today"] = q("SELECT COUNT(*) FROM calls WHERE provider='finnhub' AND ts >= ?", start)[0]
        out["last_7_days"] = q("SELECT COUNT(*) FROM calls WHERE provider='finnhub' AND ts >= ?", now - 7 * 86400)[0]
        out["rate_limited_today"] = q("SELECT COUNT(*) FROM calls WHERE provider='finnhub' AND ts >= ? AND status=429", start)[0]
        out["errors_today"] = q("SELECT COUNT(*) FROM calls WHERE provider='finnhub' AND ts >= ? AND status >= 400", start)[0]
        # busiest rolling 60-second window today: for each call, how many calls started in the 60 s before it
        row = q("SELECT c.ts, (SELECT COUNT(*) FROM calls d WHERE d.provider='finnhub' AND d.ts > c.ts - 60 AND d.ts <= c.ts) AS n "
                "FROM calls c WHERE c.provider='finnhub' AND c.ts >= ? ORDER BY n DESC, c.ts DESC LIMIT 1", start)
        if row:
            out["busiest_minute_today"] = row[1]
            out["busiest_minute_at"] = dt.datetime.fromtimestamp(row[0]).strftime("%H:%M")
        last = q("SELECT ts, status, remaining, plan_limit FROM calls WHERE provider='finnhub' ORDER BY id DESC LIMIT 1")
        if last:
            out["last_call"] = dt.datetime.fromtimestamp(last[0]).strftime("%Y-%m-%d %H:%M:%S")
            out["remaining"] = last[2]
            if last[3]:
                out["plan_limit_reported"] = last[3]
        out["by_endpoint_today"] = dict(con.execute(
            "SELECT endpoint, COUNT(*) FROM calls WHERE provider='finnhub' AND ts >= ? GROUP BY endpoint ORDER BY 2 DESC",
            (start,)).fetchall())
        con.close()
    except Exception as e:
        out["verdict"], out["message"] = "unknown", f"Couldn't read the usage log: {e}"
        return out
    lim = out.get("plan_limit_reported") or out["plan_limit"]
    if out["rate_limited_today"]:
        out["verdict"] = "over"
        out["message"] = (f"Finnhub refused {out['rate_limited_today']} call(s) today for going over the limit. "
                          "Research fell back to Yahoo for those. Lower data.finnhub.per_minute if this keeps happening.")
    elif out["busiest_minute_today"] >= lim:
        out["verdict"], out["message"] = "over", f"Hit {out['busiest_minute_today']} calls in one minute today (plan allows {lim})."
    elif out["busiest_minute_today"] >= 0.8 * lim:
        out["verdict"], out["message"] = "near", (f"Busiest minute today was {out['busiest_minute_today']} of {lim} calls. "
                                                  "Still within the plan; the bot paces itself so it won't go over.")
    else:
        out["verdict"], out["message"] = "ok", (f"Busiest minute today was {out['busiest_minute_today']} of {lim} calls, "
                                                "and the bot pauses itself before reaching the limit.")
    return out


def _get(path: str, **params):
    key = api_key()
    if not key:
        raise FinnhubError("no Finnhub API key")
    rid = _reserve(path)
    url = f"{BASE}{path}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"X-Finnhub-Token": key, "User-Agent": "ai-paper-trader"})
    try:
        with urllib.request.urlopen(req, timeout=12) as r:
            _finish(rid, r.status, r.headers)
            return json.loads(r.read().decode("utf-8") or "null")
    except urllib.error.HTTPError as e:
        _finish(rid, e.code, e.headers)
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
        _finish(rid, 0)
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


def company_news(symbol: str, lookback_days: int = 7, limit: int = 40) -> list[dict]:
    """Newest-first articles for one ticker (one call returns the whole week, so ask for plenty: many of the
    newest are reposts of Yahoo's own stories and get dropped when merged). Raises FinnhubError."""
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


def is_yahoo_repost(a: dict) -> bool:
    """Finnhub's company news includes Yahoo's own stories (source "Yahoo"). When the Yahoo feed itself
    answered, those add nothing and would crowd out Finnhub's other outlets."""
    return a.get("via") == "Finnhub" and "yahoo" in str(a.get("publisher") or "").lower()


def primary() -> bool:
    """data.finnhub.primary (default true): Finnhub's news first, Yahoo only fills the gaps. False = take turns."""
    return settings().get("primary", True) is not False


def merge(*groups: list[dict], limit: int = 6, interleave: bool = True) -> list[dict]:
    """Combine article lists from different sources and drop duplicates (same headline).
    interleave=True: take turns between sources so neither crowds the other out.
    interleave=False: the first source's articles first, the next one only fills what's left."""
    seen, lists = set(), []
    for g in groups:
        keep = []
        for a in g or []:
            k = _norm(a.get("title") or "")
            if k and k not in seen:
                seen.add(k)
                keep.append(a)
        lists.append(keep)
    if not interleave:
        flat = [a for lst in lists for a in lst][:limit]
        return [{k: v for k, v in a.items() if not k.startswith("_")} for a in flat]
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


# --------------------------------------------------------------------------- fundamentals
def metrics(symbol: str) -> dict:
    """Basic financials (/stock/metric?metric=all): price-to-sales, current ratio, debt/equity, margins, ROE...
    One call per stock. Raises FinnhubError."""
    raw = _get("/stock/metric", symbol=symbol.upper(), metric="all")
    m = (raw or {}).get("metric") if isinstance(raw, dict) else None
    if not isinstance(m, dict):
        raise FinnhubError(f"unexpected metric reply: {str(raw)[:120]}")
    return m
