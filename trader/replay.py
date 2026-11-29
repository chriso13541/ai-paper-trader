"""Replay a run's saved AI trade reviews through another model.

Every review in a run with ai.log_prompts on stores the exact prompt that was sent. Replaying
sends those same prompts (same system prompt, same data, same temperature/seed) to a different
model, so two models are compared on identical inputs - no market data, no strategy, no luck
about which trades came up.

Output: a CSV with one row per proposal (original verdict vs replay verdict, and how the trade
actually did over the next 20 trading days), plus a printed summary.
"""
from __future__ import annotations

import csv
import json
import sqlite3
import time

from .config import RUNS_DIR
from . import compute
from .llm import RESPONSE_SCHEMA


def _verdicts(raw) -> dict[str, dict]:
    try:
        d = json.loads(raw) if isinstance(raw, str) else (raw or {})
    except Exception:
        return {}
    out = {}
    for x in d.get("decisions", []) if isinstance(d, dict) else []:
        try:
            out[str(int(x["id"]))] = {"verdict": x.get("verdict", "reject"),
                                      "confidence": float(x.get("confidence") or 0),
                                      "reasoning": str(x.get("reasoning", ""))}
        except Exception:
            continue
    return out


def _good(verdict: str, fwd: float | None) -> bool | None:
    """Was the verdict right in hindsight? fwd is already signed in the trade's favour
    (a put gains when the stock falls). approve/reduce is right if the trade went its way over
    the next 20 trading days; reject is right if it didn't."""
    if fwd is None:
        return None
    worked = fwd > 0
    return worked if verdict in ("approve", "reduce") else not worked


def replay(cfg: dict, run: str, model: str, bot: str | None = None, limit: int | None = None,
           out_path=None, server: str | None = None) -> dict:
    db = RUNS_DIR / f"{run}.db"
    if not db.exists():
        raise SystemExit(f"no run named '{run}'")
    con = sqlite3.connect(db, timeout=15)
    con.execute("PRAGMA query_only=1")
    try:
        q = "SELECT id, bot, date, model, prompt, raw FROM reviews WHERE prompt IS NOT NULL"
        args: list = []
        if bot:
            q += " AND bot=?"
            args.append(bot)
        rows = con.execute(q + " ORDER BY id", args).fetchall()
    except sqlite3.OperationalError:
        rows = []
    if limit:
        rows = rows[:limit]
    if not rows:
        raise SystemExit(f"'{run}' has no saved prompts. Runs made before prompt logging (or with "
                         "ai.log_prompts: false) can't be replayed - run a new backtest first.")

    # how each proposal actually turned out (scored after the run)
    outcome = {}
    for b, d, k, fwd in con.execute(
            "SELECT bot, date, key, fwd_ret_20d FROM decisions WHERE mandatory=0"):
        outcome[(b, d, k)] = fwd

    out_path = out_path or (RUNS_DIR / "exports" / f"replay_{run}_{model.replace(':', '-').replace('/', '-')}.csv")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    orig_model = rows[0][3]
    print(f"Replaying {len(rows)} reviews from {run} (originally {orig_model}) with {model} "
          f"on compute server {compute.get(server).name}", flush=True)

    table, t0, errors = [], time.time(), 0
    for n, (rid, b, date, m0, prompt, raw) in enumerate(rows, 1):
        p = json.loads(prompt)
        body = {"model": model, "stream": False, "format": RESPONSE_SCHEMA, "think": p.get("think", False),
                "options": p.get("options", {"temperature": 0}),
                "messages": [{"role": "system", "content": p["system"]}, {"role": "user", "content": p["user"]}]}
        t1 = time.time()
        try:
            new = _verdicts(compute.chat(body, cfg["ai"].get("timeout_s", 180), cfg["ai"].get("deadline_s", 600),
                                         server=server).get("content", ""))
        except Exception as e:
            errors += 1
            print(f"  review {rid} ({date}): {type(e).__name__}: {e}", flush=True)
            new = {}
        old = _verdicts(raw)
        for pid, key in (p.get("proposal_keys") or {}).items():
            o = old.get(pid, {"verdict": "reject", "confidence": 0, "reasoning": "(no decision)"})
            r = new.get(pid, {"verdict": "reject", "confidence": 0, "reasoning": "(no decision - fail safe)"})
            fwd = outcome.get((b, date, key))
            table.append({"bot": b, "date": date, "instrument": key,
                          "original_model": m0, "original_verdict": o["verdict"],
                          "original_confidence": o["confidence"],
                          "replay_model": model, "replay_verdict": r["verdict"],
                          "replay_confidence": r["confidence"],
                          "agree": o["verdict"] == r["verdict"],
                          "fwd_ret_20d_in_trade_direction": fwd,
                          "original_right": _good(o["verdict"], fwd),
                          "replay_right": _good(r["verdict"], fwd),
                          "original_reasoning": o["reasoning"], "replay_reasoning": r["reasoning"]})
        if n % 5 == 0 or n == len(rows):
            print(f"  {n}/{len(rows)} reviews  ({time.time() - t0:.0f}s, last {time.time() - t1:.0f}s)", flush=True)

    with open(out_path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(table[0]) if table else ["bot"])
        w.writeheader()
        w.writerows(table)

    def tally(col):
        c = {}
        for r in table:
            c[r[col]] = c.get(r[col], 0) + 1
        return c

    def hit(col):
        s = [r[col] for r in table if r[col] is not None]
        return (sum(s) / len(s)) if s else None

    res = {"run": run, "reviews": len(rows), "proposals": len(table), "errors": errors,
           "original_model": orig_model, "replay_model": model,
           "original_verdicts": tally("original_verdict"), "replay_verdicts": tally("replay_verdict"),
           "agreement": (sum(r["agree"] for r in table) / len(table)) if table else None,
           "original_hit_rate": hit("original_right"), "replay_hit_rate": hit("replay_right"),
           "csv": str(out_path)}
    print("\nResults")
    print(f"  {orig_model:>22}: {res['original_verdicts']}")
    print(f"  {model:>22}: {res['replay_verdicts']}")
    if res["agreement"] is not None:
        print(f"  Same verdict on {res['agreement']:.0%} of {len(table)} proposals")
    for lab, k in ((orig_model, "original_hit_rate"), (model, "replay_hit_rate")):
        if res[k] is not None:
            print(f"  {lab:>22}: verdict right {res[k]:.0%} of the time (20 trading days later)")
    print(f"  CSV: {out_path}")
    return res
