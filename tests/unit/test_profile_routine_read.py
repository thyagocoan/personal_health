"""GET /v1/profile/routine: the weekly routine read route (TRAINING-14 QA d). Synthetic only."""

import json

from test_goal_planning import ROUTINE, app_for
from test_personal_clinical import request

from api.local_sync import create_app, create_profile
from api.personal_profile import ProfileStore

ROUTE = "/v1/profile/routine"


def test_a_never_saved_profile_reads_no_routine_with_a_200(tmp_path):
    app = app_for(tmp_path)
    status, _, body = request(app, "GET", ROUTE, origin=None)
    assert status == 200 and json.loads(body) == {"routine": None}
    # Reading writes nothing.
    assert ProfileStore(tmp_path).get() is None


def test_the_saved_routine_is_read_back(tmp_path):
    app = app_for(tmp_path)
    assert request(app, "PUT", ROUTE, data={"routine": ROUTINE})[0] == 200
    status, _, body = request(app, "GET", ROUTE, origin=None)
    assert status == 200 and json.loads(body) == {"routine": ROUTINE}
    assert request(app, "PUT", ROUTE, data={"routine": None})[0] == 200
    assert json.loads(request(app, "GET", ROUTE, origin=None)[2]) == {"routine": None}


def test_the_read_route_is_owner_only(tmp_path):
    app = app_for(tmp_path)
    for overrides in (
        {"peer": "192.0.2.10"},
        {"origin": "https://foreign.example.invalid"},
        {"headers": {"host": "foreign.example.invalid"}},
        {"origin": None, "headers": {"sec-fetch-site": "cross-site"}},
    ):
        assert request(app, "GET", ROUTE, **overrides)[0] == 403


def test_the_owner_dashboard_answers_the_profile_probe_with_a_200(tmp_path):
    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    owner = create_app(home, config, owner=True)
    status, _, body = request(owner, "GET", ROUTE, origin=None)
    assert status == 200 and json.loads(body) == {"routine": None}
    receiver = create_app(home, config)
    assert request(receiver, "GET", ROUTE, origin=None, headers={"host": "127.0.0.1"})[0] == 404
