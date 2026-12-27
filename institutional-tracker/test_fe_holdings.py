#!/usr/bin/env python3
"""First Eagle holdings follow only First Eagle's own exits, and only when
every condition holds (fe_holdings.py, 2026-12-26). Anything missing or unclear
keeps the firm's normal stops. Also: FE's 10% single-name cap applies to FE's
own orders only."""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fe_holdings as H  # noqa: E402

NOW = datetime(2026, 12, 26, 15, 0, tzinfo=timezone.utc)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.urgent = []
        p = mock.patch.object(H, "send_urgent", lambda subj, body: self.urgent.append(subj))
        p.start()
        self.addCleanup(p.stop)
        for k, v in {"ORDERS": self.tmp / "o.json", "HEARTBEAT": self.tmp / "hb.json",
                     "STALE_ALERT": self.tmp / "stale.json"}.items():
            p = mock.patch.object(H, k, v)
            p.start()
            self.addCleanup(p.stop)
        self.cfg(True)
        self.attrib = {"KO": "pod_fe"}
        p = mock.patch.object(H, "_explicit_pod", lambda s: self.attrib.get(s))
        p.start()
        self.addCleanup(p.stop)
        H.ORDERS.write_text(json.dumps([{"ticker": "KO", "filled_qty": 80,
                                         "client_order_id": "c1"}]))
        H.write_heartbeat(1, now=NOW - timedelta(hours=2))

    def cfg(self, enabled, hours=26):
        p = mock.patch.object(H, "_cfg", lambda: (enabled, hours))
        p.start()
        self.addCleanup(p.stop)

    def own(self, held=None):
        return H.own_exits_symbols({"KO": 80} if held is None else held, now=NOW)


