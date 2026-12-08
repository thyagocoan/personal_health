import hashlib
import json
from pathlib import Path

import pytest

from api.fixture import InvalidFixture, frame_page, parse_fixture, session_summary

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


@pytest.fixture
def golden_bytes():
    return (FIXTURES / "golden-insole.json").read_bytes()


@pytest.fixture
def document(golden_bytes):
    return json.loads(golden_bytes)


def test_golden_summary_and_replay(golden_bytes):
    fixture = parse_fixture(golden_bytes)
    sha256 = hashlib.sha256(golden_bytes).hexdigest()
    summary = session_summary("synthetic-session", sha256, fixture)

    assert summary["source_sha256"] == sha256
    assert summary["synthetic"]
    assert summary["metrics"]["contact_threshold_kpa"] == 20
    assert not summary["metrics"]["cadence"]["available"]
    assert (summary["sides"]["left"]["observed"], summary["sides"]["left"]["expected"]) == (4, 5)
    assert (summary["sides"]["right"]["observed"], summary["sides"]["right"]["expected"]) == (5, 5)

    left = frame_page(fixture, "left", 0, 5)
    assert [frame.get("max_kpa") for frame in left] == [0, 40, None, 45, 0]
    assert [frame.get("contact_count") for frame in left] == [0, 2, None, 3, 0]
    assert left[2] == {"ordinal": 2, "elapsed_ms": 20, "status": "missing"}
    assert frame_page(fixture, "left", 2, 2) == left[2:4]
    assert frame_page(fixture, "left", 5, 2) == []

    right = frame_page(fixture, "right", 0, 5)
    assert [frame["max_kpa"] for frame in right] == [0, 20, 55, 40, 0]
    assert [frame["contact_count"] for frame in right] == [0, 1, 4, 2, 0]


def test_retained_fixture_has_distinct_identity_and_pressure_data(golden_bytes):
    original = parse_fixture(golden_bytes)
    retained = parse_fixture((FIXTURES / "retained-insole.json").read_bytes())
    assert retained.capture_id != original.capture_id
    assert retained.frames != original.frames


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("synthetic", False),
        ("synthetic", 1),
        ("schema_version", 2),
        ("schema_version", True),
        ("calibration", "unsupported"),
        ("unit", "Pa"),
        ("capture_id", "identifier"),
        ("started_at", "2026-01-01T00:00:00-03:00"),
    ],
)
def test_invalid_metadata(document, field, value):
    document[field] = value
    with pytest.raises(InvalidFixture, match="^invalid fixture$"):
        parse_fixture(json.dumps(document).encode())


@pytest.mark.parametrize("values", [[0, 1], [0, -1, 2, 3], [0, True, 2, 3], [0, 1e1000, 2, 3]])
def test_invalid_pressure_grid(document, values):
    document["frames"][0]["values"] = values
    with pytest.raises(InvalidFixture):
        parse_fixture(json.dumps(document).encode())


def test_rejects_ambiguous_keys_and_declared_range(document, golden_bytes):
    duplicate_key = golden_bytes.replace(
        b'"schema_version": 1', b'"schema_version": 1, "schema_version": 1'
    )
    with pytest.raises(InvalidFixture):
        parse_fixture(duplicate_key)
    document["sides"]["left"]["last_ordinal"] = 10_000
    with pytest.raises(InvalidFixture):
        parse_fixture(json.dumps(document).encode())


def test_rejects_duplicate_ordinals_and_conflicting_clock(document):
    document["frames"][1] = document["frames"][0]
    with pytest.raises(InvalidFixture):
        parse_fixture(json.dumps(document).encode())
    document["frames"].pop(0)
    document["frames"][0]["elapsed_ms"] = 4
    with pytest.raises(InvalidFixture):
        parse_fixture(json.dumps(document).encode())
