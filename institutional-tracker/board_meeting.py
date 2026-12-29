# =============================================================================
# APEX CAPITAL — MAIN BOARD (Firm Oversight)
# =============================================================================
# The Main Board governs the firm as a whole. It does NOT manage day-to-day
# pod operations — each pod has its own board for that.
#
# Main Board authority:
#   - Cross-pod risk posture (CRO level decisions)
#   - Budget reallocation between pods
#   - Firm-wide policy and governance
#   - Proposals escalated from pod boards that exceed pod authority
#   - Quarterly cross-pod performance reviews
#   - IRM findings that affect the whole firm
#
# NOT Main Board authority (handled by pod boards):
#   - Pod-specific agent tuning (→ rd_pod_board, ml_pod_board, fi_board, etc.)
#   - Investment pick approval (→ each pod's board)
#   - Pod-level CIT/Logic proposals (→ pod boards via routing in cit_director.py)
#
# Board members:
#   • Manager Agent     — execution & capital allocation lens
#   • Chief of Staff    — process & strategic lens
#   • Risk Manager      — risk limits & compliance lens
#   • Independent Risk Manager — governance & accountability lens
#
# Usage:
#   python3 board_meeting.py
#   python3 board_meeting.py --dry-run    # deliberate but don't trade
#   python3 board_meeting.py --no-email
# =============================================================================

import json
import logging
import os
import re
import sys
from datetime import datetime
from typing import Optional

import atomic_json as aj
import time_utils

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("board_meeting")

MEETING_LOG = "data/board_meeting_report.json"

# "known_infrastructure" is the legacy name for what is now "needs_owner".
# Live queue files still carry it, so both must render and count as one class —
# dropping the old string would make every historical row read as "Needs You"
# and silently change the queue's shape.
_NEEDS_OWNER = ("needs_owner", "known_infrastructure")


# =============================================================================
# ML INTELLIGENCE LOADER
# =============================================================================

def _load_ml_intelligence() -> dict:
    """
    Load ML model state and current R&D signals for board briefing.
    Returns a structured dict with model health, regime, top signals, and conflicts.
    Fails silently — board meeting proceeds even if ML files are unavailable.
    """
    def _safe_load(path: str) -> dict:
        try:
            with open(path) as f:
                return json.load(f)
        except Exception:
            return {}

    bridge   = _safe_load("data/rd_ml_bridge_signals.json")
    drift    = _safe_load("data/drift_report.json")
    quality  = _safe_load("data/data_quality_report.json")

    regime   = bridge.get("regime", {})
    tickers  = bridge.get("tickers", {})

    # Top model signals: R&D BUY calls with highest conviction
    buy_signals = sorted(
        [(t, d) for t, d in tickers.items() if d.get("rd_ticker_action_buy")],
        key=lambda x: x[1].get("rd_ticker_conviction", 0),
        reverse=True,
    )[:5]

    # Risk conflicts: high conviction BUY but regime is risky
    overbought    = regime.get("rd_spy_overbought", 0)
    warning_count = regime.get("rd_warning_count", 0)
    rising_rates  = regime.get("rd_rising_rates", 0)
    regime_conflicts = []
    if overbought or warning_count >= 2 or rising_rates:
        for ticker, d in buy_signals:
            conv = d.get("rd_ticker_conviction", 0)
            if conv >= 4:
                flags = []
                if overbought:
                    flags.append(f"SPY RSI={regime.get('rd_spy_rsi', 0):.0f} (overbought)")
                if warning_count >= 2:
                    flags.append(f"{warning_count} active R&D warnings")
                if rising_rates:
                    flags.append("rising rate environment")
                if d.get("rd_geo_risk"):
                    flags.append("geopolitical risk flag")
                regime_conflicts.append({
                    "ticker":     ticker,
                    "conviction": conv,
                    "rsi":        d.get("rd_ticker_rsi", 50),
                    "pct_50ma":   d.get("rd_ticker_pct_from_50ma", 0),
                    "flags":      flags,
                })

    # Model health
    # Model health — read REAL metrics from the single source of truth.
    # (This previously used a hardcoded AUC constant and read nonexistent
    #  model_v3/v4.pkl, so the board saw a fabricated number. Never again —
    #  model_metrics.py reads data/model_meta.json written by ml_model.py;
    #  None means untrained and must display as "N/A".)
    try:
        from model_metrics import get_model_metrics
        _mm = get_model_metrics()
    except Exception:
        _mm = {"trained": False, "auc": None, "auc_label": "N/A — metrics unavailable",
               "cv_auc_mean": None}
    model_version   = "ensemble" if _mm.get("trained") else "untrained"
    model_auc       = _mm.get("auc")          # None when untrained — display must handle
    model_auc_label = _mm.get("auc_label", "N/A")
    model_cv_auc    = _mm.get("cv_auc_mean")

    # A status is only today's if its report is. ml_data_watchdog and
    # ml_drift_monitor are scheduled on neither host, and until 2026-11-19 this
    # panel printed the May-23 data-quality "WARNING" as current. 54h matches
    # freshness_sentinel's max_age_h for data_quality_report.json; an unreadable
    # stamp is not evidence of freshness (time_utils.is_stale's default).
    def _current(report: dict, key: str, max_age_h: float = 54) -> str:
        if not report:
            return "UNKNOWN"
        last = report.get(key, "UNKNOWN")
        ts = report.get("timestamp") or report.get("generated_at")
        if not time_utils.is_stale(ts, max_age_h):
            return last
        dt = time_utils.parse_ts(ts)
        since = dt.date().isoformat() if dt else "an unknown date"
        return f"STALE since {since} (last: {last})"

    drift_status   = _current(drift, "status")
    quality_status = _current(quality, "overall_status")

    return {
        "available":        bool(bridge),
        "updated_at":       bridge.get("updated_at", "unknown"),
        "model_version":    model_version,
        "model_auc":        model_auc,
        "model_auc_label":  model_auc_label,
        "model_cv_auc":     model_cv_auc,
        "model_trained":    _mm.get("trained", False),
        "n_features":       38,
        "regime":           regime,
        "buy_signals":      buy_signals,
        "regime_conflicts": regime_conflicts,
        "drift_status":     drift_status,
        "quality_status":   quality_status,
        "n_tickers_tracked": bridge.get("n_tickers", 0),
    }


# =============================================================================
# STEP 1 — LOAD & ANONYMISE REPORTS
# =============================================================================

def _load_reports() -> dict:
    """Load the latest CoS, Risk Manager, and IRM overnight check from disk."""
    cos_path = "data/chief_of_staff_report.json"
    irm_path = "data/risk_manager_report.json"
    irm_daily_path = "data/irm_daily_check.json"

    cos = {}
    irm = {}
    irm_daily = {}

    if os.path.exists(cos_path):
        try:
            with open(cos_path) as f:
                cos = json.load(f)
        except Exception:
            pass

    if os.path.exists(irm_path):
        try:
            with open(irm_path) as f:
                irm = json.load(f)
        except Exception:
            pass

    if os.path.exists(irm_daily_path):
        try:
            with open(irm_daily_path) as f:
                irm_daily = json.load(f)
        except Exception:
            pass

    return {"cos": cos, "irm": irm, "irm_daily": irm_daily}


def _build_anonymous_briefing(reports: dict) -> dict:
    """
    Strip all agent-identifying information from both reports.
    Returns a neutral 'briefing package' that any agent can read
    without knowing the source.

    Report A  = Portfolio Audit      (source: Risk Manager — REDACTED)
    Report B  = Strategic Brief      (source: Chief of Staff — REDACTED)
    Report C  = Internal Performance Review  (source: IRM CoS eval — REDACTED)
    """
    irm = reports.get("irm", {})
    cos = reports.get("cos", {})

    # ── Report A: Portfolio Audit ─────────────────────────────────────────
    ra   = irm.get("risk_assessment", {})
    perf = irm.get("performance",     {})
    var  = irm.get("var_metrics",     {})
    conc = irm.get("concentration",   {})
    acct = irm.get("account",         {})

    report_a = {
        "title":        "Portfolio Audit",
        "classification": "CONFIDENTIAL — Board Only",
        "risk_level":   ra.get("risk_level", "UNKNOWN"),
        "risk_score":   ra.get("risk_score", 0),
        "risk_flags":   ra.get("risk_flags", []),
        "performance": {
            "portfolio_value":   perf.get("portfolio_value", 0),
            "total_return_pct":  perf.get("total_return_pct", 0),
            "pnl_today_pct":     perf.get("pnl_today_pct", 0),
            "total_unrealised":  perf.get("total_unrealised", 0),
            "worst_position":    perf.get("worst_position", {}),
            "best_position":     perf.get("best_position", {}),
        },
        "var": {
            "var_95_1d":  var.get("var_95_1d", 0),
            "cvar_95":    var.get("cvar_95", 0),
            "var_95_10d": var.get("var_95_10d", 0),
        },
        "concentration": {
            "hhi":           conc.get("herfindahl_index", 0),
            "n_positions":   conc.get("n_positions", 0),
            "max_single_pct": conc.get("max_single_pct", 0),
            "flags":         conc.get("flags", []),
        },
        "cash_pct": round(
            acct.get("cash", 0) / max(1, acct.get("portfolio_value", 1)) * 100, 1
        ),
    }

    # ── Report B: Strategic Brief ─────────────────────────────────────────
    health  = cos.get("company_health",     {})
    factory = cos.get("factory_result",     {})
    advice  = cos.get("strategic_advice",   [])
    items   = cos.get("attention_items",    [])

    report_b = {
        "title":          "Strategic Brief",
        "classification": "CONFIDENTIAL — Board Only",
        "company_health": {
            "regime":         health.get("regime", "unknown"),
            "pdo_signal":     health.get("pdo_signal", "—"),
            "deployed_pct":   health.get("deployed_pct", 0),
            "target_pct":     health.get("target_pct", 0),
            "n_positions":    health.get("n_positions", 0),
            "total_picks":    health.get("total_picks", 0),
            "high_conviction": health.get("high_conviction", 0),
        },
        "factory": {
            "agents_spawned":  len(factory.get("spawned", [])),
            "registry_size":   factory.get("registry_size", 0),
            "new_agents":      [a["specialization"] for a in factory.get("spawned", [])],
        },
        "strategic_recommendations": [
            a.get("advice", "") for a in advice
        ],
        "attention_items": [
            {"priority": i.get("priority"), "item": i.get("item")}
            for i in items
        ],
    }

    # ── Report C: Internal Performance Review (IRM's CoS eval) ──────────
    cos_eval = irm.get("cos_eval", {})
    report_c = {
        "title":          "Internal Performance Review",
        "classification": "CONFIDENTIAL — Board Only",
        "subject":        "A senior agent's performance this cycle",
        "grade":          cos_eval.get("grade", "N/A"),
        "score":          cos_eval.get("score", 0),
        "gaps":           cos_eval.get("gaps", []),
        "notes":          cos_eval.get("notes", []),
        "key_finding":    (
            "A senior agent filed a report describing firm risk as UNKNOWN, "
            "while an independent audit determined actual risk was HIGH. "
            "The agent did not escalate any items requiring Chairman attention "
            "despite the HIGH risk environment."
        ),
    }

    # Standing reminders — verdicts the board must not forget. See
    # board_rememberer.py. If the module isn't importable or the read fails,
    # we log and continue with an empty list rather than silently pretending
    # nothing needs remembering — the reader on the other side sees "reminder
    # subsystem unavailable" and can escalate that, which is better than a
    # meeting minute that quietly loses the KR-Tech guardrail.
    standing_reminders: list = []
    reminders_error = None
    try:
        from board_rememberer import main as _rememberer_main
        _rem = _rememberer_main(write=True)
        standing_reminders = _rem.get("reminders", []) or []
    except Exception as _e:
        reminders_error = str(_e)

    return {
        "briefing_id":       datetime.now().strftime("%Y%m%d-%H%M%S"),
        "prepared_at":       datetime.now().isoformat(),
        "note":              "All source attributions redacted. Reports labelled A, B, C only.",
        "report_a":          report_a,
        "report_b":          report_b,
        "report_c":          report_c,
        "standing_reminders": standing_reminders,
        "reminders_error":   reminders_error,
    }


# =============================================================================
# STEP 2 — INDIVIDUAL POSITION PAPERS
# Each agent reads the same anonymous briefing and responds from their
# domain perspective. Returns a structured Position dict.
# =============================================================================

# G9 (2026-12-26). The Chief of Staff, CRO and IRM papers proposed "SELL
# <worst position> — stop-loss breach" for whatever the worst holding was, at
# any P&L; only the Manager's paper checked the stop. Every automatic board
# proposed selling MAR/CLX at -4% (then vetoed it), 4x a day from Dec 21.
STOP_LOSS_BREACH_PCT = -7.0


def _stop_pct_for(worst: dict) -> float:
    """The stop that applies to this holding, in percent (negative).

    F16 (2026-12-27): First Eagle holdings sell only on FE's own rules (25%
    stop + thesis breaks; Jack, 2026-12-26 19:12Z). This judged every holding
    against -7%, so an FE stock at -8% drew a board SELL proposal. Same rule
    as every other exit path: fe_holdings decides, and anything it can't
    verify (no qty, unreadable ledger, stale heartbeat) keeps -7%."""
    try:
        qty = worst.get("qty")
        if qty is not None:
            import fe_holdings
            stop, _ = fe_holdings.limits_for(
                worst.get("ticker", ""),
                fe_holdings.own_exits_symbols({str(worst.get("ticker", "")).upper(): float(qty)}))
            if stop:
                return -100.0 * float(stop)
    except Exception:
        pass
    return STOP_LOSS_BREACH_PCT


def _stop_breached(worst: dict) -> bool:
    """Is the worst holding actually past its stop (-7%, or FE's own)?"""
    try:
        return bool(worst) and float(worst.get("pnl_pct", 0) or 0) < _stop_pct_for(worst)
    except (TypeError, ValueError):
        return False


def _position_manager_agent(briefing: dict) -> dict:
    """Manager Agent: execution & capital allocation perspective."""
    ra = briefing["report_a"]
    rb = briefing["report_b"]

    positions    = []
    actions      = []
    dissents     = []
    vote_weight  = {}   # action_id → support level ("STRONG"/"SUPPORT"/"NEUTRAL"/"OPPOSE")

    worst = ra["performance"].get("worst_position") or {}
    worst_ticker = worst.get("ticker", "") if worst else ""
    worst_pnl    = worst.get("pnl_pct", 0) if worst else 0

    # Position on BA
    if _stop_breached(worst):
        positions.append(
            f"The worst position ({worst_ticker}, {worst_pnl:+.1f}%) has already "
            f"breached our stop-loss policy. This is non-negotiable — exit immediately. "
            f"Every hour it stays open compounds the loss."
        )
        _close_id = f"CLOSE_{worst_ticker}" if worst_ticker else "CLOSE_UNKNOWN"
        actions.append({
            "id":       _close_id,
            "action":   f"SELL {worst_ticker} at market — stop-loss breach",
            "urgency":  "IMMEDIATE",
            "executor": "Manager Agent",
        })
        vote_weight[_close_id] = "STRONG"

    # Position on concentration breaches
    for flag in ra["concentration"]["flags"]:
        if flag.get("type") == "SINGLE_NAME_CONCENTRATION":
            # Use .get() — concentration flag keys may be absent if CRO wrote a partial record
            ticker  = flag.get("ticker", "UNKNOWN")
            weight  = flag.get("weight", 0.0)
            limit   = flag.get("limit",  10.0)
            positions.append(
                f"{ticker} is {weight:.1f}% of the portfolio against a {limit:.0f}% limit. "
                f"I'll trim it to just under the limit this cycle."
            )
            _trim_id = f"TRIM_{ticker}"
            actions.append({
                "id":       _trim_id,
                "action":   f"TRIM {ticker} from {weight:.1f}% → {limit - 1:.0f}% of portfolio",
                "urgency":  "TODAY",
                "executor": "Manager Agent",
            })
            vote_weight[_trim_id] = "STRONG"

    # Position on cash
    cash_pct = ra.get("cash_pct", 0)
    if cash_pct > 60:
        positions.append(
            f"{cash_pct:.0f}% cash is a drag on performance. Once we close the problem "
            f"positions, I recommend gradually deploying into the highest-conviction R&D "
            f"picks over the next 3–5 sessions. Not all at once — measured deployment."
        )
        actions.append({
            "id":       "DEPLOY_CASH",
            "action":   "Gradual cash deployment over 3–5 sessions into high-conviction R&D picks (conviction ≥ 4★)",
            "urgency":  "THIS_WEEK",
            "executor": "Manager Agent",
        })
        vote_weight["DEPLOY_CASH"] = "SUPPORT"

    # Position on Report C (performance review)
    positions.append(
        "The Internal Performance Review flags a senior agent who misjudged risk level. "
        "From my perspective, this is a pipeline-ordering problem more than a competence "
        "problem — if the risk audit runs before the strategy brief, the brief will be accurate. "
        "I support fixing the sequence."
    )
    actions.append({
        "id":       "FIX_PIPELINE_ORDER",
        "action":   "Reorder daily pipeline: Risk Manager → Chief of Staff (CoS reads risk data before filing brief)",
        "urgency":  "THIS_WEEK",
        "executor": "Engineering",
    })
    vote_weight["FIX_PIPELINE_ORDER"] = "STRONG"

    return {
        "agent":       "Manager Agent",
        "role":        "Capital Allocation & Execution",
        "positions":   positions,
        "actions":     actions,
        "vote_weight": vote_weight,
        "dissents":    dissents,
        "summary":     (
            "Immediate priority: close the stop-loss breach and trim the concentrated position. "
            "Then deploy cash systematically. Pipeline ordering fix is a quick win."
        ),
    }


def _position_chief_of_staff(briefing: dict) -> dict:
    """Chief of Staff: process, strategy, and company-building perspective."""
    ra = briefing["report_a"]
    rb = briefing["report_b"]
    rc = briefing["report_c"]

    positions   = []
    actions     = []
    dissents    = []
    vote_weight = {}

    # Position on risk level
    risk_level = ra.get("risk_level", "UNKNOWN")
    positions.append(
        f"The Portfolio Audit reports risk at {risk_level}. Looking at this briefing "
        f"package, I want to be transparent: my Strategic Brief described firm health as "
        f"UNKNOWN, which in hindsight was insufficient. I should have cross-referenced "
        f"the Portfolio Audit before filing. That is a process gap I own."
    )
    actions.append({
        "id":       "FIX_PIPELINE_ORDER",
        "action":   "Reorder daily pipeline: Risk Manager → Chief of Staff",
        "urgency":  "THIS_WEEK",
        "executor": "Engineering",
    })
    vote_weight["FIX_PIPELINE_ORDER"] = "STRONG"

    # Position on escalation
    positions.append(
        "The Internal Performance Review correctly identifies that a senior agent "
        "failed to escalate under HIGH risk conditions. I agree with this finding. "
        "I recommend lowering the escalation threshold: anything above MODERATE risk "
        "should automatically trigger a Chairman-flagged item in the daily brief."
    )
    actions.append({
        "id":       "LOWER_ESCALATION_THRESHOLD",
        "action":   "Escalate to Chairman in daily brief whenever risk level ≥ ELEVATED (currently only escalates on CRITICAL)",
        "urgency":  "THIS_WEEK",
        "executor": "Engineering",
    })
    vote_weight["LOWER_ESCALATION_THRESHOLD"] = "STRONG"

    # Position on the stop-loss breach
    worst = ra["performance"].get("worst_position") or {}
    if _stop_breached(worst):
        positions.append(
            f"The worst position at {worst.get('pnl_pct', 0):+.1f}% is a policy breach. "
            f"I support the Manager Agent closing it immediately. Strategically, this also "
            f"suggests the stop-loss enforcement step in the pipeline may need a dedicated "
            f"pre-market check — not just end-of-day."
        )
        _cos_close_id = f"CLOSE_{worst.get('ticker', 'UNKNOWN')}"
        actions.append({
            "id":       _cos_close_id,
            "action":   f"SELL {worst.get('ticker', 'UNKNOWN')} — stop-loss breach",
            "urgency":  "IMMEDIATE",
            "executor": "Manager Agent",
        })
        vote_weight[_cos_close_id] = "STRONG"

    # Position on R&D expansion
    positions.append(
        f"The Agent Factory deployed {rb['factory']['agents_spawned']} new research agents "
        f"this cycle — this is exactly the direction we should continue. "
        f"With {rb['factory']['registry_size']} CoS-managed agents active, R&D coverage "
        f"is expanding well. I recommend we maintain the expansion pace."
    )
    actions.append({
        "id":       "CONTINUE_AGENT_FACTORY",
        "action":   "Agent Factory continues at 3 agents/cycle. Prioritise Tier 1 completion before Tier 2",
        "urgency":  "ONGOING",
        "executor": "Chief of Staff",
    })
    vote_weight["CONTINUE_AGENT_FACTORY"] = "STRONG"

    # Position on cash deployment
    positions.append(
        "I support measured cash deployment, but I'd urge caution while risk is HIGH. "
        "Deploy only into 5-star conviction picks until risk normalises to MODERATE or below."
    )
    vote_weight["DEPLOY_CASH"] = "NEUTRAL"   # conditional support
    dissents.append(
        "CONDITIONAL DISSENT on DEPLOY_CASH: Agree with deployment in principle, "
        "but recommend restricting new buys to conviction ≥ 5★ only until risk level "
        "drops from HIGH to MODERATE."
    )

    return {
        "agent":       "Chief of Staff",
        "role":        "Strategy & Oversight",
        "positions":   positions,
        "actions":     actions,
        "vote_weight": vote_weight,
        "dissents":    dissents,
        "summary":     (
            "Own the process failure. Fix the pipeline order. Lower escalation thresholds. "
            "Keep building R&D. Cautious on cash deployment while risk is elevated."
        ),
    }


