"""
cairn-log :: Abbott FreeStyle Libre / LibreView CSV Vendor Adapter
==================================================================

Pure standard-library parser for LibreView glucose history CSV exports
(e.g., ``<Name>_glucose_<date>.csv``). Extracts:
  - Continuous passive CGM readings (``Record Type == 0``, 5-min or 15-min) ->
    ``BioSampleRow(metric="glucose_mg_dl", quality=0)``
  - Optional manual scans (``Record Type == 1``) ->
    ``BioSampleRow(metric="glucose_scan_mg_dl", quality=1)``
  - Optional blood-strip checks (``Record Type == 2``) ->
    ``BioSampleRow(metric="glucose_strip_mg_dl", quality=2)``

Automatically handles:
  - Both ``mg/dL`` and ``mmol/L`` LibreView exports (normalizing ``mmol/L`` via ``* 18.0182``)
  - Skipping empty ``Record Type == 6`` sync/event rows
  - Collapsing identical cross-serial overlaps (e.g., phone upgrades) into one canonical source
  - Exact 2-track dynamic-programming de-interleaving of duplicate local wall-clock hours
    (both autumn DST fall-back and westbound timezone crossings)
  - Optional travel ``timezone_windows`` so wall-clock ``Device Timestamp`` values convert
    to exact UTC aligned with GPX tracks and weather logs.

Strictly decoupled from ``sqlite3`` and ``pipeline/``.
"""

from __future__ import annotations

import csv
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Sequence

from cairn_log.core.telemetry_db import BioSampleRow, DeviceRecord, dt_to_utc_ms

MMOL_L_TO_MG_DL = 18.0182
DEFAULT_LIBREVIEW_SOURCE_ID = "libreview_cgm"

_TIMESTAMP_FORMATS: tuple[str, ...] = (
    "%m-%d-%Y %I:%M %p",
    "%m/%d/%Y %I:%M %p",
    "%m-%d-%Y %H:%M",
    "%m/%d/%Y %H:%M",
    "%d-%m-%Y %H:%M",
    "%d/%m/%Y %H:%M",
    "%d-%m-%Y %I:%M %p",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d %H:%M:%S",
)

_WINDOW_TIMESTAMP_FORMATS: tuple[str, ...] = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%dT%H:%M",
    "%Y-%m-%d",
)


@dataclass(frozen=True)
class LibreViewTzWindow:
    """Naive wall-clock travel window overriding ``home_tz`` during LibreView UTC conversion."""

    start_naive: datetime
    end_naive: datetime
    tz: tzinfo
    tz_name: str = ""
    snappable: bool = False
    source: str = "config"


@dataclass(frozen=True)
class LibreViewParseResult:
    """Normalized parse summary for a LibreView glucose history CSV export."""

    source_path: Path
    steps: tuple[()]
    samples: tuple[BioSampleRow, ...]
    sleep: tuple[()]
    devices: tuple[DeviceRecord, ...]
    historic_points: int
    scan_points: int
    strip_points: int
    skipped_event_rows: int
    skipped_invalid_rows: int
    deinterleaved_hours: int
    cross_device_duplicates_collapsed: int
    unit_detected: str
    min_ts_ms: int | None
    max_ts_ms: int | None


def make_libreview_device_record(source_id: str = DEFAULT_LIBREVIEW_SOURCE_ID) -> DeviceRecord:
    """Build a ``DeviceRecord`` describing the canonical FreeStyle Libre CGM source."""
    sid = source_id.strip() or DEFAULT_LIBREVIEW_SOURCE_ID
    return DeviceRecord(
        device_id=sid,
        display_name="FreeStyle Libre CGM (LibreView)",
        domain="biometrics",
        vendor="abbott",
        model="FreeStyle Libre",
    )


def parse_libreview_window_bound(raw: str, is_end: bool = False) -> datetime:
    """Parse a naive ``YYYY-MM-DD`` or ``YYYY-MM-DD HH:MM`` timezone-window bound."""
    s = raw.strip()
    for fmt in _WINDOW_TIMESTAMP_FORMATS:
        try:
            dt = datetime.strptime(s, fmt)
            if fmt == "%Y-%m-%d" and is_end:
                dt = dt.replace(hour=23, minute=59, second=59)
            return dt
        except ValueError:
            continue
    raise ValueError(
        f"Invalid LibreView timezone_windows bound {raw!r}; expected YYYY-MM-DD or YYYY-MM-DD HH:MM."
    )


