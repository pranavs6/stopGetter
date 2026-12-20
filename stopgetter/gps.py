from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field

import numpy as np
import pandas as pd
from scipy.spatial import cKDTree
from sklearn.cluster import DBSCAN

from stopgetter.config import GpsConfig
from stopgetter.errors import OsrmError, OsrmUnavailable
from stopgetter.osrm import OsrmClient
from stopgetter.spatial import EARTH_RADIUS_M, Polyline, haversine_m

log = logging.getLogger(__name__)

_SCALES = (1.0, 10.0, 100.0, 1e3, 1e4, 1e5, 1e6, 1e7)


@dataclass
class Dwell:
    lat: float
    lon: float
    start: float
    end: float
    n_points: int
    trip_id: str = ""

    @property
    def duration_s(self) -> float:
        return self.end - self.start


@dataclass
class StopEvidence:
    lat: float
    lon: float
    n_trips: int
    n_dwells: int
    median_duration_s: float


@dataclass
class MatchedTrip:
    trip_id: str
    shape: Polyline
    confidence: float
    matched_points: int
    input_points: int
    agreement: float = 0.0
    precision: float = 0.0
    recall: float = 0.0
    loop_m: float = 0.0
    reversals: int = 0
    removed_m: float = 0.0


@dataclass
class GpsResult:
    route_id: str
    shape: Polyline | None
    chosen_trip: str | None
    trips_available: int
    trips_matched: int
    agreement: float
    confidence: float
    evidence: list[StopEvidence] = field(default_factory=list)
    trip_scores: list[dict] = field(default_factory=list)
    trips_stitched: int = 0


