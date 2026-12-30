"""
cairn-log :: Fuel Log & Scenario YAML Schema Validator (`fuel_schema.py`)
=========================================================================

Validates top-level, pack, athlete, catalog, daily intake/water/pack-event,
and counterfactual scenario keys in ``trips/<slug>/fuel_log.yml`` so typos,
invalid calendar dates, timeless water/pack events, or incomplete inline food
entries fail immediately with clear ``ValueError`` diagnostics.
"""

from __future__ import annotations

from typing import Any

from cairn_log.domain.constants import ISO_DATE_RE
from cairn_log.domain.geo import extract_date_str

ALLOWED_FUEL_TOP_KEYS: frozenset[str] = frozenset({
    "schema_version", "athlete", "food_catalog", "items", "pack", "days", "scenarios",
})
ALLOWED_ATHLETE_KEYS: frozenset[str] = frozenset({
    "body_weight_lb", "height_in", "age", "sex", "rmr_kcal_day", "vo2_max",
})
ALLOWED_CATALOG_ITEM_KEYS: frozenset[str] = frozenset({
    "label", "gross_g", "net_g", "kcal", "carbs_g", "fat_g",
    "protein_g", "sodium_mg", "caffeine_mg", "water_mix_ml", "note", "notes",
})
ALLOWED_PACK_KEYS: frozenset[str] = frozenset({
    "base_weight_lb", "food_container_lb", "stove_fuel_start_g", "initial_water_l",
    "max_water_capacity_l", "default_terrain_factor", "rest_pack_off",
    "initial_food_gross_lb", "drink_l_per_hr_trail", "drink_l_per_hr_camp",
})
ALLOWED_DAY_KEYS: frozenset[str] = frozenset({
    "terrain_factor", "notes", "note", "intake", "water", "pack_events",
})
ALLOWED_INTAKE_KEYS: frozenset[str] = frozenset({
    "item", "label", "qty", "phase", "carried", "time", "gross_g", "net_g",
    "kcal", "carbs_g", "fat_g", "protein_g", "sodium_mg", "caffeine_mg",
    "water_mix_ml", "note", "notes",
})
ALLOWED_WATER_KEYS: frozenset[str] = frozenset({
    "time", "location", "remaining_l", "refill_to_l", "add_l", "trash_drop", "note", "notes",
})
ALLOWED_PACK_EVENT_KEYS: frozenset[str] = frozenset({
    "time", "kind", "delta_lb", "note", "notes",
})
ALLOWED_SCENARIO_KEYS: frozenset[str] = frozenset({
    "label", "extends", "athlete", "pack", "pack_weight_lb", "base_weight_lb",
    "pack_delta_lb", "food_container_lb", "water_carry_l", "initial_water_l",
    "terrain_factor", "body_weight_lb", "intake_scale", "intake_rules",
    "drop_pack_events", "days", "note", "notes",
})
ALLOWED_INTAKE_RULE_KEYS: frozenset[str] = frozenset({
    "keep_items", "drop_items", "keep_off_pack", "scale_qty",
})
ALLOWED_SCENARIO_DAY_KEYS: frozenset[str] = frozenset({
    "terrain_factor", "intake", "replace_intake", "add_intake", "water", "pack_events", "note", "notes",
})


def _check_mapping_keys(raw: Any, allowed: frozenset[str], context: str) -> dict[str, Any]:
    """Verify ``raw`` is a ``dict`` whose keys are a subset of ``allowed``."""
    if not isinstance(raw, dict):
        raise ValueError(f"Expected a YAML mapping for '{context}', got {type(raw).__name__}.")
    unknown = sorted(str(k) for k in raw if str(k) not in allowed)
    if unknown:
        raise ValueError(f"Unknown key(s) in '{context}': {unknown}; allowed: {sorted(allowed)}.")
    return raw


def _validate_date_key(raw_date: Any, context: str) -> str:
    """Validate that ``raw_date`` is a real ``YYYY-MM-DD`` Gregorian calendar date."""
    date_s = str(raw_date).strip()
    if not ISO_DATE_RE.match(date_s) or extract_date_str(date_s) != date_s:
        raise ValueError(f"Invalid YYYY-MM-DD date key {raw_date!r} in '{context}'.")
    return date_s


