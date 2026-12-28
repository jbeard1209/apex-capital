# M07: Board meeting & deputy board (pass 1)

Run: 2026-12-28, `recurring`. Host MAC (MacBook-Air-173.local), pwd `/Users/jackbeard/Claude investment strategy`,
worktree `/Users/jackbeard/apex-audit-2026-12-28`. VM reachable; deploy_stamp sha b19f58d (= origin/main);
md5 of board_meeting.py, deputy_board.py, board_issue_ledger.py identical Mac vs VM.

## Gates
- **F1 PASS** (n=588 combos). `bm._vote_one` with confidence in {85, 75.0, "85", "HIGH", None, NaN, "", [], {}, True, "85%", -5, 1e9}
  x 6 severities x 7 categories (LLM tie-break stubbed): `F1 combos n= 588 raised= 0`; missing-key row also OK.
- **F2 PASS** (n=719 VM queue rows, 9 categories: BUG_FIX 140, IMPROVEMENT 171, ARCHITECTURE 346, STRATEGY 20,
  INTEGRATION 29, LOGIC_ERROR 8, VISION 2, NEW_FEATURE 1, `risk` 2). None are dropped: categories outside the
  deputy sets (NEW_FEATURE, lowercase `risk`) fall through to the full board, which votes on any category.
- **L1 PARTIAL -> fixed.** Only 4 board logs survive on the VM (12-23, 24, 25, 28; 5 meetings incl. an extra 00:13
  run on 12-28), and `board_vote_status.json` is overwritten each meeting, so "last 10 meetings" is unauditable.
  Evidence we do have: 12-23 12 approved/3 rejected; 12-24 8/1; 12-25 2/1; 12-28 00:13 5/2; 12-28 13:30 2/2; today's
  14:02 status pending=1 deferred=1 voted=0 (a deferral, counted as done by `_board_vote_beat_counts`).
  Fix: `data/board_vote_history.json`, one bounded row per meeting (400 cap). Test `TestBoardVoteHistoryIsKept`.
  Takes effect on the VM only after Jack deploys.
- **L2 PASS** (n=24 deputy runs 12-23..12-28 in `logs/cit_*.log`): deputy is invoked from `cit_director.py` (01:00,
  10:00, 16:00, 22:00 crons). Heartbeat `deputy_board` 2/2 at 2026-12-28T01:23Z; `board_vote` 1/1 at 14:02Z.

## Findings
| # | Sev | Finding | Disposition |
|---|---|---|---|
| 1 | C | No history of board meetings (above) | Fixed in PR |
| 2 | B | Deputy board has approved 0 and rejected 0 in all 24 runs in 6 days; it only hands to the full board (2 deferred on 4 evenings). Heartbeat counts a hand-off as done, so liveness stays green. Hand-off is a consequence, but the deputy tier adds no decisions | Owner: Chairman/board (does the deputy tier still earn its keep?). Open chairman item for deputy_board liveness looks stale vs heartbeat 2/2: Jack to close |
| 3 | C | `loop-sig-*` ARCHITECTURE rows (88 in pending, ts 12-28 14:55) are re-filed by the problem lifecycle sentinel after each meeting and then skipped as "already approved and still in force" (86-88/day). Working as designed, but `times_reseen` inflates daily | Accepted; CIT note |
| 4 | C | `cit_clarification_requests.json` is 8.7 MB (8,728 rows, one proposal LTIA-20260817201639 = 4,524 rows, ended 2026-11-09); current rate 1-4/day. Read whole by deputy each run | CIT proposal: archive ANSWERED/STALE rows older than 30 days |

Not examined: `board_issue_ledger.py` line by line (727 lines) - left for pass 2.
