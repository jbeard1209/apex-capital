"""Read-only: trace every opening fill on the Alpaca paper account to the team whose idea it was.
2026-12-26, thread "Trace every past trade to a team". Places no orders, changes no records.

Inputs (all copies; nothing is read live):
  <repo>/logs/trace-20261226/broker_export.json   Alpaca orders/activities/positions/account (vm_export.py)
  <repo>/logs/trace-20261226/vm_data/*.json       copy of the VM's data/ (Dec 26)
  <repo>/logs/trace-20261226/vm_logs/*            copy of the VM's logs/ (only Dec 21-26 survive)
  <repo>/institutional-tracker/logs/*.log         Mac logs (Mar-Nov)
  <repo>/institutional-tracker/data/*.json        Mac data/
  git history of data/execution_quality.json and data/order_ledger.json
Run:  python3 trace_trades.py "<repo root>"     -> writes <repo>/logs/trace-20261226/out/lots.csv

Confidence per opening lot:
  proven  the order id itself is tied to a source in a record (log "Executed (order: id)" + "(via X)",
          execution_quality, manager_decisions executions, buy_log with a real source, fi_execution_log),
          or the instrument/client id identifies it (SH hedge, chairman- manual FE buys)
  likely  no id link, but: an approval naming the source on the same/prior day; a pod claim naming the
          source; a pod3 retired claim; the code path (stamp main + buy = ETF Pod 3 step 4d; stamp main +
          short = manage_momentum_shorts; Manager NEW buy of a name not on ReviewAgent's hard-coded
          watchlist = research picks, validated on the proven set: 0 counter-examples in 64)
  unknown everything else, with any candidates within 10 days listed
"""
import json, re, os, sys, glob, subprocess, csv, io, datetime as dt
from collections import defaultdict, deque, Counter
R = sys.argv[1] if len(sys.argv) > 1 else os.path.expanduser("~/mnt/Claude investment strategy")
T = R + "/logs/trace-20261226"; IT = R + "/institutional-tracker"; OUT = T + "/out"
os.makedirs(OUT, exist_ok=True)
def J(p, d=None):
    try: return json.load(open(p))
    except Exception: return d
bx = json.load(open(T + "/broker_export.json")); orders = {o["id"]: o for o in bx["orders"]}

# ---------- 1. harvest logs
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
VIA_APPR = re.compile(r"(?:New position in|Adding to|add to|ADD to|position in) ([A-Z][A-Z.]{0,5}) \(via ([^)]+)\)")
lev = defaultdict(list); approvals = []
logfiles = sorted(glob.glob(IT + "/logs/*.log")) + sorted(glob.glob(T + "/vm_logs/*"))
for f in logfiles:
    host = "vm" if "/vm_logs/" in f else "mac"
    m = re.search(r"(20\d{6})", os.path.basename(f)); fdate = m.group(1) if m else None
    try: lines = open(f, errors="replace").read().split("\n")
    except Exception: continue
    for i, ln in enumerate(lines):
        for a in VIA_APPR.finditer(ln):
            approvals.append((fdate, a.group(1), a.group(2).strip(), host, os.path.basename(f)))
        if "order" not in ln.lower(): continue
        for oid in UUID.findall(ln):
            if oid in orders:
                ctx = " || ".join(x.strip() for x in lines[max(0, i - 4):i + 4])
                lev[oid].append((host, os.path.basename(f), ln.strip()[:200], ctx[:1500]))
print("log files", len(logfiles), "order ids in logs", len(lev), "approvals", len(approvals))

# ---------- 2. id-keyed evidence
def gitver(path):
    out = []
    revs = subprocess.run(["git", "-C", R, "log", "--format=%H %cs", "--", "institutional-tracker/" + path],
                          capture_output=True, text=True).stdout.split("\n")
    for r in revs:
        if not r: continue
        h, d = r.split()
        s = subprocess.run(["git", "-C", R, "show", h + ":institutional-tracker/" + path], capture_output=True, text=True).stdout
        try: out.append((d, json.loads(s)))
        except Exception: pass
    return out
