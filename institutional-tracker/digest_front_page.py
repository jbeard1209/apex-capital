#!/usr/bin/env python3
"""
digest_front_page.py — what the 22:00 UTC daily digest says, and in what order.

Why (G8, 2026-12-27): the digest pasted every buffered report into one email:
53-91 reports, 1-2.6 MB a day, almost all from teams Jack froze on 2026-12-23
(R&D briefings with 84 picks, five ML models, ETF boards, an IRM "second
opinion" on every one of those). What he actually needs to read was buried or
missing: the reconciled scoreboard was not in it at all, and the one firm
"vs SPY" number in it (Trade Review, +57.7pp) was wrong — see
trade_review_team.PerformanceAnalystAgent.

The front page, in this order:
  1. Scoreboard     data/scoreboard.json (broker fills, reconciled to equity)
  2. Held stocks    each broker position, its P&L, the code's stop and the
                    resting broker stop (broker_stops.plan, read-only)
  3. First Eagle    buying ON/OFF (the freeze record), FE holdings, FE book,
                    and every FE report in full
  4. Broken         anything that failed, from ANY team, frozen or not: a
                    report whose subject says it failed, the job-failure
                    monitor, a stock without its stop, a section that could
                    not be built
  5. Issues & fixes the board ledger's counts and its fixed items
  6. Saved, not shown  every other report, by sender and subject only. The
                    full bodies are written to data/digest_archive/<date>.json.

Nothing here sends mail, places or cancels orders, or changes what any job
does. Urgent alerts never reach this file: email_buffer._is_urgent sends them
at once. Each section is built on its own; a section that fails becomes a line
under Broken instead of stopping the digest.
"""
from __future__ import annotations

import html as _html
import json
import logging
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

BASE = Path(__file__).resolve().parent
DATA = BASE / "data"

# Reports from these senders are about what still runs (First Eagle, firm
# health) and are shown in full.
CORE_SENDERS = {"fe pipeline", "canary", "coherence layer", "wakeup_recovery",
                "premarket_check"}
FE_SUBJECT = re.compile(r"first eagle|\bFE\b", re.I)
# A subject that says something failed. Matched on the SUBJECT only: report
# bodies are full of words like "risk" and "stop" in normal operation.
FAILURE_SUBJECT = re.compile(
    r"\b(fail(?:s|ed|ing|ure|ures)?|errors?|crash(?:ed|es)?|exception|traceback|"
    r"broken|stalled|stale|critical|violated|down|did not run|not running|missing|"
    r"unreachable|mismatch|does not reconcile|breach(?:ed)?)\b", re.I)
# A reviewer's copy of another report: never the primary signal.
REVIEW_COPY = re.compile(r"^\s*\[IRM REVIEW\]", re.I)

SCOREBOARD_MAX_AGE_DAYS = 4          # covers a long weekend
FULL_BODY_MAX_CHARS = 30_000         # a "shown" report bigger than this is excerpted
EXCERPT_CHARS = 800
ARCHIVE_KEEP_DAYS = 30

# Test hook: flush_digest calls build() with these keyword arguments.
DEFAULTS: dict = {}


# ── helpers ──────────────────────────────────────────────────────────────────

def _esc(s) -> str:
    return _html.escape(str(s), quote=False)


def _text(html_body: str, n: int = EXCERPT_CHARS) -> str:
    """Plain-text excerpt of an HTML body."""
    t = re.sub(r"(?is)<(script|style).*?</\1>", " ", html_body or "")
    t = re.sub(r"(?s)<[^>]+>", " ", t)
    t = _html.unescape(t)
    t = re.sub(r"\s+", " ", t).strip()
    return t if len(t) <= n else t[:n].rstrip() + " …"


def _usd(v) -> str:
    return "n/a" if v is None else f"{v:+,.0f}"


def _h(title: str) -> str:
    return (f"<h2 style='color:#58a6ff;font-size:16px;margin:22px 0 6px;"
            f"border-bottom:1px solid #21262d;padding-bottom:4px;'>{title}</h2>")


