# Reference

## Quick start

You need Python 3.11 or newer, and a local OSRM server with a London extract built with the bus profile, on port 5050. Do not point the tool at the public OSRM demo server: its usage policy does not allow this kind of traffic.

### 1. Python

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e ".[test]"
pytest -q
```

The tests use a fake OSRM client, so they do not need a server.

### 2. OSRM with the bus profile

Download `greater-london-latest.osm.pbf` from [Geofabrik](https://download.geofabrik.de/europe/united-kingdom/england/greater-london.html) into `osrm-data/`. Then pick one of the two options below.

**Native (macOS, Homebrew):**

```bash
brew install osrm-backend
cp osrm/bus.lua osrm-data/
ln -s "$(brew --prefix)/share/osrm-backend/profiles/lib" osrm-data/lib
cd osrm-data
osrm-extract -p bus.lua greater-london-latest.osm.pbf
osrm-partition greater-london-latest.osrm
osrm-customize greater-london-latest.osrm
osrm-routed --algorithm mld --port 5050 greater-london-latest.osrm
```

The profile loads OSRM's shared `lib/` helpers, hence the link. Several cities can share port 5050 only if they share one extract; otherwise give each city its own port in `config.yaml`. To compare with the car profile, build a second copy with `car.lua` and serve it on another port.

**Docker:**

```bash
docker compose up
```

The first start prepares the extract with `osrm/bus.lua`, which takes a few minutes. After that the server listens on `http://localhost:5050`.

### 3. Run

```bash
python -m stopgetter validate --all
python -m stopgetter run --all
python -m stopgetter serve
```

`run` writes `generated/<city>.geojson`, `generated/<city>/metrics.json` and `generated/<city>/report.pdf` for `london` and `london_synthetic`. `serve` starts the dashboard at <http://127.0.0.1:8050>.

### Commands

| Command | What it does |
|---|---|
| `validate --city X` or `--all` | Reads and checks the input files and lists every problem found. Exits non-zero on errors. |
| `run --city X` or `--all` | Processes the city and writes outputs. Cities run in parallel processes; routes within a city run in parallel threads. `--no-gps` ignores `gps.csv`. `--no-report` skips the PDF. `--appendix` adds the technical appendix to the city PDF. |
| `report --city X [--appendix]` | Writes the city PDF from the latest run. |
| `report --city X --line 24 [--direction 0]` | Writes one-page line PDFs to `generated/X/lines/24_0.pdf`. |
| `serve [--port 8050]` | Starts the dashboard. |

Global options are `--config path/to/config.yaml` and `-v` for debug logging. If OSRM is not reachable, `run` stops with exit code 2 and says so.

### Rebuilding the London sample

The London input files are committed. To rebuild them:

```bash
python -m tools.london fetch
python -m tools.london build
python -m tools.zones
```

`fetch` calls the TfL Unified API (no key needed, one request every 0.5 s, responses cached in `tools/.cache/tfl`). It keeps unbranched lines that stay inside the OSRM extract. `build` writes `ingest/london_synthetic/*.csv` from the cache, including the synthetic GPS. `tools.zones` writes London borough boundaries to `zones.geojson` for the dashboard's zone filter. The real GPS for `ingest/london` comes from the Bus Open Data Service, described next. The core package never imports `tools/`.

## Inputs

Each city has a folder `ingest/<city>/` of plain CSV files. Only `stops.csv` is required.

### `stops.csv` (required)

One row per stop per route direction, in order.

| Column | Type | Notes |
|---|---|---|
| `route_id` | text | Route identifier, as in GTFS `route_id`. |
| `direction` | integer | 0 or 1 is usual; any integer works. On the dashboard 0 is shown as outbound and 1 as inbound. |
| `stop_sequence` | integer | Order along the route. Must increase within a route direction. |
| `stop_id` | text | Your identifier. Can be blank. A row without coordinates can borrow them from another row with the same `stop_id`. |
| `stop_name` | text | Name as written in your list. |
| `lat`, `lon` | decimal degrees | Can be blank or wrong. They are used as a hint, never trusted blindly. |
| `stage_name` | text, optional | An alternative name, for example a timetable stage or fare stage. |
| `parent_station` | text, optional | The station this stop belongs to, as in GTFS `parent_station`. Blank means "work it out". |

### `gps.csv` (optional, strongly recommended)