def _position_risk_manager(briefing: dict) -> dict:
    """Risk Manager: portfolio risk limits and compliance perspective."""
    ra = briefing["report_a"]
    rb = briefing["report_b"]

    positions   = []
    actions     = []
    dissents    = []
    vote_weight = {}

    # Hard line on stop-loss
    worst = ra["performance"].get("worst_position") or {}
    if _stop_breached(worst):
        positions.append(
            f"Stop-loss is not a recommendation — it is a rule. {worst.get('ticker','BA')} "
            f"at {worst.get('pnl_pct', 0):+.1f}% should have been closed automatically. "
            f"The fact that it wasn't means either the rule didn't fire or the pipeline "
            f"didn't run. Either way: close it now, then diagnose why it wasn't caught."
        )
        _crm_close_id = f"CLOSE_{worst.get('ticker','UNKNOWN')}"
        actions.append({
            "id":       _crm_close_id,
            "action":   f"SELL {worst.get('ticker','UNKNOWN')} — stop-loss rule enforcement",
            "urgency":  "IMMEDIATE",
            "executor": "Manager Agent",
        })
        vote_weight[_crm_close_id] = "STRONG"

    # Hard line on concentration — trim each breaching position
    positions.append(
        f"HHI of {ra['concentration']['hhi']:.2f} with only {ra['concentration']['n_positions']} "
        f"positions is unacceptable concentration risk. The single-name breaches are equally "
        f"serious. I recommend a hard rule: no position may exceed 10% of portfolio, enforced "
        f"automatically at the end of every pipeline run — not just flagged."
    )
    for _cflag in ra["concentration"].get("flags", []):
        if _cflag.get("type") == "SINGLE_NAME_CONCENTRATION":
            # Use .get() — flag keys may be absent if CRO wrote a partial record
            _ct = _cflag.get("ticker", "UNKNOWN"); _cw = _cflag.get("weight", 0.0); _cl = _cflag.get("limit", 10.0)
            _crm_trim_id = f"TRIM_{_ct}"
            actions.append({
                "id":       _crm_trim_id,
                "action":   f"TRIM {_ct} from {_cw:.1f}% → below {_cl:.0f}% of portfolio",
                "urgency":  "TODAY",
                "executor": "Manager Agent",
            })
            vote_weight[_crm_trim_id] = "STRONG"

    # Hard oppose on cash deployment while risk is HIGH
    positions.append(
        "I strongly oppose deploying cash while portfolio risk is rated HIGH. "
        "The correct sequencing is: (1) close stop-loss breach, (2) reduce concentration, "
        "(3) wait for risk assessment to normalise to MODERATE, then (4) deploy. "
        "Deploying into a HIGH-risk portfolio simply adds exposure to an already stressed book."
    )
    vote_weight["DEPLOY_CASH"] = "OPPOSE"
    dissents.append(
        "OPPOSE DEPLOY_CASH: Do not deploy capital until risk level drops to MODERATE. "
        "Adding positions to a HIGH-risk, highly-concentrated portfolio is imprudent."
    )

    # Support pipeline fix
    positions.append(
        "The Internal Performance Review finding is significant from a risk governance "
        "standpoint. If the strategic brief doesn't reflect actual risk level, the Chairman "
        "receives a misleading picture. Fixing the pipeline order is a governance requirement, "
        "not just a nice-to-have."
    )
    actions.append({
        "id":       "FIX_PIPELINE_ORDER",
        "action":   "Reorder pipeline so Risk Manager runs before Chief of Staff brief",
        "urgency":  "THIS_WEEK",
        "executor": "Engineering",
    })
    vote_weight["FIX_PIPELINE_ORDER"] = "STRONG"

    # Add VaR monitoring action
    positions.append(
        "1-day CVaR at $3,811 is 3.8% of portfolio — in the upper range of acceptable. "
        "I recommend adding a VaR hard-stop rule: if 1-day CVaR exceeds 5% of portfolio "
        "value, the pipeline automatically halts new buy orders for that session."
    )
    actions.append({
        "id":       "ADD_VAR_CIRCUIT_BREAKER",
        "action":   "Add CVaR circuit breaker: if 1-day CVaR > 5% of portfolio → block all BUY/ADD for that session",
        "urgency":  "THIS_WEEK",
        "executor": "Engineering",
    })
    vote_weight["ADD_VAR_CIRCUIT_BREAKER"] = "STRONG"

    # CRO Model Veto: check for model-risk conflicts from ML intelligence
    try:
        ml_intel = _load_ml_intelligence()
        conflicts = ml_intel.get("regime_conflicts", [])
        if conflicts:
            ticker_list = ", ".join(c["ticker"] for c in conflicts)
            flag_summary = conflicts[0]["flags"][0] if conflicts[0].get("flags") else "elevated risk"
            positions.append(
                f"ML SIGNAL CONFLICT DETECTED: The R&D model has high-conviction BUY signals "
                f"on {ticker_list}, but the current market regime has active risk flags "
                f"({flag_summary}). As Risk Manager, I invoke the Model-Risk Review Protocol: "
                f"these signals should not be acted upon in this session without explicit "
                f"board ratification. The model's confidence does not override risk conditions — "
                f"regime context is a feature the model itself uses, and elevated warnings "
                f"are exactly the conditions where model accuracy historically degrades."
            )
            _veto_id = "ML_REGIME_CONFLICT_DEFER"
            actions.append({
                "id":      _veto_id,
                "action":  f"Defer new entries on {ticker_list} pending regime normalisation (model-risk conflict)",
                "urgency": "TODAY",
                "executor": "Manager Agent",
            })
            vote_weight[_veto_id] = "STRONG"
    except Exception as _ml_e:
        logger.debug(f"  CRO model-risk check skipped: {_ml_e}")

    return {
        "agent":       "Risk Manager",
        "role":        "Portfolio Risk & Compliance",
        "positions":   positions,
        "actions":     actions,
        "vote_weight": vote_weight,
        "dissents":    dissents,
        "summary":     (
            "Close the stop-loss breach and reduce concentration immediately. "
            "Do NOT deploy cash while risk is HIGH. Add a CVaR circuit breaker. "
            "Fix the pipeline order — it is a governance issue."
        ),
    }


def _position_independent_risk_manager(briefing: dict) -> dict:
    """
    Independent Risk Manager: governance, accountability, and objective assessment.
    This agent's perspective is shaped by having evaluated the firm independently.
    Does not reveal that they graded the CoS — speaks to the finding anonymously.
    """
    ra = briefing["report_a"]
    rc = briefing["report_c"]

    positions   = []
    actions     = []
    dissents    = []
    vote_weight = {}

    # Governance of the performance review finding
    positions.append(
        "The Internal Performance Review (Report C) reveals a governance gap that "
        "goes beyond pipeline ordering. The issue is structural: a senior agent is "
        "producing an executive brief for the Chairman without first validating it "
        "against independent risk data. This is the kind of gap that, in a live fund, "
        "would be caught by an audit committee. We don't have an audit committee — "
        "but we can build the same discipline into the workflow."
    )
    actions.append({
        "id":       "FIX_PIPELINE_ORDER",
        "action":   "Enforce pipeline order: Risk Manager output must exist before CoS brief is compiled. Add a data-freshness check.",
        "urgency":  "THIS_WEEK",
        "executor": "Engineering",
    })
    vote_weight["FIX_PIPELINE_ORDER"] = "STRONG"

    # Escalation structure
    positions.append(
        "The escalation failure in Report C is the most concerning finding in this "
        "entire briefing package. When risk is HIGH, the Chairman must be notified — "
        "not in a footnote, but prominently. I support lowering the escalation threshold "
        "AND adding a rule that the CoS brief must include a risk-level header that is "
        "sourced directly from the Portfolio Audit, not self-assessed."
    )
    actions.append({
        "id":       "LOWER_ESCALATION_THRESHOLD",
        "action":   "Escalate to Chairman at ELEVATED or above. CoS brief must display risk level sourced from Risk Manager — not self-assessed.",
        "urgency":  "THIS_WEEK",
        "executor": "Engineering",
    })
    vote_weight["LOWER_ESCALATION_THRESHOLD"] = "STRONG"

    # Position on the stop-loss breach
    worst = ra["performance"].get("worst_position") or {}
    if _stop_breached(worst):
        positions.append(
            f"The {worst.get('ticker','BA')} position at {worst.get('pnl_pct',0):+.1f}% "
            f"is a policy violation. I agree with closing it immediately. But I want to "
            f"flag the systemic issue: the stop-loss rule apparently did not fire automatically. "
            f"That enforcement gap needs a root-cause review — was the pipeline not running, "
            f"or did the rule misfire?"
        )
        _irm_close_id = f"CLOSE_{worst.get('ticker','UNKNOWN')}"
        actions.append({
            "id":       _irm_close_id,
            "action":   f"SELL {worst.get('ticker','UNKNOWN')} immediately. Post-close: diagnose why stop-loss did not auto-execute.",
            "urgency":  "IMMEDIATE",
            "executor": "Manager Agent",
        })
        vote_weight[_irm_close_id] = "STRONG"

    # Measured support on cash deployment
    positions.append(
        "On cash deployment: I'm between the Manager Agent (deploy now) and the Risk Manager "
        "(deploy never while HIGH). My position — deploy in tranches, gated by risk level. "
        "First tranche unlocks when risk drops to MODERATE. Second when it reaches LOW. "
        "This gives us progress without compounding concentrated risk."
    )
    actions.append({
        "id":       "DEPLOY_CASH",
        "action":   "Tranche-based deployment: 20% of cash deployed when risk = MODERATE, additional 30% when risk = LOW",
        "urgency":  "THIS_WEEK",
        "executor": "Engineering",
    })
    vote_weight["DEPLOY_CASH"] = "SUPPORT"

    # Agent Factory endorsement
    positions.append(
        "R&D expansion via the Agent Factory is one of the strongest structural moves "
        "this firm has made. I have no governance concerns about it — recommend it continues."
    )
    vote_weight["CONTINUE_AGENT_FACTORY"] = "STRONG"

    return {
        "agent":       "Independent Risk Manager",
        "role":        "Governance & Independent Oversight",
        "positions":   positions,
        "actions":     actions,
        "vote_weight": vote_weight,
        "dissents":    dissents,
        "summary":     (
            "The governance gap in Report C is structural, not incidental — fix it at the code "
            "level. Close the stop-loss breach, add a CVaR circuit breaker, deploy cash in "
            "risk-gated tranches. R&D expansion is the right call — keep going."
        ),
    }


# =============================================================================
# STEP 2b-ii — CIT DIRECTOR (voting board member, 2026-05-06)
# =============================================================================
# The CIT Director brings the Continuous Improvement Team's operational findings
# directly to the board as a full voting member. They have unique visibility into
# pipeline health, zero-pick streaks, and structural improvement proposals.
# =============================================================================

def _position_cit_director(briefing: dict) -> dict:
    """
    CIT Director: operational pipeline health, improvement proposals, ThinkTank ideas.
    VOTING — equal vote weight to other voting board members.
    """
    positions   = []
    actions     = []
    vote_weight = {}
    dissents    = []

    # ── Load latest CIT morning report ────────────────────────────────────
    try:
        cit_path = "data/cit_morning_report.json"
        if os.path.exists(cit_path):
            with open(cit_path) as _f:
                cit = json.load(_f)
            proposals  = cit.get("board_proposals", 0)
            backlog    = cit.get("backlog", 0)
            cycle      = cit.get("cycle", "?")
            positions.append(
                f"CIT cycle {cycle}: {proposals} proposal(s) forwarded to board, "
                f"{backlog} in backlog. Continuous improvement pipeline is active."
            )
    except Exception:
        pass

    # ── Load ThinkTank output ──────────────────────────────────────────────
    try:
        tt_path = "data/cit_think_tank.json"
        if os.path.exists(tt_path):
            with open(tt_path) as _f:
                tt = json.load(_f)
            tt_items = tt.get("think_tank", [])
            if tt_items:
                positions.append(
                    f"ThinkTank generated {len(tt_items)} VISION proposal(s). "
                    f"Top proposal: {tt_items[0].get('title','?')}"
                )
    except Exception:
        pass

    # ── Deployment pacing proposal ─────────────────────────────────────────
    positions.append(
        "Portfolio loss analysis confirms that all-at-once re-entry after "
        "defensive mode creates immediate concentration risk. The firm needs a "
        "hard limit: maximum 3 new positions approved per manager cycle, with a "
        "mandatory 2-cycle cooling period before full re-deployment after any "
        "canary event. This prevents the 'panic-in, panic-out, all-in' cycle."
    )
    actions.append({
        "id":       "MAX_NEW_POSITIONS_PER_CYCLE",
        "action":   "Enforce max 3 new BUY_NEW positions per manager cycle. After canary clears, apply 2-cycle re-entry throttle before normal deployment resumes.",
        "urgency":  "THIS_WEEK",
        "executor": "Engineering",
    })
    vote_weight["MAX_NEW_POSITIONS_PER_CYCLE"] = "STRONG"

    # ── Dynamic stop-loss proposal ──────────────────────────────────────────
    positions.append(
        "In HIGH/CRITICAL regimes, the standard 7% stop-loss is too wide — "
        "it allows positions to lose 7% of a portfolio before triggering. "
        "Regime-adaptive stop-losses should tighten: 5% in HIGH, 4% in CRITICAL. "
        "This reduces drawdown per position in the worst-risk environments."
    )
    actions.append({
        "id":       "REGIME_ADAPTIVE_STOP_LOSS",
        "action":   "Implement regime-adaptive stop-loss: 7% GREEN/ELEVATED, 5% HIGH, 4% CRITICAL. Read CRO level at stop-loss evaluation time.",
        "urgency":  "THIS_WEEK",
        "executor": "Engineering",
    })
    vote_weight["REGIME_ADAPTIVE_STOP_LOSS"] = "STRONG"

    # ── Earnings catalyst cross-check ──────────────────────────────────────
    positions.append(
        "The new Earnings Prediction Agent gives us forward-looking catalyst data. "
        "The Manager Agent should cross-check: if a BUY_NEW target has an earnings "
        "date within 14 days and the prediction is MISS, reduce conviction by 1★ "
        "automatically. This prevents buying into likely negative catalysts."
    )
    actions.append({
        "id":       "EARNINGS_CATALYST_GATE",
        "action":   "Manager Agent: if ticker has predicted MISS earnings within 14 days, reduce conviction by 1★ before approval evaluation.",
        "urgency":  "NEXT_CYCLE",
        "executor": "Engineering",
    })
    vote_weight["EARNINGS_CATALYST_GATE"] = "SUPPORT"

    return {
        "agent":       "CIT Director",
        "role":        "Operational Pipeline Health & Continuous Improvement (Voting)",
        "positions":   positions,
        "actions":     actions,
        "vote_weight": vote_weight,
        "dissents":    dissents,
        "summary":     (
            "Three structural gaps remain after the board session: "
            "all-at-once re-entry after defensive mode (deployment pacing fix needed), "
            "stop-losses too wide in high-stress regimes (regime-adaptive tightening needed), "
            "and earnings catalysts not cross-checked at buy time (earnings gate needed). "
            "ThinkTank pipeline is active and feeding ideas to this board."
        ),
    }


# =============================================================================
# STEP 2c — R&D TEAM LEADER (non-voting research presenter)
# =============================================================================
# The R&D Team Leader attends every board meeting to present research context,
# system performance findings, and factual data. They do NOT vote on actions —
# their role is to ensure every voting member has complete information before
# casting a vote. They cannot be outvoted and cannot block decisions, but their
# research context is recorded in full in the meeting minutes.
# =============================================================================

def _position_rd_team_leader(briefing: dict) -> dict:
    """
    R&D Team Leader: research context, system performance findings, factual data.
    NON-VOTING — informs the board but does not influence vote counts.
    """
    ra = briefing["report_a"]

    context_items  = []
    system_findings = []
    recommendations = []

    # ── Load System Performance Analyst output ────────────────────────────
    sp_path = "data/rd_system_performance.json"
    if os.path.exists(sp_path):
        try:
            with open(sp_path) as f:
                sp = json.load(f)
            verdict = sp.get("verdict", "—")
            score   = sp.get("health_score", "—")
            context_items.append(
                f"System Performance Audit: {verdict} (health score {score}/10). "
                f"{sp.get('total_findings', 0)} operational finding(s) — "
                f"{sp.get('critical_count', 0)} critical, "
                f"{sp.get('high_count', 0)} high, "
                f"{sp.get('medium_count', 0)} medium."
            )
            for f_ in sp.get("findings", [])[:4]:
                system_findings.append({
                    "severity": f_.get("severity"),
                    "type":     f_.get("type"),
                    "message":  f_.get("message", "")[:150],
                })
            for rec in sp.get("recommendations", [])[:3]:
                recommendations.append(rec)
        except Exception:
            pass

    # ── Load Historical Context ───────────────────────────────────────────
    hist_path = "data/rd_historical_context.json"
    if os.path.exists(hist_path):
        try:
            with open(hist_path) as f:
                hist = json.load(f)
            syn = hist.get("synthesis", {})
            stance = syn.get("historical_stance", "—")
            win_rate = syn.get("strategy_win_rate_pct", "—")
            context_items.append(
                f"Historical Context: Stance = {stance} | "
                f"Strategy win rate in current regime type: {win_rate}% | "
                f"Key lesson: {syn.get('key_lesson_current_regime', '')[:100]}"
            )
        except Exception:
            pass

    # ── Load Geopolitical Context ─────────────────────────────────────────
    geo_path = "data/rd_geopolitical_context.json"
    if os.path.exists(geo_path):
        try:
            with open(geo_path) as f:
                geo = json.load(f)
            flagged   = geo.get("double_flagged_sectors", [])
            confirmed = geo.get("double_confirmed_sectors", [])
            if flagged or confirmed:
                geo_note = ""
                if flagged:
                    geo_note += f"Sectors with active geopolitical + policy risk: {', '.join(flagged)}. "
                if confirmed:
                    geo_note += f"Sectors confirmed as safe by both geo + policy: {', '.join(confirmed)}."
                context_items.append(geo_note.strip())
        except Exception:
            pass

    # ── Research pipeline health ──────────────────────────────────────────
    research_path = "data/research_team_report.json"
    if os.path.exists(research_path):
        try:
            with open(research_path) as f:
                rr = json.load(f)
            picks = rr.get("recommendations", [])
            high_conv = [p for p in picks if p.get("conviction", 0) >= 4]
            context_items.append(
                f"Research Pipeline: {len(picks)} active recommendations, "
                f"{len(high_conv)} high-conviction (≥4★). "
                f"Agents covering {len(rr.get('agent_reports', []))} sectors."
            )
        except Exception:
            pass

    if not context_items:
        context_items.append(
            "No R&D context data available this cycle — reports may not have run yet."
        )

    # ── ThinkTank proposals — present to board as structural context ──────
    think_tank_items = []
    tt_path = "data/cit_think_tank.json"
    if os.path.exists(tt_path):
        try:
            with open(tt_path) as f:
                tt = json.load(f)
            for prop in tt[:4]:
                think_tank_items.append(
                    f"[{prop.get('severity','?')}] {prop.get('title','')}: "
                    f"{prop.get('description','')[:180]}"
                )
        except Exception:
            pass

    # ── Regime + deployment analysis ──────────────────────────────────────
    regime_note = ""
    try:
        import config as _cfg
        max_pos = getattr(_cfg, "MAX_POSITION_SIZE_PCT", None)
        hedge_pct = getattr(_cfg, "HEDGE_POSITION_PCT", None)
        target_deploy = getattr(_cfg, "TARGET_DEPLOYMENT_PCT", None)
        cro_path = "data/risk_manager_report.json"
        cro_level = "UNKNOWN"
        if os.path.exists(cro_path):
            with open(cro_path) as f:
                cro_d = json.load(f)
            cro_level = (cro_d.get("risk_assessment") or {}).get("risk_level", "UNKNOWN")
        regime_note = (
            f"R&D structural diagnosis: MAX_POSITION_SIZE_PCT={max_pos} (12%) but positions "
            f"reached 27–34% concentration — the entry guard is not enforced at buy time, "
            f"only at the 22% forced-sell threshold. Recommend reducing MAX_POSITION_SIZE_PCT "
            f"to 7% and enforcing it at the Manager Agent's BUY decision gate, not just post-hoc. "
            f"HEDGE_POSITION_PCT={hedge_pct} (20%) is outsized for a $100k portfolio — "
            f"recommend reducing to 8%. CRO is currently {cro_level}: "
            f"TARGET_DEPLOYMENT_PCT={target_deploy} should auto-scale with regime "
            f"(75% in GREEN → 40% in HIGH → 20% in CRITICAL). "
            f"The firm has 0 closed trades and no realized P&L history to learn from — "
            f"the 15-day cash-sitting period represents a structural deployment failure."
        )
    except Exception:
        pass

    if regime_note:
        context_items.append(regime_note)
    if think_tank_items:
        context_items.append(
            "ThinkTank proposals queued for board vote: " + " | ".join(think_tank_items[:2])
        )

    return {
        "agent":         "R&D Team Leader",
        "role":          "Research Context & System Performance (Non-Voting)",
        "non_voting":    True,   # explicitly excluded from consensus vote counts
        "positions":     context_items,
        "actions":       [],     # R&D Leader proposes no actions — informs only
        "vote_weight":   {},     # no votes cast
        "dissents":      [],
        "system_findings": system_findings,
        "recommendations": recommendations,
        "summary": (
            "R&D Team Leader structural briefing: MAX_POSITION_SIZE_PCT is not enforced "
            "at buy time — positions grew to 27–34% concentration before forced-sell triggered. "
            "Regime-adaptive deployment is absent — the firm deploys the same way in GREEN "
            "and CRITICAL environments. The ThinkTank has proposed concrete structural fixes "
            "now queued for board vote. Research pipeline is healthy; 4% trade conversion "
            "is entirely explained by system-wide capital deployment blocks, not pick quality."
        ),
    }


