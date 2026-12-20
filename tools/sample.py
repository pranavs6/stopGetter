from __future__ import annotations

import hashlib
import logging
import math
import re
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd

from stopgetter.spatial import Polyline
from tools.tfl import TflRoute

log = logging.getLogger(__name__)

BASE_EPOCH = 1793606400

ABBREVIATE = {
    "road": "Rd",
    "street": "St",
    "station": "Stn",
    "avenue": "Ave",
    "lane": "Ln",
    "square": "Sq",
    "park": "Pk",
    "gardens": "Gdns",
    "crescent": "Cres",
    "green": "Grn",
    "hospital": "Hosp",
    "church": "Ch",
    "broadway": "Bdwy",
    "place": "Pl",
    "hill": "Hl",
    "corner": "Cnr",
    "centre": "Ctr",
    "market": "Mkt",
    "junction": "Jct",
    "house": "Hse",
    "terrace": "Terr",
    "close": "Cl",
    "library": "Lib",
    "court": "Ct",
}

GENERIC_TAIL = {
    "station", "road", "street", "lane", "avenue", "church", "library", "park", "hill", "broadway",
    "green", "gardens", "close", "way", "crescent", "square", "bus", "garage", "parade", "estate",
    "school", "hospital", "stn", "rd", "st", "north", "south", "east", "west", "high", "the",
}


@dataclass
class SampleConfig:
    seed: int = 42
    trips_per_route: int = 5
    gps_noise_m: float = 8.0
    noisy_trip_noise_m: float = 20.0
    sample_interval_s: tuple[float, float] = (10.0, 30.0)
    speed_kmh: tuple[float, float] = (12.0, 30.0)
    stop_dwell_probability: float = 0.7
    stop_dwell_s: tuple[float, float] = (15.0, 60.0)
    signal_stops_per_km: float = 0.8
    outlier_rate: float = 0.01
    mislabelled_trip_probability: float = 0.3
    name_noise_probability: float = 0.5
    stage_share: float = 0.35
    coord_missing_probability: float = 0.5
    coord_jitter_probability: float = 0.35
    coord_jitter_m: tuple[float, float] = (20.0, 200.0)
    placeholder_probability: float = 0.05
    route_drop_probability: float = 0.03
    reference_drop_probability: float = 0.06
    secondary_source_share: float = 0.6
    decoy_share: float = 0.1
    decoy_distance_m: tuple[float, float] = (2000.0, 12000.0)


@dataclass
class SampleFiles:
    stops: pd.DataFrame
    refs: pd.DataFrame
    gps: pd.DataFrame
    truth: pd.DataFrame
    truth_shapes: pd.DataFrame
    trip_kinds: pd.DataFrame = field(default_factory=pd.DataFrame)


def _ref_id(prefix: str, key: str) -> str:
    return prefix + hashlib.sha1(key.encode()).hexdigest()[:8]


def _offset(lat: float, lon: float, distance_m: float, bearing_rad: float) -> tuple[float, float]:
    dlat = distance_m * math.cos(bearing_rad) / 111_320.0
    dlon = distance_m * math.sin(bearing_rad) / (111_320.0 * math.cos(math.radians(lat)))
    return lat + dlat, lon + dlon


def _jitter(rng: np.random.Generator, lat: float, lon: float, sigma_m: float) -> tuple[float, float]:
    dx, dy = rng.normal(0.0, sigma_m, 2)
    return _offset(lat, lon, math.hypot(dx, dy), math.atan2(dx, dy))


def short_form(name: str) -> str | None:
    base = name.split(" / ")[0].strip()
    words = base.split()
    while len(words) > 1 and words[-1].lower() in GENERIC_TAIL:
        words = words[:-1]
    alias = " ".join(words)
    if alias == name or len(alias.replace(" ", "")) < 4:
        return None
    return alias


def abbreviate(name: str, rng: np.random.Generator, share: float = 1.0) -> str:
    out = []
    for w in name.split(" "):
        key = re.sub(r"[^a-z]", "", w.lower())
        if key in ABBREVIATE and rng.random() < share:
            out.append(ABBREVIATE[key])
        else:
            out.append(w)
    return " ".join(out)


def typo(name: str, rng: np.random.Generator) -> str:
    letters = [i for i, ch in enumerate(name) if ch.isalpha()]
    if len(letters) < 4:
        return name
    i = int(rng.choice(letters[1:]))
    kind = int(rng.integers(0, 4))
    if kind == 0 and i + 1 < len(name) and name[i + 1].isalpha():
        return name[:i] + name[i + 1] + name[i] + name[i + 2 :]
    if kind == 1:
        return name[:i] + name[i + 1 :]
    if kind == 2:
        return name[:i] + name[i] + name[i:]
    vowels = "aeiou"
    if name[i].lower() in vowels:
        repl = str(rng.choice([v for v in vowels if v != name[i].lower()]))
        return name[:i] + repl + name[i + 1 :]
    return name[:i] + name[i + 1 :]


