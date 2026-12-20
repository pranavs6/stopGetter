from __future__ import annotations

import argparse
import json
import logging
import sys

from stopgetter.config import load_config
from stopgetter.errors import OsrmUnavailable, StopGetterError

log = logging.getLogger("stopgetter")


def _city_args(p: argparse.ArgumentParser) -> None:
    g = p.add_mutually_exclusive_group()
    g.add_argument("--city", help="city name from config.yaml")
    g.add_argument("--all", action="store_true", help="every configured city")


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="stopgetter", description="Route shapes from GPS traces and stop locations from messy stop lists.")
    p.add_argument("--config", default="config.yaml", help="path to config.yaml")
    p.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    sub = p.add_subparsers(dest="command", required=True)

    v = sub.add_parser("validate", help="check a city's input files and list problems")
    _city_args(v)

    r = sub.add_parser("run", help="process cities and write generated/<city>.geojson plus metrics and reports")
    _city_args(r)
    r.add_argument("--no-gps", action="store_true", help="ignore gps.csv")
    r.add_argument("--no-report", action="store_true", help="skip PDF generation")
    r.add_argument("--appendix", action="store_true", help="add the technical appendix to the city PDF")

    rep = sub.add_parser("report", help="write PDF reports from the latest run")
    _city_args(rep)
    rep.add_argument("--line", help="route_id for a one-page line report")
    rep.add_argument("--direction", type=int, default=None, help="direction for --line (default: every direction)")
    rep.add_argument("--appendix", action="store_true", help="add the technical appendix to the city PDF")

    s = sub.add_parser("serve", help="run the dashboard")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8050)
    return p


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    level = logging.DEBUG if args.verbose else logging.INFO
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    try:
        cfg = load_config(args.config)
        if args.command == "validate":
            return _validate(cfg, args)
        if args.command == "run":
            return _run(cfg, args, level)
        if args.command == "report":
            return _report(cfg, args)
        if args.command == "serve":
            return _serve(cfg, args)
    except OsrmUnavailable as exc:
        log.error("%s", exc)
        log.error("start OSRM first, see README 'Quick start'")
        return 2
    except StopGetterError as exc:
        log.error("%s", exc)
        return 1
    return 1


def _validate(cfg, args) -> int:
    from stopgetter.inputs import read_city

    failed = False
    for city in cfg.select(args.city, args.all):
        data = read_city(city)
        print(f"{city.name}: {city.ingest}")
        for issue in data.issues:
            print(f"  {issue}")
        if data.errors:
            failed = True
            print(f"  {len(data.errors)} error(s)")
        else:
            gps = 0 if data.gps is None else data.gps["trip_id"].nunique()
            truth = "yes" if data.has_truth else "no"
            print(f"  ok: {len(data.route_keys())} routes, {len(data.stops)} stops, {gps} GPS trips, ground truth: {truth}")
    return 1 if failed else 0


def _run(cfg, args, level: int) -> int:
    from stopgetter.pipeline import run_cities

    cities = cfg.select(args.city, args.all)
    if args.no_gps:
        for c in cities:
            c.settings.gps.enabled = False
    results = run_cities(cities, log_level=level)
    failed = [r for r in results if r.get("error")]
    for r in failed:
        log.error("%s failed: %s", r["city"], r["error"])
    if not args.no_report:
        from stopgetter.report import ChromeMissing, write_city_report

        for city in cities:
            if any(r["city"] == city.name for r in failed):
                continue
            try:
                path = write_city_report(city, appendix=True if args.appendix else None)
                log.info("%s: report written to %s", city.name, path)
            except ChromeMissing as exc:
                log.warning("%s: %s; skipping PDF", city.name, exc)
    print(json.dumps([{k: v for k, v in r.items()} for r in results], indent=2))
    return 1 if failed else 0


def _report(cfg, args) -> int:
    from stopgetter.report import write_city_report, write_line_reports

    for city in cfg.select(args.city, args.all):
        if args.line:
            for path in write_line_reports(city, args.line, args.direction):
                log.info("wrote %s", path)
        else:
            log.info("wrote %s", write_city_report(city, appendix=True if args.appendix else None))
    return 0


def _serve(cfg, args) -> int:
    from stopgetter.web.app import create_app

    app = create_app(cfg)
    app.run(host=args.host, port=args.port, debug=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
