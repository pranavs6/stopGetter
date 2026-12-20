from __future__ import annotations

import json
import logging
import shutil
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path

import jinja2

from stopgetter.config import CityConfig, load_config
from stopgetter.errors import InputDataError, StopGetterError
from stopgetter.output import write_bytes_atomic
from stopgetter.web.data import (
    DIRECTION_LABELS,
    RESULT_COLOURS,
    STATUS_COLOURS,
    STATUS_TAGS,
    STATUS_TEXT,
    RESULT_TAGS,
    CityView,
    RouteView,
    city_summary,
    city_svg,
    direction_label,
    load_city_view,
    route_detail,
    route_svg,
    status_rows,
)

log = logging.getLogger(__name__)

WEB_DIR = Path(__file__).parent / "web"
TEMPLATES = WEB_DIR / "templates"
STATIC = WEB_DIR / "static"


class ChromeMissing(StopGetterError):
    pass


class PdfFailed(StopGetterError):
    pass


def pct(value) -> str:
    if value is None or value == "":
        return "n/a"
    try:
        return f"{float(value) * 100:.1f}%"
    except (TypeError, ValueError):
        return "n/a"


def register_filters(env: jinja2.Environment) -> None:
    env.filters["pct"] = pct
    env.filters["count"] = count


def environment() -> jinja2.Environment:
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(TEMPLATES)), autoescape=jinja2.select_autoescape(["html"]))
    register_filters(env)
    return env


def _common(view: CityView) -> dict:
    return {
        "city": view.city,
        "view": view,
        "statuses": status_rows(view.metrics.get("status_counts", {})),
        "colours": STATUS_COLOURS,
        "tags": STATUS_TAGS,
        "thresholds": view.metrics.get("thresholds", {}),
        "geojson_name": f"generated/{view.city.geojson_path.name}",
        "print_css": (STATIC / "print.css").read_text(),
        "has_truth": view.evaluation is not None,
        "run_date": run_date(view.metrics.get("generated_at")),
    }


DESCRIPTION = "stopgetter takes a city's messy bus stop list and the GPS traces of its buses, and produces clean stop positions and route shapes."
RESULT_ORDER = {"failed": 0, "partly wrong": 1, "not evaluated": 2, "good": 3}
GPS_LABELS = {"real": "Real GPS", "synthetic": "Synthetic GPS"}


def count(value) -> str:
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return "n/a"


def duration(seconds) -> str:
    try:
        s = float(seconds)
    except (TypeError, ValueError):
        return "n/a"
    if s < 60:
        return f"{s:.0f} s" if s >= 10 else f"{s:.1f} s"
    m, rest = divmod(int(round(s)), 60)
    if m < 60:
        return f"{m} min {rest} s"
    h, m = divmod(m, 60)
    return f"{h} h {m} min"


