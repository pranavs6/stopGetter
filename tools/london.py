from __future__ import annotations

import argparse
import json
import logging
import sys
from dataclasses import fields
from pathlib import Path

import yaml

from stopgetter.errors import StopGetterError
from stopgetter.osrm import OsrmClient
from tools.sample import SampleConfig, build_sample, write_sample
from tools.tfl import TflSettings, fetch_london

log = logging.getLogger("tools.london")


def load(path: Path) -> tuple[dict, TflSettings, SampleConfig]:
    with path.open() as fh:
        raw = yaml.safe_load(fh)
    root = path.resolve().parent.parent
    tfl = TflSettings(
        cache_dir=root / raw["cache_dir"],
        candidate_lines=[str(x) for x in raw["candidate_lines"]],
        n_lines=int(raw["n_lines"]),
        api_base=raw["api_base"],
        request_interval_s=float(raw["request_interval_s"]),
        max_off_network_m=float(raw["max_off_network_m"]),
    )
    sample = SampleConfig()
    for f in fields(SampleConfig):
        if f.name in raw.get("sample", {}):
            value = raw["sample"][f.name]
            setattr(sample, f.name, tuple(float(v) for v in value) if isinstance(value, list) else type(getattr(sample, f.name))(value))
    raw["root"] = root
    return raw, tfl, sample


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tools.london", description="Build ingest/london from TfL open data plus degraded inputs and synthetic GPS.")
    parser.add_argument("--config", type=Path, default=Path(__file__).with_name("london.yaml"))
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("fetch", help="download TfL route sequences into the cache and pick unbranched lines inside the OSRM extract")
    sub.add_parser("build", help="write ingest/london/*.csv from the cached lines")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s", datefmt="%H:%M:%S")
    raw, tfl, sample = load(args.config)
    selected_path = tfl.cache_dir / "selected_lines.json"
    try:
        if args.command == "fetch":
            client = OsrmClient(url=raw["osrm"])
            client.ping()
            routes = fetch_london(tfl, client=client)
            lines = sorted({r.line_id for r in routes}, key=tfl.candidate_lines.index)
            selected_path.parent.mkdir(parents=True, exist_ok=True)
            selected_path.write_text(json.dumps(lines) + "\n")
            log.info("selected %d lines: %s", len(lines), ", ".join(lines))
            return 0
        if not selected_path.exists():
            log.error("run 'python -m tools.london fetch' first")
            return 1
        lines = json.loads(selected_path.read_text())
        routes = fetch_london(tfl, offline=True, lines=lines)
        stats = write_sample(build_sample(routes, sample), raw["root"] / raw["output"], tfl.cache_dir.parent / "london_trip_kinds.csv")
        log.info("wrote %s: %s", raw["output"], json.dumps(stats))
        return 0
    except StopGetterError as exc:
        log.error("%s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
