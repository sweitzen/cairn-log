# cairn-log CLI Reference

All pipeline stages run through the unified `cairn` executable (`python cairn.py <command>` or `cairn <command>` after `pip install -e .`). Individual `pipeline/*.py` modules are pure stage orchestrators and do not expose standalone `python -m` CLIs.

## Normalized Flag Conventions

- **Global Selection:** `--config <path>` and `--trip <slug-or-path>` work either before or after the subcommand name.
- **Trip Workspace Requirement:** Trip-scoped commands require an active trip under `trips/<slug>/` (auto-selected when exactly one trip exists, or selected via `--trip`). Global commands (`init`, `status`, `ingest`, `clean-cache`) run with `require_trip=False`.
- **Output Paths:** `--out` always names a single output file; `--out-dir` always names an output directory.
- **Input Overrides:** `--photos-dir`, `--gpx-dir`, `--descriptions-dir`, `--fuel-log`, and `--source` use uniform names across all commands.
- **Boolean Feature Toggles:** Paired `--<feature>` / `--no-<feature>` switches use Python's `argparse.BooleanOptionalAction` so any config default can be overridden in either direction.

## Global Flags

| Flag | Description |
| :--- | :--- |
| `--version` | Print the `cairn-log` package version and exit. |
| `--config` | Override path to the root project `config.yml`. |
| `--trip` | Select active trip slug under `trips/<slug>/` or pass an explicit trip directory path. |

## Subcommands

### `cairn init`

**Scope:** Global (trip optional)

| Flag | Description |
| :--- | :--- |
| `--config` | Override path to the root project `config.yml`. |
| `--trip` | Select active trip slug under `trips/<slug>/` or pass an explicit trip directory path. |
| `--title` | Human-readable title applied to starter `trip.yml` or uploaded Google Sheet. |
| `--timezone` | IANA timezone identifier for local day slicing (default: `UTC`). |
| `--start-date` | Inclusive `YYYY-MM-DD` start date written to starter `sources.yml`. |
| `--end-date` | Inclusive `YYYY-MM-DD` end date written to starter `sources.yml`. |
| `--source-folder` | External camera/media directory added to starter `sources.yml` (repeatable). |
| `--trips-dir` | Override parent directory containing trip workspaces (default: `trips/`). |
| `--force` | Allow non-destructive populate on `init`, re-ingest cached SHA-256 on `ingest`, synthesize over recorded GPX on `synth`, rebuild unit folders on `units`, or re-encode WebP media on `journal`. |
| `--overwrite` | Replace existing `trip.yml`, `sources.yml`, `fuel_log.yml`, and `field_notes.md` during `cairn init`. |

### `cairn status`

**Scope:** Global (trip optional)

| Flag | Description |
| :--- | :--- |
| `--config` | Override path to the root project `config.yml`. |
| `--trip` | Select active trip slug under `trips/<slug>/` or pass an explicit trip directory path. |
| `--trips-dir` | Override parent directory containing trip workspaces (default: `trips/`). |

### `cairn ingest`

**Scope:** Global (trip optional)

| Flag | Description |
| :--- | :--- |
| `--config` | Override path to the root project `config.yml`. |
| `--trip` | Select active trip slug under `trips/<slug>/` or pass an explicit trip directory path. |
| `--device` | Explicit sensor/source identifier override for single-device CSV or `.fit` ingestion. |
| `--tz-window` | Travel timezone window `START..END=IANA_TZ` for naive-clock sensor CSVs (repeatable). |
| `--timeline` | Path to Google Maps `Timeline.json` / `location-history.json` / `Records.json`. |
| `--timeline-tz` | Enable automatic travel timezone window extraction from Timeline JSON during `ingest`. |
| `--no-timeline-tz` | Disable automatic travel timezone window extraction from Timeline JSON. |
| `--export-gpx-dir` | Export GPS-bearing Garmin `.fit` activities as GPX 1.1 files into this directory. |
| `--delete-weather-device` | Delete all `weather_samples` rows for `DEVICE_ID` from `shared/telemetry.sqlite`. |
| `--force` | Allow non-destructive populate on `init`, re-ingest cached SHA-256 on `ingest`, synthesize over recorded GPX on `synth`, rebuild unit folders on `units`, or re-encode WebP media on `journal`. |
| `--dry-run` | Simulate execution and print planned changes without modifying SQLite, disk slices, caches, or XMP tags. |

