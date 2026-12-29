# NSE F&O Pattern Scanner - SOP Volume V (15m / 30m winner-pattern engine)

This workflow **replaces** the Volume IV 5-minute scanner. Signals now
come from **closed 15-minute and 30-minute bars** (larger, calmer
timeframes), every signal card carries **five levels - T1 (1:1), T2
(1:2), T3 (1:3), T4 (1:4), T5 (1:5)** - and every setup is graded
against a **pattern library built from the winning trades/signals of
the last 5 trading sessions**, so the system studies what actually won
recently and fires the same signatures today with their measured hit
rates.

Accuracy is anchored on the near targets: the risk engine only accepts
stops whose **T2 (1:2)** distance fits inside 1.25x the stock's daily
ATR, the grade routes patterns by their **T1 hit rate** (winning
buckets trade, failing buckets go to the study channel), and the journal
records T1/T2 hit flags plus the best R reached for every row.

## What changed vs Volume IV

| Volume IV (old) | Volume V (this repo) |
| --- | --- |
| Signals from closed 5-minute bars | Signals from **closed 15m / 30m bars** |
| Four 5m strategies S1-S4 | Four larger-TF logics **P1-P4** (same DNA) |
| Strict single 1:5 target | **T1-T5 levels on every card** + booking plan |
| Auto-tune learner could bench buckets (advisory after the fix) | **Goal routing: winning patterns trade, failing patterns study** - PATTERN-C never fires live; BASE fires only while the library is empty |
| Learner graded only journaled fills | Learner **replays all 5 sessions of bars** - hundreds of graded setups, not just your fills |
| Total data failure = green empty run | **Red run + Telegram "SCANNER DATA FAILURE" alert** |
| yfinance batch download, partial failures possible | Batch + **serial per-symbol sweep** for "database is locked" stragglers |

Kept from Volume IV (unchanged): fill-confirmation gate + slippage log,
10-trade daily cap + one-time stop-trading Telegram, TRACKING self-study
rows (now also the home of failing PATTERN-C setups - study only, never
alerted), six-vote advisory NIFTY regime engine,
-2R/2-loss circuit breaker (advisory), sweep-gap warning, PREP
watchlist, 15:05 auto square-off, automatic journal + daily summary.

## The four setup logics (all on CLOSED bars)

| Logic | Timeframe | What it fires on | Signal window (bar labels) |
| --- | --- | --- | --- |
| P1 | 15m | Opening-range breakout (09:15-09:45 range) with 2x volume, VWAP aligned | 09:45 - 11:00 |
| P2 | 30m | Trend-day pullback to VWAP and rejection, 1.5x volume | 10:45 - 13:00 |
| P3 | 30m | Fresh Supertrend(10,3) flip with volume + VWAP support | 10:15 - 13:00 |
| P4 | 15m | NR7 / inside-day range expansion through yesterday's range | 09:45 - 13:15 |

The stock's own break decides the side - never the index regime.

## The pattern library (how the system learns winners)

Every morning the first LIVE sweep **replays P1-P4 over each of the
last LEARN_DAYS trading sessions** (5 by default, 3-15 via the
`LEARN_DAYS` env var - the tested sweet spot is 5-10), walking the
same closed bars the live scan sees (no look-ahead). For every fired
setup it walks the rest of that session: did the trade reach 1:1 (T1)
before its stop? 1:2? ... 1:5? A setup that reached T1 before its stop
is a **winning pattern**.

Each setup is bucketed by four stable features:

- **logic** (P1-P4) and **side** (LONG/SHORT)
- **phase** - E = signal bar closed by 11:00, M = later
- **gap** - U/D/F = session open vs previous close (>+0.3% / <-0.3%)
- **vwap** - A/B = signal close above/below session VWAP

The bucket statistics (`n`, T1 hits, T2 hits, avg best R) are stored in
`patterns.json` (committed to the repo by the workflow, rebuilt fresh
every day - on Dec 18 it replayed **138 setups from 218 symbols**).

**Closed learning loop:** after the replay, `merge_journal()` folds
the **real outcomes** of past sessions (every `trade_journal.csv` row
of the same window that carries T1Hit..T5Hit + MaxR + its Pattern
bucket key) into the same buckets, with the same weight as the
replayed setups. Today's own rows are always excluded (no
self-fulfilling grades), Volume IV legacy rows without a Pattern key
are skipped, and `patterns.json` is saved BEFORE the merge - so a
cache reload re-merges from the same clean base and never
double-counts. The report header states how many real outcomes were
folded in.

Live setups look up their key in a **4-level ladder** so even a sparse
bucket always yields statistics:

```
exact bucket (n>=3) -> phase bucket (n>=5) -> logic/side (n>=6) -> global
```

and the card prints the matched N-session hit rates, e.g.

