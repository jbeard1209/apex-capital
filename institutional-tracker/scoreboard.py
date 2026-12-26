#!/usr/bin/env python3
"""
APEX CAPITAL — THE SCOREBOARD
=============================
One table that answers "is it making money, and does it beat the S&P 500?",
rebuilt every day from the broker's own fill history, so it cannot drift from
the account the way the pod ledgers did.

Why this exists (2026-12-23): a year in, the firm had no lifetime number per
team. `pod_pnl_history` read `pnl_lifetime = 0` for every pod, pod1's ledger
said −$4,009 against −$689 from the fills, and 81% of trades could not be tied
to any team. Jack then froze every team except First Eagle (FE), so the books
that matter are:

    First Eagle   every order the FE process placed (stamp source fe*, an
                  order-ledger "team" of FE, or the two manual FE-lane buys)
    Legacy        everything else: the pre-freeze book running off under the
                  stop-loss / take-profit / max-hold exits
    Account       broker equity against the $100,000 start

For each book: trades, closed lots, win %, realized $, open $, total $, peak
capital, return on peak capital, and **SPY on the same money**: what each lot's
cost would have made in SPY over the same dates (entry fill -> exit fill, or
today if still open). "vs SPY" is total $ minus that.

Reconciliation is part of the score, not a separate monitor: the lots' P&L must
equal broker equity minus $100,000 within RECONCILE_TOL_USD (dividends and
cash interest explain a small gap; it was +$46 on 2026-12-23). If it does not
close, the status is DOES_NOT_RECONCILE and the report says so first, instead
of showing numbers nobody should trust.

Usage (VM; it has the Alpaca keys):
    python3 scoreboard.py --record   # fetch fills, write data/scoreboard.json + history row
    python3 scoreboard.py --report   # print the last recorded scoreboard (read-only)
    python3 scoreboard.py --json     # print data/scoreboard.json (read-only)
    python3 scoreboard.py --history-csv   # print the daily history (read-only)
Places no orders. Reads the broker; writes only the two scoreboard files.
"""
from __future__ import annotations

import csv
import io
import json
import os
import socket
import sys
import tempfile
from collections import defaultdict, deque
from datetime import datetime, date, timedelta, timezone
from pathlib import Path

BASE = Path(__file__).parent
DATA = BASE / "data"
SCOREBOARD_PATH = DATA / "scoreboard.json"
HISTORY_PATH = DATA / "scoreboard_history.csv"

START_EQUITY = 100000.0
INCEPTION = "2026-03-23"          # first fill on the paper account
RECONCILE_TOL_USD = 100.0
BOOKS = ("First Eagle", "Legacy")
FE = "First Eagle"
LEGACY = "Legacy"
FE_LANE_SOURCE = "Chairman manual conviction (FE lane)"
FE_TEAMS = frozenset({"pod_fe", "fe", "first eagle", "first_eagle"})
HISTORY_COLS = ("date", "book", "trades", "closed", "realized_usd", "open_usd",
                "total_usd", "spy_same_money_usd", "vs_spy_usd", "equity",
                "reconcile_gap_usd", "status")


# ── attribution ──────────────────────────────────────────────────────────────
def _stamp_source(client_order_id) -> str:
    try:
        from order_ledger import parse_stamp
        st = parse_stamp(client_order_id)
    except Exception:
        parts = str(client_order_id or "").split("-")
        st = {"source": parts[2]} if len(parts) == 4 and parts[0] == "apex" else None
    return (st or {}).get("source", "") or ""


def book_of(order_id, client_order_id, symbol, ledger_team=None, buy_log_source=None,
            fe_manual_symbols=frozenset()) -> str:
    """Which book an OPENING fill belongs to. First match wins:
      1 the order ledger recorded a team at submission (PR 127: the deciding
        team, not the placing module); "unattributed" falls through
      2 the stamp's source module is an FE module (fe_executor -> "feexecutor")
      3 state.json buy_log says the FE lane placed it (by order id, or by
        symbol + a "chairman-" client id for the two id-less July rows)
      4 everything else is Legacy."""
    team = str(ledger_team or "").strip().lower()
    if team and team != "unattributed":
        # order_ledger "team" (PR 127) is pod_ledger's attribution: "pod_fe" for
        # the FE order step, pod1_rd / pod3_macro / hedge / fi / board otherwise.
        return FE if team in FE_TEAMS else LEGACY
    if _stamp_source(client_order_id).lower().startswith("fe"):
        return FE
    if buy_log_source == FE_LANE_SOURCE:
        return FE
    if str(client_order_id or "").startswith("chairman") and symbol in fe_manual_symbols:
        return FE
    return LEGACY


