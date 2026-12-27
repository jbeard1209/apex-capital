#!/usr/bin/env python3
"""G8 (2026-12-27): the daily digest was 53-91 reports / 1-2.6 MB, mostly from
frozen teams, and its Trade Review line said "vs SPY +57.7pp" while the
reconciled scoreboard had the firm $18,587 BEHIND SPY.

Two bugs, two halves of this file:

  * trade_review_team computed "vs SPY" as the SUM of every closed trade's
    percent return minus the SUM of SPY's percent return over each hold, and
    any SPY lookup that failed counted as SPY = 0%. A sum of percents is not a
    return on anything (300 trades of +1% "beat SPY by 300pp"), and a failed
    lookup made SPY look flat. The firm-level comparison now comes from the
    scoreboard, which is rebuilt from broker fills and reconciled to equity.

  * flush_digest pasted every buffered report into the body. The front page
    now leads with the scoreboard, held stocks and their stops, First Eagle and
    anything broken; frozen teams' reports are saved to data/digest_archive/
    and listed by subject only. Failures from any team still show in full.
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import trade_review_team as T  # noqa: E402
import digest_front_page as D  # noqa: E402
import email_buffer as EB  # noqa: E402


def _board(status="RECONCILED", pnl=-5637.0, spy_pct=12.95, date="2026-12-26"):
    spy_usd = round(100000 * spy_pct / 100, 2)
    return {
        "date": date, "status": status, "problems": [] if status == "RECONCILED"
        else ["lots and broker equity differ by $900.00 (tolerance $100)"],
        "inception": "2026-03-23", "tolerance_usd": 100.0,
        "account": {"equity": 100000 + pnl, "pnl_usd": pnl, "pnl_pct": round(pnl / 1000, 2),
                    "spy_since_inception_pct": spy_pct, "spy_on_100k_usd": spy_usd,
                    "lots_total_usd": pnl - 46, "reconcile_gap_usd": 46.0,
                    "vs_spy_usd": round(pnl - spy_usd, 2)},
        "books": {
            "First Eagle": {"trades": 2, "closed": 2, "win_pct": 0.0, "realized_usd": -10.0,
                            "open_usd": 0.0, "total_usd": -10.0, "peak_capital_usd": 2342.0,
                            "spy_same_money_usd": 0.0, "vs_spy_usd": -10.0,
                            "open_positions": 0},
            "Legacy": {"trades": 585, "closed": 571, "win_pct": 37.0, "realized_usd": -6018.0,
                       "open_usd": 345.0, "total_usd": -5673.0, "peak_capital_usd": 90000.0,
                       "spy_same_money_usd": -775.0, "vs_spy_usd": -4898.0,
                       "open_positions": 14},
        },
    }


def _trades(n, pnl, days=10):
    return [{"ticker": f"T{i}", "entry_date": "2026-11-02", "exit_date": "2026-11-12",
             "hold_days": days, "pnl_pct": pnl, "outcome": "WIN" if pnl > 0 else "LOSS",
             "exit_reason": "x", "conviction": 3, "rationale": []} for i in range(n)]


class TradeReviewBenchmark(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.sb = self.tmp / "scoreboard.json"
        p = mock.patch.object(T, "SCOREBOARD_PATH", str(self.sb))
        p.start()
        self.addCleanup(p.stop)
        # no network, no LLM in tests
        for target in ("apex_llm.is_available",):
            q = mock.patch(target, return_value=False, create=True)
            try:
                q.start()
                self.addCleanup(q.stop)
            except Exception:
                pass

    def _run(self, trades, spy_closes):
        with mock.patch.object(T.PerformanceAnalystAgent, "_spy_closes",
                               return_value=spy_closes):
            return T.PerformanceAnalystAgent().run(trades)

    def test_failed_spy_lookup_is_unknown_not_zero(self):
        """Old code: SPY unavailable -> 0% per trade, so 30 trades of +2% read
        as '+60pp vs SPY'. Unknown must stay unknown."""
        a = self._run(_trades(30, 2.0), spy_closes=None)
        self.assertIsNone(a["avg_excess_per_trade_pp"])
        self.assertEqual(a["spy_trades_compared"], 0)
        self.assertNotEqual(a.get("benchmark_delta"), 60.0)

    def test_per_trade_excess_is_an_average_not_a_sum(self):
        import pandas as pd
        closes = pd.Series([100.0, 102.0],
                           index=pd.to_datetime(["2026-11-02", "2026-11-12"]))
        a = self._run(_trades(3, 10.0), spy_closes=closes)
        self.assertAlmostEqual(a["avg_excess_per_trade_pp"], 8.0, places=4)
        self.assertEqual(a["spy_trades_compared"], 3)

    def test_firm_vs_spy_comes_from_the_reconciled_scoreboard(self):
        self.sb.write_text(json.dumps(_board()))
        a = self._run(_trades(30, 2.0), spy_closes=None)
        # -5.637% vs +12.95% on the same $100k = -18.59pp = -$18,587
        self.assertAlmostEqual(a["benchmark_delta"], -18.59, places=2)
        self.assertEqual(a["firm_vs_spy_usd"], -18587.0)
        self.assertIn("scoreboard", a["benchmark_source"])

    def test_unreconciled_scoreboard_gives_no_number(self):
        self.sb.write_text(json.dumps(_board(status="DOES_NOT_RECONCILE")))
        a = self._run(_trades(5, 2.0), spy_closes=None)
        self.assertIsNone(a["benchmark_delta"])

    def test_unknown_benchmark_never_grades_positive_and_formats(self):
        a = self._run(_trades(10, 3.0), spy_closes=None)      # win rate 100%, bench unknown
        leader = T.ReviewTeamLeader()
        ri = leader._compile_risk_insights(a, [])
        self.assertNotEqual(ri["grade_impact"], "POSITIVE")
        report = {"analytics": a, "trades": [], "manager_directives": [],
                  "risk_insights": ri, "cos_summary": {}}
        html = T._build_html_report(report)                  # must not raise on None
        self.assertIn("N/A", html)
        self.assertIn("N/A", T._subject_and_metrics(report)[0])


class DigestFrontPage(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.sb = self.tmp / "scoreboard.json"
        self.sb.write_text(json.dumps(_board()))
        self.jf = self.tmp / "job_failure_report.json"
        self.jf.write_text(json.dumps({"status": "OK", "ok": True, "failures": []}))
        self.archive = self.tmp / "digest_archive"
        self.held = [
            {"symbol": "MAR", "qty": 10.0, "entry": 280.0, "price": 270.0, "action": "ok",
             "stop_price": 238.0, "side": "sell", "existing": ["o1"]},
            {"symbol": "CLX", "qty": 5.0, "entry": 120.0, "price": 118.0, "action": "place",
             "stop_price": 102.0, "side": "sell", "existing": []},
        ]
        self.kw = dict(scoreboard_path=self.sb, job_failure_path=self.jf,
                       archive_dir=self.archive, broker_rows=lambda: self.held,
                       fe_status=lambda: {"buying": "OFF", "holdings": []},
                       issues=lambda: "<h2>Issues</h2>", today="2026-12-27")

    def _item(self, sender, subject, body="<p>x</p>"):
        return {"sender_name": sender, "subject": subject, "html_body": body,
                "buffered_at": "2026-12-26T19:22:00", "key_metrics": {}}

    def test_frozen_team_reports_are_saved_not_pasted(self):
        big = "<p>" + "R&amp;D sector table " * 3000 + "</p>"
        items = [self._item("rd_team_leader", f"Apex Capital — R&D Team Briefing #{i}", big)
                 for i in range(60)]
        items.append(self._item("irm_review", "[IRM REVIEW] R&D Briefing", big))
        out = D.build(items, **self.kw)
        self.assertNotIn("sector table", out["html"])
        self.assertLess(len(out["html"]), 60_000)
        saved = json.loads(Path(out["archive_path"]).read_text())
        self.assertEqual(len(saved), 61)
        self.assertIn("sector table", saved[0]["html_body"])
        # each subject is still named, so the receipt manifest stays true
        self.assertIn("R&amp;D Team Briefing #59", out["html"])

    def test_scoreboard_leads_with_the_reconciled_vs_spy(self):
        out = D.build([self._item("rd_team_leader", "R&D")], **self.kw)
        h = out["html"]
        self.assertIn("-18,587", h)
        self.assertLess(h.index(">Scoreboard</h2>"), h.index(">Held stocks"))
        self.assertLess(h.index(">Held stocks"), h.index(">First Eagle</h2>"))
        self.assertLess(h.index(">First Eagle</h2>"), h.index(">Broken"))

    def test_missing_or_unreconciled_scoreboard_is_flagged_broken(self):
        self.sb.unlink()
        out = D.build([], **self.kw)
        self.assertTrue(any("scoreboard" in b.lower() for b in out["broken"]))
        self.sb.write_text(json.dumps(_board(status="DOES_NOT_RECONCILE")))
        out = D.build([], **self.kw)
        self.assertTrue(any("does not reconcile" in b.lower() for b in out["broken"]))

    def test_stale_scoreboard_is_flagged_broken(self):
        self.sb.write_text(json.dumps(_board(date="2026-12-20")))
        out = D.build([], **self.kw)
        self.assertTrue(any("old" in b.lower() for b in out["broken"]))

    def test_holding_without_a_resting_stop_is_flagged(self):
        out = D.build([], **self.kw)
        self.assertIn("MAR", out["html"])
        self.assertIn("238.00", out["html"])
        self.assertTrue(any("CLX" in b for b in out["broken"]))
        self.assertFalse(any("MAR" in b for b in out["broken"]))

    def test_broker_unreachable_is_flagged_not_fatal(self):
        def boom():
            raise RuntimeError("alpaca down")
        out = D.build([], **dict(self.kw, broker_rows=boom))
        self.assertTrue(any("alpaca down" in b for b in out["broken"]))

    def test_a_hung_broker_costs_one_section_not_the_digest(self):
        import time
        with mock.patch.object(D, "BROKER_TIMEOUT_S", 0.2):
            out = D.build([], **dict(self.kw, broker_rows=lambda: time.sleep(3)))
        self.assertTrue(any("did not answer" in b for b in out["broken"]))
        self.assertIn(">First Eagle</h2>", out["html"])

    def test_frozen_team_failure_still_shows(self):
        items = [self._item("FI Pipeline", "FI Pipeline FAILED: KeyError 'spread'",
                            "<p>Traceback: KeyError spread</p>"),
                 self._item("ETF Pod Board", "ETF Pod 3 Board — APPROVED | Target: XLU")]
        out = D.build(items, **self.kw)
        self.assertIn("KeyError", out["html"])
        self.assertTrue(any("FI Pipeline FAILED" in b for b in out["broken"]))
        self.assertNotIn("APPROVED | Target: XLU</div>", out["html"].split("Saved, not shown")[0])

    def test_failing_jobs_report_is_flagged(self):
        self.jf.write_text(json.dumps({"status": "FAILING", "ok": False, "failures": [
            {"jobs": ["edgar_transcript_agent"], "sample": "No 8-K data", "active": True,
             "repeated": True}]}))
        out = D.build([], **self.kw)
        self.assertTrue(any("edgar_transcript_agent" in b for b in out["broken"]))

    def test_first_eagle_reports_show_in_full(self):
        items = [self._item("FE Pipeline", "First Eagle: ADBE thesis check",
                            "<p>ADBE driver 1 holds</p>")]
        out = D.build(items, **self.kw)
        self.assertIn("ADBE driver 1 holds", out["html"])
        self.assertIn("OFF", out["html"])

    def test_one_broken_section_does_not_kill_the_digest(self):
        with mock.patch.object(D, "_scoreboard_section", side_effect=ValueError("bad json")):
            out = D.build([], **self.kw)
        self.assertTrue(any("bad json" in b for b in out["broken"]))
        self.assertIn("Held stocks", out["html"])


class UrgentStillBypasses(unittest.TestCase):
    def test_urgent_subjects_are_not_buffered(self):
        for s in ("STOP-LOSS BREACH: MAR -7.2%", "Canary RED — firm down",
                  "Pipeline stalled on VM"):
            self.assertTrue(EB._is_urgent(s), s)

    def test_flush_uses_the_front_page(self):
        tmp = Path(tempfile.mkdtemp())
        buf = tmp / "email_buffer.json"
        buf.write_text(json.dumps([{"sender_name": "rd_team_leader", "subject": "R&D",
                                    "html_body": "<p>" + "z" * 50000 + "</p>",
                                    "buffered_at": "2026-12-26T19:00:00"}]))
        sent = {}

        class FakeSMTP:
            def __init__(self, *a, **k): pass
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def login(self, *a): pass
            def send_message(self, msg):
                sent["html"] = msg.get_payload()[0].get_payload(decode=True).decode()

        kw = dict(scoreboard_path=tmp / "none.json", job_failure_path=tmp / "none2.json",
                  archive_dir=tmp / "arch", broker_rows=lambda: [],
                  fe_status=lambda: {"buying": "OFF", "holdings": []},
                  issues=lambda: "")
        with mock.patch.object(EB, "BUFFER_PATH", str(buf)), \
             mock.patch.object(EB, "DIGEST_STAMP_PATH", str(tmp / "stamp")), \
             mock.patch.object(EB, "_may_send_digest", return_value=(True, "")), \
             mock.patch.object(EB.smtplib, "SMTP_SSL", FakeSMTP), \
             mock.patch.object(D, "DEFAULTS", kw):
            self.assertTrue(EB.flush_digest())
        self.assertIn("Scoreboard", sent["html"])
        self.assertNotIn("z" * 1000, sent["html"])
        self.assertLess(len(sent["html"]), 40_000)


if __name__ == "__main__":
    unittest.main()
