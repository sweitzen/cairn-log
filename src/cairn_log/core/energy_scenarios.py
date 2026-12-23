"""
cairn-log :: Counterfactual Energy Scenarios & Sensitivity Sweeps
=================================================================

Pure standard-library scenario overlay, multi-scenario comparison, and 1-D
parameter sensitivity sweep engine built on top of ``core/energy.py``:
  - Expands named ``scenarios:`` blocks (including ``extends:`` inheritance)
    from ``trips/<slug>/fuel_log.yml`` alongside ad-hoc ``--what-if`` overrides.
  - Propagates coupled physical feedback loops (re-summed carried food mass,
    retained packaging trash, water-mix deductions, pack-weight LCDA load
    ratios, and Thermic Effect of Food).
  - Evaluates 1-D numeric sensitivity sweeps (``base_weight_lb``,
    ``terrain_factor``, ``body_weight_lb``, ``initial_water_l``,
    ``intake_scale``, ``tef_fraction``, ``food_container_lb``) and renders
    Markdown comparison and slope tables.

Strictly decoupled from ``pipeline/``, ``terrain/``, ``sqlite3``, and
``matplotlib``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from cairn_log.config import CairnConfig
from cairn_log.core.biometrics import TripBiometricsReport, analyze_trip_biometrics
from cairn_log.core.energy import (
    G_PER_LB,
    AthleteProfile,
    DayFuelPlan,
    FuelLogSpec,
    IntakeEvent,
    TripEnergyReport,
    analyze_trip_energy,
    load_fuel_log,
    parse_intake_entries,
    parse_pack_event_entries,
    parse_water_entries,
)
from cairn_log.core.gpx_io import load_gpx_dir_resolved


@dataclass(frozen=True)
class ScenarioResult:
    """Evaluated baseline or counterfactual scenario report for comparison."""

    key: str
    label: str
    is_baseline: bool
    report: TripEnergyReport
    summary_note: str = ""


@dataclass(frozen=True)
class SweepPoint:
    """Single parameter value and resulting energy report inside a numeric sweep."""

    param_name: str
    param_value: float
    report: TripEnergyReport


@dataclass(frozen=True)
class SweepResult:
    """Complete one-dimensional parameter sensitivity sweep result."""

    param_name: str
    param_unit: str
    baseline_value: float | None
    points: tuple[SweepPoint, ...]
    scenario_label: str = "Baseline"


SWEEP_PARAM_SPECS: dict[str, tuple[str, str]] = {
    "base_weight_lb": ("Base Pack Weight", "lb"),
    "food_container_lb": ("Food Container Weight", "lb"),
    "body_weight_lb": ("Body Weight", "lb"),
    "terrain_factor": ("Terrain Factor (η)", ""),
    "initial_water_l": ("Initial Water Carry", "L"),
    "intake_scale": ("Carried Intake Scale", "×"),
    "tef_fraction": ("TEF Fraction", ""),
}

_SWEEP_PARAM_ALIASES: dict[str, str] = {
    "base_weight": "base_weight_lb",
    "base_lb": "base_weight_lb",
    "body_weight": "body_weight_lb",
    "body_lb": "body_weight_lb",
    "eta": "terrain_factor",
    "terrain": "terrain_factor",
    "water": "initial_water_l",
    "initial_water": "initial_water_l",
    "intake": "intake_scale",
    "scale_intake": "intake_scale",
    "tef": "tef_fraction",
}


def format_param_with_unit(pretty: str, unit: str) -> str:
    """Format a display parameter title with an optional parenthesized unit."""
    return f"{pretty} ({unit})" if unit else pretty


def _merge_scenario_dicts(parent: dict[str, Any], child: dict[str, Any]) -> dict[str, Any]:
    """Deep-merge a child scenario patch onto a resolved parent scenario mapping."""
    out = dict(parent)
    for k, v in child.items():
        if k == "extends":
            continue
        if k in ("athlete", "pack", "intake_rules") and isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = {**out[k], **v}
        elif k == "drop_pack_events" and isinstance(v, list) and isinstance(out.get(k), list):
            out[k] = list(dict.fromkeys([*out[k], *v]))
        elif k == "days" and isinstance(v, dict) and isinstance(out.get(k), dict):
            merged_days = {dk: dict(dv) for dk, dv in out[k].items() if isinstance(dv, dict)}
            for dk, dv in v.items():
                if not isinstance(dv, dict):
                    continue
                if dk in merged_days:
                    prev = dict(merged_days[dk])
                    for sub_k, sub_v in dv.items():
                        if sub_k in ("add_intake", "add_water", "add_pack_events") and isinstance(sub_v, list):
                            prev[sub_k] = [*(prev.get(sub_k) or []), *sub_v]
                        else:
                            prev[sub_k] = sub_v
                    merged_days[dk] = prev
                else:
                    merged_days[dk] = dict(dv)
            out[k] = merged_days
        else:
            out[k] = v
    return out


def resolve_named_scenario_dict(
    spec: FuelLogSpec,
    scenario_name: str,
    _seen: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Resolve a named scenario in ``spec.scenarios``, expanding any ``extends:`` chain."""
    key = scenario_name.strip()
    if key not in spec.scenarios:
        avail = ", ".join(sorted(spec.scenarios.keys())) or "<none>"
        raise ValueError(f"Unknown scenario {key!r} in {spec.fuel_log_path}. Available scenarios: {avail}")
    if key in _seen:
        cycle = " -> ".join([*_seen, key])
        raise ValueError(f"Circular scenario `extends:` chain detected: {cycle}")

    raw = spec.scenarios[key]
    parent_name = raw.get("extends")
    if parent_name:
        parent_resolved = resolve_named_scenario_dict(spec, str(parent_name), _seen=(*_seen, key))
        return _merge_scenario_dicts(parent_resolved, raw)
    return dict(raw)


