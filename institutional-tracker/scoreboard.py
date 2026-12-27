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

Team rows (2026-12-26, Jack approved): the same lots split a second way, by the
team whose idea each trade was: Macro/ETF, R&D, ML, FI, First Eagle, the
Manager's own (ReviewAgent) picks, the SH hedge, the momentum-short rule, the
board, and Unknown as a row of its own. Lots opened before 2026-12-25 take the
team found by the 12-26 trade trace (trade_team_history.json, with its
proven / likely / unknown confidence); newer lots take the order ledger's
team, then the order stamp, else Unknown. The team rows must add up to the
books' total, or the board does not reconcile.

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
# ── teams (2026-12-26) ───────────────────────────────────────────────────────
# Jack approved a row per team on the daily board (12-26). The two books above
# stay as they are (the freeze and the 5-day reconcile streak read them); the
# team rows split the SAME lots a second way, so they add up to the same total
# and therefore to the broker. Unknown is a row of its own, never folded into a
# team: a lot nobody can trace is shown as unknown, not guessed.
TEAM_ROWS = ("Macro/ETF", "R&D", "ML", "FI", "First Eagle", "Manager's own picks",
             "SH hedge", "Momentum shorts", "13F rule", "Board", "Unknown")
UNKNOWN = "Unknown"
# order_ledger "team" values (pod_ledger.attributing) -> row. Writers on main:
# main.py/pod_ledger pod3_macro, fi_executor fi, fe_executor pod_fe, manager_agent
# hedge + _resolve_pod_id (pod1_rd/pod2_ml/pod3_macro; "manager_review" for the
# Manager's own ReviewAgent picks once the G13/H4 fix lands), board_meeting board.
# A value not listed here goes to Unknown AND is named in team_warnings, so a
# new writer shows up instead of silently landing in R&D (G13's failure).
LEDGER_TEAM_ROWS = {"pod3_macro": "Macro/ETF", "pod1_rd": "R&D", "pod2_ml": "ML",
                    "fi": "FI", "hedge": "SH hedge", "board": "Board",
                    "manager_review": "Manager's own picks",
                    "signal_13f": "13F rule",          # H7: main.py 13F block buys
                    # H17: an undeclared exit of a short the trace says the
                    # momentum-short rule opened (pod_ledger.TRACE_ROW_TEAM).
                    "momentum_shorts": "Momentum shorts",
                    **{t: "First Eagle" for t in FE_TEAMS}}
TEAM_PREFIX = "team:"     # history CSV "book" value for a team row
TEAM_HISTORY_PATH = BASE / "trade_team_history.json"   # tracked, deployed (not data/)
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


def team_of(fill, history=None, ledger_team=None, buy_log_source=None,
            fe_manual_symbols=frozenset()):
    """(row, confidence, warning) for an OPENING fill. First match wins:
      1 the 12-26 trade trace (trade_team_history.json) for lots opened before
        2026-12-25; its confidence is kept (proven / likely / unknown)
      2 the order ledger's team, recorded at submission -> proven
        ("unattributed" falls through; an unmapped value -> Unknown + warning)
      3 First Eagle by the book rules (stamp fe*, FE-lane buy_log) -> proven
      4 an SH buy -> SH hedge (the regime/tail hedge is the only SH buyer) -> proven
      5 stamp "main": a buy is ETF Pod 3 (Step 4d), a short is the momentum-short
        rule (the only short opener) -> likely
      6 Unknown"""
    oid, coid, sym = str(fill["id"]), fill.get("client_order_id") or "", fill["symbol"]
    h = (history or {}).get(oid)
    if h:
        if h[2] == sym:
            return h[0], h[1], None
        warn = f"trace says {oid} opened {h[2]}, broker says {sym}: ignored"
    else:
        warn = None
    team = str(ledger_team or "").strip().lower()
    if team and team != "unattributed":
        if team in LEDGER_TEAM_ROWS:
            return LEDGER_TEAM_ROWS[team], "proven", warn
        return UNKNOWN, "unknown", f"order ledger team {team!r} maps to no row ({sym} {oid})"
    if book_of(oid, coid, sym, buy_log_source=buy_log_source,
               fe_manual_symbols=fe_manual_symbols) == FE:
        return "First Eagle", "proven", warn
    buy = str(fill.get("side", "")).lower().endswith("buy")
    if buy and sym == "SH":
        return "SH hedge", "proven", warn
    if _stamp_source(coid).lower() == "main":
        return ("Macro/ETF" if buy else "Momentum shorts"), "likely", warn
    return UNKNOWN, "unknown", warn


