#!/usr/bin/env python3
"""fe_executor: off by default, buys only Jack-approved proposals, never twice,
never from two hosts, within size caps, attributed to pod_fe, through the
freeze only when opened.  Run: python3 test_fe_executor.py"""
import json
import os
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

import fe_executor as X


class FakeBroker:
    """One Alpaca paper account, shared by every host (as in production).
    Rejects a duplicate client_order_id the way Alpaca does."""

    def __init__(self, equity=100_000.0, positions=None):
        self.equity = equity
        self.positions = dict(positions or {})
        self.entry = {}            # sym -> broker avg_entry_price
        self.orders = {}           # cid -> order
        self.submits = []          # (cid, attribution, freeze passes)

    def handle(self, host):
        return FakeClient(self, host)


class FakeClient:
    def __init__(self, broker, host):
        self.b, self.host = broker, host

    def get_account(self):
        return NS(equity=str(self.b.equity), portfolio_value=str(self.b.equity))

    def get_all_positions(self):
        # avg_entry_price: the broker's own cost basis, split-adjusted by
        # Alpaca. Tests set it with self.b.entry[sym]; default = the mark.
        return [NS(symbol=s, qty=str(q), market_value=str(q * px), current_price=str(px),
                   avg_entry_price=str(self.b.entry.get(s, px)))
                for s, (q, px) in self.b.positions.items()]

    def get_orders(self, req=None):
        return [o for o in self.b.orders.values() if o.status in ("new", "accepted")]

    def get_order_by_client_id(self, cid):
        if cid not in self.b.orders:
            raise Exception("order not found")
        return self.b.orders[cid]

    def get_order_by_id(self, oid):
        return next(o for o in self.b.orders.values() if o.id == oid)

    def submit_order(self, req):
        import pod_ledger
        import risk_gate
        cid = req.client_order_id
        if cid and cid in self.b.orders:
            raise Exception('{"code":40010001,"message":"client_order_id must be unique"}')
        self.b.submits.append((cid, pod_ledger.current_attribution(),
                               list(getattr(risk_gate, "_freeze_passes", []))))
        sym, qty = req.symbol, float(req.qty)
        side = str(req.side).lower()
        px = float(getattr(req, "limit_price", None) or self.b.positions.get(sym, (0, 50))[1])
        o = NS(id=str(uuid.uuid4()), client_order_id=cid, symbol=sym, status="filled",
               filled_qty=str(qty), filled_avg_price=str(px))
        self.b.orders[cid or o.id] = o
        held = self.b.positions.get(sym, (0, px))[0]
        self.b.positions[sym] = (held + (qty if "buy" in side else -qty), px)
        if self.b.positions[sym][0] == 0:
            del self.b.positions[sym]
        return o


def proposal(t="KO", status="approved_by_jack", price=60.0, date="2026-12-20", **kw):
    kw.setdefault("board_checks", [])
    kw.setdefault("kill_criteria", [{"metric": "Free cash flow (TTM)", "op": "<",
                                     "value": 1e8, "why": "test"}])
    return dict(ticker=t, date=date, price=price, status=status, team="first_eagle",
                factset_status="CONFIRMED", factset_value_per_share=80.0,
                writeup=f"data/fundamental_trial/writeups/{date}_{t}.md", **kw)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        pats = {"DATA_DIR": self.tmp, "ARM_FILE": self.tmp / ".fe_executor_armed",
                "PROPOSALS": self.tmp / "p.json", "CALLS": self.tmp / "c.json",
                "ORDERS": self.tmp / "o.json", "FILL_POLL_S": 0}
        for k, v in pats.items():
            p = mock.patch.object(X, k, v)
            p.start()
            self.addCleanup(p.stop)
        # Never write live state: FE's exits heartbeat, the gate's and the
        # single-writer's logs (the choke-point tests drive the real gate).
        import fe_holdings
        import risk_gate
        import single_writer
        self.urgent = []
        p = mock.patch.object(fe_holdings, "send_urgent",
                              lambda subj, body: self.urgent.append(subj))
        p.start()
        self.addCleanup(p.stop)
        for mod, k, v in ((fe_holdings, "HEARTBEAT", self.tmp / "hb.json"),
                          (fe_holdings, "STALE_ALERT", self.tmp / "stale.json"),
                          (fe_holdings, "ORDERS", self.tmp / "o.json"),
                          (risk_gate, "GATE_LOG", self.tmp / "gate_log.json"),
                          (single_writer, "BLOCK_LOG", self.tmp / "sw_log.json")):
            p = mock.patch.object(mod, k, v)
            p.start()
            self.addCleanup(p.stop)
        # A fixed "today": proposals older than 30 days are refused (I9), so
        # the fixtures' 2026-12-20 dates must not age out with the wall clock.
        p = mock.patch.object(X, "_today", lambda: __import__("datetime").date(2026, 12, 27))
        p.start()
        self.addCleanup(p.stop)
        self.broker = FakeBroker()
        self.host("vm")

    def host(self, me, designated="vm"):
        """Become host `me`; `designated` is APEX_TRADING_HOST."""
        for p in getattr(self, "_host_patches", []):
            p.stop()
        self._host_patches = [mock.patch.dict(os.environ, {"APEX_TRADING_HOST": designated,
                                                           "APEX_HOST_ID": me})]
        for p in self._host_patches:
            p.start()
            self.addCleanup(p.stop)
        return self.broker.handle(me)

    def props(self, *rows):
        X._save(X.PROPOSALS, list(rows))

    def arm(self):
        X.ARM_FILE.write_text("armed by test")

    def run_live(self, client=None, prices=None):
        return X.run(client or self.broker.handle("vm"), live=True,
                     prices=prices or {"KO": 60.0})


