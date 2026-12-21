"""
cairn-log :: Google Fit / Health Takeout Vendor Adapter
=======================================================

Pure standard-library parser for Google Takeout ``Fit/`` ``.zip`` archives.
Extracts strictly Fenix-9-compatible biometric streams:
  - Step intervals from ``estimated_steps.json`` -> ``BioStepRow`` (no ``distance_m``)
  - Optional historical heart rate from ``merge_heart_rate_bpm.json`` -> ``BioSampleRow``
  - Optional historical sleep stages from ``sleep.segment_...merged.json`` -> ``BioSleepRow``

Google-only metrics (``heart_minutes``, ``active_minutes``, ``blood_pressure``,
``distance.delta``) are intentionally ignored so storage remains aligned with
Garmin Fenix 9 telemetry. Strictly decoupled from ``sqlite3`` and ``pipeline/``.
"""

from __future__ import annotations

import json
import math
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path

from cairn_log.core.telemetry_db import BioSampleRow, BioSleepRow, BioStepRow, DeviceRecord

STEPS_MEMBER_SUFFIX = "derived_com.google.step_count.delta_com.google.android.gms_estimated_steps.json"
HR_MEMBER_SUFFIX = "derived_com.google.heart_rate.bpm_com.google.android.gms_merge_heart_rate_bpm.json"
SLEEP_MEMBER_SUFFIX = "derived_com.google.sleep.segment_com.google.android.gms_merged.json"

_SAMSUNG_MODEL_RE = re.compile(r"samsung:(SM-[A-Z0-9]+)", re.IGNORECASE)

GOOGLE_FIT_SLEEP_STAGE_MAP: dict[int, str] = {
    0: "unknown",
    1: "awake",
    2: "unknown",
    3: "awake",
    4: "light",
    5: "deep",
    6: "rem",
}


@dataclass(frozen=True)
class GoogleFitParseResult:
    """Normalized parse summary for a Google Fit Takeout ``.zip`` archive."""

    source_path: Path
    steps: tuple[BioStepRow, ...]
    samples: tuple[BioSampleRow, ...]
    sleep: tuple[BioSleepRow, ...]
    devices: tuple[DeviceRecord, ...]
    raw_step_points: int
    skipped_step_points: int
    raw_hr_points: int
    skipped_hr_points: int
    raw_sleep_points: int
    skipped_sleep_points: int
    min_ts_ms: int | None
    max_ts_ms: int | None


def normalize_google_fit_source(raw_id: str) -> str:
    """Collapse verbose Google Fit ``originDataSourceId`` strings into stable device IDs."""
    if not raw_id:
        return "google_fit_unknown"
    low = raw_id.lower()
    if "ifit" in low:
        return "ifit"
    if "fitbit" in low:
        return "fitbit"
    if "omron" in low:
        return "omron_connect"
    if "garmin" in low:
        return "garmin_connect"
    m = _SAMSUNG_MODEL_RE.search(raw_id)
    if m:
        model = m.group(1).upper()
        if "health_platform" in low or "healthconnect" in low:
            return f"samsung_{model}_healthconnect"
        return f"samsung_{model}"
    if "shealth" in low:
        return "samsung_health"
    cleaned = re.sub(r"[^a-z0-9_]+", "_", low).strip("_")
    return cleaned[:48] or "google_fit_unknown"


def make_google_fit_device_record(source_id: str) -> DeviceRecord:
    """Build a ``DeviceRecord`` describing a normalized Google Fit biometric source."""
    sid = source_id.strip()
    if sid == "fitbit":
        return DeviceRecord(device_id=sid, display_name="Fitbit", domain="biometrics", vendor="fitbit")
    if sid == "ifit":
        return DeviceRecord(device_id=sid, display_name="iFit Ergometer", domain="biometrics", vendor="ifit")
    if sid == "omron_connect":
        return DeviceRecord(device_id=sid, display_name="Omron Connect", domain="biometrics", vendor="omron")
    if sid.startswith("samsung_"):
        parts = sid.split("_")
        model = parts[1] if len(parts) >= 2 else None
        hc = " (Health Connect)" if "healthconnect" in sid else ""
        disp = f"Samsung {model}{hc}" if model else "Samsung Phone"
        return DeviceRecord(device_id=sid, display_name=disp, domain="biometrics", vendor="samsung", model=model)
    return DeviceRecord(device_id=sid, display_name=sid, domain="biometrics", vendor="google_fit")


