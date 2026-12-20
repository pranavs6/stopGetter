from __future__ import annotations

import html
import json
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd

from stopgetter.config import CityConfig
from stopgetter.errors import InputDataError
from stopgetter.names import NameNormaliser
from stopgetter.output import STATUSES

STATUS_COLOURS = {
    "matched": "#00703c",
    "stage": "#1d70b8",
    "fuzzy": "#f47738",
    "dwell": "#28a197",
    "interpolated": "#912b88",
    "unresolved": "#d4351c",
}

STATUS_TAGS = {
    "matched": "govuk-tag--green",
    "stage": "govuk-tag--blue",
    "fuzzy": "govuk-tag--orange",
    "dwell": "govuk-tag--turquoise",
    "interpolated": "govuk-tag--purple",
    "unresolved": "govuk-tag--red",
}

RESULT_COLOURS = {
    "good": "#00703c",
    "partly wrong": "#f47738",
    "failed": "#d4351c",
    "not evaluated": "#505a5f",
}

RESULT_TAGS = {
    "good": "govuk-tag--green",
    "partly wrong": "govuk-tag--orange",
    "failed": "govuk-tag--red",
    "not evaluated": "govuk-tag--grey",
}

GOOD_STOP_SHARE = 0.9
FAILED_STOP_SHARE = 0.75

STATUS_TEXT = {
    "matched": "Exact name or stop id match",
    "stage": "Matched on stage name",
    "fuzzy": "Fuzzy name match",
    "dwell": "Placed at a GPS dwell cluster",
    "interpolated": "Placed along the route between neighbours",
    "unresolved": "No position",
}


def route_result(metrics: dict) -> str:
    acc = metrics.get("stop_accuracy")
    if acc is None:
        return "not evaluated"
    matched = bool(metrics.get("shape_matched"))
    if acc >= GOOD_STOP_SHARE and matched:
        return "good"
    if acc < FAILED_STOP_SHARE or (not matched and (metrics.get("shape_coverage") or 0) < 0.8):
        return "failed"
    return "partly wrong"


@dataclass
class RouteView:
    route_id: str
    direction: int
    metrics: dict
    reasons: list[tuple[str, int]] = field(default_factory=list)
    name: str = ""

    @property
    def key(self) -> str:
        return f"{self.route_id}/{self.direction}"

    @property
    def result(self) -> str:
        return route_result(self.metrics)

    @property
    def result_tag(self) -> str:
        return RESULT_TAGS[self.result]

    @property
    def slug(self) -> str:
        return f"{self.route_id}_{self.direction}"

    @property
    def label(self) -> str:
        return f"{self.route_id} / {self.direction}"

    def get(self, key: str, default=None):
        value = self.metrics.get(key, default)
        return default if value is None else value

    @property
    def reason_text(self) -> str:
        if not self.reasons:
            return "None"
        return "; ".join(f"{text} ({n})" for text, n in self.reasons)

    @property
    def main_reason(self) -> str:
        return self.reasons[0][0] if self.reasons else ""


@dataclass
class CityView:
    city: CityConfig
    metrics: dict
    stops: pd.DataFrame
    shapes: dict[tuple[str, int], list[list[float]]]
    dwells: pd.DataFrame
    inputs: pd.DataFrame | None
    truth: pd.DataFrame | None
    truth_shapes: pd.DataFrame | None
    routes: list[RouteView]
    zones: list[dict] = field(default_factory=list)
    stop_reasons: Counter = field(default_factory=Counter)
    stations: dict = field(default_factory=dict)
    cache: dict = field(default_factory=dict)

    @property
    def evaluation(self) -> dict | None:
        return self.metrics.get("evaluation")

    @property
    def overall(self) -> dict:
        ev = self.evaluation or {}
        return ev.get("overall") or {}

    @property
    def lines(self) -> int:
        return len({r.route_id for r in self.routes})

    def route(self, route_id: str, direction: int) -> RouteView | None:
        return next((r for r in self.routes if r.route_id == route_id and r.direction == direction), None)

    def worst(self, n: int = 5) -> list[RouteView]:
        if not self.evaluation:
            return []

        def key(r: RouteView):
            return (bool(r.get("route_fully_correct", False)), r.get("stop_accuracy", 1.0) + 0.25 * r.get("shape_coverage", 1.0), r.route_id, r.direction)

        return sorted(self.routes, key=key)[:n]


def stop_reason(row: pd.Series, normaliser: NameNormaliser, truth_name: str) -> str:
    note = str(row.get("note") or "")
    status = row["status"]
    if status == "unresolved":
        return "unresolved: no neighbour or shape to place it on"
    if status == "dwell":
        return "GPS dwell belonged to a different stop or a signal"
    if status == "interpolated":
        if "skipped by the search" in note:
            return "candidates did not fit the GPS shape, interpolated"
        if "out of sequence" in note:
            return "match out of sequence on the GPS shape, interpolated"
        if "detour" in note:
            return "match rejected for a road detour, interpolated"
        if "from GPS shape" in note:
            return "no candidate near the GPS shape, interpolated"
        return "no candidate found, interpolated"
    if row.get("source") == "given":
        return "given coordinate used, off by more than the tolerance"
    chosen = normaliser.normalise(row.get("matched_name"))
    if status in ("fuzzy", "stage") and chosen != normaliser.normalise(truth_name):
        return f"{status} match picked a different stop"
    return "same-name stop picked at the wrong position"


def _read_optional(path: Path) -> pd.DataFrame | None:
    if not path.exists():
        return None
    return pd.read_csv(path, dtype={"route_id": str, "stop_id": str})


