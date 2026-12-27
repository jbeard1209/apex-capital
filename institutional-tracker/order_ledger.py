#!/usr/bin/env python3
# =============================================================================
# APEX CAPITAL — ORDER LEDGER (attribution chokepoint for every account order)
# =============================================================================
# Why this exists (2026-07-30):
#   A BUY of 163 XLE was submitted at 15:36:21 UTC and filled 4s later on the
#   firm's Alpaca account. No GCP VM cron job, no Mac cron job (the Mac crontab
#   is empty), and no Claude scheduled task accounted for it; no VM log file was
#   written in that minute. It was genuinely unattributed — and
#   foreign_order_detector reported "22 orders, 0 unexplained → OK".
#
#   The detector's bar was SYMBOL + CALENDAR DAY: an account order was
#   "explained" if any local record mentioned that ticker that day. The firm had
#   made an XLE decision earlier that day (a cover attempt that failed), so a
#   ghost XLE order was waved through. A detector built to catch a second brain
#   trading our account could be satisfied by our own unrelated paperwork.
#
# The fix: stop inferring attribution, and RECORD it at submission time.
#   Every order the firm places carries a signed `client_order_id`:
#       apex-<host>-<source-module>-<uuid12>
#   The stamp travels with the order THROUGH Alpaca, so any host can verify an
#   order is ours without needing the placing host's files. That matters here:
#   the regime hedge runs on the VM while this detector often runs on the Mac,
#   and the previous host-local check false-alarmed HIGH on our own hedge every
#   day until it was whitelisted by symbol (see foreign_order_detector header).
#   An order-id stamp is the same allowance without the blanket symbol hole.
#
# Why a monkey-patch and not 16 edits: `submit_order` is called from 16 sites
# across 10 modules (alpaca_trader x6, main.py x3, manager_agent, board_meeting,
# deputy_monitor, head_agent, fi_executor, canary_agent). Stamping only some of
# them would make the REST look foreign — turning a detector fix into a false-
# positive flood. So intercept at the layer every caller shares, exactly as
# mail_guard.py does for smtplib. config.py calls install() on import, so this
# is active in every process, including VM-only scripts that never run here.
#
# The stamp also answers "WHAT placed this order?" — the question that could not
# be answered on 2026-07-30 — because the source module is captured from the
# call stack and written into the id itself.
# =============================================================================

import json
import logging
import os
import re
import socket
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger("order_ledger")

DATA = Path(__file__).parent / "data"
LEDGER = DATA / "order_ledger.json"
# risk_gate.PAUSE_PATH, read here directly so the freeze survives risk_gate
# itself failing to import or run (see _frozen_fallback).
PAUSE_FILE = DATA / "buy_pause.json"

# Orders submitted at/after this instant MUST carry an apex stamp or they are
# foreign. Set to the moment this shipped to BOTH hosts. Orders older than it
# predate stamping and fall back to the legacy symbol+day heuristic, so the
# cutover cannot retroactively brand weeks of legitimate history as ghosts.
# Firm-wide constant on purpose: a per-host "activated_at" would drift and flag
# whichever host deployed second.
STRICT_FROM = "2026-07-30T16:30:00+00:00"

MAX_LEDGER_ENTRIES = 5000

# H1 (trade trace, 2026-12-26): who proposed each order was kept only in logs
# pruned after ~6 days, a 50-run manager file and this capped ledger, so 70 of
# 587 positions can never be traced. HISTORY is append-only, one JSON line per
# order (~300 bytes; ~1,100 orders in 9 months), and is never trimmed.
HISTORY = DATA / "order_history.jsonl"
_PROPOSER: ContextVar = ContextVar("apex_order_proposer", default="")


@contextmanager
def proposed_by(agent):
    """Name the agent that proposed the orders placed inside this block."""
    tok = _PROPOSER.set(str(agent or ""))
    try:
        yield
    finally:
        _PROPOSER.reset(tok)
_PREFIX = "apex"
_INSTALLED = False


class SingleWriterBlocked(RuntimeError):
    """This host is not permitted to open exposure on the shared account.

    Raised, not returned as None, on purpose: a caller that treats a blocked
    order as a successful one would record a position the broker never opened,
    and the local ledger would drift from the account. Loud beats silent —
    that is the whole bug class this repo keeps re-learning."""

