"""
broker_stops.py — resting "disaster" stop orders at the broker for every holding.

Why (2026-12-24, open-bugs A5): every exit in the firm (main.py's -7% stop,
take-profit, the 60-day sale, canary's -8%) is code that runs on the VM a few
times a day. If the VM is down, nothing sells, however far a stock falls. A stop
order resting AT ALPACA keeps working when every one of our hosts is off.

Design:
  * One GTC stop per holding, at BROKER_STOP_PCT from the average entry price
    (sell-stop below a long, buy-stop above a short). It is wider than the
    code's own -7% on purpose: while the VM is up, the code exits first and the
    broker stop never fires; it only matters when the code cannot run.
  * Our stops are recognised by their stamp source ("broker_stops"), which
    order_ledger writes on every order. Nothing else is ever cancelled.
  * A resting stop RESERVES the shares (Alpaca: held_for_orders), so every other
    sell would fail "insufficient qty available". order_ledger therefore calls
    release() before any other exit order on the same symbol; the next
    refresh() re-places a stop for whatever is still held.
  * Off by default (config.BROKER_STOPS_ENABLED). `--dry-run` (the default)
    only prints the plan and sends nothing.

Usage:
  python3 broker_stops.py            # dry run: show what would be placed
  python3 broker_stops.py --apply    # place/replace (needs BROKER_STOPS_ENABLED)
"""
import logging
import sys
from typing import List, Optional

logger = logging.getLogger("broker_stops")

SOURCE = "broker_stops"
# What order_ledger actually writes into the stamp for an order placed from this
# module: make_stamp() runs the module name through _clean(), which keeps only
# [a-z0-9]. Comparing against "broker_stops" never matched a real stop
# (2026-12-26, F14): release() freed nothing and every refresh re-placed.
try:
    import order_ledger as _ol
    STAMP_SOURCE = _ol._clean(SOURCE, 24)
except Exception:                                   # pragma: no cover
    STAMP_SOURCE = "brokerstops"


def _cfg():
    try:
        import config
        return (bool(getattr(config, "BROKER_STOPS_ENABLED", False)),
                float(getattr(config, "BROKER_STOP_PCT", 0.15)))
    except Exception:
        return False, 0.15


def _f(v) -> Optional[float]:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _side(o) -> str:
    return str(getattr(o, "side", "")).lower()


def is_ours(order) -> bool:
    try:
        import order_ledger
        st = order_ledger.parse_stamp(getattr(order, "client_order_id", None))
        return bool(st and st["source"] == STAMP_SOURCE)
    except Exception:
        return False


def exempt_symbols() -> set:
    """Symbols owned by a pod whose own exit rules must win (config
    BROKER_STOP_EXEMPT_PODS). First Eagle holds for years with a 25% hard stop
    and thesis breaks; a 15% broker stop would sell its names first
    (2026-12-26, raised by the First Eagle thread; FE exit policy pending
    Jack). Unknown -> empty set, i.e. every holding keeps its stop."""
    try:
        import config, pod_ledger
        pods = set(getattr(config, "BROKER_STOP_EXEMPT_PODS", ()) or ())
        return {s for s, p in pod_ledger.attribution_map().items() if p in pods}
    except Exception as e:
        logger.warning(f"  [broker_stops] exempt list unavailable: {e}")
        return set()


def fe_backstop_symbols(positions) -> set:
    """First Eagle names that follow only FE's own exits (fe_holdings rules:
    switched on, heartbeat fresh, every share bought by FE, ledger says pod_fe).
    Jack, 2026-12-26 19:12Z: FE names skip the account-wide stops and use FE's
    own 25% stop. They still get a resting broker stop, at the wider
    BROKER_STOP_FE_BACKSTOP_PCT, in case every host is down. Unknown -> empty
    set, i.e. the normal 15% stop."""
    try:
        import fe_holdings
        held = {str(getattr(p, "symbol", "")).upper(): _f(getattr(p, "qty", None)) or 0.0
                for p in positions or []}
        return set(fe_holdings.own_exits_symbols(held))
    except Exception as e:
        logger.warning(f"  [broker_stops] First Eagle list unavailable, normal stops apply: {e}")
        return set()


