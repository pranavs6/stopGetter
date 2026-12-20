from __future__ import annotations

import argparse
import copy
import dataclasses
import json
import logging
import os
import shutil
import sys
import zipfile
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.spatial import cKDTree

from stopgetter.config import load_config
from stopgetter.spatial import LocalProjection, Polyline

log = logging.getLogger("tools.bods_archive")

ROOT = Path(__file__).resolve().parent.parent
ARCHIVE = ROOT / "tools" / ".cache" / "bods_archive"
LONDON_BBOX = (51.28, -0.52, 51.70, 0.34)
GPS_COLUMNS = ["route_id", "direction", "trip_id", "timestamp", "lat", "lon"]
SHARED_FILES = ["stops.csv", "refs.csv", "truth.csv", "truth_shapes.csv", "zones.geojson"]
INPUT_FILES = ["stops.csv", "refs.csv"]


@dataclass
class AssignConfig:
    near_m: float = 60.0
    max_off_s: float = 480.0
    max_gap_s: float = 600.0
    reversal_m: float = 150.0
    max_speed_kmh: float = 80.0
    min_coverage: float = 0.6
    min_points: int = 15
    dominance: float = 1.25
    overlap_share: float = 0.3
    sample_m: float = 10.0
    context_s: float = 600.0
    through_m: float = 1000.0


@dataclass
class Reference:
    route_id: str
    direction: int
    shape: Polyline
    tree: cKDTree
    chain: np.ndarray
    stop_chain: np.ndarray

    @property
    def key(self) -> tuple[str, int]:
        return (self.route_id, self.direction)


@dataclass
class Run:
    vehicle: str
    key: tuple[str, int]
    start: float
    end: float
    coverage: float
    n_points: int


def parse_snapshot(path: str, bbox: tuple[float, float, float, float] = LONDON_BBOX, max_age_s: float = 600.0) -> dict:
    from google.transit import gtfs_realtime_pb2

    feed = gtfs_realtime_pb2.FeedMessage()
    with zipfile.ZipFile(path) as z:
        feed.ParseFromString(z.read(z.namelist()[0]))
    now = feed.header.timestamp
    lat0, lon0, lat1, lon1 = bbox
    vehicles, routes, ts, lats, lons = [], [], [], [], []
    seen: Counter = Counter()
    for entity in feed.entity:
        v = entity.vehicle
        lat, lon = v.position.latitude, v.position.longitude
        if not (lat0 < lat < lat1 and lon0 < lon < lon1):
            continue
        vid = v.vehicle.id
        if not vid:
            continue
        seen[vid] += 1
        t = v.timestamp or now
        if t < now - max_age_s or t > now + 60:
            continue
        vehicles.append(vid)
        routes.append(v.trip.route_id)
        ts.append(t)
        lats.append(lat)
        lons.append(lon)
    return {
        "file": os.path.basename(path),
        "vehicle": vehicles,
        "rt_route": routes,
        "timestamp": ts,
        "lat": lats,
        "lon": lons,
        "duplicates": [k for k, c in seen.items() if c > 1],
    }


def parse_archive(folder: Path, workers: int = 6) -> pd.DataFrame:
    cache = folder / "parsed"
    cache.mkdir(exist_ok=True)
    manifest = cache / "files.txt"
    done = set(manifest.read_text().split()) if manifest.exists() else set()
    todo = sorted(p for p in folder.glob("*.zip") if p.name not in done)
    invalid = [p for p in todo if not zipfile.is_zipfile(p)]
    if invalid:
        log.warning("skipping %d files that are not valid zips; they are tried again on the next run", len(invalid))
        todo = [p for p in todo if p not in set(invalid)]
    if todo:
        log.info("parsing %d new snapshots (%d already parsed)", len(todo), len(done))
        frames, dups, ok = [], set(), []
        with ProcessPoolExecutor(max_workers=workers) as ex:
            for i, res in enumerate(ex.map(_safe_parse, [str(p) for p in todo], chunksize=4)):
                if res is None:
                    continue
                ok.append(res["file"])
                dups.update(res["duplicates"])
                frames.append(pd.DataFrame({k: res[k] for k in ("vehicle", "rt_route", "timestamp", "lat", "lon")}))
                if (i + 1) % 100 == 0:
                    log.info("parsed %d of %d", i + 1, len(todo))
        if frames:
            chunk = pd.concat(frames, ignore_index=True).drop_duplicates(["vehicle", "timestamp"])
            name = f"chunk-{ok[0][:-4]}-{len(ok)}.csv.gz"
            chunk.to_csv(cache / name, index=False)
            with open(cache / "duplicates.txt", "a") as fh:
                fh.write("\n".join(sorted(dups)) + "\n")
            with open(manifest, "a") as fh:
                fh.write("\n".join(ok) + "\n")
    return load_parsed(folder)


