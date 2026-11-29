"""Portfolio state and brokers.

`Broker` is the interface the engine talks to. `PaperBroker` simulates fills
against MarketData. A future `WebullBroker` only has to implement the same
methods (see webull_broker.py).
"""
from __future__ import annotations

import logging
import math
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field

import pandas as pd

from .options import MULT, Contract

log = logging.getLogger(__name__)


@dataclass
class Position:
    key: str               # ticker, or option key "AMD 2026-01-16 150C"
    kind: str              # "equity" | "option"
    qty: float             # shares or contracts
    avg_cost: float        # per share / per contract-share (premium)
    bucket: str            # core | tactical | options
    opened: str
    high_water: float = 0.0
    last_price: float = 0.0

    @property
    def contract(self) -> Contract | None:
        return Contract.from_key(self.key) if self.kind == "option" else None

    @property
    def mult(self) -> int:
        return MULT if self.kind == "option" else 1

    @property
    def cost_basis(self) -> float:
        return self.qty * self.avg_cost * self.mult

    @property
    def value(self) -> float:
        return self.qty * self.last_price * self.mult

    @property
    def pnl_pct(self) -> float:
        return (self.last_price / self.avg_cost - 1) if self.avg_cost else 0.0


@dataclass
class Portfolio:
    cash: float
    positions: dict[str, Position] = field(default_factory=dict)
    peak_equity: float = 0.0          # legacy; drawdown now uses peak_twr
    trades_today: int = 0
    trade_day: str = ""
    # --- cash-flow aware accounting (so contributions don't count as gains) ---
    deposits: float = 0.0             # net money put in: starting cash + contributions
    twr: float = 1.0                  # time-weighted return index at the last snapshot (1.0 = start)
    last_eq: float = 0.0              # equity at the last snapshot
    flow_since_snap: float = 0.0      # deposits since the last snapshot
    peak_twr: float = 1.0
    bench_units: float = 0.0          # benchmark shares a buy-and-hold investor with the same deposits would own
    next_contrib: str = ""            # ISO date the next contribution is due
    pending_invest: bool = False      # new cash arrived: invest it into core at the next decision
    last_exit: dict = field(default_factory=dict)  # ticker -> date of its last tactical sale (re-entry cool-down)
    day_start_eq: float = 0.0         # equity at the first check of the day (daily loss circuit breaker)
    day_start_deposits: float = 0.0   # deposits at that moment, so a contribution doesn't look like a gain

    def equity(self) -> float:
        return self.cash + sum(p.value for p in self.positions.values())

    def twr_now(self) -> float:
        """Time-weighted return index right now (strips out deposits since the last snapshot)."""
        if not self.last_eq:
            return self.twr
        return self.twr * (self.equity() - self.flow_since_snap) / self.last_eq

    def drawdown(self) -> float:
        return max(0.0, 1 - self.twr_now() / self.peak_twr) if self.peak_twr else 0.0

    def bucket_value(self, bucket: str) -> float:
        return sum(p.value for p in self.positions.values() if p.bucket == bucket)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["positions"] = {k: asdict(v) for k, v in self.positions.items()}
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Portfolio":
        pos = {k: Position(**v) for k, v in d.get("positions", {}).items()}
        extra = {k: d[k] for k in ("deposits", "twr", "last_eq", "flow_since_snap", "peak_twr", "bench_units",
                                   "next_contrib", "pending_invest", "last_exit", "day_start_eq", "day_start_deposits") if k in d}
        return cls(cash=d["cash"], positions=pos, peak_equity=d.get("peak_equity", 0.0),
                   trades_today=d.get("trades_today", 0), trade_day=d.get("trade_day", ""), **extra)


@dataclass
class Fill:
    ts: str
    key: str
    kind: str
    side: str
    qty: float
    price: float
    fees: float
    bucket: str
    realized_pnl: float | None = None


class Broker(ABC):
    portfolio: Portfolio

    @abstractmethod
    def mark_to_market(self, as_of) -> float: ...

    @abstractmethod
    def quote_buy(self, key: str, kind: str, as_of) -> float | None:
        """Estimated per-unit price you'd pay right now."""

    @abstractmethod
    def buy(self, key: str, kind: str, qty: float, bucket: str, as_of) -> Fill | None: ...

    @abstractmethod
    def sell(self, key: str, qty: float, as_of) -> Fill | None: ...

    @abstractmethod
    def settle_expired(self, as_of) -> list[Fill]: ...