| Column | Type | Notes |
|---|---|---|
| `route_id` | text | Must exist in `stops.csv`. |
| `trip_id` | text | One vehicle run. Partial runs are fine. |
| `timestamp` | Unix seconds or ISO 8601 | |
| `lat`, `lon` | number | Decimal degrees, or integers in micro-degrees or degrees × 10^7. |
| `direction` | integer, optional | If missing, each trip's direction is worked out from the order in which it passes known stops. |

### `refs.csv` (optional)

Reference stop locations from any source, combined into one file.

| Column | Type | Notes |
|---|---|---|
| `ref_id` | text | |
| `name` | text | |
| `lat`, `lon` | decimal degrees | Rows whose coordinate is shared by three or more different names are treated as placeholders and dropped. |
| `source` | text | Free text, reported in the output. |
| `parent_station` | text, optional | Station id. Used for a stop matched to this row when `stops.csv` gives none. |

### `truth.csv` and `truth_shapes.csv` (optional)

If both are present, the run is evaluated automatically.

| File | Columns |
|---|---|
| `truth.csv` | `route_id, direction, stop_sequence, stop_name, lat, lon`, matched to `stops.csv` on route, direction and sequence |
| `truth_shapes.csv` | `route_id, direction, point_sequence, lat, lon` |

### `zones.geojson` (optional)

Polygons with a `name` property, for example boroughs or depots. The dashboard can then filter to the routes and stops inside one zone, and the city PDF draws them faintly behind the routes.

### Validation

The following are **errors**, and the run stops:

- missing columns
- non-integer `direction` or `stop_sequence`
- duplicate or out-of-order sequences
- route directions with fewer than two stops
- GPS or truth rows for routes not in `stops.csv`
- truth rows without coordinates

The following are **warnings**, and the run continues:

- unusable coordinates (blanked)
- placeholder coordinates (blanked)
- stops without names
- unreadable GPS rows (dropped)

## Outputs

All outputs are written atomically: to a temporary file first, then renamed into place.

### `generated/<city>.geojson`

A GeoJSON FeatureCollection. Every feature has a `feature_type`.

**`stop`** (Point; geometry is null if a stop could not be placed)

| Property | Meaning |
|---|---|
| `route_id`, `direction`, `stop_sequence`, `stop_id`, `stop_name` | From `stops.csv`. |
| `status` | `matched`, `stage`, `fuzzy`, `dwell`, `interpolated` or `unresolved`. |
| `confidence` | 0 to 1. A heuristic from the match tier and the offset from the shape; not calibrated. |
| `source` | Where the coordinate came from: a `refs.csv` source, `given` (the stop list itself), `gps` for dwells, or blank for interpolated stops. |
| `method` | For example `exact_name`, `fuzzy_name`, `along_gps_shape`, `gps_dwell`. |
| `matched_name`, `ref_id`, `n_candidates`, `offset_from_shape_m`, `note` | Detail for review. |
| `parent_station` | Station id: given in the inputs, or derived (`auto-…`). Null for unresolved stops. |
| `station_name` | Display name of the station. |
| `station_source` | `given` (from `stops.csv` or `refs.csv`) or `derived` (clustered by name and distance). |
| `along_route_error_m`, `correct` | Only when ground truth is present. |

**`shape`** (LineString)

| Property | Meaning |
|---|---|
| `route_id`, `direction` | |
| `shape_source` | `gps` (map-matched trips), `stops_osrm` (routed through the stops) or `stops_straight` (fallback). |
| `shape_score` | Agreement of the chosen trip with the other trips, 0 to 1. |
| `chosen_trip` | The trip the shape is built on. |
| `trips_stitched` | How many other trips extended it at either end. |
| `trips_available`, `trips_matched`, `match_confidence`, `length_m` | |

**`dwell`** (Point): consensus GPS dwells, with `n_trips` and `median_duration_s`.

### `generated/<city>/`

| File | Contents |
|---|---|
| `metrics.json` | Run time, input summary and validation issues, status counts, per-route results with trip scores, the evaluation (overall, development and held-out splits, by status) and all thresholds used. |
| `report.pdf` | City report. |
| `lines/<route>_<direction>.pdf` | One-page line reports, written on request. |

## Adding a city

1. Create `ingest/<city>/` with `stops.csv`, and ideally `gps.csv` and `refs.csv`.
2. Add one line under `cities:` in `config.yaml`:
   ```yaml
   chennai: {ingest: ingest/chennai, osrm: "http://localhost:5051"}
   ```
