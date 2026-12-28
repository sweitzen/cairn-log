# Expedition Storytelling, Cartography, Web Journal & NAS Archival Workflow

This guide walks through the end-to-end `cairn-log` lifecycle from raw camera directories, multi-source GPX tracks, and sensor exports to Story Unit narratives, USGS 3DEP topographic map cards, ExifTool-tagged media, an interactive `CairnMap` static HTML/WebP journal, and a standalone NAS archive.

---

## Phase 1: Workspace Setup, Multi-Source GPX & Telemetry Ingestion

1. **Create the trip workspace:**
   ```bash
   cairn init 2026-08_alpine-loop --title "Alpine Loop" --timezone "UTC" \
     --start-date 2026-08-10 --end-date 2026-08-14 \
     --source-folder /mnt/nas/photos/2026/alpine-loop
   ```
   `cairn init` creates `trips/2026-08_alpine-loop/{gpx,weather,biometrics,energy,descriptions,output}` along with `trip.yml`, `sources.yml`, `fuel_log.yml`, and `field_notes.md` (plus starter `shared/*.yml` files from `examples/` if absent). Set your expedition IANA timezone in `trip.yml` (or `--timezone`).
2. **Place daily GPX tracks in `trips/<slug>/gpx/`** (or export them directly from Garmin `.fit` files via `cairn ingest --export-gpx-dir trips/<slug>/gpx`).
   - **Multi-Source GPX Priority & Gap Splicing (`core/gpx_io.py`):** If you record redundant tracks on the same day (for example, a primary Garmin watch track plus an onX Backcountry phone track), drop both `.gpx` files into `trips/<slug>/gpx/`. `cairn-log` classifies each file against `gpx.source_priority` (`garmin_watch` $\to$ `onx` $\to$ `custom` $\to$ `photo_routed` $\to$ `photo_breadcrumb`), selects the highest-priority primary track, and automatically splices backup track segments across any primary GPS dropout exceeding the gap threshold (`gpx.splice_gaps`)—recording exact point-share provenance across `cairn status`, `cairn check`, `manifest.md`, and `gpx_tracks.xlsx`.
3. **Import raw telemetry archives into `shared/telemetry.sqlite`:**
   ```bash
   cairn ingest ~/Exports/govee_sensors.zip ~/Exports/Takeout.zip ~/Exports/garmin_fit/ ~/Exports/glucose.csv
   ```

---

## Phase 2: Route Synthesis, Clock-Drift Audit & Multi-Sensor Analytics

1. **Synthesize missing GPX days (optional):** If a travel or trail day has geotagged photos and/or Google Maps `Timeline.json` but no recorded watch GPX, run `cairn synth` (using `--mode breadcrumb` or `--mode routed` with OpenRouteService v2 + USGS 3DEP 10 m DEM elevations). Authentic recorded GPX tracks are never overwritten unless `--force` is passed.
2. **Audit camera clock alignment:** Run `cairn check` to verify median/max photo-to-GPX interpolation distance, spatial outliers (`--outlier-ft`), and estimated camera clock skew before segmenting Story Units.
3. **Generate telemetry logs, charts & Excel workbook:**
   ```bash
   cairn weather
   cairn biometrics
   cairn energy
   cairn energy scenario --all
   cairn energy sweep --param pack_delta_lb=-10:15:5
   cairn excel --hourly
   ```
   See [`docs/telemetry-and-energy.md`](telemetry-and-energy.md) for full details on sensor auto-calibration, priority pro-rating, and `fuel_log.yml` modeling.

---

## Phase 3: Story Unit Segmentation, Culling & Narrative Authoring

1. **Non-destructive culling (`media.exclude_files`):** Master camera folders listed in `sources.yml` are never modified. To exclude burst duplicates, out-of-focus frames, or private shots cleanly without deleting master files, add filenames or globs to `media.exclude_files` inside `trips/<slug>/trip.yml`.
2. **Segment days into Story Units:**
   ```bash
   cairn units --all
   ```
   Dynamic programming partitions each day's chronological media stream into 6–24 item Story Units (`output/<YYYY-MM-DD>/DayXX_YY/`), renders numbered contact sheets (`output/<YYYY-MM-DD>/_review/DayXX_YY_sheet.jpg`), and writes `output/<YYYY-MM-DD>/_review/manifest.md` combining per-item timestamps/coordinates/bearings with trail mileage, elevation gain/loss, weather, biometrics, energy/pack load, and matched `field_notes.md` bullets.
3. **Manual split & cull refinement (`cairn sync-splits` & `manual_splits`):**
   - You can freely move, split, merge, or delete media copies directly inside `output/<YYYY-MM-DD>/DayXX_YY/`.
   - Run `cairn sync-splits` to recompute unit bounds and regenerate `manifest.md` and contact sheets from your edited folders.
   - Record custom unit-start anchor filenames (for Unit `02` onward, keyed by ISO `YYYY-MM-DD` date) under `story_units.manual_splits` in `trips/<slug>/trip.yml` whenever you want manual boundaries to persist across future `cairn units --force` rebuilds.
