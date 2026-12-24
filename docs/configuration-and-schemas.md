# Configuration Hierarchy, YAML Schemas & Package Inventory

## 1. Three-Tier Configuration Precedence

`cairn_log.config.loader.load_config` merges settings in strict deterministic order:

1. **Built-in Frozen Schema (`src/cairn_log/config/schema.py`):** Single-source dataclass defaults (`DEFAULT_CONFIG`), guaranteed by `tests/test_architecture.py` to match the checked-in root `config.yml`.
2. **Project Config (`config.yml`, git-tracked):** Repository-wide generic defaults (`UTC`, generic sensor IDs `a` and `b`, generic `garmin_watch` and `health_connect` priorities, zero personal hardware IDs or workstation paths).
3. **User / Workstation Config (`shared/user.yml`, gitignored):** Machine-specific paths (`paths.exiftool_path`, credential locations) and personal home timezone defaults.
4. **Portable Trip Lockfile (`trips/<slug>/trip.lock.yml`, when archived):** Host-path-free portable snapshot written by `cairn archive`. Overrides workstation `shared/user.yml` defaults (preserving archived `trip.timezone`, sensors, and basemaps across machines) while keeping host-local `paths` from `shared/user.yml`.
5. **Trip Config (`trips/<slug>/trip.yml`, gitignored):** Trip-specific timezone, basemap presets, manual story-unit split anchors, and privacy flags.
6. **CLI Flags:** Explicit command-line arguments (`--day`, `--basemap`, `--weather/--no-weather`, etc.).

Every pipeline run writes an epistemic build receipt to disposable `trips/<slug>/output/_resolved_config.yml`. Running `cairn archive` writes a portable, workstation-path-free `trips/<slug>/trip.lock.yml` alongside `weather/weather_samples.csv`, `biometrics/biometrics_*.csv`, and `energy/resolved_energy.yml`.

## 2. Top-Level `config.yml` Sections (All 16 Sections)

| Section | Dataclass | Responsibility |
| :--- | :--- | :--- |
| `trip` | `TripConfig` | Active `timezone` (`UTC` default), `fallback_utc_offset_hours`, `timezone_label`, and optional `default_days` filter |
| `paths` | `PathsConfig` | Workspace roots (`trips_dir`, `shared_dir`), trip subdirectories (`gpx_dir`, `photos_dir`, `descriptions_dir`, `field_notes`, `waypoints_csv`, `weather_dir`, `biometrics_dir`, `energy_dir`, `fuel_log`, `output_dir`), `shared_telemetry_db`, shared catalogs, and OAuth/API key paths |
| `media` | `MediaConfig` | Supported `image_exts`, `video_exts`, `gps_status_token`, and non-destructive `exclude_files` globs |
| `telemetry` | `TelemetryConfig` | `outlier_threshold_ft`, elevation boxcar `ele_smooth_window`, and `moving_speed_min_mph` |
| `gpx` | `GpxConfig` | `source_priority` (`garmin_watch`, `onx`, `custom`, `photo_routed`, `photo_breadcrumb`) and temporal dropout `splice_gaps` controls |
| `weather` | `WeatherConfig` | Dual/single thermo-hygrometer psychrometrics, quiet indoor `auto_calibrate`, solar spike threshold, tent interior/exterior classification, and condensation spread |
| `biometrics` | `BiometricsConfig` | `source_priority` (`garmin_watch`, `health_connect`, `fitbit`, `ifit`, `omron_connect`, `libreview_cgm`), vehicle screening thresholds, CGM glucose bands, and nested `libreview` settings |
| `energy` | `EnergyConfig` | Looney LCDA metabolic constants (`default_terrain_factor`, `min_grade_window_m`, `grade_clamp_pct`), `camp_active_kcal_per_step`, and `include_tef` / `tef_fraction` |
| `photo_gpx` | `PhotoGpxConfig` | `cairn synth` stop clustering (`stop_radius_ft`, `min_dwell_sec`), OpenRouteService snapping/detour thresholds, elevation enrichment tier, and Google Timeline fusion settings |
| `story_units` | `StoryUnitsConfig` | Dynamic-programming Story Unit item bounds (`4`–`10`), hard-break thresholds, gap reward weights, field-note inclusion, and `manual_splits` |
| `contact_sheets` | `ContactSheetConfig` | Pillow thumbnail grid columns, cell dimensions, header/label heights, and JPEG quality |
| `excel_upload` | `ExcelUploadConfig` | Local workbook `output_filename`, `include_waypoints_sheet`, and optional Google Drive `drive_sheet_title` / `drive_folder_id` |
| `maps` | `MapsConfig` | Topographic map card basemap preset, USGS 3DEP DEM contour density/styling, GNIS feature labels, pin clustering radius, FOV wedge colors, and `.cache/tiles` location |
| `annotated_gpx` | `AnnotatedGpxConfig` | onX Backcountry GPX 1.1 color/icon extension styling and `combine_trip_file` toggle |
| `journal` | `JournalConfig` | Static HTML/WebP journal `output_subdir` (`_journal`), `media_mode` (`web` vs. `link-local`), `default_basemap`, WebP dimensions/quality, and privacy-by-default telemetry opt-ins |
| `tagging` | `TaggingConfig` | ExifTool `iptc_max_bytes` (`2000`), `instagram_max_chars` (`2200`), title/tag write toggles, overview map tagging, and post-write XMP verification |

