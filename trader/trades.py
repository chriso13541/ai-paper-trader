"""Trade-by-trade results and daily performance, built from a run's database.

trades (round trips): one row per position from first buy until it's fully sold (or still open):
  entry/exit dates and prices, holding period, P&L, exit rule, the AI's verdict at entry, what the
  underlying and the benchmark did over the same window, and the best/worst point during the hold.
fills: every individual order (that's the raw `trades` table).
daily_performance: one row per bot per day: value, money put in, gain, time-weighted return,
  drawdown, benchmark.
prices: the daily closes used, wide format (one column per symbol), to compare against.
"""
from __future__ import annotations

import datetime as dt
import json
import sqlite3


def _q(con, sql, args=()):
    try:
        cur = con.execute(sql, args)
    except sqlite3.OperationalError:
        return []
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def exit_rule(reason: str | None) -> str:
    r = reason or ""
    for prefix, label in (("Trailing stop", "trailing stop"), ("Trend break", "trend break"),
                          ("Take profit", "take profit"), ("Stop loss", "option stop loss"),
                          ("Close before expiry", "pre-expiry close"), ("Option expired", "expired"),
                          ("AI suggested", "AI early close"), ("Rebalance", "rebalance")):
        if r.startswith(prefix):
            return label
    return "other"


class Prices:
    def __init__(self, con):
        self.by_sym: dict[str, list[tuple[str, float]]] = {}
        for r in _q(con, "SELECT date, symbol, close FROM prices ORDER BY date"):
            self.by_sym.setdefault(r["symbol"], []).append((r["date"], r["close"]))

    def on(self, sym, day):
        """Close on that day, or the last close before it."""
        best = None
        for d, c in self.by_sym.get(sym, []):
            if d > day:
                break
            best = c
        return best

    def window(self, sym, d0, d1):
        return [c for d, c in self.by_sym.get(sym, []) if d0 <= d <= d1]

    def days(self, sym, d0, d1):
        return sum(1 for d, _ in self.by_sym.get(sym, []) if d0 < d <= d1)


