from __future__ import annotations

import logging
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone

import numpy as np
import pandas as pd

from stopgetter.config import CityConfig, Settings
from stopgetter.errors import OsrmError, OsrmUnavailable, StopGetterError
from stopgetter.evaluate import evaluate_routes
from stopgetter.gps import GpsResult, build_route_shape, infer_trip_direction
from stopgetter.inputs import CityInputs, load_city
from stopgetter.interpolate import fill_gaps, project_resolved
from stopgetter.names import NameNormaliser
from stopgetter.osrm import OsrmClient
from stopgetter.output import STATUSES, confidence, line_feature, point_feature, stop_feature, write_json_atomic
from stopgetter.resolve import (
    ReferencePool,
    StopRecord,
    build_pool_frame,
    choose_candidates,
    prepare_candidates,
    reject_detours,
    reject_out_of_order,
)
from stopgetter.search import shape_search
from stopgetter.spatial import Polyline
from stopgetter.stations import assign_stations

log = logging.getLogger(__name__)

RouteKey = tuple[str, int]


@dataclass
class RouteResult:
    key: RouteKey
    records: list[StopRecord]
    shape: Polyline | None
    shape_source: str
    gps: GpsResult | None = None
    error: str | None = None
    notes: list[str] = field(default_factory=list)


def make_normaliser(settings: Settings) -> NameNormaliser:
    return NameNormaliser(settings.names.abbreviations, settings.names.stopwords)


def build_records(key: RouteKey, rows: pd.DataFrame) -> list[StopRecord]:
    has_stage = "stage_name" in rows.columns
    records = []
    for r in rows.itertuples(index=False):
        has = pd.notna(r.lat) and pd.notna(r.lon)
        records.append(
            StopRecord(
                route_id=key[0],
                direction=key[1],
                sequence=int(r.stop_sequence),
                stop_id=str(r.stop_id),
                input_name=str(r.stop_name),
                stage_name=str(r.stage_name) if has_stage else "",
                hint_lat=float(r.lat) if has else None,
                hint_lon=float(r.lon) if has else None,
            )
        )
    return records


def assign_gps_directions(data: CityInputs, settings: Settings) -> dict[RouteKey, pd.DataFrame]:
    if data.gps is None or data.gps.empty or not settings.gps.enabled:
        return {}
    gps = data.gps
    if "direction" in gps.columns:
        return {(str(r), int(d)): g for (r, d), g in gps.groupby(["route_id", "direction"])}
    out: dict[RouteKey, list[pd.DataFrame]] = {}
    unassigned = 0
    for route, g in gps.groupby("route_id"):
        stops = data.stops[data.stops["route_id"] == route]
        by_dir = {int(d): s for d, s in stops.groupby("direction")}
        for _, trip in g.groupby("trip_id"):
            direction = infer_trip_direction(trip, by_dir, settings.gps)
            if direction is None:
                unassigned += 1
                continue
            out.setdefault((str(route), direction), []).append(trip)
    if unassigned:
        log.warning("%s: %d GPS trips could not be assigned a direction and were skipped", data.city, unassigned)
    return {k: pd.concat(v) for k, v in out.items()}


def resolve_route(
    key: RouteKey,
    rows: pd.DataFrame,
    traces: pd.DataFrame | None,
    pool: ReferencePool,
    client: OsrmClient,
    settings: Settings,
) -> RouteResult:
    gps: GpsResult | None = None
    if settings.gps.enabled and traces is not None and not traces.empty:
        gps = build_route_shape(client, f"{key[0]}/{key[1]}", traces, settings.gps)
    shape = gps.shape if gps is not None else None
    records = build_records(key, rows)
    for r in records:
        prepare_candidates(r, pool, settings.names, settings.resolve, shape)
    if shape is not None and settings.search.method == "shape":
        n = shape_search(records, shape, gps.evidence, client, settings.search, settings.resolve)
        if n:
            log.debug("route %s/%s: search skipped %d stops", key[0], key[1], n)
    else:
        choose_candidates(records, client, settings.resolve, settings.osrm.max_table_size)
        if shape is not None:
            n = reject_out_of_order(records, shape, settings.resolve)
            if n:
                log.debug("route %s/%s: rejected %d out-of-sequence matches", key[0], key[1], n)
        n = reject_detours(records, client, settings.resolve)
        if n:
            log.debug("route %s/%s: rejected %d matches that caused detours", key[0], key[1], n)
    fill_gaps(records, client, settings.interpolate, shape, gps.evidence if gps else None)
    final_shape, source = finalise_shape(records, shape, client)
    if final_shape is not None:
        resolved = [r for r in records if r.resolved]
        if resolved:
            offsets = final_shape.distance_to([r.lat for r in resolved], [r.lon for r in resolved])
            for r, d in zip(resolved, offsets):
                r.offset_from_shape_m = float(d)
    return RouteResult(key, records, final_shape, source, gps)


