#!/usr/bin/env python3
"""
APEX CAPITAL — FUNDAMENTAL (SKEENA-STYLE) PAPER TRIAL
=====================================================
Jack's idea (2026-12-22): in certain sectors a stock should only be bought after
the full fundamental process he ran for his TBC pitch on Skeena Resources —
2-3 drivers, 2-3 theses, a model where every typed number is sourced, worked out
in the open, or labelled as a judgment, and the question "what is today's price
already paying for?". Fewer buys, better ones.

The test that came before this file (docs/audit/2026-12-23-skeena-process-test.md)
found the current research picks add nothing inside their sector (-0.02% over 20
days vs the sector ETF, n=319) and that a backtest of AI-written models would leak
hindsight. So this is a FORWARD trial, and it scores **every call** (BUY, PASS,
AVOID with its value per share), not just the buys: about 40-90 scored calls are
needed to tell an edge from luck, and buys alone would take years.

Jack chose 2026-12-23: four sectors whose drivers are published in filings —
mining, REITs, consumer staples, defense.

WHAT THIS FILE DOES NOT DO — by design, until Jack says otherwise:
  * It places no orders. There is no broker import here, and
    test_fundamental_trial.TestNoOrders pins that. A BUY call is written to
    data/fundamental_trial_proposals.json with status "awaiting_jack".
  * It is not wired into main.py or any crontab. Run it by hand:

      python3 fundamental_trial.py --writeup NNN        # one write-up + call
      python3 fundamental_trial.py --run --limit 10     # next 10 names due
      python3 fundamental_trial.py --score              # score matured calls
      python3 fundamental_trial.py --report             # trial scoreboard

Traceability rule (Jack's model rule, enforced in code): every number in a
model is a Fact whose source is one of
    sec:<accession>:<tag>:<period end>      printed in one SEC filing
    market:<provider>:<date>                a market price, pinned to one date
    calc:<formula>                          worked out from other Facts
    judgment:<reason>                       a choice, with the reason
    inputs:<citation>                       hand-entered from a cited document
    factset:<page>:<date>                   read off one FactSet page (stage 2)
A write-up with any untraced number makes no call (status UNTRACED).
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import statistics
import sys
from dataclasses import dataclass, field, asdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

logger = logging.getLogger("fundamental_trial")

BASE_DIR = Path(__file__).parent
DATA_DIR = BASE_DIR / "data"
WRITEUP_DIR = DATA_DIR / "fundamental_trial" / "writeups"
CALLS_PATH = DATA_DIR / "fundamental_trial_calls.json"
PROPOSALS_PATH = DATA_DIR / "fundamental_trial_proposals.json"
MINING_INPUTS_PATH = DATA_DIR / "fundamental_trial_mining_inputs.json"

# A call needs this much margin of safety either way; in between is PASS.
# 15% mirrors the "margin of safety" idea in the Skeena write-up: the base case
# must not need the thesis to be right to break even.
BUY_MARGIN = 0.15
AVOID_MARGIN = -0.15
# A name is written up again only after this many days.
REWRITE_AFTER_DAYS = 30
SCORE_HORIZONS = (20, 60)   # trading days

# ── Universe ─────────────────────────────────────────────────────────────────
# US SEC filers only, so every statement number comes from XBRL with an
# accession number. Benchmarks are the sector ETF, because the question is
# stock-picking skill inside the sector, not the sector bet.
SECTORS: dict[str, dict] = {
    "reits": {
        "label": "Real Estate (REITs)",
        "benchmark": "XLRE",
        "model": "reit_nav",
        "discount_rate": 0.080,      # stage 2 only (per-share DCF of consensus FCF)
        "tickers": ["NNN", "O", "ADC", "EPRT", "FCPT", "VICI", "GLPI", "SPG",
                    "PLD", "PSA", "EXR", "WPC"],
        "kill_criteria": [
            "Occupancy falls below 97% (from 99%+ at net-lease peers)",
            "A top-3 tenant misses rent or files for bankruptcy",
            "FactSet consensus FCF (AFFO) per share is cut by more than 10%",
        ],
        "drivers": [
            "Cap rate the REIT buys at versus its cost of capital (external growth)",
            "Occupancy and tenant credit (does the rent keep coming?)",
            "Interest rates: a REIT is priced like a long bond",
        ],
    },
    "staples": {
        "label": "Consumer Staples",
        "benchmark": "XLP",
        "model": "dcf",
        "discount_rate": 0.080,
        "tickers": ["PG", "KO", "PEP", "CL", "KMB", "GIS", "MDLZ", "HSY",
                    "KHC", "CHD", "CLX", "SJM"],
        "kill_criteria": [
            "Organic volume falls two quarters in a row while price rises (pricing power breaking)",
            "Gross margin drops more than 2 points year on year",
            "FactSet consensus FCF per share is cut by more than 10%",
        ],
        "drivers": [
            "Volume versus price: can it keep raising prices without losing units?",
            "Gross margin: input costs against pricing power",
            "Cash conversion: how much of earnings turns into free cash flow",
        ],
    },
    "defense": {
        "label": "Defense & Aerospace",
        "benchmark": "ITA",
        "model": "dcf",
        "discount_rate": 0.085,
        "tickers": ["LMT", "NOC", "GD", "RTX", "LHX", "HII", "TXT", "BWXT",
                    "CW", "TDG"],
        "kill_criteria": [
            "Backlog falls more than 10% from the entry quarter",
            "A charge on a fixed-price program larger than one quarter's operating income",
            "FactSet consensus FCF per share is cut by more than 10%",
        ],
        "drivers": [
            "Backlog (remaining performance obligations) versus revenue",
            "Program margins: fixed-price contracts can lose money",
            "Government budget cycle",
        ],
    },
    # First Eagle candidates outside the four sectors (Jack, 2026-12-23: the
    # process belongs mainly to the First Eagle pod). Generic DCF, scored vs SPY.
    "fe_other": {
        "label": "First Eagle candidate (other sector)",
        "benchmark": "SPY",
        "model": "dcf",
        "discount_rate": 0.090,
        "tickers": [],
        "kill_criteria": [
            "Free cash flow falls more than 20% from the model's base",
            "Net debt rises above 3x operating cash flow",
            "FactSet consensus FCF per share is cut by more than 10%",
        ],
        "drivers": [
            "Free cash flow and what drives it (read the 10-K's MD&A)",
            "Balance sheet: can it survive a bad year?",
            "What the price already pays for",
        ],
    },
    "mining": {
        "label": "Mining (precious metals)",
        "benchmark": "GDX",
        "model": "mining_nav",
        "tickers": ["NEM", "RGLD", "CDE", "HL", "SSRM", "FCX"],
        "kill_criteria": [
            "Reserves cut by more than 10% in the next technical report",
            "All-in sustaining cost rises more than 15% above the model",
            "Gold falls below the price the share price implied at entry",
        ],
        "drivers": [
            "Reserves and mine life (from the S-K 1300 technical report)",
            "All-in sustaining cost per ounce against the metal price",
            "Metal price: the base case holds today's price flat",
        ],
    },
}


FE_APPROVED_PATH = DATA_DIR / "fe_approved_picks.json"


FUNNEL_PATH = DATA_DIR / "fe_funnel_latest.json"
# Each funnel sector is scored against its own SPDR sector fund, not SPY.
SECTOR_ETF = {"Energy": "XLE", "Materials": "XLB", "Industrials": "XLI",
              "Consumer Discretionary": "XLY", "Consumer Staples": "XLP",
              "Health Care": "XLV", "Technology": "XLK", "Communication": "XLC",
              "Utilities": "XLU", "Real Estate": "XLRE", "Financials": "XLF"}


def funnel_rows() -> dict[str, dict]:
    """{TICKER: row} for this month's fe_funnel survivors (empty if not built).

    Since 2026-12-23 (Jack picked the multi-source funnel) these, not the four
    fixed sector lists, are the trial's universe: the four sectors lagged the
    rest of the market by 2.8%/yr in the 2012-2023 test."""
    d = _load(FUNNEL_PATH, {})
    rows = d.get("survivors", []) if isinstance(d, dict) else []
    return {str(r.get("ticker", "")).upper(): r for r in rows if r.get("ticker")}


def sector_of(ticker: str, fe_ok: bool = True) -> Optional[str]:
    """The model TEMPLATE that values it (a SECTORS key)."""
    t = ticker.upper()
    for k, s in SECTORS.items():
        if t in s["tickers"]:
            return k
    fr = funnel_rows().get(t)
    if fe_ok and fr and fr.get("template") in SECTORS:
        return fr["template"]
    if fe_ok and t in fe_candidates():
        return "fe_other"
    return None


def peer_group_of(ticker: str, template: str) -> str:
    """Who its verdict is relative to: the funnel's sector when known."""
    fr = funnel_rows().get(ticker.upper())
    return fr["sector"] if fr and fr.get("sector") else template


def benchmark_of(ticker: str, template: str) -> str:
    fr = funnel_rows().get(ticker.upper())
    return SECTOR_ETF.get((fr or {}).get("sector"), SECTORS[template]["benchmark"])


def fe_candidates() -> list[str]:
    """Tickers the First Eagle board passed its hard checks (fe_board.py
    "eligible"; "approved" read too for files written by the old board). The
    trial is where they get the full process before Jack sees them."""
    d = _load(FE_APPROVED_PATH, {})
    rows = ((d.get("eligible") or []) + (d.get("ready_for_jack") or [])
            + (d.get("approved") or [])) if isinstance(d, dict) else d
    return sorted({str(r.get("ticker", "")).upper() for r in rows if r.get("ticker")})


# ── Facts ────────────────────────────────────────────────────────────────────
SOURCE_KINDS = ("sec:", "market:", "calc:", "judgment:", "inputs:", "factset:")


@dataclass
class Fact:
    label: str
    value: float
    source: str
    unit: str = "USD"

    def traced(self) -> bool:
        if self.value is None or (isinstance(self.value, float) and math.isnan(self.value)):
            return False
        return any(self.source.startswith(k) and len(self.source) > len(k) + 1
                   for k in SOURCE_KINDS)

    @property
    def is_judgment(self) -> bool:
        return self.source.startswith("judgment:")


def untraced(facts: list[Fact]) -> list[Fact]:
    return [f for f in facts if not f.traced()]