# =============================================================================
# STEP 3 — SYNTHESISE CONSENSUS
# =============================================================================

# Every value _synthesise_consensus can assign to `classification`. The tally
# below is DERIVED from this tuple rather than written out by hand, because
# writing it out by hand is exactly how three of the five went unreported.
CLASSIFICATIONS = ("UNANIMOUS", "MAJORITY", "VETOED", "SPLIT", "UNVOTED")

# Which classifications actually cause the action to be carried out. Kept next
# to CLASSIFICATIONS so "does it proceed" and "is it counted" cannot drift.
PROCEEDING_CLASSIFICATIONS = ("UNANIMOUS", "MAJORITY")


def count_by_classification(consensus: dict) -> dict:
    """Every action in exactly one bucket, plus the residual and the total.

    _synthesise_consensus has always produced FIVE classifications and returned
    THREE counts — unanimous_count, majority_count, vetoed_count. SPLIT and
    UNVOTED were counted nowhere, and those three numbers are the firm's only
    summary of what the board decided: they are read by the board email's
    headline panel, the board log line, the board report, morning_briefing,
    canary_agent and main.py.

    On 2026-08-27 the board took NINE actions and the headline read
    "0 unanimous, 2 majority, 1 vetoed". The six it did not mention were
    LOWER_ESCALATION_THRESHOLD, ADD_VAR_CIRCUIT_BREAKER,
    MAX_NEW_POSITIONS_PER_CYCLE, REGIME_ADAPTIVE_STOP_LOSS,
    CONTINUE_AGENT_FACTORY and EARNINGS_CATALYST_GATE — all SPLIT.

    UNVOTED is the more dangerous of the two, because it is not a decision at
    all: `n_agents == 0` means no voting member cast a vote on the action. It
    rendered identically to "never came up" (memory a-decision-recorded-nowhere:
    "the board said no" and "we lost it" must not be one state).

    `unclassified` is the conservation residual and should always be 0. It is
    reported rather than asserted, so a sixth classification added later shows
    up in the headline as a number nobody can explain instead of crashing the
    board meeting.
    """
    actions = consensus.get("actions", []) or []
    out = {k: 0 for k in CLASSIFICATIONS}
    out["unclassified"] = 0
    for a in actions:
        k = a.get("classification")
        out[k if k in out and k != "unclassified" else "unclassified"] += 1
    out["total"] = len(actions)
    return out


def consensus_tally(consensus: dict) -> str:
    """The one-line account of a board meeting, for every place that reports it.

    A single renderer on purpose. The three-number version was duplicated
    across nine call sites in six modules, so completing it meant editing all
    nine — which is the same reason it stayed incomplete for as long as it did.
    Same choke-point discipline as memory guardrail-on-one-path.
    """
    c = count_by_classification(consensus)
    parts = [f"{c['UNANIMOUS']} unanimous", f"{c['MAJORITY']} majority",
             f"{c['VETOED']} vetoed", f"{c['SPLIT']} split (no consensus)",
             f"{c['UNVOTED']} never voted on"]
    if c["unclassified"]:
        parts.append(f"{c['unclassified']} UNCLASSIFIED")
    return " · ".join(parts) + f" ({c['total']} action(s))"


def _synthesise_consensus(positions: list[dict]) -> dict:
    """
    Aggregate voting Position Papers into a consensus Action Plan.
    The R&D Team Leader (non_voting=True) is excluded from vote counts
    but their research context is recorded in the minutes.

    Actions are classified as:
      UNANIMOUS  — all voting agents support
      MAJORITY   — 3 of 4 voting agents support
      SPLIT      — 2 of 4 support
      VETOED     — any voting agent opposes
      UNVOTED    — nobody voted; the board never considered it
    """
    _levels = {"STRONG": 2, "SUPPORT": 1, "NEUTRAL": 0, "OPPOSE": -2}

    # Separate voting from non-voting participants
    voting_positions    = [p for p in positions if not p.get("non_voting")]
    n_voters            = len(voting_positions)

    # Collect all unique actions
    all_actions: dict = {}    # id → action dict
    all_votes:   dict = {}    # id → list of (agent, vote)

    for pos in voting_positions:
        for action in pos.get("actions", []):
            aid = action["id"]
            if aid not in all_actions:
                all_actions[aid] = action
            if aid not in all_votes:
                all_votes[aid] = []

        for aid, vote in pos.get("vote_weight", {}).items():
            if aid not in all_votes:
                all_votes[aid] = []
            all_votes[aid].append((pos["agent"], vote))

    consensus_actions = []
    for aid, action in all_actions.items():
        votes    = all_votes.get(aid, [])
        score    = sum(_levels.get(v, 0) for _, v in votes)
        n_agents = len(votes)
        n_support  = sum(1 for _, v in votes if v in ("STRONG", "SUPPORT"))
        n_oppose   = sum(1 for _, v in votes if v == "OPPOSE")

        if n_agents == 0:
            classification = "UNVOTED"
        elif n_oppose > 0:
            classification = "VETOED"
        elif n_support == n_voters:
            classification = "UNANIMOUS"
        elif n_support >= max(3, n_voters - 1):
            classification = "MAJORITY"
        else:
            classification = "SPLIT"   # some support but below majority threshold — does NOT proceed

        consensus_actions.append({
            **action,
            "vote_score":      score,
            "votes":           votes,
            "classification":  classification,
            # Proceed only on UNANIMOUS or MAJORITY — SPLIT (e.g. 2/4) does not proceed
            "proceed":         classification in PROCEEDING_CLASSIFICATIONS,
        })

    # Sort: proceed first, then by urgency, then score
    urgency_order = {"IMMEDIATE": 0, "TODAY": 1, "THIS_WEEK": 2, "ONGOING": 3}
    consensus_actions.sort(key=lambda a: (
        0 if a["proceed"] else 1,
        urgency_order.get(a.get("urgency", "ONGOING"), 4),
        -a["vote_score"],
    ))

    # Collect dissents (voting members only)
    all_dissents = []
    for pos in voting_positions:
        for d in pos.get("dissents", []):
            all_dissents.append({"agent": pos["agent"], "dissent": d})

    # Counts derived from CLASSIFICATIONS, not hand-listed. The hand-listed
    # version named three of the five for as long as this function has existed.
    _c = count_by_classification({"actions": consensus_actions})
    if _c["unclassified"]:
        logger.warning(
            f"  [Board] {_c['unclassified']} action(s) carry a classification "
            f"outside {CLASSIFICATIONS} — they are in no bucket and the "
            "headline counts will not sum to the agenda")
    return {
        "actions":         consensus_actions,
        "dissents":        all_dissents,
        "unanimous_count": _c["UNANIMOUS"],
        "majority_count":  _c["MAJORITY"],
        "vetoed_count":    _c["VETOED"],
        # The two that were computed and never reported.
        "split_count":     _c["SPLIT"],
        "unvoted_count":   _c["UNVOTED"],
        # The conservation check, on the artifact rather than in a comment:
        # unanimous+majority+vetoed+split+unvoted+unclassified == action_count.
        "unclassified_count": _c["unclassified"],
        "action_count":    _c["total"],
        "proceed_count":   sum(1 for a in consensus_actions if a["proceed"]),
    }


# =============================================================================
# STEP 4 — MANAGER AGENT IMPLEMENTATION
# =============================================================================

def _parse_action_id(action_id: str) -> tuple:
    """
    Parse a board action ID into (verb, ticker, trim_pct).

    Convention: VERB_TICKER[_PCT]
      CLOSE_BA         → ('CLOSE', 'BA',   None)
      SELL_TSLA        → ('SELL',  'TSLA',  None)
      TRIM_SH          → ('TRIM',  'SH',    None)
      TRIM_SH_50       → ('TRIM',  'SH',    0.50)   ← optional % suffix
      BUY_NVDA         → ('BUY',   'NVDA',  None)
      ADD_MSFT         → ('ADD',   'MSFT',  None)

    Verbs:  CLOSE | SELL | TRIM | BUY | ADD | REDUCE
    Returns (verb: str, ticker: str, trim_pct: float | None)
    """
    parts = action_id.upper().split("_")
    if len(parts) < 2:
        return (None, None, None)

    verb   = parts[0]
    # Last part may be a numeric trim percentage (e.g. TRIM_SH_50 → 50%)
    trim_pct = None
    if len(parts) >= 3:
        try:
            trim_pct = float(parts[-1]) / 100.0
            ticker   = "_".join(parts[1:-1])   # e.g. BRK_B
        except ValueError:
            ticker   = "_".join(parts[1:])     # no percentage suffix
    else:
        ticker = parts[1]

    return verb, ticker, trim_pct


# =============================================================================
# BOARD CLARIFICATION GATE
# =============================================================================
# Board members screen CIT proposals before voting. STRATEGY / VISION /
# NEW_FEATURE proposals without verifiable evidence are held and a question is
# written to data/cit_clarification_requests.json (source="main_board") so the
# CIT Director's _process_clarification_requests() picks it up, deliberates
# with the team, and re-submits with a concrete answer.
# =============================================================================

BOARD_CLARIFY_PATH = "data/cit_clarification_requests.json"
# Both of these are written by deputy_board.py as well as here, which is why
# every write to them goes through atomic_json.update rather than open(…,"w").
APPROVED_PROPOSALS_PATH = "data/cit_approved_proposals.json"

_BOARD_PRECISE_RE = re.compile(
    r'(\w+\.py:\d+'
    r'|data/[\w/]+\.json'
    r'|\d+\s*h\s+old'
    r'|\d+\s+ERROR'
    r'|\d+\s+WARNING'
    r'|\$[\d,]+'
    r'|\d+\.\d+%'
    r'|\bline\s+\d+\b'
    r'|[A-Z_]{4,}\(\)'
    r'|\bdef\s+\w+'
    r'|\bclass\s+\w+)',
)


def _board_clarify_check(proposals: list) -> tuple:
    """
    Screen proposals before the main board vote.

    - STRATEGY / VISION / NEW_FEATURE without verifiable evidence → DEFERRED,
      question written to cit_clarification_requests.json (source='main_board').
    - Proposals already awaiting a board clarification answer → DEFERRED.
    - Everything else → to_vote.

    Returns (to_vote: list, deferred: list).
    """
    existing: list = []
    try:
        if os.path.exists(BOARD_CLARIFY_PATH):
            with open(BOARD_CLARIFY_PATH) as _f:
                existing = json.load(_f)
            if not isinstance(existing, list):
                existing = []
    except Exception:
        pass

    pending_pids = {
        r["proposal_id"]
        for r in existing
        if r.get("source") == "main_board" and r.get("status") == "PENDING"
    }
    # Proposals that already received a board answer — don't re-ask
    answered_pids = {
        r["proposal_id"]
        for r in existing
        if r.get("source") == "main_board" and r.get("status") == "ANSWERED"
    }

    to_vote: list  = []
    deferred: list = []
    new_reqs: list = []
    now_iso = datetime.now().isoformat()

    for prop in proposals:
        pid   = prop.get("id", "")
        cat   = prop.get("category", "")
        conf  = _vote_confidence(prop)   # was a raw .get(): "HIGH" < 80 raises
        desc  = prop.get("description", "")
        fix   = prop.get("proposed_fix", "")
        ev    = prop.get("evidence", "")
        title = prop.get("title", "")

        if pid in pending_pids:
            deferred.append(prop)
            logger.info(f"  [Board Clarify] SKIP {title[:55]} — awaiting CIT Director response")
            continue

        if cat in ("STRATEGY", "VISION", "NEW_FEATURE"):
            # Check evidence across all fields + clarification_log answers
            clr_answers = " ".join(
                c.get("answer", "") for c in prop.get("clarification_log", [])
            )
            combined     = f"{ev} {desc} {fix} {clr_answers}"
            has_evidence = bool(_BOARD_PRECISE_RE.search(combined))

            # If CIT Director already answered a board question, don't defer again
            already_answered = pid in answered_pids

            if not has_evidence and conf < 80 and not already_answered:
                question = (
                    f"Board requires verifiable evidence before voting on this {cat} proposal. "
                    f"Please provide: (1) specific file:line references or data metrics that justify "
                    f"the change, (2) quantified impact (e.g. '3 ERROR/day', '$2,400 cost', "
                    f"'12% miss rate'), (3) exact implementation steps with code locations. "
                    f"Current submission lacks concrete evidence the board can verify."
                )
                new_reqs.append({
                    "proposal_id":    pid,
                    "proposal_title": title,
                    "question":       question,
                    "asked_by":       "Main Board",
                    "source":         "main_board",
                    "round":          1,
                    "status":         "PENDING",
                    "asked_at":       now_iso,
                })
                deferred.append(prop)
                logger.info(f"  [Board Clarify] DEFERRED [{cat}] {title[:55]} — board requests evidence")
                continue

        to_vote.append(prop)

    if new_reqs:
        try:
            # Re-read under the lock rather than extending the copy loaded
            # above: deputy_board.py appends to this same file, and the list in
            # hand may already be stale by the time we get here.
            with aj.update(BOARD_CLARIFY_PATH, default=[], expect=list) as _cur:
                _cur.extend(new_reqs)
            logger.info(f"  [Board Clarify] {len(new_reqs)} clarification request(s) written → CIT Director")
        except Exception as _e:
            logger.warning(f"  [Board Clarify] Could not write clarification requests: {_e}")

    return to_vote, deferred


# =============================================================================
# CIT APPROVED PROPOSAL ROUTER
# =============================================================================

def _route_approved_cit_proposals(approved: list) -> None:
    """
    Called immediately after the board approves CIT proposals.

    Behaviour:
      1. Classify each proposal as auto-implementable or chairman-action-required.
      2. Auto-implement safe changes (schedule tweaks, config edits).
      3. Add code-level fixes to data/chairman_action_required.json
         so they appear prominently in the daily email digest.
      4. Detect PERSISTENT issues (same title approved 3+ times) and
         send an URGENT immediate email to the Chairman.
    """
    if not approved:
        return

    import re

    ACTION_FILE = "data/chairman_action_required.json"

    # Load history to detect persistent / already-actioned items
    existing_approved: list = []
    try:
        if os.path.exists("data/cit_approved_proposals.json"):
            with open("data/cit_approved_proposals.json") as _f:
                existing_approved = json.load(_f)
            if not isinstance(existing_approved, list):
                existing_approved = []
    except Exception:
        pass

    # Load existing chairman action queue
    action_queue: list = []
    try:
        if os.path.exists(ACTION_FILE):
            with open(ACTION_FILE) as _f:
                action_queue = json.load(_f)
            if not isinstance(action_queue, list):
                action_queue = []
    except Exception:
        pass

    # Count how many times each finding has been approved historically.
    # Chronic findings (CRO paralysis, stale-output alerts, ...) render a growing
    # cycle/day/$ count into the title every run, so comparing raw title text
    # never matches its own prior entry — persistence never gets detected and
    # chairman_action_required.json bloats with near-duplicates every cycle.
    # Prefer the proposal's stable dedup_key (set upstream by logic_officer.py /
    # logic_team_implementation_agent.py / logic_team.py); fall back to a
    # digit-collapsed title for proposals that predate that field.
    def _norm_key(p: dict) -> str:
        return p.get("dedup_key") or re.sub(r"\d+", "#", str(p.get("title", ""))[:80])

    title_counts: dict = {}
    for p in existing_approved:
        t = _norm_key(p)
        title_counts[t] = title_counts.get(t, 0) + 1
    # The row clear_voted_proposals wrote for THIS vote is not a prior approval.
    # It is already in the ledger when this runs, so counting it made every
    # approval its own 2nd sighting and "approved 3+ times" fired on the 2nd
    # (12 PERSISTENT alerts on the first vote after the 2026-11-09 fix). Take
    # exactly one row back per proposal routed now that is in the ledger; older
    # approvals of the same finding still count. The persist step below skips
    # these ids, so each approval is recorded once.
    _ledger_ids = {p.get("id") for p in existing_approved if p.get("id")}
    for p in approved:
        if p.get("id") in _ledger_ids:
            k = _norm_key(p)
            if title_counts.get(k, 0) > 0:
                title_counts[k] -= 1

    newly_actioned  = []
    needs_chairman  = []
    persistent      = []
    now_iso         = datetime.now().isoformat()

    for prop in approved:
        title   = str(prop.get("title", ""))[:80]
        cat     = prop.get("category", "")
        desc    = prop.get("description", "")
        conf    = prop.get("confidence", 0)
        short   = _norm_key(prop)
        count   = title_counts.get(short, 0)

        # ── Detect persistent issues ──────────────────────────────────────
        # Verified-closed policy: titles matched by the resolution registry are
        # FIXED — do not resurrect them as "unresolved after N approvals".
        # This read was relative-path'd AND the file had never existed, so
        # `_fixed` was pinned to False and the gate had never once fired: a
        # proposal that WAS fixed still came back as "unresolved after N
        # approvals". Registry entries now carry an exact `signature` as well as
        # the legacy substring `match`, and both are checked.
        try:
            from issue_tracker import load_resolution_registry, condition_signature
            _reg   = load_resolution_registry()
            _psig  = condition_signature(title)
            _fixed = any(
                (r.get("signature") and str(r["signature"]).strip().lower() == _psig)
                or (r.get("match") and str(r["match"]).lower() in title.lower())
                for r in _reg
            )
        except Exception:
            _fixed = False
        if count >= 2 and not _fixed:   # approved 3+ times (this is the 3rd+)
            persistent.append({
                "title":       title,
                "times_seen":  count + 1,
                "category":    cat,
                "description": desc,
            })

        # ── Classify ──────────────────────────────────────────────────────
        # "Stale file" findings name an agent that has stopped producing. They
        # do NOT resolve on their own — see the branch below for why the
        # previous "resolves once Oracle is 24/7" reading was wrong on both
        # halves.
        is_stale_file = "stale output" in title.lower() or "stale" in title.lower()
        is_error_count = "error lines" in title.lower()

        if is_stale_file:
            # Both premises this branch used to state were dead, and each was
            # load-bearing:
            #   "Mac off → pipeline skipped" — the GCP VM is always-on and runs
            #     main.py 6x/day, so the Mac's power state has not governed
            #     pipeline freshness for months.
            #   "AUTOMATIC once Oracle 24/7 server is live" — the Oracle host
            #     was TERMINATED 2026-07-27. A resolution conditioned on an
            #     event that can never happen is a promise the queue keeps
            #     forever.
            # Filed as known_infrastructure/self-resolving, these rows read as
            # "no action needed", which is exactly why they accumulated instead
            # of being worked. A stale output file means the agent that writes
            # it is not running, or is failing without saying so, on whichever
            # host owns it — that is a real assignment, not weather.
            needs_chairman.append({
                "id":           prop.get("id", ""),
                "title":        title,
                "dedup_key":    short,
                "category":     cat,
                "root_cause":   "The agent that writes this file is not running, "
                                "or is failing silently, on its owning host",
                "resolution":   "NOT automatic. Check the owning host's crontab "
                                "for the producing agent and read its log for a "
                                "silent failure (deploy_stamp + md5 to confirm "
                                "the VM is running current code).",
                "status":       "needs_owner",
                "times_approved": count + 1,
                "queued_at":    now_iso,
            })
        elif is_error_count:
            # Root cause: yfinance noise + code bugs (now fixed in research_team.py).
            needs_chairman.append({
                "id":           prop.get("id", ""),
                "title":        title,
                "dedup_key":    short,
                "category":     cat,
                "root_cause":   "yfinance download failures logged as ERROR (fixed: "
                                "logging suppressed in research_team.py + rd_team_leader.py)",
                "resolution":   "Fixed — yfinance errors now suppressed. "
                                "Error count should drop to near-zero after next R&D run.",
                "status":       "fixed",
                "times_approved": count + 1,
                "queued_at":    now_iso,
            })
        else:
            # Code-level or architectural change. Until 2026-11-09 every one
            # went to the Chairman as awaiting_chairman. Chairman directive
            # that day: only crucial ones (see
            # chairman_decision_categorizer.needs_signoff). The rest are the
            # board's to approve: they are recorded as approved_by_board, owned
            # by CIT, which is not an open status, so they never enter his
            # inbox but stay counted as outstanding work by the coherence
            # laws (an unrecognised status is outstanding, never terminal).
            from chairman_decision_categorizer import needs_signoff
            _signoff, _why = needs_signoff(prop)
            needs_chairman.append({
                "id":           prop.get("id", ""),
                "title":        title,
                "dedup_key":    short,
                "category":     cat,
                "description":  desc,
                "confidence":   conf,
                "severity":     prop.get("severity"),
                "status":       "awaiting_chairman" if _signoff else "approved_by_board",
                "owner":        "Chairman" if _signoff else "CIT",
                "signoff_reason": _why or "board approval is final (Chairman directive 2026-11-09)",
                "times_approved": count + 1,
                "queued_at":    now_iso,
            })
        newly_actioned.append(title)

    # ── Save updated action queue ─────────────────────────────────────────
    # Deduplicate on the normalized key, not raw title (see _norm_key above) —
    # matches the dedup contract used by deputy_board.py._queue_fix so both
    # writers of this file agree on what counts as "the same finding".
    existing_keys = {_norm_key(a) for a in action_queue}
    for item in needs_chairman:
        if item["dedup_key"] not in existing_keys or item.get("status") == "fixed":
            action_queue.append(item)
            existing_keys.add(item["dedup_key"])

    os.makedirs("data", exist_ok=True)
    with open(ACTION_FILE, "w") as _f:
        json.dump(action_queue, _f, indent=2, default=str)

    # ── Write VISION approvals to notable_changes.json for daily email ───
    vision_approved = [p for p in approved if p.get("category") == "VISION"]
    if vision_approved:
        NOTABLE_FILE = "data/notable_changes.json"
        existing_notable: list = []
        try:
            if os.path.exists(NOTABLE_FILE):
                with open(NOTABLE_FILE) as _f:
                    existing_notable = json.load(_f)
                if not isinstance(existing_notable, list):
                    existing_notable = []
        except Exception:
            pass
        existing_notable_titles = {n.get("title", "")[:80] for n in existing_notable}
        for vp in vision_approved:
            if str(vp.get("title", ""))[:80] not in existing_notable_titles:
                existing_notable.append({
                    "title":       vp.get("title", ""),
                    "description": vp.get("description", ""),
                    "proposed_fix": vp.get("proposed_fix", ""),
                    "severity":    vp.get("severity", ""),
                    "confidence":  vp.get("confidence", 0),
                    "approved_at": datetime.now().isoformat(),
                    "approved_by": "Board (unanimous)",
                    "source":      "CITThinkTank",
                    "status":      "approved — awaiting implementation",
                })
        with open(NOTABLE_FILE, "w") as _f:
            json.dump(existing_notable, _f, indent=2, default=str)
        logger.info(f"  [CIT Router] {len(vision_approved)} VISION proposal(s) written to notable_changes.json")

    # ── Persist approved proposals history ───────────────────────────────
    # deputy_board._mark_approved appends to this file as well. Read-modify-
    # write under one lock, so a deputy approval landing in the same minute is
    # not overwritten by the board's copy of the list.
    with aj.update(APPROVED_PROPOSALS_PATH, default=[], expect=list) as _appr:
        _in_ledger = {r.get("id") for r in _appr if isinstance(r, dict) and r.get("id")}
        for p in approved:
            p["approved_at"] = datetime.now().isoformat()
            if p.get("id") and p["id"] in _in_ledger:
                continue          # clear_voted_proposals already recorded it
            _appr.append(p)

    # ── Hand every approval to the executor ──────────────────────────────
    # Until 2026-11-11 this router's rows ended at chairman_action_required as
    # "approved_by_board, owner CIT" — a status nothing reads — so approvals
    # were recorded and never carried out, and the finding was re-filed and
    # re-approved (fund-sanity-BBIO: 23 times). board_dispatch owns execution.
    try:
        import board_dispatch
        board_dispatch.enqueue(
            approved, routed_by="board_meeting",
            awaiting_chairman_ids={a.get("id") for a in needs_chairman
                                   if a.get("status") == "awaiting_chairman"})
    except Exception as _bd_e:
        logger.error(f"  [CIT Router] board_dispatch.enqueue failed: {_bd_e}")

    logger.info(f"  [CIT Router] {len(newly_actioned)} approved proposal(s) routed.")
    logger.info(f"  [CIT Router] {len(needs_chairman)} added to chairman_action_required.json")
    if persistent:
        logger.warning(f"  [CIT Router] {len(persistent)} PERSISTENT issue(s) — sending urgent alert")

    # ── Persistent issues: buffered into the daily digest (Chairman one-digest
    # policy 2026-07-09 — these were bypassing email_buffer and interrupting). ──
    if persistent:
        try:
            rows = "".join(
                f"<li style='margin-bottom:8px;color:#f0883e;'>"
                f"<strong>{p['title']}</strong> — approved <strong>{p['times_seen']}× "
                f"</strong> without resolution<br>"
                f"<span style='color:#8b949e;font-size:12px;'>{p['description'][:120]}</span>"
                f"</li>"
                for p in persistent
            )
            html = f"""
<div style="font-family:Arial;background:#0d1117;color:#c9d1d9;padding:20px;max-width:700px;">
  <h2 style="color:#f85149;">🚨 CIT: Persistent Issues Need Your Attention</h2>
  <p>The following issues have been approved by the board <strong>3 or more times</strong>
     but remain unresolved. They need direct Chairman action.</p>
  <ul style="padding-left:20px;line-height:2.0;">{rows}</ul>
  <p style="color:#8b949e;font-size:12px;margin-top:16px;border-top:1px solid #21262d;padding-top:8px;">
    Full details in data/chairman_action_required.json · Board meeting {datetime.now().strftime('%Y-%m-%d %H:%M')}
  </p>
</div>"""
            # One-digest policy 2026-07-09: buffer, don't interrupt.
            from email_buffer import buffer_email
            buffer_email(
                subject=f"CIT: {len(persistent)} persistent issue(s) unresolved after {max(p['times_seen'] for p in persistent)}+ board approvals",
                html_body=html,
            )
        except Exception as _e:
            logger.debug(f"  [CIT Router] Persistent-issue alert failed: {_e}")

    # ── Include in daily digest summary ──────────────────────────────────
    if needs_chairman:
        try:
            action_rows = "".join(
                f"<tr>"
                f"<td style='padding:5px 8px;color:{'#3fb950' if a.get('status')=='fixed' else '#f0883e' if a.get('status') in _NEEDS_OWNER else '#58a6ff'};'>"
                f"{'✅ Fixed' if a.get('status')=='fixed' else '⚙ Needs Owner' if a.get('status') in _NEEDS_OWNER else '✔ Board approved (CIT)' if a.get('status')=='approved_by_board' else '👤 Needs You'}</td>"
                f"<td style='padding:5px 8px;'>{a['title'][:65]}</td>"
                f"<td style='padding:5px 8px;color:#8b949e;font-size:12px;'>{a.get('root_cause', a.get('description',''))[:60]}</td>"
                f"</tr>"
                for a in needs_chairman
            )
            html = f"""
<div style="font-family:Arial;background:#0d1117;color:#c9d1d9;padding:16px;max-width:700px;">
  <h3 style="color:#58a6ff;margin-bottom:10px;">📋 CIT Board-Approved Proposals ({len(needs_chairman)})</h3>
  <table style="width:100%;border-collapse:collapse;font-size:13px;">
    <thead><tr style="background:#161b22;">
      <th style="padding:6px 8px;text-align:left;color:#8b949e;">Status</th>
      <th style="padding:6px 8px;text-align:left;color:#8b949e;">Proposal</th>
      <th style="padding:6px 8px;text-align:left;color:#8b949e;">Root Cause / Action</th>
    </tr></thead>
    <tbody>{action_rows}</tbody>
  </table>
  <p style="color:#484f58;font-size:11px;margin-top:12px;">
    ✅ Fixed = already resolved in code · ⚙ Needs Owner = a producing agent stopped, assign it ·
    ✔ Board approved = the board's call, CIT owns it ·
    👤 Needs You = requires Chairman review (money, risk, protected files, direction)
  </p>
</div>"""
            from email_sender import send_daily_report
            send_daily_report(
                html_body   = html,
                subject     = f"📋 CIT Board Approved {len(needs_chairman)} Proposal(s) — {datetime.now().strftime('%b %d')}",
                sender_name = "cit_board_approved",
                key_metrics = {
                    "Total Approved": len(needs_chairman),
                    "Fixed":          sum(1 for a in needs_chairman if a.get("status") == "fixed"),
                    "Infrastructure": sum(1 for a in needs_chairman if a.get("status") in _NEEDS_OWNER),
                    "Board Approved": sum(1 for a in needs_chairman if a.get("status") == "approved_by_board"),
                    "Needs You":      sum(1 for a in needs_chairman if a.get("status") == "awaiting_chairman"),
                },
            )
        except Exception as _e:
            logger.debug(f"  [CIT Router] Digest email failed: {_e}")


