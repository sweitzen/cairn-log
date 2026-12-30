# Configuration Hierarchy, File Schemas & Package Inventory

## 1. Three-Tier Configuration Precedence & Workspace Layout

`cairn_log.config.loader.load_config` merges settings in deterministic order:

1. **Built-in Frozen Schema (`src/cairn_log/config/schema.py`):** Single-source dataclass defaults (`DEFAULT_CONFIG`), verified by `tests/test_architecture.py` to match the checked-in root `config.yml` in structure and values.
2. **Project Config (`config.yml`, git-tracked):** Repository-wide generic defaults (`UTC`, generic sensor IDs `a` and `b`, generic `garmin_watch` and `health_connect` priorities, zero personal hardware IDs or workstation paths).
3. **User / Workstation Config (`shared/user.yml`, gitignored):** Machine-specific paths (`paths.exiftool_path`, OAuth/API key locations) and personal home timezone defaults.
4. **Portable Trip Lockfile (`trips/<slug>/trip.lock.yml`, when archived):** Host-path-free portable snapshot written by `cairn archive`. Overrides workstation `shared/user.yml` defaults (preserving archived `trip.timezone`, sensors, and basemaps across machines) while keeping host-local `paths` (`portable=False` fields) from `shared/user.yml`.
5. **Trip Config (`trips/<slug>/trip.yml`, gitignored):** Trip-specific timezone, basemap presets, `media.exclude_files`, `story_units.manual_splits` anchors, and journal privacy flags.
6. **CLI Flags:** Explicit command-line arguments (`--day`, `--basemap`, `--weather/--no-weather`, `--strict`, etc.).

Canonical trip-scoped build stages writing artifacts under `trips/<slug>/output/` record an epistemic build receipt at disposable `trips/<slug>/output/_resolved_config.yml` (while read-only `cairn check` without `--out`, counterfactual `cairn energy scenario` / `sweep`, `cairn unbundle`, and `cairn archive` leave `output/_resolved_config.yml` untouched).

### Repository & Trip Workspace Directory Tree

```text
cairn-log/
├── cairn.py                                  # Root CLI launcher (`python cairn.py <cmd>`)
├── config.yml                                # Tier 1 git-tracked generic defaults
├── examples/                                 # 12 starter templates (7 *.example.yml, 4 *.example.md, waypoints.example.csv)
├── shared/                                   # Gitignored personal/workstation resources
│   ├── user.yml                              # Tier 2 workstation paths & personal timezone defaults
│   ├── athlete_profile.yml                   # Physiological baseline for Mifflin-St Jeor BMR & Looney LCDA
│   ├── food_catalog.yml                      # Reusable backcountry ration dictionary (kcal, gross_g, net_g, macros, water_mix_ml)
│   ├── timezone_windows.yml                  # Travel timezone spans for naive-local sensor CSVs
│   ├── Timeline.json                         # Optional Google Maps on-device Location History export
│   └── telemetry.sqlite                      # Multi-year deduplicated UTC-ms SQLite store (`cairn ingest`)
└── trips/                                    # Gitignored self-contained expedition workspaces
    └── 2026-08_alpine-loop/
        ├── trip.yml                          # Tier 3 per-trip overrides (timezone, exclude_files, manual_splits)
        ├── trip.lock.yml                     # Written by `cairn archive` (portable host-path-free config lockfile)
        ├── sources.yml                       # Non-destructive pointers to external master photo/video directories
        ├── fuel_log.yml                      # Optional pack weight, water anchors, rations & counterfactual scenarios
        ├── field_notes.md                    # Optional timestamped, GPS-tagged, frame-anchored & [private] trail notes
        ├── waypoints.csv                     # Optional named trailheads, camps, springs, passes & landmarks
        ├── gpx/                              # Recorded (.gpx) and/or synthesized (synth-YYYYMMDD-*.gpx) daily tracks
        ├── weather/                          # Durable `weather_samples.csv` archival slice (`cairn archive`)
        ├── biometrics/                       # Durable `biometrics_{steps,samples,sleep,activities}.csv` slices
        ├── energy/                           # Durable `resolved_energy.yml` snapshot (`cairn archive` / `cairn energy`)
        ├── descriptions/                     # Permanent human/LLM-authored Markdown narratives
        │   ├── trip_summary.md               # Expedition bookends (YAML frontmatter + ## Intro + ## Outro)
        │   └── 2026-08-10/
        │       ├── Day01_summary.md          # Daily chapter opener (YAML frontmatter + ## Summary)
        │       └── Day01_01_descriptions.md  # Story Unit narrative (YAML frontmatter + ## Story + ## Media)
        └── output/                           # Strictly disposable & regenerable build outputs
            ├── _resolved_config.yml          # Effective configuration receipt for the most recent build stage
            ├── gpx_tracks.xlsx               # Multi-tab GPX + telemetry Excel workbook (`cairn excel`)
            ├── _weather_log.md / _weather_chart.png
            ├── _biometrics_log.md / _biometrics_chart.png
            ├── _energy_log.md / _energy_chart.png
            ├── _bundles/                     # `all_descriptions_bundle.md`, `all_summaries_bundle.md`, `trip_summary_input.md`
            ├── _journal/                     # Self-contained static HTML/CSS/ES6 + WebP site (`cairn journal`)
            └── 2026-08-10/
                ├── _review/                  # `manifest.md` + `Day01_YY_sheet.jpg` contact sheets
                ├── _maps/                    # `Day01_overview_map.jpg`, `Day01_YY_map.jpg` & optional onX `.gpx`
                └── Day01_01/                 # Writable, ExifTool-tagged media copies for Story Unit Day01_01
```