def classify(item: dict) -> str:
    """'broken' | 'core' | 'filed' for one buffered report."""
    subj = item.get("subject", "") or ""
    sender = (item.get("sender_name", "") or "").strip().lower()
    if REVIEW_COPY.search(subj):
        return "filed"
    if FAILURE_SUBJECT.search(subj):
        return "broken"
    if sender in CORE_SENDERS or FE_SUBJECT.search(subj) or sender.startswith("fe "):
        return "core"
    return "filed"


# ── sections ─────────────────────────────────────────────────────────────────

def _scoreboard_section(path: Path, today: str) -> tuple[str, list]:
    broken = []
    p = Path(path)
    if not p.exists():
        return (_h("Scoreboard") + "<p style='color:#f85149;'>No scoreboard recorded.</p>",
                [f"Scoreboard missing ({p}): scoreboard.py --record has not run on this host"])
    board = json.loads(p.read_text())
    a = board.get("account") or {}
    age = (date.fromisoformat(today) - date.fromisoformat(str(board.get("date")))).days
    if age > SCOREBOARD_MAX_AGE_DAYS:
        broken.append(f"Scoreboard is {age} days old (last {board.get('date')}): "
                      f"its daily --record run has stopped")
    if board.get("status") != "RECONCILED":
        broken.append("Scoreboard DOES NOT RECONCILE with the broker: "
                      + "; ".join(board.get("problems") or ["no reason recorded"]))
    rows = []
    for name, r in (board.get("books") or {}).items():
        rows.append(f"<tr><td>{_esc(name)}</td><td align=right>{r.get('trades')}</td>"
                    f"<td align=right>{_usd(r.get('total_usd'))}</td>"
                    f"<td align=right>{_usd(r.get('spy_same_money_usd'))}</td>"
                    f"<td align=right>{_usd(r.get('vs_spy_usd'))}</td>"
                    f"<td align=right>{r.get('open_positions')}</td></tr>")
    status_color = "#3fb950" if board.get("status") == "RECONCILED" else "#f85149"
    head = (f"<p style='font-size:15px;margin:4px 0;'>"
            f"<span style='color:{status_color};font-weight:bold;'>{_esc(board.get('status'))}</span>"
            f" · {_esc(board.get('date'))}<br>"
            f"Equity <b>${(a.get('equity') or 0):,.2f}</b> · P&amp;L <b>{_usd(a.get('pnl_usd'))}</b>"
            f" ({(a.get('pnl_pct') or 0):+.2f}%) · SPY since {_esc(board.get('inception'))}: "
            f"{(a.get('spy_since_inception_pct') or 0):+.2f}% = {_usd(a.get('spy_on_100k_usd'))}"
            f" · <b>vs SPY {_usd(a.get('vs_spy_usd'))}</b></p>")
    table = ("<table style='font-size:12px;border-collapse:collapse;' cellpadding=3>"
             "<tr style='color:#8b949e;'><td>book</td><td>trades</td><td>total $</td>"
             "<td>SPY same $</td><td>vs SPY</td><td>held</td></tr>" + "".join(rows) + "</table>")
    return _h("Scoreboard") + head + table, broken


def _default_broker_rows() -> list:
    """Read-only: broker positions and our resting stops (sends nothing)."""
    import config  # noqa: F401  (installs the order_ledger choke point)
    from alpaca_trader import AlpacaTrader
    import broker_stops
    return broker_stops.refresh(AlpacaTrader().client, apply=False)