def _find_member_by_suffix(zf: zipfile.ZipFile, suffix: str) -> str | None:
    """Locate a zip member matching ``suffix`` regardless of top-level archive folder."""
    for name in zf.namelist():
        if name.endswith(suffix):
            return name
    return None


def _extract_numeric_fit_val(pt: dict) -> float | None:
    """Extract the first numeric ``intVal`` or ``fpVal`` from a Google Fit ``Data Point``."""
    fvs = pt.get("fitValue")
    if not isinstance(fvs, list) or not fvs:
        return None
    val_obj = fvs[0].get("value")
    if not isinstance(val_obj, dict):
        return None
    raw = val_obj.get("intVal")
    if raw is None:
        raw = val_obj.get("fpVal")
    if raw is None:
        return None
    try:
        num = float(raw)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def is_google_fit_takeout_zip(zip_path: Path) -> bool:
    """Return ``True`` when ``zip_path`` contains Google Fit ``estimated_steps.json``."""
    if not zip_path.is_file() or zip_path.suffix.lower() != ".zip":
        return False
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            return _find_member_by_suffix(zf, STEPS_MEMBER_SUFFIX) is not None
    except zipfile.BadZipFile:
        return False


def parse_google_fit_takeout_zip(
    zip_path: Path,
    drop_zero_steps: bool = True,
    include_hr: bool = True,
    include_sleep: bool = True,
) -> GoogleFitParseResult:
    """Parse a Google Fit Takeout ``.zip`` archive into canonical Fenix-compatible biometric rows."""
    if not zip_path.is_file():
        raise FileNotFoundError(f"Google Fit Takeout ZIP not found: {zip_path.resolve()}")

    steps_by_key: dict[tuple[int, int, str], BioStepRow] = {}
    samples_by_key: dict[tuple[str, int, str], BioSampleRow] = {}
    sleep_by_key: dict[tuple[int, int, str], BioSleepRow] = {}
    source_ids: set[str] = set()

    raw_step_pts = 0
    skipped_step_pts = 0
    raw_hr_pts = 0
    skipped_hr_pts = 0
    raw_sleep_pts = 0
    skipped_sleep_pts = 0

    with zipfile.ZipFile(zip_path, "r") as zf:
        steps_member = _find_member_by_suffix(zf, STEPS_MEMBER_SUFFIX)
        if steps_member is None:
            raise FileNotFoundError(
                f"Could not find Google Fit step file (*{STEPS_MEMBER_SUFFIX}) inside {zip_path.name}"
            )

        step_payload = json.loads(zf.read(steps_member).decode("utf-8", errors="replace"))
        for pt in step_payload.get("Data Points", []):
            raw_step_pts += 1
            num = _extract_numeric_fit_val(pt)
            if num is None:
                skipped_step_pts += 1
                continue
            steps_val = int(round(num))
            if steps_val < 0 or (drop_zero_steps and steps_val == 0):
                skipped_step_pts += 1
                continue
            try:
                s_ms = int(pt["startTimeNanos"]) // 1_000_000
                e_ms = int(pt["endTimeNanos"]) // 1_000_000
            except (KeyError, TypeError, ValueError):
                skipped_step_pts += 1
                continue
            if e_ms < s_ms:
                skipped_step_pts += 1
                continue
            src = normalize_google_fit_source(str(pt.get("originDataSourceId") or ""))
            source_ids.add(src)
            steps_by_key[(s_ms, e_ms, src)] = BioStepRow(
                start_ms=s_ms,
                end_ms=e_ms,
                source=src,
                steps=steps_val,
            )

        if include_hr:
            hr_member = _find_member_by_suffix(zf, HR_MEMBER_SUFFIX)
            if hr_member is not None:
                hr_payload = json.loads(zf.read(hr_member).decode("utf-8", errors="replace"))
                for pt in hr_payload.get("Data Points", []):
                    raw_hr_pts += 1
                    bpm = _extract_numeric_fit_val(pt)
                    if bpm is None or not (25.0 <= bpm <= 250.0):
                        skipped_hr_pts += 1
                        continue
                    try:
                        ts_ms = int(pt["startTimeNanos"]) // 1_000_000
                    except (KeyError, TypeError, ValueError):
                        skipped_hr_pts += 1
                        continue
                    src = normalize_google_fit_source(str(pt.get("originDataSourceId") or ""))
                    source_ids.add(src)
                    samples_by_key[("hr_bpm", ts_ms, src)] = BioSampleRow(
                        metric="hr_bpm",
                        ts_ms=ts_ms,
                        source=src,
                        value=bpm,
                        quality=None,
                    )

        if include_sleep:
            sleep_member = _find_member_by_suffix(zf, SLEEP_MEMBER_SUFFIX)
            if sleep_member is not None:
                sleep_payload = json.loads(zf.read(sleep_member).decode("utf-8", errors="replace"))
                for pt in sleep_payload.get("Data Points", []):
                    raw_sleep_pts += 1
                    code_f = _extract_numeric_fit_val(pt)
                    if code_f is None:
                        skipped_sleep_pts += 1
                        continue
                    stage = GOOGLE_FIT_SLEEP_STAGE_MAP.get(int(round(code_f)), "unknown")
                    try:
                        s_ms = int(pt["startTimeNanos"]) // 1_000_000
                        e_ms = int(pt["endTimeNanos"]) // 1_000_000
                    except (KeyError, TypeError, ValueError):
                        skipped_sleep_pts += 1
                        continue
                    if e_ms <= s_ms:
                        skipped_sleep_pts += 1
                        continue
                    src = normalize_google_fit_source(str(pt.get("originDataSourceId") or ""))
                    source_ids.add(src)
                    sleep_by_key[(s_ms, e_ms, src)] = BioSleepRow(
                        start_ms=s_ms,
                        end_ms=e_ms,
                        source=src,
                        stage=stage,
                    )

    steps_sorted = tuple(steps_by_key[k] for k in sorted(steps_by_key.keys()))
    samples_sorted = tuple(samples_by_key[k] for k in sorted(samples_by_key.keys()))
    sleep_sorted = tuple(sleep_by_key[k] for k in sorted(sleep_by_key.keys()))
    devices = tuple(make_google_fit_device_record(sid) for sid in sorted(source_ids))

    ts_candidates: list[int] = []
    if steps_sorted:
        ts_candidates.extend([steps_sorted[0].start_ms, steps_sorted[-1].end_ms])
    if samples_sorted:
        ts_candidates.extend([min(r.ts_ms for r in samples_sorted), max(r.ts_ms for r in samples_sorted)])
    if sleep_sorted:
        ts_candidates.extend([sleep_sorted[0].start_ms, sleep_sorted[-1].end_ms])

    return GoogleFitParseResult(
        source_path=zip_path,
        steps=steps_sorted,
        samples=samples_sorted,
        sleep=sleep_sorted,
        devices=devices,
        raw_step_points=raw_step_pts,
        skipped_step_points=skipped_step_pts,
        raw_hr_points=raw_hr_pts,
        skipped_hr_points=skipped_hr_pts,
        raw_sleep_points=raw_sleep_pts,
        skipped_sleep_points=skipped_sleep_pts,
        min_ts_ms=min(ts_candidates) if ts_candidates else None,
        max_ts_ms=max(ts_candidates) if ts_candidates else None,
    )