def calc(label: str, value: float, formula: str, unit: str = "USD") -> Fact:
    return Fact(label, value, f"calc:{formula}", unit)


# ── SEC XBRL reading, with the accession of every number ─────────────────────
FORMS = ("10-K", "10-Q", "10-K/A", "10-Q/A")


def _entries(facts: dict, tag: str, unit: str = "USD") -> list[dict]:
    for ns in ("us-gaap", "dei"):
        node = facts.get("facts", {}).get(ns, {}).get(tag)
        if node and unit in node.get("units", {}):
            return [e for e in node["units"][unit] if e.get("form") in FORMS]
    return []


def _span(e: dict) -> Optional[int]:
    if not e.get("start"):
        return None
    return (date.fromisoformat(e["end"]) - date.fromisoformat(e["start"])).days


def balance_sheet_date(facts: dict) -> Optional[str]:
    ends = [e["end"] for e in _entries(facts, "Assets")]
    return max(ends) if ends else None


def instant(facts: dict, tag: str, at: str, unit: str = "USD") -> Optional[Fact]:
    """Value of a balance-sheet tag exactly at the balance-sheet date `at`.

    Exact-date only: NNN tags LongTermDebt for a single note dated 2026-01-15
    ($200M) while its real debt is ~$5.0B, so "latest value of the tag" picks a
    wrong number. A tag missing at `at` is missing, not stale-filled."""
    hits = [e for e in _entries(facts, tag, unit) if e["end"] == at]
    if not hits:
        return None
    e = sorted(hits, key=lambda e: e.get("filed", ""))[-1]
    return Fact(tag, float(e["val"]), f"sec:{e['accn']}:{tag}:{e['end']}", unit)


# A tag whose newest period ends this long before the balance sheet is one the
# issuer stopped using (LMT tagged capex PaymentsToAcquirePropertyPlantAndEquipment
# until 2013, then PaymentsToAcquireProductiveAssets): treat it as missing so
# first_ttm() moves on, instead of pairing 2026 cash flow with 2013 capex.
MAX_STALE_DAYS = 120


def ttm(facts: dict, tag: str, unit: str = "USD") -> Optional[Fact]:
    """Trailing-twelve-month value of a flow tag.

    Latest annual value if it is the newest period; otherwise
    FY + current YTD - prior-year YTD of the same length (Q4 is never filed on
    its own, so summing quarters doesn't work)."""
    es = [e for e in _entries(facts, tag, unit) if _span(e)]
    if not es:
        return None
    latest_end = max(e["end"] for e in es)
    bs = balance_sheet_date(facts)
    if bs and (date.fromisoformat(bs) - date.fromisoformat(latest_end)).days > MAX_STALE_DAYS:
        return None
    annual = [e for e in es if 350 <= _span(e) <= 380]
    if not annual:
        return None
    fy = max(annual, key=lambda e: (e["end"], e.get("filed", "")))
    if fy["end"] == latest_end:
        return Fact(f"{tag} (TTM)", float(fy["val"]),
                    f"sec:{fy['accn']}:{tag}:{fy['end']}", unit)
    cur = [e for e in es if e["end"] == latest_end and e["start"] > fy["end"] and _span(e) < 350]
    if not cur:
        return None
    ytd = max(cur, key=lambda e: _span(e))
    prior_end = (date.fromisoformat(ytd["end"]) - timedelta(days=365))
    prior = [e for e in es if abs((date.fromisoformat(e["end"]) - prior_end).days) <= 7
             and abs(_span(e) - _span(ytd)) <= 7]
    if not prior:
        return None
    py = max(prior, key=lambda e: e.get("filed", ""))
    val = float(fy["val"]) + float(ytd["val"]) - float(py["val"])
    return Fact(f"{tag} (TTM)", val,
                f"sec:{ytd['accn']}:{tag}:{ytd['end']} (FY {fy['end']} {fy['accn']} "
                f"+ YTD {ytd['end']} - YTD {py['end']} {py['accn']})", unit)


def first_ttm(facts: dict, *tags: str) -> Optional[Fact]:
    for t in tags:
        f = ttm(facts, t)
        if f:
            return f
    return None


def annual_series(facts: dict, tag: str, recent_years: int = 5) -> dict[str, Fact]:
    """Annual 10-K values of a tag, by fiscal-year end, last `recent_years` only."""
    out: dict[str, Fact] = {}
    bs = balance_sheet_date(facts)
    floor = str(int(bs[:4]) - recent_years) if bs else "0000"
    for e in _entries(facts, tag):
        if e["end"][:4] <= floor:
            continue
        s = _span(e)
        if s and 350 <= s <= 380 and e.get("form", "").startswith("10-K"):
            y = e["end"][:4]
            if y not in out or e.get("filed", "") > out[y].source:
                out[y] = Fact(f"{tag} FY{y}", float(e["val"]),
                              f"sec:{e['accn']}:{tag}:{e['end']}")
    return out


# Debt: the first set whose REQUIRED tags all exist at the balance-sheet date
# wins; OPTIONAL tags are added if present. Sets never mix a total with its own
# parts, so nothing is double-counted. The write-up lists the tags used, so a
# reviewer can check them against the balance sheet.
_ST = ("CommercialPaper", "ShortTermBorrowings", "NotesAndLoansPayable")
DEBT_SETS: list[tuple[tuple[str, ...], tuple[str, ...]]] = [
    (("DebtLongtermAndShorttermCombinedAmount",), ()),
    (("LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities",), _ST),
    (("LongTermDebt",), _ST),
    (("LongTermDebtNoncurrent", "LongTermDebtCurrent"), _ST),
    (("LongTermDebtNoncurrent", "DebtCurrent"), ()),
    (("LongTermDebtAndCapitalLeaseObligations", "LongTermDebtAndCapitalLeaseObligationsCurrent"), _ST),
    (("LongTermDebtAndCapitalLeaseObligations", "DebtCurrent"), ()),
    (("LongTermDebtAndCapitalLeaseObligations",), _ST + ("LineOfCredit",)),
    (("NotesPayable",), ("LinesOfCreditCurrent", "LineOfCredit", "LoansPayable", "CommercialPaper")),
    (("UnsecuredDebt",), ("LineOfCredit", "LinesOfCreditCurrent", "SecuredDebt")),
    (("SeniorNotes",), ("LineOfCredit", "LinesOfCreditCurrent", "LoansPayable")),
    (("LongTermDebtNoncurrent",), _ST),
]


def total_debt(facts: dict, at: str) -> tuple[Optional[Fact], list[Fact]]:
    for required, optional in DEBT_SETS:
        req = [instant(facts, t, at) for t in required]
        if any(p is None for p in req):
            continue
        parts = req + [p for p in (instant(facts, t, at) for t in optional) if p is not None]
        val = sum(p.value for p in parts)
        return calc("Total debt", val, " + ".join(p.label for p in parts)), parts
    return None, []


# Every tag a filer might put borrowings under. A company that has filed none
# of them with a nonzero value for a year of balance sheets has no debt to
# report (CRUS never had any; STRA repaid $61M in mid-2024 and dropped the
# tag): that is debt = 0, a judgment the reviewer sees, not missing data. A
# nonzero tag inside the year and we stay fail-closed, because then the debt
# is real but filed under a combination DEBT_SETS doesn't cover.
_ALL_DEBT_TAGS = sorted({t for req, opt in DEBT_SETS for t in req + opt}
                        | set(_ST) | {"LineOfCredit", "LinesOfCreditCurrent",
                                      "LoansPayable", "SecuredDebt",
                                      "ConvertibleNotesPayable",
                                      "LongTermLineOfCredit"})


def no_debt(facts: dict, at: str, window_days: int = 370) -> Optional[Fact]:
    floor = (date.fromisoformat(at) - timedelta(days=window_days)).isoformat()
    last_seen = ""
    for t in _ALL_DEBT_TAGS:
        for e in _entries(facts, t):
            if e["end"] <= at and float(e.get("val") or 0) != 0:
                if e["end"] >= floor:
                    return None
                last_seen = max(last_seen, e["end"])
    why = (f"last nonzero borrowing tag {last_seen}, none since" if last_seen
           else "no borrowing tag with a nonzero value in any filing")
    return Fact("Total debt", 0.0, f"judgment:{why} (to {at}); check the balance sheet")


def shares_outstanding(facts: dict) -> Optional[Fact]:
    """Cover-page share count (summed across classes filed on the same date).
    Falls back to the latest quarter's diluted weighted-average count when the
    cover count is missing or zero (SPG files a 0 row for its partnership)."""
    es = [e for e in _entries(facts, "EntityCommonStockSharesOutstanding", "shares")
          if float(e.get("val") or 0) > 0]
    if es:
        last = max(e["end"] for e in es)
        rows = [e for e in es if e["end"] == last]
        latest_filed = max(e.get("filed", "") for e in rows)
        rows = {(e.get("frame"), e["val"]): e for e in rows if e.get("filed", "") == latest_filed}
        val = sum(float(e["val"]) for e in rows.values())
        e0 = next(iter(rows.values()))
        return Fact("Shares outstanding", val,
                    f"sec:{e0['accn']}:EntityCommonStockSharesOutstanding:{last}", "shares")
    wa = [e for e in _entries(facts, "WeightedAverageNumberOfDilutedSharesOutstanding", "shares")
          if _span(e) and _span(e) < 100 and float(e.get("val") or 0) > 0]
    if not wa:
        return None
    e = max(wa, key=lambda e: (e["end"], e.get("filed", "")))
    return Fact("Shares (diluted weighted average, latest quarter)", float(e["val"]),
                f"sec:{e['accn']}:WeightedAverageNumberOfDilutedSharesOutstanding:{e['end']}",
                "shares")


CASH_TAGS = ("CashAndCashEquivalentsAtCarryingValue",
             "CashAndCashEquivalentsAtCarryingValueIncludingDiscontinuedOperations",
             "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents", "Cash")


def cash_at(facts: dict, at: Optional[str]) -> Optional[Fact]:
    if not at:
        return None
    for t in CASH_TAGS:
        f = instant(facts, t, at)
        if f:
            return f
    return None


