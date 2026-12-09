"""Resolve explicit IDs and revisions before a synthetic clinical exchange."""

from uuid import UUID

from .fhir_export import InvalidFhirExport
from .records import WorkspaceRecords
from .storage import StorageConflict


def resolve_selections(repository: WorkspaceRecords, selections: object) -> list[dict]:
    if not isinstance(selections, list) or not 1 <= len(selections) <= 20:
        raise InvalidFhirExport("Select at most 20 saved records")
    if any(not isinstance(item, dict) for item in selections):
        raise InvalidFhirExport("Invalid clinical selection")
    superseded = set()
    if any(item.get("family") == "lab" for item in selections):
        page = repository.list("lab", details=True)
        if page["next"]:
            raise InvalidFhirExport("The laboratory amendment check exceeds capacity")
        superseded = {
            row["payload"]["document"]["amends"]
            for row in page["records"]
            if row["payload"]["document"].get("amends")
        }
    chosen = []
    ids = set()
    for item in selections:
        family = item.get("family")
        if family not in ("lab", "imaging") or set(item) != (
            {"family", "id", "revision", "reviews"}
            if family == "lab"
            else {"family", "id", "revision"}
        ):
            raise InvalidFhirExport("Select a record and its exact revision")
        try:
            record_id = UUID(item["id"])
        except (TypeError, ValueError, AttributeError):
            raise InvalidFhirExport("Invalid selected record ID") from None
        key = (family, record_id)
        if key in ids or type(item["revision"]) is not int or item["revision"] < 1:
            raise InvalidFhirExport("Duplicate selection or invalid revision")
        ids.add(key)
        record = repository.get(family, record_id)
        if record is None or item["revision"] != record["revision"]:
            raise StorageConflict("selection_changed")
        payload = record["payload"]
        envelope = {
            "record_id": str(record_id),
            "revision": record["revision"],
            "recorded_at": record["saved_at"],
        }
        if family == "lab":
            if payload["document"]["report_id"] in superseded:
                raise InvalidFhirExport("Selected report has been superseded")
            envelope.update(
                document=payload["document"],
                confirmed=payload["confirmed"],
                selected=item["reviews"],
            )
        else:
            envelope.update(imported=payload["imported"], review=payload["review"])
        chosen.append({"kind": family, "record": envelope})
    return chosen
