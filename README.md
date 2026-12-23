# cairn-log

A local Python pipeline that turns raw multi-day hiking and travel photos, videos, GPX tracks, and optional field telemetry (thermo-hygrometer weather, steps/HR/CGM biometrics, and USARIEM Looney LCDA metabolic/pack-weight logs) into organized, social-ready **story units** (≤ 24 items per subfolder), complete with a telemetry-rich Markdown manifest, optional contact sheets, an AI-friendly Excel / Google Sheets workbook, lossless EXIF/IPTC/XMP/QuickTime metadata tagging via ExifTool, and annotated 2D topographic/satellite-hybrid map cards plus onX Backcountry GPX exports.

`cairn-log` is **strictly non-destructive** and **self-contained per trip**: original master photos are never moved, renamed, or modified, and every trip lives in its own gitignored `trips/<slug>/` folder that you can move directly to a NAS drive for long-term archival—leaving zero trip artifacts behind in the repository.

---

## Two Interlocking Workflows

`cairn-log` intentionally splits trip processing into **two distinct workflows** that hand off cleanly at `trips/<slug>/descriptions/`:

```text
  [1. PYTHON PREP]                     [2. STORYTELLING & EDITING]              [3. PYTHON FINISH]
  Deterministic geospatial math        Human-written, AI-assisted, or           Validation, tagging & maps
                                       AI-generated (most of the time!)
  cairn init
    └─> cairn synth (optional)         Upload manifest.md + full-res            cairn unbundle --dry-run
    └─> cairn check                    photos (<= 10/msg) + trail notes           └─> cairn unbundle
    └─> cairn weather/biometrics/energy  └─> Draft DayXX_YY_descriptions.md ───>  └─> cairn tag --all --verify
    └─> cairn excel             ───>     └─> Manual edits & culling               └─> cairn maps --all --gpx
    └─> cairn units --all                └─> cairn bundle -> whole-trip           └─> Move trips/<slug>/ to NAS
                                             editorial & de-AI audit pass(es)
```

