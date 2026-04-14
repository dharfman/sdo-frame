#!/usr/bin/env python3
"""
validate_dataset.py — Defect-detection for SDO dataset directories.

Runs five passes per wavelength:
  1. zero_byte        — files that are 0 bytes
  2. corrupt          — files Pillow cannot open/verify
  3. duplicate_stem   — multiple files sharing the same timestamp stem
  4. unparseable_stem — files whose stem does not match YYYYMMDD_HHMMSS
  5. gap              — consecutive frames separated by more than the
                        cadence threshold (report-only; never deleted)

Usage:
  python tools/validate_dataset.py --dataset-dir ./dataset
  python tools/validate_dataset.py --dataset-dir ./dataset --fix --gaps
"""

import argparse
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from PIL import Image

# ── Constants ─────────────────────────────────────────────────────────────────

WAVELENGTHS = ["0171", "0193", "0211", "0304", "HMIc"]

AIA_CADENCE_MINUTES  = 10
HMIC_CADENCE_MINUTES = 15

DEFAULT_GAP_THRESHOLD_AIA = 15   # minutes; 1.5× AIA cadence
DEFAULT_GAP_THRESHOLD_HMI = 20   # minutes; ~1.3× HMIc cadence

FIXABLE_KINDS = {"zero_byte", "corrupt", "duplicate_stem", "unparseable_stem"}


# ── Argument parsing ──────────────────────────────────────────────────────────

def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Validate a downloaded SDO dataset directory.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument(
        "--dataset-dir",
        default="./dataset",
        type=Path,
        help="Root of the two-tier dataset (contains per-wavelength subdirs).",
    )
    p.add_argument(
        "--wavelengths",
        default=",".join(WAVELENGTHS),
        help="Comma-separated list of wavelengths to check.",
    )
    p.add_argument(
        "--fix",
        action="store_true",
        default=False,
        help="Remove bad files in place (zero_byte, corrupt, duplicate_stem, unparseable_stem).",
    )
    p.add_argument(
        "--gaps",
        action="store_true",
        default=False,
        help="Report time gaps exceeding the cadence threshold.",
    )
    p.add_argument(
        "--gap-threshold-aia",
        type=int,
        default=DEFAULT_GAP_THRESHOLD_AIA,
        metavar="MINUTES",
        help="Flag AIA gaps larger than this many minutes.",
    )
    p.add_argument(
        "--gap-threshold-hmi",
        type=int,
        default=DEFAULT_GAP_THRESHOLD_HMI,
        metavar="MINUTES",
        help="Flag HMIc gaps larger than this many minutes.",
    )
    return p.parse_args()


# ── Helpers ───────────────────────────────────────────────────────────────────

def stem_to_dt(path: Path) -> datetime | None:
    """Parse YYYYMMDD_HHMMSS from a filename stem. Returns None on mismatch."""
    try:
        return datetime.strptime(path.stem, "%Y%m%d_%H%M%S")
    except ValueError:
        return None


# ── Core validation ───────────────────────────────────────────────────────────

def check_wavelength(
    wl_dir: Path,
    wl: str,
    gap_threshold_minutes: int,
    check_gaps: bool,
) -> list[dict]:
    """
    Run all five defect passes against a single wavelength directory.

    Returns a list of issue dicts:
        {"kind": str, "path": Path, "detail": str}

    Gap issues are included in the list but are never removed by fix_issues().
    """
    issues: list[dict] = []

    if not wl_dir.exists() or not wl_dir.is_dir():
        return issues

    all_files = sorted(wl_dir.glob("*.jpg"))
    if not all_files:
        return issues

    flagged: set[Path] = set()

    # ── Pass 1: zero-byte files ───────────────────────────────────────────────
    for path in all_files:
        if path.stat().st_size == 0:
            issues.append({"kind": "zero_byte", "path": path, "detail": "0 bytes"})
            flagged.add(path)

    # ── Pass 2: corrupt JPEGs ─────────────────────────────────────────────────
    for path in all_files:
        if path in flagged:
            continue
        try:
            with Image.open(path) as img:
                img.verify()
        except Exception as exc:
            issues.append({
                "kind": "corrupt",
                "path": path,
                "detail": str(exc).splitlines()[0],
            })
            flagged.add(path)

    # ── Pass 3: duplicate stems ───────────────────────────────────────────────
    # Group by stem; if more than one file shares a stem, keep the first
    # (alphabetically earliest) and flag the rest.
    stem_groups: dict[str, list[Path]] = defaultdict(list)
    for path in all_files:
        if path not in flagged:
            stem_groups[path.stem].append(path)

    for stem, paths in stem_groups.items():
        if len(paths) > 1:
            for duplicate in paths[1:]:   # keep paths[0], flag the rest
                issues.append({
                    "kind": "duplicate_stem",
                    "path": duplicate,
                    "detail": f"stem '{stem}' shared by {len(paths)} files",
                })
                flagged.add(duplicate)

    # ── Pass 4: unparseable stems ─────────────────────────────────────────────
    for path in all_files:
        if path in flagged:
            continue
        if stem_to_dt(path) is None:
            issues.append({
                "kind": "unparseable_stem",
                "path": path,
                "detail": f"stem '{path.stem}' does not match YYYYMMDD_HHMMSS",
            })
            flagged.add(path)

    # ── Pass 5: time gaps (report-only) ──────────────────────────────────────
    if not check_gaps:
        return issues

    # Build a sorted list of (datetime, path) for clean files only.
    timed: list[tuple[datetime, Path]] = []
    for path in all_files:
        if path in flagged:
            continue
        dt = stem_to_dt(path)
        if dt is not None:
            timed.append((dt, path))

    timed.sort()   # already sorted by filename, but be explicit

    if len(timed) < 2:
        return issues   # single frame or empty after filtering — nothing to compare

    threshold_secs = gap_threshold_minutes * 60
    for i in range(1, len(timed)):
        t_prev, p_prev = timed[i - 1]
        t_curr, p_curr = timed[i]
        delta_secs = (t_curr - t_prev).total_seconds()
        if delta_secs > threshold_secs:
            delta_min = delta_secs / 60
            issues.append({
                "kind": "gap",
                "path": p_curr,
                "detail": (
                    f"{delta_min:.1f} min gap before this frame "
                    f"(threshold {gap_threshold_minutes} min); "
                    f"previous frame: {p_prev.name}"
                ),
            })

    return issues


