from __future__ import annotations

import logging
from dataclasses import dataclass

import numpy as np
import pandas as pd

from stopgetter.config import EvaluateConfig
from stopgetter.spatial import Polyline, haversine_m

log = logging.getLogger(__name__)

RouteKey = tuple[str, int]


@dataclass
class ShapeScore:
    coverage: float
    precision: float
    hausdorff_m: float
    p95_m: float
    matched: bool


def shape_score(truth: Polyline, generated: Polyline | None, cfg: EvaluateConfig) -> ShapeScore:
    if generated is None:
        return ShapeScore(0.0, 0.0, float("inf"), float("inf"), False)
    t = truth.resample(cfg.sample_step_m)
    g = generated.resample(cfg.sample_step_m)
    d_t = generated.distance_to(t[:, 0], t[:, 1])
    d_g = truth.distance_to(g[:, 0], g[:, 1])
    coverage = float(np.mean(d_t <= cfg.shape_tolerance_m))
    precision = float(np.mean(d_g <= cfg.shape_tolerance_m))
    hausdorff = float(max(d_t.max(), d_g.max()))
    p95 = float(np.percentile(np.concatenate([d_t, d_g]), 95))
    matched = coverage >= cfg.shape_match_threshold and precision >= cfg.shape_match_threshold
    return ShapeScore(coverage, precision, hausdorff, p95, matched)


def truth_chainages(shape: Polyline, lats, lons) -> list[float]:
    out = []
    last = 0.0
    for lat, lon in zip(lats, lons):
        p = shape.project(lat, lon, near_chainage=last, max_lateral_m=100.0, min_chainage=max(last - 30.0, 0.0))
        out.append(p.chainage_m)
        last = max(last, p.chainage_m)
    return out


def along_route_error(shape: Polyline, truth_chain: float, lat: float, lon: float, lateral_cap_m: float) -> tuple[float, float]:
    p = shape.project(lat, lon, near_chainage=truth_chain, max_lateral_m=lateral_cap_m)
    return abs(p.chainage_m - truth_chain), p.lateral_m


def truth_shape_lines(truth_shapes: pd.DataFrame) -> dict[RouteKey, Polyline]:
    out: dict[RouteKey, Polyline] = {}
    for (route, direction), g in truth_shapes.groupby(["route_id", "direction"]):
        g = g.sort_values("point_sequence")
        try:
            out[(str(route), int(direction))] = Polyline(list(zip(g["lat"], g["lon"])))
        except ValueError:
            log.warning("truth shape for %s/%s has fewer than two distinct points", route, direction)
    return out


