"""
cairn-log :: Multi-Source Biometrics Priority & Interval Resolution
===================================================================

Pure domain algorithms resolving overlapping multi-source step intervals,
scalar biometrics observations, sleep stages, and workout sessions by
configured source priority with exact pro-rata step conservation.
"""

from __future__ import annotations

import bisect
from typing import Sequence

from cairn_log.domain.telemetry_models import (
    BioActivityRow,
    BioSampleRow,
    BioSleepRow,
    BioStepRow,
)


def source_priority_rank(source: str, priority: Sequence[str]) -> int:
    """Return integer priority rank for ``source`` (smaller index is preferred)."""
    p_list = list(priority)
    if source in p_list:
        return p_list.index(source)
    low = source.lower()
    for idx, tok in enumerate(p_list):
        if tok.lower() in low:
            return idx
    return len(p_list) + 1


def resolve_steps_by_priority(
    steps: Sequence[BioStepRow],
    priority: Sequence[str],
) -> list[BioStepRow]:
    """Resolve overlapping step intervals by awarding each elementary span to the top-ranked source."""
    valid = [s for s in steps if s.end_ms > s.start_ms and s.steps > 0]
    if not valid:
        return []
    cuts = sorted({pt for s in valid for pt in (s.start_ms, s.end_ms)})
    if len(cuts) < 2:
        return []

    ordered = sorted(valid, key=lambda s: (s.start_ms, source_priority_rank(s.source, priority)))
    out: list[BioStepRow] = []
    active: list[BioStepRow] = []
    ptr = 0
    carry_by_src: dict[str, float] = {}

    for i in range(len(cuts) - 1):
        c0, c1 = cuts[i], cuts[i + 1]
        if c1 <= c0:
            continue
        while ptr < len(ordered) and ordered[ptr].start_ms <= c0:
            if ordered[ptr].end_ms > c0:
                active.append(ordered[ptr])
            ptr += 1
        active = [a for a in active if a.end_ms > c0]
        if not active:
            continue

        winner = min(active, key=lambda a: (source_priority_rank(a.source, priority), a.end_ms - a.start_ms))
        frac = (c1 - c0) / float(winner.end_ms - winner.start_ms)
        exact = winner.steps * frac + carry_by_src.get(winner.source, 0.0)
        whole = int(round(exact))
        carry_by_src[winner.source] = exact - whole
        if whole <= 0:
            continue
        if out and out[-1].source == winner.source and out[-1].end_ms == c0:
            prev = out[-1]
            out[-1] = BioStepRow(prev.start_ms, c1, prev.source, prev.steps + whole)
        else:
            out.append(BioStepRow(c0, c1, winner.source, whole))
    return out


def resample_steps_to_bins(
    resolved_steps: Sequence[BioStepRow],
    bins_ms: Sequence[tuple[int, int]],
) -> list[float]:
    """Pro-rate non-overlapping ``resolved_steps`` across arbitrary ``(b0_ms, b1_ms)`` bins."""
    if not resolved_steps or not bins_ms:
        return [0.0] * len(bins_ms)
    ends = [s.end_ms for s in resolved_steps]
    totals: list[float] = []
    for b0, b1 in bins_ms:
        if b1 <= b0:
            totals.append(0.0)
            continue
        idx = bisect.bisect_right(ends, b0)
        acc = 0.0
        while idx < len(resolved_steps) and resolved_steps[idx].start_ms < b1:
            st = resolved_steps[idx]
            ov = min(b1, st.end_ms) - max(b0, st.start_ms)
            if ov > 0:
                acc += st.steps * (ov / float(st.end_ms - st.start_ms))
            idx += 1
        totals.append(acc)
    return totals


def resolve_samples_by_priority(
    samples: Sequence[BioSampleRow],
    priority: Sequence[str],
) -> list[BioSampleRow]:
    """Deduplicate identical ``(metric, ts_ms // 1000)`` observations by ``source_priority``."""
    chosen: dict[tuple[str, int], BioSampleRow] = {}
    for sm in samples:
        key = (sm.metric, sm.ts_ms // 1000)
        prev = chosen.get(key)
        if prev is None or source_priority_rank(sm.source, priority) < source_priority_rank(prev.source, priority):
            chosen[key] = sm
    return sorted(chosen.values(), key=lambda s: (s.ts_ms, s.metric))


def resolve_sleep_by_priority(
    sleep_rows: Sequence[BioSleepRow],
    priority: Sequence[str],
) -> list[BioSleepRow]:
    """Resolve overlapping multi-source sleep intervals by awarding each span to the top-ranked source."""
    valid = [
        s for s in sleep_rows
        if s.end_ms > s.start_ms and s.stage and s.stage.strip().lower() not in ("awake", "unmeasurable")
    ]
    if not valid:
        return []
    cuts = sorted({pt for s in valid for pt in (s.start_ms, s.end_ms)})
    ordered = sorted(valid, key=lambda s: (s.start_ms, source_priority_rank(s.source, priority)))
    out: list[BioSleepRow] = []
    active: list[BioSleepRow] = []
    ptr = 0
    for i in range(len(cuts) - 1):
        c0, c1 = cuts[i], cuts[i + 1]
        if c1 <= c0:
            continue
        while ptr < len(ordered) and ordered[ptr].start_ms <= c0:
            if ordered[ptr].end_ms > c0:
                active.append(ordered[ptr])
            ptr += 1
        active = [a for a in active if a.end_ms > c0]
        if not active:
            continue
        winner = min(active, key=lambda a: (source_priority_rank(a.source, priority), a.end_ms - a.start_ms))
        if out and out[-1].source == winner.source and out[-1].stage == winner.stage and out[-1].end_ms == c0:
            out[-1] = BioSleepRow(out[-1].start_ms, c1, out[-1].source, out[-1].stage)
        else:
            out.append(BioSleepRow(c0, c1, winner.source, winner.stage))
    return out


def resolve_activities_by_priority(
    activities: Sequence[BioActivityRow],
    priority: Sequence[str],
) -> list[BioActivityRow]:
    """Deduplicate overlapping cross-source workout/hike sessions in ``source_priority`` order."""
    valid = [a for a in activities if a.end_ms >= a.start_ms]
    ordered = sorted(
        valid,
        key=lambda a: (source_priority_rank(a.source, priority), -(a.end_ms - a.start_ms), a.start_ms, a.activity_id),
    )
    kept: list[BioActivityRow] = []
    for cand in ordered:
        c_dur = max(1, cand.end_ms - cand.start_ms)
        duplicate = False
        for k in kept:
            if k.source == cand.source:
                continue
            ov = min(cand.end_ms, k.end_ms) - max(cand.start_ms, k.start_ms)
            if ov > 0 and ov >= min(60_000.0, 0.25 * min(c_dur, max(1, k.end_ms - k.start_ms))):
                duplicate = True
                break
        if not duplicate:
            kept.append(cand)
    return sorted(kept, key=lambda a: (a.start_ms, a.end_ms, a.activity_id))


__all__ = [
    "resample_steps_to_bins",
    "resolve_activities_by_priority",
    "resolve_samples_by_priority",
    "resolve_sleep_by_priority",
    "resolve_steps_by_priority",
    "source_priority_rank",
]
