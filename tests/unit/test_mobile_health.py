"""Synthetic coverage for the native app API and its credential boundaries."""

import json
import secrets
import ssl
from datetime import UTC, datetime, timedelta
from functools import partial

import pytest
from test_local_sync import request, service

from api.apple_daily_totals import APPLE_DAILY_EXPORT_ROUTE
from api.apple_export_http import APPLE_EXPORT_ROUTE
from api.local_sync import create_profile
from api.mobile_health import MOBILE_OVERVIEW_ROUTE, MOBILE_READ_FILENAME, create_mobile_app
from api.sync_store import SyncStore


@pytest.fixture
def mounts(tmp_path):
    data_dir = tmp_path / "data"
    secrets_dir = tmp_path / "secrets"
    data_dir.mkdir()
    secrets_dir.mkdir()
    (secrets_dir / "store-key").write_bytes(secrets.token_bytes(32))
    return data_dir, secrets_dir


def create_token(secrets_dir, name):
    token = secrets.token_urlsafe(36)
    (secrets_dir / name).write_text(token + "\n", encoding="ascii")
    return token


def test_missing_invalid_or_duplicate_credentials_fail_before_store_creation(mounts):
    data_dir, secrets_dir = mounts
    read_path = secrets_dir / MOBILE_READ_FILENAME
    with pytest.raises(ValueError, match="mobile read token file is required"):
        create_mobile_app(data_dir=data_dir, secrets_dir=secrets_dir)
    read_path.write_bytes(b"")
    with pytest.raises(ValueError, match="high-entropy URL-safe"):
        create_mobile_app(data_dir=data_dir, secrets_dir=secrets_dir)
    token = create_token(secrets_dir, MOBILE_READ_FILENAME)
    (secrets_dir / "upload-token").write_text(token, encoding="ascii")
    with pytest.raises(ValueError, match="distinct tokens"):
        create_mobile_app(data_dir=data_dir, secrets_dir=secrets_dir)
    create_token(secrets_dir, "upload-token")
    (secrets_dir / "store-key").write_bytes(b"short fixture")
    with pytest.raises(ValueError, match="exactly 32 binary bytes"):
        create_mobile_app(data_dir=data_dir, secrets_dir=secrets_dir)
    assert not (data_dir / "records.sqlite3").exists()


def test_read_only_config_and_empty_overview(mounts, monkeypatch):
    data_dir, secrets_dir = mounts
    token = create_token(secrets_dir, MOBILE_READ_FILENAME)
    monkeypatch.setenv("PHI_MOBILE_DATA_DIR", str(data_dir))
    monkeypatch.setenv("PHI_MOBILE_SECRET_DIR", str(secrets_dir))
    with service(create_mobile_app()) as port:
        base = f"http://127.0.0.1:{port}"
        url = base + MOBILE_OVERVIEW_ROUTE
        assert request(base + "/healthz")[:2] == (200, {"status": "ok"})
        assert request(base + APPLE_EXPORT_ROUTE, token, b"{}")[0] == 404
        assert request(url + "?timezone=Invalid/Timezone", token)[0] == 422
        assert request(url + "?timezone=America", token)[0] == 422
        assert request(base + APPLE_DAILY_EXPORT_ROUTE, token, b"{}")[0] == 404
        assert request(url + "?timezone=Invalid/Timezone")[0] == 401
        status, result, headers = request(url + "?timezone=Australia/Sydney", token)
        assert status == 200 and headers["Cache-Control"] == "no-store"
        assert result["schema_version"] == 1 and result["last_upload"] is None
        assert result["latest"] == {} and result["workout_count"] == 0
        assert result["body"] == {"weight_kg": None, "height_m": None, "bmi": None}
        assert len(result["trend"]) == 7
        assert all(
            day["steps"] is day["sleep_hours"] is day["active_energy_kcal"] is None
            for day in result["trend"]
        )


def test_upload_and_read_scopes_do_not_cross_and_overview_is_minimized(mounts):
    data_dir, secrets_dir = mounts
    read_token = create_token(secrets_dir, MOBILE_READ_FILENAME)
    upload_token = create_token(secrets_dir, "upload-token")
    owner_token = create_token(secrets_dir, "owner-token")
    app = create_mobile_app(data_dir=data_dir, secrets_dir=secrets_dir)
    synthetic_sample = {
        "date": "2026-01-01 08:00:00 +0000",
        "qty": 66,
        "source": "Synthetic Watch",
    }
    raw = json.dumps(
        {
            "data": {
                "metrics": [
                    {"name": "heart_rate", "units": "bpm", "data": [synthetic_sample]},
                    {"name": "mindful_minutes", "units": "min", "data": [synthetic_sample]},
                ],
                "workouts": [
                    {
                        "id": "synthetic-workout",
                        "name": "Running",
                        "duration": 1800,
                        "start": "2026-01-01 08:00:00 +0000",
                        "end": "2026-01-01 08:30:00 +0000",
                        "route": [{"synthetic": True}],
                    }
                ],
            }
        }
    ).encode()
    tls_dir = data_dir.parent / "tls"
    create_profile(tls_dir, "127.0.0.1/32", 8743)
    ca_pem = ssl.DER_cert_to_PEM_cert((tls_dir / "sync-ca.cer").read_bytes())
    call = partial(request, context=ssl.create_default_context(cadata=ca_pem))
    with service(
        app,
        ssl_keyfile=str(tls_dir / "server-key.pem"),
        ssl_certfile=str(tls_dir / "server.pem"),
    ) as port:
        base = f"https://127.0.0.1:{port}"
        upload_url = base + APPLE_EXPORT_ROUTE
        overview_url = base + MOBILE_OVERVIEW_ROUTE
        assert call(overview_url)[0] == 401
        for token in (upload_token, owner_token):
            assert call(overview_url, token)[0] == 401
        for token in (read_token, owner_token):
            assert call(upload_url, token, raw)[0] == 401
        headers = {"Origin": "https://example.invalid"}
        assert call(overview_url, read_token, headers=headers)[0] == 403
        assert call(upload_url, upload_token, raw, media="text/plain")[0] == 415
        assert call(upload_url, upload_token, b"{}")[0] == 422
        counted = {"received": 3, "projected": 3, "unprojected": 0}
        assert call(upload_url, upload_token, raw)[:2] == (200, {**counted, "stored": 3})
        assert call(upload_url, upload_token, raw)[:2] == (200, {**counted, "stored": 0})
        status, body, headers = call(overview_url, read_token)
        assert status == 200 and headers["Cache-Control"] == "no-store"
        assert set(body) == {"schema_version", "last_upload", "trend", "latest", "body", "workout_count"}
        assert body["last_upload"] and body["workout_count"] == 1
        assert body["latest"] == {
            "heart_rate": {"start": "2026-01-01T08:00:00+00:00", "value": 66, "unit": "bpm"}
        }
        for path in ("/", "/openapi.json", "/v1/sync/details", "/v1/clinical/status", "/profile"):
            assert call(base + path, read_token)[0] == 404