def round_trips(con) -> list[dict]:
    fills = _q(con, "SELECT * FROM trades ORDER BY id")
    px = Prices(con)
    meta = {r["key"]: json.loads(r["value"]) for r in _q(con, "SELECT key, value FROM meta")}
    bench = (meta.get("config") or {}).get("benchmark", "SPY")
    end_day = None
    for r in _q(con, "SELECT MAX(date) d FROM equity"):
        end_day = (r["d"] or "")[:10] or None
    states = {r["bot"]: json.loads(r["json"]) for r in _q(con, "SELECT bot, json FROM state")}
    # the AI's verdict on each executed buy
    dec = {}
    for d in _q(con, "SELECT bot, date, key, verdict, confidence, reasoning FROM decisions "
                     "WHERE action='BUY' AND executed_qty > 0 ORDER BY id"):
        dec.setdefault((d["bot"], d["key"], d["date"]), d)

    open_ep: dict[tuple, dict] = {}
    out = []

    def close(ep, status):
        b, key = ep["bot"], ep["key"]
        und = key.split()[0]
        opt = ep["kind"] == "option"
        put = opt and key.endswith("P")
        mult = 100 if opt else 1
        d0 = ep["entry_date"][:10]
        row = {
            "bot": b, "instrument": key, "underlying": und, "kind": ep["kind"],
            "option_type": ("put" if put else "call") if opt else "", "sleeve": ep["bucket"], "status": status,
            "entry_date": ep["entry_date"], "exit_date": ep.get("exit_date") or "",
            "entry_reason": ep["entry_reason"], "exit_reason": ep.get("exit_reason") or "",
            "exit_rule": exit_rule(ep.get("exit_reason")) if status == "closed" else "",
            "buys": ep["buys"], "sells": ep["sells"],
            "qty_bought": round(ep["qty_bought"], 6), "qty_sold": round(ep["qty_sold"], 6),
            "avg_entry_price": round(ep["buy_notional"] / ep["qty_bought"], 4) if ep["qty_bought"] else None,
            "avg_exit_price": round(ep["sell_notional"] / ep["qty_sold"], 4) if ep["qty_sold"] else None,
            "multiplier": mult, "fees": round(ep["fees"], 2), "_fill_ids": ep["fill_ids"],
            "cost": round(ep["buy_notional"] * mult + ep["buy_fees"], 2),
            "proceeds": round(ep["sell_notional"] * mult - ep["sell_fees"], 2),
            "realized_pnl": round(ep["realized"], 2),
        }
        d1 = (ep.get("exit_date") or end_day or d0)[:10]
        if status == "open":
            pos = (states.get(b) or {}).get("positions", {}).get(key)
            if pos:
                unreal = pos["qty"] * (pos["last_price"] - pos["avg_cost"]) * mult
                row["last_price"] = round(pos["last_price"], 4)
                row["open_qty"] = round(pos["qty"], 6)
                row["market_value"] = round(pos["qty"] * pos["last_price"] * mult, 2)
                row["unrealized_pnl"] = round(unreal, 2)
                pnl = ep["realized"] + unreal
            else:
                pnl = ep["realized"]
        else:
            pnl = ep["realized"]
        row["total_pnl"] = round(pnl, 2)
        row["return_pct"] = round(pnl / row["cost"], 4) if row["cost"] else None
        row["win"] = (pnl > 0) if status == "closed" else ""
        try:
            row["holding_days"] = (dt.date.fromisoformat(d1) - dt.date.fromisoformat(d0)).days
        except ValueError:
            row["holding_days"] = None
        row["trading_days_held"] = px.days(und, d0, d1)
        # what the underlying and the benchmark did over the same window
        u0, u1 = px.on(und, d0), px.on(und, d1)
        b0, b1 = px.on(bench, d0), px.on(bench, d1)
        row["underlying_entry_close"] = u0
        row["underlying_exit_close"] = u1
        row["underlying_move_pct"] = round(u1 / u0 - 1, 4) if u0 and u1 else None
        row[f"{bench.lower()}_move_pct"] = round(b1 / b0 - 1, 4) if b0 and b1 else None
        if row["underlying_move_pct"] is not None and row[f"{bench.lower()}_move_pct"] is not None:
            sign = -1 if put else 1
            row["beat_benchmark"] = sign * row["underlying_move_pct"] > row[f"{bench.lower()}_move_pct"]
        w = px.window(und, d0, d1)
        if u0 and w:
            up, down = max(w) / u0 - 1, min(w) / u0 - 1
            # "best"/"worst" from the position's point of view (a put wants the stock to fall)
            row["best_point_pct"] = round(-down if put else up, 4) + 0.0     # + 0.0 turns -0.0 into 0.0
            row["worst_point_pct"] = round(-up if put else down, 4) + 0.0
        d = dec.get((b, key, ep["entry_date"]))
        row["ai_verdict_at_entry"] = d["verdict"] if d else ""
        row["ai_confidence_at_entry"] = d["confidence"] if d else ""
        row["ai_reasoning_at_entry"] = (d["reasoning"] or "") if d and d["verdict"] not in ("auto", "mandatory") else ""
        out.append(row)

    for f in fills:
        k = (f["bot"], f["key"])
        if f["side"] == "BUY":
            ep = open_ep.get(k)
            if ep is None:
                ep = open_ep[k] = {"bot": f["bot"], "key": f["key"], "kind": f["kind"], "bucket": f["bucket"],
                                   "entry_date": f["date"], "entry_reason": f["reason"] or "", "buys": 0, "sells": 0,
                                   "fill_ids": [],
                                   "qty_bought": 0.0, "qty_sold": 0.0, "qty_open": 0.0, "buy_notional": 0.0,
                                   "sell_notional": 0.0, "fees": 0.0, "buy_fees": 0.0, "sell_fees": 0.0, "realized": 0.0}
            ep["buys"] += 1
            ep["fill_ids"].append(f["id"])
            ep["qty_bought"] += f["qty"]
            ep["qty_open"] += f["qty"]
            ep["buy_notional"] += f["qty"] * f["price"]
            ep["fees"] += f["fees"] or 0
            ep["buy_fees"] += f["fees"] or 0
        else:
            ep = open_ep.get(k)
            if ep is None:
                continue
            ep["sells"] += 1
            ep["fill_ids"].append(f["id"])
            ep["qty_sold"] += f["qty"]
            ep["qty_open"] -= f["qty"]
            ep["sell_notional"] += f["qty"] * f["price"]
            ep["fees"] += f["fees"] or 0
            ep["sell_fees"] += f["fees"] or 0
            ep["realized"] += f["realized_pnl"] or 0
            ep["exit_date"], ep["exit_reason"] = f["date"], f["reason"]
            if ep["qty_open"] <= 1e-6:
                close(ep, "closed")
                del open_ep[k]
    for ep in open_ep.values():
        close(ep, "open")
    out.sort(key=lambda r: (r["entry_date"], r["bot"]))
    return out


