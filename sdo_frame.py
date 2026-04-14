#!/usr/bin/env python3
"""
SDO Solar Frame
---------------
Displays a time-lapse of the sun using NASA Solar Dynamics Observatory images.

By default it plays a rolling archive. All images are cached locally so the
viewer works without internet.

Usage:
  python sdo_frame.py            # auto-download new images on startup
  python sdo_frame.py --cached   # use cached images only, skip downloading

Controls:
  Esc / Q   Quit
  F         Toggle fullscreen
  L         Toggle live / archive mode
  W         Cycle wavelength
  ← / →     Step one frame  (archive mode)
  + / -     Speed up / slow down (no minimum)
  D         Toggle auto-download on/off
"""

import hashlib
import json
import random
import re
import sys
import time
import socket
import argparse
import threading
from pathlib import Path
from datetime import datetime, timedelta, date
from typing import Optional
from concurrent.futures import ThreadPoolExecutor, as_completed

import pygame
import requests
from PIL import Image

# ── Configuration ─────────────────────────────────────────────────────────────

WAVELENGTHS = ["0171", "0304", "0193", "0211", "HMIIC"]
WAVELENGTH_LABELS = {
    "0171":  "171 Å — Quiet Corona",
    "0193":  "193 Å — Corona & Hot Flares",
    "0211":  "211 Å — Active Regions",
    "0304":  "304 Å — Chromosphere",
    "HMIIC": "HMI Continuum — White Light",
}
DEFAULT_WL     = "0171"
RESOLUTION     = "1024"
ARCHIVE_DAYS   = 1       # rolling days of archive to keep & display
TIMELAPSE_MS   = 1       # ms per frame (adjustable with +/-)
LIVE_REFRESH_S = 900     # seconds between live image downloads
DOWNLOAD_WORKERS = 8    # parallel download threads
MAX_CACHE      = ARCHIVE_DAYS * 130

CACHE_DIR = Path.home() / ".sdo_frame" / "cache"

SDO_BASE   = "https://sdo.gsfc.nasa.gov"
BROWSE_URL = SDO_BASE + "/assets/img/browse/{y}/{m}/{d}/"
LATEST_URL = SDO_BASE + "/assets/img/latest/latest_{res}_{wl}.jpg"

# Progress bar colours
BAR_BG    = (30,  30,  30)
BAR_FILL  = (40, 100, 180)
BAR_DONE  = (40, 160,  80)
TEXT_DIM  = (80,  80,  80)
TEXT_MID  = (160, 160, 160)
TEXT_BRT  = (220, 220, 220)


# ── Connectivity ──────────────────────────────────────────────────────────────

def is_online() -> bool:
    try:
        socket.setdefaulttimeout(3)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.connect(("8.8.8.8", 53))
        return True
    except OSError:
        return False


# ── Archive cache ─────────────────────────────────────────────────────────────

