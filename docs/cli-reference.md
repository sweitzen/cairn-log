# cairn-log CLI Reference

All pipeline stages run through the unified `cairn` executable (`python cairn.py <command>` or `cairn <command>` after `pip install -e .`). Individual `pipeline/*.py` modules are pure stage orchestrators and do not expose standalone `python -m` CLIs.

## Normalized Flag Conventions

- **Global Selection:** `--config <path>` and `--trip <slug-or-path>` work either before or after any subcommand (including nested `cairn energy scenario` and `cairn energy sweep`). For completeness, global flags are listed once under **Global Flags** and omitted from individual command tables below unless specific positional interplay applies.
- **Trip Workspace Requirement:** Trip-scoped commands require an active trip under `trips/<slug>/` (auto-selected when a single trip workspace exists, or selected explicitly via `--trip`). Global commands (`init`, `status`, `ingest`, `clean-cache`) run with `require_trip=False` and do not auto-bind a sole trip workspace unless `--trip` is explicitly supplied.
- **Disposable Build Receipts:** Canonical trip-scoped stages writing build artifacts into `trips/<slug>/output/` record a resolved configuration snapshot at `trips/<slug>/output/_resolved_config.yml` (read-only `cairn check` without `--out`, counterfactual `cairn energy scenario` / `sweep`, `cairn unbundle`, and `cairn archive` do not overwrite this receipt). Everything inside `trips/<slug>/output/` is strictly disposable and reproducible.
- **Output Paths:** `--out` names a single output file; `--out-dir` names an output directory.
- **Input Overrides:** `--photos-dir`, `--gpx-dir`, `--descriptions-dir`, `--fuel-log`, and `--source` use uniform names across stages.
- **Boolean Feature Toggles:** Paired `--<feature>` / `--no-<feature>` switches use `argparse.BooleanOptionalAction` so config defaults can be overridden in either direction.

## Global Flags

| Flag | Description |
| :--- | :--- |
| `--version` | Print the `cairn-log` package version and exit. |
| `--config` | Override root project `config.yml` path (accepted before or after any subcommand). |
| `--trip` | Active trip slug under `trips/<slug>/` or explicit trip directory path (accepted before or after any subcommand). |

---

## Subcommands

### `cairn init`

**Scope:** Global (trip optional)
**Synopsis:** `cairn init <slug> [options]`

Bootstraps a new expedition workspace under `trips/<slug>/` containing standard subdirectories (`gpx/`, `weather/`, `biometrics/`, `energy/`, `descriptions/`, `output/`) and trip templates (`trip.yml`, `sources.yml`, `fuel_log.yml`, `field_notes.md`). Also bootstraps any missing shared starter templates into `shared/` (`user.yml`, `athlete_profile.yml`, `food_catalog.yml`, `timezone_windows.yml`) without clobbering existing user files (checked-in reference templates for all 12 gitignored shared, trip, and `descriptions/` files live in `examples/`). Refuses to modify a non-empty trip directory unless `--force` (fill missing files only) or `--overwrite` (replace template files) is supplied.

| Flag | Description |
| :--- | :--- |
| `--title` | Human-readable trip title comment/sheet title written into `trip.yml`. |
| `--timezone` | IANA timezone for local day slicing (default: `UTC`). |
| `--timezone-label` | Optional fixed timezone abbreviation for `trip.yml` (otherwise resolved dynamically per date for DST awareness). |
| `--fallback-utc-offset` | Fixed UTC offset in hours used only when host IANA `tzdata` is unavailable. |
| `--start-date` | Optional inclusive start date (`YYYY-MM-DD`) written to `sources.yml`. |
| `--end-date` | Optional inclusive end date (`YYYY-MM-DD`) written to `sources.yml`. |
| `--source-folder` | External master photo source directory added to `sources.yml` (repeatable). |
| `--trips-dir` | Override parent directory for trip workspaces (default: `trips/`). |
| `--force` | Initialize missing template files inside an existing non-empty trip directory without overwriting existing YAML/Markdown files. |
| `--overwrite` | Overwrite existing `trip.yml`, `sources.yml`, `fuel_log.yml`, and `field_notes.md` templates. |

---

### `cairn status`

**Scope:** Global (trip optional)
**Synopsis:** `cairn status [options]`

Read-only diagnostic command that inspects `shared/telemetry.sqlite` row counts, registered sensor devices, and ingested archive history alongside every discovered trip workspace (or a single trip when `--trip` is passed). For each trip, reports GPX day count and multi-source provenance, configured external photo source directory counts from `sources.yml`, archival slice vs. SQLite coverage (`weather`, `biometrics`, `energy`), `trip.lock.yml` status, and authored description progress, and optional `field_notes.md` / `waypoints.csv` counts (plus header or section warnings). Never creates or mutates `shared/telemetry.sqlite` or `output/`.

| Flag | Description |
| :--- | :--- |
| `--trips-dir` | Override parent directory scanned for trips (default: `trips/`). |

---

### `cairn ingest`

**Scope:** Global (trip optional)
**Synopsis:** `cairn ingest [<path> ...] [options]`

Parses raw hardware and cloud telemetry exports—Govee thermo-hygrometer `.zip`/`.csv` files, Google Fit Takeout `.zip` archives, Garmin `.fit` files or folders (requires optional `garmin-fit-sdk`), and FreeStyle LibreView glucose `.csv` exports—and upserts normalized UTC-millisecond rows into `shared/telemetry.sqlite`. Every input file is fingerprinted by SHA-256 in `ingest_log`, making repeated runs idempotent unless `--force` is passed. Floating-local CSVs (Govee, LibreView) are converted to exact UTC using automatic travel timezone windows extracted from Google Maps `Timeline.json`, `shared/timezone_windows.yml`, or repeatable `--tz-window` overrides. When `<path> ...` is omitted, scans `shared/` for files matching configured weather and biometrics filename globs.