class TestOffByDefault(Base):
    def test_not_armed_means_dry_run(self):
        self.props(proposal())
        out = X.run(self.broker.handle("vm"), prices={"KO": 60.0})
        self.assertFalse(X.armed())
        self.assertEqual(out[0]["status"], "dry_run")
        self.assertEqual(self.broker.submits, [])

    def test_only_jack_approved_proposals(self):
        self.props(proposal(status="awaiting_jack"))
        self.arm()
        self.assertEqual(X.run(self.broker.handle("vm"), prices={"KO": 60.0}), [])
        self.assertEqual(self.broker.submits, [])

    def test_approve_needs_a_name_and_an_awaiting_proposal(self):
        self.props(proposal(status="awaiting_jack"))
        with self.assertRaises(X.Refused):
            X.approve("KO", by="  ")
        p = X.approve("KO", by="Jack in thread")
        self.assertEqual(p["status"], X.APPROVED)
        with self.assertRaises(X.Refused):
            X.approve("KO", by="Jack again")


class TestNeverTwice(Base):
    def test_repeated_run_buys_once(self):
        self.props(proposal())
        first = self.run_live()
        self.assertEqual(first[0]["status"], "filled")
        # Make the proposal look approved again, as if the status write was lost.
        self.props(proposal())
        X._save(X.ORDERS, [])
        second = self.run_live()
        self.assertEqual(second[0]["status"], "refused")
        self.assertEqual(len(self.broker.submits), 1)

    def test_broker_rejects_a_reused_client_order_id(self):
        # Even past every check of ours, Alpaca's own uniqueness holds.
        self.props(proposal())
        self.run_live()
        self.broker.positions.clear()
        with mock.patch.object(X, "_order_by_cid", lambda c, cid: None):
            self.props(proposal())
            out = self.run_live()
        self.assertEqual(out[0]["status"], "refused")
        self.assertIn("unique", out[0]["reason"])
        self.assertEqual(len(self.broker.submits), 1)

    def test_client_order_id_is_deterministic_and_parseable(self):
        import order_ledger
        a = X.client_order_id("ko", "2026-12-20", "vm")
        self.assertEqual(a, X.client_order_id("KO", "2026-12-20", "vm"))
        self.assertNotEqual(a, X.client_order_id("KO", "2026-12-21", "vm"))
        self.assertEqual(order_ledger.parse_stamp(a)["source"], "feexecutor")


class TestOneHostOnly(Base):
    def test_the_other_host_refuses_before_the_broker(self):
        self.props(proposal())
        mac = self.host("mac", designated="vm")
        out = X.run(mac, live=True, prices={"KO": 60.0})
        self.assertEqual(out[0]["status"], "refused")
        self.assertIn("not the designated", out[0]["reason"])
        self.assertEqual(self.broker.submits, [])

    def test_shadow_mode_refuses(self):
        self.props(proposal())
        c = self.host("vm", designated="")
        out = X.run(c, live=True, prices={"KO": 60.0})
        self.assertEqual(out[0]["status"], "refused")
        self.assertEqual(self.broker.submits, [])

    def test_two_hosts_both_misconfigured_as_writer_still_buy_once(self):
        # Each host has its own data/ (no sync), so each sees the proposal as
        # approved. The shared broker is what stops the second.
        self.props(proposal())
        vm = self.host("vm", designated="vm")
        X.run(vm, live=True, prices={"KO": 60.0})
        X._save(X.ORDERS, [])
        self.props(proposal())
        mac = self.host("mac", designated="mac")
        out = X.run(mac, live=True, prices={"KO": 60.0})
        self.assertEqual(out[0]["status"], "refused")
        self.assertIn("already holds", out[0]["reason"])
        self.assertEqual(len(self.broker.submits), 1)


