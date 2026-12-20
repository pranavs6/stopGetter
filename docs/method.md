# Method

## The problem

A journey planner, a live arrivals board or a ticketing app needs two things for every bus route:

1. the path the bus drives
2. the ordered list of stops, each at the right position on that path

Operators often do not have either in a usable form. What they usually have is:

- **A stop list per route**, typed up over years. The names are inconsistent ("Tottenham Ct Rd Stn", "TOTTENHAM COURT ROAD STATION", "Tottenham Court R Stn / Denmark Street"). Many rows have no coordinates. Others have coordinates that are hundreds of metres out, or that all point at the depot.
- **One or more reference stop databases.** They are partly overlapping, have their own naming styles, and sometimes contain several stops with the same name in different parts of the city.
- **Raw GPS pings from the buses.** These are noisy, have gaps, sometimes come in a different coordinate scale, and are occasionally attached to the wrong route.

The goal is to turn these into a route shape that matches the road the bus uses, plus a coordinate for every stop. Each stop should sit within 50 m of the real stop, measured along the route.

## How it works

```mermaid
flowchart TD
    subgraph GPS["GPS stage (per route and direction)"]
        G1[gps.csv trips] --> G2[Clean: rescale coordinates,<br/>drop duplicate timestamps,<br/>remove speed spikes]
        G2 --> G3[Map-match each trip<br/>with OSRM /match on a bus profile]
        G3 --> G4[Remove spurs and loops<br/>other trips do not confirm]
        G4 --> G5[Score each trip by how much<br/>other trips support it,<br/>keep the best as the shape]
        G5 --> G8[Extend the shape at either end<br/>with trips that overlap it]
        G2 --> G6[DBSCAN on each trip:<br/>places the bus stood still]
        G6 --> G7[Dwells seen on several<br/>trips become stop evidence]
    end
    subgraph STOP["Stop stage (per route and direction)"]
        S1[stops.csv + refs.csv] --> S2[Candidates per stop:<br/>exact name or stop_id, then stage name,<br/>then fuzzy name, then name near the given coordinate]
        S2 --> S3[Project every candidate onto the shape:<br/>drop far ones and the wrong side of the road]
        S3 --> S4[Search along the shape:<br/>one position per stop, in order,<br/>scored by offset, dwells and road distance]
        S4 --> S6[Fill gaps along the shape:<br/>GPS dwells in order, given coordinates,<br/>then even spacing]
        S6 --> S7[Group stops into stations]
    end
    G8 --> S3
    G8 --> S6
    G7 --> S4
    G7 --> S6
    S7 --> OUT[generated/city.geojson<br/>metrics.json, PDF reports, dashboard]
```

### GPS stage

1. **Clean each trip.** Some feeds send coordinates as integers (micro-degrees, or degrees × 10^7), so any value outside the valid latitude and longitude range is rescaled. The trip is then sorted by time and duplicate timestamps are dropped. Finally a greedy pass removes points that would need a speed above 100 km/h to reach from the last good point. Spikes are removed, but a real jump after a long gap is kept.
2. **Map-match** each trip to the road network with OSRM's `/match` service, using the bus profile in [`osrm/bus.lua`](../osrm/bus.lua) (see [below](#the-bus-profile)). The trip is first thinned to at most 100 points, spaced along its length. Timestamps and a 30 m search radius are passed in. If OSRM splits the match at a gap, the parts are joined with a `/route` call.
3. **Remove unconfirmed excursions.** A single matched trip can include a detour, a run into the depot or a loop where the matcher went round the block. Any spur or loop between 60 m and 1.5 km is removed unless at least half of the other trips also drive it.
4. **Pick the shape.** Each matched trip is scored against all the others. Its precision is the share of its length that at least 40% of the other trips also drive (within 30 m). Its recall is the share of the other trips' combined length that it covers. The trip with the best harmonic mean of the two becomes the route shape. A trip from another route, wrongly labelled, gets little support and loses. Setting `gps.agreement: median` switches back to the older score, the median of pairwise precision and recall.
5. **Extend the shape with other trips.** Real feeds rarely contain a complete trip: a vehicle joins the feed part-way, or the collection window cuts it off. So the chosen trip often covers only part of the route. Another trip can extend it if it follows the shape for at least 300 m in the same direction, reaches the shape's end (within 60 m), and then carries on for at least 200 m. Its remaining points are appended at the end, or prepended at the start, and the largest extension is applied each round until none is left. Trips going the other way fail the direction check.
6. **Dwell detection.** DBSCAN with a haversine metric (radius 25 m, at least 2 points) runs on each cleaned trip. A cluster that lasts at least 10 s and stays compact is a dwell. Dwells from several trips that fall within 30 m of each other, and appear on at least 40% of trips, become *stop evidence*. These are places where buses reliably stop. For the real London GPS, which is sampled only every 30–40 s, two settings are changed for that city alone: the DBSCAN radius is 45 m and a dwell needs to appear on 10% of trips. Both were tuned on the development lines only.

DBSCAN suits this job because the number of stops is not known, clusters are small and roughly round, and moving points are noise. A bus waiting at traffic lights also forms a cluster. Requiring the dwell to show up across trips, and using dwells only as supporting evidence (never to override a named match), keeps those from doing harm.

### The bus profile