### Telemetry Data Resolution Precedence (Trip Slices vs. `shared/telemetry.sqlite`)

To ensure archived trips on a NAS rebuild identically years later even if `shared/telemetry.sqlite` or `shared/*.yml` have changed or are absent, read stages resolve telemetry in **trip-first order**:

1. **Trip Archival Slices (`trips/<slug>/{weather,biometrics,energy}/`):** If `weather/weather_samples.csv`, `biometrics/biometrics_*.csv`, or `energy/resolved_energy.yml` (on locked archives with `trip.lock.yml`) are present inside the active trip folder, `weather`, `biometrics`, `energy`, `excel`, `units`, and `journal` load them directly (`scope="trip"`).
2. **Shared SQLite & Catalogs (`shared/telemetry.sqlite` & `shared/*.yml`):** On active unarchived trips where trip-local slices have not yet been snapshotted, stages query `shared/telemetry.sqlite`, `shared/athlete_profile.yml`, and `shared/food_catalog.yml` live (`scope="shared"`).

> **Refreshing Slices After Re-Ingestion:** Because trip-local CSV slices take precedence over `shared/telemetry.sqlite`, if you import new sensor files via `cairn ingest` *after* having already snapshotted a trip slice, re-run `cairn archive` (or pass `--archive-slice` to `cairn weather` / `cairn biometrics` / `cairn energy`) so `prefer_sqlite=True` refreshes the trip's CSV/YAML slices from SQLite.

---

## 2. Top-Level `config.yml` Sections (All 16 Sections)

| Section | Dataclass | Responsibility |
| :--- | :--- | :--- |
| `trip` | `TripConfig` | Active `timezone` (`UTC` default), `fallback_utc_offset_hours`, optional fixed `timezone_label` (otherwise DST-aware per date via `tz_label_for`), and `default_days` filter |
| `paths` | `PathsConfig` | Workspace roots (`trips_dir`, `shared_dir`), trip subdirectories (`gpx_dir`, `photos_dir`, `descriptions_dir`, `field_notes`, `waypoints_csv`, `weather_dir`, `biometrics_dir`, `energy_dir`, `fuel_log`, `output_dir`), `shared_telemetry_db`, shared catalogs, and `portable=False` OAuth/API/ExifTool paths |
| `media` | `MediaConfig` | Supported `image_exts`, `video_exts`, case-insensitive `gps_status_token` (`"gps status"`), and non-destructive `exclude_files` filename/glob filters |
| `telemetry` | `TelemetryConfig` | `outlier_threshold_ft`, centered elevation boxcar `ele_smooth_window`, and `moving_speed_min_mph` |
| `gpx` | `GpxConfig` | Multi-source `source_priority` (`garmin_watch`, `onx`, `custom`, `photo_routed`, `photo_breadcrumb`) and temporal dropout `splice_gaps` / threshold controls |
| `weather` | `WeatherConfig` | Dual/single thermo-hygrometer psychrometrics, quiet indoor `auto_calibrate`, solar pack-lid spike threshold, overnight tent interior/exterior classification, and condensation dew-spread threshold |
| `biometrics` | `BiometricsConfig` | `source_priority` (`garmin_watch`, `health_connect`, `fitbit`, `ifit`, `omron_connect`, `libreview_cgm`), motorized vehicle screening thresholds, CGM glucose thresholds (`glucose_low_mg_dl=70`, `glucose_high_mg_dl=180`, `glucose_very_high_mg_dl=250`), and nested `libreview` settings |
| `energy` | `EnergyConfig` | USARIEM Looney LCDA metabolic constants (`default_terrain_factor`, `min_grade_window_m`, `grade_clamp_pct`), `camp_active_kcal_per_step`, and `include_tef` / `tef_fraction` |
| `photo_gpx` | `PhotoGpxConfig` | `cairn synth` stop clustering (`stop_radius_ft`, `min_dwell_sec`), OpenRouteService v2 snapping/detour guards, 3DEP elevation enrichment tier, and Google Timeline fusion settings |
| `story_units` | `StoryUnitsConfig` | Dynamic-programming Story Unit item bounds (`target_min_items=6`, ideal `12`–`24`, `max_items_per_unit=24`), logarithmic-time and spatial break weights, `field_notes` inclusion toggles, and deterministic `manual_splits` mapping |
| `contact_sheets` | `ContactSheetConfig` | Pillow thumbnail grid columns, cell dimensions, header/caption heights, and JPEG quality |
| `excel_upload` | `ExcelUploadConfig` | Local workbook `output_filename` (`gpx_tracks.xlsx`), `include_waypoints_sheet`, and optional Google Drive `drive_sheet_title` / `drive_folder_id` |
| `maps` | `MapsConfig` | Topographic map card basemap preset, card dimensions/DPI, USGS 3DEP DEM contour density/styling, GNIS feature labels, screen-space `pin_cluster_px`, 3-tier FOV wedge colors, `sync_units_from_output`, and `.cache/tiles` location |
| `annotated_gpx` | `AnnotatedGpxConfig` | onX Backcountry GPX 1.1 color/icon `<extensions>` styling and `combine_trip_file` toggle |
| `journal` | `JournalConfig` | Static HTML/WebP journal `output_subdir` (`_journal`), `media_mode` (`web` vs. `link-local`), `default_basemap`, `base_url` / `og_image` OpenGraph social card settings, WebP dimensions & quality, `track_max_points_per_day`, and privacy-by-default telemetry opt-ins |
| `tagging` | `TaggingConfig` | ExifTool `iptc_max_bytes` (`2000`), `instagram_max_chars` (`2200`), title/tag write toggles, overview map summary tagging, and post-write XMP readback verification |

