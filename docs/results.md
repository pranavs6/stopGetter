# Results

### London evaluation

> **Read this first.** The stop positions and route shapes are real TfL data. The stop lists and reference data the pipeline sees have been degraded on purpose (details below). There are two GPS sources, run as two separate cities:
>
> - **`london`: real GPS.** Vehicle positions from the Bus Open Data Service for the same lines, on Wednesday 16 December 2026 from 07:00 to 17:15 (snapshots every 30–40 s).
> - **`london_synthetic`: synthetic GPS.** Traces simulated on the true route, with noise, gaps and wrongly labelled trips.
>
> Both share the same stop lists, reference data and ground truth, so the only difference between them is the GPS.

**Ground truth.** The TfL Unified API gives the ordered stops (NaPTAN positions) and the route line for 18 unbranched bus lines inside the Greater London OSRM extract: 36 route directions and 1,499 stops.

**Degraded inputs.** `tools/london.py`, seed 42, produces:

- **Stop list:**
  - 50% of names are damaged (typos, abbreviations, word swaps, dropped words, case changes)
  - 50% of coordinates are blank
  - 35% of coordinates are moved 20–200 m
  - 5% of coordinates point at a shared depot location
  - 3% of middle stops are left out
- **Two reference sources:**
  - one with clean names and about 4 m of noise
  - one covering 60% of stops, in upper case and abbreviated, with about 12 m of noise and placeholder rows
- **Distractors:** decoy stops that share a real stop's name but sit 2–12 km away, and an alternative-name list.
- **Synthetic GPS** (`london_synthetic` only):
  - five trips per route direction, sampled every 10–30 s with 8 m noise
  - one trip with 20 m noise and extra outliers, sometimes in integer micro-degrees
  - one trip that covers only the middle of the route
  - one trip with a 3–6 minute gap
  - in 30% of route directions, a trip from another line labelled as this one

**No tuning on the test set.** Parameters were tuned only on six development lines (8, 19, 139, 183, 300, 427), then frozen. The other twelve lines (24 route directions) were not looked at during tuning. Both cities share one configuration, except two dwell settings for the real GPS (DBSCAN radius 45 m instead of 25 m, and a dwell needs 10% of trips instead of 40%). The archive samples each bus only every 30–40 s, so dwells look different; these two values were tuned on the development lines only.

### Real GPS compared with synthetic GPS

| | Real GPS (`london`) | Synthetic GPS (`london_synthetic`) |
|---|---|---|
| GPS trips used | 1,322 | 180 |
| Stops within 50 m, all routes | 88.3% | 91.1% |
| Development lines | 86.9% | 93.0% |
| **Held-out lines** | **89.0%** | **90.2%** |
| Route shapes matching, all routes | 94.4% | 97.2% |
| Route shapes matching, held out | 100% | 95.8% |
| Median along-route error | 4.4 m | 3.8 m |
| 90th / 95th percentile error | 60 m / 145 m | 45 m / 100 m |
| Stops with no position | 5 | 0 |
| Route directions good / partly wrong / failed | 18 / 17 / 1 | 24 / 12 / 0 |
| Run time, 10 worker threads | 74 s | 20 s |

The percentiles are over stops that were placed. A route direction is **good** if at least 90% of its stops are within 50 m and its shape matches, and **failed** if under 75% are, or its shape covers under 80% of the true route.

Accuracy by how each stop was placed:

| Status | Real GPS: stops | Correct | Synthetic GPS: stops | Correct |
|---|---|---|---|---|
| matched (exact name or stop_id) | 1,083 | 95.1% | 1,095 | 95.6% |
| fuzzy | 131 | 93.1% | 138 | 91.3% |
| dwell (gap filled from a GPS dwell) | 132 | 75.8% | 124 | 92.7% |
| stage (alternative name) | 50 | 74.0% | 50 | 74.0% |
| interpolated | 98 | 35.7% | 92 | 44.6% |
| unresolved | 5 | 0% | 0 | |

**What drives the failures** (stops outside 50 m: 175 with real GPS, 133 with synthetic):

| Reason | Real GPS | Synthetic GPS |
|---|---|---|
| No candidate near the GPS shape, so the stop was interpolated | 42 | 29 |
| A GPS dwell from a different stop or a traffic signal | 32 | 9 |
| A stop with the right name, but the wrong one of several | 31 | 29 |
| The stop list's own coordinate was used and was off by more than 50 m | 26 | 25 |
| Candidates did not fit the shape, so the search skipped the stop | 17 | 18 |
| Stage name matched a different stop | 13 | 13 |
| Fuzzy name matched a different stop | 5 | 6 |
| Unresolved: no neighbour or shape to place it on | 5 | 0 |
| No candidate at all | 4 | 4 |

Real GPS is harder in one clear place: dwells. With a position every 30–40 s, a bus standing at a stop is often recorded once or not at all, and a bus held at traffic lights looks much the same. Dwell-placed stops drop from 92.7% correct on synthetic GPS to 75.8% on real GPS. Interpolation is the weakest step on both: London stop spacing varies a lot, so even spacing between two known stops often lands 60–150 m away.

