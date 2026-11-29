"""One trading step for one bot: settle -> mark -> propose -> review -> risk -> execute -> narrate -> log."""
from __future__ import annotations

import calendar
import datetime as dt
import logging

import pandas as pd

from .broker import PaperBroker, Portfolio
from .data import recent_news
from .options import MULT
from .risk import RiskManager
from .research import for_reviewer
from .strategy import Proposal, Strategy, market_context, watchlist_status

log = logging.getLogger(__name__)


# -- contribution schedule ---------------------------------------------------
def _advance(d: dt.date, freq: str, day: int) -> dt.date:
    if freq == "weekly":
        return d + dt.timedelta(days=7)
    if freq == "biweekly":
        return d + dt.timedelta(days=14)
    y, m = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
    return dt.date(y, m, min(day, calendar.monthrange(y, m)[1]))


def first_due(start: dt.date, freq: str, day: int) -> dt.date:
    """First contribution strictly after the start date (the starting cash is the first deposit)."""
    if freq in ("weekly", "biweekly"):
        return _advance(start, freq, day)
    d = dt.date(start.year, start.month, min(day, calendar.monthrange(start.year, start.month)[1]))
    return d if d > start else _advance(d, freq, day)


def contribution_label(c: dict | None) -> str:
    if not c or not c.get("amount"):
        return "none"
    f = c.get("frequency", "monthly")
    when = f"on day {c.get('day', 1)}" if f == "monthly" else ""
    return f"${c['amount']:,.0f} {f} {when}".strip()


