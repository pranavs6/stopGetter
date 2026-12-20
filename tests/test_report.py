from __future__ import annotations

import json

from stopgetter.config import load_config
from stopgetter.report import (
    comparison_rows,
    comparison_steps,
    count,
    duration,
    group_metrics,
    headline,
    load_comparison,
    render_city_print,
    render_line_print,
    routes_worst_first,
    run_date,
)
from stopgetter.web.data import load_city_view

COMPARISON = {
    "description": "test",
    "rows": [
        {"group": "car_vs_bus", "label": "Final method, car profile", "gps": "synthetic", "stop_accuracy": 0.8933, "dev_stop_accuracy": 0.8966, "test_stop_accuracy": 0.8917, "shape_matched_share": 0.7778, "note": ""},
        {"group": "car_vs_bus", "label": "Final method, bus profile", "gps": "synthetic", "stop_accuracy": 0.9113, "dev_stop_accuracy": 0.9304, "test_stop_accuracy": 0.9024, "shape_matched_share": 0.9722, "note": ""},
        {"group": "search", "label": "Road-distance Viterbi search", "gps": "synthetic", "stop_accuracy": 0.8926, "dev_stop_accuracy": 0.9051, "test_stop_accuracy": 0.8868, "shape_matched_share": 0.9722, "note": ""},
        {"group": "search", "label": "Search along the GPS shape", "gps": "synthetic", "stop_accuracy": 0.9099, "dev_stop_accuracy": 0.9241, "test_stop_accuracy": 0.9034, "shape_matched_share": 0.9722, "note": ""},
        {"group": "no_gps", "label": "Final method without GPS", "gps": "none", "stop_accuracy": 0.8606, "dev_stop_accuracy": 0.8776, "test_stop_accuracy": 0.8527, "shape_matched_share": 0.1944, "note": "no shape"},
        {"group": "real_vs_synthetic", "label": "Real GPS (BODS archive)", "gps": "real_archive", "stop_accuracy": 0.8833, "dev_stop_accuracy": 0.8692, "test_stop_accuracy": 0.8898, "shape_matched_share": 0.9444, "note": ""},
        {"group": "real_vs_synthetic", "label": "Synthetic GPS", "gps": "synthetic", "stop_accuracy": 0.9113, "dev_stop_accuracy": 0.9304, "test_stop_accuracy": 0.9024, "shape_matched_share": 0.9722, "note": ""},
    ],
}


def test_formatting_helpers():
    assert count(1499) == "1,499" and count(None) == "n/a"
    assert duration(10.7) == "11 s" and duration(4.25) == "4.2 s" and duration(73.9) == "1 min 14 s" and duration(3725) == "1 h 2 min"
    assert duration(None) == "n/a"
    assert run_date("2026-12-20T23:00:40Z") == "20 December 2026, 23:00 UTC"
    assert run_date("") == ""


def test_headline_has_four_figures_with_held_out(ran):
    cfg, _ = ran
    view = load_city_view(cfg.city("a"))
    figures = headline(view)
    assert len(figures) == 4
    assert [f["label"] for f in figures][3] == "run time"
    assert "within 50 m along the route" in figures[0]["label"]
    assert figures[0]["value"] == "100.0%"
    assert figures[0]["held"].startswith("held-out routes") or figures[0]["held"] == "no held-out split"
    assert "unresolved" in figures[2]["label"]


def test_headline_without_truth(ran):
    cfg, _ = ran
    view = load_city_view(cfg.city("b"))
    figures = headline(view)
    assert figures[0]["label"] == "stops placed" and figures[3]["label"] == "run time"


def test_comparison_omitted_without_data(ran):
    cfg, _ = ran
    view = load_city_view(cfg.city("a"))
    assert load_comparison(cfg.city("a")) == []
    assert comparison_rows(view, [], []) == []
    html = render_city_print(view)
    assert 'class="pr-compare' not in html
    assert "Routing profile" not in html


def test_comparison_groups_from_file(ran):
    cfg, _ = ran
    city = cfg.city("a")
    (city.generated_dir / "comparison.json").write_text(json.dumps(COMPARISON))
    rows = load_comparison(city)
    assert len(rows) == 7
    view = load_city_view(city)
    groups = comparison_rows(view, [], rows)
    assert [g["title"] for g in groups] == ["GPS source", "Routing profile", "Stop search"]
    gps = groups[0]["rows"]
    assert [r["label"] for r in gps] == ["Real GPS (BODS archive)", "Synthetic GPS"]
    assert gps[0]["gps"] == "real" and abs(gps[0]["test"] - 0.8898) < 1e-9
    steps = comparison_steps(rows)
    assert [s["label"] for s in steps] == ["Final method without GPS"]
    html = render_city_print(view)
    assert "Final method, car profile" in html and "77.8%" in html
    assert "Before and after" not in html
    assert "Before and after" in render_city_print(view, technical=True)


def test_comparison_prefers_group_metrics(ran):
    cfg, _ = ran
    view = load_city_view(cfg.city("a"))
    real = {"evaluation": {"overall": {"stop_accuracy": 0.88, "shape_matched_share": 0.94}, "test": {"stop_accuracy": 0.89}}}
    synth = {"evaluation": {"overall": {"stop_accuracy": 0.91, "shape_matched_share": 0.97}, "test": {"stop_accuracy": 0.90}}}
    a, b = cfg.city("a"), cfg.city("b")
    a.gps_label, b.gps_label = "real", "synthetic"
    groups = comparison_rows(view, [(a, real), (b, synth)], COMPARISON["rows"])
    gps = groups[0]["rows"]
    assert [r["label"] for r in gps] == ["Real GPS", "Synthetic GPS"]
    assert gps[0]["this"] and not gps[1]["this"]
    assert comparison_rows(view, [(a, real)], [])[:1] == []


def test_group_metrics_reads_cities_in_same_group(ran, project):
    cfg, _ = ran
    text = (project / "config.yaml").read_text()
    text = text.replace('note: "Synthetic test city."}', 'note: "Synthetic test city.", group: g, gps: real}')
    text = text.replace('osrm: "http://osrm.invalid"}\n', 'osrm: "http://osrm.invalid", group: g, gps: synthetic}\n')
    (project / "config.yaml").write_text(text)
    city = load_config(project / "config.yaml").city("a")
    found = group_metrics(city)
    assert sorted(c.name for c, _ in found) == ["a", "b"]
    assert group_metrics(cfg.city("b")) == []


def test_route_table_is_worst_first(ran):
    cfg, _ = ran
    view = load_city_view(cfg.city("a"))
    order = {"failed": 0, "partly wrong": 1, "not evaluated": 2, "good": 3}
    ranks = [order[r.result] for r in routes_worst_first(view)]
    assert ranks == sorted(ranks)


def test_city_print_page_one_and_technical_flag(ran):
    cfg, _ = ran
    view = load_city_view(cfg.city("a"))
    html = render_city_print(view)
    assert "Bus stop placement: summary" in html
    assert "messy bus stop list" in html
    assert "run time" in html and "unresolved" in html
    assert "Good (" in html and "Partly wrong (" in html and "Failed (" in html
    assert "All route directions, worst first" in html
    assert "Technical appendix" not in html
    assert "Technical appendix" in render_city_print(view, technical=True)
    assert "Technical appendix" not in render_city_print(view, appendix=True, technical=False)
    assert "<!--" not in html and "{#" not in html


def test_line_print_keeps_names_and_run_date(ran):
    cfg, _ = ran
    view = load_city_view(cfg.city("a"))
    html = render_line_print(view, "A", 0)
    assert "Foxtrot Way" in html and "<svg" in html and " · run " in html
