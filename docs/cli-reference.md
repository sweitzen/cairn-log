# cairn-log CLI Reference

All pipeline stages run through the unified `cairn` executable (`python cairn.py <command>` or `cairn <command>` after `pip install -e .`). Individual `pipeline/*.py` modules are pure stage orchestrators and do not expose standalone `python -m` CLIs.

## Normalized Flag Conventions

- **Global Selection:** `--config <path>` and `--trip <slug-or-path>` work either before or after any subcommand (including nested `cairn energy scenario` and `cairn energy sweep`).
- **Trip Workspace Requirement:** Trip-scoped commands require an active trip under `trips/<slug>/` (auto-selected when a single trip exists, or selected via `--trip`). Global commands (`init`, `status`, `ingest`, `clean-cache`) run with `require_trip=False`.
- **Output Paths:** `--out` names a single output file; `--out-dir` names an output directory.
- **Input Overrides:** `--photos-dir`, `--gpx-dir`, `--descriptions-dir`, `--fuel-log`, and `--source` use uniform names across stages.
- **Boolean Feature Toggles:** Paired `--<feature>` / `--no-<feature>` switches use `argparse.BooleanOptionalAction` so config defaults can be overridden in either direction.

## Global Flags

| Flag | Description |
| :--- | :--- |
| `--version` | Print the `cairn-log` package version and exit. |
| `--config` | Override root project config.yml path. |
| `--trip` | Active trip slug under trips/<slug>/ or explicit trip directory path. |

## Subcommands

### `cairn init`

**Scope:** Global (trip optional)

| Flag | Description |
| :--- | :--- |
| `--config` | Override root project config.yml path. |
| `--trip` | Active trip slug or directory path. |
| `--title` | Human-readable trip title comment/sheet title for trip.yml. |
| `--timezone` | IANA timezone for local day slicing (default: UTC). |
| `--timezone-label` | Optional fixed timezone abbreviation for trip.yml (e.g. MDT or MST). |
| `--fallback-utc-offset` | Fixed UTC offset in hours when host tzdata is unavailable. |
| `--start-date` | Optional inclusive start date (YYYY-MM-DD) for sources.yml. |
| `--end-date` | Optional inclusive end date (YYYY-MM-DD) for sources.yml. |
| `--source-folder` | External photo source directory for sources.yml. |
| `--trips-dir` | Override parent directory for trip workspaces. |
| `--force` | Initialize missing template files inside an existing non-empty trip directory without overwriting existing YAML. |
| `--overwrite` | Overwrite existing trip.yml, sources.yml, fuel_log.yml, and field_notes.md templates. |

### `cairn status`

**Scope:** Global (trip optional)

| Flag | Description |
| :--- | :--- |
| `--config` | Override root project config.yml path. |
| `--trip` | Active trip slug or directory path. |
| `--trips-dir` | Override parent directory scanned for trips. |

### `cairn ingest`

**Scope:** Global (trip optional)

| Flag | Description |
| :--- | :--- |
| `--config` | Override root project config.yml path. |
| `--trip` | Active trip slug or directory path. |
| `--device` | Explicit device/source ID override for single-sensor CSV or FIT imports. |
| `--tz-window` | Timezone window override for naive-local sensor CSVs (repeatable). |
| `--timeline` | Optional Google Timeline JSON path for automatic travel timezone window extraction. |
| `--timeline-tz` | Enable automatic travel timezone window extraction from Timeline JSON. |
| `--no-timeline-tz` | Disable automatic travel timezone window extraction from Timeline JSON. |
| `--export-gpx-dir` | Optional directory where GPS-bearing Garmin .fit activities are exported as GPX 1.1. |
| `--delete-weather-device` | Remove all weather_samples rows for DEVICE_ID from shared/telemetry.sqlite. |
| `--force` | Re-import files even if SHA-256 is already logged. |
| `--dry-run` | Parse and validate files without mutating SQLite. |

### `cairn archive`

**Scope:** Trip-scoped

| Flag | Description |
| :--- | :--- |
| `--config` | Override root project config.yml path. |
| `--trip` | Active trip slug or directory path. |
| `--weather` | Include tall UTC weather_samples.csv slice under trips/<slug>/weather/. |
| `--no-weather` | Omit tall UTC weather_samples.csv slice under trips/<slug>/weather/. |
| `--biometrics` | Include tall UTC biometrics_*.csv slices under trips/<slug>/biometrics/. |
| `--no-biometrics` | Omit tall UTC biometrics_*.csv slices under trips/<slug>/biometrics/. |
| `--energy` | Include durable energy/resolved_energy.yml snapshot under trips/<slug>/energy/. |
| `--no-energy` | Omit durable energy/resolved_energy.yml snapshot under trips/<slug>/energy/. |
| `--lock` | Write portable workstation-path-free trips/<slug>/trip.lock.yml. |
| `--no-lock` | Skip writing portable workstation-path-free trips/<slug>/trip.lock.yml. |
| `--dry-run` | Inspect archival slices that would be snapshotted without writing files. |