def _scale_intake_event(ev: IntakeEvent, factor: float) -> IntakeEvent:
    """Return a copy of ``ev`` with quantity, mass, calories, and macros scaled by ``factor``."""
    return replace(
        ev,
        qty=ev.qty * factor,
        gross_g=ev.gross_g * factor,
        net_g=ev.net_g * factor,
        packaging_g=ev.packaging_g * factor,
        kcal=ev.kcal * factor,
        carbs_g=ev.carbs_g * factor,
        fat_g=ev.fat_g * factor,
        protein_g=ev.protein_g * factor,
        sodium_mg=ev.sodium_mg * factor,
        caffeine_mg=ev.caffeine_mg * factor,
        water_mix_ml=ev.water_mix_ml * factor,
        boils=ev.boils * factor,
    )


def apply_scenario_to_spec(
    spec: FuelLogSpec,
    cfg: CairnConfig,
    scenario_dict: dict[str, Any] | None = None,
    cli_overrides: dict[str, Any] | None = None,
) -> tuple[FuelLogSpec, float | None]:
    """Apply a named scenario dict and/or CLI overrides to ``spec`` non-destructively.

    Returns ``(modified_spec, tef_fraction_override)``. Automatically recalculates
    ``computed_initial_food_gross_lb`` whenever carried food inventory changes
    unless an explicit numeric ``pack.initial_food_gross_lb`` is set.
    """
    sc = dict(scenario_dict or {})
    cli = dict(cli_overrides or {})
    local_tz = cfg.trip.tz
    src_lbl = f"{spec.fuel_log_path} [scenario]"

    # 1. Athlete overrides
    ath = spec.athlete
    ath_patch = dict(sc.get("athlete") or {}) if isinstance(sc.get("athlete"), dict) else {}
    if cli.get("body_weight_lb") is not None:
        ath_patch["body_weight_lb"] = float(cli["body_weight_lb"])
    if ath_patch:
        rmr_val = ath_patch["rmr_kcal_day"] if "rmr_kcal_day" in ath_patch else ath.rmr_kcal_day
        ath = AthleteProfile(
            body_weight_lb=float(ath_patch.get("body_weight_lb", ath.body_weight_lb)),
            height_in=float(ath_patch.get("height_in", ath.height_in)),
            age=int(ath_patch.get("age", ath.age)),
            sex=str(ath_patch.get("sex", ath.sex)).strip().lower(),
            rmr_kcal_day=float(rmr_val) if rmr_val is not None else None,
        )

    # 2. Pack overrides
    pk = spec.pack
    pk_patch = dict(sc.get("pack") or {}) if isinstance(sc.get("pack"), dict) else {}
    if cli.get("base_weight_lb") is not None:
        pk_patch["base_weight_lb"] = float(cli["base_weight_lb"])
    if cli.get("food_container_lb") is not None:
        pk_patch["food_container_lb"] = float(cli["food_container_lb"])
    if cli.get("initial_water_l") is not None:
        pk_patch["initial_water_l"] = float(cli["initial_water_l"])
    uniform_terrain_factor: float | None = None
    if cli.get("terrain_factor") is not None:
        uniform_terrain_factor = max(0.5, float(cli["terrain_factor"]))
        pk_patch["default_terrain_factor"] = uniform_terrain_factor
    elif "terrain_factor" in sc and sc["terrain_factor"] is not None:
        uniform_terrain_factor = max(0.5, float(sc["terrain_factor"]))
        pk_patch["default_terrain_factor"] = uniform_terrain_factor

    explicit_init_food_set = "initial_food_gross_lb" in pk_patch
    explicit_init_food_val = (
        float(pk_patch["initial_food_gross_lb"])
        if (explicit_init_food_set and pk_patch["initial_food_gross_lb"] is not None)
        else None
    )

    if pk_patch:
        pk = replace(
            pk,
            base_weight_lb=max(0.0, float(pk_patch.get("base_weight_lb", pk.base_weight_lb))),
            food_container_lb=max(0.0, float(pk_patch.get("food_container_lb", pk.food_container_lb))),
            stove_fuel_start_g=max(0.0, float(pk_patch.get("stove_fuel_start_g", pk.stove_fuel_start_g))),
            stove_fuel_g_per_boil=max(0.0, float(pk_patch.get("stove_fuel_g_per_boil", pk.stove_fuel_g_per_boil))),
            initial_water_l=max(0.0, float(pk_patch.get("initial_water_l", pk.initial_water_l))),
            max_water_capacity_l=max(0.5, float(pk_patch.get("max_water_capacity_l", pk.max_water_capacity_l))),
            default_terrain_factor=max(0.5, float(pk_patch.get("default_terrain_factor", pk.default_terrain_factor))),
            rest_pack_off=bool(pk_patch.get("rest_pack_off", pk.rest_pack_off)),
            initial_food_gross_lb=explicit_init_food_val if explicit_init_food_set else pk.initial_food_gross_lb,
            leftover_food_gross_lb=max(0.0, float(pk_patch.get("leftover_food_gross_lb", pk.leftover_food_gross_lb))),
            drink_l_per_hr_trail=(
                float(pk_patch["drink_l_per_hr_trail"])
                if "drink_l_per_hr_trail" in pk_patch and pk_patch["drink_l_per_hr_trail"] is not None
                else pk.drink_l_per_hr_trail
            ),
            drink_l_per_hr_camp=(
                float(pk_patch["drink_l_per_hr_camp"])
                if "drink_l_per_hr_camp" in pk_patch and pk_patch["drink_l_per_hr_camp"] is not None
                else pk.drink_l_per_hr_camp
            ),
        )

    # 3. Intake rules & pack-event drops
    rules = dict(sc.get("intake_rules") or {}) if isinstance(sc.get("intake_rules"), dict) else {}
    keep_items_raw = cli.get("keep_items") if cli.get("keep_items") else rules.get("keep_items")
    drop_items_raw = list(rules.get("drop_items") or []) + list(cli.get("drop_items") or [])
    keep_items = {str(x).strip() for x in (keep_items_raw or []) if str(x).strip()}
    drop_items = {str(x).strip() for x in drop_items_raw if str(x).strip()}
    keep_off_pack = bool(rules.get("keep_off_pack", True))
    scale_qty = float(rules.get("scale_qty", 1.0) or 1.0)
    if cli.get("intake_scale") is not None:
        scale_qty *= float(cli["intake_scale"])

    drop_pe_kinds = {
        str(x).strip().lower()
        for x in ([*(sc.get("drop_pack_events") or []), *(cli.get("drop_pack_events") or [])])
        if str(x).strip()
    }

    # 4. Per-day overlays
    days_patch = sc.get("days") if isinstance(sc.get("days"), dict) else {}
    all_dates = sorted(set(spec.days.keys()) | {str(k).strip() for k in days_patch.keys()})
    new_days: dict[str, DayFuelPlan] = {}
    food_inventory_modified = bool(keep_items or drop_items or abs(scale_qty - 1.0) > 1e-9)

    for date_str in all_dates:
        base_day = spec.days.get(date_str)
        dp = days_patch.get(date_str) if isinstance(days_patch.get(date_str), dict) else {}

        day_tf = base_day.terrain_factor if base_day is not None else None
        if "terrain_factor" in dp and dp["terrain_factor"] is not None:
            day_tf = float(dp["terrain_factor"])
        if uniform_terrain_factor is not None:
            day_tf = uniform_terrain_factor

        if "intake" in dp and isinstance(dp["intake"], list):
            food_inventory_modified = True
            intake_list = parse_intake_entries(dp["intake"], date_str, spec.catalog, local_tz, src_lbl)
        else:
            intake_list = []
            for ev in (base_day.intake if base_day is not None else ()):
                if not ev.carried:
                    if keep_off_pack:
                        intake_list.append(ev)
                    continue
                if keep_items and (ev.item_key not in keep_items):
                    continue
                if drop_items and (ev.item_key in drop_items):
                    continue
                if abs(scale_qty - 1.0) > 1e-9:
                    intake_list.append(_scale_intake_event(ev, scale_qty))
                else:
                    intake_list.append(ev)

        if isinstance(dp.get("add_intake"), list) and dp["add_intake"]:
            food_inventory_modified = True
            intake_list.extend(parse_intake_entries(dp["add_intake"], date_str, spec.catalog, local_tz, src_lbl))

        if "water" in dp and isinstance(dp["water"], list):
            water_list = parse_water_entries(dp["water"], date_str, local_tz)
        else:
            water_list = list(base_day.water if base_day is not None else ())
        if isinstance(dp.get("add_water"), list) and dp["add_water"]:
            water_list.extend(parse_water_entries(dp["add_water"], date_str, local_tz))

        if "pack_events" in dp and isinstance(dp["pack_events"], list):
            pe_list = parse_pack_event_entries(dp["pack_events"], date_str, local_tz)
        else:
            pe_list = [
                pe
                for pe in (base_day.pack_events if base_day is not None else ())
                if ("all" not in drop_pe_kinds and pe.kind.lower() not in drop_pe_kinds)
            ]
        if isinstance(dp.get("add_pack_events"), list) and dp["add_pack_events"]:
            pe_list.extend(parse_pack_event_entries(dp["add_pack_events"], date_str, local_tz))

        new_days[date_str] = DayFuelPlan(
            date_str=date_str,
            terrain_factor=day_tf,
            intake=tuple(intake_list),
            water=tuple(water_list),
            pack_events=tuple(pe_list),
            notes=str(dp.get("notes") or (base_day.notes if base_day is not None else "")).strip(),
        )

    if explicit_init_food_val is not None:
        computed_food_lb = max(0.0, explicit_init_food_val)
    elif explicit_init_food_set or food_inventory_modified:
        carried_g = sum(ev.gross_g for d in new_days.values() for ev in d.intake if ev.carried)
        computed_food_lb = (carried_g / G_PER_LB) + pk.leftover_food_gross_lb
    else:
        computed_food_lb = spec.computed_initial_food_gross_lb

    tef_override: float | None = None
    if cli.get("tef_fraction") is not None:
        tef_override = max(0.0, min(0.30, float(cli["tef_fraction"])))
    elif "tef_fraction" in sc and sc["tef_fraction"] is not None:
        tef_override = max(0.0, min(0.30, float(sc["tef_fraction"])))

    new_spec = FuelLogSpec(
        fuel_log_path=spec.fuel_log_path,
        athlete_profile_path=spec.athlete_profile_path,
        food_catalog_path=spec.food_catalog_path,
        athlete=ath,
        pack=pk,
        catalog=spec.catalog,
        days=new_days,
        computed_initial_food_gross_lb=computed_food_lb,
        scenarios=spec.scenarios,
    )
    return new_spec, tef_override


