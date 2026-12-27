#!/usr/bin/env python3
"""fe_funnel: exclusions, the quality gate (fails closed), cheapest third per
sector, list tagging, Form 4 / 13F parsing, and the final-five rules.
No network.  Run: python3 test_fe_funnel.py"""
import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

import fe_funnel as F


def row(t, sector="Industrials", ey=0.08, fcfy=0.06, roc=0.3, lists=None, **kw):
    r = dict(ticker=t, cik=hash(t) % 10**7, name=f"{t} Inc", sic=3500, sector=sector,
             template="fe_other", price=50.0, high_52w=60.0, drawdown=1 - 50 / 60,
             ey=ey, fcfy=fcfy, roc=roc, ebitda=1e9, nd_ebitda=1.0, fcf_pos_years=5,
             cash_roc_5y=0.2, lists=lists or {}, why_cheap="", factset={})
    r.update(kw)
    return r


class TestExclusions(unittest.TestCase):
    def test_banks_insurers_spacs_biotech_out(self):
        self.assertIn("bank", F.excluded(6022, 5e9, 1e9))
        self.assertIn("insurer", F.excluded(6331, 5e9, 1e9))
        self.assertIn("blank", F.excluded(6770, 0, 0))
        self.assertIn("biotech", F.excluded(2836, 5e9, 1e9))
        self.assertIn("biotech", F.excluded(2834, 2e8, -1e8))
        self.assertIsNone(F.excluded(2834, 50e9, 10e9))         # big pharma stays
        self.assertIsNone(F.excluded(6798, 1e9, 3e8))           # REITs stay
        self.assertIsNotNone(F.excluded(None, 1e9, 1e8))         # unknown fails closed

    def test_sectors_and_templates(self):
        self.assertEqual(F.sector_for_sic(1311), "Energy")
        self.assertEqual(F.sector_for_sic(2000), "Consumer Staples")
        self.assertEqual(F.sector_for_sic(7372), "Technology")
        self.assertEqual(F.sector_for_sic(3721), "Industrials")
        self.assertEqual(F.sector_for_sic(6798), "Real Estate")
        self.assertEqual(F.sector_for_sic(3021), "Consumer Discretionary")   # DECK
        self.assertEqual(F.sector_for_sic(8200), "Consumer Discretionary")   # schools
        self.assertEqual(F.sector_for_sic(7311), "Communication")            # ad agencies
        self.assertEqual(F.template_for(6798), "reits")
        self.assertEqual(F.template_for(1040), "mining")
        self.assertEqual(F.template_for(3721), "fe_other")


class TestMetricsAndGate(unittest.TestCase):
    def _f(self, fcfs, ebit=100.0, da=20.0):
        yrs = {2021 + i: {"revenue": 1000.0, "ebit": ebit, "da": da, "fcf": v, "ni": 60.0}
               for i, v in enumerate(fcfs)}
        return {"years": yrs, "assets": 1500.0, "cur_liab": 200.0, "cash": 100.0,
                "debt": 300.0, "shares": 10.0}

    def test_metrics(self):
        m = F.metrics(self._f([50, 60, 70, 80, 90]), price=100.0, sic=3500)
        self.assertAlmostEqual(m["market_cap"], 1000.0)
        self.assertAlmostEqual(m["ev"], 1200.0)
        self.assertAlmostEqual(m["ey"], 100 / 1200)
        self.assertAlmostEqual(m["fcfy"], 0.09)
        self.assertAlmostEqual(m["roc"], 100 / 1200)
        self.assertAlmostEqual(m["nd_ebitda"], 200 / 120)
        self.assertEqual(m["fcf_pos_years"], 5)

    def test_gate_fails_closed(self):
        ok = F.metrics(self._f([50, 60, 70, 80, 90]), 100.0, 3500)
        self.assertEqual(F.quality_gate(ok, median_roc=0.05, is_reit=False), [])
        bad_fcf = F.metrics(self._f([50, -1, -1, 80, 90]), 100.0, 3500)
        self.assertTrue(F.quality_gate(bad_fcf, 0.05, False))
        missing = F.metrics(self._f([50, None, None, None, 90]), 100.0, 3500)
        self.assertTrue(F.quality_gate(missing, 0.05, False))
        self.assertTrue(F.quality_gate(ok, median_roc=0.5, is_reit=False))   # ROC too low
        levered = dict(ok, nd_ebitda=3.5)
        self.assertTrue(F.quality_gate(levered, 0.05, False))
        self.assertEqual(F.quality_gate(dict(levered, roc=None), 0.05, True), [])  # REIT 7x, no ROC

    def test_scores_gate(self):
        self.assertEqual(F.scores_gate({"piotroski": {"score": 6}, "altman": {"zone": "SAFE"}}), [])
        self.assertTrue(F.scores_gate(None))
        self.assertTrue(F.scores_gate({"piotroski": {"score": 4}, "altman": {"zone": "SAFE"}}))
        self.assertTrue(F.scores_gate({"piotroski": {"error": "x"}, "altman": {"zone": "SAFE"}}))
        self.assertTrue(F.scores_gate({"piotroski": {"score": 7}, "altman": {"zone": "ERROR"}}))
        self.assertTrue(F.scores_gate({"piotroski": {"score": 7}, "altman": {"zone": "DISTRESS"}}))