| Positional / Flag | Description |
| :--- | :--- |
| `<path> ...` | Zero or more sensor `.zip`, `.csv`, or `.fit` files (or directories scanned recursively) to import into `shared/telemetry.sqlite`. When omitted (without `--delete-weather-device`), scans `shared/` non-recursively for configured sensor filename globs. |
| `--device` | Explicit device/source ID override for single-sensor CSV or FIT imports. |
| `--tz-window` | Timezone window override (`START..END=IANA_TZ`) for naive-local sensor CSVs (repeatable). |
| `--timeline` | Optional Google Maps `Timeline.json` path for automatic travel timezone window extraction. |
| `--timeline-tz` | Enable automatic travel timezone window extraction from `Timeline.json` (default: enabled when Timeline JSON is present). |
| `--no-timeline-tz` | Disable automatic travel timezone window extraction from `Timeline.json`. |
| `--export-gpx-dir` | Optional directory (such as `trips/<slug>/gpx`) where GPS-bearing Garmin `.fit` activities are simultaneously exported as GPX 1.1 tracks. |
| `--delete-weather-device` | Remove all `weather_samples` and `devices` rows for `DEVICE_ID` from `shared/telemetry.sqlite`. |
| `--force` | Re-import files even if their SHA-256 digest is already recorded in `ingest_log`. |
| `--dry-run` | Parse and validate all input files and report row counts without creating or mutating `shared/telemetry.sqlite`. |

---

### `cairn archive`

**Scope:** Trip-scoped
**Synopsis:** `cairn archive [options]`

Materializes self-contained, human-readable archival inputs inside `trips/<slug>/` so a finished expedition can be moved to long-term NAS storage and rebuilt on any machine without `shared/telemetry.sqlite` or `shared/*.yml`. Queries `shared/telemetry.sqlite` first (`prefer_sqlite=True`) to refresh `weather/weather_samples.csv` (including pre/post-trip indoor auto-calibration hours), `biometrics/biometrics_{steps,samples,sleep,activities}.csv`, `energy/resolved_energy.yml`, and a workstation-path-free `trips/<slug>/trip.lock.yml` (`portable=False` fields automatically stripped). Honors per-trip `weather.enabled`, `biometrics.enabled`, and `energy.enabled` toggles unless explicitly overridden on the CLI.

| Flag | Description |
| :--- | :--- |
| `--weather` | Include tall UTC `weather_samples.csv` slice under `trips/<slug>/weather/`. |
| `--no-weather` | Omit tall UTC `weather_samples.csv` slice under `trips/<slug>/weather/`. |
| `--biometrics` | Include tall UTC `biometrics_*.csv` slices under `trips/<slug>/biometrics/`. |
| `--no-biometrics` | Omit tall UTC `biometrics_*.csv` slices under `trips/<slug>/biometrics/`. |
| `--energy` | Include durable `energy/resolved_energy.yml` snapshot under `trips/<slug>/energy/`. |
| `--no-energy` | Omit durable `energy/resolved_energy.yml` snapshot under `trips/<slug>/energy/`. |
| `--lock` | Write portable workstation-path-free `trips/<slug>/trip.lock.yml` (default: enabled). |
| `--no-lock` | Skip writing `trips/<slug>/trip.lock.yml`. |
| `--dry-run` | Inspect archival slices and row counts that would be snapshotted without writing files. |

---

### `cairn synth`

**Scope:** Trip-scoped
**Synopsis:** `cairn synth [options]`

Reconstructs daily GPX 1.1 tracks (`trips/<slug>/gpx/synth-YYYYMMDD-synthesized-route.gpx`) for expedition dates that lack a recorded watch or phone track, fusing geotagged photo EXIF coordinates with optional Google Maps `Timeline.json` visits/paths/rawSignals, OpenRouteService v2 hiking/driving geometry (`routed` mode), and USGS 3DEP 10 m DEM elevations. Dates that already have an authentic recorded GPX in `trips/<slug>/gpx/` are automatically skipped to protect ground-truth recordings unless `--force` is passed.

| Flag | Description |
| :--- | :--- |
| `--photos-dir` | Override photos directory or `sources.yml` path. |
| `--out-dir` | Output directory for synthesized GPX files (default: `trips/<slug>/gpx/`). |
| `--day` | Specific day number(s) or `YYYY-MM-DD` date(s) to synthesize (repeatable; incompatible with `--all`). |
| `--all` | Synthesize tracks for all discovered photo/Timeline dates within the trip range. |
| `--timeline` | Google Maps `Timeline.json` path override. |
| `--api-key` | OpenRouteService v2 API key override (otherwise read from `paths.ors_api_key_path` or `ORS_API_KEY` / `OPENROUTESERVICE_API_KEY`). |
| `--mode` | Synthesis geometry mode: `breadcrumb` (straight legs between clustered stops/breadcrumbs) or `routed` (ORS v2 trail/road snapping with detour guards). |
| `--profile` | Routing profile override: `auto`, `hike`, or `drive` (default: `config.yml` `photo_gpx.profile`). |
| `--raw-signals` | Include high-frequency Google Timeline `rawSignals` GPS breadcrumbs when fusing Timeline JSON. |
| `--no-raw-signals` | Omit Google Timeline `rawSignals` GPS breadcrumbs. |
| `--offline` | Disable live ORS and USGS 3DEP HTTP calls (use local `.cache/` + straight-leg / EXIF elevation fallbacks). |
| `--force` | Synthesize even on dates where an authentic recorded GPX track already exists. |