# ── lots ─────────────────────────────────────────────────────────────────────
def build_lots(fills, book_fn):
    """FIFO lots from fills sorted by time. A fill is a dict with id, client_order_id,
    symbol, side ('buy'/'sell'), qty, price, date ('YYYY-MM-DD').
    Closing fills match the oldest opposite lot of the same symbol; the P&L
    belongs to the book that opened the lot. Returns (lots, open_qty_by_symbol)."""
    lots = {}
    book_q = defaultdict(deque)
    for f in sorted(fills, key=lambda x: (x["date"], x.get("ts", ""))):
        q, px, s = float(f["qty"]), float(f["price"]), f["symbol"]
        sgn = 1 if str(f["side"]).lower().endswith("buy") else -1
        rest = q
        while rest > 1e-9 and book_q[s] and book_q[s][0][0] * sgn < 0:
            lot = book_q[s][0]
            info = lots[lot[2]]
            take = min(abs(lot[0]), rest)
            info["realized"] += take * (px - lot[1]) * (1 if lot[0] > 0 else -1)
            info["exit_date"] = f["date"]
            lot[0] += take * sgn
            rest -= take
            if abs(lot[0]) <= 1e-9:
                book_q[s].popleft()
                info["closed"] = True
        if rest > 1e-9:
            lid = str(f["id"])
            lots[lid] = dict(book=book_fn(f), symbol=s, qty=rest, price=px, side=sgn,
                             entry_date=f["date"], exit_date=None, realized=0.0,
                             closed=False, open_qty=0.0, open_pl=0.0)
            book_q[s].append([rest * sgn, px, lid])
    open_qty = defaultdict(float)
    for s, dq in book_q.items():
        for qty, _px, lid in dq:
            if abs(qty) > 1e-9:
                lots[lid]["open_qty"] = qty
                open_qty[s] += qty
    return lots, dict(open_qty)


def mark(lots, prices):
    """Open P&L at the broker's current price. Returns symbols with an open lot
    and no price (unmarked: the scoreboard refuses to call that reconciled)."""
    unmarked = set()
    for info in lots.values():
        q = info["open_qty"]
        if abs(q) <= 1e-9:
            continue
        p = prices.get(info["symbol"])
        if p is None:
            unmarked.add(info["symbol"])
            continue
        info["open_pl"] = q * (float(p) - info["price"])
    return sorted(unmarked)


def spy_close_on(spy, day):
    """Last SPY close on or before `day` ({'YYYY-MM-DD': close})."""
    keys = sorted(k for k in spy if k <= day)
    return spy[keys[-1]] if keys else (spy[min(spy)] if spy else None)


def spy_same_money(info, spy, today):
    """What the lot's cost would have made in SPY over the lot's own dates."""
    a = spy_close_on(spy, info["entry_date"])
    z = spy_close_on(spy, info["exit_date"] if info["closed"] else today)
    if not a or not z:
        return None
    return info["qty"] * info["price"] * (z / a - 1.0)