### `cairn archive`

**Scope:** Trip-scoped

| Flag | Description |
| :--- | :--- |
| `--config` | Override path to the root project `config.yml`. |
| `--trip` | Select active trip slug under `trips/<slug>/` or pass an explicit trip directory path. |
| `--weather` | Include weather telemetry slice, Excel tabs, `manifest.md` block, or web journal rollups. |
| `--no-weather` | Omit weather telemetry from the target command output. |
| `--biometrics` | Include biometrics telemetry slice, Excel tabs, `manifest.md` block, or opt-in web journal rollups. |
| `--no-biometrics` | Omit biometrics telemetry from the target command output. |
| `--energy` | Include Looney LCDA energy snapshot, Excel tabs, `manifest.md` block, or opt-in web journal rollups. |
| `--no-energy` | Omit metabolic energy & pack-weight telemetry from the target command output. |
| `--lock` | Write workstation-path-free `trips/<slug>/trip.lock.yml` during `cairn archive`. |
| `--no-lock` | Skip writing `trip.lock.yml` during `cairn archive`. |
| `--dry-run` | Simulate execution and print planned changes without modifying SQLite, disk slices, caches, or XMP tags. |

### `cairn synth`

**Scope:** Trip-scoped

| Flag | Description |
| :--- | :--- |
| `--config` | Override path to the root project `config.yml`. |
| `--trip` | Select active trip slug under `trips/<slug>/` or pass an explicit trip directory path. |
| `--photos-dir` | Override photo directory or `sources.yml` manifest path. |
| `--out-dir` | Explicit output directory path (`gpx/`, `output/`, `output/_journal/`, etc.). |
| `--day` | Filter execution to one or more 1-based day numbers (`1`, `Day02`) or `YYYY-MM-DD` dates. |
| `--all` | Process all discovered trip days (`synth`, `check`, `units`, `sync-splits`, `tag`, `maps`, `journal`), all named scenarios (`energy scenario`), or all cache categories (`clean-cache`). |
| `--timeline` | Path to Google Maps `Timeline.json` / `location-history.json` / `Records.json`. |
| `--api-key` | OpenRouteService v2 API key override for `cairn synth`. |
| `--mode` | GPX synthesis mode: `breadcrumb` (straight stop-to-stop) or `routed` (OpenRouteService v2). |
| `--profile` | GPX routing profile override: `auto`, `hike`, or `drive`. |
| `--raw-signals` | Include Google Timeline `rawSignals` GPS breadcrumbs / vehicle screening. |
| `--no-raw-signals` | Ignore Google Timeline `rawSignals` records. |
| `--offline` | Disable live HTTP requests (use cached tiles/DEM/GNIS/ORS data and offline coordinate graticules). |
| `--force` | Allow non-destructive populate on `init`, re-ingest cached SHA-256 on `ingest`, synthesize over recorded GPX on `synth`, rebuild unit folders on `units`, or re-encode WebP media on `journal`. |

### `cairn check`

**Scope:** Trip-scoped

| Flag | Description |
| :--- | :--- |
| `--config` | Override path to the root project `config.yml`. |
| `--trip` | Select active trip slug under `trips/<slug>/` or pass an explicit trip directory path. |
| `--photos-dir` | Override photo directory or `sources.yml` manifest path. |
| `--gpx-dir` | Override trip `gpx/` directory. |
| `--out` | Explicit output file path (`.md`, `.xlsx`, etc.). |
| `--day` | Filter execution to one or more 1-based day numbers (`1`, `Day02`) or `YYYY-MM-DD` dates. |
| `--all` | Process all discovered trip days (`synth`, `check`, `units`, `sync-splits`, `tag`, `maps`, `journal`), all named scenarios (`energy scenario`), or all cache categories (`clean-cache`). |
| `--outlier-ft` | Spatial distance threshold in feet for flagging photo-to-GPX outliers in `cairn check`. |

### `cairn excel`

**Scope:** Trip-scoped