---

### `cairn check`

**Scope:** Trip-scoped
**Synopsis:** `cairn check [options]`

Read-only camera-to-GPX alignment diagnostic that interpolates every photo/video timestamp against the resolved daily GPX track, reporting median and maximum spatial error (in feet), internal GPX temporal dropouts, multi-source gap-splicing provenance, spatial outliers exceeding `--outlier-ft`, and estimated camera clock drift. Prints a per-day summary table to stdout and optionally writes a Markdown audit report when `--out` is specified.

| Flag | Description |
| :--- | :--- |
| `--photos-dir` | Override photos directory or `sources.yml` path. |
| `--gpx-dir` | Override GPX directory (default: `trips/<slug>/gpx/`). |
| `--out` | Optional Markdown alignment report output file path. |
| `--day` | Filter diagnostics to specific day number(s) or `YYYY-MM-DD` date(s) (repeatable; incompatible with `--all`). |
| `--all` | Inspect all discovered GPX dates (overriding `trip.default_days`). |
| `--outlier-ft` | Spatial distance threshold in feet between EXIF GPS and GPX-interpolated position for flagging outliers (default: `telemetry.outlier_threshold_ft`). |

---

### `cairn excel`

**Scope:** Trip-scoped
**Synopsis:** `cairn excel [options]`

Builds a formatted multi-tab `.xlsx` workbook (default: `trips/<slug>/output/gpx_tracks.xlsx`) combining a `Summary` sheet, an optional `Waypoints` sheet, one kinematic trackpoint tab per resolved GPX day (`D01_YYYY-MM-DD_<route>`, ...), and automatic `Weather_Summary`, `Biometrics_Summary`, and `Energy_Summary` tabs whenever those telemetry streams exist (plus `*_Hourly` tabs on a unified DST-safe 3,600,000 ms UTC grid when `--hourly` is enabled). Local workbook generation is always the default; Google Drive conversion to a Google Sheet occurs only when `--upload` or `--upload-only` is passed.

| Flag | Description |
| :--- | :--- |
| `--day` | Filter workbook export to specific day number(s) or `YYYY-MM-DD` date(s) (repeatable; incompatible with `--all`). |
| `--all` | Include all discovered GPX dates in the workbook (overriding `trip.default_days`). |
| `--gpx-dir` | Override GPX directory (default: `trips/<slug>/gpx/`). |
| `--out` | Output `.xlsx` workbook file path (default: `output/gpx_tracks.xlsx`). |
| `--waypoints` | Optional `waypoints.csv` file path override. |
| `--weather` | Include `Weather_Summary` (and `Weather_Hourly` when `--hourly` is active) tabs. |
| `--no-weather` | Omit `Weather_Summary` and `Weather_Hourly` tabs. |
| `--biometrics` | Include `Biometrics_Summary` (and `Biometrics_Hourly` when `--hourly` is active) tabs. |
| `--no-biometrics` | Omit `Biometrics_Summary` and `Biometrics_Hourly` tabs. |
| `--energy` | Include `Energy_Summary` (and `Energy_Hourly` when `--hourly` is active) tabs. |
| `--no-energy` | Omit `Energy_Summary` and `Energy_Hourly` tabs. |
| `--hourly` | Include `Weather_Hourly`, `Biometrics_Hourly`, and `Energy_Hourly` tabs for active telemetry domains. |
| `--no-hourly` | Omit hourly telemetry tabs. |
| `--upload` | Upload the newly generated `.xlsx` workbook to Google Drive as a Google Sheet via OAuth2. |
| `--upload-only` | Upload an existing local `.xlsx` workbook to Google Drive without rebuilding it. |
| `--title` | Override Google Sheet title when uploading. |
| `--folder-id` | Override destination Google Drive folder ID when uploading. |

---

### `cairn weather`

**Scope:** Trip-scoped
**Synopsis:** `cairn weather [options]`

Resolves single- or dual-sensor thermo-hygrometer data (reading `trips/<slug>/weather/weather_samples.csv` if archived, otherwise querying `shared/telemetry.sqlite`), performs quiet indoor inter-sensor auto-calibration, screens pack-lid solar spikes, classifies overnight inside-tent vs. exterior ambient sensors via deep-sleep absolute humidity ($\Delta\text{AH}$), and computes Magnus-Tetens dew point, absolute humidity, and vapor pressure deficit (VPD). Writes `output/_weather_log.md` and a 3-panel dark-slate `output/_weather_chart.png` by default; exits cleanly as a silent no-op if no weather samples overlap the trip window.

| Flag | Description |
| :--- | :--- |
| `--day` | Filter analysis to specific day number(s) or `YYYY-MM-DD` date(s) (incompatible with `--all`). |
| `--all` | Analyze all discovered GPX dates (overriding `trip.default_days`). |
| `--gpx-dir` | Override GPX directory used for trail-window vs. camp-window partitioning. |
| `--out` | Output Markdown weather report path (default: `output/_weather_log.md`). |
| `--csv-out` | Optional wide minute-grid ambient weather CSV export path. |
| `--chart-out` | Output PNG weather chart path (default: `output/_weather_chart.png`). |
| `--chart` | Enable 3-panel weather PNG chart rendering (Temp/Dew Point, RH, VPD). |
| `--no-chart` | Disable 3-panel weather PNG chart rendering. |
| `--archive-slice` | Refresh tall UTC `weather_samples.csv` in `trips/<slug>/weather/` across all trip GPX dates straight from `shared/telemetry.sqlite` (default: disabled). |
| `--no-archive-slice` | Skip snapshotting `trips/<slug>/weather/weather_samples.csv`. |

