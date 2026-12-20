from __future__ import annotations

import pytest

from conftest import FakeOsrm
from stopgetter.config import EvaluateConfig, InterpolateConfig
from stopgetter.evaluate import along_route_error, shape_score, truth_chainages
from stopgetter.gps import StopEvidence
from stopgetter.interpolate import fill_gaps, find_gaps, place_in_segment
from stopgetter.resolve import StopRecord
from stopgetter.spatial import LocalProjection, Polyline


@pytest.fixture
def line():
    return Polyline([(51.5, -0.1), (51.5, -0.08)])


@pytest.fixture
def proj():
    return LocalProjection(51.5, -0.1)


def at(proj, x, y):
    lat, lon = proj.inverse([x, y])
    return float(lat), float(lon)


def test_projection_chainage_and_side(line, proj):
    p = line.project(*at(proj, 500, 20))
    assert p.chainage_m == pytest.approx(500, abs=1)
    assert p.lateral_m == pytest.approx(20, abs=0.5)
    assert p.side > 0
    assert line.project(*at(proj, 500, -20)).side < 0


def test_along_route_error_ignores_sideways_offset(line, proj):
    along, lateral = along_route_error(line, 500.0, *at(proj, 530, 40), lateral_cap_m=150)
    assert along == pytest.approx(30, abs=1)
    assert lateral == pytest.approx(40, abs=1)
    along, _ = along_route_error(line, 500.0, *at(proj, 500, 120), lateral_cap_m=150)
    assert along == pytest.approx(0, abs=1)


def test_along_route_error_on_a_loop_uses_the_nearby_pass(proj):
    loop = Polyline([at(proj, 0, 0), at(proj, 1000, 0), at(proj, 1000, 60), at(proj, 0, 60)])
    lat, lon = at(proj, 300, 5)
    along, _ = along_route_error(loop, 300.0, lat, lon, lateral_cap_m=150)
    assert along < 5
    along, _ = along_route_error(loop, 1760.0, lat, lon, lateral_cap_m=150)
    assert along < 50


def test_truth_chainages_are_monotone_on_a_loop(proj):
    loop = Polyline([at(proj, 0, 0), at(proj, 1000, 0), at(proj, 1000, 300), at(proj, 0, 300)])
    stops = [at(proj, 100, 3), at(proj, 600, 3), at(proj, 600, 297), at(proj, 100, 297)]
    chains = truth_chainages(loop, [s[0] for s in stops], [s[1] for s in stops])
    assert chains == sorted(chains)
    assert chains[2] == pytest.approx(1700, abs=5)


def test_shape_score(line, proj):
    same = shape_score(line, line, EvaluateConfig())
    assert same.matched and same.coverage == 1.0 and same.precision == 1.0
    half = Polyline([(51.5, -0.1), (51.5, -0.09)])
    s = shape_score(line, half, EvaluateConfig())
    assert s.precision == 1.0 and 0.45 < s.coverage < 0.55 and not s.matched
    assert not shape_score(line, None, EvaluateConfig()).matched


def records(n, resolved):
    out = []
    for k in range(n):
        r = StopRecord("R", 0, k + 1, "", f"s{k}")
        if k in resolved:
            r.lat, r.lon = resolved[k]
            r.status = "matched"
        out.append(r)
    return out


def test_find_gaps():
    gaps = find_gaps(records(6, {1: (51.5, -0.1), 4: (51.5, -0.09)}))
    assert [(g.prev, g.next, g.run) for g in gaps] == [(None, 1, [0]), (1, 4, [2, 3]), (4, None, [5])]


def test_even_interpolation_between_known_stops(line):
    recs = records(5, {0: (51.5, -0.1), 4: (51.5, -0.08)})
    place_in_segment(recs, [1, 2, 3], line, 0.0, line.length_m, [], InterpolateConfig(), "along_gps_shape")
    chains = [line.project(recs[i].lat, recs[i].lon).chainage_m for i in (1, 2, 3)]
    assert chains == pytest.approx([line.length_m * k / 4 for k in (1, 2, 3)], abs=1)
    assert all(recs[i].status == "interpolated" for i in (1, 2, 3))


def test_hint_projection_and_dwell_snap(line, proj):
    recs = records(4, {0: (51.5, -0.1), 3: (51.5, -0.08)})
    recs[1].hint_lat, recs[1].hint_lon = at(proj, 300, 30)
    evidence = [StopEvidence(*at(proj, 1000, 3), 3, 3, 30.0)]
    place_in_segment(recs, [1, 2], line, 0.0, line.length_m, evidence, InterpolateConfig(), "along_gps_shape")
    assert line.project(recs[1].lat, recs[1].lon).chainage_m == pytest.approx(300, abs=1)
    assert recs[1].method == "hint_projection" and recs[1].status == "interpolated"
    assert line.project(recs[2].lat, recs[2].lon).chainage_m == pytest.approx(1000, abs=1)
    assert recs[2].status == "dwell"


def test_out_of_order_hints_fall_back_to_even_spacing(line, proj):
    recs = records(4, {0: (51.5, -0.1), 3: (51.5, -0.08)})
    recs[1].hint_lat, recs[1].hint_lon = at(proj, 1200, 0)
    recs[2].hint_lat, recs[2].hint_lon = at(proj, 300, 0)
    place_in_segment(recs, [1, 2], line, 0.0, line.length_m, [], InterpolateConfig(use_dwells=False), "along_gps_shape")
    c1 = line.project(recs[1].lat, recs[1].lon).chainage_m
    c2 = line.project(recs[2].lat, recs[2].lon).chainage_m
    assert c1 < c2


def test_fill_gaps_without_gps_uses_road_route():
    recs = records(4, {0: (51.5, -0.1), 3: (51.5, -0.09)})
    client = FakeOsrm()
    fill_gaps(recs, client, InterpolateConfig())
    assert all(r.resolved for r in recs)
    assert recs[1].lon < recs[2].lon
    assert client.calls.get("route") == 1
