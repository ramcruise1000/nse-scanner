#!/usr/bin/env python3
"""Offline test suite for the Volume V pattern scanner (scanner.py).
Run:  python3 test_pattern_scanner.py      (no network needed)

Covers:
  T1  30m resample completeness guard
  T2  risk_math five-level geometry + guard-rails
  T3  P1 (15m ORB) detector
  T4  simulate_outcome (stop-first, T1..T5 flags, max_r)
  T5  build_library 5-session replay + bucket stats
  T6  pattern_grade ladder (exact -> phase -> logic -> global -> BASE)
  T7  journal row schema (T1..T5, Pattern, Grade, Timeframe)
  T8  grade_walk: T1-then-stop, T5 exit, EOD square-off
  T9  end-to-end LIVE sweep (library build, signal card, fill gate)
  T10 cap: 10 TRADE rows -> 11th signal withheld as TRACKING
  T11 data failure -> Telegram alert + exit code 1
  T12 sweep-gap warning retained from Vol IV
  T13 fire_mode: only the cap demotes to TRACKING
  T14 PREP watchlist report
  T15 LEARN_DAYS env knob + merge_journal closed learning loop
"""
import datetime as dt
import json
import os
import shutil
import sys
import tempfile

import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
WORK = tempfile.mkdtemp(prefix="pattern_test_")
shutil.copy(os.path.join(HERE, "scanner.py"), WORK)
shutil.copy(os.path.join(HERE, "universe.py"), WORK)
os.chdir(WORK)
sys.path.insert(0, WORK)

os.environ["SCANNER_FORCE_DATE"] = "2026-12-18"   # a Friday
os.environ["SCANNER_TEST_LIMIT"] = "3"
os.environ["SCANNER_FORCE_TIME"] = "10:05"

import scanner as sc                                    # noqa: E402

IST = sc.IST
TODAY = dt.date(2026, 12, 18)
SESSIONS = [dt.date(2026, 12, d) for d in (11, 14, 15, 16, 17)]
TG = []                                                  # captured telegrams

fails = []


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name +
          (f"   [{extra}]" if extra and not cond else ""))
    if not cond:
        fails.append(name)


# ------------------------------------------------------------------
# Synthetic data builders
# ------------------------------------------------------------------

def mk15(day, rows):
    """rows: (label HH:MM, o, h, l, c, vol)"""
    idx = pd.DatetimeIndex(
        [pd.Timestamp(f"{day:%Y-%m-%d} {t}:00").tz_localize(IST)
         for t, *_ in rows])
    df = pd.DataFrame({"Open": [r[1] for r in rows],
                       "High": [r[2] for r in rows],
                       "Low": [r[3] for r in rows],
                       "Close": [r[4] for r in rows],
                       "Volume": [float(r[5]) for r in rows]}, index=idx)
    for _, r in df.iterrows():          # OHLC sanity
        assert r["High"] >= max(r["Open"], r["Close"]) - 1e-9
        assert r["Low"] <= min(r["Open"], r["Close"]) + 1e-9
    return df