try:
    from risk_gate import RiskLimitBlocked
except Exception:                                    # pragma: no cover
    class RiskLimitBlocked(RuntimeError):
        """Fallback so the `except` clause in the hook can never NameError.

        Defined defensively on purpose: config.py swallows import errors, so a
        module that fails to import here would otherwise disable its own guard
        while the logs still read as if it were installed."""


# Modules that merely relay a submission; skip them when attributing a source so
# the stamp names the agent that DECIDED, not the plumbing it went through.
_RELAY_MODULES = {"order_ledger", "alpaca_trader"}


def _clean(s: str, limit: int) -> str:
    """Sanitize to [a-z0-9] so the 4-field stamp stays split('-')-parseable."""
    return (re.sub(r"[^a-z0-9]", "", str(s).lower()) or "unknown")[:limit]


HOST_ID_FILE = DATA / ".host_id"


def _host_tag() -> str:
    """This host's STABLE identity. Assigned once, then never changes.

    It used to be `_clean(socket.gethostname()...)`, read fresh on every call.
    That is not an identity, it is a network condition. This laptop stamped
    orders as `mac` and, on 2026-07-31, as `macbookair17` — its own local ledger
    (a file no other machine can write) contains both, which is how we know they
    are one machine. macOS had renamed it `Mac.lan` -> `MacBook-Air-173.local`
    on a different network, and mDNS appends a collision suffix, so the name
    changes without anything about the machine changing.

    That broke attribution in both directions, and the second one is the one
    that matters:
      - one machine reads as several  -> a false "extra host" alarm, and it did
        fire: the single-writer detector counted 3 hosts where there are 2;
      - several machines read as one  -> `MacBook-Air-173` and `MacBook-Air-179`
        both truncate to `macbookair17` at the 12-char limit, so a genuinely
        foreign machine can inherit this one's identity and disappear into it.
        A detector that silently merges hosts is worse than no detector.

    So the tag is now persisted in `data/.host_id` (host-local, never synced,
    never committed) and seeded once from whatever the machine is called at
    first run. `APEX_HOST_ID` overrides it, which is also how a test or a
    freshly-imaged host pins its identity deliberately.
    """
    override = os.getenv("APEX_HOST_ID", "").strip()
    if override:
        return _clean(override, 12)
    try:
        if HOST_ID_FILE.exists():
            saved = _clean(HOST_ID_FILE.read_text().strip(), 12)
            if saved and saved != "unknown":
                return saved
    except Exception:
        pass

    tag = _clean(socket.gethostname().split(".")[0], 12)
    try:
        DATA.mkdir(exist_ok=True)
        HOST_ID_FILE.write_text(tag)
        logger.info(f"  [order_ledger] host identity assigned: {tag} "
                    f"(persisted to {HOST_ID_FILE.name}; hostname changes will "
                    f"no longer change it)")
    except Exception as e:
        # An unwritable data dir must not stop trading, but it does mean the
        # identity is only as stable as the hostname again — say so out loud
        # rather than letting it look assigned.
        logger.warning(f"  [order_ledger] could not persist host id: {e} — "
                       f"falling back to the live hostname, which can change")
    return tag


def _caller_module() -> str:
    """Nearest frame outside this module, alpaca's SDK, and pure relays."""
    import inspect
    fallback = ""
    try:
        for fr in inspect.stack()[1:]:
            mod = Path(fr.filename).stem
            if "site-packages" in fr.filename or mod == "order_ledger":
                continue
            if mod in _RELAY_MODULES:
                fallback = fallback or mod   # remember, but keep looking for the decider
                continue
            return _clean(mod, 24)
    except Exception:
        pass
    return _clean(fallback or "unknown", 24)


def make_stamp(source: str = "") -> str:
    """apex-<host>-<source>-<uuid12>. Unique per order (Alpaca requires it)."""
    src = _clean(source, 24) if source else _caller_module()
    return f"{_PREFIX}-{_host_tag()}-{src}-{uuid.uuid4().hex[:12]}"


