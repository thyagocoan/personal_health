"""CONT-08b: `index.QdrantClient` accepts the container constant `http://qdrant:6333` itself, and
only in container mode (CONTAINER_PLATFORM §4.11 M2). Host mode is unchanged.

Synthetic only: no socket is opened; every connection is a fake that records where it would go.
"""

from __future__ import annotations

import io
import json
from types import SimpleNamespace
from typing import ClassVar

import pytest

from api.research import config, index

CONTAINER = {"PHI_RUNTIME": "container", "HTTPS_PROXY": "http://egress-proxy:3128"}
KEY = index.QdrantKey("synthetic-qdrant-key-0123456789")


class FakeConnection:
    made: ClassVar[list[FakeConnection]] = []

    def __init__(self, host, port, *, timeout):
        self.target = (host, port)
        self.sent: list[tuple] = []
        FakeConnection.made.append(self)

    def request(self, method, path, body=None, headers=None):
        self.sent.append((method, path, dict(headers or {})))

    def getresponse(self):
        payload = json.dumps({"result": {"collections": []}}).encode()
        return SimpleNamespace(status=200, read=io.BytesIO(payload).read)

    def close(self):
        pass


@pytest.fixture(autouse=True)
def _fresh():
    FakeConnection.made = []


def test_the_constant_is_the_configuration_constant():
    assert index.CONTAINER_URL == config.CONTAINER_QDRANT_URL
    assert (index.CONTAINER_HOST, index.CONTAINER_PORT) == ("qdrant", 6333)


def test_container_mode_accepts_the_service_constant_and_dials_it():
    client = index.QdrantClient(
        "http://qdrant:6333", KEY, connection=FakeConnection, environ=CONTAINER
    )
    assert (client.host, client.port) == ("qdrant", 6333)
    assert index.list_collections(client) == []
    conn = FakeConnection.made[0]
    assert conn.target == ("qdrant", 6333)
    assert conn.sent[0][:2] == ("GET", "/collections")
    assert conn.sent[0][2]["api-key"] == KEY.header()
    assert "synthetic-qdrant-key" not in repr(client)
    # A trailing slash is the same URL; loopback still works in container mode.
    assert index.QdrantClient("http://qdrant:6333/", KEY, environ=CONTAINER).host == "qdrant"
    assert index.QdrantClient("http://127.0.0.1:6343", KEY, environ=CONTAINER).port == 6343


def test_host_mode_still_refuses_the_service_name():
    for environ in ({}, {"PHI_RUNTIME": "host"}, {"HTTPS_PROXY": "http://egress-proxy:3128"}):
        with pytest.raises(index.QdrantError) as caught:
            index.QdrantClient("http://qdrant:6333", KEY, environ=environ)
        assert caught.value.code == "url-invalid"
    # Loopback is unchanged on the host.
    client = index.QdrantClient("http://127.0.0.1:6343", KEY, environ={})
    assert (client.host, client.port) == ("127.0.0.1", 6343)
    assert repr(client) == "QdrantClient(port=6343, keyed=True)"


@pytest.mark.parametrize(
    "url",
    [
        "http://qdrant:6334",
        "http://qdrant",
        "https://qdrant:6333",
        "http://qdrant:6333/collections",
        "http://qdrant:6333?x=1",
        "http://user@qdrant:6333",
        "http://QDRANT:6333",
        "http://qdrant.example:6333",
        "http://postgres:6333",
        "http://10.0.0.5:6333",
        "http://example.org:6333",
    ],
)
def test_container_mode_accepts_nothing_else_that_is_not_loopback(url):
    with pytest.raises(index.QdrantError) as caught:
        index.QdrantClient(url, KEY, environ=CONTAINER)
    assert caught.value.code == "url-invalid"


def test_the_default_environment_decides(monkeypatch):
    monkeypatch.delenv("PHI_RUNTIME", raising=False)
    with pytest.raises(index.QdrantError):
        index.QdrantClient("http://qdrant:6333", KEY)
    monkeypatch.setenv("PHI_RUNTIME", "container")
    assert index.QdrantClient("http://qdrant:6333", KEY).host == "qdrant"


def test_the_job_builds_the_real_client_for_the_container_constant(tmp_path, monkeypatch):
    from api.research import job

    for name, value in CONTAINER.items():
        monkeypatch.setenv(name, value)
    layout = config.ContainerLayout(
        home=tmp_path / "home", ui_config=tmp_path / "ui", job_secrets=tmp_path / "s",
        job_keys=tmp_path / "k",
    )  # fmt: skip
    layout.home.mkdir()
    layout.job_secrets.mkdir()
    cfg = config.load_container(environ=CONTAINER, layout=layout, checkout=tmp_path / "checkout")
    run = job.Job(cfg, job.Deps())
    # The key is read when the job needs Qdrant: missing is the job's own refusal.
    with pytest.raises(job.JobError) as caught:
        run._qdrant()
    assert caught.value.code == "qdrant-key-missing"
    (layout.job_secrets / "qdrant-api-key").write_text(KEY.header() + "\n", "utf-8")
    client = run._qdrant()
    assert type(client) is index.QdrantClient
    assert (client.host, client.port) == ("qdrant", 6333)
