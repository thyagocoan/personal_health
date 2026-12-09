"""A small FHIR R4 collection profile for reviewed, selected synthetic records."""

import hashlib
import json
import re
from datetime import datetime
from decimal import Decimal
from typing import NoReturn
from uuid import UUID, uuid5

from .imaging import MODALITIES, UID, review_dicom
from .labs import IDENTIFIER, TIMESTAMP, UNITS

FHIR_VERSION = "4.0.1"
PROFILE_VERSION = "synthetic-handoff-v1"
MAX_RECORDS = 20
MAX_OBSERVATIONS = 100
MAX_EXPORT_BYTES = 256 * 1024
SYSTEM = "urn:personal-health-insole:fhir"
NAMESPACE = UUID("f1aa5874-2d20-4688-b2df-455e6d2ac9a6")
DIGEST = re.compile(r"[0-9a-f]{64}")
NUMBER = re.compile(r"-?[0-9]{1,12}(?:\.[0-9]{1,9})?")
UCUM = "http://unitsofmeasure.org"
UCUM_UNITS = frozenset({"g/L", "mg/L", "mmol/L", "umol/L", "%", "10*9/L", "U/L"})
COMPARATORS = frozenset({"<", "<=", ">", ">="})
PATIENT_ID = str(uuid5(NAMESPACE, "synthetic-patient"))
PROFILE_TAG = [{"system": SYSTEM, "code": PROFILE_VERSION, "display": "Synthetic research export"}]


class InvalidFhirExport(ValueError):
    """The selection or FHIR export falls outside the synthetic profile."""


def _invalid(message: str = "Invalid synthetic FHIR profile") -> NoReturn:
    raise InvalidFhirExport(message) from None


def _shape(value: object, expected: set[str], optional: set[str] | None = None) -> dict:
    if (
        not isinstance(value, dict)
        or expected - value.keys()
        or value.keys() - (expected | (optional or set()))
    ):
        _invalid()
    return value


def _text(value: object, *, limit: int = 120, pattern: re.Pattern | None = None) -> str:
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= limit
        or not value.isprintable()
        or value.strip() != value
        or pattern is not None
        and pattern.fullmatch(value) is None
    ):
        _invalid()
    return value


def _instant(value: object) -> str:
    value = _text(value, limit=40, pattern=TIMESTAMP)
    try:
        datetime.fromisoformat(value)
    except ValueError:
        _invalid()
    return value


def _identifier(value: object) -> str:
    return _text(value, limit=64, pattern=IDENTIFIER)


def _uuid(value: object) -> str:
    value = _text(value, limit=36)
    try:
        if str(UUID(value)) == value:
            return value
    except ValueError:
        pass
    _invalid()


def _sha(value: object) -> str:
    return _text(value, limit=64, pattern=DIGEST)


def _oid(value: object) -> str:
    return _text(value, limit=64, pattern=UID)


def _decimal(value: object) -> Decimal:
    return Decimal(_text(value, limit=24, pattern=NUMBER))


def _identity(kind: str, key: str) -> str:
    return str(uuid5(NAMESPACE, f"{kind}/{key}"))


def _reference(resource_id: str) -> dict:
    return {"reference": f"urn:uuid:{resource_id}"}


def _entry(resource: dict) -> dict:
    return {"fullUrl": f"urn:uuid:{resource['id']}", "resource": resource}


def _extension(name: str, value: str) -> dict:
    return {"url": f"{SYSTEM}:{name}", "valueString": value}


def _coded(system: str, code: str) -> dict:
    return {"system": system, "code": code}


def _quantity(amount: object, unit: object, comparator: str | None = None) -> dict:
    unit = _text(unit, limit=24)
    if unit not in UCUM_UNITS:
        _invalid("Unmapped laboratory unit")
    quantity = {"value": _decimal(amount), "system": UCUM, "code": unit, "unit": unit}
    if comparator is not None:
        if comparator not in COMPARATORS:
            _invalid()
        quantity["comparator"] = comparator
    return quantity


def _keys(values: object) -> set[str]:
    if not isinstance(values, list) or len(values) > MAX_OBSERVATIONS:
        _invalid("Invalid laboratory review selection")
    keys = {_sha(value) for value in values}
    if len(keys) != len(values):
        _invalid("Duplicate laboratory review selection")
    return keys


