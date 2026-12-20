# cairn-log

A local Python pipeline that turns raw multi-day hiking photos, videos, and GPX tracks into organized, Facebook-ready **story units** (≤ 24 items per subfolder), complete with a telemetry-rich Markdown manifest, optional contact sheets, an AI-friendly Excel / Google Sheets GPX workbook, lossless EXIF/IPTC/XMP/QuickTime metadata tagging for Windows File Explorer, Google Photos, and Lightroom, and annotated 2D topographic/satellite-hybrid map cards plus onX Backcountry GPX exports.

`cairn-log` is **strictly non-destructive**: your original files in `data/photos/`, `data/gpx/`, and `data/descriptions/` are never moved, renamed, or modified. All sorted subfolders, review artifacts, spreadsheets, tagged media copies, synced review descriptions, map cards, and annotated GPX files are written under `output/`.

## How the Hybrid Workflow Works

1. **Central configuration (`config.yml` + `config.py`):** Defines trip timezone, input/output paths, elevation smoothing, DP partitioning knobs, contact sheet dimensions, map basemap/clustering settings, annotated GPX toggles, photo-to-GPX synthesis knobs, Google Drive defaults, and metadata length thresholds in one place—shared automatically across all six scripts.

2. **Optional reverse photo-to-GPX synthesis (`photos_to_gpx.py`):** For past hikes, road trips, or mixed travel days with geotagged photos but no recorded GPS track, generates daily GPX 1.1 files directly into `data/gpx/` (with strict protection against overwriting recorded GPX tracks)—supporting both zero-key offline **breadcrumb** mode and **OpenRouteService routed** mode (auto-detecting hiking vs. driving legs, 3DEP/ORS elevation backfill, and monotonic timestamp interpolation).

3. **Pre-flight alignment check (`check_alignment.py`):** Verifies that your photo EXIF timestamps, timezone offsets, and GPS coordinates match your GPX tracks across all trip days—catching clock drift, DST mismatches, camera quirks, or GPX recording gaps before exporting.

4. **GPX-to-spreadsheet conversion (`gpx_to_excel.py`):** Converts verbose raw GPX XML files into a flat, multi-tab Excel workbook (`output/gpx_tracks.xlsx`) and optionally uploads/converts it directly into a native **Google Sheet** in your Google Drive so Gemini and notebook sources can read every trackpoint, mileage marker, and smoothed elevation metric cleanly.

5. **Deterministic story-unit export (`export_units.py`):** Handles the exact geospatial math—reading raw EXIF metadata, interpolating positions along your GPX tracks, smoothing elevation noise, partitioning each day into natural ≤ 24-item story units via dynamic programming, copying raw media into subfolders, and generating a day-level `manifest.md` (plus optional contact sheets).

6. **Visual synthesis & storytelling (LLM):** You upload one day's `manifest.md` and story-unit photos/videos—optionally alongside the converted Google Sheet as a notebook source—into an AI chat (such as Gemini) to identify landmarks, draft story-unit narratives and per-photo captions, and save your verified/edited master Markdown files into `data/descriptions/<YYYY-MM-DD>/DayXX_YY_descriptions.md`.

7. **Lossless metadata tagging & review sync (`media_metadata_tagger.py`):** Parses each Markdown file in `data/descriptions/`, validates exact file counts and 1-to-1 filenames, losslessly embeds the unit title, frontmatter tags, and per-item descriptions into the exported photos, screenshots, and `.mp4` clips under `output/` using **ExifTool**, and copies each validated `DayXX_YY_descriptions.md` into `output/<YYYY-MM-DD>/_review/` right beside `manifest.md`.

8. **Annotated topo map cards & onX Backcountry GPX (`export_maps.py`):** Renders one full-day overview map (`DayXX_overview_map.jpg`) with unit Start/Stop markers plus one zoomed-in map card (`DayXX_YY_map.jpg`) per story unit featuring screen-space clustered photo/video pins, 3-tier camera-facing view wedges, and a paired full-day elevation profile—and optionally exports per-day or combined annotated GPX files (`DayXX_YYYY-MM-DD_annotated.gpx`) with selectable per-unit tracks and boundary waypoints for onX Backcountry.

## Project Directory Structure

### Scripts, Config & Expected Inputs

```
cairn-log/
├── README.md
├── requirements.txt                                 # Python package dependencies
├── .gitignore                                       # Excludes /data/, /output/, /credentials/, /.cache/
├── config.yml                                       # Central trip & pipeline configuration
├── config.py                                        # Typed YAML loader & validator (shared)
├── photo_sources.py                                 # Unified non-destructive photo source discovery (sources.yml)
├── google_timeline.py                               # Google Maps Timeline JSON parser & photo-fusion helpers
├── photos_to_gpx.py                                 # Reverse photo-to-GPX synthesizer (breadcrumb, Timeline & ORS routed)
├── check_alignment.py                               # Read-only EXIF vs. GPX diagnostic
├── export_units.py                                  # Story-unit exporter, manifest & optional sheets
├── export_maps.py                                   # Annotated topo map cards & onX GPX exporter
├── gpx_to_excel.py                                  # GPX -> Excel & Google Sheets converter
├── media_metadata_tagger.py                         # Description parser, validator & ExifTool tagger
├── .cache/                                          # Auto-created local caches (in .gitignore)
│   ├── map_tiles/                                   # Basemap tiles, 3DEP DEMs & GNIS JSON
│   └── ors_routes/                                  # Cached OpenRouteService leg routes & elevations
├── credentials/                                     # Optional (keep in .gitignore!)
│   ├── client_secret.json                           # One-time OAuth Desktop JSON from Google Cloud
│   ├── token.json                                   # Auto-generated & refreshed after first sign-in
│   └── ors_api_key.txt                              # Optional free OpenRouteService key (routed mode)
└── data/
    ├── waypoints.csv                                # Optional: named route landmarks
    ├── Timeline.json                                # Optional: exported Google Maps Timeline JSON (Android/iOS/Takeout)
    ├── descriptions/                                # Master human-edited story-unit Markdown files
    │   ├── 2026-11-22/                              # Per-day subfolders (recommended; flat also works)
    │   │   ├── Day01_01_descriptions.md
    │   │   ├── Day01_02_descriptions.md
    │   │   └── Day01_03_descriptions.md
    │   └── 2026-11-23/
    │       └── ...
    ├── gpx/
    │   ├── onx-20261122-hermit-rest-th-to-santa-maria-spring.gpx
    │   ├── onx-20261123-santa-maria-spring-to-hermit-creek-camp.gpx
    │   └── ...                                      # One (or more) GPX tracks per trip day
    └── photos/
        └── sources.yml                              # Recommended: lists external photo dirs (or legacy YYYY-MM-DD/ folders)

```

### Generated Outputs

