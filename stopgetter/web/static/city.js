import { EMPTY, STATION_PAINT, TERMINUS_PAINT, addArrowImage, arrowLayer, boundsOf, createMap, el, fill, metres, pct, summaryList } from "./maplayers.js";

const cfg = JSON.parse(document.getElementById("city-data").textContent);
const panel = document.getElementById("panel");
const detail = document.getElementById("detail");
const zoneSelect = document.getElementById("zone-select");
const drawButton = document.getElementById("draw-box");
const clearButton = document.getElementById("clear-selection");
const findInput = document.getElementById("find");
const findList = document.getElementById("find-results");
const findStatus = document.getElementById("find-status");

let data = null;
let truthLoaded = false;
let drawing = false;
let boxStart = null;
let direction = "all";
let highlight = { keys: [], stopFilter: null, station: null };
const visible = new Set(Array.from(document.querySelectorAll("input[name=layer]:checked")).map((i) => i.value));

const lineUrl = (routeId, dir) => fill(cfg.line_url, { __ROUTE__: routeId, __DIR__: dir });
const linePdfUrl = (routeId, dir) => fill(cfg.line_pdf_url, { __ROUTE__: routeId, __DIR__: dir });
const stationUrl = (id) => fill(cfg.station_url, { __STATION__: id });

const map = createMap("map");

function linkButton(text, onClick) {
  const b = el("button", { type: "button", class: "sg-linkbutton", text });
  b.addEventListener("click", onClick);
  return b;
}

function renderPanel(sel) {
  panel.replaceChildren();
  panel.appendChild(el("h2", { class: "govuk-heading-m", id: "panel-title", text: sel.title }));
  const figs = el("dl", { class: "sg-panel__figures" });
  const add = (label, value) => figs.appendChild(el("div", {}, [el("dt", { text: label }), el("dd", { text: value })]));
  add("Stops", String(sel.stops));
  add("Routes", String(sel.routes));
  if (sel.stop_accuracy !== null) add("Stops within 50 m", pct(sel.stop_accuracy));
  if (sel.shape_matched_share !== null) add("Shapes matching", pct(sel.shape_matched_share));
  panel.appendChild(figs);
  const tags = el("ul", { class: "sg-tags sg-tags--compact" });
  Object.entries(sel.status_counts).forEach(([s, n]) => {
    tags.appendChild(el("li", {}, [el("strong", { class: "govuk-tag " + (cfg.status_tags[s] || ""), text: s }), el("span", { class: "sg-count", text: String(n) })]));
  });
  panel.appendChild(tags);
  if (sel.kind === "station" && sel.station) {
    panel.appendChild(el("p", { class: "govuk-body-s" }, [el("a", { class: "govuk-link", href: stationUrl(sel.station.id), text: "Open the station page" })]));
  }
  if (sel.worst_stops.length) {
    panel.appendChild(el("h3", { class: "govuk-heading-s", text: "Stops furthest from the true position" }));
    const body = el("tbody", { class: "govuk-table__body" });
    sel.worst_stops.forEach((w) => {
      body.appendChild(el("tr", { class: "govuk-table__row" }, [
        el("td", { class: "govuk-table__cell" }, [linkButton(w.route_key, () => selectRoute(w.route_key, true))]),
        el("td", { class: "govuk-table__cell" }, [linkButton(w.sequence + ". " + w.name, () => showDetail({ kind: "stop", key: w.route_key, seq: w.sequence }))]),
        el("td", { class: "govuk-table__cell govuk-table__cell--numeric", text: metres(w.error_m) }),
      ]));
    });
    panel.appendChild(el("table", { class: "govuk-table sg-table--small" }, [
      el("thead", { class: "govuk-table__head" }, [el("tr", { class: "govuk-table__row" }, [
        el("th", { class: "govuk-table__header", scope: "col", text: "Route" }),
        el("th", { class: "govuk-table__header", scope: "col", text: "Stop" }),
        el("th", { class: "govuk-table__header govuk-table__header--numeric", scope: "col", text: "Error" }),
      ])]),
      body,
    ]));
  }
  if (sel.kind !== "route" && sel.route_list.length) {
    panel.appendChild(el("h3", { class: "govuk-heading-s", text: "Routes in this selection" }));
    const list = el("ul", { class: "govuk-list sg-routelist" });
    sel.route_list.forEach((r) => {
      list.appendChild(el("li", {}, [
        linkButton(r.key, () => selectRoute(r.key, true)),
        el("span", { class: "sg-routelist__name", text: " " + r.name + " " }),
        el("strong", { class: "govuk-tag " + (cfg.result_tags[r.result] || ""), text: r.result + (r.stop_accuracy !== null ? " " + pct(r.stop_accuracy) : "") }),
      ]));
    });
    panel.appendChild(list);
  }
}

