"""The schedule: when the bot does what, on which days.

Defaults come from config.yaml (live.checks, research.full_checks, research.premarket, screener day/time,
live.window_minutes). Edits made in the dashboard (Tools -> Schedule) are saved in runs/settings.json
under "schedule" and applied on top by load_config(), so the scheduler, the live checks and the dashboard
always agree. "Reset" removes the edits and config.yaml applies again.

day_plan() turns that into one day's actual events, using the NYSE calendar: nothing on holidays, and on
1:00 PM early-close days the pre-close check moves to 10 minutes before the close and any check after it
is skipped.
"""
from __future__ import annotations

import copy
import datetime as dt
import json
import re

from . import market_calendar
from .config import RUNS_DIR

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
DAY_NAMES = {"mon": "Monday", "tue": "Tuesday", "wed": "Wednesday", "thu": "Thursday", "fri": "Friday",
             "sat": "Saturday", "sun": "Sunday"}
OPEN, CLOSE = dt.time(9, 30), dt.time(16, 0)
MIN_GAP_MIN = 30          # a check (research + reviews + plans) can take most of half an hour
CLOSE_LEAD_MIN = 10       # on early-close days the pre-close check runs this long before the close
_HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def _t(s: str) -> dt.time:
    hh, mm = (int(x) for x in str(s).split(":"))
    return dt.time(hh, mm)


def _settings_override() -> dict | None:
    try:
        return (json.loads((RUNS_DIR / "settings.json").read_text()).get("schedule")) or None
    except (OSError, ValueError):
        return None


# =========================================================================== what's configured
def from_config(cfg: dict) -> dict:
    """The schedule as one editable object (what the dashboard shows and saves)."""
    r = cfg.get("research") or {}
    full = set(r.get("full_checks") or ["10:00"])
    pm = r.get("premarket") or {}
    sc = cfg.get("screener") or {}
    return {
        "checks": [{"time": c["time"], "label": str(c.get("label", "")).split(":")[0].strip() or f"{c['time']} check",
                    "close": bool(c.get("close")), "deep": c["time"] in full}
                   for c in sorted(cfg["live"]["checks"], key=lambda c: c["time"])],
        "premarket": {"enabled": pm.get("enabled", True) is not False, "time": str(pm.get("time", "09:00"))},
        "screen": {"enabled": sc.get("enabled", True) is not False, "day": str(sc.get("day", "sun"))[:3].lower(),
                   "time": str(sc.get("time", "18:00"))},
        "window_minutes": int(cfg["live"].get("window_minutes", 45)),
    }


def apply(cfg: dict, sched: dict) -> dict:
    """cfg with this schedule written into the places the rest of the code reads."""
    out = copy.deepcopy(cfg)
    if sched.get("checks"):
        old = {c["time"]: c for c in cfg["live"]["checks"]}
        out["live"]["checks"] = []
        for c in sorted(sched["checks"], key=lambda c: c["time"]):
            # keep a config.yaml description when the time didn't change ("label: details")
            lab = c["label"]
            if c["time"] in old and str(old[c["time"]].get("label", "")).split(":")[0].strip() == lab:
                lab = old[c["time"]]["label"]
            out["live"]["checks"].append({"time": c["time"], "label": lab, **({"close": True} if c.get("close") else {})})
        out.setdefault("research", {})["full_checks"] = [c["time"] for c in sched["checks"] if c.get("deep")]
    if sched.get("premarket"):
        out.setdefault("research", {}).setdefault("premarket", {}).update(sched["premarket"])
    if sched.get("screen"):
        out.setdefault("screener", {}).update(sched["screen"])
    if sched.get("window_minutes"):
        out["live"]["window_minutes"] = int(sched["window_minutes"])
    return out


