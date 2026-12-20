from __future__ import annotations

import re
from collections import Counter

import numpy as np
import pandas as pd
from scipy.cluster.hierarchy import fcluster, linkage

from stopgetter.names import NameNormaliser
from stopgetter.spatial import haversine_m

EARTH_M = 6371008.8
STATION_COLUMNS = ["parent_station", "station_name", "station_source"]


def local_xy(lat: np.ndarray, lon: np.ndarray) -> np.ndarray:
    lat = np.asarray(lat, dtype=float)
    lon = np.asarray(lon, dtype=float)
    k = np.pi / 180.0 * EARTH_M
    return np.column_stack([lon * k * np.cos(np.radians(lat.mean())), lat * k])


def cluster_points(lat, lon, radius_m: float) -> np.ndarray:
    n = len(lat)
    if n == 0:
        return np.zeros(0, dtype=int)
    if n == 1:
        return np.zeros(1, dtype=int)
    tree = linkage(local_xy(lat, lon), method="complete")
    return fcluster(tree, t=radius_m, criterion="distance") - 1


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "stop"


def tidy(text: str) -> str:
    return " ".join(str(text).split())


def display_name(row) -> str:
    matched = str(getattr(row, "matched_name", "") or "").strip()
    return matched or str(getattr(row, "stop_name", "") or "").strip()


def given_stations(frame: pd.DataFrame, stops: pd.DataFrame | None, refs: pd.DataFrame | None) -> pd.Series:
    out = pd.Series([""] * len(frame), index=frame.index, dtype=object)
    if refs is not None and "parent_station" in refs.columns:
        by_ref = {str(r): str(p) for r, p in zip(refs["ref_id"], refs["parent_station"]) if str(p).strip() and str(p) != "nan"}
        if by_ref:
            out = frame["ref_id"].astype(str).map(by_ref).fillna("").astype(object)
    if stops is not None and "parent_station" in stops.columns:
        keyed = {
            (str(r.route_id), int(r.direction), int(r.stop_sequence)): str(r.parent_station)
            for r in stops.itertuples(index=False)
            if str(r.parent_station).strip() and str(r.parent_station) != "nan"
        }
        if keyed:
            own = [keyed.get((str(r), int(d), int(q)), "") for r, d, q in zip(frame["route_id"], frame["direction"], frame["stop_sequence"])]
            own = pd.Series(own, index=frame.index, dtype=object)
            out = own.where(own != "", out)
    return out


def assign_stations(
    frame: pd.DataFrame,
    stops: pd.DataFrame | None,
    refs: pd.DataFrame | None,
    normaliser: NameNormaliser,
    cluster_m: float,
) -> pd.DataFrame:
    frame = frame.copy()
    if frame.empty:
        for col in STATION_COLUMNS:
            frame[col] = pd.Series(dtype=object)
        return frame
    station = given_stations(frame, stops, refs)
    source = pd.Series(np.where(station != "", "given", ""), index=frame.index, dtype=object)
    names = pd.Series([display_name(r) for r in frame.itertuples(index=False)], index=frame.index, dtype=object)
    keys = names.map(normaliser.normalise)
    placed = frame["lat"].notna() & frame["lon"].notna()

    given_by_key: dict[str, list] = {}
    for g in frame.index[(station != "") & placed]:
        given_by_key.setdefault(keys[g], []).append(g)
    for idx in frame.index[(station == "") & placed]:
        same = given_by_key.get(keys[idx]) if keys[idx] else None
        if not same:
            continue
        dist = [haversine_m(frame.at[idx, "lat"], frame.at[idx, "lon"], frame.at[g, "lat"], frame.at[g, "lon"]) for g in same]
        best = int(np.argmin(dist))
        if dist[best] <= cluster_m:
            station[idx] = station[same[best]]
            source[idx] = "derived"

    todo = frame.index[(station == "") & placed & (keys != "")]
    for key, idx in pd.Series(todo, index=todo).groupby(keys[todo]):
        members = list(idx.values)
        labels = cluster_points(frame.loc[members, "lat"].to_numpy(), frame.loc[members, "lon"].to_numpy(), cluster_m)
        order = sorted(set(labels), key=lambda lab: (float(frame.loc[[m for m, l in zip(members, labels) if l == lab], "lon"].mean())))
        rank = {lab: i for i, lab in enumerate(order)}
        for m, lab in zip(members, labels):
            suffix = f"-{rank[lab] + 1}" if len(order) > 1 else ""
            station[m] = f"auto-{slug(key)}{suffix}"
            source[m] = "derived"

    frame["parent_station"] = station
    frame["station_source"] = source
    matched = frame["matched_name"].fillna("").astype(str).map(tidy) if "matched_name" in frame.columns else pd.Series("", index=frame.index)
    listed = frame["stop_name"].fillna("").astype(str).map(tidy)
    station_names: dict[str, str] = {}
    has = station != ""
    for sid, idx in pd.Series(frame.index[has], index=frame.index[has]).groupby(station[has]):
        counts = Counter(n for n in matched[idx.values] if n) or Counter(n for n in listed[idx.values] if n)
        station_names[sid] = counts.most_common(1)[0][0] if counts else sid
    frame["station_name"] = station.map(lambda s: station_names.get(s, "") if s else "")
    return frame
