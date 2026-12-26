# M05: Kalshi scanner, calibration, mirror (pass 1, 2026-12-23)

Host: MacBook-Air-173.local, pwd /Users/jackbeard/Claude investment strategy (MAC); worktree
/Users/jackbeard/apex-audit-2026-12-23. VM reachable (uptime 130 days). Read-only on prod.

## Freshness
`md5` of kalshi_scanner / calibration / mirror_paper / mirror / watchdog / client on Mac
worktree (origin/main bc222ca) vs VM `md5sum`: all 6 identical. deploy_stamp.json sha bc222ca,
2026-12-23T05:46Z. **PASS, n=6 files.**

## Gates
| Gate | Result | Evidence |
|---|---|---|
| F1 book-less market excluded, never priced at 0 | **PASS** n=6 synthetic markets | `kc.tradeable/two_sided` on ask 0.0, ask None, ask 1.0, bid 0.0, ask "nan", valid: only the valid one is two-sided; `find_disagreement_candidates` stats `seen 6, no_two_sided_book 5`. A bid-less ask passes `tradeable` but not `two_sided`, and the scanner uses `two_sided` |
| F2 mirror acts only in 98-100c x 1-7d | **PASS** n=2992 | VM: independent recompute of the prospective slice from the raw ledger = 2992 settled / 9 pending / 74 NO wins (2.4727%), identical to `kalshi_mirror_paper_report.json` (2992 / 2.4733%). Mirror arm file absent on VM (`os.path.exists` False). Report `ready:false` |
| B1 calibration table recomputed from raw resolved set | **PASS** n=31,826 settled (35,066 raw, 0 voided) | VM: independent bucket counts and observed rates match `reliability_curve()` in all 7 buckets, 0 mismatches, 31,826 of 31,826 bucketed |
| L1 resolved n grows | **PASS, with a finding** | settled per ISO week 45..52: 2693, 1383, 259, 122, 136, 66, 75, 20 (wk52 partial). Still growing; the rate fell once the current regime replaced the old one. Watchdog: `total_settled` 31,481 in-rule, all gates MET |
| Suite | **PASS** | Full `test_pipeline_smoke.py`: baseline `Ran 2083 ... OK (skipped=17)`; after the fix `Ran 2085 ... OK (skipped=17)` |

## Findings
1. **Stuck rows were never re-asked (fixed in PR).** `_resolve_priority` demotes a closed
   row after 10 empty looks and its docstring says it is still looked up "on any run with
   budget to spare, nearly every run once the queue is healthy". With 3,240 pending
   against a 400 budget (2,569 are 30-90d contracts that cannot settle yet) there is never
   spare budget. VM: 90 rows closed >48h and unsettled, 74 of them at exactly 10 looks and
   outside today's window (oldest close 2026-08-24), 0 settled since. Kalshi was slow on
   them, so they are a biased slice and the calibration silently excludes them. The
   watchdog's `RESOLUTION_STALLED` (>=20 overdue) is the alarm and was already standing, so
   this was detected but had no mechanism to clear. Fix: `STUCK_RECHECK_PER_RUN = 20` slots
   reserved inside the budget, oldest `last_lookup_at` first. Two tests added; both FAIL
   without the fix and pass with it. Takes effect on deploy (Jack).
2. **The mirror's "PROVEN" edge did not replicate prospectively.** Historical slice: EV_net
   +1.016c (n=2695). Prospective since 2026-09-28: EV_net +0.142c, CI-low -0.356c, n=2992 over
   85 days, so the 0.5c floor and CI>0 gates both fail and the arm gate correctly stays
   shut. Not a bug: the gate did its job. Disposition: Chairman is told in the summary;
   INTENT_REGISTER 3.3 says "Proven"; read it as "proven in-sample, prospectively
   unconfirmed" until the gate passes.
3. **Premise verdict is DEAD / UNHARVESTABLE** on n=31,481 (quoted 95.1% vs settled 93.5%,
   cost 2.5c > 1.82c edge). Already on the Chairman queue as the KALSHI BUILD-OR-DROP items,
   24 days overdue. Not a new finding; recorded so the loop is visible.
4. Smoke suite writes tracked `data/*.json` files (agent_status, firm_channel, etc.) into the
   worktree. Same leak class as the 2026-11-12 queue leak. Not committed here.

## Not done
- `kalshi_watchdog.py` was not executed: it writes the Chairman queue and firm channel.
  Read its logic and the VM's last state file (measured 2026-12-22 12:15, in-rule n=34,620).
- The hourly report (3.8) and the weather-edge are M04/other scope.
