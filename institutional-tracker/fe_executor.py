#!/usr/bin/env python3
"""APEX CAPITAL — FIRST EAGLE ORDER STEP (paper account; buying OFF unless armed)

First Eagle never had an order step: fe_pipeline sized its approvals and then
only logged them, so not one was ever bought (VM order_ledger, 513 orders, 0
from FE, checked 2026-12-23). This is that step, kept as small as it can be.

It buys ONLY a fundamental_trial proposal that Jack approved by name:

    python3 fe_executor.py --approve KO --by "Jack, thread msg 2026-12-24"
    python3 fe_executor.py --run            # dry run unless armed
    python3 fe_executor.py --exits          # thesis-break / hard-stop sells (live)
    python3 fe_executor.py --exits --dry-run  # print only
    python3 fe_executor.py --report

Safety, in the order an order meets it:
  * BUYING is OFF by default. Without data/.fe_executor_armed --run prints
    what it would buy and places nothing. Arming is Jack's call. The arm file
    controls buying ONLY: FE's own exits run whether or not buying is on
    (Jack 2026-12-26 19:12Z: FE holdings use only FE's own 25% stop and
    thesis breaks; pausing buys must not undo that).
  * Only the designated trading host may buy (APEX_TRADING_HOST must be set
    and equal this host). Stricter than single_writer's shadow mode, which
    allows everything: a second host refuses here before reaching the broker.
  * The broker is the shared truth, so before buying it checks the account
    (shared by both hosts) for a position or an open order in the symbol, and
    for an order already carrying this proposal's client_order_id.
  * The client_order_id is deterministic per proposal:
        apex-<host>-feexecutor-<sha1(ticker|proposal date)[:12]>
    Alpaca rejects a duplicate client_order_id, so a repeated run cannot buy
    the same proposal twice even if this host's own files were lost.
  * Size: at most 10% of equity per name (Jack, 2026-12-26), at most 10 FE names, FE book at most
    30% of equity, whole shares, limit order 0.5% over the last price. It does
    not chase: if the price is more than 5% above the proposal's price, it
    waits for Jack to re-confirm.
  * The order goes through TradingClient.submit_order, i.e. order_ledger's
    choke point: single_writer, risk_gate (cash floor, caps, and the Chairman
    freeze), the stamp, and pod attribution to pod_fe.
  * Fill confirmed by polling the order; recorded in data/fe_orders.json and
    the proposal is marked ordered / filled.

Before buying it also refuses a proposal more than 30 days old, or one a
later model rerun already broke (AVOID, FactSet cut, kill criterion).

Exits (thesis breaks), checked by --exits for every FE holding:
  * price 25% or more below entry (hard stop);
  * the monthly full-model rerun turned the call to AVOID, or cut the FactSet
    value per share by more than 10%, or marked a kill criterion as hit
    (proposal["thesis_broken"] set by a reviewer).
  Entry and share count follow a stock split (the broker's split-adjusted
  avg entry), so a split is never read as a fall. Only a LIVE run where every
  sell went through writes the heartbeat that lets fe_holdings stand the
  generic stops down; a --dry-run writes nothing. If the heartbeat goes stale
  while FE holds stock (cron gone, crashes, a refused sell), fe_holdings hands
  FE's names back to the firm-wide stops and sends Jack an urgent email, so
  FE's shares are never left with only the 30% broker backstop.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import os
import time
from datetime import date, datetime, timezone
from pathlib import Path

logger = logging.getLogger("fe_executor")
BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
ARM_FILE = DATA_DIR / ".fe_executor_armed"
PROPOSALS = DATA_DIR / "fundamental_trial_proposals.json"
CALLS = DATA_DIR / "fundamental_trial_calls.json"
ORDERS = DATA_DIR / "fe_orders.json"

POD_ID = "pod_fe"
TEAM = "first_eagle"
SOURCE = "feexecutor"            # order_ledger._clean() form of "fe_executor"
MAX_NAME_PCT = 0.10              # Jack 2026-12-26: "10% per company" (risk_gate FE cap 10%)
MAX_BOOK_PCT = 0.30
MAX_NAMES = 10
LIMIT_SLIPPAGE = 0.005
MAX_CHASE = 0.05
try:
    import config as _config
    HARD_STOP = float(getattr(_config, "FE_HARD_STOP", 0.25))
except Exception:  # pragma: no cover
    HARD_STOP = 0.25
FACTSET_CUT = 0.10
# A proposal is bought only while its case is fresh: the same 30 days
# fundamental_trial gives a written thesis (THESIS_MAX_AGE_DAYS). Older means
# re-run the model and ask again (open-bugs I9).
MAX_PROPOSAL_AGE_DAYS = 30
FILL_POLL_S, FILL_POLL_TRIES = 5, 12

APPROVED = "approved_by_jack"
LIVE_STATUSES = {"new", "accepted", "pending_new", "partially_filled",
                 "accepted_for_bidding", "held", "pending_replace"}
# "submitted" = placed, but the fill poll never got an answer (open-bugs I2).
# It must be re-read like a working order, or its shares never reach the
# exits or the 30% book.
REFRESH_STATUSES = LIVE_STATUSES | {"submitted"}
SPLIT_TOL = 0.05                 # a >5% gap between our fill and the broker's
                                 # avg entry, with the share count scaled by the
                                 # same factor, is a split (open-bugs I4)


class Refused(Exception):
    """A designed refusal: the run stops for this proposal, nothing placed."""


# ── files ────────────────────────────────────────────────────────────────────
def _load(p: Path, default):
    try:
        return json.loads(p.read_text()) if p.exists() else default
    except Exception as e:
        logger.warning("could not read %s: %s", p, e)
        return default


def _save(p: Path, obj) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2, default=str))
    os.replace(tmp, p)


def armed() -> bool:
    return ARM_FILE.exists()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _today() -> date:
    return datetime.now(timezone.utc).date()


def _latest_call(calls: list, ticker: str, after: str) -> dict | None:
    """The newest model call on `ticker` from the proposal's date on. The
    proposal's own date counts: record() keeps one call per name per day, so
    a same-day rerun replaces the proposal's call and is the only place a
    same-day AVOID shows (open-bugs I8)."""
    mine = [c for c in calls if str(c.get("ticker", "")).upper() == ticker
            and str(c.get("date", "")) >= str(after)]
    return max(mine, key=lambda c: c["date"]) if mine else None


# ── identity ─────────────────────────────────────────────────────────────────
def client_order_id(ticker: str, proposal_date: str, host: str) -> str:
    h = hashlib.sha1(f"{ticker.upper()}|{proposal_date}".encode()).hexdigest()[:12]
    return f"apex-{host}-{SOURCE}-{h}"


def host_guard() -> str:
    """This host's tag if it may open risk, else raise Refused."""
    import single_writer
    des, me = single_writer.designated_host(), single_writer.this_host()
    if not des:
        raise Refused("APEX_TRADING_HOST is unset, so no host is designated to buy")
    if me != des:
        raise Refused(f"{me} is not the designated trading host ({des})")
    return me


