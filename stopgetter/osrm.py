from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Sequence

import numpy as np
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from stopgetter.errors import OsrmError, OsrmNoResult, OsrmUnavailable

log = logging.getLogger(__name__)

LatLon = tuple[float, float]

_NO_RESULT_CODES = {"NoRoute", "NoSegment", "NoMatch", "NoTable", "NoTrips"}


@dataclass
class RouteResult:
    distance_m: float
    geometry: list[LatLon]


@dataclass
class MatchResult:
    parts: list[list[LatLon]]
    confidence: float
    matched_points: int
    input_points: int
    distance_m: float


def _coords(points: Sequence[LatLon]) -> str:
    return ";".join(f"{lon:.6f},{lat:.6f}" for lat, lon in points)


def _geometry(geojson: dict) -> list[LatLon]:
    return [(float(lat), float(lon)) for lon, lat in geojson["coordinates"]]


class OsrmClient:
    def __init__(
        self,
        url: str = "http://localhost:5050",
        profile: str = "driving",
        timeout_s: float = 30.0,
        retries: int = 3,
        backoff_s: float = 0.5,
        max_table_size: int = 100,
        session: requests.Session | None = None,
        approach: str = "unrestricted",
    ):
        self.url = url.rstrip("/")
        self.profile = profile
        self.timeout_s = timeout_s
        self.max_table_size = max_table_size
        self.approach = approach
        if session is None:
            session = requests.Session()
            retry = Retry(
                total=retries,
                connect=retries,
                read=retries,
                status=retries,
                backoff_factor=backoff_s,
                status_forcelist=(429, 500, 502, 503, 504),
                allowed_methods=("GET",),
                raise_on_status=False,
            )
            adapter = HTTPAdapter(max_retries=retry, pool_connections=8, pool_maxsize=16)
            session.mount("http://", adapter)
            session.mount("https://", adapter)
        self.session = session

    @classmethod
    def from_config(cls, cfg) -> "OsrmClient":
        return cls(
            url=cfg.url,
            profile=cfg.profile,
            timeout_s=cfg.timeout_s,
            retries=cfg.retries,
            backoff_s=cfg.backoff_s,
            max_table_size=cfg.max_table_size,
            approach=cfg.approach,
        )

    def _get(self, service: str, points: Sequence[LatLon], params: dict[str, str]) -> dict:
        url = f"{self.url}/{service}/v1/{self.profile}/{_coords(points)}"
        try:
            response = self.session.get(url, params=params, timeout=self.timeout_s)
        except requests.ConnectionError as exc:
            raise OsrmUnavailable(f"cannot reach OSRM at {self.url}: {exc}") from exc
        except requests.Timeout as exc:
            raise OsrmUnavailable(f"OSRM request timed out after {self.timeout_s}s") from exc
        try:
            body = response.json()
        except ValueError as exc:
            raise OsrmError(f"OSRM returned non-JSON response (HTTP {response.status_code})") from exc
        code = body.get("code")
        if code == "Ok":
            return body
        message = body.get("message", "")
        if code in _NO_RESULT_CODES:
            raise OsrmNoResult(f"{service}: {code} {message}".strip())
        raise OsrmError(f"{service} failed with HTTP {response.status_code}: {code} {message}".strip())

    def _table_params(self, params: dict[str, str], n: int) -> dict[str, str]:
        if self.approach == "curb":
            params = dict(params, approaches=";".join(["curb"] * n))
        return params

    def ping(self) -> None:
        self._get("nearest", [(51.5074, -0.1278)], {"number": "1"})

    def nearest_distance(self, point: LatLon) -> float:
        body = self._get("nearest", [point], {"number": "1"})
        return float(body["waypoints"][0]["distance"])

    def matrix(self, points: Sequence[LatLon]) -> np.ndarray:
        if len(points) > self.max_table_size:
            return self.table(points, points)
        result = np.full((len(points), len(points)), np.nan)
        if not points:
            return result
        try:
            body = self._get("table", points, self._table_params({"annotations": "distance"}, len(points)))
        except OsrmNoResult:
            return result
        return np.array([[np.nan if v is None else float(v) for v in row] for row in body["distances"]], dtype=float)

    def table(self, sources: Sequence[LatLon], destinations: Sequence[LatLon]) -> np.ndarray:
        result = np.full((len(sources), len(destinations)), np.nan)
        if not sources or not destinations:
            return result
        size = max(self.max_table_size, 1)
        for si in range(0, len(sources), size):
            src = list(sources[si : si + size])
            for di in range(0, len(destinations), size):
                dst = list(destinations[di : di + size])
                params = {
                    "sources": ";".join(str(i) for i in range(len(src))),
                    "destinations": ";".join(str(len(src) + i) for i in range(len(dst))),
                    "annotations": "distance",
                }
                try:
                    body = self._get("table", src + dst, self._table_params(params, len(src) + len(dst)))
                except OsrmNoResult:
                    continue
                block = np.array(
                    [[np.nan if v is None else float(v) for v in row] for row in body["distances"]],
                    dtype=float,
                )
                result[si : si + len(src), di : di + len(dst)] = block
        return result

    def route(self, points: Sequence[LatLon]) -> RouteResult:
        if len(points) < 2:
            raise OsrmError("route needs at least two points")
        body = self._get("route", points, {"overview": "full", "geometries": "geojson", "steps": "false"})
        route = body["routes"][0]
        return RouteResult(float(route["distance"]), _geometry(route["geometry"]))

    def match(
        self,
        points: Sequence[LatLon],
        timestamps: Sequence[int] | None = None,
        radius_m: float | None = None,
    ) -> MatchResult:
        if len(points) < 2:
            raise OsrmError("match needs at least two points")
        params = {"overview": "full", "geometries": "geojson", "gaps": "split", "tidy": "true"}
        if timestamps is not None:
            params["timestamps"] = ";".join(str(int(t)) for t in timestamps)
        if radius_m is not None:
            params["radiuses"] = ";".join(f"{radius_m:.1f}" for _ in points)
        body = self._get("match", points, params)
        parts: list[list[LatLon]] = []
        weighted = 0.0
        distance = 0.0
        for matching in body["matchings"]:
            part = _geometry(matching["geometry"])
            if len(part) >= 2:
                parts.append(part)
            distance += float(matching.get("distance", 0.0))
        counts: dict[int, int] = {}
        for tp in body.get("tracepoints", []):
            if tp is not None:
                counts[tp["matchings_index"]] = counts.get(tp["matchings_index"], 0) + 1
        matched = sum(counts.values())
        for idx, matching in enumerate(body["matchings"]):
            weighted += float(matching.get("confidence", 0.0)) * counts.get(idx, 0)
        confidence = weighted / matched if matched else 0.0
        if not parts:
            raise OsrmNoResult("match produced an empty geometry")
        return MatchResult(parts, confidence, matched, len(points), distance)
