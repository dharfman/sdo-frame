#!/usr/bin/env python3
"""
tools/download_dataset.py

Downloads all SDO (Solar Dynamics Observatory) browse images from NASA's
archive for every Sunday of a given year, across all five wavelengths.

Saves files to:
    <output-dir>/<wavelength>/YYYYMMDD_HHMMSS.jpg

The filename convention is identical to the existing rolling cache so the
app's playlist logic works against dataset directories without modification.

The download is resumable: each date is checked against what is already on
disk before any network calls are made. A date is skipped entirely if every
file listed on the NASA browse page is already present. Partial dates (from
an interrupted run) download only the missing files.

Usage:
    python tools/download_dataset.py --year 2024
    python tools/download_dataset.py --year 2024 --output-dir ./build/raw
    python tools/download_dataset.py --year 2024 --wavelengths 0171,0304
    python tools/download_dataset.py --year 2024 --workers 12

Deferred flags (not yet implemented — planned for the curated-highlights
workflow once the weekly-snapshot flow is proven):
    --start DATE        Start date (YYYY-MM-DD); replaces --year for arbitrary
                        date ranges.
    --end DATE          End date (YYYY-MM-DD).
    --days-of-week DOW  Comma-separated day names, e.g. "sun,mon". Combined
                        with --start/--end this reproduces --year sun behaviour
                        and also supports sparse custom schedules.
    --date-list FILE    Path to a plain-text file of YYYY-MM-DD dates, one per
                        line. Intended for hand-curated highlights subsets where
                        specific high-interest days are selected after the
                        weekly download completes.
"""

import re
import sys
import argparse
import threading
from pathlib import Path
from datetime import date, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Optional

import requests

# ── Constants ──────────────────────────────────────────────────────────────────

WAVELENGTHS = ["0171", "0304", "0193", "0211", "HMIIC"]
RESOLUTION  = "1024"
SDO_BASE    = "https://sdo.gsfc.nasa.gov"
BROWSE_URL  = SDO_BASE + "/assets/img/browse/{y}/{m}/{d}/"

DEFAULT_OUTPUT_DIR = Path("dataset")
DEFAULT_WORKERS    = 8
REQUEST_TIMEOUT    = 20  # seconds per request

# ── Date helpers ───────────────────────────────────────────────────────────────

def sundays_in_year(year: int) -> list[date]:
    """
    Return every Sunday in the given calendar year.

    Most years have 52 Sundays; years where Jan 1 falls on Sunday (e.g. 2023,
    2034) have 53. The loop handles both cases correctly by advancing by 7
    days until the year boundary is crossed.
    """
    d = date(year, 1, 1)
    d += timedelta(days=(6 - d.weekday()) % 7)  # advance to first Sunday
    sundays: list[date] = []
    while d.year == year:
        sundays.append(d)
        d += timedelta(days=7)
    return sundays

# ── NASA browse helpers ────────────────────────────────────────────────────────

def list_browse_day(wl: str, day: date) -> Optional[list[tuple[str, str]]]:
    """
    Fetch the NASA SDO browse index for (wavelength, day) and return a list
    of (download_url, stem) pairs.

    Stems use the existing cache convention: YYYYMMDD_HHMMSS (the
    _1024_<WL> suffix that appears in server filenames is stripped).

    Returns None if the HTTP request fails (network or server error).
    Returns an empty list if the page loads but contains no matching files
    (NASA data not yet available for that date).
    """
    url = BROWSE_URL.format(
        y=day.strftime("%Y"), m=day.strftime("%m"), d=day.strftime("%d")
    )
    try:
        r = requests.get(url, timeout=REQUEST_TIMEOUT)
        r.raise_for_status()
    except Exception as exc:
        print(f"\n  [error] listing failed {day} {wl}: {exc}", file=sys.stderr)
        return None

    pattern = re.compile(
        rf'\b({day.strftime("%Y%m%d")}_\d{{6}}_{re.escape(RESOLUTION)}_{re.escape(wl)}\.jpg)\b'
    )
    results: list[tuple[str, str]] = []
    for fname in pattern.findall(r.text):
        stem = fname[: fname.rfind(f"_{RESOLUTION}")]
        results.append((url + fname, stem))
    return results


def existing_stems(output_dir: Path, wl: str, day: date) -> set[str]:
    """Return stems already present on disk for the given wavelength and date."""
    prefix = day.strftime("%Y%m%d")
    wl_dir = output_dir / wl
    if not wl_dir.exists():
        return set()
    return {p.stem for p in wl_dir.glob(f"{prefix}_*.jpg")}

# ── Download ───────────────────────────────────────────────────────────────────

def download_one(url: str, dest: Path) -> bool:
    """
    Download a single file to dest.  Returns True on success.

    Note: dest.write_bytes() is not atomic — a crash mid-write can leave a
    partial file.  tools/validate_dataset.py is the right place to detect and
    remove these; we do not add write-then-rename overhead here.
    """
    try:
        r = requests.get(url, timeout=REQUEST_TIMEOUT)
        r.raise_for_status()
        dest.write_bytes(r.content)
        return True
    except Exception as exc:
        print(f"\n  [error] download failed {url}: {exc}", file=sys.stderr)
        return False