* **The Python workflow** handles everything computers do best: GPX parsing, elevation smoothing, EXIF/MP4 timestamp alignment, story-unit partitioning, Excel/Google Sheets export, strict filename validation, lossless ExifTool tagging, and annotated topo map rendering.
* **The Storytelling / LLM workflow** is where you turn raw frames and telemetry into readable unit stories (`## Story`) and per-photo captions (`## Media`). Whether you write descriptions entirely by hand, draft with an LLM and edit manually, or iterate through multi-day editorial audits, this is the creative core—and the most time-consuming part—of the project. See **[Storytelling & LLM Workflow](#storytelling--llm-workflow)** below for the full step-by-step process and copy-paste prompts.

---

## Quick Start

Requires **Python 3.10+**.

```bash
# 1. Clone and install dependencies
git clone <your-fork-url>
cd cairn-log
pip install -r requirements.txt

# (Optional) Install editable so you can type `cairn <cmd>` instead of `python cairn.py <cmd>`
pip install -e .

# 2. Verify CLI & list every workflow stage
python cairn.py --help

# (Optional on Windows) Enable DST-observing IANA timezones (e.g., America/Denver, America/Chicago)
pip install tzdata

# 3. Scaffold a self-contained trip workspace
python cairn.py init 2026-11-21-chiricahua-np --tz America/Phoenix --tz-label MST --photos "C:\Pictures\2026-11-21"

# 4. Run the pipeline (auto-selects when `trips/` has one trip; pass `--trip` when multiple exist)
python cairn.py synth --all --mode routed --clip-to-photos   # Optional: only when no recorded GPX exists
python cairn.py check                                        # Read-only EXIF vs. GPX alignment diagnostic
python cairn.py excel --local-only                           # Build output/gpx_tracks.xlsx (omit --local-only for Google Sheets)
python cairn.py units --all                                  # Export DayXX_YY/ story units + _review/manifest.md
python cairn.py sync-splits --with-excludes                  # Optional: lock manual splits & culled files into trip.yml
# ---> Author & audit DayXX_YY_descriptions.md in trips/<slug>/descriptions/ (see "Storytelling & LLM Workflow" below)
python cairn.py tag --all --verify                           # Validate descriptions & embed ExifTool metadata
python cairn.py maps --all --gpx                             # Render topo map cards & export optional onX GPX
python cairn.py status                                       # Inspect pipeline completion across all days
```

---

## Multi-Trip Workspace & NAS Archival

Every trip lives inside its own self-contained directory under `trips/<slug>/` (excluded by `.gitignore`):

```text
cairn-log/
├── cairn.py                         # Zero-install root CLI launcher (`python cairn.py <cmd>`)
├── pyproject.toml                   # Optional editable install (`pip install -e .` -> `cairn <cmd>`)
├── config.yml                       # Global trip-agnostic tool defaults (tracked in Git)
├── requirements.txt
├── src/cairn_log/                   # Clean layered package (adapters/, core/, terrain/, pipeline/, cli.py)
├── credentials/                     # Gitignored: Google OAuth JSON, token.json, ors_api_key.txt
├── shared/                          # Gitignored: telemetry.sqlite, Timeline.json, timezone_windows.yml, athlete_profile.yml & food_catalog.yml
├── .cache/                          # Gitignored: disposable map tiles, 3DEP DEMs & ORS route cache
└── trips/                           # Gitignored: self-contained trip workspaces
    └── 2026-11-21-chiricahua-np/
        ├── trip.yml                 # Only this trip's overrides (timezone, manual_splits, exclude_files, clip window)
        ├── sources.yml              # Read-only pointers to your external master photo folders
        ├── waypoints.csv            # Optional named route landmarks
        ├── field_notes.md           # Optional timestamped/GPS/frame-anchored trail notes log
        ├── weather/                 # Optional trip-local tall UTC CSV slice (`cairn weather --archive-slice`)
        ├── biometrics/              # Optional trip-local steps/samples/sleep/activities CSV slices (`cairn biometrics --archive-slice`)
        ├── fuel_log.yml             # Optional trip pack-weight, food, hydration & scenarios log (`cairn energy`)
        ├── gpx/                     # Recorded (.gpx) or synthesized (photo-*.gpx) tracks
        ├── descriptions/            # Master unit files + optional trip_summary.md & DayXX_summary.md
        └── output/                  # 100% disposable & regenerable outputs for this trip
            ├── _resolved_config.yml # Auto-saved exact effective config snapshot for future rebuilds
            ├── _resolved_energy.yml # Optional self-contained energy/catalog snapshot (`cairn energy --archive-snapshot`)
            ├── gpx_tracks.xlsx      # GPX tabs + optional Weather, Biometrics/CGM & Energy Summary/Hourly tabs
            ├── weather_log.md       # Optional standalone weather log (`cairn weather`)
            ├── weather_chart.png    # Optional Temp/RH microclimate chart (`cairn weather --chart`)
            ├── biometrics_log.md    # Optional movement, rest, stride & CGM log (`cairn biometrics`)
            ├── biometrics_chart.png # Optional hourly steps, HR & CGM chart (`cairn biometrics --chart`)
            ├── energy_log.md        # Optional Looney LCDA burn & pack-weight log (`cairn energy`)
            ├── energy_chart.png     # Optional 3-panel pack/balance/CGM chart (`cairn energy --chart`)
            ├── _scenarios/          # Optional non-destructive `--compare` / `--what-if` / `--sweep` outputs
            ├── trip_annotated.gpx
            ├── _bundles/            # Cross-day LLM review bundles (`cairn bundle` / `unbundle`)
            └── 2026-11-21/
                ├── _review/         # manifest.md & optional contact sheets
                ├── _maps/           # Overview + unit map cards & optional onX annotated GPX
                ├── Day01_01/        # Copied & ExifTool-tagged media for Story Unit 1
                └── ...
```

### Archiving & Re-Running Archived Trips Directly on a NAS

* **Zero-trace archival:** When a trip is finished, move `trips/<slug>/` straight to your NAS drive. Every input GPX, master description, Excel workbook, tagged media copy, map card, and `_resolved_config.yml` snapshot moves with it—with zero needless file duplication between inputs and `output/`—leaving nothing trip-specific inside `cairn-log/`.
* **Direct NAS path support:** `--trip` accepts **either** a trip slug inside `trips/` (`--trip 2026-11-21-chiricahua-np`) **or** any full filesystem/NAS path—so you can re-render maps or re-tag an archived trip without moving it back:
  ```bash
  python cairn.py --trip "Z:\Archives\2026-11-21-chiricahua-np" maps --all --offline
  ```
* **Auto-selection & single-trip fallback:** When `trips/` contains exactly one folder, `cairn` selects it automatically (no `--trip` needed). If `trips/` is empty or absent, `cairn` falls back seamlessly to the single-trip `data/` + `output/` paths in `config.yml`.
* **Automatic `_resolved_config.yml` snapshot:** Every writing command (`synth`, `excel`, `weather`, `biometrics`, `energy`, `units`, `tag`, `maps`) saves a secret-free snapshot of the exact effective configuration into `<trip>/output/_resolved_config.yml` so archived trips remain reproducible even if global styling or thresholds change later.

---

## Command Reference

`--trip <slug|path>` and `--config <path>` work both **before and after** any subcommand.

| Command | Purpose | Common Examples |
| :--- | :--- | :--- |
| **`init`** | Scaffold a new trip workspace under `trips/<slug>/` (`--photos`, `--clip-to-photos`, `--with-notes`, `--with-fuel-log`, `--sheet-title`, `--force`) | `python cairn.py init 2026-11-21-chiricahua-np --tz America/Phoenix --tz-label MST` |
| **`status`** | Show per-day pipeline progress, telemetry coverage & file inventory | `python cairn.py status` |
| **`synth`** | Synthesize daily GPX 1.1 tracks from geotagged photos + optional Google Timeline (`--mode`, `--profile`, `--elevation`, `--clip-to-photos`, `--time-window`) | `python cairn.py synth --all --mode routed --clip-to-photos 15 --title "chiricahua"` |
| **`check`** | Read-only EXIF vs. GPX timestamp, timezone & spatial alignment diagnostic | `python cairn.py check` |
| **`excel`** | Build multi-tab `output/gpx_tracks.xlsx` (GPX + auto `Weather_Summary`, `Biometrics_Summary` & `Energy_Summary`, opt-in `--weather-hourly` / `--biometrics-hourly` / `--energy-hourly`, `--no-weather`, `--no-biometrics`, `--no-energy`) & optional Google Sheet (`--sheet-title`, `--drive-folder`, `--upload-only`) | `python cairn.py excel --local-only --weather-hourly --biometrics-hourly --energy-hourly` |
| **`weather`** | Ingest Govee ZIP/CSV exports into `shared/telemetry.sqlite` (`--ingest`, `--source`, `--device`, `--force`) & analyze microclimate (`weather_log.md`, `--chart`, `--archive-slice`) | `python cairn.py weather --ingest` / `python cairn.py weather --chart --archive-slice` |
| **`biometrics`** | Ingest Google Fit `.zip`, LibreView CGM `.csv`, and Garmin `.fit` into `shared/telemetry.sqlite` (`--ingest`, `--source`, `--tz-window`, `--no-timeline-tz`, `--force`) & analyze movement, stride, vehicle flags & CGM (`--chart`, `--archive-slice`, `--export-gpx`, `--export-wide`) | `python cairn.py biometrics --ingest` / `python cairn.py biometrics --chart --archive-slice` |
| **`energy`** | Model Looney LCDA metabolic burn (+ 10% TEF), pack-weight decay, macros & CGM/Garmin alignment from `fuel_log.yml` (`--chart`, `--export-wide`, `--with-weather`, `--archive-snapshot`, `--no-tef`), plus counterfactuals (`--what-if`, `--compare`, `--scenario`, `--sweep`, `--drop-items`, `--keep-items`, `--drop-pack-events`, `--base-weight-lb`, `--food-container-lb`, `--body-weight-lb`, `--terrain-factor`, `--initial-water-l`, `--scale-intake`) | `python cairn.py energy --chart` / `python cairn.py energy --compare --chart` / `python cairn.py energy --sweep base_weight_lb=10,12,14.4,18 --chart` |
| **`units`** | Partition media into ≤ 24-item story units (`DayXX_YY/`), `manifest.md` & optional contact sheets (`--no-copy`, `--sheets`, `--no-sheets`, `--no-weather`, `--no-biometrics`, `--no-energy`, `--include-private-notes`) | `python cairn.py units --all --no-copy` / `python cairn.py units --day 1 --sheets` |
| **`sync-splits`** | Capture manual `output/<date>/DayXX_YY/` splits (`story_units.manual_splits`) and/or culled photos (`media.exclude_files`) into `trip.yml` | `python cairn.py sync-splits --with-excludes` / `python cairn.py sync-splits --excludes-only --dry-run` |
| **`bundle`** | Combine unit descriptions (`DayXX_all.md`), build compact summary input (`--for-summary`), or bundle summaries (`--summaries`) | `python cairn.py bundle` / `python cairn.py bundle --for-summary` |
| **`unbundle`** | Split edited `DayXX_all.md` or `trip_summaries.md` (`--summaries`) back into `descriptions/` | `python cairn.py unbundle --dry-run` / `python cairn.py unbundle --summaries` |
| **`tag`** | Validate descriptions & embed UTF-8 EXIF/IPTC/XMP/QuickTime tags (`--unit`, `--strict`, `--verify`, `--copy-review`, `--no-copy-review`, `--tag-overview-maps`, `--overview-maps-only`) | `python cairn.py tag --all --verify` / `python cairn.py tag --overview-maps-only --verify` |
| **`maps`** | Render topo map cards (`--basemap`, `--contours`, `--unit`, `--maps-only`, `--gpx-only`, `--no-sync-output`, `--offline`) & export annotated onX GPX (`--gpx`, `--combine-gpx`, `--archive-gpx`) | `python cairn.py maps --all --gpx --combine-gpx` / `python cairn.py maps --day 1 --offline` |
| **`journal`** | Build a self-contained static HTML, WebP & Leaflet 2D trip journal (`--all`, `--day`, `--out`, `--title`, `--base-url`, `--og-image`, `--media-mode web\|link-local`, `--transcode-video`, `--include-notes`, `--include-private-notes`, `--include-biometrics`, `--include-energy`, `--no-weather`, `--force`, `--open`, `--dry-run`) | `python cairn.py journal --all` / `python cairn.py journal --all --media-mode link-local --open` |
| **`clean-cache`** | Report or wipe disposable `.cache/` map tiles & OpenRouteService routes | `python cairn.py clean-cache` / `python cairn.py clean-cache --yes` |

---

## Package Architecture (`src/cairn_log/`)

`cairn-log` uses a strict one-way layered architecture with zero circular or sideways imports between pipeline stages:

```text
src/cairn_log/
├── cli.py                  # Unified `cairn` command parser & dispatcher
├── config.py               # Global config.yml + per-trip trip.yml layering, --trip resolver & _resolved_config.yml
├── adapters/               # Pure vendor parsers (decoupled from config, sqlite3 & pipeline/)
│   ├── govee.py            # Govee ZIP/CSV & tall UTC slice parser with DST fall-back fold tracking
│   ├── google_fit.py       # Google Fit Takeout ZIP parser (steps + optional historical HR & sleep)
│   ├── google_timeline.py  # Google Maps Timeline JSON parser (Android/iOS/Takeout) into UTC dataclasses
│   ├── libreview.py        # Abbott FreeStyle Libre / LibreView CGM CSV parser (2-track DP de-interleaving & TZ windows)
│   └── garmin_fit.py       # Garmin Fenix binary .FIT parser (lazy `garmin-fit-sdk`) & GPX 1.1 exporter
├── core/                   # Pure shared foundations (used by all stages)
│   ├── geo.py              # Haversine, unit conversions, Web Mercator math, framed bounds, durations
│   ├── yaml_io.py          # Single shared YAML loader/dumper (PyYAML + compact fallback)
│   ├── gpx_io.py           # Unified GPX parser, multi-source priority & gap splicing, smoothing, interpolation
│   ├── media_io.py         # Unified EXIF + MP4 mvhd metadata extraction & HEIC registration
│   ├── photo_sources.py    # Non-destructive sources.yml / local folder discovery & collision checks
│   ├── descriptions.py     # Decoupled DayXX_YY_descriptions.md parser, filter & bundle/unbundle
│   ├── field_notes.py      # Optional field_notes.md parser, privacy filter & GPX/unit matcher
│   ├── telemetry_db.py     # Unified SQLite DB (`shared/telemetry.sqlite`): schema v1 DDL, migrations, ingest_log
│   ├── weather.py          # Multi-device weather engine (trip slice -> SQLite -> shared CSV), calibration & classifier
│   ├── tz_history.py       # Travel timezone window resolver from shared/Timeline.json & shared/timezone_windows.yml
│   ├── biometrics.py       # Biometrics & CGM engine: priority resolution, pro-rating, GPX stride/rest/vehicle/CGM
│   ├── energy.py           # Looney LCDA metabolic model, pack-weight state machine, macros & CGM/HR/Garmin cross-checks
│   ├── energy_scenarios.py # Non-destructive `scenarios:` overlays (`extends:`), `--compare` & 1-D `--sweep` engine
│   ├── summaries.py        # DayXX_summary.md & trip_summary.md parser + compact --for-summary bundler
│   └── journal.py          # Static HTML trip journal data assembler, 3-tier bearings & JS payload serializer
├── assets/journal/         # Self-contained SPA shell, styles & local Leaflet 2D slippy map engine
├── terrain/                # Shared geospatial web services & disk caches
│   ├── tiles.py            # Basemap presets (Esri.TopoHybrid, USGS.Hybrid, USTopo, OpenTopoMap) & XYZ stitcher
│   ├── dem.py              # USGS 3DEP 10 m F32 DEM fetcher, bilinear sampler, vector contours & dynamic labels
│   └── gnis.py             # USGS GNIS vector geographic feature query & JSON caching
└── pipeline/               # Workflow stages (`python -m cairn_log.pipeline.<stage>`) + workspace & GPX helpers
    ├── workspace.py        # init, status, sync-splits, clean-cache subcommands
    ├── synthesize_gpx.py   # Photo + Timeline fusion -> GPX synthesizer (breadcrumb & api.heigit.org ORS v2)
    ├── alignment.py        # Multi-day EXIF vs. GPX alignment diagnostic
    ├── gpx_excel.py        # Flat Row-1-header Excel workbook (GPX + Weather + Biometrics/CGM + Energy tabs) & Sheets sync
    ├── weather_log.py      # `cairn weather` CLI, SQLite ingestion, two-panel Matplotlib chart & NAS slice archiver
    ├── biometrics_log.py   # `cairn biometrics` CLI, SQLite ingestion, hourly steps/HR/CGM chart, NAS slice & wide CSV
    ├── energy_log.py       # `cairn energy` CLI, 3-panel pack/balance/CGM chart, `--compare`/`--sweep` charts & wide CSV
    ├── story_units.py      # DP & manual story-unit partitioning, contact sheets & manifest.md
    ├── tagger.py           # Pre-flight filename validation & batched ExifTool metadata writer
    ├── annotated_gpx.py    # onX Backcountry annotated GPX & source GPX exporter (used by `cairn maps`)
    ├── maps.py             # 3-level camera bearings, screen-space pin clustering & Matplotlib map cards
    └── journal.py          # `cairn journal` incremental WebP transcoder, EXIF stripper & static bundle writer
```

---

## Optional External Tool & API Setups

### 1. ExifTool (Required for `cairn tag`)
1. Download the 64-bit Windows archive from [https://exiftool.org/](https://exiftool.org/).
2. Extract **both** `exiftool(-k).exe` and `exiftool_files/` into `C:\Tools\ExifTool\`, rename `exiftool(-k).exe` to **`exiftool.exe`**, and add `C:\Tools\ExifTool` to your Windows User `PATH` (or set `paths.exiftool_path` in `config.yml`).
3. Verify with `exiftool -ver`.

### 2. HeiGIT OpenRouteService Key (Optional — Only for `cairn synth --mode routed`)
`cairn synth` defaults to 100% offline **breadcrumb** mode with zero API keys. To snap legs onto OSM trails and roads via `api.heigit.org`:
1. Sign up free at [https://account.heigit.org/](https://account.heigit.org/) (2,000 routes/day, no credit card).
2. Save your Basic API key on a single line in `credentials/ors_api_key.txt` (gitignored), or set `OPENROUTESERVICE_API_KEY`.

### 3. Google Timeline JSON (Optional — For `cairn synth` & `cairn biometrics`)
On Android: **Settings → Location → Location services → Timeline → Export Timeline data**. Save `Timeline.json` once at `shared/Timeline.json` (gitignored) so:
* **`cairn synth`** automatically fuses breadcrumbs, visits, and activity profiles with your geotagged photos (pass `--timeline <path>` or `--no-timeline`, and use `--clip-to-photos [MIN]` or `--time-window HH:MM-HH:MM` to trim long travel days to your park visit).
* **`cairn biometrics --ingest`** automatically infers away-from-home travel timezone windows for floating-local LibreView CGM timestamps (filtering out routine home DST transitions and snapping boundaries to the CSV's clock flips).

### 4. Govee Thermo-Hygrometer Telemetry (Optional — `cairn weather`, `units`, `excel`, `bundle`)
Drop exported Govee `.zip` archives (`thermo_hygro_a.zip`, `thermo_hygro_b.zip`, or any additional `thermo_hygro_*.zip`) into `shared/` and run `python cairn.py weather --ingest` (alias `--merge-zips`; add `--import-csv` to migrate existing legacy `shared/thermo_hygro_*.csv` files once). All readings are converted to UTC epoch milliseconds and stored in the tall `weather_samples` table inside `shared/telemetry.sqlite` with SHA-256 `ingest_log` deduplication.
* When present, `cairn units` automatically calibrates sensor offsets against quiet indoor home hours, classifies inside-tent vs. outside placement via deep-sleep absolute humidity (`ΔAH`), flags solar pack-lid spikes and brief camp pulses, and injects a compact `## Weather & Microclimate` block directly into each day's `manifest.md`.
* `cairn excel` automatically adds a `Weather_Summary` tab (plus optional `--weather-hourly`), `cairn bundle --for-summary` includes a trip-wide weather table, and `cairn weather --chart --archive-slice` renders `output/weather_chart.png` and writes a self-contained tall UTC CSV slice (`trips/<slug>/weather/weather_samples.csv`) for NAS archival (legacy `trips/<slug>/weather/thermo_hygro_*.csv` slices remain 100% readable).
* When no weather database or CSV slice exists, all pipeline stages skip weather silently with zero warnings and never create an empty SQLite file.

### 5. Google Fit, LibreView CGM & Fenix Biometrics Telemetry (Optional — `cairn biometrics`, `units`, `excel`, `bundle`)
Drop a Google Takeout Fit `.zip`, an Abbott LibreView glucose `.csv`, or Garmin `.fit` files into `shared/` (or `shared/libreview/` / `shared/garmin/`) and run `python cairn.py biometrics --ingest` to populate the Fenix-9-shaped tables (`bio_steps`, `bio_samples`, `bio_sleep`) inside `shared/telemetry.sqlite` with SHA-256 `ingest_log` deduplication.
* Only Fenix-9-compatible streams are imported from Google Fit (`estimated_steps` without synthetic `distance_m`, plus optional historical heart rate and sleep segments). Overlapping devices are resolved at query time using `biometrics.source_priority` in `config.yml`.
* **FreeStyle Libre / LibreView CGM (`.csv`):** Exports passive 5-min/15-min readings (`Record Type 0`) as `glucose_mg_dl` (`quality=0`) and optional manual scans (`Record Type 1`) as `glucose_scan_mg_dl` (`quality=1`) into `bio_samples` (auto-converting `mmol/L` to `mg/dL`, skipping empty `Record Type 6` rows, collapsing cross-serial phone-upgrade duplicates into `libreview_cgm`, and untangling interleaved DST fall-back / westbound travel hours via exact 2-track dynamic programming). Because LibreView records floating local wall-clock time, `cairn biometrics --ingest` automatically infers away-from-home travel timezone windows from `shared/Timeline.json` (ignoring normal home DST transitions and snapping entry/exit bounds to the exact minute of the CSV's clock flip); for pre-Timeline trips or manual overrides, drop a gitignored `shared/timezone_windows.yml` in `shared/`, set `biometrics.libreview.timezone_windows` in `trip.yml`, or pass repeatable `--tz-window "YYYY-MM-DD HH:MM..YYYY-MM-DD HH:MM=IANA_TZ"` flags (use `--no-timeline-tz` to disable auto-inference).
* When present, `cairn biometrics --chart --archive-slice` writes `output/biometrics_log.md` (daily trail vs. camp steps, active/rest split, vehicle screening, grade-band effective stride, and CGM summary table), renders `output/biometrics_chart.png` (automatically adding HR and/or CGM panels when present), and archives human-readable UTC CSV slices into `trips/<slug>/biometrics/`.
* Pass `--export-wide out.csv --freq 1min --with-weather` to project an on-demand Fenix-native wide CSV (`glucose_mg_dl` included) aligned with `weather_samples`.
* **Garmin Fenix (`.FIT`):** Drop `.fit` files into `shared/garmin/` (or a Garmin export `.zip` in `shared/`) and install the optional pure-Python SDK (`pip install garmin-fit-sdk` or `pip install -e ".[garmin]"`). `cairn biometrics --ingest` populates all six biometrics tables (`bio_steps`, `bio_samples`, `bio_sleep`, `bio_activities`, `bio_activity_records`, `bio_daily`) with automatic sentinel sanitization, and `cairn biometrics --export-gpx` extracts multi-band GNSS + barometric elevation into `trips/<slug>/gpx/fenix-*.gpx`.
* **Multi-Source GPX Priority & Gap Splicing:** When multiple `.gpx` tracks exist for the same day (e.g., `fenix-*.gpx` alongside `onx-*.gpx` or `gpslogger-*.gpx`), `core/gpx_io.py` automatically resolves them using `gpx.source_priority` (`garmin_fenix` → `onx` → `gps_logger` → `timeline` → `routed`) and splices in fallback segments across primary dropouts > `gpx.gap_splice_min` minutes—surfacing provenance in `cairn check`, `cairn status`, `manifest.md`, and `gpx_tracks.xlsx`.
* `cairn units`, `cairn excel`, `cairn bundle --for-summary`, and `cairn status` automatically include biometrics when present and skip silently when absent (or with `--no-biometrics`).

### 6. Looney LCDA Energy, Pack-Weight & Scenario Modeling (Optional — `cairn energy`, `units`, `excel`, `bundle`)
Keep personal physiology and staple trail food macros in gitignored `shared/athlete_profile.yml` (`body_weight_lb`, `height_in`, `age`, `sex`, optional `rmr_kcal_day`) and `shared/food_catalog.yml` (`gross_g`, `net_g`, `kcal`, macros, `sodium_mg`, `caffeine_mg`, `water_mix_ml`), then log trip-specific carries, intake, and water refills in `trips/<slug>/fuel_log.yml` (scaffold a starter template with `python cairn.py init <slug> --with-fuel-log`).
* **Coupled Looney LCDA + Pack State Machine:** Integrates USARIEM Looney LCDA graded load carriage (capturing J-shaped eccentric downhill costs and rolling-window grade on dense tracks), 10% Thermic Effect of Food (TEF), step-corroborated vehicle screening, packaging-to-trash conversion (`gross_g - net_g`), and observed `remaining_l` water-level anchors. Cross-checks daily trail burn against Keytel HR and Garmin `.FIT` `bio_activities` calories when present, and pairs trail carb rates with LibreView CGM curves.
* **Counterfactual Scenarios & Sensitivity Sweeps:** Define reusable `scenarios:` (with `extends:` inheritance, `intake_rules`, and `drop_pack_events`) inside `fuel_log.yml` or pass ad-hoc CLI overrides (`--what-if --drop-items ... --base-weight-lb ...`), compare multiple loadouts side-by-side (`cairn energy --compare --chart`), or run 1-D sensitivity curves (`cairn energy --sweep base_weight_lb=10,12,14.4,18 --chart` or `terrain_factor=1.0:1.5:0.1`). All counterfactual outputs isolate cleanly under `output/_scenarios/`.
* **Self-Contained NAS Archival:** Pass `--archive-snapshot` to inline resolved athlete stats and referenced catalog items into `output/_resolved_energy.yml` so archived NAS trips re-run standalone even without `shared/`. When `fuel_log.yml` is absent, all downstream stages skip energy silently.

### 7. Google Cloud OAuth (Optional — Only for `cairn excel` Google Sheets Upload)
`cairn excel --local-only` requires zero credentials. To upload and convert `output/gpx_tracks.xlsx` into a live Google Sheet updated in place:
1. Enable the **Google Drive API** in [Google Cloud Console](https://console.cloud.google.com/).
2. Configure an External OAuth consent screen, create a **Desktop app** OAuth client ID, and save the JSON as `credentials/client_secret.json`.
3. The first upload opens a browser once to approve least-privilege `drive.file` access and caches `credentials/token.json`.

---

## Key Configuration Highlights (`config.yml` & `trip.yml`)

`config.yml` (tracked in Git) organizes global defaults into 18 typed sections, any of which can be overridden per trip in `trips/<slug>/trip.yml` (gitignored):

| Section | Purpose |
| :--- | :--- |
| **`trip`** | Default local display timezone, fallback offset, explicit `timezone_label`, and `default_days` |
| **`paths`** | `trips_dir`, `shared/` assets (`Timeline.json`, `timezone_windows.yml`, `athlete_profile.yml`, `food_catalog.yml`, `telemetry.sqlite`), `fuel_log.yml`, single-trip fallbacks, credentials, and ExifTool path |
| **`media`** | Supported image/video extensions and global/per-trip `exclude_files` patterns |
| **`gpx`** | Multi-source GPX `source_priority` (`garmin_fenix` → `onx` → `gps_logger` → `timeline` → `routed` → `breadcrumb`) and gap-splicing threshold |
| **`telemetry`** | Centered elevation smoothing window, hysteresis deadband, moving-speed threshold, and grade clamps |
| **`story_units`** | Dynamic-programming partitioning weights, 24-item cap, large-gap overrides, and `manual_splits` |
| **`contact_sheet`** | Grid columns, thumbnail dimensions, JPEG quality, and default toggle |
| **`maps`** | Basemap preset (`Esri.TopoHybrid`), USGS 3DEP vector contours, GNIS labels, pin clustering, and palette |
| **`annotated_gpx`** | onX Backcountry full-day/unit track & waypoint export options |
| **`photo_gpx`** | Photo/Timeline GPX synthesis mode (`breadcrumb` / `routed`), ORS routing guards, and Timeline clip padding |
| **`google_drive`** | Default Google Sheet title and Drive folder for `cairn excel` |
| **`tagging`** | Metadata length limits (`google_photos_warn_chars`, `iptc_max_bytes`, `instagram_story_max_chars`) and overview-map tagging |
| **`alignment`** | Spatial outlier and GPX gap warning thresholds for `cairn check` |
| **`telemetry_db`** | SQLite `journal_mode` (`WAL` or `DELETE` for cloud-synced/SMB folders) and CSV slice archival format |
| **`weather`** | Govee `export_timezone`, sensor labels, indoor auto-calibration, psychrometric tent classifier, and pipeline toggles |
| **`biometrics`** | Per-metric `source_priority`, Google Fit filters, LibreView CGM timezone precedence, trail/vehicle/stride analysis, and pipeline toggles |
| **`energy`** | Looney LCDA coefficients, TEF (10% default), sleep/camp/vehicle BMR multipliers, hydration drain rates, and pipeline toggles |
| **`journal`** | Static HTML journal `media_mode` (`web` / `link-local`), WebP thumbnail/lightbox sizes & quality, `default_basemap`, `base_url` / `og_image` OpenGraph link-preview settings, `GPS Status` chip default, and privacy-first telemetry toggles |

* **`trips/<slug>/trip.yml` (gitignored):** Put only per-trip overrides here—`trip.timezone`, `trip.timezone_label`, `media.exclude_files`, `story_units.manual_splits`, `photo_gpx.timeline_clip_to_photos_min`, or `google_drive.default_sheet_title`.
* **Excluding culled, burst, or private photos (`media.exclude_files`):** List exact filenames or glob patterns (flat list or grouped by date) in `trip.yml` to skip them across `check`, `synth`, `units`, `maps`, and `status` as though they were not in your raw folders (your original files are never touched). You can also auto-capture files you already deleted from `output/<date>/DayXX_YY/` via `python cairn.py sync-splits --excludes-only`:
  ```yaml
  media:
    exclude_files:
      "2026-11-22":
        - "20261122_161500.jpg"       # Culled shot from Day01_02
      "2026-11-23":
        - "20261123_114954(*).jpg"    # Skip burst duplicates via glob
  ```
* **`trips/<slug>/sources.yml` (gitignored):** Non-destructive pointers to your external master photo folders:
  ```yaml
  # Windows path tip: use unquoted paths, single quotes, or forward slashes (avoid "C:\Users\...")
  recursive: false
  exclude_dirs: [Edited, RAW, Rejects, Trash]
  directories:
    - C:\Users\you\Pictures\2026\2026-11-21
  ```

---

## Storytelling & LLM Workflow

Once `cairn units` exports a day's `DayXX_YY/` subfolders and `_review/manifest.md`, the workflow shifts from Python to authoring one `DayXX_YY_descriptions.md` file per story unit under `trips/<slug>/descriptions/<YYYY-MM-DD>/`.

These files can be **written purely by hand**, **edited by AI**, or **generated with an LLM from your photos and trail notes**. Because crafting accurate, voice-consistent stories and per-frame annotations across dozens of units is the most time-consuming part of any trip, the two-phase LLM workflow below is designed to keep visual accuracy high during initial drafting and then polish cross-day consistency and human voice in a separate audit pass.

### Persistent Field Notes (`field_notes.md`)

Instead of leaving raw recollections, pacing notes, or private thoughts buried inside ephemeral LLM chats, you can keep an optional **`trips/<slug>/field_notes.md`** file inside your trip folder (scaffold a starter template anytime with `python cairn.py init <slug> --with-notes`). When present, `cairn units` automatically ingests it into each day's `manifest.md` without affecting story-unit splits or the 24-item cap; when absent, it is silently ignored.

```markdown
# Trip Field Notes

## Trip
- Nutrition: 1 RecPak per lunch + trail dough; legs felt much fresher than last year.
- [private] Personal reminder archived on the NAS only (omitted from manifest.md).

## 2026-11-22
- Morning note: cool and clear at Hermit's Rest, light pack check before stepping off.
- [14:45] Loose cobbles on the upper switchbacks; trekking poles helped on the steep steps.
- [15:20 | 36.0598, -112.2219 | audio] Voice memo from GPS Logger: first good look down into Hermit Gorge.
- [20261122_144715.jpg] That darkened bare dirt patch looked almost cleared for a bivy site.
- [16:10 | private] Private observation about another hiker—kept in archive, omitted from manifest.md.
```

* **Optional `[...]` prefix tokens** (pipe-delimited, any order):
  * `HH:MM` / `HH:MM:SS` / `H:MM AM/PM` — interpreted in `trip.timezone`; `cairn units` interpolates exact trail mile and elevation from the day's GPX and attaches the note to the enclosing (or nearest) story unit.
  * `lat, lon` — optional explicit GPS coordinates (e.g., from GPS Logger or off-track stops).
  * `filename.jpg` / `.mp4` — pins the note directly to that frame and resolves its `#NN` row inside the unit's `### Field Notes` block.
  * `private` — stays permanently archived in `field_notes.md` while omitted from `manifest.md` by default (pass `--include-private-notes` on `cairn units` to include).
  * Source/category tags (`audio`, `retro`, etc.) — preserved as lightweight badges in `manifest.md`.
* **Two ways to use it:** Populate notes *before* drafting (so `manifest.md` delivers them to the LLM automatically in chronological order), **or** harvest recollections *after* a day's chat using the harvest prompt below so thoughts trimmed from public stories are still preserved with your trip archive.

---

### Phase 1: Unit-by-Unit Initial Drafting

1. **Ground the chat with trip context:** Start a fresh AI chat for each day (or attach these once inside a project/notebook workspace):
   * `trips/<slug>/output/<YYYY-MM-DD>/_review/manifest.md` (exact unit boundaries, timestamps, mileages, elevations, coordinates, and `#01`..`#NN` filenames).
   * Optional background sources: your converted Google Sheet from `cairn excel`, `waypoints.csv`, and any trip weather/microclimate or field notes.
2. **Upload full-resolution media, one unit at a time (≤ 10 files per message):**
   * Working directly from full-resolution photos and `.mp4` clips in `output/<YYYY-MM-DD>/DayXX_YY/` catches trail-sign text, flora/geology details, viewing directions, and video audio that contact-sheet thumbnails miss (which is why `contact_sheet.enabled` defaults to `false`).
   * Label each batch clearly (e.g., `Day01_01 — photos 1–10 of 15`) and drop any frame-specific trail notes, dialogue context, or questions right alongside the upload.
   * Have the LLM **briefly acknowledge each batch and wait** until you say `"done"` / `"last one"` before generating Markdown—those brief recaps also catch accidental wrong-folder uploads immediately.
3. **Handle large days, tricky frames, and mid-stream adjustments:**
   * **High-volume days (~250+ items):** Split the day across two chats (Part 1 and Part 2, attaching `manifest.md` to both and passing brief carryover notes into Part 2) to keep visual recall sharp.
   * **Selective model escalation:** Run a fast multimodal model by default and rely on the prompt's **Model Escalation Check** to flag only the occasional frame with ambiguous flora/fossils, faint sign text, or tricky landmark bearings where switching to a higher-tier reasoning model pays off.
   * **Mid-stream splits or culling:** If reviewing photos reveals a better unit split (e.g., separating a lunch stop) or shots you want to drop (bursts, blurry or private frames), adjust the folders or add filenames/globs to `media.exclude_files` and `story_units.manual_splits` in `trip.yml` (or run `python cairn.py sync-splits --with-excludes` followed by `python cairn.py units --day <N>`).
4. **Save, hand-edit, and spot-validate:**
   * Save each generated code block to `trips/<slug>/descriptions/<YYYY-MM-DD>/DayXX_YY_descriptions.md` and make any manual factual or voice edits while the day is fresh.
   * Run `python cairn.py tag --day <N> --dry-run` right away to catch filename typos, count mismatches, or length-limit issues before moving on to the next day.

#### Suggested Initial Drafting Prompt (Phase 1)

Copy, paste, and customize the bracketed placeholders below at the start of each day's chat:

````text
Day [X]: [YYYY-MM-DD] - [Start Location] to [End Location]
(Optional for split days: Units [A]–[B])

Here is `manifest.md` for Day [X], followed by the full-resolution photos and videos uploaded one story unit at a time.

### Workflow (Unit-by-Unit Full-Res)
1. I will upload `manifest.md` in this opening message alongside the first batch of full-resolution files for the
   starting story unit (or begin uploading the first unit in the next message), respecting the chat's per-message file
   limit (e.g., 10 files).
2. Wait until I confirm all files for the current story unit are uploaded ("done" / "last one") before generating that
   unit's output. While waiting, acknowledge receipt briefly.
3. Once a unit is complete, output its finished Markdown file (`Day[XX]_[YY]_descriptions.md`) ready to save into
   `trips/<slug>/descriptions/[YYYY-MM-DD]/`, then stand by for the next story unit's files.
4. **Model Escalation Check *(Optional)*:** Before or alongside the generated Markdown, flag any frame with ambiguous
   flora/fauna/geology/fossils, unclear landmark sightlines, faint text, or complex analysis where switching to a
   higher-tier model or deeper thinking mode would noticeably improve accuracy.

### Content & Classification Rules
- **Per-Unit Deliverables:** For each story unit, describe where on the route we are, what is visible across the
  frames, our mileage and elevation change from the start of the day, and draft a social-media-ready post (`## Story`)
  paired with that subfolder. On stationary units (camps, overlooks, lunch breaks), report location and elevation
  cleanly without logging trivial GPS elevation wobble or redundant cumulative climb/descent.
- **Field Context & Trail Conditions:** Weave in interesting geology, human/trail history, flora/fauna, and notable
  local features. Actively highlight notable route conditions whenever visible (narrow or exposed stretches above steep
  drop-offs, washed-out/scoured tread, loose rock, stream crossings, or snow/scree sections), using natural, varied
  phrasing rather than repeating stock boilerplate.
- **Optimal Placement & Anti-Repetition:** Anchor each recurring geological formation, historical thread, or weather
  mechanism once where the visual evidence is strongest; in later units, reference it briefly instead of re-explaining
  it or repeating age tags. Keep certainty/hedging (e.g., "likely") consistent between `## Story` and `## Media`.
- **POV & Names:** Write consistently in **first person** across both `## Story` and `## Media`—use **I / me / my** and
  **we / us / our** rather than third-person names for the photographer. Refer to companions as **[Partner/Companion
  Name(s) and pronouns]** (note who typically appears on camera or in `.mp4` clips, if helpful).
- **Minimal Gear & Clothing Details:** Do **not** explicitly name or describe personal clothing or gear (brands,
  colors, hats, jackets, packs, pads, or trekking poles) unless an item is central to the story beat or the primary
  focus of a camp/meal/water-filtering shot. Use simple phrasing like "my gear" or "her pack" when needed.
- **Clean Frame Focus, Telemetry & Video Audio:** Skip mentioning minor camera or framing blemishes (stray finger
  edges, accidental limbs at frame edge, lens flare) and skip unnecessary video durations. For GPS/telemetry
  screenshots (`*_GPS Status.jpg`), concisely note trail mile, GPX/MSL elevation, coordinates, satellite lock/accuracy,
  heading, barometric pressure, and step count—skip phone battery %, battery temp, and `lux`. For `.mp4` clips, inspect
  both visual action and audible commentary/ambient sound, and vary dialogue verbs across clips.
- **Viewing Direction & Landmarks:** For **primarily landscape shots**, specify the cardinal/intercardinal viewing
  direction using explicit viewing verbs (e.g., "looking NNW", "facing east-southeast", "panning from WNW to NNE",
  derived from GPX coordinates, trail bearing, and sun angle—which also powers `cairn maps` Tier 2 view wedges) and call
  out named landmarks (peaks, buttes, passes, ridges, drainages, formations). For **non-landscape shots** (portraits,
  wildlife/flora/rock macros, signs, camp scenes, artifact close-ups), focus on the subject—only include viewing
  direction or background landmarks if something noteworthy in the background wasn't already covered in another frame
  of that unit.
- **Flora, Spelling & Units:** Use standard American English (`gray`, `600 mL`) and consistent landform/formation
  capitalization. Include italicized scientific names (*Genus species*) for visually dominant taxa in `## Story`
  (avoiding dense multi-species checklists) and on the **first `## Media` appearance** per unit only; use common names
  for subsequent frames in the same unit.
- **Weather & Field Logs *(Optional — delete if unused)*:** Cross-reference `[Trip Weather / Microclimate Log]` in my
  notebook sources. Put overnight lows, humidity, radiative cooling, and shelter/sensor setup in the **evening/night
  unit**, and put **morning wakeup observations** (tent condensation, damp quilts, frost, wind) in the **next morning's
  first unit** (`DayXX_01`) without repeating the full prior-night sensor readout verbatim. Mention daytime
  weather/solar extremes once where relevant.

### Voice & Anti-AI Style Guardrails
- **Grounded Field-Log Tone:** Write like an observant, field-tested hiker—concrete, clear, and natural. Preserve my
  personal commentary, dry humor, and trail dialogue verbatim.
- **Vary Openings, Transitions & Closings:** Do **not** default to `[Present Participle] + [Location] + (telemetry),
  we...` or mechanical telemetry-in-sentence-1 templates across units. Avoid EXIF-timestamp phrasing ("Twelve seconds
  later...") in `## Story` and repetitive "seconds later" counters across `## Media`. Do **not** tack neat
  forward-looking wrap-up sentences ("onward to the next camp...") or trailing `, framing / highlighting / showing...`
  clauses onto the end of `## Story`. End on a concrete image, moment, or quote when natural.
- **Avoid LLM Clichés & Crutches:** Keep em-dashes light (prefer periods, commas, or parentheses over em-dash chains).
  Avoid stock filler, essay framing ("turned into a lesson in..."), and overused pet words (*tapestry, cathedral,
  breathtaking, awe-inspiring, stark, nestled, bathed, etched, igniting, blazing, dramatic, textbook, showstopper,
  caught my eye, deadpanning*, and repetitive *prow / ramparts / bastion / tucked / perched / crisp / ribbon / sunlit /
  straight* clusters).

### Output Format (`cairn tag` Schema)
Output each finished story unit as a single Markdown code block (`Day[XX]_[YY]_descriptions.md`) matching this exact
structure:
- **YAML Frontmatter:** `unit`, `date` (true local date from `manifest.md`), `title` (**strictly ≤ 64 characters** so
  legacy `IPTC:ObjectName` never truncates), `location`, `trail_mile`, `elevation_ft` (always using Unicode `→`,
  including stationary units like `2,808 → 2,808 ft`), `time` (with the local timezone label from `manifest.md`),
  `expected_count` (exact combined photo + video count), and `tags` (include the unit ID `DayXX_YY` plus key landmarks,
  geology/flora, and trip themes).
- **`## Story`:** First-person narrative (**≤ 2,200 characters** for Instagram compatibility). Do **not** wrap
  telemetry numbers or trail-sign text in inline backticks (use plain text and quotation marks), and never use raw
  LaTeX (use plain Unicode such as `CaSO₄·2H₂O`).
- **`## Media`:** First-person numbered list formatted as ``- **#01** (`filename`): ...``, kept on a **single line
  per entry**, comfortably **under 1,000 characters** each (Google Photos UI comfort zone and well under IPTC's
  2,000-byte cap), and matched 1-to-1 by exact filename (including telemetry screenshots, `.mp4` videos, and burst
  filenames like `(0)`). Do not use inline backticks inside caption text (outside the filename itself).

### Day [X] Trail Notes & Commentary
- [Paste any morning wakeup/condensation notes from the previous night, pacing/nutrition/hydration/gear notes, wildlife
  or ranger/hiker encounters, split-day Part 1 carryover notes, or special context for specific frames here.]
````

---

#### Suggested Post-Chat Field Notes Harvest Prompt *(Optional — End of Each Day's Chat)*

After finishing a day's `DayXX_YY_descriptions.md` files, paste this quick follow-up before closing the chat so every recollection you shared (including details cut for length or privacy) is preserved in `trips/<slug>/field_notes.md`:

````text
Before we close Day [X], compile a clean `## [YYYY-MM-DD]` section ready to append to my trip's `field_notes.md`
capturing **every** trail note, recollection, personal aside, gear/nutrition/pacing comment, wildlife or hiker
encounter, and frame-specific observation I shared during this chat—including thoughts that did not make it into the
final `## Story` or `## Media` text.

Format each bullet using `cairn-log`'s `field_notes.md` syntax:
- Put general day-level recollections as plain bullets (`- ...`).
- Prefix frame-specific notes with ``[`filename.jpg` | retro]`` and timestamped route observations with
  `[HH:MM | retro]` using timestamps from `manifest.md`.
- Mark any sensitive or personal-only remarks with `private` (e.g., `[16:10 | private | retro]`).
- Keep my voice and facts accurate without inventing new details. Output as a single Markdown code block.
````

---

### Phase 2: Cross-Day Bundling & Multi-Pass Editorial Audit

On multi-day trips, your prompt naturally sharpens as you work—earlier days may drift from your finalized rules, explain the same geological formation twice, or accumulate subtle AI-writing patterns that look fine in isolation but stand out when 20–80 units sit side by side.

1. **Bundle all days into one file per day:**
   ```bash
   python cairn.py bundle
   ```
   Writes `trips/<slug>/output/_bundles/Day01_all.md` … `DayNN_all.md`, wrapping each unit in `<!-- BEGIN FILE: ... -->` / `<!-- END FILE: ... -->` markers so an entire trip uploads cleanly into one fresh chat.
2. **Pass 1 — Whole-Trip Audit Report (Audit First, Do NOT Rewrite Yet):**
   Upload all `Day*_all.md` bundles into a fresh chat with the **Whole-Trip Editorial Audit Prompt** below. Reviewing the structured report first lets you approve, reject, or tweak proposed changes before any text is rewritten.
3. **Pass 2 — Day-by-Day Rewrites:**
   Apply approved fixes **one day at a time** (or in two halves for 14–15 unit days) so the LLM never truncates output, preserves your manual edits and humor, and keeps every `<!-- BEGIN FILE: ... -->` / `<!-- END FILE: ... -->` marker intact.
4. **Pass 3+ (Optional) — Recursive Deep De-AI Pass (`## Story`-Only):**
   Once Pass 2 clears surface clichés (*tapestry, cathedral, nestled, bathed*), upload the updated `Day*_all.md` bundles for a second, deeper check targeting **structural AI tells** (`[Participle] + (telemetry)` openers, em-dash chains, quiet replacement crutches like *prow / ramparts / bastion / tucked / perched / crisp / sunlit / ribbon / caught my eye*, trailing `, framing / highlighting / showing` clauses, and neat-bow forward-looking closers). Focusing this pass on **`## Story` only** (leaving utilitarian `## Media` EXIF catalog lines mostly untouched) delivers ~90% of the human-voice payoff for ~20% of the effort. Repeat until the voice reads naturally end-to-end.
5. **Unbundle back to master descriptions & run strict validation:**
   * `cairn unbundle` overwrites files in `trips/<slug>/descriptions/` in place—make a quick backup copy of `descriptions/` first if you want a rollback snapshot.
   * If you saved versioned bundles during recursive passes (e.g., `Day01_all_2.md`, `Day01_all_3.md`), note that passing a folder to `cairn unbundle` only matches `Day*_all.md`—either rename your finals to `DayXX_all.md` or pass each versioned file explicitly.
   ```bash
   # Preview target paths & character counts before overwriting
   python cairn.py unbundle --dry-run

   # Write updated DayXX_YY_descriptions.md files back into descriptions/
   python cairn.py unbundle

   # Verify 1-to-1 filenames, counts, and strict IPTC/Instagram limits
   python cairn.py tag --all --dry-run --strict

   # Embed final metadata and render maps
   python cairn.py tag --all --verify
   python cairn.py maps --all --gpx
   ```

#### Suggested Whole-Trip Editorial Audit Prompt (Phase 2 — Pass 1 & Pass 2)

Upload all `Day01_all.md`–`DayNN_all.md` bundles into a fresh chat and paste:

````text
Attached are all [N] days of my [Trip Name] descriptions (`Day01_all.md` through `Day[NN]_all.md`), bundled from my
individual `DayXX_YY_descriptions.md` files. Because my drafting prompt evolved across the trip, I want to run a
whole-trip editorial consistency pass before locking these in for `cairn tag`.

### Workflow (Audit First — Do NOT Rewrite Files Yet)
1. **Pass 1 (This Response):** Read all [N] files and produce a structured, unit-by-unit **Editorial Audit Report**
   covering the four checks below. Do not output rewritten files yet.
2. **Pass 2 (After I Review):** Once I approve or adjust your findings, we will apply edits cleanly one day (or
   flagged subset of units) at a time, preserving the exact `<!-- BEGIN FILE: ... -->` / `<!-- END FILE: ... -->`
   markers and `cairn tag` schema.

### What to Audit Across All [N] Days

#### 1. Consistency Against Final Prompt Rules
Flag any unit (in `## Story` or `## Media`) that drifts from my finalized drafting standards:
- **First-person POV:** Must use **I / me / my** and **we / us / our** (never third-person `[My Name]`). Refer to
  companions consistently as **[Partner/Companion Name(s) and pronouns]**.
- **Minimal gear & clothing details:** Flag unprompted mentions of brands, colors, hats, jackets, packs, pads, or
  trekking poles unless central to the shot (e.g., camp shelter/condensation or meal break).
- **Clean frame focus:** Flag mentions of minor framing/camera blemishes (e.g., stray finger edge), unnecessary video
  clip durations, or extraneous phone telemetry (`lux`, battery %, battery temp on `*_GPS Status.jpg`).
- **Landscape vs. non-landscape rules:** Landscape shots should note viewing direction (using explicit viewing verbs
  for `cairn maps` view wedges) and named landmarks; non-landscape shots (portraits, macros, camp scenes) should focus
  on the subject without forced background recaps.
- **Weather & field-log placement *(Optional)*:** Overnight lows, humidity, radiative cooling, and shelter setup belong
  in the evening/night unit; morning wakeup observations belong in the next morning's `DayXX_01`. Flag duplicated
  daytime temperature/weather mentions across adjacent units.
- **Flora, geology & spelling consistency:** Flag inconsistent American English spelling, landform capitalization,
  units, or italicized scientific names (*Genus species* in `## Story` and first `## Media` appearance per unit only).

#### 2. Optimal Placement & Cross-Day Repetition
- **Best unit fit & recycled explanations:** Flag where a recurring geological formation, historical thread, or weather
  mechanism is explained in the wrong unit or re-explained from scratch instead of anchored once where visual evidence
  is strongest and referenced briefly thereafter.
- **Repeated phrasing & structure:** Flag recurring opening hooks, closing sign-offs, or recycled metaphors across
  `## Story` entries (and monotonous lead-ins across `## Media` lines).

#### 3. AI-Writing Tells & Voice Drift
Flag passages that read like generic LLM prose rather than a grounded, field-tested hiker's log:
- **Stock AI clichés & dramatic filler:** e.g., *testament to, tapestry, symphony, cathedral, stark contrast, golden
  hour glow, bathed in, carved by time, silent sentinel, dramatic interplay, rugged beauty, breathtaking, awe-inspiring,
  nestled, etched, igniting, blazing, textbook, showstopper, deadpanning*.
- **Structural tells:** Overuse of em-dashes (`—`), formulaic "Not just X, but Y" antitheses, rhythmic rule-of-three
  adjective stacks, trailing `, framing / highlighting / showing` clauses, and neat philosophical or forward-looking
  wrap-up sentences tacked onto the end of `## Story`.
- **Voice preservation:** Keep all concrete trail telemetry, GPX/weather numbers, specific geology/history facts, and
  my personal commentary, manual edits, and dry humor intact—only flag artificial polish.

#### 4. Schema Guardrails (Quick Sanity Check)
Flag any violations of `cairn tag` constraints:
- `title` > 64 characters
- `## Story` > 2,200 characters
- Any `## Media` entry wrapping onto multiple lines or approaching 1,000 characters
- Missing `→` in `elevation_ft`, inline backticks outside filenames, raw LaTeX, or missing `DayXX_YY` in `tags`

### Output Format for Pass 1
1. **Trip-Wide Patterns:** Top 5–10 recurring issues (repeated phrases, AI tells, or over-explained topics) with counts
   and the units where they appear.
2. **Day-by-Day Action Table:** A compact table (`Unit | Category | Exact Issue / Quoted Snippet | Proposed Fix`)
   listing only units that genuinely need edits—skip clean units.
3. **Recommended Edit Order:** Suggest which days need the heaviest pass vs. light touch-ups so we can knock out
   Pass 2 efficiently.
````

#### Suggested Recursive Deep De-AI Follow-Up Prompt (Phase 2 — Pass 3+, `## Story`-Only)

After Pass 2 finishes, upload the updated `Day*_all.md` bundles into a fresh chat (or continue in the same thread) to catch second-layer structural patterns:

````text
Here are all [N] updated day bundles after Pass 2. First, verify integrity across every file (balanced
`<!-- BEGIN FILE -->` / `<!-- END FILE -->` markers, matching `expected_count` totals, zero schema violations, and all
manual edits intact).

Then run a deeper **second-layer AI-tell audit** across all `## Story` blocks (leaving `## Media` cataloging lines
untouched unless you spot a clear error), specifically flagging:
1. Repetitive `[Present Participle] + [Location] + (telemetry), we...` openings across units.
2. Em-dash sandwiches (`Clause A—aside—Clause B`) that can become periods, commas, or parentheses.
3. Quiet replacement crutches (*prow, ramparts, bastion, tucked, perched, crisp, sweeping, sheer, sunlit, ribbon,
   caught my eye*).
4. Trailing participle clauses (`, framing / highlighting / showing / confirming / rewarding...`).
5. Neat-bow forward-looking closers ("onward to the next camp...") where ending on a concrete image or quote is
   stronger.

Report what still stands out first; once I approve, apply a focused `## Story`-only polish pass in clean multi-day
batches.
````

---

### Phase 3: Day-Level Summaries & Trip Intro / Outro *(Optional)*

Once Phase 2's whole-trip audit is locked in, you can optionally add the upper two zoom levels of your archive—**`DayXX_summary.md`** chapter arcs (pairing 1-to-1 with `DayXX_overview_map.jpg`) and **`trip_summary.md`** (`## Intro` + `## Outro`)—stored cleanly alongside your unit files under `trips/<slug>/descriptions/`:

```text
descriptions/
├── trip_summary.md                   # Trip-wide ## Intro & ## Outro
└── 2026-11-22/
    ├── Day01_summary.md              # Day 1 chapter arc (optional EXIF/IPTC caption for Day01_overview_map.jpg)
    ├── Day01_01_descriptions.md
    └── ...
```

1. **Generate a compact summary input packet:**
   ```bash
   python cairn.py bundle --for-summary
   ```
   Writes `trips/<slug>/output/_bundles/trip_summary_input.md`—combining exact GPX telemetry tables, your audited `## Story` unit narratives (stripping `## Media` per-photo lines to cut token size by ~75%), and non-private `field_notes.md` entries (add `--include-private-notes` to include `[private]` notes).
2. **Draft all day chapters + trip intro/outro in one fresh chat:**
   Upload `trip_summary_input.md` with the prompt below and save the returned downloadable file to `trips/<slug>/output/_bundles/trip_summaries.md`.
3. **Unpack into `descriptions/` & check status:**
   ```bash
   python cairn.py unbundle --summaries --dry-run
   python cairn.py unbundle --summaries
   python cairn.py status
   ```
   *(To audit or edit existing summaries later, run `python cairn.py bundle --summaries` to repackage them into `output/_bundles/trip_summaries.md`.)*
4. **Optionally embed `DayXX_summary.md` into `DayXX_overview_map.jpg`:**
   After rendering map cards with `cairn maps`, embed each day's title, tags, and `## Summary` directly into `output/<date>/_maps/DayXX_overview_map.jpg` so overview maps carry their chapter narrative in Google Photos, Windows Explorer, and Lightroom:
   ```bash
   # Tag ONLY rendered DayXX_overview_map.jpg files (~1 second; leaves unit photos untouched)
   python cairn.py tag --overview-maps-only --dry-run
   python cairn.py tag --overview-maps-only --verify

   # Or enable alongside regular unit tagging (or set `tagging.tag_overview_maps: true` in config.yml / trip.yml)
   python cairn.py tag --all --tag-overview-maps --verify
   ```
   *(Note: if you re-render overview maps later with `cairn maps`, re-run `cairn tag --overview-maps-only` afterward to re-embed their captions.)*

#### Suggested Day Summaries & Trip Intro/Outro Prompt (Phase 3)

Upload `trips/<slug>/output/_bundles/trip_summary_input.md` into a fresh chat and paste:

````text
Attached is `trip_summary_input.md`, containing exact GPX telemetry, all audited `## Story` unit narratives, and my
field notes for [Trip Name].

Generate the upper two narrative layers for this trip archive:
1. **`trip_summary.md`** (`## Intro` and `## Outro`) — bookending the full trip.
2. **One `DayXX_summary.md` per day** (`## Summary`) — a cohesive chapter opener that pairs with
   `DayXX_overview_map.jpg` (and may also be embedded as its EXIF/IPTC caption).

### Writing Guidelines
- **Arc, Not Recap:** Do NOT produce a unit-by-unit bullet recap. Each `DayXX_summary.md` should capture the day's
  overall arc—terrain transition, pacing, weather/microclimate shift, standout moments or encounters, physical toll,
  and mood—complementing the individual story units rather than repeating them.
- **Trip Intro & Outro:** `## Intro` sets up the route, goals, crew, season, and stakes without spoiling the ending.
  `## Outro` reflects on the complete journey—physical and mental payoff, lessons learned, standout contrasts, and
  returning to everyday life.
- **Exact Telemetry & Grounded First-Person Voice:** Use exact mileage, elevation, and date numbers from the telemetry
  table (do not recalculate). Write in first person (**I / me / my**, **we / us / our**) with the same grounded,
  field-tested hiker tone as the audited stories—avoid AI clichés (*tapestry, cathedral, breathtaking, stark, nestled,
  bathed, testament to, prow, ramparts, bastion, tucked, perched, crisp, ribbon*), em-dash chains, and neat-bow
  wrap-ups.

### Schema & Length Guardrails (`cairn tag` Compatible)
- **`trip_summary.md` frontmatter:** `trip`, `title` (≤ 64 chars), `dates`, `days`, `distance_mi`,
  `elevation_gain_ft`, `elevation_loss_ft`, `tags`, followed by `## Intro` and `## Outro`.
- **Each `DayXX_summary.md` frontmatter:** `day` (`Day01`, `Day02`, ...), `date` (`YYYY-MM-DD`), `title` (**strictly
  ≤ 64 characters**), `route`, `distance_mi`, `elevation_ft` (using Unicode `→`), `time`, and `tags` (include `DayXX`
  plus key landmarks/themes), followed by `## Summary` (**comfortably ≤ 1,900 UTF-8 bytes** so `IPTC:Caption-Abstract`
  never truncates when embedded into `DayXX_overview_map.jpg`).

### Output Format (For `cairn unbundle --summaries`)
Output all files inside one **downloadable `trip_summaries.md` file**, wrapping each file with the exact
`<!-- BEGIN FILE: <path> -->` and `<!-- END FILE: <path> -->` markers listed at the bottom of
`trip_summary_input.md` (i.e., `trip_summary.md` and `<YYYY-MM-DD>/DayXX_summary.md`).
````

---

## Running Tests

Run the full verification suite (architecture/AST hygiene, SQLite & vendor adapters, and end-to-end CLI pipelines) from the repository root:

```bash
python -m unittest discover -s tests -v
```

| Test Module | Coverage |
| :--- | :--- |
| **`tests/test_architecture.py`** | AST enforcement of module/class/function docstrings, zero production `assert`s, zero unused imports/parameters, zero cross-module private attribute accesses, strict package layer isolation, and `config.yml` / `DEFAULT_CONFIG` / `README.md` drift guards |
| **`tests/test_adapters.py`** | `TelemetryDB` schema/CRUD & cascade safety, multi-source GPX priority & gap splicing, `adapters/google_timeline.py`, `adapters/garmin_fit.py` (including net active kcal), `adapters/libreview.py`, and `core/tz_history.py` boundary snapping |
| **`tests/test_pipeline.py`** | End-to-end CLI runs across multi-trip workspaces, NAS archival, `media.exclude_files`, `field_notes.md`, day/trip summaries, weather microclimate, and biometrics/CGM workflows |
| **`tests/test_journal.py`** | Multi-day `cairn journal` static HTML/WebP bundle compilation, raw EXIF stripping, `--media-mode link-local`, `GPS Status` toggle metadata, `?social=1` & `window.CAIRN_TRIP` serialization, 3-tier camera bearings, privacy defaults vs. opt-in telemetry, and incremental rebuilds |
| **`tests/test_energy.py`** | Looney LCDA physics, `remaining_l` water anchors, rolling GPX grade, proportional partial-hour & 25h DST day budgets, `_resolved_energy.yml` NAS fallback, Garmin `.FIT` activity cross-checks, `core/energy_scenarios.py` (`--what-if`, `--compare`, `--sweep`), and full CLI/Excel/manifest/status integration |

---

## Migrating an Existing Single-Trip Folder

If you already have a trip in the legacy `data/` layout:
1. Run `python cairn.py init <trip_slug> --tz <Your/Timezone> --tz-label <LBL>`.
2. Move your existing `data/gpx/*.gpx` into `trips/<trip_slug>/gpx/`, `data/descriptions/*` into `trips/<trip_slug>/descriptions/`, and `data/photos/sources.yml` into `trips/<trip_slug>/sources.yml` (plus optional `waypoints.csv`).
3. Move your multi-year `Timeline.json` (if any) once into `shared/Timeline.json`.
4. Run `python cairn.py status` to confirm everything is wired cleanly.
