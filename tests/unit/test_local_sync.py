"""Synthetic end-to-end coverage for LAN upload and the loopback dashboard."""

import json
import shutil
import socket
import ssl
import threading
import time
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

import localdb_support
import psycopg
import pytest
import uvicorn
from test_food_library import built, setup, tool  # noqa: F401 - fixtures for a real library
from test_nutrition_plan import profile as nutrition_profile

from api import local_sync
from api.apple_daily_totals import APPLE_DAILY_EXPORT_ROUTE
from api.local_sync import (
    ROUTE,
    certificate_expires,
    create_app,
    create_profile,
    merge_profile_measurements,
    renew_certificates,
    replace_token,
)
from api.localdb import spool as spool_module
from api.localdb.config import PostgresSettings
from api.localdb.migrate import MIGRATIONS_DIR
from api.localdb.pool import LocalPool
from api.personal_profile import ProfileStore
from api.sync_store import SyncStore, workout_counts


@contextmanager
def service(app, **options):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(
            uvicorn.Config(app, access_log=False, proxy_headers=False, log_level="error", **options)
        )
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert server.started
            yield port
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            assert not thread.is_alive()


def request(url, token="", raw=None, *, media="application/json", context=None, headers=None):
    request_headers = {"Content-Type": media, **(headers or {})}
    if token:
        request_headers["Authorization"] = "Bearer " + token
    for attempt in range(3):
        try:
            response = urlopen(
                Request(url, data=raw, headers=request_headers), timeout=5, context=context
            )
        except HTTPError as error:
            response = error
        except (ConnectionAbortedError, ConnectionResetError):
            # Windows can reset the connection when a server answers without reading the
            # request body, as it does for an unknown route or a rejected credential.
            if attempt == 2:
                raise
            continue
        with response:
            return response.status, json.load(response), response.headers


def counted(received, stored, **extra):
    """Build an upload response in which every received sample was usable."""
    return {
        "received": received,
        "stored": stored,
        "projected": received,
        "unprojected": 0,
        **extra,
    }


def workout(provider, item_id, start="2026-01-01T08:00:00+00:00"):
    return {
        "provider": provider,
        "id": item_id,
        "kind": "workout",
        "name": "Running",
        "start": start,
        "end": "2026-01-01T08:30:00+00:00",
        "duration_seconds": 1800,
    }


def test_workout_reconciliation_requires_a_unique_match_on_both_sides():
    apple = workout("apple", "fixture-apple")
    strava = workout("strava", "fixture-strava", "2026-01-01T19:00:00+11:00")
    assert workout_counts([apple, strava]) == {
        "apple": 1,
        "strava": 1,
        "linked": 1,
        "possible": 0,
        "unique": 1,
    }
    near = workout("apple", "fixture-other", "2026-01-01T08:00:40+00:00")
    assert workout_counts([apple, strava, near]) == {
        "apple": 2,
        "strava": 1,
        "linked": 0,
        "possible": 1,
        "unique": 3,
    }
    assert workout_counts([apple, {**strava, "name": "cycling"}])["unique"] == 2


def test_owner_status_returns_age_band_without_profile_identifiers(tmp_path):
    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    profile = ProfileStore(home)
    dob = date(date.today().year - 70, 1, 1).isoformat()
    with service(create_app(home, config, owner=True)) as port:
        url = f"http://127.0.0.1:{port}/v1/sync/status?day=2001-01-02"
        assert request(url)[1]["reference_age_band"] is None
        assert request(url)[1]["goals"] == {}
        profile.save({
            "dob": dob,
            "name": "Synthetic person for age-band test",
            "location": "Synthetic location for age-band test",
            "weight_kg": None,
            "height_cm": None,
            "goal_steps": 9000.0,
            "goal_sleep_hours": None,
        })
        status, result, _ = request(url)
        assert status == 200
        assert result["goals"] == {"steps": 9000.0}
        assert result["reference_age_band"] == "older_adult"
        assert not {"dob", "name", "location", "profile"} & result.keys()
        serialized = json.dumps(result)
        assert dob not in serialized
        assert "for age-band test" not in serialized


def test_daily_upload_is_authenticated_atomic_and_keeps_raw_samples(tmp_path):
    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    token = (home / "upload-token").read_text().strip()
    root = ssl.DER_cert_to_PEM_cert((home / "sync-ca.cer").read_bytes())
    tls = ssl.create_default_context(cadata=root)

    def export_distance(*samples):
        data = [{"name": "walking_running_distance", "units": "km", "data": list(samples)}]
        return json.dumps({"data": {"metrics": data}}).encode()

    point = {"date": "2026-01-01 00:00:00 +0000", "qty": 6}
    future = {"date": "2099-01-01 00:00:00 +0000", "qty": 6}
    subdaily = [
        {"date": "2026-01-01 08:00:00 +0000", "qty": 2},
        {"date": "2026-01-01 09:00:00 +0000", "qty": 3},
    ]
    with (
        service(
            create_app(home, config),
            ssl_keyfile=str(home / "server-key.pem"),
            ssl_certfile=str(home / "server.pem"),
        ) as incoming,
        service(create_app(home, config, owner=True)) as local,
    ):
        daily = f"https://127.0.0.1:{incoming}{APPLE_DAILY_EXPORT_ROUTE}"
        raw = f"https://127.0.0.1:{incoming}{ROUTE}"
        dashboard = f"http://127.0.0.1:{local}/v1/sync/status?day=2026-01-01"
        assert request(daily, raw=export_distance(point), context=tls)[0] == 401
        assert request(raw, token, export_distance(*subdaily), context=tls)[:2] == (
            200,
            counted(2, 2),
        )
        assert request(dashboard)[1]["daily"]["distance_km"] is None
        baseline = request(dashboard)[1]
        assert request(daily, token, export_distance(point, *subdaily), context=tls)[0] == 422
        assert request(daily, token, export_distance(future), context=tls)[0] == 422
        assert request(dashboard)[1] == baseline
        assert request(daily, token, export_distance(point), context=tls)[:2] == (
            200,
            counted(1, 1),
        )
        assert request(daily, token, export_distance(point), context=tls)[:2] == (
            200,
            counted(1, 0),
        )
        result = request(dashboard)[1]
        assert result["sections"] == {"metrics": 3}
        assert result["counts"] == {"walking_running_distance": 3}
        assert result["daily"]["distance_km"] == 6
        assert result["trend"][-1] == result["daily"]


def test_tls_ingestion_and_loopback_dashboard(tmp_path):
    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    token = (home / "upload-token").read_text().strip()
    root = ssl.DER_cert_to_PEM_cert((home / "sync-ca.cer").read_bytes())
    tls = ssl.create_default_context(cadata=root)
    payload = {
        "data": {
            "metrics": [
                {
                    "name": "heart_rate",
                    "units": "bpm",
                    "data": [
                        {
                            "date": "2026-01-01 08:00:00 +0000",
                            "qty": 66,
                            "source": "Synthetic Watch",
                        }
                    ],
                }
            ]
        }
    }
    raw = json.dumps(payload).encode()
    with (
        service(
            create_app(home, config),
            ssl_keyfile=str(home / "server-key.pem"),
            ssl_certfile=str(home / "server.pem"),
        ) as incoming,
        service(create_app(home, config, owner=True)) as local,
    ):
        receiver = f"https://127.0.0.1:{incoming}{ROUTE}"
        status_url = f"http://127.0.0.1:{local}/v1/sync/status"
        for asset, media in (
            ("body-explorer.js", "text/javascript"),
            ("vitals.js", "text/javascript"),
            ("health-ui.css", "text/css"),
        ):
            with urlopen(f"http://127.0.0.1:{local}/{asset}", timeout=5) as response:
                assert response.headers.get_content_type() == media
                assert response.headers["X-Content-Type-Options"] == "nosniff"
                assert response.headers.get_all("Content-Security-Policy") == [
                    local_sync.DEFAULT_CSP
                ]
                assert response.read()
            assert request(f"https://127.0.0.1:{incoming}/{asset}", context=tls)[0] == 404
        assert request(receiver, raw=b"{}", context=tls)[0] == 401
        assert request(f"https://127.0.0.1:{incoming}/v1/sync/status", context=tls)[0] == 404
        assert request(receiver, token, raw, context=tls, media="text/plain")[0] == 415
        assert request(receiver, token, b"{}", context=tls)[0] == 422
        assert (
            request(
                receiver,
                token,
                b"x",
                context=tls,
                headers={
                    "Content-Length": str(9 * 1024 * 1024),
                },
            )[0]
            == 413
        )
        assert request(receiver, token, raw, context=tls)[:2] == (200, counted(1, 1))
        assert request(receiver, token, raw, context=tls)[:2] == (200, counted(1, 0))
        assert request(status_url, headers={"Origin": "https://example.invalid"})[0] == 403
        assert request(status_url, headers={"Sec-Fetch-Site": "same-site"})[0] == 403
        status, result, headers = request(status_url)
        assert status == 200 and headers["Cache-Control"] == "no-store"
        assert len(result["trend"]) == 7 and result["trend"][-1] == result["daily"]
        assert result["counts"] == {"heart_rate": 1}
        assert result["latest"]["heart_rate"]["value"] == 66
        assert result["sections"] == {"metrics": 1}
        with urlopen(
            f"http://127.0.0.1:{local}/v1/sync/details?section=metrics", timeout=5
        ) as archive:
            assert (
                archive.headers["Content-Disposition"]
                == 'attachment; filename="apple-health-metrics.jsonl"'
            )
            assert (
                json.loads(archive.read())["detail"]["sample"]
                == payload["data"]["metrics"][0]["data"][0]
            )
        assert request(f"https://127.0.0.1:{incoming}/v1/clinical/status", context=tls)[0] == 404
        assert request(f"http://127.0.0.1:{local}/v1/clinical/status")[1] == {
            "documents": [],
            "results": [],
            "reminder": None,
            "followup": [],
        }
        assert result["last_upload"]
        assert b"Synthetic Watch" not in (home / "records.sqlite3").read_bytes()
        assert request(f"http://127.0.0.1:{local}/v1/sync/strava", raw=b"x")[0] == 404
        SyncStore(home).save("strava", [workout("strava", "fixture-existing-strava")])
        assert request(status_url)[1]["workouts"] == {"apple": 0}
        apple_workout = {
            "id": "fixture-same-workout",
            "name": "Running",
            "start": "2026-01-01T08:00:00+00:00",
            "end": "2026-01-01T08:30:00+00:00",
            "duration": 1800,
        }

        def export_workout(item):
            return json.dumps({"data": {"workouts": [item]}}).encode()

        assert request(receiver, token, export_workout(apple_workout), context=tls)[:2] == (
            200,
            counted(1, 1),
        )
        dashboard_data = request(status_url, headers={"Sec-Fetch-Site": "same-origin"})[1]
        assert dashboard_data["workouts"] == {"apple": 1}
        assert dashboard_data["recent_workouts"] == [
            {
                "name": "Running",
                "start": apple_workout["start"],
                "end": apple_workout["end"],
                "duration_seconds": 1800,
            }
        ]
        overlapping_upload = json.dumps(
            {
                "data": {
                    "workouts": [
                        {**apple_workout, "name": "Cycling"},
                        {
                            **apple_workout,
                            "id": "fixture-new-workout",
                            "start": "2026-01-02T08:00:00+00:00",
                            "end": "2026-01-02T08:30:00+00:00",
                        },
                    ]
                }
            }
        ).encode()
        assert request(receiver, token, overlapping_upload, context=tls)[:2] == (
            200,
            counted(2, 2, conflicts=1),
        )
        assert request(receiver, token, raw, context=tls)[0] == 200
        dashboard_data = request(status_url)[1]
        assert dashboard_data["workouts"] == {"apple": 2}
        assert dashboard_data["workout_conflicts"] == 1
        assert dashboard_data["last_upload_result"] == {
            "received": 1,
            "projected": 1,
            "unprojected": 0,
        }
        assert dashboard_data["certificate_expires"] == certificate_expires(home)
        assert [item["name"] for item in dashboard_data["recent_workouts"]] == [
            "Running",
            "Running",
        ]
        assert (
            request(
                receiver,
                token,
                export_workout(
                    {
                        **apple_workout,
                        "start": "0001-01-01 00:00:00 +1100",
                    }
                ),
                context=tls,
            )[0]
            == 200
        )
        assert (
            request(
                receiver,
                token,
                export_workout(
                    {
                        **apple_workout,
                        "end": apple_workout["start"],
                    }
                ),
                context=tls,
            )[0]
            == 200
        )
        archived_only = request(status_url)[1]
        assert archived_only["workouts"] == {"apple": 2}
        # The last workout could not be read. The upload still succeeds, and says so.
        assert archived_only["last_upload_result"] == {
            "received": 1,
            "projected": 0,
            "unprojected": 1,
        }
        replace_token(home, "upload-token")
        updated = (home / "upload-token").read_text().strip()
        assert request(receiver, token, raw, context=tls)[0] == 401
        assert request(receiver, updated, raw, context=tls)[0] == 200