def parse_libreview_timestamp(raw: str) -> datetime | None:
    """Parse a naive LibreView ``Device Timestamp`` string into a naive ``datetime``."""
    s = raw.strip()
    if not s:
        return None
    for fmt in _TIMESTAMP_FORMATS:
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def is_libreview_glucose_csv(path: Path) -> bool:
    """Return ``True`` if ``path`` looks like an Abbott LibreView glucose export CSV."""
    if not path.is_file() or path.suffix.lower() != ".csv":
        return False
    try:
        with path.open("r", encoding="utf-8-sig", errors="replace") as fh:
            head_lines = [fh.readline() for _ in range(4)]
    except OSError:
        return False

    joined = "\n".join(head_lines).lower()
    if "device timestamp" in joined and "record type" in joined and (
        "historic glucose" in joined or "scan glucose" in joined
    ):
        return True
    return False


def _find_glucose_column(fieldnames: Sequence[str], prefix: str) -> tuple[str | None, float]:
    """Locate a LibreView glucose column by prefix and return ``(col_name, scale_to_mg_dl)``."""
    pref_low = prefix.lower()
    for name in fieldnames:
        low = name.strip().lower()
        if low.startswith(pref_low):
            if "mmol" in low:
                return name, MMOL_L_TO_MG_DL
            return name, 1.0
    return None, 1.0


def _parse_glucose_float(raw: str | None, scale: float) -> float | None:
    """Parse and validate a glucose reading into finite positive ``mg/dL``."""
    if raw is None:
        return None
    s = raw.strip()
    if not s:
        return None
    try:
        val = float(s) * scale
    except ValueError:
        return None
    if not math.isfinite(val) or val <= 0.0 or val > 1000.0:
        return None
    return round(val, 2)


def _deinterleave_duplicate_hour(
    prev_val: float | None,
    pairs: Sequence[tuple[float, float]],
    next_val: float | None,
) -> tuple[list[float], list[float]]:
    """Untangle an interleaved duplicate local hour into smooth Track 0 (earlier) and Track 1 (later).

    Uses exact 2-state dynamic programming over both starting orientations to minimize
    total absolute step-to-step glucose delta across ``prev_val -> Track 0 -> Track 1 -> next_val``.
    """
    n = len(pairs)
    if n == 0:
        return [], []

    best_cost = float("inf")
    best_orient: list[int] | None = None

    for o0 in (0, 1):
        t0_first = pairs[0][0] if o0 == 0 else pairs[0][1]
        t1_first = pairs[0][1] if o0 == 0 else pairs[0][0]
        init_cost = abs(t0_first - prev_val) if prev_val is not None else 0.0
        dp: dict[int, tuple[float, list[int]]] = {o0: (init_cost, [o0])}

        for k in range(1, n):
            va, vb = pairs[k]
            pva, pvb = pairs[k - 1]
            new_dp: dict[int, tuple[float, list[int]]] = {}
            for ok in (0, 1):
                cur0 = va if ok == 0 else vb
                cur1 = vb if ok == 0 else va
                best_k_cost = float("inf")
                best_k_path: list[int] | None = None
                for op, (pc, pp) in dp.items():
                    prev0 = pva if op == 0 else pvb
                    prev1 = pvb if op == 0 else pva
                    c = pc + abs(cur0 - prev0) + abs(cur1 - prev1)
                    if c < best_k_cost:
                        best_k_cost = c
                        best_k_path = pp + [ok]
                if best_k_path is not None:
                    new_dp[ok] = (best_k_cost, best_k_path)
            dp = new_dp

        va_last, vb_last = pairs[-1]
        for ok, (pc, pp) in dp.items():
            t0_last = va_last if ok == 0 else vb_last
            t1_last = vb_last if ok == 0 else va_last
            total = pc + abs(t1_first - t0_last)
            if next_val is not None:
                total += abs(next_val - t1_last)
            if total < best_cost:
                best_cost = total
                best_orient = pp

    if best_orient is None:
        raise RuntimeError("DP de-interleaver failed to find a valid orientation path.")
    t0 = [pairs[k][0] if best_orient[k] == 0 else pairs[k][1] for k in range(n)]
    t1 = [pairs[k][1] if best_orient[k] == 0 else pairs[k][0] for k in range(n)]
    return t0, t1