# ── approvals ────────────────────────────────────────────────────────────────
def approve(ticker: str, by: str, today: str | None = None, *, status: str = APPROVED,
            date: str | None = None) -> dict:
    """Mark Jack's yes (or, with status="rejected_by_jack", his no) on the
    awaiting proposal for `ticker`. Either counts as a decided case for
    fundamental_trial.monthly_n's one-company-first rule.

    With more than one awaiting case for the name (a rerun wrote a second one
    with other numbers), `date` must say which: before 2026-12-27 (open-bugs
    I15) the newest was taken, which could be a case Jack had not read."""
    if not by.strip():
        raise Refused("--by must say who approved and where")
    props = _load(PROPOSALS, [])
    rows = [p for p in props if str(p.get("ticker", "")).upper() == ticker.upper()]
    if not rows:
        raise Refused(f"no proposal for {ticker}")
    if date:
        rows = [p for p in rows if str(p.get("date", "")) == str(date)]
        if not rows:
            raise Refused(f"no {ticker} proposal dated {date}")
    open_ = [p for p in rows if p.get("status") == "awaiting_jack"]
    if len(open_) > 1:
        raise Refused(f"{ticker} has {len(open_)} cases awaiting Jack "
                      f"({', '.join(sorted(str(p.get('date')) for p in open_))}); "
                      f"say which with --date")
    p = open_[0] if open_ else max(rows, key=lambda r: str(r.get("date", "")))
    if p.get("status") != "awaiting_jack":
        raise Refused(f"{ticker} proposal is {p.get('status')}, not awaiting_jack")
    p.update(status=status, approved_by=by.strip(),
             approved_at=today or _now())
    _save(PROPOSALS, props)
    return p