---

## 3. Gitignored Workspace & Shared YAML Schemas

Checked-in starter templates for all twelve gitignored files live in `examples/` (7 YAML files below and 5 authored Markdown/CSV files in Section 4) and are validated automatically by `tests/test_architecture.py`:

- **`shared/user.yml` ([`examples/user.example.yml`](../examples/user.example.yml)):** Partial `config.yml` overlay for workstation tool paths (`paths.exiftool_path`, `paths.ors_api_key_path`, `paths.credentials_path`, `paths.token_path`) and personal home timezone defaults.
- **`shared/athlete_profile.yml` ([`examples/athlete_profile.example.yml`](../examples/athlete_profile.example.yml)):** Reusable physiological baseline consumed by Mifflin-St Jeor BMR, Looney LCDA load-ratio scaling, and Keytel heart-rate cross-checks (`body_weight_lb`, `height_in`, `age`, `sex`, optional `rmr_kcal_day` and `vo2_max`).
- **`shared/food_catalog.yml` ([`examples/food_catalog.example.yml`](../examples/food_catalog.example.yml)):** Reusable ration dictionary under `items:` keyed by slug (`label`, `kcal`, `gross_g` including wrapper, `net_g` edible mass so `gross_g - net_g` transfers automatically to carried pack trash upon consumption, `carbs_g`, `fat_g`, `protein_g`, `sodium_mg`, `caffeine_mg`, and `water_mix_ml` reconstitution water deducted from carried pack water at consumption time).
- **`shared/timezone_windows.yml` ([`examples/timezone_windows.example.yml`](../examples/timezone_windows.example.yml)):** Chronological `timezone_windows` list (`start`, `end`, `timezone`, optional `fallback_offset_hours` and `note`) translating naive wall-clock sensor exports (LibreView CGM CSVs) into exact UTC epoch milliseconds across travel flights and border crossings.
- **`trips/<slug>/trip.yml` ([`examples/trip.example.yml`](../examples/trip.example.yml)):** Partial `config.yml` overlay scoped to a single expedition (`trip.timezone`, `maps.basemap`, `media.exclude_files`, `story_units.manual_splits`, `journal.*`).
- **`trips/<slug>/sources.yml` ([`examples/sources.example.yml`](../examples/sources.example.yml)):** Non-destructive external master media directory manifest supporting `recursive`, `exclude_dirs` (`Edited`, `RAW`, `Rejects`, `Trash`), optional `date_range`, and `directories`:
  ```yaml
  # Windows path warning: use unquoted paths, single quotes ('C:\Users\...'), or forward slashes ('C:/Users/...').
  # Never double-quote Windows backslashes ("C:\Users\...") because YAML parses \U as an 8-hex-digit Unicode escape!
  recursive: false
  exclude_dirs: [Edited, RAW, Rejects, Trash]
  date_range: ["2026-08-10", "2026-08-14"]
  directories:
    - '/mnt/nas/photos/2026/2026-08-10'
  ```