def parse_stamp(client_order_id):
    """Return {host, source, nonce} for an apex-signed id, else None.

    NB: no `dict | None` annotation — the Mac runs Python 3.9 and that syntax is
    3.10+. Writing it here crashed this module on import, and config.py's
    try/except would have swallowed the crash and left stamping silently OFF.
    Exactly the international_analyst.py failure, reproduced same-day."""
    if not client_order_id:
        return None
    parts = str(client_order_id).split("-")
    if len(parts) != 4 or parts[0] != _PREFIX:
        return None
    host, source, nonce = parts[1], parts[2], parts[3]
    # Every field must be non-empty. "apex--x-abc" used to parse as a valid stamp
    # with host="", which the detector would then report as ATTRIBUTED to nobody —
    # a clean bill of health naming no placer. The whole point of the stamp is to
    # answer "which host, which module"; a stamp that cannot answer is not a stamp.
    if not (host and source and nonce):
        return None
    return {"host": host, "source": source, "nonce": nonce}


def is_apex_order(client_order_id) -> bool:
    return parse_stamp(client_order_id) is not None


def _load_ledger() -> list:
    try:
        return json.loads(LEDGER.read_text()) if LEDGER.exists() else []
    except Exception:
        return []


def _declared_team() -> str:
    try:
        import pod_ledger
        return pod_ledger.current_attribution() or pod_ledger.UNATTRIBUTED
    except Exception:
        return "unattributed"


def _team_for(symbol, is_exit: bool) -> tuple:
    """(team, basis) for an order record.

    declared      the code said which team chose the order (pod_ledger.attributing)
    owner         an exit nobody declared: the team that claimed the shares
                  when it bought them (pod_ledger.owner_of; adoptions skipped)
    traced / traced_mixed  no claim: the 12-26 trade trace's opening team
                  (pod_ledger.traced_owner)
    owner_unknown an exit of shares no team is on record as owning
    undeclared    an entry nobody declared: a finding, kept visible

    Open-bugs H17, 2026-12-27: every VM order record since Dec 23 (15 broker
    stops, the ANET sale) was "unattributed", because exits are placed by
    whichever program saw the price, outside any `attributing` block.
    """
    declared = _declared_team()
    if declared and declared != "unattributed":
        return declared, "declared"
    if not is_exit:
        return "unattributed", "undeclared"
    try:
        import pod_ledger
        owner = pod_ledger.owner_of(symbol)
        if owner:
            return owner, "owner"
        # No team claimed these shares when buying (or the claim was only an
        # adoption): the 12-26 trade trace names who opened them.
        traced, basis = pod_ledger.traced_owner(symbol)
        if traced:
            return traced, basis
    except Exception:
        pass
    return "unattributed", "owner_unknown"


def record(order_id, client_order_id, symbol, side, qty, source="", is_exit=False):
    """Append one placed order. Never raises — a ledger failure must not stop a
    trade, and a missing entry still gets caught by the stamp check."""
    try:
        team, team_basis = _team_for(symbol, is_exit)
        led = _load_ledger()
        led.append({
            "order_id": str(order_id),
            "client_order_id": str(client_order_id),
            "symbol": str(symbol).upper(),
            "side": str(side),
            "qty": str(qty),
            "source": source or (parse_stamp(client_order_id) or {}).get("source", ""),
            # The team that CHOSE the order (pod_ledger.attributing), not the
            # program that placed it. 81% of trades had no team on 2026-12-23.
            # An exit nobody declared carries the team that owns the shares
            # (H17); "team_basis" says which of the two it is.
            "team": team,
            "team_basis": team_basis,
            "agent": _PROPOSER.get(),
            "host": _host_tag(),
            "ts": datetime.now(timezone.utc).isoformat(),
        })
        DATA.mkdir(exist_ok=True)
        LEDGER.write_text(json.dumps(led[-MAX_LEDGER_ENTRIES:], indent=2))
    except Exception as e:
        logger.warning(f"  [order_ledger] could not record order: {e}")
        return
    try:
        with open(HISTORY, "a") as f:
            f.write(json.dumps(led[-1], sort_keys=True) + "\n")
    except Exception as e:
        logger.warning(f"  [order_ledger] could not append order history: {e}")


