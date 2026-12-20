from __future__ import annotations

import logging
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from stopgetter.config import NamesConfig, ResolveConfig
from stopgetter.names import NameIndex, NameNormaliser
from stopgetter.osrm import OsrmClient
from stopgetter.spatial import PointIndex, Polyline, centroid, haversine_m

log = logging.getLogger(__name__)


@dataclass
class Candidate:
    lat: float
    lon: float
    name: str
    source: str
    ref_id: str
    status: str
    method: str
    score: float
    hint_distance_m: float = float("nan")
    shape_offset_m: float = float("nan")
    kerb_offset_m: float = float("nan")


@dataclass
class StopRecord:
    route_id: str
    direction: int
    sequence: int
    stop_id: str
    input_name: str
    stage_name: str = ""
    hint_lat: float | None = None
    hint_lon: float | None = None
    candidates: list[Candidate] = field(default_factory=list)
    n_candidates: int = 0
    chosen: Candidate | None = None
    lat: float | None = None
    lon: float | None = None
    status: str = "unresolved"
    method: str = ""
    leg_m: float = float("nan")
    offset_from_shape_m: float = float("nan")
    notes: list[str] = field(default_factory=list)

    @property
    def has_hint(self) -> bool:
        return self.hint_lat is not None and self.hint_lon is not None

    @property
    def resolved(self) -> bool:
        return self.lat is not None and self.lon is not None


POOL_COLUMNS = ["name", "lat", "lon", "source", "ref_id", "stop_id", "priority"]


def build_pool_frame(stops: pd.DataFrame, refs: pd.DataFrame | None) -> pd.DataFrame:
    frames = []
    if refs is not None and not refs.empty:
        frames.append(
            pd.DataFrame(
                {
                    "name": refs["name"].astype(str),
                    "lat": refs["lat"].astype(float),
                    "lon": refs["lon"].astype(float),
                    "source": refs["source"].astype(str),
                    "ref_id": refs["ref_id"].astype(str),
                    "stop_id": "",
                    "priority": 0,
                }
            )
        )
    given = stops.dropna(subset=["lat", "lon"])
    given = given.drop_duplicates(["stop_id", "stop_name", "lat", "lon"])
    if not given.empty:
        frames.append(
            pd.DataFrame(
                {
                    "name": given["stop_name"].astype(str),
                    "lat": given["lat"].astype(float),
                    "lon": given["lon"].astype(float),
                    "source": "given",
                    "ref_id": given["stop_id"].astype(str),
                    "stop_id": given["stop_id"].astype(str),
                    "priority": 1,
                }
            )
        )
    if not frames:
        return pd.DataFrame(columns=POOL_COLUMNS)
    return pd.concat(frames, ignore_index=True)[POOL_COLUMNS]


class ReferencePool:
    def __init__(self, pool: pd.DataFrame, normaliser: NameNormaliser):
        self.normaliser = normaliser
        self.pool = pool.reset_index(drop=True)
        self.names = NameIndex(self.pool["name"].tolist(), normaliser)
        self.points = PointIndex(self.pool["lat"].to_numpy(dtype=float), self.pool["lon"].to_numpy(dtype=float))
        self._by_stop_id: dict[str, list[int]] = {}
        for i, sid in enumerate(self.pool["stop_id"]):
            if sid:
                self._by_stop_id.setdefault(str(sid), []).append(i)
        self._priority = self.pool["priority"].to_numpy(dtype=int)

    def _best_priority(self, rows: list[tuple[int, float]]) -> list[tuple[int, float]]:
        if not rows:
            return rows
        top = min(self._priority[i] for i, _ in rows)
        return [(i, s) for i, s in rows if self._priority[i] == top]

    def _candidates(self, rows: list[tuple[int, float]], status: str, method: str) -> list[Candidate]:
        out = []
        for i, score in self._best_priority(rows):
            r = self.pool.iloc[i]
            out.append(Candidate(float(r.lat), float(r.lon), str(r["name"]), str(r.source), str(r.ref_id), status, method, score))
        return out

    def candidates_for(self, record: StopRecord, names_cfg: NamesConfig) -> list[Candidate]:
        exact = set(self.names.exact(record.input_name))
        exact.update(self._by_stop_id.get(record.stop_id, []) if record.stop_id else [])
        if exact:
            return self._candidates([(i, 1.0) for i in sorted(exact)], "matched", "exact_name")
        if record.stage_name:
            stage = self.names.exact(record.stage_name)
            if stage:
                return self._candidates([(i, 1.0) for i in stage], "stage", "stage_name")
        fuzzy = self.names.fuzzy(record.input_name, names_cfg.fuzzy_cutoff)
        if fuzzy:
            return self._candidates(fuzzy, "fuzzy", "fuzzy_name")
        if record.has_hint:
            return self.geo_fuzzy(record, names_cfg)
        return []

    def geo_fuzzy(self, record: StopRecord, names_cfg: NamesConfig) -> list[Candidate]:
        idx = self.points.within(record.hint_lat, record.hint_lon, names_cfg.geo_radius_m)
        key = self.normaliser.key(record.input_name)
        rows = []
        for i in idx:
            score = self.normaliser.similarity(record.input_name, self.pool.iloc[i]["name"]) if key.tokens else 0.0
            if score >= names_cfg.geo_fuzzy_cutoff:
                rows.append((i, score))
        return self._candidates(rows, "fuzzy", "geo_fuzzy")


