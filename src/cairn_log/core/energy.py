"""
cairn-log :: Core Metabolic Energy, Pack-Weight & Fueling Engine
================================================================

Pure standard-library implementation of the USARIEM Looney Load Carriage
Decision Aid (LCDA) metabolic model coupled with an instantaneous pack-weight
state machine (base gear, food/packaging burndown, water refills, and pack
events) and optional biometrics/CGM/weather enrichment:
  - Loads reusable defaults from ``shared/athlete_profile.yml`` and
    ``shared/food_catalog.yml`` layered with per-trip ``trips/<slug>/fuel_log.yml``.
  - Computes mutually exclusive 24-hour TDEE across On-Trail Moving (Looney
    LCDA), On-Trail Rest, Vehicle Transit, Camp Active, Camp Rest, Sleep, and
    Thermic Effect of Food (TEF).
  - Cross-checks LCDA burn against optional heart-rate (Keytel) / Garmin
    ``.FIT`` calories and pairs fueling rates with LibreView CGM curves.
  - Formats ``energy_log.md``, ``manifest.md``, ``trip_summary_input.md``,
    and aligned hourly wide CSV exports. Strictly decoupled from ``pipeline/``,
    ``terrain/``, ``sqlite3``, and ``matplotlib``.
"""

from __future__ import annotations

import csv
import statistics
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any

from cairn_log.config import CairnConfig
from cairn_log.core.biometrics import TripBiometricsReport, analyze_trip_biometrics
from cairn_log.core.geo import FT_PER_M, M_PER_MI, haversine_m, m_to_ft, m_to_mi
from cairn_log.core.gpx_io import load_gpx_dir_resolved
from cairn_log.core.weather import TripWeatherReport
from cairn_log.core.yaml_io import dump_yaml_text, load_yaml_file

# Physical & unit conversion constants
LB_TO_KG = 0.45359237
KG_TO_LB = 1.0 / LB_TO_KG
IN_TO_CM = 2.54
J_PER_KCAL = 4184.0
G_PER_LB = 453.59237
WATER_KG_PER_L = 1.0

# Starter YAML templates for `cairn init --with-fuel-log`
ATHLETE_PROFILE_TEMPLATE = """# =============================================================================
# cairn-log :: Reusable Athlete Physiology Profile (shared/athlete_profile.yml)
# =============================================================================
# Drop in `shared/athlete_profile.yml` (gitignored). Any field may be overridden
# per trip under `athlete:` inside `trips/<slug>/fuel_log.yml`.

body_weight_lb: 165.0
height_in: 65.0
age: 56
sex: "male"                              # "male" | "female"
# rmr_kcal_day: null                     # Optional measured RMR override (null = Mifflin-St Jeor)
"""

FOOD_CATALOG_TEMPLATE = """# =============================================================================
# cairn-log :: Reusable Trail Food Catalog (shared/food_catalog.yml)
# =============================================================================
# Drop in `shared/food_catalog.yml` (gitignored). Trip-specific items or macro
# overrides under `catalog:` in `trips/<slug>/fuel_log.yml` merge on top.

items:
  recpak_coffee:
    label: "RecPak: Coffee"
    gross_g: 188.0                       # Total carried weight including mylar pouch
    net_g: 166.0                         # Edible mass (gross_g - net_g retained as trash)
    kcal: 700
    carbs_g: 87
    fat_g: 19
    protein_g: 43
    sodium_mg: 590
    caffeine_mg: 100
    water_mix_ml: 350
"""

FUEL_LOG_TEMPLATE = """# =============================================================================
# cairn-log :: Per-Trip Fuel, Hydration & Pack-Weight Log (fuel_log.yml)
# =============================================================================
# Timestamps are interpreted in `trip.timezone`.
# Reusable physiology and food macros inherit from `shared/athlete_profile.yml`
# and `shared/food_catalog.yml` when present.

schema_version: 1

# Optional per-trip physiology override (inherits shared/athlete_profile.yml)
# athlete:
#   body_weight_lb: 165.0
#   height_in: 65.0
#   age: 56
#   sex: "male"

pack:
  base_weight_lb: 16.0                   # Dry gear + pack on back (excluding food, containers, fuel, water)
  food_container_lb: 0.0                 # Optional bear can / RatSacks constant weight
  stove_fuel_start_g: 0.0                # Net canister fuel mass (0 for no-cook / cold-soak)
  stove_fuel_g_per_boil: 7.0             # Optional automatic deduction per boil
  initial_water_l: 3.0                   # Water carried stepping off Day 1 trailhead
  max_water_capacity_l: 6.0              # Physical bladder + bottle capacity
  default_terrain_factor: 1.20           # 1.0=paved, 1.1=dirt road, 1.2=rocky trail, 1.5=loose sand
  rest_pack_off: true                    # Assume pack is removed during stationary trail breaks
  # initial_food_gross_lb: null          # Optional explicit starting food mass (null = auto-sum carried items)
  # leftover_food_gross_lb: 0.0          # Uneaten emergency rations carried out at trip end

days:
  "YYYY-MM-DD":
    terrain_factor: 1.20
    intake:
      - label: "Pre-hike breakfast"
        phase: "pre_hike"
        carried: false
        kcal: 800
        carbs_g: 95
        fat_g: 28
        protein_g: 35
      - item: "recpak_coffee"
        qty: 1
        phase: "trail"
    water:
      - time: "12:00"
        location: "Camp Spring"
        refill_to_l: 3.0
"""


# =============================================================================
# Data Models
# =============================================================================


@dataclass(frozen=True)
class AthleteProfile:
    """Single-hiker physiological parameters used by Looney LCDA and BMR models."""

    body_weight_lb: float
    height_in: float
    age: int
    sex: str = "male"
    rmr_kcal_day: float | None = None

    @property
    def body_weight_kg(self) -> float:
        """Body mass in kilograms."""
        return self.body_weight_lb * LB_TO_KG

    @property
    def height_cm(self) -> float:
        """Stature in centimeters."""
        return self.height_in * IN_TO_CM

    @property
    def bmr_kcal_day(self) -> float:
        """Resting metabolic rate (kcal/day) via explicit override or Mifflin-St Jeor."""
        if self.rmr_kcal_day is not None and self.rmr_kcal_day > 0:
            return float(self.rmr_kcal_day)
        sex_const = -161.0 if self.sex.strip().lower().startswith("f") else 5.0
        return max(800.0, 10.0 * self.body_weight_kg + 6.25 * self.height_cm - 5.0 * float(self.age) + sex_const)

    @property
    def bmr_kcal_per_sec(self) -> float:
        """Basal metabolic rate in kcal/second."""
        return self.bmr_kcal_day / 86400.0

    @property
    def m_rest_w_per_kg(self) -> float:
        """Resting metabolic rate normalized to watts per kilogram of body mass."""
        return (self.bmr_kcal_day * J_PER_KCAL) / (86400.0 * max(1.0, self.body_weight_kg))


@dataclass(frozen=True)
class FoodCatalogItem:
    """Normalized trail food or hydration item specification."""

    key: str
    label: str
    gross_g: float
    net_g: float
    kcal: float
    carbs_g: float = 0.0
    fat_g: float = 0.0
    protein_g: float = 0.0
    sodium_mg: float = 0.0
    caffeine_mg: float = 0.0
    water_mix_ml: float = 0.0

    @property
    def packaging_g(self) -> float:
        """Retained packaging mass (grams) converted into carried trash upon consumption."""
        return max(0.0, self.gross_g - self.net_g)


@dataclass(frozen=True)
class PackConfigSpec:
    """Starting pack geometry, water carry defaults, and fuel settings."""

    base_weight_lb: float
    food_container_lb: float = 0.0
    stove_fuel_start_g: float = 0.0
    stove_fuel_g_per_boil: float = 7.0
    initial_water_l: float = 3.0
    max_water_capacity_l: float = 7.5
    default_terrain_factor: float = 1.20
    rest_pack_off: bool = True
    initial_food_gross_lb: float | None = None
    leftover_food_gross_lb: float = 0.0
    drink_l_per_hr_trail: float | None = None
    drink_l_per_hr_camp: float | None = None


@dataclass(frozen=True)
class IntakeEvent:
    """Single food, drink, or supplement intake event."""

    date_str: str
    label: str
    item_key: str | None
    qty: float
    phase: str  # "pre_hike" | "trail" | "camp" | "post_hike"
    time_local: datetime | None
    carried: bool
    gross_g: float
    net_g: float
    packaging_g: float
    kcal: float
    carbs_g: float
    fat_g: float
    protein_g: float
    sodium_mg: float
    caffeine_mg: float
    water_mix_ml: float
    boils: float = 0.0


@dataclass(frozen=True)
class WaterEvent:
    """Water refill, observed level anchor, addition, or trash-drop event along the route."""

    date_str: str
    time_local: datetime | None
    location: str
    remaining_l: float | None = None
    refill_to_l: float | None = None
    add_l: float | None = None
    trash_drop: bool = False
    trash_drop_lb: float | None = None
    note: str = ""


@dataclass(frozen=True)
class PackEvent:
    """Explicit pack-weight adjustment (pack drop, gear handoff, food giveaway, or trash offload)."""

    date_str: str
    time_local: datetime | None
    delta_lb: float
    kind: str = "gear_delta"  # "gear_delta" | "trash_drop" | "food_giveaway"
    note: str = ""


@dataclass(frozen=True)
class DayFuelPlan:
    """Parsed fuel, water, terrain, and pack-event log for a single calendar date."""

    date_str: str
    terrain_factor: float | None
    intake: tuple[IntakeEvent, ...]
    water: tuple[WaterEvent, ...]
    pack_events: tuple[PackEvent, ...]
    notes: str = ""


@dataclass(frozen=True)
class FuelLogSpec:
    """Complete resolved fuel log merging shared athlete/catalog defaults with trip overrides."""

    fuel_log_path: Path
    athlete_profile_path: Path | None
    food_catalog_path: Path | None
    athlete: AthleteProfile
    pack: PackConfigSpec
    catalog: dict[str, FoodCatalogItem]
    days: dict[str, DayFuelPlan]
    computed_initial_food_gross_lb: float
    scenarios: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass(frozen=True)
class ScenarioResult:
    """Evaluated baseline or counterfactual scenario report for comparison."""

    key: str
    label: str
    is_baseline: bool
    report: "TripEnergyReport"
    summary_note: str = ""


@dataclass(frozen=True)
class SweepPoint:
    """Single parameter value and resulting energy report inside a numeric sweep."""

    param_name: str
    param_value: float
    report: "TripEnergyReport"


@dataclass(frozen=True)
class SweepResult:
    """Complete one-dimensional parameter sensitivity sweep result."""

    param_name: str
    param_unit: str
    baseline_value: float | None
    points: tuple[SweepPoint, ...]
    scenario_label: str = "Baseline"


@dataclass(frozen=True)
class PackMassBreakdown:
    """Instantaneous pack mass breakdown in pounds at a specific timestamp."""

    total_lb: float
    base_and_container_lb: float
    food_rem_lb: float
    trash_lb: float
    fuel_lb: float
    water_lb: float
    pack_delta_lb: float


@dataclass(frozen=True)
class HourlyEnergyRow:
    """One local-hour energy, pack-weight, hydration, and optional CGM/HR summary row."""

    hour_local: datetime
    date_str: str
    phase: str  # "trail" | "camp" | "sleep" | "vehicle"
    pack_weight_lb: float
    water_l: float
    food_rem_lb: float
    trash_lb: float
    trail_lcda_kcal: float
    trail_rest_kcal: float
    camp_active_kcal: float
    camp_rest_kcal: float
    sleep_kcal: float
    vehicle_kcal: float
    tef_kcal: float
    total_burn_kcal: float
    intake_kcal: float
    carbs_g: float
    net_kcal: float
    cumulative_net_kcal: float
    hr_avg_bpm: float | None = None
    cgm_avg_mg_dl: float | None = None
    base_weight_lb: float = 0.0