def load_parsed(folder: Path) -> pd.DataFrame:
    cache = folder / "parsed"
    parts = [pd.read_csv(p, dtype={"vehicle": str, "rt_route": str}) for p in sorted(cache.glob("chunk-*.csv.gz"))]
    if not parts:
        return pd.DataFrame(columns=["vehicle", "rt_route", "timestamp", "lat", "lon"])
    df = pd.concat(parts, ignore_index=True).drop_duplicates(["vehicle", "timestamp"])
    dup_file = cache / "duplicates.txt"
    dups = set(dup_file.read_text().split()) if dup_file.exists() else set()
    before = df["vehicle"].nunique()
    df = df[~df["vehicle"].isin(dups)]
    log.info("%d positions from %d vehicles; dropped %d vehicle ids shared by more than one bus", len(df), df["vehicle"].nunique(), before - df["vehicle"].nunique())
    df["rt_route"] = df["rt_route"].fillna("")
    return df.sort_values(["vehicle", "timestamp"]).reset_index(drop=True)


def _safe_parse(path: str) -> dict | None:
    try:
        return parse_snapshot(path)
    except Exception as exc:
        logging.getLogger("tools.bods_archive").warning("could not read %s: %s", os.path.basename(path), exc)
        return None


def build_references(input_dir: Path, work: Path, city_name: str = "london", config_path: Path = ROOT / "config.yaml") -> list[Reference]:
    from stopgetter.pipeline import run_city

    ingest = work / "ingest"
    ingest.mkdir(parents=True, exist_ok=True)
    for name in INPUT_FILES:
        src = input_dir / name
        if src.exists():
            shutil.copyfile(src, ingest / name)
    cfg = load_config(config_path)
    base = cfg.cities[city_name]
    settings = copy.deepcopy(base.settings)
    settings.gps.enabled = False
    city = dataclasses.replace(base, name="reference", ingest=ingest, generated_dir=work / "generated", settings=settings, dev_routes=[])
    run_city(city)
    return load_references(city.geojson_path)