# ── the table ────────────────────────────────────────────────────────────────
def score(lots, equity, spy, today, broker_qty=None, open_qty=None, unmarked=()):
    rows = {}
    for b in BOOKS:
        mine = [i for i in lots.values() if i["book"] == b]
        closed = [i for i in mine if i["closed"]]
        realized = sum(i["realized"] for i in mine)
        open_pl = sum(i["open_pl"] for i in mine)
        spy_pl = [spy_same_money(i, spy, today) for i in mine]
        spy_known = all(x is not None for x in spy_pl)
        # peak capital: the most this book had in open lots at any one moment
        events = []
        for i in mine:
            cost = i["qty"] * i["price"]
            events.append((i["entry_date"], 1, cost))
            if i["closed"]:
                events.append((i["exit_date"], 0, -cost))
        dep = peak = 0.0
        for _d, _o, c in sorted(events):
            dep += c
            peak = max(peak, dep)
        total = realized + open_pl
        rows[b] = dict(
            trades=len(mine), closed=len(closed),
            win_pct=round(100.0 * sum(i["realized"] > 0 for i in closed) / len(closed), 1)
            if closed else None,
            realized_usd=round(realized, 2), open_usd=round(open_pl, 2),
            total_usd=round(total, 2), peak_capital_usd=round(peak, 2),
            return_on_peak_pct=round(100.0 * total / peak, 2) if peak else None,
            spy_same_money_usd=round(sum(spy_pl), 2) if spy_known and mine else
            (0.0 if not mine else None),
            open_positions=len({i["symbol"] for i in mine if abs(i["open_qty"]) > 1e-9}),
        )
        sm = rows[b]["spy_same_money_usd"]
        rows[b]["vs_spy_usd"] = round(total - sm, 2) if sm is not None else None

    lot_total = sum(r["total_usd"] for r in rows.values())
    acct_pnl = (equity - START_EQUITY) if equity is not None else None
    gap = round(acct_pnl - lot_total, 2) if acct_pnl is not None else None
    s0, s1 = spy_close_on(spy, INCEPTION), spy_close_on(spy, today)
    spy_inception_pct = round(100.0 * (s1 / s0 - 1.0), 2) if s0 and s1 else None
    qty_mismatch = {}
    if broker_qty is not None and open_qty is not None:
        for s in set(broker_qty) | set(open_qty):
            if abs(float(broker_qty.get(s, 0)) - float(open_qty.get(s, 0))) > 1e-6:
                qty_mismatch[s] = [round(open_qty.get(s, 0), 4), broker_qty.get(s, 0)]
    problems = []
    if gap is None:
        problems.append("no broker equity")
    elif abs(gap) > RECONCILE_TOL_USD:
        problems.append(f"lots and broker equity differ by ${gap:,.2f} "
                        f"(tolerance ${RECONCILE_TOL_USD:,.0f})")
    if qty_mismatch:
        problems.append(f"rebuilt quantity != broker quantity for {sorted(qty_mismatch)}")
    if unmarked:
        problems.append(f"open lots with no broker price: {list(unmarked)}")
    if not spy:
        problems.append("no SPY prices")
    account = dict(
        equity=round(equity, 2) if equity is not None else None,
        pnl_usd=round(acct_pnl, 2) if acct_pnl is not None else None,
        pnl_pct=round(100.0 * acct_pnl / START_EQUITY, 2) if acct_pnl is not None else None,
        spy_since_inception_pct=spy_inception_pct,
        spy_on_100k_usd=round(START_EQUITY * spy_inception_pct / 100.0, 2)
        if spy_inception_pct is not None else None,
        lots_total_usd=round(lot_total, 2), reconcile_gap_usd=gap,
    )
    if account["pnl_usd"] is not None and account["spy_on_100k_usd"] is not None:
        account["vs_spy_usd"] = round(account["pnl_usd"] - account["spy_on_100k_usd"], 2)
    return dict(
        date=today, status="RECONCILED" if not problems else "DOES_NOT_RECONCILE",
        problems=problems, books=rows, account=account, inception=INCEPTION,
        tolerance_usd=RECONCILE_TOL_USD, qty_mismatch=qty_mismatch,
    )


def month_to_date(history_rows, board):
    """Each book's total change since the last row of the previous month."""
    month = board["date"][:7]
    base = {}
    for r in history_rows:
        if r["date"][:7] < month:
            base[r["book"]] = float(r["total_usd"])
    out = {}
    for b, row in board["books"].items():
        out[b] = round(row["total_usd"] - base[b], 2) if b in base else None
    return out


# ── broker I/O (VM only) ─────────────────────────────────────────────────────
def _load_json(p, default):
    try:
        return json.loads(Path(p).read_text())
    except (OSError, ValueError):
        return default


