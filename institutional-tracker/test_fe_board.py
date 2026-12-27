#!/usr/bin/env python3
"""fe_board hard checks: the past approvals it must now refuse, and that it
never approves a buy.  Run: python3 test_fe_board.py"""
import json
import os
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

import fe_board

# The three approvals the audit of 2026-12-23 found. EOG and UPBD are copied
# from the Mac's data/fe_approved_picks.json (July 2026): the multi-factor
# modules were unavailable, so fraud/mgmt/moat are the pipeline's fallback
# constants and scoring_suite is null. RNR is from the VM log of 2026-12-22:
# "Piotroski 0 | Altman ERROR | mgmt=POOR | moat=NONE | gm=0", conviction 5.
EOG = {"ticker": "EOG", "conviction": 5, "verdict": "BUY", "iv_verdict": "BUY",
       "margin_of_safety": 0.3704, "conservative_iv": 204.23, "dcf_iv": 637.65,
       "epv_iv": 204.23, "current_price": 128.59, "data_source": "EDGAR_XBRL",
       "conviction_score": 58, "blocked_by_fraud": False, "scoring_suite": None,
       "fraud_result": {"risk_level": "LOW", "recommendation": "CLEAR"},
       "mgmt_result": {"category": "FAIR", "score": 50},
       "moat_result": {"moat_width": "NONE", "score": 0}}
UPBD = dict(EOG, ticker="UPBD", conviction=4, margin_of_safety=0.2651,
            conservative_iv=28.21, dcf_iv=44.62, epv_iv=28.21, current_price=20.73)
RNR = {"ticker": "RNR", "conviction": 5, "verdict": "BUY", "iv_verdict": "BUY",
       "margin_of_safety": 0.42, "conservative_iv": 431.0, "current_price": 250.0,
       "data_source": "EDGAR_XBRL", "blocked_by_fraud": False,
       "fraud_result": {"risk_level": "LOW", "recommendation": "CLEAR", "mscore": -2.9},
       "mgmt_result": {"category": "POOR", "score": 20, "notes": []},
       "moat_result": {"moat_width": "NONE", "score": 0, "gross_margin_avg": 0.0,
                       "fcf_margin_avg": 0.0, "notes": []},
       "scoring_suite": {"piotroski": {"score": 0, "category": "WEAK"},
                         "altman": {"zscore": None, "zone": "ERROR"},
                         "value_trap": {"verdict": "UNCLEAR"}}}
# A pick whose every field is real and sane.
CLEAN = {"ticker": "KO", "conviction": 4, "verdict": "BUY", "iv_verdict": "BUY",
         "margin_of_safety": 0.28, "conservative_iv": 100.0, "current_price": 72.0,
         "data_source": "EDGAR_XBRL", "blocked_by_fraud": False,
         "fraud_result": {"risk_level": "LOW", "recommendation": "CLEAR", "mscore": -2.6},
         "mgmt_result": {"category": "GOOD", "score": 70, "notes": ["roic 18%"]},
         "moat_result": {"moat_width": "WIDE", "score": 80, "gross_margin_avg": 0.60},
         "scoring_suite": {"piotroski": {"score": 7}, "altman": {"zone": "SAFE"},
                           "value_trap": {"verdict": "NOT A TRAP"}}}


def old_board_decision(pick):
    """The removed board's rule fallbacks, verbatim in effect: 2 of 3 approve."""
    mos, conv = pick.get("margin_of_safety", 0) or 0, pick.get("conviction", 0) or 0
    votes = [mos >= 0.25, conv >= 3, mos >= 0.15 and conv >= 2]
    return "APPROVED" if sum(votes) >= 2 else "REJECTED"