def _record(envelope: object, fields: set[str]) -> tuple[dict, str]:
    envelope = _shape(envelope, {"record_id", "revision", "recorded_at"} | fields)
    record_id = _uuid(envelope["record_id"])
    revision = envelope["revision"]
    if type(revision) is not int or not 1 <= revision <= 20:
        _invalid("Invalid workspace record revision")
    _instant(envelope["recorded_at"])
    return envelope, f"{record_id}/{revision}"


def _provenance(
    target_ids: list[str], row_key: str, envelope: dict, digest: str, source_kind: str
) -> dict:
    return {
        "resourceType": "Provenance",
        "id": _identity("provenance", f"{source_kind}/{row_key}"),
        "target": [_reference(resource_id) for resource_id in target_ids],
        "recorded": envelope["recorded_at"],
        "agent": [{"who": {"display": "Synthetic workspace review"}}],
        "entity": [
            {
                "role": "source",
                "what": {"identifier": {"system": f"{SYSTEM}:sha256", "value": digest}},
            }
        ],
        "extension": [
            _extension("record-id", envelope["record_id"]),
            _extension("record-revision", str(envelope["revision"])),
            _extension("source-format", source_kind),
        ],
    }


def _observation(row: dict, document: dict, row_key: str, digest: str) -> dict:
    review = _sha(row.get("review_id"))
    source_row = {key: value for key, value in row.items() if key != "review_id"}
    canonical = json.dumps(source_row, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    if (
        hashlib.sha256(canonical.encode()).hexdigest() != review
        or row.get("source_sha256") != digest
    ):
        _invalid("Laboratory review and source disagree")
    if (
        row.get("report_id") != document["report_id"]
        or row.get("collected_at") != document["collected_at"]
    ):
        _invalid("Laboratory review and report disagree")
    code = _identifier(row.get("code"))
    code_system = row.get("code_system")
    if code_system in ("loinc", "http://loinc.org"):
        if re.fullmatch(r"[0-9]{1,8}-[0-9]", code) is None:
            _invalid("Invalid supplied LOINC code")
        coding = _coded("http://loinc.org", code)
    elif code_system in (None, "local"):
        coding = _coded(f"{SYSTEM}:lab-code", code)
    else:
        _invalid("Unsupported laboratory code system")

    anchor = row.get("source_anchor")
    if not isinstance(anchor, dict) or anchor.get("kind") != document["source"]["format"]:
        _invalid("Missing laboratory source anchor")
    anchor_json = json.dumps(anchor, sort_keys=True, separators=(",", ":"), allow_nan=False)
    resource = {
        "resourceType": "Observation",
        "id": _identity("observation", f"{row_key}/{review}"),
        "status": "final",
        "category": [
            {
                "coding": [
                    _coded(
                        "http://terminology.hl7.org/CodeSystem/observation-category", "laboratory"
                    )
                ]
            }
        ],
        "code": {"coding": [coding]},
        "subject": _reference(PATIENT_ID),
        "effectiveDateTime": _instant(row["collected_at"]),
        "extension": [
            _extension("review-id", review),
            _extension("source-anchor", _text(anchor_json, limit=220)),
            _extension("source-timestamp", _instant(row.get("reported_timestamp"))),
        ],
    }
    if row.get("name") is not None:
        resource["code"]["text"] = _text(row["name"])
    for field in ("original_value", "original_unit", "flag", "specimen"):
        if row.get(field) is not None:
            resource["extension"].append(_extension(field.replace("_", "-"), _text(row[field])))
    if row.get("method") is not None:
        resource["method"] = {"text": _text(row["method"])}
    if row.get("reference_range") is not None:
        native = _shape(row["reference_range"], set(), {"low", "high", "unit", "text"})
        reference = {"text": _text(native["text"])} if "text" in native else {}
        for bound in ("low", "high"):
            if bound in native:
                reference[bound] = _quantity(
                    native[bound], native.get("unit") or row.get("original_unit")
                )
        if reference:
            resource["referenceRange"] = [reference]
    kind = row.get("value_kind")
    if kind in ("numeric", "comparator"):
        if (row.get("comparator") is not None) != (kind == "comparator"):
            _invalid("Inconsistent laboratory comparator")
        observed_unit = row.get("unit")
        original_unit = row.get("original_unit")
        if not isinstance(original_unit, str):
            _invalid("Missing source unit")
        target_unit, _ = UNITS.get(original_unit, (original_unit, None))
        if observed_unit != target_unit:
            _invalid("Unknown laboratory unit conversion")
        resource["valueQuantity"] = _quantity(
            row.get("value"), observed_unit, row.get("comparator")
        )
    elif kind == "qualitative" and row.get("comparator") is None:
        resource["valueString"] = _text(row.get("original_value"), limit=80)
    else:
        _invalid("Selected laboratory observation is missing or unsupported")
    return resource


def _laboratory(labs: list[dict]) -> list[dict]:
    resources = []
    report_ids = set()
    superseded = set()
    for envelope in labs:
        envelope, row_key = _record(envelope, {"document", "confirmed", "selected"})
        document = _shape(
            envelope["document"],
            {
                "schema_version",
                "synthetic",
                "report_id",
                "amends",
                "collected_at",
                "reported_timestamp",
                "source",
                "observations",
            },
            {"reported_at", "original_reported_at", "issuer", "specimen", "method", "fasting"},
        )
        if (
            document["synthetic"] is not True
            or type(document["schema_version"]) is not int
            or document["schema_version"] != 1
        ):
            _invalid("A server-produced synthetic laboratory document is required")
        report_id = _identifier(document["report_id"])
        if report_id in report_ids:
            _invalid("Duplicate laboratory report")
        report_ids.add(report_id)
        if document["amends"] is not None:
            superseded.add(_identifier(document["amends"]))
        source = _shape(document["source"], {"format", "sha256", "bytes"})
        digest = _sha(source["sha256"])
        if (
            source["format"] not in ("json", "pdf")
            or type(source["bytes"]) is not int
            or not 1 <= source["bytes"] <= 128 * 1024
        ):
            _invalid("Invalid laboratory source metadata")
        observations = document["observations"]
        if not isinstance(observations, list) or not 1 <= len(observations) <= MAX_OBSERVATIONS:
            _invalid("Invalid laboratory document")
        by_review = {}
        for row in observations:
            if not isinstance(row, dict):
                _invalid("Invalid laboratory observation")
            review = _sha(row.get("review_id"))
            if review in by_review:
                _invalid("Duplicate laboratory review identifier")
            by_review[review] = row
        selected, confirmed = _keys(envelope["selected"]), _keys(envelope["confirmed"])
        if not selected or not selected <= confirmed or not confirmed <= by_review.keys():
            _invalid("Selected laboratory observations require matching persisted reviews")
        selected_observations = [
            _observation(by_review[review], document, row_key, digest)
            for review in sorted(selected)
        ]
        report = {
            "resourceType": "DiagnosticReport",
            "id": _identity("report", row_key),
            "status": "amended" if document["amends"] is not None else "final",
            "code": {"text": "Selected synthetic laboratory observations"},
            "subject": _reference(PATIENT_ID),
            "effectiveDateTime": _instant(document["collected_at"]),
            "result": [_reference(row["id"]) for row in selected_observations],
            "identifier": [{"system": f"{SYSTEM}:lab-report", "value": report_id}],
        }
        if "reported_at" in document:
            report["issued"] = _instant(document["reported_at"])
        if document["amends"] is not None:
            report["extension"] = [_extension("amends-report", document["amends"])]
        ids = [report["id"], *(row["id"] for row in selected_observations)]
        resources.extend(
            [
                report,
                *selected_observations,
                _provenance(ids, row_key, envelope, digest, source["format"]),
            ]
        )
    if report_ids & superseded:
        _invalid("Selected laboratory report was superseded")
    if sum(resource["resourceType"] == "Observation" for resource in resources) > MAX_OBSERVATIONS:
        _invalid("Too many laboratory observations in one export")
    return resources


def _imaging(imaging: list[dict]) -> list[dict]:
    studies: dict[str, dict] = {}
    provenance = []
    instances = set()
    for item in imaging:
        envelope, row_key = _record(item, {"imported", "review"})
        imported, review = envelope["imported"], envelope["review"]
        if (
            not isinstance(imported, dict)
            or not isinstance(review, dict)
            or imported.get("synthetic") is not True
        ):
            _invalid("A server-produced synthetic imaging import and review are required")
        try:
            source = imported["source"]
            review_input = {
                key: review[key]
                for key in ("source_sha256", "burned_in_review", "calibration_review")
            }
            normalized = review_dicom(imported, review_input)
            if (
                normalized != review
                or review["burned_in_review"] != "not_seen"
                or review["calibration_review"] == "uncertain"
                or source.get("format") != "dicom"
                or source.get("profile") != "synthetic-dicom-v1"
            ):
                _invalid("Imaging reference requires a current unambiguous review")
            study_uid = _oid(imported["study_instance_uid"])
            series_uid = _oid(imported["series_instance_uid"])
            instance_uid = _oid(imported["sop_instance_uid"])
            class_uid = _oid(imported["sop_class_uid"])
            modality = _text(imported["modality"], limit=4)
            digest = _sha(source["sha256"])
            if modality not in MODALITIES or instance_uid in instances:
                _invalid()
            instances.add(instance_uid)
        except (KeyError, ValueError, TypeError, AttributeError):
            _invalid("Invalid or unreviewed synthetic imaging reference")
        study_id = _identity("imaging-study", study_uid)
        study = studies.setdefault(
            study_id,
            {
                "resourceType": "ImagingStudy",
                "id": study_id,
                "status": "available",
                "subject": _reference(PATIENT_ID),
                "identifier": [{"system": "urn:dicom:uid", "value": f"urn:oid:{study_uid}"}],
                "series": {},
            },
        )
        series = study["series"].setdefault(
            series_uid,
            {
                "uid": series_uid,
                "modality": _coded("http://dicom.nema.org/resources/ontology/DCM", modality),
                "instance": [],
            },
        )
        if series["modality"]["code"] != modality:
            _invalid("Inconsistent DICOM series modality")
        series["instance"].append(
            {"uid": instance_uid, "sopClass": _coded("urn:ietf:rfc:3986", f"urn:oid:{class_uid}")}
        )
        record = _provenance([study_id], row_key, envelope, digest, "dicom")
        record["extension"].extend(
            [
                _extension("review-id", _sha(review["review_id"])),
                _extension("sop-instance-uid", instance_uid),
                _extension("calibration-review", review["calibration_review"]),
            ]
        )
        provenance.append(record)

    for study in studies.values():
        study["series"] = [series for _, series in sorted(study["series"].items())]
        for series in study["series"]:
            series["instance"].sort(key=lambda instance: instance["uid"])
        study["numberOfSeries"] = len(study["series"])
        study["numberOfInstances"] = sum(len(series["instance"]) for series in study["series"])
    return [*studies.values(), *provenance]


def _json(value: object) -> str:
    """Serialize FHIR decimals as JSON numbers without binary rounding or scale loss."""
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, dict):
        return (
            "{"
            + ",".join(f"{_json(key)}:{_json(item)}" for key, item in sorted(value.items()))
            + "}"
        )
    if isinstance(value, list):
        return "[" + ",".join(_json(item) for item in value) + "]"
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), allow_nan=False)