OSRM's stock car profile cannot use bus lanes, bus gates, `busway` links or bus-only turns. London has many of these, so with the car profile the matcher takes a parallel road and the shape is wrong. [`osrm/bus.lua`](../osrm/bus.lua) starts from the car profile and:

- allows `bus=yes`, `psv=yes` and `bus`/`psv` designated ways, and `highway=busway`
- reads `bus` and `psv` tags before `motor_vehicle` and `access`, so `access=no` plus `bus=yes` is open (bus gates)
- lets buses through bus traps
- follows `bus` and `psv` turn restrictions rather than the car ones
- opens contraflow bus lanes (`busway=opposite_lane`, `bus:lanes:backward` and similar)
- caps vehicle speed at 80 km/h

Stop-to-stop road distances use OSRM's `approaches=curb`, so a route always arrives on the kerb side and never "stops" on the far side of a dual carriageway.

### Stop stage

1. **Candidates.** All reference stops (from `refs.csv`) and all coordinates given in `stops.csv` go into one pool. For each stop in the route list the lookup tries, in order:
   - an exact match on the normalised name, or the same `stop_id`
   - an exact match on `stage_name` (an optional alternative or timetable name)
   - a fuzzy name match, using rapidfuzz ratio ≥ 0.75 on both the joined and the sorted-token form of the name
   - a looser match (≥ 0.65) among pool entries within 1 km of the stop's own given coordinate

   Normalisation strips accents and punctuation, turns `&` into `and`, and expands common abbreviations (`rd`, `st`, `stn`, `sq` and so on).
2. **Project onto the shape.** Each candidate is projected onto the GPS shape. A candidate gets one projection for each time the shape passes it, so on a loop or an out-and-back section both passes are considered. Projections more than 60 m from the shape are dropped. UK buses stop on the left, so candidates more than 2 m to the right of the direction of travel are also dropped; this removes the stop of the same name on the other side of the road. For right-hand traffic, set `kerb_side: right`.
3. **Search along the shape.** A dynamic programme picks one projection per stop, in route order, so that the chosen positions move forward along the shape. Each choice costs:
   - its sideways distance from the shape
   - the distance to the nearest consensus GPS dwell along the shape (capped at 60 m), so a candidate where buses really stop is preferred
   - a small pull towards the stop's own given coordinate, capped at 250 m
   - between consecutive stops, the gap between the OSRM road distance and the distance along the shape, which punishes a pair that only works by leaving the route, plus a small share of the road distance itself
   - a penalty for two stops closer than 15 m, and no backward steps beyond 20 m

   A stop whose candidates fit badly can be skipped at a cost of 400 m, and is then filled in later. Road distances come from OSRM table calls within a window of four stops. Without a GPS shape, the older road-distance Viterbi search with a centroid filter and order and detour checks is used instead.
4. **Fill the gaps.** Stops still without a position are placed along the shape between their resolved neighbours, in this order:
   - consensus GPS dwells inside the gap are matched to the missing stops by an ordered dynamic programme, so each dwell is used once and the order is kept (status `dwell`)
   - a stop's own given coordinate is used if it projects inside the gap and keeps the order
   - anything left is spaced evenly between the fixed points (status `interpolated`)

   Without a shape, gaps are filled along an OSRM route between the neighbours.
5. **Group stops into stations.** Every resolved stop gets a station, in the sense of GTFS `parent_station`:
   - if `stops.csv` has a `parent_station` value, it is used
   - otherwise the matched `refs.csv` row's `parent_station`, if any
   - otherwise a stop joins a given station when a stop of that station with the same normalised name is within 250 m
   - the rest are grouped by normalised name and clustered with complete linkage, so no two stops in one station are more than 250 m apart. These derived stations get ids like `auto-oxford-circus`.

   For London the stations come from TfL's own stop hierarchy: interchanges (`HUB…`) where there is one, otherwise the NaPTAN stop area (`490G…`).

### How a stop is scored

A stop is correct if it is within **50 m of the true stop, measured along the true route**. Sideways offset is ignored up to 150 m. This is the measure that matters for passengers and arrival predictions: a stop placed 10 m into the road is fine, but a stop placed one block early is not. Projection uses the true stop's position along the route, so on a loop the right pass is used.

A route shape counts as matching if at least 90% of the true shape lies within 30 m of it **and** at least 90% of it lies within 30 m of the true shape.

A route direction's result on the dashboard and in the reports is:

- **good**: at least 90% of stops correct and the shape matches
- **failed**: under 75% of stops correct, or a shape that covers under 80% of the true route
- **partly wrong**: everything in between

### What is new compared with the production version

The production pipeline had the tiered candidates, the road-distance Viterbi search, the centroid filter, interpolation along the route, DBSCAN on pooled GPS, map-matched shapes ranked by loops and reversals, a GPS adherence check and coordinate rescaling. These parts were added while rebuilding against London data:

- the bus routing profile and kerb-side approaches
- consensus removal of spurs and loops
- support-based trip agreement for picking the shape, and stitching partial trips
- the search along the GPS shape with dwell support
- ordered matching of GPS dwells when filling gaps
- the kerb-side filter
- station grouping
- inferring trip direction when `gps.csv` has no `direction` column

The confidence score in the output is a simple heuristic based on the match tier and the offset from the shape. It is not calibrated.