Two route shapes miss on real GPS, both on development lines: 183 inbound covers 73% of the true route (the only failed route direction) and 427 outbound covers 89%. Every held-out route shape matches.

### What each change did

Synthetic GPS, all 36 route directions, measured as each change was added:

| Step | Stops correct | Development | Held out | Shapes matching |
|---|---|---|---|---|
| Starting point: car profile, road-distance search | 84.5% | 83.8% | 84.8% | 77.8% |
| Bus profile | 85.5% | 86.1% | 85.2% | 97.2% |
| + dwells from 2 points over 10 s | 86.7% | 87.8% | 86.2% | 97.2% |
| + kerb-side approaches and ordered dwell gap filling | 89.3% | 90.5% | 88.7% | 97.2% |
| + search along the GPS shape | 91.0% | 92.4% | 90.3% | 97.2% |
| + stitching partial trips | 90.9% | 92.4% | 90.2% | 97.2% |
| + support-based trip agreement (final) | 91.1% | 93.0% | 90.2% | 97.2% |

Stitching costs one held-out stop on synthetic GPS (on 148 outbound it moved to a same-name stop on the extension), but it is what makes real GPS usable, as the next table shows.

Real GPS:

| Step | Stops correct | Development | Held out | Shapes matching |
|---|---|---|---|---|
| Live SIRI-VM feed, 50 minutes, single best trip (236 trips, mostly fragments) | 59.7% | 66.0% | 56.8% | 5.6% |
| Live SIRI-VM feed, 50 minutes, with stitching | 80.5% | 79.5% | 80.9% | 80.6% |
| Archive, 16 Dec 2026 07:00–17:15 (1,322 trips), default settings | 83.8% | 82.9% | 84.2% | 94.4% |
| + dwell settings for 30–40 s sampling (tuned on development lines) | 88.2% | 86.5% | 89.0% | 94.4% |
| + support-based trip agreement (final) | 88.3% | 86.9% | 89.0% | 94.4% |

### Bus profile compared with car profile

Final method on synthetic GPS, changing only the OSRM profile:

| OSRM profile | Stops correct | Development | Held out | Shapes matching |
|---|---|---|---|---|
| Car (`car.lua`) | 89.3% | 89.7% | 89.2% | 77.8% |
| Bus ([`osrm/bus.lua`](../osrm/bus.lua)) | 91.1% | 93.0% | 90.2% | 97.2% |

With the car profile the matcher cannot use bus lanes, bus gates or busways, so 8 of the 36 route shapes miss, against 1 with the bus profile.

### New stop search compared with the old one

Synthetic GPS, bus profile and the new gap filling in both rows, measured before stitching and support-based agreement were added:

| Stop search | Stops correct | Development | Held out | Shapes matching |
|---|---|---|---|---|
| Road-distance Viterbi search (the production method) | 89.3% | 90.5% | 88.7% | 97.2% |
| Search along the GPS shape (new) | 91.0% | 92.4% | 90.3% | 97.2% |

### Without GPS

`run --no-gps`, same inputs: 86.1% of stops within 50 m (87.8% development, 85.3% held out) and 19.4% of shapes matching. Without GPS the shape comes from routing between the resolved stops, which follows the fastest route rather than the bus route. GPS adds 2 to 5 points of stop accuracy and is what makes the shapes usable.

The full reports are committed: [`generated/london/report.pdf`](../generated/london/report.pdf) (real GPS) and [`generated/london_synthetic/report.pdf`](../generated/london_synthetic/report.pdf) (synthetic GPS). Before-and-after rows are in [`generated/comparison.json`](../generated/comparison.json).

### Chennai production results (reported, not reproduced here)

In production, the earlier version of this pipeline generated more than 3,000 bus routes for Chennai. 85% of routes matched, with stops within 50 m along the route. The results were validated by:

- GPS adherence of the live buses to the generated routes
- checks by operations staff on the buses
- feedback from users on the road
- an uplift in bookings after release

The production data and code are not public, and none of it is in this repository.

## Real GPS from the Bus Open Data Service

The Department for Transport's [Bus Open Data Service](https://data.bus-data.dft.gov.uk/) (BODS) publishes live positions for every bus in England. The real GPS in `ingest/london/gps.csv` comes from a day of archived BODS GTFS-realtime snapshots, published by [Open Innovations](https://open-innovations.org/) under the Open Government Licence. Live positions recorded from the BODS SIRI-VM feed can be added on top.

### From the archive

1. Put one day's snapshot zips (`gtfsrt-YYYYMMDDTHHMMSS.zip`, one every 30–40 s) in `tools/.cache/bods_archive/<date>/`.
2. Install the extra: `pip install -e ".[archive]"` (it adds `gtfs-realtime-bindings`).
3. Parse and build:
   ```bash
   python -m tools.bods_archive parse --date 2026-12-16
   python -m tools.bods_archive build --date 2026-12-16
   ```

`parse` keeps positions inside a Greater London box (latitude 51.28 to 51.70, longitude −0.52 to 0.34), drops positions more than 10 minutes older than their snapshot, de-duplicates on vehicle and timestamp, and caches the result. Files that are not valid zips are skipped and tried again on the next run. Vehicle ids are only unique per operator, so any id seen on two buses in one snapshot is dropped.

