#!/usr/bin/env python3
# =============================================================================
# APEX CAPITAL — DAILY DATA BACKUP
# =============================================================================
# Creates a timestamped snapshot of the data/ directory to data/backups/.
# Run automatically at the end of the daily pipeline (main.py Step 12+)
# or manually at any time.
#
# Retention policy: keeps the newest snapshot of each of the last MAX_BACKUPS (3) days.
#
# Usage:
#   python3 backup_data.py              # backup and prune
#   python3 backup_data.py --list       # list existing backups
#   python3 backup_data.py --restore YYYY-MM-DD  # restore from a specific date
# =============================================================================

import argparse
import gzip
import json
import logging
import os
import re
import shutil
from datetime import datetime, timedelta
from pathlib import Path

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("backup")

BASE_DIR    = Path(__file__).parent
DATA_DIR    = BASE_DIR / "data"
BACKUP_DIR  = DATA_DIR / "backups"
MAX_BACKUPS = 3    # rolling window. Was 30: on the prod VM's 9.7GB disk, each
                   # snapshot is ~1.3GB, so 30 days would need ~40GB — the backup
                   # job itself filled the disk to 100% twice in July 2026. Three
                   # dailies + GitHub (code) + EDGAR (rebuildable DBs) is plenty.

# Only directories named like run_backup()'s own timestamp are snapshots.
# data/backups/ is shared: cit_director writes per-file .bak copies into
# data/backups/cit_inline/. Until 2026-10-17 the pruner counted every subdir,
# and "cit_inline" sorts after "2026-..." so it was never pruned and held one
# of the three slots forever — prod kept 2 daily snapshots, not 3.
_SNAPSHOT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{6}$")


def _snapshots() -> list:
    return sorted(
        [d for d in BACKUP_DIR.iterdir() if d.is_dir() and _SNAPSHOT_RE.match(d.name)],
        key=lambda d: d.name,
    )

def _is_complete(snapshot: Path) -> bool:
    """A snapshot is complete once run_backup wrote its manifest, which it
    does only after every file was copied."""
    return (snapshot / "_manifest.json").is_file()


# Files that are runtime-only, rebuildable, or too big — not backed up
EXCLUDE_PATTERNS = {
    "backups",              # don't backup the backup directory itself
    "canary_alert.json",    # transient alert state — regenerated each run
    "historical_13f.db",    # 144MB+, fully rebuildable from EDGAR scraper
    "matrix_cache",         # regenerable model matrices (200MB+)
    "price_cache.pkl",      # re-downloadable from yfinance (23MB+)
    "edgar_cache",          # re-downloadable filings cache
    "filing_tickers.json",  # 102MB derived file, rebuilt by label builder
    "fe_fundamentals_cache",# re-downloadable EDGAR fundamentals
    "slow_gate_logs",       # 33MB of push-gate run logs — logs, not state
    "fe_funnel_cache",      # fe_funnel.CACHE_DIR: SEC/Yahoo downloads. 310MB of
                            # the VM's 407MB snapshot on 2026-12-27
}

# JSON at or above this size is stored gzipped (name.json.gz). Measured on the
# VM 2026-11-12: each snapshot was ~344MB, 250MB of it three Kalshi files
# (shadow_book 145MB, quote_track 65MB, predictions 31MB) that gzip ~13x. Three
# snapshots were 1GB of a 9.7GB disk and put it back at 87% within a day of a
# cleanup. They are NOT excluded: the shadow book and quote track are recorded
# observations the calibration evidence rests on, and cannot be rebuilt.
GZIP_MIN_BYTES = 8 * 1024 * 1024

# Top-level files that are backed up. Was ".json" only until 2026-12-26, so
# every append-only history in data/ was never in any snapshot: the
# reconciliation history (reconciliation_history.jsonl), the daily scoreboard
# (scoreboard_history.csv), the firm/pod/Kalshi P&L histories, and the Kalshi
# copy-trade ledger of real-money orders (kalshi_copytrade_ledger.jsonl).
BACKUP_SUFFIXES = (".json", ".jsonl", ".csv")


CIT_INLINE_KEEP_DAYS = 30
_CIT_BAK_RE = re.compile(r"^(?P<src>.+)\.(?P<ts>\d{8}_\d{6})\.bak$")