| Flag | Description |
| :--- | :--- |
| `--config` | Override path to the root project `config.yml`. |
| `--trip` | Select active trip slug under `trips/<slug>/` or pass an explicit trip directory path. |
| `--gpx-dir` | Override trip `gpx/` directory. |
| `--out` | Explicit output file path (`.md`, `.xlsx`, etc.). |
| `--waypoints` | Optional `waypoints.csv` file path for `cairn excel`. |
| `--weather` | Include weather telemetry slice, Excel tabs, `manifest.md` block, or web journal rollups. |
| `--no-weather` | Omit weather telemetry from the target command output. |
| `--biometrics` | Include biometrics telemetry slice, Excel tabs, `manifest.md` block, or opt-in web journal rollups. |
| `--no-biometrics` | Omit biometrics telemetry from the target command output. |
| `--energy` | Include Looney LCDA energy snapshot, Excel tabs, `manifest.md` block, or opt-in web journal rollups. |
| `--no-energy` | Omit metabolic energy & pack-weight telemetry from the target command output. |
| `--upload` | Upload the generated `.xlsx` workbook to Google Drive as a Google Sheet (off by default). |
| `--upload-only` | Upload an existing `.xlsx` workbook to Google Drive without rebuilding it locally. |
| `--title` | Human-readable title applied to starter `trip.yml` or uploaded Google Sheet. |
| `--folder-id` | Destination Google Drive folder ID for `cairn excel --upload`. |

### `cairn weather`

**Scope:** Trip-scoped

| Flag | Description |
| :--- | :--- |
| `--config` | Override path to the root project `config.yml`. |
| `--trip` | Select active trip slug under `trips/<slug>/` or pass an explicit trip directory path. |
| `--gpx-dir` | Override trip `gpx/` directory. |
| `--out` | Explicit output file path (`.md`, `.xlsx`, etc.). |
| `--csv-out` | Export regular-grid wide telemetry CSV to this file path. |
| `--chart-out` | Explicit PNG chart output file path. |
| `--chart` | Enable Matplotlib PNG chart generation. |
| `--no-chart` | Disable Matplotlib PNG chart generation. |
| `--archive-slice` | Snapshot standalone tall UTC CSV slice or `energy/resolved_energy.yml` into `trips/<slug>/`. |
| `--no-archive-slice` | Skip updating standalone archival slice files under `trips/<slug>/`. |

### `cairn biometrics`

**Scope:** Trip-scoped

| Flag | Description |
| :--- | :--- |
| `--config` | Override path to the root project `config.yml`. |
| `--trip` | Select active trip slug under `trips/<slug>/` or pass an explicit trip directory path. |
| `--gpx-dir` | Override trip `gpx/` directory. |
| `--out` | Explicit output file path (`.md`, `.xlsx`, etc.). |
| `--csv-out` | Export regular-grid wide telemetry CSV to this file path. |
| `--freq` | Resampling grid interval for `cairn biometrics --csv-out` (default: `5min`). |
| `--chart-out` | Explicit PNG chart output file path. |
| `--chart` | Enable Matplotlib PNG chart generation. |
| `--no-chart` | Disable Matplotlib PNG chart generation. |
| `--raw-signals` | Include Google Timeline `rawSignals` GPS breadcrumbs / vehicle screening. |
| `--no-raw-signals` | Ignore Google Timeline `rawSignals` records. |
| `--archive-slice` | Snapshot standalone tall UTC CSV slice or `energy/resolved_energy.yml` into `trips/<slug>/`. |
| `--no-archive-slice` | Skip updating standalone archival slice files under `trips/<slug>/`. |

### `cairn energy`

**Scope:** Trip-scoped

| Flag | Description |
| :--- | :--- |
| `--config` | Override path to the root project `config.yml`. |
| `--trip` | Select active trip slug under `trips/<slug>/` or pass an explicit trip directory path. |
| `--gpx-dir` | Override trip `gpx/` directory. |
| `--fuel-log` | Override trip `fuel_log.yml` ration and pack ledger path. |
| `--out` | Explicit output file path (`.md`, `.xlsx`, etc.). |
| `--csv-out` | Export regular-grid wide telemetry CSV to this file path. |
| `--chart-out` | Explicit PNG chart output file path. |
| `--chart` | Enable Matplotlib PNG chart generation. |
| `--no-chart` | Disable Matplotlib PNG chart generation. |
| `--tef` | Include Thermic Effect of Food (`tef_fraction`, default 10%) in TDEE calculations. |
| `--no-tef` | Exclude Thermic Effect of Food from TDEE calculations. |
| `--archive-slice` | Snapshot standalone tall UTC CSV slice or `energy/resolved_energy.yml` into `trips/<slug>/`. |
| `--no-archive-slice` | Skip updating standalone archival slice files under `trips/<slug>/`. |