def export_fhir_bundle(labs: list[dict], imaging: list[dict]) -> bytes:
    """Project explicitly selected server-held records to a deterministic local exchange."""
    if (
        not isinstance(labs, list)
        or not isinstance(imaging, list)
        or not 1 <= len(labs) + len(imaging) <= MAX_RECORDS
    ):
        _invalid("Select a bounded non-empty set of source records")
    resources = [
        {"resourceType": "Patient", "id": PATIENT_ID, "active": True},
        *_laboratory(labs),
        *_imaging(imaging),
    ]
    entries = [
        _entry(resource)
        for resource in sorted(
            resources, key=lambda resource: (resource["resourceType"], resource["id"])
        )
    ]
    bundle = {
        "resourceType": "Bundle",
        "id": _identity("bundle", hashlib.sha256(_json(entries).encode()).hexdigest()),
        "type": "collection",
        "meta": {"tag": PROFILE_TAG},
        "entry": entries,
    }
    raw = _json(bundle).encode("utf-8")
    validate_fhir_bundle(raw)
    return raw


def export_clinician_handoff(selected: list[dict]) -> bytes:
    """Export an exact list of server-resolved selections and nothing else."""
    if not isinstance(selected, list) or not 1 <= len(selected) <= MAX_RECORDS:
        _invalid("Select a bounded non-empty handoff")
    families: dict[str, list[dict]] = {"lab": [], "imaging": []}
    for item in selected:
        item = _shape(item, {"kind", "record"})
        if not isinstance(item["kind"], str) or item["kind"] not in families:
            _invalid("Unsupported clinical handoff record kind")
        families[item["kind"]].append(item["record"])
    return export_fhir_bundle(families["lab"], families["imaging"])


