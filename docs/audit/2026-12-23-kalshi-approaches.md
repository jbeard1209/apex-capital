# Kalshi: what was tested on 2026-12-23, and what is left

Thread "Find a profitable Kalshi approach". Paper analysis only. Kalshi stayed halted; no arm, halt, counter or cap file was touched; no account calls.
Data: a read-only VM snapshot (Dec 23 01:03Z) and public Kalshi prices, both on the private `jbeard1209/apex-reports` branch `claude/project-thread-5yuyxc` under `research/kalshi-2026-12-23/`. Companion study (maker vs taker on 496k trades): `/mnt/project-files/audit/2026-12-23-kalshi-tape-backtest.md`.

Returns are per $1 contract after Kalshi's taker fee (7% x P x (1-P), rounded up per order) unless marked maker. "t" counts events (not contracts) as independent.

## 1. Near-certainty band (90-99c) — DROPPED by the Chairman 2026-12-23
VM `kalshi_predictions.json`, 31,481 settled current-regime markets, 13,860 events.
| Trade | Per contract |
|---|---|
| Buy YES at the ask | -2.5c (se 0.2) |
| Buy NO at the ask ("sell-side path") | -4.3c |
| Rest a YES bid, filled when a later ask crosses it (257k quote snapshots) | -4.1c (1,205 fills) |
| Rest a NO bid the same way | -2.4c (1,992 fills) |
| Buy YES, spread under 1.5c only | -0.2c (se 0.4) |
Maker fills happened only when the price moved through the order, i.e. against us. Jack chose "drop, scan-only"; `kalshi_calibration.CHAIRMAN_DECISION` records it so the row stops re-raising, and re-opens the question only if the cost verdict reads HARVESTABLE.

## 2. Weather-edge bot: why real lost while paper won
Live and paper never ran on the same days (paper Nov 25-Dec 2 and Dec 12-23; live Dec 2-12). All 53 settled bets: 19 won; the prices implied 19.4; the bot's own forecast implied 30.7. Brier: model 0.244, market 0.178. The market was right and the model overconfident, mostly on 15-25c "no rain" sides (25 bets under 30c won 4, -35%). The report's paper "+$9.18" is $4.00 settled plus $5.18 marked on 4 open positions.

## 3. Bracket arbitrage
Nested "above X" ladders, VM snapshot of 40,954 rungs: 0 of 33,584 pairs pay after fees.

## 4. Late-day high temperature (observed max vs bracket prices)
10 cities, 492 city-days (Nov 2-Dec 21), hourly METAR max from IEM vs the latest hourly Kalshi book at 12/14/16/18/20 local standard time. Brackets already below the observed max had no bid left by the next hourly book; buying the bracket that holds the max so far lost 1-11c at every hour. No edge at hourly speed. Trap found: falling back to an older two-sided quote when the latest book was one-sided produced a fake +6c (t=12) edge — always use the latest book.

## 5. Sportsbook line vs Kalshi game price
NBA, NHL, NFL and college football game-winner markets, Nov 2-Dec 21: 1,154 team-sides in 625 games, matched to DraftKings open and closing moneylines from ESPN (vig removed).
- Accuracy (Brier, lower is better): Kalshi 1h before start 0.2128, DraftKings close 0.2126, DraftKings open 0.2179. Kalshi is as sharp as the closing line and sharper than the opening line.
- Buying every side at the ask 1h out: -2.4c (t=-3.5), the taker fee and spread.
- Buying when the DraftKings OPEN line (known in advance) beats the Kalshi ask: -2.9c (319 bets), worse with bigger margins.
- Buying 6h out when the DraftKings CLOSE beats the ask by 3c+: +15c on 27 bets (t=1.7). This uses a line that did not exist yet at 6h, so it is look-ahead, not a strategy; it only says Kalshi sometimes moves later than the books. Testing it honestly needs a live odds feed recorded going forward.

## 6. What has evidence
From the tape study: taking liquidity loses after fees in every category; resting maker orders are about break-even overall and positive in mentions markets (30-95c), the cheap side of weather (15-30c) and sports at 30-50c, but our $1 orders would sit at the back of the queue, so the only honest test is a paper maker mode that logs which of our bids would have filled.

## Scale
At $1/market and $3/day, a real +5% edge earns about $0.15/day. Any approach here is a proof-of-edge experiment first; only a proven edge justifies raising caps.
