import hashlib
import json

import pytest

from api.lab_documents import (
    InvalidLabDocument,
    build_synthetic_lab_pdf,
    import_lab_document,
    reviewed_lab_document_trends,
)


def specimen_report(**overrides):
    return {
        "synthetic": True,
        "report_id": "synthetic-fixture-report",
        "collected_at": "2026-04-05T02:20:00+10:00",
        "reported_at": "2026-04-05T03:00:00+10:00",
        "issuer": "Synthetic lab",
        "specimen": "fictional serum",
        "method": "synthetic assay",
        "observations": [
            {
                "code": "fixture-protein",
                "value": "1500",
                "unit": "mg/L",
                "flag": "H",
                "reference_range": {"low": "800", "high": "1200", "unit": "mg/L"},
                "comment": "Fictional (not patient data)",
            },
            {"code": "fixture-limit", "value": "< 3", "unit": "g/L"},
            {"code": "fixture-label", "value": "Not detected", "kind": "qualitative"},
            {"code": "fixture-missing", "value": None},
        ],
        **overrides,
    }


def imported(report):
    return import_lab_document(json.dumps(report).encode(), "json")


def test_structured_import_keeps_original_fields_reference_and_json_anchor():
    report = imported(specimen_report())
    first, limit, qualitative, missing = report["observations"]
    assert report["collected_at"] == "2026-04-04T16:20:00Z"
    assert report["reported_at"] == "2026-04-04T17:00:00Z"
    assert first["value"] == "1.500" and first["unit"] == "g/L"
    assert first["original_value"] == "1500" and first["original_unit"] == "mg/L"
    assert first["flag"] == "H"
    assert first["reference_range"]["low"] == "800"
    assert first["reference_range"]["unit"] == "mg/L"
    assert first["method"] == "synthetic assay"
    assert first["source_anchor"] == {"kind": "json", "json_pointer": "/observations/0"}
    assert limit["comparator"] == "<" and limit["value_kind"] == "comparator"
    assert qualitative["original_value"] == "Not detected" and qualitative["value"] is None
    assert missing["value_kind"] == "missing" and missing["original_value"] is None


def test_pdf_round_trips_a_genuine_bounded_static_page_and_binds_review_to_source():
    fixture = specimen_report()
    raw = build_synthetic_lab_pdf(fixture)
    assert raw.startswith(b"%PDF-1.4\n")
    pdf = import_lab_document(raw, "pdf")
    assert pdf["source"]["sha256"] == hashlib.sha256(raw).hexdigest()
    first, second, *_ = pdf["observations"]
    anchor = first["source_anchor"]
    assert anchor["kind"] == "pdf" and anchor["page"] == 1
    assert anchor["coordinate_system"] == "pdf_points_bottom_left"
    assert anchor["region"][1] > second["source_anchor"]["region"][1]
    assert first["comment"] == "Fictional (not patient data)"
    assert first["review_id"] != imported(fixture)["observations"][0]["review_id"]


@pytest.mark.parametrize(
    "change",
    [
        lambda raw: raw.replace(b"%Synthetic-Lab-Report-v1\n", b"%Unmarked-Fictional-Report\n"),
        lambda raw: raw + b"\n% appended bytes\n",
        lambda raw: raw.replace(b"/Count 1", b"/Count 2"),
        lambda raw: raw.replace(b"/Root 1 0 R", b"/Root 1 0 R /Encrypt 8 0 R"),
    ],
)
def test_pdf_rejects_any_bytes_outside_the_static_profile(change):
    with pytest.raises(InvalidLabDocument):
        import_lab_document(change(build_synthetic_lab_pdf(specimen_report())), "pdf")


def test_trends_require_review_and_respect_assays_qualified_results_and_amendments():
    first = imported(specimen_report())
    replacement = imported(
        specimen_report(report_id="synthetic-amendment", amends=first["report_id"])
    )
    different_assay = imported(
        specimen_report(report_id="synthetic-other", method="other synthetic assay")
    )
    all_keys = [
        row["review_id"]
        for report in (first, replacement, different_assay)
        for row in report["observations"]
    ]
    reports = [first, replacement, different_assay]
    assert reviewed_lab_document_trends(reports, [])["series"] == []
    confirmed = reviewed_lab_document_trends(reports, all_keys)
    assert confirmed["superseded_report_ids"] == [first["report_id"]]
    assert {group["method"]: len(group["observations"]) for group in confirmed["series"]} == {
        "synthetic assay": 1,
        "other synthetic assay": 1,
    }
    assert all(group["code"] == "fixture-protein" for group in confirmed["series"])
    with pytest.raises(InvalidLabDocument, match="do not match"):
        reviewed_lab_document_trends(
            [replacement, first], [different_assay["observations"][0]["review_id"]]
        )


@pytest.mark.parametrize(
    "observation",
    [
        {"code": "x", "value": "1.2.3", "unit": "g/L"},
        {"code": "x", "value": "<1.2", "comparator": ">"},
        {"code": "x", "value": "1.2", "reference_range": {"low": "2", "high": "1"}},
    ],
)
def test_rejects_malformed_observations(observation):
    with pytest.raises(InvalidLabDocument):
        imported(specimen_report(observations=[observation]))


def test_rejects_unmarked_or_ambiguous_json():
    with pytest.raises(InvalidLabDocument):
        imported(specimen_report(synthetic=False))
    raw = (
        json.dumps(specimen_report())
        .encode()
        .replace(b'"synthetic": true', b'"synthetic":true,"synthetic":true')
    )
    with pytest.raises(InvalidLabDocument):
        import_lab_document(raw, "json")


def test_trends_keep_code_systems_and_missing_units_separate():
    baseline = {"code": "synthetic-code", "value": "1.2", "unit": "g/L"}
    documents = [
        imported(
            specimen_report(
                report_id="first", observations=[{**baseline, "code_system": "synthetic-A"}]
            )
        ),
        imported(
            specimen_report(
                report_id="second", observations=[{**baseline, "code_system": "synthetic-B"}]
            )
        ),
        imported(specimen_report(report_id="third", observations=[{**baseline, "unit": None}])),
    ]
    confirmed = [document["observations"][0]["review_id"] for document in documents]
    series = reviewed_lab_document_trends(documents, confirmed)["series"]
    assert [item["code_system"] for item in series] == ["synthetic-A", "synthetic-B"]