def evaluate_routes(
    stops: pd.DataFrame,
    shapes: dict[RouteKey, Polyline | None],
    truth: pd.DataFrame,
    truth_shapes: pd.DataFrame,
    cfg: EvaluateConfig,
    dev_routes: list[str],
) -> tuple[pd.DataFrame, pd.DataFrame, dict]:
    truth_lines = truth_shape_lines(truth_shapes)
    dev = set(dev_routes)
    stop_rows = []
    route_rows = []
    for (route, direction), ts in truth.groupby(["route_id", "direction"]):
        key = (str(route), int(direction))
        line = truth_lines.get(key)
        ps = stops[(stops["route_id"] == key[0]) & (stops["direction"] == key[1])].set_index("stop_sequence")
        if line is None or ps.empty:
            continue
        ts = ts.sort_values("stop_sequence")
        score = shape_score(line, shapes.get(key), cfg)
        chains = truth_chainages(line, ts["lat"], ts["lon"])
        n_eval = n_correct = 0
        for (_, t), c in zip(ts.iterrows(), chains):
            seq = int(t["stop_sequence"])
            if seq not in ps.index:
                continue
            p = ps.loc[seq]
            n_eval += 1
            row = {
                "route_id": key[0],
                "direction": key[1],
                "stop_sequence": seq,
                "truth_name": t["stop_name"],
                "truth_lat": float(t["lat"]),
                "truth_lon": float(t["lon"]),
                "status": p["status"],
                "along_route_error_m": np.nan,
                "lateral_m": np.nan,
                "straight_error_m": np.nan,
                "correct": False,
            }
            if pd.notna(p["lat"]):
                err, lateral = along_route_error(line, c, float(p["lat"]), float(p["lon"]), cfg.lateral_cap_m)
                row["along_route_error_m"] = round(err, 1)
                row["lateral_m"] = round(lateral, 1)
                row["straight_error_m"] = round(float(haversine_m(t["lat"], t["lon"], p["lat"], p["lon"])), 1)
                row["correct"] = bool(err <= cfg.along_route_tolerance_m and lateral <= cfg.lateral_cap_m)
            n_correct += int(row["correct"])
            stop_rows.append(row)
        route_rows.append(
            {
                "route_id": key[0],
                "direction": key[1],
                "split": "dev" if key[0] in dev else "test",
                "stops_evaluated": n_eval,
                "stops_correct": n_correct,
                "stop_accuracy": round(n_correct / n_eval, 4) if n_eval else None,
                "shape_coverage": round(score.coverage, 4),
                "shape_precision": round(score.precision, 4),
                "shape_hausdorff_m": round(score.hausdorff_m, 1) if np.isfinite(score.hausdorff_m) else None,
                "shape_p95_m": round(score.p95_m, 1) if np.isfinite(score.p95_m) else None,
                "shape_matched": score.matched,
                "all_stops_correct": n_eval > 0 and n_correct == n_eval,
                "route_fully_correct": score.matched and n_eval > 0 and n_correct == n_eval,
            }
        )
    stops_df = pd.DataFrame(stop_rows)
    routes_df = pd.DataFrame(route_rows)
    if not routes_df.empty:
        routes_df = routes_df.sort_values(["route_id", "direction"]).reset_index(drop=True)
    summary = {"overall": aggregate(stops_df, routes_df)}
    for split in ("dev", "test"):
        part = routes_df[routes_df["split"] == split] if not routes_df.empty else routes_df
        if len(part):
            keys = set(zip(part["route_id"], part["direction"]))
            mask = [k in keys for k in zip(stops_df["route_id"], stops_df["direction"])]
            summary[split] = aggregate(stops_df[mask], part)
    if not stops_df.empty:
        summary["by_status"] = {
            str(k): {"count": int(v["count"]), "accuracy": round(float(v["mean"]), 4)}
            for k, v in stops_df.groupby("status")["correct"].agg(["count", "mean"]).iterrows()
        }
    summary["settings"] = {
        "along_route_tolerance_m": cfg.along_route_tolerance_m,
        "lateral_cap_m": cfg.lateral_cap_m,
        "shape_tolerance_m": cfg.shape_tolerance_m,
        "shape_match_threshold": cfg.shape_match_threshold,
    }
    return stops_df, routes_df, summary


def aggregate(stops: pd.DataFrame, routes: pd.DataFrame) -> dict:
    if routes.empty:
        return {}
    resolved = stops[stops["status"] != "unresolved"] if not stops.empty else stops
    return {
        "routes": int(len(routes)),
        "stops": int(len(stops)),
        "stop_accuracy": round(float(stops["correct"].mean()), 4) if len(stops) else None,
        "stops_unresolved": int((stops["status"] == "unresolved").sum()) if len(stops) else 0,
        "median_along_route_error_m": round(float(resolved["along_route_error_m"].median()), 1) if len(resolved) else None,
        "shape_matched_share": round(float(routes["shape_matched"].mean()), 4),
        "mean_shape_coverage": round(float(routes["shape_coverage"].mean()), 4),
        "mean_shape_precision": round(float(routes["shape_precision"].mean()), 4),
        "median_shape_hausdorff_m": round(float(pd.to_numeric(routes["shape_hausdorff_m"]).median()), 1),
        "routes_all_stops_correct_share": round(float(routes["all_stops_correct"].mean()), 4),
        "routes_fully_correct_share": round(float(routes["route_fully_correct"].mean()), 4),
        "routes_stop_accuracy_ge_90_share": round(float((pd.to_numeric(routes["stop_accuracy"]) >= 0.9).mean()), 4),
    }
