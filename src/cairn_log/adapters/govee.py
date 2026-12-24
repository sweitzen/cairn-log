"""
cairn-log :: Govee Thermo-Hygrometer CSV & ZIP Adapter
======================================================

Parses Govee Bluetooth/Wi-Fi thermo-hygrometer CSV exports and multi-chunk ZIP
bundles into UTC-millisecond ``WeatherRow`` records, handling UTF-8 BOMs,
non-breaking spaces in headers, Celsius/Fahrenheit headers, and PEP 495 DST
fall-back ``fold=1`` disambiguation.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import datetime, timezone, tzinfo
import io
from pathlib import Path
import re
import zipfile

from cairn_log.domain.telemetry_models import DeviceRecord, WeatherRow, dt_to_utc_ms

SENSOR_STEM_RE = re.compile(r"thermo[_-]?hygro[_-]?([a-z0-9]+)", re.IGNORECASE)


@dataclass(frozen=True)
class GoveeParseResult:
    """Normalized weather rows and device metadata parsed from a Govee CSV or ZIP."""

    device: DeviceRecord
    rows: list[WeatherRow]
    raw_row_count: int
    min_ts_ms: int | None
    max_ts_ms: int | None


def infer_govee_device_id(path: Path, default_id: str = "a") -> str:
    """Infer a short lowercase sensor identifier from a ``thermo_hygro_<id>`` filename."""
    match = SENSOR_STEM_RE.search(path.stem)
    if match:
        token = match.group(1).lower()
        first_part = token.split("_")[0]
        return first_part or default_id
    return default_id


def _clean_header(col: str) -> str:
    """Normalize Govee CSV header strings by stripping BOMs and non-breaking spaces."""
    return col.lstrip("\ufeff").replace("\xa0", " ").strip().lower()


def is_govee_csv_file(path: Path) -> bool:
    """Return ``True`` if ``path`` looks like a Govee temperature/humidity CSV export."""
    if not path.is_file() or path.suffix.lower() != ".csv":
        return False
    try:
        with path.open("r", encoding="utf-8-sig", errors="replace") as handle:
            first_line = handle.readline()
    except OSError:
        return False
    low = _clean_header(first_line)
    return ("timestamp" in low) and ("temperature" in low) and ("humidity" in low)


def is_govee_zip_file(path: Path) -> bool:
    """Return ``True`` if ``path`` is a ZIP archive containing one or more Govee CSV chunks."""
    if not path.is_file() or path.suffix.lower() != ".zip":
        return False
    try:
        with zipfile.ZipFile(path, "r") as zf:
            for info in zf.infolist():
                if info.is_dir() or not info.filename.lower().endswith(".csv"):
                    continue
                with zf.open(info, "r") as raw_f:
                    head = raw_f.readline().decode("utf-8-sig", errors="replace")
                low = _clean_header(head)
                if "timestamp" in low and "temperature" in low and "humidity" in low:
                    return True
    except (OSError, zipfile.BadZipFile):
        return False
    return False


def _parse_govee_timestamp(raw_ts: str) -> tuple[datetime, bool] | None:
    """Parse a Govee CSV timestamp into ``(dt, was_aware)``."""
    cleaned = raw_ts.strip()
    if not cleaned:
        return None
    if cleaned.endswith(("Z", "z")):
        try:
            dt = datetime.fromisoformat(cleaned[:-1] + "+00:00")
            return dt.astimezone(timezone.utc), True
        except ValueError:
            pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M"):
        try:
            return datetime.strptime(cleaned, fmt), False
        except ValueError:
            continue
    try:
        parsed = datetime.fromisoformat(cleaned)
        return parsed, (parsed.tzinfo is not None)
    except ValueError:
        return None


def _parse_csv_stream(
    text_stream: io.TextIOBase,
    device_id: str,
    export_tz: tzinfo,
) -> tuple[list[WeatherRow], int]:
    """Parse a single Govee CSV text stream with monotonic DST ``fold=1`` tracking."""
    reader = csv.reader(text_stream)
    try:
        raw_headers = next(reader)
    except StopIteration:
        return [], 0

    headers = [_clean_header(col) for col in raw_headers]
    ts_idx = next((i for i, h in enumerate(headers) if "timestamp" in h), None)
    temp_idx = next((i for i, h in enumerate(headers) if "temperature" in h), None)
    rh_idx = next((i for i, h in enumerate(headers) if "humidity" in h), None)
    if ts_idx is None or temp_idx is None or rh_idx is None:
        return [], 0

    is_celsius = "celsius" in headers[temp_idx] or headers[temp_idx].endswith("_c")
    parsed_rows: list[WeatherRow] = []
    raw_count = 0
    prev_naive: datetime | None = None
    in_fold = False
    fold_ceiling: datetime | None = None

    for row in reader:
        if len(row) <= max(ts_idx, temp_idx, rh_idx):
            continue
        ts_res = _parse_govee_timestamp(row[ts_idx])
        if ts_res is None:
            continue
        try:
            temp_val = float(row[temp_idx].strip())
            rh_val = float(row[rh_idx].strip())
        except ValueError:
            continue

        raw_count += 1
        if is_celsius:
            temp_val = temp_val * 9.0 / 5.0 + 32.0

        dt_obj, is_aware = ts_res
        if is_aware:
            ts_ms = dt_to_utc_ms(dt_obj)
        else:
            if prev_naive is not None:
                if not in_fold and dt_obj < prev_naive and (prev_naive - dt_obj).total_seconds() <= 5400:
                    in_fold = True
                    fold_ceiling = prev_naive
                elif in_fold and fold_ceiling is not None and dt_obj > fold_ceiling:
                    in_fold = False
                    fold_ceiling = None
            prev_naive = dt_obj
            aware_dt = dt_obj.replace(tzinfo=export_tz, fold=1 if in_fold else 0)
            ts_ms = dt_to_utc_ms(aware_dt)

        parsed_rows.append(
            WeatherRow(
                device_id=device_id,
                ts_ms=ts_ms,
                temp_f=round(temp_val, 3),
                rh_pct=round(rh_val, 2),
            )
        )

    return parsed_rows, raw_count


def _finalize_govee_rows(
    device_id: str,
    label: str | None,
    all_rows: list[WeatherRow],
    raw_count: int,
) -> GoveeParseResult:
    """Deduplicate ``WeatherRow`` items by ``ts_ms`` and sort chronologically."""
    by_ts: dict[int, WeatherRow] = {}
    for item in all_rows:
        by_ts[item.ts_ms] = item
    ordered = [by_ts[k] for k in sorted(by_ts.keys())]
    min_ms = ordered[0].ts_ms if ordered else None
    max_ms = ordered[-1].ts_ms if ordered else None
    dev = DeviceRecord(
        device_id=device_id,
        label=label or f"Sensor {device_id.upper()}",
        domain="weather",
        vendor="govee",
    )
    return GoveeParseResult(
        device=dev,
        rows=ordered,
        raw_row_count=raw_count,
        min_ts_ms=min_ms,
        max_ts_ms=max_ms,
    )


def parse_govee_csv_file(
    path: Path,
    *,
    device_id: str | None = None,
    label: str | None = None,
    export_tz: tzinfo = timezone.utc,
) -> GoveeParseResult:
    """Parse a standalone Govee CSV export into sorted, deduplicated ``WeatherRow`` records."""
    dev_id = (device_id or infer_govee_device_id(path)).strip().lower()
    with path.open("r", encoding="utf-8-sig", errors="replace", newline="") as handle:
        rows, raw_count = _parse_csv_stream(handle, dev_id, export_tz)
    return _finalize_govee_rows(dev_id, label, rows, raw_count)


def parse_govee_zip_file(
    path: Path,
    *,
    device_id: str | None = None,
    label: str | None = None,
    export_tz: tzinfo = timezone.utc,
) -> GoveeParseResult:
    """Parse and deduplicate all CSV chunks inside a Govee ZIP export archive."""
    dev_id = (device_id or infer_govee_device_id(path)).strip().lower()
    collected: list[WeatherRow] = []
    total_raw = 0
    with zipfile.ZipFile(path, "r") as zf:
        csv_members = sorted(
            (info for info in zf.infolist() if not info.is_dir() and info.filename.lower().endswith(".csv")),
            key=lambda info: info.filename.lower(),
        )
        for info in csv_members:
            raw_bytes = zf.read(info)
            stream = io.StringIO(raw_bytes.decode("utf-8-sig", errors="replace"))
            chunk_rows, raw_cnt = _parse_csv_stream(stream, dev_id, export_tz)
            collected.extend(chunk_rows)
            total_raw += raw_cnt
    return _finalize_govee_rows(dev_id, label, collected, total_raw)
