#!/usr/bin/env python3
"""
APEX CAPITAL — PRE-TRADE RISK GATE
===================================
The cash floor and the position cap, enforced at the ONE point every order in
the firm passes through.

WHY THIS MODULE EXISTS
----------------------
`reconciliation_check` reported, standing, on 2026-08-19:

    [HIGH] CASH_FLOOR     cash is 6.0% of portfolio ($5,863) — below 20% floor.
                          A buy bypassed the cash floor guardrail.
    [HIGH] MAX_POSITIONS  21 positions open — exceeds 20 maximum.

The flag text says "bypassed", which reads like a check was defeated. It was
not. **The check was only ever on one of the sixteen paths that reach the
broker.** `AlpacaTrader.submit_buy` consults `MIN_CASH_FLOOR_PCT` and
`MAX_OPEN_POSITIONS`; every one of these does not:

    head_agent.py:161        OrderSide.BUY, "submit order directly with our
                             dollar-sized share count"
    alpaca_trader.py:645     regime hedge BUY  (SH)
    alpaca_trader.py:727     tail hedge BUY    (SH)
    alpaca_trader.py:927     short open (SELL with no position)
    fi_executor.py:431       FI BUY — has a 15%-of-FI_CAPITAL floor of its own,
                             which is not the firm's 20%-of-portfolio floor
    main.py:1465             ETF pod, side chosen at runtime

So a limit written in `config.py`, mirrored in `reconciliation_check.py`, and
reported on every run was, in fact, optional. This is the same shape as
`order_ledger` itself: stamping only some callers would have made the rest look
foreign, so the stamp went where every caller already had to go. A risk limit
belongs in exactly the same place, for exactly the same reason — a new caller
cannot forget a check it never had to know about.

WHY THE GATE IS ASYMMETRIC
--------------------------
Identical to `single_writer`, and for the same reason: blocking an ENTRY costs
an opportunity, blocking an EXIT costs money and has no ceiling. So only orders
that INCREASE exposure are gated. A sell against a long, a buy against a short,
a trim, a stop-loss — never blocked, whatever the account looks like. The firm
must always be able to de-risk, and a breach of the cash floor is *healed* by
selling.

The direction of the failure modes follows from that:

  - cannot classify the order (broker unreadable) -> ALLOW, and say so in
    `data/risk_gate_log.json`. A guard that takes the firm offline during an
    API outage is a bigger outage than the one it prevents — but an unverified
    pass must never be indistinguishable from a verified one, or the log
    becomes the "does an explanation exist?" alarm that stays green forever
    (memory `presence-is-not-currency`).
  - classified as an increase, and a limit is breached -> BLOCK, by raising.
    Returning None would let a caller record a position the broker never
    opened, which is the ledger-drift bug class this repo keeps re-learning.

WHAT IT DOES NOT DO
-------------------
It does not close the 21st position, and it does not raise cash. It stops the
breach deepening and makes every future entry answer for itself; draining an
existing breach is the firm's own exit logic, or the Chairman's decision.

THE HEDGE CARVE-OUT — a Chairman decision, taken 2026-08-19
-----------------------------------------------------------
This header used to end: "There is no exemption list, deliberately — not even
for the SH hedge, whose buy is economically risk-reducing but mechanically
cash-spending and slot-taking. If a hedge carve-out is wanted, that is a
Chairman decision with a written reason, not a constant quietly added here."

It is now a Chairman decision, and this is the written reason.

Both tests in this module are proxies. Cash % and slot count stand in for risk
capacity, and a proxy fails exactly at the boundary where it binds. On
2026-08-19 the firm was long $90,607 against $99,271 of equity with cash at
13.4%, and the gate refused an SH buy — the single trade that would have
reduced the exposure the limits exist to bound. A constraint that tightens
hardest against the one action that relieves it is misspecified, not strict.

So the gate now consults the quantity the rule is actually about. It is
deliberately narrow, because a hedge exemption is the obvious way to launder an
entry past a live limit:

  * only instruments in `portfolio_beta.STRUCTURAL_BETA` with a negative
    mandate beta. NOT "anything with a negative measured beta" — VZ's measured
    beta was -0.30 on 2026-08-19, and VZ is not a hedge. A limit you can escape
    by picking a symbol with a noisy regression is not a limit.
  * only when measured net beta actually falls: `beta_effect_of` must return
    REDUCES. INCREASES and CANNOT_TELL both keep the block, and CANNOT_TELL is
    reported as its own verdict rather than folded into a pass.
  * never past flat. A "hedge" big enough to carry the book from net long
    through zero to net short is a directional bet in the other direction and
    inherits nothing — verdict OVERSHOOTS, blocked.
  * never below `HARD_CASH_FLOOR_PCT`, which no verdict waives. The 20% floor
    was doing two jobs: dry powder (a risk buffer, which a hedge substitutes
    for) and settlement/margin liquidity (which it does not). Only the first is
    waivable, so the two are now separate numbers.
  * at most `MAX_HEDGE_SLOTS` above the position cap, and every use is logged
    with verdict ALLOW_HEDGE_REDUCES_BETA and raised to the Chairman queue. An
    exemption nobody sees is how a carve-out becomes the rule.

IN-FLIGHT RESERVATIONS
----------------------
The broker snapshot is TTL-cached and a market order is not a position until it
fills. Five buys inside one pipeline run would otherwise each see the same
pre-trade cash and the same position count, and all five would pass a check that
only one of them should. That race is how a cap of 20 ends up holding 21. Every
allowed entry therefore reserves its symbol and its estimated cost until the
broker confirms it, and the next check sizes against what is left.

Consumers: order_ledger.install() (the one submit_order choke point).
Guarded by test_pipeline_smoke.py::TestPreTradeRiskGate.
"""

from __future__ import annotations

import json
import logging
import math
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

DATA = Path(__file__).resolve().parent / "data"
GATE_LOG = DATA / "risk_gate_log.json"
MAX_LOG_ENTRIES = 500

# Same TTL as single_writer's position cache and for the same reason: a burst of
# exits must not make one API call per order and rate-limit its own way out.
# Staleness inside the window is covered by the reservations below, not by
# hoping the window is short enough.
SNAPSHOT_TTL_S = 45.0