def win_session(day, tail="rise"):
    """A P1 LONG winner: tight ORB (1000-1005), 09:45 break to 1011 on
    5x volume, stop = ORB low 1000 (risk 11 = 1.09%), then a grind to
    T3+ (1022 = T1, 1033 = T2, 1044 = T3)."""
    rows = [("09:15", 1004, 1005, 1000, 1003, 100_000),
            ("09:30", 1003, 1004.5, 1001, 1003.5, 80_000),
            ("09:45", 1003.5, 1012, 1003, 1011, 500_000)]
    path = [(1011, 1013, 1009, 1012, 90_000),
            (1012, 1015, 1010.5, 1012, 85_000),        # retrace bar
            (1012, 1018, 1011, 1017, 90_000),
            (1017, 1023, 1015, 1022, 95_000),          # T1 1022
            (1022, 1027, 1020, 1026, 80_000),
            (1026, 1030, 1024, 1029, 70_000),
            (1029, 1033, 1027, 1032, 70_000),          # T2 1033
            (1032, 1037, 1030, 1036, 70_000),
            (1036, 1041, 1034, 1040, 70_000),
            (1040, 1045, 1038, 1044, 70_000),          # T3 1044
            (1044, 1047, 1042, 1045, 60_000),
            (1045, 1048, 1043, 1046, 60_000),
            (1046, 1048, 1044, 1047, 55_000),
            (1047, 1049, 1045, 1046, 55_000),
            (1046, 1048, 1044, 1045, 55_000),
            (1045, 1047, 1043, 1044, 50_000),
            (1044, 1046, 1042, 1043, 50_000),
            (1043, 1045, 1041, 1042, 50_000),
            (1042, 1044, 1040, 1041, 50_000),
            (1041, 1043, 1039, 1040, 50_000),
            (1040, 1042, 1038, 1041, 50_000),
            (1041, 1043, 1039, 1040, 45_000)]
    t = ["10:00", "10:15", "10:30", "10:45", "11:00", "11:15", "11:30",
         "11:45", "12:00", "12:15", "12:30", "12:45", "13:00", "13:15",
         "13:30", "13:45", "14:00", "14:15", "14:30", "14:45", "15:00",
         "15:15"]
    for label, p in zip(t, path):
        rows.append((label, *p))
    return mk15(day, rows)


def loss_session(day):
    """Same P1 LONG setup, but the breakout immediately fails to the
    stop (never reaches T1)."""
    rows = [("09:15", 1004, 1005, 1000, 1003, 100_000),
            ("09:30", 1003, 1004.5, 1001, 1003.5, 80_000),
            ("09:45", 1003.5, 1012, 1003, 1011, 500_000),
            ("10:00", 1010, 1012, 1006, 1007, 90_000),
            ("10:15", 1007, 1008, 1002, 1003, 90_000),
            ("10:30", 1003, 1004, 999, 1001, 90_000)]          # stop 1000
    t = ["10:45", "11:00", "11:15", "11:30", "11:45", "12:00", "12:15",
         "12:30", "12:45", "13:00", "13:15", "13:30", "13:45", "14:00",
         "14:15", "14:30", "14:45", "15:00", "15:15"]
    px = 1001
    for label in t:
        rows.append((label, px, px + 2, px - 2, px + 1, 50_000))
        px += 0.5
    return mk15(day, rows)


def daily_df(days):
    """~2%-ATR daily bars, close pinned at 1000. Highs strictly rising
    and lows strictly falling -> every day is a wider range, so no
    session's context is ever NR7 or inside-day (P4 stays out of the
    replay) and TR keeps apct near 2%."""
    idx, rows = [], []
    for i, d in enumerate(days):
        idx.append(pd.Timestamp(d))
        hi, lo = 1012.0 + 0.4 * i, 988.0 - 0.3 * i
        rows.append({"Open": 1000.0, "High": hi, "Low": lo,
                     "Close": 1000.0, "Volume": 1_000_000.0})
    df = pd.DataFrame(rows, index=pd.DatetimeIndex(idx))
    df.index = df.index.tz_localize(None)
    return df


def business_days(end, n):
    out, d = [], end
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d -= dt.timedelta(days=1)
    return list(reversed(out))


FILLER = business_days(SESSIONS[0] - dt.timedelta(days=1), 15)
ALL_DAILY_DAYS = FILLER + SESSIONS + [TODAY]
DAILY = daily_df(ALL_DAILY_DAYS)

# three symbols, different win/loss mixes across the 5 sessions
MIXES = {0: [1, 1, 1, 1, 0],          # 4 wins, 1 loss
         1: [1, 1, 0, 1, 1],
         2: [1, 1, 1, 1, 1]}          # all win
