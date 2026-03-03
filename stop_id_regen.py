#!/usr/bin/env python3

import pandas as pd
import hashlib
import re

# ================= CONFIG ================= #

INPUT_CSV = "/Users/pranavsathyaar/main/stops_polyline_recon/output/crm_02032026_1.csv"
OUTPUT_CSV = "/Users/pranavsathyaar/main/stops_polyline_recon/output/crm_02032026_1.csv"

STOP_NAME_COL = "Stop Name"
LAT_COL = "Latitude"
LON_COL = "Longitude"
STOP_ID_COL = "Stop ID"

# ================= HELPERS ================= #

def normalize_name(name: str) -> str:
    return re.sub(r"[^a-z]", "", name.lower())

def stop_key(name, lat, lon):
    name = normalize_name(name)
    lat = round(float(lat), 5)
    lon = round(float(lon), 5)
    return f"{name}|{lat}|{lon}"

def make_stop_id(key: str) -> str:
    # deterministic "random" 10-char id
    return hashlib.md5(key.encode()).hexdigest()[:10]

# ================= MAIN ================= #

df = pd.read_csv(INPUT_CSV)

id_map = {}
final_ids = []

for _, row in df.iterrows():
    key = stop_key(
        row[STOP_NAME_COL],
        row[LAT_COL],
        row[LON_COL],
    )

    if key not in id_map:
        id_map[key] = make_stop_id(key)

    final_ids.append(id_map[key])

df[STOP_ID_COL] = final_ids

df.to_csv(OUTPUT_CSV, index=False)

print(f"[OK] Written {OUTPUT_CSV}")
print(f"[INFO] Unique stops = {len(id_map)}")
