"""
cairn-log :: Garmin Fenix 9 Binary `.FIT` Vendor Adapter
========================================================

Pure vendor adapter for Garmin Fenix activity and wellness monitoring ``.fit``
files (and ``.zip`` bundles containing ``.fit`` files).

Architecture:
  - Lazily imports Garmin's official pure-Python ``garmin-fit-sdk`` ONLY when
    decoding a binary ``.fit`` stream, keeping core ``cairn-log`` 100% usable
    without optional Garmin dependencies.
  - Exposes ``parse_garmin_fit_messages()`` on decoded message dictionaries so
    sentinel sanitization, semicircle coordinate conversion, sleep/HR/activity
    mapping, and GPX 1.1 export are fully unit-tested without binary fixtures.
  - Strictly decoupled from ``sqlite3`` and ``pipeline/`` modules.
"""

from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone, tzinfo
from pathlib import Path
from typing import Any

from cairn_log.core.telemetry_db import (
    BioActivityRecordRow,
    BioActivityRow,
    BioDailyRow,
    BioSampleRow,
    BioSleepRow,
    BioStepRow,
    DeviceRecord,
    dt_to_utc_ms,
    utc_ms_to_dt,
    utc_ms_to_iso,
)

GARMIN_FIT_EPOCH_OFFSET_SEC = 631_065_600
SEMICIRCLES_TO_DEGREES = 180.0 / (2**31)

GARMIN_SLEEP_STAGE_MAP: dict[str, str] = {
    "0": "unknown",
    "1": "awake",
    "2": "light",
    "3": "deep",
    "4": "rem",
    "unmeasurable": "unknown",
    "awake": "awake",
    "light": "light",
    "deep": "deep",
    "rem": "rem",
    "nap": "nap",
}


@dataclass(frozen=True)
class GarminFitTrackPoint:
    """One GPS + barometric trackpoint extracted from a Garmin ``.FIT`` activity."""

    ts_ms: int
    lat: float
    lon: float
    baro_ele_m: float | None = None


@dataclass(frozen=True)
class GarminFitParseResult:
    """Normalized Fenix-9 biometric & GPS payload extracted from a ``.FIT`` source."""

    source_path: Path
    source_id: str
    devices: tuple[DeviceRecord, ...]
    steps: tuple[BioStepRow, ...]
    samples: tuple[BioSampleRow, ...]
    sleep: tuple[BioSleepRow, ...]
    activities: tuple[BioActivityRow, ...]
    activity_records: tuple[BioActivityRecordRow, ...]
    daily: tuple[BioDailyRow, ...]
    trackpoints: tuple[GarminFitTrackPoint, ...]
    min_ts_ms: int | None
    max_ts_ms: int | None


def is_garmin_fit_file(path: Path) -> bool:
    """Return ``True`` if ``path`` has a ``.fit`` extension and valid ``.FIT`` header magic bytes."""
    if not path.is_file() or path.suffix.lower() != ".fit":
        return False
    try:
        with path.open("rb") as fh:
            hdr = fh.read(12)
        return len(hdr) >= 12 and hdr[8:12] == b".FIT"
    except OSError:
        return False


def is_garmin_fit_zip(path: Path) -> bool:
    """Return ``True`` if ``path`` is a ``.zip`` containing one or more ``.fit`` files."""
    if not path.is_file() or path.suffix.lower() != ".zip":
        return False
    try:
        with zipfile.ZipFile(path, "r") as zf:
            return any(n.lower().endswith(".fit") and not n.startswith("__MACOSX/") for n in zf.namelist())
    except zipfile.BadZipFile:
        return False