SYMS = [s + ".NS" for s in sc.FNO_STOCKS[:3]]
INTRA, DAILY_MAP = {}, {}
for i, s in enumerate(SYMS):
    df = None
    for d, w in zip(SESSIONS, MIXES[i]):
        sess = win_session(d) if w else loss_session(d)
        df = sess if df is None else pd.concat([df, sess])
    # today: a win-shaped live session (signal fires on the 09:45 bar)
    df = pd.concat([df, win_session(TODAY)])
    INTRA[s] = df.sort_index()
    DAILY_MAP[s] = DAILY


def nifty5m():
    rows = []
    px = 24000.0
    for i in range(30):
        t = 9 * 60 + 15 + i * 5
        rows.append((f"{t // 60:02d}:{t % 60:02d}", px, px + 8, px - 6,
                     px + 5, 0))
        px += 4
    return mk15(TODAY, rows)


def fake_fetch(symbols, period, interval):
    if interval == "15m":
        return {s: INTRA[s] for s in symbols if s in INTRA}
    if interval == "1d":
        return {s: DAILY_MAP[s] for s in symbols if s in DAILY_MAP}
    if interval == "5m":
        return {"^NSEI": nifty5m()}
    return {}


sc.fetch = fake_fetch
sc.send_telegram = lambda text: TG.append(text)


def clean(files=("state.json", "patterns.json")):
    for f in files:
        p = os.path.join(WORK, f)
        if os.path.exists(p):
            os.remove(p)
    for d in ("journal", "reports"):
        shutil.rmtree(os.path.join(WORK, d), ignore_errors=True)


def run_sweep(hhmm):
    os.environ["SCANNER_FORCE_TIME"] = hhmm
    print(f"--- sweep {hhmm} IST ---")
    sc.main()


# ------------------------------------------------------------------
# T1: 30m resample drops half-formed bins
# ------------------------------------------------------------------
b3 = mk15(dt.date(2026, 12, 18), [("09:15", 10, 12, 9, 11, 100),
                                  ("09:30", 11, 13, 10, 12, 100),
                                  ("09:45", 12, 14, 11, 13, 100)])
r30 = sc.resample_tf(b3, 30)
check("T1a two 15m bars -> one complete 30m bin", len(r30) == 1,
      str(r30.index.tolist()))
check("T1b the lone 09:45 15m bar forms NO 30m bin",
      len(sc.resample_tf(b3.iloc[2:], 30)) == 0)
check("T1c 30m OHLC aggregation",
      abs(float(r30["High"].iloc[0]) - 13) < 1e-9
      and abs(float(r30["Close"].iloc[0]) - 12) < 1e-9)

# ------------------------------------------------------------------
# T2: risk_math five-level geometry + guard-rails
# ------------------------------------------------------------------
r = sc.risk_math(1011.0, 1000.0, "LONG", 0.02)
check("T2a levels T1..T5", r and [r[f"t{k}"] for k in (1, 2, 3, 4, 5)] ==
      [1022.0, 1033.0, 1044.0, 1055.0, 1066.0], str(r))
check("T2b qty sized into the Rs 60-70 risk band (d=11 -> 6 sh)",
      r["qty"] == 6, str(r))
check("T2b2 final risk lands inside the band",
      60 <= r["risk_rs"] <= 70, str(r["risk_rs"]))
check("T2c stop too tight -> None", sc.risk_math(1000, 999, "LONG", 0.02) is None)
check("T2d stop too wide -> None", sc.risk_math(1000, 970, "LONG", 0.02) is None)
check("T2e T2 must fit the day (ATR floor)",
      sc.risk_math(1011, 1000, "LONG", 0.005) is None)
check("T2f T2 fits a 2% ATR day", r is not None)
r2 = sc.risk_math(4000.0, 3930.0, "LONG", 0.05)
check("T2g wide stop on a pricey stock -> 1 share at Rs 70",
      r2 and r2["qty"] == 1 and r2["risk_rs"] == 70, str(r2))
check("T2h stop costing > Rs 70 per single share -> skipped",
      sc.risk_math(4000.0, 3929.0, "LONG", 0.05) is None)
r3 = sc.risk_math(10000.0, 9950.0, "LONG", 0.05)
check("T2i below-band risk allowed when +1 share would bust Rs 70",
      r3 and r3["qty"] == 1 and r3["risk_rs"] == 50, str(r3))