#### `cairn energy scenario`

| Flag | Description |
| :--- | :--- |
| `--name` | Named scenario key from `fuel_log.yml` to include in `cairn energy scenario` (repeatable). |
| `--all` | Process all discovered trip days (`synth`, `check`, `units`, `sync-splits`, `tag`, `maps`, `journal`), all named scenarios (`energy scenario`), or all cache categories (`clean-cache`). |
| `--pack-weight-lb` | Counterfactual dry base pack weight override in pounds. |
| `--pack-delta-lb` | Additive delta in pounds applied to dry base pack weight. |
| `--body-weight-lb` | Counterfactual athlete body weight override in pounds. |
| `--terrain-factor` | Counterfactual Pandolf / Looney LCDA surface terrain factor (`eta`). |
| `--intake-scale` | Multiplicative scale factor applied to daily ration calorie and mass intake. |
| `--water-carry-l` | Counterfactual initial carried water volume in liters. |
| `--label` | Custom display label for an ad-hoc CLI counterfactual scenario. |
| `--fuel-log` | Override trip `fuel_log.yml` ration and pack ledger path. |
| `--tef` | Include Thermic Effect of Food (`tef_fraction`, default 10%) in TDEE calculations. |
| `--no-tef` | Exclude Thermic Effect of Food from TDEE calculations. |
| `--out` | Explicit output file path (`.md`, `.xlsx`, etc.). |
| `--chart-out` | Explicit PNG chart output file path. |
| `--chart` | Enable Matplotlib PNG chart generation. |
| `--no-chart` | Disable Matplotlib PNG chart generation. |

#### `cairn energy sweep`

| Flag | Description |
| :--- | :--- |
| `--param` | 1-D sensitivity sweep specification `PARAM=START:STOP:STEP` (e.g. `pack_delta_lb=-10:15:5`). |
| `--fuel-log` | Override trip `fuel_log.yml` ration and pack ledger path. |
| `--tef` | Include Thermic Effect of Food (`tef_fraction`, default 10%) in TDEE calculations. |
| `--no-tef` | Exclude Thermic Effect of Food from TDEE calculations. |
| `--out` | Explicit output file path (`.md`, `.xlsx`, etc.). |
| `--chart-out` | Explicit PNG chart output file path. |
| `--chart` | Enable Matplotlib PNG chart generation. |
| `--no-chart` | Disable Matplotlib PNG chart generation. |

### `cairn units`

**Scope:** Trip-scoped

| Flag | Description |
| :--- | :--- |
| `--config` | Override path to the root project `config.yml`. |
| `--trip` | Select active trip slug under `trips/<slug>/` or pass an explicit trip directory path. |
| `--day` | Filter execution to one or more 1-based day numbers (`1`, `Day02`) or `YYYY-MM-DD` dates. |
| `--all` | Process all discovered trip days (`synth`, `check`, `units`, `sync-splits`, `tag`, `maps`, `journal`), all named scenarios (`energy scenario`), or all cache categories (`clean-cache`). |
| `--photos-dir` | Override photo directory or `sources.yml` manifest path. |
| `--gpx-dir` | Override trip `gpx/` directory. |
| `--out-dir` | Explicit output directory path (`gpx/`, `output/`, `output/_journal/`, etc.). |
| `--out` | Explicit output file path (`.md`, `.xlsx`, etc.). |
| `--sheets` | Render Pillow thumbnail contact sheet JPEGs (`DayXX_YY_sheet.jpg`). |
| `--no-sheets` | Skip rendering thumbnail contact sheet JPEGs. |
| `--weather` | Include weather telemetry slice, Excel tabs, `manifest.md` block, or web journal rollups. |
| `--no-weather` | Omit weather telemetry from the target command output. |
| `--biometrics` | Include biometrics telemetry slice, Excel tabs, `manifest.md` block, or opt-in web journal rollups. |
| `--no-biometrics` | Omit biometrics telemetry from the target command output. |
| `--energy` | Include Looney LCDA energy snapshot, Excel tabs, `manifest.md` block, or opt-in web journal rollups. |
| `--no-energy` | Omit metabolic energy & pack-weight telemetry from the target command output. |
| `--notes` | Include structured `field_notes.md` entries in `manifest.md` or web journal output. |
| `--no-notes` | Omit `field_notes.md` entries. |
| `--private-notes` | Include `[private]`-tagged field notes in `manifest.md` or web journal output. |
| `--no-private-notes` | Strip `[private]`-tagged field notes (default). |
| `--copy-review` | Copy authored `DayXX_YY_description.md` files into `output/<date>/_review/`. |
| `--no-copy-review` | Do not copy description Markdown files into `_review/`. |
| `--summary-input` | Compile `output/_bundles/trip_summary_input.md` synthesis context across all days and exit. |
| `--force` | Allow non-destructive populate on `init`, re-ingest cached SHA-256 on `ingest`, synthesize over recorded GPX on `synth`, rebuild unit folders on `units`, or re-encode WebP media on `journal`. |

