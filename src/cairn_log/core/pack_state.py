"""
cairn-log :: Athlete Profile, Food Catalog & Dynamic Pack-Weight Timeline
=========================================================================

Models continuous instantaneous pack weight across multi-day backcountry trips:
  - Layers ``shared/athlete_profile.yml`` + ``shared/food_catalog.yml`` with
    per-trip ``trips/<slug>/fuel_log.yml`` (or reads the durable NAS snapshot
    ``trips/<slug>/energy/resolved_energy.yml`` when ``shared/`` is offline).
  - Tracks net food consumption, carried packaging trash accumulation and trash
    drops, water hydration drain anchored to ``remaining_l`` observations and
    meal ``water_mix_ml`` deductions, food giveaways, and gear drops.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import tzinfo
from pathlib import Path
from typing import Any, Sequence

from cairn_log.config import CairnConfig
from cairn_log.domain.constants import (
    RESOLVED_ENERGY_FILENAME,
    RESOLVED_ENERGY_RELPATH,
    TRIP_LOCK_FILENAME,
)
from cairn_log.domain.fuel_schema import validate_catalog_mapping, validate_fuel_log_dict
from cairn_log.domain.geo import G_PER_LB, KG_PER_LB, LB_PER_L_WATER
from cairn_log.domain.telemetry_models import dt_to_utc_ms
from cairn_log.domain.time_windows import local_day_bounds_utc, parse_local_hhmm
from cairn_log.domain.yaml_io import (
    coerce_yaml_bool,
    coerce_yaml_finite_float,
    coerce_yaml_int,
    load_yaml_mapping,
)


@dataclass(frozen=True)
class AthleteProfile:
    """Physiological parameters for Mifflin-St Jeor BMR, Looney LCDA, and Keytel HR."""

    body_weight_lb: float = 170.0
    height_in: float = 70.0
    age: int = 35
    sex: str = "male"
    rmr_kcal_day: float | None = None
    vo2_max: float | None = None

    @property
    def body_weight_kg(self) -> float:
        """Athlete body mass in kilograms."""
        return self.body_weight_lb * KG_PER_LB

    @property
    def height_cm(self) -> float:
        """Athlete stature in centimeters."""
        return self.height_in * 2.54

    @property
    def bmr_kcal_day(self) -> float:
        """Daily resting energy expenditure (kcal/day) via override or Mifflin-St Jeor."""
        if self.rmr_kcal_day is not None and self.rmr_kcal_day > 0.0:
            return float(self.rmr_kcal_day)
        sex_offset = -161.0 if self.sex.strip().lower().startswith("f") else 5.0
        est = 10.0 * self.body_weight_kg + 6.25 * self.height_cm - 5.0 * self.age + sex_offset
        return max(800.0, est)

    @property
    def m_rest_w_per_kg(self) -> float:
        """Resting metabolic rate in Watts per kilogram of body mass."""
        kcal_per_sec = self.bmr_kcal_day / 86400.0
        watts = kcal_per_sec * 4184.0
        return watts / max(30.0, self.body_weight_kg)


@dataclass(frozen=True)
class FoodItemSpec:
    """Reusable food item nutrition and gross/net packaging mass specification."""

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


@dataclass(frozen=True)
class IntakeEvent:
    """Resolved food consumption event on a specific trip day."""

    date_str: str
    item_key: str | None
    label: str
    qty: float
    phase: str
    carried: bool
    time_hhmm: str | None
    gross_g: float
    net_g: float
    kcal: float
    carbs_g: float
    fat_g: float
    protein_g: float
    sodium_mg: float
    caffeine_mg: float
    water_mix_ml: float


@dataclass(frozen=True)
class WaterEvent:
    """Hydration observation, spring refill, or trash-drop waypoint."""

    date_str: str
    time_hhmm: str
    location: str
    remaining_l: float | None = None
    refill_to_l: float | None = None
    add_l: float | None = None
    trash_drop: bool = False


@dataclass(frozen=True)
class PackDeltaEvent:
    """Discrete non-consumption pack weight change (trash drop, food giveaway, gear drop)."""

    date_str: str
    time_hhmm: str
    kind: str
    delta_lb: float
    note: str = ""


@dataclass
class DayFuelPlan:
    """All intake, water, and pack-weight events configured for a single date."""

    date_str: str
    terrain_factor: float
    intake: list[IntakeEvent] = field(default_factory=list)
    water: list[WaterEvent] = field(default_factory=list)
    pack_events: list[PackDeltaEvent] = field(default_factory=list)


@dataclass
class FuelLogModel:
    """Resolved athlete profile, pack geometry, food catalog, and per-day fuel plans."""

    source_path: Path
    source_scope: str
    athlete: AthleteProfile
    base_weight_lb: float
    food_container_lb: float
    initial_water_l: float
    max_water_capacity_l: float
    default_terrain_factor: float
    rest_pack_off: bool
    initial_food_gross_lb: float | None
    drink_l_per_hr_trail: float
    catalog: dict[str, FoodItemSpec]
    days: dict[str, DayFuelPlan]
    raw_dict: dict[str, Any]
    drink_l_per_hr_camp: float = 0.0
    stove_fuel_start_g: float = 0.0


@dataclass(frozen=True)
class PackMassSnapshot:
    """Instantaneous decomposition of carried pack mass in pounds."""

    base_weight_lb: float
    food_rem_lb: float
    trash_lb: float
    water_lb: float

    @property
    def total_pack_lb(self) -> float:
        """Total instantaneous carried pack weight in pounds."""
        return max(0.0, self.base_weight_lb + self.food_rem_lb + self.trash_lb + self.water_lb)

    @property
    def water_l(self) -> float:
        """Instantaneous carried water volume in liters."""
        return self.water_lb * KG_PER_LB


def _require_bound(val: float, low: float, label: str, *, strict: bool = False, high: float | None = None) -> float:
    """Validate that finite ``val`` satisfies lower (and optional upper) physical bounds."""
    if (val <= low if strict else val < low) or (high is not None and val > high):
        op = ">" if strict else ">="
        hi_str = f" and <= {high}" if high is not None else ""
        raise ValueError(f"'{label}' must be {op} {low}{hi_str}, got {val}.")
    return val


def _parse_athlete_dict(raw: dict[str, Any]) -> AthleteProfile:
    """Build ``AthleteProfile`` from a YAML dictionary."""
    rmr, vo2 = raw.get("rmr_kcal_day"), raw.get("vo2_max")
    age = coerce_yaml_int(raw.get("age", 35), "athlete.age")
    if age <= 0:
        raise ValueError(f"'athlete.age' must be > 0, got {age}.")
    return AthleteProfile(
        body_weight_lb=_require_bound(coerce_yaml_finite_float(raw.get("body_weight_lb", 170.0), "athlete.body_weight_lb"), 0.0, "athlete.body_weight_lb", strict=True),
        height_in=_require_bound(coerce_yaml_finite_float(raw.get("height_in", 70.0), "athlete.height_in"), 0.0, "athlete.height_in", strict=True),
        age=age,
        sex=str(raw.get("sex", "male")),
        rmr_kcal_day=_require_bound(coerce_yaml_finite_float(rmr, "athlete.rmr_kcal_day"), 0.0, "athlete.rmr_kcal_day", strict=True) if rmr is not None else None,
        vo2_max=_require_bound(coerce_yaml_finite_float(vo2, "athlete.vo2_max"), 0.0, "athlete.vo2_max", strict=True) if vo2 is not None else None,
    )


def _parse_catalog_items(raw_items: dict[str, Any]) -> dict[str, FoodItemSpec]:
    """Parse ``items:`` dictionary from ``food_catalog.yml`` or ``fuel_log.yml``."""
    out: dict[str, FoodItemSpec] = {}
    for key, spec in raw_items.items():
        if not isinstance(spec, dict):
            continue
        k_str = str(key).strip()
        gross = coerce_yaml_finite_float(spec.get("gross_g", spec.get("net_g", 0.0)), f"catalog.{k_str}.gross_g")
        net = coerce_yaml_finite_float(spec.get("net_g", gross), f"catalog.{k_str}.net_g")
        out[k_str] = FoodItemSpec(
            key=k_str,
            label=str(spec.get("label") or k_str),
            gross_g=gross,
            net_g=min(gross, net),
            kcal=coerce_yaml_finite_float(spec.get("kcal", 0.0), f"catalog.{k_str}.kcal"),
            carbs_g=coerce_yaml_finite_float(spec.get("carbs_g", 0.0), f"catalog.{k_str}.carbs_g"),
            fat_g=coerce_yaml_finite_float(spec.get("fat_g", 0.0), f"catalog.{k_str}.fat_g"),
            protein_g=coerce_yaml_finite_float(spec.get("protein_g", 0.0), f"catalog.{k_str}.protein_g"),
            sodium_mg=coerce_yaml_finite_float(spec.get("sodium_mg", 0.0), f"catalog.{k_str}.sodium_mg"),
            caffeine_mg=coerce_yaml_finite_float(spec.get("caffeine_mg", 0.0), f"catalog.{k_str}.caffeine_mg"),
            water_mix_ml=coerce_yaml_finite_float(spec.get("water_mix_ml", 0.0), f"catalog.{k_str}.water_mix_ml"),
        )
    return out


def resolve_energy_snapshot_path(cfg: CairnConfig) -> Path | None:
    """Locate durable ``resolved_energy.yml`` inside ``cfg.paths.energy_dir`` (or ``trip_root/energy/``)."""
    primary = cfg.paths.energy_dir / RESOLVED_ENERGY_FILENAME
    if primary.is_file():
        return primary
    if cfg.trip_root is not None:
        fallback = cfg.trip_root / RESOLVED_ENERGY_RELPATH
        if fallback.is_file():
            return fallback
    return None


def coerce_fuel_bool(val: Any, default: bool) -> bool:
    """Strictly coerce YAML boolean, 0/1 integer, or boolean string tokens in fuel logs."""
    return coerce_yaml_bool(val, "fuel_log", default=default)


def _build_intake_event(
    date_s: str,
    entry: dict[str, Any],
    catalog: dict[str, FoodItemSpec],
    source_name: str,
) -> IntakeEvent:
    """Construct a resolved ``IntakeEvent`` from either a catalog reference or custom entry."""
    item_k = str(entry["item"]).strip() if entry.get("item") else None
    qty = _require_bound(coerce_yaml_finite_float(entry.get("qty", 1.0), f"intake.{date_s}.qty"), 0.0, f"intake.{date_s}.qty")
    phase = str(entry.get("phase") or "trail").strip().lower()
    carried = coerce_fuel_bool(entry.get("carried"), phase != "pre_hike")
    t_hhmm = str(entry["time"]).strip() if entry.get("time") else None

    macro_keys = ("kcal", "carbs_g", "fat_g", "protein_g", "sodium_mg", "caffeine_mg", "water_mix_ml")
    if item_k:
        if item_k not in catalog:
            raise KeyError(f"Unknown food catalog item {item_k!r} on {date_s} in {source_name}.")
        sp = catalog[item_k]
        label = str(entry.get("label") or sp.label)
        raw_g, raw_n = entry.get("gross_g"), entry.get("net_g")
        e_gross = coerce_yaml_finite_float(raw_g, f"intake.{date_s}.gross_g") if raw_g is not None else (sp.gross_g * qty)
        e_net = coerce_yaml_finite_float(raw_n, f"intake.{date_s}.net_g") if raw_n is not None else (sp.net_g * qty)
        macros = {
            fld_k: coerce_yaml_finite_float(entry[fld_k], f"intake.{date_s}.{fld_k}")
            if entry.get(fld_k) is not None
            else (getattr(sp, fld_k) * qty)
            for fld_k in macro_keys
        }
    else:
        label = str(entry.get("label") or "Custom Fuel")
        e_gross = coerce_yaml_finite_float(entry.get("gross_g", entry.get("net_g", 0.0)), f"intake.{date_s}.gross_g") * qty
        e_net = coerce_yaml_finite_float(entry.get("net_g", entry.get("gross_g", 0.0)), f"intake.{date_s}.net_g") * qty
        macros = {
            fld_k: coerce_yaml_finite_float(entry.get(fld_k, 0.0), f"intake.{date_s}.{fld_k}") * qty
            for fld_k in macro_keys
        }

    return IntakeEvent(
        date_s, item_k, label, qty, phase, carried, t_hhmm,
        e_gross if carried else 0.0, min(e_gross, e_net) if carried else 0.0, **macros,
    )


def load_fuel_log_model(
    cfg: CairnConfig,
    *,
    fuel_log_override: dict[str, Any] | None = None,
    fuel_log_path: Path | None = None,
    prefer_shared: bool = False,
) -> FuelLogModel | None:
    """Load and layer shared athlete/catalog YAML (or locked NAS snapshot) with per-trip ``fuel_log.yml``."""
    target_path = fuel_log_path or cfg.paths.fuel_log
    snap_path = resolve_energy_snapshot_path(cfg)
    snap_raw = load_yaml_mapping(snap_path, label="Energy snapshot") if snap_path is not None else None
    is_locked_archive = cfg.trip_root is not None and (cfg.trip_root / TRIP_LOCK_FILENAME).is_file()

    if fuel_log_override is not None:
        raw_fuel = fuel_log_override
        scope = "scenario"
    elif target_path.is_file():
        raw_fuel = load_yaml_mapping(target_path, label="Fuel log")
        scope = "snapshot" if (is_locked_archive and not prefer_shared and snap_raw is not None) else "fuel_log"
    elif snap_raw is not None and isinstance(snap_raw.get("fuel_log"), dict):
        raw_fuel = snap_raw["fuel_log"]
        target_path = snap_path if snap_path is not None else target_path
        scope = "snapshot"
    else:
        return None

    validate_fuel_log_dict(raw_fuel, target_path.name)
    prefer_snapshot = (is_locked_archive and not prefer_shared) or (scope == "snapshot")

    ath_dict: dict[str, Any] = {}
    if prefer_snapshot and snap_raw is not None and isinstance(snap_raw.get("athlete"), dict):
        ath_dict.update(snap_raw["athlete"])
    if not prefer_snapshot and cfg.paths.shared_athlete_profile.is_file():
        ath_dict.update(load_yaml_mapping(cfg.paths.shared_athlete_profile, label="Athlete profile"))
    if not ath_dict and snap_raw is not None and isinstance(snap_raw.get("athlete"), dict):
        ath_dict.update(snap_raw["athlete"])
    if isinstance(raw_fuel.get("athlete"), dict):
        ath_dict.update(raw_fuel["athlete"])
    athlete = _parse_athlete_dict(ath_dict)

    catalog: dict[str, FoodItemSpec] = {}
    if prefer_snapshot and snap_raw is not None and isinstance(snap_raw.get("food_catalog"), dict):
        catalog.update(_parse_catalog_items(snap_raw["food_catalog"]))
    if not prefer_snapshot and cfg.paths.shared_food_catalog.is_file():
        raw_cat = load_yaml_mapping(cfg.paths.shared_food_catalog, label="Food catalog")
        validate_catalog_mapping(raw_cat, cfg.paths.shared_food_catalog.name)
        items_block = raw_cat.get("items") if isinstance(raw_cat.get("items"), dict) else raw_cat
        catalog.update(_parse_catalog_items(items_block))
    if not catalog and snap_raw is not None and isinstance(snap_raw.get("food_catalog"), dict):
        catalog.update(_parse_catalog_items(snap_raw["food_catalog"]))
    for local_key in ("food_catalog", "items"):
        if isinstance(raw_fuel.get(local_key), dict):
            sub = raw_fuel[local_key]
            items_sub = sub.get("items") if isinstance(sub.get("items"), dict) else sub
            catalog.update(_parse_catalog_items(items_sub))

    pack_raw = raw_fuel.get("pack") if isinstance(raw_fuel.get("pack"), dict) else {}
    def_tf = _require_bound(
        coerce_yaml_finite_float(pack_raw.get("default_terrain_factor", cfg.energy.default_terrain_factor), "pack.default_terrain_factor"),
        0.5, "pack.default_terrain_factor", high=5.0,
    )
    init_fg = pack_raw.get("initial_food_gross_lb")

    days_out: dict[str, DayFuelPlan] = {}
    raw_days = raw_fuel.get("days") if isinstance(raw_fuel.get("days"), dict) else {}
    for d_key, d_spec in raw_days.items():
        if not isinstance(d_spec, dict):
            continue
        date_s = str(d_key).strip()
        day_tf = _require_bound(coerce_yaml_finite_float(d_spec.get("terrain_factor", def_tf), f"days.{date_s}.terrain_factor"), 0.5, f"days.{date_s}.terrain_factor", high=5.0)
        intakes = [
            _build_intake_event(date_s, entry, catalog, target_path.name)
            for entry in (d_spec.get("intake") or [])
            if isinstance(entry, dict)
        ]

        waters: list[WaterEvent] = []
        for w_ent in d_spec.get("water") or []:
            if not isinstance(w_ent, dict) or not w_ent.get("time"):
                continue
            rem_v, ref_v, add_v = w_ent.get("remaining_l"), w_ent.get("refill_to_l"), w_ent.get("add_l")
            waters.append(
                WaterEvent(
                    date_str=date_s,
                    time_hhmm=str(w_ent["time"]).strip(),
                    location=str(w_ent.get("location") or "Water Stop"),
                    remaining_l=coerce_yaml_finite_float(rem_v, f"water.{date_s}.remaining_l") if rem_v is not None else None,
                    refill_to_l=coerce_yaml_finite_float(ref_v, f"water.{date_s}.refill_to_l") if ref_v is not None else None,
                    add_l=coerce_yaml_finite_float(add_v, f"water.{date_s}.add_l") if add_v is not None else None,
                    trash_drop=coerce_fuel_bool(w_ent.get("trash_drop"), False),
                )
            )

        p_evts: list[PackDeltaEvent] = []
        for p_ent in d_spec.get("pack_events") or []:
            if not isinstance(p_ent, dict) or not p_ent.get("time"):
                continue
            p_evts.append(
                PackDeltaEvent(
                    date_str=date_s,
                    time_hhmm=str(p_ent["time"]).strip(),
                    kind=str(p_ent.get("kind") or "gear_drop").strip().lower(),
                    delta_lb=coerce_yaml_finite_float(p_ent.get("delta_lb", 0.0), f"pack_events.{date_s}.delta_lb"),
                    note=str(p_ent.get("note") or ""),
                )
            )

        days_out[date_s] = DayFuelPlan(date_s, day_tf, intakes, waters, p_evts)

    return FuelLogModel(
        source_path=target_path,
        source_scope=scope,
        athlete=athlete,
        base_weight_lb=_require_bound(coerce_yaml_finite_float(pack_raw.get("base_weight_lb", 15.0), "pack.base_weight_lb"), 0.0, "pack.base_weight_lb"),
        food_container_lb=_require_bound(coerce_yaml_finite_float(pack_raw.get("food_container_lb", 0.0), "pack.food_container_lb"), 0.0, "pack.food_container_lb"),
        initial_water_l=_require_bound(coerce_yaml_finite_float(pack_raw.get("initial_water_l", 2.0), "pack.initial_water_l"), 0.0, "pack.initial_water_l"),
        max_water_capacity_l=_require_bound(coerce_yaml_finite_float(pack_raw.get("max_water_capacity_l", 8.0), "pack.max_water_capacity_l"), 0.0, "pack.max_water_capacity_l", strict=True),
        default_terrain_factor=def_tf,
        rest_pack_off=coerce_fuel_bool(pack_raw.get("rest_pack_off"), True),
        initial_food_gross_lb=(
            _require_bound(coerce_yaml_finite_float(init_fg, "pack.initial_food_gross_lb"), 0.0, "pack.initial_food_gross_lb") if init_fg is not None else None
        ),
        drink_l_per_hr_trail=_require_bound(
            coerce_yaml_finite_float(pack_raw.get("drink_l_per_hr_trail", 0.45), "pack.drink_l_per_hr_trail"), 0.0, "pack.drink_l_per_hr_trail"
        ),
        drink_l_per_hr_camp=_require_bound(
            coerce_yaml_finite_float(pack_raw.get("drink_l_per_hr_camp", 0.0), "pack.drink_l_per_hr_camp"), 0.0, "pack.drink_l_per_hr_camp"
        ),
        stove_fuel_start_g=_require_bound(
            coerce_yaml_finite_float(pack_raw.get("stove_fuel_start_g", 0.0), "pack.stove_fuel_start_g"), 0.0, "pack.stove_fuel_start_g"
        ),
        catalog=catalog,
        days=days_out,
        raw_dict=raw_fuel,
    )


def resolve_day_intake_events_ms(
    intake: Sequence[IntakeEvent],
    date_str: str,
    local_tz: tzinfo,
    d_s_ms: int,
    d_e_ms: int,
    trk_s_ms: int,
    trk_e_ms: int,
) -> list[tuple[int, IntakeEvent]]:
    """Assign clamped UTC-millisecond timestamps within ``[d_s_ms, d_e_ms - 1000]`` to ``intake`` events."""
    trail_unspec = [ev for ev in intake if ev.time_hhmm is None and ev.phase not in ("pre_hike", "camp")]
    n_trail = len(trail_unspec)
    t_idx = 0
    upper_ms = max(d_s_ms, d_e_ms - 1000)
    out: list[tuple[int, IntakeEvent]] = []
    for ev in intake:
        if ev.time_hhmm:
            ev_ms = dt_to_utc_ms(parse_local_hhmm(date_str, ev.time_hhmm, local_tz))
        elif ev.phase == "pre_hike":
            ev_ms = trk_s_ms - 1_800_000
        elif ev.phase == "camp":
            ev_ms = trk_e_ms + 3_600_000
        else:
            t_idx += 1
            frac = t_idx / float(n_trail + 1)
            ev_ms = int(round(trk_s_ms + frac * max(60_000, trk_e_ms - trk_s_ms)))
        out.append((max(d_s_ms, min(upper_ms, ev_ms)), ev))
    return out


class PackStateTimeline:
    """Piecewise-linear pack, food, trash, and water mass evaluator across a trip."""

    def __init__(
        self,
        model: FuelLogModel,
        tracks_by_date: dict[str, dict[str, Any]],
        local_tz: tzinfo,
    ) -> None:
        self.model = model
        self.local_tz = local_tz
        self._food_events: list[tuple[float, str, float, float]] = []
        self._water_nodes: list[tuple[float, float, float]] = []
        self._build_timeline(tracks_by_date)

    def _build_timeline(self, tracks_by_date: dict[str, dict[str, Any]]) -> None:
        """Compile discrete consumption, trash, gear, and water nodes in chronological order."""
        dates = sorted(set(tracks_by_date.keys()) | set(self.model.days.keys()))
        if not dates:
            return

        total_logged_gross_lb = 0.0
        events: list[tuple[float, str, float, float]] = []
        water_obs: list[tuple[float, float | None, float | None, float | None]] = []
        active_spans: list[tuple[float, float]] = []

        for d_str in dates:
            trk = tracks_by_date.get(d_str)
            d_s_utc, d_e_utc = local_day_bounds_utc(d_str, self.local_tz)
            d_s_ms, d_e_ms = dt_to_utc_ms(d_s_utc), dt_to_utc_ms(d_e_utc)
            day_s_ts = d_s_utc.timestamp()
            pts = (trk.get("points") or []) if trk else []
            trk_s_ts = float(pts[0]["ts"]) if pts else (day_s_ts + 8 * 3600.0)
            trk_e_ts = float(pts[-1]["ts"]) if pts else (day_s_ts + 16 * 3600.0)
            active_spans.append((trk_s_ts, max(trk_s_ts + 60.0, trk_e_ts)))

            plan = self.model.days.get(d_str)
            if plan is None:
                continue

            placed_intake = resolve_day_intake_events_ms(
                plan.intake,
                d_str,
                self.local_tz,
                d_s_ms,
                d_e_ms,
                int(round(trk_s_ts * 1000.0)),
                int(round(trk_e_ts * 1000.0)),
            )
            for ev_ms, ev in placed_intake:
                if not ev.carried:
                    continue
                gross_lb = ev.gross_g / G_PER_LB
                net_lb = ev.net_g / G_PER_LB
                trash_lb = max(0.0, gross_lb - net_lb)
                total_logged_gross_lb += gross_lb
                ev_ts = ev_ms / 1000.0
                events.append((ev_ts, "eat", net_lb, trash_lb))
                if ev.water_mix_ml > 0.0:
                    water_obs.append((ev_ts, None, None, -ev.water_mix_ml / 1000.0))

            for wev in plan.water:
                w_ts = parse_local_hhmm(d_str, wev.time_hhmm, self.local_tz).timestamp()
                water_obs.append((w_ts, wev.remaining_l, wev.refill_to_l, wev.add_l))
                if wev.trash_drop:
                    events.append((w_ts, "trash_zero", 0.0, 0.0))

            for pev in plan.pack_events:
                p_ts = parse_local_hhmm(d_str, pev.time_hhmm, self.local_tz).timestamp()
                events.append((p_ts, pev.kind, pev.delta_lb, 0.0))

        events.sort(key=lambda x: x[0])
        self._food_events = events
        if self.model.initial_food_gross_lb is not None:
            self._initial_food_lb = max(0.0, self.model.initial_food_gross_lb)
        else:
            self._initial_food_lb = total_logged_gross_lb

        # Build anchored piecewise-linear water curve (ts -> (water_before_l, water_after_l))
        first_s = active_spans[0][0]
        last_e = active_spans[-1][1]
        water_obs.sort(key=lambda x: x[0])
        cap_l = self.model.max_water_capacity_l
        default_rate_l_per_hr = self.model.drink_l_per_hr_trail

        nodes: list[tuple[float, float, float]] = [(first_s - 3600.0, self.model.initial_water_l, self.model.initial_water_l)]
        cur_t = first_s
        cur_l = self.model.initial_water_l
        nodes.append((cur_t, cur_l, cur_l))

        def _active_hr_between(t0: float, t1: float) -> float:
            """Return active trail hours overlapped by ``[t0, t1]``."""
            if t1 <= t0:
                return 0.0
            return sum(max(0.0, min(t1, sp1) - max(t0, sp0)) / 3600.0 for sp0, sp1 in active_spans)

        camp_rate_hr = self.model.drink_l_per_hr_camp

        def _drain_to(t0: float, l0: float, t1: float, rate_hr: float, *, on_trail_only: bool, camp_rate: float = 0.0) -> float:
            """Advance water from ``(t0, l0)`` to ``t1`` across trail and camp spans."""
            if t1 <= t0:
                return l0
            if not on_trail_only:
                return max(0.0, l0 - rate_hr * ((t1 - t0) / 3600.0))
            t_cur, l_cur = t0, l0
            for sp0, sp1 in active_spans:
                if sp1 <= t_cur:
                    continue
                if sp0 >= t1:
                    break
                if sp0 > t_cur:
                    l_cur = max(0.0, l_cur - camp_rate * ((sp0 - t_cur) / 3600.0))
                    nodes.append((sp0, l_cur, l_cur))
                    t_cur = sp0
                seg_end = min(t1, sp1)
                if seg_end > t_cur:
                    l_cur = max(0.0, l_cur - rate_hr * ((seg_end - t_cur) / 3600.0))
                    t_cur = seg_end
                    if seg_end < t1:
                        nodes.append((seg_end, l_cur, l_cur))
            if t_cur < t1 and camp_rate > 0.0:
                l_cur = max(0.0, l_cur - camp_rate * ((t1 - t_cur) / 3600.0))
            return l_cur

        idx = 0
        while idx < len(water_obs):
            anchor_idx: int | None = None
            mix_sum = 0.0
            for j in range(idx, len(water_obs)):
                if water_obs[j][1] is not None:
                    anchor_idx = j
                    break
                if water_obs[j][2] is not None:
                    break
                if water_obs[j][3] is not None:
                    mix_sum += water_obs[j][3]

            if anchor_idx is not None:
                anc_t, anc_rem, anc_refill, anc_add = water_obs[anchor_idx]
                span_act_hr = _active_hr_between(cur_t, anc_t)
                use_trail = span_act_hr > 1e-6
                denom_hr = span_act_hr if use_trail else max(1e-3, (anc_t - cur_t) / 3600.0)
                rate_hr = max(0.0, (cur_l + mix_sum) - float(anc_rem)) / denom_hr

                for k in range(idx, anchor_idx):
                    kt, _, _, k_add = water_obs[k]
                    before_k = _drain_to(cur_t, cur_l, kt, rate_hr, on_trail_only=use_trail)
                    after_k = max(0.0, min(cap_l, before_k + (k_add or 0.0)))
                    nodes.append((kt, before_k, after_k))
                    cur_t, cur_l = kt, after_k

                _drain_to(cur_t, cur_l, anc_t, rate_hr, on_trail_only=use_trail)
                before_anc = float(anc_rem)
                after_anc = min(cap_l, anc_refill) if anc_refill is not None else (
                    max(0.0, min(cap_l, before_anc + anc_add)) if anc_add is not None else before_anc
                )
                nodes.append((anc_t, before_anc, after_anc))
                cur_t, cur_l = anc_t, after_anc
                idx = anchor_idx + 1
            else:
                wt, _, w_refill, w_add = water_obs[idx]
                before_w = _drain_to(cur_t, cur_l, wt, default_rate_l_per_hr, on_trail_only=True, camp_rate=camp_rate_hr)
                after_w = min(cap_l, w_refill) if w_refill is not None else (
                    max(0.0, min(cap_l, before_w + w_add)) if w_add is not None else before_w
                )
                nodes.append((wt, before_w, after_w))
                cur_t, cur_l = wt, after_w
                idx += 1

        if cur_t < last_e:
            end_l = _drain_to(cur_t, cur_l, last_e, default_rate_l_per_hr, on_trail_only=True, camp_rate=camp_rate_hr)
            nodes.append((last_e, end_l, end_l))
            cur_l = end_l
        nodes.append((last_e + 86400.0, cur_l, cur_l))
        self._water_nodes = nodes

    def _water_liters_at(self, ts_sec: float) -> float:
        """Interpolate carried water volume in liters at ``ts_sec``."""
        nodes = self._water_nodes
        if not nodes:
            return self.model.initial_water_l
        if ts_sec <= nodes[0][0]:
            return nodes[0][1]
        for i in range(len(nodes) - 1):
            t0, _, after0 = nodes[i]
            t1, before1, _ = nodes[i + 1]
            if t0 <= ts_sec <= t1:
                if t1 - t0 <= 1e-6:
                    return after0
                frac = (ts_sec - t0) / (t1 - t0)
                return max(0.0, after0 + frac * (before1 - after0))
        return nodes[-1][2]

    def evaluate_at(self, ts_sec: float) -> PackMassSnapshot:
        """Return ``PackMassSnapshot`` (base, food, trash, water) at Unix timestamp ``ts_sec``."""
        base_lb = self.model.base_weight_lb + self.model.food_container_lb + (self.model.stove_fuel_start_g / G_PER_LB)
        food_lb = self._initial_food_lb
        trash_lb = 0.0

        for ev_ts, kind, val1, val2 in self._food_events:
            if ev_ts > ts_sec:
                break
            if kind == "eat":
                eaten_total = val1 + val2
                food_lb = max(0.0, food_lb - eaten_total)
                trash_lb += val2
            elif kind == "trash_zero":
                trash_lb = 0.0
            elif kind == "trash_drop":
                drop_amt = abs(val1)
                removed_trash = min(trash_lb, drop_amt)
                trash_lb = max(0.0, trash_lb - removed_trash)
                rem_drop = drop_amt - removed_trash
                if rem_drop > 1e-6:
                    food_lb = max(0.0, food_lb - rem_drop)
            elif kind == "food_giveaway":
                food_lb = max(0.0, food_lb + val1) if val1 < 0 else food_lb + val1
            else:
                base_lb = max(0.0, base_lb + val1)

        water_lb = self._water_liters_at(ts_sec) * LB_PER_L_WATER
        return PackMassSnapshot(round(base_lb, 4), round(food_lb, 4), round(trash_lb, 4), round(water_lb, 4))