class TestExemptOnlyWhenEverythingAgrees(Base):
    def test_all_conditions_met(self):
        self.assertEqual(self.own(), {"KO"})

    def test_off_by_default_switch(self):
        self.cfg(False)
        self.assertEqual(self.own(), set())

    def test_stale_heartbeat_means_normal_stops(self):
        # If FE's own exits job stops running, nothing must replace the
        # generic stops for its names.
        H.write_heartbeat(1, now=NOW - timedelta(hours=80))  # NOW is Sat after Christmas: 30 h is not stale
        self.assertEqual(self.own(), set())
        H.HEARTBEAT.unlink()
        self.assertEqual(self.own(), set())

    def test_stale_exits_while_holding_emails_jack_once_per_6h(self):
        # Fallback + alarm (2026-12-27): FE's shares go back to the firm-wide
        # stops AND Jack hears at once that FE's own exits are not running.
        H.write_heartbeat(1, now=NOW - timedelta(hours=80))  # NOW is Sat after Christmas: 30 h is not stale
        self.assertEqual(self.own(), set())
        self.assertEqual(len(self.urgent), 1)
        self.assertIn("stop-loss breach", self.urgent[0].lower())
        self.own()                                       # same hour: no repeat
        self.assertEqual(len(self.urgent), 1)
        H.own_exits_symbols({"KO": 80}, now=NOW + timedelta(hours=7))
        self.assertEqual(len(self.urgent), 2)

    def test_no_alert_when_fe_holds_nothing_or_switch_off(self):
        H.write_heartbeat(1, now=NOW - timedelta(hours=80))  # NOW is Sat after Christmas: 30 h is not stale
        self.assertEqual(self.own({"PG": 10}), set())    # FE's KO not held
        self.cfg(False)
        self.own()
        self.assertEqual(self.urgent, [])

    def test_fresh_heartbeat_no_alert(self):
        self.own()
        self.assertEqual(self.urgent, [])

    # ── weekends and market holidays (2026-12-27) ──────────────────────────
    # The 26 h window was wall-clock. With exits running on trading days only,
    # Friday's check is 64 h old by Monday's open, so every Monday (and after
    # every holiday) FE's names fell back to the 7% stop / 60-day rule and Jack
    # got an urgent email, before Monday's exits run. Days the market is shut
    # now extend the window by 24 h each; a missed TRADING day still trips it.
    def _fresh(self, hb, now):
        H.write_heartbeat(1, now=hb)
        return H.heartbeat_fresh(now)

    def test_friday_close_to_monday_open_is_fresh(self):
        self.assertTrue(self._fresh(datetime(2027, 1, 8, 21, 5, tzinfo=timezone.utc),
                                    datetime(2027, 1, 11, 13, 40, tzinfo=timezone.utc)))

    def test_holiday_weekend_is_fresh(self):
        # Mon 2027-01-18 is Martin Luther King Jr. Day (NYSE closed).
        self.assertTrue(self._fresh(datetime(2027, 1, 15, 21, 5, tzinfo=timezone.utc),
                                    datetime(2027, 1, 19, 13, 40, tzinfo=timezone.utc)))
        # Fri 2026-12-25 Christmas, then the weekend.
        self.assertTrue(self._fresh(datetime(2026, 12, 24, 21, 5, tzinfo=timezone.utc),
                                    datetime(2026, 12, 28, 13, 40, tzinfo=timezone.utc)))

    def test_a_missed_trading_day_is_still_stale(self):
        # Friday's run, then no run on Monday (a trading day): stale on Tuesday.
        self.assertFalse(self._fresh(datetime(2027, 1, 8, 21, 5, tzinfo=timezone.utc),
                                     datetime(2027, 1, 12, 13, 40, tzinfo=timezone.utc)))
        # Midweek, 27 h: stale as before.
        self.assertFalse(self._fresh(datetime(2027, 1, 12, 13, 0, tzinfo=timezone.utc),
                                     datetime(2027, 1, 13, 16, 0, tzinfo=timezone.utc)))

    def test_holiday_list_covers_the_next_years(self):
        for y in (2026, 2027, 2028):
            self.assertTrue(any(d.year == y for d in H.NYSE_HOLIDAYS), y)

    def test_heartbeat_from_the_future_is_not_trusted(self):
        H.write_heartbeat(1, now=NOW + timedelta(hours=3))
        self.assertEqual(self.own(), set())

    def test_attribution_missing_or_other_pod(self):
        self.attrib = {}
        self.assertEqual(self.own(), set())
        self.attrib = {"KO": "pod1_rd"}
        self.assertEqual(self.own(), set())
        self.attrib = {"KO": "unattributed"}
        self.assertEqual(self.own(), set())

    def test_no_fe_order_record(self):
        H.ORDERS.write_text("[]")
        self.assertEqual(self.own(), set())

    def test_exited_or_unfilled_order(self):
        H.ORDERS.write_text(json.dumps([{"ticker": "KO", "filled_qty": 80, "exited": "x"}]))
        self.assertEqual(self.own(), set())
        H.ORDERS.write_text(json.dumps([{"ticker": "KO", "filled_qty": 0}]))
        self.assertEqual(self.own(), set())

    def test_account_holds_more_than_fe_bought(self):
        # Another team's shares in the same name keep the normal stops.
        self.assertEqual(self.own({"KO": 120}), set())

    def test_no_position_data_means_no_exemption(self):
        self.assertEqual(H.own_exits_symbols(None, now=NOW), set())

    def test_corrupt_files_fail_to_normal_stops(self):
        H.ORDERS.write_text("{not json")
        self.assertEqual(self.own(), set())


class TestUnreadableLedger(Base):
    def test_unreadable_pod_ledger_means_no_exemption(self):
        import pod_ledger
        mock.patch.stopall()   # drop Base's _explicit_pod stub
        self.cfg(True)
        with mock.patch.object(pod_ledger, "_load", side_effect=RuntimeError("corrupt")):
            self.assertEqual(self.own(), set())


