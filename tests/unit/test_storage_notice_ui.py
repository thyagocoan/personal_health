"""Static checks of the local storage notice in the dashboard scripts (STORAGE-11).

The behaviour (messages per reason, back-off, Retry-After, recovery) is covered in the browser by
``tests/integration/test_storage_states_browser.py``. These checks keep the five copies of the
shared block identical and tied to the backend's allowlist (LOCAL_STORAGE.md 1.4, I5).
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from api.localdb import contracts

UI = Path(__file__).resolve().parents[2] / "src" / "api"
CHECKOUT = UI.parents[1]
SCRIPTS = (
    "sync_ui.js",
    "clinical_ui.js",
    "profile_ui.js",
    "panels_ui.js",
    "workout_ui.js",
    "medicines_ui.js",
    "timeline_ui.js",
    "health_page.js",
    "nutrition_ui.js",
)
START = "// ----- Local storage state (LOCAL_STORAGE.md 1.4, STORAGE-11)"
END = "// ----- End of local storage state"
ALARM = re.compile(
    r"\b(error|errors|fail|failed|failure|warning|danger|dangerous|urgent|critical|corrupt\w*|"
    r"broken|fatal|alert|immediately|lost)\b|!",
    re.IGNORECASE,
)


def _block(name: str) -> str:
    text = (UI / name).read_text(encoding="utf-8")
    assert text.count(START) == 1 and text.count(END) == 1, name
    return text[text.index(START) : text.index(END)]


def _messages(block: str) -> dict[str, list[str]]:
    body = block[block.index("const storageMessages = {") : block.index("\n}\n")]
    found: dict[str, list[str]] = {}
    for key, value in re.findall(r"^  (\w+): \[(.*?)\],?$", body, re.MULTILINE | re.DOTALL):
        strings = re.findall(r'"((?:[^"\\]|\\.)*)"', value)
        found[key] = [json.loads(f'"{string}"') for string in strings]
    return found


def test_every_script_carries_the_same_block():
    blocks = {name: _block(name) for name in SCRIPTS}
    first = blocks[SCRIPTS[0]]
    for name, block in blocks.items():
        assert block == first, f"{name} differs from {SCRIPTS[0]}"


def test_reasons_match_the_backend_allowlist_and_detail():
    block = _block(SCRIPTS[0])
    assert f'const storageDetail = "{contracts.UNAVAILABLE_DETAIL}"' in block
    assert set(_messages(block)) == set(contracts.UNAVAILABLE_REASONS)
    # Unknown reasons are never shown: only own keys of the table are accepted.
    assert "Object.hasOwn(storageMessages, reason)" in block
    assert 'typeof reason === "string"' in block


def test_messages_are_calm_and_distinct():
    block = _block(SCRIPTS[0])
    messages = _messages(block)
    texts = [parts[0] for parts in messages.values()]
    assert len(set(texts)) == len(texts)
    note = re.search(r'const storageRetryNote = "([^"]+)"', block).group(1)
    for text in [*texts, note]:
        assert not ALARM.search(text), text
    assert messages["starting"] == [
        "The database is starting. Docker Desktop may still be loading."
    ]


@pytest.mark.parametrize(
    ("reason", "module", "command"),
    [
        ("schema_behind", "src/api/localdb/migrate.py", "apply"),
        ("key_mismatch", "scripts/local_storage.py", "status"),
        ("wrong_database", "scripts/local_storage.py", "status"),
    ],
)
def test_named_commands_exist(reason, module, command):
    parts = _messages(_block(SCRIPTS[0]))[reason]
    assert len(parts) == 2
    dotted = module.removesuffix(".py").replace("/", ".")
    assert parts[1] == f"uv run --locked python -m {dotted} {command}"
    source = (CHECKOUT / module).read_text(encoding="utf-8")
    assert re.search(rf'add_parser\(\s*"{command}"', source), (module, command)


def test_schema_behind_names_the_registered_tasks_and_the_readme_steps():
    text = _messages(_block(SCRIPTS[0]))["schema_behind"][0]
    assert text == (
        "The database needs an update before your data can be shown. Stop the Personal Health "
        "Dashboard and Receiver tasks, run this command in the project folder (it makes a backup "
        "first), then start them again. The steps are in the user guide, "
        'docs/USER_GUIDE.md, under "Updating the database".'
    )
    tasks = (CHECKOUT / "scripts" / "register_local_health.ps1").read_text(encoding="utf-8")
    assert "'Personal Health Dashboard'" in tasks and "'Personal Health Receiver'" in tasks


def test_section_failure_lines_step_aside_while_the_notice_shows():
    block = _block(SCRIPTS[0])
    assert 'document.documentElement.classList.add("storage-unavailable")' in block
    assert 'document.documentElement.classList.remove("storage-unavailable")' in block
    css = (UI / "health_ui.css").read_text(encoding="utf-8")
    assert ".storage-unavailable [data-storage-line] { display: none !important; }" in css
    overview = (UI / "sync_ui.js").read_text(encoding="utf-8")
    assert 'byId("refresh-error").setAttribute("data-storage-line", "")' in overview
    assert '"Could not load. Use Refresh to try again.", true)' in overview
    panels = (UI / "panels_ui.js").read_text(encoding="utf-8")
    assert '["documents-status", "checklist-error", "egress-status"]' in panels
    # The next-date line steps aside only for a storage failure (EXAMS-11).
    assert 'byId("plan-error").toggleAttribute("data-storage-line", Boolean(error.storage))' in panels
    assert 'status.setAttribute("data-storage-line", "")' in panels


def test_backoff_and_retry_after_limits():
    block = _block(SCRIPTS[0])
    assert "const storageRetryFirst = 5" in block
    assert "const storageRetryLongest = 60" in block
    assert "const storageRetryAfterLongest = 600" in block
    assert contracts.RETRY_AFTER_SECONDS == 5
    assert 'response?.headers?.get("Retry-After")' in block


def test_scripts_build_the_notice_without_markup_injection():
    for name in SCRIPTS:
        text = (UI / name).read_text(encoding="utf-8")
        for unsafe in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
            assert unsafe not in text, (name, unsafe)
        # The definition and one instance; medicines_ui.js serves the list and the print page,
        # so it has one instance per mode and only one runs on a page.
        expected = 3 if name == "medicines_ui.js" else 2
        assert text.count("storageNotice(") == expected, name
        assert re.search(r"storage\??\.recovered\(\)", text), name
        assert "storage.report(response)" in text, name


def test_unreadable_sqlite_answers_keep_their_own_handling():
    profile = (UI / "profile_ui.js").read_text(encoding="utf-8")
    assert "failure.status === 503 && !failure.storage" in profile
    workout = (UI / "workout_ui.js").read_text(encoding="utf-8")
    assert "Local storage is unavailable right now. Try again in a moment." in workout
    assert "The details of this workout could not be read on this PC." in workout


def test_notice_style_is_shared_and_takes_no_space_when_empty():
    css = (UI / "health_ui.css").read_text(encoding="utf-8")
    assert ".storage-notice {" in css
    assert ".storage-notice:empty { margin: 0; padding: 0; border: 0; }" in css
    rule = css[css.index(".storage-notice {") : css.index("}", css.index(".storage-notice {"))]
    assert "var(--status-attention-tint)" in rule and "overflow-wrap: anywhere" in rule