class PaperBroker(Broker):
    def __init__(self, portfolio: Portfolio, md, opts, risk_cfg: dict):
        self.portfolio, self.md, self.opts = portfolio, md, opts
        self.slip = risk_cfg["equity_slippage_bps"] / 1e4
        self.fee = risk_cfg["option_fee_per_contract"]
        self.fractional = risk_cfg.get("fractional_shares", True)

    # -- pricing ---------------------------------------------------------
    def _mark(self, p: Position, as_of) -> float:
        if p.kind == "equity":
            px = self.md.price(p.key, as_of)
        else:
            q = self.opts.quote(p.contract, as_of)
            px = q["mid"] if q else None
            if px is None:  # no quote: fall back to intrinsic
                spot = self.md.price(p.contract.underlying, as_of)
                px = p.contract.intrinsic(spot) if spot else p.last_price
        return px if px is not None else p.last_price

    def mark_to_market(self, as_of) -> float:
        for p in self.portfolio.positions.values():
            p.last_price = self._mark(p, as_of)
            p.high_water = max(p.high_water, p.last_price)
        eq = self.portfolio.equity()
        self.portfolio.peak_equity = max(self.portfolio.peak_equity, eq)
        self.portfolio.peak_twr = max(self.portfolio.peak_twr, self.portfolio.twr_now())
        return eq

    def quote_buy(self, key, kind, as_of):
        if kind == "equity":
            px = self.md.price(key, as_of)
            return px * (1 + self.slip) if px else None
        q = self.opts.quote(Contract.from_key(key), as_of)
        return q["ask"] if q else None

    def round_qty(self, qty: float, kind: str) -> float:
        if kind == "option" or not self.fractional:
            return float(math.floor(qty + 1e-9))
        return math.floor(qty * 1e4) / 1e4

    # -- orders ----------------------------------------------------------
    def buy(self, key, kind, qty, bucket, as_of):
        qty = self.round_qty(qty, kind)
        px = self.quote_buy(key, kind, as_of)
        if qty <= 0 or not px:
            return None
        mult = MULT if kind == "option" else 1
        fees = self.fee * qty if kind == "option" else 0.0
        cost = qty * px * mult + fees
        if cost > self.portfolio.cash + 1e-6:
            log.info("insufficient cash for %s (need %.2f, have %.2f)", key, cost, self.portfolio.cash)
            return None
        self.portfolio.cash -= cost
        ts = pd.Timestamp(as_of).date().isoformat()
        p = self.portfolio.positions.get(key)
        if p:
            total = p.qty + qty
            p.avg_cost = (p.avg_cost * p.qty + px * qty) / total
            p.qty = total
        else:
            self.portfolio.positions[key] = Position(key, kind, qty, px, bucket, ts, px, px)
        return Fill(ts, key, kind, "BUY", qty, px, fees, bucket)

    def sell(self, key, qty, as_of, price_override: float | None = None, side: str = "SELL"):
        p = self.portfolio.positions.get(key)
        if not p:
            return None
        qty = min(qty, p.qty)
        if p.kind == "option":
            qty = float(math.floor(qty + 1e-9))
        if qty <= 0:
            return None
        if price_override is not None:
            px = price_override
        elif p.kind == "equity":
            px = self.md.price(key, as_of) * (1 - self.slip)
        else:
            q = self.opts.quote(p.contract, as_of)
            px = q["bid"] if q else p.contract.intrinsic(self.md.price(p.contract.underlying, as_of))
        fees = self.fee * qty if p.kind == "option" and price_override is None else 0.0
        proceeds = qty * px * p.mult - fees
        realized = proceeds - qty * p.avg_cost * p.mult
        self.portfolio.cash += proceeds
        p.qty -= qty
        if p.qty <= 1e-9:
            del self.portfolio.positions[key]
        ts = pd.Timestamp(as_of).date().isoformat()
        return Fill(ts, key, p.kind, side, qty, px, fees, p.bucket, realized)

    def settle_expired(self, as_of):
        fills = []
        for key, p in list(self.portfolio.positions.items()):
            if p.kind == "option" and p.contract.dte(as_of) <= 0:
                spot = self.md.price(p.contract.underlying, as_of)
                intrinsic = p.contract.intrinsic(spot) if spot else 0.0
                f = self.sell(key, p.qty, as_of, price_override=intrinsic, side="EXPIRE")
                if f:
                    fills.append(f)
        return fills
