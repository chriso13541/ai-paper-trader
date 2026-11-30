"""AI research desk: the model looks things up, then writes an opinion per ticker.

Flow for one check:
  1. A baseline packet is gathered for every focus ticker (recent headlines, earnings date,
     price stats) plus a market overview, so the model always has something to work with.
  2. The model can dig deeper with tools (news search, analyst actions, more headlines...)
     within a budget of tool calls. Ollama tool calling; if the model doesn't use tools,
     the baseline packet still carries the research.
  3. It writes structured opinions: bullish / neutral / bearish + conviction, reasons, risks,
     next catalyst, and, given its previous opinion, whether and why it changed its mind.

Live and preview only: free news sources don't keep historical archives, so a backtest
can't know what the news said on a past date. Opinions are stored, so the history builds
up from the first live run, and they're graded against later price moves.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import re
import time

import numpy as np

from . import compute, finnhub
from .llm import sampling

log = logging.getLogger(__name__)
TICKER_RE = re.compile(r"^[A-Z0-9.^=\-]{1,12}$")
MARKET = "_MARKET"


# ===========================================================================
# data sources (all read-only, all fail soft, cached per research run)
class Sources:
    def __init__(self, md, as_of, lookback_days: int = 7, premarket: dict | None = None):
        self.md, self.as_of = md, as_of
        self.lookback = lookback_days
        self.premarket = premarket        # pre-market run: {"as_of", "stocks": {...}, "futures": {...}}
        self.cache: dict = {}
        self.phase = "baseline"          # "baseline" (handed up front) or "lookup" (the model asked for it)
        self.shown: set = set()           # headlines the model has already been given (packet + earlier lookups)
        self.seen: dict = {}              # every article returned this run, for the export

    def _note(self, label: str, articles: list[dict]):
        """Remember each article and which lookup(s) returned it."""
        for a in articles:
            k = finnhub._norm(a.get("title") or "")
            if not k:
                continue
            rec = self.seen.get(k)
            if rec is None:
                rec = self.seen[k] = {**{f: a.get(f) for f in ("title", "publisher", "via", "published", "url", "summary")},
                                      "phase": self.phase, "found_by": []}
            if label not in rec["found_by"]:
                rec["found_by"].append(label)

    def articles(self) -> list[dict]:
        return list(self.seen.values())

    def _c(self, key, fn):
        if key not in self.cache:
            try:
                self.cache[key] = fn()
            except Exception as e:  # network hiccup, delisted symbol, API change...
                self.cache[key] = {"error": f"{type(e).__name__}: {str(e)[:160]}"}
        return self.cache[key]

    @staticmethod
    def _yf():
        import yfinance as yf
        return yf

    # -- tools ---------------------------------------------------------------
    # News comes from Finnhub (with a key) and Yahoo. By default Finnhub is the main source and Yahoo only
    # fills gaps (data.finnhub.primary: false = take turns). Each article says where it came from ("via"),
    # duplicates are dropped. One source failing is fine; the lookup only fails if every source does.
    def _from_sources(self, key: str, fetchers: list, limit: int) -> dict:
        """Run the news fetchers. With Finnhub primary (the default when it has a key), Finnhub goes first
        and Yahoo is only asked if Finnhub failed or came up short; otherwise the two take turns."""
        fill = finnhub.primary() and any(n == "Finnhub" for n, _ in fetchers)
        if fill:
            fetchers = sorted(fetchers, key=lambda f: f[0] != "Finnhub")
        groups, used, errors = [], {}, []
        for name, fn in fetchers:
            if fill and groups and len(finnhub.merge(*groups, limit=limit, interleave=False)) >= limit:
                used[name] = "not needed"
                continue
            try:
                arts = fn()
                if not fill and name == "Finnhub" and used.get("Yahoo") not in (None, "failed"):
                    arts = [a for a in arts if not finnhub.is_yahoo_repost(a)]
                groups.append(arts)
                used[name] = len(arts)
            except Exception as e:
                errors.append(f"{name}: {type(e).__name__}: {str(e)[:120]}")
                used[name] = "failed"
        if not groups:
            raise RuntimeError("; ".join(errors) or "no news source available")
        out = {key: None, "articles": finnhub.merge(*groups, limit=limit, interleave=not fill), "sources": used}
        if errors:
            out["source_errors"] = errors
        return out

    def get_news(self, ticker: str, limit: int = 6) -> dict:
        ticker = ticker.upper()
        limit = max(1, min(int(limit or 6), 10))

        def f():
            fetchers = [("Yahoo", lambda: _articles(self._yf().Ticker(ticker).get_news(count=limit + 4) or [],
                                                    self.lookback))]
            if finnhub.enabled("news"):
                fetchers.append(("Finnhub", lambda: finnhub.company_news(ticker, self.lookback, 50)))
            out = self._from_sources("ticker", fetchers, limit)
            out["ticker"] = ticker
            return out
        res = self._c(("news", ticker, limit), f)
        self._note(f"news {ticker}", res.get("articles") or [])
        return res

    def search_news(self, query: str, limit: int = 6) -> dict:
        query = str(query)[:80]
        limit = max(1, min(int(limit or 6), 10))

        def f():
            def yahoo():
                s = self._yf().Search(query, max_results=1, news_count=limit + 4, raise_errors=False)
                return _articles(s.news or [], self.lookback)
            fetchers = [("Yahoo", yahoo)]
            if finnhub.enabled("news"):   # Finnhub has no search: filter its market news by the query's words
                fetchers.append(("Finnhub", lambda: finnhub.matching(finnhub.market_news(self.lookback, 50), query)))
            out = self._from_sources("query", fetchers, limit)
            out["query"] = query
            return out
        res = self._c(("search", query.lower(), limit), f)
        self._note(f'search "{query}"', res.get("articles") or [])
        return res

    def market_headlines(self, limit: int = 8) -> dict:
        def f():
            def yahoo():
                s = self._yf().Search("stock market today", max_results=1, news_count=limit + 4, raise_errors=False)
                return _articles(s.news or [], self.lookback)
            fetchers = [("Yahoo", yahoo)]
            if finnhub.enabled("news"):
                fetchers.append(("Finnhub", lambda: finnhub.market_news(self.lookback, limit + 4)))
            out = self._from_sources("query", fetchers, limit)
            out["query"] = "market headlines"
            return out
        res = self._c(("market_headlines", limit), f)
        self._note("market headlines", res.get("articles") or [])
        return res

    def get_earnings(self, ticker: str) -> dict:
        """Finnhub's earnings calendar first (more reliable dates, plus before/after the bell);
        Yahoo for the estimates and when Finnhub has no key or doesn't answer."""
        ticker = ticker.upper()

        def f():
            today = _day(self.as_of)
            out = {"ticker": ticker, "next_earnings": None, "days_until": None}
            fh_err = None
            if finnhub.enabled("earnings"):
                try:
                    e = finnhub.earnings(ticker, today)
                    out["earnings_source"] = "Finnhub"
                    if e:
                        out["next_earnings"] = e["date"].isoformat()
                        out["days_until"] = (e["date"] - today).days
                        if e.get("hour"):
                            out["timing"] = {"bmo": "before the open", "amc": "after the close",
                                             "dmh": "during market hours"}.get(e["hour"], e["hour"])
                        if e.get("eps_estimate") is not None:
                            out["eps_estimate"] = e["eps_estimate"]
                except Exception as e:
                    fh_err = f"Finnhub: {str(e)[:120]}"
            try:
                cal = self._yf().Ticker(ticker).calendar or {}
                if not out["next_earnings"]:      # Finnhub had none scheduled (or no key): Yahoo's estimate
                    for d in cal.get("Earnings Date") or []:
                        d = d if isinstance(d, dt.date) else dt.date.fromisoformat(str(d)[:10])
                        if d >= today:
                            out.update(next_earnings=d.isoformat(), days_until=(d - today).days,
                                       earnings_source="Yahoo")
                            break
                for k in ("Earnings Average", "Revenue Average", "Ex-Dividend Date"):
                    if cal.get(k) is not None:
                        out[k.lower().replace(" ", "_")] = str(cal[k])
            except Exception as e:
                if out.get("earnings_source") != "Finnhub" and not out["next_earnings"]:
                    raise RuntimeError("; ".join(filter(None, [fh_err, f"Yahoo: {type(e).__name__}: {str(e)[:120]}"])))
            if fh_err:
                out["source_errors"] = [fh_err]
            return out
        return self._c(("earn", ticker), f)

    def get_analyst_actions(self, ticker: str, days: int = 30) -> dict:
        ticker = ticker.upper()

        def f():
            df = self._yf().Ticker(ticker).upgrades_downgrades
            if df is None or len(df) == 0:
                return {"ticker": ticker, "actions": []}
            df = df.reset_index()
            date_col = next((c for c in df.columns if "date" in str(c).lower()), df.columns[0])
            cutoff = np.datetime64(_day(self.as_of) - dt.timedelta(days=int(days)))
            df = df[df[date_col].values.astype("datetime64[D]") >= cutoff].head(10)
            acts = [{"date": str(r[date_col])[:10], "firm": r.get("Firm"), "action": r.get("Action"),
                     "from": r.get("FromGrade"), "to": r.get("ToGrade")} for _, r in df.iterrows()]
            return {"ticker": ticker, "actions": acts}
        return self._c(("analyst", ticker, days), f)

    def get_price_stats(self, ticker: str) -> dict:
        ticker = ticker.upper()

        def f():
            from .strategy import signals
            if self.md.has(ticker):
                s = signals(self.md, ticker, self.as_of)
                if s:
                    h = self.md.history(ticker, self.as_of, 6)
                    s["ret_5d"] = round(float(h.iloc[-1] / h.iloc[0] - 1), 4) if len(h) >= 2 else None
                    return {"ticker": ticker, **s}
            h = self._yf().Ticker(ticker).history(period="6mo", auto_adjust=True)["Close"].dropna()
            if len(h) < 2:
                return {"ticker": ticker, "error": "no price history"}
            px = float(h.iloc[-1])
            return {"ticker": ticker, "price": round(px, 2),
                    "ret_1d": round(px / float(h.iloc[-2]) - 1, 4),
                    "ret_5d": round(px / float(h.iloc[-6]) - 1, 4) if len(h) > 6 else None,
                    "ret_1m": round(px / float(h.iloc[-22]) - 1, 4) if len(h) > 22 else None,
                    "pct_from_6m_high": round(px / float(h.max()) - 1, 4)}
        return self._c(("price", ticker), f)

    def get_market_overview(self) -> dict:
        def f():
            out = {}
            for sym, name in (("SPY", "S&P 500"), ("QQQ", "Nasdaq-100"), ("IWM", "Russell 2000")):
                p = self.get_price_stats(sym)
                out[name] = {k: p.get(k) for k in ("ret_1d", "ret_5d", "ret_1m", "ret_3m", "price_vs_sma200")
                             if p.get(k) is not None}
                if p.get("price") and p.get("sma200"):
                    out[name]["above_200d_avg"] = p["price"] > p["sma200"]
            for sym, name in (("^VIX", "VIX (fear gauge)"), ("^TNX", "10y Treasury yield x10")):
                try:
                    h = self._yf().Ticker(sym).history(period="1mo")["Close"].dropna()
                    out[name] = {"level": round(float(h.iloc[-1]), 2),
                                 "change_5d": round(float(h.iloc[-1] - h.iloc[-6]), 2) if len(h) > 6 else None}
                except Exception as e:
                    out[name] = {"error": str(e)[:80]}
            out["headlines"] = self.market_headlines(8).get("articles", [])
            return out
        return self._c(("market",), f)


