"""
cairn-log :: Google Fit Takeout ZIP Adapter
===========================================

Parses Google Takeout ``Fit/All Data/*.json`` streams (step intervals, heart
rate, blood pressure, oxygen saturation, weight, and sleep segments) into
generic vendor-normalized ``BioStepRow``, ``BioSampleRow``, and ``BioSleepRow``
records without embedding personal hardware serial numbers as source keys.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
from pathlib import Path
import re
import zipfile

from cairn_log.domain.telemetry_models import (
    BioSampleRow,
    BioSleepRow,
    BioStepRow,
    DeviceRecord,
)

GOOGLE_FIT_SLEEP_STAGE_MAP: dict[int, str] = {
    1: "awake",
    2: "sleep",
    3: "awake",
    4: "light",
    5: "deep",
    6: "rem",
}

HARDWARE_PAIR_RE = re.compile(r":([A-Za-z0-9_-]+):([A-Za-z0-9._-]+):[^:]*$")


@dataclass(frozen=True)
class GoogleFitParseResult:
    """Normalized biometrics rows extracted from a Google Fit Takeout ZIP archive."""

    devices: list[DeviceRecord]
    steps: list[BioStepRow]
    samples: list[BioSampleRow]
    sleep: list[BioSleepRow]
    min_ts_ms: int | None
    max_ts_ms: int | None


def normalize_google_fit_source(origin_id: str) -> tuple[str, str, str | None, str | None]:
    """Map a Google Fit ``originDataSourceId`` string to ``(source_id, label, vendor, model)``."""
    raw = (origin_id or "").strip()
    low = raw.lower()
    vendor: str | None = None
    model: str | None = None
    hw_match = HARDWARE_PAIR_RE.search(raw)
    if hw_match:
        cand_v, cand_m = hw_match.group(1), hw_match.group(2)
        if cand_v.lower() not in ("raw", "derived", "com", "android", "gms"):
            vendor, model = cand_v, cand_m

    if "garmin" in low:
        return "garmin_watch", "Garmin Watch", vendor or "garmin", model
    if "healthconnect" in low or "health_connect" in low:
        lbl = f"Health Connect ({vendor} {model})" if (vendor and model) else "Android Health Connect"
        return "health_connect", lbl, vendor or "android", model
    if "fitbit" in low:
        return "fitbit", "Fitbit", "fitbit", model
    if "ifit" in low:
        return "ifit", "iFit", "ifit", model
    if "omron" in low:
        return "omron_connect", "Omron Connect", "omron", model
    if vendor and model:
        clean_v = re.sub(r"[^a-z0-9]+", "_", vendor.lower()).strip("_")
        clean_m = re.sub(r"[^A-Za-z0-9_-]+", "_", model).strip("_")
        return f"{clean_v}_{clean_m}", f"{vendor} {model}", vendor, model
    return "google_fit", "Google Fit", "google", None


def is_google_fit_takeout_zip(path: Path) -> bool:
    """Return ``True`` if ``path`` is a Google Takeout ZIP containing ``Fit/All Data/`` JSON files."""
    if not path.is_file() or path.suffix.lower() != ".zip":
        return False
    try:
        with zipfile.ZipFile(path, "r") as zf:
            return any(
                "fit/all data/" in info.filename.replace("\\", "/").lower()
                and info.filename.lower().endswith(".json")
                for info in zf.infolist()
            )
    except (OSError, zipfile.BadZipFile):
        return False


def _extract_numeric_val(val_obj: dict) -> float | None:
    """Extract a finite ``fpVal`` or ``intVal`` from a Google Fit ``fitValue`` entry."""
    inner = val_obj.get("value") if isinstance(val_obj, dict) else None
    if not isinstance(inner, dict):
        return None
    raw = inner.get("fpVal") if inner.get("fpVal") is not None else inner.get("intVal")
    if raw is None or isinstance(raw, bool):
        return None
    try:
        fval = float(raw)
    except (TypeError, ValueError):
        return None
    return fval if math.isfinite(fval) else None


def parse_google_fit_takeout_zip(path: Path) -> GoogleFitParseResult:
    """Parse step counts, heart rate, SpO2, blood pressure, and sleep from a Google Fit Takeout ZIP."""
    devices_by_id: dict[str, DeviceRecord] = {}
    steps_by_key: dict[tuple[int, int, str], BioStepRow] = {}
    samples_by_key: dict[tuple[int, str, str], BioSampleRow] = {}
    sleep_by_key: dict[tuple[int, str], BioSleepRow] = {}

    def _reg_source(origin: str) -> str:
        """Register and return the canonical ``source_id`` for ``origin``."""
        src_id, label, vendor, model = normalize_google_fit_source(origin)
        if src_id not in devices_by_id:
            devices_by_id[src_id] = DeviceRecord(
                device_id=src_id,
                label=label,
                domain="biometrics",
                vendor=vendor,
                model=model,
            )
        return src_id

    with zipfile.ZipFile(path, "r") as zf:
        for info in sorted(zf.infolist(), key=lambda item: item.filename.lower()):
            norm_name = info.filename.replace("\\", "/").lower()
            if info.is_dir() or "fit/all data/" not in norm_name or not norm_name.endswith(".json"):
                continue

            is_steps = "step_count.delta" in norm_name
            is_hr = "heart_rate.bpm" in norm_name
            is_spo2 = "oxygen_saturation" in norm_name
            is_bp = "blood_pressure" in norm_name
            is_weight = "weight" in norm_name and "pack" not in norm_name
            is_sleep = "sleep.segment" in norm_name
            if not (is_steps or is_hr or is_spo2 or is_bp or is_weight or is_sleep):
                continue

            try:
                payload = json.loads(zf.read(info).decode("utf-8", errors="replace"))
            except (ValueError, UnicodeDecodeError):
                continue
            points = payload.get("Data Points") if isinstance(payload, dict) else None
            if not isinstance(points, list):
                continue

            for pt in points:
                if not isinstance(pt, dict):
                    continue
                try:
                    s_ms = int(pt["startTimeNanos"]) // 1_000_000
                    e_ms = int(pt.get("endTimeNanos", pt["startTimeNanos"])) // 1_000_000
                except (KeyError, TypeError, ValueError):
                    continue
                fit_vals = pt.get("fitValue")
                if not isinstance(fit_vals, list) or not fit_vals:
                    continue
                origin = str(pt.get("originDataSourceId") or pt.get("dataTypeName") or "")
                src_id = _reg_source(origin)

                if is_steps:
                    val = _extract_numeric_val(fit_vals[0])
                    if val is None or val <= 0 or e_ms <= s_ms:
                        continue
                    steps_cnt = int(round(val))
                    if steps_cnt <= 0:
                        continue
                    steps_by_key[(s_ms, e_ms, src_id)] = BioStepRow(
                        start_ms=s_ms,
                        end_ms=e_ms,
                        source=src_id,
                        steps=steps_cnt,
                    )
                elif is_hr:
                    val = _extract_numeric_val(fit_vals[0])
                    if val is None or not (25.0 <= val <= 245.0):
                        continue
                    ts_ms = e_ms if e_ms >= s_ms else s_ms
                    samples_by_key[(ts_ms, src_id, "hr_bpm")] = BioSampleRow(
                        ts_ms=ts_ms,
                        source=src_id,
                        metric="hr_bpm",
                        value=round(val, 1),
                    )
                elif is_spo2:
                    val = _extract_numeric_val(fit_vals[0])
                    if val is None or not (50.0 <= val <= 100.0):
                        continue
                    samples_by_key[(s_ms, src_id, "spo2_pct")] = BioSampleRow(
                        ts_ms=s_ms,
                        source=src_id,
                        metric="spo2_pct",
                        value=round(val, 1),
                    )
                elif is_bp and len(fit_vals) >= 2:
                    sys_v = _extract_numeric_val(fit_vals[0])
                    dia_v = _extract_numeric_val(fit_vals[1])
                    if sys_v and 50.0 <= sys_v <= 260.0:
                        samples_by_key[(s_ms, src_id, "bp_sys_mmhg")] = BioSampleRow(
                            ts_ms=s_ms, source=src_id, metric="bp_sys_mmhg", value=round(sys_v, 1)
                        )
                    if dia_v and 30.0 <= dia_v <= 180.0:
                        samples_by_key[(s_ms, src_id, "bp_dia_mmhg")] = BioSampleRow(
                            ts_ms=s_ms, source=src_id, metric="bp_dia_mmhg", value=round(dia_v, 1)
                        )
                elif is_weight:
                    val = _extract_numeric_val(fit_vals[0])
                    if val is not None and 20.0 <= val <= 300.0:
                        samples_by_key[(s_ms, src_id, "weight_kg")] = BioSampleRow(
                            ts_ms=s_ms, source=src_id, metric="weight_kg", value=round(val, 2)
                        )
                elif is_sleep:
                    val = _extract_numeric_val(fit_vals[0])
                    if val is None or e_ms <= s_ms:
                        continue
                    stage = GOOGLE_FIT_SLEEP_STAGE_MAP.get(int(round(val)))
                    if stage and stage != "awake":
                        sleep_by_key[(s_ms, src_id)] = BioSleepRow(
                            start_ms=s_ms,
                            end_ms=e_ms,
                            source=src_id,
                            stage=stage,
                        )

    step_rows = sorted(steps_by_key.values(), key=lambda r: (r.start_ms, r.end_ms, r.source))
    sample_rows = sorted(samples_by_key.values(), key=lambda r: (r.ts_ms, r.source, r.metric))
    sleep_rows = sorted(sleep_by_key.values(), key=lambda r: (r.start_ms, r.source))

    all_ts: list[int] = []
    for st in step_rows:
        all_ts.extend((st.start_ms, st.end_ms))
    for sm in sample_rows:
        all_ts.append(sm.ts_ms)
    for sl in sleep_rows:
        all_ts.extend((sl.start_ms, sl.end_ms))

    return GoogleFitParseResult(
        devices=sorted(devices_by_id.values(), key=lambda d: d.device_id),
        steps=step_rows,
        samples=sample_rows,
        sleep=sleep_rows,
        min_ts_ms=min(all_ts) if all_ts else None,
        max_ts_ms=max(all_ts) if all_ts else None,
    )