r4 = sc.card({"strategy": "P1", "tf": "15m", "grade": "PATTERN-A",
              "symbol": "TEST", "mode": "TRADE", "budget": "1/10",
              "entry": 132.55, "stop": 131.5, "stop_pct": 0.79,
              "qty": 61, "risk_rs": 64, "t1": 133.6, "t2": 134.65,
              "t3": 135.7, "t4": 136.75, "t5": 137.8, "reward_rs": 320,
              "pat_line_txt": "pat", "why": "test setup"}, True)
check("T2j card shows Entry/SL/Qty/Risk labels",
      "Entry : 132.55" in r4 and "SL    : 131.50" in r4
      and "Qty   : 61 sh" in r4 and "Risk  : Rs 64" in r4, r4)
check("T2k card shows all five targets labeled 1:1..1:5",
      all(f"T{k} (1:{k})" in r4 for k in (1, 2, 3, 4, 5)), r4)

# ------------------------------------------------------------------
# T3: P1 detector on the synthetic ORB winner
# ------------------------------------------------------------------
sess = win_session(SESSIONS[0])
sl = sess.iloc[:3]
sig = sc.sig_p1(SYMS[0], sl, sc.vwap_of(sl), 0.02)
check("T3a P1 fires LONG on the ORB break", sig is not None
      and sig["t5"] > sig["entry"], str(sig))
check("T3b stop = ORB low", sig and sig["stop"] == 1000.0)
check("T3c 15m timeframe stamp", sig and sig["tf"] == "15m")
quiet = mk15(dt.date(2026, 12, 18),
             [("09:15", 1004, 1005, 1000, 1003, 100_000),
              ("09:30", 1003, 1004.5, 1001, 1003.5, 80_000),
              ("09:45", 1003.5, 1004.8, 1002.5, 1004, 70_000)])
check("T3d no breakout -> no signal",
      sc.sig_p1(SYMS[0], quiet, sc.vwap_of(quiet), 0.02) is None)

# ------------------------------------------------------------------
# T4: simulate_outcome - stop-first, flags, max_r
# ------------------------------------------------------------------
fut = mk15(dt.date(2026, 12, 18),
           [("10:00", 1011, 1012, 999, 1000, 90_000)])   # stop & T1 same bar
out = sc.simulate_outcome(1011, 1000, "LONG", fut)
check("T4a stop-first inside the bar kills T1", out["max_r"] == 0.0
      and not out["t1"], str(out))
out2 = sc.simulate_outcome(1011, 1000, "LONG",
                           win_session(SESSIONS[0]).iloc[4:])
check("T4b winner reaches T1/T2/T3 before EOD",
      out2["t1"] and out2["t2"] and out2["t3"] and not out2["t5"],
      str(out2))
check("T4c max_r tracks best R (capped at 5)",
      abs(out2["max_r"] - (1049 - 1011) / 11) < 1e-6, str(out2))

# ------------------------------------------------------------------
# T5: build_library - 5-session replay into buckets
# ------------------------------------------------------------------
lib = sc.build_library(INTRA, DAILY_MAP, TODAY, log=lambda *a: None)
bucket = lib["full"]["P1|LONG|E|U|A"]
check("T5a bucket n = 5 sessions x 3 symbols", bucket["n"] == 15,
      str(bucket))
check("T5b T1 hits = 13 (4+4+5 winners)",
      bucket["t1"] == 13, str(bucket))
check("T5b2 T2 hits = 13", bucket["t2"] == 13)
check("T5c logic_side agrees", lib["logic_side"]["P1|LONG"]["n"] == 15)
check("T5d global agrees", lib["global"]["n"] == 15)
check("T5e sessions recorded", len(lib["sessions"]) == 5
      and lib["sessions"][0] == "2026-12-11")

# ------------------------------------------------------------------
# T6: pattern_grade ladder
# ------------------------------------------------------------------
g = sc.pattern_grade(lib, "P1", "LONG", {"phase": "E", "gap": "U",
                                         "vwap": "A"})
