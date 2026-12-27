"""
predictive_model/price_features.py

The ONE definition of the four price features stored in pipeline_snapshots:
price_momentum_20d, price_momentum_5d, volatility_20d, price_vs_52w_high.

Used by the live writer (data_collector.collect_snapshot) and by the
backfill (price_feature_backfill.py). Until 2026-12-19 only the backfill
had it, and the live writer never filled these columns, so every live-era
row was NULL on all four (ml_data_watchdog, 30 days on the VM).
"""
from __future__ import annotations

from datetime import timedelta

import numpy as np
import pandas as pd

PRICE_FEATURE_COLS = ("price_momentum_20d", "price_momentum_5d",
                      "volatility_20d", "price_vs_52w_high")

# compute_features looks back 365 calendar days for the 52-week high.
HISTORY_DAYS = 400

# How far a cached series may end before the date it must price and still
# count as current: a weekend plus a holiday plus yesterday's close not yet
# published. compute_features itself only slides 5 trading days.
STALE_SLOP_DAYS = 7


def needs_refresh(series, need_through, slop_days: int = STALE_SLOP_DAYS) -> bool:
    """True when `series` cannot price a row dated `need_through`.

    2026-12-23 postmortem: both callers of data/price_cache.pkl asked only
    "is the ticker in the cache?", so PEP (cached to 2026-06-09) and CB (to
    2026-06-11) were trusted and every December row was skipped silently.
    405 of 4,050 cached tickers had ended before December. A delisted ticker
    is re-asked each run and comes back just as short; that costs one
    download, which is cheaper than trusting stale data."""
    if series is None or len(series) == 0:
        return True
    last = pd.Timestamp(series.index.max())
    if last.tzinfo is not None:
        last = last.tz_localize(None)
    need = pd.Timestamp(need_through)
    if need.tzinfo is not None:
        need = need.tz_localize(None)
    return last.normalize() < need.normalize() - pd.Timedelta(days=slop_days)


def _closest_price(series: pd.Series, target_date: pd.Timestamp,
                   window: int, max_slop: int = 5) -> float | None:
    """
    Return the closing price on or just before `target_date - window calendar days`.
    Looks up to max_slop trading days earlier if the exact date is missing.
    Returns None if no price is found within the tolerance.
    """
    ref = target_date - timedelta(days=window)
    # Search from ref backwards up to max_slop trading days
    for delta in range(0, max_slop + 1):
        d = ref - timedelta(days=delta)
        if d in series.index:
            return float(series.loc[d])
    return None


def compute_features(series: pd.Series, snap_date_str: str) -> dict | None:
    """
    Given a Close price Series (DatetimeIndex) and a snapshot date string,
    return a dict with the four price features, or None if insufficient data.
    """
    try:
        snap_date = pd.Timestamp(snap_date_str)
    except Exception:
        return None

    if series.empty:
        return None

    # Price at snapshot date (allow up to 5 trading days slop)
    price_now = None
    for delta in range(0, 6):
        d = snap_date - timedelta(days=delta)
        if d in series.index:
            price_now = float(series.loc[d])
            break
    if price_now is None or price_now <= 0:
        return None

    # ── price_momentum_20d: 28 calendar days back ─────────────────────────────
    price_28d_ago = _closest_price(series, snap_date, 28)
    momentum_20d  = ((price_now / price_28d_ago) - 1.0) if price_28d_ago else None

    # ── price_momentum_5d: 7 calendar days back ───────────────────────────────
    price_7d_ago = _closest_price(series, snap_date, 7)
    momentum_5d  = ((price_now / price_7d_ago) - 1.0) if price_7d_ago else None

    # ── volatility_20d: annualised std of 30-day daily returns ───────────────
    vol_20d = None
    end_idx   = snap_date
    start_idx = snap_date - timedelta(days=35)  # a bit extra for weekends
    window_prices = series.loc[(series.index >= start_idx) &
                                (series.index <= end_idx)]
    if len(window_prices) >= 5:
        daily_returns = window_prices.pct_change().dropna()
        if len(daily_returns) >= 4:
            vol_20d = float(daily_returns.std() * np.sqrt(252))

    # ── price_vs_52w_high: (price - 52w_high) / 52w_high ─────────────────────
    price_vs_52w = None
    w52_start = snap_date - timedelta(days=365)
    w52_prices = series.loc[(series.index >= w52_start) &
                             (series.index <= snap_date)]
    if not w52_prices.empty:
        high_52w = float(w52_prices.max())
        if high_52w > 0:
            price_vs_52w = (price_now - high_52w) / high_52w

    return {
        "price_momentum_20d": momentum_20d,
        "price_momentum_5d":  momentum_5d,
        "volatility_20d":     vol_20d,
        "price_vs_52w_high":  price_vs_52w,
    }
