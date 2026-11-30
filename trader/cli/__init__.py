"""Command line entry point.

python -m trader check                       # verify yfinance + Ollama
python -m trader backtest [--no-ai] [--cash 25000 | --cash ai=5000 --cash rules=10000]
python -m trader live                        # one check now (10:00 / 12:00 / 15:50 ET)
python -m trader live --loop                 # stay running, do every check each weekday
python -m trader live --reset --cash 5000    # archive live run, restart with new balances
python -m trader install-schedule            # macOS launchd job for all checks
python -m trader serve                       # dashboard at http://127.0.0.1:8050
"""
from __future__ import annotations

import argparse
import logging

from .. import compute, finnhub, screener
from ..config import load_config
from .common import (  # noqa: F401
    ET,
    FREQS,
    LIVE_DB,
    MARKET_CLOSE,
    MARKET_OPEN,
    _alive,
    _narrator,
    _pctf,
    _reviewer,
    check_model,
    checks,
    installed_models,
    log,
    match_check,
    parse_cash,
    parse_contrib,
    pd_date,
    pick_compute,
    print_narrative,
    usd,
    with_compute,
    with_model,
)
from .nodes import (  # noqa: F401
    cmd_compute,
    cmd_model,
    cmd_models,
)
from .backtest import (  # noqa: F401
    CLASSIC_EXITS,
    backtest_variant,
    cmd_backtest,
    cmd_replay,
    run_backtest,
    variant_label,
)
from .forward import (  # noqa: F401
    FWD_RE,
    active_forwards,
    cmd_forward,
    create_forward,
    fwd_path,
    list_forwards,
    stop_forward,
)
from .live import (  # noqa: F401
    cmd_check,
    cmd_contribution,
    cmd_export,
    cmd_live,
    cmd_news,
    cmd_preview,
    cmd_research,
    live_once,
    reset_live,
    run_account,
    run_research_step,
    set_live_contributions,
)
from .schedule import (  # noqa: F401
    SCHEDULE_LABEL,
    SCHED_STATE,
    SERVICES,
    _launchctl,
    _sched_state,
    _service_schedule_status,
    cmd_install_schedule,
    cmd_install_services,
    cmd_scheduler,
    cmd_uninstall_schedule,
    detect_init,
    next_check,
    schedule_status,
    use_launchd,
)
from .screen import cmd_screen, cmd_watchlist  # noqa: F401
from .serve import (  # noqa: F401
    _dash_opts,
    cmd_install_dashboard,
    cmd_serve,
)


# ---------------------------------------------------------------------------
LIVE_LIST_CMDS = {"live", "preview", "research", "forward", "check", "news", "screen", "watchlist"}


