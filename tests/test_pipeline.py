from __future__ import annotations

import json

import pytest

from stopgetter import cli
from stopgetter.errors import OsrmUnavailable
from stopgetter.pipeline import run_city


def stop_features(geojson):
    return sorted(
        (f for f in geojson["features"] if f["properties"]["feature_type"] == "stop"),
        key=lambda f: (f["properties"]["route_id"], f["properties"]["direction"], f["properties"]["stop_sequence"]),
    )


def test_two_cities_end_to_end(ran):
    cfg, summaries = ran
    assert [s["city"] for s in summaries] == ["a", "b"]
    for name in ("a", "b"):
        city = cfg.city(name)
        assert city.geojson_path == cfg.generated_dir / f"{name}.geojson"
        assert city.geojson_path.exists() and city.metrics_path.exists()
        assert not list(cfg.generated_dir.glob("**/*.tmp*"))


def test_city_a_results(ran):
    cfg, _ = ran
    geojson = json.loads(cfg.city("a").geojson_path.read_text())
    stops = stop_features(geojson)
    statuses = [f["properties"]["status"] for f in stops]
    assert statuses[0] == "matched" and statuses[5] == "matched"
    assert statuses[1] == "matched"
    assert statuses[2] == "matched"
    assert statuses[3] in ("dwell", "interpolated")
    assert statuses[4] == "fuzzy"
    assert all(f["geometry"]["type"] == "Point" for f in stops)
    assert all(f["properties"]["along_route_error_m"] < 50 for f in stops)
    assert stops[1]["properties"]["ref_id"] == "r2"
    shapes = [f for f in geojson["features"] if f["properties"]["feature_type"] == "shape"]
    assert len(shapes) == 1 and shapes[0]["geometry"]["type"] == "LineString"
    assert shapes[0]["properties"]["shape_source"] == "gps"
    assert shapes[0]["properties"]["chosen_trip"].startswith("A-t")
    metrics = json.loads(cfg.city("a").metrics_path.read_text())
    overall = metrics["evaluation"]["overall"]
    assert overall["stop_accuracy"] == 1.0
    assert overall["shape_matched_share"] == 1.0
    assert metrics["inputs"]["gps_trips"] == 3


def test_city_b_without_gps_or_truth(ran):
    cfg, _ = ran
    geojson = json.loads(cfg.city("b").geojson_path.read_text())
    stops = stop_features(geojson)
    assert len(stops) == 8
    assert all(f["properties"]["status"] == "matched" for f in stops)
    assert all("along_route_error_m" not in f["properties"] for f in stops)
    shapes = [f for f in geojson["features"] if f["properties"]["feature_type"] == "shape"]
    assert {f["properties"]["shape_source"] for f in shapes} == {"stops_osrm"}
    metrics = json.loads(cfg.city("b").metrics_path.read_text())
    assert metrics["evaluation"] is None


def test_osrm_calls_are_windowed(ran, fake_osrm):
    assert fake_osrm.calls["match"] == 3
    assert fake_osrm.calls["table"] == 4


def test_osrm_down_stops_the_run(cfg, monkeypatch):
    from stopgetter import pipeline

    class Down:
        def ping(self):
            raise OsrmUnavailable("no server")

    monkeypatch.setattr(pipeline.OsrmClient, "from_config", classmethod(lambda cls, c: Down()))
    with pytest.raises(OsrmUnavailable):
        run_city(cfg.city("a"))


def test_cli_validate(project, capsys):
    code = cli.main(["--config", str(project / "config.yaml"), "validate", "--all"])
    out = capsys.readouterr().out
    assert code == 0
    assert "a" in out and "b" in out


def test_cli_validate_reports_errors(project, capsys):
    (project / "ingest" / "b" / "stops.csv").write_text("route_id,direction\nX,0\n")
    code = cli.main(["--config", str(project / "config.yaml"), "validate", "--city", "b"])
    assert code != 0
    assert "missing columns" in capsys.readouterr().out
