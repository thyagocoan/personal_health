import pytest

from api.training_records import training_snapshot


def test_training_snapshot_preserves_original_and_rejects_invalid_splits():
    import_id = "a859a41b-3100-4fbc-9f9a-f1ef735ddb26"
    original = {"metric": "workout", "value": "cycling"}
    source = {
        "id": import_id,
        "records": [original],
        "source_format": "fit",
        "source_sha256": "a" * 64,
    }
    draft = {
        "synthetic": True,
        "day": "2026-12-08",
        "sport": "running",
        "effort": 7,
        "splits_seconds": [60, 62],
        "workout": {"import_id": import_id, "index": 0},
    }
    record = training_snapshot(draft, source)
    assert record["sport"] == "running" and record["workout"]["source_sha256"] == "a" * 64
    assert "original" not in record["workout"]
    with pytest.raises(ValueError, match="splits"):
        training_snapshot(draft | {"splits_seconds": [False]}, source)
