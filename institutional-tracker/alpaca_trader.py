# =============================================================================
# ALPACA TRADER — Paper Trading Integration
# =============================================================================
# Connects to Alpaca's paper trading API to execute buy/sell orders,
# monitor positions, enforce stop-loss / take-profit rules, and
# report daily portfolio state.
# =============================================================================

import logging
import os
from datetime import datetime, timedelta
from typing import Optional
import pandas as pd

import yfinance as yf
import numpy as np

from config import (
    ALPACA_API_KEY, ALPACA_SECRET_KEY, ALPACA_BASE_URL,
    STARTING_CAPITAL, MAX_POSITION_SIZE_PCT, STOP_LOSS_PCT,
    TAKE_PROFIT_PCT, MAX_OPEN_POSITIONS, HOLD_DAYS_MAX,
    HEDGE_ETF, HEDGE_POSITION_PCT, SHORT_POSITION_SIZE_PCT,
    MAX_SHORT_POSITIONS, SHORT_CANDIDATES, REGIME_MANDATES,
    MIN_CASH_FLOOR_PCT, SHORT_BOOK_ENABLED, SHORT_BOOK_CRO_MIN,
    SHORT_BOOK_CRITICAL_BONUS,
)

try:
    from config import KR_STRESS_ACTIVATES_SHORTS
except Exception:
    KR_STRESS_ACTIVATES_SHORTS = False
try:
    import tech_short_pod as _tech_short
except Exception:      # pragma: no cover - defensive
    _tech_short = None

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Alpaca Client Wrapper
# ---------------------------------------------------------------------------

def stale_exit_still_due(live_unrealized_plpc) -> bool:
    """main.py Step 0 force-sells a position the last review flagged SELL past
    its stop or take-profit. The review's P&L is from the previous run, up to a
    weekend old, so Step 0 sold names that had since recovered (2026-12-26).
    This asks the broker's CURRENT mark instead: still at or past -STOP_LOSS_PCT
    or +TAKE_PROFIT_PCT. Unreadable -> True: an exit flagged by the review and
    unverifiable now still goes, as it did before."""
    try:
        pct = float(live_unrealized_plpc) * 100
    except (TypeError, ValueError):
        return True
    if pct != pct:
        return True
    return pct <= -(STOP_LOSS_PCT * 100) or pct >= (TAKE_PROFIT_PCT * 100)


def trim_order_plan(qty_held, pct):
    """(side, qty) that shrinks a position by ~pct, or None if there is nothing to trim.

    A position's qty is SIGNED: a short is negative. Both TRIM call sites
    (manager_agent, board_meeting) hard-coded SELL and, in board_meeting's case,
    multiplied the signed qty, so trimming a short either SOLD more of it
    (opening MORE short) or, via max(1, negative), sold exactly one share.
    A trim is a risk reducer by definition: sell a long, BUY BACK a short.
    Audit M01, 2026-11-16.
    """
    try:
        q = float(qty_held)
    except (TypeError, ValueError):
        return None
    if q != q or int(abs(q)) < 1:
        return None
    n = max(1, min(int(abs(q) * float(pct)), int(abs(q))))
    return ("SELL" if q > 0 else "BUY", n)


# The ONE place the account type is decided. The client below is built from it
# and the startup log line reads it, so the two can no longer disagree: until
# 2026-12-27 the client was `paper=True` while the log said "Trading mode: LIVE"
# (hard-coded), in every broker_stops and pipeline log (open-bugs H19).
PAPER = True


def trading_mode_label(paper: bool = PAPER) -> str:
    return "PAPER (Alpaca paper account)" if paper else "LIVE (real money)"


