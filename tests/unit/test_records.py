from uuid import UUID

import pytest

from api.records import decode_record, record_key
from api.storage import StorageIntegrityError, _json_bytes

ID = UUID("ca1f0c3f-9b19-42d8-9bd0-fcf7c041a9d8")


def test_record_snapshot_requires_canonical_bytes_and_family_identity():
    snapshot = {
        "synthetic": True,
        "version": 1,
        "id": str(ID),
        "family": "fixture-note",
        "revisions": [{"saved_at": "2026-01-01T00:00:00+00:00", "payload": {"synthetic": True}}],
    }
    raw = _json_bytes(snapshot)
    key = record_key("fixture-note", ID)
    assert decode_record(raw, key) == snapshot
    with pytest.raises(StorageIntegrityError, match="noncanonical"):
        decode_record(raw + b"\n", key)
    with pytest.raises(StorageIntegrityError, match="Invalid workspace record"):
        decode_record(raw, record_key("diary", ID))
    snapshot["revisions"][0]["payload"] = {"synthetic": False}
    with pytest.raises(StorageIntegrityError, match="Invalid workspace record"):
        decode_record(_json_bytes(snapshot), key)
