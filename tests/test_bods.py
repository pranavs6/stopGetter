from __future__ import annotations

from pathlib import Path

from tools.bods import Position, Store, load_positions, parse_siri

FIXTURE = Path(__file__).parent / "fixtures" / "bods_sample.xml"


def test_parse_siri_reads_positions_and_cycle():
    positions, cycle = parse_siri(FIXTURE.read_bytes())
    assert cycle == 5.0
    assert len(positions) == 5
    lines = sorted(p.line_name for p in positions)
    assert lines.count("19") == 2 and lines.count("73") == 2
    p = next(p for p in positions if p.line_name == "19")
    assert p.vehicle_ref and p.recorded_at.startswith("2026-")
    assert 51.0 < p.lat < 52.0 and -1.0 < p.lon < 1.0
    assert p.direction_ref in ("1", "2")


def test_store_skips_positions_it_has_seen(tmp_path):
    positions, _ = parse_siri(FIXTURE.read_bytes())
    store = Store(tmp_path)
    assert store.append(positions) == 5
    assert store.append(positions) == 0
    assert Store(tmp_path).append(positions[:2]) == 0
    df = load_positions(tmp_path)
    assert len(df) == 5 and df["timestamp"].notna().all()


def test_position_row_matches_fields():
    from tools.bods import FIELDS

    p = Position("V", "1", "19", "1", "J", "A", "Z", "", "2026-12-20T20:00:00+00:00", 51.5, -0.1, "90")
    assert len(p.row()) == len(FIELDS)