class TestSizing(Base):
    def test_ten_percent_per_name(self):
        # Jack, 2026-12-26: "10% per company" (was 5%).
        self.props(proposal())
        out = self.run_live()
        cost = out[0]["qty"] * out[0]["limit_price"]
        self.assertLessEqual(cost, 0.10 * self.broker.equity)
        self.assertGreater(cost, 0.09 * self.broker.equity)

    def test_book_and_name_caps(self):
        with self.assertRaises(X.Refused):
            X.size(60.0, 100_000, 0, X.MAX_NAMES)
        with self.assertRaises(X.Refused):
            X.size(60.0, 100_000, 0.30 * 100_000, 1)
        self.assertEqual(X.size(60.0, 100_000, 0.29 * 100_000, 1), 16)  # $1,000 room

    def test_does_not_chase(self):
        self.props(proposal(price=60.0))
        out = self.run_live(prices={"KO": 64.0})
        self.assertEqual(out[0]["status"], "refused")
        self.assertEqual(self.broker.submits, [])


class TestRecordAndAttribution(Base):
    def test_attributed_to_pod_fe_with_its_freeze_pass(self):
        self.props(proposal())
        self.run_live()
        cid, pod, passes = self.broker.submits[0]
        self.assertTrue(cid.startswith("apex-vm-feexecutor-"))
        self.assertEqual(pod, "pod_fe")
        self.assertEqual(passes, [("pod_fe", "KO")])

    def test_fill_is_recorded_on_order_and_proposal(self):
        self.props(proposal())
        self.run_live()
        o = X._load(X.ORDERS, [])[0]
        self.assertEqual((o["status"], o["team"], o["pod"]), ("filled", "first_eagle", "pod_fe"))
        self.assertEqual(X._load(X.PROPOSALS, [])[0]["status"], "filled")


class TestThroughTheRealChokePoint(Base):
    """The real order_ledger wrapper and risk_gate, with only the broker faked."""

    def setUp(self):
        super().setUp()
        import risk_gate
        import order_ledger
        from alpaca.trading.client import TradingClient
        self.rg = risk_gate
        rg_tmp = self.tmp / "pause.json"
        for tgt, val in (("PAUSE_PATH", rg_tmp),
                         ("limits", lambda: {"cash_floor": 0.20, "max_positions": 20}),
                         ("snapshot", lambda *a, **k: {"cash": 60_000.0,
                                                       "portfolio_value": 100_000.0,
                                                       "positions": {}}),
                         ("_hedge_verdict", lambda *a, **k: {"allowed": False,
                                                             "consulted": False,
                                                             "reason": ""}),
                         ("_pod_universe", lambda: frozenset())):
            p = mock.patch.object(risk_gate, tgt, val)
            p.start()
            self.addCleanup(p.stop)
        risk_gate.clear_reservations()
        self.addCleanup(risk_gate.clear_reservations)
        p = mock.patch.object(order_ledger, "LEDGER", self.tmp / "ledger.json")
        p.start(); self.addCleanup(p.stop)
        # HISTORY too: without it each run appended a KO 165 "feexecutor" BUY to
        # the LIVE data/order_history.jsonl — two on the VM at 2026-12-27
        # 03:55-03:56 UTC, from the nightly gate. Nothing reached the broker.
        p = mock.patch.object(order_ledger, "HISTORY", self.tmp / "history.jsonl")
        p.start(); self.addCleanup(p.stop)
        import pod_ledger
        p = mock.patch.object(pod_ledger, "claim", lambda *a, **k: None)
        p.start(); self.addCleanup(p.stop)
        fake = self.broker.handle("vm")
        orig_install = order_ledger._INSTALLED
        orig_submit = TradingClient.submit_order
        TradingClient.submit_order = lambda self_, req, *a, **k: fake.submit_order(req)
        order_ledger._INSTALLED = False
        order_ledger.install()

        def restore():
            TradingClient.submit_order = orig_submit
            order_ledger._INSTALLED = orig_install
        self.addCleanup(restore)
        real = TradingClient("k", "s", paper=True)
        for m in ("get_account", "get_all_positions", "get_orders",
                  "get_order_by_client_id", "get_order_by_id"):
            setattr(real, m, getattr(fake, m))
        self.client = real

    def test_freeze_blocks_fe_until_jack_opens_it(self):
        self.props(proposal())
        self.rg.set_freeze("Jack: freeze all but FE", by="test")
        out = X.run(self.client, live=True, prices={"KO": 60.0})
        self.assertEqual(out[0]["status"], "refused")
        self.assertIn("BLOCK_BOARD_PAUSE", out[0]["reason"])
        self.assertEqual(self.broker.submits, [])
        self.rg.set_freeze_exempt("pod_fe", True, by="test")
        self.props(proposal())
        out = X.run(self.client, live=True, prices={"KO": 60.0})
        self.assertEqual(out[0]["status"], "filled")
        self.assertEqual(len(self.broker.submits), 1)