# How long a submitted-but-unconfirmed entry keeps its reservation. Long enough
# to cover a pipeline run's worth of orders, short enough that a rejected order
# does not sterilise a slot for the rest of the day.
INFLIGHT_TTL_S = 180.0

# ── the two jobs the 20% floor was doing ─────────────────────────────────────
# `cash_floor` (20%) is a RISK BUFFER: dry powder, so a drawdown is an
# opportunity instead of a forced sale. A hedge is a substitute for it — that is
# what a hedge is — so a genuine beta reducer may spend into it.
#
# HARD_CASH_FLOOR_PCT is SETTLEMENT AND MARGIN LIQUIDITY, and nothing
# substitutes for it. Derived rather than picked, in derive_risk_limits.py:
# Reg-T maintenance on the short book is 30% of short market value, and an
# adverse 2-sigma day on beta-weighted short exposure adds to it. On the
# 2026-08-19 book that is 30% x $4,598 + 2 x 1.0% x $11,241 = $1,604, or 1.6% of
# $99,271 of equity. 5% is that requirement with a ~3x margin of safety, which
# is the right shape for a number whose inputs (short book size, daily vol) move
# faster than anyone will revisit the constant. `derive_risk_limits.py --report`
# recomputes it against the live book and escalates if 5% stops covering it.
HARD_CASH_FLOOR_PCT = 0.05

# How many positions a hedge may occupy ABOVE the cap. The cap bounds
# concentration and monitoring load; refusing the 21st position when it is the
# only risk-reducing one on the list makes the constraint tightest exactly when
# exposure is highest. Two, because the book has at most two indices to hedge.
MAX_HEDGE_SLOTS = 2

# ── pod slots ────────────────────────────────────────────────────────────────
# The ETF/Macro pod (Pod 3) has its own $30k budget and its own board, but until
# 2026-11-19 its buys competed for the same 20 slots as single-name equities.
# With the equity book full, every pod order was refused at the cap and the
# pod's capital sat idle — a budget the firm granted and a limit that silently
# revoked it. A sector ETF is not one more concentrated name: it is itself
# diversified, so counting it against a cap whose job is to bound single-name
# concentration charges it for a risk it does not carry. The pod therefore gets
# a small number of slots ABOVE the cap, only for LONG orders in its own
# universe, and only while the cash floor still holds (the floor is checked
# after, never waived). Four, because the pod board's slate tops out at four
# sector tilts plus the defensive sleeve it rotates within.
POD_ETF_SLOTS = 4

# ── board pause ──────────────────────────────────────────────────────────────
# The emergency board can vote PAUSE_NEW_BUYS. Until 2026-11-19 that vote was
# recorded, queued to "Engineering", and enforced by nothing — so the firm's
# most urgent risk control was a sentence in a report. board_meeting now writes
# this file when the vote proceeds; check() refuses every order that adds
# exposure while it is in force. Exits are never paused (they are allowed above
# the pause check), and a genuine beta-reducing hedge is still allowed, because
# a pause called for risk must not forbid the trade that reduces it.
# The record carries its own expiry: a pause that could only be lifted by hand
# is a pause that outlives the emergency that called it.
PAUSE_PATH = DATA / "buy_pause.json"
PAUSE_DEFAULT_HOURS = 24.0

_snapshot_cache = {"at": 0.0, "snap": None}
_inflight: list = []          # [{"symbol", "cost", "at"}]


class RiskLimitBlocked(RuntimeError):
    """This order would breach a firm risk limit.

    Raised rather than returned as None for the same reason
    `SingleWriterBlocked` is: a caller that treats a blocked order as a placed
    one records a position the broker never opened."""


# ── the limits ───────────────────────────────────────────────────────────────

def limits() -> dict:
    """{"cash_floor": pct, "max_positions": int} — the STRICTER reading.

    Sourced from `reconciliation_check._mirror_check()`, which already holds an
    independent hardcoded copy of each guardrail and returns min/max against
    `config`. Reusing it means the gate and the reconciler cannot drift into two
    different ideas of the limit — the exact failure the mirror was built to
    catch, reproduced one layer down.

    Falls back to the documented constants if that import fails; a gate with no
    numbers would otherwise silently allow everything.
    """
    try:
        from reconciliation_check import _mirror_check
        bounds, _ = _mirror_check()
        return {"cash_floor": float(bounds["MIN_CASH_FLOOR_PCT"]),
                "max_positions": int(bounds["MAX_OPEN_POSITIONS"])}
    except Exception as e:                       # pragma: no cover — import guard
        logger.warning(f"  [risk_gate] could not read guardrail mirror: {e}")
        return {"cash_floor": 0.20, "max_positions": 20}


# ── the broker snapshot ──────────────────────────────────────────────────────

def _finite(x) -> Optional[float]:
    """float(x) if it is a real number, else None.

    NaN is the reason this exists: `float('nan') < 0.20` is False, so a NaN cash
    balance would pass the floor check and a NaN portfolio value would make the
    floor itself NaN. Every threshold in this module reads a number that came
    through here (memory `nan-is-not-none`).
    """
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def snapshot(client=None, force=False):
    """{"cash", "portfolio_value", "positions": {SYM: {"qty", "price"}}} or None.

    One account read and one positions read, together, so the cash and the
    positions the gate reasons about are the same instant. None means "could not
    ask" — a real answer callers must branch on, never {} (which would read as a
    flat, fully-funded account and wave every entry through).
    """
    now = time.time()
    if not force and _snapshot_cache["snap"] is not None \
            and now - _snapshot_cache["at"] < SNAPSHOT_TTL_S:
        return _snapshot_cache["snap"]
    try:
        if client is None:
            from alpaca.trading.client import TradingClient
            client = TradingClient(
                os.environ["ALPACA_API_KEY"],
                os.environ["ALPACA_SECRET_KEY"],
                paper=True,
            )
        acct = client.get_account()
        cash = _finite(getattr(acct, "cash", None))
        pv = _finite(getattr(acct, "portfolio_value", None))
        if cash is None or pv is None or pv <= 0:
            logger.warning("  [risk_gate] account read gave no usable cash/equity")
            return None
        positions = {}
        for p in client.get_all_positions():
            q = _finite(getattr(p, "qty", None))
            px = _finite(getattr(p, "current_price", None))
            if q is None:
                continue
            positions[str(p.symbol).upper()] = {"qty": q, "price": px}
        snap = {"cash": cash, "portfolio_value": pv, "positions": positions,
                "open_buys": _open_buys(client, positions)}
        _snapshot_cache.update(at=now, snap=snap)
        return snap
    except Exception as e:
        logger.warning(f"  [risk_gate] broker snapshot failed: {e}")
        return None


