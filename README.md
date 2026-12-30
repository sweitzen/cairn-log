# cairn-log

`cairn-log` is a multi-trip backcountry telemetry, topographic cartography, metadata tagging, and static HTML/WebP storytelling pipeline for hiking and backpacking expeditions.

Master camera originals remain untouched in external folders (such as a NAS or local photo library), personal telemetry lives in a deduplicated UTC-millisecond SQLite store (`shared/telemetry.sqlite`) with portable per-trip CSV/YAML archival slices, authored narratives live permanently in `trips/<slug>/descriptions/`, and everything under `trips/<slug>/output/` is disposable and reproducible.

## Two Interlocking Workflows

`cairn-log` divides expedition processing into **two distinct workflows** that hand off cleanly at `trips/<slug>/descriptions/`:

```text
  [1. PYTHON PREP]                       [2. STORYTELLING & EDITING]              [3. PYTHON FINISH]
  Deterministic geospatial math          Human-written, AI-assisted, or           Validation, cartography,
  & multi-sensor telemetry               LLM-drafted + audited (most of the time) XMP tagging, web & NAS archive
  ┌──────────────────────────────────┐   ┌────────────────────────────────────┐   ┌────────────────────────────────────┐
  │ • cairn init / cairn ingest      │   │ • Upload manifest.md + full-res    │   │ • cairn unbundle --source ...      │
  │ • cairn synth / cairn check      │──>│   unit media (<= 10/msg) + notes   │──>│ • cairn units --summary-input      │
  │ • weather / biometrics / energy  │   │ • Draft DayXX_YY_descriptions.md   │   │ • cairn maps --all --export-gpx    │
  │ • cairn excel --hourly           │   │ • Harvest field_notes.md           │   │ • cairn tag --all --strict --verify│
  │ • cairn units --all              │   │ • cairn bundle -> whole-trip       │   │ • cairn journal --all              │
  │ • Cull & tune manual_splits      │   │   editorial & de-AI audit passes   │   │ • cairn archive                    │
  └──────────────────────────────────┘   └────────────────────────────────────┘   └────────────────────────────────────┘
```

- **The Python workflow** handles deterministic geospatial and sensor math: multi-source GPX gap splicing, elevation smoothing, psychrometrics, multi-device biometrics pro-rating, Looney LCDA metabolic/pack-weight modeling, Story Unit segmentation, strict filename/byte-cap validation, ExifTool XMP/IPTC/EXIF/QuickTime embedding, USGS 3DEP contour map cards, and static WebP journal compilation.
- **The Storytelling & LLM workflow** turns raw frames and telemetry into unit narratives (`## Story`), per-frame captions (`## Media`), daily chapter openers (`DayXX_summary.md`), and trip bookends (`trip_summary.md`)—written by hand, edited with AI, or drafted iteratively with a multimodal LLM. See **[Storytelling, LLM Authoring, Cartography & Web Journal Workflow (`docs/storytelling-workflow.md`)](docs/storytelling-workflow.md)** for the full methodology and all five copy-paste prompts.

## Architecture Overview

`cairn-log` enforces a seven-layer one-way acyclic dependency graph (`tests/test_architecture.py` verifies zero upward or sideways imports and `< 700` lines per Python module):

```text
Layer 0: domain/      Pure WGS84/Mercator math, DST-safe UTC time bins, YAML/FS I/O, fuel schema, constants
           ^
Layer 1: config/      Single-source frozen dataclass schema + 3-tier YAML loader & lockfile writer
           ^
Layer 2: adapters/    Hardware/cloud parsers (Govee, Google Fit, Garmin FIT, LibreView, Timeline)
         services/    External I/O clients (XYZ/ArcGIS tiles, USGS 3DEP DEM, GNIS, ORS v2, Drive, ExifTool)
           ^
Layer 3: core/        GPX splicing, psychrometrics, biometrics/stride, Looney LCDA energy, DP story units
           ^
Layer 4: renderers/   Markdown reports, Matplotlib charts, Excel workbooks, topo map cards, WebP journal
           ^
Layer 5: pipeline/    Thin CLI stage orchestrators (zero sideways imports, zero standalone __main__ blocks)
           ^
Layer 6: cli.py       Unified `cairn` CLI entrypoint across all 18 subcommands (`cairn` or `python cairn.py`)
```

## Three-Tier Configuration & Storage Model

Configuration resolves monotonically from project defaults to trip-specific overrides:

1. **Tier 1 — Project Defaults (`config.yml`, git-tracked):** Generic defaults (`UTC`, generic sensor IDs `a`/`b`, generic `garmin_watch` / `health_connect` priorities) derived from `cairn_log.config.schema.CairnConfig`.
2. **Tier 2 — User & Workstation Overrides (`shared/user.yml`, gitignored) & Portable Lockfile (`trips/<slug>/trip.lock.yml`):** Personal home timezone, ExifTool path, and credential paths. On archived trips, `trips/<slug>/trip.lock.yml` preserves locked portable trip settings across machines while retaining host-local `paths` from `shared/user.yml`.
3. **Tier 3 — Trip Overrides (`trips/<slug>/trip.yml`, gitignored) & CLI Flags:** Expedition timezone, basemap choices, `media.exclude_files`, `story_units.manual_splits` anchors, and explicit CLI switches.

