# Every past trade traced to a team (2026-12-26, read-only)

Script: `docs/audit/2026-12-26-trade-trace.py`. Per-lot file: `docs/audit/2026-12-26-trade-trace-lots.csv`
(587 rows, one per opening fill, with team, confidence and the evidence).
Ran on the Mac against copies of the VM's data/ and logs/ and a fresh Alpaca export (all pulled 12-26 ~19:05 UTC).
Nothing on either host or at the broker was changed.

## Answer: lifetime profit and loss by team (inception 2026-03-23 to 2026-12-24)

| Who had the idea | Lots | Proven | Likely | Unknown | **Total $** | Win % (closed) |
|---|---|---|---|---|---|---|
| **Macro/ETF** (pod3 ETF board) | 66 | 0 | 66: +945 | 0 | **+945** | 50 |
| **R&D** (research team picks, incl. 7 lots where the lane is unclear: +76) | 133 | 59: +1,336 | 74: −2,508 | 0 | **−1,172** | 33 |
| **FI** | 4 | 4: −122 | 0 | 0 | **−122** | 0 |
| **First Eagle** (Jack's 2 manual buys) | 2 | 2: −10 | 0 | 0 | **−10** | 0 |
| **ML** | 0 | | | | **0** | – |
| *Not a team: Manager's own picks (ReviewAgent watchlist scanner + ADDs)* | 23 | 20: −1,737 | 3: −918 | 0 | **−2,655** | 13 |
| *Not a team: SH hedge rule* | 258 | 258: −2,674 | 0 | 0 | **−2,674** | 38 |
| *Not a team: momentum-short rule (main.py)* | 31 | 0 | 31: +233 | 0 | **+233** | 33 |
| *Unknown* (12 of them are "R&D or ReviewAgent": +139) | 70 | | | 70: −226 | **−226** | 35 |
| **Sum of lots** | 587 | 343 | 174 | 70 | **−5,682.75** | |

**It adds up to the broker.** Equity $94,363.45 − $100,000 = −$5,636.55. Lots −$5,682.75. Gap +$46.20 =
dividends +$83.35 and fees −$37.15, to the cent. Rebuilt lot quantities equal the broker's 14 positions exactly.

**The live scoreboard agrees.** `data/scoreboard.json` (12-25 row): lots −$5,682.75, gap +$46.20, First Eagle −$10.21,
Legacy −$5,672.54, status RECONCILED. It only has First Eagle and Legacy books, so the per-team split above is not on
it (see H6).

## What changed from the 12-23 ranking
- The "Manager buys −$6,949" line is gone. Of the Manager's 134 non-SH lots, 96 were **R&D research picks (−$5,591)**:
  40 proven by order id (−$4,293), 56 likely. 3 were ReviewAgent's own (−$918), 7 R&D lane unclear (+$76),
  28 still unknown (−$961).
- The 12-23 script counted every `pod1_rd` claim as R&D. But `pod1_rd` claims also hold ReviewAgent's buys
  (manager_agent `_resolve_pod_id` sends "review" to pod1_rd). ReviewAgent's 23 lots (−$2,655) are now their own line.
- R&D's record splits in two by order stamp (not by date, so the months overlap in Aug–Sep).
  **Unstamped orders (Mar–Sep, mostly the Mac): +$4,344 on 30 lots** (19 proven +$5,629, 11 likely −$1,285).
  **Manager-stamped orders (Aug–Dec, mostly the VM): −$5,515 on 103 lots** (40 proven −$4,293, 56 likely −$1,298,
  7 lane unclear +$76). +$4,344 − $5,515 = −$1,172 (R&D's total, rounded).
  The worst names (CLOV, JCI, PCG, AMGN, NUE, SNAP, HASI, HOOD) are all Aug–Nov.
- Macro/ETF rises from +$585 to +$945: 19 more ETF Pod 3 buys (stamp `main`, Step 4d) that had no claim.
- The 31 `main` shorts are main.py's momentum-short rule (`trader.manage_momentum_shorts`, the only short opener), +$233.
- First Eagle's own lane agents (fe_*) sit inside the R&D research cycle and were approved by the Manager in July
  ("via Agent fe_familybusiness" etc.), but none of their picks shows up as a traced fill. FE's real record is 2 trades.

## How each lot was decided (first rule that fits wins)
**Proven** (343): the order id is tied to a source: log "✓ Executed (order: id)" with "(via X)" (93 ids, Mac logs
Mar–Nov + VM Dec 21–26), `execution_quality.json` (VM, Mac, 10 git versions), `manager_decisions.json` executions,
`state.json` buy_log with a real source, `fi_execution_log.json`; or the instrument/id says it (SH, `chairman-` ids).
**Likely** (174): approval naming the source the same or prior day (28,717 approval lines + both hosts' last 50
Manager runs); a pod claim naming the source; a pod3 retired claim; or the code path:
- stamp `main` + buy (not SH) → ETF Pod 3 Step 4d; stamp `main` + short → `manage_momentum_shorts`.
- Manager NEW buy of a name **not** on ReviewAgent's hard-coded 50-name watchlist → it can only have come from research
  picks. Checked on the proven set: 64 proven NEW buys, 0 counter-examples (every ReviewAgent NEW buy is a watchlist name).
**Unknown** (70): no record survives. Each row lists any approvals/picks within 10 days and whether the name is on the
watchlist. 41 are unstamped Mar–Sep (+$697), 17 Manager Aug–Nov (−$1,062), 12 a bare pod1_rd claim (+$139).

## Missing records found (logged in audit/open-bugs.md, section H)
- VM logs are pruned after ~6 days, VM backups keep 3 days, `manager_decisions.json` keeps 50 runs and
  `execution_quality.json` 200 rows. So for Aug 15–Dec 20 (the VM era) nothing but the order ids survived.
- `state.json` buy_log writes source "Manager" (90 rows), not the agent that proposed the buy.
- `pod_allocations.json` retired claims (112) carry no source.
- `_resolve_pod_id` books ReviewAgent and every unrecognised agent (fe_*, macro sector agents) to pod1_rd: the root
  cause of G13 and of pod1's ledger saying −$4,009.
- Scoreboard: no per-team books; FE row shows peak capital $0 and SPY-same-money $0 for 2 closed lots ($2,342).
- PR 127's team tag on orders is live but has stamped 1 order since (frozen), so it is not yet proven on a real buy.