```
[NEW][TRADE 2/10] [P4|15m|SHORT][PATTERN-A] POLYCAB @ 7356.5
     SL 7399.0 (0.58%) | qty 4 | risk Rs 170
     T1 7314.0 (1R) | T2 7271.5 (2R) | T3 7229.0 | T4 7186.5 | T5 7144.0
     5-session pattern [exact match, n=6]: T1 hit 83% (5/6) | T2 50% (3/6) | avg best +2.1R
     plan: book 50% at T1, 30% at T2, trail the rest; stop is final
     setup: NR7 15m range expansion
```

**Grades** (they ROUTE signals - the goal split):

- **PATTERN-A** - N-session T1 hit rate >= 60% with n >= 4 (best
  patterns fill the daily budget first, sorted by hit rate)
- **PATTERN-B** - T1 hit rate >= 45% (fires as TRADE)
- **PATTERN-C** - below 45%: a **failing pattern** - it NEVER fires
  live. It is routed to the TRACKING study channel: journaled on a
  retrace, graded (T1Hit..T5Hit + MaxR), folded back into tomorrow's
  library by merge_journal - enhanced learning, no live signal
- **BASE** - no history yet (library empty); fires as TRADE during
  the cold start; once the library holds one setup every signal
  matches some ladder level and BASE disappears by itself

## Repository files