class ArchiveCache:
    """
    Cache layout:
        ~/.sdo_frame/cache/<wavelength>/<YYYYMMDD_HHMMSS>.jpg

    Archive filenames on the SDO browse server:
        YYYYMMDD_HHMMSS_1024_0171.jpg
    """

    def __init__(self, cache_dir: Path = CACHE_DIR):
        self.root = cache_dir
        self.root.mkdir(parents=True, exist_ok=True)
        for wl in WAVELENGTHS:
            (self.root / wl).mkdir(exist_ok=True)

    def _stem_set(self, wl: str) -> set:
        return {p.stem for p in (self.root / wl).glob("*.jpg")}

    def cached_dates(self, wl: str) -> set:
        return {p.stem[:8] for p in (self.root / wl).glob("*.jpg")}

    def _list_browse_day(self, wl: str, day: date) -> list[str]:
        url = BROWSE_URL.format(y=day.strftime("%Y"), m=day.strftime("%m"), d=day.strftime("%d"))
        try:
            r = requests.get(url, timeout=15)
            r.raise_for_status()
        except Exception as e:
            print(f"[archive] listing failed {day} {wl}: {e}", file=sys.stderr)
            return []
        pattern = re.compile(
            rf'\b({day.strftime("%Y%m%d")}_\d{{6}}_{RESOLUTION}_{re.escape(wl)}\.jpg)\b'
        )
        return pattern.findall(r.text)

    def backfill(self, wl: str, days: int = ARCHIVE_DAYS,
                 progress_cb=None) -> int:
        """
        Download missing images for the last `days` days.

        progress_cb(done, total, label) is called after each image.
        Returns total images newly saved.
        """
        today = date.today()
        have  = self._stem_set(wl)

        # ── Pass 1: enumerate all missing files across all days ───────────────
        work: list[tuple[str, str]] = []   # (url, stem)
        for i in range(days - 1, -1, -1):
            day   = today - timedelta(days=i)
            files = self._list_browse_day(wl, day)
            base  = BROWSE_URL.format(
                y=day.strftime("%Y"), m=day.strftime("%m"), d=day.strftime("%d")
            )
            for fname in files:
                stem = fname[: fname.rfind("_" + RESOLUTION)]
                if stem not in have:
                    work.append((base + fname, stem))

        total = len(work)
        saved = 0
        lock  = threading.Lock()

        if progress_cb:
            progress_cb(0, max(total, 1), "Scanning…")

        # ── Pass 2: parallel download ─────────────────────────────────────────
        def _download(url: str, stem: str) -> bool:
            try:
                r = requests.get(url, timeout=20)
                r.raise_for_status()
                dest = self.root / wl / f"{stem}.jpg"
                dest.write_bytes(r.content)
                return True
            except Exception as e:
                print(f"[archive] download failed {url}: {e}", file=sys.stderr)
                return False

        with ThreadPoolExecutor(max_workers=DOWNLOAD_WORKERS) as pool:
            futures = {pool.submit(_download, url, stem): stem for url, stem in work}
            for future in as_completed(futures):
                stem = futures[future]
                ok   = future.result()
                with lock:
                    if ok:
                        have.add(stem)
                        saved += 1
                    day_label = f"{stem[:4]}-{stem[4:6]}-{stem[6:8]}  {stem[9:11]}:{stem[11:13]} UTC"
                    if progress_cb:
                        progress_cb(saved, total, day_label)

        self._prune(wl)
        return saved

    def download_latest(self, wl: str) -> Optional[Path]:
        url = LATEST_URL.format(res=RESOLUTION, wl=wl)
        try:
            r = requests.get(url, timeout=15)
            r.raise_for_status()
            ts   = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
            path = self.root / wl / f"{ts}.jpg"
            path.write_bytes(r.content)
            self._prune(wl)
            return path
        except Exception as e:
            print(f"[live] download failed {wl}: {e}", file=sys.stderr)
            return None

    def history(self, wl: str) -> list[Path]:
        return sorted((self.root / wl).glob("*.jpg"))

    def latest(self, wl: str) -> Optional[Path]:
        files = self.history(wl)
        return files[-1] if files else None

    def _prune(self, wl: str):
        files = sorted((self.root / wl).glob("*.jpg"))
        for old in files[:-MAX_CACHE]:
            old.unlink(missing_ok=True)

    # ── Cache cleaning ────────────────────────────────────────────────────────

    def clean(self, wl: str, progress_cb=None) -> dict:
        """
        Scan cached images for three defect classes and delete them.

        Returns a dict with counts: {corrupt, duplicate, gap_neighbour, total_deleted}

        Defect rules
        ────────────
        Corrupt       — Pillow cannot open/verify the file, or file is 0 bytes.
        Duplicate     — Two consecutive frames whose timestamps are ≤ 10 s apart
                        (SDO cadence is 12 min; anything closer is a re-publish).
                        The later of the two is deleted.
        Gap neighbour — A single isolated frame that has a gap of > 13 min on
                        BOTH sides (i.e. it's a stray frame with no neighbours).
                        Lone stray frames cause a visible stutter/jump.
        """
        files = self.history(wl)
        to_delete: set[Path] = set()
        counts = {"corrupt": 0, "duplicate": 0, "gap_neighbour": 0}

        def stem_to_dt(p: Path) -> Optional[datetime]:
            try:
                return datetime.strptime(p.stem, "%Y%m%d_%H%M%S")
            except ValueError:
                return None

        total = len(files)

        # ── Pass 1: corrupt files ─────────────────────────────────────────────
        for i, path in enumerate(files):
            if progress_cb:
                progress_cb(i, total, f"Checking {path.name}…")
            if path.stat().st_size == 0:
                to_delete.add(path)
                counts["corrupt"] += 1
                continue
            try:
                with Image.open(path) as img:
                    img.verify()
            except Exception:
                to_delete.add(path)
                counts["corrupt"] += 1

        # Work only with non-corrupt files for subsequent passes
        clean_files = [f for f in files if f not in to_delete]
        timestamps  = [stem_to_dt(f) for f in clean_files]

        # ── Pass 2: duplicates (consecutive frames ≤ 10 s apart) ─────────────
        for i in range(1, len(clean_files)):
            t_prev = timestamps[i - 1]
            t_curr = timestamps[i]
            if t_prev is None or t_curr is None:
                continue
            gap = (t_curr - t_prev).total_seconds()
            if 0 <= gap <= 10:
                to_delete.add(clean_files[i])
                counts["duplicate"] += 1

        # Re-filter after duplicate marking
        clean_files = [f for f in clean_files if f not in to_delete]
        timestamps  = [stem_to_dt(f) for f in clean_files]

        # ── Pass 3: isolated stray frames (gap > 13 min on both sides) ────────
        GAP = 13 * 60  # seconds
        for i in range(len(clean_files)):
            t = timestamps[i]
            if t is None:
                continue
            gap_before = (t - timestamps[i - 1]).total_seconds() if i > 0 and timestamps[i - 1] else GAP + 1
            gap_after  = (timestamps[i + 1] - t).total_seconds() if i < len(clean_files) - 1 and timestamps[i + 1] else GAP + 1
            if gap_before > GAP and gap_after > GAP:
                to_delete.add(clean_files[i])
                counts["gap_neighbour"] += 1

        # ── Delete ────────────────────────────────────────────────────────────
        for path in to_delete:
            path.unlink(missing_ok=True)

        counts["total_deleted"] = len(to_delete)
        return counts


# ── Pygame helpers ────────────────────────────────────────────────────────────

def pil_to_surface(img: Image.Image) -> pygame.Surface:
    img = img.convert("RGB")
    return pygame.image.fromstring(img.tobytes(), img.size, "RGB")


def render(font: pygame.font.Font, text: str, color) -> pygame.Surface:
    return font.render(text, True, color)


def draw_progress_bar(surface: pygame.Surface, rect: pygame.Rect,
                      fraction: float, done: bool = False):
    pygame.draw.rect(surface, BAR_BG, rect, border_radius=6)
    if fraction > 0:
        fill = rect.inflate(-4, -4)
        fill.width = max(12, int(fill.width * min(fraction, 1.0)))
        pygame.draw.rect(surface, BAR_DONE if done else BAR_FILL,
                         fill, border_radius=4)
    pygame.draw.rect(surface, (60, 60, 60), rect, width=1, border_radius=6)


# ── Dataset manifest loader ───────────────────────────────────────────────────

_MANIFEST_REQUIRED_FIELDS = frozenset({
    "dataset_id", "dataset_version", "resolution_px",
    "frame_counts", "wavelengths", "checksums_sha256", "generated_at",
})