## 3. Gitignored Workspace & Shared YAML Schemas

Checked-in templates for every gitignored configuration file are maintained in `examples/`:

- **`shared/user.yml` (`examples/user.example.yml`):** Partial `config.yml` overlay for workstation tool paths and personal home timezone defaults.
- **`shared/athlete_profile.yml` (`examples/athlete_profile.example.yml`):** `body_weight_lb`, `height_in`, `age`, `sex` (`male`/`female`), and optional `rmr_kcal_day` and `vo2_max` used by Mifflin-St Jeor BMR, Looney LCDA active expenditure, and Keytel heart-rate energy.
- **`shared/food_catalog.yml` (`examples/food_catalog.example.yml`):** `items` mapping of ration keys (`kcal`, `gross_g`, `net_g`, `carbs_g`, `fat_g`, `protein_g`).
- **`shared/timezone_windows.yml` (`examples/timezone_windows.example.yml`):** `timezone_windows` list (`start`, `end`, `timezone`, optional `fallback_offset_hours` and `note`) translating naive-local sensor CSVs (such as LibreView CGM) to exact UTC epoch milliseconds.
- **`trips/<slug>/trip.yml` (`examples/trip.example.yml`):** Partial `config.yml` overlay scoped to a single expedition.
- **`trips/<slug>/sources.yml` (`examples/sources.example.yml`):** `date_range: [YYYY-MM-DD, YYYY-MM-DD]`, `directories` list of external folder paths and optional `recursive: true` toggle.
- **`trips/<slug>/fuel_log.yml` (`examples/fuel_log.example.yml`):** `pack` baseline (`base_weight_lb`, `food_container_lb`, `initial_water_l`), per-date `days` (`terrain_factor`, `intake`, `water`, `pack_events`), and counterfactual `scenarios`.
- **`trips/<slug>/energy/resolved_energy.yml`:** Self-contained archival snapshot written by `cairn energy` and `cairn archive` capturing resolved athlete mass, ration intake, and pack trajectory so archived trips never depend on `shared/athlete_profile.yml` or `shared/food_catalog.yml`.
- **`trips/<slug>/trip.lock.yml`:** Workstation-path-free configuration lockfile written by `cairn archive` (`portable=False` fields automatically stripped by `serialize_dataclass_to_dict(..., portable_only=True)`).

## 4. Complete Package & Frontend Asset Inventory

Every module and asset inside `src/cairn_log/` belongs to one of the seven architectural layers:

