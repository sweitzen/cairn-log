# cairn-log

A local Python pipeline that turns raw multi-day hiking and travel photos, videos, and GPX tracks into organized, social-ready **story units** (≤ 24 items per subfolder), complete with a telemetry-rich Markdown manifest, optional contact sheets, an AI-friendly Excel / Google Sheets GPX workbook, lossless EXIF/IPTC/XMP/QuickTime metadata tagging via ExifTool, and annotated 2D topographic/satellite-hybrid map cards plus onX Backcountry GPX exports.

`cairn-log` is **strictly non-destructive** and **self-contained per trip**: original master photos are never moved, renamed, or modified, and every trip lives in its own gitignored `trips/<slug>/` folder that you can move directly to a NAS drive for long-term archival—leaving zero trip artifacts behind in the repository.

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

# 3. Scaffold a self-contained trip workspace
python cairn.py init 2026-11-21_chiricahua --tz America/Phoenix --tz-label MST --photos "C:\Pictures\2026-11-21"

# 4. Run the pipeline (auto-selects when `trips/` has one trip; pass `--trip` when multiple exist)
python cairn.py synth --all --mode routed --clip-to-photos   # Optional: only when no recorded GPX exists
python cairn.py check                                        # Read-only EXIF vs. GPX alignment diagnostic
python cairn.py excel --local-only                           # Build output/gpx_tracks.xlsx (omit --local-only for Google Sheets)
python cairn.py units --all                                  # Export DayXX_YY/ story units + _review/manifest.md
python cairn.py sync-splits                                  # Optional: lock manual folder adjustments into trip.yml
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
├── src/cairn_log/                   # Clean layered package (core/, terrain/, pipeline/, cli.py)
├── credentials/                     # Gitignored: Google OAuth JSON, token.json, ors_api_key.txt
├── shared/                          # Gitignored: shared multi-year Timeline.json (optional)
├── .cache/                          # Gitignored: disposable map tiles, 3DEP DEMs & ORS route cache
└── trips/                           # Gitignored: self-contained trip workspaces
    └── 2026-11-21_chiricahua/
        ├── trip.yml                 # Only this trip's overrides (timezone, manual_splits, clip window)
        ├── sources.yml              # Read-only pointers to your external master photo folders
        ├── waypoints.csv            # Optional named route landmarks
        ├── gpx/                     # Recorded (.gpx) or synthesized (photo-*.gpx) tracks
        ├── descriptions/            # Master human-edited DayXX_YY_descriptions.md files
        └── output/                  # 100% disposable & regenerable outputs for this trip
            ├── _resolved_config.yml # Auto-saved exact effective config snapshot for future rebuilds
            ├── gpx_tracks.xlsx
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
* **Direct NAS path support:** `--trip` accepts **either** a trip slug inside `trips/` (`--trip 2026-11-21_chiricahua`) **or** any full filesystem/NAS path—so you can re-render maps or re-tag an archived trip without moving it back:
  ```bash
  python cairn.py --trip "Z:\Archives\2026-11-21_chiricahua" maps --all --offline
  ```
* **Auto-selection & legacy fallback:** When `trips/` contains exactly one folder, `cairn` selects it automatically (no `--trip` needed). If `trips/` is empty or absent, `cairn` falls back seamlessly to the legacy `data/` + `output/` paths in `config.yml`.
* **Automatic `_resolved_config.yml` snapshot:** Every writing command (`synth`, `excel`, `units`, `tag`, `maps`) saves a secret-free snapshot of the exact effective configuration into `<trip>/output/_resolved_config.yml` so archived trips remain reproducible even if you change global styling or DP knobs in `config.yml` years later.

---

## Command Reference

`--trip <slug|path>` and `--config <path>` work both **before and after** any subcommand.

| Command | Purpose | Common Examples |
| :--- | :--- | :--- |
| **`init`** | Scaffold a new trip workspace under `trips/<slug>/` | `python cairn.py init 2026-11-21_chiricahua --tz America/Phoenix --tz-label MST` |
| **`status`** | Show per-day pipeline progress & file inventory | `python cairn.py status` |
| **`synth`** | Synthesize daily GPX 1.1 tracks from geotagged photos + optional Google Timeline (`api.heigit.org` ORS v2 + USGS 3DEP DEM) | `python cairn.py synth --all --mode routed --clip-to-photos 15 --title "chiricahua"` |
| **`check`** | Read-only EXIF vs. GPX timestamp, timezone & spatial alignment diagnostic | `python cairn.py check` |
| **`excel`** | Convert GPX tracks to multi-tab `output/gpx_tracks.xlsx` & optional Google Sheet | `python cairn.py excel --local-only` / `python cairn.py excel --sheet-title "Trip GPX"` |
| **`units`** | Partition media into ≤ 24-item story units (`DayXX_YY/`), `manifest.md` & optional contact sheets | `python cairn.py units --all` / `python cairn.py units --day 1 --sheets` |
| **`sync-splits`** | Capture manual `output/<date>/DayXX_YY/` splits (`story_units.manual_splits`) and/or culled photos (`media.exclude_files`) into `trip.yml` | `python cairn.py sync-splits --with-excludes` / `python cairn.py sync-splits --excludes-only --dry-run` |
| **`bundle`** | Combine daily `DayXX_YY_descriptions.md` files into `output/_bundles/DayXX_all.md` for cross-day LLM editing | `python cairn.py bundle` |
| **`unbundle`** | Split edited `DayXX_all.md` review bundle(s) back into per-unit description files | `python cairn.py unbundle --dry-run` / `python cairn.py unbundle` |
| **`tag`** | Validate 1-to-1 filename alignment & embed UTF-8 EXIF/IPTC/XMP/QuickTime tags via ExifTool | `python cairn.py tag --all --dry-run` / `python cairn.py tag --day 1 --verify` |
| **`maps`** | Render `Esri.TopoHybrid` / `USGS.Hybrid` map cards (3DEP vector contours + GNIS names + 3-tier camera view wedges) & export optional onX GPX | `python cairn.py maps --all --gpx --combine-gpx` / `python cairn.py maps --day 1 --offline` |
| **`clean-cache`** | Report or wipe disposable `.cache/` map tiles & OpenRouteService routes | `python cairn.py clean-cache` / `python cairn.py clean-cache --yes` |