def dedupe_candidates(candidates: list[Candidate], dedupe_m: float) -> list[Candidate]:
    kept: list[Candidate] = []
    for c in sorted(candidates, key=lambda c: (-c.score, c.source, c.ref_id)):
        if any(haversine_m(c.lat, c.lon, k.lat, k.lon) <= dedupe_m for k in kept):
            continue
        kept.append(c)
    return kept


def prepare_candidates(
    record: StopRecord,
    pool: ReferencePool,
    names_cfg: NamesConfig,
    cfg: ResolveConfig,
    shape: Polyline | None = None,
) -> None:
    raw = pool.candidates_for(record, names_cfg)
    record.n_candidates = len(raw)
    cands = dedupe_candidates(raw, cfg.dedupe_m)
    if record.has_hint:
        for c in cands:
            c.hint_distance_m = float(haversine_m(c.lat, c.lon, record.hint_lat, record.hint_lon))
    if shape is not None and cands:
        offsets = shape.distance_to([c.lat for c in cands], [c.lon for c in cands])
        for c, d in zip(cands, offsets):
            c.shape_offset_m = float(d)
        if cfg.use_gps_filter:
            near = [c for c in cands if c.shape_offset_m <= cfg.gps_max_offset_m]
            if not near:
                record.notes.append(f"all {len(cands)} candidates more than {cfg.gps_max_offset_m:.0f} m from GPS shape")
            cands = kerb_side_filter(near, shape, cfg)

    def rank(c: Candidate):
        return (
            -c.score,
            c.shape_offset_m if np.isfinite(c.shape_offset_m) else 0.0,
            c.hint_distance_m if np.isfinite(c.hint_distance_m) else 0.0,
            c.source,
            c.ref_id,
        )

    cands.sort(key=rank)
    if len(cands) > cfg.max_candidates:
        record.notes.append(f"kept {cfg.max_candidates} of {len(cands)} candidates")
        cands = cands[: cfg.max_candidates]
    record.candidates = cands


def kerb_side_filter(cands: list[Candidate], shape: Polyline, cfg: ResolveConfig) -> list[Candidate]:
    if cfg.kerb_side not in ("left", "right") or not cands:
        return cands
    sign = 1.0 if cfg.kerb_side == "left" else -1.0
    for c in cands:
        c.kerb_offset_m = sign * shape.project(c.lat, c.lon).side
    kept = [c for c in cands if c.kerb_offset_m >= -cfg.kerb_tolerance_m]
    return kept or cands


def _penalised(matrix: np.ndarray, src: list[Candidate], dst: list[Candidate], factor: float) -> np.ndarray:
    if not np.isnan(matrix).any():
        return matrix
    slat = np.array([c.lat for c in src])[:, None]
    slon = np.array([c.lon for c in src])[:, None]
    dlat = np.array([c.lat for c in dst])[None, :]
    dlon = np.array([c.lon for c in dst])[None, :]
    straight = haversine_m(slat, slon, dlat, dlon)
    return np.where(np.isnan(matrix), straight * factor + 1.0, matrix)


def select_path(
    candidate_lists: list[list[Candidate]],
    costs: list[np.ndarray],
    window: int,
    max_centroid_m: float,
) -> list[int]:
    n = len(candidate_lists)
    if n == 0:
        return []
    dp = [np.zeros(len(candidate_lists[0]))]
    parents: list[np.ndarray] = [np.full(len(candidate_lists[0]), -1)]

    def history(step: int, j: int) -> list[tuple[float, float]]:
        pts = []
        while step >= 0 and j >= 0 and len(pts) < window:
            c = candidate_lists[step][j]
            pts.append((c.lat, c.lon))
            j = int(parents[step][j])
            step -= 1
        return pts

    for step in range(n - 1):
        nxt = candidate_lists[step + 1]
        cost = costs[step]
        best = np.full(len(nxt), np.inf)
        parent = np.full(len(nxt), -1)
        nlat = np.array([c.lat for c in nxt])
        nlon = np.array([c.lon for c in nxt])
        for j in range(len(candidate_lists[step])):
            if not np.isfinite(dp[step][j]):
                continue
            clat, clon = centroid(history(step, j))
            allowed = haversine_m(clat, clon, nlat, nlon) <= max_centroid_m
            if not allowed.any():
                allowed[:] = True
            values = dp[step][j] + cost[j]
            better = allowed & (values < best)
            best[better] = values[better]
            parent[better] = j
        dp.append(best)
        parents.append(parent)
    path = [int(np.argmin(dp[-1]))]
    for step in range(n - 1, 0, -1):
        path.append(int(parents[step][path[-1]]))
    path.reverse()
    return path


