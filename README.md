# ai-paper-trader

A paper-trading sandbox for testing two things separately:

1. **The algorithm.** Rules-based, fully deterministic, so you can backtest it over years of real data.
2. **The AI's judgment.** A local LLM (Ollama) reviews every trade the algorithm proposes. It can approve it, shrink it, or reject it, and it has to explain why.

Two bots run side by side with the same starting cash: `rules` (algorithm only) and `ai` (algorithm plus LLM review). The dashboard compares both against SPY buy-and-hold and grades each AI call by what the market actually did next.

**No real money. No real orders.** Everything goes through `PaperBroker`.

---

## Setup: a trading host and one or more compute servers

The project is split in two:

| Role | Runs | Example |
|---|---|---|
| **Trading host** (Linux) | bots, dashboard, scheduler, the `runs/` databases. Needs no GPU and little CPU | lectern, the 3620, any always-on box |
| **Compute node** | Ollama plus `computenode/` (a small signed front door for it). Doesn't need the rest of the project | the M1 MacBook today; a PC with a bigger GPU later; or the trading host itself |

Every model call goes from the host to the **active** node. Add, delete or switch nodes in
**Tools → Compute servers** (or `python -m trader compute`), with no restart. If the active node is
asleep or off, calls **fall back** to another node with the same model. If none can answer, the AI bot
skips new trades for that check, but stop-losses, trend breaks and option exits still run, and so does
the rules bot.

### 1. Compute node (each machine that runs models)

Copy just the `computenode/` folder over. Ollama stays on its default `127.0.0.1`; only the node
listens on the network (port 11500).

```bash
ollama pull qwen3.5:9b
pip install cryptography                 # the node's only dependency (Python 3.9+)
python computenode init --name macbook   # creates the node's key
python computenode serve                 # try it in the foreground first
python computenode install-service       # then start it at boot: systemd / OpenRC / cron / launchd / Windows
python computenode info                  # fingerprint, address, trusted hosts, Ollama status
```

On the trading host: **Tools → Compute servers → Add a compute server** with `http://<ip>:11500`
(or `python -m trader compute add macbook http://192.168.1.217:11500`).

**How the keys work (TOFU, like SSH):**
- Both sides have an Ed25519 key. When you add a node, the host pins the node's key and the node trusts
  the host. Compare the fingerprint the dashboard shows with `python computenode info` on the node.
- After its first host, a node closes pairing. To add it to another trading host, run
  `python computenode pair` on the node first. That opens a 10-minute window for one more host.
- Every request is signed by the host, time-stamped, and can't be replayed. Every answer is signed by
  the node, down to each streamed line. A tampered, truncated or impersonated answer is rejected.
  (Tested: unknown host, unsigned, replayed, altered body, stale clock, man-in-the-middle edits,
  wrong node key.) Nothing is encrypted, so it's meant for your LAN/VPN. Keep the clocks right (NTP);
  5 minutes of skew is allowed.
- **Reinstalled a node?** Its key changes, so the host refuses it and shows **Key changed** with both
  fingerprints. If the new one matches `computenode info`, click **Trust new key**
  (`python -m trader compute trust NAME FINGERPRINT`).
- **Delete** in the dashboard also tells the node to forget the host. On the node,
  `python computenode trust list` / `trust remove NAME` manages hosts.
- A bare Ollama URL can still be added (shown as ⚠ no auth). Only do that for Ollama on the same machine.

**Running a node on the trading host itself:** install Ollama there and run the node the same way, with
`computenode install-service`, which is a separate service from the trader's own. Then add
`http://127.0.0.1:11500`. Other machines' nodes can be added alongside it, and fallback works across them all.

**Keep the node awake.** On the Mac, install-service prints the `pmset` command so it doesn't sleep
on the charger. On Windows the node starts at logon like the Ollama app, and install-service prints
the firewall rule for port 11500.

### 2. Trading host (Linux)

```bash
cd ai-paper-trader
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt

python -m trader compute add macbook http://192.168.1.217:11500   # or from the dashboard
python -m trader compute                                   # status of every node
python -m trader check                                     # yfinance + every compute node

cp config.local.example.yaml config.local.yaml   # then set dashboard.allow to your Caddy box
python -m trader install-services   # writes systemd / OpenRC / cron files and prints the install commands
```

`install-services` detects the init system: systemd units, OpenRC `supervise-daemon` scripts (Gentoo,
Devuan with OpenRC), or cron `@reboot` with a restart loop (sysvinit, runit). It runs two services:

- `ai-trader-dashboard`, the website
- `ai-trader-scheduler`, which starts the 10:00 / 12:00 / 15:50 ET checks