---

### `cairn biometrics`

**Scope:** Trip-scoped
**Synopsis:** `cairn biometrics [options]`

Resolves multi-source physiological streams (steps, heart rate, stress, Body Battery, SpO2, HRV, sleep stages, Garmin `.fit` activities, and FreeStyle LibreView CGM glucose) from `trips/<slug>/biometrics/biometrics_*.csv` or `shared/telemetry.sqlite` according to `biometrics.source_priority`, pro-rating overlapping step intervals with exact step conservation. Cross-references GPX kinematics to separate active trail steps, trail rest breaks, motorized vehicle/shuttle transfers, and off-GPX camp steps while computing effective stride length across terrain grade bands. Writes `output/_biometrics_log.md` and `output/_biometrics_chart.png`; silently no-ops when no biometrics records exist for the trip.

| Flag | Description |
| :--- | :--- |
| `--day` | Filter analysis to specific day number(s) or `YYYY-MM-DD` date(s) (incompatible with `--all`). |
| `--all` | Analyze all discovered GPX dates (overriding `trip.default_days`). |
| `--gpx-dir` | Override GPX directory used for trail/camp split, vehicle screening, and grade-band stride math. |
| `--out` | Output Markdown biometrics report path (default: `output/_biometrics_log.md`). |
| `--csv-out` | Optional regular-grid wide biometrics CSV export path. |
| `--freq` | Time-grid interval for `--csv-out`, such as `1min`, `5min`, `30min`, or `1h` (default: `5min`). |
| `--chart-out` | Output PNG biometrics chart path (default: `output/_biometrics_chart.png`). |
| `--chart` | Enable multi-panel biometrics PNG chart rendering (hourly steps, HR, and automatic CGM panel when glucose data exists). |
| `--no-chart` | Disable multi-panel biometrics PNG chart rendering. |
| `--archive-slice` | Refresh tall UTC `biometrics_{steps,samples,sleep,activities}.csv` slices in `trips/<slug>/biometrics/` across all trip GPX dates straight from `shared/telemetry.sqlite` (default: disabled). |
| `--no-archive-slice` | Skip snapshotting `trips/<slug>/biometrics/` CSV slices. |

---

### `cairn energy`

**Scope:** Trip-scoped
**Synopsis:** `cairn energy [options]` (or `cairn energy scenario ...` / `cairn energy sweep ...`)

Runs the 24-hour 5-state USARIEM Looney Load Carriage Decision Aid (LCDA) metabolic model coupled to an instantaneous pack-weight state machine driven by `trips/<slug>/fuel_log.yml` (layered over `shared/athlete_profile.yml` and `shared/food_catalog.yml`, or read from `trips/<slug>/energy/resolved_energy.yml` on locked NAS archives). Computes hourly and daily TDEE across On-Trail Moving, On-Trail Rest, Vehicle/Shuttle Transit, Camp Active, and Sleep/Camp Rest states (plus optional ~10% Thermic Effect of Food), tracks base/food/trash/water pack burndown, and cross-checks Keytel HR / Garmin active kcal and CGM glucose trends. Writes `output/_energy_log.md` and 3-panel `output/_energy_chart.png`; silently no-ops when `fuel_log.yml` and `resolved_energy.yml` are absent.

| Flag | Description |
| :--- | :--- |
| `--day` | Filter analysis to specific day number(s) or `YYYY-MM-DD` date(s) (incompatible with `--all`). |
| `--all` | Analyze all discovered GPX dates (overriding `trip.default_days`). |
| `--gpx-dir` | Override GPX directory. |
| `--fuel-log` | Override `fuel_log.yml` path (default: `trips/<slug>/fuel_log.yml`). |
| `--out` | Output Markdown energy report path (default: `output/_energy_log.md`). |
| `--csv-out` | Optional wide hourly energy CSV export path. |
| `--chart-out` | Output PNG energy chart path (default: `output/_energy_chart.png`). |
| `--chart` | Enable 3-panel energy PNG chart rendering (hourly burn vs. fuel intake, cumulative caloric balance, and stacked base/food/trash/water pack mass). |
| `--no-chart` | Disable 3-panel energy PNG chart rendering. |
| `--tef` | Include Thermic Effect of Food (`energy.tef_fraction`, ~10% of intake kcal) in TDEE. |
| `--no-tef` | Omit Thermic Effect of Food from TDEE. |
| `--archive-slice` | Write or refresh durable `trips/<slug>/energy/resolved_energy.yml` across all trip GPX dates (enabled automatically on unlocked full-trip runs; disabled by default when `trip.lock.yml` exists or when `--day` / `trip.default_days` filters a subset of days). |
| `--no-archive-slice` | Skip writing `trips/<slug>/energy/resolved_energy.yml`. |

#### `cairn energy scenario`

**Scope:** Trip-scoped
**Synopsis:** `cairn energy scenario [options]`

Evaluates one or more counterfactual expedition scenarios—either named `scenarios:` entries defined in `fuel_log.yml` (supporting `extends:` inheritance), `--all` named scenarios, or ad-hoc CLI parameter overlays—against the baseline expedition trajectory. Writes a side-by-side Markdown comparison table (`output/_energy_scenarios.md`) and multi-curve comparison chart (`output/_energy_scenarios_chart.png`) comparing total TDEE, peak/mean pack weight, net caloric deficit, and estimated body-mass delta.

