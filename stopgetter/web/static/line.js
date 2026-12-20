import { TERMINUS_PAINT, addArrowImage, arrowLayer, maplibregl } from "./maplayers.js";

(function () {
  var dataEl = document.getElementById("route-data");
  if (!dataEl) return;
  var data = JSON.parse(dataEl.textContent);
  var colours = data.colours;
  var STYLE = "https://tiles.openfreemap.org/styles/positron";

  function point(lat, lon, props) {
    return { type: "Feature", geometry: { type: "Point", coordinates: [lon, lat] }, properties: props };
  }
  function line(coords, props) {
    return { type: "Feature", geometry: { type: "LineString", coordinates: coords.map(function (c) { return [c[1], c[0]]; }) }, properties: props };
  }
  function collection(features) { return { type: "FeatureCollection", features: features }; }

  var resolved = [];
  var errors = [];
  var seqs = data.stops.map(function (s) { return s.sequence; });
  var firstSeq = Math.min.apply(null, seqs);
  var lastSeq = Math.max.apply(null, seqs);
  data.stops.forEach(function (s) {
    if (s.lat === null) return;
    resolved.push(point(s.lat, s.lon, {
      terminus: s.sequence === firstSeq ? "first" : (s.sequence === lastSeq ? "last" : ""),
      sequence: s.sequence, name: s.name, matched: s.matched_name,
      label: (s.sequence === firstSeq ? "Start: " : "End: ") + (s.station_name || s.matched_name || s.name), status: s.status,
      colour: colours[s.status] || "#505a5f", error: s.along_error_m, correct: s.correct
    }));
    if (s.correct === false && s.truth_lat !== null) {
      errors.push(line([[s.lat, s.lon], [s.truth_lat, s.truth_lon]], { status: s.status }));
    }
  });
  var truthStops = collection(data.truth_stops.map(function (t) { return point(t.lat, t.lon, { sequence: t.sequence, name: t.name }); }));
  var inputStops = collection(data.input_stops.map(function (t) { return point(t.lat, t.lon, { sequence: t.sequence, name: t.name }); }));
  var dwells = collection(data.dwells.map(function (d) { return point(d.lat, d.lon, { n_trips: d.n_trips }); }));
  var shapes = [];
  if (data.truth_shape.length) shapes.push(line(data.truth_shape, { kind: "truth" }));
  if (data.generated_shape.length) shapes.push(line(data.generated_shape, { kind: "generated" }));

  var bounds = new maplibregl.LngLatBounds();
  data.truth_shape.concat(data.generated_shape).forEach(function (c) { bounds.extend([c[1], c[0]]); });
  data.stops.forEach(function (s) { if (s.lat !== null) bounds.extend([s.lon, s.lat]); });

  var map = new maplibregl.Map({ container: "map", style: STYLE, bounds: bounds.isEmpty() ? undefined : bounds, fitBoundsOptions: { padding: 40 }, attributionControl: false });
  map.addControl(new maplibregl.NavigationControl({ showCompass: false }), "top-right");
  map.addControl(new maplibregl.AttributionControl({
    compact: true,
    customAttribution: '<a href="https://openfreemap.org" target="_blank" rel="noreferrer">OpenFreeMap</a> · © <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noreferrer">OpenStreetMap</a> contributors'
  }));

  map.on("load", function () {
    map.addSource("shapes", { type: "geojson", data: collection(shapes) });
    map.addSource("errors", { type: "geojson", data: collection(errors) });
    map.addSource("truth-stops", { type: "geojson", data: truthStops });
    map.addSource("input-stops", { type: "geojson", data: inputStops });
    map.addSource("dwells", { type: "geojson", data: dwells });
    map.addSource("resolved", { type: "geojson", data: collection(resolved) });
    map.addLayer({ id: "truth-shape", type: "line", source: "shapes", filter: ["==", ["get", "kind"], "truth"], paint: { "line-color": "#0b0c0c", "line-opacity": 0.25, "line-width": 7 }, layout: { "line-join": "round", "line-cap": "round" } });
    map.addLayer({ id: "generated-shape", type: "line", source: "shapes", filter: ["==", ["get", "kind"], "generated"], paint: { "line-color": "#1d70b8", "line-width": 2.5 }, layout: { "line-join": "round" } });
    addArrowImage(map);
    map.addLayer(arrowLayer("generated-arrows", "shapes", ["==", ["get", "kind"], "generated"], { layout: { "symbol-spacing": 80 } }));
    map.addLayer({ id: "errors", type: "line", source: "errors", paint: { "line-color": "#d4351c", "line-width": 2 } });
    map.addLayer({ id: "dwells", type: "circle", source: "dwells", paint: { "circle-radius": 3, "circle-color": "#28a197", "circle-opacity": 0.35 } });
    map.addLayer({ id: "input-stops", type: "circle", source: "input-stops", paint: { "circle-radius": 3, "circle-color": "#b1b4b6", "circle-stroke-color": "#505a5f", "circle-stroke-width": 0.5 } });
    map.addLayer({ id: "truth-stops", type: "circle", source: "truth-stops", paint: { "circle-radius": 6, "circle-color": "rgba(0,0,0,0)", "circle-stroke-color": "#0b0c0c", "circle-stroke-width": 1.5 } });
    map.addLayer({ id: "resolved", type: "circle", source: "resolved", paint: { "circle-radius": 4.5, "circle-color": ["get", "colour"], "circle-stroke-color": "#ffffff", "circle-stroke-width": 1 } });
    map.addLayer({ id: "termini", type: "circle", source: "resolved", filter: ["!=", ["get", "terminus"], ""], paint: TERMINUS_PAINT });
    map.addLayer({
      id: "termini-labels", type: "symbol", source: "resolved", filter: ["!=", ["get", "terminus"], ""],
      layout: { "text-field": ["get", "label"], "text-font": ["Noto Sans Bold"], "text-size": 13, "text-anchor": "left", "text-offset": [0.9, 0], "text-allow-overlap": true, "text-max-width": 30 },
      paint: { "text-color": "#0b0c0c", "text-halo-color": "#ffffff", "text-halo-width": 2 }
    });

    var popup = new maplibregl.Popup({ closeButton: false, closeOnClick: false, offset: 8 });
    function describe(p) {
      var lines = ["<strong>" + p.sequence + ". " + escapeHtml(p.name) + "</strong>"];
      if (p.status) lines.push("Status: " + p.status);
      if (p.matched) lines.push("Matched to: " + escapeHtml(p.matched));
      if (p.error !== undefined && p.error !== null && p.error !== "null") lines.push("Along-route error: " + Math.round(p.error) + " m");
      return lines.join("<br>");
    }
    ["resolved", "truth-stops", "input-stops"].forEach(function (layer) {
      map.on("mouseenter", layer, function (e) {
        map.getCanvas().style.cursor = "pointer";
        var f = e.features[0];
        var p = Object.assign({}, f.properties);
        if (layer === "truth-stops") p.status = "truth";
        if (layer === "input-stops") p.status = "input coordinate";
        popup.setLngLat(f.geometry.coordinates).setHTML(describe(p)).addTo(map);
      });
      map.on("mouseleave", layer, function () { map.getCanvas().style.cursor = ""; popup.remove(); });
    });
    applyFilter();
  });

  function escapeHtml(s) {
    return String(s || "").replace(/[&<>"']/g, function (c) { return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]; });
  }

  var boxes = Array.prototype.slice.call(document.querySelectorAll("input[name='status-filter']"));
  var onlyWrong = document.getElementById("only-wrong");

  function applyFilter() {
    var allowed = boxes.filter(function (b) { return b.checked; }).map(function (b) { return b.value; });
    var wrongOnly = onlyWrong && onlyWrong.checked;
    var filter = ["all", ["in", ["get", "status"], ["literal", allowed]]];
    if (wrongOnly) filter.push(["==", ["get", "correct"], false]);
    if (map.getLayer("resolved")) map.setFilter("resolved", filter);
    if (map.getLayer("errors")) map.setFilter("errors", ["in", ["get", "status"], ["literal", allowed]]);
    document.querySelectorAll("#stop-table tbody tr").forEach(function (row) {
      var ok = allowed.indexOf(row.getAttribute("data-status")) !== -1;
      if (wrongOnly && row.getAttribute("data-correct") !== "false") ok = false;
      row.hidden = !ok;
    });
  }
  boxes.forEach(function (b) { b.addEventListener("change", applyFilter); });
  if (onlyWrong) onlyWrong.addEventListener("change", applyFilter);
})();