class TestPastApprovalsAreRefused(unittest.TestCase):
    def test_old_board_approved_all_three(self):
        # Proves the fixtures reproduce the failure, not a softer version of it.
        for p in (EOG, UPBD, RNR):
            self.assertEqual(old_board_decision(p), "APPROVED", p["ticker"])

    def test_old_board_approves_any_queued_pick(self):
        # The pipeline queues only MoS >= 25%, and conviction is 4+ at that MoS,
        # so the old board approved every possible queued pick.
        for mos in (0.25, 0.3, 0.5, 0.9):
            conv = 5 if mos >= 0.35 else 4
            self.assertEqual(old_board_decision({"margin_of_safety": mos,
                                                 "conviction": conv}), "APPROVED")

    def test_rnr_blocked_for_each_broken_score(self):
        why = fe_board.data_checks(RNR)
        for needle in ("Piotroski 0", "Altman", "gross margin", "POOR"):
            self.assertTrue(any(needle in w for w in why), (needle, why))

    def test_eog_and_upbd_blocked_as_placeholder_data(self):
        for p in (EOG, UPBD):
            why = fe_board.data_checks(p)
            self.assertIn("scoring suite did not run", why)
            self.assertIn("moat analysis did not run", why)
            self.assertIn("management assessment did not run", why)

    def test_review_blocks_all_three(self):
        out = fe_board.review([EOG, UPBD, RNR], proposals={})
        self.assertEqual([p["board_decision"] for p in out], ["BLOCKED"] * 3)


class TestEachCheckFailsClosed(unittest.TestCase):
    def _why(self, **change):
        p = json.loads(json.dumps(CLEAN))
        for k, v in change.items():
            p[k] = v
        return fe_board.data_checks(p)

    def test_clean_pick_passes(self):
        self.assertEqual(fe_board.data_checks(CLEAN), [])

    def test_missing_or_bad_numbers(self):
        self.assertTrue(self._why(current_price=None))
        self.assertTrue(self._why(current_price=float("nan")))
        self.assertTrue(self._why(conservative_iv=0))
        self.assertTrue(self._why(margin_of_safety=None))
        self.assertTrue(self._why(margin_of_safety=0.60))        # disagrees with IV/price
        self.assertTrue(self._why(conservative_iv=500.0, margin_of_safety=0.856))  # 6.9x
        self.assertTrue(self._why(data_source=""))

    def test_fraud(self):
        self.assertTrue(self._why(blocked_by_fraud=True))
        self.assertTrue(self._why(fraud_result={}))
        self.assertTrue(self._why(fraud_result={"risk_level": "LOW", "placeholder": True}))

    def test_scores(self):
        ss = CLEAN["scoring_suite"]
        self.assertTrue(self._why(scoring_suite=dict(ss, piotroski={"error": "x"})))
        self.assertTrue(self._why(scoring_suite=dict(ss, piotroski={"score": 2})))
        self.assertTrue(self._why(scoring_suite=dict(ss, altman={"zone": "DISTRESS"})))
        self.assertTrue(self._why(scoring_suite=dict(ss, value_trap={"verdict": "LIKELY TRAP"})))
        self.assertTrue(self._why(scoring_suite=dict(ss, value_trap={})))