def _day(as_of) -> dt.date:
    import pandas as pd
    return pd.Timestamp(as_of).date()


def _articles(items, lookback_days: int) -> list[dict]:
    """Normalize yfinance news items (old and new formats); drop stale ones."""
    out, cutoff = [], time.time() - lookback_days * 86400
    for it in items:
        c = it.get("content", it) if isinstance(it, dict) else {}
        title = c.get("title")
        if not title:
            continue
        ts = None
        if c.get("pubDate"):
            try:
                ts = dt.datetime.fromisoformat(str(c["pubDate"]).replace("Z", "+00:00")).timestamp()
            except ValueError:
                pass
        elif c.get("providerPublishTime"):
            ts = float(c["providerPublishTime"])
        if ts and ts < cutoff:
            continue
        prov = c.get("provider") or {}
        url = (c.get("canonicalUrl") or {}).get("url") or (c.get("clickThroughUrl") or {}).get("url") or c.get("link")
        out.append({"title": title[:200],
                    "publisher": prov.get("displayName") if isinstance(prov, dict) else c.get("publisher"),
                    "published": dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else None,
                    "summary": (c.get("summary") or c.get("description") or "")[:280] or None,
                    "url": url, "via": "Yahoo", "_ts": ts or 0})
    out.sort(key=lambda a: -a["_ts"])
    return out