def parse_sweep_spec(raw: str) -> tuple[str, list[float]]:
    """Parse ``PARAM=v1,v2,v3`` or ``PARAM=start:stop:step`` into ``(canonical_param, values)``."""
    s = (raw or "").strip()
    if "=" not in s:
        raise ValueError(
            f"Invalid --sweep specification {raw!r}. Expected 'PARAM=v1,v2,v3' or 'PARAM=start:stop:step'."
        )
    raw_param, raw_vals = s.split("=", 1)
    p_key = raw_param.strip().lower()
    p_key = _SWEEP_PARAM_ALIASES.get(p_key, p_key)
    if p_key not in SWEEP_PARAM_SPECS:
        valid = ", ".join(sorted(SWEEP_PARAM_SPECS.keys()))
        raise ValueError(f"Unsupported --sweep parameter {raw_param!r}. Valid parameters: {valid}")

    val_str = raw_vals.strip()
    values: list[float] = []
    if ":" in val_str and "," not in val_str:
        parts = [x.strip() for x in val_str.split(":")]
        if len(parts) != 3:
            raise ValueError(f"Invalid range {val_str!r} in --sweep; expected 'start:stop:step'.")
        start, stop, step = float(parts[0]), float(parts[1]), float(parts[2])
        if step <= 0.0:
            raise ValueError(f"Range step must be positive in --sweep {raw!r}.")
        cur = start
        guard = 0
        while cur <= stop + 1e-9 and guard < 100:
            values.append(round(cur, 6))
            cur += step
            guard += 1
    else:
        for tok in val_str.split(","):
            tok_c = tok.strip()
            if tok_c:
                values.append(float(tok_c))

    if len(values) < 2:
        raise ValueError(f"--sweep requires at least 2 numeric values; got {values!r}.")
    return p_key, values


