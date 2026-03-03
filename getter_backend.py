#!/usr/bin/env python3

import os
import re
import math
import time
import json
import difflib
import pandas as pd
import requests
import polyline
from concurrent.futures import ThreadPoolExecutor
from statistics import mean
from dotenv import load_dotenv

load_dotenv()

# ================= CONFIG ================= #

CONFIG = {
    "CRM_CSV": "./output/crm_gtfs_02032026.csv",
    "REF1_CSV": "./files/stops_ref_1.csv",
    "REF2_CSV": "./files/stops_ref_2.csv",
    "REF3_JSON": "./files/stops_ref_3.json",
    "REF4_CSV": "./files/stops_ref_4.csv",
    "OSRM_URL": os.getenv("OSRM_URL", "http://localhost:5050"),
    "OSRM_WORKERS": 4,
    "OSRM_RETRIES": 3,
}

BAD_LAT = {0.0, 12.549663}
COORD_PRECISION = 6
FUZZY_THRESHOLD = 0.75
STOPWORDS = {"dr", "return"}

CENTROID_WINDOW = 3
MAX_CENTROID_DIST = 5000  # meters

# ================= UTILS ================= #

def normalize_name(name: str) -> str:
    if not isinstance(name, str):
        return ""
    words = re.findall(r"[a-zA-Z]+", name.lower())
    words = [w for w in words if w not in STOPWORDS]
    return "".join(words)

def valid_coord(lat, lon):
    try:
        lat, lon = float(lat), float(lon)
    except (ValueError, TypeError):
        return False
        
    return (
        lat not in BAD_LAT
        and lon != 0
        and not math.isnan(lat)
        and not math.isnan(lon)
    )

def haversine(p1, p2):
    lat1, lon1 = p1
    lat2, lon2 = p2
    R = 6371000
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dphi/2)**2 + math.cos(phi1)*math.cos(phi2)*math.sin(dl/2)**2
    return 2 * R * math.asin(math.sqrt(a))

def centroid(points):
    return (
        mean(p["lat"] for p in points),
        mean(p["lon"] for p in points),
    )

def load_ref3_json(path):
    with open(path, "r") as f:
        raw = json.load(f)

    rows = []
    for v in raw.get("data", {}).get("BUS", {}).values():
        rows.append({
            "stop_id": v.get("sid"),
            "stop_name": v.get("name"),
            "latitude": v.get("lat"),
            "longitude": v.get("lon"),
            "source": "stops_ref_3.json",
        })

    df = pd.DataFrame(rows)
    df["norm"] = df["stop_name"].apply(normalize_name)
    return df

def osrm_distance(p1, p2):
    lon1, lat1 = p1
    lon2, lat2 = p2

    url = (
        f"{CONFIG['OSRM_URL']}/route/v1/foot/"
        f"{lon1},{lat1};{lon2},{lat2}?overview=false"
    )

    for attempt in range(CONFIG["OSRM_RETRIES"]):
        try:
            r = requests.get(url, timeout=5)
            if r.status_code != 200:
                raise RuntimeError(r.text)
            data = r.json()
            if "routes" not in data or len(data["routes"]) == 0:
                return float("inf")
            return data["routes"][0]["distance"]
        except Exception:
            time.sleep(0.2 * (attempt + 1))

    return float("inf")

def osrm_polyline(points):
    if len(points) == 1:
        # OSRM can't make a polyline for one point, so we'll encode it manually.
        # The points are (lon, lat), but polyline.encode takes (lat, lon).
        lat, lon = points[0][1], points[0][0]
        return polyline.encode([(lat, lon)])

    coords = ";".join(f"{lon},{lat}" for lon, lat in points)
    url = (
        f"{CONFIG['OSRM_URL']}/route/v1/foot/"
        f"{coords}?overview=full&geometries=polyline"
    )
    resp = requests.get(url, timeout=30).json()
    if "routes" not in resp or len(resp["routes"]) == 0:
        raise RuntimeError(f"OSRM failed to generate polyline for {len(points)} points")
    return resp["routes"][0]["geometry"]

