"""Local, authenticated endpoints for synthetic health imports."""

import hashlib
import hmac
import json
import logging
import os
import re
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit
from uuid import UUID
from zoneinfo import ZoneInfoNotFoundError

from fastapi import Depends, FastAPI, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.exceptions import HTTPException

from .capture_records import capture_snapshot
from .clinical_handoff import audit_lab_lineage, export_options, resolve_selections
from .clinical_records import decode_clinical_source, imaging_snapshot, lab_example, lab_snapshot
from .diary_records import diary_snapshot
from .fhir_export import FHIR_VERSION, InvalidFhirExport, export_clinician_handoff
from .fixture import (
    MAX_PAGE_SIZE,
    MAX_UPLOAD_BYTES,
    Fixture,
    InvalidFixture,
    Side,
    frame_page,
    parse_fixture,
    session_summary,
)
from .imaging import build_synthetic_dicom, dicom_preview
from .lab_documents import reviewed_lab_document_trends
from .labs import normalize_report, verified_trends
from .meal_planning import calculate_meal_plan, supplement_review
from .nutrition import NutritionInputError, calculate_diary, synthetic_foods
from .nutrition_capture import capture_draft, confirm_capture
from .records import RECORD_FAMILIES, WorkspaceRecords
from .rehab import RehabInputError, rehab_diary, review_rehab_plan
from .storage import Storage, StorageConflict
from .timeline import daily_timeline
from .training_records import training_snapshot
from .wearables import InvalidWearable, NonSyntheticWearable, WearableFormat, parse_wearable
from .workspace_dashboard import dashboard

TOKEN_FORMAT = re.compile(rb"[A-Za-z0-9._~-]{32,256}")
MUTATION_METHODS = {"DELETE", "PATCH", "POST", "PUT"}
LOGGER = logging.getLogger(__name__)
MAX_SYNTHETIC_JSON_BYTES = 128 * 1024


class ApiError(HTTPException):
    def __init__(self, status: int, code: str, headers: dict[str, str] | None = None):
        super().__init__(status, code, headers)


def _read_token() -> bytes:
    with Path(os.environ["PHI_TOKEN_FILE"]).open("rb") as token_file:
        content = token_file.read(259)
    token = content.rstrip(b"\r\n")
    if len(content) > 258 or TOKEN_FORMAT.fullmatch(token) is None:
        raise ValueError("invalid local token file")
    return token


def _read_origin() -> str:
    origin = os.environ["PHI_ORIGIN"]
    parsed = urlsplit(origin)
    if parsed.scheme not in {"http", "https"} or origin != f"{parsed.scheme}://{parsed.netloc}":
        raise ValueError("invalid local origin")
    if parsed.hostname not in {"127.0.0.1", "localhost", "::1"} or parsed.username is not None:
        raise ValueError("expected a loopback origin")
    if parsed.port == 0:
        raise ValueError("invalid local origin port")
    return origin


@asynccontextmanager
async def _lifespan(application: FastAPI):
    try:
        application.state.token = _read_token()
        application.state.origin = _read_origin()
        storage = Storage.from_env()
        await run_in_threadpool(storage.initialize)
        application.state.storage = storage
    except Exception:  # noqa: BLE001 - startup diagnostics can expose storage configuration.
        raise RuntimeError("Local API initialization failed") from None
    yield


app = FastAPI(lifespan=_lifespan, docs_url=None, redoc_url=None, openapi_url=None)