Starter templates for every gitignored shared and trip input file live in [`examples/`](examples/):

- [`examples/user.example.yml`](examples/user.example.yml) -> `shared/user.yml`
- [`examples/athlete_profile.example.yml`](examples/athlete_profile.example.yml) -> `shared/athlete_profile.yml`
- [`examples/food_catalog.example.yml`](examples/food_catalog.example.yml) -> `shared/food_catalog.yml`
- [`examples/timezone_windows.example.yml`](examples/timezone_windows.example.yml) -> `shared/timezone_windows.yml`
- [`examples/trip.example.yml`](examples/trip.example.yml) -> `trips/<slug>/trip.yml`
- [`examples/sources.example.yml`](examples/sources.example.yml) -> `trips/<slug>/sources.yml`
- [`examples/fuel_log.example.yml`](examples/fuel_log.example.yml) -> `trips/<slug>/fuel_log.yml`
- [`examples/field_notes.example.md`](examples/field_notes.example.md) -> `trips/<slug>/field_notes.md`
- [`examples/waypoints.example.csv`](examples/waypoints.example.csv) -> `trips/<slug>/waypoints.csv`
- [`examples/Day01_01_descriptions.example.md`](examples/Day01_01_descriptions.example.md) -> `trips/<slug>/descriptions/<YYYY-MM-DD>/DayXX_YY_descriptions.md`
- [`examples/Day01_summary.example.md`](examples/Day01_summary.example.md) -> `trips/<slug>/descriptions/<YYYY-MM-DD>/DayXX_summary.md`
- [`examples/trip_summary.example.md`](examples/trip_summary.example.md) -> `trips/<slug>/descriptions/trip_summary.md`

## Quickstart

### 1. Install Dependencies

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
pip install -e .
```

*(From a source checkout without `pip install -e .`, invoke `python cairn.py <cmd>` anywhere `cairn <cmd>` is shown. When `trips/` contains a single trip folder, trip-scoped commands auto-select it; when multiple trips exist—or when targeting an archived trip directly on a NAS path—pass `--trip <slug_or_path>` before or after the subcommand.)*

Optional extras: install [ExifTool](https://exiftool.org) for `cairn tag` (`brew install exiftool` on macOS, `apt install libimage-exiftool-perl` on Debian/Ubuntu, or `winget install OliverBetz.ExifTool` on Windows), `pip install garmin-fit-sdk` for binary Garmin `.fit` ingestion, and `pip install tzdata` on Windows when host IANA timezone data is absent.

### 2. Initialize a Trip Workspace & Import Telemetry

```bash
cairn init 2026-08_alpine-loop --title "Alpine Loop" --timezone "UTC"
cairn ingest ~/Downloads/govee_export.zip ~/Downloads/Takeout.zip ~/Downloads/garmin_activities/
cairn status
```

### 3. Run Telemetry, Story Segmentation, Authoring, Maps, Tagging & Web Journal

```bash
# Optional GPX synthesis (when no watch/app GPX exists) & camera clock-drift audit
cairn synth --trip 2026-08_alpine-loop
cairn check --trip 2026-08_alpine-loop

# Analyze weather microclimates, multi-source steps/stride/HR/CGM, and Looney LCDA energy
cairn weather --trip 2026-08_alpine-loop
cairn biometrics --trip 2026-08_alpine-loop
cairn energy --trip 2026-08_alpine-loop
cairn excel --trip 2026-08_alpine-loop --hourly

# Segment daily media into 6-24 item Story Units (contact sheets + manifest.md)
cairn units --trip 2026-08_alpine-loop --all

# ---> Author & audit descriptions/ (DayXX_YY_descriptions.md, DayXX_summary.md, trip_summary.md)
#      using the iterative workflow & prompts in docs/storytelling-workflow.md, then finish:

cairn maps --trip 2026-08_alpine-loop --all --export-gpx
cairn tag --trip 2026-08_alpine-loop --all --strict --verify
cairn journal --trip 2026-08_alpine-loop --all