class TestBoardChecksGateTheBuy(Base):
    """Found in the 2026-12-23 dry run: the executor read only Jack's approval,
    so a trial name never met the board's fraud / management / scores checks."""

    def test_no_board_record_no_buy(self):
        self.props(proposal(board_checks=None))
        out = self.run_live()
        self.assertEqual(out[0]["status"], "refused")
        self.assertIn("never ran", out[0]["reason"])
        self.assertEqual(self.broker.submits, [])

    def test_failed_board_check_no_buy(self):
        self.props(proposal(board_checks=["Altman Z in distress zone"]))
        out = self.run_live()
        self.assertIn("distress", out[0]["reason"])
        self.assertEqual(self.broker.submits, [])


class TestKillCriteria(Base):
    """Jack, 2026-12-26: write down what would prove us wrong before buying,
    and sell on that."""

    def test_no_kill_criteria_no_buy(self):
        self.props(proposal(kill_criteria=None))
        out = self.run_live()
        self.assertIn("kill criteria", out[0]["reason"])
        self.assertEqual(self.broker.submits, [])

    def test_a_kill_criterion_firing_is_an_exit(self):
        p = proposal(status="filled")
        call = {"ticker": "KO", "date": "2027-01-20", "verdict": "PASS",
                "metrics": {"Free cash flow (TTM)": 5e7}}
        why = X.exit_reasons({"filled_avg_price": 60.0}, 59.0, call, p)
        self.assertTrue(any("Free cash flow" in w for w in why), why)
        call["metrics"]["Free cash flow (TTM)"] = 2e8
        self.assertEqual(X.exit_reasons({"filled_avg_price": 60.0}, 59.0, call, p), [])


class _Pending:
    def _pending(self, status, filled):
        o = NS(id="oid-1", client_order_id="apex-vm-feexecutor-x", symbol="KO",
               status=status, filled_qty=str(filled), filled_avg_price="60.0")
        self.broker.orders["apex-vm-feexecutor-x"] = o
        X._save(X.ORDERS, [{"ticker": "KO", "proposal_date": "2026-12-20", "order_id": "oid-1",
                            "client_order_id": "apex-vm-feexecutor-x", "status": "new",
                            "filled_qty": 0, "entry_ref_price": 60.0}])
        self.props(proposal(status="ordered"))
        self.broker.positions["KO"] = (filled, 40.0)


class TestLateFills(_Pending, Base):
    """A DAY limit order can fill after the 60 s poll, or part-fill and expire.
    Before the refresh, such shares never reached the exits: no hard stop."""

    def test_fill_after_the_poll_still_gets_the_hard_stop(self):
        self._pending("filled", 80)
        out = X.exits(self.broker.handle("vm"), live=False)
        self.assertEqual(out[0]["qty"], 80)
        self.assertIn("hard stop", out[0]["reasons"][0])
        self.assertEqual(X._load(X.PROPOSALS, [])[0]["status"], "filled")

    def test_partial_fill_then_expired_sells_only_what_filled(self):
        self._pending("expired", 30)
        out = X.exits(self.broker.handle("vm"), live=False)
        self.assertEqual(out[0]["qty"], 30)


class _Held:
    def _held(self, entry=60.0, now=60.0, **prop):
        self.props(proposal(status="filled", **prop))
        X._save(X.ORDERS, [{"ticker": "KO", "proposal_date": "2026-12-20",
                            "client_order_id": "apex-vm-feexecutor-x", "status": "filled",
                            "filled_qty": 80, "filled_avg_price": entry}])
        self.broker.positions["KO"] = (80, now)


