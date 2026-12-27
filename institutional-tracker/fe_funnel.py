#!/usr/bin/env python3
"""APEX CAPITAL — FIRST EAGLE IDEA FUNNEL (which companies get a full model)

Jack picked this on 2026-12-23 (option A of "Research how top investors find
stocks", /mnt/project-files/audit/2026-12-23-idea-sourcing.md, section 4). The
best investors start from REASONS TO LOOK, then a quality gate, then price.
A cheapness screen on four sectors (what fundamental_trial did) lagged the
market by 2.8%/yr in the 2012-2023 test, so the sector limit is gone.

    Step 0  universe   US-listed, market cap >= $1B, every sector except
                       banks, insurers, blank checks and biotech/pre-revenue
                       pharma (the TBC models can't value those).
    Step 1  lists      each name tagged by every list it is on:
                       insider   officer/director open-market buys (Form 4
                                 code P) in the last 90 days, from the daily
                                 Form 4 filings (the SEC's bulk dataset ends
                                 at 2026 Q1)
                       fund13f   new or +50% positions in the latest 13F of a
                                 fund list fixed in advance (FUNDS_13F)
                       cloud     price 30%+ below its 52-week high
                       spinoff   Form 10-12B registrant in the last 12 months
                       wishlist  top fifth on 5-year cash return on capital
                       (S&P index deletions: no free clean list; not built.)
    Step 2  quality    FCF positive in 4 of 5 years; return on capital above
                       the universe median; net debt / EBITDA under 3x (REITs
                       7x, ROC test skipped); Piotroski >= 5 and Altman not
                       distress (scoring suite, survivors only).
    Step 3  price      cheapest third within its own sector on EBIT/EV and
                       FCF yield together, so cheap sectors don't crowd out.
    Step 4  note       "why is it cheap": what the cloud or forced seller is,
                       and the 2-3 drivers a filing-based model can test.
                       Written by a session into the worksheet; no note, no pick.
    Step 5  pick 5     FactSet page check (session, page by page), then 5 with
                       the biggest gap, at most 2 per sector, from at least 3
                       lists, names on 2+ lists first.

The cheap-third survivors also become fundamental_trial's scored screen calls,
so every list's names are scored and the lists can be judged in 6-12 months.

No orders, no FactSet calls, no LLM. Data: SEC EDGAR (XBRL frames, daily form
index, Form 4, 13F) and daily prices from Yahoo.

    python3 fe_funnel.py --build        # fetch, gate, rank, tag -> worksheet
    python3 fe_funnel.py --report
    python3 fe_funnel.py --pick         # after notes + FactSet are filled in
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import os
import re
import statistics
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable, Optional

logger = logging.getLogger("fe_funnel")
BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
CACHE_DIR = DATA_DIR / "fe_funnel_cache"
WORKSHEET_PATH = DATA_DIR / "fe_funnel_latest.json"

MIN_MARKET_CAP = 1e9
MIN_PRICE = 3.0
FCF_YEARS_REQUIRED = 4          # of the last 5
MAX_NET_DEBT_EBITDA = 3.0
MAX_NET_DEBT_EBITDA_REIT = 7.0
CLOUD_DRAWDOWN = 0.30
INSIDER_DAYS = 90
INSIDER_MIN_USD = 25_000
FUND_ADD_RATIO = 1.5            # +50% shares counts as "sharply increased"
SPINOFF_DAYS = 365
WISHLIST_TOP = 0.20
CHEAP_FRACTION = 1 / 3
PIOTROSKI_MIN = 5
FINAL_N = 5
FINAL_PER_SECTOR = 2
FINAL_MIN_LISTS = 3

LISTS = ("insider", "fund13f", "cloud", "spinoff", "wishlist")

# Fixed in advance (2026-12-23), never chosen after looking at returns.
FUNDS_13F = {
    "First Eagle Investment Management": 1325447,
    "Baupost Group": 1061768,
    "Tweedy, Browne": 732905,
    "Southeastern Asset Management": 807985,
    "Berkshire Hathaway": 1067983,
    "Gotham Asset Management": 1510387,
    "Akre Capital Management": 1112520,
    "Markel Group": 1096343,
}

UA = {"User-Agent": "ApexCapital research-bot admin@apex-capital.invalid"}
_last_req = [0.0]


# ── SEC access (polite: <= ~8 requests a second, cached) ─────────────────────
def sec_get(url: str, cache: Optional[Path] = None, max_age_days: float = 1e9) -> bytes:
    if cache and cache.exists() and \
            (time.time() - cache.stat().st_mtime) < max_age_days * 86400:
        return cache.read_bytes()
    for attempt in range(4):
        wait = 0.13 - (time.time() - _last_req[0])
        if wait > 0:
            time.sleep(wait)
        _last_req[0] = time.time()
        try:
            body = urllib.request.urlopen(urllib.request.Request(url, headers=UA),
                                          timeout=60).read()
            if cache:
                cache.parent.mkdir(parents=True, exist_ok=True)
                cache.write_bytes(body)
            return body
        except Exception as e:
            if "404" in str(e):
                if cache:
                    cache.parent.mkdir(parents=True, exist_ok=True)
                    cache.write_bytes(b"")
                return b""
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"SEC fetch failed: {url}")


# ── Step 0: sectors and exclusions from SIC codes ────────────────────────────
def sector_for_sic(sic: Optional[int]) -> str:
    """A coarse GICS-like sector from the SEC's SIC code."""
    if sic is None:
        return "Unknown"
    s = int(sic)
    # Specific codes first: the SIC divisions file footwear under rubber,
    # schools and travel under services, ad agencies and patent owners oddly.
    if s in (3021, 3140, 3144, 3149) or 8200 <= s <= 8299 or 4720 <= s <= 4729:
        return "Consumer Discretionary"
    if 7310 <= s <= 7319:
        return "Communication"
    if s == 6794:
        return "Technology"
    if 1311 <= s <= 1389 or 2900 <= s <= 2999:
        return "Energy"
    if 1000 <= s <= 1499:
        return "Materials"
    if 100 <= s <= 999 or 2000 <= s <= 2199 or 2840 <= s <= 2844 \
            or 5140 <= s <= 5149 or 5400 <= s <= 5499 or s == 5912:
        return "Consumer Staples"
    if 2830 <= s <= 2836 or 3840 <= s <= 3851 or 5120 <= s <= 5129 \
            or 8000 <= s <= 8099 or s == 8731:
        return "Health Care"
    if 2200 <= s <= 2399 or 3711 <= s <= 3716 or 3900 <= s <= 3999 \
            or 5200 <= s <= 5999 or 7000 <= s <= 7099 or 7900 <= s <= 7999:
        return "Consumer Discretionary"
    if 2400 <= s <= 2699 or 2800 <= s <= 2829 or 2845 <= s <= 2899 or 3000 <= s <= 3399:
        return "Materials"
    if 2700 <= s <= 2799 or 4800 <= s <= 4899 or 7800 <= s <= 7899:
        return "Communication"
    if 3570 <= s <= 3579 or 3600 <= s <= 3699 or 3800 <= s <= 3839 \
            or 3860 <= s <= 3899 or 7370 <= s <= 7379:
        return "Technology"
    if 4900 <= s <= 4999:
        return "Utilities"
    if s == 6798 or 6500 <= s <= 6599:
        return "Real Estate"
    if 6000 <= s <= 6799:
        return "Financials"
    return "Industrials"