# ── Market data ──────────────────────────────────────────────────────────────
def _yahoo_closes(ticker: str, start: date, end: date) -> dict[str, float]:
    import yfinance as yf
    df = yf.download(ticker, start=start.isoformat(),
                     end=(end + timedelta(days=1)).isoformat(),
                     progress=False, auto_adjust=True)
    if df is None or df.empty:
        return {}
    col = df["Close"]
    if hasattr(col, "columns"):          # yfinance >=0.2.50 returns a frame
        col = col.iloc[:, 0]
    return {d.strftime("%Y-%m-%d"): float(v) for d, v in col.dropna().items()}


def price_fact(ticker: str, closes_fn: Callable = _yahoo_closes,
               today: Optional[date] = None) -> Optional[Fact]:
    today = today or date.today()
    c = closes_fn(ticker, today - timedelta(days=10), today)
    if not c:
        return None
    d = max(c)
    return Fact(f"{ticker} close", c[d], f"market:yahoo:{d}")


# ── Valuation templates ──────────────────────────────────────────────────────
@dataclass
class Model:
    value_per_share: Optional[float] = None
    facts: list[Fact] = field(default_factory=list)
    theses: list[str] = field(default_factory=list)
    sensitivity: list[str] = field(default_factory=list)
    growth_hist: Optional[float] = None   # sourced revenue CAGR, reused by stage 2
    status: str = "OK"            # OK | NEEDS_INPUTS | NO_DATA | UNTRACED | CHECK_DATA
    notes: list[str] = field(default_factory=list)


# Shown beside the automatic value, never used for ranking (2026-12-27): ADBE
# was $391 automatic vs a $276 hand-built case. A point-in-time backtest of 161
# companies x 18 quarter-ends (audit/fe-model-settings/) found these settings
# rank no better or worse than the current ones, so only the display changes.
CAUTIOUS_GROWTH_CAP, CAUTIOUS_DISCOUNT, CAUTIOUS_TERMINAL = 0.04, 0.10, 0.02


def _dcf_equity(fcf: float, g1: float, r: float, tg: float, years: int = 10) -> float:
    """Two-stage DCF of enterprise value: g1 for 5 years, fading linearly to the
    terminal rate by year 10, Gordon terminal value, mid-year discounting."""
    v, f = 0.0, fcf
    for y in range(1, years + 1):
        g = g1 if y <= 5 else g1 + (tg - g1) * (y - 5) / (years - 5)
        f *= 1 + g
        v += f / (1 + r) ** (y - 0.5)
    tv = f * (1 + tg) / (r - tg)
    return v + tv / (1 + r) ** years


def _solve(fn: Callable[[float], float], target: float, lo: float, hi: float) -> Optional[float]:
    flo, fhi = fn(lo) - target, fn(hi) - target
    if flo * fhi > 0:
        return None
    for _ in range(80):
        mid = (lo + hi) / 2
        fm = fn(mid) - target
        if flo * fm <= 0:
            hi, fhi = mid, fm
        else:
            lo, flo = mid, fm
    return (lo + hi) / 2


def model_dcf(ticker: str, sector: str, facts: dict, price: Fact) -> Model:
    m = Model()
    at = balance_sheet_date(facts)
    ocf = first_ttm(facts, "NetCashProvidedByUsedInOperatingActivities",
                    "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations")
    capex = first_ttm(facts, "PaymentsToAcquirePropertyPlantAndEquipment",
                      "PaymentsToAcquireProductiveAssets", "PaymentsForCapitalImprovements")
    rev = first_ttm(facts, "Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax",
                    "RevenueFromContractWithCustomerIncludingAssessedTax", "SalesRevenueNet")
    sh = shares_outstanding(facts)
    cash = cash_at(facts, at)
    debt, debt_parts = total_debt(facts, at) if at else (None, [])
    if debt is None and at:
        debt = no_debt(facts, at)
    missing = [n for n, v in [("operating cash flow", ocf), ("capex", capex),
                              ("revenue", rev), ("shares", sh), ("cash", cash),
                              ("debt", debt)] if v is None]
    if missing:
        m.status, m.notes = "NO_DATA", [f"Missing in XBRL: {', '.join(missing)}"]
        return m
    fcf_ttm = calc("Free cash flow (TTM)", ocf.value - capex.value, "operating cash flow - capex")
    # Stock pay is a real cost that operating cash flow adds back; buybacks
    # only offset the dilution. Valuing FCF before it valued Adobe at $498
    # against a $298 hand-built case (2026-12-27, open-bugs B13): ~$2.0B of
    # stock pay on ~$8.9B of FCF. The base the DCF uses is owner cash flow =
    # OCF - capex - stock pay. A filer with no stock-pay tag gets 0 and a note.
    sbc_tags = ("ShareBasedCompensation", "AllocatedShareBasedCompensationExpense")
    sbc = first_ttm(facts, *sbc_tags)
    if sbc is None:
        m.notes.append("No stock-based pay tag in XBRL: owner cash flow = FCF (check the 10-K)")
    sbc_v = sbc.value if sbc is not None else 0.0
    owner_ttm = calc("Owner cash flow (TTM)", fcf_ttm.value - sbc_v,
                     "free cash flow - stock-based pay")
    # Base FCF = the MEDIAN of the last three fiscal years and the TTM. Cash
    # flow swings with one-offs both ways: defense TTM is lifted by customer
    # advances (GD's TTM made it a +36% "BUY" on the first run; FactSet
    # consensus FCF/share valued it below the price), and KO's 2024 is cut by
    # a tax deposit. A median ignores one bad or one lucky year.
    ocf_y = annual_series(facts, ocf.label.split(" ")[0], 4)
    cap_y = annual_series(facts, capex.label.split(" ")[0], 4)
    sbc_y = annual_series(facts, sbc.label.split(" ")[0], 4) if sbc is not None else {}
    yrs = sorted(set(ocf_y) & set(cap_y) & (set(sbc_y) if sbc is not None else set(ocf_y)))[-3:]
    fcf = owner_ttm
    if len(yrs) == 3:
        vals = [ocf_y[y].value - cap_y[y].value - (sbc_y[y].value if sbc is not None else 0.0)
                for y in yrs] + [owner_ttm.value]
        m.facts += [ocf_y[y] for y in yrs] + [cap_y[y] for y in yrs]
        if sbc is not None:
            m.facts += [sbc_y[y] for y in yrs]
        fcf = calc("Owner cash flow (base)", statistics.median(vals),
                   "median of OCF - capex - stock pay for FY" + ", FY".join(yrs) + " and TTM")
    hist = annual_series(facts, rev.label.split(" ")[0])
    years = sorted(hist)
    if len(years) >= 4:
        a, b = hist[years[-4]], hist[years[-1]]
        cagr = (b.value / a.value) ** (1 / 3) - 1 if a.value > 0 else 0.0
        cagr_f = calc("Revenue growth, 3-yr CAGR", cagr,
                      f"({b.label} / {a.label})^(1/3) - 1", "ratio")
        m.facts += [a, b]
    else:
        cagr_f = Fact("Revenue growth, 3-yr CAGR", 0.0,
                      "judgment:fewer than 4 annual filings; assume no growth", "ratio")
    m.growth_hist = cagr_f.value
    g1 = Fact("Growth, years 1-5", max(0.0, min(cagr_f.value, 0.08)),
              "judgment:3-yr revenue CAGR, floored at 0% and capped at 8% "
              "(a mature company rarely compounds faster)", "ratio")
    r = Fact("Discount rate", SECTORS[sector]["discount_rate"],
             "judgment:sector cost of capital for a large, stable US company", "ratio")
    tg = Fact("Terminal growth", 0.025, "judgment:about long-run nominal GDP less a margin",
              "ratio")
    ev = _dcf_equity(fcf.value, g1.value, r.value, tg.value)
    ev_f = calc("Enterprise value (DCF)", ev, "two-stage DCF of owner cash flow")
    eq = calc("Equity value", ev - debt.value + cash.value, "EV - debt + cash")
    vps = calc("Value per share", eq.value / sh.value, "equity value / shares", "USD/share")
    mcap = price.value * sh.value
    implied = _solve(lambda g: _dcf_equity(fcf.value, g, r.value, tg.value) - debt.value + cash.value,
                     mcap, -0.10, 0.30)
    m.facts += [price, rev, ocf, capex, fcf_ttm, *([sbc] if sbc is not None else []), owner_ttm, fcf, cash, *debt_parts, debt, sh, cagr_f, g1, r,
                tg, ev_f, eq, vps]
    m.value_per_share = vps.value
    cg = max(0.0, min(cagr_f.value, CAUTIOUS_GROWTH_CAP))
    cv = calc("Cautious value per share",
              (_dcf_equity(fcf.value, cg, CAUTIOUS_DISCOUNT, CAUTIOUS_TERMINAL)
               - debt.value + cash.value) / sh.value,
              f"same DCF with growth {cg:.1%} (3-yr CAGR capped at "
              f"{CAUTIOUS_GROWTH_CAP:.0%}), discount {CAUTIOUS_DISCOUNT:.0%}, "
              f"long-run {CAUTIOUS_TERMINAL:.0%}", "USD/share")
    m.facts.append(cv)
    m.notes.append(f"Cautious value: ${cv.value:,.2f} a share (growth capped at "
                   f"{CAUTIOUS_GROWTH_CAP:.0%}, {CAUTIOUS_DISCOUNT:.0%} discount, "
                   f"{CAUTIOUS_TERMINAL:.0%} long-run). The automatic value is a screen; "
                   f"neither is the case.")
    if implied is not None:
        imp = calc("Growth the price implies, years 1-5", implied,
                   "solve DCF(g) = market cap", "ratio")
        m.facts.append(imp)
        verb = "more" if implied > cagr_f.value else "less"
        m.theses.append(
            f"What the price pays for: {implied:.1%} a year of cash-flow growth for five years, "
            f"{verb} than the {cagr_f.value:.1%} revenue growth of the last three years.")
    else:
        m.theses.append("What the price pays for: outside a -10% to +30% growth range; "
                        "the DCF cannot explain this price.")
    # Sector driver, sourced
    if sector == "defense":
        rpo = instant(facts, "RevenueRemainingPerformanceObligation", at)
        if rpo:
            cov = calc("Backlog / revenue", rpo.value / rev.value,
                       "remaining performance obligations / TTM revenue", "years")
            m.facts += [rpo, cov]
            m.theses.append(f"Backlog covers {cov.value:.1f} years of revenue, which is how much of "
                            "the five-year growth is already contracted.")
        else:
            m.notes.append("Backlog (RevenueRemainingPerformanceObligation) not tagged at the "
                           "balance-sheet date; read it from the 10-K by hand.")
    if sector == "staples":
        gp = ttm(facts, "GrossProfit")
        if gp:
            gm = calc("Gross margin (TTM)", gp.value / rev.value, "gross profit / revenue", "ratio")
            m.facts += [gp, gm]
            m.theses.append(f"Gross margin is {gm.value:.1%}: pricing power is the driver to watch "
                            "against input costs.")
    m.theses.append(f"Cash conversion: base free cash flow is {fcf.value / rev.value:.1%} of revenue.")
    for dr in (-0.01, 0.01):
        alt = (_dcf_equity(fcf.value, g1.value, r.value + dr, tg.value) - debt.value + cash.value) / sh.value
        m.sensitivity.append(f"Discount rate {r.value + dr:.1%}: ${alt:,.2f} a share")
    for dg in (-0.02, 0.02):
        alt = (_dcf_equity(fcf.value, max(-0.05, g1.value + dg), r.value, tg.value) - debt.value
               + cash.value) / sh.value
        m.sensitivity.append(f"Growth {g1.value + dg:.1%}: ${alt:,.2f} a share")
    return m