class TestExits(_Held, Base):
    def test_no_reason_no_sell(self):
        self._held(now=55.0)
        self.assertEqual(X.exits(self.broker.handle("vm"), live=True), [])

    def test_hard_stop(self):
        self._held(now=44.0)
        out = X.exits(self.broker.handle("vm"), live=True)
        self.assertIn("hard stop", out[0]["reasons"][0])
        self.assertNotIn("KO", self.broker.positions)
        self.assertTrue(X._load(X.ORDERS, [])[0]["exited"])

    def test_rerun_avoid_and_factset_cut(self):
        self._held()
        X._save(X.CALLS, [{"ticker": "KO", "date": "2027-01-20", "verdict": "AVOID",
                           "factset": {"value_per_share": 70.0}}])
        out = X.exits(self.broker.handle("vm"), live=False)
        r = " | ".join(out[0]["reasons"])
        self.assertIn("AVOID", r)
        self.assertIn("FactSet value cut", r)
        self.assertEqual(out[0]["status"], "dry_run")
        self.assertIn("KO", self.broker.positions)

    def test_kill_criterion(self):
        self._held(thesis_broken="volume decline 3 quarters running")
        out = X.exits(self.broker.handle("vm"), live=False)
        self.assertIn("kill criterion", out[0]["reasons"][0])

    def test_sells_only_what_fe_bought(self):
        self._held(now=40.0)
        self.broker.positions["KO"] = (200, 40.0)   # another team also holds KO
        X.exits(self.broker.handle("vm"), live=True)
        self.assertEqual(self.broker.positions["KO"][0], 120)


class TestTheArmFileCanNeverTravel(unittest.TestCase):
    def test_arm_file_and_order_record_are_git_ignored(self):
        import subprocess
        root = Path(__file__).resolve().parent.parent
        if subprocess.run(["git", "-C", str(root), "rev-parse", "--git-dir"],
                          capture_output=True).returncode != 0:
            # The VM is rsynced, not cloned (exit 128, red in slow_gate
            # 2026-12-27); deploy.sh excludes data/* there anyway.
            self.skipTest("not a git checkout")
        for rel in ("institutional-tracker/data/.fe_executor_armed",
                    "institutional-tracker/data/fe_orders.json"):
            r = subprocess.run(["git", "-C", str(root), "check-ignore", "-q", rel])
            self.assertEqual(r.returncode, 0, f"{rel} is not git-ignored, so a deploy could ship it")

    def test_the_audit_exemption_list_ships_to_the_vm(self):
        deploy = (Path(__file__).resolve().parent / "gcp_setup" / "deploy.sh").read_text()
        self.assertIn('--include="data/awaiting_chairman.json"', deploy)


class TestTheOrphanExemptionExpires(unittest.TestCase):
    def test_entries_exempt_only_until_their_date(self):
        from datetime import date
        import wiring_audit as W
        now = W._awaiting_chairman_now(date(2027, 1, 1))
        self.assertIn("fe_executor.py", now)
        self.assertEqual(W._awaiting_chairman_now(date(2027, 2, 1)), {})


# ── Found 2026-12-27 by "Find bugs in First Eagle's buying" (open-bugs I1-I6).
# Each test below failed on main (42ac18e) before the fix in this commit.
class TestPartialFillStillWorking(_Pending, Base):
    def test_I1_partial_fill_still_open_reaches_the_exits(self):
        # 30 of 80 filled, order still working at the broker. refresh_orders
        # saw the change but saved only orders that had finished, so the exits
        # read filled_qty 0 and 30 shares had no FE stop.
        self._pending("partially_filled", 30)
        out = X.exits(self.broker.handle("vm"), live=False)
        self.assertEqual(len(out), 1, "30 filled shares at -33% got no hard stop")
        self.assertEqual(out[0]["qty"], 30)
        self.assertEqual(X._load(X.ORDERS, [])[0]["filled_qty"], 30)


