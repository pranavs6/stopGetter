from __future__ import annotations

import pandas as pd
import pytest

from stopgetter.config import load_config
from stopgetter.errors import ConfigError
from stopgetter.inputs import ValidationFailed, load_city, read_city


def messages(data, level=None):
    return [i.message for i in data.issues if level is None or i.level == level]


def test_good_city_loads(cfg):
    data = load_city(cfg.city("a"))
    assert data.route_keys() == [("A", 0)]
    assert data.has_truth
    assert data.gps is not None and data.gps["trip_id"].nunique() == 3
    assert data.stops["lat"].isna().sum() == 4
    assert not data.errors


def test_city_without_gps_is_a_warning(cfg):
    data = read_city(cfg.city("b"))
    assert not data.errors
    assert any("not found" in m for m in messages(data, "warning"))
    assert data.route_keys() == [("X", 0), ("X", 1)]


def test_missing_columns(cfg, project):
    path = project / "ingest" / "a" / "stops.csv"
    pd.read_csv(path).drop(columns=["stop_sequence"]).to_csv(path, index=False)
    data = read_city(cfg.city("a"))
    assert any("missing columns: stop_sequence" in m for m in messages(data, "error"))
    with pytest.raises(ValidationFailed):
        load_city(cfg.city("a"))


def test_unknown_route_in_gps(cfg, project):
    path = project / "ingest" / "a" / "gps.csv"
    df = pd.read_csv(path)
    df.loc[0, "route_id"] = "ZZ"
    df.to_csv(path, index=False)
    data = read_city(cfg.city("a"))
    assert any("route_id not found in stops.csv: ZZ" in m for m in messages(data, "error"))


def test_unsorted_sequence(cfg, project):
    path = project / "ingest" / "a" / "stops.csv"
    df = pd.read_csv(path)
    df = pd.concat([df.iloc[[1]], df.drop(index=1)])
    df.to_csv(path, index=False)
    data = read_city(cfg.city("a"))
    assert any("not in ascending order" in m for m in messages(data, "error"))


def test_duplicate_sequence(cfg, project):
    path = project / "ingest" / "a" / "stops.csv"
    df = pd.read_csv(path)
    df.loc[2, "stop_sequence"] = 2
    df.to_csv(path, index=False)
    data = read_city(cfg.city("a"))
    assert any("duplicate" in m for m in messages(data, "error"))


def test_bad_coordinates_are_blanked(cfg, project):
    path = project / "ingest" / "a" / "stops.csv"
    df = pd.read_csv(path)
    df.loc[0, "lat"] = 123.0
    df.to_csv(path, index=False)
    data = read_city(cfg.city("a"))
    assert not data.errors
    assert any("unusable coordinates" in m for m in messages(data, "warning"))
    assert pd.isna(data.stops.loc[0, "lat"])


def test_placeholder_coordinate_is_blanked(cfg, project):
    path = project / "ingest" / "a" / "stops.csv"
    df = pd.read_csv(path)
    df.loc[[1, 2, 3], ["lat", "lon"]] = [51.0, -0.5]
    df.to_csv(path, index=False)
    data = read_city(cfg.city("a"))
    assert any("placeholder" in m for m in messages(data, "warning"))
    assert data.stops.loc[[1, 2, 3], "lat"].isna().all()


def test_micro_degree_gps_is_rescaled(cfg, project):
    path = project / "ingest" / "a" / "gps.csv"
    df = pd.read_csv(path)
    df["lat"] = (df["lat"] * 1e6).round().astype("int64")
    df["lon"] = (df["lon"] * 1e6).round().astype("int64")
    df.to_csv(path, index=False)
    data = load_city(cfg.city("a"))
    assert data.gps["lat"].between(51, 52).all()


def test_truth_needs_both_files(cfg, project):
    (project / "ingest" / "a" / "truth_shapes.csv").unlink()
    data = read_city(cfg.city("a"))
    assert not data.has_truth
    assert any("needs both" in m for m in messages(data, "warning"))


def test_missing_ingest_folder(project):
    (project / "config.yaml").write_text("cities:\n  nowhere: {ingest: ingest/nowhere}\n")
    data = read_city(load_config(project / "config.yaml").city("nowhere"))
    assert any("does not exist" in m for m in messages(data, "error"))


def test_config_rejects_unknown_keys(project):
    (project / "config.yaml").write_text("resolve:\n  not_a_setting: 1\ncities: {}\n")
    with pytest.raises(ConfigError):
        load_config(project / "config.yaml")


def test_config_rejects_bad_city_name(project):
    (project / "config.yaml").write_text("cities:\n  'New York': {ingest: ingest/a}\n")
    with pytest.raises(ConfigError):
        load_config(project / "config.yaml")
