"""
cairn-log :: Govee Thermo-Hygrometer Vendor Adapter
===================================================

Parses raw Govee ``.zip`` exports (multi-chunk CSVs with UTF-8 BOMs and
``\xa0`` non-breaking space headers), legacy single-sensor CSVs, and tall
multi-device UTC ``weather_samples.csv`` archive slices into canonical
``WeatherRow`` records (UTC epoch milliseconds).

Strictly decoupled from SQLite and ``pipeline/`` modules.
"""

from __future__ import annotations

import csv
import io
import math
import re
import zipfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path

from cairn_log.core.telemetry_db import WeatherRow, dt_to_utc_ms

_EXPORT_STAMP_RE = re.compile(r"(?:_export)?_\d{8,14}$", re.IGNORECASE)
_SAFE_SLUG_RE = re.compile(r"[^a-z0-9_]+")
_EXPLICIT_TZ_RE = re.compile(r"(?:Z|[+-]\d{2}:?\d{2})$", re.IGNORECASE)


@dataclass(frozen=True)
class GoveeParseResult:
    """Normalized parse summary for a Govee CSV or ZIP source file."""

    source_path: Path
    chunks_parsed: int
    raw_rows: int
    skipped_rows: int
    rows: tuple[WeatherRow, ...]
    device_ids: tuple[str, ...]
    min_ts_ms: int | None
    max_ts_ms: int | None


def infer_device_id_from_filename(path: Path) -> str:
    """Derive a clean lowercase ``device_id`` from a Govee ``.zip`` or ``.csv`` filename."""
    stem = path.stem.strip()
    low = stem.lower()
    if low.startswith("thermo_hygro_"):
        low = low[len("thermo_hygro_"):]
    low = _EXPORT_STAMP_RE.sub("", low)
    low = _SAFE_SLUG_RE.sub("_", low).strip("_")
    return low or "sensor"


def identify_govee_columns(header: list[str]) -> tuple[int, int | None, int, int]:
    """Locate ``(ts_idx, device_idx, temp_f_idx, rh_idx)`` for Govee or tall slice headers."""
    ts_idx: int | None = None
    dev_idx: int | None = None
    temp_idx: int | None = None
    rh_idx: int | None = None

    for idx, col in enumerate(header):
        norm = col.replace("﻿", "").replace(" ", " ").strip().lower()
        if ts_idx is None and ("timestamp" in norm or norm in ("ts_utc", "time", "date", "datetime")):
            ts_idx = idx
        elif dev_idx is None and norm in ("device", "device_id", "sensor", "sensor_id"):
            dev_idx = idx
        elif temp_idx is None and ("temp" in norm):
            temp_idx = idx
        elif rh_idx is None and ("humid" in norm or norm in ("rh", "rh%", "rh_pct")):
            rh_idx = idx

    if ts_idx is None or temp_idx is None or rh_idx is None:
        if len(header) >= 3 and dev_idx is None:
            return 0, None, 1, 2
        raise ValueError(f"Unrecognized thermo-hygrometer CSV header: {header!r}")
    return ts_idx, dev_idx, temp_idx, rh_idx


def _parse_naive_fast(ts_str: str) -> datetime | None:
    """Fast-path parser for ``YYYY-MM-DD HH:MM:SS`` (and ISO variants) into a naive ``datetime``."""
    s = ts_str.strip()
    if len(s) >= 19 and s[4] == "-" and s[7] == "-" and s[10] in (" ", "T"):
        try:
            return datetime(
                int(s[0:4]),
                int(s[5:7]),
                int(s[8:10]),
                int(s[11:13]),
                int(s[14:16]),
                int(s[17:19]),
            )
        except ValueError:
            return None
    try:
        return datetime.fromisoformat(s).replace(tzinfo=None)
    except ValueError:
        return None


