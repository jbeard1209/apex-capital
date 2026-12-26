#!/usr/bin/env python3
"""
APEX CAPITAL — FROZEN-TEAM SCORECARD (paper only, places no orders)
====================================================================
Jack, 2026-12-26: freeze every team except First Eagle, fix the frozen teams'
bugs in the background "so that one day we can reopen those ones too". Fixing
bugs does not make picks good: R&D's picks Jul-Dec 2026 (n=319) beat SPY by
+0.27% over 20 days but trailed their OWN sector ETF by -0.02%, and conviction-5
picks did worst (audit/2026-12-23-skeena-process-test.md). So a frozen team
comes back only by showing, on paper, that its picks beat the S&P 500.

This module records each frozen team's would-be buys from the files the team
already writes, and scores every one of them against SPY (and, for the stock
pickers, against the pick's own sector ETF) over the next 20 trading days.

THE REOPENING TEST (one per team; constants below)
    Scored:   every would-be buy, at most one per team, symbol and calendar month
              (the same stock picked 20 days running is one bet, not 20).
    Clock:    entry = close of the first trading day AFTER the pick date (no
              same-day look-ahead); exit = close 20 trading days later.
    Against:  SPY over the same dates (Jack's rule), and for R&D and ML also the
              pick's own sector ETF: beating SPY by owning a hot sector is the
              sector's return, not the team's.
    Counted:  only picks made on/after the freeze (FREEZE_DATE). Older picks are
              shown as context; the team being judged is the one that exists now.
    Pass:     >= MIN_PICKS scored picks across >= MIN_MONTHS calendar months,
              mean excess over SPY > 0 with t >= T_PASS, at least 2 in 3 of
              those months beating SPY on average, and (stock pickers) mean
              excess over the sector ETF > 0.
              Why 40: a 20-day pick's excess return has a spread of about 9.3%,
              so ~39 picks are needed to tell a +3% edge from luck at t = 2.
    Result:   NO_PICKS / COLLECTING / NOT_EARNED / PASSED_ASK_JACK.
              PASSED_ASK_JACK never reopens anything. The freeze (data/buy_pause.json,
              risk_gate) is untouched by this module; reopening is Jack's call.

Sources (this host's data/, read-only):
    R&D    rd_ml_history.json top_picks (every rd_team_leader run, BUY_NEW), sector
           from research_team_report.json "specialty", else rd_team_leader's
           SECTOR_UNIVERSE watchlists.
    ML     ml_live_picks_log.json rows with a ticker (none while the model is
           below its AUC gate: that is NO_PICKS, and correctly so).
    Macro  etf_pod_orders.json target_holdings (pod3 ETF board's target list).
    FI     fi_approved_picks.json approved with action BUY.

Usage (VM; prices come from Alpaca daily bars, the same keys scoreboard uses):
    python3 frozen_team_scorecard.py --record    # ingest picks, price, score, write files
    python3 frozen_team_scorecard.py --report    # print the last scorecard (read-only)
    python3 frozen_team_scorecard.py --json      # print data/frozen_team_scorecard.json
Writes only data/frozen_team_picks.json and data/frozen_team_scorecard.json.
"""
from __future__ import annotations

import ast
import json
import math
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE = Path(__file__).parent
DATA = BASE / "data"
PICKS_PATH = DATA / "frozen_team_picks.json"
SCORECARD_PATH = DATA / "frozen_team_scorecard.json"

FREEZE_DATE = "2026-12-23"        # PR 124 freeze went live 2026-12-23 11:05Z
HORIZON_DAYS = 20                 # trading days
MIN_PICKS = 40
MIN_MONTHS = 3
T_PASS = 2.0
BENCH = "SPY"

TEAMS = ("R&D", "ML", "Macro", "FI")
STOCK_PICKERS = frozenset({"R&D", "ML"})   # also judged against their sector ETF


