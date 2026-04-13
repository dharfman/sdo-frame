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
--cached, --clean, --gaps, --clear-cache, --wavelength

## Key keyboard controls
F (fullscreen), W (wavelength), C (cycle), L (live), E (editor), D (download), Q (quit), +/- (speed)

## Code style
- PEP8, type hints preferred
- Keep functions focused and small
- Avoid heavy dependencies — must run on low-power hardware eventually

## Current status
Working single-file prototype on macOS. Core playback, download, caching, and 
frame editing implemented. Surface pre-loader and cross-platform font fallback 
complete. Pi performance groundwork in progress.

## Known issues
- Frame count varies between wavelengths (0171 ~124 frames, others fewer) — NASA archive has different cadences per wavelength. Not yet investigated.

## Active TODOs
- [ ] Investigate wavelength frame count discrepancy and cadence differences
- [ ] Design self-hosted curated dataset architecture
- [ ] Manifest-based annual dataset update system
- [ ] Dataset cleaning/curation tooling for pre-loaded device shipments
- [ ] Offline-first architecture (pre-loaded dataset vs. live NASA downloads)
- [ ] Raspberry Pi hardware targeting and constraints
- [ ] Pre-scale images to display resolution on download — see PI-PERF comments in sdo_frame.py `_load_surface()`.  Would let the thumbnail() call become a no-op and shrink cache files on disk.
- [ ] Bundle a monospace .ttf in assets/fonts/ for pixel-perfect font rendering on Pi — see TODO comment in `SDOFrame.__init__()`
- [ ] Preload all wavelengths eagerly in the background (currently only the active wavelength is preloaded; switching wavelength starts a fresh preload from zero, which causes a brief cold-load stutter on slow storage)
- [ ] Surface cache is keyed by Path and sized to the current screen resolution.  A future "pre-scale on download" optimisation could remove the screen-size dependency and let a single set of Surfaces survive window resizes without invalidation.

## Completed
- [x] Cross-platform font fallback chain — no longer depends on macOS "Menlo" font
- [x] Surface pre-load at wavelength load time (PI-PERF).  Implemented as async background thread (`_preload_surfaces` / `_start_preload`).  Chosen over synchronous preload because a full wavelength is ~124 frames × ~50 ms/frame decode = several seconds; blocking the UI for that would be unacceptable.  A generation counter (`_preload_gen`) cancels in-flight preloads when the wavelength switches or the window is resized (since surfaces are scaled to screen dimensions).  Render loop and editor both check `_surface_cache` first and fall back to `_load_surface()` for frames not yet cached.

## Product vision (not yet built)
- Devices ship pre-loaded with cleaned, curated SDO dataset
- Manifest-based annual updates — user-triggered by default, auto-update opt-in
- App works indefinitely offline once loaded

## Session notes
Update this file after each session with completed TODOs and new discoveries.
