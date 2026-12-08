"""Exercise transaction rollback after writing an original, inside disposable Compose."""

import base64
import json
import sys
from unittest.mock import patch
from uuid import uuid4

from api.fixture import parse_fixture
from api.storage import Storage

storage = Storage.from_env()
capture = str(uuid4())
fixture = json.loads(base64.b64decode(sys.argv[1], validate=True))
fixture["capture_id"] = capture
raw = json.dumps(fixture).encode()
parse_fixture(raw)
insert = Storage._insert
attempted = []


class PlannedInterruption(Exception):
    """Abort the database transaction just after the original and row are written."""


def interrupt_before_commit(instance, conn, session_id, capture_id, raw_bytes, sha256):
    insert(instance, conn, session_id, capture_id, raw_bytes, sha256)
    attempted.append(session_id)
    raise PlannedInterruption


with patch.object(Storage, "_insert", interrupt_before_commit):
    try:
        storage.create(capture, raw)
    except PlannedInterruption:
        pass
    else:
        raise AssertionError("Did not exercise rollback")

orphan = storage.object_path(attempted[0])
assert storage.get(attempted[0]) is None
assert orphan.is_file()
storage.initialize()
assert not orphan.exists()
session_id, created = storage.create(capture, raw)
assert created and storage.get(session_id)[0] == raw
assert storage.create(capture, raw) == (session_id, False)
assert storage.delete(session_id) == 204