def _unique_object(fields: list[tuple[str, object]]) -> dict:
    result = dict(fields)
    if len(result) != len(fields):
        _invalid("Duplicate FHIR JSON fields")
    return result


def _validate_extensions(extensions: object) -> dict[str, str]:
    if not isinstance(extensions, list) or len(extensions) > 12:
        _invalid()
    values = {}
    for original in extensions:
        extension = _shape(original, {"url", "valueString"})
        url = _text(extension["url"])
        if not url.startswith(f"{SYSTEM}:") or url in values:
            _invalid()
        values[url] = _text(extension["valueString"], limit=220)
    return values


def _validate_quantity(raw: object) -> None:
    quantity = _shape(raw, {"unit", "code", "system", "value"}, {"comparator"})
    amount = quantity["value"]
    if (
        type(amount) not in {int, Decimal}
        or not NUMBER.fullmatch(str(amount))
        or quantity["system"] != UCUM
        or quantity["unit"] != quantity["code"]
        or quantity["unit"] not in UCUM_UNITS
        or ("comparator" in quantity and quantity["comparator"] not in COMPARATORS)
    ):
        _invalid()


def _validate_observation(resource: dict) -> None:
    required = {
        "resourceType",
        "id",
        "status",
        "category",
        "code",
        "subject",
        "effectiveDateTime",
        "extension",
    }
    _shape(resource, required, {"method", "referenceRange", "valueQuantity", "valueString"})
    if resource["status"] != "final" or resource["subject"] != _reference(PATIENT_ID):
        _invalid()
    _instant(resource["effectiveDateTime"])
    code = _shape(resource["code"], {"coding"}, {"text"})
    if not isinstance(code["coding"], list) or len(code["coding"]) != 1:
        _invalid()
    coding = _shape(code["coding"][0], {"system", "code"})
    if coding["system"] not in {f"{SYSTEM}:lab-code", "http://loinc.org"}:
        _invalid()
    _identifier(coding["code"])
    if len(resource.keys() & {"valueQuantity", "valueString"}) != 1:
        _invalid()
    if "valueQuantity" in resource:
        _validate_quantity(resource["valueQuantity"])
    else:
        _text(resource["valueString"], limit=80)
    extensions = _validate_extensions(resource["extension"])
    _sha(extensions.get(f"{SYSTEM}:review-id"))
    _text(extensions.get(f"{SYSTEM}:source-anchor"), limit=220)
    _instant(extensions.get(f"{SYSTEM}:source-timestamp"))