@dataclass(frozen=True)
class UnitEnergySlice:
    """Energy and pack-load slice aligned to a single story unit window."""

    unit_id: str
    pack_start_lb: float
    pack_end_lb: float
    gross_kcal: float
    active_kcal: float
    burn_kcal_per_hr: float
    intake_kcal: float
    carbs_g: float


@dataclass(frozen=True)
class DayEnergySummary:
    """Complete 24-hour metabolic, pack-weight, nutrition, and CGM summary for one trip day."""

    day_num: int
    date_str: str
    route_title: str
    terrain_factor: float
    distance_mi: float
    ascent_ft: float
    descent_ft: float
    moving_min: float
    trail_rest_min: float
    vehicle_min: float
    camp_active_min: float
    camp_rest_min: float
    sleep_min: float
    pack_start_lb: float
    pack_end_lb: float
    pack_min_lb: float
    pack_max_lb: float
    water_start_l: float
    water_max_l: float
    food_start_lb: float
    food_end_lb: float
    trash_end_lb: float
    trail_moving_kcal: float
    trail_active_kcal: float
    trail_rest_kcal: float
    vehicle_kcal: float
    camp_active_kcal: float
    camp_rest_kcal: float
    sleep_kcal: float
    tef_kcal: float
    total_tdee_kcal: float
    intake_kcal: float
    carried_intake_kcal: float
    off_pack_intake_kcal: float
    net_balance_kcal: float
    cumulative_balance_kcal: float
    carbs_g: float
    fat_g: float
    protein_g: float
    sodium_mg: float
    caffeine_mg: float
    trail_carbs_g_per_hr: float | None
    trail_burn_kcal_per_hr: float | None
    hr_est_trail_kcal: float | None = None
    garmin_active_kcal: float | None = None
    cgm_trail_mean_mg_dl: float | None = None
    cgm_trail_min_mg_dl: float | None = None
    cgm_day_mean_mg_dl: float | None = None
    notes: str = ""


@dataclass(frozen=True)
class TripEnergyReport:
    """Complete multi-day metabolic, pack-weight, and fueling report."""

    spec: FuelLogSpec
    tz_label: str
    include_tef: bool
    tef_fraction: float
    days: tuple[DayEnergySummary, ...]
    hourly_rows: tuple[HourlyEnergyRow, ...]
    total_tdee_kcal: float
    total_intake_kcal: float
    total_net_balance_kcal: float
    total_trail_moving_kcal: float
    total_trail_active_kcal: float
    total_tef_kcal: float
    pack_start_lb: float
    pack_end_lb: float
    pack_peak_lb: float
    has_biometrics: bool
    has_cgm: bool
    has_hr: bool
    _state_timeline: "_PackStateTimeline | None" = field(default=None, repr=False, compare=False)
    _segment_burns: dict[str, tuple[tuple[float, float, float, float, float], ...]] = field(
        default_factory=dict, repr=False, compare=False
    )


# =============================================================================
# Core Metabolic Equations (Looney LCDA & Keytel HR)
# =============================================================================


def looney_lcda_w_per_kg(
    speed_mps: float,
    grade_pct: float,
    load_ratio: float,
    terrain_factor: float,
    m_rest_w_per_kg: float,
    standing_cost_w_per_kg: float = 0.21,
    grade_clamp: tuple[float, float] = (-40.0, 45.0),
    max_speed_mps: float = 2.2,
) -> float:
    """Return total metabolic power (W/kg body mass) via the unified Looney LCDA equation.

    Combines Looney et al. (2019b) graded walking, Looney et al. (2022) heavy
    load carriage, and the 2024 unified standing cost. Automatically captures
    the J-shaped downhill eccentric braking curve via ``phi(G)``.
    """
    s = max(0.0, min(float(max_speed_mps), float(speed_mps)))
    g = max(float(grade_clamp[0]), min(float(grade_clamp[1]), float(grade_pct)))
    l_bp = max(0.0, float(load_ratio))
    eta = max(0.5, float(terrain_factor))
    load_mult = 1.0 + 1.96 * (l_bp ** 1.36) if l_bp > 0.0 else 1.0

    if s <= 0.0:
        return m_rest_w_per_kg + standing_cost_w_per_kg * load_mult

    # Continuous uphill/downhill switching function phi(G) = 1 - 1.05^(1 - 1.1^(G + 32))
    inner_pow = 1.1 ** (g + 32.0)
    phi_g = 1.0 - (1.05 ** (1.0 - inner_pow))
    walk_cost = eta * (1.78 * (s ** 0.58) + 0.27 * (s ** 4.0) + 0.34 * s * g * phi_g)
    return m_rest_w_per_kg + (standing_cost_w_per_kg + max(0.0, walk_cost)) * load_mult


def keytel_hr_kcal_per_min(
    hr_bpm: float,
    athlete: AthleteProfile,
) -> float:
    """Estimate gross energy expenditure (kcal/min) from heart rate via Keytel et al. (2005)."""
    w_kg = athlete.body_weight_kg
    age = float(athlete.age)
    if athlete.sex.strip().lower().startswith("f"):
        kj_min = -20.4022 + 0.4472 * hr_bpm - 0.1263 * w_kg + 0.074 * age
    else:
        kj_min = -55.0969 + 0.6309 * hr_bpm + 0.1988 * w_kg + 0.2017 * age
    return max(athlete.bmr_kcal_day / 1440.0, kj_min / 4.184)


# =============================================================================
# YAML Parsing: Athlete Profile, Food Catalog & Trip Fuel Log
# =============================================================================


def _parse_local_hhmm(date_str: str, time_val: Any, local_tz: tzinfo) -> datetime | None:
    """Parse ``HH:MM`` / ``HH:MM:SS`` / ``YYYY-MM-DD HH:MM`` into a timezone-aware local datetime."""
    if time_val is None:
        return None
    s = str(time_val).strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=local_tz)
        except ValueError:
            pass
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            t_part = datetime.strptime(s, fmt)
            base = datetime.strptime(date_str, "%Y-%m-%d")
            return base.replace(hour=t_part.hour, minute=t_part.minute, second=t_part.second, tzinfo=local_tz)
        except ValueError:
            pass
    raise ValueError(f"Invalid fuel_log timestamp {time_val!r} on {date_str}; expected HH:MM or YYYY-MM-DD HH:MM.")


def _parse_catalog_dict(raw_items: dict[str, Any]) -> dict[str, FoodCatalogItem]:
    """Parse a mapping of ``item_key -> attributes`` into ``FoodCatalogItem`` objects."""
    catalog: dict[str, FoodCatalogItem] = {}
    for raw_key, spec in raw_items.items():
        if not isinstance(spec, dict):
            continue
        key = str(raw_key).strip()
        if not key:
            continue
        gross_g = float(spec.get("gross_g", spec.get("weight_g", spec.get("net_g", 0.0))) or 0.0)
        net_g = float(spec.get("net_g", gross_g) if spec.get("net_g") is not None else gross_g)
        if gross_g < net_g:
            gross_g = net_g
        catalog[key] = FoodCatalogItem(
            key=key,
            label=str(spec.get("label") or key).strip(),
            gross_g=max(0.0, gross_g),
            net_g=max(0.0, net_g),
            kcal=max(0.0, float(spec.get("kcal", 0.0) or 0.0)),
            carbs_g=max(0.0, float(spec.get("carbs_g", 0.0) or 0.0)),
            fat_g=max(0.0, float(spec.get("fat_g", 0.0) or 0.0)),
            protein_g=max(0.0, float(spec.get("protein_g", 0.0) or 0.0)),
            sodium_mg=max(0.0, float(spec.get("sodium_mg", 0.0) or 0.0)),
            caffeine_mg=max(0.0, float(spec.get("caffeine_mg", 0.0) or 0.0)),
            water_mix_ml=max(0.0, float(spec.get("water_mix_ml", 0.0) or 0.0)),
        )
    return catalog


def _load_optional_mapping(path: Path | None) -> tuple[dict[str, Any], Path | None]:
    """Read an optional YAML mapping file; return ``({}, None)`` when absent."""
    if path is None or not path.is_file():
        return {}, None
    raw = load_yaml_file(path)
    if raw is None:
        return {}, path
    if not isinstance(raw, dict):
        raise ValueError(f"{path}: expected a YAML mapping at root.")
    return raw, path


def _parse_intake_entries(
    raw_entries: Sequence[Any],
    date_str: str,
    catalog: dict[str, FoodCatalogItem],
    local_tz: tzinfo,
    source_label: str,
) -> list[IntakeEvent]:
    """Parse raw YAML intake dicts for one date into validated ``IntakeEvent`` items."""
    intake_list: list[IntakeEvent] = []
    for entry in raw_entries:
        if not isinstance(entry, dict):
            continue
        item_key_raw = entry.get("item")
        item_key = str(item_key_raw).strip() if item_key_raw is not None else None
        cat_item = catalog.get(item_key) if item_key else None
        if item_key and cat_item is None:
            raise ValueError(
                f"{source_label} [{date_str}]: unknown catalog item {item_key!r}. "
                "Add it to shared/food_catalog.yml or inline under catalog:."
            )

        qty = float(entry.get("qty", 1.0) if entry.get("qty") is not None else 1.0)
        phase = str(entry.get("phase") or "trail").strip().lower()
        if phase not in ("pre_hike", "trail", "camp", "post_hike"):
            phase = "trail"
        t_loc = _parse_local_hhmm(date_str, entry.get("time"), local_tz)

        default_carried = phase not in ("pre_hike", "post_hike")
        carried = bool(entry["carried"]) if "carried" in entry else default_carried

        if cat_item is not None:
            label = str(entry.get("label") or cat_item.label).strip()
            gross_g = float(entry.get("gross_g", cat_item.gross_g * qty))
            net_g = float(entry.get("net_g", cat_item.net_g * qty))
            kcal = float(entry.get("kcal", cat_item.kcal * qty))
            carbs_g = float(entry.get("carbs_g", cat_item.carbs_g * qty))
            fat_g = float(entry.get("fat_g", cat_item.fat_g * qty))
            protein_g = float(entry.get("protein_g", cat_item.protein_g * qty))
            sodium_mg = float(entry.get("sodium_mg", cat_item.sodium_mg * qty))
            caffeine_mg = float(entry.get("caffeine_mg", cat_item.caffeine_mg * qty))
            water_mix_ml = float(entry.get("water_mix_ml", cat_item.water_mix_ml * qty))
        else:
            label = str(entry.get("label") or "Custom Intake").strip()
            gross_g = float(entry.get("gross_g", entry.get("net_g", 0.0)) or 0.0) * qty
            net_g = float(entry.get("net_g", entry.get("gross_g", 0.0)) or 0.0) * qty
            kcal = float(entry.get("kcal", 0.0) or 0.0) * qty
            carbs_g = float(entry.get("carbs_g", 0.0) or 0.0) * qty
            fat_g = float(entry.get("fat_g", 0.0) or 0.0) * qty
            protein_g = float(entry.get("protein_g", 0.0) or 0.0) * qty
            sodium_mg = float(entry.get("sodium_mg", 0.0) or 0.0) * qty
            caffeine_mg = float(entry.get("caffeine_mg", 0.0) or 0.0) * qty
            water_mix_ml = float(entry.get("water_mix_ml", 0.0) or 0.0) * qty

        if not carried:
            gross_g = 0.0
            net_g = 0.0
            water_mix_ml = 0.0
        if gross_g < net_g:
            gross_g = net_g
        pkg_g = max(0.0, gross_g - net_g)
        boils = max(0.0, float(entry.get("boils", 0.0) or 0.0))

        intake_list.append(
            IntakeEvent(
                date_str=date_str,
                label=label,
                item_key=item_key,
                qty=qty,
                phase=phase,
                time_local=t_loc,
                carried=carried,
                gross_g=gross_g,
                net_g=net_g,
                packaging_g=pkg_g,
                kcal=kcal,
                carbs_g=carbs_g,
                fat_g=fat_g,
                protein_g=protein_g,
                sodium_mg=sodium_mg,
                caffeine_mg=caffeine_mg,
                water_mix_ml=water_mix_ml,
                boils=boils,
            )
        )
    return intake_list