class TestEveryExitPathAsksTheSameRule(unittest.TestCase):
    """Source check: each generic exit path consults fe_holdings, so none of
    them can sell an FE name the others leave alone."""

    def test_callers(self):
        import inspect
        import alpaca_trader
        import canary_agent
        import review_agent
        for fn in (alpaca_trader.AlpacaTrader.enforce_risk_rules,
                   canary_agent._enforce_canary_exits, review_agent.analyze_position):
            self.assertIn("fe_holdings", inspect.getsource(fn), fn.__qualname__)
        src = Path(__file__).with_name("main.py").read_text()
        i = src.index("STALE EXIT ENFORCED")
        self.assertIn("own_exits_symbols", src[i - 3000:i])


class TestAlertsUseFEsOwnNumbers(Base):
    def test_limits_for(self):
        self.assertEqual(H.limits_for("KO", {"KO"}), (0.25, 0.10))
        self.assertEqual(H.limits_for("XYZ", {"KO"}), (None, None))


class TestExecutorWritesTheHeartbeat(unittest.TestCase):
    def test_exits_run_writes_heartbeat_even_with_nothing_held(self):
        import fe_executor as X
        tmp = Path(tempfile.mkdtemp())
        with mock.patch.object(X, "ORDERS", tmp / "o.json"), \
                mock.patch.object(H, "HEARTBEAT", tmp / "hb.json"):
            X.exits(client=None, live=False)
            self.assertTrue(H.heartbeat_fresh())


class TestCallersSkipOnlyExemptNames(unittest.TestCase):
    """enforce_risk_rules must still stop out everything not exempt."""

    def _trader(self, rows):
        import pandas as pd
        import alpaca_trader as A
        t = A.AlpacaTrader.__new__(A.AlpacaTrader)
        t.get_positions = lambda: pd.DataFrame(rows)
        t.sold = []
        t.submit_sell = lambda tk, reason="": t.sold.append((tk, reason)) or {"ticker": tk}
        return t

    def test_fe_name_skipped_other_name_still_stopped(self):
        import fe_holdings
        rows = [{"ticker": "KO", "qty": 80.0, "unrealized_pct": -12.0},
                {"ticker": "XYZ", "qty": 10.0, "unrealized_pct": -12.0}]
        t = self._trader(rows)
        with mock.patch.object(fe_holdings, "own_exits_symbols", lambda held, now=None: {"KO"}):
            t.enforce_risk_rules({})
        self.assertEqual([s[0] for s in t.sold], ["XYZ"])

    def test_exemption_check_crash_means_everyone_stopped(self):
        import fe_holdings
        rows = [{"ticker": "KO", "qty": 80.0, "unrealized_pct": -12.0}]
        t = self._trader(rows)

        def boom(*a, **k):
            raise RuntimeError("x")
        with mock.patch.object(fe_holdings, "own_exits_symbols", boom):
            t.enforce_risk_rules({})
        self.assertEqual([s[0] for s in t.sold], ["KO"])


class TestFECapIsFEOnly(unittest.TestCase):
    SNAP = {"portfolio_value": 100_000.0, "cash": 100_000.0, "positions": {}}

    def test_fe_order_gets_ten_percent(self):
        import pod_ledger
        import risk_gate
        with pod_ledger.attributing("pod_fe"):
            self.assertAlmostEqual(risk_gate.position_cap_for("KO"), 0.10)
            self.assertIsNone(risk_gate.position_pct_check("KO", "buy", 95, 100.0, self.SNAP))
            self.assertIsNotNone(risk_gate.position_pct_check("KO", "buy", 105, 100.0, self.SNAP))

    def test_every_other_team_keeps_seven(self):
        import pod_ledger
        import risk_gate
        self.assertAlmostEqual(risk_gate.position_cap_for("KO"), 0.07)
        with pod_ledger.attributing("pod1_rd"):
            self.assertAlmostEqual(risk_gate.position_cap_for("KO"), 0.07)
            self.assertIsNotNone(risk_gate.position_pct_check("KO", "buy", 95, 100.0, self.SNAP))


