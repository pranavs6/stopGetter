from __future__ import annotations

import logging

from flask import Flask, abort, jsonify, redirect, render_template, request, send_file, url_for

from stopgetter.config import Config
from stopgetter.errors import ConfigError, InputDataError
from stopgetter.report import (
    ChromeMissing,
    PdfFailed,
    register_filters,
    render_city_print,
    render_line_print,
    write_city_report,
    write_line_reports,
)
from stopgetter.web.data import (
    RESULT_COLOURS,
    RESULT_TAGS,
    STATUS_COLOURS,
    STATUS_TAGS,
    direction_label,
    feature_detail,
    load_city_view,
    map_payload,
    route_detail,
    search,
    selection,
    station_detail,
    station_payload,
    station_rows,
    status_rows,
    truth_payload,
)

log = logging.getLogger(__name__)


def create_app(cfg: Config) -> Flask:
    app = Flask(__name__, template_folder="templates", static_folder="static")
    register_filters(app.jinja_env)
    names = sorted(cfg.cities)

    def city_or_404(name: str):
        try:
            return cfg.city(name)
        except ConfigError:
            abort(404)

    views: dict[str, tuple[tuple, object]] = {}

    def stamp(city) -> tuple:
        out = []
        for path in (city.geojson_path, city.metrics_path):
            try:
                out.append(path.stat().st_mtime_ns)
            except FileNotFoundError:
                out.append(None)
        return tuple(out)

    def cached_view(city):
        key = stamp(city)
        hit = views.get(city.name)
        if hit and hit[0] == key:
            return hit[1]
        view = load_city_view(city)
        views[city.name] = (key, view)
        return view

    def siblings(city) -> list[dict]:
        if not city.group:
            return []
        group = [cfg.city(n) for n in names if cfg.city(n).group == city.group]
        if len(group) < 2:
            return []
        return [{"name": g.name, "label": (g.gps_label or g.name).replace("_", " "), "current": g.name == city.name} for g in group]

    def page_urls(c) -> dict:
        return {
            "map_url": url_for("api_map", city=c.name),
            "selection_url": url_for("api_selection", city=c.name),
            "search_url": url_for("api_search", city=c.name),
            "feature_url": url_for("api_feature", city=c.name),
            "truth_url": url_for("api_truth", city=c.name),
            "line_url": url_for("line", city=c.name, route_id="__ROUTE__", direction=0).rsplit("/", 1)[0] + "/__DIR__",
            "line_pdf_url": url_for("line_pdf", city=c.name, route_id="__ROUTE__", direction=0).replace("/0/report.pdf", "/__DIR__/report.pdf"),
            "station_url": url_for("station", city=c.name, station_id="__STATION__"),
            "status_tags": STATUS_TAGS,
            "result_tags": RESULT_TAGS,
        }

    def json_view(city: str):
        c = city_or_404(city)
        view, err = view_or_error(c)
        if err:
            abort(404)
        return view

    def view_or_error(city):
        try:
            return cached_view(city), None
        except InputDataError as exc:
            page = render_template(
                "error.html",
                city=city,
                heading="No results yet",
                message=str(exc),
                hint=f"python -m stopgetter run --city {city.name}",
            )
            return None, (page, 404)

    @app.route("/")
    def index():
        if not names:
            return render_template("error.html", city=None, heading="No cities configured", message="Add a city under 'cities' in config.yaml.", hint=None), 404
        return redirect(url_for("overview", city=names[0]))

    @app.route("/choose")
    def choose_city():
        target = request.args.get("city", "")
        for name in names:
            if target in (name, url_for("overview", city=name)):
                return redirect(url_for("overview", city=name))
        abort(404)

    @app.route("/city/<city>")
    def overview(city: str):
        c = city_or_404(city)
        view, err = view_or_error(c)
        if err:
            return err
        page_data = {**page_urls(c), "initial": selection(view), "evaluated": view.evaluation is not None, "has_truth": view.truth is not None}
        return render_template(
            "city.html",
            city=c,
            cities=names,
            view=view,
            page_data=page_data,
            initial=page_data["initial"],
            siblings=siblings(c),
            result_colours=RESULT_COLOURS,
            result_tags=RESULT_TAGS,
            status_tags=STATUS_TAGS,
            colours=STATUS_COLOURS,
            stop_names=sorted(set(view.stops["stop_name"].astype(str))) if not view.stops.empty else [],
        )

    @app.route("/city/<city>/routes")
    def summary(city: str):
        c = city_or_404(city)
        view, err = view_or_error(c)
        if err:
            return err
        return render_template(
            "overview.html",
            city=c,
            cities=names,
            view=view,
            statuses=status_rows(view.metrics.get("status_counts", {})),
            thresholds=view.metrics.get("thresholds", {}),
            geojson_name=f"generated/{c.geojson_path.name}",
            result_tags=RESULT_TAGS,
        )

    @app.route("/city/<city>/api/map.json")
    def api_map(city: str):
        c = city_or_404(city)
        view, err = view_or_error(c)
        if err:
            abort(404)
        return jsonify(map_payload(view))

    @app.route("/city/<city>/api/selection.json")
    def api_selection(city: str):
        c = city_or_404(city)
        view, err = view_or_error(c)
        if err:
            abort(404)
        bbox = None
        if request.args.get("bbox"):
            try:
                bbox = [float(v) for v in request.args["bbox"].split(",")]
            except ValueError:
                abort(400)
            if len(bbox) != 4:
                abort(400)
            bbox = [min(bbox[0], bbox[2]), min(bbox[1], bbox[3]), max(bbox[0], bbox[2]), max(bbox[1], bbox[3])]
        result = selection(
            view,
            route=request.args.get("route"),
            zone=request.args.get("zone"),
            bbox=bbox,
            stop=request.args.get("stop"),
            station=request.args.get("station"),
        )
        if result is None:
            abort(404)
        return jsonify(result)

    @app.route("/city/<city>/api/search.json")
    def api_search(city: str):
        view = json_view(city)
        q = request.args.get("q", "")[:100]
        try:
            limit = max(1, min(int(request.args.get("limit", 8)), 50))
        except ValueError:
            abort(400)
        return jsonify(search(view, q, limit))

    @app.route("/city/<city>/api/feature.json")
    def api_feature(city: str):
        view = json_view(city)
        seq = request.args.get("seq")
        try:
            seq = int(seq) if seq not in (None, "") else None
        except ValueError:
            abort(400)
        kind = request.args.get("kind", "")
        if kind not in ("stop", "route", "station"):
            abort(400)
        result = feature_detail(view, kind, key=request.args.get("key"), sequence=seq, station_id=request.args.get("station"))
        if result is None:
            abort(404)
        return jsonify(result)

    @app.route("/city/<city>/api/truth.json")
    def api_truth(city: str):
        view = json_view(city)
        if view.truth is None and view.truth_shapes is None:
            abort(404)
        return jsonify(truth_payload(view))

    @app.route("/city/<city>/stations")
    def stations(city: str):
        c = city_or_404(city)
        view, err = view_or_error(c)
        if err:
            return err
        rows = station_rows(view)
        return render_template(
            "stations.html",
            city=c,
            cities=names,
            view=view,
            rows=rows,
            derived=sum(1 for r in rows if r["source"] == "derived"),
            cluster_m=c.settings.stations.cluster_m,
        )

    @app.route("/city/<city>/station/<station_id>")
    def station(city: str, station_id: str):
        c = city_or_404(city)
        view, err = view_or_error(c)
        if err:
            return err
        detail = station_detail(view, station_id)
        if detail is None:
            abort(404)
        data = {**page_urls(c), "station": station_payload(view, station_id), "station_id": station_id}
        return render_template(
            "station.html",
            city=c,
            view=view,
            station=detail,
            page_data=data,
            result_tags=RESULT_TAGS,
            status_tags=STATUS_TAGS,
            result_colours=RESULT_COLOURS,
            colours=STATUS_COLOURS,
        )

    @app.route("/city/<city>/line/<route_id>/<int:direction>")
    def line(city: str, route_id: str, direction: int):
        c = city_or_404(city)
        view, err = view_or_error(c)
        if err:
            return err
        route = view.route(route_id, direction)
        if route is None:
            abort(404)
        return render_template(
            "line.html",
            city=c,
            view=view,
            route=route,
            detail=route_detail(view, route_id, direction),
            statuses=status_rows(route.get("status_counts", {})),
            colours=STATUS_COLOURS,
            tags=STATUS_TAGS,
            has_truth=view.evaluation is not None,
            direction_label=direction_label(direction),
        )

    @app.route("/city/<city>/print")
    def city_print(city: str):
        c = city_or_404(city)
        view, err = view_or_error(c)
        if err:
            return err
        return render_city_print(view, appendix=True if request.args.get("appendix") == "1" else None)

    @app.route("/city/<city>/line/<route_id>/<int:direction>/print")
    def line_print(city: str, route_id: str, direction: int):
        c = city_or_404(city)
        view, err = view_or_error(c)
        if err:
            return err
        if view.route(route_id, direction) is None:
            abort(404)
        return render_line_print(view, route_id, direction)

    def pdf_response(make, download_name: str, city):
        try:
            path = make()
        except ChromeMissing as exc:
            return render_template("error.html", city=city, heading="PDF printing is not available", message=str(exc), hint=None), 503
        except PdfFailed as exc:
            log.error("PDF generation failed: %s", exc)
            return render_template("error.html", city=city, heading="The PDF could not be created", message=str(exc), hint=None), 500
        return send_file(path, mimetype="application/pdf", as_attachment=True, download_name=download_name)

    @app.route("/city/<city>/report.pdf")
    def city_pdf(city: str):
        c = city_or_404(city)
        view, err = view_or_error(c)
        if err:
            return err
        appendix = True if request.args.get("appendix") == "1" else None
        return pdf_response(lambda: write_city_report(c, view, appendix), f"stopgetter_{c.name}_report.pdf", c)

    @app.route("/city/<city>/line/<route_id>/<int:direction>/report.pdf")
    def line_pdf(city: str, route_id: str, direction: int):
        c = city_or_404(city)
        view, err = view_or_error(c)
        if err:
            return err
        if view.route(route_id, direction) is None:
            abort(404)
        return pdf_response(lambda: write_line_reports(c, route_id, direction, view)[0], f"stopgetter_{c.name}_{route_id}_{direction}.pdf", c)

    @app.errorhandler(400)
    def bad_request(_):
        if request.path.endswith(".json"):
            return jsonify({"error": "bad request"}), 400
        return render_template("error.html", city=None, heading="Bad request", message="The address is not valid.", hint=None), 400

    @app.errorhandler(404)
    def not_found(_):
        if request.path.endswith(".json"):
            return jsonify({"error": "not found"}), 404
        return render_template("error.html", city=None, heading="Page not found", message="Check the address or go back to the start.", hint=None), 404

    return app
