# M04 — Kalshi copy-trader / manager / scout (pass 1)

Run 2026-12-10, host `MacBook-Air-173.local` (MAC), worktree `apex-audit-2026-12-10`, branch
`audit/M04-kalshi-copytrade-2026-12-10` off `1c63cf8`. This desk spends **real money**.
Nothing on production was written: no orders, no arm or halt files, no deploy, no cron edit.

**Gate 0 (freshness): PASS, n=7.** `deploy_stamp.json` says `d8b4986` (2026-11-25), but md5 of
`kalshi_copytrade.py`, `_manager.py`, `_scout.py`, `_backtest.py`, `kalshi_client.py`,
`kalshi_weather_edge.py` and `liveness.py` on the VM matched this tree before the fixes below.

## Gates

| Gate | Result | n |
|---|---|---|
| F1 $1 / $3 / 15–85¢ enforced, with boundary tests | **PASS** (one hole fixed, finding 3) | 8 band edges, 6 + 10 fills, 58 live openings |
| F2 halt stops within a cycle; −$6 breaker writes it | **FAIL on VM → fixed here** (finding 2) | 3 halt tests, 33 live books |
| F3 no trade unarmed; arm files written only by a human | **PASS** | 6 unarmed combinations; ≥4 files scanned |
| B1 replay the chosen trader, last 30 days | **PASS, in-sample only** | 2000 fills, 109 copies |
| L1 cycles / orders / refusals / shard cash | **PASS** on the numbers; finding 1 | 1440 cycles |
| L2 halt file | **PASS** — absent | 1 |
| Full `test_pipeline_smoke.py` | see bottom | |

The copier already had 98 tests in 13 classes (caps, unarmed, halt, breaker). Missing were the
exact 85¢/86¢ edges and any case for findings 1–4. `TestKalshiRealMoneyGates` (15 tests) adds them.
With the three fixed source files stashed back to `main`, 6 of the first 14 fail
(`FAILED (failures=5, errors=1)`); with the fixes they pass.

**One behaviour change to an existing test.** `test_repeated_order_errors_halt_the_copier` raised a
generic error four times in one market. That is now "outcome unknown" and uses up the market's cap,
so the order is not retried there. The test now raises an explicit exchange rejection (its stated
meaning). A new test shows three timeouts in different markets still halt.

### F1
Tests: YES/NO at 0.85 and 0.15 order, 0.86 and 0.14 skip; six fills in one market spend ≤ $1.00;
ten markets spend ≤ $3.00 and hit "daily cap".
Live history (VM ledger):
```
first per-market skip ['2026-11-09T15:15:09']
live openings 58 since 11-08 48 cap breaches 6 band 7 last 2026-11-07T16:11:29
```
All breaches are 11-05 to 11-07; none in the 48 openings since. The per-market cap was committed
11-06 03:12Z (`f8286ed`), yet one market took 3 × $0.92 on 11-07. The likeliest reason is that
the VM had not been deployed yet; that is **not proven**.

### F2
Halt file present → the next pass places nothing. Three order errors write it inside the same pass.
The breaker writes it at −$7 and not at −$5. It runs from the Manager, which is **hourly** on the VM
(documented as every 15 minutes; restore already queued for 12-19), so a breaker trip can lag 60 min.

### F3
`armed()` is false unless both arm files say live. No `*.py` writes either one. The weather-edge
strategy's scheduled self-arm (a separate decision file) is a designed, approved exception.

### B1
`kalshi_copytrade_backtest.py worthwhile.platypus1457 ... --pages 20` on the VM:
```
worthwhile.platypus1457  2000 fills/ 29.3d  copy 32%  capped: $ 23.56 on 106 mkts, open $-0.04
```
The replay leaves out the live-game filter, so it was split by game start time:
```
not a game                orders  4 settled mkts  3 wins  1 pnl  +0.29 on  2.55
filled before game start  orders 59 settled mkts 58 wins 38 pnl  +8.49 on 35.08
filled after game start   orders 46 settled mkts 45 wins 32 pnl +14.78 on 30.00
```
**Do not read this as an edge.** The scout chose this trader on this same record, fills are
simulated, and the live filter would block most of the third row. The actual live record of
copying is **−$11.43** (all strategies −$16.10 on $32.24; weather-edge −$4.67 of that).

### L1 / L2
```
journalctl --since "24 hours ago" | grep -c "kalshi_copytrade.py --run-for"   -> 1440 (expected 1440)
ledger 2954 rows; last 24h: 2 placed, both weather-edge; 0 skips
shard cash {0: 4.28, 1: 19.12, 2: 0.0, 3: 0.60}  -> the bot's shards 0 and 1 are funded
leaders ['worthwhile.platypus1457']  $1.00/market  $3.00/day  halt file: absent
errors, all time: 6, all explicit exchange rejections (11-09, 11-11)
```
The last order the **copier** (not weather-edge) placed was 2026-11-25.

## Findings

| # | Sev | Finding | Disposition |
|---|---|---|---|
| 1 | A | Liveness alarm G06 could not fire. The scout followed nobody 11-25 → 12-09, the copier wrote nothing, and its heartbeat was `0 of 0` = OK the whole time. Same for every feed hidden or failing | **Fixed**: beats only when a followed trader's feed was read, so 48h of that goes STALE |
| 2 | A | Breaker's 7 days ran from the **opening** date. A position held over a week counted while open, then vanished when it settled as a loss. Live: figure was −$3.20, correct figure −$4.61 (limit −$6) | **Fixed**: runs from settlement. Would not trip on deploy at current numbers |
| 3 | B | An order that timed out or got a 5xx was charged $0 against the caps, so it could be bought again although it may have filled | **Fixed**: unknown outcomes use up the cap; explicit rejections still do not. No past row changes |
| 4 | C | `scout --dry-run` rewrote the report whose age tells the Manager the scout ran | **Fixed** |
| 5 | C | Garbled sentence in the copier's docstring | **Fixed** |
| 6 | B | Code defaults are $5/market and $20/day, looser than the approved $1/$3. If the config file is unreadable, both strategies silently use them (hard maximums are $25/$100) and the breaker moves from −$6 to −$40. The VM config is correct today | **Jack**: changing a cap needs your request |
| 7 | B | While halted, leaders' exits are paper too, although the docstring says exits are always allowed | **Jack** (design choice) |
| 8 | C | The order is sent before its ledger row is written; a crash between loses the record. `client_order_id` is sent but never reconciled | Open: pass 2 |
| 9 | C | One failed fetch can drop a leader and start a 14-day cool-off | Open: pass 2 |
| 10 | C | Backtest replay (which the scout ranks on) omits the live-game filter | Open: M16 / pass 2 |
| 11 | C | Manager is hourly, documented as 15 min | Known; 12-19 mass-fix queue |

**After deploy:** expect a liveness alert whenever the desk is idle for 48h, including when no
trader qualifies. That is the point: it says the copier is not able to copy anyone.

## Full suite
`/usr/bin/python3 test_pipeline_smoke.py` (placeholder credentials, `APEX_HOST_ID=mac`), run after the
last code change:
```
Discovered 257 test class(es) in test_pipeline_smoke.py
Ran 2063 tests in 180.097s
OK (skipped=9)
```
The first run failed 5: one was the test described under F1–F3; four needed the ignored files
`data/hr_history.json` and `data/historical_13f.db`, absent from a fresh worktree.