def decode_polyline(polyline_str):
    """Decode polyline string into list of (lat, lon) tuples"""
    return polyline.decode(polyline_str)

def get_polyline_between_stops(stop1, stop2):
    """Get polyline between two stops"""
    lon1, lat1 = stop1["lon"], stop1["lat"]
    lon2, lat2 = stop2["lon"], stop2["lat"]
    
    url = (
        f"{CONFIG['OSRM_URL']}/route/v1/foot/"
        f"{lon1},{lat1};{lon2},{lat2}?overview=full&geometries=polyline"
    )
    
    resp = requests.get(url, timeout=10).json()
    if "routes" not in resp or len(resp["routes"]) == 0:
        # Fallback: return a simple straight line polyline
        return polyline.encode([(lat1, lon1), (lat2, lon2)])
    return resp["routes"][0]["geometry"]

def geosearch_candidates(center_lat, center_lon, radius_meters, refs):
    """Find candidate stops within radius of a point"""
    candidates = []
    for _, row in refs.iterrows():
        lat, lon = row['latitude'], row['longitude']
        if not valid_coord(lat, lon):
            continue
        dist = haversine((center_lat, center_lon), (lat, lon))
        if dist <= radius_meters:
            candidates.append({
                'lat': lat,
                'lon': lon,
                'name': row['stop_name'],
                'norm': row['norm'],
                'source': row.get('source', 'ref'),
                'distance': dist
            })
    return candidates

def fuzzy_match_score(name1, name2):
    """Calculate fuzzy match score between two names"""
    norm1 = normalize_name(name1)
    norm2 = normalize_name(name2)
    return difflib.SequenceMatcher(None, norm1, norm2).ratio()

def check_route_exists_in_gims(route_id):
    """Check if route exists in GIMS API"""
    url = f"{os.getenv('GIMS_API_BASE_URL')}/{route_id}"
    try:
        resp = requests.get(url, timeout=5)
        if resp.status_code == 404:
            return False
        return True
    except Exception:
        # If API is down, assume route exists to avoid skipping unnecessarily
        return True

# ================= MAIN PROCESSING ================= #

# Load override list once
OVERRIDE_GIMS_DF = pd.read_csv("./files/override_gims_presence.csv")
OVERRIDE_GIMS_IDS = set(OVERRIDE_GIMS_DF["route_id"].astype(str))