```
output/
├── gpx_tracks.xlsx                                  # Multi-tab Excel workbook of all GPX tracks
├── trip_annotated.gpx                               # Optional combined multi-day GPX (--combine-gpx)
└── 2026-11-22/
    ├── _review/                                     # Day-level bundle (manifest, synced .md, opt. sheets)
    │   ├── manifest.md                              # Day telemetry, unit stats & #01..#NN tables
    │   ├── Day01_01_contact_sheet.jpg               # Optional thumbnail grid (--sheets / config.yml)
    │   ├── Day01_01_descriptions.md                 # Auto-synced copy from data/descriptions/
    │   ├── Day01_02_descriptions.md
    │   └── Day01_03_descriptions.md
    ├── _maps/                                       # Isolated from _review/ wipes & DayXX_YY/ counts
    │   ├── Day01_overview_map.jpg                   # Full-day route + unit Start/Stop annotations
    │   ├── Day01_01_map.jpg                         # Zoomed unit map + clustered pins & FOV wedges
    │   ├── Day01_02_map.jpg
    │   ├── Day01_03_map.jpg
    │   ├── onx-20261122-hermit-rest-th-to-santa-maria-spring.gpx  # Archived source GPX copy
    │   └── Day01_2026-11-22_annotated.gpx           # Optional onX GPX (full + per-unit <trk> & <wpt>)
    ├── Day01_01/                                    # Story unit 1 (copied & tagged photos/videos)
    ├── Day01_02/                                    # Story unit 2
    └── Day01_03/                                    # Story unit 3

Google Drive -> <sheet_title>                        # Native multi-tab Google Sheet (via gpx_to_excel.py)

```

## Requirements & Setup

Requires **Python 3.10+**. Install all Python dependencies in your virtual environment (or PyCharm terminal) from `requirements.txt`:

```
pip install -r requirements.txt

```

If you only plan to run the local tools (skipping Google Drive upload / Google Sheets conversion), you can install just the core packages instead:

```
pip install PyYAML gpxpy Pillow pillow-heif matplotlib openpyxl

```

Dependencies listed in `requirements.txt`:

* `PyYAML` — Parses `config.yml` (via `config.py`) and YAML frontmatter in `media_metadata_tagger.py`.

* `gpxpy` — Parses GPX tracks, timestamps, elevations, and embedded waypoints, and writes annotated GPX 1.1 exports (`export_maps.py`).

* `Pillow` — Reads photo EXIF metadata, renders contact sheets, and stitches/caches Web Mercator map tiles.

* `pillow-heif` — Optional; enables reading `.heic` / `.heif` images if present.

* `matplotlib` — Renders annotated 2D map cards and paired elevation profiles (`export_maps.py`; optional if only running `--gpx-only`). Uses a lightweight built-in Web Mercator tile stitcher so no heavy GDAL/`rasterio` install is needed on Windows.

* `openpyxl` — Generates formatted multi-sheet `.xlsx` workbooks (`gpx_to_excel.py`).

* `google-api-python-client`, `google-auth-httplib2`, `google-auth-oauthlib` — Optional; required only when uploading/converting to Google Sheets (`--local-only` works without them).

* `tzdata` *(optional on Windows)* — Install with `pip install tzdata` if you configure a DST-observing IANA timezone (such as `America/Denver` or `America/Los_Angeles`) in `config.yml`. `America/Phoenix` (Arizona MST, no DST) works on Windows even without `tzdata`.

### One-Time ExifTool Setup (For Media Metadata Tagging)