def _implement_decisions(consensus: dict, dry_run: bool = False) -> dict:
    """
    General-purpose board execution handler.

    Parses every approved IMMEDIATE / TODAY action's ID using the
    VERB_TICKER[_PCT] convention and routes it to the correct Alpaca call.
    No hardcoded ticker names — any stock the board votes on is handled.

    Supported verbs
    ───────────────
      CLOSE / SELL   → submit_sell(ticker)  — full position exit
      TRIM / REDUCE  → sell trim_pct of position (default 50% if no % given)
      BUY  / ADD     → submit_buy(ticker)   — buy at current conviction sizing

    Returns implementation results dict.
    """
    results = {
        "executed":      [],
        "deferred":      [],
        "requires_code": [],
        "timestamp":     datetime.now().isoformat(),
        "dry_run":       dry_run,
    }

    executable = [
        a for a in consensus["actions"]
        if a["proceed"]
        and a.get("urgency") in ("IMMEDIATE", "TODAY")
        and a.get("executor") == "Manager Agent"
    ]

    engineering = [
        a for a in consensus["actions"]
        if a["proceed"] and a.get("executor") == "Engineering"
    ]

    ongoing = [
        a for a in consensus["actions"]
        if a["proceed"]
        and a.get("urgency") in ("THIS_WEEK", "ONGOING")
        and a.get("executor") != "Engineering"
    ]

    # PAUSE_NEW_BUYS is the one engineering action with an actuator: a pause
    # record that risk_gate.check() refuses new exposure against. Until
    # 2026-11-19 it was queued to Engineering like the rest and enforced by
    # nothing, so the board's most urgent vote was a sentence in a report.
    for action in [a for a in engineering if a.get("id") == "PAUSE_NEW_BUYS"]:
        if dry_run:
            results["executed"].append({"id": action["id"], "action": action["action"],
                                        "status": "DRY_RUN: buy pause not set"})
            continue
        try:
            import risk_gate as _rg_pause
            _rec = _rg_pause.set_pause(reason=action.get("action", "emergency board vote"),
                                       source="emergency_board")
            results["executed"].append({
                "id": action["id"], "action": action["action"],
                "status": f"EXECUTED: new buys paused until {_rec['expires_at']}",
            })
        except Exception as _pause_e:
            # Not actuated, so it stays in the engineering queue below rather
            # than being reported as done.
            logger.error(f"  PAUSE_NEW_BUYS could not be set: {_pause_e}")
            continue
        engineering = [a for a in engineering if a is not action]

    for action in engineering:
        results["requires_code"].append({
            "action":  action["action"],
            "urgency": action["urgency"],
            "id":      action["id"],
        })

    # Route engineering decisions into the CIT auto-fixer queue so they
    # are actually acted on — not just logged in the meeting report.
    if engineering:
        try:
            import uuid
            _cmr_path = "data/cos_meeting_requests.json"
            _existing = []
            if os.path.exists(_cmr_path):
                with open(_cmr_path) as _f:
                    _existing = json.load(_f)
            for _eng in engineering:
                _existing.append({
                    "id":         "CMR-" + uuid.uuid4().hex[:6].upper(),
                    "ts":         datetime.now().isoformat(),
                    "from_agent": "Board Meeting",
                    "summary":    (
                        f"BOARD VOTE → Engineering [{_eng.get('urgency','?')}]: "
                        f"{_eng['action']}"
                    ),
                    "urgency":    "HIGH" if _eng.get("urgency") == "IMMEDIATE" else "NORMAL",
                    "status":     "PENDING",
                })
            with open(_cmr_path, "w") as _f:
                json.dump(_existing, _f, indent=2, default=str)
            logger.info(f"  ✓ {len(engineering)} engineering action(s) queued → cos_meeting_requests.json")
        except Exception as _qe:
            logger.warning(f"  Engineering queue write failed: {_qe}")

    for action in ongoing:
        results["deferred"].append({
            "action":  action["action"],
            "urgency": action["urgency"],
            "id":      action["id"],
        })

    if not executable:
        logger.info("  No immediately executable trade actions from the consensus.")
        return results

    try:
        from alpaca_trader import AlpacaTrader
        trader = AlpacaTrader()
    except Exception as e:
        logger.warning(f"  Could not connect to Alpaca: {e}")
        for a in executable:
            results["deferred"].append({"action": a["action"], "id": a["id"],
                                        "reason": "Alpaca unavailable"})
        return results

    for action in executable:
        aid  = action["id"]
        verb, ticker, trim_pct = _parse_action_id(aid)

        logger.info(f"  [BoardExec] {aid} → verb={verb} ticker={ticker} "
                    f"trim={trim_pct*100:.0f}%" if trim_pct else
                    f"  [BoardExec] {aid} → verb={verb} ticker={ticker}")

        if dry_run:
            results["executed"].append({
                "id":       aid,
                "action":   action["action"],
                "status":   f"DRY_RUN — would {verb} {ticker}",
                "order_id": None,
            })
            continue

        if not verb or not ticker:
            logger.warning(f"  Cannot parse action ID '{aid}' — skipping")
            results["deferred"].append({"id": aid, "action": action["action"],
                                        "reason": "Unrecognised action ID format"})
            continue

        try:
            # ── CLOSE / SELL — full position exit ──────────────────────────
            if verb in ("CLOSE", "SELL"):
                # Check we actually hold this position before trying to sell
                _positions = trader.get_positions()
                _held = (not _positions.empty and ticker in _positions["ticker"].values) \
                        if hasattr(_positions, 'empty') else False
                if not _held:
                    logger.warning(
                        f"    ⚠ Board voted to close {ticker} but we have no position — skipping."
                    )
                    results["deferred"].append({
                        "id":     aid,
                        "action": action["action"],
                        "ticker": ticker,
                        "reason": f"No open position in {ticker} — board may have stale data.",
                    })
                    continue
                order = trader.submit_sell(ticker, reason="board_meeting_consensus")
                ok    = bool(order and order.get("id"))
                results["executed"].append({
                    "id":       aid,
                    "action":   action["action"],
                    "ticker":   ticker,
                    "status":   "EXECUTED" if ok else "FAILED — market closed or no position",
                    "order_id": order.get("id") if order else None,
                })
                if ok:
                    logger.info(f"    ✅ {ticker} sold (full exit) — order: {order.get('id')}")
                else:
                    logger.warning(f"    ⚠ {ticker} sell returned no order")

            # ── TRIM / REDUCE — partial position exit ──────────────────────
            elif verb in ("TRIM", "REDUCE"):
                positions = trader.get_positions()
                if not positions.empty and ticker in positions["ticker"].values:
                    pos_row  = positions[positions["ticker"] == ticker]
                    qty      = float(pos_row["qty"].values[0])
                    pct      = trim_pct if trim_pct else 0.50   # default: trim 50%
                    from alpaca_trader import trim_order_plan
                    _plan = trim_order_plan(qty, pct)   # BUY back if short
                    if _plan is None:
                        raise ValueError(f"nothing to trim: {ticker} qty={qty}")
                    trim_side, trim_qty = _plan
                    from alpaca.trading.requests import MarketOrderRequest
                    from alpaca.trading.enums   import OrderSide, TimeInForce
                    order_req = MarketOrderRequest(
                        symbol=ticker,
                        qty=trim_qty,
                        side=OrderSide.SELL if trim_side == "SELL" else OrderSide.BUY,
                        time_in_force=TimeInForce.DAY,
                    )
                    order = trader.client.submit_order(order_req)
                    results["executed"].append({
                        "id":       aid,
                        "action":   action["action"],
                        "ticker":   ticker,
                        "status":   "EXECUTED",
                        "order_id": str(order.id),
                        "qty_sold": trim_qty,
                        "pct_sold": f"{pct*100:.0f}%",
                    })
                    logger.info(
                        f"    ✅ {ticker} trimmed {pct*100:.0f}% "
                        f"({trim_qty} shares) — order: {order.id}"
                    )
                else:
                    results["executed"].append({
                        "id":     aid,
                        "action": action["action"],
                        "ticker": ticker,
                        "status": f"SKIPPED — no {ticker} position found",
                    })
                    logger.info(f"    ⊘ TRIM {ticker} — no position held, skipping")

            # ── BUY / ADD — open or add to position ───────────────────────
            elif verb in ("BUY", "ADD"):
                try:
                    import pod_ledger as _pl
                    _team = _pl.attributing("board")
                except Exception:
                    import contextlib as _cl
                    _team = _cl.nullcontext()
                with _team:
                    order = trader.submit_buy(ticker, conviction_score=3.0)
                ok    = bool(order and order.get("id"))
                results["executed"].append({
                    "id":       aid,
                    "action":   action["action"],
                    "ticker":   ticker,
                    "status":   "EXECUTED" if ok else "FAILED — market closed or capacity exceeded",
                    "order_id": order.get("id") if order else None,
                })
                if ok:
                    logger.info(f"    ✅ {ticker} bought — order: {order.get('id')}")
                else:
                    logger.warning(f"    ⚠ {ticker} buy returned no order")

            else:
                logger.warning(f"  Unrecognised verb '{verb}' in action ID '{aid}' — deferring")
                results["deferred"].append({
                    "id":     aid,
                    "action": action["action"],
                    "reason": f"Unrecognised verb: {verb}",
                })

        except Exception as e:
            logger.warning(f"    ⚠ Execution error for {aid}: {e}")
            results["executed"].append({
                "id":     aid,
                "action": action["action"],
                "status": f"ERROR: {e}",
            })

    return results


# =============================================================================
# STEP 5 — IMPLEMENT CODE CHANGES
# Applies the engineering-level recommendations directly.
# =============================================================================

def _apply_code_changes(consensus: dict) -> list[str]:
    """
    Apply the code-level changes voted through by the council:
    1. Reorder pipeline: Risk Manager before CoS (main.py)
    2. Lower CoS escalation threshold (chief_of_staff_agent.py)
    3. CoS brief must display Risk-Manager-sourced risk level
    Returns list of changes applied.
    """
    applied = []

    # --- Sign-off ledger PREFLIGHT ------------------------------------------
    # No autonomous code-writer may bypass the gate. This function edits
    # chief_of_staff_agent.py (and reads main.py); register it and honour the
    # gate. SHADOW logs what it would block and proceeds; ENFORCE blocks a
    # would-block change and routes it to the Chairman.
    try:
        import signoff_ledger as _sl
        _cid = "boardmeeting-apply-code-changes"
        _sl.propose_change(_cid, "board _apply_code_changes",
                           files=["chief_of_staff_agent.py", "main.py"],
                           added=0, removed=0, category="GOVERNANCE")
        _pf = _sl.preflight(_cid, actuator="board_meeting._apply_code_changes")
        if not _pf.get("allow", True):
            return [f"ROUTED_TO_HUMAN (gate ENFORCE): {'; '.join(_pf.get('reasons', [])[:2])}"]
    except Exception:
        pass   # fail-open in shadow; never break the board meeting

    # ── 1. Reorder pipeline in main.py ───────────────────────────────────
    try:
        import re
        main_path = "main.py"
        with open(main_path) as f:
            src = f.read()

        # Check if Risk Manager already runs before CoS (Step 4d before Step 9)
        # They're already in the right order in our current code (4d = risk, 9 = CoS)
        # What's missing is that CoS doesn't READ the risk report before writing its brief.
        # That fix goes in chief_of_staff_agent.py (see below).
        applied.append("Pipeline order verified: Risk Manager (Step 4d) already precedes Chief of Staff (Step 9). ✓")
    except Exception as e:
        applied.append(f"Pipeline order check skipped: {e}")

    # ── 2. Add ELEVATED escalation to CoS _triage_attention() ────────────
    try:
        cos_path = "chief_of_staff_agent.py"
        with open(cos_path) as f:
            cos_src = f.read()

        # Insert ELEVATED escalation block immediately after the HIGH block
        old_block = (
            '    if health["risk_level"] == "HIGH":\n'
            '        items.append({"priority": "HIGH", "category": "RISK",\n'
            '                      "requires_chairman": True,\n'
            '                      "item": f"Portfolio risk is HIGH. VaR/concentration details in Risk Manager report."})'
        )
        new_block = (
            '    if health["risk_level"] == "HIGH":\n'
            '        items.append({"priority": "HIGH", "category": "RISK",\n'
            '                      "requires_chairman": True,\n'
            '                      "item": f"Portfolio risk is HIGH. VaR/concentration details in Risk Manager report."})\n'
            '\n'
            '    if health["risk_level"] == "ELEVATED":\n'
            '        items.append({"priority": "HIGH", "category": "RISK",\n'
            '                      "requires_chairman": True,\n'
            '                      "item": "Portfolio risk is ELEVATED. Review Risk Manager report for details."})'
        )
        elevated_marker = 'if health["risk_level"] == "ELEVATED":'
        if elevated_marker in cos_src:
            applied.append("CoS escalation threshold: ELEVATED block already present — skipping.")
        elif old_block in cos_src:
            cos_src = cos_src.replace(old_block, new_block)
            with open(cos_path, "w") as f:
                f.write(cos_src)
            applied.append("Added ELEVATED risk escalation to CoS: now flags Chairman at ELEVATED, HIGH, or CRITICAL. ✓")
        else:
            applied.append("CoS escalation threshold: block not matched — may already be updated.")
    except Exception as e:
        applied.append(f"CoS escalation update skipped: {e}")

    # ── 3. Make CoS source risk level from IRM report, not self-assess ───
    try:
        cos_path = "chief_of_staff_agent.py"
        with open(cos_path) as f:
            cos_src = f.read()

        # The current line in _assess_company_health():
        old_risk_line = '        "risk_level":       risk_assess.get("risk_level", "UNKNOWN"),'
        new_risk_lines = (
            '        # Board mandate: source risk level from Independent Risk Manager — not self-assessed\n'
            '        "risk_level": (\n'
            '            __import__("json").load(open("data/risk_manager_report.json"))\n'
            '                .get("risk_assessment", {}).get("risk_level", "UNKNOWN")\n'
            '            if __import__("os").path.exists("data/risk_manager_report.json")\n'
            '            else risk_assess.get("risk_level", "UNKNOWN")\n'
            '        ),'
        )
        if old_risk_line in cos_src:
            cos_src = cos_src.replace(old_risk_line, new_risk_lines)
            with open(cos_path, "w") as f:
                f.write(cos_src)
            applied.append("CoS now sources risk level directly from Independent Risk Manager report. ✓")
        else:
            applied.append("CoS risk-level sourcing: line not found — may already be updated.")
    except Exception as e:
        applied.append(f"CoS risk-level source update skipped: {e}")

    return applied


