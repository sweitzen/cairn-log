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
from typing import Any

from cairn_log.config import CairnConfig
from cairn_log.domain.constants import (
    RESOLVED_ENERGY_FILENAME,
    RESOLVED_ENERGY_RELPATH,
    TRIP_LOCK_FILENAME,
)
from cairn_log.domain.geo import G_PER_LB, KG_PER_LB, LB_PER_L_WATER
from cairn_log.domain.time_windows import local_day_bounds_utc, parse_local_hhmm
from cairn_log.domain.yaml_io import load_yaml_file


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


def _parse_athlete_dict(raw: dict[str, Any]) -> AthleteProfile:
    """Build ``AthleteProfile`` from a YAML dictionary."""
    rmr = raw.get("rmr_kcal_day")
    vo2 = raw.get("vo2_max")
    return AthleteProfile(
        body_weight_lb=float(raw.get("body_weight_lb", 170.0)),
        height_in=float(raw.get("height_in", 70.0)),
        age=int(raw.get("age", 35)),
        sex=str(raw.get("sex", "male")),
        rmr_kcal_day=float(rmr) if rmr is not None else None,
        vo2_max=float(vo2) if vo2 is not None else None,
    )


def _parse_catalog_items(raw_items: dict[str, Any]) -> dict[str, FoodItemSpec]:
    """Parse ``items:`` dictionary from ``food_catalog.yml`` or ``fuel_log.yml``."""
    out: dict[str, FoodItemSpec] = {}
    for key, spec in raw_items.items():
        if not isinstance(spec, dict):
            continue
        k_str = str(key).strip()
        gross = float(spec.get("gross_g", spec.get("net_g", 0.0)))
        net = float(spec.get("net_g", gross))
        out[k_str] = FoodItemSpec(
            key=k_str,
            label=str(spec.get("label") or k_str),
            gross_g=gross,
            net_g=min(gross, net),
            kcal=float(spec.get("kcal", 0.0)),
            carbs_g=float(spec.get("carbs_g", 0.0)),
            fat_g=float(spec.get("fat_g", 0.0)),
            protein_g=float(spec.get("protein_g", 0.0)),
            sodium_mg=float(spec.get("sodium_mg", 0.0)),
            caffeine_mg=float(spec.get("caffeine_mg", 0.0)),
            water_mix_ml=float(spec.get("water_mix_ml", 0.0)),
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
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, int) and val in (0, 1):
        return bool(val)
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("true", "yes", "on", "1"):
            return True
        if low in ("false", "no", "off", "0"):
            return False
    raise ValueError(f"Expected a boolean value in fuel_log, got {val!r}.")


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
    snap_raw: dict[str, Any] | None = None
    if snap_path is not None:
        loaded_snap = load_yaml_file(snap_path)
        if isinstance(loaded_snap, dict):
            snap_raw = loaded_snap

    is_locked_archive = cfg.trip_root is not None and (cfg.trip_root / TRIP_LOCK_FILENAME).is_file()

    if fuel_log_override is not None:
        raw_fuel = fuel_log_override
        scope = "scenario"
    elif target_path.is_file():
        loaded = load_yaml_file(target_path)
        if not isinstance(loaded, dict):
            return None
        raw_fuel = loaded
        scope = "snapshot" if (is_locked_archive and not prefer_shared and snap_raw is not None) else "fuel_log"
    elif snap_raw is not None and isinstance(snap_raw.get("fuel_log"), dict):
        raw_fuel = snap_raw["fuel_log"]
        target_path = snap_path if snap_path is not None else target_path
        scope = "snapshot"
    else:
        return None

    prefer_snapshot = (is_locked_archive and not prefer_shared) or (scope == "snapshot")

    ath_dict: dict[str, Any] = {}
    if prefer_snapshot and snap_raw is not None and isinstance(snap_raw.get("athlete"), dict):
        ath_dict.update(snap_raw["athlete"])
    if (not prefer_snapshot or not ath_dict) and cfg.paths.shared_athlete_profile.is_file():
        raw_ath = load_yaml_file(cfg.paths.shared_athlete_profile)
        if isinstance(raw_ath, dict):
            ath_dict.update(raw_ath)
    if not ath_dict and snap_raw is not None and isinstance(snap_raw.get("athlete"), dict):
        ath_dict.update(snap_raw["athlete"])
    if isinstance(raw_fuel.get("athlete"), dict):
        ath_dict.update(raw_fuel["athlete"])
    athlete = _parse_athlete_dict(ath_dict)

    catalog: dict[str, FoodItemSpec] = {}
    if prefer_snapshot and snap_raw is not None and isinstance(snap_raw.get("food_catalog"), dict):
        catalog.update(_parse_catalog_items(snap_raw["food_catalog"]))
    if (not prefer_snapshot or not catalog) and cfg.paths.shared_food_catalog.is_file():
        raw_cat = load_yaml_file(cfg.paths.shared_food_catalog)
        if isinstance(raw_cat, dict):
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
    def_tf = float(pack_raw.get("default_terrain_factor", cfg.energy.default_terrain_factor))
    init_fg = pack_raw.get("initial_food_gross_lb")

    days_out: dict[str, DayFuelPlan] = {}
    raw_days = raw_fuel.get("days") if isinstance(raw_fuel.get("days"), dict) else {}
    for d_key, d_spec in raw_days.items():
        if not isinstance(d_spec, dict):
            continue
        date_s = str(d_key).strip()
        day_tf = float(d_spec.get("terrain_factor", def_tf))
        intakes: list[IntakeEvent] = []
        for entry in d_spec.get("intake") or []:
            if not isinstance(entry, dict):
                continue
            item_k = str(entry["item"]).strip() if entry.get("item") else None
            qty = float(entry.get("qty", 1.0))
            phase = str(entry.get("phase") or "trail").strip().lower()
            carried = coerce_fuel_bool(entry.get("carried"), phase != "pre_hike")
            t_hhmm = str(entry["time"]).strip() if entry.get("time") else None

            if item_k:
                if item_k not in catalog:
                    raise KeyError(f"Unknown food catalog item {item_k!r} on {date_s} in {target_path.name}.")
                sp = catalog[item_k]
                e_gross = float(entry["gross_g"]) if entry.get("gross_g") is not None else (sp.gross_g * qty)
                e_net = float(entry["net_g"]) if entry.get("net_g") is not None else (sp.net_g * qty)
                intakes.append(
                    IntakeEvent(
                        date_str=date_s,
                        item_key=item_k,
                        label=str(entry.get("label") or sp.label),
                        qty=qty,
                        phase=phase,
                        carried=carried,
                        time_hhmm=t_hhmm,
                        gross_g=e_gross if carried else 0.0,
                        net_g=min(e_gross, e_net) if carried else 0.0,
                        kcal=float(entry["kcal"]) if entry.get("kcal") is not None else (sp.kcal * qty),
                        carbs_g=float(entry["carbs_g"]) if entry.get("carbs_g") is not None else (sp.carbs_g * qty),
                        fat_g=float(entry["fat_g"]) if entry.get("fat_g") is not None else (sp.fat_g * qty),
                        protein_g=float(entry["protein_g"]) if entry.get("protein_g") is not None else (sp.protein_g * qty),
                        sodium_mg=float(entry["sodium_mg"]) if entry.get("sodium_mg") is not None else (sp.sodium_mg * qty),
                        caffeine_mg=float(entry["caffeine_mg"]) if entry.get("caffeine_mg") is not None else (sp.caffeine_mg * qty),
                        water_mix_ml=float(entry["water_mix_ml"]) if entry.get("water_mix_ml") is not None else (sp.water_mix_ml * qty),
                    )
                )
            else:
                gross_e = float(entry.get("gross_g", entry.get("net_g", 0.0))) * qty
                net_e = float(entry.get("net_g", entry.get("gross_g", 0.0))) * qty
                intakes.append(
                    IntakeEvent(
                        date_str=date_s,
                        item_key=None,
                        label=str(entry.get("label") or "Custom Fuel"),
                        qty=qty,
                        phase=phase,
                        carried=carried,
                        time_hhmm=t_hhmm,
                        gross_g=gross_e if carried else 0.0,
                        net_g=min(gross_e, net_e) if carried else 0.0,
                        kcal=float(entry.get("kcal", 0.0)) * qty,
                        carbs_g=float(entry.get("carbs_g", 0.0)) * qty,
                        fat_g=float(entry.get("fat_g", 0.0)) * qty,
                        protein_g=float(entry.get("protein_g", 0.0)) * qty,
                        sodium_mg=float(entry.get("sodium_mg", 0.0)) * qty,
                        caffeine_mg=float(entry.get("caffeine_mg", 0.0)) * qty,
                        water_mix_ml=float(entry.get("water_mix_ml", 0.0)) * qty,
                    )
                )

        waters: list[WaterEvent] = []
        for w_ent in d_spec.get("water") or []:
            if not isinstance(w_ent, dict) or not w_ent.get("time"):
                continue
            waters.append(
                WaterEvent(
                    date_str=date_s,
                    time_hhmm=str(w_ent["time"]).strip(),
                    location=str(w_ent.get("location") or "Water Stop"),
                    remaining_l=float(w_ent["remaining_l"]) if w_ent.get("remaining_l") is not None else None,
                    refill_to_l=float(w_ent["refill_to_l"]) if w_ent.get("refill_to_l") is not None else None,
                    add_l=float(w_ent["add_l"]) if w_ent.get("add_l") is not None else None,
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
                    delta_lb=float(p_ent.get("delta_lb", 0.0)),
                    note=str(p_ent.get("note") or ""),
                )
            )

        days_out[date_s] = DayFuelPlan(
            date_str=date_s,
            terrain_factor=day_tf,
            intake=intakes,
            water=waters,
            pack_events=p_evts,
        )

    return FuelLogModel(
        source_path=target_path,
        source_scope=scope,
        athlete=athlete,
        base_weight_lb=float(pack_raw.get("base_weight_lb", 15.0)),
        food_container_lb=float(pack_raw.get("food_container_lb", 0.0)),
        initial_water_l=float(pack_raw.get("initial_water_l", 2.0)),
        max_water_capacity_l=float(pack_raw.get("max_water_capacity_l", 8.0)),
        default_terrain_factor=def_tf,
        rest_pack_off=coerce_fuel_bool(pack_raw.get("rest_pack_off"), True),
        initial_food_gross_lb=float(init_fg) if init_fg is not None else None,
        drink_l_per_hr_trail=float(pack_raw.get("drink_l_per_hr_trail", 0.45)),
        catalog=catalog,
        days=days_out,
        raw_dict=raw_fuel,
    )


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
            day_s_ts = d_s_utc.timestamp()
            pts = (trk.get("points") or []) if trk else []
            trk_s_ts = float(pts[0]["ts"]) if pts else (day_s_ts + 8 * 3600.0)
            trk_e_ts = float(pts[-1]["ts"]) if pts else (day_s_ts + 16 * 3600.0)
            active_spans.append((trk_s_ts, max(trk_s_ts + 60.0, trk_e_ts)))

            plan = self.model.days.get(d_str)
            if plan is None:
                continue

            carried_trail = [e for e in plan.intake if e.carried and e.time_hhmm is None and e.phase == "trail"]
            n_ct = len(carried_trail)
            ct_idx = 0

            for ev in plan.intake:
                if not ev.carried:
                    continue
                gross_lb = ev.gross_g / G_PER_LB
                net_lb = ev.net_g / G_PER_LB
                trash_lb = max(0.0, gross_lb - net_lb)
                total_logged_gross_lb += gross_lb

                if ev.time_hhmm:
                    ev_ts = parse_local_hhmm(d_str, ev.time_hhmm, self.local_tz).timestamp()
                elif ev.phase == "pre_hike":
                    ev_ts = trk_s_ts - 900.0
                elif ev.phase == "camp":
                    ev_ts = trk_e_ts + 3600.0
                else:
                    ct_idx += 1
                    frac = ct_idx / float(n_ct + 1)
                    ev_ts = trk_s_ts + frac * max(60.0, trk_e_ts - trk_s_ts)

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

        def _drain_to(t0: float, l0: float, t1: float, rate_hr: float, *, on_trail_only: bool) -> float:
            """Advance water from ``(t0, l0)`` to ``t1``, inserting flat camp/sleep boundary nodes."""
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
                    nodes.append((sp0, l_cur, l_cur))
                    t_cur = sp0
                seg_end = min(t1, sp1)
                if seg_end > t_cur:
                    l_cur = max(0.0, l_cur - rate_hr * ((seg_end - t_cur) / 3600.0))
                    t_cur = seg_end
                    if seg_end < t1:
                        nodes.append((seg_end, l_cur, l_cur))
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
                before_w = _drain_to(cur_t, cur_l, wt, default_rate_l_per_hr, on_trail_only=True)
                after_w = min(cap_l, w_refill) if w_refill is not None else (
                    max(0.0, min(cap_l, before_w + w_add)) if w_add is not None else before_w
                )
                nodes.append((wt, before_w, after_w))
                cur_t, cur_l = wt, after_w
                idx += 1

        if cur_t < last_e:
            end_l = _drain_to(cur_t, cur_l, last_e, default_rate_l_per_hr, on_trail_only=True)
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
        base_lb = self.model.base_weight_lb + self.model.food_container_lb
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
        return PackMassSnapshot(
            base_weight_lb=round(base_lb, 4),
            food_rem_lb=round(food_lb, 4),
            trash_lb=round(trash_lb, 4),
            water_lb=round(water_lb, 4),
        )
