#!/usr/bin/env python3
"""
APEX CAPITAL — KALSHI COPY-TRADER
=================================
Follow named Kalshi traders and copy their trades seconds after they make them.

Chairman decision, 2026-11-04: "Live now, tiny caps". This replaces the
research-only posture of docs/kalshi_build_plan.md for THIS strategy only.

WHERE THE SIGNAL COMES FROM (measured 2026-11-04, not assumed)
--------------------------------------------------------------
Kalshi's official trade tape (`/trade-api/v2/markets/trades`) is anonymous.
The Social layer is not: `GET /v1/social/trades?nickname=X` returns a profile's
fills with millisecond timestamps, unauthenticated. Polling three visible
profiles for 4 minutes, a new fill appeared a median 2.1 s after its
`create_date` (n=16, max 16.2 s). Fast enough to copy.

The catch is coverage. That endpoint answers `visibility_state: "hidden"` for
0 of the top 40 traders by projected P&L and for 97 of the top 100 by volume.
Most of the people worth copying cannot be copied. `--add-leader` checks this
up front so a hidden profile is refused, not silently followed forever.

The endpoint is undocumented. It can change shape without notice, which is why
every field is parsed defensively and an unrecognised row is skipped, never
guessed at.

WHAT GETS COPIED, AND WHAT DOESN'T
----------------------------------
Only fills where the leader was the TAKER. For those, `taker_side` and
`taker_action` are the leader's own order, and they crossed the spread exactly
as our immediate-or-cancel copy will. Verified against the public tape on
2026-11-04: the social `price_dollars` is the YES price of the fill.

Maker fills are skipped. The row's taker_* fields then describe the
counterparty, and checked against the public tape they do not reliably say
what the leader did. Guessing a direction is how a copier ends up on the
opposite side of the person it follows.

    leader (taker)      our V2 order (YES book only)
    buy  yes        ->  bid, opens
    buy  no         ->  ask, opens        (selling YES = buying NO)
    sell yes        ->  ask, reduce_only  (exit; only what WE hold, see exit_check)
    sell no         ->  bid, reduce_only

Opening trades priced outside [MIN_PRICE, MAX_PRICE] are skipped: the visible
high-volume profiles are bots trading 1c and 99c contracts by the thousand, and
at those prices a single contract's fee is most of the edge. The band was
5c-95c until 2026-11-06, when it let through a 6c longshot that Jack (rightly)
called a lottery ticket: $2.55 for a $42 payout. It is now 15c-85c, measured
on the price of the side we actually buy (the band is symmetric, so YES at
p and NO at 1-p are judged alike).

Only trades younger than `max_age_s` are copied. On a leader's first poll every
existing trade is marked seen and NOTHING is copied — following someone must
never mean buying their last 100 trades.

THE CAPS (the whole reason this is allowed to be live)
------------------------------------------------------
per_trade_usd (default $5) and per_day_usd (default $20, UTC day) come from
data/kalshi_copytrade_config.json. per_trade_usd is the most we will ever put
into ONE MARKET, fees included, summed over every copy we make in it — not a
cap per leader fill. Until 2026-11-06 it was checked per fill, and one leader
order that filled in three pieces was copied three times at ~$0.85 each:
$2.55 into one 6c market under a "$1 per trade" cap. Both are clipped to HARD_MAX_* in code so a
typo in that file cannot authorise $5,000. max_days_to_settle (default 30, clipped to HARD_MAX_DAYS_TO_SETTLE) skips
opening any market expected to settle further out, or whose date cannot be
read. An opening into a sports game being played right now (halftime
excepted) is skipped, and so is one whose game state cannot be confirmed
(see game_state). Exits are always allowed: blocking
an exit costs money with no ceiling (same asymmetry as single_writer.py).
Three consecutive order errors write data/.kalshi_copytrade_halted and stop
all copying until the Chairman deletes it.

ARMING (Chairman only — Claude never writes these files)
--------------------------------------------------------
Live orders need ALL of:
  1. KALSHI_ENV=live in .env, plus KALSHI_API_KEY_ID / KALSHI_PRIVATE_KEY_PATH
  2. data/.kalshi_armed            {"env": "live", "armed": true}  (kalshi_client)
  3. data/.kalshi_copytrade_armed  {"env": "live", "armed": true}  (this file)
Missing any one, the copier still runs and writes what it WOULD have done to
the ledger with status "paper". All three are gitignored, so arming is per-host
by construction: arm the VM only, or two hosts copy every trade twice.

Usage:
    python3 kalshi_copytrade.py --add-leader NICK     # refuses hidden profiles
    python3 kalshi_copytrade.py --remove-leader NICK
    python3 kalshi_copytrade.py --check-key           # signed balance read, spends nothing
    python3 kalshi_copytrade.py --run-for 55          # poll loop (cron: every minute)
    python3 kalshi_copytrade.py --report
"""

import fcntl
import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

import kalshi_client as kc

DATA_DIR = Path(__file__).resolve().parent / "data"
CONFIG_FILE = DATA_DIR / "kalshi_copytrade_config.json"
STATE_FILE = DATA_DIR / "kalshi_copytrade_state.json"
LEDGER_FILE = DATA_DIR / "kalshi_copytrade_ledger.jsonl"
ARM_FILE = DATA_DIR / ".kalshi_copytrade_armed"
HALT_FILE = DATA_DIR / ".kalshi_copytrade_halted"
LOCK_FILE = DATA_DIR / ".kalshi_copytrade.lock"
# Held for the few milliseconds between reading the ledger's spend and
# appending the order that spends it. Two strategies now share the caps (this
# copier and kalshi_weather_edge.py); without one lock, both could read "$0.80
# left today" in the same second and each spend it. LOCK_FILE cannot be it:
# the copier holds that for its whole 55 s run.
SPEND_LOCK_FILE = DATA_DIR / ".kalshi_spend.lock"

