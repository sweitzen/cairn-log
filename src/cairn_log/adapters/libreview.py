"""
cairn-log :: Abbott FreeStyle LibreView CGM CSV Adapter
=======================================================

Parses LibreView continuous glucose exports (``mg/dL`` and ``mmol/L``) with:
  - Automatic detection of US (``MM-DD-YYYY hh:mm AM/PM``) vs. international
    (``DD-MM-YYYY HH:MM`` / ISO) device timestamps.
  - Dynamic-programming 2-track de-interleaving of duplicate naive device hours
    during autumn DST fall-back and westbound timezone crossings.
  - Boundary snapping of coarse ``Timeline.json`` travel timezone windows to
    exact duplicate-hour runs (westbound) and forward timestamp gaps (eastbound).
  - Cross-device duplicate collapsing across phone app and standalone reader logs.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path

from cairn_log.domain.telemetry_models import BioSampleRow, DeviceRecord, dt_to_utc_ms
from cairn_log.domain.time_windows import TravelTzWindow

MMOL_L_TO_MG_DL = 18.0182

RECORD_TYPE_METRIC: dict[str, str] = {
    "0": "glucose_mg_dl",
    "1": "glucose_scan_mg_dl",
    "2": "glucose_strip_mg_dl",
}


@dataclass(frozen=True)
class LibreViewParseResult:
    """Normalized glucose samples and duplicate-hour overlap run counts from a LibreView CSV."""

    device: DeviceRecord
    samples: list[BioSampleRow]
    unit_detected: str
    historic_points: int
    scan_points: int
    strip_points: int
    skipped_event_rows: int
    deinterleaved_hours: int
    cross_device_duplicates_collapsed: int
    min_ts_ms: int | None
    max_ts_ms: int | None


@dataclass
class _RawCgmRow:
    """Intermediate LibreView row holding its naive device clock timestamp."""

    serial: str
    dt_naive: datetime
    metric: str
    value_mg_dl: float


def is_libreview_glucose_csv(path: Path) -> bool:
    """Return ``True`` if ``path`` starts with LibreView ``Glucose Data`` or ``Device Timestamp`` headers."""
    if not path.is_file() or path.suffix.lower() != ".csv":
        return False
    try:
        with path.open("r", encoding="utf-8-sig", errors="replace") as handle:
            head = "".join(handle.readline() for _ in range(4)).lower()
    except OSError:
        return False
    return ("device timestamp" in head) and ("record type" in head) and ("glucose" in head)


def _parse_libreview_naive_dt(raw: str) -> datetime | None:
    """Parse LibreView naive ``Device Timestamp`` strings across US and international locales."""
    text = raw.strip()
    if not text:
        return None
    for fmt in (
        "%m-%d-%Y %I:%M %p",
        "%m-%d-%Y %I:%M:%S %p",
        "%m/%d/%Y %I:%M %p",
        "%d-%m-%Y %H:%M",
        "%d-%m-%Y %H:%M:%S",
        "%d/%m/%Y %H:%M",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
    ):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _snap_timeline_windows(
    windows: list[TravelTzWindow],
    hist_rows: list[_RawCgmRow],
    home_tz: tzinfo,
) -> list[TravelTzWindow]:
    """Snap coarse ``Timeline.json`` travel windows to exact CSV duplicate runs and forward gaps."""
    if not windows or len(hist_rows) < 3:
        return list(windows)

    ordered = sorted(hist_rows, key=lambda r: r.dt_naive)
    # Detect duplicate-hour clusters (2+ timestamps within <= 2 min or identical naive minute)
    dup_starts: list[datetime] = []
    idx = 0
    while idx < len(ordered) - 1:
        gap_min = (ordered[idx + 1].dt_naive - ordered[idx].dt_naive).total_seconds() / 60.0
        if gap_min <= 2.5:
            cluster_start = ordered[idx].dt_naive
            end_i = idx + 1
            while end_i + 1 < len(ordered):
                # In interleaved 5-min CGM streams, pairs sit 0 min apart every 5 min
                pair_span = (ordered[end_i + 1].dt_naive - ordered[end_i].dt_naive).total_seconds() / 60.0
                if pair_span <= 6.0 and (
                    end_i + 2 < len(ordered)
                    and (ordered[end_i + 2].dt_naive - ordered[end_i + 1].dt_naive).total_seconds() / 60.0 <= 2.5
                ):
                    end_i += 2
                elif pair_span <= 2.5:
                    end_i += 1
                else:
                    break
            dup_starts.append(cluster_start)
            idx = end_i + 1
        else:
            idx += 1

    # Detect eastbound forward gaps (45..150 min jumps between consecutive readings)
    forward_gaps: list[datetime] = []
    for k in range(len(ordered) - 1):
        gap_min = (ordered[k + 1].dt_naive - ordered[k].dt_naive).total_seconds() / 60.0
        if 45.0 <= gap_min <= 150.0:
            forward_gaps.append(ordered[k].dt_naive)

    snapped: list[TravelTzWindow] = []
    for win in windows:
        if not win.snappable:
            snapped.append(win)
            continue
        home_off = (win.start_naive.replace(tzinfo=home_tz).utcoffset() or timedelta(0)).total_seconds()
        dest_off = (win.start_naive.replace(tzinfo=win.tz).utcoffset() or timedelta(0)).total_seconds()

        new_start = win.start_naive
        new_end = win.end_naive
        if dest_off < home_off:
            # Westbound crossing produces a duplicate naive hour; snap start to nearest dup cluster within ±6h
            near_dups = [d for d in dup_starts if abs((d - win.start_naive).total_seconds()) <= 6 * 3600]
            if near_dups:
                new_start = min(near_dups, key=lambda d: abs((d - win.start_naive).total_seconds()))
            # Return home eastbound produces a forward gap; snap end to gap pre-jump timestamp within ±6h
            near_gaps = [g for g in forward_gaps if abs((g - win.end_naive).total_seconds()) <= 6 * 3600]
            if near_gaps:
                new_end = min(near_gaps, key=lambda g: abs((g - win.end_naive).total_seconds()))
        elif dest_off > home_off:
            near_gaps = [g for g in forward_gaps if abs((g - win.start_naive).total_seconds()) <= 6 * 3600]
            if near_gaps:
                new_start = min(near_gaps, key=lambda g: abs((g - win.start_naive).total_seconds())) + timedelta(seconds=1)
            near_dups = [d for d in dup_starts if abs((d - win.end_naive).total_seconds()) <= 6 * 3600]
            if near_dups:
                new_end = min(near_dups, key=lambda d: abs((d - win.end_naive).total_seconds())) - timedelta(seconds=1)

        if new_end >= new_start:
            snapped.append(
                TravelTzWindow(
                    start_naive=new_start,
                    end_naive=new_end,
                    tz=win.tz,
                    tz_name=win.tz_name,
                    snappable=win.snappable,
                )
            )
        else:
            snapped.append(win)
    return snapped


def _tz_for_naive(dt_naive: datetime, home_tz: tzinfo, windows: list[TravelTzWindow]) -> tzinfo:
    """Return active ``tzinfo`` for ``dt_naive`` across travel windows or ``home_tz``."""
    for win in windows:
        if win.start_naive <= dt_naive <= win.end_naive:
            return win.tz
    return home_tz


def _deinterleave_serial_historic(
    rows: list[_RawCgmRow],
    home_tz: tzinfo,
    windows: list[TravelTzWindow],
) -> tuple[list[tuple[int, float]], int]:
    """Resolve naive historic glucose rows for one sensor serial into ``(ts_ms, value)`` pairs.

    Uses 2-state physiological continuity DP across any duplicate-hour overlap
    (autumn DST fall-back or westbound timezone shift) so interleaved old-offset
    and new-offset points separate cleanly onto their true UTC tracks.
    """
    if not rows:
        return [], 0

    by_time: dict[datetime, list[float]] = {}
    for r in rows:
        by_time.setdefault(r.dt_naive, []).append(r.value_mg_dl)
    sorted_times = sorted(by_time.keys())

    # Identify runs of naive timestamps carrying 2 interleaved readings
    n = len(sorted_times)
    idx = 0
    resolved: list[tuple[int, float]] = []
    deinterleaved_runs = 0
    last_early_val: float | None = None

    while idx < n:
        dt_cur = sorted_times[idx]
        vals = by_time[dt_cur]
        if len(vals) < 2:
            tz_cur = _tz_for_naive(dt_cur, home_tz, windows)
            ts_ms = dt_to_utc_ms(dt_cur.replace(tzinfo=tz_cur, fold=0))
            resolved.append((ts_ms, vals[0]))
            last_early_val = vals[0]
            idx += 1
            continue

        # Collect contiguous duplicate-timestamp run (consecutive duplicate pairs within <= 15m)
        run_end = idx
        while run_end + 1 < n:
            nxt_dt = sorted_times[run_end + 1]
            if (nxt_dt - sorted_times[run_end]).total_seconds() <= 900 and len(by_time[nxt_dt]) >= 2:
                run_end += 1
            else:
                break

        run_times = sorted_times[idx : run_end + 1]
        deinterleaved_runs += 1

        # Determine early UTC offset vs late UTC offset (+1 hour later in UTC)
        probe_before = dt_cur - timedelta(minutes=15)
        tz_before = _tz_for_naive(probe_before, home_tz, windows)
        tz_during = _tz_for_naive(run_times[-1], home_tz, windows)

        off_fold0 = dt_cur.replace(tzinfo=tz_before, fold=0).utcoffset() or timedelta(0)
        off_fold1 = dt_cur.replace(tzinfo=tz_before, fold=1).utcoffset() or timedelta(0)
        off_during = dt_cur.replace(tzinfo=tz_during, fold=0).utcoffset() or timedelta(0)

        if off_fold1 < off_fold0:
            early_off, late_off = off_fold0, off_fold1
        elif off_during < off_fold0:
            early_off, late_off = off_fold0, off_during
        else:
            early_off = off_fold0
            late_off = off_fold0 - timedelta(hours=1)

        # 2-state DP minimizing |delta_early| + |delta_late| across all pairs in run_times
        pairs = [(by_time[t][0], by_time[t][1]) for t in run_times]
        m_len = len(pairs)
        dp_cost = [[0.0, 0.0] for _ in range(m_len)]
        dp_prev = [[0, 0] for _ in range(m_len)]

        if last_early_val is not None:
            dp_cost[0][0] = abs(pairs[0][0] - last_early_val)
            dp_cost[0][1] = abs(pairs[0][1] - last_early_val)

        for step in range(1, m_len):
            v0, v1 = pairs[step]
            for cur_state in (0, 1):
                cur_early = v0 if cur_state == 0 else v1
                cur_late = v1 if cur_state == 0 else v0
                best_c = float("inf")
                best_p = 0
                for prev_state in (0, 1):
                    p0, p1 = pairs[step - 1]
                    prev_early = p0 if prev_state == 0 else p1
                    prev_late = p1 if prev_state == 0 else p0
                    c = dp_cost[step - 1][prev_state] + abs(cur_early - prev_early) + abs(cur_late - prev_late)
                    if c < best_c:
                        best_c = c
                        best_p = prev_state
                dp_cost[step][cur_state] = best_c
                dp_prev[step][cur_state] = best_p

        # Boundary continuity between end of early track -> start of late track (and post-run reading)
        after_val = by_time[sorted_times[run_end + 1]][0] if (run_end + 1 < n) else None
        total_0 = dp_cost[-1][0]
        total_1 = dp_cost[-1][1]
        if after_val is not None:
            end_late_0 = pairs[-1][1]
            end_late_1 = pairs[-1][0]
            total_0 += abs(after_val - end_late_0)
            total_1 += abs(after_val - end_late_1)

        state = 0 if total_0 <= total_1 else 1
        chosen = [0] * m_len
        for step in range(m_len - 1, -1, -1):
            chosen[step] = state
            state = dp_prev[step][state]

        early_tz = timezone(early_off)
        late_tz = timezone(late_off)
        last_late_v = pairs[-1][1] if chosen[-1] == 0 else pairs[-1][0]
        for t_dt, (v0, v1), st in zip(run_times, pairs, chosen):
            e_val = v0 if st == 0 else v1
            l_val = v1 if st == 0 else v0
            resolved.append((dt_to_utc_ms(t_dt.replace(tzinfo=early_tz)), e_val))
            resolved.append((dt_to_utc_ms(t_dt.replace(tzinfo=late_tz)), l_val))
        last_early_val = last_late_v
        idx = run_end + 1

    return resolved, deinterleaved_runs


def parse_libreview_csv(
    path: Path,
    *,
    source_id: str = "libreview_cgm",
    home_tz: tzinfo = timezone.utc,
    timezone_windows: list[TravelTzWindow] | None = None,
) -> LibreViewParseResult:
    """Parse an Abbott FreeStyle LibreView glucose CSV into UTC ``BioSampleRow`` items."""
    with path.open("r", encoding="utf-8-sig", errors="replace", newline="") as handle:
        all_lines = list(csv.reader(handle))

    header_idx: int | None = None
    for idx, row in enumerate(all_lines[:8]):
        joined = ",".join(c.strip().lower() for c in row)
        if "device timestamp" in joined and "record type" in joined:
            header_idx = idx
            break
    if header_idx is None:
        raise ValueError(f"Could not find LibreView 'Device Timestamp' header row in {path}.")

    headers = [col.strip().lower() for col in all_lines[header_idx]]

    def _find_col(*needles: str) -> int | None:
        """Find first column index matching all lowercase substring ``needles``."""
        for col_i, col_h in enumerate(headers):
            if all(n in col_h for n in needles):
                return col_i
        return None

    serial_col = _find_col("serial")
    ts_col = _find_col("device timestamp")
    type_col = _find_col("record type")
    hist_col = _find_col("historic glucose")
    scan_col = _find_col("scan glucose")
    strip_col = _find_col("strip glucose")
    if ts_col is None or type_col is None:
        raise ValueError(f"Missing required LibreView columns in {path}.")

    is_mmol = any("mmol/l" in h for h in headers if "glucose" in h)
    unit_detected = "mmol/L" if is_mmol else "mg/dL"
    scale = MMOL_L_TO_MG_DL if is_mmol else 1.0

    hist_by_serial: dict[str, list[_RawCgmRow]] = {}
    point_rows: list[_RawCgmRow] = []
    skipped_events = 0

    for row in all_lines[header_idx + 1 :]:
        if len(row) <= max(ts_col, type_col):
            continue
        rec_type = row[type_col].strip()
        metric = RECORD_TYPE_METRIC.get(rec_type)
        if metric is None:
            if row[ts_col].strip():
                skipped_events += 1
            continue
        dt_naive = _parse_libreview_naive_dt(row[ts_col])
        if dt_naive is None:
            continue

        val_col = hist_col if rec_type == "0" else (scan_col if rec_type == "1" else strip_col)
        if val_col is None or val_col >= len(row) or not row[val_col].strip():
            continue
        try:
            raw_v = float(row[val_col].strip())
        except ValueError:
            continue
        val_mg_dl = round(raw_v * scale, 2)
        if not (20.0 <= val_mg_dl <= 600.0):
            continue

        serial = row[serial_col].strip() if (serial_col is not None and serial_col < len(row)) else "default"
        rec = _RawCgmRow(serial=serial, dt_naive=dt_naive, metric=metric, value_mg_dl=val_mg_dl)
        if rec_type == "0":
            hist_by_serial.setdefault(serial, []).append(rec)
        else:
            point_rows.append(rec)

    all_hist = [r for grp in hist_by_serial.values() for r in grp]
    eff_windows = _snap_timeline_windows(list(timezone_windows or []), all_hist, home_tz)

    samples_by_key: dict[tuple[int, str], BioSampleRow] = {}
    cross_dups = 0
    total_deinterleaved = 0
    hist_count = 0
    scan_count = 0
    strip_count = 0

    for serial in sorted(hist_by_serial.keys()):
        resolved_pairs, n_runs = _deinterleave_serial_historic(hist_by_serial[serial], home_tz, eff_windows)
        total_deinterleaved += n_runs
        for ts_ms, val in resolved_pairs:
            key = (ts_ms, "glucose_mg_dl")
            if key in samples_by_key:
                cross_dups += 1
                continue
            samples_by_key[key] = BioSampleRow(ts_ms=ts_ms, source=source_id, metric="glucose_mg_dl", value=val)
            hist_count += 1

    for pr in point_rows:
        tz_cur = _tz_for_naive(pr.dt_naive, home_tz, eff_windows)
        ts_ms = dt_to_utc_ms(pr.dt_naive.replace(tzinfo=tz_cur, fold=0))
        key = (ts_ms, pr.metric)
        if key in samples_by_key:
            cross_dups += 1
            continue
        samples_by_key[key] = BioSampleRow(ts_ms=ts_ms, source=source_id, metric=pr.metric, value=pr.value_mg_dl)
        if pr.metric == "glucose_scan_mg_dl":
            scan_count += 1
        else:
            strip_count += 1

    ordered_samples = sorted(samples_by_key.values(), key=lambda s: (s.ts_ms, s.metric))
    min_ms = ordered_samples[0].ts_ms if ordered_samples else None
    max_ms = ordered_samples[-1].ts_ms if ordered_samples else None
    device = DeviceRecord(
        device_id=source_id,
        label="FreeStyle Libre CGM",
        domain="biometrics",
        vendor="abbott",
        model="freestyle_libre",
    )
    return LibreViewParseResult(
        device=device,
        samples=ordered_samples,
        unit_detected=unit_detected,
        historic_points=hist_count,
        scan_points=scan_count,
        strip_points=strip_count,
        skipped_event_rows=skipped_events,
        deinterleaved_hours=total_deinterleaved,
        cross_device_duplicates_collapsed=cross_dups,
        min_ts_ms=min_ms,
        max_ts_ms=max_ms,
    )
