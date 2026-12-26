"""
cairn-log :: Styled Multi-Tab Excel Telemetry Workbook Builder (`excel_workbook.py`)
====================================================================================

Builds ``output/gpx_tracks.xlsx`` via ``openpyxl`` across up to 9 tabs:
  - ``Summary`` + per-day ``DXX_<date>_<route>`` kinematic trackpoint sheets
  - Optional ``Waypoints``
  - Optional ``Weather_Summary`` & ``Weather_Hourly``
  - Optional ``Biometrics_Summary`` & ``Biometrics_Hourly`` (including CGM columns)
  - Optional ``Energy_Summary`` & ``Energy_Hourly`` (including Garmin FIT calories)
"""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any

from cairn_log.config import CairnConfig
from cairn_log.core.biometrics import TripBiometricsReport
from cairn_log.core.energy import TripEnergyReport
from cairn_log.core.gpx_io import format_gpx_provenance
from cairn_log.core.weather import TripWeatherReport
from cairn_log.domain.geo import format_hhmmss
INVALID_SHEET_CHARS_RE = re.compile(r"[:\\/?*\[\]]+")
FORMULA_PREFIXES: tuple[str, ...] = ("=", "+", "-", "@")


def _safe_excel_text(raw: Any) -> str:
    """Neutralize leading spreadsheet formula characters on user-supplied text cells."""
    text = str(raw if raw is not None else "")
    stripped = text.lstrip(" \t\r\n")
    if stripped.startswith(FORMULA_PREFIXES):
        return "'" + text
    return text


def make_sheet_name(prefix: str, raw_title: str, used: set[str] | None = None) -> str:
    """Create a valid, unique ``<= 31`` character Excel worksheet title."""
    cleaned = INVALID_SHEET_CHARS_RE.sub("_", raw_title).strip(" '")
    cleaned = re.sub(r"\s+", "_", cleaned)
    cand = f"{prefix}_{cleaned}"[:31].rstrip("_") or prefix[:31]
    if used is None:
        return cand
    base = cand
    counter = 2
    while cand.lower() in {u.lower() for u in used}:
        sfx = f"_{counter}"
        cand = f"{base[: 31 - len(sfx)]}{sfx}"
        counter += 1
    used.add(cand)
    return cand


def _finalize_sheet(ws: Any, headers: list[str]) -> None:
    """Style header row, freeze ``A2``, enable AutoFilter, and size column widths."""
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    header_fill = PatternFill(start_color="1F3347", end_color="1F3347", fill_type="solid")
    header_font = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
    header_align = Alignment(horizontal="center", vertical="center")
    for col_idx, text in enumerate(headers, start=1):
        cell = ws.cell(row=1, column=col_idx, value=text)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = header_align

    ws.freeze_panes = "A2"
    if ws.max_row >= 1 and len(headers) >= 1:
        last_col = get_column_letter(len(headers))
        ws.auto_filter.ref = f"A1:{last_col}{ws.max_row}"

    for col_idx, hdr in enumerate(headers, start=1):
        col_letter = get_column_letter(col_idx)
        max_len = len(str(hdr))
        for r_idx in range(2, min(ws.max_row + 1, 60)):
            val = ws.cell(row=r_idx, column=col_idx).value
            if val is not None:
                max_len = max(max_len, len(str(val)))
        ws.column_dimensions[col_letter].width = min(38, max(11, max_len + 3))


