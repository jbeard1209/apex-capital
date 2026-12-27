#!/usr/bin/env python3
"""
Propose a team for order records written as "unattributed" (open-bugs H17).

READ-ONLY. Prints a proposal; it never edits order_ledger.json or
order_history.jsonl. Rewriting those records is a separate decision.

Why: until 2026-12-27 an exit nobody declared (a resting broker stop, the
canary's or the Manager's stop-loss sale) was recorded with team
"unattributed", because exits are placed outside any
pod_ledger.attributing() block. On the VM that was every order record since
Dec 23: 15 broker stops and the ANET sale. order_ledger now records the owner
of the shares for new exits; this script proposes the same for old rows.

For each unattributed row, first match wins:
  owner_now     pod_ledger.owner_of(symbol): the buy-time claim, then the pod
                books. Right for a holding nobody has bought or sold since the
                row (the freeze has blocked every buy since Dec 23).
  trade_trace   the latest opening order of that symbol in the 12-26 trade
                trace (trade_team_history.json) whose team is known.
  none          nothing on record; stays "unattributed".

Usage:  python3 order_team_backfill.py [--since 2026-12-23] [--json]
"""
import argparse
import json
from pathlib import Path

BASE = Path(__file__).parent
HISTORY = BASE / "data" / "order_history.jsonl"
TRACE = BASE / "trade_team_history.json"


def _rows(path=HISTORY, since=""):
    out = []
    try:
        for line in Path(path).read_text().splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if str(r.get("ts", "")) >= since:
                out.append(r)
    except OSError:
        pass
    return out


def _trace_team(symbol, trace_path=TRACE):
    """(pod id or None, scoreboard row) of the latest known opening order."""
    try:
        orders = json.loads(Path(trace_path).read_text()).get("orders", {})
    except (OSError, ValueError):
        return None, None
    best = None
    for v in orders.values():
        if len(v) >= 4 and str(v[2]).upper() == symbol and v[0] != "Unknown":
            if best is None or str(v[3]) > str(best[3]):
                best = v
    if not best:
        return None, None
    try:
        import scoreboard
        rev = {}
        for pod, row in scoreboard.LEDGER_TEAM_ROWS.items():
            rev.setdefault(row, pod)
        rev["First Eagle"] = "pod_fe"
    except Exception:
        rev = {}
    return rev.get(best[0]), best[0]


def propose(rows, owner_of=None, trace_path=TRACE):
    if owner_of is None:
        import pod_ledger
        owner_of = pod_ledger.owner_of
    out = []
    for r in rows:
        if str(r.get("team", "unattributed")).lower() != "unattributed":
            continue
        sym = str(r.get("symbol", "")).upper()
        pod, basis, row_name = owner_of(sym), "owner_now", None
        if not pod:
            pod, row_name = _trace_team(sym, trace_path)
            basis = "trade_trace" if (pod or row_name) else "none"
        out.append({"order_id": r.get("order_id"), "ts": r.get("ts"), "symbol": sym,
                    "side": r.get("side"), "source": r.get("source"),
                    "proposed_team": pod or "unattributed",
                    "scoreboard_row": row_name, "basis": basis})
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default="")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    props = propose(_rows(since=a.since))
    if a.json:
        print(json.dumps(props, indent=2))
        return
    print(f"{len(props)} unattributed order record(s); proposal only, nothing written")
    for p in props:
        print(f"  {str(p['ts'])[:19]}  {p['symbol']:6} {str(p['side']):16} "
              f"src={p['source'] or '?':14} -> {p['proposed_team']:13} ({p['basis']}"
              + (f", {p['scoreboard_row']}" if p["scoreboard_row"] else "") + ")")


if __name__ == "__main__":
    main()
