# Telemetry Ingestion, Psychrometrics, Biometrics & Looney LCDA Energy Modeling

`cairn-log` treats sensor telemetry as an optional, strictly additive layer: every downstream command (`excel`, `units`, `maps`, `journal`) runs cleanly with zero telemetry and enriches its outputs automatically whenever `weather`, `biometrics`, or `energy` data are present.

All time-series calculations operate on **UTC epoch milliseconds** (`int64`) and iterate across **3,600,000 ms UTC hour bins** (`domain/time_windows.py:iter_utc_hour_bins`), preserving every hour across 23-hour spring-forward and 25-hour fall-back DST transitions without wall-clock timestamp folding collisions.

---

## 1. Unified SQLite Ingestion & Floating-Local Timezone Resolution (`cairn ingest`)

`shared/telemetry.sqlite` stores personal multi-year sensor history across nine normalized UTC tables (`devices`, `ingest_log`, `weather_samples`, `bio_steps`, `bio_samples`, `bio_sleep`, `bio_activities`, `bio_activity_records`, `bio_daily`) plus four human-readable ISO-8601 inspection views. Every imported file is hashed via SHA-256 in `ingest_log` so re-running `cairn ingest` over a growing `~/Exports/` folder is idempotent.

### Supported Hardware & Cloud Adapters (`src/cairn_log/adapters/`)

| Adapter | Accepted Inputs | Extracted Streams & Sanitization |
| :--- | :--- | :--- |
| **Govee (`govee.py`)** | Single CSVs or multi-sensor export `.zip` bundles | Temperature and Relative Humidity (`weather_samples`), tracking monotonic sequence flow across 25-hour DST fall-back repeats (`fold=0` vs. `fold=1`). |
| **Google Fit (`google_fit.py`)** | Google Takeout `Fit/` `.zip` archives | `estimated_steps` intervals (`bio_steps`, dropping synthetic phone distance and zero-step heartbeats), historical HR (`bio_samples`, filtering `0 bpm` sentinels), and sleep stage segments (`bio_sleep`). |
| **Garmin FIT (`garmin_fit.py`)** | Binary `.fit` files, folders, or `.zip` archives (uses optional `garmin-fit-sdk`) | Activity sessions (`bio_activities`, including rucking `pack_weight_kg` and double-foot cadence conversion), 1 Hz records (`bio_activity_records`), monitoring step deltas, HR/stress/Body Battery/SpO2/respiration/HRV (`bio_samples`), sleep levels, and daily summaries (`bio_daily`), stripping Garmin invalid sentinels (`0`, `255`, `65535`, `-2`). Optional `--export-gpx-dir` writes multi-band GNSS + barometric elevation GPX 1.1 tracks. |
| **LibreView CGM (`libreview.py`)** | Abbott FreeStyle LibreView `*_glucose_*.csv` downloads (do not re-save in Excel) | Passive continuous glucose (`Record Type == 0` -> `glucose_mg_dl`, 5-min or 15-min), manual scans (`Record Type == 1` -> `glucose_scan_mg_dl`), and blood strip readings (`Record Type == 2` -> `glucose_strip_mg_dl`) into `bio_samples`, auto-converting `mmol/L` exports to `mg/dL`, collapsing cross-serial phone-upgrade duplicates, and preserving true readings above the app's visual 350 mg/dL graph ceiling. |

### Resolving Floating-Local Sensor Clocks Across Travel & DST

Garmin `.fit` and Google Fit exports carry exact UTC timestamps, whereas Govee thermo-hygrometer CSVs stamp all historical rows in the phone's export-time timezone (`weather.export_timezone`, plus any explicit CLI `--tz-window` overrides) and FreeStyle LibreView CGM CSVs record **naive floating recording-time wall-clock time** without UTC offsets. When you fly across timezones or cross a DST boundary, `core/tz_history.py` and `adapters/libreview.py` reconstruct exact LibreView UTC timestamps in three steps:

1. **Timezone Window Precedence:** Explicit `--tz-window START..END=IANA_TZ` CLI flags override `biometrics.libreview.timezone_windows` and `shared/timezone_windows.yml` ([`examples/timezone_windows.example.yml`](../examples/timezone_windows.example.yml)), which override automatic travel timezone extraction from Google Maps `Timeline.json` (`--timeline` / `paths.timeline_json`), falling back to `biometrics.libreview.home_timezone` in `shared/user.yml` ([`examples/user.example.yml`](../examples/user.example.yml)) / `config.yml` (while Govee exports localize strictly in `weather.export_timezone` unless an explicit CLI `--tz-window` is supplied).
2. **Boundary Snapping:** Travel transitions inferred from `Timeline.json` coordinates snap cleanly to flights and timezone border crossings.
3. **2-Track Dynamic-Programming Clock-Flip De-Interleaving (`libreview.py`):** When a phone shifts timezones mid-sensor or crosses a 25-hour fall-back hour, naive CGM rows can interleave or backtrack in local wall-clock order. `libreview.py` separates overlapping tracks across runs $\ge 15\text{ min}$ so glucose drop rates and hourly means never suffer artificial timestamp inversions.

---

## 2. Psychrometrics & Tent Microclimate Analytics (`cairn weather`)

`core/weather.py` supports either a **single ambient thermo-hygrometer** or **dual thermo-hygrometers** (for example, Sensor `a` clipped outside a pack/vestibule and Sensor `b` kept inside the tent overnight).

### Automatic Indoor Calibration & Solar Spike Screening
- **Quiet Indoor Baseline Auto-Calibration (`weather.auto_calibrate`):** When both sensors sit side-by-side indoors before departure or after returning home (low temperature variance and stable RH over a multi-hour quiet window), `core/weather.py` measures their empirical median temperature and RH bias and applies a symmetric zero-mean offset correction across the expedition so night microclimate deltas reflect real shelter physics rather than factory sensor tolerance.
- **Pack-Lid Solar Spike Filtering:** Daytime readings where an exposed exterior sensor briefly spikes far above the paired sensor during stationary sun exposure are flagged so trail high temperatures remain representative of ambient air.

### Magnus-Tetens Psychrometrics & Overnight Shelter Classifier
From calibrated temperature $T$ ($^\circ\text{C}$) and relative humidity $\text{RH}$ ($\%$), `core/weather.py` derives:
- **Saturation Vapor Pressure:**
  $$e_s(T) = 6.112 \exp\!\left(\frac{17.67\,T}{T + 243.5}\right) \text{ hPa}$$
- **Actual Vapor Pressure & Vapor Pressure Deficit (VPD):**
  $$e_a = e_s(T)\,\frac{\text{RH}}{100}, \qquad \text{VPD} = \frac{e_s(T) - e_a}{10} \text{ kPa}$$
- **Dew Point ($T_d$), Dew Spread ($T - T_d$), and Absolute Humidity ($\text{AH}$ in $\text{g/m}^3$):**
  $$\text{AH} = \frac{216.7\,e_a}{T + 273.15}$$

During overnight camp windows (specifically the `00:00–05:30` local deep-sleep window where human respiration loads an enclosed shelter with water vapor), `core/weather.py` compares $\Delta\text{RH}$, $\Delta\text{AH}$, and $\Delta T$ between sensors `a` and `b` to **automatically classify** each night as `<A> inside / <B> outside` (including automatic `(ROLE SWAP)` detection across nights), `Open-air bivy (slight gear warmth offset)`, `Open-air bivy (sensors converged)`, or `Single sensor (<A>)`. Nights where exterior dew-point spread $T - T_d$ drops to or below `weather.condensation_dew_spread_f` (default $3.5^\circ\text{F}$) are flagged for condensation risk, and shaded post-dawn temperature lows (`06:30–09:30` local) are surfaced separately in `output/_weather_log.md`.

---

## 3. Multi-Source Biometrics, Pro-Rating & Terrain-Grade Stride (`cairn biometrics`)

When multiple devices record overlapping physiology (for example, a Garmin watch worn on the trail, an Android phone logging Health Connect steps in a pocket, and a LibreView CGM patch), `domain/bio_resolution.py` resolves conflicts deterministically using `biometrics.source_priority`:

1. **Exact Interval Step Pro-Rating (`resolve_steps_by_priority` & `resample_steps_to_bins`):** Higher-priority step intervals carve out their exact `[start_ms, end_ms)` window from lower-priority overlapping intervals, pro-rating only the uncovered remainder of the lower-priority interval. Resampling onto arbitrary grids (`5min`, `1h`, or GPX segment windows) conserves total step counts up to floating-point precision.
2. **Sample, Sleep & Activity Deduplication:** Point metrics (`hr_bpm`, `stress`, `body_battery`, `spo2_pct`, `hrv_ms`, `glucose_mg_dl`), sleep stage intervals, and workout activities resolve per metric/window to the highest-priority source present.
3. **Trail vs. Rest vs. Motorized Vehicle Screening (`is_vehicle_segment`):** Comparing GPX ground speed against pro-rated step cadence automatically isolates motorized trailhead shuttles or car transfers (high speed paired with low step cadence), preventing vehicle miles from corrupting hiking pace, trail hours, or stride math.
4. **Terrain-Grade Effective Stride & Cadence:** Across genuine on-trail walking segments, `core/biometrics.py` divides smoothed 3D GPX distance by pro-rated steps across terrain slope bands (steep descent, moderate descent, flat/rolling, moderate climb, steep climb), revealing how step length shortens on steep grades or heavy-pack days.
5. **CGM Glucose Analytics:** When `glucose_mg_dl` samples exist, `output/_biometrics_log.md` and the CGM panel of `output/_biometrics_chart.png` report daily mean, nadir, peak, Time in Range (`glucose_low_mg_dl=70` to `glucose_high_mg_dl=180` mg/dL), and excursion counts across `<70`, `>180`, `>250` (`glucose_very_high_mg_dl`), and `>350` mg/dL thresholds.

---

## 4. 24-Hour Metabolic & Pack-Weight Engine (`cairn energy`)

`cairn energy` (`core/energy.py`, `core/pack_state.py`, and `core/energy_scenarios.py`) integrates route kinematics, time-varying carried load, basal metabolism, and logged nutrition over every hour of the expedition.

### 4.1 Five Mutually Exclusive Daily Metabolic States

Every millisecond of each 24-hour local expedition day is assigned to exactly one state so resting and active calories are never double-counted:

| State | Window / Trigger | Metabolic Rate Formulation |
| :--- | :--- | :--- |
| **1. On-Trail Moving** | GPX segments with ground speed $\ge$ `telemetry.moving_speed_min_mph`, non-vehicle, gap $\le 30\text{ min}$ | Resting BMR + **USARIEM Looney LCDA** net walking & load-carriage cost $W_{\text{walk}}(S, G, \eta, m_{\text{body}}, m_{\text{pack}}(t))$ |
| **2. On-Trail Rest** | Stationary GPX stops (`speed < 0.08 m/s`, low step cadence) during the trail window | Resting BMR + Looney LCDA net standing cost ($0.28\text{ W/kg}$ unloaded when `rest_pack_off: true`, or load-scaled standing) |
| **3. Vehicle / Shuttle** | GPX segments flagged by `is_vehicle_segment` (high speed + low step density) | Resting BMR with zero active walking burn (excluded from `trail_hours`, foot mileage, and Keytel active HR burn) |
| **4. Off-GPX Camp Active** | Pre-hike / post-hike non-trail intervals with recorded camp steps | Resting BMR + `energy.camp_active_kcal_per_step` $\times$ non-trail pro-rated steps |
| **5. Sleep & Camp Rest** | Remaining non-trail hours across the 24-hour UTC-binned local day | Pro-rata resting BMR (`bmr_kcal_day / 24` per UTC hour) across exact partial-hour non-trail remainders |

**Basal Metabolic Rate (BMR) & Thermic Effect of Food (TEF):**
- Unless `rmr_kcal_day` is explicitly provided in `shared/athlete_profile.yml` ([`examples/athlete_profile.example.yml`](../examples/athlete_profile.example.yml)), 24-hour resting BMR uses the **Mifflin-St Jeor** equation ($10\,m_{\text{body,kg}} + 6.25\,h_{\text{cm}} - 5\,\text{age} + s$, with $s = +5$ for `male` and $-161$ for `female`).
- **Looney LCDA Walking Physics:** On moving trail steps, rolling-window GPX grade $G$ (computed across neighboring trackpoints over at least `energy.min_grade_window_m` so dense 1 Hz watch tracks never zero out slope, and clamped symmetrically to `±energy.grade_clamp_pct`, default $[-45\%, +45\%]$) feeds the Looney Load Carriage Decision Aid equation—capturing flat walking $S^{0.58}/S^4$ speed scaling, terrain factor $\eta$, steep uphill mechanical work, the **J-shaped downhill curve** (metabolic minimum on gentle $-5\%$ to $-10\%$ grades followed by rising eccentric quadriceps braking cost on steep canyon descents), and external load ratio $(m_{\text{body}} + m_{\text{pack}}(t))/m_{\text{body}}$.
- **Thermic Effect of Food (`--tef` / `--no-tef`):** Enabled by default (`energy.include_tef: true`, `tef_fraction: 0.10`), adding $10\%$ of consumed caloric intake to daily TDEE so net caloric deficit and estimated tissue mass loss remain energetically closed.