### `cairn synth`

**Scope:** Trip-scoped

| Flag | Description |
| :--- | :--- |
| `--config` | Override root project config.yml path. |
| `--trip` | Active trip slug or directory path. |
| `--photos-dir` | Override photos directory or sources.yml path. |
| `--out-dir` | Output directory for synthesized GPX files. |
| `--day` | Specific day number(s) or YYYY-MM-DD date(s) to synthesize. |
| `--all` | Synthesize tracks for all discovered photo/Timeline dates. |
| `--timeline` | Google Maps Timeline JSON path. |
| `--api-key` | OpenRouteService v2 API key override. |
| `--mode` | Synthesis geometry mode (breadcrumb straight legs vs. routed ORS trail/road legs). |
| `--profile` | Routing profile override (default: config photo_gpx.profile). |
| `--raw-signals` | Include Google Timeline rawSignals GPS breadcrumbs. |
| `--no-raw-signals` | Omit Google Timeline rawSignals GPS breadcrumbs. |
| `--offline` | Disable live ORS/USGS HTTP calls (use cache + straight legs). |
| `--force` | Synthesize even when an authentic recorded GPX exists for a date. |

### `cairn check`

**Scope:** Trip-scoped

| Flag | Description |
| :--- | :--- |
| `--config` | Override root project config.yml path. |
| `--trip` | Active trip slug or directory path. |
| `--photos-dir` | Override photos directory or sources.yml path. |
| `--gpx-dir` | Override GPX directory. |
| `--out` | Optional Markdown alignment report output file path. |
| `--day` | Filter diagnostics to specific day number(s) or YYYY-MM-DD date(s). |
| `--all` | Inspect all discovered dates. |
| `--outlier-ft` | Spatial error threshold in feet for flagging outliers. |

### `cairn excel`

**Scope:** Trip-scoped

| Flag | Description |
| :--- | :--- |
| `--config` | Override root project config.yml path. |
| `--trip` | Active trip slug or directory path. |
| `--gpx-dir` | Override GPX directory. |
| `--out` | Output .xlsx workbook file path. |
| `--waypoints` | Optional waypoints CSV file path. |
| `--weather` | Include Weather Summary & Hourly tabs. |
| `--no-weather` | Omit Weather Summary & Hourly tabs. |
| `--biometrics` | Include Biometrics Summary & Hourly tabs. |
| `--no-biometrics` | Omit Biometrics Summary & Hourly tabs. |
| `--energy` | Include Energy Summary & Hourly tabs. |
| `--no-energy` | Omit Energy Summary & Hourly tabs. |
| `--hourly` | Include hourly Weather, Biometrics, and Energy worksheet tabs. |
| `--no-hourly` | Omit hourly Weather, Biometrics, and Energy worksheet tabs. |
| `--upload` | Upload the generated .xlsx workbook to Google Drive as a Google Sheet. |
| `--upload-only` | Upload an existing local .xlsx workbook to Google Drive without rebuilding. |
| `--title` | Override Google Sheet title when uploading. |
| `--folder-id` | Override destination Google Drive folder ID when uploading. |

### `cairn weather`

**Scope:** Trip-scoped

| Flag | Description |
| :--- | :--- |
| `--config` | Override root project config.yml path. |
| `--trip` | Active trip slug or directory path. |
| `--gpx-dir` | Override GPX directory. |
| `--out` | Output Markdown weather report path. |
| `--csv-out` | Optional wide minute-grid ambient weather CSV path. |
| `--chart-out` | Output PNG weather chart path. |
| `--chart` | Enable 3-panel weather PNG chart rendering. |
| `--no-chart` | Disable 3-panel weather PNG chart rendering. |
| `--archive-slice` | Snapshot tall UTC weather_samples.csv into trips/<slug>/weather/. |
| `--no-archive-slice` | Skip snapshotting tall UTC weather_samples.csv into trips/<slug>/weather/. |

### `cairn biometrics`

**Scope:** Trip-scoped