def _validate_report(resource: dict) -> set[str]:
    _shape(
        resource,
        {
            "resourceType",
            "id",
            "status",
            "code",
            "subject",
            "effectiveDateTime",
            "result",
            "identifier",
        },
        {"issued", "extension"},
    )
    if (
        resource["status"] not in {"final", "amended"}
        or resource["subject"] != _reference(PATIENT_ID)
        or resource["code"] != {"text": "Selected synthetic laboratory observations"}
    ):
        _invalid()
    _instant(resource["effectiveDateTime"])
    if "issued" in resource:
        _instant(resource["issued"])
    if resource["status"] == "amended":
        _identifier(_validate_extensions(resource.get("extension")).get(f"{SYSTEM}:amends-report"))
    result = resource["result"]
    if not isinstance(result, list) or not 1 <= len(result) <= MAX_OBSERVATIONS:
        _invalid()
    refs = {_text(_shape(reference, {"reference"})["reference"]) for reference in result}
    if len(refs) != len(result):
        _invalid()
    return refs


def _validate_study(resource: dict) -> None:
    _shape(
        resource,
        {
            "resourceType",
            "id",
            "status",
            "subject",
            "identifier",
            "series",
            "numberOfSeries",
            "numberOfInstances",
        },
    )
    series = resource["series"]
    if (
        resource["status"] != "available"
        or resource["subject"] != _reference(PATIENT_ID)
        or not isinstance(series, list)
        or not 1 <= len(series) <= MAX_RECORDS
        or type(resource["numberOfSeries"]) is not int
        or resource["numberOfSeries"] != len(series)
    ):
        _invalid()
    series_uids = set()
    instance_uids = set()
    for original in series:
        part = _shape(original, {"uid", "modality", "instance"})
        uid = _oid(part["uid"])
        modality = _shape(part["modality"], {"system", "code"})
        instances = part["instance"]
        if (
            uid in series_uids
            or modality["code"] not in MODALITIES
            or not isinstance(instances, list)
            or not 1 <= len(instances) <= MAX_RECORDS
        ):
            _invalid()
        series_uids.add(uid)
        for original in instances:
            instance = _shape(original, {"uid", "sopClass"})
            instance_uid = _oid(instance["uid"])
            sop = _shape(instance["sopClass"], {"system", "code"})
            code = _text(sop["code"], limit=80)
            if instance_uid in instance_uids or not code.startswith("urn:oid:"):
                _invalid()
            _oid(code.removeprefix("urn:oid:"))
            instance_uids.add(instance_uid)
    if type(resource["numberOfInstances"]) is not int or resource["numberOfInstances"] != len(
        instance_uids
    ):
        _invalid()