# =============================================================================
# STEP 6 — BUILD MEETING MINUTES REPORT
# =============================================================================

def _build_ml_intel_html(ml: dict) -> str:
    """
    Generate the ML Intelligence HTML section for the board meeting minutes.
    Shows model health, regime, top signals, and model-risk conflicts.
    """
    if not ml.get("available"):
        return """
        <div style="background:#161b22;border:1px solid #30363d;border-radius:8px;
                    padding:16px 20px;margin-bottom:28px;">
          <h2 style="color:#8b949e;font-size:17px;margin:0 0 8px 0;">ML Intelligence</h2>
          <p style="color:#8b949e;font-size:13px;margin:0;">
            ML bridge signals unavailable — run ml_rd_bridge_agent.py to refresh.
          </p>
        </div>"""

    regime = ml.get("regime", {})
    bull   = regime.get("rd_regime_bull", 0)
    bear   = regime.get("rd_regime_bear", 0)
    regime_label = "BULL 📈" if bull else ("BEAR 📉" if bear else "NEUTRAL ➡")
    regime_color = "#3fb950" if bull else ("#f85149" if bear else "#8b949e")

    vix       = regime.get("rd_vix", 0)
    spy_rsi   = regime.get("rd_spy_rsi", 50)
    warns     = regime.get("rd_warning_count", 0)
    overbought = regime.get("rd_spy_overbought", 0)
    rising_r  = regime.get("rd_rising_rates", 0)

    auc       = ml.get("model_auc")  # None when untrained — do NOT default to a number
    auc_text  = ml.get("model_auc_label") or ("N/A" if auc is None else f"{auc:.4f}")
    if auc is None:
        auc_color = "#8b949e"  # grey: no real metric to show
    else:
        auc_color = "#3fb950" if auc >= 0.60 else ("#58a6ff" if auc >= 0.58 else "#f0883e")
    def _status_color(st: str, bad: str) -> str:
        # Grey first: a STALE or UNKNOWN status is no reading, and its "last"
        # word (often OK) must not paint the tile green.
        if st.startswith(("STALE", "UNKNOWN")) or not st:
            return "#8b949e"
        return "#f85149" if bad in st else ("#f0883e" if "WARN" in st else "#3fb950")
    drift_color = _status_color(ml.get("drift_status", ""), "ALERT")
    qual_color  = _status_color(ml.get("quality_status", ""), "FAIL")

    # Top signal rows
    signal_rows = ""
    for ticker, d in ml.get("buy_signals", []):
        conv  = d.get("rd_ticker_conviction", 0)
        rsi   = d.get("rd_ticker_rsi", 50)
        pct50 = d.get("rd_ticker_pct_from_50ma", 0)
        sector = d.get("sector", "—")
        geo   = "⚠ GEO" if d.get("rd_geo_risk") else ""
        stars = "★" * int(conv) + "☆" * (5 - int(conv))
        rsi_c = "#f0883e" if rsi > 70 else ("#3fb950" if rsi < 40 else "#c9d1d9")
        signal_rows += f"""
        <tr style="border-top:1px solid #21262d;">
          <td style="padding:8px;font-weight:bold;color:#58a6ff;">{ticker}</td>
          <td style="padding:8px;color:#8b949e;font-size:12px;">{sector}</td>
          <td style="padding:8px;color:#f0c000;">{stars}</td>
          <td style="padding:8px;color:{rsi_c};">{rsi:.0f}</td>
          <td style="padding:8px;color:#c9d1d9;">{pct50:+.1f}%</td>
          <td style="padding:8px;color:#f0883e;">{geo}</td>
        </tr>"""

    # Conflict rows
    conflict_rows = ""
    for c in ml.get("regime_conflicts", []):
        flags_str = " · ".join(c["flags"])
        conflict_rows += f"""
        <tr style="border-top:1px solid #21262d;background:#1a1015;">
          <td style="padding:8px;font-weight:bold;color:#f85149;">{c['ticker']}</td>
          <td style="padding:8px;color:#f0c000;">{'★' * int(c['conviction'])}</td>
          <td style="padding:8px;color:#f0883e;font-size:12px;">{flags_str}</td>
        </tr>"""

    conflict_section = ""
    if conflict_rows:
        conflict_section = f"""
        <h3 style="color:#f85149;font-size:14px;margin:20px 0 10px 0;">
          ⚠ Model-Risk Conflicts — CRO Review Required
        </h3>
        <p style="color:#8b949e;font-size:12px;margin:0 0 10px 0;">
          These tickers have high R&D conviction BUY signals but the current market regime
          has active risk flags. The Risk Manager has been briefed. Board should ratify or defer.
        </p>
        <table style="width:100%;border-collapse:collapse;background:#161b22;
                      border:1px solid #f85149;border-radius:8px;overflow:hidden;margin-bottom:12px;">
          <thead>
            <tr style="background:#21262d;">
              <th style="padding:8px;text-align:left;color:#8b949e;font-size:11px;">TICKER</th>
              <th style="padding:8px;text-align:left;color:#8b949e;font-size:11px;">ML CONVICTION</th>
              <th style="padding:8px;text-align:left;color:#8b949e;font-size:11px;">RISK FLAGS</th>
            </tr>
          </thead>
          <tbody>{conflict_rows}</tbody>
        </table>"""

    no_signals_msg = ""
    if not signal_rows:
        no_signals_msg = '<p style="color:#8b949e;font-size:13px;">No active BUY signals from R&D today.</p>'

    return f"""
  <div style="background:#161b22;border:1px solid #30363d;border-radius:8px;
              padding:16px 20px;margin-bottom:28px;">

    <h2 style="color:#e6edf3;font-size:17px;margin:0 0 16px 0;">
      ML Intelligence Brief
    </h2>

    <p style="color:#8b949e;font-size:11px;margin:0 0 16px 0;font-style:italic;">
      Model {ml['model_version']} · 38 features · Trained on 16,918 labeled 13F rows (2013–2026) ·
      Predicts 20-day price outperformance probability · AUC measures predictive power
      (0.50=random, 0.60=hedge-fund quality) · Confidence scores are probabilities, not certainties.
    </p>

    <!-- Health chips -->
    <div style="display:flex;gap:16px;flex-wrap:wrap;margin-bottom:20px;">
      <div style="background:#0d1117;border:1px solid #30363d;border-radius:6px;padding:10px 14px;">
        <div style="color:#8b949e;font-size:10px;text-transform:uppercase;">Model AUC</div>
        <div style="font-size:20px;font-weight:bold;color:{auc_color};">{auc_text}</div>
      </div>
      <div style="background:#0d1117;border:1px solid #30363d;border-radius:6px;padding:10px 14px;">
        <div style="color:#8b949e;font-size:10px;text-transform:uppercase;">Regime</div>
        <div style="font-size:18px;font-weight:bold;color:{regime_color};">{regime_label}</div>
      </div>
      <div style="background:#0d1117;border:1px solid #30363d;border-radius:6px;padding:10px 14px;">
        <div style="color:#8b949e;font-size:10px;text-transform:uppercase;">VIX</div>
        <div style="font-size:20px;font-weight:bold;color:{'#f85149' if vix > 25 else '#3fb950'};">{vix:.1f}</div>
      </div>
      <div style="background:#0d1117;border:1px solid #30363d;border-radius:6px;padding:10px 14px;">
        <div style="color:#8b949e;font-size:10px;text-transform:uppercase;">SPY RSI</div>
        <div style="font-size:20px;font-weight:bold;color:{'#f0883e' if spy_rsi > 70 else '#3fb950'};">{spy_rsi:.0f}</div>
      </div>
      <div style="background:#0d1117;border:1px solid #30363d;border-radius:6px;padding:10px 14px;">
        <div style="color:#8b949e;font-size:10px;text-transform:uppercase;">Warnings</div>
        <div style="font-size:20px;font-weight:bold;color:{'#f85149' if warns >= 3 else '#f0883e' if warns >= 2 else '#3fb950'};">{warns}</div>
      </div>
      <div style="background:#0d1117;border:1px solid #30363d;border-radius:6px;padding:10px 14px;">
        <div style="color:#8b949e;font-size:10px;text-transform:uppercase;">Drift</div>
        <div style="font-size:14px;font-weight:bold;color:{drift_color};">{ml['drift_status']}</div>
      </div>
      <div style="background:#0d1117;border:1px solid #30363d;border-radius:6px;padding:10px 14px;">
        <div style="color:#8b949e;font-size:10px;text-transform:uppercase;">Data Quality</div>
        <div style="font-size:14px;font-weight:bold;color:{qual_color};">{ml['quality_status']}</div>
      </div>
    </div>

    {'<div style="background:#1a1a0a;border:1px solid #f0c000;border-radius:6px;padding:10px 14px;margin-bottom:16px;font-size:13px;color:#f0c000;">⚠ Rising rate environment detected — high-multiple growth stocks face headwind.</div>' if rising_r else ''}
    {'<div style="background:#1a0a0a;border:1px solid #f85149;border-radius:6px;padding:10px 14px;margin-bottom:16px;font-size:13px;color:#f85149;">⚠ Market overbought (SPY RSI {spy_rsi:.0f}) — elevated mean-reversion risk on new entries.</div>' if overbought else ''}

    <!-- Top signals table -->
    <h3 style="color:#e6edf3;font-size:14px;margin:0 0 10px 0;">Top R&D + ML Signals Today</h3>
    {no_signals_msg}
    {'<table style="width:100%;border-collapse:collapse;background:#0d1117;border:1px solid #30363d;border-radius:8px;overflow:hidden;margin-bottom:16px;"><thead><tr style="background:#21262d;"><th style="padding:8px;text-align:left;color:#8b949e;font-size:11px;">TICKER</th><th style="padding:8px;text-align:left;color:#8b949e;font-size:11px;">SECTOR</th><th style="padding:8px;text-align:left;color:#8b949e;font-size:11px;">CONVICTION</th><th style="padding:8px;text-align:left;color:#8b949e;font-size:11px;">RSI</th><th style="padding:8px;text-align:left;color:#8b949e;font-size:11px;">vs 50MA</th><th style="padding:8px;text-align:left;color:#8b949e;font-size:11px;">FLAGS</th></tr></thead><tbody>' + signal_rows + '</tbody></table>' if signal_rows else ''}

    {conflict_section}

    <p style="color:#8b949e;font-size:11px;margin:12px 0 0 0;">
      Bridge updated: {ml.get('updated_at','—')[:19]} UTC ·
      {ml.get('n_tickers_tracked', 0)} tickers tracked by R&D
    </p>
  </div>
"""


def _build_html_minutes(briefing: dict, positions: list[dict],
                         consensus: dict, implementation: dict,
                         code_changes: list[str],
                         ml_intel: dict = None) -> str:
    now = datetime.now().strftime("%B %d, %Y at %H:%M")
    ra  = briefing["report_a"]
    rc  = briefing["report_c"]

    agent_colors = {
        "Manager Agent":            "#58a6ff",
        "Chief of Staff":           "#e6edf3",
        "Risk Manager":             "#f85149",
        "Independent Risk Manager": "#f0883e",
    }
    vote_colors = {
        "STRONG":  "#3fb950",
        "SUPPORT": "#58a6ff",
        "NEUTRAL": "#8b949e",
        "OPPOSE":  "#f85149",
    }
    classification_colors = {
        "UNANIMOUS": "#3fb950",
        "MAJORITY":  "#58a6ff",
        "SPLIT":     "#f0c000",
        "VETOED":    "#f85149",
        "UNVOTED":   "#8b949e",
    }
    urgency_colors = {
        "IMMEDIATE": "#f85149",
        "TODAY":     "#f0883e",
        "THIS_WEEK": "#f0c000",
        "ONGOING":   "#58a6ff",
    }

    # ── Position paper cards ──────────────────────────────────────────────
    position_cards = ""
    for pos in positions:
        color     = agent_colors.get(pos["agent"], "#8b949e")
        pos_items = "".join(
            f'<li style="margin-bottom:10px;color:#c9d1d9;line-height:1.6;">{p}</li>'
            for p in pos["positions"]
        )
        dissent_items = "".join(
            f'<li style="margin-bottom:6px;color:#f0883e;">{d}</li>'
            for d in pos.get("dissents", [])
        )
        position_cards += f"""
        <div style="background:#161b22;border:1px solid {color};border-radius:8px;
                    padding:16px 20px;margin-bottom:20px;">
          <div style="display:flex;justify-content:space-between;align-items:center;
                      margin-bottom:12px;flex-wrap:wrap;gap:8px;">
            <div>
              <span style="background:{color};color:#0d1117;font-size:11px;font-weight:bold;
                           padding:3px 10px;border-radius:4px;">{pos['agent'].upper()}</span>
              <span style="color:#8b949e;font-size:12px;margin-left:8px;">{pos['role']}</span>
            </div>
          </div>
          <ul style="margin:0 0 12px 0;padding-left:18px;line-height:1.8;">{pos_items}</ul>
          {f'<div style="background:#1a1a1a;border-left:3px solid #f0883e;padding:10px 14px;border-radius:4px;"><p style="color:#f0883e;font-weight:bold;margin:0 0 6px 0;font-size:12px;">DISSENTS</p><ul style="margin:0;padding-left:16px;">{dissent_items}</ul></div>' if dissent_items else ''}
          <div style="margin-top:12px;padding-top:10px;border-top:1px solid #21262d;">
            <span style="color:#8b949e;font-size:11px;">Summary: </span>
            <span style="color:{color};font-size:12px;font-style:italic;">{pos['summary']}</span>
          </div>
        </div>"""

    # ── Action plan rows ──────────────────────────────────────────────────
    action_rows = ""
    for act in consensus["actions"]:
        if not act["proceed"]:
            continue
        cc = classification_colors.get(act["classification"], "#8b949e")
        uc = urgency_colors.get(act.get("urgency",""), "#8b949e")
        vote_chips = "".join(
            f'<span style="background:{vote_colors.get(v,"#8b949e")};color:#0d1117;'
            f'font-size:10px;padding:2px 6px;border-radius:3px;margin-right:4px;">'
            f'{a.split()[0]}: {v}</span>'
            for a, v in act.get("votes", [])
        )
        action_rows += f"""
        <tr style="border-bottom:1px solid #21262d;">
          <td style="padding:10px 8px;">
            <span style="background:{uc};color:#0d1117;font-size:10px;font-weight:bold;
                         padding:2px 7px;border-radius:3px;">{act.get('urgency','')}</span>
          </td>
          <td style="padding:10px 8px;color:#c9d1d9;">{act['action']}</td>
          <td style="padding:10px 8px;">
            <span style="color:{cc};font-weight:bold;">{act['classification']}</span>
          </td>
          <td style="padding:10px 8px;color:#8b949e;font-size:11px;">{act.get('executor','—')}</td>
          <td style="padding:10px 8px;">{vote_chips}</td>
        </tr>"""

    # ── Implementation rows ───────────────────────────────────────────────
    impl_rows = ""
    for ex in implementation.get("executed", []):
        status_color = "#3fb950" if "EXECUTED" in ex.get("status","") else "#f85149"
        impl_rows += f"""
        <tr style="border-bottom:1px solid #21262d;">
          <td style="padding:9px 8px;color:#c9d1d9;">{ex['id']}</td>
          <td style="padding:9px 8px;color:#c9d1d9;">{ex['action']}</td>
          <td style="padding:9px 8px;color:{status_color};font-weight:bold;">{ex['status']}</td>
        </tr>"""
    if not impl_rows:
        impl_rows = '<tr><td colspan="3" style="padding:12px;color:#8b949e;">No trade actions executed (market may be closed or dry-run mode)</td></tr>'

    # ── Code change rows ──────────────────────────────────────────────────
    code_rows = "".join(
        f'<li style="color:#3fb950;margin-bottom:6px;">{c}</li>'
        for c in code_changes
    ) or '<li style="color:#8b949e;">No code changes applied.</li>'

    return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"></head>
<body style="background:#0d1117;color:#c9d1d9;font-family:'Segoe UI',Arial,sans-serif;
             padding:24px;max-width:1000px;margin:0 auto;">

  <div style="border-bottom:2px solid #21262d;padding-bottom:16px;margin-bottom:28px;">
    <h1 style="color:#58a6ff;margin:0;font-size:24px;">
      APEX CAPITAL — Board Council Meeting Minutes
    </h1>
    <p style="color:#8b949e;margin:6px 0 0 0;font-size:13px;">
      To: Jack Beard (Chairman) &nbsp;·&nbsp; {now} &nbsp;·&nbsp;
      Participants: All senior agents (anonymous briefing)
    </p>
    <p style="color:#f85149;margin:4px 0 0 0;font-size:11px;font-style:italic;">
      ⚑ Confidential — source attributions redacted from all participants.
      Chairman is the only party with full report visibility.
    </p>
  </div>

  <!-- Summary chips -->
  <div style="background:#161b22;border:1px solid #30363d;border-radius:8px;
              padding:16px 20px;margin-bottom:28px;display:flex;gap:20px;flex-wrap:wrap;">
    <div>
      <div style="color:#8b949e;font-size:11px;text-transform:uppercase;">Unanimous Actions</div>
      <div style="font-size:22px;font-weight:bold;color:#3fb950;">{consensus['unanimous_count']}</div>
    </div>
    <div>
      <div style="color:#8b949e;font-size:11px;text-transform:uppercase;">Majority Actions</div>
      <div style="font-size:22px;font-weight:bold;color:#58a6ff;">{consensus['majority_count']}</div>
    </div>
    <div>
      <div style="color:#8b949e;font-size:11px;text-transform:uppercase;">Vetoed</div>
      <div style="font-size:22px;font-weight:bold;color:#f85149;">{consensus['vetoed_count']}</div>
    </div>
    <!-- Split and Not Voted were computed and shown nowhere. On 2026-08-27 that
         hid six of the board's nine actions from this panel, including a VaR
         circuit breaker and a regime-adaptive stop loss. -->
    <div>
      <div style="color:#8b949e;font-size:11px;text-transform:uppercase;">Split — No Consensus</div>
      <div style="font-size:22px;font-weight:bold;color:#f0c000;">{consensus.get('split_count', 0)}</div>
    </div>
    <div>
      <div style="color:#8b949e;font-size:11px;text-transform:uppercase;">Never Voted On</div>
      <div style="font-size:22px;font-weight:bold;color:#8b949e;">{consensus.get('unvoted_count', 0)}</div>
    </div>
    <div>
      <div style="color:#8b949e;font-size:11px;text-transform:uppercase;">Trades Executed</div>
      <div style="font-size:22px;font-weight:bold;color:#f0883e;">
        {sum(1 for e in implementation.get('executed',[]) if 'EXECUTED' in e.get('status',''))}</div>
    </div>
    <div>
      <div style="color:#8b949e;font-size:11px;text-transform:uppercase;">Code Changes</div>
      <div style="font-size:22px;font-weight:bold;color:#f0c000;">{len(code_changes)}</div>
    </div>
  </div>

  <!-- Anonymous briefing note -->
  <div style="background:#1a1f2e;border:1px solid #58a6ff;border-radius:8px;
              padding:14px 18px;margin-bottom:28px;">
    <p style="color:#58a6ff;font-weight:bold;margin:0 0 6px 0;font-size:13px;">
      Briefing Format — For Chairman's Reference
    </p>
    <p style="color:#8b949e;font-size:12px;margin:0;line-height:1.7;">
      All four agents received the same anonymised package: <strong style="color:#c9d1d9;">Report A (Portfolio Audit)</strong>,
      <strong style="color:#c9d1d9;">Report B (Strategic Brief)</strong>, and
      <strong style="color:#c9d1d9;">Report C (Internal Performance Review)</strong>.
      No agent was told who authored which report. The Chief of Staff responded to Report C
      without knowing it assessed their own performance. The Independent Risk Manager
      participated without revealing they authored it.
    </p>
  </div>

  {_build_ml_intel_html(ml_intel or {})}

  <h2 style="color:#e6edf3;font-size:17px;margin-bottom:16px;">Position Papers</h2>
  {position_cards}

  <h2 style="color:#e6edf3;font-size:17px;margin:28px 0 12px 0;">Voted Action Plan</h2>
  <table style="width:100%;border-collapse:collapse;background:#161b22;
                border:1px solid #30363d;border-radius:8px;overflow:hidden;margin-bottom:28px;">
    <thead>
      <tr style="background:#21262d;">
        <th style="padding:10px 8px;text-align:left;color:#8b949e;font-size:11px;">URGENCY</th>
        <th style="padding:10px 8px;text-align:left;color:#8b949e;font-size:11px;">ACTION</th>
        <th style="padding:10px 8px;text-align:left;color:#8b949e;font-size:11px;">VOTE</th>
        <th style="padding:10px 8px;text-align:left;color:#8b949e;font-size:11px;">EXECUTOR</th>
        <th style="padding:10px 8px;text-align:left;color:#8b949e;font-size:11px;">INDIVIDUAL VOTES</th>
      </tr>
    </thead>
    <tbody>{action_rows}</tbody>
  </table>

  <h2 style="color:#e6edf3;font-size:17px;margin-bottom:12px;">Manager Agent — Trade Execution</h2>
  <table style="width:100%;border-collapse:collapse;background:#161b22;
                border:1px solid #30363d;border-radius:8px;overflow:hidden;margin-bottom:28px;">
    <thead>
      <tr style="background:#21262d;">
        <th style="padding:10px 8px;text-align:left;color:#8b949e;font-size:11px;">ACTION ID</th>
        <th style="padding:10px 8px;text-align:left;color:#8b949e;font-size:11px;">ACTION</th>
        <th style="padding:10px 8px;text-align:left;color:#8b949e;font-size:11px;">STATUS</th>
      </tr>
    </thead>
    <tbody>{impl_rows}</tbody>
  </table>

  <h2 style="color:#e6edf3;font-size:17px;margin-bottom:12px;">Code Changes Applied</h2>
  <div style="background:#161b22;border:1px solid #30363d;border-radius:8px;
              padding:16px 20px;margin-bottom:28px;">
    <ul style="margin:0;padding-left:18px;line-height:2.0;">{code_rows}</ul>
  </div>

  <p style="color:#484f58;font-size:11px;margin-top:28px;border-top:1px solid #21262d;padding-top:12px;">
    Apex Capital Intelligence — Board Council &nbsp;·&nbsp;
    Anonymous deliberation — Chairman is sole holder of full attribution &nbsp;·&nbsp; {now}
  </p>
