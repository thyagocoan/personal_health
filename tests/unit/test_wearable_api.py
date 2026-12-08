import asyncio
from pathlib import Path
from uuid import uuid4

import pytest

from api import api


def test_import_conflicts_if_deleted_before_response(monkeypatch):
    raw = (Path(__file__).parents[1] / "fixtures" / "wearable-apple.xml").read_bytes()
    import_id = str(uuid4())

    async def upload(_):
        return raw

    class DeletedImport:
        def create_wearable(self, source_format, original, normalized):
            assert source_format == "apple-health"
            assert original == raw and normalized["synthetic"] is True
            return import_id, False

        def get_wearable(self, saved_id) -> None:
            assert saved_id == import_id

    monkeypatch.setattr(api, "_bounded_body", upload)
    with pytest.raises(api.ApiError) as error:
        asyncio.run(api.import_wearable(None, None, DeletedImport(), "apple-health"))
    assert (error.value.status_code, error.value.detail) == (409, "capture_deleted")