SOCIAL_BASE = "https://api.elections.kalshi.com/v1/social"

DEFAULTS = {
    "leaders": [],
    "per_trade_usd": 5.0,
    "per_day_usd": 20.0,
    "max_age_s": 30.0,
    "slippage": 0.02,      # dollars of YES price we'll pay past the leader's fill
    "poll_s": 3.0,
    "max_payout_usd": 16.0,   # most one market can ever pay us; see payout_cap()
    "max_days_to_settle": 30.0,   # skip opening a market that settles later; see settle_time()
    "exchange_indexes": [0, 1],   # exchange shards we hold cash on; see venue_check()
}
HARD_MAX_PER_TRADE = 25.0
HARD_MAX_PER_DAY = 100.0
HARD_MAX_PAYOUT = 50.0
HARD_MAX_DAYS_TO_SETTLE = 365.0
PAYOUT_MULTIPLE = 5.0      # payout cap = this x per_trade_usd, under max_payout_usd
MIN_PRICE = 0.15   # was 0.05 until 2026-11-06; see the module docstring
MAX_PRICE = 0.85
MAX_CONSECUTIVE_ERRORS = 3
CASH_REFRESH_S = 30.0   # re-read per-shard cash this often; see cash_check()


# ------------------------------------------------------------------ config --

def _read_json(path, default):
    try:
        return json.loads(Path(path).read_text())
    except Exception:
        return default


def _write_json(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2, sort_keys=True))
    os.replace(tmp, path)


def load_config():
    cfg = dict(DEFAULTS)
    raw = _read_json(CONFIG_FILE, {})
    if isinstance(raw, dict):
        cfg.update({k: v for k, v in raw.items() if k in DEFAULTS})
    cfg["leaders"] = [str(x) for x in (cfg.get("leaders") or []) if str(x).strip()]
    for k in ("per_trade_usd", "per_day_usd", "max_age_s", "slippage", "poll_s",
              "max_payout_usd", "max_days_to_settle"):
        try:
            cfg[k] = float(cfg[k])
        except (TypeError, ValueError):
            cfg[k] = DEFAULTS[k]
        if not cfg[k] > 0:       # also rejects NaN
            cfg[k] = DEFAULTS[k]
    cfg["per_trade_usd"] = min(cfg["per_trade_usd"], HARD_MAX_PER_TRADE)
    cfg["per_day_usd"] = min(cfg["per_day_usd"], HARD_MAX_PER_DAY)
    cfg["max_payout_usd"] = min(cfg["max_payout_usd"], HARD_MAX_PAYOUT)
    cfg["max_days_to_settle"] = min(cfg["max_days_to_settle"], HARD_MAX_DAYS_TO_SETTLE)
    cfg["poll_s"] = max(cfg["poll_s"], 1.0)
    try:
        idx = [int(x) for x in cfg.get("exchange_indexes") or []]
    except (TypeError, ValueError):
        idx = []
    cfg["exchange_indexes"] = idx or list(DEFAULTS["exchange_indexes"])
    return cfg


def armed():
    """(True, "") only when every live gate passes; else (False, why)."""
    env = kc.env_name()
    if env != "live":
        return False, f"KALSHI_ENV={env}"
    if not kc.armed_for("live"):
        return False, "data/.kalshi_armed does not authorise live"
    d = _read_json(ARM_FILE, {})
    if not (isinstance(d, dict) and d.get("env") == "live" and d.get("armed") is True):
        return False, "data/.kalshi_copytrade_armed absent or not live"
    if HALT_FILE.exists():
        return False, "halted: data/.kalshi_copytrade_halted exists"
    return True, ""


# Ledger "leader" values written by other strategies that share this ledger
# (and so its caps), not by copying anyone. Their positions are theirs: a
# copied exit never sells them.
NON_COPY_LEADERS = frozenset({"weather-edge"})