def excluded(sic: Optional[int], revenue: Optional[float], ebit: Optional[float]) -> Optional[str]:
    """Why the TBC models can't value this company, or None."""
    if sic is None:
        return "no SIC code"
    s = int(sic)
    if 6020 <= s <= 6099 or 6111 <= s <= 6163:
        return "bank or lender (needs a bank model)"
    if 6300 <= s <= 6411:
        return "insurer (needs an insurance model)"
    if s == 6770:
        return "blank-check company"
    if s in (2836, 8731) or (2830 <= s <= 2836 and ((revenue or 0) < 1e9 or (ebit or 0) <= 0)):
        return "biotech or pre-revenue pharma (a coin-flip on trials)"
    return None


def template_for(sic: Optional[int]) -> str:
    """Which fundamental_trial model values it."""
    if sic is not None and int(sic) == 6798:
        return "reits"
    if sic is not None and int(sic) == 1040:
        return "mining"
    return "fe_other"


# ── XBRL frames: one call per concept per period covers every filer ──────────
# Tag lists match fe_edgar_fundamentals (G1, 2026-12-26): one tag per
# concept left CAT, DOW and FCX with no net income, DUK/HRL with no revenue.
REVENUE_TAGS = ("Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax",
                "RevenueFromContractWithCustomerIncludingAssessedTax",
                "RegulatedAndUnregulatedOperatingRevenue", "RevenuesNetOfInterestExpense",
                "OperatingLeaseLeaseIncome")
NI_TAGS = ("NetIncomeLoss", "NetIncomeLossAvailableToCommonStockholdersBasic", "ProfitLoss")
DEBT_TAGS = ("LongTermDebt", "DebtLongtermAndShorttermCombinedAmount",
             "LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities",
             "LongTermDebtAndCapitalLeaseObligations")
# Same order as fundamental_trial.model_dcf (B17, 2026-12-27): LOPE tags capex
# PaymentsToAcquireProductiveAssets, so its screen FCF was OCF with no capex off.
CAPEX_TAGS = ("PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireProductiveAssets",
              "PaymentsForCapitalImprovements")
CASH_TAGS = ("CashAndCashEquivalentsAtCarryingValue",
             "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents")