`build` has to work out which line and direction each vehicle was running, without looking at the ground truth. About half the London vehicles in the feed carry no route id, and the ones that do use timetable ids that do not map to line numbers, so the feed's own ids are not used for assignment.

1. **Reference shapes from the inputs only.** The pipeline is run without GPS on the degraded `stops.csv` and `refs.csv` alone, giving one routed shape and a set of resolved stops per route direction. These shapes are rough (a wrongly placed stop can add a loop), but they follow the right corridor.
2. **Runs along each reference.** For every vehicle, the trace is walked in time order against each reference: points within 60 m of it extend a run while the position along the reference keeps moving forward. A step back of more than 150 m (the bus turned round at a terminus), a gap of more than 10 minutes, or 8 minutes away from the reference ends the run. Where the reference passes the same street twice, the pass that keeps the run moving forward is used.
3. **Strict coverage.** A run is kept only if it passes at least 60% of that reference's resolved stops.
4. **No through-running buses.** London lines share long corridors with lines outside the sample. A run is dropped if, in the 10 minutes before it starts or after it ends, the bus is more than 1 km from both directions of that line, because a bus of this line turns round at its termini, while a bus of another line carries on.
5. **Ambiguity.** If one vehicle has overlapping runs on different route directions and the longest is not at least 25% longer than the next, all of them are dropped.
6. **Output.** Each vehicle's kept runs become trips. Up to 40 trips per route direction, those covering most stops first, go to `ingest/london/gps.csv`. The stop lists, reference data and truth are copied from `ingest/london_synthetic/`, so the two cities differ only in their GPS. `tools/.cache/bods_archive/build_stats.json` records, per route direction, how many trips were found and written, and, as an independent check, how consistent the feed's route ids are among the written trips that carry one.

For 16 December 2026 the archive held 4,545,351 positions from 8,512 vehicles inside the box. 1,872 runs were assigned to a route direction, after 346 through-running runs and 9 overlapping or ambiguous ones were dropped, and 1,322 trips were written. 28 of the 36 route directions reached the cap of 40 trips; the thinnest are 25 outbound (7 trips), 300 inbound (11) and 114 inbound (16). 606 of the written trips carry a feed route id; within each route direction, at least 83% of those share the same id, which is an independent check that the assignment picks the right line.

### Live top-up

1. Register for a free BODS account and copy your API key.
2. Put it in `.env` as `BODS_API_KEY=...`, or export it. `.env` is in `.gitignore`, and the key is never printed or logged.
3. Record positions:
   ```bash
   python -m tools.bods collect --hours 3
   ```
   The collector polls the TfL operator's SIRI-VM feed every 15 s, backs off on errors and honours `Retry-After`. Positions for the selected lines go to `tools/.cache/bods/positions-YYYYMMDD.csv`, de-duplicated on vehicle and timestamp. Stop it at any time with Ctrl-C.
4. `python -m tools.bods build` assigns the live positions with the same method (here the feed's published line name is reliable, so each vehicle is only matched against its own line), and `python -m tools.bods_archive build --date 2026-12-16 --with-live` combines both sources.

## Limitations and future work

- **Real GPS is sampled every 30–40 s.** At that rate a bus standing at a stop is often recorded once or not at all, so dwells are weaker evidence than in the synthetic data (75.8% against 92.7% correct). The London city needs its own dwell radius and trip share for this.
- **No stop flags in the feed.** The TfL positions carry no "at stop" or door-open signal, so dwells are inferred from position and time alone, and a bus held at traffic lights looks like a stop. This is the second largest cause of wrong stops on real GPS (32 stops).
- **A single day.** The real GPS is one weekday, 07:00 to 17:15. Diversions, roadworks or a timetable change on that day go straight into the shape. Several days, with a vote between them, would be safer.
- **Thin trip counts on some routes.** 25 outbound has 7 trips, 300 inbound 11 and 114 inbound 16, against the cap of 40 elsewhere. Fewer trips mean less dwell evidence and a weaker vote on the shape.
- **Two shape misses on real GPS.** 183 inbound covers only 73% of the true route and 427 outbound 89%. Both are development lines; 183 inbound is the only failed route direction.
- **Interpolation is crude.** Even spacing is right well under half the time in London. Better options would be the stop's typical spacing from other routes, road junctions, or a learned prior on where stops sit relative to junctions and crossings.
- **Same-name stops close together.** When one name covers several stops 100–200 m apart on the same road, offset and road distance barely separate them. Dwell evidence helps where it exists.
- **Sparse map matching.** Thinning to 100 points loses detail on long routes and in tight terminal loops. Matching overlapping windows and joining them would help.
- **Synthetic GPS** comes from the true shape. It has realistic noise, gaps and wrong labels, but no urban-canyon multipath or systematic offsets, and its dwells are cleaner than real ones.
- **Confidence is not calibrated.** It ranks stops sensibly but is not a probability. Fitting it against evaluation results would be a small, useful step.
- **Branched routes** are skipped in the London sample. The method itself only assumes one ordered stop list per route direction.