check("T6a exact bucket -> grade A (13/15 = 87% T1)",
      g["grade"] == "PATTERN-A" and g["level"] == "exact"
      and abs(g["wr1"] - 13 / 15) < 1e-9, str(g))
g2 = sc.pattern_grade(lib, "P1", "LONG", {"phase": "M", "gap": "D",
                                          "vwap": "B"})
check("T6b sparse key falls back down the ladder",
      g2["level"] in ("logic", "global") and g2["n"] == 15, str(g2))
check("T6c no library -> BASE, never blocked",
      sc.pattern_grade(None, "P1", "LONG",
                       {"phase": "E", "gap": "U", "vwap": "A"})["grade"]
      == "BASE")
loser_lib = {"global": {"n": 10, "t1": 3, "t2": 1, "t3": 0, "t4": 0,
                        "t5": 0, "sum_maxr": 4.0}}
g3 = sc.pattern_grade(loser_lib, "P1", "LONG",
                      {"phase": "E", "gap": "U", "vwap": "A"})
check("T6d weak history -> grade C (still fires)",
      g3["grade"] == "PATTERN-C" and g3["level"] == "global", str(g3))

# ------------------------------------------------------------------
# T7: journal row schema
# ------------------------------------------------------------------
sig["mode"] = "TRADE"
sig["pattern"] = "P1|LONG|E|U|A"
sig["grade"] = "PATTERN-A"
row = sc.signal_to_row(sig, TODAY, dt.datetime(2026, 12, 18, 10, 5,
                                                tzinfo=IST), "TID")
for col in ("T1", "T2", "T3", "T4", "T5", "Pattern", "Grade",
            "Timeframe", "MaxR", "T1Hit", "T5Hit"):
    check(f"T7 col {col} present", col in sc.TJ_COLS)
check("T7b row carries the five levels",
      [row[f"T{k}"] for k in (1, 2, 3, 4, 5)] ==
      ["1022.00", "1033.00", "1044.00", "1055.00", "1066.00"])
check("T7c RR label", row["RR"] == "1:1-1:5")
check("T7d tracking rows split out in DS",
      all(c in sc.DS_COLS for c in ("T1HitPct", "T2HitPct", "AvgMaxR")))

# ------------------------------------------------------------------
# T8: grade_walk - T1 then stop, T5 exit
# ------------------------------------------------------------------
open_row = dict(row)
open_row["StopLoss"] = "1000.00"
open_row["Entry"] = "1011.00"
open_row["Direction"] = "LONG"
open_row["RiskPerShare"] = "11.00"
hit, max_r, flags = sc.grade_walk(
    open_row, win_session(SESSIONS[0]).iloc[3:])
check("T8a T1/T2/T3 flagged before the (never-hit) stop",
      flags["t1"] and flags["t2"] and flags["t3"] and hit is None)
dip = mk15(dt.date(2026, 12, 18),
           [("10:00", 1015, 1023, 1014, 1022, 90_000),    # T1
            ("10:15", 1020, 1021, 999, 1000, 90_000)])    # stop
hit, max_r, flags = sc.grade_walk(open_row, dip)
check("T8b stop exit after T1: -1R money, T1 accuracy kept",
      hit and hit[2] == "STOP_HIT" and max_r >= 1.0 and flags["t1"],
      f"{hit} {max_r} {flags}")
t5 = mk15(dt.date(2026, 12, 18),
          [("10:00", 1011, 1066, 1010, 1060, 90_000)])
hit, max_r, flags = sc.grade_walk(open_row, t5)
check("T8c T5 touch closes the row at +5R",
      hit and hit[2] == "T5_HIT" and flags["t5"])

# ------------------------------------------------------------------
# T9: end-to-end - LIVE sweep builds library, fires, fills, wraps
# ------------------------------------------------------------------
clean()
run_sweep("10:05")
rep = open(os.path.join(WORK, "reports",
                        "report_2026-12-18.md")).read()
