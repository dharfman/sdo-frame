#!/usr/bin/env python3
"""
tools/package_dataset.py — Verify and package an SDO dataset for distribution.

Verifies a prepared dataset directory (manifest + checksums integrity, random
spot-check of file hashes) then produces two distributable archives:
  <dataset_id>.tar.gz
  <dataset_id>.zip

Assumes generate_manifest.py has already been run.  Both manifest.json and
checksums.json must exist in the dataset directory before this tool is invoked.

Usage:
    python tools/package_dataset.py ./dataset
    python tools/package_dataset.py ./dataset --output-dir ./dist
    python tools/package_dataset.py ./dataset --dry-run
    python tools/package_dataset.py ./dataset --force --seed 42

Exit codes:
    0 — success (or user declined overwrite)
    1 — verification failure or I/O error
    2 — missing required argument (argparse)
"""

import argparse
import hashlib
import io
import json
import random
import re
import sys
import tarfile
import zipfile
from pathlib import Path
from typing import Optional


# ── Constants ─────────────────────────────────────────────────────────────────

REQUIRED_MANIFEST_FIELDS = [
    "dataset_id",
    "dataset_version",
    "resolution_px",
    "frame_counts",
    "wavelengths",
    "checksums_sha256",
    "generated_at",
]

VALID_FILENAME_RE   = re.compile(r'^\d{8}_\d{6}\.jpg$')
SPOT_CHECK_FRACTION = 0.05   # 5%
SPOT_CHECK_MIN      = 1
SPOT_CHECK_MAX      = 20


# ── Argument parsing ──────────────────────────────────────────────────────────

def parse_args() -> argparse.Namespace:
    """Parse and return CLI arguments."""
    p = argparse.ArgumentParser(
        description="Verify and package an SDO dataset directory for distribution.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument(
        "dataset_dir",
        type=Path,
        metavar="DATASET_DIR",
        help="Root dataset directory (contains per-wavelength subdirs, "
             "manifest.json, checksums.json).",
    )
    p.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        metavar="PATH",
        help="Where to write the archives. Defaults to parent of DATASET_DIR.",
    )
    p.add_argument(
        "--seed",
        type=int,
        default=None,
        metavar="INT",
        help="Random seed for reproducible spot-check sampling.",
    )
    p.add_argument(
        "--force",
        action="store_true",
        default=False,
        help="Overwrite existing archives without prompting.",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Run all verification steps; print what would be written; "
             "do not write any files.",
    )
    return p.parse_args()


# ── Hashing ───────────────────────────────────────────────────────────────────