def _parse_water_entries(
    raw_entries: Sequence[Any],
    date_str: str,
    local_tz: tzinfo,
) -> list[WaterEvent]:
    """Parse raw YAML water dicts for one date into ``WaterEvent`` objects."""
    water_list: list[WaterEvent] = []
    for we in raw_entries:
        if not isinstance(we, dict):
            continue
        t_loc = _parse_local_hhmm(date_str, we.get("time"), local_tz)
        rem_l = we.get("remaining_l") if we.get("remaining_l") is not None else we.get("level_l")
        r_to = we.get("refill_to_l")
        add_l = we.get("add_l")
        td_lb = we.get("trash_drop_lb")
        water_list.append(
            WaterEvent(
                date_str=date_str,
                time_local=t_loc,
                location=str(we.get("location") or "Water Source").strip(),
                remaining_l=float(rem_l) if rem_l is not None else None,
                refill_to_l=float(r_to) if r_to is not None else None,
                add_l=float(add_l) if add_l is not None else None,
                trash_drop=bool(we.get("trash_drop", False)),
                trash_drop_lb=float(td_lb) if td_lb is not None else None,
                note=str(we.get("note") or "").strip(),
            )
        )
    return water_list


def _parse_pack_event_entries(
    raw_entries: Sequence[Any],
    date_str: str,
    local_tz: tzinfo,
) -> list[PackEvent]:
    """Parse raw YAML pack-event dicts for one date into ``PackEvent`` objects."""
    pack_ev_list: list[PackEvent] = []
    for pe in raw_entries:
        if not isinstance(pe, dict):
            continue
        t_loc = _parse_local_hhmm(date_str, pe.get("time"), local_tz)
        pack_ev_list.append(
            PackEvent(
                date_str=date_str,
                time_local=t_loc,
                delta_lb=float(pe.get("delta_lb", 0.0) or 0.0),
                kind=str(pe.get("kind") or "gear_delta").strip().lower(),
                note=str(pe.get("note") or "").strip(),
            )
        )
    return pack_ev_list


def load_fuel_log(cfg: CairnConfig, fuel_log_path: Path | None = None) -> FuelLogSpec | None:
    """Load and resolve ``fuel_log.yml`` merged with optional shared athlete & food files.

    Returns ``None`` silently when no ``fuel_log.yml`` exists.
    """
    target_path = fuel_log_path or cfg.paths.fuel_log
    if target_path is None or not target_path.is_file():
        return None

    raw_fuel = load_yaml_file(target_path)
    if not isinstance(raw_fuel, dict):
        raise ValueError(f"{target_path}: root YAML structure must be a mapping.")

    # 1. Athlete profile: shared/athlete_profile.yml -> inline fuel_log.yml athlete:
    shared_ath_raw, ath_path = _load_optional_mapping(cfg.paths.shared_athlete_profile)
    if isinstance(shared_ath_raw.get("athlete"), dict):
        shared_ath_raw = shared_ath_raw["athlete"]
    inline_ath = raw_fuel.get("athlete") if isinstance(raw_fuel.get("athlete"), dict) else {}
    ath_merged = {**shared_ath_raw, **inline_ath}
    if not ath_merged:
        raise ValueError(
            f"{target_path}: missing athlete physiology. Define `athlete:` in fuel_log.yml "
            f"or create `{cfg.paths.shared_athlete_profile}`."
        )

    rmr_raw = ath_merged.get("rmr_kcal_day")
    athlete = AthleteProfile(
        body_weight_lb=float(ath_merged.get("body_weight_lb", 165.0)),
        height_in=float(ath_merged.get("height_in", 67.0)),
        age=int(ath_merged.get("age", 40)),
        sex=str(ath_merged.get("sex") or "male").strip().lower(),
        rmr_kcal_day=float(rmr_raw) if rmr_raw is not None else None,
    )

    # 2. Food catalog: shared/food_catalog.yml -> inline fuel_log.yml catalog:
    shared_cat_raw, cat_path = _load_optional_mapping(cfg.paths.shared_food_catalog)
    shared_items = shared_cat_raw.get("items") if isinstance(shared_cat_raw.get("items"), dict) else shared_cat_raw
    catalog = _parse_catalog_dict(shared_items if isinstance(shared_items, dict) else {})

    inline_cat = raw_fuel.get("catalog")
    if isinstance(inline_cat, dict):
        inline_items = inline_cat.get("items") if isinstance(inline_cat.get("items"), dict) else inline_cat
        if isinstance(inline_items, dict):
            catalog.update(_parse_catalog_dict(inline_items))

    # 3. Pack configuration
    pk_raw = raw_fuel.get("pack") if isinstance(raw_fuel.get("pack"), dict) else {}
    init_food_raw = pk_raw.get("initial_food_gross_lb")
    d_trail_raw = pk_raw.get("drink_l_per_hr_trail")
    d_camp_raw = pk_raw.get("drink_l_per_hr_camp")
    pack = PackConfigSpec(
        base_weight_lb=max(0.0, float(pk_raw.get("base_weight_lb", 18.0) or 0.0)),
        food_container_lb=max(0.0, float(pk_raw.get("food_container_lb", 0.0) or 0.0)),
        stove_fuel_start_g=max(0.0, float(pk_raw.get("stove_fuel_start_g", 0.0) or 0.0)),
        stove_fuel_g_per_boil=max(0.0, float(pk_raw.get("stove_fuel_g_per_boil", 7.0) or 0.0)),
        initial_water_l=max(0.0, float(pk_raw.get("initial_water_l", 3.0) or 0.0)),
        max_water_capacity_l=max(0.5, float(pk_raw.get("max_water_capacity_l", 7.5) or 7.5)),
        default_terrain_factor=max(
            0.5,
            float(pk_raw.get("default_terrain_factor", cfg.energy.default_terrain_factor)),
        ),
        rest_pack_off=bool(pk_raw.get("rest_pack_off", True)),
        initial_food_gross_lb=float(init_food_raw) if init_food_raw is not None else None,
        leftover_food_gross_lb=max(0.0, float(pk_raw.get("leftover_food_gross_lb", 0.0) or 0.0)),
        drink_l_per_hr_trail=float(d_trail_raw) if d_trail_raw is not None else None,
        drink_l_per_hr_camp=float(d_camp_raw) if d_camp_raw is not None else None,
    )

    # 4. Per-day intake, water, and pack events
    local_tz = cfg.trip.tz
    days_raw = raw_fuel.get("days") if isinstance(raw_fuel.get("days"), dict) else {}
    days: dict[str, DayFuelPlan] = {}
    auto_food_gross_g = 0.0

    for raw_date, d_spec in sorted(days_raw.items()):
        date_str = str(raw_date).strip()
        if not date_str or not isinstance(d_spec, dict):
            continue

        tf_raw = d_spec.get("terrain_factor")
        day_tf = float(tf_raw) if tf_raw is not None else None

        intake_list = _parse_intake_entries(
            d_spec.get("intake") or [], date_str, catalog, local_tz, str(target_path)
        )
        auto_food_gross_g += sum(ev.gross_g for ev in intake_list if ev.carried)
        water_list = _parse_water_entries(d_spec.get("water") or [], date_str, local_tz)
        pack_ev_list = _parse_pack_event_entries(d_spec.get("pack_events") or [], date_str, local_tz)

        days[date_str] = DayFuelPlan(
            date_str=date_str,
            terrain_factor=day_tf,
            intake=tuple(intake_list),
            water=tuple(water_list),
            pack_events=tuple(pack_ev_list),
            notes=str(d_spec.get("notes") or "").strip(),
        )

    if pack.initial_food_gross_lb is not None:
        computed_food_lb = max(0.0, pack.initial_food_gross_lb)
    else:
        computed_food_lb = (auto_food_gross_g / G_PER_LB) + pack.leftover_food_gross_lb

    raw_scenarios = raw_fuel.get("scenarios")
    scenarios: dict[str, dict[str, Any]] = {}
    if isinstance(raw_scenarios, dict):
        for s_key, s_val in raw_scenarios.items():
            sk = str(s_key).strip()
            if sk and isinstance(s_val, dict):
                scenarios[sk] = s_val

    return FuelLogSpec(
        fuel_log_path=target_path,
        athlete_profile_path=ath_path,
        food_catalog_path=cat_path,
        athlete=athlete,
        pack=pack,
        catalog=catalog,
        days=days,
        computed_initial_food_gross_lb=computed_food_lb,
        scenarios=scenarios,
    )


# =============================================================================
# Instantaneous Pack-Weight State Machine
# =============================================================================


