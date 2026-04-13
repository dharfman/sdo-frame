# SDO Solar Frame — Offline-First Architecture Notes

*Design session — no code written. Last updated: 2026-04-13.*

---

## 1. Data Loading Priority Order

The app needs a clear hierarchy so it can always show something, even on a
freshly-unboxed Pi with no network. The guiding principle: **never block the
render loop on a network check**. All source-resolution happens at startup
before playback begins.

### Proposed hierarchy (checked in this order)

| Priority | Source | Location | Writable? |
|---|---|---|---|
| 1 | **User dataset** | `~/.sdo_frame/dataset/` | Yes |
| 2 | **Bundled dataset** | `<install_prefix>/dataset/` | No (read-only) |
| 3 | **Live NASA download** | Populates user cache, then user dataset | Yes |
| 4 | **No-data placeholder** | Rendered in-app | — |

**Why this order:**

- The user dataset (priority 1) is the result of a user-triggered update — it
  contains the most recently curated data and should always win over the factory
  set.
- The bundled dataset (priority 2) is what ships on the SD card. It is never
  deleted or overwritten — it is the permanent fallback.
- Live NASA download (priority 3) is opportunistic. It supplements whatever
  dataset is active with recent frames, landing in `~/.sdo_frame/cache/<wl>/`.
- If no frames exist anywhere for a wavelength, render a black frame with a
  "No data — press D to download" overlay instead of crashing.

### Playlist construction

At wavelength load time the app builds a unified sorted playlist by merging
frames from all available sources:

```
playlist = sorted(
    user_dataset/<wl>/*.jpg  (if exists)
    OR bundled_dataset/<wl>/*.jpg  (if user dataset absent)
    +  ~/.sdo_frame/cache/<wl>/*.jpg   (always appended if present)
)
```

The cache dir (`~/.sdo_frame/cache/`) continues to accumulate live downloads
and remains separate from both dataset tiers. This keeps the rolling recent
window independent of the curated historical dataset.

### Startup decision tree

```
app starts
│
├─ does ~/.sdo_frame/dataset/manifest.json exist?
│    yes → use as primary dataset dir
│    no  → does <install_prefix>/dataset/manifest.json exist?
│              yes → use as primary dataset dir
│              no  → dataset_dir = None  (cache-only mode)
│
├─ does ~/.sdo_frame/cache/<wl>/ have frames? → append to playlist
│
├─ is_online() AND NOT --cached?
│    yes → start background download thread (populates cache)
│
└─ playlist empty?
     yes → show "no data" placeholder for this wavelength
```

---

## 2. Dataset Format

### Two tiers of storage

**Bundled dataset** — factory-loaded, read-only, ships on the SD card:

```
/opt/sdo_frame/dataset/          ← Pi system path (read-only)
  manifest.json
  checksums.json
  0171/
    20240107_000000.jpg
    20240107_001200.jpg
    ...
  0193/
    ...
  0211/
    ...
  0304/
    ...
  HMIIC/
    ...
```

**User dataset** — downloaded via the update mechanism, writable:

```
~/.sdo_frame/dataset/            ← user's upgraded copy
  manifest.json
  checksums.json
  0171/
    ...
```

**Rolling cache** — live NASA downloads, unchanged from today:

```
~/.sdo_frame/cache/
  0171/
    YYYYMMDD_HHMMSS.jpg
  ...
```

### Install prefix resolution

The app resolves `<install_prefix>` at runtime in this order:

1. `SDO_DATASET_DIR` environment variable (for testing/overrides)
2. `<script_dir>/dataset/` — works for dev checkout and simple Pi deployment
3. `/opt/sdo_frame/dataset/` — canonical Pi system path
4. `~/Library/Application Support/sdo_frame/dataset/` — macOS fallback

### File naming

Image filenames are identical to the current cache convention:
`YYYYMMDD_HHMMSS.jpg`. No suffix change needed — the existing `history()`
sort-by-name logic works without modification.

### Image resolution in bundled datasets

Curated datasets are **pre-scaled to a target display resolution** at packaging
time — not to the 1024px NASA browse size. This makes two things cheaper on Pi:

- `_load_surface()` thumbnail call becomes a near-no-op (image already fits)
- Disk usage per frame drops significantly for lower-res displays

