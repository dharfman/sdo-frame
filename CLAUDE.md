# SDO Solar Frame

## What this is
A Python desktop app that displays NASA Solar Dynamics Observatory (SDO) imagery as a fullscreen animated timelapse — like a digital art frame showing the live and historical sun.

## Target platforms
- Development/testing: macOS 15.7.3
- Production target: Raspberry Pi or similar low-power single-board computer connected to a display
- Must eventually run headlessly and loop indefinitely offline

## Tech stack
- Python 3, pygame, Pillow, requests
- concurrent.futures.ThreadPoolExecutor (parallel downloads)
- Background threads for downloading, main thread for rendering
- Virtual environment, requirements.txt

## Project structure
```
sdo_frame.py         # main application (single file currently)
requirements.txt     # dependencies
~/.sdo_frame/cache/  # local image cache (outside repo)
  <wavelength>/
    YYYYMMDD_HHMMSS.jpg
```

## Wavelengths supported
- 0171 (corona), 0193 (corona/flares), 0211 (active regions), 0304 (chromosphere), HMIc (white light)
- Source: sdo.gsfc.nasa.gov/assets/img/browse/YYYY/MM/DD/
- ~120 images/day per wavelength, ~53MB/day total across all wavelengths

## Key CLI flags
--live, --cached (kept for backwards compat, now the default), --clean, --gaps, --clear-cache, --wavelength

**Default mode is offline** — the app plays from local dataset/cache on startup with no network calls.
Pass `--live` to restore background download-on-startup behaviour.

## Key keyboard controls
F (fullscreen), W (wavelength), C (cycle), L (live), E (editor), D (download), V (integrity spot-check), U (dataset update), Q (quit), +/- (speed)

## U key — dataset update flow
Pressing U triggers a staged atomic dataset update:
1. Reads `update_url` from `self._manifest`; shows "No update source configured" if absent.
2. Background thread: connectivity check (HEAD to `update_url`, 3s timeout).
3. Fetches remote `manifest.json`; compares `dataset_version` (YYYY.N.P tuple).
4. If already current, shows "Dataset is up to date (YYYY.N.P)".
5. If newer version available, shows Y/N confirmation prompt at centre-screen.
   - Y: proceeds; any other key (or 60s timeout): shows "Update cancelled".
6. Streams `<base_url>/<dataset_id>.tar.gz` to `~/.sdo_frame/update-staging/` with MB progress.
7. Verifies SHA-256 against `archive_sha256` in remote manifest (skipped with warning if null).
8. Unpacks archive; renames extracted root to `update-staging/dataset/`.
9. Validates staged dataset (manifest fields + checksums chain).
10. Atomic swap: deletes old `dataset-backup/`, renames `dataset/` → `dataset-backup/`, renames `update-staging/dataset/` → `dataset/`.
11. Post-swap validation; on failure: auto-rollback to backup if available, else cache-only fallback.
12. On success: reloads manifest, playlist, shows "Dataset updated to YYYY.N.P" for 5s.
Pressing U while an update is already running shows "Update already in progress".

## Code style
- PEP8, type hints preferred
- Keep functions focused and small
- Avoid heavy dependencies — must run on low-power hardware eventually

## Current status
Working single-file prototype on macOS. Core playback, download, caching, and 
frame editing implemented. Surface pre-loader and cross-platform font fallback 
complete. Pi performance groundwork in progress.

## Architecture decisions

- **Data loading priority:** user dataset (`~/.sdo_frame/dataset/`) → bundled dataset (`./dataset/` or `/opt/sdo_frame/dataset/`) → live NASA download → no-data placeholder. Playlist merges bundled + user dataset + rolling cache into one sorted list.
- **Two-tier storage:** bundled dataset (read-only, ships with device) stays separate from user-updated dataset (`~/.sdo_frame/dataset/`) and rolling live cache (`~/.sdo_frame/cache/`).
- **Manifest:** `manifest.json` (small, always loaded) + `checksums.json` (loaded only for integrity checks). Schema includes `dataset_id`, `dataset_version` (YYYY.N.P), `resolution_px`, `frame_counts`, `update_url` (null until remote update URL is set), `archive_sha256` (SHA-256 of the `.tar.gz` archive; null if not generated — hash check is skipped with a warning).
- **Update flow:** staged atomic swap — downloads to `~/.sdo_frame/update-staging/`, verified, then renamed into place. Previous dataset kept as `dataset-backup/` for one-generation rollback.
- **Update host:** GitHub Releases (deferred — implement local loading first).
- **Dataset scope:** automated weekly snapshots (52 Sundays/year, all wavelengths including HMIc) + manually curated highlights subset for device shipments.
- **Pre-scale resolution:** ship at native 1024px for now; re-run prescale tooling once Pi display hardware is locked.
- **Bundled dataset path:** `./dataset/` relative to script for prototype; `/opt/sdo_frame/dataset/` when packaging for distribution.
- **Auto-update:** manual only via `U` key. No silent network calls. Optional status badge after user triggers a version check.
- **GitHub:** https://github.com/dharfman/sdo-frame — `--update-url` for manifest generation should be `https://github.com/dharfman/sdo-frame/releases/latest/download/manifest.json`

