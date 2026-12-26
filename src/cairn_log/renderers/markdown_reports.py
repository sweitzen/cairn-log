"""
cairn-log :: Markdown Report, Manifest & Summary Bundle Renderers
=================================================================

Renders pure ``core/`` reports into structured Markdown documents under ``output/``:
  - ``_weather_log.md``, ``_biometrics_log.md``, ``_energy_log.md``
  - ``_energy_scenarios.md`` & ``_energy_sweep_<param>.md``
  - ``<date>/_review/manifest.md`` (with Weather, Biometrics, Energy & Field Notes)
  - ``_bundles/trip_summary_input.md`` (narrative synthesis prompt bundle)
"""

from __future__ import annotations

from typing import Any

from cairn_log.config import CairnConfig
from cairn_log.core.biometrics import TripBiometricsReport, slice_unit_biometrics_metrics
from cairn_log.core.descriptions import StoryUnitDescription
from cairn_log.core.energy import TripEnergyReport, slice_unit_energy_metrics
from cairn_log.core.energy_scenarios import (
    ParameterSweepReport,
    ScenarioRunResult,
    format_param_with_unit,
)
from cairn_log.core.field_notes import (
    FieldNoteEntry,
    FieldNotesBook,
    ResolvedDayFieldNotes,
    resolve_day_field_notes,
)
from cairn_log.core.gpx_io import format_gpx_provenance
from cairn_log.core.trip_plan import effective_coords
from cairn_log.core.weather import TripWeatherReport, slice_unit_weather_metrics
from cairn_log.domain.time_windows import event_tz_label


def _esc_md_cell(val: object) -> str:
    """Escape Markdown pipe delimiters and line breaks inside a table cell."""
    return " ".join(str(val).splitlines()).replace("|", "\\|").strip()