class _PackStateTimeline:
    """Evaluates instantaneous pack weight (food, trash, water, fuel, gear deltas) at any UTC timestamp."""

    def __init__(
        self,
        spec: FuelLogSpec,
        cfg: CairnConfig,
        trail_windows_utc: dict[str, tuple[float, float]],
    ) -> None:
        self._spec = spec
        self._cfg = cfg
        self._local_tz = cfg.trip.tz
        self._trail_windows = trail_windows_utc
        self._base_lb = spec.pack.base_weight_lb + spec.pack.food_container_lb
        self._init_food_g = spec.computed_initial_food_gross_lb * G_PER_LB
        self._init_fuel_g = spec.pack.stove_fuel_start_g
        self._max_water_l = spec.pack.max_water_capacity_l
        self._drink_trail = (
            spec.pack.drink_l_per_hr_trail
            if spec.pack.drink_l_per_hr_trail is not None
            else cfg.energy.default_drink_l_per_hr_trail
        )
        self._drink_camp = (
            spec.pack.drink_l_per_hr_camp
            if spec.pack.drink_l_per_hr_camp is not None
            else cfg.energy.default_drink_l_per_hr_camp
        )

        self._ramps: list[tuple[float, float, float, float, float, float, float, float]] = []
        self._steps: list[tuple[float, str, float, float, float, float]] = []
        self._water_events: list[tuple[float, float | None, float | None, float | None]] = []
        self._water_segments: list[tuple[float, float, float | None, float | None]] = []
        self._eat_water_draws: list[tuple[float, float]] = []
        self._intake_spans: list[tuple[float, float, float, float]] = []

        self._build_schedule()
        self._steps.sort(key=lambda x: x[0])
        self._water_events.sort(key=lambda x: x[0])
        self._eat_water_draws.sort(key=lambda x: x[0])
        self._build_water_segments()

    def _day_bounds_utc(self, date_str: str) -> tuple[float, float]:
        """Return ``(day_start_ts, day_end_ts)`` in UTC seconds for ``date_str``."""
        d0 = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=self._local_tz)
        d1 = d0 + timedelta(days=1)
        return d0.timestamp(), d1.timestamp()

    def _default_window_for_phase(self, date_str: str, phase: str) -> tuple[float, float]:
        """Map an undated intake phase to a UTC ``(t0, t1)`` interval."""
        d0, d1 = self._day_bounds_utc(date_str)
        tw = self._trail_windows.get(date_str)
        if phase == "trail" and tw is not None and tw[1] > tw[0]:
            return tw
        if phase == "pre_hike":
            if tw is not None:
                return max(d0, tw[0] - 7200.0), tw[0]
            return d0 + 7.0 * 3600.0, d0 + 9.0 * 3600.0
        if phase == "camp":
            if tw is not None:
                return tw[1], min(d1, tw[1] + 7200.0)
            return d0 + 18.0 * 3600.0, d0 + 20.0 * 3600.0
        if phase == "post_hike":
            if tw is not None:
                return tw[1], min(d1, tw[1] + 10800.0)
            return d0 + 17.0 * 3600.0, d0 + 20.0 * 3600.0
        return d0 + 9.0 * 3600.0, d0 + 15.0 * 3600.0

    def _build_schedule(self) -> None:
        """Convert all intake, water, and pack events into sorted UTC steps and ramps."""
        for date_str, dplan in sorted(self._spec.days.items()):
            tw = self._trail_windows.get(date_str)
            d0, _d1 = self._day_bounds_utc(date_str)

            for ev in dplan.intake:
                fuel_g = ev.boils * self._spec.pack.stove_fuel_g_per_boil
                w_mix_l = ev.water_mix_ml / 1000.0
                if ev.time_local is not None:
                    ts = ev.time_local.timestamp()
                    self._intake_spans.append((ts, ts, ev.kcal, ev.carbs_g))
                    if ev.carried:
                        self._steps.append((ts, "eat", ev.net_g, ev.packaging_g, fuel_g, w_mix_l))
                        if w_mix_l > 0.0:
                            self._eat_water_draws.append((ts, w_mix_l))
                else:
                    t0, t1 = self._default_window_for_phase(date_str, ev.phase)
                    self._intake_spans.append((t0, t1, ev.kcal, ev.carbs_g))
                    if ev.carried:
                        self._ramps.append((t0, t1, ev.net_g, ev.packaging_g, fuel_g, w_mix_l, ev.kcal, ev.carbs_g))

            for we in dplan.water:
                if we.time_local is not None:
                    ts = we.time_local.timestamp()
                elif tw is not None:
                    ts = tw[1]
                else:
                    ts = d0 + 12.0 * 3600.0

                if we.remaining_l is not None or we.refill_to_l is not None or we.add_l is not None:
                    self._water_events.append((ts, we.remaining_l, we.refill_to_l, we.add_l))
                if we.trash_drop:
                    td_g = (we.trash_drop_lb * G_PER_LB) if we.trash_drop_lb is not None else -1.0
                    self._steps.append((ts, "trash_drop", td_g, 0.0, 0.0, 0.0))

            for pe in dplan.pack_events:
                if pe.time_local is not None:
                    ts = pe.time_local.timestamp()
                elif tw is not None:
                    ts = tw[1]
                else:
                    ts = d0 + 16.0 * 3600.0
                if pe.kind == "trash_drop":
                    self._steps.append((ts, "trash_drop", abs(pe.delta_lb) * G_PER_LB, 0.0, 0.0, 0.0))
                elif pe.kind == "food_giveaway":
                    self._steps.append((ts, "food_giveaway", abs(pe.delta_lb) * G_PER_LB, 0.0, 0.0, 0.0))
                else:
                    self._steps.append((ts, "pack_delta", pe.delta_lb, 0.0, 0.0, 0.0))

    def _water_drain_between(self, t_a: float, t_b: float) -> float:
        """Compute estimated drinking + ramp water-mix depletion (liters) over ``[t_a, t_b]``."""
        if t_b <= t_a:
            return 0.0

        trail_sec = 0.0
        for w0, w1 in self._trail_windows.values():
            ov = min(t_b, w1) - max(t_a, w0)
            if ov > 0.0:
                trail_sec += ov

        total_sec = t_b - t_a
        non_trail_sec = max(0.0, total_sec - trail_sec)
        awake_camp_sec = non_trail_sec * (15.5 / 24.0)
        drink_l = (trail_sec / 3600.0) * self._drink_trail + (awake_camp_sec / 3600.0) * self._drink_camp

        mix_l = 0.0
        for r0, r1, _ng, _pg, _fg, w_mix_l, _kc, _cg in self._ramps:
            if w_mix_l <= 0.0 or r1 <= r0:
                continue
            ov = min(t_b, r1) - max(t_a, r0)
            if ov > 0.0:
                mix_l += w_mix_l * (ov / (r1 - r0))

        for e_ts, e_mix_l in self._eat_water_draws:
            if t_a < e_ts <= t_b:
                mix_l += e_mix_l

        return drink_l + mix_l

    def _build_water_segments(self) -> None:
        """Build piecewise water-carry segments honoring observed ``remaining_l`` anchors."""
        if self._trail_windows:
            t_origin = min(w0 for w0, _ in self._trail_windows.values())
        elif self._water_events:
            t_origin = self._water_events[0][0]
        elif self._steps:
            t_origin = self._steps[0][0]
        else:
            return

        cur_t = t_origin
        cur_w = max(0.0, min(self._max_water_l, self._spec.pack.initial_water_l))
        self._water_segments = []

        for ts, rem_l, refill_l, add_l in self._water_events:
            if ts < cur_t:
                # Pre-trailhead update before origin
                if refill_l is not None:
                    cur_w = max(0.0, min(self._max_water_l, refill_l))
                elif rem_l is not None:
                    cur_w = max(0.0, min(self._max_water_l, rem_l))
                elif add_l is not None:
                    cur_w = max(0.0, min(self._max_water_l, cur_w + add_l))
                continue

            if rem_l is not None:
                arr_w = max(0.0, min(self._max_water_l, rem_l))
                self._water_segments.append((cur_t, cur_w, ts, arr_w))
            else:
                arr_w = max(0.0, cur_w - self._water_drain_between(cur_t, ts))
                self._water_segments.append((cur_t, cur_w, ts, None))

            if refill_l is not None:
                cur_w = max(0.0, min(self._max_water_l, refill_l))
            elif add_l is not None:
                cur_w = max(0.0, min(self._max_water_l, arr_w + add_l))
            else:
                cur_w = arr_w
            cur_t = ts

        self._water_segments.append((cur_t, cur_w, None, None))

    def _water_at(self, t_utc: float) -> float:
        """Evaluate carried water (liters) at ``t_utc`` using anchored or rate-based segments."""
        if not self._water_segments:
            return max(0.0, min(self._max_water_l, self._spec.pack.initial_water_l))
        if t_utc <= self._water_segments[0][0]:
            return self._water_segments[0][1]

        for t_a, w_start, t_b, w_end in self._water_segments:
            if t_b is None:
                return max(0.0, w_start - self._water_drain_between(t_a, t_utc))
            if t_utc < t_b:
                if t_utc <= t_a:
                    return w_start
                if w_end is not None:
                    total_drain = self._water_drain_between(t_a, t_b)
                    if total_drain > 1e-9:
                        frac = self._water_drain_between(t_a, t_utc) / total_drain
                    else:
                        frac = (t_utc - t_a) / max(1.0, t_b - t_a)
                    frac = max(0.0, min(1.0, frac))
                    return max(0.0, min(self._max_water_l, w_start + (w_end - w_start) * frac))
                return max(0.0, w_start - self._water_drain_between(t_a, t_utc))

        last_t, last_w, _, _ = self._water_segments[-1]
        return max(0.0, last_w - self._water_drain_between(last_t, t_utc))

    def evaluate(self, t_utc: float) -> PackMassBreakdown:
        """Return the exact ``PackMassBreakdown`` (in pounds) at UTC timestamp ``t_utc``."""
        food_g = self._init_food_g
        trash_g = 0.0
        fuel_g = self._init_fuel_g
        pack_delta_lb = 0.0

        for r0, r1, net_g, pkg_g, r_fuel_g, _w_mix_l, _kc, _cg in self._ramps:
            if t_utc <= r0:
                continue
            frac = 1.0 if (r1 <= r0 or t_utc >= r1) else (t_utc - r0) / (r1 - r0)
            food_g -= (net_g + pkg_g) * frac
            trash_g += pkg_g * frac
            fuel_g -= r_fuel_g * frac

        for ts, kind, v1, v2, v3, _v4 in self._steps:
            if ts > t_utc:
                break
            if kind == "eat":
                food_g -= (v1 + v2)
                trash_g += v2
                fuel_g -= v3
            elif kind == "trash_drop":
                if v1 < 0.0:
                    trash_g = 0.0
                else:
                    used_from_trash = min(trash_g, v1)
                    trash_g -= used_from_trash
                    rem_g = v1 - used_from_trash
                    if rem_g > 0.0:
                        pack_delta_lb -= rem_g / G_PER_LB
            elif kind == "food_giveaway":
                food_g -= v1
            elif kind == "pack_delta":
                pack_delta_lb += v1

        water_l = self._water_at(t_utc)

        food_lb = max(0.0, food_g / G_PER_LB)
        trash_lb = max(0.0, trash_g / G_PER_LB)
        fuel_lb = max(0.0, fuel_g / G_PER_LB)
        water_lb = max(0.0, water_l * WATER_KG_PER_L * KG_TO_LB)
        total_lb = max(0.0, self._base_lb + food_lb + trash_lb + fuel_lb + water_lb + pack_delta_lb)

        return PackMassBreakdown(
            total_lb=total_lb,
            base_and_container_lb=self._base_lb,
            food_rem_lb=food_lb,
            trash_lb=trash_lb,
            fuel_lb=fuel_lb,
            water_lb=water_lb,
            pack_delta_lb=pack_delta_lb,
        )

    def intake_in_window(self, t0: float, t1: float) -> tuple[float, float]:
        """Return pro-rated ``(kcal, carbs_g)`` consumed during ``[t0, t1]``."""
        kcal = 0.0
        carbs = 0.0
        for s0, s1, ek, ec in self._intake_spans:
            if s1 <= s0:
                if t0 <= s0 < t1:
                    kcal += ek
                    carbs += ec
            else:
                ov = min(t1, s1) - max(t0, s0)
                if ov > 0.0:
                    frac = ov / (s1 - s0)
                    kcal += ek * frac
                    carbs += ec * frac
        return kcal, carbs


# =============================================================================
# Core Analysis Engine
# =============================================================================


def _smooth_elevations_m(eles_m: list[float | None], window: int) -> list[float | None]:
    """Apply centered rolling-average smoothing to a list of GPX elevations (meters)."""
    n = len(eles_m)
    if window <= 1 or n < 3:
        return list(eles_m)
    half = window // 2
    out: list[float | None] = []
    for i in range(n):
        if eles_m[i] is None:
            out.append(None)
            continue
        vals = [eles_m[j] for j in range(max(0, i - half), min(n, i + half + 1)) if eles_m[j] is not None]
        out.append(sum(vals) / len(vals) if vals else eles_m[i])
    return out


def _parse_hhmm_hours(spec: str) -> float:
    """Convert ``'HH:MM'`` into fractional hours since midnight."""
    parts = str(spec).strip().split(":")
    h = int(parts[0])
    m = int(parts[1]) if len(parts) > 1 else 0
    return h + m / 60.0


def _sleep_overlap_seconds(
    day_start: datetime,
    day_end: datetime,
    default_sleep_window: tuple[str, str],
    trail_windows_utc: list[tuple[float, float]],
    bio_sleep_sec: float | None,
) -> float:
    """Estimate sleep seconds for ``[day_start, day_end]`` excluding any GPX hiking overlap."""
    if bio_sleep_sec is not None and bio_sleep_sec > 0.0:
        return min(14.0 * 3600.0, bio_sleep_sec)

    h_start = _parse_hhmm_hours(default_sleep_window[0])
    h_end = _parse_hhmm_hours(default_sleep_window[1])
    spans: list[tuple[float, float]] = []
    d0 = day_start.timestamp()
    d1 = day_end.timestamp()
    if h_start > h_end:
        spans.append((d0, d0 + h_end * 3600.0))
        spans.append((d0 + h_start * 3600.0, d1))
    else:
        spans.append((d0 + h_start * 3600.0, d0 + h_end * 3600.0))

    total = 0.0
    for s0, s1 in spans:
        dur = max(0.0, s1 - s0)
        for tw0, tw1 in trail_windows_utc:
            ov = min(s1, tw1) - max(s0, tw0)
            if ov > 0.0:
                dur = max(0.0, dur - ov)
        total += dur
    return total