idsrc = defaultdict(set)
eqs = [("vm", J(T + "/vm_data/execution_quality.json", [])), ("mac", J(IT + "/data/execution_quality.json", []))] + \
      [("git" + d, v) for d, v in gitver("data/execution_quality.json")]
for tag, Lq in eqs:
    for r in Lq or []:
        o = r.get("order_id")
        if o in orders and r.get("source_agent"): idsrc[o].add((r["source_agent"], "execution_quality(" + tag + ")", r.get("action")))
MD = [("vm", J(T + "/vm_data/manager_decisions.json", [])), ("mac", J(IT + "/data/manager_decisions.json", []))]
for tag, Lq in MD:
    for run in Lq or []:
        dec = {d["ticker"]: d for d in run.get("decisions", []) if d.get("manager_decision") == "APPROVED"}
        for x in run.get("executions") or []:
            o = x.get("order_id")
            if o in orders:
                idsrc[o].add((dec.get(x.get("ticker"), {}).get("source_agent") or "?", "manager_decisions(" + tag + ")", x.get("action")))
for tag, p in [("vm", T + "/vm_data/state.json"), ("mac", IT + "/data/state.json")]:
    for r in (J(p, {}) or {}).get("buy_log", []):
        o = r.get("order_id")
        if o in orders: idsrc[o].add((r.get("source") or "?", "buy_log(" + tag + ")", "BUY"))
for tag, p in [("vm", T + "/vm_data/fi_execution_log.json"), ("mac", IT + "/data/fi_execution_log.json")]:
    for r in (J(p, {}) or {}).get("executions", []):
        o = str(r.get("order_id"))
        if o in orders: idsrc[o].add(("FI pipeline", "fi_execution_log(" + tag + ")", "BUY"))
ols = [("vm", J(T + "/vm_data/order_ledger.json", [])), ("mac", J(IT + "/data/order_ledger.json", []))] + \
      [("git" + d, v) for d, v in gitver("data/order_ledger.json")]
for tag, Lq in ols:
    for r in Lq or []:
        o = r.get("order_id")
        if o in orders and r.get("team") and r["team"] not in ("unattributed", ""):
            idsrc[o].add(("team:" + r["team"], "order_ledger(" + tag + ")", r.get("side")))
VIA = re.compile(r"\(via ([^)]+)\)")
for o, items in lev.items():
    srcs = set()
    for host, f, ln, ctx in items:
        after = ctx.split(ln[:60])[-1] if ln[:60] in ctx else ctx
        m = VIA.search(after[:400])
        if m: srcs.add((m.group(1), "log:" + f))
    for s in srcs: idsrc[o].add((s[0], s[1], "log"))
    if not srcs: idsrc[o].add(("(placed, no source in log)", "log:" + items[0][1], items[0][2][:80]))

# ---------- 3. attribution
FE_AG = ("fe_", "firsteagle"); UNREC = set()
def team_of(src):
    s = (src or "").strip(); l = s.lower()
    if not s or s in ("?", "Manager", "(placed, no source in log)"): return None
    if l.startswith("team:"):
        return {"pod_fe": "FE", "fe": "FE", "pod1_rd": "R&D", "pod2_ml": "ML", "pod3_macro": "Macro/ETF", "fi": "FI"}.get(l[5:])
    if "fe lane" in l or "chairman manual" in l: return "FE (Jack manual)"
    if l == "fi pipeline" or "cos_fi" in l or re.search(r"\bfi_", l): return "FI"
    if any(k in l for k in FE_AG): return "FE (FE-lane research agents)"
    if "reviewagent" in l or l == "review": return "Manager's own (ReviewAgent)"
    if "etf_pod_board" in l or "pod3" in l: return "Macro/ETF"
    if l.startswith("ml") or "pod2" in l or "ml_" in l: return "ML"
    if re.match(r"agent \d+$", l) or l in ("r&d", "energy") or "_cos" in l or l.endswith("agent"): return "R&D"
    UNREC.add(s); return None