def _fe_backstop_pct() -> float:
    try:
        import config
        return float(getattr(config, "BROKER_STOP_FE_BACKSTOP_PCT", 0.30))
    except Exception:
        return 0.30


def plan(positions, open_orders, pct: float, exempt=None,
         backstop=None, backstop_pct: float = 0.30) -> List[dict]:
    """Pure: what each holding needs. Sends nothing.

    positions: broker position objects (symbol, qty, avg_entry_price, current_price).
    open_orders: open broker orders (only ours are considered).
    Returns one dict per holding with action in place / replace / ok / skip.
    """
    ours, others = {}, {}
    for o in open_orders or []:
        (ours if is_ours(o) else others).setdefault(str(o.symbol).upper(), []).append(o)
    out = []
    for p in positions or []:
        sym = str(getattr(p, "symbol", "")).upper()
        qty = _f(getattr(p, "qty", None))
        entry = _f(getattr(p, "avg_entry_price", None))
        price = _f(getattr(p, "current_price", None))
        row = {"symbol": sym, "qty": qty, "entry": entry, "price": price,
               "existing": [str(o.id) for o in ours.get(sym, [])]}
        if sym in (exempt or set()):
            row.update(action="cancel" if row["existing"] else "skip",
                       reason="exempt pod (own exit rules)")
            out.append(row)
            continue
        if not qty or not entry or entry <= 0:
            row.update(action="skip", reason="no qty or entry price")
            out.append(row)
            continue
        long = qty > 0
        p_ = pct
        if sym in (backstop or set()):
            p_ = backstop_pct
            row["reason"] = f"First Eagle backstop {backstop_pct:.0%} (FE's own exits act first)"
        stop = round(entry * (1 - p_) if long else entry * (1 + p_), 2)
        # Shares another open order already holds (a code exit or a trim queued
        # for the open) cannot also back our stop: sizing the stop at the whole
        # position made "replace" cancel our stop and then fail "insufficient
        # qty", leaving the REST of the holding with no stop (2026-12-27,
        # open-bugs J5). Protect what is left; the stop grows back after the
        # other order fills or is cancelled.
        reserved = 0.0
        for o in others.get(sym, []):
            if ("sell" if long else "buy") in _side(o):
                oq = _f(getattr(o, "qty", None)) or 0.0
                reserved += max(oq - (_f(getattr(o, "filled_qty", None)) or 0.0), 0.0)
        target = abs(qty) - reserved
        row.update(side="sell" if long else "buy", stop_price=stop, abs_qty=target)
        if reserved:
            row["reserved_by_other_orders"] = reserved
        if target <= 0:
            row.update(action="cancel" if row["existing"] else "skip",
                       reason="another open order already holds every share (an exit is pending)")
            out.append(row)
            continue
        # A stop already through the market would fire at once: that is a sale
        # decision, not insurance. The code's own -7% exit owns that case.
        if price is not None and ((long and price <= stop) or (not long and price >= stop)):
            row.update(action="skip", reason=f"price {price} already past stop {stop}")
            out.append(row)
            continue
        cur = ours.get(sym, [])
        if (len(cur) == 1 and _f(getattr(cur[0], "qty", None)) == target
                and _f(getattr(cur[0], "stop_price", None)) == stop
                and row["side"] in _side(cur[0])):
            row.update(action="ok")
        else:
            row.update(action="replace" if cur else "place")
        out.append(row)
    held = {r["symbol"] for r in out}
    for sym, orders in ours.items():          # stop left on a stock we no longer hold
        if sym not in held:
            out.append({"symbol": sym, "action": "cancel", "existing": [str(o.id) for o in orders],
                        "reason": "no longer held"})
    return out


# symbol -> time our stop was last released in THIS process. A caller that
# frees the shares itself before building its order (alpaca_trader.submit_sell
# must, to size from qty_available) leaves nothing for order_ledger's own
# release to find, so order_ledger asks here whether the exit it is about to
# send needs a stop put back afterwards (open-bugs J6).
_RELEASED = {}
RELEASE_MEMORY_S = 300