def garmin_ts_to_utc_ms(raw_ts: Any) -> int | None:
    """Convert a FIT SDK ``datetime``, ISO string, or FIT/Unix integer timestamp to UTC epoch ms."""
    if raw_ts is None:
        return None
    if isinstance(raw_ts, datetime):
        dt_aware = raw_ts.astimezone(timezone.utc) if raw_ts.tzinfo else raw_ts.replace(tzinfo=timezone.utc)
        return dt_to_utc_ms(dt_aware)
    if isinstance(raw_ts, (int, float)) and math.isfinite(raw_ts):
        val = float(raw_ts)
        if val <= 0:
            return None
        if val > 1e11:
            return int(round(val))
        if val < 1_400_000_000:
            return int(round((val + GARMIN_FIT_EPOCH_OFFSET_SEC) * 1000.0))
        return int(round(val * 1000.0))
    if isinstance(raw_ts, str):
        s = raw_ts.strip()
        if not s:
            return None
        try:
            dt_obj = datetime.fromisoformat(s.replace("Z", "+00:00").replace("z", "+00:00"))
            dt_aware = dt_obj.astimezone(timezone.utc) if dt_obj.tzinfo else dt_obj.replace(tzinfo=timezone.utc)
            return dt_to_utc_ms(dt_aware)
        except ValueError:
            return None
    return None


def semicircles_to_deg(val: Any) -> float | None:
    """Convert Garmin FIT integer semicircles (or already-scaled float degrees) to WGS84 degrees."""
    if val is None:
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f):
        return None
    if abs(f) > 180.0:
        if int(round(abs(f))) >= 0x7FFFFFFF:
            return None
        f = f * SEMICIRCLES_TO_DEGREES
    return f if (-180.0 <= f <= 180.0) else None


def _sanitize_range(val: Any, lo: float, hi: float, invalid_sentinels: tuple[float, ...] = ()) -> float | None:
    """Return ``float(val)`` when finite, within ``[lo, hi]``, and not an invalid protocol sentinel."""
    if val is None:
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f):
        return None
    for sent in invalid_sentinels:
        if f == sent:
            return None
    return f if (lo <= f <= hi) else None


def sanitize_hr_bpm(val: Any) -> int | None:
    """Sanitize Garmin heart rate (drops 0 / 255 / out-of-range off-wrist sentinels)."""
    v = _sanitize_range(val, 25.0, 240.0, invalid_sentinels=(0.0, 255.0))
    return int(round(v)) if v is not None else None


def sanitize_cadence_spm(val: Any, fractional: Any = None, is_foot_sport: bool = True) -> float | None:
    """Sanitize cadence (Garmin foot sports report strides/min -> doubled to steps/min)."""
    v = _sanitize_range(val, 1.0, 240.0, invalid_sentinels=(0.0, 255.0))
    if v is None:
        return None
    if fractional is not None:
        frac = _sanitize_range(fractional, 0.0, 1.0)
        if frac is not None:
            v += frac
    if is_foot_sport and v <= 125.0:
        v *= 2.0
    return round(v, 2)


def sanitize_stress(val: Any) -> float | None:
    """Sanitize Garmin stress score (drops negative rest/off-wrist sentinels and > 100)."""
    return _sanitize_range(val, 1.0, 100.0, invalid_sentinels=(-2.0, -1.0, 0.0, 101.0, 255.0))


def sanitize_body_battery(val: Any) -> float | None:
    """Sanitize Garmin Body Battery (valid 1..100)."""
    return _sanitize_range(val, 1.0, 100.0, invalid_sentinels=(0.0, 255.0))


def sanitize_respiration_brpm(val: Any) -> float | None:
    """Sanitize Garmin respiration rate in breaths/min (valid 4..60)."""
    return _sanitize_range(val, 4.0, 60.0, invalid_sentinels=(0.0, -1.0, 255.0))


def sanitize_spo2_pct(val: Any) -> float | None:
    """Sanitize Garmin SpO2 percentage (valid 70..100)."""
    return _sanitize_range(val, 70.0, 100.0, invalid_sentinels=(0.0, 255.0))


def sanitize_hrv_ms(val: Any) -> float | None:
    """Sanitize Garmin HRV RMSSD in milliseconds (valid 5..250)."""
    return _sanitize_range(val, 5.0, 250.0, invalid_sentinels=(0.0, 65535.0))