# Snapshot self-contained CSV/YAML slices + trip.lock.yml for standalone NAS archival
cairn archive --trip 2026-08_alpine-loop
```

## Subcommand Summary

| Command | Scope | Purpose |
| :--- | :--- | :--- |
| `cairn init` | Global | Bootstrap `trips/<slug>/` and missing `shared/*.yml` starter templates |
| `cairn status` | Global / Trip | Inspect `shared/telemetry.sqlite` and trip workspace readiness |
| `cairn ingest` | Global | Import Govee, Google Fit, Garmin `.fit`, and LibreView exports into SQLite |
| `cairn archive` | Trip | Snapshot standalone weather/biometrics CSV slices, `resolved_energy.yml`, and `trip.lock.yml` |
| `cairn synth` | Trip | Reconstruct daily GPX 1.1 tracks from photo EXIF GPS, Timeline JSON, ORS, and 3DEP DEM |
| `cairn check` | Trip | Audit photo-vs-GPX clock skew, interpolation error, and spatial outliers |
| `cairn excel` | Trip | Build local multi-tab GPX + telemetry `.xlsx` workbook (optional `--upload` to Google Sheets) |
| `cairn weather` | Trip | Compute Magnus-Tetens psychrometrics, sensor calibration, and tent microclimates |
| `cairn biometrics` | Trip | Resolve multi-source steps, terrain-grade stride, HR, sleep, and CGM metrics |
| `cairn energy` | Trip | Run Looney LCDA + Keytel HR metabolic model (`scenario` & `sweep` subcommands) |
| `cairn units` | Trip | Segment days into 6-24 item Story Units, contact sheets, and `manifest.md` packages |
| `cairn sync-splits` | Trip | Re-index `manifest.md` and contact sheets after manual folder edits in `output/` |
| `cairn bundle` | Trip | Concatenate unit descriptions or day/trip summaries into a single review Markdown file |
| `cairn unbundle` | Trip | Unpack a delimiter-wrapped Markdown bundle back into `descriptions/` |
| `cairn tag` | Trip | Validate captions/byte caps (`--strict`) and batch-embed XMP/IPTC/EXIF/QuickTime tags via ExifTool |
| `cairn maps` | Trip | Render annotated topographic overview & Story Unit map cards (+ optional onX GPX) |
| `cairn journal` | Trip | Compile self-contained static HTML + `CairnMap` 2D + EXIF-stripped WebP trip journal |
| `cairn clean-cache` | Global | Purge cached basemap tiles, USGS 3DEP DEM grids, GNIS features, and ORS routes |

## Documentation Guides

- **[CLI Reference (`docs/cli-reference.md`)](docs/cli-reference.md):** Exhaustive reference for every `cairn` subcommand, nested subcommand, positional synopsis, `--trip` resolution rule, default artifact path, and normalized CLI flag.
- **[Configuration & Schemas (`docs/configuration-and-schemas.md`)](docs/configuration-and-schemas.md):** Annotated workspace directory tree, 16-section `config.yml` reference, gitignored YAML schemas (`fuel_log.yml`, `sources.yml`), authoring Markdown/CSV contracts & validation rules (`descriptions/`, `field_notes.md`, `waypoints.csv`), credential setup, and 7-layer module inventory.
- **[Telemetry, Biometrics & Energy Modeling (`docs/telemetry-and-energy.md`)](docs/telemetry-and-energy.md):** Deep dive into SQLite ingestion, travel timezone windows, Govee tent psychrometrics, multi-source biometrics pro-rating, the 5-state Looney LCDA metabolic & pack-weight engine (`scenario` / `sweep`), and multi-tab Excel workbooks.
- **[Storytelling, LLM Authoring, Cartography & Web Journal Workflow (`docs/storytelling-workflow.md`)](docs/storytelling-workflow.md):** End-to-end expedition workflow covering GPX gap splicing, contact-sheet culling/splits, the 3-phase iterative LLM drafting & recursive de-AI audit loop (with all 5 copy-paste prompts), 3-tier camera FOV map cards, ExifTool metadata mappings, the `CairnMap` static web journal (`web` vs. `link-local`, `?social=1`), and NAS archival.

## Running Tests

```bash
python -m unittest discover -s tests -v
```

| Test Module | Coverage |
| :--- | :--- |
| `tests/test_architecture.py` | 7-layer DAG imports, `< 700` lines/module, AST docstring/hygiene checks, zero personal-token leaks, `DEFAULT_CONFIG == config.yml`, `examples/*`, and zero-drift CLI/doc ratchets |
| `tests/test_adapters.py` | SQLite `TelemetryDB` schema/CRUD, Govee, Google Fit, Garmin `.fit`, LibreView CGM de-interleaving, Google Timeline, and multi-source GPX gap splicing |
| `tests/test_energy.py` | Looney LCDA physics (J-shaped downhill curve, load scaling, TEF), 25-hour DST fall-back hourly parity, `PackStateTimeline`, `scenario`, and `sweep` |
| `tests/test_journal.py` | Static HTML/WebP journal compilation, `CairnMap` & `app.js` ES6 grammar validation, 3-tier camera bearings, EXIF stripping, OpenGraph preview cards, and `link-local` mode |
| `tests/test_pipeline.py` & `test_pipeline_dry.py` | End-to-end CLI workflows across `init`, `synth`, `check`, `excel`, `units`, `sync-splits`, `bundle`/`unbundle`, `maps`, `tag`, `archive`, and zero-Pillow tagger isolation |
| `tests/test_layer_isolation.py`, `test_config_cli_docs.py`, `test_holistic_normalization.py`, `test_telemetry_edge.py`, `test_validation_and_docs.py` | Portable `trip.lock.yml` isolation, section-scoped CLI flag parity, authored Markdown/YAML/CSV validation (`--strict`, `Waypoint_Name`, `fuel_log.yml`), and Windows read-only `output/` handling |