class TestUnverifiedBuyStillGetsAnOwner(unittest.TestCase):
    """FE practice run, 2026-12-26: with the broker unreadable the gate says
    ALLOW_UNVERIFIED, and order_ledger used to claim only verified entries, so
    an FE buy landed with no pod and fell under the account-wide 7% stop."""

    def test_unverified_fe_buy_is_claimed_for_pod_fe(self):
        try:
            from alpaca.trading.client import TradingClient
        except Exception:
            self.skipTest("alpaca SDK not installed")
        import order_ledger, pod_ledger, risk_gate, single_writer, liveness
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        d = Path(tmp.name)
        alloc = d / "pod_allocations.json"
        alloc.write_text(json.dumps({"pods": {}, "reserve": {"balance": 0.0}}))
        sent = []
        orig_submit, orig_installed = TradingClient.submit_order, order_ledger._INSTALLED
        def restore():
            TradingClient.submit_order = orig_submit
            order_ledger._INSTALLED = orig_installed
        self.addCleanup(restore)
        TradingClient.submit_order = lambda self, req=None, *a, **k: (
            sent.append(req) or NS(id="x", symbol=req.symbol, status="new"))
        order_ledger._INSTALLED = False
        patches = [
            mock.patch.object(pod_ledger, "_ALLOCATIONS_PATH", alloc),
            mock.patch.object(order_ledger, "LEDGER", d / "ol.json"),
            # HISTORY too: without it each run appended an ADBE 44 "testfeholdings"
            # row (order_id "x") to the LIVE data/order_history.jsonl — two such
            # rows on the VM at 2026-12-27 03:55-03:56 UTC, from the nightly gate.
            mock.patch.object(order_ledger, "HISTORY", d / "oh.jsonl"),
            mock.patch.object(order_ledger, "PAUSE_FILE", d / "pause.json"),
            mock.patch.object(order_ledger, "HOST_ID_FILE", d / ".host"),
            mock.patch.object(risk_gate, "snapshot", lambda *a, **k: None),
            mock.patch.object(risk_gate, "check",
                              lambda **k: (True, "ALLOW_UNVERIFIED", "broker unreadable")),
            mock.patch.object(risk_gate, "log", lambda *a, **k: None),
            mock.patch.object(risk_gate, "reserve", lambda *a, **k: None),
            mock.patch.object(single_writer, "check",
                              lambda **k: (True, "ALLOW_SHADOW", "")),
            mock.patch.object(liveness, "beat", lambda *a, **k: None),
        ]
        for pt in patches:
            pt.start(); self.addCleanup(pt.stop)
        order_ledger.install()
        client = TradingClient.__new__(TradingClient)
        req = NS(symbol="ADBE", qty=44, side="buy", limit_price=210.35, client_order_id=None)
        with pod_ledger.attributing("pod_fe"):
            client.submit_order(req)
        self.assertEqual(len(sent), 1)
        book = json.loads(alloc.read_text()).get("attribution", {})
        self.assertEqual(book.get("ADBE", {}).get("pod"), "pod_fe")


class TestBoardMeetingUsesFEStop(unittest.TestCase):
    """F16 (2026-12-27): board_meeting judged every holding against -7%."""

    def test_fe_name_at_minus_8_is_not_a_breach_other_names_are(self):
        import board_meeting
        with mock.patch.object(H, "own_exits_symbols",
                               lambda held, now=None: {s for s in held if s == "ADBE"}):
            self.assertFalse(board_meeting._stop_breached(
                {"ticker": "ADBE", "pnl_pct": -8.0, "qty": 44}))
            self.assertTrue(board_meeting._stop_breached(
                {"ticker": "ADBE", "pnl_pct": -26.0, "qty": 44}))
            self.assertTrue(board_meeting._stop_breached(
                {"ticker": "MAR", "pnl_pct": -8.0, "qty": 10}))

    def test_without_qty_or_on_error_it_keeps_minus_7(self):
        import board_meeting
        with mock.patch.object(H, "own_exits_symbols", lambda held, now=None: set(held)):
            self.assertTrue(board_meeting._stop_breached({"ticker": "ADBE", "pnl_pct": -8.0}))
        with mock.patch.object(H, "own_exits_symbols", side_effect=OSError("disk")):
            self.assertTrue(board_meeting._stop_breached(
                {"ticker": "ADBE", "pnl_pct": -8.0, "qty": 44}))


