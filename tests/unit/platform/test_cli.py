"""CONT-09: ``python -m api.platform.cli secret set <name>`` (CONTAINER_PLATFORM.md 4.10 L7).

One line on stdin, never argv; one result code per output line; the value is never echoed.
Synthetic keys and an injected ``GET /api/v1/key`` transport only.
"""

from __future__ import annotations

import io
import os
import stat

import pytest
from test_secrets_api import EMPTY, UNLIMITED, Transport, key_response, roots

from api.platform import cli, secrets_api

VALUE = "sk-or-v1-" + "SyntheticCliCanary" + "7" * 24


class NoStdin(io.BytesIO):
    def read(self, *_args):  # pragma: no cover - failing here is the assertion
        raise AssertionError("stdin must not be read")


def run_secret(tmp_path, argv, data=b"", transport=None, records=None, files=None):
    out = io.StringIO()
    files = files or secrets_api.SecretFiles(roots(tmp_path))
    checker = secrets_api.KeyChecker(
        files, transport=transport or Transport(UNLIMITED), sleep=lambda _s: None
    )
    stdin = data if isinstance(data, io.BytesIO) else io.BytesIO(data)
    code = cli.run(
        argv, out=out, stdin=stdin, secret_files=files, key_checker=checker,
        record_secret=(records.append if records is not None else lambda _spec: None),
    )  # fmt: skip
    return code, out.getvalue(), files


def test_secret_set_stores_one_stdin_line_and_reports_verified(tmp_path):
    records = []
    code, text, files = run_secret(
        tmp_path, ["secret", "set", "openrouter-job"], VALUE.encode() + b"\r\n", records=records
    )
    assert (code, text.splitlines()) == (0, ["stored", "verified"])
    path = files.path(secrets_api.lookup("openrouter-job"))
    assert path.read_text() == VALUE + "\n"  # CRLF stripped, one LF written
    assert path.parent.name == "openrouter-job-key"
    assert path.parent.parent.name == secrets_api.JOB_KEYS
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == secrets_api.KEY_MODE
    assert [spec.name for spec in records] == ["openrouter-job"]
    assert VALUE not in text


def test_secret_set_accepts_the_key_file_name_and_a_bare_line(tmp_path):
    code, text, files = run_secret(
        tmp_path, ["secret", "set", "openrouter-ask-key"], VALUE.encode()
    )
    assert (code, text.splitlines()) == (0, ["stored", "verified"])
    assert files.path(secrets_api.lookup("openrouter-ask")).read_text() == VALUE + "\n"


def test_secret_set_refuses_a_value_on_the_command_line_without_reading_stdin(tmp_path):
    code, text, files = run_secret(tmp_path, ["secret", "set", "openrouter-job", VALUE], NoStdin())
    assert (code, text.splitlines()) == (3, ["argv_value_refused"])
    assert VALUE not in text
    assert files.stamp(secrets_api.lookup("openrouter-job")) is None


@pytest.mark.parametrize(
    ("argv", "data", "expected"),
    [
        (["secret", "set", "openrouter-job"], b"", "empty"),
        (["secret", "set", "openrouter-job"], b"\r\n", "empty"),
        (["secret", "set", "openrouter-job"], b"x" * 300 + b"\n", "too_long"),
        (["secret", "set", "openrouter-job"], b"y" * 5000, "too_long"),
        (["secret", "set", "openrouter-job"], b"sk-or-v1-short\n", "invalid_format"),
        (["secret", "set", "openrouter-job"], VALUE.encode() + b"\nmore\n", "multiple_lines"),
        (["secret", "set", "store-key"], VALUE.encode(), "unknown_secret"),
        (["secret", "set"], VALUE.encode(), "usage"),
        (["secret", "get", "openrouter-job"], VALUE.encode(), "usage"),
    ],
)
def test_secret_set_refusals_print_one_code(tmp_path, argv, data, expected):
    code, text, _files = run_secret(tmp_path, argv, data)
    assert (code, text.splitlines()) == (3, [expected])
    assert VALUE not in text


@pytest.mark.parametrize(
    ("response", "result"),
    [
        (key_response({}, 401), "unauthorised"),
        (key_response({}, 403), "unauthorised"),
        (EMPTY, "no_credit"),
        (OSError("no route"), "unreachable"),
        (key_response({}, 500), "unreachable"),
    ],
)
def test_secret_set_reports_the_key_check_and_keeps_the_stored_key(tmp_path, response, result):
    code, text, files = run_secret(
        tmp_path, ["secret", "set", "openrouter-askme"], VALUE.encode() + b"\n",
        transport=Transport(response),
    )  # fmt: skip
    assert (code, text.splitlines()) == (2, ["stored", result])
    assert files.stamp(secrets_api.lookup("openrouter-askme")) is not None


def test_secret_set_without_the_key_volume_exits_4(tmp_path):
    files = secrets_api.SecretFiles({secrets_api.JOB_KEYS: tmp_path / "missing"})
    code, text, _ = run_secret(
        tmp_path, ["secret", "set", "openrouter-job"], VALUE.encode(), files=files
    )
    assert (code, text.splitlines()) == (4, ["store_unavailable"])


def test_secret_set_status_row_failure_does_not_change_the_outcome(tmp_path):
    def broken(_spec):
        raise OSError("phi_ops down")

    out = io.StringIO()
    files = secrets_api.SecretFiles(roots(tmp_path))
    checker = secrets_api.KeyChecker(files, transport=Transport(UNLIMITED), sleep=lambda _s: None)
    code = cli.run(
        ["secret", "set", "openrouter-lab"], out=out, stdin=io.BytesIO(VALUE.encode()),
        secret_files=files, key_checker=checker, record_secret=broken,
    )  # fmt: skip
    assert (code, out.getvalue().splitlines()) == (0, ["stored", "verified"])


def test_secret_set_does_not_touch_the_job_commands(tmp_path):
    # The worker commands still parse as before: `secret` is intercepted before argparse.
    out = io.StringIO()
    code = cli.run(["status"], out=out, environ={}, registry=None, connect=lambda: None)
    assert code == cli.EXIT_REFUSED and "role_unknown" in out.getvalue()