class TestFillPollFailure(Base):
    def test_I2_a_failed_fill_poll_does_not_hide_the_order(self):
        # The order is placed, then the broker read for its fill fails.
        # Before: the exception escaped run() (other proposals skipped) and
        # the record stayed "submitted", a status refresh_orders never re-read,
        # so the bought shares never reached the exits or the 30% book.
        self.props(proposal())
        c = self.broker.handle("vm")
        real = c.get_order_by_id
        calls = {"n": 0}

        def flaky(oid):
            calls["n"] += 1
            if calls["n"] == 1:
                raise Exception("ConnectionError: broker unreachable")
            return real(oid)
        c.get_order_by_id = flaky
        out = X.run(c, live=True, prices={"KO": 60.0})        # must not raise
        self.assertEqual(len(self.broker.submits), 1)
        self.assertNotEqual(out[0]["status"], "refused")
        # Next exits run: the price fell 30%; the shares must be judged.
        self.broker.positions["KO"] = (self.broker.positions["KO"][0], 40.0)
        ex = X.exits(self.broker.handle("vm"), live=False)
        self.assertEqual(len(ex), 1, "the bought shares never reached the exits")
        self.assertIn("hard stop", ex[0]["reasons"][0])


class TestBookCountsWorkingOrders(Base):
    def _fe_order(self, t, status, filled, qty=100, px=100.0):
        return {"ticker": t, "proposal_date": "2026-12-01", "client_order_id": f"cid-{t}",
                "order_id": f"oid-{t}", "status": status, "qty": qty,
                "filled_qty": filled, "filled_avg_price": px if filled else None,
                "limit_price": px, "entry_ref_price": px}

    def test_I3_open_and_part_filled_orders_count_toward_the_30pct_book(self):
        # Equity $100k. FE holds AAA ($10k), has BBB's order still working
        # ($10k, unfilled: placed after the close) and CCC part-filled then
        # expired (50 sh = $5k). A fourth 10% buy would commit 35%.
        self.broker.positions.update({"AAA": (100, 100.0), "CCC": (50, 100.0)})
        for t, st, f in (("BBB", "new", 0), ("CCC", "expired", 50)):
            self.broker.orders[f"cid-{t}"] = NS(id=f"oid-{t}", client_order_id=f"cid-{t}",
                                                 symbol=t, status=st, filled_qty=str(f),
                                                 filled_avg_price="100.0" if f else None)
        X._save(X.ORDERS, [self._fe_order("AAA", "filled", 100),
                           self._fe_order("BBB", "new", 0),
                           self._fe_order("CCC", "expired", 50)])
        self.props(proposal())
        out = self.run_live(prices={"KO": 60.0})
        self.assertEqual(len(self.broker.submits), 1)
        bought = float(self.broker.positions["KO"][0]) * 60.0 * 1.005
        self.assertLessEqual(10_000 + 10_000 + 5_000 + bought, 30_000 + 1,
                             f"FE book would be over 30%: {out}")


class TestSplits(_Held, Base):
    def test_I4_a_2_for_1_split_is_not_a_hard_stop(self):
        # FE bought 80 @ 60. KO splits 2:1: the broker shows 160 @ 30 with
        # avg entry 30. Before: -50% vs the pre-split fill = "hard stop", and
        # it sold only 80 of the 160 shares.
        self._held(entry=60.0, now=30.0)
        self.broker.positions["KO"] = (160, 30.0)
        self.broker.entry["KO"] = 30.0
        out = X.exits(self.broker.handle("vm"), live=True)
        self.assertEqual(out, [], "a stock split triggered the 25% hard stop")
        self.assertEqual(self.broker.positions["KO"][0], 160)
        o = X._load(X.ORDERS, [])[0]
        self.assertEqual(o["filled_qty"], 160)    # FE's record follows the split,
        self.assertAlmostEqual(o["filled_avg_price"], 30.0)  # so fe_holdings keeps the exemption

    def test_I4_a_real_fall_after_a_split_still_stops(self):
        self._held(entry=60.0, now=20.0)
        self.broker.positions["KO"] = (160, 20.0)
        self.broker.entry["KO"] = 30.0
        out = X.exits(self.broker.handle("vm"), live=True)
        self.assertIn("hard stop", out[0]["reasons"][0])
        self.assertEqual(out[0]["qty"], 160)
        self.assertNotIn("KO", self.broker.positions)


class TestOneBadSellDoesNotStopTheRest(_Held, Base):
    def test_I5_a_refused_sell_is_reported_and_the_others_still_run(self):
        self._held(now=40.0)
        X._save(X.ORDERS, X._load(X.ORDERS, []) + [{
            "ticker": "PG", "proposal_date": "2026-12-20", "client_order_id": "cid-pg",
            "status": "filled", "filled_qty": 10, "filled_avg_price": 150.0}])
        self.broker.positions["PG"] = (10, 100.0)
        c = self.broker.handle("vm")
        real = c.submit_order

        def refuse_ko(req):
            if req.symbol == "KO":
                raise Exception("insufficient qty available for order")
            return real(req)
        c.submit_order = refuse_ko
        out = X.exits(c, live=True)                    # must not raise
        by = {r["ticker"]: r for r in out}
        self.assertEqual(by["KO"]["status"], "refused")
        self.assertEqual(by["PG"]["status"], "submitted")
        ko = next(o for o in X._load(X.ORDERS, []) if o["ticker"] == "KO")
        self.assertFalse(ko.get("exited"), "a refused sell was recorded as an exit")
        import fe_holdings
        self.assertFalse(fe_holdings.heartbeat_fresh(),
                         "a run that could not act on a stop must not stand the generic stops down")


