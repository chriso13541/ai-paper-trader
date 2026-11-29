"""Hard risk limits. Applied to every bot, after the AI. Nothing bypasses this."""
from __future__ import annotations

import pandas as pd

from .options import MULT


class RiskManager:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.r = cfg["risk"]

    def new_day(self, pf, as_of):
        d = pd.Timestamp(as_of).date().isoformat()
        if pf.trade_day != d:
            pf.trade_day, pf.trades_today = d, 0
            pf.day_start_eq, pf.day_start_deposits = pf.equity(), pf.deposits

    def day_loss(self, pf) -> float:
        """Today's loss as a fraction of the day's starting equity (deposits today don't count)."""
        if not pf.day_start_eq:
            return 0.0
        flows = pf.deposits - (pf.day_start_deposits or pf.deposits)
        return max(0.0, 1 - (pf.equity() - flows) / pf.day_start_eq)

    def option_veto(self, prop, as_of) -> str | None:
        """Hard rules for buying options, on top of the strategy's own limits."""
        from .strategy import liquidity_problem
        o, s = self.cfg["options"], prop.signals or {}
        why = liquidity_problem(self.cfg, s)
        if why:
            return why
        if o.get("require_live_quote", True) and s.get("real_quote") is False:
            return "no live bid/ask quote (market closed or no quotes): price would be a guess"
        if o.get("avoid_earnings", True) and s.get("next_earnings") and s.get("expiry"):
            today = pd.Timestamp(as_of).date().isoformat()
            if today <= s["next_earnings"] <= s["expiry"]:
                return (f"earnings on {s['next_earnings']} fall before expiry {s['expiry']} "
                        "(implied volatility usually collapses after earnings)")
        return None

    def size(self, prop, scale: float, pf, broker, as_of) -> tuple[float, str | None]:
        """Return (final_qty, block_reason). final_qty 0 means don't trade."""
        scale = min(max(scale, 0.0), 1.0)
        if prop.action == "SELL":  # exits always allowed; can't sell more than held
            held = pf.positions.get(prop.key)
            if not held:
                return 0, "position not held"
            return min(prop.qty * scale, held.qty), None

        eq = pf.equity()
        if scale <= 0:
            return 0, "rejected by reviewer"
        if prop.bucket != "core" and pf.trades_today >= self.r["max_daily_trades"]:
            return 0, f"daily trade limit ({self.r['max_daily_trades']}) reached"
        if pf.drawdown() > self.r["max_drawdown_halt"] and prop.bucket != "core":
            return 0, f"drawdown halt: account down more than {self.r['max_drawdown_halt']:.0%} from peak"
        halt = self.r.get("daily_loss_halt", 0.03)
        if halt and prop.bucket != "core" and self.day_loss(pf) > halt:
            return 0, f"daily loss circuit breaker: account down {self.day_loss(pf):.1%} today (limit {halt:.0%})"
        if prop.kind == "option":
            why = self.option_veto(prop, as_of)
            if why:
                return 0, why

        px = broker.quote_buy(prop.key, prop.kind, as_of)
        if not px:
            return 0, "no quote"
        mult = MULT if prop.kind == "option" else 1
        qty = prop.qty * scale
        available = pf.cash - eq * self.r["min_cash_pct"]
        fee = self.r["option_fee_per_contract"] if prop.kind == "option" else 0.0
        if prop.kind == "option":
            cap = eq * self.cfg["options"]["max_premium_pct"]
            qty = min(qty, cap // (px * mult + fee))
        qty = min(qty, max(available, 0) / (px * mult + fee))
        qty = broker.round_qty(qty, prop.kind)
        if qty <= 0:
            return 0, "insufficient cash / size below minimum after limits"
        return qty, None
