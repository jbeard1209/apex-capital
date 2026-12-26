#!/usr/bin/env python3
"""APEX CAPITAL — FIRST EAGLE BOARD (hard checks, no buy approvals)

Reads fe_picks_queue.json and sorts every pick into one of three outcomes:

    BLOCKED           a number is missing, a score is broken, or a red flag fired
    NEEDS_FULL_MODEL  the data is usable; the stock goes to the monthly full
                      model (fundamental_trial.py), where it needs a FactSet
                      check and a written thesis
    READY_FOR_JACK    passed the checks AND has a confirmed fundamental_trial
                      proposal with a write-up. Jack decides; nothing here buys.

The board approves NO buys. `approved` is always written empty: an order is
placed only by fe_executor.py, and only for a proposal Jack approved by name.

WHY THE OLD BOARD APPROVED EVERYTHING (76 approved / 0 rejected over 30 VM
sessions, 2026-11-19..12-22; found 2026-12-23):
  1. fe_pipeline only queues picks with MoS >= 25% and verdict BUY.
  2. `conviction` is computed from MoS alone (>= 25% gives 4 or 5).
  3. So all three rule-fallback votes (Value: MoS >= 25%; Quality: conviction
     >= 3; Risk: MoS >= 15% and conviction >= 2) were the same MoS test on a
     queue already filtered by it. Approval was certain by construction; the
     LLM votes, when they ran, saw only MoS, IV, price, conviction and verdict.
  4. It never read scoring_suite (Piotroski, Altman, value trap), the moat /
     gross margin, management, or whether the fraud check had actually run.
     RNR (12-22) passed at conviction 5 with Piotroski 0, Altman ERROR,
     moat NONE and gross margin 0: zero-filled data, not scores.
  5. It read the raw queue, not the CIO slate, so it approved 2 names on a day
     the CIO picked 0.
Old approvals do not carry over: this file is rewritten on every run.
"""
from __future__ import annotations
import json, logging, math
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger("fe_board")
BASE_DIR = Path(__file__).parent
DATA_DIR = BASE_DIR / "data"
PICKS_QUEUE    = DATA_DIR / "fe_picks_queue.json"
APPROVED_PICKS = DATA_DIR / "fe_approved_picks.json"
BOARD_LOG      = DATA_DIR / "fe_board_log.json"
TRIAL_PROPOSALS = DATA_DIR / "fundamental_trial_proposals.json"
MIN_MOS        = 0.25   # kept for readers; the pipeline filters on it
MAX_POSITIONS  = 6      # kept for readers; fe_executor enforces its own cap

# A margin of safety above this, or an IV this many times the price, is a data
# error far more often than a bargain (EOG's DCF IV was 5x its price in July).
MAX_PLAUSIBLE_MOS = 0.80
MAX_IV_TO_PRICE   = 4.0
# MoS should equal 1 - price/IV; a bigger gap means the fields disagree.
MOS_TOLERANCE     = 0.05
PROPOSAL_MAX_AGE_DAYS = 30

BLOCKED, NEEDS_FULL_MODEL, READY = "BLOCKED", "NEEDS_FULL_MODEL", "READY_FOR_JACK"


def _load(p, default=None):
    try:
        if p.exists():
            with open(p) as f: return json.load(f)
    except Exception as _e: logger.debug('[FEBoard] load failed: %s', _e); pass
    return default