class TestBuyingSwitchIsForBuyingOnly(_Held, Base):
    """Jack 2026-12-26 19:12Z: FE holdings use only FE's own 25% stop and
    thesis breaks. 2026-12-27: the arm file switches BUYING only; FE's exits
    run (live) whether or not buying is on. Every combination below."""

    def _own(self):
        import fe_holdings
        with mock.patch.object(fe_holdings, "_cfg", lambda: (True, 26)), \
                mock.patch.object(fe_holdings, "_explicit_pod", lambda s: "pod_fe"):
            return fe_holdings.own_exits_symbols({"KO": self.broker.positions.get("KO", (0,))[0]})

    def test_buying_off_holding_at_minus_30_is_sold_by_fe_stop(self):
        self._held(now=40.0)
        self.assertFalse(X.armed())
        out = X.exits(self.broker.handle("vm"))
        self.assertEqual(out[0]["status"], "submitted")
        self.assertNotIn("KO", self.broker.positions)

    def test_buying_off_holding_at_minus_10_keeps_fe_rules_not_7pct(self):
        self._held(now=54.0)
        self.assertEqual(X.exits(self.broker.handle("vm")), [])
        self.assertEqual(self._own(), {"KO"})          # 7%/+20%/60d stand down
        self.assertEqual(self.urgent, [])

    def test_buying_on_holding_at_minus_10_keeps_fe_rules(self):
        self._held(now=54.0)
        self.arm()
        self.assertEqual(X.exits(self.broker.handle("vm")), [])
        self.assertEqual(self._own(), {"KO"})

    def test_buying_on_holding_at_minus_30_is_sold(self):
        self._held(now=40.0)
        self.arm()
        out = X.exits(self.broker.handle("vm"))
        self.assertEqual(out[0]["status"], "submitted")

    def test_buying_off_and_nothing_held(self):
        self.assertEqual(X.exits(self.broker.handle("vm")), [])
        self.assertEqual(self.broker.submits, [])

    def test_I6_dry_run_writes_no_heartbeat(self):
        # A dry run checks nothing for real: it must not stand the firm-wide
        # stops down (before, it wrote the heartbeat).
        self._held(now=40.0)
        out = X.exits(self.broker.handle("vm"), live=False)
        self.assertEqual(out[0]["status"], "dry_run")
        import fe_holdings
        self.assertFalse(fe_holdings.heartbeat_fresh())
        self.assertIn("KO", self.broker.positions)

    def test_exits_not_running_falls_back_and_alerts(self):
        # No exits run within 26 h while FE holds KO: firm-wide stops take
        # over (never only the 30% broker stop) and Jack is emailed now.
        self._held(now=54.0)
        self.assertEqual(self._own(), set())
        self.assertEqual(len(self.urgent), 1)
        self.assertIn("stop-loss breach", self.urgent[0].lower())

    def test_refused_sell_alerts_at_once(self):
        self._held(now=40.0)
        c = self.broker.handle("vm")

        def refuse(req):
            raise Exception("insufficient qty available for order")
        c.submit_order = refuse
        out = X.exits(c)
        self.assertEqual(out[0]["status"], "refused")
        self.assertTrue(any("KO" in u for u in self.urgent))