class AlpacaTrader:
    """
    Wraps the alpaca-py SDK for paper trading operations.
    """

    def __init__(self):
        try:
            from alpaca.trading.client import TradingClient
            from alpaca.trading.requests import (
                MarketOrderRequest, LimitOrderRequest,
                GetAssetsRequest, GetOrdersRequest,
            )
            from alpaca.trading.enums import OrderSide, TimeInForce, OrderStatus, AssetClass
            from alpaca.data.historical import StockHistoricalDataClient
            from alpaca.data.requests import StockLatestQuoteRequest

            self.client = TradingClient(
                api_key=ALPACA_API_KEY,
                secret_key=ALPACA_SECRET_KEY,
                paper=PAPER,
            )
            self.data_client = StockHistoricalDataClient(
                api_key=ALPACA_API_KEY,
                secret_key=ALPACA_SECRET_KEY,
            )

            # Store class references
            self._MarketOrderRequest  = MarketOrderRequest
            self._GetOrdersRequest    = GetOrdersRequest
            self._StockLatestQuoteRequest = StockLatestQuoteRequest
            self._OrderSide           = OrderSide
            self._TimeInForce         = TimeInForce
            self._OrderStatus         = OrderStatus

            logger.info("Alpaca trading client initialized")
            logger.info(f"  Trading mode: {trading_mode_label(PAPER)}")
        except ImportError:
            logger.error("alpaca-py not installed. Run: pip install alpaca-py")
            raise
        except Exception as e:
            logger.error(f"Alpaca init error: {e}")
            raise

    # -----------------------------------------------------------------------
    # Account Info
    # -----------------------------------------------------------------------

    def get_account(self) -> dict:
        """Return account summary as a dict."""
        acct = self.client.get_account()
        return {
            "portfolio_value": float(acct.portfolio_value),
            "cash":            float(acct.cash),
            "buying_power":    float(acct.buying_power),
            "equity":          float(acct.equity),
            "last_equity":     float(acct.last_equity),
            "pnl_today":       float(acct.equity) - float(acct.last_equity),
            "pnl_today_pct":   ((float(acct.equity) / float(acct.last_equity)) - 1) * 100
                               if float(acct.last_equity) > 0 else 0.0,
        }

    def get_positions(self) -> pd.DataFrame:
        """Return all open positions as a DataFrame."""
        positions = self.client.get_all_positions()
        if not positions:
            return pd.DataFrame()

        # alpaca-py declares current_price, market_value, unrealized_pl and
        # unrealized_plpc Optional: the broker sends null for a symbol it cannot
        # price (a halt, a ticker change, a delisting). float(None) on ONE such
        # holding used to raise out of this read for EVERY holding, so the
        # stop-loss, the short covers and reconciliation went dark for the
        # whole book (2026-12-27, open-bugs J1). Unpriced reads NaN instead:
        # no stop decision is made on it, and reconciliation counts it as
        # STOP_LOSS_UNEVALUABLE (HIGH) rather than passing it.
        nan = float("nan")

        def _num(v, default=nan):
            try:
                return float(v) if v is not None else default
            except (TypeError, ValueError):
                return default

        rows = []
        for p in positions:
            qty = _num(p.qty)
            # qty_available = shares not held for pending orders
            qty_avail = _num(getattr(p, "qty_available", None), qty)
            plpc = _num(getattr(p, "unrealized_plpc", None))
            rows.append({
                "ticker":         p.symbol,
                "qty":            qty,
                "qty_available":  qty_avail,
                "avg_entry":      _num(p.avg_entry_price),
                "current_price":  _num(getattr(p, "current_price", None)),
                "market_value":   _num(getattr(p, "market_value", None)),
                "unrealized_pl":  _num(getattr(p, "unrealized_pl", None)),
                "unrealized_pct": plpc * 100,
                "side":           p.side,
            })
        return pd.DataFrame(rows)

    # -----------------------------------------------------------------------
    # Price Fetching
    # -----------------------------------------------------------------------

    def get_latest_price(self, ticker: str) -> Optional[float]:
        """Get the latest ask price for a ticker."""
        try:
            req  = self._StockLatestQuoteRequest(symbol_or_symbols=ticker)
            data = self.data_client.get_stock_latest_quote(req)
            return float(data[ticker].ask_price)
        except Exception as e:
            logger.warning(f"Could not get price for {ticker}: {e}")
            return None

    # -----------------------------------------------------------------------
    # Order Execution
    # -----------------------------------------------------------------------

    def get_volatility(self, ticker: str, window: int = 20) -> float:
        """
        Fetch 20-day annualised historical volatility for a ticker.
        Returns a float (e.g. 0.30 = 30% annualised vol).
        Falls back to 0.30 if data unavailable (conservative default).
        """
        try:
            df = yf.download(ticker, period="60d", progress=False, auto_adjust=True)
            if isinstance(df.columns, pd.MultiIndex):
                df.columns = df.columns.get_level_values(0)
            if len(df) < window + 1:
                return 0.30
            returns = df["Close"].pct_change().dropna()
            daily_std = float(returns.tail(window).std())
            return daily_std * (252 ** 0.5)   # annualise
        except Exception:
            return 0.30   # fallback: assume 30% annualised vol

    def calculate_position_size(self, ticker: str,
                                conviction_score: float = 1.0,
                                current_weight_pct: float = 0.0,
                                cro_level: str = "UNKNOWN") -> tuple[int, float]:
        """
        Volatility-adjusted, conviction-weighted, regime-capped position sizing.

        Algorithm:
        1. Conviction multiplier (40% → 100% of cap based on star rating)
        2. Volatility scalar     (inverse vol — lower vol = larger position)
        3. Regime cap            (REGIME_MANDATES[cro_level].max_position_pct wins
                                  over MAX_POSITION_SIZE_PCT if stricter)
        4. Incremental cap       (for ADD: only buy the gap to the regime cap,
                                  not a full new position)

        Returns (shares, estimated_cost)
        """
        # Why this call sized to zero, in words, for submit_buy's skip note.
        # 2026-12-27: the VM's risk officer reported "88 of 280 approved
        # orders failed at the broker" for Dec 23-25. None of the 88 reached
        # the broker: each sized to zero shares here, and the one message
        # ("insufficient buying power or no price") could not say which of
        # three causes it was, while buying power was $298k at the time.
        self.last_size_reason = None
        acct  = self.get_account()
        price = self.get_latest_price(ticker)

        if price is None or price <= 0:
            self.last_size_reason = (f"no price for {ticker} "
                                     f"(latest ask {price!r}; market closed?)")
            return 0, 0.0

        # ── 1. Conviction multiplier (CIT-2026-204 — half-Kelly sizing) ────
        # Formula: multiplier = 0.5 + (conviction★ - 3) × 0.25
        #   3★ → 0.50×  |  4★ → 0.75×  |  5★ → 1.00×
        # Floor: 0.50× (never allocate less than half-target on any approved pick)
        # Ceiling: 1.50× (reserved for PDO DEPLOY_MORE + 5★ override)
        # This concentrates capital in the firm's highest-conviction ideas while
        # penalising marginal picks — a half-Kelly approach without full Kelly risk.
        if conviction_score > 1.0:
            # Star-rated input (1–5)
            conviction_mult = 0.5 + (conviction_score - 3.0) * 0.25
        else:
            # Normalised 0.0–1.0 input — convert back to 1–5 scale first
            star_equiv = conviction_score * 5.0
            conviction_mult = 0.5 + (star_equiv - 3.0) * 0.25
        # Apply floor/ceiling
        conviction_mult = max(0.50, min(1.50, conviction_mult))

        # ── 2. Volatility scalar ─────────────────────────────────────────
        vol = self.get_volatility(ticker)
        if vol <= 0.15:
            vol_scalar = 1.20
        elif vol <= 0.25:
            vol_scalar = 1.00
        elif vol <= 0.40:
            vol_scalar = 0.80
        else:
            vol_scalar = 0.60

        # ── 3. Regime-adaptive hard cap ──────────────────────────────────
        regime_cfg  = REGIME_MANDATES.get(cro_level, REGIME_MANDATES["UNKNOWN"])
        regime_cap  = regime_cfg["max_position_pct"]       # e.g. 0.05 in HIGH
        hard_cap    = min(MAX_POSITION_SIZE_PCT, regime_cap)

        raw_alloc = hard_cap * conviction_mult * vol_scalar
        target_pct = min(raw_alloc, hard_cap)              # conviction+vol can't exceed cap

        # ── 4. Incremental sizing for ADD ────────────────────────────────
        # If caller signals current position weight (via current_weight_pct),
        # only buy the incremental gap to the target weight so we never
        # stack full-size adds on top of an existing position.
        current_frac = current_weight_pct / 100.0          # convert % → fraction
        incremental  = max(0.0, target_pct - current_frac)

        max_dollars = min(
            acct["portfolio_value"] * incremental,
            acct["buying_power"],
        )

        shares = int(max_dollars / price)
        cost   = shares * price
        if shares <= 0:
            if incremental <= 0:
                self.last_size_reason = (
                    f"already at target ({current_weight_pct:.1f}% held, "
                    f"target {target_pct*100:.1f}%)")
            elif acct["buying_power"] <= 0:
                self.last_size_reason = "no buying power"
            else:
                self.last_size_reason = (
                    f"one share (${price:,.2f}) costs more than the "
                    f"${max_dollars:,.2f} budget")

        logger.info(
            f"  Position sizing [{ticker}]: "
            f"regime={cro_level} cap={hard_cap*100:.0f}% "
            f"conviction={conviction_score:.1f}★ ({conviction_mult*100:.0f}%) × "
            f"vol={vol*100:.0f}% (scalar {vol_scalar:.2f}) "
            f"→ target={target_pct*100:.1f}%  current={current_weight_pct:.1f}%  "
            f"incremental={incremental*100:.1f}% "
            f"= ${cost:.2f} ({shares} shares)"
        )

        return shares, cost

    def check_portfolio_correlation(self, new_ticker: str,
                                    warn_threshold: float = 0.70) -> dict:
        """
        Pairwise correlation check before adding a new position.

        Fetches 60 days of daily returns for new_ticker and all currently
        held positions.  Flags any existing position with |correlation| > warn_threshold
        (default 0.70) — adding a highly correlated name increases concentration risk
        without true diversification.

        Returns:
          {
            "ticker":         new_ticker,
            "correlations":   {held_ticker: float, ...},
            "high_corr":      [held_ticker, ...],  # above threshold
            "safe_to_add":    bool,                # True if no high correlations
            "max_corr":       float,               # highest absolute correlation found
          }
        """
        positions = self.get_positions()
        result = {
            "ticker":       new_ticker,
            "correlations": {},
            "high_corr":    [],
            "safe_to_add":  True,
            "max_corr":     0.0,
        }

        if positions.empty:
            return result   # No existing positions — always safe

        held = list(positions["ticker"].values)
        tickers_to_fetch = [new_ticker] + held

        try:
            raw = yf.download(tickers_to_fetch, period="60d",
                              progress=False, auto_adjust=True)
            if isinstance(raw.columns, pd.MultiIndex):
                closes = raw["Close"]
            else:
                closes = raw[["Close"]] if "Close" in raw.columns else raw

            returns = closes.pct_change().dropna()

            if new_ticker not in returns.columns:
                return result   # Can't compute — data unavailable

            new_ret = returns[new_ticker]
            for ht in held:
                if ht not in returns.columns:
                    continue
                corr = float(new_ret.corr(returns[ht]))
                result["correlations"][ht] = round(corr, 3)
                if abs(corr) >= warn_threshold:
                    result["high_corr"].append(ht)
                if abs(corr) > result["max_corr"]:
                    result["max_corr"] = abs(corr)

            result["safe_to_add"] = len(result["high_corr"]) == 0

            if result["high_corr"]:
                logger.warning(
                    f"  ⚠️  Correlation warning [{new_ticker}]: highly correlated with "
                    f"{result['high_corr']} (threshold: {warn_threshold:.0%}). "
                    f"Adding this position increases concentration risk."
                )
            else:
                logger.info(
                    f"  Correlation check [{new_ticker}]: max |corr| = {result['max_corr']:.2f} "
                    f"— no concentration concerns. ✓"
                )

        except Exception as e:
            logger.debug(f"  Correlation check failed for {new_ticker}: {e}")

        return result

    def submit_buy(self, ticker: str, conviction_score: float = 1.0,
                   current_weight_pct: float = 0.0,
                   cro_level: str = "UNKNOWN") -> Optional[dict]:
        """
        Submit a market buy order. Higher conviction → larger position (capped at regime limit).
        conviction_score:    1–5 (star rating) or 0.0–1.0 (normalised float).
        current_weight_pct:  Existing position weight as % of portfolio (for incremental ADD sizing).
        cro_level:           CRO risk level string for regime cap lookup.
        """
        # Why the last call placed nothing (2026-12-22: 65 "submit_buy returned
        # None" lines a day while the board pause refused every buy by design).
        self.last_buy_skip = None
        positions = self.get_positions()
        if not positions.empty and len(positions) >= MAX_OPEN_POSITIONS:
            logger.info(f"  Max positions ({MAX_OPEN_POSITIONS}) reached, skipping {ticker}")
            self.last_buy_skip = f"max positions ({MAX_OPEN_POSITIONS}) reached"
            return None

        shares, cost = self.calculate_position_size(
            ticker,
            conviction_score=conviction_score,
            current_weight_pct=current_weight_pct,
            cro_level=cro_level,
        )

        if shares <= 0:
            logger.warning(f"  Cannot size position for {ticker} (insufficient buying power or price unavailable)")
            self.last_buy_skip = ("could not size: "
                                  + (getattr(self, "last_size_reason", None)
                                     or "insufficient buying power or no price"))
            return None

        # Cash floor: never let cash drop below 20% of portfolio value.
        #
        # This block used to end in `except Exception: pass` and defaulted
        # portfolio_value to 1 when absent. Both turned a degraded read into
        # permission to buy: a failed get_account() skipped the floor entirely,
        # and a missing equity made the floor $0.20, which no order can breach.
        # NaN did the same more quietly — `nan < anything` is False, so a NaN
        # cash balance passes a floor check it can never satisfy. A constant
        # substituted for a failed read is a decision, and all three of these
        # decided "go" (memories `fallback-that-means-act`, `nan-is-not-none`).
        # Refusing to buy when the floor cannot be evaluated costs an
        # opportunity; buying costs cash the firm may not have.
        try:
            from risk_gate import _finite as _num
        except Exception:                                # pragma: no cover
            def _num(x):
                try:
                    v = float(x)
                except (TypeError, ValueError):
                    return None
                return v if v == v and abs(v) != float("inf") else None
        try:
            _acct_cf = self.get_account()
        except Exception as _cf_e:
            logger.warning(f"  [CASH FLOOR] Skipping {ticker} — could not read the "
                           f"account to evaluate the floor: {_cf_e}")
            self.last_buy_skip = f"cash floor: account unreadable ({_cf_e})"
            return None
        _cash_cf = _num(_acct_cf.get("cash"))
        _pv_cf   = _num(_acct_cf.get("portfolio_value"))
        if _cash_cf is None or _pv_cf is None or _pv_cf <= 0:
            logger.warning(
                f"  [CASH FLOOR] Skipping {ticker} — account returned cash="
                f"{_acct_cf.get('cash')!r} equity={_acct_cf.get('portfolio_value')!r}; "
                f"the floor cannot be evaluated against those."
            )
            self.last_buy_skip = "cash floor: account values unusable"
            return None
        if (_cash_cf - cost) < (_pv_cf * MIN_CASH_FLOOR_PCT):
            logger.warning(
                f"  [CASH FLOOR] Skipping {ticker} — buying {shares} shares (${cost:,.0f}) "
                f"would drop cash to ${_cash_cf - cost:,.0f} "
                f"({(_cash_cf - cost) / _pv_cf * 100:.1f}%), below {MIN_CASH_FLOOR_PCT*100:.0f}% floor."
            )
            self.last_buy_skip = (f"cash floor: would leave {(_cash_cf - cost) / _pv_cf * 100:.1f}%, "
                                  f"below {MIN_CASH_FLOOR_PCT*100:.0f}%")
            return None

        # Run pairwise correlation check — warn but don't block (Manager Agent decides)
        corr_result = self.check_portfolio_correlation(ticker)
        if not corr_result["safe_to_add"]:
            logger.warning(
                f"  [Correlation] {ticker} is highly correlated with "
                f"{corr_result['high_corr']} — consider reducing size or skipping"
            )

        try:
            order_req = self._MarketOrderRequest(
                symbol=ticker,
                qty=shares,
                side=self._OrderSide.BUY,
                time_in_force=self._TimeInForce.DAY,
            )
            order = self.client.submit_order(order_req)
            logger.info(f"  BUY ORDER: {shares} shares of {ticker} @ ~${cost/shares:.2f} = ~${cost:.2f}")
            return {
                "id":     str(order.id),
                "ticker": ticker,
                "qty":    shares,
                "side":   "buy",
                "status": str(order.status),
            }
        except Exception as e:
            self.last_buy_skip = str(e)
            if type(e).__name__ == "RiskLimitBlocked":
                # A designed refusal (risk_gate verdict leads the message), not
                # a broker failure: WARNING, like order_ledger logs it.
                logger.warning(f"  Buy not placed for {ticker}: {e}")
            else:
                logger.error(f"  Buy order failed for {ticker}: {e}")
            return None

    def submit_sell(self, ticker: str, reason: str = "signal") -> Optional[dict]:
        """Submit a market sell order for the full position in ticker."""
        try:
            # Fetch position qty before building the order request
            positions = self.get_positions()
            if positions.empty or ticker not in positions["ticker"].values:
                logger.warning(f"  ⚠ No position in {ticker} to sell — skipping")
                return None

            pos_row = positions[positions["ticker"] == ticker]
            # Use qty_available (not held for pending orders) to avoid error 40310000
            qty_avail_col = "qty_available" if "qty_available" in pos_row.columns else "qty"
            qty = int(pos_row[qty_avail_col].values[0])
            total = int(pos_row["qty"].values[0]) if "qty" in pos_row.columns else qty
            # Long or short is the POSITION's sign, not qty_available's: while
            # broker_stops' buy-stop rests above a short, the broker reports the
            # short's qty_available as 0, so this read the INTC short as a fully
            # reserved long, never freed our stop and returned "held for pending
            # orders": the -7% stop and the momentum-short covers could not fire
            # (2026-12-27, open-bugs J3).
            is_short = total < 0
            # 2026-12-26 (open-bugs F1): a resting broker stop (broker_stops.py)
            # holds the whole position, so qty_available reads 0 and this returned
            # "held for pending orders" BEFORE submit_order, i.e. before the
            # order_ledger hook that frees the shares. Every code exit (-7% stop,
            # take-profit, 60-day sale, manager/board sells) would have gone
            # silent. Free our stop here and re-read.
            if abs(qty) < abs(total):
                try:
                    import broker_stops
                    if broker_stops.release(self.client, ticker):
                        positions = self.get_positions()
                        pos_row = positions[positions["ticker"] == ticker]
                        if not pos_row.empty:
                            qty = int(pos_row[qty_avail_col].values[0])
                except Exception as _bse:
                    logger.warning(f"  broker stop release for {ticker} failed: {_bse}")

            # A SHORT position carries a NEGATIVE qty, and closing it means BUYING
            # to cover — not selling, which would double the short. This branch was
            # missing: the `qty <= 0` guard below caught every short and returned
            # None with a misleading "held for pending orders" warning, so the short
            # book could OPEN positions but never close them. Neither the
            # cover-above-50MA rule nor the -10% stop-loss could ever fire; six
            # shorts sat un-closeable, one of them (XLE) 3% ABOVE its 50MA and long
            # past its documented cover trigger.
            if is_short and qty != 0:
                # Never let a short fall through to the SELL below: that would
                # add to it. Cover what is free, at most the whole short.
                cover_qty = min(abs(qty), abs(total))
                order_req = self._MarketOrderRequest(
                    symbol=ticker,
                    qty=cover_qty,
                    side=self._OrderSide.BUY,          # buy-to-cover
                    time_in_force=self._TimeInForce.DAY,
                )
                order = self.client.submit_order(order_req)
                logger.info(f"  BUY-TO-COVER ({reason}): {cover_qty} shares of {ticker}")
                return {
                    "id":     str(order.id),
                    "ticker": ticker,
                    "qty":    cover_qty,
                    "side":   "buy_to_cover",
                    "reason": reason,
                    "status": str(order.status),
                }

            if qty == 0:
                total_qty = int(pos_row["qty"].values[0])
                logger.warning(
                    f"  ⚠ {ticker} available qty={qty} (total={total_qty}) — "
                    f"all shares held for pending orders. Skipping to avoid error 40310000."
                )
                return None

            order_req = self._MarketOrderRequest(
                symbol=ticker,
                qty=qty,
                side=self._OrderSide.SELL,
                time_in_force=self._TimeInForce.DAY,
            )
            order = self.client.submit_order(order_req)
            logger.info(f"  SELL ORDER ({reason}): {qty} shares of {ticker}")
            return {
                "id":     str(order.id),
                "ticker": ticker,
                "qty":    qty,
                "side":   "sell",
                "reason": reason,
                "status": str(order.status),
            }
        except Exception as e:
            logger.error(f"  Sell order failed for {ticker}: {e}")
            return None

    # -----------------------------------------------------------------------
    # Risk Management — Stop Loss / Take Profit / Max Hold
    # -----------------------------------------------------------------------

    def enforce_risk_rules(self, entry_dates: dict,
                           exclude_tickers: set = None) -> list[dict]:
        """
        Check all open positions for stop-loss, take-profit, and max hold violations.
        entry_dates: {ticker: datetime_of_entry}
        exclude_tickers: set of tickers already closed this cycle (Step 0 stale-exit).
          Skipping them avoids duplicate sell orders and double sell_log entries.
        Returns list of executed sell order dicts.
        """
        positions = self.get_positions()
        executed  = []
        skip      = exclude_tickers or set()

        if positions.empty:
            return executed

        today = datetime.now()

        # First Eagle holdings follow only First Eagle's own exits (fe_holdings:
        # off unless config.FE_OWN_EXITS_ENABLED, and only while fe_executor's
        # exits are checking in). Empty set = every position gets these rules.
        try:
            import fe_holdings
            fe_own = fe_holdings.own_exits_symbols(
                {str(r["ticker"]).upper(): float(r["qty"]) for _, r in positions.iterrows()})
        except Exception as e:
            logger.warning(f"  [enforce_risk_rules] FE exemption check failed, normal rules apply: {e}")
            fe_own = set()

        for _, pos in positions.iterrows():
            ticker     = pos["ticker"]

            if ticker in skip:
                logger.info(
                    f"  [enforce_risk_rules] Skipping {ticker} — "
                    f"already closed by stale-exit enforcement this cycle."
                )
                continue
            if str(ticker).upper() in fe_own:
                logger.info(f"  [enforce_risk_rules] {ticker}: First Eagle holding, "
                            f"its own exits apply (fe_executor --exits)")
                continue

            pnl_pct    = pos["unrealized_pct"]
            # No entry date means no fill for this symbol in the broker window
            # entry_date_ledger reads (main.py reconciles from it first). This
            # used to default to "bought yesterday", which made the max-hold
            # exit silently impossible for exactly the oldest positions
            # (2026-12-26). Unknown stays unknown: no max-hold sale on a guess,
            # but it is said every run, and stop/take-profit still apply.
            entry_date = entry_dates.get(ticker)
            hold_days  = (today - entry_date).days if entry_date else None
            if hold_days is None:
                logger.warning(
                    f"  [enforce_risk_rules] {ticker} has no entry date, so the "
                    f"{HOLD_DAYS_MAX}-day max-hold cannot be judged; stop-loss "
                    f"and take-profit still apply. Check entry_date_ledger.")

            # Regime-adaptive stop-loss (board-approved 2026-05-06):
            # Tighten stops in high-stress regimes to limit drawdown per position.
            _cro_path = "data/risk_bulletin.json"   # public bulletin, not the private full report
            _cro_lvl  = "UNKNOWN"
            try:
                if os.path.exists(_cro_path):
                    import json as _json
                    with open(_cro_path) as _crf:
                        _crpt = _json.load(_crf)
                    _cro_lvl = _crpt.get("risk_level", "UNKNOWN")
            except Exception:
                pass
            _regime_stop = {
                "CRITICAL": 0.04,
                "HIGH":     0.05,
                "ELEVATED": 0.07,
                "GREEN":    STOP_LOSS_PCT,
                "UNKNOWN":  STOP_LOSS_PCT,
            }.get(_cro_lvl, STOP_LOSS_PCT)

            reason = None

            if pnl_pct <= -(_regime_stop * 100):
                reason = f"stop_loss ({pnl_pct:.1f}%, regime={_cro_lvl}, threshold={_regime_stop*100:.0f}%)"
            elif pnl_pct >= (TAKE_PROFIT_PCT * 100):
                reason = f"take_profit ({pnl_pct:.1f}%)"
            elif hold_days is not None and hold_days >= HOLD_DAYS_MAX:
                reason = f"max_hold ({hold_days} days)"

            if pnl_pct != pnl_pct and reason is None:
                logger.warning(f"  [enforce_risk_rules] {ticker}: the broker sent no "
                               f"price, so its stop and take-profit cannot be judged "
                               f"this run (the broker stop still rests).")

            if reason:
                # One sale that raises (a broker timeout, a refused order) must
                # not leave the remaining holdings unjudged this run (2026-12-27,
                # open-bugs J2). submit_sell catches its own errors today; this is
                # the loop's guarantee, not submit_sell's.
                try:
                    result = self.submit_sell(ticker, reason=reason)
                except Exception as e:
                    logger.error(f"  [enforce_risk_rules] {ticker} {reason}: sell "
                                 f"raised, next holding still judged: {e}")
                    result = None
                if result:
                    result["pnl_pct"] = pnl_pct
                    executed.append(result)

        return executed

    # -----------------------------------------------------------------------
    # Portfolio Snapshot
    # -----------------------------------------------------------------------

    def get_portfolio_snapshot(self) -> dict:
        """Full portfolio snapshot for daily reporting."""
        acct      = self.get_account()
        positions = self.get_positions()

        total_invested  = 0.0
        total_unrealized = 0.0

        if not positions.empty:
            total_invested   = positions["market_value"].sum()
            total_unrealized = positions["unrealized_pl"].sum()

        return {
            "timestamp":         datetime.now().isoformat(),
            "portfolio_value":   acct["portfolio_value"],
            "cash":              acct["cash"],
            "buying_power":      acct["buying_power"],
            "total_invested":    total_invested,
            "unrealized_pnl":    total_unrealized,
            "pnl_today":         acct["pnl_today"],
            "pnl_today_pct":     acct["pnl_today_pct"],
            "n_positions":       len(positions),
            "positions":         positions.to_dict("records") if not positions.empty else [],
            "return_vs_start":   acct["pnl_today_pct"],  # day-over-day return from Alpaca
        }


    # -----------------------------------------------------------------------
    # Long-Short Strategy — Regime Hedge + Momentum Shorts
    # -----------------------------------------------------------------------

    def get_spy_regime(self) -> tuple[bool, float, float]:
        """
        Check whether SPY is above or below its 200-day moving average.
        Returns (is_bull: bool, spy_price: float, ma200: float)
        """
        try:
            spy = yf.download("SPY", period="300d", progress=False, auto_adjust=True)
            if isinstance(spy.columns, pd.MultiIndex):
                spy.columns = spy.columns.get_level_values(0)
            current = float(spy["Close"].iloc[-1])
            ma200   = float(spy["Close"].iloc[-200:].mean())
            return current >= ma200, current, ma200
        except Exception as e:
            logger.warning(f"Could not fetch SPY regime data: {e}")
            return True, 0.0, 0.0   # Default to bull if data unavailable

    # Hysteresis band around the 200-day MA. Without it, when SPY hovers within
    # a fraction of a percent of its 200MA, tiny intraday moves flip the regime
    # bull↔bear every pipeline run — selling the SH hedge and buying it right
    # back (observed: net-zero 145-share round trips every ~20 min all day).
    # Inside ±this band we HOLD the current posture instead of trading. SPY must
    # cross the MA by more than the band to actually flip the hedge on/off.
    HEDGE_MA_DEADBAND_PCT = 1.5

    def manage_regime_hedge(self) -> dict:
        """
        Bear regime  → buy SH (inverse S&P500 ETF) at 20% of portfolio.
        Bull regime  → sell SH if held, free cash for longs.
        Neutral zone (SPY within ±HEDGE_MA_DEADBAND_PCT of its 200MA) → hold the
        current posture, no trade. This deadband is what stops the flip-flop churn.
        Returns action summary dict.
        """
        is_bull, spy_price, ma200 = self.get_spy_regime()
        pct_from_ma = ((spy_price - ma200) / ma200 * 100) if ma200 > 0 else 0
        positions   = self.get_positions()
        has_hedge   = (not positions.empty and
                       HEDGE_ETF in positions["ticker"].values)

        # Neutral deadband: too close to the 200MA to trust the signal — keep
        # whatever posture we already hold rather than round-tripping the lot.
        if abs(pct_from_ma) <= self.HEDGE_MA_DEADBAND_PCT:
            regime_str = f"NEUTRAL (SPY {pct_from_ma:+.1f}% vs 200MA, within ±{self.HEDGE_MA_DEADBAND_PCT}% deadband)"
            posture = "hedge held" if has_hedge else "no hedge"
            logger.info(f"  {regime_str} — holding current posture ({posture}), no trade")
            return {"action": "hold_deadband", "regime": regime_str, "has_hedge": has_hedge}

        if is_bull:
            regime_str = f"BULL (SPY {pct_from_ma:+.1f}% above 200MA)"
            if has_hedge:
                logger.info(f"  Regime flipped to BULL — closing {HEDGE_ETF} hedge")
                self.submit_sell(HEDGE_ETF, reason="regime_bull")
                return {"action": "sold_hedge", "regime": regime_str}
            logger.info(f"  {regime_str} — no hedge needed")
            return {"action": "none", "regime": regime_str}
        else:
            regime_str = f"BEAR (SPY {pct_from_ma:+.1f}% below 200MA)"
            if has_hedge:
                logger.info(f"  {regime_str} — {HEDGE_ETF} hedge already active")
                return {"action": "hedge_active", "regime": regime_str}
            # Buy SH
            acct          = self.get_account()
            hedge_dollars = acct["portfolio_value"] * HEDGE_POSITION_PCT
            price         = self.get_latest_price(HEDGE_ETF)
            if price and price > 0:
                shares = int(hedge_dollars / price)
                if shares > 0:
                    try:
                        order_req = self._MarketOrderRequest(
                            symbol=HEDGE_ETF,
                            qty=shares,
                            side=self._OrderSide.BUY,
                            time_in_force=self._TimeInForce.DAY,
                        )
                        self.client.submit_order(order_req)
                        logger.info(
                            f"  HEDGE BUY: {shares} shares {HEDGE_ETF} "
                            f"@ ~${price:.2f} = ~${shares*price:,.0f} "
                            f"({HEDGE_POSITION_PCT*100:.0f}% of portfolio)"
                        )
                        return {"action": "bought_hedge", "regime": regime_str,
                                "shares": shares, "cost": shares * price}
                    except Exception as e:
                        logger.error(f"  Hedge order failed: {e}")
            return {"action": "hedge_failed", "regime": regime_str}

    def manage_tail_hedge(self, cro_risk_level: str) -> dict:
        """
        Proactive tail hedge — board directive 2026-04-27.

        Policy:
          HIGH / CRITICAL  → maintain a 5% SH allocation regardless of whether
                             SPY is above or below its 200-day MA.  This is a
                             pre-emptive hedge: we buy protection while it is
                             still cheap (low VIX environment) rather than
                             waiting for the market to confirm a bear regime.
          ELEVATED or lower → tail hedge is NOT held; the automatic 200MA
                             regime hedge (manage_regime_hedge) governs.

        This method is called AFTER manage_regime_hedge() so it can inspect
        the resulting position without interfering with the regime hedge logic.
        If manage_regime_hedge() already bought a full 20% SH position, this
        method does nothing (position already exists and is larger than 5%).
        """
        TAIL_HEDGE_PCT    = 0.05      # 5% of portfolio when risk is elevated
        TAIL_HEDGE_TIERS  = {"HIGH", "CRITICAL"}

        positions = self.get_positions()
        has_sh    = (not positions.empty and
                     HEDGE_ETF in positions["ticker"].values)

        if cro_risk_level not in TAIL_HEDGE_TIERS:
            # Risk is ELEVATED or below — if a tail hedge (≤7%) is held from a
            # prior HIGH cycle, close it so the 200MA logic governs cleanly.
            if has_sh:
                sh_rows = positions[positions["ticker"] == HEDGE_ETF]
                acct    = self.get_account()
                sh_value = float(sh_rows["market_value"].values[0]) if not sh_rows.empty else 0
                sh_pct   = (sh_value / acct["portfolio_value"] * 100) if acct["portfolio_value"] > 0 else 0
                if sh_pct <= 7.0:
                    logger.info(
                        f"  TAIL HEDGE: CRO risk dropped to {cro_risk_level} — "
                        f"closing proactive {HEDGE_ETF} position ({sh_pct:.1f}% of portfolio)"
                    )
                    self.submit_sell(HEDGE_ETF, reason="tail_hedge_risk_reduced")
                    return {"action": "sold_tail_hedge", "cro_risk_level": cro_risk_level,
                            "reason": f"CRO risk reduced to {cro_risk_level}"}
            return {"action": "none", "cro_risk_level": cro_risk_level}

        # Risk is HIGH or CRITICAL — ensure SH is held at ~5%
        if has_sh:
            logger.info(
                f"  TAIL HEDGE: {HEDGE_ETF} already held during {cro_risk_level} risk — no action"
            )
            return {"action": "hedge_active", "cro_risk_level": cro_risk_level}

        # Buy the tail hedge
        acct          = self.get_account()
        hedge_dollars = acct["portfolio_value"] * TAIL_HEDGE_PCT
        price         = self.get_latest_price(HEDGE_ETF)
        if not price or price <= 0:
            logger.warning("  TAIL HEDGE: Could not fetch SH price — skipping")
            return {"action": "hedge_failed", "cro_risk_level": cro_risk_level}

        shares = int(hedge_dollars / price)
        if shares <= 0:
            logger.warning("  TAIL HEDGE: Insufficient capital for SH position")
            return {"action": "hedge_skipped", "cro_risk_level": cro_risk_level}

        try:
            order_req = self._MarketOrderRequest(
                symbol=HEDGE_ETF,
                qty=shares,
                side=self._OrderSide.BUY,
                time_in_force=self._TimeInForce.DAY,
            )
            self.client.submit_order(order_req)
            logger.info(
                f"  TAIL HEDGE BUY: {shares} × {HEDGE_ETF} @ ~${price:.2f} "
                f"= ~${shares * price:,.0f} ({TAIL_HEDGE_PCT*100:.0f}% of portfolio) "
                f"| CRO risk: {cro_risk_level}"
            )
            return {
                "action":          "bought_tail_hedge",
                "cro_risk_level":  cro_risk_level,
                "shares":          shares,
                "cost":            shares * price,
                "pct_of_portfolio": TAIL_HEDGE_PCT * 100,
            }
        except Exception as e:
            logger.error(f"  TAIL HEDGE order failed: {e}")
            return {"action": "hedge_failed", "cro_risk_level": cro_risk_level}

    def get_momentum_short_candidates(self, cro_risk_level: str = "MEDIUM") -> list[str]:
        """
        Screen SHORT_CANDIDATES for confirmed downtrend:
          - Current price below 50-day MA
          - Current price below 200-day MA
        Returns tickers that pass both conditions (worst first).

        Short book is only activated when CRO >= SHORT_BOOK_CRO_MIN (HIGH).
        In CRITICAL regime: allows MAX_SHORT_POSITIONS + SHORT_BOOK_CRITICAL_BONUS slots.
        """
        # Short book gate — only activate in HIGH or CRITICAL CRO
        if not SHORT_BOOK_ENABLED:
            logger.info("  Short book disabled (SHORT_BOOK_ENABLED=False)")
            return []

        _cro_rank = {"LOW": 0, "MEDIUM": 1, "ELEVATED": 2, "HIGH": 3, "CRITICAL": 4}
        _min_rank = _cro_rank.get(SHORT_BOOK_CRO_MIN, 3)
        _cur_rank = _cro_rank.get(cro_risk_level, 1)

        # Korea/AI-hardware regime shorts (tech_short_pod) — the KR-stress signal
        # is itself a risk regime, so it can activate the short book even when CRO
        # is below HIGH. The pod already fail-closes on a stale/inactive signal.
        kr_tickers = []
        if KR_STRESS_ACTIVATES_SHORTS and _tech_short is not None:
            try:
                kr_tickers = _tech_short.load_candidates()
            except Exception as e:
                logger.warning(f"  tech_short_pod load failed: {e}")

        if _cur_rank < _min_rank and not kr_tickers:
            logger.info(
                f"  Short book inactive (CRO={cro_risk_level} < required={SHORT_BOOK_CRO_MIN}, "
                f"no KR-stress shorts)"
            )
            return []

        # In CRITICAL, allow extra slots
        max_slots = MAX_SHORT_POSITIONS
        if cro_risk_level == "CRITICAL":
            max_slots += SHORT_BOOK_CRITICAL_BONUS

        # KR-stress-ranked tech names lead the screen (already ranked worst-first
        # by the pod); the standing SHORT_CANDIDATES follow. Dedup, preserve order.
        _universe = list(dict.fromkeys(list(kr_tickers) + list(SHORT_CANDIDATES)))
        if kr_tickers:
            logger.info(f"  Korea-stress shorts active — screening {kr_tickers} first")

        confirmed = []
        for ticker in _universe:
            try:
                df = yf.download(ticker, period="250d", progress=False, auto_adjust=True)
                if isinstance(df.columns, pd.MultiIndex):
                    df.columns = df.columns.get_level_values(0)
                if len(df) < 50:
                    continue
                price = float(df["Close"].iloc[-1])
                ma50  = float(df["Close"].iloc[-50:].mean())
                ma200 = float(df["Close"].iloc[-200:].mean()) if len(df) >= 200 else ma50
                pct_from_50  = (price - ma50)  / ma50  * 100
                pct_from_200 = (price - ma200) / ma200 * 100
                if price < ma50 and price < ma200:
                    # ANTI-CHASING GATE — same rule as tech_short_pod, imported from
                    # it so there is ONE definition and the two paths cannot drift.
                    # This legacy screen used to rank by (pct_from_50 + pct_from_200)
                    # and sort "most below MAs first", i.e. it treated maximum
                    # downside extension as the BEST short. Measured over 5y that is
                    # backwards: from this much extension the average forward 20-day
                    # return is positive and shorts win well under half the time.
                    # Extension is a disqualifier, never a ranking bonus.
                    if _tech_short is not None:
                        pctile = _tech_short._extension_pctile(df["Close"], pct_from_50)
                        if pctile < _tech_short.MIN_EXTENSION_PCTILE:
                            logger.info(
                                f"    SKIP {ticker} — {pct_from_50:+.1f}% vs 50MA is the "
                                f"{pctile:.1f}th percentile of its own history; "
                                f"mean-reversion/squeeze risk, not a short"
                            )
                            continue
                    # Rank on structural damage (drop from 52w high), not extension.
                    hi_52w = float(df["Close"].iloc[-252:].max()) if len(df) >= 60 else price
                    pct_from_high = (price - hi_52w) / hi_52w * 100 if hi_52w else 0.0
                    confirmed.append((ticker, pct_from_high))
                    logger.info(
                        f"    SHORT candidate: {ticker} — "
                        f"{pct_from_50:+.1f}% vs 50MA, {pct_from_200:+.1f}% vs 200MA, "
                        f"{pct_from_high:+.1f}% off 52w high | CRO={cro_risk_level}"
                    )
            except Exception as e:
                logger.warning(f"  Could not screen {ticker}: {e}")
        # Sort by most structural damage first (NOT by extension — see above)
        confirmed.sort(key=lambda x: x[1])
        return [t for t, _ in confirmed[:max_slots]]

    def manage_momentum_shorts(self) -> list[dict]:
        """
        Open short positions on confirmed momentum short candidates.
        Covers (closes) shorts on any that have recovered above their 50MA.
        Returns list of actions taken.
        """
        positions = self.get_positions()
        actions   = []

        # 1. Cover any existing shorts that have recovered
        if not positions.empty:
            existing_shorts = positions[positions["qty"] < 0]["ticker"].tolist()
            for ticker in existing_shorts:
                try:
                    df    = yf.download(ticker, period="60d", progress=False, auto_adjust=True)
                    if isinstance(df.columns, pd.MultiIndex):
                        df.columns = df.columns.get_level_values(0)
                    price = float(df["Close"].iloc[-1])
                    ma50  = float(df["Close"].iloc[-50:].mean()) if len(df) >= 50 else price
                    pnl   = float(positions[positions["ticker"]==ticker]["unrealized_pct"].values[0])
                    # Cover if: price recovered above 50MA OR stop-loss hit (+10% loss on short)
                    # submit_sell() RETURNS None on refusal rather than raising, so the
                    # action is only recorded once an order actually came back. Recording
                    # it unconditionally is how the log reported "COVERED: XLE" on
                    # 2026-07-30 while the position was still open — a false audit trail
                    # that hid the un-closeable short book.
                    if price > ma50:
                        logger.info(f"  COVER SHORT {ticker} — recovered above 50MA")
                        res = self.submit_sell(ticker, reason="short_cover_recovery")
                        if res:
                            actions.append({"action": "covered", "ticker": ticker,
                                            "reason": "recovery", "order_id": res.get("id")})
                        else:
                            logger.error(f"  ⚠ COVER FAILED {ticker} — cover rule fired but no "
                                         f"order was placed; position still open")
                            actions.append({"action": "cover_failed", "ticker": ticker,
                                            "reason": "recovery"})
                    elif pnl <= -10.0:
                        logger.info(f"  COVER SHORT {ticker} — stop loss hit ({pnl:.1f}%)")
                        res = self.submit_sell(ticker, reason="short_stop_loss")
                        if res:
                            actions.append({"action": "covered", "ticker": ticker,
                                            "reason": "stop_loss", "order_id": res.get("id")})
                        else:
                            logger.error(f"  ⚠ COVER FAILED {ticker} — stop-loss fired but no "
                                         f"order was placed; position still open")
                            actions.append({"action": "cover_failed", "ticker": ticker,
                                            "reason": "stop_loss"})
                except Exception as e:
                    logger.warning(f"  Could not evaluate short {ticker}: {e}")

        # 2. Open new shorts on confirmed candidates
        acct           = self.get_account()
        positions      = self.get_positions()  # refresh after covers
        current_shorts = [] if positions.empty else positions[positions["qty"] < 0]["ticker"].tolist()

        if len(current_shorts) >= MAX_SHORT_POSITIONS:
            logger.info(f"  Max short positions ({MAX_SHORT_POSITIONS}) reached")
            return actions

        # Read current CRO level to pass into short candidate screener
        _cro_level_for_shorts = "MEDIUM"
        try:
            import json as _js
            _rb_path = "data/risk_bulletin.json"
            if os.path.exists(_rb_path):
                _rb = _js.load(open(_rb_path))
                _cro_level_for_shorts = _rb.get("risk_level", "MEDIUM")
        except Exception:
            pass
        candidates = self.get_momentum_short_candidates(cro_risk_level=_cro_level_for_shorts)
        for ticker in candidates:
            if ticker in current_shorts:
                continue
            if len(current_shorts) >= MAX_SHORT_POSITIONS:
                break
            price = self.get_latest_price(ticker)
            if not price or price <= 0:
                continue
            short_dollars = acct["portfolio_value"] * SHORT_POSITION_SIZE_PCT
            shares        = int(short_dollars / price)
            if shares <= 0:
                continue
            try:
                order_req = self._MarketOrderRequest(
                    symbol=ticker,
                    qty=shares,
                    side=self._OrderSide.SELL,   # Sell short = submit SELL with no position
                    time_in_force=self._TimeInForce.DAY,
                )
                self.client.submit_order(order_req)
                logger.info(
                    f"  SHORT ORDER: {shares} shares {ticker} "
                    f"@ ~${price:.2f} = ~${shares*price:,.0f}"
                )
                current_shorts.append(ticker)
                actions.append({"action": "shorted", "ticker": ticker,
                                "shares": shares, "price": price})
            except Exception as e:
                logger.error(f"  Short order failed for {ticker}: {e}")

        return actions


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    trader = AlpacaTrader()
    snap   = trader.get_portfolio_snapshot()
    print(f"\nPortfolio Value: ${snap['portfolio_value']:,.2f}")
    print(f"Cash:            ${snap['cash']:,.2f}")
    print(f"Today's P&L:     ${snap['pnl_today']:+,.2f} ({snap['pnl_today_pct']:+.2f}%)")
    print(f"Return vs Start: {snap['return_vs_start']:+.2f}%")
    print(f"Open Positions:  {snap['n_positions']}")
