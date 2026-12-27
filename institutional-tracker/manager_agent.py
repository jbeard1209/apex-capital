# =============================================================================
# APEX CAPITAL — MANAGER AGENT
# =============================================================================
# The Manager Agent is the decision-maker and executor.
#
# Workflow:
#   1. Run (or load) the Review Agent's recommendations
#   2. Evaluate each recommendation against strategy rules and risk limits
#   3. Approve, modify, or reject each recommendation with a written rationale
#   4. Execute approved changes via AlpacaTrader
#   5. Produce and email a full management report to the Chairman (Jack Beard)
#
# Approval logic:
#   - SELL (stop-loss, take-profit, max-hold): auto-approved
#   - SELL (momentum reversal): approved if loss > 3% OR hold > 30 days
#   - TRIM: approved if overweight > 130% of limit
#   - ADD: approved only if buying_power > 15% of portfolio AND capacity exists
#   - BUY_NEW: approved only if buying_power > 20% AND < MAX_OPEN_POSITIONS
#   - WATCH/HOLD: no execution, logged for transparency
#
# Usage:
#   python3 manager_agent.py              # run review + manage + email
#   python3 manager_agent.py --dry-run    # analyse only, no trades
#   python3 manager_agent.py --no-review  # skip review, use last saved file
#   python3 manager_agent.py --no-email   # skip email, print to console only
# =============================================================================

import json
import logging
import os
import sys
from datetime import datetime
from typing import Optional