def test_owner_status_rejects_an_invalid_day_or_timezone(tmp_path):
    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    with service(create_app(home, config, owner=True)) as port:
        url = f"http://127.0.0.1:{port}/v1/sync/status"
        for query in (
            # A directory of the zone database is an operating-system error, not a missing zone.
            "timezone=America",
            "timezone=Invalid/Zone",
            "timezone=" + "x" * 81,
            "timezone=",
            "day=2026-13-01",
            "day=20261001",
            "day=2026-1-1",
            "day=0001-01-01",
            "day=9999-12-31",
            "day=2026-10-04&timezone=Mars/Olympus",
        ):
            assert request(f"{url}?{query}")[:2] == (
                422,
                {"detail": "Invalid reporting day or timezone"},
            ), query
        status, result, _ = request(url + "?timezone=Australia/Sydney&day=2026-10-04")
        assert status == 200 and result["daily"]["day"] == "2026-10-04"


def apple_body_status():
    return {
        "body": {
            "weight_kg": 70.0,
            "height_m": 1.7,
            "weight_at": "2026-10-03T22:00:00+00:00",
            "height_at": "2026-01-01T01:00:00+00:00",
            "bmi": 24.22,
            "history": [
                {"start": "2026-10-02T22:00:00+00:00", "weight_kg": 71.0},
                {"start": "2026-10-03T22:00:00+00:00", "weight_kg": 70.0},
            ],
        },
        "metric_trend": {"2026-10-04": {"weight_kg": {"value": 70.0, "unit": "kg"}}, "2026-10-05": {}},
    }


def manual_profile(weight_at=None, height_at=None, weight=68.25, height=172.0):
    return {"weight_kg": weight, "height_cm": height, "weight_at": weight_at, "height_at": height_at}


def test_manual_measurements_replace_older_apple_values_in_card_history_and_trend():
    zone = ZoneInfo("Australia/Sydney")
    for profile in (
        None,
        manual_profile("2026-10-03T21:00:00+00:00", "2025-12-31T00:00:00+00:00"),
        manual_profile(weight=None, height=None),
    ):
        status = apple_body_status()
        merge_profile_measurements(status, profile, zone)
        assert status == apple_body_status()

    # A newer manual weight on a later local day is added to the history and weekly trend.
    status = apple_body_status()
    merge_profile_measurements(
        status, manual_profile("2026-10-04T23:30:00+00:00", "2026-10-04T23:30:00+00:00"), zone
    )
    body = status["body"]
    assert body["weight_kg"] == 68.25 and body["weight_at"] == "2026-10-04T23:30:00+00:00"
    assert body["height_m"] == 1.72 and body["height_at"] == "2026-10-04T23:30:00+00:00"
    assert body["bmi"] == 23.07
    assert body["history"] == [
        *apple_body_status()["body"]["history"],
        {"start": "2026-10-04T23:30:00+00:00", "weight_kg": 68.25},
    ]
    assert status["metric_trend"] == {
        "2026-10-04": {"weight_kg": {"value": 70.0, "unit": "kg"}},
        "2026-10-05": {"weight_kg": {"value": 68.25, "unit": "kg"}},
    }

    # On the local day of the last Apple reading it replaces that day's point. Height stays.
    status = apple_body_status()
    merge_profile_measurements(
        status, manual_profile("2026-10-04T12:00:00+11:00", "2025-12-31T00:00:00+00:00"), zone
    )
    assert status["body"]["height_m"] == 1.7 and status["body"]["bmi"] == 23.62
    assert status["body"]["history"] == [
        {"start": "2026-10-02T22:00:00+00:00", "weight_kg": 71.0},
        {"start": "2026-10-04T01:00:00+00:00", "weight_kg": 68.25},
    ]
    assert status["metric_trend"]["2026-10-04"] == {"weight_kg": {"value": 68.25, "unit": "kg"}}

    # Without Apple measurements the saved values fill the card, and the history stays capped.
    empty = {field: None for field in ("weight_kg", "height_m", "weight_at", "height_at", "bmi")}
    status = {"body": {**empty, "history": []}}
    merge_profile_measurements(status, manual_profile("2026-10-04T01:00:00+00:00"), zone)
    assert status["body"] == {
        "weight_kg": 68.25,
        "height_m": 1.72,
        "weight_at": "2026-10-04T01:00:00+00:00",
        "height_at": None,
        "bmi": 23.07,
        "history": [{"start": "2026-10-04T01:00:00+00:00", "weight_kg": 68.25}],
    }
    first = datetime(2026, 8, 1, tzinfo=UTC)
    status = apple_body_status()
    status["body"]["history"] = [
        {"start": (first + timedelta(days=index)).isoformat(), "weight_kg": 70.0}
        for index in range(30)
    ]
    status["body"]["weight_at"] = status["body"]["history"][-1]["start"]
    merge_profile_measurements(status, manual_profile("2026-10-04T01:00:00+00:00"), zone)
    assert len(status["body"]["history"]) == 30
    assert status["body"]["history"][0]["start"] == (first + timedelta(days=1)).isoformat()
    assert status["body"]["history"][-1]["weight_kg"] == 68.25


def test_owner_status_merges_the_saved_profile_with_apple_measurements(tmp_path):
    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    measurement = {"kind": "metric", "start": "2026-01-01T08:00:00+00:00"}
    SyncStore(home).save(
        "apple",
        [
            {**measurement, "name": "weight_body_mass", "unit": "kg", "value": 70},
            {**measurement, "name": "height", "unit": "cm", "value": 170},
        ],
    )
    fields = {"name": None, "dob": None, "location": None, "weight_kg": 68.25, "height_cm": None}
    with service(create_app(home, config, owner=True)) as port:
        url = f"http://127.0.0.1:{port}/v1/sync/status?day=2026-01-01"
        assert request(url)[1]["body"]["bmi"] == 24.22
        saved = ProfileStore(home).save(fields)
        body = request(url)[1]["body"]
        assert body["weight_kg"] == 68.25 and body["weight_at"] == saved["weight_at"]
        assert body["height_m"] == 1.7 and body["bmi"] == 23.62
        assert [point["weight_kg"] for point in body["history"]] == [70, 68.25]
        assert datetime.fromisoformat(body["history"][-1]["start"]) == datetime.fromisoformat(
            saved["weight_at"]
        )


def test_certificate_renewal_keeps_the_profile_and_previous_files(tmp_path):
    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    SyncStore(home).save("apple", [workout("apple", "fixture-kept")])
    certificates = ("sync-ca.cer", "server.pem", "server-key.pem")
    kept = ("store-key", "upload-token", "profile.json", "records.sqlite3")
    original = {name: (home / name).read_bytes() for name in certificates + kept}
    first_expiry = certificate_expires(home)
    assert timedelta(days=364) < datetime.fromisoformat(first_expiry) - datetime.now(UTC) <= (
        timedelta(days=365)
    )
    assert first_expiry.endswith("+00:00")

    assert renew_certificates(home) == certificate_expires(home) >= first_expiry
    renewed = {name: (home / name).read_bytes() for name in certificates}
    for name in certificates:
        assert renewed[name] != original[name]
        assert (home / (name + ".previous")).read_bytes() == original[name]
    for name in kept:
        assert (home / name).read_bytes() == original[name]
    assert sorted(path.name for path in home.iterdir()) == sorted(
        certificates + kept + tuple(name + ".previous" for name in certificates)
    )

    def trusting(authority):
        return ssl.create_default_context(cadata=ssl.DER_cert_to_PEM_cert(authority))

    with service(
        create_app(home, config),
        ssl_keyfile=str(home / "server-key.pem"),
        ssl_certfile=str(home / "server.pem"),
    ) as port:
        url = f"https://127.0.0.1:{port}{ROUTE}"
        assert request(url, raw=b"{}", context=trusting(renewed["sync-ca.cer"]))[0] == 401
        with pytest.raises(URLError):
            request(url, raw=b"{}", context=trusting(original["sync-ca.cer"]))

    # A second renewal keeps the certificate it replaces, and a damaged file reads as unknown.
    renew_certificates(home)
    assert (home / "server.pem.previous").read_bytes() == renewed["server.pem"]
    (home / "server.pem").write_bytes(b"not a certificate")
    assert certificate_expires(home) is None
    with service(create_app(home, config, owner=True)) as port:
        result = request(f"http://127.0.0.1:{port}/v1/sync/status")[1]
        assert result["certificate_expires"] is None
    with pytest.raises(ValueError, match="Initialize a sync profile"):
        renew_certificates(tmp_path / "missing")
    assert not (tmp_path / "missing").exists()


def test_profile_creation_leaves_nothing_behind_after_a_failure(tmp_path, monkeypatch):
    parent = tmp_path / "private"
    home = parent / "sync"

    def fail(_store):
        raise OSError("synthetic failure")

    with monkeypatch.context() as patch:
        patch.setattr(local_sync.SyncStore, "initialize", fail)
        with pytest.raises(OSError, match="synthetic failure"):
            create_profile(home, "127.0.0.1/32", 8743)
    assert list(parent.iterdir()) == []
    with pytest.raises(ValueError, match="private IPv4 address"):
        create_profile(home, "8.8.8.8/32", 8743)
    assert list(parent.iterdir()) == []

    create_profile(home, "127.0.0.1/32", 8743)
    assert sorted(path.name for path in home.iterdir()) == [
        "profile.json",
        "records.sqlite3",
        "server-key.pem",
        "server.pem",
        "store-key",
        "sync-ca.cer",
        "upload-token",
    ]
    token = (home / "upload-token").read_bytes()
    with pytest.raises(FileExistsError):
        create_profile(home, "127.0.0.1/32", 8743)
    assert (home / "upload-token").read_bytes() == token
    assert [path.name for path in parent.iterdir()] == ["sync"]