def _holdings_section(rows: list, fe_own: set) -> tuple[str, list]:
    broken = []
    try:
        import config
        code_stop = float(getattr(config, "STOP_LOSS_PCT", 0.07))
        fe_stop = float(getattr(config, "FE_HARD_STOP", 0.25))
        stops_on = bool(getattr(config, "BROKER_STOPS_ENABLED", False))
    except Exception:
        code_stop, fe_stop, stops_on = 0.07, 0.25, False
    out = []
    for r in rows:
        sym, act = r.get("symbol"), r.get("action")
        if act == "cancel" and r.get("reason") == "no longer held":
            broken.append(f"A broker stop is still resting on {sym}, which is no longer held")
            continue
        qty, entry, price = r.get("qty"), r.get("entry"), r.get("price")
        pl = ((price / entry - 1) * 100 * (1 if (qty or 0) > 0 else -1)
              if entry and price else None)
        cs = fe_stop if sym in fe_own else code_stop
        if act == "ok":
            stop_txt, color = f"${r['stop_price']:.2f} resting", "#3fb950"
        elif act in ("place", "replace"):
            stop_txt, color = (f"NOT resting (should be ${r['stop_price']:.2f})"
                               if act == "place" else
                               f"wrong (should be ${r['stop_price']:.2f})"), "#f85149"
            if stops_on:
                broken.append(f"{sym}: broker stop {stop_txt}")
        else:
            stop_txt, color = _esc(r.get("reason") or act), "#f0883e"
            if "already past stop" in (r.get("reason") or ""):
                broken.append(f"{sym}: {r.get('reason')}")
        if pl is not None and pl <= -cs * 100:
            broken.append(f"{sym} is {pl:+.1f}% from entry, past its {cs:.0%} code stop")
        out.append(f"<tr><td><b>{_esc(sym)}</b>{' (FE)' if sym in fe_own else ''}</td>"
                   f"<td align=right>{qty:g}</td>"
                   f"<td align=right>{'' if entry is None else f'${entry:,.2f}'}</td>"
                   f"<td align=right>{'' if price is None else f'${price:,.2f}'}</td>"
                   f"<td align=right>{'' if pl is None else f'{pl:+.1f}%'}</td>"
                   f"<td align=right>-{cs:.0%}</td>"
                   f"<td style='color:{color};'>{stop_txt}</td></tr>")
    if not out:
        body = "<p style='color:#8b949e;'>No positions at the broker.</p>"
    else:
        body = ("<table style='font-size:12px;border-collapse:collapse;' cellpadding=3>"
                "<tr style='color:#8b949e;'><td>stock</td><td>qty</td><td>entry</td><td>now</td>"
                "<td>P&amp;L</td><td>code stop</td><td>broker stop</td></tr>"
                + "".join(out) + "</table>")
    return _h(f"Held stocks and stops ({len(out)})") + body, broken


def _default_fe_status() -> dict:
    out = {"buying": "unknown", "holdings": [], "heartbeat_fresh": None, "freeze": None}
    try:
        import risk_gate
        rec = risk_gate.pause_state() or {}
        out["freeze"] = bool(rec.get("freeze"))
        out["buying"] = ("ON" if "pod_fe" in (rec.get("exempt_pods") or [])
                         else "OFF (freeze, FE not exempt)" if rec.get("freeze")
                         else "no freeze in force")
    except Exception as e:
        out["buying"] = f"unknown ({e})"
    try:
        import fe_holdings
        out["holdings"] = sorted(fe_holdings.fe_bought_qty())
        out["heartbeat_fresh"] = fe_holdings.heartbeat_fresh()
    except Exception as e:
        out["error"] = str(e)
    return out


def _fe_section(st: dict, board_path: Path, fe_items: list) -> tuple[str, list]:
    broken = []
    if st.get("error"):
        broken.append(f"First Eagle status unreadable: {st['error']}")
    if st.get("holdings") and st.get("heartbeat_fresh") is False:
        broken.append("First Eagle holds "
                      f"{', '.join(st['holdings'])} but its exit check has not run "
                      "recently (fe_exits_heartbeat stale)")
    book = ""
    try:
        b = json.loads(Path(board_path).read_text())["books"]["First Eagle"]
        book = (f"Book: {b.get('trades')} trades, total {_usd(b.get('total_usd'))}, "
                f"vs SPY {_usd(b.get('vs_spy_usd'))}<br>")
    except Exception:
        pass
    lines = (f"<p style='font-size:13px;'>Buying: <b>{_esc(st.get('buying'))}</b><br>"
             f"Holdings: {_esc(', '.join(st.get('holdings') or []) or 'none')}<br>{book}</p>")
    return _h("First Eagle") + lines + _reports_html(fe_items, full=True), broken