def known_order_ids() -> set:
    """Broker + client order ids this host has placed."""
    ids = set()
    for e in _load_ledger():
        for k in ("order_id", "client_order_id"):
            v = e.get(k)
            if v:
                ids.add(str(v))
    return ids


def _frozen_fallback(client, req) -> None:
    """Used only when risk_gate raised or could not be imported. If a pause
    or freeze is in force, refuse new exposure; otherwise do nothing.

    2026-12-23: the Chairman freeze ("nothing but the first eagle team should
    run") was enforced by risk_gate.check, and this module let the order
    through whenever that check crashed. Reads the pause file with plain json
    (no risk_gate import). An unreadable file counts as in force, the same
    reading risk_gate.pause_state uses. A sell passes only when the broker
    confirms at least that many shares are held, or when the broker cannot be
    read at all (an exit matters more than a rare short open)."""
    try:
        if not PAUSE_FILE.exists():
            return
        try:
            rec = json.loads(PAUSE_FILE.read_text())
            if not rec.get("active"):
                return
            exp = datetime.fromisoformat(str(rec.get("expires_at")))
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) >= exp:
                return
        except Exception:
            rec = {"reason": "pause file unreadable"}
    except Exception:
        return
    sym = str(getattr(req, "symbol", "")).upper()
    side = str(getattr(req, "side", "")).lower()
    why = (f"BLOCK_BOARD_PAUSE: risk gate unavailable and a pause/freeze is in "
           f"force ({str(rec.get('reason', ''))[:80]})")
    # A BUY that covers a short we hold is an exit too (the INTC short's
    # -7% stop and its resting broker buy-stop): before 2026-12-27 every buy
    # was refused here, so with the gate down under a freeze the short could
    # not be closed (open-bugs J9). Unlike a sell, an unreadable broker does
    # not let a buy through: it could be a new long.
    is_sell = "sell" in side
    if is_sell or "buy" in side:
        try:
            held = {str(p.symbol).upper(): float(p.qty)
                    for p in client.get_all_positions()}
        except Exception:
            held = None
        if held is None:
            if is_sell:
                return                   # cannot tell: let the exit through
        else:
            try:
                qty = float(getattr(req, "qty", 0) or 0)
            except (TypeError, ValueError):
                qty = 0.0
            if is_sell and held.get(sym, 0.0) >= qty > 0:
                return
            if not is_sell and -held.get(sym, 0.0) >= qty > 0:
                return
    logger.warning(f"  [order_ledger] BLOCKED {side} {sym}: {why}")
    raise RiskLimitBlocked(why)


def _position_cap_gate(req, snap) -> None:
    """Refuse an entry that would take one name past its type's cap (stocks
    7%, ETFs 10%, SH 8%; risk_gate.position_cap_for). Raises RiskLimitBlocked
    with a BLOCK_ verdict, which manager_agent reports as blocked_by_design.

    Shadow from 2026-12-19 to 12-23: the log and a replay of every paper buy
    since March showed what it would stop (the Nov 20-23 SH burst to 80% of
    equity, the May 6 repeat-basket burst). config.POSITION_CAP_ENFORCE=False
    puts it back to logging only."""
    import risk_gate
    sym, side, qty = (getattr(req, "symbol", ""), getattr(req, "side", ""),
                      getattr(req, "qty", 0))
    pct = risk_gate.position_pct_check(sym, side, qty,
                                       getattr(req, "limit_price", None), snap)
    if not pct:
        return
    try:
        import config
        enforce = bool(getattr(config, "POSITION_CAP_ENFORCE", True))
    except Exception:
        enforce = True
    if not enforce:
        risk_gate.log(sym, side, qty, "SHADOW_BLOCK_POSITION_PCT",
                      pct["reason"] + " (shadow: logged, not blocked)", True)
        return
    risk_gate.log(sym, side, qty, "BLOCK_POSITION_PCT", pct["reason"], False)
    logger.warning(f"  [risk_gate] BLOCKED {side} {qty} {sym}: {pct['reason']}")
    raise RiskLimitBlocked(f"BLOCK_POSITION_PCT: {pct['reason']}")


# Who may sell a First Eagle holding while it follows only FE's own exits:
# FE's own exit step and the resting broker backstop (FE's 30% stop).
_FE_EXIT_SOURCES = frozenset({"feexecutor", "brokerstops"})