def _load_dataset_manifest(script_dir: Path) -> tuple[Optional[Path], str]:
    """Locate, validate, and chain-verify the bundled dataset manifest.

    Searches these paths in order and loads the first manifest.json found:
      1. ~/.sdo_frame/dataset/     (user dataset)
      2. <script_dir>/dataset/     (bundled, dev path)
      3. /opt/sdo_frame/dataset/   (bundled, production path)

    Returns (dataset_dir, status) where status is one of:
      "ok"                — manifest found and fully validated
      "not_found"         — no manifest.json found at any search path
      "validation_failed" — manifest found but field check or checksum failed
    """
    search_paths = [
        Path.home() / ".sdo_frame" / "dataset",
        script_dir / "dataset",
        Path("/opt/sdo_frame/dataset"),
    ]

    dataset_dir: Optional[Path] = None
    for candidate in search_paths:
        if (candidate / "manifest.json").exists():
            dataset_dir = candidate
            break

    if dataset_dir is None:
        print("[dataset] no manifest.json found at any search path", file=sys.stderr)
        return None, "not_found"

    # ── Validate manifest fields ──────────────────────────────────────────────
    manifest_path = dataset_dir / "manifest.json"
    try:
        with open(manifest_path, encoding="utf-8") as fh:
            manifest = json.load(fh)
    except Exception as exc:
        print(f"[dataset] manifest.json read error: {exc}", file=sys.stderr)
        return None, "validation_failed"

    missing = _MANIFEST_REQUIRED_FIELDS - manifest.keys()
    if missing:
        print(
            f"[dataset] manifest.json missing fields: {', '.join(sorted(missing))}",
            file=sys.stderr,
        )
        return None, "validation_failed"

    # ── Chain-verify checksums.json ───────────────────────────────────────────
    checksums_path = dataset_dir / "checksums.json"
    if not checksums_path.exists():
        print("[dataset] checksums.json not found", file=sys.stderr)
        return None, "validation_failed"

    try:
        checksums_bytes = checksums_path.read_bytes()
    except Exception as exc:
        print(f"[dataset] checksums.json read error: {exc}", file=sys.stderr)
        return None, "validation_failed"

    actual_hash   = hashlib.sha256(checksums_bytes).hexdigest()
    expected_hash = manifest["checksums_sha256"]
    if actual_hash != expected_hash:
        print(
            f"[dataset] checksums.json hash mismatch "
            f"(expected {expected_hash[:16]}…, got {actual_hash[:16]}…)",
            file=sys.stderr,
        )
        return None, "validation_failed"

    print(f"[dataset] manifest ok — {manifest.get('dataset_id', '?')} "
          f"v{manifest.get('dataset_version', '?')}", file=sys.stderr)
    return dataset_dir, "ok"


# ── Application ───────────────────────────────────────────────────────────────