| Flag | Description |
| :--- | :--- |
| `--config` | Override root project config.yml path. |
| `--trip` | Active trip slug or directory path. |
| `--gpx-dir` | Override GPX directory. |
| `--out` | Output Markdown biometrics report path. |
| `--csv-out` | Optional regular-grid wide biometrics CSV path. |
| `--freq` | Time-grid interval for --csv-out (e.g. 5min, 30min, 1h). |
| `--chart-out` | Output PNG biometrics chart path. |
| `--chart` | Enable multi-panel biometrics PNG chart rendering. |
| `--no-chart` | Disable multi-panel biometrics PNG chart rendering. |
| `--archive-slice` | Snapshot tall UTC biometrics_*.csv slices into trips/<slug>/biometrics/. |
| `--no-archive-slice` | Skip snapshotting tall UTC biometrics_*.csv slices into trips/<slug>/biometrics/. |

### `cairn energy`

**Scope:** Trip-scoped

| Flag | Description |
| :--- | :--- |
| `--config` | Override root project config.yml path. |
| `--trip` | Active trip slug or directory path. |
| `--gpx-dir` | Override GPX directory. |
| `--fuel-log` | Override fuel_log.yml path. |
| `--out` | Output Markdown energy report path. |
| `--csv-out` | Optional wide hourly energy CSV path. |
| `--chart-out` | Output PNG energy chart path. |
| `--chart` | Enable 3-panel energy PNG chart rendering. |
| `--no-chart` | Disable 3-panel energy PNG chart rendering. |
| `--tef` | Include Thermic Effect of Food (~10% of intake kcal) in TDEE. |
| `--no-tef` | Omit Thermic Effect of Food (~10% of intake kcal) in TDEE. |
| `--archive-slice` | Write durable resolved energy snapshot to trips/<slug>/energy/resolved_energy.yml. |
| `--no-archive-slice` | Skip writing durable resolved energy snapshot to trips/<slug>/energy/resolved_energy.yml. |

#### `cairn energy scenario`

| Flag | Description |
| :--- | :--- |
| `--config` | Override root project config.yml path. |
| `--trip` | Active trip slug or directory path. |
| `--name` | Named scenario key from fuel_log.yml (repeatable). |
| `--all` | Compare all named scenarios defined in fuel_log.yml. |
| `--pack-weight-lb` | Override dry base pack weight in lb. |
| `--pack-delta-lb` | Additive delta to dry base pack weight in lb. |
| `--body-weight-lb` | Counterfactual athlete body weight in lb. |
| `--terrain-factor` | Counterfactual Pandolf/LCDA terrain factor eta. |
| `--intake-scale` | Multiplicative scale factor on daily ration intake. |
| `--water-carry-l` | Override initial carried water in liters. |
| `--label` | Custom display label for ad-hoc CLI counterfactual overlay. |
| `--fuel-log` | Override fuel_log.yml path. |
| `--tef` | Include TEF. |
| `--no-tef` | Omit TEF. |
| `--out` | Output Markdown scenario comparison report path. |
| `--chart-out` | Output PNG scenario comparison chart path. |
| `--chart` | Render scenario comparison chart. |
| `--no-chart` | Skip rendering scenario comparison chart. |

#### `cairn energy sweep`

| Flag | Description |
| :--- | :--- |
| `--config` | Override root project config.yml path. |
| `--trip` | Active trip slug or directory path. |
| `--param` | Parameter sweep specification (base_weight_lb/pack_weight_lb, pack_delta_lb, body_weight_lb, terrain_factor, intake_scale, initial_water_l/water_carry_l, food_container_lb). |
| `--fuel-log` | Override fuel_log.yml path. |
| `--tef` | Include TEF. |
| `--no-tef` | Omit TEF. |
| `--out` | Output Markdown sweep report path. |
| `--chart-out` | Output PNG sweep chart path. |
| `--chart` | Render parameter sweep chart. |
| `--no-chart` | Skip rendering parameter sweep chart. |

### `cairn units`

**Scope:** Trip-scoped

| Flag | Description |
| :--- | :--- |
| `--config` | Override root project config.yml path. |
| `--trip` | Active trip slug or directory path. |
| `--day` | Specific day number(s) or YYYY-MM-DD date(s). |
| `--all` | Segment all discovered trip days. |
| `--photos-dir` | Override photos directory or sources.yml path. |
| `--gpx-dir` | Override GPX directory. |
| `--out-dir` | Override output directory. |
| `--out` | Override output path when --summary-input is set. |
| `--sheets` | Render unit contact sheet JPEGs. |
| `--no-sheets` | Skip rendering unit contact sheet JPEGs. |
| `--weather` | Include weather metrics in manifests. |
| `--no-weather` | Omit weather metrics in manifests. |
| `--biometrics` | Include biometrics metrics in manifests. |
| `--no-biometrics` | Omit biometrics metrics in manifests. |
| `--energy` | Include energy & pack metrics in manifests. |
| `--no-energy` | Omit energy & pack metrics in manifests. |
| `--notes` | Include field_notes.md bullets in manifests. |
| `--no-notes` | Omit field_notes.md bullets in manifests. |
| `--private-notes` | Include [private] field notes. |
| `--no-private-notes` | Omit [private] field notes. |
| `--copy-review` | Copy existing unit descriptions into _review/. |
| `--no-copy-review` | Do not copy existing unit descriptions into _review/. |
| `--summary-input` | Compile trip_summary_input.md across selected trip days and exit. |
| `--force` | Rebuild and overwrite existing output/<date>/DayXX_YY/ unit folders. |