def _error(status: int, code: str, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse({"error": {"code": code}}, status_code=status, headers=headers)


@app.middleware("http")
async def _apply_response_controls(request: Request, call_next):
    try:
        response = await call_next(request)
    except Exception:  # noqa: BLE001 - log a stable message without private exception details.
        LOGGER.error("Unhandled synthetic API request failure")
        response = _error(500, "internal_error")
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.exception_handler(HTTPException)
async def _handle_http_error(_: Request, error: HTTPException) -> JSONResponse:
    code = (
        error.detail
        if isinstance(error, ApiError)
        else {
            404: "not_found",
            405: "method_not_allowed",
        }.get(error.status_code, "request_failed")
    )
    return _error(error.status_code, code, error.headers)


@app.exception_handler(RequestValidationError)
async def _handle_invalid_request(_: Request, error: RequestValidationError) -> JSONResponse:
    if any(item["loc"][:1] == ("path",) for item in error.errors()):
        return _error(404, "not_found")
    return _error(422, "invalid_request")


def _authorize(request: Request):
    auth_headers = request.headers.getlist("authorization")
    header = auth_headers[0] if len(auth_headers) == 1 else ""
    scheme, separator, supplied = header.partition(" ")
    token = supplied.encode("latin-1", errors="replace")
    if (
        not separator
        or scheme.lower() != "bearer"
        or TOKEN_FORMAT.fullmatch(token) is None
        or not hmac.compare_digest(request.app.state.token, token)
    ):
        raise ApiError(401, "unauthorized", {"WWW-Authenticate": "Bearer"})

    origins = request.headers.getlist("origin")
    if request.method in MUTATION_METHODS and origins and origins != [request.app.state.origin]:
        raise ApiError(403, "origin_denied")


def _storage(request: Request) -> Storage:
    return request.app.state.storage


Authorized = Annotated[None, Depends(_authorize)]
SessionStorage = Annotated[Storage, Depends(_storage)]


def _load_fixture(storage: Storage, session_id: UUID) -> tuple[Fixture, str]:
    saved = storage.get(str(session_id))
    if saved is None:
        raise ApiError(404, "not_found")
    raw, digest = saved
    return parse_fixture(raw), digest


async def _bounded_body(request: Request, max_bytes: int = MAX_UPLOAD_BYTES) -> bytes:
    declared = request.headers.get("content-length")
    if declared is not None:
        if re.fullmatch(r"[0-9]{1,20}", declared) is None:
            raise ApiError(422, "invalid_request")
        if int(declared) > max_bytes:
            raise ApiError(413, "upload_too_large")

    payload = bytearray()
    async for chunk in request.stream():
        if len(payload) + len(chunk) > max_bytes:
            raise ApiError(413, "upload_too_large")
        payload.extend(chunk)
    return bytes(payload)


async def _synthetic_json(request: Request) -> dict:
    media_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if media_type != "application/json":
        raise ApiError(415, "json_required")
    raw = await _bounded_body(request, MAX_SYNTHETIC_JSON_BYTES)
    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError):
        raise ApiError(422, "invalid_json") from None
    if not isinstance(payload, dict) or payload.get("synthetic") is not True:
        raise ApiError(422, "synthetic_input_required")
    return payload


@app.get("/healthz")
def health():
    return {"status": "ok"}


@app.get("/v1/auth/check")
def check_authentication(_: Authorized):
    return Response(status_code=204)


@app.post("/v1/imports/insole-sessions")
async def import_session(request: Request, _: Authorized, storage: SessionStorage):
    raw = await _bounded_body(request)
    try:
        fixture = await run_in_threadpool(parse_fixture, raw)
    except InvalidFixture:
        raise ApiError(422, "invalid_fixture") from None

    try:
        session_id, created = await run_in_threadpool(storage.create, fixture.capture_id, raw)
    except StorageConflict as error:
        raise ApiError(409, error.code) from None
    return JSONResponse(
        {"id": session_id, "source_sha256": hashlib.sha256(raw).hexdigest()},
        status_code=201 if created else 200,
    )


@app.get("/v1/sessions/{session_id}")
def get_session(session_id: UUID, _: Authorized, storage: SessionStorage):
    fixture, digest = _load_fixture(storage, session_id)
    return session_summary(str(session_id), digest, fixture)


@app.get("/v1/sessions/{session_id}/frames")
def get_frames(
    session_id: UUID,
    _: Authorized,
    storage: SessionStorage,
    side: Side,
    start: Annotated[int, Query(alias="from", ge=0, le=2_147_483_647)] = 0,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = 100,
):
    fixture, _digest = _load_fixture(storage, session_id)
    return {
        "id": str(session_id),
        "side": side,
        "from": start,
        "limit": limit,
        "frames": frame_page(fixture, side, start, limit),
    }