4. **Author unit descriptions & day/trip summaries:**
   - Draft `descriptions/DayXX_YY_descriptions.md` for each unit (frontmatter + `## Story` + numbered `## Media` filename bullets; see [`docs/configuration-and-schemas.md`](configuration-and-schemas.md) Section 4).
   - Run `cairn units --summary-input` to compile `output/_bundles/trip_summary_input.md` (combining all unit stories, route stats, field notes, and telemetry rollups), then draft `descriptions/DayXX_summary.md` and `descriptions/trip_summary.md`.
   - **Whole-Trip Editorial Bundling (`cairn bundle` / `cairn unbundle`):** Concatenate all unit files (`cairn bundle`) or all day/trip summaries (`cairn bundle --summaries`) into a single delimiter-wrapped file under `output/_bundles/` for cross-day voice/continuity passes, preview changes with `cairn unbundle --dry-run`, unpack back into `descriptions/`, and run `cairn tag --validate-only` to verify byte caps and 1:1 filename parity.

---

## Phase 4: Topographic Cartography, ExifTool Tagging & Static Web Journal

### 4.1 Topographic Map Cards & 3-Tier Camera Viewing Wedges (`cairn maps`)

```bash
cairn maps --all --export-gpx
```

Renders `output/<YYYY-MM-DD>/_maps/DayXX_overview_map.jpg` and `DayXX_YY_map.jpg` using cached basemap tiles (`esri_topo_hybrid`, `usgs_imagery_topo`, `usgs_topo`, `esri_hybrid`, `opentopomap`, or `offline_grid`), USGS 3DEP 10 m DEM vector contours with collision-avoiding elevation labels, USGS GNIS summits/canyons/springs + `waypoints.csv` landmarks, screen-space clustered badges, and optional onX Backcountry GPX 1.1 exports (`--export-gpx`).

- **3-Tier Camera Viewing-Direction Wedges (`core/bearings.py`):** Each plotted photo pin resolves its field-of-view wedge in strict priority order:
  1. **Tier 1 — EXIF `GPSImgDirection`:** Hardware electronic compass bearing embedded by the camera/phone.
  2. **Tier 2 — Natural-Language Caption Bearings:** When EXIF compass data is absent (common on mirrorless/DSLR bodies), `core/bearings.py` parses directional viewing phrases from that item's `## Media` caption—such as *"Looking northeast..."*, *"facing SSW"*, *"view west-northwest (`290°`)"*, or panoramic sweeps like *"panning north to east"* / *"360° view from summit"* (rendered as a dashed halo). Built-in **proper-noun guards** ignore capitalized place names (so phrases like *"North Rim"*, *"West Fork"*, or *"South Kaibab"* never trigger false wedges).
  3. **Tier 3 — Clean Pin:** Frames without hardware compass data or directional viewing phrasing render as clean numbered badges without guessed wedges.
- **`GPS Status` Screenshots:** Telemetry screenshots whose filename stem contains `media.gps_status_token` (`"gps status"`, case-insensitive) remain in the unit folder and `## Media` list for archival completeness while being excluded from map pins by default (`maps.include_gps_status_pins: false`).

### 4.2 Batch Metadata Validation & ExifTool Embedding (`cairn tag`)

```bash
cairn tag --all --verify
```

Validates every caption and summary before invoking ExifTool in batch `-json=` mode across the localized `output/<date>/DayXX_YY/` media copies, `output/<date>/_maps/DayXX_YY_map.jpg` unit maps (`## Story`), and `DayXX_overview_map.jpg` overview maps (`DayXX_summary.md` when `tagging.tag_overview_maps: true`):

| Semantic Field | JPEG (`.jpg`, `.jpeg`) | TIFF / PNG / HEIC / WebP | Video Containers (`.mp4`, `.mov`, `.m4v`) |
| :--- | :--- | :--- | :--- |
| **Caption / Story Narrative** | `XMP-dc:Description`, `IPTC:Caption-Abstract` (`UTF8`), `EXIF:ImageDescription`, `EXIF:XPComment` | `XMP-dc:Description` (plus `EXIF:ImageDescription` on `.tif`/`.tiff`, `PNG:Description` on `.png`) | `XMP-dc:Description`, `QuickTime:Description`, `QuickTime:Comment`, `ItemList:Description`, `ItemList:Comment` |
| **Unit / Day Title** (`--write-title`) | `XMP-dc:Title`, `IPTC:ObjectName`, `EXIF:XPTitle`, `EXIF:XPSubject` | `XMP-dc:Title` (plus `PNG:Title` on `.png`) | `XMP-dc:Title`, `QuickTime:Title`, `ItemList:Title` |
| **Keywords / Hashtags** (`--write-tags`) | `XMP-dc:Subject`, `IPTC:Keywords`, `EXIF:XPKeywords` | `XMP-dc:Subject` | `XMP-dc:Subject`, `QuickTime:Keywords` |

Passing `--verify` reads back written XMP fields via ExifTool immediately after embedding to confirm lossless UTF-8 round-trip fidelity (preserving em-dashes, degree symbols, and accented characters).