`media_metadata_tagger.py` uses [ExifTool](https://exiftool.org/) to losslessly write EXIF, IPTC, XMP, and QuickTime/ItemList metadata across JPEGs, screenshots, and `.mp4` videos without re-compressing image pixels or video streams:

1. Download the 64-bit Windows zip archive (e.g., `exiftool-13.65_64.zip`) from <https://exiftool.org/>.

2. Extract **both** `exiftool(-k).exe` and the companion **`exiftool_files`** folder into `C:\Tools\ExifTool\` (or `cairn-log/tools/`). Keep `exiftool_files` in the same folder as the `.exe`.

3. Rename `exiftool(-k).exe` to **`exiftool.exe`**.

4. *(Recommended)* Add `C:\Tools\ExifTool` to your Windows User `PATH` (*Start → Edit environment variables for your account → Path → Edit → New*), then restart PyCharm/terminal and verify with:

   ```
   exiftool -ver
   
   ```

   *(Even without editing `PATH`, `media_metadata_tagger.py` auto-checks `paths.exiftool_path` in `config.yml`, `EXIFTOOL_PATH`, `C:\Tools\ExifTool\exiftool.exe`, `tools/exiftool.exe`, or an explicit `--exiftool` flag.)*

### One-Time OpenRouteService Setup (Optional — For `photos_to_gpx.py --mode routed`)

Breadcrumb mode (`photos_to_gpx.py`) works **100% offline with zero API keys**. To unlock OSM trail/road snapping (`--mode routed`):

1. Create a free account at <https://account.heigit.org/> (no credit card required; includes 2,000 routes/day).

2. Generate a **Basic** API key and save it on a single line in `credentials/ors_api_key.txt` (already excluded by `.gitignore`), or set the `OPENROUTESERVICE_API_KEY` environment variable, or pass `--ors-key`.

### One-Time Google Cloud Setup (For Google Sheets Upload)

To let `gpx_to_excel.py` upload and convert `output/gpx_tracks.xlsx` directly into your Google account:

1. Open [Google Cloud Console](https://console.cloud.google.com/) and create (or select) a personal project (e.g., `cairn-log`).

2. Under **APIs & Services → Library**, enable the **Google Drive API**.

3. Under **APIs & Services → OAuth consent screen** (or **Google Auth Platform → Audience**), choose **External** and either leave in **Testing** mode with your Google email added under **Test users**, or publish the app (no verification is required for the non-sensitive `drive.file` scope).

4. Under **APIs & Services → Credentials → Create Credentials → OAuth client ID** (or **Google Auth Platform → Clients**), select **Desktop app**, and download the JSON file.

5. Save the file as `credentials/client_secret.json` inside `cairn-log/`, and add `credentials/` to your `.gitignore`.

6. On the first upload run, a browser window opens once to approve least-privilege `drive.file` access. The refreshable token is saved to `credentials/token.json` and renewed automatically on future runs.

## Configuration (`config.yml`)

All shared and trip-level settings live in **`config.yml`** in the project root (loaded and validated by **`config.py`**). Every script follows the same precedence order:

> **CLI flags** `>` **`config.yml`** (or `--config path/to/trip.yml`) `>` **built-in defaults in `config.py`**

If `config.yml` is omitted or only defines the keys you want to override, `config.py` fills in safe defaults automatically and warns on any misspelled keys. **Never store API keys or tokens in `config.yml`**—keep only relative paths to `credentials/client_secret.json` and `credentials/token.json`.

### Key Sections in `config.yml`

| Section | Key Settings | Defaults | Used By | 
| ----- | ----- | ----- | ----- | 
| **`trip`** | `timezone`, `timezone_fallback_offset_hours`, `timezone_label`, `default_days` | `"America/Phoenix"`, `-7`, `"MST"`, `["1"]` | All scripts (`default_days`: `export_units.py`, `export_maps.py`) | 
| **`paths`** | `gpx_dir`, `photos_dir`, `descriptions_dir`, `waypoints_csv`, `timeline_json`, `output_dir`, `review_subdir`, `output_xlsx`, `credentials_path`, `token_path`, `ors_api_key_path`, `exiftool_path` | `data/*`, `output`, `_review`, `output/gpx_tracks.xlsx`, `credentials/*`, `null` | All scripts | 
| **`media`** | `image_exts`, `video_exts` | `.jpg`/`.jpeg`/`.heic`/`.tif`/`.webp`/`.png`, `.mp4`/`.mov`/`.m4v` | `check_alignment.py`, `export_units.py`, `export_maps.py`, `media_metadata_tagger.py` | 
| **`telemetry`** | `ele_smooth_window`, `ele_deadband_ft`, `off_site_threshold_mi`, `moving_min_speed_mph`, `max_moving_gap_sec`, `min_grade_step_ft`, `max_abs_grade_pct` | `5`, `12.0`, `1.0`, `0.25`, `300.0`, `15.0`, `100.0` | `export_units.py`, `export_maps.py`, `gpx_to_excel.py` | 
| **`story_units`** | `max_items_per_unit`, `min_unit_size`, `large_gap_min_unit_size`, `large_gap_min`, `large_gap_mi`, `unit_base_cost`, `phase_change_bonus`, `large_gap_bonus`, `manual_splits` | `24`, `6`, `3`, `90.0`, `5.0`, `10.5`, `6.0`, `14.0`, `{}` | `export_units.py`, `export_maps.py` | 
| **`contact_sheet`** | `enabled`, `cols`, `cell_img_w`, `cell_img_h`, `jpeg_quality` | `false`, `4`, `560`, `420`, `88` | `export_units.py` | 
| **`maps`** | `output_subdir`, `archive_source_gpx`, `sync_units_from_output`, `basemap`, `show_gnis_features`, `contour_source`, `contour_mode`, `contour_label_spacing_px`, `contour_max_labels`, `contour_color`, `contour_casing`, `contour_casing_opacity`, `contour_opacity`, `contour_max_density`, `tile_cache_dir`, `include_day_overview`, `include_elevation_profile`, `use_descriptions`, `parse_caption_directions`, `include_gps_status_pins`, `min_unit_span_mi`, `pin_cluster_px`, `width_px`, `height_px`, `dpi`, `jpeg_quality`, colors | `"_maps"`, `true`, `true`, `"Esri.TopoHybrid"`, `true`, `"3dep_dem"`, `"auto"`, `56`, `36`, `"#BAE6FD"`, `true`, `0.45`, `0.78`, `0.12`, `".cache/map_tiles"`, `true`, `true`, `true`, `true`, `false`, `0.35`, `28`, `1600x1200`, `150`, `90` | `export_maps.py` | 
| **`annotated_gpx`** | `enabled`, `include_full_day_track`, `include_unit_tracks`, `include_unit_waypoints`, `combine_trip_file` | `false`, `true`, `true`, `true`, `false` | `export_maps.py` | 
| **`photo_gpx`** | `mode`, `profile`, `elevation_source`, `output_dir`, `cache_dir`, `stop_radius_ft`, `min_dwell_sec`, `teleport_speed_mph`, `drive_speed_threshold_mph`, `drive_dist_threshold_mi`, `max_detour_ratio`, `snap_radius_hike_m`, `snap_radius_drive_m`, `include_gps_status_photos`, `include_stop_waypoints`, `timeline_max_accuracy_m`, `timeline_include_raw_signals`, `timeline_photo_priority_sec`, `timeline_use_activity_profiles`, `timeline_allow_photo_free_days`, `timeline_clip_to_photos_min` | `"breadcrumb"`, `"auto"`, `"auto"`, `"data/gpx"`, `".cache/ors_routes"`, `50.0`, `30.0`, `150.0`, `8.0`, `10.0`, `3.5`, `350`, `500`, `false`, `false` | `photos_to_gpx.py` | 
| **`google_drive`** | `default_sheet_title`, `default_drive_folder` | `null`, `null` | `gpx_to_excel.py` | 
| **`tagging`** | `sync_to_review`, `google_photos_warn_chars`, `iptc_max_bytes`, `instagram_story_max_chars` | `true`, `1000`, `2000`, `2200` | `media_metadata_tagger.py` | 
| **`alignment`** | `outlier_threshold_ft`, `gpx_gap_warn_min`, `max_outliers_per_track` | `100.0`, `15.0`, `10` | `check_alignment.py` | 

See the inline comments inside `config.yml` for detailed notes on every setting. You can also maintain separate YAML files per trip and pass `--config path/to/other_trip.yml` to any script.

## Usage

Run from the `cairn-log/` project root (every script accepts `--config <path>` to load an alternate YAML file):

### 0. Synthesize Daily GPX Tracks From Geotagged Photos (Optional — Trips Without Recorded GPX)

```
# Zero-key offline breadcrumb GPX for all discovered photo dates (writes into data/gpx/)
python photos_to_gpx.py --all

# Preview detected stops, inferred hike/drive legs, and existing-GPX conflicts (zero writes)
python photos_to_gpx.py --all --mode routed --dry-run

# Generate OpenRouteService routed GPX for specific days (auto-detects hike vs. drive legs)
python photos_to_gpx.py --day 1 2 --mode routed --profile auto

# Force road-trip driving mode with a custom title slug and embedded Stop 01..NN waypoints
python photos_to_gpx.py --all --mode routed --profile drive --title "utah-road-trip" --waypoints --force

# Fuse geotagged photos with an exported Google Maps Timeline JSON (auto-loads data/Timeline.json if present)
python photos_to_gpx.py --all --mode routed --timeline data/Timeline.json

# Clip Timeline to your photo window (+/- 30 min default, or custom minutes / explicit local window)
# (prevents overnight stays & long highway drives from stretching park maps/elevation profiles)
python photos_to_gpx.py --all --mode breadcrumb --clip-to-photos
python photos_to_gpx.py --all --mode routed --clip-to-photos 15
python photos_to_gpx.py --all --mode breadcrumb --time-window 08:30-16:30

# Run photo-only (ignore data/Timeline.json for a single run) or filter out rawSignals
python photos_to_gpx.py --all --no-timeline
python photos_to_gpx.py --all --mode routed --no-raw-signals --timeline-max-accuracy 50

# Re-run offline from locally cached ORS routes & 3DEP DEMs
python photos_to_gpx.py --all --mode routed --offline --force

```

> **Recorded-GPX Safeguard:** Writing into `data/gpx/` automatically skips any date that already has a recorded (non-`photo-*`) GPX file—or an existing generated `photo-YYYYMMDD-*.gpx`—unless `--force` is passed.

### 1. Verify Alignment Across All Days (Optional Pre-Flight Check)

```
python check_alignment.py

# Optional overrides
python check_alignment.py --config config.yml --gpx-dir data/gpx --photos-dir data/photos

```

Strictly read-only. Scans every daily folder in `paths.photos_dir` and every `.gpx` file in `paths.gpx_dir`, printing a cross-day summary table plus per-day diagnostics.

### 2. Preview or Export Story Units

```
# Preview planned story units and breakpoints without writing any files
python export_units.py --all --dry-run

# Run with default target (trip.default_days in config.yml; defaults to Day 1)
python export_units.py

# Export specific day(s) by 1-based trip day number or ISO date
python export_units.py --day 1
python export_units.py --day 2026-11-22
python export_units.py --day 2 3 4

# Export all discovered trip days
python export_units.py --all

# Generate contact sheets for a single run (contact_sheet.enabled defaults to false)
python export_units.py --day 1 --sheets

# Force-skip contact sheets even if contact_sheet.enabled is true in config.yml
python export_units.py --day 1 --no-sheets

# Regenerate manifest.md (and contact sheets if --sheets is set) without copying raw media
python export_units.py --day 1 --no-copy
python export_units.py --day 1 --no-copy --sheets

```

> **Idempotent per-day re-runs:** Re-exporting a day automatically removes stale `DayXX_YY/` subfolders and `_review/` artifacts for **that day only** before regenerating them, leaving other exported days and `_maps/` untouched. Because your master Markdown files live safely in `data/descriptions/`, simply re-run `media_metadata_tagger.py --day <N>` afterward to re-tag media and re-sync `DayXX_YY_descriptions.md` into `_review/`.

### 3. Convert GPX Tracks to Excel & Google Sheets

```
# Build output/gpx_tracks.xlsx AND upload/convert it to a Google Sheet
python gpx_to_excel.py

# Give the Google Sheet a custom title and place it in a Drive folder
python gpx_to_excel.py --sheet-title "Grand Canyon 2026 GPX Tracks" --drive-folder "cairn-log"

# Build the local Excel workbook only (skip Google Drive upload)
python gpx_to_excel.py --local-only

# Upload an existing output/gpx_tracks.xlsx without rebuilding from GPX
python gpx_to_excel.py --upload-only --sheet-title "Grand Canyon 2026 GPX Tracks"

# Omit the leading Summary tab (write only per-GPX track sheets)
python gpx_to_excel.py --no-summary

# Force creating a brand-new Google Sheet instead of updating a matching one in place
python gpx_to_excel.py --force-new

```

Additional CLI flags: `--config`, `--gpx-dir`, `--output`, `--drive-folder-id` (for uploading into an existing Drive folder created outside this script), `--sheet-id` (to overwrite a specific Sheet ID in place), `--credentials`, and `--token`.

### 4. Validate, Tag Exported Media & Sync Descriptions to `_review/`

```
# Dry-run validation only (checks counts, filenames & length limits without ExifTool)
python media_metadata_tagger.py --day 1 --dry-run

# Tag all story units for a day, copy DayXX_YY_descriptions.md to _review/, and verify read-back
python media_metadata_tagger.py --day 1 --verify
python media_metadata_tagger.py --day 2026-11-22 --verify

# Tag one or more specific story units
python media_metadata_tagger.py --unit Day01_01 Day01_02

# Tag every description file under data/descriptions/
python media_metadata_tagger.py --all

# Tag without copying validated .md files into output/<date>/_review/
python media_metadata_tagger.py --day 1 --no-copy-review

# Fail if any caption exceeds iptc_max_bytes or ## Story exceeds instagram_story_max_chars
python media_metadata_tagger.py --day 1 --strict

```

Additional CLI flags: `--config`, `--descriptions-dir`, `--output-dir`, and `--exiftool` (explicit path to `exiftool.exe`).

### 5. Render Annotated Topo Map Cards & Export onX Backcountry GPX

```
# Preview planned overview maps, zoomed unit maps, pin counts, and GPX exports
python export_maps.py --day 1 --gpx --dry-run

# Render Day 1 overview map + zoomed story-unit map cards (Esri Satellite + USGS Contours & GNIS)
python export_maps.py --day 1

# Render map cards AND per-day annotated GPX files for Days 1–4
python export_maps.py --day 1 2 3 4 --gpx

# Render all days + per-day GPX + one combined master output/trip_annotated.gpx for onX
python export_maps.py --all --gpx --combine-gpx

# Export annotated GPX files only (no matplotlib or tile downloads needed)
python export_maps.py --all --gpx-only --combine-gpx

# Spot-render specific story units with a different basemap preset
python export_maps.py --unit Day01_01 Day01_03 --basemap USGS.USTopo

# Re-render quickly from cached tiles without hitting the network
python export_maps.py --day 1 --offline

```

Additional CLI flags: `--config`, `--contours {auto,index,full,off}`, `--contour-source {3dep_dem,usgs_raster}`, `--contour-color <hex|original>`, `--no-features`, `--no-archive-gpx`, `--no-sync-output`, `--maps-only`, `--no-overview`, `--no-elevation`, and `--no-directions`.

## Scripts & Pipeline Architecture

### `photo_sources.py` & `data/photos/sources.yml` — External Photo Sources (Zero Duplication)

Instead of copying gigabytes of original photos and `.mp4` clips into `data/photos/`, place a single `data/photos/sources.yml` manifest listing your existing master photo directories on disk. All photo-reading scripts (`check_alignment.py`, `export_units.py`, `export_maps.py`, and `photos_to_gpx.py`) share `photo_sources.py` and read those folders **strictly non-destructively** (never modifying originals; keeping `/data/` in `.gitignore` so machine-specific paths never enter Git):

```
# data/photos/sources.yml
# Windows path tip: use unquoted paths, single quotes, or forward slashes (avoid "C:\Users\...")
recursive: false
exclude_dirs: [Edited, RAW, Rejects, Trash]
# date_range: ["2026-11-22", "2026-11-29"]  # Optional inclusive local-date filter

directories:
  - C:\Users\scott\Pictures\Personal\Android\2026\2026-11-22
  - C:\Users\scott\Pictures\Personal\Android\2026\2026-11-23
  # Or per-directory options:
  # - path: C:\Users\scott\Pictures\Personal\Camera\2026
  #   recursive: true
  #   exclude_dirs: [RAW]

```

* **Backward-compatible fallback:** If `data/photos/sources.yml` (or `sources.yaml`) is absent, every script automatically falls back to scanning local folders directly inside `data/photos/`.

* **Smart local-date bucketing:** External directories do not need to be one-folder-per-day or date-named; every file is bucketed by its true local capture date (`trip.timezone`), and midnight-rollover diagnostics only fire when a folder name actually parses as a calendar date.

* **Built-in safeguards:** Automatically deduplicates repeated or overlapping directory/file paths, fails loudly if any listed directory is missing/unmounted (e.g., an unplugged drive), and detects same-day filename collisions across multiple camera folders before `export_units.py` copies files into `output/`.

### `config.py` & `config.yml` — Shared Configuration Loader

* Deep-merges `config.yml` onto built-in defaults, warns on unrecognized keys, and validates numeric constraints up front.

* Resolves `trip.timezone` from either an IANA timezone name (via Python's stdlib `zoneinfo`, automatically handling Daylight Saving Time on future trips) or a fixed UTC offset (e.g., `"-07:00"`), with a built-in fallback for fixed-offset zones like `America/Phoenix` on Windows.

* Keeps shared settings (`telemetry.ele_smooth_window`, `telemetry.ele_deadband_ft`, `paths.*`, `media.*`, and `trip.timezone`) strictly synchronized across all six scripts.

### `photos_to_gpx.py` — Reverse Photo-to-GPX Synthesizer

Generates standard GPX 1.1 daily tracks in `data/gpx/` (`photo-YYYYMMDD-<mode>.gpx`) from geotagged photos when a trip has no recorded GPS track, allowing `export_units.py`, `gpx_to_excel.py`, `export_maps.py`, and `media_metadata_tagger.py` to run unchanged:

* **Global Local-Date Ingestion & Glitch Filtering:** Reuses `export_units.extract_media_item()` to fix UTC midnight rollover, drops isolated single-frame GPS teleports (`> photo_gpx.teleport_speed_mph`), and collapses colocated photo bursts within `photo_gpx.stop_radius_ft` into median-coordinate `PhotoStop` anchors preserving true Arrival and Departure dwell timestamps.

* **Breadcrumb Mode *(default, 100% offline & zero-key)*:** Emits strictly real photo timestamps (no synthetic intermediate points) and tags GPX metadata with `mode=breadcrumb` so `export_maps.py` renders point-to-point tracks with visually distinct dashed lines, vertex dots, and a `Photo Path (Breadcrumb)` legend label.

* **OpenRouteService Routed Mode (`--mode routed`):** Batches contiguous same-profile legs (up to 45 waypoints/call), caches every leg as JSON under `.cache/ors_routes/`, auto-selects `foot-hiking` vs. `driving-car` per leg on mixed days (`profile: "auto"`), retries slow scenic drives automatically, and degrades off-trail or wild-detour legs (`> max_detour_ratio`) gracefully to breadcrumb chords.

* **3-Tier Elevation & Monotonic Timestamps:** Backfills ground elevation via chunked USGS 3DEP 10m DEMs (`3dep`), OpenRouteService 3D elevation (`ors`), or EXIF altitude (`exif`). In routed mode, weights intermediate vertex timestamps by ORS road step durations (driving) or Tobler's Hiking Function slope pace (hiking) and enforces strict `+0.01 s` monotonic sub-second UTC timestamps.

* **Google Maps Timeline JSON Fusion (`google_timeline.py`):** Automatically loads `data/Timeline.json` (when present, or any path passed via `--timeline`) supporting Android on-device `Timeline.json`, iPhone `location-history.json`, and legacy Google Takeout (`Records.json` and monthly `Semantic Location History`). Filters out coarse/cell `rawSignals` (`> timeline_max_accuracy_m`), skips broad National-Park visits when photos or path breadcrumbs roam > 500 ft away, gives photo EXIF coordinates priority within `±timeline_photo_priority_sec`, supports trimming long travel days down to your park visit via `--clip-to-photos [MIN]` / `--time-window HH:MM-HH:MM` (or `photo_gpx.timeline_clip_to_photos_min`), and feeds Timeline `activity` travel modes (`WALKING`/`HIKING` vs. `IN_PASSENGER_VEHICLE`) into OpenRouteService's `auto` profile classifier.

### `check_alignment.py` — Multi-Day Alignment Diagnostic

Use this whenever you add a new trip, mix photos from multiple cameras/phones, or compare parallel GPX tracks (e.g., OnX Backcountry vs. GPS Logger) on the same day.

* **Automatic Date Matching:** Pairs each daily photo folder with all `.gpx` files whose trackpoints fall on that local date (`trip.timezone`).

* **Metadata Inventory:** Reports camera models, EXIF timezone offsets (`*` flags assumed offsets), missing GPS tags, read errors, and non-image files (such as `.mp4` clips).

* **Window & Spatial Accuracy:** Counts photos taken `BEFORE` / `INSIDE` / `AFTER` the GPX recording window, and compares embedded EXIF GPS against time-interpolated GPX coordinates (median/max spatial error in feet, nearest-point-on-track distance, and median EXIF vs. GPX elevation difference).

* **Clock / Timezone Shift Diagnostic:** Automatically tests `±1h` and `±2h` timestamp shifts whenever misalignment is detected, immediately catching a camera left on home time or DST.

* **Outlier & Gap Detection:** Lists spatial outliers (`> alignment.outlier_threshold_ft`) and flags long GPX recording pauses (`≥ alignment.gpx_gap_warn_min`).

### `export_units.py` — Story-Unit Exporter

#### 1. GPX Loading & Elevation Smoothing

Every `.gpx` file in `paths.gpx_dir` is parsed into chronologically sorted trackpoints (converting UTC timestamps to local time).

* **Cumulative Distance:** Calculated along the trail using 2D Haversine great-circle distances.

* **Smoothed Climb / Descent:** Raw GPS elevation contains small vertical bounce that inflates cumulative climb/descent totals. `export_units.py` applies a centered rolling average (`telemetry.ele_smooth_window`) followed by a hysteresis deadband (`telemetry.ele_deadband_ft`) before integrating uphill gain and downhill loss.

#### 2. Global Media Ingestion & Local-Date Re-Bucketing

All daily folders under `paths.photos_dir` are scanned together—even when exporting a single day—before filtering to your requested target day(s).

* **Supported Formats:** Configured under `media.image_exts` and `media.video_exts` (including `*_GPS Status.jpg` screenshots and `.mp4` clips).

* **Timestamp Extraction:**

  * *Photos:* EXIF `DateTimeOriginal` + `OffsetTimeOriginal` (falling back to `YYYYMMDD_HHMMSS` filenames).

  * *Videos:* Local `YYYYMMDD_HHMMSS` filenames first, then pure-Python MP4 `moov/mvhd` atom parsing, then filesystem `mtime`.

* **Midnight Rollover Fix:** Every file is bucketed by its true local date (`trip.timezone`). Late-night camp photos (e.g., 23:12–23:38 local time) that rolled into the next day's folder due to UTC timestamps are automatically folded back into the evening they were actually shot.

#### 3. GPX Synchronization & Phase Tagging

Each media item is matched by timestamp to its day's GPX track:

* `PRE` — Taken before GPX tracking started (anchored to mile `0.00` and starting elevation).

* `TRAIL` — Linearly interpolated between bracketing GPX trackpoints for exact coordinates, mileage, elevation, and cumulative climb/descent.

* `POST` — Taken after GPX tracking stopped (anchored to the day's final trail mileage and ending elevation).

* **Off-Site Detection:** For `PRE` / `POST` items, actual EXIF GPS coordinates are checked against the trailhead/camp anchor. Any unit ≥ `telemetry.off_site_threshold_mi` from the GPX endpoint (such as a post-hike drive or dinner) preserves its real EXIF coordinates and is flagged with `*` in `manifest.md` and on its contact sheet.

#### 4. Dynamic Programming (DP) Story-Unit Partitioning

Instead of slicing blindly every 24 photos or using greedy top-down splits, `partition_story_units_dp()` evaluates all valid partitions of a day simultaneously in O(N × 24) time to find the globally optimal grouping:

* **Hard Cap:** Every unit contains ≤ `story_units.max_items_per_unit` items (photos + videos combined).

* **Target Size:** Prefers cohesive units of 12–24 items while discouraging unnecessary fragmentation (`story_units.unit_base_cost`).

* **Boundary Rewards:** Rewards splitting at large elapsed time gaps, significant trail distance (or off-track EXIF GPS movement), and `PRE → TRAIL` / `TRAIL → POST` transitions.

* **Large-Gap Override:** Normal units have a floor of `story_units.min_unit_size`, but if a small set of `large_gap_min_unit_size`–5 items is isolated on both sides by a large gap (≥ `large_gap_min` or ≥ `large_gap_mi`)—such as a brief pre-dawn or late-night starlight shoot—it is preserved as its own standalone story unit.

* **Manual Split Overrides (`story_units.manual_splits`):** To lock in custom per-day boundaries deterministically (e.g., splitting a lunch break or scenic pullout from an adjacent hike), key a day by ISO date (`"2026-11-21"`, recommended) or 1-based day number in `config.yml` and list the starting filename of each story unit after Unit 01. When present, `export_units.py` bypasses DP for that day, raises an error on any typoed filename, and marks those breaks `[MANUAL]` in `manifest.md` so full `output/` rebuilds reproduce your exact splits.

#### 5. Day Manifest & Optional Contact Sheets

All review artifacts for a day are collected in `output/<YYYY-MM-DD>/_review/`:

* **Contact Sheets (`DayXX_YY_contact_sheet.jpg`, optional — disabled by default via `contact_sheet.enabled: false`; enable in `config.yml` or pass `--sheets`):**

  * 4-column grid of EXIF-oriented (`ImageOps.exif_transpose`) thumbnails on a dark slate background.

  * Preserves full aspect ratio (letterboxed rather than cropped) so vertical cliffs, panoramas, and `GPS Status` readouts stay intact.

  * Top banner summarizes unit ID, date, time span, item counts, phase, mileage, and elevation change.

  * Each tile is labeled `#01 | HH:MM | mi X.XX | ele` (plus `PRE`/`POST`, `[GPS]`, or `[VID]` tags) matching `manifest.md` 1-to-1.

  * `.mp4` videos render as high-contrast placeholder cards showing filename, timestamp, and trail mile so nothing is invisible during review.

* **Manifest (`manifest.md`):**

  * Day overview (GPX track window, total distance, elevation profile, smoothed gain/loss, midnight rollover count).

  * Compact summary table of all story units for the day.

  * Per-unit sections with start/mid/end coordinates, mileage from day start, elevation range, net/cumulative elevation change, optional nearest named waypoints, and a numbered file table (`#01`..`#NN`).

### `export_maps.py` — Annotated Topo Map Cards & onX Backcountry GPX Exporter

Reuses `export_units.build_trip_plan()` and `media_metadata_tagger.parse_description_file()` to render social-ready 2D maps and onX Backcountry GPX files into `output/<YYYY-MM-DD>/_maps/`—safely isolated from `_review/` and `DayXX_YY/`.

#### 1. Live Basemap Presets & Disk Caching (No API Keys, No GDAL)

* **`Esri.TopoHybrid` *(default)*:** Combines high-resolution **Esri World Imagery** (up to zoom 18—dramatically sharper on tightly zoomed story-unit maps than USGS's z16 imagery cap) with **Esri Reference Labels** (curved creek/park names) and **vector USGS 3DEP DEM contours** (`maps.contour_source: "3dep_dem"`, cached as 32-bit float TIFFs in `.cache/map_tiles/dem/` with automatic fallback to `usgs_raster` if unavailable). Contours render in crisp pale ice cyan (`maps.contour_color: "#BAE6FD"`) with dark `#0F172A` casing and adaptive intervals (20/100 ft on gentle benches, 40/200 ft on canyon slopes, index-only on steep cliff walls and wide overviews). Dynamic client-side contour labeling (`contour_label_spacing_px: 56`, `contour_max_labels: 36`) places upright, tangent-aligned elevation labels across index contours (repeating along long contours across wide frames) and fills in intermediate contours wherever open space allows—strictly avoiding photo badges, Start/Stop dots, GNIS/waypoint names, the active trail, and HUD corners.

* **Prominent Vector Feature Names (`maps.show_gnis_features: true`):** Queries USGS GNIS vector layers (`Landforms`, `Springs/Rapids/Falls`, `Streams`, and `Historical Cultural Points`) for each map's extent (cached as JSON in `.cache/map_tiles/gnis/`) and renders dark-haloed, category-styled labels (summits/buttes/points in bold white + peak triangle, springs/rapids/creeks in sky-blue italic, historic camps in warm cream) alongside `data/waypoints.csv`, strictly deconflicted against photo pin badges and HUD elements (disable per run with `--no-features`).

* **Additional Built-In Presets:** `USGS.Hybrid` (USGS `USGSImageryOnly` z16 + styled USGS 3DEP Contours; also aliased as `USGS.USImageryTopo`), `USGS.USTopo` (classic US Topo quads), `USGS.USImagery` (satellite only), `Esri.Hybrid` (Esri World Imagery + Boundaries & Places, no contours), and `OpenTopoMap` (worldwide topographic maps for non-US trips).

* **Local Tile Cache (`.cache/map_tiles/`):** Caches every downloaded tile and overlay on disk so re-rendering maps after color or layout tweaks takes seconds (and supports `--offline` re-renders).

#### 2. Full-Day Overview Map (`DayXX_overview_map.jpg`)

* Frames the full day's GPX route with each active story unit overlaid in alternating high-contrast colors.

* Places deconflicted numbered Start circles (`01`, `02`, ...), Stop diamonds, and square Camp markers for stationary `PRE`/`POST` units, plus optional named landmarks from `data/waypoints.csv` and GPX `<wpt>` tags.

* Pairs the map with a bottom full-day smoothed elevation profile showing color-matched shaded unit bands.

#### 3. Zoomed Story-Unit Maps (`DayXX_YY_map.jpg`)

* **Smart Framing & Output-Folder Sync (`maps.sync_units_from_output: true`):** Zooms tightly onto the unit's GPX slice and kept photo coordinates (enforcing `maps.min_unit_span_mi` so z15/z16 tiles stay sharp), displaying the muted full-day track beneath the bold active segment. Before `--unit` filtering, `export_maps.py` automatically discovers existing `output/<date>/DayXX_YY/` folders on disk and regroups that day's GPX-aligned media to match each folder's actual contents—seamlessly capturing manual folder splits, moved photos, and culled files even before you record them in `story_units.manual_splits` (pass `--no-sync-output` to force the raw `config.yml`/DP plan instead).

* **Screen-Space Pin Clustering, Start/Stop Clearance & Telemetry Filtering:** Groups colocated pins within `maps.pin_cluster_px` into compact badges (`3`, `4–7`, `4–6,9`), using purple fill whenever a cluster includes an `.mp4` clip. Displaces every numbered photo/video badge cleanly off the trail with crisp white leader lines—anchored to on-track blue/purple pin dots (and green Start / red Stop dots at unit endpoints)—so the active route, every photo location, and all yellow camera view wedges remain completely unobstructed. Excludes `*_GPS Status.jpg` screenshots from map pins by default while preserving original `manifest.md` `#NN` numbering on all remaining pins.

* **3-Tier Camera Direction Lookup & Merged FOV Wedges:**

  1. *Tier 1 (EXIF):* Reads native `EXIF:GPSImgDirection` when recorded by the camera.

  2. *Tier 2 (Captions):* When EXIF bearing is absent and `DayXX_YY_descriptions.md` exists, extracts explicit viewing-verb directions (e.g., *"looking NNW"*, *"facing east-southeast"*, *"panning from WNW to NNE"*) while ignoring proper nouns like *"South Rim"* or *"North Rim"*.

  3. *Tier 3 (Pin Only):* Plots a clean numbered badge with no wedge when neither source has a direction.

  * Bearings inside a clustered badge are angularly merged (combining nearby shots within `≤ 30°`, fanning distinct sightlines as translucent yellow wedges, or merging wide sweeps into a continuous arc / 360° halo).

* **Paired Full-Day Elevation Profile:** Highlights the zoomed unit's exact mileage span (or stationary camp pin) along the full day's climb/descent curve.

* **Distinct Photo-Breadcrumb Styling:** Whenever a GPX track carries `mode=breadcrumb` provenance from `photos_to_gpx.py`, `export_maps.py` automatically renders dashed point-to-point route chords, vertex stop dots, a dashed elevation profile labeled `Photo-Stop Elevation Profile (Point-to-Point)`, and a `Photo Path (Breadcrumb)` legend entry so readers immediately distinguish synthetic breadcrumbs from continuous recorded or routed tracks.

#### 4. Source GPX Archiving & Annotated GPX Exports for onX Backcountry

* **Automatic source GPX archiving (`maps.archive_source_gpx: true`):** Copies each exported day's original `.gpx` file from `data/gpx/` into `output/<YYYY-MM-DD>/_maps/` (preserving its original filename and timestamps via `shutil.copy2`), mirroring how `media_metadata_tagger.py` syncs descriptions into `_review/` so each day's `output/` folder is self-contained (disable per run with `--no-archive-gpx`).

* **`output/<YYYY-MM-DD>/_maps/DayXX_YYYY-MM-DD_annotated.gpx`** *(enable via `--gpx`, `--gpx-only`, or `annotated_gpx.enabled: true`)*:

  * Full-day unaltered context `<trk>`

  * One sliced selectable `<trk>` per active trail story unit (with linearly interpolated exact boundary points and unit titles from `data/descriptions/` when available) so you can recolor individual segments inside onX Backcountry for 3D terrain screenshots

  * `DayXX_YY Start` / `DayXX_YY End` `<wpt>` pins for active units, and a single merged `DayXX_YY Camp` pin for stationary camp/night units

* **`output/trip_annotated.gpx`** *(via `--combine-gpx` or `annotated_gpx.combine_trip_file: true`)*: Combines all selected days into one master GPX file so onX Backcountry groups the entire trip into a single folder on import.

### `gpx_to_excel.py` — GPX-to-Excel & Google Sheets Converter

Converts every `.gpx` file in `paths.gpx_dir` into a clean, multi-sheet Excel workbook (`paths.output_xlsx`) and pushes it directly into Google Drive as a native Google Sheet.

* **Built for AI & Google Sheets Ingestion:**

  * Every tab places headers strictly in **Row 1** with data starting in Row 2 (no merged title banners above Row 1), frozen at `A2` with AutoFilter enabled.

  * All metrics are written as **pre-computed numeric values** rather than uncached `openpyxl` formulas, ensuring Gemini sources and Google Sheets never encounter blank formula cells.

* **Workbook Tabs:**

  * **`Summary`** *(optional; omit with `--no-summary`)*: 26-column cross-day table with day number, date, sheet name, route title, point/segment counts, local time window, total/moving/stopped durations, rest percentage, 2D and 3D distances, elevation start/end/min/max/net, smoothed gain/loss, overall/moving speeds, and waypoint count.

  * **Per-GPX Track Sheets** (`D01_2026-11-22_<RouteSlug>`): Ordered chronologically with word-aligned, case-insensitively unique names capped at Excel's 31-character limit. Each sheet contains **21 per-trackpoint columns**: `Point_Index`, `Segment`, `Time_<TZ>`, `Time_UTC`, `Elapsed_Min`, `Step_Sec`, `Latitude`, `Longitude`, `Elevation_m`, `Elevation_ft`, `Smooth_Ele_ft`, `Step_Dist_2D_ft`, `Step_Dist_3D_ft`, `Cum_Dist_2D_mi`, `Cum_Dist_3D_mi`, `Net_Ele_Change_ft`, `Cum_Gain_ft`, `Cum_Loss_ft`, `Step_Speed_mph`, `Step_Grade_pct`, and `Moving`.

  * **`Waypoints`** *(auto-created only when any GPX includes `<wpt>` elements)*: Consolidated table of embedded GPX waypoints (`Source_GPX`, `Waypoint_Name`, `Latitude`, `Longitude`, `Elevation_m`, `Elevation_ft`, `Description`).

* **Metric Parity & Extra Telemetry:** Shares `telemetry.ele_smooth_window` and `telemetry.ele_deadband_ft` from `config.yml` with `export_units.py`, while adding 3D slope-adjusted distance, noise-filtered step grade % (skipping steps `< min_grade_step_ft`, clamped to `±max_abs_grade_pct`), and moving vs. rest classification (`≥ moving_min_speed_mph` and gap `≤ max_moving_gap_sec`).

* **In-Place Google Sheets Sync:** Uses Google Drive API v3 server-side conversion (`application/vnd.google-apps.spreadsheet`) under the least-privilege `drive.file` scope. Re-running updates an existing Google Sheet with the same title in place so its URL and any linked Gemini notebook source stay intact.

### `media_metadata_tagger.py` — Description Parser, Validator & Lossless Media Tagger

Reads one human-edited master Markdown file per story unit from `paths.descriptions_dir` (recommended layout: `data/descriptions/<YYYY-MM-DD>/DayXX_YY_descriptions.md`), losslessly injects each item's description, unit title, and tags into the exported copies under `paths.output_dir` via a single batched ExifTool `-json=` call per unit, and copies each validated Markdown file into `output/<YYYY-MM-DD>/_review/DayXX_YY_descriptions.md`.

#### 1. Story-Unit Markdown Schema

Each `.md` file uses YAML frontmatter followed by `## Story` (overall post narrative—**not** written to individual media files) and `## Media` (1-to-1 per-file captions). Master files are discovered recursively under `paths.descriptions_dir` and routed using frontmatter `unit` and `date` fields; synced `_review/` copies are always named canonically as `DayXX_YY_descriptions.md` to match `DayXX_YY_contact_sheet.jpg`:

```
---
unit: Day01_03
date: 2026-11-22
title: "Dripping Springs Junction, Sunset Alpenglow & Nightfall"
location: "Dripping Springs Junction to Santa Maria Spring, Hermit Trail, Grand Canyon National Park"
trail_mile: "1.79–2.37 mi"
elevation_ft: "5,108 → 4,856 ft (net -1,722 ft)"
time: "5:14 PM – 7:50 PM MST (2h 36m)"
expected_count: 19
tags:
- Grand Canyon
- Hermit Trail
- Dripping Springs
- Santa Maria Spring
- Day01_03
---

## Story

Overall Facebook/Instagram story narrative for this unit...

## Media

- **#01** (`20261122_171441.jpg`): Caption for this exact filename.
- **#02** (`20261122_171449.jpg`): Caption for this exact filename.

```

> **Note on `time`:** Frontmatter `time` (along with `location`, `trail_mile`, and `elevation_ft`) is parsed onto `StoryUnitDescription` for reporting and future publishing tools; it never overwrites individual files' EXIF capture timestamps (`DateTimeOriginal`).

#### 2. Filename-First Matching & Fail-Fast Pre-Flight Validation

Before ExifTool modifies a single file in a story unit, `validate_unit()` enforces:

* **Duplicate-unit protection:** Aborts cleanly if two `.md` files under `paths.descriptions_dir` declare the same `unit` ID.

* **Strict filename matching (order-independent):** Every `## Media` line is matched to disk strictly by its filename (`entry.filename.lower()`), never by Markdown bullet order, directory sort order, or `#NN` index numbers. Supports `*_GPS Status.jpg`, `.mp4` videos, and Samsung `(0)` burst filenames.

* **Exact count & 1-to-1 alignment:** Confirms the target `output/<date>/<unit>/` folder exists, item counts match across `expected_count`, `## Media`, and actual folder files, and there are no duplicates, missing files, extra untagged media files, or blank descriptions. Any error skips the entire unit with zero files modified or copied.

* **Length checks:** Warns above `tagging.google_photos_warn_chars`; warns (or errors with `--strict`) above `tagging.iptc_max_bytes` UTF-8 bytes per photo/video or above `tagging.instagram_story_max_chars` characters for `## Story`.

#### 3. Cross-App Metadata Mapping & `_review/` Sync

Executes ExifTool in UTF-8 batch mode with `-overwrite_original -P` (keeping folders clean and preserving original file modification timestamps):

* **JPEG (`.jpg`, `.jpeg`, including `*_GPS Status.jpg` screenshots):** Writes description to `XMP-dc:Description`, `IPTC:Caption-Abstract`, `EXIF:ImageDescription`, `EXIF:XPComment`, and `EXIF:XPSubject`; unit title to `XMP-dc:Title`, `IPTC:ObjectName`, and `EXIF:XPTitle`; tags to `XMP-dc:Subject`, `IPTC:Keywords`, and `EXIF:XPKeywords` (semicolon-delimited for Windows); plus `IPTC:CodedCharacterSet=UTF8`. *(Keep titles ≤ 64 characters to avoid legacy `IPTC:ObjectName` truncation warnings; full titles are always stored in `XMP-dc:Title` and `EXIF:XPTitle`.)*

* **MP4 / MOV / M4V videos:** Writes description to `XMP-dc:Description`, `QuickTime:Description`, `QuickTime:Comment`, `ItemList:Description`, and `ItemList:Comment`; unit title to `XMP-dc:Title`, `QuickTime:Title`, and `ItemList:Title`; tags to `XMP-dc:Subject` and `QuickTime:Keywords`.

* **PNG / TIFF / HEIC / HEIF / WebP:** Writes format-appropriate XMP, EXIF, PNG, and IPTC equivalents.

* **Automatic `_review/` sync:** When `tagging.sync_to_review` is `true` (default), copies each validated Markdown file to `output/<YYYY-MM-DD>/_review/DayXX_YY_descriptions.md` after tagging succeeds (disable per-run with `--no-copy-review`).

#### 4. Reusable Parser for Future Apps

`StoryUnitDescription`, `MediaEntry`, and `parse_description_file()` are cleanly decoupled from ExifTool so future scripts (such as `export_maps.py` or an Instagram, Facebook, or blog publisher) can import `media_metadata_tagger` directly to read each unit's frontmatter, `## Story` body, and `media_by_filename` lookup.

## Optional: Named Waypoints (`data/waypoints.csv`)

If you place a `data/waypoints.csv` file in `data/` (or point `paths.waypoints_csv` to one in `config.yml`, or include `<wpt>` tags in your GPX files), `export_units.py` automatically annotates every story unit in `manifest.md` with distances to the nearest named landmark at the unit's start and end, and `export_maps.py` plots visible landmarks on your map cards.

Expected CSV columns:

```
Latitude,Longitude,Waypoint_Name
36.060694,-112.212096,Hermit Trailhead
36.059978,-112.222060,Santa Maria Spring

```

## Suggested LLM Review Prompt

Once a day is exported, start an AI chat with `manifest.md` (plus your converted Google Sheet and any optional weather or trail-note logs attached as notebook/project sources), then upload full-resolution photos and videos **one story unit at a time** from `output/<YYYY-MM-DD>/DayXX_YY/`. For very high-volume days (~250+ items), split the day across two chats (attaching `manifest.md` to both) to keep visual recall sharp.

Copy, paste, and customize the bracketed placeholders below for your trip:

```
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
   `data/descriptions/[YYYY-MM-DD]/`, then stand by for the next story unit's files.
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
  derived from GPX coordinates, trail bearing, and sun angle—which also powers `export_maps.py` Tier 2 view wedges) and
  call out named landmarks (peaks, buttes, passes, ridges, drainages, formations). For **non-landscape shots**
  (portraits, wildlife/flora/rock macros, signs, camp scenes, artifact close-ups), focus on the subject—only include
  viewing direction or background landmarks if something noteworthy in the background wasn't already covered in another
  frame of that unit.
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

### Output Format (`media_metadata_tagger.py` Schema)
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
```

## Reusing for Future Trips

1. Place the new trip's `.gpx` tracks in `data/gpx/` and list the trip's master photo directories in `data/photos/sources.yml` (or copy folders directly into `data/photos/`).

2. Update **`config.yml`** in one place (`trip.timezone`, `trip.timezone_label`, `maps.basemap`, `google_drive.default_sheet_title`, and any paths or thresholds—or save a separate `trip_name.yml` and pass `--config trip_name.yml`).

3. Run `python check_alignment.py` to confirm photo timestamps, camera clocks, and GPX tracks align cleanly (and pick the cleanest track if multiple GPX files exist for a day).

4. Run `python gpx_to_excel.py` to generate the Excel workbook and upload/convert it into a Google Sheet for your notebook sources.

5. Run `python export_units.py --all --dry-run` to inspect the proposed story units and verify any midnight-rollover reassignments, then run `python export_units.py --all` to generate the subfolders and `_review/` bundles.

6. Draft and edit your master per-unit Markdown description files in `data/descriptions/<YYYY-MM-DD>/DayXX_YY_descriptions.md`, validate them with `python media_metadata_tagger.py --all --dry-run`, and embed metadata + sync review copies into `output/` with `python media_metadata_tagger.py --all --verify`.

7. Run `python export_maps.py --all` (or `--all --gpx --combine-gpx` if importing annotated tracks into onX Backcountry) to render full-day overview maps and zoomed-in story-unit map cards into `output/<YYYY-MM-DD>/_maps/`.