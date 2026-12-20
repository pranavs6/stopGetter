from __future__ import annotations

import json

import pytest

from stopgetter.config import ReportConfig
from stopgetter.report import chrome_available, render_city_print, render_line_print, write_city_report, write_line_reports
from stopgetter.web.app import create_app
from stopgetter.web.data import load_city_view


@pytest.fixture
def client(ran):
    cfg, _ = ran
    app = create_app(cfg)
    app.testing = True
    return app.test_client()


def test_index_redirects_to_first_city(client):
    r = client.get("/")
    assert r.status_code == 302 and r.headers["Location"].endswith("/city/a")


@pytest.mark.parametrize("url", ["/city/a", "/city/b", "/city/a/routes", "/city/a/stations", "/city/a/line/A/0", "/city/b/line/X/1", "/city/a/print", "/city/a/line/A/0/print"])
def test_pages_return_200(client, url):
    r = client.get(url)
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    assert "stopgetter" in html
    assert "GOV.UK" not in html


def test_unknown_pages_return_404(client):
    assert client.get("/city/nowhere").status_code == 404
    assert client.get("/city/a/line/ZZ/0").status_code == 404


def page_data(html: str, element_id: str) -> dict:
    start = html.index(f'id="{element_id}">') + len(f'id="{element_id}">')
    return json.loads(html[start:html.index("</script>", start)])


def test_map_page_has_search_layers_and_metrics(client):
    html = client.get("/city/a").get_data(as_text=True)
    assert "Synthetic test city." in html
    assert "100.0%" in html
    assert 'role="combobox"' in html and 'id="layer-stations"' in html and 'id="direction-1"' in html
    assert "Download PDF report" in html
    data = page_data(html, "city-data")
    assert data["search_url"] == "/city/a/api/search.json"
    assert data["station_url"] == "/city/a/station/__STATION__"
    assert data["initial"]["stops"] == 6


def test_routes_page_lists_routes_with_names_and_results(client):
    html = client.get("/city/a/routes").get_data(as_text=True)
    assert 'href="/city/a/line/A/0"' in html
    assert "Alpha Road to Foxtrot Way" in html
    assert 'data-filter-table="route-table"' in html


def test_map_payload_has_termini_stations_and_dwells(client):
    data = client.get("/city/a/api/map.json").get_json()
    assert len(data["routes"]["features"]) == 1
    terminus = {f["properties"]["sequence"]: f["properties"]["terminus"] for f in data["stops"]["features"]}
    assert terminus[1] == "first" and terminus[6] == "last" and terminus[3] == ""
    assert len(data["stations"]["features"]) == 6
    assert data["dwells"]["features"]
    assert data["routes"]["features"][0]["properties"]["direction_label"] == "outbound"


def test_selection_endpoint(client):
    full = client.get("/city/a/api/selection.json").get_json()
    assert full["kind"] == "city" and full["stops"] == 6 and full["stop_accuracy"] == 1.0
    route = client.get("/city/a/api/selection.json?route=A/0").get_json()
    assert route["kind"] == "route" and route["routes"] == 1
    box = client.get("/city/a/api/selection.json?bbox=-0.101,51.49,-0.091,51.51").get_json()
    assert box["kind"] == "box" and 0 < box["stops"] < 6
    assert client.get("/city/a/api/selection.json?bbox=1,2,3").status_code == 400
    assert client.get("/city/a/api/selection.json?route=Q/0").status_code == 404
    station = client.get("/city/a/api/map.json").get_json()["stations"]["features"][0]["properties"]["id"]
    sel = client.get(f"/city/a/api/selection.json?station={station}").get_json()
    assert sel["kind"] == "station" and sel["stops"] == 1 and sel["station"]["source"] == "derived"


def test_search_groups_routes_stations_and_stops(client):
    res = client.get("/city/a/api/search.json?q=bravo").get_json()
    assert [r["key"] for r in res["routes"]] == []
    assert res["stations"][0]["name"] == "Bravo Street"
    assert res["stops"][0]["name"] == "Bravo Street" and res["stops"][0]["routes"] == ["A/0"]
    by_route = client.get("/city/a/api/search.json?q=A").get_json()
    assert by_route["routes"][0]["key"] == "A/0"
    by_end = client.get("/city/a/api/search.json?q=foxtrot").get_json()
    assert by_end["routes"][0]["key"] == "A/0"
    by_id = client.get("/city/a/api/search.json?q=a3").get_json()
    assert by_id["stops"] and by_id["stops"][0]["name"].startswith("Charlie")
    assert client.get("/city/a/api/search.json?q=").get_json()["routes"] == []
    assert client.get("/city/a/api/search.json?q=x&limit=zz").status_code == 400


