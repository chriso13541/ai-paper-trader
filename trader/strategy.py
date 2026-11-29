"""The rules-based algorithm. It proposes trades; it doesn't execute them.

Three sleeves:
  core      - target-weight ETF portfolio, rebalanced on drift
  tactical  - trend + momentum single stocks with a trailing stop
  options   - small long calls (uptrends) / puts (downtrends), defined risk

Exits that protect capital (stops, expiry, trend break) are marked
`mandatory`: they execute even if the AI disagrees.
"""
from __future__ import annotations

import itertools
from dataclasses import asdict, dataclass, field

import numpy as np
import pandas as pd

from .data import next_earnings
from .options import MULT, Contract

_ids = itertools.count(1)


@dataclass
class Proposal:
    action: str            # BUY | SELL
    kind: str              # equity | option
    key: str
    bucket: str
    qty: float
    est_price: float
    rationale: str
    signals: dict = field(default_factory=dict)
    mandatory: bool = False
    id: int = field(default_factory=lambda: next(_ids))

    @property
    def notional(self) -> float:
        return self.qty * self.est_price * (MULT if self.kind == "option" else 1)

    @property
    def underlying(self) -> str:
        return self.key.split()[0]

    def to_dict(self) -> dict:
        d = asdict(self)
        d["notional"] = round(self.notional, 2)
        return d


# -- indicators -------------------------------------------------------------
def rsi(s: pd.Series, n: int = 14) -> float:
    d = s.diff().dropna().iloc[-(n * 3):]
    up = d.clip(lower=0).ewm(alpha=1 / n).mean().iloc[-1]
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n).mean().iloc[-1]
    return 100.0 if dn == 0 else float(100 - 100 / (1 + up / dn))


def signals(md, sym: str, as_of) -> dict | None:
    h = md.history(sym, as_of, 260)
    if len(h) < 210:
        return None
    px = float(h.iloc[-1])
    rets = np.log(h).diff().dropna()
    return {
        "price": round(px, 2),
        "sma50": round(float(h.iloc[-50:].mean()), 2),
        "sma200": round(float(h.iloc[-200:].mean()), 2),
        "rsi14": round(rsi(h), 1),
        "ret_1d": round(px / float(h.iloc[-2]) - 1, 4),   # live: includes overnight gap + today so far
        "ret_1m": round(px / float(h.iloc[-21]) - 1, 4),
        "ret_3m": round(px / float(h.iloc[-63]) - 1, 4),
        "vol_20d_ann": round(float(rets.iloc[-20:].std() * np.sqrt(252)), 3),
        "pct_from_52w_high": round(px / float(h.iloc[-252:].max()) - 1, 4),
    }


def trend_break(md, sym: str, as_of, buffer: float = 0.0, days: int = 1) -> dict | None:
    """Has the price closed more than `buffer` below its 50-day average for `days` closes in a row?
    buffer=0, days=1 is the original rule (first close under the average)."""
    days = max(1, int(days))
    h = md.history(sym, as_of, 50 + days + 1)
    if len(h) < 50 + days - 1:
        return None
    sma = h.rolling(50).mean()
    lines = sma.iloc[-days:] * (1 - buffer)
    closes = h.iloc[-days:]
    if lines.isna().any() or not bool((closes < lines).all()):
        return None
    return {"price": round(float(closes.iloc[-1]), 2),
            "sma50": round(float(sma.iloc[-1]), 2), "line": round(float(lines.iloc[-1]), 2),
            "buffer": buffer, "days": days}


def cooldown_left(pf, sym: str, as_of, days: int) -> int:
    """Calendar days until `sym` may be bought again after its last tactical exit (0 = allowed)."""
    last = (getattr(pf, "last_exit", None) or {}).get(sym)
    if not days or not last:
        return 0
    gone = (pd.Timestamp(as_of).normalize() - pd.Timestamp(last[:10])).days
    return max(0, int(days) - gone)


def tactical_rules(cfg) -> dict:
    """Exit/re-entry settings, with the defaults used when config.yaml doesn't mention them."""
    t = cfg["tactical"]
    return {"buffer": float(t.get("trend_exit_buffer", 0.03)),
            "confirm": int(t.get("trend_exit_confirm_days", 2)),
            "cooldown": int(t.get("reentry_cooldown_days", 10))}