def prune_cit_inline(now=None, keep_days: int = CIT_INLINE_KEEP_DAYS) -> list:
    """Delete cit_director's per-file .bak copies older than `keep_days`,
    always keeping the newest copy of each source file.

    G6 (2026-12-26): data/backups/cit_inline held 12,928 files / 365 MB on the
    VM's 9.7 GB disk, growing ~100 MB a month, and nothing ever pruned it. The
    copies are of .py source that git also holds. Age is read from the
    timestamp in the NAME: shutil.copy2 keeps the source's mtime, so a file's
    mtime says when the code was last edited, not when it was backed up."""
    now = now or datetime.now()
    cutoff = now - timedelta(days=keep_days)
    # Resolved at call time from BACKUP_DIR, so anything that sandboxes
    # BACKUP_DIR (the suite's backup tests) can never reach the live folder.
    cit_dir = BACKUP_DIR / "cit_inline"
    if not cit_dir.is_dir():
        return []
    newest, old = {}, []
    for f in cit_dir.iterdir():
        m = _CIT_BAK_RE.match(f.name)
        if not (m and f.is_file()):
            continue
        try:
            ts = datetime.strptime(m.group("ts"), "%Y%m%d_%H%M%S")
        except ValueError:
            continue
        src = m.group("src")
        if src not in newest or ts > newest[src][0]:
            newest[src] = (ts, f)
        if ts < cutoff:
            old.append(f)
    keep = {f for _ts, f in newest.values()}
    removed = []
    for f in old:
        if f not in keep:
            f.unlink()
            removed.append(f.name)
    return removed


def run_backup(quiet: bool = False) -> dict:
    """
    Create a timestamped snapshot of data/ in data/backups/YYYY-MM-DD_HHMMSS/.
    Keeps the newest complete snapshot of each of the last MAX_BACKUPS days.
    Returns a dict with backup metadata.
    """
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    dest      = BACKUP_DIR / timestamp

    if not DATA_DIR.exists():
        logger.warning("  data/ directory not found — nothing to back up")
        return {"status": "skipped", "reason": "data/ not found"}

    # Copy all JSON files in data/ (not subdirectories, not excluded)
    dest.mkdir(exist_ok=True)
    copied = []
    for item in DATA_DIR.iterdir():
        if item.name in EXCLUDE_PATTERNS:
            continue
        if item.is_file() and item.suffix in BACKUP_SUFFIXES:
            if item.stat().st_size >= GZIP_MIN_BYTES:
                with open(item, "rb") as fi, gzip.open(dest / (item.name + ".gz"), "wb", compresslevel=6) as fo:
                    shutil.copyfileobj(fi, fo, 1 << 20)
                shutil.copystat(item, dest / (item.name + ".gz"))
            else:
                shutil.copy2(item, dest / item.name)
            copied.append(item.name)
        elif item.is_dir() and item.name not in EXCLUDE_PATTERNS:
            shutil.copytree(item, dest / item.name, ignore=shutil.ignore_patterns("backups"))

    # Write a manifest
    manifest = {
        "backup_timestamp": timestamp,
        "files_copied":     sorted(copied),
        "file_count":       len(copied),
        "source_dir":       str(DATA_DIR),
        "backup_dir":       str(dest),
    }
    with open(dest / "_manifest.json", "w") as f:
        json.dump(manifest, f, indent=2)

    if not quiet:
        logger.info(f"  ✅ Backup created: {dest.name} ({len(copied)} files)")

    # ── Pruning ───────────────────────────────────────────────────────────
    # Only COMPLETE snapshots count toward the three kept. A run that died
    # mid-copy (the disk filled twice in July 2026) leaves a dated folder with
    # no manifest; counted as a backup, three such runs in a row would prune
    # every good snapshot and keep three broken ones (found 2026-12-26). A
    # half-written snapshot is removed instead: it holds disk and restores
    # nothing reliably.
    pruned = []
    for broken in [d for d in _snapshots() if d != dest and not _is_complete(d)]:
        shutil.rmtree(broken)
        pruned.append(broken.name)
        if not quiet:
            logger.info(f"  🗑  Removed incomplete backup: {broken.name}")
    # Keep the newest complete snapshot of each of the last MAX_BACKUPS
    # DAYS, not the last MAX_BACKUPS runs. On 2026-12-25 three hand runs
    # evicted the dailies and the oldest backup left was 25 h old (G7). Same
    # disk budget: still at most MAX_BACKUPS snapshots.
    keep = set()
    days = set()
    for d in reversed([d for d in _snapshots() if _is_complete(d)]):
        day = d.name[:10]
        if day not in days and len(days) < MAX_BACKUPS:
            days.add(day)
            keep.add(d.name)
    keep.add(dest.name)
    for old in [d for d in _snapshots() if d.name not in keep]:
        shutil.rmtree(old)
        pruned.append(old.name)
        if not quiet:
            logger.info(f"  🗑  Pruned old backup: {old.name}")

    try:
        _cit = prune_cit_inline()
        if _cit and not quiet:
            logger.info(f"  🗑  Pruned {len(_cit)} cit_inline .bak file(s) older than "
                        f"{CIT_INLINE_KEEP_DAYS} days")
        manifest["cit_inline_pruned"] = len(_cit)
    except Exception as e:
        logger.warning(f"  cit_inline prune failed: {e}")
    manifest["pruned"] = pruned
    # Re-write the manifest: pruning is the one DESTRUCTIVE thing this function
    # does (shutil.rmtree above), and it happens after the manifest was written,
    # so no backup on disk recorded which backups it deleted. The only record
    # was a log line and the returned dict, and the caller discards both. If a
    # backup is ever found missing, this file is where you would look.
    with open(dest / "_manifest.json", "w") as f:
        json.dump(manifest, f, indent=2)
    # Liveness (G20): files copied. A backup that copied nothing is NO_OUTCOME.
    try:
        import liveness
        _n = int(manifest.get("file_count") or 0)
        liveness.beat("backup", _n, max(_n, 1))
    except Exception:
        pass
    return {"status": "ok", **manifest}