# ===========================================================================
# tool schema for Ollama
TOOLS = [
    {"type": "function", "function": {
        "name": "get_news", "description": "Recent news headlines (with summaries) for one ticker.",
        "parameters": {"type": "object", "properties": {
            "ticker": {"type": "string"}, "limit": {"type": "integer", "description": "1-10"}}, "required": ["ticker"]}}},
    {"type": "function", "function": {
        "name": "search_news", "description": "Search recent financial news by topic, e.g. 'Fed rate decision' or 'AI chip export rules'.",
        "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "get_earnings", "description": "Next earnings date (and how many days away) for a ticker.",
        "parameters": {"type": "object", "properties": {"ticker": {"type": "string"}}, "required": ["ticker"]}}},
    {"type": "function", "function": {
        "name": "get_analyst_actions", "description": "Analyst upgrades/downgrades in the last 30 days for a ticker.",
        "parameters": {"type": "object", "properties": {"ticker": {"type": "string"}}, "required": ["ticker"]}}},
    {"type": "function", "function": {
        "name": "get_price_stats", "description": "Price trend stats for any ticker: returns over 1d/5d/1m/3m, RSI, moving averages.",
        "parameters": {"type": "object", "properties": {"ticker": {"type": "string"}}, "required": ["ticker"]}}},
]