def load_team_history(path=None):
    d = _load_json(path or TEAM_HISTORY_PATH, {})
    return d.get("orders", {}) if isinstance(d, dict) else {}


# ── lots ─────────────────────────────────────────────────────────────────────
# ── corporate actions (2026-12-27, open-bugs I12) ────────────────────────────
# A split, a ticker change or a merger changes what the account holds without a
# fill. Rebuilt from fills alone, the lots then disagree with the broker's
# quantity and open P&L every day until the position is sold (and selling the
# split-created shares opens a phantom short lot), so one corporate action
# would break the 5-day reconcile streak First Eagle's buying waits on. Each
# action is applied on its date, before that day's fills (the ex-date is the
# first day the stock trades on the new basis). Cost is preserved, so realized
# P&L and "SPY on the same money" are unchanged by a split.
#   {"type": "split",        "symbol", "date", "ratio": new shares per old}
#   {"type": "rename",       "symbol", "new_symbol", "date"}
#   {"type": "stock_merger", "symbol", "new_symbol", "ratio", "date"}
#   {"type": "cash_merger",  "symbol", "cash_per_share", "date"}
#   {"type": "spin_off",     "symbol", "new_symbol", "ratio", "date"}
# A spin-off adds a lot of the new company at zero cost, owned by the parent
# lot's book and team: the parent's price drops by what the child is worth, so
# the pair still adds up to the account (how the cost should be split between
# them is a tax question the scoreboard does not need to answer).
def _apply_action(a, book_q, lots):
    s = a["symbol"]
    t = a["type"]
    if t == "spin_off":
        r = float(a.get("ratio") or 0)
        dest = a.get("new_symbol")
        if r <= 0 or not dest:
            return
        for qty, _px, lid in list(book_q.get(s, ())):
            parent = lots[lid]
            nid = f"{lid}:spin:{dest}"
            lots[nid] = dict(parent, symbol=dest, qty=abs(qty) * r, price=0.0,
                             entry_date=a["date"], exit_date=None, realized=0.0,
                             closed=False, open_qty=0.0, open_pl=0.0,
                             corporate_actions=[{"type": "spin_off", "date": a["date"],
                                                 "from": s, "ratio": r}])
            book_q[dest].append([qty * r, 0.0, nid])
        return
    if t == "cash_merger":
        cash = float(a["cash_per_share"])
        for qty, px, lid in book_q.pop(s, deque()):
            info = lots[lid]
            info["realized"] += abs(qty) * (cash - px) * (1 if qty > 0 else -1)
            info["exit_date"] = a["date"]
            info["closed"] = True
        return
    r = float(a.get("ratio") or 1.0)
    dest = a.get("new_symbol") or s
    moved = book_q.pop(s, deque())
    for lot in moved:
        lot[0] *= r
        lot[1] /= r
        info = lots[lot[2]]
        info["qty"] *= r
        info["price"] /= r
        info["symbol"] = dest
        info.setdefault("corporate_actions", []).append(
            {k: a[k] for k in ("type", "date", "ratio", "new_symbol") if k in a})
        book_q[dest].append(lot)


def build_lots(fills, book_fn, team_fn=None, actions=None):
    """FIFO lots from fills sorted by time. A fill is a dict with id, client_order_id,
    symbol, side ('buy'/'sell'), qty, price, date ('YYYY-MM-DD').
    Closing fills match the oldest opposite lot of the same symbol; the P&L
    belongs to the book that opened the lot. team_fn(fill) -> (team, confidence,
    warning) tags each lot with a team the same way. `actions` are corporate
    actions (see _apply_action), applied in date order before that day's fills.
    Returns (lots, open_qty_by_symbol)."""
    lots = {}
    book_q = defaultdict(deque)
    events = [((f["date"], 1, f.get("ts", "")), "fill", f) for f in fills]
    events += [((str(a["date"])[:10], 0, ""), "action", a) for a in (actions or [])]
    for _key, kind, f in sorted(events, key=lambda e: e[0]):
        if kind == "action":
            _apply_action(f, book_q, lots)
            continue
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
            if team_fn is not None:
                t, conf, warn = team_fn(f)
                lots[lid].update(team=t, team_conf=conf, team_warning=warn)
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
    # A short's passive twin is shorting SPY, not buying it (2026-12-27, H10):
    # without the sign, the momentum-short rule was scored against a long SPY
    # position. SH is a long position in an inverse ETF, so it keeps the long
    # comparison: "what if that money had been in SPY instead of the hedge".
    return info.get("side", 1) * info["qty"] * info["price"] * (z / a - 1.0)


