# cairn-log

`cairn-log` is a multi-trip backcountry telemetry, topographic cartography, metadata tagging, and static HTML/WebP storytelling pipeline for hiking and backpacking expeditions.

Master camera originals remain untouched in external folders (such as a NAS or local photo library), personal telemetry lives in a deduplicated UTC-millisecond SQLite store (`shared/telemetry.sqlite`) with portable per-trip CSV/YAML archival slices, and everything under `trips/<slug>/output/` is strictly disposable and reproducible.

## Architecture Overview

`cairn-log` enforces a strict seven-layer one-way acyclic dependency graph (`tests/test_architecture.py` verifies zero upward or sideways imports and `< 700` lines per module):

```text
Layer 0: domain/      Pure WGS84/Mercator math, DST-safe UTC time bins, YAML I/O, constants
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
Layer 6: cli.py       Unified `cairn` CLI entrypoint across all 18 subcommands
```

## Three-Tier Configuration & Storage Model

Configuration resolves monotonically from project defaults to trip-specific overrides:

1. **Tier 1 — Project Defaults (`config.yml`, git-tracked):** Generic defaults (`UTC`, generic sensor IDs `a`/`b`, generic `garmin_watch` / `health_connect` priorities) derived from `cairn_log.config.schema.CairnConfig`.
2. **Tier 2 — User & Workstation Overrides (`shared/user.yml`, gitignored) & Portable Lockfile (`trips/<slug>/trip.lock.yml`):** Personal home timezone, ExifTool path, and credential paths. On archived trips, `trips/<slug>/trip.lock.yml` preserves locked portable trip settings across machines while retaining host-local `paths` from `shared/user.yml`.
3. **Tier 3 — Trip Overrides (`trips/<slug>/trip.yml`, gitignored) & CLI Flags:** Expedition timezone, basemap choices, manual story-unit split anchors, and explicit CLI switches.

Starter templates for every gitignored YAML file live in [`examples/`](examples/):

- [`examples/user.example.yml`](examples/user.example.yml) -> `shared/user.yml`
- [`examples/athlete_profile.example.yml`](examples/athlete_profile.example.yml) -> `shared/athlete_profile.yml`
- [`examples/food_catalog.example.yml`](examples/food_catalog.example.yml) -> `shared/food_catalog.yml`
- [`examples/timezone_windows.example.yml`](examples/timezone_windows.example.yml) -> `shared/timezone_windows.yml`
- [`examples/trip.example.yml`](examples/trip.example.yml) -> `trips/<slug>/trip.yml`
- [`examples/sources.example.yml`](examples/sources.example.yml) -> `trips/<slug>/sources.yml`
- [`examples/fuel_log.example.yml`](examples/fuel_log.example.yml) -> `trips/<slug>/fuel_log.yml`

## Quickstart

### 1. Install Dependencies

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
pip install -e .
```

Optional extras: install [ExifTool](https://exiftool.org) for `cairn tag` (`brew install exiftool` on macOS, `apt install libimage-exiftool-perl` on Debian/Ubuntu, or `winget install OliverBetz.ExifTool` on Windows), `pip install garmin-fit-sdk` for binary Garmin `.fit` ingestion, and `pip install tzdata` on Windows when host IANA timezone data is absent.

### 2. Initialize a Trip Workspace & Import Telemetry

```bash
cairn init 2026-08_alpine-loop --title "Alpine Loop" --timezone "UTC"
cairn ingest ~/Downloads/govee_export.zip ~/Downloads/Takeout.zip ~/Downloads/garmin_activities/
cairn status
```

### 3. Run Telemetry, Story Segmentation, Maps, Tagging & Web Journal

```bash
# Optional GPX synthesis (when no watch/app GPX exists) & camera clock-drift audit
cairn synth --trip 2026-08_alpine-loop
cairn check --trip 2026-08_alpine-loop

# Analyze weather microclimates, multi-source steps/stride/HR/CGM, and Looney LCDA energy
cairn weather --trip 2026-08_alpine-loop
cairn biometrics --trip 2026-08_alpine-loop
cairn energy --trip 2026-08_alpine-loop
cairn excel --trip 2026-08_alpine-loop

# Segment daily media into 4-10 item Story Units, render USGS 3DEP topo maps, tag XMP, and publish
cairn units --trip 2026-08_alpine-loop
cairn maps --trip 2026-08_alpine-loop
cairn tag --trip 2026-08_alpine-loop
cairn journal --trip 2026-08_alpine-loop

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
| `cairn units` | Trip | Segment days into 4-10 item Story Units, contact sheets, and `manifest.md` packages |
| `cairn sync-splits` | Trip | Re-index `manifest.md` and contact sheets after manual folder edits in `output/` |
| `cairn bundle` | Trip | Concatenate unit descriptions or day/trip summaries into a single review Markdown file |
| `cairn unbundle` | Trip | Unpack a delimiter-wrapped Markdown bundle back into `descriptions/` |
| `cairn tag` | Trip | Validate captions/byte caps and batch-embed XMP/IPTC/EXIF/QuickTime tags via ExifTool |
| `cairn maps` | Trip | Render annotated topographic overview & Story Unit map cards (+ optional onX GPX) |
| `cairn journal` | Trip | Compile self-contained static HTML + `CairnMap` 2D + EXIF-stripped WebP trip journal |
| `cairn clean-cache` | Global | Purge cached basemap tiles, USGS 3DEP DEM grids, GNIS features, and ORS routes |

## Documentation Guides

- **[CLI Reference (`docs/cli-reference.md`)](docs/cli-reference.md):** Exhaustive reference for every `cairn` subcommand, nested subcommand, positional synopsis, default artifact path, and normalized CLI flag.
- **[Configuration & Schemas (`docs/configuration-and-schemas.md`)](docs/configuration-and-schemas.md):** Full 16-section `config.yml` reference, gitignored YAML schemas, authoring Markdown/CSV contracts (`descriptions/`, `field_notes.md`, `waypoints.csv`), credential setup, and 7-layer module inventory.
- **[Telemetry, Biometrics & Energy Modeling (`docs/telemetry-and-energy.md`)](docs/telemetry-and-energy.md):** Deep dive into SQLite ingestion, travel timezone windows, Govee tent psychrometrics, multi-source biometrics pro-rating, the 5-state Looney LCDA metabolic & pack-weight engine (`scenario` / `sweep`), and multi-tab Excel workbooks.
- **[Storytelling, Cartography & Web Journal Workflow (`docs/storytelling-workflow.md`)](docs/storytelling-workflow.md):** End-to-end expedition workflow covering GPX gap splicing, Story Unit authoring/bundling, 3-tier camera FOV map cards, ExifTool metadata mappings, the `CairnMap` static web journal (`web` vs. `link-local`, `?social=1`), and NAS archival.

## Running Tests

```bash
python -m unittest discover -s tests -v
```