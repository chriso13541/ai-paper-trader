"""Forward tests: live-data accounts with their own balances and end date."""
from __future__ import annotations

import datetime as dt
from pathlib import Path

from ..config import RUNS_DIR
from ..db import DB
from .common import check_model, ET, parse_cash, parse_contrib


# ---------------------------------------------------------------------------
# forward tests: extra named runs on live data, each with its own balances and end date
FWD_RE = r"^[A-Za-z0-9_\-]{1,40}$"


def fwd_path(name: str) -> Path:
    return RUNS_DIR / f"fwd_{name}.db"


def create_forward(cfg, name: str, end: dt.date, cash_map: dict, contrib_map: dict,
                   bots: list[str] | None = None, model: str | None = None) -> Path:
    check_model(cfg, model)
    import re
    if not re.match(FWD_RE, name):
        raise SystemExit("forward test name: letters, numbers, - and _ only (max 40)")
    today = dt.datetime.now(ET).date()
    if end < today:
        raise SystemExit("end date is in the past")
    path = fwd_path(name)
    if path.exists():
        raise SystemExit(f"a forward test named '{name}' already exists")
    names = [b["name"] for b in cfg["bots"]]
    bots = bots or names
    if set(bots) - set(names):
        raise SystemExit(f"unknown bots: {set(bots) - set(names)}")
    db = DB(path)
    for k, v in {"mode": "forward", "name": name, "end_date": end.isoformat(), "created": today.isoformat(),
                 "status": "active", "bots": bots, "contributions": contrib_map, "config": cfg,
                 "model": model}.items():
        db.set_meta(k, v)
    for b in cfg["bots"]:
        if b["name"] in bots:
            db.add_bot(b["name"], b["use_ai"], cash_map[b["name"]],
                       (b.get("model") or model or cfg["ai"]["model"]) if b["use_ai"] else None)
    db.commit()
    return path


def list_forwards() -> list[dict]:
    out = []
    for p in sorted(RUNS_DIR.glob("fwd_*.db")):
        db = DB(p)
        out.append({"name": db.get_meta("name") or p.stem[4:], "run": p.stem, "status": db.get_meta("status"),
                    "end_date": db.get_meta("end_date"), "created": db.get_meta("created"),
                    "start": db.get_meta("start"), "bots": db.get_meta("bots"),
                    "contributions": db.get_meta("contributions")})
        db.con.close()
    return out


def active_forwards(today: dt.date):
    """Forward tests that should trade today; ones past their end date are marked finished."""
    for p in sorted(RUNS_DIR.glob("fwd_*.db")):
        db = DB(p)
        name = db.get_meta("name") or p.stem[4:]
        if db.get_meta("status") != "active":
            continue
        end = dt.date.fromisoformat(db.get_meta("end_date"))
        if today > end:
            db.set_meta("status", "finished")
            db.set_meta("finished_on", end.isoformat())
            db.commit()
            print(f"  -- Forward test '{name}' finished on {end} (results kept)")
            continue
        yield name, db


def stop_forward(name: str) -> None:
    p = fwd_path(name)
    if not p.exists():
        raise SystemExit(f"no forward test named '{name}'")
    db = DB(p)
    today = dt.datetime.now(ET).date().isoformat()
    db.set_meta("status", "finished")
    db.set_meta("finished_on", today)
    if (db.get_meta("end_date") or today) > today:
        db.set_meta("end_date", today)
    db.commit()


def cmd_forward(cfg, args):
    if args.action == "start":
        if not args.name or not args.end:
            raise SystemExit("usage: trader forward start NAME --end YYYY-MM-DD [--cash ..] [--contribute ..] [--bots ai,rules]")
        bots = [b.strip() for b in args.bots.split(",")] if args.bots else None
        path = create_forward(cfg, args.name, dt.date.fromisoformat(args.end), parse_cash(args.cash, cfg),
                              parse_contrib(args.contribute, cfg, args.contribute_frequency, args.contribute_day), bots,
                              model=args.model)
        print(f"Forward test '{args.name}' created ({path.name}). It trades at every live check through {args.end}.")
    elif args.action == "stop":
        stop_forward(args.name)
        print(f"Forward test '{args.name}' stopped. Its results stay in the dashboard.")
    else:
        fw = list_forwards()
        if not fw:
            print("No forward tests. Start one: python -m trader forward start NAME --end 2026-12-31 --cash 5000")
        for f in fw:
            print(f"{f['name']:<20} {f['status']:<9} {f.get('start') or 'not started':<12} -> {f['end_date']}  bots: {', '.join(f['bots'] or [])}")