# Cap rates are judgments. NNN's 10-Q prints its own 2026 acquisition and
# disposition cap rates (7.3% / 7.3%); for others, a subtype default is used
# until a write-up replaces it with the REIT's own printed number.
# Cap rates are judgments, by property type, until a write-up replaces one
# with the REIT's own printed number (NNN prints 7.3% for 2026 deals).
# A single 7% for everything made PSA (self-storage) -73% and PLD (industrial)
# -37% on the first live run: those trade near 5-5.5% privately.
REIT_SUBTYPE = {
    "NNN": "net_lease", "O": "net_lease", "ADC": "net_lease", "EPRT": "net_lease",
    "FCPT": "net_lease", "WPC": "net_lease", "VICI": "gaming", "GLPI": "gaming",
    "SPG": "mall", "PLD": "industrial", "PSA": "storage", "EXR": "storage",
}
SUBTYPE_CAP = {"net_lease": 0.070, "gaming": 0.070, "mall": 0.065, "industrial": 0.050,
               "storage": 0.055}
REIT_CAP_RATES: dict[str, tuple[float, str]] = {
    "NNN": (0.073, "NNN's own 9M-2026 acquisition and disposition cap rate, 10-Q "
                   "0001193125-26-446273"),
}


def reit_cap_rate(ticker: str) -> tuple[float, str]:
    if ticker in REIT_CAP_RATES:
        return REIT_CAP_RATES[ticker]
    sub = REIT_SUBTYPE.get(ticker, "net_lease")
    return SUBTYPE_CAP[sub], (f"typical private-market cap rate for US {sub.replace('_', ' ')} "
                              "property; replace with the REIT's own printed number")


def model_reit_nav(ticker: str, facts: dict, price: Fact) -> Model:
    """NAV the Skeena way, for property: value today's property cash earnings
    at a cap rate, less debt, plus cash. Cash earnings = EBITDAre (NAREIT's
    definition: net income + interest + taxes + D&A + impairments - gains on
    sale), because every REIT files those lines; OperatingIncomeLoss is missing
    for O and FCPT."""
    m = Model()
    at = balance_sheet_date(facts)
    ni = first_ttm(facts, "NetIncomeLoss", "ProfitLoss", "NetIncomeLossAvailableToCommonStockholdersBasic")
    intx = first_ttm(facts, "InterestExpense", "InterestExpenseNonoperating", "InterestExpenseDebt",
                     "InterestExpenseOperating", "InterestAndDebtExpense")
    tax = ttm(facts, "IncomeTaxExpenseBenefit")
    da = first_ttm(facts, "DepreciationAndAmortization", "DepreciationDepletionAndAmortization",
                   "RealEstateDepreciationAndAmortization", "DepreciationAmortizationAndAccretionNet")
    if da is None:
        da = Fact("D&A", 0.0, "judgment:no D&A tag filed; leases booked as financing receivables "
                              "(e.g. VICI, GLPI) are not depreciated")
    imp = first_ttm(facts, "ImpairmentOfRealEstate", "AssetImpairmentCharges")
    gains = first_ttm(facts, "GainsLossesOnSalesOfInvestmentRealEstate", "GainLossOnSaleOfProperties")
    sh = shares_outstanding(facts)
    cash = cash_at(facts, at)
    debt, debt_parts = total_debt(facts, at) if at else (None, [])
    liab = instant(facts, "Liabilities", at) if at else None
    missing = [n for n, v in [("net income", ni), ("interest", intx), ("shares", sh),
                              ("cash", cash), ("debt", debt)] if v is None]
    if missing:
        m.status, m.notes = "NO_DATA", [f"Missing in XBRL: {', '.join(missing)}"]
        return m
    adds = [x for x in (tax, da, imp) if x]
    noi = calc("Property cash earnings (EBITDAre, TTM)",
               ni.value + intx.value + sum(x.value for x in adds) - (gains.value if gains else 0.0),
               "net income + interest + taxes + D&A + impairments - gains on sale")
    cap_v, cap_why = reit_cap_rate(ticker)
    cap = Fact("Cap rate", cap_v, f"judgment:{cap_why}", "ratio")
    gav = calc("Property value", noi.value / cap.value, "NOI / cap rate")
    nav = calc("NAV", gav.value - debt.value + cash.value, "property value - debt + cash")
    vps = calc("NAV per share", nav.value / sh.value, "NAV / shares", "USD/share")
    m.facts += [price, ni, intx, *adds] + ([gains] if gains else []) + [
        noi, cap, gav, cash, *debt_parts, debt, sh, nav, vps]
    m.value_per_share = vps.value
    if liab and debt.value < 0.4 * liab.value:
        m.notes.append(f"Debt found (${debt.value/1e6:,.0f}M) is under 40% of total liabilities "
                       f"(${liab.value/1e6:,.0f}M); a debt tag may be missing. Check the balance sheet.")
    ev = price.value * sh.value + debt.value - cash.value
    implied = calc("Cap rate the price implies", noi.value / ev, "NOI / (market cap + debt - cash)",
                   "ratio")
    m.facts.append(implied)
    m.theses.append(
        f"What the price pays for: a {implied.value:.2%} cap rate on today's properties, against "
        f"{cap.value:.2%} used here. A lower implied cap rate means the market prices the "
        "properties richer than they trade privately.")
    if da.value > 0:
        ffo = calc("FFO (TTM)", ni.value + da.value + (imp.value if imp else 0.0)
                   - (gains.value if gains else 0.0),
                   "net income + D&A + impairments - gains on sale")
        m.facts.append(ffo)
        m.theses.append(f"Price is {price.value * sh.value / ffo.value:.1f}x FFO.")
    for dc in (-0.005, 0.005):
        alt = (noi.value / (cap.value + dc) - debt.value + cash.value) / sh.value
        m.sensitivity.append(f"Cap rate {cap.value + dc:.2%}: ${alt:,.2f} a share")
    return m


def load_mining_inputs() -> dict:
    try:
        return json.loads(MINING_INPUTS_PATH.read_text())
    except Exception:
        return {}


def model_mining_nav(ticker: str, facts: dict, price: Fact, metal_price: Optional[Fact],
                     inputs: Optional[dict] = None) -> Model:
    """Skeena's method: add up each year's free cash flow until the reserves run
    out, discount at 5% mid-year, no terminal value, less debt plus cash.

    Reserves, production and AISC are not in XBRL; they come from the S-K 1300
    technical report and are hand-entered with a citation in
    data/fundamental_trial_mining_inputs.json. No inputs -> no call."""
    m = Model()
    inp = (inputs if inputs is not None else load_mining_inputs()).get(ticker)
    if not inp:
        m.status = "NEEDS_INPUTS"
        m.notes.append(f"Add {ticker} to {MINING_INPUTS_PATH.name}: reserves_oz, "
                       "production_oz_per_year, aisc_per_oz, each with its source.")
        return m
    if metal_price is None:
        m.status, m.notes = "NO_DATA", ["No gold price"]
        return m
    at = balance_sheet_date(facts)
    sh = shares_outstanding(facts)
    cash = cash_at(facts, at)
    debt, debt_parts = total_debt(facts, at) if at else (None, [])
    if not (sh and cash and debt):
        m.status, m.notes = "NO_DATA", ["Missing shares, cash or debt in XBRL"]
        return m
    res = Fact("Reserves (oz)", float(inp["reserves_oz"]),
               f"inputs:{inp['reserves_source']}", "oz")
    prod = Fact("Production per year (oz)", float(inp["production_oz_per_year"]),
                f"inputs:{inp['production_source']}", "oz")
    aisc = Fact("All-in sustaining cost", float(inp["aisc_per_oz"]),
                f"inputs:{inp['aisc_source']}", "USD/oz")
    tax = Fact("Tax rate", 0.30, "judgment:blended mining tax rate", "ratio")
    r = Fact("Discount rate", 0.05, "judgment:Jack's Skeena convention (5%, industry standard)",
             "ratio")
    life = calc("Mine life", res.value / prod.value, "reserves / production", "years")
    margin = calc("Margin per oz", metal_price.value - aisc.value, "gold price - AISC", "USD/oz")
    yearly = prod.value * margin.value * (1 - tax.value)
    full, frac = int(life.value), life.value - int(life.value)
    pv = sum(yearly / (1 + r.value) ** (y - 0.5) for y in range(1, full + 1))
    pv += frac * yearly / (1 + r.value) ** (full + frac / 2)
    pv_f = calc("PV of reserve cash flows", pv,
                "sum of production x margin x (1 - tax), discounted mid-year, until reserves run out")
    nav = calc("NAV", pv - debt.value + cash.value, "PV - debt + cash")
    vps = calc("NAV per share", nav.value / sh.value, "NAV / shares", "USD/share")
    m.facts += [price, metal_price, res, prod, aisc, tax, r, life, margin, pv_f, cash,
                *debt_parts, debt, sh, nav, vps]
    m.value_per_share = vps.value
    target = price.value * sh.value + debt.value - cash.value
    be = _solve(lambda g: sum(prod.value * (g - aisc.value) * (1 - tax.value) / (1 + r.value) ** (y - 0.5)
                              for y in range(1, full + 1)), target, 0, 20000)
    if be:
        m.facts.append(calc("Gold price the share price implies", be, "solve NAV(gold) = market EV",
                            "USD/oz"))
        m.theses.append(f"What the price pays for: gold at about ${be:,.0f}/oz held flat for the "
                        f"{life.value:.1f}-year reserve life, against ${metal_price.value:,.0f} today.")
    m.theses.append("Upside left out of the value: reserves added beyond today's report, and any "
                    "producer rerate (the Skeena lesson: keep it out of the target).")
    for dp in (-0.10, 0.10):
        g = metal_price.value * (1 + dp)
        alt_pv = sum(prod.value * (g - aisc.value) * (1 - tax.value) / (1 + r.value) ** (y - 0.5)
                     for y in range(1, full + 1))
        m.sensitivity.append(f"Gold ${g:,.0f}: ${(alt_pv - debt.value + cash.value) / sh.value:,.2f} a share")
    return m


