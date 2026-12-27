#!/usr/bin/env python3
"""
edgar_transcript_agent.py — EDGAR Earnings Call Transcript Agent (#20)
=======================================================================
Parses SEC EDGAR 8-K filings (earnings call transcripts / press releases)
for management tone indicators:
  - Uncertainty keywords ("headwinds", "challenging", "uncertain", "difficult")
  - Guidance cuts ("guidance reduced", "below expectations", "lower than expected")
  - Positive signals ("exceeded", "raised guidance", "strong", "outperformed")

Computes mgmt_tone_score per ticker (-1 to +1, negative = bearish tone).
Saves to data/edgar_tone_signals.json for use as ML feature.
Updates alt_data_signals.json with mgmt_tone_score.

Uses SEC EDGAR free API (no key required):
  https://data.sec.gov/submissions/CIK{cik}.json   (the company's filing list)
  https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/index.json

Runs: Weekly (Sunday 6 AM), and on-demand.
"""

import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

import watch_universe

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s  %(levelname)-8s  %(message)s",
                    datefmt="%H:%M:%S")
logger = logging.getLogger("edgar_transcript")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")

TONE_SIGNALS   = os.path.join(DATA_DIR, "edgar_tone_signals.json")
TONE_CACHE     = os.path.join(DATA_DIR, "edgar_tone_cache.json")

UNCERTAINTY_WORDS = [
    "headwinds", "challenging", "uncertainty", "uncertain", "difficult",
    "pressure", "deteriorating", "weakness", "disappointing", "below expectations",
    "revised down", "guidance reduced", "lower than expected", "cautious",
    "concerns", "macro challenges", "slowing", "declining demand",
]
POSITIVE_WORDS = [
    "exceeded", "above expectations", "raised guidance", "strong demand",
    "outperformed", "record", "acceleration", "robust", "momentum",
    "raised full year", "increased guidance", "better than expected",
    "market share gains", "expanding margins",
]
GUIDANCE_CUT_WORDS = [
    "lowering guidance", "reduced guidance", "withdrawing guidance",
    "below consensus", "below analyst estimates", "miss", "revenue miss",
]

USER_AGENT = "ApexCapital research@apexcapital.com"