def finalise_shape(records: list[StopRecord], shape: Polyline | None, client: OsrmClient) -> tuple[Polyline | None, str]:
    resolved = [r for r in records if r.resolved]
    if shape is not None:
        chain = project_resolved(records, shape)
        if len(chain) >= 2:
            first, last = min(chain.values()), max(chain.values())
            if last - first > 1.0:
                return shape.slice(first, last), "gps"
        return shape, "gps"
    if len(resolved) < 2:
        return None, "none"
    points = [(r.lat, r.lon) for r in resolved]
    try:
        return Polyline(client.route(points).geometry), "stops_osrm"
    except OsrmUnavailable:
        raise
    except (OsrmError, ValueError) as exc:
        log.warning("could not route through resolved stops: %s", exc)
        return Polyline(points), "stops_straight"


def records_frame(results: list[RouteResult]) -> pd.DataFrame:
    rows = []
    for res in results:
        for r in res.records:
            c = r.chosen
            rows.append(
                {
                    "route_id": r.route_id,
                    "direction": r.direction,
                    "stop_sequence": r.sequence,
                    "stop_id": r.stop_id,
                    "stop_name": r.input_name,
                    "lat": r.lat if r.resolved else np.nan,
                    "lon": r.lon if r.resolved else np.nan,
                    "status": r.status if r.resolved else "unresolved",
                    "method": r.method,
                    "source": c.source if c else ("gps" if r.status == "dwell" else ""),
                    "matched_name": c.name if c else "",
                    "ref_id": c.ref_id if c else "",
                    "match_score": c.score if c else np.nan,
                    "n_candidates": r.n_candidates,
                    "offset_from_shape_m": r.offset_from_shape_m,
                    "note": "; ".join(r.notes),
                }
            )
    return pd.DataFrame(rows)


def run_city(city: CityConfig) -> dict:
    started = time.time()
    s = city.settings
    data = load_city(city)
    client = OsrmClient.from_config(s.osrm)
    client.ping()
    pool = ReferencePool(build_pool_frame(data.stops, data.refs), make_normaliser(s))
    gps_groups = assign_gps_directions(data, s)
    keys = data.route_keys()
    log.info(
        "%s: %d routes, %d stops, %d pool entries, GPS for %d routes",
        city.name,
        len(keys),
        len(data.stops),
        len(pool.pool),
        len(gps_groups),
    )
    grouped = {(str(r), int(d)): g for (r, d), g in data.stops.groupby(["route_id", "direction"])}

    def work(key: RouteKey) -> RouteResult:
        rows = grouped[key]
        try:
            return resolve_route(key, rows, gps_groups.get(key), pool, client, s)
        except OsrmUnavailable:
            raise
        except StopGetterError as exc:
            log.error("%s: route %s/%s failed: %s", city.name, key[0], key[1], exc)
            return RouteResult(key, build_records(key, rows), None, "none", error=str(exc))

    with ThreadPoolExecutor(max_workers=max(city.workers, 1)) as ex:
        results = list(ex.map(work, keys))

    frame = assign_stations(records_frame(results), data.stops, data.refs, make_normaliser(s), s.stations.cluster_m)
    shapes = {r.key: r.shape for r in results}
    evaluation = None
    errors = pd.DataFrame()
    route_eval = pd.DataFrame()
    if data.has_truth:
        errors, route_eval, evaluation = evaluate_routes(frame, shapes, data.truth, data.truth_shapes, s.evaluate, city.dev_routes)
    write_outputs(city, data, results, frame, errors, route_eval, evaluation, started)
    summary = {
        "city": city.name,
        "routes": len(keys),
        "stops": int(len(frame)),
        "status_counts": {k: int((frame["status"] == k).sum()) for k in STATUSES},
        "evaluation": evaluation["overall"] if evaluation else None,
        "geojson": str(city.geojson_path),
    }
    log.info("%s: done in %.1fs, %s", city.name, time.time() - started, summary["status_counts"])
    return summary


