"""Run the approved synthetic scenario in disposable Compose projects."""

import argparse
import base64
import hashlib
import json
import socket
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

from create_local_settings import create_settings

ROOT = Path(__file__).resolve().parents[1]
IMPORT = "/v1/imports/insole-sessions"
WEARABLE_IMPORT = "/v1/imports/wearables"


def expect(condition: bool, description: str) -> None:
    if not condition:
        raise AssertionError(description)
    print(f"PASS {description}", flush=True)


def compose(settings: Path, project: str, *args: str, check: bool = True):
    return subprocess.run(
        ["docker", "compose", "--env-file", str(settings), "-p", project, *args],
        cwd=ROOT,
        check=check,
    )


def compose_output(settings: Path, project: str, *args: str):
    return subprocess.check_output(
        ["docker", "compose", "--env-file", str(settings), "-p", project, *args],
        cwd=ROOT,
        text=True,
    ).strip()


def verify_networks(settings: Path, project: str):
    for service in ("db", "api", "web"):
        container = compose_output(settings, project, "ps", "-q", service)
        configuration = json.loads(subprocess.check_output(["docker", "inspect", container]))[0]
        expect(
            configuration["HostConfig"]["Dns"] == ["127.0.0.1"],
            f"{service} has no configured external DNS resolver",
        )
        networking = configuration["NetworkSettings"]
        networks = list(networking["Networks"])
        expect(bool(networks), f"{service} has declared runtime networks")
        for network in networks:
            internal = subprocess.check_output(
                ["docker", "network", "inspect", "--format", "{{.Internal}}", network],
                text=True,
            ).strip()
            if service == "web" and network.endswith("_ingress"):
                expect(internal == "false", "web ingress bridge provides loopback forwarding")
            else:
                expect(internal == "true", f"{service} network is internal")
        bindings = [binding for items in networking["Ports"].values() if items for binding in items]
        if service == "web":
            expect(
                len(bindings) == 1 and bindings[0]["HostIp"] == "127.0.0.1",
                "web has exactly one loopback publication",
            )
            compose(
                settings,
                project,
                "exec",
                "-T",
                "web",
                "sh",
                "-c",
                'test -z "$(ip -4 route show default)" && test -z "$(ip -6 route show default)" '
                "&& nft list chain inet insole_ingress output | grep -q 'oifname.*drop' "
                "&& grep -Eq '^Uid:[[:space:]]+1000[[:space:]]+1000' /proc/1/status "
                "&& grep -Eq '^CapEff:[[:space:]]+0+$' /proc/1/status",
            )
            expect(True, "web process has no default route or effective capabilities")
        else:
            expect(not bindings, f"{service} has no published port")


def verify_interrupted_import(settings: Path, project: str):
    spec = ROOT / "tests" / "integration" / "interrupted_import.py"
    golden = (ROOT / "tests" / "fixtures" / "golden-insole.json").read_bytes()
    subprocess.run(
        [
            "docker",
            "compose",
            "--env-file",
            str(settings),
            "-p",
            project,
            "exec",
            "-T",
            "api",
            "python",
            "-",
            base64.b64encode(golden).decode(),
        ],
        cwd=ROOT,
        input=spec.read_bytes(),
        check=True,
    )
    expect(True, "interrupted import rolls back manifest, cleans orphan and retries once")


def request(base, path, token=None, body=None, *, method=None, origin=None, raw_response=False):
    headers = {}
    if token:
        headers["Authorization"] = "Bearer " + token
    if body is not None:
        headers["Content-Type"] = "application/json"
    if origin:
        headers["Origin"] = origin
    try:
        response = urlopen(
            Request(base + path, data=body, headers=headers, method=method),
            timeout=25,
        )
    except HTTPError as error:
        response = error
    with response:
        raw = response.read()
        payload = (
            raw
            if raw_response
            else (
                json.loads(raw)
                if raw
                and response.headers.get_content_type()
                in {"application/json", "application/fhir+json"}
                else None
            )
        )
        return response.status, payload, response.headers


def oversize_status(port: int, token: str) -> int:
    """Check that the server rejects an oversized declaration before any body is sent."""
    connection = HTTPConnection("127.0.0.1", port, timeout=25)
    try:
        connection.putrequest("POST", IMPORT)
        connection.putheader("Authorization", "Bearer " + token)
        connection.putheader("Content-Type", "application/json")
        connection.putheader("Content-Length", str(8 * 1024 * 1024 + 1))
        connection.endheaders()
        with connection.getresponse() as response:
            return response.status
    finally:
        connection.close()