def _validate_event_lists(day_spec: dict[str, Any], ctx: str, *, allow_scenario_intake: bool = False) -> None:
    """Validate ``intake``, ``water``, and ``pack_events`` arrays inside ``day_spec``."""
    intake_fields = ("intake", "replace_intake", "add_intake") if allow_scenario_intake else ("intake",)
    for in_fld in intake_fields:
        raw_in = day_spec.get(in_fld)
        if raw_in is None:
            continue
        if not isinstance(raw_in, list):
            raise ValueError(f"Expected a list for '{ctx}.{in_fld}', got {type(raw_in).__name__}.")
        for idx, ent in enumerate(raw_in, start=1):
            e_map = _check_mapping_keys(ent, ALLOWED_INTAKE_KEYS, f"{ctx}.{in_fld}[{idx}]")
            has_item = bool(str(e_map.get("item") or "").strip())
            if not has_item and e_map.get("kcal") is None:
                raise ValueError(
                    f"'{ctx}.{in_fld}[{idx}]' must specify either a catalog 'item' or inline 'kcal'."
                )

    raw_w = day_spec.get("water")
    if raw_w is not None:
        if not isinstance(raw_w, list):
            raise ValueError(f"Expected a list for '{ctx}.water', got {type(raw_w).__name__}.")
        for idx, ent in enumerate(raw_w, start=1):
            w_map = _check_mapping_keys(ent, ALLOWED_WATER_KEYS, f"{ctx}.water[{idx}]")
            if not str(w_map.get("time") or "").strip():
                raise ValueError(f"'{ctx}.water[{idx}]' is missing required 'time' (HH:MM).")

    raw_pe = day_spec.get("pack_events")
    if raw_pe is not None:
        if not isinstance(raw_pe, list):
            raise ValueError(f"Expected a list for '{ctx}.pack_events', got {type(raw_pe).__name__}.")
        for idx, ent in enumerate(raw_pe, start=1):
            p_map = _check_mapping_keys(ent, ALLOWED_PACK_EVENT_KEYS, f"{ctx}.pack_events[{idx}]")
            if not str(p_map.get("time") or "").strip():
                raise ValueError(f"'{ctx}.pack_events[{idx}]' is missing required 'time' (HH:MM).")


def validate_catalog_mapping(raw_cat: Any, context: str) -> None:
    """Validate ``items:`` or flat ``food_catalog`` dictionary entries."""
    cat_map = raw_cat
    if isinstance(raw_cat, dict) and "items" in raw_cat and isinstance(raw_cat["items"], dict):
        unknown_outer = sorted(str(k) for k in raw_cat if str(k) not in ("items", "schema_version"))
        if unknown_outer:
            raise ValueError(f"Unknown top-level key(s) in '{context}': {unknown_outer}.")
        cat_map = raw_cat["items"]
    if not isinstance(cat_map, dict):
        raise ValueError(f"Expected a YAML mapping for '{context}', got {type(cat_map).__name__}.")
    for slug, spec in cat_map.items():
        _check_mapping_keys(spec, ALLOWED_CATALOG_ITEM_KEYS, f"{context}.{slug}")


def validate_scenario_overlay_dict(raw_scen: Any, context: str) -> None:
    """Validate a named ``scenarios.<name>`` block or ad-hoc scenario overlay dictionary."""
    s_map = _check_mapping_keys(raw_scen, ALLOWED_SCENARIO_KEYS, context)
    if s_map.get("athlete") is not None:
        _check_mapping_keys(s_map["athlete"], ALLOWED_ATHLETE_KEYS, f"{context}.athlete")
    if s_map.get("pack") is not None:
        _check_mapping_keys(s_map["pack"], ALLOWED_PACK_KEYS, f"{context}.pack")
    if s_map.get("intake_rules") is not None:
        _check_mapping_keys(s_map["intake_rules"], ALLOWED_INTAKE_RULE_KEYS, f"{context}.intake_rules")
    if s_map.get("days") is not None:
        d_outer = s_map["days"]
        if not isinstance(d_outer, dict):
            raise ValueError(f"Expected a mapping for '{context}.days', got {type(d_outer).__name__}.")
        for raw_d, d_patch in d_outer.items():
            date_s = _validate_date_key(raw_d, f"{context}.days")
            d_map = _check_mapping_keys(d_patch, ALLOWED_SCENARIO_DAY_KEYS, f"{context}.days.{date_s}")
            _validate_event_lists(d_map, f"{context}.days.{date_s}", allow_scenario_intake=True)


def validate_fuel_log_dict(raw_fuel: Any, source_label: str = "fuel_log.yml") -> None:
    """Validate complete ``fuel_log.yml`` dictionary structure and nested event schemas."""
    top = _check_mapping_keys(raw_fuel, ALLOWED_FUEL_TOP_KEYS, source_label)
    if top.get("athlete") is not None:
        _check_mapping_keys(top["athlete"], ALLOWED_ATHLETE_KEYS, f"{source_label}.athlete")
    if top.get("pack") is not None:
        _check_mapping_keys(top["pack"], ALLOWED_PACK_KEYS, f"{source_label}.pack")
    for cat_k in ("food_catalog", "items"):
        if top.get(cat_k) is not None:
            validate_catalog_mapping(top[cat_k], f"{source_label}.{cat_k}")
    if top.get("days") is not None:
        raw_days = top["days"]
        if not isinstance(raw_days, dict):
            raise ValueError(f"Expected a date-keyed mapping for '{source_label}.days', got {type(raw_days).__name__}.")
        for raw_d, d_spec in raw_days.items():
            date_s = _validate_date_key(raw_d, f"{source_label}.days")
            d_map = _check_mapping_keys(d_spec, ALLOWED_DAY_KEYS, f"{source_label}.days.{date_s}")
            _validate_event_lists(d_map, f"{source_label}.days.{date_s}")
    if top.get("scenarios") is not None:
        raw_sc = top["scenarios"]
        if not isinstance(raw_sc, dict):
            raise ValueError(f"Expected a mapping for '{source_label}.scenarios', got {type(raw_sc).__name__}.")
        for sc_name, sc_spec in raw_sc.items():
            validate_scenario_overlay_dict(sc_spec, f"{source_label}.scenarios.{sc_name}")


__all__ = [
    "validate_catalog_mapping",
    "validate_fuel_log_dict",
    "validate_scenario_overlay_dict",
]
