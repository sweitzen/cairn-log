"""
cairn-log :: Garmin .FIT Binary & Message Adapter
=================================================

Maps Garmin activity and wellness ``.fit`` files into normalized ``TelemetryDB``
value models, sanitizes FIT binary invalid-sentinel integers, computes net
active calories (subtracting ``total_resting_calories`` when present), preserves
sessionless record streams and per-activity-type cumulative step counters, and
exports GPS-bearing sessions to standard GPX 1.1 files.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo
import hashlib
import math
from pathlib import Path
import re
from typing import Any

from cairn_log.domain.telemetry_models import (
    BioActivityRecordRow,
    BioActivityRow,
    BioDailyRow,
    BioSampleRow,
    BioSleepRow,
    BioStepRow,
    DeviceRecord,
    dt_to_utc_ms,
    utc_ms_to_dt,
)

GARMIN_FIT_EPOCH_OFFSET_SEC = 631_065_600
SEMICIRCLES_TO_DEGREES = 180.0 / (2**31)


@dataclass(frozen=True)
class GarminFitParseResult:
    """Normalized biometrics, activity, and daily summary rows parsed from a Garmin ``.fit`` file."""

    devices: list[DeviceRecord]
    steps: list[BioStepRow]
    samples: list[BioSampleRow]
    sleep: list[BioSleepRow]
    activities: list[BioActivityRow]
    activity_records: list[BioActivityRecordRow]
    daily: list[BioDailyRow]
    min_ts_ms: int | None
    max_ts_ms: int | None


def is_garmin_fit_file(path: Path) -> bool:
    """Verify Garmin ``.FIT`` magic header signature bytes ``8..12 == b'.FIT'``."""
    if not path.is_file() or path.suffix.lower() != ".fit":
        return False
    try:
        with path.open("rb") as handle:
            header = handle.read(14)
    except OSError:
        return False
    return len(header) >= 12 and header[8:12] == b".FIT"


def _fit_ts_to_ms(raw_ts: Any) -> int | None:
    """Convert a Garmin FIT datetime or epoch integer into UTC milliseconds."""
    if isinstance(raw_ts, bool):
        return None
    if isinstance(raw_ts, datetime):
        return dt_to_utc_ms(raw_ts)
    if isinstance(raw_ts, (int, float)):
        val = float(raw_ts)
        if not math.isfinite(val) or val <= 0 or val >= 0xFFFFFFFF:
            return None
        unix_sec = val + GARMIN_FIT_EPOCH_OFFSET_SEC if val < 1_300_000_000 else val
        return int(round(unix_sec * 1000.0))
    return None


def _clean_uint8(val: Any, *, lo: int = 1, hi: int = 254) -> int | None:
    """Sanitize a uint8 FIT field, filtering ``0``, ``255``, and non-finite invalid sentinels."""
    if val is None or isinstance(val, bool):
        return None
    try:
        fv = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(fv):
        return None
    iv = int(round(fv))
    return iv if lo <= iv <= hi else None


def _clean_float(
    val: Any,
    *,
    lo: float,
    hi: float,
    sentinels: tuple[float, ...] = (255.0, 65535.0, 127.0),
) -> float | None:
    """Sanitize a floating-point FIT field against finiteness, bounds, and integer sentinel values."""
    if val is None or isinstance(val, bool):
        return None
    try:
        fv = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(fv) or any(abs(fv - s) < 1e-6 for s in sentinels):
        return None
    return fv if lo <= fv <= hi else None


def _clean_kcal_int(val: Any, *, hi: float = 50000.0) -> int | None:
    """Sanitize a Garmin integer calorie field, filtering ``65535`` and ``4294967295`` sentinels."""
    cleaned = _clean_float(val, lo=0.0, hi=hi, sentinels=(65535.0, 4294967295.0))
    return int(round(cleaned)) if cleaned is not None else None


def _semicircles_to_deg(raw_val: Any, *, max_abs: float = 180.0) -> float | None:
    """Convert Garmin 32-bit signed semicircle coordinates to bounded WGS84 decimal degrees."""
    if raw_val is None or isinstance(raw_val, bool):
        return None
    try:
        fv = float(raw_val)
        if not math.isfinite(fv):
            return None
        ival = int(fv)
    except (TypeError, ValueError, OverflowError):
        return None
    if ival == 0x7FFFFFFF:
        return None
    deg = ival * SEMICIRCLES_TO_DEGREES
    return deg if -max_abs <= deg <= max_abs else None


def _resolve_watch_local_tz(messages: dict[str, list[dict[str, Any]]], fallback_tz: tzinfo) -> tzinfo:
    """Infer watch local timezone offset from ``monitoring_info_mesgs`` when present, else ``fallback_tz``."""
    for entry in messages.get("monitoring_info_mesgs") or []:
        if not isinstance(entry, dict):
            continue
        utc_ms = _fit_ts_to_ms(entry.get("timestamp"))
        loc_ms = _fit_ts_to_ms(entry.get("local_timestamp"))
        if utc_ms is not None and loc_ms is not None:
            off_min = int(round((loc_ms - utc_ms) / 60_000.0))
            if -840 <= off_min <= 840:
                return timezone(timedelta(minutes=off_min))
    return fallback_tz


def _extract_garmin_model_name(messages: dict[str, list[dict[str, Any]]]) -> str | None:
    """Resolve the Garmin watch/computer product name from ``file_id_mesgs`` or ``device_info_mesgs``."""
    for bucket_key in ("file_id_mesgs", "device_info_mesgs"):
        for entry in messages.get(bucket_key) or []:
            if not isinstance(entry, dict):
                continue
            mfr = str(entry.get("manufacturer") or "garmin").strip().lower()
            prod = entry.get("product_name") or entry.get("garmin_product")
            if prod is not None and mfr in ("garmin", "1", ""):
                text = str(prod).strip()
                if text:
                    return text
    return None


def _match_record_activity_id(
    ts_ms: int,
    activities: list[BioActivityRow],
    fallback_id: str,
) -> str:
    """Match a 1 Hz ``record_mesgs`` timestamp to its enclosing or nearest session ``activity_id``."""
    if not activities:
        return fallback_id
    for act in activities:
        if act.start_ms <= ts_ms <= act.end_ms:
            return act.activity_id
    nearest = min(
        activities,
        key=lambda act: min(abs(ts_ms - act.start_ms), abs(ts_ms - act.end_ms)),
    )
    return nearest.activity_id


def parse_garmin_fit_messages(
    messages: dict[str, list[dict[str, Any]]],
    *,
    source_path: Path,
    source_id: str = "garmin_watch",
    local_tz: tzinfo = timezone.utc,
) -> GarminFitParseResult:
    """Map decoded Garmin FIT message dictionaries into normalized telemetry rows."""
    model_name = _extract_garmin_model_name(messages)
    dev = DeviceRecord(
        device_id=source_id,
        label=f"Garmin ({model_name})" if model_name else "Garmin Watch",
        domain="biometrics",
        vendor="garmin",
        model=model_name,
    )

    activities: list[BioActivityRow] = []
    activity_records: list[BioActivityRecordRow] = []
    samples_by_key: dict[tuple[int, str], BioSampleRow] = {}
    sleep_rows: list[BioSleepRow] = []
    daily_rows: list[BioDailyRow] = []

    def _add_sample(ts_ms: int, metric: str, value: float) -> None:
        """Record a deduplicated biometrics sample row."""
        samples_by_key[(ts_ms, metric)] = BioSampleRow(
            ts_ms=ts_ms,
            source=source_id,
            metric=metric,
            value=round(value, 2),
        )

    sessions = messages.get("session_mesgs") or []
    for idx, sess in enumerate(sessions):
        start_ms = _fit_ts_to_ms(sess.get("start_time"))
        end_ms = _fit_ts_to_ms(sess.get("timestamp"))
        elapsed_s = _clean_float(sess.get("total_elapsed_time"), lo=0.0, hi=1e7, sentinels=())
        if start_ms is None and end_ms is not None and elapsed_s is not None:
            start_ms = end_ms - int(round(elapsed_s * 1000.0))
        if end_ms is None and start_ms is not None and elapsed_s is not None:
            end_ms = start_ms + int(round(elapsed_s * 1000.0))
        if start_ms is None or end_ms is None or end_ms < start_ms:
            continue

        sport = str(sess["sport"]).lower() if sess.get("sport") is not None else "activity"
        sub_sport = str(sess["sub_sport"]).lower() if sess.get("sub_sport") is not None else None
        digest = hashlib.sha1(f"{source_id}|{start_ms}|{sport}|{idx}".encode("utf-8")).hexdigest()[:14]
        act_id = f"fit_{start_ms}_{digest}"

        tot_cal = _clean_float(sess.get("total_calories"), lo=0.0, hi=50000.0, sentinels=(65535.0,))
        rest_cal = _clean_float(sess.get("total_resting_calories"), lo=0.0, hi=20000.0, sentinels=(65535.0,))
        net_cal = max(0, int(round(tot_cal - (rest_cal or 0.0)))) if tot_cal is not None else None

        avg_cad_raw = _clean_float(sess.get("avg_cadence") or sess.get("avg_running_cadence"), lo=1.0, hi=250.0)
        avg_cad_spm = round(avg_cad_raw * 2.0, 1) if avg_cad_raw is not None else None

        activities.append(
            BioActivityRow(
                activity_id=act_id,
                source=source_id,
                start_ms=start_ms,
                end_ms=end_ms,
                sport=sport,
                sub_sport=sub_sport,
                pack_weight_kg=_clean_float(sess.get("pack_weight_kg"), lo=0.0, hi=120.0, sentinels=(65535.0,)),
                distance_m=_clean_float(sess.get("total_distance"), lo=0.0, hi=1e7, sentinels=()),
                ascent_m=_clean_float(sess.get("total_ascent"), lo=0.0, hi=50000.0, sentinels=(65535.0,)),
                descent_m=_clean_float(sess.get("total_descent"), lo=0.0, hi=50000.0, sentinels=(65535.0,)),
                active_kcal=net_cal,
                avg_hr=_clean_uint8(sess.get("avg_heart_rate"), lo=25, hi=245),
                max_hr=_clean_uint8(sess.get("max_heart_rate"), lo=25, hi=250),
                avg_cadence_spm=avg_cad_spm,
                avg_power_w=_clean_float(sess.get("avg_power"), lo=0.0, hi=3000.0, sentinels=(65535.0,)),
                aerobic_te=_clean_float(sess.get("total_training_effect"), lo=0.0, hi=5.0),
                anaerobic_te=_clean_float(sess.get("total_anaerobic_training_effect"), lo=0.0, hi=5.0),
                training_load=_clean_float(sess.get("training_load_peak"), lo=0.0, hi=5000.0, sentinels=(65535.0,)),
            )
        )

    rec_mesgs = messages.get("record_mesgs") or []
    fallback_act_id = f"fit_{hashlib.sha1(f'{source_id}|{source_path.name}'.encode('utf-8')).hexdigest()[:14]}"
    if rec_mesgs:
        for rec in rec_mesgs:
            ts_ms = _fit_ts_to_ms(rec.get("timestamp"))
            if ts_ms is None:
                continue
            lat = _semicircles_to_deg(rec.get("position_lat"), max_abs=90.0)
            lon = _semicircles_to_deg(rec.get("position_long"), max_abs=180.0)
            if lat is None:
                lat = _clean_float(rec.get("lat"), lo=-90.0, hi=90.0, sentinels=(180.0,))
            if lon is None:
                lon = _clean_float(rec.get("lon"), lo=-180.0, hi=180.0, sentinels=())

            hr = _clean_uint8(rec.get("heart_rate"), lo=25, hi=245)
            if hr is not None:
                _add_sample(ts_ms, "hr_bpm", float(hr))

            cad_base = _clean_uint8(rec.get("cadence"), lo=0, hi=250)
            if cad_base is not None:
                frac = _clean_float(rec.get("fractional_cadence"), lo=0.0, hi=1.0, sentinels=(255.0,)) or 0.0
                cad_spm: float | None = round((cad_base + frac) * 2.0, 1)
            else:
                cad_spm = None

            ele_m = _clean_float(
                rec.get("enhanced_altitude", rec.get("altitude")),
                lo=-500.0,
                hi=9500.0,
                sentinels=(65535.0,),
            )
            spd_mps = _clean_float(
                rec.get("enhanced_speed", rec.get("speed")),
                lo=0.0,
                hi=120.0,
                sentinels=(65535.0,),
            )
            pwr_w = _clean_float(rec.get("power"), lo=0.0, hi=3000.0, sentinels=(65535.0,))
            grade_pct = _clean_float(rec.get("grade"), lo=-100.0, hi=100.0, sentinels=(65535.0,))
            temp_c = _clean_float(rec.get("temperature"), lo=-60.0, hi=80.0, sentinels=(127.0, 255.0))
            stam_pct = _clean_float(rec.get("stamina"), lo=0.0, hi=100.0, sentinels=(255.0,))

            act_id_for_rec = _match_record_activity_id(ts_ms, activities, fallback_act_id)
            activity_records.append(
                BioActivityRecordRow(
                    activity_id=act_id_for_rec,
                    ts_ms=ts_ms,
                    lat=lat,
                    lon=lon,
                    ele_m=ele_m,
                    hr_bpm=hr,
                    cadence_spm=cad_spm,
                    speed_mps=spd_mps,
                    power_w=pwr_w,
                    grade_pct=grade_pct,
                    temp_c=temp_c,
                    stamina_pct=stam_pct,
                )
            )

    # Synthesize a parent BioActivityRow when session_mesgs are absent so SQLite FK integrity holds
    if activity_records and not activities:
        rec_ts_all = [r.ts_ms for r in activity_records]
        rec_hrs_all = [r.hr_bpm for r in activity_records if r.hr_bpm is not None]
        activities.append(
            BioActivityRow(
                activity_id=fallback_act_id,
                source=source_id,
                start_ms=min(rec_ts_all),
                end_ms=max(rec_ts_all),
                sport="activity",
                avg_hr=int(round(sum(rec_hrs_all) / len(rec_hrs_all))) if rec_hrs_all else None,
                max_hr=max(rec_hrs_all) if rec_hrs_all else None,
            )
        )

    # Wellness monitoring messages (per-activity_type cumulative step counters + midnight resets)
    mon_mesgs = sorted(
        (m for m in (messages.get("monitoring_mesgs") or []) if _fit_ts_to_ms(m.get("timestamp")) is not None),
        key=lambda m: _fit_ts_to_ms(m.get("timestamp")) or 0,
    )
    has_typed_steps = any(
        str(m.get("activity_type") or "").strip().lower() not in ("", "all")
        for m in mon_mesgs
        if m.get("steps") is not None
    )
    watch_tz = _resolve_watch_local_tz(messages, local_tz)
    prev_mon_by_type: dict[str, tuple[int, int, date]] = {}
    steps_by_span: dict[tuple[int, int], int] = {}

    for mon in mon_mesgs:
        ts_ms = _fit_ts_to_ms(mon.get("timestamp"))
        if ts_ms is None:
            continue
        if mon.get("steps") is not None and not isinstance(mon.get("steps"), bool):
            raw_act_type = str(mon.get("activity_type") or "").strip().lower()
            if not (has_typed_steps and raw_act_type == "all"):
                type_key = raw_act_type or "all"
                cleaned_steps = _clean_float(mon["steps"], lo=0.0, hi=200000.0, sentinels=(65535.0, 4294967295.0))
                cur_steps = int(round(cleaned_steps)) if cleaned_steps is not None else -1
                if cur_steps >= 0:
                    cur_eff_date = (utc_ms_to_dt(ts_ms).astimezone(watch_tz) - timedelta(milliseconds=1)).date()
                    prev_state = prev_mon_by_type.get(type_key)
                    new_high_water = cur_steps
                    if prev_state is not None:
                        prev_ts, prev_steps, prev_eff_date = prev_state
                        if ts_ms > prev_ts and (ts_ms - prev_ts) <= 12 * 3_600_000:
                            if cur_eff_date > prev_eff_date and (cur_eff_date - prev_eff_date).days == 1:
                                mid_dt = datetime(cur_eff_date.year, cur_eff_date.month, cur_eff_date.day, tzinfo=watch_tz)
                                span_start = max(prev_ts, dt_to_utc_ms(mid_dt))
                                delta = cur_steps if ts_ms > span_start else 0
                            elif cur_eff_date == prev_eff_date and (ts_ms - prev_ts) <= 6 * 3_600_000:
                                span_start = prev_ts
                                if cur_steps >= prev_steps:
                                    delta = cur_steps - prev_steps
                                else:
                                    delta = 0
                                    new_high_water = prev_steps
                            else:
                                span_start = prev_ts
                                delta = 0
                            if 0 < delta <= 25000 and ts_ms > span_start:
                                span_k = (span_start, ts_ms)
                                steps_by_span[span_k] = steps_by_span.get(span_k, 0) + delta
                    if prev_state is None or ts_ms >= prev_state[0]:
                        prev_mon_by_type[type_key] = (ts_ms, new_high_water, cur_eff_date)

        hr_mon = _clean_uint8(mon.get("heart_rate"), lo=25, hi=245)
        if hr_mon is not None:
            _add_sample(ts_ms, "hr_bpm", float(hr_mon))
        stress = _clean_float(mon.get("stress"), lo=0.0, hi=100.0, sentinels=(255.0,))
        if stress is not None:
            _add_sample(ts_ms, "stress", stress)
        bb = _clean_float(mon.get("body_battery"), lo=0.0, hi=100.0, sentinels=(127.0, 255.0))
        if bb is not None:
            _add_sample(ts_ms, "body_battery", bb)
        spo2 = _clean_float(mon.get("spo2") or mon.get("pulse_ox"), lo=50.0, hi=100.0, sentinels=(255.0,))
        if spo2 is not None:
            _add_sample(ts_ms, "spo2_pct", spo2)
        resp = _clean_float(mon.get("respiration_rate"), lo=4.0, hi=60.0, sentinels=(255.0, 65535.0))
        if resp is not None:
            _add_sample(ts_ms, "respiration_brpm", resp)

    steps = [
        BioStepRow(start_ms=s0, end_ms=s1, source=source_id, steps=cnt)
        for (s0, s1), cnt in sorted(steps_by_span.items())
    ]

    for hrv in messages.get("hrv_value_mesgs") or []:
        ts_ms = _fit_ts_to_ms(hrv.get("timestamp"))
        val = _clean_float(hrv.get("value"), lo=5.0, hi=300.0, sentinels=(65535.0,))
        if ts_ms is not None and val is not None:
            _add_sample(ts_ms, "hrv_ms", val)

    sleep_evts = sorted(
        (m for m in (messages.get("sleep_level_mesgs") or []) if _fit_ts_to_ms(m.get("timestamp")) is not None),
        key=lambda m: _fit_ts_to_ms(m.get("timestamp")) or 0,
    )
    for idx in range(len(sleep_evts) - 1):
        s0 = _fit_ts_to_ms(sleep_evts[idx].get("timestamp"))
        s1 = _fit_ts_to_ms(sleep_evts[idx + 1].get("timestamp"))
        raw_lvl = str(sleep_evts[idx].get("sleep_level") or "").strip().lower()
        if s0 is None or s1 is None or s1 <= s0 or raw_lvl in ("", "awake", "unmeasurable"):
            continue
        stage = raw_lvl if raw_lvl in ("light", "deep", "rem") else "sleep"
        sleep_rows.append(BioSleepRow(start_ms=s0, end_ms=s1, source=source_id, stage=stage))

    for ds in messages.get("daily_summary_mesgs") or []:
        d_loc = str(ds.get("date_local") or "").strip()
        if not d_loc:
            ts_d = _fit_ts_to_ms(ds.get("timestamp"))
            if ts_d is not None:
                d_loc = utc_ms_to_dt(ts_d).strftime("%Y-%m-%d")
        if not d_loc:
            continue
        daily_rows.append(
            BioDailyRow(
                date_local=d_loc,
                source=source_id,
                resting_hr=_clean_uint8(ds.get("resting_heart_rate"), lo=25, hi=150),
                hrv_avg_ms=_clean_float(ds.get("hrv_avg_ms"), lo=5.0, hi=300.0, sentinels=(65535.0,)),
                hrv_status=str(ds["hrv_status"]) if ds.get("hrv_status") else None,
                sleep_score=_clean_uint8(ds.get("sleep_score"), lo=0, hi=100),
                bb_min=_clean_uint8(ds.get("bb_min"), lo=0, hi=100),
                bb_max=_clean_uint8(ds.get("bb_max"), lo=0, hi=100),
                stress_avg=_clean_uint8(ds.get("stress_avg"), lo=0, hi=100),
                training_readiness=_clean_uint8(ds.get("training_readiness"), lo=0, hi=100),
                vo2_max=_clean_float(ds.get("vo2_max"), lo=10.0, hi=95.0),
                active_kcal=_clean_kcal_int(ds.get("active_kcal"), hi=50000.0),
                bmr_kcal=_clean_kcal_int(ds.get("bmr_kcal"), hi=20000.0),
            )
        )

    sample_list = sorted(samples_by_key.values(), key=lambda s: (s.ts_ms, s.metric))
    all_ts: list[int] = [r.ts_ms for r in activity_records] + [s.ts_ms for s in sample_list]
    for act in activities:
        all_ts.extend((act.start_ms, act.end_ms))
    for st in steps:
        all_ts.extend((st.start_ms, st.end_ms))
    for sl in sleep_rows:
        all_ts.extend((sl.start_ms, sl.end_ms))

    return GarminFitParseResult(
        devices=[dev],
        steps=steps,
        samples=sample_list,
        sleep=sleep_rows,
        activities=activities,
        activity_records=sorted(activity_records, key=lambda r: (r.ts_ms, r.activity_id)),
        daily=daily_rows,
        min_ts_ms=min(all_ts) if all_ts else None,
        max_ts_ms=max(all_ts) if all_ts else None,
    )


def parse_garmin_fit_file(
    path: Path,
    *,
    source_id: str = "garmin_watch",
    local_tz: tzinfo = timezone.utc,
) -> GarminFitParseResult:
    """Decode a binary Garmin ``.fit`` file via ``garmin-fit-sdk`` (loaded lazily)."""
    try:
        from garmin_fit_sdk import Decoder, Stream  # type: ignore[import-not-found]
    except ImportError as exc:  # pragma: no cover
        raise ImportError(
            "Binary Garmin .FIT ingestion requires 'garmin-fit-sdk'. Install it with:\n"
            "  pip install garmin-fit-sdk"
        ) from exc

    stream = Stream.from_file(str(path))
    decoder = Decoder(stream)
    messages, _errors = decoder.read()
    return parse_garmin_fit_messages(messages, source_path=path, source_id=source_id, local_tz=local_tz)


def export_garmin_track_to_gpx(
    parsed: GarminFitParseResult,
    out_dir: Path,
    local_tz: tzinfo = timezone.utc,
) -> Path | None:
    """Serialize GPS-bearing ``activity_records`` into GPX 1.1 with one ``<trkseg>`` per session."""
    by_act: dict[str, list[BioActivityRecordRow]] = {}
    for rec in parsed.activity_records:
        if rec.lat is not None and rec.lon is not None:
            by_act.setdefault(rec.activity_id, []).append(rec)

    ordered_groups = sorted(
        (grp for grp in by_act.values() if len(grp) >= 2),
        key=lambda grp: grp[0].ts_ms,
    )
    if not ordered_groups:
        return None

    import gpxpy.gpx

    first_act_id = ordered_groups[0][0].activity_id
    act_by_id = {a.activity_id: a for a in parsed.activities}
    first_act = act_by_id.get(first_act_id) or (parsed.activities[0] if parsed.activities else None)
    sport = "activity"
    if first_act is not None and first_act.sport:
        sport = re.sub(r"[^a-z0-9]+", "-", first_act.sport.lower()).strip("-") or "activity"

    first_local = utc_ms_to_dt(ordered_groups[0][0].ts_ms).astimezone(local_tz)
    compact_date = first_local.strftime("%Y%m%d")
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"garmin-{compact_date}-{sport}.gpx"
    if out_path.exists():
        t_tok = first_local.strftime("%H%M")
        out_path = out_dir / f"garmin-{compact_date}-{t_tok}-{sport}.gpx"

    gpx = gpxpy.gpx.GPX()
    gpx.creator = "Garmin Watch (cairn-log FIT export)"
    gpx.name = f"{first_local:%Y-%m-%d} Garmin {sport.title()}"
    trk = gpxpy.gpx.GPXTrack(name=gpx.name)
    prev_dt: datetime | None = None
    for grp in ordered_groups:
        seg = gpxpy.gpx.GPXTrackSegment()
        for rec in grp:
            dt_u = utc_ms_to_dt(rec.ts_ms)
            if prev_dt is not None and dt_u <= prev_dt:
                dt_u = prev_dt + timedelta(milliseconds=10)
            prev_dt = dt_u
            seg.points.append(
                gpxpy.gpx.GPXTrackPoint(
                    latitude=round(float(rec.lat), 7),
                    longitude=round(float(rec.lon), 7),
                    elevation=round(float(rec.ele_m), 2) if rec.ele_m is not None else None,
                    time=dt_u,
                )
            )
        trk.segments.append(seg)
    gpx.tracks.append(trk)
    out_path.write_text(gpx.to_xml(version="1.1"), encoding="utf-8")
    return out_path