RESEARCH_PROMPT = """You are the research analyst for a small, conservative paper-trading account.
Before the trading checks, you research the tickers in focus and the overall market, then write an
opinion on each one: bullish, neutral or bearish, with a conviction from 0 to 1.

How to work:
- You already have a baseline packet (market overview, recent headlines, earnings dates, price stats).
- The packet already has each focus ticker's latest headlines: don't spend lookups fetching them again
  (get_news on a focus ticker only returns articles you haven't seen, often nothing).
- Use your tools to dig into what matters: search_news on a theme or event behind a big move, analyst
  actions, an upcoming earnings date, a ticker outside the focus list. You have a budget of {budget} tool
  calls; spend them on the questions that could change an opinion. Don't repeat calls you already made.
- If the packet already answers your questions, reply DONE right away: fewer lookups is fine.
- Prefer news from the last few days. Note when something is old or already priced in.
- Use only what the tools return. Never invent headlines, numbers, or events.
- When you've finished researching, reply with the single word DONE."""

PREMARKET_NOTE = """This is the PRE-MARKET run, before the 9:30 AM open. No trades happen now: the 10:00
check uses your notes to decide. The packet has a "premarket" section:
- each focus ticker's "premarket": pre_price (last trade before the open), prev_close, gap_pct (how far
  it will open from yesterday's close if nothing changes), last_trade (time of that trade: an early one
  like 07:00 means few trades since, so the gap is less reliable) and pre_volume when the data has it
- "index_futures": S&P 500 / Nasdaq-100 / Russell 2000 futures vs yesterday's close: the whole market's mood
- "biggest_gaps_elsewhere_on_the_lists": other watchlist names that are moving
For every gap of about 2% or more, work out WHY: look for a headline that explains it (earnings, guidance,
an analyst action, a deal, a lawsuit), and compare it with the futures: a stock down 2% when the futures
are down 2% is just the market; down 6% with futures flat is stock-specific news. Say what you found in
key_points (e.g. "gapping up 5% pre-market on an earnings beat" or "down 3% pre-market, no news, in line
with futures"). An unexplained big gap is a risk. Gaps often fade after the open, so don't treat a gap
alone as a reason to turn bullish or bearish."""