def analyze_trip_energy(
    cfg: CairnConfig,
    gpx_tracks: list[dict[str, Any]] | None = None,
    bio_report: TripBiometricsReport | None = None,
    weather_report: TripWeatherReport | None = None,
    fuel_log_path: Path | None = None,
    include_tef: bool | None = None,
    spec_override: FuelLogSpec | None = None,
    tef_fraction_override: float | None = None,
) -> TripEnergyReport | None:
    """Analyze trip metabolic burn, pack-weight decay, and energy balance.

    Returns ``None`` silently when ``energy.enabled`` is ``False``, no
    ``fuel_log.yml`` exists, or no GPX tracks are available.
    """
    if not cfg.energy.enabled:
        return None

    spec = spec_override if spec_override is not None else load_fuel_log(cfg, fuel_log_path=fuel_log_path)
    if spec is None:
        return None

    if gpx_tracks is None:
        gpx_tracks = load_gpx_dir_resolved(cfg.paths.gpx_dir, cfg)
    if not gpx_tracks:
        return None

    if tef_fraction_override is not None:
        tef_frac = max(0.0, float(tef_fraction_override))
        eff_tef = tef_frac > 0.0
    else:
        eff_tef = cfg.energy.include_tef if include_tef is None else include_tef
        tef_frac = cfg.energy.tef_fraction if eff_tef else 0.0

    if bio_report is None and cfg.biometrics.enabled:
        bio_report = analyze_trip_biometrics(cfg, gpx_tracks=gpx_tracks)

    bio_days_by_date = {d.date_str: d for d in bio_report.days} if bio_report is not None else {}
    bio_hourly_by_ts: dict[int, Any] = {}
    if bio_report is not None:
        for hr in bio_report.hourly_rows:
            bio_hourly_by_ts[int(hr.hour_local.timestamp())] = hr

    local_tz = cfg.trip.tz
    trail_windows_utc: dict[str, tuple[float, float]] = {}
    tracks_by_date: dict[str, dict[str, Any]] = {}
    for trk in gpx_tracks:
        pts = trk.get("points") or []
        if not pts:
            continue
        t0_dt = pts[0].get("time_utc") or pts[0].get("time")
        date_str = str(
            trk.get("date_local")
            or trk.get("date")
            or (t0_dt.astimezone(local_tz).strftime("%Y-%m-%d") if t0_dt is not None else "")
        )
        if not date_str:
            continue
        tracks_by_date[date_str] = trk
        trail_windows_utc[date_str] = (float(pts[0]["ts"]), float(pts[-1]["ts"]))

    if not tracks_by_date:
        return None

    state_tl = _PackStateTimeline(spec, cfg, trail_windows_utc)
    athlete = spec.athlete
    body_kg = athlete.body_weight_kg
    bmr_per_sec = athlete.bmr_kcal_per_sec
    m_rest = athlete.m_rest_w_per_kg
    stand_w = cfg.energy.standing_cost_w_per_kg
    grade_clamp = cfg.energy.grade_clamp_pct
    max_speed = cfg.energy.max_walk_speed_mps
    min_speed_mph = cfg.telemetry.moving_min_speed_mph
    max_gap_sec = cfg.telemetry.max_moving_gap_sec
    min_grade_ft = cfg.telemetry.min_grade_step_ft

    day_summaries: list[DayEnergySummary] = []
    hourly_rows: list[HourlyEnergyRow] = []
    segment_burns: dict[str, tuple[tuple[float, float, float, float, float], ...]] = {}

    cum_net_kcal = 0.0
    trip_peak_pack_lb = 0.0
    has_cgm_any = False
    has_hr_any = False

    for day_idx, date_str in enumerate(sorted(tracks_by_date.keys()), start=1):
        trk = tracks_by_date[date_str]
        pts = trk["points"]
        route_title = str(trk.get("route_title") or trk.get("name") or f"Day {day_idx}")
        dplan = spec.days.get(date_str)
        terrain_factor = (
            dplan.terrain_factor
            if (dplan is not None and dplan.terrain_factor is not None)
            else spec.pack.default_terrain_factor
        )
        bio_day = bio_days_by_date.get(date_str)
        veh_speed_mph = cfg.biometrics.vehicle_min_speed_mph

        # Detect dense recorded tracks vs sparse photo-synthesized tracks so long
        # inter-photo breadcrumb chords are not misclassified as stationary rest.
        step_dts = [float(pts[k + 1]["ts"]) - float(pts[k]["ts"]) for k in range(len(pts) - 1) if pts[k + 1]["ts"] > pts[k]["ts"]]
        is_dense_track = (statistics.median(step_dts) <= 120.0) if step_dts else True

        raw_eles_m = [
            (float(p["ele_ft"]) / FT_PER_M) if p.get("ele_ft") is not None else None
            for p in pts
        ]
        sm_eles_m = _smooth_elevations_m(raw_eles_m, cfg.telemetry.ele_smooth_window)

        # Precompute cumulative 2D distance (m) for rolling-window grade on short dense steps
        cum_d_m = [0.0]
        for k in range(len(pts) - 1):
            cum_d_m.append(cum_d_m[-1] + haversine_m(pts[k]["lat"], pts[k]["lon"], pts[k + 1]["lat"], pts[k + 1]["lon"]))
        min_grade_m = max(12.0, min_grade_ft / FT_PER_M)

        day_start_loc = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=local_tz)
        day_end_loc = day_start_loc + timedelta(days=1)
        hour_buckets: dict[int, dict[str, float]] = {}
        for h in range(24):
            h_dt = day_start_loc + timedelta(hours=h)
            hour_buckets[int(h_dt.timestamp())] = {
                "trail_lcda": 0.0,
                "trail_rest": 0.0,
                "camp_active": 0.0,
                "camp_rest": 0.0,
                "sleep": 0.0,
                "vehicle": 0.0,
                "trail_sec": 0.0,
                "veh_sec": 0.0,
            }

        def _add_to_hours(t0: float, t1: float, bucket_key: str, kcal_val: float, track_key: str | None = None) -> None:
            """Pro-rate ``kcal_val`` across overlapping local hour buckets."""
            span = t1 - t0
            if span <= 0.0:
                return
            for h_ts, hb in hour_buckets.items():
                ov = min(t1, h_ts + 3600.0) - max(t0, float(h_ts))
                if ov > 0.0:
                    hb[bucket_key] += kcal_val * (ov / span)
                    if track_key is not None:
                        hb[track_key] += ov

        moving_sec = 0.0
        trail_rest_sec = 0.0
        vehicle_sec = 0.0
        trail_moving_kcal = 0.0
        trail_active_kcal = 0.0
        trail_rest_kcal = 0.0
        vehicle_kcal = 0.0
        dist_m_tot = 0.0
        ascent_ft = 0.0
        descent_ft = 0.0
        last_ele_ft: float | None = None
        deadband_ft = cfg.telemetry.ele_deadband_ft
        seg_records: list[tuple[float, float, float, float, float]] = []

        pack_samples: list[float] = []
        water_samples: list[float] = []

        t_gpx0, t_gpx1 = float(pts[0]["ts"]), float(pts[-1]["ts"])
        st_start = state_tl.evaluate(t_gpx0)
        st_end = state_tl.evaluate(t_gpx1)
        pack_samples.extend([st_start.total_lb, st_end.total_lb])
        water_samples.extend([st_start.water_lb * LB_TO_KG, st_end.water_lb * LB_TO_KG])

        for i in range(len(pts) - 1):
            p0, p1 = pts[i], pts[i + 1]
            t0, t1 = float(p0["ts"]), float(p1["ts"])
            dt = t1 - t0
            if dt <= 0.0:
                continue

            d_m = haversine_m(p0["lat"], p0["lon"], p1["lat"], p1["lon"])
            dist_m_tot += d_m
            e0_m, e1_m = sm_eles_m[i], sm_eles_m[i + 1]
            if e0_m is not None:
                e0_ft = e0_m * FT_PER_M
                if last_ele_ft is None:
                    last_ele_ft = e0_ft
                elif e1_m is not None:
                    e1_ft = e1_m * FT_PER_M
                    diff_ft = e1_ft - last_ele_ft
                    if diff_ft >= deadband_ft:
                        ascent_ft += diff_ft
                        last_ele_ft = e1_ft
                    elif diff_ft <= -deadband_ft:
                        descent_ft += -diff_ft
                        last_ele_ft = e1_ft

            t_mid = 0.5 * (t0 + t1)
            st_mid = state_tl.evaluate(t_mid)
            pack_samples.append(st_mid.total_lb)
            water_samples.append(st_mid.water_lb * LB_TO_KG)
            load_ratio = (st_mid.total_lb * LB_TO_KG) / max(1.0, body_kg)

            speed_mps = d_m / dt
            speed_mph = (d_m / M_PER_MI) / (dt / 3600.0)
            is_vehicle = speed_mph >= veh_speed_mph
            is_rest = (speed_mph < min_speed_mph) or (is_dense_track and dt > max_gap_sec)

            if is_vehicle:
                vehicle_sec += dt
                vk = dt * bmr_per_sec * cfg.energy.vehicle_bmr_multiplier
                vehicle_kcal += vk
                _add_to_hours(t0, t1, "vehicle", vk, "veh_sec")
                seg_records.append((t0, t1, vk, max(0.0, vk - dt * bmr_per_sec), st_mid.total_lb))
            elif is_rest:
                trail_rest_sec += dt
                if spec.pack.rest_pack_off:
                    rk = dt * bmr_per_sec * cfg.energy.camp_rest_bmr_multiplier
                else:
                    w_kg = looney_lcda_w_per_kg(
                        0.0, 0.0, load_ratio, terrain_factor, m_rest, stand_w, grade_clamp, max_speed
                    )
                    rk = (body_kg * w_kg * dt) / J_PER_KCAL
                trail_rest_kcal += rk
                _add_to_hours(t0, t1, "trail_rest", rk, "trail_sec")
                seg_records.append((t0, t1, rk, max(0.0, rk - dt * bmr_per_sec), st_mid.total_lb))
            else:
                moving_sec += dt
                if e0_m is not None and e1_m is not None and m_to_ft(d_m) >= min_grade_ft:
                    grade_pct = 100.0 * (e1_m - e0_m) / max(0.1, d_m)
                else:
                    # Expand symmetrically across neighboring points until spanning >= min_grade_m
                    lo_i, hi_i = i, i + 1
                    n_pts = len(pts)
                    while (cum_d_m[hi_i] - cum_d_m[lo_i]) < min_grade_m and (hi_i - lo_i) < 16:
                        moved = False
                        if lo_i > 0 and (float(pts[lo_i]["ts"]) - float(pts[lo_i - 1]["ts"])) <= max_gap_sec:
                            lo_i -= 1
                            moved = True
                        if (
                            (cum_d_m[hi_i] - cum_d_m[lo_i]) < min_grade_m
                            and hi_i + 1 < n_pts
                            and (float(pts[hi_i + 1]["ts"]) - float(pts[hi_i]["ts"])) <= max_gap_sec
                        ):
                            hi_i += 1
                            moved = True
                        if not moved:
                            break
                    span_m = cum_d_m[hi_i] - cum_d_m[lo_i]
                    elo, ehi = sm_eles_m[lo_i], sm_eles_m[hi_i]
                    if elo is not None and ehi is not None and span_m >= (min_grade_ft / FT_PER_M):
                        grade_pct = 100.0 * (ehi - elo) / span_m
                    else:
                        grade_pct = 0.0
                w_kg = looney_lcda_w_per_kg(
                    speed_mps, grade_pct, load_ratio, terrain_factor, m_rest, stand_w, grade_clamp, max_speed
                )
                gk = (body_kg * w_kg * dt) / J_PER_KCAL
                ak = max(0.0, gk - dt * bmr_per_sec)
                trail_moving_kcal += gk
                trail_active_kcal += ak
                _add_to_hours(t0, t1, "trail_lcda", gk, "trail_sec")
                seg_records.append((t0, t1, gk, ak, st_mid.total_lb))

        segment_burns[date_str] = tuple(seg_records)

        gpx_covered_sec = moving_sec + trail_rest_sec + vehicle_sec
        off_gpx_sec = max(0.0, 86400.0 - gpx_covered_sec)

        bio_sleep_sec = (
            bio_day.sleep_total_min * 60.0
            if (bio_day is not None and bio_day.sleep_total_min is not None and bio_day.sleep_total_min > 0)
            else None
        )
        sleep_sec = min(
            off_gpx_sec,
            _sleep_overlap_seconds(
                day_start_loc,
                day_end_loc,
                cfg.energy.default_sleep_window,
                [(t_gpx0, t_gpx1)],
                bio_sleep_sec,
            ),
        )
        awake_camp_sec = max(0.0, off_gpx_sec - sleep_sec)

        camp_steps = bio_day.off_trail_steps if bio_day is not None else 0
        camp_active_sec = min(awake_camp_sec, (camp_steps / 90.0) * 60.0) if camp_steps > 0 else 0.0
        camp_rest_sec = max(0.0, awake_camp_sec - camp_active_sec)

        sleep_kcal = sleep_sec * bmr_per_sec * cfg.energy.sleep_bmr_multiplier
        camp_rest_kcal = camp_rest_sec * bmr_per_sec * cfg.energy.camp_rest_bmr_multiplier
        if camp_active_sec > 0.0:
            w_camp = looney_lcda_w_per_kg(1.1, 0.0, 0.0, 1.1, m_rest, stand_w, grade_clamp, max_speed)
            camp_active_kcal = (body_kg * w_camp * camp_active_sec) / J_PER_KCAL
        else:
            camp_active_kcal = 0.0

        h_sleep_s = _parse_hhmm_hours(cfg.energy.default_sleep_window[0])
        h_sleep_e = _parse_hhmm_hours(cfg.energy.default_sleep_window[1])
        sleep_hour_keys: list[int] = []
        camp_hour_keys: list[int] = []
        for h in range(24):
            h_ts = int((day_start_loc + timedelta(hours=h)).timestamp())
            rem_h = max(0.0, 3600.0 - hour_buckets[h_ts]["trail_sec"] - hour_buckets[h_ts]["veh_sec"])
            if rem_h <= 1.0:
                continue
            in_sleep = (h >= h_sleep_s or h < h_sleep_e) if h_sleep_s > h_sleep_e else (h_sleep_s <= h < h_sleep_e)
            if in_sleep:
                sleep_hour_keys.append(h_ts)
            else:
                camp_hour_keys.append(h_ts)

        if sleep_hour_keys:
            for h_ts in sleep_hour_keys:
                hour_buckets[h_ts]["sleep"] += sleep_kcal / len(sleep_hour_keys)
        elif camp_hour_keys:
            for h_ts in camp_hour_keys:
                hour_buckets[h_ts]["sleep"] += sleep_kcal / len(camp_hour_keys)

        if camp_hour_keys:
            for h_ts in camp_hour_keys:
                hour_buckets[h_ts]["camp_active"] += camp_active_kcal / len(camp_hour_keys)
                hour_buckets[h_ts]["camp_rest"] += camp_rest_kcal / len(camp_hour_keys)

        intake_events = dplan.intake if dplan is not None else ()
        intake_kcal = sum(e.kcal for e in intake_events)
        carried_kcal = sum(e.kcal for e in intake_events if e.carried)
        off_pack_kcal = sum(e.kcal for e in intake_events if not e.carried)
        carbs_g = sum(e.carbs_g for e in intake_events)
        fat_g = sum(e.fat_g for e in intake_events)
        protein_g = sum(e.protein_g for e in intake_events)
        sodium_mg = sum(e.sodium_mg for e in intake_events)
        caffeine_mg = sum(e.caffeine_mg for e in intake_events)

        tef_kcal = intake_kcal * tef_frac
        total_tdee = (
            trail_moving_kcal
            + trail_rest_kcal
            + vehicle_kcal
            + camp_active_kcal
            + camp_rest_kcal
            + sleep_kcal
            + tef_kcal
        )
        net_bal = intake_kcal - total_tdee
        cum_net_kcal += net_bal

        trail_hr = (moving_sec + trail_rest_sec) / 3600.0
        _trail_in_kcal, trail_carbs = state_tl.intake_in_window(t_gpx0, t_gpx1)
        trail_carbs_hr = (trail_carbs / trail_hr) if (trail_hr > 0.1 and trail_carbs > 0.0) else None
        trail_burn_hr = ((trail_moving_kcal + trail_rest_kcal) / trail_hr) if trail_hr > 0.1 else None

        hr_est_kcal: float | None = None
        cgm_trail_vals: list[float] = []
        cgm_day_vals: list[float] = []
        hr_trail_vals: list[tuple[float, float]] = []

        for h in range(24):
            h_dt = day_start_loc + timedelta(hours=h)
            h_ts = int(h_dt.timestamp())
            bh = bio_hourly_by_ts.get(h_ts)
            hb = hour_buckets[h_ts]
            if bh is not None:
                if bh.glucose_avg_mg_dl is not None:
                    has_cgm_any = True
                    cgm_day_vals.append(bh.glucose_avg_mg_dl)
                    if hb["trail_sec"] >= 600.0:
                        cgm_trail_vals.append(bh.glucose_avg_mg_dl)
                if bh.hr_avg_bpm is not None:
                    has_hr_any = True
                    if hb["trail_sec"] >= 300.0:
                        hr_trail_vals.append((bh.hr_avg_bpm, hb["trail_sec"] / 60.0))

        if hr_trail_vals:
            hr_est_kcal = sum(keytel_hr_kcal_per_min(bpm, athlete) * mins for bpm, mins in hr_trail_vals)

        cgm_trail_mean = (
            bio_day.glucose_trail_avg_mg_dl
            if (bio_day is not None and bio_day.glucose_trail_avg_mg_dl is not None)
            else (statistics.mean(cgm_trail_vals) if cgm_trail_vals else None)
        )
        cgm_trail_min = min(cgm_trail_vals) if cgm_trail_vals else None
        cgm_day_mean = (
            bio_day.glucose_avg_mg_dl
            if (bio_day is not None and bio_day.glucose_avg_mg_dl is not None)
            else (statistics.mean(cgm_day_vals) if cgm_day_vals else None)
        )
        if bio_day is not None and bio_day.glucose_min_mg_dl is not None and cgm_trail_min is None:
            cgm_trail_min = bio_day.glucose_min_mg_dl
        if cgm_day_mean is not None:
            has_cgm_any = True

        running_hr_cum = cum_net_kcal - net_bal
        for h in range(24):
            h_dt = day_start_loc + timedelta(hours=h)
            h_ts = int(h_dt.timestamp())
            hb = hour_buckets[h_ts]
            st_h = state_tl.evaluate(h_ts + 1800.0)
            h_intake, h_carbs = state_tl.intake_in_window(float(h_ts), float(h_ts + 3600))
            h_tef = h_intake * tef_frac
            h_burn = (
                hb["trail_lcda"]
                + hb["trail_rest"]
                + hb["camp_active"]
                + hb["camp_rest"]
                + hb["sleep"]
                + hb["vehicle"]
                + h_tef
            )
            h_net = h_intake - h_burn
            running_hr_cum += h_net

            if hb["veh_sec"] >= 1800.0:
                h_phase = "vehicle"
            elif hb["trail_sec"] >= 600.0:
                h_phase = "trail"
            elif hb["sleep"] > hb["camp_rest"] + hb["camp_active"]:
                h_phase = "sleep"
            else:
                h_phase = "camp"

            bh = bio_hourly_by_ts.get(h_ts)
            hourly_rows.append(
                HourlyEnergyRow(
                    hour_local=h_dt,
                    date_str=date_str,
                    phase=h_phase,
                    pack_weight_lb=st_h.total_lb,
                    water_l=st_h.water_lb * LB_TO_KG,
                    food_rem_lb=st_h.food_rem_lb,
                    trash_lb=st_h.trash_lb,
                    trail_lcda_kcal=hb["trail_lcda"],
                    trail_rest_kcal=hb["trail_rest"],
                    camp_active_kcal=hb["camp_active"],
                    camp_rest_kcal=hb["camp_rest"],
                    sleep_kcal=hb["sleep"],
                    vehicle_kcal=hb["vehicle"],
                    tef_kcal=h_tef,
                    total_burn_kcal=h_burn,
                    intake_kcal=h_intake,
                    carbs_g=h_carbs,
                    net_kcal=h_net,
                    cumulative_net_kcal=running_hr_cum,
                    hr_avg_bpm=bh.hr_avg_bpm if bh is not None else None,
                    cgm_avg_mg_dl=bh.glucose_avg_mg_dl if bh is not None else None,
                    base_weight_lb=max(0.0, st_h.base_and_container_lb + st_h.pack_delta_lb),
                )
            )

        day_peak_pack = max(pack_samples)
        trip_peak_pack_lb = max(trip_peak_pack_lb, day_peak_pack)

        day_summaries.append(
            DayEnergySummary(
                day_num=day_idx,
                date_str=date_str,
                route_title=route_title,
                terrain_factor=terrain_factor,
                distance_mi=m_to_mi(dist_m_tot),
                ascent_ft=ascent_ft,
                descent_ft=descent_ft,
                moving_min=moving_sec / 60.0,
                trail_rest_min=trail_rest_sec / 60.0,
                vehicle_min=vehicle_sec / 60.0,
                camp_active_min=camp_active_sec / 60.0,
                camp_rest_min=camp_rest_sec / 60.0,
                sleep_min=sleep_sec / 60.0,
                pack_start_lb=st_start.total_lb,
                pack_end_lb=st_end.total_lb,
                pack_min_lb=min(pack_samples),
                pack_max_lb=day_peak_pack,
                water_start_l=st_start.water_lb * LB_TO_KG,
                water_max_l=max(water_samples),
                food_start_lb=st_start.food_rem_lb,
                food_end_lb=st_end.food_rem_lb,
                trash_end_lb=st_end.trash_lb,
                trail_moving_kcal=trail_moving_kcal,
                trail_active_kcal=trail_active_kcal,
                trail_rest_kcal=trail_rest_kcal,
                vehicle_kcal=vehicle_kcal,
                camp_active_kcal=camp_active_kcal,
                camp_rest_kcal=camp_rest_kcal,
                sleep_kcal=sleep_kcal,
                tef_kcal=tef_kcal,
                total_tdee_kcal=total_tdee,
                intake_kcal=intake_kcal,
                carried_intake_kcal=carried_kcal,
                off_pack_intake_kcal=off_pack_kcal,
                net_balance_kcal=net_bal,
                cumulative_balance_kcal=cum_net_kcal,
                carbs_g=carbs_g,
                fat_g=fat_g,
                protein_g=protein_g,
                sodium_mg=sodium_mg,
                caffeine_mg=caffeine_mg,
                trail_carbs_g_per_hr=trail_carbs_hr,
                trail_burn_kcal_per_hr=trail_burn_hr,
                hr_est_trail_kcal=hr_est_kcal,
                garmin_active_kcal=None,
                cgm_trail_mean_mg_dl=cgm_trail_mean,
                cgm_trail_min_mg_dl=cgm_trail_min,
                cgm_day_mean_mg_dl=cgm_day_mean,
                notes=dplan.notes if dplan is not None else "",
            )
        )

    tot_tdee = sum(d.total_tdee_kcal for d in day_summaries)
    tot_intake = sum(d.intake_kcal for d in day_summaries)
    tot_net = tot_intake - tot_tdee

    return TripEnergyReport(
        spec=spec,
        tz_label=cfg.trip.tz_label,
        include_tef=eff_tef,
        tef_fraction=tef_frac,
        days=tuple(day_summaries),
        hourly_rows=tuple(hourly_rows),
        total_tdee_kcal=tot_tdee,
        total_intake_kcal=tot_intake,
        total_net_balance_kcal=tot_net,
        total_trail_moving_kcal=sum(d.trail_moving_kcal for d in day_summaries),
        total_trail_active_kcal=sum(d.trail_active_kcal for d in day_summaries),
        total_tef_kcal=sum(d.tef_kcal for d in day_summaries),
        pack_start_lb=day_summaries[0].pack_start_lb,
        pack_end_lb=day_summaries[-1].pack_end_lb,
        pack_peak_lb=trip_peak_pack_lb,
        has_biometrics=bio_report is not None,
        has_cgm=has_cgm_any,
        has_hr=has_hr_any,
        _state_timeline=state_tl,
        _segment_burns=segment_burns,
    )


