from __future__ import annotations

import logging
from dataclasses import dataclass

import numpy as np

from stopgetter.config import InterpolateConfig
from stopgetter.errors import OsrmError, OsrmUnavailable
from stopgetter.gps import StopEvidence
from stopgetter.osrm import OsrmClient
from stopgetter.resolve import StopRecord
from stopgetter.spatial import Polyline

log = logging.getLogger(__name__)

PROJECTION_TOLERANCE_M = 50.0
PROJECTION_MAX_LATERAL_M = 200.0


@dataclass
class Gap:
    prev: int | None
    run: list[int]
    next: int | None


def find_gaps(records: list[StopRecord]) -> list[Gap]:
    gaps: list[Gap] = []
    run: list[int] = []
    prev = None
    for i, r in enumerate(records):
        if r.resolved:
            if run:
                gaps.append(Gap(prev, run, i))
                run = []
            prev = i
        else:
            run.append(i)
    if run:
        gaps.append(Gap(prev, run, None))
    return gaps


def project_resolved(records: list[StopRecord], shape: Polyline) -> dict[int, float]:
    chain: dict[int, float] = {}
    last = 0.0
    for i, r in enumerate(records):
        if not r.resolved:
            continue
        p = shape.project(
            r.lat,
            r.lon,
            near_chainage=last,
            max_lateral_m=PROJECTION_MAX_LATERAL_M,
            min_chainage=max(last - PROJECTION_TOLERANCE_M, 0.0),
        )
        if p.lateral_m > PROJECTION_MAX_LATERAL_M:
            continue
        chain[i] = p.chainage_m
        last = max(last, p.chainage_m)
    return chain


def even_positions(c0: float, c1: float, m: int) -> list[float]:
    return [c0 + (k + 1) * (c1 - c0) / (m + 1) for k in range(m)]


def dwell_chainages(segment: Polyline, evidence: list[StopEvidence], c0: float, c1: float, cfg: InterpolateConfig) -> list[float]:
    out = []
    for e in evidence:
        for p in segment.projections(e.lat, e.lon, cfg.dwell_lateral_m):
            if c0 + cfg.dwell_explained_m < p.chainage_m < c1 - cfg.dwell_explained_m:
                out.append(p.chainage_m)
    return sorted(out)


def match_dwells(expected: list[float], dwells: list[float], snap_m: float) -> list[int | None]:
    m, q = len(expected), len(dwells)
    if m == 0 or q == 0:
        return [None] * m
    free = snap_m
    cost = np.full((m + 1, q + 1), np.inf)
    cost[0, :] = 0.0
    choice = np.zeros((m + 1, q + 1), dtype=int)
    for i in range(1, m + 1):
        for j in range(0, q + 1):
            best, how = cost[i - 1, j] + free, 0
            if j > 0:
                if cost[i, j - 1] < best:
                    best, how = cost[i, j - 1], 1
                d = abs(dwells[j - 1] - expected[i - 1])
                if d <= snap_m and cost[i - 1, j - 1] + d < best:
                    best, how = cost[i - 1, j - 1] + d, 2
            cost[i, j] = best
            choice[i, j] = how
    out: list[int | None] = [None] * m
    i, j = m, q
    while i > 0:
        how = choice[i, j]
        if how == 2:
            out[i - 1] = j - 1
            i, j = i - 1, j - 1
        elif how == 1:
            j -= 1
        else:
            i -= 1
    return out


