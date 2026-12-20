from __future__ import annotations

import json

import numpy as np
import pandas as pd

from stopgetter.names import NameNormaliser
from stopgetter.stations import assign_stations, cluster_points

LAT, LON = 51.5, -0.1
DLAT = 1 / 111_195.0
DLON = DLAT / np.cos(np.radians(LAT))


def frame(rows):
    base = {"route_id": "R", "direction": 0, "matched_name": "", "ref_id": ""}
    out = []
    for k, r in enumerate(rows):
        out.append({**base, "stop_sequence": k + 1, **r})
    return pd.DataFrame(out)


def assign(df, stops=None, refs=None, cluster_m=250.0):
    return assign_stations(df, stops, refs, NameNormaliser(), cluster_m)


def test_same_name_stops_close_together_form_one_station():
    df = frame([
        {"stop_name": "Thames Barrier", "lat": LAT, "lon": LON},
        {"stop_name": "THAMES BARRIER", "lat": LAT + 60 * DLAT, "lon": LON + 40 * DLON, "route_id": "S"},
        {"stop_name": "Thames Barrier", "lat": LAT + 3000 * DLAT, "lon": LON},
        {"stop_name": "Market Square", "lat": LAT + 20 * DLAT, "lon": LON},
    ])
    out = assign(df)
    assert (out["station_source"] == "derived").all()
    assert out.loc[0, "parent_station"] == out.loc[1, "parent_station"]
    assert out.loc[0, "parent_station"] != out.loc[2, "parent_station"]
    assert out.loc[3, "parent_station"] not in set(out.loc[:2, "parent_station"])
    assert out.loc[0, "parent_station"].startswith("auto-")
    assert out.loc[0, "station_name"] in ("Thames Barrier", "THAMES BARRIER")


def test_given_parent_station_wins_and_refs_fill_in():
    df = frame([
        {"stop_name": "Alpha", "lat": LAT, "lon": LON, "ref_id": "r1"},
        {"stop_name": "Bravo", "lat": LAT, "lon": LON + 0.01, "ref_id": "r2"},
        {"stop_name": "Charlie", "lat": LAT, "lon": LON + 0.02, "ref_id": "r3"},
    ])
    stops = pd.DataFrame({"route_id": ["R", "R", "R"], "direction": [0, 0, 0], "stop_sequence": [1, 2, 3], "parent_station": ["HUB1", "", ""]})
    refs = pd.DataFrame({"ref_id": ["r1", "r2"], "parent_station": ["FROMREF", "AREA2"]})
    out = assign(df, stops, refs)
    assert list(out["parent_station"][:2]) == ["HUB1", "AREA2"]
    assert list(out["station_source"][:2]) == ["given", "given"]
    assert out.loc[2, "station_source"] == "derived"


def test_unlabelled_stop_joins_a_given_station_with_the_same_name_nearby():
    df = frame([
        {"stop_name": "Delta Lane", "lat": LAT, "lon": LON},
        {"stop_name": "Delta Lane", "lat": LAT + 30 * DLAT, "lon": LON},
    ])
    stops = pd.DataFrame({"route_id": ["R", "R"], "direction": [0, 0], "stop_sequence": [1, 2], "parent_station": ["G1", ""]})
    out = assign(df, stops)
    assert list(out["parent_station"]) == ["G1", "G1"]
    assert list(out["station_source"]) == ["given", "derived"]


def test_unplaced_stop_without_a_given_station_has_none():
    df = frame([{"stop_name": "Echo", "lat": np.nan, "lon": np.nan}])
    out = assign(df)
    assert out.loc[0, "parent_station"] == "" and out.loc[0, "station_source"] == ""


def test_complete_linkage_limits_station_size():
    lats = LAT + np.array([0, 200, 400, 600]) * DLAT
    labels = cluster_points(lats, np.full(4, LON), 250.0)
    assert len(set(labels)) >= 2


def test_pipeline_writes_station_properties(ran):
    cfg, _ = ran
    data = json.loads(cfg.city("a").geojson_path.read_text())
    stops = [f["properties"] for f in data["features"] if f["properties"]["feature_type"] == "stop"]
    assert all(s["parent_station"] for s in stops if s["status"] != "unresolved")
    assert {s["station_source"] for s in stops} <= {"derived", None}
    assert len({s["parent_station"] for s in stops}) == len(stops)