def process_route(route_id):
    """
    Process a single route and return the fixed stops data
    Returns: (stop_rows, polyline_string, stats)
    """
    
    # Check if route exists in GIMS, unless overridden
    if str(route_id) not in OVERRIDE_GIMS_IDS:
        if not check_route_exists_in_gims(route_id):
            raise ValueError(f"Route {route_id} not found in GIMS")
    
    # ---------- CRM ----------
    crm = pd.read_csv(CONFIG["CRM_CSV"])
    crm = crm[crm["Route ID"].astype(str) == str(route_id)]
    
    if crm.empty:
        raise ValueError(f"No data found for route {route_id} in CRM")
    
    crm = crm.sort_values("Sequence").reset_index(drop=True)
    crm["norm"] = crm["Stop Name"].apply(normalize_name)

    # ---------- REFS ----------
    refs = pd.concat([
        pd.read_csv(CONFIG["REF1_CSV"]),
        pd.read_csv(CONFIG["REF2_CSV"]),
        load_ref3_json(CONFIG["REF3_JSON"]),
    ], ignore_index=True)

    refs["norm"] = refs["stop_name"].apply(normalize_name)

    ref4 = pd.read_csv(CONFIG["REF4_CSV"])
    ref4["norm_stage"] = ref4["stage_name"].apply(normalize_name)

    candidates = []

    # ---------- CANDIDATE GENERATION ----------
    for idx, row in crm.iterrows():
        norm = row["norm"]
        name = row["Stop Name"]

        matches = []
        match_type = None

        direct = refs[refs["norm"] == norm]
        if not direct.empty:
            matches = direct.itertuples()
            match_type = "direct"

        if not matches:
            stage = ref4[ref4["norm_stage"] == norm]
            if not stage.empty:
                matches = stage.itertuples()
                match_type = "ref4_stage"

        if not matches:
            fuzzy = []
            for r in refs.itertuples():
                if difflib.SequenceMatcher(None, norm, r.norm).ratio() >= FUZZY_THRESHOLD:
                    fuzzy.append(r)
            if fuzzy:
                matches = fuzzy
                match_type = "fuzzy"

        uniq = {}
        for r in matches:
            try:
                lat = float(r.latitude)
                lon = float(r.longitude)
            except (ValueError, TypeError):
                continue
                
            if not valid_coord(lat, lon):
                continue

            key = (round(lon, COORD_PRECISION), round(lat, COORD_PRECISION))
            uniq[key] = {
                "lat": lat,
                "lon": lon,
                "match_type": match_type,
                "source": getattr(r, "source", "ref1_or_ref2"),
            }

        pts = list(uniq.values())
        if not pts:
            # If no candidates found, use a placeholder (will be handled as hidden)
            pts = [{"lat": 12.549663, "lon": 80.143925, "match_type": "missing", "source": "none"}]

        candidates.append(pts)

    # ---------- OSRM COST MATRIX ----------
    N = len(candidates)
    cost = [{} for _ in range(N - 1)]
    jobs = []

    with ThreadPoolExecutor(max_workers=CONFIG["OSRM_WORKERS"]) as ex:
        for i in range(N - 1):
            for j, p1 in enumerate(candidates[i]):
                for k, p2 in enumerate(candidates[i + 1]):
                    if p1["match_type"] == "missing" or p2["match_type"] == "missing":
                        continue
                    jobs.append((
                        i, j, k,
                        ex.submit(
                            osrm_distance,
                            (p1["lon"], p1["lat"]),
                            (p2["lon"], p2["lat"])
                        )
                    ))

        for i, j, k, fut in jobs:
            cost[i][(j, k)] = fut.result()

    # ---------- DP WITH CONTINUITY FIX ----------
    dp = [{} for _ in range(N)]
    parent = [{} for _ in range(N)]

    # Initialize first stop
    valid_first = [j for j in range(len(candidates[0])) if candidates[0][j]["match_type"] != "missing"]
    if valid_first:
        dp[0] = {j: 0 for j in valid_first}
        parent[0] = {j: None for j in dp[0]}
    else:
        dp[0] = {0: 0}
        parent[0] = {0: None}

    for i in range(N - 1):
        for j in dp[i]:
            history = []
            t, kidx = i, j
            while t >= 0 and kidx is not None and len(history) < CENTROID_WINDOW:
                if candidates[t][kidx]["match_type"] != "missing":
                    history.append(candidates[t][kidx])
                kidx = parent[t].get(kidx)
                t -= 1

            if history:
                prev_centroid = centroid(history)
            else:
                prev_centroid = (candidates[i][j]["lat"], candidates[i][j]["lon"])

            accepted = False

            for k in range(len(candidates[i + 1])):
                if candidates[i + 1][k]["match_type"] == "missing":
                    # Allow missing candidates to pass through
                    if k not in dp[i + 1] or dp[i][j] < dp[i + 1][k]:
                        dp[i + 1][k] = dp[i][j]
                        parent[i + 1][k] = j
                        accepted = True
                    continue

                curr = candidates[i + 1][k]

                if haversine(prev_centroid, (curr["lat"], curr["lon"])) > MAX_CENTROID_DIST:
                    continue

                d = cost[i].get((j, k), float("inf"))
                v = dp[i][j] + d

                if k not in dp[i + 1] or v < dp[i + 1][k]:
                    dp[i + 1][k] = v
                    parent[i + 1][k] = j
                    accepted = True

            # Fallback: allow best OSRM leg if nothing passed centroid filter
            if not accepted:
                for k in range(len(candidates[i + 1])):
                    if candidates[i + 1][k]["match_type"] == "missing":
                        continue
                    d = cost[i].get((j, k), float("inf"))
                    v = dp[i][j] + d

                    if k not in dp[i + 1] or v < dp[i + 1][k]:
                        dp[i + 1][k] = v
                        parent[i + 1][k] = j

    last = min(dp[-1], key=lambda x: dp[-1][x])
    path = [last]
    for i in range(N - 1, 0, -1):
        last = parent[i][last]
        path.append(last)
    path.reverse()

    final = [candidates[i][path[i]] for i in range(N)]

    # ---------- AVG LEG DIST ----------
    leg_distances = []
    for i in range(len(final) - 1):
        if final[i]["match_type"] == "missing" or final[i + 1]["match_type"] == "missing":
            continue
        d = osrm_distance(
            (final[i]["lon"], final[i]["lat"]),
            (final[i + 1]["lon"], final[i + 1]["lat"])
        )
        if math.isfinite(d):
            leg_distances.append(d)

    avg_leg = sum(leg_distances) / len(leg_distances) if leg_distances else 1000
    max_leg = 4 * avg_leg

    # ---------- IDENTIFY HIDDEN STOPS ----------
    stop_types = []
    prev_visible_idx = None

    for i, p in enumerate(final):
        if p["match_type"] == "missing":
            stop_types.append("HIDDEN_STOP")
            continue
            
        stop_type = "NORMAL_STOP"

        if prev_visible_idx is not None:
            d = osrm_distance(
                (final[prev_visible_idx]["lon"], final[prev_visible_idx]["lat"]),
                (p["lon"], p["lat"])
            )
            if d > max_leg:
                stop_type = "HIDDEN_STOP"

        if stop_type == "NORMAL_STOP":
            prev_visible_idx = i

        stop_types.append(stop_type)

    # ---------- FIX HIDDEN STOPS ----------
    fixed_final = []
    
    for i in range(len(final)):
        if stop_types[i] == "NORMAL_STOP":
            fixed_final.append(final[i])
        else:
            # HIDDEN STOP - need to fix
            # Find previous and next visible stops
            prev_visible = None
            next_visible = None
            
            for j in range(i - 1, -1, -1):
                if stop_types[j] == "NORMAL_STOP":
                    prev_visible = j
                    break
            
            for j in range(i + 1, len(final)):
                if stop_types[j] == "NORMAL_STOP":
                    next_visible = j
                    break
            
            if prev_visible is not None and next_visible is not None:
                # CASE 1: Hidden stop between two visible stops
                # Get polyline between prev and next
                polyline_str = get_polyline_between_stops(final[prev_visible], final[next_visible])
                poly_points = decode_polyline(polyline_str)
                
                # Count consecutive hidden stops in this segment
                hidden_in_segment = []
                for k in range(prev_visible + 1, next_visible):
                    if stop_types[k] == "HIDDEN_STOP":
                        hidden_in_segment.append(k)
                
                # Distribute hidden stops evenly along polyline
                num_hidden = len(hidden_in_segment)
                if num_hidden > 0 and len(poly_points) > 2:
                    # Take evenly spaced points from polyline
                    step = len(poly_points) // (num_hidden + 1)
                    for idx_in_seg, hidden_idx in enumerate(hidden_in_segment):
                        point_idx = (idx_in_seg + 1) * step
                        point_idx = min(point_idx, len(poly_points) - 1)
                        lat, lon = poly_points[point_idx]
                        if hidden_idx == i:
                            fixed_final.append({
                                "lat": lat,
                                "lon": lon,
                                "match_type": "interpolated",
                                "source": "polyline_interpolation"
                            })
                else:
                    # Fallback: use midpoint
                    lat = (final[prev_visible]["lat"] + final[next_visible]["lat"]) / 2
                    lon = (final[prev_visible]["lon"] + final[next_visible]["lon"]) / 2
                    fixed_final.append({
                        "lat": lat,
                        "lon": lon,
                        "match_type": "interpolated",
                        "source": "midpoint"
                    })
            
            elif prev_visible is None and next_visible is not None:
                # CASE 2: Hidden stop at beginning
                # Geosearch around next visible stop
                search_candidates = geosearch_candidates(
                    final[next_visible]["lat"],
                    final[next_visible]["lon"],
                    avg_leg,
                    refs
                )
                
                # Dedupe by name and fuzzy match
                name_deduped = {}
                for cand in search_candidates:
                    norm = cand['norm']
                    if norm not in name_deduped:
                        name_deduped[norm] = cand
                
                # Sort by fuzzy match score with target stop name
                target_name = crm.iloc[i]["Stop Name"]
                scored = []
                for cand in name_deduped.values():
                    score = fuzzy_match_score(target_name, cand['name'])
                    scored.append((score, cand))
                
                scored.sort(reverse=True, key=lambda x: x[0])
                
                if scored:
                    best_cand = scored[0][1]
                    fixed_final.append({
                        "lat": best_cand["lat"],
                        "lon": best_cand["lon"],
                        "match_type": "geosearch",
                        "source": best_cand["source"]
                    })
                else:
                    # Fallback: offset from next stop
                    fixed_final.append({
                        "lat": final[next_visible]["lat"] - 0.01,
                        "lon": final[next_visible]["lon"] - 0.01,
                        "match_type": "fallback_offset",
                        "source": "offset"
                    })
            
            elif prev_visible is not None and next_visible is None:
                # CASE 3: Hidden stop at end
                # Geosearch around prev visible stop
                search_candidates = geosearch_candidates(
                    final[prev_visible]["lat"],
                    final[prev_visible]["lon"],
                    avg_leg,
                    refs
                )
                
                # Dedupe by name and fuzzy match
                name_deduped = {}
                for cand in search_candidates:
                    norm = cand['norm']
                    if norm not in name_deduped:
                        name_deduped[norm] = cand
                
                # Sort by fuzzy match score with target stop name
                target_name = crm.iloc[i]["Stop Name"]
                scored = []
                for cand in name_deduped.values():
                    score = fuzzy_match_score(target_name, cand['name'])
                    scored.append((score, cand))
                
                scored.sort(reverse=True, key=lambda x: x[0])
                
                if scored:
                    best_cand = scored[0][1]
                    fixed_final.append({
                        "lat": best_cand["lat"],
                        "lon": best_cand["lon"],
                        "match_type": "geosearch",
                        "source": best_cand["source"]
                    })
                else:
                    # Fallback: offset from prev stop
                    fixed_final.append({
                        "lat": final[prev_visible]["lat"] + 0.01,
                        "lon": final[prev_visible]["lon"] + 0.01,
                        "match_type": "fallback_offset",
                        "source": "offset"
                    })
            else:
                # No visible stops at all - use original
                fixed_final.append(final[i])

    # ---------- BUILD OUTPUT ----------
    stop_rows = []
    poly_points = []
    
    normal_count = 0
    hidden_count = sum(1 for st in stop_types if st == "HIDDEN_STOP")
    
    for i, p in enumerate(fixed_final):
        original_row = crm.iloc[i]
        
        # Always add to polyline now (all stops are fixed)
        poly_points.append((p["lon"], p["lat"]))
        
        # Count as normal in final output
        normal_count += 1
        
        stop_rows.append({
            "Route ID": route_id,
            "Route Number": original_row["Route Number"],
            "Stop ID": original_row["Stop ID"],
            "Stop Name": original_row["Stop Name"],
            "Latitude": p["lat"],
            "Longitude": p["lon"],
            "Sequence": original_row["Sequence"],
            "Stop Type": original_row["Stop Type"],  # Keep original stop type
            "Stage No": original_row["Stage No"],
            "Stage Name": original_row["Stage Name"],
            "Provider Id": original_row["Provider Id"],
        })

    # Generate polyline
    polyline_str = osrm_polyline(poly_points)
    
    stats = {
        "route_id": route_id,
        "normal_stop_count": normal_count - hidden_count,
        "hidden_stop_count": hidden_count,
        "final_fixed_stop_count": normal_count,
    }
    
    return stop_rows, polyline_str, stats
