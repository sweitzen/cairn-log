"""
cairn-log :: Pure Trip Day & Date Selector Resolution (`day_selectors.py`)
==========================================================================

Resolves CLI ``--day`` and ``--all`` switches alongside ``cfg.trip.default_days``
against discovered ISO date strings or day-plan dictionaries without importing
media, Pillow, or plotting dependencies.
"""

from __future__ import annotations

from typing import Any, Sequence

from cairn_log.config import CairnConfig


def resolve_active_selectors(
    day_args: Sequence[str] | None,
    run_all: bool,
    cfg: CairnConfig,
) -> list[str] | None:
    """Resolve CLI ``--day`` / ``--all`` and ``cfg.trip.default_days`` into active selector tokens (or ``None`` for all)."""
    clean_args = [str(s).strip() for s in (day_args or ()) if str(s).strip()]
    if clean_args and run_all:
        raise ValueError("Cannot combine --day with --all.")
    if clean_args:
        return clean_args
    if run_all or not cfg.trip.default_days:
        return None
    return [str(s).strip() for s in cfg.trip.default_days if str(s).strip()]


def match_day_token(
    raw_sel: str,
    by_date: dict[str, Any],
    by_num: dict[str, Any],
    avail_label: str,
) -> Any:
    """Match a selector token (``'2026-08-10'``, ``'Day02'``, or ``'2'``) against ``by_date`` and ``by_num``."""
    s = raw_sel.strip()
    num_key = s.lower().removeprefix("day").lstrip("0") or "0"
    hit = by_date.get(s) if s in by_date else by_num.get(num_key)
    if hit is None:
        raise ValueError(f"Unknown day selector '{raw_sel}'. Available days: {avail_label}")
    return hit


def select_date_strings(
    all_dates: Sequence[str],
    day_args: Sequence[str] | None,
    run_all: bool,
    cfg: CairnConfig,
) -> list[str]:
    """Resolve ``--day`` / ``--all`` / ``trip.default_days`` selectors against sorted ``all_dates``."""
    selectors = resolve_active_selectors(day_args, run_all, cfg)
    if not selectors:
        return list(all_dates)

    by_date = {d: d for d in all_dates}
    by_num = {str(idx): d for idx, d in enumerate(all_dates, start=1)}
    avail_lbl = ", ".join(f"{i} ({d})" for i, d in enumerate(all_dates, start=1))

    selected: list[str] = []
    seen: set[str] = set()
    for raw_sel in selectors:
        matched = match_day_token(raw_sel, by_date, by_num, avail_lbl)
        if matched not in seen:
            selected.append(matched)
            seen.add(matched)
    return selected


def select_target_days(
    day_plans: Sequence[dict[str, Any]],
    day_args: Sequence[str] | None,
    run_all: bool,
    cfg: CairnConfig,
) -> list[dict[str, Any]]:
    """Filter ``day_plans`` by ``--day`` / ``--all`` / ``trip.default_days`` (defaulting to all days)."""
    selectors = resolve_active_selectors(day_args, run_all, cfg)
    if not selectors:
        return list(day_plans)

    by_date = {str(dp["date_str"]): dp for dp in day_plans}
    by_num = {str(dp["day_num"]): dp for dp in day_plans}
    avail_lbl = ", ".join(f"{d['day_num']} ({d['date_str']})" for d in day_plans)

    selected: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw_sel in selectors:
        dp = match_day_token(raw_sel, by_date, by_num, avail_lbl)
        d_key = str(dp["date_str"])
        if d_key not in seen:
            selected.append(dp)
            seen.add(d_key)
    return selected


__all__ = [
    "match_day_token",
    "resolve_active_selectors",
    "select_date_strings",
    "select_target_days",
]