def load_references(geojson: Path, sample_m: float = 10.0) -> list[Reference]:
    data = json.loads(geojson.read_text())
    lines = [f for f in data["features"] if f["properties"].get("feature_type") == "shape" and f.get("geometry")]
    if not lines:
        return []
    stops: dict[tuple[str, int], list[tuple[float, float]]] = {}
    for f in data["features"]:
        p = f["properties"]
        if p.get("feature_type") == "stop" and f.get("geometry"):
            lon, lat = f["geometry"]["coordinates"]
            stops.setdefault((str(p["route_id"]), int(p["direction"])), []).append((lat, lon))
    all_pts = np.array([c for f in lines for c in f["geometry"]["coordinates"]], dtype=float)
    projection = LocalProjection(float(all_pts[:, 1].mean()), float(all_pts[:, 0].mean()))
    refs = []
    for f in lines:
        key = (str(f["properties"]["route_id"]), int(f["properties"]["direction"]))
        coords = [(c[1], c[0]) for c in f["geometry"]["coordinates"]]
        shape = Polyline(coords, projection)
        n = max(int(np.ceil(shape.length_m / sample_m)), 1)
        chain = np.linspace(0.0, shape.length_m, n + 1)
        xy = np.stack([np.interp(chain, shape.cumulative, shape.xy[:, 0]), np.interp(chain, shape.cumulative, shape.xy[:, 1])], axis=-1)
        tree = cKDTree(xy)
        pts = np.array(stops.get(key, []), dtype=float).reshape(-1, 2)
        if len(pts):
            _, idx = tree.query(projection.forward(pts[:, 0], pts[:, 1]))
            stop_chain = np.sort(chain[idx])
        else:
            stop_chain = chain[:: max(1, len(chain) // 30)]
        refs.append(Reference(key[0], key[1], shape, tree, chain, stop_chain))
    return refs


def stop_coverage(stop_chain: np.ndarray, spans: list[tuple[float, float]], margin: float) -> float:
    if len(stop_chain) == 0 or not spans:
        return 0.0
    hit = np.zeros(len(stop_chain), dtype=bool)
    for a, b in spans:
        lo, hi = np.searchsorted(stop_chain, [a - margin, b + margin])
        hit[lo:hi] = True
    return float(hit.mean())


def find_runs(vehicle: str, ts: np.ndarray, xy: np.ndarray, ref: Reference, cfg: AssignConfig) -> list[Run]:
    hits = ref.tree.query_ball_point(xy, r=cfg.near_m)
    near = np.array([len(h) > 0 for h in hits])
    runs: list[Run] = []
    length = ref.shape.length_m
    max_speed = cfg.max_speed_kmh / 3.6
    start = None
    hi = 0.0
    last_t = last_c = 0.0
    count = 0
    spans: list[tuple[float, float]] = []

    def close():
        if start is not None and count >= cfg.min_points and length > 0:
            cov = stop_coverage(ref.stop_chain, spans, cfg.near_m)
            if cov >= cfg.min_coverage:
                runs.append(Run(vehicle, ref.key, float(ts[start]), float(last_t), float(cov), count))

    for i in range(len(ts)):
        if not near[i]:
            if start is not None and ts[i] - last_t > cfg.max_off_s:
                close()
                start = None
            continue
        options = ref.chain[hits[i]]
        if start is not None:
            ahead = options[options >= last_c - cfg.reversal_m]
            c = float(ahead.min()) if len(ahead) else float(options.max())
        else:
            c = float(options.min())
        if start is not None:
            dt = ts[i] - last_t
            if dt > cfg.max_gap_s or c < hi - cfg.reversal_m:
                close()
                start = None
        if start is None:
            start, hi, count, spans = i, c, 0, [(c, c)]
        else:
            step = c - last_c
            if 0 < step <= max_speed * max(ts[i] - last_t, 1.0) + cfg.reversal_m:
                spans.append((last_c, c))
            else:
                spans.append((c, c))
        count += 1
        hi = max(hi, c)
        last_t, last_c = float(ts[i]), c
    close()
    return runs


def resolve_runs(runs: list[Run], cfg: AssignConfig) -> tuple[list[Run], int]:
    runs = sorted(runs, key=lambda r: r.start)
    keep: list[Run] = []
    dropped = 0
    used = [False] * len(runs)
    for i, r in enumerate(runs):
        if used[i]:
            continue
        group = [i]
        end = r.end
        for j in range(i + 1, len(runs)):
            if used[j] or runs[j].start > end:
                continue
            q = runs[j]
            overlap = min(q.end, end) - max(q.start, r.start)
            shorter = min(q.end - q.start, r.end - r.start)
            if shorter > 0 and overlap / shorter > cfg.overlap_share:
                group.append(j)
                end = max(end, q.end)
        for j in group:
            used[j] = True
        members = sorted((runs[j] for j in group), key=lambda x: -(x.end - x.start))
        best = members[0]
        rivals = [m for m in members[1:] if m.key[0] != best.key[0] or m.key[1] != best.key[1]]
        if rivals and (best.end - best.start) < cfg.dominance * (rivals[0].end - rivals[0].start):
            dropped += len(members)
            continue
        keep.append(best)
        dropped += len(members) - 1
    return keep, dropped


def runs_through(run: Run, ts: np.ndarray, xy: np.ndarray, route_tree: cKDTree, cfg: AssignConfig) -> bool:
    before = (ts >= run.start - cfg.context_s) & (ts < run.start)
    after = (ts > run.end) & (ts <= run.end + cfg.context_s)
    for mask in (before, after):
        if mask.any():
            d, _ = route_tree.query(xy[mask])
            if float(d.max()) > cfg.through_m:
                return True
    return False


def assign_trips(
    positions: pd.DataFrame,
    references: list[Reference],
    cfg: AssignConfig,
    allowed: dict[str, set[str]] | None = None,
) -> tuple[list[tuple[Run, pd.DataFrame]], dict]:
    stats = {"vehicles": int(positions["vehicle"].nunique()), "candidate_runs": 0, "ambiguous_or_shadowed": 0, "through_running": 0}
    if not references:
        return [], stats
    projection = references[0].shape.projection
    union = cKDTree(np.vstack([r.tree.data for r in references]))
    by_route: dict[str, cKDTree] = {}
    for rid in {r.route_id for r in references}:
        by_route[rid] = cKDTree(np.vstack([r.tree.data for r in references if r.route_id == rid]))
    out = []
    for vehicle, g in positions.groupby("vehicle", sort=False):
        lat = g["lat"].to_numpy(dtype=float)
        lon = g["lon"].to_numpy(dtype=float)
        xy = projection.forward(lat, lon)
        d, _ = union.query(xy, distance_upper_bound=cfg.near_m)
        if np.isfinite(d).sum() < cfg.min_points:
            continue
        ts = g["timestamp"].to_numpy(dtype=float)
        options = references
        if allowed is not None:
            names = allowed.get(vehicle)
            options = [r for r in references if names is None or r.route_id.lower() in names]
        runs = []
        for ref in options:
            runs.extend(find_runs(vehicle, ts, xy, ref, cfg))
        stats["candidate_runs"] += len(runs)
        kept, dropped = resolve_runs(runs, cfg)
        stats["ambiguous_or_shadowed"] += dropped
        for run in kept:
            if runs_through(run, ts, xy, by_route[run.key[0]], cfg):
                stats["through_running"] += 1
                continue
            window = g[(g["timestamp"] >= run.start) & (g["timestamp"] <= run.end)]
            out.append((run, window))
    stats["assigned_trips"] = len(out)
    return out, stats


def to_gps(trips: list[tuple[Run, pd.DataFrame]], max_trips: int) -> tuple[pd.DataFrame, dict]:
    per_key: dict[tuple[str, int], list[tuple[Run, pd.DataFrame]]] = {}
    for run, window in trips:
        per_key.setdefault(run.key, []).append((run, window))
    rows = []
    summary = {}
    for key, items in sorted(per_key.items()):
        items.sort(key=lambda x: (-round(x[0].coverage, 2), -x[0].n_points, x[0].start))
        chosen = items[:max_trips]
        modal = [Counter(r for r in w["rt_route"] if r).most_common(1) for _, w in chosen]
        modal = [m[0][0] for m in modal if m]
        rt = Counter(modal)
        top = rt.most_common(1)[0] if rt else ("", 0)
        with_rt = len(modal)
        summary[f"{key[0]}/{key[1]}"] = {
            "trips_found": len(items),
            "trips_written": len(chosen),
            "median_coverage": round(float(np.median([r.coverage for r, _ in chosen])), 3),
            "median_points": int(np.median([len(w) for _, w in chosen])),
            "trips_with_feed_route_id": with_rt,
            "most_common_feed_route_id_share": round(top[1] / with_rt, 3) if with_rt else None,
        }
        for run, w in chosen:
            trip_id = f"{key[0]}-{key[1]}-{run.vehicle}-{int(run.start)}"
            rows.append(
                pd.DataFrame(
                    {
                        "route_id": key[0],
                        "direction": key[1],
                        "trip_id": trip_id,
                        "timestamp": w["timestamp"].astype(int).to_numpy(),
                        "lat": w["lat"].round(6).to_numpy(),
                        "lon": w["lon"].round(6).to_numpy(),
                    }
                )
            )
    gps = pd.concat(rows, ignore_index=True) if rows else pd.DataFrame(columns=GPS_COLUMNS)
    return gps[GPS_COLUMNS], summary


def live_positions() -> tuple[pd.DataFrame, dict[str, set[str]]]:
    from tools.bods import load_positions

    df = load_positions()
    if df.empty:
        return pd.DataFrame(columns=["vehicle", "rt_route", "timestamp", "lat", "lon"]), {}
    df = df.assign(vehicle="live-" + df["vehicle_ref"].astype(str), rt_route=df["line_name"].astype(str))
    allowed = {v: {str(x).lower() for x in g["line_name"].unique()} for v, g in df.groupby("vehicle")}
    return df[["vehicle", "rt_route", "timestamp", "lat", "lon"]], allowed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tools.bods_archive", description="Turn archived BODS GTFS-RT snapshots into gps.csv trips for the London lines.")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("parse", help="read the snapshot zips for one day and cache London positions")
    p.add_argument("--date", required=True, help="folder name under tools/.cache/bods_archive, for example 2026-12-16")
    p.add_argument("--workers", type=int, default=6)
    b = sub.add_parser("build", help="split positions into trips, assign them to route directions and write gps.csv")
    b.add_argument("--date", nargs="+", required=True)
    b.add_argument("--inputs", type=Path, default=ROOT / "ingest" / "london_synthetic", help="folder with the stops.csv and refs.csv the reference shapes are built from")
    b.add_argument("--out", type=Path, default=ROOT / "ingest" / "london" / "gps.csv")
    b.add_argument("--max-trips", type=int, default=40)
    b.add_argument("--min-coverage", type=float, default=AssignConfig.min_coverage)
    b.add_argument("--with-live", action="store_true", help="also use positions recorded by python -m tools.bods collect")
    b.add_argument("--workers", type=int, default=6)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s", datefmt="%H:%M:%S")
    if args.command == "parse":
        folder = ARCHIVE / args.date
        if not folder.exists():
            log.error("no folder %s", folder)
            return 1
        parse_archive(folder, args.workers)
        return 0
    cfg = AssignConfig(min_coverage=args.min_coverage)
    references = build_references(args.inputs, ARCHIVE / "reference")
    log.info("built %d reference shapes from %s without GPS or ground truth", len(references), args.inputs)
    trips = []
    stats: dict = {"days": {}}
    for day in args.date:
        positions = parse_archive(ARCHIVE / day, args.workers)
        found, s = assign_trips(positions, references, cfg)
        s["positions"] = int(len(positions))
        stats["days"][day] = s
        trips.extend(found)
        log.info("%s: %s", day, json.dumps(s))
    if args.with_live:
        positions, allowed = live_positions()
        found, s = assign_trips(positions, references, cfg, allowed)
        s["positions"] = int(len(positions))
        stats["live"] = s
        trips.extend(found)
        log.info("live: %s", json.dumps(s))
    gps, summary = to_gps(trips, args.max_trips)
    stats["route_directions"] = summary
    stats["trips_written"] = int(gps["trip_id"].nunique()) if len(gps) else 0
    args.out.parent.mkdir(parents=True, exist_ok=True)
    tmp = args.out.with_suffix(".csv.tmp")
    gps.to_csv(tmp, index=False)
    os.replace(tmp, args.out)
    if args.inputs.resolve() != args.out.parent.resolve():
        for name in SHARED_FILES:
            src = args.inputs / name
            if src.exists():
                shutil.copyfile(src, args.out.parent / name)
    (ARCHIVE / "build_stats.json").write_text(json.dumps(stats, indent=1))
    log.info("wrote %s: %d trips over %d route directions", args.out, stats["trips_written"], len(summary))
    return 0


if __name__ == "__main__":
    sys.exit(main())