### 4.3 Interactive Static HTML/WebP Journal (`cairn journal`)

```bash
# Standalone EXIF-stripped WebP photo/map bundle ready for public static hosting (videos copied as-is to media/video/)
cairn journal --all --media-mode web

# Zero-duplication local/NAS bundle linking full-resolution lightbox items directly to ../<date>/<unit>/
cairn journal --all --media-mode link-local --biometrics --energy --notes
```

`cairn journal` compiles `output/_journal/index.html` powered by `assets/journal/app.js` and the first-party **`CairnMap`** 2D Web Mercator slippy-map engine (`cairn_map.js` + `cairn_map.css`)—built with zero external JS/CSS CDN dependencies so the journal opens cleanly straight from a local drive or SMB/NAS share (`file://`) as well as over `https://`.

- **Chapter Views & Deep Linking:** Switch seamlessly between `Overview` (full-expedition multi-day map, `trip_summary.md`, and day cards), `Day 1 … Day N` (day summary, telemetry rollup strip, synchronized elevation profile scrubber, and chronological Story Unit cards), and `All Days` continuous reading mode. URL hashes (`#overview`, `#Day02`, `#Day02_03`, `#Day02_03/04`) deep-link directly to any day, Story Unit, or open lightbox plate.
- **Synchronized `CairnMap` & Elevation Scrubber:** Hovering or scrubbing the elevation profile moves a live tracking marker along the 2D topographic route; clicking clustered photo badges or SVG camera FOV wedges highlights the corresponding Story Unit and opens the high-resolution lightbox.
- **Search, Tag Chips & `GPS Status` Toggle:** Filter units live by keyword or `#hashtag` chip, and toggle `GPS Status` screenshots on or off with a dedicated filter chip (controlled on initial load via `journal.show_gps_status_default` or `--no-gps-status-default`).
- **`web` vs. `link-local` Media Packaging:**
  - `--media-mode web` (default): Transcodes still photos and map cards to resized WebP thumbnails (`media/thumbs/`) and high-DPI lightbox WebPs (`media/full/` and `media/maps/`) with camera EXIF metadata stripped for standalone static hosting, while generating WebP poster thumbnails and copying `.mp4`/`.mov`/`.m4v` video clips unmodified into `media/video/` (strip QuickTime location/device atoms beforehand if publishing raw videos publicly).
  - `--media-mode link-local`: Generates fast WebP grid thumbnails under `media/thumbs/` while pointing lightbox plates and videos via relative paths directly to the tagged files in `../<YYYY-MM-DD>/DayXX_YY/`—ideal for instant NAS archival browsing without duplicating gigabytes of media.
- **Privacy-by-Default Telemetry Gating:** Ambient weather & tent microclimate badges are included by default (`--weather`), whereas personal physiology (`--biometrics`), caloric/pack modeling (`--energy`), public diary notes (`--notes`), and `[private]` notes (`--private-notes`) are excluded unless explicitly opted in via CLI flags or `trips/<slug>/trip.yml`.
- **Social Posting Helper (`?social=1`):** Appending `?social=1` to the journal URL (over `file://`, local HTTP preview, or `https://`) activates per-unit social publishing controls: live `## Story` character count against `tagging.instagram_max_chars` (`2,200`), dedicated **Copy ## Story** and **Copy + #Tags** clipboard buttons, per-unit browser `localStorage` **"Posted"** checkboxes, and a top-banner **Hide Posted Units** toggle to track multi-part expedition sharing progress.
- **Graceful Partial-Draft Degradation:** You can run `cairn journal` at any stage of Phase 3 or Phase 4—missing `trip_summary.md`, `DayXX_summary.md`, or unit `DayXX_YY_descriptions.md` files gracefully fall back to clean route/telemetry cards so you can preview maps and photo groupings while writing.

---

## Phase 5: Standalone NAS Trip Archival & Disposability of `output/`

Everything inside `trips/<slug>/output/` is disposable build output that can be deleted and regenerated at any time. Before moving or backing up a finished trip folder to long-term NAS storage, snapshot its self-contained inputs:

```bash
cairn archive
```

`cairn archive` queries `shared/telemetry.sqlite` (`prefer_sqlite=True`) and materializes four durable artifacts inside `trips/<slug>/`:

1. `weather/weather_samples.csv` — Tall UTC thermo-hygrometer slice (including pre/post-trip indoor baseline calibration window).
2. `biometrics/biometrics_{steps,samples,sleep,activities}.csv` — Tall UTC priority-resolved biometrics slices.
3. `energy/resolved_energy.yml` — Resolved athlete baseline, food-catalog ration totals, and hourly pack-weight trajectory.
4. `trip.lock.yml` — Portable configuration lockfile with all host/workstation paths (`portable=False`) stripped.

With those four artifacts committed inside `trips/<slug>/` alongside `gpx/`, `descriptions/`, `fuel_log.yml`, `field_notes.md`, and `sources.yml`, any workstation can rebuild `excel`, `weather`, `biometrics`, `energy`, `units`, `maps`, `tag`, and `journal` identically—even without `shared/telemetry.sqlite` or `shared/*.yml`.