def compute_unit_energy_slice(
    report: TripEnergyReport,
    date_str: str,
    unit_id: str,
    t_start_utc: float,
    t_end_utc: float,
) -> UnitEnergySlice | None:
    """Compute pack weight, LCDA burn, and intake for a single story unit time window."""
    if report._state_timeline is None or t_end_utc <= t_start_utc:
        return None
    segs = report._segment_burns.get(date_str)
    if not segs:
        return None

    gross = 0.0
    active = 0.0
    for s0, s1, gk, ak, _plb in segs:
        ov = min(t_end_utc, s1) - max(t_start_utc, s0)
        if ov > 0.0 and s1 > s0:
            frac = ov / (s1 - s0)
            gross += gk * frac
            active += ak * frac

    st0 = report._state_timeline.evaluate(t_start_utc)
    st1 = report._state_timeline.evaluate(t_end_utc)
    u_kcal, u_carbs = report._state_timeline.intake_in_window(t_start_utc, t_end_utc)
    dur_hr = max(1.0 / 60.0, (t_end_utc - t_start_utc) / 3600.0)

    return UnitEnergySlice(
        unit_id=unit_id,
        pack_start_lb=st0.total_lb,
        pack_end_lb=st1.total_lb,
        gross_kcal=gross,
        active_kcal=active,
        burn_kcal_per_hr=gross / dur_hr,
        intake_kcal=u_kcal,
        carbs_g=u_carbs,
    )