check("T9a patterns.json written",
      os.path.exists(os.path.join(WORK, "patterns.json")))
lib_disk = json.load(open(os.path.join(WORK, "patterns.json")))
check("T9b library cached for today",
      lib_disk["built_for"] == "2026-12-18" and lib_disk["n_setups"] == 15)
check("T9c signal card provided as TRADE 1/10",
      "[NEW][TRADE 1/10]" in rep, rep[:400])
check("T9d card shows all five labeled targets",
      "T1 (1:1)  1022.00" in rep and "T2 (1:2)  1033.00" in rep
      and "T5 (1:5)  1066.00" in rep)
check("T9e card shows the N-session pattern stats line",
      "5-session pattern [exact match" in rep)
check("T9f card shows grade A and the booking plan",
      "[PATTERN-A]" in rep and "book 50% at T1" in rep)
check("T9g regime line present", "NIFTY regime:" in rep)
check("T9h 3 signals pending in state",
      len(json.load(open(os.path.join(WORK, "state.json")))["pending"]) == 3)
run_sweep("10:35")
tj = sc.read_csv_rows(sc.TJ_FILE)
check("T9i retrace filled all 3 -> journal rows opened",
      len(tj) == 3 and all(r["Status"] == "OPEN" for r in tj),
      str(len(tj)))
check("T9j fill rows keep pattern/grade/timeframe",
      tj and tj[0]["Grade"] == "PATTERN-A"
      and tj[0]["Pattern"] == "P1|LONG|E|U|A"
      and tj[0]["Timeframe"] == "15m")
check("T9k library NOT rebuilt on the second sweep",
      sc.load_library(TODAY) is not None)
run_sweep("15:40")
tj = sc.read_csv_rows(sc.TJ_FILE)
check("T9l WRAP square-off closes every row",
      len(tj) == 3 and all(r["Status"] == "CLOSED" for r in tj))
check("T9m graded WINs with T1/T2 hit flags and MaxR",
      all(r["Result"] == "WIN" and r["T1Hit"] == "Y" and r["T2Hit"] == "Y"
          and float(r["MaxR"]) >= 3.0 for r in tj), str(tj[0]))
check("T9n EOD snapshot shows the accuracy lab",
      "EOD learning" in open(os.path.join(
          WORK, "reports", "report_2026-12-18.md")).read())
ds = sc.read_csv_rows(sc.DS_FILE)
check("T9o daily summary T1/T2 accuracy columns",
      ds and ds[-1]["T1HitPct"] == "100.0" and ds[-1]["Trades"] == "3",
      str(ds))

# ------------------------------------------------------------------
# T10: cap - a pre-loaded 10-TRADE book withholds the 11th signal
# ------------------------------------------------------------------
clean()
shutil.rmtree(os.path.join(WORK, "journal"), ignore_errors=True)
os.makedirs(os.path.join(WORK, "journal"))
pre = []
for i in range(10):
    r10 = dict(row)
    r10.update({"TradeID": f"X{i}", "Date": str(TODAY), "Mode": "TRADE",
                "Status": "CLOSED", "PnL_R": "1.000", "Result": "WIN"})
    pre.append(r10)
sc.write_csv_rows(sc.TJ_FILE, sc.TJ_COLS, pre)
TG.clear()
run_sweep("10:05")
rep = open(os.path.join(WORK, "reports",
                        "report_2026-12-18.md")).read()
check("T10a no TRADE card at the cap", "[NEW][TRADE" not in rep)
check("T10b withheld self-study line shown",
      "Not alerted this sweep" in rep and "self-study" in rep)
check("T10c stop-trading Telegram sent once",
      any("STOP TRADING" in t for t in TG))
tj = sc.read_csv_rows(sc.TJ_FILE)
check("T10d book still exactly 10 TRADE rows",
      sc.trades_taken_today(tj, TODAY) == 10)