class BotRunner:
    def __init__(self, name: str, use_ai: bool, cfg: dict, md, opts, db, reviewer=None,
                 portfolio: Portfolio | None = None, fetch_news: bool = False,
                 starting_cash: float | None = None, narrator=None, contribution: dict | None = None):
        self.name, self.use_ai, self.cfg = name, use_ai, cfg
        self.md, self.opts, self.db, self.reviewer = md, opts, db, reviewer
        self.narrator = narrator  # an LLMReviewer used only to write the plain-English plan (optional)
        self.starting_cash = float(starting_cash if starting_cash is not None else cfg["starting_cash"])
        self.pf = portfolio or Portfolio(cash=self.starting_cash, peak_equity=self.starting_cash)
        # {"amount": 300, "frequency": "monthly"|"biweekly"|"weekly", "day": 1}; amount 0 = off
        self.contribution = contribution or {"amount": 0}
        self.research = None  # this check's research notes (set by the caller for AI bots)
        if not self.pf.deposits:  # new portfolio, or one saved before contributions existed
            self.pf.deposits = self.starting_cash
            eq = self.pf.equity()
            self.pf.last_eq = eq
            self.pf.twr = self.pf.peak_twr = eq / self.starting_cash if self.starting_cash else 1.0
        self.broker = PaperBroker(self.pf, md, opts, cfg["risk"])
        self.strategy = Strategy(cfg)
        self.risk = RiskManager(cfg)
        self.fetch_news = fetch_news
        db.add_bot(name, use_ai, self.starting_cash,
                   (reviewer.model if reviewer else cfg["ai"]["model"]) if use_ai else None)

    def _contribute(self, as_of, date: str, bench_price: float) -> float:
        """Deposit any contributions that have come due. Returns the amount added."""
        c = self.contribution
        amt = float(c.get("amount") or 0)
        if amt <= 0:
            self.pf.next_contrib = ""  # restart the schedule cleanly if it's turned on later
            return 0.0
        today = pd.Timestamp(as_of).date()
        freq, day = c.get("frequency", "monthly"), int(c.get("day", 1))
        if not self.pf.next_contrib:
            self.pf.next_contrib = first_due(today, freq, day).isoformat()
            return 0.0
        due, n = dt.date.fromisoformat(self.pf.next_contrib), 0
        while due <= today and n < 60:  # catch up on missed ones (e.g. the Mac was off), capped
            n += 1
            due = _advance(due, freq, day)
        self.pf.next_contrib = due.isoformat()
        if not n:
            return 0.0
        total = amt * n
        self.pf.cash += total
        self.pf.deposits += total
        self.pf.flow_since_snap += total
        if bench_price:
            self.pf.bench_units += total / bench_price
        self.pf.pending_invest = True
        note = f"{contribution_label(c)}" + (f" ({n} periods)" if n > 1 else "")
        self.db.cashflow(self.name, date, total, "contribution", note)
        return total

    def step(self, as_of, decision_day: bool, bench_price: float, ts: str | None = None,
             check: str | None = None, end_of_day: bool = True, narrate: bool = True) -> dict:
        """bench_price = benchmark close/last price at as_of.
        ts = label stored in the DB (date for backtests, 'YYYY-MM-DD HH:MM' for live checks)."""
        date = ts or pd.Timestamp(as_of).date().isoformat()
        self.risk.new_day(self.pf, as_of)
        outcomes = []  # everything that happened at this check, for the narrative
        if not self.pf.bench_units and bench_price:   # benchmark investor starts with the same cash
            self.pf.bench_units = self.pf.deposits / bench_price
        deposited = self._contribute(as_of, date, bench_price)
        if deposited:
            outcomes.append({"action": "DEPOSIT", "usd": round(deposited, 2),
                             "note": f"scheduled contribution ({contribution_label(self.contribution)})"})

        for f in self.broker.settle_expired(as_of):
            f.ts = date
            self.db.trade(self.name, f, "Option expired: settled at intrinsic value", True)
            outcomes.append({"action": "SELL", "instrument": f.key, "executed": True, "rule": "option expired",
                             "realized_pnl": round(f.realized_pnl or 0, 2)})
        self.broker.mark_to_market(as_of)

        props = self.strategy.generate(self.pf, self.broker, self.md, self.opts, as_of,
                                       entries=decision_day, end_of_day=end_of_day)

        # --- AI review -------------------------------------------------------
        review = None
        market = market_context(self.md, self.cfg["benchmark"], as_of)
        if self.use_ai and self.reviewer and decision_day:
            news = None
            if self.fetch_news:
                news = {u: recent_news(u) for u in {p.underlying for p in props if not p.mandatory}}
            in_play = {p.underlying for p in props} | {p.key.split()[0] for p in self.pf.positions.values()}
            review = self.reviewer.review(props, self.pf, market, as_of, news, check,
                                          research=for_reviewer(self.research, in_play))
            if review.get("raw") is not None or review.get("error"):
                self.db.review(self.name, date, self.reviewer.model, review)
            selling = {p.key for p in props if p.action == "SELL"}
            for c in review.get("close", []):
                pos = self.pf.positions.get(c["key"])
                # core ETFs are managed by rebalancing only; AI closes apply to risk sleeves
                if pos and pos.bucket != "core" and c["key"] not in selling:
                    p = Proposal("SELL", pos.kind, pos.key, pos.bucket, pos.qty, pos.last_price,
                                 "AI suggested early close", {"pnl_pct": round(pos.pnl_pct, 4)})
                    review["decisions"][p.id] = {"verdict": "approve", "size_scale": 1.0,
                                                 "confidence": None, "reasoning": c["reasoning"]}
                    props.append(p)

        # --- execute: sells first so their cash is available for buys ----------
        props.sort(key=lambda p: (p.action != "SELL", not p.mandatory))
        executed = 0
        for p in props:
            if p.mandatory:
                dec = {"verdict": "mandatory", "size_scale": 1.0, "confidence": None,
                       "reasoning": "Rule-based exit - executes regardless of AI"}
            elif self.use_ai:
                dec = (review or {}).get("decisions", {}).get(
                    p.id, {"verdict": "reject", "size_scale": 0.0, "confidence": 0, "reasoning": "not reviewed"})
            else:
                dec = {"verdict": "auto", "size_scale": 1.0, "confidence": None, "reasoning": None}

            # options need more conviction from the AI than stock trades
            need = float(self.cfg["options"].get("min_ai_confidence", 0) or 0)
            if (self.use_ai and p.kind == "option" and p.action == "BUY" and need
                    and dec.get("verdict") in ("approve", "reduce") and (dec.get("confidence") or 0) < need):
                dec = {**dec, "verdict": "reject", "size_scale": 0.0,
                       "reasoning": f"[Options need AI confidence {need:.2f}+; it gave {dec.get('confidence') or 0:.2f}] "
                                    + (dec.get("reasoning") or "")}
            # realized P&L is only known after the sell, so grab cost basis first
            held = self.pf.positions.get(p.key)
            qty, block = self.risk.size(p, dec["size_scale"], self.pf, self.broker, as_of)
            fill = None
            if qty > 0:
                fill = (self.broker.sell(p.key, qty, as_of) if p.action == "SELL"
                        else self.broker.buy(p.key, p.kind, qty, p.bucket, as_of))
                if fill:
                    fill.ts = date
                    if p.bucket != "core":  # rebalancing doesn't use up the daily trade budget
                        self.pf.trades_today += 1
                    if p.action == "SELL" and p.bucket == "tactical":
                        self.pf.last_exit[p.key] = date[:10]
                    executed += 1
                    self.db.trade(self.name, fill, p.rationale, p.mandatory,
                                  dec.get("verdict") if self.use_ai else None, dec.get("reasoning"))
                elif not block:
                    block = "broker could not fill"
            ref = self.md.price(p.underlying, as_of)
            self.db.decision(self.name, date, p, dec, fill.qty if fill else 0, block, ref)
            o = {"action": p.action, "instrument": p.key, "sleeve": p.bucket,
                 "usd": round((fill.qty * fill.price * (MULT if p.kind == "option" else 1)) if fill else p.notional, 2),
                 "executed": bool(fill), "algorithm_reason": p.rationale,
                 "rule_based_exit": p.mandatory}
            if self.use_ai and not p.mandatory:
                o["reviewer_verdict"] = dec.get("verdict")
                o["reviewer_reasoning"] = dec.get("reasoning")
                if dec.get("verdict") == "reduce" and fill:
                    o["note"] = f"reviewer reduced size to {dec.get('size_scale', 0):.0%}"
            if block:
                o["blocked_because"] = block
            if fill and fill.realized_pnl is not None:
                o["realized_pnl"] = round(fill.realized_pnl, 2)
            elif held and p.action == "SELL":
                o["pnl_pct"] = round(held.pnl_pct, 4)
            if p.action == "BUY":
                o["signals"] = {k: v for k, v in p.signals.items()
                                if k in ("ret_1d", "ret_1m", "ret_3m", "rsi14", "dte", "strike", "pct_from_52w_high")}
            outcomes.append(o)

        self.broker.mark_to_market(as_of)
        if decision_day:
            self.pf.pending_invest = False
        # close out the time-weighted return period: growth excluding today's deposits
        self.pf.twr = self.pf.twr_now()
        self.pf.peak_twr = max(self.pf.peak_twr, self.pf.twr)
        self.pf.last_eq = self.pf.equity()
        self.pf.flow_since_snap = 0.0
        self.db.snapshot(self.name, date, self.pf, self.pf.bench_units * bench_price if bench_price else None)

        narrative = None
        if self.narrator and narrate:
            narrative = self.narrator.narrate(self._narrative_context(as_of, check, market, outcomes, review))
            if narrative:
                self.db.narrative(self.name, date, check, self.narrator.model, dict(narrative))

        self.db.save_state(self.name, self.pf.to_dict())
        return {"bot": self.name, "date": date, "equity": round(self.pf.equity(), 2),
                "starting_cash": self.starting_cash, "deposits": round(self.pf.deposits, 2),
                "deposited": deposited, "twr": self.pf.twr,
                "proposals": len(props), "executed": executed,
                "market_view": (review or {}).get("market_view"), "narrative": narrative}

    # ------------------------------------------------------------------------
    def _narrative_context(self, as_of, check, market, outcomes, review) -> dict:
        t, o = self.cfg["tactical"], self.cfg["options"]
        eq = self.pf.equity()
        holding = []
        for p in self.pf.positions.values():
            h = {"instrument": p.key, "sleeve": p.bucket, "value": round(p.value, 2),
                 "pnl_pct": round(p.pnl_pct, 4), "weight": round(p.value / eq, 4) if eq else 0}
            if p.bucket == "tactical":
                stop = p.high_water * (1 - t["trailing_stop"])
                h["trailing_stop_price"] = round(stop, 2)
                h["pct_above_stop"] = round(p.last_price / stop - 1, 4) if stop else None
            elif p.kind == "option":
                h["days_to_expiry"] = p.contract.dte(as_of)
                h["exit_rules"] = (f"take profit at +{o['take_profit']:.0%}, stop at -{o['stop_loss']:.0%}, "
                                   f"close with {o['close_dte']} days left")
            holding.append(h)
        dd = self.pf.drawdown()
        return {
            "bot": self.name,
            "bot_type": "algorithm + AI reviewer" if self.use_ai else "pure algorithm (no AI review)",
            "check": check or "end-of-day review",
            "account": {"equity": round(eq, 2), "cash": round(self.pf.cash, 2),
                        "money_put_in": round(self.pf.deposits, 2),
                        "gain_loss_usd": round(eq - self.pf.deposits, 2),
                        "time_weighted_return": round(self.pf.twr - 1, 4),
                        "drawdown_from_peak": round(dd, 4),
                        "contributions": contribution_label(self.contribution)},
            "market": market,
            "reviewer_market_view": (review or {}).get("market_view"),
            "actions": outcomes,
            "holding": holding,
            "research_opinion_changes": [
                {"ticker": n["ticker"], "now": n["stance"], "why": n.get("change_reason")}
                for n in (self.research or {}).get("tickers", []) if n.get("changed_from_last")] if self.use_ai else None,
            "research_market_view": ((self.research or {}).get("market") or {}).get("summary") if self.use_ai else None,
            "watchlist": watchlist_status(self.cfg, self.md, self.pf, as_of),
        }