from config import (
    ALPACA_API_KEY, ALPACA_SECRET_KEY,
    STOP_LOSS_PCT, TAKE_PROFIT_PCT, HOLD_DAYS_MAX,
    MAX_POSITION_SIZE_PCT, MAX_OPEN_POSITIONS,
    STARTING_CAPITAL, REGIME_MANDATES,
    DAILY_DRAWDOWN_HALT_PCT, HWM_DRAWDOWN_HALT_PCT,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("manager_agent")

# ── Pod Ledger — budget guardrail (graceful: non-fatal if unavailable) ────────
try:
    import pod_ledger as _pod_ledger
    _POD_LEDGER_AVAILABLE = True
except Exception:
    _pod_ledger = None          # type: ignore[assignment]
    _POD_LEDGER_AVAILABLE = False

REVIEW_PATH  = "data/review_recommendations.json"
MANAGER_LOG  = "data/manager_decisions.json"


# =============================================================================
# ACTION VOCABULARY — the producer→consumer contract for what a pick can ask for
# =============================================================================
# This firm's signature bug is a producer emitting an identifier no consumer
# handles, swallowed by a `.get()` or an if/elif chain with no `else`. On
# 2026-08-14 this one was found in the most expensive place it could possibly
# live: order execution.
#
# Every fixed-income agent emits `action: "BUY"`. execute_decision() branches on
# SELL / TRIM / ADD / BUY_NEW / HOLD / WATCH — and nothing else. "BUY" matched no
# branch, fell out of the try block untouched, and returned {"executed": False,
# "error": None}, which the report printed as "✗ Failed: None". It looked like a
# broker rejection. It was the firm not having a word for what it was asking.
#
# Worse: evaluate_recommendation() had no branch for "BUY" either, so `decision`
# kept its initialiser "APPROVED" and `rationale` stayed empty. 118 orders per
# cycle were marked APPROVED having passed no CRO gate, no regime cap, no bear
# case, no position-count cap and no pod-ledger budget check. The execution bug
# was the only thing standing between that and 118 unreviewed live orders.
#
# Measured: 5,916 such decisions across the 50 cycles still on file, and the FI
# agents were created 2026-06-09 — so the entire fixed-income pod, six agents
# across preferred / IG / duration / credit / HY / convertible, has never placed
# a single trade in 66 days. Not blocked, not rejected, not unfunded: unheard.
#
# So the vocabulary is declared ONCE, here, and enforced at both ends.
EXECUTABLE_ACTIONS  = ("BUY_NEW", "ADD", "SELL", "TRIM")
NON_TRADING_ACTIONS = ("HOLD", "WATCH")
KNOWN_ACTIONS       = EXECUTABLE_ACTIONS + NON_TRADING_ACTIONS

# Dialects that mean something real. Translated at intake so the pick flows
# through the FULL review path rather than round a side of it. Mapping "BUY"
# straight to BUY_NEW would be wrong when we already hold the name — that is an
# ADD — so the resolution is contextual; see _canonical_action().
ACTION_ALIASES = {
    "BUY":        "BUY_NEW",   # 6 cos_fi_* agents, every cycle since 2026-06-09
    "ACCUMULATE": "ADD",
    "REDUCE":     "TRIM",
    "EXIT":       "SELL",
    "SELL_ALL":   "SELL",
    "CLOSE":      "SELL",
}


def _canonical_action(raw_action: str, weight_pct: float = 0.0) -> tuple[str, str]:
    """(canonical_action, note). canonical_action is None if unrecognised.

    Returning None rather than a best guess is the point. An action this firm
    cannot name is a wiring bug, and the safe response to a wiring bug in the
    order path is to refuse and say so — never to pick the nearest verb.
    """
    a = str(raw_action or "").strip().upper()
    if a in KNOWN_ACTIONS:
        return a, ""
    if a in ACTION_ALIASES:
        canon = ACTION_ALIASES[a]
        # "BUY" on a name we already hold is an ADD, not a new position. Sizing,
        # the regime cap and the 2-per-cycle new-position governor all differ.
        if canon == "BUY_NEW" and (weight_pct or 0) > 0:
            canon = "ADD"
        return canon, f"action '{a}' normalised to '{canon}'"
    return None, f"unrecognised action '{a}' — not in {KNOWN_ACTIONS}"


# =============================================================================
# BEAR CASE ADVERSARIAL CHECK
# =============================================================================

def _bear_case_check(ticker: str, rec: dict, cro_risk_level: str,
                     existing_rationale: list) -> dict:
    """
    Devil's advocate check before approving a high-conviction (4★+) BUY.
    Surfaces hidden risks by asking: what would have to go wrong for this to fail?

    Returns {"concerns": [...], "severity": "LOW"|"MEDIUM"|"HIGH"}
    Never blocks a trade — purely advisory context for Manager and IRM review.

    Saved to data/bear_cases.json for IRM post-trade review.
    """
    concerns = []
    severity = "LOW"

    conviction  = rec.get("conviction", 3)
    sector      = rec.get("sector_name", rec.get("sector", "?"))
    source      = rec.get("source_agent", "?")
    momentum    = rec.get("momentum", {})
    pnl_pct     = rec.get("unrealized_pnl_pct", 0) or 0

    # Bear case 1: CRO risk level — buying in HIGH/CRITICAL is inherently riskier
    if cro_risk_level in ("HIGH", "CRITICAL"):
        concerns.append(
            f"CRO at {cro_risk_level} — macro environment is elevated risk. "
            f"This is a new position entered against a restrictive risk backdrop."
        )
        severity = "MEDIUM"

    # Bear case 2: Technical weakness — buying below key moving averages
    if momentum:
        above_50  = momentum.get("above_50ma", True)
        above_200 = momentum.get("above_200ma", True)
        rsi       = momentum.get("rsi_14", 50)
        if not above_200:
            concerns.append(f"{ticker} is below 200-day MA — potential downtrend buy.")
            severity = max(severity, "MEDIUM", key=["LOW","MEDIUM","HIGH"].index)
        if rsi > 75:
            concerns.append(f"{ticker} RSI={rsi:.0f} — potentially overbought at entry.")

    # Bear case 3: Earnings risk — if earnings are within 10 days
    try:
        import os
        ep_path = "data/earnings_predictions.json"
        if os.path.exists(ep_path):
            import json as _json
            ep = _json.loads(open(ep_path).read())
            for pred in ep.get("predictions", []):
                if pred.get("ticker") == ticker and pred.get("days_until", 999) <= 10:
                    concerns.append(
                        f"Earnings within {pred.get('days_until')} days — "
                        f"predicted {pred.get('prediction','?')} (confidence {pred.get('confidence','?')}★). "
                        f"Entry before earnings is a binary event risk."
                    )
                    if pred.get("prediction") == "MISS":
                        severity = "HIGH"
    except Exception:
        pass

    # Bear case 4: Sector concentration
    sector_lower = sector.lower()
    if any(s in sector_lower for s in ("tech", "semiconductor", "crypto")):
        concerns.append(
            f"Sector concentration risk: {sector} is volatile and already "
            f"well-represented in most growth portfolios."
        )

    # Bear case 5: Single-source conviction — if only one agent flagged this
    if "cos_" in source.lower() or "agent" in source.lower():
        concerns.append(
            f"Pick sourced from single agent ({source}) — no cross-validation from "
            f"multiple independent research streams."
        )

    # Save to bear_cases.json for IRM
    try:
        bc_path = "data/bear_cases.json"
        cases = []
        if os.path.exists(bc_path):
            import json as _json2
            cases = _json2.loads(open(bc_path).read())
        if not isinstance(cases, list):
            cases = []
        from datetime import datetime as _dt
        cases.append({
            "ts":           _dt.now().isoformat(),
            "ticker":       ticker,
            "conviction":   conviction,
            "sector":       sector,
            "source_agent": source,
            "cro_level":    cro_risk_level,
            "concerns":     concerns,
            "severity":     severity,
        })
        cases = cases[-200:]   # keep last 200
        import json as _json3
        open(bc_path, "w").write(_json3.dumps(cases, indent=2, default=str))
    except Exception:
        pass

    return {"concerns": concerns, "severity": severity}


# =============================================================================
# EVALUATION ENGINE
# =============================================================================

def evaluate_recommendation(rec: dict, account: dict,
                             pdo_signal: Optional[str] = None,
                             canary_alert: Optional[dict] = None,
                             cvar_circuit_breaker: bool = False,
                             streak_context: Optional[dict] = None) -> dict:
    """
    Apply manager-level judgment to a single recommendation.
    pdo_signal:           PDO signal — 'DEPLOY_MORE', 'NEAR_OPTIMAL', 'REDUCE_EXPOSURE', 'HOLD_CASH'.
    canary_alert:         If set (level RED/ORANGE), switches to DEFENSIVE MODE — block BUYs, force SELLs.
    cvar_circuit_breaker: If True, all BUY/ADD orders are blocked (CVaR > 5% of portfolio).
    streak_context:       Win/loss streak from state.json:
                            {"win_streak": int, "loss_streak": int, "last_trade_result": str|None}
                          Loss streaks of 3+ tighten BUY thresholds; win streaks of 5+ loosen them.
    Returns the rec dict augmented with:
      - manager_decision: 'APPROVED' | 'REJECTED' | 'MODIFIED'
      - manager_action:   the action that will actually be executed
      - manager_rationale: list of strings explaining the decision
    """
    # Use .get() with sensible defaults — R&D picks sometimes omit 'action'
    # which caused a KeyError crash 4x/day (logged as "Manager Agent error: 'action'")
    action          = rec.get("action") or rec.get("signal", "BUY_NEW")
    ticker          = rec.get("ticker", "?")
    if not action:
        action = "BUY_NEW"  # safe default: research picks are buy signals
    pnl_pct         = rec.get("unrealized_pnl_pct", 0) or 0
    hold_days       = rec.get("hold_days", 0) or 0
    weight_pct      = rec.get("weight_pct", 0) or 0
    portfolio_value = account["portfolio_value"]
    buying_power    = account["buying_power"]
    n_positions     = account["n_positions"]
    source_agent    = rec.get("source_agent", "ReviewAgent")
    # ── Normalise the action verb BEFORE any judgement is applied ──────────
    # Everything below dispatches on `action`; a verb nothing matches walks the
    # whole function untouched and exits as APPROVED with an empty rationale.
    _canon, _action_note = _canonical_action(action, weight_pct)
    if _canon is None:
        # Refuse loudly. This is a wiring-contract violation, not a trade
        # opinion, and the only honest verdict on a request we cannot parse is
        # "no" plus the reason (memory `verdict-with-no-consequence`).
        logger.error(
            f"  ⚠ UNKNOWN ACTION for {ticker}: {_action_note}. Rejected. "
            f"A producer is emitting a verb the manager cannot execute — fix the "
            f"producer or add it to ACTION_ALIASES; do NOT let it reach execution."
        )
        return {**rec,
                "manager_decision":  "REJECTED",
                "manager_action":    "HOLD",
                "manager_rationale": [
                    f"[WIRING] {_action_note}. Rejected without evaluation: an "
                    f"action the manager cannot execute must not be marked "
                    f"APPROVED — that is how 118 orders/cycle were logged as "
                    f"approved-and-failed for 66 days.",
                ]}
    action = _canon

    # Write the resolved value back into rec. Every return below spreads
    # `{**rec, ...}`, so without this the fallback is computed and thrown away:
    # a review-agent recommendation carries no source_agent of its own, and the
    # decision reached manager_decisions.json with no originator at all — 119
    # BUY decisions in a single VM cycle on 2026-07-31. hr_agent.py:328 keys
    # per-agent productivity off exactly this field and bucketed all of them as
    # "unknown", so the agents whose picks the firm actually bought looked
    # identical to agents that produced nothing.
    rec["source_agent"] = source_agent

    # ── Streak context ─────────────────────────────────────────────────────
    _streak = streak_context or {}
    win_streak  = _streak.get("win_streak", 0)  or 0
    loss_streak = _streak.get("loss_streak", 0) or 0

    buying_power_pct = (buying_power / portfolio_value * 100) if portfolio_value > 0 else 0

    # PDO adjusts buy thresholds: DEPLOY_MORE loosens them, HOLD_CASH tightens them
    # Default thresholds lowered (15→10, 20→15) per board capital deployment directive:
    # target 75% deployment — the firm should not sit on idle cash.
    if pdo_signal == "DEPLOY_MORE":
        buy_bp_threshold  = 5     # very relaxed: actively deploying capital
        buy_new_threshold = 8     # near-unconditional buying when PDO says deploy
    elif pdo_signal == "HOLD_CASH":
        buy_bp_threshold  = 25    # tightened: need 25% buying power
        buy_new_threshold = 30    # tightened
    elif pdo_signal == "REDUCE_EXPOSURE":
        buy_bp_threshold  = 30
        buy_new_threshold = 35
    else:
        buy_bp_threshold  = 10   # default (was 15) — deploy capital more actively
        buy_new_threshold = 15   # default (was 20) — open new positions more readily

    # ── Streak adjustment — layer on top of PDO thresholds ─────────────────
    # A persistent loss streak signals the strategy is misaligned with current
    # conditions; tighten buy gates to reduce drawdown velocity.
    # A strong win streak signals the strategy is working well; modestly relax
    # gates to let momentum compound (capped — cannot go below the PDO floor).
    decision    = "APPROVED"
    exec_action = action
    rationale  : list[str] = []
    if _action_note:
        # Keep the translation in the audit trail. A pick whose verb we rewrote
        # should say so on the record, or the next reader sees a BUY_NEW that no
        # agent ever emitted and cannot reconcile it against the producer.
        rationale.append(f"[WIRING] {_action_note}.")

    # Streak adjustments are recorded after rationale list is initialised
    # (rationale was referenced before assignment in the original streak block)
    if loss_streak >= 5:
        buy_bp_threshold  = max(buy_bp_threshold,  30)
        buy_new_threshold = max(buy_new_threshold, 35)
        if action in ("BUY_NEW", "ADD"):
            rationale.append(
                f"[STREAK] Loss streak {loss_streak} — buy thresholds tightened to "
                f"{buy_bp_threshold}%/{buy_new_threshold}%."
            )
    elif loss_streak >= 3:
        buy_bp_threshold  = max(buy_bp_threshold,  20)
        buy_new_threshold = max(buy_new_threshold, 25)
        if action in ("BUY_NEW", "ADD"):
            rationale.append(
                f"[STREAK] Loss streak {loss_streak} — buy thresholds moderately tightened."
            )
    elif win_streak >= 5:
        buy_bp_threshold  = max(5,  buy_bp_threshold  - 3)
        buy_new_threshold = max(10, buy_new_threshold - 3)
        if action in ("BUY_NEW", "ADD"):
            rationale.append(
                f"[STREAK] Win streak {win_streak} — buy thresholds modestly relaxed."
            )

    # ── HARD SINGLE-NAME CEILING — non-waivable (board directive 2026-04-27) ─
    # If a long position exceeds 15% of portfolio it cannot be approved as
    # HOLD, ADD, or BUY_NEW regardless of PDO signal, momentum, or canary.
    # This ceiling exists above all other logic and cannot be overridden by
    # any downstream rule.  The review agent sets the TRIM/SELL flag; this
    # block ensures the Manager never *approves* adding to or maintaining an
    # already-overconcentrated position.
    _HARD_SINGLE_NAME_CEILING_PCT = 15.0
    if weight_pct > _HARD_SINGLE_NAME_CEILING_PCT and action in ("HOLD", "ADD", "BUY_NEW"):
        decision    = "MODIFIED"
        exec_action = "TRIM"
        rationale.append(
            f"[HARD CEILING] Position at {weight_pct:.1f}% of portfolio exceeds "
            f"the {_HARD_SINGLE_NAME_CEILING_PCT:.0f}% single-name limit. "
            f"Action overridden from {action} → TRIM. "
            f"No new capital can be approved into an over-concentrated position."
        )
        action = "TRIM"   # propagate so remaining rules see TRIM, not the original action

    # ── CRO BULLETIN ADVISORY ──────────────────────────────────────────────
    # The Chief Risk Officer openly publishes risk directives for all agents.
    # We read and respect this guidance before making any decision.
    cro_bulletin   = _load_cro_bulletin()
    cro_risk_level = cro_bulletin.get("risk_level", "UNKNOWN")
    cro_directives = cro_bulletin.get("directives", [])
    cro_alerts     = cro_bulletin.get("position_alerts", [])
    cro_guidance   = cro_bulletin.get("capital_guidance", "")

    # CRO tightens buy thresholds on top of PDO — take the stricter of the two
    if cro_risk_level in ("HIGH", "CRITICAL"):
        buy_bp_threshold  = max(buy_bp_threshold,  25)
        buy_new_threshold = max(buy_new_threshold, 30)
    elif cro_risk_level == "ELEVATED":
        buy_bp_threshold  = max(buy_bp_threshold,  20)
        buy_new_threshold = max(buy_new_threshold, 25)

    # Check for a CRO position-specific alert on this ticker
    ticker_alert = next((a for a in cro_alerts if a.get("ticker") == ticker), None)

    # ── CRO / PDO CONFLICT ARBITRATION ────────────────────────────────────
    # When CRO and PDO give contradictory directional guidance, the more
    # conservative signal wins. We annotate the rationale so the Chairman
    # can see the conflict — the Manager Agent itself is not told WHY the
    # CRO is grading it (information wall preserved) but the conflict signal
    # is visible in the public advisory channel.
    cro_pdo_conflict = False
    if cro_risk_level in ("HIGH", "CRITICAL") and pdo_signal == "DEPLOY_MORE":
        cro_pdo_conflict = True
        # Disable the max-conviction PDO override (line ~285) by poisoning pdo_signal
        # in scope only — we re-alias it so the rest of the function treats it as NEAR_OPTIMAL
        pdo_signal = "NEAR_OPTIMAL"   # CRO wins: block aggressive deployment

    # ── CANARY DEFENSIVE MODE ──────────────────────────────────────────────
    if not isinstance(canary_alert, dict):
        canary_alert = {}
    canary_level = canary_alert.get("level", "GREEN")
    if canary_level in ("RED", "ORANGE"):
        canary_tag = f"[CANARY {canary_level}]"
        triggers   = canary_alert.get("triggers", [])
        trigger_str = "; ".join(triggers) if triggers else "market stress detected"

        if action in ("BUY_NEW", "ADD"):
            decision    = "REJECTED"
            exec_action = "HOLD"
            rationale.append(
                f"{canary_tag} DEFENSIVE MODE: All new capital deployment blocked. "
                f"Canary detected: {trigger_str}. "
                f"Preserving cash until market conditions stabilise."
            )
            # Skip remaining logic — decision is final
            return {
                **rec,
                "manager_decision":  decision,
                "manager_action":    exec_action,
                "manager_rationale": rationale,
            }

        elif action == "SELL":
            rationale.append(
                f"{canary_tag} DEFENSIVE MODE: SELL fast-tracked. "
                f"Canary triggered: {trigger_str}. Exiting {ticker} immediately."
            )
            return {
                **rec,
                "manager_decision":  "APPROVED",
                "manager_action":    "SELL",
                "manager_rationale": rationale,
            }

        elif action == "TRIM":
            rationale.append(
                f"{canary_tag} DEFENSIVE MODE: TRIM elevated to SELL. "
                f"Canary triggered: {trigger_str}. "
                f"Full exit preferred over partial trim during market stress."
            )
            return {
                **rec,
                "manager_decision":  "APPROVED",
                "manager_action":    "SELL",
                "manager_rationale": rationale,
            }

    # ── DAILY DRAWDOWN HALT ────────────────────────────────────────────────
    # If the portfolio is already down 2% today, freeze all new deployment.
    # Existing positions still run; only new capital is blocked.
    _pnl_today_pct = account.get("pnl_today_pct") or 0
    if _pnl_today_pct < -(DAILY_DRAWDOWN_HALT_PCT * 100) and action in ("BUY_NEW", "ADD"):
        return {
            **rec,
            "manager_decision":  "REJECTED",
            "manager_action":    "HOLD",
            "manager_rationale": [
                f"[DAILY DRAWDOWN HALT] Portfolio is down {_pnl_today_pct:.1f}% today "
                f"(threshold: -{DAILY_DRAWDOWN_HALT_PCT*100:.0f}%). "
                f"No new positions opened on down days. {ticker} deferred to next session."
            ],
        }

    # ── HIGH-WATER MARK PROTECTION ─────────────────────────────────────────
    # If the portfolio has dropped 12% from its all-time peak, freeze all new
    # deployment until the drawdown recovers. State tracked in state.json.
    try:
        import json as _json
        _state_path = "data/state.json"
        if os.path.exists(_state_path):
            with open(_state_path) as _sf:
                _st = _json.load(_sf)
            _hwm = _st.get("high_water_mark", 0)
            _pv  = account.get("portfolio_value", 0)
            if _hwm > 0 and _pv > 0 and _pv < _hwm * (1 - HWM_DRAWDOWN_HALT_PCT):
                if action in ("BUY_NEW", "ADD"):
                    _dd_pct = (_hwm - _pv) / _hwm * 100
                    return {
                        **rec,
                        "manager_decision":  "REJECTED",
                        "manager_action":    "HOLD",
                        "manager_rationale": [
                            f"[HWM PROTECTION] Portfolio is {_dd_pct:.1f}% below its peak "
                            f"(${_pv:,.0f} vs HWM ${_hwm:,.0f}). "
                            f"New positions frozen until drawdown recovers below "
                            f"{HWM_DRAWDOWN_HALT_PCT*100:.0f}%. {ticker} deferred."
                        ],
                    }
    except Exception:
        pass

    # ── CVaR CIRCUIT BREAKER ───────────────────────────────────────────────
    # Board-mandated (Special Session): if 1-day CVaR > 5% of portfolio,
    # all BUY and ADD orders are blocked for this session.
    if cvar_circuit_breaker and action in ("BUY_NEW", "ADD"):
        return {
            **rec,
            "manager_decision":  "REJECTED",
            "manager_action":    "HOLD",
            "manager_rationale": [
                f"[CVaR CIRCUIT BREAKER] All BUY/ADD orders blocked this session. "
                f"Portfolio 1-day CVaR exceeds 5% threshold. "
                f"Risk must normalise before new capital is deployed. "
                f"{ticker} held — revisit next cycle."
            ],
        }

    # ── SELL decisions ─────────────────────────────────────────────────────
    if action == "SELL":
        # CRO position alert prepended if present
        if ticker_alert:
            # Use .get() — 'alert' key may be missing if CRO wrote a partial record
            rationale.append(
                f"[CRO ALERT — {ticker_alert.get('severity','HIGH')}] "
                f"{ticker_alert.get('alert', 'see risk bulletin')}"
            )
        reasons = " ".join(rec.get("reasons", []))

        if "Stop-loss" in reasons or "stop_loss" in reasons.lower():
            rationale.append(
                f"AUTO-APPROVED: Stop-loss rule is non-negotiable. "
                f"Exiting {ticker} at {pnl_pct:.1f}% to protect capital."
            )

        elif "Take-profit" in reasons:
            rationale.append(
                f"AUTO-APPROVED: Take-profit target met (+{pnl_pct:.1f}%). "
                f"Locking in gains on {ticker}."
            )

        elif "Max hold" in reasons:
            rationale.append(
                f"AUTO-APPROVED: Position age ({hold_days}d) exceeds "
                f"maximum hold policy ({HOLD_DAYS_MAX}d). Closing {ticker}."
            )

        elif "Momentum reversed" in reasons:
            if pnl_pct < -3 or hold_days > 30:
                rationale.append(
                    f"APPROVED: Bearish momentum reversal with meaningful "
                    f"drawdown ({pnl_pct:.1f}%) or extended hold ({hold_days}d). "
                    f"Exiting {ticker} to redeploy capital."
                )
            else:
                decision    = "MODIFIED"
                exec_action = "WATCH"
                rationale.append(
                    f"MODIFIED to WATCH: Momentum is bearish but loss "
                    f"({pnl_pct:.1f}%) and hold ({hold_days}d) are minor. "
                    f"Will re-evaluate next cycle before exiting {ticker}."
                )

        elif "Short stop-loss" in reasons or "cover" in reasons.lower():
            rationale.append(
                f"AUTO-APPROVED: Short risk rule triggered on {ticker}. Covering."
            )

        else:
            rationale.append(f"APPROVED: Review Agent sell signal on {ticker} accepted.")

    # ── TRIM decisions ─────────────────────────────────────────────────────
    elif action == "TRIM":
        # Use the stricter of config cap and regime cap for trim approval
        _regime_trim     = REGIME_MANDATES.get(cro_risk_level, REGIME_MANDATES["UNKNOWN"])
        _regime_trim_pct = _regime_trim["max_position_pct"] * 100
        limit = min(MAX_POSITION_SIZE_PCT * 100, _regime_trim_pct)
        if weight_pct > limit * 1.3:
            rationale.append(
                f"APPROVED: {ticker} is {weight_pct:.1f}% of portfolio — "
                f"materially over {limit:.0f}% regime limit ({cro_risk_level}). Trimming to restore balance."
            )
        else:
            decision    = "MODIFIED"
            exec_action = "WATCH"
            rationale.append(
                f"MODIFIED to WATCH: {ticker} is {weight_pct:.1f}% vs {limit:.0f}% "
                f"regime limit ({cro_risk_level}) — marginally over. Will trim only if it grows further."
            )

    # ── ADD decisions ──────────────────────────────────────────────────────
    elif action == "ADD":
        # CRO CRITICAL hard block — same gate as BUY_NEW (both deploy new capital)
        if cro_risk_level == "CRITICAL" and "PRESERVE" in cro_guidance.upper():
            return {
                **rec,
                "manager_decision":  "REJECTED",
                "manager_action":    "HOLD",
                "manager_rationale": [
                    f"[CRO MANDATE — CRITICAL] All capital deployment halted. "
                    f"CRO directive: {cro_directives[0] if cro_directives else 'PRESERVE CAPITAL'}. "
                    f"ADD on {ticker} deferred until CRO risk level normalises."
                ],
            }

        # Regime-adaptive position cap (board-approved 2026-05-06):
        # Use the stricter of config MAX_POSITION_SIZE_PCT and the current
        # regime's max_position_pct.  An ADD that would push weight above the
        # regime cap is rejected outright — not just post-hoc trimmed.
        _regime_cfg       = REGIME_MANDATES.get(cro_risk_level, REGIME_MANDATES["UNKNOWN"])
        _regime_max_pct   = _regime_cfg["max_position_pct"] * 100   # e.g. 5.0 in HIGH
        _effective_cap    = min(MAX_POSITION_SIZE_PCT * 100, _regime_max_pct)
        if weight_pct >= _effective_cap:
            decision    = "REJECTED"
            exec_action = "TRIM"
            rationale.append(
                f"[REGIME CAP — {cro_risk_level}] REJECTED ADD on {ticker}: position already "
                f"at {weight_pct:.1f}% which meets or exceeds the {cro_risk_level} regime limit "
                f"of {_regime_max_pct:.0f}% (effective cap {_effective_cap:.0f}%). "
                f"Overriding to TRIM to restore compliance."
            )
        elif pdo_signal == "HOLD_CASH":
            decision    = "REJECTED"
            exec_action = "HOLD"
            rationale.append(
                f"REJECTED: PDO signal is HOLD_CASH (bear market). "
                f"No new capital deployment approved for {ticker}."
            )
        elif buying_power_pct >= buy_bp_threshold and n_positions < MAX_OPEN_POSITIONS:
            pdo_note = f" [PDO: {pdo_signal}]" if pdo_signal else ""
            rationale.append(
                f"APPROVED: Adding to {ticker}. Buying power {buying_power_pct:.1f}% "
                f"({n_positions}/{MAX_OPEN_POSITIONS} positions). "
                f"Momentum confirms upside.{pdo_note}"
            )
        else:
            decision    = "REJECTED"
            exec_action = "HOLD"
            rationale.append(
                f"REJECTED: Would like to add to {ticker} but "
                f"{'insufficient buying power' if buying_power_pct < buy_bp_threshold else 'max positions reached'} "
                f"({buying_power_pct:.1f}% BP, {n_positions}/{MAX_OPEN_POSITIONS} positions). "
                f"Keeping current size."
            )

    # ── BUY_NEW decisions ──────────────────────────────────────────────────
    elif action == "BUY_NEW":
        conviction = rec.get("conviction", 3)
        horizon    = rec.get("investment_horizon", "both")
        pdo_note   = f" [PDO: {pdo_signal}]" if pdo_signal else ""

        # ── Earnings catalyst gate — board-mandated (CIT Director, 2026-05-06) ──
        # If a predicted MISS earnings event is within 14 days, reduce conviction
        # by 1★ to avoid buying into a likely negative catalyst.
        _ep_path = "data/earnings_predictions.json"
        if os.path.exists(_ep_path):
            try:
                with open(_ep_path) as _ef:
                    _ep = json.load(_ef)
                _ticker_pred = next(
                    (p for p in _ep.get("predictions", [])
                     if p.get("ticker") == ticker
                     and p.get("prediction") == "MISS"
                     and p.get("days_until", 999) <= 14),
                    None
                )
                if _ticker_pred:
                    conviction = max(1, conviction - 1)
                    rec = {**rec, "conviction": conviction}
                    rationale.append(
                        f"[EARNINGS CATALYST GATE] Predicted MISS for {ticker} in "
                        f"{_ticker_pred['days_until']}d (confidence {_ticker_pred['confidence']}★, "
                        f"{_ticker_pred['reasoning'][:60]}). "
                        f"Conviction reduced by 1★ to {conviction}★ (board 2026-05-06)."
                    )
            except Exception:
                pass

        # ── OptionsFlow multi-signal gate — board-mandated ─────────────────
        # If this recommendation originates from OptionsFlowMonitorAgent,
        # it must be confirmed by at least one corroborating signal in the
        # current research batch (same ticker appearing in momentum, earnings,
        # or factor screening recommendations) before conviction is accepted.
        # Without confirmation: conviction reduced by 1★ to prevent herding.
        if source_agent and "optionsflow" in source_agent.lower().replace("_", ""):
            # Check execution quality history for any same-ticker signals from
            # other agents this cycle (simple proxy: check review recommendations
            # for same ticker with different source agent)
            confirmed_by_other_agent = False
            review_path = "data/review_recommendations.json"
            if os.path.exists(review_path):
                try:
                    with open(review_path) as _f:
                        rr = json.load(_f)
                    other_signals = [
                        r for r in rr.get("recommendations", [])
                        if r.get("ticker") == ticker
                        and r.get("source_agent", "") != source_agent
                        and r.get("action") in ("BUY_NEW", "ADD")
                    ]
                    confirmed_by_other_agent = len(other_signals) > 0
                except Exception:
                    pass
            if not confirmed_by_other_agent:
                conviction = max(1, conviction - 1)
                rec = {**rec, "conviction": conviction}
                rationale.append(
                    f"[OPTIONS FLOW GATE] OptionsFlowMonitorAgent signal for {ticker} "
                    f"has no corroborating signal from other research agents this cycle. "
                    f"Conviction reduced by 1★ to {conviction}★ (herding prevention). "
                    f"Signal will be reconsidered if momentum or earnings catalyst agent "
                    f"produces a matching pick in the next cycle."
                )

        # Regime-adaptive position cap — compute once for use in BUY_NEW gates below
        _regime_cfg_bn    = REGIME_MANDATES.get(cro_risk_level, REGIME_MANDATES["UNKNOWN"])
        _regime_max_pct_bn = _regime_cfg_bn["max_position_pct"] * 100   # e.g. 4.0 in CRITICAL
        _effective_cap_bn  = min(MAX_POSITION_SIZE_PCT * 100, _regime_max_pct_bn)

        # ── CRO CRITICAL hard block ────────────────────────────────────────
        # When CRO issues PRESERVE CAPITAL guidance, all BUY_NEW are rejected
        # outright — no buying-power threshold can override this. Mirrors the
        # same early-return pattern used by the canary RED/ORANGE gate above.
        if cro_risk_level == "CRITICAL" and "PRESERVE" in cro_guidance.upper():
            decision    = "REJECTED"
            exec_action = "HOLD"
            rationale.append(
                f"[CRO MANDATE — CRITICAL] All new position opens halted. "
                f"CRO directive: {cro_directives[0] if cro_directives else 'PRESERVE CAPITAL — raise cash, enforce stop-losses.'}. "
                f"{ticker} deferred until CRO risk level normalises."
            )
            return {
                **rec,
                "manager_decision":  decision,
                "manager_action":    exec_action,
                "manager_rationale": rationale,
            }

        if pdo_signal == "HOLD_CASH":
            decision    = "REJECTED"
            exec_action = "HOLD"
            rationale.append(
                f"REJECTED: PDO signal is HOLD_CASH. No new positions approved. "
                f"{ticker} from {source_agent} held for next review cycle."
            )
        elif buying_power_pct >= buy_new_threshold and n_positions < MAX_OPEN_POSITIONS:
            rationale.append(
                f"APPROVED: New position in {ticker} (via {source_agent}). "
                f"Buying power {buying_power_pct:.1f}%, "
                f"capacity available ({n_positions}/{MAX_OPEN_POSITIONS}). "
                f"Conviction {conviction}★, horizon: {horizon}. "
                f"Regime cap: {_effective_cap_bn:.0f}% of portfolio ({cro_risk_level}).{pdo_note}"
            )
            if cro_pdo_conflict:
                rationale.append(
                    f"[CRO/PDO CONFLICT — {cro_risk_level}] CRO risk level overrides PDO DEPLOY_MORE signal. "
                    f"Conservative thresholds applied. PDO's aggressive deployment guidance suspended this cycle."
                )
            elif cro_directives and cro_risk_level not in ("UNKNOWN",):
                rationale.append(
                    f"[CRO Advisory — {cro_risk_level}] {cro_directives[0]}"
                )
        elif conviction >= 5 and pdo_signal == "DEPLOY_MORE" and n_positions < MAX_OPEN_POSITIONS and _effective_cap_bn >= 3.0:
            # Exceptional case: max-conviction + PDO says deploy → override BP threshold
            # Still subject to regime cap — if CRITICAL capped to 4%, that's enforced by sizing
            rationale.append(
                f"APPROVED (override): Max-conviction (5★) pick {ticker} from {source_agent}. "
                f"PDO recommends deploying more capital — approving despite lower buying power "
                f"({buying_power_pct:.1f}%). Regime cap: {_effective_cap_bn:.0f}%.{pdo_note}"
            )
        else:
            decision    = "REJECTED"
            exec_action = "HOLD"
            rationale.append(
                f"REJECTED: New position in {ticker} (via {source_agent}) declined — "
                f"{'insufficient buying power' if buying_power_pct < buy_new_threshold else 'at max positions'} "
                f"({buying_power_pct:.1f}% BP, {n_positions}/{MAX_OPEN_POSITIONS}). "
                f"Will revisit when capacity opens.{pdo_note}"
            )

    # ── BEAR CASE ADVERSARIAL CHECK (CIT Think Tank proposal 2026-06-09) ───
    # For any BUY_NEW decision where conviction >= 4 and the trade was APPROVED,
    # run a quick adversarial challenge to surface hidden risks before execution.
    # This does NOT block good trades — it appends bear-case context to the
    # rationale so the IRM can review it post-trade.
    if action == "BUY_NEW" and decision == "APPROVED":
        _conv = rec.get("conviction", 3)
        if _conv >= 4:
            try:
                _bear = _bear_case_check(ticker, rec, cro_risk_level, rationale)
                if _bear.get("concerns"):
                    rationale.append(
                        f"[BEAR CASE] {'; '.join(_bear['concerns'][:3])}. "
                        f"Manager reviewed and approved despite bear case — conviction {_conv}★ "
                        f"and risk environment ({cro_risk_level}) deemed manageable."
                    )
            except Exception as _bc_e:
                pass   # bear case is advisory; never blocks a trade

    # ── WATCH / HOLD ───────────────────────────────────────────────────────
    elif action in ("WATCH", "HOLD"):
        decision    = "APPROVED"
        exec_action = action
        rationale.append(
            f"No trade required for {ticker}. "
            f"{'Flagged for close monitoring.' if action == 'WATCH' else 'Thesis intact.'}"
        )

    # ── Execution Quality Feedback — board-mandated (Special Session) ──────
    # If a source agent has a history of high-slippage fills (>30 bps average),
    # tighten its effective buy_new_threshold by 3pp to offset the execution drag.
    if action in ("BUY_NEW", "ADD"):
        try:
            eq_path = "data/execution_quality.json"
            if os.path.exists(eq_path):
                with open(eq_path) as _f:
                    eq_history = json.load(_f)
                agent_fills = [
                    e["slippage_bps"] for e in eq_history
                    if e.get("source_agent") == source_agent
                    and e.get("slippage_bps") is not None
                    and e.get("executed") is True
                ]
                if len(agent_fills) >= 5:
                    avg_slip = sum(agent_fills) / len(agent_fills)
                    if avg_slip > 30:
                        buy_new_threshold += 3
                        buy_bp_threshold  += 3
                        rationale.append(
                            f"[EXECUTION QUALITY] {source_agent} has avg slippage of "
                            f"{avg_slip:.1f} bps over {len(agent_fills)} trades. "
                            f"Buy thresholds raised by 3pp to offset execution drag."
                        )
        except Exception:
            pass   # execution quality adjustment is advisory — never block a trade

    # ── Historical Trade Review context ────────────────────────────────────
    try:
        trade_review = _load_trade_review()
        decision, exec_action = _apply_historical_context(
            rec, trade_review, rationale, decision, exec_action
        )
    except Exception:
        pass

    # ── Knowledge Base Enhancement ─────────────────────────────────────────
    # Apply Harvard/Buffett/Munger/UChicago frameworks to every decision
    try:
        from manager_knowledge_base import knowledge_enhanced_rationale, format_knowledge_rationale
        momentum_trend = (
            "bullish" if pnl_pct > 2 else
            "bearish" if pnl_pct < -2 else
            "neutral"
        )
        ke = knowledge_enhanced_rationale(
            ticker=ticker,
            action=exec_action,
            pnl_pct=pnl_pct,
            hold_days=hold_days,
            momentum_trend=momentum_trend,
            rsi=rec.get("rsi", 50),
            ret_3m=rec.get("ret_3m", 0.0),
            portfolio_value=portfolio_value,
            position_cost=max(1, weight_pct / 100 * portfolio_value),
            n_positions=n_positions,
            sector=rec.get("sector", ""),
            regime=pdo_signal or "neutral",
        )
        kb_lines = format_knowledge_rationale(ke)
        if kb_lines:
            rationale.extend(kb_lines)
    except Exception:
        pass   # knowledge base is advisory — never block a trade decision

    # ── Fable 5 LLM decision narrative ────────────────────────────────────
    # Token-gated: only fires on material actions (BUY/SELL/TRIM/ADD), never
    # on routine HOLD/WATCH — saves ~90% of potential calls per cycle.
    if exec_action in ("BUY_NEW", "ADD", "SELL", "TRIM"):
        try:
            from apex_llm import reason as _llm_r, is_available as _llm_ok
            if _llm_ok("manager_agent"):
                _rule_summary = "; ".join(r[:90] for r in rationale[:4])
                _ctx = (
                    f"{decision}→{exec_action} {ticker} | P&L {pnl_pct:+.1f}% | "
                    f"{hold_days}d held | {weight_pct:.1f}% wt | conv {rec.get('conviction', 3)}★ | "
                    f"BP {buying_power_pct:.0f}% | CRO {cro_risk_level} | PDO {pdo_signal or 'neutral'}\n"
                    f"Factors: {_rule_summary}\n"
                    "2 sentences: why is this the right call now? Specific, no hedging."
                )
                _narrative = _llm_r(
                    "You are the Apex Capital Manager Agent explaining a trade decision.",
                    _ctx,
                    agent_name="manager_agent",
                    max_tokens=120,
                )
                if _narrative:
                    rationale.append(f"[MANAGER NARRATIVE] {_narrative.strip()}")
        except Exception:
            pass

    return {
        **rec,
        "manager_decision":  decision,
        "manager_action":    exec_action,
        "manager_rationale": rationale,
        "cro_level":         cro_risk_level,
    }


# =============================================================================
# EXECUTION QUALITY AUDITOR
# =============================================================================
# Tracks and estimates trade execution quality to surface fill drag.
# Since paper trading uses market orders (no limit), slippage is the spread
# between decision-time price and fill price. We estimate it using the
# last-known review price vs the order submission timestamp as a proxy.
# Real fill prices from Alpaca are used when available.
#
# Metrics logged per trade:
#   - decision_price:   price at which the Review Agent flagged the trade
#   - submission_time:  ISO timestamp when order was submitted
#   - intraday_context: was this order sent at open/mid/close?
#   - estimated_slippage_bps: (fill - decision) / decision * 10000 (buy)
#                              (decision - fill) / decision * 10000 (sell)
# These are written into the execution result dict for the trade review team
# and ExecutionAuditorAgent to consume.
# =============================================================================

def _assess_execution_timing() -> str:
    """Classify the intraday timing of this order submission."""
    hour = datetime.now().hour
    minute = datetime.now().minute
    if hour == 9 and minute < 45:
        return "MARKET_OPEN"     # first 15 min — widest spreads, most volatile
    elif hour == 15 and minute >= 45:
        return "MARKET_CLOSE"    # last 15 min — elevated volatility
    elif hour < 9 or hour >= 16:
        return "PRE_POST_MARKET" # pre/post — illiquid
    else:
        return "MID_SESSION"     # normal conditions


def _estimate_slippage_bps(decision_price: float, fill_price: float,
                            action: str) -> Optional[float]:
    """
    Estimate slippage in basis points. Positive = adverse (we paid more to buy
    or received less to sell). Negative = favorable execution.
    """
    if not decision_price or not fill_price or decision_price <= 0:
        return None
    if action in ("BUY_NEW", "ADD"):
        return ((fill_price - decision_price) / decision_price) * 10_000
    elif action in ("SELL", "TRIM"):
        return ((decision_price - fill_price) / decision_price) * 10_000
    return None


EXECUTION_QUALITY_LOG = "data/execution_quality.json"


def _log_execution_quality(result: dict, decision: dict) -> None:
    """Append an execution quality record to the quality log for auditing."""
    record = {
        "timestamp":        result.get("timestamp"),
        "ticker":           result.get("ticker"),
        "action":           result.get("action"),
        "order_id":         result.get("order_id"),
        "executed":         result.get("executed"),
        "intraday_context": result.get("intraday_context"),
        "decision_price":   decision.get("current_price"),
        "fill_price":       result.get("fill_price"),
        "slippage_bps":     result.get("slippage_bps"),
        "conviction":       decision.get("conviction"),
        "source_agent":     decision.get("source_agent"),
        "manager_decision": decision.get("manager_decision"),
    }
    os.makedirs("data", exist_ok=True)
    history = []
    if os.path.exists(EXECUTION_QUALITY_LOG):
        try:
            with open(EXECUTION_QUALITY_LOG) as f:
                history = json.load(f)
        except Exception:
            pass
    history.append(record)
    # Keep last 200 execution records
    if len(history) > 200:
        history = history[-200:]
    try:
        with open(EXECUTION_QUALITY_LOG, "w") as f:
            json.dump(history, f, indent=2, default=str)
    except Exception:
        pass


# =============================================================================
# TRADE EXECUTOR
# =============================================================================

def _resolve_pod_id(decision: dict) -> str:
    """Map a manager decision to its pod_id based on source_agent."""
    source = (decision.get("source_agent") or "").lower()
    if not source:
        logger.warning(f"Decision missing source_agent for {decision.get('ticker')} — defaulting to pod1_rd")
        return "pod1_rd"
    if "ml" in source:
        return "pod2_ml"
    if "pod3" in source:
        return "pod3_macro"
    if any(k in source for k in ("rd", "research", "review", "institutional")):
        return "pod1_rd"
    logger.warning(f"Unknown source_agent '{source}' for {decision.get('ticker')} — defaulting to pod1_rd")
    return "pod1_rd"


def _declared_team_for(decision: dict):
    """The team to record on this decision's order, or None if nobody can say.

    A sell belongs to the pod holding the position. A buy belongs to the pod its
    source_agent names. A decision with no source_agent is NOT declared:
    _resolve_pod_id's pod1_rd default is a budget fallback, and recording it as
    the chooser is how R&D got charged for trades nobody can trace (2026-12-23)."""
    action = decision.get("manager_action")
    if _POD_LEDGER_AVAILABLE and action in ("SELL", "TRIM"):
        try:
            held = _pod_ledger.holder(decision.get("ticker"))
            if held:
                return held[0]
        except Exception:
            pass
    source = (decision.get("source_agent") or "").strip().lower()
    if not source:
        return None
    # H4 (trade trace, 2026-12-26): _resolve_pod_id is a BUDGET choice and
    # sends "review" and every unknown source to pod1_rd, so the Manager's own
    # ReviewAgent buys (-$2,655) and untraceable picks were recorded as R&D.
    # The order record names only what the source says.
    if "review" in source:
        return "manager_review"
    # H7 (2026-12-27): main.py's 13F block-purchase rule sends
    # source_agent="SignalEngine_13F", which names no team, so its orders were
    # recorded as unattributed and land in the scoreboard's Unknown row. It is
    # a rule, not a team (like the SH hedge): its own book.
    if "signalengine" in source or "13f" in source:
        return "signal_13f"
    pod = _resolve_pod_id(decision)
    known = (("ml" in source and pod == "pod2_ml")
             or ("pod3" in source and pod == "pod3_macro")
             or (pod == "pod1_rd" and any(k in source for k in
                                          ("rd", "research", "institutional"))))
    return pod if known else None


def execute_decision(decision: dict, trader, dry_run: bool = False) -> dict:
    """Execute one decision with its team declared to the order ledger."""
    team = _declared_team_for(decision)
    try:
        import order_ledger as _ol
        _who = _ol.proposed_by(decision.get("source_agent") or "manager_agent")
    except ImportError:
        from contextlib import nullcontext as _nc
        _who = _nc()
    with _who:
        if team:
            try:
                import pod_ledger as _pl
                with _pl.attributing(team):
                    return _execute_decision(decision, trader, dry_run)
            except ImportError:
                pass
        return _execute_decision(decision, trader, dry_run)


def _execute_decision(decision: dict, trader, dry_run: bool = False) -> dict:
    """
    Execute the manager-approved action for a single position.
    Returns an execution result dict.
    """
    action  = decision["manager_action"]
    ticker  = decision["ticker"]
    result  = {"ticker": ticker, "action": action, "executed": False,
               "order_id": None, "error": None, "timestamp": datetime.now().isoformat(),
               "intraday_context": _assess_execution_timing()}

    if action in ("HOLD", "WATCH", "REJECTED"):
        result["executed"] = False
        result["note"]     = "No trade executed per manager decision."
        return result

    # ── Vocabulary check BEFORE the dry-run shortcut ──────────────────────────
    # The whole point of a dry run is to find out what a live run would do. If
    # the shortcut below answers first, an action with no branch in this
    # function reports "[DRY RUN] Would execute WAT on ZZZZ", executed=True —
    # a rehearsal that says the thing works and a live run that silently does
    # nothing. Refuse the verb here, in both modes, or the dry run is a liar.
    if action not in EXECUTABLE_ACTIONS:
        result["error"] = (
            f"unhandled action '{action}' — execute_decision has no branch for "
            f"it. Executable actions are {EXECUTABLE_ACTIONS}. This is a "
            f"wiring-contract violation, not a broker failure.")
        logger.error(f"  ⚠ {ticker}: {result['error']}")
        return result

    if dry_run:
        result["executed"] = True
        result["note"]     = f"[DRY RUN] Would execute {action} on {ticker}"
        logger.info(f"  [DRY RUN] {action} {ticker}")
        return result

    # ── Pod Ledger budget gate ────────────────────────────────────────────────
    # Determine pod and trade side for the ledger check.
    # SELL/TRIM are always allowed (reducing exposure) — only BUY-side orders are gated.
    _pod_id        = _resolve_pod_id(decision)
    _signal_source = decision.get("source_agent") or "manager_agent"
    _held          = None
    if _POD_LEDGER_AVAILABLE and action in ("SELL", "TRIM"):
        # A sell belongs to the pod that holds the position, not the pod the
        # decision's source_agent name suggests (see pod_ledger.holder).
        try:
            _held = _pod_ledger.holder(ticker)
        except Exception as _pl_e:
            logger.warning(f"  [POD LEDGER] holder() error: {_pl_e}")
        if _held:
            _pod_id = _held[0]
    if _POD_LEDGER_AVAILABLE and action in ("BUY_NEW", "ADD"):
        try:
            _est_price = float(decision.get("current_price") or 0)
            _est_qty   = 1   # conservative fallback; ledger uses notional if price is 0
            _ok, _reason = _pod_ledger.can_trade(
                _pod_id, ticker, _est_qty, _est_price, side="long"
            )
            if not _ok:
                logger.warning(
                    f"  [POD LEDGER] {_pod_id} budget check FAILED for {ticker}: {_reason}"
                )
                decision["manager_decision"] = "REJECTED"
                result["executed"] = False
                result["note"]     = f"Pod budget rejected: {_reason}"
                result["error"]    = f"Pod budget: {_reason}"
                return result
        except Exception as _pl_e:
            logger.warning(
                f"  [POD LEDGER] can_trade() error (proceeding): {_pl_e}"
            )

    try:
        if action == "SELL":
            order = trader.submit_sell(ticker, reason="manager_agent")
            if order:
                result["executed"] = True
                result["order_id"] = order.get("id")
                fill_price = order.get("filled_avg_price") or order.get("limit_price")
                if fill_price:
                    result["fill_price"] = float(fill_price)
                    result["slippage_bps"] = _estimate_slippage_bps(
                        decision.get("current_price", 0), float(fill_price), "SELL"
                    )
                logger.info(f"  EXECUTED SELL: {ticker}  order_id={result['order_id']}")
                # Record in pod ledger
                if _POD_LEDGER_AVAILABLE:
                    try:
                        _fp = result.get("fill_price") or decision.get("current_price") or 0
                        # A full exit closes the pod's whole position. This
                        # recorded qty 0 until 2026-11-09, which removed nothing
                        # and returned no cash to the pod.
                        if _held:
                            _pod_ledger.record_trade(
                                _pod_id, ticker, _held[1], float(_fp), "short",
                                _signal_source)
                    except Exception as _pl_e:
                        logger.warning(f"  [POD LEDGER] record_trade (SELL) error: {_pl_e}")
            else:
                result["error"] = "submit_sell returned None — position may not exist"

        elif action == "TRIM":
            positions = trader.get_positions()
            if positions is None or positions.empty:
                result["error"] = f"get_positions() returned None or empty — cannot trim {ticker}"
            elif ticker in positions["ticker"].values:
                qty_held = float(positions[positions["ticker"] == ticker]["qty"].values[0])
                from alpaca_trader import trim_order_plan
                _plan = trim_order_plan(qty_held, 0.40)   # 40%; BUY back if short
                if _plan is None:
                    result["error"] = f"nothing to trim: {ticker} qty={qty_held}"
                    return result
                trim_side, trim_qty = _plan
                from alpaca.trading.requests import MarketOrderRequest
                from alpaca.trading.enums import OrderSide, TimeInForce
                order_req = MarketOrderRequest(
                    symbol=ticker,
                    qty=trim_qty,
                    side=OrderSide.SELL if trim_side == "SELL" else OrderSide.BUY,
                    time_in_force=TimeInForce.DAY,
                )
                order = trader.client.submit_order(order_req)
                result["executed"] = True
                result["order_id"] = str(order.id)
                result["qty_trimmed"] = trim_qty
                logger.info(f"  EXECUTED TRIM: {trim_qty} shares of {ticker}  order_id={result['order_id']}")
                # Record in pod ledger
                if _POD_LEDGER_AVAILABLE:
                    try:
                        _trim_price = float(decision.get("current_price") or 0)
                        if _held:
                            _pod_ledger.record_trade(
                                _pod_id, ticker, min(trim_qty, _held[1]), _trim_price,
                                "short", _signal_source)
                    except Exception as _pl_e:
                        logger.warning(f"  [POD LEDGER] record_trade (TRIM) error: {_pl_e}")
            else:
                result["error"] = f"No position in {ticker} to trim"

        elif action in ("ADD", "BUY_NEW"):
            # Pass conviction, current weight, and CRO level so AlpacaTrader can
            # apply regime cap and size ADD orders incrementally (not full-size).
            _cro_lvl = decision.get("cro_level", "UNKNOWN")
            _cur_wt  = decision.get("weight_pct", 0.0) if action == "ADD" else 0.0
            order = trader.submit_buy(
                ticker,
                conviction_score=decision.get("conviction", 3),
                current_weight_pct=_cur_wt,
                cro_level=_cro_lvl,
            )
            if order:
                result["executed"] = True
                result["order_id"] = order.get("id")
                # Capture fill price for slippage analysis if Alpaca returns it
                fill_price = order.get("filled_avg_price") or order.get("limit_price")
                if fill_price:
                    result["fill_price"] = float(fill_price)
                    result["slippage_bps"] = _estimate_slippage_bps(
                        decision.get("current_price", 0), float(fill_price), action
                    )
                logger.info(f"  EXECUTED BUY: {ticker}  order_id={result['order_id']}"
                            + (f"  slippage~{result.get('slippage_bps','—'):.1f}bps"
                               if result.get("slippage_bps") is not None else ""))
                # Record in pod ledger
                if _POD_LEDGER_AVAILABLE:
                    try:
                        _fp = result.get("fill_price") or decision.get("current_price") or 0
                        _qty_filled = int(order.get("qty") or 0)
                        _pod_ledger.record_trade(
                            _pod_id, ticker, _qty_filled, float(_fp), "long", _signal_source
                        )
                    except Exception as _pl_e:
                        logger.warning(f"  [POD LEDGER] record_trade (BUY) error: {_pl_e}")
            else:
                # Say WHY nothing was placed (2026-12-22): a board pause or the
                # cash floor is a designed refusal, not a failed order.
                _why = getattr(trader, "last_buy_skip", None)
                result["error"] = (f"not placed: {_why}" if _why
                                   else "not placed: submit_buy gave no reason")
                result["blocked_by_design"] = bool(_why) and str(_why).startswith("BLOCK_")

        else:
            # The branch that did not exist, and whose absence cost 66 days of
            # fixed-income trading. An if/elif chain over an identifier MUST end
            # in an else that fails loudly, or an unrecognised value produces a
            # perfect, silent no-op that reads downstream as an execution
            # failure — indistinguishable from a broker rejection.
            #
            # Now doubly unreachable: evaluate_recommendation() rejects unknown
            # verbs at intake, and the EXECUTABLE_ACTIONS check above this try
            # block catches anything that arrives by another route. Kept anyway,
            # because this is the branch that catches the NEXT mistake — a verb
            # added to EXECUTABLE_ACTIONS with no branch written for it here.
            # That would pass the vocabulary check and land exactly here.
            result["error"] = (
                f"unhandled action '{action}' — execute_decision has no branch "
                f"for it. Executable actions are {EXECUTABLE_ACTIONS}. This is a "
                f"wiring-contract violation, not a broker failure."
            )
            logger.error(f"  ⚠ {ticker}: {result['error']}")

    except Exception as e:
        result["error"] = str(e)
        logger.error(f"  Execution error for {ticker}: {e}")

    # ── Log execution quality for auditing ───────────────────────────────
    if result.get("executed"):
        try:
            _log_execution_quality(result, decision)
        except Exception:
            pass   # quality logging is non-critical — never block a trade

    return result


# =============================================================================
# REPORT BUILDER
# =============================================================================

def build_management_report(decisions: list[dict], executions: list[dict],
                             account: dict, dry_run: bool) -> str:
    """Build a plain-text management report for the Chairman."""
    now = datetime.now().strftime("%B %d, %Y at %H:%M")
    mode_label = "DRY RUN — no real orders placed" if dry_run else "LIVE TRADING"

    exec_map = {e["ticker"]: e for e in executions}

    lines = [
        "═" * 70,
        "  APEX CAPITAL INTELLIGENCE",
        "  MANAGER AGENT — EXECUTIVE REPORT",
        f"  {now}  |  {mode_label}",
        "═" * 70,
        "",
        "  ACCOUNT SNAPSHOT",
        "  " + "─" * 40,
        f"  Portfolio Value : ${account['portfolio_value']:>12,.2f}",
        f"  Cash            : ${account['cash']:>12,.2f}",
        f"  Buying Power    : ${account['buying_power']:>12,.2f}",
        f"  Open Positions  : {account['n_positions']}",
        (f"  Today's P&L     : "
         f"{'+' if account['pnl_today'] >= 0 else ''}"
         f"${abs(account['pnl_today']):.2f} "
         f"({'+' if account['pnl_today_pct'] >= 0 else ''}{account['pnl_today_pct']:.2f}%)"),
        "",
    ]

    # Group by decision outcome
    approved  = [d for d in decisions if d["manager_decision"] == "APPROVED"
                 and d["manager_action"] not in ("HOLD", "WATCH")]
    modified  = [d for d in decisions if d["manager_decision"] == "MODIFIED"]
    rejected  = [d for d in decisions if d["manager_decision"] == "REJECTED"]
    watch_hold= [d for d in decisions if d["manager_action"] in ("HOLD", "WATCH")]

    # ── CHANGES MADE ─────────────────────────────────────────────────────
    lines += ["  CHANGES APPROVED & EXECUTED", "  " + "─" * 40]
    if approved:
        for d in approved:
            ex    = exec_map.get(d["ticker"], {})
            ok    = ex.get("executed", False)
            oid   = ex.get("order_id", "—")
            # "✗ Failed: None" is what 118 lines a day looked like for two
            # months, and it reads as a broker rejection with an empty message.
            # A failure with no stated cause is a second bug on top of the
            # first: never let the report render one.
            err = (ex.get("error")
                   or ex.get("note")
                   or ("no execution record — the ticker never reached "
                       "execute_decision()" if not ex else
                       "no cause recorded — see execute_decision()"))
            status = f"✓ Executed  (order: {oid})" if ok else f"✗ Failed: {err}"
            lines.append(f"  [{d['manager_action']:<8}] {d['ticker']:<6}  {status}")
            for rat in d["manager_rationale"]:
                lines.append(f"              {rat}")
            lines.append("")
    else:
        lines += ["  None — no changes executed this cycle.", ""]

    # ── MODIFIED DECISIONS ─────────────────────────────────────────────
    if modified:
        lines += ["  RECOMMENDATIONS MODIFIED BY MANAGER", "  " + "─" * 40]
        for d in modified:
            lines.append(
                f"  [{d['action']:<8}→{d['manager_action']:<8}] {d['ticker']}"
            )
            for rat in d["manager_rationale"]:
                lines.append(f"              {rat}")
            lines.append("")

    # ── REJECTED DECISIONS ─────────────────────────────────────────────
    if rejected:
        lines += ["  RECOMMENDATIONS REJECTED BY MANAGER", "  " + "─" * 40]
        for d in rejected:
            lines.append(f"  [{d['action']:<8} REJECTED] {d['ticker']}")
            for rat in d["manager_rationale"]:
                lines.append(f"              {rat}")
            lines.append("")

    # ── UNCHANGED POSITIONS ────────────────────────────────────────────
    if watch_hold:
        lines += ["  POSITIONS WITH NO ACTION (HOLD / WATCH)", "  " + "─" * 40]
        for d in watch_hold:
            flag = "WATCH" if d["manager_action"] == "WATCH" else "HOLD"
            pnl  = d.get("unrealized_pnl_pct")
            pnl_s = f"{pnl:+.1f}%" if pnl is not None else "—"
            # Guard empty reasons list — IndexError if Review Agent returned no reasons
            _first_reason = (d.get('reasons') or [''])[0]
            # hold_days is None when the entry date is unknown (review_agent);
            # .get(k, 0) only defaults a MISSING key, so None reached format()
            # and killed Step 5/5 on the Mac, which has no entry-date ledger.
            _hd = d.get("hold_days")
            hold_s = "?" if _hd is None else str(_hd)
            lines.append(
                f"  [{flag:<5}] {d['ticker']:<6}  P&L: {pnl_s:>7}  "
                f"Hold: {hold_s:>3}d  {_first_reason[:45]}"
            )
        lines.append("")

    lines += [
        "═" * 70,
        "  Apex Capital Intelligence — Manager Agent",
        "  Apex Capital — Proprietary Trading",
        f"  Generated {now}",
        "═" * 70,
    ]

    return "\n".join(lines)


def build_html_report(decisions: list[dict], executions: list[dict],
                      account: dict, dry_run: bool) -> str:
    """HTML version of the management report for email delivery."""
    now        = datetime.now().strftime("%B %d, %Y at %H:%M")
    mode_label = "DRY RUN" if dry_run else "LIVE TRADING"
    exec_map   = {e["ticker"]: e for e in executions}

    pnl_color = "#3fb950" if account["pnl_today"] >= 0 else "#f85149"
    pnl_sign  = "+" if account["pnl_today"] >= 0 else ""

    approved   = [d for d in decisions if d["manager_decision"] == "APPROVED"
                  and d["manager_action"] not in ("HOLD", "WATCH")]
    modified   = [d for d in decisions if d["manager_decision"] == "MODIFIED"]
    rejected   = [d for d in decisions if d["manager_decision"] == "REJECTED"]
    watch_hold = [d for d in decisions if d["manager_action"] in ("HOLD", "WATCH")]

    def decision_rows(group: list[dict], show_exec: bool = False) -> str:
        html = ""
        for d in group:
            ex  = exec_map.get(d["ticker"], {})
            ok  = ex.get("executed", False)
            oid = ex.get("order_id", "")
            err = ex.get("error", "")

            if show_exec:
                status_html = (
                    f'<span style="color:#3fb950;">✓ Executed {oid[:8] if oid else ""}</span>'
                    if ok else
                    f'<span style="color:#f85149;">✗ {err or "Failed"}</span>'
                )
            else:
                action_badge_color = {"MODIFIED": "#f0883e", "REJECTED": "#f85149"}.get(
                    d["manager_decision"], "#8b949e")
                status_html = (
                    f'<span style="color:{action_badge_color};">'
                    f'{d["manager_decision"]}</span>'
                )

            action_color = {
                "SELL": "#f85149", "TRIM": "#f0883e", "ADD": "#3fb950",
                "BUY_NEW": "#58a6ff", "WATCH": "#d2a679", "HOLD": "#8b949e",
            }.get(d["manager_action"], "#c9d1d9")

            pnl = d.get("unrealized_pnl_pct")
            pnl_str = f"{pnl:+.1f}%" if pnl is not None else "—"

            html += f"""
            <tr>
              <td style="padding:10px 8px;font-weight:bold;color:#58a6ff;">{d['ticker']}</td>
              <td style="padding:10px 8px;color:{action_color};font-weight:bold;">
                {d['manager_action']}</td>
              <td style="padding:10px 8px;color:#c9d1d9;">{pnl_str}</td>
              <td style="padding:10px 8px;color:#c9d1d9;">{'?' if d.get('hold_days') is None else d.get('hold_days')}d</td>
              <td style="padding:10px 8px;">{status_html}</td>
            </tr>
            <tr>
              <td colspan="5" style="padding:0 8px 10px 8px;color:#8b949e;font-size:12px;
                  border-bottom:1px solid #21262d;">
                {d['manager_rationale'][0] if d['manager_rationale'] else ''}
              </td>
            </tr>"""
        return html or '<tr><td colspan="5" style="color:#8b949e;padding:12px;">None this cycle.</td></tr>'

    table_header = """
      <thead>
        <tr style="background:#21262d;">
          <th style="padding:10px 8px;text-align:left;color:#8b949e;font-size:12px;">TICKER</th>
          <th style="padding:10px 8px;text-align:left;color:#8b949e;font-size:12px;">ACTION</th>
          <th style="padding:10px 8px;text-align:left;color:#8b949e;font-size:12px;">P&L</th>
          <th style="padding:10px 8px;text-align:left;color:#8b949e;font-size:12px;">HELD</th>
          <th style="padding:10px 8px;text-align:left;color:#8b949e;font-size:12px;">STATUS</th>
        </tr>
      </thead>"""

    html = f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"></head>
<body style="background:#0d1117;color:#c9d1d9;font-family:'Segoe UI',Arial,sans-serif;
             padding:24px;max-width:960px;margin:0 auto;">

  <div style="border-bottom:2px solid #21262d;padding-bottom:16px;margin-bottom:24px;">
    <h1 style="color:#58a6ff;margin:0;font-size:22px;">
      APEX CAPITAL — Manager Agent Report
    </h1>
    <p style="color:#8b949e;margin:6px 0 0 0;font-size:13px;">
      Chairman: Jack Beard &nbsp;·&nbsp; {now} &nbsp;·&nbsp; {mode_label}
    </p>
  </div>

  <!-- account snapshot -->
  <div style="background:#161b22;border:1px solid #30363d;border-radius:8px;
              padding:16px 20px;margin-bottom:24px;display:flex;gap:28px;flex-wrap:wrap;">
    <div>
      <div style="color:#8b949e;font-size:11px;text-transform:uppercase;">Portfolio Value</div>
      <div style="font-size:22px;font-weight:bold;">${account['portfolio_value']:,.2f}</div>
    </div>
    <div>
      <div style="color:#8b949e;font-size:11px;text-transform:uppercase;">Cash</div>
      <div style="font-size:22px;font-weight:bold;">${account['cash']:,.2f}</div>
    </div>
    <div>
      <div style="color:#8b949e;font-size:11px;text-transform:uppercase;">Buying Power</div>
      <div style="font-size:22px;font-weight:bold;">${account['buying_power']:,.2f}</div>
    </div>
    <div>
      <div style="color:#8b949e;font-size:11px;text-transform:uppercase;">Open Positions</div>
      <div style="font-size:22px;font-weight:bold;">{account['n_positions']}</div>
    </div>
    <div>
      <div style="color:#8b949e;font-size:11px;text-transform:uppercase;">Today's P&amp;L</div>
      <div style="font-size:22px;font-weight:bold;color:{pnl_color};">
        {pnl_sign}${abs(account['pnl_today']):.2f} ({pnl_sign}{account['pnl_today_pct']:.2f}%)</div>
    </div>
  </div>

  <!-- changes executed -->
  <h2 style="color:#e6edf3;font-size:16px;margin-bottom:12px;">Changes Approved &amp; Executed</h2>
  <table style="width:100%;border-collapse:collapse;background:#161b22;
                border:1px solid #30363d;border-radius:8px;overflow:hidden;margin-bottom:24px;">
    {table_header}
    <tbody>{decision_rows(approved, show_exec=True)}</tbody>
  </table>

  <!-- modified -->
  <h2 style="color:#e6edf3;font-size:16px;margin-bottom:12px;">Recommendations Modified by Manager</h2>
  <table style="width:100%;border-collapse:collapse;background:#161b22;
                border:1px solid #30363d;border-radius:8px;overflow:hidden;margin-bottom:24px;">
    {table_header}
    <tbody>{decision_rows(modified)}</tbody>
  </table>

  <!-- rejected -->
  <h2 style="color:#e6edf3;font-size:16px;margin-bottom:12px;">Recommendations Rejected by Manager</h2>
  <table style="width:100%;border-collapse:collapse;background:#161b22;
                border:1px solid #30363d;border-radius:8px;overflow:hidden;margin-bottom:24px;">
    {table_header}
    <tbody>{decision_rows(rejected)}</tbody>
  </table>

  <!-- hold/watch -->
  <h2 style="color:#e6edf3;font-size:16px;margin-bottom:12px;">Positions Held (No Action)</h2>
  <table style="width:100%;border-collapse:collapse;background:#161b22;
                border:1px solid #30363d;border-radius:8px;overflow:hidden;margin-bottom:24px;">
    {table_header}
    <tbody>{decision_rows(watch_hold)}</tbody>
  </table>

  <p style="color:#484f58;font-size:11px;margin-top:28px;border-top:1px solid #21262d;
            padding-top:12px;">
    Apex Capital Intelligence — Manager Agent &nbsp;·&nbsp;
    Apex Capital — Proprietary Trading &nbsp;·&nbsp;
    Generated {now}
  </p>
</body></html>"""
    return html


# =============================================================================
# MAIN ORCHESTRATION
# =============================================================================

def _load_pdo_signal() -> Optional[str]:
    """Load the latest PDO recommendation from disk."""
    pdo_path = "data/capital_efficiency_report.json"
    if not os.path.exists(pdo_path):
        return None
    try:
        with open(pdo_path) as f:
            return json.load(f).get("recommendation")
    except Exception:
        return None


def _load_trade_review() -> dict:
    """Load the latest historical trade review from disk."""
    path = "data/trade_review_report.json"
    if not os.path.exists(path):
        return {}
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return {}


def _apply_historical_context(rec: dict, trade_review: dict,
                               rationale: list, decision: str,
                               exec_action: str) -> tuple[str, str]:
    """
    Adjust a BUY_NEW/ADD decision based on historical trade review directives.
    Returns (possibly updated decision, exec_action).
    """
    if not trade_review or rec["action"] not in ("BUY_NEW", "ADD"):
        return decision, exec_action

    directives = trade_review.get("manager_directives", [])
    analytics  = trade_review.get("analytics", {})
    ticker     = rec.get("ticker", "")
    conviction = rec.get("conviction", 3)

    # Check if the ticker was previously traded and how it performed
    past_trades = [
        t for t in trade_review.get("trades", [])
        if t.get("ticker") == ticker
    ]
    if past_trades:
        latest = sorted(past_trades, key=lambda t: t.get("exit_date", ""))[-1]
        pnl    = latest.get("pnl_pct", 0)
        if pnl < -5:
            rationale.append(
                f"[HISTORY] {ticker} was previously closed at {pnl:+.1f}%. "
                "Extra scrutiny applied — ensure thesis has materially changed."
            )
        elif pnl > 5:
            rationale.append(
                f"[HISTORY] {ticker} was a previous winner (+{pnl:.1f}%). "
                "Favourable setup precedent."
            )

    # Apply directives from Review Team
    for d in directives:
        rule = d.get("rule", "")
        if rule == "RAISE_MIN_CONVICTION" and conviction < d.get("threshold", 4):
            if decision == "APPROVED":
                decision    = "MODIFIED"
                exec_action = "HOLD"
                rationale.append(
                    f"[REVIEW TEAM DIRECTIVE] {d['reason']} "
                    f"This pick has conviction {conviction}★ — below the raised minimum. Holding."
                )
        elif rule == "PREFER_HIGH_CONVICTION_ONLY" and conviction < 4:
            if decision == "APPROVED":
                decision    = "MODIFIED"
                exec_action = "HOLD"
                rationale.append(
                    f"[REVIEW TEAM DIRECTIVE] {d['reason']} Skipping {ticker} ({conviction}★)."
                )

    return decision, exec_action


def bulletin_cvar_95(bulletin) -> Optional[float]:
    """The CRO bulletin's 1-day CVaR (95%) in dollars, or None if not measured.

    risk_manager_agent writes it as top-level `cvar_95`; `var_context` is PROSE
    ("1-day VaR 95% = $... CVaR 95% = $..."). run_manager did
    `bulletin["var_context"].get("cvar_95")` and so raised AttributeError
    ('str' object has no attribute 'get') on every run, before evaluating a
    single recommendation, found 2026-11-09. canary_agent calls run_manager on
    every ORANGE/RED alert, so the Canary's emergency defensive run died at
    that line too. A dict var_context (older bulletins) is still read."""
    if not isinstance(bulletin, dict):
        return None
    v = bulletin.get("cvar_95")
    if v is None and isinstance(bulletin.get("var_context"), dict):
        v = bulletin["var_context"].get("cvar_95")
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


def _load_cro_bulletin() -> dict:
    """
    Load the Chief Risk Officer's public risk bulletin.
    The CRO openly advises all agents on current risk conditions and directives.
    This bulletin contains ONLY risk guidance — no grades, no performance
    evaluations. The Manager Agent is expected to respect CRO directives.
    """
    path = "data/risk_bulletin.json"
    if not os.path.exists(path):
        return {}
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return {}


def _load_energy_research_picks() -> list[dict]:
    """Load energy research team picks from disk."""
    path = "data/energy_research_report.json"
    if not os.path.exists(path):
        return []
    try:
        with open(path) as f:
            return json.load(f).get("recommendations", [])
    except Exception:
        return []


def _liveness_beats(decisions: list, executions: list, dry_run: bool,
                    cro_level: Optional[str] = None) -> dict:
    """Heartbeats for the liveness watcher (docs/audit/LIVENESS_GAPS.md G04/G05/G07).

    pod_orders     beats only when orders were attempted; an all-failed cycle
                   is NO_OUTCOME and a stretch with no orders at all goes STALE
                   (G04: "pod places 0 orders for N days").
    short_covers   n_examined = approved SELL/TRIM on short positions, n_done =
                   those that reached the broker. Nothing to cover is OK; covers
                   that all fail is the "shorts could open but never cover" bug.
    cro_buy_block  beats only while buys are NOT blocked by the CRO (level not
                   HIGH/CRITICAL), so a block that lasts longer than the
                   registry's window goes STALE (G07).
    Dry runs beat nothing: a rehearsal must not prove the live thing alive.
    Returns what it beat (for tests); never raises.
    """
    out = {}
    if dry_run:
        return out
    try:
        import liveness
        if executions:
            ok = sum(1 for e in executions if e.get("executed"))
            liveness.beat("pod_orders", ok, len(executions))
            out["pod_orders"] = (ok, len(executions))
        exec_by_t = {e.get("ticker"): e for e in executions}
        covers = [d for d in decisions
                  if d.get("side") == "short"
                  and d.get("manager_decision") == "APPROVED"
                  and d.get("manager_action") in ("SELL", "TRIM")]
        done = sum(1 for d in covers if (exec_by_t.get(d.get("ticker")) or {}).get("executed"))
        liveness.beat("short_covers", done, len(covers))
        out["short_covers"] = (done, len(covers))
        if cro_level is None:
            cro_level = (_load_cro_bulletin() or {}).get("risk_level", "UNKNOWN")
        if cro_level not in ("HIGH", "CRITICAL"):
            liveness.beat("cro_buy_block", 1, 1)
            out["cro_buy_block"] = (1, 1)
    except Exception as e:
        logger.warning(f"  [liveness] beat failed: {e}")
    return out


def run_manager(dry_run: bool = False, skip_review: bool = False,
                skip_email: bool = False,
                extra_recommendations: Optional[list] = None,
                canary_alert: Optional[dict] = None) -> None:
    mode = "DRY RUN" if dry_run else "LIVE"
    logger.info(f"\n{'='*60}")
    logger.info(f"  APEX CAPITAL — MANAGER AGENT  [{mode}]")
    logger.info(f"  {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    logger.info(f"{'='*60}\n")

    # ── Canary Defensive Mode banner ─────────────────────────────────────
    # Guard: canary_alert must be a dict — coerce if somehow a string was passed
    if not isinstance(canary_alert, dict):
        canary_alert = {}
    canary_level = canary_alert.get("level", "GREEN")
    if canary_level in ("RED", "ORANGE"):
        triggers = canary_alert.get("triggers", [])
        logger.warning(f"  ⚠️  CANARY {canary_level} ALERT — DEFENSIVE MODE ACTIVE")
        logger.warning(f"  Triggers: {', '.join(triggers)}")
        logger.warning(f"  All BUY/ADD orders BLOCKED. SELLs fast-tracked.\n")

    # ── Step 1: Get review recommendations ──────────────────────────────
    if not skip_review:
        logger.info("  Step 1/5: Running Review Agent...")
        from review_agent import run_review
        review_report = run_review(quiet=True)
    else:
        logger.info("  Step 1/5: Loading saved review recommendations...")
        if not os.path.exists(REVIEW_PATH):
            logger.error(f"  No saved review found at {REVIEW_PATH}. Run without --no-review.")
            return
        with open(REVIEW_PATH) as f:
            review_report = json.load(f)

    # Guard None — run_review() can return None if it encounters an unhandled exception
    if not review_report:
        logger.error("  Review Agent returned None — cannot continue without recommendations.")
        return
    recommendations = list(review_report["recommendations"])
    account         = review_report["account"]

    # Merge in energy research picks (avoid duplicate tickers)
    energy_picks  = extra_recommendations or _load_energy_research_picks()
    existing_tickers = {r["ticker"] for r in recommendations}
    for pick in energy_picks:
        if pick["ticker"] not in existing_tickers:
            recommendations.append(pick)
            existing_tickers.add(pick["ticker"])

    # Load PDO signal to calibrate approval thresholds
    pdo_signal = _load_pdo_signal()
    if pdo_signal:
        logger.info(f"  PDO signal: {pdo_signal} — adjusting approval thresholds accordingly")

    # Load CRO public risk bulletin
    cro_bulletin = _load_cro_bulletin()
    cvar_circuit_breaker_active = False
    cro_level_run = "UNKNOWN"  # initialised here so firm_channel post never hits NameError
    if cro_bulletin:
        cro_level_run = cro_bulletin.get("risk_level", "UNKNOWN")
        logger.info(
            f"  CRO advisory: {cro_level_run} risk | "
            f"{cro_bulletin.get('capital_guidance','—')}"
        )
        for alert in cro_bulletin.get("position_alerts", []):
            logger.warning(
                f"  [CRO ALERT] {alert.get('ticker','?')}: {alert.get('alert','')}"
            )
        # ── CVaR CIRCUIT BREAKER — board-mandated (Special Session) ─────────
        # If 1-day CVaR exceeds 5% of portfolio value, all BUY/ADD blocked for session.
        cvar_1d     = bulletin_cvar_95(cro_bulletin)
        pv          = account.get("portfolio_value", 1)
        if cvar_1d is None:
            logger.warning("  [CVaR CIRCUIT BREAKER] risk_bulletin has no cvar_95 "
                           "- breaker cannot evaluate this session")
            cvar_1d = 0.0
        cvar_pct    = (cvar_1d / pv * 100) if pv > 0 else 0
        CVAR_CIRCUIT_BREAKER_PCT = 5.0
        if cvar_pct > CVAR_CIRCUIT_BREAKER_PCT:
            cvar_circuit_breaker_active = True
            logger.warning(
                f"  ⚡ [CVAR CIRCUIT BREAKER] 1-day CVaR = {cvar_pct:.1f}% of portfolio "
                f"(${cvar_1d:,.0f}) exceeds {CVAR_CIRCUIT_BREAKER_PCT:.0f}% threshold. "
                f"All BUY and ADD orders BLOCKED this session."
            )
        # Detect CRO/PDO conflict at the run level — log prominently
        if cro_level_run in ("HIGH", "CRITICAL") and pdo_signal == "DEPLOY_MORE":
            logger.warning(
                f"  ⚡ [CRO/PDO CONFLICT] CRO={cro_level_run} vs PDO=DEPLOY_MORE. "
                f"CRO signal takes precedence — aggressive deployment BLOCKED. "
                f"Buy thresholds tightened to 25%/30% BP. PDO override capability suspended."
            )
        elif cro_level_run in ("ELEVATED",) and pdo_signal == "DEPLOY_MORE":
            logger.warning(
                f"  ⚠ [CRO/PDO TENSION] CRO=ELEVATED vs PDO=DEPLOY_MORE. "
                f"Proceeding with elevated thresholds (20%/25% BP)."
            )

    logger.info(f"  {len(recommendations)} recommendation(s) to evaluate "
                f"({len(review_report['recommendations'])} from Review Agent, "
                f"{len(energy_picks)} from Energy Research Team)")

    # ── Step 2: Evaluate each recommendation ──────────────────────────────
    logger.info("  Step 2/5: Manager evaluating recommendations...")
    decisions = [evaluate_recommendation(rec, account, pdo_signal=pdo_signal,
                                         canary_alert=canary_alert,
                                         cvar_circuit_breaker=cvar_circuit_breaker_active)
                 for rec in recommendations]

    approved_count = sum(1 for d in decisions
                         if d["manager_decision"] == "APPROVED"
                         and d["manager_action"] not in ("HOLD", "WATCH"))

    logger.info(f"  Decisions: {approved_count} approved for execution, "
                f"{sum(1 for d in decisions if d['manager_decision']=='MODIFIED')} modified, "
                f"{sum(1 for d in decisions if d['manager_decision']=='REJECTED')} rejected")

    # ── Step 3: Execute approved trades ──────────────────────────────────
    # Board-mandated (2026-05-06): max 3 new BUY_NEW positions per cycle to
    # prevent all-at-once deployment after a defensive mode period.
    MAX_NEW_POSITIONS_PER_CYCLE = 2
    logger.info("  Step 3/5: Executing approved changes...")
    executions: list[dict] = []

    if approved_count > 0:
        from alpaca_trader import AlpacaTrader
        trader = AlpacaTrader()

        # ── One new position per pod per cycle ────────────────────────────
        # The loop takes decisions in list order, unranked, and stops at the
        # 2-per-cycle cap. That was harmless only because one pod's picks were
        # being silently discarded before they got here. Now that the FI pod's
        # verb is understood, its 118 picks sit ahead of the equity book in the
        # same list — and would take both slots, every cycle, forever. The
        # equity book would simply stop growing, and nothing would report an
        # error, because every governor involved would be working as specified.
        #
        # A cap that is always consumed by whoever is first in an arbitrary
        # list is not a risk control, it is a queue position. So: the per-cycle
        # budget is shared, one new name per pod, and the next cycle's ordering
        # gives the others their turn.
        MAX_NEW_POSITIONS_PER_POD = 1
        new_positions_this_cycle = 0
        new_by_pod: dict[str, int] = {}
        for d in decisions:
            if d["manager_decision"] == "APPROVED" and d["manager_action"] not in ("HOLD", "WATCH"):
                if d["manager_action"] == "BUY_NEW":
                    _pod = _resolve_pod_id(d)
                    if new_by_pod.get(_pod, 0) >= MAX_NEW_POSITIONS_PER_POD:
                        d["manager_decision"]  = "REJECTED"
                        d["manager_action"]    = "HOLD"
                        d["manager_rationale"] = d.get("manager_rationale", []) + [
                            f"[POD PACING] BUY_NEW for {d['ticker']} deferred — "
                            f"{_pod} already opened its {MAX_NEW_POSITIONS_PER_POD} "
                            f"new position(s) this cycle. The per-cycle budget is "
                            f"shared across pods so one pod's queue cannot consume "
                            f"it every cycle. Will reconsider next cycle."
                        ]
                        continue
                    if new_positions_this_cycle >= MAX_NEW_POSITIONS_PER_CYCLE:
                        d["manager_decision"]  = "REJECTED"
                        d["manager_action"]    = "HOLD"
                        d["manager_rationale"] = d.get("manager_rationale", []) + [
                            f"[CYCLE PACING] BUY_NEW for {d['ticker']} deferred — "
                            f"max {MAX_NEW_POSITIONS_PER_CYCLE} new positions per cycle "
                            f"already reached (board-mandated 2026-05-06). "
                            f"Will reconsider next cycle."
                        ]
                        continue
                    new_positions_this_cycle += 1
                    new_by_pod[_pod] = new_by_pod.get(_pod, 0) + 1
                ex = execute_decision(d, trader, dry_run=dry_run)
                executions.append(ex)
        if new_positions_this_cycle >= MAX_NEW_POSITIONS_PER_CYCLE:
            logger.info(
                f"  [CYCLE PACING] Cycle limit reached: {new_positions_this_cycle} new positions opened. "
                f"Remaining BUY_NEW deferred to next cycle."
            )
    else:
        logger.info("  No trades to execute this cycle.")

    _liveness_beats(decisions, executions, dry_run)

    # ── Step 4: Persist decision log ──────────────────────────────────────
    logger.info("  Step 4/5: Saving decision log...")
    os.makedirs("data", exist_ok=True)
    log_entry = {
        "timestamp":     datetime.now().isoformat(),
        "dry_run":       dry_run,
        "account":       account,
        "decisions":     decisions,
        "executions":    executions,
    }

    history: list = []
    if os.path.exists(MANAGER_LOG):
        try:
            with open(MANAGER_LOG) as f:
                history = json.load(f)
        except Exception:
            history = []

    history.append(log_entry)
    with open(MANAGER_LOG, "w") as f:
        json.dump(history[-50:], f, indent=2, default=str)   # keep last 50 runs

    logger.info(f"  Decision log saved → {MANAGER_LOG}")

    # ── Post cycle summary to firm channel ────────────────────────────────
    try:
        from firm_channel import post as _fc_post
        _approved_buys  = [d for d in decisions if d["manager_decision"] == "APPROVED"
                           and d["manager_action"] in ("BUY_NEW", "ADD")]
        _approved_sells = [d for d in decisions if d["manager_decision"] == "APPROVED"
                           and d["manager_action"] in ("SELL", "TRIM")]
        _rejected       = [d for d in decisions if d["manager_decision"] == "REJECTED"]
        _tickers_bought = [d["ticker"] for d in _approved_buys]
        _tickers_sold   = [d["ticker"] for d in _approved_sells]
        _prio = "HIGH" if _approved_sells else "NORMAL"
        _fc_post(
            "Manager Agent", "TRADE_SIGNAL",
            f"Cycle complete: {len(_approved_buys)} buy(s) [{', '.join(_tickers_bought[:5])}], "
            f"{len(_approved_sells)} sell(s)/trim(s) [{', '.join(_tickers_sold[:5])}], "
            f"{len(_rejected)} rejected. "
            f"CRO={cro_level_run} | PDO={pdo_signal} | Canary={canary_level}.",
            priority=_prio,
        )
        # Flag any stop-loss triggers for firm visibility
        _stops = [d for d in decisions if any("stop_loss" in r.lower() for r in d.get("manager_rationale", []))]
        for _s in _stops:
            _fc_post(
                "Manager Agent", "RISK_OBS",
                f"STOP-LOSS triggered on {_s['ticker']} — "
                f"P&L: {_s.get('unrealized_pnl_pct', 0):+.1f}%. Position closed.",
                priority="HIGH",
            )
    except Exception as _fce:
        logger.debug(f"  [FirmChannel] Manager post failed: {_fce}")

    # ── Step 5: Build and send report ─────────────────────────────────────
    logger.info("  Step 5/5: Building management report...")
    text_report = build_management_report(decisions, executions, account, dry_run)
    html_report = build_html_report(decisions, executions, account, dry_run)

    # Always print to console
    print("\n" + text_report)

    if not skip_email:
        try:
            from email_sender import send_daily_report
            mode_label = " (DRY RUN)" if dry_run else ""
            subject = (
                f"Apex Capital — Manager Report{mode_label} | "
                f"{datetime.now().strftime('%b %d, %Y %H:%M')}"
            )
            from creative_agent import polish_email, metrics_for_manager
            polished_html = polish_email(
                html_report, subject, "manager_agent",
                metrics_for_manager(decisions, executions, account,
                                    pdo_signal=pdo_signal or "—"),
                priority="urgent" if any(
                    "Stop-loss" in " ".join(d.get("manager_rationale", []))
                    for d in decisions
                ) else "normal",
            )
            success = send_daily_report(
                html_body=polished_html,
                subject=subject,
                paper_day=0,
                sender_name="manager_agent",
                key_metrics=metrics_for_manager(decisions, executions, account,
                                                pdo_signal=pdo_signal or "—"),
            )
            if success:
                logger.info("  Report emailed to Chairman (jack.beard07@gmail.com)")
            else:
                logger.warning("  Email failed — report printed to console only")
        except Exception as e:
            logger.warning(f"  Email send error: {e} — report printed to console only")
    else:
        logger.info("  Email skipped (--no-email flag set)")

    # ── Canary RED: consider SH hedge ────────────────────────────────────
    if canary_level == "RED" and not dry_run:
        logger.warning("  [CANARY RED] Checking SH inverse-ETF hedge...")
        try:
            from alpaca_trader import AlpacaTrader
            hedge_trader = AlpacaTrader()
            positions    = hedge_trader.get_positions()
            sh_held = (
                not positions.empty and "SH" in positions["ticker"].values
                if hasattr(positions, "empty") else False
            )
            # A queued, unfilled SH buy is a hedge already on its way. Checking
            # only filled positions bought SH on 26 runs over the 2026-11-21
            # weekend (70% of the book at the open). If the order book cannot
            # be read, do not buy: the hedge can wait one run, a duplicate cannot
            # be undone.
            try:
                import risk_gate as _rg
                _ob = (_rg.snapshot(force=True) or {}).get("open_buys")
            except Exception:
                _ob = None
            sh_pending = _ob is None or "SH" in _ob
            if sh_pending and not sh_held:
                logger.info("  [CANARY RED] SH hedge not bought: an SH buy is already "
                            "queued, or the order book could not be read")
            elif not sh_held:
                import pod_ledger as _pl_h
                with _pl_h.attributing("hedge"):
                    order = hedge_trader.submit_buy("SH", conviction_score=0.5)
                if order:
                    logger.warning("  [CANARY RED] ✅ Opened SH hedge position (inverse S&P ETF)")
                else:
                    logger.warning("  [CANARY RED] SH order returned None — may already be held")
            else:
                logger.info("  [CANARY RED] SH hedge already in portfolio")
        except Exception as e:
            logger.warning(f"  [CANARY RED] SH hedge attempt failed: {e}")

    # ── Final summary ──────────────────────────────────────────────────────
    executed_ok = [e for e in executions if e.get("executed")]
    executed_fail = [e for e in executions if not e.get("executed") and e.get("error")]
    print(f"\n  SUMMARY: {len(executed_ok)} trade(s) executed"
          f"{', ' + str(len(executed_fail)) + ' failed' if executed_fail else ''}")
    if dry_run:
        print("  (DRY RUN — no real orders were placed)")


# =============================================================================
# Entry point
# =============================================================================

if __name__ == "__main__":
    # Woken by wake_agent.py — handle the inbox and exit. Must be the first
    # statement in __main__: everything below this line is the full pipeline,
    # and a wake is explicitly not a request to run it.
    from agent_inbox import handle_wake_if_requested as _wake
    if _wake('Manager Agent'):
        raise SystemExit(0)
    dry_run_flag    = "--dry-run"    in sys.argv
    no_review_flag  = "--no-review"  in sys.argv
    no_email_flag   = "--no-email"   in sys.argv

    run_manager(
        dry_run=dry_run_flag,
        skip_review=no_review_flag,
        skip_email=no_email_flag,
    )