| Flag | Description |
| :--- | :--- |
| `--day` | Filter scenario evaluation to specific day number(s) or `YYYY-MM-DD` date(s) (incompatible with `--all-days`). |
| `--all-days` | Evaluate scenarios across all discovered GPX dates (overriding `trip.default_days`). |
| `--name` | Named scenario key from `fuel_log.yml` `scenarios:` mapping (repeatable). |
| `--all` | Compare all named scenarios defined in `fuel_log.yml` against baseline. |
| `--pack-weight-lb` | Override dry base pack weight in lb for an ad-hoc CLI counterfactual. |
| `--pack-delta-lb` | Additive delta (positive or negative lb) applied to dry base pack weight. |
| `--body-weight-lb` | Counterfactual athlete body weight in lb. |
| `--terrain-factor` | Counterfactual Pandolf/LCDA terrain factor $\eta$ applied across trip days (e.g., `1.0` pavement, `1.2` packed dirt, `1.5` talus/sand). |
| `--intake-scale` | Multiplicative scale factor applied to all daily ration intakes (including off-pack meals, e.g., `1.15`). |
| `--water-carry-l` | Override initial carried water in liters. |
| `--label` | Custom display label for an ad-hoc CLI counterfactual overlay. |
| `--fuel-log` | Override `fuel_log.yml` path. |
| `--tef` | Include Thermic Effect of Food in scenario TDEE. |
| `--no-tef` | Omit Thermic Effect of Food from scenario TDEE. |
| `--out` | Output Markdown scenario comparison report path (default: `output/_energy_scenarios.md`). |
| `--chart-out` | Output PNG scenario comparison chart path (default: `output/_energy_scenarios_chart.png`). |
| `--chart` | Render scenario comparison PNG chart. |
| `--no-chart` | Skip rendering scenario comparison PNG chart. |

#### `cairn energy sweep`

**Scope:** Trip-scoped
**Synopsis:** `cairn energy sweep --param <key>=<start>:<stop>:<step> [options]`

Runs a sensitivity sweep across a numeric grid of a single expedition parameter—accepted as `key=start:stop:step` (inclusive range, such as `pack_delta_lb=-10:15:5` or `terrain_factor=1.0:1.6:0.1`) or a comma-separated list (`water_carry_l=1.0,2.0,3.0,4.0`)—recomputing the full hourly LCDA + pack-state simulation at every grid point. Writes `output/_energy_sweep_<param>.md` and `output/_energy_sweep_<param>.png` to quantify marginal kcal/lb or kcal/$\eta$ sensitivity across the route.

| Flag | Description |
| :--- | :--- |
| `--day` | Filter sweep evaluation to specific day number(s) or `YYYY-MM-DD` date(s) (incompatible with `--all`). |
| `--all` | Evaluate sweep across all discovered GPX dates (overriding `trip.default_days`). |
| `--param` | Required parameter sweep specification: `<name>=<start>:<stop>:<step>` or `<name>=<v1>,<v2>,...` where `<name>` is one of `base_weight_lb` (alias `pack_weight_lb`), `pack_delta_lb`, `body_weight_lb`, `terrain_factor`, `intake_scale`, `initial_water_l` (alias `water_carry_l`), or `food_container_lb`. |
| `--fuel-log` | Override `fuel_log.yml` path. |
| `--tef` | Include Thermic Effect of Food in swept TDEE totals. |
| `--no-tef` | Omit Thermic Effect of Food from swept TDEE totals. |
| `--out` | Output Markdown sweep report path (default: `output/_energy_sweep_<param>.md`). |
| `--chart-out` | Output PNG sweep chart path (default: `output/_energy_sweep_<param>.png`). |
| `--chart` | Render parameter sweep PNG chart. |
| `--no-chart` | Skip rendering parameter sweep PNG chart. |

---

### `cairn units`

**Scope:** Trip-scoped
**Synopsis:** `cairn units [options]`

Partitions each selected day's chronological media stream (after filtering `media.exclude_files`) into 6–24 item Story Units using dynamic programming (`core/trip_plan.py`) or deterministic `story_units.manual_splits` anchors, copies localized media into `output/<YYYY-MM-DD>/DayXX_YY/` (leaving master files in `sources.yml` untouched), renders numbered Pillow thumbnail contact sheets (`output/<YYYY-MM-DD>/_review/DayXX_YY_sheet.jpg`), and writes `output/<YYYY-MM-DD>/_review/manifest.md` enriched with per-unit trail mileage, elevation gain/loss, weather, biometrics, energy/pack load, and time/GPS-matched `field_notes.md` entries. Existing unit folders are skipped to protect manual folder edits unless `--force` is passed; passing `--summary-input` instead compiles `output/_bundles/trip_summary_input.md` across all selected trip days and exits.

