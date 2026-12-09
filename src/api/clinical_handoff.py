"""Resolve explicit IDs and revisions before a synthetic clinical exchange."""

from uuid import UUID

from .fhir_export import InvalidFhirExport
from .records import WorkspaceRecords
from .storage import StorageConflict


def audit_lab_lineage(inventory: list[dict]) -> dict[str, str]:
    """Require an unambiguous forward chain for saved report amendments."""
    successors = {}
    parents = {}
    for item in inventory:
        document = item["payload"]["document"]
        child, parent = document["report_id"], document.get("amends")
        identity = parent, document.get("source", {}).get("sha256")
        if child in parents and parents[child] != identity:
            raise InvalidFhirExport("Competing versions of a laboratory report")
        parents[child] = identity
        if parent is not None:
            if parent in successors and successors[parent] != child:
                raise InvalidFhirExport("Competing laboratory amendments")
            successors[parent] = child
    for report, successor in successors.items():
        visited = {report}
        while successor in successors:
            if successor in visited:
                raise InvalidFhirExport("Cyclic laboratory amendments")
            visited.add(successor)
            successor = successors[successor]
    return successors


def export_options(repository: WorkspaceRecords) -> dict:
    labs = repository.list("lab", details=True)
    imaging = repository.list("imaging", details=True)
    lab_complete = labs["next"] is None
    try:
        superseded = audit_lab_lineage(labs["records"])
    except InvalidFhirExport:
        lab_complete = False
    options = []
    if lab_complete:
        for item in labs["records"]:
            payload = item["payload"]
            document = payload["document"]
            if document["report_id"] in superseded:
                continue
            reviews = [
                {"id": row["review_id"], "label": row["code"]}
                for row in document["observations"]
                if row["review_id"] in payload["confirmed"] and row["value_kind"] != "missing"
            ]
            if reviews:
                options.append(
                    {
                        "family": "lab",
                        "id": item["id"],
                        "revision": item["revision"],
                        "label": document["report_id"],
                        "reviews": reviews,
                    }
                )
    for item in imaging["records"]:
        payload = item["payload"]
        review = payload["review"]
        if (
            review
            and review["burned_in_review"] == "not_seen"
            and review["calibration_review"] != "uncertain"
        ):
            options.append(
                {
                    "family": "imaging",
                    "id": item["id"],
                    "revision": item["revision"],
                    "label": f"{payload['imported']['modality']} · {item['id']}",
                }
            )
    return {
        "synthetic": True,
        "options": options,
        "partial_families": (["lab"] if not lab_complete else [])
        + (["imaging"] if imaging["next"] else []),
    }


def resolve_selections(repository: WorkspaceRecords, selections: object) -> list[dict]:
    if not isinstance(selections, list) or not 1 <= len(selections) <= 20:
        raise InvalidFhirExport("Select at most 20 saved records")
    if any(not isinstance(item, dict) for item in selections):
        raise InvalidFhirExport("Invalid clinical selection")
    items = {}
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
        if key in items or type(item["revision"]) is not int or item["revision"] < 1:
            raise InvalidFhirExport("Duplicate selection or invalid revision")
        items[key] = item

    key_list = list(items)
    audit_family = "lab" if any(family == "lab" for family, _ in key_list) else None
    records, inventory = repository.snapshot(key_list, audit_family=audit_family)
    superseded = audit_lab_lineage(inventory)
    chosen = []
    for (family, record_id), item in items.items():
        record = records.get((family, record_id))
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