def run_energy_comparison(
    cfg: CairnConfig,
    scenario_names: Sequence[str] | None = None,
    cli_overrides: dict[str, Any] | None = None,
    gpx_tracks: list[dict[str, Any]] | None = None,
    bio_report: TripBiometricsReport | None = None,
    fuel_log_path: Path | None = None,
    include_tef: bool | None = None,
) -> tuple[ScenarioResult, ...]:
    """Evaluate baseline plus one or more named scenarios and/or an ad-hoc ``--what-if`` overlay."""
    spec = load_fuel_log(cfg, fuel_log_path=fuel_log_path)
    if spec is None:
        raise FileNotFoundError(f"No fuel_log.yml found (checked {fuel_log_path or cfg.paths.fuel_log}).")

    if gpx_tracks is None:
        gpx_tracks = load_gpx_dir_resolved(cfg.paths.gpx_dir, cfg)
    if not gpx_tracks:
        raise FileNotFoundError(f"No GPX tracks found in {cfg.paths.gpx_dir}.")

    if bio_report is None and cfg.biometrics.enabled:
        bio_report = analyze_trip_biometrics(cfg, gpx_tracks=gpx_tracks)

    base_rep = analyze_trip_energy(
        cfg,
        gpx_tracks=gpx_tracks,
        bio_report=bio_report,
        include_tef=include_tef,
        spec_override=spec,
    )
    if base_rep is None:
        raise RuntimeError("Baseline energy analysis returned no data.")

    results: list[ScenarioResult] = [
        ScenarioResult(key="baseline", label="Baseline (Actual)", is_baseline=True, report=base_rep)
    ]

    if scenario_names:
        for name in scenario_names:
            sc_dict = resolve_named_scenario_dict(spec, name)
            mod_spec, tef_ov = apply_scenario_to_spec(spec, cfg, scenario_dict=sc_dict, cli_overrides=cli_overrides)
            rep = analyze_trip_energy(
                cfg,
                gpx_tracks=gpx_tracks,
                bio_report=bio_report,
                include_tef=include_tef,
                spec_override=mod_spec,
                tef_fraction_override=tef_ov,
            )
            if rep is not None:
                lbl = str(sc_dict.get("label") or name).strip()
                results.append(ScenarioResult(key=name, label=lbl, is_baseline=False, report=rep))
    elif cli_overrides:
        mod_spec, tef_ov = apply_scenario_to_spec(spec, cfg, scenario_dict=None, cli_overrides=cli_overrides)
        rep = analyze_trip_energy(
            cfg,
            gpx_tracks=gpx_tracks,
            bio_report=bio_report,
            include_tef=include_tef,
            spec_override=mod_spec,
            tef_fraction_override=tef_ov,
        )
        if rep is not None:
            desc_bits = [f"{k}={v}" for k, v in cli_overrides.items() if v is not None]
            lbl = "What-If (" + ", ".join(desc_bits[:3]) + (")" if len(desc_bits) <= 3 else ", ...)")
            results.append(ScenarioResult(key="what_if", label=lbl, is_baseline=False, report=rep))

    return tuple(results)