| Flag | Description |
| :--- | :--- |
| `--day` | Specific day number(s) or `YYYY-MM-DD` date(s) to segment (repeatable; incompatible with `--all`). |
| `--all` | Segment all discovered trip days. |
| `--photos-dir` | Override photos directory or `sources.yml` path. |
| `--gpx-dir` | Override GPX directory. |
| `--out-dir` | Override base output directory (default: `trips/<slug>/output/`). |
| `--out` | Override output file path when `--summary-input` is set (default: `output/_bundles/trip_summary_input.md`). |
| `--sheets` | Render numbered unit contact sheet JPEGs under `output/<date>/_review/`. |
| `--no-sheets` | Skip rendering unit contact sheet JPEGs. |
| `--weather` | Include ambient & night microclimate weather metrics in `manifest.md` and `--summary-input`. |
| `--no-weather` | Omit weather metrics from `manifest.md` and `--summary-input`. |
| `--biometrics` | Include steps, stride, HR, sleep, and CGM metrics in `manifest.md` and `--summary-input`. |
| `--no-biometrics` | Omit biometrics metrics from `manifest.md` and `--summary-input`. |
| `--energy` | Include Looney LCDA kcal burn, intake, and pack-weight cues in `manifest.md` and `--summary-input`. |
| `--no-energy` | Omit energy & pack-weight metrics from `manifest.md` and `--summary-input`. |
| `--notes` | Include matched `field_notes.md` bullets in `manifest.md` and `--summary-input`. |
| `--no-notes` | Omit `field_notes.md` bullets. |
| `--private-notes` | Include `[private]`-tagged bullets from `field_notes.md` in `manifest.md` and `--summary-input`. |
| `--no-private-notes` | Omit `[private]`-tagged bullets from `field_notes.md` (default). |
| `--copy-review` | Copy existing `descriptions/DayXX_YY_descriptions.md` files into `output/<date>/_review/` for side-by-side review. |
| `--no-copy-review` | Do not copy existing unit description files into `_review/`. |
| `--summary-input` | Compile `output/_bundles/trip_summary_input.md` across selected trip days (for day/trip summary drafting) and exit without modifying unit folders. |
| `--force` | Rebuild and overwrite existing `output/<date>/DayXX_YY/` unit folders from `sources.yml` and DP/manual splits. |

---

### `cairn sync-splits`

**Scope:** Trip-scoped
**Synopsis:** `cairn sync-splits [options]`

Inspects existing `output/<YYYY-MM-DD>/DayXX_YY/` subdirectories after you manually move, split, merge, or delete photo/video copies on disk, recomputes per-unit timestamps, GPX mileage/elevation bounds, telemetry cues, and field-note assignments, and regenerates `output/<YYYY-MM-DD>/_review/manifest.md` and `DayXX_YY_sheet.jpg` contact sheets to match disk state—without touching master source folders or re-running DP segmentation. To make manual boundaries persist across future `cairn units --force` rebuilds, record each post-Unit-01 starting filename under `story_units.manual_splits` in `trip.yml`.

| Flag | Description |
| :--- | :--- |
| `--day` | Specific day number(s) or `YYYY-MM-DD` date(s) to re-sync (repeatable). |
| `--all` | Re-sync all date directories discovered in `output/`. |
| `--photos-dir` | Override photos directory or `sources.yml` path. |
| `--gpx-dir` | Override GPX directory (default: `trips/<slug>/gpx/`). |
| `--out-dir` | Override base output directory (default: `trips/<slug>/output/`). |
| `--sheets` | Regenerate unit contact sheet JPEGs to match updated folder contents. |
| `--no-sheets` | Skip regenerating unit contact sheet JPEGs. |
| `--weather` | Include weather metrics in regenerated `manifest.md`. |
| `--no-weather` | Omit weather metrics from regenerated `manifest.md`. |
| `--biometrics` | Include biometrics metrics in regenerated `manifest.md`. |
| `--no-biometrics` | Omit biometrics metrics from regenerated `manifest.md`. |
| `--energy` | Include energy & pack metrics in regenerated `manifest.md`. |
| `--no-energy` | Omit energy & pack metrics from regenerated `manifest.md`. |
| `--notes` | Include `field_notes.md` bullets in regenerated `manifest.md`. |
| `--no-notes` | Omit `field_notes.md` bullets. |
| `--private-notes` | Include `[private]` field notes in regenerated `manifest.md`. |
| `--no-private-notes` | Omit `[private]` field notes (default). |

---

### `cairn bundle`

**Scope:** Trip-scoped
**Synopsis:** `cairn bundle [options]`

Concatenates authored Markdown files from `trips/<slug>/descriptions/` into a single delimiter-wrapped review document for whole-trip proofreading, continuity auditing, or multi-pass editorial polishing. By default bundles all `DayXX_YY_descriptions.md` files into `output/_bundles/all_descriptions_bundle.md`; with `--summaries`, bundles `trip_summary.md` and all `DayXX_summary.md` files into `output/_bundles/all_summaries_bundle.md`.

| Flag | Description |
| :--- | :--- |
| `--descriptions-dir` | Override source descriptions directory (default: `trips/<slug>/descriptions/`). |
| `--out` | Output bundled Markdown file path. |
| `--summaries` | Bundle `trip_summary.md` and `DayXX_summary.md` narratives instead of Story Unit description files. |

---

### `cairn unbundle`

**Scope:** Trip-scoped
**Synopsis:** `cairn unbundle --source <bundle.md> [options]`

Parses a delimiter-wrapped Markdown bundle produced by `cairn bundle` (and edited by you or an editorial pass), validates unit/summary headers and frontmatter structure, and writes each unpacked file cleanly back into `trips/<slug>/descriptions/`. Supports `--dry-run` to preview every target filename and byte delta before touching `descriptions/`.

| Flag | Description |
| :--- | :--- |
| `--source` | Required input combined Markdown bundle file to unpack (e.g., `output/_bundles/all_descriptions_bundle.md` or `output/_bundles/all_summaries_bundle.md`). |
| `--descriptions-dir` | Target descriptions directory (default: `trips/<slug>/descriptions/`). |
| `--summaries` | Unbundle `trip_summary.md` and `DayXX_summary.md` files rather than unit descriptions. |
| `--dry-run` | Preview files that would be created or updated without writing to disk. |