def verify_wearable_imports(base: str, token: str):
    fixtures = ROOT / "tests" / "fixtures"
    entries = {}
    apple_path = f"{WEARABLE_IMPORT}?format=apple-health"
    apple_export = (fixtures / "wearable-apple.xml").read_bytes()
    expect(
        request(base, apple_path, body=apple_export)[0] == 401
        and request(base, apple_path, token, apple_export, origin="https://example.invalid")[0]
        == 403,
        "wearable upload requires owner authorization and an allowed origin",
    )
    for name, source in (
        ("wearable-apple.xml", "apple-health"),
        ("wearable-apple.zip", "apple-health"),
        ("wearable-garmin.fit", "fit"),
        ("wearable-workout.tcx", "tcx"),
        ("wearable-route.gpx", "gpx"),
        ("wearable-samples.csv", "csv"),
    ):
        raw = (fixtures / name).read_bytes()
        path = f"{WEARABLE_IMPORT}?format={source}"
        status, result, _ = request(base, path, token, raw)
        expect(
            status == 201
            and result["synthetic"] is True
            and result["source_format"] == source
            and result["source_sha256"] == hashlib.sha256(raw).hexdigest()
            and bool(result["records"]),
            f"{name} imports with exact original provenance and normalized records",
        )
        route = f"/v1/wearable-imports/{result['id']}"
        status, replay, _ = request(base, path, token, raw)
        expect(status == 200 and replay == result, f"{name} replay returns the saved import")
        expect(
            request(base, route)[0] == 401
            and request(base, f"/v1/sessions/{result['id']}", token)[0] == 404,
            f"{name} is authenticated and isolated from the insole namespace",
        )
        entries[name] = (path, route, raw, result)
        if source == "gpx":
            expect(
                any(record["metric"] == "latitude" for record in result["records"])
                and any("start_at" not in record for record in result["records"])
                and not any(record["metric"] == "heart_rate" for record in result["records"]),
                "GPX coordinates are retained while unavailable observations stay absent",
            )
            continue
        heart = next(record for record in result["records"] if record["metric"] == "heart_rate")
        expected = {
            "apple-health": (72, "2026-01-03T21:00:00Z", "+11:00"),
            "fit": (74, "2026-01-03T21:10:00Z", None),
            "tcx": (104, "2026-01-03T21:15:00Z", "+11:00"),
            "csv": (75, "2026-01-03T21:30:00Z", "+11:00"),
        }[source]
        expect(
            heart["unit"] == "bpm"
            and (heart["value"], heart["start_at"], heart.get("original_start_offset")) == expected,
            f"{name} retains heart-rate units and the recorded timestamp provenance",
        )

    path, _, raw, _ = entries["wearable-apple.xml"]
    unmarked = raw.replace(b' synthetic="true"', b"", 1)
    expect(unmarked != raw, "Apple fixture carries the synthetic marker")
    status, result, _ = request(base, path, token, unmarked)
    expect(
        status == 422 and result["error"]["code"] == "synthetic_wearable_required",
        "unmarked Apple Health exports are refused",
    )
    path, _, raw, _ = entries["wearable-garmin.fit"]
    expect(
        request(base, path, token, raw[:-1] + bytes([raw[-1] ^ 1]))[0] == 422,
        "FIT files with damaged CRC are refused",
    )
    return entries