# ── small helpers ────────────────────────────────────────────────────────────
def _load_json(p, default):
    try:
        return json.loads(Path(p).read_text())
    except (OSError, ValueError):
        return default


def _atomic_write(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
    os.replace(tmp, path)


def _day(ts):
    """'YYYY-MM-DD' from a date or ISO timestamp string, else None."""
    s = str(ts or "")[:10]
    try:
        datetime.strptime(s, "%Y-%m-%d")
        return s
    except ValueError:
        return None


def sector_universe(path=BASE / "rd_team_leader.py"):
    """rd_team_leader.SECTOR_UNIVERSE read by AST: importing that module would run
    a 1,500-line agent's imports for one dict."""
    try:
        tree = ast.parse(Path(path).read_text())
    except (OSError, SyntaxError):
        return {}
    for node in tree.body:
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and getattr(node.targets[0], "id", "") == "SECTOR_UNIVERSE"):
            try:
                return ast.literal_eval(node.value)
            except ValueError:
                return {}
    return {}


def sector_maps(universe):
    """(sector name -> ETF, ticker -> ETF) from SECTOR_UNIVERSE."""
    by_sector = {k: v.get("etf") for k, v in universe.items() if v.get("etf")}
    by_ticker = {}
    for v in universe.values():
        for t in v.get("watchlist", []) or []:
            by_ticker.setdefault(t, v.get("etf"))
    return by_sector, by_ticker


# ── 1. collect would-be buys from each team's own files ─────────────────────
def pick(team, symbol, day, source, sector_etf=None, conviction=None):
    return {"team": team, "symbol": str(symbol).upper(), "pick_date": day,
            "source": source, "sector_etf": sector_etf, "conviction": conviction}


def collect_rd(history, report, universe):
    by_sector, by_ticker = sector_maps(universe)
    rep_etf = {}
    for r in (report or {}).get("recommendations", []) or []:
        etf = by_sector.get(r.get("specialty"))
        if r.get("ticker") and etf:
            rep_etf[r["ticker"]] = etf
    out = []
    for run in history if isinstance(history, list) else []:
        d = _day(run.get("date") or run.get("ts"))
        for p in run.get("top_picks", []) or []:
            t = p.get("ticker")
            if d and t and str(p.get("action", "")).upper().startswith("BUY"):
                out.append(pick("R&D", t, d, "rd_ml_history.top_picks",
                                rep_etf.get(t) or by_ticker.get(t), p.get("conviction")))
    return out


def collect_ml(log):
    out = []
    for p in (log or {}).get("picks", []) if isinstance(log, dict) else []:
        d = _day(p.get("pick_date"))
        if d and p.get("ticker"):
            out.append(pick("ML", p["ticker"], d, "ml_live_picks_log",
                            None, p.get("conviction")))
    return out


def collect_macro(orders):
    d = _day((orders or {}).get("generated_at"))
    return [pick("Macro", t, d, "etf_pod_orders.target_holdings")
            for t in (orders or {}).get("target_holdings", []) or [] if d and t]


def collect_fi(approved):
    d = _day((approved or {}).get("generated_at"))
    return [pick("FI", a["ticker"], d, "fi_approved_picks", None, a.get("conviction"))
            for a in (approved or {}).get("approved", []) or []
            if d and a.get("ticker") and str(a.get("action", "BUY")).upper().startswith("BUY")]


def collect_all(data=DATA, universe=None):
    universe = sector_universe() if universe is None else universe
    return (collect_rd(_load_json(data / "rd_ml_history.json", []),
                       _load_json(data / "research_team_report.json", {}), universe)
            + collect_ml(_load_json(data / "ml_live_picks_log.json", {}))
            + collect_macro(_load_json(data / "etf_pod_orders.json", {}))
            + collect_fi(_load_json(data / "fi_approved_picks.json", {})))