def fetch_broker(today=None):
    """Fills, current prices and quantities, equity, SPY closes. Read-only."""
    from dotenv import load_dotenv
    load_dotenv(BASE / ".env")
    from alpaca.trading.client import TradingClient
    from alpaca.trading.requests import GetOrdersRequest
    from alpaca.trading.enums import QueryOrderStatus
    from alpaca.data.historical import StockHistoricalDataClient
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame
    key, sec = os.environ["ALPACA_API_KEY"], os.environ["ALPACA_SECRET_KEY"]
    c = TradingClient(key, sec, paper=True)
    md = StockHistoricalDataClient(key, sec)
    now = datetime.now(timezone.utc)
    orders, until = [], now
    while True:
        b = c.get_orders(GetOrdersRequest(status=QueryOrderStatus.CLOSED, limit=500,
                                          after=datetime(2020, 1, 1, tzinfo=timezone.utc),
                                          until=until, direction="desc"))
        if not b:
            break
        orders += b
        if len(b) < 500:
            break
        until = min(o.submitted_at for o in b) - timedelta(microseconds=1)
    fills = [dict(id=str(o.id), client_order_id=o.client_order_id or "", symbol=o.symbol,
                  side=str(o.side).split(".")[-1].lower(), qty=float(o.filled_qty),
                  price=float(o.filled_avg_price), date=o.filled_at.date().isoformat(),
                  ts=o.filled_at.isoformat())
             for o in orders if o.filled_at and float(o.filled_qty or 0) > 0]
    pos = c.get_all_positions()
    prices = {p.symbol: float(p.current_price) for p in pos}
    broker_qty = {p.symbol: float(p.qty) for p in pos}
    equity = float(c.get_account().equity)
    bars = md.get_stock_bars(StockBarsRequest(
        symbol_or_symbols="SPY", timeframe=TimeFrame.Day,
        start=datetime(2026, 3, 1, tzinfo=timezone.utc))).data["SPY"]
    spy = {b.timestamp.date().isoformat(): float(b.close) for b in bars}
    return fills, prices, broker_qty, equity, spy


def attribution_inputs():
    """Order-ledger teams and the buy_log, read from this host's data/."""
    ledger = _load_json(DATA / "order_ledger.json", {})
    entries = ledger.get("entries", ledger) if isinstance(ledger, dict) else ledger
    team_by_id = {}
    for e in entries if isinstance(entries, list) else []:
        if isinstance(e, dict) and e.get("team"):
            for k in ("order_id", "client_order_id"):
                if e.get(k):
                    team_by_id[str(e[k])] = e["team"]
    bl = _load_json(DATA / "state.json", {}).get("buy_log", [])
    src_by_id = {str(r.get("order_id")): r.get("source") for r in bl if r.get("order_id")}
    fe_manual = frozenset(r.get("ticker") for r in bl
                          if r.get("source") == FE_LANE_SOURCE and not r.get("order_id"))
    return team_by_id, src_by_id, fe_manual


def compute(today=None, broker=None, attribution=None):
    fills, prices, broker_qty, equity, spy = broker or fetch_broker()
    team_by_id, src_by_id, fe_manual = attribution or attribution_inputs()
    today = today or datetime.now(timezone.utc).date().isoformat()

    def book_fn(f):
        return book_of(f["id"], f["client_order_id"], f["symbol"],
                       ledger_team=team_by_id.get(f["id"]) or team_by_id.get(f["client_order_id"]),
                       buy_log_source=src_by_id.get(f["id"]), fe_manual_symbols=fe_manual)

    lots, open_qty = build_lots(fills, book_fn)
    unmarked = mark(lots, prices)
    board = score(lots, equity, spy, today, broker_qty, open_qty, unmarked)
    board["fills"] = len(fills)
    board["host"] = socket.gethostname()
    return board


# ── files ────────────────────────────────────────────────────────────────────
def read_history(path=HISTORY_PATH):
    try:
        with open(path, newline="") as fh:
            return list(csv.DictReader(fh))
    except OSError:
        return []


def history_rows(board):
    out = []
    for b, r in board["books"].items():
        out.append(dict(date=board["date"], book=b, trades=r["trades"], closed=r["closed"],
                        realized_usd=r["realized_usd"], open_usd=r["open_usd"],
                        total_usd=r["total_usd"], spy_same_money_usd=r["spy_same_money_usd"],
                        vs_spy_usd=r["vs_spy_usd"], equity=board["account"]["equity"],
                        reconcile_gap_usd=board["account"]["reconcile_gap_usd"],
                        status=board["status"]))
    return out


def history_csv_text(rows):
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=HISTORY_COLS, lineterminator="\n")
    w.writeheader()
    for r in rows:
        w.writerow({k: ("" if r.get(k) is None else r.get(k)) for k in HISTORY_COLS})
    return buf.getvalue()


def _atomic_write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".")
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
    os.replace(tmp, path)


def record(board, path=SCOREBOARD_PATH, hist_path=HISTORY_PATH):
    """Write today's board and upsert today's history rows (one per book)."""
    old = [r for r in read_history(hist_path) if r["date"] != board["date"]]
    board["month_to_date_usd"] = month_to_date(old, board)
    _atomic_write(path, json.dumps(board, indent=1, default=str) + "\n")
    _atomic_write(hist_path, history_csv_text(old + history_rows(board)))
    return board