### `cairn sync-splits`

**Scope:** Trip-scoped

| Flag | Description |
| :--- | :--- |
| `--config` | Override path to the root project `config.yml`. |
| `--trip` | Select active trip slug under `trips/<slug>/` or pass an explicit trip directory path. |
| `--day` | Filter execution to one or more 1-based day numbers (`1`, `Day02`) or `YYYY-MM-DD` dates. |
| `--all` | Process all discovered trip days (`synth`, `check`, `units`, `sync-splits`, `tag`, `maps`, `journal`), all named scenarios (`energy scenario`), or all cache categories (`clean-cache`). |
| `--out-dir` | Explicit output directory path (`gpx/`, `output/`, `output/_journal/`, etc.). |
| `--sheets` | Render Pillow thumbnail contact sheet JPEGs (`DayXX_YY_sheet.jpg`). |
| `--no-sheets` | Skip rendering thumbnail contact sheet JPEGs. |
| `--weather` | Include weather telemetry slice, Excel tabs, `manifest.md` block, or web journal rollups. |
| `--no-weather` | Omit weather telemetry from the target command output. |
| `--biometrics` | Include biometrics telemetry slice, Excel tabs, `manifest.md` block, or opt-in web journal rollups. |
| `--no-biometrics` | Omit biometrics telemetry from the target command output. |
| `--energy` | Include Looney LCDA energy snapshot, Excel tabs, `manifest.md` block, or opt-in web journal rollups. |
| `--no-energy` | Omit metabolic energy & pack-weight telemetry from the target command output. |
| `--notes` | Include structured `field_notes.md` entries in `manifest.md` or web journal output. |
| `--no-notes` | Omit `field_notes.md` entries. |
| `--private-notes` | Include `[private]`-tagged field notes in `manifest.md` or web journal output. |
| `--no-private-notes` | Strip `[private]`-tagged field notes (default). |

### `cairn bundle`

**Scope:** Trip-scoped

| Flag | Description |
| :--- | :--- |
| `--config` | Override path to the root project `config.yml`. |
| `--trip` | Select active trip slug under `trips/<slug>/` or pass an explicit trip directory path. |
| `--descriptions-dir` | Override trip `descriptions/` directory. |
| `--out` | Explicit output file path (`.md`, `.xlsx`, etc.). |
| `--summaries` | Target `trip_summary.md` and `DayXX_summary.md` instead of `DayXX_YY_description.md` in `bundle`/`unbundle`. |

### `cairn unbundle`

**Scope:** Trip-scoped

| Flag | Description |
| :--- | :--- |
| `--config` | Override path to the root project `config.yml`. |
| `--trip` | Select active trip slug under `trips/<slug>/` or pass an explicit trip directory path. |
| `--source` | Input combined Markdown bundle file to unpack during `cairn unbundle`. |
| `--descriptions-dir` | Override trip `descriptions/` directory. |
| `--summaries` | Target `trip_summary.md` and `DayXX_summary.md` instead of `DayXX_YY_description.md` in `bundle`/`unbundle`. |
| `--dry-run` | Simulate execution and print planned changes without modifying SQLite, disk slices, caches, or XMP tags. |

### `cairn tag`

**Scope:** Trip-scoped