async function loadSelection(params) {
  const resp = await fetch(cfg.selection_url + (params ? "?" + new URLSearchParams(params).toString() : ""));
  if (!resp.ok) {
    panel.replaceChildren(el("p", { class: "govuk-body", text: "Nothing found for this selection." }));
    return null;
  }
  const sel = await resp.json();
  renderPanel(sel);
  return sel;
}

function closeDetail() {
  detail.hidden = true;
  detail.replaceChildren();
}

function renderDetail(info) {
  detail.replaceChildren();
  const close = el("button", { type: "button", class: "sg-linkbutton sg-detail__close", text: "Hide details" });
  close.addEventListener("click", closeDetail);
  const kindLabel = { stop: "Stop", route: "Route", station: "Station", dwell: "GPS dwell" }[info.kind] || "Feature";
  detail.appendChild(el("div", { class: "sg-detail__head" }, [el("span", { class: "govuk-caption-m", text: kindLabel }), close]));
  detail.appendChild(el("h2", { class: "govuk-heading-m", text: info.title }));
  detail.appendChild(summaryList(info.rows));
  const links = el("ul", { class: "govuk-list sg-detail__links" });
  if (info.kind === "stop") {
    links.appendChild(el("li", {}, [linkButton("Show route " + info.route_key + " on the map", () => selectRoute(info.route_key, true))]));
    links.appendChild(el("li", {}, [el("a", { class: "govuk-link", href: lineUrl(info.route_id, info.direction), text: "Open the route page" })]));
    if (info.station_id) {
      links.appendChild(el("li", {}, [linkButton("Show station " + (info.station_name || info.station_id), () => selectStation(info.station_id, true))]));
      links.appendChild(el("li", {}, [el("a", { class: "govuk-link", href: stationUrl(info.station_id), text: "Open the station page" })]));
    }
  } else if (info.kind === "route") {
    links.appendChild(el("li", {}, [el("a", { class: "govuk-link", href: lineUrl(info.route_id, info.direction), text: "Open the route page" })]));
    links.appendChild(el("li", {}, [el("a", { class: "govuk-link", href: linePdfUrl(info.route_id, info.direction), text: "Download the route PDF" })]));
  } else if (info.kind === "station") {
    links.appendChild(el("li", {}, [el("a", { class: "govuk-link", href: stationUrl(info.station_id), text: "Open the station page" })]));
  }
  if (links.children.length) detail.appendChild(links);
  if (info.kind === "station" && info.routes) {
    detail.appendChild(el("h3", { class: "govuk-heading-s", text: "Routes through this station" }));
    const list = el("ul", { class: "govuk-list sg-routelist" });
    info.routes.forEach((r) => {
      list.appendChild(el("li", {}, [
        linkButton(r.key, () => selectRoute(r.key, true)),
        el("span", { class: "sg-routelist__name", text: " " + r.direction_label + ", stop " + r.sequences.join(", ") + " " }),
        el("strong", { class: "govuk-tag " + (cfg.result_tags[r.result] || ""), text: r.result }),
      ]));
    });
    detail.appendChild(list);
  }
  detail.hidden = false;
}