FINAL_PROMPT = """Now write your research notes as JSON.
For each focus ticker (and any other ticker you researched), give your stance, conviction, a 1-2 sentence
summary, key points, risks, and the next catalyst if any. You are shown your PREVIOUS opinion on each
ticker: set changed_from_last=true only if the stance changed, and explain why in change_reason
(what new information moved you). It's fine, and often right, to keep an opinion.
Conviction is how strongly the evidence supports the stance (be calibrated: most should be 0.3-0.7).
Cite sources by headline title in "sources".
Headlines come from more than one news source (the "via" field). Don't flip a stance because of a single
headline from one source: flip when it's corroborated (another source reports it, or the price move agrees).
Otherwise mention it in key_points or risks and keep the stance. Also give an overall market stance (risk_on / neutral /
risk_off) with the main themes.
Be brief: summary 1-2 sentences, at most 3 key points and 2 risks, each a short phrase."""

NOTES_SCHEMA = {
    "type": "object",
    "properties": {
        "market": {"type": "object", "properties": {
            "stance": {"type": "string", "enum": ["risk_on", "neutral", "risk_off"]},
            "summary": {"type": "string"},
            "themes": {"type": "array", "items": {"type": "string"}, "maxItems": 4},
            "changed_from_last": {"type": "boolean"}, "change_reason": {"type": "string"}},
            "required": ["stance", "summary", "themes", "changed_from_last", "change_reason"]},
        "tickers": {"type": "array", "items": {"type": "object", "properties": {
            "ticker": {"type": "string"},
            "stance": {"type": "string", "enum": ["bullish", "neutral", "bearish"]},
            "conviction": {"type": "number"},
            "summary": {"type": "string"},
            "key_points": {"type": "array", "items": {"type": "string"}, "maxItems": 3},
            "risks": {"type": "array", "items": {"type": "string"}, "maxItems": 2},
            "next_catalyst": {"type": "string"},
            "changed_from_last": {"type": "boolean"},
            "change_reason": {"type": "string"},
            "sources": {"type": "array", "items": {"type": "string"}, "maxItems": 2}},
            "required": ["ticker", "stance", "conviction", "summary", "key_points", "risks", "next_catalyst",
                         "changed_from_last", "change_reason", "sources"]}},
    },
    "required": ["market", "tickers"],
}


# ===========================================================================
def focus_tickers(cfg, md, as_of, portfolios, limit: int) -> list[str]:
    """What to research: holdings in the risk sleeves first, then the most active watchlist names
    (the options watchlist only when an account is allowed to open options)."""
    from .strategy import signals
    held, seen = [], set()
    for pf in portfolios:
        for p in pf.positions.values():
            u = p.key.split()[0]
            if p.bucket != "core" and u not in seen:
                held.append(u)
                seen.add(u)
    # the options list only matters once an account can trade options; until then every research slot
    # goes to stocks the bots can actually buy
    from .strategy import options_allowed
    opt_ok = any(options_allowed(cfg, pf.equity())[0] for pf in portfolios) if portfolios else \
        options_allowed(cfg, float(cfg.get("starting_cash") or 0))[0]
    pool = set(cfg["tactical"]["watchlist"]) | (set(cfg["options"]["watchlist"]) if opt_ok else set())
    if any(b.get("use_ai") and b.get("watchlist") == "value" for b in cfg.get("bots", [])):
        pool |= set(cfg.get("_value_watchlist") or [])     # the ai-value bot's candidates get researched too
    cands = []
    for sym in pool:
        if sym in seen or not md.has(sym):
            continue
        s = signals(md, sym, as_of)
        if s:
            # biggest trend + biggest recent move = most likely to produce a trade or need a view
            cands.append((abs(s["ret_3m"]) + 2 * abs(s.get("ret_1d") or 0), sym))
    cands.sort(reverse=True)
    out = held + [s for _, s in cands]
    return out[:max(limit, len(held))]


def cite_matches(cite: str, title: str) -> bool:
    c, k = finnhub._norm(str(cite)), finnhub._norm(str(title))
    return len(c) >= 12 and bool(k) and (c in k or k in c or k[:40] == c[:40])


