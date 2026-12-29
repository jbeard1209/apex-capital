#!/usr/bin/env python3
"""Tests for fundamental_trial.py (Jack's Skeena-style paper trial).

Offline: SEC facts and prices are synthetic, so these run on CI and both hosts.
Run: python3 -m unittest -v test_fundamental_trial
"""
from __future__ import annotations

import ast
import json
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

import fundamental_trial as ft

BS = "2026-09-30"


def _flow(tag, rows):
    """rows: (start, end, val, accn, form)"""
    return tag, [{"start": s, "end": e, "val": v, "accn": a, "form": f, "filed": e}
                 for s, e, v, a, f in rows]


def _inst(tag, rows):
    return tag, [{"end": e, "val": v, "accn": a, "form": f, "filed": e} for e, v, a, f in rows]


def make_facts(extra=None, unit_shares=None):
    """A small, internally consistent company (USD)."""
    gaap = dict([
        _inst("Assets", [(BS, 50e9, "A-Q3", "10-Q"), ("2025-12-31", 48e9, "A-K", "10-K")]),
        _inst("Liabilities", [(BS, 20e9, "A-Q3", "10-Q")]),
        _inst("CashAndCashEquivalentsAtCarryingValue", [(BS, 2e9, "A-Q3", "10-Q")]),
        _inst("LongTermDebt", [(BS, 8e9, "A-Q3", "10-Q"), ("2026-01-15", 0.2e9, "A-K", "10-K")]),
        _flow("Revenues", [
            ("2022-01-01", "2022-12-31", 30e9, "A-K22", "10-K"),
            ("2023-01-01", "2023-12-31", 32e9, "A-K23", "10-K"),
            ("2024-01-01", "2024-12-31", 34e9, "A-K24", "10-K"),
            ("2025-01-01", "2025-12-31", 36e9, "A-K", "10-K"),
            ("2025-01-01", "2025-09-30", 27e9, "A-Q3", "10-Q"),
            ("2026-01-01", "2026-09-30", 28e9, "A-Q3", "10-Q")]),
        _flow("NetCashProvidedByUsedInOperatingActivities", [
            ("2023-01-01", "2023-12-31", 5e9, "A-K23", "10-K"),
            ("2024-01-01", "2024-12-31", 5.5e9, "A-K24", "10-K"),
            ("2025-01-01", "2025-12-31", 6e9, "A-K", "10-K"),
            ("2025-01-01", "2025-09-30", 4e9, "A-Q3", "10-Q"),
            ("2026-01-01", "2026-09-30", 4.5e9, "A-Q3", "10-Q")]),
        _flow("PaymentsToAcquirePropertyPlantAndEquipment", [
            ("2023-01-01", "2023-12-31", 1e9, "A-K23", "10-K"),
            ("2024-01-01", "2024-12-31", 1e9, "A-K24", "10-K"),
            ("2025-01-01", "2025-12-31", 1e9, "A-K", "10-K"),
            ("2025-01-01", "2025-09-30", 0.7e9, "A-Q3", "10-Q"),
            ("2026-01-01", "2026-09-30", 0.8e9, "A-Q3", "10-Q")]),
    ])
    if extra:
        gaap.update(extra)
    facts = {"facts": {"us-gaap": {k: {"units": {"USD": v}} for k, v in gaap.items()},
                       "dei": {"EntityCommonStockSharesOutstanding": {"units": {"shares": [
                           {"end": "2026-10-30", "val": 1e9 if unit_shares is None else unit_shares,
                            "accn": "A-Q3",
                            "form": "10-Q", "filed": "2026-10-31"}]}}}}}
    return facts


def closes_stub(prices):
    def fn(ticker, start, end):
        return {d: p for d, p in prices.get(ticker, {}).items()
                if start.isoformat() <= d <= end.isoformat()}
    return fn