def _make_garmin_device_record(source_id: str, product_hint: str | None = None) -> DeviceRecord:
    """Build a ``DeviceRecord`` for a Garmin Fenix watch."""
    disp = product_hint or ("Garmin Fenix 9" if "fenix9" in source_id.lower() else f"Garmin ({source_id})")
    model = "Fenix 9" if "fenix9" in source_id.lower() else product_hint
    return DeviceRecord(
        device_id=source_id,
        display_name=disp,
        domain="biometrics",
        vendor="garmin",
        model=model,
    )


def parse_garmin_fit_messages(
    messages: dict[str, list[dict[str, Any]]],
    source_path: Path,
    source_id: str = "garmin_fenix9",
) -> GarminFitParseResult:
    """Map decoded ``garmin-fit-sdk`` message lists into canonical Fenix-9 telemetry rows."""
    steps_by_key: dict[tuple[int, int, str], BioStepRow] = {}
    samples_by_key: dict[tuple[str, int, str], BioSampleRow] = {}
    sleep_by_key: dict[tuple[int, int, str], BioSleepRow] = {}
    activities: list[BioActivityRow] = []
    activity_records: list[BioActivityRecordRow] = []
    daily_by_key: dict[tuple[str, str], BioDailyRow] = {}
    trackpoints: list[GarminFitTrackPoint] = []

    product_hint: str | None = None
    for fid in messages.get("file_id_mesgs") or []:
        gp = fid.get("garmin_product") or fid.get("product_name")
        if gp:
            product_hint = str(gp)
            break

    primary_activity_id: str | None = None
    primary_sport = "hiking"
    for sess in messages.get("session_mesgs") or []:
        s_ms = garmin_ts_to_utc_ms(sess.get("start_time") or sess.get("timestamp"))
        if s_ms is None:
            continue
        elapsed_s = _sanitize_range(sess.get("total_elapsed_time"), 0.0, 864_000.0) or 0.0
        e_ms = garmin_ts_to_utc_ms(sess.get("timestamp"))
        if e_ms is None or e_ms < s_ms:
            e_ms = s_ms + int(round(elapsed_s * 1000.0))

        sport = str(sess.get("sport") or "hiking").strip().lower()
        sub_sport_raw = sess.get("sub_sport")
        sub_sport = str(sub_sport_raw).strip().lower() if sub_sport_raw else None
        is_foot = sport in ("hiking", "walking", "running", "trail_running", "rucking", "mountaineering", "generic")

        act_id = f"{source_id}:{s_ms}"
        if primary_activity_id is None:
            primary_activity_id = act_id
            primary_sport = sport

        pack_kg = _sanitize_range(sess.get("pack_weight") or sess.get("pack_weight_kg"), 0.1, 100.0)
        act_cal_v = _sanitize_range(sess.get("active_calories"), 0.0, 30_000.0)
        tot_cal_v = _sanitize_range(sess.get("total_calories"), 0.0, 30_000.0)
        rest_cal_v = _sanitize_range(
            sess.get("total_resting_calories")
            if sess.get("total_resting_calories") is not None
            else sess.get("resting_calories"),
            0.0,
            10_000.0,
        )
        if act_cal_v is not None:
            cal_v: float | None = act_cal_v
        elif tot_cal_v is not None and rest_cal_v is not None:
            cal_v = max(0.0, tot_cal_v - rest_cal_v)
        else:
            cal_v = tot_cal_v
        avg_hr = _sanitize_range(sess.get("avg_heart_rate"), 25.0, 240.0, invalid_sentinels=(0.0, 255.0))
        max_hr = sanitize_hr_bpm(sess.get("max_heart_rate"))
        avg_cad = sanitize_cadence_spm(sess.get("avg_cadence"), sess.get("avg_fractional_cadence"), is_foot_sport=is_foot)
        asc_m = _sanitize_range(sess.get("total_ascent"), 0.0, 50_000.0, invalid_sentinels=(65535.0,))
        dsc_m = _sanitize_range(sess.get("total_descent"), 0.0, 50_000.0, invalid_sentinels=(65535.0,))

        activities.append(
            BioActivityRow(
                activity_id=act_id,
                source=source_id,
                start_ms=s_ms,
                end_ms=e_ms,
                sport=sport,
                sub_sport=sub_sport,
                pack_weight_kg=pack_kg,
                active_kcal=int(round(cal_v)) if cal_v is not None else None,
                avg_hr_bpm=avg_hr,
                max_hr_bpm=max_hr,
                avg_cadence_spm=avg_cad,
                ascent_m=asc_m,
                descent_m=dsc_m,
                gpx_exported=None,
            )
        )

    raw_records = messages.get("record_mesgs") or []
    if raw_records:
        valid_rec_ts = [t for t in (garmin_ts_to_utc_ms(r.get("timestamp")) for r in raw_records) if t is not None]
        if primary_activity_id is None and valid_rec_ts:
            primary_activity_id = f"{source_id}:{min(valid_rec_ts)}"
            activities.append(
                BioActivityRow(
                    activity_id=primary_activity_id,
                    source=source_id,
                    start_ms=min(valid_rec_ts),
                    end_ms=max(valid_rec_ts),
                    sport=primary_sport,
                )
            )

        is_foot = primary_sport in ("hiking", "walking", "running", "trail_running", "rucking", "mountaineering", "generic")
        seen_rec_ts: dict[int, BioActivityRecordRow] = {}
        for rec in raw_records:
            ts_ms = garmin_ts_to_utc_ms(rec.get("timestamp"))
            if ts_ms is None:
                continue
            hr = sanitize_hr_bpm(rec.get("heart_rate"))
            cad = sanitize_cadence_spm(rec.get("cadence"), rec.get("fractional_cadence"), is_foot_sport=is_foot)
            ele_m = _sanitize_range(
                rec.get("enhanced_altitude") if rec.get("enhanced_altitude") is not None else rec.get("altitude"),
                -500.0,
                9000.0,
            )
            temp_c = _sanitize_range(rec.get("temperature"), -50.0, 80.0, invalid_sentinels=(127.0,))
            stam = _sanitize_range(rec.get("stamina"), 0.0, 100.0, invalid_sentinels=(255.0,))
            pwr = _sanitize_range(rec.get("power"), 0.0, 2500.0, invalid_sentinels=(65535.0,))

            if primary_activity_id is not None and any(v is not None for v in (hr, cad, ele_m, temp_c, stam, pwr)):
                seen_rec_ts[ts_ms] = BioActivityRecordRow(
                    activity_id=primary_activity_id,
                    ts_ms=ts_ms,
                    hr_bpm=hr,
                    cadence_spm=cad,
                    baro_ele_m=ele_m,
                    temp_c=temp_c,
                    stamina_pct=int(round(stam)) if stam is not None else None,
                    power_w=int(round(pwr)) if pwr is not None else None,
                )
            if hr is not None:
                samples_by_key[("hr_bpm", ts_ms, source_id)] = BioSampleRow(
                    metric="hr_bpm", ts_ms=ts_ms, source=source_id, value=float(hr)
                )

            lat = semicircles_to_deg(rec.get("position_lat"))
            lon = semicircles_to_deg(rec.get("position_long"))
            if lat is not None and lon is not None and not (lat == 0.0 and lon == 0.0):
                trackpoints.append(GarminFitTrackPoint(ts_ms=ts_ms, lat=lat, lon=lon, baro_ele_m=ele_m))

        activity_records = [seen_rec_ts[k] for k in sorted(seen_rec_ts.keys())]
        trackpoints.sort(key=lambda tp: tp.ts_ms)

    prev_step_ts: int | None = None
    prev_cum_steps: int | None = None
    for mon in messages.get("monitoring_mesgs") or []:
        ts_ms = garmin_ts_to_utc_ms(mon.get("timestamp") or mon.get("local_timestamp"))
        if ts_ms is None:
            continue

        if mon.get("steps_delta") is not None:
            dur_ms = int(round((_sanitize_range(mon.get("duration_min"), 0.1, 180.0) or 15.0) * 60_000))
            st_d = _sanitize_range(mon.get("steps_delta"), 1.0, 50_000.0)
            if st_d is not None:
                s_ms = max(0, ts_ms - dur_ms)
                steps_by_key[(s_ms, ts_ms, source_id)] = BioStepRow(
                    start_ms=s_ms, end_ms=ts_ms, source=source_id, steps=int(round(st_d))
                )
        elif mon.get("steps") is not None or mon.get("cycles") is not None:
            raw_cum = mon.get("steps") if mon.get("steps") is not None else (float(mon["cycles"]) * 2.0)
            cum_v = _sanitize_range(raw_cum, 0.0, 200_000.0)
            if cum_v is not None:
                cum_i = int(round(cum_v))
                if prev_step_ts is not None and prev_cum_steps is not None and ts_ms > prev_step_ts:
                    delta = cum_i - prev_cum_steps if cum_i >= prev_cum_steps else cum_i
                    if delta > 0:
                        steps_by_key[(prev_step_ts, ts_ms, source_id)] = BioStepRow(
                            start_ms=prev_step_ts, end_ms=ts_ms, source=source_id, steps=delta
                        )
                prev_step_ts = ts_ms
                prev_cum_steps = cum_i

        hr = sanitize_hr_bpm(mon.get("heart_rate"))
        if hr is not None:
            samples_by_key[("hr_bpm", ts_ms, source_id)] = BioSampleRow("hr_bpm", ts_ms, source_id, float(hr))

        stress = sanitize_stress(mon.get("stress_level_value") if mon.get("stress_level_value") is not None else mon.get("stress"))
        if stress is not None:
            samples_by_key[("stress", ts_ms, source_id)] = BioSampleRow("stress", ts_ms, source_id, stress)

        bb = sanitize_body_battery(mon.get("body_battery"))
        if bb is not None:
            samples_by_key[("body_battery", ts_ms, source_id)] = BioSampleRow("body_battery", ts_ms, source_id, bb)

        resp = sanitize_respiration_brpm(mon.get("respiration_rate"))
        if resp is not None:
            samples_by_key[("resp_brpm", ts_ms, source_id)] = BioSampleRow("resp_brpm", ts_ms, source_id, resp)

        spo2 = sanitize_spo2_pct(mon.get("spo2") if mon.get("spo2") is not None else mon.get("reading_confidence_spo2"))
        if spo2 is not None:
            samples_by_key[("spo2_pct", ts_ms, source_id)] = BioSampleRow("spo2_pct", ts_ms, source_id, spo2)

    for sm in messages.get("stress_level_mesgs") or []:
        ts_ms = garmin_ts_to_utc_ms(sm.get("stress_level_time") or sm.get("timestamp"))
        stress = sanitize_stress(sm.get("stress_level_value"))
        if ts_ms is not None and stress is not None:
            samples_by_key[("stress", ts_ms, source_id)] = BioSampleRow("stress", ts_ms, source_id, stress)

    for hm in messages.get("hrv_value_mesgs") or []:
        ts_ms = garmin_ts_to_utc_ms(hm.get("timestamp"))
        hrv = sanitize_hrv_ms(hm.get("value"))
        if ts_ms is not None and hrv is not None:
            samples_by_key[("hrv_ms", ts_ms, source_id)] = BioSampleRow("hrv_ms", ts_ms, source_id, hrv)

    raw_sleep = sorted(
        [
            (garmin_ts_to_utc_ms(m.get("timestamp")), str(m.get("sleep_level") or "unknown").strip().lower())
            for m in (messages.get("sleep_level_mesgs") or [])
        ],
        key=lambda x: x[0] if x[0] is not None else -1,
    )
    valid_sleep = [(t, GARMIN_SLEEP_STAGE_MAP.get(st, "unknown")) for t, st in raw_sleep if t is not None]
    for (t0, st0), (t1, _st1) in zip(valid_sleep, valid_sleep[1:]):
        if t1 > t0:
            sleep_by_key[(t0, t1, source_id)] = BioSleepRow(start_ms=t0, end_ms=t1, source=source_id, stage=st0)

    for dm in messages.get("daily_summary_mesgs") or []:
        date_local = str(dm.get("date_local") or "").strip()
        if not date_local:
            ts_ms = garmin_ts_to_utc_ms(dm.get("timestamp"))
            if ts_ms is not None:
                date_local = utc_ms_to_dt(ts_ms, timezone.utc).strftime("%Y-%m-%d")
        if not date_local:
            continue
        daily_by_key[(date_local, source_id)] = BioDailyRow(
            date_local=date_local,
            source=source_id,
            resting_hr=sanitize_hr_bpm(dm.get("resting_heart_rate")),
            hrv_avg_ms=sanitize_hrv_ms(dm.get("hrv_avg_ms") or dm.get("last_night_average")),
            sleep_score=int(round(v)) if (v := _sanitize_range(dm.get("sleep_score"), 0.0, 100.0)) is not None else None,
            bb_min=int(round(v)) if (v := sanitize_body_battery(dm.get("bb_min"))) is not None else None,
            bb_max=int(round(v)) if (v := sanitize_body_battery(dm.get("bb_max"))) is not None else None,
            readiness=int(round(v)) if (v := _sanitize_range(dm.get("training_readiness"), 0.0, 100.0)) is not None else None,
            vo2_max=_sanitize_range(dm.get("vo2_max"), 15.0, 95.0),
            active_kcal=int(round(v)) if (v := _sanitize_range(dm.get("active_kcal"), 0.0, 20_000.0)) is not None else None,
            bmr_kcal=int(round(v)) if (v := _sanitize_range(dm.get("bmr_kcal"), 500.0, 10_000.0)) is not None else None,
        )

    steps_sorted = tuple(steps_by_key[k] for k in sorted(steps_by_key.keys()))
    samples_sorted = tuple(samples_by_key[k] for k in sorted(samples_by_key.keys()))
    sleep_sorted = tuple(sleep_by_key[k] for k in sorted(sleep_by_key.keys()))
    daily_sorted = tuple(daily_by_key[k] for k in sorted(daily_by_key.keys()))

    ts_all: list[int] = []
    if steps_sorted:
        ts_all.extend([steps_sorted[0].start_ms, steps_sorted[-1].end_ms])
    if samples_sorted:
        ts_all.extend([min(r.ts_ms for r in samples_sorted), max(r.ts_ms for r in samples_sorted)])
    if sleep_sorted:
        ts_all.extend([sleep_sorted[0].start_ms, sleep_sorted[-1].end_ms])
    if activities:
        ts_all.extend([min(a.start_ms for a in activities), max(a.end_ms for a in activities)])
    if activity_records:
        ts_all.extend([activity_records[0].ts_ms, activity_records[-1].ts_ms])

    return GarminFitParseResult(
        source_path=source_path,
        source_id=source_id,
        devices=(_make_garmin_device_record(source_id, product_hint),),
        steps=steps_sorted,
        samples=samples_sorted,
        sleep=sleep_sorted,
        activities=tuple(activities),
        activity_records=tuple(activity_records),
        daily=daily_sorted,
        trackpoints=tuple(trackpoints),
        min_ts_ms=min(ts_all) if ts_all else None,
        max_ts_ms=max(ts_all) if ts_all else None,
    )


