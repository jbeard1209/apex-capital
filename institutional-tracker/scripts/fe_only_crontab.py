#!/usr/bin/env python3
"""
First-Eagle-only crontab: switch jobs OFF by commenting them out, never deleting.

Jack, 2026-12-23: "I want essentially just nothing but the first eagle team should
run. everything else should be frozen in place. take as long as you need to make
sure you dont fuck anything up with that." Plan and per-job evidence:
docs/audit/2026-12-23-simplify-plan.md (project files copy: audit/2026-12-23-simplify-plan.md).

Every script in the live crontab must be named in exactly one of KEEP or OFF. A
script in neither (a job added since the plan) stops the tool before it changes
anything: an unreviewed job is never silently kept or silently cut.

Steps (run on the VM, one at a time, each verified before the next):
    python3 scripts/fe_only_crontab.py --step scoreboard            # dry run: show the diff
    python3 scripts/fe_only_crontab.py --step scoreboard --apply    # adds the scoreboard line
    python3 scripts/fe_only_crontab.py --step cut                   # dry run
    python3 scripts/fe_only_crontab.py --step cut --apply           # comments out OFF lines
    python3 scripts/fe_only_crontab.py --check                      # read-only: what is on/off
Undo any step:  crontab ~/crontab.bak-<stamp>   (the path is printed by --apply)

--apply always writes the backup first and re-reads the installed crontab to prove
it took. Lines it comments carry the marker below, so the undo can also be done by
hand: `crontab -l | sed 's/^#FROZEN-FE-ONLY //' | crontab -`.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

MARKER = "#FROZEN-FE-ONLY "
SCOREBOARD_LINE = ('30 21 * * 1-5 cd "/home/jackbeard/institutional-tracker" && '
                   '/home/jackbeard/venv/bin/python3 scoreboard.py --record '
                   '>> logs/scoreboard_$(date +\\%Y\\%m\\%d).log 2>&1')

# Runs: First Eagle, the exits and risk blocks on the holdings, records, housekeeping,
# the two alarms worth keeping, Kalshi price scans + records (Jack kept free scans).
KEEP = {
    "main.py",                      # exits (stop/take-profit/max hold), CRO, FE orders later
    "canary_agent.py",              # forced exits on RED
    "broker_stops.py",              # 15% GTC stop at the broker on every holding (2026-12-26)
    "risk_manager_agent.py",        # CRO bulletin: HIGH/CRITICAL blocks buys
    "reconciliation_check.py",      # broker vs ledger
    "premarket_check.py",
    "email_buffer.py",              # the only sender of Jack's email
    "fe_pipeline.py", "fe_research_scheduler.py",
    "predictive_model/edgar_historical_scraper.py",   # SEC filings FE models use
    "pod_pnl_history.py", "scoreboard.py",
    "backup_data.py", "disk_janitor.py", "log_retention.py", "wakeup_recovery.py",
    "scripts/refresh_crontab_snapshot.sh",
    "liveness.py", "job_failure_monitor.py",
    "kalshi_scanner.py", "kalshi_calibration.py", "kalshi_board.py",  # one chained scan line
    "kalshi_pnl_history.py", "kalshi_report_publish.py",
    # Jack, 2026-12-26 (card "Keep R&D's picks on"): R&D keeps making PAPER picks
    # so frozen_team_scorecard.py can judge whether it has earned a reopening.
    # Its daily runs stay; its every-30-min --triggered runs are cut (OFF_LINES).
    # Its picks still cannot become buys: the freeze (risk_gate) blocks them.
    "rd_team_leader.py",
}

# Lines cut even though their script is in KEEP (matched as a substring).
OFF_LINES = ("rd_team_leader.py --triggered",)

OFF = {
    # frozen teams' research and boards
    "rd_market_event_monitor.py", "rd_price_theory_agent.py",
    "rd_pod_board.py", "ml_rd_bridge_agent.py", "ml_pod_board.py", "ml_research_team_leader.py",
    "etf_research_agent.py", "etf_pod_board.py", "fi_pipeline.py", "fi_risk_monitor.py",
    "fi_position_monitor.py", "fi_cit_agent.py", "tech_short_pod.py",
    "short_interest_monitor.py", "missed_winners_agent.py",
    "institution_performance_tracker.py", "macro_regime_model.py", "edgar_transcript_agent.py",
    # boards and governance
    "board_meeting.py", "strategy_council.py", "hr_agent.py", "hr_retirement_audit.py",
    "irm_review_agent.py", "agent_roster.py", "agent_sweep.py", "sweep_governance.py",
    "chairman_decision_sla.py", "chairman_queue_compactor.py", "pick_gate_trial_review.py",
    "signoff_ledger_redteam.py", "cit_migration_audit.py", "signoff_promotion_gate.py",
    "parameter_audit.py",
    # self-checking layer
    "cit_director.py", "cit_pipeline_integrity_agent.py", "apex_system_cit_agent.py",
    "logic_team.py", "logic_team_implementation_agent.py", "logic_team_trainer.py",
    "freshness_sentinel.py", "metric_sanity_sentinel.py", "data_integrity_sentinel.py",
    "problem_lifecycle_sentinel.py", "pod_health_monitor.py", "coherence_laws.py",
    "slow_gate.py", "ml_feature_drift_monitor.py", "morning_briefing.py",
    # risk-limit machinery for the old book (fixed caps stay in config.py)
    "risk_limit_governor.py", "derive_risk_limits.py",
    # ML experiments
    "overnight_ml_runner.py", "ml_live_test_runner.py", "ml_improvement_loop.py",
    "ml_longterm_label_checker.py", "ml_validate_longterm.py",
    "ml_longterm_improvement_agent.py", "ml_longterm_experiment_runner.py",
    "ml_shortterm_experiment_runner.py", "model_test_harness.py",
    # Kalshi bots (Kalshi stopped, arm files removed)
    "kalshi_copytrade.py", "kalshi_copytrade_scout.py", "kalshi_copytrade_manager.py",
    "kalshi_weather_edge.py", "kalshi_mirror_paper.py", "kalshi_mirror_execute.py",
    "kalshi_daily_status.py", "kalshi_watchdog.py",
}

_SCRIPT = re.compile(r"[A-Za-z0-9_/]+\.(?:py|sh)\b")


def is_job(line: str) -> bool:
    s = line.strip()
    return bool(s) and not s.startswith("#") and not re.match(r"^[A-Z_]+=", s)


def scripts_on(line: str) -> list:
    return _SCRIPT.findall(line)


def plan(text: str, step: str):
    """(new_text, changes, unknown). Pure: no crontab is read or written here."""
    lines = text.splitlines()
    unknown, changes, out = set(), [], []
    for ln in lines:
        if not is_job(ln):
            out.append(ln)
            continue
        names = scripts_on(ln)
        for n in names:
            if n not in KEEP and n not in OFF:
                unknown.add(n)
        if step == "cut" and names and (all(n in OFF for n in names)
                                        or any(o in ln for o in OFF_LINES)):
            out.append(MARKER + ln)
            changes.append(("off", ln))
        else:
            if step == "cut" and any(n in OFF for n in names):
                # a mixed line (KEEP + OFF): never half-cut a chain; review by hand
                unknown.update(f"mixed line: {n}" for n in names if n in OFF)
            out.append(ln)
    if step == "scoreboard" and not any("scoreboard.py" in ln and is_job(ln) for ln in lines):
        out.append(SCOREBOARD_LINE)
        changes.append(("add", SCOREBOARD_LINE))
    return "\n".join(out) + "\n", changes, sorted(unknown)


def status(text: str) -> dict:
    on, off = set(), set()
    for ln in text.splitlines():
        if is_job(ln):
            on.update(scripts_on(ln))
        elif ln.startswith(MARKER):
            off.update(scripts_on(ln))
    return {"on": on, "off": off,
            "kept_but_off": sorted(KEEP & off - on),
            "cut_but_on": sorted(OFF & on)}


def _crontab_l() -> str:
    return subprocess.run(["crontab", "-l"], capture_output=True, text=True, check=True).stdout


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    current = _crontab_l()
    if "--check" in argv:
        st = status(current)
        print(f"jobs on: {len(st['on'])} scripts; switched off by this tool: {len(st['off'])}")
        print("OFF-list scripts still running:", st["cut_but_on"] or "none")
        print("KEEP-list scripts switched off:", st["kept_but_off"] or "none")
        return 0 if not st["kept_but_off"] else 1
    step = argv[argv.index("--step") + 1] if "--step" in argv else None
    if step not in ("scoreboard", "cut"):
        print(__doc__)
        return 2
    new, changes, unknown = plan(current, step)
    if unknown:
        print("STOP: scripts not reviewed in the plan (nothing changed):")
        for u in unknown:
            print("  ", u)
        return 3
    for kind, ln in changes:
        print(f"{'OFF ' if kind == 'off' else 'ADD '} {ln}")
    print(f"{len(changes)} line(s) would change.")
    if "--apply" not in argv:
        print("dry run: nothing changed (add --apply)")
        return 0
    if not changes:
        print("nothing to do")
        return 0
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = Path.home() / f"crontab.bak-{stamp}"
    backup.write_text(current)
    subprocess.run(["crontab", "-"], input=new, text=True, check=True)
    if _crontab_l() != new:
        subprocess.run(["crontab", str(backup)], check=True)
        print(f"FAILED: installed crontab differs from the plan; restored {backup}")
        return 1
    print(f"applied. backup: {backup}   undo: crontab {backup}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