def cited_by(articles: list[dict], notes: dict | None) -> None:
    """Mark which opinions cited each article. The model cites by headline title, sometimes shortened or
    reworded slightly, so a citation matches when one normalized title contains the other (or they share
    most of their first words)."""
    if not notes:
        return
    for a in articles:
        a.setdefault("cited_by", [])
    entries = [(n.get("ticker"), n.get("sources") or []) for n in notes.get("tickers") or []]
    m = notes.get("market") or {}
    if m.get("sources"):
        entries.append(("market", m["sources"]))
    for who, srcs in entries:
        for cite in srcs:
            best = next((a for a in articles if cite_matches(cite, a.get("title") or "")), None)
            if best is not None and who not in best["cited_by"]:
                best["cited_by"].append(who)


def _preview(result: dict) -> list[str]:
    """A few human-readable lines of what a lookup returned (for the dashboard's lookup trail)."""
    if result.get("error"):
        return [f"error: {result['error']}"[:200]]
    if "articles" in result:
        return [f"{a.get('published') or '?'} · {a.get('publisher') or ''}{' via ' + a['via'] if a.get('via') else ''} · {a['title']}"[:200]
                for a in result["articles"][:6]] \
            or ["no articles in the lookback window"]
    if "actions" in result:
        return [f"{a.get('date')} {a.get('firm')}: {a.get('action')} {a.get('from') or ''}→{a.get('to') or ''}"[:200]
                for a in result["actions"][:6]] or ["no analyst actions"]
    keep = {k: v for k, v in result.items() if k not in ("ticker", "query") and not isinstance(v, (dict, list))}
    return [", ".join(f"{k}={v}" for k, v in list(keep.items())[:8])[:240]] if keep else []


def baseline_packet(src: Sources, tickers: list[str]) -> dict:
    src.phase = "baseline"
    pk = {"market": src.get_market_overview(), "tickers": {}}
    pm = src.premarket
    if pm:
        st = pm.get("stocks") or {}
        skip = set(pm.get("exclude") or [])
        others = sorted(((k, v) for k, v in st.items()
                         if k not in tickers and k not in skip and v.get("gap_pct") is not None),
                        key=lambda kv: -abs(kv[1]["gap_pct"]))
        pk["premarket"] = {"as_of": pm.get("as_of"), "index_futures": pm.get("futures"),
                           "biggest_gaps_elsewhere_on_the_lists": dict(others[:5])}
    for t in tickers:
        news = src.get_news(t, 4)
        pk["tickers"][t] = {
            "price": {k: v for k, v in src.get_price_stats(t).items()
                      if k in ("price", "ret_1d", "ret_5d", "ret_1m", "ret_3m", "rsi14", "pct_from_52w_high", "error")},
            "earnings": {k: v for k, v in src.get_earnings(t).items() if k in ("next_earnings", "days_until")},
            "headlines": [{k: a[k] for k in ("title", "publisher", "published", "via") if a.get(k)}
                          for a in news.get("articles", [])],
        }
        if pm:
            pk["tickers"][t]["premarket"] = (pm.get("stocks") or {}).get(t) or {"status": "no data"}
    for h in [*(pk["market"].get("headlines") or []), *(h for d in pk["tickers"].values() for h in d.get("headlines") or [])]:
        src.shown.add(finnhub._norm(h.get("title") or ""))
    return pk


