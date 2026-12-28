# Configuration Hierarchy, File Schemas & Package Inventory

## 1. Three-Tier Configuration Precedence & Portable Lockfiles

`cairn_log.config.loader.load_config` merges settings in strict deterministic order:

1. **Built-in Frozen Schema (`src/cairn_log/config/schema.py`):** Single-source dataclass defaults (`DEFAULT_CONFIG`), guaranteed by `tests/test_architecture.py` to match the checked-in root `config.yml` byte-for-byte in structure and values.
2. **Project Config (`config.yml`, git-tracked):** Repository-wide generic defaults (`UTC`, generic sensor IDs `a` and `b`, generic `garmin_watch` and `health_connect` priorities, zero personal hardware IDs or workstation paths).
3. **User / Workstation Config (`shared/user.yml`, gitignored):** Machine-specific paths (`paths.exiftool_path`, OAuth/API key locations) and personal home timezone defaults.
4. **Portable Trip Lockfile (`trips/<slug>/trip.lock.yml`, when archived):** Host-path-free portable snapshot written by `cairn archive`. Overrides workstation `shared/user.yml` defaults (preserving archived `trip.timezone`, sensors, and basemaps across machines) while keeping host-local `paths` (`portable=False` fields) from `shared/user.yml`.
5. **Trip Config (`trips/<slug>/trip.yml`, gitignored):** Trip-specific timezone, basemap presets, `media.exclude_files`, `story_units.manual_splits` anchors, and journal privacy flags.
6. **CLI Flags:** Explicit command-line arguments (`--day`, `--basemap`, `--weather/--no-weather`, etc.).

Canonical trip-scoped build stages writing artifacts under `trips/<slug>/output/` record an epistemic build receipt at disposable `trips/<slug>/output/_resolved_config.yml` (while read-only `cairn check` without `--out`, counterfactual `cairn energy scenario` / `sweep`, `cairn unbundle`, and `cairn archive` leave `output/_resolved_config.yml` untouched). Running `cairn archive` writes a portable, workstation-path-free `trips/<slug>/trip.lock.yml` alongside `weather/weather_samples.csv`, `biometrics/biometrics_*.csv`, and `energy/resolved_energy.yml`.

### Telemetry Data Resolution Precedence (Trip Slices vs. `shared/telemetry.sqlite`)

To guarantee that archived trips on a NAS rebuild identically years later even if `shared/telemetry.sqlite` or `shared/*.yml` have changed or are absent, read stages resolve telemetry in **trip-first order**:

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
| `journal` | `JournalConfig` | Static HTML/WebP journal `output_subdir` (`_journal`), `media_mode` (`web` vs. `link-local`), `default_basemap`, WebP thumbnail/lightbox dimensions & quality, `track_max_points_per_day`, and privacy-by-default telemetry opt-ins |
| `tagging` | `TaggingConfig` | ExifTool `iptc_max_bytes` (`2000`), `instagram_max_chars` (`2200`), title/tag write toggles, overview map summary tagging, and post-write XMP readback verification |

---

## 3. Gitignored Workspace & Shared YAML Schemas

Checked-in starter templates for every gitignored YAML file are maintained in `examples/` and validated on every test run:

- **`shared/user.yml` (`examples/user.example.yml`):** Partial `config.yml` overlay for workstation tool paths (`paths.exiftool_path`, `paths.ors_api_key_path`, `paths.credentials_path`, `paths.token_path`) and personal home timezone defaults.
- **`shared/athlete_profile.yml` (`examples/athlete_profile.example.yml`):** Reusable physiological baseline consumed by Mifflin-St Jeor BMR, Looney LCDA load-ratio scaling, and Keytel heart-rate cross-checks:
  ```yaml
  body_weight_lb: 175.0
  height_in: 70.0
  age: 38
  sex: male               # male | female
  rmr_kcal_day: null      # Optional measured RMR override (bypasses Mifflin-St Jeor)
  vo2_max: null           # Optional mL/kg/min for Keytel HR refinement
  ```
