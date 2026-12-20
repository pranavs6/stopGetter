from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd

from stopgetter.config import CityConfig
from stopgetter.errors import InputDataError
from stopgetter.gps import normalise_scale
from stopgetter.names import NameNormaliser

log = logging.getLogger(__name__)

STOPS_FILE = "stops.csv"
GPS_FILE = "gps.csv"
REFS_FILE = "refs.csv"
TRUTH_FILE = "truth.csv"
TRUTH_SHAPES_FILE = "truth_shapes.csv"

STOPS_COLUMNS = ["route_id", "direction", "stop_sequence", "stop_id", "stop_name", "lat", "lon"]
GPS_COLUMNS = ["route_id", "trip_id", "timestamp", "lat", "lon"]
REFS_COLUMNS = ["ref_id", "name", "lat", "lon", "source"]
TRUTH_COLUMNS = ["route_id", "direction", "stop_sequence", "stop_name", "lat", "lon"]
TRUTH_SHAPES_COLUMNS = ["route_id", "direction", "point_sequence", "lat", "lon"]

RouteKey = tuple[str, int]


@dataclass
class Issue:
    level: str
    file: str
    message: str

    def __str__(self) -> str:
        return f"{self.level}: {self.file}: {self.message}"


class ValidationFailed(InputDataError):
    def __init__(self, city: str, issues: list[Issue]):
        self.city = city
        self.issues = issues
        errors = [i for i in issues if i.level == "error"]
        lines = "\n".join(f"  {i}" for i in errors)
        super().__init__(f"input for city '{city}' failed validation:\n{lines}")


@dataclass
class CityInputs:
    city: str
    stops: pd.DataFrame
    gps: pd.DataFrame | None = None
    refs: pd.DataFrame | None = None
    truth: pd.DataFrame | None = None
    truth_shapes: pd.DataFrame | None = None
    issues: list[Issue] = field(default_factory=list)

    @property
    def errors(self) -> list[Issue]:
        return [i for i in self.issues if i.level == "error"]

    @property
    def has_truth(self) -> bool:
        return self.truth is not None and self.truth_shapes is not None

    def route_keys(self) -> list[RouteKey]:
        keys = self.stops[["route_id", "direction"]].drop_duplicates()
        return sorted((str(r), int(d)) for r, d in keys.itertuples(index=False))


def _examples(values, limit: int = 5) -> str:
    items = [str(v) for v in list(values)[:limit]]
    more = len(list(values)) - len(items)
    return ", ".join(items) + (f" and {more} more" if more > 0 else "")


def _read(path: Path, required: list[str], issues: list[Issue], dtype: dict | None = None) -> pd.DataFrame | None:
    try:
        df = pd.read_csv(path, dtype=dtype)
    except pd.errors.EmptyDataError:
        issues.append(Issue("error", path.name, "file is empty"))
        return None
    except (pd.errors.ParserError, UnicodeDecodeError) as exc:
        issues.append(Issue("error", path.name, f"cannot parse: {exc}"))
        return None
    df.columns = [str(c).strip() for c in df.columns]
    missing = [c for c in required if c not in df.columns]
    if missing:
        issues.append(Issue("error", path.name, f"missing columns: {', '.join(missing)}"))
        return None
    if df.empty:
        issues.append(Issue("error", path.name, "file has no rows"))
        return None
    return df


def _integer_column(df: pd.DataFrame, column: str, file: str, issues: list[Issue]) -> bool:
    values = pd.to_numeric(df[column], errors="coerce")
    bad = values.isna() | (values != values.round())
    if bad.any():
        issues.append(Issue("error", file, f"{column} must be an integer; bad rows (1-based, after header): {_examples(np.flatnonzero(bad.to_numpy()) + 1)}"))
        return False
    df[column] = values.astype(int)
    return True


def _coordinates(df: pd.DataFrame, file: str, issues: list[Issue], drop: bool) -> pd.DataFrame:
    raw_blank = df["lat"].isna() & df["lon"].isna()
    lat = pd.to_numeric(df["lat"], errors="coerce")
    lon = pd.to_numeric(df["lon"], errors="coerce")
    bad = (lat.isna() | lon.isna() | (lat.abs() > 90) | (lon.abs() > 180) | (lat == 0.0)) & ~raw_blank
    if bad.any():
        action = "dropped" if drop else "treated as missing"
        issues.append(Issue("warning", file, f"{int(bad.sum())} rows have unusable coordinates and were {action}"))
    df["lat"] = lat.where(~bad)
    df["lon"] = lon.where(~bad)
    if drop:
        df = df.dropna(subset=["lat", "lon"]).reset_index(drop=True)
    return df


def blank_placeholders(df: pd.DataFrame, name_column: str, normaliser: NameNormaliser, min_repeats: int) -> int:
    if min_repeats <= 1 or df.empty:
        return 0
    has = df["lat"].notna() & df["lon"].notna()
    if not has.any():
        return 0
    keys = df.loc[has, "lat"].round(6).astype(str) + "," + df.loc[has, "lon"].round(6).astype(str)
    names = df.loc[has, name_column].map(normaliser.normalise)
    distinct = pd.DataFrame({"key": keys, "name": names}).groupby("key")["name"].nunique()
    bad = set(distinct[distinct >= min_repeats].index)
    if not bad:
        return 0
    mask = pd.Series(False, index=df.index)
    mask.loc[has] = keys.isin(bad).to_numpy()
    df.loc[mask, ["lat", "lon"]] = np.nan
    return int(mask.sum())


