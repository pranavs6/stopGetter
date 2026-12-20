import { addArrowImage, arrowLayer, createMap, el, fill, maplibregl } from "./maplayers.js";

const cfg = JSON.parse(document.getElementById("station-data").textContent);
const payload = cfg.station;
const map = createMap("map");
const popup = new maplibregl.Popup({ offset: 8, maxWidth: "320px" });
const lineUrl = (routeId, dir) => fill(cfg.line_url, { __ROUTE__: routeId, __DIR__: dir });

function show(lngLat, node) {
  popup.setLngLat(lngLat).setDOMContent(node).addTo(map);
}

map.on("load", () => {
  addArrowImage(map);
  map.addSource("routes", { type: "geojson", data: payload.routes });
  map.addSource("stops", { type: "geojson", data: payload.stops });
  map.addLayer({ id: "routes", type: "line", source: "routes", paint: { "line-color": ["get", "colour"], "line-width": 4, "line-opacity": 0.8 }, layout: { "line-join": "round", "line-cap": "round" } });
  map.addLayer(arrowLayer("arrows", "routes", ["all"], { layout: { "symbol-spacing": 60 } }));
  map.addLayer({ id: "stops", type: "circle", source: "stops", paint: { "circle-radius": 6, "circle-color": ["get", "colour"], "circle-stroke-color": "#0b0c0c", "circle-stroke-width": 1.5 } });
  if (payload.bounds) map.fitBounds([[payload.bounds[0], payload.bounds[1]], [payload.bounds[2], payload.bounds[3]]], { padding: 60, maxZoom: 17, duration: 0 });
  map.on("click", (e) => {
    const stops = map.queryRenderedFeatures(e.point, { layers: ["stops"] });
    if (stops.length) {
      const p = stops[0].properties;
      show(e.lngLat, el("div", {}, [
        el("strong", { text: p.sequence + ". " + p.name }),
        el("br"), "Route " + p.key + ", status " + p.status,
        el("br"), el("a", { class: "govuk-link", href: lineUrl(p.route_id, p.direction), text: "Open the route page" }),
      ]));
      return;
    }
    const routes = map.queryRenderedFeatures(e.point, { layers: ["routes"] });
    if (routes.length) {
      const p = routes[0].properties;
      show(e.lngLat, el("div", {}, [
        el("strong", { text: "Route " + p.key + ", " + p.direction_label }),
        el("br"), p.name,
        el("br"), el("a", { class: "govuk-link", href: lineUrl(p.route_id, p.direction), text: "Open the route page" }),
      ]));
    }
  });
  ["stops", "routes"].forEach((layer) => {
    map.on("mouseenter", layer, () => { map.getCanvas().style.cursor = "pointer"; });
    map.on("mouseleave", layer, () => { map.getCanvas().style.cursor = ""; });
  });
  document.getElementById("map").setAttribute("data-ready", "true");
});
