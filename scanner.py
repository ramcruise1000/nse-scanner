#!/usr/bin/env python3
"""
NSE F&O Pattern Scanner - SOP Volume V (15m / 30m winner-pattern engine)
=========================================================================
Replaces the Volume IV 5-minute scanner. Signals are generated on CLOSED
15-minute and 30-minute bars (larger, calmer timeframes), and every
signal is graded against a PATTERN LIBRARY built from the WINNING
setups of the last LEARN_DAYS trading sessions (5 by default, 3-15 via
the LEARN_DAYS env var, recommended 5-10): the scanner replays its four
setup logics over each of those sessions, folds in the REAL journal
outcomes of the same window (closed learning loop), keeps the setups
that reached at least 1:1 before their stop ("winning patterns"), and
today fires the SAME feature signatures with their measured win rates.

Every signal card carries FIVE levels - T1 (1:1), T2 (1:2), T3 (1:3),
T4 (1:4), T5 (1:5) - because accuracy is anchored on the near targets:
the geometry only accepts stops whose 2R target fits inside a normal
day's range (1.25 x ATR), so T1/T2 carry the higher hit probability.
The journal separately records T1-hit / T2-hit flags and the best R
reached (MaxR) for every row, so the accuracy of each level is measured
every day.

Position sizing (rupee-budgeted, band-controlled):
  qty = risk budget / stop distance, so the FINAL risk per trade lands
  inside RISK_RS +/- RISK_BAND_RS rupees (Rs 60-70 by default at
  CAPITAL_RS 20000; RISK_RS/RISK_BAND_RS/CAPITAL_RS are env-overridable,
  RISK_RS target 65). A share is added only while the added risk stays
  within the band top, the notional never exceeds CAPITAL_RS x MARGIN
  (5x MIS ceiling), and a setup whose stop costs more than the band top
  per single share is skipped, never oversized.

Setup logics (all on CLOSED bars - a bar counts only after it ends):
  P1  15m Opening-Range Breakout (09:15-09:45 range), 09:45-11:00
  P2  30m VWAP pullback continuation on a trend day, 10:45-13:00
  P3  30m Supertrend(10,3) fresh flip, 10:15-13:00
  P4  15m NR7 / Inside-day range expansion, 09:45-13:15

Pattern learning (the core of Volume V):
  * build_library() replays P1-P4 over the last LEARN_DAYS sessions
    (5 by default, 3-15 via the LEARN_DAYS env var, recommended 5-10)
    with the SAME detectors the live scan uses (no look-ahead: at each
    closed bar it only sees bars up to that bar). Entry = signal bar
    close, stop per the logic, then it walks the session's later 15m
    bars: T1..T5 flags + best R reached before the stop. A setup is a
    WINNING pattern if it reached 1:1 (T1) before its stop.
  * merge_journal() then folds the REAL outcomes of the same window
    (trade_journal.csv rows with T1Hit..T5Hit + MaxR, strictly before
    today) into the same buckets - the learning loop is closed on
    actual fills, not just replays.
  * every setup is bucketed by features - logic, side, session phase
    (early/midday), gap direction (up/down/flat), VWAP side - and the
    bucket stats (n, T1 hit rate, T2 hit rate, avg best R) are stored
    in patterns.json (committed by the workflow, rebuilt every day).
  * live setups look up their feature key in a 4-level ladder
    (exact bucket -> phase bucket -> logic/side -> global) and the
    card prints the matched win rates. Grade A = T1 hit rate
    >= 60% with >= 4 samples; B >= 45%; C below; BASE = no history
    yet. Routing follows the goal split: WINNING patterns (A/B)
    fire as live TRADE signals (A fills the daily budget first);
    FAILING patterns (C, measured with >= 4 samples) NEVER fire -
    they are routed to the TRACKING study channel (journaled on a
    retrace, graded, folded back into tomorrow's library by
    merge_journal) and are never alerted. BASE fires only while
    the library is still empty (cold start).

Kept from Volume IV (proven machinery):
  * fill-confirmation gate: a signal is journaled only when price
    retraces to its trigger (within 0.10%); runaways go to
    journal/slippage_log.csv and never pollute the stats
  * daily cap of 10 TRADE fills + one-time "stop trading" Telegram;
    after the cap further setups are still detected and journaled as
    TRACKING self-study rows (fill-gated, not alerted) until 13:30
  * six-vote NIFTY regime engine in the report header (ADVISORY ONLY)
  * -2R / 2-loss circuit breaker computed from TRADE rows (advisory)
  * sweep-gap warning when GitHub cron skips 10-min slots, PREP
    watchlist, WRAP square-off at 15:05, journal + daily summary
  * stop-first-inside-a-bar grading (conservative)

Failure visibility (why the old workflow went silent unnoticed):
  * no stock data at all -> Telegram "SCANNER DATA FAILURE" alert and
    exit code 1, so the GitHub run turns RED instead of green-empty
  * low symbol coverage after 10:30 -> warning line + once-daily
    Telegram data alert
  * patterns.json missing/stale -> library rebuilds inline (signals
    fire with BASE grade meanwhile, never zero signals)

This script runs inside GitHub Actions as a keeper loop: ONE runner per
trading day sweeps every ~5 minutes from 09:15 IST until 15:00 IST and
ALWAYS ends with one guaranteed 15:06 IST square-off sweep, plus
15:35/15:45 IST and 18:05 IST journal-close safety sweeps (Mon-Fri).
It reads the IST clock itself:

  09:20 - 09:29 PREP   -> pre-market watchlist (gaps, NR7/inside names)
  09:30 - 13:29 LIVE   -> pattern scan; new signals stop at 13:30
  13:30 - 15:45 WRAP   -> grading only; 15:05 auto square-off + EOD
                          learning snapshot
  ANY other hour  RECON -> day-end journal reconciliation (evenings,
                          early mornings, weekends, manual dispatches):
                          OPEN rows are graded on their OWN session's
                          bars and force-closed, stranded fill-gate
                          signals are salvaged/expired, daily summaries
                          refreshed. Nothing open -> exits in ~1 s
                          without any network call, so idle RECON
                          passes stay free.
  holidays        -> session phases exit (no fresh market data);
                     RECON still heals the journal at any hour

RECON exists because GitHub's scheduler can skip the 15:35/15:45 close
slots entirely, and a manual dispatch after 15:45 used to answer
"Nothing to do right now" - leaving OPEN rows stranded in the journal
for days (the "it is 5.57pm and the journal is not updated" failure).
Now every off-hours run heals the book instead.

Data source: Yahoo Finance via the free `yfinance` library (no API key).
Test hooks (environment variables):
  SCANNER_FORCE_DATE=YYYY-MM-DD   dry-run a past session
  SCANNER_FORCE_TIME=HH:MM        IST clock override for dry-runs
  SCANNER_TEST_LIMIT=N            scan only the first N symbols
  SCANNER_REBUILD_LIBRARY=1       force a pattern-library rebuild
"""

import os
import csv
import json
import math
import sys
import time
import datetime as dt
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests
import yfinance as yf

from universe import FNO_STOCKS

# ------------------------------------------------------------------
# Trading parameters - the numbers the SOP is built around.
# ------------------------------------------------------------------

def _env_int(name, default, lo, hi):
    """Integer knob from the environment; invalid/absent -> default.
    Same contract as learn_days_from_env(): never raises."""
    raw = os.environ.get(name, "")
    try:
        v = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


CAPITAL_RS    = _env_int("CAPITAL_RS", 20000, 5000, 10000000)  # account size (rupees)
RISK_RS       = _env_int("RISK_RS", 65, 10, 500)  # TARGET risk per trade (rupees)
RISK_BAND_RS  = 5       # final risk must land in RISK_RS +/- this (Rs 60-70)
RR_LEVELS     = (1, 2, 3, 4, 5)   # T1..T5 reward multiples on the card
PRIMARY_R     = 2       # accuracy anchor: T2 must fit a normal day
MIN_STOP_PCT  = 0.003   # stop must be >= 0.3% away (cost floor)
MAX_STOP_PCT  = 0.020   # stop must be <= 2.0% (15m/30m structures)
REACH_FRAC    = 1.25    # PRIMARY_R * risk <= 1.25 x ATR(14)% of price
CAP_TRADES_DAY = 10     # daily trade budget: the 10th TRADE fill stops it
COST_RS       = 60      # estimated round-trip cost per trade (reporting)
MARGIN_MULT   = 5       # SEBI intraday (MIS) leverage ceiling for sizing

# --- pattern library (last-N-sessions winner replay) ---

def learn_days_from_env(default=5):
    """LEARN_DAYS from the environment (LEARN_DAYS env var), clamped
    to 3..15. Invalid/absent values fall back to the default 5."""
    raw = os.environ.get("LEARN_DAYS", "")
    try:
        v = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return max(3, min(15, v))


LEARN_DAYS     = learn_days_from_env()   # sessions replayed (default 5)
LEARN_MIN_BARS = 6      # min closed 15m bars for a session to count
LADDER = (("full", 3), ("phase", 5), ("logic_side", 6), ("global", 1))
GRADE_A_WR  = 0.60      # grade A needs T1 hit rate >= 60% ...
GRADE_A_N   = 4         # ... with at least 4 samples
GRADE_B_WR  = 0.45      # grade B needs T1 hit rate >= 45%

# --- fill-confirmation gate (slippage tracking) ---
FILL_TOL_PCT  = 0.10    # signal must retrace to within 0.10% of trigger
FILL_DEADLINE = dt.time(15, 0)   # unfilled signals expire here

# --- NIFTY regime engine (unchanged from Vol IV, ADVISORY ONLY) ---
REG_MOMO_TH  = 0.0012
REG_MOVE_TH  = 0.002
REG_RETRACE  = 0.5
REG_SCORE_TH = 2
REG_NAME     = {1: "UP", -1: "DOWN", 0: "NEUTRAL"}

# --- cron health ---
SWEEP_GAP_WARN_MIN = 25   # > 2 skipped 10-min slots before the report warns

IST = ZoneInfo("Asia/Kolkata")

STATE_FILE  = "state.json"
PAT_FILE    = "patterns.json"
REPORTS_DIR = "reports"

# ------------------------------------------------------------------
# Small clock helpers
# ------------------------------------------------------------------

def now_ist():
    """Current time in IST (or a forced past session for dry-runs)."""
    force = os.environ.get("SCANNER_FORCE_DATE", "")
    if force:
        d = dt.datetime.strptime(force, "%Y-%m-%d").date()
        hh, mm = map(int, os.environ.get("SCANNER_FORCE_TIME", "12:30").split(":"))
        return dt.datetime(d.year, d.month, d.day, hh, mm, tzinfo=IST)
    return dt.datetime.now(IST)


def phase_of(now):
    """Map the IST clock to a scanner phase.

    PREP/LIVE/WRAP cover the market session BY THE CLOCK; every hour
    outside them is RECON - the day-end journal reconciliation: OPEN
    rows are graded on their own session's bars and force-closed,
    stranded fill-gate signals are salvaged or expired, daily summaries
    refreshed. With nothing open RECON exits in ~1 s without touching
    the network (see reconcile_journal). main() additionally routes
    weekend runs to RECON, so a manual Saturday dispatch heals the book
    instead of fetching a dead market."""
    t = now.time()
    if dt.time(9, 20) <= t < dt.time(9, 30):
        return "PREP"
    if dt.time(9, 30) <= t < dt.time(13, 30):    # signal window ends 13:30
        return "LIVE"
    if dt.time(13, 30) <= t <= dt.time(15, 45):  # cron-delay safety window
        return "WRAP"
    return "RECON"