def effective(cfg: dict) -> dict:
    """config.yaml's schedule with the dashboard's edits on top (called by load_config)."""
    ov = _settings_override()
    if not ov:
        return cfg
    try:
        clean, errors = validate(ov)
        return apply(cfg, clean) if not errors else cfg
    except Exception:
        return cfg            # a broken override must never stop the bot from loading


# =========================================================================== validation
def validate(s: dict) -> tuple[dict, list[str]]:
    """Check a schedule from the dashboard. Returns (cleaned schedule, list of problems in plain words)."""
    errs = []
    checks = []
    for i, c in enumerate(s.get("checks") or []):
        t = str(c.get("time", "")).strip()
        if not _HHMM.match(t):
            errs.append(f"Check {i + 1}: '{t}' isn't a time like 10:00.")
            continue
        tt = _t(t)
        if not (OPEN < tt < CLOSE):
            errs.append(f"{t}: trading checks must be while the market is open (after 9:30, before 4:00 PM ET).")
            continue
        label = re.sub(r"\s+", " ", str(c.get("label") or "").replace(":", " ")).strip()[:40] or f"{t} check"
        checks.append({"time": t, "label": label, "close": bool(c.get("close")), "deep": bool(c.get("deep"))})
    checks.sort(key=lambda c: c["time"])
    if not checks and not errs:
        errs.append("Keep at least one trading check: it's when the bots buy, sell and run their stops.")
    if len(checks) > 8:
        errs.append("At most 8 trading checks a day.")
    times = [c["time"] for c in checks]
    for a, b in zip(times, times[1:]):
        gap = (dt.datetime.combine(dt.date.today(), _t(b)) - dt.datetime.combine(dt.date.today(), _t(a))).seconds / 60
        if gap == 0:
            errs.append(f"Two checks at {a}.")
        elif gap < MIN_GAP_MIN:
            errs.append(f"{a} and {b} are only {gap:.0f} min apart: keep at least {MIN_GAP_MIN} min between checks "
                        "(a check with research and AI reviews can take most of that).")
    if checks:
        closes = [c for c in checks if c["close"]]
        if not closes:
            checks[-1]["close"] = True     # the last check of the day is the pre-close check by default
        elif len(closes) > 1:
            errs.append("Only one check can be the pre-close check.")
        elif closes[0] is not checks[-1]:
            errs.append(f"The pre-close check ({closes[0]['time']}) must be the last check of the day: it's where "
                        "end-of-day exits (price below its 50-day average) run.")
        elif _t(closes[0]["time"]) < dt.time(15, 0):
            errs.append(f"The pre-close check at {closes[0]['time']} is early: set it after 3:00 PM so it sees close-to-final prices.")
    pm = dict(s.get("premarket") or {})
    pm = {"enabled": bool(pm.get("enabled", True)), "time": str(pm.get("time", "09:00")).strip()}
    if not _HHMM.match(pm["time"]):
        errs.append(f"Pre-market time '{pm['time']}' isn't a time like 09:00.")
    elif not (dt.time(4, 0) <= _t(pm["time"]) <= dt.time(9, 20)):
        errs.append("Pre-market research must run between 4:00 and 9:20 AM ET (pre-market trading starts at 4:00, "
                    "and it needs a few minutes to finish before the open).")
    sc = dict(s.get("screen") or {})
    sc = {"enabled": bool(sc.get("enabled", True)), "day": str(sc.get("day", "sun"))[:3].lower(),
          "time": str(sc.get("time", "18:00")).strip()}
    if sc["day"] not in DAYS:
        errs.append(f"Screen day '{sc['day']}' isn't a day of the week.")
    if not _HHMM.match(sc["time"]):
        errs.append(f"Screen time '{sc['time']}' isn't a time like 18:00.")
    try:
        win = int(s.get("window_minutes", 45))
    except (TypeError, ValueError):
        win, _ = 45, errs.append("The catch-up window must be a number of minutes.")
    if not 5 <= win <= 120:
        errs.append("The catch-up window must be between 5 and 120 minutes.")
    return {"checks": checks, "premarket": pm, "screen": sc, "window_minutes": win}, errs


