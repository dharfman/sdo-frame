#!/usr/bin/env python3
"""
tools/generate_manifest.py — Generate manifest.json + checksums.json for an SDO dataset.

Walks a dataset directory, computes SHA-256 checksums for every image file,
and writes two output files:
  manifest.json   — lightweight, always loaded by the app
  checksums.json  — full hashes, loaded only for integrity checks

The checksums_sha256 field in manifest.json is the SHA-256 of checksums.json
as written to disk, forming an integrity chain between the two files.

Usage:
    python tools/generate_manifest.py ./dataset \\
        --dataset-id sdo-weekly-2025.1.0 \\
        --version 2025.1.0 \\
        --resolution 1024

Exit codes:
    0 — success (or user declined overwrite)
    1 — error (bad args, no files found, I/O error)
    2 — missing required argument (argparse)
"""

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional


# ── Constants ─────────────────────────────────────────────────────────────────

WAVELENGTHS = ["0171", "0193", "0211", "0304", "HMIc"]

VALID_FILENAME_RE = re.compile(r'^\d{8}_\d{6}\.jpg$')
VERSION_RE        = re.compile(r'^\d{4}\.\d+\.\d+$')

SKIP_NAMES = {".DS_Store", "Thumbs.db"}


# ── Argument parsing ──────────────────────────────────────────────────────────

def parse_args() -> argparse.Namespace:
    """Parse and return CLI arguments."""
    p = argparse.ArgumentParser(
        description="Generate manifest.json + checksums.json for an SDO dataset.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument(
        "dataset_dir",
        type=Path,
        metavar="DATASET_DIR",
        help="Root dataset directory (contains per-wavelength subdirs).",
    )
    p.add_argument(
        "--dataset-id",
        required=True,
        metavar="TEXT",
        help='Human-readable dataset name, e.g. "sdo-weekly-2025.1.0".',
    )
    p.add_argument(
        "--version",
        required=True,
        metavar="YYYY.N.P",
        help='Machine-comparable version, e.g. "2025.1.0".',
    )
    p.add_argument(
        "--resolution",
        required=True,
        type=int,
        metavar="INT",
        help="Pixel width of images (e.g. 1024).",
    )
    p.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        metavar="PATH",
        help="Where to write the two JSON files. Defaults to DATASET_DIR.",
    )
    p.add_argument(
        "--update-url",
        default=None,
        metavar="TEXT",
        help="Remote manifest URL embedded in manifest.json. Defaults to null.",
    )
    p.add_argument(
        "--archive-sha256",
        default=None,
        metavar="TEXT",
        help="SHA-256 hex digest of the .tar.gz archive for this dataset. "
             "Stored as archive_sha256 in manifest.json; used by the app to "
             "verify downloaded archives before unpacking. Defaults to null.",
    )
    p.add_argument(
        "--force",
        action="store_true",
        default=False,
        help="Overwrite existing manifest/checksums files without prompting.",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Print what would be written; write nothing to disk.",
    )
    return p.parse_args()


# ── Validation ────────────────────────────────────────────────────────────────

def validate_version(version: str) -> bool:
    """Return True if version matches the required YYYY.N.P format."""
    return bool(VERSION_RE.match(version))


# ── Hashing ───────────────────────────────────────────────────────────────────