def sweep_delay_note(prev_hhmm, now):
    """Report-line warning when GitHub's scheduler fired late or skipped
    runs - bars between the missed slots were never scanned, and the
    user should SEE that instead of wondering why a signal is missing."""
    try:
        hh, mm = map(int, str(prev_hhmm).split(":"))
    except ValueError:
        return ""
    prev = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    gap = (now - prev).total_seconds() / 60.0
    if gap <= SWEEP_GAP_WARN_MIN:
        return ""
    missed = int(gap // 10)
    return (f"**Sweep gap detected:** previous sweep {prev_hhmm} IST, this "
            f"one {now:%H:%M} IST - about {missed} x 10-min slot(s) were "
            "skipped or badly delayed by GitHub's scheduler, so bars in "
            "between were never scanned. Isolated delays are normal "
            "(GitHub cron is best-effort); if this appears every day, see "
            "README > 'Scheduled runs not firing on GitHub'.")


# ------------------------------------------------------------------
# Data download (yfinance, batched, with light retry)
# ------------------------------------------------------------------

def _extract_bars(df, chunk):
    """Pick per-symbol frames out of a yf.download result."""
    got = {}
    if df is None or df.empty:
        return got
    for s in chunk:
        try:
            sub = df[s] if isinstance(df.columns, pd.MultiIndex) else df
            sub = sub.dropna(how="all")
            if len(sub):
                got[s] = sub
        except Exception:
            pass
    return got


def fetch(symbols, period, interval):
    """Download OHLCV for a list of Yahoo symbols. Returns {sym: DataFrame}.
    yfinance 1.x keeps a sqlite cache that throws transient 'database
    is locked' errors under parallel batch downloads - exactly the kind
    of silent partial failure that killed the old workflow - so every
    symbol the batch missed is swept again one-by-one, serially."""
    out = {}
    batch = 25
    for i in range(0, len(symbols), batch):
        chunk = symbols[i:i + batch]
        df = pd.DataFrame()
        for attempt in range(1, 4):
            try:
                df = yf.download(chunk, period=period, interval=interval,
                                 group_by="ticker", auto_adjust=False,
                                 progress=False, threads=True)
                break
            except Exception:
                if attempt < 3:
                    time.sleep(3 * attempt)
        got = _extract_bars(df, chunk)
        out.update(got)
        for s in [s for s in chunk if s not in got]:
            try:
                d1 = yf.download([s], period=period, interval=interval,
                                 group_by="ticker", auto_adjust=False,
                                 progress=False, threads=False)
                out.update(_extract_bars(d1, [s]))
            except Exception:
                pass
            time.sleep(0.4)
        time.sleep(1.0)          # be polite to the free API
    return out


def _ist_index(df):
    """DataFrame with a tz-aware DatetimeIndex in IST (copy)."""
    b = df.copy()
    try:
        b.index = b.index.tz_convert(IST)
    except (TypeError, AttributeError):
        pass
    return b.sort_index()


def completed_bars(df, day, now, minutes=15):
    """Bars of one session that have FINISHED by `now` (a 09:15 15-min bar
    covers 09:15-09:30, so it counts as finished from 09:30 onwards)."""
    b = _ist_index(df)
    b = b[[t.date() == day for t in b.index]]
    if minutes:
        b = b[b.index + pd.Timedelta(minutes=minutes) <= now]
    return b.sort_index()


def bars_of_date(df, rdate):
    """All bars (closed - past session) of one date, IST, sorted."""
    b = _ist_index(df)
    b = b[[t.date() == rdate for t in b.index]]
    return b if len(b) else None


def today_open(df, day):
    """Today's opening print, straight off the first bar of the session
    (works in PREP, where the first 15m bar is still forming)."""
    b = _ist_index(df)
    b = b[[t.date() == day for t in b.index]]
    if not len(b):
        return None
    return float(b["Open"].iloc[0])


# ------------------------------------------------------------------
# Indicators
# ------------------------------------------------------------------

def vwap_of(bars):
    """Session VWAP series (typical price weighted by volume). Yahoo's
    intraday INDEX data (^NSEI) carries zero volume, which makes a naive
    VWAP NaN for the whole session - fall back to the unweighted
    expanding mean of typical prices so the regime engine always gets a
    live reference line. Stock bars keep true volume weighting."""
    tp = (bars["High"] + bars["Low"] + bars["Close"]) / 3.0
    if len(bars) and float(bars["Volume"].sum()) <= 0:
        return tp.expanding().mean()
    pv = (tp * bars["Volume"]).cumsum()
    v = bars["Volume"].cumsum()
    v = v.where(v > 0)
    return pv / v


def resample_tf(bars, minutes):
    """Aggregate CLOSED 15-minute bars into complete N-minute bars.
    origin="start" pins the bins to the NSE session (09:15 + k*30m);
    without it pandas would bin on the midnight grid (09:00/09:30),
    which splits the first half hour across two bogus bars. A 30-min
    bin is kept ONLY when both of its 15-min bars are present, so a
    half-formed 30m bar (e.g. 09:45-10:00 seen at 09:55) can never
    leak into the Supertrend / pullback logic."""
    rs = dict(label="left", closed="left", origin="start")
    agg = {"Open": "first", "High": "max", "Low": "min",
           "Close": "last", "Volume": "sum"}
    r = bars.resample(f"{minutes}min", **rs).agg(agg)
    cnt = bars["Close"].resample(f"{minutes}min", **rs).count()
    r = r[cnt == minutes // 15]
    return r.dropna()


def supertrend(df, period=10, mult=3.0):
    """Classic Supertrend. Adds 'st' (line) and 'dir' (1 long, -1 short)."""
    h, l, c = df["High"], df["Low"], df["Close"]
    tr = pd.concat([h - l, (h - c.shift()).abs(), (l - c.shift()).abs()],
                   axis=1).max(axis=1)
    atr = tr.ewm(alpha=1 / period, adjust=False).mean()
    hl2 = (h + l) / 2.0
    bu, bl = hl2 + mult * atr, hl2 - mult * atr
    fbu, fbl = bu.copy(), bl.copy()
    st = pd.Series(index=df.index, dtype=float)
    dr = pd.Series(index=df.index, dtype=int)
    for i in range(len(df)):
        if i == 0:
            st.iloc[i], dr.iloc[i] = fbl.iloc[i], 1
            continue
        fbu.iloc[i] = min(bu.iloc[i], fbu.iloc[i - 1]) if c.iloc[i - 1] <= fbu.iloc[i - 1] else bu.iloc[i]
        fbl.iloc[i] = max(bl.iloc[i], fbl.iloc[i - 1]) if c.iloc[i - 1] >= fbl.iloc[i - 1] else bl.iloc[i]
        if st.iloc[i - 1] == fbu.iloc[i - 1]:
            st.iloc[i] = fbl.iloc[i] if c.iloc[i] > fbu.iloc[i] else fbu.iloc[i]
        else:
            st.iloc[i] = fbu.iloc[i] if c.iloc[i] < fbl.iloc[i] else fbl.iloc[i]
        dr.iloc[i] = 1 if st.iloc[i] == fbl.iloc[i] else -1
    out = df.copy()
    out["st"], out["dir"] = st, dr
    return out

# ------------------------------------------------------------------
# NIFTY intraday regime engine (unchanged from Volume IV) - six votes,
# each -1/0/+1, recomputed on every sweep from completed 5-minute bars.
# ADVISORY ONLY: printed in the report header and stamped into journal
# Remarks for audit, but it never blocks a side.
# ------------------------------------------------------------------

def regime_votes(nb, nv):
    """The six -1/0/+1 votes. nb = completed 5-min NIFTY bars,
    nv = their session VWAP series."""
    closes = nb["Close"].astype(float)
    n, c = len(nb), float(nb["Close"].iloc[-1])
    v = {}

    vw = float(nv.iloc[-1])
    v["vwap"] = 0 if math.isnan(vw) else (1 if c > vw else -1 if c < vw else 0)

    op = float(nb["Open"].iloc[0])
    v["open"] = 1 if c > op else -1 if c < op else 0

    v["struct"] = 0
    if n >= 12:
        w1, w0 = nb.iloc[-6:], nb.iloc[-12:-6]
        hh = float(w1["High"].max()) > float(w0["High"].max())
        hl = float(w1["Low"].min()) > float(w0["Low"].min())
        lh = float(w1["High"].max()) < float(w0["High"].max())
        ll = float(w1["Low"].min()) < float(w0["Low"].min())
        if hh and hl:
            v["struct"] = 1
        elif lh and ll:
            v["struct"] = -1

    v["momo"] = 0
    if n >= 13:
        roc = c / float(closes.iloc[-13]) - 1.0
        if roc > REG_MOMO_TH:
            v["momo"] = 1
        elif roc < -REG_MOMO_TH:
            v["momo"] = -1

    v["retrace"] = 0
    lo, hi = float(nb["Low"].min()), float(nb["High"].max())
    if op > 0:
        drop = (op - lo) / op
        if drop >= REG_MOVE_TH and (c - lo) / (op - lo) >= REG_RETRACE:
            v["retrace"] += 1          # fell hard, then recovered the move
        rise = (hi - op) / op
        if rise >= REG_MOVE_TH and (hi - c) / (hi - op) >= REG_RETRACE:
            v["retrace"] -= 1          # rallied hard, then gave it back

    v["reclaim"] = 0
    if n >= 13:
        d = (closes - nv.astype(float)).dropna()
        w = d.iloc[-13:].values
        if len(w) >= 2:                      # all-NaN VWAP guard
            up = [i for i in range(1, len(w)) if w[i - 1] <= 0 < w[i]]
            dn = [i for i in range(1, len(w)) if w[i - 1] >= 0 > w[i]]
            if w[-1] > 0 and up and (not dn or up[-1] > dn[-1]):
                v["reclaim"] = 1           # reclaimed VWAP inside the last hour
            elif w[-1] < 0 and dn and (not up or dn[-1] > up[-1]):
                v["reclaim"] = -1         # lost VWAP inside the last hour
    return v


def nifty_regime(nb, nv, day):
    """Composite intraday regime. Returns (side, score, report line).
    side: +1 UP, -1 DOWN, 0 NEUTRAL - ADVISORY ONLY, never a gate."""
    if nb is None or len(nb) == 0:
        return 0, 0, "NIFTY regime: NA (no index bars)"
    votes = regime_votes(nb, nv)
    score = sum(votes.values())
    raw = 1 if score >= REG_SCORE_TH else (-1 if score <= -REG_SCORE_TH else 0)
    prev = load_regime(day)
    if prev == "UP" and score >= REG_SCORE_TH - 1:
        side = 1
    elif prev == "DOWN" and score <= -(REG_SCORE_TH - 1):
        side = -1
    else:
        side = raw
    save_regime(day, REG_NAME[side])
    vv = " ".join(f"{k}{'+' if x > 0 else '-' if x < 0 else '0'}"
                  for k, x in votes.items())
    held = "  [held]" if side != raw else ""
    line = (f"NIFTY regime: {REG_NAME[side]} (score {score:+d}; votes {vv})"
            f"{held}  -  advisory only, never blocks a side")
    return side, score, line


def load_regime(day):
    try:
        with open(STATE_FILE) as f:
            st = json.load(f)
        if st.get("date") == str(day):
            return st.get("regime")
    except (OSError, ValueError):
        pass
    return None


def save_regime(day, name):
    st = load_state(day)
    if st.get("regime") != name:
        st["regime"] = name
        try:
            with open(STATE_FILE, "w") as f:
                json.dump(st, f)
        except OSError:
            pass


def atr_pct_daily(daily, n=14):
    """ATR(n) of the daily series as a fraction of the last close."""
    if len(daily) < n + 1:
        return None
    h, l, c = daily["High"], daily["Low"], daily["Close"]
    tr = pd.concat([h - l, (h - c.shift()).abs(), (l - c.shift()).abs()],
                   axis=1).max(axis=1).dropna()
    atr = tr.tail(n).mean()
    return float(atr / c.iloc[-1]) if c.iloc[-1] > 0 else None


def yesterday_flags(daily):
    """NR7 / inside-day flags + key levels for the LAST CLOSED session."""
    d = daily.copy()
    try:
        d.index = d.index.tz_localize(None)
    except (TypeError, AttributeError):
        pass
    if len(d) < 8:
        return None
    rng = d["High"] - d["Low"]
    y = d.iloc[-1]
    p = d.iloc[-2]
    return {
        "prev_close": float(y["Close"]),
        "prev_high": float(y["High"]),
        "prev_low": float(y["Low"]),
        "nr7": bool(rng.iloc[-1] == rng.tail(7).min()),
        "inside": bool(y["High"] < p["High"] and y["Low"] > p["Low"]),
    }


def session_ctx(daily, upto_date):
    """Daily context (prev-close, NR7/inside, ATR%) as seen on the morning
    of `upto_date`: only sessions STRICTLY before that date are used."""
    if daily is None:
        return None
    d = daily.copy()
    try:
        idx = pd.to_datetime(d.index)
        try:
            idx = idx.tz_localize(None)
        except (TypeError, AttributeError):
            pass
        d = d[[t.date() < upto_date for t in idx]]
    except (TypeError, AttributeError):
        pass
    f = yesterday_flags(d) if len(d) >= 8 else None
    if not f:
        return None
    f["apct"] = atr_pct_daily(d)
    return f


# ------------------------------------------------------------------
# Risk engine - five levels per signal, anchored on the near targets.
# Guard-rails: stop width in [0.3%, 2.0%]; T2 (PRIMARY_R) must fit
# inside REACH_FRAC x the daily ATR so the accuracy anchor (1:2) has
# realistic fuel; qty from RISK_RS with the MIS margin ceiling.
# ------------------------------------------------------------------

def risk_math(entry, stop, side, apct):
    """Turn an entry/stop idea into a sized 5-level signal, or None if
    it breaks any guard-rail. Returns entry/stop/qty + t1..t5.
    Sizing: qty targets RISK_RS rupees of risk; the band step-up adds a
    share only while the risk stays <= RISK_RS + RISK_BAND_RS, so the
    final risk lands inside the Rs 60-70 band (at defaults)."""
    if entry <= 0:
        return None
    d = abs(entry - stop)
    dpct = d / entry
    if dpct < MIN_STOP_PCT - 1e-9 or dpct > MAX_STOP_PCT + 1e-9:
        return None                       # too tight (costs) or too wide
    if apct and PRIMARY_R * d > REACH_FRAC * apct * entry + 1e-9:
        return None                       # T2 does not fit a normal day
    qty = int(RISK_RS // d)               # floor(risk budget / stop dist)
    if qty * d < RISK_RS - RISK_BAND_RS and (qty + 1) * d <= RISK_RS + RISK_BAND_RS:
        qty += 1                           # step up INTO the band, never past it
    qty = min(qty, int((CAPITAL_RS * MARGIN_MULT) // entry))  # notional ceiling
    if qty < 1:
        return None                        # 1 share would cost > band top -> skip
    sign = 1.0 if side == "LONG" else -1.0
    r = {"entry": round(entry, 2), "stop": round(stop, 2),
         "qty": qty, "risk_rs": round(qty * d),
         "stop_pct": round(100 * d / entry, 2)}
    for k in RR_LEVELS:
        r[f"t{k}"] = round(entry + sign * k * d, 2)
    r["reward_rs"] = round(qty * abs(r["t5"] - entry))
    return r


# ------------------------------------------------------------------
# The four setup detectors. Each takes the CLOSED 15m bars of the
# session so far (b) and returns a signal dict or None. P2/P3 resample
# to 30m internally (complete bins only). The stock's own break decides
# the side - never the index regime.
# ------------------------------------------------------------------

def sig_p1(sym, b, vwap, apct):
    """P1: 15m close beyond the 09:15-09:45 opening range with volume.
    Signal bars 09:45-11:00 (the first two 15m bars ARE the range)."""
    orb = b[b.index.time < dt.time(9, 45)]
    if len(orb) < 2:
        return None
    oh, ol = float(orb["High"].max()), float(orb["Low"].min())
    if oh <= 0 or not (0.004 <= (oh - ol) / oh <= 0.02):
        return None                       # degenerate range
    t0 = b.index[-1].time()
    if not (dt.time(9, 45) <= t0 <= dt.time(11, 0)):
        return None
    c = float(b["Close"].iloc[-1])
    vw = float(vwap.iloc[-1]) if not math.isnan(vwap.iloc[-1]) else None
    vol = float(b["Volume"].iloc[-1])
    avg_vol = float(b["Volume"].mean()) or 1.0
    if vw is None:
        return None
    long_ok = c > oh and c > vw and vol >= 2.0 * avg_vol
    short_ok = c < ol and c < vw and vol >= 2.0 * avg_vol
    if long_ok:
        r = risk_math(c, ol, "LONG", apct)
    elif short_ok:
        r = risk_math(c, oh, "SHORT", apct)
    else:
        return None
    return make_signal("P1", sym, r, "15m ORB break, 2x volume, VWAP aligned",
                       "15m")


def sig_p2(sym, b, vwap, ctx, apct):
    """P2: trend day (gap vs prev close) pulls back to VWAP on a closed
    30m bar and reclaims it. Signal bars 10:45-13:00 (30m labels)."""
    b30 = resample_tf(b, 30)
    t0 = b30.index[-1].time() if len(b30) else None
    if t0 is None or not (dt.time(10, 45) <= t0 <= dt.time(13, 0)) \
            or len(b30) < 5:
        return None
    c = float(b30["Close"].iloc[-1])
    vw = float(vwap.iloc[-1])
    if math.isnan(vw):
        return None
    vol = float(b30["Volume"].iloc[-1])
    avg_vol = float(b30["Volume"].mean()) or 1.0
    if vol < 1.5 * avg_vol:
        return None
    open_px = float(b["Open"].iloc[0])
    # VWAP at each 30m bar's CLOSE = the 15m VWAP value of the bar that
    # ends the 30m bin (label + 15 min). CRITICAL: after reindexing, the
    # index must be mapped BACK to the bin labels, otherwise the
    # b30["Close"] > v30 comparison below compares differently-labelled
    # series and RAISES "Can only compare identically-labeled Series
    # objects" - the live loop swallows that, and P2 silently never
    # fires again (the zero-signal bug of December 2026).
    v30 = vwap.reindex(b30.index + pd.Timedelta(minutes=15)).ffill()
    v30.index = b30.index
    if open_px >= 1.002 * ctx["prev_close"]:          # trend-UP day
        if (b30["Close"] > v30).mean() < 0.7:
            return None
        touched = float(b30["Low"].iloc[-1]) <= vw and c > vw
        if not touched:
            return None
        stop = min(float(b30["Low"].iloc[-2:].min()), c * (1 - MIN_STOP_PCT))
        r = risk_math(c, stop, "LONG", apct)
    elif open_px <= 0.998 * ctx["prev_close"]:        # trend-DOWN day
        if (b30["Close"] < v30).mean() < 0.7:
            return None
        touched = float(b30["High"].iloc[-1]) >= vw and c < vw
        if not touched:
            return None
        stop = max(float(b30["High"].iloc[-2:].max()), c * (1 + MIN_STOP_PCT))
        r = risk_math(c, stop, "SHORT", apct)
    else:
        return None
    return make_signal("P2", sym, r, "30m VWAP pullback rejection on trend day",
                       "30m")


def sig_p3(sym, b, vwap, apct):
    """P3: fresh 30m Supertrend(10,3) flip with volume and VWAP support.
    Signal bars 10:15-13:00 (30m labels). Stop = the nearer of the ST
    line and the flip candle's extreme, floored at the 0.3% boundary."""
    b30 = resample_tf(b, 30)
    t0 = b30.index[-1].time() if len(b30) else None
    if t0 is None or not (dt.time(10, 15) <= t0 <= dt.time(13, 0)) \
            or len(b30) < 5:
        return None
    st = supertrend(b30)
    if len(st) < 4:
        return None
    d = st["dir"]
    flips = np.flatnonzero(np.diff(d.values) != 0)
    if len(flips) == 0 or (len(d) - 1 - flips[-1]) > 2:
        return None                       # flip must be fresh (<= 3 bars)
    flip_bar = st.iloc[flips[-1] + 1]     # the first candle of the new trend
    c = float(b["Close"].iloc[-1])
    vw = float(vwap.iloc[-1])
    if math.isnan(vw):
        return None
    vol = float(b30["Volume"].iloc[-1])
    avg_vol = float(b30["Volume"].mean()) or 1.0
    if vol < 1.5 * avg_vol:
        return None
    if d.iloc[-1] == 1 and c > vw:
        nearer = max(float(st["st"].iloc[-1]), float(flip_bar["Low"]))
        stop = min(nearer, c * (1 - MIN_STOP_PCT))
        r = risk_math(c, stop, "LONG", apct)
    elif d.iloc[-1] == -1 and c < vw:
        nearer = min(float(st["st"].iloc[-1]), float(flip_bar["High"]))
        stop = max(nearer, c * (1 + MIN_STOP_PCT))
        r = risk_math(c, stop, "SHORT", apct)
    else:
        return None
    return make_signal("P3", sym, r, "Supertrend(10,3) 30m flip + volume",
                       "30m")


def sig_p4(sym, b, vwap, ctx, apct):
    """P4: NR7 / inside-day expansion breakout through yesterday's
    range on a closed 15m bar. Signal bars 09:45-13:15."""
    if not (ctx["nr7"] or ctx["inside"]):
        return None
    t0 = b.index[-1].time()
    if not (dt.time(9, 45) <= t0 <= dt.time(13, 15)):
        return None
    c = float(b["Close"].iloc[-1])
    vw = float(vwap.iloc[-1])
    if math.isnan(vw):
        return None
    vol = float(b["Volume"].iloc[-1])
    avg_vol = float(b["Volume"].mean()) or 1.0
    if vol < 1.5 * avg_vol:
        return None
    bar_lo = float(b["Low"].iloc[-1])
    bar_hi = float(b["High"].iloc[-1])
    if c > ctx["prev_high"] and c > vw:
        stop = min(bar_lo, c * (1 - MIN_STOP_PCT))
        r = risk_math(c, stop, "LONG", apct)
    elif c < ctx["prev_low"] and c < vw:
        stop = max(bar_hi, c * (1 + MIN_STOP_PCT))
        r = risk_math(c, stop, "SHORT", apct)
    else:
        return None
    trig = "NR7" if ctx["nr7"] else "Inside-day"
    return make_signal("P4", sym, r, trig + " 15m range expansion", "15m")


def make_signal(sid, sym, r, why, tf):
    if r is None:
        return None
    side = "LONG" if r["t5"] > r["entry"] else "SHORT"
    r.update({"strategy": sid, "symbol": sym.replace(".NS", ""), "why": why,
              "tf": tf, "key": f"{sym}|{sid}|{side}"})
    return r

# ------------------------------------------------------------------
# Pattern learning - the heart of Volume V.
#
# build_library() replays the four detectors over each of the last
# LEARN_DAYS sessions, walking the SAME closed bars the live scan sees
# (no look-ahead), and grades every fired setup against the rest of
# that session: did it reach T1 (1:1) before the stop? T2? ... T5?
# A setup that reached T1 before its stop is a WINNING pattern.
#
# Each setup is bucketed by four cheap, stable features:
#   logic  P1..P4        side  LONG/SHORT
#   phase  E = signal bar <= 11:00, M = later
#   gap    U/D/F  session open vs prev close (>+0.3% / <-0.3% / flat)
#   vwap   A/B    signal close above / below session VWAP
# Bucket key = logic|side|phase|gap|vwap  (96 possible buckets).
#
# Live setups look up their key in a 4-level ladder so even a sparse
# bucket always yields statistics (exact -> phase -> logic/side ->
# global). The grade ROUTES the signals: A/B (winning patterns) fill
# the daily budget, best first; C (failing patterns) goes to the
# TRACKING study channel - journaled, graded, never alerted; BASE
# fires only while the library is empty (cold start).
# ------------------------------------------------------------------

def gap_bucket(open_px, prev_close):
    """U / D / F - the session's opening gap vs the previous close."""
    if not prev_close or prev_close <= 0:
        return "F"
    g = open_px / prev_close - 1.0
    if g > 0.003:
        return "U"
    if g < -0.003:
        return "D"
    return "F"


def setup_features(sig, b, vwap, ctx):
    """Feature bucket of one fired setup (live or replayed)."""
    t0 = b.index[-1].time()
    phase = "E" if t0 <= dt.time(11, 0) else "M"
    gap = gap_bucket(float(b["Open"].iloc[0]), ctx["prev_close"])
    c = float(b["Close"].iloc[-1])
    vw = float(vwap.iloc[-1]) if not math.isnan(vwap.iloc[-1]) else c
    side = "LONG" if sig["t5"] > sig["entry"] else "SHORT"
    vwap_pos = "A" if c >= vw else "B"
    return {"phase": phase, "gap": gap, "vwap": vwap_pos,
            "key": f"{sig['strategy']}|{side}|{phase}|{gap}|{vwap_pos}"}


def simulate_outcome(entry, stop, side, fut):
    """Walk the session's later 15m bars for one replayed setup.
    Stop-first inside a bar (conservative, like the live journal).
    Returns {'max_r', 't1'..'t5'} - tK True iff T k was reached before
    the stop; max_r = best R reached before the stop (capped at 5)."""
    r = abs(entry - stop) or 1e-9
    max_r, flags = 0.0, {f"t{k}": False for k in RR_LEVELS}
    for _, br in fut.iterrows():
        hi, lo = float(br["High"]), float(br["Low"])
        if side == "LONG":
            if lo <= stop:                       # stop first in the bar
                return {"max_r": max_r, **flags}
            fav = (hi - entry) / r
        else:
            if hi >= stop:
                return {"max_r": max_r, **flags}
            fav = (entry - lo) / r
        if fav > max_r:
            max_r = min(fav, float(RR_LEVELS[-1]))
        for k in RR_LEVELS:
            if fav >= k - 1e-9:
                flags[f"t{k}"] = True
    return {"max_r": max_r, **flags}


def _agg(rows):
    """Bucket statistics: n, T1..T5 hit counts, sum of best-R."""
    st = {"n": len(rows), "sum_maxr": 0.0}
    for k in RR_LEVELS:
        st[f"t{k}"] = 0
    for row in rows:
        for k in RR_LEVELS:
            if row[f"t{k}"]:
                st[f"t{k}"] += 1
        st["sum_maxr"] += row["max_r"]
    return st


def build_library(intra, daily, day, log=print):
    """Replay P1-P4 over the last LEARN_DAYS sessions and bucket the
    results. `intra` = 15m bars (about a month), `daily` = 3m daily
    bars. Returns the library dict (also the shape stored in
    patterns.json)."""
    # candidate sessions: weekdays present in the 15m data before today,
    # with enough symbol coverage to be real trading days
    cover = {}
    for s, df in intra.items():
        try:
            dates = {t.date() for t in df.index}
        except (TypeError, AttributeError):
            continue
        for d in dates:
            if d < day:
                cover[d] = cover.get(d, 0) + 1
    thr = max(1, min(max(1, len(intra)),
                     math.ceil(0.3 * max(1, len(intra)))))
    sessions = sorted(d for d, c in cover.items() if c >= thr)[-LEARN_DAYS:]

    rows = []
    syms = sorted(intra)
    for si, s in enumerate(syms):
        if si and si % 40 == 0:
            log(f"  library: replayed {si}/{len(syms)} symbols "
                f"({len(rows)} setups so far)")
        df = intra[s]
        dly = daily.get(s)
        for D in sessions:
            barsD = bars_of_date(df, D)
            if barsD is None or len(barsD) < LEARN_MIN_BARS:
                continue
            ctxD = session_ctx(dly, D)
            if not ctxD:
                continue
            seen = set()          # first fire per (logic, side) per session
            for i in range(len(barsD)):
                t = barsD.index[i]
                if not (dt.time(9, 45) <= t.time() <= dt.time(13, 15)):
                    continue
                sl = barsD.iloc[:i + 1]
                if float(sl["Volume"].sum()) <= 0:
                    continue
                vw = vwap_of(sl)
                for fn, args in ((sig_p1, (sl, vw, ctxD["apct"])),
                                 (sig_p2, (sl, vw, ctxD, ctxD["apct"])),
                                 (sig_p3, (sl, vw, ctxD["apct"])),
                                 (sig_p4, (sl, vw, ctxD, ctxD["apct"]))):
                    try:
                        sig = fn(s, *args)
                    except Exception:
                        sig = None
                    if not sig:
                        continue
                    side = "LONG" if sig["t5"] > sig["entry"] else "SHORT"
                    k = (sig["strategy"], side)
                    if k in seen:
                        continue
                    seen.add(k)
                    fut = barsD.iloc[i + 1:]
                    if not len(fut):
                        continue
                    out = simulate_outcome(sig["entry"], sig["stop"],
                                           side, fut)
                    feat = setup_features(sig, sl, vw, ctxD)
                    rows.append({"logic": sig["strategy"], "side": side,
                                **feat, **out})
    rows = _with_group_keys(rows)
    lib = {"built_for": str(day), "sessions": [str(d) for d in sessions],
           "n_setups": len(rows), "global": _agg(rows),
           "logic_side": {}, "phase": {}, "full": {}}

    def group(field, target):
        g = {}
        for row in rows:
            g.setdefault(row[field], []).append(row)
        for k, v in g.items():
            target[k] = _agg(v)

    group("lskey", lib["logic_side"])
    group("pkey", lib["phase"])
    group("key", lib["full"])
    return lib


def _with_group_keys(rows):
    """Attach the ladder group keys to each replay row (helper used
    inside build_library)."""
    for row in rows:
        logic, side = row["logic"], row["side"]
        row["lskey"] = f"{logic}|{side}"
        row["pkey"] = f"{logic}|{side}|{row['phase']}"
    return rows


def save_library(lib, day):
    try:
        with open(PAT_FILE, "w") as f:
            json.dump(lib, f)
    except OSError:
        pass


def load_library(day):
    """Today's cached library, or None (the caller then rebuilds or
    falls back to BASE-grade signals - never silence)."""
    try:
        with open(PAT_FILE) as f:
            lib = json.load(f)
        if lib.get("built_for") == str(day) and lib.get("global", {}).get("n"):
            return lib
    except (OSError, ValueError, AttributeError):
        pass
    return None


def merge_journal(lib, tj_rows, day, log=print):
    """Close the learning loop: fold the REAL outcomes of past sessions
    (trade_journal.csv rows with Pattern + T1Hit..T5Hit + MaxR) into
    the library's bucket stats, with the same weight as replayed
    setups.

    Rules:
      * only rows STRICTLY BEFORE today (today's own rows describe
        signals the scanner is currently firing - using them would be
        self-fulfilling),
      * only v5 rows that carry a full 5-field Pattern bucket key
        ("P4|SHORT|M|F|B"); legacy Volume IV rows have no Pattern
        column and are skipped,
      * blend is idempotent per run: patterns.json is always saved
        BEFORE the merge, so a reload re-merges from the same clean
        base and never double-counts.
    Returns the number of journal rows folded in (also stored in
    lib["journal_rows"] - in memory only, never persisted)."""
    if not lib or not tj_rows:
        return 0
    day_s = str(day)
    used = 0
    for r in tj_rows:
        if r.get("Date") == day_s or not (r.get("Date") or "").strip():
            continue
        if r.get("Date", "") >= day_s:
            continue
        key = (r.get("Pattern") or "").strip()
        parts = key.split("|")
        if len(parts) != 5:
            continue
        try:
            max_r = float(r.get("MaxR") or 0.0)
        except (TypeError, ValueError):
            max_r = 0.0
        hits = {f"t{k}": 1 if r.get(f"T{k}Hit") == "Y" else 0
                for k in RR_LEVELS}
        lskey = "|".join(parts[:2])
        pkey = "|".join(parts[:3])
        for field, k in (("full", key), ("phase", pkey),
                         ("logic_side", lskey), ("global", None)):
            if field == "global":
                st = lib.setdefault("global", {"n": 0, "sum_maxr": 0.0,
                                               **{f"t{x}": 0
                                                  for x in RR_LEVELS}})
            else:
                st = (lib.setdefault(field, {})
                      .setdefault(k, {"n": 0, "sum_maxr": 0.0,
                                      **{f"t{x}": 0 for x in RR_LEVELS}}))
            st["n"] += 1
            st["sum_maxr"] += max_r
            for kk, vv in hits.items():
                st[kk] += vv
        used += 1
    lib["journal_rows"] = used
    if used:
        log(f"pattern library: merged {used} real journal outcome(s) "
            f"from sessions before {day_s} (closed learning loop)")
    return used


def pattern_grade(lib, logic, side, feat):
    """Ladder lookup for one live setup. Returns a dict with the grade
    (PATTERN-A / PATTERN-B / PATTERN-C / BASE), the ladder level used,
    sample size n, T1/T2 hit rates and avg best R. The grade routes:
    A/B trade, C goes to the study channel, BASE = cold start."""
    base = {"grade": "BASE", "level": "none", "n": 0, "wr1": 0.0,
            "wr2": 0.0, "t1w": 0, "t2w": 0, "avg_maxr": 0.0}
    if not lib or not lib.get("global", {}).get("n"):
        return base
    keys = [("full", f"{logic}|{side}|{feat['phase']}|{feat['gap']}|"
                    f"{feat['vwap']}", "exact"),
            ("phase", f"{logic}|{side}|{feat['phase']}", "phase"),
            ("logic_side", f"{logic}|{side}", "logic"),
            ("global", "*", "global")]
    stat, level = None, "none"
    for field, key, lvl in keys:
        st = lib.get(field, {}).get(key) if field != "global" \
            else lib.get("global")
        if st and st.get("n", 0) >= min_n_for(field):
            stat, level = st, lvl
            break
    if stat is None:
        return base
    n = int(stat["n"])
    t1w, t2w = int(stat["t1"]), int(stat["t2"])
    wr1, wr2 = t1w / n, t2w / n
    avg = float(stat["sum_maxr"]) / n
    if wr1 >= GRADE_A_WR and n >= GRADE_A_N:
        grade = "PATTERN-A"
    elif wr1 >= GRADE_B_WR:
        grade = "PATTERN-B"
    else:
        grade = "PATTERN-C"
    return {"grade": grade, "level": level, "n": n, "wr1": wr1,
            "wr2": wr2, "t1w": t1w, "t2w": t2w, "avg_maxr": avg}


def min_n_for(field):
    """Ladder minimum samples per level (full -> global)."""
    return dict(LADDER).get(field, 1)


def library_status_lines(lib):
    """Header block: what the library knows right now."""
    if not lib or not lib.get("global", {}).get("n"):
        return [f"Pattern library: EMPTY - signals fire with BASE grade "
                f"(no {LEARN_DAYS}-session history yet, nothing is "
                f"blocked)."]
    g = lib["global"]
    n = int(g["n"])
    wr1 = 100.0 * g["t1"] / n
    wr2 = 100.0 * g["t2"] / n
    ses = ", ".join(lib.get("sessions", []))
    out = [f"Pattern library: {n} setups replayed from the last "
           f"{len(lib.get('sessions', []))} sessions ({ses}) - "
           f"global T1 hit {wr1:.0f}% / T2 hit {wr2:.0f}%.",
           f"Grades: A = {LEARN_DAYS}-session T1 hit rate >= "
           f"{100 * GRADE_A_WR:.0f}% (n>={GRADE_A_N}), B >= "
           f"{100 * GRADE_B_WR:.0f}%, C below, BASE = no history. "
           f"Routing: A/B fire as TRADE; C is a failing pattern - study "
           f"only (TRACKING, never alerted); BASE = library empty."]
    jr = lib.get("journal_rows") or 0
    if jr:
        out.append(f"Closed learning loop: stats include {jr} real "
                   f"journal outcome(s) from past sessions.")
    return out


def top_pattern_lines(lib, limit=8):
    """Best-fed buckets for the report (EOD learning snapshot)."""
    if not lib or not lib.get("full"):
        return []
    items = sorted(lib["full"].items(),
                   key=lambda kv: (-kv[1]["n"], kv[0]))[:limit]
    out = []
    for k, st in items:
        n = int(st["n"])
        wr1 = 100.0 * st["t1"] / n
        wr2 = 100.0 * st["t2"] / n
        avg = st["sum_maxr"] / n
        out.append(f"  {k:<22} n={n:<3} T1 {wr1:5.1f}%  T2 {wr2:5.1f}%  "
                   f"avg best {avg:+.2f}R")
    return out

# ------------------------------------------------------------------
# Trade journal - journal/trade_journal.csv + journal/daily_summary.csv
# Volume V grading: every row carries T1..T5, and while it is OPEN the
# scanner walks completed 15m bars from the fill and records
#   * which levels were touched before the stop (T1Hit..T5Hit)
#   * the best R reached before the stop / square-off (MaxR)
#   * the exit: STOP_HIT (-1R), T5_HIT (+5R) or the 15:05 EOD_SQUAREOFF
# A row's Result stays MONEY-based (WIN iff PnL_R > 0); the T1/T2
# accuracy of the signal is read from the T1Hit/T2Hit/MaxR columns.
# Stop is always checked first inside one bar (conservative).
# ------------------------------------------------------------------

JOURNAL_DIR = "journal"
TJ_FILE = os.path.join(JOURNAL_DIR, "trade_journal.csv")
DS_FILE = os.path.join(JOURNAL_DIR, "daily_summary.csv")
SLIP_FILE = os.path.join(JOURNAL_DIR, "slippage_log.csv")
DAILY_LOSS_R = 2.0        # circuit breaker: day P/L that trips the breaker
LOSS_STREAK_TRIP = 2      # circuit breaker: consecutive losses that trip it
RR_LABEL = "1:1-1:5"
SQUAREOFF_GATE = dt.time(15, 5)   # WRAP keeps grading until 15:05 IST
REMARK_EXIT_LABELS = {"STOP_HIT": "STOP HIT", "T5_HIT": "T5 HIT",
                      "EOD_SQUAREOFF": "AUTO SQUARE-OFF"}

TJ_COLS = ("TradeID", "Date", "SignalTime", "Symbol", "Direction", "Setup",
           "Timeframe", "Pattern", "Grade", "Entry", "StopLoss", "Target",
           "T1", "T2", "T3", "T4", "T5", "Qty", "RiskPerShare", "RiskAmt",
           "RewardAmt", "RR", "Status", "Mode", "ExitPrice", "ExitTime",
           "ExitReason", "Result", "PnL_R", "PnL_Amt", "MaxR",
           "T1Hit", "T2Hit", "T3Hit", "T4Hit", "T5Hit", "UpdatedAt",
           "Remarks", "Notes")
DS_COLS = ("Date", "Trades", "Tracking", "Wins", "Losses", "Flats", "Open",
           "WinRatePct", "T1HitPct", "T2HitPct", "AvgMaxR", "NetR",
           "NetPnlAmt", "BreakerTripped", "DayVerdict", "Notes")
SLIP_COLS = ("Date", "SignalTime", "Symbol", "Direction", "Setup",
             "Trigger", "BestRunPct", "ExpiredAt", "Outcome", "Mode",
             "Notes")
SETUP_NAMES = {"P1": "P1_ORB_15M", "P2": "P2_VWAP_30M",
               "P3": "P3_SUPERTREND_30M", "P4": "P4_NR7_15M"}


def read_csv_rows(path):
    try:
        with open(path, newline="", encoding="utf-8") as f:
            return [dict(r) for r in csv.DictReader(f)]
    except (OSError, UnicodeDecodeError):
        return []


def normalize_modes(rows):
    """Journal rows written before the Mode column existed were all real
    trades - stamp them TRADE so the cap/breaker math stays correct."""
    for r in rows:
        if not r.get("Mode"):
            r["Mode"] = "TRADE"
    return rows


def write_csv_rows(path, cols, rows):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(cols), extrasaction="ignore",
                           restval="")
        w.writeheader()
        for r in rows:
            w.writerow({c: r.get(c, "") for c in cols})
    os.replace(tmp, path)


def _fmt_signed(v, dp):
    if abs(v) < 0.5 * 10 ** (-dp):
        return f"{0:.{dp}f}"
    return f"{v:+.{dp}f}" if v > 0 else f"{v:.{dp}f}"


def _f(v, default=0.0):
    """float() on possibly-empty CSV cell (hand-edited or legacy rows)."""
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def unique_trade_id(rows, day, sym, side):
    base = f"{day:%Y%m%d}-{sym}-{side}"
    existing = {r.get("TradeID", "") for r in rows}
    tid, n = base, 2
    while tid in existing:
        tid = f"{base}-{n}"
        n += 1
    return tid


def entry_remark(entry, signal_time, regime=""):
    txt = f"Entry triggered @ {entry} at {signal_time} IST"
    if regime:
        txt += f" | {regime}"
    return txt


def exit_remark(reason, px, exit_time, pnl_r):
    label = REMARK_EXIT_LABELS.get(reason, reason)
    return f"{label} @ {px} at {exit_time} IST ({pnl_r:+.2f}R)"


def backfill_remarks(rows):
    """Rebuild the Remarks narrative for rows written by an older journal
    version (idempotent)."""
    n = 0
    for r in rows:
        if r.get("Remarks") or not r.get("Entry"):
            continue
        txt = entry_remark(r["Entry"], r.get("SignalTime") or "?")
        if r.get("Status") == "CLOSED" and r.get("ExitPrice"):
            reason = r.get("ExitReason") or "EXIT"
            label = REMARK_EXIT_LABELS.get(reason, reason)
            try:
                pnl = f" ({float(r['PnL_R']):+.2f}R)" if r.get("PnL_R") else ""
            except ValueError:
                pnl = ""
            txt += (f"; {label} @ {r['ExitPrice']} at "
                    f"{r.get('ExitTime') or '?'} IST{pnl}")
        r["Remarks"] = txt
        n += 1
    return n


def signal_to_row(sig, day, now, trade_id):
    """Turn a fired signal into an OPEN journal row (T5 = farthest level,
    RewardAmt = the full 5R; T1..T5 columns carry every level)."""
    side = "LONG" if sig["t5"] > sig["entry"] else "SHORT"
    rps = round(abs(sig["entry"] - sig["stop"]), 2)
    qty = int(sig["qty"])
    return {
        "TradeID": trade_id,
        "Date": str(day),
        "SignalTime": f"{now:%H:%M}",
        "Symbol": sig["symbol"],
        "Direction": side,
        "Setup": SETUP_NAMES.get(sig["strategy"], sig["strategy"]),
        "Timeframe": sig.get("tf", ""),
        "Pattern": sig.get("pattern", ""),
        "Grade": sig.get("grade", ""),
        "Entry": f"{sig['entry']:.2f}",
        "StopLoss": f"{sig['stop']:.2f}",
        "Target": f"{sig['t5']:.2f}",
        "T1": f"{sig['t1']:.2f}", "T2": f"{sig['t2']:.2f}",
        "T3": f"{sig['t3']:.2f}", "T4": f"{sig['t4']:.2f}",
        "T5": f"{sig['t5']:.2f}",
        "Qty": qty,
        "RiskPerShare": f"{rps:.2f}",
        "RiskAmt": f"{qty * rps:.2f}",
        "RewardAmt": f"{qty * abs(sig['t5'] - sig['entry']):.2f}",
        "RR": RR_LABEL,
        "Status": "OPEN",
        "Mode": sig.get("mode", "TRADE"),
        "ExitPrice": "", "ExitTime": "", "ExitReason": "",
        "Result": "", "PnL_R": "", "PnL_Amt": "",
        "MaxR": "", "T1Hit": "", "T2Hit": "", "T3Hit": "", "T4Hit": "",
        "T5Hit": "",
        "UpdatedAt": f"{now:%Y-%m-%d %H:%M:%S}",
        "Remarks": entry_remark(f"{sig['entry']:.2f}", f"{now:%H:%M}",
                                sig.get("regime", "")),
        "Notes": sig.get("why", ""),
    }


def close_row(row, px, exit_time, reason, now, max_r=0.0, flags=None,
             remark_note=""):
    """Grade one row at an exit price. flags = dict with t1..t5 booleans
    collected before the exit; they become the T1Hit..T5Hit columns."""
    flags = flags or {}
    sign = 1.0 if row["Direction"] == "LONG" else -1.0
    entry = float(row["Entry"])
    rps = float(row["RiskPerShare"]) or 1e-9
    qty = int(float(row["Qty"]))
    pnl_r = round(sign * (px - entry) / rps, 3)
    row["Status"] = "CLOSED"
    row["ExitPrice"] = f"{px:.2f}"
    row["ExitTime"] = exit_time
    row["ExitReason"] = reason
    row["PnL_R"] = f"{pnl_r:.3f}"
    row["PnL_Amt"] = f"{round(sign * (px - entry) * qty, 2):.2f}"
    row["Result"] = ("WIN" if pnl_r > 0.0005
                     else ("LOSS" if pnl_r < -0.0005 else "FLAT"))
    row["MaxR"] = f"{max_r:.2f}"
    for k in RR_LEVELS:
        row[f"T{k}Hit"] = "Y" if flags.get(f"t{k}") else "N"
    row["UpdatedAt"] = f"{now:%Y-%m-%d %H:%M:%S}"
    base = row.get("Remarks") or entry_remark(
        row.get("Entry", ""), row.get("SignalTime") or "?")
    tail = f" ({remark_note})" if remark_note else ""
    row["Remarks"] = f"{base}; {exit_remark(reason, f'{px:.2f}', exit_time, pnl_r)}{tail}"


def grade_walk(row, bb):
    """Walk completed 15m bars for an OPEN row from its fill onwards.
    Stop-first inside a bar (conservative); T5 closes the row at +5R.
    Returns (exit | None, max_r, flags) where exit = (px, ts, reason).
    The partial max_r/flags are usable for an EOD square-off."""
    entry, stop = float(row["Entry"]), float(row["StopLoss"])
    side = row["Direction"]
    r = abs(entry - stop) or 1e-9
    max_r = 0.0
    flags = {f"t{k}": False for k in RR_LEVELS}
    for ts, br in bb.iterrows():
        hi, lo = float(br["High"]), float(br["Low"])
        if side == "LONG":
            if lo <= stop:
                return (stop, ts, "STOP_HIT"), max_r, flags
            fav = (hi - entry) / r
        else:
            if hi >= stop:
                return (stop, ts, "STOP_HIT"), max_r, flags
            fav = (entry - lo) / r
        if fav > max_r:
            max_r = min(fav, float(RR_LEVELS[-1]))
        for k in RR_LEVELS:
            if fav >= k - 1e-9:
                flags[f"t{k}"] = True
        if flags["t5"]:
            px = entry + r * RR_LEVELS[-1] * (1 if side == "LONG" else -1)
            return (px, ts, "T5_HIT"), max_r, flags
    return None, max_r, flags


def _signal_dt(row):
    try:
        hh, mm = map(int, str(row.get("SignalTime", "9:15")).split(":"))
    except ValueError:
        hh, mm = 9, 15
    return dt.time(hh, mm)


def _intraday_for_date(intra, sym, rdate):
    """One past session's 15-minute bars for a symbol, or None."""
    if not intra:
        return None
    raw = intra.get(sym)
    if raw is None or not len(raw):
        return None
    return bars_of_date(raw, dt.date.fromisoformat(rdate)) \
        if len(rdate) == 10 and "-" in rdate else None


def monitor_journal(rows, bars, daily, day, now, intra=None):
    """Grade OPEN rows. Today's rows are checked against completed 15-min
    bars every sweep; rows stranded from earlier sessions are re-graded
    on THAT DATE's own 15-minute bars, and only fall back to the daily
    candle once the intraday history has expired. Returns
    (graded_today, stale_closed)."""
    graded = stale = 0
    for row in rows:
        if row.get("Status") != "OPEN":
            continue
        rdate = row.get("Date", "")
        sym = row.get("Symbol", "") + ".NS"
        if rdate == str(day):
            b = bars.get(sym)
            if b is None or not len(b):
                continue
            bb = b[[t.time() >= _signal_dt(row) for t in b.index]]
            hit, max_r, flags = grade_walk(row, bb)
            if hit:
                close_row(row, hit[0], f"{hit[1]:%H:%M}", hit[2], now,
                          max_r=max_r, flags=flags)
                graded += 1
        else:
            px, reason, tlabel, note = None, None, None, ""
            max_r, flags = 0.0, {}
            b15 = _intraday_for_date(intra, sym, rdate)
            if b15 is not None and len(b15):
                bb = b15[[t.time() >= _signal_dt(row) for t in b15.index]]
                hit, max_r, flags = grade_walk(row, bb)
                if hit:
                    px, reason, tlabel = hit[0], hit[2], f"{hit[1]:%H:%M}"
                else:
                    px = float(b15["Close"].iloc[-1])
                    reason = "EOD_SQUAREOFF"
                    tlabel = f"{b15.index[-1]:%H:%M}"
                note = ""
            if px is None:
                d = daily.get(sym)
                if d is not None and len(d):
                    idx = pd.to_datetime(d.index)
                    try:
                        idx = idx.tz_localize(None)
                    except (TypeError, AttributeError):
                        pass
                    d2 = d[[str(t.date()) == rdate for t in idx]]
                    if len(d2):
                        r = d2.iloc[-1]
                        sl = float(row["StopLoss"])
                        sign = 1.0 if row["Direction"] == "LONG" else -1.0
                        entry = float(row["Entry"])
                        rps = float(row["RiskPerShare"]) or 1e-9
                        hi, lo = float(r["High"]), float(r["Low"])
                        if (sign == 1 and lo <= sl) or (sign == -1 and hi >= sl):
                            px, reason = sl, "STOP_HIT"
                        else:
                            px, reason = float(r["Close"]), "EOD_SQUAREOFF"
                            fav = (hi - entry) / rps if sign == 1 \
                                else (entry - lo) / rps
                            max_r = min(max(fav, 0.0), float(RR_LEVELS[-1]))
                            for k in RR_LEVELS:
                                flags[f"t{k}"] = fav >= k - 1e-9
                        note = "graded on daily candle"
                if px is None:              # no data at all: scratch flat
                    px, reason = float(row["Entry"]), "EOD_SQUAREOFF"
                tlabel = "15:05"
            close_row(row, px, tlabel, reason, now, max_r=max_r,
                      flags=flags, remark_note=note)
            stale += 1
    return graded, stale


def force_close_eod(rows, bars, daily, day, now):
    """WRAP sweep: close every OPEN row of today at the last traded price,
    stamping the best R and level flags collected up to that point."""
    closed = 0
    for row in rows:
        if row.get("Status") != "OPEN" or row.get("Date") != str(day):
            continue
        sym = row.get("Symbol", "") + ".NS"
        px, tlabel, max_r, flags = None, None, 0.0, {}
        b = bars.get(sym)
        if b is not None and len(b):
            bb = b[[t.time() >= _signal_dt(row) for t in b.index]]
            hit, max_r, flags = grade_walk(row, bb)
            px = hit[0] if hit else float(b["Close"].iloc[-1])
            tlabel = f"{b.index[-1]:%H:%M}"
        else:
            d = daily.get(sym)
            if d is not None and len(d):
                idx = pd.to_datetime(d.index)
                try:
                    idx = idx.tz_localize(None)
                except (TypeError, AttributeError):
                    pass
                d2 = d[[t.date() == day for t in idx]]
                if len(d2):
                    px = float(d2.iloc[-1]["Close"])
        if px is None:
            px = float(row["Entry"])
        close_row(row, px, tlabel or "15:05", "EOD_SQUAREOFF", now,
                  max_r=max_r, flags=flags)
        closed += 1
    return closed


def breaker_state(rows, day):
    """Circuit breaker computed from CLOSED TRADE rows only (tracking
    rows are accuracy data, not money). Triggers: day P/L <= -2R, or 2
    consecutive losses. ADVISORY ONLY in Volume V - it is printed, it
    never benches a signal. Returns (tripped, note)."""
    todays = sorted([r for r in rows
                     if r.get("Date") == str(day)
                     and r.get("Status") == "CLOSED"
                     and r.get("Mode", "TRADE") == "TRADE"],
                    key=lambda r: r.get("ExitTime") or "")
    realized = sum(_f(r.get("PnL_R")) for r in todays)
    streak = 0
    for r in reversed(todays):
        if r.get("Result") == "LOSS":
            streak += 1
        else:
            break
    parts = []
    if realized <= -DAILY_LOSS_R - 1e-9:
        parts.append(f"day limit -{DAILY_LOSS_R:g}R")
    if streak >= LOSS_STREAK_TRIP:
        parts.append(f"{streak}-loss streak")
    if parts:
        return True, "circuit breaker: " + " / ".join(parts)
    return False, ""


def _accuracy(todays):
    """(t1_pct, t2_pct, avg_maxr, n) over CLOSED rows, all modes - the
    signal-accuracy lab (T1 = 1:1 reached before the stop)."""
    closed = [r for r in todays if r.get("Status") == "CLOSED"]
    if not closed:
        return None
    n = len(closed)
    t1 = sum(1 for r in closed if r.get("T1Hit") == "Y")
    t2 = sum(1 for r in closed if r.get("T2Hit") == "Y")
    try:
        avg = sum(_f(r.get("MaxR")) for r in closed) / n
    except (ValueError, ZeroDivisionError):
        avg = 0.0
    return 100.0 * t1 / n, 100.0 * t2 / n, avg, n


def upsert_daily_summary(ds_rows, tj_rows, day):
    """One evolving row per day. Trades = TRADE-mode rows (the real
    book); TRACKING rows are the accuracy lab. T1HitPct/T2HitPct/AvgMaxR
    measure SIGNAL accuracy across all graded rows of the day."""
    todays = [r for r in tj_rows if r.get("Date") == str(day)]
    trades = [r for r in todays if r.get("Mode", "TRADE") == "TRADE"]
    tracks = [r for r in todays if r.get("Mode", "TRADE") == "TRACKING"]
    closed = [r for r in trades if r.get("Status") == "CLOSED"]
    wins = sum(1 for r in closed if r.get("Result") == "WIN")
    losses = sum(1 for r in closed if r.get("Result") == "LOSS")
    flats = sum(1 for r in closed if r.get("Result") == "FLAT")
    netr = round(sum(_f(r.get("PnL_R")) for r in closed), 3)
    netamt = round(sum(_f(r.get("PnL_Amt")) for r in closed), 2)
    wr = round(100.0 * wins / len(closed), 1) if closed else 0.0
    acc = _accuracy(todays)
    t1p, t2p, avgr = (f"{acc[0]:.1f}", f"{acc[1]:.1f}",
                      f"{acc[2]:.2f}") if acc else ("", "", "")
    tripped, note = breaker_state(tj_rows, day)
    tclosed = [r for r in tracks if r.get("Status") == "CLOSED"]
    tw = sum(1 for r in tclosed if r.get("Result") == "WIN")
    tnet = round(sum(_f(r.get("PnL_R")) for r in tclosed), 3)
    notes = note if tripped else ""
    if tracks:
        lab = (f"tracking lab {len(tclosed)} graded ({tw}W/"
               f"{len(tclosed) - tw}L, {_fmt_signed(tnet, 2)}R)")
        notes = f"{notes}; {lab}" if notes else lab
    if not todays and not notes:
        notes = "no qualifying setups today"
    row = {"Date": str(day), "Trades": len(trades), "Tracking": len(tracks),
           "Wins": wins, "Losses": losses, "Flats": flats,
           "Open": len(trades) - len(closed),
           "WinRatePct": f"{wr:.1f}", "T1HitPct": t1p, "T2HitPct": t2p,
           "AvgMaxR": avgr, "NetR": _fmt_signed(netr, 3),
           "NetPnlAmt": _fmt_signed(netamt, 2),
           "BreakerTripped": "YES" if tripped else "NO",
           "DayVerdict": "FAILED" if tripped else "PASSED",
           "Notes": notes}
    for i, r in enumerate(ds_rows):
        if r.get("Date") == str(day):
            ds_rows[i] = row
            break
    else:
        ds_rows.append(row)
    ds_rows.sort(key=lambda r: r.get("Date", ""))


def refresh_summaries(ds_rows, tj_rows, day, before_status,
                      include_day=True):
    """Upsert daily_summary.csv for `day` AND for every date whose rows
    changed status since `before_status` was captured - a stale OPEN
    row graded on its own earlier session must refresh THAT date's
    summary row, which otherwise kept showing 'Open: N' forever - then
    heal any journaled date whose summary row went missing (a day
    whose sweeps were all skipped leaves no summary at all).
    include_day=False (RECON on a non-trading day) skips the empty
    'no qualifying setups' row for a day the market never ran."""
    dates = {str(day)} if include_day else set()
    for i, r in enumerate(tj_rows):
        if i < len(before_status) and before_status[i] != r.get("Status"):
            dates.add(r.get("Date") or "")
    dates.discard("")
    for d in sorted(dates):
        try:
            upsert_daily_summary(ds_rows, tj_rows, dt.date.fromisoformat(d))
        except ValueError:
            pass
    have = {r.get("Date") for r in ds_rows}
    missing = {r.get("Date") for r in tj_rows if r.get("Date")} - have
    for d in sorted(missing):
        try:
            upsert_daily_summary(ds_rows, tj_rows, dt.date.fromisoformat(d))
        except ValueError:
            pass


def journal_status(rows, day, tripped, bnote, pending_n=0, slip_n=0):
    """Short journal block appended to every live-scan report."""
    todays = [r for r in rows if r.get("Date") == str(day)]
    trades = [r for r in todays if r.get("Mode", "TRADE") == "TRADE"]
    tracks = [r for r in todays if r.get("Mode", "TRADE") == "TRACKING"]
    closed = [r for r in trades if r.get("Status") == "CLOSED"]
    open_n = len(trades) - len(closed)
    wins = sum(1 for r in closed if r.get("Result") == "WIN")
    losses = sum(1 for r in closed if r.get("Result") == "LOSS")
    netr = sum(_f(r.get("PnL_R")) for r in closed)
    line = (f"Journal today: {len(trades)}/{CAP_TRADES_DAY} trades | "
            f"tracking {len(tracks)} | open {open_n} | "
            f"closed {len(closed)} ({wins}W/{losses}L) | "
            f"day P/L {_fmt_signed(netr, 3)}R | "
            f"fill gate: {pending_n} pending | slippage {slip_n}")
    acc = _accuracy(todays)
    if acc:
        line += (f" | signal accuracy: T1 hit {acc[0]:.0f}% "
                 f"({acc[3]} graded), T2 {acc[1]:.0f}%, "
                 f"avg best {acc[2]:+.2f}R")
    if trades_taken_today(rows, day) >= CAP_TRADES_DAY:
        line += " | TRADE CAP: trading stopped for today"
    if tripped:
        line += " | BREAKER: " + bnote
    return [line]


def journal_lines(rows, day, tripped, bnote):
    """Detailed per-row block for the WRAP report."""
    todays = [r for r in rows if r.get("Date") == str(day)]
    if not todays:
        return ["No signals fired today - nothing to journal."]
    trades = [r for r in todays if r.get("Mode", "TRADE") == "TRADE"]
    tracks = [r for r in todays if r.get("Mode", "TRADE") == "TRACKING"]
    out = [f"Journaled today: {len(trades)} trade(s) + {len(tracks)} "
           "tracking row(s) (accuracy lab)."]
    for r in todays:
        mode = r.get("Mode", "TRADE")
        if r.get("Status") == "CLOSED":
            out.append(f"  {r['TradeID']} [{mode}] {r.get('Timeframe','')}: "
                       f"entry {r['Entry']} -> exit {r['ExitPrice']} | "
                       f"{r['Result']} {r['PnL_R']}R ({r['ExitReason']}) | "
                       f"best {r.get('MaxR','?')}R | "
                       f"T1 {r.get('T1Hit','?')} T2 {r.get('T2Hit','?')}")
        else:
            out.append(f"  {r['TradeID']} [{mode}] {r.get('Timeframe','')}: "
                       f"entry {r['Entry']} | still OPEN")
    closed = [r for r in trades if r.get("Status") == "CLOSED"]
    netr = sum(_f(r.get("PnL_R")) for r in closed)
    tclosed = [r for r in tracks if r.get("Status") == "CLOSED"]
    tnetr = sum(_f(r.get("PnL_R")) for r in tclosed)
    out.append(f"Trade P/L: {_fmt_signed(netr, 3)}R "
               f"({len(closed)}/{CAP_TRADES_DAY} budget used) | tracking "
               f"net {_fmt_signed(tnetr, 3)}R | breaker: "
               + (f"YES ({bnote})" if tripped else "no"))
    return out


# ------------------------------------------------------------------
# Fill-confirmation gate + slippage log (unchanged mechanics from Vol IV:
# a signal becomes a journal row only when price retraces to its trigger
# within 0.10%; runaways expire to the slippage log at 15:00).
# ------------------------------------------------------------------

def load_state(day):
    try:
        with open(STATE_FILE) as f:
            st = json.load(f)
        if st.get("date") == str(day):
            return st
    except (OSError, ValueError):
        pass
    return {"date": str(day), "fired": {}}


def load_state_raw():
    """state.json exactly as stored, WITHOUT the day reset. RECON uses
    it to salvage fill-gate signals stranded from any session - the
    normal load_state would silently wipe them at the day change."""
    try:
        with open(STATE_FILE) as f:
            st = json.load(f)
        if isinstance(st, dict):
            return st
    except (OSError, ValueError):
        pass
    return {"date": "", "fired": {}}


def save_state(st):
    try:
        with open(STATE_FILE, "w") as fh:
            json.dump(st, fh)
    except OSError:
        pass


def pending_new(sig, day, now):
    """A fired signal awaiting fill confirmation (state.json 'pending')."""
    return {"date": str(day), "time": f"{now:%H:%M}", "sig": sig, "best": 0.0}


def check_pending(pend, bars, day, now):
    """The fill-confirmation gate, run on every LIVE/WRAP sweep BEFORE the
    journal grading. Mutates pend in place; returns (filled, slipped)."""
    tol = FILL_TOL_PCT / 100.0
    filled, slipped, keep = [], [], []
    for p in pend:
        sig = p["sig"]
        e = float(sig["entry"])
        b = bars.get(sig["symbol"] + ".NS")
        touch = None
        if b is not None and len(b):
            try:
                hh, mm = map(int, p["time"].split(":"))
            except ValueError:
                hh, mm = 9, 15
            w = b[[t.time() >= dt.time(hh, mm) for t in b.index]]
            if len(w):
                if sig["t5"] > sig["entry"]:               # LONG
                    p["best"] = max(p.get("best", 0.0),
                                    100.0 * (float(w["High"].max()) - e) / e)
                    hit = w[w["Low"] <= e * (1 + tol)]
                else:                                      # SHORT
                    p["best"] = max(p.get("best", 0.0),
                                    100.0 * (e - float(w["Low"].min())) / e)
                    hit = w[w["High"] >= e * (1 - tol)]
                if len(hit):
                    touch = f"{hit.index[0]:%H:%M}"
        if touch is not None:
            p["fill_time"] = touch
            filled.append(p)
        elif now.time() >= FILL_DEADLINE:
            p["expired"] = f"{now:%H:%M}"
            slipped.append(p)
        else:
            keep.append(p)
    pend[:] = keep
    return filled, slipped


def fill_to_row(p, day, now, trade_id):
    """Journal row for a signal that CONFIRMED by retracing to its trigger.
    SignalTime becomes the fill bar time, so grading starts at the fill."""
    sig = p["sig"]
    row = signal_to_row(sig, day, now, trade_id)
    ft = p.get("fill_time") or f"{now:%H:%M}"
    row["SignalTime"] = ft
    row["UpdatedAt"] = f"{now:%Y-%m-%d %H:%M:%S}"
    row["Remarks"] = (f"Entry triggered @ {sig['entry']:.2f} at {ft} IST "
                      f"(signal fired {p['time']}; filled on retrace to trigger)")
    if sig.get("regime"):
        row["Remarks"] += f" | {sig['regime']}"
    if row.get("Mode") == "TRACKING":
        why = sig.get("mode_why") or "not tradeable"
        row["Remarks"] += f" | TRACKING ({why}) - accuracy data, do not take"
    return row


def slip_to_row(p, day, now):
    """Slippage-log row: a fired signal that never retraced to its trigger,
    so it was never really takeable at the signal price."""
    sig = p["sig"]
    side = "LONG" if sig["t5"] > sig["entry"] else "SHORT"
    return {"Date": str(day), "SignalTime": p["time"],
            "Symbol": sig["symbol"], "Direction": side,
            "Setup": SETUP_NAMES.get(sig["strategy"], sig["strategy"]),
            "Trigger": f"{sig['entry']:.2f}",
            "BestRunPct": f"{p.get('best', 0.0):.2f}",
            "ExpiredAt": p.get("expired", f"{now:%H:%M}"),
            "Outcome": "SLIPPAGE (never retraced to trigger)",
            "Mode": sig.get("mode", "TRADE"),
            "Notes": sig.get("why", "") +
                     (f" | {sig['regime']}" if sig.get("regime") else "")}


# ------------------------------------------------------------------
# RECON - the day-end journal reconciliation.
#
# Runs at ANY hour outside 09:20-15:45 IST (evenings, early mornings,
# weekends, manual dispatches). Without it, a day whose close sweeps
# GitHub skipped left OPEN rows stranded for days, and a manual
# dispatch after hours answered "Nothing to do right now" - the
# "it is 5.57pm and the journal is not updated" failure. RECON makes
# every off-hours run heal the book:
#   1. cheap pre-check: no OPEN rows and no stranded fill-gate
#      signals -> exit in ~1 s, no network, no Telegram;
#   2. salvage state.json pendings from ANY session: entries that DID
#      retrace become journal rows (deduped), never-retraced entries
#      go to the slippage log - instead of being silently dropped by
#      the next day's state reset;
#   3. grade every OPEN row on its OWN session's completed 15m bars
#      (stale rows included), then force-close whatever is still open
#      at the last traded price (ExitReason=EOD_SQUAREOFF);
#   4. refresh daily_summary.csv for today, every touched date and
#      every date that lost its summary row;
#   5. ONE Telegram recap when rows actually closed.
# Idempotent: the next pass finds nothing open and exits in ~1 s.
# ------------------------------------------------------------------

def reconcile_journal(day, now):
    """RECON phase body. Returns the number of journal rows closed."""
    tj_rows = normalize_modes(read_csv_rows(TJ_FILE))
    backfill_remarks(tj_rows)
    ds_rows = read_csv_rows(DS_FILE)
    slip_rows = normalize_modes(read_csv_rows(SLIP_FILE))
    state = load_state_raw()
    pend = state.get("pending") or []
    pend_n = len(pend)
    open_rows = [r for r in tj_rows if r.get("Status") == "OPEN"]
    if not open_rows and not pend:
        print(f"RECON {now:%Y-%m-%d %H:%M} IST: nothing open, nothing "
              "pending - journal already clean. Exiting (~1 s, no fetch).")
        return 0
    before = [r.get("Status") for r in tj_rows]
    print(f"RECON {now:%Y-%m-%d %H:%M} IST: healing {len(open_rows)} "
          f"OPEN row(s) + {pend_n} stranded fill-gate signal(s)")

    # ---- 2. salvage stranded fill-gate signals (any session) ----
    known_fills = {(r.get("Date"), r.get("Symbol"), r.get("Direction"),
                    r.get("SignalTime")) for r in tj_rows}
    salvaged = expired = 0
    for p in pend:
        sig = p.get("sig") or {}
        if not sig:
            continue
        try:
            pday = dt.date.fromisoformat(str(p.get("date")))
        except (TypeError, ValueError):
            pday = day
        side = "LONG" if sig.get("t5", 0) > sig.get("entry", 0) else "SHORT"
        if p.get("fill_time"):
            key = (str(pday), sig.get("symbol"), side, p.get("fill_time"))
            if key not in known_fills:      # crash before the journal write
                tid = unique_trade_id(tj_rows, pday,
                                      sig.get("symbol", ""), side)
                tj_rows.append(fill_to_row(p, pday, now, tid))
                salvaged += 1
        else:
            slip_rows.append(slip_to_row(dict(p, expired=f"{now:%H:%M}"),
                                         pday, now))
            expired += 1
    if salvaged or expired:
        save_state({"date": str(day), "fired": {}})
        print(f"RECON: salvaged {salvaged} retrace-confirmed fill(s) into "
              f"the journal, expired {expired} never-retraced signal(s) "
              "to the slippage log")

    # ---- 3. grade + force-close (bypasses the holiday guard: rows are
    #         graded on their OWN dates, not on today's market) ----
    uni = [s + ".NS" for s in FNO_STOCKS]
    limit = int(os.environ.get("SCANNER_TEST_LIMIT", "0") or 0)
    if limit:
        uni = uni[:limit]
    intra = fetch(uni, "1mo", "15m")
    daily = fetch(uni, "3mo", "1d")
    if not intra and not daily:
        msg = (f"SCANNER DATA FAILURE ({now:%d-%b-%Y %H:%M} IST, RECON): "
               "no stock data returned - OPEN journal rows left untouched; "
               "they will be retried on the next sweep.")
        print(msg)
        send_telegram(msg)
        sys.exit(1)
    bars = {}
    for s in intra:
        b = completed_bars(intra[s], day, now, minutes=15)
        if len(b) >= 3 and float(b["Volume"].sum()) > 0:
            bars[s] = b
    graded, stale = monitor_journal(tj_rows, bars, daily, day, now,
                                    intra=intra)
    auto_closed = force_close_eod(tj_rows, bars, daily, day, now)
    closed_n = graded + stale + auto_closed
    if closed_n:
        print(f"RECON: closed {closed_n} row(s) (graded on bars "
              f"{graded}, stranded-from-earlier-sessions {stale}, "
              f"square-off {auto_closed})")

    # ---- 4. persist + refresh every touched day's summary ----
    refresh_summaries(ds_rows, tj_rows, day, before,
                      include_day=any(r.get("Date") == str(day)
                                      for r in tj_rows))
    write_csv_rows(TJ_FILE, TJ_COLS, tj_rows)
    write_csv_rows(DS_FILE, DS_COLS, ds_rows)
    write_csv_rows(SLIP_FILE, SLIP_COLS, slip_rows)

    # ---- 5. report + ONE Telegram recap ----
    lines = [f"# NSE F&O Pattern Scanner - EOD RECONCILIATION - "
             f"{day:%d %b %Y} {now:%H:%M} IST", ""]
    lines.append(f"Found {len(open_rows)} OPEN row(s) + {pend_n} stranded "
                 "fill-gate signal(s) when this pass started.")
    if salvaged:
        lines.append(f"Fill gate: {salvaged} signal(s) that DID retrace "
                     f"were salvaged into the journal; {expired} never "
                     "retraced and expired to journal/slippage_log.csv.")
    elif expired:
        lines.append(f"Fill gate: {expired} never-retraced signal(s) "
                     "expired to journal/slippage_log.csv (market closed).")
    lines.append("")
    if closed_n:
        lines.append(f"Closed {closed_n} row(s): {graded} graded on bars, "
                     f"{stale} stranded from earlier sessions, "
                     f"{auto_closed} square-off at the last traded price.")
        lines.append("")
        for i, r in enumerate(tj_rows):
            if i < len(before) and before[i] == r.get("Status"):
                continue
            if r.get("Status") == "CLOSED":
                lines.append(
                    f"  {r.get('TradeID', '?')} [{r.get('Mode', 'TRADE')}] "
                    f"{r.get('Date', '')} {r.get('Symbol', '')} "
                    f"{r.get('Direction', '')}: entry {r.get('Entry')} -> "
                    f"exit {r.get('ExitPrice')} | {r.get('Result')} "
                    f"{r.get('PnL_R')}R ({r.get('ExitReason')}) @ "
                    f"{r.get('ExitTime')} | best {r.get('MaxR', '?')}R, "
                    f"T1 {r.get('T1Hit', '?')} T2 {r.get('T2Hit', '?')}")
            else:
                lines.append(
                    f"  {r.get('TradeID', '?')} [{r.get('Mode', 'TRADE')}] "
                    f"{r.get('Date', '')} {r.get('Symbol', '')}: journaled "
                    f"(salvaged fill) entry {r.get('Entry')}")
    else:
        lines.append("No row needed closing this pass - journal and daily "
                     "summaries refreshed anyway.")
    lines += ["", "Every OPEN row is now closed; daily summaries are "
                  "refreshed. The next session continues normally."]
    os.makedirs(REPORTS_DIR, exist_ok=True)
    write_report(os.path.join(REPORTS_DIR, f"recon_{day:%Y-%m-%d}.md"),
                 lines)
    print("\n".join(lines))
    print(f"\nRecon report written: {REPORTS_DIR}/recon_{day:%Y-%m-%d}.md")
    if closed_n or salvaged or expired:
        send_telegram("\n".join(lines))
    return closed_n


def trades_taken_today(rows, day):
    """TRADE-mode journal rows for the day - the real book."""
    return sum(1 for r in rows
               if r.get("Date") == str(day)
               and r.get("Mode", "TRADE") == "TRADE")


def fire_mode(committed, grade="BASE", gn=0, wr1=0.0):
    """Mode of a newly fired signal. TRADE = actionable, counts against
    the daily cap. TRACKING = journaled + graded for self-study but NOT
    alerted.

    Routing (the goal split):
      * PATTERN-C - a FAILING pattern bucket (T1 hit rate below 45%
        over the rolling library, with at least GRADE_A_N samples so a
        tiny noisy bucket can never demote a signal) NEVER trades. It
        goes to the TRACKING study channel: journaled on a retrace,
        graded (T1Hit..T5Hit + MaxR), and folded back into the next
        day's library by merge_journal(). Enhanced learning, no live
        signal.
      * the exhausted daily cap routes to TRACKING as before.
      * PATTERN-A / PATTERN-B - WINNING patterns - trade.
      * BASE trades only while the library is empty (cold start):
        once the library holds one setup, the ladder always matches
        some level and BASE disappears by itself."""
    if committed >= CAP_TRADES_DAY:
        return "TRACKING", (f"daily cap {CAP_TRADES_DAY}/"
                            f"{CAP_TRADES_DAY} - self-study")
    if grade == "PATTERN-C" and gn >= GRADE_A_N:
        return "TRACKING", (f"failing pattern (T1 hit {100 * wr1:.0f}%, "
                            f"n={gn}) - study only, not alerted")
    return "TRADE", ""


def next_session(day):
    """Next weekday after `day` (weekends skipped; NSE holidays ignored)."""
    d = day + dt.timedelta(days=1)
    while d.weekday() >= 5:
        d += dt.timedelta(days=1)
    return d


# ------------------------------------------------------------------
# Reporting and Telegram
# ------------------------------------------------------------------

def write_report(path, lines):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write("\n".join(lines) + "\n")


def send_telegram(text):
    """Send a report to Telegram in 3500-char chunks. EVERY failure mode
    prints a LOUD line into the GitHub Actions log, so a green run with
    no message in Telegram can always be diagnosed from the log:
      * "TELEGRAM NOT CONFIGURED ..."  -> the two repo secrets are
        missing or misnamed. They must be created under Settings ->
        Secrets and variables -> Actions -> Secrets -> "Repository
        secrets" with the EXACT names TELEGRAM_BOT_TOKEN and
        TELEGRAM_CHAT_ID (values are the user's existing bot token and
        chat id - no new tokens are ever needed).
      * "TELEGRAM SEND FAILED (HTTP 401) ... Unauthorized" -> the bot
        token VALUE is wrong or was revoked in BotFather.
      * "(HTTP 400) ... chat not found" -> the chat id VALUE is wrong.
      * "(HTTP 403) ... bot can't initiate conversation / blocked" ->
        open the bot in Telegram and press Start once, then re-run.
      * "TELEGRAM OK (part N delivered ...)" -> delivered successfully."""
    tok = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    if not tok or not chat:
        print("TELEGRAM NOT CONFIGURED: TELEGRAM_BOT_TOKEN and/or "
              "TELEGRAM_CHAT_ID are empty in this run. Nothing was sent. "
              "Add them under Settings -> Secrets and variables -> "
              "Actions -> Secrets -> Repository secrets (exact names, "
              "no spaces, same spellings).")
        return
    for i in range(0, len(text), 3500):
        part = i // 3500 + 1
        try:
            r = requests.post(
                f"https://api.telegram.org/bot{tok}/sendMessage",
                data={"chat_id": chat, "text": text[i:i + 3500]},
                timeout=15)
            try:
                body = r.json()
            except ValueError:
                body = {}
            if body.get("ok"):
                print(f"TELEGRAM OK (part {part} delivered, "
                      f"HTTP {r.status_code})")
            else:
                print(f"TELEGRAM SEND FAILED (HTTP {r.status_code}): "
                      f"error_code={body.get('error_code', '?')} "
                      f"description={body.get('description', r.text[:200])}")
        except Exception as exc:
            print(f"TELEGRAM SEND ERROR (network): {exc}")


def pat_line(g):
    """The N-session pattern statistics line on a signal card."""
    if g["grade"] == "BASE" or not g["n"]:
        return (f"{LEARN_DAYS}-session pattern: no history yet "
                "(BASE grade - fires anyway)")
    return (f"{LEARN_DAYS}-session pattern [{g['level']} match, "
            f"n={g['n']}]: "
            f"T1 hit {100 * g['wr1']:.0f}% ({g['t1w']}/{g['n']}) | "
            f"T2 {100 * g['wr2']:.0f}% ({g['t2w']}/{g['n']}) | "
            f"avg best {g['avg_maxr']:+.1f}R")


GRADE_RANK = {"PATTERN-A": 0, "PATTERN-B": 1, "PATTERN-C": 2, "BASE": 3}


def card(s, new):
    """The Telegram signal card - one labeled block per trade with the
    exact trade plan: entry, stop, sized quantity, rupee risk inside the
    band, and the five targets T1..T5, each on its own line."""
    if s.get("mode") == "TRACKING":
        tag = "[NEW][TRACKING] " if new else "[TRACKING] "
    elif new:
        tag = f"[NEW][TRADE {s.get('budget', '?')}] "
    else:
        tag = ""
    tail = ""
    if s.get("mode") == "TRACKING" and s.get("mode_why"):
        tail = f" | tracking: {s['mode_why']}"
    side = "LONG" if s["t5"] > s["entry"] else "SHORT"
    d = abs(s["entry"] - s["stop"])
    notional = s["qty"] * s["entry"]
    reward = s.get("reward_rs", round(s["qty"] * abs(s["t5"] - s["entry"])))
    risk_note = ""
    if s["risk_rs"] < RISK_RS - RISK_BAND_RS:
        risk_note = (f"  (capped: +1 sh would break Rs "
                     f"{RISK_RS + RISK_BAND_RS} or the capital cap)")
    bar = "-" * 46
    head = (f"{tag}[{s['strategy']}|{s['tf']}|{side}]"
            f"[{s.get('grade', 'BASE')}] {s['symbol']}\n"
            f"     {bar}\n"
            f"     Entry : {s['entry']:.2f}\n"
            f"     SL    : {s['stop']:.2f}  ({s['stop_pct']}% away,"
            f" R = {d:.2f}/sh)\n"
            f"     Qty   : {s['qty']} sh  (~Rs {notional:,.0f} notional)\n"
            f"     Risk  : Rs {s['risk_rs']}  (band Rs "
            f"{RISK_RS - RISK_BAND_RS}-{RISK_RS + RISK_BAND_RS}){risk_note}\n"
            f"     {bar}\n"
            f"     T1 (1:1)  {s['t1']:.2f}\n"
            f"     T2 (1:2)  {s['t2']:.2f}\n"
            f"     T3 (1:3)  {s['t3']:.2f}\n"
            f"     T4 (1:4)  {s['t4']:.2f}\n"
            f"     T5 (1:5)  {s['t5']:.2f}   (+Rs {reward} on full qty)\n"
            f"     {bar}\n")
    pl = s.get("pat_line_txt")
    if pl:
        head += f"     {pl}\n"
    head += ("     plan: book 50% at T1, 30% at T2, trail the rest; "
             "stop is final\n")
    head += f"     setup: {s['why']}{tail}"
    return head

# ------------------------------------------------------------------
# Main
# ------------------------------------------------------------------

def main():
    # One-shot Telegram self-test: when TELEGRAM_SELFTEST is set (the
    # workflow's "Send a Telegram test message" checkbox sets it), send
    # a single test message and exit. Works at ANY hour of the day - no
    # market, no data fetch, no schedule needed - so the bot token and
    # chat id can be proven at any time without waiting for a sweep.
    if os.environ.get("TELEGRAM_SELFTEST", "").strip().lower() in (
            "1", "true", "yes", "on"):
        ts = now_ist()
        send_telegram("TELEGRAM SELF-TEST OK - this chat is connected to "
                      f"the pattern-scanner bot ({ts:%d-%b-%Y %H:%M} IST). "
                      "If you can read this, all signal alerts will arrive "
                      "in this chat.")
        print("TELEGRAM_SELFTEST finished: look for 'TELEGRAM OK' above "
              "(delivered) or the failure reason that was printed.")
        return

    now = now_ist()
    ph = phase_of(now)
    print(f"pattern scanner at {now:%Y-%m-%d %H:%M} IST -> phase {ph}")
    if ph == "RECON" or now.weekday() >= 5:
        # Off-hours run (evening, early morning, weekend, manual
        # dispatch): heal the journal instead of the old "Nothing to
        # do right now" exit that stranded OPEN rows. Weekend routing
        # matters because cron never fires Sat/Sun - a manual dispatch
        # is the only way a missed Friday close gets healed, and the
        # cheap pre-check keeps a clean-book dispatch at ~1 s.
        reconcile_journal(now.date(), now)
        return
    if ph is None:                      # defensive; phase_of never returns None
        print("Nothing to do right now. Exiting.")
        return

    day = now.date()
    uni = [s + ".NS" for s in FNO_STOCKS]
    limit = int(os.environ.get("SCANNER_TEST_LIMIT", "0") or 0)
    if limit:
        uni = uni[:limit]
        print(f"TEST LIMIT active: scanning {len(uni)} symbols only")

    # 15-minute bars feed BOTH the live detectors and the 5-session
    # pattern replay; daily bars give yesterday's range/ATR context.
    intra = fetch(uni, "1mo", "15m")
    daily = fetch(uni, "3mo", "1d")
    nifty = fetch(["^NSEI"], "5d", "5m").get("^NSEI")

    # Market-closed / holiday guard: no fresh bar for today anywhere.
    if intra:
        sample = intra.get(uni[0])
        if sample is None and intra:
            sample = next(iter(intra.values()))
        if sample is not None and not os.environ.get("SCANNER_FORCE_DATE"):
            last = max(t.date() for t in sample.index)
            if last != day:
                open_n = sum(1 for r in read_csv_rows(TJ_FILE)
                             if r.get("Status") == "OPEN")
                if open_n:
                    print(f"No market data for today ({day}); last data "
                          f"{last}. Holiday or closed market - but "
                          f"{open_n} journal row(s) are still OPEN: "
                          "reconciling them on their own sessions now.")
                    reconcile_journal(day, now)
                    return
                print(f"No market data for today ({day}); last data "
                      f"{last}. Holiday or closed market - exiting.")
                return
    if not intra:
        # The old workflow failed silently here. Make it LOUD: alert the
        # user and turn the GitHub run RED so the problem is visible.
        msg = (f"SCANNER DATA FAILURE ({day:%d-%b-%Y} {now:%H:%M} IST): "
               "no stock data returned at all. Yahoo/yfinance may be "
               "blocked or broken - check the GitHub Actions log. No "
               "signals can be generated until data returns.")
        print(msg)
        send_telegram(msg)
        sys.exit(1)

    nifty_side, nifty_score = 0, 0
    nifty_tag = "NIFTY regime: NA (no index data yet)"
    if nifty is not None:
        nb = completed_bars(nifty, day, now, minutes=5)
        if len(nb):
            nifty_side, nifty_score, nifty_tag = nifty_regime(
                nb, vwap_of(nb), day)

    # per-symbol context for TODAY (yesterday's range, NR7/inside, ATR%)
    ctx = {}
    for s in intra:
        f = session_ctx(daily.get(s), day)
        if f:
            ctx[s] = f

    bars = {}
    if ph != "PREP":
        for s in intra:
            b = completed_bars(intra[s], day, now, minutes=15)
            if len(b) >= 3 and float(b["Volume"].sum()) > 0:
                bars[s] = b

    # ---- journal, slippage log, fill gate, circuit breaker ----
    tj_rows = normalize_modes(read_csv_rows(TJ_FILE))
    backfill_remarks(tj_rows)
    tj_status_before = [r.get("Status") for r in tj_rows]
    ds_rows = read_csv_rows(DS_FILE)
    slip_rows = normalize_modes(read_csv_rows(SLIP_FILE))
    state = load_state(day)
    delay_line = sweep_delay_note(state.get("last_sweep", ""), now)
    state["last_sweep"] = f"{now:%H:%M}"
    save_state(state)
    pend = state.setdefault("pending", [])
    filled_p, slip_p = [], []
    cap_line = ""
    if ph in ("LIVE", "WRAP"):
        # Fill-confirmation gate BEFORE grading: signals that retraced
        # to their trigger become journal rows; runaways expire to the
        # slippage log at 15:00.
        filled_p, slip_p = check_pending(pend, bars, day, now)
        for p in filled_p:
            sig = p["sig"]
            side = "LONG" if sig["t5"] > sig["entry"] else "SHORT"
            tid = unique_trade_id(tj_rows, day, sig["symbol"], side)
            tj_rows.append(fill_to_row(p, day, now, tid))
        for p in slip_p:
            slip_rows.append(slip_to_row(p, day, now))
        if filled_p or slip_p:
            save_state(state)
        if filled_p:
            print(f"fill gate: {len(filled_p)} signal(s) confirmed on retrace")
        if slip_p:
            print(f"fill gate: {len(slip_p)} signal(s) -> slippage log "
                  "(never retraced to trigger)")
        # ---- daily trade cap: the 10th TRADE fill stops trading ----
        if trades_taken_today(tj_rows, day) >= CAP_TRADES_DAY:
            if state.get("cap_notified") != str(day):
                state["cap_notified"] = str(day)
                save_state(state)
                send_telegram(
                    f"DAILY TRADE CAP REACHED ({CAP_TRADES_DAY}/"
                    f"{CAP_TRADES_DAY} trades on {day:%d-%b-%Y}).\n"
                    "STOP TRADING for the rest of the day - protect the "
                    "book; manage open positions normally.\n"
                    "The scanner stops providing signals now: until the "
                    "13:30 IST cutoff it still detects setups and records "
                    "them in the journal for self-study, but it will not "
                    "alert them any more.")
                cap_line = (f"DAILY TRADE CAP REACHED ({CAP_TRADES_DAY}/"
                            f"{CAP_TRADES_DAY} trades) - stop-trading message "
                            "sent. Further signals are journaled for "
                            "self-study only (not alerted).")
    graded, stale = monitor_journal(tj_rows, bars, daily, day, now,
                                    intra=intra)
    if graded or stale:
        print(f"journal: graded {graded} row(s) today, closed {stale} "
              "stale row(s)")
    tripped, bnote = breaker_state(tj_rows, day)

    # ---- pattern library: load today's cache or rebuild (LIVE only) ----
    lib = None
    if ph in ("LIVE", "WRAP"):
        if os.environ.get("SCANNER_REBUILD_LIBRARY"):
            lib = None
        else:
            lib = load_library(day)
        if lib is None and ph == "LIVE":
            print("pattern library: rebuilding from the last "
                  f"{LEARN_DAYS} sessions ...")
            try:
                lib = build_library(intra, daily, day)
                save_library(lib, day)
                print(f"pattern library: {lib['n_setups']} setups replayed "
                      f"-> {PAT_FILE}")
            except Exception as exc:      # never let a data edge kill
                lib = None                # the sweep - BASE-grade signals
                print(f"pattern library: build FAILED ({exc}) - "
                      "signals fire with BASE grade this run.")
        if lib is not None:
            # close the learning loop: fold real past-session journal
            # outcomes into the bucket stats (idempotent - patterns.json
            # is saved before the merge, today's rows are excluded)
            try:
                merge_journal(lib, tj_rows, day)
            except Exception as exc:
                print(f"pattern library: journal merge skipped ({exc})")

    lines = [f"# NSE F&O Pattern Scanner - {day:%d %b %Y} {now:%H:%M} IST "
             f"(phase {ph})", ""]
    if ph == "PREP":
        lines.append(f"{nifty_tag}  |  symbols with data: {len(intra)}")
    else:
        cov = 100.0 * len(bars) / max(1, len(uni))
        lines.append(f"{nifty_tag}  |  data: {len(bars)}/{len(uni)} symbols "
                     f"({cov:.0f}%)")
        if cov < 70 and now.time() >= dt.time(10, 30):
            warn = (f"**Data warning:** only {len(bars)}/{len(uni)} symbols "
                    "have usable bars this sweep - Yahoo may be throttling. "
                    "Signals from missing symbols cannot fire this run.")
            lines.append(warn)
            if state.get("data_warn") != str(day):
                state["data_warn"] = str(day)
                save_state(state)
                send_telegram(f"Pattern scanner data warning ({day:%d-%b}): "
                              f"only {len(bars)}/{len(uni)} symbols usable.")
    lines.append("")
    if delay_line:
        lines += [delay_line, ""]

    if ph == "PREP":
        lines += ["## Pre-market watchlist (PREP phase)", ""]
        gaps, nr7 = [], []
        for s in sorted(intra):
            f = ctx.get(s)
            if not f:
                continue
            op = today_open(intra[s], day)
            if op:
                gap = 100 * (op / f["prev_close"] - 1)
                if abs(gap) >= 1.5:
                    gaps.append((s.replace(".NS", ""), round(gap, 1)))
            if f["nr7"] or f["inside"]:
                nr7.append(s.replace(".NS", "")
                           + (" (NR7)" if f["nr7"] else " (ID)"))
        lines.append("**Gap movers (>= 1.5%):** " +
                     (", ".join(f"{a} {g:+g}%"
                                for a, g in sorted(gaps,
                                                  key=lambda x: -abs(x[1]))[:12])
                      or "none"))
        lines.append("")
        lines.append("**NR7 / Inside-day (P4 candidates today):** " +
                     (", ".join(sorted(nr7)) or "none"))
        lines.append("")
        lines.append("Wait for 09:30. The first LIVE sweep builds the "
                     f"{LEARN_DAYS}-session pattern library, then P1-P4 "
                     "setups fire on closed 15m/30m bars with their "
                     "T1-T5 levels.")
        if stale:
            lines += ["", f"Journal: force-closed {stale} stale open "
                          "signal(s) left over from earlier sessions."]
    elif ph == "WRAP":
        lines += ["## Square-off window (WRAP)", ""]
        auto_closed = 0
        if now.time() >= SQUAREOFF_GATE:
            auto_closed = force_close_eod(tj_rows, bars, daily, day, now)
            if auto_closed:
                lines.append(f"Auto square-off: force-closed {auto_closed} "
                             "signal(s) still open at 15:05 (last traded "
                             "price, ExitReason=EOD_SQUAREOFF).")
                lines.append("")
        else:
            lines.append("Before 15:05 - stop and target levels are still "
                         "live; the journal keeps grading on every sweep.")
            lines.append("")
        tripped, bnote = breaker_state(tj_rows, day)
        lines += journal_lines(tj_rows, day, tripped, bnote)
        today_slips = [r for r in slip_rows if r.get("Date") == str(day)]
        if today_slips:
            lines += ["", f"Slippage today: {len(today_slips)} fired signal(s) "
                          "never retraced to their trigger price - logged in "
                          "journal/slippage_log.csv, not in the trade journal:"]
            for r in today_slips[:12]:
                lines.append(f"  {r['SignalTime']} {r['Symbol']} "
                             f"{r['Setup'].split('_')[0]} {r['Direction']} "
                             f"@ {r['Trigger']} (ran {r['BestRunPct']}% away)")
        if pend:
            lines += ["", f"Fill gate: {len(pend)} signal(s) still waiting "
                          "for a retrace to trigger (expires 15:00)."]
        # ---- end-of-day learning snapshot ----
        lines += ["", "## EOD learning - what the next session inherits", ""]
        acc = _accuracy([r for r in tj_rows if r.get("Date") == str(day)])
        if acc:
            lines.append(f"Today's signal accuracy (journal): T1 hit "
                         f"{acc[0]:.0f}% / T2 hit {acc[1]:.0f}% "
                         f"({acc[3]} graded rows, avg best {acc[2]:+.2f}R).")
        else:
            lines.append("Today's signal accuracy: no graded rows yet.")
        lines.append(f"Tomorrow's first LIVE sweep rebuilds the pattern "
                     f"library from the rolling last {LEARN_DAYS} sessions "
                     "(today included) automatically.")
        if lib and lib.get("full"):
            lines += ["", "Top pattern buckets of the current library "
                          f"(what worked / failed over the last "
                          f"{LEARN_DAYS} sessions):"]
            lines += top_pattern_lines(lib)
        else:
            lines.append("Current library not available in this run - "
                         "tomorrow's build will restore the grading.")
        lines += ["", "Square off any open MIS positions now. The broker auto "
                      "square-off follows; never widen a stop."]
    else:
        # ---------------- LIVE: the pattern scan ----------------
        lines += ["## Pattern signals (live scan)", ""]
        lines += library_status_lines(lib)
        lines.append("")
        found = []
        # CATCH-UP SCAN: evaluate EVERY closed bar the scanner has not
        # seen yet, not just the latest one. GitHub's scheduler skips or
        # delays 10-minute slots (and may not fire at all until triggered
        # manually), and the old code scanned only b[-1] per sweep - so
        # every bar landing in a gap was NEVER scanned and its signal
        # died silently. scanned_upto (persisted in state.json) replays
        # exactly the missed bars; state["fired"] + pass_keys still
        # guarantee each setup fires at most once per day.
        cut_txt = state.get("scanned_upto", "")
        try:
            cut = dt.datetime.fromisoformat(cut_txt) if cut_txt else None
        except ValueError:
            cut = None
        pass_keys = set(state["fired"].keys())
        max_lbl = cut
        for s, b in bars.items():
            f = ctx.get(s)
            if not f:
                continue
            if cut is None:
                labels = list(b.index)      # first sweep: full catch-up
            else:
                labels = list(b.index[b.index > cut])
                if not labels:
                    continue
            for lbl in labels:
                sl = b.loc[:lbl]            # session bars up to this bar
                vsl = vwap_of(sl)           # VWAP as of that bar's close
                for fn, args in ((sig_p1, (sl, vsl, f["apct"])),
                                 (sig_p2, (sl, vsl, f, f["apct"])),
                                 (sig_p3, (sl, vsl, f["apct"])),
                                 (sig_p4, (sl, vsl, f, f["apct"]))):
                    try:
                        r = fn(s, *args)
                    except Exception as exc:
                        # never silent again: log once per detector per run
                        if not getattr(fn, "_warned", False):
                            print(f"DETECTOR FAILURE (visible now): "
                                  f"{getattr(fn, '__name__', fn)} on {s}: "
                                  f"{exc!r} - while this error persists the "
                                  "setup can never fire.")
                            fn._warned = True
                        r = None
                    if not r or r["key"] in pass_keys:
                        continue
                    pass_keys.add(r["key"])
                    found.append((r, sl, vsl, f))
            last = b.index[-1]
            if max_lbl is None or last > max_lbl:
                max_lbl = last
        if max_lbl is not None:
            state["scanned_upto"] = max_lbl.isoformat()
        new = [(r, b, v, f) for r, b, v, f in found
               if r["key"] not in state["fired"]]
        # grade every candidate against the N-session library (never
        # blocks)
        for r, b, v, f in new:
            side = "LONG" if r["t5"] > r["entry"] else "SHORT"
            feat = setup_features(r, b, v, f)
            g = pattern_grade(lib, r["strategy"], side, feat)
            r["pattern"] = feat["key"]
            r["grade"] = g["grade"]
            r["pat_line_txt"] = pat_line(g)
            r["_g"] = g
        # daily budget = committed trade slots: TRADE rows already journaled
        # today + TRADE signals still awaiting fill confirmation
        committed = (trades_taken_today(tj_rows, day)
                     + sum(1 for p in pend
                           if p.get("sig", {}).get("mode", "TRADE") == "TRADE"))
        # A-grade patterns fill the budget first: sort the sweep's new
        # signals by grade, then by library T1 hit rate, then by sample
        # size
        new.sort(key=lambda rb: (GRADE_RANK.get(rb[0]["grade"], 3),
                                 -rb[0]["_g"]["wr1"], -rb[0]["_g"]["n"]))
        provided, withheld = [], []
        for r, b, v, f in new:
            state["fired"][r["key"]] = f"{now:%H:%M}"
            r["regime"] = (f"NIFTY {REG_NAME[nifty_side]} "
                           f"(score {nifty_score:+d})")
            r["mode"], r["mode_why"] = fire_mode(committed, r["grade"],
                                                 r["_g"]["n"],
                                                 r["_g"]["wr1"])
            if r["mode"] == "TRADE":
                committed += 1
                r["budget"] = f"{committed}/{CAP_TRADES_DAY}"
                provided.append(r)
            else:
                r["budget"] = f"{trades_taken_today(tj_rows, day)}/{CAP_TRADES_DAY}"
                withheld.append(r)
        # EVERY fired signal enters the fill-confirmation gate, whatever
        # its mode: TRADE rows become trades on a retrace; TRACKING rows
        # become accuracy rows on a retrace; runaways go to the log.
        for r, b, v, f in new:
            try:
                pend.append(pending_new(r, day, now))
            except Exception as exc:
                print("fill-gate append failed:", exc)
        save_state(state)

        if provided:
            fresh = {r["key"] for r in provided}
            lines += [card(r, r["key"] in fresh) for r in provided]
        elif not withheld:
            lines.append("No qualifying setups right now.")
        if withheld:
            cap_n = sum(1 for r in withheld if "daily cap" in r["mode_why"])
            fail_n = len(withheld) - cap_n
            parts = []
            if fail_n:
                parts.append(f"{fail_n} failing-pattern setup(s) (T1 hit "
                             "rate below 45% with enough library samples) "
                             "routed to the study channel - journaled as "
                             "TRACKING on a retrace, never alerted")
            if cap_n:
                parts.append(f"{cap_n} post-cap setup(s) recorded for "
                             "self-study (daily trade cap reached)")
            lines += ["Not alerted this sweep: " + "; ".join(parts) + ".",
                      ""]
        if tripped:
            lines += [f"Circuit breaker advisory ({bnote}): the day is "
                          "bleeding - consider standing down, but nothing is "
                          "blocked and signals keep firing until the cap.",
                      ""]
        lines += ["", f"Signals detected this run: {len(found)}; "
                      f"new: {len(new)} ({len(provided)} TRADE provided / "
                      f"{len(withheld)} self-study not alerted); all sent to "
                      f"the fill gate; confirmed on retrace this run: "
                      f"{len(filled_p)}; slippage this run: {len(slip_p)}."]
        today_slip_n = sum(1 for r in slip_rows if r.get("Date") == str(day))
        lines += journal_status(tj_rows, day, tripped, bnote,
                                len(pend), today_slip_n)
        lines += ["", "Execution rules: place a bracket order (entry + SL-M) "
                      "or a market/limit entry plus a separate SL-M order. "
                      f"A signal is journaled only after price retraces to "
                      f"its trigger (within {FILL_TOL_PCT:g}%); runaways are "
                      "logged as slippage and never counted as trades. "
                      "Levels: book 50% at T1 (1:1), 30% at T2 (1:2) and "
                      "trail the last 20% towards T3-T5; move the stop to "
                      "breakeven once T1 fills. Routing: WINNING patterns "
                      "(PATTERN-A/B) fire as TRADE until the daily budget "
                      f"of {CAP_TRADES_DAY} is used; the 10th TRADE sends "
                      "the stop-trading alert. FAILING patterns "
                      "(PATTERN-C) never trade - they are journaled as "
                      "TRACKING study rows on a retrace and feed "
                      "tomorrow's library. BASE grade = the library is "
                      "still empty (cold start); those fire until the "
                      "first library build. Self-study (TRACKING) rows "
                      "are accuracy data - do not take them. New signals "
                      "stop at 13:30 "
                      "IST. If T1 has not filled by 14:45, square off by "
                      "15:05. Never widen a stop. Never take a second entry "
                      "in the same stock on the same setup today."]

    if cap_line:
        lines += ["", cap_line]

    refresh_summaries(ds_rows, tj_rows, day, tj_status_before)
    write_csv_rows(TJ_FILE, TJ_COLS, tj_rows)
    write_csv_rows(DS_FILE, DS_COLS, ds_rows)
    write_csv_rows(SLIP_FILE, SLIP_COLS, slip_rows)

    os.makedirs(REPORTS_DIR, exist_ok=True)
    write_report(os.path.join(REPORTS_DIR, f"report_{day:%Y-%m-%d}.md"), lines)

    send_telegram("\n".join(lines))
    print("\n".join(lines))
    print(f"\nReport written: {REPORTS_DIR}/report_{day:%Y-%m-%d}.md")


if __name__ == "__main__":
    main()