- **`trips/<slug>/fuel_log.yml` ([`examples/fuel_log.example.yml`](../examples/fuel_log.example.yml)):** Pack mass, hydration anchor, ration ledger, and counterfactual scenario specification validated strictly by `domain/fuel_schema.py` and `core/pack_state.py`:
  - **Top-Level Keys:** `schema_version` (optional), `athlete` (optional per-trip override of `shared/athlete_profile.yml`), `food_catalog` / `items` (optional inline additions to `shared/food_catalog.yml`), `pack`, `days`, and `scenarios`.
  - **`pack:` Keys:** `base_weight_lb`, `food_container_lb`, `stove_fuel_start_g` (grams of starting stove fuel added to base mass), `initial_water_l`, `max_water_capacity_l`, `default_terrain_factor` ($\eta \in [0.5, 5.0]$), `rest_pack_off` (`true`/`false`), `initial_food_gross_lb` (`null` auto-sums carried `gross_g` across all logged days, or pin an exact weighed starting food mass in lb), `drink_l_per_hr_trail`, and `drink_l_per_hr_camp` (for unanchored off-trail camp spans).
  - **`days.<YYYY-MM-DD>:` Keys:** `terrain_factor`, `notes`, `intake` (list of `{item, qty, phase, time, carried, water_mix_ml, ...}` catalog entries or `{label, kcal, gross_g, net_g, carbs_g, fat_g, protein_g, sodium_mg, caffeine_mg, ...}` inline entries; `phase: "pre_hike"` defaults to `carried: false`), `water` (list requiring `time: "HH:MM"` plus `location`, `remaining_l` observed anchor, `refill_to_l`, `add_l`, `trash_drop`, `note`), and `pack_events` (list requiring `time: "HH:MM"` plus `kind` in `trash_drop` | `food_giveaway` | `gear_drop`, signed `delta_lb`, and `note`).
  - **`scenarios.<name>:` Keys (`cairn energy scenario`):** `label`, `extends` (single-inheritance parent scenario key), `athlete`, `pack` (setting `initial_food_gross_lb: null` re-sums carried food weight after filtering rations), scalar shortcuts (`pack_weight_lb`/`base_weight_lb`, `pack_delta_lb`, `food_container_lb`, `water_carry_l`/`initial_water_l`, `terrain_factor`, `body_weight_lb`, `intake_scale`), `intake_rules` (`keep_items`, `drop_items`, `keep_off_pack`, `scale_qty`), `drop_pack_events` (list of `kind` names such as `[food_giveaway]`), and per-date `days.<YYYY-MM-DD>` patches (`terrain_factor`, `replace_intake`, `add_intake`, `water`, `pack_events`).

---

## 4. Authoring Markdown & CSV Schemas & Validation Rules

Beyond YAML configuration, `cairn-log` parses five human- or LLM-authored Markdown and CSV file formats inside `trips/<slug>/`.

### 4.1 Story Unit Descriptions (`trips/<slug>/descriptions/<YYYY-MM-DD>/DayXX_YY_descriptions.md` — Template: [`examples/Day01_01_descriptions.example.md`](../examples/Day01_01_descriptions.example.md))

Consumed by `cairn tag`, `cairn maps`, `cairn journal`, `cairn bundle`/`unbundle`, `cairn status`, and `cairn units --summary-input`. Discovered recursively under `descriptions/` (accepting plural `DayXX_YY_descriptions.md` canonically as well as singular `DayXX_YY_description.md`).

```markdown
---
unit: Day01_01
date: 2026-08-10
title: "Stepping Off the Trailhead: Upper Limestone Switchbacks"
location: "Creek Trail, San Juan Mountains"
trail_mile: "0.00–0.96 mi"
elevation_ft: "9,840 → 10,420 ft (net +580 ft)"
time: "8:15 AM – 9:48 AM MDT (1h 33m)"
expected_count: 5
tags:
- Alpine Loop
- Creek Trail
- Limestone
- Day01_01
---

## Story

Morning shade held along the upper limestone alcoves as the grade steepened above the trailhead (9,840 → 10,420 ft).

## Media

- **#01** (`20260810_081512.jpg`): Looking northeast across the upper drainage from the timber-and-stone switchbacks.
- **#02** (`20260810_082910.jpg`): Trail register and cairn at the side-canyon fork, facing south.
- **#03** (`20260810_084105.mp4`): Wind moving through spruce and fir along the exposed saddle.
- **#04** (`20260810_085512.jpg`): Stepping across blocky talus above the creek crossing.
- **#05** (`20260810_090300_GPS Status.jpg`): Satellite lock and barometric elevation check at mile 0.96 (10,420 ft).
```

- **How All 9 Frontmatter Fields Are Used:** `unit` binds the file to `output/<date>/DayXX_YY/`; `title` and `tags` embed into XMP/IPTC/EXIF/QuickTime metadata (`cairn tag`), title `DayXX_YY_map.jpg` (`cairn maps`), and headline the Story Unit card + tag filter chips in `cairn journal`; `date`, `location`, `trail_mile`, `elevation_ft`, and `time` populate Story Unit metadata headers in `cairn journal` (falling back to raw GPX interpolation and `waypoints.csv` `nearest_waypoint` only when omitted); `expected_count` enforces exact `## Media` item count parity.
- **Accepted `## Media` Bullet Formats:** Either ``- **#01** (`filename.jpg`): Caption...`` (recommended) or ``1. `filename.jpg` — Caption...``. Every entry **must stay on a single unwrapped line** with backticks enclosing the exact media basename.

### 4.2 Day Summaries (`trips/<slug>/descriptions/<YYYY-MM-DD>/DayXX_summary.md` — Template: [`examples/Day01_summary.example.md`](../examples/Day01_summary.example.md))

Consumed by `cairn tag --tag-overview-maps` (embedded into `output/<date>/_maps/DayXX_overview_map.jpg`), `cairn journal` (rendered at the top of each `Day X` chapter), `cairn status`, and `cairn bundle --summaries` / `cairn unbundle --summaries`.

```markdown
---
day: Day01
date: 2026-08-10
title: "Creek Trailhead to Upper Basin Camp"
route: "Creek TH to Upper Basin Camp"
distance_mi: 9.40
elevation_ft: "9,840 → 11,640 ft (net +1,800 ft)"
time: "08:15–16:40 MDT (8h 25m)"
tags:
- Day01
- Alpine Loop
- Upper Basin
---

## Summary

Nine-mile climb from valley spruce forest onto alpine benches above timberline, settling into camp before dusk.
```