def normalise_scale(lat: np.ndarray, lon: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    lat = np.asarray(lat, dtype=float).copy()
    lon = np.asarray(lon, dtype=float).copy()
    out_lat = np.full_like(lat, np.nan)
    out_lon = np.full_like(lon, np.nan)
    pending = np.isfinite(lat) & np.isfinite(lon)
    for scale in _SCALES:
        a = lat / scale
        b = lon / scale
        ok = pending & (np.abs(a) <= 90.0) & (np.abs(b) <= 180.0)
        out_lat[ok] = a[ok]
        out_lon[ok] = b[ok]
        pending &= ~ok
    return out_lat, out_lon


def clean_trace(trace: pd.DataFrame, cfg: GpsConfig) -> pd.DataFrame:
    df = trace[["timestamp", "lat", "lon"]].copy()
    df = df.dropna()
    if df.empty:
        return df.reset_index(drop=True)
    df["lat"], df["lon"] = normalise_scale(df["lat"].to_numpy(), df["lon"].to_numpy())
    df = df.dropna()
    df = df[df["lat"] != 0.0]
    df = df.sort_values("timestamp").drop_duplicates("timestamp", keep="first").reset_index(drop=True)
    if len(df) < 3:
        return df
    keep = _speed_filter(df, cfg.max_speed_kmh / 3.6)
    return df.loc[keep].reset_index(drop=True)


def _speed_filter(df: pd.DataFrame, max_speed_ms: float, max_consecutive_drops: int = 3) -> list[int]:
    lat = df["lat"].to_numpy()
    lon = df["lon"].to_numpy()
    ts = df["timestamp"].to_numpy(dtype=float)

    def speed(i: int, j: int) -> float:
        dt = max(abs(ts[j] - ts[i]), 1.0)
        return haversine_m(lat[i], lon[i], lat[j], lon[j]) / dt

    kept = [0]
    drops = 0
    n = len(df)
    for i in range(1, n):
        last = kept[-1]
        if speed(last, i) <= max_speed_ms:
            kept.append(i)
            drops = 0
            continue
        nxt = i + 1 if i + 1 < n else None
        if nxt is not None and len(kept) == 1 and speed(i, nxt) <= max_speed_ms and speed(last, nxt) > max_speed_ms:
            kept = [i]
            drops = 0
            continue
        if drops >= max_consecutive_drops:
            kept.append(i)
            drops = 0
            continue
        drops += 1
    return kept


def detect_dwells(trace: pd.DataFrame, cfg: GpsConfig, trip_id: str = "") -> list[Dwell]:
    if len(trace) < cfg.dwell_min_samples:
        return []
    coords = np.radians(trace[["lat", "lon"]].to_numpy(dtype=float))
    labels = DBSCAN(
        eps=cfg.dwell_eps_m / EARTH_RADIUS_M,
        min_samples=cfg.dwell_min_samples,
        metric="haversine",
        algorithm="ball_tree",
    ).fit(coords).labels_
    ts = trace["timestamp"].to_numpy(dtype=float)
    lat = trace["lat"].to_numpy(dtype=float)
    lon = trace["lon"].to_numpy(dtype=float)
    dwells: list[Dwell] = []
    for label in sorted(set(labels) - {-1}):
        idx = np.flatnonzero(labels == label)
        runs = np.split(idx, np.flatnonzero(np.diff(ts[idx]) > cfg.dwell_max_gap_s) + 1)
        for run in runs:
            if len(run) < cfg.dwell_min_samples:
                continue
            if ts[run[-1]] - ts[run[0]] < cfg.dwell_min_duration_s:
                continue
            m = _medoid(lat[run], lon[run])
            spread = haversine_m(lat[run], lon[run], lat[run][m], lon[run][m])
            if np.max(spread) > 2 * cfg.dwell_eps_m:
                continue
            dwells.append(Dwell(float(lat[run][m]), float(lon[run][m]), float(ts[run[0]]), float(ts[run[-1]]), len(run), trip_id))
    dwells.sort(key=lambda d: d.start)
    return dwells


def _medoid(lat: np.ndarray, lon: np.ndarray) -> int:
    clat, clon = float(np.mean(lat)), float(np.mean(lon))
    return int(np.argmin(haversine_m(lat, lon, clat, clon)))


def consensus_dwells(dwells: list[Dwell], n_trips: int, cfg: GpsConfig) -> list[StopEvidence]:
    if not dwells:
        return []
    coords = np.radians(np.array([[d.lat, d.lon] for d in dwells]))
    labels = DBSCAN(
        eps=cfg.consensus_eps_m / EARTH_RADIUS_M, min_samples=1, metric="haversine", algorithm="ball_tree"
    ).fit(coords).labels_
    need = 1 if n_trips <= 1 else max(2, math.ceil(cfg.consensus_min_trip_share * n_trips))
    out: list[StopEvidence] = []
    for label in sorted(set(labels)):
        members = [dwells[i] for i in np.flatnonzero(labels == label)]
        trips = {d.trip_id for d in members}
        if len(trips) < need:
            continue
        lat = np.array([d.lat for d in members])
        lon = np.array([d.lon for d in members])
        m = _medoid(lat, lon)
        out.append(
            StopEvidence(
                float(lat[m]),
                float(lon[m]),
                len(trips),
                len(members),
                float(np.median([d.duration_s for d in members])),
            )
        )
    return out


def downsample_for_match(trace: pd.DataFrame, max_points: int, min_step_m: float) -> pd.DataFrame:
    if len(trace) <= 2:
        return trace
    lat = trace["lat"].to_numpy(dtype=float)
    lon = trace["lon"].to_numpy(dtype=float)
    step = haversine_m(lat[:-1], lon[:-1], lat[1:], lon[1:])
    total = float(np.sum(step))
    spacing = max(min_step_m, total / max(max_points - 1, 1))
    keep = [0]
    acc = 0.0
    for i in range(1, len(trace)):
        acc += step[i - 1]
        if acc >= spacing:
            keep.append(i)
            acc = 0.0
    if keep[-1] != len(trace) - 1:
        keep.append(len(trace) - 1)
    if len(keep) > max_points:
        pick = np.linspace(0, len(keep) - 1, max_points).round().astype(int)
        keep = [keep[i] for i in pick]
    return trace.iloc[keep].reset_index(drop=True)


def match_trip(client: OsrmClient, trip_id: str, trace: pd.DataFrame, cfg: GpsConfig) -> MatchedTrip | None:
    sample = downsample_for_match(trace, cfg.match_max_points, cfg.min_step_m)
    if len(sample) < 2:
        log.info("trip %s: too few points to match", trip_id)
        return None
    points = list(zip(sample["lat"], sample["lon"]))
    try:
        result = client.match(points, sample["timestamp"].astype(int).tolist(), cfg.match_radius_m)
    except OsrmUnavailable:
        raise
    except OsrmError as exc:
        log.info("trip %s: map matching failed: %s", trip_id, exc)
        return None
    geometry: list[tuple[float, float]] = list(result.parts[0])
    for part in result.parts[1:]:
        gap = haversine_m(geometry[-1][0], geometry[-1][1], part[0][0], part[0][1])
        if gap > cfg.shape_agreement_m:
            try:
                bridge = client.route([geometry[-1], part[0]]).geometry
                geometry.extend(bridge[1:-1])
            except OsrmUnavailable:
                raise
            except OsrmError as exc:
                log.info("trip %s: could not bridge a matching gap: %s", trip_id, exc)
        geometry.extend(part)
    try:
        shape = Polyline(geometry)
    except ValueError:
        return None
    return MatchedTrip(trip_id, shape, result.confidence, result.matched_points, result.input_points)


def find_excursions(xy: np.ndarray, cfg: GpsConfig) -> list[tuple[int, int]]:
    tree = cKDTree(xy)
    window = int(cfg.spur_max_m / cfg.spur_step_m)
    shortest = max(int(cfg.spur_min_m / cfg.spur_step_m), 2)
    out = []
    i = 0
    n = len(xy)
    while i < n:
        near = [j for j in tree.query_ball_point(xy[i], cfg.spur_radius_m) if i + shortest <= j <= i + window]
        if near:
            j = max(near)
            out.append((i, j))
            i = j
        else:
            i += 1
    return out


def _out_and_back(xy: np.ndarray, cfg: GpsConfig) -> bool:
    if len(xy) < 4:
        return True
    tree = cKDTree(xy)
    gap = max(int(2 * cfg.spur_radius_m / cfg.spur_step_m), 2)
    paired = 0
    for k, p in enumerate(xy):
        if any(abs(m - k) >= gap for m in tree.query_ball_point(p, cfg.spur_radius_m)):
            paired += 1
    return paired / len(xy) >= 0.6


def remove_unsupported_excursions(shape: Polyline, others: list[Polyline], cfg: GpsConfig) -> tuple[Polyline, float]:
    pts = shape.resample(cfg.spur_step_m)
    xy = shape.projection.forward(pts[:, 0], pts[:, 1])
    keep = np.ones(len(pts), dtype=bool)
    removed = 0.0
    need = max(1, math.ceil(cfg.spur_support_share * len(others)))
    for i, j in find_excursions(xy, cfg):
        inner = pts[i + 1 : j]
        if len(inner) == 0:
            continue
        if others:
            hits = np.zeros(len(inner), dtype=int)
            for o in others:
                hits += o.distance_to(inner[:, 0], inner[:, 1]) <= cfg.shape_agreement_m
            supported = float(np.mean(hits >= need)) >= cfg.spur_support_share
        else:
            supported = not _out_and_back(xy[i : j + 1], cfg)
        if not supported:
            keep[i + 1 : j] = False
            removed += (j - i) * cfg.spur_step_m
    if removed == 0.0:
        return shape, 0.0
    return Polyline([tuple(p) for p in pts[keep]], shape.projection), removed


def shape_defects(shape: Polyline, cfg: GpsConfig) -> tuple[float, int]:
    samples = shape.resample(cfg.shape_sample_m)
    xy = shape.projection.forward(samples[:, 0], samples[:, 1])
    tree = cKDTree(xy)
    min_gap = max(int(round(cfg.loop_min_gap_m / cfg.shape_sample_m)), 1)
    looped = set()
    for i, j in tree.query_pairs(r=cfg.loop_radius_m):
        if abs(i - j) >= min_gap:
            looped.add(max(i, j))
    seg = np.diff(xy, axis=0)
    lengths = np.hypot(seg[:, 0], seg[:, 1])
    seg = seg[lengths > 1e-6]
    reversals = 0
    if len(seg) >= 2:
        a, b = seg[:-1], seg[1:]
        cos = (a * b).sum(axis=1) / (np.hypot(*a.T) * np.hypot(*b.T))
        angle = np.degrees(np.arccos(np.clip(cos, -1.0, 1.0)))
        reversals = int(np.sum(angle > cfg.reversal_angle_deg))
    return len(looped) * cfg.shape_sample_m, reversals


def score_trips(trips: list[MatchedTrip], cfg: GpsConfig) -> None:
    n = len(trips)
    for t in trips:
        t.loop_m, t.reversals = shape_defects(t.shape, cfg)
    if n == 1:
        trips[0].precision = trips[0].recall = trips[0].agreement = 1.0
        return
    samples = [t.shape.resample(cfg.shape_sample_m) for t in trips]
    near: dict[tuple[int, int], np.ndarray] = {}
    share = np.zeros((n, n))
    for i in range(n):
        for j in range(n):
            if i == j:
                continue
            d = trips[j].shape.distance_to(samples[i][:, 0], samples[i][:, 1])
            near[(i, j)] = d <= cfg.shape_agreement_m
            share[i, j] = float(np.mean(near[(i, j)]))
    sizes = np.array([len(x) for x in samples], dtype=float)
    for i, t in enumerate(trips):
        others = [j for j in range(n) if j != i]
        if cfg.agreement == "support":
            needed = max(1, int(np.ceil(cfg.support_share * (n - 1))))
            votes = np.sum([near[(i, j)] for j in others], axis=0)
            t.precision = float(np.mean(votes >= needed))
            t.recall = float(sum(share[j, i] * sizes[j] for j in others) / sizes[others].sum())
        else:
            t.precision = float(np.median(share[i, others]))
            t.recall = float(np.median(share[others, i]))
        total = t.precision + t.recall
        t.agreement = 0.0 if total == 0 else 2 * t.precision * t.recall / total


def _tail_extension(base: Polyline, other: Polyline, cfg: GpsConfig) -> np.ndarray | None:
    pts = other.resample(cfg.spur_step_m)
    if len(pts) < 3:
        return None
    d = base.distance_to(pts[:, 0], pts[:, 1])
    near = d <= cfg.shape_agreement_m
    if not near.any():
        return None
    last = int(np.flatnonzero(near)[-1])
    if last >= len(pts) - 1:
        return None
    end = base.project(float(pts[last, 0]), float(pts[last, 1]), near_chainage=base.length_m)
    if base.length_m - end.chainage_m > cfg.stitch_end_m:
        return None
    first = last
    while first > 0 and near[first - 1]:
        first -= 1
    run = pts[first:last + 1]
    chain = np.array([base.project(float(a), float(b), near_chainage=base.length_m).chainage_m for a, b in run[:: max(1, len(run) // 20)]])
    if len(chain) < 2 or chain[-1] - chain[0] < cfg.stitch_min_overlap_m:
        return None
    if np.any(np.diff(chain) < -cfg.shape_agreement_m):
        return None
    tail = pts[last + 1:]
    gain = float(np.sum(haversine_m(tail[:-1, 0], tail[:-1, 1], tail[1:, 0], tail[1:, 1]))) if len(tail) > 1 else 0.0
    if gain < cfg.stitch_min_gain_m:
        return None
    return tail


def _reverse(shape: Polyline) -> Polyline:
    return Polyline([tuple(p) for p in shape.latlon[::-1]], shape.projection)


def stitch_shapes(base: Polyline, others: list[Polyline], cfg: GpsConfig) -> tuple[Polyline, int]:
    used: set[int] = set()
    shape = base
    while True:
        best: tuple[float, int, str, np.ndarray] | None = None
        reversed_shape = _reverse(shape)
        for k, other in enumerate(others):
            if k in used:
                continue
            tail = _tail_extension(shape, other, cfg)
            if tail is not None:
                gain = float(np.sum(haversine_m(tail[:-1, 0], tail[:-1, 1], tail[1:, 0], tail[1:, 1])))
                if best is None or gain > best[0]:
                    best = (gain, k, "tail", tail)
            head = _tail_extension(reversed_shape, _reverse(other), cfg)
            if head is not None:
                gain = float(np.sum(haversine_m(head[:-1, 0], head[:-1, 1], head[1:, 0], head[1:, 1])))
                if best is None or gain > best[0]:
                    best = (gain, k, "head", head)
        if best is None:
            return shape, len(used)
        _, k, side, extra = best
        used.add(k)
        current = [tuple(p) for p in shape.latlon]
        added = [tuple(p) for p in extra]
        points = current + added if side == "tail" else added[::-1] + current
        shape = Polyline(points, shape.projection)


def select_best(trips: list[MatchedTrip]) -> MatchedTrip:
    return min(trips, key=lambda t: (-round(t.agreement, 2), t.loop_m, t.reversals, -t.confidence, t.trip_id))


def build_route_shape(client: OsrmClient, route_id: str, traces: pd.DataFrame, cfg: GpsConfig) -> GpsResult:
    trip_ids = sorted(traces["trip_id"].astype(str).unique())
    cleaned: dict[str, pd.DataFrame] = {}
    for trip_id in trip_ids:
        raw = traces[traces["trip_id"].astype(str) == trip_id]
        c = clean_trace(raw, cfg)
        dropped = len(raw) - len(c)
        if dropped:
            log.debug("route %s trip %s: removed %d of %d points in cleaning", route_id, trip_id, dropped, len(raw))
        if len(c) >= 2:
            cleaned[trip_id] = c
    matched: list[MatchedTrip] = []
    for trip_id, c in cleaned.items():
        m = match_trip(client, trip_id, c, cfg)
        if m is not None:
            matched.append(m)
    if not matched:
        log.warning("route %s: no trip could be map-matched", route_id)
        return GpsResult(route_id, None, None, len(trip_ids), 0, 0.0, 0.0)
    raw_shapes = [m.shape for m in matched]
    for k, m in enumerate(matched):
        others = [sh for q, sh in enumerate(raw_shapes) if q != k]
        m.shape, m.removed_m = remove_unsupported_excursions(m.shape, others, cfg)
    score_trips(matched, cfg)
    best = select_best(matched)
    if len(matched) >= 3 and best.agreement < 0.5:
        log.warning("route %s: weak agreement between trips (best %.2f)", route_id, best.agreement)
    shape, stitched = best.shape, 0
    if cfg.stitch and len(matched) > 1:
        shape, stitched = stitch_shapes(best.shape, [t.shape for t in matched if t is not best], cfg)
        if stitched:
            log.info("route %s: extended shape from %.0f m to %.0f m with %d more trips", route_id, best.shape.length_m, shape.length_m, stitched)
    dwells: list[Dwell] = []
    for trip_id, c in cleaned.items():
        dwells.extend(detect_dwells(c, cfg, trip_id))
    if dwells:
        d = shape.distance_to([x.lat for x in dwells], [x.lon for x in dwells])
        dwells = [x for x, dist in zip(dwells, d) if dist <= 2 * cfg.consensus_eps_m]
    evidence = consensus_dwells(dwells, len(cleaned), cfg)
    scores = [
        {
            "trip_id": t.trip_id,
            "agreement": round(t.agreement, 4),
            "precision": round(t.precision, 4),
            "recall": round(t.recall, 4),
            "confidence": round(t.confidence, 4),
            "loop_m": t.loop_m,
            "reversals": t.reversals,
            "length_m": round(t.shape.length_m, 1),
            "excursions_removed_m": t.removed_m,
            "chosen": t is best,
        }
        for t in matched
    ]
    return GpsResult(
        route_id,
        shape,
        best.trip_id,
        len(trip_ids),
        len(matched),
        best.agreement,
        best.confidence,
        evidence,
        scores,
        stitched,
    )


def infer_trip_direction(trace: pd.DataFrame, stops_by_direction: dict[int, pd.DataFrame], cfg: GpsConfig) -> int | None:
    if len(stops_by_direction) == 1:
        return next(iter(stops_by_direction))
    if len(trace) < 3:
        return None
    tree = cKDTree(np.radians(trace[["lat", "lon"]].to_numpy(dtype=float)))
    order = np.argsort(trace["timestamp"].to_numpy(dtype=float))
    rank_of = np.empty(len(order))
    rank_of[order] = np.arange(len(order))
    best, best_score = None, 0.0
    for direction, stops in stops_by_direction.items():
        known = stops.dropna(subset=["lat", "lon"])
        if len(known) < 3:
            continue
        dist, idx = tree.query(np.radians(known[["lat", "lon"]].to_numpy(dtype=float)))
        near = dist * EARTH_RADIUS_M <= cfg.direction_match_radius_m
        if near.sum() < 3:
            continue
        seq = known["stop_sequence"].to_numpy()[near]
        ranks = rank_of[idx[near]]
        if np.std(seq) == 0 or np.std(ranks) == 0:
            continue
        score = float(np.corrcoef(np.argsort(np.argsort(seq)), np.argsort(np.argsort(ranks)))[0, 1])
        if score > best_score:
            best, best_score = direction, score
    return best if best_score >= 0.5 else None