def test_feature_endpoint_links_stop_route_and_station(client):
    stop = client.get("/city/a/api/feature.json?kind=stop&key=A/0&seq=2").get_json()
    rows = dict(stop["rows"])
    assert stop["route_key"] == "A/0" and stop["station_id"]
    assert rows["True stop"] == "Bravo Street" and rows["Within 50 m"] == "yes"
    assert rows["Sequence"] == "2"
    first = dict(client.get("/city/a/api/feature.json?kind=stop&key=A/0&seq=1").get_json()["rows"])
    assert first["Sequence"] == "1, first stop"
    route = client.get("/city/a/api/feature.json?kind=route&key=A/0").get_json()
    assert dict(route["rows"])["Direction"] == "0 (outbound)"
    station = client.get(f"/city/a/api/feature.json?kind=station&station={stop['station_id']}").get_json()
    assert station["routes"][0]["key"] == "A/0" and station["routes"][0]["sequences"] == [2]
    assert client.get("/city/a/api/feature.json?kind=stop&key=A/0&seq=99").status_code == 404
    assert client.get("/city/a/api/feature.json?kind=thing").status_code == 400


def test_station_pages(client):
    station = client.get("/city/a/api/feature.json?kind=stop&key=A/0&seq=2").get_json()["station_id"]
    html = client.get(f"/city/a/station/{station}").get_data(as_text=True)
    assert "Bravo Street" in html and 'href="/city/a/line/A/0"' in html
    data = page_data(html, "station-data")
    assert data["station"]["routes"]["features"] and data["station"]["stops"]["features"]
    listing = client.get("/city/a/stations").get_data(as_text=True)
    assert f'href="/city/a/station/{station}"' in listing and "derived from stops with the same name" in listing
    assert client.get("/city/a/station/nope").status_code == 404


def test_truth_layer(client):
    data = client.get("/city/a/api/truth.json").get_json()
    assert len(data["shapes"]["features"]) == 1 and len(data["stops"]["features"]) == 6
    assert data["errors"]["features"] == []
    assert client.get("/city/b/api/truth.json").status_code == 404


def test_gps_switch_links_cities_in_a_group(cfg, client):
    for name, label in (("a", "real"), ("b", "synthetic")):
        cfg.city(name).group = "demo"
        cfg.city(name).gps_label = label
    html = client.get("/city/a").get_data(as_text=True)
    assert 'aria-label="GPS data"' in html
    assert 'href="/city/b">Synthetic</a>' in html and 'aria-current="page">Real</a>' in html


def test_line_page_embeds_route_data(client):
    html = client.get("/city/a/line/A/0").get_data(as_text=True)
    start = html.index('id="route-data">') + len('id="route-data">')
    data = json.loads(html[start:html.index("</script>", start)])
    assert len(data["stops"]) == 6 and len(data["truth_stops"]) == 6
    assert data["generated_shape"] and data["truth_shape"]
    assert "/city/a/line/A/0/report.pdf" in html


def test_city_without_results_shows_hint(cfg, client):
    cfg.city("b").geojson_path.unlink()
    r = client.get("/city/b")
    assert r.status_code == 404
    assert "python -m stopgetter run --city b" in r.get_data(as_text=True)


def test_print_html_renders_svg_maps(ran):
    cfg, _ = ran
    view = load_city_view(cfg.city("a"))
    city_html = render_city_print(view)
    assert "@page" in city_html and "<svg" in city_html
    assert "Bus stop placement: summary" in city_html
    assert "What works" in city_html and "Where it fails" in city_html and "Next fix" in city_html
    assert "Alpha Road to Foxtrot Way" in city_html
    assert "Technical appendix" not in city_html
    assert "Technical appendix" in render_city_print(view, appendix=True)
    cfg.city("a").settings.report.appendix = True
    assert "Technical appendix" in render_city_print(load_city_view(cfg.city("a")))
    line_html = render_line_print(view, "A", 0)
    assert "<svg" in line_html and "Foxtrot Way" in line_html


@pytest.mark.skipif(not chrome_available(ReportConfig().chrome_path), reason="Chrome or Chromium not installed")
def test_pdf_reports(ran):
    cfg, _ = ran
    city = cfg.city("a")
    path = write_city_report(city)
    assert path == city.report_path and path.read_bytes()[:5] == b"%PDF-"
    paths = write_line_reports(city, "A")
    assert [p.name for p in paths] == ["A_0.pdf"]
    assert paths[0].read_bytes()[:5] == b"%PDF-"


@pytest.mark.skipif(not chrome_available(ReportConfig().chrome_path), reason="Chrome or Chromium not installed")
def test_pdf_download_buttons(client):
    for url in ("/city/a/report.pdf", "/city/a/line/A/0/report.pdf"):
        r = client.get(url)
        assert r.status_code == 200
        assert r.mimetype == "application/pdf" and r.data[:5] == b"%PDF-"