def merge(existing, new):
    """Keep the FIRST pick per (team, symbol, month, era): repeats of the same idea
    are one bet. Era (before/after FREEZE_DATE) is in the key so a stock picked
    Dec 10 and again Dec 24 still counts once toward the reopening test. A later
    sighting may fill a missing sector ETF, nothing else."""
    book = {}
    for p in list(existing) + list(new):
        k = (p["team"], p["symbol"], p["pick_date"][:7], p["pick_date"] >= FREEZE_DATE)
        if k not in book or p["pick_date"] < book[k]["pick_date"]:
            keep = dict(p)
            if k in book and not keep.get("sector_etf"):
                keep["sector_etf"] = book[k].get("sector_etf")
            book[k] = keep
        elif not book[k].get("sector_etf") and p.get("sector_etf"):
            book[k]["sector_etf"] = p["sector_etf"]
    return sorted(book.values(), key=lambda p: (p["pick_date"], p["team"], p["symbol"]))


# ── 2. score each pick ───────────────────────────────────────────────────────
def window(calendar, pick_date, horizon=HORIZON_DAYS):
    """(entry_day, exit_day) on the benchmark's trading calendar, exit None if
    the 20 days have not passed yet. Entry is the first day AFTER the pick."""
    days = sorted(calendar)
    after = [d for d in days if d > pick_date]
    if not after:
        return None, None
    i = days.index(after[0])
    j = i + horizon
    return days[i], (days[j] if j < len(days) else None)


def _ret(closes, a, z):
    pa, pz = (closes or {}).get(a), (closes or {}).get(z)
    if not pa or not pz:
        return None
    return pz / pa - 1.0


def score_pick(p, closes, horizon=HORIZON_DAYS):
    """Adds entry/exit days and returns in % to a copy of the pick. status:
    PENDING (20 days not up), NO_PRICE (symbol unpriced: excluded, shown), SCORED."""
    s = dict(p)
    a, z = window(closes.get(BENCH, {}), p["pick_date"], horizon)
    s.update(entry_day=a, exit_day=z, ret_pct=None, vs_spy_pct=None, vs_sector_pct=None)
    if a is None or z is None:
        s["status"] = "PENDING"
        return s
    r, b = _ret(closes.get(p["symbol"]), a, z), _ret(closes.get(BENCH), a, z)
    if r is None or b is None:
        s["status"] = "NO_PRICE"
        return s
    s["ret_pct"] = round(100 * r, 3)
    s["vs_spy_pct"] = round(100 * (r - b), 3)
    sec = p.get("sector_etf")
    if sec and sec != p["symbol"]:
        rs = _ret(closes.get(sec), a, z)
        if rs is not None:
            s["vs_sector_pct"] = round(100 * (r - rs), 3)
    s["status"] = "SCORED"
    return s


def stats(xs):
    xs = [x for x in xs if x is not None]
    n = len(xs)
    if n == 0:
        return {"n": 0, "mean": None, "sd": None, "t": None, "beat_pct": None}
    m = sum(xs) / n
    sd = math.sqrt(sum((x - m) ** 2 for x in xs) / (n - 1)) if n > 1 else None
    t = (m / (sd / math.sqrt(n))) if sd else None
    return {"n": n, "mean": round(m, 3), "sd": None if sd is None else round(sd, 3),
            "t": None if t is None else round(t, 2),
            "beat_pct": round(100 * sum(1 for x in xs if x > 0) / n, 1)}


