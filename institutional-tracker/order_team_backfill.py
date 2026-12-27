#!/usr/bin/env python3
"""
Propose a team for order records with no team (open-bugs H17).

READ-ONLY. Prints a proposal; it never edits order_ledger.json or
order_history.jsonl. Rewriting those records is a separate decision.

Why: until 2026-12-27 an exit nobody declared (a resting broker stop, the
canary's or the Manager's stop-loss sale) was recorded with team
"unattributed", because exits are placed outside any
pod_ledger.attributing() block. On the VM that was all 16 order records since
Dec 23 (15 broker stops and the ANET sale); the 513 older rows in
order_ledger.json predate the team field (PR 127) and have none at all.
order_ledger now records the owner for new exits; this proposes it for old rows.

Reads data/order_ledger.json (the JSON list every order is written to) and
data/order_history.jsonl (append-only copy, live since 2026-12-26), merged by
order id. For each row with no team or "unattributed", first match wins:
  trace_order_id  the 12-26 trade trace has this exact order (an opening fill)
  owner_now       pod_ledger.owner_of: a real buy-time claim (adoptions skipped)
  traced / traced_mixed  the trade trace's opening team for the symbol
  none            nothing on record; stays "unattributed"

Usage:  python3 order_team_backfill.py [--since 2026-12-23] [--json]
"""
import argparse
import json
from pathlib import Path

# The paths come from the modules that own the files, so this script names no
# file of its own. wiring_audit counts a module that names a JSON file and
# calls a writing module (pod_ledger) as that file's producer; with the paths
# spelled out here it reported this read-only script as an unscheduled writer
# of trade_team_history.json (combined PR test, 2026-12-27).
import order_ledger as _ol
import pod_ledger as _pl

LEDGER = _ol.LEDGER
HISTORY = _ol.HISTORY
TRACE = _pl.TRADE_TRACE_PATH


def _rows(ledger=LEDGER, history=HISTORY, since=""):
    """Every order row from both files, one per order id (the ledger's copy
    wins), oldest first."""
    by_id, order = {}, []

    def add(r):
        if not isinstance(r, dict) or str(r.get("ts", "")) < since:
            return
        k = str(r.get("order_id") or "") or f"_{len(order)}"
        if k not in by_id:
            order.append(k)
        by_id.setdefault(k, r)

    try:
        for r in json.loads(Path(ledger).read_text()) or []:
            add(r)
    except (OSError, ValueError):
        pass
    try:
        for line in Path(history).read_text().splitlines():
            try:
                add(json.loads(line))
            except ValueError:
                continue
    except OSError:
        pass
    return sorted((by_id[k] for k in order), key=lambda r: str(r.get("ts", "")))


def propose(rows, owner_of=None, traced_owner=None, trace_path=TRACE):
    import pod_ledger
    owner_of = owner_of or pod_ledger.owner_of
    traced_owner = traced_owner or (lambda s: pod_ledger.traced_owner(s, trace_path))
    try:
        trace = json.loads(Path(trace_path).read_text()).get("orders", {})
    except (OSError, ValueError):
        trace = {}
    out = []
    for r in rows:
        team = r.get("team")
        if team not in (None, "", "unattributed"):
            continue
        sym = str(r.get("symbol", "")).upper()
        oid = str(r.get("order_id") or "")
        t = trace.get(oid)
        if t and t[0] in pod_ledger.TRACE_ROW_TEAM:
            pod, basis = pod_ledger.TRACE_ROW_TEAM[t[0]], "trace_order_id"
        else:
            pod, basis = owner_of(sym), "owner_now"
            if not pod:
                pod, basis = traced_owner(sym)
        out.append({"order_id": oid, "ts": r.get("ts"), "symbol": sym,
                    "side": r.get("side"), "source": r.get("source"),
                    "current_team": team, "proposed_team": pod or "unattributed",
                    "basis": basis})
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
    from collections import Counter
    print(f"{len(props)} order record(s) with no team; proposal only, nothing written")
    print("  by basis:", dict(Counter(p["basis"] for p in props)))
    print("  by team: ", dict(Counter(p["proposed_team"] for p in props)))
    for p in props[-40:]:
        print(f"  {str(p['ts'])[:19]}  {p['symbol']:6} {str(p['side']):16} "
              f"src={p['source'] or '?':14} -> {p['proposed_team']:15} ({p['basis']})")


if __name__ == "__main__":
    main()
