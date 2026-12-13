"""Schema checks for the public food-data source register (NUT-01).

The register pins the public input files for the offline food-library build (NUT-02) and lists
the curated reference values that may become safety bounds (NUT-06). It must hold no personal
data. Values that were not verified against the primary source must never be usable as a bound.
"""

import json
import re
from datetime import date
from pathlib import Path
from urllib.parse import unquote, urlparse

import pytest

REGISTER_PATH = Path(__file__).resolve().parents[2] / "src" / "api" / "nutrition_sources.json"

SHA256 = re.compile(r"^[0-9a-f]{64}$")
ISO_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ISO_MONTH_OR_DAY = re.compile(r"^\d{4}-\d{2}(-\d{2})?$")

TOP_KEYS = {
    "schema_version",
    "register_version",
    "checked_on",
    "checked_by",
    "design",
    "notes_document",
    "sha256_basis",
    "sources",
    "reference_items",
}
SOURCE_KEYS = {
    "id",
    "name",
    "publisher",
    "release",
    "release_date",
    "priority",
    "role",
    "landing_url",
    "download_page_url",
    "download_page_last_updated",
    "licence",
    "attribution",
    "licence_link_text",
    "required_notices",
    "files",
}
LICENCE_KEYS = {
    "summary",
    "instruments",
    "local_personal_use_permitted",
    "redistribution",
    "nut02_gate",
}
INSTRUMENT_KEYS = {"name", "identifier", "url", "page_last_updated", "read_on"}
FILE_KEYS = {
    "role",
    "file_name",
    "url",
    "format",
    "build_input",
    "bytes",
    "uncompressed_bytes",
    "members",
    "sha256",
    "publisher_checksum",
    "retrieved_on",
}
REFERENCE_KEYS = {
    "id",
    "name",
    "publisher",
    "edition",
    "primary_url",
    "verification",
    "primary_checked",
    "primary_check_note",
    "page_reference",
    "values_reported",
    "values_source",
    "matches_design",
    "usable_as_bound",
    "licence",
}
SOURCE_IDS = {"afcd", "fdc_foundation", "fdc_sr_legacy"}
ROLES = {"primary", "fallback"}
FORMATS = {"xlsx", "pdf", "zip-csv"}
GATES = {"pass", "pass_local_personal_use", "blocked"}
VERIFICATION = {"primary", "secondary_only", "unavailable"}
AMDR_KEYS = {"protein_pct_energy", "fat_pct_energy", "carbohydrate_pct_energy"}
# Words that would suggest personal data or owner-specific content slipped into the register.
FORBIDDEN_WORDS = ("owner", "patient", "my ", "dose", "diagnos", "password", "token")


@pytest.fixture(scope="module")
def register() -> dict:
    return json.loads(REGISTER_PATH.read_text(encoding="utf-8"))


def _all_strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _all_strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _all_strings(item)