class TestTagFallbacks(unittest.TestCase):
    """G1 (2026-12-26): CAT/DOW/FCX file no NetIncomeLoss, DUK/HRL use other
    revenue tags; one tag per concept left them blank."""

    def test_fallback_tags_fill_the_year(self):
        cik, p, inst = 18230, "CY2025", "CY2025Q4I"
        fr = {"ProfitLoss": {p: {cik: 9.0}},
              "RegulatedAndUnregulatedOperatingRevenue": {p: {cik: 100.0}},
              "DebtLongtermAndShorttermCombinedAmount": {inst: {cik: 40.0}},
              "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents": {inst: {cik: 5.0}}}
        f = F.fundamentals(fr, cik, [2025], inst, [])
        self.assertEqual(f["years"][2025]["ni"], 9.0)
        self.assertEqual(f["years"][2025]["revenue"], 100.0)
        self.assertEqual((f["debt"], f["cash"], f["debt_reported"]), (40.0, 5.0, True))

    def test_unreported_debt_is_flagged(self):
        f = F.fundamentals({}, 1, [2025], "CY2025Q4I", [])
        self.assertFalse(f["debt_reported"])


class TestBalanceSheetIsTheLatestQuarter(unittest.TestCase):
    """B16 (2026-12-27): the screen read cash and debt only from the Dec 31
    frame of LAST year. In Dec 2026 that is a year old: DECK showed $2.09B
    net cash (its holiday-quarter high, Dec 2025) against $1.21B at Sep 30
    2026, while shares came from the latest quarter. Balance-sheet items must
    come from the newest quarter the company filed, all from the same one."""

    def test_newest_quarter_wins_and_items_come_from_one_period(self):
        cik, q3, q4 = 910521, "CY2026Q3I", "CY2025Q4I"
        fr = {"CashAndCashEquivalentsAtCarryingValue": {q3: {cik: 1.21e9}, q4: {cik: 2.09e9}},
              "Assets": {q3: {cik: 4.0e9}, q4: {cik: 4.5e9}},
              "LiabilitiesCurrent": {q3: {cik: 1.0e9}, q4: {cik: 1.3e9}}}
        f = F.fundamentals(fr, cik, [2025], [q3, q4], [])
        self.assertEqual((f["cash"], f["assets"], f["cur_liab"]), (1.21e9, 4.0e9, 1.0e9))
        self.assertEqual(f["balance_period"], q3)

    def test_debt_missing_in_new_quarter_falls_back_to_older_not_zero(self):
        # A 10-Q that tags debt under a tag we don't read must not turn
        # a leveraged company debt-free: keep the older reported debt.
        cik, q3, q4 = 7, "CY2026Q3I", "CY2025Q4I"
        fr = {"CashAndCashEquivalentsAtCarryingValue": {q3: {cik: 1.0}, q4: {cik: 2.0}},
              "LongTermDebt": {q4: {cik: 50.0}}}
        f = F.fundamentals(fr, cik, [2025], [q3, q4], [])
        self.assertEqual((f["cash"], f["debt"], f["debt_reported"]), (1.0, 50.0, True))

    def test_build_asks_for_recent_quarters_first(self):
        self.assertEqual(F.balance_periods(date(2026, 12, 27)),
                         ["CY2026Q4I", "CY2026Q3I", "CY2026Q2I", "CY2026Q1I", "CY2025Q4I"])