### 4.2 Instantaneous Pack-Weight State Machine (`trips/<slug>/fuel_log.yml` — Template: [`examples/fuel_log.example.yml`](../examples/fuel_log.example.yml))

Rather than assuming a static pack weight, `core/pack_state.py` evaluates total carried mass $m_{\text{pack}}(t)$ continuously across every hour of the trip:

$$m_{\text{pack}}(t) = m_{\text{base,eff}}(t) + m_{\text{containers}} + m_{\text{food,rem}}(t) + m_{\text{trash}}(t) + m_{\text{water}}(t)$$

- **`pack:` Baseline:** Sets `base_weight_lb` (dry gear excluding food and water), `food_container_lb` (bear canister, food bag, or RatSacks), optional `stove_fuel_start_g` (starting canister/liquid fuel mass in grams added to carried base mass), `initial_water_l` ($1\text{ L} \approx 2.20462\text{ lb}$), `max_water_capacity_l`, `drink_l_per_hr_trail`, and optional `drink_l_per_hr_camp` (for unanchored off-trail camp hydration).
- **`intake:` Events & Packaging-to-Trash Conservation:** Items reference `shared/food_catalog.yml` ([`examples/food_catalog.example.yml`](../examples/food_catalog.example.yml)) keys (with optional `qty`, `phase`, `time: "HH:MM"`, and `water_mix_ml`) or inline `{label, kcal, gross_g, net_g, carbs_g, fat_g, protein_g}` entries. Items with `carried: false` (the automatic default for `phase: "pre_hike"`, such as a town breakfast before shouldering the pack) contribute to intake kcal/macros and TEF without adding mass to initial carried food. When a carried ration is eaten at time $t$, its full `gross_g` leaves $m_{\text{food,rem}}(t)$, its `water_mix_ml` deducts reconstitution water from $m_{\text{water}}(t)$, and its wrapper mass (`gross_g - net_g`) transfers automatically into $m_{\text{trash}}(t)$ until a `trash_drop` event occurs.
- **`water:` Events & `remaining_l` Level Anchors:** Supports `refill_to_l` (topping off to a target liter level), `add_l` (adding/dumping a signed liter delta), `trash_drop: true` (zeroing carried trash at a trailhead/camp receptacle), and observed `remaining_l` checkpoints (e.g., *"arrived at camp with 0.4 L left"*). Between `remaining_l` anchors, `PackStateTimeline` solves the exact empirical drinking rate across the span (and otherwise drains at `drink_l_per_hr_trail` strictly during active trail spans) so carried water mass stays bounded and physical.
- **`pack_events:` Deltas:** Supports `trash_drop` (removes `delta_lb` from accumulated trash first, then carried food), `food_giveaway` (adjusts carried food mass by `delta_lb` without logging eaten calories), and base-gear deltas (`kind: "gear_drop"` or custom label adjusting `base_weight_lb` by signed `delta_lb`).

### 4.3 Heart-Rate & CGM Fueling Cross-Checks

- **Keytel HR & Garmin `.fit` Active Kcal:** When heart-rate telemetry or Garmin activity sessions exist, `output/_energy_log.md` compares mechanical Looney LCDA trail expenditure against physiological HR-derived expenditure across genuine non-shuttle trail hours—highlighting days where heat stress, high altitude, dehydration, or technical scrambling elevated cardiovascular strain above pure grade-and-mass mechanics.
- **Hourly Fueling, Balance & CGM Coupling:** Intake timestamps map onto the exact 3,600,000 ms UTC hourly grid (`HourlyEnergyRow` and Panels 1–2 of `output/_energy_chart.png`), aligning directly on `hour_start_ms` with `HourlyBiometricsRow` CGM glucose and heart-rate series to diagnose under-fueling dips on long climbs.

