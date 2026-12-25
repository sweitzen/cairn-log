"""
cairn-log :: Counterfactual Fueling Scenarios & Parameter Sweep Engine
======================================================================

Evaluates named ``scenarios:`` blocks inside ``fuel_log.yml`` (supporting
single-inheritance ``extends:`` chains), ad-hoc CLI ``what-if`` overrides,
side-by-side baseline comparisons, and 1-D parameter sensitivity sweeps across
pack base weight, pack weight delta, athlete body weight, terrain factor (η),
water load, container weight, and ration intake scaling without mutating
canonical trip outputs.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
import math
from pathlib import Path
from typing import Any

from cairn_log.config import CairnConfig
from cairn_log.core.biometrics import analyze_trip_biometrics
from cairn_log.core.energy import TripEnergyReport, analyze_trip_energy
from cairn_log.core.gpx_io import load_gpx_dir_resolved
from cairn_log.core.pack_state import coerce_fuel_bool, load_fuel_log_model, resolve_energy_snapshot_path
from cairn_log.core.day_selectors import select_date_strings
from cairn_log.domain.yaml_io import load_yaml_file

SWEEP_PARAM_ALIASES: dict[str, str] = {
    "base_weight_lb": "base_weight_lb",
    "base_weight": "base_weight_lb",
    "pack_weight_lb": "base_weight_lb",
    "pack_weight": "base_weight_lb",
    "pack_delta_lb": "pack_delta_lb",
    "pack_delta": "pack_delta_lb",
    "body_weight_lb": "body_weight_lb",
    "body_weight": "body_weight_lb",
    "terrain_factor": "terrain_factor",
    "eta": "terrain_factor",
    "initial_water_l": "initial_water_l",
    "water_l": "initial_water_l",
    "water_carry_l": "initial_water_l",
    "water_carry": "initial_water_l",
    "food_container_lb": "food_container_lb",
    "food_container": "food_container_lb",
    "intake_scale": "intake_scale",
    "ration_scale": "intake_scale",
}

SWEEP_PARAM_SPECS: dict[str, tuple[str, str]] = {
    "base_weight_lb": ("Base Pack Weight", "lb"),
    "pack_delta_lb": ("Base Pack Weight Delta", "lb"),
    "body_weight_lb": ("Athlete Body Weight", "lb"),
    "terrain_factor": ("Terrain Factor (η)", ""),
    "initial_water_l": ("Initial Water Load", "L"),
    "food_container_lb": ("Food Container Weight", "lb"),
    "intake_scale": ("Ration Intake Scale", "x"),
}

SCALABLE_ITEM_OVERRIDE_KEYS: tuple[str, ...] = (
    "gross_g",
    "net_g",
    "kcal",
    "carbs_g",
    "fat_g",
    "protein_g",
    "sodium_mg",
    "caffeine_mg",
    "water_mix_ml",
)


def format_param_with_unit(pretty_name: str, unit: str) -> str:
    """Format a sweep parameter title with optional parenthesized unit."""
    return f"{pretty_name} ({unit})" if unit else pretty_name


def parse_sweep_spec(spec: str) -> tuple[str, list[float]]:
    """Parse ``'param=v1,v2,v3'`` or ``'param=start:stop:step'`` into ``(canonical_param, values)``."""
    if "=" not in spec:
        raise ValueError(f"Invalid sweep specification {spec!r}; expected 'param=v1,v2,...' or 'param=start:stop:step'.")
    raw_name, raw_vals = spec.split("=", 1)
    key = SWEEP_PARAM_ALIASES.get(raw_name.strip().lower())
    if key is None:
        valid = ", ".join(sorted(SWEEP_PARAM_SPECS.keys()))
        raise ValueError(f"Unknown sweep parameter {raw_name!r}. Supported parameters: {valid}.")

    val_str = raw_vals.strip()
    values: list[float] = []
    if ":" in val_str:
        parts = [float(p.strip()) for p in val_str.split(":")]
        if len(parts) != 3 or not all(math.isfinite(p) for p in parts) or parts[2] <= 0.0 or parts[1] < parts[0]:
            raise ValueError(f"Invalid sweep range {val_str!r}; expected 'start:stop:step' with step > 0.")
        start, stop, step = parts
        if ((stop - start) / step) > 200.0 + 1e-9:
            raise ValueError(f"Sweep range {val_str!r} exceeds maximum of 200 evaluation points.")
        cur = start
        while cur <= stop + 1e-9:
            values.append(round(cur, 4))
            cur += step
    else:
        raw_list = [float(tok.strip()) for tok in val_str.split(",") if tok.strip()]
        if not all(math.isfinite(v) for v in raw_list):
            raise ValueError(f"Non-finite value in sweep specification {spec!r}.")
        values = [round(v, 4) for v in raw_list]

    unique_sorted = sorted(set(values))
    if len(unique_sorted) < 2 or len(unique_sorted) > 200:
        raise ValueError(f"Parameter sweep {spec!r} requires between 2 and 200 distinct evaluation points.")
    return key, unique_sorted


@dataclass(frozen=True)
class ScenarioRunResult:
    """Single evaluated baseline or counterfactual scenario result."""

    key: str
    label: str
    report: TripEnergyReport
    delta_tdee_kcal: float
    delta_trail_active_kcal: float
    delta_intake_kcal: float
    delta_net_balance_kcal: float
    delta_pack_start_lb: float


@dataclass(frozen=True)
class SweepPointResult:
    """Single evaluated point along a 1-D parameter sensitivity sweep."""

    param_value: float
    tdee_kcal: float
    trail_active_kcal: float
    intake_kcal: float
    net_balance_kcal: float
    pack_start_lb: float
    pack_max_lb: float


@dataclass(frozen=True)
class ParameterSweepReport:
    """Complete 1-D parameter sensitivity curve and average slope metrics."""

    param_key: str
    param_label: str
    unit: str
    baseline_value: float
    baseline_tdee_kcal: float
    points: list[SweepPointResult]
    avg_kcal_per_unit: float


def _load_base_fuel_dict(
    cfg: CairnConfig,
    fuel_log_path: Path | None,
) -> tuple[dict[str, Any], Path]:
    """Load base ``fuel_log.yml`` mapping, falling back to ``resolved_energy.yml`` on standalone NAS archives."""
    target_path = fuel_log_path or cfg.paths.fuel_log
    if target_path.is_file():
        raw_base = load_yaml_file(target_path)
        if not isinstance(raw_base, dict):
            raise ValueError(f"Fuel log {target_path} must be a YAML mapping.")
        return raw_base, target_path

    if fuel_log_path is None:
        snap_path = resolve_energy_snapshot_path(cfg)
        if snap_path is not None:
            loaded_snap = load_yaml_file(snap_path)
            if isinstance(loaded_snap, dict) and isinstance(loaded_snap.get("fuel_log"), dict):
                return copy.deepcopy(loaded_snap["fuel_log"]), snap_path

    raise FileNotFoundError(f"Fuel log not found at {target_path}.")


def _resolve_named_scenario_chain(
    scenarios_map: dict[str, Any],
    name: str,
    seen: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Resolve ``extends:`` inheritance chain for ``name`` from root ancestor to leaf."""
    visited = set(seen or set())
    if name in visited:
        raise ValueError(f"Circular scenario 'extends' inheritance detected at {name!r}.")
    if name not in scenarios_map or not isinstance(scenarios_map[name], dict):
        avail = ", ".join(sorted(scenarios_map.keys())) or "none"
        raise KeyError(f"Unknown scenario {name!r}. Available scenarios in fuel_log.yml: {avail}.")
    visited.add(name)
    cur = scenarios_map[name]
    parent = cur.get("extends")
    if parent:
        return _resolve_named_scenario_chain(scenarios_map, str(parent).strip(), visited) + [cur]
    return [cur]