The manifest records the resolution the images were scaled to. The app can
detect a mismatch (e.g., 720p dataset on a 1080p screen) and fall back to
software scaling, or warn the user during an update check.

### Curated dataset scope

A full year of all five wavelengths at full 10-min cadence is ~47,000 frames
(~12 GB at 1024px). For a first version, a more practical scope is:

- 52 complete days (one per week, selected for solar interest)
- All five wavelengths
- Pre-scaled to 1920×1080
- Estimated: ~52 × 130 × 5 × ~40 KB = ~1.4 GB

This fits comfortably on a 16 GB SD card alongside the OS and app, and gives
a full year of visual variety.

---

## 3. Manifest Design

### Two-file approach

**`manifest.json`** — always loaded at startup, small:

```json
{
  "manifest_version": 1,
  "dataset_id": "sdo-annual-2024",
  "dataset_version": "2024.1.0",
  "created_at": "2025-01-15T00:00:00Z",
  "description": "SDO Annual Curated Dataset 2024 — 52 weekly snapshots",
  "resolution_px": 1920,
  "wavelengths": ["0171", "0193", "0211", "0304", "HMIIC"],
  "date_range": {
    "start": "2024-01-07",
    "end": "2024-12-29"
  },
  "frame_counts": {
    "0171": 6552,
    "0193": 6396,
    "0211": 6344,
    "0304": 6188,
    "HMIIC": 4368
  },
  "total_frames": 29848,
  "total_size_bytes": 1193920000,
  "checksums_file": "checksums.json",
  "checksums_sha256": "e3b0c44298fc1c149afb..."
}
```

**`checksums.json`** — loaded only during integrity checks and update
verification:

```json
{
  "manifest_version": 1,
  "dataset_version": "2024.1.0",
  "files": {
    "0171": {
      "20240107_000000.jpg": {"sha256": "a1b2c3...", "size_bytes": 41280},
      "20240107_001200.jpg": {"sha256": "d4e5f6...", "size_bytes": 39944}
    },
    "0193": { ... },
    "0211": { ... },
    "0304": { ... },
    "HMIIC": { ... }
  }
}
```

### Field rationale

| Field | Purpose |
|---|---|
| `manifest_version` | Schema evolution — lets the app reject manifests it can't parse |
| `dataset_id` | Stable identifier for a dataset series (used in update checks) |
| `dataset_version` | Semver-style `YYYY.N.P` — YYYY = year, N = edition, P = patch for corrections |
| `resolution_px` | Width the images were pre-scaled to; app uses this to decide if rescaling is needed |
| `frame_counts` | App can populate the playlist from the manifest without a filesystem glob |
| `checksums_sha256` | Hash of `checksums.json` itself — lets the app verify the checksum file before trusting it |

### Version comparison

`dataset_version` uses `YYYY.N.P` (e.g. `2024.1.0`, `2024.2.0`, `2024.2.1`).
The update check fetches a remote manifest, splits on `.`, and compares as
integer tuples. No semver library needed.

---

## 4. Update Flow

### How the app knows an update is available

A remote "current version" manifest lives at a stable URL chosen at build time
(a constant in the app, overridable via config). On startup — or when the user
presses `U` — the app fetches only this small manifest (~1 KB) and compares
`dataset_version` against the installed manifest. No polling; user-triggered
by default.

An `auto_update_check: true` config option (in a future `~/.sdo_frame/config.toml`)
can make the startup check happen automatically.

### Download without interrupting playback

```
user presses U
│
├─ fetch remote manifest.json (main thread, fast)
│
├─ compare versions
│    same → "Dataset is up to date" overlay, done
│    newer → "New dataset available: 2025.1.0 (1.4 GB). Download? [Y/N]"
│
├─ user confirms → start background download thread
│
│  background thread:
│  ├─ create ~/.sdo_frame/update-staging/2025.1.0/
│  ├─ write download.state (records which files are done → enables resume)
│  ├─ download manifest.json + checksums.json first
│  ├─ for each wavelength, for each file listed in checksums.json:
│  │    skip if already in download.state as completed
│  │    download to staging dir
│  │    verify sha256 immediately after each file
│  │    update download.state
│  │    update progress bar (existing UI overlay pattern)
│  └─ on completion: write staging/DOWNLOAD_COMPLETE sentinel file
│
└─ main thread continues rendering existing dataset uninterrupted
```