def _num(v):
    """A finite float, or None. NaN and strings are not numbers here."""
    try:
        if isinstance(v, bool):
            return None
        f = float(v)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def data_checks(pick: dict) -> list[str]:
    """Every reason this pick cannot be considered. Empty list = usable.

    Missing is a reason, never a default: each check fails CLOSED, because a
    substituted constant is how RNR's zeros read as a conviction-5 value."""
    why = []
    if not str(pick.get("ticker") or "").strip():
        why.append("no ticker")

    price = _num(pick.get("current_price", pick.get("price")))
    iv = _num(pick.get("conservative_iv", pick.get("intrinsic_value", pick.get("iv"))))
    mos = _num(pick.get("margin_of_safety"))
    if price is None or price <= 0:
        why.append("price missing or not positive")
    if iv is None or iv <= 0:
        why.append("intrinsic value missing or not positive")
    if mos is None:
        why.append("margin of safety missing")
    if price and iv and price > 0 and iv > 0:
        if iv / price > MAX_IV_TO_PRICE:
            why.append(f"IV is {iv/price:.1f}x the price (implausible)")
        if mos is not None and abs(mos - (1 - price / iv)) > MOS_TOLERANCE:
            why.append(f"MoS {mos:.0%} does not match IV/price ({1 - price/iv:.0%})")
    if mos is not None and mos > MAX_PLAUSIBLE_MOS:
        why.append(f"MoS {mos:.0%} is implausible")
    if not pick.get("data_source"):
        why.append("no data source")

    # Fraud: a result has to exist and be clean.
    fr = pick.get("fraud_result") or {}
    if pick.get("blocked_by_fraud") or fr.get("risk_level") == "HIGH":
        why.append("fraud watchdog HIGH")
    elif not fr or fr.get("placeholder"):
        why.append("fraud check did not run")

    # Management: the pipeline's fallback is {"category": "FAIR", "score": 50}.
    mg = pick.get("mgmt_result") or {}
    if not mg or mg.get("placeholder") or set(mg) <= {"category", "score"}:
        why.append("management assessment did not run")
    elif str(mg.get("category", "")).upper() == "POOR":
        why.append("management rated POOR")

    # Moat: the real analyzer always returns gross_margin_avg; the fallback doesn't.
    mo = pick.get("moat_result") or {}
    gm = _num(mo.get("gross_margin_avg"))
    if not mo or mo.get("placeholder") or "gross_margin_avg" not in mo:
        why.append("moat analysis did not run")
    elif gm is None:
        # Service firms (schools like STRA, staffing) file no cost-of-revenue
        # line, so there is no gross margin to read. The analyzer still ran on
        # filings; accept it only if its free-cash margin is real and positive.
        fm = _num(mo.get("fcf_margin_avg"))
        if fm is None or fm <= 0:
            why.append("gross margin not reported and FCF margin missing or negative")
    elif gm <= 0:
        why.append("gross margin zero or negative")

    # Scoring suite: real scores, not error rows or zero-fills.
    ss = pick.get("scoring_suite")
    if not isinstance(ss, dict) or not ss:
        why.append("scoring suite did not run")
    else:
        pio = ss.get("piotroski") or {}
        ps = _num(pio.get("score"))
        if pio.get("error") or ps is None:
            why.append("Piotroski score missing")
        elif ps <= 0:
            why.append("Piotroski 0 (no data, or no quality)")
        elif ps <= 3:
            why.append(f"Piotroski {ps:.0f} is weak")
        alt = ss.get("altman") or {}
        zone = str(alt.get("zone") or "").upper()
        if alt.get("error") or zone in ("", "ERROR"):
            why.append("Altman Z missing or ERROR")
        elif zone == "DISTRESS":
            why.append("Altman Z in distress zone")
        vt = ss.get("value_trap") or {}
        if vt.get("error") or not vt.get("verdict"):
            why.append("value-trap check missing")
        elif vt.get("verdict") == "LIKELY TRAP":
            why.append("value-trap check: LIKELY TRAP")
    return why


def _trial_proposals() -> dict:
    """{TICKER: newest fundamental_trial proposal}."""
    rows = _load(TRIAL_PROPOSALS, [])
    rows = rows.get("proposals", []) if isinstance(rows, dict) else (rows or [])
    out = {}
    for r in rows:
        t = str(r.get("ticker", "")).upper()
        if t and str(r.get("date", "")) >= str(out.get(t, {}).get("date", "")):
            out[t] = r
    return out