---

### `cairn tag`

**Scope:** Trip-scoped
**Synopsis:** `cairn tag [options]`

Validates every `descriptions/DayXX_YY_descriptions.md` (and `DayXX_summary.md` when overview map tagging is enabled) against on-disk `output/<date>/DayXX_YY/` media files—checking `expected_count`, 1:1 filename parity, UTF-8 `iptc_max_bytes` (`2,000` bytes), and `instagram_max_chars` (`2,200` chars on `## Story`)—and batch-embeds captions, titles, and keywords into the `output/` media copies and map JPEGs via a single ExifTool `-json=` invocation per day. Master source photos in `sources.yml` are never modified, and any validation failure aborts before ExifTool runs so partial or truncated tags are never written.

| Flag | Description |
| :--- | :--- |
| `--day` | Filter tagging to day number(s) or `YYYY-MM-DD` date(s) (repeatable). |
| `--all` | Tag all discovered unit folders in `output/`. |
| `--unit` | Filter tagging to specific Story Unit IDs, such as `Day01_02` (repeatable). |
| `--descriptions-dir` | Override descriptions directory (default: `trips/<slug>/descriptions/`). |
| `--out-dir` | Override output directory containing `<date>/<unit>/` copies (default: `trips/<slug>/output/`). |
| `--exiftool` | Explicit path to `exiftool` executable (overrides `paths.exiftool_path` and `PATH`). |
| `--copy-review` | Copy active description Markdown files into `output/<date>/_review/`. |
| `--no-copy-review` | Do not copy description Markdown files into `output/<date>/_review/`. |
| `--tag-overview-maps` | Embed `DayXX_summary.md` narratives into `output/<date>/_maps/DayXX_overview_map.jpg` files. |
| `--no-tag-overview-maps` | Skip embedding `DayXX_summary.md` narratives into overview map JPEGs. |
| `--write-title` | Write `XMP-dc:Title` / `IPTC:ObjectName` / `EXIF:XPTitle` / `PNG:Title` / `QuickTime:Title` / `ItemList:Title` headers onto tagged files. |
| `--no-write-title` | Skip writing title headers onto tagged files. |
| `--write-tags` | Write `XMP-dc:Subject` / `IPTC:Keywords` / `EXIF:XPKeywords` / `QuickTime:Keywords` hashtag lists onto tagged files. |
| `--no-write-tags` | Skip writing keyword/subject tag lists onto tagged files. |
| `--verify` | Read back XMP fields via ExifTool after writing to verify UTF-8 round-trip fidelity. |
| `--no-verify` | Skip post-write ExifTool XMP readback verification. |
| `--strict` | Promote missing unit/day description files, frontmatter `date` mismatches, unknown frontmatter keys, and `> 64`-byte UTF-8 `IPTC:ObjectName` titles from `[WARN]` to hard `[ERROR]` failures (recommended before final tagging and NAS archival). |
| `--validate-only` | Validate description/summary lengths, single-line `## Media` syntax, frontmatter, and disk filename parity without invoking ExifTool. |
| `--dry-run` | Run full validation, build the ExifTool JSON payload, and report target counts without modifying files. |

---

### `cairn maps`

**Scope:** Trip-scoped
**Synopsis:** `cairn maps [options]`

Renders dark-slate publication topographic map cards under `output/<YYYY-MM-DD>/_maps/`—both full-day `DayXX_overview_map.jpg` cards (color-coded Story Unit track segments + elevation profile) and zoomed `DayXX_YY_map.jpg` cards featuring cached slippy-map basemap tiles, USGS 3DEP 10 m DEM vector contours with collision-free elevation labels, USGS GNIS summits/canyons/springs, screen-space clustered photo/video badges with leader lines, and 3-tier camera viewing-direction wedges (EXIF `GPSImgDirection` $\to$ natural-language caption bearings $\to$ clean pin). With `--sync-output` (enabled by default), automatically regroups unit pins to match manual edits/culls inside `output/<date>/DayXX_YY/`. Can also export styled GPX 1.1 files with onX Backcountry color/icon extensions (`--export-gpx` or `--gpx-only`).

| Flag | Description |
| :--- | :--- |
| `--day` | Specific day number(s) or `YYYY-MM-DD` date(s) to render (repeatable). |
| `--all` | Render maps for all discovered trip days. |
| `--unit` | Render only specific Story Unit IDs, such as `Day01_02` (repeatable). |
| `--out-dir` | Override base output directory (default: `trips/<slug>/output/`). |
| `--basemap` | Basemap preset override (`esri_topo_hybrid`, `usgs_imagery_topo`, `usgs_topo`, `esri_hybrid`, `opentopomap`/`opentopo`, `offline_grid`). |
| `--contour-mode` | USGS 3DEP DEM contour density mode override (`auto`, `index`, `full`, `off`). |
| `--overview` | Render `DayXX_overview_map.jpg` full-day route cards. |
| `--no-overview` | Skip rendering `DayXX_overview_map.jpg` cards. |
| `--elevation-profile` | Include the lower elevation profile strip on map cards. |
| `--no-elevation-profile` | Omit the lower elevation profile strip on map cards. |
| `--directions` | Enable 3-tier camera viewing-direction FOV wedges (EXIF `GPSImgDirection` + caption compass parser). |
| `--no-directions` | Disable caption-parsed camera viewing-direction wedges. |
| `--features` | Query and label USGS GNIS summits, canyons, springs, and `waypoints.csv` landmarks. |
| `--no-features` | Hide USGS GNIS and waypoint landmark labels. |
| `--sync-output` | Regroup unit pins against manually split or culled folders in `output/<date>/<unit>/` (default: enabled). |
| `--no-sync-output` | Ignore `output/<date>/<unit>/` folder edits and map raw `cairn units` DP boundaries directly. |
| `--export-gpx` | Export annotated onX Backcountry GPX 1.1 files alongside JPEG map cards. |
| `--no-export-gpx` | Disable exporting annotated onX Backcountry GPX 1.1 files. |
| `--gpx-only` | Export annotated GPX 1.1 files without rendering JPEG map cards. |
| `--archive-gpx` | Copy each day's resolved source GPX file into `output/<date>/_maps/`. |
| `--no-archive-gpx` | Do not copy each day's source GPX file into `output/<date>/_maps/`. |
| `--offline` | Disable live network tile, 3DEP DEM, and GNIS HTTP fetches (use local `.cache/tiles` + graticule grid fallback). |