def test_daily_route_accepts_a_25_hour_day_and_reports_refusals_as_client_errors(
    tmp_path, monkeypatch
):
    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    token = (home / "upload-token").read_text().strip()
    root = ssl.DER_cert_to_PEM_cert((home / "sync-ca.cer").read_bytes())
    tls = ssl.create_default_context(cadata=root)

    def export(*groups):
        metrics = [{"name": name, "units": unit, "data": [sample]} for name, unit, sample in groups]
        return json.dumps({"data": {"metrics": metrics}}).encode()

    # Sydney clocks go back on 2026-04-05, so the day ends at a different offset.
    long_day = export(
        ("step_count", "count", {"date": "2026-04-05 00:00:00 +1100", "qty": 9000}),
        (
            "walking_running_distance",
            "km",
            {"date": "2026-04-05 00:00:00 +1100", "end": "2026-04-06 00:00:00 +1000", "qty": 6.5},
        ),
    )
    weekly = export(
        ("basal_energy_burned", "kcal", {"date": "2026-03-30 00:00:00 +1100", "qty": 12600})
    )
    not_totals = export(("heart_rate", "bpm", {"date": "2026-04-05 00:00:00 +1100", "qty": 60}))
    refused = {"detail": "Expected complete Apple Health daily totals"}

    def refuse(_store, *_records, **_options):
        raise ValueError("synthetic refusal")

    with (
        service(
            create_app(home, config),
            ssl_keyfile=str(home / "server-key.pem"),
            ssl_certfile=str(home / "server.pem"),
        ) as incoming,
        service(create_app(home, config, owner=True)) as local,
    ):
        daily = f"https://127.0.0.1:{incoming}{APPLE_DAILY_EXPORT_ROUTE}"
        dashboard = (
            f"http://127.0.0.1:{local}/v1/sync/status?timezone=Australia/Sydney&day=2026-04-05"
        )
        assert request(daily, token, weekly, context=tls)[:2] == (422, refused)
        assert request(daily, token, not_totals, context=tls)[:2] == (422, refused)
        assert request(dashboard)[1]["counts"] == {}
        assert request(daily, token, long_day, context=tls)[:2] == (200, counted(2, 2))
        result = request(dashboard)[1]["daily"]
        assert result["steps"] == 9000 and result["distance_km"] == 6.5

        monkeypatch.setattr(SyncStore, "save", refuse)
        assert request(daily, token, long_day, context=tls)[:2] == (422, refused)
        assert request(f"https://127.0.0.1:{incoming}{ROUTE}", token, long_day, context=tls)[:2] == (
            422,
            {"detail": "Invalid or unsupported Apple Health export"},
        )


# --------------------------------------------------------------------------- --storage postgres
# STORAGE-10: the same apps over PostgreSQL. Tests marked `postgres` need `pytest --postgres`;
# the others use a pool that can never connect, so they need no database.

local_store_template = localdb_support.local_store_template
local_store = localdb_support.local_store
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
UNAVAILABLE = {"detail": "Local storage unavailable"}
HEART_RATE = json.dumps(
    {
        "data": {
            "metrics": [
                {
                    "name": "heart_rate",
                    "units": "bpm",
                    "data": [
                        {
                            "date": "2026-01-01 08:00:00 +0000",
                            "qty": 66,
                            "source": "Synthetic Watch",
                        }
                    ],
                }
            ]
        }
    }
).encode()


def call(url, method="GET", body=None, *, headers=None, context=None):
    """(status, headers, raw body) for any method; the body is not parsed."""
    for attempt in range(3):
        try:
            response = urlopen(
                Request(url, data=body, method=method, headers=headers or {}),
                timeout=10,
                context=context,
            )
        except HTTPError as error:
            response = error
        except (ConnectionAbortedError, ConnectionResetError):
            if attempt == 2:
                raise
            continue
        with response:
            return response.status, response.headers, response.read()


def owner_write(url, method, fields, port):
    origin = {"Origin": f"http://127.0.0.1:{port}", "Content-Type": "application/json"}
    status, _, raw = call(url, method, json.dumps(fields).encode(), headers=origin)
    return status, json.loads(raw) if raw else None


def wait_for(predicate, seconds=20.0):
    deadline = time.monotonic() + seconds
    while not predicate():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)


def tls_context(home):
    return ssl.create_default_context(
        cadata=ssl.DER_cert_to_PEM_cert((home / "sync-ca.cer").read_bytes())
    )


def tls_options(home):
    return {
        "ssl_keyfile": str(home / "server-key.pem"),
        "ssl_certfile": str(home / "server.pem"),
    }


def closed_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def unreachable_pool(home) -> LocalPool:
    """A pool whose database never answers: its reason stays `starting`."""
    settings = PostgresSettings(
        host="127.0.0.1",
        port=closed_port(),
        database="phi_absent",
        role="phi_absent",
        password="synthetic",
    )
    return LocalPool(
        settings,
        root_key=(home / "store-key").read_bytes(),
        expected_class="test",
        application_name="phi-test-wiring",
        min_size=1,
        max_size=2,
        timeout=0.5,
        reconnect_timeout=1.0,
    )


def workout_export(name: str) -> bytes:
    original = json.loads((FIXTURES / f"hae-workout-{name}.json").read_text(encoding="utf-8"))
    return json.dumps({"data": {"workouts": [original]}}).encode()


def test_storage_choice_is_validated_and_sqlite_stays_the_default(tmp_path):
    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    assert local_sync.DEFAULT_STORAGE == "sqlite"
    assert local_sync.STORAGE_BACKENDS == ("sqlite", "postgres")
    assert create_app(home, config).state.storage.kind == "sqlite"
    with pytest.raises(ValueError, match="--storage"):
        create_app(home, config, storage="mysql")
    # PostgreSQL needs storage/storage.json; nothing is created without it.
    with pytest.raises(ValueError, match="not set up"):
        create_app(home, config, owner=True, storage="postgres")
    assert not (home / "spool").exists()


def test_a_starting_database_answers_503_with_retry_after_and_the_receiver_queues(
    tmp_path, monkeypatch
):
    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    token = (home / "upload-token").read_text().strip()
    tls = tls_context(home)
    owner_pool = unreachable_pool(home).open()
    receiver_pool = unreachable_pool(home).open()
    owner_app = create_app(home, config, owner=True, storage="postgres", pool=owner_pool)
    receiver_app = create_app(home, config, storage="postgres", pool=receiver_pool)
    queue = receiver_app.state.storage.queue
    try:
        with (
            service(receiver_app, **tls_options(home)) as incoming,
            service(owner_app) as local,
        ):
            monkeypatch.setattr(local_sync, "LOCAL_PORT", local)
            base = f"http://127.0.0.1:{local}"
            for path in (
                "/v1/sync/status",
                "/v1/sync/details?section=metrics",
                "/v1/clinical/status",
                "/v1/profile",
                "/v1/profile/routine",
                "/v1/profile/goal-suggestions",
                "/v1/training/workouts",
                f"/v1/training/workouts/{'a' * 32}",
            ):
                status, headers, raw = call(base + path)
                assert (status, json.loads(raw)) == (503, {**UNAVAILABLE, "storage": "starting"})
                assert headers["Retry-After"] == "5"
                assert headers["Cache-Control"] == "no-store"
            # The preference fails closed: never the `auto` default.
            assert call(base + "/v1/training/preferences")[0] == 503
            # The workout page still loads, without the map tile policy (STORAGE-10b).
            status, headers, raw = call(f"{base}/training/workouts/{'a' * 32}")
            assert status == 200 and headers.get_content_type() == "text/html"
            assert headers["Content-Security-Policy"] == local_sync.DEFAULT_CSP
            # The owner checks still run first.
            assert call(base + "/v1/sync/status", headers={"Origin": "https://x.invalid"})[0] == 403
            assert call(base + "/v1/sync/status", headers={"Host": "localhost"})[0] == 400

            receiver = f"https://127.0.0.1:{incoming}{ROUTE}"
            assert request(receiver, raw=HEART_RATE, context=tls)[0] == 401
            assert request(receiver, token, HEART_RATE, context=tls, media="text/plain")[0] == 415
            assert request(receiver, token, b"{}", context=tls)[0] == 422
            assert request(f"https://127.0.0.1:{incoming}/v1/sync/status", context=tls)[0] == 404
            assert request(receiver, token, HEART_RATE, context=tls)[:2] == (
                202,
                {**counted(1, 0), "queued": True},
            )
            # A record that would break a CHECK is refused before it is spooled (M2). The
            # export parser already archives such values, so the queue is called directly.
            reading = {
                "kind": "metric",
                "name": "heart_rate",
                "unit": "count/min",
                "start": "2026-01-01T08:00:00+00:00",
                "value": 2e12,
            }
            with pytest.raises(ValueError):
                queue.receive(ROUTE, b"{}", [reading], False)
            assert queue.spool.depth() == 1
            spooled = b"".join(path.read_bytes() for path in (home / "spool").glob("*.json*"))
            assert b"Synthetic Watch" not in spooled
            assert not (home / "clinical.sqlite3").exists()
            assert not (home / "profile.sqlite3").exists()
    finally:
        owner_pool.close()
        receiver_pool.close()


def test_a_full_spool_answers_503_with_retry_after(tmp_path, monkeypatch):
    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    token = (home / "upload-token").read_text().strip()
    monkeypatch.setattr(spool_module, "UploadSpool", partial(spool_module.UploadSpool, max_files=1))
    pool = unreachable_pool(home).open()
    try:
        app = create_app(home, config, storage="postgres", pool=pool)
        with service(app, **tls_options(home)) as incoming:
            receiver = f"https://127.0.0.1:{incoming}{APPLE_DAILY_EXPORT_ROUTE}"
            daily = json.dumps(
                {
                    "data": {
                        "metrics": [
                            {
                                "name": "step_count",
                                "units": "count",
                                "data": [{"date": "2026-01-01 00:00:00 +0000", "qty": 9000}],
                            }
                        ]
                    }
                }
            ).encode()
            context = tls_context(home)
            assert request(receiver, token, daily, context=context)[0] == 202
            status, body, headers = request(receiver, token, daily, context=context)
            assert (status, body) == (503, {"detail": "Upload spool is full"})
            assert headers["Retry-After"] == "60"
    finally:
        pool.close()