class TestTickerChange(_Held, Base):
    def test_I7_a_holding_the_broker_no_longer_shows_is_reported(self):
        # KO renamed/merged: the broker holds a new symbol. Before, the FE
        # exits skipped it silently and still counted it as checked.
        self._held(now=40.0)
        del self.broker.positions["KO"]
        self.broker.positions["KOX"] = (80, 40.0)
        out = X.exits(self.broker.handle("vm"), live=True)
        self.assertEqual(out[0]["ticker"], "KO")
        self.assertEqual(out[0]["status"], "not_held")

    def test_one_empty_positions_read_does_not_close_fe_records(self):
        # PR 174 self-review: closing the record on the FIRST miss meant one
        # empty answer from the broker (a glitch) would mark every FE holding
        # exited for good, and FE would never judge them again. Now: an empty
        # account read with FE holdings on record is "can't tell" (no
        # heartbeat); a single symbol must be missing on two runs.
        self._held(now=40.0)
        self.broker.positions.clear()
        out = X.exits(self.broker.handle("vm"))
        self.assertEqual(out[0]["status"], "unverified")
        self.assertFalse(X._load(X.ORDERS, [])[0].get("exited"))
        import fe_holdings
        self.assertFalse(fe_holdings.heartbeat_fresh())

    def test_a_symbol_missing_twice_is_closed(self):
        self._held(now=40.0)
        del self.broker.positions["KO"]
        self.broker.positions["PG"] = (5, 100.0)
        X.exits(self.broker.handle("vm"))
        self.assertFalse(X._load(X.ORDERS, [])[0].get("exited"))
        X.exits(self.broker.handle("vm"))
        self.assertTrue(X._load(X.ORDERS, [])[0].get("exited"))


class TestNoBuyOnABrokenOrStaleCase(Base):
    def test_I8_no_buy_when_a_later_rerun_already_breaks_the_thesis(self):
        # Approved on the 12-20 call; the 2027-01-05 rerun says AVOID and a
        # kill criterion fires. Before, the executor bought anyway and the
        # next --exits run sold it: a round trip on a dead thesis.
        self.props(proposal(date="2026-12-20"))
        X._save(X.CALLS, [{"ticker": "KO", "date": "2027-01-05", "verdict": "AVOID",
                           "metrics": {"Free cash flow (TTM)": 5e7}}])
        with mock.patch.object(X, "_today", lambda: __import__("datetime").date(2027, 1, 6)):
            out = self.run_live()
        self.assertEqual(out[0]["status"], "refused")
        self.assertIn("AVOID", out[0]["reason"])
        self.assertEqual(self.broker.submits, [])

    def test_I8_a_same_day_rerun_that_turns_avoid_is_seen(self):
        # fundamental_trial.record keeps one call per name per day, so a
        # same-day rerun REPLACES the proposal's own call. Reading only calls
        # dated after the proposal missed it.
        self.props(proposal(date="2026-12-20"))
        X._save(X.CALLS, [{"ticker": "KO", "date": "2026-12-20", "verdict": "AVOID"}])
        out = self.run_live()
        self.assertEqual(out[0]["status"], "refused")
        self.assertEqual(self.broker.submits, [])

    def test_I9_no_buy_on_a_proposal_older_than_the_thesis_limit(self):
        self.props(proposal(date="2026-10-01"))
        with mock.patch.object(X, "_today", lambda: __import__("datetime").date(2026, 12, 30)):
            out = self.run_live()
        self.assertEqual(out[0]["status"], "refused")
        self.assertIn("days old", out[0]["reason"])
        self.assertEqual(self.broker.submits, [])

    def test_a_fresh_unbroken_case_still_buys(self):
        self.props(proposal(date="2026-12-20"))
        with mock.patch.object(X, "_today", lambda: __import__("datetime").date(2026, 12, 30)):
            out = self.run_live()
        self.assertEqual(out[0]["status"], "filled")


class TestApprovalNamesTheCaseJackRead(Base):
    def test_I15_two_open_cases_need_the_date(self):
        # Jack reads the 12-20 case; a rerun on 12-26 writes a second
        # awaiting case with other numbers. "--approve KO" approved whichever
        # was newest, i.e. a case he may not have read.
        self.props(proposal(status="awaiting_jack", date="2026-12-20", price=60.0),
                   proposal(status="awaiting_jack", date="2026-12-26", price=66.0))
        with self.assertRaises(X.Refused) as cm:
            X.approve("KO", by="Jack in thread")
        self.assertIn("2026-12-20", str(cm.exception))
        p = X.approve("KO", by="Jack in thread", date="2026-12-20")
        self.assertEqual(p["date"], "2026-12-20")
        rows = {r["date"]: r["status"] for r in X._load(X.PROPOSALS, [])}
        self.assertEqual(rows, {"2026-12-20": X.APPROVED, "2026-12-26": "awaiting_jack"})

    def test_one_open_case_needs_no_date(self):
        self.props(proposal(status="filled", date="2026-11-20"),
                   proposal(status="awaiting_jack", date="2026-12-20"))
        self.assertEqual(X.approve("KO", by="Jack")["date"], "2026-12-20")


if __name__ == "__main__":
    unittest.main(verbosity=1)