def load_city_view(city: CityConfig) -> CityView:
    if not city.geojson_path.exists() or not city.metrics_path.exists():
        raise InputDataError(f"no output for {city.name}; run 'python -m stopgetter run --city {city.name}' first")
    with city.geojson_path.open() as fh:
        collection = json.load(fh)
    with city.metrics_path.open() as fh:
        metrics = json.load(fh)
    stop_rows, dwell_rows = [], []
    shapes: dict[tuple[str, int], list[list[float]]] = {}
    for f in collection["features"]:
        p = f["properties"]
        kind = p.get("feature_type")
        geom = f.get("geometry")
        if kind == "stop":
            lon, lat = (geom["coordinates"] if geom else (None, None))
            stop_rows.append({**p, "lat": lat, "lon": lon})
        elif kind == "shape" and geom:
            shapes[(str(p["route_id"]), int(p["direction"]))] = [[c[1], c[0]] for c in geom["coordinates"]]
        elif kind == "dwell" and geom:
            dwell_rows.append({**p, "lat": geom["coordinates"][1], "lon": geom["coordinates"][0]})
    stops = pd.DataFrame(stop_rows)
    if not stops.empty:
        stops["route_id"] = stops["route_id"].astype(str)
        for col in ("parent_station", "station_name", "station_source", "matched_name", "note", "source", "method"):
            if col not in stops.columns:
                stops[col] = ""
            stops[col] = stops[col].fillna("").astype(str)
    truth = _read_optional(city.ingest / "truth.csv")
    truth_shapes = _read_optional(city.ingest / "truth_shapes.csv")
    inputs = _read_optional(city.ingest / "stops.csv")
    s = city.settings
    normaliser = NameNormaliser(s.names.abbreviations, s.names.stopwords)
    truth_names = {}
    if truth is not None:
        truth_names = {(str(r.route_id), int(r.direction), int(r.stop_sequence)): r.stop_name for r in truth.itertuples()}
    names = {}
    if not stops.empty:
        for (rid, d), g in stops.sort_values("stop_sequence").groupby(["route_id", "direction"]):
            label = g["matched_name"].fillna("").astype(str)
            label = label.where(label.str.strip() != "", g["station_name"].astype(str))
            label = label.where(label.str.strip() != "", g["stop_name"].astype(str))
            names[(str(rid), int(d))] = f"{' '.join(str(label.iloc[0]).split())} to {' '.join(str(label.iloc[-1]).split())}"
    routes = []
    city_reasons: Counter = Counter()
    for m in metrics.get("routes", []):
        key = (str(m["route_id"]), int(m["direction"]))
        reasons: Counter = Counter()
        if "correct" in stops.columns:
            sub = stops[(stops["route_id"] == key[0]) & (stops["direction"] == key[1]) & (stops["correct"] == False)]
            for _, row in sub.iterrows():
                reasons[stop_reason(row, normaliser, truth_names.get((key[0], key[1], int(row["stop_sequence"])), ""))] += 1
        if m.get("shape_matched") is False:
            reasons[f"shape differs from truth (coverage {m['shape_coverage']:.0%}, precision {m['shape_precision']:.0%})"] = 1
        city_reasons.update({k: v for k, v in reasons.items() if not k.startswith("shape differs")})
        routes.append(RouteView(key[0], key[1], m, reasons.most_common(3), names.get(key, "")))
    routes.sort(key=lambda r: (_natural(r.route_id), r.direction))
    zones = load_zones(city.ingest / "zones.geojson")
    view = CityView(city, metrics, stops, shapes, pd.DataFrame(dwell_rows), inputs, truth, truth_shapes, routes, zones, city_reasons)
    view.stations = build_stations(view)
    return view