# =============================================================================
# Markdown Formatters, Snapshot & Wide CSV Export
# =============================================================================


def format_energy_log_markdown(report: TripEnergyReport) -> str:
    """Render the standalone ``output/energy_log.md`` metabolic and pack-weight report."""
    ath = report.spec.athlete
    pk = report.spec.pack
    tef_note = f"ON ({report.tef_fraction * 100:.0f}% of intake)" if report.include_tef else "OFF"
    lines = [
        "# Trip Energy, Fueling & Pack-Weight Log",
        "",
        f"- **Model:** USARIEM Looney LCDA (unified standing + graded load carriage) | **TEF:** {tef_note}",
        f"- **Athlete:** {ath.body_weight_lb:.1f} lb ({ath.body_weight_kg:.1f} kg), "
        f"{ath.height_in:.1f} in, age {ath.age} ({ath.sex}) | **BMR:** {ath.bmr_kcal_day:,.0f} kcal/day",
        f"- **Pack Baseline:** base {pk.base_weight_lb:.1f} lb + containers {pk.food_container_lb:.1f} lb + "
        f"food {report.spec.computed_initial_food_gross_lb:.2f} lb + initial water {pk.initial_water_l:.1f} L "
        f"-> **Start {report.pack_start_lb:.1f} lb**, **Peak {report.pack_peak_lb:.1f} lb**, **Exit {report.pack_end_lb:.1f} lb**",
        f"- **Trip Energy Balance:** TDEE **{report.total_tdee_kcal:,.0f} kcal** (trail active {report.total_trail_active_kcal:,.0f}, "
        f"TEF {report.total_tef_kcal:,.0f}) vs. Intake **{report.total_intake_kcal:,.0f} kcal** -> "
        f"Net **{report.total_net_balance_kcal:+,.0f} kcal**",
        "",
        "## Daily Energy Balance & Pack Weight",
        "",
        "| Day | Date | Route | Dist | Gain / Loss | Pack Start→End (Max) | Trail LCDA | Total TDEE | Intake | Net | Cumul. |",
        "| ---: | :--- | :--- | ---: | :--- | :--- | ---: | ---: | ---: | ---: | ---: |",
    ]

    for d in report.days:
        lines.append(
            f"| {d.day_num:02d} | {d.date_str} | {d.route_title} | {d.distance_mi:.2f} mi | "
            f"+{d.ascent_ft:,.0f}/-{d.descent_ft:,.0f} ft | "
            f"{d.pack_start_lb:.1f}→{d.pack_end_lb:.1f} ({d.pack_max_lb:.1f}) lb | "
            f"{d.trail_moving_kcal + d.trail_rest_kcal:,.0f} | {d.total_tdee_kcal:,.0f} | "
            f"{d.intake_kcal:,.0f} | {d.net_balance_kcal:+,.0f} | {d.cumulative_balance_kcal:+,.0f} |"
        )

    lines.extend([
        "",
        "## Daily Macronutrients, Hydration & Telemetry Cross-Check",
        "",
    ])
    hdr = "| Day | Date | Carbs | Fat | Protein | Sodium | Caffeine | Trail Carb/hr | Food End | Trash End |"
    sep = "| ---: | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"
    if report.has_cgm:
        hdr += " Trail CGM (Min) |"
        sep += " :--- |"
    if report.has_hr:
        hdr += " Keytel HR Burn |"
        sep += " ---: |"
    lines.extend([hdr, sep])

    for d in report.days:
        c_hr = f"{d.trail_carbs_g_per_hr:.0f} g/h" if d.trail_carbs_g_per_hr is not None else "—"
        row = (
            f"| {d.day_num:02d} | {d.date_str} | {d.carbs_g:.0f} g | {d.fat_g:.0f} g | {d.protein_g:.0f} g | "
            f"{d.sodium_mg:,.0f} mg | {d.caffeine_mg:.0f} mg | {c_hr} | {d.food_end_lb:.2f} lb | {d.trash_end_lb:.2f} lb |"
        )
        if report.has_cgm:
            cgm_s = (
                f"{d.cgm_trail_mean_mg_dl:.0f} ({d.cgm_trail_min_mg_dl:.0f}) mg/dL"
                if (d.cgm_trail_mean_mg_dl is not None and d.cgm_trail_min_mg_dl is not None)
                else (f"{d.cgm_day_mean_mg_dl:.0f} mg/dL (day)" if d.cgm_day_mean_mg_dl is not None else "—")
            )
            row += f" {cgm_s} |"
        if report.has_hr:
            hr_s = f"{d.hr_est_trail_kcal:,.0f} kcal" if d.hr_est_trail_kcal is not None else "—"
            row += f" {hr_s} |"
        lines.append(row)

    return "\n".join(lines) + "\n"


def format_manifest_energy_section(
    report: TripEnergyReport,
    day_num: int,
    date_str: str,
    units: list[dict[str, Any]] | None = None,
) -> tuple[list[str], dict[str, list[str]]]:
    """Build ``## Energy & Pack Weight`` lines for ``manifest.md`` and per-unit cues."""
    day_row = next((d for d in report.days if d.date_str == date_str), None)
    if day_row is None:
        return [], {}

    lines = [
        "## Energy & Pack Weight",
        "",
        f"- **Pack Weight (Day {day_num:02d}):** {day_row.pack_start_lb:.1f} → {day_row.pack_end_lb:.1f} lb "
        f"(peak {day_row.pack_max_lb:.1f} lb; water max {day_row.water_max_l:.1f} L; "
        f"remaining food {day_row.food_end_lb:.2f} lb, trash {day_row.trash_end_lb:.2f} lb)",
        f"- **Metabolic Burn (Looney LCDA, η={day_row.terrain_factor:.2f}):** "
        f"Trail {day_row.trail_moving_kcal + day_row.trail_rest_kcal:,.0f} kcal "
        f"({day_row.trail_active_kcal:,.0f} active) | Total 24h TDEE **{day_row.total_tdee_kcal:,.0f} kcal** "
        f"(TEF {day_row.tef_kcal:,.0f} kcal)",
        f"- **Fueling & Balance:** Intake **{day_row.intake_kcal:,.0f} kcal** "
        f"({day_row.carbs_g:.0f}g C / {day_row.fat_g:.0f}g F / {day_row.protein_g:.0f}g P; "
        f"{day_row.sodium_mg:,.0f} mg Na, {day_row.caffeine_mg:.0f} mg caffeine) | "
        f"Day Net **{day_row.net_balance_kcal:+,.0f} kcal** | Trip Cumulative **{day_row.cumulative_balance_kcal:+,.0f} kcal**",
    ]
    if day_row.cgm_trail_mean_mg_dl is not None:
        lines.append(
            f"- **Glycemic Context:** Trail CGM avg {day_row.cgm_trail_mean_mg_dl:.0f} mg/dL "
            f"(min {day_row.cgm_trail_min_mg_dl:.0f} mg/dL)"
            + (f" at {day_row.trail_carbs_g_per_hr:.0f} g/hr trail carbs" if day_row.trail_carbs_g_per_hr else "")
        )

    unit_cues: dict[str, list[str]] = {}
    for u in (units or []):
        uid = str(u.get("unit_id") or "")
        if not uid:
            continue
        t0_raw = u.get("time_start") or u.get("start_local") or u.get("t_start_ts")
        t1_raw = u.get("time_end") or u.get("end_local") or u.get("t_end_ts")
        if t0_raw is None or t1_raw is None:
            continue
        t0 = t0_raw.timestamp() if isinstance(t0_raw, datetime) else float(t0_raw)
        t1 = t1_raw.timestamp() if isinstance(t1_raw, datetime) else float(t1_raw)
        sl = compute_unit_energy_slice(report, date_str, uid, t0, t1)
        if sl is not None and sl.gross_kcal >= 10.0:
            unit_cues[uid] = [
                f"Pack {sl.pack_start_lb:.1f} lb | LCDA {sl.gross_kcal:.0f} kcal ({sl.burn_kcal_per_hr:.0f} kcal/hr)"
            ]

    return lines, unit_cues


