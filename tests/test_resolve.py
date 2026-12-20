from __future__ import annotations

import numpy as np
import pandas as pd

from conftest import FakeOsrm
from stopgetter.config import NamesConfig, ResolveConfig
from stopgetter.names import NameNormaliser
from stopgetter.resolve import (
    Candidate,
    ReferencePool,
    StopRecord,
    build_pool_frame,
    choose_candidates,
    kerb_side_filter,
    longest_ordered_subsequence,
    pair_costs,
    select_path,
)
from stopgetter.spatial import Polyline, haversine_m


def cand(lat, lon, name="x", source="ref", score=1.0):
    return Candidate(lat, lon, name, source, f"{lat},{lon}", "matched", "exact_name", score)


def distance_costs(lists):
    out = []
    for a, b in zip(lists, lists[1:]):
        out.append(np.array([[haversine_m(x.lat, x.lon, y.lat, y.lon) for y in b] for x in a]))
    return out


def test_select_path_minimises_total_distance():
    lists = [
        [cand(51.5, -0.1)],
        [cand(51.5, -0.095), cand(51.52, -0.095)],
        [cand(51.5, -0.09)],
    ]
    path = select_path(lists, distance_costs(lists), window=3, max_centroid_m=5000)
    assert path == [0, 0, 0]


def test_centroid_filter_rejects_far_candidate_even_if_cheaper():
    home = [cand(51.5, -0.1 + k * 0.002) for k in range(3)]
    lists = [[c] for c in home] + [[cand(51.5, -0.092), cand(51.6, -0.1)]]
    costs = distance_costs(lists)
    costs[-1] = np.array([[900.0, 10.0]])
    path = select_path(lists, costs, window=3, max_centroid_m=5000)
    assert path[-1] == 0
    path = select_path(lists, costs, window=3, max_centroid_m=50000)
    assert path[-1] == 1


def test_centroid_filter_falls_back_when_nothing_is_close():
    lists = [[cand(51.5, -0.1)], [cand(51.7, -0.1), cand(51.8, -0.1)]]
    costs = [np.array([[30000.0, 40000.0]])]
    assert select_path(lists, costs, window=3, max_centroid_m=5000) == [0, 0]


def test_choose_candidates_with_osrm_costs():
    records = [StopRecord("R", 0, k + 1, "", f"s{k}") for k in range(4)]
    records[0].candidates = [cand(51.5, -0.1)]
    records[1].candidates = [cand(51.53, -0.096), cand(51.5, -0.096)]
    records[2].candidates = []
    records[3].candidates = [cand(51.5, -0.088), cand(51.45, -0.088)]
    client = FakeOsrm()
    choose_candidates(records, client, ResolveConfig(), max_table_size=100)
    assert (records[1].lat, records[1].lon) == (51.5, -0.096)
    assert (records[3].lat, records[3].lon) == (51.5, -0.088)
    assert records[2].lat is None
    assert records[3].leg_m > 0
    assert client.calls == {"matrix": 1}


def test_pair_costs_batches_into_square_matrices():
    lists = [[cand(51.5, -0.1 + k * 0.001)] * 3 for k in range(10)]
    client = FakeOsrm()
    costs = pair_costs(lists, client, max_table_size=12)
    assert len(costs) == 9
    assert all(c.shape == (3, 3) for c in costs)
    assert client.calls["matrix"] == 3


def test_pair_costs_uses_table_for_wide_steps():
    lists = [[cand(51.5, -0.1)] * 8, [cand(51.5, -0.09)] * 8]
    client = FakeOsrm()
    costs = pair_costs(lists, client, max_table_size=10)
    assert costs[0].shape == (8, 8)
    assert client.calls == {"table": 1}


def test_kerb_side_filter_drops_far_side_candidates():
    shape = Polyline([(51.5, -0.1), (51.5, -0.09)])
    left = cand(51.50005, -0.095)
    right = cand(51.49995, -0.095)
    kept = kerb_side_filter([left, right], shape, ResolveConfig(kerb_side="left", kerb_tolerance_m=2.0))
    assert kept == [left]
    kept = kerb_side_filter([left, right], shape, ResolveConfig(kerb_side="right", kerb_tolerance_m=2.0))
    assert kept == [right]
    assert kerb_side_filter([right], shape, ResolveConfig(kerb_side="left")) == [right]


def test_longest_ordered_subsequence_drops_out_of_order_match():
    keep = longest_ordered_subsequence([0, 300, 2500, 600, 900, 1200], tolerance=50)
    assert keep == {0, 1, 3, 4, 5}
    assert longest_ordered_subsequence([0, 100, 80, 200], tolerance=50) == {0, 1, 2, 3}


def pool(refs, stops=None):
    stops = stops if stops is not None else pd.DataFrame(columns=["stop_name", "lat", "lon", "stop_id"])
    return ReferencePool(build_pool_frame(stops, pd.DataFrame(refs)), NameNormaliser({"rd": "road"}))


def test_candidate_tiers():
    refs = [
        {"ref_id": "1", "name": "Mill Road", "lat": 51.5, "lon": -0.1, "source": "a"},
        {"ref_id": "2", "name": "Mill Rd", "lat": 51.5001, "lon": -0.1, "source": "b"},
        {"ref_id": "3", "name": "Town Hall", "lat": 51.51, "lon": -0.1, "source": "a"},
        {"ref_id": "4", "name": "Church Lane", "lat": 51.52, "lon": -0.1, "source": "a"},
    ]
    p = pool(refs)
    names = NamesConfig()
    exact = p.candidates_for(StopRecord("R", 0, 1, "", "MILL RD"), names)
    assert {c.ref_id for c in exact} == {"1", "2"} and all(c.status == "matched" for c in exact)
    stage = p.candidates_for(StopRecord("R", 0, 2, "", "Municipal Offices", stage_name="Town Hall"), names)
    assert [c.status for c in stage] == ["stage"]
    fuzzy = p.candidates_for(StopRecord("R", 0, 3, "", "Chruch Lane"), names)
    assert [c.ref_id for c in fuzzy] == ["4"] and fuzzy[0].status == "fuzzy"
    none = p.candidates_for(StopRecord("R", 0, 4, "", "Unrelated Place"), names)
    assert none == []


def test_refs_win_over_given_coordinates_in_the_same_tier():
    stops = pd.DataFrame([{"stop_name": "Mill Road", "lat": 51.5003, "lon": -0.1, "stop_id": "s1"}])
    p = pool([{"ref_id": "1", "name": "Mill Road", "lat": 51.5, "lon": -0.1, "source": "a"}], stops)
    got = p.candidates_for(StopRecord("R", 0, 1, "s1", "Mill Road"), NamesConfig())
    assert [c.source for c in got] == ["a"]
