from pathlib import Path

import pytest

from api import wearable_csv
from api.wearable_csv import parse
from api.wearables import InvalidWearable, NonSyntheticWearable

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "wearable-samples.csv"


def test_csv_preserves_measurements_provenance_dst_and_missing_values():
    raw = FIXTURE.read_bytes()
    records = parse(raw)
    assert records == parse(raw.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
    assert [record["metric"] for record in records] == [
        "heart_rate",
        "hrv_rmssd",
        "steps",
        "sleep_stage",
    ]
    heart, variation, steps, stage = records
    assert (heart["value"], heart["unit"], heart["original_value"]) == (75, "bpm", "75")
    assert heart["start_at"] == "2026-01-03T21:30:00Z"
    assert heart["end_at"] == "2026-01-03T21:30:05Z"
    assert heart["original_start_offset"] == "+11:00"
    assert variation["unit"] == "ms" and "end_at" not in variation
    assert steps["value"] == 0
    assert stage["source"]["index"] == 4
    assert stage["source"]["application"] == "Synthetic fixture, CSV"
    assert stage["end_at"] == "2026-04-04T16:10:00Z"
    assert stage["original_end_offset"] == "+10:00"
    assert "unit" not in stage


def test_csv_rejects_unmarked_and_wrong_schema():
    raw = FIXTURE.read_bytes()
    with pytest.raises(NonSyntheticWearable):
        parse(raw.partition(b"\n")[2])
    with pytest.raises(InvalidWearable):
        parse(raw.replace(b",value,unit,", b",unit,value,", 1))


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (b"heart_rate,", b"unsupported,"),
        (b",75,bpm,", b",75,count,"),
        (b",75,bpm,", b",nan,bpm,"),
        (b"08:30:00+11:00", b"08:30:00"),
        (b"08:30:00+11:00", b"08:30:00+12:60"),
        (b"08:30:05+11:00", b"08:29:05+11:00"),
        (b",0,count,", b",0.5,count,"),
        (b"Synthetic CSV writer", b'"broken'),
        (b"Synthetic CSV writer", b'Synthetic "CSV writer'),
        (b"Synthetic CSV writer", b"extra,unquoted"),
        (b"Synthetic CSV writer", b'"line one\nline two"'),
    ],
)
def test_csv_rejects_unsupported_or_malformed_rows(old, new):
    with pytest.raises(InvalidWearable):
        parse(FIXTURE.read_bytes().replace(old, new, 1))


def test_csv_bounds_even_unavailable_rows_and_physical_lines(monkeypatch):
    raw = FIXTURE.read_bytes()
    marker, header, *_ = raw.splitlines()
    prelude = b"\n".join((marker, header)) + b"\n"
    blank_value = b"heart_rate,2026-01-01T00:00:00Z,,,bpm,Synthetic\n"
    monkeypatch.setattr(wearable_csv, "MAX_RECORDS", 2)
    assert parse(prelude + blank_value * 2) == []
    with pytest.raises(InvalidWearable):
        parse(prelude + blank_value * 3)
    with pytest.raises(InvalidWearable):
        parse(prelude + b"," * wearable_csv.MAX_LINE_BYTES + b"\n")