@app.get("/v1/sessions/{session_id}/export")
def export_session(session_id: UUID, _: Authorized, storage: SessionStorage):
    fixture, digest = _load_fixture(storage, session_id)
    summary = session_summary(str(session_id), digest, fixture)
    payload = json.dumps({"export_version": 1, **summary}, allow_nan=False).encode("utf-8")
    return StreamingResponse(
        iter((payload,)),
        media_type="application/json",
        headers={"Content-Disposition": 'attachment; filename="insole-summary.json"'},
    )


@app.delete("/v1/sessions/{session_id}")
def delete_session(session_id: UUID, _: Authorized, storage: SessionStorage):
    return _delete_result(storage.delete(str(session_id)))


def _delete_result(result: int) -> Response:
    if result == 404:
        raise ApiError(404, "not_found")
    if result == 202:
        return JSONResponse({"status": "purge_pending"}, status_code=202)
    return Response(status_code=204)


@app.post("/v1/imports/wearables")
async def import_wearable(
    request: Request,
    _: Authorized,
    storage: SessionStorage,
    source_format: Annotated[WearableFormat, Query(alias="format")],
):
    raw = await _bounded_body(request)
    try:
        normalized = await run_in_threadpool(parse_wearable, raw, source_format)
    except NonSyntheticWearable:
        raise ApiError(422, "synthetic_wearable_required") from None
    except InvalidWearable:
        raise ApiError(422, "invalid_wearable") from None

    try:
        import_id, created = await run_in_threadpool(
            storage.create_wearable, source_format, raw, normalized
        )
    except StorageConflict as error:
        raise ApiError(409, error.code) from None
    result = await run_in_threadpool(storage.get_wearable, import_id)
    if result is None:
        # A deletion can commit between saving the import and reading its response.
        raise ApiError(409, "capture_deleted")
    return JSONResponse(result, status_code=201 if created else 200)


def _load_wearable(storage: Storage, import_id: str) -> dict:
    saved = storage.get_wearable(import_id)
    if saved is None:
        raise ApiError(404, "not_found")
    return saved


@app.get("/v1/wearable-imports/{import_id}")
def get_wearable(import_id: UUID, _: Authorized, storage: SessionStorage):
    return _load_wearable(storage, str(import_id))


@app.get("/v1/wearables/timeline")
def get_timeline(
    _: Authorized,
    storage: SessionStorage,
    day: date,
    timezone: Annotated[str, Query(min_length=1, max_length=100)],
    preferred: WearableFormat | None = None,
    annotation_id: UUID | None = None,
):
    try:
        annotation = None
        if annotation_id is not None:
            annotation = WorkspaceRecords(storage).get("training", annotation_id)
            if annotation is None or annotation["payload"]["day"] != day.isoformat():
                raise ApiError(404, "not_found")
            preferred = preferred or annotation["payload"].get("preferred_source")
        result = daily_timeline(storage.list_wearables(), day, timezone, preferred)
        if annotation is not None:
            result["annotation"] = _attach_training_source(storage, annotation)
        return result
    except ValueError:
        raise ApiError(422, "invalid_timeline") from None


@app.delete("/v1/wearable-imports/{import_id}")
def delete_wearable(import_id: UUID, _: Authorized, storage: SessionStorage):
    return _delete_result(storage.delete_wearable(str(import_id)))


@app.get("/v1/nutrition/catalog")
def get_nutrition_catalog(_: Authorized):
    return synthetic_foods()


@app.post("/v1/nutrition/diary")
async def post_nutrition_diary(request: Request, _: Authorized):
    payload = await _synthetic_json(request)
    try:
        return await run_in_threadpool(calculate_diary, payload)
    except NutritionInputError:
        raise ApiError(422, "invalid_nutrition") from None


@app.post("/v1/nutrition/drafts")
async def post_nutrition_draft(request: Request, _: Authorized):
    payload = await _synthetic_json(request)
    try:
        return await run_in_threadpool(capture_draft, payload)
    except NutritionInputError:
        raise ApiError(422, "invalid_nutrition_draft") from None


@app.post("/v1/nutrition/confirm")
async def post_nutrition_confirmation(request: Request, _: Authorized):
    payload = await _synthetic_json(request)
    try:
        return await run_in_threadpool(confirm_capture, payload)
    except NutritionInputError:
        raise ApiError(422, "invalid_nutrition_confirmation") from None