# ── Write-up and call ────────────────────────────────────────────────────────
# Verdicts are SECTOR-RELATIVE. The first live run (2026-12-23) with absolute
# verdicts called 19 of 31 names AVOID, every staple among them: a mechanical
# 8% discount rate makes a whole sector look dear (the FE pod found the same,
# memory fe-valuation-fix). That measures the discount rate, not the company.
# The trial scores each call against its sector ETF, so the call must say
# whether a stock is cheap *against its sector peers* — Jack's own Skeena
# comparison was against peers on price to NAV.
MIN_PEERS_FOR_RELATIVE = 4
PEER_WINDOW_DAYS = 45


def verdict_for(upside: Optional[float], peer_median: Optional[float] = None) -> str:
    if upside is None:
        return "NONE"
    rel = upside - (peer_median or 0.0)
    if rel >= BUY_MARGIN:
        return "BUY"
    if rel <= AVOID_MARGIN:
        return "AVOID"
    return "PASS"


def _fmt(f: Fact) -> str:
    if f.unit == "ratio":
        return f"{f.value:.2%}"
    if f.unit == "shares":
        return f"{f.value / 1e6:,.2f}M"
    if f.unit == "years":
        return f"{f.value:,.1f}"
    if f.unit == "oz":
        return f"{f.value:,.0f}"
    if f.unit in ("USD/share", "USD/oz"):
        return f"${f.value:,.2f}"
    if abs(f.value) >= 1e6:
        return f"${f.value / 1e6:,.1f}M"
    return f"${f.value:,.2f}"


def render_writeup(c: dict, m: Model, price: Fact) -> str:
    s = SECTORS[c["sector"]]
    judg = [f for f in m.facts if f.is_judgment]
    lines = [
        f"# {c['ticker']}: {s['label']} — {c['verdict']}",
        "",
        f"Run {c['date']}. Price {_fmt(price)} ({price.source}). Benchmark {s['benchmark']}. "
        f"Model: {s['model']}. Status: {c['status']}. Paper trial only: no order is placed "
        "from this write-up.",
        "",
        "## Drivers",
        *[f"- {d}" for d in s["drivers"]],
        "",
        "## Theses",
        *[f"{i}. {t}" for i, t in enumerate(m.theses, 1)],
        "",
        "## What would prove us wrong (thesis-break exits)",
        *[f"- {k}" for k in s.get("kill_criteria", [])],
        "- Hard stop: price 25% below entry, whatever the reason",
        "",
        "## Model",
        "| Item | Value | Source |",
        "|---|---|---|",
        *[f"| {f.label} | {_fmt(f)} | {f.source} |" for f in m.facts],
        "",
    ]
    if m.sensitivity:
        lines += ["## Sensitivity", *[f"- {x}" for x in m.sensitivity], ""]
    lines += ["## Judgments", *[f"- {f.label}: {f.source[len('judgment:'):]}" for f in judg], ""]
    if m.notes:
        lines += ["## Notes for the reviewer", *[f"- {n}" for n in m.notes], ""]
    if c["upside"] is not None:
        pm = c.get("peer_median_upside")
        peer = (f"Sector peers' median: {pm:+.1%} (n={c['n_peers']}), so relative {c['upside'] - pm:+.1%}."
                if pm is not None else
                f"Fewer than {MIN_PEERS_FOR_RELATIVE} sector peers valued, so the call is absolute.")
        lines += [f"## Verdict: {c['verdict']}",
                  f"Value {m.value_per_share:,.2f} a share against {price.value:,.2f} "
                  f"({c['upside']:+.1%}). {peer} BUY needs {BUY_MARGIN:+.0%} or more, AVOID "
                  f"{AVOID_MARGIN:+.0%} or less; in between is PASS.", ""]
    fs = c.get("factset")
    if fs:
        lines += ["## Stage 2: FactSet consensus check", f"Status: {fs['status']}."]
        for f in fs.get("facts", []):
            lines.append(f"- {f['label']}: {f['value']:,.4g} ({f['source']})")
        if fs.get("implied_growth") is not None:
            lines.append(f"- Growth the price implies on consensus: {fs['implied_growth']:.1%} a year")
        if fs.get("target_price"):
            lines.append(f"- FactSet mean target price: ${fs['target_price']:,.2f}")
        lines.append("")
    lines.append(f"Traceability: {len(m.facts)} numbers, {len(untraced(m.facts))} untraced, "
                 f"{len(judg)} judgments.")
    return "\n".join(lines) + "\n"


def _load(path: Path, default):
    try:
        return json.loads(path.read_text())
    except Exception:
        return default


def _save(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2, default=str))
    tmp.replace(path)


def _fetch_facts(ticker: str) -> Optional[dict]:
    from fe_edgar_fundamentals import _get_cik, _fetch_facts_json
    cik = _get_cik(ticker)
    return _fetch_facts_json(ticker, cik) if cik else None


# A note that starts with one of these means a number may be wrong: no call.
DATA_WARNINGS = ("Debt found", "Split history unreadable")

SHARE_TAGS_UNITS = ("shares",)          # scaled up by a later split
PER_SHARE_UNITS = ("USD/shares",)       # scaled down by a later split


def _yahoo_splits(ticker: str) -> dict[str, float]:
    import yfinance as yf
    s = yf.Ticker(ticker).splits
    return {d.strftime("%Y-%m-%d"): float(r) for d, r in s.items() if float(r) > 0}


def adjust_for_splits(facts: dict, splits: dict[str, float], today: date) -> tuple[dict, list[str]]:
    """Put every share count / per-share value in today's shares.

    open-bugs I13 (2026-12-27): prices are Yahoo's split-adjusted closes but
    the SEC share counts are as filed. A split after the latest cover date
    left value per share = company / PRE-split count against a POST-split
    price: a 2:1 split doubled the upside (a false BUY), a reverse split
    halved it. Each value is scaled by the splits dated after the day it was
    FILED: filings restate earlier periods for a split (NVDA's 2025 10-K gives
    2020's share count in post-2021-split shares), so keying on the period end
    would apply those splits twice."""
    later = sorted((d, r) for d, r in (splits or {}).items()
                   if d <= today.isoformat() and r and r != 1.0)
    if not later:
        return facts, []
    import copy

    def factor(end: str) -> float:
        f = 1.0
        for d, r in later:
            if d > end:
                f *= r
        return f
    out = copy.deepcopy(facts)
    used = set()
    for ns in out.get("facts", {}).values():
        for node in ns.values():
            for unit, rows in (node.get("units") or {}).items():
                if unit not in SHARE_TAGS_UNITS + PER_SHARE_UNITS:
                    continue
                for e in rows:
                    when = str(e.get("filed") or e.get("end", ""))
                    f = factor(when)
                    if f != 1.0:
                        e["val"] = float(e["val"]) * f if unit in SHARE_TAGS_UNITS \
                            else float(e["val"]) / f
                        used.update(d for d, _ in later if d > when)
    # Say so only for splits after the newest filing: those change the count
    # the model uses. Older ones only restate history, every time.
    newest = max((str(e.get("filed") or e.get("end", ""))
                  for ns in out.get("facts", {}).values() for node in ns.values()
                  for u, rows in (node.get("units") or {}).items()
                  if u in SHARE_TAGS_UNITS for e in rows), default="")
    notes = [f"Share counts restated for the split of {d} ({r:g}:1, Yahoo split history)"
             for d, r in later if d in used and d > newest]
    return out, notes