def _load_stops(folder: Path, issues: list[Issue], normaliser: NameNormaliser, min_repeats: int) -> pd.DataFrame | None:
    path = folder / STOPS_FILE
    if not path.exists():
        issues.append(Issue("error", STOPS_FILE, f"not found in {folder}"))
        return None
    df = _read(path, STOPS_COLUMNS, issues, dtype={"route_id": str, "stop_id": str, "stop_name": str, "stage_name": str, "parent_station": str})
    if df is None:
        return None
    ok = _integer_column(df, "direction", STOPS_FILE, issues) and _integer_column(df, "stop_sequence", STOPS_FILE, issues)
    if not ok:
        return None
    df["route_id"] = df["route_id"].astype(str).str.strip()
    if (df["route_id"] == "").any() or df["route_id"].isin(["nan"]).any():
        issues.append(Issue("error", STOPS_FILE, "route_id must not be blank"))
        return None
    dup = df.duplicated(["route_id", "direction", "stop_sequence"], keep=False)
    if dup.any():
        keys = df.loc[dup, ["route_id", "direction", "stop_sequence"]].drop_duplicates().itertuples(index=False)
        issues.append(Issue("error", STOPS_FILE, f"duplicate (route_id, direction, stop_sequence): {_examples(tuple(k) for k in keys)}"))
    unsorted = []
    for (route, direction), group in df.groupby(["route_id", "direction"], sort=False):
        if not group["stop_sequence"].is_monotonic_increasing:
            unsorted.append(f"{route}/{direction}")
    if unsorted:
        issues.append(Issue("error", STOPS_FILE, f"stop_sequence is not in ascending order for routes: {_examples(unsorted)}"))
    short = df.groupby(["route_id", "direction"]).size()
    short = short[short < 2]
    if len(short):
        issues.append(Issue("error", STOPS_FILE, f"routes need at least two stops: {_examples(f'{r}/{d}' for r, d in short.index)}"))
    blank_names = df["stop_name"].isna() | (df["stop_name"].astype(str).str.strip() == "")
    if blank_names.any():
        issues.append(Issue("warning", STOPS_FILE, f"{int(blank_names.sum())} stops have no name and can only be placed from GPS or interpolation"))
    df["stop_name"] = df["stop_name"].fillna("").astype(str)
    df["stop_id"] = df["stop_id"].fillna("").astype(str)
    for col in ("stage_name", "parent_station"):
        if col in df.columns:
            df[col] = df[col].fillna("").astype(str).str.strip()
    df = _coordinates(df, STOPS_FILE, issues, drop=False)
    n = blank_placeholders(df, "stop_name", normaliser, min_repeats)
    if n:
        issues.append(Issue("warning", STOPS_FILE, f"{n} rows share a placeholder coordinate used by {min_repeats}+ different stops; treated as missing"))
    missing = df["lat"].isna().sum()
    if missing:
        issues.append(Issue("info", STOPS_FILE, f"{int(missing)} of {len(df)} stops have no usable coordinate"))
    return df.sort_values(["route_id", "direction", "stop_sequence"]).reset_index(drop=True)


def _parse_timestamps(values: pd.Series) -> pd.Series:
    numeric = pd.to_numeric(values, errors="coerce")
    if numeric.notna().mean() > 0.5:
        return numeric
    parsed = pd.to_datetime(values, errors="coerce", utc=True)
    return (parsed - pd.Timestamp("1970-01-01", tz="UTC")).dt.total_seconds()


def _load_gps(folder: Path, issues: list[Issue], routes: set[str], keys: set[RouteKey]) -> pd.DataFrame | None:
    path = folder / GPS_FILE
    if not path.exists():
        issues.append(Issue("warning", GPS_FILE, "not found; shapes will come from stop-to-stop routing and no dwell evidence is used"))
        return None
    df = _read(path, GPS_COLUMNS, issues, dtype={"route_id": str, "trip_id": str})
    if df is None:
        return None
    df["route_id"] = df["route_id"].astype(str).str.strip()
    unknown = sorted(set(df["route_id"]) - routes)
    if unknown:
        issues.append(Issue("error", GPS_FILE, f"route_id not found in {STOPS_FILE}: {_examples(unknown)}"))
    if "direction" in df.columns:
        if _integer_column(df, "direction", GPS_FILE, issues):
            pairs = {(str(r), int(d)) for r, d in df[["route_id", "direction"]].drop_duplicates().itertuples(index=False)}
            bad = sorted(f"{r}/{d}" for r, d in pairs - keys if r in routes)
            if bad:
                issues.append(Issue("error", GPS_FILE, f"(route_id, direction) not found in {STOPS_FILE}: {_examples(bad)}"))
    df["timestamp"] = _parse_timestamps(df["timestamp"])
    lat = pd.to_numeric(df["lat"], errors="coerce").to_numpy()
    lon = pd.to_numeric(df["lon"], errors="coerce").to_numpy()
    df["lat"], df["lon"] = normalise_scale(lat, lon)
    bad = df["timestamp"].isna() | df["lat"].isna() | df["lon"].isna() | (df["lat"] == 0.0)
    if bad.any():
        issues.append(Issue("warning", GPS_FILE, f"{int(bad.sum())} rows with unusable timestamp or coordinates were dropped"))
        df = df[~bad].reset_index(drop=True)
    return df