appr = defaultdict(set)
for fdate, tk, src, host, f in approvals:
    if fdate: appr[(fdate[:4] + "-" + fdate[4:6] + "-" + fdate[6:], tk)].add(src)
for tag, Lq in MD:
    for run in Lq or []:
        d0 = (run.get("timestamp") or run.get("generated_at") or "")[:10]
        for d in run.get("decisions", []):
            if d.get("manager_decision") == "APPROVED" and d.get("action") in ("BUY_NEW", "ADD", "BUY") and d.get("source_agent"):
                appr[(d0, d["ticker"])].add(d["source_agent"])
picks = defaultdict(set)
for p in (J(T + "/vm_data/performance_ledger.json", {}) or {}).get("picks", []):
    if p.get("prediction_type") in ("BUY_NEW", "ADD", "BUY"): picks[(p["ts"][:10], p["ticker"])].add(p["agent"].split(" (")[0])
pa = J(T + "/vm_data/pod_allocations.json", {})
claims = defaultdict(list)
for r in pa.get("retired_claims", []): claims[r["symbol"]].append((r.get("opened_at", "")[:10], r.get("retired_at", "9999")[:10], r.get("pod"), "retired claim (no source)"))
for sym, v in pa.get("attribution", {}).items(): claims[sym].append((v.get("at", "0000")[:10], "9999", v.get("pod"), str(v.get("source", ""))))
POD = {"pod1_rd": "R&D", "pod2_ml": "ML", "pod3_macro": "Macro/ETF", "fi": "FI", "fe": "FE"}
def near(d, k=2):
    x = dt.date.fromisoformat(d); return [(x - dt.timedelta(days=i)).isoformat() for i in range(0, k + 1)]
def window(d, k):
    x = dt.date.fromisoformat(d); return [(x + dt.timedelta(days=i)).isoformat() for i in range(-k, k + 1)]
def stamp(c):
    p = str(c or "").split("-"); return p[2] if len(p) == 4 and p[0] == "apex" else ("chairman" if str(c).startswith("chairman") else "unstamped")
fills = sorted([o for o in orders.values() if float(o.get("filled_qty") or 0) > 0], key=lambda o: o["filled_at"])
WL = set(re.findall(r'"([A-Z.]{1,5})"', open(IT + "/review_agent.py").read().split("watchlist = [")[1].split("]")[0]))
held = defaultdict(float); prev = {}
for o in fills:
    prev[o["id"]] = held[o["symbol"]]; held[o["symbol"]] += float(o["filled_qty"]) * (1 if o["side"] == "buy" else -1)
ever = defaultdict(Counter)
for (d_, t_), ss in list(appr.items()) + list(picks.items()):
    for x in ss: ever[t_][team_of(x) or "?"] += 1
ETFS = {"SPY", "QQQ", "IWM", "DIA", "TLT", "IEF", "SHY", "GLD", "SLV", "HYG", "LQD", "XLE", "XLF", "XLK", "XLV", "XLY", "XLP", "XLU", "XLI", "XLB", "XLRE", "XLC", "SH", "REM", "MORT", "USO", "UNG"}
def codepath(o, d):
    sym = o["symbol"]; st = stamp(o["client_order_id"]); e = set(ever.get(sym, {})) - {"?"}
    if prev[o["id"]] > 1e-9 or sym in WL or sym in ETFS: return None
    if st == "manageragent" or (st == "unstamped" and e and e <= {"R&D", "FE (FE-lane research agents)", "FI"}):
        if e == {"R&D"} or (st == "manageragent" and not e - {"R&D"}):
            why = ("code path: new %s buy by the Manager; not on ReviewAgent's watchlist, so only research picks could have proposed it; every recorded pick of %s is R&D (%d records)" % (sym, sym, sum(ever[sym].values()))) if e else \
                  ("code path: new %s buy by the Manager; not on ReviewAgent's watchlist, so only research picks (R&D research team) could have proposed it; no surviving pick names the agent" % sym)
            return "R&D", "likely", why
        if st == "manageragent":
            return "R&D research team (lane unclear)", "likely", "code path: non-watchlist new buy => research picks; recorded picks of %s: %s" % (sym, dict(ever[sym]))
    return None