DUR = ("OperatingIncomeLoss", *REVENUE_TAGS,
       "NetCashProvidedByUsedInOperatingActivities", *CAPEX_TAGS,
       "DepreciationDepletionAndAmortization", "DepreciationAndAmortization", *NI_TAGS)
INST = ("Assets", "LiabilitiesCurrent", *CASH_TAGS, *DEBT_TAGS,
        "LongTermDebtNoncurrent", "LongTermDebtCurrent")


def balance_periods(today: date) -> list[str]:
    """Balance-sheet frames to try, newest first (B16, 2026-12-27). Until
    then the screen read only last year's Dec 31 frame, up to a year stale
    by December, while shares came from the newest quarter."""
    return [f"CY{today.year}Q{q}I" for q in (4, 3, 2, 1)] + [f"CY{today.year - 1}Q4I"]


def fetch_frames(years: Iterable[int], instant, shares_periods: Iterable[str]) -> dict:
    """{concept: {period: {cik: value}}}. Cached for 7 days."""
    out: dict = {}

    def one(tax, concept, unit, period):
        raw = sec_get(f"https://data.sec.gov/api/xbrl/frames/{tax}/{concept}/{unit}/{period}.json",
                      CACHE_DIR / "frames" / f"{concept}_{period}.json", max_age_days=7)
        rows = json.loads(raw).get("data", []) if raw else []
        out.setdefault(concept, {})[period] = {int(r["cik"]): float(r["val"]) for r in rows}

    for y in years:
        for c in DUR:
            one("us-gaap", c, "USD", f"CY{y}")
    for p in ([instant] if isinstance(instant, str) else instant):
        for c in INST:
            one("us-gaap", c, "USD", p)
    for p in shares_periods:
        one("dei", "EntityCommonStockSharesOutstanding", "shares", p)
    return out


def _v(fr: dict, concept: str, period: str, cik: int) -> Optional[float]:
    return fr.get(concept, {}).get(period, {}).get(cik)


def _first(*vals):
    for v in vals:
        if v is not None:
            return v
    return None


def fundamentals(fr: dict, cik: int, years: list[int], instant,
                 shares_periods: list[str]) -> dict:
    """Per-company numbers the gate and the ranking need, from the frames."""
    yrs = {}
    for y in years:
        p = f"CY{y}"
        ebit = _v(fr, "OperatingIncomeLoss", p, cik)
        cfo = _v(fr, "NetCashProvidedByUsedInOperatingActivities", p, cik)
        capex = _first(*[_v(fr, t, p, cik) for t in CAPEX_TAGS])
        yrs[y] = {
            "revenue": _first(*[_v(fr, t, p, cik) for t in REVENUE_TAGS]),
            "ebit": ebit,
            "da": _first(_v(fr, "DepreciationDepletionAndAmortization", p, cik),
                         _v(fr, "DepreciationAndAmortization", p, cik)),
            "fcf": (cfo - (capex or 0.0)) if cfo is not None else None,
            "ni": _first(*[_v(fr, t, p, cik) for t in NI_TAGS]),
        }
    periods = [instant] if isinstance(instant, str) else list(instant)
    # Cash, assets and current liabilities all come from ONE period: the
    # newest quarter in which the company reported assets or cash (B16).
    bal = next((p for p in periods
                if _v(fr, "Assets", p, cik) is not None
                or any(_v(fr, t, p, cik) is not None for t in CASH_TAGS)),
               periods[0] if periods else None)

    def debt_at(p):
        d = _first(*[_v(fr, t, p, cik) for t in DEBT_TAGS])
        if d is None and _v(fr, "LongTermDebtNoncurrent", p, cik) is not None:
            d = (_v(fr, "LongTermDebtNoncurrent", p, cik)
                 + (_v(fr, "LongTermDebtCurrent", p, cik) or 0.0))
        return d

    # Debt missing in the newest quarter (10-Qs often tag it differently)
    # falls back to the newest older period that has it, never to zero.
    later = periods[periods.index(bal):] if bal in periods else periods
    debt = _first(*[debt_at(p) for p in later])
    return {
        "years": yrs,
        "balance_period": bal,
        "assets": _v(fr, "Assets", bal, cik),
        "cur_liab": _v(fr, "LiabilitiesCurrent", bal, cik),
        "cash": _first(*[_v(fr, t, bal, cik) for t in CASH_TAGS]),
        "debt": debt,
        # A screen can't tell "no debt" from "debt under a tag we don't read";
        # it treats it as 0 but says so, and the full model fails closed
        # (fundamental_trial.no_debt) before any buy.
        "debt_reported": debt is not None,
        "shares": _first(*[_v(fr, "EntityCommonStockSharesOutstanding", p, cik)
                           for p in shares_periods]),
    }


