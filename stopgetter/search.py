from __future__ import annotations

import logging
from dataclasses import dataclass

import numpy as np

from stopgetter.config import ResolveConfig, SearchConfig
from stopgetter.gps import StopEvidence
from stopgetter.osrm import OsrmClient
from stopgetter.resolve import Candidate, StopRecord
from stopgetter.spatial import Polyline, haversine_m

log = logging.getLogger(__name__)


@dataclass
class State:
    step: int
    cand: int
    chainage_m: float
    lateral_m: float
    emission: float


def evidence_chainages(shape: Polyline, evidence: list[StopEvidence], max_lateral_m: float) -> np.ndarray:
    out = []
    for e in evidence:
        for p in shape.projections(e.lat, e.lon, max_lateral_m):
            out.append(p.chainage_m)
    return np.sort(np.asarray(out, dtype=float))


def nearest_gap(sorted_values: np.ndarray, value: float) -> float:
    if len(sorted_values) == 0:
        return float("inf")
    i = int(np.searchsorted(sorted_values, value))
    best = float("inf")
    for j in (i - 1, i):
        if 0 <= j < len(sorted_values):
            best = min(best, abs(float(sorted_values[j]) - value))
    return best


def build_states(
    records: list[StopRecord],
    active: list[int],
    shape: Polyline,
    dwell_chain: np.ndarray,
    cfg: SearchConfig,
) -> list[list[State]]:
    layers: list[list[State]] = []
    use_dwells = len(dwell_chain) > 0
    for step, i in enumerate(active):
        r = records[i]
        layer = []
        for j, c in enumerate(r.candidates):
            hint = 0.0
            if r.has_hint and cfg.hint_weight > 0:
                hint = cfg.hint_weight * min(float(haversine_m(c.lat, c.lon, r.hint_lat, r.hint_lon)), cfg.hint_cap_m)
            for p in shape.projections(c.lat, c.lon, cfg.max_lateral_m):
                cost = cfg.lateral_weight * p.lateral_m + hint
                if use_dwells:
                    cost += cfg.dwell_weight * min(nearest_gap(dwell_chain, p.chainage_m), cfg.dwell_cap_m)
                layer.append(State(step, j, p.chainage_m, p.lateral_m, cost))
        layers.append(layer)
    return layers


def window_tables(
    records: list[StopRecord],
    active: list[int],
    client: OsrmClient,
    window: int,
    unreachable_factor: float,
) -> dict[tuple[int, int], np.ndarray]:
    tables: dict[tuple[int, int], np.ndarray] = {}
    n = len(active)
    for a in range(n - 1):
        src = records[active[a]].candidates
        targets = list(range(a + 1, min(a + window, n - 1) + 1))
        dst: list[Candidate] = []
        offsets = [0]
        for b in targets:
            dst.extend(records[active[b]].candidates)
            offsets.append(len(dst))
        if not src or not dst:
            continue
        matrix = client.table([(c.lat, c.lon) for c in src], [(c.lat, c.lon) for c in dst])
        if np.isnan(matrix).any():
            slat = np.array([c.lat for c in src])[:, None]
            slon = np.array([c.lon for c in src])[:, None]
            dlat = np.array([c.lat for c in dst])[None, :]
            dlon = np.array([c.lon for c in dst])[None, :]
            matrix = np.where(np.isnan(matrix), haversine_m(slat, slon, dlat, dlon) * unreachable_factor + 1.0, matrix)
        for k, b in enumerate(targets):
            tables[(a, b)] = matrix[:, offsets[k] : offsets[k + 1]]
    return tables


def transition_cost(prev: State, nxt: State, road_m: float, cfg: SearchConfig) -> float:
    delta = nxt.chainage_m - prev.chainage_m
    if delta < -cfg.backward_tolerance_m:
        return float("inf")
    cost = cfg.consistency_weight * abs(road_m - max(delta, 0.0)) + cfg.road_weight * road_m
    if delta < cfg.min_spacing_m:
        cost += cfg.spacing_penalty_m
    cost += cfg.skip_penalty_m * (nxt.step - prev.step - 1)
    return cost


def best_path(layers: list[list[State]], tables: dict[tuple[int, int], np.ndarray], cfg: SearchConfig) -> list[State]:
    n = len(layers)
    score: list[np.ndarray] = []
    back: list[list[tuple[int, int] | None]] = []
    for step, layer in enumerate(layers):
        s = np.full(len(layer), np.inf)
        b: list[tuple[int, int] | None] = [None] * len(layer)
        for k, st in enumerate(layer):
            s[k] = st.emission + cfg.skip_penalty_m * step
            for prev_step in range(max(0, step - cfg.window), step):
                table = tables.get((prev_step, step))
                if table is None:
                    continue
                for pk, ps in enumerate(layers[prev_step]):
                    if not np.isfinite(score[prev_step][pk]):
                        continue
                    t = transition_cost(ps, st, float(table[ps.cand, st.cand]), cfg)
                    v = score[prev_step][pk] + t + st.emission
                    if v < s[k]:
                        s[k] = v
                        b[k] = (prev_step, pk)
        score.append(s)
        back.append(b)
    best_value = cfg.skip_penalty_m * n
    best_end: tuple[int, int] | None = None
    for step in range(n):
        if len(score[step]) == 0:
            continue
        k = int(np.argmin(score[step]))
        v = float(score[step][k]) + cfg.skip_penalty_m * (n - 1 - step)
        if v < best_value:
            best_value, best_end = v, (step, k)
    path: list[State] = []
    cur = best_end
    while cur is not None:
        step, k = cur
        path.append(layers[step][k])
        cur = back[step][k]
    path.reverse()
    return path


def shape_search(
    records: list[StopRecord],
    shape: Polyline,
    evidence: list[StopEvidence],
    client: OsrmClient,
    cfg: SearchConfig,
    resolve_cfg: ResolveConfig,
) -> int:
    active = [i for i, r in enumerate(records) if r.candidates]
    if not active:
        return 0
    dwell_chain = evidence_chainages(shape, evidence, cfg.dwell_lateral_m)
    layers = build_states(records, active, shape, dwell_chain, cfg)
    tables = window_tables(records, active, client, max(cfg.window, 1), resolve_cfg.unreachable_penalty_factor)
    path = best_path(layers, tables, cfg)
    chosen = {active[st.step]: st for st in path}
    skipped = 0
    prev: State | None = None
    for i in active:
        r = records[i]
        st = chosen.get(i)
        if st is None:
            r.notes.append(f"skipped by the search: none of {len(r.candidates)} candidates fitted the GPS shape and its neighbours")
            skipped += 1
            continue
        c = r.candidates[st.cand]
        r.chosen = c
        r.lat, r.lon = c.lat, c.lon
        r.status, r.method = c.status, c.method
        if prev is not None:
            table = tables.get((prev.step, st.step))
            if table is not None:
                r.leg_m = float(table[prev.cand, st.cand])
        prev = st
    return skipped
