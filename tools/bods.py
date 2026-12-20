from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import re
import signal
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import requests


log = logging.getLogger("tools.bods")

ROOT = Path(__file__).resolve().parent.parent
ENDPOINT = "https://data.bus-data.dft.gov.uk/api/v1/datafeed/"
CACHE = ROOT / "tools" / ".cache" / "bods"
TFL_CACHE = ROOT / "tools" / ".cache" / "tfl"
NS = "{http://www.siri.org.uk/siri}"
FIELDS = [
    "vehicle_ref",
    "line_ref",
    "line_name",
    "direction_ref",
    "journey_ref",
    "origin_ref",
    "destination_ref",
    "origin_departure",
    "recorded_at",
    "lat",
    "lon",
    "bearing",
]


@dataclass
class Position:
    vehicle_ref: str
    line_ref: str
    line_name: str
    direction_ref: str
    journey_ref: str
    origin_ref: str
    destination_ref: str
    origin_departure: str
    recorded_at: str
    lat: float
    lon: float
    bearing: str

    def row(self) -> list:
        return [getattr(self, f) for f in FIELDS]


def read_key(env_path: Path = ROOT / ".env") -> str | None:
    key = os.environ.get("BODS_API_KEY")
    if key:
        return key.strip()
    if not env_path.exists():
        return None
    for line in env_path.read_text().splitlines():
        line = line.strip()
        if line.startswith("export "):
            line = line[len("export ") :]
        if line.startswith("BODS_API_KEY="):
            value = line.split("=", 1)[1].strip().strip('"').strip("'")
            return value or None
    return None


def _text(node: ET.Element | None, path: str) -> str:
    if node is None:
        return ""
    found = node.find(path)
    return (found.text or "").strip() if found is not None and found.text else ""


def parse_siri(payload: bytes) -> tuple[list[Position], float | None]:
    root = ET.fromstring(payload)
    cycle = None
    spc = root.find(f".//{NS}ShortestPossibleCycle")
    if spc is not None and spc.text:
        m = re.fullmatch(r"PT(\d+(?:\.\d+)?)S", spc.text.strip())
        if m:
            cycle = float(m.group(1))
    out = []
    for va in root.iter(f"{NS}VehicleActivity"):
        mvj = va.find(f"{NS}MonitoredVehicleJourney")
        loc = mvj.find(f"{NS}VehicleLocation") if mvj is not None else None
        try:
            lat = float(_text(loc, f"{NS}Latitude"))
            lon = float(_text(loc, f"{NS}Longitude"))
        except ValueError:
            continue
        recorded = _text(va, f"{NS}RecordedAtTime")
        vehicle = _text(mvj, f"{NS}VehicleRef")
        if not recorded or not vehicle:
            continue
        out.append(
            Position(
                vehicle_ref=vehicle,
                line_ref=_text(mvj, f"{NS}LineRef"),
                line_name=_text(mvj, f"{NS}PublishedLineName"),
                direction_ref=_text(mvj, f"{NS}DirectionRef"),
                journey_ref=_text(mvj, f"{NS}VehicleJourneyRef"),
                origin_ref=_text(mvj, f"{NS}OriginRef"),
                destination_ref=_text(mvj, f"{NS}DestinationRef"),
                origin_departure=_text(mvj, f"{NS}OriginAimedDepartureTime"),
                recorded_at=recorded,
                lat=lat,
                lon=lon,
                bearing=_text(mvj, f"{NS}Bearing"),
            )
        )
    return out, cycle


def selected_lines(path: Path = TFL_CACHE / "selected_lines.json") -> set[str]:
    if not path.exists():
        return set()
    return {str(x).lower() for x in json.loads(path.read_text())}


class Store:
    def __init__(self, folder: Path):
        self.folder = folder
        self.folder.mkdir(parents=True, exist_ok=True)
        self.seen: set[tuple[str, str]] = set()
        for path in sorted(self.folder.glob("positions-*.csv")):
            with path.open(newline="") as fh:
                for row in csv.DictReader(fh):
                    self.seen.add((row["vehicle_ref"], row["recorded_at"]))

    def append(self, positions: list[Position]) -> int:
        fresh = []
        for p in positions:
            key = (p.vehicle_ref, p.recorded_at)
            if key in self.seen:
                continue
            self.seen.add(key)
            fresh.append(p)
        if not fresh:
            return 0
        day = datetime.now(timezone.utc).strftime("%Y%m%d")
        path = self.folder / f"positions-{day}.csv"
        new = not path.exists()
        with path.open("a", newline="") as fh:
            w = csv.writer(fh)
            if new:
                w.writerow(FIELDS)
            for p in fresh:
                w.writerow(p.row())
        return len(fresh)