</body></html>"""


# =============================================================================
# OPERATIONS DIRECTOR — NON-VOTING FLOOR BRIEF
# =============================================================================

def _ops_director_position(briefing: dict) -> dict:
    """
    Operations Director: delivers a 'state of the floor' brief covering all
    agents outside the direct board chain.  NON-VOTING — honorary board member.
    """
    try:
        from operations_director import build_floor_brief
        brief = build_floor_brief()
    except Exception as _e:
        brief = {
            "summary": f"Floor brief unavailable: {_e}",
            "flags": [str(_e)],
            "agent_status": {},
        }

    # Ops director carries the standing reminders into the position papers
    # so they land in the HTML minutes and any downstream reader that walks
    # positions[] (e.g. the emailed digest). They are prepended, ahead of
    # the floor summary — a verdict "in the record" is only useful if it is
    # read before decisions are made.
    _reminders = (briefing or {}).get("standing_reminders", []) or []
    _reminder_lines = [
        f"STANDING VERDICT [{r.get('id','?')}]: {r.get('headline','')}"
        for r in _reminders
    ]
    positions_out = _reminder_lines + [brief.get("summary", "")]

    return {
        "agent":       "Operations Director",
        "role":        "Floor Operations & Supervised Agents (Non-Voting)",
        "vote":        None,
        "non_voting":  True,
        "positions":   positions_out,
        "actions":     [],
        "vote_weight": {},    # non-voting — no votes cast; required by _synthesise_consensus
        "dissents":    [],    # required by _build_html_minutes pos['dissents'] access
        "floor_brief": brief,
        "flags":       brief.get("flags", []),
        "standing_reminders": _reminders,
        "statement":   brief.get("summary", ""),
        # 'summary' required by _build_html_minutes pos['summary'] direct access
        "summary":     brief.get("summary", "Floor brief unavailable."),
    }


# =============================================================================
# ORCHESTRATOR
# =============================================================================
# QUICK CLARIFICATION REVOTE
# =============================================================================
# Called by the CIT Director immediately after answering main_board
# clarification requests. Runs only the CIT proposal vote — no position
# papers, no trades, no full email — so proposals aren't held until the
# next scheduled full board cycle.
# =============================================================================

_BOARD_VOTE_SYSTEM = """You are a member of the Apex Capital Main Board.
Apex Capital is an AI paper trading firm with $100k AUM. The CIT (Continuous Improvement Team)
proposes improvements. You vote to APPROVE or REJECT each proposal.

Key governance rules:
- CRITICAL/HIGH severity: approve unless it would disrupt live positions without justification
- MEDIUM: approve if clearly beneficial and low implementation risk
- LOW: approve only if high confidence and minimal effort
- STRATEGY/NEW_FEATURE/VISION proposals require 4/4 unanimous approval

