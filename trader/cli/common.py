"""Shared helpers for the CLI: AI reviewer setup, model/compute checks, cash and contribution parsing, check times."""
from __future__ import annotations

import datetime as dt
import logging
import os
import sys
from zoneinfo import ZoneInfo

from .. import compute
from ..config import RUNS_DIR
from ..llm import LLMReviewer


log = logging.getLogger("trader")


ET = ZoneInfo("America/New_York")


LIVE_DB = RUNS_DIR / "live.db"


MARKET_OPEN, MARKET_CLOSE = dt.time(9, 30), dt.time(16, 0)


def _reviewer(cfg, anonymize: bool, model: str | None = None, required: bool = True):
    """Trade reviewer. `model` = a bot's own model (bots[].model in config.yaml) to A/B test models.
    required=True (backtests): stop if no compute server can run the model.
    required=False (live checks): carry on. The AI bot then fails safe at review time (no new trades),
    while rule-based exits and the rules bot run as normal."""
    ai = {**cfg["ai"], "model": model or cfg["ai"]["model"]}
    rv = LLMReviewer(ai, anonymize=anonymize)
    if not rv.available():
        where = ai.get("compute") or compute.active_name() or "no compute server configured"
        if required:
            log.error("No compute server can run %s right now (server: %s).\n"
                      "  Check `python -m trader compute`, run `ollama pull %s` on the compute server, or use --no-ai.",
                      ai["model"], where, ai["model"])
            sys.exit(2)
        log.warning("AI offline (%s on %s): the AI bot will skip new trades this check; exits still run.",
                    ai["model"], where)
    return rv


def installed_models(cfg, server: str | None = None) -> list[dict]:
    """Models installed on a compute server (default: the active one). [] if it's unreachable."""
    try:
        return compute.models(compute.get(server, cfg))
    except KeyError:
        return []


def with_model(cfg, model: str | None):
    """Copy of cfg whose default AI model is `model` (bots with their own `model:` keep it)."""
    if not model:
        return cfg
    return {**cfg, "ai": {**cfg["ai"], "model": model}}


def check_model(cfg, model: str | None, server: str | None = None):
    if not model:
        return
    try:
        srv = compute.get(server, cfg)
    except KeyError as e:
        raise SystemExit(e.args[0])
    names = [m["name"] for m in installed_models(cfg, srv.name)]
    if names and model not in names and f"{model}:latest" not in names:
        raise SystemExit(f"model '{model}' isn't installed on compute server '{srv.name}'. "
                         f"Installed: {', '.join(names)}  (on that machine: ollama pull {model})")


def pick_compute(cfg, name: str | None) -> str:
    """Validate a --compute name (default: the active server) and return it."""
    try:
        return compute.get(name, cfg).name
    except KeyError as e:
        raise SystemExit((e.args[0] if e.args else str(e)))


def with_compute(cfg, name: str | None):
    """Copy of cfg whose AI calls are pinned to compute server `name` (None = follow the active server)."""
    return {**cfg, "ai": {**cfg["ai"], "compute": name}} if name else cfg


def _narrator(cfg, anonymize: bool = False):
    """LLM used only for the plain-English plan. Missing Ollama just means no narrative."""
    rv = LLMReviewer(cfg["ai"], anonymize=anonymize)
    if rv.available():
        return rv
    log.warning("AI offline: skipping plan narratives")
    return None


def print_narrative(nar: dict | None, indent: str = "      "):
    if not nar:
        return
    print(f"{indent}📝 {nar.get('headline', '')}")
    for key, label in (("buying", "Buying"), ("selling", "Selling"), ("skipped", "Skipped")):
        for it in nar.get(key, []):
            print(f"{indent}   {label} {it.get('instrument')}: {it.get('why')}")
    for it in nar.get("holding", []):
        print(f"{indent}   Holding {it.get('instrument')}: {it.get('note')}")
    if nar.get("watching"):
        print(f"{indent}   Watching: {nar['watching']}")
    if nar.get("risk_note"):
        print(f"{indent}   Risk: {nar['risk_note']}")


