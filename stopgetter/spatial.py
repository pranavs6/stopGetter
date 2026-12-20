from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Sequence

import numpy as np
from scipy.spatial import cKDTree

EARTH_RADIUS_M = 6371008.8
CHAINAGE_WEIGHT = 0.1


def haversine_m(lat1, lon1, lat2, lon2):
    lat1 = np.radians(np.asarray(lat1, dtype=float))
    lat2 = np.radians(np.asarray(lat2, dtype=float))
    dlat = lat2 - lat1
    dlon = np.radians(np.asarray(lon2, dtype=float) - np.asarray(lon1, dtype=float))
    a = np.sin(dlat / 2) ** 2 + np.cos(lat1) * np.cos(lat2) * np.sin(dlon / 2) ** 2
    result = 2 * EARTH_RADIUS_M * np.arcsin(np.sqrt(np.clip(a, 0.0, 1.0)))
    if result.ndim == 0:
        return float(result)
    return result


def centroid(points: Sequence[tuple[float, float]]) -> tuple[float, float]:
    arr = np.asarray(points, dtype=float)
    return float(arr[:, 0].mean()), float(arr[:, 1].mean())


def valid_coordinate(lat, lon) -> bool:
    try:
        lat = float(lat)
        lon = float(lon)
    except (TypeError, ValueError):
        return False
    if not (np.isfinite(lat) and np.isfinite(lon)):
        return False
    if lat == 0.0:
        return False
    return -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0


class LocalProjection:
    def __init__(self, lat0: float, lon0: float):
        self.lat0 = float(lat0)
        self.lon0 = float(lon0)
        self._kx = np.radians(1.0) * EARTH_RADIUS_M * np.cos(np.radians(self.lat0))
        self._ky = np.radians(1.0) * EARTH_RADIUS_M

    @classmethod
    def around(cls, lats: Iterable[float], lons: Iterable[float]) -> "LocalProjection":
        lats = np.asarray(list(lats), dtype=float)
        lons = np.asarray(list(lons), dtype=float)
        return cls(float(np.mean(lats)), float(np.mean(lons)))

    def forward(self, lat, lon) -> np.ndarray:
        lat = np.asarray(lat, dtype=float)
        lon = np.asarray(lon, dtype=float)
        x = (lon - self.lon0) * self._kx
        y = (lat - self.lat0) * self._ky
        return np.stack([x, y], axis=-1)

    def inverse(self, xy) -> np.ndarray:
        xy = np.asarray(xy, dtype=float)
        lon = xy[..., 0] / self._kx + self.lon0
        lat = xy[..., 1] / self._ky + self.lat0
        return np.stack([lat, lon], axis=-1)


class PointIndex:
    def __init__(self, lats: Sequence[float], lons: Sequence[float], projection: LocalProjection | None = None):
        lats = np.asarray(lats, dtype=float)
        lons = np.asarray(lons, dtype=float)
        if projection is None:
            projection = LocalProjection.around(lats, lons) if len(lats) else LocalProjection(0.0, 0.0)
        self.projection = projection
        self.size = len(lats)
        self._xy = projection.forward(lats, lons) if len(lats) else np.zeros((0, 2))
        self._tree = cKDTree(self._xy) if len(lats) else None

    def within(self, lat: float, lon: float, radius_m: float) -> list[int]:
        if self._tree is None:
            return []
        return sorted(self._tree.query_ball_point(self.projection.forward(lat, lon), r=radius_m))

    def nearest(self, lats, lons, k: int = 1):
        if self._tree is None:
            n = np.atleast_1d(np.asarray(lats)).shape[0]
            return np.full(n, np.inf), np.full(n, -1)
        return self._tree.query(self.projection.forward(lats, lons), k=k)


@dataclass
class Projection:
    chainage_m: float
    lateral_m: float
    lat: float
    lon: float
    side: float = 0.0