def _job_failures(path: Path) -> list:
    p = Path(path)
    if not p.exists():
        return []
    rep = json.loads(p.read_text())
    if rep.get("status") == "OK":
        return []
    active = [f for f in rep.get("failures") or [] if f.get("active")]
    if not active:
        return [f"Job-failure monitor status {rep.get('status')}"]
    return [f"Job failing repeatedly: {', '.join(f.get('jobs') or [])}: "
            f"{str(f.get('sample', ''))[:200]}" for f in active]


def _issues_section() -> str:
    """The board ledger's header and the lines that report a fix or a doubt.
    The long tail of 'relayed to the board, awaiting a ruling' (72 rows dating
    back to August on 2026-12-26) is counted, not listed: the board is frozen."""
    import board_issue_ledger
    sec = board_issue_ledger.digest_section()      # also retires reported fixes
    keep = [l for l in sec.get("lines", []) if "awaiting a ruling" not in l]
    waiting = len(sec.get("lines", [])) - len(keep)
    items = "".join(f"<li>{_esc(l)}</li>" for l in keep)
    return (_h("Issues &amp; fixes") +
            f"<p style='color:#8b949e;font-size:12px;margin:0;'>{_esc(sec.get('header', ''))}"
            + (f" · {waiting} awaiting a board ruling, not listed" if waiting else "") + "</p>"
            + (f"<ul style='font-size:12px;'>{items}</ul>" if items else ""))


def _reports_html(items: list, full: bool) -> str:
    out = ""
    for it in items:
        body = it.get("html_body", "") or ""
        if not full or len(body) > FULL_BODY_MAX_CHARS:
            body = f"<p style='white-space:pre-wrap;'>{_esc(_text(body))}</p>"
        out += (f"<div style='border:1px solid #21262d;border-radius:6px;margin:8px 0;'>"
                f"<div style='background:#161b22;padding:6px 10px;font-size:12px;'>"
                f"<span style='color:#58a6ff;'>{_esc(it.get('sender_name', ''))}</span> "
                f"<span style='color:#8b949e;'>{_esc(str(it.get('buffered_at', ''))[:16])}</span>"
                f"<div style='color:#e6edf3;font-size:13px;'>{_esc(it.get('subject', ''))}</div>"
                f"</div><div style='padding:8px 10px;font-size:12px;'>{body}</div></div>")
    return out


def _filed_html(items: list, archive_path) -> str:
    if not items:
        return ""
    by: dict = {}
    for it in items:
        by.setdefault(it.get("sender_name") or "unknown", []).append(it.get("subject", ""))
    rows = "".join(
        f"<li><b>{_esc(s)}</b> ({len(subs)}): "
        + "; ".join(_esc(x) for x in subs) + "</li>"
        for s, subs in sorted(by.items(), key=lambda kv: -len(kv[1])))
    return (_h(f"Saved, not shown ({len(items)} reports)") +
            "<p style='color:#8b949e;font-size:12px;margin:0;'>Mostly frozen teams. "
            "Nothing here reported a failure (failures are listed under Broken). "
            f"Full text on the VM: {_esc(archive_path)}</p>"
            f"<ul style='font-size:11px;color:#8b949e;'>{rows}</ul>")


def archive(items: list, today: str, archive_dir: Path) -> Path:
    """Save every report in full (appending if today's file exists) and drop
    archive files older than ARCHIVE_KEEP_DAYS. Returns the file path."""
    d = Path(archive_dir)
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{today}.json"
    prior = []
    if path.exists():
        try:
            prior = json.loads(path.read_text())
        except ValueError:
            prior = []
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(prior + list(items), indent=1, default=str))
    tmp.replace(path)
    cutoff = date.fromisoformat(today) - timedelta(days=ARCHIVE_KEEP_DAYS)
    for old in d.glob("????-??-??.json"):
        try:
            if date.fromisoformat(old.stem) < cutoff:
                old.unlink()
        except ValueError:
            pass
    return path


BROKER_TIMEOUT_S = 45