def verdict(team, scored_since_freeze, recorded_since_freeze):
    """The reopening test for one team. Returns (status, reasons)."""
    if not recorded_since_freeze:
        return "NO_PICKS", [f"no would-be buys recorded since {FREEZE_DATE}"]
    done = [s for s in scored_since_freeze if s["status"] == "SCORED"]
    spy = stats([s["vs_spy_pct"] for s in done])
    months = len({s["pick_date"][:7] for s in done})
    need = []
    if spy["n"] < MIN_PICKS:
        need.append(f"{spy['n']}/{MIN_PICKS} picks scored")
    if months < MIN_MONTHS:
        need.append(f"{months}/{MIN_MONTHS} months")
    if need:
        return "COLLECTING", need
    fails = []
    if not (spy["mean"] is not None and spy["mean"] > 0 and (spy["t"] or 0) >= T_PASS):
        fails.append(f"vs SPY mean {spy['mean']:+.2f}% t={spy['t']} (needs > 0 and t >= {T_PASS})")
    by_month = {}
    for x in done:
        by_month.setdefault(x["pick_date"][:7], []).append(x["vs_spy_pct"])
    up = sum(1 for v in by_month.values() if sum(v) > 0)
    if 3 * up < 2 * len(by_month):
        # Picks in one month share that month's market: one hot month can carry
        # the t-stat (R&D Jul-Nov 2026: Aug -1.7%, Oct +2.7% per pick).
        fails.append(f"only {up} of {len(by_month)} months beat SPY (needs 2 in 3)")
    if team in STOCK_PICKERS:
        sec = stats([s["vs_sector_pct"] for s in done])
        if not (sec["mean"] is not None and sec["mean"] > 0):
            fails.append(f"vs own sector ETF mean {sec['mean']} (needs > 0)")
    if fails:
        return "NOT_EARNED", fails
    return "PASSED_ASK_JACK", ["meets the test on paper; reopening is Jack's decision"]


def build(picks, closes, today):
    scored = [score_pick(p, closes) for p in picks]
    teams = {}
    for team in TEAMS:
        mine = [s for s in scored if s["team"] == team]
        now = [s for s in mine if s["pick_date"] >= FREEZE_DATE]
        before = [s for s in mine if s["pick_date"] < FREEZE_DATE]
        status, why = verdict(team, now, now)
        # The same test run on the pre-freeze picks: what it WOULD have said.
        # Context only; it is not the team being judged.
        old_status, old_why = verdict(team, before, before)
        row = {"status": status, "why": why,
               "since_freeze": {
                   "recorded": len(now),
                   "pending": sum(1 for s in now if s["status"] == "PENDING"),
                   "no_price": sum(1 for s in now if s["status"] == "NO_PRICE"),
                   "vs_spy": stats([s["vs_spy_pct"] for s in now if s["status"] == "SCORED"]),
                   "vs_sector": stats([s["vs_sector_pct"] for s in now if s["status"] == "SCORED"]),
                   "months": len({s["pick_date"][:7] for s in now if s["status"] == "SCORED"}),
                   "last_pick": max((s["pick_date"] for s in now), default=None)},
               "before_freeze": {
                   "recorded": len(before),
                   "vs_spy": stats([s["vs_spy_pct"] for s in before if s["status"] == "SCORED"]),
                   "vs_sector": stats([s["vs_sector_pct"] for s in before if s["status"] == "SCORED"]),
                   "test_would_have_said": old_status, "why": old_why},
               "last_pick_any": max((s["pick_date"] for s in mine), default=None)}
        teams[team] = row
    return {"date": today, "freeze_date": FREEZE_DATE, "horizon_days": HORIZON_DAYS,
            "test": {"min_picks": MIN_PICKS, "min_months": MIN_MONTHS, "t_pass": T_PASS,
                     "benchmark": BENCH, "stock_pickers_vs_sector": sorted(STOCK_PICKERS)},
            "places_orders": False, "teams": teams, "picks": scored}