def options_allowed(cfg, equity: float) -> tuple[bool, str | None]:
    o = cfg["options"]
    if not o.get("enabled", True):
        return False, "options trading is turned off"
    if equity < float(o.get("min_account", 0) or 0):
        return False, f"account under the ${float(o['min_account']):,.0f} options minimum"
    return True, None


def liquidity_problem(cfg, q: dict) -> str | None:
    """Why an option quote is too illiquid to trade, or None. Only judges what's known:
    backtests have no open interest, and an estimated (closed-market) quote has no real spread."""
    o = cfg["options"]
    sp, oi, vol = q.get("spread_pct"), q.get("oi"), q.get("volume")
    mx = o.get("max_spread_pct", 0.10)
    if sp is not None and mx and sp > mx:
        return f"bid-ask spread {sp:.0%} is wider than the {mx:.0%} limit"
    mo = o.get("min_open_interest", 100)
    if oi is not None and mo and oi < mo:
        return f"open interest {oi:.0f} is below the {mo} minimum"
    mv = o.get("min_volume", 0)
    if vol is not None and mv and vol < mv:
        return f"volume {vol:.0f} today is below the {mv} minimum"
    return None


def market_context(md, benchmark: str, as_of) -> dict:
    s = signals(md, benchmark, as_of) or {}
    if s:
        d = s["price"] / s["sma200"] - 1
        # a dead band so "1% under the 200-day after a dip" reads as sideways, not a downtrend
        s["trend"] = "up" if d > 0.02 else "down" if d < -0.02 else "sideways"
        s["pct_vs_200d_avg"] = round(d, 4)
        s["trend_rule"] = "up/down = benchmark more than 2% above/below its 200-day average; otherwise sideways"
    return {"benchmark": benchmark, **s}


def watchlist_status(cfg, md, pf, as_of, limit: int = 6) -> list[dict]:
    """Tactical names not held: do they pass the entry filter, and if not, why not."""
    t = cfg["tactical"]
    rows = []
    for sym in t["watchlist"]:
        if sym in pf.positions or not md.has(sym):
            continue
        s = signals(md, sym, as_of)
        if not s:
            continue
        fails = []
        if not s["price"] > s["sma50"]:
            fails.append("price below 50-day avg")
        if not s["sma50"] > s["sma200"]:
            fails.append("50-day avg below 200-day")
        if s["ret_3m"] < t["min_momentum_3m"]:
            fails.append(f"3m momentum {s['ret_3m']:+.1%} under {t['min_momentum_3m']:.0%}")
        if s["rsi14"] >= 75:
            fails.append(f"RSI {s['rsi14']} overbought")
        wait = cooldown_left(pf, sym, as_of, tactical_rules(cfg)["cooldown"])
        if wait:
            fails.append(f"re-entry cool-down: sold recently, {wait} more day{'s' if wait != 1 else ''}")
        rows.append({"symbol": sym, "ret_3m": s["ret_3m"], "ret_1d": s["ret_1d"], "rsi14": s["rsi14"],
                     "qualifies": not fails, "blocking": fails})
    rows.sort(key=lambda r: (not r["qualifies"], -r["ret_3m"]))
    return rows[:limit]