async function showDetail(params) {
  if (params.kind === "dwell") {
    renderDetail({ kind: "dwell", title: "Dwell on route " + params.key, rows: [["Route", params.key], ["Trips that stopped here", String(params.n_trips)], ["Median stop time", params.median_duration_s === null ? "n/a" : Math.round(params.median_duration_s) + " s"]] });
    return;
  }
  const q = new URLSearchParams({ kind: params.kind });
  if (params.key) q.set("key", params.key);
  if (params.seq !== undefined) q.set("seq", params.seq);
  if (params.station) q.set("station", params.station);
  const resp = await fetch(cfg.feature_url + "?" + q.toString());
  if (!resp.ok) return;
  renderDetail(await resp.json());
}

function dirFilter() {
  return direction === "all" ? ["all"] : ["==", ["get", "direction"], Number(direction)];
}

function applyFilters() {
  if (!data) return;
  const d = dirFilter();
  const keys = ["literal", highlight.keys];
  const any = highlight.keys.length > 0 || highlight.stopFilter !== null;
  map.setFilter("routes", d);
  map.setFilter("arrows", d);
  map.setPaintProperty("routes", "line-opacity", any ? 0.22 : 0.85);
  map.setPaintProperty("arrows", "icon-opacity", any ? 0 : 0.85);
  map.setFilter("routes-selected", ["all", d, ["in", ["get", "key"], keys]]);
  map.setFilter("arrows-selected", ["all", d, ["in", ["get", "key"], keys]]);
  map.setFilter("stops", d);
  map.setFilter("stops-selected", ["all", d, highlight.stopFilter || ["==", ["get", "key"], "__none__"]]);
  map.setFilter("termini", any ? ["==", ["get", "key"], "__none__"] : ["all", d, ["!=", ["get", "terminus"], ""]]);
  map.setFilter("termini-selected", ["all", d, ["!=", ["get", "terminus"], ""], ["in", ["get", "key"], keys]]);
  map.setFilter("dwells", highlight.keys.length ? ["all", d, ["in", ["get", "key"], keys]] : d);
  map.setFilter("station-selected", ["==", ["get", "id"], highlight.station || "__none__"]);
  if (truthLoaded) {
    const t = highlight.keys.length ? ["all", d, ["in", ["get", "key"], keys]] : d;
    ["truth-shapes", "truth-stops", "truth-errors"].forEach((id) => map.setFilter(id, t));
  }
}

const LAYER_GROUPS = {
  routes: ["routes", "routes-selected", "arrows", "arrows-selected", "termini", "termini-selected"],
  stops: ["stops", "stops-selected"],
  stations: ["stations"],
  dwells: ["dwells"],
  truth: ["truth-shapes", "truth-errors", "truth-stops"],
};

async function ensureTruth() {
  if (truthLoaded || !cfg.has_truth) return;
  const resp = await fetch(cfg.truth_url);
  if (!resp.ok) return;
  const t = await resp.json();
  map.addSource("truth-shapes", { type: "geojson", data: t.shapes });
  map.addSource("truth-stops", { type: "geojson", data: t.stops });
  map.addSource("truth-errors", { type: "geojson", data: t.errors });
  map.addLayer({ id: "truth-shapes", type: "line", source: "truth-shapes", paint: { "line-color": "#0b0c0c", "line-opacity": 0.35, "line-width": 2, "line-dasharray": [2, 2] } }, "routes");
  map.addLayer({ id: "truth-errors", type: "line", source: "truth-errors", paint: { "line-color": "#d4351c", "line-width": 1.6 } }, "stops");
  map.addLayer({ id: "truth-stops", type: "circle", source: "truth-stops", minzoom: 12, paint: { "circle-radius": 4, "circle-color": "rgba(0,0,0,0)", "circle-stroke-color": "#0b0c0c", "circle-stroke-width": 1.2 } }, "stops");
  truthLoaded = true;
}