### 4.3 Trip Summary (`trips/<slug>/descriptions/trip_summary.md` — Template: [`examples/trip_summary.example.md`](../examples/trip_summary.example.md))

Consumed by `cairn journal` (rendered on the `Overview` landing chapter and OpenGraph metadata), `cairn tag` validation, `cairn status`, and `cairn bundle --summaries` / `cairn unbundle --summaries`.

```markdown
---
trip: 2026-08_alpine-loop
title: "Alpine Loop: High Passes & Glaciated Basins"
dates: "2026-08-10 → 2026-08-14"
days: 5
distance_mi: 48.50
elevation_gain_ft: 11420
elevation_loss_ft: 11420
tags:
- Alpine Loop
- Backpacking
---

## Intro

Five-day high-route loop linking three passes above timberline with deep glaciated valleys.

## Outro

All telemetry, maps, and WebP plates compiled reproducibly from raw field tracks and sensor logs.
```

### 4.4 Field Notes (`trips/<slug>/field_notes.md` — Template: [`examples/field_notes.example.md`](../examples/field_notes.example.md))

Freeform expedition notebook grouped under `## Trip` / `## Trip Notes` (expedition-wide notes) and `## YYYY-MM-DD` date headings (e.g., `## 2026-08-10 — Day 1: Creek TH to Upper Basin`). Consumed by `cairn units`, `cairn sync-splits`, `cairn units --summary-input`, `cairn status`, and opt-in `cairn journal --notes`:

```markdown
## Trip
- Carried dual thermo-hygrometers: Sensor A under pack lid by day / outside tent at night, Sensor B inside tent.
- [private | retro] Personal medical or recovery note archived permanently here and omitted from public outputs.

## 2026-08-10 — Day 1: Creek TH to Upper Basin
- Cool breeze at the trailhead; started with 2.5 L water.
- [10:40 | 37.8124, -107.6641] Reliable cold spring trickling 0.5 L/min from limestone seam.
- [2:45 PM | audio] Afternoon wind picked up along the east ridge.
- [20260810_132015.jpg | retro] Brief graupel shower passing over the saddle.
- [20:10 | private] Personal camp note excluded unless `--private-notes` is passed.
```

- **Unit Assignment & Provenance Tags:** Multi-line `<!-- ... -->` HTML comments are stripped before parsing. Bullets anchored to a media filename (`[20260810_132015.jpg | retro]`) bind directly to that item's `#NN` row inside its Story Unit; 24-hour (`[14:45]`) or 12-hour (`[2:45 PM]`) timestamps interpolate exact GPX trail mile/elevation and bind to the enclosing (`±120s`) Story Unit (or inter-unit gap); undated bullets appear at the day level. Extra pipe tokens (`retro`, `audio`) are preserved as provenance tags.
- **Privacy Gating (`[private]` / `[secret]` / `[personal]`):** Stripped by default across `units`, `sync-splits`, `units --summary-input`, and `journal` unless `--private-notes` is explicitly passed.

### 4.5 Named Landmarks (`trips/<slug>/waypoints.csv` — Template: [`examples/waypoints.example.csv`](../examples/waypoints.example.csv))

Optional CSV consumed by **four** stages: (1) `cairn units` / `sync-splits` (`nearest_waypoint` within `story_units.waypoint_match_feet`), (2) `cairn maps` (plotted alongside USGS GNIS features on overview and unit map cards), (3) `cairn excel` (`Waypoints` worksheet when `excel_upload.include_waypoints_sheet: true`), and (4) `cairn journal` (fallback Story Unit `location` label).

```csv
name,lat,lon,ele_ft,category,description
Creek Trailhead,37.798500,-107.672200,9840,trailhead,Main parking area and trail register
Granite Saddle,37.829100,-107.651000,12380,pass,High point of Day 2 traverse
```

- **Accepted Column Aliases (Case-Insensitive):** Name column accepts `name`, `Waypoint_Name`, `waypoint`, `wpt_name`, `wpt`, `title`, `label`, `feature`, or `landmark`; latitude accepts `lat`, `Latitude`, or `y`; longitude accepts `lon`, `lng`, `long`, `Longitude`, or `x`; optional elevation (in feet) accepts `ele_ft`, `elevation_ft`, `elev_ft`, or `altitude_ft`; optional metadata columns `category`/`type` and `description`/`notes` are also preserved.

### 4.6 Summary of Automated Validation Rules