def parse_timestamp_to_utc_ms(
    raw_ts: str,
    export_tz: tzinfo,
    prev_naive: datetime | None = None,
    in_fold: bool = False,
) -> tuple[int | None, datetime | None, bool]:
    """Parse a raw timestamp string into ``(ts_ms_utc, naive_dt, in_fold)``.

    Explicit UTC/offset timestamps (``...Z`` or ``+HH:MM``) convert directly to
    UTC epoch milliseconds without consulting ``export_tz``. Naive local
    timestamps are localized with ``export_tz`` and track DST fall-back
    ``fold=1`` whenever monotonic logs cross a repeated local clock hour.
    """
    s = raw_ts.strip()
    if not s:
        return None, prev_naive, in_fold

    if _EXPLICIT_TZ_RE.search(s):
        try:
            dt_aware = datetime.fromisoformat(s.replace("Z", "+00:00").replace("z", "+00:00"))
            return dt_to_utc_ms(dt_aware), prev_naive, False
        except ValueError:
            return None, prev_naive, in_fold

    dt_naive = _parse_naive_fast(s)
    if dt_naive is None:
        return None, prev_naive, in_fold

    next_fold = in_fold
    if prev_naive is not None:
        delta_sec = (dt_naive - prev_naive).total_seconds()
        if -3900.0 <= delta_sec < 0.0:
            next_fold = True
        elif in_fold and delta_sec >= 0.0:
            t0 = dt_naive.replace(tzinfo=export_tz, fold=0).utcoffset()
            t1 = dt_naive.replace(tzinfo=export_tz, fold=1).utcoffset()
            if t0 == t1:
                next_fold = False
        elif delta_sec > 7200.0:
            next_fold = False

    dt_local = dt_naive.replace(tzinfo=export_tz, fold=1 if next_fold else 0)
    return dt_to_utc_ms(dt_local), dt_naive, next_fold


def _parse_csv_reader(
    reader: csv.reader,
    default_device_id: str | None,
    export_tz: tzinfo,
    by_key: dict[tuple[int, str], WeatherRow],
    start_ms: int | None = None,
    end_ms: int | None = None,
) -> tuple[int, int]:
    """Consume rows from ``reader`` into ``by_key``, returning ``(raw_rows, skipped_rows)``."""
    header = next(reader, None)
    if not header:
        return 0, 0

    ts_idx, dev_idx, temp_idx, rh_idx = identify_govee_columns(header)
    need_len = max(i for i in (ts_idx, dev_idx, temp_idx, rh_idx) if i is not None) + 1

    min_date_str: str | None = None
    max_date_str: str | None = None
    if start_ms is not None:
        min_date_str = (
            datetime.fromtimestamp(start_ms / 1000.0, tz=timezone.utc) - timedelta(days=2)
        ).strftime("%Y-%m-%d")
    if end_ms is not None:
        max_date_str = (
            datetime.fromtimestamp(end_ms / 1000.0, tz=timezone.utc) + timedelta(days=2)
        ).strftime("%Y-%m-%d")

    raw_rows = 0
    skipped_rows = 0
    prev_naive_by_dev: dict[str, datetime | None] = {}
    fold_by_dev: dict[str, bool] = {}

    for row in reader:
        if len(row) < need_len:
            skipped_rows += 1
            continue
        raw_ts = row[ts_idx].strip()
        if len(raw_ts) < 10:
            skipped_rows += 1
            continue

        day_prefix = raw_ts[:10]
        if min_date_str is not None and day_prefix < min_date_str:
            continue
        if max_date_str is not None and day_prefix > max_date_str:
            continue

        if dev_idx is not None:
            dev_id = row[dev_idx].strip().lower()
            if not dev_id:
                skipped_rows += 1
                continue
        else:
            dev_id = (default_device_id or "sensor").strip().lower()

        raw_rows += 1
        ts_ms, next_naive, next_fold = parse_timestamp_to_utc_ms(
            raw_ts,
            export_tz=export_tz,
            prev_naive=prev_naive_by_dev.get(dev_id),
            in_fold=fold_by_dev.get(dev_id, False),
        )
        prev_naive_by_dev[dev_id] = next_naive
        fold_by_dev[dev_id] = next_fold

        if ts_ms is None:
            skipped_rows += 1
            continue
        if start_ms is not None and ts_ms < start_ms:
            continue
        if end_ms is not None and ts_ms > end_ms:
            continue

        try:
            temp_f = float(row[temp_idx])
            rh_pct = float(row[rh_idx])
        except ValueError:
            skipped_rows += 1
            continue

        if not (math.isfinite(temp_f) and math.isfinite(rh_pct)):
            skipped_rows += 1
            continue
        if not (-150.0 <= temp_f <= 250.0) or not (0.0 <= rh_pct <= 100.0):
            skipped_rows += 1
            continue

        by_key[(ts_ms, dev_id)] = WeatherRow(
            ts_ms=ts_ms,
            device_id=dev_id,
            temp_f=temp_f,
            rh_pct=rh_pct,
        )

    return raw_rows, skipped_rows


