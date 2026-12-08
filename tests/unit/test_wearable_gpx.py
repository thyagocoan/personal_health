from pathlib import Path

import pytest

from api.wearable_gpx import parse
from api.wearables import InvalidWearable, NonSyntheticWearable

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "wearable-route.gpx"


def test_gpx_preserves_order_distinct_points_and_optional_values():
    records = parse(FIXTURE.read_bytes())
    assert len(records) == 10
    waypoint = [record for record in records if record["source"]["record_type"] == "wpt"]
    assert [record["value"] for record in waypoint] == [0.01, 0.02, -2]
    assert all("start_at" not in record for record in waypoint)
    route = [record for record in records if record["source"]["record_type"] == "rtept"]
    assert [record["metric"] for record in route] == ["latitude", "longitude"]
    assert route[0]["start_at"] == "2026-04-04T15:45:00Z"
    assert route[0]["original_start_offset"] == "+11:00"
    track = [record for record in records if record["source"]["record_type"] == "trkpt"]
    assert [record["metric"] for record in track] == [
        "latitude",
        "longitude",
        "elevation",
        "latitude",
        "longitude",
    ]
    assert track[0]["source"]["application"] == "Synthetic route generator"
    assert track[0]["start_at"] == "2026-04-04T16:10:00Z"
    assert track[0]["original_start_offset"] == "+10:00"
    assert track[0]["source"] == track[1]["source"] == track[2]["source"]
    assert track[3]["source"]["point_index"] == 1
    assert "start_at" not in track[3]


def test_gpx_rejects_unmarked_and_external_entities():
    raw = FIXTURE.read_bytes()
    with pytest.raises(NonSyntheticWearable):
        parse(raw.replace(b' synthetic="true"', b"", 1))
    with pytest.raises(InvalidWearable):
        parse(b'<!DOCTYPE gpx SYSTEM "forbidden"><gpx synthetic="true"/>')


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (b'lat="0.05"', b'lat="91"'),
        (b'lon="0.06"', b'lon="180"'),
        (b'lon="0.06"', b""),
        (b"<ele>8.5</ele>", b"<ele>999e999</ele>"),
        (b"T02:10:00+10:00", b"T02:10:00"),
    ],
)
def test_gpx_rejects_invalid_supported_fields(before, after):
    with pytest.raises(InvalidWearable):
        parse(FIXTURE.read_bytes().replace(before, after, 1))
