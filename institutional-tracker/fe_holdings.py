#!/usr/bin/env python3
"""APEX CAPITAL — which holdings follow ONLY First Eagle's own exits.

Why (2026-12-26, open-bugs F16): every firm-wide exit was written for short
holds. A First Eagle stock is a multi-year thesis with its own rules
(fe_executor.exit_reasons: 25% hard stop, the monthly rerun turning AVOID, a
FactSet value cut, or a written kill criterion firing). The generic rules would
sell it first: main.py's -7% stop (-4% to -5% when the CRO is HIGH/CRITICAL),
+20% take-profit and 60-day max hold, the Step 0 stale exit, canary's -8% /
+30% force-sells, and review_agent's SELL recommendations.

A symbol is exempt from those ONLY when every one of these holds; anything
missing or unclear means the normal stops apply, exactly as before:

  1. config.FE_OWN_EXITS_ENABLED is True (off by default; Jack decides);
  2. pod_ledger's explicit attribution book says pod_fe (set by order_ledger
     when fe_executor's order went through the choke point);
  3. data/fe_orders.json has an unexited FE order for it with filled shares;
  4. the account holds no more shares than FE bought (another team's shares
     in the same name keep the normal stops);
  5. fe_executor's exits checked in within FE_EXITS_HEARTBEAT_HOURS: if the
     job that applies First Eagle's own stop is not running, nothing replaces
     the generic stops.

Never raises: a failure anywhere is "not exempt".
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

logger = logging.getLogger("fe_holdings")
BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
ORDERS = DATA_DIR / "fe_orders.json"
HEARTBEAT = DATA_DIR / "fe_exits_heartbeat.json"
STALE_ALERT = DATA_DIR / "fe_exits_stale_alert.json"
STALE_ALERT_EVERY_H = 6
POD_ID = "pod_fe"


def _cfg() -> tuple[bool, float]:
    try:
        import config
        return (bool(getattr(config, "FE_OWN_EXITS_ENABLED", False)),
                float(getattr(config, "FE_EXITS_HEARTBEAT_HOURS", 26)))
    except Exception:
        return False, 26.0


def _load(p: Path, default):
    try:
        return json.loads(p.read_text()) if p.exists() else default
    except Exception:
        return default


def _f(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


# NYSE full-day closures (nyse.com holiday calendar). A year missing here only
# makes the check stricter: an unlisted holiday counts as a trading day, so FE's
# names fall back to the firm-wide stops and Jack is emailed, never the reverse.
NYSE_HOLIDAYS = frozenset(date.fromisoformat(d) for d in (
    "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25", "2026-06-19",
    "2026-07-03", "2026-09-07", "2026-11-26", "2026-12-25",
    "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31", "2027-06-18",
    "2027-07-05", "2027-09-06", "2027-11-25", "2027-12-24",
    "2028-01-17", "2028-02-21", "2028-04-14", "2028-05-29", "2028-06-19", "2028-07-04",
    "2028-09-04", "2028-11-23", "2028-12-25",
))


def _market_closed_days(after: date, upto: date) -> int:
    """Days in (after, upto] on which the US market is shut."""
    n, d = 0, after + timedelta(days=1)
    while d <= upto:
        if d.weekday() >= 5 or d in NYSE_HOLIDAYS:
            n += 1
        d += timedelta(days=1)
    return n


def heartbeat_fresh(now: datetime | None = None) -> bool:
    """Did FE's exits check in within FE_EXITS_HEARTBEAT_HOURS, not counting
    days the market is shut? Before 2026-12-27 the window was wall-clock, so a
    Friday run was "stale" by Monday's open (64 h): FE's names went back to the
    7% stop and 60-day rule every Monday and after every holiday, ahead of
    Monday's own exits run. Each closed day in between now adds 24 h; missing
    a trading day still trips it."""
    _, hours = _cfg()
    hb = _load(HEARTBEAT, {})
    try:
        at = datetime.fromisoformat(str(hb.get("at")))
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return False
    now = now or datetime.now(timezone.utc)
    closed = _market_closed_days(at.date(), now.date())
    return timedelta(0) <= now - at <= timedelta(hours=hours + 24 * closed)


def write_heartbeat(n_checked: int, now: datetime | None = None) -> None:
    """fe_executor.exits() calls this only after a LIVE run whose sells all
    went through, or when FE holds nothing (open-bugs I5/I6, 2026-12-27)."""
    try:
        HEARTBEAT.parent.mkdir(parents=True, exist_ok=True)
        HEARTBEAT.write_text(json.dumps({"at": (now or datetime.now(timezone.utc)).isoformat(),
                                         "n_checked": n_checked}))
    except Exception as e:  # pragma: no cover
        logger.warning("[FEHoldings] heartbeat write failed: %s", e)


def fe_bought_qty() -> dict:
    """{SYMBOL: shares FE bought and still holds by its own records}."""
    out: dict = {}
    for o in _load(ORDERS, []):
        if o.get("exited"):
            continue
        q = _f(o.get("filled_qty"))
        if q > 0:
            t = str(o.get("ticker", "")).upper()
            out[t] = out.get(t, 0.0) + q
    return out


def _explicit_pod(sym: str) -> str | None:
    try:
        import pod_ledger
        rec = (pod_ledger._load().get("attribution") or {}).get(sym)
        return (rec or {}).get("pod")
    except Exception:
        return None


def send_urgent(subject: str, body: str) -> bool:
    """Email Jack now (not the digest). Tests replace this."""
    try:
        from email_sender import send_alert_email
        return bool(send_alert_email(subject, body, force=True))
    except Exception as e:
        logger.error("[FEHoldings] urgent email failed: %s | %s", subject, e)
        return False


def _alert_stale_exits(syms: list, now: datetime | None = None) -> None:
    """FE holds stock but its own exits have not checked in. The caller falls
    back to the firm-wide stops; Jack hears about it at once (at most every
    STALE_ALERT_EVERY_H hours), because FE's 25% stop and thesis exits are
    not running."""
    now = now or datetime.now(timezone.utc)
    last = _load(STALE_ALERT, {})
    try:
        at = datetime.fromisoformat(str(last.get("at")))
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        if timedelta(0) <= now - at < timedelta(hours=STALE_ALERT_EVERY_H):
            return
    except (TypeError, ValueError):
        pass
    hb = _load(HEARTBEAT, {}).get("at", "never")
    logger.error("[FEHoldings] First Eagle exits stale (last %s) while holding %s: "
                 "firm-wide stops apply", hb, syms)
    try:
        STALE_ALERT.parent.mkdir(parents=True, exist_ok=True)
        STALE_ALERT.write_text(json.dumps({"at": now.isoformat(), "symbols": syms}))
    except Exception:
        pass
    send_urgent("First Eagle stop-loss breach risk: FE's own exits are not running",
                f"First Eagle holds {', '.join(syms)} but fe_executor --exits last "
                f"checked in at {hb}. Until it runs again these names are back on the "
                f"firm-wide stops (7% stop, +20% take-profit, 60-day hold, 15% broker "
                f"stop) instead of FE's own 25% stop and thesis exits. Check the VM "
                f"cron line for fe_executor --exits and its log.")


def own_exits_symbols(held_qty: dict | None = None, now: datetime | None = None) -> set:
    """Symbols that follow only First Eagle's exits. `held_qty` is
    {SYMBOL: shares in the account}; without it, rule 4 can't be checked and
    nothing is exempt. If FE holds stock and its exits heartbeat is stale,
    nothing is exempt (the firm-wide stops take over) and Jack is emailed."""
    try:
        enabled, _ = _cfg()
        if not enabled or held_qty is None:
            return set()
        if not heartbeat_fresh(now):
            held = sorted(s for s in fe_bought_qty() if _f(held_qty.get(s)) > 0)
            if held:
                _alert_stale_exits(held, now)
            return set()
        out = set()
        for sym, mine in fe_bought_qty().items():
            held = _f(held_qty.get(sym))
            if held <= 0 or held > mine + 1e-6:
                continue
            if _explicit_pod(sym) != POD_ID:
                continue
            out.add(sym)
        return out
    except Exception as e:
        logger.warning("[FEHoldings] exemption check failed, normal stops apply: %s", e)
        return set()


def is_own_exits(sym: str, held_qty: float, now: datetime | None = None) -> bool:
    s = str(sym).upper()
    return s in own_exits_symbols({s: held_qty}, now)


def limits_for(sym: str, own: set) -> tuple[float | None, float | None]:
    """(stop_pct, size_cap) that apply to an exempt FE name, else (None, None)
    so the caller keeps its own. Alerts for FE names use FE's own numbers."""
    if str(sym).upper() not in own:
        return None, None
    try:
        # config, not fe_executor: importing the order step from every exit
        # path would make it look scheduled to wiring_audit.
        import config
        return (float(getattr(config, "FE_HARD_STOP", 0.25)),
                float(getattr(config, "FE_POSITION_CAP_PCT", 0.10)))
    except Exception:
        return None, None
