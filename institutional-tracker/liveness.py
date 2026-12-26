#!/usr/bin/env python3
"""
APEX CAPITAL -- OUTCOME LIVENESS (audit module M00)
===================================================
Why this exists: July-November 2026 failures all had one shape -- a feature ran,
exited 0, rewrote its report, and did NOT do its job (board voted on 0 proposals
for 12 weeks; deputy board decided nothing for a week; approvals never executed).
Monitors asked "did a file change?" -- never "did the outcome happen, as often as
it should?"  See docs/audit/LIVENESS_GAPS.md.

Three parts:
  1. beat(feature, n_done, n_examined)  -- a feature calls this when it did its JOB
     ("voted on 4 of 4"), not when it started. Writes data/heartbeats/<feature>.json.
  2. config/liveness.json -- the registry: per feature max_silence_hours, min_n_done,
     and `applies_if` (optional heartbeat/path gate so "0 done" is only a failure when
     work was pending).
  3. check() / `python3 liveness.py` -- the watcher. Alarms on: missing heartbeat,
     stale heartbeat, or a fresh heartbeat with n_done < min_n_done (the crashed-vote
     shape: alive but did nothing).  Registered features that nobody instruments yet
     are reported as UNINSTRUMENTED, never as healthy. The watcher beats itself and
     pings APEX_LIVENESS_HC_URL (healthchecks.io dead-man's switch) so that if the
     watcher dies, an external service tells Jack.

Per-host: heartbeats are host-local data/ (no state sync between hosts). A registry
entry names `hosts` it is expected on; the watcher only judges those.
"""
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
REGISTRY = HERE / "config" / "liveness.json"


def _under_test():
    """True only when a test runner is the entry point.

    This used to be `"unittest" in sys.modules`. scikit-learn, xgboost,
    lightgbm and matplotlib all import unittest, so every main.py run that
    touched the ML model was "under test": on 2026-11-20 the VM's 16:00
    main.py wrote coherence_laws / internal_audit / hr_evaluation heartbeats to
    /tmp/apex_heartbeats_under_test, and the liveness watcher filed both as
    "no heartbeat file". A guard keyed on what is LOADED is fooled by any
    library; key on what is RUNNING (__main__), plus pytest, which no library
    imports."""
    if "pytest" in sys.modules:
        return True
    main = sys.modules.get("__main__")
    spec_name = getattr(getattr(main, "__spec__", None), "name", "") or ""
    if spec_name.split(".")[0] in ("unittest", "pytest"):
        return True
    base = os.path.basename(getattr(main, "__file__", "") or "")
    return base.startswith("test_") or base.endswith("_test.py")


def _hb_dir():
    env = os.environ.get("APEX_HEARTBEAT_DIR")
    if env:
        return Path(env)
    # A test is not a run of the firm. Once 16 production paths beat, any test
    # that drives one of them (run_audit, run_deputy_board, ...) would refresh
    # the REAL heartbeat and prove the job alive by the act of testing it --
    # the coherence_report checked_at trap. No production module imports
    # unittest (pinned in test_liveness), so its presence means "under test".
    if _under_test():
        import tempfile
        return Path(tempfile.gettempdir()) / "apex_heartbeats_under_test"
    return DATA / "heartbeats"


def _host():
    return os.environ.get("APEX_HOST_ID", "") or os.uname().nodename


def beat(feature, n_done, n_examined, now=None):
    """Record that `feature` did its job. Never raises (must not break a pipeline)."""
    try:
        d = _hb_dir()
        d.mkdir(parents=True, exist_ok=True)
        rec = {"feature": feature, "n_done": int(n_done), "n_examined": int(n_examined),
               "host": _host(),
               "ts": (now or datetime.now(timezone.utc)).isoformat()}
        tmp = d / (feature + ".json.tmp")
        tmp.write_text(json.dumps(rec))
        os.replace(tmp, d / (feature + ".json"))
        return True
    except Exception:
        return False


def _read_hb(feature):
    try:
        return json.loads((_hb_dir() / (feature + ".json")).read_text())
    except Exception:
        return None


def _age_hours(rec, now):
    try:
        ts = datetime.fromisoformat(rec["ts"])
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return (now - ts).total_seconds() / 3600.0
    except Exception:
        return None


def _weekday_hours(rec, now):
    """Age in hours with Saturday and Sunday (UTC) removed.

    A weekdays_only job last beat on Friday afternoon is ~70 wall-clock hours
    old on Monday morning; judged on wall time it would page every Monday.
    """
    try:
        ts = datetime.fromisoformat(rec["ts"])
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
    except Exception:
        return None
    if ts >= now:
        return 0.0
    total, cur = 0.0, ts
    from datetime import timedelta
    while cur < now:
        nxt = min(now, (cur + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0))
        if cur.weekday() < 5:
            total += (nxt - cur).total_seconds()
        cur = nxt
    return total / 3600.0


# scripts/fe_only_crontab.py comments a job out with this prefix (2026-12-23).
FROZEN_MARKER = "#FROZEN-FE-ONLY "


def _cut_scripts():
    """Scripts whose crontab line fe_only_crontab.py has switched off on THIS
    host. Any failure reads as "nothing cut", so every feature stays judged."""
    import re
    try:
        out = subprocess.run(["crontab", "-l"], capture_output=True, text=True,
                             timeout=10).stdout
    except Exception:
        return set()
    return {m for ln in out.splitlines() if ln.startswith(FROZEN_MARKER)
            for m in re.findall(r"[A-Za-z0-9_/]+\.(?:py|sh)\b", ln)}


