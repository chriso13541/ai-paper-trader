from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
RUNS_DIR = ROOT / "runs"
CACHE_DIR = ROOT / "data_cache"


LOCAL_CONFIG = ROOT / "config.local.yaml"   # machine-specific overrides, not committed to git


def _merge(base: dict, over: dict) -> dict:
    """Deep merge: nested dicts merge key by key; lists and plain values replace."""
    out = dict(base)
    for k, v in (over or {}).items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def load_config(path: str | Path | None = None, schedule_edits: bool = True) -> dict:
    """config.yaml (the shared defaults, in git), then config.local.yaml on top if it exists
    (your machine's own settings: dashboard allowlist, starting cash, ...; git-ignored).
    An explicit --config file is used as-is."""
    explicit = path is not None
    path = Path(path) if path else ROOT / "config.yaml"
    with open(path) as f:
        cfg = yaml.safe_load(f)
    if not explicit and LOCAL_CONFIG.exists():
        with open(LOCAL_CONFIG) as f:
            cfg = _merge(cfg, yaml.safe_load(f) or {})
    w = sum(cfg["core"]["targets"].values())
    if abs(w - 1.0) > 1e-6:
        raise ValueError(f"core.targets must sum to 1.0 (got {w:.3f})")
    b = cfg["buckets"]
    if b["core"] + b["tactical"] + b["options"] > 1.0 + 1e-9:
        raise ValueError("buckets core+tactical+options must be <= 1.0")
    if not explicit and schedule_edits:
        # schedule edits made in the dashboard (Tools -> Schedule), saved in runs/settings.json
        from .timetable import effective
        cfg = effective(cfg)
    return cfg


def all_symbols(cfg: dict, extra=()) -> list[str]:
    """Every ticker a run needs prices for. Live runs pass the bots' current holdings as `extra`, so a
    stock that has left the watchlist still gets prices (and its stops) until it's sold."""
    syms = set(cfg["core"]["targets"]) | set(cfg["tactical"]["watchlist"]) | set(cfg.get("_value_watchlist") or [])
    syms |= set(cfg["options"]["watchlist"]) | {cfg["benchmark"]} | set(extra)
    return sorted(syms)