Turn the checks on with **Tools → Turn on** (or `python -m trader install-schedule`). Restarting the
dashboard service doesn't kill backtests it started.

**Moving from the Mac:** stop everything on the Mac (`launchctl bootout gui/$(id -u)/net.generative-systems.aipapertrader`
and `.dashboard`), then copy the whole `runs/` folder to the host:
`rsync -a ~/ai-paper-trader/runs/ host:ai-paper-trader/runs/`. Live balances, forward tests and past
runs all carry over. The Mac keeps running only Ollama and the compute node.

The host's own key lives in `runs/keys/host.key` (`python -m trader compute key` shows its fingerprint).
Keep it private. If you move the trading host, copy `runs/` and the nodes keep trusting it.

**Different machines give slightly different answers.** Temperature 0 and a fixed seed make a run
repeatable on the *same* server. The same model on the Mac (MLX) and on an NVIDIA card (CUDA) can still
disagree now and then. Each review records which server answered (`reviews.server` in exports).

**macOS-only alternative:** everything can still run on one Mac like before (`install-dashboard`,
`install-schedule --activate` use launchd there). Run the compute node on the same Mac and add `http://127.0.0.1:11500`.

### Model choice on 16 GB of unified memory

These sizes are for the **M1 MacBook (16 GB)** compute server: macOS lets the GPU use roughly 11–12 GB of it, so 8–12B models at Q4 fit. A 12 GB card like an RTX 3080 Ti fits the same models, and runs them faster.

| Model | Download | Notes |
|---|---|---|
| `qwen3.5:9b` (**recommended**) | ~6.6 GB | Tools + thinking, 256K context; successor to qwen3; Ollama runs it on the faster MLX backend on Apple Silicon |
| `gemma4:12b` | ~7.6 GB | Tools + thinking; good challenger to A/B against qwen3.5 |
| `qwen3:8b` (old default) | ~5 GB | Still fine; strong tool calling |
| `gpt-oss:20b` | ~14 GB | Too tight for 16 GB alongside macOS + a 16K research context |

Pick models from the dashboard without editing config.yaml:
- **Tools → AI model:** the live account's model (research, reviews, plans). Same as `python -m trader model --set qwen3.5:9b`.
- **Run a backtest → AI model:** that backtest only (`--model` on the command line).
- **Start a forward test → AI model:** that forward test's AI bot.
- `python -m trader models` lists what's installed. The pickers show size, parameters and capabilities, and warn
  about models too big for 16 GB.

`ai.model` in config.yaml remains the fallback default. To compare models on
live data, give a second AI bot its own `model:` in `bots:` (see config.yaml) or run it in a
forward test, then compare them in Analysis → "Did the AI's calls hold up?" and Research accuracy.
Tools → Compute servers shows what each server has loaded right now. On the compute server, `ollama ps`
should say `100% GPU`; if not, lower `research.num_ctx` or set `OLLAMA_KV_CACHE_TYPE=q8_0` for Ollama there.

`ai.model` is the default when nothing else picks one. To turn on qwen3's chain-of-thought, add `think: true` under `ai:`. It's slower, but the dashboard shows the model's thinking under **AI market views**.

---

## Git and your own settings

The repo holds code and shared defaults only. Everything personal or generated is git-ignored:

| Not committed | What it is |
|---|---|
| `config.local.yaml` | this machine's settings, merged on top of `config.yaml` (dashboard allowlist, starting cash, ...). Start from `config.local.example.yaml` |
| `runs/` | databases, live balances, exports, job logs, `settings.json` (compute servers, pins), and **`runs/keys/host.key`**, the trading host's private key |
| `data_cache/`, `deploy/` | price cache; service files generated by `install-services` |
| node state | lives outside the repo (`~/.config/ai-trader-node`, or `%APPDATA%` on Windows), including the node's private key |