def _load_json(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default


def _save_json(path, data):
    import tempfile
    os.makedirs(DATA_DIR, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=DATA_DIR, suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2, default=str)
        os.replace(tmp, path)
    except Exception:
        try: os.unlink(tmp)
        except: pass
        raise


def score_text(text: str) -> float:
    """
    Score a text passage for management tone.
    Returns a float in [-1, +1]: negative = bearish/uncertain, positive = bullish/confident.
    """
    if not text:
        return 0.0
    
    text_lower = text.lower()

    # Whole words only. A substring test counted "miss" (a guidance-cut word,
    # weight 2) inside "Commission", which every SEC filing names, so filings
    # with no other signal scored -1.00 (G10, 2026-12-27).
    def _has(w):
        return re.search(r"\b" + re.escape(w) + r"\b", text_lower) is not None

    neg_count  = sum(1 for w in UNCERTAINTY_WORDS if _has(w))
    neg_count += sum(2 for w in GUIDANCE_CUT_WORDS if _has(w))
    pos_count  = sum(1 for w in POSITIVE_WORDS if _has(w))

    total = neg_count + pos_count
    if total == 0:
        return 0.0
    
    raw = (pos_count - neg_count) / total
    return round(raw, 3)


def get_cik(ticker: str) -> Optional[str]:
    """SEC CIK (10 digits) for a ticker.

    G10 (2026-12-27): SEC's own ticker file comes first, through
    fe_edgar_fundamentals._get_cik (refreshed every few days, first listing
    wins). The old local maps are only a fallback when SEC cannot be reached.
    """
    try:
        from fe_edgar_fundamentals import _get_cik as _sec_cik
        cik = _sec_cik(ticker)
        if cik:
            return str(cik).zfill(10)
    except Exception as e:
        logger.debug(f"  SEC ticker map lookup failed for {ticker}: {e}")
    cik_map = _load_json(os.path.join(DATA_DIR, "cik_map.json"), {})
    if ticker in cik_map:
        return str(cik_map[ticker]).zfill(10)
    sec_map = _load_json(os.path.join(DATA_DIR, "sec_ticker_map.json"), {})
    if ticker in sec_map:
        return str(sec_map[ticker]).zfill(10)
    return None


SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"
ARCHIVE_DIR_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/"
TEXT_CAP = 10000
_EX99 = re.compile(r"ex-?99", re.I)

# Why a fetch returned nothing, per ticker, for the run summary. A ticker with
# no 8-K in the window is a normal quiet month; a FAILED fetch is a broken
# input, and a run where every ticker failed is DEGRADED (exit 2).
NO_FILING, FETCH_FAILED = "no_filing", "fetch_failed"
_last_status: dict = {}


def pick_8k(recent: dict, cutoff: str) -> Optional[dict]:
    """Choose the 8-K to read from a submissions ``filings.recent`` block.

    Only 8-Ks filed on/after ``cutoff`` (YYYY-MM-DD). An earnings release
    (item 2.02, "Results of Operations") beats any other 8-K; otherwise the
    newest. Returns {"acc", "date", "primary", "items"} or None.
    """
    forms = recent.get("form") or []
    out = []
    for i, form in enumerate(forms):
        if form != "8-K":
            continue
        date = (recent.get("filingDate") or [""] * len(forms))[i]
        if not date or date < cutoff:
            continue
        out.append({"acc": recent["accessionNumber"][i], "date": date,
                    "primary": (recent.get("primaryDocument") or [""] * len(forms))[i],
                    "items": (recent.get("items") or [""] * len(forms))[i] or ""})
    if not out:
        return None
    out.sort(key=lambda f: f["date"], reverse=True)
    earnings = [f for f in out if "2.02" in f["items"].split(",")]
    return (earnings or out)[0]


def pick_document(names: list, primary: str) -> Optional[str]:
    """The exhibit 99 press release if the filing has one (that is where an
    earnings 8-K's words are; the 8-K cover page is boilerplate), else the
    primary document."""
    docs = [n for n in names if n.lower().endswith((".htm", ".html", ".txt"))
            and not n.lower().endswith("-index.html") and "index-headers" not in n.lower()
            and not re.fullmatch(r"\d{10}-\d{2}-\d{6}\.txt", n)]
    ex = sorted(n for n in docs if _EX99.search(n))
    if ex:
        return ex[0]
    return primary or (docs[0] if docs else None)


def _get(url: str, timeout: int = 15):
    import requests
    return requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=timeout)


