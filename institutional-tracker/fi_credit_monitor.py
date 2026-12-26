#!/usr/bin/env python3
"""
APEX CAPITAL — FI CREDIT MONITOR
==================================
Fetches real-time credit market conditions for the Fixed Income pipeline.

Spreads and curve slope come from FRED (published, no API key):
  - BAMLH0A0HYM2 (ICE BofA US High Yield OAS, %)      → hy_spread
  - BAMLC0A0CM   (ICE BofA US Corporate (IG) OAS, %)  → ig_spread
  - T10Y2Y       (10-year minus 2-year Treasury, pts) → yield_curve_slope
Prices sourced from yfinance (same provider as rest of firm):
  - HYG  (iShares HY Corporate Bond ETF)  → reported price only
  - LQD  (iShares IG Corporate Bond ETF)  → reported price only
  - TLT  (20yr Treasury ETF)              → long-end rates
  - IEF  (7-10yr Treasury ETF)            → mid rates
  - SHY  (1-3yr Treasury ETF)             → short rates
  - ^TNX (10yr Treasury yield)            → benchmark rate

Outputs a dict with:
  spreads:  hy_spread, ig_spread, treasury_10yr, yield_curve_slope, spread_regime
  signals:  list of actionable observations (wide spreads, inverted curve, etc.)
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta
from pathlib import Path

logger = logging.getLogger("fi_credit_monitor")

DATA_DIR = Path(__file__).parent / "data"
CACHE_PATH = DATA_DIR / "fi_credit_conditions.json"
CACHE_TTL_HOURS = 6   # reuse cached data within 6h


def _cache_valid() -> bool:
    if not CACHE_PATH.exists():
        return False
    age_h = (datetime.now().timestamp() - CACHE_PATH.stat().st_mtime) / 3600
    if age_h >= CACHE_TTL_HOURS:
        return False
    # A degraded read must never be served from cache. One transient yfinance
    # failure would otherwise pin the firm's credit regime for six hours —
    # and because a missing HY feed used to resolve to exactly 350bps, which
    # is exactly the middle of the NORMAL band, the poisoned value was the
    # one value guaranteed to look unremarkable. Re-fetch instead; the retry
    # is one HTTP call and the feed usually comes back on the next attempt.
    try:
        with open(CACHE_PATH) as f:
            if json.load(f).get("data_quality") != "LIVE":
                logger.info("  [CreditMonitor] cached read is DEGRADED — refetching")
                return False
    except Exception:
        return False
    return True


# ── Plausibility bands ──────────────────────────────────────────────────────
# An out-of-band quote is not a low-confidence datum to be used carefully. It is
# a FAILED READ, and the only safe thing to return for a failed read is None,
# because None is the one value every consumer below already handles correctly.
#
# On 2026-08-18T10:50 yfinance returned exactly 100.0 for BOTH ^TNX and LQD.
# Nothing raised: `_fetch_yield` got a DataFrame, took the last close, and
# handed back a float. The guards downstream are all `if lqd_price:` — truthy
# tests, which reject None and 0.0 and accept 100.0 without a murmur. So the
# firm published a credit read stating the 10-year Treasury yields 100%, and
# three signals computed from it:
#     HIGH_RATES        BUY          "10yr Treasury at 100.00%"
#     IG_OPPORTUNITY    BUY          ig_spread 280bps, from lqd_price 100
#     STEEPENING_CURVE  OPPORTUNITY  slope +94.70  (= 100.0 - 5.3)
# Twelve commits of history read 4.37–4.71% and 106–109.6. The live values
# ninety minutes later were 4.706 and 105.84. This was never a market event.
#
# It did not reach an order, and only by luck: HYG failed the same minute, the
# regime derives from hy_spread alone, and fi_pipeline abstains on UNKNOWN. Had
# HYG returned its real 79.53, `degraded` would have been EMPTY, data_quality
# would have read LIVE, and the $30k FI book would have traded the full pipeline
# on a 100% Treasury.
#
# This is `fallback-that-means-act` one layer further out. There the constant
# was substituted by our own code; here it arrives from the vendor already
# wearing the costume of data. The lesson is the same and it is about the GUARD,
# not the value: `if x:` asks "did we get something?", and the question that
# needed asking was "could this be true?".
#
# Bands are deliberately far wider than any market this firm will see, so they
# can only ever fire on nonsense. The 10-year has not printed above 16% since
# records begin (15.8%, Sept 1981).
_PLAUSIBLE = {
    "^TNX": (0.20,  20.0),    # 10yr yield, percent
    "HYG":  (25.0,  150.0),   # HY credit ETF, ~$79
    "LQD":  (50.0,  200.0),   # IG credit ETF, ~$106
    "TLT":  (30.0,  250.0),   # 20yr Treasury ETF, ~$82
    "IEF":  (50.0,  200.0),   # 7-10yr Treasury ETF, ~$93
    "SHY":  (50.0,  150.0),   # 1-3yr Treasury ETF, ~$82
}


def _fetch_raw(ticker: str) -> float | None:
    """The vendor's number, with nothing rejected but NaN.

    Deliberately unfiltered. The cross-series check in _fetch_quotes needs to
    see what every feed actually said, including the values it is about to
    throw away — see the ordering note there.
    """
    try:
        import yfinance as yf
        t = yf.Ticker(ticker)
        hist = t.history(period="5d")
        if hist.empty:
            return None
        # 2026-09-04: yfinance began returning a stub row for the current
        # trading day with Open/High/Low/Close = NaN and nonzero Volume for
        # bond ETFs (HYG/LQD/TLT/IEF/SHY). `iloc[-1]` grabs that stub, `float`
        # produces NaN, and _fetch_raw drops the whole ticker as "no data" —
        # even though a real close from the prior session sits one row up.
        # Every FI credit read went UNKNOWN for the same reason, and the
        # firm's HY-spread abstain cascaded from there.
        #
        # Take the last non-NaN close: the stub is the extra row we do not
        # want, and the 4 prior rows are all real. NaN's `is not None` guard
        # (memory `nan-is-not-none`) is preserved by the check below — this
        # only stops using the stub AS IF it were the reading.
        close = hist["Close"].dropna()
        if close.empty:
            return None
        value = float(close.iloc[-1])
    except Exception as e:
        logger.debug(f"  [{ticker}] fetch failed: {e}")
        return None

    if value != value:                       # NaN — see memory `nan-is-not-none`
        logger.warning("  [%s] quote is NaN — treating as no data", ticker)
        return None
    return value


def _in_band(ticker: str, value: float) -> bool:
    lo, hi = _PLAUSIBLE.get(ticker, (float("-inf"), float("inf")))
    return lo <= value <= hi


def _fetch_yield(ticker: str) -> float | None:
    """One series, band-checked. None means "we do not know".

    Every caller is already written to treat None as a degraded feed rather
    than a number, which is the whole reason None is the right answer here.
    """
    value = _fetch_raw(ticker)
    if value is None:
        return None
    if not _in_band(ticker, value):
        lo, hi = _PLAUSIBLE[ticker]
        logger.warning("  [%s] quote %.4f is outside the plausible band "
                       "[%.2f, %.2f] — treating as no data, NOT as a reading",
                       ticker, value, lo, hi)
        return None
    return value


def _fetch_quotes(tickers: tuple) -> dict:
    """Fetch every series together, then reject what no market could produce.

    Two checks, and THE ORDER BETWEEN THEM IS THE POINT.

    The per-series band cannot see the failure that actually happened: LQD's
    100.0 sits comfortably inside any honest band for a bond ETF. What exposed
    it was ^TNX reporting 100.0 in the same breath. A yield in percent and an
    IG ETF in dollars are different units of different things; they do not
    coincide to fifteen decimal places. That is one vendor artifact wearing two
    hats, so both go.

    The first version of this function ran the band first and the cross-series
    check afterwards, on the survivors — and it let LQD through. Rejecting
    ^TNX for being out of band had removed the only evidence that LQD was
    fabricated. A guard that consumes the input its partner needs is
    `fix_that_erased_its_detector` in miniature, and it was caught by the test
    that replays both halves of the real poison rather than by reading the code.

    So the identity check runs on the RAW quotes, before anything is discarded,
    and the band is applied after.

    Residual risk, stated rather than papered over: a single series returning a
    lone in-band wrong number still passes both. Closing that needs a second,
    independent source for the same quantity — a coherence law, not a fetch
    guard — and `treasury_10yr` against the yield implied by IEF/SHY is the
    obvious pair. Noted, not built here.
    """
    raw = {t: _fetch_raw(t) for t in tickers}

    fabricated = set()
    seen: dict = {}
    for tkr, val in raw.items():
        if val is not None:
            seen.setdefault(val, []).append(tkr)
    for val, owners in seen.items():
        if len(owners) > 1:
            logger.warning("  [%s] all reported the identical value %r — that is "
                           "a data-source artifact, not a market. Discarding all "
                           "of them.", "/".join(sorted(owners)), val)
            fabricated.update(owners)

    quotes = {}
    for tkr, val in raw.items():
        if val is None or tkr in fabricated:
            quotes[tkr] = None
        elif not _in_band(tkr, val):
            lo, hi = _PLAUSIBLE[tkr]
            logger.warning("  [%s] quote %.4f is outside the plausible band "
                           "[%.2f, %.2f] — treating as no data, NOT as a reading",
                           tkr, val, lo, hi)
            quotes[tkr] = None
        else:
            quotes[tkr] = val

    return quotes


# ── FRED (F19, 2026-12-26) ────────────────────────────────────────────────
# Spreads used to be guessed from ETF price levels: HY = 350 + (79 - HYG)*50
# and IG = 120 + (108 - LQD)*20, with the curve slope as 10yr - 5.3 (a
# constant). On 2026-12-26 that read HY 481bps, IG 219bps and an inverted
# curve (-0.27): regime WIDE with three BUY signals. The published ICE BofA
# OAS was HY 355bps and IG 96bps, and 10y-2y was +0.17 — NORMAL, no inversion.
# HYG pays out its coupons, so its price level drifts for reasons that are not
# spread. Read the published series; a series we could not read is None.
FRED_CSV_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id={}"
FRED_MAX_AGE_DAYS = 7   # OAS publishes with a 1-2 business-day lag

# Plausible range per series, in the series' own units (percent / points).
_FRED_BANDS = {
    "BAMLH0A0HYM2": (1.0, 25.0),   # HY OAS, % (2007-09 peak ~20)
    "BAMLC0A0CM":   (0.3, 7.0),    # IG OAS, % (2008 peak ~6)
    "T10Y2Y":       (-3.0, 4.0),   # 10y-2y, points
}


def _oas_plausible(series_id: str, value) -> bool:
    lo, hi = _FRED_BANDS[series_id]
    try:
        v = float(value)
    except (TypeError, ValueError):
        return False
    return v == v and lo <= v <= hi


def _fred_row_fresh(as_of: str, today: str | None = None) -> bool:
    try:
        d = datetime.strptime(as_of[:10], "%Y-%m-%d")
        t = datetime.strptime(today, "%Y-%m-%d") if today else datetime.now()
    except (TypeError, ValueError):
        return False
    return (t - d).days <= FRED_MAX_AGE_DAYS


def _fred_latest(series_id: str):
    """(value, as_of) of the latest observation, or (None, None).

    Missing observations are "." in the CSV and are skipped. A value outside
    the series' band or older than FRED_MAX_AGE_DAYS is not a reading.
    """
    try:
        import requests
        resp = requests.get(FRED_CSV_URL.format(series_id), timeout=20)
        resp.raise_for_status()
        rows = [ln.split(",") for ln in resp.text.strip().splitlines()[1:]]
        for row in reversed(rows):
            if len(row) == 2 and row[1].strip() not in ("", "."):
                as_of, val = row[0].strip(), float(row[1])
                if _oas_plausible(series_id, val) and _fred_row_fresh(as_of):
                    return val, as_of
                logger.warning("  [CreditMonitor] FRED %s rejected: %s on %s",
                               series_id, val, as_of)
                return None, None
    except Exception as exc:
        logger.warning("  [CreditMonitor] FRED %s fetch failed: %s", series_id, exc)
    return None, None


def run_credit_monitor(force_refresh: bool = False) -> dict:
    """
    Fetch credit market conditions and compute the spread regime.
    Returns the full market dict expected by fi_pipeline.py.
    """
    if not force_refresh and _cache_valid():
        try:
            with open(CACHE_PATH) as f:
                cached = json.load(f)
            logger.info("  [CreditMonitor] Using cached conditions (%s)",
                        cached.get("fetched_at", "?")[:16])
            return cached
        except Exception:
            pass

    logger.info("  [CreditMonitor] Fetching live credit market data...")

    # ── Fetch raw prices ──────────────────────────────────────────────────
    # Fetched together so the cross-series checks in _fetch_quotes can see all
    # six at once; individually they are indistinguishable from real quotes.
    _q = _fetch_quotes(("HYG", "LQD", "TLT", "IEF", "SHY", "^TNX"))
    hyg_price  = _q["HYG"]    # HY bond ETF
    lqd_price  = _q["LQD"]    # IG bond ETF
    tlt_price  = _q["TLT"]    # 20yr treasury
    ief_price  = _q["IEF"]    # 7-10yr treasury
    shy_price  = _q["SHY"]    # 1-3yr treasury
    tnx_yield  = _q["^TNX"]   # 10yr yield (%)

    # ── Spreads: published OAS from FRED, not ETF price levels (F19) ──────────
    # See _fred_latest. hyg_price / lqd_price are still reported, not used.

    # ── A spread we could not measure is None, not a plausible number ─────────
    # These used to fall back to 350 and 120. Those are not neutral defaults:
    # 350 sits dead-centre in the NORMAL band (300–450) and the regime below is
    # computed from hy_spread ALONE, so a failed HYG fetch did not degrade the
    # credit read — it asserted, with full confidence, that credit conditions
    # were normal. On 2026-08-14T18:00 exactly that happened: hyg_price was
    # null, hy_spread was logged as 350, regime NORMAL, and the whole FI pod
    # ran on it. HYG was fine ninety minutes later at 79.69 (= 315bps). The
    # tell was in the output the whole time — every real value was a float and
    # the fabricated one was an int.
    #
    # See memory `nan-is-not-none` and `presence-is-not-currency`: the failure
    # is not the missing datum, it is that the missing datum is unreadable as
    # missing. Downstream can handle "we don't know"; it cannot handle a lie.
    degraded: list[str] = []

    hy_oas, hy_asof = _fred_latest("BAMLH0A0HYM2")
    ig_oas, ig_asof = _fred_latest("BAMLC0A0CM")
    slope,  sl_asof = _fred_latest("T10Y2Y")

    if hy_oas is not None:
        hy_spread_bps = hy_oas * 100.0
    else:
        hy_spread_bps = None
        degraded.append("HY OAS (FRED BAMLH0A0HYM2)")

    if ig_oas is not None:
        ig_spread_bps = ig_oas * 100.0
    else:
        ig_spread_bps = None
        degraded.append("IG OAS (FRED BAMLC0A0CM)")

    if tnx_yield:
        treasury_10yr = tnx_yield
    else:
        treasury_10yr = None
        degraded.append("^TNX (10yr Treasury benchmark)")

    # Yield curve slope: published 10y-2y (was 10yr - 5.3, a constant).
    if slope is not None:
        yield_curve_slope = slope
    else:
        yield_curve_slope = None
        degraded.append("10y-2y slope (FRED T10Y2Y)")

    # ── Compute regime ────────────────────────────────────────────────────
    # TIGHT    : HY < 300bps  — risk-on, spreads compressed
    # NORMAL   : 300–450bps   — typical environment
    # WIDE     : 450–700bps   — stress building, opportunities appearing
    # DISTRESSED: >700bps     — crisis, maximum opportunity but maximum risk
    #
    # The regime is derived from hy_spread alone, so no HY reading means no
    # regime. UNKNOWN is a real answer here — cos_fi_base and fi_pipeline both
    # treat it as "abstain", which is what the firm should do when it cannot
    # see the credit market. It must never resolve to NORMAL by default.

    if hy_spread_bps is None:
        spread_regime = "UNKNOWN"
    elif hy_spread_bps < 300:
        spread_regime = "TIGHT"
    elif hy_spread_bps < 450:
        spread_regime = "NORMAL"
    elif hy_spread_bps < 700:
        spread_regime = "WIDE"
    else:
        spread_regime = "DISTRESSED"

    # ── Generate trading signals ──────────────────────────────────────────
    signals = []

    if spread_regime in ("WIDE", "DISTRESSED"):
        signals.append({
            "type": "HY_OPPORTUNITY",
            "message": f"HY spreads at ~{hy_spread_bps:.0f}bps — value opportunities in HY names",
            "direction": "BUY",
        })

    if ig_spread_bps is not None and ig_spread_bps > 160:
        signals.append({
            "type": "IG_OPPORTUNITY",
            "message": f"IG spreads at ~{ig_spread_bps:.0f}bps — above normal; IG names attractive",
            "direction": "BUY",
        })

    if yield_curve_slope is None:
        pass
    elif yield_curve_slope < 0:
        signals.append({
            "type": "INVERTED_CURVE",
            "message": f"Yield curve inverted ({yield_curve_slope:+.2f}). "
                       "Favor short duration; avoid long-maturity bonds.",
            "direction": "CAUTION",
        })
    elif yield_curve_slope > 0.5:
        signals.append({
            "type": "STEEPENING_CURVE",
            "message": f"Yield curve steepening ({yield_curve_slope:+.2f}). "
                       "Long duration bonds may benefit from duration extension.",
            "direction": "OPPORTUNITY",
        })

    if treasury_10yr is not None and treasury_10yr > 5.0:
        signals.append({
            "type": "HIGH_RATES",
            "message": f"10yr Treasury at {treasury_10yr:.2f}% — IG bonds yielding well above historical avg.",
            "direction": "BUY",
        })

    # ── Build output ──────────────────────────────────────────────────────
    _round_or_none = lambda v, n: None if v is None else round(v, n)
    result = {
        "fetched_at": datetime.now().isoformat(),
        # Read this before reading `spreads`. LIVE means every proxy came back
        # and every number below was computed from a real quote. DEGRADED means
        # at least one is None and `degraded` names which feed failed — no
        # consumer may substitute a value for it.
        "data_quality": "LIVE" if not degraded else "DEGRADED",
        "degraded":     degraded,
        "spreads": {
            "hy_spread":          _round_or_none(hy_spread_bps, 0),
            "ig_spread":          _round_or_none(ig_spread_bps, 0),
            "hy_spread_bps":      _round_or_none(hy_spread_bps, 0),
            "ig_spread_bps":      _round_or_none(ig_spread_bps, 0),
            "treasury_10yr":      _round_or_none(treasury_10yr, 3),
            "yield_curve_slope":  _round_or_none(yield_curve_slope, 3),
            "spread_regime":      spread_regime,
            "hyg_price":          hyg_price,
            "lqd_price":          lqd_price,
            "source":             "FRED ICE BofA OAS + T10Y2Y",
            "as_of":              {"hy": hy_asof, "ig": ig_asof, "slope": sl_asof},
        },
        "signals": signals,
        "regime_context": {
            "TIGHT":      "Spreads compressed — reduce risk, avoid long duration HY.",
            "NORMAL":     "Normal conditions — selective IG and BB-rated HY acceptable.",
            "WIDE":       "Spreads widening — strong value in quality HY; add IG selectively.",
            "DISTRESSED": "Crisis spreads — maximum value for patient capital; size small.",
            "UNKNOWN":    ("Credit read unavailable — " + ", ".join(degraded) +
                           " did not return. No FI positioning opinion is valid "
                           "on this read; the pipeline abstains."),
        }.get(spread_regime, ""),
    }

    # ── Fable 5 credit read — gated to non-NORMAL regimes or 2+ signals ───
    # Also gated on LIVE: asking a model to interpret numbers we do not have
    # produces a fluent paragraph about a credit market nobody measured
    # (memory `plausible-is-not-validated`).
    try:
        from apex_llm import reason as _r, is_available
        if (not degraded and is_available("fi_credit")
                and (spread_regime != "NORMAL" or len(signals) >= 2)):
            sigs = "; ".join(s["message"][:80] for s in signals[:3]) or "none"
            raw = _r(
                "You are a fixed-income strategist for a $30k bond ETF pod.",
                f"Regime {spread_regime} | HY {hy_spread_bps:.0f}bps, IG {ig_spread_bps:.0f}bps, "
                f"10yr {treasury_10yr:.2f}%, curve slope {yield_curve_slope:+.2f}\n"
                f"Signals: {sigs}\n"
                "2 sentences: what is the credit market actually telling us, and the "
                "single best FI positioning move right now?",
                agent_name="fi_credit", max_tokens=120,
            )
            if raw:
                result["llm_credit_read"] = raw.strip()
    except Exception:
        pass

    # Cache result
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with open(CACHE_PATH, "w") as f:
        json.dump(result, f, indent=2)

    _f = lambda v, fmt: "n/a" if v is None else format(v, fmt)
    logger.info(
        "  [CreditMonitor] HY=%sbps IG=%sbps 10yr=%s%% slope=%s regime=%s signals=%d [%s]",
        _f(hy_spread_bps, ".0f"), _f(ig_spread_bps, ".0f"), _f(treasury_10yr, ".2f"),
        _f(yield_curve_slope, ".3f"), spread_regime, len(signals),
        result["data_quality"],
    )
    if degraded:
        # This used to end "Regime is UNKNOWN, not NORMAL" unconditionally,
        # which was false whenever HY read fine and something else did not —
        # and it printed directly beneath a summary line saying regime=NORMAL.
        # Two adjacent log lines contradicting each other teach a reader that
        # one of them is boilerplate, and the reader is then right. The regime
        # is UNKNOWN exactly when HY is missing (it derives from HY alone), so
        # say which of the two situations this actually is.
        logger.error(
            "  [CreditMonitor] DEGRADED — no reading from: %s. Regime is %s%s "
            "Downstream must abstain, not substitute a default.",
            ", ".join(degraded), spread_regime,
            (" — derived from HY alone, which read fine; the missing series "
             "above are still missing and anything needing them must abstain."
             if spread_regime != "UNKNOWN" else
             " because HY is unreadable, NOT because the market is calm."),
        )
    return result


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    result = run_credit_monitor(force_refresh=True)
    s = result["spreads"]
    fmt = lambda v, f: "n/a (feed down)" if v is None else format(v, f)
    print(f"\nData quality: {result['data_quality']}", end="")
    print(f"  — missing: {', '.join(result['degraded'])}" if result["degraded"] else "")
    print(f"Regime: {s['spread_regime']}")
    print(f"HY spread: {fmt(s['hy_spread'], '.0f')}bps")
    print(f"IG spread: {fmt(s['ig_spread'], '.0f')}bps")
    print(f"10yr: {fmt(s['treasury_10yr'], '.2f')}%")
    print(f"Signals: {len(result['signals'])}")
    for s in result["signals"]:
        print(f"  [{s['direction']}] {s['message']}")
