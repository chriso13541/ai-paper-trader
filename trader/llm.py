"""Local-LLM trade reviewer (Ollama).

The model is a reviewer, not a trader. For each proposal it can:
  approve      - take it as proposed
  reduce       - take it at a smaller size (size_scale between 0 and 1)
  reject       - skip it
It can also suggest closing existing positions (risk-reducing only).
It can never make a trade bigger, add a ticker, or skip a mandatory exit.

If Ollama is down or the output is garbage, every non-mandatory proposal is
rejected. Failing safe means "do nothing", never "do something random".
"""
from __future__ import annotations

import json
import logging
import re
import time

import requests

from . import compute

log = logging.getLogger(__name__)


def ollama_chat(url: str, body: dict, read_timeout: float = 180, deadline_s: float = 900,
                headers: dict | None = None) -> dict:
    """Call Ollama with streaming. A slow-but-working model never hits a read timeout: the timeout
    only fires if NO tokens arrive for `read_timeout` seconds. `deadline_s` caps the whole call.
    Returns the assembled message: {"content", "tool_calls", "thinking"}."""
    body = {**body, "stream": True, "keep_alive": body.get("keep_alive", "30m")}
    t0 = time.time()
    content, thinking, tool_calls = [], [], []
    with requests.post(url, json=body, stream=True, timeout=(10, read_timeout), headers=headers or {}) as r:
        if r.status_code >= 400:   # keep Ollama's own message (e.g. "structured output is unavailable")
            try:
                msg = r.json().get("error") or r.text
            except ValueError:
                msg = r.text
            e = requests.HTTPError(f"ollama {r.status_code}: {msg[:300]}")
            e.response = r
            raise e
        for line in r.iter_lines():
            if not line:
                continue
            ch = json.loads(line)
            if ch.get("error"):
                raise RuntimeError(f"ollama: {ch['error']}")
            m = ch.get("message") or {}
            if m.get("content"):
                content.append(m["content"])
            if m.get("thinking"):
                thinking.append(m["thinking"])
            if m.get("tool_calls"):
                tool_calls.extend(m["tool_calls"])
            if ch.get("done"):
                break
            if time.time() - t0 > deadline_s:
                raise TimeoutError(f"model still writing after {deadline_s:.0f}s (deadline)")
    return {"role": "assistant", "content": "".join(content), "tool_calls": tool_calls or None,
            "thinking": "".join(thinking) or None}


def relativize(sig: dict) -> dict:
    """Replace absolute price levels with ratios (for anonymized backtests)."""
    s = dict(sig)
    px = s.pop("price", None)
    for k in ("sma50", "sma200"):
        v = s.pop(k, None)
        if px and v:
            s[f"price_vs_{k}"] = round(px / v - 1, 4)
    k = s.pop("strike", None)
    if px and k:
        s["strike_vs_spot"] = round(k / px - 1, 4)
    return s

def sampling(ai_cfg: dict, default_temp: float = 0.0) -> dict:
    """Ollama sampling options: temperature + fixed seed, so the same inputs give the same output."""
    t = ai_cfg.get("temperature", default_temp)
    out = {"temperature": float(default_temp if t is None else t)}
    if ai_cfg.get("seed") is not None:
        out["seed"] = int(ai_cfg["seed"])
    return out


SYSTEM_PROMPT = """You are the risk-review analyst for a small, conservative paper-trading account.
A rules-based algorithm proposes trades. Your job is to approve, reduce, or reject each one,
explaining your reasoning in 1-3 plain sentences that cite the numbers you were given.

Principles:
- Capital preservation first. This account should avoid large losses more than it chases gains.
- Core ETF rebalances are low-risk housekeeping; approve them unless something is clearly wrong.
- The market "trend" is up / sideways / down from the benchmark vs its 200-day average (sideways = within
  2%); read "pct_vs_200d_avg" and recent returns rather than treating the label as absolute.
- Be skeptical of single-stock and options entries when: the broad market trend is down,
  volatility is very high, RSI is stretched, the move looks extended far above the 50-day average,
  or the account is already in drawdown.
- Long options lose value over time; only approve when the trend evidence is strong.
- Calls and puts get the same standard. A long put in a confirmed downtrend is the trend-following
  trade, just as a long call is in an uptrend. Judge both by the strength of the trend evidence;
  don't reject a put just because it is a bearish bet, or approve a call just because it is bullish.
- The "check" field says when in the trading day this review happens. Early checks see prices
  that include overnight/after-hours moves (ret_1d); a large gap is a reason for caution, not
  automatically a reason to chase. Late checks are closer to the day's final price.
- Use only the data provided. Do not invent news, prices, or events. If information is missing, say so.
- If a "research" section is present, it holds the research analyst's current opinions (stance,
  conviction, risks, next catalyst) and market view. Weigh them: an imminent earnings date or a
  bearish high-conviction note is a reason to shrink or skip an entry; say so when it drives your verdict.
- "research.premarket" (when present) is how each stock traded before today's open: gap_pct vs yesterday's
  close, pre-market volume, and index futures. The analyst's key_points say whether news explains a gap.
  Chasing a big unexplained gap up is risky (gaps often fade); a stock that gapped down on bad news
  deserves caution on an entry. A gap in line with the futures is just the market.
- "confidence" is how sure you are that your verdict is right (0 to 1). Be calibrated, not always 0.8.
- You may list existing tactical or options positions in close_suggestions (never core ETFs),
  only if the provided data gives a clear reason. An empty list is a perfectly good answer.

Respond ONLY with JSON matching the schema."""

RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "market_view": {"type": "string"},
        "decisions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "verdict": {"type": "string", "enum": ["approve", "reduce", "reject"]},
                    "size_scale": {"type": "number"},
                    "confidence": {"type": "number"},
                    "reasoning": {"type": "string"},
                },
                "required": ["id", "verdict", "size_scale", "confidence", "reasoning"],
            },
        },
        "close_suggestions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"position": {"type": "string"}, "reasoning": {"type": "string"}},
                "required": ["position", "reasoning"],
            },
        },
    },
    "required": ["market_view", "decisions", "close_suggestions"],
}

NARRATIVE_PROMPT = """You write the plain-English trading journal for a paper-trading bot.
You are given what the bot did at this check: trades it executed, proposals it skipped (and why),
positions it is holding (with how close each is to its exit rules), and stocks it is watching.

Write in the first person as the bot ("I'm buying...", "I'm selling...").
- Every buy, sell and skip needs a "because" grounded in the numbers provided (momentum, trend,
  RSI, stop levels, P&L, reviewer reasoning, risk limits). No vague filler.
- Only mention instruments that appear in the data. Never invent news, prices or events.
- Mandatory exits (stops, expiry, trend breaks) are rules, not opinions; say which rule fired.
- A DEPOSIT action is new money the owner added (a scheduled contribution), not a gain. Mention it
  in the headline and say where the new cash is going (usually core ETF top-ups this check).
- "gain_loss_usd" already excludes deposits; "time_weighted_return" is the strategy's real return.
- If "research_opinion_changes" is non-empty, mention the most important change of mind in risk_note or
  the relevant item (e.g. "turned bearish on X after ...").
- If nothing happened, say so briefly and explain what would change that.
- Group core-sleeve ETF rebalances into ONE item (instrument "Core ETFs") instead of one line each.
- Under "holding", cover the tactical and options positions (how far each is from its stop or exit
  rule); summarize the core ETFs in one item.
- "watching": name the 2-4 most interesting watchlist names and what each still needs to qualify.
- Keep each "why" to 1-2 sentences. The headline is one sentence summarizing this check.
Respond ONLY with JSON matching the schema."""

NARRATIVE_SCHEMA = {
    "type": "object",
    "properties": {
        "headline": {"type": "string"},
        "buying": {"type": "array", "items": {"type": "object", "properties": {
            "instrument": {"type": "string"}, "why": {"type": "string"}}, "required": ["instrument", "why"]}},
        "selling": {"type": "array", "items": {"type": "object", "properties": {
            "instrument": {"type": "string"}, "why": {"type": "string"}}, "required": ["instrument", "why"]}},
        "skipped": {"type": "array", "items": {"type": "object", "properties": {
            "instrument": {"type": "string"}, "why": {"type": "string"}}, "required": ["instrument", "why"]}},
        "holding": {"type": "array", "items": {"type": "object", "properties": {
            "instrument": {"type": "string"}, "note": {"type": "string"}}, "required": ["instrument", "note"]}},
        "watching": {"type": "string"},
        "risk_note": {"type": "string"},
    },
    "required": ["headline", "buying", "selling", "skipped", "holding", "watching", "risk_note"],
}

CORE_ROLES = {"VTI": "total US stock market ETF", "BND": "total bond market ETF",
              "SGOV": "0-3 month treasury bill ETF", "GLD": "gold ETF", "SPY": "S&P 500 ETF",
              "QQQ": "Nasdaq-100 ETF", "IWM": "Russell 2000 small-cap ETF"}