def run_date(stamp) -> str:
    text = str(stamp or "")
    if len(text) < 10:
        return text
    try:
        dt = datetime.strptime(text[:19], "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return text
    return f"{dt.day} {dt.strftime('%B %Y')}, {dt.strftime('%H:%M')} UTC"


def _share(value):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v


def headline(view: CityView) -> list[dict]:
    m = view.metrics
    inputs = m.get("inputs", {})
    tol = int(m.get("thresholds", {}).get("along_route_tolerance_m", 50))
    stops = inputs.get("stops", sum(int(v) for v in m.get("status_counts", {}).values()))
    run = {"value": duration(m.get("elapsed_s")), "label": "run time", "held": f"{count(stops)} stops on {len(view.routes)} route directions"}
    ev = view.evaluation
    if not ev:
        unresolved = int(m.get("status_counts", {}).get("unresolved", 0))
        return [
            {"value": count(stops), "label": "stops placed", "held": "no ground truth, so accuracy is not measured"},
            {"value": str(len(view.routes)), "label": "route directions", "held": f"{view.lines} lines"},
            {"value": count(unresolved), "label": "stops unresolved", "held": f"of {count(stops)} stops"},
            run,
        ]
    overall = ev.get("overall") or {}
    test = ev.get("test") or {}
    routes = int(overall.get("routes") or len(view.routes))
    matched = sum(1 for r in view.routes if r.get("shape_matched"))
    held = lambda text: f"held-out routes: {text}" if test else "no held-out split"
    return [
        {"value": pct(overall.get("stop_accuracy")), "label": f"of stops correct within {tol} m along the route", "held": held(pct(test.get("stop_accuracy")))},
        {"value": f"{matched} of {routes}", "label": "route shapes match the true route", "held": held(pct(test.get("shape_matched_share")))},
        {"value": count(overall.get("stops_unresolved", 0)), "label": f"of {count(overall.get('stops', stops))} stops unresolved", "held": held(f"{count(test.get('stops_unresolved', 0))} of {count(test.get('stops'))}")},
        run,
    ]


def group_metrics(city: CityConfig) -> list[tuple[CityConfig, dict]]:
    if not city.group:
        return []
    path = city.generated_dir.parent / "config.yaml"
    if not path.exists():
        return []
    try:
        cfg = load_config(path)
    except StopGetterError:
        return []
    out = []
    for other in cfg.cities.values():
        if other.group != city.group or not other.metrics_path.exists():
            continue
        try:
            out.append((other, json.loads(other.metrics_path.read_text())))
        except (OSError, ValueError):
            continue
    return out


def load_comparison(city: CityConfig) -> list[dict]:
    path = city.generated_dir / "comparison.json"
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return []
    rows = data.get("rows", data.get("configurations", [])) if isinstance(data, dict) else data
    return [r for r in rows if isinstance(r, dict) and r.get("label")] if isinstance(rows, list) else []


COMPARISON_GROUPS = [("real_vs_synthetic", "GPS source"), ("car_vs_bus", "Routing profile"), ("search", "Stop search")]
GPS_SOURCE_TEXT = {"synthetic": "synthetic", "real_archive": "real", "real_live": "real, live", "real": "real", "none": "none"}


def _split_value(row: dict, key: str):
    v = row.get(f"{key}_stop_accuracy")
    if v is None:
        v = row.get(key)
    if isinstance(v, dict):
        v = v.get("stop_accuracy")
    return _share(v)


def _comparison_row(r: dict) -> dict:
    gps = str(r.get("gps", ""))
    return {"label": str(r["label"]), "gps": GPS_SOURCE_TEXT.get(gps, gps.replace("_", " ")), "this": False, "stops": _share(r.get("stop_accuracy")), "dev": _split_value(r, "dev"), "test": _split_value(r, "test"), "shapes": _share(r.get("shape_matched_share")), "note": str(r.get("note") or "")}


def comparison_rows(view: CityView, siblings: list[tuple[CityConfig, dict]] | None = None, comparison: list[dict] | None = None) -> list[dict]:
    groups = []
    gps_rows = []
    for other, metrics in siblings or []:
        ev = metrics.get("evaluation") or {}
        overall, test = ev.get("overall") or {}, ev.get("test") or {}
        if not overall:
            continue
        label = GPS_LABELS.get(other.gps_label, other.gps_label.capitalize() + " GPS" if other.gps_label else other.name)
        gps_rows.append({"label": label, "gps": other.gps_label, "this": other.name == view.city.name, "stops": _share(overall.get("stop_accuracy")), "test": _share(test.get("stop_accuracy")), "shapes": _share(overall.get("shape_matched_share")), "note": ""})
    if len(gps_rows) < 2:
        gps_rows = []
    rows = [r for r in comparison or [] if r.get("label")]
    for key, title in COMPARISON_GROUPS:
        if key == "real_vs_synthetic" and gps_rows:
            items = gps_rows
        else:
            items = [_comparison_row(r) for r in rows if r.get("group") == key]
        items = [i for i in items if i["stops"] is not None]
        if len(items) >= 2:
            groups.append({"title": title, "rows": items})
    return groups


def comparison_steps(comparison: list[dict] | None) -> list[dict]:
    out = []
    for r in comparison or []:
        if r.get("label") and r.get("group") not in {k for k, _ in COMPARISON_GROUPS}:
            row = _comparison_row(r)
            if row["stops"] is not None:
                out.append(row)
    return out


def routes_worst_first(view: CityView) -> list[RouteView]:
    return sorted(view.routes, key=lambda r: (RESULT_ORDER.get(r.result, 2), r.get("stop_accuracy", 1.0), r.get("shape_coverage", 1.0), r.route_id, r.direction))


def top_reason(route: RouteView) -> str:
    if not route.reasons:
        return "No stop is more than the tolerance out."
    text, n = route.reasons[0]
    if text.startswith("shape differs"):
        return text[0].upper() + text[1:] + "."
    return f"{text[0].upper() + text[1:]} ({n} {'stop' if n == 1 else 'stops'})."


def render_city_print(view: CityView, appendix: bool | None = None, technical: bool | None = None, siblings: list[tuple[CityConfig, dict]] | None = None, comparison: list[dict] | None = None) -> str:
    flag = technical if technical is not None else appendix
    if flag is None:
        flag = view.city.settings.report.appendix
    if siblings is None:
        siblings = group_metrics(view.city)
    if comparison is None:
        comparison = load_comparison(view.city)
    weakest = []
    for r in routes_worst_first(view)[:5]:
        if r.result in ("good", "not evaluated"):
            continue
        detail = route_detail(view, r.route_id, r.direction)
        weakest.append({"route": r, "reason": top_reason(r), "svg": route_svg(detail, 340, 175, 10)})
    return environment().get_template("print_city.html").render(
        worst=weakest,
        appendix=flag,
        summary=city_summary(view),
        headline=headline(view),
        description=DESCRIPTION,
        comparison=comparison_rows(view, siblings, comparison),
        steps=comparison_steps(comparison),
        ordered=routes_worst_first(view),
        city_map=city_svg(view, 680, 330),
        result_colours=RESULT_COLOURS,
        result_tags=RESULT_TAGS,
        direction_labels=DIRECTION_LABELS,
        status_text=STATUS_TEXT,
        search=view.city.settings.search,
        stations=view.city.settings.stations,
        **_common(view),
    )


def render_line_print(view: CityView, route_id: str, direction: int) -> str:
    route = view.route(route_id, direction)
    if route is None:
        raise InputDataError(f"route {route_id} direction {direction} not found for {view.city.name}")
    detail = route_detail(view, route_id, direction)
    ctx = _common(view)
    ctx["statuses"] = status_rows(route.get("status_counts", {}))
    return environment().get_template("print_line.html").render(route=route, detail=detail, svg=route_svg(detail, 640, 280), direction_label=direction_label(direction), **ctx)


def find_chrome(configured: str) -> str:
    candidates = [configured, shutil.which("google-chrome"), shutil.which("chromium"), shutil.which("chromium-browser")]
    for c in candidates:
        if c and Path(c).exists():
            return c
    raise ChromeMissing("Google Chrome or Chromium is needed to print PDFs and was not found")


def html_to_pdf(html: str, pdf_path: Path, chrome_path: str, timeout_s: float = 120.0) -> Path:
    chrome = find_chrome(chrome_path)
    with tempfile.TemporaryDirectory(prefix="stopgetter-print-") as tmp:
        tmpdir = Path(tmp)
        page = tmpdir / "page.html"
        page.write_text(html, encoding="utf-8")
        out = tmpdir / "out.pdf"
        cmd = [
            chrome,
            "--headless",
            "--disable-gpu",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
            f"--user-data-dir={tmpdir / 'profile'}",
            "--no-pdf-header-footer",
            f"--print-to-pdf={out}",
            page.as_uri(),
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=timeout_s, check=False)
        except subprocess.TimeoutExpired as exc:
            raise PdfFailed(f"Chrome did not finish printing within {timeout_s:.0f}s") from exc
        if proc.returncode != 0 or not out.exists() or out.stat().st_size == 0:
            raise PdfFailed(f"Chrome failed to print (exit {proc.returncode}): {proc.stderr.decode(errors='ignore')[-400:]}")
        write_bytes_atomic(out.read_bytes(), pdf_path)
    return pdf_path


def write_city_report(city: CityConfig, view: CityView | None = None, appendix: bool | None = None, technical: bool | None = None) -> Path:
    view = view or load_city_view(city)
    html = render_city_print(view, appendix, technical)
    city.artefact_dir.mkdir(parents=True, exist_ok=True)
    return html_to_pdf(html, city.report_path, city.settings.report.chrome_path, city.settings.report.chrome_timeout_s)


def write_line_reports(city: CityConfig, route_id: str, direction: int | None = None, view: CityView | None = None) -> list[Path]:
    view = view or load_city_view(city)
    targets = [r for r in view.routes if r.route_id == route_id and (direction is None or r.direction == direction)]
    if not targets:
        raise InputDataError(f"route {route_id} not found for {city.name}")
    paths = []
    for r in targets:
        html = render_line_print(view, r.route_id, r.direction)
        paths.append(html_to_pdf(html, city.line_report_path(r.route_id, r.direction), city.settings.report.chrome_path, city.settings.report.chrome_timeout_s))
    return paths


def chrome_available(configured: str) -> bool:
    try:
        find_chrome(configured)
        return True
    except ChromeMissing:
        return False