| Flag | Description |
| :--- | :--- |
| `--config` | Override path to the root project `config.yml`. |
| `--trip` | Select active trip slug under `trips/<slug>/` or pass an explicit trip directory path. |
| `--day` | Filter execution to one or more 1-based day numbers (`1`, `Day02`) or `YYYY-MM-DD` dates. |
| `--all` | Process all discovered trip days (`synth`, `check`, `units`, `sync-splits`, `tag`, `maps`, `journal`), all named scenarios (`energy scenario`), or all cache categories (`clean-cache`). |
| `--unit` | Filter `tag` or `maps` to specific Story Unit IDs (e.g. `Day01_02`). |
| `--descriptions-dir` | Override trip `descriptions/` directory. |
| `--out-dir` | Explicit output directory path (`gpx/`, `output/`, `output/_journal/`, etc.). |
| `--exiftool` | Explicit path to the `exiftool` binary for `cairn tag`. |
| `--copy-review` | Copy authored `DayXX_YY_description.md` files into `output/<date>/_review/`. |
| `--no-copy-review` | Do not copy description Markdown files into `_review/`. |
| `--tag-overview-maps` | Embed `DayXX_summary.md` narratives into `DayXX_overview_map.jpg` files. |
| `--no-tag-overview-maps` | Skip tagging `DayXX_overview_map.jpg` files. |
| `--write-title` | Write `XMP-dc:Title` / `IPTC:ObjectName` headers during `cairn tag`. |
| `--no-write-title` | Omit title fields during `cairn tag`. |
| `--write-tags` | Write `XMP-dc:Subject` / `IPTC:Keywords` tag lists during `cairn tag`. |
| `--no-write-tags` | Omit keyword/subject tag lists during `cairn tag`. |
| `--verify` | Read back written XMP metadata via ExifTool to verify UTF-8 round-trip integrity. |
| `--no-verify` | Skip post-write ExifTool XMP readback verification. |
| `--validate-only` | Validate caption byte/character caps and disk filename parity without invoking ExifTool. |
| `--dry-run` | Simulate execution and print planned changes without modifying SQLite, disk slices, caches, or XMP tags. |

### `cairn maps`

**Scope:** Trip-scoped

| Flag | Description |
| :--- | :--- |
| `--config` | Override path to the root project `config.yml`. |
| `--trip` | Select active trip slug under `trips/<slug>/` or pass an explicit trip directory path. |
| `--day` | Filter execution to one or more 1-based day numbers (`1`, `Day02`) or `YYYY-MM-DD` dates. |
| `--all` | Process all discovered trip days (`synth`, `check`, `units`, `sync-splits`, `tag`, `maps`, `journal`), all named scenarios (`energy scenario`), or all cache categories (`clean-cache`). |
| `--unit` | Filter `tag` or `maps` to specific Story Unit IDs (e.g. `Day01_02`). |
| `--out-dir` | Explicit output directory path (`gpx/`, `output/`, `output/_journal/`, etc.). |
| `--basemap` | Basemap preset override (`usgs_imagery_topo`, `usgs_topo`, `esri_hybrid`, `opentopo`, `offline_grid` for `maps`; `Esri.Hybrid`, `USGS.USTopo`, `USGS.USImagery`, `OpenTopoMap`, `Offline.Grid` for `journal`). |
| `--contour-mode` | 3DEP DEM contour density mode for `cairn maps` (`auto`, `index`, `full`, `off`). |
| `--overview` | Render daily `DayXX_overview_map.jpg` route overview cards. |
| `--no-overview` | Skip daily `DayXX_overview_map.jpg` route overview cards. |
| `--elevation-profile` | Include the lower elevation profile panel on static map cards. |
| `--no-elevation-profile` | Render map-only cards without the lower elevation profile strip. |
| `--directions` | Parse natural-language compass directions from photo captions into map FOV wedges. |
| `--no-directions` | Use EXIF `GPSImgDirection` only and disable caption compass parsing. |
| `--features` | Overlay USGS GNIS summits, canyons, springs, and landmarks on static maps. |
| `--no-features` | Disable USGS GNIS feature overlays on static maps. |
| `--sync-output` | Sync unit photo lists against culled/split `output/<date>/DayXX_YY/` folders. |
| `--no-sync-output` | Use raw `build_trip_plan` unit lists without consulting `output/` folders. |
| `--export-gpx` | Export annotated onX Backcountry GPX 1.1 files alongside map cards. |
| `--no-export-gpx` | Disable annotated GPX 1.1 export during `cairn maps`. |
| `--gpx-only` | Export annotated GPX 1.1 files without rendering JPEG map cards. |
| `--archive-gpx` | Copy each day's source `.gpx` file into `output/<date>/_maps/`. |
| `--no-archive-gpx` | Do not copy source `.gpx` files into `output/<date>/_maps/`. |
| `--offline` | Disable live HTTP requests (use cached tiles/DEM/GNIS/ORS data and offline coordinate graticules). |