So `git pull` never touches your balances or keys, and editing your own settings never shows up as a
diff. Back up `runs/` separately (it's your trading history).

```bash
git init -b main && git add -A && git commit -m "Initial commit"
git remote add origin git@github.com:<you>/ai-paper-trader.git && git push -u origin main
```

On another machine: `git clone`, create the venv, `cp config.local.example.yaml config.local.yaml`,
then edit it.

## Usage

```bash
# 1. Test the algorithm alone on real history (fast: about a minute)
python -m trader backtest --no-ai

# 2. Same period with the AI reviewer (slow: one LLM call per decision day)
python -m trader backtest

# Shorter window to try it out
python -m trader backtest --start 2024-06-01 --end 2025-06-01 --name trial

# 3. Watch it
python -m trader serve        # http://127.0.0.1:8050 (as a service: install-services)

# 4. See what it would do right now (safe any time, even with the market closed)
python -m trader preview       # runs one check on a COPY of the live account, prints the AI's plan

# 5. Forward-test on live data
python -m trader live          # one check right now (only during market hours)
python -m trader live --loop   # stay running; does every check each weekday
python -m trader install-schedule   # turn on the scheduled checks (the scheduler service runs them)
```

### Live checks (3 per trading day by default)

| Check (ET) | What it's for |
|---|---|
| **10:00** | 30 min after the open. Prices now include the overnight / after-hours move, and the AI sees `ret_1d` (the gap) plus fresh headlines |
| **12:00** | Midday re-evaluation |
| **15:50** | Pre-close. The only check where trend-break exits (price below 50-day avg) fire, so an intraday dip doesn't shake out a position |

At every check: positions are marked to market, stop-losses and option exits run, entries are considered, and the `ai` bot's LLM reviews the proposals. Edit times and labels under `live.checks` in `config.yaml`. A manual `trader live` within 45 min of a check counts as that check.

On Linux the **scheduler service** starts each check as a job (it shows under Tools → Running now).
On/off is a switch (`install-schedule` / `uninstall-schedule`, or the dashboard button), and edited check
times are picked up without a restart. If the host was down at a check time, it catches up as long as
it's still within `live.window_minutes` of it. The compute server only has to be awake for the AI
parts. On macOS, `install-schedule --activate` still writes a launchd agent instead.

Why not before 9:30? Option quotes and the daily price bar don't exist pre-market in yfinance, so the 10:00 check is the earliest point the bot can act on overnight news with real prices.

### AI research (live checks + previews)

Before the AI reviews any trades, a research step runs:

1. **Baseline packet:** market overview (S&P 500 / Nasdaq / Russell moves, VIX, 10-year yield,
   market headlines) plus recent headlines, the next earnings date and price stats for each focus ticker
   (holdings first, then the most active watchlist names).
2. **The model digs deeper with tools.** Using Ollama tool calling it can call `get_news`, `search_news`,
   `get_earnings`, `get_analyst_actions` and `get_price_stats`, up to `research.max_tool_calls_full` (8)
   at the 10:00 check and `max_tool_calls_update` (3) at the others.
3. **It writes an opinion per ticker:** bullish / neutral / bearish, conviction, key points, risks, next
   catalyst and cited headlines. It's shown its **previous** opinion each time and has to say whether and
   why it changed its mind. Same for the overall market (risk-on / neutral / risk-off).
4. The trade reviewer gets those opinions. An imminent earnings date or a high-conviction bearish note
   is a reason to shrink or skip an entry.
5. Every opinion is **graded** against the price 5 and 20 trading days later.

**Value list and the ai-value bot.** A third bot, `ai-value`, has the same AI review as `ai` but buys from
its own list, picked from every US-listed stock (Nasdaq's public screener) worth $300M+ and over $5: an
uptrend (same chart rules), price-to-sales under 2, a healthy balance sheet (current ratio 1.2+, debt no
bigger than equity; banks and insurers need ROE 8%+ instead) and a profit over the last 12 months.
Fundamentals come from Finnhub (one call per stock, cached a week). It runs with the weekly screen; the
first screen fills the empty list with up to 12 stocks, later ones swap at most 4. Tools -> Watchlist ->
Value list shows it; `python -m trader screen --list value` runs it alone. Settings: `value_screen` in
config.yaml. The main list and the rules/ai bots are untouched, so the three can be compared. ai-value is
live-only (skipped in backtests: today's fundamentals would look into the past).

**Schedule.** Tools → Schedule shows what runs next (pre-market research, trading checks, the weekly
screen) and lets you change it: add, remove or move trading checks, pick which ones do deep research and
which is the pre-close check, and set the pre-market and screen times. Edits are checked (checks between
9:30 and 4:00, at least 30 minutes apart, pre-close last and after 3:00 PM) and saved in
`runs/settings.json`; the scheduler picks them up within a minute, no restart. "Reset to config.yaml" goes
back to the file's defaults. Market holidays are skipped, and on 1:00 PM early-close days the pre-close
check runs at 12:50 and later checks are skipped (NYSE calendar built in).

**Pre-market research.** At 9:00 ET on trading days (when scheduled checks are on; holidays come from a
built-in NYSE calendar), the AI researches before the open: each stock's pre-market price vs yesterday's
close (the gap) and pre-market volume, S&P 500 / Nasdaq-100 / Russell 2000 futures, and overnight news. It's
told to explain every gap of about 2% or more (news, or just the market moving) and to treat an unexplained
gap as a risk. It never trades: the 10:00 check builds on it (its research becomes a quick update) and its
trade review sees each stock's gap. Run it by hand with Research → Refresh research → Pre-market, or
`python -m trader research --premarket`. Settings: `research.premarket` in config.yaml.

**Updating.** On cobweb (and on a compute node), one command updates and restarts everything safely:

```bash
cd ~/ai-paper-trader && ./update.sh              # pull the latest from GitHub
./update.sh ~/Downloads/some-update.zip          # or apply an update zip instead
```

It waits for a running live check, research run or screen to finish first, pulls (fast-forward only;
it refuses if you have uncommitted edits), installs new packages into `venv/`, removes files that
moved, and checks the new code and your config actually load. If they don't, it puts the old code
back and restarts nothing, so the running services keep working. Then it restarts the dashboard,
scheduler and/or compute node (whichever are installed on that machine) and confirms the dashboard
came back with the new version. `--no-restart` updates only; `--no-wait` skips the wait.

**Watchlist screener.** The tactical bot can only buy stocks on its watchlist. Once a week (Sunday 18:00 ET
when scheduled checks are on, or Tools → Watchlist → Run screen now, or `python -m trader screen`) the
screener downloads a year of prices for every stock in the chosen indexes (default S&P 500 + Nasdaq-100),
applies the bot's own entry rules, ranks the ones that pass by 3-month return per unit of volatility, and
suggests swapping up to 4 weak watchlist names for strong new ones. You approve or untick each change;
held stocks are never dropped. The approved list lives in `runs/settings.json` and is used by live
checks, previews, research and forward tests; backtests keep `tactical.watchlist` from config.yaml so they
can't benefit from a list picked with today's prices. `python -m trader watchlist` shows it;
`watchlist add/remove TICKER`, `watchlist apply` and `watchlist reset` change it. Research skips the
options watchlist while no account is allowed to open options.

**News sources.** With a free [Finnhub](https://finnhub.io) key, Finnhub is the main source (company
news, market news, and a proper earnings calendar with before/after-the-bell timing) and Yahoo only fills
gaps or covers when Finnhub fails; without a key it's Yahoo alone. Set `data.finnhub.primary: false` to
have the two take turns instead. Duplicates are dropped and every headline is tagged with the feed it
came through. The model is told not to flip a stance on one headline from one
source. If one feed is down the other still works. Add the key to `config.local.yaml`:

```yaml
data:
  finnhub:
    api_key: YOUR_KEY
```

then `python -m trader news` shows what each source returns. The Research tab's **News sources** card
shows Finnhub usage against the free plan (calls in the last minute, busiest minute today, any refusals).
Every call is logged in `runs/api_usage.sqlite`, shared by all processes, and the bot pauses itself at
`data.finnhub.per_minute` (55) so scheduled checks and manual refreshes together can't go over 60.

**Exporting research:** Research tab → Export research, or `python -m trader export --research --days 7`.
The zip has RESEARCH.md (each run's opinions with the articles they cited) and articles.csv (every
article pulled: headline, outlet, Yahoo or Finnhub, link, which lookup found it, which opinion cited it). Earnings dates (research and the options
"avoid earnings" rule) use Finnhub first and Yahoo as the fallback.

The **Research** tab shows the market view, every ticker's stance timeline (changes of mind outlined),
the reasons and sources, the grades, and a trail of exactly what it looked up. The terminal prints the
lookups and every change of mind.

Reliability on slow hardware: every model call streams, so a slow-but-working model never times
out; it only fails if the model goes silent for `research.read_timeout_s`. Opinions are written
`notes_batch` tickers at a time, so one slow batch can't sink the rest, and the Research tab marks
a run **Partial** if some opinions were written. If research fails entirely, the check still trades
and the reviewer falls back to raw headlines.

Why not in backtests: free news sources only keep recent articles, so there's no honest way to know
what the news said on a past date (and the model would "remember" what happened next). The opinion
history builds up from your first live run. Run `python -m trader preview` to see it today.

Speed on an M1 / 16 GB with qwen3:8b: a deep research pass is roughly 1–4 minutes (mostly the model
reading the packet); quick updates are faster. Tune it with `research.focus_max_tickers` and the tool
budgets, or set `research.enabled: false`.

### Plain-English plans

After every live check, the LLM writes a short journal entry for **each** bot, including the rules
bot (it narrates, it doesn't decide). It covers what it bought and why, what it sold and which rule
fired, what it skipped (reviewer rejection or risk limit), how close each holding is to its stop,
and which watchlist names are close to qualifying. You'll find these in the dashboard's **Latest plan**
card, the **Plan history** tab, and the terminal output.

The narrator only sees what actually happened, after the risk checks, so it can't describe trades
that didn't execute. Turn it off with `ai.narrate: false`. For backtests it's off by default
(`ai.narrate_in_backtest`) because it adds an LLM call per bot per decision day.

### Recurring contributions

Add "free cash" on a schedule, like part of a paycheck. It's off by default (`contributions.amount: 0`).

```bash
python -m trader backtest --contribute 300                        # $300 monthly (day 1) for every bot
python -m trader backtest --contribute 150 --contribute-frequency biweekly
python -m trader contribution --set 300                           # change the LIVE account, no reset needed
python -m trader contribution                                     # show the current live setting
python -m trader live --reset --cash 10000 --contribute 300       # restart live with a schedule
```

The dashboard has the same controls under **Tools → Recurring contribution** (live account), plus
contribution fields on the backtest and reset forms.

How it's counted (so your own deposits never look like profit):
- A contribution lands on the first trading day on/after its due date (missed ones are caught up).
- New cash is invested into the core ETFs (up to their targets) at that check; tactical and options
  budgets grow too, since they're a percentage of the account.
- **Gain/loss = account value − money put in.** **Return % is time-weighted**, the way brokers report
  performance, so it measures the strategy, not how much you added. Drawdown, Sharpe and the
  drawdown halt use the same time-weighted series.
- The **SPY benchmark buys SPY with every contribution** too, so the $ comparison is apples to apples.
- The chart's $ view adds a dotted **Money put in** line. Contributions show in Activity with their own filter.

### Live account vs forward tests

- **Live account** (`runs/live.db`): your main paper account on live data. It only resets when you
  reset it (`live --reset` or Tools → Reset live balances). Its balances show in a **Live accounts**
  box on every view, so you can watch it while browsing backtests.
- **Forward tests**: extra named runs on live data, each with its own balances, bots, contribution
  and **end date**. They trade at the same checks as the live account and share its research. On
  their end date they freeze, and the results stay in the View menu.

```bash
python -m trader forward start december-ai --end 2026-12-31 --cash ai=5000 --bots ai
python -m trader forward start both-25k --end 2027-03-31 --cash 25000 --contribute 300
python -m trader forward list
python -m trader forward stop december-ai        # end early, keeps the results
```

You can do the same from Tools → Forward tests.

### Trade-by-trade data (CSV)

Every run (backtest, live, forward test) can be downloaded as CSVs from **Analysis → Trade-by-trade
results**, **Tools → Export**, or the **⬇ Trades CSV** button on a finished backtest job:

| File | What's in it |
|---|---|
| `trades.csv` | **One row per trade** (first buy until fully sold, or still open): entry/exit date and average price, days held, cost, proceeds, fees, P&L $ and %, win, exit rule (trailing stop / take profit / ...), AI verdict + reasoning at entry, the stock's move and SPY's move over the same window, beat-SPY, best and worst point during the hold, plus unrealized P&L for open positions |
| `daily_performance.csv` | Per bot per day: value, cash, sleeves, money put in, gain, return, day return, drawdown, SPY value/return, excess return |
| `fills.csv` | Every individual order |
| `prices.csv` | Daily closes for every symbol, one column each (backtests: the whole window; live: built up at each check) |
| `decisions.csv`, `opinions.csv`, ... | Every proposal + AI verdict, research opinions, plans, contributions |

URL form, if you want to script it: `/api/run/<run>/csv/<name>`.

### Starting balances

Each bot can start with a different amount. Priority, highest first:

```bash
python -m trader backtest --cash ai=5000 --cash rules=25000   # per bot
python -m trader backtest --cash 50000                        # every bot
#   bots[].starting_cash in config.yaml, then starting_cash
python -m trader live --reset --cash ai=7500                  # restart live with new balances
```

The dashboard has the same controls: **New backtest** (dates, cash per bot, AI on/off) and **Live paper trading → Reset live balances** (type RESET to confirm). A reset archives the old live run as `live_archived_<timestamp>`, so it stays in the Run list. When bots start with different amounts, the chart defaults to **% return** so they're comparable.

`--synthetic` swaps in random-walk prices. That's only for testing the plumbing with no internet; the dashboard flags those runs.

Each run writes its own SQLite file in `runs/`, and the dashboard's **Run** dropdown switches between them (`?run=name` in the URL works too). Live state lives in `runs/live.db`.

---

## How the pieces run (why the site stays up)

Nothing that talks to the AI runs inside the website:

| Process | What it does | Started by |
|---|---|---|
| Dashboard (`trader serve`) | 2 web worker processes; if one dies or stalls, the other answers and a new one is spawned | `ai-trader-dashboard` service (`install-services`); `install-dashboard` on macOS |
| Scheduler (`trader scheduler`) | starts each live check at its time as a separate job | `ai-trader-scheduler` service; launchd on macOS |
| Live checks (`trader live`) | 10:00 / 12:00 / 15:50 ET runs, which call the compute server | the scheduler, the Tools tab, or your terminal |
| Backtests, previews, other buttons | each is its own `python -m trader …` process at lower CPU priority (`nice 10`) | the Tools tab, or your terminal |
| Ollama | the model itself, on the **compute server** | the Ollama app / service there |

A compute server that's slow, asleep or rebooting can't take the site down: the dashboard checks it with
1-second timeouts (cached 15 s), and model calls only ever happen inside jobs.

The databases use SQLite WAL mode, so the dashboard reads while a bot is writing without "database is
locked" errors. The page retries briefly during writes, keeps showing the last good data if a request
fails, and shows a banner if the server is unreachable. It also warns you if the running server is older
than the page (copied new files but didn't restart), with the restart command.

## Dashboard on your network (behind Caddy / VPN)

`dashboard` in the config sets where it listens and who may connect. It listens on the network and
answers only localhost plus the IPs in `dashboard.allow`, which goes in `config.local.yaml`
(yours is set to lectern, 192.168.1.168, the Caddy box):

```bash
python -m trader serve                 # uses config.yaml
python -m trader install-services      # keep it running (systemd / OpenRC / cron); macOS: install-dashboard
```

Command-line `--host/--port/--allow` override the config for a one-off run.

Loopback is always allowed. Any other client gets a 403, and its IP is printed once in the log, so if
you're unsure which address the host sees (NAT in between?), try it and read the log. If the dashboard
runs on lectern itself, Caddy connects from localhost, so the allowlist can stay as it is. The allowlist uses
the real TCP peer, never `X-Forwarded-For`. Put the VPN-only rule in Caddy (`remote_ip` matcher).

## How the money is split (`config.yaml`)

| Sleeve | Default | What it does |
|---|---|---|
| **Core** (safe) | 60% | VTI 40 / BND 25 / SGOV 25 / GLD 10. Rebalances when any holding drifts 5 points off target |
| **Tactical** | 25% | Up to 5 large caps in confirmed uptrends (price > 50-day > 200-day avg), ranked by 3-month momentum. 10% trailing stop; sells on a trend break (see below). After a sale, the same stock can't be bought again for 10 days |
| **Options** | 10% | Long calls in strong uptrends, long puts in confirmed downtrends. 30–60 DTE, at most 8% OTM, at most 3% of the account per trade. Closes at +100%, at −50%, or with 7 days left. Can be switched off, or limited to accounts above a minimum size |
| Cash | 5% | Buffer |

Options are **long only**, so the most you can lose on a trade is the premium you paid. No naked selling, no margin.

### Tactical exits and re-entry (`tactical:` in config.yaml)

The original trend-break rule sold a stock on the **first close below its 50-day average**. Since stocks
are bought right after they climb above that average, many trades were sold days later after dipping a
fraction of a percent under it (whipsaw). The defaults now are:

| Setting | Default | Original rule |
|---|---|---|
| `trend_exit_buffer` | `0.03`: price must be 3% below the 50-day avg | `0` |
| `trend_exit_confirm_days` | `2`: for 2 closes in a row | `1` |
| `reentry_cooldown_days` | `10`: calendar days before rebuying a stock after selling it | `0` |

The 10% trailing stop is unchanged and still catches sharp drops. In the dashboard's backtest form,
**Exit rules → Classic** runs the original rule, so you can compare both on the same dates
(`--exit-rules classic` on the command line).

### Hard risk rules (`risk:` and `options:` in config.yaml)

Checked after the strategy and the AI, before anything is bought; each veto is logged with its reason
in Analysis → Every decision:
- **Daily loss circuit breaker** (`risk.daily_loss_halt: 0.03`): once an account is down 3% on the day,
  no new tactical or option entries (exits and core rebalancing still run). Contributions don't count.
- **Option liquidity** (`max_spread_pct`, `min_open_interest`, `min_volume`): no wide spreads or thin
  contracts. The picker prefers liquid strikes; live chains only (backtests have no open-interest data).
- **No estimated prices** (`require_live_quote`): live option buys need a real bid/ask, so nothing is
  bought on a guessed price when the market is closed (that includes weekend previews).
- **Earnings** (`avoid_earnings`): no option whose life spans the next earnings date (IV crush). Live only.
- **Options need more AI conviction** (`min_ai_confidence: 0.75`) than stock trades.
- **Every model reply is checked against its JSON schema**, even in prompt-only mode. A bad reply gets one
  correction attempt that shows the model its mistakes; if it's still wrong, the AI bot treats it as a reject.

### Reliability

- **Job time limits** (`jobs: max_minutes:` overrides): checks 5 min, live 40, preview 45, research 30.
  A stalled job is stopped and its log says why, so a compute node that drops off Wi-Fi can't hang the
  next check. Backtests have no limit.
- **Each scheduled check runs once per day per account.** It's recorded when it starts, so a check
  that stalled partway can't be re-run into duplicate trades (`--force` overrides).
- **Task routing:** Tools → Compute servers → "Which server does what" (or `compute prefer research
  gamingpc`) sends research, trade reviews or plan write-ups to a preferred node first.

### Turning options off

- `options.enabled: false` never opens options anywhere (existing ones still exit normally).
- `options.min_account: 5000` only opens options once the account is worth at least $5,000.
- **Backtests only:** untick **Trade options** in the backtest form, or `--no-options`, or
  `backtest.options: false`. Simulated option prices in backtests are rough Black-Scholes estimates.

When options are off, the 10% options slice simply stays in cash.

## Where the AI fits, and what it can't do

```
market data ─► algorithm proposes ─► LLM reviews ─► RiskManager ─► PaperBroker
                       │                  │               │
             stops/expiry exits     approve / shrink /   hard limits:
             are MANDATORY: they    reject + reasoning   cash floor, daily trade cap,
             skip the AI                                 per-trade option cap,
                                                         25% drawdown halt
```

- The AI can only **approve, shrink, or reject** a proposal. It can't enlarge a trade or invent one.
- It may suggest **closing** a tactical or options position early. That only reduces risk.
- It **can't block a stop-loss**.
- If Ollama is down or returns bad JSON, every discretionary trade is rejected. Failing safe means doing nothing.
- In backtests, tickers and dates are **anonymized** (`STOCK_3`, relative prices only). Otherwise the model could "remember" that NVDA went up in 2023. Turn this off with `ai.anonymize_in_backtest: false` if you want to see the difference.
- In live mode the model sees real tickers plus the latest yfinance headlines.
- **Reproducible:** trade reviews run at `ai.temperature: 0` with a fixed `ai.seed`, so the same inputs
  give the same verdicts on the same machine and Ollama version.
- **Minimum confidence:** `ai.min_confidence: 0.75` turns any approve or reduce below 0.75 into a reject.
  It's off (`0`) by default because small models rarely give calibrated confidence. Check the
  confidence column in Analysis before picking a number.
- **Calls and puts are judged the same way.** The prompt tells the model that a put in a downtrend is the
  trend-following trade, the same as a call in an uptrend (earlier runs rejected every put).
- In backtests the AI has **no news** (there's no reliable historical archive), so it only sees the same
  numbers the rules use. A backtest tests how it vetoes; forward tests show whether news helps it.

### Every prompt is saved, so models can be compared exactly

With `ai.log_prompts: true` (default) each trade review stores the exact prompt and the raw answer
(`reviews` table, and `prompts.jsonl` in the export zip). **Tools → Compare models on the same reviews**
re-sends those prompts to another installed model:

```bash
python -m trader replay ytd2026-qwen35 --model qwen3:8b          # all reviews
python -m trader replay ytd2026-qwen35 --model gemma4:12b --limit 20
```

It's much faster than a second backtest, and both models see identical inputs. The result shows
how often they agree and how often each verdict held up 20 trading days later: an approve is right
if the trade went its way, and a reject is right if it didn't. The CSV (`runs/exports/replay_*.csv`)
has both models' reasoning side by side. Verdicts are compared as the models gave them, before
`min_confidence` is applied. A replay never changes a run's trades: if the second model had
rejected a trade, later proposals in the real run would have been different.

## Dashboard

Fidelity-style layout: your bots are **accounts** (sidebar on desktop, swipeable chips on a phone).
Pick one to see its balance, today's and total gain/loss, history chart (1W to All, $ or %), sleeve
balances, positions, activity and its latest AI plan. **All accounts** compares the bots against SPY.

- Light/dark: the sun/moon button. It follows your system theme until you pick one.
- Phone-friendly: tables turn into stacked cards, and the chart supports touch scrubbing.
- **Tools tab**: a button for every terminal command (health check, preview, live check, export,
  schedule on/off, backtest, live reset), each showing the matching command. **Running now** shows the
  schedule status and next check, whether Ollama is up, and every running job with a progress bar,
  live log and Stop button. Backtests started from the terminal show up there too. The header's
  "● N running" pill jumps to it. Jobs keep running if the dashboard restarts.
  Terminal equivalents for the schedule: `python -m trader install-schedule --activate` / `uninstall-schedule`.
- Bookmarkable URL options: `?run=live&acct=ai&tab=positions&theme=dark`
  (tabs: summary, positions, activity, plans, analysis, tools).

## Activity & orders

The **Activity** tab lists every order and contribution, grouped by day with the time and which
check placed it (morning / midday / pre-close). You can filter by date range, type, sleeve or symbol,
and the totals bar shows orders, bought, sold, realized P&L, fees and contributions for the filtered
list. Tap any row for the full detail: the order math, cash and position afterwards, why it traded
(algorithm + AI verdict and confidence), the signals at the time, the AI research view on that ticker
then, and how the whole trade turned out. **Download this list** saves the filtered view as a CSV.

## Exporting results

```bash
python -m trader export                    # newest run
python -m trader export live backtest_2023-01-01_2025-12-31
python -m trader export --all
```

This writes `runs/exports/<run>_<timestamp>.zip`, which contains `SUMMARY.md` (performance, AI scorecard,
P&L by sleeve and exit reason, biggest winners and losers, latest plans) plus CSVs of every table.
The dashboard's **Export** button downloads the same zip.

## Reading the results

- **Tiles:** total return, max drawdown, Sharpe, win rate, and realized P&L by sleeve for each bot and SPY.
- **"Did the AI's calls hold up?"** Every discretionary buy is graded on the underlying's move over the next 20 trading days. If the AI helps, its **reject** row should show a worse average move than its **approve** row. If those rows look the same, the AI is adding latency, not judgment.
- **Decisions tab:** the algorithm's rationale, the AI's verdict, confidence and reasoning, whether the trade executed (and what blocked it), and the 20-day outcome.

## Honest caveats

- **Options backtests are approximate.** yfinance has no historical option prices, so backtests price contracts with Black-Scholes, using realized volatility ×1.15 plus a 4% spread. Real implied volatility around earnings is higher. Trust the live paper results more than the backtest for this sleeve.
- Backtests decide on daily closes. Live fills happen at the check's price with 5 bps slippage. Stops are only checked at the three checks, so a crash between checks (or overnight) goes straight through a trailing stop.
- Running 3 checks a day means up to 3 LLM calls a day: about 10–60 s each on an 8B model, which is fine.
- yfinance is an unofficial scraper. It can break or rate-limit. Prices are cached in `data_cache/` for backtests.
- A good backtest on 2023–2025 (a strong bull market) says little about a bear market. Try `--start 2021-11-01 --end 2023-06-01` as a stress test.
- None of this is financial advice. It's a test harness. Before any real money goes in, run it live on paper for months and make sure it beats plain buy-and-hold after the options losses.

## Project layout

```
config.yaml            shared defaults (in git)
config.local.yaml      this machine's overrides (git-ignored; see config.local.example.yaml)
trader/
  data.py              yfinance / synthetic prices, as-of queries (no lookahead)
  options.py           contracts, Black-Scholes, backtest + live option markets
  strategy.py          the algorithm (proposals only)
  llm.py               trade reviewer, prompt, JSON schema, anonymizer
  finnhub.py           Finnhub news + earnings calendar (optional second source, rate-limited)
  screener.py          weekly watchlist screen (index members from Wikipedia, Yahoo prices)
  market_calendar.py   NYSE holidays and early closes (from the exchange's rules)
  timetable.py         the schedule: config.yaml defaults + dashboard edits, each day's actual plan
  compute.py           compute nodes: pairing + key pinning, signed calls, fallback, model lists, status
  risk.py              hard limits
  broker.py            Portfolio, Broker interface, PaperBroker
  webull_broker.py     stub + plan for the Webull MCP later
  engine.py            one step for one bot
  db.py                SQLite logging + 20-day decision scoring
  replay.py            re-send saved AI prompts to another model and compare verdicts
  cli/                 the `python -m trader ...` commands
    __init__.py        argument parser + main()
    common.py          shared helpers: AI reviewer setup, model/compute checks, cash & contribution parsing
    backtest.py        backtest, replay
    live.py            live checks, preview, research refresh, news test, health check, export
    forward.py         forward tests
    nodes.py           compute, models, model
    schedule.py        Linux scheduler service, macOS launchd, install-services
    serve.py           serve, install-dashboard
  schema.py            JSON-schema check applied to every model reply
computenode/           the compute node: copy to each machine with Ollama (signed API, TOFU keys, service installers)
web/
  server.py            FastAPI API (read-only, plus start-backtest / reset-live controls)
  static/index.html    dashboard markup (no build step, no CDN)
  static/css/app.css   styles
  static/js/*.js       page script, split by area (01-core ... 09-wiring); the server joins them in
                       file-name order into one script at /static/app.js, so they share one scope
```