- **`shared/food_catalog.yml` (`examples/food_catalog.example.yml`):** Reusable ration dictionary keyed by slug (`kcal`, `gross_g` including wrapper, `net_g` edible mass so `gross_g - net_g` transfers automatically to carried pack trash upon consumption, plus `carbs_g`, `fat_g`, `protein_g`, and optional `sodium_mg`, `caffeine_mg`, and `water_mix_ml` reconstitution water deducted from carried pack water at consumption time).
- **`shared/timezone_windows.yml` (`examples/timezone_windows.example.yml`):** Chronological `timezone_windows` list (`start`, `end`, `timezone`, optional `fallback_offset_hours` and `note`) translating floating-local sensor exports (Govee CSVs, LibreView CGM CSVs) into exact UTC epoch milliseconds across travel flights and border crossings.
- **`trips/<slug>/trip.yml` (`examples/trip.example.yml`):** Partial `config.yml` overlay scoped to a single expedition (`trip.timezone`, `maps.basemap`, `media.exclude_files`, `story_units.manual_splits`, `journal.*`).
- **`trips/<slug>/sources.yml` (`examples/sources.example.yml`):** External master media pointer (`date_range: [YYYY-MM-DD, YYYY-MM-DD]` or `{start, end}` mapping, `directories: [...]` list of NAS/local paths, optional `recursive: true`, and optional `exclude_dirs: [...]` skipped folder names such as `Edited`, `RAW`, `Rejects`, `Trash`). Master folders are opened strictly read-only.
- **`trips/<slug>/fuel_log.yml` (`examples/fuel_log.example.yml`):** Expedition load-carriage, hydration, ration intake, and counterfactual `scenarios` log (see `docs/telemetry-and-energy.md` Section 4 for the complete event grammar).
- **`trips/<slug>/energy/resolved_energy.yml`:** Self-contained archival snapshot written by `cairn energy --archive-slice` and `cairn archive` capturing resolved athlete stats, expanded food-catalog ration items, and hourly pack trajectory so archived trips never depend on `shared/athlete_profile.yml` or `shared/food_catalog.yml`.
- **`trips/<slug>/trip.lock.yml`:** Workstation-path-free configuration lockfile written by `cairn archive` (`portable=False` fields automatically stripped by `serialize_dataclass_to_dict(..., portable_only=True)`).

---

## 4. Authoring Markdown & CSV Schemas

Beyond YAML configuration, `cairn-log` parses five human-authored Markdown and CSV file formats inside `trips/<slug>/`.

### 4.1 Story Unit Descriptions (`trips/<slug>/descriptions/DayXX_YY_descriptions.md`)

Consumed by `cairn tag`, `cairn maps`, `cairn journal`, `cairn bundle`/`unbundle`, and `cairn units --summary-input`. (The loader accepts `DayXX_YY_descriptions.md` canonically as well as singular `DayXX_YY_description.md` for backward compatibility.)

```markdown
---
unit: Day01_02
title: "Switchbacks Below Rim Junction"
expected_count: 5
tags:
  - "#backpacking"
  - "#canyoncountry"
  - "#topography"
---

## Story
Morning shade held along the upper limestone alcoves as the grade steepened below the junction. Switchbacks dropped quickly through layered sandstone onto the redwall bench.

## Media
1. `20260810_081422.jpg` — Looking northeast across the upper drainage from the rim switchbacks.
2. `20260810_082910.jpg` — Trail register and cairn at the side-canyon fork, facing south.
3. `20260810_084105.mp4` — Wind moving through pinyon and juniper along the exposed saddle.
4. `20260810_085512.jpg` — Stepping down blocky talus toward the creek crossing.
5. `20260810_090300_GPS Status.jpg` — Elevation and satellite fix check at the lower bench.
```