3. Run `python -m stopgetter validate --city chennai`, then `run --city chennai`.

Each city can use its own OSRM server. Optional keys on the city line:

| Key | Meaning |
|---|---|
| `overrides` | Per-city settings, for example `{resolve: {kerb_side: right}}` for right-hand traffic. |
| `note` | Shown on the city's reports. |
| `dev_routes` | Lines used for tuning; evaluation is then split into development and held-out results. |
| `group`, `gps` | Cities in the same `group` are the same network with different GPS sources. The dashboard shows a switch between them, labelled with each city's `gps` value (for London, `real` and `synthetic`). |

## Dashboard and reports

`python -m stopgetter serve` starts a small Flask app styled with GOV.UK Frontend components (summary lists, tags, tables, details). It has no GOV.UK branding. It is a data viewer for routes, stops, stations and shapes:

- **City map** (the home page for each city):
  - a bird's-eye MapLibre map of every route, coloured by result, with arrows showing the direction of travel and the first and last stop marked
  - one search box for routes, stops and stations, with grouped results and full keyboard support; choosing a result zooms to it and highlights it
  - a zone filter (from `zones.geojson`) and "Draw a box" to select an area
  - layer switches for routes, stops, stations, GPS dwells and the ground truth, and an outbound / inbound / both filter
  - a side panel: click any route, stop or station to see all its properties, with links between a stop, its route and its station
  - a switch between real and synthetic GPS for London
- **All routes:** a sortable, filterable table of every route direction with its result, accuracy and main reason for errors, plus run details, thresholds and input checks.
- **Stations:** a sortable, filterable list; each station page shows its member stops, the routes that serve it in each direction, a map, and each stop's status and accuracy.
- **Line page:** the true shape, the generated shape with direction arrows, true stops, input coordinates and resolved stops coloured by status, red lines from each wrong stop to its true position, status filters and the stop table.
- **Download PDF report** (city) and **Download line PDF** buttons.

The PDFs are printed by headless Chrome from print-only HTML pages with A4 layout. Their maps are inline SVG, so they need no map tiles. Chrome or Chromium must be installed; set `report.chrome_path` if it is not in the default location.

The city PDF is written for a manager first:

- **Page one:** the run date and what the tool does; four headline numbers (stops within 50 m along the route, route shapes matching, stops unresolved, run time), each with the held-out figure underneath; a bird's-eye map of every route coloured good, partly wrong or failed, with direction arrows; a small table comparing real and synthetic GPS, the bus and car profiles, and the new and old stop search, when those numbers exist (from the other city in the same `group` and from `generated/comparison.json`); and three lines: what works, where it fails, and the next fix.
- **Page two:** every route direction, worst first, with its number, direction, from and to names, stops, stop accuracy, shape match and result.
- **The five weakest route directions,** each with a small map and its main reason for errors.
- **An optional technical appendix** with the split results, the before-and-after table, accuracy by status, failure reasons, method, thresholds and input checks. It is off by default; turn it on with `report.appendix: true`, `--appendix`, or `?appendix=1` on the dashboard's PDF link.

Line PDFs keep the full detail for one route direction: full stop names, what each was matched to, its station, status, confidence and error, and a map with direction arrows.

The map tiles on the dashboard come from OpenFreeMap. The PDFs make no network requests.

## Configuration

`config.yaml` holds global settings, followed by one line per city. Unknown keys are rejected, so a typo fails loudly. The main settings:

