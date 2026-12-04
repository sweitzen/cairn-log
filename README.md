# cairn-log

A local Python pipeline that turns raw multi-day hiking photos, videos, and GPX tracks into organized, Facebook-ready **story units** (≤ 24 items per subfolder), complete with numbered contact sheets, a telemetry-rich Markdown manifest, and an AI-friendly Excel / Google Sheets GPX workbook for visual analysis and narrative drafting with an LLM.

`cairn-log` is **strictly non-destructive**: your original files in `data/photos/` and `data/gpx/` are never moved, renamed, or modified. All sorted subfolders, review artifacts, and spreadsheets are written under `output/`.

---

## How the Hybrid Workflow Works

1. **Pre-flight alignment check (`check_alignment.py`):** Verifies that your photo EXIF timestamps, timezone offsets, and GPS coordinates match your GPX tracks across all trip days—catching clock drift, DST mismatches, camera quirks, or GPX recording gaps before exporting.
2. **GPX-to-spreadsheet conversion (`gpx_to_excel.py`):** Converts verbose raw GPX XML files into a flat, multi-tab Excel workbook (`output/gpx_tracks.xlsx`) and optionally uploads/converts it directly into a native **Google Sheet** in your Google Drive so Gemini and notebook sources can read every trackpoint, mileage marker, and smoothed elevation metric cleanly.
3. **Deterministic story-unit export (`export_units.py`):** Handles the exact geospatial math—reading raw EXIF metadata, interpolating positions along your GPX tracks, smoothing elevation noise, partitioning each day into natural ≤ 24-item story units via dynamic programming, copying raw media into subfolders, and rendering numbered contact sheets plus a day-level `manifest.md`.
4. **Visual synthesis & storytelling (LLM):** You upload one day's lightweight `_review/` folder (`manifest.md` + a handful of contact sheets)—optionally alongside the converted Google Sheet as a notebook source—into an AI chat (such as Gemini) to identify landmarks, describe what you are looking at across frames, and draft Facebook story posts backed by exact trail mileage and elevation change from the start of the day.

---

## Project Directory Structure

### Scripts & Expected Inputs

```text
cairn-log/
├── README.md
├── requirements.txt                                 # Python package dependencies
├── check_alignment.py                               # Read-only EXIF vs. GPX diagnostic
├── export_units.py                                  # Story-unit exporter, sheets & manifest
├── gpx_to_excel.py                                  # GPX -> Excel & Google Sheets converter
├── credentials/                                     # Optional (keep in .gitignore!)
│   ├── client_secret.json                           # One-time OAuth Desktop JSON from Google Cloud
│   └── token.json                                   # Auto-generated & refreshed after first sign-in
└── data/
    ├── waypoints.csv                                # Optional: named route landmarks
    ├── gpx/
    │   ├── onx-20261122-hermit-rest-th-to-santa-maria-spring.gpx
    │   ├── onx-20261123-santa-maria-spring-to-hermit-creek-camp.gpx
    │   └── ...                                      # One (or more) GPX tracks per trip day
    └── photos/
        ├── 2026-11-22/                              # Daily folders of photos & .mp4 clips
        ├── 2026-11-23/
        └── ...
```

### Generated Outputs

```text
output/
├── gpx_tracks.xlsx                                  # Multi-tab Excel workbook of all GPX tracks
└── 2026-11-22/
    ├── _review/                                     # Day-level bundle for easy drag-and-drop
    │   ├── manifest.md                              # Day telemetry, unit stats & #01..#NN tables
    │   ├── Day01_01_contact_sheet.jpg               # Numbered thumbnail grid matching manifest
    │   ├── Day01_02_contact_sheet.jpg
    │   └── Day01_03_contact_sheet.jpg
    ├── Day01_01/                                    # Story unit 1 (copied photos & .mp4 videos)
    ├── Day01_02/                                    # Story unit 2
    └── Day01_03/                                    # Story unit 3

Google Drive -> <sheet_title>                        # Native multi-tab Google Sheet (via gpx_to_excel.py)
```

---

## Requirements & Setup