**Validation Rules (`cairn tag`):**
- `unit` must match the target folder ID (`DayXX_YY`), and `expected_count` must equal both the number of `## Media` items and the count of media files on disk inside `output/<YYYY-MM-DD>/DayXX_YY/`.
- Every filename in `## Media` must match an on-disk file case-insensitively (1:1 bijection—no missing files, no extra uncaptioned files).
- `## Story` must not exceed `tagging.instagram_max_chars` (`2,200` characters by default), while each `## Media` item caption and each `## Summary` on `DayXX_overview_map.jpg` must not exceed UTF-8 `tagging.iptc_max_bytes` (`2,000` bytes). When a valid `<= 2,200`-character `## Story` exceeds `iptc_max_bytes` on `output/<date>/_maps/DayXX_YY_map.jpg`, `cairn tag` embeds the full narrative into `XMP-dc:Description`, `EXIF:ImageDescription`, and `EXIF:XPComment` while omitting `IPTC:Caption-Abstract` so legacy IPTC truncation never occurs.
- Compass viewing phrases inside `## Media` captions (such as *"Looking northeast..."* or *"facing SSW (`205°`)"*) are parsed automatically by `core/bearings.py` when EXIF `GPSImgDirection` is absent (see `docs/storytelling-workflow.md` Section 4.1).

### 4.2 Day Summaries (`trips/<slug>/descriptions/DayXX_summary.md`)

Consumed by `cairn tag --tag-overview-maps` (embedded into `DayXX_overview_map.jpg`), `cairn journal` (rendered at the top of each Day chapter), and `cairn bundle --summaries`.

```markdown
---
day: Day01
date: "2026-08-10"
title: "Rim Trailhead to Upper Creek Camp"
tags:
  - "#backpacking"
  - "#day01"
---

## Summary
Twelve-mile descent from the high plateau into the upper creek drainage, trading dry pine forest for shaded canyon walls and cold spring water at camp.
```

### 4.3 Trip Summary (`trips/<slug>/descriptions/trip_summary.md`)

Consumed by `cairn journal` (rendered on the `Overview` landing chapter) and `cairn bundle --summaries`. Supports `trip`, `title`, `dates`, `days`, `distance_mi`, and `tags` frontmatter alongside `## Intro` and `## Outro` sections:

```markdown
---
title: "Alpine Loop Traverse"
dates: "2026-08-10 → 2026-08-14"
days: 5
distance_mi: "48.5"
tags:
  - "#backpacking"
  - "#alpineloop"
---

## Intro
Five-day high-route loop linking three major passes above timberline with deep glaciated valleys.

## Outro
All telemetry, maps, and WebP plates compiled reproducibly from raw field tracks and sensor logs.
```

### 4.4 Field Notes (`trips/<slug>/field_notes.md`)

Freeform expedition notebook grouped under `## Trip` / `## Trip Notes` (expedition-wide notes) and `## YYYY-MM-DD` date headings. Resolved by `core/field_notes.py` into Story Units inside `manifest.md`, `trip_summary_input.md`, and (when `--notes` is opted in) `cairn journal`:

```markdown
## Trip
- Carried dual thermo-hygrometers: Sensor A clipped under pack lid, Sensor B inside tent mesh pocket.

## 2026-08-10
- [08:15] Cool breeze at the trailhead; started with 2.5 L water.
- [10:40 | 37.8124, -107.6641] Reliable cold spring trickling 0.5 L/min from limestone seam.
- [13:20 | IMG_20260810_132015.jpg] Brief graupel shower passing over the east ridge.
- [20:10] [private] Personal medication / blister care note kept out of public outputs.
```

- **Unit Assignment Precedence:** Bullets anchored to a specific filename (`IMG_...jpg`) bind directly to that item's Story Unit; timestamped bullets (`[HH:MM]`) bind to the enclosing or nearest Story Unit on that date; un-timestamped date bullets appear at the day level.
- **Privacy Gating (`[private]` / `[secret]` / `[personal]`):** Any bullet tagged `[private]` (or `[secret]` / `[personal]`, leading in bracketed metadata or inline in the note body) is stripped by default across `cairn units`, `cairn sync-splits`, `cairn units --summary-input`, and `cairn journal` unless `--private-notes` is explicitly passed.

### 4.5 Named Landmarks (`trips/<slug>/waypoints.csv`)

Optional CSV plotted alongside USGS GNIS features on `cairn maps` cards, included as a `Waypoints` worksheet in `cairn excel`, and exported into annotated GPX files:

```csv
name,lat,lon,ele_ft,category,description
Upper Spring,37.81240,-107.66410,10420,water,Perennial seam spring 40 ft east of trail
Granite Saddle,37.82910,-107.65100,12380,pass,High point of Day 2 traverse
```

(`ele_ft` / `elevation_ft` is optional; `name` (or `title`/`label`) and `lat`/`lon` (or `latitude`/`longitude`) are required.)

---

## 5. External Binary & API Credential Setup

All external tools and cloud services are strictly optional and configured via host-local `portable=False` paths in `shared/user.yml` (never committed to Git):

1. **ExifTool (`cairn tag`):** Install `exiftool` (`brew install exiftool` on macOS, `apt install libimage-exiftool-perl` on Debian/Ubuntu, or `winget install OliverBetz.ExifTool` on Windows). If `exiftool` is not on your system `PATH`, set `paths.exiftool_path` in `shared/user.yml` or pass `--exiftool /path/to/exiftool`.
2. **Garmin FIT SDK (`cairn ingest` for `.fit` files):** Install `pip install garmin-fit-sdk` into your virtual environment. Imported lazily by `adapters/garmin_fit.py` so environments without Garmin files require zero extra dependencies.
3. **OpenRouteService v2 API Key (`cairn synth --mode routed`):** Create a free key at [openrouteservice.org](https://openrouteservice.org), store the single-line token in a gitignored file pointed to by `paths.ors_api_key_path` in `shared/user.yml` (or set the `ORS_API_KEY` / `OPENROUTESERVICE_API_KEY` environment variable or `--api-key`). Responses are cached locally under `.cache/ors` so repeat runs consume zero quota.
4. **Google Maps On-Device `Timeline.json` (`cairn ingest` & `cairn synth`):** Export on-device Location History directly from your phone (*Android:* Settings $\to$ Location $\to$ Location Services $\to$ Timeline $\to$ Export Timeline data; *iOS:* Google Maps $\to$ Settings $\to$ Personal content $\to$ Export Timeline data) and place `Timeline.json` in `shared/` or pass `--timeline`.
5. **Google Cloud Desktop OAuth2 (`cairn excel --upload`):** Only needed if converting local `.xlsx` workbooks into Google Sheets. Enable the **Google Drive API** on a Google Cloud project, download a **Desktop App** OAuth client JSON to the path configured in `paths.credentials_path` (in `shared/user.yml`), and run `cairn excel --upload` once to complete browser authorization and cache `token.json` at `paths.token_path`.

---

## 6. Complete Package & Frontend Asset Inventory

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
- `src/cairn_log/core/day_selectors.py`
- `src/cairn_log/core/descriptions.py`
- `src/cairn_log/core/energy.py`
- `src/cairn_log/core/energy_scenarios.py`
- `src/cairn_log/core/field_notes.py`
- `src/cairn_log/core/gpx_alignment.py`
- `src/cairn_log/core/gpx_io.py`
- `src/cairn_log/core/ingest.py`
- `src/cairn_log/core/journal_model.py`
- `src/cairn_log/core/media_io.py`
- `src/cairn_log/core/pack_state.py`
- `src/cairn_log/core/photo_sources.py`
- `src/cairn_log/core/route_synth.py`
- `src/cairn_log/core/summaries.py`
- `src/cairn_log/core/telemetry_db.py`
- `src/cairn_log/core/telemetry_schema.py`
- `src/cairn_log/core/telemetry_slices.py`
- `src/cairn_log/core/trip_plan.py`
- `src/cairn_log/core/tz_history.py`
- `src/cairn_log/core/weather.py`
- `src/cairn_log/domain/__init__.py`
- `src/cairn_log/domain/bio_resolution.py`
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
- `src/cairn_log/renderers/telemetry_exports.py`
- `src/cairn_log/services/__init__.py`
- `src/cairn_log/services/dem.py`
- `src/cairn_log/services/elevation.py`
- `src/cairn_log/services/exiftool.py`
- `src/cairn_log/services/gnis.py`
- `src/cairn_log/services/google_drive.py`
- `src/cairn_log/services/ors_routing.py`
- `src/cairn_log/services/tiles.py`