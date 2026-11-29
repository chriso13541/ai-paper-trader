"""Placeholder for the future Webull integration. NOT wired in, and it places no orders.

Plan for when the paper results earn it:
  1. Start with Webull's own *paper* account through the MCP server, not real money.
  2. Implement the methods below by calling the MCP tools (account balance,
     positions, quotes, place/cancel order). Keep PaperBroker's semantics:
     quote_buy returns the ask, buy/sell return a Fill, settle_expired is a no-op
     (the broker handles expiry).
  3. Keep RiskManager in front of it. Add a hard daily $ cap and a kill switch
     file (e.g. if runs/STOP exists, refuse every order).
  4. Run it alongside the paper bots for a few weeks and compare fills.
"""
from __future__ import annotations

from .broker import Broker


class WebullBroker(Broker):
    def __init__(self, *_, **__):
        raise NotImplementedError(
            "Webull integration isn't built yet. Paper-trade with PaperBroker first; "
            "see the docstring in trader/webull_broker.py for the plan.")

    def mark_to_market(self, as_of): ...
    def quote_buy(self, key, kind, as_of): ...
    def buy(self, key, kind, qty, bucket, as_of): ...
    def sell(self, key, qty, as_of): ...
    def settle_expired(self, as_of): ...