def reorder(name: str, rng: np.random.Generator) -> str:
    if " / " in name:
        parts = name.split(" / ")
        return " / ".join(parts[1:] + parts[:1])
    words = name.split()
    if len(words) < 2:
        return name
    if rng.random() < 0.5:
        return " ".join(words[1:] + words[:1])
    i = int(rng.integers(0, len(words) - 1))
    words[i], words[i + 1] = words[i + 1], words[i]
    return " ".join(words)


def drop_word(name: str, rng: np.random.Generator) -> str:
    words = name.split()
    if len(words) < 3:
        return name
    i = int(rng.integers(0, len(words)))
    return " ".join(words[:i] + words[i + 1 :])


def restyle(name: str, rng: np.random.Generator) -> str:
    choice = int(rng.integers(0, 3))
    if choice == 0:
        return name.upper()
    if choice == 1:
        return name.lower()
    return name.replace("'", "").replace(".", "") + " "


def mess_name(name: str, rng: np.random.Generator) -> str:
    ops = [abbreviate, typo, reorder, drop_word, restyle]
    weights = np.array([0.3, 0.3, 0.15, 0.1, 0.15])
    n_ops = 1 if rng.random() < 0.7 else 2
    picks = rng.choice(len(ops), size=n_ops, replace=False, p=weights)
    for k in sorted(picks):
        name = ops[k](name, rng)
    return name


def project_stops(shape: Polyline, stops: list[dict]) -> list[float]:
    chain = []
    last = 0.0
    for s in stops:
        p = shape.project(s["lat"], s["lon"], near_chainage=last, max_lateral_m=100.0, min_chainage=max(last - 30.0, 0.0))
        chain.append(p.chainage_m)
        last = max(last, p.chainage_m)
    return chain