- `src/cairn_log/__init__.py`
- `src/cairn_log/adapters/__init__.py`
- `src/cairn_log/adapters/garmin_fit.py`
- `src/cairn_log/adapters/google_fit.py`
- `src/cairn_log/adapters/google_timeline.py`
- `src/cairn_log/adapters/govee.py`
- `src/cairn_log/adapters/libreview.py`
- `src/cairn_log/assets/journal/app.js`
- `src/cairn_log/assets/journal/cairn_map.css`
- `src/cairn_log/assets/journal/cairn_map.js`
- `src/cairn_log/assets/journal/index.html`
- `src/cairn_log/assets/journal/styles.css`
- `src/cairn_log/cli.py`
- `src/cairn_log/config/__init__.py`
- `src/cairn_log/config/loader.py`
- `src/cairn_log/config/schema.py`
- `src/cairn_log/core/__init__.py`
- `src/cairn_log/core/archive.py`
- `src/cairn_log/core/bearings.py`
- `src/cairn_log/core/biometrics.py`
- `src/cairn_log/core/descriptions.py`
- `src/cairn_log/core/energy.py`
- `src/cairn_log/core/energy_scenarios.py`
- `src/cairn_log/core/field_notes.py`
- `src/cairn_log/core/gpx_io.py`
- `src/cairn_log/core/ingest.py`
- `src/cairn_log/core/journal_model.py`
- `src/cairn_log/core/media_io.py`
- `src/cairn_log/core/pack_state.py`
- `src/cairn_log/core/photo_sources.py`
- `src/cairn_log/core/summaries.py`
- `src/cairn_log/core/telemetry_db.py`
- `src/cairn_log/core/telemetry_slices.py`
- `src/cairn_log/core/trip_plan.py`
- `src/cairn_log/core/tz_history.py`
- `src/cairn_log/core/weather.py`
- `src/cairn_log/domain/__init__.py`
- `src/cairn_log/domain/constants.py`
- `src/cairn_log/domain/geo.py`
- `src/cairn_log/domain/telemetry_models.py`
- `src/cairn_log/domain/time_windows.py`
- `src/cairn_log/domain/yaml_io.py`
- `src/cairn_log/pipeline/__init__.py`
- `src/cairn_log/pipeline/alignment.py`
- `src/cairn_log/pipeline/archive.py`
- `src/cairn_log/pipeline/biometrics_log.py`
- `src/cairn_log/pipeline/energy_log.py`
- `src/cairn_log/pipeline/gpx_excel.py`
- `src/cairn_log/pipeline/ingest.py`
- `src/cairn_log/pipeline/journal.py`
- `src/cairn_log/pipeline/maps.py`
- `src/cairn_log/pipeline/story_units.py`
- `src/cairn_log/pipeline/synthesize_gpx.py`
- `src/cairn_log/pipeline/tagger.py`
- `src/cairn_log/pipeline/weather_log.py`
- `src/cairn_log/pipeline/workspace.py`
- `src/cairn_log/renderers/__init__.py`
- `src/cairn_log/renderers/annotated_gpx.py`
- `src/cairn_log/renderers/charts.py`
- `src/cairn_log/renderers/contact_sheets.py`
- `src/cairn_log/renderers/excel_workbook.py`
- `src/cairn_log/renderers/journal_bundle.py`
- `src/cairn_log/renderers/map_cards.py`
- `src/cairn_log/renderers/map_clustering.py`
- `src/cairn_log/renderers/map_contours.py`
- `src/cairn_log/renderers/map_decorations.py`
- `src/cairn_log/renderers/markdown_reports.py`
- `src/cairn_log/services/__init__.py`
- `src/cairn_log/services/dem.py`
- `src/cairn_log/services/exiftool.py`
- `src/cairn_log/services/gnis.py`
- `src/cairn_log/services/google_drive.py`
- `src/cairn_log/services/ors_routing.py`
- `src/cairn_log/services/tiles.py`