def write_outputs(
    city: CityConfig,
    data: CityInputs,
    results: list[RouteResult],
    frame: pd.DataFrame,
    errors: pd.DataFrame,
    route_eval: pd.DataFrame,
    evaluation: dict | None,
    started: float,
) -> None:
    s = city.settings
    err_index = {}
    if not errors.empty:
        err_index = {(r.route_id, int(r.direction), int(r.stop_sequence)): r for r in errors.itertuples(index=False)}
    features = []
    for row in frame.itertuples(index=False):
        props = {
            "route_id": row.route_id,
            "direction": int(row.direction),
            "stop_sequence": int(row.stop_sequence),
            "stop_id": row.stop_id,
            "stop_name": row.stop_name,
            "status": row.status,
            "confidence": confidence(row.status, row.match_score, row.offset_from_shape_m, s.resolve.gps_max_offset_m),
            "source": row.source,
            "method": row.method,
            "matched_name": row.matched_name,
            "ref_id": row.ref_id,
            "n_candidates": int(row.n_candidates),
            "offset_from_shape_m": round(row.offset_from_shape_m, 1) if np.isfinite(row.offset_from_shape_m) else None,
            "note": row.note,
            "parent_station": row.parent_station or None,
            "station_name": row.station_name or None,
            "station_source": row.station_source or None,
        }
        e = err_index.get((row.route_id, int(row.direction), int(row.stop_sequence)))
        if e is not None:
            props["along_route_error_m"] = e.along_route_error_m
            props["correct"] = bool(e.correct)
        features.append(stop_feature(props, None if pd.isna(row.lat) else float(row.lat), None if pd.isna(row.lon) else float(row.lon)))
    route_rows = []
    eval_index = {}
    if not route_eval.empty:
        eval_index = {(r["route_id"], int(r["direction"])): r for r in route_eval.to_dict("records")}
    for res in results:
        g = res.gps
        props = {
            "route_id": res.key[0],
            "direction": res.key[1],
            "shape_source": res.shape_source,
            "shape_score": round(g.agreement, 4) if g else None,
            "chosen_trip": g.chosen_trip if g else None,
            "trips_available": g.trips_available if g else 0,
            "trips_matched": g.trips_matched if g else 0,
            "trips_stitched": g.trips_stitched if g else 0,
            "match_confidence": round(g.confidence, 4) if g else None,
            "length_m": round(res.shape.length_m, 1) if res.shape is not None else None,
        }
        if res.shape is not None:
            features.append(line_feature(props, res.shape.latlon))
        for ev in g.evidence if g else []:
            features.append(
                point_feature(
                    "dwell",
                    {"route_id": res.key[0], "direction": res.key[1], "n_trips": ev.n_trips, "median_duration_s": round(ev.median_duration_s, 1)},
                    ev.lat,
                    ev.lon,
                )
            )
        sub = frame[(frame["route_id"] == res.key[0]) & (frame["direction"] == res.key[1])]
        row = {
            **props,
            "stops": int(len(sub)),
            "status_counts": {k: int((sub["status"] == k).sum()) for k in STATUSES},
            "error": res.error,
            "trip_scores": g.trip_scores if g else [],
        }
        row.update({k: v for k, v in eval_index.get(res.key, {}).items() if k not in ("route_id", "direction")})
        route_rows.append(row)
    collection = {
        "type": "FeatureCollection",
        "properties": {"city": city.name, "generator": "stopgetter", "generated_at": _now()},
        "features": features,
    }
    write_json_atomic(collection, city.geojson_path, indent=None)
    metrics = {
        "city": city.name,
        "generated_at": _now(),
        "elapsed_s": round(time.time() - started, 1),
        "osrm_url": s.osrm.url,
        "gps_enabled": s.gps.enabled,
        "inputs": {
            "stops": int(len(data.stops)),
            "routes": len(results),
            "gps_points": int(len(data.gps)) if data.gps is not None else 0,
            "gps_trips": int(data.gps["trip_id"].nunique()) if data.gps is not None else 0,
            "refs": int(len(data.refs)) if data.refs is not None else 0,
            "has_truth": data.has_truth,
            "issues": [str(i) for i in data.issues],
        },
        "status_counts": {k: int((frame["status"] == k).sum()) for k in STATUSES},
        "routes": route_rows,
        "evaluation": evaluation,
        "thresholds": thresholds(s),
    }
    write_json_atomic(metrics, city.metrics_path)


def thresholds(s: Settings) -> dict:
    return {
        "fuzzy_cutoff": s.names.fuzzy_cutoff,
        "centroid_window": s.resolve.centroid_window,
        "max_centroid_distance_m": s.resolve.max_centroid_distance_m,
        "gps_max_offset_m": s.resolve.gps_max_offset_m,
        "kerb_side": s.resolve.kerb_side,
        "detour_min_m": s.resolve.detour_min_m,
        "detour_factor": s.resolve.detour_factor,
        "dwell_eps_m": s.gps.dwell_eps_m,
        "dwell_min_samples": s.gps.dwell_min_samples,
        "dwell_min_duration_s": s.gps.dwell_min_duration_s,
        "match_radius_m": s.gps.match_radius_m,
        "along_route_tolerance_m": s.evaluate.along_route_tolerance_m,
        "lateral_cap_m": s.evaluate.lateral_cap_m,
        "shape_tolerance_m": s.evaluate.shape_tolerance_m,
        "shape_match_threshold": s.evaluate.shape_match_threshold,
    }


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _run_city_safe(city: CityConfig) -> dict:
    try:
        return run_city(city)
    except StopGetterError as exc:
        return {"city": city.name, "error": str(exc)}


def _init_worker(level: int) -> None:
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("urllib3").setLevel(logging.WARNING)


def run_cities(cities: list[CityConfig], processes: int | None = None, log_level: int = logging.INFO) -> list[dict]:
    if len(cities) == 1:
        return [_run_city_safe(cities[0])]
    with ProcessPoolExecutor(max_workers=processes or min(len(cities), 4), initializer=_init_worker, initargs=(log_level,)) as ex:
        return list(ex.map(_run_city_safe, cities))