def daily_performance(con) -> list[dict]:
    cash = {r["name"]: r["starting_cash"] for r in _q(con, "SELECT name, starting_cash FROM bots")}
    cols = {r["name"] for r in _q(con, "PRAGMA table_info(equity)")}
    extra = ", deposits, twr" if {"deposits", "twr"} <= cols else ""
    out = []
    for b, sc in cash.items():
        rows = _q(con, f"SELECT date, equity, cash, core, tactical, options, benchmark{extra} FROM equity "
                       "WHERE bot=? ORDER BY date", (b,))
        daily = list({r["date"][:10]: r for r in rows}.values())
        peak, prev, bidx, bprev = 0.0, None, 1.0, None
        for r in daily:
            dep = r.get("deposits") or sc
            twr = r.get("twr") or (r["equity"] / sc if sc else 1.0)
            peak = max(peak, twr)
            if bprev and r["benchmark"] is not None and bprev["benchmark"]:
                flow = dep - (bprev.get("deposits") or sc)
                bidx *= (r["benchmark"] - flow) / bprev["benchmark"]
            out.append({"date": r["date"][:10], "bot": b, "value": round(r["equity"], 2), "cash": round(r["cash"], 2),
                        "core": round(r["core"], 2), "tactical": round(r["tactical"], 2), "options": round(r["options"], 2),
                        "money_put_in": round(dep, 2), "gain_usd": round(r["equity"] - dep, 2),
                        "return_since_start": round(twr - 1, 5),
                        "day_return": round(twr / prev - 1, 5) if prev else None,
                        "drawdown": round(twr / peak - 1, 5) if peak else 0,
                        "benchmark_value": round(r["benchmark"], 2) if r["benchmark"] is not None else None,
                        "benchmark_return": round(bidx - 1, 5),
                        "excess_return": round((twr - 1) - (bidx - 1), 5)})
            prev, bprev = twr, {**r, "deposits": dep}
    out.sort(key=lambda r: (r["date"], r["bot"]))
    return out


def prices_wide(con) -> tuple[list[str], list[list]]:
    rows = _q(con, "SELECT date, symbol, close FROM prices ORDER BY date")
    syms = sorted({r["symbol"] for r in rows})
    by_d: dict[str, dict] = {}
    for r in rows:
        by_d.setdefault(r["date"], {})[r["symbol"]] = round(r["close"], 4)
    return ["date"] + syms, [[d] + [v.get(s) for s in syms] for d, v in by_d.items()]


def summarize(trips: list[dict]) -> list[dict]:
    """Closed-trade stats by bot and sleeve."""
    groups: dict[tuple, list] = {}
    for t in trips:
        if t["status"] == "closed":
            groups.setdefault((t["bot"], t["sleeve"]), []).append(t)
    out = []
    for (b, s), ts in sorted(groups.items()):
        wins = [t for t in ts if t["total_pnl"] > 0]
        beat = [t for t in ts if t.get("beat_benchmark") is True]
        hd = [t["holding_days"] for t in ts if t["holding_days"] is not None]
        rp = [t["return_pct"] for t in ts if t["return_pct"] is not None]
        out.append({"bot": b, "sleeve": s, "trades": len(ts), "win_rate": len(wins) / len(ts),
                    "total_pnl": sum(t["total_pnl"] for t in ts),
                    "avg_return_pct": sum(rp) / len(rp) if rp else None,
                    "avg_win": sum(t["total_pnl"] for t in wins) / len(wins) if wins else None,
                    "avg_loss": (sum(t["total_pnl"] for t in ts if t["total_pnl"] <= 0) / (len(ts) - len(wins)))
                    if len(ts) > len(wins) else None,
                    "avg_holding_days": sum(hd) / len(hd) if hd else None,
                    "beat_benchmark_rate": len(beat) / len(ts)})
    return out