def run_energy_sweep(
    cfg: CairnConfig,
    sweep_spec: str,
    base_scenario_name: str | None = None,
    cli_overrides: dict[str, Any] | None = None,
    gpx_tracks: list[dict[str, Any]] | None = None,
    bio_report: TripBiometricsReport | None = None,
    fuel_log_path: Path | None = None,
    include_tef: bool | None = None,
) -> SweepResult:
    """Evaluate a 1-D numeric parameter sensitivity sweep across the trip's GPX tracks."""
    param_name, values = parse_sweep_spec(sweep_spec)
    _pretty, unit = SWEEP_PARAM_SPECS[param_name]

    spec = load_fuel_log(cfg, fuel_log_path=fuel_log_path)
    if spec is None:
        raise FileNotFoundError(f"No fuel_log.yml found (checked {fuel_log_path or cfg.paths.fuel_log}).")

    if gpx_tracks is None:
        gpx_tracks = load_gpx_dir_resolved(cfg.paths.gpx_dir, cfg)
    if not gpx_tracks:
        raise FileNotFoundError(f"No GPX tracks found in {cfg.paths.gpx_dir}.")

    if bio_report is None and cfg.biometrics.enabled:
        bio_report = analyze_trip_biometrics(cfg, gpx_tracks=gpx_tracks)

    sc_dict: dict[str, Any] | None = None
    sc_label = "Baseline"
    if base_scenario_name:
        sc_dict = resolve_named_scenario_dict(spec, base_scenario_name)
        sc_label = str(sc_dict.get("label") or base_scenario_name).strip()

    anchor_spec, anchor_tef = apply_scenario_to_spec(spec, cfg, scenario_dict=sc_dict, cli_overrides=cli_overrides)
    anchor_rep = analyze_trip_energy(
        cfg,
        gpx_tracks=gpx_tracks,
        bio_report=bio_report,
        include_tef=include_tef,
        spec_override=anchor_spec,
        tef_fraction_override=anchor_tef,
    )

    eff_eta = anchor_spec.pack.default_terrain_factor
    if anchor_rep is not None and anchor_rep.days:
        tot_mov = sum(d.moving_min for d in anchor_rep.days)
        if tot_mov > 0.0:
            eff_eta = round(sum(d.terrain_factor * d.moving_min for d in anchor_rep.days) / tot_mov, 3)

    baseline_val_map: dict[str, float | None] = {
        "base_weight_lb": anchor_spec.pack.base_weight_lb,
        "food_container_lb": anchor_spec.pack.food_container_lb,
        "body_weight_lb": anchor_spec.athlete.body_weight_lb,
        "terrain_factor": eff_eta,
        "initial_water_l": anchor_spec.pack.initial_water_l,
        "intake_scale": 1.0,
        "tef_fraction": anchor_tef if anchor_tef is not None else (cfg.energy.tef_fraction if cfg.energy.include_tef else 0.0),
    }

    points: list[SweepPoint] = []
    for val in values:
        ov = dict(cli_overrides or {})
        ov[param_name] = val
        mod_spec, tef_ov = apply_scenario_to_spec(spec, cfg, scenario_dict=sc_dict, cli_overrides=ov)
        rep = analyze_trip_energy(
            cfg,
            gpx_tracks=gpx_tracks,
            bio_report=bio_report,
            include_tef=include_tef,
            spec_override=mod_spec,
            tef_fraction_override=tef_ov,
        )
        if rep is not None:
            points.append(SweepPoint(param_name=param_name, param_value=val, report=rep))

    return SweepResult(
        param_name=param_name,
        param_unit=unit,
        baseline_value=baseline_val_map.get(param_name),
        points=tuple(points),
        scenario_label=sc_label,
    )