class TestNothingIsApprovedToBuy(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        wu = self.tmp / "data" / "fundamental_trial" / "writeups" / "2026-12-20_KO.md"
        wu.parent.mkdir(parents=True)
        wu.write_text("# KO\n")
        self.wu_rel = str(wu.relative_to(self.tmp))
        self.patches = [
            mock.patch.object(fe_board, "BASE_DIR", self.tmp),
            mock.patch.object(fe_board, "DATA_DIR", self.tmp / "data"),
            mock.patch.object(fe_board, "PICKS_QUEUE", self.tmp / "data" / "q.json"),
            mock.patch.object(fe_board, "APPROVED_PICKS", self.tmp / "data" / "a.json"),
            mock.patch.object(fe_board, "BOARD_LOG", self.tmp / "data" / "log.json"),
            mock.patch.object(fe_board, "TRIAL_PROPOSALS", self.tmp / "data" / "p.json"),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def test_clean_pick_without_full_model_needs_one(self):
        out = fe_board.review([CLEAN], proposals={})
        self.assertEqual(out[0]["board_decision"], "NEEDS_FULL_MODEL")

    def test_ready_needs_confirmed_recent_proposal_with_writeup(self):
        prop = {"KO": {"ticker": "KO", "date": "2026-12-20", "factset_status": "CONFIRMED",
                       "writeup": self.wu_rel}}
        d = date(2026, 12, 23)
        self.assertEqual(fe_board.review([CLEAN], prop, d)[0]["board_decision"], "READY_FOR_JACK")
        for bad in ({"factset_status": "CONTRARIAN"}, {"writeup": "data/nope.md"},
                    {"date": "2026-10-01"}):
            p2 = {"KO": dict(prop["KO"], **bad)}
            self.assertEqual(fe_board.review([CLEAN], p2, d)[0]["board_decision"],
                             "NEEDS_FULL_MODEL", bad)

    def test_run_board_writes_no_approvals_and_drops_old_ones(self):
        # An old file full of approvals must not survive a run.
        (self.tmp / "data" / "a.json").write_text(json.dumps({"approved": [EOG, UPBD]}))
        (self.tmp / "data" / "q.json").write_text(json.dumps([EOG, UPBD, RNR, CLEAN]))
        r = fe_board.run_board()
        self.assertEqual(r["approved"], [])
        d = json.loads((self.tmp / "data" / "a.json").read_text())
        self.assertEqual(d["approved"], [])
        self.assertEqual([p["ticker"] for p in d["rejected"]], ["EOG", "UPBD", "RNR"])
        self.assertEqual([p["ticker"] for p in d["eligible"]], ["KO"])

    def test_board_imports_no_order_path(self):
        import ast
        src = Path(fe_board.__file__).read_text()
        names = {getattr(n, "module", None) or "" for n in ast.walk(ast.parse(src))
                 if isinstance(n, ast.ImportFrom)}
        names |= {a.name for n in ast.walk(ast.parse(src)) if isinstance(n, ast.Import)
                  for a in n.names}
        self.assertFalse({m for m in names if "alpaca" in m or "executor" in m})
        self.assertNotIn("submit_order", src)


class TestARefusedValuationDoesNotHogTheResearchQueue(unittest.TestCase):
    """MSCI, FICO and CHMG took all 3 nightly research slots Nov 22 - Dec 23:
    their valuation refused (DATA_ERROR), so they stayed 'incomplete' at +100
    priority forever and nothing else was researched."""

    def setUp(self):
        import fe_research_orchestrator as O
        self.O = O
        self.tmp = Path(tempfile.mkdtemp())
        p = mock.patch.object(O, "RESEARCH_DIR", self.tmp)
        p.start(); self.addCleanup(p.stop)

    def _research(self, t, valuation):
        d = self.tmp / t
        d.mkdir()
        (d / "risk_assessment.json").write_text(json.dumps({"risk_score": 50}))
        (d / "valuation_models.json").write_text(json.dumps(valuation))
        return d

    def test_a_fresh_refusal_is_held_out_and_an_old_one_retried(self):
        self._research("MSCI", {"verdict": "DATA_ERROR", "error": "negative equity"})
        self._research("KO", {"verdict": "BUY", "margin_of_safety": 0.3})
        st = self.O.get_research_status("MSCI")
        self.assertIn("negative equity", st["valuation_gated"])
        self.assertIsNone(self.O.get_research_status("KO")["valuation_gated"])
        old = 40 * 86400
        f = self.tmp / "MSCI" / "valuation_models.json"
        os.utime(f, (f.stat().st_atime - old, f.stat().st_mtime - old))
        self.assertIsNone(self.O.get_research_status("MSCI")["valuation_gated"])

    def test_queue_skips_held_out_names(self):
        self._research("MSCI", {"verdict": "DATA_ERROR", "error": "negative equity"})
        self._research("FICO", {"verdict": "DATA_ERROR", "error": "negative equity"})
        self._research("KO", {"verdict": "BUY", "margin_of_safety": 0.3})
        with mock.patch.object(self.O, "BASE_DIR", self.tmp), \
             mock.patch.object(self.O, "ADR_UNIVERSE_FILE", self.tmp / "none.json"), \
             mock.patch.object(self.O, "RESEARCH_QUEUE_FILE", self.tmp / "q.json"), \
             mock.patch.object(self.O, "FE_WATCHLIST_FILE", self.tmp / "wl.json"):
            (self.tmp / "wl.json").write_text(json.dumps(["MSCI", "FICO", "KO", "XOM"]))
            q = [r["ticker"] for r in self.O.build_research_queue()]
        self.assertNotIn("MSCI", q)
        self.assertNotIn("FICO", q)
        self.assertEqual(q[0], "KO")
        self.assertIn("XOM", q)


class TestContrarianWithThesisReachesJack(unittest.TestCase):
    def test_contrarian_needs_the_thesis(self):
        from fe_board import trial_check
        import fe_board
        base = {"ticker": "CRUS", "date": "2026-12-20", "factset_status": "CONTRARIAN",
                "writeup": "w.md"}
        with tempfile.TemporaryDirectory() as d, mock.patch.object(fe_board, "BASE_DIR", Path(d)):
            (Path(d) / "w.md").write_text("x")
            props = {"CRUS": base}
            why = trial_check("CRUS", props, today=date(2026, 12, 23))
            self.assertTrue(any("written thesis" in w for w in why), why)
            props = {"CRUS": {**base, "thesis": {"why_market_wrong": "because..."}}}
            self.assertFalse([w for w in trial_check("CRUS", props, today=date(2026, 12, 23))
                              if "FactSet" in w])


class TestFEAgentsDontFeedTheManager(unittest.TestCase):
    """H6 (2026-12-26): FE's lane agents ran in research_team too, so their
    picks reached the Manager outside fundamental_trial -> fe_executor."""

    def test_research_team_knows_every_fe_pipeline_agent(self):
        import fe_pipeline
        import research_team
        fe = {c for _, c in fe_pipeline.FE_AGENT_REGISTRY}
        self.assertTrue(fe)
        self.assertLessEqual(fe, set(research_team._FE_AGENTS))

    def test_the_registry_loop_skips_them_by_class_or_file(self):
        import inspect
        import research_team
        src = inspect.getsource(research_team)
        i = src.index("spec_from_file_location(class_name, fpath)")
        guard = src[i - 600:i]
        self.assertIn("_FE_AGENTS", guard)
        self.assertIn('startswith("cos_fe_")', guard)


class TestServiceFirmsWithoutGrossMargin(unittest.TestCase):
    """STRA files no cost-of-revenue line, so its gross margin is None and the
    board blocked it as 'gross margin missing' (2026-12-23 dry run)."""

    def _why(self, **moat):
        from fe_board import data_checks
        return data_checks({"moat_result": {"gross_margin_avg": None, **moat}})

    def test_positive_fcf_margin_is_enough(self):
        self.assertFalse([w for w in self._why(fcf_margin_avg=0.10) if "gross margin" in w])

    def test_no_gross_margin_and_no_cash_margin_blocks(self):
        self.assertTrue([w for w in self._why(fcf_margin_avg=-0.02) if "gross margin" in w])
        self.assertTrue([w for w in self._why() if "gross margin" in w])


class TestTheScoringSuiteSeesYears(unittest.TestCase):
    """No producer ever wrote `years`, so Piotroski scored 0 and Altman said
    ERROR for every company (RNR, 2026-12-22, and all others). These pin the
    producer -> consumer contract that fe_edgar_fundamentals.aligned() closes."""

    EDGAR = {"source": "EDGAR", "cik": "1", "by_year": {
        "revenue": {"2023": 90.0, "2024": 100.0, "2025": 110.0},
        "net_income": {"2023": 9.0, "2024": 10.0, "2025": 12.0},
        "operating_cf": {"2023": 12.0, "2024": 14.0, "2025": 16.0},
        "total_assets": {"2023": 200.0, "2024": 205.0, "2025": 210.0},
        "total_liabilities": {"2024": 100.0, "2025": 98.0},
        "long_term_debt": {"2024": 50.0, "2025": 45.0},
        "shares_outstanding": {"2024": 10.0, "2025": 9.8},
        "gross_profit": {"2024": 40.0, "2025": 45.0},
        "current_assets": {"2024": 60.0, "2025": 66.0},
        "current_liabilities": {"2024": 40.0, "2025": 40.0},
        "ebit": {"2024": 15.0, "2025": 17.0}}}

    def test_aligned_builds_years_and_pads_missing(self):
        from fe_edgar_fundamentals import aligned
        a = aligned(dict(self.EDGAR))
        self.assertEqual(a["years"], [2023, 2024, 2025])
        self.assertEqual(a["total_liabilities"], [None, 100.0, 98.0])
        self.assertEqual(a.get("da", []), [None, None, None])
        self.assertIsNone(aligned({"source": "YFINANCE", "revenue": [1.0]}).get("years"))

    def test_yfinance_path_gets_years_too(self):
        # B12: the yfinance fallback wrote no by_year, so aligned() gave no
        # years and every score on that path failed closed.
        import sys, types
        import pandas as pd
        import fe_edgar_fundamentals as E
        cols = [pd.Timestamp("2025-12-31"), pd.Timestamp("2024-12-31")]
        def df(rows):
            return pd.DataFrame({c: [v[i] for v in rows.values()] for i, c in enumerate(cols)},
                                index=list(rows))
        tk = types.SimpleNamespace(
            financials=df({"Total Revenue": [110.0, 100.0], "Net Income": [12.0, 10.0],
                           "Gross Profit": [45.0, 40.0], "EBIT": [17.0, 15.0]}),
            cashflow=df({"Operating Cash Flow": [16.0, 14.0], "Capital Expenditure": [-3.0, -2.0]}),
            balance_sheet=df({"Total Assets": [210.0, 205.0], "Current Assets": [66.0, 60.0],
                              "Current Liabilities": [40.0, 40.0],
                              "Total Liabilities Net Minority Interest": [98.0, 100.0]}),
            info={"marketCap": 980.0, "currentPrice": 100.0})
        fake = types.SimpleNamespace(Ticker=lambda t: tk)
        with mock.patch.dict(sys.modules, {"yfinance": fake}):
            d = E._fetch_yfinance_fundamentals("X")
        a = E.aligned(d)
        self.assertEqual(a["years"], [2024, 2025])
        self.assertEqual(a["revenue"], [100.0, 110.0])
        self.assertEqual(a["capex"], [2.0, 3.0])
        self.assertEqual(a["current_assets"], [60.0, 66.0])

    def test_liabilities_from_assets_minus_equity_when_not_filed(self):
        # GD and CRUS file no "Liabilities" total: the moat researcher's ROIC
        # read "0/0 years above 10%". Derive it; never overwrite a filed one.
        from fe_edgar_fundamentals import aligned
        d = {**self.EDGAR, "by_year": {**self.EDGAR["by_year"],
             "total_equity": {"2023": 120.0, "2024": 999.0, "2025": 112.0}}}
        a = aligned(d)
        self.assertEqual(a["total_liabilities"], [80.0, 100.0, 98.0])

    def test_piotroski_and_altman_score_edgar_data(self):
        import fe_piotroski, fe_altman
        with mock.patch("fe_edgar_fundamentals.get_edgar_fundamentals",
                        return_value=dict(self.EDGAR)), \
             mock.patch("fe_edgar_fundamentals.get_current_price", return_value=20.0):
            p = fe_piotroski.piotroski_score("XYZ")
            z = fe_altman.altman_zscore("XYZ")
        self.assertGreaterEqual(p["score"], 6, p)
        self.assertNotEqual(z["zone"], "ERROR", z)

    def test_every_years_reader_aligns_first(self):
        root = Path(fe_board.__file__).resolve().parent
        offenders = []
        for f in list(root.glob("*.py")) + list((root / "fe_research_agents").glob("*.py")):
            if f.name.startswith("test_") or f.name == "fe_edgar_fundamentals.py":
                continue
            src = f.read_text(errors="replace")
            if "get_edgar_fundamentals" in src and '.get("years"' in src and "aligned" not in src:
                offenders.append(f.name)
        self.assertEqual(offenders, [], "these read `years` from data no producer writes")


if __name__ == "__main__":
    unittest.main(verbosity=1)