@app.post("/v1/labs/preview")
async def post_lab_preview(request: Request, _: Authorized):
    payload = await _synthetic_json(request)
    try:
        return await run_in_threadpool(normalize_report, payload)
    except (ValueError, TypeError, OverflowError):
        raise ApiError(422, "invalid_lab_report") from None


@app.post("/v1/labs/trends")
async def post_lab_trends(request: Request, _: Authorized):
    payload = await _synthetic_json(request)
    try:
        return await run_in_threadpool(
            verified_trends, payload.get("reports"), payload.get("confirmed")
        )
    except (ValueError, TypeError, OverflowError):
        raise ApiError(422, "invalid_lab_review") from None


def _record_store(storage: Storage, family: str) -> WorkspaceRecords:
    if family not in RECORD_FAMILIES:
        raise ApiError(404, "not_found")
    return WorkspaceRecords(storage)


async def _save_record(
    storage: Storage, family: str, record_id: UUID, revision: int, payload: dict
) -> dict:
    try:
        return await run_in_threadpool(
            _record_store(storage, family).save, family, record_id, revision, payload
        )
    except StorageConflict as error:
        raise ApiError(409, error.code) from None
    except (ValueError, RecursionError):
        raise ApiError(422, "invalid_record") from None


@app.get("/v1/records/{family}")
def list_records(
    family: str,
    _: Authorized,
    storage: SessionStorage,
    after: UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    details: bool = False,
):
    if details and limit > 20:
        raise ApiError(422, "invalid_record_page")
    return _record_store(storage, family).list(family, after, limit, details=details)


@app.get("/v1/records/{family}/{record_id}")
def get_record(family: str, record_id: UUID, _: Authorized, storage: SessionStorage):
    record = _record_store(storage, family).get(family, record_id)
    if record is None:
        raise ApiError(404, "not_found")
    return _attach_training_source(storage, record) if family == "training" else record


@app.delete("/v1/records/{family}/{record_id}")
def delete_record(family: str, record_id: UUID, _: Authorized, storage: SessionStorage):
    return _delete_result(_record_store(storage, family).delete(family, record_id))


@app.put("/v1/records/fixture-note/{record_id}")
async def put_fixture_note(
    record_id: UUID, request: Request, _: Authorized, storage: SessionStorage
):
    payload = await _synthetic_json(request)
    state = payload.get("state")
    if not isinstance(state, str) or state not in {"new", "reviewed"}:
        raise ApiError(422, "invalid_record")
    return await _save_record(
        storage,
        "fixture-note",
        record_id,
        payload.get("revision"),
        {"synthetic": True, "state": state},
    )


@app.put("/v1/records/diary/{record_id}")
async def put_diary_record(
    record_id: UUID, request: Request, _: Authorized, storage: SessionStorage
):
    payload = await _synthetic_json(request)
    try:
        snapshot = await run_in_threadpool(diary_snapshot, payload)
    except NutritionInputError:
        raise ApiError(422, "invalid_nutrition") from None
    return await _save_record(storage, "diary", record_id, payload.get("revision"), snapshot)


@app.put("/v1/records/capture/{record_id}")
async def put_capture_record(
    record_id: UUID, request: Request, _: Authorized, storage: SessionStorage
):
    payload = await _synthetic_json(request)
    try:
        snapshot = await run_in_threadpool(capture_snapshot, payload)
    except NutritionInputError:
        raise ApiError(422, "invalid_nutrition_capture") from None
    return await _save_record(storage, "capture", record_id, payload.get("revision"), snapshot)


@app.get("/v1/labs/example/{source_format}")
def get_lab_example(source_format: str, _: Authorized):
    try:
        raw = lab_example(source_format)
    except ValueError:
        raise ApiError(404, "not_found") from None
    media_type = "application/pdf" if source_format == "pdf" else "application/json"
    return Response(raw, media_type=media_type)


@app.put("/v1/records/lab/{record_id}")
async def put_lab_document(
    record_id: UUID, request: Request, _: Authorized, storage: SessionStorage
):
    payload = await _synthetic_json(request)
    try:
        snapshot = await run_in_threadpool(lab_snapshot, payload)
    except (ValueError, TypeError, OverflowError):
        raise ApiError(422, "invalid_lab_document") from None
    return await _save_record(storage, "lab", record_id, payload.get("revision"), snapshot)