def _open_buys(client, positions) -> Optional[dict]:
    """{SYM: {"qty", "cost"}} of BUY orders the broker holds but has not filled.

    2026-11-20..23: canary RED over a weekend, and every Manager run (a new
    process each time) bought SH again because the earlier orders sat queued
    and unfilled: 26 orders, 70% of the book at the open. Process-memory
    reservations (`_inflight`) cannot see another process's orders; the broker
    can. None = the order book could not be read (never {} — that reads as
    "nothing pending")."""
    try:
        try:
            from alpaca.trading.requests import GetOrdersRequest
            from alpaca.trading.enums import QueryOrderStatus
            orders = client.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN,
                                                        limit=500))
        except ImportError:                       # pragma: no cover
            orders = client.get_orders()
    except Exception as e:
        logger.warning(f"  [risk_gate] open-order read failed: {e}")
        return None
    out = {}
    for o in orders or []:
        if not _is_buy(getattr(o, "side", "")):
            continue
        # A resting broker stop (broker_stops.py) above a short is a cover that
        # only fires in a disaster; counting it as pending cash would lock up
        # its whole notional for as long as the short is held (2026-12-26).
        try:
            import broker_stops
            if broker_stops.is_ours(o):
                continue
        except Exception:
            pass
        sym = str(getattr(o, "symbol", "")).upper()
        q = _finite(getattr(o, "qty", None))
        filled = _finite(getattr(o, "filled_qty", None)) or 0.0
        notional = _finite(getattr(o, "notional", None))
        if q is not None:
            q = max(q - filled, 0.0)
        px = (_finite(getattr(o, "limit_price", None))
              or (positions.get(sym) or {}).get("price"))
        cost = notional if notional is not None and q is None else (
            q * px if (q is not None and px) else None)
        row = out.setdefault(sym, {"qty": 0.0, "cost": 0.0})
        row["qty"] += q or 0.0
        row["cost"] = (row["cost"] + cost) if (cost is not None and row["cost"] is not None) else None
    return out


def qty_map(snap) -> Optional[dict]:
    """{SYMBOL: signed_qty}, the shape `single_writer.is_risk_reducing` wants."""
    if not snap:
        return None
    return {s: v["qty"] for s, v in snap.get("positions", {}).items()}


# ── in-flight reservations ───────────────────────────────────────────────────

def reserve(symbol, cost, now=None) -> None:
    """Record an entry this process has submitted but not yet seen fill."""
    _inflight.append({"symbol": str(symbol).upper(),
                      "cost": _finite(cost) or 0.0,
                      "at": now if now is not None else time.time()})


def _live_inflight(snap, now=None):
    """(symbols, dollars) still outstanding. Prunes as a side effect.

    A reservation is retired when it ages out OR when the broker confirms the
    position, whichever comes first — otherwise a filled order would be counted
    twice, once in the snapshot and once here, and the gate would tighten itself
    below the real limit for three minutes after every buy.
    """
    now = now if now is not None else time.time()
    held = set((snap or {}).get("positions", {}))
    kept = [r for r in _inflight
            if now - r["at"] < INFLIGHT_TTL_S and r["symbol"] not in held]
    _inflight[:] = kept
    # Broker-side open buys (any process, any run). Where the broker reports a
    # symbol, its figure replaces this process's reservation for it, so one
    # order is never counted twice.
    broker = (snap or {}).get("open_buys") or {}
    syms = {r["symbol"] for r in kept} | set(broker)
    cost = sum(r["cost"] for r in kept if r["symbol"] not in broker)
    for sym, b in broker.items():
        c = b.get("cost")
        if c is None:
            c = (_quote(sym) or 0.0) * (b.get("qty") or 0.0)
        cost += c
    return syms, cost


def clear_reservations() -> None:
    """Drop every reservation. For tests and for a fresh process."""
    _inflight.clear()
    _snapshot_cache.update(at=0.0, snap=None)


# ── the check ────────────────────────────────────────────────────────────────

def _is_buy(side) -> bool:
    return "buy" in str(side).lower()


def _pod_universe() -> frozenset:
    """The ETF pod's tradeable universe, from the pod board itself.

    Read from etf_pod_board so the gate and the pod cannot disagree about what
    the pod trades. An import failure returns the empty set: no extra slots,
    which is the strict reading, never the loose one.
    """
    try:
        from etf_pod_board import ETF_UNIVERSE
        return frozenset(str(x).upper() for x in ETF_UNIVERSE)
    except Exception as e:                       # pragma: no cover — import guard
        logger.warning(f"  [risk_gate] ETF pod universe unavailable: {e}")
        return frozenset()


FREEZE_YEARS = 10   # "until the Chairman lifts it"; expiry kept for the reader


def set_freeze(reason: str, by: str = "chairman", now=None) -> dict:
    """A Chairman freeze: no new exposure from ANY path, hedges included, with
    no expiry of its own. Undo with clear_pause() / `--clear-pause`.

    Jack, 2026-12-23: "freeze all of the sectors except the first eagle
    sector". First Eagle has no order step (fe_pipeline places nothing), so a
    firm-wide entry freeze is that freeze. The board pause allowed a
    beta-reducing hedge, and the Nov 20-23 SH burst (to 80% of equity) came
    through exactly that carve-out, so a freeze turns it off."""
    now = now or datetime.now(timezone.utc)
    from datetime import timedelta
    rec = {
        "active": True,
        "freeze": True,
        "hedges_allowed": False,
        "set_at": now.isoformat(),
        "expires_at": (now + timedelta(days=365 * FREEZE_YEARS)).isoformat(),
        "source": f"chairman_freeze:{by}",
        "reason": str(reason)[:500],
    }
    _write_pause(rec)
    logger.warning(f"  [risk_gate] CHAIRMAN FREEZE in force ({rec['reason'][:80]}); "
                   f"undo: python3 risk_gate.py --clear-pause")
    return rec


