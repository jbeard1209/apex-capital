# Mass-fix queue: where it paused (2026-12-23 ~02:05Z, Jack asked for a pause until 05:41Z)

## Done and deployed to the VM (deploy_stamp bc2180f, md5-proved)
- PR #107: price features computed in live snapshots, 7% single-name check (shadow), reconciliation history, fresh-clone tests.
- PR #99, which was already on main.
- Manager cron changed to */15 (one-line diff, backup at ~/crontab_backup_2026-12-23.txt). PR #111 snapshot.
- PR #112: stable LT- board ids, plus a collapse of 128 duplicate queued LT rows (dry run showed 128; the real cron run does it).
- PR #115: the SH hedge and risk_gate now count open broker BUY orders. This fixes the 2026-11-21..23 burst of 26+2 SH buys (70% of book, paper account). Live read on the VM: open_buys = {}, so the read works.

## Waiting
- PR #114 (manager reports why a buy was not placed). Merged with main and pushed as 58092d7. Needs CI, the Mac gate, merge, and deploy.
- PR #116 (test-only: 2 tests made hermetic). With it, the cloud suite is 2073 OK. Merge it.
- PR #108 (unreviewed 12-13 investigator commit). Needs review and merge or close.
- Backfill: the dry run was finishing on the VM. The REAL run has NOT started. After it: 30-day coverage of the 4 price columns (was 0% of 748 rows), then model_test_harness against the prior AUC (0.5204, edge +0.0222).

## Findings, no code change needed
- Mac coherence/internal-audit stopped Dec 21: the Mac was asleep, and catch-up refreshed them on wake.
- Mac launchd exit 1s: syncdrift = DRIFT (cleared by deploy). kalshiledger = no network on wake (transient). vmstate = no VM orders because of the emergency-board pause until 2026-12-23 18:40Z and canary ORANGE (by design).
- Deputy board decides only 2 VISION items. The think tank refiles them nightly and they get handed to the full board. Minor. Branch claude/deputy-handoff-all-copies was the wrong hypothesis: no PR, and deleting the branch was refused.
- No LLM credit errors in the VM logs 12-17..23.
- Liveness: examined=17, alarms=1 (order_gate, explained by the pause), uninstrumented=0.

## Still to do after the pause
1. #114 and #116: gate, merge, deploy. Then run the backfill for real, measure coverage, and run the harness.
2. Card for Jack on the 7% cap, with 3 options plus a recommendation. Evidence: 57 of 201 buys in 90 days went over 7%. All were ETFs or SH: SH at most 70% (the burst), ETF pod at about 10%.
3. Deputy monitor dead since 2026-08-19 (data/deputy_monitor_report.json: "'list' object has no attribute 'get'").
4. PHM- board ids still carry a timestamp (11 rows).
5. Queue items 12-17, 21, 23-25: unexplained losses, VM stale archived file (manual_pick_mke.py and pregenerate_lessons.py on the VM, not in the repo), Mac temp files, freshness sentinel, Dependabot PRs, the cit_morning 600s timeout.
6. Kalshi items belong to the "Find a profitable Kalshi approach" thread (handoff file 2026-12-23-kalshi-findings-handoff.md).

Backfill dry run finished 02:04Z: 484,157 null rows over 4,104 tickers. It would update 449,341 (93%) and skip 34,816 (no price history: delisted tickers). No traceback. The real run has not started.

## 05:50Z: open PR backlog (card posted to Jack: clear once / close replaced only / auto-merge)
34 open PRs: 16 code fixes, 12 fixer "record checks" notes, 5 Dependabot, 1 draft (#90, 13F buying, which is Jack's call).
- Mergeable clean: 104, 103, 87, 86, 83, 82.
- Conflicting (mostly test_pipeline_smoke.py): 109, 96, 92, 89, 88, 81, 76, 75, 74, 68, 67, 66, 64.
- 108: mergeability unknown.
- Replaced by today's merges: #88 (pending-order stacking) by #115; #76 (LT re-file) partly by #112.
- deputy_monitor: unscheduled on purpose. wake_agent.py:133 documents that it only ran via a wake. Stop-losses run in the Manager 4x/day. Its stale report file is a leftover, so no fix is needed.

## RC step 3 results (05:49Z, read-only)
- deputy_monitor: scheduled nowhere (no cron, not called by main.py/catch_up.py); last report 2026-08-19 had one error ("'list' object has no attribute 'get'" in the manager_decisions.json stale check). It does NOT reproduce now: all 5 phases clean, 9 files, 0 errors.
- DEFECT found: deputy_monitor's dry run (any unknown arg, incl. --help) still runs recovery subprocesses. It ran capital_efficiency_agent.py on the VM, which rewrote data/capital_efficiency_report.json at 05:47Z (a report refresh, no trade/queue write). Fix candidate: gate recovery subprocesses on dry_run, failing test first.
- Orphan files: manual_pick_mke.py present on VM (5,349 B, Nov 24, mode 600); pregenerate_lessons.py absent (archived 11-12). Nothing deleted.
- Open rows naming them (live files only): manual_pick_mke 16 (cit_code_inspection 8, issue_tracker 8 ASSIGNED); pregenerate_lessons 63 (cit_approved_proposals 28, cit_implementation_queue 28, problem_lifecycle 2, chairman_action_required 2, chairman_decision_queue 1 escalated_to_board — leave as is, cit_pending_proposals 1, problem_loops 1). Closing them needs Jack's OK (data change).
- Backfill at 05:49Z: batch 1,001-1,050 of 4,104, 114,000 written, 9,839 skipped, no errors (~25%).