def fetch_recent_8k_text(ticker: str, days_back: int = 30) -> Optional[str]:
    """
    Fetch the text of the ticker's most recent 8-K (earnings release first).
    Returns the text (capped at TEXT_CAP chars) or None; the reason for a None
    is left in _last_status[ticker] (NO_FILING or FETCH_FAILED).

    G10 (2026-12-27): this used EDGAR full-text search for the quoted ticker.
    That (a) matched any company's filing that mentions the string, (b) ignored
    the date window (startdt without enddt), and (c) rebuilt the accession
    number from the hit's _id "0001213900-21-015541:file.htm" with
    replace(":", "-"), so the index URL was always a 404. Every ticker came
    back "No 8-K data" (tone 0) every night. Now: the company's own filing
    list from data.sec.gov/submissions, then the filing's directory listing.
    """
    cache = _load_json(TONE_CACHE, {})
    cache_key = f"{ticker}_{datetime.now(timezone.utc).strftime('%Y%m%d')}"
    if cache_key in cache:
        _last_status[ticker] = "ok"
        return cache[cache_key]

    cik = get_cik(ticker)
    if not cik:
        _last_status[ticker] = FETCH_FAILED
        logger.warning(f"  {ticker}: no SEC CIK found")
        return None

    try:
        resp = _get(SUBMISSIONS_URL.format(cik=cik))
        if resp.status_code != 200:
            raise RuntimeError(f"submissions HTTP {resp.status_code}")
        recent = (resp.json().get("filings") or {}).get("recent") or {}
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days_back)).strftime("%Y-%m-%d")
        filing = pick_8k(recent, cutoff)
        if filing is None:
            _last_status[ticker] = NO_FILING
            return None

        acc = filing["acc"].replace("-", "")
        base = ARCHIVE_DIR_URL.format(cik=int(cik), acc=acc)
        idx = _get(base + "index.json")
        if idx.status_code != 200:
            raise RuntimeError(f"filing index HTTP {idx.status_code}")
        names = [it.get("name", "") for it in (idx.json().get("directory") or {}).get("item", [])]
        doc = pick_document(names, filing["primary"])
        if not doc:
            raise RuntimeError("no readable document in filing")
        doc_resp = _get(base + doc)
        if doc_resp.status_code != 200:
            raise RuntimeError(f"document HTTP {doc_resp.status_code}")

        text = re.sub(r"<[^>]+>", " ", doc_resp.text)
        text = re.sub(r"&#?\w+;", " ", text)
        text = re.sub(r"\s+", " ", text).strip()[:TEXT_CAP]
        if not text:
            raise RuntimeError("empty document")

        cache[cache_key] = text
        _save_json(TONE_CACHE, {k: v for k, v in list(cache.items())[-200:]})
        _last_status[ticker] = "ok"
        time.sleep(0.2)  # SEC asks for <= 10 requests/second
        return text

    except Exception as e:
        _last_status[ticker] = FETCH_FAILED
        logger.warning(f"  8-K fetch failed for {ticker}: {e}")
        return None


def analyze_ticker(ticker: str, days_back: int = 30) -> dict:
    """
    Analyze a ticker's recent 8-K filings for management tone.
    Returns {ticker, mgmt_tone_score, filing_count, summary}.
    """
    text = fetch_recent_8k_text(ticker, days_back)
    if not text:
        status = _last_status.get(ticker, FETCH_FAILED)
        return {"ticker": ticker, "mgmt_tone_score": 0.0, "filing_count": 0,
                "status": status,
                "summary": (f"No 8-K in the last {days_back} days" if status == NO_FILING
                            else "8-K fetch FAILED")}

    score = score_text(text)
    
    # Extract tone keywords found
    text_lower = text.lower()
    neg_found = [w for w in UNCERTAINTY_WORDS + GUIDANCE_CUT_WORDS
                 if re.search(r"\b" + re.escape(w) + r"\b", text_lower)]
    pos_found = [w for w in POSITIVE_WORDS
                 if re.search(r"\b" + re.escape(w) + r"\b", text_lower)]
    
    summary = f"Tone={score:+.2f}: pos=[{', '.join(pos_found[:3])}] neg=[{', '.join(neg_found[:3])}]"
    return {
        "ticker":           ticker,
        "mgmt_tone_score":  score,
        "filing_count":     1,
        "status":           "ok",
        "summary":          summary,
        "analyzed_at":      datetime.now(timezone.utc).isoformat(),
    }


