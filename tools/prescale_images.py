#!/usr/bin/env python3
"""
tools/prescale_images.py — Pre-scale SDO dataset images to a target resolution.

Rescales all JPEG frames in a dataset directory from their native 1024x1024
resolution down to a target display resolution using LANCZOS resampling.
Images already at or below the target resolution are copied unchanged — no
upscaling ever occurs.

Pre-scaling at build time (PI-PERF) means the Pi never runs a LANCZOS resize
per frame at runtime, and scaled files consume less disk space on device.

Set --resolution to match the Pi display's actual resolution once hardware is
locked (see CLAUDE.md — currently deferred, defaulting to 1024x1024 passthrough).

Usage:
    # Typical Pi-targeted invocation once display hardware is locked:
    python tools/prescale_images.py --resolution 800x480 \\
        --output-dir ./dataset-scaled --quality 85

    # Scale in-place (overwrites originals atomically):
    python tools/prescale_images.py --resolution 800x480 --output-dir ./dataset

    # Resume a partially completed run (skips already-scaled files):
    python tools/prescale_images.py --resolution 800x480 \\
        --output-dir ./dataset-scaled --skip-existing

Exit codes:
    0 — all files processed successfully
    1 — one or more files failed to process
"""

import argparse
import os
import shutil
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from PIL import Image

# ── Constants ─────────────────────────────────────────────────────────────────

WAVELENGTHS = ["0171", "0193", "0211", "0304", "HMIc"]

DEFAULT_DATASET_DIR  = Path("./dataset")
DEFAULT_OUTPUT_DIR   = Path("./dataset-scaled")
DEFAULT_RESOLUTION   = "1024x1024"
DEFAULT_WORKERS      = 4
DEFAULT_QUALITY      = 85


# ── Argument parsing ──────────────────────────────────────────────────────────

def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Pre-scale SDO dataset images to a target display resolution.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument(
        "--dataset-dir",
        default=DEFAULT_DATASET_DIR,
        type=Path,
        metavar="DIR",
        help="Root of the source dataset (contains per-wavelength subdirs).",
    )
    p.add_argument(
        "--output-dir",
        default=DEFAULT_OUTPUT_DIR,
        type=Path,
        metavar="DIR",
        help="Root of the output directory. If identical to --dataset-dir, "
             "files are rescaled in-place using atomic .tmp+rename writes.",
    )
    p.add_argument(
        "--resolution",
        default=DEFAULT_RESOLUTION,
        metavar="WxH",
        help="Target resolution as WIDTHxHEIGHT, e.g. 800x480 or 1280x720.",
    )
    p.add_argument(
        "--wavelengths",
        default=",".join(WAVELENGTHS),
        metavar="LIST",
        help="Comma-separated wavelengths to process.",
    )
    p.add_argument(
        "--workers",
        type=int,
        default=DEFAULT_WORKERS,
        metavar="N",
        help="Parallel worker threads. Keep low for Pi-bound workloads.",
    )
    p.add_argument(
        "--quality",
        type=int,
        default=DEFAULT_QUALITY,
        metavar="1-95",
        help="JPEG save quality for rescaled images.",
    )
    p.add_argument(
        "--skip-existing",
        action="store_true",
        default=True,
        help="Skip output files that already exist (enables resumable runs).",
    )
    p.add_argument(
        "--no-skip-existing",
        dest="skip_existing",
        action="store_false",
        help="Overwrite output files even if they already exist.",
    )
    return p.parse_args()


# ── Helpers ───────────────────────────────────────────────────────────────────

def parse_resolution(s: str) -> tuple[int, int]:
    """
    Parse a 'WxH' string into (width, height).

    Raises ValueError with a descriptive message on any invalid input.
    """
    parts = s.lower().split("x")
    if len(parts) != 2:
        raise ValueError(f"Resolution must be WxH (e.g. 800x480), got: {s!r}")
    try:
        w, h = int(parts[0]), int(parts[1])
    except ValueError:
        raise ValueError(f"Resolution dimensions must be integers, got: {s!r}")
    if w <= 0 or h <= 0:
        raise ValueError(f"Resolution dimensions must be positive, got: {s!r}")
    return w, h


# ── Core ──────────────────────────────────────────────────────────────────────

def scale_one(
    src: Path,
    dst: Path,
    target_wh: tuple[int, int],
    quality: int,
    in_place: bool,
) -> bool:
    """
    Scale a single JPEG from src to dst.

    Rules:
    - If the image is already at or below the target in both dimensions,
      copy it unchanged (no upscaling ever).
    - If in_place=True, write to a .tmp file first then os.replace() for
      atomicity on POSIX — safe against partial writes and interrupts.
    - If in_place=False, write directly to dst.

    Any exception (zero-byte file, corrupt JPEG, I/O error) is caught and
    logged to stderr; returns False so the caller can count failures without
    aborting the run.
    """
    target_w, target_h = target_wh
    try:
        with Image.open(src) as img:
            src_w, src_h = img.size

            if src_w <= target_w and src_h <= target_h:
                # Already at or below target — copy bytes unchanged.
                if in_place:
                    return True   # src == dst; nothing to do
                shutil.copy2(src, dst)
                return True

            # Resize needed.
            resized = img.resize((target_w, target_h), Image.LANCZOS)

            if in_place:
                tmp_path = dst.with_suffix(".tmp.jpg")
                resized.save(tmp_path, format="JPEG", quality=quality)
                os.replace(tmp_path, dst)
            else:
                resized.save(dst, format="JPEG", quality=quality)

        return True

    except Exception as exc:
        print(f"\n  [error] {src.name}: {exc}", file=sys.stderr)
        return False


