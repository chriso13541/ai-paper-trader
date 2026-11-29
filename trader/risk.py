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