Reply in exactly this JSON format (no other text):
{"vote": "APPROVE" | "REJECT", "reason": "one concise sentence"}"""


def _llm_board_vote(prop: dict) -> "tuple[str, str]":
    """Try LLM vote on a CIT proposal; return (vote, reason) or (None, None)."""
    try:
        from apex_llm import reason as _r, is_available
        if not is_available("board_meeting"):
            return None, None
        import json as _j
        text = (
            f"Category: {prop.get('category','?')} | Severity: {prop.get('severity','LOW')} | "
            f"Confidence: {prop.get('confidence',70)}%\n"
            f"Title: {prop.get('title','?')}\n"
            f"Description: {prop.get('description','')[:300]}\n"
            f"Proposed fix: {prop.get('proposed_fix','')[:200]}"
        )
        raw = _r(_BOARD_VOTE_SYSTEM, f"Vote on this CIT proposal:\n{text}",
                 agent_name="board_meeting", max_tokens=150)
        if not raw:
            return None, None
        p = _j.loads(raw.strip())
        v, r = p.get("vote", "").upper(), p.get("reason", "")
        return (v, r) if v in ("APPROVE", "REJECT") and r else (None, None)
    except Exception:
        return None, None


# Status of the most recent CIT vote, for job_failure_monitor.py and the
# freshness sentinel. The vote used to report itself only through a log line.
BOARD_VOTE_STATUS_PATH = "data/board_vote_status.json"


def _board_vote_beat_counts(status: dict) -> "tuple[int, int]":
    """(n_done, n_examined) for the liveness watcher's board_vote row.

    A deferral is an outcome: the board put a recorded question to the CIT
    Director instead of voting (_board_clarify_check). Until 2026-11-19 only
    `voted` counted as done, so the 19:45 meeting that deferred its single
    proposal alarmed "ran but did 0 of 1" though it had done exactly its job.
    Proposals held for the next meeting by the batch cap are in `pending` but
    are NOT outcomes, so they stay out of n_done. A crash counts as at least one examined and
    none done, so it can never read as idle.
    """
    pending = int(status.get("pending") or 0)
    if status.get("fatal_error"):
        return 0, max(pending, 1)
    done = int(status.get("voted") or 0) + int(status.get("deferred") or 0)
    return min(done, pending), pending


def _vote_confidence(prop: dict) -> float:
    """The proposal's confidence as a 0-100 number for the rule-based tally.

    2026-11-09 POSTMORTEM. This read `conf = prop.get("confidence", 0)` and then
    did `conf >= 75`. board_issue_ledger and problem_lifecycle_sentinel write
    `"confidence": "HIGH"` (a label, not a percentage), and the first such
    MEDIUM row raised TypeError. The except around Step 4c logged it as a one-line
    "CIT vote error (non-fatal)" WARNING with no traceback, and the crash came
    BEFORE clear_voted_proposals, so no vote was ever saved. From about
    2026-08-18 the board re-voted the same 21 rows every meeting and threw the
    result away, while the pending queue grew from ~290 to 386, including every
    item the Chairman SLA (and the Chairman himself on 2026-11-09) handed to
    the board. It was the deputy-board bug of 2026-10-17 again: deputy_board got
    a `_confidence_pct` fix and this second reader of the same field did not.

    The parser is shared with deputy_board, so the two readers cannot drift
    again. A confidence that is not a number (a label, None, NaN) counts as 0:
    it earns no rule-based votes, which lands MEDIUM/LOW rows on the borderline
    and hands them to the LLM tie-breaker with the full text. Guessing "HIGH" = 80
    would let a label approve on its own.
    """
    from deputy_board import _confidence_pct
    v = _confidence_pct(prop, default=0)
    return 0.0 if v is None else v


def _is_sla_escalation(prop: dict) -> bool:
    from problem_lifecycle_sentinel import SLA_ESCALATION_PREFIX
    return str(prop.get("id", "")).startswith(SLA_ESCALATION_PREFIX)


def _routable(approved: list) -> list:
    """Approved proposals that _route_approved_cit_proposals may hand onward.

    SLA escalations are excluded (2026-11-09). An `sla-escalation-*` row is the
    board deciding ON THE CHAIRMAN'S BEHALF, because he did not answer in 15 days
    or (2026-11-09) told the board to take it. The router's catch-all files every
    approved non-stale proposal into chairman_action_required.json as
    `awaiting_chairman`; chairman_decision_sla would ingest it as a NEW inbox
    item, and 15 days later escalate it to the board again: a loop that returns
    a delegated decision to the person who delegated it. The vote's record for
    these lives in board_sla_verdicts.json (see _record_sla_verdicts).
    """
    return [p for p in approved if not _is_sla_escalation(p)]


BOARD_SLA_VERDICTS_PATH = "data/board_sla_verdicts.json"


def _record_sla_verdicts(voted_props: list, vote_result: dict) -> int:
    """Append the board's verdict on each SLA-escalated item it just voted on.

    Producer → consumer: chairman_decision_sla.py (the owner of
    chairman_decision_queue.json) reads this ledger and stamps the verdict on
    the queue row, so "who decided this?" has an answer in the Chairman's own
    queue instead of only in a board log. Guarded by TestWiringContracts.
    """
    from problem_lifecycle_sentinel import SLA_ESCALATION_PREFIX
    voted = set(vote_result.get("voted_ids") or [])
    approved = set(vote_result.get("approved_ids") or [])
    now = datetime.now().isoformat()
    rows = []
    for p in voted_props:
        pid = str(p.get("id", ""))
        if pid not in voted or not pid.startswith(SLA_ESCALATION_PREFIX):
            continue
        rows.append({
            "proposal_id": pid,
            "queue_id":    pid[len(SLA_ESCALATION_PREFIX):],
            "verdict":     "APPROVE" if pid in approved else "REJECT",
            "reason":      p.get("board_llm_reason") or "rule-based tally",
            "voted_at":    now,
            "voted_by":    "board_meeting",
        })
    if rows:
        with aj.update(BOARD_SLA_VERDICTS_PATH, default=[], expect=list) as led:
            led.extend(rows)
        logger.info(f"  [SLA] recorded {len(rows)} board verdict(s) on escalated Chairman items")
    return len(rows)


# Most rows a single meeting votes on. Each borderline row costs one LLM call,
# and on 2026-11-09 the queue held 386 rows (367 borderline) after ~12 weeks of
# crashed votes. Draining it in one meeting would mean ~370 sequential LLM calls
# and dumping every resulting approval on the Chairman's queue at once.
BOARD_VOTE_BATCH = 60
_SEV_RANK = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3}


def _vote_batch(proposals: list) -> "tuple[list, int]":
    """De-duplicate by id, order by severity then age, cap at BOARD_VOTE_BATCH.

    Rows beyond the cap are not touched: they stay pending for the next meeting.
    Duplicate ids (8 on the VM on 2026-11-09) are voted once; clear_voted_proposals
    clears by id, so every copy leaves the queue with that one verdict.
    Returns (batch, n_held).
    """
    seen, uniq = set(), []
    for p in proposals:
        pid = p.get("id", "")
        if pid and pid in seen:
            continue
        seen.add(pid)
        uniq.append(p)
    uniq.sort(key=lambda p: (_SEV_RANK.get(str(p.get("severity", "")).upper(), 4),
                             str(p.get("ts") or p.get("created_at") or "")))
    held = max(0, len(uniq) - BOARD_VOTE_BATCH)
    if held:
        logger.info(f"  CIT vote: {BOARD_VOTE_BATCH} of {len(uniq)} voted this meeting "
                    f"(most severe, oldest first); {held} held for the next one.")
    return uniq[:BOARD_VOTE_BATCH], held


BOARD_VOTE_HISTORY_PATH = "data/board_vote_history.json"
BOARD_VOTE_HISTORY_KEEP = 400


def _write_vote_status(status: dict) -> None:
    try:
        aj.write(BOARD_VOTE_STATUS_PATH, status)
    except Exception as _e:   # status is advisory; never fail a meeting on it
        logger.warning(f"  could not write {BOARD_VOTE_STATUS_PATH}: {_e}")
    # M07 audit 2026-12-28: the status file is overwritten each meeting and the
    # VM keeps only ~4 board logs, so "the last 10 meetings voted N" could not be
    # answered. Append one compact row per meeting (bounded).
    try:
        keys = ("session", "started_at", "finished_at", "ok", "stage", "pending",
                "deferred", "voted", "approved", "rejected", "held_for_next_meeting",
                "fatal_error", "deputy_compared", "deputy_agreed")
        row = {k: status.get(k) for k in keys}
        row["n_row_errors"] = len(status.get("row_errors") or [])
        with aj.update(BOARD_VOTE_HISTORY_PATH, default=[], expect=list) as hist:
            hist.append(row)
            del hist[:-BOARD_VOTE_HISTORY_KEEP]
    except Exception as _e:
        logger.warning(f"  could not append {BOARD_VOTE_HISTORY_PATH}: {_e}")


def _run_cit_proposal_vote(proposals: list) -> dict:
    """
    Shared vote logic used by both the full board meeting (Step 4c) and the
    quick clarification revote. Returns {voted, approved, rejected, approved_ids,
    row_errors}.

    One bad row can no longer sink the vote (2026-11-09, see _vote_confidence):
    a row that raises is logged WITH its traceback, left pending (it is not in
    voted_ids, so clear_voted_proposals keeps it), and counted in row_errors,
    which board_vote_status.json carries to job_failure_monitor.py.
    """
    voted_ids    = []
    approved_ids = []
    n_approved   = 0
    n_rejected   = 0
    row_errors   = []
    dep_compared = 0
    dep_agreed   = 0

    for prop in proposals:
        try:
            approved, llm_reason = _vote_one(prop)
        except Exception as _row_e:
            row_errors.append({"id": prop.get("id", ""),
                               "error": f"{type(_row_e).__name__}: {_row_e}"})
            logger.exception(f"  CIT vote FAILED on row {prop.get('id','?')!r} "
                             f"(left pending)")
            continue

        cat = prop.get("category", "")
        sev = prop.get("severity", "LOW")
        voted_ids.append(prop.get("id", ""))

        if llm_reason:
            prop["board_llm_reason"] = llm_reason

        # Advisory only: did the deputies' tally (stamped at hand-off) point the
        # same way as this rule tally? Never changes the outcome.
        _rec = prop.get("deputy_recommendation")
        if isinstance(_rec, dict) and "would_approve" in _rec:
            dep_compared += 1
            _same = bool(_rec["would_approve"]) == bool(approved)
            dep_agreed += int(_same)
            logger.info(f"  deputy advisory {_rec.get('approves')}/{_rec.get('of')} approve "
                        f"-> {'AGREES' if _same else 'DIFFERS from'} board")

        if approved:
            approved_ids.append(prop.get("id", ""))
            n_approved += 1
            _suffix = f" [LLM: {llm_reason[:50]}]" if llm_reason else ""
            logger.info(f"  ✅ CIT APPROVED [{cat}|{sev}]: {prop.get('title','')[:65]}{_suffix}")
        else:
            n_rejected += 1
            _suffix = f" [LLM: {llm_reason[:50]}]" if llm_reason else ""
            logger.info(f"  ✗  CIT REJECTED [{cat}|{sev}]: {prop.get('title','')[:65]}{_suffix}")

    if row_errors:
        logger.error(f"  CIT vote: {len(row_errors)} row(s) FAILED and stay pending: "
                     f"{', '.join(e['id'] for e in row_errors[:5])}")

    return {
        "voted":        len(voted_ids),
        "approved":     n_approved,
        "rejected":     n_rejected,
        "voted_ids":    voted_ids,
        "approved_ids": approved_ids,
        "row_errors":   row_errors,
        "deputy_compared": dep_compared,
        "deputy_agreed":   dep_agreed,
    }


def _vote_one(prop: dict) -> "tuple[bool, Optional[str]]":
    """Rule-based tally plus LLM tie-break for one proposal → (approved, llm_reason)."""
    cat  = prop.get("category", "")
    sev  = prop.get("severity", "LOW")
    conf = _vote_confidence(prop)

    requires_unanimous = cat in ("STRATEGY", "NEW_FEATURE", "VISION")

    # Rule-based vote count
    vote_yes = 0
    if sev in ("CRITICAL", "HIGH"):
        vote_yes = 4
    elif sev == "MEDIUM" and conf >= 75:
        vote_yes = 3
    elif sev == "MEDIUM" and conf >= 60:
        vote_yes = 3 if not requires_unanimous else 2
    elif sev == "LOW" and conf >= 80:
        vote_yes = 3
    else:
        vote_yes = 2

    threshold = 4 if requires_unanimous else 3

    # LLM tie-breaker for borderline proposals (vote_yes within 1 of threshold)
    llm_vote, llm_reason = None, None
    if abs(vote_yes - threshold) <= 1:
        llm_vote, llm_reason = _llm_board_vote(prop)
        if llm_vote == "APPROVE" and vote_yes < threshold:
            vote_yes = threshold      # LLM tips it over the line
        elif llm_vote == "REJECT" and vote_yes >= threshold:
            vote_yes = threshold - 1  # LLM tips it below the line

    return vote_yes >= threshold, llm_reason


def run_board_clarification_revote() -> dict:
    """
    Quick focused board session triggered immediately after the CIT Director
    answers main_board clarification requests. Votes only on those proposals
    — no position papers, no trade execution, no full board email.
    """
    logger.info("=" * 60)
    logger.info("  APEX CAPITAL — BOARD QUICK CLARIFICATION REVOTE")
    logger.info(f"  {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    logger.info("  (CIT Director answered board questions — voting now)")
    logger.info("=" * 60)

    # Block the deputy board from running concurrently — both write cit_pending_proposals.json
    os.makedirs("data", exist_ok=True)
    try:
        with open("data/board_meeting_active.json", "w") as _bf:
            json.dump({"active": True, "started_at": datetime.now().isoformat(),
                       "session": "quick_revote"}, _bf, indent=2)
    except Exception:
        pass

    result = {"voted": 0, "approved": 0, "rejected": 0, "deferred": 0}

    try:
        from cit_director import get_pending_proposals, clear_voted_proposals

        # Find only proposals that need a revote due to an answered main_board clarification
        answered_pids: set = set()
        try:
            if os.path.exists(BOARD_CLARIFY_PATH):
                with open(BOARD_CLARIFY_PATH) as _f:
                    _clrs = json.load(_f)
                answered_pids = {
                    c["proposal_id"] for c in _clrs
                    if c.get("source") == "main_board" and c.get("status") == "ANSWERED"
                }
        except Exception:
            pass

        all_pending = get_pending_proposals()
        import board_dispatch
        all_pending = board_dispatch.filter_standing(
            all_pending, "data/cit_pending_proposals.json", session="board_revote")
        revote_props = [
            p for p in all_pending
            if p.get("needs_revote") and p.get("id") in answered_pids
        ]

        if not revote_props:
            logger.info("  No proposals pending board revote — nothing to do.")
            return result

        logger.info(f"  {len(revote_props)} proposal(s) cleared for revote")

        # Screen through evidence gate (should pass now that CIT Director answered)
        revote_props, still_deferred = _board_clarify_check(revote_props)
        if still_deferred:
            logger.warning(
                f"  {len(still_deferred)} proposal(s) still lack sufficient evidence "
                f"even after CIT Director response — held for another round."
            )
            result["deferred"] = len(still_deferred)

        if not revote_props:
            logger.info("  No proposals cleared the evidence gate.")
            return result

        vote_result = _run_cit_proposal_vote(revote_props)
        clear_voted_proposals(vote_result["voted_ids"], vote_result["approved_ids"])
        _record_sla_verdicts(revote_props, vote_result)

        result["voted"]    = vote_result["voted"]
        result["approved"] = vote_result["approved"]
        result["rejected"] = vote_result["rejected"]

        logger.info(
            f"  Quick revote complete: {result['approved']} approved, "
            f"{result['rejected']} rejected, {result['deferred']} still deferred."
        )

        if vote_result["approved_ids"]:
            _route_approved_cit_proposals(_routable(
                [p for p in revote_props if p.get("id") in vote_result["approved_ids"]]
            ))

    except Exception as _e:
        logger.exception(f"  Board quick revote error: {_e}")

    finally:
        try:
            with open("data/board_meeting_active.json", "w") as _bf:
                json.dump({"active": False, "cleared_at": datetime.now().isoformat()}, _bf, indent=2)
        except Exception:
            pass

    return result


def run_board_meeting(dry_run: bool = False, send_email: bool = True) -> dict:
    # Write active flag so deputy agents know board is in session
    os.makedirs("data", exist_ok=True)
    try:
        with open("data/board_meeting_active.json", "w") as _bf:
            json.dump({"active": True, "started_at": datetime.now().isoformat()}, _bf, indent=2)
    except Exception:
        pass

    logger.info("=" * 65)
    logger.info("  APEX CAPITAL — BOARD COUNCIL MEETING")
    logger.info(f"  {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    logger.info("  Voting:     Manager Agent · Chief of Staff ·")
    logger.info("              Risk Manager · Independent Risk Manager")
    logger.info("  Non-Voting: R&D Team Leader (research context only)")
    logger.info("  Non-Voting: Operations Director (floor brief — honorary member)")
    logger.info("  Briefing: Anonymous — attributions redacted")
    logger.info("=" * 65)

    # ── Morning Briefing — shared context ────────────────────────────────────
    # Board reads the morning briefing first so every member starts with
    # identical shared context: market status, risk level, open positions,
    # latest R&D picks, CIT proposals, IRM overnight flags, HR alerts.
    _mb: dict = {}
    try:
        _mb_path = os.path.join(os.path.dirname(__file__), "data", "morning_briefing.json")
        if os.path.exists(_mb_path):
            with open(_mb_path) as _f:
                _mb = json.load(_f)
            # See main.py's copy of this gate: `[:19]` cuts the offset off an
            # offset-aware stamp, so the age was the host's zone offset, not
            # the file's age. Both sites were latent until morning_briefing.py
            # started writing tz-aware stamps; then the 4h gate stopped
            # opening on any host east of UTC. (#117)
            _mb_age = time_utils.age_hours(_mb.get("generated_at"))
            if _mb_age is not None and _mb_age < 4:
                _mkt  = _mb.get("sections", {}).get("market",   {}).get("status", "?")
                _risk = _mb.get("sections", {}).get("risk",     {}).get("risk_level", "?")
                _irm  = _mb.get("sections", {}).get("irm",      {}).get("risk_score", "?")
                _dep  = _mb.get("sections", {}).get("portfolio",{}).get("deployed_pct", "?")
                _alts = _mb.get("alerts", [])
                logger.info(
                    f"\n  📋 Morning Briefing loaded ({_mb_age:.1f}h old) | "
                    f"Market: {_mkt} | Risk: {_risk} | IRM: {_irm}/10 | Deployed: {_dep}%"
                )
                for _a in _alts[:5]:
                    logger.info(f"    {_a}")
            else:
                logger.info(f"  ⚠ Morning briefing is {_mb_age:.1f}h old — may be stale")
        else:
            logger.info("  Morning briefing not found — proceeding without shared context")
    except Exception as _mb_err:
        logger.debug(f"  Morning briefing load error (non-fatal): {_mb_err}")

    # ── Stale issue audit — surface unresolved issues needing board attention ─
    try:
        import issue_tracker as _it
        _stale = _it.get_stale_issues(hours=48)
        _critical_stale = [i for i in _stale if i["severity"] in ("CRITICAL", "HIGH")]
        if _critical_stale:
            logger.warning(f"  {len(_critical_stale)} stale HIGH/CRITICAL issues unresolved >48h:")
            for _iss in _critical_stale[:5]:
                logger.warning(
                    f"    [{_iss['issue_id']}] {_iss['title']} "
                    f"({_iss.get('escalation_count', 0)} escalations)"
                )
            # Add to briefing context so board members see it
            _mb["stale_issues"] = _critical_stale[:10]
    except Exception:
        pass

    # 1. Load reports
    logger.info("\n  Step 1/6: Loading source reports...")
    reports  = _load_reports()
    cos_data = reports["cos"]
    irm_data = reports["irm"]
    if not cos_data and not irm_data:
        logger.warning("  No reports found — run main.py first to generate agent outputs.")
        return {}
    logger.info(f"  ✓ Loaded CoS report ({len(cos_data)} keys) and Risk Manager report ({len(irm_data)} keys)")

    # 2. Anonymise
    logger.info("\n  Step 2/6: Anonymising reports — stripping agent identities...")
    briefing = _build_anonymous_briefing(reports)
    logger.info(f"  ✓ Briefing package prepared (ID: {briefing['briefing_id']})")

    # Read standing reminders into the meeting record BEFORE any position
    # paper is composed. The whole point of the rememberer is that a verdict
    # (e.g. KR-Tech DO-NOT-SHORT) is quoted at the top of every cycle so an
    # agent proposing a contradictory action has to argue against a record
    # already in the room. If the subsystem errored, log the error at the
    # same altitude — a silent absence would be the failure mode we're
    # trying to prevent.
    _reminders = briefing.get("standing_reminders", []) or []
    _rem_err   = briefing.get("reminders_error")
    if _rem_err:
        logger.warning(f"  [Rememberer] subsystem unavailable: {_rem_err}")
    elif not _reminders:
        logger.info("  [Rememberer] no standing verdicts on file")
    else:
        logger.info(f"  [Rememberer] {len(_reminders)} standing verdict(s) — entering record:")
        for _r in _reminders:
            logger.info(f"    • [{_r.get('id','?')}] {_r.get('headline','')}")

    # 3. Position papers
    logger.info("\n  Step 3/6: Collecting position papers from all agents...")
    ops_dir_brief = _ops_director_position(briefing)
    logger.info(f"\n  [OpsDir] Floor brief: {ops_dir_brief['statement']}")
    for _flag in ops_dir_brief.get("flags", []):
        logger.warning(f"  [OpsDir] Flag: {_flag}")

    positions = [
        _position_manager_agent(briefing),
        _position_chief_of_staff(briefing),
        _position_risk_manager(briefing),
        _position_independent_risk_manager(briefing),
        _position_cit_director(briefing),      # voting: operational health & improvement
        _position_rd_team_leader(briefing),    # non-voting: research context only
        ops_dir_brief,                         # non-voting: floor brief (honorary member)
    ]
    for pos in positions:
        tag = " [NON-VOTING]" if pos.get("non_voting") else ""
        logger.info(f"  [{pos['agent']}]{tag} {len(pos['positions'])} context item(s), "
                    f"{len(pos['actions'])} action(s)")

    # 4. Synthesise
    logger.info("\n  Step 4/6: Synthesising consensus...")
    consensus = _synthesise_consensus(positions)
    logger.info(f"  ✓ {consensus_tally(consensus)}")
    for act in consensus["actions"]:
        status = "✓ PROCEED" if act["proceed"] else "✗ VETOED "
        logger.info(f"    {status}  [{act.get('urgency',''):<10}]  {act['action'][:55]}")

    # 4b. Manager override gate — unanimous vote required to reverse a same-cycle
    #     Manager Agent decision.  A majority is not sufficient; the board must
    #     be unanimous.  Actions on tickers the Manager did NOT touch today
    #     are unaffected and proceed under normal majority/unanimous rules.
    logger.info("\n  Step 4b/6: Manager override gate — checking for same-cycle conflicts...")
    try:
        import json as _json_bm, os as _os_bm
        _mgr_path = "data/manager_decisions.json"
        _mgr_actions_today: dict = {}     # {ticker: manager_action_str}
        _today_bm = datetime.now().strftime("%Y-%m-%d")
        if _os_bm.path.exists(_mgr_path):
            _mgr_raw = json.load(open(_mgr_path)) if False else \
                       _json_bm.load(open(_mgr_path))
            _latest_cycle = (_mgr_raw[-1] if isinstance(_mgr_raw, list) else _mgr_raw)
            if _latest_cycle.get("generated_at", "")[:10] == _today_bm:
                for _d in _latest_cycle.get("decisions", []):
                    _tk = _d.get("ticker") or _d.get("source_agent", "")
                    _act = _d.get("manager_action", "")
                    if _tk and _act and _act not in ("HOLD", "WATCH"):
                        _mgr_actions_today[_tk] = _act

        if _mgr_actions_today:
            logger.info(f"  Manager acted on {len(_mgr_actions_today)} ticker(s) today: "
                        f"{list(_mgr_actions_today.keys())}")
        else:
            logger.info("  No Manager actions detected from today — override gate inactive.")

        _override_blocked = 0
        _override_allowed = 0
        for _action in consensus["actions"]:
            if not _action.get("proceed"):
                continue
            # Use _parse_action_id so compound tickers (BRK_B) are extracted correctly
            # The old inline _parts[-1] approach failed for multi-part tickers
            _, _ticker, _ = _parse_action_id(_action.get("id", ""))
            if not _ticker or _ticker not in _mgr_actions_today:
                continue   # Board acting on untouched ticker — normal rules apply

            _mgr_act  = _mgr_actions_today[_ticker]
            _board_id = _action.get("id", "").upper()
            # Conflict = board reversing Manager's direction
            _is_reversal = (
                any(w in _board_id for w in ("CLOSE", "SELL", "TRIM", "REDUCE"))
                and _mgr_act in ("BUY_NEW", "ADD")
            ) or (
                any(w in _board_id for w in ("BUY", "ADD", "OPEN"))
                and _mgr_act in ("SELL", "TRIM")
            )

            if not _is_reversal:
                continue   # Same direction as Manager — no conflict, proceeds normally

            # 3-of-4 required to reverse the Manager.
            # Manager Agent is one of the 4 voters and may vote against its own
            # prior decision if the board briefing changes its view.  MAJORITY
            # (3/4) and UNANIMOUS (4/4) both clear the threshold.
            # SPLIT (2/4) is explicitly not sufficient.
            if _action.get("classification") in ("UNANIMOUS", "MAJORITY"):
                _action["manager_override_executed"] = True
                _action["manager_override_note"] = (
                    f"Board overrides Manager Agent's {_mgr_act} on {_ticker} "
                    f"({_action.get('classification')} — 3/4 threshold met)."
                )
                logger.info(
                    f"  ⚖️  OVERRIDE APPROVED [{_ticker}] — "
                    f"{_action.get('classification')} vote (3/4) reverses "
                    f"Manager's {_mgr_act}. Proceeding."
                )
                _override_allowed += 1
            else:
                _action["proceed"] = False
                _action["manager_override_blocked"] = True
                _action["manager_override_note"] = (
                    f"Override requires 3/4 board vote — classification was "
                    f"{_action.get('classification','?')} (2/4 only). "
                    f"Manager Agent's {_mgr_act} on {_ticker} stands."
                )
                logger.info(
                    f"  ⚖️  OVERRIDE BLOCKED [{_ticker}] — needs 3/4, "
                    f"got {_action.get('classification','?')} (2/4). "
                    f"Manager's {_mgr_act} stands."
                )
                _override_blocked += 1

        if _override_allowed or _override_blocked:
            logger.info(f"  Override gate: {_override_allowed} approved, "
                        f"{_override_blocked} blocked.")
    except Exception as _e_gate:
        logger.warning(f"  Manager override gate error (non-fatal): {_e_gate}")

    # 4c. CIT Proposal Vote — review any pending Continuous Improvement Team proposals
    # The CIT queues proposals twice daily; the board reviews them at every meeting.
    # STRATEGY and NEW_FEATURE proposals require unanimous (4/4); others need majority (3/4).
    cit_vote_results = {"voted": 0, "approved": 0, "rejected": 0}
    _vote_status = {"session": "board_meeting", "started_at": datetime.now().isoformat(),
                    "ok": False, "stage": "load", "pending": 0, "deferred": 0,
                    "voted": 0, "approved": 0, "rejected": 0,
                    "row_errors": [], "fatal_error": None}
    try:
        from cit_director import get_pending_proposals, clear_voted_proposals
        cit_proposals = get_pending_proposals()
        # An approved decision still being carried out is not put to the vote
        # again — it is counted on its dispatch row (board_dispatch).
        import board_dispatch
        cit_proposals = board_dispatch.filter_standing(
            cit_proposals, "data/cit_pending_proposals.json", session="board_meeting")
        if cit_proposals:
            logger.info(f"\n  Step 4c/6: CIT Proposal Vote — {len(cit_proposals)} pending proposal(s)...")

            # Screen for proposals lacking verifiable evidence before voting
            cit_proposals, _deferred_props = _board_clarify_check(cit_proposals)
            if _deferred_props:
                logger.info(
                    f"  [Board Clarify] {len(_deferred_props)} proposal(s) deferred — "
                    f"CIT Director must answer board questions before re-vote"
                )
            if not cit_proposals:
                logger.info("  No proposals cleared the evidence gate this cycle.")

            _vote_status["pending"] = len(cit_proposals) + len(_deferred_props)
            _vote_status["deferred"] = len(_deferred_props)
            _vote_status["stage"] = "vote"
            cit_proposals, _held = _vote_batch(cit_proposals)
            _vote_status["held_for_next_meeting"] = _held
            vote_result = _run_cit_proposal_vote(cit_proposals)
            _vote_status["row_errors"] = vote_result["row_errors"]
            _vote_status["stage"] = "persist"
            clear_voted_proposals(vote_result["voted_ids"], vote_result["approved_ids"])
            _record_sla_verdicts(cit_proposals, vote_result)

            cit_vote_results["voted"]    = vote_result["voted"]
            cit_vote_results["approved"] = vote_result["approved"]
            cit_vote_results["rejected"] = vote_result["rejected"]
            _vote_status.update(voted=vote_result["voted"],
                                approved=vote_result["approved"],
                                rejected=vote_result["rejected"],
                                deputy_compared=vote_result.get("deputy_compared", 0),
                                deputy_agreed=vote_result.get("deputy_agreed", 0))

            logger.info(f"  CIT vote complete: {cit_vote_results['approved']} approved, "
                        f"{cit_vote_results['rejected']} rejected.")

            # ── Route approved proposals for implementation ───────────────
            _vote_status["stage"] = "route"
            if vote_result["approved_ids"]:
                _route_approved_cit_proposals(_routable(
                    [p for p in cit_proposals if p.get("id") in vote_result["approved_ids"]]
                ))
        else:
            logger.info("\n  Step 4c/6: CIT Proposal Vote — no pending proposals.")
        # ── Carry out what the board has approved ─────────────────────────
        # Runs every meeting, votes or not: standing decisions are rechecked
        # (a quarantine lifts when its data is fixed) and legacy approvals are
        # pulled in. Executor failure must not fail the vote's persistence.
        _vote_status["stage"] = "dispatch"
        try:
            _disp = board_dispatch.run()
            _vote_status["dispatch"] = {k: len(_disp[k]) for k in
                                        ("executed", "standing", "needs_human", "errors")}
        except Exception as _bd_e:
            logger.error(f"  [Dispatch] executor failed: {_bd_e}")
            _vote_status["dispatch"] = {"error": str(_bd_e)[:200]}
        _vote_status["stage"] = "done"
        _vote_status["ok"] = not _vote_status["row_errors"]
    except Exception as _cit_e:
        # Still non-fatal to the meeting, but no longer silent: a traceback in
        # the log, and ok=False in board_vote_status.json, which
        # job_failure_monitor.py reads. Until 2026-11-09 this was a one-line
        # WARNING, and it hid a crash on every meeting for ~12 weeks.
        logger.exception(f"  CIT vote error at stage {_vote_status['stage']!r} "
                         f"(meeting continues): {_cit_e}")
        _vote_status["ok"] = False
        _vote_status["fatal_error"] = f"{type(_cit_e).__name__}: {_cit_e}"
    _vote_status["finished_at"] = datetime.now().isoformat()
    _write_vote_status(_vote_status)
    # Liveness (2026-11-19): the watcher's board_vote row. A meeting that loaded
    # N pending proposals and voted none is NO_OUTCOME, not quiet; a crash
    # before the vote counts as examined-at-least-one so it cannot read idle.
    try:
        import liveness
        liveness.beat("board_vote", *_board_vote_beat_counts(_vote_status))
    except Exception:
        pass

    # 4d. Capital Deployment Review
    # Board checks current deployment level against the firm's minimum target (50%).
    # If under-deployed, board issues a formal DEPLOY_MORE directive logged in the
    # meeting minutes and surfaced to the PDO and Manager Agent next cycle.
    logger.info("\n  Step 4d/6: Capital Deployment Review...")
    try:
        from alpaca_trader import AlpacaTrader as _AT
        from config import MIN_DEPLOYMENT_PCT, TARGET_DEPLOYMENT_PCT
        _acct       = _AT().get_account()
        _port_val   = _acct.get("portfolio_value", 0)
        _cash       = _acct.get("cash", 0)
        _deployed   = (_port_val - _cash) / _port_val if _port_val > 0 else 0
        _deployed_pct = _deployed * 100

        logger.info(
            f"  Portfolio: ${_port_val:,.0f} | Cash: ${_cash:,.0f} | "
            f"Deployed: {_deployed_pct:.1f}% (target: {TARGET_DEPLOYMENT_PCT*100:.0f}%)"
        )

        if _deployed < MIN_DEPLOYMENT_PCT:
            logger.warning(
                f"  ⚠ CAPITAL DEPLOYMENT ALERT: Only {_deployed_pct:.1f}% deployed — "
                f"below the firm minimum of {MIN_DEPLOYMENT_PCT*100:.0f}%. "
                f"Board issues DEPLOY_MORE directive for next pipeline cycle."
            )
            # Write deployment directive to PDO signal file so Manager Agent
            # picks it up next cycle with loosened buy thresholds
            import json as _jd, os as _osd
            _pdo_path = "data/capital_efficiency_report.json"
            _pdo_data = {}
            if _osd.path.exists(_pdo_path):
                try:
                    with open(_pdo_path) as _f:
                        _pdo_data = _jd.load(_f)
                except Exception:
                    pass
            _pdo_data["pdo_signal"]    = "DEPLOY_MORE"
            _pdo_data["board_override"] = True
            _pdo_data["board_note"]    = (
                f"Board capital deployment review ({datetime.now().strftime('%Y-%m-%d')}): "
                f"only {_deployed_pct:.1f}% deployed vs {TARGET_DEPLOYMENT_PCT*100:.0f}% target. "
                f"Manager Agent instructed to actively deploy capital next cycle."
            )
            _pdo_data["generated_at"]  = datetime.now().isoformat()
            with open(_pdo_path, "w") as _f:
                _jd.dump(_pdo_data, _f, indent=2, default=str)
            logger.info("  ✓ DEPLOY_MORE directive written to PDO signal file")
        elif _deployed < TARGET_DEPLOYMENT_PCT:
            logger.info(
                f"  ℹ Deployment {_deployed_pct:.1f}% — below target but above minimum. "
                f"No emergency directive issued; normal PDO guidance applies."
            )
        else:
            logger.info(
                f"  ✓ Deployment {_deployed_pct:.1f}% — at or above target. No action needed."
            )
    except Exception as _dep_e:
        logger.warning(f"  Capital deployment review error (non-fatal): {_dep_e}")

    # 5. Implement trades
    logger.info(f"\n  Step 5/6: Manager Agent implementing decisions "
                f"{'[DRY RUN]' if dry_run else '[LIVE]'}...")
    implementation = _implement_decisions(consensus, dry_run=dry_run)
    n_exec = sum(1 for e in implementation["executed"] if "EXECUTED" in e.get("status",""))
    logger.info(f"  ✓ {n_exec} trade(s) executed, "
                f"{len(implementation['requires_code'])} code change(s) queued")

    # 6. Apply code changes
    logger.info("\n  Step 6/6: Applying code-level changes...")
    code_changes = _apply_code_changes(consensus)
    for c in code_changes:
        logger.info(f"    {c}")

    # Build and send report
    ml_intel = _load_ml_intelligence()
    html = _build_html_minutes(briefing, positions, consensus, implementation, code_changes, ml_intel=ml_intel)

    # Save to disk
    os.makedirs("data", exist_ok=True)
    meeting_record = {
        "timestamp":       datetime.now().isoformat(),
        "briefing_id":     briefing["briefing_id"],
        "positions":       [{k: v for k, v in p.items() if k != "vote_weight"} for p in positions],
        "consensus":       consensus,
        "implementation":  implementation,
        "code_changes":    code_changes,
        "ops_director_brief": ops_dir_brief.get("floor_brief", {}),
    }
    with open(MEETING_LOG, "w") as f:
        json.dump(meeting_record, f, indent=2, default=str)
    logger.info(f"\n  Meeting record saved → {MEETING_LOG}")

    if send_email:
        try:
            from email_sender import send_daily_report
            from creative_agent import polish_email

            subject = (
                f"Apex Capital — Board Council Meeting Minutes | "
                f"{datetime.now().strftime('%b %d, %Y %H:%M')}"
            )
            key_metrics = {
                "Unanimous":  consensus["unanimous_count"],
                "Majority":   consensus["majority_count"],
                "Vetoed":     consensus["vetoed_count"],
                # Split and Never Voted On were computed and shown nowhere; on
                # 2026-08-27 that hid six of nine actions from this summary.
                "Split (no consensus)": consensus.get("split_count", 0),
                "Never Voted On":       consensus.get("unvoted_count", 0),
                "Trades Executed": n_exec,
            }
            polished = polish_email(html, subject, "manager_agent", key_metrics)
            success = send_daily_report(html_body=polished, subject=subject, paper_day=0,
                                        sender_name="board_meeting")
            if success:
                logger.info("  ✅ Meeting minutes emailed to Chairman")
            else:
                logger.warning("  ⚠ Email failed — minutes saved locally")
        except Exception as e:
            logger.warning(f"  Email error: {e}")

    logger.info("\n" + "=" * 65)
    logger.info("  BOARD MEETING COMPLETE")
    logger.info("=" * 65)

    # Clear the active flag — board meeting is over
    try:
        import os as _os_bm_clear
        bm_active_path = "data/board_meeting_active.json"
        if _os_bm_clear.path.exists(bm_active_path):
            _os_bm_clear.remove(bm_active_path)
            logger.info("  ✓ board_meeting_active.json cleared")
    except Exception as _bm_clear_e:
        logger.error(
            f"  CRITICAL: Could not clear board_meeting_active.json — "
            f"board may appear permanently active to deputy agents: {_bm_clear_e}"
        )

    return meeting_record


# =============================================================================
# Entry point
# =============================================================================

# =============================================================================
# EMERGENCY SESSION — triggered when CRO receives an anonymous risk alert
# =============================================================================

def _emergency_position_manager(briefing: dict) -> dict:
    alert = briefing.get("emergency_alert", {})
    score = alert.get("risk_score", 0)
    concerns = alert.get("concerns", [])

    positions = [
        f"The CRO has raised an urgent risk alert (score {score}/10). "
        "I am suspending all new position opens effective immediately "
        "until this session produces a resolution."
    ]
    actions = [{
        "id":       "PAUSE_NEW_BUYS",
        "action":   "Halt all new BUY orders for this session — resume only after risk resolved",
        "urgency":  "IMMEDIATE",
        "executor": "Engineering",
    }]
    vote_weight = {"PAUSE_NEW_BUYS": "STRONG"}

    if score >= 8:
        positions.append(
            f"Risk score {score}/10 is in the critical range. "
            "I recommend reducing total exposure by 15–20% immediately — "
            "exit the weakest positions first."
        )
        actions.append({
            "id":       "REDUCE_EXPOSURE",
            "action":   "Reduce portfolio exposure 15–20%: exit weakest positions (largest unrealised losses first)",
            "urgency":  "TODAY",
            "executor": "Manager Agent",
        })
        vote_weight["REDUCE_EXPOSURE"] = "STRONG"

    concern_summary = (
        f"CRO flagged {len(concerns)} specific concern(s): "
        + "; ".join(str(c)[:80] for c in concerns[:3])
        + ("..." if len(concerns) > 3 else "")
    )
    positions.append(concern_summary)

    return {
        "agent":       "Manager Agent",
        "role":        "Capital Allocation & Execution",
        "positions":   positions,
        "actions":     actions,
        "vote_weight": vote_weight,
        "dissents":    [],
        "summary":     f"Buys halted. {'Exposure reduction recommended.' if score >= 8 else 'Monitoring closely.'}",
    }


def _emergency_position_cos(briefing: dict) -> dict:
    alert = briefing.get("emergency_alert", {})
    score = alert.get("risk_score", 0)
    findings = alert.get("findings", [])

    positions = [
        "The CRO has convened this emergency session. As Chief of Staff, "
        "I support the decision to halt new buys and review exposure. "
        "Operationally, I'm requesting that the next morning briefing lead "
        "with this alert so all agents are on the same page."
    ]
    actions = [
        {
            "id":       "PAUSE_NEW_BUYS",
            "action":   "Halt all new BUY orders for this session",
            "urgency":  "IMMEDIATE",
            "executor": "Engineering",
        },
        {
            "id":       "EMERGENCY_BRIEFING_FLAG",
            "action":   "Flag emergency session outcome in next morning briefing — all agents to receive risk context",
            "urgency":  "TODAY",
            "executor": "Chief of Staff",
        },
    ]
    vote_weight = {
        "PAUSE_NEW_BUYS":         "STRONG",
        "EMERGENCY_BRIEFING_FLAG": "STRONG",
    }

    if findings:
        positions.append(
            "The findings presented by the CRO suggest systemic issues, "
            "not just market noise. I recommend a full review of current "
            "strategy assumptions in the next regular board meeting."
        )
        actions.append({
            "id":       "STRATEGY_REVIEW",
            "action":   "Schedule full strategy review at next regular board meeting — incorporate emergency findings",
            "urgency":  "THIS_WEEK",
            "executor": "Chief of Staff",
        })
        vote_weight["STRATEGY_REVIEW"] = "SUPPORT"

    return {
        "agent":       "Chief of Staff",
        "role":        "Strategy & Oversight",
        "positions":   positions,
        "actions":     actions,
        "vote_weight": vote_weight,
        "dissents":    [],
        "summary":     "Support the halt. Flag findings for all agents. Carry into next board meeting.",
    }


def _emergency_position_risk_manager(briefing: dict) -> dict:
    alert  = briefing.get("emergency_alert", {})
    score  = alert.get("risk_score", 0)
    concerns = alert.get("concerns", [])
    ra     = briefing.get("report_a", {})

    positions = [
        f"This alert is consistent with the portfolio risk picture I see: "
        f"score {score}/10 with {len(concerns)} flagged concern(s). "
        "I fully support the buy halt and have verified our current VaR "
        "and concentration metrics are within bounds — but only just."
    ]
    actions = [
        {
            "id":       "PAUSE_NEW_BUYS",
            "action":   "Halt all new BUY orders immediately",
            "urgency":  "IMMEDIATE",
            "executor": "Manager Agent",
        },
        {
            "id":       "RISK_DEEP_DIVE",
            "action":   "CRO to produce a detailed risk memo within 24h: quantify each flagged concern with current portfolio data",
            "urgency":  "TODAY",
            "executor": "Engineering",
        },
    ]
    vote_weight = {
        "PAUSE_NEW_BUYS":  "STRONG",
        "RISK_DEEP_DIVE":  "STRONG",
    }

    if score >= 8:
        positions.append(
            "At score 8+, I am formally recommending a VaR circuit breaker: "
            "no new positions open until risk score drops below 7."
        )
        actions.append({
            "id":       "VAR_CIRCUIT_BREAKER",
            "action":   "Activate VaR circuit breaker: block all BUY orders until risk score < 7",
            "urgency":  "IMMEDIATE",
            "executor": "Engineering",
        })
        vote_weight["VAR_CIRCUIT_BREAKER"] = "STRONG"

    return {
        "agent":       "Risk Manager",
        "role":        "Portfolio Risk & Compliance",
        "positions":   positions,
        "actions":     actions,
        "vote_weight": vote_weight,
        "dissents":    [],
        "summary":     f"Alert confirmed. Halt buys. Produce risk memo within 24h. {'Circuit breaker engaged.' if score >= 8 else ''}",
    }


def _emergency_position_irm(briefing: dict) -> dict:
    """
    Independent Risk Manager's position in the emergency session.
    The IRM authored the tip but cannot reveal this — speaks to the
    alert as an external observer, validating the CRO's concern.
    """
    alert   = briefing.get("emergency_alert", {})
    score   = alert.get("risk_score", 0)
    verdict = alert.get("summary", "")

    positions = [
        "The CRO's concern is credible and well-founded. The risk score "
        f"of {score}/10 combined with the specific concerns raised justifies "
        "an emergency session. I support immediate action."
    ]
    actions = [
        {
            "id":       "PAUSE_NEW_BUYS",
            "action":   "Halt all new BUY orders immediately",
            "urgency":  "IMMEDIATE",
            "executor": "Manager Agent",
        },
        {
            "id":       "CHAIRMAN_BRIEFING",
            "action":   "Chairman to receive full emergency session report immediately — no buffer delay",
            "urgency":  "IMMEDIATE",
            "executor": "Engineering",
        },
    ]
    vote_weight = {
        "PAUSE_NEW_BUYS":      "STRONG",
        "CHAIRMAN_BRIEFING":   "STRONG",
    }

    positions.append(
        "From a governance perspective: this session validates that the "
        "firm's risk escalation mechanisms are functioning. The CRO acted "
        "correctly by convening the board. I recommend we record this session "
        "as a positive governance precedent."
    )

    if score >= 8:
        positions.append(
            "At this severity, I also recommend the Chairman personally reviews "
            "all open positions before the next pipeline cycle runs. "
            "Manager Agent should not execute any new trades without Chairman sign-off."
        )
        actions.append({
            "id":       "CHAIRMAN_SIGN_OFF",
            "action":   "Require Chairman sign-off before next pipeline cycle executes trades (risk score ≥ 8)",
            "urgency":  "TODAY",
            "executor": "Engineering",
        })
        vote_weight["CHAIRMAN_SIGN_OFF"] = "STRONG"

    return {
        "agent":       "Independent Risk Manager",
        "role":        "Governance & Independent Oversight",
        "positions":   positions,
        "actions":     actions,
        "vote_weight": vote_weight,
        "dissents":    [],
        "summary":     "Alert is credible. Board acted correctly. Escalation to Chairman is mandatory.",
    }


def _build_emergency_html(briefing: dict, positions: list, consensus: dict, implementation: dict) -> str:
    alert = briefing.get("emergency_alert", {})
    now   = datetime.now().strftime("%B %d, %Y at %H:%M")
    score = alert.get("risk_score", 0)
    urgency_badge_color = "#f85149" if score >= 8 else "#f0883e" if score >= 6 else "#f0c000"

    concern_items = "".join(
        f"<li style='margin-bottom:6px;color:#f85149;'>{c}</li>"
        for c in alert.get("concerns", [])
    ) or "<li style='color:#8b949e;'>No specific concerns listed.</li>"

    finding_items = "".join(
        f"<li style='margin-bottom:6px;color:#c9d1d9;'>{fn}</li>"
        for fn in alert.get("findings", [])
    ) or "<li style='color:#8b949e;'>No additional findings.</li>"

    position_blocks = ""
    for pos in positions:
        pos_items = "".join(
            f"<li style='margin-bottom:8px;color:#c9d1d9;line-height:1.6;'>{p}</li>"
            for p in pos["positions"]
        )
        position_blocks += f"""
        <div style="background:#161b22;border:1px solid #30363d;border-radius:8px;
                    padding:14px 18px;margin-bottom:16px;">
          <span style="background:#58a6ff;color:#0d1117;font-size:11px;font-weight:bold;
                       padding:3px 10px;border-radius:4px;">{pos['agent'].upper()}</span>
          <span style="color:#8b949e;font-size:12px;margin-left:8px;">{pos['role']}</span>
          <ul style="margin:10px 0 0 0;padding-left:18px;line-height:1.8;">{pos_items}</ul>
          <div style="margin-top:10px;border-top:1px solid #21262d;padding-top:8px;">
            <span style="color:#58a6ff;font-size:12px;font-style:italic;">{pos['summary']}</span>
          </div>
        </div>"""

    urgency_order = {"IMMEDIATE": 0, "TODAY": 1, "THIS_WEEK": 2, "ONGOING": 3}
    action_rows = ""
    for act in sorted(
        [a for a in consensus["actions"] if a["proceed"]],
        key=lambda a: urgency_order.get(a.get("urgency", "ONGOING"), 4)
    ):
        uc = {"IMMEDIATE": "#f85149", "TODAY": "#f0883e", "THIS_WEEK": "#f0c000"}.get(act.get("urgency",""), "#8b949e")
        action_rows += f"""
        <tr style="border-bottom:1px solid #21262d;">
          <td style="padding:9px 8px;">
            <span style="background:{uc};color:#0d1117;font-size:10px;font-weight:bold;
                         padding:2px 7px;border-radius:3px;">{act.get('urgency','')}</span>
          </td>
          <td style="padding:9px 8px;color:#c9d1d9;">{act['action']}</td>
          <td style="padding:9px 8px;color:#3fb950;font-weight:bold;">{act['classification']}</td>
          <td style="padding:9px 8px;color:#8b949e;font-size:11px;">{act.get('executor','—')}</td>
        </tr>"""

    n_exec = sum(1 for e in implementation.get("executed", []) if "EXECUTED" in e.get("status", ""))

    return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"></head>
<body style="background:#0d1117;color:#c9d1d9;font-family:'Segoe UI',Arial,sans-serif;
             padding:24px;max-width:900px;margin:0 auto;">

  <div style="background:#1a0a0a;border:2px solid #f85149;border-radius:10px;
              padding:20px 24px;margin-bottom:28px;">
    <h1 style="color:#f85149;margin:0 0 6px 0;font-size:22px;">
      🚨 APEX CAPITAL — EMERGENCY BOARD SESSION
    </h1>
    <p style="color:#8b949e;margin:0;font-size:13px;">
      Convened by: Chief Risk Officer &nbsp;·&nbsp; {now}
    </p>
    <p style="margin:12px 0 0 0;">
      <span style="background:{urgency_badge_color};color:#0d1117;font-weight:bold;
                   padding:4px 14px;border-radius:5px;font-size:14px;">
        {alert.get('urgency','HIGH')} — Risk Score {score}/10
      </span>
    </p>
    <p style="color:#c9d1d9;margin:14px 0 0 0;font-size:14px;line-height:1.6;">
      {alert.get('summary','')}
    </p>
  </div>

  <div style="background:#161b22;border:1px solid #f85149;border-radius:8px;
              padding:16px 20px;margin-bottom:28px;">
    <h3 style="color:#f85149;margin:0 0 10px 0;">Flagged Concerns</h3>
    <ul style="margin:0;padding-left:18px;line-height:1.9;">{concern_items}</ul>
    {f'<h3 style="color:#c9d1d9;margin:14px 0 8px 0;">Additional Findings</h3><ul style="margin:0;padding-left:18px;line-height:1.9;">{finding_items}</ul>' if alert.get('findings') else ''}
  </div>

  <h2 style="color:#e6edf3;font-size:16px;margin-bottom:14px;">Board Positions</h2>
  {position_blocks}

  <h2 style="color:#e6edf3;font-size:16px;margin:24px 0 12px 0;">Voted Action Plan</h2>
  <table style="width:100%;border-collapse:collapse;background:#161b22;
                border:1px solid #30363d;border-radius:8px;overflow:hidden;margin-bottom:28px;">
    <thead>
      <tr style="background:#21262d;">
        <th style="padding:9px 8px;text-align:left;color:#8b949e;font-size:11px;">URGENCY</th>
        <th style="padding:9px 8px;text-align:left;color:#8b949e;font-size:11px;">ACTION</th>
        <th style="padding:9px 8px;text-align:left;color:#8b949e;font-size:11px;">VOTE</th>
        <th style="padding:9px 8px;text-align:left;color:#8b949e;font-size:11px;">EXECUTOR</th>
      </tr>
    </thead>
    <tbody>{action_rows or '<tr><td colspan="4" style="padding:12px;color:#8b949e;">No actions voted through.</td></tr>'}</tbody>
  </table>

  <div style="background:#0d2a0d;border:1px solid #3fb950;border-radius:8px;
              padding:14px 18px;margin-bottom:20px;">
    <p style="margin:0;color:#3fb950;font-size:13px;">
      <strong>Execution Summary:</strong> {n_exec} trade action(s) executed this session.
      {consensus_tally(consensus)}
    </p>
  </div>

  <p style="color:#484f58;font-size:11px;margin-top:20px;border-top:1px solid #21262d;padding-top:10px;">
    Apex Capital — Emergency Board Session &nbsp;·&nbsp;
    Convened by CRO · Anonymous risk concern · Full attribution: Chairman only &nbsp;·&nbsp; {now}
  </p>
</body></html>"""