class TestCapexFallbackTags(unittest.TestCase):
    """B17 (2026-12-27): the screen read capex only from
    PaymentsToAcquirePropertyPlantAndEquipment. LOPE tags it
    PaymentsToAcquireProductiveAssets, so its free cash flow was operating
    cash flow with no capex taken off, which pushed it up the ranking."""

    def test_productive_assets_tag_is_capex(self):
        cik, p = 1434588, "CY2025"
        fr = {"NetCashProvidedByUsedInOperatingActivities": {p: {cik: 273.5}},
              "PaymentsToAcquireProductiveAssets": {p: {cik: 34.8}}}
        f = F.fundamentals(fr, cik, [2025], ["CY2025Q4I"], [])
        self.assertAlmostEqual(f["years"][2025]["fcf"], 238.7)


class TestCikMap(unittest.TestCase):
    def test_first_listing_wins_and_stale_map_is_rebuilt(self):
        import os
        import time
        import fe_edgar_fundamentals as E
        tmp = Path(tempfile.mkdtemp())
        (tmp / "fe_cik_map.json").write_text(json.dumps({"DOW": "0000029915"}))
        old = time.time() - 40 * 86400
        os.utime(tmp / "fe_cik_map.json", (old, old))
        payload = json.dumps({"0": {"ticker": "DOW", "cik_str": 1751788},
                              "1": {"ticker": "EQX", "cik_str": 1},
                              "2": {"ticker": "EQX", "cik_str": 2}}).encode()

        class R:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return payload
        with mock.patch.object(E, "DATA_DIR", tmp), mock.patch.object(E, "_TICKER_CIK_CACHE", {}), \
                mock.patch("urllib.request.urlopen", lambda *a, **k: R()):
            self.assertEqual(E._get_cik("DOW"), "0001751788")
            self.assertEqual(E._get_cik("EQX"), "0000000001")


class TestCheapThird(unittest.TestCase):
    def test_within_each_sector(self):
        rows = [row(f"I{i}", "Industrials", ey=0.02 * i, fcfy=0.02 * i) for i in range(1, 7)]
        rows += [row(f"U{i}", "Utilities", ey=0.01 * i, fcfy=0.01 * i) for i in range(1, 4)]
        keep = {r["ticker"] for r in F.cheap_third(rows)}
        # 2 of 6 industrials, 1 of 3 utilities: a cheap sector can't crowd out
        self.assertEqual(keep, {"I6", "I5", "U3"})

    def test_missing_cheapness_is_dropped(self):
        self.assertEqual(F.cheap_third([row("X", ey=None)]), [])


