from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from stopgetter.errors import FetchError, OsrmNoResult
from stopgetter.osrm import OsrmClient
from stopgetter.spatial import Polyline

log = logging.getLogger(__name__)

DIRECTIONS = ("outbound", "inbound")


@dataclass
class TflSettings:
    cache_dir: Path
    candidate_lines: list[str]
    n_lines: int = 18
    api_base: str = "https://api.tfl.gov.uk"
    request_interval_s: float = 0.5
    max_off_network_m: float = 100.0


@dataclass
class TflRoute:
    line_id: str
    direction: str
    stops: list[dict]
    shape: list[tuple[float, float]]

    @property
    def direction_id(self) -> int:
        return 0 if self.direction == "outbound" else 1

    @property
    def key(self) -> str:
        return f"{self.line_id}/{self.direction_id}"


def _session() -> requests.Session:
    s = requests.Session()
    retry = Retry(total=3, backoff_factor=1.0, status_forcelist=(429, 500, 502, 503, 504), allowed_methods=("GET",))
    s.mount("https://", HTTPAdapter(max_retries=retry))
    s.headers["User-Agent"] = "stopgetter-evaluation/0.2"
    return s


def cache_path(cache_dir: Path, line_id: str, direction: str) -> Path:
    return cache_dir / f"{line_id}_{direction}.json"


def fetch_sequence(session: requests.Session, base: str, line_id: str, direction: str) -> dict:
    url = f"{base}/Line/{line_id}/Route/Sequence/{direction}"
    try:
        r = session.get(url, timeout=30)
    except requests.RequestException as exc:
        raise FetchError(f"request failed for {url}: {exc}") from exc
    if r.status_code != 200:
        raise FetchError(f"{url} returned HTTP {r.status_code}")
    try:
        return r.json()
    except ValueError as exc:
        raise FetchError(f"{url} did not return JSON") from exc


def load_or_fetch(cfg: TflSettings, session: requests.Session | None, line_id: str, direction: str) -> dict:
    path = cache_path(cfg.cache_dir, line_id, direction)
    if path.exists():
        with path.open() as fh:
            return json.load(fh)
    if session is None:
        raise FetchError(f"{path} is not cached and fetching is disabled")
    data = fetch_sequence(session, cfg.api_base, line_id, direction)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as fh:
        json.dump(data, fh)
    time.sleep(cfg.request_interval_s)
    return data


def parse_sequence(data: dict) -> TflRoute | None:
    line_id = str(data.get("lineId", ""))
    direction = str(data.get("direction", ""))
    ordered = data.get("orderedLineRoutes") or []
    line_strings = data.get("lineStrings") or []
    if len(ordered) != 1 or len(line_strings) != 1:
        return None
    by_id: dict[str, dict] = {}
    for seq in data.get("stopPointSequences") or []:
        for sp in seq.get("stopPoint") or []:
            by_id[sp["id"]] = sp
    stops = []
    for naptan in ordered[0].get("naptanIds") or []:
        sp = by_id.get(naptan)
        if sp is None:
            return None
        station = str(sp.get("topMostParentId") or sp.get("stationId") or "")
        stops.append({"naptan_id": naptan, "name": sp["name"], "lat": float(sp["lat"]), "lon": float(sp["lon"]), "station_id": station})
    raw = json.loads(line_strings[0])
    if not raw or not raw[0]:
        return None
    shape = [(float(lat), float(lon)) for lon, lat in raw[0]]
    if len(stops) < 10 or len(shape) < 10:
        return None
    return TflRoute(line_id, direction, stops, shape)


def off_network_m(route: TflRoute, client: OsrmClient, step_m: float = 200.0) -> float:
    worst = 0.0
    for lat, lon in Polyline(route.shape).resample(step_m):
        try:
            worst = max(worst, client.nearest_distance((float(lat), float(lon))))
        except OsrmNoResult:
            return float("inf")
    return worst


def fetch_london(
    cfg: TflSettings, offline: bool = False, client: OsrmClient | None = None, lines: list[str] | None = None
) -> list[TflRoute]:
    session = None if offline else _session()
    selected: list[TflRoute] = []
    for line_id in lines if lines is not None else cfg.candidate_lines:
        if len(selected) >= 2 * cfg.n_lines:
            break
        pair = []
        for direction in DIRECTIONS:
            try:
                data = load_or_fetch(cfg, session, line_id, direction)
            except FetchError as exc:
                log.warning("line %s %s: %s", line_id, direction, exc)
                pair = []
                break
            route = parse_sequence(data)
            if route is None:
                log.info("line %s %s skipped: branched or incomplete sequence", line_id, direction)
                pair = []
                break
            pair.append(route)
        if len(pair) == 2 and client is not None:
            worst = max(off_network_m(r, client) for r in pair)
            if worst > cfg.max_off_network_m:
                log.info("line %s skipped: shape leaves the road network extract (%.0f m from nearest road)", line_id, worst)
                pair = []
        if len(pair) == 2:
            selected.extend(pair)
            log.info("line %s: %d / %d stops", line_id, len(pair[0].stops), len(pair[1].stops))
    if len(selected) < 2 * cfg.n_lines:
        log.warning("only %d unbranched lines available out of %d requested", len(selected) // 2, cfg.n_lines)
    return selected