def classify(o, d):
    oid, sym = o["id"], o["symbol"]; st = stamp(o["client_order_id"])
    ts = [(s, how) for s, how, _ in idsrc.get(oid, []) if team_of(s)]
    teams = {team_of(s) for s, _ in ts}
    ev = "; ".join(sorted({"%s [%s]" % (s, h) for s, h in ts}))[:200]
    if len(teams) == 1: return teams.pop(), "proven", ev
    if len(teams) > 1: return "unknown", "conflict", ev
    if st == "chairman": return "FE (Jack manual)", "proven", "chairman- client id (Jack's manual FE-lane buy, decision_journal)"
    if sym == "SH": return "SH hedge (rule, no team)", "proven", "symbol SH: regime/tail hedge rule (alpaca_trader.manage_regime_hedge/manage_tail_hedge)"
    if o["side"] == "sell":
        if st == "main": return "Momentum-short rule (no team)", "likely", "short opened with stamp main: main.py's only short opener is trader.manage_momentum_shorts()"
        if st == "unstamped" and d >= "2026-06-09": return "Momentum-short rule (no team)", "likely", "unstamped short after 2026-06-09; main.py's only short opener is manage_momentum_shorts()"
        return "unknown", "none", "short with no decision record (stamp %s)" % st
    if st == "main": return "Macro/ETF", "likely", "non-SH buy stamped main: main.py Step 4d (ETF Pod 3 orders from etf_pod_board) is the only main.py path that buys"
    srcs = set()
    for dd in near(d, 1): srcs |= appr.get((dd, sym), set())
    tt = {team_of(s) for s in srcs if team_of(s)}
    if len(tt) == 1: return tt.pop(), "likely", ("approved same/prior day via " + ", ".join(sorted(srcs)))[:150]
    pc = [(p, src) for a, z, p, src in claims.get(sym, []) if p in POD and a <= d <= z]
    named = [(p, src) for p, src in pc if team_of(src) and not src.startswith("adopted")]
    if named and not tt: return team_of(named[-1][1]), "likely", "pod claim %s source %s" % named[-1]
    if len(tt) > 1: return "unknown", "conflict", ("approved via several teams: " + ", ".join(sorted(srcs)))[:150]
    retired = [p for p, src in pc if src == "retired claim (no source)"]
    if retired:
        cp = codepath(o, d)
        if retired[-1] == "pod1_rd" and cp: return cp[0], cp[1], cp[2] + "; also a retired pod1_rd claim"
        if retired[-1] == "pod1_rd": return "R&D or Manager's ReviewAgent", "pod-only", "retired pod1_rd claim, no agent named (pod1 takes both R&D picks and ReviewAgent buys)"
        return POD[retired[-1]], "likely", "retired pod claim covering the date (pod only, no agent)"
    pk = set()
    for dd in near(d, 3): pk |= picks.get((dd, sym), set())
    tp = {team_of(s) for s in pk if team_of(s)}
    if len(tp) == 1: return tp.pop(), "likely", ("pick logged in performance_ledger by " + ", ".join(sorted(pk)))[:150]
    cp = codepath(o, d)
    if cp: return cp
    if [1 for p, src in pc if src.startswith("adopted")]: return "unknown", "adopted-only", "only an 'adopted' ownership claim (rule, not evidence)"
    return "unknown", "none", "no decision record found (stamp %s)" % st

