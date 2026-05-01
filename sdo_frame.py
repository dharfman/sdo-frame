#!/usr/bin/env python3
"""
SDO Solar Frame
---------------
Displays a time-lapse of the sun using NASA Solar Dynamics Observatory images.

By default it plays a rolling archive. All images are cached locally so the
viewer works without internet.

Usage:
  python sdo_frame.py          # offline mode — plays from local dataset/cache (default)
  python sdo_frame.py --live   # enable background downloads on startup
  python sdo_frame.py --cached # (kept for backwards compatibility, same as default)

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
import shutil
import sys
import tarfile
import time
import socket
import argparse
import threading
import urllib.request
from pathlib import Path
from datetime import datetime, timedelta, date
from typing import Optional
from concurrent.futures import ThreadPoolExecutor, as_completed

import pygame
import requests
from PIL import Image

# ── Configuration ─────────────────────────────────────────────────────────────

WAVELENGTHS = ["0171", "0304", "0193", "0211", "HMIc"]
WAVELENGTH_LABELS = {
    "0171":  "171 Å — Quiet Corona",
    "0193":  "193 Å — Corona & Hot Flares",
    "0211":  "211 Å — Active Regions",
    "0304":  "304 Å — Chromosphere",
    "HMIc":  "HMI Continuum — White Light",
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

# Overlay layout
OVERLAY_MARGIN_X    = 14
OVERLAY_TOP_Y       = 10
DEFAULT_FRAME_DELAY_MS = 51  # ms per frame on startup (+/- adjusts at runtime)
CYCLE_SECONDS_PER_WL   = 300  # seconds (5 min) per wavelength in cycle mode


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


def _validate_manifest_dir(
    dataset_dir: Path,
) -> tuple[bool, str, Optional[dict]]:
    """Validate manifest.json + checksums.json in dataset_dir.

    Returns (ok, reason, manifest_dict).  reason is "ok" on success or a
    short human-readable description of the failure.
    """
    manifest_path = dataset_dir / "manifest.json"
    if not manifest_path.exists():
        return False, "manifest.json not found", None

    try:
        with open(manifest_path, encoding="utf-8") as fh:
            manifest = json.load(fh)
    except Exception as exc:
        return False, f"manifest.json read error: {exc}", None

    missing = _MANIFEST_REQUIRED_FIELDS - manifest.keys()
    if missing:
        return False, f"missing fields: {', '.join(sorted(missing))}", None

    checksums_path = dataset_dir / "checksums.json"
    if not checksums_path.exists():
        return False, "checksums.json not found", None

    try:
        checksums_bytes = checksums_path.read_bytes()
    except Exception as exc:
        return False, f"checksums.json read error: {exc}", None

    actual_hash   = hashlib.sha256(checksums_bytes).hexdigest()
    expected_hash = manifest["checksums_sha256"]
    if actual_hash != expected_hash:
        return False, (
            f"checksums.json hash mismatch "
            f"(expected {expected_hash[:16]}…, got {actual_hash[:16]}…)"
        ), None

    return True, "ok", manifest


def _load_dataset_manifest(
    script_dir: Path,
) -> tuple[Optional[Path], str, Optional[dict]]:
    """Locate, validate, and chain-verify the bundled dataset manifest.

    Searches these paths in order and loads the first manifest.json found:
      1. ~/.sdo_frame/dataset/     (user dataset)
      2. <script_dir>/dataset/     (bundled, dev path)
      3. /opt/sdo_frame/dataset/   (bundled, production path)

    Returns (dataset_dir, status, manifest) where status is one of:
      "ok"                — manifest found and fully validated
      "not_found"         — no manifest.json found at any search path
      "validation_failed" — manifest found but field check or checksum failed
    manifest is the parsed dict on "ok", None otherwise.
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
        return None, "not_found", None

    ok, reason, manifest = _validate_manifest_dir(dataset_dir)
    if not ok:
        print(f"[dataset] {reason}", file=sys.stderr)
        return None, "validation_failed", None

    print(f"[dataset] manifest ok — {manifest.get('dataset_id', '?')} "  # type: ignore[union-attr]
          f"v{manifest.get('dataset_version', '?')}", file=sys.stderr)
    return dataset_dir, "ok", manifest


# ── Update helpers ────────────────────────────────────────────────────────────