def _worst_day_label(report: TripEnergyReport) -> str:
    """Return a compact label identifying the lowest single-day caloric balance."""
    if not report.days:
        return "—"
    worst = min(report.days, key=lambda d: d.net_balance_kcal)
    return f"D{worst.day_num:02d} ({worst.net_balance_kcal:+,.0f})"


def format_scenario_comparison_markdown(results: Sequence[ScenarioResult]) -> str:
    """Render a side-by-side multi-scenario comparison Markdown report."""
    if not results:
        return "# Energy Scenario Comparison\n\nNo scenarios evaluated.\n"

    base = results[0].report
    lines = [
        "# Trip Energy Scenario Comparison",
        "",
        f"- **Fuel Log:** `{base.spec.fuel_log_path}` | **Days:** {len(base.days)} | **Timezone:** {base.tz_label}",
        "",
        "## Trip-Wide Summary",
        "",
        "| Scenario | Start Pack | Peak Pack | Exit Pack | Trail LCDA | TEF | Total TDEE | Δ TDEE | Intake | Trip Net | Δ Net | Worst Day |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |",
    ]
    for sr in results:
        r = sr.report
        dtdee = r.total_tdee_kcal - base.total_tdee_kcal
        dnet = r.total_net_balance_kcal - base.total_net_balance_kcal
        dtdee_s = "—" if sr.is_baseline else f"{dtdee:+,.0f}"
        dnet_s = "—" if sr.is_baseline else f"{dnet:+,.0f}"
        trail_tot = sum(d.trail_moving_kcal + d.trail_rest_kcal for d in r.days)
        lines.append(
            f"| **{sr.label}** | {r.pack_start_lb:.1f} lb | {r.pack_peak_lb:.1f} lb | {r.pack_end_lb:.1f} lb | "
            f"{trail_tot:,.0f} | {r.total_tef_kcal:,.0f} | {r.total_tdee_kcal:,.0f} | {dtdee_s} | "
            f"{r.total_intake_kcal:,.0f} | {r.total_net_balance_kcal:+,.0f} | {dnet_s} | {_worst_day_label(r)} |"
        )

    lines.extend(["", "## Per-Day Net Caloric Balance (kcal)", ""])
    hdr = "| Day | Date | " + " | ".join(sr.label for sr in results) + " |"
    sep = "| ---: | :--- | " + " | ".join("---:" for _ in results) + " |"
    lines.extend([hdr, sep])
    for idx, bd in enumerate(base.days):
        vals = [f"{sr.report.days[idx].net_balance_kcal:+,.0f}" for sr in results]
        lines.append(f"| {bd.day_num:02d} | {bd.date_str} | " + " | ".join(vals) + " |")

    lines.extend(["", "## Per-Day Starting Pack Weight (lb)", ""])
    lines.extend([hdr, sep])
    for idx, bd in enumerate(base.days):
        vals = [f"{sr.report.days[idx].pack_start_lb:.1f} lb" for sr in results]
        lines.append(f"| {bd.day_num:02d} | {bd.date_str} | " + " | ".join(vals) + " |")

    return "\n".join(lines) + "\n"