def take_released(symbol: str, now: float = None) -> bool:
    """True once if our stop on `symbol` was released in this process within
    RELEASE_MEMORY_S; clears the mark."""
    import time
    at = _RELEASED.pop(str(symbol).upper(), None)
    return at is not None and ((now or time.time()) - at) <= RELEASE_MEMORY_S


def release(client, symbol: str) -> int:
    """Cancel our resting stops on `symbol` so another exit can use the shares.
    Never raises; returns how many were cancelled."""
    n = 0
    try:
        from alpaca.trading.requests import GetOrdersRequest
        from alpaca.trading.enums import QueryOrderStatus
        orders = client.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN,
                                                     symbols=[str(symbol).upper()]))
        for o in orders or []:
            if is_ours(o):
                client.cancel_order_by_id(o.id)
                n += 1
        if n:
            import time
            _RELEASED[str(symbol).upper()] = time.time()
            time.sleep(1)   # let the broker free the held shares before the sell lands
    except Exception as e:
        logger.warning(f"  [broker_stops] release({symbol}) failed: {e}")
    return n


def refresh(client, apply: bool = False, symbols=None) -> List[dict]:
    """symbols: only these holdings (and our stops on them); None = all.

    Orders are read BEFORE positions (2026-12-27, open-bugs J6). The other way
    round, an exit that filled between the two reads showed as a held position
    with no pending exit, and a stop sized to shares already sold is a GTC
    sell for shares we no longer own, i.e. a short if it ever triggers. In this
    order the race can only make the stop smaller, never larger than what is
    held; the next refresh corrects it."""
    enabled, pct = _cfg()
    from alpaca.trading.requests import GetOrdersRequest, StopOrderRequest
    from alpaca.trading.enums import QueryOrderStatus, OrderSide, TimeInForce
    orders = client.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN, limit=500))
    positions = client.get_all_positions()
    if symbols is not None:
        want = {str(x).upper() for x in symbols}
        positions = [p for p in positions or [] if str(getattr(p, "symbol", "")).upper() in want]
        orders = [o for o in orders or [] if str(getattr(o, "symbol", "")).upper() in want]
    rows = plan(positions, orders, pct, exempt=exempt_symbols(),
                backstop=fe_backstop_symbols(positions), backstop_pct=_fe_backstop_pct())
    if not (apply and enabled):
        return rows
    for r in rows:
        try:
            if r["action"] in ("replace", "cancel"):
                for oid in r["existing"]:
                    client.cancel_order_by_id(oid)
                if r["action"] == "replace" and r["existing"]:
                    import time
                    time.sleep(1)   # Alpaca cancels async; free the shares first (F15)
            if r["action"] in ("place", "replace"):
                client.submit_order(StopOrderRequest(
                    symbol=r["symbol"], qty=r["abs_qty"],
                    side=OrderSide.SELL if r["side"] == "sell" else OrderSide.BUY,
                    time_in_force=TimeInForce.GTC, stop_price=r["stop_price"]))
                r["done"] = True
        except Exception as e:
            r["error"] = str(e)
            logger.error(f"  [broker_stops] {r['symbol']} {r['action']} failed: {e}")
    return rows


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    import config  # noqa: F401  (installs the order_ledger choke point)
    from alpaca_trader import AlpacaTrader
    enabled, pct = _cfg()
    apply = "--apply" in argv
    if apply and not enabled:
        print("BROKER_STOPS_ENABLED is False in config.py: nothing sent.")
        apply = False
    rows = refresh(AlpacaTrader().client, apply=apply)
    print(f"broker_stops {'APPLY' if apply else 'DRY RUN'}  pct={pct:.0%}  holdings={len(rows)}")
    for r in rows:
        print(f"  {r['symbol']:6} {r['action']:8} qty={r.get('abs_qty', '')} "
              f"entry={r.get('entry')} now={r.get('price')} stop={r.get('stop_price', '')} "
              f"{r.get('reason', '')}{' ERROR ' + r['error'] if r.get('error') else ''}")
    return 1 if any(r.get("error") for r in rows) else 0


if __name__ == "__main__":
    sys.exit(main())