def pair_costs(lists: list[list[Candidate]], client: OsrmClient, max_table_size: int) -> list[np.ndarray]:
    costs: list[np.ndarray | None] = [None] * (len(lists) - 1)
    start = 0
    while start < len(lists) - 1:
        end = start + 1
        size = len(lists[start]) + len(lists[end])
        while end + 1 < len(lists) and size + len(lists[end + 1]) <= max_table_size:
            end += 1
            size += len(lists[end])
        points = [(c.lat, c.lon) for k in range(start, end + 1) for c in lists[k]]
        offsets = np.cumsum([0] + [len(lists[k]) for k in range(start, end + 1)])
        if len(points) <= max_table_size:
            matrix = client.matrix(points)
            for k in range(start, end):
                a0, a1 = offsets[k - start], offsets[k - start + 1]
                b1 = offsets[k - start + 2]
                costs[k] = matrix[a0:a1, a1:b1]
        else:
            costs[start] = client.table([(c.lat, c.lon) for c in lists[start]], [(c.lat, c.lon) for c in lists[end]])
        start = end
    return [c for c in costs]


def choose_candidates(records: list[StopRecord], client: OsrmClient, cfg: ResolveConfig, max_table_size: int = 100) -> None:
    active = [i for i, r in enumerate(records) if r.candidates]
    if not active:
        return
    lists = [records[i].candidates for i in active]
    raw = pair_costs(lists, client, max_table_size) if len(lists) > 1 else []
    costs = [_penalised(m, a, b, cfg.unreachable_penalty_factor) for m, a, b in zip(raw, lists, lists[1:])]
    path = select_path(lists, costs, cfg.centroid_window, cfg.max_centroid_distance_m)
    for step, (i, j) in enumerate(zip(active, path)):
        r = records[i]
        r.chosen = r.candidates[j]
        r.lat, r.lon = r.chosen.lat, r.chosen.lon
        r.status, r.method = r.chosen.status, r.chosen.method
        if step > 0:
            r.leg_m = float(costs[step - 1][path[step - 1], j])


def reject_detours(records: list[StopRecord], client: OsrmClient, cfg: ResolveConfig) -> int:
    chosen = [i for i, r in enumerate(records) if r.chosen is not None]
    if len(chosen) < 3:
        return 0
    pts = [(records[i].lat, records[i].lon) for i in chosen]
    dist = client.matrix(pts)
    legs = [dist[k, k + 1] for k in range(len(chosen) - 1) if np.isfinite(dist[k, k + 1])]
    if not legs:
        return 0
    threshold = max(cfg.detour_min_m, cfg.detour_factor * float(np.median(legs)))
    rejected = 0
    prev = 0
    for k in range(1, len(chosen) - 1):
        nxt = k + 1
        d = dist[prev, k] + dist[k, nxt] - dist[prev, nxt]
        if np.isfinite(d) and d > threshold:
            r = records[chosen[k]]
            r.notes.append(f"rejected {r.chosen.method} match '{r.chosen.name}': adds {d:.0f} m detour (limit {threshold:.0f} m)")
            r.chosen = None
            r.lat = r.lon = None
            r.status, r.method = "unresolved", ""
            rejected += 1
            continue
        records[chosen[k]].leg_m = float(dist[prev, k])
        prev = k
    last = len(chosen) - 1
    records[chosen[last]].leg_m = float(dist[prev, last])
    return rejected


def longest_ordered_subsequence(values: list[float], tolerance: float) -> set[int]:
    n = len(values)
    if n == 0:
        return set()
    best = [1] * n
    prev = [-1] * n
    for i in range(n):
        for j in range(i):
            if values[j] <= values[i] + tolerance and best[j] + 1 > best[i]:
                best[i] = best[j] + 1
                prev[i] = j
    end = max(range(n), key=lambda i: (best[i], -i))
    keep = set()
    while end >= 0:
        keep.add(end)
        end = prev[end]
    return keep


def reject_out_of_order(records: list[StopRecord], shape: Polyline, cfg: ResolveConfig) -> int:
    chosen = [i for i, r in enumerate(records) if r.chosen is not None]
    if len(chosen) < 3:
        return 0
    chains = [shape.project(records[i].lat, records[i].lon).chainage_m for i in chosen]
    keep = longest_ordered_subsequence(chains, cfg.order_tolerance_m)
    rejected = 0
    for k, i in enumerate(chosen):
        if k in keep:
            continue
        r = records[i]
        r.notes.append(f"rejected {r.chosen.method} match '{r.chosen.name}': out of sequence along the GPS shape")
        r.chosen = None
        r.lat = r.lon = None
        r.status, r.method = "unresolved", ""
        rejected += 1
    return rejected