def metrics(f: dict, price: float, sic: Optional[int]) -> dict:
    """Market cap, EV, cheapness and quality numbers. None where unknowable."""
    ys = sorted(f["years"])
    last = next((f["years"][y] for y in reversed(ys) if f["years"][y]["ebit"] is not None), None)
    shares = f.get("shares")
    mc = price * shares if price and shares else None
    cash = f.get("cash") or 0.0
    debt = f.get("debt") or 0.0
    ev = mc + debt - cash if mc else None
    m = {"market_cap": mc, "ev": ev, "net_debt": debt - cash,
         "debt_reported": f.get("debt_reported", True)}
    if not last:
        return m
    ebit, da, fcf = last["ebit"], last.get("da"), last.get("fcf")
    ebitda = ebit + (da or 0.0)
    ic = (f["assets"] - cash - (f["cur_liab"] or 0.0)) if f.get("assets") and f.get("cur_liab") is not None else None
    m.update(
        revenue=last.get("revenue"), ebit=ebit, ebitda=ebitda, fcf=fcf,
        ey=ebit / ev if ev and ev > 0 else None,
        fcfy=fcf / mc if fcf is not None and mc else None,
        roc=ebit / ic if ic and ic > 0 else None,
        cash_roc=fcf / ic if fcf is not None and ic and ic > 0 else None,
        nd_ebitda=(debt - cash) / ebitda if ebitda > 0 else None,
        fcf_pos_years=sum(1 for y in ys[-5:] if (f["years"][y].get("fcf") or 0) > 0),
        cash_roc_5y=_avg_cash_roc(f, ic),
    )
    return m


def _avg_cash_roc(f: dict, ic: Optional[float]) -> Optional[float]:
    if not ic or ic <= 0:
        return None
    vals = [f["years"][y]["fcf"] / ic for y in sorted(f["years"])[-5:]
            if f["years"][y].get("fcf") is not None]
    return sum(vals) / len(vals) if len(vals) >= 4 else None


# ── Step 2: the quality gate ─────────────────────────────────────────────────
def quality_gate(m: dict, median_roc: Optional[float], is_reit: bool) -> list[str]:
    """Every reason it fails. Empty = passes. Missing data fails (closed)."""
    why = []
    if (m.get("fcf_pos_years") or 0) < FCF_YEARS_REQUIRED:
        why.append(f"FCF positive in {m.get('fcf_pos_years') or 0} of 5 years")
    nd = m.get("nd_ebitda")
    cap = MAX_NET_DEBT_EBITDA_REIT if is_reit else MAX_NET_DEBT_EBITDA
    if m.get("ebitda") is None or m["ebitda"] <= 0:
        why.append("EBITDA missing or not positive")
    elif nd is not None and nd >= cap:
        why.append(f"net debt / EBITDA {nd:.1f}x")
    if not is_reit:
        if m.get("roc") is None:
            why.append("return on capital unknown")
        elif median_roc is not None and m["roc"] <= median_roc:
            why.append(f"return on capital {m['roc']:.0%} not above median {median_roc:.0%}")
    return why


def scores_gate(scores: Optional[dict]) -> list[str]:
    """Piotroski and Altman from fe_scoring_suite.full_score."""
    if not isinstance(scores, dict):
        return ["scoring suite did not run"]
    why = []
    p = (scores.get("piotroski") or {}).get("score")
    if not isinstance(p, (int, float)) or isinstance(p, bool):
        why.append("Piotroski missing")
    elif p < PIOTROSKI_MIN:
        why.append(f"Piotroski {p} < {PIOTROSKI_MIN}")
    z = str((scores.get("altman") or {}).get("zone") or "").upper()
    if z in ("", "ERROR"):
        why.append("Altman missing")
    elif z == "DISTRESS":
        why.append("Altman distress")
    return why


# ── Step 3: cheapest third within each sector ────────────────────────────────
def _pct_ranks(vals: dict[str, float]) -> dict[str, float]:
    """Higher value -> higher rank in [0, 1]."""
    order = sorted(vals, key=lambda k: vals[k])
    n = len(order)
    return {k: (i / (n - 1) if n > 1 else 1.0) for i, k in enumerate(order)}


def cheap_third(rows: list[dict]) -> list[dict]:
    """Rows in the cheapest third of their sector (EBIT/EV and FCF yield)."""
    by_sector: dict[str, list[dict]] = {}
    for r in rows:
        if r.get("ey") is None or r.get("fcfy") is None:
            continue
        by_sector.setdefault(r["sector"], []).append(r)
    out = []
    for sector, rs in by_sector.items():
        ey = _pct_ranks({r["ticker"]: r["ey"] for r in rs})
        fy = _pct_ranks({r["ticker"]: r["fcfy"] for r in rs})
        for r in rs:
            r["cheap_rank"] = round((ey[r["ticker"]] + fy[r["ticker"]]) / 2, 4)
        keep = max(1, math.ceil(len(rs) * CHEAP_FRACTION))
        out += sorted(rs, key=lambda r: -r["cheap_rank"])[:keep]
    return out