## Data facts
- AIA wavelengths (0171, 0193, 0211, 0304): ~10min cadence, ~130 frames/day
- HMIc: 15min cadence, ~87-96 frames/day
- All wavelengths cover same time window (midnight → ~21:30-21:50 UTC)
- Timestamps reflect actual observation time, not synchronized clock
- MAX_CACHE = 130 is calibrated for AIA and correct
- sdo_frame.py:217 comment says "12 min cadence" — accurate for AIA but not HMI, update if that comment is ever revised
- Per-wavelength MAX_CACHE is a future option if needed

## Active TODOs

### Offline-first architecture
- [x] Implement manifest-aware three-source playlist loader (user dataset + bundled dataset + rolling cache, merged and deduplicated by stem, chronologically sorted)
- [x] Fix `_preload_surfaces()` / `_reload_playlist()` drift — preloader now iterates the provided playlist snapshot rather than re-scanning the cache directory
- [x] Staged atomic dataset swap (update flow: stage → verify → rename → backup)

### Hardware / Pi
- [ ] Raspberry Pi hardware targeting and constraints
- [ ] Pre-scale images to display resolution on download — see PI-PERF comments in sdo_frame.py `_load_surface()`.  Would let the thumbnail() call become a no-op and shrink cache files on disk.
- [x] Bundle a monospace .ttf in assets/fonts/ for pixel-perfect font rendering on Pi — IBMPlexMono-Regular.ttf bundled; loaded via `pygame.font.Font` with system-font fallback chain

### Performance
- [x] Preload all wavelengths eagerly at boot — `_run_boot_preload()` runs on the main thread before the event loop, iterates all 5 wavelengths via `_merge_playlist()`, loads every frame into `_surface_cache`, and shows a logo + progress bar (boot screen approach). `_start_preload()` / `_preload_surfaces()` are unchanged and still handle post-boot cache warming per active wavelength.
- [ ] Surface cache is keyed by Path and sized to the current screen resolution.  A future "pre-scale on download" optimisation could remove the screen-size dependency and let a single set of Surfaces survive window resizes without invalidation.
  - **Known limitation:** `_start_preload()` clears `_surface_cache` on wavelength switch and window resize. On Mac dev, a window resize will wipe the boot-warmed cache, causing cold-load stutter on inactive wavelengths until they are visited. Not a production concern — Pi runs at fixed resolution.

## Completed

### Five-tool dataset pipeline (complete)
- [x] tools/download_dataset.py — download weekly snapshots from NASA browse pages for a date range; resumable, parallel, per-date skip if already complete
- [x] tools/validate_dataset.py — five defect-detection passes (zero_byte, corrupt, duplicate_stem, unparseable_stem, gap); report + optional --fix
- [x] tools/prescale_images.py — resize dataset images to target resolution using LANCZOS; skip-existing for resumable runs; deferred until Pi display hardware locked
- [x] tools/generate_manifest.py — scan dataset dir, compute SHA-256 per file, write manifest.json (key-ordered, no sort_keys) + checksums.json (files sorted); checksums_sha256 in manifest is the SHA-256 of checksums.json as written, forming an integrity chain; LF line endings enforced for hash stability across platforms; `--archive-sha256 TEXT` optional flag writes `archive_sha256` field (null if omitted)
- [x] tools/package_dataset.py — three-step pre-packaging verification (manifest fields, checksums.json hash vs manifest, 5% random spot-check with --seed for reproducibility); single-pass archive creation writing tar.gz + zip simultaneously from one file read per image; internal paths rooted at dataset_id; --dry-run computes and prints everything but writes nothing; --force skips overwrite prompt