@pytest.mark.parametrize("has_verifier", [False, True])
def test_store_with_wrong_key_fails_startup_before_upload(mounts, has_verifier):
    data_dir, secrets_dir = mounts
    create_token(secrets_dir, MOBILE_READ_FILENAME)
    create_token(secrets_dir, "upload-token")
    key_path = secrets_dir / "store-key"
    store = SyncStore(data_dir, root_key=key_path.read_bytes())
    store.initialize(verify_key=has_verifier)
    store.save(
        "apple",
        [
            {
                "kind": "metric",
                "name": "heart_rate",
                "unit": "bpm",
                "value": 66,
                "start": "2026-01-01T08:00:00+00:00",
            }
        ],
    )
    before = store.path.read_bytes()
    key_path.write_bytes(secrets.token_bytes(32))
    with pytest.raises(ValueError, match="store key does not match the data directory"):
        create_mobile_app(data_dir=data_dir, secrets_dir=secrets_dir)
    assert store.path.read_bytes() == before


def test_mobile_trend_omits_ambiguous_point_totals_without_changing_legacy_totals(mounts):
    data_dir, secrets_dir = mounts
    token = create_token(secrets_dir, MOBILE_READ_FILENAME)
    store = SyncStore(data_dir, root_key=(secrets_dir / "store-key").read_bytes())
    store.initialize()
    date = (datetime.now(UTC) - timedelta(days=1)).date().isoformat()
    record = {"kind": "metric", "name": "step_count", "unit": "count", "source": "Synthetic Watch"}
    store.save(
        "apple",
        [
            {**record, "start": f"{date}T00:00:00+00:00", "value": 123},
            {**record, "start": f"{date}T03:00:00+00:00", "value": 18},
            {
                "kind": "metric",
                "name": "active_energy",
                "unit": "kcal",
                "start": f"{date}T00:00:00+00:00",
                "value": 23,
            },
        ],
    )
    legacy_day = next(item for item in store.status()["trend"] if item["day"] == date)
    assert legacy_day["steps"] == 141
    with service(create_mobile_app(data_dir=data_dir, secrets_dir=secrets_dir)) as port:
        status, result, _ = request(f"http://127.0.0.1:{port}{MOBILE_OVERVIEW_ROUTE}", token)
    mobile_day = next(item for item in result["trend"] if item["day"] == date)
    assert status == 200
    assert mobile_day["steps"] is None
    assert mobile_day["active_energy_kcal"] == 23


def test_daily_route_labels_completed_days_and_refuses_a_partial_total_for_today(mounts):
    data_dir, secrets_dir = mounts
    read_token = create_token(secrets_dir, MOBILE_READ_FILENAME)
    upload_token = create_token(secrets_dir, "upload-token")
    today = datetime.now(UTC).date()
    completed = (today - timedelta(days=2)).isoformat()

    def export(day, steps):
        sample = {"date": f"{day} 00:00:00 +0000", "qty": steps}
        group = {"name": "step_count", "units": "count", "data": [sample]}
        return json.dumps({"data": {"metrics": [group]}}).encode()

    def steps_on(base, day):
        trend = request(base + MOBILE_OVERVIEW_ROUTE, read_token)[1]["trend"]
        return next(item["steps"] for item in trend if item["day"] == day)

    with service(create_mobile_app(data_dir=data_dir, secrets_dir=secrets_dir)) as port:
        base = f"http://127.0.0.1:{port}"
        daily = base + APPLE_DAILY_EXPORT_ROUTE
        assert request(daily, read_token, export(completed, 8000))[0] == 401
        status, result, _ = request(daily, upload_token, export(today.isoformat(), 1200))
        assert (status, result) == (422, {"detail": "Expected complete Apple Health daily totals"})
        assert steps_on(base, today.isoformat()) is None
        assert request(daily, upload_token, export(completed, 8000))[0] == 200
        assert steps_on(base, completed) == 8000
        # A later, larger total for the same day replaces the first instead of blanking it.
        assert request(daily, upload_token, export(completed, 9100))[0] == 200
        assert steps_on(base, completed) == 9100