class ResearchDesk:
    def __init__(self, ai_cfg: dict, rcfg: dict):
        self.ai, self.r = ai_cfg, rcfg
        self.model = ai_cfg["model"]

    def _chat(self, messages, tools=None, fmt=None):
        body = {"model": self.model, "messages": messages, "think": False,
                "options": {**sampling(self.ai, 0.2), "num_ctx": int(self.r.get("num_ctx", 16384))}}
        if tools:
            body["tools"] = tools
        if fmt:
            body["format"] = fmt
        # streaming: only fails if the model goes silent for read_timeout_s, or the call runs past deadline_s
        return compute.chat(body, float(self.r.get("read_timeout_s", 360)),
                            float(self.r.get("call_deadline_s", 600)),
                            server=self.ai.get("compute") or compute.preferred("research"))

    def run(self, src: Sources, tickers: list[str], previous: dict, budget: int, check_label: str) -> dict:
        t0 = time.time()
        trail, err = [], None
        packet = baseline_packet(src, tickers)
        prev_view = {t: previous.get(t) for t in tickers + [MARKET] if previous.get(t)}
        user = (("" if not packet.get("premarket") else PREMARKET_NOTE + "\n\n") +
                f"Check: {check_label}. Date: {_day(src.as_of)}.\n"
                f"Focus tickers: {', '.join(tickers)}\n\n"
                f"Your previous opinions (may be empty on the first run):\n{json.dumps(prev_view, default=str)}\n\n"
                f"Baseline packet:\n{json.dumps(packet, default=str)}")
        messages = [{"role": "system", "content": RESEARCH_PROMPT.format(budget=budget)},
                    {"role": "user", "content": user}]
        calls = 0
        src.phase = "lookup"
        try:
            while calls < budget:
                msg = self._chat(messages, tools=TOOLS)
                tcs = msg.get("tool_calls") or []
                messages.append({"role": "assistant", "content": msg.get("content", ""), "tool_calls": tcs})
                if not tcs:
                    break
                for tc in tcs[: max(0, budget - calls)]:
                    fn = tc.get("function", {})
                    name, args = fn.get("name"), fn.get("arguments") or {}
                    if isinstance(args, str):
                        try:
                            args = json.loads(args)
                        except ValueError:
                            args = {}
                    result = self._exec(src, name, args)
                    calls += 1
                    trail.append({"tool": name, "args": args,
                                  "ok": "error" not in result,
                                  "items": len(result.get("articles", result.get("actions", [])) or []),
                                  "preview": _preview(result)})
                    messages.append({"role": "tool", "tool_name": name, "name": name, "content": _compact(result)})
        except Exception as e:   # the lookup phase failed: still try to write notes from the baseline packet
            err = f"lookups stopped early: {type(e).__name__}: {e}"
            log.warning("research %s", err)
        # Write notes in small batches. Each batch reuses the same conversation prefix (Ollama caches it),
        # so it's quick to start and short to write; one slow batch can't sink the rest.
        batch = max(1, int(self.r.get("notes_batch", 4)))
        groups = [tickers[i:i + batch] for i in range(0, len(tickers), batch)] or [[]]
        notes, failed, retried = {"market": None, "tickers": []}, [], []
        deadline = t0 + float(self.r.get("total_deadline_s", 1200))
        for i, grp in enumerate(groups):
            if time.time() > deadline:
                failed.append(f"{', '.join(grp)} (out of time)")
                continue
            ask = FINAL_PROMPT + (f"\n\nWrite notes ONLY for these tickers this time: {', '.join(grp)}."
                                  if grp else "") + (" Include the market view." if i == 0 else
                                                     " Repeat your market view in one short sentence.")
            try:
                try:
                    part = json.loads(self._chat(messages + [{"role": "user", "content": ask}], fmt=NOTES_SCHEMA)["content"])
                except Exception as e:
                    if "timed out" not in str(e).lower() and "timeout" not in type(e).__name__.lower():
                        raise
                    # the full conversation was too slow to read: retry once with just the packet and a
                    # few-line digest of the lookups instead of every lookup's full results
                    log.warning("research notes for %s timed out; retrying with a shorter request", grp)
                    short = [messages[0], messages[1], {"role": "user", "content":
                             "Your lookups found:\n" + _digest(trail) + "\n\n" + ask}]
                    part = json.loads(self._chat(short, fmt=NOTES_SCHEMA)["content"])
                    retried.append(", ".join(grp))
                if notes["market"] is None and part.get("market"):
                    notes["market"] = part["market"]
                notes["tickers"] += [n for n in part.get("tickers", []) if str(n.get("ticker", "")).upper() in grp]
            except Exception as e:
                failed.append(f"{', '.join(grp)} ({type(e).__name__})")
                log.warning("research notes for %s failed: %s", grp, e)
        if failed:
            msg = "notes failed for: " + "; ".join(failed)
            err = f"{err}; {msg}" if err else msg
        if retried:
            log.info("notes written with the shorter request for: %s", "; ".join(retried))
        if not notes["tickers"] and not notes["market"]:
            notes = None
        return {"notes": _clean(notes) if notes else None, "trail": trail, "error": err, "partial": bool(notes and err),
                "latency_s": round(time.time() - t0, 1), "tickers": tickers, "tool_calls": calls,
                "packet": packet, "articles": src.articles()}

    @staticmethod
    def _exec(src: Sources, name: str, args: dict) -> dict:
        t = str(args.get("ticker", "")).upper().strip()
        if name in ("get_news", "get_earnings", "get_analyst_actions", "get_price_stats") and not TICKER_RE.match(t):
            return {"error": f"invalid ticker '{t}'"}
        if name == "get_news":
            return _only_new(src, src.get_news(t, args.get("limit", 6)))
        if name == "search_news":
            return _only_new(src, src.search_news(args.get("query", "")))
        if name == "get_earnings":
            return src.get_earnings(t)
        if name == "get_analyst_actions":
            return src.get_analyst_actions(t)
        if name == "get_price_stats":
            return src.get_price_stats(t)
        return {"error": f"unknown tool {name}"}