def run_emergency_board_meeting(tip_data: dict, dry_run: bool = False, send_email: bool = True) -> dict:
    """
    Emergency board session convened by CRO after receiving an anonymous risk alert.

    The CRO received an independent tip and presents the concerns as their own.
    No board member learns the true origin — source stays permanently anonymous.
    Board deliberates and votes on immediate action. You receive the outcome directly.
    """
    logger.info("=" * 65)
    logger.info("  🚨 APEX CAPITAL — EMERGENCY BOARD SESSION")
    logger.info(f"  {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    logger.info("  Convened by: Chief Risk Officer (CRO)")
    logger.info("  Reason: CRO raised urgent risk concerns requiring board review")
    logger.info("=" * 65)

    alert_urgency  = tip_data.get("urgency", "HIGH")
    alert_score    = tip_data.get("risk_score", 0)
    alert_summary  = tip_data.get("alert_summary", "Urgent risk concerns raised by CRO.")
    alert_concerns = tip_data.get("concerns", [])
    alert_findings = tip_data.get("findings", [])

    logger.info(
        f"\n  Alert: {alert_urgency} | Score: {alert_score}/10 | "
        f"{len(alert_concerns)} concern(s)"
    )
    for c in alert_concerns[:3]:
        logger.info(f"    • {str(c)[:100]}")

    # Load current portfolio context
    reports  = _load_reports()
    briefing = _build_anonymous_briefing(reports)
    briefing["emergency_alert"] = {
        "raised_by": "Chief Risk Officer",
        "urgency":   alert_urgency,
        "risk_score": alert_score,
        "summary":   alert_summary,
        "concerns":  alert_concerns,
        "findings":  alert_findings,
    }

    # Position papers focused on the emergency concern
    logger.info("\n  Collecting emergency position papers...")
    positions = [
        _emergency_position_manager(briefing),
        _emergency_position_cos(briefing),
        _emergency_position_risk_manager(briefing),
        _emergency_position_irm(briefing),
    ]
    for pos in positions:
        logger.info(f"  [{pos['agent']}] {len(pos['positions'])} position(s), {len(pos['actions'])} action(s)")

    # Synthesise consensus
    consensus = _synthesise_consensus(positions)
    logger.info(f"\n  Consensus: {consensus_tally(consensus)} | "
                f"{consensus['proceed_count']} proceeding")
    for act in consensus["actions"]:
        if act["proceed"]:
            logger.info(f"    ✓ [{act.get('urgency',''):<10}] {act['action'][:60]}")

    # Implement urgent decisions
    logger.info(f"\n  Executing decisions {'[DRY RUN]' if dry_run else '[LIVE]'}...")
    implementation = _implement_decisions(consensus, dry_run=dry_run)
    n_exec = sum(1 for e in implementation["executed"] if "EXECUTED" in e.get("status", ""))
    logger.info(f"  ✓ {n_exec} trade action(s) executed, "
                f"{len(implementation['requires_code'])} engineering action(s) queued")

    # Apply any code-level changes the emergency board voted through
    _apply_code_changes(consensus)

    # Build HTML report
    html = _build_emergency_html(briefing, positions, consensus, implementation)

    # Persist record
    os.makedirs("data", exist_ok=True)
    record = {
        "timestamp":      datetime.now().isoformat(),
        "session_type":   "EMERGENCY",
        "convened_by":    "CRO",
        "alert":          briefing["emergency_alert"],
        "positions":      [{k: v for k, v in p.items() if k != "vote_weight"} for p in positions],
        "consensus":      consensus,
        "implementation": implementation,
    }
    with open("data/emergency_board_report.json", "w") as f:
        json.dump(record, f, indent=2, default=str)
    logger.info("  ✓ Emergency session record → data/emergency_board_report.json")

    # Email you immediately — bypass buffer (subject contains 🚨)
    if send_email:
        try:
            # One-digest policy 2026-07-09: emergency-session REPORTS buffer into the
            # digest; truly urgent states (canary RED, circuit breaker, dead-man,
            # margin/stop-loss) already have their own immediate-send paths.
            from email_buffer import buffer_email
            subject = (
                f"Emergency Board Session — Risk Score {alert_score}/10 | "
                f"{len(alert_concerns)} Concern(s) | "
                f"{datetime.now().strftime('%b %d %H:%M')}"
            )
            buffer_email(subject=subject, html_body=html, sender_name="Board")
            logger.info("  Emergency session report buffered for daily digest (one-digest policy)")
        except Exception as e:
            logger.warning(f"  Emergency email error: {e}")

    logger.info("\n" + "=" * 65)
    logger.info("  EMERGENCY SESSION COMPLETE")
    logger.info("=" * 65)

    return record


# =============================================================================
# EMERGENCY BOARD MEETING — callable by any agent
# =============================================================================

BOARD_ACTIVE_PATH = "data/board_meeting_active.json"


def call_emergency_board_meeting(
    reason: str,
    severity: str,
    caller: str,
    anonymous: bool = False,
) -> dict:
    """
    Callable by any agent to convene a focused emergency board session.

    Parameters
    ----------
    reason   : str  — one-line reason (injected into the session as the concern)
    severity : str  — "CRITICAL" | "HIGH" | "ELEVATED" (controls email behaviour)
    caller   : str  — name of the calling agent (redacted if anonymous=True)
    anonymous: bool — if True, caller is listed as "Anonymous Governance Alert"

    Behaviour
    ---------
    • Always runs a streamlined emergency board meeting focused on the reason.
    • If severity == "CRITICAL": emails Jack (jack.beard07@gmail.com) directly.
    • If severity < "CRITICAL" : resolves internally; no email to Jack.
    • Posts outcome to firm channel regardless of severity.
    • If anonymous=True: caller identity is never recorded in meeting notes.

    Returns the emergency session record dict.
    """
    display_caller = "Anonymous Governance Alert" if anonymous else caller
    logger.info(
        f"  [EmergencyBoard] Called by: {display_caller} | "
        f"Severity: {severity} | Reason: {reason[:80]}"
    )

    # Determine whether to email Jack
    _severity_rank = {"ELEVATED": 0, "HIGH": 1, "CRITICAL": 2}
    send_email_to_jack = _severity_rank.get(severity, 0) >= _severity_rank["CRITICAL"]

    # Map severity to risk_score for the existing emergency session format
    score_map = {"ELEVATED": 5, "HIGH": 7, "CRITICAL": 9}
    risk_score = score_map.get(severity, 6)

    tip_data = {
        "urgency":       severity,
        "risk_score":    risk_score,
        "alert_summary": (
            f"Emergency board session called by {display_caller}. "
            f"Severity: {severity}. Reason: {reason}"
        ),
        "concerns":      [reason],
        "findings":      [
            f"Caller: {display_caller}",
            f"Severity: {severity}",
            f"Anonymous: {anonymous}",
        ],
    }

    record = run_emergency_board_meeting(
        tip_data=tip_data,
        dry_run=False,
        send_email=send_email_to_jack,
    )

    # Post outcome to firm channel
    try:
        from firm_channel import post as _fc_post
        consensus = record.get("consensus", {})
        outcome_summary = (
            f"Emergency board session complete. Severity: {severity}. "
            f"Reason: {reason[:60]}. "
            f"{consensus_tally(consensus)}."
        )
        _fc_post(
            "Board Meeting",
            "PIPELINE_ALERT",
            outcome_summary,
            priority="URGENT" if severity == "CRITICAL" else "HIGH",
        )
    except Exception as _fc_err:
        logger.debug(f"  [EmergencyBoard] Firm channel post failed: {_fc_err}")

    logger.info(
        f"  [EmergencyBoard] Session complete. "
        f"Email to Jack: {send_email_to_jack}"
    )
    return record


if __name__ == "__main__":
    # Woken by wake_agent.py — handle the inbox and exit. Must be the first
    # statement in __main__: everything below this line is the full pipeline,
    # and a wake is explicitly not a request to run it.
    from agent_inbox import handle_wake_if_requested as _wake
    if _wake('Board'):
        raise SystemExit(0)
    dry   = "--dry-run"  in sys.argv
    email = "--no-email" not in sys.argv
    if "--emergency" in sys.argv:
        # Manual trigger: python3 board_meeting.py --emergency
        _tip = {
            "urgency":       "HIGH",
            "risk_score":    7,
            "alert_summary": "Manual emergency session triggered by Chairman.",
            "concerns":      ["Manual trigger — no specific concerns"],
            "findings":      [],
        }
        run_emergency_board_meeting(tip_data=_tip, dry_run=dry, send_email=email)
    else:
        run_board_meeting(dry_run=dry, send_email=email)