def load_zones(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open() as fh:
        data = json.load(fh)
    zones = []
    for i, f in enumerate(data.get("features", [])):
        geom = f.get("geometry") or {}
        if geom.get("type") not in ("Polygon", "MultiPolygon"):
            continue
        props = f.get("properties") or {}
        zone_id = str(props.get("zone_id") or props.get("id") or i)
        rings = polygon_rings(geom)
        pts = np.concatenate(rings) if rings else np.zeros((0, 2))
        bbox = [float(pts[:, 0].min()), float(pts[:, 1].min()), float(pts[:, 0].max()), float(pts[:, 1].max())] if len(pts) else None
        zones.append({"zone_id": zone_id, "name": str(props.get("name") or zone_id), "geometry": geom, "rings": rings, "bbox": bbox})
    zones.sort(key=lambda z: z["name"])
    return zones


def polygon_rings(geometry: dict) -> list[np.ndarray]:
    if geometry["type"] == "Polygon":
        polys = [geometry["coordinates"]]
    else:
        polys = geometry["coordinates"]
    return [np.asarray(ring, dtype=float)[:, :2] for poly in polys for ring in poly if len(ring) >= 3]


def points_in_rings(lons: np.ndarray, lats: np.ndarray, rings: list[np.ndarray]) -> np.ndarray:
    inside = np.zeros(len(lons), dtype=bool)
    for ring in rings:
        x1, y1 = ring[:, 0], ring[:, 1]
        x2, y2 = np.roll(x1, -1), np.roll(y1, -1)
        px, py = lons[:, None], lats[:, None]
        crosses = (y1 > py) != (y2 > py)
        with np.errstate(divide="ignore", invalid="ignore"):
            xint = x1 + (py - y1) * (x2 - x1) / (y2 - y1)
        hit = crosses & (px < xint)
        inside ^= (hit.sum(axis=1) % 2).astype(bool)
    return inside


def _natural(value: str):
    digits = "".join(ch for ch in value if ch.isdigit())
    return (0, int(digits), value) if digits and value.isdigit() else (1, 0, value)


def route_detail(view: CityView, route_id: str, direction: int) -> dict:
    sel = view.stops[(view.stops["route_id"] == route_id) & (view.stops["direction"] == direction)].sort_values("stop_sequence")
    truth_rows = pd.DataFrame()
    if view.truth is not None:
        truth_rows = view.truth[(view.truth["route_id"] == route_id) & (view.truth["direction"] == direction)].sort_values("stop_sequence")
    truth_by_seq = {int(t.stop_sequence): t for t in truth_rows.itertuples()}
    stops = []
    for r in sel.itertuples():
        t = truth_by_seq.get(int(r.stop_sequence))
        err = getattr(r, "along_route_error_m", None)
        correct = getattr(r, "correct", None)
        stops.append(
            {
                "sequence": int(r.stop_sequence),
                "stop_id": r.stop_id,
                "name": r.stop_name,
                "matched_name": r.matched_name or "",
                "truth_name": t.stop_name if t is not None else "",
                "status": r.status,
                "source": r.source or "",
                "method": r.method or "",
                "confidence": float(r.confidence) if r.confidence is not None else None,
                "lat": None if r.lat is None or pd.isna(r.lat) else float(r.lat),
                "lon": None if r.lon is None or pd.isna(r.lon) else float(r.lon),
                "truth_lat": float(t.lat) if t is not None else None,
                "truth_lon": float(t.lon) if t is not None else None,
                "along_error_m": None if err is None or pd.isna(err) else float(err),
                "correct": None if correct is None or (isinstance(correct, float) and np.isnan(correct)) else bool(correct),
                "note": r.note or "",
                "station_id": getattr(r, "parent_station", "") or "",
                "station_name": getattr(r, "station_name", "") or "",
            }
        )
    inputs = []
    if view.inputs is not None:
        rows = view.inputs[(view.inputs["route_id"] == route_id) & (view.inputs["direction"] == direction)]
        for i in rows.itertuples():
            lat = pd.to_numeric(i.lat, errors="coerce")
            lon = pd.to_numeric(i.lon, errors="coerce")
            if pd.notna(lat) and pd.notna(lon) and abs(lat) <= 90 and abs(lon) <= 180 and lat != 0:
                inputs.append({"sequence": int(i.stop_sequence), "name": i.stop_name, "lat": float(lat), "lon": float(lon)})
    truth_shape = []
    if view.truth_shapes is not None:
        ts = view.truth_shapes[(view.truth_shapes["route_id"] == route_id) & (view.truth_shapes["direction"] == direction)]
        truth_shape = [[float(a), float(b)] for a, b in ts.sort_values("point_sequence")[["lat", "lon"]].itertuples(index=False)]
    dwells = []
    if not view.dwells.empty:
        d = view.dwells[(view.dwells["route_id"].astype(str) == route_id) & (view.dwells["direction"] == direction)]
        dwells = [{"lat": float(x.lat), "lon": float(x.lon), "n_trips": int(x.n_trips)} for x in d.itertuples()]
    return {
        "route_id": route_id,
        "direction": direction,
        "stops": stops,
        "truth_stops": [{"sequence": int(t.stop_sequence), "name": t.stop_name, "lat": float(t.lat), "lon": float(t.lon)} for t in truth_rows.itertuples()],
        "input_stops": inputs,
        "truth_shape": truth_shape,
        "generated_shape": view.shapes.get((route_id, direction), []),
        "dwells": dwells,
        "colours": STATUS_COLOURS,
    }


def stop_label(stop: dict) -> str:
    return str(stop.get("station_name") or stop.get("matched_name") or stop.get("name") or "")


def route_svg(detail: dict, width: float = 640.0, height: float = 360.0, pad: float = 14.0) -> str:
    pts = list(detail["truth_shape"]) + list(detail["generated_shape"])
    pts += [[s["lat"], s["lon"]] for s in detail["stops"] if s["lat"] is not None]
    pts += [[s["lat"], s["lon"]] for s in detail["truth_stops"]]
    if not pts:
        return ""
    arr = np.array(pts, dtype=float)
    kx = float(np.cos(np.radians(arr[:, 0].mean())))
    xs, ys = arr[:, 1] * kx, arr[:, 0]
    minx, maxx, miny, maxy = xs.min(), xs.max(), ys.min(), ys.max()
    w, h = max(maxx - minx, 1e-9), max(maxy - miny, 1e-9)
    scale = min((width - 2 * pad) / w, (height - 2 * pad) / h)
    offx = (width - w * scale) / 2
    offy = (height - h * scale) / 2

    def xy(lat: float, lon: float) -> tuple[float, float]:
        return offx + (lon * kx - minx) * scale, height - (offy + (lat - miny) * scale)

    def points(coords) -> str:
        return " ".join("%.1f,%.1f" % xy(a, b) for a, b in coords)

    out = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width:.0f} {height:.0f}" class="sg-svgmap" role="img" aria-label="Map of route {detail["route_id"]} direction {detail["direction"]}">']
    out.append(f'<rect width="{width:.0f}" height="{height:.0f}" fill="#ffffff" stroke="#b1b4b6"/>')
    if detail["truth_shape"]:
        out.append(f'<polyline points="{points(detail["truth_shape"])}" fill="none" stroke="#0b0c0c" stroke-opacity="0.22" stroke-width="5" stroke-linejoin="round"/>')
    if detail["generated_shape"]:
        out.append(f'<polyline points="{points(detail["generated_shape"])}" fill="none" stroke="#1d70b8" stroke-width="1.6" stroke-linejoin="round"/>')
        out.extend(svg_arrows([xy(a, b) for a, b in detail["generated_shape"]], "#1d70b8", spacing=70.0, size=6.0, width=1.6))
    for s in detail["stops"]:
        if s["lat"] is not None and s["truth_lat"] is not None and s["correct"] is False:
            x1, y1 = xy(s["lat"], s["lon"])
            x2, y2 = xy(s["truth_lat"], s["truth_lon"])
            out.append(f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" stroke="#d4351c" stroke-width="1.4"/>')
    for t in detail["truth_stops"]:
        x, y = xy(t["lat"], t["lon"])
        out.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3.4" fill="none" stroke="#0b0c0c" stroke-width="1"/>')
    for s in detail["stops"]:
        if s["lat"] is None:
            continue
        x, y = xy(s["lat"], s["lon"])
        out.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="2.3" fill="{STATUS_COLOURS.get(s["status"], "#505a5f")}"/>')
    placed = [s for s in detail["stops"] if s["lat"] is not None]
    if placed:
        x, y = xy(placed[0]["lat"], placed[0]["lon"])
        out.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="5" fill="#ffffff" stroke="#0b0c0c" stroke-width="2.2"/>')
        x, y = xy(placed[-1]["lat"], placed[-1]["lon"])
        out.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="5" fill="#0b0c0c" stroke="#ffffff" stroke-width="1.5"/>')
        ends = [("Start", placed[0])] + ([("End", placed[-1])] if len(placed) > 1 else [])
        for tag, s in ends:
            x, y = xy(s["lat"], s["lon"])
            name = html.escape(stop_label(s))
            anchor, dx = ("end", -12) if x > width * 0.6 else ("start", 12)
            dy = 20 if y < 28 else -11
            out.append(
                f'<text x="{x + dx:.1f}" y="{y + dy:.1f}" text-anchor="{anchor}" font-family="Arial, sans-serif" font-size="12" '
                f'fill="#0b0c0c" stroke="#ffffff" stroke-width="5" stroke-linejoin="round" paint-order="stroke"><tspan font-weight="bold">{tag}:</tspan> {name}</text>'
            )
    out.append("</svg>")
    return "".join(out)


def status_rows(counts: dict) -> list[dict]:
    return [{"status": s, "count": int(counts.get(s, 0)), "tag": STATUS_TAGS[s], "text": STATUS_TEXT[s]} for s in STATUSES]


def _num(value):
    if value is None:
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return None if np.isnan(v) else v


def _bool(value):
    if value is None or (isinstance(value, float) and np.isnan(value)):
        return None
    return bool(value)


def selection(
    view: CityView,
    route: str | None = None,
    zone: str | None = None,
    bbox: list[float] | None = None,
    stop: str | None = None,
    station: str | None = None,
) -> dict | None:
    st = view.stops
    if st.empty:
        mask = np.zeros(0, dtype=bool)
    else:
        mask = np.ones(len(st), dtype=bool)
    has_pos = st["lat"].notna().to_numpy() if not st.empty else mask
    lons = pd.to_numeric(st.get("lon"), errors="coerce").to_numpy(dtype=float) if not st.empty else np.zeros(0)
    lats = pd.to_numeric(st.get("lat"), errors="coerce").to_numpy(dtype=float) if not st.empty else np.zeros(0)
    kind, title = "city", f"{view.city.name.replace('_', ' ').title()}: all routes"
    if route:
        try:
            rid, d = route.rsplit("/", 1)
            r = view.route(rid, int(d))
        except ValueError:
            r = None
        if r is None:
            return None
        mask = ((st["route_id"] == r.route_id) & (st["direction"] == r.direction)).to_numpy()
        kind, title = "route", f"Route {r.route_id} direction {r.direction}" + (f": {r.name}" if r.name else "")
    elif zone:
        z = next((z for z in view.zones if z["zone_id"] == zone), None)
        if z is None:
            return None
        mask = has_pos & points_in_rings(np.nan_to_num(lons), np.nan_to_num(lats), z["rings"])
        kind, title = "zone", z["name"]
    elif bbox:
        w, s, e, n = bbox
        mask = has_pos & (lons >= w) & (lons <= e) & (lats >= s) & (lats <= n)
        kind, title = "box", "Selected area"
    elif station:
        info = view.stations.get(station)
        if info is None:
            return None
        mask = (st["parent_station"].astype(str) == station).to_numpy()
        kind, title = "station", f"Station: {info['name']}"
    elif stop:
        target = stop.strip().lower()
        names = st["stop_name"].astype(str).str.strip().str.lower()
        matched = st["matched_name"].fillna("").astype(str).str.strip().str.lower() if "matched_name" in st else names
        mask = ((names == target) | (matched == target)).to_numpy()
        kind, title = "stop", f"Stops named {stop.strip()}"
    sub = st[mask] if len(st) else st
    keys = sorted({(str(a), int(b)) for a, b in sub[["route_id", "direction"]].itertuples(index=False)}) if len(sub) else []
    routes = [view.route(a, b) for a, b in keys]
    routes = [r for r in routes if r is not None]
    routes.sort(key=lambda r: (_natural(r.route_id), r.direction))
    evaluated = "correct" in sub.columns and sub["correct"].notna().any() if len(sub) else False
    out = {
        "kind": kind,
        "title": title,
        "stops": int(len(sub)),
        "routes": len(routes),
        "stop_accuracy": None,
        "stops_correct": None,
        "shape_matched_share": None,
        "status_counts": {s: int((sub["status"] == s).sum()) if len(sub) else 0 for s in STATUSES},
        "worst_stops": [],
        "route_list": [
            {
                "key": r.key,
                "route_id": r.route_id,
                "direction": r.direction,
                "name": r.name,
                "result": r.result,
                "stop_accuracy": _num(r.metrics.get("stop_accuracy")),
            }
            for r in routes
        ],
    }
    if kind == "station":
        info = view.stations[station]
        out["station"] = {"id": station, "name": info["name"], "source": info["source"]}
    if evaluated:
        ev = sub[sub["correct"].notna()]
        out["stops_correct"] = int(ev["correct"].astype(bool).sum())
        out["stop_accuracy"] = round(float(ev["correct"].astype(bool).mean()), 4)
        shaped = [r for r in routes if r.metrics.get("shape_matched") is not None]
        if shaped:
            out["shape_matched_share"] = round(float(np.mean([bool(r.metrics["shape_matched"]) for r in shaped])), 4)
        worst = ev[~ev["correct"].astype(bool)].sort_values("along_route_error_m", ascending=False).head(8)
        out["worst_stops"] = [
            {
                "route_key": f"{w.route_id}/{int(w.direction)}",
                "route_id": str(w.route_id),
                "direction": int(w.direction),
                "sequence": int(w.stop_sequence),
                "name": str(w.stop_name),
                "status": str(w.status),
                "error_m": _num(w.along_route_error_m),
            }
            for w in worst.itertuples()
        ]
    return out


def map_payload_routes(view: CityView) -> list[dict]:
    if "route_features" in view.cache:
        return view.cache["route_features"]
    routes = []
    for r in view.routes:
        coords = view.shapes.get((r.route_id, r.direction))
        if not coords:
            continue
        routes.append(
            {
                "type": "Feature",
                "geometry": {"type": "LineString", "coordinates": [[round(c[1], 5), round(c[0], 5)] for c in coords]},
                "properties": {
                    "key": r.key,
                    "route_id": r.route_id,
                    "direction": r.direction,
                    "direction_label": direction_label(r.direction),
                    "name": r.name,
                    "result": r.result,
                    "colour": RESULT_COLOURS[r.result],
                    "stop_accuracy": _num(r.metrics.get("stop_accuracy")),
                    "shape_matched": _bool(r.metrics.get("shape_matched")),
                },
            }
        )
    view.cache["route_features"] = routes
    return routes


def map_payload(view: CityView) -> dict:
    routes = map_payload_routes(view)
    stops = []
    st = view.stops
    ends: dict[tuple[str, int], tuple[int, int]] = {}
    if not st.empty:
        g = st.groupby(["route_id", "direction"])["stop_sequence"]
        ends = {(str(k[0]), int(k[1])): (int(lo), int(hi)) for k, lo, hi in zip(g.min().index, g.min().values, g.max().values)}
    for s in st.itertuples():
        if s.lat is None or pd.isna(s.lat):
            continue
        key = (str(s.route_id), int(s.direction))
        lo, hi = ends.get(key, (None, None))
        seq = int(s.stop_sequence)
        stops.append(
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [round(float(s.lon), 6), round(float(s.lat), 6)]},
                "properties": {
                    "key": f"{key[0]}/{key[1]}",
                    "route_id": key[0],
                    "direction": key[1],
                    "sequence": seq,
                    "name": str(s.stop_name),
                    "matched_name": str(s.matched_name or ""),
                    "station": str(getattr(s, "parent_station", "") or ""),
                    "status": str(s.status),
                    "colour": STATUS_COLOURS.get(str(s.status), "#505a5f"),
                    "correct": _bool(getattr(s, "correct", None)),
                    "terminus": "first" if seq == lo else ("last" if seq == hi else ""),
                },
            }
        )
    stations = [
        {
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [round(info["lon"], 6), round(info["lat"], 6)]},
            "properties": {"id": sid, "name": info["name"], "routes": len(info["routes"]), "stops": info["stops"], "keys": [r["key"] for r in info["routes"]]},
        }
        for sid, info in view.stations.items()
        if info["lat"] is not None
    ]
    dwells = []
    if not view.dwells.empty:
        for d in view.dwells.itertuples():
            dwells.append(
                {
                    "type": "Feature",
                    "geometry": {"type": "Point", "coordinates": [round(float(d.lon), 6), round(float(d.lat), 6)]},
                    "properties": {"key": f"{d.route_id}/{int(d.direction)}", "route_id": str(d.route_id), "direction": int(d.direction), "n_trips": int(d.n_trips), "median_duration_s": _num(getattr(d, "median_duration_s", None))},
                }
            )
    zones = [
        {"type": "Feature", "geometry": z["geometry"], "properties": {"zone_id": z["zone_id"], "name": z["name"]}}
        for z in view.zones
    ]
    pts = [f["geometry"]["coordinates"] for f in stops]
    for f in routes:
        pts.extend(f["geometry"]["coordinates"][:: max(1, len(f["geometry"]["coordinates"]) // 50)])
    bounds = None
    if pts:
        arr = np.asarray(pts, dtype=float)
        bounds = [float(arr[:, 0].min()), float(arr[:, 1].min()), float(arr[:, 0].max()), float(arr[:, 1].max())]
    fc = lambda feats: {"type": "FeatureCollection", "features": feats}
    return {
        "routes": fc(routes),
        "stops": fc(stops),
        "stations": fc(stations),
        "dwells": fc(dwells),
        "zones": fc(zones),
        "bounds": bounds,
        "result_colours": RESULT_COLOURS,
        "status_colours": STATUS_COLOURS,
        "evaluated": view.evaluation is not None,
        "has_truth": view.truth is not None,
    }

DIRECTION_LABELS = {0: "outbound", 1: "inbound"}


def direction_label(direction: int) -> str:
    return DIRECTION_LABELS.get(int(direction), f"direction {direction}")


def build_stations(view: CityView) -> dict:
    st = view.stops
    if st.empty or "parent_station" not in st.columns:
        return {}
    routes_by_key = {(r.route_id, r.direction): r for r in view.routes}
    out = {}
    for sid, g in st[st["parent_station"] != ""].groupby("parent_station", sort=False):
        placed = g[g["lat"].notna()]
        keys = []
        for (rid, d), rg in g.groupby(["route_id", "direction"], sort=False):
            r = routes_by_key.get((str(rid), int(d)))
            keys.append(
                {
                    "key": f"{rid}/{int(d)}",
                    "route_id": str(rid),
                    "direction": int(d),
                    "direction_label": direction_label(int(d)),
                    "name": r.name if r else "",
                    "result": r.result if r else "not evaluated",
                    "sequences": sorted(int(x) for x in rg["stop_sequence"]),
                }
            )
        keys.sort(key=lambda k: (_natural(k["route_id"]), k["direction"]))
        accuracy = None
        correct = 0
        if "correct" in g.columns and g["correct"].notna().any():
            ev = g[g["correct"].notna()]["correct"].astype(bool)
            accuracy = round(float(ev.mean()), 4)
            correct = int(ev.sum())
        names = g["station_name"].astype(str)
        out[str(sid)] = {
            "id": str(sid),
            "name": names.iloc[0] if len(names) and names.iloc[0] else str(sid),
            "source": "given" if (g["station_source"] == "given").any() else "derived",
            "lat": float(placed["lat"].median()) if len(placed) else None,
            "lon": float(placed["lon"].median()) if len(placed) else None,
            "stops": int(len(g)),
            "routes": keys,
            "stop_accuracy": accuracy,
            "stops_correct": correct,
            "status_counts": {s: int((g["status"] == s).sum()) for s in STATUSES},
        }
    return out


def station_rows(view: CityView) -> list[dict]:
    rows = list(view.stations.values())
    rows.sort(key=lambda s: (s["name"].lower(), s["id"]))
    return rows


def station_detail(view: CityView, station_id: str) -> dict | None:
    info = view.stations.get(station_id)
    if info is None:
        return None
    st = view.stops[view.stops["parent_station"] == station_id].sort_values(["route_id", "direction", "stop_sequence"])
    members = []
    for r in st.itertuples():
        members.append(
            {
                "route_key": f"{r.route_id}/{int(r.direction)}",
                "route_id": str(r.route_id),
                "direction": int(r.direction),
                "sequence": int(r.stop_sequence),
                "name": str(r.stop_name),
                "matched_name": str(r.matched_name or ""),
                "status": str(r.status),
                "confidence": _num(getattr(r, "confidence", None)),
                "error_m": _num(getattr(r, "along_route_error_m", None)),
                "correct": _bool(getattr(r, "correct", None)),
                "lat": _num(r.lat),
                "lon": _num(r.lon),
            }
        )
    return {**info, "members": members}


def station_payload(view: CityView, station_id: str) -> dict | None:
    detail = station_detail(view, station_id)
    if detail is None:
        return None
    keys = {(r["route_id"], r["direction"]) for r in detail["routes"]}
    routes = [f for f in map_payload_routes(view) if (f["properties"]["route_id"], f["properties"]["direction"]) in keys]
    stops = [
        {
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [m["lon"], m["lat"]]},
            "properties": {
                "key": m["route_key"],
                "route_id": m["route_id"],
                "direction": m["direction"],
                "sequence": m["sequence"],
                "name": m["name"],
                "status": m["status"],
                "colour": STATUS_COLOURS.get(m["status"], "#505a5f"),
            },
        }
        for m in detail["members"]
        if m["lat"] is not None
    ]
    pts = [f["geometry"]["coordinates"] for f in stops]
    bounds = None
    if pts:
        arr = np.asarray(pts, dtype=float)
        pad = 0.0015
        bounds = [float(arr[:, 0].min()) - pad, float(arr[:, 1].min()) - pad, float(arr[:, 0].max()) + pad, float(arr[:, 1].max()) + pad]
    return {"routes": {"type": "FeatureCollection", "features": routes}, "stops": {"type": "FeatureCollection", "features": stops}, "bounds": bounds}


def _search_tier(query: str, texts) -> int | None:
    best = None
    for text in texts:
        t = str(text or "").strip().lower()
        if not t:
            continue
        if t == query:
            tier = 0
        elif t.startswith(query):
            tier = 1
        elif any(w.startswith(query) for w in re.split(r"[\s/,()&.-]+", t) if w):
            tier = 2
        elif query in t:
            tier = 3
        else:
            continue
        best = tier if best is None else min(best, tier)
    return best


def _stop_index(view: CityView) -> list[dict]:
    if "stop_index" in view.cache:
        return view.cache["stop_index"]
    index: dict[tuple[str, str], dict] = {}
    st = view.stops
    if not st.empty:
        for r in st.itertuples():
            label = str(r.matched_name or r.stop_name)
            sid = str(r.parent_station or "")
            entry = index.setdefault(
                (label.lower(), sid),
                {"name": label, "station_id": sid, "station_name": str(r.station_name or ""), "routes": [], "texts": set(), "lats": [], "lons": []},
            )
            entry["routes"].append(f"{r.route_id}/{int(r.direction)}")
            entry["texts"].update({str(r.stop_name), str(r.matched_name or ""), str(r.stop_id or "")})
            if pd.notna(r.lat):
                entry["lats"].append(float(r.lat))
                entry["lons"].append(float(r.lon))
    items = []
    for e in index.values():
        items.append(
            {
                "name": e["name"],
                "station_id": e["station_id"],
                "station_name": e["station_name"],
                "routes": sorted(set(e["routes"]), key=lambda k: (_natural(k.split("/")[0]), k)),
                "texts": sorted(t for t in e["texts"] if t),
                "lat": float(np.median(e["lats"])) if e["lats"] else None,
                "lon": float(np.median(e["lons"])) if e["lons"] else None,
            }
        )
    view.cache["stop_index"] = items
    return items


def search(view: CityView, query: str, limit: int = 8) -> dict:
    q = (query or "").strip().lower()
    out = {"query": query or "", "routes": [], "stops": [], "stations": []}
    if not q:
        return out
    found = []
    for r in view.routes:
        ends = r.name.split(" to ") if r.name else []
        tier = _search_tier(q, [r.route_id, r.key, r.name, *ends])
        if tier is not None:
            found.append((tier, _natural(r.route_id), r.direction, {"key": r.key, "route_id": r.route_id, "direction": r.direction, "direction_label": direction_label(r.direction), "name": r.name, "result": r.result}))
    found.sort(key=lambda t: t[:3])
    out["routes"] = [t[3] for t in found[:limit]]
    found = []
    for s in view.stations.values():
        tier = _search_tier(q, [s["name"], s["id"]])
        if tier is not None:
            found.append((tier, -len(s["routes"]), s["name"].lower(), {"id": s["id"], "name": s["name"], "routes": len(s["routes"]), "stops": s["stops"], "lat": s["lat"], "lon": s["lon"]}))
    found.sort(key=lambda t: t[:3])
    out["stations"] = [t[3] for t in found[:limit]]
    found = []
    for e in _stop_index(view):
        tier = _search_tier(q, [e["name"], *e["texts"]])
        if tier is not None:
            found.append((tier, -len(e["routes"]), e["name"].lower(), {k: e[k] for k in ("name", "station_id", "station_name", "routes", "lat", "lon")}))
    found.sort(key=lambda t: t[:3])
    out["stops"] = [t[3] for t in found[:limit]]
    return out


def _fmt(value, unit: str = "", digits: int = 1) -> str:
    v = _num(value)
    if v is None:
        return "n/a"
    return f"{v:.{digits}f}{unit}"


def feature_detail(view: CityView, kind: str, key: str | None = None, sequence: int | None = None, station_id: str | None = None) -> dict | None:
    if kind == "station":
        info = view.stations.get(station_id or "")
        if info is None:
            return None
        rows = [
            ["Station", info["name"]],
            ["Station id", info["id"]],
            ["Grouping", "from parent_station in the input" if info["source"] == "given" else "derived from stop names and distance"],
            ["Stops in this station", str(info["stops"])],
            ["Routes through it", str(len(info["routes"]))],
        ]
        if info["stop_accuracy"] is not None:
            rows.append(["Stops within 50 m", f"{info['stop_accuracy'] * 100:.1f}% ({info['stops_correct']} of {info['stops']})"])
        rows.append(["Stop statuses", ", ".join(f"{k} {v}" for k, v in info["status_counts"].items() if v)])
        return {"kind": "station", "title": info["name"], "rows": rows, "station_id": info["id"], "routes": info["routes"]}
    if not key or "/" not in key:
        return None
    rid, d = key.rsplit("/", 1)
    try:
        direction = int(d)
    except ValueError:
        return None
    route = view.route(rid, direction)
    if route is None:
        return None
    if kind == "route":
        m = route.metrics
        ends = route.name.split(" to ", 1) if route.name else ["", ""]
        rows = [
            ["Route", route.route_id],
            ["Direction", f"{direction} ({direction_label(direction)})"],
            ["From", ends[0] if ends else ""],
            ["To", ends[1] if len(ends) > 1 else ""],
            ["Result", route.result],
            ["Stops", str(m.get("stops", ""))],
        ]
        if m.get("stop_accuracy") is not None:
            rows.append(["Stops within 50 m", f"{float(m['stop_accuracy']) * 100:.1f}%"])
        if m.get("shape_coverage") is not None:
            rows.append(["Shape coverage", f"{float(m['shape_coverage']) * 100:.1f}%"])
            rows.append(["Shape precision", f"{float(m['shape_precision']) * 100:.1f}%"])
        for label, field_name in (("Shape source", "shape_source"), ("GPS trips matched", "trips_matched"), ("GPS trips available", "trips_available"), ("GPS trips stitched", "trips_stitched"), ("Split", "split")):
            if m.get(field_name) not in (None, ""):
                rows.append([label, str(m[field_name])])
        if m.get("length_m"):
            rows.append(["Shape length", f"{float(m['length_m']) / 1000:.1f} km"])
        if route.reasons:
            rows.append(["Main reasons for errors", route.reason_text])
        return {"kind": "route", "title": f"Route {route.key}" + (f": {route.name}" if route.name else ""), "rows": rows, "route_key": route.key, "route_id": route.route_id, "direction": direction}
    if kind != "stop" or sequence is None:
        return None
    st = view.stops
    sel = st[(st["route_id"] == rid) & (st["direction"] == direction) & (st["stop_sequence"] == int(sequence))]
    if sel.empty:
        return None
    r = sel.iloc[0]
    seqs = st[(st["route_id"] == rid) & (st["direction"] == direction)]["stop_sequence"]
    terminus = "first stop" if int(sequence) == int(seqs.min()) else ("last stop" if int(sequence) == int(seqs.max()) else "")
    truth_name = ""
    if view.truth is not None:
        t = view.truth[(view.truth["route_id"] == rid) & (view.truth["direction"] == direction) & (view.truth["stop_sequence"] == int(sequence))]
        truth_name = str(t.iloc[0]["stop_name"]) if len(t) else ""
    rows = [
        ["Stop name as listed", str(r["stop_name"])],
        ["Matched to", str(r.get("matched_name") or "") or "none"],
    ]
    if truth_name:
        rows.append(["True stop", truth_name])
    rows += [
        ["Route", f"{route.key}" + (f" ({route.name})" if route.name else "")],
        ["Sequence", str(int(sequence)) + (f", {terminus}" if terminus else "")],
        ["Station", (str(r.get("station_name") or "") + (f" ({r['parent_station']})" if r.get("parent_station") else "")) or "none"],
        ["Status", str(r["status"])],
        ["Confidence", _fmt(r.get("confidence"), "", 2)],
        ["Source", str(r.get("source") or "") or "n/a"],
        ["Method", str(r.get("method") or "") or "n/a"],
        ["Reference id", str(r.get("ref_id") or "") or "n/a"],
        ["Stop id", str(r.get("stop_id") or "") or "n/a"],
        ["Candidates found", str(int(r["n_candidates"])) if _num(r.get("n_candidates")) is not None else "n/a"],
        ["Distance from GPS shape", _fmt(r.get("offset_from_shape_m"), " m")],
    ]
    if _num(r.get("along_route_error_m")) is not None:
        rows.append(["Error against truth", _fmt(r.get("along_route_error_m"), " m")])
        rows.append(["Within 50 m", "yes" if _bool(r.get("correct")) else "no"])
    if _num(r.get("lat")) is not None:
        rows.append(["Position", f"{float(r['lat']):.6f}, {float(r['lon']):.6f}"])
    if r.get("note"):
        rows.append(["Note", str(r["note"])])
    return {
        "kind": "stop",
        "title": f"{int(sequence)}. {r['stop_name']}",
        "rows": rows,
        "route_key": route.key,
        "route_id": route.route_id,
        "direction": direction,
        "station_id": str(r.get("parent_station") or ""),
        "station_name": str(r.get("station_name") or ""),
        "stop_name": str(r.get("matched_name") or r["stop_name"]),
    }


def truth_payload(view: CityView) -> dict:
    shapes, stops, errors = [], [], []
    if view.truth_shapes is not None and not view.truth_shapes.empty:
        for (rid, d), g in view.truth_shapes.sort_values("point_sequence").groupby(["route_id", "direction"]):
            coords = [[round(float(b), 5), round(float(a), 5)] for a, b in g[["lat", "lon"]].itertuples(index=False)]
            shapes.append({"type": "Feature", "geometry": {"type": "LineString", "coordinates": coords}, "properties": {"key": f"{rid}/{int(d)}", "direction": int(d)}})
    if view.truth is not None and not view.truth.empty:
        truth_pos = {}
        for t in view.truth.itertuples():
            key = f"{t.route_id}/{int(t.direction)}"
            truth_pos[(key, int(t.stop_sequence))] = (float(t.lon), float(t.lat))
            stops.append({"type": "Feature", "geometry": {"type": "Point", "coordinates": [round(float(t.lon), 6), round(float(t.lat), 6)]}, "properties": {"key": key, "direction": int(t.direction), "sequence": int(t.stop_sequence), "name": str(t.stop_name)}})
        if "correct" in view.stops.columns:
            wrong = view.stops[(view.stops["correct"] == False) & view.stops["lat"].notna()]
            for w in wrong.itertuples():
                key = f"{w.route_id}/{int(w.direction)}"
                tp = truth_pos.get((key, int(w.stop_sequence)))
                if tp:
                    errors.append({"type": "Feature", "geometry": {"type": "LineString", "coordinates": [[round(float(w.lon), 6), round(float(w.lat), 6)], [round(tp[0], 6), round(tp[1], 6)]]}, "properties": {"key": key, "direction": int(w.direction)}})
    fc = lambda feats: {"type": "FeatureCollection", "features": feats}
    return {"shapes": fc(shapes), "stops": fc(stops), "errors": fc(errors)}


def svg_arrows(xy: list[tuple[float, float]], colour: str, spacing: float = 60.0, size: float = 4.0, width: float = 1.2) -> list[str]:
    out = []
    if len(xy) < 2:
        return out
    carry = spacing / 2.0
    for (x1, y1), (x2, y2) in zip(xy, xy[1:]):
        seg = math.hypot(x2 - x1, y2 - y1)
        if seg <= 0:
            continue
        ux, uy = (x2 - x1) / seg, (y2 - y1) / seg
        d = carry
        while d <= seg:
            cx, cy = x1 + ux * d, y1 + uy * d
            tx, ty = cx + ux * size * 0.6, cy + uy * size * 0.6
            bx, by = cx - ux * size * 0.6, cy - uy * size * 0.6
            px, py = -uy * size * 0.7, ux * size * 0.7
            out.append(f'<path d="M{bx + px:.1f},{by + py:.1f}L{tx:.1f},{ty:.1f}L{bx - px:.1f},{by - py:.1f}" fill="none" stroke="{colour}" stroke-width="{width}" stroke-linecap="round" stroke-linejoin="round"/>')
            d += spacing
        carry = d - seg
    return out


def city_svg(view: CityView, width: float = 680.0, height: float = 440.0, pad: float = 12.0) -> str:
    lines = [(r, view.shapes.get((r.route_id, r.direction))) for r in view.routes]
    lines = [(r, c) for r, c in lines if c]
    pts = [p for _, c in lines for p in c]
    if not pts and not view.stops.empty:
        pts = view.stops[["lat", "lon"]].dropna().to_numpy().tolist()
    if not pts:
        return ""
    arr = np.asarray(pts, dtype=float)
    kx = float(np.cos(np.radians(arr[:, 0].mean())))
    minx, maxx = arr[:, 1].min() * kx, arr[:, 1].max() * kx
    miny, maxy = arr[:, 0].min(), arr[:, 0].max()
    w, h = max(maxx - minx, 1e-9), max(maxy - miny, 1e-9)
    scale = min((width - 2 * pad) / w, (height - 2 * pad) / h)
    offx = (width - w * scale) / 2
    offy = (height - h * scale) / 2

    def xy(lat: float, lon: float) -> tuple[float, float]:
        return offx + (lon * kx - minx) * scale, height - (offy + (lat - miny) * scale)

    out = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width:.0f} {height:.0f}" class="sg-svgmap" role="img" aria-label="Map of every route coloured by result">']
    out.append(f'<rect width="{width:.0f}" height="{height:.0f}" fill="#ffffff" stroke="#b1b4b6"/>')
    out.append('<g fill="#f3f2f1" stroke="#b1b4b6" stroke-width="0.6">')
    for z in view.zones:
        b = z["bbox"]
        if b and (b[2] * kx < minx or b[0] * kx > maxx or b[3] < miny or b[1] > maxy):
            continue
        for ring in z["rings"]:
            step = max(1, len(ring) // 400)
            d = " ".join("%.1f,%.1f" % xy(lat, lon) for lon, lat in ring[::step])
            out.append(f'<polygon points="{d}"/>')
    out.append("</g>")
    order = {"good": 0, "not evaluated": 0, "partly wrong": 1, "failed": 2}
    for r, coords in sorted(lines, key=lambda rc: order.get(rc[0].result, 0)):
        step = max(1, len(coords) // 500)
        thinned = coords[::step] + ([coords[-1]] if (len(coords) - 1) % step else [])
        pix = [xy(a, b) for a, b in thinned]
        colour = RESULT_COLOURS[r.result]
        stroke = 2.4 if r.result in ("failed", "partly wrong") else 1.8
        out.append(f'<polyline points="{" ".join("%.1f,%.1f" % p for p in pix)}" fill="none" stroke="{colour}" stroke-width="{stroke}" stroke-linejoin="round" stroke-linecap="round"/>')
        out.extend(svg_arrows(pix, colour, spacing=90.0, size=4.5, width=1.3))
    out.append("</svg>")
    return "".join(out)


REASON_FIXES = {
    "same-name stop picked at the wrong position": "tell same-name stops apart by the side of the road the bus travels on, using the stop's bearing where the stop list has one",
    "candidates did not fit the GPS shape, interpolated": "collect more GPS trips for these routes so the shape and its dwells cover every stop",
    "no candidate near the GPS shape, interpolated": "check that the reference stop list covers these stops, and collect more GPS trips",
    "no candidate found, interpolated": "add the missing stops, or their other names, to the reference stop list",
    "given coordinate used, off by more than the tolerance": "correct the listed coordinates at source or add these stops to the reference list",
    "GPS dwell belonged to a different stop or a signal": "ignore dwells at traffic signals by requiring them on more trips",
    "stage match picked a different stop": "only accept stage-name matches inside a small radius of the GPS shape",
    "fuzzy match picked a different stop": "raise the fuzzy name cut-off and add local abbreviations to the name rules",
    "match out of sequence on the GPS shape, interpolated": "check stop order in the stop list for these routes",
    "match rejected for a road detour, interpolated": "check the road network around these stops for missing bus-only links",
    "unresolved: no neighbour or shape to place it on": "provide GPS for these routes so every stop has a shape to sit on",
}


def city_summary(view: CityView) -> dict:
    results = Counter(r.result for r in view.routes)
    n = len(view.routes)
    out = {"results": {k: int(results.get(k, 0)) for k in RESULT_COLOURS}, "works": "", "fails": "", "next": "", "status_accuracy": [], "reasons": []}
    if view.evaluation is None or "correct" not in view.stops.columns:
        counts = view.metrics.get("status_counts", {})
        placed = sum(int(counts.get(k, 0)) for k in ("matched", "stage", "fuzzy"))
        total = max(1, sum(int(v) for v in counts.values()))
        out["works"] = f"{placed} of {total} stops ({placed / total:.0%}) were matched to a reference stop by name."
        out["fails"] = f"{total - placed} stops were placed from GPS dwells or between their neighbours; without ground truth their accuracy is not measured."
        out["next"] = "Add truth.csv for a sample of routes so the result can be measured."
        return out
    ev = view.stops[view.stops["correct"].notna()].copy()
    ev["correct"] = ev["correct"].astype(bool)
    for status in STATUSES:
        sub = ev[ev["status"] == status]
        if len(sub):
            out["status_accuracy"].append({"status": status, "stops": int(len(sub)), "correct": int(sub["correct"].sum()), "accuracy": float(sub["correct"].mean())})
    out["reasons"] = [{"reason": k, "stops": int(v)} for k, v in view.stop_reasons.most_common()]
    good = results.get("good", 0)
    matched = next((s for s in out["status_accuracy"] if s["status"] == "matched"), None)
    works = f"{good} of {n} route directions ({good / max(n, 1):.0%}) are good: at least 90% of stops within 50 m and the route shape matches."
    if matched:
        works += f" Stops found by exact name are {matched['accuracy']:.0%} correct."
    out["works"] = works
    wrong = int((~ev["correct"]).sum())
    top = view.stop_reasons.most_common(2)
    weak = sorted((s for s in out["status_accuracy"] if s["status"] != "unresolved"), key=lambda s: s["accuracy"])
    parts = []
    if top:
        lead = "; ".join(f"{text} ({count})" for text, count in top)
        parts.append(f"{wrong:,} of {len(ev):,} stops are more than 50 m out, mostly: {lead}.")
    if weak and weak[0]["accuracy"] < 0.8:
        parts.append(f"{weak[0]['status'].capitalize()} stops are only {weak[0]['accuracy']:.0%} correct.")
    out["fails"] = " ".join(parts) or "No stop is more than 50 m out."
    fix = REASON_FIXES.get(top[0][0]) if top else None
    out["next"] = (fix[0].upper() + fix[1:] + ".") if fix else "Collect more GPS trips for the weakest routes."
    return out
