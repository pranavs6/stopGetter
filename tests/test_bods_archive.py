from __future__ import annotations

import json
import zipfile

import numpy as np
import pandas as pd
from google.transit import gtfs_realtime_pb2

from tools.bods_archive import AssignConfig, Run, assign_trips, find_runs, load_references, parse_snapshot, resolve_runs, runs_through, stop_coverage, to_gps

LAT = 51.5
M_PER_DEG_LON = 69_400.0


def lon_at(m: float) -> float:
    return -0.1 + m / M_PER_DEG_LON


def reference_file(tmp_path, routes):
    features = []
    for (route_id, direction), (m0, m1) in routes.items():
        xs = np.linspace(m0, m1, 30)
        features.append({"type": "Feature", "geometry": {"type": "LineString", "coordinates": [[lon_at(x), LAT] for x in xs]}, "properties": {"feature_type": "shape", "route_id": route_id, "direction": direction}})
        for x in np.linspace(m0, m1, 11):
            features.append({"type": "Feature", "geometry": {"type": "Point", "coordinates": [lon_at(x), LAT]}, "properties": {"feature_type": "stop", "route_id": route_id, "direction": direction}})
    path = tmp_path / "reference.geojson"
    path.write_text(json.dumps({"type": "FeatureCollection", "features": features}))
    return load_references(path)


def trace(vehicle, m_from, m_to, t0=1_800_000_000, step_m=250.0, step_s=40, lat=LAT):
    n = int(abs(m_to - m_from) // step_m) + 1
    ms = np.linspace(m_from, m_to, n)
    return pd.DataFrame({"vehicle": vehicle, "rt_route": "", "timestamp": t0 + np.arange(n) * step_s, "lat": lat, "lon": [lon_at(m) for m in ms]})


def runs_for(ref, df, cfg=None):
    cfg = cfg or AssignConfig()
    xy = ref.shape.projection.forward(df["lat"].to_numpy(), df["lon"].to_numpy())
    return find_runs("v", df["timestamp"].to_numpy(dtype=float), xy, ref, cfg)


def test_stop_coverage_counts_stops_inside_spans():
    stops = np.array([0.0, 100.0, 200.0, 300.0])
    assert stop_coverage(stops, [(90.0, 210.0)], 5.0) == 0.5
    assert stop_coverage(stops, [], 5.0) == 0.0


def test_find_runs_follows_direction_of_travel(tmp_path):
    refs = {r.key: r for r in reference_file(tmp_path, {("19", 0): (0, 8000), ("19", 1): (8000, 0)})}
    forward = trace("v", 0, 8000)
    runs = runs_for(refs[("19", 0)], forward)
    assert len(runs) == 1 and runs[0].coverage > 0.95
    assert runs_for(refs[("19", 1)], forward) == []


def test_find_runs_splits_at_terminus_reversal(tmp_path):
    refs = {r.key: r for r in reference_file(tmp_path, {("19", 0): (0, 8000), ("19", 1): (8000, 0)})}
    out = trace("v", 0, 8000)
    back = trace("v", 8000, 0, t0=int(out["timestamp"].max()) + 300)
    both = pd.concat([out, back], ignore_index=True)
    assert len(runs_for(refs[("19", 0)], both)) == 1
    assert len(runs_for(refs[("19", 1)], both)) == 1


def test_find_runs_rejects_partial_coverage(tmp_path):
    ref = reference_file(tmp_path, {("19", 0): (0, 8000)})[0]
    assert runs_for(ref, trace("v", 0, 3000)) == []


def test_resolve_runs_drops_ties_and_keeps_dominant_run():
    cfg = AssignConfig()
    a = Run("v", ("19", 0), 0, 3600, 0.9, 80)
    b = Run("v", ("73", 0), 100, 3500, 0.8, 70)
    kept, dropped = resolve_runs([a, b], cfg)
    assert kept == [] and dropped == 2
    c = Run("v", ("73", 0), 1000, 2000, 0.7, 30)
    kept, dropped = resolve_runs([a, c], cfg)
    assert kept == [a] and dropped == 1


def test_runs_through_flags_buses_that_carry_on_past_the_end(tmp_path):
    refs = reference_file(tmp_path, {("427", 0): (0, 8000), ("427", 1): (8000, 0)})
    cfg = AssignConfig()
    through = trace("v", 0, 11000)
    xy = refs[0].shape.projection.forward(through["lat"].to_numpy(), through["lon"].to_numpy())
    ts = through["timestamp"].to_numpy(dtype=float)
    from scipy.spatial import cKDTree

    tree = cKDTree(np.vstack([r.tree.data for r in refs]))
    end_t = float(through.loc[through["lon"] <= lon_at(8000), "timestamp"].max())
    assert runs_through(Run("v", ("427", 0), float(ts[0]), end_t, 1.0, 30), ts, xy, tree, cfg)
    assert not runs_through(Run("v", ("427", 0), float(ts[0]), float(ts[-1]), 1.0, 30), ts, xy, tree, cfg)


def test_assign_trips_and_gps_rows(tmp_path):
    refs = reference_file(tmp_path, {("19", 0): (0, 8000), ("19", 1): (8000, 0)})
    out = trace("bus1", 0, 8000)
    back = trace("bus1", 8000, 0, t0=int(out["timestamp"].max()) + 300)
    other = trace("bus2", 0, 8000, lat=LAT + 0.01)
    positions = pd.concat([out, back, other], ignore_index=True)
    trips, stats = assign_trips(positions, refs, AssignConfig())
    assert sorted(r.key for r, _ in trips) == [("19", 0), ("19", 1)]
    gps, summary = to_gps(trips, max_trips=5)
    assert list(gps.columns) == ["route_id", "direction", "trip_id", "timestamp", "lat", "lon"]
    assert gps["trip_id"].nunique() == 2 and summary["19/0"]["trips_written"] == 1


def test_parse_snapshot_filters_area_age_and_shared_ids(tmp_path):
    feed = gtfs_realtime_pb2.FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    feed.header.timestamp = 1_800_000_000
    rows = [("A", 51.5, -0.1, 1_800_000_000, "R1"), ("B", 53.4, -2.2, 1_800_000_000, ""), ("C", 51.5, -0.1, 1_799_000_000, ""), ("D", 51.5, -0.1, 1_800_000_000, ""), ("D", 51.6, 0.0, 1_800_000_000, "")]
    for k, (vid, lat, lon, ts, route) in enumerate(rows):
        e = feed.entity.add()
        e.id = str(k)
        e.vehicle.vehicle.id = vid
        e.vehicle.position.latitude = lat
        e.vehicle.position.longitude = lon
        e.vehicle.timestamp = ts
        e.vehicle.trip.route_id = route
    path = tmp_path / "gtfsrt-1.zip"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("gtfsrt.bin", feed.SerializeToString())
    res = parse_snapshot(str(path))
    assert sorted(res["vehicle"]) == ["A", "D", "D"]
    assert res["duplicates"] == ["D"]
    assert res["rt_route"][res["vehicle"].index("A")] == "R1"