### App
- [x] Manifest-aware playlist loader — `_load_dataset_manifest()` (standalone helper) searches three paths, validates manifest fields, chain-verifies checksums.json. Returns `(dataset_dir, status, manifest_dict)` 3-tuple (extended from 2-tuple to expose parsed manifest to `__init__`). Validation logic extracted into `_validate_manifest_dir(dataset_dir)` → `(ok, reason, manifest_dict)` so the update flow can reuse it without path-searching. Results stored in `self._dataset_dir`, `self._dataset_status`, and `self._manifest`. Runs once in `__init__` before the event loop.
- [x] Three-source playlist merge — `_merge_playlist()` merges user dataset, bundled dataset, and rolling cache; deduplicates by stem (first source wins); chronological sort. Falls back to cache-only when `_dataset_dir` is None.
- [x] `_preload_surfaces()` drift fix — now accepts `playlist: list[Path]` parameter; `_start_preload()` passes a snapshot of `self._playlist` so preloader and playlist are always in sync.
- [x] V key integrity spot-check — `_start_verify()` samples 5% of checksums.json (min 1, max 20 files) in a background thread; progress and result shown in the overlay for 5 s.
- [x] U key staged atomic dataset update — `_start_update()` / `_update_flow()`: background thread handles connectivity check, remote manifest fetch, version comparison, Y/N confirmation (via `threading.Event`), streaming download with progress overlay, sha256 verification, tarfile unpack, staged validation, atomic rename swap, post-swap validation with auto-rollback, cache-only fallback. `_update_lock` prevents concurrent updates. New instance variables: `_manifest` (parsed manifest dict), `_update_status` (overlay text), `_update_awaiting_confirm` (Y/N intercept flag), `_update_confirmed`, `_update_confirm_event`, `_update_lock`.
- [x] `generate_manifest.py` — added `--archive-sha256 TEXT` optional flag; writes `archive_sha256` field to `manifest.json` (null if not provided, hash check skipped with warning).
- [x] Dataset status badge in overlay — `[no dataset]` or `[dataset error]` shown bottom-left when `_dataset_status != "ok"`.
- [x] Investigate wavelength frame count discrepancy and cadence differences — Not a bug — AIA instruments (0171, 0193, 0211, 0304) publish at ~10min cadence (~130 frames/day, capped by MAX_CACHE). HMI Continuum (HMIc) is a separate instrument at 15min cadence (~87-96 frames/day). Frame counts are expected to differ. MAX_CACHE=130 is correct for AIA; HMIc will naturally produce fewer frames.
- [x] Cross-platform font fallback chain — no longer depends on macOS "Menlo" font
- [x] HMIc casing bug fixed — `sdo_frame.py` and `tools/download_dataset.py` had `"HMIIC"` (wrong); corrected to `"HMIc"` to match NASA naming and all other tools. `SDOFrame.__init__()` auto-migrates `~/.sdo_frame/cache/HMIIC/` → `HMIc/` on startup if the old directory exists.
- [x] Surface pre-load at wavelength load time (PI-PERF).  Implemented as async background thread (`_preload_surfaces` / `_start_preload`).  Chosen over synchronous preload because a full wavelength is ~124 frames × ~50 ms/frame decode = several seconds; blocking the UI for that would be unacceptable.  A generation counter (`_preload_gen`) cancels in-flight preloads when the wavelength switches or the window is resized (since surfaces are scaled to screen dimensions).  Render loop and editor both check `_surface_cache` first and fall back to `_load_surface()` for frames not yet cached.
- [x] Overlay key hints split into two rows — single 1,260px string replaced with two ~600px rows (`L=live…+/-=speed` / `D=download…Q=quit`); mode badge and top-right info nudged to y=14 to vertically centre between rows. `OVERLAY_MARGIN_X` and `OVERLAY_TOP_Y` constants extracted.
- [x] `DEFAULT_FRAME_DELAY_MS = 51` — named constant for startup frame delay, in the overlay-layout constants block; `self._tl_ms` initialised to this value. `+`/`-` keys adjust from current value at runtime.
- [x] `CYCLE_SECONDS_PER_WL = 300` (5 min per wavelength; was 3 during testing) — cycle mode (C key) switches wavelength every N seconds of elapsed playback time, not at playlist wrap. `self._cycle_elapsed_ms` accumulates real wall-clock `dt` each tick (outside the `self._playlist` guard), so the timer advances even when the current wavelength has an empty playlist (e.g. HMIc with no cached data). Resets on switch and when cycle is toggled off. `_switch_wavelength()` position-preservation logic unchanged.
- [x] Cycle mode stall on empty playlists fixed — cycle elapsed timer was inside the `self._playlist` frame-advance guard; moved outside so it runs every tick via `dt`. HMIc (no cached data) was the wavelength causing the hard stall; cycle now skips through it after `CYCLE_SECONDS_PER_WL` seconds.
- [x] Skip empty wavelengths in W key and cycle mode — `_switch_wavelength()` now loops forward (up to `len(WAVELENGTHS)` iterations) via `_wavelength_has_frames(wl)` until it finds a wavelength with data. If all wavelengths are empty, it restores the original index and flashes "No data available" for 3s via `_verify_status`. W key uses `_switch_wavelength()` so gets this behaviour for free.

## Product vision (not yet built)
- Devices ship pre-loaded with cleaned, curated SDO dataset
- Manifest-based annual updates — user-triggered by default, auto-update opt-in
- App works indefinitely offline once loaded

## Session notes
Update this file after each session with completed TODOs and new discoveries.