# ── 3. prices (VM: Alpaca daily bars, split+dividend adjusted) ──────────────
def fetch_closes(symbols, start):
    from dotenv import load_dotenv
    load_dotenv(BASE / ".env")
    from alpaca.data.historical import StockHistoricalDataClient
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame
    from alpaca.data.enums import Adjustment
    md = StockHistoricalDataClient(os.environ["ALPACA_API_KEY"], os.environ["ALPACA_SECRET_KEY"])
    syms = sorted(set(symbols) | {BENCH})
    out = {}
    for i in range(0, len(syms), 100):
        chunk = syms[i:i + 100]
        try:
            data = md.get_stock_bars(StockBarsRequest(
                symbol_or_symbols=chunk, timeframe=TimeFrame.Day, adjustment=Adjustment.ALL,
                start=datetime.strptime(start, "%Y-%m-%d").replace(tzinfo=timezone.utc)
                - timedelta(days=7))).data
        except Exception as e:          # one bad symbol must not blank the batch
            print(f"  price batch failed ({type(e).__name__}: {e}); retrying one by one")
            data = {}
            for s in chunk:
                try:
                    data.update(md.get_stock_bars(StockBarsRequest(
                        symbol_or_symbols=s, timeframe=TimeFrame.Day,
                        adjustment=Adjustment.ALL,
                        start=datetime.strptime(start, "%Y-%m-%d").replace(
                            tzinfo=timezone.utc) - timedelta(days=7))).data)
                except Exception:
                    pass
        for s, bars in data.items():
            out[s] = {b.timestamp.date().isoformat(): float(b.close) for b in bars}
    return out


# ── 4. report ────────────────────────────────────────────────────────────────
def _f(v, pct=True):
    return "n/a" if v is None else (f"{v:+.2f}%" if pct else f"{v}")


def render(card):
    t = card["test"]
    lines = [f"APEX FROZEN-TEAM SCORECARD {card['date']}   (paper only, no orders)",
             f"Test: >= {t['min_picks']} would-be buys made since {card['freeze_date']}, "
             f"over >= {t['min_months']} months, each held {card['horizon_days']} trading days; "
             f"mean vs SPY > 0 with t >= {t['t_pass']} and 2 in 3 months ahead; R&D and ML must also beat their "
             f"own sector ETF. Passing never reopens a team: Jack decides.",
             f"{'team':6} {'status':16} {'picks':>5} {'scored':>6} {'months':>6} "
             f"{'vs SPY':>8} {'t':>5} {'beat%':>5} {'vs sector':>9}   same test on pre-freeze picks"]
    for team, r in card["teams"].items():
        s, b = r["since_freeze"], r["before_freeze"]
        lines.append(
            f"{team:6} {r['status']:16} {s['recorded']:>5} {s['vs_spy']['n']:>6} {s['months']:>6} "
            f"{_f(s['vs_spy']['mean']):>8} {_f(s['vs_spy']['t'], False):>5} "
            f"{_f(s['vs_spy']['beat_pct'], False):>5} {_f(s['vs_sector']['mean']):>9}   "
            f"{b['test_would_have_said']}: n={b['vs_spy']['n']} vs SPY {_f(b['vs_spy']['mean'])} "
            f"t={_f(b['vs_spy']['t'], False)}, vs sector {_f(b['vs_sector']['mean'])}")
        lines.append(f"       {'; '.join(r['why'])}; last pick {r['last_pick_any'] or 'never'}")
    return "\n".join(lines) + "\n"


def record(today=None, data=DATA, closes_fn=fetch_closes):
    today = today or datetime.now(timezone.utc).date().isoformat()
    old = _load_json(data / PICKS_PATH.name, {}).get("picks", [])
    picks = merge(old, collect_all(data))
    _atomic_write(data / PICKS_PATH.name,
                  json.dumps({"updated": today, "picks": picks}, indent=1) + "\n")
    syms = {p["symbol"] for p in picks} | {p["sector_etf"] for p in picks if p.get("sector_etf")}
    start = min((p["pick_date"] for p in picks), default=today)
    card = build(picks, closes_fn(sorted(syms), start) if picks else {}, today)
    _atomic_write(data / SCORECARD_PATH.name, json.dumps(card, indent=1) + "\n")
    return card


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if "--record" in argv:
        card = record()
        print(render(card), end="")
        return 0
    card = _load_json(SCORECARD_PATH, None)
    if card is None:
        print(f"no frozen-team scorecard yet at {SCORECARD_PATH} (run --record on the VM)")
        return 2
    print(json.dumps(card, indent=1) if "--json" in argv else render(card), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