def _decode_fit_bytes(raw_bytes: bytes) -> dict[str, list[dict[str, Any]]]:
    """Lazily import ``garmin-fit-sdk`` and decode raw binary ``.FIT`` bytes into message dicts."""
    try:
        from garmin_fit_sdk import Decoder, Stream
    except ImportError as exc:
        raise ImportError(
            "Parsing binary Garmin .FIT files requires the optional `garmin-fit-sdk` package.\n"
            "Install it with:\n"
            "  pip install garmin-fit-sdk"
        ) from exc

    stream = Stream.from_byte_array(bytearray(raw_bytes))
    decoder = Decoder(stream)
    if not decoder.is_fit():
        raise ValueError("Input stream is not a valid Garmin .FIT binary file.")
    messages, _errors = decoder.read(
        apply_scale_and_offset=True,
        convert_datetimes_to_dates=True,
        convert_types_to_strings=True,
        enable_crc_check=True,
    )
    return messages


def parse_garmin_fit_file(
    fit_path: Path,
    source_id: str = "garmin_fenix9",
) -> GarminFitParseResult:
    """Decode a binary Garmin ``.fit`` file via optional ``garmin-fit-sdk``."""
    if not fit_path.is_file():
        raise FileNotFoundError(f"Garmin .FIT file not found: {fit_path.resolve()}")
    messages = _decode_fit_bytes(fit_path.read_bytes())
    return parse_garmin_fit_messages(messages, source_path=fit_path, source_id=source_id)