| File | Purpose |
| --- | --- |
| `scanner.py` | The pattern scanner (this system's whole engine) |
| `universe.py` | The 228-name NSE F&O starter universe |
| `requirements.txt` | yfinance / pandas / numpy / requests |
| `.github/workflows/market-sweep.yml` | GitHub Actions workflow (cron + retry + commit) |
| `test_pattern_scanner.py` | Offline test suite: `python test_pattern_scanner.py` |
| `patterns.json` | (auto-created) the daily pattern library, committed each day |
| `state.json` | (auto-created) fired keys, pending signals, regime, cap flags |
| `reports/report_YYYY-MM-DD.md` | Every sweep's report |
| `journal/trade_journal.csv` | One row per CONFIRMED signal (T1-T5, MaxR, hit flags) |
| `journal/daily_summary.csv` | One evolving row per day incl. T1/T2 hit % |
| `journal/slippage_log.csv` | Fired signals that never retraced to the trigger |

## A day in the life (IST)

| Time | Phase | What happens |
| --- | --- | --- |
| 08:30-09:19 | (cron warmup) | exits quickly, nothing to do |
| 09:20-09:29 | PREP | gap movers >= 1.5%, NR7 / inside-day watchlist (P4 candidates) |
| 09:30-13:29 | LIVE | first sweep builds the pattern library (~1-2 min), then P1-P4 fire on closed 15m/30m bars; new signals stop at 13:30 |
| 13:30-15:45 | WRAP | grading only; 15:05 auto square-off + EOD learning snapshot |

## Money rules (unchanged from the SOP)

- Risk Rs 200 per trade (1% of Rs 20,000); stop distance in 0.3%-2.0%
- **Daily cap: 10 TRADE fills.** The 10th fill sends the one-time
  "STOP TRADING for the day" Telegram; after that further setups are
  still detected, fill-gated and journaled as **TRACKING self-study**
  rows (not alerted, not shown as cards) until 13:30 - the learning
  loop never starves.
- **Failing patterns never trade.** A setup whose bucket shows T1 hit
  rate below 45% (n >= 4) is routed to the same TRACKING study
  channel even before the cap - it is journaled, graded and merged
  back into the library, but it is never alerted and never takes a
  trade slot.
- Booking plan on every card: **50% at T1 (1:1), 30% at T2 (1:2)**,
  trail the last 20% towards T3-T5, stop to breakeven once T1 fills.
- Circuit breaker: day P/L <= -2R or 2 straight losses - advisory
  line in the report; manage open positions, consider standing down.
- Fill gate: a signal is journaled only when price retraces to its
  trigger within 0.10%; runaways expire to the slippage log at 15:00.
- Square off by 15:05. Never widen a stop.

## Why the old workflow went silent - and what is different now

1. **Total data failure** (Yahoo blocked / yfinance broken): the old
   scanner printed a message and exited 0 - a GREEN, empty run. Now it
   sends a Telegram "SCANNER DATA FAILURE" alert and exits code 1, so
   the GitHub run turns **RED** and the retry step fires.
2. **Partial data failure**: yfinance 1.x keeps a sqlite cache that
   throws transient `database is locked` errors under parallel batch
   downloads. Every symbol a batch misses is now swept again
   **serially, one by one** (this alone recovered 4-5 symbols per run
   in testing).
3. **A benching learner**: nothing in Volume V can ever block a
   signal. Even with no pattern library at all, every qualifying
   setup fires with BASE grade.
4. **Schedule problems**: see the checklist below - the cron lines
   themselves were and are correct UTC; the usual causes are
   repo-side settings.

## Scheduled runs not firing on GitHub (manual runs work)

1. **Default branch**: the workflow file must live on the DEFAULT
   branch - schedules only fire from there.
2. **Enable the workflow**: repo > Actions > "pattern-sweep" (was
   "market-sweep") > if you see an "Enable workflow" banner, click it.
3. **60-day auto-disable**: GitHub disables schedules in repos with no
   activity for 60 days. This workflow commits its reports every day,
   which counts as activity - but if you disabled it once, re-enable
   it in Actions > pattern-sweep.
4. **Cron is ALWAYS UTC** (IST = UTC+5:30). The shipped lines
   `*/10 3-9 * * 1-5` and `5,15 10 * * 1-5` are correct; do not
   hand-edit them into IST times.
5. **Delays are normal**: GitHub cron is best-effort; isolated 10-20
   minute gaps happen. The scanner self-heals (it reads the IST
   clock) and prints a **Sweep gap** warning when a slot was missed.
6. **Verify**: Actions > pattern-sweep should show a run every 10
   minutes on weekdays. If runs show but reports say "no qualifying
   setups", that is the market - check `data: N/M symbols` in the
   report header (>= 70% is healthy).

## Deployment

### Fresh install

1. Create a new GitHub repo and upload: `scanner.py`, `universe.py`,
   `requirements.txt`, `README.md`, plus `.github/workflows/market-sweep.yml`
   (keep the `.github/workflows/` path exactly).
2. Repo > Settings > Secrets and variables > Actions > add
   `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`.
3. Actions > pattern-sweep > "Run workflow" once manually to prime it.
4. From the next 10-minute slot the scanner runs itself; reports land
   in `reports/`, the journal in `journal/`, the library in
   `patterns.json` - all committed by the workflow.

### Updating an existing Volume IV deployment (what to replace)

Replace exactly **three files**: `scanner.py`,
`.github/workflows/market-sweep.yml`, `requirements.txt`. Add
`test_pattern_scanner.py` if you want the offline tests. Delete
nothing else. Do **not** keep both workflow files - the new
`market-sweep.yml` replaces the old one (same path, so one file
overwrite is enough) and running two workflows would double-alert.

Existing `journal/*.csv` files migrate transparently: old S1-S4 rows
keep their columns, get Mode/Remarks backfilled if missing, and open
rows continue to be graded (their 5R target is interpreted as the T5
level). The first Volume V sweep rebuilds everything else
automatically. `state.json` keys it does not recognize are ignored.

### Updating an existing Volume V deployment later

Replace `scanner.py` (+ `market-sweep.yml` if the workflow changed).
`patterns.json` / `state.json` / journals migrate automatically. If
you ever want to force a fresh library mid-day, run with
`SCANNER_REBUILD_LIBRARY=1`.

## Testing and dry-runs

```bash
python test_pattern_scanner.py          # offline suite, no network (73 checks)

# dry-run a past session on real data (no Telegram without secrets):
SCANNER_FORCE_DATE=2026-12-18 SCANNER_FORCE_TIME=10:05 python scanner.py
SCANNER_TEST_LIMIT=20 python scanner.py            # first 20 symbols only
```

## The knobs (constants at the top of scanner.py)

| Constant | Default | Meaning |
| --- | --- | --- |
| `RISK_RS` | 200 | money risked per signal (1% of Rs 20k) |
| `RR_LEVELS` | (1,2,3,4,5) | the T1-T5 reward multiples |
| `PRIMARY_R` | 2 | accuracy anchor level used in the reach check |
| `REACH_FRAC` | 1.25 | T2 must fit inside 1.25 x ATR(14)% |
| `MIN/MAX_STOP_PCT` | 0.3% / 2.0% | stop width bounds |
| `CAP_TRADES_DAY` | 10 | daily TRADE budget |
| `LEARN_DAYS` | 5 (env var, 3-15) | sessions replayed into the pattern library; set `LEARN_DAYS=10` in the workflow env for a deeper window |
| `LADDER` | 3/5/6/1 | min samples per ladder level |
| `GRADE_A_WR / GRADE_A_N / GRADE_B_WR` | 0.60 / 4 / 0.45 | grade thresholds |
| `FILL_TOL_PCT` | 0.10% | fill-gate retrace tolerance |
| `SWEEP_GAP_WARN_MIN` | 25 | sweep-gap warning threshold |

Data source: Yahoo Finance via the free `yfinance` library (no API
key). Costs ~45 cron firings per day, well inside the free Actions
minutes for private repos (each run takes 1-4 minutes; a cached sweep
is ~50 seconds).
