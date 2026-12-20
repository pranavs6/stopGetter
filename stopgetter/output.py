from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import Any

import numpy as np

STATUSES = ("matched", "stage", "fuzzy", "dwell", "interpolated", "unresolved")

BASE_CONFIDENCE = {
    "matched": 0.9,
    "stage": 0.8,
    "fuzzy": 0.3,
    "dwell": 0.6,
    "interpolated": 0.3,
    "unresolved": 0.0,
}


def confidence(status: str, match_score: float | None, offset_m: float | None, max_offset_m: float) -> float:
    base = BASE_CONFIDENCE.get(status, 0.0)
    if status == "fuzzy" and match_score is not None and math.isfinite(match_score):
        base = 0.3 + 0.5 * match_score
    if offset_m is not None and math.isfinite(offset_m) and status != "unresolved":
        if offset_m > 15.0:
            span = max(max_offset_m - 15.0, 1.0)
            base *= max(0.6, 1.0 - 0.4 * (offset_m - 15.0) / span)
    return round(base, 3)


def clean(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean(v) for v in value]
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating, float)):
        v = float(value)
        return v if math.isfinite(v) else None
    if isinstance(value, np.bool_):
        return bool(value)
    if isinstance(value, Path):
        return str(value)
    return value


def write_json_atomic(data: Any, path: Path, indent: int | None = 2) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with tmp.open("w") as fh:
        json.dump(clean(data), fh, indent=indent, allow_nan=False)
        fh.write("\n")
    os.replace(tmp, path)


def write_bytes_atomic(data: bytes, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def stop_feature(props: dict, lat: float | None, lon: float | None) -> dict:
    geometry = None
    if lat is not None and lon is not None and math.isfinite(lat) and math.isfinite(lon):
        geometry = {"type": "Point", "coordinates": [round(lon, 6), round(lat, 6)]}
    return {"type": "Feature", "geometry": geometry, "properties": {"feature_type": "stop", **props}}


def line_feature(props: dict, latlon: np.ndarray) -> dict:
    coords = [[round(float(lon), 6), round(float(lat), 6)] for lat, lon in latlon]
    return {"type": "Feature", "geometry": {"type": "LineString", "coordinates": coords}, "properties": {"feature_type": "shape", **props}}


def point_feature(feature_type: str, props: dict, lat: float, lon: float) -> dict:
    return {
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": [round(lon, 6), round(lat, 6)]},
        "properties": {"feature_type": feature_type, **props},
    }


def read_geojson(path: Path) -> dict:
    with path.open() as fh:
        return json.load(fh)