def list_backups():
    """Print all existing backups with their file counts."""
    if not BACKUP_DIR.exists():
        print("No backups found — data/backups/ does not exist yet.")
        return

    backups = _snapshots()
    if not backups:
        print("No backups found.")
        return

    print(f"\n  {'BACKUP TIMESTAMP':<25}  {'FILES':<8}  PATH")
    print("  " + "-" * 60)
    for b in backups:
        manifest_path = b / "_manifest.json"
        n_files = "?"
        if manifest_path.exists():
            try:
                with open(manifest_path) as f:
                    m = json.load(f)
                n_files = m.get("file_count", "?")
            except Exception:
                pass
        print(f"  {b.name:<25}  {str(n_files):<8}  {b}")
    print(f"\n  {len(backups)} backup(s) found (max {MAX_BACKUPS} retained)\n")


def restore_backup(date_str: str):
    """
    Restore data/ from a backup whose name starts with date_str (YYYY-MM-DD).
    """
    if not BACKUP_DIR.exists():
        print(f"No backups found.")
        return

    matches = [d for d in _snapshots() if d.name.startswith(date_str)]
    if not matches:
        print(f"No backup found for date: {date_str}")
        return
    if len(matches) > 1:
        print(f"Multiple backups match '{date_str}':")
        for m in matches:
            print(f"  {m.name}")
        print("Please be more specific (include time: YYYY-MM-DD_HHMMSS).")
        return

    src = matches[0]
    print(f"\n  ⚠️  RESTORE: This will overwrite data/ with backup {src.name}")
    confirm = input("  Type 'yes' to proceed: ").strip().lower()
    if confirm != "yes":
        print("  Restore cancelled.")
        return

    # Copy each file from backup back to data/
    restored = 0
    for item in src.iterdir():
        if item.name == "_manifest.json":
            continue
        target = DATA_DIR / item.name
        if item.is_file() and item.name.endswith(".json.gz"):
            target = DATA_DIR / item.name[:-3]
            with gzip.open(item, "rb") as fi, open(target, "wb") as fo:
                shutil.copyfileobj(fi, fo, 1 << 20)
            restored += 1
        elif item.is_file():
            shutil.copy2(item, target)
            restored += 1
        elif item.is_dir():
            if target.exists():
                shutil.rmtree(target)
            shutil.copytree(item, target)
            restored += 1

    print(f"  ✅ Restored {restored} item(s) from backup {src.name} → data/")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Apex Capital — Data Backup Utility")
    parser.add_argument("--list",    action="store_true", help="List all existing backups")
    parser.add_argument("--restore", metavar="DATE",      help="Restore from backup (YYYY-MM-DD)")
    args = parser.parse_args()

    if args.list:
        list_backups()
    elif args.restore:
        restore_backup(args.restore)
    else:
        result = run_backup()
        if result["status"] == "ok":
            print(f"  Backup complete: {result.get('backup_timestamp')} ({result.get('file_count')} files)")
        else:
            print(f"  Backup skipped: {result.get('reason')}")