def _usd(v):
    return "n/a" if v is None else f"{v:+,.0f}"


def render(board):
    """Plain text for the email and apex-reports. Status first."""
    a = board["account"]
    lines = [f"APEX SCOREBOARD {board['date']}   {board['status']}"]
    if board["status"] != "RECONCILED":
        lines.append("  NUMBERS BELOW DO NOT RECONCILE WITH THE BROKER, DO NOT TRUST THEM:")
        lines += [f"  - {p}" for p in board["problems"]]
    lines.append(f"Account  equity ${a['equity']:,.2f}  P&L {_usd(a['pnl_usd'])} "
                 f"({a['pnl_pct']:+.2f}%)  SPY since {board['inception']}: "
                 f"{a['spy_since_inception_pct']:+.2f}% = {_usd(a['spy_on_100k_usd'])} "
                 f"on $100k  vs SPY {_usd(a.get('vs_spy_usd'))}"
                 if a["equity"] is not None and a["spy_since_inception_pct"] is not None
                 else f"Account  equity {a['equity']}  (SPY unavailable)")
    lines.append(f"{'book':12} {'trades':>6} {'closed':>6} {'win%':>5} {'realized':>9} "
                 f"{'open':>8} {'total':>8} {'SPY same $':>10} {'vs SPY':>8} {'MTD':>7} {'held':>4}")
    mtd = board.get("month_to_date_usd") or {}
    for b, r in board["books"].items():
        win = "-" if r["win_pct"] is None else f"{r['win_pct']:.0f}"
        lines.append(f"{b:12} {r['trades']:>6} {r['closed']:>6} {win:>5} "
                     f"{_usd(r['realized_usd']):>9} {_usd(r['open_usd']):>8} "
                     f"{_usd(r['total_usd']):>8} {_usd(r['spy_same_money_usd']):>10} "
                     f"{_usd(r['vs_spy_usd']):>8} {_usd(mtd.get(b)):>7} {r['open_positions']:>4}")
    lines.append(f"Lots total {_usd(a['lots_total_usd'])} vs broker {_usd(a['pnl_usd'])}: "
                 f"gap {_usd(a['reconcile_gap_usd'])} (dividends/interest; "
                 f"tolerance ${board['tolerance_usd']:,.0f})")
    return "\n".join(lines) + "\n"


def broker_trading_day(day=None):
    """True/False from Alpaca's market calendar for `day` (UTC date), or None
    when the calendar cannot be read."""
    try:
        from dotenv import load_dotenv
        load_dotenv(BASE / ".env")
        from alpaca.trading.client import TradingClient
        from alpaca.trading.requests import GetCalendarRequest
        day = day or datetime.now(timezone.utc).date()
        c = TradingClient(os.environ["ALPACA_API_KEY"], os.environ["ALPACA_SECRET_KEY"],
                          paper=True)
        return bool(c.get_calendar(GetCalendarRequest(start=day, end=day)))
    except Exception:
        return None


def _frozen_team_scorecard():
    """Score the frozen teams' would-be buys on paper (frozen_team_scorecard.py,
    2026-12-26) on the same daily run, so it needs no cron line of its own. Its
    failure is printed and never changes the scoreboard's exit code: the
    reconciliation verdict is what the cron/liveness watchers read."""
    try:
        import frozen_team_scorecard as fts
        print(fts.render(fts.record()), end="")
    except Exception as e:
        print(f"frozen-team scorecard FAILED: {type(e).__name__}: {e}")


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if "--record" in argv:
        # Not on a market holiday (2026-12-25 wrote a Friday row with no
        # trading in it). Unreadable calendar -> record as before.
        if "--force" not in argv and broker_trading_day() is False:
            print("market closed today (broker calendar): no scoreboard row recorded")
            return 0
        board = record(compute())
        print(render(board), end="")
        _frozen_team_scorecard()
        return 0 if board["status"] == "RECONCILED" else 1
    if "--history-csv" in argv:
        print(history_csv_text(read_history()), end="")
        return 0
    board = _load_json(SCOREBOARD_PATH, None)
    if board is None:
        print(f"no scoreboard yet at {SCOREBOARD_PATH} (run --record on the VM)")
        return 2
    if "--json" in argv:
        print(json.dumps(board, indent=1, default=str))
    else:
        print(render(board), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
