#!/bin/bash
# run.sh — set up venv (once) and launch SDO Solar Frame

set -e
cd "$(dirname "$0")"

if [ ! -d ".venv" ]; then
    echo "Creating virtual environment…"
    python3 -m venv .venv
fi

source .venv/bin/activate

# Install / upgrade deps quietly
pip install -q --upgrade pip
pip install -q -r requirements.txt

echo "Launching SDO Solar Frame…"
python sdo_frame.py