### `cairn journal`

**Scope:** Trip-scoped

| Flag | Description |
| :--- | :--- |
| `--config` | Override path to the root project `config.yml`. |
| `--trip` | Select active trip slug under `trips/<slug>/` or pass an explicit trip directory path. |
| `--day` | Filter execution to one or more 1-based day numbers (`1`, `Day02`) or `YYYY-MM-DD` dates. |
| `--all` | Process all discovered trip days (`synth`, `check`, `units`, `sync-splits`, `tag`, `maps`, `journal`), all named scenarios (`energy scenario`), or all cache categories (`clean-cache`). |
| `--out-dir` | Explicit output directory path (`gpx/`, `output/`, `output/_journal/`, etc.). |
| `--media-mode` | Journal media packaging mode: `web` (EXIF-stripped WebP copies) or `link-local` (relative links to local files). |
| `--basemap` | Basemap preset override (`usgs_imagery_topo`, `usgs_topo`, `esri_hybrid`, `opentopo`, `offline_grid` for `maps`; `Esri.Hybrid`, `USGS.USTopo`, `USGS.USImagery`, `OpenTopoMap`, `Offline.Grid` for `journal`). |
| `--base-url` | Canonical site URL prefix used to build OpenGraph / Twitter Card meta tags. |
| `--weather` | Include weather telemetry slice, Excel tabs, `manifest.md` block, or web journal rollups. |
| `--no-weather` | Omit weather telemetry from the target command output. |
| `--biometrics` | Include biometrics telemetry slice, Excel tabs, `manifest.md` block, or opt-in web journal rollups. |
| `--no-biometrics` | Omit biometrics telemetry from the target command output. |
| `--energy` | Include Looney LCDA energy snapshot, Excel tabs, `manifest.md` block, or opt-in web journal rollups. |
| `--no-energy` | Omit metabolic energy & pack-weight telemetry from the target command output. |
| `--notes` | Include structured `field_notes.md` entries in `manifest.md` or web journal output. |
| `--no-notes` | Omit `field_notes.md` entries. |
| `--private-notes` | Include `[private]`-tagged field notes in `manifest.md` or web journal output. |
| `--no-private-notes` | Strip `[private]`-tagged field notes (default). |
| `--gps-status-default` | Show `GPS Status` telemetry screenshots by default when the web journal loads. |
| `--no-gps-status-default` | Hide `GPS Status` telemetry screenshots by default until toggled in the UI. |
| `--force` | Allow non-destructive populate on `init`, re-ingest cached SHA-256 on `ingest`, synthesize over recorded GPX on `synth`, rebuild unit folders on `units`, or re-encode WebP media on `journal`. |

### `cairn clean-cache`

**Scope:** Global (trip optional)

| Flag | Description |
| :--- | :--- |
| `--config` | Override path to the root project `config.yml`. |
| `--trip` | Select active trip slug under `trips/<slug>/` or pass an explicit trip directory path. |
| `--tiles` | Target cached XYZ/ArcGIS slippy-map basemap PNG tiles in `cairn clean-cache`. |
| `--dem` | Target cached USGS 3DEP 10 m GeoTIFF elevation rasters in `cairn clean-cache`. |
| `--gnis` | Target cached USGS GNIS feature JSON responses in `cairn clean-cache`. |
| `--ors` | Target cached OpenRouteService routed leg & elevation JSON files in `cairn clean-cache`. |
| `--all` | Process all discovered trip days (`synth`, `check`, `units`, `sync-splits`, `tag`, `maps`, `journal`), all named scenarios (`energy scenario`), or all cache categories (`clean-cache`). |
| `--dry-run` | Simulate execution and print planned changes without modifying SQLite, disk slices, caches, or XMP tags. |