def scale_wavelength(
    wl: str,
    wl_dir: Path,
    out_wl_dir: Path,
    target_wh: tuple[int, int],
    quality: int,
    workers: int,
    skip_existing: bool,
    in_place: bool,
    is_tty: bool,
) -> tuple[int, int, int, int]:
    """
    Scale all JPEG frames in wl_dir, writing results to out_wl_dir.

    Returns (scaled, unchanged, skipped, failed):
        scaled    — files that were resized and saved
        unchanged — files already at/below target, copied (or left) as-is
        skipped   — files skipped because dst already existed (skip_existing)
        failed    — files that raised an exception during processing
    """
    if not wl_dir.exists() or not wl_dir.is_dir():
        return 0, 0, 0, 0

    all_files = sorted(wl_dir.glob("*.jpg"))
    if not all_files:
        return 0, 0, 0, 0

    # Determine which files to process.
    to_process: list[tuple[Path, Path]] = []
    skipped = 0
    for src in all_files:
        dst = out_wl_dir / src.name
        if skip_existing and dst.exists():
            skipped += 1
            continue
        to_process.append((src, dst))

    total = len(to_process)
    counter: dict[str, int] = {"scaled": 0, "unchanged": 0, "failed": 0}
    lock = threading.Lock()
    target_w, target_h = target_wh

    def _process(src: Path, dst: Path) -> None:
        # Peek at dimensions to distinguish scaled vs unchanged in the counter,
        # then delegate the actual work to scale_one.
        needs_resize = False
        try:
            with Image.open(src) as img:
                w, h = img.size
            needs_resize = (w > target_w or h > target_h)
        except Exception:
            pass  # scale_one will handle and report the error

        ok = scale_one(src, dst, target_wh, quality, in_place)

        with lock:
            if not ok:
                counter["failed"] += 1
            elif needs_resize:
                counter["scaled"] += 1
            else:
                counter["unchanged"] += 1

            if is_tty:
                done = counter["scaled"] + counter["unchanged"] + counter["failed"]
                print(
                    f"  {wl}: {done}/{total} frames "
                    f"(scaled={counter['scaled']} unchanged={counter['unchanged']}"
                    f" failed={counter['failed']})   ",
                    end="\r", flush=True,
                )

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(_process, src, dst) for src, dst in to_process]
        for f in as_completed(futures):
            f.result()  # re-raise any unexpected exception from _process

    if is_tty:
        print(" " * 80, end="\r")  # clear the progress line

    return counter["scaled"], counter["unchanged"], skipped, counter["failed"]


# ── Entry point ───────────────────────────────────────────────────────────────

def main() -> None:
    args = parse_args()

    # Validate resolution early so we fail before touching any files.
    try:
        target_wh = parse_resolution(args.resolution)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)

    dataset_dir: Path = args.dataset_dir
    output_dir: Path  = args.output_dir

    if not dataset_dir.exists():
        print(f"ERROR: dataset directory not found: {dataset_dir}", file=sys.stderr)
        sys.exit(1)

    in_place = dataset_dir.resolve() == output_dir.resolve()

    wavelengths = [w.strip() for w in args.wavelengths.split(",") if w.strip()]

    print(f"Dataset dir:  {dataset_dir.resolve()}")
    print(f"Output dir:   {'(in-place)' if in_place else output_dir.resolve()}")
    print(f"Resolution:   {args.resolution}")
    print(f"Quality:      {args.quality}")
    print(f"Workers:      {args.workers}")
    print(f"Skip existing:{args.skip_existing}")
    print(f"Wavelengths:  {', '.join(wavelengths)}")
    print()

    # Create output subdirectories up front (skip if in-place).
    if not in_place:
        for wl in wavelengths:
            (output_dir / wl).mkdir(parents=True, exist_ok=True)

    is_tty = sys.stdout.isatty()

    grand_scaled    = 0
    grand_unchanged = 0
    grand_skipped   = 0
    grand_failed    = 0

    for wl in wavelengths:
        wl_dir     = dataset_dir / wl
        out_wl_dir = dataset_dir / wl if in_place else output_dir / wl

        scaled, unchanged, skipped, failed = scale_wavelength(
            wl=wl,
            wl_dir=wl_dir,
            out_wl_dir=out_wl_dir,
            target_wh=target_wh,
            quality=args.quality,
            workers=args.workers,
            skip_existing=args.skip_existing,
            in_place=in_place,
            is_tty=is_tty,
        )

        parts = [f"{scaled} scaled", f"{unchanged} unchanged"]
        if skipped:
            parts.append(f"{skipped} skipped")
        if failed:
            parts.append(f"{failed} FAILED")
        print(f"{wl}: {', '.join(parts)}")

        grand_scaled    += scaled
        grand_unchanged += unchanged
        grand_skipped   += skipped
        grand_failed    += failed

    print()
    print(
        f"Grand total: {grand_scaled} scaled, {grand_unchanged} unchanged"
        + (f", {grand_skipped} skipped" if grand_skipped else "")
        + (f", {grand_failed} FAILED" if grand_failed else "")
    )

    sys.exit(0 if grand_failed == 0 else 1)


if __name__ == "__main__":
    main()