def _load_refs(folder: Path, issues: list[Issue], normaliser: NameNormaliser, min_repeats: int) -> pd.DataFrame | None:
    path = folder / REFS_FILE
    if not path.exists():
        return None
    df = _read(path, REFS_COLUMNS, issues, dtype={"ref_id": str, "name": str, "source": str, "parent_station": str})
    if df is None:
        return None
    df = _coordinates(df, REFS_FILE, issues, drop=True)
    n = blank_placeholders(df, "name", normaliser, min_repeats)
    if n:
        issues.append(Issue("warning", REFS_FILE, f"{n} rows share a placeholder coordinate; dropped"))
        df = df.dropna(subset=["lat", "lon"]).reset_index(drop=True)
    df["name"] = df["name"].fillna("").astype(str)
    df["source"] = df["source"].fillna("refs").astype(str)
    if "parent_station" in df.columns:
        df["parent_station"] = df["parent_station"].fillna("").astype(str).str.strip()
    return df


def _load_truth(folder: Path, issues: list[Issue], keys: set[RouteKey]) -> tuple[pd.DataFrame | None, pd.DataFrame | None]:
    tpath, spath = folder / TRUTH_FILE, folder / TRUTH_SHAPES_FILE
    if not tpath.exists() and not spath.exists():
        return None, None
    if tpath.exists() != spath.exists():
        issues.append(Issue("warning", TRUTH_FILE, f"evaluation needs both {TRUTH_FILE} and {TRUTH_SHAPES_FILE}; skipping evaluation"))
        return None, None
    truth = _read(tpath, TRUTH_COLUMNS, issues, dtype={"route_id": str, "stop_name": str, "stop_id": str})
    shapes = _read(spath, TRUTH_SHAPES_COLUMNS, issues, dtype={"route_id": str})
    if truth is None or shapes is None:
        return None, None
    for df, name, seq in ((truth, TRUTH_FILE, "stop_sequence"), (shapes, TRUTH_SHAPES_FILE, "point_sequence")):
        if not (_integer_column(df, "direction", name, issues) and _integer_column(df, seq, name, issues)):
            return None, None
        df["route_id"] = df["route_id"].astype(str).str.strip()
        df["lat"] = pd.to_numeric(df["lat"], errors="coerce")
        df["lon"] = pd.to_numeric(df["lon"], errors="coerce")
        if df[["lat", "lon"]].isna().any().any():
            issues.append(Issue("error", name, "ground truth must have a coordinate on every row"))
            return None, None
        pairs = {(str(r), int(d)) for r, d in df[["route_id", "direction"]].drop_duplicates().itertuples(index=False)}
        unknown = sorted(f"{r}/{d}" for r, d in pairs - keys)
        if unknown:
            issues.append(Issue("error", name, f"(route_id, direction) not found in {STOPS_FILE}: {_examples(unknown)}"))
    return truth.sort_values(["route_id", "direction", "stop_sequence"]).reset_index(drop=True), shapes.sort_values(
        ["route_id", "direction", "point_sequence"]
    ).reset_index(drop=True)


def read_city(city: CityConfig) -> CityInputs:
    issues: list[Issue] = []
    folder = city.ingest
    s = city.settings
    normaliser = NameNormaliser(s.names.abbreviations, s.names.stopwords)
    if not folder.is_dir():
        issues.append(Issue("error", str(folder), "ingest folder does not exist"))
        return CityInputs(city.name, pd.DataFrame(columns=STOPS_COLUMNS), issues=issues)
    stops = _load_stops(folder, issues, normaliser, s.resolve.placeholder_min_repeats)
    if stops is None:
        return CityInputs(city.name, pd.DataFrame(columns=STOPS_COLUMNS), issues=issues)
    routes = set(stops["route_id"])
    keys = {(str(r), int(d)) for r, d in stops[["route_id", "direction"]].drop_duplicates().itertuples(index=False)}
    gps = _load_gps(folder, issues, routes, keys)
    refs = _load_refs(folder, issues, normaliser, s.resolve.placeholder_min_repeats)
    truth, truth_shapes = _load_truth(folder, issues, keys)
    return CityInputs(city.name, stops, gps, refs, truth, truth_shapes, issues)


def load_city(city: CityConfig) -> CityInputs:
    data = read_city(city)
    if data.errors:
        raise ValidationFailed(city.name, data.issues)
    for issue in data.issues:
        if issue.level == "warning":
            log.warning("%s: %s", city.name, issue)
    return data