### `cairn sync-splits`

**Scope:** Trip-scoped

| Flag | Description |
| :--- | :--- |
| `--config` | Override root project config.yml path. |
| `--trip` | Active trip slug or directory path. |
| `--day` | Specific day number(s) or YYYY-MM-DD date(s) to re-sync. |
| `--all` | Re-sync all days in output/. |
| `--out-dir` | Override output directory. |
| `--sheets` | Regenerate unit contact sheet JPEGs. |
| `--no-sheets` | Skip regenerating unit contact sheet JPEGs. |
| `--weather` | Include weather metrics in manifests. |
| `--no-weather` | Omit weather metrics in manifests. |
| `--biometrics` | Include biometrics metrics in manifests. |
| `--no-biometrics` | Omit biometrics metrics in manifests. |
| `--energy` | Include energy & pack metrics in manifests. |
| `--no-energy` | Omit energy & pack metrics in manifests. |
| `--notes` | Include field_notes.md bullets in manifests. |
| `--no-notes` | Omit field_notes.md bullets in manifests. |
| `--private-notes` | Include [private] field notes. |
| `--no-private-notes` | Omit [private] field notes. |

### `cairn bundle`

**Scope:** Trip-scoped

| Flag | Description |
| :--- | :--- |
| `--config` | Override root project config.yml path. |
| `--trip` | Active trip slug or directory path. |
| `--descriptions-dir` | Override descriptions directory. |
| `--out` | Output bundled Markdown file path. |
| `--summaries` | Bundle trip_summary.md and DayXX_summary.md instead of unit descriptions. |

### `cairn unbundle`

**Scope:** Trip-scoped

| Flag | Description |
| :--- | :--- |
| `--config` | Override root project config.yml path. |
| `--trip` | Active trip slug or directory path. |
| `--source` | Input combined Markdown bundle file to unpack. |
| `--descriptions-dir` | Target descriptions directory. |
| `--summaries` | Unbundle trip_summary.md and DayXX_summary.md files. |
| `--dry-run` | Preview files that would be unpacked without writing. |

### `cairn tag`

**Scope:** Trip-scoped

| Flag | Description |
| :--- | :--- |
| `--config` | Override root project config.yml path. |
| `--trip` | Active trip slug or directory path. |
| `--day` | Filter tagging to day number(s) or YYYY-MM-DD date(s). |
| `--all` | Tag all discovered unit folders in output/. |
| `--unit` | Filter tagging to specific unit IDs (e.g. Day01_02). |
| `--descriptions-dir` | Override descriptions directory. |
| `--out-dir` | Override output directory containing <date>/<unit>/ copies. |
| `--exiftool` | Explicit path to exiftool executable. |
| `--copy-review` | Copy description Markdown files into output/<date>/_review/. |
| `--no-copy-review` | Do not copy description Markdown files into output/<date>/_review/. |
| `--tag-overview-maps` | Embed DayXX_summary.md narratives into DayXX_overview_map.jpg files. |
| `--no-tag-overview-maps` | Skip embedding DayXX_summary.md narratives into DayXX_overview_map.jpg files. |
| `--write-title` | Write XMP-dc:Title / IPTC:ObjectName headers onto tagged files. |
| `--no-write-title` | Skip writing XMP-dc:Title / IPTC:ObjectName headers onto tagged files. |
| `--write-tags` | Write XMP-dc:Subject / IPTC:Keywords hashtag lists onto tagged files. |
| `--no-write-tags` | Skip writing XMP-dc:Subject / IPTC:Keywords hashtag lists onto tagged files. |
| `--verify` | Read back XMP fields via ExifTool after writing to verify round-trip fidelity. |
| `--no-verify` | Skip reading back XMP fields via ExifTool after writing to verify round-trip fidelity. |
| `--validate-only` | Validate description/summary lengths and disk matches without running ExifTool. |
| `--dry-run` | Build ExifTool JSON payload and report counts without modifying files. |