async function setVisibility() {
  if (!data) return;
  if (visible.has("truth")) await ensureTruth();
  Object.entries(LAYER_GROUPS).forEach(([group, ids]) => {
    ids.forEach((id) => { if (map.getLayer(id)) map.setLayoutProperty(id, "visibility", visible.has(group) ? "visible" : "none"); });
  });
  applyFilters();
}

function resetOverlays() {
  zoneSelect.value = "";
  map.getSource("zone").setData(EMPTY);
  map.getSource("box").setData(EMPTY);
}

function selectRoute(key, zoom) {
  const route = data.routes.features.find((f) => f.properties.key === key);
  if (!route) return;
  resetOverlays();
  highlight = { keys: [key], stopFilter: ["==", ["get", "key"], key], station: null };
  applyFilters();
  if (zoom) map.fitBounds(boundsOf(route.geometry.coordinates), { padding: 50, maxZoom: 15 });
  loadSelection({ route: key });
}

function selectStation(id, zoom) {
  const st = data.stations.features.find((f) => f.properties.id === id);
  if (!st) return;
  resetOverlays();
  highlight = { keys: st.properties.keys, stopFilter: ["==", ["get", "station"], id], station: id };
  applyFilters();
  const members = data.stops.features.filter((f) => f.properties.station === id).map((f) => f.geometry.coordinates);
  if (zoom) {
    if (members.length > 1) map.fitBounds(boundsOf(members), { padding: 120, maxZoom: 17 });
    else map.flyTo({ center: st.geometry.coordinates, zoom: 16 });
  }
  loadSelection({ station: id });
}

function selectZone(zoneId) {
  if (!zoneId) { clearSelection(); return; }
  const zone = data.zones.features.find((f) => f.properties.zone_id === zoneId);
  if (!zone) return;
  map.getSource("zone").setData({ type: "FeatureCollection", features: [zone] });
  map.getSource("box").setData(EMPTY);
  const coords = zone.geometry.type === "Polygon" ? zone.geometry.coordinates.flat() : zone.geometry.coordinates.flat(2);
  map.fitBounds(boundsOf(coords), { padding: 30 });
  loadSelection({ zone: zoneId }).then((sel) => {
    if (!sel) return;
    highlight = { keys: sel.route_list.map((r) => r.key), stopFilter: ["within", zone.geometry], station: null };
    applyFilters();
  });
}

function selectBox(a, b) {
  const w = Math.min(a.lng, b.lng), e = Math.max(a.lng, b.lng), s = Math.min(a.lat, b.lat), n = Math.max(a.lat, b.lat);
  const poly = { type: "Polygon", coordinates: [[[w, s], [e, s], [e, n], [w, n], [w, s]]] };
  zoneSelect.value = "";
  map.getSource("zone").setData(EMPTY);
  map.getSource("box").setData({ type: "FeatureCollection", features: [{ type: "Feature", geometry: poly, properties: {} }] });
  loadSelection({ bbox: [w, s, e, n].map((v) => v.toFixed(6)).join(",") }).then((sel) => {
    if (!sel) return;
    highlight = { keys: sel.route_list.map((r) => r.key), stopFilter: ["within", poly], station: null };
    applyFilters();
  });
}

function selectStop(item) {
  const lower = item.name.trim().toLowerCase();
  const byName = ["any", ["==", ["downcase", ["get", "name"]], lower], ["==", ["downcase", ["get", "matched_name"]], lower]];
  const filter = item.station_id ? ["all", byName, ["==", ["get", "station"], item.station_id]] : byName;
  const hits = data.stops.features.filter((f) => (f.properties.name.trim().toLowerCase() === lower || f.properties.matched_name.trim().toLowerCase() === lower) && (!item.station_id || f.properties.station === item.station_id));
  resetOverlays();
  highlight = { keys: [...new Set(hits.map((f) => f.properties.key))], stopFilter: filter, station: null };
  applyFilters();
  if (hits.length) map.fitBounds(boundsOf(hits.map((f) => f.geometry.coordinates)), { padding: 120, maxZoom: 17 });
  else if (item.lat !== null) map.flyTo({ center: [item.lon, item.lat], zoom: 16 });
  loadSelection({ stop: item.name });
  if (hits.length) showDetail({ kind: "stop", key: hits[0].properties.key, seq: hits[0].properties.sequence });
}