def free_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def verify_workspace_exchange(base, token):
    def put(route, fields):
        return request(base, route, token, json.dumps(fields).encode(), method="PUT")

    def example(path):
        status, raw, _ = request(base, path, token, raw_response=True)
        expect(status == 200, f"{path} returns authenticated fixture bytes")
        return base64.b64encode(raw).decode()

    lab_route = f"/v1/records/lab/{uuid4()}"
    lab = {"synthetic": True, "revision": 0, "format": "pdf", "confirmed": []}
    lab["data_base64"] = example("/v1/labs/example/pdf")
    status, report, _ = put(lab_route, lab)
    expect(status == 200, "synthetic PDF persists with source anchors")
    row = report["payload"]["document"]["observations"][0]
    expect(row["source_anchor"]["page"] == 1, "PDF source records page and region")
    status, report, _ = put(lab_route, lab | {"revision": 1, "confirmed": [row["review_id"]]})
    expect(status == 200 and report["revision"] == 2, "source-linked observation review persists")

    study_id = str(uuid4())
    study_route = f"/v1/records/imaging/{study_id}"
    study = {"synthetic": True, "revision": 0, "data_base64": example("/v1/imaging/example")}
    status, initial, _ = put(study_route, study)
    expect(status == 200, "marked DICOM fixture creates an encrypted imaging record")
    preview_route = f"/v1/imaging/{study_id}/preview"
    status, preview, headers = request(base, preview_route, token, raw_response=True)
    expect(
        status == 200
        and preview.startswith(b"\x89PNG")
        and headers.get_content_type() == "image/png"
        and request(base, preview_route)[0] == 401,
        "synthetic DICOM preview is a static authenticated PNG",
    )
    review = {
        "source_sha256": initial["payload"]["imported"]["source"]["sha256"],
        "burned_in_review": "not_seen",
        "calibration_review": "accepted",
    }
    status, reviewed, _ = put(study_route, study | {"revision": 1, "review": review})
    expect(
        status == 200 and reviewed["revision"] == 2, "imaging review persists with source digest"
    )
    status, metadata, _ = request(base, f"/v1/imaging/{study_id}/export", token)
    expect(
        status == 200 and "data_base64" not in metadata["payload"],
        "imaging metadata export omits pixels",
    )

    selection = [
        {"family": "lab", "id": report["id"], "revision": 2, "reviews": [row["review_id"]]},
        {"family": "imaging", "id": study_id, "revision": 2},
    ]
    payload = json.dumps({"synthetic": True, "selections": selection}).encode()
    path = "/v1/clinical/fhir"
    status, bundle, _ = request(base, path, token, payload)
    expect(
        request(base, path, None, payload)[0] == 401
        and status == 200
        and sum(entry["resource"]["resourceType"] == "Observation" for entry in bundle["entry"])
        == 1
        and sum(entry["resource"]["resourceType"] == "ImagingStudy" for entry in bundle["entry"])
        == 1
        and study["data_base64"] not in json.dumps(bundle)
        and lab["data_base64"] not in json.dumps(bundle),
        "FHIR handoff contains only selected reviewed records and omits originals",
    )
    return lab_route, study_route, reviewed, payload