def sha256_file(path: Path) -> str:
    """Compute SHA-256 hex digest for a file. Raises OSError on read failure."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_bytes(data: bytes) -> str:
    """Compute SHA-256 hex digest for an in-memory bytes object."""
    return hashlib.sha256(data).hexdigest()


# ── File discovery ────────────────────────────────────────────────────────────

def discover_wavelength_files(dataset_dir: Path, wl: str) -> list[Path]:
    """
    Return sorted valid image files from a wavelength subdirectory.

    Prints a WARNING for each skipped file or subdirectory.
    Returns an empty list if the directory does not exist.
    """
    wl_dir = dataset_dir / wl
    if not wl_dir.exists():
        return []

    files: list[Path] = []
    for entry in sorted(wl_dir.iterdir()):
        if entry.is_dir():
            print(f"WARNING: skipping subdirectory: {entry}")
            continue
        if entry.name in SKIP_NAMES:
            print(f"WARNING: skipping known junk file: {entry}")
            continue
        if not VALID_FILENAME_RE.match(entry.name):
            print(f"WARNING: skipping unrecognised file: {entry}")
            continue
        files.append(entry)

    return files  # already sorted by iterdir + sorted()


def warn_unrecognised_toplevel(dataset_dir: Path) -> None:
    """Warn about any top-level subdirectories not in the known wavelength list."""
    for entry in sorted(dataset_dir.iterdir()):
        if entry.is_dir() and entry.name not in WAVELENGTHS:
            print(f"WARNING: skipping unrecognised top-level directory: {entry}")


# ── Core hashing ──────────────────────────────────────────────────────────────

def hash_wavelength(
    dataset_dir: Path,
    wl: str,
) -> tuple[dict[str, str], int]:
    """
    Discover and hash all valid files in a wavelength directory.

    Prints a progress line: "[wl] Hashing N files...  done."
    Returns (file_hashes, count) where file_hashes maps
    "wl/filename.jpg" -> "sha256:<lowercase hex>".
    Exits with code 1 on any file read error.
    """
    files = discover_wavelength_files(dataset_dir, wl)
    count = len(files)

    if count == 0:
        return {}, 0

    print(f"  [{wl}] Hashing {count} files...", end="  ", flush=True)

    file_hashes: dict[str, str] = {}
    for path in files:
        try:
            digest = sha256_file(path)
        except OSError as exc:
            print(f"\nERROR: could not read {path}: {exc}", file=sys.stderr)
            sys.exit(1)
        file_hashes[f"{wl}/{path.name}"] = f"sha256:{digest}"

    print("done.")
    return file_hashes, count


# ── Output builders ───────────────────────────────────────────────────────────

def build_checksums_text(version: str, all_files: dict[str, str]) -> str:
    """
    Build checksums.json as a text string with LF line endings.

    Files dict is sorted by key for deterministic output.
    """
    data = {
        "dataset_version": version,
        "files": dict(sorted(all_files.items())),
    }
    text = json.dumps(data, indent=2)
    if not text.endswith("\n"):
        text += "\n"
    return text


def build_manifest_text(
    dataset_id: str,
    version: str,
    resolution: int,
    frame_counts: dict[str, int],
    wavelengths: list[str],
    checksums_sha256: str,
    update_url: Optional[str],
    archive_sha256: Optional[str],
    generated_at: str,
) -> str:
    """
    Build manifest.json as a text string with LF line endings.

    Keys are inserted in the documented order; sort_keys is never used.
    """
    manifest: dict = {}
    manifest["dataset_id"]       = dataset_id
    manifest["dataset_version"]  = version
    manifest["resolution_px"]    = resolution
    manifest["frame_counts"]     = frame_counts
    manifest["wavelengths"]      = wavelengths
    manifest["checksums_sha256"] = checksums_sha256
    manifest["update_url"]       = update_url
    manifest["archive_sha256"]   = archive_sha256
    manifest["generated_at"]     = generated_at

    text = json.dumps(manifest, indent=2)
    if not text.endswith("\n"):
        text += "\n"
    return text


# ── Overwrite guard ───────────────────────────────────────────────────────────

def check_overwrite(output_dir: Path, force: bool) -> bool:
    """
    Return True if writing may proceed, False if the user declined.

    Skips the prompt entirely when --force is set.
    Treats anything other than 'y' / 'Y' as a decline.
    """
    if force:
        return True

    existing = any(
        (output_dir / name).exists()
        for name in ("manifest.json", "checksums.json")
    )
    if not existing:
        return True

    try:
        answer = input("Output files already exist. Overwrite? [y/N] ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return False

    return answer in ("y", "Y")


# ── Summary table ─────────────────────────────────────────────────────────────

def print_summary(
    wl_counts: dict[str, int],
    wavelengths: list[str],
    checksums_sha256: str,
    output_dir_display: str,
    dry_run: bool,
) -> None:
    """Print the final summary table to stdout."""
    total = sum(wl_counts[wl] for wl in wavelengths)
    nwl   = len(wavelengths)

    print()
    print(f"  {'Wavelength':<12}{'Files':>6}  SHA-256")
    for wl in wavelengths:
        print(f"  {wl:<12}{wl_counts[wl]:>6}  \u2713")
    print(f"  {'─' * 25}")
    print(f"  Total: {total} files across {nwl} wavelength{'s' if nwl != 1 else ''}")
    print(f"  checksums_sha256: {checksums_sha256[:16]}...")

    if dry_run:
        print("  Dry run \u2014 nothing written.")
    else:
        print(f"  Written to: {output_dir_display}")


# ── Entry point ───────────────────────────────────────────────────────────────

def main() -> None:
    """Main entry point."""
    args = parse_args()

    # Validate --version before touching any files.
    if not validate_version(args.version):
        print(
            f"ERROR: --version must be YYYY.N.P (e.g. 2025.1.0), got: {args.version!r}",
            file=sys.stderr,
        )
        sys.exit(1)

    dataset_dir: Path = args.dataset_dir
    if not dataset_dir.exists() or not dataset_dir.is_dir():
        print(f"ERROR: dataset directory not found: {dataset_dir}", file=sys.stderr)
        sys.exit(1)

    output_dir: Path        = args.output_dir if args.output_dir is not None else dataset_dir
    output_dir_display: str = str(args.output_dir if args.output_dir is not None else args.dataset_dir)

    # Warn about any unrecognised top-level subdirectories.
    warn_unrecognised_toplevel(dataset_dir)

    # Hash all wavelength directories.
    all_files: dict[str, str] = {}   # "wl/filename.jpg" -> "sha256:<hex>"
    wl_counts: dict[str, int] = {}
    present_wavelengths: list[str] = []

    for wl in WAVELENGTHS:
        file_hashes, count = hash_wavelength(dataset_dir, wl)
        if count == 0:
            continue
        all_files.update(file_hashes)
        wl_counts[wl] = count
        present_wavelengths.append(wl)

    if not all_files:
        print(
            "ERROR: no valid files found across all wavelength directories.",
            file=sys.stderr,
        )
        sys.exit(1)

    # Build checksums.json content and hash it for the integrity chain.
    checksums_text   = build_checksums_text(args.version, all_files)
    checksums_bytes  = checksums_text.encode("utf-8")
    checksums_sha256 = sha256_bytes(checksums_bytes)

    # Build manifest.json (checksums_sha256 is now known).
    generated_at   = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    frame_counts   = {wl: wl_counts[wl] for wl in present_wavelengths}
    manifest_text  = build_manifest_text(
        dataset_id=args.dataset_id,
        version=args.version,
        resolution=args.resolution,
        frame_counts=frame_counts,
        wavelengths=present_wavelengths,
        checksums_sha256=checksums_sha256,
        update_url=args.update_url,
        archive_sha256=args.archive_sha256,
        generated_at=generated_at,
    )

    # Print summary (always — even in dry-run).
    print_summary(
        wl_counts=wl_counts,
        wavelengths=present_wavelengths,
        checksums_sha256=checksums_sha256,
        output_dir_display=output_dir_display,
        dry_run=args.dry_run,
    )

    if args.dry_run:
        sys.exit(0)

    # Ensure output directory exists.
    output_dir.mkdir(parents=True, exist_ok=True)

    # Overwrite guard — prompt only if needed and --force not set.
    if not check_overwrite(output_dir, args.force):
        sys.exit(0)

    # Write both files.  Both are fully computed in memory before any disk I/O.
    # newline='\n' ensures LF endings on all platforms so checksums_sha256 is stable.
    try:
        checksums_path = output_dir / "checksums.json"
        with open(checksums_path, "w", newline="\n", encoding="utf-8") as f:
            f.write(checksums_text)

        manifest_path = output_dir / "manifest.json"
        with open(manifest_path, "w", newline="\n", encoding="utf-8") as f:
            f.write(manifest_text)
    except OSError as exc:
        print(f"ERROR: could not write output files: {exc}", file=sys.stderr)
        sys.exit(1)

    sys.exit(0)


if __name__ == "__main__":
    main()