| File | Validator / Command | Enforced Checks |
| :--- | :--- | :--- |
| `DayXX_YY_descriptions.md` | `cairn tag --validate-only [--strict]`, `cairn unbundle` | Valid YAML frontmatter; `unit` matches `DayXX_YY` filename stem; zero duplicate unit IDs across folders; every `## Media` line parses as a single-line backticked filename bullet; `expected_count == len(## Media)`; 1:1 filename bijection with `output/<date>/DayXX_YY/`; `## Story <= 2,200` chars; each caption `<= 2,000` UTF-8 B. Under `--strict`, missing unit `.md` files, `title > 64` UTF-8 B (`IPTC:ObjectName` ceiling), `date` mismatches, and unknown frontmatter keys become hard `[ERROR]` failures (otherwise `[WARN]`). |
| `DayXX_summary.md` & `trip_summary.md` | `cairn tag --validate-only [--strict]`, `cairn unbundle --summaries` | `day` matches `DayXX` stem; zero duplicate day summaries; non-empty `## Summary <= 2,000` UTF-8 B and `<= 2,200` chars; `trip_summary.md` `days` int check plus `## Intro` / `## Outro` and `title <= 64` UTF-8 B checks (promoted from `[WARN]` to `[ERROR]` under `--strict`). |
| `fuel_log.yml` & `food_catalog.yml` | `cairn energy`, `scenario`, `sweep`, `units`, `excel`, `archive` | Known YAML keys at every nesting level (`domain/fuel_schema.py`); valid `YYYY-MM-DD` calendar dates; finite physical bounds (`terrain_factor` in `[0.5, 5.0]`, positive body metrics, non-negative masses); catalog slug existence; required `time` on `water`/`pack_events`; required `item` or `kcal` on `intake`; acyclic `extends` chains. |
| `field_notes.md` & `waypoints.csv` | `cairn status`, `cairn units` | Multi-line HTML comment stripping; valid Gregorian `## YYYY-MM-DD` headings (unrecognized `##` headings warned in `cairn status`); finite WGS84 `[-90, 90]` / `[-180, 180]` coordinates and header-alias verification on `waypoints.csv` (header/row issues warned in `cairn status`). |

---

## 5. External Binary & API Credential Setup

All external tools and cloud services are optional and configured via host-local `portable=False` paths in `shared/user.yml` (never committed to Git):

