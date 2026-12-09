import json
from uuid import uuid4

import pytest

from api import api as owner_api
from api.clinical_handoff import audit_lab_lineage, resolve_selections
from api.clinical_records import lab_example
from api.fhir_export import InvalidFhirExport, export_fhir_bundle, validate_fhir_bundle
from api.imaging import build_synthetic_dicom, import_dicom, review_dicom
from api.lab_documents import import_lab_document


def test_mixed_fhir_round_trip_preserves_exact_verified_values_and_scope():
    stamp = "2026-12-08T00:00:00+00:00"
    source = import_lab_document(lab_example("pdf"), "pdf")
    observed = source["observations"][0]["review_id"]
    lab = {
        "record_id": str(uuid4()),
        "revision": 2,
        "recorded_at": stamp,
        "document": source,
        "confirmed": [observed],
        "selected": [observed],
    }
    imported = import_dicom(build_synthetic_dicom(burned_in_annotation="NO"))
    review = review_dicom(
        imported,
        {
            "source_sha256": imported["source"]["sha256"],
            "burned_in_review": "not_seen",
            "calibration_review": "unavailable",
        },
    )
    imaging = {
        "record_id": str(uuid4()),
        "revision": 2,
        "recorded_at": stamp,
        "imported": imported,
        "review": review,
    }
    data = export_fhir_bundle([lab], [imaging])
    assert data == export_fhir_bundle([lab], [imaging])
    bundle = validate_fhir_bundle(data)
    assert {entry["resource"]["resourceType"] for entry in bundle["entry"]} == {
        "Patient",
        "DiagnosticReport",
        "Observation",
        "ImagingStudy",
        "Provenance",
    }
    assert b'"value":1.500' in data and b'"source-anchor"' not in data
    assert b"pdf_points_bottom_left" in data
    assert b"data_base64" not in data
    mutated = json.loads(data)
    mutated["entry"][0]["fullUrl"] = "urn:uuid:missing"
    with pytest.raises(InvalidFhirExport):
        validate_fhir_bundle(json.dumps(mutated).encode())
    with pytest.raises(InvalidFhirExport, match="persisted"):
        export_fhir_bundle([lab | {"confirmed": []}], [])


def test_amendment_inventory_rejects_competing_revisions():
    rows = [
        {"payload": {"document": {"report_id": report, "amends": "original"}}}
        for report in ("amend-a", "amend-b")
    ]
    with pytest.raises(InvalidFhirExport, match="Competing"):
        audit_lab_lineage(rows)


def test_same_report_id_requires_matching_original_digest():
    def report(digest):
        return {
            "payload": {
                "document": {"report_id": "one", "amends": None, "source": {"sha256": digest}}
            }
        }

    assert not audit_lab_lineage([report("a" * 64), report("a" * 64)])
    with pytest.raises(InvalidFhirExport, match="Competing"):
        audit_lab_lineage([report("a" * 64), report("b" * 64)])


def test_stored_amendment_prevents_original_only_trend_and_export(monkeypatch):
    record_id, amended_id = uuid4(), uuid4()
    first = {
        "id": str(record_id),
        "revision": 2,
        "saved_at": "2026-12-08T00:00:00+00:00",
        "payload": {
            "document": {"report_id": "original", "amends": None},
            "confirmed": [],
        },
    }
    amendment = {
        "id": str(amended_id),
        "payload": {"document": {"report_id": "latest", "amends": "original"}},
    }

    class Repository:
        def snapshot(self, keys, *, audit_family):
            assert keys == [("lab", record_id)] and audit_family == "lab"
            return {("lab", record_id): first}, [first, amendment]

    repository = Repository()
    monkeypatch.setattr(owner_api, "WorkspaceRecords", lambda _storage: repository)
    with pytest.raises(owner_api.ApiError) as caught:
        owner_api._reviewed_lab_series(None, [record_id])
    assert caught.value.status_code == 409 and caught.value.detail == "report_superseded"
    with pytest.raises(InvalidFhirExport, match="superseded"):
        resolve_selections(
            repository, [{"family": "lab", "id": str(record_id), "revision": 2, "reviews": []}]
        )