def _with_timeout(fn, seconds: float | None = None):
    """flush_digest holds the buffer lock while this runs, and every producer
    waits on that lock: a hung broker call must cost one section, not the
    firm's email. The worker thread is abandoned on timeout (daemon)."""
    import threading
    seconds = BROKER_TIMEOUT_S if seconds is None else seconds
    box: dict = {}

    def run():
        try:
            box["v"] = fn()
        except Exception as e:          # noqa: BLE001
            box["e"] = e
    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(seconds)
    if t.is_alive():
        raise TimeoutError(f"broker did not answer in {seconds:.0f}s")
    if "e" in box:
        raise box["e"]
    return box["v"]


# ── the page ────────────────────────────────────────────────────────────────

def build(items: list, *, today: str | None = None,
          scoreboard_path=None, job_failure_path=None, archive_dir=None,
          broker_rows=None, fe_status=None, issues=None) -> dict:
    """Returns {'html', 'broken', 'archive_path', 'shown', 'filed'}."""
    today = today or datetime.now().strftime("%Y-%m-%d")
    scoreboard_path = Path(scoreboard_path or DATA / "scoreboard.json")
    job_failure_path = Path(job_failure_path or DATA / "job_failure_report.json")
    archive_dir = Path(archive_dir or DATA / "digest_archive")
    broker_rows = broker_rows or _default_broker_rows
    fe_status = fe_status or _default_fe_status
    issues = issues or _issues_section

    broken: list = []
    sections: list = []

    def section(name, fn):
        try:
            html, b = fn()
            broken.extend(b)
            return html
        except Exception as e:
            logger.warning(f"  [DigestFrontPage] {name} section failed: {e}")
            broken.append(f"{name} section could not be built: {e}")
            return _h(name) + f"<p style='color:#f85149;'>Unavailable: {_esc(e)}</p>"

    groups = {"broken": [], "core": [], "filed": []}
    for it in items:
        groups[classify(it)].append(it)
    fe_items = [i for i in groups["core"]
                if FE_SUBJECT.search(i.get("subject", "") or "")
                or (i.get("sender_name") or "").lower().startswith("fe ")]
    other_core = [i for i in groups["core"] if i not in fe_items]

    try:
        st = fe_status()
    except Exception as e:
        st = {"buying": "unknown", "holdings": [], "error": str(e)}
    fe_own = set(st.get("holdings") or [])

    sections.append(section("Scoreboard", lambda: _scoreboard_section(scoreboard_path, today)))
    sections.append(section("Held stocks and stops",
                            lambda: _holdings_section(_with_timeout(broker_rows), fe_own)))
    sections.append(section("First Eagle", lambda: _fe_section(st, scoreboard_path, fe_items)))
    section("Job failures", lambda: ("", _job_failures(job_failure_path)))
    broken.extend(f"{i.get('sender_name', '')}: {i.get('subject', '')}" for i in groups["broken"])

    try:
        apath = archive(items, today, archive_dir)
    except Exception as e:
        apath = f"(archive failed: {e})"
        broken.append(f"Could not save today's reports to the archive: {e}")

    broken_html = _h(f"Broken ({len(broken)})")
    if broken:
        broken_html += ("<ul style='font-size:13px;color:#f0883e;'>"
                        + "".join(f"<li>{_esc(b)}</li>" for b in broken) + "</ul>"
                        + _reports_html(groups["broken"], full=False))
    else:
        broken_html += "<p style='color:#3fb950;'>Nothing reported broken.</p>"

    other_html = (_h("Firm health reports") + _reports_html(other_core, full=True)
                  if other_core else "")
    try:
        issues_html = issues()
    except Exception as e:
        issues_html = (_h("Issues &amp; fixes") + "<p style='color:#f85149;font-size:12px;'>"
                       f"Board-issue ledger not reporting: {_esc(e)}</p>")

    banner = (f"<p style='background:#3d1d1d;color:#f85149;padding:8px;border-radius:4px;'>"
              f"{len(broken)} thing(s) broken, listed under Broken below.</p>" if broken else "")
    html = banner + "".join(sections) + broken_html + other_html + issues_html \
        + _filed_html(groups["filed"], apath)
    return {"html": html, "broken": broken, "archive_path": str(apath),
            "shown": groups["core"] + groups["broken"], "filed": groups["filed"]}