1. **ExifTool (`cairn tag`):** Install `exiftool` (`brew install exiftool` on macOS, `apt install libimage-exiftool-perl` on Debian/Ubuntu, or `winget install OliverBetz.ExifTool` on Windows; if installing manually from the Windows `.zip` at `exiftool.org`, keep `exiftool_files/` alongside the renamed `exiftool.exe`). If not on `PATH`, set `paths.exiftool_path` in `shared/user.yml` or pass `--exiftool`.
2. **Garmin FIT SDK (`cairn ingest` for `.fit` files):** Install `pip install garmin-fit-sdk` into your virtual environment (imported lazily by `adapters/garmin_fit.py`).
3. **OpenRouteService v2 API Key (`cairn synth --mode routed`):** Create a free key at [openrouteservice.org](https://openrouteservice.org) and store the single-line token in `paths.ors_api_key_path` (`credentials/ors_api_key.txt`), `ORS_API_KEY` / `OPENROUTESERVICE_API_KEY`, or `--api-key`. Responses cache under `.cache/ors`.
4. **Google Maps On-Device `Timeline.json` (`cairn ingest` & `cairn synth`):** Export on-device Location History from your phone (*Android:* Settings $\to$ Location $\to$ Location Services $\to$ Timeline $\to$ Export Timeline data; *iOS:* Google Maps $\to$ Settings $\to$ Personal content $\to$ Export Timeline data) and save `Timeline.json` in `shared/` or pass `--timeline`.
5. **Google Cloud Desktop OAuth2 (`cairn excel --upload`):** Only needed when converting local `.xlsx` workbooks into Google Sheets. Enable the **Google Drive API** on a Google Cloud project, download a **Desktop App** OAuth client JSON to `paths.credentials_path` (in `shared/user.yml`), and run `cairn excel --upload` once to authorize `drive.file` access and cache `token.json` at `paths.token_path`.

---

## 6. Complete Package & Frontend Asset Inventory

Every module and asset inside `src/cairn_log/` belongs to one of the seven architectural layers:

- **Package Root & Layer 6 CLI Entrypoint:**
  - `src/cairn_log/__init__.py` — Package version and canonical HTTP `USER_AGENT` export
  - `src/cairn_log/cli.py` — `TrackingArgumentParser` unified `cairn` CLI dispatcher across all 18 subcommands
- **Layer 0 — Pure Domain Primitives (`domain/`):**
  - `src/cairn_log/domain/__init__.py` — Public domain constant and normalizer exports
  - `src/cairn_log/domain/bio_resolution.py` — Deterministic multi-source step interval pro-rating and sample deduplication
  - `src/cairn_log/domain/constants.py` — Regexes, media extensions, basemap presets/aliases, and IPTC/social byte ceilings
  - `src/cairn_log/domain/fs_io.py` — Cross-platform writable `output/` file copying and read-only-safe file/tree removal
  - `src/cairn_log/domain/fuel_schema.py` — Strict `fuel_log.yml`, `food_catalog.yml`, and counterfactual `scenarios:` key/date validator
  - `src/cairn_log/domain/geo.py` — Haversine kinematics, Web Mercator projection math, US 3DEP bounds, and ISO date extraction
  - `src/cairn_log/domain/telemetry_models.py` — Pure frozen dataclasses for SQLite/adapter rows and UTC-ms conversions
  - `src/cairn_log/domain/time_windows.py` — DST-safe 3,600,000 ms UTC hour bins, 12h/24h local time parsing, and travel TZ windows
  - `src/cairn_log/domain/yaml_io.py` — Deterministic YAML loader/dumper (with pure-Python fallback), scalar coercers, and Markdown frontmatter splitter
- **Layer 1 — Declarative Configuration (`config/`):**
  - `src/cairn_log/config/__init__.py` — Public configuration schema and loader surface
  - `src/cairn_log/config/loader.py` — 3-tier YAML configuration merger, path resolver, and portable `trip.lock.yml` writer
  - `src/cairn_log/config/schema.py` — Single-source frozen dataclasses for all 16 `config.yml` sections (`DEFAULT_CONFIG`)
- **Layer 2 — Hardware/Cloud Adapters (`adapters/`) & External I/O Services (`services/`):**
  - `src/cairn_log/adapters/__init__.py` — Vendor telemetry parser package exports
  - `src/cairn_log/adapters/garmin_fit.py` — Binary Garmin `.fit` activity/monitoring/sleep parser and GPX 1.1 track exporter
  - `src/cairn_log/adapters/google_fit.py` — Google Takeout Fit step, heart-rate, and sleep archive parser
  - `src/cairn_log/adapters/google_timeline.py` — On-device Google Maps `Timeline.json` visit, path, and `rawSignals` parser
  - `src/cairn_log/adapters/govee.py` — Govee thermo-hygrometer CSV/ZIP parser with 25-hour DST fall-back fold tracking
  - `src/cairn_log/adapters/libreview.py` — Abbott FreeStyle LibreView CGM CSV parser with 2-track DP clock-flip de-interleaving
  - `src/cairn_log/services/__init__.py` — Lazy service exports isolating heavy network/imaging dependencies
  - `src/cairn_log/services/dem.py` — USGS 3DEP 10 m DEM tile fetcher, disk cache, and bilinear elevation sampler
  - `src/cairn_log/services/elevation.py` — Multi-tier track elevation enricher (USGS 3DEP $\to$ ORS $\to$ EXIF)
  - `src/cairn_log/services/exiftool.py` — Cross-platform ExifTool discovery, format-aware JSON batch writer, and XMP readback verifier
  - `src/cairn_log/services/gnis.py` — USGS GNIS summits, canyons, springs, and geographic landmark query client
  - `src/cairn_log/services/google_drive.py` — Desktop OAuth2 Google Drive `.xlsx`-to-Google-Sheets uploader
  - `src/cairn_log/services/ors_routing.py` — OpenRouteService v2 hiking/driving route geometry client with local disk cache
  - `src/cairn_log/services/tiles.py` — XYZ/ArcGIS slippy-map tile fetcher, disk cache, and Mercator raster stitcher
- **Layer 3 — Domain Engines & State Machines (`core/`):**
  - `src/cairn_log/core/__init__.py` — Core analytical engine package root
  - `src/cairn_log/core/archive.py` — Standalone NAS archival slice & `trip.lock.yml` orchestrator
  - `src/cairn_log/core/bearings.py` — 3-tier camera viewing bearing resolver (EXIF `GPSImgDirection` $\to$ caption prose $\to$ clean pin)
  - `src/cairn_log/core/biometrics.py` — Multi-source step/HR/sleep/CGM resolver, vehicle screener, and terrain-grade stride analyzer
  - `src/cairn_log/core/day_selectors.py` — Unified `--day`, `--unit`, `--all`, and `trip.default_days` filter engine
  - `src/cairn_log/core/descriptions.py` — `DayXX_YY_descriptions.md` parser, single-line `## Media` validator, and Markdown bundler/unbundler
  - `src/cairn_log/core/energy.py` — 24-hour 5-state USARIEM Looney LCDA + Keytel HR metabolic engine
  - `src/cairn_log/core/energy_scenarios.py` — Counterfactual `fuel_log.yml` scenario inheritance evaluator and 1-D parameter sweep engine
  - `src/cairn_log/core/field_notes.py` — `field_notes.md` parser, HTML comment stripper, privacy filter, and unit/GPX timestamp matcher
  - `src/cairn_log/core/gpx_alignment.py` — `waypoints.csv` alias-aware landmark loader and camera-vs-GPX clock-skew/outlier evaluator
  - `src/cairn_log/core/gpx_io.py` — Unified GPX 1.1 loader, priority track splicer, kinematic smoother, and timestamp interpolator
  - `src/cairn_log/core/ingest.py` — SHA-256 deduplicated multi-adapter ingestion router into `shared/telemetry.sqlite`
  - `src/cairn_log/core/journal_model.py` — Serializable `window.CAIRN_TRIP` data-model compiler and WebP transcode job planner
  - `src/cairn_log/core/media_io.py` — Single-pass EXIF/QuickTime timestamp, GPS, and compass bearing extractor
  - `src/cairn_log/core/pack_state.py` — Athlete profile, food catalog, and continuous piecewise-linear pack/food/trash/water mass timeline
  - `src/cairn_log/core/photo_sources.py` — Non-destructive `sources.yml` directory scanner, `exclude_files` matcher, and collision detector
  - `src/cairn_log/core/route_synth.py` — Stop-clustered breadcrumb and ORS-routed GPX 1.1 synthesizer fused with Google Timeline
  - `src/cairn_log/core/summaries.py` — `DayXX_summary.md` and `trip_summary.md` parser, validator, and summary bundler/unbundler
  - `src/cairn_log/core/telemetry_db.py` — SQLite connection manager, read-only URI safety, and normalized CRUD queries
  - `src/cairn_log/core/telemetry_schema.py` — SQLite Schema v1 `STRICT` DDL (9 tables and 4 human-readable UTC views)
  - `src/cairn_log/core/telemetry_slices.py` — Portable per-trip tall UTC weather and biometrics CSV slice readers/writers
  - `src/cairn_log/core/trip_plan.py` — Localized media alignment, dynamic-programming Story Unit solver, `manual_splits`, and `output/` folder sync
  - `src/cairn_log/core/tz_history.py` — Travel timezone window resolver combining CLI overrides, `timezone_windows.yml`, and `Timeline.json`
  - `src/cairn_log/core/weather.py` — Dual/single thermo-hygrometer indoor auto-calibration, Magnus-Tetens psychrometrics, and tent classifier
- **Layer 4 — Visual, Document & Web Renderers (`renderers/` & `assets/journal/`):**
  - `src/cairn_log/renderers/__init__.py` — Output renderer package root
  - `src/cairn_log/renderers/annotated_gpx.py` — onX Backcountry GPX 1.1 track and color/icon `<extensions>` writer
  - `src/cairn_log/renderers/charts.py` — Dark-slate multi-panel Matplotlib PNG charts for weather, biometrics/CGM, energy, scenarios, and sweeps
  - `src/cairn_log/renderers/contact_sheets.py` — Numbered Pillow JPEG thumbnail contact-sheet renderer (`DayXX_YY_sheet.jpg`)
  - `src/cairn_log/renderers/excel_workbook.py` — Multi-tab `openpyxl` `.xlsx` workbook builder (`Summary`, daily GPX, `Waypoints`, telemetry/hourly tabs)
  - `src/cairn_log/renderers/journal_bundle.py` — Static HTML/CSS/JS writer, EXIF-stripped WebP transcoder, and `1200x630` OpenGraph card renderer
  - `src/cairn_log/renderers/map_cards.py` — Topographic `DayXX_overview_map.jpg` and `DayXX_YY_map.jpg` compositor with elevation profile inset
  - `src/cairn_log/renderers/map_clustering.py` — Screen-space photo/video pin clustering and leader-line layout solver
  - `src/cairn_log/renderers/map_contours.py` — USGS 3DEP DEM vector contour generator, cliff feathering, and collision-free elevation labels
  - `src/cairn_log/renderers/map_decorations.py` — Camera FOV wedges, GNIS/waypoint landmark labels, scale bars, and legends
  - `src/cairn_log/renderers/markdown_reports.py` — Markdown formatters for `manifest.md`, `trip_summary_input.md`, alignment checks, and telemetry logs
  - `src/cairn_log/renderers/telemetry_exports.py` — Regular-grid wide CSV exporters for weather, biometrics, and hourly energy
  - `src/cairn_log/assets/journal/index.html` — Responsive dark/light static journal HTML shell with OpenGraph template slots
  - `src/cairn_log/assets/journal/styles.css` — Split-pane desktop and `100dvh` mobile journal stylesheet
  - `src/cairn_log/assets/journal/cairn_map.css` — Stylesheet for the first-party `CairnMap` 2D slippy-map engine
  - `src/cairn_log/assets/journal/cairn_map.js` — Zero-dependency ES6 2D Web Mercator tile, SVG polyline, pin, and FOV wedge map engine
  - `src/cairn_log/assets/journal/app.js` — ES6 journal SPA controller (chapters, elevation scrubber, lightbox swipe, search/tags, `?social=1` helper)
- **Layer 5 — Thin CLI Stage Orchestrators (`pipeline/`):**
  - `src/cairn_log/pipeline/__init__.py` — Pipeline stage package root
  - `src/cairn_log/pipeline/alignment.py` — `cairn check` CLI stage
  - `src/cairn_log/pipeline/archive.py` — `cairn archive` CLI stage
  - `src/cairn_log/pipeline/biometrics_log.py` — `cairn biometrics` CLI stage
  - `src/cairn_log/pipeline/energy_log.py` — `cairn energy` (plus nested `scenario` and `sweep`) CLI stage
  - `src/cairn_log/pipeline/gpx_excel.py` — `cairn excel` CLI stage
  - `src/cairn_log/pipeline/ingest.py` — `cairn ingest` CLI stage
  - `src/cairn_log/pipeline/journal.py` — `cairn journal` CLI stage
  - `src/cairn_log/pipeline/maps.py` — `cairn maps` CLI stage
  - `src/cairn_log/pipeline/story_units.py` — `cairn units`, `cairn sync-splits`, `cairn bundle`, and `cairn unbundle` CLI stages
  - `src/cairn_log/pipeline/synthesize_gpx.py` — `cairn synth` CLI stage
  - `src/cairn_log/pipeline/tagger.py` — `cairn tag` CLI stage
  - `src/cairn_log/pipeline/weather_log.py` — `cairn weather` CLI stage
  - `src/cairn_log/pipeline/workspace.py` — `cairn init`, `cairn status`, and `cairn clean-cache` CLI stages