class TestNoOrders(unittest.TestCase):
    """The trial must never trade until Jack says so (card answered 2026-12-23:
    paper trial, not live, not deployed)."""

    def test_no_broker_import_or_order_call(self):
        src = Path(ft.__file__).read_text()
        tree = ast.parse(src)
        mods = set()
        for n in ast.walk(tree):
            if isinstance(n, ast.Import):
                mods |= {a.name for a in n.names}
            elif isinstance(n, ast.ImportFrom):
                mods.add(n.module or "")
        banned = {"alpaca", "alpaca_trader", "alpaca_trade_api", "manager_agent", "fi_executor",
                  "kalshi_copytrade"}
        self.assertFalse({m.split(".")[0] for m in mods} & banned, mods)
        calls = {n.func.attr for n in ast.walk(tree)
                 if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
        self.assertFalse(calls & {"submit_order", "place_order", "create_order"})


class TestTraceability(unittest.TestCase):
    def test_source_kinds(self):
        for src in ("sec:0001-26-1:Revenues:2026-09-30", "market:yahoo:2026-12-21", "calc:a - b",
                    "judgment:why", "inputs:S-K 1300 p.4", "factset:page:2026-12-23"):
            self.assertTrue(ft.Fact("x", 1.0, src).traced(), src)
        for src in ("", "sec:", "guess", "yahoo"):
            self.assertFalse(ft.Fact("x", 1.0, src).traced(), src)
        self.assertFalse(ft.Fact("x", float("nan"), "calc:a").traced())


class TestSecReading(unittest.TestCase):
    def test_instant_is_exact_date_only(self):
        # NNN's LongTermDebt is tagged for one $200M note on 2026-01-15; the
        # real balance-sheet figure must come from the balance-sheet date.
        f = make_facts()
        self.assertEqual(ft.instant(f, "LongTermDebt", BS).value, 8e9)
        self.assertIsNone(ft.instant(f, "LongTermDebt", "2026-06-30"))

    def test_ttm_is_fy_plus_ytd_minus_prior_ytd(self):
        f = make_facts()
        r = ft.ttm(f, "Revenues")
        self.assertAlmostEqual(r.value, 36e9 + 28e9 - 27e9)
        self.assertIn("A-Q3", r.source)

    def test_stale_tag_is_missing_so_next_tag_is_used(self):
        # LMT: PPE capex tag stopped in 2013; ProductiveAssets is current.
        f = make_facts()
        old = f["facts"]["us-gaap"]["PaymentsToAcquirePropertyPlantAndEquipment"]["units"]["USD"]
        for e in old:
            e["end"] = e["end"].replace("2026", "2013").replace("2025", "2012")
            e["start"] = e["start"].replace("2026", "2013").replace("2025", "2012")
        f["facts"]["us-gaap"]["PaymentsToAcquireProductiveAssets"] = {"units": {"USD": [
            {"start": s, "end": e, "val": v, "accn": "N", "form": fm, "filed": e}
            for s, e, v, fm in [("2025-01-01", "2025-12-31", 2e9, "10-K"),
                                ("2025-01-01", "2025-09-30", 1.5e9, "10-Q"),
                                ("2026-01-01", "2026-09-30", 1.6e9, "10-Q")]]}}
        self.assertIsNone(ft.ttm(f, "PaymentsToAcquirePropertyPlantAndEquipment"))
        got = ft.first_ttm(f, "PaymentsToAcquirePropertyPlantAndEquipment",
                           "PaymentsToAcquireProductiveAssets")
        self.assertTrue(got.label.startswith("PaymentsToAcquireProductiveAssets"))

    def test_debt_never_double_counts(self):
        extra = dict([_inst("LongTermDebtNoncurrent", [(BS, 7e9, "A-Q3", "10-Q")]),
                      _inst("LongTermDebtCurrent", [(BS, 1e9, "A-Q3", "10-Q")]),
                      _inst("CommercialPaper", [(BS, 0.5e9, "A-Q3", "10-Q")])])
        debt, parts = ft.total_debt(make_facts(extra), BS)
        # LongTermDebt (8B, a total) + CP; never also the 7B + 1B parts
        self.assertAlmostEqual(debt.value, 8.5e9)
        self.assertEqual({p.label for p in parts}, {"LongTermDebt", "CommercialPaper"})

    def test_zero_cover_share_rows_fall_back(self):
        f = make_facts(unit_shares=0)
        f["facts"]["us-gaap"]["WeightedAverageNumberOfDilutedSharesOutstanding"] = {"units": {
            "shares": [{"start": "2026-07-01", "end": BS, "val": 3e8, "accn": "A-Q3",
                        "form": "10-Q", "filed": "x"}]}}
        self.assertEqual(ft.shares_outstanding(f).value, 3e8)


class TestModels(unittest.TestCase):
    def test_dcf_is_fully_traced_and_uses_median_fcf(self):
        price = ft.Fact("X close", 40.0, "market:yahoo:2026-12-21")
        m = ft.model_dcf("PG", "staples", make_facts(), price)
        self.assertEqual(m.status, "OK", m.notes)
        self.assertEqual(ft.untraced(m.facts), [])
        base = next(f for f in m.facts if f.label == "Owner cash flow (base)")
        # FY23 4.0, FY24 4.5, FY25 5.0, TTM 6.5-1.1=5.4 -> median 4.75 (no stock-pay tag)
        self.assertAlmostEqual(base.value, 4.75e9)
        self.assertTrue(any("No stock-based pay tag" in n for n in m.notes))
        self.assertTrue(any(f.is_judgment for f in m.facts))
        self.assertIsNotNone(m.growth_hist)

    def test_dcf_values_cash_after_stock_pay(self):
        """B13 (2026-12-27): Adobe's automatic value was $498 vs the $298
        case, ~$113 of it from valuing FCF before ~$2.0B of stock pay."""
        price = ft.Fact("X close", 40.0, "market:yahoo:2026-12-21")
        sbc = dict([_flow("ShareBasedCompensation", [
            ("2023-01-01", "2023-12-31", 1e9, "A-K23", "10-K"),
            ("2024-01-01", "2024-12-31", 1e9, "A-K24", "10-K"),
            ("2025-01-01", "2025-12-31", 1e9, "A-K", "10-K"),
            ("2025-01-01", "2025-09-30", 0.75e9, "A-Q3", "10-Q"),
            ("2026-01-01", "2026-09-30", 0.75e9, "A-Q3", "10-Q")])])
        plain = ft.model_dcf("PG", "staples", make_facts(), price)
        paid = ft.model_dcf("PG", "staples", make_facts(extra=sbc), price)
        self.assertEqual(paid.status, "OK", paid.notes)
        self.assertEqual(ft.untraced(paid.facts), [])
        base = next(f for f in paid.facts if f.label == "Owner cash flow (base)")
        self.assertAlmostEqual(base.value, 3.75e9)          # 4.75 - 1.0
        self.assertLess(paid.value_per_share, plain.value_per_share * 0.85)

    def test_missing_input_means_no_call(self):
        f = make_facts()
        del f["facts"]["us-gaap"]["CashAndCashEquivalentsAtCarryingValue"]
        m = ft.model_dcf("PG", "staples", f, ft.Fact("p", 40.0, "market:yahoo:2026-12-21"))
        self.assertEqual(m.status, "NO_DATA")

    def test_debt_free_company_is_modelled_with_zero_debt(self):
        # CRUS and STRA file no borrowing tag at all: that is zero debt, a
        # judgment the reviewer sees, not "missing" (which made no call).
        f = make_facts()
        del f["facts"]["us-gaap"]["LongTermDebt"]
        m = ft.model_dcf("CRUS", "staples", f, ft.Fact("p", 40.0, "market:yahoo:2026-12-21"))
        self.assertEqual(m.status, "OK", m.notes)
        debt = [x for x in m.facts if x.label == "Total debt"]
        self.assertTrue(debt and debt[0].value == 0 and debt[0].is_judgment)

    def test_debt_repaid_over_a_year_ago_counts_as_zero(self):
        # STRA: $61M LongTermDebtNoncurrent last filed mid-2024, then dropped.
        f = make_facts({"LongTermDebtNoncurrent": [{"end": "2024-06-30", "val": 61e6,
                        "accn": "S-Q", "form": "10-Q", "filed": "2024-07-30"}]})
        del f["facts"]["us-gaap"]["LongTermDebt"]
        m = ft.model_dcf("STRA", "staples", f, ft.Fact("p", 40.0, "market:yahoo:2026-12-21"))
        self.assertEqual(m.status, "OK", m.notes)
        debt = next(x for x in m.facts if x.label == "Total debt")
        self.assertIn("2024-06-30", debt.source)

    def test_unrecognised_debt_tag_still_fails_closed(self):
        # A nonzero LineOfCredit alone matches no DEBT_SETS combination; the
        # debt is real, so guessing 0 would overstate value. No call.
        f = make_facts({"LineOfCredit": [{"end": BS, "val": 3e9, "accn": "A-Q3",
                                          "form": "10-Q", "filed": BS}]})
        del f["facts"]["us-gaap"]["LongTermDebt"]
        m = ft.model_dcf("X", "staples", f, ft.Fact("p", 40.0, "market:yahoo:2026-12-21"))
        self.assertEqual(m.status, "NO_DATA")

    def test_mining_without_cited_inputs_makes_no_call(self):
        m = ft.model_mining_nav("NEM", make_facts(), ft.Fact("p", 100.0, "market:yahoo:d"),
                                ft.Fact("gold", 3700.0, "market:yahoo:d", "USD/oz"), inputs={})
        self.assertEqual(m.status, "NEEDS_INPUTS")

    def test_mining_nav_with_inputs(self):
        inp = {"NEM": {"reserves_oz": 10e6, "reserves_source": "S-K 1300 TRS p.12",
                       "production_oz_per_year": 1e6, "production_source": "10-K Item 2",
                       "aisc_per_oz": 1700.0, "aisc_source": "Q3 MD&A"}}
        m = ft.model_mining_nav("NEM", make_facts(), ft.Fact("p", 100.0, "market:yahoo:d"),
                                ft.Fact("gold", 3700.0, "market:yahoo:d", "USD/oz"), inputs=inp)
        self.assertEqual(m.status, "OK")
        self.assertEqual(ft.untraced(m.facts), [])
        # 10 years x 1Moz x $2000 x 0.7 = $1.4B/yr, PV at 5% ~ $11.1B; -8B debt +2B cash
        self.assertAlmostEqual(m.value_per_share, (11.13e9 - 6e9) / 1e9, delta=0.2)


class TestVerdicts(unittest.TestCase):
    def test_relative_to_peers(self):
        self.assertEqual(ft.verdict_for(0.10, -0.30), "BUY")     # cheap vs peers
        self.assertEqual(ft.verdict_for(0.10, None), "PASS")     # absolute fallback
        self.assertEqual(ft.verdict_for(-0.40, -0.10), "AVOID")
        self.assertEqual(ft.verdict_for(None, 0.0), "NONE")

    def _call(self, price, growth_hist=0.04, sector="defense"):
        return {"ticker": "GD", "sector": sector, "price": price, "growth_hist": growth_hist}

    def test_factset_values_cash_after_stock_pay(self):
        today = date(2026, 12, 23)
        base = {"date": "2026-12-23", "fy2": "2027", "fcf_per_share_fy2": 18.07, "page": "p"}
        r = ft.factset_confirm(self._call(375.0, 0.05), {"GD": base}, today)
        self.assertEqual(r["status"], "NEEDS_FACTSET")
        self.assertIn("sbc_per_share_fy2", r["why"])
        v0 = ft.factset_confirm(self._call(375.0, 0.05),
                                {"GD": dict(base, sbc_per_share_fy2=0)}, today)["value_per_share"]
        v2 = ft.factset_confirm(self._call(375.0, 0.05),
                                {"GD": dict(base, sbc_per_share_fy2=2.0)}, today)["value_per_share"]
        self.assertAlmostEqual(v2 / v0, (18.07 - 2.0) / 18.07, places=6)

    def test_factset_statuses(self):
        today = date(2026, 12, 23)
        e = {"GD": {"date": "2026-12-23", "fy2": "2027", "fcf_per_share_fy2": 18.07,
                    "sbc_per_share_fy2": 0, "page": "p/GD-US"}}
        self.assertEqual(ft.factset_confirm(self._call(375.0), {}, today)["status"], "NEEDS_FACTSET")
        stale = {"GD": dict(e["GD"], date="2026-11-01")}
        self.assertEqual(ft.factset_confirm(self._call(375.0), stale, today)["status"],
                         "NEEDS_FACTSET")
        # GD on 2026-12-23: consensus says it is NOT cheap
        r = ft.factset_confirm(self._call(375.0, 0.05), e, today)
        self.assertEqual(r["status"], "NOT_CONFIRMED")
        self.assertAlmostEqual(r["value_per_share"], 345.2, delta=0.5)
        self.assertTrue(r["all_traced"])
        # 15%+ cheap and the market still prices growth (not decline) -> CONFIRMED
        r = ft.factset_confirm(self._call(290.0, 0.05), e, today)
        self.assertEqual(r["status"], "CONFIRMED", r)
        self.assertGreater(r["implied_growth"], ft.STAGE2_GROWTH_FLOOR)
        # Cheap only because the market prices steady decline -> CONTRARIAN
        r = ft.factset_confirm(self._call(150.0, 0.05), e, today)
        self.assertEqual(r["status"], "CONTRARIAN", r)


class TestPipeline(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.patches = [mock.patch.object(ft, "BASE_DIR", d),
                        mock.patch.object(ft, "CALLS_PATH", d / "calls.json"),
                        mock.patch.object(ft, "PROPOSALS_PATH", d / "props.json"),
                        mock.patch.object(ft, "WRITEUP_DIR", d / "w"),
                        mock.patch.object(ft, "FE_APPROVED_PATH", d / "fe.json"),
                        mock.patch.object(ft, "FUNNEL_PATH", d / "funnel.json"),
                        mock.patch.object(ft, "board_checks", lambda c: []),
                        mock.patch.object(ft, "THESES_PATH", d / "theses.json")]
        for p in self.patches:
            p.start()
        self.today = date(2026, 12, 23)
        days = [(self.today - timedelta(days=i)).isoformat() for i in range(1, 8)]
        self.prices = {t: {d: 10.0 for d in days} for t in ("PG", "KO", "PEP", "CL", "KMB")}

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def test_screen_buy_without_factset_is_pass_and_no_proposal(self):
        out = ft.run_batch(["PG", "KO", "PEP", "CL", "KMB"], today=self.today,
                           facts_fn=lambda t: make_facts(), closes_fn=closes_stub(self.prices),
                           factset_entries={})
        self.assertTrue(all(c["status"] == "OK" for c in out), [c["notes"] for c in out])
        # identical companies at $10 are deeply cheap in absolute terms, but
        # identical to each other, so relative verdicts are all PASS
        self.assertEqual({c["verdict"] for c in out}, {"PASS"})
        calls = json.loads(ft.CALLS_PATH.read_text())
        self.assertEqual(len(calls), 5)
        self.assertNotIn("_markdown", calls[0])
        self.assertEqual(json.loads(ft.PROPOSALS_PATH.read_text()), [])
        self.assertTrue((ft.BASE_DIR / calls[0]["writeup"]).exists())

    def test_same_day_rerun_replaces_the_call(self):
        c = {"ticker": "KO", "date": "2026-12-23", "verdict": "PASS"}
        ft.record([(dict(c), None, None)])
        ft.record([(dict(c, verdict="AVOID"), None, None)])
        calls = json.loads(ft.CALLS_PATH.read_text())
        self.assertEqual([x["verdict"] for x in calls], ["AVOID"])

    def test_failed_checks_block_the_proposal(self):
        with mock.patch.object(ft, "board_checks", lambda c: ["Piotroski 2 is weak"]):
            ft.record([({"ticker": "KO", "date": "2026-12-23", "verdict": "BUY", "price": 60.0,
                         "sector": "staples", "value_per_share": 80.0, "upside": 0.33}, None, None)])
        p = json.loads(ft.PROPOSALS_PATH.read_text())[0]
        self.assertEqual(p["status"], "blocked_by_checks")
        self.assertEqual(p["board_checks"], ["Piotroski 2 is weak"])

    def test_confirmed_buy_goes_to_jack_not_to_a_broker(self):
        cheap = dict(self.prices)
        cheap["PG"] = {d: 2.0 for d in self.prices["PG"]}
        for t in ("KO", "PEP", "CL", "KMB"):
            cheap[t] = {d: 60.0 for d in self.prices[t]}
        # 0.13 FCF/share at $2: about 15-20% cheap without assuming decline
        fs = {"PG": {"date": "2026-12-23", "fy2": "2027", "fcf_per_share_fy2": 0.13,
                     "sbc_per_share_fy2": 0, "page": "p/PG-US"}}
        run = lambda: ft.run_batch(["PG", "KO", "PEP", "CL", "KMB"], today=self.today,
                                   facts_fn=lambda t: make_facts(), closes_fn=closes_stub(cheap),
                                   factset_entries=fs)
        # Jack, 2026-12-26: no BUY without a written case and kill criteria,
        # even when FactSet confirms.
        pg = next(c for c in run() if c["ticker"] == "PG")
        self.assertEqual(pg["factset"]["status"], "CONFIRMED", pg["factset"])
        self.assertEqual(pg["verdict"], "PASS")
        self.assertEqual(json.loads(ft.PROPOSALS_PATH.read_text() or "[]"), [])
        ft.THESES_PATH.write_text(json.dumps({"PG": {**TestContrarianThesis.T,
                                                     "date": self.today.isoformat()}}))
        pg = next(c for c in run() if c["ticker"] == "PG")
        self.assertEqual(pg["screen_verdict"], "BUY")
        self.assertEqual(pg["verdict"], "BUY")
        props = json.loads(ft.PROPOSALS_PATH.read_text())
        self.assertEqual([p["ticker"] for p in props], ["PG"])
        self.assertEqual(props[0]["status"], "awaiting_jack")
        self.assertEqual(props[0]["team"], "first_eagle")
        self.assertEqual(props[0]["kill_criteria"][0]["metric"], "Free cash flow (TTM)")

    def test_one_company_first_then_five(self):
        self.assertEqual(ft.monthly_n([]), 1)
        self.assertEqual(ft.monthly_n([{"status": "awaiting_jack"}]), 1)
        self.assertEqual(ft.monthly_n([{"status": "rejected_by_jack"}]), 5)

    def test_kill_hits(self):
        kc = TestContrarianThesis.T["kill_criteria"]
        hits, un = ft.kill_hits(kc, {"metrics": {"Free cash flow (TTM)": 3e8}})
        self.assertEqual(len(hits), 1)
        hits, un = ft.kill_hits(kc, {"date": "d", "metrics": {}})
        self.assertEqual((hits, len(un)), ([], 1))

    def _funnel(self):
        ft.FUNNEL_PATH.write_text(json.dumps({"survivors": [
            {"ticker": t, "sector": sec, "template": tpl, "lists": {"cloud": "35% below"}}
            for t, sec, tpl in (("AAA", "Industrials", "fe_other"), ("BBB", "Industrials", "fe_other"),
                                ("RRR", "Real Estate", "reits"), ("KO", "Consumer Staples", "fe_other"))]}))

    def test_funnel_replaces_the_four_sector_lists(self):
        self._funnel()
        due = ft.due_tickers([], self.today)
        self.assertEqual(sorted(due), ["AAA", "BBB", "KO", "RRR"])
        self.assertNotIn("PG", due, "the old fixed staples list is still the universe")
        self.assertEqual(ft.sector_of("AAA"), "fe_other")
        self.assertEqual(ft.sector_of("RRR"), "reits")
        self.assertEqual(ft.sector_of("KO"), "staples")       # template list still applies
        self.assertEqual(ft.benchmark_of("AAA", "fe_other"), "XLI")
        self.assertEqual(ft.peer_group_of("AAA", "fe_other"), "Industrials")

    def test_funnel_names_are_compared_within_their_sector_and_keep_tags(self):
        self._funnel()
        days = [(self.today - timedelta(days=i)).isoformat() for i in range(1, 8)]
        prices = {t: {d: 10.0 for d in days} for t in ("AAA", "BBB")}
        out = ft.run_batch(["AAA", "BBB"], today=self.today, facts_fn=lambda t: make_facts(),
                           closes_fn=closes_stub(prices), factset_entries={}, save=False)
        self.assertEqual({c["peer_group"] for c in out}, {"Industrials"})
        self.assertEqual({c["benchmark"] for c in out}, {"XLI"})
        self.assertEqual(out[0]["lists"], {"cloud": "35% below"})

    def test_due_tickers_skips_recent_and_includes_fe_candidates(self):
        ft.FE_APPROVED_PATH.write_text(json.dumps({"approved": [{"ticker": "EOG"}, {"ticker": "KO"}]}))
        calls = [{"ticker": "PG", "date": "2026-12-20"}]
        due = ft.due_tickers(calls, self.today)
        self.assertNotIn("PG", due)
        self.assertIn("EOG", due)                 # FE approval outside the 4 sectors
        self.assertEqual(due.count("KO"), 1)      # in staples already, not twice
        self.assertEqual(ft.sector_of("EOG"), "fe_other")


class TestBoardChecksOnProposals(unittest.TestCase):
    CALL = {"ticker": "KO", "price": 60.0, "value_per_share": 80.0}

    def test_checks_run_on_the_enriched_pick(self):
        seen = []
        def enrich(picks):
            seen.extend(picks)
            return [{**picks[0], "fraud_result": {"risk_level": "HIGH"}}]
        why = ft.board_checks(self.CALL, enrich=enrich)
        self.assertEqual(seen[0]["ticker"], "KO")
        self.assertIn("fraud watchdog HIGH", why)

    def test_checks_that_crash_are_a_reason_not_a_pass(self):
        def enrich(picks):
            raise RuntimeError("EDGAR down")
        why = ft.board_checks(self.CALL, enrich=enrich)
        self.assertEqual(len(why), 1)
        self.assertIn("could not run", why[0])


class TestContrarianThesis(unittest.TestCase):
    """A CONTRARIAN name had no way to receive its required thesis, so every
    deep-value name ended PASS (2026-12-23 dry run)."""
    T = {"date": "2026-12-20", "written_by": "reviewer",
         "why_market_wrong": "x" * 250, "evidence": "10-K p.40",
         "what_proves_it_wrong": "FCF below $5/share",
         "kill_criteria": [{"metric": "Free cash flow (TTM)", "op": "<", "value": 4e8,
                            "why": "margin thesis failed"}]}

    def test_usable_thesis(self):
        th, why = ft.thesis_for("CRUS", date(2026, 12, 23), {"CRUS": self.T})
        self.assertIsNotNone(th, why)

    def test_unusable_theses(self):
        d = date(2026, 12, 23)
        for bad, expect in [({}, "no written thesis"),
                            ({**self.T, "evidence": ""}, "missing evidence"),
                            ({**self.T, "date": "2026-10-01"}, "days old"),
                            ({**self.T, "why_market_wrong": "short"}, "under"),
                            ({**self.T, "kill_criteria": []}, "kill criteria"),
                            ({**self.T, "kill_criteria": [{"metric": "x", "op": "~",
                                                           "value": 1, "why": "y"}]}, "needs metric")]:
            th, why = ft.thesis_for("CRUS", d, {"CRUS": bad} if bad else {})
            self.assertIsNone(th)
            self.assertIn(expect, why)


class TestMonthly(unittest.TestCase):
    def _c(self, t, sec, up, fs=None, sv="PASS", d="2026-12-23"):
        c = {"ticker": t, "sector": sec, "upside": up, "status": "OK", "date": d,
             "screen_verdict": sv, "peer_median_upside": 0.0}
        if fs:
            c["factset"] = {"status": fs[0], "upside": fs[1]}
        return c

    def test_picks_five_confirmed_first_two_per_sector_no_avoids(self):
        calls = [self._c("A", "defense", 0.1, ("NOT_CONFIRMED", 0.13)),
                 self._c("B", "defense", 0.3, ("CONFIRMED", 0.2)),
                 self._c("C", "defense", 0.2, ("CONTRARIAN", 0.8)),
                 self._c("D", "defense", 0.5),
                 self._c("E", "reits", 0.4, sv="AVOID"),
                 self._c("F", "reits", 0.1, ("CONTRARIAN", 0.5)),
                 self._c("G", "staples", 0.05), self._c("H", "mining", -0.01),
                 self._c("I", "staples", 0.02, d="2026-11-01")]
        got = [c["ticker"] for c in ft.select_monthly(calls, date(2026, 12, 23))]
        self.assertEqual(got, ["B", "C", "F", "G", "I"])
        got = [c["ticker"] for c in ft.select_monthly(calls, date(2026, 12, 23),
                                                       modeled={"B": "2026-12-01"})]
        self.assertNotIn("B", got)

    def test_writeup_lists_thesis_break_exits(self):
        self.assertTrue(all(s.get("kill_criteria") for s in ft.SECTORS.values()))


class TestScoring(unittest.TestCase):
    def test_score_starts_the_close_after_the_call(self):
        days = [(date(2026, 1, 1) + timedelta(days=i)).isoformat() for i in range(100)]
        stock = {d: 100.0 * (1.01 ** i) for i, d in enumerate(days)}
        etf = {d: 100.0 for d in days}
        calls = [{"ticker": "AAA", "benchmark": "XLP", "date": days[0], "verdict": "BUY",
                  "upside": 0.2, "scores": {}}]
        n = ft.score_calls(calls, closes_stub({"AAA": stock, "XLP": etf}), date(2026, 6, 1))
        self.assertEqual(n, 2)
        s20 = calls[0]["scores"]["20"]
        self.assertEqual(s20["from"], days[1])
        self.assertAlmostEqual(s20["excess"], 1.01 ** 20 - 1, places=6)

    def test_scoreboard_counts_every_call(self):
        calls = [{"verdict": v, "upside": u, "scores": {"20": {"excess": x}}}
                 for v, u, x in [("BUY", 0.3, 0.05), ("AVOID", -0.3, -0.04), ("PASS", 0.0, 0.01),
                                 ("PASS", 0.05, -0.02)]]
        sb = ft.scoreboard(calls, 20)
        self.assertEqual(sb["n_scored"], 4)
        self.assertAlmostEqual(sb["buy_minus_avoid"], 0.09)
        self.assertEqual(sb["by_verdict"]["AVOID"]["hit_rate"], 1.0)
        self.assertFalse(sb["enough_to_judge"])
        self.assertGreater(sb["rank_ic"], 0)


class TestUnknownTickerDoesNotSinkTheBatch(unittest.TestCase):
    def test_name_outside_universe_is_an_error_row(self):
        with mock.patch.object(ft, "funnel_rows", lambda: {}), \
             mock.patch.object(ft, "fe_candidates", lambda: set()):
            out = ft.run_batch(["ZZZNOTREAL"], save=False, factset_entries={})
        self.assertEqual(out[0]["status"], "ERROR")
        self.assertIn("not in the trial universe", out[0]["notes"][0])


class TestSplitAfterTheShareCount(unittest.TestCase):
    """open-bugs I13 (2026-12-27). The share count is the 10-Q cover page;
    prices are Yahoo's split-adjusted closes. After a 2:1 split between the
    cover date and today, value per share was the whole company over the
    PRE-split count, against a POST-split price: upside doubled, a false BUY."""

    def _call(self, price, splits):
        today = date(2026, 12, 23)
        days = [(today - timedelta(days=i)).isoformat() for i in range(1, 8)]
        c, m, _ = ft.evaluate("PG", facts_fn=lambda t: make_facts(),
                              closes_fn=closes_stub({"PG": {d: price for d in days}}),
                              today=today, splits_fn=lambda t: splits)
        return c

    def test_a_split_after_the_cover_date_does_not_double_the_upside(self):
        before = self._call(10.0, {})
        after = self._call(5.0, {"2026-11-15": 2.0})
        self.assertEqual(after["status"], "OK", after["notes"])
        self.assertAlmostEqual(after["value_per_share"], before["value_per_share"] / 2, places=6)
        self.assertAlmostEqual(after["upside"], before["upside"], places=6)
        self.assertTrue(any("split" in n.lower() for n in after["notes"]))

    def test_a_split_before_the_cover_date_changes_nothing(self):
        # Already in the reported count.
        a = self._call(10.0, {})
        b = self._call(10.0, {"2026-06-01": 2.0})
        self.assertAlmostEqual(a["value_per_share"], b["value_per_share"], places=6)

    def test_unreadable_split_history_is_said_not_guessed(self):
        def boom(t):
            raise RuntimeError("yahoo down")
        today = date(2026, 12, 23)
        days = [(today - timedelta(days=i)).isoformat() for i in range(1, 8)]
        c, m, _ = ft.evaluate("PG", facts_fn=lambda t: make_facts(),
                              closes_fn=closes_stub({"PG": {d: 10.0 for d in days}}),
                              today=today, splits_fn=boom)
        self.assertEqual(c["status"], "CHECK_DATA")


class TestHandBuiltValueTravels(unittest.TestCase):
    def test_thesis_model_value_reaches_the_call(self):
        th = {"date": "2026-12-26", "written_by": "x", "why_market_wrong": "w" * 210,
              "evidence": "e", "what_proves_it_wrong": "p",
              "kill_criteria": [{"metric": "price", "op": "<", "value": 1, "why": "y"}],
              "model_value_per_share": 298.0}
        src = open(ft.__file__).read()
        self.assertIn('"model_value_per_share": c.get("model_value_per_share")', src)
        self.assertIn('th.get("model_value_per_share")', src)
        t, why = ft.thesis_for("ADBE", date(2026, 12, 27), {"ADBE": th})
        self.assertEqual(why, "")
        self.assertEqual(t["model_value_per_share"], 298.0)


class TestStaleBuyIsWithdrawn(unittest.TestCase):
    """B19 (2026-12-29): the Dec 27 ADBE BUY stayed awaiting_jack after the
    Dec 29 rerun said PASS ("already broken on entry"): record() only added
    BUYs, never took one back, so Jack could approve a case the code itself
    no longer backs. A later non-BUY call withdraws older open proposals."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.p = [mock.patch.object(ft, "CALLS_PATH", d / "calls.json"),
                  mock.patch.object(ft, "PROPOSALS_PATH", d / "props.json")]
        for x in self.p:
            x.start()
        ft.PROPOSALS_PATH.write_text(json.dumps([
            {"ticker": "ADBE", "date": "2026-12-27", "status": "awaiting_jack"},
            {"ticker": "ADBE", "date": "2026-12-20", "status": "approved"},
            {"ticker": "DECK", "date": "2026-12-27", "status": "awaiting_jack"}]))

    def tearDown(self):
        for x in self.p:
            x.stop()
        self.tmp.cleanup()

    def _rec(self, verdict, notes=()):
        c = {"ticker": "ADBE", "date": "2026-12-29", "verdict": verdict, "price": 205.0,
             "sector": "fe_other", "value_per_share": 391.0, "upside": 0.9}
        ft.record([(c, ft.Model(notes=list(notes)), None)])
        return {(r["ticker"], r["date"]): r for r in json.loads(ft.PROPOSALS_PATH.read_text())}

    def test_pass_withdraws_the_open_buy_only(self):
        p = self._rec("PASS", ["Thesis already broken on entry: x"])
        self.assertEqual(p[("ADBE", "2026-12-27")]["status"], "withdrawn")
        self.assertIn("PASS", p[("ADBE", "2026-12-27")]["withdrawn_why"])
        self.assertIn("already broken", p[("ADBE", "2026-12-27")]["withdrawn_why"])
        self.assertEqual(p[("ADBE", "2026-12-20")]["status"], "approved")   # Jack's, untouched
        self.assertEqual(p[("DECK", "2026-12-27")]["status"], "awaiting_jack")

    def test_a_new_buy_supersedes_the_older_one(self):
        with mock.patch.object(ft, "board_checks", return_value=[]):
            p = self._rec("BUY")
        self.assertEqual(p[("ADBE", "2026-12-27")]["status"], "superseded")
        self.assertEqual(p[("ADBE", "2026-12-29")]["status"], "awaiting_jack")


class TestCautiousValueShown(unittest.TestCase):
    """2026-12-27: the automatic value grows owner cash at up to 8% a year at a
    9% discount rate; ADBE showed $391 against a $276 hand-built case. A
    backtest (audit/fe-model-settings) found no ranking gain from cautious
    settings, so the ranking stays; every write-up now ALSO shows the value at
    growth capped at 4%, 10% discount, 2% long-run, so nobody quotes the
    generous figure as the value."""

    def test_cautious_value_is_computed_and_lower(self):
        today = date(2026, 12, 23)
        days = [(today - timedelta(days=i)).isoformat() for i in range(1, 8)]
        c, m, _ = ft.evaluate("PG", facts_fn=lambda t: make_facts(),
                              closes_fn=closes_stub({"PG": {d: 10.0 for d in days}}),
                              today=today, splits_fn=lambda t: {})
        f = {x.label: x.value for x in m.facts}
        g = max(0.0, min(f["Revenue growth, 3-yr CAGR"], ft.CAUTIOUS_GROWTH_CAP))
        want = (ft._dcf_equity(f["Owner cash flow (base)"], g, ft.CAUTIOUS_DISCOUNT,
                               ft.CAUTIOUS_TERMINAL)
                + f["Equity value"] - f["Enterprise value (DCF)"]) / (f["Equity value"] / f["Value per share"])
        self.assertAlmostEqual(c["cautious_value_per_share"], want, places=6)
        self.assertLessEqual(c["cautious_value_per_share"], c["value_per_share"])
        self.assertEqual(c["n_untraced"], 0)
        self.assertTrue(any("Cautious value" in n for n in m.notes))

    def test_proposal_carries_it(self):
        src = open(ft.__file__).read()
        self.assertIn('"cautious_value_per_share": c.get("cautious_value_per_share")', src)


class TestThesisMustHoldOnEntry(unittest.TestCase):
    """B18 (2026-12-27): ADBE's write-up said BUY while its own "Shares
    outstanding > 386M" kill criterion already fired (SEC count 389.2M), so
    fe_executor --exits would sell on its first check after the buy. A thesis
    whose sell trigger is already hit, or whose hand-built value is below the
    price, is not a BUY."""

    def _run(self, kc, mv=None):
        th = {"date": "2026-12-27", "written_by": "x", "why_market_wrong": "w" * 210,
              "evidence": "e", "what_proves_it_wrong": "p", "kill_criteria": kc}
        if mv is not None:
            th["model_value_per_share"] = mv
        c = {"ticker": "ADBE", "sector": "fe_other", "price": 209.3, "upside": 0.87,
             "metrics": {"Shares outstanding": 389.2e6}}
        m = ft.Model(value_per_share=391.5)
        with mock.patch.object(ft, "factset_confirm", return_value={"status": "CONTRARIAN"}), \
             mock.patch.object(ft, "thesis_for", return_value=(th, "")):
            ft.finalize([(c, m, None)], [], date(2026, 12, 27), {})
        return c, m

    def test_kill_already_hit_is_not_a_buy(self):
        c, m = self._run([{"metric": "Shares outstanding", "op": ">", "value": 386e6, "why": "y"}])
        self.assertEqual(c["verdict"], "PASS")
        self.assertTrue(any("already" in n for n in m.notes))

    def test_hand_built_value_below_price_is_not_a_buy(self):
        c, m = self._run([{"metric": "Shares outstanding", "op": ">", "value": 400e6, "why": "y"}], mv=180.0)
        self.assertEqual(c["verdict"], "PASS")

    def test_intact_thesis_stays_a_buy(self):
        c, m = self._run([{"metric": "Shares outstanding", "op": ">", "value": 389.5e6, "why": "y"}], mv=276.0)
        self.assertEqual(c["verdict"], "BUY")


if __name__ == "__main__":
    unittest.main()