# ── The one way through a Chairman freeze (2026-12-23) ───────────────────────
# Jack froze every team EXCEPT First Eagle. FE's order step (fe_executor.py)
# is the only caller that may open a position through a freeze, and only if:
#   1. the freeze record lists its pod in `exempt_pods` (written only by
#      `--freeze-exempt pod_fe`, i.e. after Jack says yes; absent by default),
#   2. the order is a BUY of the exact symbol declared in `freeze_pass`, and
#   3. pod_ledger attributes it to that same pod.
# Everything else stays frozen, hedges and shorts included. The cash floor and
# position caps below still apply to the exempt order.
_freeze_passes: list = []


class freeze_pass:
    """with risk_gate.freeze_pass("pod_fe", "KO"): client.submit_order(req)"""

    def __init__(self, pod_id: str, symbol: str):
        self.key = (str(pod_id), str(symbol).upper())

    def __enter__(self):
        _freeze_passes.append(self.key)
        return self

    def __exit__(self, *exc):
        if _freeze_passes:
            _freeze_passes.pop()
        return False


def _freeze_exempt(pause: dict, symbol, side) -> bool:
    if not pause.get("freeze") or not _freeze_passes:
        return False
    if "buy" not in str(side).lower():
        return False
    pod, sym = _freeze_passes[-1]
    if sym != str(symbol).upper() or pod not in (pause.get("exempt_pods") or []):
        return False
    try:
        import pod_ledger
        return pod_ledger.current_attribution() == pod
    except Exception:
        return False


def set_freeze_exempt(pod_id: str, exempt: bool = True, by: str = "cli") -> dict:
    """Open (or close) the freeze for one pod. Refuses if no freeze is in force."""
    rec = pause_state()
    if not rec or not rec.get("freeze"):
        raise ValueError("no Chairman freeze is in force")
    pods = [p for p in (rec.get("exempt_pods") or []) if p != pod_id]
    if exempt:
        pods.append(pod_id)
    rec["exempt_pods"] = pods
    rec.setdefault("exempt_log", []).append(
        {"pod": pod_id, "exempt": exempt, "by": by,
         "at": datetime.now(timezone.utc).isoformat()})
    _write_pause(rec)
    return rec


def _write_pause(rec: dict) -> None:
    PAUSE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PAUSE_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(rec, indent=2))
    os.replace(tmp, PAUSE_PATH)


def set_pause(reason: str, source: str = "emergency_board",
              hours: float = PAUSE_DEFAULT_HOURS, now=None) -> dict:
    """Put a buy pause in force for `hours`. Returns the record written.

    Never shortens a Chairman freeze: a 24h board vote written over it would
    end the freeze a day later with nobody deciding to (2026-12-23)."""
    now = now or datetime.now(timezone.utc)
    from datetime import timedelta
    current = pause_state(now)
    if current and current.get("freeze"):
        logger.warning(f"  [risk_gate] {source} pause not written: a Chairman "
                       f"freeze is already in force")
        return current
    rec = {
        "active": True,
        "set_at": now.isoformat(),
        "expires_at": (now + timedelta(hours=float(hours))).isoformat(),
        "source": source,
        "reason": str(reason)[:500],
    }
    PAUSE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PAUSE_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(rec, indent=2))
    os.replace(tmp, PAUSE_PATH)
    logger.warning(f"  [risk_gate] BUY PAUSE in force until {rec['expires_at']} "
                   f"({source}: {rec['reason'][:80]})")
    return rec


def clear_pause(by: str = "manual") -> bool:
    """Lift a pause early. The record is kept (marked inactive), not deleted."""
    try:
        rec = json.loads(PAUSE_PATH.read_text())
    except Exception:
        return False
    rec["active"] = False
    rec["cleared_at"] = datetime.now(timezone.utc).isoformat()
    rec["cleared_by"] = by
    PAUSE_PATH.write_text(json.dumps(rec, indent=2))
    return True


def pause_state(now=None) -> Optional[dict]:
    """The pause in force, or None.

    A file that exists but cannot be read is treated as a pause in force: the
    only writer of this file is a vote to stop buying, so an unreadable one is
    far more likely a half-written pause than an absent one (memory
    `fallback-that-means-act`). Its expiry is unknown, so it says so, and the
    fix is `python3 risk_gate.py --clear-pause`.
    """
    if not PAUSE_PATH.exists():
        return None
    try:
        rec = json.loads(PAUSE_PATH.read_text())
        if not rec.get("active"):
            return None
        exp = datetime.fromisoformat(str(rec["expires_at"]))
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        now = now or datetime.now(timezone.utc)
        if now >= exp:
            return None
        return rec
    except Exception as e:
        return {"active": True, "unreadable": True, "expires_at": "unknown",
                "source": "unknown", "reason": f"pause file unreadable: {e}"}