class TestParsing(unittest.TestCase):
    FORM4 = """<SEC-DOCUMENT><XML><ownershipDocument>
      <reportingOwner><reportingOwnerId><rptOwnerName>Doe Jane</rptOwnerName></reportingOwnerId>
      <reportingOwnerRelationship><isDirector>1</isDirector></reportingOwnerRelationship></reportingOwner>
      <nonDerivativeTable>
       <nonDerivativeTransaction><transactionDate><value>2026-12-10</value></transactionDate>
        <transactionCoding><transactionCode>P</transactionCode></transactionCoding>
        <transactionAmounts><transactionShares><value>1000</value></transactionShares>
        <transactionPricePerShare><value>50.5</value></transactionPricePerShare>
        <transactionAcquiredDisposedCode><value>A</value></transactionAcquiredDisposedCode></transactionAmounts>
       </nonDerivativeTransaction>
       <nonDerivativeTransaction><transactionDate><value>2026-12-11</value></transactionDate>
        <transactionCoding><transactionCode>S</transactionCode></transactionCoding>
        <transactionAmounts><transactionShares><value>9000</value></transactionShares>
        <transactionPricePerShare><value>51</value></transactionPricePerShare>
        <transactionAcquiredDisposedCode><value>D</value></transactionAcquiredDisposedCode></transactionAmounts>
       </nonDerivativeTransaction>
      </nonDerivativeTable></ownershipDocument></XML></SEC-DOCUMENT>"""

    def test_form4_open_market_buys_only(self):
        b = F.parse_form4(self.FORM4)
        self.assertEqual(b, [{"date": "2026-12-10", "owner": "Doe Jane", "usd": 50500}])

    def test_form4_ten_percent_holder_ignored(self):
        x = self.FORM4.replace("<isDirector>1</isDirector>", "<isTenPercentOwner>1</isTenPercentOwner>")
        self.assertEqual(F.parse_form4(x), [])

    def test_name_normalisation_matches_13f_issuer(self):
        self.assertEqual(F.norm_name("General Dynamics Corp"), F.norm_name("GENERAL DYNAMICS CORP"))
        self.assertEqual(F.norm_name("Johnson & Johnson"), F.norm_name("JOHNSON AND JOHNSON"))
        self.assertEqual(F.norm_name("Alphabet Inc. Class A"), F.norm_name("ALPHABET INC CL A"))

    def test_13f_new_and_increased_positions(self):
        old = {"111": {"name": "OLD CO", "shares": 100.0}, "222": {"name": "GROW CO", "shares": 100.0},
               "333": {"name": "FLAT CO", "shares": 100.0}}
        new = {"111": {"name": "OLD CO", "shares": 100.0}, "222": {"name": "GROW CO", "shares": 160.0},
               "333": {"name": "FLAT CO", "shares": 120.0}, "444": {"name": "NEW CO INC", "shares": 5.0}}
        sub = {"filings": {"recent": {"accessionNumber": ["a2", "a1"], "form": ["13F-HR", "13F-HR"]}}}
        with mock.patch.object(F, "sec_get", return_value=json.dumps(sub).encode()), \
             mock.patch.object(F, "_13f_holdings", side_effect=[new, old]):
            out = F.fund_new_positions({"Fund X": 1})
        self.assertEqual(set(out), {F.norm_name("GROW CO"), F.norm_name("NEW CO")})


class TestFinalFive(unittest.TestCase):
    def test_needs_a_note_caps_sectors_and_spans_three_lists(self):
        S = [row("A", "Energy", lists={"cloud": 1}, why_cheap="x", cheap_rank=0.99),
             row("B", "Energy", lists={"cloud": 1}, why_cheap="x", cheap_rank=0.98),
             row("C", "Energy", lists={"cloud": 1}, why_cheap="x", cheap_rank=0.97),
             row("D", "Materials", lists={"cloud": 1}, why_cheap="x", cheap_rank=0.96),
             row("E", "Materials", lists={"cloud": 1}, why_cheap="x", cheap_rank=0.95),
             row("F", "Utilities", lists={"cloud": 1}, why_cheap="x", cheap_rank=0.94),
             row("G", "Technology", lists={"insider": 1}, why_cheap="x", cheap_rank=0.50),
             row("H", "Health Care", lists={"wishlist": 1}, why_cheap="x", cheap_rank=0.40),
             row("I", "Industrials", lists={"insider": 1, "cloud": 1}, why_cheap="", cheap_rank=0.99)]
        picks = F.pick_final(S)
        t = [p["ticker"] for p in picks]
        self.assertEqual(len(t), 5)
        self.assertNotIn("C", t, "a third Energy name")
        self.assertNotIn("I", t, "picked without a why-cheap note")
        self.assertGreaterEqual(len({k for p in picks for k in p["lists"]}), 3)
        self.assertIn("G", t)
        self.assertIn("H", t)

    def test_two_list_names_come_first(self):
        S = [row("A", "Energy", lists={"cloud": 1}, why_cheap="x", cheap_rank=0.99),
             row("B", "Materials", lists={"cloud": 1, "insider": 1}, why_cheap="x", cheap_rank=0.10)]
        self.assertEqual(F.pick_final(S, n=1)[0]["ticker"], "B")

    def test_factset_gap_beats_screen_rank(self):
        S = [row("A", "Energy", lists={"cloud": 1}, why_cheap="x", cheap_rank=0.99,
                 factset={"upside": 0.05}),
             row("B", "Materials", lists={"cloud": 1}, why_cheap="x", cheap_rank=0.50,
                 factset={"upside": 0.30})]
        self.assertEqual(F.pick_final(S, n=1)[0]["ticker"], "B")