def test_a_database_refusal_is_500_with_the_sqlstate_only_and_a_rejected_record_is_422(
    tmp_path, monkeypatch
):
    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    pool = unreachable_pool(home).open()
    try:
        app = create_app(home, config, owner=True, storage="postgres", pool=pool)
        backend = app.state.storage

        def refused(*_args, **_kwargs):
            raise psycopg.errors.CheckViolation("synthetic canary value 4242")

        def rejected(*_args, **_kwargs):
            from api.localdb.clinical_store import ClinicalRecordRejected

            raise ClinicalRecordRejected()

        monkeypatch.setattr(backend.sync, "status", refused)
        monkeypatch.setattr(backend.clinical, "add_followup", rejected)
        with service(app) as local:
            monkeypatch.setattr(local_sync, "LOCAL_PORT", local)
            status, headers, raw = call(f"http://127.0.0.1:{local}/v1/sync/status")
            assert status == 500 and "Retry-After" not in headers
            assert json.loads(raw) == {
                "detail": "Local storage rejected the data",
                "sqlstate": "23514",
            }
            assert b"canary" not in raw
            status, body = owner_write(
                f"http://127.0.0.1:{local}/v1/clinical/followup",
                "POST",
                {"label": "Synthetic follow-up"},
                local,
            )
            assert status == 422 and body["detail"]
    finally:
        pool.close()


@pytest.mark.postgres
def test_postgres_backend_serves_the_dashboard_and_receiver(tmp_path, local_store, monkeypatch):
    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    local_store.write_profile(home)
    token = (home / "upload-token").read_text().strip()
    tls = tls_context(home)
    records = home / "records.sqlite3"
    before = records.read_bytes() if records.exists() else None
    owner_pool = local_store.pool().open()
    receiver_pool = local_store.pool().open()
    try:
        wait_for(lambda: owner_pool.reason is None and receiver_pool.reason is None)
        with (
            service(
                create_app(home, config, storage="postgres", pool=receiver_pool),
                **tls_options(home),
            ) as incoming,
            service(
                create_app(home, config, owner=True, storage="postgres", pool=owner_pool)
            ) as local,
        ):
            monkeypatch.setattr(local_sync, "LOCAL_PORT", local)
            receiver = f"https://127.0.0.1:{incoming}{ROUTE}"
            base = f"http://127.0.0.1:{local}"
            assert request(receiver, raw=HEART_RATE, context=tls)[0] == 401
            assert request(receiver, "wrong-token", HEART_RATE, context=tls)[0] == 401
            assert request(receiver, token, HEART_RATE, context=tls)[:2] == (200, counted(1, 1))
            assert request(receiver, token, HEART_RATE, context=tls)[:2] == (200, counted(1, 0))
            assert request(receiver, token, workout_export("strength"), context=tls)[:2] == (
                200,
                counted(1, 1),
            )
            for path in ("/v1/sync/status", "/v1/clinical/status", "/v1/training/workouts"):
                assert request(f"https://127.0.0.1:{incoming}{path}", context=tls)[0] == 404

            status_url = base + "/v1/sync/status?day=2026-01-01"
            assert request(status_url, headers={"Origin": "https://x.invalid"})[0] == 403
            assert request(status_url, headers={"Sec-Fetch-Site": "same-site"})[0] == 403
            assert call(status_url, headers={"Host": "localhost"})[0] == 400
            status, result, headers = request(status_url)
            assert status == 200 and headers["Cache-Control"] == "no-store"
            assert result["counts"] == {"heart_rate": 1}
            assert result["latest"]["heart_rate"]["value"] == 66
            assert result["workouts"] == {"apple": 1}
            assert result["goals"] == {}
            with urlopen(base + "/v1/sync/details?section=metrics", timeout=10) as archive:
                line = json.loads(archive.read().splitlines()[0])
            assert line["detail"]["sample"]["qty"] == 66

            assert request(base + "/v1/clinical/status")[1] == {
                "documents": [],
                "results": [],
                "reminder": None,
                "followup": [],
            }
            assert (
                owner_write(
                    base + "/v1/clinical/followup", "POST", {"label": "Synthetic follow-up"}, local
                )[0]
                == 201
            )
            assert len(request(base + "/v1/clinical/status")[1]["followup"]) == 1

            assert request(base + "/v1/profile")[1] == {"profile": None}
            status, saved = owner_write(
                base + "/v1/profile", "PUT", {"name": "Synthetic person", "goal_steps": 9000}, local
            )
            assert status == 200 and saved["profile"]["name"] == "Synthetic person"
            assert owner_write(base + "/v1/profile", "PUT", {"name": "x"}, 1)[0] == 403
            assert request(status_url)[1]["goals"] == {"steps": 9000}
            # Goal planning is served over PostgreSQL too (STORAGE-10b).
            assert request(base + "/v1/profile/routine")[:2] == (200, {"routine": None})
            status, suggestions, _ = request(base + "/v1/profile/goal-suggestions")
            assert status == 200 and len(suggestions["days"]) == 7

            listed = request(base + "/v1/training/workouts")[1]
            (item,) = listed["workouts"]
            assert item["detail"] == "ready" and item["name"] == "Functional Strength Training"
            detail = request(f"{base}/v1/training/workouts/{item['ref']}")[1]
            assert detail["detail"] == "ready" and detail["map"]["mode"] == "auto"
            page = f"{base}/training/workouts/{item['ref']}"
            assert call(page)[1]["Content-Security-Policy"] == local_sync.TILE_CSP
            assert call(f"{base}/training/workouts/{'0' * 32}")[0] == 404
            assert call(f"{base}/v1/training/workouts/{'0' * 32}")[0] == 404
            assert request(base + "/v1/training/preferences")[1]["saved"] is False
            off = {
                "map_mode": "off",
                "map_max_zoom": 15,
                "hr_zone_upper": None,
                "hr_zone_note": None,
            }
            status, preference = owner_write(base + "/v1/training/preferences", "PUT", off, local)
            assert status == 200 and preference["map_mode"] == "off"
            invalid = {**off, "map_mode": "OFF"}
            assert owner_write(base + "/v1/training/preferences", "PUT", invalid, local)[0] == 422
            assert call(page)[1]["Content-Security-Policy"] == local_sync.DEFAULT_CSP
            # Clearing the profile never touches the preference (H1).
            assert owner_write(base + "/v1/profile", "PUT", {}, local) == (200, {"profile": None})
            assert request(base + "/v1/training/preferences")[1]["map_mode"] == "off"
            # A damaged sealed summary: the list and status still answer; only its detail 503s.
            with local_store.admin() as conn:
                conn.execute(
                    "UPDATE health.workout_detail SET summary_enc ="
                    " overlay(summary_enc PLACING '\\x00'::bytea FROM 20 FOR 1)"
                )
            listed = request(base + "/v1/training/workouts")[1]
            assert [entry["detail"] for entry in listed["workouts"]] == ["unavailable"]
            assert request(status_url)[0] == 200
            assert request(f"{base}/v1/training/workouts/{item['ref']}")[:2] == (
                503,
                {"detail": "Workout details could not be read"},
            )
            assert call(page)[0] == 200
    finally:
        owner_pool.close()
        receiver_pool.close()
    assert local_store.rows("SELECT count(*) FROM health.workout_detail") == [(1,)]
    assert local_store.rows("SELECT map_mode FROM health.workout_preference") == [("off",)]
    assert local_store.rows("SELECT count(*) FROM health.upload_batch WHERE spooled") == [(0,)]
    assert (records.read_bytes() if records.exists() else None) == before
    assert not (home / "clinical.sqlite3").exists()
    assert not (home / "profile.sqlite3").exists()
    assert not list((home / "spool").glob("*.json*"))


@pytest.mark.postgres
@pytest.mark.parametrize("reason", ["schema_behind", "key_mismatch", "wrong_database"])
def test_each_unavailable_reason_is_reported_and_only_a_schema_lag_is_spooled(
    tmp_path, local_store, monkeypatch, reason
):
    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    local_store.write_profile(home)
    token = (home / "upload-token").read_text().strip()
    migrations = tmp_path / "migrations"
    shutil.copytree(MIGRATIONS_DIR, migrations)
    options = {
        "schema_behind": {"migrations_dir": migrations},
        "key_mismatch": {"root_key": bytes(32)},
        "wrong_database": {"expected_class": "real"},
    }[reason]
    newest = max(int(path.name[:4]) for path in migrations.glob("[0-9][0-9][0-9][0-9]_*.sql"))
    future = migrations / f"{newest + 1:04d}_synthetic_future.sql"
    if reason == "schema_behind":
        future.write_text("SELECT 1;\n", encoding="utf-8")
    owner_pool = local_store.pool(timeout=1.0, **options).open()
    receiver_pool = local_store.pool(timeout=1.0, **options).open()
    receiver_app = create_app(home, config, storage="postgres", pool=receiver_pool)
    queue = receiver_app.state.storage.queue
    try:
        wait_for(lambda: owner_pool.reason == reason and receiver_pool.reason == reason)
        with (
            service(receiver_app, **tls_options(home)) as incoming,
            service(
                create_app(home, config, owner=True, storage="postgres", pool=owner_pool)
            ) as local,
        ):
            status, headers, raw = call(f"http://127.0.0.1:{local}/v1/sync/status")
            assert (status, json.loads(raw)) == (503, {**UNAVAILABLE, "storage": reason})
            assert "Retry-After" not in headers
            receiver = f"https://127.0.0.1:{incoming}{ROUTE}"
            status, body, _ = request(receiver, token, HEART_RATE, context=tls_context(home))
            if reason == "schema_behind":
                assert (status, body) == (202, {**counted(1, 0), "queued": True})
                assert queue.spool.depth() == 1
                # The migration is "applied": the pool reconnects and the spool drains.
                future.unlink()
                wait_for(lambda: receiver_pool.reason is None)
                queue.wake()
                wait_for(lambda: queue.spool.depth() == 0)
                assert request(f"http://127.0.0.1:{local}/v1/sync/status")[0] in {200, 503}
            else:
                assert (status, body) == (503, {**UNAVAILABLE, "storage": reason})
                assert queue.spool.depth() == 0
    finally:
        owner_pool.close()
        receiver_pool.close()
    if reason == "schema_behind":
        assert local_store.rows("SELECT spooled, received, stored FROM health.upload_batch") == [
            (True, 1, 1)
        ]
        assert local_store.rows("SELECT count(*) FROM health.health_sample") == [(1,)]
    else:
        assert local_store.rows("SELECT count(*) FROM health.upload_batch") == [(0,)]


def test_only_a_starting_database_tells_clients_when_to_retry():
    from api.localdb.contracts import UNAVAILABLE_REASONS, LocalStorageUnavailable

    for reason in UNAVAILABLE_REASONS:
        expected = {"Retry-After": "5"} if reason == "starting" else {}
        assert LocalStorageUnavailable(reason).headers() == expected


# --------------------------------------------------------------------------- research (RESEARCH-13)