class TestOnlyFirstEaglesOwnExitsSellItsNames(unittest.TestCase):
    """open-bugs I11 (2026-12-27). fe_holdings was consulted by main.py's
    stops, canary, reconciliation and review_agent, but five other sell paths
    never asked it: board_meeting CLOSE/TRIM (daily 13:30 UTC cron and main.py
    Step 12), deputy_monitor's 7% stop and 7% drift trim, deputy_agents and
    manager_agent. A 10% FE name would be trimmed to 7% the day it was bought.
    The guard sits in order_ledger, where every order passes."""

    def setUp(self):
        import order_ledger as L
        self.L = L
        self.snap = {"positions": {"KO": {"qty": 80, "price": 55.0}}}

    def guard(self, src, own=frozenset({"KO"}), side="OrderSide.SELL", sym="KO", snap=None):
        req = NS(symbol=sym, side=side, qty=10)
        with mock.patch.object(H, "own_exits_symbols", lambda held, now=None: set(own)):
            return self.L._fe_own_exit_guard(req, src, "ALLOW_EXIT",
                                             self.snap if snap is None else snap)

    def test_board_trim_and_deputy_stop_are_refused(self):
        for src in ("boardmeeting", "deputymonitor", "deputyagents", "manageragent", "main"):
            with self.assertRaises(self.L.RiskLimitBlocked, msg=src):
                self.guard(src)

    def test_fe_own_exit_and_broker_backstop_go_through(self):
        self.assertIsNone(self.guard("feexecutor"))
        self.assertIsNone(self.guard("brokerstops"))

    def test_not_an_fe_name_or_exemption_off_goes_through(self):
        self.assertIsNone(self.guard("boardmeeting", sym="PG"))
        self.assertIsNone(self.guard("boardmeeting", own=frozenset()))   # stale -> fallback

    def test_buys_and_unreadable_broker_go_through(self):
        self.assertIsNone(self.guard("boardmeeting", side="OrderSide.BUY"))
        self.assertIsNone(self.guard("boardmeeting", snap={}))


    def test_through_the_real_order_path(self):
        # The patched TradingClient.submit_order, as every caller uses it:
        # a sell of FE's KO from this (non-FE) module never reaches the broker.
        import config  # noqa: F401  installs order_ledger
        import broker_stops
        import risk_gate
        import single_writer
        from alpaca.trading.client import TradingClient
        from alpaca.trading.requests import MarketOrderRequest
        from alpaca.trading.enums import OrderSide, TimeInForce
        tmp = Path(tempfile.mkdtemp())
        sent = []
        snap = {"cash": 2e4, "portfolio_value": 1e5, "open_buys": {},
                "positions": {"KO": {"qty": 80, "price": 55.0}}}
        released = []
        with mock.patch.object(TradingClient, "post", lambda self, path, data=None: sent.append(data)), \
                mock.patch.object(risk_gate, "snapshot", lambda *a, **k: snap), \
                mock.patch.object(H, "own_exits_symbols", lambda held, now=None: {"KO"}), \
                mock.patch.object(broker_stops, "release", lambda c, s: released.append(s) or 0), \
                mock.patch.object(self.L, "LEDGER", tmp / "ledger.json"), \
                mock.patch.object(risk_gate, "GATE_LOG", tmp / "gate.json"), \
                mock.patch.object(single_writer, "BLOCK_LOG", tmp / "sw.json"), \
                mock.patch.object(single_writer, "_positions_map", lambda client=None: {"KO": 80.0}):
            # single_writer reads positions from the broker on its own. Without
            # this patch, on a host whose .env names another writer (the Mac:
            # APEX_TRADING_HOST=apexcapitalc), it read the REAL account (no KO),
            # called the sale "opens exposure" and refused it before the FE guard
            # ran: red on the Mac's 12-27 deploy gate, green in CI and the cloud
            # (no keys -> position unknown -> sell allowed). The test must see the
            # same 80-share KO long the risk gate is shown.
            c = TradingClient("fake", "fake", paper=True)
            with self.assertRaises(Exception) as cm:
                c.submit_order(MarketOrderRequest(symbol="KO", qty=24, side=OrderSide.SELL,
                                                  time_in_force=TimeInForce.DAY))
        self.assertIn("BLOCK_FE_OWN_EXITS", str(cm.exception))
        self.assertEqual(sent, [])
        self.assertEqual(released, [], "a refused sell released KO's broker stop")