class Polyline:
    def __init__(self, points: Sequence[tuple[float, float]], projection: LocalProjection | None = None):
        arr = np.asarray(points, dtype=float).reshape(-1, 2)
        if len(arr) >= 2:
            keep = np.ones(len(arr), dtype=bool)
            keep[1:] = np.any(np.diff(arr, axis=0) != 0.0, axis=1)
            arr = arr[keep]
        if len(arr) < 2:
            raise ValueError("a polyline needs at least two distinct points")
        self.latlon = arr
        self.projection = projection or LocalProjection.around(arr[:, 0], arr[:, 1])
        self.xy = self.projection.forward(arr[:, 0], arr[:, 1])
        seg = np.diff(self.xy, axis=0)
        self._seg = seg
        self._seg_len = np.hypot(seg[:, 0], seg[:, 1])
        self.cumulative = np.concatenate([[0.0], np.cumsum(self._seg_len)])
        self._dense_tree: cKDTree | None = None

    @property
    def length_m(self) -> float:
        return float(self.cumulative[-1])

    def _project_all(self, lat: float, lon: float):
        p = self.projection.forward(lat, lon)
        rel = p - self.xy[:-1]
        denom = np.where(self._seg_len > 0, self._seg_len ** 2, 1.0)
        t = np.clip((rel * self._seg).sum(axis=1) / denom, 0.0, 1.0)
        foot = self.xy[:-1] + self._seg * t[:, None]
        lateral = np.hypot(*(foot - p).T)
        chainage = self.cumulative[:-1] + t * self._seg_len
        side = self._seg[:, 0] * rel[:, 1] - self._seg[:, 1] * rel[:, 0]
        return chainage, lateral, foot, side

    def project(
        self,
        lat: float,
        lon: float,
        near_chainage: float | None = None,
        max_lateral_m: float | None = None,
        min_chainage: float | None = None,
    ) -> Projection:
        chainage, lateral, foot, side = self._project_all(lat, lon)
        mask = np.ones(len(chainage), dtype=bool)
        if min_chainage is not None:
            mask &= chainage >= min_chainage
        if max_lateral_m is not None:
            mask &= lateral <= max_lateral_m
        if not mask.any():
            mask = np.ones(len(chainage), dtype=bool)
            if min_chainage is not None and (chainage >= min_chainage).any():
                mask = chainage >= min_chainage
        idx = np.flatnonzero(mask)
        if near_chainage is not None:
            best = idx[np.argmin(lateral[idx] + CHAINAGE_WEIGHT * np.abs(chainage[idx] - near_chainage))]
        else:
            best = idx[np.argmin(lateral[idx])]
        ll = self.projection.inverse(foot[best])
        signed = float(np.sign(side[best]) * lateral[best])
        return Projection(float(chainage[best]), float(lateral[best]), float(ll[0]), float(ll[1]), signed)

    def projections(self, lat: float, lon: float, max_lateral_m: float) -> list[Projection]:
        chainage, lateral, foot, side = self._project_all(lat, lon)
        ok = lateral <= max_lateral_m
        if not ok.any():
            return []
        idx = np.flatnonzero(ok)
        runs = np.split(idx, np.flatnonzero(np.diff(idx) > 1) + 1)
        out = []
        for run in runs:
            best = run[np.argmin(lateral[run])]
            ll = self.projection.inverse(foot[best])
            signed = float(np.sign(side[best]) * lateral[best])
            out.append(Projection(float(chainage[best]), float(lateral[best]), float(ll[0]), float(ll[1]), signed))
        merged: list[Projection] = []
        for p in sorted(out, key=lambda q: q.chainage_m):
            if merged and p.chainage_m - merged[-1].chainage_m < 2 * max_lateral_m:
                if p.lateral_m < merged[-1].lateral_m:
                    merged[-1] = p
                continue
            merged.append(p)
        return merged

    def point_at(self, chainage_m: float) -> tuple[float, float]:
        c = float(np.clip(chainage_m, 0.0, self.length_m))
        i = int(np.searchsorted(self.cumulative, c, side="right") - 1)
        i = min(max(i, 0), len(self._seg_len) - 1)
        t = 0.0 if self._seg_len[i] == 0 else (c - self.cumulative[i]) / self._seg_len[i]
        xy = self.xy[i] + self._seg[i] * t
        ll = self.projection.inverse(xy)
        return float(ll[0]), float(ll[1])

    def slice(self, start_m: float, end_m: float) -> "Polyline":
        start_m = float(np.clip(start_m, 0.0, self.length_m))
        end_m = float(np.clip(end_m, 0.0, self.length_m))
        if end_m - start_m < 1e-6:
            raise ValueError("empty polyline slice")
        inner = (self.cumulative > start_m) & (self.cumulative < end_m)
        pts = [self.point_at(start_m)] + [tuple(p) for p in self.latlon[inner]] + [self.point_at(end_m)]
        return Polyline(pts, self.projection)

    def resample(self, step_m: float) -> np.ndarray:
        n = max(int(np.ceil(self.length_m / step_m)), 1)
        chainages = np.linspace(0.0, self.length_m, n + 1)
        xs = np.interp(chainages, self.cumulative, self.xy[:, 0])
        ys = np.interp(chainages, self.cumulative, self.xy[:, 1])
        return self.projection.inverse(np.stack([xs, ys], axis=-1))

    def distance_to(self, lats, lons, step_m: float = 2.0) -> np.ndarray:
        if self._dense_tree is None or getattr(self, "_dense_step", None) != step_m:
            n = max(int(np.ceil(self.length_m / step_m)), 1)
            chainages = np.linspace(0.0, self.length_m, n + 1)
            xs = np.interp(chainages, self.cumulative, self.xy[:, 0])
            ys = np.interp(chainages, self.cumulative, self.xy[:, 1])
            self._dense_tree = cKDTree(np.stack([xs, ys], axis=-1))
            self._dense_step = step_m
        d, _ = self._dense_tree.query(self.projection.forward(lats, lons))
        return np.asarray(d, dtype=float)