def parse_garmin_fit_zip(
    zip_path: Path,
    source_id: str = "garmin_fenix9",
) -> GarminFitParseResult:
    """Decode all ``.fit`` members inside a Garmin export ``.zip`` into one merged result."""
    if not zip_path.is_file():
        raise FileNotFoundError(f"Garmin .FIT ZIP archive not found: {zip_path.resolve()}")

    combined_msgs: dict[str, list[dict[str, Any]]] = {}
    with zipfile.ZipFile(zip_path, "r") as zf:
        fit_members = sorted(
            n for n in zf.namelist() if n.lower().endswith(".fit") and not n.startswith("__MACOSX/")
        )
        for member in fit_members:
            msgs = _decode_fit_bytes(zf.read(member))
            for k, v in msgs.items():
                if isinstance(v, list):
                    combined_msgs.setdefault(k, []).extend(v)
    return parse_garmin_fit_messages(combined_msgs, source_path=zip_path, source_id=source_id)


def export_garmin_track_to_gpx(
    parsed: GarminFitParseResult,
    out_dir: Path,
    local_tz: tzinfo,
    dry_run: bool = False,
) -> Path | None:
    """Write ``parsed.trackpoints`` into a clean GPX 1.1 file (``fenix-YYYYMMDD-<sport>.gpx``)."""
    if not parsed.trackpoints:
        return None

    first_dt = utc_ms_to_dt(parsed.trackpoints[0].ts_ms, local_tz)
    date_compact = first_dt.strftime("%Y%m%d")
    sport_raw = parsed.activities[0].sport if parsed.activities else "hike"
    sport_slug = re.sub(r"[^a-z0-9]+", "-", sport_raw.lower()).strip("-") or "hike"
    out_path = out_dir / f"fenix-{date_compact}-{sport_slug}.gpx"

    if dry_run:
        return out_path

    gpx_el = ET.Element(
        "gpx",
        {
            "version": "1.1",
            "creator": "Garmin Fenix 9 (cairn-log)",
            "xmlns": "http://www.topografix.com/GPX/1/1",
        },
    )
    meta = ET.SubElement(gpx_el, "metadata")
    ET.SubElement(meta, "name").text = f"{first_dt:%Y-%m-%d} {sport_slug.replace('-', ' ').title()}"
    ET.SubElement(meta, "desc").text = f"source=garmin_fenix; origin={parsed.source_path.name}"
    ET.SubElement(meta, "keywords").text = "garmin_fenix,barometric"

    trk = ET.SubElement(gpx_el, "trk")
    ET.SubElement(trk, "name").text = out_path.stem
    seg = ET.SubElement(trk, "trkseg")

    for tp in parsed.trackpoints:
        pt_el = ET.SubElement(seg, "trkpt", {"lat": f"{tp.lat:.7f}", "lon": f"{tp.lon:.7f}"})
        if tp.baro_ele_m is not None:
            ET.SubElement(pt_el, "ele").text = f"{tp.baro_ele_m:.2f}"
        ET.SubElement(pt_el, "time").text = utc_ms_to_iso(tp.ts_ms, omit_zero_ms=True)

    out_dir.mkdir(parents=True, exist_ok=True)
    xml_body = '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(gpx_el, encoding="unicode") + "\n"
    out_path.write_text(xml_body, encoding="utf-8")
    return out_path
