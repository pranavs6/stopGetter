#!/usr/bin/env python3

import os
import re
import math
import time
import json
import difflib
import pandas as pd
import requests
from concurrent.futures import ThreadPoolExecutor
from tqdm import tqdm
from statistics import mean
from dotenv import load_dotenv

load_dotenv()

# ================= CONFIG ================= #

CONFIG = {
    "CRM_CSV": "./files/crm.csv",
    "REF1_CSV": "./files/stops_ref_1.csv",
    "REF2_CSV": "./files/stops_ref_2.csv",
    "REF3_JSON": "./files/stops_ref_3.json",
    "REF4_CSV": "./files/stops_ref_4.csv",
    "OUTPUT_DIR": "./output",
    "OSRM_URL": os.getenv("OSRM_URL", "http://localhost:5050"),
    "ROUTE_ID": "5622",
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
            return r.json()["routes"][0]["distance"]
        except Exception:
            time.sleep(0.2 * (attempt + 1))

    return float("inf")

def osrm_polyline(points):
    coords = ";".join(f"{lon},{lat}" for lon, lat in points)
    url = (
        f"{CONFIG['OSRM_URL']}/route/v1/foot/"
        f"{coords}?overview=full&geometries=polyline"
    )
    return requests.get(url, timeout=30).json()["routes"][0]["geometry"]

# ================= MAIN ================= #

def main(route_id):

    # ---------- CRM ----------
    crm = pd.read_csv(CONFIG["CRM_CSV"])
    crm = crm[crm["Route ID"].astype(str) == route_id]
    crm = crm.sort_values("Sequence").reset_index(drop=True)
    crm["norm"] = crm["Stop Name"].apply(normalize_name)

    print(f"[INFO] Route {route_id} | Stops = {len(crm)}")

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
            lat = float(r.latitude)
            lon = float(r.longitude)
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
            raise RuntimeError(f"No candidates for stop '{name}'")

        print(f"[CAND] {idx+1:02d} {name:<30} → {len(pts)} ({match_type}) ({matches if matches else 'N/A'})")
        candidates.append(pts)

    # ---------- OSRM COST MATRIX ----------
    print("\n[INFO] Computing OSRM distances…")

    N = len(candidates)
    cost = [{} for _ in range(N - 1)]
    jobs = []

    with ThreadPoolExecutor(max_workers=CONFIG["OSRM_WORKERS"]) as ex:
        for i in range(N - 1):
            for j, p1 in enumerate(candidates[i]):
                for k, p2 in enumerate(candidates[i + 1]):
                    jobs.append((
                        i, j, k,
                        ex.submit(
                            osrm_distance,
                            (p1["lon"], p1["lat"]),
                            (p2["lon"], p2["lat"])
                        )
                    ))

        for i, j, k, fut in tqdm(jobs, desc="OSRM legs", ncols=80):
            cost[i][(j, k)] = fut.result()

    # ---------- DP WITH CONTINUITY FIX ----------
    dp = [{} for _ in range(N)]
    parent = [{} for _ in range(N)]

    dp[0] = {j: 0 for j in range(len(candidates[0]))}
    parent[0] = {j: None for j in dp[0]}

    for i in range(N - 1):
        for j in dp[i]:

            history = []
            t, kidx = i, j
            while t >= 0 and kidx is not None and len(history) < CENTROID_WINDOW:
                history.append(candidates[t][kidx])
                kidx = parent[t][kidx]
                t -= 1

            prev_centroid = centroid(history)

            accepted = False

            for k in range(len(candidates[i + 1])):
                curr = candidates[i + 1][k]

                if haversine(prev_centroid, (curr["lat"], curr["lon"])) > MAX_CENTROID_DIST:
                    continue

                d = cost[i].get((j, k), float("inf"))
                v = dp[i][j] + d

                if k not in dp[i + 1] or v < dp[i + 1][k]:
                    dp[i + 1][k] = v
                    parent[i + 1][k] = j
                    accepted = True

            # 🔁 fallback: allow best OSRM leg if nothing passed centroid filter
            if not accepted:
                for k in range(len(candidates[i + 1])):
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
        d = osrm_distance(
            (final[i]["lon"], final[i]["lat"]),
            (final[i + 1]["lon"], final[i + 1]["lat"])
        )
        if math.isfinite(d):
            leg_distances.append(d)

    avg_leg = sum(leg_distances) / len(leg_distances)
    max_leg = 2 * avg_leg

    print(f"\n[INFO] Avg leg = {avg_leg:.0f} m | Hidden threshold = {max_leg:.0f} m")

    # ---------- HIDDEN STOP LOGIC ----------
    stop_rows = []
    poly_points = []
    prev_visible = None

    for i, p in enumerate(final):
        stop_type = "NORMAL_STOP"

        if prev_visible is not None:
            d = osrm_distance(
                (prev_visible["lon"], prev_visible["lat"]),
                (p["lon"], p["lat"])
            )
            if d > max_leg:
                stop_type = "HIDDEN_STOP"

        if stop_type == "NORMAL_STOP":
            prev_visible = p
            poly_points.append((p["lon"], p["lat"]))

        stop_rows.append({
            "route_id": route_id,
            "order": i + 1,
            "stop_name": crm.iloc[i]["Stop Name"],
            "latitude": p["lat"],
            "longitude": p["lon"],
            "stop_type": stop_type,
            "match_type": p["match_type"],
            "source": p["source"],
        })

    # ---------- OUTPUT ----------
    os.makedirs(CONFIG["OUTPUT_DIR"], exist_ok=True)

    df = pd.DataFrame(stop_rows)
    csv_path = f"{CONFIG['OUTPUT_DIR']}/{route_id}_stops.csv"
    df.to_csv(csv_path, index=False)

    poly = osrm_polyline(poly_points)

    print("\n✅ DONE")
    print(f"Stops CSV → {csv_path}")
    print("\nPOLYLINE:\n")
    print(poly)

# ================= RUN ================= #

if __name__ == "__main__":
    main(CONFIG["ROUTE_ID"])