# ---------- 4. FIFO lots, mark, reconcile
cur = {p["symbol"]: float(p["current_price"]) for p in bx["positions"]}; bq = {p["symbol"]: float(p["qty"]) for p in bx["positions"]}
lots = defaultdict(deque); L = {}
for o in fills:
    q = float(o["filled_qty"]); px = float(o["filled_avg_price"]); s = o["symbol"]; sg = 1 if o["side"] == "buy" else -1; d = o["filled_at"][:10]
    rest = q
    while rest > 1e-9 and lots[s] and lots[s][0][0] * sg < 0:
        lot = lots[s][0]; take = min(abs(lot[0]), rest); info = L[lot[2]]
        info["realized"] += take * (px - lot[1]) * (1 if lot[0] > 0 else -1); info["last"] = d
        lot[0] += take * sg; rest -= take
        if abs(lot[0]) <= 1e-9: lots[s].popleft(); info["closed"] = True
    if rest > 1e-9:
        team, conf, why = classify(o, d)
        L[o["id"]] = dict(team=team, conf=conf, why=why, sym=s, qty=rest, px=px, side=sg, first=d, last=d, realized=0.0, closed=False,
                          open_pl=0.0, stamp=stamp(o["client_order_id"]), kind=("ADD" if prev[o["id"]] > 1e-9 else "NEW") if sg > 0 else "SHORT")
        lots[s].append([rest * sg, px, o["id"]])
for s, dq in lots.items():
    for qty, px, lid in dq:
        if abs(qty) > 1e-9 and s in cur: L[lid]["open_pl"] += qty * (cur[s] - px)
mism = {s: (round(sum(x[0] for x in lots[s]), 4), bq.get(s)) for s in set(lots) | set(bq) if abs(sum(x[0] for x in lots[s]) - bq.get(s, 0)) > 1e-6}
eq = float(bx["account"]["equity"]); tot = sum(i["realized"] + i["open_pl"] for i in L.values())
other = Counter()
for a in bx["activities"]:
    if a.get("activity_type") not in ("FILL", "JNLC"): other[a.get("activity_type")] += float(a.get("net_amount") or 0)
print("fills", len(fills), "lots", len(L), "qty mismatch", mism)
print("equity %.2f change %+.2f lots total %+.2f gap %+.2f non-trade cash %s" % (eq, eq - 100000, tot, eq - 100000 - tot, dict(other)))
for oid, i in L.items():
    if i["conf"] not in ("proven", "likely") and i["side"] > 0:
        c = set()
        for dd in window(i["first"], 10): c |= appr.get((dd, i["sym"]), set()) | picks.get((dd, i["sym"]), set())
        i["cands"] = sorted(c)
rows = defaultdict(Counter)
for i in L.values():
    k = (i["team"], i["conf"] if i["conf"] in ("proven", "likely") else "unknown")
    r = rows[k]; r["lots"] += 1; r["closed"] += i["closed"]; r["wins"] += bool(i["closed"] and i["realized"] > 0)
    r["real"] += i["realized"]; r["open"] += i["open_pl"]
for k in sorted(rows):
    r = rows[k]; print("%-34s %-8s lots %4d closed %4d win %3.0f%% realized %9.2f open %8.2f total %9.2f" % (k[0], k[1], r["lots"], r["closed"], 100 * r["wins"] / max(1, r["closed"]), r["real"], r["open"], r["real"] + r["open"]))
print("unrecognised sources:", sorted(UNREC))
with open(OUT + "/lots.csv", "w", newline="") as fh:
    w = csv.writer(fh)
    w.writerow(["order_id", "opened", "symbol", "kind", "stamp", "qty", "entry_px", "cost", "closed", "last", "realized", "open", "total", "team", "confidence", "evidence", "candidates_within_10d", "on_reviewagent_watchlist"])
    for oid, i in sorted(L.items(), key=lambda kv: (kv[1]["first"], kv[1]["sym"])):
        w.writerow([oid, i["first"], i["sym"], i["kind"], i["stamp"], round(i["qty"], 4), round(i["px"], 4), round(i["qty"] * i["px"], 2), i["closed"], i["last"],
                    round(i["realized"], 2), round(i["open_pl"], 2), round(i["realized"] + i["open_pl"], 2), i["team"],
                    i["conf"] if i["conf"] in ("proven", "likely") else "unknown", i["why"], " | ".join(i.get("cands", [])), i["sym"] in WL])
print("wrote", OUT + "/lots.csv")