def _resolve_active_tz(
    dt_naive: datetime,
    home_tz: tzinfo,
    windows: Sequence[LibreViewTzWindow],
) -> tuple[tzinfo, LibreViewTzWindow | None]:
    """Return the active ``(tzinfo, matching_window)`` for a naive local timestamp."""
    for w in windows:
        if w.start_naive <= dt_naive <= w.end_naive:
            return w.tz, w
    return home_tz, None


def _is_dst_fallback_hour(dt_naive: datetime, tz_obj: tzinfo) -> bool:
    """Return ``True`` if ``dt_naive`` falls in an ambiguous DST fall-back hour of ``tz_obj``."""
    off0 = dt_naive.replace(tzinfo=tz_obj, fold=0).utcoffset()
    off1 = dt_naive.replace(tzinfo=tz_obj, fold=1).utcoffset()
    return off0 is not None and off1 is not None and off0 != off1


def _assign_duplicate_run_tzs(
    run_dts: Sequence[datetime],
    home_tz: tzinfo,
    windows: Sequence[LibreViewTzWindow],
) -> tuple[tzinfo, int, tzinfo, int]:
    """Return ``(tz0, fold0, tz1, fold1)`` for Track 0 (earlier UTC) and Track 1 (later UTC)."""
    mid_dt = run_dts[len(run_dts) // 2]
    active_tz, win = _resolve_active_tz(mid_dt, home_tz, windows)

    # Case 1: Autumn DST fall-back in the active timezone
    if _is_dst_fallback_hour(mid_dt, active_tz):
        return active_tz, 0, active_tz, 1

    # Case 2: Westbound travel boundary matching a configured/inferred timezone window
    cand_win = win
    if cand_win is None:
        for w in windows:
            if (run_dts[0] - timedelta(hours=24)) <= w.start_naive <= (run_dts[-1] + timedelta(hours=2)):
                cand_win = w
                break
            if (run_dts[0] - timedelta(hours=2)) <= w.end_naive <= (run_dts[-1] + timedelta(hours=24)):
                cand_win = w
                break

    if cand_win is not None:
        home_off = mid_dt.replace(tzinfo=home_tz, fold=0).utcoffset()
        win_off = mid_dt.replace(tzinfo=cand_win.tz, fold=0).utcoffset()
        if home_off is not None and win_off is not None:
            if win_off < home_off:
                # Westbound entry (e.g., CST -6 -> MST -7): earlier track is home_tz, later is travel tz
                return home_tz, 0, cand_win.tz, 0
            if win_off > home_off:
                # Westbound exit (e.g., EST -5 -> CST -6): earlier track is travel tz, later is home_tz
                return cand_win.tz, 0, home_tz, 0
        if win_off is not None:
            earlier_tz = timezone(win_off + timedelta(hours=1))
            return earlier_tz, 0, cand_win.tz, 0

    # Case 3: Unconfigured westbound travel crossing -> shift Track 1 by -1h offset (+1h UTC)
    base_off = mid_dt.replace(tzinfo=active_tz, fold=0).utcoffset() or timedelta(0)
    west_tz = timezone(base_off - timedelta(hours=1))
    return active_tz, 0, west_tz, 0


def _snap_timeline_windows(
    windows: Sequence[LibreViewTzWindow],
    hist_by_block: dict[tuple[str, str], dict[datetime, list[float]]],
    home_tz: tzinfo,
) -> tuple[LibreViewTzWindow, ...]:
    """Refine coarse ``snappable=True`` Timeline windows to exact LibreView clock-flip minutes.

    Uses two physical signatures already present in the LibreView CSV:
      - Westbound clock fall-back -> contiguous duplicate wall-clock hour (snaps to run start/end)
      - Eastbound clock jump-forward -> single ~60-min (or ~120-min) forward gap matching ``|Δoffset|``
    Explicit (``snappable=False``) windows are returned verbatim.
    """
    if not windows or not any(w.snappable for w in windows):
        return tuple(windows)

    dup_runs: list[tuple[datetime, datetime]] = []
    fwd_gaps: list[tuple[datetime, datetime, float]] = []

    for dt_map in hist_by_block.values():
        ordered = sorted(dt_map.keys())
        n = len(ordered)
        i = 0
        while i < n:
            if len(dt_map[ordered[i]]) >= 2:
                j = i
                while j < n and len(dt_map[ordered[j]]) >= 2:
                    if j > i and (ordered[j] - ordered[j - 1]) > timedelta(minutes=25):
                        break
                    j += 1
                mid = ordered[(i + j - 1) // 2]
                if not _is_dst_fallback_hour(mid, home_tz):
                    dup_runs.append((ordered[i], ordered[j - 1]))
                i = j
            else:
                i += 1
        for d0, d1 in zip(ordered, ordered[1:]):
            gap_m = (d1 - d0).total_seconds() / 60.0
            if 45.0 <= gap_m <= 205.0:
                fwd_gaps.append((d0, d1, gap_m))

    snapped: list[LibreViewTzWindow] = []
    for w in windows:
        if not w.snappable:
            snapped.append(w)
            continue

        new_start = w.start_naive
        new_end = w.end_naive

        w_off_s = w.start_naive.replace(tzinfo=w.tz, fold=0).utcoffset() or timedelta(0)
        h_off_s = w.start_naive.replace(tzinfo=home_tz, fold=0).utcoffset() or timedelta(0)
        delta_s_min = (w_off_s - h_off_s).total_seconds() / 60.0

        # Entry snap: search [-4h, +2h] around Timeline's first travel anchor
        if delta_s_min < 0:
            cands = [
                (abs((r0 - w.start_naive).total_seconds()), r0)
                for r0, _r1 in dup_runs
                if (w.start_naive - timedelta(hours=4)) <= r0 <= (w.start_naive + timedelta(hours=2))
            ]
            if cands:
                cands.sort(key=lambda x: x[0])
                new_start = cands[0][1]
        elif delta_s_min > 0:
            cands = [
                (abs((d1 - w.start_naive).total_seconds()), d1)
                for _d0, d1, gm in fwd_gaps
                if (delta_s_min - 15.0) <= gm <= (delta_s_min + 25.0)
                and (w.start_naive - timedelta(hours=4)) <= d1 <= (w.start_naive + timedelta(hours=2))
            ]
            if cands:
                cands.sort(key=lambda x: x[0])
                new_start = cands[0][1]

        w_off_e = w.end_naive.replace(tzinfo=w.tz, fold=0).utcoffset() or timedelta(0)
        h_off_e = w.end_naive.replace(tzinfo=home_tz, fold=0).utcoffset() or timedelta(0)
        delta_e_min = (h_off_e - w_off_e).total_seconds() / 60.0

        # Exit snap: search [-2h, +4h] around Timeline's last travel anchor
        if delta_e_min > 0:
            cands = [
                (abs((d0 - w.end_naive).total_seconds()), d0)
                for d0, _d1, gm in fwd_gaps
                if (delta_e_min - 15.0) <= gm <= (delta_e_min + 25.0)
                and (w.end_naive - timedelta(hours=2)) <= d0 <= (w.end_naive + timedelta(hours=4))
            ]
            if cands:
                cands.sort(key=lambda x: x[0])
                new_end = cands[0][1]
        elif delta_e_min < 0:
            cands = [
                (abs((r1 - w.end_naive).total_seconds()), r1)
                for _r0, r1 in dup_runs
                if (w.end_naive - timedelta(hours=2)) <= r1 <= (w.end_naive + timedelta(hours=4))
            ]
            if cands:
                cands.sort(key=lambda x: x[0])
                new_end = cands[0][1]

        if new_end < new_start:
            new_start, new_end = w.start_naive, w.end_naive

        snapped.append(
            LibreViewTzWindow(
                start_naive=new_start,
                end_naive=new_end,
                tz=w.tz,
                tz_name=w.tz_name,
                snappable=w.snappable,
                source=w.source,
            )
        )

    return tuple(snapped)


def parse_libreview_csv(
    csv_path: Path,
    home_tz: tzinfo,
    timezone_windows: Sequence[LibreViewTzWindow] = (),
    include_scans: bool = True,
    source_id: str = DEFAULT_LIBREVIEW_SOURCE_ID,
) -> LibreViewParseResult:
    """Parse an Abbott LibreView glucose CSV into canonical UTC ``BioSampleRow`` objects."""
    if not csv_path.is_file():
        raise FileNotFoundError(f"LibreView CSV not found: {csv_path}")

    canonical_src = source_id.strip() or DEFAULT_LIBREVIEW_SOURCE_ID

    hist_by_block: dict[tuple[str, str], dict[datetime, list[float]]] = {}
    scan_rows_raw: list[tuple[datetime, float]] = []
    strip_rows_raw: list[tuple[datetime, float]] = []

    skipped_event_rows = 0
    skipped_invalid_rows = 0
    unit_detected = "mg/dL"

    with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        first_line = fh.readline()
        if not first_line:
            raise ValueError(f"Empty LibreView CSV: {csv_path}")
        if "device timestamp" in first_line.lower():
            fh.seek(0)

        reader = csv.DictReader(fh)
        fieldnames = reader.fieldnames or []
        hist_col, hist_scale = _find_glucose_column(fieldnames, "Historic Glucose")
        scan_col, scan_scale = _find_glucose_column(fieldnames, "Scan Glucose")
        strip_col, strip_scale = _find_glucose_column(fieldnames, "Strip Glucose")
        if hist_col is None and scan_col is None:
            raise ValueError(
                f"CSV {csv_path.name} does not contain LibreView 'Historic Glucose' or 'Scan Glucose' columns."
            )
        if hist_scale != 1.0 or scan_scale != 1.0:
            unit_detected = "mmol/L"

        for row in reader:
            rt_raw = (row.get("Record Type") or "").strip()
            if not rt_raw:
                skipped_invalid_rows += 1
                continue
            try:
                rt = int(rt_raw)
            except ValueError:
                skipped_invalid_rows += 1
                continue

            if rt == 6:
                skipped_event_rows += 1
                continue

            dt_naive = parse_libreview_timestamp(row.get("Device Timestamp") or "")
            if dt_naive is None:
                skipped_invalid_rows += 1
                continue

            dev = (row.get("Device") or "").strip() or "Libre"
            sn = (row.get("Serial Number") or "").strip() or "unknown"

            if rt == 0 and hist_col is not None:
                val = _parse_glucose_float(row.get(hist_col), hist_scale)
                if val is None:
                    skipped_invalid_rows += 1
                    continue
                hist_by_block.setdefault((dev, sn), {}).setdefault(dt_naive, []).append(val)
            elif rt == 1 and include_scans and scan_col is not None:
                val = _parse_glucose_float(row.get(scan_col), scan_scale)
                if val is None:
                    skipped_invalid_rows += 1
                    continue
                scan_rows_raw.append((dt_naive, val))
            elif rt == 2 and strip_col is not None:
                val = _parse_glucose_float(row.get(strip_col), strip_scale)
                if val is None:
                    skipped_invalid_rows += 1
                    continue
                strip_rows_raw.append((dt_naive, val))
            else:
                skipped_event_rows += 1

    effective_windows = _snap_timeline_windows(timezone_windows, hist_by_block, home_tz)

    dedup_samples: dict[tuple[str, int, str], BioSampleRow] = {}
    deinterleaved_hours = 0
    cross_device_dups = 0

    def _put_sample(metric: str, ts_ms: int, value: float, quality: int) -> None:
        """Insert or update a deduplicated ``BioSampleRow`` in ``dedup_samples``."""
        nonlocal cross_device_dups
        key = (metric, ts_ms, canonical_src)
        if key in dedup_samples:
            cross_device_dups += 1
        dedup_samples[key] = BioSampleRow(
            metric=metric,
            ts_ms=ts_ms,
            source=canonical_src,
            value=value,
            quality=quality,
        )

    for _block_key, dt_map in hist_by_block.items():
        ordered_dts = sorted(dt_map.keys())
        n_dts = len(ordered_dts)
        i = 0
        while i < n_dts:
            dt_cur = ordered_dts[i]
            vals = dt_map[dt_cur]
            if len(vals) == 1:
                tz_obj, _win = _resolve_active_tz(dt_cur, home_tz, effective_windows)
                ts_ms = dt_to_utc_ms(dt_cur.replace(tzinfo=tz_obj, fold=0))
                _put_sample("glucose_mg_dl", ts_ms, vals[0], 0)
                i += 1
                continue

            run_start = i
            j = i
            while j < n_dts and len(dt_map[ordered_dts[j]]) >= 2:
                if j > i and (ordered_dts[j] - ordered_dts[j - 1]) > timedelta(minutes=25):
                    break
                j += 1
            run_dts = ordered_dts[run_start:j]
            pairs = [(dt_map[d][0], dt_map[d][1]) for d in run_dts]

            prev_val: float | None = None
            if run_start > 0 and (run_dts[0] - ordered_dts[run_start - 1]) <= timedelta(minutes=60):
                prev_val = dt_map[ordered_dts[run_start - 1]][0]
            next_val: float | None = None
            if j < n_dts and (ordered_dts[j] - run_dts[-1]) <= timedelta(minutes=60):
                next_val = dt_map[ordered_dts[j]][0]

            t0_vals, t1_vals = _deinterleave_duplicate_hour(prev_val, pairs, next_val)
            tz0, fold0, tz1, fold1 = _assign_duplicate_run_tzs(run_dts, home_tz, effective_windows)
            deinterleaved_hours += 1

            for d_i, v0, v1 in zip(run_dts, t0_vals, t1_vals):
                ts0 = dt_to_utc_ms(d_i.replace(tzinfo=tz0, fold=fold0))
                ts1 = dt_to_utc_ms(d_i.replace(tzinfo=tz1, fold=fold1))
                _put_sample("glucose_mg_dl", ts0, v0, 0)
                _put_sample("glucose_mg_dl", ts1, v1, 0)

            i = j

    for dt_naive, val in scan_rows_raw:
        tz_obj, _win = _resolve_active_tz(dt_naive, home_tz, effective_windows)
        ts_ms = dt_to_utc_ms(dt_naive.replace(tzinfo=tz_obj, fold=0))
        _put_sample("glucose_scan_mg_dl", ts_ms, val, 1)

    for dt_naive, val in strip_rows_raw:
        tz_obj, _win = _resolve_active_tz(dt_naive, home_tz, effective_windows)
        ts_ms = dt_to_utc_ms(dt_naive.replace(tzinfo=tz_obj, fold=0))
        _put_sample("glucose_strip_mg_dl", ts_ms, val, 2)

    samples = tuple(sorted(dedup_samples.values(), key=lambda r: (r.ts_ms, r.metric, r.source)))
    historic_cnt = sum(1 for s in samples if s.metric == "glucose_mg_dl")
    scan_cnt = sum(1 for s in samples if s.metric == "glucose_scan_mg_dl")
    strip_cnt = sum(1 for s in samples if s.metric == "glucose_strip_mg_dl")

    min_ts = samples[0].ts_ms if samples else None
    max_ts = samples[-1].ts_ms if samples else None
    devices = (make_libreview_device_record(canonical_src),) if samples else ()

    return LibreViewParseResult(
        source_path=csv_path,
        steps=(),
        samples=samples,
        sleep=(),
        devices=devices,
        historic_points=historic_cnt,
        scan_points=scan_cnt,
        strip_points=strip_cnt,
        skipped_event_rows=skipped_event_rows,
        skipped_invalid_rows=skipped_invalid_rows,
        deinterleaved_hours=deinterleaved_hours,
        cross_device_duplicates_collapsed=cross_device_dups,
        unit_detected=unit_detected,
        min_ts_ms=min_ts,
        max_ts_ms=max_ts,
    )