run_sweep("10:35")
tj = sc.read_csv_rows(sc.TJ_FILE)
track = [r for r in tj if r["Mode"] == "TRACKING"]
check("T10e post-cap fills journaled as TRACKING self-study",
      len(track) == 3 and all(r["Status"] == "OPEN" for r in track),
      str(len(track)))

# ------------------------------------------------------------------
# T11: total data failure -> loud alert + exit code 1
# ------------------------------------------------------------------
clean()
sc.fetch = lambda symbols, period, interval: {}
TG.clear()
try:
    sc.main()
    code = 0
except SystemExit as e:
    code = e.code
check("T11a data failure exits non-zero (red Actions run)", code == 1,
      str(code))
check("T11b Telegram alert sent", any("SCANNER DATA FAILURE" in t
                                      for t in TG))
sc.fetch = fake_fetch

# ------------------------------------------------------------------
# T12: sweep-gap warning retained
# ------------------------------------------------------------------
now15 = dt.datetime(2026, 12, 18, 10, 35, tzinfo=IST)
check("T12a normal gap silent", sc.sweep_delay_note("10:25", now15) == "")
w = sc.sweep_delay_note("09:50", now15)
check("T12b 45-min gap warns with slot count",
      "Sweep gap" in w and "4 x 10-min" in w and "09:50" in w, w)
check("T12c garbage/negative silent",
      sc.sweep_delay_note("", now15) == ""
      and sc.sweep_delay_note("23:59", now15) == "")

# ------------------------------------------------------------------
# T13: fire_mode - goal routing: winning patterns trade, failing
# patterns go to the study channel, cap still demotes
# ------------------------------------------------------------------
m, why = sc.fire_mode(0)
check("T13a under cap -> TRADE", m == "TRADE" and why == "")
m, why = sc.fire_mode(9)
check("T13b slot 10 -> TRADE", m == "TRADE")
m, why = sc.fire_mode(10)
check("T13c cap -> TRACKING self-study",
      m == "TRACKING" and "self-study" in why)
m, why = sc.fire_mode(0, "PATTERN-C", 5, 0.30)
check("T13d failing pattern C (n>=4) -> TRACKING study only",
      m == "TRACKING" and "study only" in why and "30%" in why, why)
m, why = sc.fire_mode(0, "PATTERN-C", 3, 0.30)
check("T13e C with tiny sample n<4 stays TRADE (noise guard)",
      m == "TRADE" and why == "")
m, why = sc.fire_mode(0, "PATTERN-B", 5, 0.50)
check("T13f winning pattern B -> TRADE", m == "TRADE" and why == "")
m, why = sc.fire_mode(0, "PATTERN-A", 6, 0.64)
check("T13g winning pattern A -> TRADE", m == "TRADE" and why == "")
m, why = sc.fire_mode(0, "BASE", 0, 0.0)
check("T13h BASE (cold start, empty library) -> TRADE",
      m == "TRADE" and why == "")
cap_over = sc.fire_mode(10, "PATTERN-A", 6, 0.64)
check("T13i cap outranks grade -> TRACKING",
      cap_over[0] == "TRACKING" and "self-study" in cap_over[1])

# ------------------------------------------------------------------
# T14: PREP watchlist
# ------------------------------------------------------------------
clean()
run_sweep("09:25")
rep = open(os.path.join(WORK, "reports",
                        "report_2026-12-18.md")).read()
check("T14a PREP report written", "Pre-market watchlist" in rep)
check("T14b PREP names P4 candidates", "P4 candidates today" in rep)

# ------------------------------------------------------------------
# T15: LEARN_DAYS env knob + merge_journal (closed learning loop)
# ------------------------------------------------------------------
os.environ["LEARN_DAYS"] = "10"
check("T15a env override 10", sc.learn_days_from_env() == 10)
os.environ["LEARN_DAYS"] = "99"
check("T15b clamped to 15", sc.learn_days_from_env() == 15)
os.environ["LEARN_DAYS"] = "1"
check("T15c clamped to 3", sc.learn_days_from_env() == 3)
os.environ["LEARN_DAYS"] = "garbage"
check("T15d invalid falls back to 5", sc.learn_days_from_env() == 5)
os.environ["LEARN_DAYS"] = ""
check("T15e empty falls back to 5", sc.learn_days_from_env() == 5)