# ── Fix ───────────────────────────────────────────────────────────────────────

def fix_issues(issues: list[dict]) -> int:
    """
    Delete files for all fixable issue kinds.
    Prints each deletion before removing.
    Returns the number of files deleted.
    """
    deleted = 0
    seen: set[Path] = set()   # a path may appear in multiple passes; only delete once

    for issue in issues:
        if issue["kind"] not in FIXABLE_KINDS:
            continue
        path: Path = issue["path"]
        if path in seen:
            continue
        seen.add(path)
        print(f"  REMOVING [{issue['kind']}] {path}")
        path.unlink(missing_ok=True)
        deleted += 1

    return deleted


# ── Reporting ─────────────────────────────────────────────────────────────────

def print_report(wl: str, total_files: int, issues: list[dict], fixed: int) -> None:
    """
    Print one line per issue, then the per-wavelength summary line.

    Summary format:
      0171: 6552 frames — 2 zero_byte, 1 corrupt, 0 duplicate_stem,
            1 unparseable_stem, 1 gap  [4 deleted]
    """
    for issue in issues:
        print(f"  {wl}/{issue['path'].name}: [{issue['kind']}] {issue['detail']}")

    by_kind: dict[str, int] = defaultdict(int)
    for issue in issues:
        by_kind[issue["kind"]] += 1

    counts_str = ", ".join(
        f"{by_kind.get(k, 0)} {k}"
        for k in ("zero_byte", "corrupt", "duplicate_stem", "unparseable_stem", "gap")
    )

    deleted_str = f"  [{fixed} deleted]" if fixed else ""
    print(f"{wl}: {total_files} frames — {counts_str}{deleted_str}")


# ── Entry point ───────────────────────────────────────────────────────────────

def main() -> None:
    args = parse_args()

    dataset_dir: Path = args.dataset_dir
    if not dataset_dir.exists():
        print(f"ERROR: dataset directory not found: {dataset_dir}", file=sys.stderr)
        sys.exit(1)

    wavelengths = [w.strip() for w in args.wavelengths.split(",") if w.strip()]

    grand_total_issues = 0
    grand_total_deleted = 0

    for wl in wavelengths:
        wl_dir = dataset_dir / wl

        # Determine gap threshold for this wavelength.
        gap_threshold = (
            args.gap_threshold_hmi if wl == "HMIc" else args.gap_threshold_aia
        )

        issues = check_wavelength(
            wl_dir=wl_dir,
            wl=wl,
            gap_threshold_minutes=gap_threshold,
            check_gaps=args.gaps,
        )

        # Count files before any deletions for the report.
        if wl_dir.exists() and wl_dir.is_dir():
            total_files = len(list(wl_dir.glob("*.jpg")))
        else:
            total_files = 0

        fixed = 0
        if args.fix and issues:
            fixed = fix_issues(issues)

        print_report(wl, total_files, issues, fixed)

        grand_total_issues += len(issues)
        grand_total_deleted += fixed

    print()
    print(
        f"Grand total: {grand_total_issues} issue(s) found"
        + (f", {grand_total_deleted} file(s) deleted" if grand_total_deleted else "")
    )

    sys.exit(0 if grand_total_issues == 0 else 1)


if __name__ == "__main__":
    main()
