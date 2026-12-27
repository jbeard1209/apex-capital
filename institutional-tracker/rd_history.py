"""rd_history — the one rule for which rd_ml_history.json rows can be used.

rd_ml_history.json has one writer, rd_team_leader (since 2026-12-27; before
that ml_rd_bridge_agent appended rows too). Readers that turn rows into ML
labels or features (ml_regime_trainer, predictive_model/rd_signal_extractor)
filter with usable_rows(). Nothing here deletes a row.
"""

# Written on every rd_team_leader row from 2026-12-27: which definition of
# breadth the row uses. Rows without it are judged by rd_history_row_usable().
BREADTH_DEF = "all_scored_score_ge_6"


def rd_history_row_usable(row: dict, n_assigned: int = 8) -> bool:
    """Whether an rd_ml_history row's breadth/regime numbers can be trusted.

    D16/F18/F21 (2026-12-27). Until 2026-12-26 every rd_team_leader row had
    all-zero sector scores (RSI 50, return 0: the F18 wrong-key read), so its
    regime was always -1; rows from the F18 fix until F21 counted only the 8
    assigned (top-scoring) sectors, so breadth was ~100%; and
    ml_rd_bridge_agent appended rows with a DIFFERENT breadth definition
    (share of BULLISH trends) under the same field names. Measured 12-27: Mac
    264/419 rows zeroed, VM 238/239 leader rows zeroed + 261 bridge rows.
    Readers that turn these rows into labels or features must skip them; the
    rows stay on disk (their top_picks are real research picks).
    """
    if not isinstance(row, dict):
        return False
    if row.get("source", "rd_team_leader") != "rd_team_leader":
        return False
    if row.get("breadth_def") == BREADTH_DEF:
        return True
    rows = row.get("sector_scores") or []
    if len(rows) <= n_assigned:          # none, or only the assigned sectors
        return False
    zeroed = all((r.get("score") or 0) == 0
                 and float(r.get("rsi", 50) or 50) == 50.0
                 and float(r.get("ret_1m", 0) or 0) == 0.0 for r in rows)
    return not zeroed


def usable_rows(history) -> list:
    """The rows of a loaded rd_ml_history.json that rd_history_row_usable keeps."""
    return [r for r in (history if isinstance(history, list) else [])
            if rd_history_row_usable(r)]
