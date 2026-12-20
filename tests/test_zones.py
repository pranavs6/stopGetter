from __future__ import annotations

import json

import numpy as np

from stopgetter.web.data import load_zones, points_in_rings
from tools.zones import to_zones

SQUARE = {"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]], [[0.4, 0.4], [0.6, 0.4], [0.6, 0.6], [0.4, 0.6], [0.4, 0.4]]]}


def test_points_in_rings_respects_holes(tmp_path):
    path = tmp_path / "zones.geojson"
    path.write_text(json.dumps({"type": "FeatureCollection", "features": [{"type": "Feature", "properties": {"zone_id": "Z1", "name": "Square"}, "geometry": SQUARE}]}))
    zones = load_zones(path)
    assert [z["zone_id"] for z in zones] == ["Z1"] and zones[0]["bbox"] == [0.0, 0.0, 1.0, 1.0]
    lons = np.array([0.2, 0.5, 1.5, 0.9])
    lats = np.array([0.2, 0.5, 0.5, 0.9])
    assert list(points_in_rings(lons, lats, zones[0]["rings"])) == [True, False, False, True]


def test_missing_zones_file_means_no_zones(tmp_path):
    assert load_zones(tmp_path / "zones.geojson") == []


def test_to_zones_keeps_codes_names_and_licence():
    raw = {"features": [
        {"properties": {"LAD24CD": "E09000033", "LAD24NM": "Westminster"}, "geometry": {"type": "Polygon", "coordinates": [[[-0.1234567, 51.5], [-0.12, 51.5], [-0.12, 51.51], [-0.1234567, 51.5]]]}},
        {"properties": {"LAD24CD": "E09000001", "LAD24NM": "City of London"}, "geometry": SQUARE},
    ]}
    out = to_zones(raw)
    assert [f["properties"]["name"] for f in out["features"]] == ["City of London", "Westminster"]
    assert out["features"][1]["properties"]["zone_id"] == "E09000033"
    assert "Open Government Licence" in out["properties"]["licence"]