def build_trip_excel_workbook(
    cfg: CairnConfig,
    gpx_days: list[dict[str, Any]],
    out_path: Path,
    *,
    waypoints: list[dict[str, Any]] = (),
    weather_rep: TripWeatherReport | None = None,
    include_weather_hourly: bool = False,
    bio_rep: TripBiometricsReport | None = None,
    include_bio_hourly: bool = False,
    energy_rep: TripEnergyReport | None = None,
    include_energy_hourly: bool = False,
) -> Path:
    """Build and save the multi-tab telemetry ``.xlsx`` workbook at ``out_path``."""
    from openpyxl import Workbook
    from openpyxl.styles import Font

    body_font = Font(name="Calibri", size=10)
    wb = Workbook()
    try:
        ws_sum = wb.active
        ws_sum.title = "Summary"
        used_names: set[str] = {"Summary"}
        tz_lbl = cfg.trip.tz_label_for_dates([str(g_day["date_local"]) for g_day in gpx_days])

        sum_headers = [
            "Day",
            "Date",
            "Route_Title",
            "GPX_Source",
            f"Start_{tz_lbl}",
            f"End_{tz_lbl}",
            "Elapsed_HHMMSS",
            "Moving_HHMMSS",
            "Distance_2D_mi",
            "Distance_3D_mi",
            "Start_Ele_ft",
            "End_Ele_ft",
            "Min_Ele_ft",
            "Max_Ele_ft",
            "Gain_ft",
            "Loss_ft",
            "Avg_Moving_mph",
            "Points",
        ]
        ws_sum.append(sum_headers)
        for day_num, gpx in enumerate(gpx_days, start=1):
            ws_sum.append([
                f"Day{day_num:02d}",
                gpx["date_local"],
                _safe_excel_text(gpx["route_title"]),
                _safe_excel_text(format_gpx_provenance(gpx)),
                gpx["start_local"].strftime("%H:%M:%S"),
                gpx["end_local"].strftime("%H:%M:%S"),
                format_hhmmss(gpx["elapsed_sec"]),
                format_hhmmss(gpx["moving_sec"]),
                round(float(gpx["total_mi"]), 3),
                round(float(gpx["total_3d_mi"]), 3),
                round(float(gpx["start_ele_ft"]), 1),
                round(float(gpx["end_ele_ft"]), 1),
                round(float(gpx["min_ele_ft"]), 1),
                round(float(gpx["max_ele_ft"]), 1),
                round(float(gpx["total_gain_ft"]), 1),
                round(float(gpx["total_loss_ft"]), 1),
                round(float(gpx["avg_moving_speed_mph"]), 2),
                len(gpx["points"]),
            ])
        _finalize_sheet(ws_sum, sum_headers)

        for day_num, gpx in enumerate(gpx_days, start=1):
            day_tz_lbl = cfg.trip.tz_label_for(str(gpx["date_local"]))
            day_pt_headers = [
                "Index",
                "Time_UTC",
                f"Time_{day_tz_lbl}",
                "Source_Tag",
                "Lat",
                "Lon",
                "Ele_Raw_ft",
                "Ele_Smooth_ft",
                "Cum_Dist_mi",
                "Cum_Gain_ft",
                "Cum_Loss_ft",
                "Speed_mph",
                "Grade_pct",
                "Moving",
            ]
            sh_name = make_sheet_name(f"D{day_num:02d}_{gpx['date_local']}", gpx["route_title"], used_names)
            ws_d = wb.create_sheet(title=sh_name)
            ws_d.append(day_pt_headers)
            for idx, pt in enumerate(gpx["points"], start=1):
                ws_d.append([
                    idx,
                    pt["time_utc"].strftime("%Y-%m-%dT%H:%M:%SZ"),
                    pt["time_local"].strftime("%H:%M:%S"),
                    _safe_excel_text(pt.get("source_tag", gpx["gpx_source_tag"])),
                    round(float(pt["lat"]), 6),
                    round(float(pt["lon"]), 6),
                    round(float(pt["ele_ft"]), 1) if pt.get("ele_ft") is not None else None,
                    round(float(pt["smooth_ele_ft"]), 1) if pt.get("smooth_ele_ft") is not None else None,
                    round(float(pt["cum_mi"]), 4),
                    round(float(pt["cum_gain_ft"]), 1),
                    round(float(pt["cum_loss_ft"]), 1),
                    round(float(pt["speed_mph"]), 2),
                    round(float(pt["grade_pct"]), 1),
                    "Y" if pt.get("is_moving") else "N",
                ])
            _finalize_sheet(ws_d, day_pt_headers)

        if cfg.excel_upload.include_waypoints_sheet and waypoints:
            ws_w = wb.create_sheet(title="Waypoints")
            w_headers = ["Name", "Lat", "Lon", "Ele_ft", "Source"]
            ws_w.append(w_headers)
            for w in waypoints:
                ws_w.append([
                    _safe_excel_text(w.get("name", "")),
                    round(float(w["lat"]), 6),
                    round(float(w["lon"]), 6),
                    round(float(w["ele_ft"]), 1) if w.get("ele_ft") is not None else None,
                    _safe_excel_text(w.get("source", "")),
                ])
            _finalize_sheet(ws_w, w_headers)

        if weather_rep is not None:
            ws_wxs = wb.create_sheet(title="Weather_Summary")
            wxs_h = [
                "Day",
                "Date",
                "Route_Title",
                "Trail_Min_F",
                "Trail_Max_F",
                "Trail_Avg_F",
                "Trail_Min_RH",
                "Trail_Max_RH",
                "Trail_Max_VPD_kPa",
                "Day_Min_F",
                "Day_Max_F",
                "Min_Dew_Spread_F",
            ]
            ws_wxs.append(wxs_h)
            for d in weather_rep.days:
                ws_wxs.append([
                    f"Day{d.day_num:02d}",
                    d.date_str,
                    _safe_excel_text(d.route_title),
                    d.trail_min_f,
                    d.trail_max_f,
                    d.trail_avg_f,
                    d.trail_min_rh,
                    d.trail_max_rh,
                    d.trail_max_vpd_kpa,
                    d.day_min_f,
                    d.day_max_f,
                    d.min_dew_spread_f,
                ])
            _finalize_sheet(ws_wxs, wxs_h)

            if include_weather_hourly and weather_rep.hourly_rows:
                ws_wxh = wb.create_sheet(title="Weather_Hourly")
                wxh_h = ["Date", f"Hour_{tz_lbl}", "Phase", "Ambient_Temp_F", "Ambient_RH_pct", "Dew_Point_F", "VPD_kPa", "Abs_Humidity_gm3"]
                ws_wxh.append(wxh_h)
                for r in weather_rep.hourly_rows:
                    ws_wxh.append([
                        r.date_str,
                        r.hour_local.strftime("%H:%M"),
                        r.phase,
                        r.ambient_temp_f,
                        r.ambient_rh_pct,
                        r.dew_point_f,
                        r.vpd_kpa,
                        r.abs_humidity_gm3,
                    ])
                _finalize_sheet(ws_wxh, wxh_h)

        if bio_rep is not None:
            ws_bs = wb.create_sheet(title="Biometrics_Summary")
            bs_h = [
                "Day",
                "Date",
                "Route_Title",
                "Total_Steps",
                "Trail_Steps",
                "Camp_Steps",
                "Foot_Dist_mi",
                "Avg_Stride_ft",
                "Avg_Cadence_spm",
                "Trail_HR_Avg",
                "Trail_HR_Max",
                "Sleep_Total_min",
            ]
            if bio_rep.has_cgm:
                bs_h.extend(["CGM_Avg_mg_dL", "CGM_Min_mg_dL", "CGM_Max_mg_dL", "CGM_TIR_pct", "CGM_Over_250_pts", "CGM_Over_350_pts"])
            ws_bs.append(bs_h)
            for d in bio_rep.days:
                row_b: list[Any] = [
                    f"Day{d.day_num:02d}",
                    d.date_str,
                    _safe_excel_text(d.route_title),
                    d.total_steps,
                    d.trail_steps,
                    d.camp_steps,
                    d.foot_distance_mi,
                    d.avg_stride_ft,
                    d.avg_cadence_spm,
                    d.trail_hr_avg,
                    d.trail_hr_max,
                    d.sleep_total_min,
                ]
                if bio_rep.has_cgm:
                    row_b.extend([
                        d.glucose_avg_mg_dl,
                        d.glucose_min_mg_dl,
                        d.glucose_max_mg_dl,
                        d.glucose_tir_pct,
                        d.glucose_over_250_count,
                        d.glucose_over_350_count,
                    ])
                ws_bs.append(row_b)
            _finalize_sheet(ws_bs, bs_h)

            if include_bio_hourly and bio_rep.hourly_rows:
                ws_bh = wb.create_sheet(title="Biometrics_Hourly")
                bh_h = ["Date", f"Hour_{tz_lbl}", "Phase", "Steps", "Cadence_spm", "HR_Avg_bpm", "HR_Max_bpm"]
                if bio_rep.has_cgm:
                    bh_h.extend(["CGM_Avg_mg_dL", "CGM_Min_mg_dL", "CGM_Max_mg_dL"])
                ws_bh.append(bh_h)
                for r in bio_rep.hourly_rows:
                    row_bh: list[Any] = [
                        r.date_str,
                        r.hour_local.strftime("%H:%M"),
                        r.phase,
                        r.steps,
                        r.cadence_spm,
                        r.hr_avg_bpm,
                        r.hr_max_bpm,
                    ]
                    if bio_rep.has_cgm:
                        row_bh.extend([r.glucose_avg_mg_dl, r.glucose_min_mg_dl, r.glucose_max_mg_dl])
                    ws_bh.append(row_bh)
                _finalize_sheet(ws_bh, bh_h)

        if energy_rep is not None:
            ws_es = wb.create_sheet(title="Energy_Summary")
            es_h = [
                "Day",
                "Date",
                "Route_Title",
                "Terrain_Factor",
                "BMR_kcal",
                "Trail_Active_kcal",
                "Camp_Active_kcal",
                "TEF_kcal",
                "TDEE_kcal",
                "Intake_kcal",
                "Net_Balance_kcal",
                "Cum_Balance_kcal",
                "Pack_Start_lb",
                "Pack_End_lb",
                "Food_End_lb",
                "Trash_End_lb",
                "Water_End_L",
            ]
            if energy_rep.has_garmin:
                es_h.append("Garmin_FIT_Active_kcal")
            ws_es.append(es_h)
            for d in energy_rep.days:
                row_e: list[Any] = [
                    f"Day{d.day_num:02d}",
                    d.date_str,
                    _safe_excel_text(d.route_title),
                    d.terrain_factor,
                    d.bmr_kcal,
                    d.trail_active_kcal,
                    d.camp_active_kcal,
                    d.tef_kcal,
                    d.tdee_kcal,
                    d.intake_kcal,
                    d.net_balance_kcal,
                    d.cum_balance_kcal,
                    d.pack_start_lb,
                    d.pack_end_lb,
                    d.food_end_lb,
                    d.trash_end_lb,
                    d.water_end_l,
                ]
                if energy_rep.has_garmin:
                    row_e.append(d.garmin_active_kcal)
                ws_es.append(row_e)
            _finalize_sheet(ws_es, es_h)

            if include_energy_hourly and energy_rep.hourly_rows:
                ws_eh = wb.create_sheet(title="Energy_Hourly")
                eh_h = [
                    "Date",
                    f"Hour_{tz_lbl}",
                    "Phase",
                    "Trail_Rest_kcal",
                    "Trail_Active_kcal",
                    "Camp_Rest_kcal",
                    "Camp_Active_kcal",
                    "TEF_kcal",
                    "Total_Burn_kcal",
                    "Intake_kcal",
                    "Cum_Balance_kcal",
                    "Pack_Weight_lb",
                    "Base_Weight_lb",
                    "Food_Rem_lb",
                    "Trash_lb",
                    "Water_lb",
                ]
                ws_eh.append(eh_h)
                for r in energy_rep.hourly_rows:
                    ws_eh.append([
                        r.date_str,
                        r.hour_local.strftime("%H:%M"),
                        r.phase,
                        r.trail_rest_kcal,
                        r.trail_active_kcal,
                        r.camp_rest_kcal,
                        r.camp_active_kcal,
                        r.tef_kcal,
                        r.total_burn_kcal,
                        r.intake_kcal,
                        r.cum_balance_kcal,
                        r.pack_weight_lb,
                        r.base_weight_lb,
                        r.food_rem_lb,
                        r.trash_lb,
                        r.water_lb,
                    ])
                _finalize_sheet(ws_eh, eh_h)

        for sheet in wb.worksheets:
            for row_cells in sheet.iter_rows(min_row=2):
                for cell in row_cells:
                    cell.font = body_font

        out_path.parent.mkdir(parents=True, exist_ok=True)
        wb.save(out_path)
        return out_path
    finally:
        wb.close()