if __name__ == "__main__":
    unittest.main(verbosity=1)


class TestReconciliationKeepsFirstEaglesClaim(unittest.TestCase):
    """2026-12-27 (I16): the VM's pod_allocations.json has books for R&D, ML and
    Macro only. An FE buy is claimed in `attribution` as pod_fe, but no pod's
    `positions` holds it, so the next reconciliation (sync_from_broker, run by
    reconciliation_check) treated ADBE as unowned, adopted it into R&D and
    overwrote the pod_fe claim. fe_holdings then saw R&D as the owner, so the
    account-wide stop, +20% and 60-day rules could sell a First Eagle holding,
    and R&D's budget was charged for it."""

    VM_SHAPE = {"pods": {
        "pod1_rd": {"budget": 30000.0, "positions": {"KO": {"qty": 10, "avg_entry": 60.0,
                                                          "current_price": 61.0}}},
        "pod2_ml": {"budget": 0.0, "idle": True, "positions": {}},
        "pod3_macro": {"budget": 30000.0, "positions": {}}},
        "reserve": {"balance": 10000.0},
        "attribution": {"ADBE": {"pod": "pod_fe", "source": "feexecutor", "at": "2026-12-30T15:00:00"},
                        "KO": {"pod": "pod1_rd", "source": "record_trade", "at": "2026-11-01T15:00:00"}}}

    def setUp(self):
        import pod_ledger
        self.P = pod_ledger
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.alloc = Path(tmp.name) / "pod_allocations.json"
        self.alloc.write_text(json.dumps(self.VM_SHAPE))
        p = mock.patch.object(pod_ledger, "_ALLOCATIONS_PATH", self.alloc)
        p.start(); self.addCleanup(p.stop)
        self.broker = {"ADBE": {"qty": 44, "price": 210.0, "avg_entry": 210.35},
                       "KO": {"qty": 10, "price": 61.0, "avg_entry": 60.0},
                       "XOM": {"qty": 5, "price": 110.0, "avg_entry": 100.0}}

    def test_sync_leaves_the_fe_buy_with_first_eagle(self):
        out = self.P.sync_from_broker(self.broker, apply=True)
        data = json.loads(self.alloc.read_text())
        self.assertEqual(data["attribution"]["ADBE"]["pod"], "pod_fe")
        self.assertNotIn("ADBE", data["pods"]["pod1_rd"]["positions"])
        self.assertNotIn("ADBE", [a["symbol"] for a in out["adopted"]])
        self.assertNotIn("ADBE", out["unattributed_symbols"])
        self.assertIn("ADBE", out["attributed_symbols"])
        self.assertAlmostEqual(out["deployed_by_pod"]["pod_fe"], 44 * 210.0)
        # R&D is charged for KO and the unclaimed XOM it adopts, not for ADBE
        self.assertAlmostEqual(data["pods"]["pod1_rd"]["deployed_value"], 610.0 + 550.0)

    def test_unclaimed_positions_still_follow_the_adoption_rule(self):
        out = self.P.sync_from_broker(self.broker, apply=True)
        self.assertIn("XOM", [a["symbol"] for a in out["adopted"] if a["pod"] == "pod1_rd"])

    def test_fe_holdings_still_sees_pod_fe_after_reconciliation(self):
        self.P.sync_from_broker(self.broker, apply=True)
        self.assertEqual(H._explicit_pod("ADBE"), "pod_fe")

    def test_closed_fe_holding_is_not_counted(self):
        out = self.P.sync_from_broker({k: v for k, v in self.broker.items() if k != "ADBE"},
                                      apply=True)
        self.assertNotIn("ADBE", out["attributed_symbols"])
        self.assertEqual(out["deployed_by_pod"].get("pod_fe", 0.0), 0.0)