def place_in_segment(
    records: list[StopRecord],
    run: list[int],
    segment: Polyline,
    c0: float,
    c1: float,
    evidence: list[StopEvidence],
    cfg: InterpolateConfig,
    base_method: str,
) -> None:
    m = len(run)
    positions: list[float | None] = [None] * m
    methods = [base_method] * m
    if cfg.use_dwells and evidence:
        dwells = dwell_chainages(segment, evidence, c0, c1, cfg)
        assigned = match_dwells(even_positions(c0, c1, m), dwells, cfg.dwell_snap_m)
        for k, d in enumerate(assigned):
            if d is not None:
                positions[k] = dwells[d]
                methods[k] = "gps_dwell"
    anchors = [(-1, c0)] + [(k, p) for k, p in enumerate(positions) if p is not None] + [(m, c1)]
    for (ka, ca), (kb, cb) in zip(anchors, anchors[1:]):
        inner = list(range(ka + 1, kb))
        if not inner:
            continue
        floor = ca
        for k in inner:
            r = records[run[k]]
            if not r.has_hint:
                continue
            p = segment.project(r.hint_lat, r.hint_lon, near_chainage=(ca + cb) / 2, max_lateral_m=cfg.hint_max_offset_m)
            if p.lateral_m <= cfg.hint_max_offset_m and floor < p.chainage_m < cb:
                positions[k] = p.chainage_m
                methods[k] = "hint_projection"
                floor = p.chainage_m
        sub = [(ka, ca)] + [(k, positions[k]) for k in inner if positions[k] is not None] + [(kb, cb)]
        for (sa, pa), (sb, pb) in zip(sub, sub[1:]):
            gap = list(range(sa + 1, sb))
            for k, pos in zip(gap, even_positions(pa, pb, len(gap))):
                positions[k] = pos
    for k, i in enumerate(run):
        r = records[i]
        r.lat, r.lon = segment.point_at(positions[k])
        r.status = "dwell" if methods[k] == "gps_dwell" else "interpolated"
        r.method = methods[k]


def fill_gaps(
    records: list[StopRecord],
    client: OsrmClient,
    cfg: InterpolateConfig,
    shape: Polyline | None = None,
    evidence: list[StopEvidence] | None = None,
) -> None:
    evidence = evidence or []
    gaps = find_gaps(records)
    if not gaps:
        return
    chain = project_resolved(records, shape) if shape is not None else {}
    spacing = _median_spacing(chain)
    for gap in gaps:
        if gap.prev is not None and gap.next is not None:
            _fill_between(records, gap, client, cfg, shape, chain, evidence)
        elif shape is not None and (gap.prev in chain or gap.next in chain) and spacing:
            _fill_end(records, gap, shape, chain, spacing, evidence, cfg)
        else:
            for i in gap.run:
                records[i].notes.append("no resolved neighbour on one side and no GPS shape to extend along")


def _median_spacing(chain: dict[int, float]) -> float | None:
    if len(chain) < 2:
        return None
    items = sorted(chain.items())
    per_stop = [(c2 - c1) / (i2 - i1) for (i1, c1), (i2, c2) in zip(items, items[1:]) if c2 > c1]
    return float(np.median(per_stop)) if per_stop else None


def _fill_between(records, gap: Gap, client, cfg, shape, chain, evidence) -> None:
    p, n = gap.prev, gap.next
    if shape is not None and p in chain and n in chain and chain[n] > chain[p]:
        place_in_segment(records, gap.run, shape, chain[p], chain[n], evidence, cfg, "along_gps_shape")
        return
    a, b = records[p], records[n]
    try:
        route = client.route([(a.lat, a.lon), (b.lat, b.lon)])
        segment = Polyline(route.geometry)
    except OsrmUnavailable:
        raise
    except (OsrmError, ValueError) as exc:
        for i in gap.run:
            records[i].notes.append(f"could not route between neighbours: {exc}")
        return
    place_in_segment(records, gap.run, segment, 0.0, segment.length_m, evidence, cfg, "along_road_route")


def _fill_end(records, gap: Gap, shape: Polyline, chain, spacing: float, evidence, cfg) -> None:
    m = len(gap.run)
    if gap.prev is None:
        anchor = chain[gap.next]
        step = min(spacing, anchor / m)
        c0, c1 = anchor - (m + 1) * step, anchor
    else:
        anchor = chain[gap.prev]
        step = min(spacing, (shape.length_m - anchor) / m)
        c0, c1 = anchor, anchor + (m + 1) * step
    if step < 1.0:
        for i in gap.run:
            records[i].notes.append("GPS shape does not extend beyond the resolved stops")
        return
    place_in_segment(records, gap.run, shape, c0, c1, evidence, cfg, "extended_gps_shape")
