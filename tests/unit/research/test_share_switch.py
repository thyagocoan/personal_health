"""CONT-08c: the owner-data switch reads its stamp from the file `config.load_ui` reads, in
container mode (`config-ui/research-ui.json`) and on the host (`<profile>\\storage`)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from api.research import config, share_switch

CONTAINER_ENV = {"PHI_RUNTIME": "container", "HTTPS_PROXY": "http://egress-proxy:3129"}


def container_layout(tmp_path: Path, monkeypatch) -> config.ContainerLayout:
    for name, value in CONTAINER_ENV.items():
        monkeypatch.setenv(name, value)
    layout = config.ContainerLayout(
        home=tmp_path / "research-home", ui_config=tmp_path / "config-ui",
        job_secrets=tmp_path / "s", job_keys=tmp_path / "k",
        ui_secrets=tmp_path / "dashboard-gen", ui_keys=tmp_path / "keys-dashboard",
    )  # fmt: skip
    for path in (layout.home, layout.ui_config, layout.ui_secrets, layout.ui_keys):
        path.mkdir(parents=True)
    monkeypatch.setattr(config, "CONTAINER", layout)
    return layout


def switch_document(on: bool) -> str:
    return json.dumps({"version": 1, "chat": {"owner_data_enabled": on}})


def host_document(on: bool) -> str:
    return json.dumps({
        "version": 1,
        "data_class": "test",
        "postgres": {"host": "127.0.0.1", "port": 55432, "database": "phi_test_research",
                     "role": "phi_research_ui", "password_file": "secrets/research-ui-password"},
        "chat": {"owner_data_enabled": on},
    })  # fmt: skip


def host_profile(tmp_path: Path) -> Path:
    profile = tmp_path / "profile"
    (profile / "storage" / "secrets").mkdir(parents=True, exist_ok=True)
    (profile / "storage" / "secrets" / "research-ui-password").write_text("pw", "ascii")
    return profile


def test_container_switch_reads_the_config_ui_file(tmp_path, monkeypatch):
    layout = container_layout(tmp_path, monkeypatch)
    ui_file = layout.ui_config / config.UI_CONFIG_FILE
    switch = share_switch.OwnerDataSwitch(
        tmp_path / "unused-profile", checkout=tmp_path / "checkout",
        latch=share_switch.StopLatch(),
    )  # fmt: skip
    assert switch.configured() is False  # no file: off
    ui_file.write_text(switch_document(True), "utf-8")
    assert switch.configured() is True  # before CONT-08c: off (stamp at the profile path)
    assert switch.refusal() is None
    ui_file.write_text(switch_document(False) + " ", "utf-8")  # a new stamp
    assert switch.configured() is False
    assert switch.refusal() == share_switch.OWNER_DATA_OFF
    ui_file.write_text(switch_document(True), "utf-8")
    switch.latch.stop()
    assert switch.refusal() == share_switch.SHARING_STOPPED
    ui_file.unlink()
    assert switch.configured() is False


def test_container_switch_ignores_a_file_at_the_profile_path(tmp_path, monkeypatch):
    container_layout(tmp_path, monkeypatch)
    profile = host_profile(tmp_path)
    (profile / "storage" / config.UI_CONFIG_FILE).write_text(host_document(True), "utf-8")
    switch = share_switch.OwnerDataSwitch(
        profile, checkout=tmp_path / "checkout", latch=share_switch.StopLatch()
    )
    assert switch.configured() is False


def test_host_switch_still_reads_the_profile_file(tmp_path, monkeypatch):
    layout = container_layout(tmp_path, monkeypatch)
    monkeypatch.delenv("PHI_RUNTIME")
    (layout.ui_config / config.UI_CONFIG_FILE).write_text(switch_document(True), "utf-8")
    profile = host_profile(tmp_path)
    switch = share_switch.OwnerDataSwitch(
        profile, checkout=tmp_path / "checkout", latch=share_switch.StopLatch()
    )
    assert switch.configured() is False  # the config-ui file is not read on the host
    ui_file = profile / "storage" / config.UI_CONFIG_FILE
    ui_file.write_text(host_document(True), "utf-8")
    assert switch.configured() is True
    ui_file.write_text(host_document(False) + " ", "utf-8")
    assert switch.configured() is False


# ---------------------------------------------------------------------- ASKME-08: persisted latch


class Recorder:
    def __init__(self, fail: bool = False):
        self.calls: list[bool] = []
        self.fail = fail

    def __call__(self, stopped: bool) -> None:
        self.calls.append(stopped)
        if self.fail:
            raise OSError("synthetic")


def test_a_latch_without_a_hook_is_one_way():
    latch = share_switch.StopLatch()
    assert latch.persistent is False
    assert latch.stop() is True and latch.stopped
    with pytest.raises(share_switch.LatchNotPersisted):
        latch.resume()
    assert latch.stopped


def test_stop_and_resume_write_the_hook():
    hook = Recorder()
    latch = share_switch.StopLatch(hook)
    assert latch.persistent and latch.stop() is True
    assert hook.calls == [True] and latch.stopped
    latch.resume()
    assert hook.calls == [True, False] and not latch.stopped


def test_a_failing_hook_never_lifts_a_stop():
    hook = Recorder(fail=True)
    latch = share_switch.StopLatch(hook)
    assert latch.stop() is False and latch.stopped  # held in memory, reported
    with pytest.raises(OSError):
        latch.resume()
    assert latch.stopped


def test_load_applies_the_persisted_state_and_unreadable_is_stopped():
    for persisted, stopped in ((False, False), (True, True), (None, True)):
        latch = share_switch.StopLatch(Recorder())
        latch.load(persisted)
        assert latch.stopped is stopped
    latch = share_switch.StopLatch()
    latch.stop()
    latch.load(False)  # never clears a latch already set
    assert latch.stopped


def test_set_persistence_binds_a_hook_later():
    hook = Recorder()
    latch = share_switch.StopLatch()
    latch.set_persistence(hook)
    latch.stop()
    latch.resume()
    assert hook.calls == [True, False]
