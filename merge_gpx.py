#!/usr/bin/env python3
"""Merge multiple Garmin Connect GPX files into a single GPX file.

Each source activity is preserved as its own <trk> element, in chronological
order. Uses regex extraction to avoid Python's ElementTree reserving the
"ns2"/"ns3" prefixes that Garmin uses for its extensions.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

SOURCE_DIR = Path(
    "/root/.claude/uploads/06bb7eba-a2df-4e10-9ba9-722aafe5e2dd"
)

# Chronological order, confirmed by metadata timestamps.
INPUTS = [
    "0f6d2161-activity_22657347741.gpx",  # 2026-04-25 11:04 Kalampaka
    "c05adecc-activity_22657349149.gpx",  # 2026-04-25 16:43 Kalampaka
    "6a9e0e24-activity_22671377861.gpx",  # 2026-04-26 07:48 Kalampaka
    "86043cb0-activity_22682081592.gpx",  # 2026-04-27 07:49 Metsovo
    "0f55f223-activity_22694570714.gpx",  # 2026-04-28 07:41 Tymfi
    "2d71711f-activity_22704407690.gpx",  # 2026-04-29 07:51 Kentriko Zagori
    "812e2356-activity_22718186411.gpx",  # 2026-04-30 07:24 Ioannina
    "54aa98e0-activity_22741462859.gpx",  # 2026-05-02 09:24 Corfu
    "67617f4c-activity_22754325790.gpx",  # 2026-05-03 16:42 Corfu
]

OUTPUT = Path(__file__).parent / "merged.gpx"

TRK_RE = re.compile(r"<trk>.*?</trk>", re.DOTALL)
META_TIME_RE = re.compile(r"<metadata>.*?<time>([^<]+)</time>", re.DOTALL)
TRK_NAME_RE = re.compile(r"<name>([^<]*)</name>")
FIRST_TRKPT_TIME_RE = re.compile(r"<trkpt[^>]*>.*?<time>([^<]+)</time>", re.DOTALL)

HEADER_TEMPLATE = """<?xml version="1.0" encoding="UTF-8"?>
<gpx creator="Garmin Connect" version="1.1"
  xsi:schemaLocation="http://www.topografix.com/GPX/1/1 http://www.topografix.com/GPX/11.xsd"
  xmlns:ns3="http://www.garmin.com/xmlschemas/TrackPointExtension/v1"
  xmlns="http://www.topografix.com/GPX/1/1"
  xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xmlns:ns2="http://www.garmin.com/xmlschemas/GpxExtensions/v3">
  <metadata>
    <link href="connect.garmin.com">
      <text>Garmin Connect</text>
    </link>
    <time>{time}</time>
  </metadata>
"""

FOOTER = "</gpx>\n"


def main() -> int:
    earliest: str | None = None
    tracks: list[str] = []

    for name in INPUTS:
        path = SOURCE_DIR / name
        print(f"Loading {name} ...", file=sys.stderr)
        text = path.read_text(encoding="utf-8")

        m = META_TIME_RE.search(text)
        if m:
            t = m.group(1)
            if earliest is None or t < earliest:
                earliest = t

        found = TRK_RE.findall(text)
        if not found:
            print(f"  WARNING: no <trk> in {name}", file=sys.stderr)
            continue

        # Make each <name> unique by appending the YYYY-MM-DD of the first
        # trackpoint, so viewers that dedupe by track name keep all activities.
        for trk in found:
            tm = FIRST_TRKPT_TIME_RE.search(trk)
            # e.g. "2026-04-25 11:04"
            stamp = (
                f"{tm.group(1)[:10]} {tm.group(1)[11:16]}"
                if tm
                else "unknown"
            )
            new_trk, n = TRK_NAME_RE.subn(
                lambda m: f"<name>{m.group(1)} - {stamp}</name>",
                trk,
                count=1,
            )
            if n == 0:
                new_trk = trk.replace(
                    "<trk>", f"<trk>\n    <name>Activity {stamp}</name>", 1
                )
            tracks.append(new_trk)
        print(f"  +{len(found)} track(s)", file=sys.stderr)

    if earliest is None:
        earliest = "1970-01-01T00:00:00.000Z"

    with OUTPUT.open("w", encoding="utf-8") as fh:
        fh.write(HEADER_TEMPLATE.format(time=earliest))
        for trk in tracks:
            for line in trk.splitlines():
                fh.write("  " + line + "\n")
        fh.write(FOOTER)

    size_mb = OUTPUT.stat().st_size / (1024 * 1024)
    print(
        f"Wrote {OUTPUT} ({len(tracks)} tracks, {size_mb:.2f} MB)",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
