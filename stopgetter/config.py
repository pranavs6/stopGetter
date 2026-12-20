from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Any

import yaml

from stopgetter.errors import ConfigError

DEFAULT_CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
CITY_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


@dataclass
class OsrmConfig:
    url: str = "http://localhost:5050"
    profile: str = "driving"
    timeout_s: float = 30.0
    retries: int = 3
    backoff_s: float = 0.5
    max_table_size: int = 100
    approach: str = "curb"


@dataclass
class NamesConfig:
    fuzzy_cutoff: float = 0.75
    geo_fuzzy_cutoff: float = 0.65
    geo_radius_m: float = 1000.0
    stopwords: list[str] = field(default_factory=list)
    abbreviations: dict[str, str] = field(default_factory=dict)


@dataclass
class ResolveConfig:
    max_candidates: int = 25
    centroid_window: int = 3
    max_centroid_distance_m: float = 5000.0
    dedupe_m: float = 3.0
    use_gps_filter: bool = True
    gps_max_offset_m: float = 60.0
    kerb_side: str = "left"
    kerb_tolerance_m: float = 2.0
    order_tolerance_m: float = 50.0
    detour_factor: float = 3.0
    detour_min_m: float = 800.0
    placeholder_min_repeats: int = 3
    unreachable_penalty_factor: float = 10.0


@dataclass
class SearchConfig:
    method: str = "shape"
    window: int = 4
    skip_penalty_m: float = 400.0
    lateral_weight: float = 1.0
    consistency_weight: float = 0.5
    road_weight: float = 0.05
    dwell_weight: float = 1.5
    dwell_cap_m: float = 60.0
    dwell_lateral_m: float = 40.0
    hint_weight: float = 0.1
    hint_cap_m: float = 250.0
    min_spacing_m: float = 15.0
    spacing_penalty_m: float = 100.0
    backward_tolerance_m: float = 20.0
    max_lateral_m: float = 60.0


@dataclass
class InterpolateConfig:
    hint_max_offset_m: float = 250.0
    use_dwells: bool = True
    dwell_snap_m: float = 200.0
    dwell_lateral_m: float = 40.0
    dwell_explained_m: float = 60.0


@dataclass
class GpsConfig:
    enabled: bool = True
    max_speed_kmh: float = 100.0
    min_step_m: float = 10.0
    dwell_eps_m: float = 25.0
    dwell_min_samples: int = 2
    dwell_min_duration_s: float = 10.0
    dwell_max_gap_s: float = 120.0
    consensus_eps_m: float = 30.0
    consensus_min_trip_share: float = 0.4
    match_max_points: int = 100
    match_radius_m: float = 30.0
    shape_sample_m: float = 25.0
    shape_agreement_m: float = 30.0
    spur_step_m: float = 10.0
    spur_radius_m: float = 20.0
    spur_min_m: float = 60.0
    spur_max_m: float = 1500.0
    spur_support_share: float = 0.5
    loop_radius_m: float = 30.0
    loop_min_gap_m: float = 300.0
    reversal_angle_deg: float = 150.0
    direction_match_radius_m: float = 300.0
    agreement: str = "median"
    support_share: float = 0.0
    stitch: bool = True
    stitch_min_overlap_m: float = 300.0
    stitch_min_gain_m: float = 200.0
    stitch_end_m: float = 60.0


@dataclass
class EvaluateConfig:
    along_route_tolerance_m: float = 50.0
    lateral_cap_m: float = 150.0
    shape_tolerance_m: float = 30.0
    shape_match_threshold: float = 0.9
    sample_step_m: float = 10.0


@dataclass
class StationsConfig:
    cluster_m: float = 250.0


@dataclass
class ReportConfig:
    chrome_path: str = DEFAULT_CHROME
    chrome_timeout_s: float = 120.0
    appendix: bool = False


@dataclass
class Settings:
    osrm: OsrmConfig = field(default_factory=OsrmConfig)
    names: NamesConfig = field(default_factory=NamesConfig)
    resolve: ResolveConfig = field(default_factory=ResolveConfig)
    search: SearchConfig = field(default_factory=SearchConfig)
    interpolate: InterpolateConfig = field(default_factory=InterpolateConfig)
    gps: GpsConfig = field(default_factory=GpsConfig)
    evaluate: EvaluateConfig = field(default_factory=EvaluateConfig)
    stations: StationsConfig = field(default_factory=StationsConfig)
    report: ReportConfig = field(default_factory=ReportConfig)


@dataclass
class CityConfig:
    name: str
    ingest: Path
    generated_dir: Path
    settings: Settings
    dev_routes: list[str] = field(default_factory=list)
    workers: int = 4
    note: str = ""
    group: str = ""
    gps_label: str = ""

    @property
    def geojson_path(self) -> Path:
        return self.generated_dir / f"{self.name}.geojson"

    @property
    def artefact_dir(self) -> Path:
        return self.generated_dir / self.name

    @property
    def metrics_path(self) -> Path:
        return self.artefact_dir / "metrics.json"

    @property
    def report_path(self) -> Path:
        return self.artefact_dir / "report.pdf"

    def line_report_path(self, route_id: str, direction: int) -> Path:
        return self.artefact_dir / "lines" / f"{route_id}_{direction}.pdf"