# ── Step 1: the lists ────────────────────────────────────────────────────────
def daily_index_rows(day: date, forms: set[str]) -> list[tuple]:
    """(form, cik, date, path) rows from the SEC daily form index."""
    q = (day.month - 1) // 3 + 1
    url = f"https://www.sec.gov/Archives/edgar/daily-index/{day.year}/QTR{q}/form.{day:%Y%m%d}.idx"
    # Today's index is not published until evening, and holidays have none:
    # a missing day is no rows, not a failed funnel. Only past days are cached.
    try:
        raw = sec_get(url, CACHE_DIR / "idx" / f"form.{day:%Y%m%d}.idx"
                      if day < date.today() else None)
    except RuntimeError as e:
        logger.warning("daily index %s unavailable: %s", day, e)
        return []
    rows = []
    for line in raw.decode("latin-1").splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[0] not in forms:
            continue
        path = parts[-1]
        if not path.startswith("edgar/"):
            continue
        rows.append((parts[0], int(parts[-3]), parts[-2], path))
    return rows


def business_days(end: date, days: int) -> list[date]:
    return [end - timedelta(d) for d in range(1, days + 1)
            if (end - timedelta(d)).weekday() < 5]


def parse_form4(xml_text: str) -> list[dict]:
    """Open-market purchases (code P, acquired) by officers or directors."""
    m = re.search(r"<ownershipDocument>.*</ownershipDocument>", xml_text, re.S)
    if not m:
        return []
    try:
        root = ET.fromstring(m.group(0))
    except ET.ParseError:
        return []
    rel = root.find(".//reportingOwnerRelationship")
    is_officer = rel is not None and any(
        (rel.findtext(k) or "").strip().lower() in ("1", "true")
        for k in ("isOfficer", "isDirector"))
    if not is_officer:
        return []
    out = []
    for t in root.findall(".//nonDerivativeTransaction"):
        code = (t.findtext("transactionCoding/transactionCode") or "").strip()
        ad = (t.findtext("transactionAmounts/transactionAcquiredDisposedCode/value") or "").strip()
        if code != "P" or ad != "A":
            continue
        try:
            sh = float(t.findtext("transactionAmounts/transactionShares/value") or 0)
            px = float(t.findtext("transactionAmounts/transactionPricePerShare/value") or 0)
        except ValueError:
            continue
        out.append({"date": (t.findtext("transactionDate/value") or "")[:10],
                    "owner": root.findtext(".//reportingOwnerId/rptOwnerName") or "",
                    "usd": round(sh * px)})
    return out


def insider_buys(ciks: set[int], today: date, days: int = INSIDER_DAYS) -> dict[int, list[dict]]:
    """{issuer cik: [buys >= $25k]} from daily Form 4 filings."""
    out: dict[int, list[dict]] = {}
    for d in business_days(today, days):
        for form, cik, _, path in daily_index_rows(d, {"4"}):
            if cik not in ciks:
                continue
            acc = path.rsplit("/", 1)[-1]
            txt = sec_get("https://www.sec.gov/Archives/" + path,
                          CACHE_DIR / "form4" / acc).decode("utf-8", "replace")
            for b in parse_form4(txt):
                if b["usd"] >= INSIDER_MIN_USD:
                    out.setdefault(cik, []).append(b)
    return out


def spinoff_ciks(today: date, days: int = SPINOFF_DAYS) -> set[int]:
    """Registrants that filed a Form 10-12B (a spinoff registration)."""
    out = set()
    for d in business_days(today, days):
        for _, cik, _, _ in daily_index_rows(d, {"10-12B", "10-12B/A"}):
            out.add(cik)
    return out


_SUFFIX = re.compile(r"\b(INC|CORP|CORPORATION|CO|COMPANY|LTD|PLC|HOLDINGS?|GROUP|LP|LLC|"
                     r"THE|CL|CLASS|A|B|COM|NEW|DEL|N\.?V|S\.?A|AG|SA|TR)\b\.?")


def norm_name(s: str) -> str:
    s = re.sub(r"[^A-Z0-9 ]", " ", str(s).upper().replace("&", " AND "))
    return " ".join(_SUFFIX.sub(" ", s).split())