def _version_tuple(version: str) -> tuple[int, ...]:
    """Parse 'YYYY.N.P' into a comparable tuple of ints."""
    try:
        return tuple(int(x) for x in version.split("."))
    except (ValueError, AttributeError):
        return (0,)


def _check_update_url(url: str) -> bool:
    """Quick connectivity check: attempt HEAD request to url with 3s timeout."""
    try:
        req = urllib.request.Request(url, method="HEAD")
        urllib.request.urlopen(req, timeout=3)
        return True
    except Exception:
        return False


def _fetch_remote_manifest(url: str) -> Optional[dict]:
    """Fetch and parse a JSON manifest from url. Returns None on any failure."""
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:
            return json.loads(resp.read())
    except Exception as exc:
        print(f"[update] failed to fetch remote manifest: {exc}", file=sys.stderr)
        return None


def _stream_download(
    url: str,
    dest: Path,
    progress_cb,  # (downloaded: int, total: int) -> None
) -> bool:
    """Stream-download url to dest, calling progress_cb after each chunk."""
    try:
        with urllib.request.urlopen(url, timeout=30) as resp:
            total      = int(resp.headers.get("Content-Length") or 0)
            downloaded = 0
            with open(dest, "wb") as fh:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    fh.write(chunk)
                    downloaded += len(chunk)
                    progress_cb(downloaded, total)
        return True
    except Exception as exc:
        print(f"[update] download failed: {exc}", file=sys.stderr)
        return False


def _sha256_path(path: Path) -> str:
    """Compute SHA-256 hex digest of a file using streaming reads."""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


# ── Application ───────────────────────────────────────────────────────────────