@dataclass
class Config:
    root: Path
    generated_dir: Path
    workers: int
    settings: Settings
    cities: dict[str, CityConfig]

    def city(self, name: str) -> CityConfig:
        if name not in self.cities:
            known = ", ".join(sorted(self.cities)) or "none"
            raise ConfigError(f"unknown city '{name}' (configured: {known})")
        return self.cities[name]

    def select(self, name: str | None, all_cities: bool) -> list[CityConfig]:
        if all_cities:
            return [self.cities[k] for k in sorted(self.cities)]
        if name:
            return [self.city(name)]
        if len(self.cities) == 1:
            return list(self.cities.values())
        raise ConfigError("choose a city with --city NAME or use --all")


def _coerce(value: Any, current: Any, name: str) -> Any:
    if isinstance(current, bool):
        if not isinstance(value, bool):
            raise ConfigError(f"{name} must be true or false")
        return value
    if isinstance(current, int):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ConfigError(f"{name} must be a number")
        return int(value)
    if isinstance(current, float):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ConfigError(f"{name} must be a number")
        return float(value)
    if isinstance(current, list):
        if not isinstance(value, list):
            raise ConfigError(f"{name} must be a list")
        return [str(v) for v in value]
    if isinstance(current, dict):
        if not isinstance(value, dict):
            raise ConfigError(f"{name} must be a mapping")
        return {str(k).lower(): str(v).lower() for k, v in value.items()}
    if isinstance(current, str):
        return str(value)
    return value


def apply_overrides(target: Any, data: dict[str, Any], prefix: str = "") -> None:
    known = {f.name for f in fields(target)}
    for key, value in data.items():
        if key not in known:
            raise ConfigError(f"unknown config key: {prefix}{key}")
        current = getattr(target, key)
        if is_dataclass(current):
            if not isinstance(value, dict):
                raise ConfigError(f"{prefix}{key} must be a mapping")
            apply_overrides(current, value, f"{prefix}{key}.")
        else:
            setattr(target, key, _coerce(value, current, f"{prefix}{key}"))


def check_settings(s: Settings, where: str) -> None:
    if s.osrm.approach not in ("unrestricted", "curb"):
        raise ConfigError(f"{where}osrm.approach must be 'unrestricted' or 'curb'")
    if s.search.method not in ("shape", "road"):
        raise ConfigError(f"{where}search.method must be 'shape' or 'road'")
    if s.search.window < 1:
        raise ConfigError(f"{where}search.window must be at least 1")
    if s.resolve.kerb_side not in ("left", "right", "none"):
        raise ConfigError(f"{where}resolve.kerb_side must be 'left', 'right' or 'none'")
    if s.stations.cluster_m <= 0:
        raise ConfigError(f"{where}stations.cluster_m must be positive")


def _city(name: str, entry: Any, root: Path, generated: Path, settings: Settings, workers: int) -> CityConfig:
    if not CITY_NAME.match(name):
        raise ConfigError(f"city name '{name}' must be lower case letters, digits, '-' or '_'")
    if not isinstance(entry, dict) or "ingest" not in entry:
        raise ConfigError(f"cities.{name} needs at least an 'ingest' folder")
    allowed = {"ingest", "osrm", "dev_routes", "overrides", "note", "group", "gps"}
    extra = set(entry) - allowed
    if extra:
        raise ConfigError(f"unknown keys in cities.{name}: {', '.join(sorted(extra))}")
    city_settings = copy.deepcopy(settings)
    if "osrm" in entry:
        city_settings.osrm.url = str(entry["osrm"])
    if "overrides" in entry:
        if not isinstance(entry["overrides"], dict):
            raise ConfigError(f"cities.{name}.overrides must be a mapping")
        apply_overrides(city_settings, entry["overrides"], f"cities.{name}.overrides.")
    check_settings(city_settings, f"cities.{name}.")
    ingest = Path(entry["ingest"])
    if not ingest.is_absolute():
        ingest = root / ingest
    dev = [str(v) for v in entry.get("dev_routes", [])]
    return CityConfig(name, ingest, generated, city_settings, dev, workers, str(entry.get("note", "")), str(entry.get("group", "")), str(entry.get("gps", "")))


def load_config(path: Path | str) -> Config:
    path = Path(path)
    if not path.exists():
        raise ConfigError(f"config file not found: {path}")
    with path.open() as fh:
        data = yaml.safe_load(fh) or {}
    if not isinstance(data, dict):
        raise ConfigError("config root must be a mapping")
    root = path.resolve().parent
    data = dict(data)
    cities_raw = data.pop("cities", None) or {}
    generated = Path(data.pop("generated_dir", "generated"))
    if not generated.is_absolute():
        generated = root / generated
    workers = data.pop("workers", 4)
    if isinstance(workers, bool) or not isinstance(workers, int) or workers < 1:
        raise ConfigError("workers must be a positive integer")
    settings = Settings()
    apply_overrides(settings, data)
    check_settings(settings, "")
    if not isinstance(cities_raw, dict):
        raise ConfigError("cities must be a mapping of city name to settings")
    cities = {str(k): _city(str(k), v, root, generated, settings, workers) for k, v in cities_raw.items()}
    return Config(root, generated, workers, settings, cities)
