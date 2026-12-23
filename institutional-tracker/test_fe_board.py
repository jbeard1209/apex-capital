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


if __name__ == "__main__":
    unittest.main(verbosity=1)