class Anonymizer:
    """Maps tickers to stable aliases so the model can't lean on hindsight."""

    def __init__(self, enabled: bool):
        self.enabled = enabled
        self.fwd: dict[str, str] = {}

    def alias(self, sym: str) -> str:
        if not self.enabled:
            return sym
        if sym not in self.fwd:
            role = CORE_ROLES.get(sym, "stock")
            tag = "ETF" if sym in CORE_ROLES else "STOCK"
            self.fwd[sym] = f"{tag}_{len(self.fwd) + 1} ({role})" if tag == "ETF" else f"{tag}_{len(self.fwd) + 1}"
        return self.fwd[sym]

    def key(self, key: str) -> str:
        parts = key.split()
        if len(parts) == 3:  # option key: hide the absolute expiry date too
            return f"{self.alias(parts[0])} {parts[2]} option"
        return self.alias(key)


class LLMReviewer:
    def __init__(self, ai_cfg: dict, anonymize: bool = False):
        self.cfg = ai_cfg
        self.model = ai_cfg["model"]
        self.server = ai_cfg.get("compute")   # pinned compute server, or None = the active one
        self.anon = Anonymizer(anonymize)
        self.day_counter = 0

    def _chat(self, body, task: str = "review"):
        # a pinned server (backtests) wins; otherwise the node preferred for this kind of work, else the active one
        return compute.chat(body, self.cfg.get("timeout_s", 180), self.cfg.get("deadline_s", 600),
                            server=self.server or compute.preferred(task))

    def available(self) -> bool:
        s = compute.available(self.model, self.server or compute.preferred("review"))
        if not s:
            log.warning("No compute server has %s right now (active: %s). Check Tools -> Compute servers, "
                        "or run `ollama pull %s` on the compute server.", self.model, compute.active_name(), self.model)
        return s is not None

    # -- prompt -----------------------------------------------------------
    def build_prompt(self, proposals, pf, market, as_of, news: dict | None, check: str | None = None,
                     research: dict | None = None) -> dict:
        eq = pf.equity()
        a = self.anon
        dd = pf.drawdown()
        positions = [{
            "position": a.key(p.key), "bucket": p.bucket, "value": round(p.value, 2),
            "pnl_pct": round(p.pnl_pct, 4), "weight_of_account": round(p.value / eq, 4) if eq else 0,
        } for p in pf.positions.values()]
        props = []
        for p in proposals:
            d = {"id": p.id, "action": p.action, "instrument": a.key(p.key), "kind": p.kind,
                 "bucket": p.bucket, "notional_usd": round(p.notional, 2),
                 "pct_of_account": round(p.notional / eq, 4) if eq else 0,
                 "algorithm_rationale": p.rationale, "signals": p.signals}
            if a.enabled:  # strip absolute prices/strikes, which can identify a ticker + era
                d["algorithm_rationale"] = re.sub(r"strike [\d.]+ ", "strike ",
                                                  p.rationale.replace(p.underlying, a.alias(p.underlying)))
                d["signals"] = relativize(p.signals)
            if news and p.underlying in news and news[p.underlying]:
                d["recent_headlines"] = news[p.underlying]
            props.append(d)
        ctx = {
            "date": "hidden (backtest)" if a.enabled else str(as_of)[:10],
            "check": check or "end-of-day review",
            "account": {"equity": round(eq, 2), "cash": round(pf.cash, 2),
                        "drawdown_from_peak": round(dd, 4),
                        "bucket_weights": {b: round(pf.bucket_value(b) / eq, 4) if eq else 0
                                           for b in ("core", "tactical", "options")}},
            "market": {**(relativize(market) if a.enabled else market),
                       "benchmark": a.alias(market.get("benchmark", "SPY"))},
            "positions": positions,
            "proposals": props,
        }
        if research and not a.enabled:
            ctx["research"] = research
        return ctx

    # -- narrative --------------------------------------------------------
    def narrate(self, ctx: dict) -> dict | None:
        """Turn what happened at a check into a short first-person plan. None on failure."""
        body = {
            "model": self.model, "stream": False, "format": NARRATIVE_SCHEMA, "think": False,
            "options": {**sampling(self.cfg, 0.3), "num_ctx": 8192},
            "messages": [{"role": "system", "content": NARRATIVE_PROMPT},
                         {"role": "user", "content": "What happened at this check:\n\n" +
                          json.dumps(ctx, indent=1, default=str)}],
        }
        t0 = time.time()
        try:
            msg = self._chat(body, task="plans")
            out = json.loads(msg["content"])
            out["_latency_s"] = round(time.time() - t0, 1)
            return out
        except Exception as e:
            log.warning("narrative failed: %s", e)
            return None

    # -- call -------------------------------------------------------------
    def review(self, proposals, pf, market, as_of, news=None, check=None, research=None) -> dict:
        reviewable = [p for p in proposals if not p.mandatory]
        if not reviewable and not (self.cfg.get("allow_early_close") and pf.positions):
            return {"market_view": "", "decisions": {}, "close": [], "raw": None, "latency_s": 0}
        ctx = self.build_prompt(reviewable, pf, market, as_of, news, check, research)
        user = ("Review these proposed trades.\n\n" + json.dumps(ctx, indent=1, default=str))
        body = {
            "model": self.model, "stream": False, "format": RESPONSE_SCHEMA,
            "think": bool(self.cfg.get("think", False)),
            "options": {**sampling(self.cfg, 0.0), "num_ctx": 8192},
            "messages": [{"role": "system", "content": SYSTEM_PROMPT},
                         {"role": "user", "content": user}],
        }
        t0 = time.time()
        parsed, raw, err, server = None, None, None, None
        for attempt in range(2):
            try:
                msg = self._chat(body)
                raw = msg.get("content", "")
                server = msg.get("_server")
                if msg.get("_schema_errors"):   # still wrong after one correction: don't trade on it
                    raise ValueError("reply didn't match the review schema: " + "; ".join(msg["_schema_errors"][:3]))
                parsed = json.loads(raw)
                if msg.get("thinking"):
                    parsed["_thinking"] = msg["thinking"]
                break
            except Exception as e:
                err = f"{type(e).__name__}: {e}"
                log.warning("LLM call failed (attempt %d): %s", attempt + 1, err)
        latency = round(time.time() - t0, 1)
        prompt = (json.dumps({"model": body["model"], "options": body["options"], "think": body["think"],
                              "system": SYSTEM_PROMPT, "user": user,
                              # not sent to the model: lets `replay` map ids back to real instruments
                              "proposal_keys": {str(p.id): p.key for p in reviewable}}, default=str)
                  if self.cfg.get("log_prompts", True) else None)
        if parsed is None:
            return {"market_view": f"LLM unavailable ({err}); all discretionary trades rejected.",
                    "decisions": {p.id: {"verdict": "reject", "size_scale": 0, "confidence": 0,
                                         "reasoning": "LLM error - fail safe"} for p in reviewable},
                    "close": [], "raw": raw, "latency_s": latency, "error": err, "prompt": prompt, "server": server}

        valid_ids = {p.id for p in reviewable}
        decisions = {}
        for d in parsed.get("decisions", []):
            try:
                pid = int(d["id"])
            except Exception:
                continue
            if pid not in valid_ids:
                continue
            verdict = d.get("verdict", "reject")
            scale = float(d.get("size_scale", 0) or 0)
            scale = 1.0 if verdict == "approve" else 0.0 if verdict == "reject" else min(max(scale, 0.0), 1.0)
            conf = min(max(float(d.get("confidence", 0) or 0), 0.0), 1.0)
            why = str(d.get("reasoning", ""))[:1500]
            floor = float(self.cfg.get("min_confidence", 0) or 0)
            if verdict in ("approve", "reduce") and conf < floor:
                # hard rule: a hesitant yes counts as a no
                why = f"[Treated as reject: confidence {conf:.2f} is under the {floor:.2f} minimum] " + why
                verdict, scale = "reject", 0.0
            decisions[pid] = {"verdict": verdict, "size_scale": scale, "confidence": conf, "reasoning": why}
        for pid in valid_ids - decisions.keys():  # model skipped one -> reject
            decisions[pid] = {"verdict": "reject", "size_scale": 0, "confidence": 0,
                              "reasoning": "No decision returned by model - fail safe"}

        # map close suggestions back to real position keys
        rev = {self.anon.key(k): k for k in pf.positions}
        closes = []
        if self.cfg.get("allow_early_close"):
            for c in parsed.get("close_suggestions", []):
                real = rev.get(c.get("position")) or (c.get("position") if c.get("position") in pf.positions else None)
                if real:
                    closes.append({"key": real, "reasoning": str(c.get("reasoning", ""))[:800]})
        return {"market_view": str(parsed.get("market_view", ""))[:1500], "decisions": decisions,
                "close": closes, "raw": raw, "latency_s": latency,
                "thinking": parsed.get("_thinking"), "prompt": prompt, "server": server}