# ---------------------------------------------------------------------------
# starting cash
def parse_cash(items: list[str] | None, cfg: dict) -> dict[str, float]:
    """Resolve each bot's starting cash.

    Priority: --cash name=amount  >  --cash amount  >  bots[].starting_cash  >  starting_cash
    """
    names = [b["name"] for b in cfg["bots"]]
    out = {b["name"]: float(b.get("starting_cash", cfg["starting_cash"])) for b in cfg["bots"]}
    per_bot = {}
    for item in items or []:
        for part in str(item).split(","):
            part = part.strip().replace("$", "").replace("_", "")
            if not part:
                continue
            if "=" in part:
                k, v = part.split("=", 1)
                if k not in names:
                    raise SystemExit(f"--cash: unknown bot '{k}' (bots: {', '.join(names)})")
                per_bot[k] = float(v)
            else:
                out = {n: float(part) for n in names}
    out.update(per_bot)
    for k, v in out.items():
        if v < 500:
            raise SystemExit(f"starting cash for {k} must be at least $500 (got {v:,.0f})")
    return out


FREQS = ("monthly", "biweekly", "weekly")


def usd(v: float) -> str:
    return f"{'-' if v < 0 else ''}${abs(v):,.2f}"


def parse_contrib(items: list[str] | None, cfg: dict, frequency: str | None = None,
                  day: int | None = None, base: dict | None = None) -> dict[str, dict]:
    """Resolve each bot's contribution schedule.

    Priority: --contribute name=amount > --contribute amount > `base` (e.g. what the live account
    already uses) > bots[].contribution > contributions in config.yaml.
    """
    g = cfg.get("contributions") or {}
    names = [b["name"] for b in cfg["bots"]]
    out = {}
    for b in cfg["bots"]:
        c = {"amount": float(g.get("amount", 0) or 0), "frequency": g.get("frequency", "monthly"),
             "day": int(g.get("day", 1) or 1)}
        if isinstance(b.get("contribution"), (int, float)):
            c["amount"] = float(b["contribution"])
        elif isinstance(b.get("contribution"), dict):
            c.update(b["contribution"])
        if base and b["name"] in base:
            c.update(base[b["name"]])
        out[b["name"]] = c
    for item in items or []:
        for part in str(item).split(","):
            part = part.strip().replace("$", "").replace("_", "")
            if not part:
                continue
            if "=" in part:
                k, v = part.split("=", 1)
                if k not in names:
                    raise SystemExit(f"--contribute: unknown bot '{k}' (bots: {', '.join(names)})")
                out[k]["amount"] = float(v)
            else:
                for n in names:
                    out[n]["amount"] = float(part)
    for c in out.values():
        if frequency:
            c["frequency"] = frequency
        if day:
            c["day"] = day
        if c["frequency"] not in FREQS:
            raise SystemExit(f"contribution frequency must be one of {', '.join(FREQS)}")
        if not 1 <= int(c["day"]) <= 31:
            raise SystemExit("contribution day must be 1-31")
        if c["amount"] < 0 or c["amount"] > 1_000_000:
            raise SystemExit("contribution amount must be between 0 and 1,000,000")
    return out


def _alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except (PermissionError, ValueError, TypeError):
        return True


# ---------------------------------------------------------------------------
# live
def checks(cfg) -> list[dict]:
    out = []
    for c in cfg["live"]["checks"]:
        hh, mm = map(int, c["time"].split(":"))
        out.append({**c, "t": dt.time(hh, mm)})
    return sorted(out, key=lambda c: c["t"])


def match_check(cfg, now: dt.datetime) -> dict:
    """Which check does a run at `now` (ET) belong to? Uses today's plan, so on an early-close day
    a run at 12:50 is the pre-close check."""
    from ..timetable import day_plan
    win = cfg["live"].get("window_minutes", 45)
    cs = day_plan(cfg, now.date())["checks"] or checks(cfg)
    best = min(cs, key=lambda c: abs((now - now.replace(hour=c["t"].hour, minute=c["t"].minute)).total_seconds()))
    off = abs((now - now.replace(hour=best["t"].hour, minute=best["t"].minute)).total_seconds()) / 60
    if off <= win:
        return best
    # manual run between checks: treat as end-of-day only if it's after the last check
    return {"time": now.strftime("%H:%M"), "label": "manual check",
            "close": now.time() >= cs[-1]["t"]}


def pd_date(as_of) -> dt.date:
    import pandas as pd
    return pd.Timestamp(as_of).date()


def _pctf(v) -> str:
    return "?" if v is None else f"{v:+.1%}"
