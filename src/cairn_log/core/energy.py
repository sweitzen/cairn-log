"""
cairn-log :: Looney LCDA Metabolic & Keytel Heart-Rate Energy Engine (`energy.py`)
==================================================================================

Integrates GPX terrain kinematics, continuous ``PackStateTimeline`` mass decay,
and optional biometrics (steps, HR, Garmin FIT session calories) via:
  - Looney et al. (2022/2024) Load Carriage Decision Aid (LCDA) walking and
    standing metabolic equations with J-shaped downhill eccentric cost.
  - Rolling-window grade estimation (``min_grade_window_m``) so dense short-step
    GPX tracks preserve true climb slope.
  - Step-corroborated vehicle screening, proportional partial-hour camp rest
    and camp step expenditure, Thermic Effect of Food (TEF), and DST-safe
    UTC-stepped hourly energy ledgers.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cairn_log.config import CairnConfig
from cairn_log.core.biometrics import (
    TripBiometricsReport,
    analyze_trip_biometrics,
    resample_steps_to_bins,
)
from cairn_log.core.gpx_io import load_gpx_dir_resolved
from cairn_log.core.pack_state import (
    AthleteProfile,
    FuelLogModel,
    IntakeEvent,
    PackMassSnapshot,
    PackStateTimeline,
    WaterEvent,
    load_fuel_log_model,
)
from cairn_log.core.telemetry_db import dt_to_utc_ms, utc_ms_to_iso
from cairn_log.domain.constants import RESOLVED_ENERGY_RELPATH
from cairn_log.domain.geo import FT_PER_M, KG_PER_LB
from cairn_log.domain.time_windows import iter_utc_hour_bins, local_day_bounds_utc, parse_local_hhmm
from cairn_log.domain.yaml_io import dump_yaml_text

RESOLVED_ENERGY_SNAPSHOT_FILENAME = "resolved_energy.yml"


def looney_lcda_w_per_kg(
    speed_mps: float,
    grade_pct: float,
    load_ratio: float,
    terrain_factor: float,
    m_rest_w_per_kg: float,
) -> float:
    """Compute gross metabolic rate (W per kg body mass) via Looney LCDA equations."""
    s = max(0.0, float(speed_mps))
    g = float(grade_pct)
    l_bp = max(0.0, float(load_ratio))
    eta = max(0.8, float(terrain_factor))

    load_mult = 1.0 + 1.96 * (l_bp ** 1.36)
    standing_cost = 0.28
    if s < 0.05:
        return m_rest_w_per_kg + standing_cost * load_mult

    phi_g = 1.0 - (1.05 ** (1.0 - (1.1 ** (g + 32.0))))
    walk_cost = eta * (1.78 * (s ** 0.58) + 0.27 * (s ** 4.0) + 0.34 * s * g * phi_g)
    return m_rest_w_per_kg + (standing_cost + max(0.0, walk_cost)) * load_mult


def keytel_hr_kcal_per_min(hr_bpm: float, athlete: AthleteProfile) -> float:
    """Estimate gross energy expenditure (kcal/min) from heart rate via Keytel et al. (2005)."""
    w_kg = athlete.body_weight_kg
    is_female = athlete.sex.strip().lower().startswith("f")
    if is_female:
        kj_min = -20.4022 + 0.4472 * hr_bpm - 0.1263 * w_kg + 0.074 * athlete.age
    else:
        kj_min = -55.0969 + 0.6309 * hr_bpm + 0.1988 * w_kg + 0.2017 * athlete.age
    return max(athlete.bmr_kcal_day / 1440.0, kj_min / 4.184)


@dataclass(frozen=True)
class DayEnergySummary:
    """Daily metabolic burn, intake, macro breakdown, and pack mass trajectory."""

    day_num: int
    date_str: str
    route_title: str
    terrain_factor: float
    distance_mi: float
    trail_hours: float
    vehicle_min: float
    bmr_kcal: float
    trail_active_kcal: float
    camp_active_kcal: float
    tef_kcal: float
    tdee_kcal: float
    intake_kcal: float
    net_balance_kcal: float
    cum_balance_kcal: float
    carbs_g: float
    fat_g: float
    protein_g: float
    sodium_mg: float
    caffeine_mg: float
    pack_start_lb: float
    pack_end_lb: float
    pack_avg_trail_lb: float
    food_end_lb: float
    trash_end_lb: float
    water_end_l: float
    hr_active_kcal: float | None = None
    garmin_active_kcal: float | None = None
    intake_events: list[IntakeEvent] = field(default_factory=list)
    water_events: list[WaterEvent] = field(default_factory=list)


@dataclass(frozen=True)
class HourlyEnergyRow:
    """DST-safe 60-minute UTC-binned metabolic burn, intake, and pack mass breakdown."""

    date_str: str
    hour_start_ms: int
    hour_local: datetime
    phase: str
    trail_rest_kcal: float
    trail_active_kcal: float
    camp_rest_kcal: float
    camp_active_kcal: float
    tef_kcal: float
    total_burn_kcal: float
    intake_kcal: float
    cum_balance_kcal: float
    pack_weight_lb: float
    base_weight_lb: float
    food_rem_lb: float
    trash_lb: float
    water_lb: float


@dataclass
class TripEnergyReport:
    """Complete multi-day metabolic energy, fueling, and pack-weight report."""

    trip_slug: str | None
    tz_label: str
    source_scope: str
    athlete: AthleteProfile
    include_tef: bool
    tef_fraction: float
    has_hr: bool
    has_garmin: bool
    pack_start_lb: float
    pack_end_lb: float
    pack_max_lb: float
    total_trail_active_kcal: float
    total_camp_active_kcal: float
    total_tef_kcal: float
    total_tdee_kcal: float
    total_intake_kcal: float
    total_net_balance_kcal: float
    days: list[DayEnergySummary]
    hourly_rows: list[HourlyEnergyRow]
    timeline: PackStateTimeline
    fuel_model: FuelLogModel
    seg_burns: list[tuple[int, int, float, float]] = field(default_factory=list)

    def evaluate_pack_at(self, ts_sec: float) -> PackMassSnapshot:
        """Evaluate instantaneous ``PackMassSnapshot`` at Unix timestamp ``ts_sec``."""
        return self.timeline.evaluate_at(ts_sec)


def _compute_rolling_grades_pct(
    pts: list[dict[str, Any]],
    min_window_m: float,
    clamp_pct: float,
) -> list[float]:
    """Compute horizontal-window rolling grade (%) so dense short GPX steps preserve climb slope."""
    n = len(pts)
    if n < 2:
        return [0.0] * n

    cum_d = [0.0] * n
    eles_m: list[float | None] = []
    for i, p in enumerate(pts):
        if i > 0:
            cum_d[i] = cum_d[i - 1] + float(p.get("step_dist_m", 0.0))
        ef = p.get("smooth_ele_ft", p.get("ele_ft"))
        eles_m.append((float(ef) / FT_PER_M) if ef is not None else None)

    grades = [0.0]
    lo = 0
    for i in range(1, n):
        while lo + 1 < i and (cum_d[i] - cum_d[lo + 1]) >= min_window_m:
            lo += 1
        span_m = cum_d[i] - cum_d[lo]
        e0, e1 = eles_m[lo], eles_m[i]
        if span_m >= 2.0 and e0 is not None and e1 is not None:
            raw_g = ((e1 - e0) / span_m) * 100.0
            grades.append(max(-clamp_pct, min(clamp_pct, raw_g)))
        else:
            grades.append(0.0)
    return grades


def _prepare_track_points(raw_trk: dict[str, Any], cfg: CairnConfig) -> list[dict[str, Any]]:
    """Ensure ``raw_trk['points']`` carry ``step_dist_m``, ``step_dt_sec``, ``speed_mph``, and ``smooth_ele_ft``."""
    from cairn_log.domain.geo import haversine_m, m_to_mi

    pts = [dict(p) for p in (raw_trk.get("points") or [])]
    if not pts:
        return []
    pts.sort(key=lambda p: p["ts"])
    half = max(1, cfg.telemetry.ele_smooth_window) // 2
    raw_eles = [p.get("smooth_ele_ft", p.get("ele_ft")) for p in pts]
    for i, p in enumerate(pts):
        if p.get("smooth_ele_ft") is None:
            vals = [float(e) for e in raw_eles[max(0, i - half) : min(len(pts), i + half + 1)] if e is not None]
            p["smooth_ele_ft"] = (sum(vals) / len(vals)) if vals else None
        if i == 0:
            p.setdefault("step_dist_m", 0.0)
            p.setdefault("step_dt_sec", 0.0)
            p.setdefault("speed_mph", 0.0)
        else:
            prev = pts[i - 1]
            if "step_dist_m" not in p:
                p["step_dist_m"] = haversine_m(prev["lat"], prev["lon"], p["lat"], p["lon"])
            if "step_dt_sec" not in p:
                p["step_dt_sec"] = max(0.0, float(p["ts"]) - float(prev["ts"]))
            if "speed_mph" not in p:
                dt_s = float(p["step_dt_sec"])
                p["speed_mph"] = (m_to_mi(float(p["step_dist_m"])) / (dt_s / 3600.0)) if dt_s > 0.0 else 0.0
    return pts


def analyze_trip_energy(
    cfg: CairnConfig,
    *,
    gpx_tracks: list[dict[str, Any]] | None = None,
    bio_report: TripBiometricsReport | None = None,
    fuel_model_override: FuelLogModel | None = None,
    include_tef: bool | None = None,
) -> TripEnergyReport | None:
    """Run Looney LCDA metabolic modeling and continuous pack-weight simulation across a trip."""
    if not cfg.energy.enabled:
        return None
    fuel_model = fuel_model_override or load_fuel_log_model(cfg)
    if fuel_model is None:
        return None

    tracks = gpx_tracks if gpx_tracks is not None else load_gpx_dir_resolved(cfg.paths.gpx_dir, cfg)
    if not tracks:
        return None

    bio = bio_report if bio_report is not None else analyze_trip_biometrics(cfg, gpx_tracks=tracks)
    bio_days_by_date = {d.date_str: d for d in bio.days} if bio is not None else {}
    bio_hourly_by_ms = {h.hour_start_ms: h for h in bio.hourly_rows} if bio is not None else {}
    res_steps = bio.resolved_steps if bio is not None else []
    hr_samples = [s for s in bio.resolved_samples if s.metric == "hr_bpm"] if bio is not None else []

    local_tz = cfg.trip.tz
    tracks_by_date: dict[str, dict[str, Any]] = {}
    for trk in tracks:
        d_s = str(trk["date_local"])
        tracks_by_date[d_s] = {**trk, "points": _prepare_track_points(trk, cfg)}

    timeline = PackStateTimeline(fuel_model, tracks_by_date, local_tz)
    ath = fuel_model.athlete
    w_kg = ath.body_weight_kg
    m_rest_w_kg = ath.m_rest_w_per_kg
    rest_kcal_per_ms = (ath.bmr_kcal_day / 86_400_000.0)
    use_tef = cfg.energy.include_tef if include_tef is None else include_tef
    tef_frac = cfg.energy.tef_fraction if use_tef else 0.0

    dates = sorted(tracks_by_date.keys())
    day_summaries: list[DayEnergySummary] = []
    hourly_rows: list[HourlyEnergyRow] = []
    all_seg_burns: list[tuple[int, int, float, float]] = []
    cum_balance = 0.0
    pack_max_lb = 0.0

    for day_num, d_str in enumerate(dates, start=1):
        trk = tracks_by_date[d_str]
        pts = trk["points"]
        plan = fuel_model.days.get(d_str)
        eta = plan.terrain_factor if plan is not None else fuel_model.default_terrain_factor

        d_s_utc, d_e_utc = local_day_bounds_utc(d_str, local_tz)
        d_s_ms, d_e_ms = dt_to_utc_ms(d_s_utc), dt_to_utc_ms(d_e_utc)
        trk_s_ts = float(pts[0]["ts"]) if pts else d_s_utc.timestamp()
        trk_e_ts = float(pts[-1]["ts"]) if pts else d_s_utc.timestamp()
        trk_s_ms = int(round(trk_s_ts * 1000.0))
        trk_e_ms = int(round(trk_e_ts * 1000.0))

        grades = _compute_rolling_grades_pct(pts, cfg.energy.min_grade_window_m, cfg.energy.grade_clamp_pct)
        seg_bins = [
            (int(round(pts[i - 1]["ts"] * 1000.0)), int(round(pts[i]["ts"] * 1000.0)))
            for i in range(1, len(pts))
        ]
        seg_steps = resample_steps_to_bins(res_steps, seg_bins) if (seg_bins and res_steps) else [0.0] * len(seg_bins)

        # Evaluate each GPX segment: (s_ms, e_ms, rest_kcal, active_kcal)
        day_segs: list[tuple[int, int, float, float]] = []
        veh_min = 0.0
        foot_m = 0.0
        trail_pack_weighted = 0.0
        trail_dur_ms = 0

        for idx in range(1, len(pts)):
            s_ms, e_ms = seg_bins[idx - 1]
            if e_ms <= s_ms:
                continue
            dt_sec = (e_ms - s_ms) / 1000.0
            d_m = float(pts[idx].get("step_dist_m", 0.0))
            spd_mps = d_m / dt_sec
            spd_mph = float(pts[idx].get("speed_mph", 0.0))
            st_cnt = seg_steps[idx - 1]
            d_mi = d_m / 1609.344
            steps_per_mi = (st_cnt / d_mi) if d_mi > 1e-4 else (st_cnt * 1000.0)

            is_veh = (
                spd_mph >= cfg.biometrics.vehicle_speed_mph
                and ((not res_steps) or (steps_per_mi <= cfg.biometrics.vehicle_max_steps_per_mi))
            )
            mid_ts = 0.5 * (s_ms + e_ms) / 1000.0
            snap = timeline.evaluate_at(mid_ts)
            pack_lb = snap.total_pack_lb
            pack_max_lb = max(pack_max_lb, pack_lb)

            rest_k = (e_ms - s_ms) * rest_kcal_per_ms
            if is_veh:
                veh_min += dt_sec / 60.0
                act_k = 0.0
            else:
                foot_m += d_m
                trail_pack_weighted += pack_lb * (e_ms - s_ms)
                trail_dur_ms += (e_ms - s_ms)
                is_stopped = spd_mps < 0.08 and ((not res_steps) or (st_cnt / max(0.1, dt_sec / 60.0)) <= 5.0)
                eff_pack_kg = 0.0 if (is_stopped and fuel_model.rest_pack_off) else (pack_lb * KG_PER_LB)
                load_ratio = eff_pack_kg / max(30.0, w_kg)
                gross_w_kg = looney_lcda_w_per_kg(spd_mps, grades[idx], load_ratio, eta, m_rest_w_kg)
                net_w = max(0.0, (gross_w_kg - m_rest_w_kg) * w_kg)
                act_k = (net_w * dt_sec) / 4184.0

            day_segs.append((s_ms, e_ms, rest_k, act_k))
            all_seg_burns.append((s_ms, e_ms, rest_k, act_k))

        # Map day intake events onto UTC milliseconds for hourly ledger + TEF attribution
        intake_by_ms: list[tuple[int, float]] = []
        if plan is not None:
            trail_unspec = [e for e in plan.intake if e.time_hhmm is None and e.phase == "trail"]
            t_idx = 0
            for ev in plan.intake:
                if ev.time_hhmm:
                    ev_ms = dt_to_utc_ms(parse_local_hhmm(d_str, ev.time_hhmm, local_tz))
                elif ev.phase == "pre_hike":
                    ev_ms = max(d_s_ms, trk_s_ms - 1_800_000)
                elif ev.phase == "camp":
                    ev_ms = min(d_e_ms - 1000, trk_e_ms + 3_600_000)
                else:
                    t_idx += 1
                    frac = t_idx / float(len(trail_unspec) + 1)
                    ev_ms = int(round(trk_s_ms + frac * max(60_000, trk_e_ms - trk_s_ms)))
                ev_ms = max(d_s_ms, min(d_e_ms - 1, ev_ms))
                intake_by_ms.append((ev_ms, ev.kcal))

        # Build DST-safe UTC-stepped hourly rows with exact partial-hour trail vs. camp partitioning!
        utc_bins = iter_utc_hour_bins(d_str, local_tz)
        day_bmr_kcal = 0.0
        day_trail_act_kcal = 0.0
        day_camp_act_kcal = 0.0
        day_tef_kcal = 0.0
        day_intake_kcal = 0.0

        for b0_ms, b1_ms, hr_loc in utc_bins:
            bin_dur_ms = max(1, b1_ms - b0_ms)
            # Sum exact overlap of trail segments inside [b0_ms, b1_ms)
            t_rest_k = 0.0
            t_act_k = 0.0
            trail_cov_ms = 0
            for s0, s1, rk, ak in day_segs:
                if s1 <= b0_ms or s0 >= b1_ms:
                    continue
                ov = min(b1_ms, s1) - max(b0_ms, s0)
                if ov > 0:
                    frac = ov / float(s1 - s0)
                    t_rest_k += rk * frac
                    t_act_k += ak * frac
                    trail_cov_ms += ov

            # Camp portion is STRICTLY the non-trail remainder of the hour!
            camp_ms = max(0, bin_dur_ms - trail_cov_ms)
            c_rest_k = camp_ms * rest_kcal_per_ms

            # Camp active steps: pro-rate non-trail steps inside [b0_ms, b1_ms) excluding [trk_s_ms, trk_e_ms]
            camp_sub_bins: list[tuple[int, int]] = []
            if b0_ms < trk_s_ms:
                camp_sub_bins.append((b0_ms, min(b1_ms, trk_s_ms)))
            if b1_ms > trk_e_ms:
                camp_sub_bins.append((max(b0_ms, trk_e_ms), b1_ms))
            if not day_segs:
                camp_sub_bins = [(b0_ms, b1_ms)]
            camp_steps_hr = sum(resample_steps_to_bins(res_steps, camp_sub_bins)) if (res_steps and camp_sub_bins) else 0.0
            c_act_k = camp_steps_hr * cfg.energy.camp_active_kcal_per_step

            hr_intake = sum(kcal for ms_i, kcal in intake_by_ms if b0_ms <= ms_i < b1_ms)
            hr_tef = hr_intake * tef_frac
            hr_burn = t_rest_k + t_act_k + c_rest_k + c_act_k + hr_tef
            cum_balance += hr_intake - hr_burn

            day_bmr_kcal += t_rest_k + c_rest_k
            day_trail_act_kcal += t_act_k
            day_camp_act_kcal += c_act_k
            day_tef_kcal += hr_tef
            day_intake_kcal += hr_intake

            mid_hr_sec = 0.5 * (b0_ms + b1_ms) / 1000.0
            ps = timeline.evaluate_at(mid_hr_sec)
            pack_max_lb = max(pack_max_lb, ps.total_pack_lb)
            bh = bio_hourly_by_ms.get(b0_ms)
            phase_lbl = "trail" if trail_cov_ms > 0 else (bh.phase if bh is not None else "camp")

            hourly_rows.append(
                HourlyEnergyRow(
                    date_str=d_str,
                    hour_start_ms=b0_ms,
                    hour_local=hr_loc,
                    phase=phase_lbl,
                    trail_rest_kcal=round(t_rest_k, 2),
                    trail_active_kcal=round(t_act_k, 2),
                    camp_rest_kcal=round(c_rest_k, 2),
                    camp_active_kcal=round(c_act_k, 2),
                    tef_kcal=round(hr_tef, 2),
                    total_burn_kcal=round(hr_burn, 2),
                    intake_kcal=round(hr_intake, 2),
                    cum_balance_kcal=round(cum_balance, 1),
                    pack_weight_lb=round(ps.total_pack_lb, 2),
                    base_weight_lb=round(ps.base_weight_lb, 2),
                    food_rem_lb=round(ps.food_rem_lb, 2),
                    trash_lb=round(ps.trash_lb, 2),
                    water_lb=round(ps.water_lb, 2),
                )
            )

        # Optional Keytel HR active trail calorie estimate
        day_hrs = [s for s in hr_samples if trk_s_ms <= s.ts_ms <= trk_e_ms]
        hr_act_kcal: float | None = None
        if len(day_hrs) >= 5 and trk_e_ms > trk_s_ms:
            avg_hr = sum(s.value for s in day_hrs) / len(day_hrs)
            dur_min = (trk_e_ms - trk_s_ms) / 60_000.0
            gross_hr_kcal = keytel_hr_kcal_per_min(avg_hr, ath) * dur_min
            hr_act_kcal = round(max(0.0, gross_hr_kcal - (dur_min * ath.bmr_kcal_day / 1440.0)), 1)

        bio_day = bio_days_by_date.get(d_str)
        garmin_kcal = bio_day.garmin_active_kcal if bio_day is not None else None

        ps_start = timeline.evaluate_at(trk_s_ts)
        ps_eod = timeline.evaluate_at((d_e_ms - 1000) / 1000.0)
        avg_pack_trail = (
            (trail_pack_weighted / trail_dur_ms)
            if trail_dur_ms > 0
            else 0.5 * (ps_start.total_pack_lb + ps_eod.total_pack_lb)
        )

        intakes_day = plan.intake if plan is not None else []
        waters_day = plan.water if plan is not None else []
        tdee_day = day_bmr_kcal + day_trail_act_kcal + day_camp_act_kcal + day_tef_kcal

        day_summaries.append(
            DayEnergySummary(
                day_num=day_num,
                date_str=d_str,
                route_title=str(trk.get("route_title") or d_str),
                terrain_factor=eta,
                distance_mi=round(foot_m / 1609.344, 2),
                trail_hours=round(max(0.0, trk_e_ts - trk_s_ts) / 3600.0, 2),
                vehicle_min=round(veh_min, 1),
                bmr_kcal=round(day_bmr_kcal, 1),
                trail_active_kcal=round(day_trail_act_kcal, 1),
                camp_active_kcal=round(day_camp_act_kcal, 1),
                tef_kcal=round(day_tef_kcal, 1),
                tdee_kcal=round(tdee_day, 1),
                intake_kcal=round(day_intake_kcal, 1),
                net_balance_kcal=round(day_intake_kcal - tdee_day, 1),
                cum_balance_kcal=round(cum_balance, 1),
                carbs_g=round(sum(e.carbs_g for e in intakes_day), 1),
                fat_g=round(sum(e.fat_g for e in intakes_day), 1),
                protein_g=round(sum(e.protein_g for e in intakes_day), 1),
                sodium_mg=round(sum(e.sodium_mg for e in intakes_day), 0),
                caffeine_mg=round(sum(e.caffeine_mg for e in intakes_day), 0),
                pack_start_lb=round(ps_start.total_pack_lb, 2),
                pack_end_lb=round(ps_eod.total_pack_lb, 2),
                pack_avg_trail_lb=round(avg_pack_trail, 2),
                food_end_lb=round(ps_eod.food_rem_lb, 2),
                trash_end_lb=round(ps_eod.trash_lb, 2),
                water_end_l=round(ps_eod.water_l, 2),
                hr_active_kcal=hr_act_kcal,
                garmin_active_kcal=garmin_kcal,
                intake_events=intakes_day,
                water_events=waters_day,
            )
        )

    tot_tdee = round(sum(r.total_burn_kcal for r in hourly_rows), 1)
    tot_intake = round(sum(d.intake_kcal for d in day_summaries), 1)
    return TripEnergyReport(
        trip_slug=cfg.trip_slug,
        tz_label=cfg.trip.tz_label,
        source_scope=fuel_model.source_scope,
        athlete=ath,
        include_tef=use_tef,
        tef_fraction=tef_frac,
        has_hr=any(d.hr_active_kcal is not None for d in day_summaries),
        has_garmin=any(d.garmin_active_kcal is not None for d in day_summaries),
        pack_start_lb=day_summaries[0].pack_start_lb,
        pack_end_lb=day_summaries[-1].pack_end_lb,
        pack_max_lb=round(pack_max_lb, 2),
        total_trail_active_kcal=round(sum(d.trail_active_kcal for d in day_summaries), 1),
        total_camp_active_kcal=round(sum(d.camp_active_kcal for d in day_summaries), 1),
        total_tef_kcal=round(sum(d.tef_kcal for d in day_summaries), 1),
        total_tdee_kcal=tot_tdee,
        total_intake_kcal=tot_intake,
        total_net_balance_kcal=round(tot_intake - tot_tdee, 1),
        days=day_summaries,
        hourly_rows=hourly_rows,
        timeline=timeline,
        fuel_model=fuel_model,
        seg_burns=all_seg_burns,
    )


def slice_unit_energy_metrics(
    report: TripEnergyReport | None,
    ts_start: float,
    ts_end: float,
) -> dict[str, Any] | None:
    """Slice active trail burn and instantaneous pack weight across ``[ts_start, ts_end]``."""
    if report is None:
        return None
    s_ms = int(round(ts_start * 1000.0))
    e_ms = int(round(max(ts_start + 60.0, ts_end) * 1000.0))
    act_kcal = 0.0
    rest_kcal = 0.0
    for seg_s, seg_e, rk, ak in report.seg_burns:
        if seg_e <= s_ms or seg_s >= e_ms:
            continue
        ov = min(e_ms, seg_e) - max(s_ms, seg_s)
        if ov > 0:
            frac = ov / float(seg_e - seg_s)
            rest_kcal += rk * frac
            act_kcal += ak * frac

    ps0 = report.evaluate_pack_at(ts_start)
    ps1 = report.evaluate_pack_at(max(ts_start, ts_end))
    return {
        "active_kcal": round(act_kcal, 0),
        "total_kcal": round(act_kcal + rest_kcal, 0),
        "pack_start_lb": round(ps0.total_pack_lb, 1),
        "pack_end_lb": round(ps1.total_pack_lb, 1),
        "water_start_l": round(ps0.water_l, 1),
        "water_end_l": round(ps1.water_l, 1),
    }


def save_resolved_energy_snapshot(
    report: TripEnergyReport,
    out_path: Path | None = None,
    *,
    cfg: CairnConfig | None = None,
) -> Path:
    """Persist standalone NAS energy snapshot to ``trips/<slug>/energy/resolved_energy.yml``."""
    if out_path is None:
        if cfg is not None and cfg.trip_root is not None:
            target = cfg.trip_root / RESOLVED_ENERGY_RELPATH
        elif cfg is not None:
            target = cfg.paths.energy_dir / RESOLVED_ENERGY_SNAPSHOT_FILENAME
        else:
            target = report.fuel_model.source_path.parent / RESOLVED_ENERGY_RELPATH
    else:
        target = out_path

    ath = report.athlete
    cat_dict = {
        k: {
            "label": sp.label,
            "gross_g": sp.gross_g,
            "net_g": sp.net_g,
            "kcal": sp.kcal,
            "carbs_g": sp.carbs_g,
            "fat_g": sp.fat_g,
            "protein_g": sp.protein_g,
            "sodium_mg": sp.sodium_mg,
            "caffeine_mg": sp.caffeine_mg,
            "water_mix_ml": sp.water_mix_ml,
        }
        for k, sp in sorted(report.fuel_model.catalog.items())
    }
    clean_fuel = {k: v for k, v in report.fuel_model.raw_dict.items() if k != "scenarios"}
    payload = {
        "schema_version": 1,
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "athlete": {
            "body_weight_lb": ath.body_weight_lb,
            "height_in": ath.height_in,
            "age": ath.age,
            "sex": ath.sex,
            "rmr_kcal_day": ath.rmr_kcal_day,
            "vo2_max": ath.vo2_max,
        },
        "food_catalog": cat_dict,
        "fuel_log": clean_fuel,
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(dump_yaml_text(payload), encoding="utf-8")
    return target


def export_wide_energy_csv(report: TripEnergyReport, out_path: Path) -> Path:
    """Export hourly metabolic burn, intake, balance, and pack-weight CSV to ``out_path``."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow([
            "timestamp_utc",
            "date_local",
            "hour_local",
            "phase",
            "trail_rest_kcal",
            "trail_active_kcal",
            "camp_rest_kcal",
            "camp_active_kcal",
            "tef_kcal",
            "total_burn_kcal",
            "intake_kcal",
            "cum_balance_kcal",
            "pack_weight_lb",
            "base_weight_lb",
            "food_rem_lb",
            "trash_lb",
            "water_lb",
        ])
        for r in report.hourly_rows:
            writer.writerow([
                utc_ms_to_iso(r.hour_start_ms),
                r.date_str,
                r.hour_local.strftime("%H:%M"),
                r.phase,
                f"{r.trail_rest_kcal:.2f}",
                f"{r.trail_active_kcal:.2f}",
                f"{r.camp_rest_kcal:.2f}",
                f"{r.camp_active_kcal:.2f}",
                f"{r.tef_kcal:.2f}",
                f"{r.total_burn_kcal:.2f}",
                f"{r.intake_kcal:.2f}",
                f"{r.cum_balance_kcal:.1f}",
                f"{r.pack_weight_lb:.2f}",
                f"{r.base_weight_lb:.2f}",
                f"{r.food_rem_lb:.2f}",
                f"{r.trash_lb:.2f}",
                f"{r.water_lb:.2f}",
            ])
    return out_path