class TestBuildEndToEnd(unittest.TestCase):
    """build() with the network replaced: frames, tickers, SIC, prices, lists."""

    def test_funnel_counts_and_tags(self):
        tmp = Path(tempfile.mkdtemp())
        ciks = {1: ("GOOD", 3500), 2: ("BANK", 6022), 3: ("POOR", 3500), 4: ("TINY", 3500),
                5: ("DEAR", 3500), 6: ("CHEP", 3500)}
        frames = {}

        def put(concept, period, cik, v):
            frames.setdefault(f"{concept}_{period}", {})[cik] = v
        for cik in ciks:
            for y in range(2021, 2026):
                put("OperatingIncomeLoss", f"CY{y}", cik,
                    {1: 160.0, 3: 50.0, 5: 170.0, 6: 180.0}.get(cik, 100.0))
                put("Revenues", f"CY{y}", cik, 1000.0)
                put("NetCashProvidedByUsedInOperatingActivities", f"CY{y}", cik,
                    -10.0 if cik == 3 else 80.0)
                put("PaymentsToAcquirePropertyPlantAndEquipment", f"CY{y}", cik, 20.0)
            put("Assets", "CY2025Q4I", cik, 1500.0)
            put("LiabilitiesCurrent", "CY2025Q4I", cik, 200.0)
            put("CashAndCashEquivalentsAtCarryingValue", "CY2025Q4I", cik, 100.0)
            put("LongTermDebt", "CY2025Q4I", cik, 300.0)
            put("EntityCommonStockSharesOutstanding", "CY2026Q4I", cik, 1e7)

        def fake_get(url, cache=None, max_age_days=0):
            if "company_tickers_exchange" in url:
                return json.dumps({"fields": ["cik", "name", "ticker", "exchange"],
                                   "data": [[c, f"{t} Corp", t, "NYSE"] for c, (t, _) in ciks.items()]}).encode()
            if "/frames/" in url:
                parts = url.split("/")
                concept, period = parts[-3], parts[-1][:-5]
                d = frames.get(f"{concept}_{period}", {})
                return json.dumps({"data": [{"cik": c, "val": v} for c, v in d.items()]}).encode()
            raise AssertionError(url)

        prices = {"GOOD": 150.0, "BANK": 150.0, "POOR": 150.0, "TINY": 50.0, "DEAR": 900.0, "CHEP": 120.0}
        with mock.patch.object(F, "CACHE_DIR", tmp), \
             mock.patch.object(F, "sec_get", side_effect=fake_get), \
             mock.patch.object(F, "sic_codes", return_value={c: s for c, (_, s) in ciks.items()}):
            ws = F.build(date(2026, 12, 23),
                         prices_fn=lambda ts: {t: {"price": prices[t], "high_52w": 220.0,
                                                   "price_date": "2026-12-22"} for t in ts},
                         lists_fn=lambda c, d: {"insider": {}, "spinoff": set(), "fund13f": {}},
                         scores_fn=lambda t: {"piotroski": {"score": 7}, "altman": {"zone": "SAFE"}})
        c = ws["counts"]
        self.assertEqual(c["priced_1b_plus"], 5)              # TINY is $500M
        self.assertEqual(c["excluded"], {"bank or lender (needs a bank model)": 1})
        self.assertEqual(c["universe"], 4)
        # ROC must beat the median (165): GOOD (160) and POOR (50, and bad FCF) fail
        self.assertEqual(c["quality"], 2)
        surv = [r["ticker"] for r in ws["survivors"]]
        self.assertEqual(len(surv), c["survivors"])
        for r in ws["survivors"]:
            self.assertIn("cloud", r["lists"])               # all 30%+ below the high
            self.assertEqual(r["why_cheap"], "")


if __name__ == "__main__":
    unittest.main(verbosity=1)
