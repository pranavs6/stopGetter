from __future__ import annotations

import numpy as np
import pandas as pd

from conftest import START_LON, STOP_SPACING_LON, FakeOsrm, gps_trip
from stopgetter.config import GpsConfig
from stopgetter.gps import (
    build_route_shape,
    clean_trace,
    consensus_dwells,
    detect_dwells,
    infer_trip_direction,
    normalise_scale,
    stitch_shapes,
)
from stopgetter.spatial import Polyline, haversine_m


def trace_with_dwells(seed=1):
    return pd.DataFrame(gps_trip("t", 0, np.random.default_rng(seed)))


def test_normalise_scale():
    lat, lon = normalise_scale(np.array([51500000.0, 51.5]), np.array([-100000.0, -0.1]))
    assert np.allclose(lat, [51.5, 51.5]) and np.allclose(lon, [-0.1, -0.1])


def test_clean_trace_removes_spikes_and_duplicate_timestamps():
    df = trace_with_dwells()
    spike = df.iloc[[20]].copy()
    spike["lat"] += 0.05
    spike["timestamp"] += 1
    dup = df.iloc[[30]].copy()
    dirty = pd.concat([df, spike, dup]).sample(frac=1.0, random_state=0)
    cleaned = clean_trace(dirty, GpsConfig())
    assert len(cleaned) == len(df)
    assert cleaned["timestamp"].is_monotonic_increasing
    assert cleaned["lat"].max() < 51.501


def test_dbscan_finds_one_dwell_per_stop():
    dwells = detect_dwells(trace_with_dwells(), GpsConfig())
    assert len(dwells) == 6
    for k, d in enumerate(dwells):
        assert haversine_m(d.lat, d.lon, 51.5, START_LON + k * STOP_SPACING_LON) < 10
        assert d.duration_s >= 20


def test_moving_bus_has_no_dwells():
    rows = [{"timestamp": i * 5, "lat": 51.5, "lon": -0.1 + i * 0.0007} for i in range(60)]
    assert detect_dwells(pd.DataFrame(rows), GpsConfig()) == []


def test_short_stop_is_not_a_dwell():
    rows = [{"timestamp": i * 5, "lat": 51.5, "lon": -0.1 + i * 0.0007} for i in range(10)]
    rows += [{"timestamp": 50 + i * 5, "lat": 51.5, "lon": -0.093} for i in range(3)]
    assert detect_dwells(pd.DataFrame(rows), GpsConfig(dwell_min_duration_s=20)) == []


def test_consensus_needs_several_trips():
    cfg = GpsConfig()
    one = detect_dwells(trace_with_dwells(1), cfg, "t1")
    two = detect_dwells(trace_with_dwells(2), cfg, "t2")
    evidence = consensus_dwells(one + two, n_trips=2, cfg=cfg)
    assert len(evidence) == 6 and all(e.n_trips == 2 for e in evidence)
    lonely = consensus_dwells(one[:1], n_trips=5, cfg=cfg)
    assert lonely == []


def test_build_route_shape_with_fake_osrm():
    traces = pd.concat([pd.DataFrame(gps_trip(f"t{i}", i * 10000, np.random.default_rng(i))) for i in range(3)])
    result = build_route_shape(FakeOsrm(), "A/0", traces, GpsConfig())
    assert result.trips_matched == 3
    assert result.shape is not None and abs(result.shape.length_m - 1388) < 30
    assert len(result.evidence) == 6
    assert sum(s["chosen"] for s in result.trip_scores) == 1


def test_infer_trip_direction():
    stops = {
        0: pd.DataFrame({"stop_sequence": [1, 2, 3, 4], "lat": [51.5] * 4, "lon": [-0.1, -0.096, -0.092, -0.088]}),
        1: pd.DataFrame({"stop_sequence": [1, 2, 3, 4], "lat": [51.5] * 4, "lon": [-0.088, -0.092, -0.096, -0.1]}),
    }
    forward = pd.DataFrame(gps_trip("t", 0, np.random.default_rng(0), n_stops=4))
    assert infer_trip_direction(forward, stops, GpsConfig()) == 0
    backward = forward.assign(timestamp=forward["timestamp"].max() - forward["timestamp"])
    assert infer_trip_direction(backward, stops, GpsConfig()) == 1


def straight(lon_from, lon_to, n=40):
    return Polyline([(51.5, x) for x in np.linspace(lon_from, lon_to, n)])


def test_stitch_extends_tail_and_head():
    base = straight(0.0, 0.02)
    shape, n = stitch_shapes(base, [straight(0.01, 0.035), straight(-0.015, 0.008)], GpsConfig())
    assert n == 2
    assert abs(shape.length_m - straight(-0.015, 0.035).length_m) < 30
    assert shape.latlon[0][1] < -0.014 and shape.latlon[-1][1] > 0.034


def test_stitch_ignores_opposite_direction_and_disjoint_trips():
    base = straight(0.0, 0.02)
    shape, n = stitch_shapes(base, [straight(0.035, 0.01), straight(0.025, 0.04)], GpsConfig())
    assert n == 0
    assert abs(shape.length_m - base.length_m) < 1


def test_stitch_needs_overlap_and_gain():
    base = straight(0.0, 0.02)
    cfg = GpsConfig()
    _, short_overlap = stitch_shapes(base, [straight(0.0185, 0.04)], cfg)
    _, short_gain = stitch_shapes(base, [straight(0.01, 0.0215)], cfg)
    _, disabled = stitch_shapes(base, [straight(0.01, 0.035)], GpsConfig(stitch_min_gain_m=5000))
    assert (short_overlap, short_gain, disabled) == (0, 0, 0)