def _finalize_parse_result(
    source_path: Path,
    chunks_parsed: int,
    raw_rows: int,
    skipped_rows: int,
    by_key: dict[tuple[int, str], WeatherRow],
) -> GoveeParseResult:
    """Sort deduplicated rows and wrap them in a ``GoveeParseResult``."""
    sorted_keys = sorted(by_key.keys())
    rows = tuple(by_key[k] for k in sorted_keys)
    dev_ids = tuple(sorted({r.device_id for r in rows}))
    return GoveeParseResult(
        source_path=source_path,
        chunks_parsed=chunks_parsed,
        raw_rows=raw_rows,
        skipped_rows=skipped_rows,
        rows=rows,
        device_ids=dev_ids,
        min_ts_ms=rows[0].ts_ms if rows else None,
        max_ts_ms=rows[-1].ts_ms if rows else None,
    )


def parse_govee_csv_file(
    csv_path: Path,
    device_id: str | None,
    export_tz: tzinfo,
    start_ms: int | None = None,
    end_ms: int | None = None,
) -> GoveeParseResult:
    """Parse a standalone single-sensor Govee CSV or tall multi-device UTC CSV."""
    if not csv_path.is_file():
        raise FileNotFoundError(f"Weather CSV file not found: {csv_path.resolve()}")

    by_key: dict[tuple[int, str], WeatherRow] = {}
    with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        raw_rows, skipped_rows = _parse_csv_reader(
            csv.reader(fh),
            default_device_id=device_id,
            export_tz=export_tz,
            by_key=by_key,
            start_ms=start_ms,
            end_ms=end_ms,
        )
    return _finalize_parse_result(
        source_path=csv_path,
        chunks_parsed=1,
        raw_rows=raw_rows,
        skipped_rows=skipped_rows,
        by_key=by_key,
    )


def parse_govee_zip(
    zip_path: Path,
    device_id: str,
    export_tz: tzinfo,
) -> GoveeParseResult:
    """Parse all CSV chunks inside a Govee ``.zip`` archive into canonical ``WeatherRow``s."""
    if not zip_path.is_file():
        raise FileNotFoundError(f"Weather ZIP archive not found: {zip_path.resolve()}")

    by_key: dict[tuple[int, str], WeatherRow] = {}
    chunks_parsed = 0
    total_raw = 0
    total_skipped = 0

    with zipfile.ZipFile(zip_path, "r") as zf:
        csv_members = sorted(
            n for n in zf.namelist() if n.lower().endswith(".csv") and not n.startswith("__MACOSX/")
        )
        for member in csv_members:
            raw_text = zf.read(member).decode("utf-8-sig", errors="replace")
            raw_rows, skipped_rows = _parse_csv_reader(
                csv.reader(io.StringIO(raw_text)),
                default_device_id=device_id,
                export_tz=export_tz,
                by_key=by_key,
            )
            chunks_parsed += 1
            total_raw += raw_rows
            total_skipped += skipped_rows

    return _finalize_parse_result(
        source_path=zip_path,
        chunks_parsed=chunks_parsed,
        raw_rows=total_raw,
        skipped_rows=total_skipped,
        by_key=by_key,
    )
