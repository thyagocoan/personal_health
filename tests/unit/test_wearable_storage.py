import base64
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet

from api.recovery import _load_backup
from api.storage import (
    Storage,
    StorageIntegrityError,
    _digest,
    _json_bytes,
    wearable_capture_id,
)
from api.wearables import parse_wearable

FIXTURE_DIR = Path(__file__).parents[1] / "fixtures"


def test_first_wearable_marks_binding_without_permitting_wrong_database(tmp_path):
    storage = Storage(
        "unused",
        tmp_path / "objects",
        tmp_path / "ledger",
        tmp_path / "head",
        Fernet.generate_key(),
        Fernet.generate_key(),
    )
    storage.object_dir.mkdir()
    instance = uuid4()
    storage.bind_object_directory(str(instance))
    original = storage.object_binding.read_bytes()
    storage.bind_object_directory(str(instance))
    assert storage.object_binding.read_bytes() == original

    def connection(database_id):
        return SimpleNamespace(
            execute=lambda _: SimpleNamespace(fetchone=lambda: {"instance_id": database_id})
        )

    storage.ledger.bootstrap()
    with storage.ledger.locked():
        storage._mark_wearable_binding(connection(instance))
    assert (
        storage.object_cipher.decrypt(storage.object_binding.read_bytes()) != str(instance).encode()
    )
    assert storage._check_binding(connection(instance)) == (str(instance), True)
    with pytest.raises(StorageIntegrityError):
        storage._check_binding(connection(uuid4()))


def test_wearable_tombstone_has_its_own_capture_scope_and_preserves_checkpoint(tmp_path):
    storage = Storage(
        "unused",
        tmp_path / "objects",
        tmp_path / "ledger",
        tmp_path / "head",
        Fernet.generate_key(),
        Fernet.generate_key(),
    )
    storage.ledger.bootstrap()
    source_hash = _digest(b"synthetic source")
    capture = wearable_capture_id("fit", source_hash)
    assert capture != wearable_capture_id("apple-health", source_hash)
    insole_id, wearable_id = str(uuid4()), str(uuid4())
    with storage.ledger.locked() as state:
        storage.ledger.append(state, insole_id, capture)
    with storage.ledger.locked() as state:
        insole_only = state.checkpoint()
        assert state.contains_capture(capture)
        assert not state.contains_capture(capture, "wearable")
        storage.ledger.append(state, wearable_id, capture, "wearable")
    with storage.ledger.locked() as state:
        assert state.covers(insole_only)
        assert state.entry_for_session(insole_id, "wearable") is None
        assert state.entry_for_session(wearable_id) is None
        assert state.entry_for_session(wearable_id, "wearable")["capture_id"] == capture


def test_backup_v1_insole_manifest_remains_loadable(tmp_path):
    raw = (FIXTURE_DIR / "golden-insole.json").read_bytes()
    capture_id = "86a7171a-5c08-4c67-8dee-46fcc9c2d5ca"
    legacy = {
        "version": 1,
        "source_instance": str(uuid4()),
        "ledger_checkpoint": {"instance": str(uuid4()), "count": 0, "hash": _digest(b"[]")},
        "originals": [
            {
                "session_id": str(uuid4()),
                "capture_id": capture_id,
                "size": len(raw),
                "sha256": _digest(raw),
                "data": base64.b64encode(raw).decode(),
            }
        ],
    }
    key = Fernet(Fernet.generate_key())
    backup = tmp_path / "legacy.fixture.fernet"
    backup.write_bytes(key.encrypt(_json_bytes(legacy)))
    loaded = _load_backup(backup, key)
    assert loaded["originals"][0]["kind"] == "insole"
    assert loaded["originals"][0]["raw"] == raw


@pytest.mark.parametrize(
    ("name", "source_format"),
    [("wearable-apple.xml", "apple-health"), ("wearable-garmin.fit", "fit")],
)
def test_backup_v2_reparses_encrypted_raw_and_rejects_changed_values(tmp_path, name, source_format):
    raw = (FIXTURE_DIR / name).read_bytes()
    normalized = parse_wearable(raw, source_format)
    digest = _digest(raw)
    original = {
        "kind": "wearable",
        "session_id": str(uuid4()),
        "capture_id": wearable_capture_id(source_format, digest),
        "source_format": source_format,
        "size": len(raw),
        "sha256": digest,
        "data": base64.b64encode(raw).decode(),
        "normalized": normalized,
    }
    payload = {
        "version": 2,
        "source_instance": str(uuid4()),
        "ledger_checkpoint": {"instance": str(uuid4()), "count": 0, "hash": _digest(b"[]")},
        "originals": [original],
    }
    key = Fernet(Fernet.generate_key())
    backup = tmp_path / "wearable.fixture.fernet"
    backup.write_bytes(key.encrypt(_json_bytes(payload)))
    restored = _load_backup(backup, key)["originals"][0]
    assert restored["raw"] == raw and restored["normalized"] == normalized

    assert normalized["records"]
    normalized["records"][0]["value"] = "tampered"
    backup.write_bytes(key.encrypt(_json_bytes(payload)))
    with pytest.raises(StorageIntegrityError, match="manifest does not match"):
        _load_backup(backup, key)