def test_the_owner_app_mounts_the_research_page_and_an_unconfigured_store_stays_local(
    tmp_path, monkeypatch
):
    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    assert not (home / "storage" / "research-ui.json").exists()
    with (
        service(create_app(home, config, owner=True)) as local,
        service(create_app(home, config)) as lan,
    ):
        monkeypatch.setattr(local_sync, "LOCAL_PORT", local)
        base = f"http://127.0.0.1:{local}"
        for path, media in (
            ("/research", "text/html"),
            ("/research.js", "text/javascript"),
            ("/research.css", "text/css"),
        ):
            status, headers, _ = call(base + path)
            assert status == 200 and headers.get_content_type() == media, path
            assert headers["Content-Security-Policy"] == local_sync.DEFAULT_CSP
        # No research-ui.json: the research routes answer 503 with a reason; the rest works.
        status, headers, raw = call(base + "/v1/research/status")
        assert (status, json.loads(raw)) == (
            503,
            {
                "detail": "Research index unavailable",
                "research": "store-unavailable",
                "storage": "not_configured",
            },
        )
        assert headers["Cache-Control"] == "no-store"
        assert request(base + "/v1/clinical/status")[0] == 200
        # Owner checks: a foreign origin is refused, and writes need the dashboard's origin.
        assert call(base + "/v1/research/topics", headers={"Origin": "https://x.invalid"})[0] == 403
        mark = f"{base}/v1/research/items/5e5e0000-0000-4000-8000-000000000001/mark"
        plain = {"Content-Type": "application/json"}
        assert call(mark, "PUT", b'{"mark": null}', headers=plain)[0] == 403
        assert owner_write(mark, "PUT", {"mark": None}, local)[0] == 503
        # The LAN receiver serves no research route.
        assert call(f"http://127.0.0.1:{lan}/v1/research/status")[0] == 404


# --------------------------------------------------------------------------- Ask me (ASKME-09)

ASKME_PAGES = (("/askme", "text/html"), ("/askme.js", "text/javascript"),
               ("/askme.css", "text/css"))  # fmt: skip


@pytest.fixture
def fresh_latch(monkeypatch):
    """A new process stop latch, so nothing here reaches `share_switch.LATCH` of other tests."""
    from api.research import share_switch

    latch = share_switch.StopLatch()
    monkeypatch.setattr(share_switch, "LATCH", latch)
    return latch


def test_sqlite_owner_app_serves_the_askme_page_and_refuses_the_api(
    tmp_path, monkeypatch, fresh_latch
):
    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    app = create_app(home, config, owner=True)
    with service(app) as local, service(create_app(home, config)) as lan:
        monkeypatch.setattr(local_sync, "LOCAL_PORT", local)
        base = f"http://127.0.0.1:{local}"
        for path, media in ASKME_PAGES:
            status, headers, raw = call(base + path)
            assert status == 200 and headers.get_content_type() == media and raw, path
            assert headers.get_all("Content-Security-Policy") == [local_sync.DEFAULT_CSP]
        status, headers, raw = call(base + "/v1/askme/status")
        assert (status, json.loads(raw)) == (503, {"askme": "askme_requires_postgresql"})
        assert headers["Cache-Control"] == "no-store"
        assert call(base + "/v1/askme/status", headers={"Origin": "https://x.invalid"})[0] == 403
        # The LAN receiver has no Ask me route.
        lan_base = f"http://127.0.0.1:{lan}"
        for path in ("/askme", "/askme.js", "/v1/askme/status", "/v1/askme/conversations"):
            assert call(lan_base + path)[0] == 404, path
    # SQLite: no persistence hook, nothing bound.
    assert not fresh_latch.persistent and not fresh_latch.stopped


def test_postgres_askme_starts_without_a_database_and_never_loads_a_stop_from_it(
    tmp_path, monkeypatch, fresh_latch
):
    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    pool = unreachable_pool(home).open()
    try:
        app = create_app(home, config, owner=True, storage="postgres", pool=pool)
        started = time.monotonic()
        with service(app) as local:
            assert time.monotonic() - started < 5  # start-up does not wait for the database
            monkeypatch.setattr(local_sync, "LOCAL_PORT", local)
            base = f"http://127.0.0.1:{local}"
            for path, _media in ASKME_PAGES:
                assert call(base + path)[0] == 200, path
            # The process lock cannot be taken: a storage 503, never a 500.
            status, _, raw = call(base + "/v1/askme/status")
            assert (status, json.loads(raw)) == (503, {**UNAVAILABLE, "storage": "unavailable"})
            # The hook is given at start; a database that is starting is not a stop (N3 is
            # enforced per request instead).
            assert fresh_latch.persistent and not fresh_latch.stopped
        stopped_at = time.monotonic()
    finally:
        pool.close()
    assert time.monotonic() - stopped_at < 10


def test_the_askme_index_and_research_search_share_one_e5_copy(
    tmp_path, monkeypatch, fresh_latch
):
    """ASKME-09b: the owner index loads the model through the research runtime, so the
    process holds one e5 copy, loaded once whichever caller comes first."""
    from api.askme import owner_index
    from api.research import embedding
    from api.research import routes as research_routes

    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    research_home = tmp_path / "research-home"
    (home / "storage").mkdir(exist_ok=True)
    (home / "storage" / "research-ui.json").write_text(
        json.dumps({"version": 1, "data_class": "test", "research_home": str(research_home),
                    "postgres": {"host": "127.0.0.1", "port": 55432,
                                 "database": "phi_test_research"}}),
        encoding="utf-8",
    )  # fmt: skip
    loads: list = []
    monkeypatch.setattr(embedding, "load_local_embedder", lambda d: loads.append(d) or object())
    runtimes: list = []

    def factory(profile):
        runtimes.append(research_routes.ResearchRuntime(profile))
        return runtimes[-1]

    monkeypatch.setattr(research_routes, "RUNTIME_FACTORY", factory)
    indexes: list = []
    original = owner_index.OwnerIndex

    def capture(*args, **kwargs):
        indexes.append(kwargs)
        return original(*args, **kwargs)

    monkeypatch.setattr(owner_index, "OwnerIndex", capture)
    pool = unreachable_pool(home).open()
    try:
        create_app(home, config, owner=True, storage="postgres", pool=pool)
    finally:
        pool.close()
    [runtime] = runtimes
    [options] = indexes
    for_index = options["embedder"]()
    for_search = runtime._embedder(runtime.config())()
    assert for_index is for_search and for_index is runtime.embedder()
    assert loads == [embedding.model_directory(research_home)]


def test_postgres_owner_app_shares_one_latch_and_store_with_the_system_page(
    tmp_path, monkeypatch, fresh_latch
):
    from api.platform import system_routes

    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    seen = {}
    original = system_routes.create_system_router

    def capture(context):
        seen["context"] = context
        return original(context)

    monkeypatch.setattr(system_routes, "create_system_router", capture)
    pool = unreachable_pool(home).open()
    try:
        create_app(home, config, owner=True, storage="postgres", pool=pool)
    finally:
        pool.close()
    context = seen["context"]
    assert context.sharing_latch is fresh_latch
    store = context.askme_store()
    assert type(store).__name__ == "AskMeStore" and context.askme_store() is store


# --------------------------------------------------------------------------- HEALTH-07 and EXT-23
# The Health page, medicines, journal, timeline and vitals routes are mounted on the owner app
# only, behind the owner checks, with DEFAULT_CSP on every response.

EXTENSION_PAGES = (
    ("/health", "text/html"),
    ("/health-page.js", "text/javascript"),
    ("/health-page.css", "text/css"),
    ("/medicines", "text/html"),
    ("/medicines.js", "text/javascript"),
    ("/medicines.css", "text/css"),
    ("/medicines/print", "text/html"),
    ("/timeline", "text/html"),
    ("/timeline.js", "text/javascript"),
    ("/timeline.css", "text/css"),
)
WINDOW = "first=2026-01-01&last=2026-01-31"
HEALTH_READS = (
    "/v1/health/inventory?timezone=UTC",
    "/v1/health/activity?timezone=UTC&period=week&count=4",
    "/v1/health/activity/zones?timezone=UTC&weeks=4",
)
VITALS_READS = (
    "/v1/health/metrics/history?family=resting_heart_rate&timezone=UTC&days=7",
    "/v1/health/metrics/units",
)
RECORD_READS = (
    "/v1/medicines",
    "/v1/medicines?include=current",
    f"/v1/medicines/lane?{WINDOW}",
    f"/v1/journal?{WINDOW}",
    "/v1/journal/tags",
    f"/v1/timeline?timezone=UTC&{WINDOW}&kinds=medicine_start,journal",
)
STORE_UNAVAILABLE = {**UNAVAILABLE, "storage": "unavailable"}
SYNTHETIC_MEDICINE = {
    "kind": "supplement",
    "name": "Example medicine A",
    "form": "tablet",
    "start_date": "2026-01-05",
}
SYNTHETIC_NOTE = {"entry_date": "2026-01-06", "time": None, "text": "Synthetic note", "tags": []}


def assert_pages_served(base):
    for path, media in EXTENSION_PAGES:
        status, headers, raw = call(base + path)
        assert status == 200 and headers.get_content_type() == media and raw, path
        assert headers.get_all("Content-Security-Policy") == [local_sync.DEFAULT_CSP], path
        assert headers["Cache-Control"] == "no-store"
        assert headers["X-Frame-Options"] == "DENY"


def assert_inventory_blocks(base):
    """EXT-25: the mounted inventory counts the synthetic entries, never their name or text."""
    inventory = request(base + "/v1/health/inventory?timezone=UTC")[1]
    assert inventory["medicines"] == {"listed": 1, "current": 1, "doses_logged": 0}
    assert inventory["journal"] == {"entries": 1, "newest_date": "2026-01-06"}
    assert inventory["vitals"] == {
        "blood_pressure_readings": 0,
        "nights_with_stages": 0,
        "units_not_recognised": 0,
    }
    text = json.dumps(inventory)
    assert SYNTHETIC_MEDICINE["name"] not in text and SYNTHETIC_NOTE["text"] not in text


def test_owner_app_mounts_the_health_page_and_record_extensions_on_sqlite(tmp_path, monkeypatch):
    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    app = create_app(home, config, owner=True)
    with service(app) as local, service(create_app(home, config)) as lan:
        monkeypatch.setattr(local_sync, "LOCAL_PORT", local)
        base = f"http://127.0.0.1:{local}"
        assert_pages_served(base)
        # The print page is a fixed file: the same bytes whatever the data (L6).
        printed = call(base + "/medicines/print")[2]
        for path in (*HEALTH_READS, *VITALS_READS, *RECORD_READS):
            status, headers, raw = call(base + path)
            assert status == 200, (path, raw)
            assert headers["Content-Security-Policy"] == local_sync.DEFAULT_CSP
            # The owner middleware refuses a foreign Origin or a cross-site fetch first.
            assert call(base + path, headers={"Origin": "https://x.invalid"})[0] == 403, path
            assert call(base + path, headers={"Sec-Fetch-Site": "cross-site"})[0] == 403, path

        # The terms snapshot is loaded at start-up and replaced by each committed write.
        assert app.state.medicine_terms() == frozenset()
        plain = {"Content-Type": "application/json"}
        raw = json.dumps(SYNTHETIC_MEDICINE).encode()
        assert call(base + "/v1/medicines", "POST", raw, headers=plain)[0] == 403
        assert owner_write(base + "/v1/medicines", "POST", SYNTHETIC_MEDICINE, 1)[0] == 403
        status, created = owner_write(base + "/v1/medicines", "POST", SYNTHETIC_MEDICINE, local)
        assert status == 201 and created["name"] == "Example medicine A"
        assert app.state.medicine_terms() == frozenset({"Example medicine A"})
        assert owner_write(base + "/v1/journal", "POST", SYNTHETIC_NOTE, local)[0] == 201
        assert call(base + "/medicines/print")[2] == printed
        events = request(f"{base}/v1/timeline?timezone=UTC&{WINDOW}")[1]["events"]
        assert [(event["kind"], event["date"]) for event in events] == [
            ("journal", "2026-01-06"),
            ("medicine_start", "2026-01-05"),
        ]
        assert_inventory_blocks(base)

        # The LAN receiver mounts none of these.
        lan_base = f"http://127.0.0.1:{lan}"
        for path in (*(page for page, _ in EXTENSION_PAGES), *HEALTH_READS, *VITALS_READS):
            assert call(lan_base + path)[0] == 404, path
        for path in RECORD_READS:
            assert call(lan_base + path)[0] == 404, path
        for path in ("/v1/medicines", "/v1/journal"):
            assert call(lan_base + path, "POST", raw, headers=plain)[0] == 404, path
    assert (home / "medicines.sqlite3").is_file() and (home / "journal.sqlite3").is_file()


