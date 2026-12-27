# M06: Pods, budgets and boards (pass 1, 2026-12-25)

Host: MacBook-Air-173.local, pwd /Users/jackbeard/Claude investment strategy (MAC); worktree
/Users/jackbeard/apex-audit-2026-12-25 (origin/main 428e86a). VM reachable (up 132 days). Read-only on prod.

## Freshness
`md5` of pod_ledger, etf/rd/ml_pod_board, fi_pipeline, fi_executor, fe_pipeline, tech_short_pod,
pod_health_monitor, manager_agent: Mac worktree vs VM `md5sum`, 10 of 10 identical. deploy_stamp
sha 428e86a, 2026-12-23T23:48Z. **PASS, n=10.**

## Context found first
Chairman froze all new exposure on 2026-12-23 (`data/buy_pause.json`: freeze, expires 2036,
"freeze all teams except First Eagle"). Every pod is therefore idle by a recorded decision as of
that date. Gates below separate "idle by freeze" from "idle by accident".

## Gates
| Gate | Result | Evidence |
|---|---|---|
| F1 budget formula edge cases | **PASS** n=15 checks | Sandboxed `rebalance_budgets` (ledger path rebound to a temp file): no cash -> deployable 0; cash under the 20% floor -> 0; the 2026-11-09 short-heavy numbers (equity 96,021, cash 112,877, shorts 16,856) -> 76,816.80 = cash - shorts - 0.2*equity; short sign-agnostic; headroom_total == deployable; idle pod gets 0 and budget == deployed; weights sum to 1 and none above 0.60 with 3 pods; NaN/None returns, NaN/None cash do not poison anything. One FAIL found (see finding 1), fixed. |
| F1-live identity on the VM | **PASS** n=3 pods | `budget_rebalance` 14:10Z: equity 94,363.45, cash 36,941.59, shorts 4,394.39, floor 0.2 -> recomputed deployable 13,674.51 = stored; sum of pod headroom 13,674.51 = headroom_total; weights 0.4605 + 0.5395 = 1.0; each pod's `budget_remaining` equals its plan headroom. pod2_ml idle (0.0). |
| F2 every pod verb has an executor | **FAIL (FE), PASS (others)** | Manager: `_canonical_action` rejects unknown verbs loudly, `EXECUTABLE_ACTIONS` pinned by an existing smoke test. FI emits only STRONG_BUY/BUY/WATCH and its executor always buys. **FE: `fe_approved_picks.json` (LEN conviction 5, MoS 43.6%; RNR) has no consumer that places an order.** `grep -E "submit_buy|submit_order|MarketOrderRequest" fe_*.py` returns nothing; manager_agent/main never read the file. `risk_gate.set_freeze` docstring says it outright: "fe_pipeline places nothing". |
| B1 approved ideas vs orders, 30 days | **PASS with finding** | VM manager_decisions: 50 cycles 12-17..12-25, 5 executed orders, all SH SELL (unwinding the hedge). The 12-25 cycle's buys are refused `BLOCK_BOARD_PAUSE`; the ETF pod re-submits 3 buys (XLP/XLU/XLY) each day and all are `submit_failed` for the same reason. 490 refusals in 30 days (rd price-theory item, risk_gate_log). Nothing is silently lost: every non-order has a named reason. |
| L1 last order per pod, idle must be a decision | **PASS with findings** | RD/ETF/ML: idle since 12-23 by the Chairman freeze (recorded). FI: last real execution 2026-06-16 (4 ever); `.fi_armed` absent, shadow log current to 12-24 (87 shadow rows): designed, arm is Chairman's. FE: no order path (F2). Order ledger `team` field is "?" on 513 of 514 rows (tag only just added in #127), so per-pod order dates come from the pods' own logs, not the ledger. |
| Suite | see run log | Full `test_pipeline_smoke.py` before/after, below |

## Findings
1. **Negative equity ADDED to deployable cash (fixed in PR).** `deployable = cash - shorts -
   floor_pct*equity`; with equity -1,000 and cash 5,000 the result was 5,200. Harmless today, but
   the one moment the sign matters is a blown-up account. Equity now floors at 0. One test added
   (FAILS before, passes after).
2. **First Eagle approves picks that nothing can execute.** The Chairman exempted FE from the freeze
   (12-23) expecting it to be the one trading team; FE's board approves LEN and RNR every day and
   the file has no reader that orders. Not new behaviour (the freeze code knows), but it means the
   exemption exempts nothing. I did not build an FE executor: it is a new order path, so it is a
   Chairman decision. Filed in NEEDS_JACK-style summary below; a liveness alarm "FE approved picks
   older than N days with no order" is the cheapest thing to add once the path exists.
3. **Frozen pods keep receiving cash.** 100% of the 13.7k deployable cash is allocated to pod1_rd
   (46%) and pod3_macro (54%), both frozen. Harmless (headroom is not spent) but pod3's board and
   the ETF orders file re-propose the same 3 buys daily. Candidate: boards skip proposing while a
   freeze is in force. CIT proposal.
4. Smoke suite rewrites tracked `data/*.json` in a worktree (same leak class as 11-12). Not committed.