def check(symbol="", side="", qty=0, price=None, snap=None, now=None) -> tuple:
    """(allowed, verdict, reason) for one order. Never raises.

    verdict is one of ALLOW_EXIT / ALLOW_WITHIN_LIMITS / ALLOW_UNVERIFIED /
    ALLOW_HEDGE_REDUCES_BETA / BLOCK_CASH_FLOOR / BLOCK_HARD_CASH_FLOOR /
    BLOCK_MAX_POSITIONS / BLOCK_BOARD_PAUSE / ALLOW_POD_SLOT, so the log names the rule that fired rather than only
    that something did.
    """
    try:
        import single_writer

        if snap is None:
            snap = snapshot()
        positions = qty_map(snap)

        reducing = single_writer.is_risk_reducing(symbol, side, qty, positions)
        if reducing is True:
            return (True, "ALLOW_EXIT",
                    "reduces an open position — exits are never gated")

        # ── board pause ──────────────────────────────────────────────────────
        pause = pause_state(now if isinstance(now, datetime) else None)
        if pause is not None:
            hedge = (_hedge_verdict(symbol, side, qty, price, snap)
                     if snap is not None else
                     {"allowed": False, "consulted": False, "reason": ""})
            if _freeze_exempt(pause, symbol, side):
                pass   # FE's narrow way through; the limits below still apply
            elif not hedge["allowed"] or pause.get("hedges_allowed") is False:
                return (False, "BLOCK_BOARD_PAUSE",
                        f"new exposure is paused until {pause.get('expires_at')} "
                        f"by {pause.get('source')}: {str(pause.get('reason'))[:120]}"
                        + (f". {hedge['reason']}" if hedge["consulted"] else ""))

        if snap is None:
            # Could not read the account, so no limit can be evaluated. Allowing
            # is the lesser harm (see module header), but it is recorded, and
            # `unverified_streak()` below is what turns a run of these into a
            # finding instead of a habit.
            return (True, "ALLOW_UNVERIFIED",
                    "broker snapshot unavailable — limits could not be checked")

        lim = limits()
        sym = str(symbol).upper()
        # Re-validated even though snapshot() already did: a caller may pass a
        # hand-built snap, and a NaN reaching the comparison below would pass
        # the floor silently rather than fail it.
        cash = _finite(snap.get("cash"))
        pv = _finite(snap.get("portfolio_value"))
        if cash is None or pv is None or pv <= 0:
            return (True, "ALLOW_UNVERIFIED",
                    f"account snapshot is not usable (cash={snap.get('cash')!r}, "
                    f"equity={snap.get('portfolio_value')!r})")
        held_syms = {s for s, v in snap["positions"].items() if v["qty"] != 0}
        infl_syms, infl_cost = _live_inflight(snap, now=now)

        # ── position cap ─────────────────────────────────────────────────────
        # Adding to a position the firm already holds does not consume a slot,
        # so it is judged only by the cash floor below. A slot is consumed by a
        # symbol that is new to both the broker and the in-flight set.
        pod_slot = None
        if sym not in held_syms and sym not in infl_syms:
            n_eff = len(held_syms | infl_syms)
            if n_eff >= lim["max_positions"]:
                hedge = _hedge_verdict(sym, side, qty, price, snap)
                if hedge["allowed"] and n_eff < lim["max_positions"] + MAX_HEDGE_SLOTS:
                    return (True, "ALLOW_HEDGE_REDUCES_BETA",
                            f"{n_eff} positions against a cap of "
                            f"{lim['max_positions']}, but {hedge['reason']} — "
                            f"a slot above the cap is cheaper than carrying the "
                            f"exposure unhedged (max {MAX_HEDGE_SLOTS} such slots)")
                pod = _pod_universe()
                pod_long = {s for s, v in snap["positions"].items()
                            if s.upper() in pod and v["qty"] > 0}
                if (_is_buy(side) and sym in pod
                        and len(pod_long) < POD_ETF_SLOTS
                        and n_eff < lim["max_positions"] + POD_ETF_SLOTS
                                    + MAX_HEDGE_SLOTS):
                    pod_slot = (f"{sym} is in the ETF pod's universe and the pod "
                                f"holds {len(pod_long)} long ETF position(s) "
                                f"(limit {POD_ETF_SLOTS} above the cap of "
                                f"{lim['max_positions']})")
                else:
                    pod_slot = None
                if pod_slot is None:
                    pend = f" (+{len(infl_syms - held_syms)} in flight)" if infl_syms - held_syms else ""
                    return (False, "BLOCK_MAX_POSITIONS",
                            f"{len(held_syms)} positions open{pend} against a cap of "
                            f"{lim['max_positions']}; {sym} would be a new one"
                            + (f". {hedge['reason']}" if hedge["consulted"] else ""))

        # ── cash floor ───────────────────────────────────────────────────────
        # Only orders that SPEND cash can breach it. A short open raises cash,
        # so it is capped by slot count above and by MAX_SHORT_POSITIONS in
        # alpaca_trader, not by this rule.
        if _is_buy(side):
            cash_eff = cash - infl_cost
            floor_usd = pv * lim["cash_floor"]
            hard_usd = pv * HARD_CASH_FLOOR_PCT
            cost = _order_cost(sym, qty, price, snap)
            post_cash = (cash_eff - cost) if cost is not None else None

            breaches_buffer = (cash_eff < floor_usd
                               or (post_cash is not None and post_cash < floor_usd))
            hedge = {"allowed": False, "consulted": False, "reason": ""}
            if breaches_buffer:
                # The buffer half of the floor is a substitute for a hedge, so a
                # genuine beta reducer may spend into it. The liquidity half is
                # not, and nothing below waives it.
                hedge = _hedge_verdict(sym, side, qty, price, snap)
                if hedge["allowed"]:
                    if post_cash is None:
                        # A backstop, not a live path: `_hedge_verdict` cannot
                        # currently say yes to an order it could not price. It
                        # stays because the failure it guards against is silent
                        # — a future loosening of the carve-out would otherwise
                        # waive the liquidity floor by accident, and nothing
                        # would report it.
                        return (False, "BLOCK_CASH_FLOOR",
                                f"{sym} is a beta reducer but could not be "
                                f"priced, so the post-trade liquidity check "
                                f"could not run — an unpriceable order does not "
                                f"get the benefit of the doubt")
                    if post_cash < hard_usd:
                        return (False, "BLOCK_HARD_CASH_FLOOR",
                                f"{sym} reduces net beta, but the order leaves "
                                f"${post_cash:,.0f} "
                                f"({post_cash / pv * 100:.1f}%) against a "
                                f"{HARD_CASH_FLOOR_PCT * 100:.0f}% settlement "
                                f"and margin minimum (${hard_usd:,.0f}) that no "
                                f"hedge substitutes for")
                    return (True, "ALLOW_HEDGE_REDUCES_BETA",
                            f"cash ${post_cash:,.0f} "
                            f"({post_cash / pv * 100:.1f}%) would be under the "
                            f"{lim['cash_floor'] * 100:.0f}% buffer but above "
                            f"the {HARD_CASH_FLOOR_PCT * 100:.0f}% liquidity "
                            f"minimum, and {hedge['reason']}")

            # Why the carve-out did not apply, appended to whichever block
            # fires. Without it a refused hedge reads exactly like a refused
            # long, and the reader learns that hedges are simply blocked rather
            # than that this one overshot or could not be measured.
            note = f". {hedge['reason']}" if hedge["consulted"] else ""

            if cash_eff < floor_usd:
                return (False, "BLOCK_CASH_FLOOR",
                        f"cash is already ${cash_eff:,.0f} "
                        f"({cash_eff / pv * 100:.1f}%) against a "
                        f"{lim['cash_floor'] * 100:.0f}% floor "
                        f"(${floor_usd:,.0f}) — this buy would deepen the breach"
                        + note)

            if cost is not None and (cash_eff - cost) < floor_usd:
                return (False, "BLOCK_CASH_FLOOR",
                        f"buying {qty} {sym} (~${cost:,.0f}) would leave "
                        f"${cash_eff - cost:,.0f} "
                        f"({(cash_eff - cost) / pv * 100:.1f}%), below the "
                        f"{lim['cash_floor'] * 100:.0f}% floor" + note)
            if cost is None:
                # The projection could not run. Say which half of the rule was
                # actually applied — a reason that claims more than it checked
                # is how a HIGH stops being read.
                return (True, "ALLOW_POD_SLOT" if pod_slot else "ALLOW_WITHIN_LIMITS",
                        (f"{pod_slot}; " if pod_slot else "") +
                        f"cash ${cash_eff:,.0f} ({cash_eff / pv * 100:.1f}%) is "
                        f"above the floor; {sym} could not be priced, so the "
                        f"post-trade projection did not run")

        if pod_slot is not None:
            return (True, "ALLOW_POD_SLOT",
                    f"{pod_slot}; cash floor {lim['cash_floor'] * 100:.0f}% holds")
        return (True, "ALLOW_WITHIN_LIMITS",
                f"within cap {lim['max_positions']} and floor "
                f"{lim['cash_floor'] * 100:.0f}%")
    except Exception as e:
        # A broken gate must not stop the firm trading, and above all must not
        # stop it exiting. But it must not open a pause or a Chairman freeze
        # either (2026-12-26): this handler sits around the exit test AND the
        # pause test, so anything that raised before the pause was read (the
        # single_writer import, the positions map) returned ALLOW_UNVERIFIED
        # for a buy while the firm was frozen, and order_ledger's own fallback
        # (PR 125) never ran because this function does not raise. A buy is
        # refused while a pause is in force; a sell still goes, because an
        # exit matters more than a rare short open (same rule as
        # order_ledger._frozen_fallback).
        logger.warning(f"  [risk_gate] check failed open: {e}")
        if _is_buy(side):
            try:
                pause = pause_state(now if isinstance(now, datetime) else None)
            except Exception:
                pause = {"reason": "pause state unreadable"}
            if pause is not None:
                return (False, "BLOCK_BOARD_PAUSE",
                        f"gate error ({e}) while new exposure is paused by "
                        f"{pause.get('source')}: {str(pause.get('reason'))[:120]}")
        return (True, "ALLOW_UNVERIFIED", f"gate error: {e}")