def verify(home: Path, browser: bool, *, build: bool = True):
    project = f"ph-check-{uuid4().hex[:10]}"
    source_port, restore_port = free_port(), free_port()
    settings = create_settings(home, source_port, False)
    restore_settings = create_settings(home, restore_port, True)
    base = f"http://127.0.0.1:{source_port}"
    restore_base = f"http://127.0.0.1:{restore_port}"
    token = (home / "secrets" / "owner-token").read_text().strip()
    golden = (ROOT / "tests" / "fixtures" / "golden-insole.json").read_bytes()
    retained = (ROOT / "tests" / "fixtures" / "retained-insole.json").read_bytes()
    try:
        if build:
            compose(settings, project, "build", "api", "web")
        compose(settings, project, "up", "-d", "--wait", "db")
        compose(
            settings,
            project,
            "run",
            "--rm",
            "maintenance",
            "python",
            "-m",
            "api.recovery",
            "init-ledger",
        )
        compose(settings, project, "up", "-d", "--wait", "api", "web")
        verify_networks(settings, project)
        verify_interrupted_import(settings, project)
        expect(request(base, "/v1/auth/check")[0] == 401, "missing bearer is rejected")
        expect(request(base, "/v1/auth/check", token)[0] == 204, "valid bearer reaches API")
        expect(
            request(base, IMPORT, token, golden, origin="https://example.invalid")[0] == 403,
            "cross-origin upload is rejected",
        )
        expect(
            request(base, IMPORT, token, b'{"invalid":"verification-canary"}')[0] == 422,
            "malformed upload is rejected",
        )
        oversize = oversize_status(source_port, token)
        expect(oversize == 413, f"oversize upload returns 413 (observed {oversize})")
        with ThreadPoolExecutor(2) as workers:
            results = list(workers.map(lambda _: request(base, IMPORT, token, golden), range(2)))
        expect(
            sorted(result[0] for result in results) == [200, 201], "concurrent replay is idempotent"
        )
        code, session, _ = results[0]
        expect(code in {200, 201} and session == results[1][1], "duplicate returns same session")
        route = f"/v1/sessions/{session['id']}"
        expect(
            request(base, route)[0] == 401 and request(base, route + "/export")[0] == 401,
            "session reads and exports require bearer",
        )
        expect(request(base, IMPORT, token, golden + b" ")[0] == 409, "changed bytes conflict")
        _, frames, _ = request(base, f"{route}/frames?side=left&from=0&limit=5", token)
        expect(frames["frames"][1]["contact_count"] == 2, "threshold honors inclusive comparison")
        expect(
            frames["frames"][2]["status"] == "missing" and "values" not in frames["frames"][2],
            "missing sample has no fabricated values",
        )
        status, summary, headers = request(base, f"{route}/export", token)
        expect(
            status == 200
            and summary["source_sha256"] == hashlib.sha256(golden).hexdigest()
            and headers["Cache-Control"] == "no-store",
            "export is scoped with matching digest",
        )
        status, control, _ = request(base, IMPORT, token, retained)
        expect(status == 201, "retained recovery control is imported")
        late_fixture = json.loads(retained)
        late_fixture["capture_id"] = str(uuid4())
        status, late, _ = request(base, IMPORT, token, json.dumps(late_fixture).encode())
        expect(status == 201, "cutover recovery control is imported")
        wearables = verify_wearable_imports(base, token)
        timeline = "/v1/wearables/timeline?day=2026-01-04&timezone=Australia%2FSydney"
        status, day, _ = request(base, timeline, token)
        expect(
            request(base, timeline)[0] == 401
            and status == 200
            and {"fit", "tcx", "csv"} <= {event["format"] for event in day["events"]}
            and day["untimed_records_excluded"] > 0
            and bool(day["gaps_between_recorded_intervals"]),
            "owner timeline reports stored observations, untimed records and interval gaps",
        )
        dst = "/v1/wearables/timeline?day=2026-03-08&timezone=America%2FNew_York"
        status, day, _ = request(base, dst, token)
        expect(status == 200 and day["day_seconds"] == 23 * 3600, "DST uses elapsed day length")
        catalog_path = "/v1/nutrition/catalog"
        status, catalog, _ = request(base, catalog_path, token)
        expect(
            request(base, catalog_path)[0] == 401
            and status == 200
            and any(food["id"] == "fixture-oats" for food in catalog),
            "the synthetic food catalog requires owner authorization",
        )
        diary_path = "/v1/nutrition/diary"
        portion = {"food_id": "fixture-oats", "amount": "40", "unit": "g"}
        body = json.dumps({"synthetic": True, "entries": [portion]}).encode()
        status, diary, _ = request(base, diary_path, token, body)
        expect(
            status == 200
            and diary["totals"]["energy_kcal"]["amount"] == "150"
            and diary["totals"]["calcium_mg"]["state"] == "missing"
            and request(base, diary_path, token, b'{"entries":[]}')[0] == 422,
            "diary totals preserve exact portions and missing nutrients",
        )
        draft_path = "/v1/nutrition/drafts"
        confirm_path = "/v1/nutrition/confirm"
        body = json.dumps({"synthetic": True, "method": "hydration", "fluid_type": "tea"}).encode()
        status, draft, _ = request(base, draft_path, token, body)
        expect(
            request(base, draft_path, token, body, origin="https://example.invalid")[0] == 403
            and status == 200
            and draft["review_required"] is True,
            "hydration drafts require local review",
        )
        confirmation = {"synthetic": True, "draft": draft, "amount": "0.25", "unit": "l"}
        unconfirmed = json.dumps({**confirmation, "confirm": False}).encode()
        confirmed = json.dumps({**confirmation, "confirm": True}).encode()
        status, drink, _ = request(base, confirm_path, token, confirmed)
        expect(
            request(base, confirm_path, token, unconfirmed)[0] == 422
            and status == 200
            and drink["entry"]["volume_ml"] == "250",
            "only explicit hydration confirmation returns a normalized volume",
        )
        lab_path = "/v1/labs/preview"
        trends_path = "/v1/labs/trends"
        report = {
            "synthetic": True,
            "report_id": "fixture-lab",
            "collected_at": "2026-01-04T08:00:00+11:00",
            "observations": [{"code": "fixture-marker", "value": "1500", "unit": "mg/L"}],
        }
        raw_report = json.dumps(report).encode()
        status, preview, _ = request(base, lab_path, token, raw_report)
        expect(
            request(base, lab_path, None, raw_report)[0] == 401
            and status == 200
            and preview["observations"][0]["original_unit"] == "mg/L",
            "owner lab preview retains original values and units",
        )
        review = {"synthetic": True, "reports": [report], "confirmed": []}
        status, trends, _ = request(base, trends_path, token, json.dumps(review).encode())
        expect(status == 200 and not trends["series"], "unreviewed lab results stay out of trends")
        review["confirmed"] = [preview["observations"][0]["review_id"]]
        status, trends, _ = request(base, trends_path, token, json.dumps(review).encode())
        expect(
            status == 200 and trends["series"][0]["unit"] == "g/L",
            "verified observations enter a compatible unit series",
        )
        note_a = f"/v1/records/fixture-note/{uuid4()}"
        note_b = f"/v1/records/fixture-note/{uuid4()}"
        initial_note = b'{"synthetic":true,"revision":0,"state":"new"}'
        reviewed_note = b'{"synthetic":true,"revision":1,"state":"reviewed"}'
        for note in (note_a, note_b):
            status, saved, _ = request(base, note, token, initial_note, method="PUT")
            expect(
                status == 200 and saved["revision"] == 1 and request(base, note)[0] == 401,
                "synthetic records require bearer access and start at revision one",
            )
        status, revised, _ = request(base, note_b, token, reviewed_note, method="PUT")
        expect(
            status == 200
            and revised["revision"] == 2
            and request(base, note_b, token, reviewed_note, method="PUT")[1] == revised
            and request(base, note_b, token, initial_note, method="PUT")[0] == 409,
            "record replay is idempotent and stale updates conflict",
        )
        if browser:
            subprocess.run(
                ["node", "browser-smoke.mjs", base, str(home)],
                cwd=ROOT / "src" / "web",
                check=True,
            )
        deleted_lab, kept_imaging, saved_imaging, clinical_exchange = verify_workspace_exchange(
            base, token
        )
        compose(
            settings,
            project,
            "exec",
            "-T",
            "api",
            "python",
            "-c",
            "import socket, sys; "
            "s=socket.socket(); s.settimeout(2); "
            "sys.exit(1 if s.connect_ex(('192.0.2.1', 443)) == 0 else 0)",
        )
        expect(True, "runtime cannot connect to test-network address")
        stale = (home / "ledger" / "deletions.fernet").read_bytes()
        compose(
            settings,
            project,
            "run",
            "--rm",
            "maintenance",
            "python",
            "-m",
            "api.recovery",
            "backup",
            "/backups/before-deletion.enc",
        )
        with ThreadPoolExecutor(2) as workers:
            deletion = workers.submit(request, base, route, token, method="DELETE")
            duplicate = workers.submit(request, base, IMPORT, token, golden)
            expect(deletion.result()[0] == 204, "deletion completes during a concurrent replay")
            expect(
                duplicate.result()[0] in {200, 409},
                "concurrent replay observes a serialized outcome",
            )
        expect(request(base, route, token)[0] == 404, "deleted session is hidden")
        expect(
            request(base, deleted_lab, token, method="DELETE")[0] == 204
            and request(base, "/v1/clinical/fhir", token, clinical_exchange)[0] == 409,
            "deleted workspace lab records are excluded from credentialed exchange",
        )
        expect(
            request(base, note_a, token, method="DELETE")[0] == 204
            and request(base, note_a, token)[0] == 404
            and request(base, note_a, token, initial_note, method="PUT")[0] == 409,
            "record deletion hides the record and prevents replay",
        )
        deleted_upload, deleted_wearable, deleted_bytes, _ = wearables["wearable-apple.xml"]
        expect(
            request(base, deleted_wearable, token, method="DELETE")[0] == 204
            and request(base, deleted_wearable, token)[0] == 404
            and request(base, deleted_upload, token, deleted_bytes)[0] == 409,
            "wearable deletion hides the import and blocks duplicate uploads",
        )
        expect(
            request(base, IMPORT, token, golden)[1]["error"]["code"] == "capture_deleted",
            "deleted capture cannot be re-uploaded",
        )
        log = subprocess.run(
            ["docker", "compose", "--env-file", str(settings), "-p", project, "logs", "api", "web"],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        expect(
            "verification-canary" not in log and token not in log,
            "API and web logs exclude payloads and token",
        )
        other = project + "-restore"
        compose(restore_settings, other, "up", "-d", "--wait", "db")
        source_objects = home / "active" / "objects"
        originals = {path.name for path in source_objects.glob("*.fernet")}
        wrong_db = compose(
            restore_settings,
            other,
            "run",
            "--rm",
            "-v",
            f"{source_objects.as_posix()}:/foreign",
            "-e",
            "PHI_OBJECT_DIR=/foreign",
            "maintenance",
            "python",
            "-c",
            "from api.storage import Storage; Storage.from_env().initialize()",
            check=False,
        ).returncode
        expect(
            wrong_db != 0 and originals == {p.name for p in source_objects.glob("*.fernet")},
            "a wrong database cannot sweep source originals",
        )
        canonical = home / "ledger" / "deletions.fernet"
        current = canonical.read_bytes()
        try:
            canonical.unlink()
            status = compose(
                restore_settings,
                other,
                "run",
                "--rm",
                "maintenance",
                "python",
                "-m",
                "api.recovery",
                "restore",
                "/backups/before-deletion.enc",
                "--isolated",
                check=False,
            ).returncode
            expect(status != 0, "isolated restore refuses missing ledger state")
            canonical.write_bytes(stale)
            status = compose(
                restore_settings,
                other,
                "run",
                "--rm",
                "maintenance",
                "python",
                "-m",
                "api.recovery",
                "restore",
                "/backups/before-deletion.enc",
                "--isolated",
                check=False,
            ).returncode
            expect(status != 0, "isolated restore refuses stale ledger state")
        finally:
            canonical.write_bytes(current)
        compose(
            restore_settings,
            other,
            "run",
            "--rm",
            "maintenance",
            "python",
            "-m",
            "api.recovery",
            "restore",
            "/backups/before-deletion.enc",
            "--isolated",
        )
        late_route = f"/v1/sessions/{late['id']}"
        expect(
            request(base, late_route, token, method="DELETE")[0] == 204,
            "source can delete a capture after restore and before cutover",
        )
        compose(settings, project, "down")
        compose(restore_settings, other, "up", "-d", "--wait", "api", "web")
        expect(
            request(restore_base, late_route, token)[0] == 404,
            "target reconciles a late source deletion before serving",
        )
        expect(
            request(restore_base, route, token)[0] == 404,
            "old backup cannot revive deleted session",
        )
        expect(
            not (home / "restored" / "objects" / f"{session['id']}.fernet").exists(),
            "old deleted original is absent after restore",
        )
        status, after, _ = request(restore_base, f"/v1/sessions/{control['id']}", token)
        expect(
            status == 200 and after["source_sha256"] == hashlib.sha256(retained).hexdigest(),
            "retained original is restored with matching digest",
        )
        expect(
            request(restore_base, IMPORT, token, golden)[1]["error"]["code"] == "capture_deleted",
            "restored service continues to honor tombstone",
        )
        expect(
            request(restore_base, deleted_wearable, token)[0] == 404
            and request(restore_base, deleted_upload, token, deleted_bytes)[0] == 409,
            "restore keeps the deleted wearable absent",
        )
        expect(
            request(restore_base, note_a, token)[0] == 404
            and request(restore_base, note_b, token)[1] == revised,
            "mixed encrypted restore retains reviewed record revisions and honors tombstones",
        )
        expect(
            request(restore_base, deleted_lab, token)[0] == 404
            and request(restore_base, kept_imaging, token)[1] == saved_imaging
            and request(restore_base, "/v1/clinical/fhir", token, clinical_exchange)[0] == 409,
            "restored verified imaging remains intact and deleted lab records stay outside exchange",
        )
        for name in (
            "wearable-apple.zip",
            "wearable-garmin.fit",
            "wearable-workout.tcx",
            "wearable-route.gpx",
            "wearable-samples.csv",
        ):
            _, retained_route, _, expected = wearables[name]
            status, restored, _ = request(restore_base, retained_route, token)
            expect(
                status == 200 and restored == expected,
                f"restore preserves {name} provenance and normalized observations",
            )
    finally:
        for env, name in ((restore_settings, project + "-restore"), (settings, project)):
            compose(env, name, "down", "-v", "--remove-orphans", check=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", action="store_true")
    parser.add_argument("--no-build", action="store_true")
    options = parser.parse_args()
    with TemporaryDirectory(
        prefix="personal-health-check-", ignore_cleanup_errors=True
    ) as temporary:
        try:
            verify(Path(temporary), options.browser, build=not options.no_build)
        except (AssertionError, OSError, subprocess.CalledProcessError) as error:
            sys.exit(str(error))