def evaluate(ticker: str, *, facts_fn: Callable = _fetch_facts,
             closes_fn: Callable = _yahoo_closes, today: Optional[date] = None,
             mining_inputs: Optional[dict] = None,
             splits_fn: Optional[Callable] = None) -> tuple[dict, Model, Optional[Fact]]:
    """Build one stock's model. No verdict yet (that needs its peers)."""
    ticker = ticker.upper()
    today = today or date.today()
    sector = sector_of(ticker)
    if not sector:
        raise ValueError(f"{ticker} is not in the trial universe")
    price = price_fact(ticker, closes_fn, today)
    facts = facts_fn(ticker) if price is not None else None
    # The split history must come from the source that adjusted the prices:
    # Yahoo's for Yahoo closes; stubbed prices (tests) carry no splits.
    if splits_fn is None:
        splits_fn = _yahoo_splits if closes_fn is _yahoo_closes else (lambda t: {})
    split_notes = []
    if facts:
        try:
            facts, split_notes = adjust_for_splits(facts, splits_fn(ticker), today)
        except Exception as e:  # noqa: BLE001 — unknown splits: say so, no call
            split_notes = [f"Split history unreadable ({type(e).__name__}): share "
                           f"counts may predate a split"]
    if price is None or not facts:
        m = Model(status="NO_DATA", notes=["No price" if price is None else "No SEC facts"])
    else:
        kind = SECTORS[sector]["model"]
        if kind == "dcf":
            m = model_dcf(ticker, sector, facts, price)
        elif kind == "reit_nav":
            m = model_reit_nav(ticker, facts, price)
        else:
            gold = price_fact("GC=F", closes_fn, today)
            if gold:
                gold = Fact("Gold price (front-month future)", gold.value, gold.source, "USD/oz")
            m = model_mining_nav(ticker, facts, price, gold, mining_inputs)
    m.notes.extend(split_notes)
    if m.status == "OK" and untraced(m.facts):
        m.status = "UNTRACED"
        m.notes.append("Untraced: " + ", ".join(f.label for f in untraced(m.facts)))
    if m.status == "OK" and any(n.startswith(DATA_WARNINGS) for n in m.notes):
        m.status = "CHECK_DATA"
    upside = (m.value_per_share / price.value - 1
              if m.status == "OK" and m.value_per_share is not None and price.value > 0 else None)
    fr = funnel_rows().get(ticker.upper()) or {}
    c = {
        "ticker": ticker, "sector": sector, "benchmark": benchmark_of(ticker, sector),
        "peer_group": peer_group_of(ticker, sector), "lists": fr.get("lists") or {},
        "date": today.isoformat(), "price_date": price.source.split(":")[-1] if price else None,
        "price": price.value if price else None, "value_per_share": m.value_per_share,
        "cautious_value_per_share": next((f.value for f in m.facts
                                          if f.label == "Cautious value per share"), None),
        "upside": upside, "verdict": "NONE", "status": m.status,
        "n_facts": len(m.facts), "n_judgments": sum(f.is_judgment for f in m.facts),
        "n_untraced": len(untraced(m.facts)), "notes": m.notes, "scores": {},
        "growth_hist": m.growth_hist,
        # Every model number by its label, so a written kill criterion
        # ("Free cash flow (TTM)" < X) can be checked on each monthly rerun.
        "metrics": {f.label: f.value for f in m.facts
                    if isinstance(f.value, (int, float)) and math.isfinite(f.value)},
    }
    return c, m, price


def peer_upsides(calls: list[dict], sector: str, today: date, exclude: set[str]) -> dict[str, float]:
    """Latest valued upside per ticker in the sector, from recent ledger calls."""
    out: dict[str, tuple[str, float]] = {}
    for c in calls:
        if c.get("peer_group", c.get("sector")) != sector or c.get("upside") is None \
                or c["ticker"] in exclude:
            continue
        if (today - date.fromisoformat(c["date"])).days > PEER_WINDOW_DAYS:
            continue
        if c["ticker"] not in out or c["date"] >= out[c["ticker"]][0]:
            out[c["ticker"]] = (c["date"], c["upside"])
    return {t: u for t, (_, u) in out.items()}


def finalize(batch: list[tuple[dict, Model, Optional[Fact]]], ledger: list[dict],
             today: date, factset_entries: Optional[dict] = None) -> None:
    """Set each call's verdict against its sector peers (this batch + ledger)."""
    for c, m, price in batch:
        if c["upside"] is None:
            continue
        grp = c.get("peer_group", c["sector"])
        peers = {x["ticker"]: x["upside"] for x, _, _ in batch
                 if x.get("peer_group", x["sector"]) == grp and x["upside"] is not None
                 and x["ticker"] != c["ticker"]}
        older = peer_upsides(ledger, grp, today, exclude=set(peers) | {c["ticker"]})
        peers.update(older)
        if len(peers) >= MIN_PEERS_FOR_RELATIVE:
            c["peer_median_upside"] = statistics.median(peers.values())
            c["n_peers"] = len(peers)
        c["screen_verdict"] = verdict_for(c["upside"], c.get("peer_median_upside"))
        c["verdict"] = c["screen_verdict"]
        if c["screen_verdict"] == "BUY":
            fs = factset_confirm(c, factset_entries, today)
            c["factset"] = fs
            if fs["status"] in ("CONFIRMED", "CONTRARIAN"):
                # Jack, 2026-12-26: no buy without a written case that says
                # what would prove it wrong, in terms the code can check.
                th, why_not = thesis_for(c["ticker"], today)
                if th:
                    c["thesis"] = th
                    m.notes.append(f"FactSet stage: {fs['status']}, with a written thesis by "
                                   f"{th['written_by']} ({th['date']}): Jack must read it")
                    # The hand-built driver model is the value the case rests
                    # on; the automatic DCF here ignores stock pay and caps
                    # growth generically (Adobe 2026-12-27: $498 automatic vs
                    # $298 hand-built). Show both so nobody quotes the wrong one.
                    mv = th.get("model_value_per_share")
                    if isinstance(mv, (int, float)) and math.isfinite(mv) and mv > 0 and c.get("price"):
                        c["model_value_per_share"] = float(mv)
                        m.notes.append(f"Hand-built model (the thesis): ${mv:,.2f} a share, "
                                       f"{mv / c['price'] - 1:+.0%} vs price. Quote this one; the "
                                       f"automatic value above is a screen, not the case.")
                    # B18 (2026-12-27): ADBE got a BUY while its own "shares >
                    # 386M" kill already fired (SEC count 389.2M), so the
                    # executor's exit check would sell it right after buying.
                    # The case must hold on the day we buy it.
                    hits, _ = kill_hits(th.get("kill_criteria"), c)
                    if hits:
                        m.notes.append("Thesis already broken on entry: " + "; ".join(hits)
                                       + ". Fix the case or its sell trigger before any buy.")
                        c["verdict"] = "PASS"
                        continue
                    if c.get("model_value_per_share") and c["model_value_per_share"] <= c["price"]:
                        m.notes.append("Hand-built value is at or below the price: no margin "
                                       "of safety, so not a buy.")
                        c["verdict"] = "PASS"
                        continue
                    continue
                m.notes.append(f"FactSet stage: {fs['status']}; {why_not}")
                c["verdict"] = "PASS"
            else:
                # Not confident enough: the call is a PASS until FactSet agrees.
                c["verdict"] = "PASS"
                m.notes.append("Screen said BUY; FactSet stage: " + fs["status"] + (
                    f" (consensus value {fs['value_per_share']:,.2f}, {fs['upside']:+.1%})"
                    if fs.get("value_per_share") else ""))
    for c, m, price in batch:
        if price is not None:
            c["writeup"] = str((WRITEUP_DIR / f"{c['date']}_{c['ticker']}.md").relative_to(BASE_DIR))
            c["_markdown"] = render_writeup(c, m, price)


def board_checks(c: dict, enrich: Optional[Callable] = None) -> list[str]:
    """The First Eagle board's hard checks (fraud, management, moat, Piotroski,
    Altman, value trap, number sanity) on a trial BUY, run when its proposal is
    written. fe_executor refuses any proposal without an empty list here.
    Fails closed: if the checks cannot run, that is the reason."""
    try:
        import fe_board
        if enrich is None:
            from fe_pipeline import _run_multi_factor_analysis as enrich
        pick = {"ticker": c["ticker"], "current_price": c["price"],
                "intrinsic_value": c["value_per_share"],
                "margin_of_safety": 1 - c["price"] / c["value_per_share"],
                "data_source": "fundamental_trial"}
        out = enrich([pick])
        return fe_board.data_checks(out[0] if out else pick)
    except Exception as e:  # noqa: BLE001 — any failure is a reason, never a pass
        return [f"board checks could not run: {type(e).__name__}: {str(e)[:200]}"]


def record(batch: list[tuple[dict, Model, Optional[Fact]]]) -> None:
    """Append calls to the ledger, write each write-up, and list each BUY for
    Jack. Never places an order."""
    calls = _load(CALLS_PATH, [])
    props = _load(PROPOSALS_PATH, [])
    for c, m, price in batch:
        md = c.pop("_markdown", None)
        if md:
            p = BASE_DIR / c["writeup"]
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(md)
        # One call per name per day: a same-day rerun (e.g. after FactSet is
        # read) replaces the earlier call, or the scoreboard counts it twice.
        calls = [x for x in calls if not (x.get("ticker") == c["ticker"]
                                          and x.get("date") == c["date"])]
        calls.append(c)
        props = [x for x in props if not (x.get("ticker") == c["ticker"]
                                          and x.get("date") == c["date"]
                                          and x.get("status") == "awaiting_jack")]
        # B19 (2026-12-29): a later call takes back an older open case. The
        # Dec 27 ADBE BUY stayed awaiting_jack after the Dec 29 rerun said PASS,
        # so Jack could approve a case the code no longer backs. Only open
        # (awaiting_jack) cases change; anything Jack already decided is his.
        for x in props:
            if (x.get("ticker") == c["ticker"] and x.get("status") == "awaiting_jack"
                    and str(x.get("date", "")) < c["date"]):
                if c["verdict"] == "BUY":
                    x.update(status="superseded", superseded_by=c["date"])
                else:
                    why = next((n for n in m.notes if n.startswith(
                        ("Thesis already broken", "Hand-built value", "FactSet stage",
                         "Screen said BUY"))), "")
                    x.update(status="withdrawn", withdrawn_on=c["date"],
                             withdrawn_why=f"{c['date']} rerun: {c['verdict']} "
                                           f"({c.get('status', '')}) {why}".strip())
        if c["verdict"] == "BUY":
            checks = board_checks(c)
            # team stamps the source so a later executor can tag the order:
            # 81% of VM orders can't be tied to a team (ledger audit 2026-12-23).
            props.append({"ticker": c["ticker"], "date": c["date"], "price": c["price"],
                          "team": "first_eagle",   # every trial name is First Eagle's since 2026-12-23
                          "sector": c["sector"],
                          "value_per_share": c["value_per_share"], "upside": c["upside"],
                          "model_value_per_share": c.get("model_value_per_share"),
                          "cautious_value_per_share": c.get("cautious_value_per_share"),
                          "peer_median_upside": c.get("peer_median_upside"),
                          "factset_value_per_share": (c.get("factset") or {}).get("value_per_share"),
                          "factset_status": (c.get("factset") or {}).get("status"),
                          "writeup": c.get("writeup"),
                          "thesis": c.get("thesis"),
                          "kill_criteria": (c.get("thesis") or {}).get("kill_criteria"),
                          "board_checks": checks,
                          "status": "awaiting_jack" if not checks else "blocked_by_checks"})
    _save(CALLS_PATH, calls)
    _save(PROPOSALS_PATH, props)