### 4.4 Counterfactual Scenarios & Parameter Sweeps (`scenario` & `sweep`)

- **`cairn energy scenario`:** Define reusable `scenarios:` blocks at the bottom of `fuel_log.yml` (supporting `extends: <parent_scenario>` inheritance, `base_weight_lb`, `pack_delta_lb`, `body_weight_lb`, `terrain_factor`, `initial_water_l`, `intake_scale`, or item/event overrides), or pass ad-hoc CLI flags (`cairn energy scenario --pack-delta-lb -8 --terrain-factor 1.35 --label "Ultralight Off-Trail"`).
- **`cairn energy sweep`:** Quantify sensitivity across an entire parameter range in one command:
  ```bash
  cairn energy sweep --param pack_delta_lb=-10:15:5
  cairn energy sweep --param terrain_factor=1.0:1.6:0.1
  cairn energy sweep --param water_carry_l=1.0,2.0,3.0,4.0
  ```

---

## 5. Multi-Tab Excel Workbook & Downstream Touchpoints (`cairn excel`)

Running `cairn excel` (or `cairn excel --hourly`) consolidates route kinematics and every active telemetry stream into `output/gpx_tracks.xlsx`:

| Worksheet | Included When | Contents |
| :--- | :--- | :--- |
| `Summary` | Always | Per-day 2D/3D distance, moving/elapsed `HH:MM:SS`, start/end/min/max elevation, cumulative ascent/descent, and multi-source GPX provenance |
| `D01_YYYY-MM-DD_<route>` ... | One per resolved GPX day | Smoothed trackpoint table (UTC & local timestamps, source tag, lat, lon, raw/smoothed elevation ft, cumulative miles, gain/loss, speed mph, grade %, moving flag) |
| `Waypoints` | `waypoints.csv` present & enabled | Named landmarks (`Name`, `Latitude`, `Longitude`, `Elevation_ft`, `Source`) loaded from `waypoints.csv` |
| `Weather_Summary` / `Weather_Hourly` | Weather telemetry present (`--hourly` for hourly tab) | Daily trail min/max/avg temp, trail RH range, max VPD, full-day min/max temp, and minimum dew-point spread (`Weather_Summary`), plus 1-hour UTC ambient temp, RH, dew point, VPD, and absolute humidity (`Weather_Hourly`) |
| `Biometrics_Summary` / `Biometrics_Hourly` | Biometrics present (`--hourly` for hourly tab) | Daily total/trail/camp steps, foot distance, effective stride, cadence, trail HR avg/max, sleep duration, and optional CGM summary/excursion counts (`Biometrics_Summary`), plus 1-hour UTC steps, cadence, HR, and optional CGM avg/min/max (`Biometrics_Hourly`) |
| `Energy_Summary` / `Energy_Hourly` | `fuel_log.yml` or `resolved_energy.yml` present (`--hourly` for hourly tab) | Daily terrain factor, BMR, trail/camp active kcal, TEF, TDEE, intake kcal, net & cumulative balance, start/end pack lb, remaining food/trash/water, and optional Garmin FIT active kcal (`Energy_Summary`), plus 1-hour UTC 5-state kcal breakdown, intake, cumulative balance, and decomposed pack/base/food/trash/water lb (`Energy_Hourly`) |

Beyond `output/gpx_tracks.xlsx`, these same resolved reports automatically enrich:
- **`output/<date>/_review/manifest.md` (`cairn units`):** Injects day-level `## Weather`, `## Biometrics & Movement`, and `## Energy & Pack Weight` tables plus per-unit micro-cues (`Weather Cue`, `Biometrics Cue`, `Energy Cue`) alongside camera contact sheets.
- **`output/_bundles/trip_summary_input.md` (`cairn units --summary-input`):** Compiles trip-wide weather, biometrics, and energy/pack burndown tables for narrative summary drafting.
- **`output/_journal/` (`cairn journal`):** Populates interactive day/trip telemetry badges according to your privacy flags (`--weather` on by default; `--biometrics` and `--energy` opt-in).