# ── broker reads (client is injected; tests pass a fake) ─────────────────────
def _client():
    from alpaca.trading.client import TradingClient
    import config  # noqa: F401  loads .env and installs order_ledger
    return TradingClient(os.environ["ALPACA_API_KEY"], os.environ["ALPACA_SECRET_KEY"],
                         paper=True)


def _f(v):
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _positions(client) -> dict:
    return {str(p.symbol).upper(): p for p in client.get_all_positions()}


def _open_order_symbols(client) -> set:
    from alpaca.trading.requests import GetOrdersRequest
    from alpaca.trading.enums import QueryOrderStatus
    return {str(o.symbol).upper()
            for o in client.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN))}


def _order_by_cid(client, cid):
    try:
        return client.get_order_by_client_id(cid)
    except Exception as e:
        if "not found" in str(e).lower() or "404" in str(e):
            return None
        raise


def _last_price(ticker: str):
    import yfinance as yf
    h = yf.Ticker(ticker).history(period="5d")
    return _f(h["Close"].iloc[-1]) if len(h) else None


# ── sizing ───────────────────────────────────────────────────────────────────
def size(price: float, equity: float, fe_book_value: float, fe_names: int) -> int:
    if not price or price <= 0 or not equity or equity <= 0:
        raise Refused("price or equity unknown")
    if fe_names >= MAX_NAMES:
        raise Refused(f"First Eagle already holds {fe_names} names (max {MAX_NAMES})")
    room = min(MAX_NAME_PCT * equity, MAX_BOOK_PCT * equity - fe_book_value)
    qty = int(room // (price * (1 + LIMIT_SLIPPAGE)))
    if qty < 1:
        raise Refused(f"no room: FE book ${fe_book_value:,.0f} of {MAX_BOOK_PCT:.0%} cap")
    return qty


def _fe_book(orders: list, positions: dict) -> tuple:
    """(dollars FE has committed, names FE holds or is buying).

    Counts every unexited FE order with shares (whatever its status: a DAY
    order that part-filled and expired still holds shares) at the broker's
    market value, plus the unfilled rest of every order still working at its
    limit price. Before 2026-12-27 (open-bugs I3) only "filled" and
    "partially_filled" counted, so an order placed after the close or still
    resting, and a part-fill that expired, were outside the 30% book and the
    10-name cap.
    """
    held, value = set(), 0.0
    names = set()
    for o in orders:
        if o.get("exited"):
            continue
        t = str(o.get("ticker", "")).upper()
        got = held_qty(o)
        working = o.get("status") in REFRESH_STATUSES
        if got > 0:
            held.add(t)
        if got > 0 or working:
            names.add(t)
        if working:
            rest = max(0.0, (_f(o.get("qty")) or 0.0) - got)
            value += rest * (_f(o.get("limit_price")) or _f(o.get("entry_ref_price")) or 0.0)
    value += sum(_f(getattr(positions.get(t), "market_value", 0)) or 0 for t in held)
    return value, len(names)


# ── buy ──────────────────────────────────────────────────────────────────────
def buy_one(p: dict, client, host: str, *, live: bool, price=None) -> dict:
    t = str(p["ticker"]).upper()
    # The board's hard checks (fraud, management, moat, Piotroski, Altman,
    # value trap) are run on every trial BUY when the proposal is written
    # (fundamental_trial.record). A proposal without that record, or with any
    # reason against it, is not buyable: before 2026-12-23 this step read
    # only Jack's approval, so a trial name skipped every board check.
    # Jack, 2026-12-26: write down what would prove us wrong before buying.
    import fundamental_trial
    kp = fundamental_trial.kill_criteria_problems(p.get("kill_criteria"))
    if kp:
        raise Refused(f"{t}: {'; '.join(kp)}")
    checks = p.get("board_checks")
    if not isinstance(checks, list):
        raise Refused(f"{t}: the board's hard checks never ran on this proposal")
    if checks:
        raise Refused(f"{t}: board checks failed: {'; '.join(map(str, checks))[:300]}")
    # A stale case, or one a later rerun already broke, is not bought. Before
    # 2026-12-27 (open-bugs I8/I9) an approval had no expiry and the buy never
    # looked at reruns, so a name whose rerun said AVOID (or fired a kill
    # criterion) was bought and then sold by the next --exits run.
    try:
        age = (_today() - date.fromisoformat(str(p.get("date"))[:10])).days
    except ValueError:
        raise Refused(f"{t}: proposal has no valid date")
    if age > MAX_PROPOSAL_AGE_DAYS:
        raise Refused(f"{t}: proposal is {age} days old (max {MAX_PROPOSAL_AGE_DAYS}); "
                      f"re-run the model and ask Jack again")
    broken = exit_reasons({}, None, _latest_call(_load(CALLS, []), t, str(p["date"])), p)
    if broken:
        raise Refused(f"{t}: the case is already broken: {'; '.join(broken)[:300]}")
    cid = client_order_id(t, str(p["date"]), host)
    if _order_by_cid(client, cid) is not None:
        raise Refused(f"{t}: an order with {cid} already exists at the broker")
    positions = _positions(client)
    if t in positions:
        raise Refused(f"{t}: the account already holds it")
    if t in _open_order_symbols(client):
        raise Refused(f"{t}: an order for it is already open")
    price = price if price is not None else _last_price(t)
    if not price:
        raise Refused(f"{t}: no current price")
    ref = _f(p.get("price"))
    if ref and price > ref * (1 + MAX_CHASE):
        raise Refused(f"{t}: price {price:.2f} is over {MAX_CHASE:.0%} above the "
                      f"proposal's {ref:.2f}; Jack must re-confirm")
    acct = client.get_account()
    equity = _f(getattr(acct, "equity", None)) or _f(getattr(acct, "portfolio_value", None))
    book, names = _fe_book(_load(ORDERS, []), positions)
    qty = size(price, equity, book, names)
    limit = round(price * (1 + LIMIT_SLIPPAGE), 2)
    rec = {"ticker": t, "proposal_date": p["date"], "client_order_id": cid,
           "qty": qty, "limit_price": limit, "team": TEAM, "pod": POD_ID,
           "host": host, "at": _now(), "approved_by": p.get("approved_by"),
           "entry_ref_price": price, "status": "dry_run"}
    if not live:
        return rec

    from alpaca.trading.requests import LimitOrderRequest
    from alpaca.trading.enums import OrderSide, TimeInForce
    import pod_ledger
    import risk_gate
    req = LimitOrderRequest(symbol=t, qty=qty, side=OrderSide.BUY,
                            time_in_force=TimeInForce.DAY, limit_price=limit,
                            client_order_id=cid)
    passer = getattr(risk_gate, "freeze_pass", None)
    try:
        with pod_ledger.attributing(POD_ID):
            if passer is not None:
                with passer(POD_ID, t):
                    order = client.submit_order(req)
            else:
                order = client.submit_order(req)
    except Exception as e:
        # A freeze, a risk limit, the single-writer guard or the broker said
        # no (a duplicate client_order_id lands here too). Nothing was placed.
        raise Refused(f"{t}: order refused: {str(e)[:300]}")
    rec.update(order_id=str(getattr(order, "id", "")), status="submitted")
    _record(rec)
    return confirm_fill(rec, client)


def confirm_fill(rec: dict, client, tries=FILL_POLL_TRIES, wait=FILL_POLL_S) -> dict:
    for _ in range(tries):
        try:
            o = client.get_order_by_id(rec["order_id"])
        except Exception as e:
            # The order IS placed. Keep it re-readable ("submitted" is in
            # REFRESH_STATUSES) rather than letting the error escape run():
            # before (open-bugs I2) the record stayed "submitted" forever and
            # the shares never reached the exits.
            logger.warning("[FEExec] fill poll for %s failed, will re-read later: %s",
                           rec.get("ticker"), e)
            rec.setdefault("status", "submitted")
            break
        st = str(getattr(o, "status", "")).split(".")[-1].lower()
        rec.update(status=st, filled_qty=_f(getattr(o, "filled_qty", 0)),
                   filled_avg_price=_f(getattr(o, "filled_avg_price", None)))
        if st not in LIVE_STATUSES:
            break
        time.sleep(wait)
    _record(rec)
    return rec


def _record(rec: dict) -> None:
    orders = _load(ORDERS, [])
    orders = [o for o in orders if o.get("client_order_id") != rec["client_order_id"]]
    orders.append(rec)
    _save(ORDERS, orders)
    props = _load(PROPOSALS, [])
    for p in props:
        if (str(p.get("ticker", "")).upper() == rec["ticker"]
                and str(p.get("date")) == str(rec["proposal_date"])):
            p["status"] = "filled" if rec["status"] == "filled" else "ordered"
            p["order"] = {k: rec.get(k) for k in ("client_order_id", "order_id", "status",
                                                  "filled_qty", "filled_avg_price")}
    _save(PROPOSALS, props)


def held_qty(o: dict) -> float:
    """Shares FE holds from this order. A DAY limit order can fill after the
    60 s poll, or part-fill and then expire: status alone ("new", "expired")
    would hide shares FE owns from the exits, hard stop included."""
    return _f(o.get("filled_qty")) or 0.0


def refresh_orders(client) -> int:
    """Re-read every FE order the broker may still be changing. Returns how
    many changed. Run before buying and before exits."""
    orders = _load(ORDERS, [])
    changed = 0
    for o in orders:
        if o.get("status") in REFRESH_STATUSES and o.get("order_id"):
            try:
                b = client.get_order_by_id(o["order_id"])
            except Exception as e:
                logger.warning("[FEExec] refresh %s failed: %s", o.get("ticker"), e)
                continue
            st = str(getattr(b, "status", "")).split(".")[-1].lower()
            new = dict(status=st, filled_qty=_f(getattr(b, "filled_qty", 0)),
                       filled_avg_price=_f(getattr(b, "filled_avg_price", None)))
            if any(o.get(k) != v for k, v in new.items()):
                o.update(new)
                # Save every change, working orders included: a part-fill on
                # an order still open was refreshed here but never written
                # (open-bugs I1), so its shares had no FE stop.
                _record(o)
                changed += 1
    return changed


def run(client=None, *, live: bool | None = None, prices: dict | None = None) -> list:
    """Buy every proposal Jack approved. Dry run unless armed."""
    live = armed() if live is None else live
    todo = [p for p in _load(PROPOSALS, []) if p.get("status") == APPROVED]
    if not todo:
        return []
    out = []
    try:
        host = host_guard()
    except Refused as e:
        return [{"ticker": p.get("ticker"), "status": "refused", "reason": str(e)} for p in todo]
    client = client or _client()
    refresh_orders(client)
    for p in todo:
        try:
            out.append(buy_one(p, client, host, live=live,
                               price=(prices or {}).get(str(p["ticker"]).upper())))
        except Refused as e:
            out.append({"ticker": p.get("ticker"), "status": "refused", "reason": str(e)})
    return out


# ── exits ────────────────────────────────────────────────────────────────────
def exit_reasons(order: dict, price, latest_call: dict | None, proposal: dict | None) -> list:
    why = []
    entry = _f(order.get("filled_avg_price")) or _f(order.get("entry_ref_price"))
    if entry and price and price <= entry * (1 - HARD_STOP):
        why.append(f"hard stop: {price:.2f} is {1 - price/entry:.0%} below entry {entry:.2f}")
    if latest_call and latest_call.get("verdict") == "AVOID":
        why.append(f"monthly rerun now says AVOID ({latest_call.get('date')})")
    if latest_call and proposal:
        old = _f(proposal.get("factset_value_per_share"))
        new = _f((latest_call.get("factset") or {}).get("value_per_share"))
        if old and new and new < old * (1 - FACTSET_CUT):
            why.append(f"FactSet value cut {1 - new/old:.0%} ({old:.2f} -> {new:.2f})")
    if proposal and proposal.get("thesis_broken"):
        why.append(f"kill criterion hit: {proposal['thesis_broken']}")
    if latest_call and proposal and proposal.get("kill_criteria"):
        try:
            import fundamental_trial
            hits, _ = fundamental_trial.kill_hits(proposal["kill_criteria"], latest_call)
            why += [f"kill criterion hit: {h}" for h in hits]
        except Exception as e:
            logger.warning("[FEExec] kill criteria check failed for %s: %s",
                           order.get("ticker"), e)
    return why


def split_adjust(order: dict, pos) -> float | None:
    """If the stock split since FE's fill, rescale FE's record to the broker's
    split-adjusted shares and cost and return the factor, else None.

    Alpaca adjusts a position's qty and avg_entry_price on a split; our
    fe_orders record keeps the pre-split fill. Before 2026-12-27 (open-bugs
    I4) a 2:1 split read as -50% against the old fill, so the 25% hard stop
    sold, and only the pre-split share count (half the position); and
    fe_holdings saw more shares than FE bought and dropped the exemption.
    A split is recognised only when both move by the same factor, so another
    team's shares in the same name (a different avg cost) never look like one.
    """
    fill = _f(order.get("filled_avg_price"))
    avg = _f(getattr(pos, "avg_entry_price", None))
    mine = held_qty(order)
    have = _f(getattr(pos, "qty", None))
    if not (fill and avg and mine > 0 and have):
        return None
    r = fill / avg
    if abs(r - 1) <= SPLIT_TOL or abs(have - mine * r) > max(1.0, 0.01 * mine * r):
        return None
    order.setdefault("split_history", []).append(
        {"at": _now(), "factor": round(r, 6), "qty_before": mine, "fill_before": fill})
    order.update(filled_qty=round(mine * r, 6), filled_avg_price=avg)
    if _f(order.get("entry_ref_price")):
        order["entry_ref_price"] = round(_f(order["entry_ref_price"]) / r, 6)
    logger.warning("[FEExec] %s split x%.4g since FE's fill: record rescaled to %s @ %.2f",
                   order.get("ticker"), r, order["filled_qty"], avg)
    return r


def _urgent(subject: str, body: str) -> None:
    try:
        import fe_holdings
        fe_holdings.send_urgent(subject, body)
    except Exception as e:  # pragma: no cover
        logger.error("[FEExec] urgent alert failed: %s", e)


def _heartbeat(n: int) -> None:
    try:
        import fe_holdings
        fe_holdings.write_heartbeat(n)
    except Exception as e:  # pragma: no cover
        logger.warning("[FEExec] heartbeat failed: %s", e)


def exits(client=None, *, live: bool = True, prices: dict | None = None) -> list:
    """Sell FE holdings whose thesis broke. LIVE whether or not buying is
    armed: the arm file is the buying switch only (until 2026-12-27 it also
    turned these sells into a dry run, so pausing buys left FE's stocks with
    no FE stop). Allowed from any host: single_writer lets risk-reducing
    orders through. live=False (--dry-run) prints and writes no heartbeat."""
    if not _load(ORDERS, []):
        _heartbeat(0)            # nothing held: nothing is exempt either way
        return []
    client = client or _client()
    refresh_orders(client)
    orders = [o for o in _load(ORDERS, []) if held_qty(o) > 0 and not o.get("exited")]
    if not orders:
        _heartbeat(0)            # nothing held: nothing is exempt either way
        return []
    calls = _load(CALLS, [])
    props = _load(PROPOSALS, [])
    positions = _positions(client)
    if not positions:
        # FE has holdings on record but the account shows none at all: treat
        # it as an unreadable account, not as "everything was sold". Nothing
        # is closed and no heartbeat is written, so if it persists the
        # firm-wide stops take over and Jack is emailed (fe_holdings).
        logger.error("[FEExec] the broker shows no positions while FE holds %s on "
                     "record: nothing judged", [o["ticker"] for o in orders])
        return [{"ticker": o["ticker"], "qty": 0, "status": "unverified",
                 "reasons": ["broker showed no positions"]} for o in orders]
    out = []
    touched = []          # orders whose record changed (split, exit, gone)
    failed = 0            # live sells the broker refused
    for o in orders:
        t = o["ticker"]
        pos = positions.get(t)
        if pos is None:
            # Sold by the broker backstop, or the ticker changed (merger,
            # rename). Before (open-bugs I7) this was skipped in silence and
            # still counted as checked. Say so; once live and missing on two
            # runs in a row (one odd read must not close it), close the record
            # (a renamed holding then keeps the normal stops under its new
            # symbol, as it is in no FE record).
            why = ["the broker no longer holds it (sold by a broker stop, "
                   "or the ticker changed)"]
            logger.warning("[FEExec] %s: %s", t, why[0])
            if live:
                if o.get("missing_since"):
                    o.update(exited=_now(), exit_reasons=why)
                else:
                    o["missing_since"] = _now()
                touched.append(o)
            out.append({"ticker": t, "qty": 0, "reasons": why, "status": "not_held"})
            continue
        if o.pop("missing_since", None):
            touched.append(o)
        if split_adjust(o, pos):
            touched.append(o)
        price = (prices or {}).get(t) or _f(getattr(pos, "current_price", None))
        latest = _latest_call(calls, t, o["proposal_date"])
        prop = next((p for p in props if str(p.get("ticker", "")).upper() == t
                     and str(p.get("date")) == str(o["proposal_date"])), None)
        why = exit_reasons(o, price, latest, prop)
        if not why:
            continue
        # Sell only what FE bought, never more than the account holds.
        qty = int(min(held_qty(o), _f(getattr(pos, "qty", 0)) or 0))
        rec = {"ticker": t, "qty": qty, "reasons": why, "status": "dry_run"}
        if live and qty > 0:
            from alpaca.trading.requests import MarketOrderRequest
            from alpaca.trading.enums import OrderSide, TimeInForce
            import pod_ledger
            try:
                with pod_ledger.attributing(POD_ID):
                    sold = client.submit_order(MarketOrderRequest(
                        symbol=t, qty=qty, side=OrderSide.SELL,
                        time_in_force=TimeInForce.DAY))
            except Exception as e:
                # Before (open-bugs I5) one refused sell raised out of the
                # loop: the other holdings went unjudged. Not marked exited,
                # so the next run tries again.
                failed += 1
                logger.error("[FEExec] %s sell refused: %s", t, e)
                rec.update(status="refused", error=str(e)[:300])
                _urgent(f"First Eagle stop-loss breach: the sale of {t} was refused",
                        f"fe_executor --exits wanted to sell {qty} {t} ({'; '.join(why)}) "
                        f"and the order was refused: {str(e)[:300]}. It retries next run; "
                        f"if it keeps failing, FE's names go back to the firm-wide stops "
                        f"once the exits heartbeat is stale.")
                out.append(rec)
                continue
            rec.update(status="submitted", order_id=str(getattr(sold, "id", "")))
            o.update(exited=_now(), exit_reasons=why, exit_order_id=rec["order_id"])
            touched.append(o)
        out.append(rec)
    # The heartbeat tells fe_holdings that FE's own stop is being APPLIED, so
    # the generic stops may stand down for FE names. Only a live run where every
    # sell went through says that. Before (open-bugs I6) a dry run also wrote
    # it, and removing the arm file made every run a dry run: FE names then had
    # no live stop but the 30% broker backstop.
    if live and not failed:
        _heartbeat(len(orders))
    if touched:
        allo = _load(ORDERS, [])
        done = {o["client_order_id"]: o for o in touched}
        _save(ORDERS, [done.get(x.get("client_order_id"), x) for x in allo])
    return out


def report() -> None:
    print(f"buying armed: {armed()}  ({ARM_FILE}); exits run whenever FE holds stock")
    props = _load(PROPOSALS, [])
    for st in ("awaiting_jack", APPROVED, "ordered", "filled"):
        names = [p["ticker"] for p in props if p.get("status") == st]
        print(f"{st:18s} {len(names):3d}  {' '.join(names)}")
    for o in _load(ORDERS, []):
        print(f"  {o['ticker']:6s} {o.get('status'):10s} qty {o.get('qty')} "
              f"@ {o.get('filled_avg_price') or o.get('limit_price')}"
              + (f"  EXITED {o['exited'][:10]}" if o.get("exited") else ""))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    ap = argparse.ArgumentParser()
    ap.add_argument("--approve")
    ap.add_argument("--reject", help="record Jack's no on a proposal")
    ap.add_argument("--by", default="")
    ap.add_argument("--date", help="which proposal (its date), when a name has more than one")
    ap.add_argument("--run", action="store_true")
    ap.add_argument("--exits", action="store_true")
    ap.add_argument("--dry-run", action="store_true", help="with --exits: print only")
    ap.add_argument("--report", action="store_true")
    a = ap.parse_args()
    try:
        if a.approve:
            print(json.dumps(approve(a.approve, a.by, date=a.date), indent=2, default=str))
        if a.reject:
            print(json.dumps(approve(a.reject, a.by, status="rejected_by_jack", date=a.date), indent=2, default=str))
        if a.run:
            print(("LIVE (armed)" if armed() else "DRY RUN (not armed)"))
            for r in run():
                print(json.dumps(r, default=str))
        if a.exits:
            for r in exits(live=not a.dry_run):
                print(json.dumps(r, default=str))
        if a.report or not (a.approve or a.reject or a.run or a.exits):
            report()
    except Refused as e:
        raise SystemExit(f"refused: {e}")