def _is_https(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme == "https" and bool(parsed.netloc)


def _day(text: str) -> date:
    assert ISO_DAY.match(text), text
    return date.fromisoformat(text)


def test_top_level_shape(register):
    assert set(register) == TOP_KEYS
    assert register["schema_version"] == 1
    assert register["register_version"].startswith(register["checked_on"])
    checked = _day(register["checked_on"])
    assert checked >= date(2026, 12, 11)
    assert register["notes_document"] == "docs/research/nutrition-sources.md"


def test_sources_are_the_designed_three_in_priority_order(register):
    sources = register["sources"]
    assert [s["id"] for s in sources] == ["afcd", "fdc_foundation", "fdc_sr_legacy"]
    assert {s["id"] for s in sources} == SOURCE_IDS
    # Lead decision (NUT-02, 11 Dec 2026): AFCD, then SR Legacy, then Foundation.
    assert [s["priority"] for s in sources] == [1, 3, 2]
    assert [s["role"] for s in sources] == ["primary", "fallback", "fallback"]


@pytest.mark.parametrize("index", range(3))
def test_source_shape(register, index):
    source = register["sources"][index]
    assert set(source) == SOURCE_KEYS
    for key in ("name", "publisher", "release", "attribution", "licence_link_text"):
        assert isinstance(source[key], str) and source[key].strip(), key
        assert source[key] == source[key].strip()
    assert source["role"] in ROLES
    assert ISO_MONTH_OR_DAY.match(source["release_date"])
    assert _is_https(source["landing_url"])
    assert _is_https(source["download_page_url"])
    if source["download_page_last_updated"] is not None:
        _day(source["download_page_last_updated"])
    assert isinstance(source["required_notices"], list)
    assert all(isinstance(n, str) and n.strip() for n in source["required_notices"])
    assert source["files"], "every source pins at least one file"


@pytest.mark.parametrize("index", range(3))
def test_licence_shape(register, index):
    licence = register["sources"][index]["licence"]
    assert set(licence) == LICENCE_KEYS
    assert licence["nut02_gate"] in GATES
    assert isinstance(licence["local_personal_use_permitted"], bool)
    assert licence["instruments"]
    checked = _day(register["checked_on"])
    for instrument in licence["instruments"]:
        assert set(instrument) == INSTRUMENT_KEYS
        assert instrument["name"].strip() and instrument["identifier"].strip()
        assert _is_https(instrument["url"])
        assert _day(instrument["read_on"]) <= checked
        if instrument["page_last_updated"] is not None:
            assert _day(instrument["page_last_updated"]) <= checked
    # A gate can only pass when local use is permitted.
    if licence["nut02_gate"] != "blocked":
        assert licence["local_personal_use_permitted"] is True


def test_afcd_licence_and_attribution(register):
    afcd = register["sources"][0]
    identifiers = {i["identifier"] for i in afcd["licence"]["instruments"]}
    assert identifiers == {"LicenseRef-FSANZ-AFCD-DUL", "CC-BY-4.0"}
    assert "© Food Standards Australia New Zealand" in afcd["attribution"]
    assert "Release 3" in afcd["attribution"]
    assert afcd["release"] == "Release 3"
    notices = " ".join(afcd["required_notices"])
    assert "limitations associated with food composition databases" in notices
    assert "Australian data" in notices


@pytest.mark.parametrize("source_id", ["fdc_foundation", "fdc_sr_legacy"])
def test_usda_sources_are_cc0_and_cited(register, source_id):
    source = next(s for s in register["sources"] if s["id"] == source_id)
    assert [i["identifier"] for i in source["licence"]["instruments"]] == ["CC0-1.0"]
    assert source["licence"]["nut02_gate"] == "pass"
    assert "FoodData Central" in source["attribution"]
    assert "https://fdc.nal.usda.gov/" in source["attribution"]
    assert source["release"].split(" (")[0] in source["attribution"]


def _files(register):
    return [(s["id"], f) for s in register["sources"] for f in s["files"]]


def test_file_entries_shape_and_pins(register):
    checked = _day(register["checked_on"])
    names = set()
    hashes = set()
    for source_id, entry in _files(register):
        assert set(entry) == FILE_KEYS, source_id
        assert entry["format"] in FORMATS
        assert isinstance(entry["build_input"], bool)
        assert _is_https(entry["url"])
        assert unquote(urlparse(entry["url"]).path.rsplit("/", 1)[-1]) == entry["file_name"]
        assert entry["file_name"] not in names
        names.add(entry["file_name"])
        assert _day(entry["retrieved_on"]) <= checked
        assert isinstance(entry["bytes"], int) and entry["bytes"] > 0
        # Build inputs must be pinned; a null hash would let the build accept any file.
        if entry["build_input"]:
            assert isinstance(entry["sha256"], str)
        if entry["sha256"] is not None:
            assert SHA256.match(entry["sha256"]), entry["file_name"]
            assert entry["sha256"] not in hashes
            hashes.add(entry["sha256"])
        if entry["publisher_checksum"] is not None:
            assert set(entry["publisher_checksum"]) == {"algorithm", "value", "url"}
            assert _is_https(entry["publisher_checksum"]["url"])
        if entry["format"] in {"xlsx", "zip-csv"}:
            assert isinstance(entry["uncompressed_bytes"], int) and entry["uncompressed_bytes"] > 0
            assert isinstance(entry["members"], int) and entry["members"] > 0
        else:
            assert entry["uncompressed_bytes"] is None and entry["members"] is None


def test_afcd_build_inputs_cover_the_five_data_workbooks(register):
    afcd = register["sources"][0]
    roles = {f["role"] for f in afcd["files"] if f["build_input"]}
    assert roles == {
        "food_details",
        "nutrient_profiles",
        "recipes",
        "nutrient_details",
        "food_group_information",
    }
    for entry in afcd["files"]:
        assert entry["url"].startswith("https://www.foodstandards.gov.au/")


def test_usda_files_come_from_the_fdc_host(register):
    for source_id, entry in _files(register):
        if source_id.startswith("fdc_"):
            assert entry["url"].startswith("https://fdc.nal.usda.gov/fdc-datasets/")
            assert entry["format"] == "zip-csv" and entry["build_input"] is True


@pytest.mark.parametrize("index", range(4))
def test_reference_item_shape(register, index):
    item = register["reference_items"][index]
    assert set(item) == REFERENCE_KEYS
    assert item["verification"] in VERIFICATION
    assert isinstance(item["primary_checked"], bool)
    assert isinstance(item["usable_as_bound"], bool)
    assert _is_https(item["primary_url"])
    assert set(item["licence"]) == {"status", "note"}
    assert item["licence"]["status"] in {"verified", "not_verified"}


def test_reference_ids_are_unique(register):
    ids = [i["id"] for i in register["reference_items"]]
    assert len(ids) == len(set(ids))
    assert {"nrv_amdr_adults", "nrv_protein_adults", "nrv_fibre_adults", "adg_2013"} <= set(ids)


def test_only_primary_verified_values_can_be_bounds(register):
    for item in register["reference_items"]:
        if item["usable_as_bound"]:
            assert item["verification"] == "primary", item["id"]
            assert item["primary_checked"] is True
            assert isinstance(item["page_reference"], str) and item["page_reference"].strip()
            assert item["values_reported"] is not None
        if item["verification"] == "unavailable":
            assert item["usable_as_bound"] is False
            assert item["values_reported"] is None
        if item["values_reported"] is not None:
            assert item["values_source"] is not None
            assert _is_https(item["values_source"]["url"])


def test_amdr_values_are_well_formed_ranges(register):
    amdr = next(i for i in register["reference_items"] if i["id"] == "nrv_amdr_adults")
    values = amdr["values_reported"]
    assert set(values) == AMDR_KEYS
    for low, high in values.values():
        assert 0 < low < high < 100
    # The design's figures (section 4.1). A mismatch must be visible here, not silently accepted.
    assert amdr["matches_design"] is (
        values
        == {
            "protein_pct_energy": [15, 25],
            "fat_pct_energy": [20, 35],
            "carbohydrate_pct_energy": [45, 65],
        }
    )


def test_register_holds_no_personal_or_owner_content(register):
    for text in _all_strings(register):
        lowered = text.lower()
        for word in FORBIDDEN_WORDS:
            assert word not in lowered, (word, text[:80])
        assert "@" not in text
        assert "\\" not in text and ":/" not in text.replace("https://", "")