def test_a_medicine_or_journal_store_that_cannot_open_leaves_only_its_routes_at_503(
    tmp_path, monkeypatch
):
    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    # A directory where each database file belongs: neither store can open it.
    (home / "medicines.sqlite3").mkdir()
    (home / "journal.sqlite3").mkdir()
    app = create_app(home, config, owner=True)
    with service(app) as local:
        monkeypatch.setattr(local_sync, "LOCAL_PORT", local)
        base = f"http://127.0.0.1:{local}"
        assert_pages_served(base)
        for path in RECORD_READS:
            status, headers, raw = call(base + path)
            assert (status, json.loads(raw)) == (503, STORE_UNAVAILABLE), path
            assert "Retry-After" not in headers
        assert owner_write(base + "/v1/medicines", "POST", SYNTHETIC_MEDICINE, local) == (
            503,
            STORE_UNAVAILABLE,
        )
        assert owner_write(base + "/v1/journal", "POST", SYNTHETIC_NOTE, local) == (
            503,
            STORE_UNAVAILABLE,
        )
        # The failed reload left the snapshot unloaded, and start-up went on.
        assert app.state.medicine_terms() is None
        # Everything that does not read these stores still answers.
        for path in (
            "/v1/sync/status",
            "/v1/clinical/status",
            "/v1/profile",
            *HEALTH_READS,
            *VITALS_READS,
            f"/v1/timeline?timezone=UTC&{WINDOW}&kinds=lab_report,document,workout",
        ):
            assert call(base + path)[0] == 200, path
        # EXT-25: the inventory still answers, with only these two blocks not recorded.
        inventory = request(base + "/v1/health/inventory?timezone=UTC")[1]
        assert inventory["medicines"] == {"listed": None, "current": None, "doses_logged": None}
        assert inventory["journal"] == {"entries": None, "newest_date": None}
        assert inventory["vitals"]["blood_pressure_readings"] == 0


def test_postgres_mounts_the_health_page_and_record_extensions_behind_the_database_state(
    tmp_path, monkeypatch
):
    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    pool = unreachable_pool(home).open()
    try:
        app = create_app(home, config, owner=True, storage="postgres", pool=pool)
        with service(app) as local:
            monkeypatch.setattr(local_sync, "LOCAL_PORT", local)
            base = f"http://127.0.0.1:{local}"
            assert_pages_served(base)
            # Database-backed reads report the database state, as every other route does.
            starting = (
                *HEALTH_READS[:2],
                *RECORD_READS,
                f"/v1/timeline?timezone=UTC&{WINDOW}",
                *VITALS_READS,
            )
            for path in starting:
                status, headers, raw = call(base + path)
                assert (status, json.loads(raw)) == (503, {**UNAVAILABLE, "storage": "starting"})
                assert headers["Retry-After"] == "5", path
            assert owner_write(base + "/v1/journal", "POST", SYNTHETIC_NOTE, local) == (
                503,
                {**UNAVAILABLE, "storage": "starting"},
            )
            # The zone section reads the preference first, and that store reports any storage
            # error as an unreadable row: 503 without a reason (HEALTH-04 as built).
            status, _, raw = call(base + HEALTH_READS[2])
            assert (status, json.loads(raw)) == (503, UNAVAILABLE)
            assert call(base + HEALTH_READS[0], headers={"Origin": "https://x.invalid"})[0] == 403
            # The start-up reload could not read the database: the snapshot stays unloaded.
            assert app.state.medicine_terms() is None
    finally:
        pool.close()
    # Nothing falls back to SQLite beside the database.
    for name in ("medicines.sqlite3", "journal.sqlite3", "clinical.sqlite3"):
        assert not (home / name).exists(), name


def test_a_postgres_store_that_fails_to_build_leaves_only_its_routes_at_503(
    tmp_path, monkeypatch
):
    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)

    def broken(*_args, **_kwargs):
        raise ImportError("synthetic")

    monkeypatch.setattr(local_sync, "_postgres_medicines", broken)
    monkeypatch.setattr(local_sync, "_postgres_journal", broken)
    pool = unreachable_pool(home).open()
    try:
        app = create_app(home, config, owner=True, storage="postgres", pool=pool)
        with service(app) as local:
            monkeypatch.setattr(local_sync, "LOCAL_PORT", local)
            base = f"http://127.0.0.1:{local}"
            assert_pages_served(base)
            for path in RECORD_READS:
                status, headers, raw = call(base + path)
                assert (status, json.loads(raw)) == (503, STORE_UNAVAILABLE), path
                assert "Retry-After" not in headers
            assert app.state.medicine_terms() is None
    finally:
        pool.close()


@pytest.mark.postgres
def test_postgres_backend_serves_the_health_page_and_record_extensions(
    tmp_path, local_store, monkeypatch
):
    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    local_store.write_profile(home)
    pool = local_store.pool().open()
    try:
        wait_for(lambda: pool.reason is None)
        app = create_app(home, config, owner=True, storage="postgres", pool=pool)
        with service(app) as local:
            monkeypatch.setattr(local_sync, "LOCAL_PORT", local)
            base = f"http://127.0.0.1:{local}"
            assert_pages_served(base)
            for path in (*HEALTH_READS, *RECORD_READS):
                status, headers, raw = call(base + path)
                assert status == 200, (path, raw)
                assert headers["Cache-Control"] == "no-store"
            assert request(base + "/v1/health/inventory?timezone=UTC")[1]["schema_version"] == 1
            # The start-up reload runs in the background over PostgreSQL.
            wait_for(lambda: app.state.medicine_terms() is not None)
            assert app.state.medicine_terms() == frozenset()
            status, created = owner_write(base + "/v1/medicines", "POST", SYNTHETIC_MEDICINE, local)
            assert status == 201 and created["name"] == "Example medicine A"
            assert app.state.medicine_terms() == frozenset({"Example medicine A"})
            assert owner_write(base + "/v1/journal", "POST", SYNTHETIC_NOTE, local)[0] == 201
            events = request(f"{base}/v1/timeline?timezone=UTC&{WINDOW}")[1]["events"]
            assert [(event["kind"], event["date"]) for event in events] == [
                ("journal", "2026-01-06"),
                ("medicine_start", "2026-01-05"),
            ]
            assert_inventory_blocks(base)
    finally:
        pool.close()
    assert local_store.rows("SELECT count(*) FROM health.medicine") == [(1,)]
    assert local_store.rows("SELECT count(*) FROM health.journal_entry") == [(1,)]
    for name in ("medicines.sqlite3", "journal.sqlite3"):
        assert not (home / name).exists(), name


# --------------------------------------------------------------------------- CAL-02
# Nutrition (NUT-08) and the calendar feed (CAL-01) are mounted on the owner app only (M8: no
# LAN calendar route), behind the owner checks, on both storage backends.

NUTRITION_PAGES = (
    ("/nutrition", "text/html", "nutrition_ui.html"),
    ("/nutrition.js", "text/javascript", "nutrition_ui.js"),
    ("/nutrition.css", "text/css", "nutrition_ui.css"),
)
NUTRITION_READS = (
    "/v1/nutrition/profile",
    "/v1/nutrition/targets?timezone=UTC",
    "/v1/nutrition/targets/history",
    "/v1/nutrition/bounds?timezone=UTC",
    "/v1/nutrition/plans?timezone=UTC",
    "/v1/nutrition/placement?timezone=UTC&week_start=2026-12-14",
)
FEED = "/v1/calendar/feed.ics?timezone=UTC"
API_DIRECTORY = Path(local_sync.__file__).resolve().parent


def assert_nutrition_pages_served(base):
    for path, media, name in NUTRITION_PAGES:
        status, headers, raw = call(base + path)
        assert status == 200 and headers.get_content_type() == media, path
        assert raw == (API_DIRECTORY / name).read_bytes(), path
        assert headers.get_all("Content-Security-Policy") == [local_sync.DEFAULT_CSP], path
        assert headers["Cache-Control"] == "no-store"
        assert headers["X-Frame-Options"] == "DENY"


def assert_feed_served(base):
    # A calendar app on this computer sends no Origin header: the GET is allowed.
    status, headers, raw = call(base + FEED)
    assert status == 200, raw
    assert headers.get_content_type() == "text/calendar"
    assert headers["Content-Disposition"] == 'attachment; filename="health-calendar.ics"'
    assert headers.get_all("Cache-Control") == ["no-store"]
    assert headers["Content-Security-Policy"] == local_sync.DEFAULT_CSP
    assert raw.startswith(b"BEGIN:VCALENDAR\r\n") and raw.endswith(b"END:VCALENDAR\r\n")
    return raw


def assert_owner_checks(base, port):
    for path in (*NUTRITION_READS, "/v1/nutrition/library", FEED):
        for headers in ({"Origin": "https://x.invalid"}, {"Sec-Fetch-Site": "cross-site"}):
            status, answered, _ = call(base + path, headers=headers)
            assert status == 403, (path, headers)
            assert answered["Cache-Control"] == "no-store"
    status, _, raw = call(base + FEED.replace("UTC", "Not/AZone"))
    assert status == 422 and b"Not/AZone" not in raw
    # CR-FIX-1 (L2): without a zone the feed is refused, never built in UTC.
    status, _, raw = call(base + "/v1/calendar/feed.ics")
    assert status == 422 and json.loads(raw) == {
        "detail": "Add ?timezone= with your IANA time zone, for example ?timezone=Europe/London"
    }
    body = {"profile": nutrition_profile(), "revision": 0}
    plain = {"Content-Type": "application/json"}
    profile_url = base + "/v1/nutrition/profile"
    # Writes need the dashboard's own Origin.
    assert call(profile_url, "PUT", json.dumps(body).encode(), headers=plain)[0] == 403
    assert owner_write(profile_url, "PUT", body, 1)[0] == 403
    assert owner_write(profile_url, "PUT", body, port)[0] != 403


def assert_receiver_has_no_nutrition_or_calendar(lan_base):
    for path in (
        *(page for page, _, _ in NUTRITION_PAGES),
        *NUTRITION_READS,
        "/v1/nutrition/library",
        FEED,
        "/v1/calendar/feed.ics",
    ):
        assert call(lan_base + path)[0] == 404, path
    raw = json.dumps({"profile": nutrition_profile(), "revision": 0}).encode()
    plain = {"Content-Type": "application/json"}
    assert call(lan_base + "/v1/nutrition/profile", "PUT", raw, headers=plain)[0] == 404