# =========================================================================== what actually happens on a day
def day_plan(cfg: dict, day: dt.date) -> dict:
    """The events of one day: {"trading_day", "holiday", "early_close", "checks": [...], "premarket", "screen"}.
    Checks carry "t" (a time) and "moved_from" when an early close moved them."""
    sched = from_config(cfg)
    trading = market_calendar.is_trading_day(day)
    out = {"date": day.isoformat(), "trading_day": trading, "holiday": market_calendar.holiday_name(day),
           "early_close": None, "checks": [], "premarket": None, "screen": None}
    if trading:
        ec = market_calendar.early_close(day)
        cut = ec or CLOSE
        if ec:
            out["early_close"] = ec.strftime("%H:%M")
        lead = (dt.datetime.combine(day, cut) - dt.timedelta(minutes=CLOSE_LEAD_MIN)).time()
        for c in cfg["live"]["checks"]:
            t = _t(c["time"])
            if ec and c.get("close"):
                out["checks"].append({**c, "t": min(t, lead), **({"moved_from": c["time"], "time": lead.strftime("%H:%M")}
                                                                if t > lead else {})})
            elif t < lead or not ec:
                out["checks"].append({**c, "t": t})
            # else: an ordinary check after an early close: skipped
        out["checks"].sort(key=lambda c: c["t"])
        if sched["premarket"]["enabled"] and (cfg.get("research") or {}).get("enabled"):
            out["premarket"] = {"time": sched["premarket"]["time"], "t": _t(sched["premarket"]["time"])}
    if sched["screen"]["enabled"] and DAYS[day.weekday()] == sched["screen"]["day"]:
        out["screen"] = {"time": sched["screen"]["time"], "t": _t(sched["screen"]["time"])}
    return out


def upcoming(cfg: dict, now: dt.datetime, n: int = 8) -> list[dict]:
    """The next n events after `now` (ET), each {"at", "kind", "label", "note"}, plus notes about the days
    they fall on (holiday, early close)."""
    ev = []
    for add in range(0, 10):
        day = now.date() + dt.timedelta(days=add)
        p = day_plan(cfg, day)
        if p["premarket"]:
            ev.append((p["premarket"]["t"], day, "premarket", "Pre-market research", "no trades: gaps, futures, news"))
        for c in p["checks"]:
            note = "deep research" if c["time"] in ((cfg.get("research") or {}).get("full_checks") or []) else ""
            if c.get("close"):
                note = (note + ", " if note else "") + "end-of-day exits"
            if c.get("moved_from"):
                note = (note + ", " if note else "") + f"moved from {c['moved_from']}: market closes at {p['early_close']}"
            ev.append((c["t"], day, "check", str(c.get("label", "")).split(":")[0].strip() or "check", note))
        if p["screen"]:
            ev.append((p["screen"]["t"], day, "screen", "Weekly watchlist screen", ""))
    out = []
    for t, day, kind, label, note in sorted(ev, key=lambda e: (e[1], e[0])):
        at = dt.datetime.combine(day, t, tzinfo=now.tzinfo)
        if at > now:
            out.append({"at": at.isoformat(), "kind": kind, "label": label, "note": note})
        if len(out) >= n:
            break
    return out


def calendar_notes(now: dt.date, days: int = 21) -> list[str]:
    """Holidays and early closes coming up, in plain words."""
    out = []
    for add in range(0, days):
        d = now + dt.timedelta(days=add)
        if d.weekday() < 5 and market_calendar.holiday_name(d):
            out.append(f"{d:%a %b %-d}: market closed ({market_calendar.holiday_name(d)}), nothing runs")
        elif market_calendar.early_close(d):
            out.append(f"{d:%a %b %-d}: market closes at 1:00 PM; the pre-close check runs at 12:50, later checks are skipped")
    return out