def trial_check(ticker: str, proposals: dict, today=None) -> list[str]:
    """Reasons the full-model stage is not done. Empty list = ready for Jack."""
    today = today or datetime.now(timezone.utc).date()
    p = proposals.get(str(ticker).upper())
    if not p:
        return ["no full model yet (fundamental_trial)"]
    why = []
    fs = p.get("factset_status")
    if fs == "CONTRARIAN" and isinstance(p.get("thesis"), dict) and p["thesis"].get("why_market_wrong"):
        pass    # cheap only if the market is wrong, and a written thesis says why
    elif fs != "CONFIRMED":
        why.append(f"FactSet check is {fs or 'missing'}, not CONFIRMED"
                   + (" (CONTRARIAN needs a written thesis)" if fs == "CONTRARIAN" else ""))
    try:
        age = (today - datetime.fromisoformat(str(p.get("date"))[:10]).date()).days
        if age > PROPOSAL_MAX_AGE_DAYS:
            why.append(f"full model is {age} days old")
    except ValueError:
        why.append("full model has no date")
    wu = p.get("writeup")
    if not wu or not (Path(wu) if Path(wu).is_absolute() else BASE_DIR / wu).exists():
        why.append("no written thesis")
    return why


def review(picks: list[dict], proposals: dict | None = None, today=None) -> list[dict]:
    """Annotate each pick with board_decision and board_reasons. Pure."""
    proposals = _trial_proposals() if proposals is None else proposals
    out = []
    for pick in picks:
        p = dict(pick)
        why = data_checks(p)
        if why:
            p["board_decision"], p["board_reasons"] = BLOCKED, why
        else:
            stage = trial_check(p.get("ticker", ""), proposals, today)
            p["board_decision"] = NEEDS_FULL_MODEL if stage else READY
            p["board_reasons"] = stage
        p.pop("board_votes", None)
        out.append(p)
    return out


def run_board() -> dict:
    queue = _load(PICKS_QUEUE, {})
    picks = queue if isinstance(queue, list) else queue.get("picks", [])
    reviewed = review(picks or [])
    blocked = [p for p in reviewed if p["board_decision"] == BLOCKED]
    eligible = [p for p in reviewed if p["board_decision"] == NEEDS_FULL_MODEL]
    ready = [p for p in reviewed if p["board_decision"] == READY]
    for p in reviewed:
        logger.info("[FEBoard] %s %s: %s", p["board_decision"], p.get("ticker"),
                    "; ".join(p["board_reasons"]) or "all checks passed")

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with open(APPROVED_PICKS, "w") as f:
        json.dump({"generated_at": datetime.now().isoformat(),
                   "policy": "hard checks only; the board approves no buys, Jack does",
                   "approved": [],
                   "eligible": eligible,
                   "ready_for_jack": ready,
                   "rejected": blocked}, f, indent=2, default=str)

    log = _load(BOARD_LOG, {"sessions": []})
    log["sessions"].append({"ts": datetime.now().isoformat(), "approved": 0,
                            "blocked": len(blocked), "eligible": len(eligible),
                            "ready_for_jack": len(ready), "rejected": len(blocked)})
    log["sessions"] = log["sessions"][-30:]
    with open(BOARD_LOG, "w") as f:
        json.dump(log, f, indent=2)

    return {"approved_count": 0, "rejected_count": len(blocked), "approved": [],
            "eligible": eligible, "ready_for_jack": ready, "rejected": blocked}

# Legacy alias
run_fe_board = run_board

if __name__ == "__main__":
    # Woken by wake_agent.py — handle the inbox and exit. Must be the first
    # statement in __main__: everything below this line is the full pipeline,
    # and a wake is explicitly not a request to run it.
    from agent_inbox import handle_wake_if_requested as _wake
    if _wake('FEBoard'):
        raise SystemExit(0)
    logging.basicConfig(level=logging.INFO)
    r = run_board()
    print(f"Blocked: {r['rejected_count']}  Needs full model: {len(r['eligible'])}  "
          f"Ready for Jack: {len(r['ready_for_jack'])}  Approved to buy: 0")
    for p in r["rejected"] + r["eligible"] + r["ready_for_jack"]:
        print(f"  {p.get('ticker')}: {p['board_decision']} — {'; '.join(p['board_reasons']) or 'ok'}")