def test_owner_app_mounts_nutrition_and_the_calendar_feed_on_sqlite(tmp_path, monkeypatch):
    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    app = create_app(home, config, owner=True)
    with service(app) as local, service(create_app(home, config)) as lan:
        monkeypatch.setattr(local_sync, "LOCAL_PORT", local)
        base = f"http://127.0.0.1:{local}"
        assert_nutrition_pages_served(base)
        for path in NUTRITION_READS:
            status, headers, raw = call(base + path)
            assert status == 200, (path, raw)
            assert headers.get_all("Cache-Control") == ["no-store"], path
            assert headers["Content-Security-Policy"] == local_sync.DEFAULT_CSP
        # No research-ui.json, so no research home: the library is "not built".
        assert request(base + "/v1/nutrition/library")[1]["state"] == "not_built"
        assert request(base + "/v1/nutrition/profile")[1]["profile"] is None
        empty = assert_feed_served(base)
        assert b"BEGIN:VEVENT" not in empty
        assert_owner_checks(base, local)
        # The owner's save reached the planning store in the profile directory.
        saved = request(base + "/v1/nutrition/profile")[1]
        assert saved["revision"] == 1 and saved["profile"]["pattern"] == "omnivore"
        assert_feed_served(base)
        assert_receiver_has_no_nutrition_or_calendar(f"http://127.0.0.1:{lan}")
    assert isinstance(app.state.storage.planning, local_sync.PlanningStore)
    assert (home / "planning.sqlite3").is_file()


def test_a_planning_store_that_cannot_open_leaves_only_nutrition_and_the_calendar_at_503(
    tmp_path, monkeypatch
):
    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    # A directory where the database file belongs: the planning store cannot open it.
    (home / "planning.sqlite3").mkdir()
    app = create_app(home, config, owner=True)
    assert isinstance(app.state.storage.planning, local_sync.UnavailableStore)
    with service(app) as local:
        monkeypatch.setattr(local_sync, "LOCAL_PORT", local)
        base = f"http://127.0.0.1:{local}"
        assert_nutrition_pages_served(base)
        for path in (*NUTRITION_READS, FEED):
            status, headers, raw = call(base + path)
            assert (status, json.loads(raw)) == (503, STORE_UNAVAILABLE), path
            assert "Retry-After" not in headers
            assert headers.get_all("Cache-Control") == ["no-store"], path
        body = {"profile": nutrition_profile(), "revision": 0}
        assert owner_write(base + "/v1/nutrition/profile", "PUT", body, local) == (
            503,
            STORE_UNAVAILABLE,
        )
        # The library state does not read the planning store; the rest of the dashboard works.
        assert request(base + "/v1/nutrition/library")[0] == 200
        for path in ("/v1/sync/status", "/v1/clinical/status", "/v1/profile", "/v1/medicines"):
            assert call(base + path)[0] == 200, path


def test_postgres_mounts_nutrition_and_the_calendar_feed_behind_the_database_state(
    tmp_path, monkeypatch
):
    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    pool = unreachable_pool(home).open()
    try:
        app = create_app(home, config, owner=True, storage="postgres", pool=pool)
        with service(app) as local, service(create_app(home, config)) as lan:
            monkeypatch.setattr(local_sync, "LOCAL_PORT", local)
            base = f"http://127.0.0.1:{local}"
            assert_nutrition_pages_served(base)
            starting = {**UNAVAILABLE, "storage": "starting"}
            for path in (*NUTRITION_READS, FEED):
                status, headers, raw = call(base + path)
                assert (status, json.loads(raw)) == (503, starting), path
                assert headers["Retry-After"] == "5", path
                assert headers.get_all("Cache-Control") == ["no-store"], path
            body = {"profile": nutrition_profile(), "revision": 0}
            assert owner_write(base + "/v1/nutrition/profile", "PUT", body, local) == (
                503,
                starting,
            )
            assert call(base + FEED, headers={"Origin": "https://x.invalid"})[0] == 403
            assert_receiver_has_no_nutrition_or_calendar(f"http://127.0.0.1:{lan}")
    finally:
        pool.close()
    # Never a SQLite planning store beside the database.
    assert not (home / "planning.sqlite3").exists()


def test_a_postgres_planning_store_that_fails_to_build_leaves_only_its_routes_at_503(
    tmp_path, monkeypatch
):
    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)

    def broken(*_args, **_kwargs):
        raise ImportError("synthetic")

    monkeypatch.setattr(local_sync, "_postgres_planning", broken)
    pool = unreachable_pool(home).open()
    try:
        app = create_app(home, config, owner=True, storage="postgres", pool=pool)
        assert isinstance(app.state.storage.planning, local_sync.UnavailableStore)
        with service(app) as local:
            monkeypatch.setattr(local_sync, "LOCAL_PORT", local)
            base = f"http://127.0.0.1:{local}"
            assert_nutrition_pages_served(base)
            for path in ("/v1/nutrition/profile", "/v1/nutrition/targets?timezone=UTC"):
                status, headers, raw = call(base + path)
                assert (status, json.loads(raw)) == (503, STORE_UNAVAILABLE), path
                assert "Retry-After" not in headers
            # The feed reads the clinical store first, so it reports the database state.
            status, _, raw = call(base + FEED)
            assert (status, json.loads(raw)) == (503, {**UNAVAILABLE, "storage": "starting"})
    finally:
        pool.close()
    assert not (home / "planning.sqlite3").exists()


def write_research_ui(home, research_home=None, *, raw=None):
    storage = home / "storage"
    storage.mkdir(exist_ok=True)
    data = {
        "version": 1,
        "postgres": {"host": "127.0.0.1", "port": closed_port(), "database": "phi_research"},
    }
    if research_home is not None:
        data["research_home"] = str(research_home)
    text = raw if raw is not None else json.dumps(data)
    (storage / "research-ui.json").write_text(text, encoding="utf-8")


def test_the_food_library_comes_from_the_research_home_in_research_ui(
    tmp_path, monkeypatch, built  # noqa: F811 - the imported fixture
):
    summary, _ = built
    library_path = Path(summary["path"])
    research_home = library_path.parent.parent
    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    opened = []
    real_open = local_sync.FoodLibrary.open

    def counting_open(path):
        opened.append(Path(path).name)
        return real_open(path)

    monkeypatch.setattr(local_sync.FoodLibrary, "open", staticmethod(counting_open))
    with service(create_app(home, config, owner=True)) as local:
        monkeypatch.setattr(local_sync, "LOCAL_PORT", local)
        library_url = f"http://127.0.0.1:{local}/v1/nutrition/library"
        groups_url = f"http://127.0.0.1:{local}/v1/nutrition/food-groups"
        assert request(library_url)[1]["state"] == "not_built"
        # A research-ui.json without a research home: still not built.
        write_research_ui(home)
        assert request(library_url)[1]["state"] == "not_built"
        write_research_ui(home, research_home)
        answer = request(library_url)[1]
        assert answer["state"] == "ready" and answer["sources"], answer
        assert request(groups_url)[0] == 200
        assert request(library_url)[1]["state"] == "ready"
        # The build is opened (and its SHA-256 checked) once, not on every request.
        assert opened == [library_path.name]
        # An invalid research-ui.json: "unavailable", never a 500.
        write_research_ui(home, raw="{")
        assert request(library_url)[1]["state"] == "unavailable"
        assert request(groups_url)[1] == {
            "state": "unavailable",
            "detail": request(library_url)[1]["detail"],
            "groups": [],
        }
        # A newer build that fails its check on open is "unavailable", and is hashed once.
        write_research_ui(home, research_home)
        damaged = library_path.with_name("foods-20991231T000000Z.sqlite3")
        damaged.write_bytes(b"synthetic damaged build")
        damaged.with_name(damaged.name + ".sha256").write_text(
            f"{'0' * 64}  {damaged.name}\n", encoding="ascii"
        )
        assert request(library_url)[1]["state"] == "unavailable"
        assert request(library_url)[1]["state"] == "unavailable"
        assert opened == [library_path.name, damaged.name]


@pytest.mark.postgres
def test_postgres_backend_serves_nutrition_and_the_calendar_feed(
    tmp_path, local_store, monkeypatch
):
    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    local_store.write_profile(home)
    pool = local_store.pool().open()
    try:
        wait_for(lambda: pool.reason is None)
        app = create_app(home, config, owner=True, storage="postgres", pool=pool)
        with service(app) as local:
            monkeypatch.setattr(local_sync, "LOCAL_PORT", local)
            base = f"http://127.0.0.1:{local}"
            assert_nutrition_pages_served(base)
            for path in NUTRITION_READS:
                status, headers, raw = call(base + path)
                assert status == 200, (path, raw)
                assert headers.get_all("Cache-Control") == ["no-store"], path
            assert request(base + "/v1/nutrition/library")[1]["state"] == "not_built"
            assert_feed_served(base)
            assert_owner_checks(base, local)
            saved = request(base + "/v1/nutrition/profile")[1]
            assert saved["revision"] == 1 and saved["profile"]["pattern"] == "omnivore"
            assert_feed_served(base)
    finally:
        pool.close()
    assert local_store.rows("SELECT count(*) FROM health.nutrition_profile") == [(1,)]
    assert not (home / "planning.sqlite3").exists()


# --------------------------------------------------------------------------- CONT-05 trust


def _container_rule(service, **values):
    """A container-mode peer rule with a synthetic routing table (gateway 172.29.31.1)."""
    import struct

    from api.platform import trust

    gateway = format(struct.unpack("<L", socket.inet_aton("172.29.31.1"))[0], "08X")
    table = (
        f"Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\n"
        f"eth0\t00000000\t{gateway}\t0003\t0\t0\t0\t00000000\n"
    )
    environ = {"PHI_RUNTIME": "container", **values}
    return trust.container_rule(service, environ=environ, read_routes=lambda: table)


def _client(app, peer, base="http://127.0.0.1:3110"):
    from starlette.testclient import TestClient

    return TestClient(app, base_url=base, client=(peer, 50000))


def test_host_mode_builds_todays_peer_rule_and_a_bare_owner_only_stays_loopback(tmp_path):
    from fastapi import Depends, FastAPI

    from api.owner_request import owner_only

    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    assert create_app(home, config, owner=True).state.peer_rule.kind == "loopback"
    receiver = create_app(home, config)
    assert receiver.state.peer_rule.kind == "network"
    assert receiver.state.uploads_paused is False
    # Host mode has no /healthz: a loopback request reaches the router and finds nothing.
    assert (
        _client(create_app(home, config, owner=True), "127.0.0.1").get("/healthz").status_code
        == 404
    )
    bare = FastAPI()
    bare.add_api_route("/v1/x", lambda: {"ok": 1}, dependencies=[Depends(owner_only)])
    assert _client(bare, "127.0.0.1").get("/v1/x").status_code == 200
    assert _client(bare, "172.29.31.1").get("/v1/x").status_code == 403


