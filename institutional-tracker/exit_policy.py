"""
exit_policy.py: which holdings the firm-wide generic exits must leave alone.

Jack, 2026-12-26 ("Write down what would prove us wrong before buying, and sell
on that"): First Eagle holds for years and exits on its own rules (a 25% hard
stop plus written thesis breaks). The generic exits (alpaca_trader's 7% stop /
+20% take-profit / 60-day hold, review_agent's same rules, canary's -8% force
exit) were built for the short-horizon teams and would sell an FE name first.

One list, read by every generic exit: symbols that pod_ledger attributes to a
pod in config.OWN_EXIT_PODS. If the list cannot be read it is EMPTY, so every
holding keeps the generic exits (fail toward selling, never toward holding).
"""
import logging

logger = logging.getLogger("exit_policy")


def own_exit_pods() -> tuple:
    try:
        import config
        return tuple(getattr(config, "OWN_EXIT_PODS", ()) or ())
    except Exception:
        return ()


def own_exit_symbols() -> set:
    pods = set(own_exit_pods())
    if not pods:
        return set()
    try:
        import pod_ledger
        return {s.upper() for s, p in pod_ledger.attribution_map().items() if p in pods}
    except Exception as e:
        logger.warning(f"  [exit_policy] attribution unavailable, generic exits apply to all: {e}")
        return set()