def _13f_holdings(fund_cik: int, accession: str) -> dict[str, dict]:
    """{cusip: {"name", "shares"}} from one 13F-HR information table."""
    acc_nd = accession.replace("-", "")
    idx = sec_get(f"https://www.sec.gov/Archives/edgar/data/{fund_cik}/{acc_nd}/index.json",
                  CACHE_DIR / "13f" / f"{acc_nd}_index.json")
    files = [i["name"] for i in json.loads(idx or b"{}").get("directory", {}).get("item", [])]
    xmls = [f for f in files if f.lower().endswith(".xml") and "primary_doc" not in f.lower()]
    out: dict[str, dict] = {}
    for f in xmls:
        raw = sec_get(f"https://www.sec.gov/Archives/edgar/data/{fund_cik}/{acc_nd}/{f}",
                      CACHE_DIR / "13f" / f"{acc_nd}_{f}").decode("utf-8", "replace")
        raw = re.sub(r'\sxmlns(:\w+)?="[^"]+"', "", raw)
        raw = re.sub(r"<(/?)\w+:", r"<\1", raw)
        try:
            root = ET.fromstring(raw)
        except ET.ParseError:
            continue
        for it in root.iter("infoTable"):
            cusip = (it.findtext("cusip") or "").strip().upper()
            if not cusip:
                continue
            try:
                sh = float(it.findtext("shrsOrPrnAmt/sshPrnamt") or 0)
            except ValueError:
                sh = 0.0
            row = out.setdefault(cusip, {"name": it.findtext("nameOfIssuer") or "", "shares": 0.0})
            row["shares"] += sh
    return out


def fund_new_positions(funds: dict[str, int] = FUNDS_13F) -> dict[str, list[str]]:
    """{normalized issuer name: [fund, ...]} for new or +50% positions in each
    fund's latest 13F-HR against the one before."""
    out: dict[str, list[str]] = {}
    for fund, cik in funds.items():
        sub = json.loads(sec_get(f"https://data.sec.gov/submissions/CIK{cik:010d}.json",
                                 CACHE_DIR / "13f" / f"sub_{cik}.json", max_age_days=7) or b"{}")
        rec = sub.get("filings", {}).get("recent", {})
        accs = [a for a, f in zip(rec.get("accessionNumber", []), rec.get("form", []))
                if f == "13F-HR"][:2]
        if len(accs) < 2:
            logger.warning("13F: %s has fewer than two 13F-HR filings", fund)
            continue
        new, old = _13f_holdings(cik, accs[0]), _13f_holdings(cik, accs[1])
        for cusip, h in new.items():
            prev = old.get(cusip, {}).get("shares", 0.0)
            if h["shares"] > 0 and (prev == 0 or h["shares"] >= prev * FUND_ADD_RATIO):
                out.setdefault(norm_name(h["name"]), []).append(fund)
    return out


# ── prices ───────────────────────────────────────────────────────────────────
def yahoo_year(tickers: list[str]) -> dict[str, dict]:
    """{ticker: {"price", "high_52w"}} from one year of daily closes. Cached
    for the day, so a rerun after a fix doesn't re-download 4,000 tickers."""
    cache = CACHE_DIR / f"prices_{date.today():%Y%m%d}.json"
    if cache.exists():
        got = json.loads(cache.read_text())
        if set(tickers) <= set(got) | set(got.get("_missing", [])):
            return {t: got[t] for t in tickers if t in got}
    out = _yahoo_year(tickers)
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({**out, "_missing": sorted(set(tickers) - set(out))}))
    return out


def _yahoo_year(tickers: list[str]) -> dict[str, dict]:
    import yfinance as yf
    out = {}
    for i in range(0, len(tickers), 200):
        chunk = tickers[i:i + 200]
        try:
            df = yf.download([t.replace(".", "-") for t in chunk], period="1y", timeout=20,
                             auto_adjust=False, progress=False, threads=True, group_by="ticker")
            logger.info("prices %d/%d", min(i + 200, len(tickers)), len(tickers))
        except Exception as e:
            logger.warning("prices chunk %d failed: %s", i, e)
            continue
        for t in chunk:
            try:
                s = (df[t.replace(".", "-")]["Close"] if len(chunk) > 1 else df["Close"]).dropna()
            except Exception:
                continue
            if len(s) >= 150:
                out[t] = {"price": float(s.iloc[-1]), "high_52w": float(s.max()),
                          "price_date": str(s.index[-1])[:10]}
    return out


def sic_codes(ciks: Iterable[int]) -> dict[int, Optional[int]]:
    """SIC per CIK from the submissions API, cached for 90 days."""
    path = CACHE_DIR / "sic.json"
    cache = json.loads(path.read_text()) if path.exists() else {}
    for cik in ciks:
        if str(cik) in cache:
            continue
        raw = sec_get(f"https://data.sec.gov/submissions/CIK{cik:010d}.json")
        try:
            d = json.loads(raw)
            cache[str(cik)] = {"sic": int(d["sic"]) if d.get("sic") else None,
                               "name": d.get("name")}
        except Exception:
            cache[str(cik)] = {"sic": None, "name": None}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cache))
    return {int(k): v.get("sic") for k, v in cache.items()}