def test_container_mode_without_a_valid_edge_configuration_refuses_to_build(tmp_path, monkeypatch):
    from api.platform import trust

    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    monkeypatch.setenv("PHI_RUNTIME", "container")
    monkeypatch.delenv("PHI_EDGE_DASHBOARD_SUBNET", raising=False)
    with pytest.raises(trust.TrustError, match="trusted_peer_invalid"):
        create_app(home, config, owner=True)
    with pytest.raises(ValueError):  # a rule of the other service is a programming error
        create_app(home, config, owner=True, peer_rule=trust.host_rule("receiver", "10.0.0.0/8"))


def test_container_dashboard_trusts_the_edge_gateway_and_answers_healthz_on_loopback(tmp_path):
    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    app = create_app(
        home,
        config,
        owner=True,
        peer_rule=_container_rule("dashboard", PHI_EDGE_DASHBOARD_SUBNET="172.29.31.0/29"),
    )
    owner = _client(app, "172.29.31.1")
    status = owner.get("/v1/sync/status")
    assert status.status_code == 200 and status.json()["upload_url"]
    assert owner.get("/v1/profile").status_code == 200  # owner_only uses the same rule
    assert owner.get("/").status_code == 200
    assert owner.get("/healthz").status_code == 404  # health is for the container itself
    # Host stays 127.0.0.1: never a service name (L6).
    for host in ("dashboard:3110", "postgres", "localhost:3110"):
        assert owner.get("/v1/sync/status", headers={"Host": host}).status_code == 400, host

    local = _client(app, "127.0.0.1")
    health = local.get("/healthz")
    assert (health.status_code, health.json()) == (200, {"ok": True})
    assert health.headers["Cache-Control"] == "no-store"
    assert local.post("/healthz").status_code == 403
    for path in ("/", "/v1/sync/status", "/v1/profile", "/sync-ca.cer"):
        assert local.get(path).status_code == 403, path
    other = _client(app, "172.29.31.3")
    assert other.get("/v1/sync/status").json() == {"detail": "Dashboard requires this computer"}
    assert other.get("/healthz").status_code == 403


def test_container_dashboard_origin_follows_the_public_port(tmp_path):
    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    app = create_app(
        home,
        config,
        owner=True,
        peer_rule=_container_rule(
            "dashboard", PHI_EDGE_DASHBOARD_SUBNET="172.29.31.0/29", PHI_PUBLIC_PORT="54321"
        ),
    )
    owner = _client(app, "172.29.31.1", base="http://127.0.0.1:54321")
    fields = {"name": "Synthetic owner"}
    good = {"Origin": "http://127.0.0.1:54321"}
    assert owner.put("/v1/profile", json=fields, headers=good).status_code != 403
    for origin in ("http://127.0.0.1:3110", "http://dashboard:54321", "https://x.invalid"):
        response = owner.put("/v1/profile", json=fields, headers={"Origin": origin})
        assert response.status_code == 403, origin
    assert owner.get("/v1/sync/status", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403


def test_container_receiver_accepts_the_relay_only_and_pauses_without_reading(tmp_path):
    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    token = (home / "upload-token").read_text().strip()
    app = create_app(
        home,
        config,
        peer_rule=_container_rule(
            "receiver", PHI_RELAY_SUBNET="172.29.31.16/29", PHI_TRUSTED_PEERS="172.29.31.18"
        ),
    )
    base = "http://127.0.0.1:8743"
    relay = _client(app, "172.29.31.18", base)
    auth = {"Authorization": "Bearer " + token}
    payload = {"data": {"metrics": []}}
    assert relay.post(ROUTE, json=payload, headers=auth).status_code == 200
    assert relay.post(ROUTE, json=payload).status_code == 401
    for peer in ("172.29.31.19", "172.29.31.17", "127.0.0.1", "192.168.1.20"):
        stray = _client(app, peer, base)
        assert stray.post(ROUTE, json=payload, headers=auth).status_code == 403, peer
        assert stray.get("/unknown").status_code == 403, peer
    health = _client(app, "127.0.0.1", base).get("/healthz")
    assert (health.status_code, health.json()) == (200, {"ok": True})
    # The Host check keeps the profile's LAN address, never a service name.
    assert (
        relay.post(ROUTE, json=payload, headers={**auth, "Host": "receiver:8743"}).status_code
        == 400
    )

    app.state.uploads_paused = True
    paused = relay.post(ROUTE, content=b"not json at all", headers=auth)
    assert paused.status_code == 503 and paused.headers["Retry-After"] == "300"
    assert paused.json() == {"detail": "Uploads are paused"}
    assert relay.post(APPLE_DAILY_EXPORT_ROUTE, json=payload, headers=auth).status_code == 503
    assert relay.post(ROUTE, json=payload).status_code == 401  # the token is still checked first
    app.state.uploads_paused = False
    assert relay.post(ROUTE, json=payload, headers=auth).status_code == 200


def test_host_receiver_pause_answers_503_and_keeps_the_network_check(tmp_path):
    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    token = (home / "upload-token").read_text().strip()
    app = create_app(home, config)
    auth = {"Authorization": "Bearer " + token}
    inside = _client(app, "127.0.0.1", "http://127.0.0.1:8743")
    assert inside.get("/healthz").status_code == 404  # no health route in host mode
    app.state.uploads_paused = True
    response = inside.post(ROUTE, json={"data": {}}, headers=auth)
    assert response.status_code == 503 and response.headers["Retry-After"] == "300"
    outside = _client(app, "10.1.2.3", "http://127.0.0.1:8743")
    assert outside.post(ROUTE, json={"data": {}}, headers=auth).json() == {
        "detail": "Upload requires the configured local network"
    }


def test_host_dashboard_serves_the_system_page_and_answers_container_only(tmp_path):
    # CONT-09: the page is served on the host too; its API is container mode only.
    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    owner = _client(create_app(home, config, owner=True), "127.0.0.1")
    for path, media in (
        ("/system", "text/html"),
        ("/system.js", "text/javascript"),
        ("/system.css", "text/css"),
    ):
        response = owner.get(path)
        assert response.status_code == 200, path
        assert response.headers["content-type"].startswith(media), path
        assert response.headers["Cache-Control"] == "no-store"
    origin = {"Origin": "http://127.0.0.1:3110", "Sec-Fetch-Site": "same-origin"}
    for method, path in (
        ("GET", "/v1/system/overview"),
        ("GET", "/v1/system/secrets"),
        ("POST", "/v1/system/setup/recovery-key/handoff"),
        ("POST", "/v1/system/receiver/token/reveal"),
    ):
        response = owner.request(method, path, headers=origin, json={})
        assert (response.status_code, response.json()) == (404, {"code": "container_only"})
        assert response.headers["Cache-Control"] == "no-store"
    # The upload token never leaves through the System API on the host.
    token = (home / "upload-token").read_text().strip()
    assert token not in owner.post("/v1/system/receiver/token/reveal", headers=origin).text
    # Ask me velocity needs the PostgreSQL health store; SQLite answers a fixed 503.
    velocity = owner.get("/v1/askme/velocity")
    assert (velocity.status_code, velocity.json()) == (503, {"askme": "askme_requires_postgresql"})
    assert _client(create_app(home, config), "127.0.0.1", "http://127.0.0.1:8743").get(
        "/system"
    ).status_code in (401, 403, 404)


def test_container_dashboard_mounts_the_system_api_behind_the_owner_checks(tmp_path):
    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    app = create_app(
        home,
        config,
        owner=True,
        peer_rule=_container_rule("dashboard", PHI_EDGE_DASHBOARD_SUBNET="172.29.31.0/29"),
    )
    owner = _client(app, "172.29.31.1")
    good = {"Origin": "http://127.0.0.1:3110", "Sec-Fetch-Site": "same-origin"}
    # The one-time reveals are POST only, with the exact Origin and a same-origin fetch.
    assert owner.get("/v1/system/setup/recovery-key/handoff").status_code == 405
    refused = owner.post(
        "/v1/system/receiver/token/reveal", headers={"Origin": "http://127.0.0.1:3110"}
    )
    assert (refused.status_code, refused.json()) == (403, {"code": "same_origin_required"})
    shown = owner.post("/v1/system/receiver/token/reveal", headers=good)
    assert shown.json() == {"token": (home / "upload-token").read_text().strip()}
    assert shown.headers["Cache-Control"] == "no-store"
    # The middleware refuses cross-site and foreign-origin requests before any route.
    for headers in ({"Sec-Fetch-Site": "cross-site"}, {"Origin": "http://evil.invalid"}):
        assert owner.get("/v1/system/overview", headers=headers).status_code == 403
    assert _client(app, "172.29.31.3").get("/v1/system/overview").status_code == 403
    # Without phi_ops credentials (no container here) the overview is a fixed 503.
    overview = owner.get("/v1/system/overview")
    assert (overview.status_code, overview.json()) == (503, {"code": "ops_unavailable"})
    # The key volumes are absent here: every secret is listed as not set, never a value.
    listing = owner.get("/v1/system/secrets").json()["secrets"]
    assert [item["set"] for item in listing] == [False] * 4
    assert all(item["label"] is None for item in listing)


# --------------------------------------------------------------------------- ASKME-13-FIX M5


def test_askme_zone_uses_phi_tz_and_otherwise_the_system_zone(monkeypatch):
    monkeypatch.setenv("PHI_TZ", "America/Sao_Paulo")
    assert local_sync._askme_zone() == ZoneInfo("America/Sao_Paulo")
    monkeypatch.delenv("PHI_TZ")
    system = ZoneInfo("Asia/Tokyo")
    monkeypatch.setattr(local_sync, "_system_zone", lambda: system)
    assert local_sync._askme_zone() is system
    monkeypatch.setenv("PHI_TZ", "Replace/With_Your_IANA_Zone")  # the example's placeholder
    assert local_sync._askme_zone() is system


def test_system_zone_reads_tz_then_the_localtime_link_then_the_offset(tmp_path):
    missing = tmp_path / "no-localtime"
    assert local_sync._system_zone({"TZ": "Europe/London"}, missing) == ZoneInfo("Europe/London")
    assert local_sync._system_zone({"TZ": ":Europe/London"}, missing) == ZoneInfo("Europe/London")
    link = tmp_path / "usr" / "share" / "zoneinfo" / "America" / "Sao_Paulo"
    link.parent.mkdir(parents=True)
    link.write_bytes(b"")
    assert local_sync._system_zone({"TZ": "Not/AZone"}, link) == ZoneInfo("America/Sao_Paulo")

    class Local:
        def __init__(self, hours, minutes=0):
            self.offset = timedelta(hours=hours, minutes=minutes)

        def astimezone(self):
            return datetime(2026, 12, 12, 12, tzinfo=timezone(self.offset))

    def zone(hours, minutes=0):
        return local_sync._system_zone({}, missing, now=lambda: Local(hours, minutes))

    # POSIX signs: three hours behind UTC is Etc/GMT+3.
    assert zone(-3) == ZoneInfo("Etc/GMT+3")
    assert zone(9) == ZoneInfo("Etc/GMT-9")
    assert zone(0) == ZoneInfo("UTC")
    noon = datetime(2026, 12, 12, 15, tzinfo=UTC)
    assert noon.astimezone(zone(-3)).hour == 12
    assert zone(5, 30) == ZoneInfo("UTC")  # no whole-hour Etc zone: the one UTC case