def _redact(text: str, key: str) -> str:
    text = text.replace(key, "***") if key else text
    return re.sub(r"api_key=[^&\s]+", "api_key=***", text)


def collect(
    key: str,
    store: Store,
    lines: set[str] | None,
    operator: str = "TFLO",
    interval_s: float = 15.0,
    max_backoff_s: float = 300.0,
    duration_s: float | None = None,
    session: requests.Session | None = None,
) -> None:
    session = session or requests.Session()
    session.headers["User-Agent"] = "stopgetter-evaluation/0.2"
    started = time.time()
    backoff = interval_s
    polls = 0
    stop = {"flag": False}

    def _stop(signum, frame):
        stop["flag"] = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    while not stop["flag"]:
        if duration_s is not None and time.time() - started > duration_s:
            break
        t0 = time.time()
        wait = interval_s
        try:
            resp = session.get(ENDPOINT, params={"api_key": key, "operatorRef": operator}, timeout=60)
            if resp.status_code == 200:
                positions, cycle = parse_siri(resp.content)
                kept = [p for p in positions if lines is None or p.line_name.lower() in lines]
                added = store.append(kept)
                polls += 1
                backoff = interval_s
                wait = max(interval_s, cycle or 0.0)
                log.info("poll %d: %d vehicles, %d on selected lines, %d new positions", polls, len(positions), len(kept), added)
            else:
                retry_after = resp.headers.get("Retry-After")
                backoff = min(max_backoff_s, backoff * 2)
                wait = float(retry_after) if retry_after and retry_after.isdigit() else backoff
                log.warning("HTTP %d from the feed; waiting %.0f s", resp.status_code, wait)
        except (requests.RequestException, ET.ParseError) as exc:
            backoff = min(max_backoff_s, backoff * 2)
            wait = backoff
            log.warning("request failed (%s): %s; waiting %.0f s", type(exc).__name__, _redact(str(exc), key)[:200], wait)
        remaining = wait - (time.time() - t0)
        while remaining > 0 and not stop["flag"]:
            time.sleep(min(remaining, 1.0))
            remaining = wait - (time.time() - t0)
    log.info("collector stopped after %d successful polls", polls)


def load_positions(folder: Path = CACHE) -> pd.DataFrame:
    frames = [pd.read_csv(p, dtype=str) for p in sorted(folder.glob("positions-*.csv"))]
    if not frames:
        return pd.DataFrame(columns=FIELDS)
    df = pd.concat(frames, ignore_index=True).drop_duplicates(["vehicle_ref", "recorded_at"])
    df["lat"] = pd.to_numeric(df["lat"], errors="coerce")
    df["lon"] = pd.to_numeric(df["lon"], errors="coerce")
    df["timestamp"] = pd.to_datetime(df["recorded_at"], errors="coerce", utc=True).map(lambda t: t.timestamp() if pd.notna(t) else np.nan)
    df = df.dropna(subset=["lat", "lon", "timestamp"])
    return df.fillna("")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tools.bods", description="Collect real bus positions from the Bus Open Data Service and turn them into gps.csv.")
    sub = parser.add_subparsers(dest="command", required=True)
    c = sub.add_parser("collect", help="poll the SIRI-VM feed and append positions to tools/.cache/bods")
    c.add_argument("--operator", default="TFLO")
    c.add_argument("--interval", type=float, default=15.0)
    c.add_argument("--hours", type=float, default=None, help="stop after this many hours")
    c.add_argument("--all-lines", action="store_true", help="keep every line, not only tools/.cache/tfl/selected_lines.json")
    b = sub.add_parser("build", help="segment collected positions into trips and write gps.csv")
    b.add_argument("--out", type=Path, default=ROOT / "ingest" / "london" / "gps.csv")
    b.add_argument("--max-trips", type=int, default=40, help="most complete trips kept per route direction")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    if args.command == "collect":
        key = read_key()
        if not key:
            log.error("BODS_API_KEY is not set (environment or .env in the repository root)")
            return 1
        lines = None if args.all_lines else selected_lines()
        if lines is not None and not lines:
            log.error("no selected lines; run python -m tools.london fetch first or pass --all-lines")
            return 1
        collect(key, Store(CACHE), lines, args.operator, args.interval, duration_s=args.hours * 3600 if args.hours else None)
        return 0
    from tools.bods_archive import main as archive_main

    return archive_main(["build", "--with-live", "--out", str(args.out), "--max-trips", str(args.max_trips)])


if __name__ == "__main__":
    sys.exit(main())