def simulate_trip(
    rng: np.random.Generator,
    shape: Polyline,
    stop_chain: list[float],
    cfg: SampleConfig,
    t0: int,
    noise_m: float,
    outlier_rate: float,
) -> pd.DataFrame:
    length = shape.length_m
    events: list[tuple[float, float]] = []
    for c in stop_chain:
        if rng.random() < cfg.stop_dwell_probability:
            events.append((c, float(rng.uniform(*cfg.stop_dwell_s))))
    n_signals = rng.poisson(cfg.signal_stops_per_km * length / 1000.0)
    for c in rng.uniform(0.0, length, n_signals):
        if rng.random() < 0.5:
            events.append((float(c), float(rng.uniform(10.0, 40.0))))
    events.sort()
    bounds = sorted(set([0.0, length] + list(np.arange(500.0, length, 500.0)) + [c for c, _ in events]))
    speeds = {}
    knots_c = [0.0]
    knots_t = [0.0]
    dwell_at = {}
    for c, d in events:
        dwell_at[c] = dwell_at.get(c, 0.0) + d
    t = 0.0
    for a, b in zip(bounds, bounds[1:]):
        block = int(a // 500.0)
        if block not in speeds:
            speeds[block] = float(rng.uniform(*cfg.speed_kmh)) / 3.6
        if a in dwell_at:
            t += dwell_at[a]
            knots_c.append(a)
            knots_t.append(t)
        t += (b - a) / speeds[block]
        knots_c.append(b)
        knots_t.append(t)
    knots_c = np.array(knots_c)
    knots_t = np.array(knots_t)
    times = [0.0]
    while times[-1] < knots_t[-1]:
        times.append(times[-1] + float(rng.uniform(*cfg.sample_interval_s)))
    times = np.array(times[:-1] + [knots_t[-1]])
    chain = np.interp(times, knots_t, knots_c)
    xs = np.interp(chain, shape.cumulative, shape.xy[:, 0]) + rng.normal(0.0, noise_m, len(chain))
    ys = np.interp(chain, shape.cumulative, shape.xy[:, 1]) + rng.normal(0.0, noise_m, len(chain))
    outliers = rng.random(len(chain)) < outlier_rate
    if outliers.any():
        dist = rng.uniform(200.0, 1000.0, outliers.sum())
        ang = rng.uniform(0.0, 2 * math.pi, outliers.sum())
        xs[outliers] += dist * np.sin(ang)
        ys[outliers] += dist * np.cos(ang)
    ll = shape.projection.inverse(np.stack([xs, ys], axis=-1))
    return pd.DataFrame(
        {"timestamp": (t0 + times).round().astype(int), "lat": ll[:, 0].round(6), "lon": ll[:, 1].round(6), "chainage": chain}
    )


def _stop_id(naptan: str) -> str:
    return "S" + hashlib.sha1(naptan.encode()).hexdigest()[:7].upper()


def build_sample(routes: list[TflRoute], sc: SampleConfig) -> SampleFiles:
    rng = np.random.default_rng(sc.seed)
    truth_rows, shape_rows = [], []
    unique: dict[str, dict] = {}
    shapes: dict[str, Polyline] = {}
    for r in routes:
        shapes[r.key] = Polyline(r.shape)
        for k, (lat, lon) in enumerate(r.shape, start=1):
            shape_rows.append({"route_id": r.line_id, "direction": r.direction_id, "point_sequence": k, "lat": lat, "lon": lon})
        for seq, st in enumerate(r.stops, start=1):
            truth_rows.append(
                {
                    "route_id": r.line_id,
                    "direction": r.direction_id,
                    "stop_sequence": seq,
                    "stop_id": _stop_id(st["naptan_id"]),
                    "naptan_id": st["naptan_id"],
                    "stop_name": st["name"],
                    "lat": st["lat"],
                    "lon": st["lon"],
                }
            )
            unique.setdefault(st["naptan_id"], st)
    names = sorted({st["name"] for st in unique.values()})
    dropped_names = {n for n in names if rng.random() < sc.reference_drop_probability}
    all_lat = np.array([st["lat"] for st in unique.values()])
    all_lon = np.array([st["lon"] for st in unique.values()])
    placeholder = (round(float(np.mean(all_lat)), 6), round(float(np.mean(all_lon)), 6))

    refs = []
    for naptan in sorted(unique):
        st = unique[naptan]
        if st["name"] in dropped_names:
            continue
        lat, lon = _jitter(rng, st["lat"], st["lon"], 4.0)
        refs.append({"ref_id": _ref_id("A", naptan), "name": st["name"], "lat": round(lat, 6), "lon": round(lon, 6), "source": "source_a", "parent_station": st.get("station_id", "")})
        if rng.random() < sc.secondary_source_share:
            lat, lon = _jitter(rng, st["lat"], st["lon"], 12.0)
            if rng.random() < 0.02:
                lat, lon = placeholder
            alt = abbreviate(st["name"], rng).upper().replace("'", "").replace(".", "")
            refs.append({"ref_id": _ref_id("B", naptan), "name": alt, "lat": round(lat, 6), "lon": round(lon, 6), "source": "source_b"})
    for name in names:
        if name in dropped_names or rng.random() >= sc.decoy_share:
            continue
        base = next(st for st in unique.values() if st["name"] == name)
        lat, lon = _offset(base["lat"], base["lon"], float(rng.uniform(*sc.decoy_distance_m)), float(rng.uniform(0, 2 * math.pi)))
        refs.append({"ref_id": _ref_id("D", name), "name": name, "lat": round(lat, 6), "lon": round(lon, 6), "source": "source_b"})
    aliases: dict[str, str] = {}
    for name in names:
        alias = short_form(name)
        if alias is None or rng.random() >= sc.stage_share:
            continue
        aliases[name] = alias
        members = [st for st in unique.values() if st["name"] == name]
        lat = float(np.mean([m["lat"] for m in members]))
        lon = float(np.mean([m["lon"] for m in members]))
        lat, lon = _jitter(rng, lat, lon, 15.0)
        refs.append({"ref_id": _ref_id("G", name), "name": alias, "lat": round(lat, 6), "lon": round(lon, 6), "source": "stage_list"})

    stop_rows = []
    gps_frames = []
    depot = _offset(placeholder[0], placeholder[1], 3000.0, 1.0)
    for idx, r in enumerate(routes):
        rr = np.random.default_rng([sc.seed, idx])
        n = len(r.stops)
        for seq, st in enumerate(r.stops, start=1):
            if 1 < seq < n and rr.random() < sc.route_drop_probability:
                continue
            name = st["name"]
            if rr.random() < sc.name_noise_probability:
                name = mess_name(name, rr)
            u = rr.random()
            if u < sc.coord_missing_probability:
                lat = lon = None
            elif u < sc.coord_missing_probability + sc.coord_jitter_probability:
                lat, lon = _offset(st["lat"], st["lon"], float(rr.uniform(*sc.coord_jitter_m)), float(rr.uniform(0, 2 * math.pi)))
            elif u < sc.coord_missing_probability + sc.coord_jitter_probability + sc.placeholder_probability:
                lat, lon = depot
            else:
                lat, lon = _jitter(rr, st["lat"], st["lon"], 3.0)
            stop_rows.append(
                {
                    "route_id": r.line_id,
                    "direction": r.direction_id,
                    "stop_sequence": seq,
                    "stop_id": _stop_id(st["naptan_id"]),
                    "stop_name": name,
                    "lat": None if lat is None else round(lat, 6),
                    "lon": None if lon is None else round(lon, 6),
                    "stage_name": aliases.get(st["name"], ""),
                    "parent_station": st.get("station_id", ""),
                }
            )
        gps_frames.extend(simulate_route_trips(rr, idx, r, routes, shapes, sc))
    gps = pd.concat(gps_frames, ignore_index=True)
    return SampleFiles(
        stops=pd.DataFrame(stop_rows),
        refs=pd.DataFrame(refs),
        gps=gps[["route_id", "direction", "trip_id", "timestamp", "lat", "lon"]],
        truth=pd.DataFrame(truth_rows),
        truth_shapes=pd.DataFrame(shape_rows),
        trip_kinds=gps.groupby("trip_id")["trip_kind"].first().reset_index(),
    )


def simulate_route_trips(
    rr: np.random.Generator,
    idx: int,
    route: TflRoute,
    routes: list[TflRoute],
    shapes: dict[str, Polyline],
    sc: SampleConfig,
) -> list[pd.DataFrame]:
    kinds = ["clean", "clean", "noisy", "partial", "gappy"]
    kinds = (kinds * (sc.trips_per_route // len(kinds) + 1))[: sc.trips_per_route]
    if sc.trips_per_route >= 3 and rr.random() < sc.mislabelled_trip_probability:
        kinds[1] = "mislabelled"
    frames = []
    for t, kind in enumerate(kinds):
        source = route
        if kind == "mislabelled":
            others = [o for o in routes if o.line_id != route.line_id]
            source = others[int(rr.integers(0, len(others)))]
        shape = shapes[source.key]
        chain = project_stops(shape, source.stops)
        t0 = BASE_EPOCH + idx * 86400 + t * 2400
        noise = sc.noisy_trip_noise_m if kind == "noisy" else sc.gps_noise_m
        rate = sc.outlier_rate * (3 if kind == "noisy" else 1)
        df = simulate_trip(rr, shape, chain, sc, t0, noise, rate)
        if kind == "partial":
            a = float(rr.uniform(0.1, 0.25)) * shape.length_m
            b = float(rr.uniform(0.7, 0.85)) * shape.length_m
            df = df[(df["chainage"] >= a) & (df["chainage"] <= b)]
        if kind == "gappy" and len(df) > 20:
            start = float(rr.uniform(df["timestamp"].iloc[5], df["timestamp"].iloc[-10]))
            df = df[(df["timestamp"] < start) | (df["timestamp"] > start + rr.uniform(180, 360))]
        if kind == "noisy" and rr.random() < 0.3:
            df = df.assign(lat=(df["lat"] * 1e6).round().astype("int64"), lon=(df["lon"] * 1e6).round().astype("int64"))
        trip_id = f"{route.line_id}-{route.direction_id}-t{t + 1}"
        df = df.drop(columns=["chainage"]).assign(route_id=route.line_id, direction=route.direction_id, trip_id=trip_id, trip_kind=kind)
        frames.append(df)
    return frames


def write_sample(files: SampleFiles, out_dir: Path, kinds_path: Path | None = None) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    files.stops.to_csv(out_dir / "stops.csv", index=False)
    files.refs.to_csv(out_dir / "refs.csv", index=False)
    files.gps.to_csv(out_dir / "gps.csv", index=False)
    files.truth.to_csv(out_dir / "truth.csv", index=False)
    files.truth_shapes.to_csv(out_dir / "truth_shapes.csv", index=False)
    if kinds_path is not None:
        kinds_path.parent.mkdir(parents=True, exist_ok=True)
        files.trip_kinds.to_csv(kinds_path, index=False)
    return {
        "routes": int(files.stops[["route_id", "direction"]].drop_duplicates().shape[0]),
        "stops": int(len(files.stops)),
        "refs": int(len(files.refs)),
        "gps_points": int(len(files.gps)),
        "gps_trips": int(files.gps["trip_id"].nunique()),
        "trip_kinds": {str(k): int(v) for k, v in files.trip_kinds["trip_kind"].value_counts().items()},
    }
