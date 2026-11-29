"""Option contracts and pricing.

Backtests: yfinance has no historical option prices, so we price contracts
with Black-Scholes using recent realized volatility plus a premium, and charge
a bid/ask spread. That's an approximation - treat options backtest results as
rough, and trust the live paper results more.

Live: real chains from yfinance (bid/ask, falling back to Black-Scholes on the
chain's implied vol when quotes are empty, e.g. outside market hours).
"""
from __future__ import annotations

import datetime as dt
import logging
import math
from dataclasses import dataclass

import numpy as np
import pandas as pd

log = logging.getLogger(__name__)
MULT = 100


@dataclass(frozen=True)
class Contract:
    underlying: str
    expiry: dt.date
    strike: float
    right: str  # "C" or "P"

    @property
    def key(self) -> str:
        return f"{self.underlying} {self.expiry.isoformat()} {self.strike:g}{self.right}"

    @classmethod
    def from_key(cls, key: str) -> "Contract":
        u, e, sr = key.split()
        return cls(u, dt.date.fromisoformat(e), float(sr[:-1]), sr[-1])

    def dte(self, as_of) -> int:
        return (self.expiry - pd.Timestamp(as_of).date()).days

    def intrinsic(self, spot: float) -> float:
        return max(spot - self.strike, 0.0) if self.right == "C" else max(self.strike - spot, 0.0)


def _ncdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def black_scholes(spot, strike, t_years, vol, r, right) -> float:
    if t_years <= 0 or vol <= 0:
        return max(spot - strike, 0.0) if right == "C" else max(strike - spot, 0.0)
    d1 = (math.log(spot / strike) + (r + 0.5 * vol * vol) * t_years) / (vol * math.sqrt(t_years))
    d2 = d1 - vol * math.sqrt(t_years)
    if right == "C":
        return spot * _ncdf(d1) - strike * math.exp(-r * t_years) * _ncdf(d2)
    return strike * math.exp(-r * t_years) * _ncdf(-d2) - spot * _ncdf(-d1)


def realized_vol(closes: pd.Series, n: int = 20) -> float:
    rets = np.log(closes).diff().dropna().iloc[-n:]
    if len(rets) < 5:
        return 0.35
    return float(rets.std() * math.sqrt(252))


def strike_step(spot: float) -> float:
    if spot < 25:
        return 0.5
    if spot < 100:
        return 1.0
    if spot < 250:
        return 2.5
    return 5.0


def monthly_expiries(as_of, months: int = 4) -> list[dt.date]:
    """Third Friday of the next few months."""
    d = pd.Timestamp(as_of)
    out = []
    for i in range(months + 1):
        first = (d + pd.DateOffset(months=i)).replace(day=1)
        fridays = pd.date_range(first, first + pd.offsets.MonthEnd(0), freq="W-FRI")
        third = fridays[2].date()
        if third > d.date():
            out.append(third)
    return out


class BacktestOptions:
    """Synthetic option market built from underlying prices."""

    def __init__(self, md, r: float = 0.04, spread_pct: float = 0.04, vol_premium: float = 1.15):
        self.md, self.r, self.spread, self.vp = md, r, spread_pct, vol_premium

    def expiries(self, underlying, as_of):
        return monthly_expiries(as_of)

    def _vol(self, underlying, as_of):
        return max(0.15, realized_vol(self.md.history(underlying, as_of, 60)) * self.vp)

    def quote(self, c: Contract, as_of):
        spot = self.md.price(c.underlying, as_of)
        if spot is None:
            return None
        t = max(c.dte(as_of), 0) / 365.0
        mid = black_scholes(spot, c.strike, t, self._vol(c.underlying, as_of), self.r, c.right)
        half = max(mid * self.spread / 2, 0.01)
        return {"bid": max(mid - half, 0.0), "ask": mid + half, "mid": mid}

    def chain(self, underlying, expiry, right, as_of):
        spot = self.md.price(underlying, as_of)
        step = strike_step(spot)
        atm = round(spot / step) * step
        strikes = [atm + i * step for i in range(-15, 16) if atm + i * step > 0]
        rows = []
        for k in strikes:
            q = self.quote(Contract(underlying, expiry, k, right), as_of)
            rows.append({"strike": k, **q})
        return rows


class LiveOptions:
    """Real chains from yfinance. Cached per run."""

    def __init__(self, md, r: float = 0.04):
        self.md, self.r = md, r
        self._chains: dict = {}
        self._exp: dict = {}

    def expiries(self, underlying, as_of):
        if underlying not in self._exp:
            import yfinance as yf
            try:
                self._exp[underlying] = [dt.date.fromisoformat(e) for e in yf.Ticker(underlying).options]
            except Exception as e:
                log.warning("no option expiries for %s: %s", underlying, e)
                self._exp[underlying] = []
        return self._exp[underlying]

    def _df(self, underlying, expiry, right):
        k = (underlying, expiry, right)
        if k not in self._chains:
            import yfinance as yf
            try:
                ch = yf.Ticker(underlying).option_chain(expiry.isoformat())
                self._chains[k] = ch.calls if right == "C" else ch.puts
            except Exception as e:
                log.warning("chain fetch failed %s %s: %s", underlying, expiry, e)
                self._chains[k] = pd.DataFrame()
        return self._chains[k]

    @staticmethod
    def _liq(row) -> dict:
        def num(k):
            try:
                v = float(row.get(k))
                return None if v != v else v      # NaN -> None
            except (TypeError, ValueError):
                return None
        return {"oi": num("openInterest"), "volume": num("volume")}

    def _row_quote(self, row, c: Contract, as_of):
        bid, ask, last = float(row.get("bid") or 0), float(row.get("ask") or 0), float(row.get("lastPrice") or 0)
        if bid > 0 and ask > 0:
            mid = (bid + ask) / 2
            return {"bid": bid, "ask": ask, "mid": mid, "spread_pct": (ask - bid) / mid, "real_quote": True, **self._liq(row)}
        iv = float(row.get("impliedVolatility") or 0)
        spot = self.md.price(c.underlying, as_of)
        if iv > 0.01 and spot:
            mid = black_scholes(spot, c.strike, max(c.dte(as_of), 0) / 365, iv, self.r, c.right)
        else:
            mid = last
        if mid <= 0:
            return None
        # no live bid/ask (market closed or no quotes): estimated price, no real spread to judge
        return {"bid": mid * 0.97, "ask": mid * 1.03, "mid": mid, "spread_pct": None, "real_quote": False, **self._liq(row)}

    def quote(self, c: Contract, as_of):
        if c.dte(as_of) < 0:
            return None
        df = self._df(c.underlying, c.expiry, c.right)
        if df.empty:
            return None
        hit = df[np.isclose(df["strike"], c.strike)]
        if hit.empty:
            return None
        return self._row_quote(hit.iloc[0], c, as_of)

    def chain(self, underlying, expiry, right, as_of):
        df = self._df(underlying, expiry, right)
        rows = []
        for _, row in df.iterrows():
            c = Contract(underlying, expiry, float(row["strike"]), right)
            q = self._row_quote(row, c, as_of)
            if q:
                rows.append({"strike": c.strike, **q})
        return rows
