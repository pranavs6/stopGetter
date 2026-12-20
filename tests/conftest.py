from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from stopgetter import pipeline
from stopgetter.config import load_config
from stopgetter.errors import OsrmError
from stopgetter.osrm import MatchResult, RouteResult
from stopgetter.spatial import haversine_m

ROAD_FACTOR = 1.2


class FakeOsrm:
    def __init__(self):
        self.calls: dict[str, int] = {}

    def _count(self, name: str) -> None:
        self.calls[name] = self.calls.get(name, 0) + 1

    def ping(self) -> None:
        self._count("ping")

    def nearest_distance(self, point) -> float:
        self._count("nearest")
        return 0.0

    def table(self, sources, destinations) -> np.ndarray:
        self._count("table")
        return self._distances(sources, destinations)

    def _distances(self, sources, destinations) -> np.ndarray:
        s = np.asarray(sources, dtype=float).reshape(-1, 2)
        d = np.asarray(destinations, dtype=float).reshape(-1, 2)
        return ROAD_FACTOR * haversine_m(s[:, None, 0], s[:, None, 1], d[None, :, 0], d[None, :, 1])

    def matrix(self, points) -> np.ndarray:
        self._count("matrix")
        return self._distances(points, points)

    def route(self, points) -> RouteResult:
        self._count("route")
        if len(points) < 2:
            raise OsrmError("route needs at least two points")
        geometry = []
        for a, b in zip(points, points[1:]):
            for t in np.linspace(0.0, 1.0, 11)[:-1]:
                geometry.append((a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1])))
        geometry.append(tuple(points[-1]))
        dist = float(sum(haversine_m(a[0], a[1], b[0], b[1]) for a, b in zip(points, points[1:])))
        return RouteResult(dist, geometry)

    def match(self, points, timestamps=None, radius_m=None) -> MatchResult:
        self._count("match")
        snapped = [(round(lat, 4), lon) for lat, lon in points]
        return MatchResult([snapped], 0.9, len(points), len(points), 0.0)


ROAD_LAT = 51.5
START_LON = -0.1
STOP_SPACING_LON = 0.004
KERB_OFFSET_LAT = 0.00003

CITY_A_STOPS = [
    ("Alpha Road", "given"),
    ("Bravo Street", "ref"),
    ("Charlie Sq", "ref_abbrev"),
    ("Delta Lane", "none"),
    ("Echo Prak", "ref_typo"),
    ("Foxtrot Way", "given"),
]
CITY_A_TRUE_NAMES = ["Alpha Road", "Bravo Street", "Charlie Square", "Delta Lane", "Echo Park", "Foxtrot Way"]


def true_stop(k: int) -> tuple[float, float]:
    return ROAD_LAT + KERB_OFFSET_LAT, START_LON + k * STOP_SPACING_LON


def gps_trip(trip_id: str, start_ts: int, rng: np.random.Generator, n_stops: int = 6) -> list[dict]:
    rows = []
    ts = start_ts
    step_lon = STOP_SPACING_LON / 6
    for k in range(n_stops):
        lat, lon = ROAD_LAT, START_LON + k * STOP_SPACING_LON
        for _ in range(7):
            rows.append({"route_id": "A", "trip_id": trip_id, "timestamp": ts, "lat": lat + rng.normal(0, 0.00001), "lon": lon + rng.normal(0, 0.00001)})
            ts += 5
        if k == n_stops - 1:
            break
        for j in range(1, 6):
            rows.append({"route_id": "A", "trip_id": trip_id, "timestamp": ts, "lat": lat, "lon": lon + j * step_lon})
            ts += 5
    return rows


def write_city_a(folder: Path, with_gps: bool = True, with_truth: bool = True) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    stops, refs = [], []
    for k, (name, kind) in enumerate(CITY_A_STOPS):
        lat, lon = true_stop(k)
        given = kind == "given"
        stops.append({
            "route_id": "A", "direction": 0, "stop_sequence": k + 1, "stop_id": f"a{k + 1}",
            "stop_name": name, "lat": lat if given else "", "lon": lon if given else "",
        })
        if kind.startswith("ref"):
            refs.append({"ref_id": f"r{k + 1}", "name": CITY_A_TRUE_NAMES[k], "lat": lat, "lon": lon, "source": "atlas"})
    refs.append({"ref_id": "decoy", "name": "Bravo Street", "lat": ROAD_LAT + 0.06, "lon": -0.09, "source": "atlas"})
    pd.DataFrame(stops).to_csv(folder / "stops.csv", index=False)
    pd.DataFrame(refs).to_csv(folder / "refs.csv", index=False)
    if with_gps:
        rng = np.random.default_rng(7)
        rows = []
        for t in range(3):
            rows.extend(gps_trip(f"A-t{t}", 1_700_000_000 + t * 3600, rng))
        pd.DataFrame(rows).to_csv(folder / "gps.csv", index=False)
    if with_truth:
        truth = [
            {"route_id": "A", "direction": 0, "stop_sequence": k + 1, "stop_name": CITY_A_TRUE_NAMES[k], "lat": true_stop(k)[0], "lon": true_stop(k)[1]}
            for k in range(len(CITY_A_STOPS))
        ]
        pd.DataFrame(truth).to_csv(folder / "truth.csv", index=False)
        end_lon = START_LON + (len(CITY_A_STOPS) - 1) * STOP_SPACING_LON
        shape = [
            {"route_id": "A", "direction": 0, "point_sequence": i, "lat": ROAD_LAT, "lon": lon}
            for i, lon in enumerate(np.linspace(START_LON, end_lon, 21))
        ]
        pd.DataFrame(shape).to_csv(folder / "truth_shapes.csv", index=False)


def write_city_b(folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    names = ["Kings Cross", "Queens Gate", "Bishops Bridge", "Castle Hill"]
    lat0, lon0 = 51.6, -0.2
    stops, refs = [], []
    for direction in (0, 1):
        order = names if direction == 0 else list(reversed(names))
        for seq, name in enumerate(order, start=1):
            stops.append({"route_id": "X", "direction": direction, "stop_sequence": seq, "stop_id": "", "stop_name": name, "lat": "", "lon": ""})
    for k, name in enumerate(names):
        refs.append({"ref_id": f"b{k}", "name": name, "lat": lat0, "lon": lon0 + k * 0.005, "source": "atlas"})
    pd.DataFrame(stops).to_csv(folder / "stops.csv", index=False)
    pd.DataFrame(refs).to_csv(folder / "refs.csv", index=False)


CONFIG = """generated_dir: generated
workers: 1
names:
  abbreviations:
    sq: square
    st: street
    rd: road
cities:
  a: {ingest: ingest/a, osrm: "http://osrm.invalid", dev_routes: ["A"], note: "Synthetic test city."}
  b: {ingest: ingest/b, osrm: "http://osrm.invalid"}
"""


@pytest.fixture
def project(tmp_path: Path) -> Path:
    write_city_a(tmp_path / "ingest" / "a")
    write_city_b(tmp_path / "ingest" / "b")
    (tmp_path / "config.yaml").write_text(CONFIG)
    return tmp_path


@pytest.fixture
def cfg(project: Path):
    return load_config(project / "config.yaml")


@pytest.fixture
def fake_osrm(monkeypatch) -> FakeOsrm:
    fake = FakeOsrm()
    monkeypatch.setattr(pipeline.OsrmClient, "from_config", classmethod(lambda cls, c: fake))
    return fake


@pytest.fixture
def ran(cfg, fake_osrm):
    summaries = [pipeline.run_city(cfg.city(name)) for name in ("a", "b")]
    return cfg, summaries