Requires **Python 3.10+**. Install all dependencies in your virtual environment (or PyCharm terminal) from `requirements.txt`:

```bash
pip install -r requirements.txt
```

If you only plan to run the local tools (skipping Google Drive upload / Google Sheets conversion), you can install just the core packages instead:

```bash
pip install gpxpy Pillow pillow-heif openpyxl
```

Dependencies listed in `requirements.txt`:

- `gpxpy` — Parses GPX tracks, timestamps, elevations, and embedded waypoints.
- `Pillow` — Reads photo EXIF metadata and renders contact sheets.
- `pillow-heif` — Optional; enables reading `.heic` / `.heif` images if present.
- `openpyxl` — Generates formatted multi-sheet `.xlsx` workbooks (`gpx_to_excel.py`).
- `google-api-python-client`, `google-auth-httplib2`, `google-auth-oauthlib` — Optional; required only when uploading/converting to Google Sheets (`--local-only` works without them).

### One-Time Google Cloud Setup (For Google Sheets Upload)

To let `gpx_to_excel.py` upload and convert `output/gpx_tracks.xlsx` directly into your Google account:

1. Open [Google Cloud Console](https://console.cloud.google.com/) and create (or select) a personal project (e.g., `cairn-log`).
2. Under **APIs & Services → Library**, enable the **Google Drive API**.
3. Under **APIs & Services → OAuth consent screen**, choose **External** (leave in **Testing** mode—no app verification required) and add your Google email under **Test users**.
4. Under **APIs & Services → Credentials → Create Credentials → OAuth client ID**, select **Desktop app**, and download the JSON file.
5. Save the file as `credentials/client_secret.json` inside `cairn-log/`, and add `credentials/` to your `.gitignore`.
6. On the first upload run, a browser window opens once to approve least-privilege `drive.file` access. The refreshable token is saved to `credentials/token.json` and renewed automatically on future runs.

---

## Usage

Run from the `cairn-log/` project root:

### 1. Verify Alignment Across All Days (Optional Pre-Flight Check)

```bash
python check_alignment.py
```

Strictly read-only. Scans every daily folder in `data/photos/` and every `.gpx` file in `data/gpx/`, printing a cross-day summary table plus per-day diagnostics.

### 2. Preview or Export Story Units

```bash
# Preview planned story units and breakpoints without writing any files
python export_units.py --all --dry-run

# Run with default target (DEFAULT_DAYS in export_units.py; defaults to Day 1)
python export_units.py

# Export specific day(s) by 1-based trip day number or ISO date
python export_units.py --day 1
python export_units.py --day 2026-11-22
python export_units.py --day 2 3 4

# Export all discovered trip days
python export_units.py --all

# Regenerate contact sheets and manifest.md only (skip copying raw photos/videos)
python export_units.py --day 1 --no-copy
```

> **Idempotent per-day re-runs:** Re-exporting a day automatically removes stale `DayXX_YY/` subfolders and `_review/` artifacts for **that day only** before regenerating them, leaving other exported days untouched.

### 3. Convert GPX Tracks to Excel & Google Sheets

```bash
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

Additional CLI flags: `--gpx-dir`, `--output`, `--drive-folder-id` (for uploading into an existing Drive folder created outside this script), `--sheet-id` (to overwrite a specific Sheet ID in place), `--credentials`, and `--token`.

---

## Scripts & Pipeline Architecture

### `check_alignment.py` — Multi-Day Alignment Diagnostic
Use this whenever you add a new trip, mix photos from multiple cameras/phones, or compare parallel GPX tracks (e.g., OnX Backcountry vs. GPS Logger) on the same day.
- **Automatic Date Matching:** Pairs each daily photo folder with all `.gpx` files whose trackpoints fall on that local date (`AZ_TZ`, UTC-7).
- **Metadata Inventory:** Reports camera models, EXIF timezone offsets (`*` flags assumed offsets), missing GPS tags, read errors, and non-image files (such as `.mp4` clips).
- **Window & Spatial Accuracy:** Counts photos taken `BEFORE` / `INSIDE` / `AFTER` the GPX recording window, and compares embedded EXIF GPS against time-interpolated GPX coordinates (median/max spatial error in feet, nearest-point-on-track distance, and median EXIF vs. GPX elevation difference).
- **Clock / Timezone Shift Diagnostic:** Automatically tests `±1h` and `±2h` timestamp shifts whenever misalignment is detected, immediately catching a camera left on home time or DST.
- **Outlier & Gap Detection:** Lists spatial outliers (`> 100 ft`) and flags long GPX recording pauses (`≥ 15 min`).

---

### `export_units.py` — Story-Unit Exporter

#### 1. GPX Loading & Elevation Smoothing
Every `.gpx` file in `data/gpx/` is parsed into chronologically sorted trackpoints (converting UTC timestamps to local time).
- **Cumulative Distance:** Calculated along the trail using 2D Haversine great-circle distances.
- **Smoothed Climb / Descent:** Raw GPS elevation contains small vertical bounce that inflates cumulative climb/descent totals. `export_units.py` applies a centered **5-point rolling average** followed by a **12 ft hysteresis deadband** before integrating uphill gain and downhill loss.

#### 2. Global Media Ingestion & Local-Date Re-Bucketing
All daily folders under `data/photos/` are scanned together—even when exporting a single day—before filtering to your requested target day(s).
- **Supported Formats:** Photos (`.jpg`, `.jpeg`, `.heic`, `.heif`, `.tif`, `.tiff`, `.webp`, `.png`, including `*_GPS Status.jpg` screenshots) and videos (`.mp4`, `.mov`, `.m4v`).
- **Timestamp Extraction:**
  - *Photos:* EXIF `DateTimeOriginal` + `OffsetTimeOriginal` (falling back to `YYYYMMDD_HHMMSS` filenames).
  - *Videos:* Local `YYYYMMDD_HHMMSS` filenames first, then pure-Python MP4 `moov/mvhd` atom parsing, then filesystem `mtime`.
- **Midnight Rollover Fix:** Every file is bucketed by its true local date (`AZ_TZ`, UTC-7). Late-night camp photos (e.g., 23:12–23:38 MST) that rolled into the next day's folder due to UTC timestamps are automatically folded back into the evening they were actually shot.

#### 3. GPX Synchronization & Phase Tagging
Each media item is matched by timestamp to its day's GPX track:
- `PRE` — Taken before GPX tracking started (anchored to mile `0.00` and starting elevation).
- `TRAIL` — Linearly interpolated between bracketing GPX trackpoints for exact coordinates, mileage, elevation, and cumulative climb/descent.
- `POST` — Taken after GPX tracking stopped (anchored to the day's final trail mileage and ending elevation).
- **Off-Site Detection:** For `PRE` / `POST` items, actual EXIF GPS coordinates are checked against the trailhead/camp anchor. Any unit ≥ 1.0 mile from the GPX endpoint (such as a post-hike drive or dinner) preserves its real EXIF coordinates and is flagged with `*` in `manifest.md` and on its contact sheet.

#### 4. Dynamic Programming (DP) Story-Unit Partitioning
Instead of slicing blindly every 24 photos or using greedy top-down splits, `partition_story_units_dp()` evaluates all valid partitions of a day simultaneously in O(N × 24) time to find the globally optimal grouping:
- **Hard Cap:** Every unit contains ≤ 24 items (photos + videos combined).
- **Target Size:** Prefers cohesive units of 12–24 items while discouraging unnecessary fragmentation (`UNIT_BASE_COST`).
- **Boundary Rewards:** Rewards splitting at large elapsed time gaps, significant trail distance (or off-track EXIF GPS movement), and `PRE → TRAIL` / `TRAIL → POST` transitions.
- **Large-Gap Override:** Normal units have a floor of 6 items, but if a small set of **3–5 items** is isolated on both sides by a large gap (≥ 90 minutes or ≥ 5 miles)—such as a brief pre-dawn or late-night starlight shoot—it is preserved as its own standalone story unit.

#### 5. Contact Sheets & Day Manifest
All review artifacts for a day are collected in `output/<YYYY-MM-DD>/_review/`:
- **Contact Sheets (`DayXX_YY_contact_sheet.jpg`):**
  - 4-column grid of EXIF-oriented (`ImageOps.exif_transpose`) thumbnails on a dark slate background.
  - Preserves full aspect ratio (letterboxed rather than cropped) so vertical cliffs, panoramas, and `GPS Status` readouts stay intact.
  - Top banner summarizes unit ID, date, time span, item counts, phase, mileage, and elevation change.
  - Each tile is labeled `#01 | HH:MM | mi X.XX | ele` (plus `PRE`/`POST`, `[GPS]`, or `[VID]` tags) matching `manifest.md` 1-to-1.
  - `.mp4` videos render as high-contrast placeholder cards showing filename, timestamp, and trail mile so nothing is invisible during review.
- **Manifest (`manifest.md`):**
  - Day overview (GPX track window, total distance, elevation profile, smoothed gain/loss, midnight rollover count).
  - Compact summary table of all story units for the day.
  - Per-unit sections with start/mid/end coordinates, mileage from day start, elevation range, net/cumulative elevation change, optional nearest named waypoints, and a numbered file table (`#01`..`#NN`).

---

### `gpx_to_excel.py` — GPX-to-Excel & Google Sheets Converter
Converts every `.gpx` file in `data/gpx/` into a clean, multi-sheet Excel workbook (`output/gpx_tracks.xlsx`) and pushes it directly into Google Drive as a native Google Sheet.

- **Built for AI & Google Sheets Ingestion:**
  - Every tab places headers strictly in **Row 1** with data starting in Row 2 (no merged title banners above Row 1), frozen at `A2` with AutoFilter enabled.
  - All metrics are written as **pre-computed numeric values** rather than uncached `openpyxl` formulas, ensuring Gemini sources and Google Sheets never encounter blank formula cells.
- **Workbook Tabs:**
  - **`Summary`** *(optional; omit with `--no-summary`)*: 26-column cross-day table with day number, date, sheet name, route title, point/segment counts, local time window, total/moving/stopped durations, rest percentage, 2D and 3D distances, elevation start/end/min/max/net, smoothed gain/loss, overall/moving speeds, and waypoint count.
  - **Per-GPX Track Sheets** (`D01_2026-11-22_<RouteSlug>`): Ordered chronologically with word-aligned, case-insensitively unique names capped at Excel's 31-character limit. Each sheet contains **21 per-trackpoint columns**: `Point_Index`, `Segment`, `Time_MST`, `Time_UTC`, `Elapsed_Min`, `Step_Sec`, `Latitude`, `Longitude`, `Elevation_m`, `Elevation_ft`, `Smooth_Ele_ft`, `Step_Dist_2D_ft`, `Step_Dist_3D_ft`, `Cum_Dist_2D_mi`, `Cum_Dist_3D_mi`, `Net_Ele_Change_ft`, `Cum_Gain_ft`, `Cum_Loss_ft`, `Step_Speed_mph`, `Step_Grade_pct`, and `Moving`.
  - **`Waypoints`** *(auto-created only when any GPX includes `<wpt>` elements)*: Consolidated table of embedded GPX waypoints (`Source_GPX`, `Waypoint_Name`, `Latitude`, `Longitude`, `Elevation_m`, `Elevation_ft`, `Description`).
- **Metric Parity & Extra Telemetry:** Matches `export_units.py`'s 2D Haversine mileage, 5-point rolling elevation smoother, and 12 ft hysteresis deadband, while adding 3D slope-adjusted distance, noise-filtered step grade % (skipping steps `< 15 ft`, clamped to `±100%`), and moving vs. rest classification (`≥ 0.25 mph` and gap `≤ 5 min`).
- **In-Place Google Sheets Sync:** Uses Google Drive API v3 server-side conversion (`application/vnd.google-apps.spreadsheet`) under the least-privilege `drive.file` scope. Re-running updates an existing Google Sheet with the same title in place so its URL and any linked Gemini notebook source stay intact.

---

## Optional: Named Waypoints (`data/waypoints.csv`)

If you place a `data/waypoints.csv` file in `data/` (or if your GPX files include `<wpt>` tags), `export_units.py` automatically annotates every story unit in `manifest.md` with distances to the nearest named landmark at the unit's start and end.

Expected CSV columns:

```csv
Latitude,Longitude,Waypoint_Name
36.060694,-112.212096,Hermit Trailhead
36.059978,-112.222060,Santa Maria Spring
```

---

## Key Configuration Knobs

### `export_units.py`

| Constant | Default | Purpose |
| :--- | :--- | :--- |
| `DEFAULT_DAYS` | `["1"]` | Day(s) exported when running `python export_units.py` with no flags (`None` = all days). |
| `REVIEW_SUBDIR` | `"_review"` | Subfolder inside `output/<date>/` for contact sheets & `manifest.md` (`""` = day root). |
| `AZ_TZ` | `UTC-7` | Local trip timezone (Arizona MST, no DST). Update in all three scripts for trips in other timezones. |
| `MAX_ITEMS_PER_UNIT` | `24` | Maximum photos + videos per story-unit subfolder. |
| `MIN_UNIT_SIZE` | `6` | Standard minimum unit size. |
| `LARGE_GAP_MIN` / `LARGE_GAP_MI` | `90.0` / `5.0` | Gap thresholds that permit smaller standalone units (`LARGE_GAP_MIN_UNIT_SIZE = 3`). |
| `UNIT_BASE_COST` | `10.5` | Higher values pack units closer to 24 items; lower values split more readily at breaks. |
| `ELE_SMOOTH_WINDOW` / `ELE_DEADBAND_FT` | `5` / `12.0` | Rolling-average window and deadband threshold for climb/descent smoothing. |
| `SHEET_COLS` / `CELL_IMG_W` / `CELL_IMG_H` | `4` / `560` / `420` | Contact sheet grid layout and thumbnail pixel dimensions. |

### `gpx_to_excel.py`

| Constant | Default | Purpose |
| :--- | :--- | :--- |
| `OUTPUT_XLSX` | `output/gpx_tracks.xlsx` | Default local Excel workbook destination. |
| `CREDENTIALS_PATH` / `TOKEN_PATH` | `credentials/client_secret.json` / `token.json` | OAuth 2.0 Desktop client secret and cached refreshable user token. |
| `DEFAULT_DRIVE_FOLDER` | `None` | Optional default Google Drive folder under My Drive (`None` = My Drive root). |
| `MOVING_MIN_SPEED_MPH` / `MAX_MOVING_GAP_SEC` | `0.25` / `300.0` | Speed floor and max gap used to separate moving time from stationary rest. |
| `MIN_GRADE_STEP_FT` / `MAX_ABS_GRADE_PCT` | `15.0` / `100.0` | Minimum step length for grade % reporting and outlier clamp ceiling. |

---

## Suggested LLM Review Prompt

Once a day is exported, drag `manifest.md` and the day's `*_contact_sheet.jpg` files from `output/<YYYY-MM-DD>/_review/` into your AI chat (with your converted Google Sheet attached as a notebook source if desired) and use a prompt like:

> Here are the contact sheets and `manifest.md` for Day X. For each story unit, describe where on trail we are, what we're looking at across the frames, our mileage and elevation change from the start of the day, and draft a Facebook post ready to pair with that subfolder.

---

## Reusing for Future Trips

1. Place the new trip's `.gpx` tracks in `data/gpx/` and daily photo/video folders in `data/photos/`.
2. Update the local timezone (`AZ_TZ` / `DEFAULT_TZ_OFFSET_HOURS`) in `check_alignment.py`, `export_units.py`, and `gpx_to_excel.py` if the trip takes place outside Arizona MST (UTC-7).
3. Run `python check_alignment.py` to confirm photo timestamps, camera clocks, and GPX tracks align cleanly (and pick the cleanest track if multiple GPX files exist for a day).
4. Run `python gpx_to_excel.py --sheet-title "<Trip Name> GPX Tracks"` to generate the Excel workbook and upload/convert it into a Google Sheet for your notebook sources.
5. Run `python export_units.py --all --dry-run` to inspect the proposed story units and verify any midnight-rollover reassignments.
6. Run `python export_units.py --all` to generate the subfolders and `_review/` bundles.