def format_sweep_markdown(sweep: SweepResult) -> str:
    """Render a 1-D numeric sensitivity sweep Markdown table with linear slope diagnostics."""
    pretty, unit = SWEEP_PARAM_SPECS.get(sweep.param_name, (sweep.param_name, sweep.param_unit))
    unit_s = f" {unit}" if unit else ""
    col_hdr = f"`{sweep.param_name}` ({unit})" if unit else f"`{sweep.param_name}`"
    lines = [
        f"# Trip Energy Sensitivity Sweep: {pretty}",
        "",
        f"- **Parameter:** `{sweep.param_name}`" + (f" ({unit})" if unit else "") + f" | **Anchor Scenario:** {sweep.scenario_label}",
    ]
    if sweep.baseline_value is not None:
        lines.append(f"- **Baseline Value:** {sweep.baseline_value:g}{unit_s}")

    if len(sweep.points) >= 2:
        p0, p1 = sweep.points[0], sweep.points[-1]
        dx = p1.param_value - p0.param_value
        if abs(dx) > 1e-9:
            slope_tdee = (p1.report.total_tdee_kcal - p0.report.total_tdee_kcal) / dx
            slope_trail = (p1.report.total_trail_active_kcal - p0.report.total_trail_active_kcal) / dx
            per_s = f"+1 {unit}" if unit else "+1.0"
            lines.append(
                f"- **Average Sensitivity:** **{slope_tdee:+,.1f} kcal TDEE** "
                f"(**{slope_trail:+,.1f} kcal trail active**) per {per_s} of `{sweep.param_name}`"
            )

    lines.extend([
        "",
        f"| {col_hdr} | Start Pack | Exit Pack | Trail Active | Trail LCDA | TEF | Total TDEE | Intake | Trip Net | Worst Day |",
        "| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |",
    ])
    for pt in sweep.points:
        r = pt.report
        trail_tot = sum(d.trail_moving_kcal + d.trail_rest_kcal for d in r.days)
        lines.append(
            f"| {pt.param_value:g} | {r.pack_start_lb:.1f} lb | {r.pack_end_lb:.1f} lb | "
            f"{r.total_trail_active_kcal:,.0f} | {trail_tot:,.0f} | {r.total_tef_kcal:,.0f} | "
            f"{r.total_tdee_kcal:,.0f} | {r.total_intake_kcal:,.0f} | {r.total_net_balance_kcal:+,.0f} | "
            f"{_worst_day_label(r)} |"
        )
    return "\n".join(lines) + "\n"
