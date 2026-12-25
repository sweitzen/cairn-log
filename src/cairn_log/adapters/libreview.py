"""
cairn-log :: Abbott FreeStyle LibreView CGM CSV Adapter
=======================================================

Parses LibreView continuous glucose exports (``mg/dL`` and ``mmol/L``) with:
  - Automatic detection of US (``MM-DD-YYYY hh:mm AM/PM``) vs. international
    (``DD-MM-YYYY HH:MM`` / ISO) device timestamps.
  - Sequence- and cadence-proximity 2-track dynamic-programming de-interleaving
    of duplicate naive device hours during autumn DST fall-back and westbound
    timezone crossings.
  - Boundary snapping of coarse ``Timeline.json`` travel timezone windows to
    exact duplicate-hour runs (westbound) and forward timestamp gaps (eastbound).
  - Cross-device and intra-serial duplicate collapsing across phone app and
    standalone reader logs.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
import math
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
    """Intermediate LibreView row holding its naive device clock timestamp and sequence fold flag."""

    serial: str
    dt_naive: datetime
    metric: str
    value_mg_dl: float
    in_seq_fold: bool = False


@dataclass(frozen=True)
class _DeinterleavedSpan:
    """Resolved duplicate-hour naive span and its early/late physiological tracks for scan alignment."""

    start_naive: datetime
    end_naive: datetime
    early_tz: tzinfo
    late_tz: tzinfo
    early_pts: tuple[tuple[datetime, float], ...]
    late_pts: tuple[tuple[datetime, float], ...]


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
    dup_starts: list[datetime] = []
    idx = 0
    while idx < len(ordered) - 1:
        gap_min = (ordered[idx + 1].dt_naive - ordered[idx].dt_naive).total_seconds() / 60.0
        if gap_min <= 2.5:
            cluster_start = ordered[idx].dt_naive
            end_i = idx + 1
            while end_i + 1 < len(ordered):
                pair_span = (ordered[end_i + 1].dt_naive - ordered[end_i].dt_naive).total_seconds() / 60.0
                if pair_span <= 16.5 and (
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
            near_dups = [d for d in dup_starts if abs((d - win.start_naive).total_seconds()) <= 6 * 3600]
            if near_dups:
                new_start = min(near_dups, key=lambda d: abs((d - win.start_naive).total_seconds()))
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


def _solve_two_track_pairs(
    pairs: list[tuple[tuple[datetime, float], tuple[datetime, float]]],
    last_early_val: float | None,
    after_val: float | None,
) -> list[int]:
    """Choose state ``0`` (``(p0->early, p1->late)``) or ``1`` per pair minimizing physiological jump cost."""
    m_len = len(pairs)
    best_total = float("inf")
    best_path = [0] * m_len

    for init_st in (0, 1):
        dp_cost = [[float("inf"), float("inf")] for _ in range(m_len)]
        dp_prev = [[0, 0] for _ in range(m_len)]
        v0_0, v1_0 = pairs[0][0][1], pairs[0][1][1]
        first_early = v0_0 if init_st == 0 else v1_0
        first_late = v1_0 if init_st == 0 else v0_0
        dp_cost[0][init_st] = abs(first_early - last_early_val) if last_early_val is not None else 0.0

        for step in range(1, m_len):
            v0, v1 = pairs[step][0][1], pairs[step][1][1]
            p0, p1 = pairs[step - 1][0][1], pairs[step - 1][1][1]
            for cur_st in (0, 1):
                cur_e, cur_l = (v0, v1) if cur_st == 0 else (v1, v0)
                for prev_st in (0, 1):
                    if not math.isfinite(dp_cost[step - 1][prev_st]):
                        continue
                    prev_e, prev_l = (p0, p1) if prev_st == 0 else (p1, p0)
                    cand = dp_cost[step - 1][prev_st] + abs(cur_e - prev_e) + abs(cur_l - prev_l)
                    if cand < dp_cost[step][cur_st]:
                        dp_cost[step][cur_st] = cand
                        dp_prev[step][cur_st] = prev_st

        for end_st in (0, 1):
            base_c = dp_cost[-1][end_st]
            if not math.isfinite(base_c):
                continue
            end_early = pairs[-1][0][1] if end_st == 0 else pairs[-1][1][1]
            end_late = pairs[-1][1][1] if end_st == 0 else pairs[-1][0][1]
            total_c = base_c + abs(first_late - end_early)
            if after_val is not None:
                total_c += abs(after_val - end_late)
            if total_c < best_total:
                best_total = total_c
                path = [0] * m_len
                cur = end_st
                for step in range(m_len - 1, -1, -1):
                    path[step] = cur
                    cur = dp_prev[step][cur]
                best_path = path

    return best_path


def _deinterleave_serial_historic(
    rows: list[_RawCgmRow],
    home_tz: tzinfo,
    windows: list[TravelTzWindow],
) -> tuple[list[tuple[int, float]], int, int, list[_DeinterleavedSpan]]:
    """Resolve naive historic glucose rows for one sensor serial into ``(ts_ms, value)`` pairs."""
    if not rows:
        return [], 0, 0, []

    extra_dups = 0
    ordered = sorted(
        ((row.dt_naive, seq_idx, row.value_mg_dl, row.in_seq_fold) for seq_idx, row in enumerate(rows)),
        key=lambda item: (item[0], item[1]),
    )
    tokens: list[tuple[str, tuple[datetime, float, bool], tuple[datetime, float, bool] | None]] = []
    idx = 0
    n_ord = len(ordered)
    while idx < n_ord:
        cluster = [ordered[idx]]
        end_c = idx
        while end_c + 1 < n_ord and (ordered[end_c + 1][0] - cluster[0][0]).total_seconds() <= 150.0:
            end_c += 1
            cluster.append(ordered[end_c])
        idx = end_c + 1

        if len(cluster) > 2:
            deduped: list[tuple[datetime, int, float, bool]] = []
            seen_dv: set[tuple[datetime, float]] = set()
            remaining = len(cluster)
            for item in cluster:
                dv_key = (item[0], item[2])
                if dv_key in seen_dv and (len(deduped) + remaining) > 2:
                    extra_dups += 1
                else:
                    seen_dv.add(dv_key)
                    deduped.append(item)
                remaining -= 1
            if len(deduped) > 2:
                extra_dups += len(deduped) - 2
                deduped = [deduped[0], deduped[-1]]
            cluster = deduped

        if len(cluster) == 2:
            c0, c1 = cluster[0], cluster[1]
            tokens.append(("pair", (c0[0], c0[2], c0[3]), (c1[0], c1[2], c1[3])))
        else:
            c0 = cluster[0]
            tokens.append(("single", (c0[0], c0[2], c0[3]), None))

    resolved: list[tuple[int, float]] = []
    deinterleaved_runs = 0
    spans: list[_DeinterleavedSpan] = []
    last_early_val: float | None = None
    t_idx = 0

    while t_idx < len(tokens):
        kind, first_pt, second_pt = tokens[t_idx]
        if kind == "single" or second_pt is None:
            dt_cur, val_cur, in_fold_cur = first_pt
            tz_cur = _tz_for_naive(dt_cur, home_tz, windows)
            ts_ms = dt_to_utc_ms(dt_cur.replace(tzinfo=tz_cur, fold=1 if in_fold_cur else 0))
            resolved.append((ts_ms, val_cur))
            last_early_val = val_cur
            t_idx += 1
            continue

        run_end = t_idx
        while run_end + 1 < len(tokens) and tokens[run_end + 1][0] == "pair":
            prev_p2 = tokens[run_end][2]
            nxt_p1 = tokens[run_end + 1][1]
            if prev_p2 is not None and (nxt_p1[0] - prev_p2[0]).total_seconds() <= 1200.0:
                run_end += 1
            else:
                break

        run_slice = tokens[t_idx : run_end + 1]
        m_len = len(run_slice)
        dt_start = first_pt[0]
        last_p2 = run_slice[-1][2]
        dt_end = last_p2[0] if last_p2 is not None else dt_start

        probe_before = dt_start - timedelta(minutes=15)
        tz_before = _tz_for_naive(probe_before, home_tz, windows)
        tz_during = _tz_for_naive(dt_end, home_tz, windows)
        off_fold0 = dt_start.replace(tzinfo=tz_before, fold=0).utcoffset() or timedelta(0)
        off_fold1 = dt_start.replace(tzinfo=tz_before, fold=1).utcoffset() or timedelta(0)
        off_during = dt_start.replace(tzinfo=tz_during, fold=0).utcoffset() or timedelta(0)

        is_ambig_or_shift = (off_fold1 < off_fold0) or (off_during < off_fold0)
        exact_ts_collision = first_pt[0] == second_pt[0]
        if m_len < 2 and not is_ambig_or_shift and not exact_ts_collision:
            for _, p_a, p_b in run_slice:
                for pt_item in (p_a, p_b):
                    if pt_item is None:
                        continue
                    dc, vc, fc = pt_item
                    tz_c = _tz_for_naive(dc, home_tz, windows)
                    resolved.append((dt_to_utc_ms(dc.replace(tzinfo=tz_c, fold=1 if fc else 0)), vc))
                    last_early_val = vc
            t_idx = run_end + 1
            continue

        deinterleaved_runs += 1
        if off_fold1 < off_fold0:
            early_off, late_off = off_fold0, off_fold1
        elif off_during < off_fold0:
            early_off, late_off = off_fold0, off_during
        else:
            early_off = off_fold0
            late_off = off_fold0 - timedelta(hours=1)

        pairs = [((p1[0], p1[1]), (p2[0], p2[1])) for _, p1, p2 in run_slice if p2 is not None]
        after_val = tokens[run_end + 1][1][1] if (run_end + 1 < len(tokens)) else None
        chosen = _solve_two_track_pairs(pairs, last_early_val, after_val)

        early_tz = timezone(early_off)
        late_tz = timezone(late_off)
        e_track: list[tuple[datetime, float]] = []
        l_track: list[tuple[datetime, float]] = []
        for (pt0, pt1), st in zip(pairs, chosen):
            (ed, ev), (ld, lv) = (pt0, pt1) if st == 0 else (pt1, pt0)
            resolved.append((dt_to_utc_ms(ed.replace(tzinfo=early_tz)), ev))
            resolved.append((dt_to_utc_ms(ld.replace(tzinfo=late_tz)), lv))
            e_track.append((ed, ev))
            l_track.append((ld, lv))

        spans.append(
            _DeinterleavedSpan(
                start_naive=dt_start,
                end_naive=dt_end,
                early_tz=early_tz,
                late_tz=late_tz,
                early_pts=tuple(e_track),
                late_pts=tuple(l_track),
            )
        )
        if l_track:
            last_early_val = l_track[-1][1]
        t_idx = run_end + 1

    resolved.sort(key=lambda item: item[0])
    return resolved, deinterleaved_runs, extra_dups, spans


def _resolve_point_row_ts_ms(
    pr: _RawCgmRow,
    home_tz: tzinfo,
    windows: list[TravelTzWindow],
    spans: list[_DeinterleavedSpan],
) -> int:
    """Resolve a manual scan or strip reading timestamp across de-interleaved fold spans."""
    pad = timedelta(minutes=5)
    for sp in spans:
        if (sp.start_naive - pad) <= pr.dt_naive <= (sp.end_naive + pad):
            if pr.in_seq_fold:
                return dt_to_utc_ms(pr.dt_naive.replace(tzinfo=sp.late_tz))
            if sp.early_pts and sp.late_pts:
                near_e = min(sp.early_pts, key=lambda p: abs((p[0] - pr.dt_naive).total_seconds()))[1]
                near_l = min(sp.late_pts, key=lambda p: abs((p[0] - pr.dt_naive).total_seconds()))[1]
                tz_pick = sp.late_tz if abs(pr.value_mg_dl - near_l) < abs(pr.value_mg_dl - near_e) else sp.early_tz
                return dt_to_utc_ms(pr.dt_naive.replace(tzinfo=tz_pick))
    tz_cur = _tz_for_naive(pr.dt_naive, home_tz, windows)
    return dt_to_utc_ms(pr.dt_naive.replace(tzinfo=tz_cur, fold=1 if pr.in_seq_fold else 0))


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

    raw_by_serial: dict[str, list[tuple[str, _RawCgmRow]]] = {}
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
        if not math.isfinite(raw_v):
            continue
        val_mg_dl = round(raw_v * scale, 2)
        if not (20.0 <= val_mg_dl <= 600.0):
            continue

        serial = row[serial_col].strip() if (serial_col is not None and serial_col < len(row)) else "default"
        rec = _RawCgmRow(serial=serial, dt_naive=dt_naive, metric=metric, value_mg_dl=val_mg_dl)
        raw_by_serial.setdefault(serial, []).append((rec_type, rec))

    hist_by_serial: dict[str, list[_RawCgmRow]] = {}
    point_rows: list[_RawCgmRow] = []

    for serial, items in raw_by_serial.items():
        asc = sum(1 for i in range(len(items) - 1) if items[i + 1][1].dt_naive > items[i][1].dt_naive)
        desc = sum(1 for i in range(len(items) - 1) if items[i + 1][1].dt_naive < items[i][1].dt_naive)
        seq_items = list(reversed(items)) if desc > asc else items
        max_dt_seen: datetime | None = None
        for rec_type, rec in seq_items:
            if max_dt_seen is not None and rec.dt_naive < max_dt_seen:
                back_sec = (max_dt_seen - rec.dt_naive).total_seconds()
                if 60.0 <= back_sec <= 12600.0:
                    rec.in_seq_fold = True
            else:
                max_dt_seen = rec.dt_naive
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
    spans_by_serial: dict[str, list[_DeinterleavedSpan]] = {}

    for serial in sorted(hist_by_serial.keys()):
        resolved_pairs, n_runs, extra_d, spans = _deinterleave_serial_historic(
            hist_by_serial[serial], home_tz, eff_windows
        )
        total_deinterleaved += n_runs
        cross_dups += extra_d
        spans_by_serial[serial] = spans
        for ts_ms, val in resolved_pairs:
            key = (ts_ms, "glucose_mg_dl")
            if key in samples_by_key:
                cross_dups += 1
                continue
            samples_by_key[key] = BioSampleRow(ts_ms=ts_ms, source=source_id, metric="glucose_mg_dl", value=val)
            hist_count += 1

    all_spans = [sp for grp in spans_by_serial.values() for sp in grp]
    for pr in point_rows:
        cand_spans = spans_by_serial.get(pr.serial) or all_spans
        ts_ms = _resolve_point_row_ts_ms(pr, home_tz, eff_windows, cand_spans)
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
