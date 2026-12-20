from __future__ import annotations

import numpy as np
import pytest

from stopgetter.config import ResolveConfig, SearchConfig, Settings, check_settings
from stopgetter.errors import ConfigError
from stopgetter.interpolate import match_dwells
from stopgetter.osrm import OsrmClient
from stopgetter.resolve import Candidate, StopRecord
from stopgetter.search import shape_search
from stopgetter.spatial import Polyline, haversine_m

LAT = 51.5
LON0 = -0.1
M_PER_DEG_LAT = 111_195.0
M_PER_DEG_LON = M_PER_DEG_LAT * np.cos(np.radians(LAT))


def east(m: float) -> float:
    return LON0 + m / M_PER_DEG_LON


def north(m: float) -> float:
    return LAT + m / M_PER_DEG_LAT


class StraightOsrm:
    def table(self, sources, destinations):
        s = np.asarray(sources, dtype=float).reshape(-1, 2)
        d = np.asarray(destinations, dtype=float).reshape(-1, 2)
        return 1.1 * haversine_m(s[:, None, 0], s[:, None, 1], d[None, :, 0], d[None, :, 1])


def cand(lat, lon, name="Stop", ref="r"):
    return Candidate(lat, lon, name, "ref", ref, "matched", "exact_name", 1.0)


def record(seq, candidates):
    r = StopRecord("R", 0, seq, f"s{seq}", f"Stop {seq}")
    r.candidates = list(candidates)
    r.n_candidates = len(candidates)
    return r


@pytest.fixture
def line():
    return Polyline([(LAT, east(x)) for x in np.linspace(0, 2000, 41)])


def run(records, shape, cfg=None):
    return shape_search(records, shape, [], StraightOsrm(), cfg or SearchConfig(), ResolveConfig())


def test_search_picks_the_sibling_on_the_shape(line):
    records = [
        record(1, [cand(north(8), east(200))]),
        record(2, [cand(north(45), east(620), ref="far"), cand(north(8), east(500), ref="near")]),
        record(3, [cand(north(8), east(800))]),
    ]
    assert run(records, line) == 0
    assert records[1].chosen.ref_id == "near"


def test_candidate_far_from_the_shape_is_skipped(line):
    records = [
        record(1, [cand(north(8), east(200))]),
        record(2, [cand(north(900), east(500))]),
        record(3, [cand(north(8), east(800))]),
    ]
    assert run(records, line) == 1
    assert records[1].chosen is None
    assert any("skipped by the search" in n for n in records[1].notes)
    assert records[0].chosen is not None and records[2].chosen is not None


def test_backwards_candidate_loses_to_one_in_order(line):
    records = [
        record(1, [cand(north(8), east(300))]),
        record(2, [cand(north(8), east(600))]),
        record(3, [cand(north(3), east(250), ref="behind"), cand(north(30), east(900), ref="ahead")]),
        record(4, [cand(north(8), east(1200))]),
    ]
    run(records, line)
    assert records[2].chosen.ref_id == "ahead"


def test_loop_route_uses_each_pass_in_order():
    out = [(LAT, east(x)) for x in np.linspace(0, 1500, 31)]
    back = [(north(25), east(x)) for x in np.linspace(1500, 0, 31)]
    shape = Polyline(out + back)
    records = [
        record(1, [cand(north(-5), east(200))]),
        record(2, [cand(north(-5), east(1000), ref="out")]),
        record(3, [cand(north(30), east(1000), ref="back")]),
        record(4, [cand(north(30), east(200))]),
    ]
    cfg = SearchConfig(consistency_weight=0.0)
    assert run(records, shape, cfg) == 0
    chain = [shape.project(r.lat, r.lon).chainage_m for r in records]
    assert [r.chosen.ref_id for r in records[1:3]] == ["out", "back"]
    assert chain[1] < 1500 < chain[2]


def test_polyline_projections_returns_one_per_pass():
    out = [(LAT, east(x)) for x in np.linspace(0, 1000, 21)]
    back = [(north(20), east(x)) for x in np.linspace(1000, 0, 21)]
    shape = Polyline(out + back)
    passes = shape.projections(north(10), east(400), 40.0)
    assert len(passes) == 2
    assert passes[0].chainage_m < passes[1].chainage_m
    assert passes[0].chainage_m == pytest.approx(400, abs=5)
    assert shape.projections(north(500), east(400), 40.0) == []


def test_match_dwells_keeps_order_and_snap():
    assert match_dwells([100.0, 200.0, 300.0], [110.0, 290.0, 500.0], 50.0) == [0, None, 1]
    assert match_dwells([100.0], [], 50.0) == [None]
    assert match_dwells([100.0, 120.0], [115.0], 50.0) in ([0, None], [None, 0])


def test_check_settings_rejects_bad_values():
    for change in (
        lambda s: setattr(s.osrm, "approach", "sideways"),
        lambda s: setattr(s.search, "method", "magic"),
        lambda s: setattr(s.search, "window", 0),
        lambda s: setattr(s.stations, "cluster_m", 0),
    ):
        s = Settings()
        change(s)
        with pytest.raises(ConfigError):
            check_settings(s, "")
    check_settings(Settings(), "")


def test_osrm_table_asks_for_kerb_side_approach():
    assert OsrmClient(approach="curb")._table_params({}, 3) == {"approaches": "curb;curb;curb"}
    assert OsrmClient(approach="unrestricted")._table_params({"x": "1"}, 3) == {"x": "1"}