def format_summary_input_energy_section(report: TripEnergyReport) -> list[str]:
    """Build a compact trip energy & pack-weight block for ``trip_summary_input.md``."""
    lines = [
        "## Trip Energy, Fueling & Pack-Weight Summary",
        "",
        f"- **Pack Weight:** Start {report.pack_start_lb:.1f} lb | Peak {report.pack_peak_lb:.1f} lb | Exit {report.pack_end_lb:.1f} lb",
        f"- **Trip Totals (Looney LCDA + TEF):** TDEE {report.total_tdee_kcal:,.0f} kcal vs. "
        f"Intake {report.total_intake_kcal:,.0f} kcal (Net {report.total_net_balance_kcal:+,.0f} kcal)",
        "",
        "| Day | Date | Pack (lb) | Trail LCDA | TDEE | Intake | Net | Cumul. |",
        "| ---: | :--- | :--- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for d in report.days:
        lines.append(
            f"| {d.day_num:02d} | {d.date_str} | {d.pack_start_lb:.1f}→{d.pack_end_lb:.1f} | "
            f"{d.trail_moving_kcal + d.trail_rest_kcal:,.0f} | {d.total_tdee_kcal:,.0f} | "
            f"{d.intake_kcal:,.0f} | {d.net_balance_kcal:+,.0f} | {d.cumulative_balance_kcal:+,.0f} |"
        )
    return lines


def export_energy_wide_csv(
    report: TripEnergyReport,
    out_path: Path,
    weather_report: TripWeatherReport | None = None,
) -> int:
    """Export an aligned hourly CSV combining pack mass, LCDA burn, intake, CGM, HR, and optional weather."""
    wx_by_ts: dict[int, Any] = {}
    if weather_report is not None:
        for wh in weather_report.hourly_rows:
            wx_by_ts[int(wh.hour_local.timestamp())] = wh

    out_path.parent.mkdir(parents=True, exist_ok=True)
    headers = [
        "ts_utc",
        f"time_local_{report.tz_label}",
        "date",
        "phase",
        "pack_weight_lb",
        "water_l",
        "food_rem_lb",
        "trash_lb",
        "trail_lcda_kcal",
        "trail_rest_kcal",
        "camp_active_kcal",
        "camp_rest_kcal",
        "sleep_kcal",
        "vehicle_kcal",
        "tef_kcal",
        "total_burn_kcal",
        "intake_kcal",
        "carbs_g",
        "net_kcal",
        "cumulative_net_kcal",
        "hr_avg_bpm",
        "cgm_avg_mg_dl",
    ]
    if weather_report is not None:
        headers.extend(["ambient_temp_f", "ambient_rh_pct"])

    with out_path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(headers)
        for hr in report.hourly_rows:
            row = [
                hr.hour_local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                hr.hour_local.strftime("%Y-%m-%d %H:%M"),
                hr.date_str,
                hr.phase,
                f"{hr.pack_weight_lb:.2f}",
                f"{hr.water_l:.2f}",
                f"{hr.food_rem_lb:.2f}",
                f"{hr.trash_lb:.2f}",
                f"{hr.trail_lcda_kcal:.1f}",
                f"{hr.trail_rest_kcal:.1f}",
                f"{hr.camp_active_kcal:.1f}",
                f"{hr.camp_rest_kcal:.1f}",
                f"{hr.sleep_kcal:.1f}",
                f"{hr.vehicle_kcal:.1f}",
                f"{hr.tef_kcal:.1f}",
                f"{hr.total_burn_kcal:.1f}",
                f"{hr.intake_kcal:.1f}",
                f"{hr.carbs_g:.1f}",
                f"{hr.net_kcal:.1f}",
                f"{hr.cumulative_net_kcal:.1f}",
                f"{hr.hr_avg_bpm:.1f}" if hr.hr_avg_bpm is not None else "",
                f"{hr.cgm_avg_mg_dl:.1f}" if hr.cgm_avg_mg_dl is not None else "",
            ]
            if weather_report is not None:
                wh = wx_by_ts.get(int(hr.hour_local.timestamp()))
                t_amb: float | None = None
                rh_amb: float | None = None
                if wh is not None:
                    t_cands = [v for v in (wh.t_a_f, wh.t_b_f) if v is not None]
                    rh_cands = [v for v in (wh.rh_a_pct, wh.rh_b_pct) if v is not None]
                    t_amb = min(t_cands) if t_cands else None
                    rh_amb = statistics.mean(rh_cands) if rh_cands else None
                row.extend([
                    f"{t_amb:.1f}" if t_amb is not None else "",
                    f"{rh_amb:.1f}" if rh_amb is not None else "",
                ])
            w.writerow(row)
    return len(report.hourly_rows)


def save_resolved_energy_snapshot(report: TripEnergyReport, out_path: Path) -> Path:
    """Save a self-contained YAML snapshot of resolved athlete, catalog, and daily energy totals."""
    used_keys = sorted({
        ev.item_key
        for d in report.spec.days.values()
        for ev in d.intake
        if ev.item_key and ev.item_key in report.spec.catalog
    })
    ath = report.spec.athlete
    pk = report.spec.pack
    payload: dict[str, Any] = {
        "schema_version": 1,
        "athlete": {
            "body_weight_lb": ath.body_weight_lb,
            "height_in": ath.height_in,
            "age": ath.age,
            "sex": ath.sex,
            "rmr_kcal_day": ath.rmr_kcal_day,
            "effective_bmr_kcal_day": round(ath.bmr_kcal_day, 1),
        },
        "pack": {
            "base_weight_lb": pk.base_weight_lb,
            "food_container_lb": pk.food_container_lb,
            "computed_initial_food_gross_lb": round(report.spec.computed_initial_food_gross_lb, 2),
            "initial_water_l": pk.initial_water_l,
            "default_terrain_factor": pk.default_terrain_factor,
        },
        "catalog_used": {
            k: {
                "label": report.spec.catalog[k].label,
                "gross_g": report.spec.catalog[k].gross_g,
                "net_g": report.spec.catalog[k].net_g,
                "kcal": report.spec.catalog[k].kcal,
                "carbs_g": report.spec.catalog[k].carbs_g,
                "fat_g": report.spec.catalog[k].fat_g,
                "protein_g": report.spec.catalog[k].protein_g,
                "sodium_mg": report.spec.catalog[k].sodium_mg,
                "caffeine_mg": report.spec.catalog[k].caffeine_mg,
                "water_mix_ml": report.spec.catalog[k].water_mix_ml,
            }
            for k in used_keys
        },
        "trip_totals": {
            "include_tef": report.include_tef,
            "tef_fraction": report.tef_fraction,
            "total_tdee_kcal": round(report.total_tdee_kcal, 1),
            "total_intake_kcal": round(report.total_intake_kcal, 1),
            "total_net_balance_kcal": round(report.total_net_balance_kcal, 1),
            "pack_start_lb": round(report.pack_start_lb, 2),
            "pack_peak_lb": round(report.pack_peak_lb, 2),
            "pack_end_lb": round(report.pack_end_lb, 2),
        },
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(dump_yaml_text(payload), encoding="utf-8")
    return out_path


# =============================================================================
# Scenario Overlays, Counterfactuals & Numeric Sensitivity Sweeps
# =============================================================================

SWEEP_PARAM_SPECS: dict[str, tuple[str, str]] = {
    "base_weight_lb": ("Base Pack Weight", "lb"),
    "food_container_lb": ("Food Container Weight", "lb"),
    "body_weight_lb": ("Body Weight", "lb"),
    "terrain_factor": ("Terrain Factor (eta)", "eta"),
    "initial_water_l": ("Initial Water Carry", "L"),
    "intake_scale": ("Carried Intake Scale", "x"),
    "tef_fraction": ("TEF Fraction", "frac"),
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
    if "terrain_factor" in sc and sc["terrain_factor"] is not None:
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
        if uniform_terrain_factor is not None:
            day_tf = uniform_terrain_factor
        if "terrain_factor" in dp and dp["terrain_factor"] is not None:
            day_tf = float(dp["terrain_factor"])

        # Intake filtering & day-level replacement/addition
        if "intake" in dp and isinstance(dp["intake"], list):
            food_inventory_modified = True
            intake_list = _parse_intake_entries(dp["intake"], date_str, spec.catalog, local_tz, src_lbl)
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
            intake_list.extend(_parse_intake_entries(dp["add_intake"], date_str, spec.catalog, local_tz, src_lbl))

        # Water replacement / addition
        if "water" in dp and isinstance(dp["water"], list):
            water_list = _parse_water_entries(dp["water"], date_str, local_tz)
        else:
            water_list = list(base_day.water if base_day is not None else ())
        if isinstance(dp.get("add_water"), list) and dp["add_water"]:
            water_list.extend(_parse_water_entries(dp["add_water"], date_str, local_tz))

        # Pack events filtering / replacement / addition
        if "pack_events" in dp and isinstance(dp["pack_events"], list):
            pe_list = _parse_pack_event_entries(dp["pack_events"], date_str, local_tz)
        else:
            pe_list = [
                pe
                for pe in (base_day.pack_events if base_day is not None else ())
                if ("all" not in drop_pe_kinds and pe.kind.lower() not in drop_pe_kinds)
            ]
        if isinstance(dp.get("add_pack_events"), list) and dp["add_pack_events"]:
            pe_list.extend(_parse_pack_event_entries(dp["add_pack_events"], date_str, local_tz))

        new_days[date_str] = DayFuelPlan(
            date_str=date_str,
            terrain_factor=day_tf,
            intake=tuple(intake_list),
            water=tuple(water_list),
            pack_events=tuple(pe_list),
            notes=str(dp.get("notes") or (base_day.notes if base_day is not None else "")).strip(),
        )

    # 5. Recompute initial carried food mass cleanly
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
    baseline_val_map: dict[str, float | None] = {
        "base_weight_lb": anchor_spec.pack.base_weight_lb,
        "food_container_lb": anchor_spec.pack.food_container_lb,
        "body_weight_lb": anchor_spec.athlete.body_weight_lb,
        "terrain_factor": anchor_spec.pack.default_terrain_factor,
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

    # Per-day Net Balance comparison
    lines.extend(["", "## Per-Day Net Caloric Balance (kcal)", ""])
    hdr = "| Day | Date | " + " | ".join(sr.label for sr in results) + " |"
    sep = "| ---: | :--- | " + " | ".join("---:" for _ in results) + " |"
    lines.extend([hdr, sep])
    for idx, bd in enumerate(base.days):
        vals = [f"{sr.report.days[idx].net_balance_kcal:+,.0f}" for sr in results]
        lines.append(f"| {bd.day_num:02d} | {bd.date_str} | " + " | ".join(vals) + " |")

    # Per-day Starting Pack Weight comparison
    lines.extend(["", "## Per-Day Starting Pack Weight (lb)", ""])
    lines.extend([hdr, sep])
    for idx, bd in enumerate(base.days):
        vals = [f"{sr.report.days[idx].pack_start_lb:.1f} lb" for sr in results]
        lines.append(f"| {bd.day_num:02d} | {bd.date_str} | " + " | ".join(vals) + " |")

    return "\n".join(lines) + "\n"


def format_sweep_markdown(sweep: SweepResult) -> str:
    """Render a 1-D numeric sensitivity sweep Markdown table with linear slope diagnostics."""
    pretty, unit = SWEEP_PARAM_SPECS.get(sweep.param_name, (sweep.param_name, sweep.param_unit))
    lines = [
        f"# Trip Energy Sensitivity Sweep: {pretty}",
        "",
        f"- **Parameter:** `{sweep.param_name}` ({unit}) | **Anchor Scenario:** {sweep.scenario_label}",
    ]
    if sweep.baseline_value is not None:
        lines.append(f"- **Baseline Value:** {sweep.baseline_value:g} {unit}")

    if len(sweep.points) >= 2:
        p0, p1 = sweep.points[0], sweep.points[-1]
        dx = p1.param_value - p0.param_value
        if abs(dx) > 1e-9:
            slope_tdee = (p1.report.total_tdee_kcal - p0.report.total_tdee_kcal) / dx
            slope_trail = (p1.report.total_trail_active_kcal - p0.report.total_trail_active_kcal) / dx
            lines.append(
                f"- **Average Sensitivity:** **{slope_tdee:+,.1f} kcal TDEE** "
                f"(**{slope_trail:+,.1f} kcal trail active**) per +1 {unit} of `{sweep.param_name}`"
            )

    lines.extend([
        "",
        f"| `{sweep.param_name}` ({unit}) | Start Pack | Exit Pack | Trail Active | Trail LCDA | TEF | Total TDEE | Intake | Trip Net | Worst Day |",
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