class SDOFrame:
    def __init__(self, cached_only: bool = False):
        self.cache        = ArchiveCache()
        self._wl_idx      = WAVELENGTHS.index(DEFAULT_WL)
        self._live        = False
        self._playlist: list[Path] = []
        self._frame_idx   = 0
        self._tl_ms       = TIMELAPSE_MS
        self._running     = True
        self._fullscreen  = False
        self._cached_only = cached_only   # skip downloading when True
        self._cycle_wl    = False          # auto-cycle wavelengths on loop wrap

        # Download state (written by bg thread, read by main thread)
        self._dl_lock    = threading.Lock()
        self._dl_done    = 0
        self._dl_total   = 0
        self._dl_label   = "Using cached images  (D = enable downloading)" if cached_only else "Starting…"
        self._dl_ready   = False   # True once initial backfill finishes
        # Per-wavelength progress for the loading screen
        self._wl_progress: dict[str, tuple[int, int]] = {wl: (0, 0) for wl in WAVELENGTHS}
        self._wl_done: set[str] = set()

        self._reload_requested = False

        # Surface pre-load cache.  Populated by _preload_surfaces() in a
        # background thread; read by the render loop as a fast-path before
        # falling back to the per-frame _load_surface() call.
        self._surface_cache: dict[Path, pygame.Surface] = {}
        self._preload_gen   = 0   # incremented on every cache invalidation

        # Dataset manifest (validated once at startup before the event loop).
        self._dataset_dir: Optional[Path] = None
        self._dataset_status: str = "not_found"   # "ok" | "not_found" | "validation_failed"
        self._verify_status: Optional[str] = None  # shown in overlay during/after V key check
        self._dataset_dir, self._dataset_status = _load_dataset_manifest(
            Path(__file__).parent
        )

        pygame.init()
        info = pygame.display.Info()
        self._sw, self._sh = info.current_w, info.current_h
        self._screen = pygame.display.set_mode((1280, 800), pygame.RESIZABLE)
        pygame.display.set_caption("SDO Solar Frame  [F = fullscreen]")
        self._clock = pygame.time.Clock()

        # Font fallback chain: bundled asset → cross-platform monospace → pygame default.
        # TODO: place a bundled .ttf in assets/fonts/ and load it here with
        #       pygame.font.Font("assets/fonts/YourFont.ttf", size) for pixel-perfect
        #       consistency across macOS and Raspberry Pi.
        _FONT_FAMILIES = ["dejavusansmono", "couriernew", "courier", "freemono", "monospace", ""]
        def _font(size: int, bold: bool = False) -> pygame.font.Font:
            for family in _FONT_FAMILIES:
                if family == "":
                    return pygame.font.Font(None, size + 4)  # pygame built-in (slightly larger to compensate)
                f = pygame.font.SysFont(family, size, bold=bold)
                if f.get_height() > 0:
                    return f
            return pygame.font.Font(None, size + 4)

        self._font_title  = _font(26, bold=True)
        self._font_info   = _font(15, bold=True)
        self._font_status = _font(13)
        self._font_hint   = _font(12)

    @property
    def _wl(self) -> str:
        return WAVELENGTHS[self._wl_idx % len(WAVELENGTHS)]

    # ── Progress (thread-safe) ────────────────────────────────────────────────

    def _update_progress(self, done: int, total: int, label: str):
        with self._dl_lock:
            self._dl_done  = done
            self._dl_total = total
            self._dl_label = label

    def _get_progress(self):
        with self._dl_lock:
            return self._dl_done, self._dl_total, self._dl_label

    # ── Background: archive backfill + hourly refresh ─────────────────────────

    def _backfill_one(self, wl: str):
        """Download missing frames for a single wavelength; update per-wl progress."""
        def _cb(done: int, total: int, label: str):
            with self._dl_lock:
                self._wl_progress[wl] = (done, total)
                # Overall label shows whichever wl is actively downloading
                self._dl_label = f"{WAVELENGTH_LABELS.get(wl, wl)}  —  {label}"
        self.cache.backfill(wl, progress_cb=_cb)
        with self._dl_lock:
            self._wl_done.add(wl)

    def _archive_bg(self):
        # If cached-only mode, just use what's on disk and stop
        if self._cached_only:
            with self._dl_lock:
                self._dl_ready = True
                self._dl_label = "Using cached images  (D = enable downloading)"
            self._reload_requested = True
            return

        while self._running:
            if not is_online():
                with self._dl_lock:
                    self._dl_label = "Offline — using cached archive"
                    if not self._dl_ready:
                        self._dl_ready = True
                self._reload_requested = True
                time.sleep(60)
                continue

            # Reset per-wavelength tracking
            with self._dl_lock:
                self._wl_progress = {wl: (0, 0) for wl in WAVELENGTHS}
                self._wl_done     = set()
                self._dl_ready    = False

            # Download all wavelengths in parallel
            with ThreadPoolExecutor(max_workers=len(WAVELENGTHS)) as pool:
                futures = {pool.submit(self._backfill_one, wl): wl for wl in WAVELENGTHS}
                for f in as_completed(futures):
                    f.result()  # surface any exceptions

            with self._dl_lock:
                self._dl_ready = True
                self._dl_label = f"Archive ready  ·  updated {datetime.now().strftime('%H:%M')}"

            self._reload_requested = True
            time.sleep(3600)

    # ── Background: live refresh ──────────────────────────────────────────────

    def _live_bg(self):
        while self._running and self._live:
            if is_online():
                with self._dl_lock:
                    self._dl_label = f"Fetching live image  {self._wl}…"
                path = self.cache.download_latest(self._wl)
                if path:
                    self._playlist = [path]
                    self._frame_idx = 0
                    with self._dl_lock:
                        self._dl_label = f"Live  ·  {self._wl}  ·  updated {datetime.now().strftime('%H:%M')}"
            else:
                cached = self.cache.latest(self._wl)
                if cached:
                    self._playlist = [cached]
                    self._frame_idx = 0
                with self._dl_lock:
                    self._dl_label = "Offline — showing last known live image"
            time.sleep(LIVE_REFRESH_S)

    # ── Playlist ──────────────────────────────────────────────────────────────

    def _reload_playlist(self):
        if self._live:
            cached = self.cache.latest(self._wl)
            self._playlist = [cached] if cached else []
        else:
            self._playlist = self._merge_playlist(self._wl)
        if self._frame_idx >= len(self._playlist):
            self._frame_idx = max(0, len(self._playlist) - 1)
        self._start_preload(self._wl)

    def _merge_playlist(self, wl: str) -> list[Path]:
        """Merge images from user dataset, bundled dataset, and rolling cache.

        Priority order: user dataset > bundled dataset > rolling cache.
        Files with the same stem (timestamp) from a higher-priority source
        shadow those from lower-priority sources.  Falls back to cache-only
        when self._dataset_dir is None.
        """
        if self._dataset_dir is None:
            return list(self.cache.history(wl))

        _FILE_RE = re.compile(r'^\d{8}_\d{6}\.jpg$')
        sources: list[Path] = [
            Path.home() / ".sdo_frame" / "dataset" / wl,  # user dataset
            self._dataset_dir / wl,                        # bundled dataset
            self.cache.root / wl,                          # rolling cache
        ]

        seen: dict[str, Path] = {}   # stem → first-seen Path
        for source_dir in sources:
            if not source_dir.exists():
                continue
            for p in sorted(source_dir.glob("*.jpg")):
                if _FILE_RE.match(p.name) and p.stem not in seen:
                    seen[p.stem] = p

        return sorted(seen.values(), key=lambda p: p.stem)

    def _switch_wavelength(self):
        # Preserve relative position across wavelengths
        fraction = (self._frame_idx / max(len(self._playlist) - 1, 1)) if self._playlist else 0.0
        self._wl_idx = (self._wl_idx + 1) % len(WAVELENGTHS)
        self._reload_playlist()
        self._frame_idx = int(fraction * max(len(self._playlist) - 1, 0))

    def _toggle_live(self):
        self._live = not self._live
        self._frame_idx = 0
        self._reload_playlist()
        if self._live:
            threading.Thread(target=self._live_bg, daemon=True).start()

    # ── Frame loading ─────────────────────────────────────────────────────────

    def _load_surface(self, path: Path) -> Optional[pygame.Surface]:
        try:
            # PI-PERF: pre-load and cache Surface objects at load time, not per frame.
            # On Raspberry Pi, Image.open() per frame will cause stutter at playback speed.
            # Solution: build a dict[Path, pygame.Surface] when the playlist loads and
            # blit directly from that cache during playback.
            img = Image.open(path)
            # PI-PERF: pre-scale to display resolution on download/cache rather than
            # per-frame resize. Store 1024-px JPEGs already sized to target display
            # resolution so thumbnail() becomes a no-op or is skipped entirely.
            img.thumbnail((self._screen.get_width(), self._screen.get_height()),
                          Image.LANCZOS)
            return pil_to_surface(img)
        except Exception as e:
            print(f"[display] {e}", file=sys.stderr)
            return None

    # ── Surface pre-loader ────────────────────────────────────────────────────

    def _start_preload(self, wl: str):
        """Invalidate the Surface cache and start a background pre-load for `wl`."""
        self._surface_cache.clear()
        self._preload_gen += 1
        gen      = self._preload_gen
        playlist = list(self._playlist)   # snapshot so preloader stays in sync
        threading.Thread(
            target=self._preload_surfaces,
            args=(wl, gen, playlist),
            daemon=True,
            name=f"preload-{wl}",
        ).start()

    def _preload_surfaces(self, wl: str, gen: int, playlist: list[Path]):
        """Build pygame.Surface objects for every frame in playlist.

        Runs in a background thread.  Returns early when `gen` is superseded
        (wavelength switch, window resize, or playlist reload started a newer
        preload) so we never waste time building stale surfaces.
        Iterates the provided playlist rather than re-scanning the cache
        directory, ensuring the preloader and playlist are always in sync.
        """
        for path in playlist:
            if not self._running or self._preload_gen != gen:
                return
            if path not in self._surface_cache:
                surf = self._load_surface(path)
                if surf is not None and self._preload_gen == gen:
                    self._surface_cache[path] = surf

    # ── Integrity spot-check (V key) ─────────────────────────────────────────

    def _start_verify(self):
        """Sample 5% of checksums.json and re-hash each file in a background thread."""
        if self._dataset_dir is None:
            self._verify_status = "No dataset loaded"
            return

        checksums_path = self._dataset_dir / "checksums.json"
        try:
            with open(checksums_path, encoding="utf-8") as fh:
                checksums = json.load(fh)
            files_dict: dict[str, str] = checksums.get("files", {})
        except Exception as exc:
            self._verify_status = f"Verify error: {exc}"
            return

        all_entries = list(files_dict.items())   # [(rel_path, "sha256:<hex>"), ...]
        total = len(all_entries)
        if total == 0:
            self._verify_status = "Integrity check: no files in checksums.json"
            return

        sample_n = max(1, min(20, int(total * 0.05)))
        sample   = random.sample(all_entries, sample_n)

        def _run():
            for i, (rel_path, expected_str) in enumerate(sample, 1):
                self._verify_status = f"Verifying… {i}/{sample_n} files"
                path = self._dataset_dir / rel_path
                try:
                    actual = hashlib.sha256(path.read_bytes()).hexdigest()
                except Exception:
                    self._verify_status = f"Integrity check FAILED: {path.name}"
                    return
                expected = expected_str.replace("sha256:", "")
                if actual != expected:
                    self._verify_status = f"Integrity check FAILED: {path.name}"
                    return
            self._verify_status = f"Integrity check passed ({sample_n} files sampled)"
            time.sleep(5)
            # Clear only if the result message hasn't been replaced by a new check
            if self._verify_status and "passed" in self._verify_status:
                self._verify_status = None

        self._verify_status = f"Verifying… 0/{sample_n} files"
        threading.Thread(target=_run, daemon=True, name="verify").start()

    # ── Loading screen ────────────────────────────────────────────────────────

    def _draw_loading_screen(self):
        sw = self._screen.get_width()
        sh = self._screen.get_height()
        self._screen.fill((0, 0, 0))

        with self._dl_lock:
            wl_progress = dict(self._wl_progress)
            wl_done     = set(self._wl_done)
            label       = self._dl_label

        # Title
        title = render(self._font_title, "SDO Solar Frame", (55, 55, 55))
        self._screen.blit(title, (sw // 2 - title.get_width() // 2, sh // 2 - 150))

        sub = render(self._font_status, "Downloading archive…", TEXT_DIM)
        self._screen.blit(sub, (sw // 2 - sub.get_width() // 2, sh // 2 - 105))

        # One progress bar per wavelength
        bar_w    = min(480, sw - 120)
        bar_h    = 16
        row_h    = 36
        label_w  = 200
        n        = len(WAVELENGTHS)
        block_h  = n * row_h
        y_start  = sh // 2 - block_h // 2

        for i, wl in enumerate(WAVELENGTHS):
            done, total   = wl_progress.get(wl, (0, 0))
            finished      = wl in wl_done
            fraction      = (done / total) if total > 0 else (1.0 if finished else 0.0)
            y             = y_start + i * row_h
            wl_label      = WAVELENGTH_LABELS.get(wl, wl)

            # Label
            colour = TEXT_BRT if finished else (TEXT_MID if total > 0 else TEXT_DIM)
            lbl_surf = render(self._font_hint, wl_label, colour)
            lbl_x    = sw // 2 - bar_w // 2
            self._screen.blit(lbl_surf, (lbl_x, y))

            # Bar
            bar_x    = lbl_x + label_w
            bar_rect = pygame.Rect(bar_x, y + 2, bar_w - label_w, bar_h)
            draw_progress_bar(self._screen, bar_rect, fraction, done=finished)

            # Count
            if finished:
                count_str = f"{done} frames  ✓"
            elif total > 0:
                count_str = f"{done} / {total}"
            else:
                count_str = "scanning…"
            ct = render(self._font_hint, count_str, colour)
            self._screen.blit(ct, (bar_rect.right + 10, y + 1))

        # Current activity label at bottom of block
        act_surf = render(self._font_hint, label, TEXT_DIM)
        self._screen.blit(act_surf, (sw // 2 - act_surf.get_width() // 2,
                                     y_start + block_h + 16))

        # Quit hint
        q = render(self._font_hint, "Q = quit", (40, 40, 40))
        self._screen.blit(q, (sw // 2 - q.get_width() // 2, sh - 30))

    # ── Playback overlay ──────────────────────────────────────────────────────

    def _draw_overlay(self, path: Optional[Path]):
        sw = self._screen.get_width()
        sh = self._screen.get_height()

        # Top-left: key hints
        hints = render(self._font_hint,
                       "L=live  W=wavelength  C=cycle  F=fullscreen  ←→=step  +/-=speed  D=download  E=editor  V=verify  Q=quit",
                       (50, 50, 50))
        self._screen.blit(hints, (14, 10))

        # Top-centre: mode badge
        if self._live:
            mode_text  = "● LIVE"
            mode_color = (180, 60, 60)
        else:
            n          = len(self._playlist)
            idx        = self._frame_idx + 1
            cycle_tag  = "  ·  CYCLE ON" if self._cycle_wl else ""
            mode_text  = f"● ARCHIVE  {idx}/{n}  ·  {self._tl_ms}ms/frame{cycle_tag}"
            mode_color = (50, 100, 160)
        mode_surf = render(self._font_status, mode_text, mode_color)
        self._screen.blit(mode_surf, (sw // 2 - mode_surf.get_width() // 2, 10))

        # Top-right: image info
        if path:
            wl    = path.parent.name
            label = WAVELENGTH_LABELS.get(wl, wl)
            try:
                ts = datetime.strptime(path.stem, "%Y%m%d_%H%M%S").strftime("%Y-%m-%d  %H:%M  UTC")
            except ValueError:
                ts = ""
            info_surf = render(self._font_info, f"NASA / SDO  ·  {label}  ·  {ts}", TEXT_BRT)
            self._screen.blit(info_surf, (sw - info_surf.get_width() - 14, 10))

        # Bottom-left: status + optional dataset badge
        _, _, label = self._get_progress()
        status_surf = render(self._font_status, label, TEXT_DIM)
        self._screen.blit(status_surf, (14, sh - status_surf.get_height() - 12))

        if self._dataset_status != "ok":
            _badge_text = {
                "not_found":         "[no dataset]",
                "validation_failed": "[dataset error]",
            }.get(self._dataset_status, f"[{self._dataset_status}]")
            badge_surf = render(self._font_status, _badge_text, TEXT_DIM)
            self._screen.blit(
                badge_surf,
                (14, sh - status_surf.get_height() - badge_surf.get_height() - 16),
            )

        # Bottom-centre: verify status (during and after V key check)
        if self._verify_status:
            verify_surf = render(self._font_status, self._verify_status, TEXT_MID)
            self._screen.blit(
                verify_surf,
                (sw // 2 - verify_surf.get_width() // 2, sh - verify_surf.get_height() - 12),
            )

    # ── Editor mode ───────────────────────────────────────────────────────────

    def _enter_editor(self):
        self._editing = True
        self._marked: set[Path] = set()
        # Pause on the current frame
        self._editor_idx = self._frame_idx % max(len(self._playlist), 1)
        self._editor_surf = None
        self._editor_path = None

    def _exit_editor(self, commit: bool):
        if commit and self._marked:
            for path in self._marked:
                path.unlink(missing_ok=True)
                print(f"[editor] deleted {path.name}")
            self._reload_playlist()
            # Stay on roughly the same position
            self._frame_idx = min(self._editor_idx, max(0, len(self._playlist) - 1))
        self._editing = False

    def _draw_editor(self, current_surf: Optional[pygame.Surface],
                     current_path: Optional[Path]):
        sw = self._screen.get_width()
        sh = self._screen.get_height()

        TIMELINE_H  = 56
        TICK_AREA_H = 20   # height of the tick strip inside the timeline
        PANEL_Y     = sh - TIMELINE_H

        self._screen.fill((0, 0, 0))

        # ── Image ─────────────────────────────────────────────────────────────
        img_area_h = PANEL_Y - 40   # leave room for top bar
        if current_surf:
            img = current_surf
            # Re-scale to fit the image area (not full height)
            if img.get_height() > img_area_h:
                scale = img_area_h / img.get_height()
                img = pygame.transform.smoothscale(
                    img, (int(img.get_width() * scale), img_area_h)
                )
            x = (sw - img.get_width())  // 2
            y = 40 + (img_area_h - img.get_height()) // 2
            self._screen.blit(img, (x, y))

        # Red tint overlay if marked
        if current_path and current_path in self._marked:
            tint = pygame.Surface((sw, PANEL_Y), pygame.SRCALPHA)
            tint.fill((180, 0, 0, 40))
            self._screen.blit(tint, (0, 0))

        # ── Top bar ───────────────────────────────────────────────────────────
        n   = len(self._playlist)
        idx = self._editor_idx

        try:
            ts = datetime.strptime(current_path.stem, "%Y%m%d_%H%M%S").strftime(
                "%Y-%m-%d  %H:%M  UTC") if current_path else ""
        except (ValueError, AttributeError):
            ts = ""

        marked_count = len(self._marked)
        marked_color = (220, 80, 80) if marked_count else TEXT_DIM

        left  = render(self._font_hint,
                       "← → navigate   M = mark/unmark   Enter = delete marked   Esc = cancel",
                       (55, 55, 55))
        centre = render(self._font_status,
                        f"EDITOR  ·  frame {idx + 1} / {n}  ·  {ts}", TEXT_MID)
        right  = render(self._font_status,
                        f"{marked_count} marked for deletion", marked_color)

        self._screen.blit(left,   (14, 10))
        self._screen.blit(centre, (sw // 2 - centre.get_width() // 2, 10))
        self._screen.blit(right,  (sw - right.get_width() - 14, 10))

        # ── Timeline panel ────────────────────────────────────────────────────
        pygame.draw.rect(self._screen, (15, 15, 15),
                         pygame.Rect(0, PANEL_Y, sw, TIMELINE_H))
        pygame.draw.line(self._screen, (40, 40, 40), (0, PANEL_Y), (sw, PANEL_Y))

        if n > 0:
            margin   = 14
            bar_w    = sw - margin * 2
            tick_y   = PANEL_Y + (TIMELINE_H - TICK_AREA_H) // 2
            tick_w   = max(2, bar_w // n - 1)

            for i, path in enumerate(self._playlist):
                x = margin + int(i / n * bar_w)

                if path in self._marked:
                    color = (200, 50, 50)
                elif i == idx:
                    color = (255, 255, 255)
                else:
                    color = (55, 55, 55)

                pygame.draw.rect(self._screen, color,
                                 pygame.Rect(x, tick_y, tick_w, TICK_AREA_H),
                                 border_radius=1)

            # Playhead triangle above current tick
            head_x = margin + int(idx / n * bar_w) + tick_w // 2
            pygame.draw.polygon(self._screen, (200, 200, 200), [
                (head_x,     tick_y - 2),
                (head_x - 5, tick_y - 9),
                (head_x + 5, tick_y - 9),
            ])

        # Store timeline geometry for mouse clicks
        self._tl_rect   = pygame.Rect(14, PANEL_Y, sw - 28, TIMELINE_H)
        self._tl_bar_w  = sw - 28

    def _editor_click(self, mouse_x: int, mouse_y: int):
        if not hasattr(self, "_tl_rect") or not self._tl_rect.collidepoint(mouse_x, mouse_y):
            return
        n = len(self._playlist)
        if n == 0:
            return
        frac = (mouse_x - self._tl_rect.x) / self._tl_bar_w
        self._editor_idx = max(0, min(n - 1, int(frac * n)))

    # ── Main loop ─────────────────────────────────────────────────────────────

    def run(self):
        # Seed playlist from cache immediately (may be empty on first run)
        self._reload_playlist()

        threading.Thread(target=self._archive_bg, daemon=True).start()

        self._editing    = False
        self._marked:  set[Path] = set()
        self._editor_idx = 0
        self._editor_surf: Optional[pygame.Surface] = None
        self._editor_path: Optional[Path] = None

        frame_timer  = 0
        current_surf = None
        current_path = None

        while self._running:
            dt = self._clock.tick(30)

            if self._reload_requested:
                self._reload_requested = False
                self._reload_playlist()

            # ── Events ───────────────────────────────────────────────────────
            for event in pygame.event.get():
                if event.type == pygame.QUIT:
                    self._running = False

                # ── Editor events ─────────────────────────────────────────────
                elif self._editing and event.type == pygame.KEYDOWN:
                    if event.key == pygame.K_ESCAPE:
                        self._exit_editor(commit=False)

                    elif event.key == pygame.K_RETURN:
                        self._exit_editor(commit=True)
                        current_surf = None
                        current_path = None

                    elif event.key == pygame.K_RIGHT:
                        self._editor_idx = (self._editor_idx + 1) % max(len(self._playlist), 1)
                        self._editor_surf = None

                    elif event.key == pygame.K_LEFT:
                        self._editor_idx = (self._editor_idx - 1) % max(len(self._playlist), 1)
                        self._editor_surf = None

                    elif event.key == pygame.K_m or event.key == pygame.K_DELETE:
                        if self._playlist:
                            path = self._playlist[self._editor_idx]
                            if path in self._marked:
                                self._marked.discard(path)
                            else:
                                self._marked.add(path)

                elif self._editing and event.type == pygame.MOUSEBUTTONDOWN:
                    self._editor_click(*event.pos)
                    self._editor_surf = None

                # ── Normal events ─────────────────────────────────────────────
                elif not self._editing and event.type == pygame.KEYDOWN:
                    if event.key in (pygame.K_ESCAPE, pygame.K_q):
                        self._running = False

                    elif event.key == pygame.K_f:
                        self._fullscreen = not self._fullscreen
                        if self._fullscreen:
                            self._screen = pygame.display.set_mode(
                                (self._sw, self._sh), pygame.FULLSCREEN | pygame.NOFRAME
                            )
                            pygame.display.set_caption("SDO Solar Frame")
                        else:
                            self._screen = pygame.display.set_mode((1280, 800), pygame.RESIZABLE)
                            pygame.display.set_caption("SDO Solar Frame  [F = fullscreen]")

                    elif event.key == pygame.K_e:
                        if self._playlist and self._dl_ready:
                            self._enter_editor()

                    elif event.key == pygame.K_l:
                        self._toggle_live()
                        frame_timer = self._tl_ms

                    elif event.key == pygame.K_w:
                        self._switch_wavelength()
                        current_surf = None
                        current_path = None
                        frame_timer  = self._tl_ms

                    elif event.key == pygame.K_c:
                        self._cycle_wl = not self._cycle_wl

                    elif event.key in (pygame.K_RIGHT, pygame.K_SPACE):
                        if not self._live and self._playlist and self._dl_ready:
                            self._frame_idx = (self._frame_idx + 1) % len(self._playlist)
                            frame_timer = self._tl_ms

                    elif event.key == pygame.K_LEFT:
                        if not self._live and self._playlist and self._dl_ready:
                            self._frame_idx = (self._frame_idx - 1) % len(self._playlist)
                            frame_timer = self._tl_ms

                    elif event.key in (pygame.K_PLUS, pygame.K_EQUALS, pygame.K_KP_PLUS):
                        self._tl_ms = max(1, self._tl_ms - 50)

                    elif event.key in (pygame.K_MINUS, pygame.K_KP_MINUS):
                        self._tl_ms = min(5000, self._tl_ms + 50)

                    elif event.key == pygame.K_d:
                        self._cached_only = not self._cached_only
                        if not self._cached_only:
                            with self._dl_lock:
                                self._dl_ready    = False
                                self._dl_done     = 0
                                self._dl_total    = 0
                                self._dl_label    = "Download enabled…"
                                self._wl_progress = {wl: (0, 0) for wl in WAVELENGTHS}
                                self._wl_done     = set()
                            threading.Thread(target=self._archive_bg, daemon=True).start()
                        else:
                            with self._dl_lock:
                                self._dl_label = "Using cached images  (D = enable downloading)"

                    elif event.key == pygame.K_v:
                        self._start_verify()

                elif not self._editing and event.type == pygame.VIDEORESIZE and not self._fullscreen:
                    self._screen = pygame.display.set_mode(event.size, pygame.RESIZABLE)
                    self._start_preload(self._wl)   # cached sizes are now wrong
                    current_surf = None

            # ── Show loading screen until initial backfill is done ────────────
            with self._dl_lock:
                ready = self._dl_ready

            if not ready:
                self._draw_loading_screen()
                pygame.display.flip()
                continue

            # ── Editor mode ───────────────────────────────────────────────────
            if self._editing:
                if self._playlist:
                    path = self._playlist[self._editor_idx % len(self._playlist)]
                    if path != self._editor_path:
                        self._editor_surf = (self._surface_cache.get(path)
                                             or self._load_surface(path))
                        self._editor_path = path
                self._draw_editor(self._editor_surf, self._editor_path)
                pygame.display.flip()
                continue

            # ── Advance frame ─────────────────────────────────────────────────
            frame_timer += dt
            if frame_timer >= self._tl_ms and self._playlist:
                frame_timer = 0
                path = self._playlist[self._frame_idx % len(self._playlist)]
                if path != current_path:
                    surf = (self._surface_cache.get(path)
                            or self._load_surface(path))
                    if surf:
                        current_surf = surf
                        current_path = path
                if not self._live:
                    next_idx = (self._frame_idx + 1) % len(self._playlist)
                    if self._cycle_wl and next_idx == 0:
                        self._switch_wavelength()
                    else:
                        self._frame_idx = next_idx

            # ── Draw ──────────────────────────────────────────────────────────
            sw = self._screen.get_width()
            sh = self._screen.get_height()
            self._screen.fill((0, 0, 0))

            if current_surf:
                x = (sw - current_surf.get_width())  // 2
                y = (sh - current_surf.get_height()) // 2
                self._screen.blit(current_surf, (x, y))

            self._draw_overlay(current_path)
            pygame.display.flip()

        pygame.quit()


# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="SDO Solar Frame")
    parser.add_argument(
        "--cached", action="store_true",
        help="Use cached images only — skip downloading on startup"
    )
    parser.add_argument(
        "--clean", action="store_true",
        help="Scan cache for corrupt, duplicate, and stray frames; delete them; then exit"
    )
    parser.add_argument(
        "--gaps", action="store_true",
        help="Report all time gaps > 13 min between consecutive cached frames, then exit"
    )
    parser.add_argument(
        "--clear-cache", action="store_true",
        help="Delete all cached images and exit (use before a fresh download)"
    )
    parser.add_argument(
        "--wavelength", metavar="WL",
        help="Limit --clear-cache or --clean or --gaps to a specific wavelength (e.g. 0171)"
    )
    args = parser.parse_args()

    if args.clear_cache:
        cache = ArchiveCache()
        target_wls = [args.wavelength] if args.wavelength else WAVELENGTHS
        total = 0
        print("Clearing cache…\n")
        for wl in target_wls:
            label = WAVELENGTH_LABELS.get(wl, wl)
            files = cache.history(wl)
            for f in files:
                f.unlink()
            print(f"  {label}: removed {len(files)} files")
            total += len(files)
        print(f"\nDone. {total} files deleted.")
        sys.exit(0)

    if args.gaps:
        cache = ArchiveCache()
        GAP_THRESHOLD = 13 * 60  # seconds
        print("Scanning for gaps in cached frames…\n")
        target_wls = [args.wavelength] if args.wavelength else WAVELENGTHS
        for wl in target_wls:
            files = cache.history(wl)
            label = WAVELENGTH_LABELS.get(wl, wl)
            print(f"  {label}  ({len(files)} frames)")
            gaps_found = 0
            for i in range(1, len(files)):
                try:
                    t_prev = datetime.strptime(files[i - 1].stem, "%Y%m%d_%H%M%S")
                    t_curr = datetime.strptime(files[i].stem,     "%Y%m%d_%H%M%S")
                except ValueError:
                    continue
                gap_s = (t_curr - t_prev).total_seconds()
                if gap_s > GAP_THRESHOLD:
                    gap_min = int(gap_s // 60)
                    print(f"    frame {i:>4} → {i+1:<4}  "
                          f"{files[i-1].stem}  →  {files[i].stem}  "
                          f"({gap_min} min gap)")
                    gaps_found += 1
            if gaps_found == 0:
                print("    no gaps found")
        sys.exit(0)

    if args.clean:
        cache = ArchiveCache()
        print("Scanning cache for defects…\n")
        total_deleted = 0
        target_wls = [args.wavelength] if args.wavelength else WAVELENGTHS
        for wl in target_wls:
            label = WAVELENGTH_LABELS.get(wl, wl)
            print(f"  {label}")

            def _cb(done, total, msg, _label=label):
                print(f"\r    {msg[:60]:<60}", end="", flush=True)

            counts = cache.clean(wl, progress_cb=_cb)
            print(f"\r    corrupt={counts['corrupt']}  "
                  f"duplicate={counts['duplicate']}  "
                  f"stray={counts['gap_neighbour']}  "
                  f"deleted={counts['total_deleted']}")
            total_deleted += counts["total_deleted"]

        print(f"\nDone. {total_deleted} files removed.")
        sys.exit(0)

    SDOFrame(cached_only=args.cached).run()