---

### `cairn journal`

**Scope:** Trip-scoped
**Synopsis:** `cairn journal [options]`

Compiles a self-contained static HTML/CSS/ES6 expedition journal under `output/_journal/` (`index.html`, `styles.css`, `app.js`, first-party 2D Web Mercator engine `cairn_map.js` + `cairn_map.css`, embedded trip JSON payload, and flat `media/{thumbs,full,maps,video}/` assets) with zero external CDN dependencies so it runs identically over `file://` (local disk or NAS share) and `https://` static web hosts. Features chapter views (`Overview`, `Day 1 … Day N`, `All Days`), deep-link hashes, synchronized elevation profile scrubbing, SVG camera FOV wedges, live tag/text search, an opt-in `?social=1` posting helper, and privacy-by-default telemetry scoping (`--weather` on; `--biometrics`, `--energy`, `--notes`, and `--private-notes` opt-in). Gracefully degrades when summaries or unit descriptions are still being drafted.

| Flag | Description |
| :--- | :--- |
| `--day` | Include only specific day number(s) or `YYYY-MM-DD` date(s) (repeatable). |
| `--all` | Include all discovered trip days (default when `--day` is omitted). |
| `--out-dir` | Override destination journal directory (default: `output/_journal`). |
| `--media-mode` | Asset packaging mode: `web` (transcode still photos and map cards to resized, EXIF-stripped WebP thumbnails and lightbox images while generating WebP poster thumbnails and copying `.mp4`/`.mov`/`.m4v` clips verbatim into `media/video/` with existing QuickTime/XMP container metadata intact) or `link-local` (generate WebP thumbnails for grid scrolling while linking lightbox items via relative paths to `../<date>/<unit>/` originals for zero-duplication NAS browsing). |
| `--basemap` | Default interactive `CairnMap` tile layer key (`Esri.Hybrid`, `USGS.USTopo`, `USGS.USImagery`, `OpenTopoMap`, `Offline.Grid`). |
| `--base-url` | Canonical `https://...` site URL prefix injected into OpenGraph social preview metadata. |
| `--weather` | Include ambient weather & tent microclimate rollups in the journal bundle (default: enabled). |
| `--no-weather` | Omit ambient weather & microclimate rollups from the journal bundle. |
| `--biometrics` | Include personal biometrics (steps, stride, HR, sleep, CGM) in the web bundle (default: disabled for privacy). |
| `--no-biometrics` | Omit personal biometrics from the web bundle. |
| `--energy` | Include Looney LCDA metabolic energy & pack-mass telemetry in the web bundle (default: disabled for privacy). |
| `--no-energy` | Omit metabolic energy & pack-mass telemetry from the web bundle. |
| `--notes` | Include non-private `field_notes.md` observations in the web bundle (default: disabled for privacy). |
| `--no-notes` | Omit non-private field notes from the web bundle. |
| `--private-notes` | Include `[private]`-tagged field notes in the web bundle (default: disabled). |
| `--no-private-notes` | Omit `[private]`-tagged field notes from the web bundle. |
| `--gps-status-default` | Show `GPS Status` telemetry screenshots in media grids by default when the journal loads (default: enabled). |
| `--no-gps-status-default` | Hide `GPS Status` telemetry screenshots behind the interactive filter chip when the journal loads. |
| `--force` | Force re-encoding of all cached WebP thumbnails and lightbox images. |

---

### `cairn clean-cache`

**Scope:** Global (trip optional)
**Synopsis:** `cairn clean-cache [options]`

Inspects or purges local HTTP caches stored under `.cache/` (`maps.tile_cache_dir` and `photo_gpx.cache_dir`) across slippy-map basemap PNG tiles, USGS 3DEP 10 m DEM grids, USGS GNIS landmark JSON responses, and OpenRouteService v2 routed leg geometries. Runs against repository cache settings without auto-binding a sole trip workspace unless `--trip` is passed explicitly. Running with no category flags (or `--all`) targets all four cache buckets; pass `--dry-run` to report file counts and byte totals without deleting anything.

| Flag | Description |
| :--- | :--- |
| `--tiles` | Purge cached slippy-map basemap PNG tiles. |
| `--dem` | Purge cached USGS 3DEP 10 m DEM GeoTIFF/float grids. |
| `--gnis` | Purge cached USGS GNIS geographic feature JSON files. |
| `--ors` | Purge cached OpenRouteService v2 routed leg JSON files. |
| `--all` | Purge all four cache subdirectories (`tiles`, `dem`, `gnis`, `ors`). |
| `--dry-run` | Report cached file counts and byte totals per category without deleting files. |