def sha256_file(path: Path) -> str:
    """Compute SHA-256 hex digest for a file. Raises OSError on read failure."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_bytes(data: bytes) -> str:
    """Compute SHA-256 hex digest for in-memory bytes."""
    return hashlib.sha256(data).hexdigest()


# ── Manifest loading ──────────────────────────────────────────────────────────

def load_manifest(dataset_dir: Path) -> dict:
    """
    Load and validate manifest.json from dataset_dir.

    Exits with code 1 if the file is missing, malformed, or has missing fields.
    """
    manifest_path = dataset_dir / "manifest.json"
    if not manifest_path.exists():
        print(
            f"ERROR: manifest.json not found in {dataset_dir} "
            "— run generate_manifest.py first",
            file=sys.stderr,
        )
        sys.exit(1)

    try:
        with open(manifest_path, encoding="utf-8") as f:
            manifest = json.load(f)
    except json.JSONDecodeError as exc:
        print(f"ERROR: manifest.json is malformed: {exc}", file=sys.stderr)
        sys.exit(1)

    missing = [fld for fld in REQUIRED_MANIFEST_FIELDS if fld not in manifest]
    if missing:
        print(
            f"ERROR: manifest.json is missing required fields: {', '.join(missing)}",
            file=sys.stderr,
        )
        sys.exit(1)

    return manifest


# ── Checksums verification ────────────────────────────────────────────────────

def load_and_verify_checksums(dataset_dir: Path, manifest: dict) -> dict:
    """
    Load checksums.json and verify its hash against manifest.json.

    Returns the parsed checksums dict.
    Exits with code 1 on missing file, hash mismatch, or malformed JSON.
    """
    checksums_path = dataset_dir / "checksums.json"
    if not checksums_path.exists():
        print(
            "ERROR: checksums.json not found — run generate_manifest.py first",
            file=sys.stderr,
        )
        sys.exit(1)

    with open(checksums_path, "rb") as f:
        raw_bytes = f.read()

    actual_hash   = sha256_bytes(raw_bytes)
    expected_hash = manifest["checksums_sha256"]

    if actual_hash != expected_hash:
        print(
            "ERROR: checksums.json has been modified since manifest.json was generated "
            "— re-run generate_manifest.py",
            file=sys.stderr,
        )
        sys.exit(1)

    try:
        checksums = json.loads(raw_bytes.decode("utf-8"))
    except json.JSONDecodeError as exc:
        print(f"ERROR: checksums.json is malformed: {exc}", file=sys.stderr)
        sys.exit(1)

    return checksums


# ── Spot-check ────────────────────────────────────────────────────────────────

def spot_check_files(
    dataset_dir: Path,
    checksums: dict,
    seed: Optional[int],
) -> int:
    """
    Randomly sample and re-hash files from checksums.json.

    Prints each file as it is verified.  Exits with code 1 if any hash fails.
    Returns the number of files sampled.
    """
    all_keys = list(checksums.get("files", {}).keys())
    total    = len(all_keys)
    n_sample = max(SPOT_CHECK_MIN, min(SPOT_CHECK_MAX, round(total * SPOT_CHECK_FRACTION)))
    n_sample = min(n_sample, total)  # can't sample more than we have

    rng    = random.Random(seed)
    sample = rng.sample(all_keys, n_sample)

    for rel_key in sample:
        expected_entry = checksums["files"][rel_key]
        expected_hex   = (
            expected_entry.split(":", 1)[1]
            if ":" in expected_entry
            else expected_entry
        )

        file_path = dataset_dir / Path(rel_key)
        try:
            actual_hex = sha256_file(file_path)
        except OSError as exc:
            print(f"\nERROR: could not read {rel_key}: {exc}", file=sys.stderr)
            sys.exit(1)

        if actual_hex == expected_hex:
            print(f"  [spot-check] {rel_key}  \u2713")
        else:
            print(f"  [spot-check] {rel_key}  FAIL", flush=True)
            print(
                f"ERROR: spot-check failed for {rel_key}\n"
                f"  expected: sha256:{expected_hex}\n"
                f"  actual:   sha256:{actual_hex}",
                file=sys.stderr,
            )
            sys.exit(1)

    return n_sample


# ── Verification summary ──────────────────────────────────────────────────────

def print_verification_summary(n_sampled: int, total_files: int) -> None:
    """Print the three-row verification summary table."""
    print()
    print("  Verification")
    print("  " + "\u2500" * 38)
    print("  manifest.json       \u2713")
    print("  checksums.json      \u2713  (hash matches manifest)")
    print(f"  spot-check          \u2713  ({n_sampled} of {total_files} files sampled)")


# ── File collection ───────────────────────────────────────────────────────────

def collect_image_files(
    dataset_dir: Path,
    manifest: dict,
    checksums: dict,
) -> list[tuple[Path, str]]:
    """
    Return (local_path, archive_internal_path) for every image in checksums.json.

    Only includes files whose wavelength appears in manifest.json wavelengths.
    Archive paths are rooted at dataset_id (e.g. "sdo-weekly-2025.1.0/0171/...").
    """
    dataset_id     = manifest["dataset_id"]
    allowed_wls    = set(manifest["wavelengths"])
    files: list[tuple[Path, str]] = []

    for rel_key in sorted(checksums.get("files", {}).keys()):
        parts = Path(rel_key).parts   # ("0171", "20240107_000634.jpg")
        if len(parts) == 2 and parts[0] in allowed_wls:
            files.append((dataset_dir / Path(rel_key), f"{dataset_id}/{rel_key}"))

    return files


# ── Overwrite guard ───────────────────────────────────────────────────────────

def check_overwrite(output_dir: Path, archive_stem: str, force: bool) -> bool:
    """
    Return True if writing may proceed, False if the user declined.

    Skips the prompt entirely when --force is set.
    Treats anything other than 'y' / 'Y' as a decline.
    """
    if force:
        return True

    existing = any(
        (output_dir / name).exists()
        for name in (f"{archive_stem}.tar.gz", f"{archive_stem}.zip")
    )
    if not existing:
        return True

    try:
        answer = input("Archives already exist. Overwrite? [y/N] ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return False

    return answer in ("y", "Y")


# ── Formatting ────────────────────────────────────────────────────────────────

def format_size(n_bytes: int) -> str:
    """Format a byte count as a human-readable size string."""
    if n_bytes >= 1_000_000_000:
        return f"{n_bytes / 1_000_000_000:.1f} GB"
    if n_bytes >= 1_000_000:
        return f"{n_bytes / 1_000_000:.0f} MB"
    if n_bytes >= 1_000:
        return f"{n_bytes / 1_000:.0f} KB"
    return f"{n_bytes} B"


# ── Archive creation ──────────────────────────────────────────────────────────

def create_archives(
    image_files: list[tuple[Path, str]],
    dataset_dir: Path,
    manifest: dict,
    tar_path: Path,
    zip_path: Path,
) -> None:
    """
    Write tar.gz and zip archives in a single pass through the file list.

    Each file is read from disk once; bytes are written to both archives.
    Prints per-wavelength progress lines.  Exits with code 1 on any I/O error.
    """
    dataset_id = manifest["dataset_id"]

    # Group image files by wavelength for progress reporting (order preserved).
    wl_groups: dict[str, list[tuple[Path, str]]] = {
        wl: [] for wl in manifest["wavelengths"]
    }
    for local, arc in image_files:
        wl = Path(arc).parts[1]  # e.g. "0171" from "dataset_id/0171/file.jpg"
        if wl in wl_groups:
            wl_groups[wl].append((local, arc))

    json_files = [
        (dataset_dir / "manifest.json",  f"{dataset_id}/manifest.json"),
        (dataset_dir / "checksums.json", f"{dataset_id}/checksums.json"),
    ]

    with tarfile.open(tar_path, "w:gz") as tf, \
         zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:

        # ── Image files, wavelength by wavelength ──────────────────────────
        for wl in manifest["wavelengths"]:
            files = wl_groups[wl]
            count = len(files)
            print(f"  [{wl}] Adding {count} files...", end="  ", flush=True)

            for local, arc in files:
                try:
                    data = local.read_bytes()
                except OSError as exc:
                    print(f"\nERROR: could not read {local}: {exc}", file=sys.stderr)
                    sys.exit(1)

                ti       = tarfile.TarInfo(name=arc)
                ti.size  = len(data)
                tf.addfile(ti, io.BytesIO(data))
                zf.writestr(arc, data)

            print("done.")

        # ── manifest.json + checksums.json ─────────────────────────────────
        for local, arc in json_files:
            try:
                data = local.read_bytes()
            except OSError as exc:
                print(f"\nERROR: could not read {local}: {exc}", file=sys.stderr)
                sys.exit(1)

            ti       = tarfile.TarInfo(name=arc)
            ti.size  = len(data)
            tf.addfile(ti, io.BytesIO(data))
            zf.writestr(arc, data)


# ── Summary table ─────────────────────────────────────────────────────────────

def print_archive_summary(
    archive_stem: str,
    tar_path: Path,
    zip_path: Path,
    manifest: dict,
    output_dir_display: str,
    dry_run: bool,
) -> None:
    """Print the final archive summary table."""
    tar_name = f"{archive_stem}.tar.gz"
    zip_name = f"{archive_stem}.zip"

    if dry_run:
        tar_size = "N/A"
        zip_size = "N/A"
    else:
        tar_size = format_size(tar_path.stat().st_size)
        zip_size = format_size(zip_path.stat().st_size)

    total_files = sum(manifest["frame_counts"].values())
    n_wl        = len(manifest["wavelengths"])

    col_w = max(len(tar_name), len(zip_name)) + 2

    print()
    print(f"  {'Archive':<{col_w}}Size")
    print(f"  {tar_name:<{col_w}}{tar_size}")
    print(f"  {zip_name:<{col_w}}{zip_size}")
    print("  " + "\u2500" * (col_w + 10))
    print(f"  {total_files} files across {n_wl} wavelength{'s' if n_wl != 1 else ''}")

    if dry_run:
        print("  Dry run \u2014 nothing written.")
    else:
        print(f"  Written to: {output_dir_display}")


# ── Entry point ───────────────────────────────────────────────────────────────

def main() -> None:
    """Main entry point."""
    args = parse_args()

    dataset_dir: Path = args.dataset_dir
    if not dataset_dir.exists() or not dataset_dir.is_dir():
        print(f"ERROR: dataset directory not found: {dataset_dir}", file=sys.stderr)
        sys.exit(1)

    # ── Step 1: Load and validate manifest.json ────────────────────────────
    manifest = load_manifest(dataset_dir)

    # ── Step 2: Verify checksums.json integrity ────────────────────────────
    checksums = load_and_verify_checksums(dataset_dir, manifest)

    # ── Step 3: Spot-check file integrity ─────────────────────────────────
    total_files = len(checksums.get("files", {}))
    n_sampled   = spot_check_files(dataset_dir, checksums, args.seed)

    # ── Verification summary ───────────────────────────────────────────────
    print_verification_summary(n_sampled, total_files)

    # ── Resolve paths ──────────────────────────────────────────────────────
    output_dir: Path        = args.output_dir if args.output_dir is not None else dataset_dir.parent
    output_dir_display: str = str(args.output_dir if args.output_dir is not None else dataset_dir.parent)

    dataset_id   = manifest["dataset_id"]
    archive_stem = dataset_id
    tar_path     = output_dir / f"{archive_stem}.tar.gz"
    zip_path     = output_dir / f"{archive_stem}.zip"

    # ── Collect files ──────────────────────────────────────────────────────
    image_files = collect_image_files(dataset_dir, manifest, checksums)

    if args.dry_run:
        print_archive_summary(
            archive_stem=archive_stem,
            tar_path=tar_path,
            zip_path=zip_path,
            manifest=manifest,
            output_dir_display=output_dir_display,
            dry_run=True,
        )
        sys.exit(0)

    # ── Overwrite guard ────────────────────────────────────────────────────
    output_dir.mkdir(parents=True, exist_ok=True)
    if not check_overwrite(output_dir, archive_stem, args.force):
        sys.exit(0)

    # ── Create archives ────────────────────────────────────────────────────
    print()
    create_archives(image_files, dataset_dir, manifest, tar_path, zip_path)

    # ── Final summary ──────────────────────────────────────────────────────
    print_archive_summary(
        archive_stem=archive_stem,
        tar_path=tar_path,
        zip_path=zip_path,
        manifest=manifest,
        output_dir_display=output_dir_display,
        dry_run=False,
    )

    sys.exit(0)


if __name__ == "__main__":
    main()