function clearSelection() {
  findInput.value = "";
  closeResults();
  closeDetail();
  if (!data) return;
  resetOverlays();
  highlight = { keys: [], stopFilter: null, station: null };
  applyFilters();
  if (data.bounds) map.fitBounds([[data.bounds[0], data.bounds[1]], [data.bounds[2], data.bounds[3]]], { padding: 30 });
  renderPanel(cfg.initial);
}

let results = [];
let active = -1;
let searchTimer = null;
let searchSeq = 0;

function closeResults() {
  findList.hidden = true;
  findList.replaceChildren();
  findInput.setAttribute("aria-expanded", "false");
  findInput.removeAttribute("aria-activedescendant");
  results = [];
  active = -1;
}

function setActive(i) {
  const opts = findList.querySelectorAll("[role=option]");
  if (!opts.length) return;
  active = (i + opts.length) % opts.length;
  opts.forEach((o, j) => o.setAttribute("aria-selected", j === active ? "true" : "false"));
  findInput.setAttribute("aria-activedescendant", opts[active].id);
  opts[active].scrollIntoView({ block: "nearest" });
}

function choose(i) {
  const item = results[i];
  if (!item || !data) return;
  findInput.value = item.label;
  closeResults();
  if (item.type === "route") { selectRoute(item.data.key, true); showDetail({ kind: "route", key: item.data.key }); }
  else if (item.type === "station") { selectStation(item.data.id, true); showDetail({ kind: "station", station: item.data.id }); }
  else selectStop(item.data);
}

function renderResults(res) {
  findList.replaceChildren();
  results = [];
  const groups = [
    ["Routes", res.routes.map((r) => ({ type: "route", label: r.key, main: r.route_id + " " + r.direction_label, sub: r.name, data: r }))],
    ["Stations", res.stations.map((s) => ({ type: "station", label: s.name, main: s.name, sub: s.routes + (s.routes === 1 ? " route" : " routes") + ", " + s.stops + (s.stops === 1 ? " stop" : " stops"), data: s }))],
    ["Stops", res.stops.map((s) => ({ type: "stop", label: s.name, main: s.name, sub: "Routes " + s.routes.slice(0, 6).join(", ") + (s.routes.length > 6 ? " and more" : ""), data: s }))],
  ];
  groups.forEach(([title, items], g) => {
    if (!items.length) return;
    const headId = "find-group-" + g;
    const group = el("div", { role: "group", "aria-labelledby": headId, class: "sg-combo__group" }, [el("div", { id: headId, class: "sg-combo__heading", role: "presentation", text: title })]);
    items.forEach((item) => {
      const idx = results.length;
      results.push(item);
      const opt = el("div", { role: "option", id: "find-opt-" + idx, class: "sg-combo__option", "aria-selected": "false" }, [
        el("span", { class: "sg-combo__main", text: item.main }),
        el("span", { class: "sg-combo__sub", text: item.sub }),
      ]);
      opt.addEventListener("mousedown", (e) => { e.preventDefault(); choose(idx); });
      group.appendChild(opt);
    });
    findList.appendChild(group);
  });
  const n = results.length;
  findStatus.textContent = n ? n + (n === 1 ? " result" : " results") + " available" : "No results";
  if (!n) findList.appendChild(el("div", { class: "sg-combo__empty", text: "No routes, stations or stops match" }));
  findList.hidden = false;
  findInput.setAttribute("aria-expanded", "true");
  active = -1;
}

async function runSearch() {
  const q = findInput.value.trim();
  if (!q) { closeResults(); return; }
  const seq = ++searchSeq;
  const resp = await fetch(cfg.search_url + "?" + new URLSearchParams({ q, limit: 6 }).toString());
  if (!resp.ok || seq !== searchSeq) return;
  renderResults(await resp.json());
}