def jrow(date, key, maxr, t1="Y", t2="N", t3="N", t4="N", t5="N"):
    return {"Date": date, "Pattern": key, "MaxR": str(maxr),
            "T1Hit": t1, "T2Hit": t2, "T3Hit": t3, "T4Hit": t4,
            "T5Hit": t5}

lib15 = sc.build_library(INTRA, DAILY_MAP, TODAY, log=lambda *a: None)
before = dict(lib15["full"]["P1|LONG|E|U|A"])   # snapshot, not a reference
rows15 = [
    jrow("2026-12-17", "P1|LONG|E|U|A", 2.5,
         t1="Y", t2="Y", t3="Y"),          # real past fill, same bucket
    jrow("2026-12-18", "P1|LONG|E|U|A", 1.0, t1="Y"),   # TODAY -> ignored
    jrow("2026-12-17", "", 1.0, t1="Y"),                # legacy -> ignored
    jrow("2026-12-17", "P3|SHORT|M", -1.0),             # malformed key
]
merged = sc.merge_journal(lib15, rows15, TODAY, log=lambda *a: None)
after = lib15["full"]["P1|LONG|E|U|A"]
check("T15f only strict-past v5 rows merge", merged == 1, str(merged))
check("T15g bucket n blended 15 -> 16", after["n"] == before["n"] + 1,
      str(after))
check("T15h bucket t1 blended +1", after["t1"] == before["t1"] + 1)
check("T15i bucket t3 blended +1", after["t3"] == before["t3"] + 1)
check("T15j bucket sum_maxr blended (+2.5)",
      abs(after["sum_maxr"] - before["sum_maxr"] - 2.5) < 1e-9)
check("T15k logic_side blended",
      lib15["logic_side"]["P1|LONG"]["n"] == 16)
check("T15l phase blended", lib15["phase"]["P1|LONG|E"]["n"] == 16)
check("T15m global blended", lib15["global"]["n"] == 16)
check("T15n journal_rows stamped on lib",
      lib15.get("journal_rows") == 1)
check("T15o malformed key never creates a bucket",
      lib15["full"].get("P3|SHORT|M") is None)  # 3-field key skipped
lib15b = sc.build_library(INTRA, DAILY_MAP, TODAY, log=lambda *a: None)
sc.merge_journal(lib15b, [jrow("2026-12-16", "P2|LONG|M|F|A", 1.2,
                               t1="Y")], TODAY, log=lambda *a: None)
check("T15p journal-only bucket appears with n=1",
      lib15b["full"].get("P2|LONG|M|F|A", {}).get("n") == 1)
check("T15q journal-only bucket falls down the ladder to global",
      (lambda g: g["grade"] == "PATTERN-A" and g["level"] == "global")(
          sc.pattern_grade(lib15b, "P2", "LONG",
                           {"phase": "M", "gap": "F", "vwap": "A"})))
check("T15r merge with no lib is a no-op",
      sc.merge_journal(None, rows15, TODAY) == 0)
lib15c = sc.build_library(INTRA, DAILY_MAP, TODAY, log=lambda *a: None)
sc.save_library(lib15c, TODAY)
sc.merge_journal(lib15c, [jrow("2026-12-16", "P2|LONG|M|F|A", 1.2,
                               t1="Y")], TODAY, log=lambda *a: None)
check("T15s save-before-merge keeps patterns.json replay-only",
      json.load(open(os.path.join(WORK, "patterns.json")))
      .get("journal_rows") is None
      and json.load(open(os.path.join(WORK, "patterns.json")))
      ["global"]["n"] == 15)

print()
if fails:
    print(f"{len(fails)} PATTERN TEST(S) FAILED: " + ", ".join(fails))
    raise SystemExit(1)
print("ALL PATTERN-SCANNER TESTS PASSED")