# ── single-name cap (2026-12-19 shadow, ENFORCED by type from 2026-12-23) ──
# config.MAX_POSITION_SIZE_PCT (7%) was enforced only inside
# AlpacaTrader._size_position, i.e. on one of the paths to the broker. It was
# measured here in shadow from 2026-12-19; on 2026-12-23 Jack chose to enforce
# it with a cap per type (stocks 7%, ETFs 10%, SH 8%) after a replay of every
# paper buy since March. order_ledger._position_cap_gate raises
# BLOCK_POSITION_PCT; config.POSITION_CAP_ENFORCE=False returns it to shadow.

def position_cap_pct() -> float:
    """The single-name cap, the stricter of config and the reconciler mirror."""
    try:
        from reconciliation_check import _mirror_check
        bounds, _ = _mirror_check()
        return float(bounds["MAX_POSITION_SIZE_PCT"])
    except Exception:                            # pragma: no cover — import guard
        return 0.07


def position_cap_for(symbol) -> float:
    """The single-name cap for this symbol's type (Jack, 2026-12-23):
    SH 8%, listed ETFs 10%, everything else the stock cap (7%). An unknown
    symbol gets the stock cap: the stricter reading is the safe one."""
    try:
        import config
        sym = str(symbol).upper().strip()
        if sym in getattr(config, "HEDGE_SYMBOLS", ()):
            return float(config.HEDGE_POSITION_CAP_PCT)
        if sym in getattr(config, "ETF_SYMBOLS", ()):
            return float(config.ETF_POSITION_CAP_PCT)
        # First Eagle buys one company at a time and sizes it at up to 10%
        # (Jack, 2026-12-26 card "10% per company"; FE book still <= 30%).
        # Only an order placed inside pod_ledger.attributing("pod_fe"), which
        # only fe_executor does, gets it; every other team keeps 7%.
        try:
            import pod_ledger
            if pod_ledger.current_attribution() == "pod_fe":
                return float(getattr(config, "FE_POSITION_CAP_PCT", position_cap_pct()))
        except Exception:
            pass
    except Exception:                            # pragma: no cover — import guard
        pass
    return position_cap_pct()


def position_pct_check(symbol, side, qty, price, snap) -> Optional[dict]:
    """{"post_pct", "cap", "reason"} if this BUY would leave the name above its
    type's cap, else None. Pure; never raises. Sells are never judged (an exit
    must not be held up, and a short open is capped elsewhere), and an order
    the gate cannot price or an account it cannot read returns None rather
    than a guess. Pending open buys count (the Nov 23 burst was 29 queued
    orders, each judged against a position that had not filled yet)."""
    try:
        if not _is_buy(side) or not snap:
            return None
        pv = _finite(snap.get("portfolio_value"))
        if pv is None or pv <= 0:
            return None
        sym = str(symbol).upper()
        cost = _order_cost(sym, qty, price, snap)
        if cost is None:
            return None
        held = (snap.get("positions") or {}).get(sym) or {}
        q, px = _finite(held.get("qty")) or 0.0, _finite(held.get("price")) or 0.0
        if q < 0:
            return None          # a buy against a short is a cover, not a build
        pend = ((snap.get("open_buys") or {}).get(sym) or {}).get("cost") or 0.0
        post = (q * px + pend + cost) / pv
        cap = position_cap_for(sym)
        if post <= cap + 1e-9:
            return None
        return {"post_pct": post, "cap": cap,
                "reason": f"{sym} would be {post * 100:.1f}% of the portfolio after "
                          f"this buy, above its {cap * 100:.0f}% single-name cap"}
    except Exception:
        return None