def run_batch(tickers: list[str], *, save: bool = True, today: Optional[date] = None,
              factset_entries: Optional[dict] = None, **kw) -> list[dict]:
    today = today or date.today()
    batch = []
    for t in tickers:
        try:
            batch.append(evaluate(t, today=today, **kw))
        except Exception as e:      # one bad filing must not stop the batch
            logger.warning("%s: %s", t, e)
            # A name outside the universe has no template; benchmark_of and
            # peer_group_of need one, and raising here took the whole batch
            # down with a KeyError (FE practice run on live code, 2026-12-27).
            sec = sector_of(t)
            c = {"ticker": t, "sector": sec,
                 "benchmark": benchmark_of(t, sec) if sec else None,
                 "peer_group": peer_group_of(t, sec) if sec else None,
                 "date": today.isoformat(), "upside": None, "verdict": "NONE", "status": "ERROR",
                 "notes": [repr(e)], "scores": {}}
            batch.append((c, Model(status="ERROR"), None))
    finalize(batch, _load(CALLS_PATH, []), today, factset_entries)
    out = [dict(c) for c, _, _ in batch]
    if save:
        record(batch)
    return out


def write_up(ticker: str, *, save: bool = True, **kw) -> dict:
    return run_batch([ticker], save=save, **kw)[0]


def due_tickers(calls: list[dict], today: date, sector: Optional[str] = None) -> list[str]:
    last: dict[str, str] = {}
    for c in calls:
        last[c["ticker"]] = max(last.get(c["ticker"], ""), c["date"])
    out = []
    funnel = funnel_rows()
    if funnel:
        # The funnel replaces the four fixed sector lists as the universe.
        for t in sorted(set(funnel) | set(fe_candidates())):
            if sector and sector_of(t) != sector:
                continue
            d = last.get(t)
            if not d or (today - date.fromisoformat(d)).days >= REWRITE_AFTER_DAYS:
                out.append(t)
        return sorted(out, key=lambda t: last.get(t, ""))
    for k, s in SECTORS.items():
        if sector and k != sector:
            continue
        for t in (fe_candidates() if k == "fe_other" else s["tickers"]):
            if k == "fe_other" and sector_of(t, fe_ok=False):
                continue                     # already covered by its own sector
            d = last.get(t)
            if not d or (today - date.fromisoformat(d)).days >= REWRITE_AFTER_DAYS:
                out.append(t)
    # oldest (or never) first, interleaving sectors so calls accrue in all four
    return sorted(out, key=lambda t: last.get(t, ""))


# ── Stage 2: FactSet confirmation ────────────────────────────────────────────
# Jack (2026-12-23): "only invest in a company when you're confident in your
# theses and the model predicts a positive outcome", using FactSet. FactSet has
# no feed into Apex: a Claude session reads each candidate's FactSet pages one
# at a time (Estimate Summary, All Estimates) and records the few consensus
# numbers below, with the page and date, in data/fundamental_trial_factset.json:
#   {"GD": {"date": "2026-12-23", "fcf_per_share_fy2": 18.07, "fy2": "2027",
#           "sbc_per_share_fy2": 1.10,
#           "page": "my.apps.factset.com/.../estimate-summary/GD-US",
#           "target_price": 410.59, "notes": "..."}}
# A BUY reaches Jack only if the screen (SEC) AND this consensus model agree.
#
# sbc_per_share_fy2 is REQUIRED (2026-12-26). Consensus FCF is before stock
# pay, which is a real cost the buybacks only offset: for Adobe it was $5.75
# of $32.22 a share. Valuing pre-stock-pay FCF overstates every SaaS name, so
# an entry without it (0 is allowed, but must be written) stays NEEDS_FACTSET.
FACTSET_PATH = DATA_DIR / "fundamental_trial_factset.json"
FACTSET_MAX_AGE_DAYS = 14

# A CONTRARIAN name (FactSet says cheap, but the price implies shrinking cash
# flow) is a BUY only with a written thesis on why the market is wrong. Until
# 2026-12-23 nothing could record one, so every deep-value name the funnel
# finds (its cheapest-third step picks exactly these) ended as PASS forever.
# A reviewer writes it here; Jack reads it on the proposal before any yes:
#   {"CRUS": {"date": "2027-01-05", "written_by": "...",
#             "why_market_wrong": "...", "evidence": "... (filing/page cited)",
#             "what_proves_it_wrong": "..."}}
THESES_PATH = DATA_DIR / "fundamental_trial_theses.json"
THESIS_MAX_AGE_DAYS = 30
THESIS_MIN_CHARS = 200
THESIS_FIELDS = ("written_by", "why_market_wrong", "evidence", "what_proves_it_wrong")
# Jack, 2026-12-26: "write down what would prove us wrong before buying, and
# sell on that". At least one kill criterion must be checkable by code:
#   {"metric": "<a model label, e.g. Free cash flow (TTM)>" | "price" |
#              "factset_value_per_share", "op": "<", "value": 4.0e8,
#    "why": "FCF below $400M means the margin thesis failed"}
KILL_OPS = {"<": lambda a, b: a < b, "<=": lambda a, b: a <= b,
            ">": lambda a, b: a > b, ">=": lambda a, b: a >= b}


def kill_criteria_problems(kc) -> list[str]:
    if not isinstance(kc, list) or not kc:
        return ["no machine-checkable kill criteria"]
    bad = []
    for i, k in enumerate(kc):
        if not isinstance(k, dict):
            bad.append(f"kill criterion {i} is not a dict")
            continue
        v = k.get("value")
        if (not str(k.get("metric") or "").strip() or k.get("op") not in KILL_OPS
                or not isinstance(v, (int, float)) or not math.isfinite(v)
                or not str(k.get("why") or "").strip()):
            bad.append(f"kill criterion {i} needs metric, op (< <= > >=), numeric value and why")
    return bad


def call_metric(call: dict, metric: str):
    if metric == "price":
        return call.get("price")
    if metric == "factset_value_per_share":
        return (call.get("factset") or {}).get("value_per_share")
    return (call.get("metrics") or {}).get(metric)


def kill_hits(kc: list, call: dict) -> tuple[list[str], list[str]]:
    """(criteria that fired, criteria that couldn't be checked) on `call`."""
    hits, unchecked = [], []
    for k in kc or []:
        v = call_metric(call, str(k.get("metric")))
        if not isinstance(v, (int, float)) or not math.isfinite(v):
            unchecked.append(f"{k.get('metric')} not in the {call.get('date')} model")
        elif KILL_OPS[k["op"]](v, float(k["value"])):
            hits.append(f"{k['metric']} {v:,.4g} {k['op']} {float(k['value']):,.4g}: {k['why']}")
    return hits, unchecked


def thesis_for(ticker: str, today: date, theses: Optional[dict] = None) -> tuple[Optional[dict], str]:
    """(thesis, "") when a usable written thesis exists, else (None, why not)."""
    t = (theses if theses is not None else _load(THESES_PATH, {})).get(ticker.upper())
    if not t:
        return None, "no written thesis"
    missing = [f for f in THESIS_FIELDS if not str(t.get(f) or "").strip()]
    if missing:
        return None, f"thesis missing {', '.join(missing)}"
    try:
        age = (today - date.fromisoformat(str(t.get("date")))).days
    except ValueError:
        return None, "thesis has no valid date"
    if age > THESIS_MAX_AGE_DAYS or age < 0:
        return None, f"thesis is {age} days old"
    if len(str(t["why_market_wrong"]).strip()) < THESIS_MIN_CHARS:
        return None, f"thesis under {THESIS_MIN_CHARS} characters"
    kp = kill_criteria_problems(t.get("kill_criteria"))
    if kp:
        return None, "; ".join(kp)
    return t, ""
# Stage-2 growth, years 2-5: the company's own 3-yr revenue CAGR from its 10-Ks,
# held between -3% and +5%. A fixed 5% made shrinking Kraft Heinz look 112%
# cheap on 2.40 of consensus FCF/share. REITs: contractual rent escalators.
STAGE2_GROWTH_FLOOR, STAGE2_GROWTH_CAP = -0.03, 0.05
REIT_STAGE2_GROWTH = 0.015
FACTSET_TERMINAL = 0.025


def _per_share_dcf(fcf1: float, g: float, r: float, tg: float, years: int = 10) -> float:
    v, f = 0.0, fcf1
    for y in range(1, years + 1):
        if y > 1:
            f *= 1 + (g if y <= 5 else g + (tg - g) * (y - 5) / (years - 5))
        v += f / (1 + r) ** (y - 0.5)
    return v + f * (1 + tg) / (r - tg) / (1 + r) ** years


def factset_confirm(call: dict, entries: Optional[dict] = None,
                    today: Optional[date] = None) -> dict:
    """Value the stock on FactSet consensus FCF/share. Returns a dict with
    status CONFIRMED | NOT_CONFIRMED | NEEDS_FACTSET and the traced facts."""
    today = today or date.today()
    e = (entries if entries is not None else _load(FACTSET_PATH, {})).get(call["ticker"])
    if not e or (today - date.fromisoformat(e["date"])).days > FACTSET_MAX_AGE_DAYS:
        return {"status": "NEEDS_FACTSET"}
    sbc = e.get("sbc_per_share_fy2")
    if not isinstance(sbc, (int, float)) or not math.isfinite(sbc) or sbc < 0:
        return {"status": "NEEDS_FACTSET",
                "why": "entry has no sbc_per_share_fy2 (stock pay per share; 0 if none)"}
    r = SECTORS[call["sector"]].get("discount_rate", 0.085)
    src = f"factset:{e['page']}:{e['date']}"
    if call["sector"] == "reits" or call.get("growth_hist") is None:
        g = Fact("Growth, years 2-5", REIT_STAGE2_GROWTH,
                 "judgment:typical contractual rent escalators (1-2% a year)", "ratio")
    else:
        g = Fact("Growth, years 2-5",
                 max(STAGE2_GROWTH_FLOOR, min(call["growth_hist"], STAGE2_GROWTH_CAP)),
                 f"judgment:3-yr revenue CAGR from the 10-Ks ({call['growth_hist']:.1%}), held "
                 "between -3% and +5%", "ratio")
    owner = e["fcf_per_share_fy2"] - sbc
    facts = [Fact(f"Consensus FCF/share FY{e['fy2']}", e["fcf_per_share_fy2"], src, "USD/share"),
             Fact(f"Stock pay/share FY{e['fy2']}", sbc, src, "USD/share"),
             calc("Owner FCF/share", owner, "consensus FCF/share - stock pay/share", "USD/share"),
             g, Fact("Discount rate", r, "judgment:sector cost of capital", "ratio")]
    v = _per_share_dcf(owner, g.value, r, FACTSET_TERMINAL)
    up = v / call["price"] - 1
    implied = _solve(lambda g: _per_share_dcf(owner, g, r, FACTSET_TERMINAL),
                     call["price"], -0.30, 0.30)
    facts.append(calc("Value per share (FactSet consensus)", v, "per-share DCF of consensus FCF",
                      "USD/share"))
    if up < BUY_MARGIN:
        status = "NOT_CONFIRMED"
    elif implied is None or implied < STAGE2_GROWTH_FLOOR:
        # The price implies cash flow shrinking more than 3% a year for years,
        # so the model says "cheap" only because it disagrees with the market. That is a bet against the market
        # (VICI, GLPI, KHC, GIS on 2026-12-23: 10%+ FCF yields). Jack's rule is
        # "only when you're confident in the theses", so this needs a written
        # thesis on why the market is wrong before it can be a BUY.
        status = "CONTRARIAN"
    else:
        status = "CONFIRMED"
    return {"status": status,
            "value_per_share": v, "upside": up, "implied_growth": implied,
            "target_price": e.get("target_price"), "facts": [asdict(f) for f in facts],
            "all_traced": not untraced(facts)}