# -- strategy ---------------------------------------------------------------
class Strategy:
    def __init__(self, cfg: dict):
        self.cfg = cfg

    def generate(self, pf, broker, md, opts, as_of, entries: bool, end_of_day: bool = True) -> list[Proposal]:
        """Exits run at every check; rebalances/entries only on decision checks.
        Trend-break exits wait for the end-of-day check to avoid intraday whipsaws."""
        eq = pf.equity()
        props = self._exits(pf, md, opts, as_of, end_of_day)
        if entries:
            exiting = {p.key for p in props}
            props += self._core(pf, broker, md, as_of, eq)
            props += self._tactical(pf, broker, md, as_of, eq, exiting)
            props += self._options(pf, md, opts, as_of, eq, exiting)
        return props

    # exits ------------------------------------------------------------------
    def _exits(self, pf, md, opts, as_of, end_of_day=True):
        t, o = self.cfg["tactical"], self.cfg["options"]
        out = []
        for p in pf.positions.values():
            if p.bucket == "tactical":
                sig = signals(md, p.key, as_of)
                stop = p.high_water * (1 - t["trailing_stop"])
                if p.last_price <= stop:
                    out.append(Proposal("SELL", "equity", p.key, "tactical", p.qty, p.last_price,
                                        f"Trailing stop hit: {p.last_price:.2f} <= {stop:.2f} "
                                        f"({t['trailing_stop']:.0%} below high {p.high_water:.2f})",
                                        sig or {}, mandatory=True))
                elif end_of_day and sig:
                    tr = tactical_rules(self.cfg)
                    tb = trend_break(md, p.key, as_of, tr["buffer"], tr["confirm"])
                    if tb:
                        if tr["buffer"] == 0 and tr["confirm"] == 1:
                            why = f"Trend break: price {tb['price']} below 50-day avg {tb['sma50']}"
                        else:
                            n = tr["confirm"]
                            why = (f"Trend break: price {tb['price']} more than {tr['buffer']:.0%} below 50-day avg "
                                   f"{tb['sma50']} (line {tb['line']})" + (f", {n} closes in a row" if n > 1 else ""))
                        out.append(Proposal("SELL", "equity", p.key, "tactical", p.qty, p.last_price,
                                            why, sig, mandatory=True))
            elif p.kind == "option":
                c = p.contract
                reason = None
                if p.pnl_pct >= o["take_profit"]:
                    reason = f"Take profit: {p.pnl_pct:+.0%}"
                elif p.pnl_pct <= -o["stop_loss"]:
                    reason = f"Stop loss: {p.pnl_pct:+.0%}"
                elif c.dte(as_of) <= o["close_dte"]:
                    reason = f"Close before expiry ({c.dte(as_of)} days left)"
                if reason:
                    out.append(Proposal("SELL", "option", p.key, "options", p.qty, p.last_price,
                                        reason, {"pnl_pct": round(p.pnl_pct, 3), "dte": c.dte(as_of)},
                                        mandatory=True))
        return out

    # core -------------------------------------------------------------------
    def _core(self, pf, broker, md, as_of, eq):
        c = self.cfg["core"]
        sleeve = eq * self.cfg["buckets"]["core"]
        cur = {s: (pf.positions[s].value if s in pf.positions else 0.0) for s in c["targets"]}
        cur_total = sum(cur.values()) or 1.0
        first = sum(cur.values()) < 1.0
        # a contribution just landed: top up underweight core ETFs with the new cash (no selling)
        invest_new = pf.pending_invest and not first
        out = []
        for sym, w in c["targets"].items():
            px = md.price(sym, as_of)
            if not px:
                continue
            drift = cur[sym] / cur_total - w if not first else -w
            target_val = sleeve * w
            diff = target_val - cur[sym]
            if invest_new and diff > 25 and abs(drift) <= c["rebalance_drift"]:
                est = broker.quote_buy(sym, "equity", as_of)
                out.append(Proposal("BUY", "equity", sym, "core", diff / est, est,
                                    f"Invest new contribution: bring {sym} up to its {w:.0%} core target",
                                    {"target_weight": w, "drift": round(drift, 4)}))
                continue
            if (first or abs(drift) > c["rebalance_drift"]) and abs(diff) > 25:
                action = "BUY" if diff > 0 else "SELL"
                est = broker.quote_buy(sym, "equity", as_of) if action == "BUY" else px
                out.append(Proposal(action, "equity", sym, "core", abs(diff) / est, est,
                                    "Initial core allocation" if first else
                                    f"Rebalance: weight off target by {drift:+.1%} (target {w:.0%})",
                                    {"target_weight": w, "drift": round(drift, 4)}))
        return out

    # tactical ---------------------------------------------------------------
    def _tactical(self, pf, broker, md, as_of, eq, exiting):
        t = self.cfg["tactical"]
        held = [p for p in pf.positions.values() if p.bucket == "tactical" and p.key not in exiting]
        slots = t["max_positions"] - len(held)
        budget = eq * self.cfg["buckets"]["tactical"] - sum(p.value for p in held)
        if slots <= 0 or budget < 50:
            return []
        cands = []
        cool = tactical_rules(self.cfg)["cooldown"]
        for sym in t["watchlist"]:
            if sym in pf.positions or not md.has(sym) or cooldown_left(pf, sym, as_of, cool):
                continue
            s = signals(md, sym, as_of)
            if not s:
                continue
            if s["price"] > s["sma50"] > s["sma200"] and s["ret_3m"] >= t["min_momentum_3m"] and s["rsi14"] < 75:
                cands.append((s["ret_3m"], sym, s))
        cands.sort(reverse=True)
        out = []
        for mom, sym, s in cands[:slots]:
            size = min(eq * t["max_position_pct"], budget)
            if size < 50:
                break
            est = broker.quote_buy(sym, "equity", as_of)
            out.append(Proposal("BUY", "equity", sym, "tactical", size / est, est,
                                f"Uptrend (price > 50d > 200d avg), 3-month momentum {mom:+.1%}, RSI {s['rsi14']}",
                                s))
            budget -= size
        return out

    # options ----------------------------------------------------------------
    def _options(self, pf, md, opts, as_of, eq, exiting):
        o = self.cfg["options"]
        held = [p for p in pf.positions.values() if p.kind == "option" and p.key not in exiting]
        slots = o["max_positions"] - len(held)
        budget_left = eq * self.cfg["buckets"]["options"] - sum(p.value for p in held)
        held_unders = {p.contract.underlying for p in held}
        if slots <= 0 or not options_allowed(self.cfg, eq)[0]:
            return []
        cands = []
        for sym in o["watchlist"]:
            if sym in held_unders or not md.has(sym):
                continue
            s = signals(md, sym, as_of)
            if not s:
                continue
            if s["price"] > s["sma50"] > s["sma200"] and s["ret_3m"] > 0.05 and 45 <= s["rsi14"] <= 70:
                cands.append((abs(s["ret_3m"]), sym, "C", s))
            elif (o["allow_puts"] and s["price"] < s["sma50"] < s["sma200"]
                  and s["ret_3m"] < -0.05 and s["rsi14"] > 30):
                cands.append((abs(s["ret_3m"]), sym, "P", s))
        cands.sort(reverse=True, key=lambda x: x[0])
        out = []
        for _, sym, right, s in cands:
            if len(out) >= slots:
                break
            per_trade = min(eq * o["max_premium_pct"], budget_left)
            if per_trade < 20:
                break
            pick = self._pick_contract(opts, sym, right, s["price"], per_trade, as_of)
            if not pick:
                continue
            c, ask, row = pick
            qty = max(1, int(per_trade // (ask * MULT)))
            liq = {k: row.get(k) for k in ("spread_pct", "oi", "volume", "real_quote")}
            earn = next_earnings(sym) if getattr(md, "live", False) else None
            side = "call" if right == "C" else "put"
            trend = "uptrend" if right == "C" else "downtrend"
            out.append(Proposal("BUY", "option", c.key, "options", qty, ask,
                                f"Long {side}: {trend}, 3m momentum {s['ret_3m']:+.1%}, "
                                f"strike {c.strike:g} ({(c.strike / s['price'] - 1):+.1%} vs spot), "
                                f"{c.dte(as_of)} DTE. Max loss = premium paid.",
                                {**s, "dte": c.dte(as_of), "strike": c.strike, "right": right, **liq,
                                 "expiry": c.expiry.isoformat(), "next_earnings": earn.isoformat() if earn else None}))
            budget_left -= qty * ask * MULT
        return out

    def _pick_contract(self, opts, sym, right, spot, budget, as_of):
        o = self.cfg["options"]
        exps = [e for e in opts.expiries(sym, as_of)
                if o["min_dte"] <= (e - pd.Timestamp(as_of).date()).days <= o["max_dte"]]
        if not exps:
            return None
        exp = min(exps, key=lambda e: abs((e - pd.Timestamp(as_of).date()).days - 45))
        rows = opts.chain(sym, exp, right, as_of)
        # OTM strikes within max_otm, nearest-the-money first
        if right == "C":
            rows = [r for r in rows if spot <= r["strike"] <= spot * (1 + o["max_otm"])]
            rows.sort(key=lambda r: r["strike"])
        else:
            rows = [r for r in rows if spot * (1 - o["max_otm"]) <= r["strike"] <= spot]
            rows.sort(key=lambda r: -r["strike"])
        affordable = [r for r in rows if 0.05 <= r["ask"] and r["ask"] * MULT <= budget]
        # prefer contracts that pass the liquidity rules (risk.py vetoes the rest anyway)
        liquid = [r for r in affordable if not liquidity_problem(self.cfg, r)]
        for r in liquid or affordable:
            return Contract(sym, exp, r["strike"], right), r["ask"], r
        return None
