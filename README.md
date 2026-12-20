# stopgetter

Messy bus stop lists and bus GPS in, clean stop positions and route shapes out.

![London, every route coloured by result](docs/img/map.png)

A from-scratch rewrite of a pipeline I built at work, which generated 3,000+ bus routes for Chennai (85% of routes matched the path buses actually drove, stops within 50 m along the route). This version runs on plain files and is evaluated on London.

## Results

London: 18 TfL lines, 36 route directions, 1,499 stops, stop lists deliberately degraded. A stop is correct if it is within 50 m of the true stop, measured along the route. Tuned on 6 lines, the other 12 held out.

| GPS | Stops correct | Held-out | Shapes matching |
|---|---|---|---|
| Real, Bus Open Data Service, 16 Dec 2026 | 88.3% | 89.0% | 94.4% |
| Synthetic | 91.1% | 90.2% | 97.2% |
| None | 86.1% | 85.3% | 19.4% |

What moved the numbers:

- Bus routing profile instead of car: shapes 77.8% → 97.2%
- Stitching partial GPS trips: real-GPS stops 59.7% → 80.4%
- Searching along the GPS shape instead of by road distance: held-out stops 88.7% → 90.3%

Full breakdown in [docs/results.md](docs/results.md).

## How it works

1. **Shape from GPS.** Clean each trip, map-match it with OSRM on a bus profile, stitch fragments, keep the trip the others agree with.
2. **Candidates per stop.** The given coordinate, exact, stage and fuzzy name matches from reference stops, and places buses actually dwelled.
3. **Pick one per stop.** Dynamic programming along the shape: forward only, can skip a stop, costs for distance off the shape and for road vs along-shape distance mismatch.
4. **Fill and score.** Skipped stops are placed along the shape, then everything is scored against truth with the 50 m along-route rule.

Details in [docs/method.md](docs/method.md).

## Run

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[test]"
pytest -q

docker compose up
python -m stopgetter run --all
python -m stopgetter serve
```

`docker compose up` builds and serves OSRM with the bus profile on port 5050. Native OSRM setup, all commands and the London rebuild are in [docs/reference.md](docs/reference.md).

## Add a city

1. Put `stops.csv` and `gps.csv` in `ingest/<city>/`.
2. Add a line to `config.yaml`: `chennai: {ingest: ingest/chennai, osrm: "http://localhost:5051"}`
3. `python -m stopgetter run --city chennai`

Output is one `generated/<city>.geojson` plus metrics and PDF reports. Schemas in [docs/reference.md](docs/reference.md).

## Dashboard and reports

`serve` gives a city map with search by route, stop, station or area, and a page per route. Each city and route has a PDF.

| Route page | City report |
|---|---|
| ![Route 8 outbound](docs/img/route.png) | ![City report, page 1](docs/img/report.png) |

PDFs: [London, real GPS](generated/london/report.pdf) · [London, synthetic GPS](generated/london_synthetic/report.pdf) · [route 11, Fulham to Waterloo](generated/london/lines/11_0.pdf) · [route 282, Ealing to Mount Vernon](generated/london/lines/282_0.pdf) · [route 282, Mount Vernon to Ealing](generated/london/lines/282_1.pdf)

<details>
<summary>City report, all pages</summary>

![page 1](docs/img/pages/city-1.png)
![page 2](docs/img/pages/city-2.png)
![page 3](docs/img/pages/city-3.png)

</details>

<details>
<summary>Route 11, Fulham Town Hall to Waterloo Station: good, 26 of 26 stops</summary>

![page 1](docs/img/pages/route-11-0-1.png)
![page 2](docs/img/pages/route-11-0-2.png)

</details>

<details>
<summary>Route 282, Ealing Hospital to Mount Vernon Hospital: good, 51 of 54 stops</summary>

![page 1](docs/img/pages/route-282-0-1.png)
![page 2](docs/img/pages/route-282-0-2.png)

</details>

<details>
<summary>Route 282, Mount Vernon Hospital to Ealing Hospital: partly wrong, 49 of 55 stops</summary>

![page 1](docs/img/pages/route-282-1-1.png)
![page 2](docs/img/pages/route-282-1-2.png)

</details>

## Data

TfL Unified API (TfL Open Data), Bus Open Data Service and the Open Innovations archive of it (OGL v3.0), ONS borough boundaries (OGL v3.0), OpenStreetMap via Geofabrik (ODbL). Full credits in [docs/reference.md](docs/reference.md).