def format_weather_log_markdown(report: TripWeatherReport) -> str:
    """Render ``output/_weather_log.md`` from a ``TripWeatherReport``."""
    lines = [
        f"# Trip Weather & Microclimate Log — `{report.trip_slug or 'trip'}`",
        "",
        "## Sensor Inventory & Calibration",
    ]
    for src in report.sources:
        lines.append(
            f"- **`{src.device_id}`** ({src.label}): {src.sample_count:,} trip samples (`{src.scope}` / `{src.format}`)"
        )
    cal = report.calibration
    if cal.applied:
        lines.append(
            f"- **Cross-Sensor Calibration ({cal.source}):** `{cal.median_dt_f:+.2f}°F`, "
            f"`{cal.median_drh_pct:+.2f}% RH` ({cal.pair_count:,} baseline pairs)"
        )
    else:
        lines.append(f"- **Cross-Sensor Calibration:** not applied (`{cal.source}`)")

    lines.extend([
        "",
        "## Daily Trail & Full-Day Ambient Summary",
        "",
        "| Day | Date | Route | Trail Temp (°F) | Trail Avg | Trail RH (%) | Max VPD (kPa) | Day Min/Max (°F) |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ])
    for d in report.days:
        lines.append(
            f"| Day {d.day_num:02d} | {d.date_str} | {_esc_md_cell(d.route_title)} | "
            f"{d.trail_min_f:.1f}–{d.trail_max_f:.1f}°F | {d.trail_avg_f:.1f}°F | "
            f"{d.trail_min_rh:.0f}–{d.trail_max_rh:.0f}% | {d.trail_max_vpd_kpa:.2f} | "
            f"{d.day_min_f:.1f} / {d.day_max_f:.1f}°F |"
        )

    spikes = [sp for d in report.days for sp in d.solar_spikes]
    if spikes:
        lines.extend(["", "### Daytime Solar Pack-Lid Spikes Filtered"])
        for sp in spikes:
            sp_tz = event_tz_label(sp.peak_local, report.tz_label)
            lines.append(
                f"- **{sp.date_str} ({sp.peak_local:%H:%M} {sp_tz}):** Sensor `{sp.hot_device.upper()}` "
                f"spiked to **{sp.spike_temp_f:.1f}°F** vs. `{sp.ambient_temp_f:.1f}°F` true ambient "
                f"(`+{sp.excess_f:.1f}°F` over {sp.duration_min} min)"
            )

    if report.nights:
        lines.extend([
            "",
            "## Overnight Camp & Tent Microclimate",
            "",
            "| Night | Evening → Morning | Sensor Placement | Outside Low | Inside Low | Tent ΔT / ΔRH | Dew Spread |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ])
        post_dawn_bullets: list[str] = []
        for n in report.nights:
            in_s = f"{n.inside_low_f:.1f}°F" if n.inside_low_f is not None else "—"
            ben_s = (
                f"{n.warmth_benefit_f:+.1f}°F / {n.rh_excess_pct:+.1f}% RH"
                if (n.warmth_benefit_f is not None and n.rh_excess_pct is not None)
                else "—"
            )
            cond = " (condensation risk)" if n.condensation_risk else ""
            lines.append(
                f"| Night {n.night_num:02d} | {n.date_evening} → {n.date_morning} | {_esc_md_cell(n.role_label)} | "
                f"{n.outside_low_f:.1f}°F ({n.outside_low_local:%H:%M}) | {in_s} | {ben_s} | "
                f"{n.min_dew_spread_f:.1f}°F{cond} |"
            )
            if n.post_dawn_low_f is not None and n.post_dawn_low_local is not None:
                pd_tz = event_tz_label(n.post_dawn_low_local, report.tz_label)
                post_dawn_bullets.append(
                    f"- **Night {n.night_num:02d} Post-Dawn Chill:** Post-dawn shaded camp dropped to "
                    f"**{n.post_dawn_low_f:.1f}°F** at `{n.post_dawn_low_local:%H:%M} {pd_tz}`."
                )
        if post_dawn_bullets:
            lines.extend(["", *post_dawn_bullets])

    return "\n".join(lines) + "\n"


def format_biometrics_log_markdown(report: TripBiometricsReport) -> str:
    """Render ``output/_biometrics_log.md`` from a ``TripBiometricsReport``."""
    srcs = ", ".join(f"`{s}`" for s in report.store.sources) or "`none`"
    lines = [
        f"# Trip Biometrics & Movement Log — `{report.trip_slug or 'trip'}`",
        "",
        f"- **Storage Tier:** `{report.store.scope}`  |  **Resolved Sources:** {srcs}",
        f"- **Trip Step Totals:** **{report.total_trip_steps:,}** total "
        f"({report.total_trail_steps:,} trail + {report.total_camp_steps:,} camp)",
        "",
        "## Daily Movement, Stride & Heart-Rate Summary",
        "",
        "| Day | Date | Route | Total Steps | Trail / Camp | Foot Mi | Stride (ft) | Cadence (spm) | Trail HR (avg / max) |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for d in report.days:
        str_s = f"{d.avg_stride_ft:.2f}" if d.avg_stride_ft is not None else "—"
        cad_s = f"{d.avg_cadence_spm:.1f}" if d.avg_cadence_spm is not None else "—"
        hr_s = (
            f"{d.trail_hr_avg:.0f} / {d.trail_hr_max:.0f} bpm"
            if (d.trail_hr_avg is not None and d.trail_hr_max is not None)
            else "—"
        )
        lines.append(
            f"| Day {d.day_num:02d} | {d.date_str} | {_esc_md_cell(d.route_title)} | {d.total_steps:,} | "
            f"{d.trail_steps:,} / {d.camp_steps:,} | {d.foot_distance_mi:.2f} | {str_s} | {cad_s} | {hr_s} |"
        )

    lines.extend([
        "",
        "## Effective Stride & Cadence by Terrain Grade",
        "",
        "| Terrain Grade Band | Foot Distance (mi) | Moving Steps | Moving Time (min) | Effective Stride (ft) | Cadence (spm) |",
        "| --- | --- | --- | --- | --- | --- |",
    ])
    for b in report.grade_bands:
        st_s = f"{b.stride_ft:.2f}" if b.stride_ft is not None else "—"
        cd_s = f"{b.cadence_spm:.1f}" if b.cadence_spm is not None else "—"
        lines.append(
            f"| {_esc_md_cell(b.label)} | {b.distance_mi:.2f} | {b.steps:,} | {b.moving_min:.1f} | {st_s} | {cd_s} |"
        )

    if report.has_sleep:
        lines.extend([
            "",
            "## Overnight Sleep Architecture",
            "",
            "| Morning Date | Total Sleep | Deep | REM | Light |",
            "| --- | --- | --- | --- | --- |",
        ])
        for d in report.days:
            if d.sleep_total_min > 0:
                lines.append(
                    f"| {d.date_str} | {d.sleep_total_min / 60.0:.1f} h | "
                    f"{d.sleep_deep_min:.0f} m | {d.sleep_rem_min:.0f} m | {d.sleep_light_min:.0f} m |"
                )

    if report.has_cgm:
        lines.extend([
            "",
            "## Continuous Glucose (CGM) Summary",
            "",
            "| Day | Date | Samples | Avg (mg/dL) | Min–Max (mg/dL) | Time in Range (%) | <70 | >180 | >250 | >350 |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        ])
        for d in report.days:
            if d.glucose_sample_count > 0 and d.glucose_avg_mg_dl is not None:
                lines.append(
                    f"| Day {d.day_num:02d} | {d.date_str} | {d.glucose_sample_count} | "
                    f"{d.glucose_avg_mg_dl:.1f} | {d.glucose_min_mg_dl:.0f}–{d.glucose_max_mg_dl:.0f} | "
                    f"{d.glucose_tir_pct:.1f}% | {d.glucose_under_70_count} | {d.glucose_over_180_count} | "
                    f"{d.glucose_over_250_count} | {d.glucose_over_350_count} |"
                )

    return "\n".join(lines) + "\n"


def format_energy_log_markdown(report: TripEnergyReport) -> str:
    """Render ``output/_energy_log.md`` from a ``TripEnergyReport``."""
    ath = report.athlete
    tef_lbl = f"included ({report.tef_fraction * 100:.0f}%)" if report.include_tef else "excluded"
    lines = [
        f"# Trip Metabolic Energy, Fueling & Pack-Weight Log — `{report.trip_slug or 'trip'}`",
        "",
        f"- **Athlete Baseline:** {ath.body_weight_lb:.1f} lb ({ath.body_weight_kg:.1f} kg), "
        f"BMR **{ath.bmr_kcal_day:,.0f} kcal/day**  |  **TEF:** {tef_lbl}",
        f"- **Trip Totals:** TDEE **{report.total_tdee_kcal:,.0f} kcal** "
        f"(Trail active {report.total_trail_active_kcal:,.0f} kcal, Camp active {report.total_camp_active_kcal:,.0f} kcal)  "
        f"|  Intake **{report.total_intake_kcal:,.0f} kcal**  |  Net **{report.total_net_balance_kcal:+,.0f} kcal**",
        f"- **Pack Trajectory:** **{report.pack_start_lb:.2f} lb** start → **{report.pack_end_lb:.2f} lb** finish "
        f"(peak **{report.pack_max_lb:.2f} lb**)",
        "",
        "## Daily Energy Expenditure, Intake & Pack Mass",
        "",
    ]

    garmin_col = " Garmin FIT Burn |" if report.has_garmin else ""
    garmin_sep = " --- |" if report.has_garmin else ""
    lines.append(
        f"| Day | Date | Route | Trail Active |{garmin_col} TDEE | Intake | Net Balance | Pack Start → End |"
    )
    lines.append(f"| --- | --- | --- | --- |{garmin_sep} --- | --- | --- | --- |")
    for d in report.days:
        g_cell = ""
        if report.has_garmin:
            g_cell = f" {d.garmin_active_kcal:,.0f} kcal |" if d.garmin_active_kcal is not None else " — |"
        lines.append(
            f"| Day {d.day_num:02d} | {d.date_str} | {_esc_md_cell(d.route_title)} | {d.trail_active_kcal:,.0f} kcal |{g_cell} "
            f"{d.tdee_kcal:,.0f} kcal | {d.intake_kcal:,.0f} kcal | {d.net_balance_kcal:+,.0f} kcal | "
            f"{d.pack_start_lb:.2f} → {d.pack_end_lb:.2f} lb |"
        )

    lines.extend([
        "",
        "## Daily Macronutrients & End-of-Day Pack Breakdown",
        "",
        "| Day | Date | Carbs (g) | Fat (g) | Protein (g) | Sodium (mg) | Food Rem (lb) | Trash (lb) | Water End (L) |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ])
    for d in report.days:
        lines.append(
            f"| Day {d.day_num:02d} | {d.date_str} | {d.carbs_g:.0f} | {d.fat_g:.0f} | {d.protein_g:.0f} | "
            f"{d.sodium_mg:,.0f} | {d.food_end_lb:.2f} | {d.trash_end_lb:.2f} | {d.water_end_l:.2f} |"
        )

    return "\n".join(lines) + "\n"


def format_scenario_comparison_markdown(results: list[ScenarioRunResult]) -> str:
    """Render side-by-side counterfactual scenario comparison Markdown."""
    lines = [
        "# Counterfactual Energy & Pack-Weight Scenario Comparison",
        "",
        "| Scenario | Pack Start (lb) | Δ Pack | Trail Active (kcal) | TDEE (kcal) | Δ TDEE | Intake (kcal) | Net Balance |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for res in results:
        r = res.report
        d_pk = "—" if res.key == "baseline" else f"{res.delta_pack_start_lb:+.2f} lb"
        d_td = "—" if res.key == "baseline" else f"{res.delta_tdee_kcal:+,.0f} kcal"
        lines.append(
            f"| **{_esc_md_cell(res.label)}** | {r.pack_start_lb:.2f} | {d_pk} | {r.total_trail_active_kcal:,.0f} | "
            f"{r.total_tdee_kcal:,.0f} | {d_td} | {r.total_intake_kcal:,.0f} | {r.total_net_balance_kcal:+,.0f} kcal |"
        )
    return "\n".join(lines) + "\n"


def format_parameter_sweep_markdown(sweep: ParameterSweepReport) -> str:
    """Render 1-D parameter sensitivity curve Markdown."""
    hdr_param = format_param_with_unit(sweep.param_label, sweep.unit)
    u_sfx = f"/{sweep.unit}" if sweep.unit else " per unit"
    lines = [
        f"# Parameter Sensitivity Sweep — {hdr_param}",
        "",
        f"- **Baseline:** `{sweep.baseline_value:g}{' ' + sweep.unit if sweep.unit else ''}` "
        f"(TDEE **{sweep.baseline_tdee_kcal:,.0f} kcal**)",
        f"- **Average Sensitivity:** `{sweep.avg_kcal_per_unit:+.1f} kcal{u_sfx}`",
        "",
        f"| {hdr_param} | Pack Start (lb) | Trail Active (kcal) | Total TDEE (kcal) | Δ vs. Baseline | Net Balance (kcal) |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for pt in sweep.points:
        delta = pt.tdee_kcal - sweep.baseline_tdee_kcal
        lines.append(
            f"| {pt.param_value:g} | {pt.pack_start_lb:.2f} | {pt.trail_active_kcal:,.0f} | "
            f"{pt.tdee_kcal:,.0f} | {delta:+,.0f} kcal | {pt.net_balance_kcal:+,.0f} |"
        )
    return "\n".join(lines) + "\n"


def _format_note_bullet(entry: FieldNoteEntry, gpx_ctx: dict[str, Any] | None, frame_lbl: str | None = None) -> str:
    """Format a single resolved field-note bullet with timestamp, frame, tag, and GPX mile/elevation."""
    badges: list[str] = []
    if entry.time_hhmm:
        badges.append(entry.time_hhmm)
    if frame_lbl:
        badges.append(frame_lbl)
    if gpx_ctx and gpx_ctx.get("cum_mi") is not None:
        ele_bit = f", {gpx_ctx['ele_ft']:,.0f} ft" if gpx_ctx.get("ele_ft") is not None else ""
        badges.append(f"mi {gpx_ctx['cum_mi']:.2f}{ele_bit}")
    for tg in entry.tags:
        badges.append(tg)
    if entry.is_private:
        badges.append("private")
    prefix = f"**[{' | '.join(badges)}]** " if badges else ""
    return f"- {prefix}{entry.text}"


def format_day_manifest_markdown(
    day_plan: dict[str, Any],
    cfg: CairnConfig,
    *,
    weather_rep: TripWeatherReport | None = None,
    bio_rep: TripBiometricsReport | None = None,
    energy_rep: TripEnergyReport | None = None,
    resolved_notes: ResolvedDayFieldNotes | None = None,
) -> str:
    """Render ``output/<date>/_review/manifest.md`` for a single trip day."""
    day_num = day_plan["day_num"]
    date_str = day_plan["date_str"]
    gpx = day_plan["gpx"]
    tz_lbl = cfg.trip.tz_label_for(date_str)

    lines = [
        f"# Day {day_num:02d} Review Manifest — {date_str} ({gpx['route_title']})",
        "",
        f"- **GPX Source:** `{gpx['filename']}` — {format_gpx_provenance(gpx)}",
        f"- **Active Window:** `{gpx['start_local']:%H:%M}–{gpx['end_local']:%H:%M} {tz_lbl}`  |  "
        f"**Distance:** `{gpx['total_mi']:.2f} mi`  |  "
        f"**Elevation:** `{gpx['start_ele_ft']:,.0f} → {gpx['end_ele_ft']:,.0f} ft` "
        f"(`+{gpx['total_gain_ft']:,.0f} / -{gpx['total_loss_ft']:,.0f} ft`)",
        f"- **Story Units:** `{len(day_plan['units'])}` ({day_plan.get('split_source', 'dp')} splits, "
        f"`{len(day_plan['items'])}` total media items)",
    ]

    if weather_rep is not None:
        wx_day = next((d for d in weather_rep.days if d.date_str == date_str), None)
        wx_nights = [n for n in weather_rep.nights if date_str in (n.date_evening, n.date_morning)]
        if wx_day is not None or wx_nights:
            lines.extend(["", "## Weather & Microclimate"])
            if wx_day is not None:
                lines.append(
                    f"- **Trail Ambient:** `{wx_day.trail_min_f:.1f}–{wx_day.trail_max_f:.1f}°F` "
                    f"(avg `{wx_day.trail_avg_f:.1f}°F`, RH `{wx_day.trail_min_rh:.0f}–{wx_day.trail_max_rh:.0f}%`, "
                    f"max VPD `{wx_day.trail_max_vpd_kpa:.2f} kPa`)"
                )
                for sp in wx_day.solar_spikes:
                    lines.append(
                        f"- **Solar Pack-Lid Spike Filtered:** `{sp.spike_temp_f:.1f}°F` on `{sp.hot_device.upper()}` "
                        f"at `{sp.peak_local:%H:%M} {tz_lbl}` (ambient `{sp.ambient_temp_f:.1f}°F`)"
                    )
            for nt in wx_nights:
                lines.append(
                    f"- **Night {nt.night_num:02d} ({nt.date_evening} → {nt.date_morning}):** {nt.role_label}, "
                    f"outside low `{nt.outside_low_f:.1f}°F` at `{nt.outside_low_local:%H:%M} {tz_lbl}`"
                )
                if nt.post_dawn_low_f is not None and nt.post_dawn_low_local is not None:
                    lines.append(
                        f"- **Post-Dawn Chill:** Post-dawn shaded camp reached `{nt.post_dawn_low_f:.1f}°F` "
                        f"at `{nt.post_dawn_low_local:%H:%M} {tz_lbl}`"
                    )

    if bio_rep is not None:
        bio_day = next((d for d in bio_rep.days if d.date_str == date_str), None)
        if bio_day is not None:
            lines.extend(["", "## Biometrics & Movement"])
            str_bit = f", stride `{bio_day.avg_stride_ft:.2f} ft`" if bio_day.avg_stride_ft else ""
            cad_bit = f", cadence `{bio_day.avg_cadence_spm:.1f} spm`" if bio_day.avg_cadence_spm else ""
            lines.append(
                f"- **Steps:** `{bio_day.total_steps:,}` total (`{bio_day.trail_steps:,}` trail + "
                f"`{bio_day.camp_steps:,}` camp{str_bit}{cad_bit})"
            )
            if bio_day.trail_hr_avg is not None and bio_day.trail_hr_max is not None:
                lines.append(f"- **Trail Heart Rate:** avg `{bio_day.trail_hr_avg:.0f} bpm`, max `{bio_day.trail_hr_max:.0f} bpm`")
            if bio_day.glucose_sample_count > 0 and bio_day.glucose_avg_mg_dl is not None:
                lines.append(
                    f"- **Blood Glucose (CGM):** avg `{bio_day.glucose_avg_mg_dl:.0f} mg/dL` "
                    f"(`{bio_day.glucose_min_mg_dl:.0f}–{bio_day.glucose_max_mg_dl:.0f} mg/dL`, "
                    f"TIR `{bio_day.glucose_tir_pct:.1f}%`)"
                )

    if energy_rep is not None:
        en_day = next((d for d in energy_rep.days if d.date_str == date_str), None)
        if en_day is not None:
            lines.extend(["", "## Energy & Pack Weight"])
            lines.append(
                f"- **Daily Burn & Fueling:** TDEE `{en_day.tdee_kcal:,.0f} kcal` "
                f"(trail active `{en_day.trail_active_kcal:,.0f} kcal`), "
                f"intake `{en_day.intake_kcal:,.0f} kcal` (net `{en_day.net_balance_kcal:+,.0f} kcal`)"
            )
            lines.append(
                f"- **Pack Mass:** `{en_day.pack_start_lb:.2f} → {en_day.pack_end_lb:.2f} lb` "
                f"(avg trail `{en_day.pack_avg_trail_lb:.2f} lb`)"
            )

    if resolved_notes is not None:
        has_visible_fn = bool(
            resolved_notes.trip_notes
            or resolved_notes.day_general_notes
            or resolved_notes.unit_notes
            or resolved_notes.gap_notes
            or resolved_notes.omitted_private_count > 0
        )
        if has_visible_fn:
            lines.extend(["", "## Field Notes"])
            if resolved_notes.omitted_private_count > 0:
                lines.append(f"_({resolved_notes.omitted_private_count} `[private]` note(s) omitted by default.)_")
            for tn in resolved_notes.trip_notes:
                lines.append(_format_note_bullet(tn, None))
            for dn, g_ctx in resolved_notes.day_general_notes:
                lines.append(_format_note_bullet(dn, g_ctx))

    for u in day_plan["units"]:
        uid = u["unit_id"]
        if resolved_notes is not None and uid in resolved_notes.gap_notes:
            lines.extend(["", f"### Notes en route to `{uid}`"])
            for gn, g_ctx in resolved_notes.gap_notes[uid]:
                lines.append(_format_note_bullet(gn, g_ctx))

        lines.extend([
            "",
            f"## `{uid}` ({u['count']} items | {u['time_start']:%H:%M}–{u['time_end']:%H:%M} {tz_lbl} | "
            f"mi {u['mile_start']:.2f}–{u['mile_end']:.2f})",
        ])
        if u.get("nearest_waypoint"):
            lines.append(f"- **Nearest Landmark:** {u['nearest_waypoint']}")

        wx_cue = slice_unit_weather_metrics(weather_rep, date_str, u["ts_start"], u["ts_end"])
        if wx_cue is not None:
            pd_sfx = f"; {wx_cue['post_dawn_note']}" if wx_cue["post_dawn_note"] else ""
            lines.append(
                f"- **Weather Cue:** `{wx_cue['t_start_f']:.1f} → {wx_cue['t_end_f']:.1f}°F` "
                f"(RH `{wx_cue['rh_avg_pct']:.0f}%`, max VPD `{wx_cue['vpd_max_kpa']:.2f} kPa`{pd_sfx})"
            )

        bio_cue = slice_unit_biometrics_metrics(
            bio_rep, u["ts_start"], u["ts_end"], max(0.0, u["mile_end"] - u["mile_start"])
        )
        if bio_cue is not None:
            parts_b = [f"`{bio_cue['steps']:,}` steps"]
            if bio_cue["cadence_spm"] is not None:
                parts_b.append(f"`{bio_cue['cadence_spm']:.1f} spm`")
            if bio_cue["stride_ft"] is not None:
                parts_b.append(f"stride `{bio_cue['stride_ft']:.2f} ft`")
            if bio_cue["hr_avg"] is not None:
                parts_b.append(f"HR `{bio_cue['hr_avg']:.0f} bpm` (max `{bio_cue['hr_max']:.0f}`)")
            if bio_cue["cgm_start"] is not None:
                parts_b.append(f"Blood Glucose (CGM): `{bio_cue['cgm_start']:.0f}→{bio_cue['cgm_end']:.0f} mg/dL`")
            lines.append(f"- **Biometrics Cue:** {', '.join(parts_b)}")

        en_cue = slice_unit_energy_metrics(energy_rep, u["ts_start"], u["ts_end"])
        if en_cue is not None:
            lines.append(
                f"- **Energy Cue:** `~{en_cue['active_kcal']:.0f} kcal` active (`{en_cue['total_kcal']:.0f} kcal` gross), "
                f"pack `{en_cue['pack_start_lb']:.1f} → {en_cue['pack_end_lb']:.1f} lb`"
            )

        if resolved_notes is not None and uid in resolved_notes.unit_notes:
            lines.append("### Unit Field Notes")
            for un, g_ctx, f_lbl in resolved_notes.unit_notes[uid]:
                lines.append(_format_note_bullet(un, g_ctx, f_lbl))

        lines.extend([
            "",
            "| # | Filename | Kind | Local Time | Mile | Elevation | Coords |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ])
        for idx, it in enumerate(u["items"], start=1):
            lat, lon, src = effective_coords(it)
            coord_s = f"{lat:.5f}, {lon:.5f} ({src})" if (lat is not None and lon is not None) else "none"
            ele_s = f"{it['ele_ft']:,.0f} ft" if it.get("ele_ft") is not None else "—"
            kind_s = "GPS" if it.get("is_gps_status") else it["kind"]
            lines.append(
                f"| #{idx:02d} | `{_esc_md_cell(it['filename'])}` | {kind_s} | {it['time_local']:%H:%M:%S} | "
                f"{it.get('cum_mi', 0.0):.2f} | {ele_s} | {coord_s} |"
            )

    return "\n".join(lines) + "\n"


def format_trip_summary_input_markdown(
    cfg: CairnConfig,
    day_plans: list[dict[str, Any]],
    descriptions_by_unit: dict[str, StoryUnitDescription],
    *,
    weather_rep: TripWeatherReport | None = None,
    bio_rep: TripBiometricsReport | None = None,
    energy_rep: TripEnergyReport | None = None,
    notes_book: FieldNotesBook | None = None,
    include_private_notes: bool = False,
) -> str:
    """Render compact ``output/_bundles/trip_summary_input.md`` synthesis bundle."""
    slug = cfg.trip_slug or "trip"
    total_mi = sum(float(dp["gpx"]["total_mi"]) for dp in day_plans)
    lines = [
        f"# Trip Narrative Synthesis Input — `{slug}`",
        "",
        f"- **Days:** `{len(day_plans)}`  |  **Total Distance:** `{total_mi:.2f} mi`",
        "- **Target Summary Files to Author:**",
        "  - `trip_summary.md`",
    ]
    for dp in day_plans:
        lines.append(f"  - `{dp['date_str']}/Day{dp['day_num']:02d}_summary.md`")

    if weather_rep is not None:
        lines.extend(["", "## Weather & Microclimate Summary"])
        for d in weather_rep.days:
            lines.append(
                f"- **Day {d.day_num:02d} ({d.date_str}):** Trail `{d.trail_min_f:.1f}–{d.trail_max_f:.1f}°F`, "
                f"RH `{d.trail_min_rh:.0f}–{d.trail_max_rh:.0f}%`"
            )
        for n in weather_rep.nights:
            lines.append(
                f"- **Night {n.night_num:02d} ({n.date_evening} → {n.date_morning}):** {n.role_label}, "
                f"low `{n.outside_low_f:.1f}°F`"
            )

    if bio_rep is not None:
        lines.extend(["", "## Biometrics & Movement Summary"])
        lines.append(f"- **Trip Steps:** `{bio_rep.total_trip_steps:,}` total")
        for d in bio_rep.days:
            lines.append(f"- **Day {d.day_num:02d} ({d.date_str}):** `{d.total_steps:,}` steps ({d.foot_distance_mi:.2f} foot mi)")

    if energy_rep is not None:
        lines.extend(["", "## Trip Energy, Fueling & Pack-Weight Summary"])
        lines.append(
            f"- **Totals:** TDEE `{energy_rep.total_tdee_kcal:,.0f} kcal`, Intake `{energy_rep.total_intake_kcal:,.0f} kcal`, "
            f"Pack `{energy_rep.pack_start_lb:.2f} → {energy_rep.pack_end_lb:.2f} lb`"
        )

    if notes_book is not None and notes_book.exists:
        pub_trip = [n.text for n in notes_book.trip_notes if include_private_notes or not n.is_private]
        if pub_trip:
            lines.extend(["", "## Trip Field Notes"])
            for txt in pub_trip:
                lines.append(f"- {txt}")

    for dp in day_plans:
        day_num = dp["day_num"]
        date_str = dp["date_str"]
        gpx = dp["gpx"]
        lines.extend([
            "",
            f"## Day {day_num:02d} ({date_str}) — {gpx['route_title']}",
            f"- **Target File:** `{date_str}/Day{day_num:02d}_summary.md`",
            f"- **Route Telemetry:** `{gpx['total_mi']:.2f} mi`, "
            f"`+{gpx['total_gain_ft']:,.0f} / -{gpx['total_loss_ft']:,.0f} ft`",
        ])
        if notes_book is not None and notes_book.exists:
            res_fn = resolve_day_field_notes(
                notes_book, date_str, dp["units"], gpx, cfg.trip.tz, include_private=include_private_notes
            )
            for dn, _ in res_fn.day_general_notes:
                lines.append(f"- **Note:** {dn.text}")
        for u in dp["units"]:
            uid = u["unit_id"]
            desc = descriptions_by_unit.get(uid.lower())
            if desc and desc.story:
                lines.extend(["", f"### `{uid}` — {desc.title or uid}", "", desc.story])

    return "\n".join(lines) + "\n"


def format_alignment_report_markdown(
    slug_label: str,
    day_rows: list[dict[str, Any]],
    outliers: list[dict[str, Any]],
    collisions: dict[str, list[tuple[str, list[Any]]]],
    *,
    outlier_ft: float,
) -> str:
    """Render ``cairn check`` photo-vs-GPX alignment diagnostics as pipe-escaped Markdown."""
    lines: list[str] = [
        f"# Photo-vs-GPX Alignment Check — `{_esc_md_cell(slug_label)}`",
        "",
        "| Date | GPX Track | Media | Geotagged | Median Error (ft) | Max Error (ft) | Outliers | Clock Skew Hint |",
        "|---|---|---:|---:|---:|---:|---:|---|",
    ]

    for row in day_rows:
        d_str = _esc_md_cell(row["date_str"])
        gpx_fn = row.get("gpx_filename")
        if gpx_fn is None:
            lines.append(
                f"| {d_str} | *missing* | {row['media_count']} | {row['geotagged_count']} | — | — | — | — |"
            )
            continue
        med_v = row.get("median_err_ft")
        max_v = row.get("max_err_ft")
        med_s = f"{med_v:,.0f}" if med_v is not None else "—"
        max_s = f"{max_v:,.0f}" if max_v is not None else "—"
        best_off = int(row.get("best_offset_sec", 0))
        best_med = float(row.get("best_median_ft", 0.0))
        skew_s = (
            f"{best_off:+d}s ({best_med:,.0f} ft)"
            if row["geotagged_count"] and abs(best_off) >= 30
            else "0s (aligned)"
        )
        lines.append(
            f"| {d_str} | `{_esc_md_cell(gpx_fn)}` | {row['media_count']} | {row['geotagged_count']} | "
            f"{med_s} | {max_s} | {row['outlier_count']} | {skew_s} |"
        )

    if collisions:
        lines.extend(["", "## Same-Date Filename Collisions", ""])
        for d_str, dups in sorted(collisions.items()):
            for fname, paths in dups:
                joined = ", ".join(_esc_md_cell(p) for p in paths)
                lines.append(f"- `{_esc_md_cell(d_str)}` `{_esc_md_cell(fname)}`: {joined}")

    if outliers:
        lines.extend(["", f"## Spatial Outliers (> {outlier_ft:,.0f} ft)", ""])
        for out in outliers:
            lines.append(
                f"- `{_esc_md_cell(out['date_str'])}` `{_esc_md_cell(out['filename'])}` "
                f"({out['time_local']:%H:%M:%S}): offset **{out['error_ft']:,.0f} ft** "
                f"({out['phase']}, nearest GPX gap {out['nearest_gap_sec']:.0f}s)"
            )

    return "\n".join(lines) + "\n"
