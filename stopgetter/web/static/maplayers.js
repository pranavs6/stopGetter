import * as maplibregl from "https://cdn.jsdelivr.net/npm/maplibre-gl@6.10.0/dist/maplibre-gl.mjs";

export { maplibregl };

export const STYLE = "https://tiles.openfreemap.org/styles/positron";
export const EMPTY = { type: "FeatureCollection", features: [] };
export const ATTRIBUTION = '<a href="https://openfreemap.org" target="_blank" rel="noreferrer">OpenFreeMap</a> · © <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noreferrer">OpenStreetMap</a> contributors';

export function createMap(container, options) {
  const map = new maplibregl.Map({ container, style: STYLE, center: [-0.12, 51.5], zoom: 10, attributionControl: false, ...(options || {}) });
  map.addControl(new maplibregl.NavigationControl({ showCompass: false }), "top-right");
  map.addControl(new maplibregl.AttributionControl({ compact: true, customAttribution: ATTRIBUTION }));
  return map;
}

export function addArrowImage(map) {
  if (map.hasImage("sg-arrow")) return;
  const size = 40;
  const canvas = document.createElement("canvas");
  canvas.width = size;
  canvas.height = size;
  const ctx = canvas.getContext("2d");
  ctx.lineCap = "round";
  ctx.lineJoin = "round";
  const path = () => { ctx.beginPath(); ctx.moveTo(14, 10); ctx.lineTo(26, 20); ctx.lineTo(14, 30); };
  path();
  ctx.strokeStyle = "#ffffff";
  ctx.lineWidth = 9;
  ctx.stroke();
  path();
  ctx.strokeStyle = "#0b0c0c";
  ctx.lineWidth = 4;
  ctx.stroke();
  map.addImage("sg-arrow", ctx.getImageData(0, 0, size, size), { pixelRatio: 2 });
}

export function arrowLayer(id, source, filter, extra) {
  return {
    id,
    type: "symbol",
    source,
    filter: filter || ["all"],
    layout: {
      "symbol-placement": "line",
      "symbol-spacing": 110,
      "icon-image": "sg-arrow",
      "icon-size": 0.8,
      "icon-rotation-alignment": "map",
      "icon-allow-overlap": true,
      "icon-ignore-placement": true,
      ...((extra && extra.layout) || {}),
    },
    paint: { "icon-opacity": 0.9, ...((extra && extra.paint) || {}) },
    ...(extra && extra.minzoom !== undefined ? { minzoom: extra.minzoom } : {}),
  };
}

export const TERMINUS_PAINT = {
  "circle-radius": 6,
  "circle-color": ["match", ["get", "terminus"], "first", "#ffffff", "#0b0c0c"],
  "circle-stroke-color": ["match", ["get", "terminus"], "first", "#0b0c0c", "#ffffff"],
  "circle-stroke-width": ["match", ["get", "terminus"], "first", 3, 2],
};

export const STATION_PAINT = {
  "circle-radius": ["interpolate", ["linear"], ["zoom"], 10, 3, 14, 6, 17, 9],
  "circle-color": "#ffffff",
  "circle-stroke-color": "#0b0c0c",
  "circle-stroke-width": ["interpolate", ["linear"], ["zoom"], 10, 1.2, 14, 2.2],
};

export function el(tag, attrs, children) {
  const node = document.createElement(tag);
  Object.entries(attrs || {}).forEach(([k, v]) => {
    if (v === null || v === undefined || v === false) return;
    if (k === "text") node.textContent = v;
    else node.setAttribute(k, v === true ? "" : v);
  });
  (children || []).forEach((c) => {
    if (c === null || c === undefined || c === false) return;
    node.appendChild(typeof c === "string" ? document.createTextNode(c) : c);
  });
  return node;
}

export function boundsOf(coords) {
  const b = new maplibregl.LngLatBounds();
  coords.forEach((c) => b.extend(c));
  return b;
}

export function fill(pattern, values) {
  let out = pattern;
  Object.entries(values).forEach(([k, v]) => { out = out.replace(k, encodeURIComponent(String(v))); });
  return out;
}

export function pct(v) { return v === null || v === undefined ? "n/a" : (100 * v).toFixed(1) + "%"; }
export function metres(v) { return v === null || v === undefined ? "n/a" : Math.round(v) + " m"; }

export function summaryList(rows) {
  return el("dl", { class: "govuk-summary-list govuk-summary-list--no-border sg-summary" }, rows.map(([k, v]) =>
    el("div", { class: "govuk-summary-list__row" }, [
      el("dt", { class: "govuk-summary-list__key", text: k }),
      el("dd", { class: "govuk-summary-list__value", text: v }),
    ])));
}