# ── Monthly five (Jack, 2026-12-23) ──────────────────────────────────────────
# First Eagle is the only active team and the long book. Each month: screen the
# whole universe (cheap, scored calls), then pick about five names for the full
# TBC write-up (FactSet consensus, drivers, theses, kill criteria) and buy only
# those whose theses hold and whose model shows clear upside. Some months, none.
MONTHLY_N = 5
# Jack, 2026-12-26: "do one company really well first, then go up to 5 a
# month; skip a month if nothing passes". Until Jack has decided on one FE
# proposal (approved, bought or turned down), the month models one name.
MONTHLY_N_FIRST = 1
DECIDED_STATUSES = {"approved_by_jack", "ordered", "filled", "rejected_by_jack"}


def monthly_n(proposals: Optional[list] = None) -> int:
    props = proposals if proposals is not None else _load(PROPOSALS_PATH, [])
    return MONTHLY_N if any(p.get("status") in DECIDED_STATUSES for p in props) else MONTHLY_N_FIRST
MONTHLY_PER_SECTOR = 2
MONTHLY_RECOVER_DAYS = 90       # don't re-model a name inside a quarter
_FS_RANK = {"CONFIRMED": 0, "CONTRARIAN": 1, "NEEDS_FACTSET": 2, "NOT_CONFIRMED": 3}


def select_monthly(calls: list[dict], today: date, modeled: Optional[dict] = None,
                   n: int = MONTHLY_N) -> list[dict]:
    """The month's names for full models. Uses each ticker's latest screen call.
    Order: FactSet-confirmed first, then contrarian, then unchecked, then the
    rest; inside each, by upside (FactSet's if any, else the screen's
    sector-relative upside). At most two per sector so all four get tested."""
    modeled = modeled or {}
    latest: dict[str, dict] = {}
    for c in calls:
        if c.get("upside") is None or c.get("status") != "OK":
            continue
        if c["ticker"] not in latest or c["date"] >= latest[c["ticker"]]["date"]:
            latest[c["ticker"]] = c

    def key(c):
        fs = c.get("factset") or {}
        rel = c["upside"] - (c.get("peer_median_upside") or 0.0)
        return (_FS_RANK.get(fs.get("status"), 2), -(fs.get("upside", rel)))

    out, per = [], {}
    for c in sorted(latest.values(), key=key):
        last = modeled.get(c["ticker"])
        if last and (today - date.fromisoformat(last)).days < MONTHLY_RECOVER_DAYS:
            continue
        grp = c.get("peer_group", c["sector"])
        if c.get("screen_verdict") == "AVOID" or per.get(grp, 0) >= MONTHLY_PER_SECTOR:
            continue
        per[grp] = per.get(grp, 0) + 1
        out.append(c)
        if len(out) == n:
            break
    return out


# ── Scoring every call ───────────────────────────────────────────────────────
def score_calls(calls: list[dict], closes_fn: Callable = _yahoo_closes,
                today: Optional[date] = None) -> int:
    """Fill each call's 20/60-trading-day return vs its sector ETF, starting the
    close after the call (so the call can't see its own day). Returns how many
    scores were added."""
    today = today or date.today()
    added = 0
    for c in calls:
        if c.get("verdict") not in ("BUY", "PASS", "AVOID"):
            continue
        need = [h for h in SCORE_HORIZONS if str(h) not in c.get("scores", {})]
        if not need:
            continue
        d0 = date.fromisoformat(c["date"])
        s = closes_fn(c["ticker"], d0, today)
        b = closes_fn(c["benchmark"], d0, today)
        days = sorted(d for d in s if d in b and d > c["date"])
        for h in need:
            if len(days) > h:
                a, z = days[0], days[h]
                exc = (s[z] / s[a] - 1) - (b[z] / b[a] - 1)
                c.setdefault("scores", {})[str(h)] = {"from": a, "to": z, "excess": exc}
                added += 1
    return added


def scoreboard(calls: list[dict], horizon: int = 20) -> dict:
    rows = [c for c in calls if str(horizon) in c.get("scores", {})]
    by: dict[str, list[float]] = {}
    for c in rows:
        by.setdefault(c["verdict"], []).append(c["scores"][str(horizon)]["excess"])
    out = {"horizon": horizon, "n_scored": len(rows),
           "n_calls": sum(c.get("verdict") in ("BUY", "PASS", "AVOID") for c in calls),
           "by_verdict": {k: {"n": len(v), "mean_excess": statistics.mean(v),
                              "hit_rate": sum((x > 0) if k == "BUY" else (x < 0) if k == "AVOID"
                                              else (abs(x) < 0.05) for x in v) / len(v)}
                          for k, v in by.items()}}
    pairs = [(c["upside"], c["scores"][str(horizon)]["excess"]) for c in rows
             if c.get("upside") is not None]
    if len(pairs) >= 3:
        out["rank_ic"] = _spearman([p[0] for p in pairs], [p[1] for p in pairs])
    if "BUY" in by and "AVOID" in by:
        out["buy_minus_avoid"] = statistics.mean(by["BUY"]) - statistics.mean(by["AVOID"])
    # ~39 scored calls detect +3%/20d at t=2 given the 9.3% spread measured 2026-12-23
    out["enough_to_judge"] = len(rows) >= 40
    return out


def _spearman(x: list[float], y: list[float]) -> Optional[float]:
    def ranks(v):
        order = sorted(range(len(v)), key=lambda i: v[i])
        r = [0.0] * len(v)
        for pos, i in enumerate(order):
            r[i] = float(pos)
        return r
    rx, ry = ranks(x), ranks(y)
    # Written out, not statistics.correlation: that is Python 3.10+, and on the Mac's
    # /usr/bin/python3 (3.9) the AttributeError was swallowed into rank_ic=None, so the
    # scoreboard reported "no signal" on one host and a number on the other.
    n = len(rx)
    if n < 2:
        return None
    mx, my = sum(rx) / n, sum(ry) / n
    sxy = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    sxx = sum((a - mx) ** 2 for a in rx)
    syy = sum((b - my) ** 2 for b in ry)
    if sxx == 0 or syy == 0:
        return None
    return sxy / (sxx * syy) ** 0.5


# ── CLI ──────────────────────────────────────────────────────────────────────
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--writeup", metavar="TICKER")
    ap.add_argument("--run", action="store_true", help="write up the next names due")
    ap.add_argument("--limit", type=int, default=10)
    ap.add_argument("--sector", choices=sorted(SECTORS),
                    help="fe_other = First Eagle board approvals outside the 4 sectors")
    ap.add_argument("--dry-run", action="store_true", help="print, record nothing")
    ap.add_argument("--monthly", action="store_true",
                    help="list this month's names for full TBC models")
    ap.add_argument("--score", action="store_true")
    ap.add_argument("--report", action="store_true")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.WARNING)
    if a.writeup:
        c = write_up(a.writeup, save=not a.dry_run)
        print(c.get("_markdown") or json.dumps(c, indent=2, default=str))
        return 0
    if a.run:
        calls = _load(CALLS_PATH, [])
        due = due_tickers(calls, date.today(), a.sector)[: a.limit]
        for c in run_batch(due, save=not a.dry_run):
            up = f"{c['upside']:+.1%}" if c.get("upside") is not None else ""
            pm = c.get("peer_median_upside")
            rel = f"(peers {pm:+.1%})" if pm is not None else ""
            print(f"{c['ticker']:6s} {c['sector']:8s} {c['status']:10s} {c['verdict']:6s} {up} {rel}")
        return 0
    if a.monthly:
        for c in select_monthly(_load(CALLS_PATH, []), date.today(), n=monthly_n()):
            fs = (c.get("factset") or {}).get("status", "NEEDS_FACTSET")
            print(f"{c['ticker']:6s} {c['sector']:8s} screen {c['upside']:+.1%}  FactSet: {fs}")
        return 0
    if a.score:
        calls = _load(CALLS_PATH, [])
        n = score_calls(calls)
        _save(CALLS_PATH, calls)
        print(f"added {n} scores")
        return 0
    if a.report:
        calls = _load(CALLS_PATH, [])
        for h in SCORE_HORIZONS:
            print(json.dumps(scoreboard(calls, h), indent=2, default=str))
        props = _load(PROPOSALS_PATH, [])
        print(f"BUY proposals awaiting Jack: {sum(p['status'] == 'awaiting_jack' for p in props)}")
        for st, label in (("NEEDS_FACTSET", "Screen BUYs waiting for a FactSet check"),
                          ("CONTRARIAN", "Cheap only if the market is wrong (need a written thesis)")):
            names = sorted({c["ticker"] for c in calls if (c.get("factset") or {}).get("status") == st})
            print(f"{label}: " + (", ".join(names) or "none"))
        return 0
    ap.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