# Kept for callers and tests written while the cap was shadow-only.
position_pct_shadow = position_pct_check


def _hedge_verdict(symbol, side, qty, price, snap) -> dict:
    """Is this order a genuine, bounded reduction in net beta?

    Returns {"allowed": bool, "consulted": bool, "reason": str}. Never raises
    and never allows on an error: an exemption that fails open is not an
    exemption, it is the absence of a limit.

    `consulted` is separate from `allowed` so the BLOCK message can say WHY the
    carve-out did not apply. "Cannot tell" reported as a plain block teaches the
    reader that hedges are simply refused; reported as CANNOT_TELL it is a data
    problem someone can fix (memory `verdict-with-no-consequence`).
    """
    out = {"allowed": False, "consulted": False, "reason": ""}
    try:
        sym = str(symbol).upper().strip()
        if not _is_buy(side):
            return out
        import portfolio_beta

        # Gate on the MANDATE, not on a measured sign. VZ measured -0.30 on
        # 2026-08-19; a rule keyed on measured beta would have let a telecom
        # long through as a hedge.
        if not portfolio_beta.is_structural_hedge(sym):
            return out
        out["consulted"] = True

        # Second-order kill switch. The carve-out is auto-disabled when its
        # recent graded outcomes fail at rate ≥ THRESHOLD_FAILURE_RATE — the
        # "if it fails, stricter policy" half of the 2026-09-04 ratification.
        # A disabled carve-out reports CANNOT_TELL-shaped output: consulted,
        # not allowed, with a reason the caller will append to the block.
        try:
            import hedge_exemption_outcomes as _heo
            if not _heo.is_enabled():
                out["reason"] = (f"{sym} is a structural hedge, but the hedge "
                                 f"carve-out is currently DISABLED by the "
                                 f"outcome tracker (auto-tightened after "
                                 f"recent failures). Re-enable in "
                                 f"data/hedge_carveout_state.json after "
                                 f"Chairman review.")
                return out
        except Exception as e:
            logger.warning(f"  [risk_gate] outcome-tracker check failed "
                           f"open: {e}")

        pv = _finite((snap or {}).get("portfolio_value"))
        if pv is None or pv <= 0:
            out["reason"] = (f"{sym} is a structural hedge but equity could not "
                             f"be read, so net beta is unknown (CANNOT_TELL)")
            return out

        positions = {s: {"qty": v.get("qty"), "price": v.get("price")}
                     for s, v in (snap or {}).get("positions", {}).items()}
        # Queued, unfilled buys are exposure the beta test must see, or 26
        # weekend SH orders each look like the first (2026-11-23).
        for s, b in ((snap or {}).get("open_buys") or {}).items():
            row = positions.setdefault(s, {"qty": 0.0, "price": None})
            row["qty"] = (_finite(row.get("qty")) or 0.0) + (b.get("qty") or 0.0)
        p = _finite(price)
        if p is None:
            p = _quote(sym)
        if p is None:
            out["reason"] = (f"{sym} is a structural hedge but could not be "
                             f"priced, so its beta effect is unknown "
                             f"(CANNOT_TELL)")
            return out

        eff = portfolio_beta.beta_effect_of(sym, _finite(qty) or 0.0, p,
                                            positions, pv)
        verdict = eff.get("verdict")
        if verdict == "REDUCES":
            out["allowed"] = True
            out["reason"] = (f"{eff['reason']} — this order reduces the "
                             f"exposure the limits exist to bound")
        elif verdict == "OVERSHOOTS":
            out["reason"] = (f"{sym} would carry the book past flat "
                             f"({eff['reason']}) — that is a directional short, "
                             f"not a hedge, and gets no exemption")
        elif verdict == "INCREASES":
            out["reason"] = (f"{sym} does not reduce net beta here "
                             f"({eff.get('reason', '')})")
        else:
            out["reason"] = (f"cannot tell whether {sym} reduces net beta: "
                             f"{eff.get('reason', 'unknown')} (CANNOT_TELL — "
                             f"the carve-out needs a measurement, not a guess)")
        return out
    except Exception as e:
        logger.warning(f"  [risk_gate] hedge check failed closed: {e}")
        out["reason"] = f"hedge check errored ({e}) — carve-out not applied"
        return out


def _order_cost(symbol, qty, price, snap) -> Optional[float]:
    """Estimated dollar cost, or None if the order genuinely cannot be priced.

    None is not "assume zero". A cost of zero would make every projection pass,
    turning an unpriceable order into an automatically compliant one.
    """
    p = _finite(price)
    if p is None:
        pos = (snap or {}).get("positions", {}).get(str(symbol).upper())
        if pos:
            p = _finite(pos.get("price"))
    if p is None:
        p = _quote(symbol)
    q = _finite(qty)
    if p is None or q is None or p <= 0:
        return None
    return abs(q) * p


def _quote(symbol) -> Optional[float]:
    """Last ask for a symbol the firm does not hold. Best effort, never raises."""
    try:
        from alpaca.data.historical import StockHistoricalDataClient
        from alpaca.data.requests import StockLatestQuoteRequest
        c = StockHistoricalDataClient(os.environ["ALPACA_API_KEY"],
                                      os.environ["ALPACA_SECRET_KEY"])
        data = c.get_stock_latest_quote(
            StockLatestQuoteRequest(symbol_or_symbols=str(symbol).upper()))
        return _finite(data[str(symbol).upper()].ask_price)
    except Exception:
        return None


# ── the record ───────────────────────────────────────────────────────────────