### Swap-in (atomic handoff)

Triggered automatically once `DOWNLOAD_COMPLETE` is detected, or on next
startup if the app was quit mid-session (the staging dir + `download.state`
survive restarts for resume).

```
staging/DOWNLOAD_COMPLETE detected
│
├─ verify checksums.json against checksums_sha256 in manifest
├─ spot-check 10 random files against their sha256 entries
├─ if any check fails → delete staging, show error, abort
│
├─ if ~/.sdo_frame/dataset/ exists:
│    rename → ~/.sdo_frame/dataset-backup/   (one-generation rollback)
│
├─ rename ~/.sdo_frame/update-staging/2025.1.0/ → ~/.sdo_frame/dataset/
├─ delete download.state
│
└─ show "Update applied — new dataset loaded" overlay
   next wavelength switch picks up the new dataset automatically
   (no restart required)
```

### Rollback

If a frame fails to decode from the new dataset, the app falls back to
`~/.sdo_frame/dataset-backup/` for that wavelength. A manual rollback option
can be added later. Only one backup generation is kept to avoid SD card bloat.

### Interrupted downloads

`download.state` is a newline-delimited list of completed file paths (relative
to the staging dir). On resume the downloader skips any path already listed.
This makes interrupted downloads trivially resumable with no extra logic.

---

## 5. Curation Tooling

All tools live in `tools/`. They are standalone scripts with no imports from
`sdo_frame.py` — the curation pipeline runs on a developer machine, not on the
Pi.

### `tools/download_dataset.py`

Downloads images from the NASA SDO browse server for a specified date range.
Equivalent to running `ArchiveCache.backfill()` in batch mode.

```
python tools/download_dataset.py \
  --start 2024-01-07 \
  --end   2024-12-29 \
  --days-of-week sun \       # only download Sundays (for weekly snapshot dataset)
  --wavelengths 0171,0193,0211,0304,HMIIC \
  --output-dir ./build/raw/ \
  --workers 8
```

Key flags: `--start`, `--end`, `--days-of-week` (for sparse sampling),
`--wavelengths`, `--output-dir`, `--workers`, `--resume` (skip already-present files).

### `tools/validate_dataset.py`

Runs the three defect-detection passes from `ArchiveCache.clean()` against a
dataset directory and reports results. Does not delete by default.

```
python tools/validate_dataset.py --dataset-dir ./build/raw/ --fix
```

Outputs a per-wavelength report:
```
0171: 6552 frames — 0 corrupt, 2 duplicate, 1 gap_neighbour  [3 deleted]
0193: 6396 frames — 0 corrupt, 0 duplicate, 0 gap_neighbour
...
```

Key flags: `--dataset-dir`, `--fix` (actually delete defects), `--report-only`
(default), `--wavelengths`.

### `tools/prescale_images.py`

Resizes all JPEGs in a dataset directory to a target resolution. Writes scaled
images to an output directory (never modifies originals in place).

```
python tools/prescale_images.py \
  --dataset-dir ./build/raw/ \
  --output-dir  ./build/scaled-1920/ \
  --width 1920 --height 1080 \
  --workers 8
```

Uses `Image.thumbnail()` with `LANCZOS` resampling. Preserves directory
structure (`<wl>/YYYYMMDD_HHMMSS.jpg`). Reports compression ratio achieved.

Key flags: `--dataset-dir`, `--output-dir`, `--width`, `--height`, `--quality`
(JPEG quality, default 85), `--workers`.

### `tools/generate_manifest.py`

Scans a finished dataset directory, counts frames, computes SHA-256 for every
file, and writes `manifest.json` + `checksums.json` into the dataset root.

```
python tools/generate_manifest.py \
  --dataset-dir  ./build/scaled-1920/ \
  --dataset-id   sdo-annual-2024 \
  --dataset-version 2024.1.0 \
  --description "SDO Annual Curated Dataset 2024 — 52 weekly snapshots" \
  --resolution   1920
```

This is the most expensive step (SHA-256 of every frame). Run last, after
scaling and validation are complete. Outputs size in `manifest.json` are
computed from actual file sizes on disk.

Key flags: `--dataset-dir`, `--dataset-id`, `--dataset-version`,
`--description`, `--resolution`.

### `tools/package_dataset.py`

Verifies a manifest exists and is internally consistent, then creates a
distributable archive.