def _fe_own_exit_guard(req, src, verdict, snap) -> None:
    """Refuse a SELL of a First Eagle holding from anything but FE's own exits.

    Jack, 2026-12-26 19:12Z: FE holdings use only FE's own 25% stop and thesis
    breaks. fe_holdings carried that rule to main.py's stops, canary,
    reconciliation and review_agent, but five sell paths never asked it
    (open-bugs I11, 2026-12-27): board_meeting CLOSE/TRIM (daily cron and
    main.py Step 12), deputy_monitor's 7% stop and 7% drift trim (a 10% FE name
    trimmed to 7% the day it is bought), deputy_agents and manager_agent. Every
    order passes here, so a sell path added later cannot forget it either.

    Only while fe_holdings says the exemption holds (switch on, FE bought every
    share, ledger says pod_fe, FE's exits checked in recently). When FE's exits
    are not running that set is empty and every stop applies again, so this
    can never leave FE's shares with no live stop. Buys, covers and an
    unreadable broker pass untouched."""
    if verdict != "ALLOW_EXIT" or "sell" not in str(getattr(req, "side", "")).lower():
        return
    if src in _FE_EXIT_SOURCES:
        return
    sym = str(getattr(req, "symbol", "")).upper()
    held = {str(k).upper(): float((v or {}).get("qty") or 0)
            for k, v in ((snap or {}).get("positions") or {}).items()}
    if held.get(sym, 0) <= 0:
        return
    try:
        import fe_holdings
        own = fe_holdings.own_exits_symbols(held)
    except Exception:
        return
    if sym in own:
        raise RiskLimitBlocked(
            f"BLOCK_FE_OWN_EXITS: {sym} is a First Eagle holding; only First Eagle's own "
            f"exits (25% stop, thesis breaks) sell it, not {src or 'unknown'}")


def _reprotect(client, symbol) -> None:
    """Put back a broker stop on what is left of `symbol` after an exit freed
    ours (broker_stops.refresh for that one symbol). Never raises."""
    try:
        import broker_stops
        broker_stops.refresh(client, apply=True, symbols=[symbol])
    except Exception as e:
        logger.warning(f"  [order_ledger] broker stop re-protect for {symbol} failed: {e}")