def check(registry=None, now=None, host=None, cut=None):
    """Judge every registered feature. Returns {'n_examined', 'alarms', 'results'}.

    status per feature: OK | MISSING | STALE | NO_OUTCOME | UNINSTRUMENTED | AWAITING_FIRST_BEAT | SKIPPED | FROZEN
    Only MISSING/STALE/NO_OUTCOME are alarms. UNINSTRUMENTED means "registered but
    nothing writes its heartbeat yet" -- reported loudly, counted, but not paged on
    (it would page forever on day one); it is the burn-down list.
    """
    now = now or datetime.now(timezone.utc)
    host = host or _host()
    if registry is None:
        registry = json.loads(REGISTRY.read_text())
    feats = registry.get("features", {})
    cut = _cut_scripts() if cut is None else set(cut)
    results, alarms = {}, []
    for name, spec in feats.items():
        off = spec.get("frozen_when_off")
        if off and off in cut:
            # Its cron line was switched off on purpose (Jack, 2026-12-23: only
            # First Eagle runs). Reported by name, never judged: a cut job's
            # silence is the plan. Keyed on the live crontab, not on a config
            # flag, so a job still running keeps its alarm (the flag version
            # would have silenced the live Kalshi copier before the cut).
            results[name] = {"status": "FROZEN", "why": off + " is switched off in the crontab"}
            continue
        hosts = spec.get("hosts")
        if hosts and host not in hosts:
            results[name] = {"status": "SKIPPED", "why": "not expected on " + host}
            continue
        if now.weekday() >= 5 and spec.get("weekdays_only"):
            results[name] = {"status": "SKIPPED", "why": "weekend"}
            continue
        rec = _read_hb(name)
        if rec is None:
            st = "UNINSTRUMENTED" if not spec.get("instrumented") else "MISSING"
            if st == "MISSING" and spec.get("instrumented_since"):
                # A job wired by today's deploy has not had one cadence to run yet.
                # Without this, every deploy that adds a beat pages the Chairman
                # queue an hour later for jobs that are fine (2026-11-19: 15 HIGH
                # rows were about to be filed at 09:07Z). Grace = one
                # max_silence window from instrumented_since, then MISSING again.
                # An unparseable date gives age None -> MISSING (fail closed).
                since = {"ts": str(spec["instrumented_since"]).replace("Z", "+00:00")}
                g = (_weekday_hours(since, now) if spec.get("weekdays_only")
                     else _age_hours(since, now))
                if g is not None and g <= float(spec["max_silence_hours"]):
                    st = "AWAITING_FIRST_BEAT"
            results[name] = {"status": st}
            if st == "MISSING":
                alarms.append((name, "no heartbeat file but feature is marked instrumented"))
            continue
        age = (_weekday_hours(rec, now) if spec.get("weekdays_only")
               else _age_hours(rec, now))
        if age is None or age > float(spec["max_silence_hours"]):
            results[name] = {"status": "STALE", "age_h": age}
            alarms.append((name, "last outcome %s h ago (limit %s h)"
                           % ("unknown" if age is None else round(age, 1),
                              spec["max_silence_hours"])))
        elif rec.get("n_done", 0) < spec.get("min_n_done", 1) and rec.get("n_examined", 0) > 0:
            # Alive, looked at work, did none of it: the crashed-vote shape.
            results[name] = {"status": "NO_OUTCOME", "age_h": age,
                             "n_done": rec.get("n_done"), "n_examined": rec.get("n_examined")}
            alarms.append((name, "ran but did %s of %s (min %s)"
                           % (rec.get("n_done"), rec.get("n_examined"), spec.get("min_n_done", 1))))
        else:
            results[name] = {"status": "OK", "age_h": age}
    return {"n_examined": len(feats), "alarms": alarms, "results": results,
            "n_uninstrumented": sum(1 for r in results.values() if r["status"] == "UNINSTRUMENTED")}


def _escalate(report, path=None):
    try:
        import chairman_queue
        path = path or chairman_queue.DEFAULT_PATH
        entries = [{"severity": "HIGH", "status": "awaiting_chairman",
                    "dedup_key": "liveness:" + n,
                    "description": "LIVENESS: %s -- %s" % (n, why)}
                   for n, why in report["alarms"]]
        if entries:
            chairman_queue.submit(entries, "liveness", path=path)
        # Close what this run re-measured OK. Until 2026-12-13 this function
        # only filed: 9 rows sat open on the VM (order_gate, short_covers,
        # deputy_board, ...) while the watcher itself reported 0 alarms, each
        # walking toward a board escalation. Only status OK closes -- SKIPPED
        # (weekend / other host) did not look, so it proves nothing.
        ok = ["liveness:" + n for n, r in report.get("results", {}).items()
              if r.get("status") == "OK"]
        if ok:
            chairman_queue.resolve(ok, "liveness", path=path)
    except Exception:
        pass


def main():
    rep = check()
    if "--no-alert" not in sys.argv:
        _escalate(rep)
    # Watcher beats itself: 'done' = features it judged.
    beat("liveness_watcher", rep["n_examined"] - rep["n_uninstrumented"], rep["n_examined"])  # external HC ping is the real watch-the-watcher
    print("liveness: examined=%d alarms=%d uninstrumented=%d"
          % (rep["n_examined"], len(rep["alarms"]), rep["n_uninstrumented"]))
    for n, why in rep["alarms"]:
        print("  ALARM", n, "-", why)
    url = os.environ.get("APEX_LIVENESS_HC_URL", "")
    if url and rep["n_examined"] > 0:  # dead-man's switch: only ping if we actually judged something
        try:
            subprocess.run(["curl", "-fsS", "--max-time", "10", url],
                           capture_output=True, timeout=15)
        except Exception:
            pass
    return 1 if rep["alarms"] else 0


if __name__ == "__main__":
    sys.exit(main())