def _validate_provenance(resource: dict) -> set[str]:
    _shape(resource, {"resourceType", "id", "target", "recorded", "agent", "entity", "extension"})
    _instant(resource["recorded"])
    if resource["agent"] != [{"who": {"display": "Synthetic workspace review"}}]:
        _invalid()
    targets = resource["target"]
    entity = resource["entity"]
    if not isinstance(targets, list) or not 1 <= len(targets) <= MAX_OBSERVATIONS:
        _invalid()
    references = set()
    for original in targets:
        target = _shape(original, {"reference"})
        ref = _text(target["reference"])
        if not ref.startswith("urn:uuid:") or ref in references:
            _invalid()
        _uuid(ref.removeprefix("urn:uuid:"))
        references.add(ref)
    if not isinstance(entity, list) or len(entity) != 1:
        _invalid()
    source = _shape(entity[0], {"role", "what"})
    if source["role"] != "source":
        _invalid()
    origin = _shape(_shape(source["what"], {"identifier"})["identifier"], {"system", "value"})
    if origin["system"] != f"{SYSTEM}:sha256":
        _invalid()
    _sha(origin["value"])
    extensions = _validate_extensions(resource["extension"])
    _uuid(extensions.get(f"{SYSTEM}:record-id"))
    _text(extensions.get(f"{SYSTEM}:record-revision"), pattern=re.compile(r"[1-9][0-9]*"))
    if extensions.get(f"{SYSTEM}:source-format") not in {"json", "pdf", "dicom"}:
        _invalid()
    return references


def validate_fhir_bundle(raw: bytes) -> dict:
    """Decode a bounded exchange and verify the repository's R4 subset and reference graph."""
    if not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_EXPORT_BYTES:
        _invalid("Synthetic FHIR export exceeds capacity")
    try:
        bundle = _shape(
            json.loads(raw, parse_float=Decimal, object_pairs_hook=_unique_object),
            {"resourceType", "id", "type", "meta", "entry"},
        )
        entries = bundle["entry"]
        if (
            bundle["resourceType"] != "Bundle"
            or bundle["type"] != "collection"
            or bundle["meta"] != {"tag": PROFILE_TAG}
            or not isinstance(entries, list)
            or not 3 <= len(entries) <= MAX_OBSERVATIONS + 2 * MAX_RECORDS + 1
        ):
            _invalid()
        seen = set()
        clinical = set()
        provenance = set()
        observations = set()
        reports = set()
        for original in entries:
            entry = _shape(original, {"fullUrl", "resource"})
            resource = _shape(entry["resource"], {"id", "resourceType"}, set(entry["resource"]))
            resource_id = _uuid(resource["id"])
            url = f"urn:uuid:{resource_id}"
            if entry["fullUrl"] != url or url in seen:
                _invalid()
            seen.add(url)
            role = resource["resourceType"]
            if role == "Patient":
                if resource != {"resourceType": "Patient", "id": PATIENT_ID, "active": True}:
                    _invalid()
            elif role == "Observation":
                _validate_observation(resource)
                clinical.add(url)
                observations.add(url)
            elif role == "DiagnosticReport":
                reports.update(_validate_report(resource))
                clinical.add(url)
            elif role == "ImagingStudy":
                _validate_study(resource)
                clinical.add(url)
            elif role == "Provenance":
                provenance.update(_validate_provenance(resource))
            else:
                _invalid()
        if (
            f"urn:uuid:{PATIENT_ID}" not in seen
            or not clinical
            or provenance != clinical
            or observations != reports
        ):
            _invalid("Synthetic FHIR bundle has unresolved or missing provenance")
        expected_id = _identity("bundle", hashlib.sha256(_json(entries).encode()).hexdigest())
        if bundle["id"] != expected_id:
            _invalid("Synthetic FHIR bundle integrity check failed")
    except (KeyError, TypeError, OverflowError, RecursionError, UnicodeError, json.JSONDecodeError):
        _invalid()
    return bundle