def main(argv=None):
    ap = argparse.ArgumentParser(prog="trader", description="AI paper-trading sandbox")
    ap.add_argument("--config", help="path to config.yaml")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)
    cash_help = "starting cash: '25000' for every bot, or 'ai=5000' per bot (repeatable)"

    sub.add_parser("check", help="verify yfinance + Ollama")

    b = sub.add_parser("backtest", help="replay history")
    b.add_argument("--start"); b.add_argument("--end"); b.add_argument("--name")
    b.add_argument("--no-ai", action="store_true", help="run only bots that don't use the LLM")
    b.add_argument("--synthetic", action="store_true", help="random-walk prices, no internet needed")
    b.add_argument("--cash", action="append", help=cash_help)
    contrib_help = "recurring contribution: '300' for every bot, or 'ai=300' per bot (repeatable); 0 = off"
    b.add_argument("--contribute", action="append", help=contrib_help)
    b.add_argument("--contribute-frequency", choices=FREQS)
    b.add_argument("--contribute-day", type=int, help="day of month for monthly contributions")
    b.add_argument("--model", help="AI model for this run, e.g. qwen3.5:9b (default: ai.model in config.yaml)")
    b.add_argument("--compute", help="compute server for the AI (default: the active one, see `trader compute`)")
    b.add_argument("--no-options", action="store_true", help="don't trade options in this backtest")
    b.add_argument("--exit-rules", choices=["current", "classic"],
                   help="current = tactical settings in config.yaml; classic = the original exits "
                        "(sell on the first close below the 50-day avg, no cool-down)")

    rp = sub.add_parser("replay", help="re-send a run's saved AI reviews to another model and compare verdicts")
    rp.add_argument("run", help="run name, e.g. ytd2026-qwen35")
    rp.add_argument("--model", required=True, help="installed model to compare, e.g. qwen3:8b")
    rp.add_argument("--bot", help="only this bot's reviews (default: all AI bots)")
    rp.add_argument("--limit", type=int, help="only the first N reviews (quick test)")
    rp.add_argument("--compute", help="compute server to run the replay model on (default: the active one)")

    co = sub.add_parser("compute", help="compute servers: the machines that run the AI models")
    co.add_argument("action", nargs="?", choices=["list", "use", "add", "remove", "trust", "prefer", "fallback", "key"], default="list")
    co.add_argument("name", nargs="?", help="server name (or on/off for fallback)")
    co.add_argument("url", nargs="?", help="add: node URL, e.g. http://192.168.1.217:11500. "
                                           "trust: the new fingerprint you expect (optional)")
    co.add_argument("--note", help="for add: a short description")

    sc = sub.add_parser("scheduler", help="Linux: stay running and start the live checks at their times "
                                          "(run it as a service; see install-services)")
    sc.add_argument("--once", action="store_true", help="print what it would do next and exit")

    isv = sub.add_parser("install-services", help="Linux: write systemd / OpenRC / cron files for the "
                                                  "dashboard and scheduler")
    isv.add_argument("--init", choices=["auto", "systemd", "openrc", "cron"], default="auto")
    isv.add_argument("--user", help="user the services run as (default: you)")

    lv = sub.add_parser("live", help="paper-trade on live data")
    lv.add_argument("--loop", action="store_true", help="stay running and do every check each weekday")
    lv.add_argument("--no-ai", action="store_true")
    lv.add_argument("--force", action="store_true", help="run even if the market looks closed")
    lv.add_argument("--reset", action="store_true", help="archive the live run and restart with --cash balances")
    lv.add_argument("--cash", action="append", help=cash_help + " (used with --reset, or on the very first run)")
    lv.add_argument("--contribute", action="append", help=contrib_help + " (used with --reset)")
    lv.add_argument("--contribute-frequency", choices=FREQS)
    lv.add_argument("--contribute-day", type=int)

    co = sub.add_parser("contribution", help="show or change the live account's recurring contribution")
    co.add_argument("--set", action="append", help="'300' for every bot or 'ai=300' (repeatable); 0 = off")
    co.add_argument("--frequency", choices=FREQS)
    co.add_argument("--day", type=int, help="day of month for monthly")

    pv = sub.add_parser("preview", help="one check right now on a copy of the live account (safe any time)")
    pv.add_argument("--no-ai", action="store_true")
    pv.add_argument("--cash", action="append", help=cash_help + " (only if there's no live account yet)")

    ex = sub.add_parser("export", help="zip a run (SUMMARY.md + CSVs) for review/upload")
    ex.add_argument("runs", nargs="*", help="run name(s), e.g. live backtest_2023-01-01_2025-12-31 (default: newest)")
    ex.add_argument("--all", action="store_true", help="export every run")
    ex.add_argument("--out", help="output folder (default runs/exports)")
    ex.add_argument("--research", action="store_true",
                    help="export only the AI research (what it read, the articles and links, its opinions); default run: live")
    ex.add_argument("--days", type=int, help="with --research: only the last N days")

    fw = sub.add_parser("forward", help="forward tests: extra named runs on live data with their own balance and end date")
    fw.add_argument("action", choices=["start", "stop", "list"])
    fw.add_argument("name", nargs="?")
    fw.add_argument("--end", help="last trading day, YYYY-MM-DD")
    fw.add_argument("--cash", action="append", help=cash_help)
    fw.add_argument("--contribute", action="append", help=contrib_help)
    fw.add_argument("--contribute-frequency", choices=FREQS)
    fw.add_argument("--contribute-day", type=int)
    fw.add_argument("--bots", help="comma-separated subset, e.g. ai (default: all bots)")
    fw.add_argument("--model", help="AI model for this forward test's AI bots (default: config ai.model)")

    rs = sub.add_parser("research", help="run the AI research step now (no trading) and show everything it saw")
    rs.add_argument("--quick", action="store_true", help="quick update budget instead of a deep run")
    rs.add_argument("--premarket", action="store_true",
                    help="pre-market run: adds each stock's pre-market gap and index futures (no trades; the 10:00 check builds on it)")
    rs.add_argument("--tickers", help="comma list instead of the usual focus tickers, e.g. NVDA,AAPL")
    sc = sub.add_parser("screen", help="rank a big set of stocks with the bot's entry rules and suggest watchlist changes")
    sc.add_argument("--universe", help="comma list of: " + ", ".join(screener.UNIVERSES) + " (default: screener.universe)")
    sc.add_argument("--apply", action="store_true", help="apply the suggested changes right away")
    sc.add_argument("--refresh", action="store_true", help="re-download the index member lists now (normally monthly)")
    sc.add_argument("--no-ai", action="store_true", help="skip the AI review of the picks (numbers only)")
    sc.add_argument("--list", choices=["main", "value", "both"], default="both",
                    help="which list to screen (default both: main = S&P 500/Nasdaq-100, value = all US stocks with P/S, balance-sheet and profit checks)")
    wl = sub.add_parser("watchlist", help="show the active tactical watchlist, or add/remove/reset/apply")
    wl.add_argument("action", nargs="?", choices=["show", "add", "remove", "reset", "apply"])
    wl.add_argument("symbols", nargs="*")
    wl.add_argument("--list", choices=["main", "value"], default="main", help="which watchlist (default main)")
    nw = sub.add_parser("news", help="test the research news sources against Yahoo right now")
    nw.add_argument("tickers", nargs="*", help="tickers to test (default: SPY + first watchlist stock)")
    mp = sub.add_parser("models", help="list the AI models installed on a compute server")
    mp.add_argument("--compute", help="server name (default: the active one)")
    mo = sub.add_parser("model", help="show or set the live account's AI model (no config edit needed)")
    mo.add_argument("--set", help="installed model name, e.g. qwen3.5:9b")
    mo.add_argument("--clear", action="store_true", help="go back to ai.model in config.yaml")

    sch = sub.add_parser("install-schedule", help="macOS launchd job for the live checks")
    sch.add_argument("--print-only", action="store_true", help="write the plist into scripts/ instead")
    sch.add_argument("--activate", action="store_true", help="also load it with launchctl (turn it on now)")
    sub.add_parser("uninstall-schedule", help="turn off and remove the scheduled checks")

    allow_help = "client IP or CIDR allowed to connect (repeatable); required for non-localhost --host"
    s = sub.add_parser("serve", help="web dashboard")
    s.add_argument("--host", help="default: dashboard.host in config.yaml")
    s.add_argument("--port", type=int, help="default: dashboard.port in config.yaml")
    s.add_argument("--allow", action="append", help=allow_help)

    d = sub.add_parser("install-dashboard", help="macOS launchd job that keeps the dashboard running")
    d.add_argument("--host"); d.add_argument("--port", type=int)
    d.add_argument("--allow", action="append", help=allow_help)

    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("yfinance").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    cfg = load_config(args.config)
    compute.configure(cfg)
    finnhub.configure(cfg)
    if args.cmd in LIVE_LIST_CMDS:
        # live work uses the approved watchlist (screener); backtests keep config.yaml's list, since a
        # list picked with today's prices would let them see the future
        cfg = screener.effective(cfg)
    {"screen": cmd_screen, "watchlist": cmd_watchlist,
     "check": cmd_check, "backtest": cmd_backtest, "live": cmd_live, "preview": cmd_preview, "export": cmd_export,
     "contribution": cmd_contribution, "forward": cmd_forward, "models": cmd_models, "model": cmd_model,
     "replay": cmd_replay, "news": cmd_news, "research": cmd_research, "compute": cmd_compute, "scheduler": cmd_scheduler,
     "install-services": cmd_install_services,
     "install-schedule": cmd_install_schedule, "uninstall-schedule": cmd_uninstall_schedule,
     "install-dashboard": cmd_install_dashboard,
     "serve": cmd_serve}[args.cmd](cfg, args)


if __name__ == "__main__":
    main()
