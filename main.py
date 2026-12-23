#!/usr/bin/env python3
"""Deterministic exporter for the predicted-stocks-week-01 entry.

Run by the make.fun sandbox as ``python3 -P -s /bot/main.py`` with no
network. Its only job is to copy ``PREDICTED.json`` (which sits next to
this file in the repository, i.e. ``/bot/PREDICTED.json`` in the sandbox)
to the output directory, byte for byte.

Output directory resolution, in order:
  1. ``$MAKEFUN_OUTPUT_DIR`` when set and non-empty.
  2. ``/output`` otherwise.

Standard library only. No randomness, no timestamps in the payload: the
copied file is byte-identical to the source.
"""

import os
import sys
from pathlib import Path

SOURCE_NAME = "PREDICTED.json"


def find_source() -> Path:
    """Locate PREDICTED.json next to this file, falling back to /bot."""
    here = Path(__file__).resolve().parent / SOURCE_NAME
    if here.is_file():
        return here
    fallback = Path("/bot") / SOURCE_NAME
    if fallback.is_file():
        return fallback
    # Return the primary candidate so the error message names it.
    return here


def output_dir() -> Path:
    env = os.environ.get("MAKEFUN_OUTPUT_DIR", "").strip()
    if env:
        return Path(env)
    return Path("/output")


def main() -> int:
    source = find_source()
    if not source.is_file():
        print(f"error: {SOURCE_NAME} not found next to main.py or in /bot",
              file=sys.stderr)
        return 1

    dest_dir = output_dir()
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / SOURCE_NAME

    # Copy raw bytes only: no newline translation, no re-serialisation.
    data = source.read_bytes()
    if dest.resolve() != source.resolve():
        dest.write_bytes(data)

    # Verify the copy is byte-identical before claiming success.
    if dest.read_bytes() != data:
        print("error: copied file differs from source", file=sys.stderr)
        return 1

    print(f"copied {SOURCE_NAME} ({len(data)} bytes) to {dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
