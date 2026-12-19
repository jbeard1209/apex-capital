# Mass-fix queue run, 2026-12-19

The queue is `2026-12-19-mass-fix-queue.md`. This run worked from a cloud clone, which can't ssh to the VM. A Remote Control probe of the Mac and VM is waiting for Jack's Allow, and every row marked HOST below needs that probe.

## Fixed in PR #107 (not deployed)
| # | Item | Root cause / change | Proof |
|---|---|---|---|
| 4 | Price features empty in live snapshots | `data_collector.collect_snapshot`, the only daily writer, never wrote the four columns. `price_feature_backfill.py` was on no scheduler and hardcoded the VM path. Both now share `predictive_model/price_features.compute_features`, and the writer fills the columns at insert time. | `TestLiveSnapshotsCarryPriceFeatures` failed first, passes now. Checked against real yfinance (AAPL, MSFT) |
| 10 | 7% single-name cap was only on the submit_buy path | `risk_gate.position_pct_shadow` runs from the order_ledger choke point and logs `SHADOW_BLOCK_POSITION_PCT`. It blocks nothing. | `TestSingleNameCapIsMeasuredAtTheGate` |
| 18 | Only the latest reconciliation report was kept | `data/reconciliation_history.jsonl` (gitignored) keeps the last 1000 runs | `TestReconciliationKeepsAHistory` |
| 20 | Fresh-clone test failures | 5 tests need gitignored host data or treat any machine as a prod host. They now skipTest and say why. | Full suite on a fresh clone: 2064 run, OK (18 skipped) |

After the deploy (needs Jack's OK), run on the VM: `price_feature_backfill.py` to fill the NULL live rows, then `model_test_harness.py`, and compare `walk_forward_auc_mean` and `edge_over_baseline` against `data/model_test_report.json`.

## Closed with no code change
| # | Item | Finding |
|---|---|---|
| 11 | Kalshi leader backtest gate too weak | Already fixed 2026-11-20 (PR #80): `BT_MIN_SETTLED = 30`, `BT_MIN_T = 2.0`, at least 30 days of history, and at least 3 of 4 periods up |
| 19 | Tests write into live data | `claude/suite-cannot-write-live-queue` is already an ancestor of main |
| 22 | Copier and manager disagree on spend | By design: `_in_mode` charges only real orders to the live $3 cap, and paper rows are counted separately (11-09 postmortem). Not a bug |

## Still open
| # | Item | Blocker |
|---|---|---|
| 1 | Kalshi `consecutive_errors` stuck at 3 | Jack said no reset on 11-19. Needs his explicit call |
| 2 | Board approvals reach no executor (115 rows had no handler) | HOST: needs the VM `no_handler_sample` to choose which handlers to add. This overlaps the fixer-layer thread |
| 3 | LLM "credit balance too low" | HOST |
| 5 | VM not running PR #99 | HOST, then a deploy with Jack's OK |
| 6 | Manager cron runs hourly, not every 15 min | Confirmed in the repo snapshot of the VM crontab (captured 12-10): `45 * * * * ... kalshi_copytrade_manager.py --check`. Changing it needs Jack's OK |
| 7, 8, 9, 12-17, 21, 23-25 | See the queue | HOST, or Chairman decisions (#9 single_writer enforcing) |

## Also noticed
- In a cloud container, `single_writer.this_host()` returns `vm` because the container's hostname is `vm`. It is harmless because cloud places no orders. It is still a trap for any check that treats the tag `vm` as the production VM.
- `wiring_audit.py` in a cloud clone reports 2 violations, both stale coherence and internal-audit reports in the repo copy, not live state.
- `logic_team.py` **acts** when run, re-running agents such as fe_pipeline. Don't run it as a read-only check.