# ── the table ────────────────────────────────────────────────────────────────
def _row(mine, spy, today):
    """One table row (a book or a team) from its lots."""
    closed = [i for i in mine if i["closed"]]
    realized = sum(i["realized"] for i in mine)
    open_pl = sum(i["open_pl"] for i in mine)
    spy_pl = [spy_same_money(i, spy, today) for i in mine]
    spy_known = all(x is not None for x in spy_pl)
    # peak capital: the most this book had in open lots at any one moment
    events = []
    for i in mine:
        cost = i["qty"] * i["price"]
        # entry sorts BEFORE a same-day exit (2026-12-27, H5): with the
        # exit first, a lot bought and sold the same day never counted, and
        # First Eagle's two same-day round trips ($2,342) showed peak $0.
        events.append((i["entry_date"], 0, cost))
        if i["closed"]:
            events.append((i["exit_date"], 1, -cost))
    dep = peak = 0.0
    for _d, _o, c in sorted(events):
        dep += c
        peak = max(peak, dep)
    total = realized + open_pl
    row = dict(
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
    sm = row["spy_same_money_usd"]
    row["vs_spy_usd"] = round(total - sm, 2) if sm is not None else None

    return row


def score(lots, equity, spy, today, broker_qty=None, open_qty=None, unmarked=(),
          income_usd=None):
    """income_usd: dividends, interest and fees booked by the broker (no fill
    carries them). Counted in the reconciliation, not in any book: before
    2026-12-27 (I12) they sat in the gap, which grows past the tolerance."""
    rows = {b: _row([i for i in lots.values() if i["book"] == b], spy, today)
            for b in BOOKS}
    lot_total = sum(r["total_usd"] for r in rows.values())
    acct_pnl = (equity - START_EQUITY) if equity is not None else None
    gap = (round(acct_pnl - lot_total - (income_usd or 0.0), 2)
           if acct_pnl is not None else None)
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
    teams, team_warnings = None, []
    if any("team" in i for i in lots.values()):
        teams = {}
        for t in TEAM_ROWS:
            mine = [i for i in lots.values() if i.get("team") == t]
            teams[t] = _row(mine, spy, today)
            for c in ("proven", "likely", "unknown"):
                teams[t][c] = sum(i.get("team_conf") == c for i in mine)
        stray = sorted({i.get("team") for i in lots.values()} - set(TEAM_ROWS))
        if stray:
            problems.append(f"lots with a team that has no row: {stray}")
        team_total = round(sum(r["total_usd"] for r in teams.values()), 2)
        if abs(team_total - lot_total) > 0.05:
            problems.append(f"team rows add to ${team_total:,.2f}, books to ${lot_total:,.2f}")
        team_warnings = sorted({i["team_warning"] for i in lots.values() if i.get("team_warning")})
        if abs(teams["First Eagle"]["total_usd"] - rows[FE]["total_usd"]) > 0.05:
            team_warnings.append(
                f"First Eagle team row ${teams['First Eagle']['total_usd']:,.2f} != "
                f"First Eagle book ${rows[FE]['total_usd']:,.2f}")
    account = dict(
        equity=round(equity, 2) if equity is not None else None,
        pnl_usd=round(acct_pnl, 2) if acct_pnl is not None else None,
        pnl_pct=round(100.0 * acct_pnl / START_EQUITY, 2) if acct_pnl is not None else None,
        spy_since_inception_pct=spy_inception_pct,
        spy_on_100k_usd=round(START_EQUITY * spy_inception_pct / 100.0, 2)
        if spy_inception_pct is not None else None,
        lots_total_usd=round(lot_total, 2), reconcile_gap_usd=gap,
        income_usd=round(income_usd, 2) if income_usd is not None else None,
    )
    if account["pnl_usd"] is not None and account["spy_on_100k_usd"] is not None:
        account["vs_spy_usd"] = round(account["pnl_usd"] - account["spy_on_100k_usd"], 2)
    return dict(
        date=today, status="RECONCILED" if not problems else "DOES_NOT_RECONCILE",
        problems=problems, books=rows, account=account, inception=INCEPTION,
        tolerance_usd=RECONCILE_TOL_USD, qty_mismatch=qty_mismatch,
        **({"teams": teams, "team_warnings": team_warnings} if teams is not None else {}),
    )


def month_to_date(history_rows, board):
    """Each book's total change since the last row of the previous month."""
    month = board["date"][:7]
    base = {}
    for r in history_rows:
        if r["date"][:7] < month:
            base[r["book"]] = float(r["total_usd"])
    out = {}
    named = list(board["books"].items()) + [
        (TEAM_PREFIX + t, r) for t, r in (board.get("teams") or {}).items()]
    for b, row in named:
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
    corp = fetch_corporate(key, sec, c, {f["symbol"] for f in fills} | set(broker_qty))
    return fills, prices, broker_qty, equity, spy, corp


# Non-trade activity types that move cash without a fill. Mergers (MA) and
# splits are applied to the lots instead, so they are not income.
INCOME_PREFIXES = ("DIV", "FEE", "INT", "CIL", "PTC")


def income_from_activities(activities):
    """Sum of net_amount over dividend / interest / fee activities."""
    total = 0.0
    for a in activities or []:
        t = str(a.get("activity_type") or "").upper()
        if t.startswith(INCOME_PREFIXES):
            try:
                total += float(a.get("net_amount") or 0)
            except (TypeError, ValueError):
                continue
    return round(total, 2)


def _g(o, k):
    return o.get(k) if isinstance(o, dict) else getattr(o, k, None)


def _d(v):
    return str(v)[:10] if v else None


def actions_from_corporate_actions(data):
    """Alpaca corporate actions ({kind: [records]}) -> build_lots actions."""
    out = []
    for kind, rows in (data or {}).items():
        for r in rows or []:
            if kind in ("forward_splits", "reverse_splits"):
                new, old = float(_g(r, "new_rate") or 0), float(_g(r, "old_rate") or 0)
                if new > 0 and old > 0:
                    out.append({"type": "split", "symbol": _g(r, "symbol"),
                                "date": _d(_g(r, "ex_date") or _g(r, "process_date")),
                                "ratio": new / old})
            elif kind == "stock_dividends":
                rate = float(_g(r, "rate") or 0)        # new shares per share held
                if rate > 0:
                    out.append({"type": "split", "symbol": _g(r, "symbol"),
                                "date": _d(_g(r, "ex_date") or _g(r, "process_date")),
                                "ratio": 1.0 + rate})
            elif kind == "spin_offs":
                src_r, new_r = float(_g(r, "source_rate") or 0), float(_g(r, "new_rate") or 0)
                if src_r > 0 and new_r > 0:
                    out.append({"type": "spin_off", "symbol": _g(r, "source_symbol"),
                                "new_symbol": _g(r, "new_symbol"), "ratio": new_r / src_r,
                                "date": _d(_g(r, "ex_date") or _g(r, "process_date"))})
            elif kind == "name_changes":
                out.append({"type": "rename", "symbol": _g(r, "old_symbol"),
                            "new_symbol": _g(r, "new_symbol"),
                            "date": _d(_g(r, "process_date"))})
            elif kind == "stock_mergers":
                ae, ar = float(_g(r, "acquiree_rate") or 0), float(_g(r, "acquirer_rate") or 0)
                if ae > 0 and ar > 0:
                    out.append({"type": "stock_merger", "symbol": _g(r, "acquiree_symbol"),
                                "new_symbol": _g(r, "acquirer_symbol"), "ratio": ar / ae,
                                "date": _d(_g(r, "effective_date") or _g(r, "process_date"))})
            elif kind == "cash_mergers":
                out.append({"type": "cash_merger", "symbol": _g(r, "acquiree_symbol"),
                            "cash_per_share": float(_g(r, "rate") or 0),
                            "date": _d(_g(r, "effective_date") or _g(r, "process_date"))})
    return [a for a in out if a["symbol"] and a["date"]]


def fetch_corporate(key, sec, client, symbols, start=None):
    """{"actions": [...], "income_usd": float|None, "errors": [...]}. Read-only.
    A failed read leaves that part empty and says so; it never raises."""
    out = {"actions": [], "income_usd": None, "errors": []}
    try:
        from alpaca.data.historical.corporate_actions import CorporateActionsClient
        from alpaca.data.requests import CorporateActionsRequest
        cc = CorporateActionsClient(key, sec)
        syms = sorted(symbols)
        for i in range(0, len(syms), 50):
            res = cc.get_corporate_actions(CorporateActionsRequest(
                symbols=syms[i:i + 50], start=date.fromisoformat(start or INCEPTION),
                end=datetime.now(timezone.utc).date()))
            out["actions"] += actions_from_corporate_actions(getattr(res, "data", res))
    except Exception as e:
        out["errors"].append(f"corporate actions unread: {str(e)[:200]}")
    try:
        acts, page = [], None
        for _ in range(100):
            params = {"page_size": 100, "direction": "asc", "after": start or INCEPTION}
            if page:
                params["page_token"] = page
            b = client.get("/account/activities", params)
            if not b:
                break
            acts += b
            if len(b) < 100:
                break
            page = b[-1]["id"]
        out["income_usd"] = income_from_activities(acts)
    except Exception as e:
        out["errors"].append(f"account activities unread: {str(e)[:200]}")
    return out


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


def compute(today=None, broker=None, attribution=None, team_history=None):
    broker = broker or fetch_broker()
    fills, prices, broker_qty, equity, spy = broker[:5]
    corp = broker[5] if len(broker) > 5 else {}
    team_by_id, src_by_id, fe_manual = attribution or attribution_inputs()
    history = load_team_history() if team_history is None else team_history
    today = today or datetime.now(timezone.utc).date().isoformat()

    def book_fn(f):
        return book_of(f["id"], f["client_order_id"], f["symbol"],
                       ledger_team=team_by_id.get(f["id"]) or team_by_id.get(f["client_order_id"]),
                       buy_log_source=src_by_id.get(f["id"]), fe_manual_symbols=fe_manual)

    def team_fn(f):
        return team_of(f, history,
                       ledger_team=team_by_id.get(f["id"]) or team_by_id.get(f["client_order_id"]),
                       buy_log_source=src_by_id.get(f["id"]), fe_manual_symbols=fe_manual)

    lots, open_qty = build_lots(fills, book_fn, team_fn, actions=corp.get("actions"))
    unmarked = mark(lots, prices)
    board = score(lots, equity, spy, today, broker_qty, open_qty, unmarked,
                  income_usd=corp.get("income_usd"))
    board["corporate_actions"] = [a for a in corp.get("actions") or []]
    if corp.get("errors"):
        board.setdefault("team_warnings", []).extend(corp["errors"])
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
    named = list(board["books"].items()) + [
        (TEAM_PREFIX + t, r) for t, r in (board.get("teams") or {}).items()]
    for b, r in named:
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
    if board.get("teams"):
        lines.append("By team (same lots, split by the team whose idea it was; "
                     "proven/likely/unknown = how sure the attribution is)")
        lines.append(f"{'team':20} {'trades':>6} {'prov':>4} {'lkly':>4} {'unk':>4} {'win%':>5} "
                     f"{'total':>8} {'SPY same $':>10} {'vs SPY':>8} {'MTD':>7} {'held':>4}")
        for t, r in board["teams"].items():
            win = "-" if r["win_pct"] is None else f"{r['win_pct']:.0f}"
            lines.append(f"{t:20} {r['trades']:>6} {r['proven']:>4} {r['likely']:>4} "
                         f"{r['unknown']:>4} {win:>5} {_usd(r['total_usd']):>8} "
                         f"{_usd(r['spy_same_money_usd']):>10} {_usd(r['vs_spy_usd']):>8} "
                         f"{_usd(mtd.get(TEAM_PREFIX + t)):>7} {r['open_positions']:>4}")
        lines.append(f"Teams total {_usd(sum(r['total_usd'] for r in board['teams'].values()))} "
                     f"(= lots total)")
        lines += [f"  team note: {w}" for w in board.get("team_warnings") or []]
    inc = a.get("income_usd")
    lines.append(f"Lots total {_usd(a['lots_total_usd'])}"
                 + (f" + dividends/interest/fees {_usd(inc)}" if inc is not None else "")
                 + f" vs broker {_usd(a['pnl_usd'])}: gap {_usd(a['reconcile_gap_usd'])} "
                 + ("" if inc is not None else "(dividends/interest unread; ")
                 + f"{'(' if inc is not None else ''}tolerance ${board['tolerance_usd']:,.0f})")
    for ca in board.get("corporate_actions") or []:
        lines.append(f"  corporate action applied: {ca.get('type')} {ca.get('symbol')} "
                     f"{ca.get('date')}"
                     + (f" -> {ca['new_symbol']}" if ca.get("new_symbol") else "")
                     + (f" x{ca['ratio']:g}" if ca.get("ratio") else ""))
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