# ── the whole funnel ─────────────────────────────────────────────────────────
def build(today: Optional[date] = None, *, prices_fn: Callable = yahoo_year,
          scores_fn: Optional[Callable] = None, lists_fn: Optional[Callable] = None) -> dict:
    today = today or date.today()
    years = list(range(today.year - 5, today.year))            # e.g. 2021-2025
    instant = balance_periods(today)
    shares_periods = [f"CY{today.year}Q{q}I" for q in (4, 3, 2, 1)] + [f"CY{today.year - 1}Q4I"]
    fr = fetch_frames(years, instant, shares_periods)

    tick = json.loads(sec_get("https://www.sec.gov/files/company_tickers_exchange.json",
                              CACHE_DIR / "company_tickers_exchange.json", max_age_days=7))
    fields = tick["fields"]
    names, tickers = {}, {}
    for row in tick["data"]:
        r = dict(zip(fields, row))
        if r.get("exchange") not in ("NYSE", "Nasdaq", "NYSE American", "CBOE"):
            continue
        cik = int(r["cik"])
        if cik in tickers:                       # first listed class only
            continue
        tickers[cik], names[cik] = str(r["ticker"]).upper(), r.get("name") or ""

    have = {c for c in tickers if any(_v(fr, "EntityCommonStockSharesOutstanding", p, c)
                                      for p in shares_periods)}
    px = prices_fn(sorted(tickers[c] for c in have))
    rows, n_excl = [], {}
    pre = []
    for cik in have:
        t = tickers[cik]
        p = px.get(t)
        if not p or p["price"] < MIN_PRICE:
            continue
        f = fundamentals(fr, cik, years, instant, shares_periods)
        m = metrics(f, p["price"], None)
        if not m.get("market_cap") or m["market_cap"] < MIN_MARKET_CAP:
            continue
        pre.append((cik, t, p, f, m))
    sics = sic_codes([c for c, *_ in pre])
    for cik, t, p, f, m in pre:
        sic = sics.get(cik)
        why = excluded(sic, m.get("revenue"), m.get("ebit"))
        if why:
            n_excl[why] = n_excl.get(why, 0) + 1
            continue
        rows.append({"ticker": t, "cik": cik, "name": names[cik], "sic": sic,
                     "sector": sector_for_sic(sic), "template": template_for(sic),
                     "price": p["price"], "price_date": p["price_date"],
                     "balance_period": f.get("balance_period"),
                     "high_52w": p["high_52w"],
                     "drawdown": 1 - p["price"] / p["high_52w"] if p["high_52w"] else None,
                     **{k: (round(v, 4) if isinstance(v, float) else v) for k, v in m.items()}})

    rocs = [r["roc"] for r in rows if r.get("roc") is not None and r["template"] != "reits"]
    median_roc = statistics.median(rocs) if rocs else None
    for r in rows:
        r["gate"] = quality_gate(r, median_roc, r["template"] == "reits")
    gated = [r for r in rows if not r["gate"]]

    # wish list: top fifth on 5-year cash ROC among quality names
    wl = sorted((r for r in gated if r.get("cash_roc_5y") is not None),
                key=lambda r: -r["cash_roc_5y"])
    wish = {r["ticker"] for r in wl[:max(1, int(len(wl) * WISHLIST_TOP))]}

    cheap = cheap_third(gated)
    ciks = {r["cik"] for r in cheap}
    if lists_fn:
        L = lists_fn(ciks, today)
    else:
        L = {"insider": insider_buys(ciks, today),
             "spinoff": spinoff_ciks(today),
             "fund13f": fund_new_positions()}
    for r in cheap:
        tags = {}
        if L["insider"].get(r["cik"]):
            b = L["insider"][r["cik"]]
            tags["insider"] = f"{len(b)} buy(s), ${sum(x['usd'] for x in b):,.0f}"
        funds = L["fund13f"].get(norm_name(r["name"]))
        if funds:
            tags["fund13f"] = ", ".join(sorted(set(funds)))
        if (r.get("drawdown") or 0) >= CLOUD_DRAWDOWN:
            tags["cloud"] = f"{r['drawdown']:.0%} below 52-week high"
        if r["cik"] in L["spinoff"]:
            tags["spinoff"] = "Form 10-12B in the last 12 months"
        if r["ticker"] in wish:
            tags["wishlist"] = f"5y cash ROC {r['cash_roc_5y']:.0%}"
        r["lists"] = tags

    tagged = [r for r in cheap if r["lists"]]
    if scores_fn is None:
        try:
            from fe_scoring_suite import full_score as scores_fn
        except Exception as e:
            logger.warning("scoring suite unavailable: %s", e)
            scores_fn = lambda t: None    # noqa: E731  -> every name fails closed
    for r in tagged:
        try:
            s = scores_fn(r["ticker"])
        except Exception as e:
            s, r["scores_error"] = None, str(e)[:200]
        r["scores"] = {"piotroski": (s or {}).get("piotroski", {}).get("score") if s else None,
                       "altman": (s or {}).get("altman", {}).get("zone") if s else None}
        r["score_gate"] = scores_gate(s)
    survivors = [r for r in tagged if not r["score_gate"]]
    for r in survivors:
        r.setdefault("why_cheap", "")
        r.setdefault("factset", {})

    ws = {"generated_at": datetime.now(timezone.utc).isoformat(), "as_of": today.isoformat(),
          "method": "fe_funnel option A (idea-sourcing 2026-12-23 section 4)",
          "counts": {"priced_1b_plus": len(rows) + sum(n_excl.values()),
                     "excluded": n_excl, "universe": len(rows), "quality": len(gated),
                     "cheap_third": len(cheap), "on_a_list": len(tagged),
                     "survivors": len(survivors),
                     "by_list": {k: sum(1 for r in tagged if k in r["lists"]) for k in LISTS}},
          "median_roc": median_roc, "survivors": survivors,
          "dropped_by_scores": [{"ticker": r["ticker"], "why": r["score_gate"]}
                                for r in tagged if r["score_gate"]],
          "picks": []}
    return ws