findInput.addEventListener("input", () => { clearTimeout(searchTimer); searchTimer = setTimeout(runSearch, 120); });
findInput.addEventListener("keydown", (e) => {
  if (e.key === "ArrowDown") { e.preventDefault(); if (findList.hidden) runSearch(); else setActive(active + 1); }
  else if (e.key === "ArrowUp") { e.preventDefault(); setActive(active - 1); }
  else if (e.key === "Enter") { e.preventDefault(); if (results.length) choose(active >= 0 ? active : 0); }
  else if (e.key === "Escape") { closeResults(); }
});
findInput.addEventListener("blur", () => setTimeout(closeResults, 150));

map.on("load", async () => {
  addArrowImage(map);
  const resp = await fetch(cfg.map_url);
  data = await resp.json();
  ["zones", "routes", "stops", "stations", "dwells"].forEach((k) => map.addSource(k, { type: "geojson", data: data[k] }));
  map.addSource("zone", { type: "geojson", data: EMPTY });
  map.addSource("box", { type: "geojson", data: EMPTY });
  map.addLayer({ id: "zones", type: "line", source: "zones", paint: { "line-color": "#505a5f", "line-opacity": 0.35, "line-width": 1 } });
  map.addLayer({ id: "zone-fill", type: "fill", source: "zone", paint: { "fill-color": "#1d70b8", "fill-opacity": 0.06 } });
  map.addLayer({ id: "zone-line", type: "line", source: "zone", paint: { "line-color": "#1d70b8", "line-width": 2.5 } });
  map.addLayer({ id: "box-fill", type: "fill", source: "box", paint: { "fill-color": "#1d70b8", "fill-opacity": 0.08 } });
  map.addLayer({ id: "box-line", type: "line", source: "box", paint: { "line-color": "#1d70b8", "line-width": 2, "line-dasharray": [2, 1] } });
  map.addLayer({ id: "routes", type: "line", source: "routes", paint: { "line-color": ["get", "colour"], "line-width": 3, "line-opacity": 0.85 }, layout: { "line-join": "round", "line-cap": "round" } });
  map.addLayer({ id: "routes-selected", type: "line", source: "routes", filter: ["in", ["get", "key"], ["literal", []]], paint: { "line-color": ["get", "colour"], "line-width": 6 }, layout: { "line-join": "round", "line-cap": "round" } });
  map.addLayer(arrowLayer("arrows", "routes", ["all"], { minzoom: 11 }));
  map.addLayer(arrowLayer("arrows-selected", "routes", ["in", ["get", "key"], ["literal", []]], { layout: { "symbol-spacing": 70 } }));
  map.addLayer({ id: "dwells", type: "circle", source: "dwells", layout: { visibility: "none" }, paint: { "circle-radius": ["interpolate", ["linear"], ["get", "n_trips"], 1, 3, 10, 7], "circle-color": "#6f72af", "circle-opacity": 0.55, "circle-stroke-color": "#ffffff", "circle-stroke-width": 0.8 } });
  map.addLayer({ id: "stops", type: "circle", source: "stops", minzoom: 13, paint: { "circle-radius": 4, "circle-color": ["get", "colour"], "circle-stroke-color": "#ffffff", "circle-stroke-width": 1 } });
  map.addLayer({ id: "stops-selected", type: "circle", source: "stops", filter: ["==", ["get", "key"], "__none__"], paint: { "circle-radius": 5, "circle-color": ["get", "colour"], "circle-stroke-color": "#0b0c0c", "circle-stroke-width": 1.2 } });
  map.addLayer({ id: "termini", type: "circle", source: "stops", minzoom: 12, filter: ["!=", ["get", "terminus"], ""], paint: TERMINUS_PAINT });
  map.addLayer({ id: "termini-selected", type: "circle", source: "stops", filter: ["==", ["get", "key"], "__none__"], paint: TERMINUS_PAINT });
  map.addLayer({ id: "stations", type: "circle", source: "stations", minzoom: 12, layout: { visibility: "none" }, paint: STATION_PAINT });
  map.addLayer({ id: "station-selected", type: "circle", source: "stations", filter: ["==", ["get", "id"], "__none__"], paint: { ...STATION_PAINT, "circle-radius": 10, "circle-stroke-width": 3, "circle-color": "#ffdd00" } });
  if (data.bounds) map.fitBounds([[data.bounds[0], data.bounds[1]], [data.bounds[2], data.bounds[3]]], { padding: 30, duration: 0 });

  const clickable = ["station-selected", "stations", "termini-selected", "stops-selected", "stops", "termini", "dwells", "routes-selected", "routes"];
  const hitsAt = (point) => {
    const layers = clickable.filter((id) => map.getLayer(id) && map.getLayoutProperty(id, "visibility") !== "none");
    const hits = map.queryRenderedFeatures([[point.x - 4, point.y - 4], [point.x + 4, point.y + 4]], { layers });
    hits.sort((a, b) => layers.indexOf(a.layer.id) - layers.indexOf(b.layer.id));
    return hits;
  };
  map.on("click", (e) => {
    if (drawing) return;
    const hits = hitsAt(e.point);
    if (!hits.length) return;
    const f = hits[0];
    const p = f.properties;
    if (f.layer.id.startsWith("station")) { selectStation(p.id, false); showDetail({ kind: "station", station: p.id }); }
    else if (f.layer.id.startsWith("stops") || f.layer.id.startsWith("termini")) showDetail({ kind: "stop", key: p.key, seq: p.sequence });
    else if (f.layer.id === "dwells") showDetail({ kind: "dwell", key: p.key, n_trips: p.n_trips, median_duration_s: typeof p.median_duration_s === "number" ? p.median_duration_s : null });
    else { selectRoute(p.key, false); showDetail({ kind: "route", key: p.key }); }
  });
  map.on("mousemove", (e) => {
    if (drawing) {
      if (!boxStart) return;
      const a = boxStart, b = e.lngLat;
      const ring = [[a.lng, a.lat], [b.lng, a.lat], [b.lng, b.lat], [a.lng, b.lat], [a.lng, a.lat]];
      map.getSource("box").setData({ type: "FeatureCollection", features: [{ type: "Feature", geometry: { type: "Polygon", coordinates: [ring] }, properties: {} }] });
      return;
    }
    map.getCanvas().style.cursor = hitsAt(e.point).length ? "pointer" : "";
  });
  map.on("mousedown", (e) => { if (drawing) { boxStart = e.lngLat; e.preventDefault(); } });
  map.on("mouseup", (e) => {
    if (!drawing || !boxStart) return;
    const a = boxStart;
    boxStart = null;
    setDrawing(false);
    selectBox(a, e.lngLat);
  });
  await setVisibility();
  document.getElementById("map").setAttribute("data-ready", "true");
});

function setDrawing(on) {
  drawing = on;
  drawButton.setAttribute("aria-pressed", on ? "true" : "false");
  drawButton.textContent = on ? "Drag on the map to draw" : "Draw a box";
  if (on) { map.dragPan.disable(); map.getCanvas().style.cursor = "crosshair"; }
  else { map.dragPan.enable(); map.getCanvas().style.cursor = ""; }
}

document.querySelectorAll("input[name=layer]").forEach((input) => input.addEventListener("change", () => {
  if (input.checked) visible.add(input.value); else visible.delete(input.value);
  setVisibility();
}));
document.querySelectorAll("input[name=direction]").forEach((input) => input.addEventListener("change", () => {
  if (input.checked) { direction = input.value; applyFilters(); }
}));
drawButton.addEventListener("click", () => setDrawing(!drawing));
clearButton.addEventListener("click", clearSelection);
zoneSelect.addEventListener("change", () => { if (data) selectZone(zoneSelect.value); });
document.addEventListener("keydown", (e) => { if (e.key === "Escape" && drawing) setDrawing(false); });