| Key | Default | Meaning |
|---|---|---|
| `workers` | 4 | Threads per city for route processing. The committed `config.yaml` uses 10. |
| `osrm.max_table_size` | 100 | Must not exceed the server's `--max-table-size`. |
| `osrm.approach` | curb | `curb` makes OSRM arrive on the kerb side; `unrestricted` turns it off. |
| `names.fuzzy_cutoff` | 0.75 | Minimum name similarity for a fuzzy match. |
| `names.abbreviations` | | Expanded before comparing names. |
| `resolve.gps_max_offset_m` | 60 | Candidates further than this from the GPS shape are dropped. |
| `resolve.kerb_side` | left | `left`, `right` or `none`. |
| `resolve.max_centroid_distance_m`, `centroid_window` | 5000, 3 | Centroid filter (search without a shape). |
| `resolve.detour_factor`, `detour_min_m` | 3, 800 | Detour check (search without a shape). |
| `search.method` | shape | `shape` searches along the GPS shape; `road` uses the road-distance Viterbi search everywhere. |
| `search.window` | 4 | How many stops ahead the search looks when a stop is skipped. |
| `search.skip_penalty_m` | 400 | Cost of skipping a stop. |
| `search.lateral_weight`, `dwell_weight`, `hint_weight` | 1, 1.5, 0.1 | Weights for sideways offset, distance to a GPS dwell, and distance to the given coordinate. |
| `search.consistency_weight`, `road_weight` | 0.5, 0.05 | Weights for the road-versus-shape mismatch and for road distance. |
| `interpolate.dwell_snap_m` | 200 | How far a gap-filled stop may move to reach a GPS dwell. |
| `gps.dwell_eps_m`, `dwell_min_samples`, `dwell_min_duration_s` | 25, 2, 10 | DBSCAN dwell settings. |
| `gps.match_max_points`, `match_radius_m` | 100, 30 | Map matching settings. |
| `gps.spur_support_share` | 0.5 | Share of other trips that must confirm an excursion for it to be kept. |
| `gps.agreement`, `support_share` | median, 0 | How trips are scored to pick the shape: `support` counts the share of a trip's length that `support_share` of the other trips also drive; `median` uses pairwise medians. The committed `config.yaml` uses `support` and 0.4. |
| `gps.consensus_min_trip_share` | 0.4 | Share of trips a dwell must appear on to count as stop evidence. 0.1 for the real London GPS. |
| `gps.stitch`, `stitch_min_overlap_m`, `stitch_min_gain_m`, `stitch_end_m` | true, 300, 200, 60 | Extending the shape with partial trips. |
| `stations.cluster_m` | 250 | Largest distance between two stops of one derived station. |
| `evaluate.along_route_tolerance_m` | 50 | The 50 m rule. |
| `evaluate.shape_tolerance_m`, `shape_match_threshold` | 30, 0.9 | Shape match rule. |
| `report.appendix` | false | Add the technical appendix to city PDFs. |

## Project layout

```
config.yaml                 global settings and one line per city
ingest/london/              London inputs with real GPS from BODS
ingest/london_synthetic/    the same inputs with synthetic GPS
generated/                  outputs (the London GeoJSON, metrics and PDFs are committed)
osrm/bus.lua                OSRM bus profile
stopgetter/
  cli.py                    validate | run | report | serve
  config.py                 settings dataclasses and config loading
  inputs.py                 CSV loading and validation
  names.py                  name normalisation and fuzzy lookup
  spatial.py                distances, local projection, polyline projection
  osrm.py                   OSRM client (table, route, match, nearest)
  gps.py                    cleaning, map matching, excursions, trip scoring, stitching, dwells
  resolve.py                candidates, filters, road-distance Viterbi, order and detour checks
  search.py                 search along the GPS shape
  interpolate.py            gap filling
  stations.py               station grouping
  evaluate.py               along-route and shape scoring
  output.py                 GeoJSON features and atomic writes
  pipeline.py               per-city and multi-city runs
  report.py                 print HTML and PDF via headless Chrome
  web/                      Flask app, templates, MapLibre scripts and styles
tools/
  london.py, tfl.py, sample.py   TfL fetcher and the degraded London sample
  bods.py                   BODS SIRI-VM live collector
  bods_archive.py           archived BODS GTFS-realtime parser and trip assignment
  zones.py                  London borough boundaries
tests/                      pytest suite with a fake OSRM client
docker-compose.yml          OSRM with the bus profile and a Greater London extract
```

## Data sources and licences

- Stops, stop hierarchy and route lines: [TfL Unified API](https://api.tfl.gov.uk/), powered by TfL Open Data. Contains OS data © Crown copyright and database rights.
- Real vehicle positions: [Bus Open Data Service](https://data.bus-data.dft.gov.uk/), Department for Transport, and the archive of its GTFS-realtime feed kept by Open Innovations, both under the Open Government Licence v3.0.
- Borough boundaries: Office for National Statistics, under the Open Government Licence v3.0. Contains OS data © Crown copyright and database right.
- Road network: © OpenStreetMap contributors, via Geofabrik, under the ODbL.
- Map tiles on the dashboard: OpenFreeMap, © OpenMapTiles, © OpenStreetMap contributors.