def install():
    """Patch TradingClient.submit_order so EVERY caller is stamped + recorded."""
    global _INSTALLED
    if _INSTALLED:
        return
    try:
        from alpaca.trading.client import TradingClient
    except Exception as e:                      # SDK absent (CI, some VM scripts)
        logger.debug(f"  [order_ledger] alpaca SDK unavailable: {e}")
        return

    original = TradingClient.submit_order

    def _submit_order(self, order_data=None, *args, **kwargs):
        req = order_data if order_data is not None else kwargs.get("order_data")
        src = _caller_module()
        stamp = None
        _rg_verdict = None        # the gate's verdict, for the record's team (H17)

        # Single-writer guard. This is the only point every order in the firm
        # passes through, so it is the only place the check cannot be forgotten
        # by a new caller. In shadow mode (the default) it allows everything and
        # only records — see single_writer.py for why enforcement is a Chairman
        # decision and why it is asymmetric between entries and exits.
        try:
            import single_writer
            allowed, verdict, reason = single_writer.check(
                symbol=getattr(req, "symbol", ""),
                side=getattr(req, "side", ""),
                qty=getattr(req, "qty", 0),
            )
            if verdict != "ALLOW_SHADOW":
                single_writer.log(getattr(req, "symbol", ""),
                                  getattr(req, "side", ""),
                                  getattr(req, "qty", 0),
                                  verdict, reason, allowed)
            if not allowed:
                logger.error(f"  [single_writer] BLOCKED {getattr(req, 'side', '')} "
                             f"{getattr(req, 'qty', '')} {getattr(req, 'symbol', '')}: {reason}")
                raise SingleWriterBlocked(reason)
        except SingleWriterBlocked:
            raise
        except Exception as e:
            # The guard must never be the reason an order fails to reach the
            # broker. A guard that can take the firm offline is a bigger outage
            # than the one it prevents.
            logger.warning(f"  [order_ledger] single-writer guard unavailable: {e}")

        # Pre-trade risk limits. Here for the same reason the stamp is here: the
        # cash floor and position cap lived in AlpacaTrader.submit_buy, which is
        # one of sixteen paths to this line. head_agent, both hedge buys, the
        # short opener and the FI executor all reached the broker without ever
        # consulting them — which is what "a buy bypassed the cash floor
        # guardrail" actually meant. See risk_gate.py.
        _rg_entry, _rg_cost, _rg_claim = False, 0.0, False
        _released = 0
        try:
            import risk_gate
            _snap = risk_gate.snapshot()
            allowed, verdict, reason = risk_gate.check(
                symbol=getattr(req, "symbol", ""),
                side=getattr(req, "side", ""),
                qty=getattr(req, "qty", 0),
                price=getattr(req, "limit_price", None),
                snap=_snap,
            )
            _rg_verdict = verdict
            if verdict != "ALLOW_WITHIN_LIMITS":
                risk_gate.log(getattr(req, "symbol", ""), getattr(req, "side", ""),
                              getattr(req, "qty", 0), verdict, reason, allowed)
            if not allowed:
                # WARNING, not ERROR: a designed refusal is the guardrail
                # working. At ERROR it became CIT's "dominant error class" and
                # fed an unclosable HIGH-issue loop (2026-11-19).
                logger.warning(f"  [risk_gate] BLOCKED {getattr(req, 'side', '')} "
                             f"{getattr(req, 'qty', '')} {getattr(req, 'symbol', '')}: {reason}")
                # The verdict leads, not just the prose. Callers only ever see
                # `str(e)`, and a caller that cannot tell a designed refusal
                # from a broker outage reports both as an execution failure —
                # which is what risk_manager_agent's evaluation did. The
                # verdict names the rule that fired (BLOCK_CASH_FLOOR, …), so
                # one prefix classifies the whole family.
                raise RiskLimitBlocked(f"{verdict}: {reason}")
            # Before the broker-stop release below: a refused sell must not
            # first strip the holding of its resting stop.
            try:
                _fe_own_exit_guard(req, src, verdict, _snap)
            except RiskLimitBlocked as _fe_blk:
                risk_gate.log(getattr(req, "symbol", ""), getattr(req, "side", ""),
                              getattr(req, "qty", 0), "BLOCK_FE_OWN_EXITS", str(_fe_blk), False)
                logger.warning(f"  [order_ledger] {_fe_blk}")
                raise
            if verdict == "ALLOW_EXIT" and src != _clean("broker_stops", 24):
                # A resting broker stop (broker_stops.py) reserves the shares,
                # so this exit would be rejected "insufficient qty available".
                # Free them first; broker_stops.refresh() re-places a stop for
                # whatever is still held afterwards. Never blocks the exit.
                try:
                    import broker_stops
                    _released = broker_stops.release(self, getattr(req, "symbol", "")) or 0
                    _released = broker_stops.take_released(getattr(req, "symbol", "")) or _released
                except Exception as _bse:
                    logger.warning(f"  [order_ledger] broker stop release failed: {_bse}")
            if allowed and verdict not in ("ALLOW_EXIT", "ALLOW_UNVERIFIED"):
                # Single-name cap by type, ENFORCED (Jack, 2026-12-23). Was
                # shadow-only from 2026-12-19; see _position_cap_gate.
                _position_cap_gate(req, _snap)
            # A BUY the gate let through UNVERIFIED (broker unreadable) is
            # still a buy, and still needs an owner. Before 2026-12-26 only a
            # verified entry was claimed, so a First Eagle buy placed while
            # the account read failed would land with no pod: fe_holdings
            # then can't see it as FE's and the account-wide 7% stop sells a
            # position bought on a 25% stop. (FE practice run, 2026-12-26.)
            _rg_claim = (verdict == "ALLOW_UNVERIFIED"
                         and "buy" in str(getattr(req, "side", "")).lower())
            if verdict not in ("ALLOW_EXIT", "ALLOW_UNVERIFIED"):
                # An entry: it takes a slot. Only a BUY also takes cash — a
                # short open raises it, so reserving its notional would tighten
                # the floor against an order that loosens it.
                _rg_entry = True
                if "buy" in str(getattr(req, "side", "")).lower():
                    _rg_cost = risk_gate._order_cost(
                        getattr(req, "symbol", ""), getattr(req, "qty", 0),
                        getattr(req, "limit_price", None), _snap) or 0.0
        except RiskLimitBlocked:
            raise
        except Exception as e:
            logger.warning(f"  [order_ledger] risk gate unavailable: {e}")
            # Fail open in general (a crashed gate must not take the firm
            # offline), but never through a Chairman freeze.
            _frozen_fallback(self, req)
        try:
            existing = getattr(req, "client_order_id", None)
            if req is not None and not existing:
                stamp = make_stamp(src)
                req.client_order_id = stamp
            else:
                stamp = existing
        except Exception:
            # Some request objects reject attribute writes; the order must still
            # go through. It stays attributable via the local ledger below.
            stamp = None

        try:
            order = original(self, order_data, *args, **kwargs) if order_data is not None \
                else original(self, *args, **kwargs)
        except Exception:
            # The exit was refused (or timed out) AFTER our broker stop was
            # cancelled for it: without this the holding sat with no stop at
            # all until the next scheduled refresh, hours away for a canary,
            # Manager or board exit (2026-12-27, open-bugs J6).
            if _released:
                _reprotect(self, getattr(req, "symbol", ""))
            raise
        if _released:
            # A partial exit (a trim) leaves shares behind that no longer have
            # a stop; a full exit leaves nothing and this places nothing.
            _reprotect(self, getattr(req, "symbol", ""))

        # Reserve the slot and the cash NOW, not when the fill appears. A market
        # order is not a position until it fills, so without this the next order
        # in the same run sizes against capital this one already spent — which
        # is how a cap of 20 comes to hold 21.
        if _rg_entry:
            try:
                import risk_gate
                risk_gate.reserve(getattr(req, "symbol", ""), _rg_cost)
            except Exception:
                pass

        # Attribute the symbol to a pod HERE, at the choke point, for the same
        # reason the risk limits moved here (see risk_gate.py). `pod_ledger`
        # only learned about a position when someone remembered to call
        # `record_trade`, and two modules did while fifteen reached the broker
        # — so on 2026-08-19 the pod books and the account intersected on
        # exactly one symbol out of 33. A caller cannot forget an attribution it
        # never had to know about. Undeclared callers land in `unattributed`
        # with their module recorded, which is a finding you can see rather than
        # an absence you cannot. (2026-08-19)
        if _rg_entry or _rg_claim:
            try:
                import pod_ledger
                pod_ledger.claim(getattr(order, "symbol", getattr(req, "symbol", "")),
                                 source=src)
            except Exception:
                pass

        # Liveness (audit M01): a heartbeat per order that went through the
        # gate wrapper. If orders stop reaching the broker for a trading day the
        # watcher says so; without this a dead gate and an idle book look alike.
        try:
            import liveness
            liveness.beat("order_gate", 1, 1)
        except Exception:
            pass

        try:
            record(getattr(order, "id", ""),
                   stamp or getattr(order, "client_order_id", ""),
                   getattr(order, "symbol", getattr(req, "symbol", "")),
                   getattr(order, "side", getattr(req, "side", "")),
                   getattr(order, "qty", getattr(req, "qty", "")),
                   source=src,
                   # An exit: the gate said it reduces a position, or (gate
                   # unreadable) it is a sale. A short opened with the gate
                   # down finds no owner and stays "unattributed".
                   is_exit=(_rg_verdict == "ALLOW_EXIT"
                            or (_rg_verdict in (None, "ALLOW_UNVERIFIED")
                                and "sell" in str(getattr(req, "side", "")).lower())))
        except Exception:
            pass
        return order

    TradingClient.submit_order = _submit_order
    _INSTALLED = True
    logger.info("  [order_ledger] installed — every order is stamped and recorded")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    led = _load_ledger()
    print(f"ledger entries: {len(led)}  (strict from {STRICT_FROM})")
    for e in led[-15:]:
        print(f"  {e['ts'][:19]}  {e['symbol']:6} {e['side']:24} "
              f"qty={e['qty']:>6}  src={e['source']}  host={e['host']}")