def _reviewed_lab_series(storage: Storage, record_ids: list[UUID]) -> dict:
    repository = WorkspaceRecords(storage)
    keys = [("lab", record_id) for record_id in record_ids]
    try:
        selected, inventory = repository.snapshot(keys, audit_family="lab")
    except StorageConflict as error:
        raise ApiError(409, error.code) from None
    if len(selected) != len(keys):
        raise ApiError(404, "not_found")
    reports = [selected[key]["payload"] for key in keys]
    try:
        successors = audit_lab_lineage(inventory)
    except InvalidFhirExport:
        raise ApiError(409, "invalid_lab_lineage") from None
    report_ids = {row["document"]["report_id"] for row in reports}
    if any(report in successors and successors[report] not in report_ids for report in report_ids):
        raise ApiError(409, "report_superseded")
    try:
        return reviewed_lab_document_trends(
            [record["document"] for record in reports],
            [review for record in reports for review in record["confirmed"]],
        )
    except ValueError:
        raise ApiError(422, "invalid_lab_review") from None


@app.post("/v1/labs/document-trends")
async def post_lab_document_trends(request: Request, _: Authorized, storage: SessionStorage):
    payload = await _synthetic_json(request)
    ids = payload.get("record_ids")
    if not isinstance(ids, list) or not 1 <= len(ids) <= 20:
        raise ApiError(422, "invalid_record_selection")
    try:
        selected = [UUID(value) for value in ids]
    except (ValueError, TypeError, AttributeError):
        raise ApiError(422, "invalid_record_selection") from None
    if len(set(selected)) != len(selected):
        raise ApiError(422, "invalid_record_selection")
    return await run_in_threadpool(_reviewed_lab_series, storage, selected)


def _attach_training_source(storage: Storage, record: dict) -> dict:
    payload = record["payload"]
    link = payload.get("workout")
    if link is None:
        return record
    source = storage.get_wearable(link["import_id"])
    if source is None or source["source_sha256"] != link["source_sha256"]:
        fields = {"source_unavailable": True}
    else:
        fields = {"original": source["records"][link["index"]]}
    return record | {"payload": payload | {"workout": link | fields}}


def _checked_annotation(storage: Storage, payload: dict) -> dict:
    link = payload.get("workout")
    source = None
    if link is not None:
        source_id = UUID(link["import_id"])
        source = storage.get_wearable(str(source_id))
    return training_snapshot(payload, source)


@app.put("/v1/records/training/{record_id}")
async def put_training_record(
    record_id: UUID, request: Request, _: Authorized, storage: SessionStorage
):
    payload = await _synthetic_json(request)
    try:
        snapshot = await run_in_threadpool(_checked_annotation, storage, payload)
    except (ValueError, TypeError, AttributeError, KeyError):
        raise ApiError(422, "invalid_training") from None
    saved = await _save_record(storage, "training", record_id, payload.get("revision"), snapshot)
    return await run_in_threadpool(_attach_training_source, storage, saved)


def _rehab_snapshot(payload: dict) -> dict:
    if set(payload) != {"synthetic", "revision", "diary", "plan_review"}:
        raise RehabInputError("Invalid synthetic rehabilitation record")
    return {
        "synthetic": True,
        "diary": rehab_diary(payload["diary"]),
        "plan_review": review_rehab_plan(payload["plan_review"]),
    }


@app.put("/v1/records/rehab/{record_id}")
async def put_rehab_record(
    record_id: UUID, request: Request, _: Authorized, storage: SessionStorage
):
    payload = await _synthetic_json(request)
    try:
        snapshot = await run_in_threadpool(_rehab_snapshot, payload)
    except RehabInputError:
        raise ApiError(422, "invalid_rehab") from None
    return await _save_record(storage, "rehab", record_id, payload.get("revision"), snapshot)