class spend_lock:
    """`with spend_lock():` serialises cap-check -> order -> ledger append
    across every Kalshi strategy on this host (see SPEND_LOCK_FILE)."""

    def __enter__(self):
        SPEND_LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
        self._f = SPEND_LOCK_FILE.open("a")
        fcntl.flock(self._f, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        try:
            fcntl.flock(self._f, fcntl.LOCK_UN)
        finally:
            self._f.close()
        return False


# ------------------------------------------------------------------- feed --

def fetch_trades(nickname, timeout=10):
    """{'trades': [...], 'visibility_state': ...} for one profile. Raises on
    transport failure — an empty list must mean 'no trades', never 'unreachable'."""
    url = f"{SOCIAL_BASE}/trades?nickname={urllib.parse.quote(nickname)}"
    req = urllib.request.Request(url, headers={"User-Agent": kc.USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        d = json.load(r)
    if not isinstance(d, dict) or not isinstance(d.get("trades", []), list):
        raise ValueError(f"unrecognised social/trades shape for {nickname}")
    return d


def _parse_ts(raw):
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except Exception:
        return None


# ---------------------------------------------------------------- decision --

INTENT = {("yes", "buy"): ("bid", False),
          ("no", "buy"): ("ask", False),
          ("yes", "sell"): ("ask", True),
          ("no", "sell"): ("bid", True)}


def payout_cap(cfg):
    """Most a single market may pay us if it wins, in dollars (= contracts held,
    since each pays $1). Jack, 2026-11-06: "dont put more than 2 dollars on 8x".
    A cheap contract pays a big multiple, so a dollar cap alone lets the bot
    load up on longshots; this caps the payout too: PAYOUT_MULTIPLE x the
    per-market dollar cap, never above max_payout_usd (default $16 = $2 at 8x)
    or HARD_MAX_PAYOUT. At $1 per market that is $5: at most 5 contracts in
    any one market, so a 15c bet risks $0.75, not $1."""
    return min(PAYOUT_MULTIPLE * float(cfg.get("per_trade_usd", DEFAULTS["per_trade_usd"])),
               float(cfg.get("max_payout_usd", DEFAULTS["max_payout_usd"])),
               HARD_MAX_PAYOUT)


def decide(trade, leader, cfg, spent_today, now=None, market_spent=0.0,
           market_contracts=0.0):
    """Pure function: one leader fill -> an order dict, or a skip.

    `spent_today` is what we have already put into opening orders today;
    `market_spent` is what we have already put into THIS ticker, ever. The
    order may use only what both caps still leave, fees included.

    Returns {"action": "order", ...} or {"action": "skip", "reason": ...}.
    No I/O, so every branch is testable without the exchange.
    """
    now = now or datetime.now(timezone.utc)
    me = leader.lower()
    taker = str(trade.get("taker_nickname") or "").lower()
    maker = str(trade.get("maker_nickname") or "").lower()
    if taker != me:
        return {"action": "skip",
                "reason": "maker fill (leader's own direction unknown)" if maker == me
                else "leader not on this fill"}
    key = (str(trade.get("taker_side")).lower(), str(trade.get("taker_action")).lower())
    if key not in INTENT:
        return {"action": "skip", "reason": f"unrecognised side/action {key}"}
    side, reduce_only = INTENT[key]
    p = kc.parse_price(trade.get("price_dollars"))
    if p is None:
        return {"action": "skip", "reason": f"no usable price {trade.get('price_dollars')!r}"}
    ts = _parse_ts(trade.get("create_date"))
    if ts is None:
        return {"action": "skip", "reason": "no timestamp"}
    age = (now - ts).total_seconds()
    if age > cfg["max_age_s"]:
        return {"action": "skip", "reason": f"stale ({age:.0f}s old)", "lag_s": age}
    lc = kc.parse_size(trade.get("count_fp") if trade.get("count_fp") is not None
                       else trade.get("count"))
    if not lc:
        return {"action": "skip", "reason": "no size"}

    slip = cfg["slippage"]
    limit = min(0.99, p + slip) if side == "bid" else max(0.01, p - slip)
    limit = round(limit, 2)
    base = {"ticker": trade.get("ticker"), "side": side, "price": limit,
            "reduce_only": reduce_only, "leader_price": p, "lag_s": round(age, 2)}

    if reduce_only:
        n = math.floor(lc)
        if n < 1:
            return {"action": "skip", "reason": "exit smaller than one contract"}
        return {"action": "order", "count": n, "cost_usd": 0.0, **base}

    leader_cost = p if side == "bid" else 1.0 - p    # price of the side bought
    if not (MIN_PRICE - 1e-9 <= leader_cost <= MAX_PRICE + 1e-9):
        what = "YES" if side == "bid" else "NO"
        return {"action": "skip", "reason": f"{what} at {leader_cost:.2f} is outside "
                f"{MIN_PRICE:.2f}-{MAX_PRICE:.2f} (longshot/near-certain)"}
    per_contract = round(limit if side == "bid" else (1.0 - limit), 2)
    market_left = cfg["per_trade_usd"] - market_spent
    day_left = cfg["per_day_usd"] - spent_today
    budget = min(market_left, day_left)
    payout_left = payout_cap(cfg) - market_contracts
    n = min(math.floor(lc), math.floor(budget / per_contract + 1e-9),
            math.floor(payout_left + 1e-9))
    while n >= 1 and n * per_contract + (kc.fee_cents(per_contract, n) or 0) / 100 > budget + 1e-9:
        n -= 1
    if n < 1 and payout_left < 1:
        return {"action": "skip", "reason": f"payout cap: already hold "
                f"{market_contracts:g} contracts (max ${payout_cap(cfg):.0f} payout per market)"}
    if n < 1:
        which = "per-market" if market_left <= day_left else "daily"
        return {"action": "skip", "reason": f"{which} cap: ${max(budget, 0):.2f} left "
                f"buys no contract at ${per_contract:.2f} plus fee"}
    fee = (kc.fee_cents(per_contract, n) or 0) / 100
    return {"action": "order", "count": n,
            "cost_usd": round(n * per_contract + fee, 2), **base}


def market_info(ticker, cache):
    """The exchange's market record (dict), or None if it cannot be read.
    Only answers are cached, so a failed lookup is retried next time."""
    key = ("market", ticker)
    if key in cache:
        return cache[key]
    try:
        m = kc._get(f"/markets/{urllib.parse.quote(str(ticker))}").get("market") or None
    except Exception:
        return None
    if m:
        cache[key] = m
    return m


def venue_check(dec, cfg, market):
    """An opening order -> the same order, or a skip if the market trades on an
    exchange shard we hold no cash on. Exits are never blocked.

    Live, 2026-11-09 15:15 UTC: Kalshi now splits its exchange into shards
    (`exchange_index`: 0 Default, 1 Combos, 2 Crypto & Commodities, 3 Tennis,
    Baseball, Basketball), each with its own balance. Our cash is on shard 0.
    tikis.101 bought a BTC 15-minute market (shard 2); the exchange answered
    every copy with HTTP 404 "insufficient_shard_balance ... Exchange user not
    found", three rejections in a row tripped the copier's halt, and the whole
    desk stopped for a market it could never have traded. A market whose
    record lacks the field is treated as shard 0, the only shard that existed
    before the split, so a dropped field cannot silently stop all copying.

    2026-11-24: shard 1 (Combos) added. The account's cash was $10.95 on
    shard 0 and $20.44 on shard 1, so two thirds of it sat where the copier
    refused to go, while the leaders' combo (KXMVE...) copies were skipped
    "we hold cash only on [0]" all day. Shard 1 has a funded account (the
    11-11 incident below read $15.57 there), and cash_check() still skips any
    copy its shard cannot pay. Shards 2 and 3 stay off: no account exists
    there, and the exchange answers "Exchange user not found"."""
    if dec["action"] != "order" or dec.get("reduce_only"):
        return dec
    idx = (market or {}).get("exchange_index")
    try:
        idx = 0 if idx is None else int(idx)
    except (TypeError, ValueError):
        idx = 0
    if idx in cfg.get("exchange_indexes", DEFAULTS["exchange_indexes"]):
        return dec
    keep = {k: v for k, v in dec.items() if k in ("ticker", "leader_price", "lag_s")}
    return {"action": "skip", "reason": f"market is on exchange shard {idx}; we hold "
            f"cash only on {cfg.get('exchange_indexes')}", **keep}


def shard_cash(balance_resp):
    """GET /portfolio/balance -> {exchange_index: dollars}, or None if unreadable.

    Kalshi keeps a separate balance per exchange shard. The top-level "balance"
    is the account TOTAL (cents) and says nothing about whether the shard a
    market trades on can pay for it."""
    try:
        rows = (balance_resp or {}).get("balance_breakdown")
        if not isinstance(rows, list):
            return None
        out = {}
        for r in rows:
            v = float(r.get("balance"))
            if v != v:                      # NaN is not a balance
                return None
            out[int(r.get("exchange_index", 0))] = v
        return out
    except (TypeError, ValueError, AttributeError):
        return None


def cash_check(dec, cash, market):
    """An opening order -> the same order, or a skip if its shard cannot pay.

    Live, 2026-11-11 07:47 UTC: the account held $16.13, but $15.57 of it sat
    on shard 1 (Combos) and $0.57 on shard 0, where every market we copy
    trades. Three $0.70 copies went out, the exchange answered each with
    HTTP 400 "insufficient_balance", and the three errors tripped the halt,
    so a cash shortfall the copier could have read in advance stopped the
    whole desk for the day. `cash` is shard_cash()'s map; None (unread)
    leaves the order to the exchange, which rejects it and the halt still
    backstops. Exits are never blocked: selling raises cash."""
    if cash is None or dec["action"] != "order" or dec.get("reduce_only"):
        return dec
    idx = (market or {}).get("exchange_index")
    try:
        idx = 0 if idx is None else int(idx)
    except (TypeError, ValueError):
        idx = 0
    have = cash.get(idx, 0.0)
    need = float(dec.get("cost_usd") or 0)
    if need <= have + 1e-9:
        return dec
    keep = {k: v for k, v in dec.items() if k in ("ticker", "leader_price", "lag_s",
                                                    "cost_usd")}
    return {"action": "skip", "reason": f"shard {idx} holds ${have:.2f}; this copy "
            f"needs ${need:.2f}", **keep}


def settle_time(ticker, cache):
    """When a market is expected to settle (datetime), or None if unknown.

    Chairman, 2026-11-09: with ~$3 in the account, a copy into a market that
    settles in 2027 locks that money up for a year (three of our first four
    copies did exactly that: KXSENMAJ-27, KXCLOSESTSENATE-27, governor-27).
    `expected_expiration_time` is when the event resolves (a game's date, an
    election's); `close_time` is the backstop, often much later. Only answers
    are cached, so a failed lookup is retried next time instead of remembered."""
    if ticker in cache:
        return cache[ticker]
    m = market_info(ticker, cache) or {}     # also leaves the record for venue_check
    ts = _parse_ts(m.get("expected_expiration_time") or m.get("close_time") or "")
    if ts is not None:
        cache[ticker] = ts
    return ts


def settle_check(dec, cfg, now, settles_at):
    """An opening order -> the same order, or a skip if the market settles too
    far out OR its date is unknown (an unknown date must not pass a limit that
    exists to keep money from being locked up). Exits are never blocked."""
    if dec["action"] != "order" or dec.get("reduce_only"):
        return dec
    keep = {k: v for k, v in dec.items() if k in ("ticker", "leader_price", "lag_s")}
    if settles_at is None:
        return {"action": "skip", "reason": "settlement date unknown", **keep}
    days = (settles_at - now).total_seconds() / 86400
    if days > cfg["max_days_to_settle"]:
        return {"action": "skip", "reason": f"settles in {days:.0f} days "
                f"(max {cfg['max_days_to_settle']:.0f})", **keep}
    return dec


GAME_CATEGORIES = ("Sports", "Esports")      # Kalshi event/milestone categories
GAME_NOT_STARTED = ("none", "created")       # live_data widget_status, measured 2026-11-20
GAME_OVER = ("finished", "complete")
GAME_STOPPAGES = ("halftime", "half time", "half_time", "ht")   # match_status / half


def _game_milestones(event_ticker, cache):
    """Kalshi's game records ("milestones") tied to an event: a list (maybe
    empty), or None if the lookup failed. Only answers are cached."""
    key = ("milestones", event_ticker)
    if key in cache:
        return cache[key]
    try:
        d = kc._get("/milestones", {"related_event_ticker": event_ticker, "limit": 20})
    except Exception:
        return None
    ms = d.get("milestones") if isinstance(d, dict) else None
    if not isinstance(ms, list):
        return None
    ms = [m for m in ms if isinstance(m, dict) and m.get("category") in GAME_CATEGORIES]
    cache[key] = ms
    return ms


def _event_category(event_ticker, cache):
    """The event's category ("Sports", "Politics", ...), or None if unreadable."""
    key = ("category", event_ticker)
    if key in cache:
        return cache[key]
    try:
        cat = (kc._get(f"/events/{urllib.parse.quote(str(event_ticker))}")
               .get("event") or {}).get("category")
    except Exception:
        return None
    if isinstance(cat, str) and cat:
        cache[key] = cat
        return cat
    return None


def _game_live_details(milestone):
    """GET /live_data/{type}/milestone/{id} -> its `details` dict, or None.
    Never cached: a game's state is the one thing here that changes by the second."""
    try:
        d = kc._get(f"/live_data/{urllib.parse.quote(str(milestone['type']))}"
                    f"/milestone/{urllib.parse.quote(str(milestone['id']))}")
        det = (d.get("live_data") or {}).get("details")
    except Exception:
        return None
    return det if isinstance(det, dict) else None


def game_state(market, cache):
    """Is the market tied to a game that is being played RIGHT NOW?

    -> ("clear", why) | ("live", why) | ("unknown", why)

    Chairman, 2026-11-20: don't copy a bet on a game in progress (halftime or
    another stoppage excepted). A leader who fills mid-play and the copy
    ~2 s later (median lag, max 16 s) can straddle a goal or a break of serve,
    so we would pay the pre-swing price for a post-swing position.

    Source: Kalshi's own game feed, public and unauthenticated.
    `GET /milestones?related_event_ticker=E` maps an event to its game
    (moneylines, spreads, totals AND player props all map, checked on an NFL
    game), and `GET /live_data/{type}/milestone/{id}` gives `widget_status`,
    one normalised field across every sport. Polled 2026-11-20 16:30 UTC over
    284 games in 11 sports it took only: none/created (not started), live,
    suspended, finished/complete. Halftime shows inside a live game as
    match_status "halftime" / half "Halftime" (seen on soccer only; other
    sports may spell a break differently, and then it simply reads as live).

    Fails closed: a sports event with no game feed, a failed lookup, an
    unrecognised status, or play "suspended" (a tennis injury suspension can
    end in a retirement that settles the market) are all "not confirmed
    safe", which settle_check's rule for an unknown date already set as the
    house pattern. A non-sports market (category read from the event) is clear."""
    ev = (market or {}).get("event_ticker")
    if not ev:
        return "unknown", "market record has no event_ticker"
    ms = _game_milestones(ev, cache)
    if ms is None:
        return "unknown", "game lookup failed"
    if not ms:
        cat = _event_category(ev, cache)
        if cat is None:
            return "unknown", "event category unreadable"
        if cat in GAME_CATEGORIES:
            return "unknown", f"{cat.lower()} event with no live game feed"
        return "clear", f"not a game ({cat})"
    for m in ms:
        det = _game_live_details(m)
        title = str(m.get("title") or m.get("id"))[:40]
        if det is None:
            return "unknown", f"{title}: live feed unreadable"
        ws = str(det.get("widget_status") or "").lower()
        if ws in GAME_NOT_STARTED or ws in GAME_OVER:
            continue
        if ws == "live":
            pause = " ".join(str(det.get(k) or "") for k in ("match_status", "half")).lower()
            if pause.strip() in GAME_STOPPAGES or "halftime" in pause:
                continue
            where = det.get("match_status") or (f"period {det['period']}"
                                                if det.get("period") else "in play")
            return "live", f"{title}, {where}"
        if ws == "suspended":
            return "live", f"{title}, play suspended"
        return "unknown", f"{title}: unrecognised status {ws or '(blank)'}"
    return "clear", "game not started, over, or at halftime"


def game_check(dec, state_why):
    """An opening order -> the same order, or a skip if its game is in play or
    its game state cannot be confirmed. Exits are never blocked (same
    asymmetry as every other check here: a blocked exit has no loss ceiling)."""
    if dec["action"] != "order" or dec.get("reduce_only"):
        return dec
    state, why = state_why
    if state == "clear":
        return dec
    keep = {k: v for k, v in dec.items() if k in ("ticker", "leader_price", "lag_s")}
    if state == "live":
        return {"action": "skip", "reason": f"live game ({why})", **keep}
    return {"action": "skip", "reason": f"game status unknown ({why})", **keep}


def exit_check(dec, held):
    """A leader's exit -> our exit, sized to what WE hold, or a skip.

    Until 2026-11-09 every leader exit was sent as a reduce_only order whether
    or not we held anything. Replaying 20 visible traders' last ~1000 fills
    each under the live caps (kalshi_copytrade_backtest.py), 2,057 of the
    2,064 exits the copier would have sent (99.7%) were for markets it never
    entered: the $3 daily cap admits a few entries a day, but every exit a
    leader makes was passed on. Each is a wasted order at best, and if the
    exchange answers one with an error, three in a row halt the copier. At worst it
    sells a position the Chairman holds BY HAND in the same market: reduce_only
    only stops an order growing the account's position, it cannot tell the
    copier's contracts from his. So an exit may close only what the ledger
    says the copier itself opened.

    `held` is the copier's net YES position in the ticker (see net_position):
    positive is YES held, negative is NO held. Selling YES (ask) needs YES
    held; selling NO (bid, buying YES back) needs NO held."""
    if dec["action"] != "order" or not dec.get("reduce_only"):
        return dec
    have = held if dec["side"] == "ask" else -held
    n = min(int(dec["count"]), math.floor(max(have, 0.0) + 1e-9))
    if n < 1:
        keep = {k: v for k, v in dec.items() if k in ("ticker", "leader_price", "lag_s")}
        return {"action": "skip", "reason": "exit: the copier holds none of this side "
                f"(net YES position {held:g})", **keep}
    return dict(dec, count=n)


# ----------------------------------------------------------------- ledger --

def _append(row):
    LEDGER_FILE.parent.mkdir(parents=True, exist_ok=True)
    with LEDGER_FILE.open("a") as f:
        f.write(json.dumps(row, sort_keys=True) + "\n")


def ledger_rows():
    try:
        lines = LEDGER_FILE.read_text().splitlines()
    except FileNotFoundError:
        return []
    out = []
    for ln in lines:
        try:
            out.append(json.loads(ln))
        except Exception:
            continue
    return out


def _outcome_unknown(r):
    """An "error" row whose order may still have reached the book.

    A 4xx answer, or a refusal raised before anything was sent, spent nothing.
    A timeout, a dropped connection or a 5xx proves nothing either way."""
    if r.get("status") != "error":
        return False
    err = str(r.get("error") or "")
    if err.startswith("KalshiOrderRejected: HTTP 5"):
        return True
    return not err.startswith(("KalshiOrderRejected:", "KalshiNotArmed:", "ValueError:"))


def _in_mode(r, live):
    """Does this ledger row count toward the caps of the mode being run?
    live=True counts only real orders, live=False only paper rows, None both
    (reports and the backtest).

    2026-11-09: the desk was halted from 15:15 to ~20:00 UTC, and the copier
    kept writing paper copies meanwhile. Those paper rows were charged to the
    real-money $3 daily cap, so when trading resumed only $0.43 was left and
    no live order could be placed for the rest of the day. Paper money is not
    spent money; nor does a paper position give a live exit anything to sell."""
    if live is None:
        return True
    if live:
        return r.get("status") == "placed" or _outcome_unknown(r)
    return r.get("status") == "paper"


def _opening_cost(r):
    """Dollars one ledger row committed to opening a position. Live rows count
    what filled; a live row with no fill count, and an order whose outcome is
    unknown (_outcome_unknown), are charged in full, because an unknown fill
    must not reopen the budget."""
    if r.get("reduce_only"):
        return 0.0
    if r.get("status") == "placed":
        req, filled = r.get("count") or 0, r.get("fill_count")
        frac = (float(filled) / req) if (filled is not None and req) else 1.0
        return float(r.get("cost_usd") or 0) * min(max(frac, 0.0), 1.0)
    if r.get("status") == "paper" or _outcome_unknown(r):
        return float(r.get("cost_usd") or 0)
    return 0.0


def spent_today(rows=None, now=None, live=None):
    """Dollars committed to OPENING orders today (UTC). See _in_mode for live."""
    day = (now or datetime.now(timezone.utc)).strftime("%Y-%m-%d")
    return round(sum(_opening_cost(r) for r in (ledger_rows() if rows is None else rows)
                     if str(r.get("at", ""))[:10] == day and _in_mode(r, live)), 2)


def market_contracts(ticker, rows=None, live=None):
    """Contracts ever opened in one market (filled live, or paper), which is
    the most that market can pay us. Exits are not netted off: re-entering a
    market we exited still counts, which errs towards smaller positions."""
    n = 0.0
    for r in ledger_rows() if rows is None else rows:
        if r.get("ticker") != ticker or r.get("reduce_only") or not _in_mode(r, live):
            continue
        if r.get("status") == "placed":
            f = kc.parse_size(r.get("fill_count"))
            n += float(r.get("count") or 0) if f is None else f
        elif r.get("status") == "paper" or _outcome_unknown(r):
            n += float(r.get("count") or 0)
    return n


def net_position(ticker, rows=None, live=None):
    """The copier's own net YES contracts in one market, from the ledger: bids
    add, asks subtract, exits included. Live rows count what filled (the
    order's count if the fill is unknown, so an unknown fill errs towards
    believing we hold it and letting the exit through); paper rows count in
    full, so paper mode exercises the same exits live would."""
    n = 0.0
    for r in ledger_rows() if rows is None else rows:
        if r.get("ticker") != ticker or not _in_mode(r, live):
            continue
        if r.get("status") == "placed":
            f = kc.parse_size(r.get("fill_count"))
            q = float(r.get("count") or 0) if f is None else f
        elif r.get("status") == "paper":
            q = float(r.get("count") or 0)
        else:
            continue
        n += q if r.get("side") == "bid" else -q
    return n


def market_spent(ticker, rows=None, live=None):
    """Dollars ever committed to opening positions in one market. This is
    what per_trade_usd caps, so a leader order that fills in five pieces (or
    five leaders piling into one market) cannot stack five full-size copies."""
    return round(sum(_opening_cost(r) for r in (ledger_rows() if rows is None else rows)
                     if r.get("ticker") == ticker and _in_mode(r, live)), 2)


# ------------------------------------------------------------------- loop --

def poll_once(cfg, state, now=None, fetch=fetch_trades, place=kc.place_order,
              cash=None, read=None):
    """One pass over every leader. Mutates `state` (seen ids). Returns rows written.

    `cash` is the per-shard balance map (shard_cash); when given, an opening
    order its shard cannot pay is skipped, and each placed order is deducted.
    It may also be a zero-argument callable returning that map, called only
    when a live opening order actually needs it (see run_for: 2026-11-20 the
    copier read the balance every 30 s whether or not anyone traded, ~110
    signed calls an hour, and Kalshi's 429s on that endpoint were being
    reported as a failed key).

    A leader seen for the first time is seeded, never copied. "First time"
    also means first poll since being RE-added: until 2026-11-20 only the very
    first follow seeded, so when the scout re-added richstrike on 11-20 the
    copier walked their last 100 fills (back to 11-15) and logged every one as
    "stale" — the 100 stale skips that read as a one-minute copy lag. The
    copied trades' own lag that day was a median 9 s, max 20 s.

    `read`, if given, collects the leaders whose trades could be read."""
    written = []
    settle_cache = {}
    is_live, why_not = armed()
    cash_fn = cash if callable(cash) else None
    if cash_fn is not None:
        cash = None
    polled = state.get("polled_leaders")
    polled = list(cfg["leaders"]) if polled is None else list(polled)
    for leader in cfg["leaders"]:
        try:
            d = fetch(leader)
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(10)
            continue
        except Exception:
            continue
        if d.get("visibility_state") == "hidden":
            continue
        if read is not None:
            read.add(leader)
        trades = [t for t in d.get("trades") or [] if t.get("trade_id")]
        prior = list(state.setdefault("seen", {}).get(leader, []))
        seen = dict.fromkeys(prior)             # insertion-ordered set
        first = (leader not in state.setdefault("initialised", [])
                 or leader not in polled)
        if leader not in state["initialised"]:
            state["initialised"].append(leader)
        if leader not in polled:
            polled.append(leader)
        new = [t for t in trades if t["trade_id"] not in seen]
        for t in reversed(new):                  # API is newest-first
            seen[t["trade_id"]] = None
            if first:
                continue
            with spend_lock():   # shared caps; see SPEND_LOCK_FILE
                now_ = now or datetime.now(timezone.utc)
                rows_ = ledger_rows()
                dec = decide(t, leader, cfg, spent_today(rows_, now=now_, live=is_live),
                             now=now_,
                             market_spent=market_spent(t.get("ticker"), rows_, live=is_live),
                             market_contracts=market_contracts(t.get("ticker"), rows_,
                                                               live=is_live))
                if dec["action"] == "order" and not dec.get("reduce_only"):
                    dec = settle_check(dec, cfg, now_,
                                       settle_time(dec["ticker"], settle_cache))
                    if dec["action"] == "order":
                        # the record settle_time just read; no second request
                        dec = venue_check(dec, cfg, settle_cache.get(("market", dec["ticker"])))
                    if dec["action"] == "order":
                        dec = game_check(dec, game_state(
                            settle_cache.get(("market", dec["ticker"])), settle_cache))
                    if dec["action"] == "order" and is_live:
                        if cash is None and cash_fn is not None:
                            cash = cash_fn()
                        dec = cash_check(dec, cash, settle_cache.get(("market", dec["ticker"])))
                elif dec["action"] == "order":
                    # only the COPIER's own contracts: a leader's exit must
                    # never sell what kalshi_weather_edge.py bought
                    own = [r for r in rows_ if r.get("leader") not in NON_COPY_LEADERS]
                    dec = exit_check(dec, net_position(dec["ticker"], own, live=is_live))
                row = {"at": now_.isoformat(), "leader": leader,
                       "leader_trade_id": t["trade_id"], "leader_ts": t.get("create_date"),
                       "leader_side": t.get("taker_side"), "leader_action": t.get("taker_action"),
                       "leader_count": t.get("count_fp"), **{k: v for k, v in dec.items()
                                                             if k != "action"}}
                if dec["action"] == "skip":
                    row["status"] = "skipped"
                elif not is_live:
                    row.update(status="paper", why_not_live=why_not)
                else:
                    coid = f"apex-copy-{uuid.uuid4().hex[:16]}"
                    row["client_order_id"] = coid
                    try:
                        resp = place(ticker=dec["ticker"], side=dec["side"], count=dec["count"],
                                     price=dec["price"], time_in_force="immediate_or_cancel",
                                     reduce_only=dec["reduce_only"], client_order_id=coid)
                        row.update(status="placed", order_id=resp.get("order_id"),
                                   fill_count=kc.parse_size(resp.get("fill_count")))
                        if cash is not None and not dec.get("reduce_only"):
                            m = settle_cache.get(("market", dec["ticker"])) or {}
                            try:
                                ix = int(m.get("exchange_index") or 0)
                            except (TypeError, ValueError):
                                ix = 0
                            cash[ix] = cash.get(ix, 0.0) - float(dec.get("cost_usd") or 0)
                        state["consecutive_errors"] = 0
                    except Exception as e:
                        row.update(status="error", error=f"{type(e).__name__}: {str(e)[:200]}")
                        state["consecutive_errors"] = state.get("consecutive_errors", 0) + 1
                        if state["consecutive_errors"] >= MAX_CONSECUTIVE_ERRORS:
                            _write_json(HALT_FILE, {"at": row["at"], "last_error": row["error"]})
                            is_live, why_not = False, "halted after repeated order errors"
                _append(row)
                written.append(row)
        # keep the newest 500 ids per leader (oldest first); the feed returns 100,
        # so anything trimmed is long past max_age_s and could not be copied anyway
        state["seen"][leader] = list(seen)[-500:]
    # a leader who is dropped and later re-added is seeded again on return
    state["polled_leaders"] = [n for n in polled if n in cfg["leaders"]]
    return written


def run_for(seconds):
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    with LOCK_FILE.open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print("another copier is running; exiting")
            return 0
        end = time.time() + seconds
        held = {"cash": None, "at": -1e18}
        n_done = n_tried = 0
        feeds_read = set()

        def cash_now():
            """Per-shard cash, read at most once per CASH_REFRESH_S and only
            when an order needs it. Placed orders are deducted from the same
            map in poll_once, so a cached read stays conservative."""
            if time.time() - held["at"] >= CASH_REFRESH_S:
                try:
                    held["cash"] = shard_cash(kc.get_balance())
                except Exception:
                    held["cash"] = None
                held["at"] = time.time()
            return held["cash"]

        while time.time() < end:
            started = time.time()
            cfg = load_config()
            state = _read_json(STATE_FILE, {})
            if not isinstance(state, dict):
                state = {}
            for r in poll_once(cfg, state, cash=cash_now, read=feeds_read):
                if r.get("status") != "skipped":
                    n_tried += 1
                    if r.get("status") in ("placed", "paper"):
                        n_done += 1
                print(f"{r['at'][11:19]} {r['leader']:<20} {r['status']:<8} "
                      f"{r.get('ticker')} {r.get('side', '')} x{r.get('count', '')} "
                      f"@{r.get('price', '')} {r.get('reason', '')}", flush=True)
            _write_json(STATE_FILE, state)
            # poll_s is the period start-to-start, not a pause after the work:
            # fetching three leaders and looking up markets used to add its
            # own second or two on top of every 3 s sleep.
            left = min(cfg["poll_s"] - (time.time() - started), end - time.time())
            if left > 0:
                time.sleep(left)
        # Liveness (G06): one beat per run that could read a leader. Copies
        # attempted that all errored is NO_OUTCOME; a followed leader who did
        # not trade is (0, 0) = OK. No beat, so STALE after max_silence_hours,
        # means the copier stopped, follows nobody, or cannot read anyone it
        # follows. Until 2026-12-10 those last two beat (0, 0) = OK forever:
        # it followed nobody from 11-25 to 12-09 and nothing said so.
        if feeds_read:
            try:
                import liveness
                liveness.beat("kalshi_copy_trader", n_done, n_tried)
            except Exception:
                pass
    return 0


# -------------------------------------------------------------------- cli --

def add_leader(nick):
    d = fetch_trades(nick)
    if d.get("visibility_state") == "hidden":
        print(f"REFUSED: {nick}'s trades are hidden on Kalshi, so there is nothing to copy.")
        return 1
    cfg = _read_json(CONFIG_FILE, {})
    cfg = cfg if isinstance(cfg, dict) else {}
    leaders = [x for x in cfg.get("leaders", []) if x.lower() != nick.lower()] + [nick]
    cfg["leaders"] = leaders
    _write_json(CONFIG_FILE, cfg)
    print(f"Following {nick} ({len(d.get('trades') or [])} recent trades visible). "
          f"Leaders: {', '.join(leaders)}")
    return 0


def remove_leader(nick):
    cfg = _read_json(CONFIG_FILE, {})
    cfg = cfg if isinstance(cfg, dict) else {}
    cfg["leaders"] = [x for x in cfg.get("leaders", []) if x.lower() != nick.lower()]
    _write_json(CONFIG_FILE, cfg)
    print(f"Leaders: {', '.join(cfg['leaders']) or '(none)'}")
    return 0


def check_key():
    try:
        b = kc.get_balance()
    except Exception as e:
        print(f"KEY CHECK FAILED: {e}")
        return 1
    print(f"Key works. Balance response: {json.dumps(b)[:200]}")
    return 0


def report():
    cfg = load_config()
    live, why = armed()
    rows = ledger_rows()
    print("KALSHI COPY-TRADER")
    print(f"  mode       : {'LIVE' if live else 'paper (' + why + ')'}")
    print(f"  leaders    : {', '.join(cfg['leaders']) or '(none — add with --add-leader)'}")
    print(f"  caps       : ${cfg['per_trade_usd']:.2f}/trade, ${cfg['per_day_usd']:.2f}/day")
    print(f"  spent today: ${spent_today(rows):.2f}")
    by = {}
    for r in rows:
        by[r.get("status")] = by.get(r.get("status"), 0) + 1
    print(f"  ledger     : {len(rows)} rows {by}")
    for r in rows[-10:]:
        print(f"    {r.get('at', '')[:19]} {r.get('leader')} {r.get('status')} "
              f"{r.get('ticker')} {r.get('side', '')} x{r.get('count', '')} "
              f"lag={r.get('lag_s')}s {r.get('reason', '')}")
    return 0


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--add-leader")
    ap.add_argument("--remove-leader")
    ap.add_argument("--check-key", action="store_true")
    ap.add_argument("--run-for", type=float)
    ap.add_argument("--report", action="store_true")
    a = ap.parse_args(argv)
    if a.add_leader:
        return add_leader(a.add_leader)
    if a.remove_leader:
        return remove_leader(a.remove_leader)
    if a.check_key:
        return check_key()
    if a.run_for:
        return run_for(a.run_for)
    return report()


if __name__ == "__main__":
    sys.exit(main())