def activity(con, checks: list[dict] | None = None) -> list[dict]:
    """Every account event (fills + contributions), newest first, with full context:
    which check it ran at, the AI's verdict/confidence, the research stance on that ticker at the
    time, cash and position after the event, and how the whole trade (round trip) turned out."""
    cash0 = {r["name"]: r["starting_cash"] for r in _q(con, "SELECT name, starting_cash FROM bots")}
    fills = _q(con, "SELECT * FROM trades ORDER BY id")
    flows = _q(con, "SELECT * FROM cashflows ORDER BY id")
    # decisions for executed orders: confidence + signals
    dec = {}
    for d in _q(con, "SELECT bot, date, key, action, verdict, confidence, reasoning, signals, notional "
                     "FROM decisions WHERE executed_qty > 0 ORDER BY id"):
        dec.setdefault((d["bot"], d["date"], d["key"], d["action"]), d)
    # research opinions by ticker, oldest first
    ops: dict[str, list] = {}
    for o in _q(con, "SELECT date, ticker, stance, conviction, summary FROM opinions WHERE ticker != '_MARKET' ORDER BY id"):
        ops.setdefault(o["ticker"], []).append(o)
    trips = {}
    for t in round_trips(con):
        for fid in t.get("_fill_ids", []):
            trips[fid] = {k: t.get(k) for k in ("status", "entry_date", "exit_date", "total_pnl", "return_pct",
                                                 "holding_days", "exit_rule")}

    def check_name(ts: str) -> str:
        if len(ts) <= 10:
            return "daily (backtest)"
        hm = ts[11:16]
        if hm == "previ":
            return "preview"
        for c in checks or []:
            h1, m1 = map(int, c["time"].split(":"))
            h2, m2 = map(int, hm.split(":"))
            if abs((h1 * 60 + m1) - (h2 * 60 + m2)) <= 45:
                return c["label"].split(":")[0]
        return f"check at {hm}"

    events = [("fill", f["date"], f["id"], f) for f in fills] + [("flow", c["date"], c["id"], c) for c in flows]
    # chronological; at the same timestamp, a contribution lands before that check's trades
    events.sort(key=lambda e: (e[1], 0 if e[0] == "flow" else 1, e[2]))
    cash = dict(cash0)
    pos: dict[tuple, float] = {}
    out = []
    for kind, ts, _, e in events:
        b = e["bot"]
        if kind == "flow":
            cash[b] = cash.get(b, 0) + e["amount"]
            out.append({"id": f"c{e['id']}", "type": "DEPOSIT", "bot": b, "date": ts, "check": check_name(ts),
                        "key": "Contribution", "amount": round(e["amount"], 2), "note": e.get("note"),
                        "cash_after": round(cash[b], 2)})
            continue
        mult = 100 if e["kind"] == "option" else 1
        gross = e["qty"] * e["price"] * mult
        fees = e["fees"] or 0
        buy = e["side"] == "BUY"
        amt = -(gross + fees) if buy else gross - fees
        cash[b] = cash.get(b, 0) + amt
        pk = (b, e["key"])
        pos[pk] = pos.get(pk, 0) + (e["qty"] if buy else -e["qty"])
        und = e["key"].split()[0]
        op = None
        for o in reversed(ops.get(und, [])):
            if o["date"] <= ts:
                op = o
                break
        d = dec.get((b, ts, e["key"], "BUY" if buy else "SELL"))
        sig = {}
        if d and d.get("signals"):
            try:
                sig = {k: v for k, v in json.loads(d["signals"]).items()
                       if k in ("price", "ret_1d", "ret_1m", "ret_3m", "rsi14", "sma50", "sma200", "dte", "pnl_pct", "drift")}
            except ValueError:
                pass
        out.append({
            "id": e["id"], "type": e["side"], "bot": b, "date": ts, "check": check_name(ts),
            "key": e["key"], "underlying": und, "kind": e["kind"], "bucket": e["bucket"],
            "qty": e["qty"], "price": e["price"], "multiplier": mult, "gross": round(gross, 2), "fees": round(fees, 2),
            "amount": round(amt, 2), "realized_pnl": e["realized_pnl"], "reason": e["reason"],
            "mandatory": bool(e["mandatory"]), "ai_verdict": (d or {}).get("verdict") or e.get("ai_verdict"),
            "ai_confidence": (d or {}).get("confidence"), "ai_reasoning": e.get("ai_reasoning"),
            "signals": sig, "cash_after": round(cash[b], 2), "position_after": round(max(pos[pk], 0), 6),
            "opinion": {k: op[k] for k in ("date", "stance", "conviction", "summary")} if op else None,
            "trip": trips.get(e["id"]),
        })
    out.reverse()
    return out