```
python tools/package_dataset.py \
  --dataset-dir ./build/scaled-1920/ \
  --output      ./dist/sdo-annual-2024-v2024.1.0.tar.gz \
  --format      tar.gz
```

Before archiving: verifies `manifest.json` is present, verifies
`checksums.json` matches the `checksums_sha256` in the manifest, and spot-
checks 20 random files. Fails loudly if anything is wrong.

Key flags: `--dataset-dir`, `--output`, `--format` (`tar.gz` or `zip`).

### Full pipeline

A `tools/Makefile` (or `tools/build_dataset.sh`) chains these together:

```makefile
YEAR      = 2024
VERSION   = 2024.1.0
RAW_DIR   = ./build/raw
SCALED    = ./build/scaled-1920
DIST      = ./dist/sdo-annual-$(YEAR)-v$(VERSION).tar.gz

download:
	python tools/download_dataset.py --start $(YEAR)-01-07 --end $(YEAR)-12-29 \
	  --days-of-week sun --output-dir $(RAW_DIR)

validate:
	python tools/validate_dataset.py --dataset-dir $(RAW_DIR) --fix

prescale:
	python tools/prescale_images.py --dataset-dir $(RAW_DIR) \
	  --output-dir $(SCALED) --width 1920 --height 1080

manifest:
	python tools/generate_manifest.py --dataset-dir $(SCALED) \
	  --dataset-id sdo-annual-$(YEAR) --dataset-version $(VERSION) \
	  --resolution 1920

package:
	python tools/package_dataset.py --dataset-dir $(SCALED) --output $(DIST)

all: download validate prescale manifest package
```

---

## Decisions on Open Questions

*Recorded 2026-04-13.*

### Q1: Update host — GitHub Releases, deferred

Use GitHub Releases as the eventual update host. **Not implementing remote
update checks yet.** Focus first on local dataset loading (two-tier storage
and merged playlist). Remote version check is a separate session once local
loading is solid.

Impact on tooling: `generate_manifest.py` does not need a distribution URL
baked in at this stage. Leave a `"update_url": null` placeholder field in
`manifest.json` so the schema is forward-compatible.

### Q2: Dataset scope — automated weekly + manually curated highlights

Two modes, both supported:

- **Automated weekly** — `download_dataset.py` downloads all five wavelengths
  for every Sunday in a given year (52 days). This is the developer/refresh
  workflow: run once a year to get a fresh full-year weekly snapshot set.
- **Manually curated highlights** — a hand-picked subset of days selected for
  solar interest (flares, prominences, eclipses). This smaller set ships with
  devices. Curation is a manual step after the weekly download completes:
  choose which days to include, run `package_dataset.py` against that subset.

HMIc is **included** in both modes. The `--days-of-week` flag on
`download_dataset.py` handles the every-Sunday pattern. A future
`--date-list FILE` flag can accept a hand-curated list of dates for the
highlights workflow.

### Q3: Pre-scale resolution — ship at native 1024px for now

Ship datasets at the native NASA browse resolution (1024px wide). The
`prescale_images.py` tool is still built but not run as part of the default
pipeline until Pi display hardware is locked in. When the target resolution
is confirmed, re-run `prescale_images.py` against the validated dataset and
regenerate the manifest.

The `resolution_px: 1024` field in `manifest.json` lets the app detect this
and apply software scaling as needed. No changes to the manifest schema.

### Q4: Bundled dataset path — `./dataset/` for prototype, `/opt/sdo_frame/` for distribution

- **Prototype (now):** `./dataset/` relative to `sdo_frame.py`. No install
  step required. Works for development and early Pi testing by dropping the
  directory next to the script.
- **Distribution (later):** `/opt/sdo_frame/dataset/` as the canonical system
  path. Formalised when packaging for distribution (separate session).

The runtime resolution order already handles both: `./dataset/` is checked
before `/opt/sdo_frame/dataset/`, so the prototype path wins during
development and the system path takes over once installed.

### Q5: Auto-update — manual only, optional status badge

- Updates are **user-triggered only** (press `U`).
- **No silent network calls** at startup or during playback.
- A status indicator (badge or overlay line) is shown when an update is
  available, but only after the user has manually triggered a version check.
- Rationale: this is a display appliance. Unexpected network activity or
  pauses during playback would be jarring. The user decides when to check.
