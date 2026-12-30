# Expedition Storytelling, LLM Authoring, Cartography & Archival Workflow

This guide walks through the end-to-end `cairn-log` lifecycle—from raw camera directories, multi-source GPX tracks, and sensor exports to iterative Story Unit narratives, recursive editorial/de-AI audits, USGS 3DEP topographic map cards, ExifTool-tagged media, an interactive `CairnMap` static HTML/WebP journal, and a standalone NAS archive.

## Quick-Jump Navigation & Copy-Paste LLM Prompts

| Workflow Stage | Key CLI Commands / Deliverables | Copy-Paste LLM Prompt |
| :--- | :--- | :--- |
| **[Overview: Two Interlocking Workflows](#two-interlocking-workflows)** | Python Prep $\to$ `trips/<slug>/descriptions/` $\to$ Python Finish | — |
| **[Phase 1: Workspace, GPX & Telemetry Prep](#phase-1-workspace-setup-multi-source-gpx--telemetry-ingestion)** | `cairn init`, `cairn ingest`, `cairn synth`, `cairn check`, `weather`, `biometrics`, `energy`, `excel` | — |
| **[Phase 2: Segmentation, Culling & Splits](#phase-2-story-unit-segmentation-contact-sheet-culling--manual-splits)** | `cairn units`, `media.exclude_files`, `story_units.manual_splits`, `cairn sync-splits` | — |
| **[Phase 3.1: Unit-by-Unit Initial Drafting](#31-unit-by-unit-initial-drafting-descriptionsyyyy-mm-dddayxx_yy_descriptionsmd)** | `descriptions/<YYYY-MM-DD>/DayXX_YY_descriptions.md`, `cairn tag --validate-only` | **[Prompt 1: Initial Unit Drafting](#prompt-1-suggested-initial-drafting-prompt)**<br>**[Prompt 2: Post-Chat `field_notes.md` Harvest](#prompt-2-suggested-post-chat-field-notes-harvest-prompt)** |
| **[Phase 3.2: Bundling & Recursive Editorial Audit](#32-cross-day-bundling--multi-pass-editorial-audit-cairn-bundle--cairn-unbundle)** | `cairn bundle`, `cairn unbundle --source`, `cairn tag --all --validate-only --strict` | **[Prompt 3: Whole-Trip Editorial Audit (Pass 1 & 2)](#prompt-3-suggested-whole-trip-editorial-audit-prompt-pass-1--pass-2)**<br>**[Prompt 4: Recursive Deep De-AI (`## Story`-Only)](#prompt-4-suggested-recursive-deep-de-ai-follow-up-prompt-pass-3-story-only)** |
| **[Phase 3.3: Day Summaries & Trip Intro/Outro](#33-day-chapter-summaries--trip-introoutro-dayxx_summarymd--trip_summarymd)** | `cairn units --summary-input`, `DayXX_summary.md`, `trip_summary.md`, `cairn unbundle --summaries` | **[Prompt 5: Day Summaries & Trip Intro/Outro](#prompt-5-suggested-day-summaries--trip-introoutro-prompt)** |
| **[Phase 4: Cartography, Tagging & Web Journal](#phase-4-topographic-cartography-exiftool-tagging--static-web-journal)** | `cairn maps`, `cairn tag --strict --verify`, `cairn journal` (`link-local` / `web` / `?social=1`) | — |
| **[Phase 5: Standalone NAS Trip Archival](#phase-5-standalone-nas-trip-archival--disposability-of-output)** | `cairn archive` (`weather/`, `biometrics/`, `energy/resolved_energy.yml`, `trip.lock.yml`) | — |

---

## Two Interlocking Workflows

`cairn-log` intentionally divides expedition processing into **two distinct workflows** that hand off cleanly at `trips/<slug>/descriptions/`:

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

- **The Python workflow** handles deterministic computation: multi-source GPX gap splicing, elevation smoothing, psychrometrics, multi-device step/HR/CGM pro-rating, Looney LCDA metabolic & pack-weight modeling, dynamic-programming Story Unit segmentation, strict filename/byte-cap validation, ExifTool batch XMP/IPTC/QuickTime embedding, USGS 3DEP contour map rendering, and static WebP journal compilation.
- **The Storytelling workflow** turns raw frames and field telemetry into cohesive unit narratives (`## Story`), per-frame captions (`## Media`), daily chapter openers (`DayXX_summary.md`), and expedition bookends (`trip_summary.md`). These Markdown files can be **written purely by hand**, **drafted by hand and copy-edited with AI**, or **generated iteratively with a multimodal LLM from your full-resolution photos and trail notes**. Because crafting accurate, voice-consistent prose across 20–80+ units is the creative heart—and largest time investment—of any expedition, Phase 3 details a multi-pass LLM workflow alongside exact output schemas.

---

## Phase 1: Workspace Setup, Multi-Source GPX & Telemetry Ingestion

1. **Create the trip workspace:**
   ```bash
   cairn init 2026-08_alpine-loop --title "Alpine Loop" --timezone "America/Denver" \
     --start-date 2026-08-10 --end-date 2026-08-14 \
     --source-folder /mnt/nas/photos/2026/alpine-loop
   ```
   `cairn init` creates `trips/2026-08_alpine-loop/{gpx,weather,biometrics,energy,descriptions,output}` along with `trip.yml` ([`examples/trip.example.yml`](../examples/trip.example.yml)), `sources.yml` ([`examples/sources.example.yml`](../examples/sources.example.yml)), `fuel_log.yml` ([`examples/fuel_log.example.yml`](../examples/fuel_log.example.yml)), and `field_notes.md` ([`examples/field_notes.example.md`](../examples/field_notes.example.md)), plus missing `shared/{user,athlete_profile,food_catalog,timezone_windows}.yml` starter files from `examples/`. Optionally copy [`examples/waypoints.example.csv`](../examples/waypoints.example.csv) to `trips/<slug>/waypoints.csv` to define named trailheads, camps, passes, water sources, or off-GNIS landmarks.
2. **Place daily GPX tracks in `trips/<slug>/gpx/`** (or export them directly from Garmin `.fit` files via `cairn ingest --export-gpx-dir trips/2026-08_alpine-loop/gpx`).
   - **Multi-Source GPX Priority & Gap Splicing (`core/gpx_io.py`):** If you record redundant tracks on the same day (for example, a primary Garmin watch track plus an onX Backcountry phone track), drop both `.gpx` files into `trips/<slug>/gpx/`. `cairn-log` classifies each file against `gpx.source_priority` (`garmin_watch` $\to$ `onx` $\to$ `custom` $\to$ `photo_routed` $\to$ `photo_breadcrumb`), selects the highest-priority primary track, and automatically splices backup track segments across any primary GPS dropout exceeding `gpx.min_gap_to_splice_sec` (`gpx.splice_gaps: true`)—recording exact point-share provenance across `cairn status`, `cairn check`, `manifest.md`, and `gpx_tracks.xlsx`.
3. **Import raw telemetry archives into `shared/telemetry.sqlite` & run analytics:**
   ```bash
   cairn ingest ~/Exports/govee_sensors.zip ~/Exports/Takeout.zip ~/Exports/garmin_fit/ ~/Exports/glucose.csv
   cairn synth --mode routed
   cairn check
   cairn weather
   cairn biometrics
   cairn energy
   cairn energy scenario --all
   cairn energy sweep --param pack_delta_lb=-10:15:5
   cairn excel --hourly
   ```
   - **How Optional Trip Context Files Feed the Pipeline:**
     - **`trips/<slug>/fuel_log.yml`** (YAML, layered over `shared/athlete_profile.yml` and `shared/food_catalog.yml`): Drives `cairn energy` (`output/_energy_log.md` + `_energy_chart.png`), `cairn energy scenario` / `sweep`, `Energy_Summary` and `Energy_Hourly` tabs in `output/gpx_tracks.xlsx`, per-unit energy/pack cues in `manifest.md`, trip-wide rollups in `trip_summary_input.md`, opt-in `--energy` journal chips, and `energy/resolved_energy.yml` in `cairn archive` (see [`docs/telemetry-and-energy.md`](telemetry-and-energy.md)).
     - **`trips/<slug>/waypoints.csv`** (CSV): Populates the `Waypoints` tab in `output/gpx_tracks.xlsx`, matches unit start/end coordinates within `story_units.waypoint_match_feet` (`600 ft`) to label `nearest_waypoint` in `manifest.md` and `cairn journal`, and plots named landmarks alongside USGS GNIS features on `cairn maps`.
     - **`trips/<slug>/field_notes.md`** (Markdown): Injects `## Trip` and `## YYYY-MM-DD` trail observations (including `[HH:MM]` / `[2:45 PM]` GPX-interpolated timestamps, `[lat, lon]` coordinates, and `[filename.jpg]` frame anchors, while stripping `[private]` / `[secret]` / `[personal]` bullets by default) into `manifest.md`, `trip_summary_input.md`, and opt-in `cairn journal --notes`.

---

## Phase 2: Story Unit Segmentation, Contact-Sheet Culling & Manual Splits

1. **Run the initial Story Unit pass:**
   ```bash
   cairn units --all
   ```
   Dynamic programming partitions each day's chronological media stream into 6–24 item Story Units, copies kept media into `output/<YYYY-MM-DD>/DayXX_YY/` (leaving master files in `sources.yml` untouched and clearing read-only archive flags on the `output/` copies), renders numbered contact sheets (`output/<YYYY-MM-DD>/_review/DayXX_YY_sheet.jpg`), and writes `output/<YYYY-MM-DD>/_review/manifest.md` combining per-item timestamps/coordinates/bearings with trail mileage, elevation gain/loss, weather, biometrics, energy/pack load, and matched `field_notes.md` bullets.
2. **Inspect contact sheets & non-destructively cull unwanted frames (`media.exclude_files`):**
   Review `DayXX_YY_sheet.jpg` alongside `manifest.md`. Add burst duplicates, blurry frames, or private shots under `media.exclude_files` in `trips/<slug>/trip.yml` (preferring a date-keyed mapping so wildcards stay scoped to a single expedition date):
   ```yaml
   media:
     exclude_files:
       "2026-08-10":
         - "20260810_091422.jpg"
         - "20260810_1031*.jpg"
   ```
3. **Lock custom Story Unit boundaries (`story_units.manual_splits`) & regenerate with `--force`:**
   - Any date omitted from `story_units.manual_splits` stays in automatic dynamic-programming (`dp`) mode and re-balances automatically when you cull frames.
   - To override boundaries on a specific date, list the **starting filename for Unit `02` onward** (`DayXX_02`, `DayXX_03`, ...) under that ISO date in `trips/<slug>/trip.yml` (`DayXX_01` begins automatically at the first non-excluded item of the day; once a date has entries in `manual_splits`, that day switches from `dp` to `manual` mode, so list *every* desired `DayXX_02`+ start anchor for that date):
     ```yaml
     story_units:
       manual_splits:
         "2026-08-10":
           - "20260810_101500.jpg"   # Starts Day01_02
           - "20260810_134200.jpg"   # Starts Day01_03
     ```
   - Rebuild modified day(s) cleanly from `trip.yml` using `--force`:
     ```bash
     cairn units --day 1 --force
     cairn units --all --force
     ```
   - *(Alternative exploratory disk shuffling:* You can also move, split, merge, or delete media copies directly inside `output/<YYYY-MM-DD>/DayXX_YY/`, run `cairn sync-splits --all` to recompute unit bounds and regenerate `manifest.md` and contact sheets from disk, and then copy the resulting `DayXX_02`+ starting filenames into `story_units.manual_splits` in `trip.yml` so they persist across future `cairn units --force` rebuilds.)*

---

## Phase 3: Narrative Authoring & Multi-Pass LLM Editorial Workflow

All authored narratives live permanently under `trips/<slug>/descriptions/` (outside disposable `output/`), organized cleanly by ISO date subdirectory:

```text
trips/<slug>/
├── field_notes.md                                  # Persistent trail notes ([HH:MM], [filename], [private], [retro])
├── fuel_log.yml                                    # Pack weight, water anchors, rations & counterfactual scenarios
├── waypoints.csv                                   # Named trailheads, camps, springs, passes & landmarks
└── descriptions/
    ├── trip_summary.md                             # Expedition bookends (YAML frontmatter + ## Intro + ## Outro)
    ├── 2026-08-10/
    │   ├── Day01_summary.md                        # Day 1 chapter opener (YAML frontmatter + ## Summary)
    │   ├── Day01_01_descriptions.md                # Unit 1 narrative (YAML frontmatter + ## Story + ## Media)
    │   └── Day01_02_descriptions.md
    └── 2026-08-11/
        ├── Day02_summary.md
        └── Day02_01_descriptions.md
```

*(Complete starter templates for all three narrative tiers live in [`examples/Day01_01_descriptions.example.md`](../examples/Day01_01_descriptions.example.md) -> `trips/<slug>/descriptions/<YYYY-MM-DD>/DayXX_YY_descriptions.md`, [`examples/Day01_summary.example.md`](../examples/Day01_summary.example.md) -> `trips/<slug>/descriptions/<YYYY-MM-DD>/DayXX_summary.md`, and [`examples/trip_summary.example.md`](../examples/trip_summary.example.md) -> `trips/<slug>/descriptions/trip_summary.md`. Flat `descriptions/DayXX_YY_descriptions.md` and `descriptions/DayXX_summary.md` layouts are also discovered recursively, though grouping by `<YYYY-MM-DD>/` keeps 50–100+ file expeditions organized and matches `cairn unbundle --summaries` target paths in `trip_summary_input.md`.)*

### 3.1 Unit-by-Unit Initial Drafting (`descriptions/<YYYY-MM-DD>/DayXX_YY_descriptions.md`)

1. **Ground a fresh chat per expedition day:** Start a new multimodal LLM chat for Day $X$ (or inside a project/notebook workspace) and attach:
   - `trips/<slug>/output/<YYYY-MM-DD>/_review/manifest.md` (exact unit IDs, local timestamps with timezone label, GPX mileages, smoothed elevations, coordinates, weather/biometrics/energy cues, matched `field_notes.md` bullets, and `#01..#NN` filenames).
   - Optional background context: `output/gpx_tracks.xlsx` (or converted Google Sheet), `waypoints.csv`, and `output/_weather_log.md` / `_biometrics_log.md` / `_energy_log.md`.
2. **Upload full-resolution media from `output/<YYYY-MM-DD>/DayXX_YY/` (`<= 10` files per message):**
   - While `_review/DayXX_YY_sheet.jpg` contact sheets are ideal for Phase 2 culling and boundary checks, upload **full-resolution photos and `.mp4`/`.mov` video clips** during Phase 3.1 drafting. Working from full-resolution media catches trail-sign text, subtle flora/geology/fossils, spoken trail dialogue and ambient wind/water audio in video clips, and true landmark sightlines that contact-sheet thumbnails miss.
   - Label each upload batch clearly (`Day01_01 — files 1–10 of 15`), drop any frame-specific trail notes, dialogue context, or questions right alongside the upload, and have the LLM **briefly acknowledge each batch and wait** until you confirm `"done"` / `"last one"` before emitting Markdown (which catches accidental wrong-folder uploads immediately).
3. **High-volume days, selective escalation, mid-stream splits & spot validation:**
   - **High-volume days (~250+ items):** Split heavy days across two chats (`Day 3 Part 1: Units 01–10` and `Day 3 Part 2: Units 11–19`), attaching `manifest.md` to both and passing brief carryover notes into Part 2 so visual recall stays sharp.
   - **Selective model escalation:** Run a fast multimodal model by default and rely on the prompt's **Model Escalation Check** to flag only occasional frames with ambiguous flora/fossils, faint sign text, or tricky canyon sightlines where switching to a deeper reasoning model pays off.
   - **Mid-stream split or cull adjustments:** If reviewing full-res frames reveals a better unit split or extra frames to drop, update `media.exclude_files` / `story_units.manual_splits` in `trip.yml` and re-run `cairn units --day <N> --force` to refresh `manifest.md`.
   - **Save, hand-edit & spot-validate:** Save each generated code block to `trips/<slug>/descriptions/<YYYY-MM-DD>/DayXX_YY_descriptions.md`, make immediate manual factual or voice edits while the day is fresh, and run spot validation right away:
     ```bash
     cairn tag --day 1 --validate-only
     ```

#### Prompt 1: Suggested Initial Drafting Prompt

Copy, paste, and customize the bracketed placeholders at the start of each day's chat:

````text
Day [X]: [YYYY-MM-DD] - [Start Location] to [End Location]
(Optional for split days: Units [DayXX_AA]–[DayXX_BB])

Here is `manifest.md` for Day [X], followed by the full-resolution photos and videos uploaded one story unit at a time.

### Workflow (Unit-by-Unit Full-Res)
1. I will upload `manifest.md` in this opening message alongside the first batch of full-resolution files for the
   starting story unit (or begin uploading the first unit in the next message), respecting the chat's per-message file
   limit (e.g., 10 files).
2. Wait until I confirm all files for the current story unit are uploaded ("done" / "last one") before generating that
   unit's output. While waiting, acknowledge receipt briefly.
3. Once a unit is complete, output its finished Markdown file named `Day[XX]_[YY]_descriptions.md` ready to save to
   `trips/<slug>/descriptions/[YYYY-MM-DD]/Day[XX]_[YY]_descriptions.md`, then stand by for the next story unit.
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
  drop-offs, washed-out/scoured tread, rockslides, loose talus, stream crossings, or snow/scree sections), using
  natural, varied phrasing rather than repeating stock boilerplate.
- **Optimal Placement & Anti-Repetition:** Anchor each recurring geological formation, historical thread, or weather
  mechanism once where the visual evidence is strongest; in later units, reference it briefly instead of re-explaining
  it or repeating age tags. Keep certainty/hedging (e.g., "likely") consistent between `## Story` and `## Media`.
- **POV & Names:** Write consistently in **first person** across both `## Story` and `## Media`—use **I / me / my** and
  **we / us / our** rather than third-person names for the photographer. Refer to companions as **[Partner/Companion
  Name(s) and pronouns]** (note who typically appears on camera or in video clips, if helpful).
- **Minimal Gear & Clothing Details:** Do **not** explicitly name or describe personal clothing or gear (brands,
  colors, hats, jackets, packs, pads, or trekking poles) unless an item is central to the story beat or the primary
  focus of a camp/shelter/meal/water-filtering shot. Use simple phrasing like "my gear" or "her pack" when needed.
- **Clean Frame Focus, Telemetry & Video Audio:** Skip mentioning minor camera or framing blemishes (stray finger
  edges, accidental limbs at frame edge, lens flare) and skip unnecessary video durations. For GPS/telemetry
  screenshots (`*_GPS Status.jpg`), concisely note trail mile, GPX/MSL elevation, coordinates, satellite lock/accuracy,
  heading, barometric pressure, and step count—skip phone battery %, battery temp, and `lux`. For `.mp4`/`.mov` clips,
  inspect both visual action and audible commentary/ambient sound, and vary dialogue verbs across clips.
- **Viewing Direction & Landmarks (`cairn maps` & `cairn journal` Tier 2 Wedges):** For **primarily landscape shots**,
  specify the cardinal/intercardinal viewing direction using explicit viewing verbs (e.g., "looking NNW", "facing
  east-southeast", "panning from WNW to NNE", derived from GPX coordinates, trail bearing, and sun angle) and call out
  named landmarks (peaks, buttes, passes, ridges, drainages, formations). For **non-landscape shots** (portraits,
  wildlife/flora/rock macros, signs, camp scenes, artifact close-ups), focus on the subject—only include viewing
  direction or background landmarks if something noteworthy in the background wasn't already covered in that unit.
- **Flora, Spelling & Units:** Use standard American English (`gray`, `600 mL`) and consistent landform/formation
  capitalization. Include italicized scientific names (*Genus species*) for visually dominant taxa in `## Story`
  (avoiding dense multi-species checklists) and on the **first `## Media` appearance** per unit only; use common names
  for subsequent frames in the same unit.
- **Weather & Field Logs *(Optional — delete if unused)*:** Cross-reference weather/microclimate cues in `manifest.md`
  (and `_weather_log.md` if attached). Put overnight lows, humidity, radiative cooling, and shelter/sensor setup in the
  **evening/night camp unit**, and put **morning wakeup observations** (tent condensation, damp quilts, frost, wind) in
  the **next morning's first unit** (`DayXX_01`) without repeating the full prior-night sensor readout verbatim.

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

### Output File Naming Convention & Schema (`cairn tag` Compatible)
Save target: `trips/<slug>/descriptions/[YYYY-MM-DD]/Day[XX]_[YY]_descriptions.md` (zero-padded 2-digit day & unit,
plural `_descriptions.md`). Output each unit as a single fenced Markdown block matching this exact structure:

```markdown
---
unit: Day01_01
date: 2026-08-10
title: "Concise Unit Title Strictly 64 UTF-8 Bytes or Fewer"
location: "Trail or Landmark Name, Park / Wilderness"
trail_mile: "0.00–0.96 mi"
elevation_ft: "9,840 → 10,420 ft (net +580 ft)"
time: "8:15 AM – 9:48 AM MDT (1h 33m)"
expected_count: 12
tags:
- Region or Park
- Trail Name
- Key Landmark or Formation
- Day01_01
---

## Story

First-person unit narrative (strictly <= 2,200 characters for Instagram compatibility). Plain text and standard
Unicode only—no inline backticks around telemetry numbers or sign quotes, and no raw LaTeX (write CaSO₄·2H₂O).

## Media

- **#01** (`20260810_081512.jpg`): Single-line first-person caption (< 1,000 chars; hard IPTC ceiling <= 2,000 UTF-8 bytes).
- **#02** (`20260810_082410_GPS Status.jpg`): Single-line telemetry fix caption; exact 1-to-1 filename match with manifest.md.
```

- **Strict Schema Rules:** `title` **<= 64 UTF-8 bytes** (`IPTC:ObjectName` ceiling); `elevation_ft` always uses
  Unicode `→` (including stationary units like `"10,420 → 10,420 ft"`); `expected_count` equals the exact combined
  photo + video count in the unit; every `## Media` bullet stays on **one single unwrapped line** with backticks around
  the exact filename only (no inline backticks inside the caption prose).

### Day [X] Trail Notes & Commentary
- [Paste morning wakeup/condensation notes from the previous night, pacing/nutrition/hydration/gear notes, wildlife
  or ranger/hiker encounters, split-day Part 1 carryover notes, or special context for specific frames here.]
````

#### Prompt 2: Suggested Post-Chat Field Notes Harvest Prompt

Before closing a day's drafting chat, paste this follow-up so personal remarks, trail context, or `[private]` observations shared in chat (including details trimmed from public captions) are preserved in `trips/<slug>/field_notes.md`:

```text
Before closing this chat, compile a clean `field_notes.md` section for this day capturing **every** trail note,
recollection, personal aside, pacing/nutrition/hydration/gear comment, weather observation, wildlife or hiker
encounter, question, and frame-specific remark that **I explicitly wrote in my user messages**—including details that
did not make it into the final `## Story` or `## Media` text.

### Strict Inclusion / Exclusion Rules
- **My words and observations ONLY:** Extract only information, thoughts, and dialogue context that I provided in my
  user messages. Do **not** include geology, trail history, flora/fauna IDs, or visual photo descriptions introduced
  by the assistant.
- **Ignore workflow/meta chatter:** Skip messages about prompt rules, formatting tweaks, file upload logistics, model
  selection, or script debugging.
- **Preserve voice & nuance:** Keep my wording, dry humor, and uncertainties accurate without inventing new details.

### Output Format (`trips/<slug>/field_notes.md` Syntax)
- Start with `## YYYY-MM-DD — Day X: <Route Title>` using the true local date from `manifest.md`.
- **General day-level recollections:** Plain bullets (`- ...` or `- [retro] ...`).
- **Frame-specific notes:** Prefix with `[<exact_filename> | retro]` (e.g., `[20260810_132015.jpg | retro]`) using the
  exact filename from `manifest.md`.
- **Time-anchored route notes (no specific frame):** Prefix with `[HH:MM | retro]` (local time from `manifest.md`).
- **Private or sensitive remarks** (personal medical/health notes, other hikers, details intentionally kept out of
  public posts): Include `private` inside the brackets (e.g., `[private | retro]` or `[16:10 | private | retro]`).
- If I shared broader **trip-wide** observations (overall nutrition, pack weight, gear performance, training), list
  those in a separate `## Trip` block at the top so I can merge them once.
- Output everything inside a single Markdown code block ready to append to `trips/<slug>/field_notes.md`.
```

---

### 3.2 Cross-Day Bundling & Multi-Pass Editorial Audit (`cairn bundle` / `cairn unbundle`)

On multi-day expeditions, your drafting rules naturally sharpen as you go—earlier days may drift from finalized rules, re-explain the same geological formation, or accumulate subtle AI habits that look fine in isolation but stand out across 30–80 consecutive units.

1. **Bundle all unit descriptions into a single delimiter-wrapped review file:**
   ```bash
   cairn bundle
   ```
   Writes `trips/<slug>/output/_bundles/all_descriptions_bundle.md`, wrapping every unit in `<!-- BEGIN FILE: <YYYY-MM-DD>/DayXX_YY_descriptions.md -->` / `<!-- END FILE: ... -->` markers.
2. **Pass 1 — Whole-Trip Audit Report First (Do NOT Rewrite Yet):** Upload `all_descriptions_bundle.md` into a fresh chat with **Prompt 3** below so you can approve, reject, or adjust findings before any prose is rewritten.
3. **Pass 2 — Day-by-Day Approved Rewrites:** Have the LLM output rewritten units **one day (or half-day on 14+ unit days) at a time**, preserving exact `<!-- BEGIN FILE: ... -->` / `<!-- END FILE: ... -->` relative paths and your manual edits/humor without risking output truncation.
4. **Pass 3+ (Optional) — Recursive Deep De-AI Pass (`## Story`-Only):** Once Pass 2 clears surface clichés, run **Prompt 4** targeting second-layer structural tells across `## Story` blocks only (leaving utilitarian `## Media` lines untouched).
5. **Preview, unpack & run strict validation (make a quick backup copy of `descriptions/` first if desired):**
   ```bash
   cairn unbundle --source output/_bundles/all_descriptions_bundle.md --dry-run
   cairn unbundle --source output/_bundles/all_descriptions_bundle.md
   cairn tag --all --validate-only --strict
   ```

#### Prompt 3: Suggested Whole-Trip Editorial Audit Prompt (Pass 1 & Pass 2)

```text
Attached is `all_descriptions_bundle.md` containing all [N] days ([M] story units) of my [Trip Name] descriptions,
wrapped in `<!-- BEGIN FILE: <relpath> -->` / `<!-- END FILE: <relpath> -->` delimiters. Because my drafting prompt
evolved across the trip, I want to run a whole-trip editorial consistency pass before locking these in for `cairn tag`.

### Workflow (Audit First — Do NOT Rewrite Files Yet)
1. **Pass 1 (This Response):** Read all units across all [N] days and produce a structured **Editorial Audit Report**
   covering the four checks below. Do not output rewritten files yet.
2. **Pass 2 (After I Review):** Once I approve or adjust your findings, we will apply edits cleanly one day (or
   half-day on 14+ unit days) at a time, preserving the exact `<!-- BEGIN FILE: <YYYY-MM-DD>/DayXX_YY_descriptions.md -->`
   and `<!-- END FILE: <YYYY-MM-DD>/DayXX_YY_descriptions.md -->` markers, YAML frontmatter keys, and `cairn tag` schema.

### What to Audit Across All [N] Days

#### 1. Consistency Against Final Prompt Rules
- **First-person POV:** Must use **I / me / my** and **we / us / our** (never third-person photographer names). Refer
  to companions consistently as **[Partner/Companion Name(s) and pronouns]**.
- **Minimal gear & clothing details:** Flag unprompted mentions of brands, colors, hats, jackets, packs, pads, or
  trekking poles unless central to the shot (e.g., camp shelter/condensation or meal/water break).
- **Clean frame focus:** Flag mentions of minor camera blemishes (stray finger edge), unnecessary video durations, or
  extraneous phone stats (`lux`, battery %, battery temp on `*_GPS Status.jpg`).
- **Landscape vs. non-landscape rules:** Landscape shots should include explicit viewing verbs ("looking NNW", "facing
  ESE", "panning from WNW to NNE") for `cairn maps` / `cairn journal` FOV wedges plus named landmarks; non-landscape
  shots (portraits, macros, signs, camp scenes) should focus on the subject without forced background recaps.
- **Weather placement *(Optional)*:** Overnight lows, RH, radiative cooling, and tent/sensor setup belong in the
  evening/night camp unit; morning wakeup observations belong in the next morning's `DayXX_01`. Flag duplicated
  daytime weather readouts across adjacent units.
- **Flora, geology & spelling consistency:** Flag inconsistent American English spelling, landform capitalization,
  units, or italicized scientific names (*Genus species* in `## Story` and first `## Media` appearance per unit only).

#### 2. Optimal Placement & Cross-Day Repetition
- **Best unit fit & recycled explanations:** Flag where a recurring geological formation, historical thread, or weather
  mechanism is explained in the wrong unit or re-explained from scratch instead of anchored once where visual evidence
  is strongest and referenced briefly thereafter.
- **Repeated phrasing & structure:** Flag recurring opening hooks, closing sign-offs, or recycled metaphors across
  `## Story` entries (and monotonous lead-ins across `## Media` lines).

#### 3. AI-Writing Tells & Voice Drift
- **Stock AI clichés & dramatic filler:** e.g., *testament to, tapestry, symphony, cathedral, stark contrast, golden
  hour glow, bathed in, carved by time, silent sentinel, dramatic interplay, rugged beauty, breathtaking, awe-inspiring,
  nestled, etched, igniting, blazing, textbook, showstopper, deadpanning*.
- **Structural tells:** Overuse of em-dashes (`—`), formulaic "Not just X, but Y" antitheses, rule-of-three adjective
  stacks, trailing `, framing / highlighting / showing` clauses, and neat forward-looking wrap-up sentences at the end
  of `## Story`.
- **Voice preservation:** Keep all concrete GPX/weather/energy numbers, specific geology/history facts, and my personal
  commentary, manual edits, and dry humor intact—only flag artificial polish.

#### 4. `cairn tag --strict` Schema Guardrails
- `unit` matches `DayXX_YY` filename stem; `date` matches `<YYYY-MM-DD>`; `title` **strictly <= 64 UTF-8 bytes**
- `elevation_ft` uses Unicode `→`; `expected_count` equals the exact number of `## Media` bullets; `DayXX_YY` in `tags`
- `## Story` **<= 2,200 characters**; zero inline backticks around telemetry/quotes; zero raw LaTeX
- Every `## Media` bullet formatted as ``- **#NN** (`exact_filename.ext`): ...`` on a **single unwrapped line** (< 1,000
  chars, <= 2,000 UTF-8 bytes) with zero inline backticks inside the caption prose

### Output Format for Pass 1
1. **Trip-Wide Patterns:** Top 5–10 recurring issues with counts and unit IDs.
2. **Day-by-Day Action Table:** Compact table (`Unit | Category | Quoted Snippet / Issue | Proposed Fix`) listing only
   units that genuinely need edits—skip clean units.
3. **Recommended Edit Order:** Which days need the heaviest pass vs. light touch-ups for Pass 2.
```

#### Prompt 4: Suggested Recursive Deep De-AI Follow-Up Prompt (Pass 3+, `## Story`-Only)

```text
Here is the updated `all_descriptions_bundle.md` after Pass 2. First, verify structural integrity across every bundled
unit (balanced `<!-- BEGIN FILE: <YYYY-MM-DD>/DayXX_YY_descriptions.md -->` / `<!-- END FILE: ... -->` markers,
`title` <= 64 UTF-8 bytes, matching `expected_count` totals, single-line `## Media` entries, and all manual edits intact).

Then run a deeper **second-layer structural AI-tell audit** across all `## Story` blocks (leaving `## Media` cataloging
lines untouched unless you spot a factual or schema error), specifically flagging:
1. Repetitive `[Present Participle] + [Location] + (telemetry), we...` openings across units.
2. Em-dash sandwiches (`Clause A—aside—Clause B`) that read cleaner as periods, commas, or parentheses.
3. Quiet replacement crutches (*prow, ramparts, bastion, tucked, perched, crisp, sweeping, sheer, sunlit, ribbon,
   caught my eye*).
4. Trailing participle clauses (`, framing / highlighting / showing / confirming / rewarding...`).
5. Neat-bow forward-looking closers ("onward to the next camp...") where ending on a concrete image or quote is
   stronger.

Report what still stands out first; once I approve, output updated delimiter-wrapped blocks (`<!-- BEGIN FILE: ... -->`
/ `<!-- END FILE: ... -->`) in clean day or multi-day batches ready for `cairn unbundle --source`.
```

---

### 3.3 Day Chapter Summaries & Trip Intro/Outro (`DayXX_summary.md` & `trip_summary.md`)

Author the upper two narrative layers **bottom-up after Phase 3.2 finishes** so unit boundaries, facts, names, and voice are already final:

1. **Compile the compact summary input bundle (`~75%` smaller than full descriptions by stripping `## Media` lines):**
   ```bash
   cairn units --summary-input
   ```
   Writes `trips/<slug>/output/_bundles/trip_summary_input.md` combining exact GPX route stats, weather/biometrics/energy rollups, non-private `field_notes.md` entries, target summary relative paths, and every audited `## Story`.
2. **Generate `trip_summary.md` and all `DayXX_summary.md` files in one chat** using **Prompt 5**, saving the output to `trips/<slug>/output/_bundles/trip_summaries.md`.
3. **Preview and unpack into `trips/<slug>/descriptions/`:**
   ```bash
   cairn unbundle --summaries --source output/_bundles/trip_summaries.md --dry-run
   cairn unbundle --summaries --source output/_bundles/trip_summaries.md
   ```
   *(To re-bundle existing summaries later for a cross-chapter polish pass, run `cairn bundle --summaries`, edit `output/_bundles/all_summaries_bundle.md`, and unpack with `cairn unbundle --summaries --source output/_bundles/all_summaries_bundle.md`.)*

#### Prompt 5: Suggested Day Summaries & Trip Intro/Outro Prompt

````text
Attached is `trip_summary_input.md`, containing exact GPX & sensor telemetry rollups, all audited `## Story` unit
narratives, and my public `field_notes.md` entries for [Trip Name].

Generate the upper two narrative layers for this trip archive:
1. **`trip_summary.md`** (`## Intro` and `## Outro`) — bookending the full expedition at
   `trips/<slug>/descriptions/trip_summary.md`.
2. **One `DayXX_summary.md` per day** (`## Summary`) — a cohesive chapter opener saved to
   `trips/<slug>/descriptions/<YYYY-MM-DD>/DayXX_summary.md` that pairs with `DayXX_overview_map.jpg` (and is embedded
   as its XMP/IPTC/EXIF caption by `cairn tag`).

### Writing Guidelines
- **Arc, Not Recap:** Do NOT produce a unit-by-unit bullet recap. Each `DayXX_summary.md` should capture the day's
  overall arc—terrain transition, pacing, weather/microclimate shift, standout moments or encounters, physical toll,
  and mood—complementing the individual story units rather than repeating them.
- **Trip Intro & Outro:** `## Intro` sets up the route, goals (including any itinerary pivots or preparation), crew,
  season, and stakes without spoiling the ending. `## Outro` reflects on the complete journey—physical and mental
  payoff, fueling/gear/microclimate lessons learned, standout contrasts, and returning to everyday life.
- **Exact Telemetry & Grounded First-Person Voice:** Use exact mileage, elevation, and date numbers from
  `trip_summary_input.md` (do not recalculate). Write in first person (**I / me / my**, **we / us / our**) with the
  same grounded hiker tone as the audited stories—avoid AI clichés (*tapestry, cathedral, breathtaking, stark, nestled,
  bathed, testament to, prow, ramparts, bastion, tucked, perched, crisp, ribbon*), em-dash chains, and neat-bow
  closers, and do not use inline backticks or raw LaTeX in prose.

### Output File Naming Convention & Schema (`cairn unbundle --summaries` & `cairn tag --strict` Compatible)
Output all files inside a **single fenced Markdown block** (or downloadable `trip_summaries.md` file), wrapping every
file in the exact `<!-- BEGIN FILE: <relpath> -->` and `<!-- END FILE: <relpath> -->` delimiters listed at the top of
`trip_summary_input.md`:

```markdown
<!-- BEGIN FILE: trip_summary.md -->
---
trip: 2026-08_alpine-loop
title: "Alpine Loop: High Passes & Glaciated Basins"
dates: "2026-08-10 → 2026-08-14"
days: 5
distance_mi: 48.50
elevation_gain_ft: 11420
elevation_loss_ft: 11420
tags:
- Alpine Loop
- Backpacking
---

## Intro

First-person expedition setup prose...

## Outro

First-person expedition reflection prose...
<!-- END FILE: trip_summary.md -->

<!-- BEGIN FILE: 2026-08-10/Day01_summary.md -->
---
day: Day01
date: 2026-08-10
title: "Creek Trailhead to Upper Basin Camp"
route: "Creek TH to Upper Basin Camp"
distance_mi: 9.40
elevation_ft: "9,840 → 11,640 ft (net +1,800 ft)"
time: "08:15–16:40 MDT (8h 25m)"
tags:
- Day01
- Alpine Loop
- Upper Basin
---

## Summary

First-person daily chapter arc (comfortably <= 1,900 UTF-8 bytes so IPTC:Caption-Abstract never truncates on
Day01_overview_map.jpg, and <= 2,200 characters).
<!-- END FILE: 2026-08-10/Day01_summary.md -->
```

- **Strict Guardrails:** Every `title` **strictly <= 64 UTF-8 bytes** (`IPTC:ObjectName` cap); every `DayXX_summary.md`
  `## Summary` **<= 1,900 UTF-8 bytes** (hard ceiling `2,000` bytes); `elevation_ft` and `dates` use Unicode `→`.
````

---

## Phase 4: Topographic Cartography, ExifTool Tagging & Static Web Journal

### 4.1 Topographic Map Cards & 3-Tier Camera Viewing Wedges (`cairn maps`)

```bash
cairn maps --all --export-gpx
```

Renders `output/<YYYY-MM-DD>/_maps/DayXX_overview_map.jpg` and `DayXX_YY_map.jpg` using cached basemap tiles (`esri_topo_hybrid`, `usgs_imagery_topo`, `usgs_topo`, `esri_hybrid`, `opentopomap`, or `offline_grid`), USGS 3DEP 10 m DEM vector contours with collision-avoiding elevation labels, USGS GNIS summits/canyons/springs + `waypoints.csv` landmarks, screen-space clustered badges, and optional onX Backcountry GPX 1.1 exports (`--export-gpx`).

- **3-Tier Camera Viewing-Direction Wedges (`core/bearings.py`):** Each plotted photo pin resolves its field-of-view wedge in priority order:
  1. **Tier 1 — EXIF `GPSImgDirection`:** Hardware electronic compass bearing embedded by the camera/phone.
  2. **Tier 2 — Natural-Language Caption Bearings:** When EXIF compass data is absent (common on mirrorless/DSLR bodies), `core/bearings.py` parses directional viewing phrases from that item's `## Media` caption—such as *"Looking northeast..."*, *"facing SSW"*, *"north-northwest view"*, or panoramic sweeps like *"panning from WNW to NNE"*. Built-in **proper-noun guards** ignore capitalized place names (so phrases like *"North Rim"*, *"West Fork"*, or *"South Kaibab"* do not trigger false wedges).
  3. **Tier 3 — Clean Pin:** Frames without hardware compass data or directional viewing phrasing render as clean numbered badges without guessed wedges.
- **`GPS Status` Screenshots:** Telemetry screenshots whose filename stem contains `media.gps_status_token` (`"gps status"`, case-insensitive) remain in the unit folder and `## Media` list for archival completeness while being excluded from map pins by default (`maps.include_gps_status_pins: false`).

### 4.2 Batch Metadata Validation & ExifTool Embedding (`cairn tag`)

```bash
# Final pre-flight check (promotes missing unit/day summaries & >64-byte titles to hard errors)
cairn tag --all --validate-only --strict

# Batch-embed metadata across all unit copies & map cards and verify lossless UTF-8 XMP readback
cairn tag --all --strict --verify
```

*(Order-of-operations tip: Run `cairn maps` **before** `cairn tag` so `DayXX_YY_map.jpg` and `DayXX_overview_map.jpg` exist on disk and receive their `## Story` and `DayXX_summary.md` XMP/IPTC/EXIF descriptions. If you re-render maps later, re-run `cairn tag --all --verify` afterward to re-embed map metadata.)*

Validates every caption and summary before invoking ExifTool in batch `-json=` mode across the localized `output/<date>/DayXX_YY/` media copies, `output/<date>/_maps/DayXX_YY_map.jpg` unit maps (`## Story`), and `DayXX_overview_map.jpg` overview maps (`DayXX_summary.md` when `tagging.tag_overview_maps: true`):

| Semantic Field | JPEG (`.jpg`, `.jpeg`) | TIFF / PNG / HEIC / WebP | Video Containers (`.mp4`, `.mov`, `.m4v`) |
| :--- | :--- | :--- | :--- |
| **Caption / Story Narrative** | `XMP-dc:Description`, `IPTC:Caption-Abstract` (`UTF8`, omitted when `## Story` > `2,000` B on unit maps), `EXIF:ImageDescription`, `EXIF:XPComment` | `XMP-dc:Description` (plus `EXIF:ImageDescription` on `.tif`/`.tiff`, `PNG:Description` on `.png`) | `XMP-dc:Description`, `QuickTime:Description`, `QuickTime:Comment`, `ItemList:Description`, `ItemList:Comment` |
| **Unit / Day Title** (`--write-title`) | `XMP-dc:Title`, `IPTC:ObjectName` (`<= 64` UTF-8 B), `EXIF:XPTitle`, `EXIF:XPSubject` | `XMP-dc:Title` (plus `PNG:Title` on `.png`) | `XMP-dc:Title`, `QuickTime:Title`, `ItemList:Title` |
| **Keywords / Hashtags** (`--write-tags`) | `XMP-dc:Subject`, `IPTC:Keywords`, `EXIF:XPKeywords` | `XMP-dc:Subject` | `XMP-dc:Subject`, `QuickTime:Keywords` |

Passing `--verify` reads back written XMP fields via ExifTool immediately after embedding to confirm UTF-8 round-trip fidelity (preserving em-dashes, degree symbols, and accented characters).

### 4.3 Interactive Static HTML/WebP Journal (`cairn journal`)

```bash
# Zero-duplication local/NAS preview linking full-resolution lightbox items directly to ../<date>/<unit>/
cairn journal --all --media-mode link-local --biometrics --energy --notes

# Standalone EXIF-stripped WebP photo/map bundle ready for public static hosting (videos copied as-is to media/video/)
cairn journal --all --media-mode web
```

`cairn journal` compiles `output/_journal/index.html` powered by `assets/journal/app.js` and the first-party **`CairnMap`** 2D Web Mercator slippy-map engine (`cairn_map.js` + `cairn_map.css`), alongside `.nojekyll` (for GitHub Pages), an EXIF-stripped `1200x630` OpenGraph preview card (`media/og_preview.jpg`, controlled via `journal.base_url` / `journal.og_image`), and `data/trip_data.js` (`window.CAIRN_TRIP = ...` loaded via `<script>` rather than `fetch()` so local `file://` and SMB/NAS shares open cleanly without browser CORS blocks).

- **Chapter Views & Deep Linking:** Switch between `Overview` (full-expedition multi-day map, `trip_summary.md`, and day cards), `Day 1 … Day N` (day summary, telemetry rollup strip, synchronized elevation profile scrubber, and chronological Story Unit cards), and `All Days` continuous reading mode. URL hashes (`#overview`, `#Day02`, `#Day02_03`, `#Day02_03/04`) deep-link directly to any day, Story Unit, or open lightbox plate.
- **Synchronized `CairnMap` & Elevation Scrubber:** Hovering or touch-scrubbing the elevation profile moves a live tracking marker along the 2D topographic route; clicking clustered photo badges or SVG camera FOV wedges highlights the corresponding Story Unit and opens the high-resolution lightbox.
- **Search, Tag Chips & `GPS Status` Toggle:** Filter units live by keyword or `#hashtag` chip, and toggle `GPS Status` screenshots on or off with a dedicated filter chip (controlled on initial load via `journal.show_gps_status_default` or `--no-gps-status-default`).
- **Two-Step `link-local` $\to$ `web` Iteration & NAS Space Cleanup:**
  - **1. Fast workspace preview (`--media-mode link-local`):** Generates 480 px WebP grid thumbnails under `media/thumbs/` once while pointing lightbox plates and videos via relative paths directly to `../<YYYY-MM-DD>/DayXX_YY/`—refreshing `data/trip_data.js` in ~1 second as you refine `descriptions/`.
  - **2. Standalone deploy build (`--media-mode web`, default):** Reuses cached `media/thumbs/` WebPs, transcodes 1920 px lightbox WebPs (`media/full/` and `media/maps/`) with camera EXIF metadata stripped for public static hosting, and copies `.mp4`/`.mov`/`.m4v` video clips unmodified into `media/video/` (strip QuickTime location/device atoms beforehand if publishing raw videos publicly).
  - **3. Optional post-deploy NAS cleanup:** To reclaim several hundred megabytes of duplicate web-sized assets before moving a trip to your NAS after deploying to Cloudflare Pages or GitHub Pages, delete `output/_journal/media/full/` and `output/_journal/media/maps/` and run `cairn journal --all --media-mode link-local` once more.
- **Privacy-by-Default Telemetry Gating:** Ambient weather & tent microclimate badges are included by default (`--weather`), whereas personal physiology (`--biometrics`), caloric/pack modeling (`--energy`), public diary notes (`--notes`), and `[private]` notes (`--private-notes`) are excluded unless explicitly opted in via CLI flags or `trips/<slug>/trip.yml` (`journal.include_biometrics`, `journal.include_energy`, `journal.include_field_notes`, `journal.include_private_notes`).
- **Social Posting Helper (`?social=1`):** Appending `?social=1` to the journal URL (over `file://`, local HTTP preview, or `https://`) activates per-unit social publishing controls: live `## Story` character count against `tagging.instagram_max_chars` (`2,200`), dedicated **Copy ## Story** and **Copy + #Tags** clipboard buttons, per-unit browser `localStorage` **"Posted"** checkboxes, and a top-banner **Hide Posted Units** toggle to track multi-part expedition sharing progress.
- **Graceful Partial-Draft Degradation:** You can run `cairn journal` at any stage of Phase 3 or Phase 4—missing `trip_summary.md`, `DayXX_summary.md`, or unit `DayXX_YY_descriptions.md` files fall back to clean route/telemetry cards so you can preview maps and photo groupings while writing.

---

## Phase 5: Standalone NAS Trip Archival & Disposability of `output/`

Everything inside `trips/<slug>/output/` is disposable build output that can be deleted and regenerated at any time. Once narrative authoring, tagging, and `fuel_log.yml` adjustments are finalized, snapshot the trip's self-contained archival inputs before moving `trips/<slug>/` to long-term NAS storage:

```bash
cairn archive
```

`cairn archive` queries `shared/telemetry.sqlite` (`prefer_sqlite=True`) and materializes four durable artifacts inside `trips/<slug>/`:

1. `weather/weather_samples.csv` — Tall UTC thermo-hygrometer slice (including pre/post-trip indoor baseline calibration window).
2. `biometrics/biometrics_{steps,samples,sleep,activities}.csv` — Tall UTC priority-resolved biometrics slices.
3. `energy/resolved_energy.yml` — Resolved athlete baseline, food-catalog ration totals, and hourly pack-weight trajectory.
4. `trip.lock.yml` — Portable configuration lockfile with all host/workstation paths (`portable=False`) stripped.

With those four artifacts saved inside `trips/<slug>/` alongside `gpx/`, `descriptions/`, `fuel_log.yml`, `field_notes.md`, `waypoints.csv`, and `sources.yml`, any workstation can rebuild `excel`, `weather`, `biometrics`, `energy`, `units`, `maps`, `tag`, and `journal` directly against the NAS path (e.g., `cairn --trip "Z:\Archives\2026-08_alpine-loop" maps --all --offline`)—even without `shared/telemetry.sqlite` or `shared/*.yml`.