def apply_scenario_overlay(base_fuel: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    """Apply a single scenario patch dictionary onto a deep copy of ``base_fuel``."""
    out = copy.deepcopy(base_fuel)

    if isinstance(overlay.get("athlete"), dict):
        out.setdefault("athlete", {})
        for k, v in overlay["athlete"].items():
            out["athlete"][k] = v

    if isinstance(overlay.get("pack"), dict):
        out.setdefault("pack", {})
        for k, v in overlay["pack"].items():
            if v is None:
                out["pack"].pop(k, None)
            else:
                out["pack"][k] = v
    if overlay.get("pack_weight_lb") is not None:
        out.setdefault("pack", {})["base_weight_lb"] = float(overlay["pack_weight_lb"])
    if overlay.get("base_weight_lb") is not None:
        out.setdefault("pack", {})["base_weight_lb"] = float(overlay["base_weight_lb"])
    if overlay.get("pack_delta_lb") is not None:
        cur_bw = float(out.get("pack", {}).get("base_weight_lb", 15.0))
        out.setdefault("pack", {})["base_weight_lb"] = max(0.0, cur_bw + float(overlay["pack_delta_lb"]))
    if overlay.get("food_container_lb") is not None:
        out.setdefault("pack", {})["food_container_lb"] = float(overlay["food_container_lb"])
    if overlay.get("water_carry_l") is not None:
        out.setdefault("pack", {})["initial_water_l"] = float(overlay["water_carry_l"])
    if overlay.get("initial_water_l") is not None:
        out.setdefault("pack", {})["initial_water_l"] = float(overlay["initial_water_l"])

    global_tf_override = float(overlay["terrain_factor"]) if overlay.get("terrain_factor") is not None else None
    if global_tf_override is not None:
        out.setdefault("pack", {})["default_terrain_factor"] = global_tf_override

    if overlay.get("body_weight_lb") is not None:
        out.setdefault("athlete", {})["body_weight_lb"] = float(overlay["body_weight_lb"])
    rules = dict(overlay["intake_rules"]) if isinstance(overlay.get("intake_rules"), dict) else {}
    if overlay.get("intake_scale") is not None:
        rules["scale_qty"] = float(overlay["intake_scale"])
    keep_items = {str(x).strip() for x in (rules.get("keep_items") or []) if str(x).strip()}
    drop_items = {str(x).strip() for x in (rules.get("drop_items") or []) if str(x).strip()}
    keep_off_pack = coerce_fuel_bool(rules.get("keep_off_pack"), True)
    scale_qty = float(rules.get("scale_qty", 1.0))
    has_scale = abs(scale_qty - 1.0) > 1e-6

    drop_ev_kinds = {str(k).strip().lower() for k in (overlay.get("drop_pack_events") or []) if str(k).strip()}

    raw_days = out.get("days") if isinstance(out.get("days"), dict) else {}
    ov_days = overlay.get("days") if isinstance(overlay.get("days"), dict) else {}

    for d_key, d_spec in raw_days.items():
        if not isinstance(d_spec, dict):
            continue
        if global_tf_override is not None:
            d_spec["terrain_factor"] = global_tf_override

        if keep_items or drop_items or has_scale:
            filtered_in: list[dict[str, Any]] = []
            for ent in d_spec.get("intake") or []:
                if not isinstance(ent, dict):
                    continue
                it_name = str(ent.get("item") or "").strip()
                is_carried = coerce_fuel_bool(ent.get("carried"), str(ent.get("phase") or "trail") != "pre_hike")
                if keep_items and it_name not in keep_items:
                    if is_carried or not keep_off_pack:
                        continue
                if drop_items and it_name in drop_items:
                    continue
                cloned = dict(ent)
                if has_scale:
                    cloned["qty"] = float(cloned.get("qty", 1.0)) * scale_qty
                    if it_name:
                        for macro_k in SCALABLE_ITEM_OVERRIDE_KEYS:
                            if cloned.get(macro_k) is not None:
                                cloned[macro_k] = float(cloned[macro_k]) * scale_qty
                filtered_in.append(cloned)
            d_spec["intake"] = filtered_in

        if drop_ev_kinds and isinstance(d_spec.get("pack_events"), list):
            d_spec["pack_events"] = [
                pe for pe in d_spec["pack_events"]
                if isinstance(pe, dict) and str(pe.get("kind") or "").strip().lower() not in drop_ev_kinds
            ]

        day_patch = ov_days.get(d_key)
        if isinstance(day_patch, dict):
            if "terrain_factor" in day_patch:
                d_spec["terrain_factor"] = day_patch["terrain_factor"]
            if isinstance(day_patch.get("replace_intake"), list):
                d_spec["intake"] = copy.deepcopy(day_patch["replace_intake"])
            if isinstance(day_patch.get("add_intake"), list):
                d_spec.setdefault("intake", [])
                d_spec["intake"].extend(copy.deepcopy(day_patch["add_intake"]))
            if isinstance(day_patch.get("water"), list):
                d_spec["water"] = copy.deepcopy(day_patch["water"])
            if isinstance(day_patch.get("pack_events"), list):
                d_spec["pack_events"] = copy.deepcopy(day_patch["pack_events"])

    for d_key, day_patch in ov_days.items():
        if d_key in raw_days or not isinstance(day_patch, dict):
            continue
        new_spec: dict[str, Any] = {}
        if global_tf_override is not None:
            new_spec["terrain_factor"] = global_tf_override
        if "terrain_factor" in day_patch:
            new_spec["terrain_factor"] = day_patch["terrain_factor"]
        if isinstance(day_patch.get("replace_intake"), list):
            new_spec["intake"] = copy.deepcopy(day_patch["replace_intake"])
        elif isinstance(day_patch.get("intake"), list):
            new_spec["intake"] = copy.deepcopy(day_patch["intake"])
        if isinstance(day_patch.get("add_intake"), list):
            new_spec.setdefault("intake", [])
            new_spec["intake"].extend(copy.deepcopy(day_patch["add_intake"]))
        if isinstance(day_patch.get("water"), list):
            new_spec["water"] = copy.deepcopy(day_patch["water"])
        if isinstance(day_patch.get("pack_events"), list):
            new_spec["pack_events"] = copy.deepcopy(day_patch["pack_events"])
        out.setdefault("days", {})[str(d_key).strip()] = new_spec

    return out


def _load_filtered_tracks(cfg: CairnConfig) -> list[dict[str, Any]]:
    """Load resolved GPX tracks filtered by ``cfg.trip.default_days`` when configured."""
    tracks = load_gpx_dir_resolved(cfg.paths.gpx_dir, cfg)
    if tracks and cfg.trip.default_days:
        keep_dates = set(select_date_strings(sorted({str(t["date_local"]) for t in tracks}), None, False, cfg))
        tracks = [t for t in tracks if str(t["date_local"]) in keep_dates]
    return tracks


def run_scenario_comparison(
    cfg: CairnConfig,
    *,
    scenario_names: list[str] | None = None,
    compare_all: bool = False,
    adhoc_overlay: dict[str, Any] | None = None,
    adhoc_label: str = "What-If Scenario",
    fuel_log_path: Path | None = None,
    include_tef: bool | None = None,
) -> list[ScenarioRunResult]:
    """Evaluate baseline plus named and/or ad-hoc counterfactual fueling scenarios."""
    raw_base, target_path = _load_base_fuel_dict(cfg, fuel_log_path)

    tracks = _load_filtered_tracks(cfg)
    bio = analyze_trip_biometrics(cfg, gpx_tracks=tracks)

    base_model = load_fuel_log_model(cfg, fuel_log_override=raw_base, fuel_log_path=target_path)
    if base_model is None:
        raise ValueError(f"Could not build fuel model from {target_path}.")
    base_rep = analyze_trip_energy(
        cfg, gpx_tracks=tracks, bio_report=bio, fuel_model_override=base_model, include_tef=include_tef
    )
    if base_rep is None:
        raise ValueError("No GPX tracks available to evaluate energy scenarios.")

    results: list[ScenarioRunResult] = [
        ScenarioRunResult(
            key="baseline",
            label="Baseline (Actual)",
            report=base_rep,
            delta_tdee_kcal=0.0,
            delta_trail_active_kcal=0.0,
            delta_intake_kcal=0.0,
            delta_net_balance_kcal=0.0,
            delta_pack_start_lb=0.0,
        )
    ]

    scenarios_map = raw_base.get("scenarios") if isinstance(raw_base.get("scenarios"), dict) else {}
    names_to_run: list[str] = []
    if compare_all:
        names_to_run = list(scenarios_map.keys())
    elif scenario_names:
        names_to_run = list(scenario_names)

    for s_name in names_to_run:
        chain = _resolve_named_scenario_chain(scenarios_map, s_name)
        mutated = copy.deepcopy(raw_base)
        for link in chain:
            mutated = apply_scenario_overlay(mutated, link)
        if adhoc_overlay:
            mutated = apply_scenario_overlay(mutated, adhoc_overlay)

        lbl = str(chain[-1].get("label") or s_name)
        s_model = load_fuel_log_model(cfg, fuel_log_override=mutated, fuel_log_path=target_path)
        if s_model is None:
            continue
        s_rep = analyze_trip_energy(
            cfg, gpx_tracks=tracks, bio_report=bio, fuel_model_override=s_model, include_tef=include_tef
        )
        if s_rep is None:
            continue
        results.append(
            ScenarioRunResult(
                key=s_name,
                label=lbl,
                report=s_rep,
                delta_tdee_kcal=round(s_rep.total_tdee_kcal - base_rep.total_tdee_kcal, 1),
                delta_trail_active_kcal=round(s_rep.total_trail_active_kcal - base_rep.total_trail_active_kcal, 1),
                delta_intake_kcal=round(s_rep.total_intake_kcal - base_rep.total_intake_kcal, 1),
                delta_net_balance_kcal=round(s_rep.total_net_balance_kcal - base_rep.total_net_balance_kcal, 1),
                delta_pack_start_lb=round(s_rep.pack_start_lb - base_rep.pack_start_lb, 2),
            )
        )

    if adhoc_overlay and not names_to_run:
        mutated = apply_scenario_overlay(raw_base, adhoc_overlay)
        s_model = load_fuel_log_model(cfg, fuel_log_override=mutated, fuel_log_path=target_path)
        if s_model is not None:
            s_rep = analyze_trip_energy(
                cfg, gpx_tracks=tracks, bio_report=bio, fuel_model_override=s_model, include_tef=include_tef
            )
            if s_rep is not None:
                results.append(
                    ScenarioRunResult(
                        key="what_if",
                        label=adhoc_label,
                        report=s_rep,
                        delta_tdee_kcal=round(s_rep.total_tdee_kcal - base_rep.total_tdee_kcal, 1),
                        delta_trail_active_kcal=round(
                            s_rep.total_trail_active_kcal - base_rep.total_trail_active_kcal, 1
                        ),
                        delta_intake_kcal=round(s_rep.total_intake_kcal - base_rep.total_intake_kcal, 1),
                        delta_net_balance_kcal=round(
                            s_rep.total_net_balance_kcal - base_rep.total_net_balance_kcal, 1
                        ),
                        delta_pack_start_lb=round(s_rep.pack_start_lb - base_rep.pack_start_lb, 2),
                    )
                )

    return results


def _baseline_value_for_param(param_key: str, base_model: Any) -> float:
    """Return the baseline scalar corresponding to ``param_key`` on ``base_model``."""
    if param_key == "base_weight_lb":
        return float(base_model.base_weight_lb)
    if param_key == "pack_delta_lb":
        return 0.0
    if param_key == "body_weight_lb":
        return float(base_model.athlete.body_weight_lb)
    if param_key == "terrain_factor":
        return float(base_model.default_terrain_factor)
    if param_key == "initial_water_l":
        return float(base_model.initial_water_l)
    if param_key == "food_container_lb":
        return float(base_model.food_container_lb)
    if param_key == "intake_scale":
        return 1.0
    return 0.0


def run_parameter_sweep(
    cfg: CairnConfig,
    sweep_spec: str,
    *,
    fuel_log_path: Path | None = None,
    include_tef: bool | None = None,
) -> ParameterSweepReport:
    """Evaluate a 1-D parameter sensitivity curve across ``sweep_spec``."""
    param_key, values = parse_sweep_spec(sweep_spec)
    pretty_name, unit = SWEEP_PARAM_SPECS[param_key]
    raw_base, target_path = _load_base_fuel_dict(cfg, fuel_log_path)

    tracks = _load_filtered_tracks(cfg)
    bio = analyze_trip_biometrics(cfg, gpx_tracks=tracks)

    base_model = load_fuel_log_model(cfg, fuel_log_override=raw_base, fuel_log_path=target_path)
    if base_model is None:
        raise ValueError("Unable to load baseline fuel model.")
    base_rep = analyze_trip_energy(
        cfg, gpx_tracks=tracks, bio_report=bio, fuel_model_override=base_model, include_tef=include_tef
    )
    if base_rep is None:
        raise ValueError("No GPX tracks found for parameter sweep.")

    base_val = _baseline_value_for_param(param_key, base_model)
    points: list[SweepPointResult] = []
    for val in values:
        mutated = apply_scenario_overlay(raw_base, {param_key: val})
        m_i = load_fuel_log_model(cfg, fuel_log_override=mutated, fuel_log_path=target_path)
        if m_i is None:
            continue
        rep_i = analyze_trip_energy(
            cfg, gpx_tracks=tracks, bio_report=bio, fuel_model_override=m_i, include_tef=include_tef
        )
        if rep_i is None:
            continue
        points.append(
            SweepPointResult(
                param_value=val,
                tdee_kcal=rep_i.total_tdee_kcal,
                trail_active_kcal=rep_i.total_trail_active_kcal,
                intake_kcal=rep_i.total_intake_kcal,
                net_balance_kcal=rep_i.total_net_balance_kcal,
                pack_start_lb=rep_i.pack_start_lb,
                pack_max_lb=rep_i.pack_max_lb,
            )
        )

    span_x = points[-1].param_value - points[0].param_value
    slope = ((points[-1].tdee_kcal - points[0].tdee_kcal) / span_x) if abs(span_x) > 1e-9 else 0.0
    return ParameterSweepReport(
        param_key=param_key,
        param_label=pretty_name,
        unit=unit,
        baseline_value=base_val,
        baseline_tdee_kcal=base_rep.total_tdee_kcal,
        points=points,
        avg_kcal_per_unit=round(slope, 2),
    )
