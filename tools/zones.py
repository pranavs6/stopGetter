from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path

import requests

log = logging.getLogger("tools.zones")

ROOT = Path(__file__).resolve().parent.parent
CACHE = ROOT / "tools" / ".cache" / "ons"
SERVICE = (
    "https://services1.arcgis.com/ESMARspQHYMw9BZ9/arcgis/rest/services/"
    "Local_Authority_Districts_December_2024_Boundaries_UK_BGC/FeatureServer/0/query"
)
LONDON_WHERE = "LAD24CD >= 'E09000001' AND LAD24CD <= 'E09000033'"


def fetch_boroughs(cache: Path = CACHE / "london_boroughs.geojson", refresh: bool = False) -> dict:
    if cache.exists() and not refresh:
        return json.loads(cache.read_text())
    params = {"where": LONDON_WHERE, "outFields": "LAD24CD,LAD24NM", "outSR": "4326", "f": "geojson", "geometryPrecision": "5"}
    resp = requests.get(SERVICE, params=params, timeout=120, headers={"User-Agent": "stopgetter-evaluation/0.2"})
    resp.raise_for_status()
    data = resp.json()
    if not data.get("features"):
        raise RuntimeError("the boundary service returned no features")
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(data))
    return data


def _round(coords):
    if isinstance(coords[0], (int, float)):
        return [round(coords[0], 5), round(coords[1], 5)]
    return [_round(c) for c in coords]


def to_zones(data: dict) -> dict:
    features = []
    for f in sorted(data["features"], key=lambda f: f["properties"]["LAD24NM"]):
        features.append(
            {
                "type": "Feature",
                "properties": {"zone_id": f["properties"]["LAD24CD"], "name": f["properties"]["LAD24NM"]},
                "geometry": {"type": f["geometry"]["type"], "coordinates": _round(f["geometry"]["coordinates"])},
            }
        )
    return {
        "type": "FeatureCollection",
        "properties": {
            "source": "Office for National Statistics, Local Authority Districts (December 2024) Boundaries UK BGC",
            "licence": "Contains OS data © Crown copyright and database right 2024. Open Government Licence v3.0.",
        },
        "features": features,
    }


def write(data: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".geojson.tmp")
    tmp.write_text(json.dumps(data, separators=(",", ":")))
    os.replace(tmp, path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tools.zones", description="Write London borough boundaries as ingest/<city>/zones.geojson.")
    parser.add_argument("--out", type=Path, nargs="+", default=[ROOT / "ingest" / "london" / "zones.geojson", ROOT / "ingest" / "london_synthetic" / "zones.geojson"])
    parser.add_argument("--refresh", action="store_true", help="download again instead of using the cache")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s", datefmt="%H:%M:%S")
    zones = to_zones(fetch_boroughs(refresh=args.refresh))
    for path in args.out:
        write(zones, path)
        log.info("wrote %d zones to %s", len(zones["features"]), path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
