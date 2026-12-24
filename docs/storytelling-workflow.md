# Expedition Storytelling & NAS Archival Workflow

This guide walks through the end-to-end `cairn-log` lifecycle from raw camera directories, GPX tracks, and sensor exports to XMP-tagged media, an interactive static HTML/WebP journal, and a self-contained NAS archive.

## Phase 1: Workspace Setup & Telemetry Ingestion

1. **Create the trip workspace:**
   ```bash
   cairn init 2026-08_alpine-loop --title "Alpine Loop" --timezone "America/Denver" \
     --start-date 2026-08-10 --end-date 2026-08-14 \
     --source-folder /mnt/nas/photos/2026/alpine-loop
   ```
   `cairn init` creates `trips/2026-08_alpine-loop/{gpx,weather,biometrics,energy,descriptions,output}` along with `trip.yml`, `sources.yml`, `fuel_log.yml`, and `field_notes.md` (plus starter `shared/*.yml` files if absent).
2. **Place daily GPX tracks in `trips/<slug>/gpx/`** (or export them directly from Garmin `.fit` files via `cairn ingest --export-gpx-dir trips/<slug>/gpx`). When multiple GPX sources exist for the same day (for example, a Garmin watch track and an onX Backcountry track), `core/gpx_io.py` automatically selects the highest-priority track and splices any temporal dropouts from backup tracks.
3. **Import raw telemetry archives into `shared/telemetry.sqlite`:**
   ```bash
   cairn ingest ~/Exports/govee_sensors.zip ~/Exports/Takeout.zip ~/Exports/garmin_fit/ ~/Exports/glucose.csv
   ```
   `cairn ingest` hashes each source file by SHA-256 (`ingest_log`) so repeated imports are idempotent.

## Phase 2: Route Verification & Multi-Sensor Analytics

1. **Synthesize missing GPX days (optional):** If a travel or trail day has geotagged photos and/or Google Maps Timeline JSON but no recorded watch GPX, run `cairn synth` to build `synth-YYYYMMDD-synthesized-route.gpx` using OpenRouteService v2 routing and USGS 3DEP 10 m DEM elevations. Authentic recorded GPX tracks are never overwritten unless `--force` is passed.
2. **Audit camera clock alignment:** Run `cairn check` to measure median/max photo-to-GPX interpolation distance, flag spatial outliers, and estimate camera clock skew.
3. **Generate telemetry logs, charts & Excel workbook:**
   ```bash
   cairn weather
   cairn biometrics
   cairn energy
   cairn energy scenario --all
   cairn energy sweep --param pack_delta_lb=-10:15:5
   cairn excel
   ```
   All hourly tables across `weather`, `biometrics`, and `energy` step strictly in 3,600,000 ms UTC increments (`domain/time_windows.py:iter_utc_hour_bins`), preserving every hour across 23-hour spring-forward and 25-hour fall-back DST transitions without timestamp folding collisions.

## Phase 3: Story Unit Segmentation & Narrative Authoring

1. **Segment days into Story Units:**
   ```bash
   cairn units
   ```
   Dynamic programming partitions each day's chronological media stream into 4–10 item Story Units (`output/<date>/DayXX_YY/`), generates thumbnail contact sheets (`_review/DayXX_YY_sheet.jpg`), and writes `_review/manifest.md` enriched with per-unit trail mileage, elevation gain/loss, weather, steps/HR/CGM, kcal burn, pack mass, and resolved `field_notes.md` observations.
2. **Manual split & cull refinement (optional):** Move or delete photo copies inside `output/<date>/DayXX_YY/` (master photos in `sources.yml` remain untouched), then run `cairn sync-splits` to regenerate `manifest.md` and contact sheets from disk.
3. **Author unit descriptions & day/trip summaries:** Write `descriptions/DayXX_YY_description.md`, `descriptions/DayXX_summary.md`, and `descriptions/trip_summary.md`. Use `cairn bundle` / `cairn unbundle` (with `--summaries` for day/trip summaries) whenever you want to edit or proofread all narratives in a single combined Markdown file.

## Phase 4: Topographic Cartography, ExifTool Tagging & Static Web Journal

1. **Render topographic map cards:**
   ```bash
   cairn maps
   ```
   Renders `DayXX_overview_map.jpg` and `DayXX_YY_map.jpg` using cached USGS/Esri/OpenTopoMap tiles, USGS 3DEP 10 m DEM contours with collision-free elevation labels, GNIS geographic landmarks, screen-space clustered pins, and 3-priority camera field-of-view wedges (EXIF `GPSImgDirection` -> natural-language caption compass bearings with proper-noun guards -> clean pin).
2. **Embed XMP / IPTC / EXIF / QuickTime metadata:**
   ```bash
   cairn tag --verify
   ```
   Validates caption byte/character limits and filename parity, embeds UTF-8 captions, titles, and keywords into Story Unit photo/video copies and map JPEGs in a single ExifTool batch, and verifies XMP readback.
3. **Publish the interactive static HTML/WebP trip journal:**
   ```bash
   cairn journal
   ```
   Compiles `output/_journal/index.html` powered by the first-party `CairnMap` 2D Web Mercator engine (`assets/cairn_map.js` + `assets/cairn_map.css`, zero external CDN dependencies, works over `file://` and `https://`), EXIF-stripped WebP thumbnails/lightbox images, a synchronized elevation profile scrubber, `?social=1` posting helper, and privacy-by-default telemetry scoping (`weather` on; `biometrics`, `energy`, and `field_notes` opt-in).

## Phase 5: Standalone NAS Trip Archival & Disposability of `output/`

Everything inside `trips/<slug>/output/` is disposable build output that can be deleted and regenerated at any time. Before moving or backing up a finished trip folder to long-term NAS storage, snapshot its self-contained inputs:

```bash
cairn archive
```

`cairn archive` materializes four durable artifacts inside `trips/<slug>/`:

1. `weather/weather_samples.csv` — Tall UTC thermo-hygrometer slice (including indoor baseline calibration window).
2. `biometrics/biometrics_{steps,samples,sleep,activities}.csv` — Tall UTC priority-resolved biometrics slices.
3. `energy/resolved_energy.yml` — Resolved athlete baseline, ration totals, and pack-weight trajectory.
4. `trip.lock.yml` — Portable configuration lockfile with all host/workstation paths stripped.

With those slices committed to `trips/<slug>/`, any machine can rebuild `excel`, `weather`, `biometrics`, `energy`, `units`, `maps`, `tag`, and `journal` identically even without `shared/telemetry.sqlite` or `shared/*.yml`.
