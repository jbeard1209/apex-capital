"""isolated_tree — run the test suite in a throwaway copy, never the live tree.

F12 (2026-12-27): slow_gate.py (VM cron 03:30 UTC) and
signoff_promotion_gate.py (VM cron 08:30 UTC) ran test_pipeline_smoke.py
with cwd = the live ~/institutional-tracker. The suite sandboxes the state
files listed in its _LIVE_STATE, but many modules write report files through
hard-coded "data/..." paths, so every nightly run overwrote live reports
(firm_channel.json, ops_director_report.json, agent_status.json,
board_reminders.json, the CIT reports, ...) with test fixtures. Earlier
rounds of the same bug wrote data/.fi_armed and fake hedge outcomes into the
live tree. Listing file after file cannot close that class; running in a
copy does.

The copy holds the code and the small data files. It leaves out logs,
caches, backups, any data file over MAX_FILE_BYTES (the 13F database, the
price cache) and every arm or halt file, so nothing in the copy can be armed.

The copy lives in a fresh temp directory, outside any git checkout, so the
suite sees what it sees on the VM (an rsynced tree): tests that need the repo
skip there rather than reading the live checkout's git index.
"""
from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
TMP_PREFIX = "apex_test_tree_"

MAX_FILE_BYTES = 20 * 1024 * 1024          # skip big data files (DBs, price cache)
MAX_TREE_BYTES = 600 * 1024 * 1024         # fail closed rather than fill the VM disk
# Repo-level files some modules read from BASE_DIR.parent (the host census,
# the shipped pre-push hook). Copied beside the tree when the live tree has
# them, so the copy reads what the live tree would.
SIBLINGS = ("docs/INFRASTRUCTURE.md", "INFRASTRUCTURE.md", "scripts/git-hooks/pre-push")
SKIP_DIRS = {"logs", "__pycache__", "backups", "slow_gate_logs", ".git",
             ".pytest_cache", "node_modules", "fe_funnel_cache"}


def _is_arm_or_halt(name: str) -> bool:
    n = name.lower()
    return n.startswith(".kalshi_") or n.endswith("_armed") or n.endswith("_halted") \
        or n == ".fi_armed" or n == ".fe_executor_armed"


def _ignore(base: Path):
    def ignore(dirpath: str, names: list[str]) -> set[str]:
        skip = set()
        for n in names:
            p = Path(dirpath) / n
            if n in SKIP_DIRS and p.is_dir():
                skip.add(n)
            elif _is_arm_or_halt(n):
                skip.add(n)
            elif p.is_file() and not p.is_symlink():
                try:
                    if p.stat().st_size > MAX_FILE_BYTES:
                        skip.add(n)
                except OSError:
                    skip.add(n)
        return skip
    return ignore


def _tree_bytes(root: Path) -> int:
    total = 0
    for dp, _dn, fn in os.walk(root):
        for f in fn:
            try:
                total += (Path(dp) / f).stat().st_size
            except OSError:
                pass
    return total


def build(base: Path | None = None, dest: Path | None = None) -> Path:
    """Copy `base` (the live tree) to `dest` and return `dest`. Raises
    RuntimeError if the copy would be too big for the disk budget."""
    base = Path(base or BASE_DIR)
    dest = Path(dest) if dest else Path(tempfile.mkdtemp(prefix=TMP_PREFIX)) / base.name
    if dest.resolve() == base.resolve():
        raise RuntimeError("isolated tree must not be the live tree")
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(base, dest, ignore=_ignore(base), symlinks=True)
    for rel in SIBLINGS:
        src = base.parent / rel
        if src.is_file():
            out = dest.parent / rel
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, out)
    size = _tree_bytes(dest)
    if size > MAX_TREE_BYTES:
        remove(dest)
        raise RuntimeError(f"isolated tree is {size >> 20} MB, over the "
                           f"{MAX_TREE_BYTES >> 20} MB budget")
    return dest


def remove(dest: Path) -> None:
    """Delete a tree made by build(), and its temp parent if build() made it."""
    dest = Path(dest)
    shutil.rmtree(dest, ignore_errors=True)
    if dest.parent.name.startswith(TMP_PREFIX):
        shutil.rmtree(dest.parent, ignore_errors=True)