---

## Package Architecture (`src/cairn_log/`)

`cairn-log` uses a strict one-way layered architecture with zero circular or sideways imports between pipeline stages:

```text
src/cairn_log/
├── cli.py                  # Unified `cairn` command parser & dispatcher
├── config.py               # Global config.yml + per-trip trip.yml layering, --trip resolver & _resolved_config.yml
├── core/                   # Pure shared foundations (used by all stages)
│   ├── geo.py              # Haversine, unit conversions, Web Mercator math, framed bounds, durations
│   ├── yaml_io.py          # Single shared YAML loader/dumper (PyYAML + compact fallback)
│   ├── gpx_io.py           # Unified GPX parser, elevation smoothing, interpolation, track slicing, waypoints
│   ├── media_io.py         # Unified EXIF + MP4 mvhd metadata extraction & HEIC registration
│   ├── photo_sources.py    # Non-destructive sources.yml / local folder discovery & collision checks
│   └── descriptions.py     # Decoupled DayXX_YY_descriptions.md parser, filter & bundle/unbundle
├── terrain/                # Shared geospatial web services & disk caches
│   ├── tiles.py            # Basemap presets (Esri.TopoHybrid, USGS.Hybrid, USTopo, OpenTopoMap) & XYZ stitcher
│   ├── dem.py              # USGS 3DEP 10m F32 DEM fetcher, bilinear sampler, vector contours & dynamic labels
│   └── gnis.py             # USGS GNIS vector geographic feature query & JSON caching
└── pipeline/               # Focused runnable modules (also runnable via `python -m cairn_log.pipeline.<mod>`)
    ├── workspace.py        # init, status, sync-splits, clean-cache
    ├── timeline.py         # Google Maps Timeline JSON parser (Android/iOS/Takeout) & photo-fusion guards
    ├── synthesize_gpx.py   # Reverse photo + Timeline -> GPX synthesizer (breadcrumb & api.heigit.org ORS v2)
    ├── alignment.py        # Multi-day EXIF vs. GPX alignment diagnostic
    ├── gpx_excel.py        # Flat Row-1-header Excel workbook & Google Drive/Sheets API v3 sync
    ├── story_units.py      # DP & manual story-unit partitioning, contact sheets & manifest.md
    ├── tagger.py           # Pre-flight filename validation & batched ExifTool metadata writer
    ├── annotated_gpx.py    # onX Backcountry annotated GPX & source GPX archiver
    └── maps.py             # 3-tier camera bearings, screen-space pin clustering & Matplotlib map cards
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

### 3. Google Timeline JSON (Optional — For `cairn synth`)
On Android: **Settings → Location → Location services → Timeline → Export Timeline data**. Save `Timeline.json` once at `shared/Timeline.json` (gitignored) so every trip can fuse it automatically (or pass `--timeline <path>` / `--no-timeline`). Use `--clip-to-photos [MIN]` or `--time-window HH:MM-HH:MM` to trim long travel days down to your park visit.

### 4. Google Cloud OAuth (Optional — Only for `cairn excel` Google Sheets Upload)
`cairn excel --local-only` requires zero credentials. To upload and convert `output/gpx_tracks.xlsx` into a live Google Sheet updated in place:
1. Enable the **Google Drive API** in [Google Cloud Console](https://console.cloud.google.com/).
2. Configure an External OAuth consent screen, create a **Desktop app** OAuth client ID, and save the JSON as `credentials/client_secret.json`.
3. The first upload opens a browser once to approve least-privilege `drive.file` access and caches `credentials/token.json`.

---

## Key Configuration Highlights (`config.yml` & `trip.yml`)

* **`config.yml` (tracked in Git):** Global styling, basemap presets (`Esri.TopoHybrid`), 3DEP vector contour settings, DP story-unit defaults, contact sheet dimensions, ExifTool/credential paths, and metadata length limits.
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
   `trips/<slug>/descriptions/[YYYY-MM-DD]/` (or `data/descriptions/[YYYY-MM-DD]/`), then stand by for the next story unit's files.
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

---

## Migrating an Existing Single-Trip Folder

If you already have a trip in the legacy `data/` layout:
1. Run `python cairn.py init <trip_slug> --tz <Your/Timezone> --tz-label <LBL>`.
2. Move your existing `data/gpx/*.gpx` into `trips/<trip_slug>/gpx/`, `data/descriptions/*` into `trips/<trip_slug>/descriptions/`, and `data/photos/sources.yml` into `trips/<trip_slug>/sources.yml` (plus optional `waypoints.csv`).
3. Move your multi-year `Timeline.json` (if any) once into `shared/Timeline.json`.
4. Run `python cairn.py status` to confirm everything is wired cleanly.