def _only_new(src: Sources, res: dict) -> dict:
    """Drop articles the model already has (in the packet or an earlier lookup): re-sending them only
    makes the conversation longer and the model slower, which is what made research time out."""
    arts = res.get("articles")
    if not isinstance(arts, list):
        return res
    new = [a for a in arts if finnhub._norm(a.get("title") or "") not in src.shown]
    for a in new:
        src.shown.add(finnhub._norm(a.get("title") or ""))
    out = {**res, "articles": new}
    if len(new) < len(arts):
        out["note"] = (f"{len(arts) - len(new)} article(s) left out: you already have them in the packet or an earlier lookup"
                       + ("; nothing new here" if not new else ""))
    return out


def _compact(res: dict) -> str:
    """A lookup result as it goes into the conversation: headlines with a short summary, no links."""
    if isinstance(res.get("articles"), list):
        res = {**res, "articles": [{k: (a.get(k)[:160] if k == "summary" and a.get(k) else a.get(k))
                                    for k in ("title", "publisher", "published", "via", "summary") if a.get(k)}
                                   for a in res["articles"]]}
        res.pop("sources", None)
    return json.dumps(res, default=str)[:4000]


def _digest(trail: list[dict]) -> str:
    """What the lookups found, in a few lines each (used to retry notes with a much shorter request)."""
    out = []
    for t in trail:
        args = ", ".join(f"{k}={v}" for k, v in (t.get("args") or {}).items())
        out.append(f"- {t['tool']}({args}): " + ("; ".join(t.get("preview") or []) or "nothing new"))
    return "\n".join(out) or "(no lookups)"


def _clean(notes: dict) -> dict:
    out = {"market": notes.get("market") or {}, "tickers": []}
    seen = set()
    for n in notes.get("tickers", []):
        t = str(n.get("ticker", "")).upper().strip()
        if not TICKER_RE.match(t) or t in seen:
            continue
        seen.add(t)
        n["ticker"] = t
        n["stance"] = n.get("stance") if n.get("stance") in ("bullish", "neutral", "bearish") else "neutral"
        try:
            n["conviction"] = min(max(float(n.get("conviction", 0.5)), 0.0), 1.0)
        except (TypeError, ValueError):
            n["conviction"] = 0.5
        out["tickers"].append(n)
    return out


def for_reviewer(notes: dict | None, tickers: set[str]) -> dict | None:
    """Compact research context for the trade reviewer: market view + notes on the tickers in play."""
    if not notes:
        return None
    out = {"market": notes.get("market"),
           "notes": [{k: n.get(k) for k in ("ticker", "stance", "conviction", "summary", "key_points", "risks",
                                            "next_catalyst", "changed_from_last", "change_reason")}
                     for n in notes.get("tickers", []) if n["ticker"] in tickers]}
    pm = notes.get("premarket")     # this morning's pre-market snapshot (attached by the 10:00 check)
    if pm:
        out["premarket"] = {"as_of": pm.get("as_of"), "index_futures": pm.get("futures"),
                            "gaps": {t: v for t, v in (pm.get("stocks") or {}).items()
                                     if t in tickers and v.get("gap_pct") is not None}}
    return out