def log(symbol, side, qty, verdict, reason, allowed) -> None:
    """Append one gate decision. Never raises.

    Routine passes are not logged — a log that records every allow is a log
    nobody reads. Blocks and unverified passes are, because those are the two
    states somebody has to act on.
    """
    try:
        entries = []
        if GATE_LOG.exists():
            entries = json.loads(GATE_LOG.read_text()) or []
        entries.append({
            "ts": datetime.now(timezone.utc).isoformat(),
            "symbol": str(symbol).upper(),
            "side": str(side),
            "qty": str(qty),
            "verdict": verdict,
            "reason": reason,
            "allowed": bool(allowed),
        })
        DATA.mkdir(exist_ok=True)
        GATE_LOG.write_text(json.dumps(entries[-MAX_LOG_ENTRIES:], indent=2))
    except Exception:
        pass
    if verdict == "ALLOW_HEDGE_REDUCES_BETA":
        _escalate_exemption(symbol, side, qty, reason)
        # Record the pre-state for outcome grading. Errors here MUST NOT
        # break the trade (the tracker is bookkeeping; the trade is the
        # thing) — swallowed, then logged.
        try:
            import hedge_exemption_outcomes as _heo
            snap = _snapshot_cache.get("snap") or {}
            # An open price is needed to grade P&L later. `log()` does not
            # carry price — best-effort a quote here rather than let the
            # tracker fall back to UNKNOWN forever.
            open_px = _quote(symbol)
            _heo.record_use(symbol, side, qty, price=open_px, snap=snap,
                            reason=reason)
        except Exception as e:
            logger.warning(f"  [risk_gate] outcome recording failed: {e}")


def _escalate_exemption(symbol, side, qty, reason) -> None:
    """Raise one Chairman row per symbol per day when the carve-out is used.

    The exemption is the only path in this module that lets an order past a live
    limit, so it is the only one that has to be *seen*. A line in
    `risk_gate_log.json` is not seen — nothing reads that file on a schedule,
    which is exactly how the original limits came to be optional on fifteen of
    sixteen paths.

    Deduped per symbol per UTC day: a pipeline that hedges four times in one run
    is one decision for the Chairman, not four. `times_seen` carries the count
    so a carve-out that is being leaned on looks different from one used once.
    Never raises — an escalation that can break a trade is worse than a late one.
    """
    try:
        q = DATA / "chairman_action_required.json"
        rows = json.loads(q.read_text()) if q.exists() else []
        if not isinstance(rows, list):
            return
        sym = str(symbol).upper()
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        rid = f"risk-gate-hedge-exemption-{sym}-{day}"
        for r in rows:
            if isinstance(r, dict) and r.get("id") == rid:
                r["times_seen"] = int(r.get("times_seen") or 1) + 1
                q.write_text(json.dumps(rows, indent=2))
                return
        rows.append({
            "id": rid,
            "severity": "MEDIUM",
            "description": (
                f"RISK LIMIT EXEMPTED: {side} {qty} {sym} was allowed past a "
                f"live firm limit by the hedge carve-out. Reason given: {reason} "
                f"Ratify or revoke. The carve-out is narrow by construction "
                f"(structural mandate hedges only, measured beta must fall, "
                f"never past flat, never below the "
                f"{HARD_CASH_FLOOR_PCT * 100:.0f}% liquidity minimum, at most "
                f"{MAX_HEDGE_SLOTS} slots above the cap) — but it is still an "
                f"exemption, and an exemption nobody reviews is how a carve-out "
                f"becomes the rule. See risk_gate.py header."),
            "source": "risk_gate hedge carve-out",
            "ts": datetime.now(timezone.utc).isoformat(),
            "status": "awaiting_chairman",
            "times_seen": 1,
        })
        DATA.mkdir(exist_ok=True)
        q.write_text(json.dumps(rows, indent=2))
    except Exception as e:
        logger.warning(f"  [risk_gate] could not escalate exemption: {e}")


def unverified_streak(entries=None) -> int:
    """How many gate decisions in a row were ALLOW_UNVERIFIED.

    The one number that distinguishes "the API blipped once" from "this gate
    has not actually checked anything for a week". A guard whose failure mode
    is a silent pass needs a counter, or its own outage looks like quiet.
    """
    if entries is None:
        try:
            entries = json.loads(GATE_LOG.read_text()) if GATE_LOG.exists() else []
        except Exception:
            return 0
    n = 0
    for e in reversed(entries or []):
        if e.get("verdict") == "ALLOW_UNVERIFIED":
            n += 1
        else:
            break
    return n


if __name__ == "__main__":
    import sys
    logging.basicConfig(level=logging.INFO)
    if "--freeze" in sys.argv:
        _i = sys.argv.index("--freeze")
        _why = " ".join(sys.argv[_i + 1:]) or "Chairman freeze"
        _r = set_freeze(_why, by="cli")
        print(f"FREEZE in force: {_r['reason']} (undo: python3 risk_gate.py --clear-pause)")
        sys.exit(0)
    for _flag, _on in (("--freeze-exempt", True), ("--freeze-unexempt", False)):
        if _flag in sys.argv:
            _pod = sys.argv[sys.argv.index(_flag) + 1]
            _r = set_freeze_exempt(_pod, _on, by="cli")
            print(f"freeze exemptions now: {_r.get('exempt_pods')}")
            sys.exit(0)
    if "--clear-pause" in sys.argv:
        print("pause cleared" if clear_pause(by="cli") else "no pause record to clear")
        sys.exit(0)
    _p = pause_state()
    print(f"buy pause: {'IN FORCE until ' + str(_p.get('expires_at')) + ' (' + str(_p.get('source')) + ')' if _p else 'none'}")
    lim = limits()
    print(f"cash floor: {lim['cash_floor'] * 100:.0f}%   "
          f"position cap: {lim['max_positions']}")
    snap = snapshot()
    if snap is None:
        print("broker unreadable — the gate would allow, unverified")
    else:
        held = {s for s, v in snap["positions"].items() if v["qty"] != 0}
        print(f"equity ${snap['portfolio_value']:,.0f}  "
              f"cash ${snap['cash']:,.0f} "
              f"({snap['cash'] / snap['portfolio_value'] * 100:.1f}%)  "
              f"positions {len(held)}")
        for sym, side in (("SPY", "buy"), ("NVDA", "buy")):
            allowed, verdict, reason = check(sym, side, 1, snap=snap)
            print(f"  {sym:5} {side:4} -> {verdict}: {reason}")
    streak = unverified_streak()
    if streak:
        print(f"\n⚠ last {streak} decision(s) were unverified")