def run_edgar_transcript_analysis(tickers: Optional[list[str]] = None, days_back: int = 30) -> dict:
    """Main entry point. Analyzes all positions + watchlist."""
    logger.info("Running EDGAR earnings transcript analysis...")
    
    counts = {}
    if tickers is None:
        # Was: `pos_df.get("symbol", [])` against a DataFrame whose column is
        # `ticker`, plus `fe_watchlist if isinstance(..., list) else []` against
        # a dict. Both returned nothing, silently — and this agent runs at 23:20
        # UTC every night, so "No tickers to analyze / RC=0" was its entire
        # output for months while alt_data_signals.json went unwritten from
        # 2026-07-03 onward. See watch_universe.py.
        tickers, counts = watch_universe.get_watch_tickers(limit=30)

    if not tickers:
        if watch_universe.is_degraded(counts):
            # Every source was consulted and every one was empty. That is a
            # broken input, not "no earnings this week" — and at ERROR so it
            # survives a log tail.
            logger.error(
                "  NO TICKERS from any source (%s). Nothing was analyzed, so "
                "the 0 bearish flags below are an absence of evidence.",
                watch_universe.describe(counts))
            return {"tickers_analyzed": 0, "results": {}, "degraded": True}
        logger.info("  No tickers to analyze.")
        return {"tickers_analyzed": 0, "results": {}, "degraded": False}

    if counts:
        logger.info(f"  Universe: {watch_universe.describe(counts)}")
    logger.info(f"  Analyzing {len(tickers)} tickers: {', '.join(tickers[:10])}...")
    
    results = {}
    alt_signals = _load_json(os.path.join(DATA_DIR, "alt_data_signals.json"), {})
    
    for ticker in tickers:
        result = analyze_ticker(ticker, days_back)
        results[ticker] = result
        score = result["mgmt_tone_score"]
        logger.info(f"  {ticker}: tone={score:+.2f} ({result['summary'][:60]})")
        
        # Update alt_data_signals
        if ticker not in alt_signals:
            alt_signals[ticker] = {}
        alt_signals[ticker]["mgmt_tone_score"] = score
        alt_signals[ticker]["mgmt_tone_updated_at"] = result.get("analyzed_at","")
        
        time.sleep(0.3)

    _save_json(os.path.join(DATA_DIR, "alt_data_signals.json"), alt_signals)
    _save_json(TONE_SIGNALS, results)

    # Flag bearish tones to firm_channel
    bearish = [t for t, r in results.items() if r["mgmt_tone_score"] < -0.3]
    if bearish:
        try:
            from agent_meeting import post_bulletin
            post_bulletin(
                author  = "EDGARTranscriptAgent",
                topic   = "risk",
                title   = f"Bearish Management Tone: {', '.join(bearish)}",
                body    = f"EDGAR transcript analysis flagged bearish management tone:\n" +
                          "\n".join(f"  {t}: {results[t]['summary']}" for t in bearish),
                urgency = "NORMAL",
                ttl_hours = 72.0,
            )
        except Exception:
            pass

    n_failed = sum(1 for r in results.values() if r.get("status") == FETCH_FAILED)
    n_read = sum(1 for r in results.values() if r.get("status") == "ok")
    degraded = bool(results) and n_failed == len(results)
    logger.info(f"  Done: {len(results)} tickers, {n_read} 8-Ks read, "
                f"{n_failed} fetches failed, {len(bearish)} bearish")
    if degraded:
        logger.error("  EVERY 8-K fetch failed: tone is missing data, not neutral.")
    return {"tickers_analyzed": len(results), "results": results, "bearish": bearish,
            "n_read": n_read, "n_failed": n_failed, "degraded": degraded}


if __name__ == "__main__":
    if "--inbox-only" in sys.argv:
        from agent_inbox import main_inbox_only
        main_inbox_only("EDGARTranscriptAgent")
        sys.exit(0)
    result = run_edgar_transcript_analysis()
    print(f"\nAnalyzed {result['tickers_analyzed']} tickers, {len(result.get('bearish',[]))} flagged bearish")
    # Exit 2 on a degraded run. This agent printed "Analyzed 0 tickers, 0
    # flagged bearish" with RC=0 every night for months; the return code is
    # the only part of that line the cron wrapper can act on.
    if result.get("degraded"):
        print("DEGRADED — no tickers from any source, or every 8-K fetch failed")
        sys.exit(2)