# ── Step 5: the final five ───────────────────────────────────────────────────
def pick_final(survivors: list[dict], n: int = FINAL_N) -> list[dict]:
    """Needs a why-cheap note. Names on 2+ lists first, then the biggest gap
    (FactSet's if checked, else the cheapness rank); at most 2 per sector;
    the five must span at least 3 lists (swap in the best name that adds one)."""
    ok = [r for r in survivors if str(r.get("why_cheap") or "").strip()]

    def gap(r):
        g = (r.get("factset") or {}).get("upside")
        return g if isinstance(g, (int, float)) else (r.get("cheap_rank") or 0) - 1

    ranked = sorted(ok, key=lambda r: (-min(len(r.get("lists") or {}), 2), -gap(r)))
    picks, per = [], {}
    for r in ranked:
        if per.get(r["sector"], 0) >= FINAL_PER_SECTOR:
            continue
        picks.append(r)
        per[r["sector"]] = per.get(r["sector"], 0) + 1
        if len(picks) == n:
            break

    def lists_of(rs):
        return {k for r in rs for k in (r.get("lists") or {})}

    rest = [r for r in ranked if r not in picks]
    while len(lists_of(picks)) < FINAL_MIN_LISTS:
        have = lists_of(picks)
        swapped = False
        for add in rest:                                   # best first
            if not set(add.get("lists") or {}) - have:
                continue
            for out in reversed(picks):                    # weakest first
                others = [p for p in picks if p is not out]
                if not lists_of(others) >= have - set(add.get("lists") or {}):
                    continue                               # would lose a list
                if sum(1 for p in others if p["sector"] == add["sector"]) >= FINAL_PER_SECTOR:
                    continue
                picks = others + [add]
                rest.remove(add)
                swapped = True
                break
            if swapped:
                break
        if not swapped:
            break                                          # can't reach 3 lists
    return picks


def report(ws: dict) -> None:
    c = ws["counts"]
    print(f"as of {ws['as_of']}: {c['priced_1b_plus']} priced $1B+ -> {c['universe']} modelable "
          f"-> {c['quality']} quality -> {c['cheap_third']} cheapest third -> "
          f"{c['on_a_list']} on a list -> {c['survivors']} pass Piotroski/Altman")
    print("excluded:", c["excluded"])
    print("on each list:", c["by_list"])
    for r in sorted(ws["survivors"], key=lambda r: (r["sector"], -r.get("cheap_rank", 0))):
        roc = "n/a" if r.get("roc") is None else format(r["roc"], ".0%")
        print(f"  {r['ticker']:6s} {r['sector'][:14]:14s} EY {r['ey']:.1%} FCFy {r['fcfy']:.1%} "
              f"ROC {roc:>4}  "
              f"{'; '.join(f'{k}: {v}' for k, v in r['lists'].items())}")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    ap = argparse.ArgumentParser()
    ap.add_argument("--build", action="store_true")
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--pick", action="store_true")
    a = ap.parse_args()
    if a.build:
        ws = build()
        WORKSHEET_PATH.parent.mkdir(parents=True, exist_ok=True)
        WORKSHEET_PATH.write_text(json.dumps(ws, indent=2, default=str))
        report(ws)
    if a.pick:
        ws = json.loads(WORKSHEET_PATH.read_text())
        ws["picks"] = [r["ticker"] for r in pick_final(ws["survivors"])]
        WORKSHEET_PATH.write_text(json.dumps(ws, indent=2, default=str))
        print("picks:", ws["picks"])
    if a.report or not (a.build or a.pick):
        report(json.loads(WORKSHEET_PATH.read_text()))