class SDOFrame:
    def __init__(self, cached_only: bool = True):
        self.cache        = ArchiveCache()
        self._wl_idx      = WAVELENGTHS.index(DEFAULT_WL)
        self._live        = False
        self._playlist: list[Path] = []
        self._frame_idx   = 0
        self._tl_ms       = DEFAULT_FRAME_DELAY_MS
        self._running     = True
        self._fullscreen  = False
        self._cached_only = cached_only   # skip downloading when True
        self._cycle_wl         = False  # auto-cycle wavelengths on elapsed time
        self._cycle_elapsed_ms = 0      # ms accumulated in current wavelength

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
        self._manifest: Optional[dict] = None      # parsed manifest.json data
        self._verify_status: Optional[str] = None  # shown in overlay during/after V key check
        self._dataset_dir, self._dataset_status, self._manifest = _load_dataset_manifest(
            Path(__file__).parent
        )

        # Update flow state (U key).
        self._update_status: Optional[str] = None          # shown centre-screen in overlay
        self._update_awaiting_confirm: bool = False         # Y/N intercept active
        self._update_confirmed: bool = False                # result set by main thread
        self._update_confirm_event: Optional[threading.Event] = None
        self._update_lock: threading.Lock = threading.Lock()

        pygame.init()
        info = pygame.display.Info()
        self._sw, self._sh = info.current_w, info.current_h
        self._screen = pygame.display.set_mode((1280, 800), pygame.RESIZABLE)
        pygame.display.set_caption("SDO Solar Frame  [F = fullscreen]")
        self._clock = pygame.time.Clock()

        # Font fallback chain: bundled .ttf → cross-platform system monospace → pygame default.
        _BUNDLED_FONT = Path(__file__).parent / "assets" / "fonts" / "IBMPlexMono-Regular.ttf"
        _FONT_FAMILIES = ["dejavusansmono", "couriernew", "courier", "freemono", "monospace", ""]
        def _font(size: int, bold: bool = False) -> pygame.font.Font:
            if _BUNDLED_FONT.is_file():
                try:
                    return pygame.font.Font(str(_BUNDLED_FONT), size)
                except Exception:
                    pass  # fall through to system fonts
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

        # One-time cache directory migration: rename HMIIC/ → HMIc/ if needed.
        _old_cache = CACHE_DIR / "HMIIC"
        _new_cache = CACHE_DIR / "HMIc"
        if _old_cache.exists() and not _new_cache.exists():
            try:
                _old_cache.rename(_new_cache)
                print(f"[migration] renamed cache dir: {_old_cache} → {_new_cache}")
            except OSError as e:
                print(f"[migration] WARNING: could not rename {_old_cache} → {_new_cache}: {e}")
        elif _old_cache.exists() and _new_cache.exists():
            print(f"[migration] WARNING: both {_old_cache} and {_new_cache} exist — leaving both untouched")

        # Boot preload: warm all wavelength surfaces before the event loop.
        self._run_boot_preload()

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

    def _wavelength_has_frames(self, wl: str) -> bool:
        """Return True if wl has at least one playable frame across all sources."""
        return bool(self._merge_playlist(wl))

    def _switch_wavelength(self):
        # Preserve relative position across wavelengths
        fraction = (self._frame_idx / max(len(self._playlist) - 1, 1)) if self._playlist else 0.0
        start_idx = self._wl_idx
        for _ in range(len(WAVELENGTHS)):
            self._wl_idx = (self._wl_idx + 1) % len(WAVELENGTHS)
            if self._wavelength_has_frames(self._wl):
                break
        else:
            # All wavelengths have no data — restore index and show a brief message
            self._wl_idx = start_idx
            self._verify_status = "No data available"
            def _clear() -> None:
                time.sleep(3)
                if self._verify_status == "No data available":
                    self._verify_status = None
            threading.Thread(target=_clear, daemon=True).start()
            return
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

    # ── Dataset update (U key) ────────────────────────────────────────────────

    def _start_update(self) -> None:
        """Handle U key: validate preconditions then launch the update bg thread."""
        if not self._update_lock.acquire(blocking=False):
            self._update_status = "Update already in progress"
            return

        update_url: str = (self._manifest or {}).get("update_url") or ""
        if not update_url:
            self._update_status = "No update source configured"
            self._update_lock.release()
            return

        def _bg() -> None:
            try:
                self._update_flow(update_url)
            finally:
                self._update_lock.release()

        threading.Thread(target=_bg, daemon=True, name="update").start()

    def _update_flow(self, update_url: str) -> None:
        """Execute the full staged atomic update sequence (steps 4–14)."""
        sdo_home    = Path.home() / ".sdo_frame"
        staging_dir = sdo_home / "update-staging"

        try:
            # ── Step 4: connectivity check ────────────────────────────────────
            self._update_status = "Checking for updates…"
            if not _check_update_url(update_url):
                self._update_status = "No network connection"
                time.sleep(5)
                self._update_status = None
                return

            # ── Step 5: fetch remote manifest ─────────────────────────────────
            remote = _fetch_remote_manifest(update_url)
            if remote is None:
                self._update_status = "Update check failed: could not fetch manifest"
                time.sleep(5)
                self._update_status = None
                return

            # ── Step 6: version comparison ────────────────────────────────────
            remote_ver  = remote.get("dataset_version", "")
            current_ver = (self._manifest or {}).get("dataset_version", "")
            if _version_tuple(current_ver) >= _version_tuple(remote_ver):
                self._update_status = f"Dataset is up to date ({current_ver})"
                time.sleep(5)
                self._update_status = None
                return

            # ── Step 7: Y/N confirmation prompt ───────────────────────────────
            self._update_status = f"Update available ({remote_ver}). Download now? [Y/N]"
            evt = threading.Event()
            self._update_confirm_event = evt
            self._update_confirmed     = False
            self._update_awaiting_confirm = True
            confirmed = evt.wait(timeout=60)
            self._update_awaiting_confirm = False   # ensure cleared on timeout too
            if not confirmed or not self._update_confirmed:
                self._update_status = "Update cancelled"
                time.sleep(3)
                self._update_status = None
                return

            # ── Step 8: download archive ──────────────────────────────────────
            dataset_id   = remote.get("dataset_id", "dataset")
            base_url     = update_url.rsplit("/", 1)[0]
            archive_url  = f"{base_url}/{dataset_id}.tar.gz"
            staging_dir.mkdir(parents=True, exist_ok=True)
            archive_path = staging_dir / f"{dataset_id}.tar.gz"

            def _progress(downloaded: int, total: int) -> None:
                dl_mb    = downloaded // (1024 * 1024)
                total_mb = total      // (1024 * 1024)
                if total_mb > 0:
                    self._update_status = f"Downloading… {dl_mb} MB / {total_mb} MB"
                else:
                    self._update_status = f"Downloading… {dl_mb} MB"

            if not _stream_download(archive_url, archive_path, _progress):
                shutil.rmtree(staging_dir, ignore_errors=True)
                self._update_status = "Download failed — update cancelled"
                time.sleep(5)
                self._update_status = None
                return

            # ── Step 9: archive hash verification ─────────────────────────────
            expected_sha = remote.get("archive_sha256")
            if expected_sha:
                self._update_status = "Verifying download…"
                if _sha256_path(archive_path) != expected_sha:
                    shutil.rmtree(staging_dir, ignore_errors=True)
                    self._update_status = "Download corrupted — update cancelled"
                    time.sleep(5)
                    self._update_status = None
                    return
            else:
                print(
                    "[update] WARNING: archive_sha256 is null in remote manifest "
                    "— skipping hash verification",
                    file=sys.stderr,
                )

            # ── Step 10: unpack archive ───────────────────────────────────────
            self._update_status = "Unpacking…"
            try:
                with tarfile.open(archive_path, "r:gz") as tar:
                    safe = [m for m in tar.getmembers()
                            if not m.name.startswith("/") and ".." not in m.name]
                    tar.extractall(staging_dir, members=safe)
            except Exception as exc:
                shutil.rmtree(staging_dir, ignore_errors=True)
                self._update_status = f"Unpack failed: {exc} — update cancelled"
                time.sleep(5)
                self._update_status = None
                return

            # Archive paths are rooted at dataset_id; rename root to "dataset"
            staged_dataset = staging_dir / "dataset"
            extracted_root = staging_dir / dataset_id
            if not extracted_root.is_dir():
                dirs = [e for e in staging_dir.iterdir() if e.is_dir()]
                extracted_root = dirs[0] if dirs else None
            if extracted_root is None:
                shutil.rmtree(staging_dir, ignore_errors=True)
                self._update_status = "Unpack failed: dataset root missing — update cancelled"
                time.sleep(5)
                self._update_status = None
                return
            extracted_root.rename(staged_dataset)

            # ── Step 11: validate staged dataset ─────────────────────────────
            self._update_status = "Validating update…"
            valid, reason, staged_manifest = _validate_manifest_dir(staged_dataset)
            if not valid:
                shutil.rmtree(staging_dir, ignore_errors=True)
                self._update_status = f"Update validation failed: {reason} — update cancelled"
                time.sleep(5)
                self._update_status = None
                return

            # ── Step 12: atomic swap ──────────────────────────────────────────
            self._update_status = "Installing update…"
            dataset_dir = sdo_home / "dataset"
            backup_dir  = sdo_home / "dataset-backup"
            try:
                if backup_dir.exists():
                    shutil.rmtree(backup_dir)
                if dataset_dir.exists():
                    dataset_dir.rename(backup_dir)
                staged_dataset.rename(dataset_dir)
                shutil.rmtree(staging_dir, ignore_errors=True)
            except Exception as exc:
                self._update_status = f"Install failed: {exc} — update cancelled"
                time.sleep(5)
                self._update_status = None
                return

            # ── Step 13: post-swap validation ─────────────────────────────────
            valid2, reason2, new_manifest = _validate_manifest_dir(dataset_dir)
            if not valid2:
                # Attempt auto-rollback: move bad dataset aside, restore backup
                try:
                    rollback_stage = sdo_home / "update-staging"
                    rollback_stage.mkdir(parents=True, exist_ok=True)
                    if dataset_dir.exists():
                        dataset_dir.rename(rollback_stage / "dataset")
                    if backup_dir.exists():
                        backup_dir.rename(dataset_dir)
                    self._update_status = (
                        f"Update failed: {reason2}. Rolled back to previous dataset."
                    )
                except Exception:
                    self._dataset_dir    = None
                    self._dataset_status = "validation_failed"
                    self._update_status  = (
                        f"Update failed: {reason2}. "
                        "No backup available — running cache-only."
                    )
                time.sleep(8)
                self._update_status = None
                return

            # ── Success ───────────────────────────────────────────────────────
            new_ver = new_manifest.get("dataset_version", "?")  # type: ignore[union-attr]
            self._dataset_dir    = dataset_dir
            self._manifest       = new_manifest
            self._dataset_status = "ok"
            self._reload_requested = True
            self._update_status  = f"Dataset updated to {new_ver}"
            time.sleep(5)
            self._update_status = None

        finally:
            # ── Step 14: clean up staging dir on any remaining error path ─────
            if staging_dir.exists():
                shutil.rmtree(staging_dir, ignore_errors=True)
            self._update_awaiting_confirm = False

    # ── Boot preload screen ───────────────────────────────────────────────────

    def _draw_boot_screen(self, logo_surf: Optional[pygame.Surface],
                          steps_done: int, steps_total: int) -> None:
        """Render the boot-preload screen: logo (or title), status, progress bar."""
        sw = self._screen.get_width()
        sh = self._screen.get_height()
        self._screen.fill((0, 0, 0))

        # Logo centred on screen, or plain title text as fallback
        if logo_surf:
            lx = sw // 2 - logo_surf.get_width()  // 2
            ly = sh // 2 - logo_surf.get_height() // 2 - 50
            self._screen.blit(logo_surf, (lx, ly))
            content_bottom = ly + logo_surf.get_height()
        else:
            title = render(self._font_title, "SDO Solar Frame", (55, 55, 55))
            lx = sw // 2 - title.get_width()  // 2
            ly = sh // 2 - title.get_height() // 2 - 50
            self._screen.blit(title, (lx, ly))
            content_bottom = ly + title.get_height()

        # Status text
        status = render(self._font_status, "Loading wavelengths...", TEXT_DIM)
        sy = content_bottom + 24
        self._screen.blit(status, (sw // 2 - status.get_width() // 2, sy))

        # Progress bar (one step per wavelength)
        bar_w    = min(400, sw - 120)
        bar_h    = 18
        bar_rect = pygame.Rect(sw // 2 - bar_w // 2,
                               sy + status.get_height() + 14,
                               bar_w, bar_h)
        fraction = steps_done / steps_total if steps_total > 0 else 0.0
        draw_progress_bar(self._screen, bar_rect, fraction,
                          done=(steps_done == steps_total))

    def _run_boot_preload(self) -> None:
        """Warm all wavelength surfaces on the main thread before the event loop.

        Blocks intentionally — this is the boot phase.  Shows a logo + progress
        bar so the window is never a black square during startup.  Calls
        pygame.event.pump() on every surface load to keep the OS happy, and
        exits early if the user closes the window.
        """
        sw = self._screen.get_width()
        sh = self._screen.get_height()

        # Try to load the logo asset; fall back silently if absent or corrupt.
        logo_surf: Optional[pygame.Surface] = None
        logo_path = Path(__file__).parent / "assets" / "images" / "sdo_logo.png"
        if logo_path.exists():
            try:
                logo_img = Image.open(logo_path)
                logo_img.thumbnail(
                    (min(320, sw // 2), min(200, sh // 3)), Image.LANCZOS
                )
                logo_surf = pil_to_surface(logo_img)
            except Exception:
                pass

        n_wl = len(WAVELENGTHS)

        # Show the initial empty bar immediately so the window isn't blank.
        self._draw_boot_screen(logo_surf, 0, n_wl)
        pygame.display.flip()

        for step, wl in enumerate(WAVELENGTHS):
            playlist = self._merge_playlist(wl)
            for path in playlist:
                if not self._running:
                    return
                pygame.event.pump()
                if pygame.event.get(pygame.QUIT):
                    self._running = False
                    return
                if path not in self._surface_cache:
                    surf = self._load_surface(path)
                    if surf is not None:
                        self._surface_cache[path] = surf

            # Advance the progress bar after each wavelength completes.
            self._draw_boot_screen(logo_surf, step + 1, n_wl)
            pygame.display.flip()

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

        # Top-left: key hints (two rows to avoid crowding the top-right info block)
        hints1 = render(self._font_hint,
                        "L=live  W=wavelength  C=cycle  F=fullscreen  ←→=step  +/-=speed",
                        (50, 50, 50))
        hints2 = render(self._font_hint,
                        "D=download  E=editor  V=verify  U=update  Q=quit",
                        (50, 50, 50))
        hint_row_height = hints1.get_height()
        self._screen.blit(hints1, (OVERLAY_MARGIN_X, OVERLAY_TOP_Y))
        self._screen.blit(hints2, (OVERLAY_MARGIN_X, OVERLAY_TOP_Y + hint_row_height + 4))

        # Top-centre: mode badge — y=14 centres it within the two hint rows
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
        self._screen.blit(mode_surf, (sw // 2 - mode_surf.get_width() // 2, 14))

        # Top-right: image info — y=14 to match mode badge
        if path:
            wl    = path.parent.name
            label = WAVELENGTH_LABELS.get(wl, wl)
            try:
                ts = datetime.strptime(path.stem, "%Y%m%d_%H%M%S").strftime("%Y-%m-%d  %H:%M  UTC")
            except ValueError:
                ts = ""
            info_surf = render(self._font_info, f"NASA / SDO  ·  {label}  ·  {ts}", TEXT_BRT)
            self._screen.blit(info_surf, (sw - info_surf.get_width() - OVERLAY_MARGIN_X, 14))

        # Bottom-left: status + optional dataset badge
        _, _, label = self._get_progress()
        status_surf = render(self._font_status, label, TEXT_DIM)
        self._screen.blit(status_surf, (OVERLAY_MARGIN_X, sh - status_surf.get_height() - 12))

        if self._dataset_status != "ok":
            _badge_text = {
                "not_found":         "[no dataset]",
                "validation_failed": "[dataset error]",
            }.get(self._dataset_status, f"[{self._dataset_status}]")
            badge_surf = render(self._font_status, _badge_text, TEXT_DIM)
            self._screen.blit(
                badge_surf,
                (OVERLAY_MARGIN_X, sh - status_surf.get_height() - badge_surf.get_height() - 16),
            )

        # Bottom-centre: verify status (during and after V key check)
        if self._verify_status:
            verify_surf = render(self._font_status, self._verify_status, TEXT_MID)
            self._screen.blit(
                verify_surf,
                (sw // 2 - verify_surf.get_width() // 2, sh - verify_surf.get_height() - 12),
            )

        # Centre-screen: update status (U key flow — prompts, progress, results)
        if self._update_status:
            update_surf = render(self._font_status, self._update_status, TEXT_BRT)
            pad_x, pad_y = 20, 10
            box_w = update_surf.get_width()  + pad_x * 2
            box_h = update_surf.get_height() + pad_y * 2
            box_x = sw // 2 - box_w // 2
            box_y = sh // 2 - box_h // 2
            bg = pygame.Surface((box_w, box_h), pygame.SRCALPHA)
            bg.fill((0, 0, 0, 190))
            self._screen.blit(bg, (box_x, box_y))
            self._screen.blit(update_surf, (box_x + pad_x, box_y + pad_y))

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
        if self._cached_only:
            print("Dataset mode: offline. Pass --live to enable background downloads.")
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

                # ── Y/N confirmation intercept (update flow) ──────────────────
                elif (not self._editing
                      and self._update_awaiting_confirm
                      and event.type == pygame.KEYDOWN):
                    if event.key == pygame.K_y:
                        self._update_confirmed = True
                    else:
                        self._update_confirmed = False
                    self._update_awaiting_confirm = False
                    if self._update_confirm_event is not None:
                        self._update_confirm_event.set()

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
                        if not self._cycle_wl:
                            self._cycle_elapsed_ms = 0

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

                    elif event.key == pygame.K_u:
                        self._start_update()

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
                    self._frame_idx = (self._frame_idx + 1) % len(self._playlist)

            # ── Cycle wavelength ──────────────────────────────────────────────
            # Accumulate real elapsed time every tick so the timer advances even
            # when the current wavelength has an empty playlist (e.g. HMIc with
            # no cached data).  Using dt (wall-clock ms) rather than _tl_ms keeps
            # the dwell time accurate regardless of frame rate or playlist length.
            if self._cycle_wl and not self._live:
                self._cycle_elapsed_ms += dt
                if self._cycle_elapsed_ms >= CYCLE_SECONDS_PER_WL * 1000:
                    self._switch_wavelength()
                    self._cycle_elapsed_ms = 0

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
        "--live", action="store_true",
        help="Enable background downloads on startup (default is offline/dataset mode)"
    )
    parser.add_argument(
        "--cached", action="store_true",
        help="Use cached images only — kept for backwards compatibility, now the default"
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

    SDOFrame(cached_only=not args.live).run()