def download_day(
    output_dir: Path,
    wl: str,
    day: date,
    workers: int,
    is_tty: bool,
) -> tuple[int, int, int, bool]:
    """
    Download all frames for (wavelength, day) not already present on disk.

    Returns (new, already_had, failed, listing_failed):
        new            — files successfully downloaded this run
        already_had    — files skipped because they were already on disk
        failed         — files whose download request failed
        listing_failed — True if the browse-page request itself failed
    """
    server_files = list_browse_day(wl, day)
    if server_files is None:
        return 0, 0, 0, True

    have     = existing_stems(output_dir, wl, day)
    to_fetch = [(url, stem) for url, stem in server_files if stem not in have]
    already_had = len(server_files) - len(to_fetch)

    if not to_fetch:
        return 0, already_had, 0, False

    total   = len(to_fetch)
    counter = {"new": 0, "failed": 0}
    lock    = threading.Lock()
    wl_dir  = output_dir / wl

    def _fetch(url: str, stem: str) -> None:
        ok = download_one(url, wl_dir / f"{stem}.jpg")
        with lock:
            if ok:
                counter["new"] += 1
            else:
                counter["failed"] += 1
            if is_tty:
                done = counter["new"] + counter["failed"]
                print(
                    f"  [{wl}] {day}  {done}/{total} frames   ",
                    end="\r", flush=True,
                )

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(_fetch, url, stem) for url, stem in to_fetch]
        for f in as_completed(futures):
            f.result()  # re-raise any unexpected exception from _fetch

    return counter["new"], already_had, counter["failed"], False

# ── CLI ────────────────────────────────────────────────────────────────────────

def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Download SDO browse images for every Sunday of a given year.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument(
        "--year", type=int, required=True,
        help="Calendar year to download (e.g. 2024).",
    )
    p.add_argument(
        "--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR, metavar="DIR",
        help="Root output directory.",
    )
    p.add_argument(
        "--wavelengths", default=",".join(WAVELENGTHS), metavar="LIST",
        help="Comma-separated wavelengths.",
    )
    p.add_argument(
        "--workers", type=int, default=DEFAULT_WORKERS, metavar="N",
        help="Parallel download threads per date.",
    )
    return p.parse_args()

# ── Main ───────────────────────────────────────────────────────────────────────

def main() -> None:
    args = parse_args()

    wavelengths = [w.strip() for w in args.wavelengths.split(",") if w.strip()]
    unknown = [w for w in wavelengths if w not in WAVELENGTHS]
    if unknown:
        print(f"error: unknown wavelength(s): {', '.join(unknown)}", file=sys.stderr)
        print(f"       valid choices: {', '.join(WAVELENGTHS)}", file=sys.stderr)
        sys.exit(1)

    dates      = sundays_in_year(args.year)
    output_dir = args.output_dir
    is_tty     = sys.stdout.isatty()

    print(f"Year {args.year}: {len(dates)} Sundays")
    print(f"Wavelengths: {', '.join(wavelengths)}")
    print(f"Output dir:  {output_dir.resolve()}")
    print(f"Workers:     {args.workers}")
    print()

    # Create all wavelength subdirectories up front so downloads never race on mkdir.
    for wl in wavelengths:
        (output_dir / wl).mkdir(parents=True, exist_ok=True)

    grand_new          = 0
    grand_already      = 0
    grand_failed       = 0
    grand_listing_fail = 0

    for wl in wavelengths:
        wl_new = wl_already = wl_failed = wl_listing_fail = 0
        print(f"── {wl} {'─' * (44 - len(wl))}")

        for day in dates:
            new, already_had, failed, listing_failed = download_day(
                output_dir, wl, day, args.workers, is_tty,
            )

            if is_tty:
                print(" " * 60, end="\r")  # clear the in-place progress line

            if listing_failed:
                print(f"  [{wl}] {day}  LISTING FAILED")
            elif new == 0 and failed == 0 and already_had == 0:
                # Browse page loaded but returned zero matching files.
                print(f"  [{wl}] {day}  no frames on server (empty listing)")
            elif new == 0 and failed == 0:
                # Every file already present — nothing to do.
                print(f"  [{wl}] {day}  already complete ({already_had} frames)")
            else:
                parts = [f"{new} new"]
                if already_had:
                    parts.append(f"{already_had} already had")
                if failed:
                    parts.append(f"{failed} FAILED")
                server_total = new + already_had + failed
                print(f"  [{wl}] {day}  {', '.join(parts)}  (server: {server_total} frames)")

            wl_new          += new
            wl_already      += already_had
            wl_failed       += failed
            wl_listing_fail += int(listing_failed)

        # Per-wavelength summary line.
        summary_parts = [f"{wl_new} new", f"{wl_already} already had"]
        if wl_failed:
            summary_parts.append(f"{wl_failed} FAILED")
        if wl_listing_fail:
            summary_parts.append(f"{wl_listing_fail} listing failures")
        print(f"  {wl} total: {', '.join(summary_parts)}")
        print()

        grand_new          += wl_new
        grand_already      += wl_already
        grand_failed       += wl_failed
        grand_listing_fail += wl_listing_fail

    # Grand total across all wavelengths.
    print("══ Grand total " + "═" * 32)
    print(f"  New frames:       {grand_new}")
    print(f"  Already present:  {grand_already}")
    print(f"  Total on disk:    {grand_new + grand_already}")
    if grand_failed:
        print(f"  Failed:           {grand_failed}")
    if grand_listing_fail:
        print(f"  Listing failures: {grand_listing_fail}")

    if grand_failed or grand_listing_fail:
        sys.exit(1)


if __name__ == "__main__":
    main()