class TestTraceDecidedPositionsStayUnattributed(unittest.TestCase):
    """2026-12-27 (I17): Jack asked for INTC (the momentum-short rule's) and TMO
    (no surviving record) to come out of R&D's book. The Nov-20 adoption rule in
    sync_from_broker gives every unclaimed broker position to R&D (or Macro for
    ETFs), so moving them by hand lasted until the next reconciliation. A
    position pinned as unattributed (`"pinned": true`, written from the trade
    trace) now stays unattributed; everything else still follows the rule."""

    def setUp(self):
        import pod_ledger
        self.P = pod_ledger
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.alloc = Path(tmp.name) / "pod_allocations.json"
        pin = lambda why: {"pod": "unattributed", "source": "trade trace 12-26: " + why,
                           "at": "2026-12-28T15:00:00", "pinned": True}
        self.alloc.write_text(json.dumps({"pods": {
            "pod1_rd": {"budget": 60000.0, "positions": {
                "ABBV": {"qty": 22, "avg_entry": 200.0, "current_price": 220.0}}},
            "pod2_ml": {"budget": 0.0, "idle": True, "positions": {}},
            "pod3_macro": {"budget": 30000.0, "positions": {}}},
            "reserve": {"balance": 10000.0},
            "attribution": {"ABBV": {"pod": "pod1_rd", "source": "record_trade"},
                            "INTC": pin("momentum-short rule"), "TMO": pin("no record")}}))
        p = mock.patch.object(pod_ledger, "_ALLOCATIONS_PATH", self.alloc)
        p.start(); self.addCleanup(p.stop)
        self.broker = {"ABBV": {"qty": 22, "price": 220.0}, "INTC": {"qty": -77, "price": 61.0},
                       "TMO": {"qty": 7, "price": 728.0}, "XOM": {"qty": 5, "price": 110.0}}

    def test_pinned_positions_are_not_adopted(self):
        out = self.P.sync_from_broker(self.broker, apply=True)
        data = json.loads(self.alloc.read_text())
        self.assertEqual(sorted(out["unattributed_symbols"]), ["INTC", "TMO"])
        self.assertNotIn("INTC", data["pods"]["pod1_rd"]["positions"])
        self.assertNotIn("TMO", data["pods"]["pod1_rd"]["positions"])
        self.assertTrue(data["attribution"]["INTC"]["pinned"])
        self.assertEqual(data["attribution"]["TMO"]["pod"], "unattributed")
        # the rest of Jack's Nov-20 rule still applies
        self.assertIn("XOM", data["pods"]["pod1_rd"]["positions"])

    def test_books_still_add_up_to_the_broker(self):
        r = self.P.reconcile_to_broker(self.broker, 90000.0, 20000.0)
        self.assertAlmostEqual(r["pod_deployed_total"] + r["unattributed_value"],
                               r["broker_positions_value"], places=2)
        self.assertAlmostEqual(r["unattributed_value"], 77 * 61.0 + 7 * 728.0, places=2)

    def test_an_undeclared_order_does_not_unpin(self):
        self.P.claim("INTC", None, "main")          # e.g. the short rule adds to INTC
        self.P.sync_from_broker(self.broker, apply=True)
        data = json.loads(self.alloc.read_text())
        self.assertNotIn("INTC", data["pods"]["pod1_rd"]["positions"])
        self.assertTrue(data["attribution"]["INTC"].get("pinned"))

    def test_a_team_that_really_buys_it_takes_it(self):
        self.P.claim("TMO", "pod_fe", "feexecutor")
        self.P.sync_from_broker(self.broker, apply=True)
        data = json.loads(self.alloc.read_text())
        self.assertEqual(data["attribution"]["TMO"]["pod"], "pod_fe")
        self.assertFalse(data["attribution"]["TMO"].get("pinned", False))