### `cairn maps`

**Scope:** Trip-scoped

| Flag | Description |
| :--- | :--- |
| `--config` | Override root project config.yml path. |
| `--trip` | Active trip slug or directory path. |
| `--day` | Specific day number(s) or YYYY-MM-DD date(s) to render. |
| `--all` | Render maps for all discovered trip days. |
| `--unit` | Render only specific Story Unit IDs (e.g. Day01_02). |
| `--out-dir` | Override base output directory. |
| `--basemap` | Basemap preset override (usgs_imagery_topo, usgs_topo, esri_hybrid, opentopomap/opentopo, offline_grid). |
| `--contour-mode` | DEM contour density mode override. |
| `--overview` | Render DayXX_overview_map.jpg cards. |
| `--no-overview` | Skip DayXX_overview_map.jpg cards. |
| `--elevation-profile` | Include the lower elevation profile strip on map cards. |
| `--no-elevation-profile` | Omit the lower elevation profile strip on map cards. |
| `--directions` | Enable caption-parsed camera viewing direction wedges. |
| `--no-directions` | Disable caption-parsed camera viewing direction wedges. |
| `--features` | Show USGS GNIS summits, canyons, springs, and landmarks. |
| `--no-features` | Hide USGS GNIS summits, canyons, springs, and landmarks. |
| `--sync-output` | Sync unit items against culled/split folders in output/<date>/<unit>/. |
| `--no-sync-output` | Disable `--sync-output` (Sync unit items against culled/split folders in output/<date>/<unit>/). |
| `--export-gpx` | Export annotated onX Backcountry GPX 1.1 files alongside map cards. |
| `--no-export-gpx` | Disable exporting annotated onX Backcountry GPX 1.1 files alongside map cards. |
| `--gpx-only` | Export annotated GPX 1.1 files without rendering JPEG map cards. |
| `--archive-gpx` | Copy each day's source GPX file into output/<date>/_maps/. |
| `--no-archive-gpx` | Do not copy each day's source GPX file into output/<date>/_maps/. |
| `--offline` | Disable network tile/DEM/GNIS fetches (use local cache + graticule fallback). |

### `cairn journal`

**Scope:** Trip-scoped

| Flag | Description |
| :--- | :--- |
| `--config` | Override root project config.yml path. |
| `--trip` | Active trip slug or directory path. |
| `--day` | Include only specific day number(s) or YYYY-MM-DD date(s). |
| `--all` | Include all discovered trip days. |
| `--out-dir` | Override destination journal directory (default: output/_journal). |
| `--media-mode` | Transcode EXIF-stripped WebP copies ('web') or link relative local files ('link-local'). |
| `--basemap` | Default interactive CairnMap basemap key (e.g. Esri.Hybrid, USGS.USTopo, Offline.Grid). |
| `--base-url` | Canonical site URL prefix for OpenGraph social preview metadata. |
| `--weather` | Include ambient weather & microclimate rollups. |
| `--no-weather` | Omit ambient weather & microclimate rollups. |
| `--biometrics` | Include personal biometrics (steps, stride, HR, sleep, CGM) in the web bundle. |
| `--no-biometrics` | Omit personal biometrics (steps, stride, HR, sleep, CGM) in the web bundle. |
| `--energy` | Include metabolic energy & pack-mass telemetry in the web bundle. |
| `--no-energy` | Omit metabolic energy & pack-mass telemetry in the web bundle. |
| `--notes` | Include non-private field notes in the web bundle. |
| `--no-notes` | Omit non-private field notes in the web bundle. |
| `--private-notes` | Include [private] field notes in the web bundle. |
| `--no-private-notes` | Omit [private] field notes in the web bundle. |
| `--gps-status-default` | Show GPS Status telemetry screenshots by default when the journal loads. |
| `--no-gps-status-default` | Hide GPS Status telemetry screenshots by default when the journal loads. |
| `--force` | Force re-encoding of all WebP thumbnails and lightbox images. |

### `cairn clean-cache`

**Scope:** Global (trip optional)

| Flag | Description |
| :--- | :--- |
| `--config` | Override root project config.yml path. |
| `--trip` | Active trip slug or directory path. |
| `--tiles` | Purge cached slippy-map basemap PNG tiles. |
| `--dem` | Purge cached USGS 3DEP 10 m DEM GeoTIFF grids. |
| `--gnis` | Purge cached USGS GNIS geographic feature JSON files. |
| `--ors` | Purge cached OpenRouteService routed leg JSON files. |
| `--all` | Purge all cache subdirectories. |
| `--dry-run` | Report cached files and byte totals without deleting. |