@app.get("/v1/workspace/dashboard")
def get_workspace_dashboard(
    _: Authorized,
    storage: SessionStorage,
    day: date,
    timezone: Annotated[str, Query(min_length=1, max_length=100)],
    days: Annotated[int, Query(ge=1, le=7)] = 1,
):
    repository = WorkspaceRecords(storage)
    try:
        if days not in {1, 7}:
            raise ValueError("Unsupported dashboard period")
        wearables = storage.list_wearables()
        insoles, partial_insoles = storage.list_insole_starts()
        pages = {
            family: repository.list(family, details=True)
            for family in ("diary", "training", "capture", "rehab")
        }
        result = dashboard(day, days, timezone, wearables, insoles, pages)
        if partial_insoles:
            result["incomplete_sources"].append("insole")
        return result
    except (ValueError, OverflowError, ZoneInfoNotFoundError):
        raise ApiError(422, "invalid_dashboard") from None


@app.get("/v1/imaging/example")
def synthetic_dicom_example(_: Authorized):
    return Response(
        build_synthetic_dicom(
            rows=16,
            columns=16,
            pixels=bytes(range(256)),
            pixel_spacing=("1", "1"),
            burned_in_annotation="NO",
        ),
        media_type="application/dicom",
    )


@app.put("/v1/records/imaging/{record_id}")
async def put_imaging_record(
    record_id: UUID, request: Request, _: Authorized, storage: SessionStorage
):
    payload = await _synthetic_json(request)
    try:
        snapshot = await run_in_threadpool(imaging_snapshot, payload)
    except (ValueError, TypeError):
        raise ApiError(422, "invalid_synthetic_dicom") from None
    return await _save_record(storage, "imaging", record_id, payload.get("revision"), snapshot)


@app.get("/v1/imaging/{record_id}/preview")
def get_imaging_preview(record_id: UUID, _: Authorized, storage: SessionStorage):
    saved = get_record("imaging", record_id, None, storage)
    return Response(
        dicom_preview(decode_clinical_source(saved["payload"]["data_base64"])),
        media_type="image/png",
    )


@app.get("/v1/imaging/{record_id}/export")
def get_imaging_export(record_id: UUID, _: Authorized, storage: SessionStorage):
    saved = get_record("imaging", record_id, None, storage)
    payload = {key: value for key, value in saved["payload"].items() if key != "data_base64"}
    return JSONResponse(
        saved | {"payload": payload},
        headers={"Content-Disposition": 'attachment; filename="synthetic-imaging-review.json"'},
    )


def _clinical_export(storage: Storage, payload: dict) -> bytes:
    if set(payload) != {"synthetic", "selections"}:
        raise InvalidFhirExport("Invalid synthetic handoff fields")
    return export_clinician_handoff(
        resolve_selections(WorkspaceRecords(storage), payload["selections"])
    )


@app.post("/v1/clinical/fhir")
async def post_fhir_export(request: Request, _: Authorized, storage: SessionStorage):
    payload = await _synthetic_json(request)
    try:
        raw = await run_in_threadpool(_clinical_export, storage, payload)
    except StorageConflict as error:
        raise ApiError(409, error.code) from None
    except InvalidFhirExport:
        raise ApiError(422, "invalid_clinical_selection") from None
    return Response(
        raw,
        media_type=f"application/fhir+json; fhirVersion={FHIR_VERSION}",
        headers={"Content-Disposition": 'attachment; filename="synthetic-fhir-handoff.json"'},
    )


@app.get("/v1/clinical/export-options")
def get_clinical_export_options(_: Authorized, storage: SessionStorage):
    return export_options(WorkspaceRecords(storage))


@app.post("/v1/nutrition/meal-plan")
async def post_meal_plan(request: Request, _: Authorized):
    payload = await _synthetic_json(request)
    try:
        return await run_in_threadpool(calculate_meal_plan, payload)
    except NutritionInputError:
        raise ApiError(422, "invalid_meal_plan") from None


@app.put("/v1/records/supplement/{record_id}")
async def put_supplement(record_id: UUID, request: Request, _: Authorized, storage: SessionStorage):
    payload = await _synthetic_json(request)
    inputs = {key: value for key, value in payload.items() if key != "revision"}
    try:
        result = await run_in_threadpool(supplement_review, inputs)
    except NutritionInputError:
        raise ApiError(422, "invalid_supplement") from None
    return await _save_record(
        storage,
        "supplement",
        record_id,
        payload.get("revision"),
        {"synthetic": True, "input": inputs, "result": result},
    )
