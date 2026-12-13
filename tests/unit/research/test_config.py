"""ASKME-08: the `askme` section of research-ui.json (C8 switches and their revision)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from api.research import config

BASE = {
    "version": 1,
    "data_class": "test",
    "postgres": {"host": "127.0.0.1", "port": 55432, "database": "phi_test_research"},
}


def parse(tmp_path: Path, **sections) -> config.UiConfig:
    storage = tmp_path / "profile" / "storage"
    return config.parse_ui(storage, {**BASE, **sections}, checkout=tmp_path / "checkout")


def test_an_absent_section_is_off_at_revision_zero(tmp_path):
    parsed = parse(tmp_path)
    assert parsed.askme == config.AskMeSettings(False, False, 0)
    assert parse(tmp_path, askme={}).askme == config.AskMeSettings()


def test_the_section_is_read(tmp_path):
    parsed = parse(tmp_path, askme={"enabled": True, "owner_data_enabled": True, "revision": 12})
    assert parsed.askme == config.AskMeSettings(True, True, 12)
    # Ask me's switches are its own: the chat's stay as they were.
    assert parsed.chat.owner_data_enabled is False


@pytest.mark.parametrize(
    ("section", "code"),
    [
        ({"enabled": "true"}, "ui-config-invalid:askme.enabled"),
        ({"enabled": 1}, "ui-config-invalid:askme.enabled"),
        ({"owner_data_enabled": None}, "ui-config-invalid:askme.owner_data_enabled"),
        ({"revision": -1}, "ui-config-invalid:askme.revision"),
        ({"revision": True}, "ui-config-invalid:askme.revision"),
        ({"revision": 1.5}, "ui-config-invalid:askme.revision"),
        ({"revision": config.ASKME_MAX_REVISION + 1}, "ui-config-invalid:askme.revision"),
        ({"model": "x"}, "ui-config-unknown-key:askme"),
        ([], "ui-config-invalid:askme"),
    ],
)
def test_invalid_values_are_refused(tmp_path, section, code):
    with pytest.raises(config.ConfigError) as caught:
        parse(tmp_path, askme=section)
    assert caught.value.code == code


def test_load_ui_reads_the_section_from_the_profile(tmp_path):
    storage = tmp_path / "profile" / "storage"
    storage.mkdir(parents=True)
    document = {**BASE, "askme": {"enabled": True, "revision": 2}}
    (storage / config.UI_CONFIG_FILE).write_text(json.dumps(document), "utf-8")
    loaded = config.load_ui(tmp_path / "profile", checkout=tmp_path / "checkout")
    assert loaded.askme == config.AskMeSettings(True, False, 2)


def test_the_container_path_reads_the_section_too(tmp_path, monkeypatch):
    monkeypatch.setenv("PHI_RUNTIME", "container")
    monkeypatch.setenv("HTTPS_PROXY", "http://egress-proxy:3129")
    layout = config.ContainerLayout(
        home=tmp_path / "research-home", ui_config=tmp_path / "config-ui",
        job_secrets=tmp_path / "s", job_keys=tmp_path / "k",
        ui_secrets=tmp_path / "dashboard-gen", ui_keys=tmp_path / "keys-dashboard",
    )  # fmt: skip
    for path in (layout.home, layout.ui_config, layout.ui_secrets, layout.ui_keys):
        path.mkdir(parents=True)
    document = {"version": 1, "askme": {"enabled": True, "owner_data_enabled": True,
                                        "revision": 4}}  # fmt: skip
    (layout.ui_config / config.UI_CONFIG_FILE).write_text(json.dumps(document), "utf-8")
    loaded = config.load_ui(tmp_path / "unused", layout=layout)
    assert loaded.askme == config.AskMeSettings(True, True, 4)
