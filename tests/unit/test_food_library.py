"""NUT-02: offline food-library build and its read side.

Every input here is synthetic and generated at test time: small xlsx workbooks in the AFCD
layout and small CSV zips in the FoodData Central layout. No AFCD file, row or derived data is
used, and no test touches the network (the downloader is a fake).
"""

from __future__ import annotations

import ast
import copy
import hashlib
import importlib
import io
import json
import os
import sqlite3
import stat
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from xml.sax.saxutils import escape

import pytest

from api import food_library as library

CHECKOUT = Path(__file__).resolve().parents[2]
REGISTER_PATH = CHECKOUT / "src" / "api" / "nutrition_sources.json"
ALLERGEN_MAP_PATH = CHECKOUT / "src" / "api" / "food_allergens.json"
NOW = datetime(2026, 12, 11, 9, 30, tzinfo=UTC)
MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"


@pytest.fixture(scope="module")
def tool():
    import sys

    if str(CHECKOUT) not in sys.path:
        sys.path.insert(0, str(CHECKOUT))
    return importlib.import_module("scripts.food_library")


# -- synthetic workbook and zip writers --------------------------------------------------------


def _column(index: int) -> str:
    letters = ""
    index += 1
    while index:
        index, remainder = divmod(index - 1, 26)
        letters = chr(65 + remainder) + letters
    return letters


def make_xlsx(sheets: list[tuple[str, list[list[object]]]], *, sheet_prefix: bytes = b"") -> bytes:
    strings: list[str] = []
    positions: dict[str, int] = {}

    def string_index(text: str) -> int:
        if text not in positions:
            positions[text] = len(strings)
            strings.append(text)
        return positions[text]

    sheet_xml: list[bytes] = []
    for _name, rows in sheets:
        parts = [f'<worksheet xmlns="{MAIN_NS}"><sheetData>']
        for row_number, row in enumerate(rows, start=1):
            parts.append(f'<row r="{row_number}">')
            for column, value in enumerate(row):
                ref = f"{_column(column)}{row_number}"
                if value is None:
                    continue
                if isinstance(value, str):
                    parts.append(f'<c r="{ref}" t="s"><v>{string_index(value)}</v></c>')
                else:
                    parts.append(f'<c r="{ref}"><v>{value}</v></c>')
            parts.append("</row>")
        parts.append("</sheetData></worksheet>")
        sheet_xml.append(sheet_prefix + "".join(parts).encode())
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        sheet_entries = "".join(
            f'<sheet name="{escape(name)}" sheetId="{i}" r:id="rId{i}"/>'
            for i, (name, _rows) in enumerate(sheets, start=1)
        )
        archive.writestr(
            "xl/workbook.xml",
            f'<workbook xmlns="{MAIN_NS}" xmlns:r="{REL_NS}"><sheets>{sheet_entries}</sheets>'
            "</workbook>",
        )
        rels = "".join(
            f'<Relationship Id="rId{i}" Type="{REL_NS}/worksheet" '
            f'Target="worksheets/sheet{i}.xml"/>'
            for i in range(1, len(sheets) + 1)
        )
        rels += (
            f'<Relationship Id="rIdS" Type="{REL_NS}/sharedStrings" Target="sharedStrings.xml"/>'
        )
        archive.writestr(
            "xl/_rels/workbook.xml.rels", f'<Relationships xmlns="{PKG_REL_NS}">{rels}</Relationships>'
        )
        for i, data in enumerate(sheet_xml, start=1):
            archive.writestr(f"xl/worksheets/sheet{i}.xml", data)
        shared = "".join(f"<si><t>{escape(text)}</t></si>" for text in strings)
        archive.writestr(
            "xl/sharedStrings.xml", f'<sst xmlns="{MAIN_NS}" count="{len(strings)}">{shared}</sst>'
        )
    return buffer.getvalue()


def make_zip(members: dict[str, bytes | str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def csv_text(rows: list[list[object]]) -> str:
    return "\n".join(",".join(f'"{value}"' for value in row) for row in rows) + "\n"


CONTENTS_SHEET = (
    "Contents",
    [
        ["Synthetic test workbook"],
        ["Public Food Key", "A key"],
        ["Food Name", "A name"],
        ["Classification", "A code"],
    ],
)
AFCD_HEADER = [
    "Public Food Key",
    "Classification",
    "Food Name",
    "Energy with dietary fibre, equated (kJ)",
    "Energy, without dietary fibre, equated (kJ)",
    "Protein (g)",
    "Fat, total (g)",
    "Total saturated fatty acids, equated (g)",
    "Total saturated fatty acids, equated (%T)",
    "Available carbohydrate, without sugar alcohols (g)",
    "Available carbohydrate, with sugar alcohols (g)",
    "Total sugars (g)",
    "Total dietary fibre (g)",
    "Sodium (Na) (mg)",
]
# Synthetic foods with made-up keys and values. Blank (None) means "not analysed".
AFCD_ROWS = [
    ["T001", 161, "Apple, red, raw", 111, 999, None, 0, 0.5, 40, 12.5, 12.6, 9.5, 2.25, 0],
    ["T002", 19, "Milk, cow, reduced fat", 222, 998, 3.5, 1.5, 1, 60, 5, 5, 5, 0, 44],
    ["T003", 13, "Apple and milk smoothie", 150, 997, 2, 1, 0.6, 55, 9, 9, 8, 1, 20],
    ["T004", 13, "Apple and biscuit mix", 300, 996, 3, 6, 2, 30, 40, 40, 15, 2, 200],
    ["T005", 13, "Biscuit, plain", 1800, 995, 7, 15, 7, 45, 65, 65, 20, 3, 400],
    ["T006", 34, "Protein powder supplement", 1500, 994, 80, 5, 3, 50, 5, 5, 3, 1, 300],
    ["T007", 161, "Apple, red, dried", 1000, 993, 1, 0.3, 0.1, 30, 60, 60, 55, 9, 10],
]


def afcd_inputs() -> dict[str, bytes]:
    groups = make_xlsx(
        [
            CONTENTS_SHEET,
            (
                "Food groups",
                [
                    ["Synthetic food groups"],
                    [],
                    ["Classification", "Classification Name"],
                    [13, "Cereal based products and dishes"],
                    [16, "Fruit products and dishes"],
                    [161, "Fresh fruit"],
                    [19, "Milk products and dishes"],
                    [34, "Dietary supplements"],
                ],
            ),
        ]
    )
    details = make_xlsx(
        [
            CONTENTS_SHEET,
            (
                "Food details",
                [
                    ["Public Food Key", "Classification", "Derivation", "Food Name",
                     "Analysed portion (%)"],
                    ["T001", 161, "Analysed", "Apple, red, raw", 92],
                    ["T002", 19, "Analysed", "Milk, cow, reduced fat", 100],
                    ["T003", 13, "Recipe", "Apple and milk smoothie", None],
                    ["T004", 13, "Recipe", "Apple and biscuit mix", None],
                    ["T005", 13, "Borrowed", "Biscuit, plain", None],
                    ["T006", 34, "Label data", "Protein powder supplement", None],
                    ["T007", 161, "Analysed", "Apple, red, dried", None],
                ],
            ),
        ]
    )
    liquids = [["Liquids"], [], AFCD_HEADER, ["T002", 19, "Milk, cow, reduced fat", *[7] * 11]]
    profiles = make_xlsx(
        [
            CONTENTS_SHEET,
            ("All solids & liquids per 100 g", [["Synthetic profiles"], [], AFCD_HEADER,
                                                *AFCD_ROWS]),
            ("Liquids only per 100 mL", liquids),
        ]
    )
    recipes = make_xlsx(
        [
            (
                "Recipes",
                [
                    ["Public Food Key", "Food Name", "Ingredient Public Food Key",
                     "Ingredient Name", "Weight (g)"],
                    ["T003", "Apple and milk smoothie", "T001", "Apple, red, raw", 50],
                    ["T003", "Apple and milk smoothie", "T002", "Milk, cow, reduced fat", 50],
                    ["T004", "Apple and biscuit mix", "T001", "Apple, red, raw", 50],
                    ["T004", "Apple and biscuit mix", "T005", "Biscuit, plain", 50],
                ],
            )
        ]
    )
    nutrient_details = make_xlsx([("Nutrients", [["Nutrient", "Unit"], ["Protein", "g"]])])
    return {
        "food_group_information": groups,
        "food_details": details,
        "nutrient_profiles": profiles,
        "recipes": recipes,
        "nutrient_details": nutrient_details,
    }


NUTRIENT_CSV = [
    ["id", "name", "unit_name", "nutrient_nbr", "rank"],
    [1003, "Protein", "G", 203, 600],
    [1004, "Total lipid (fat)", "G", 204, 800],
    [1005, "Carbohydrate, by difference", "G", 205, 1110],
    [1008, "Energy", "KCAL", 208, 300],
    [1062, "Energy", "kJ", 268, 400],
    [1063, "Sugars, Total", "G", 269.3, 1500],
    [1079, "Fiber, total dietary", "G", 291, 1200],
    [1093, "Sodium, Na", "MG", 307, 5800],
    [1258, "Fatty acids, total saturated", "G", 606, 9700],
    [2000, "Sugars, total including NLEA", "G", 269, 1510],
    [2047, "Energy (Atwater General Factors)", "KCAL", 957, 280],
]
CATEGORY_CSV = [
    ["id", "code", "description"],
    [9, "0900", "Fruits and Fruit Juices"],
    [11, "1100", "Vegetables and Vegetable Products"],
    [13, "1300", "Beef Products"],
]


def fdc_zip(folder: str, list_file: str, foods, nutrients, portions=()) -> bytes:
    food_rows = [["fdc_id", "data_type", "description", "food_category_id", "publication_date"]]
    food_rows += [[fdc, "x", name, category, "2026-01-01"] for fdc, name, category, _ in foods]
    food_rows.append([99999, "x", "Unlisted food, raw", 9, "2026-01-01"])
    listed = [["fdc_id", "NDB_number"]] + [[fdc, 1] for fdc, _n, _c, listed in foods if listed]
    nutrient_rows = [["id", "fdc_id", "nutrient_id", "amount", "data_points", "derivation_id"]]
    nutrient_rows += [[i, fdc, nid, amount, 1, 1] for i, (fdc, nid, amount) in
                      enumerate(nutrients, start=1)]
    members = {
        f"{folder}/food.csv": csv_text(food_rows),
        f"{folder}/{list_file}": csv_text(listed),
        f"{folder}/nutrient.csv": csv_text(NUTRIENT_CSV),
        f"{folder}/food_category.csv": csv_text(CATEGORY_CSV),
        f"{folder}/food_nutrient.csv": csv_text(nutrient_rows),
        f"{folder}/measure_unit.csv": csv_text([["id", "name"], [9999, "undetermined"],
                                                [1000, "cup"]]),
    }
    if portions:
        portion_rows = [["id", "fdc_id", "seq_num", "amount", "measure_unit_id",
                         "portion_description", "modifier", "gram_weight"]]
        portion_rows += [[i, *row] for i, row in enumerate(portions, start=1)]
        members[f"{folder}/food_portion.csv"] = csv_text(portion_rows)
    return make_zip(members)


def sr_legacy_zip() -> bytes:
    return fdc_zip(
        "FoodData_Central_sr_legacy_food_csv_2018-04",
        "sr_legacy_food.csv",
        [
            (9001, "Apples, raw, with skin", 9, True),
            (9002, "Spinach, raw", 11, True),
            (9003, "Beef, ground, raw", 13, True),
        ],
        [
            (9001, 1008, 52), (9001, 1062, 218), (9001, 1003, 0.26), (9001, 1004, 0.17),
            (9001, 1005, 13.8), (9001, 1079, 2.4), (9001, 2000, 10.4), (9001, 1063, 99),
            (9001, 1093, 1), (9001, 1258, 0.03),
            (9002, 1062, 97), (9002, 1005, 0.5), (9002, 1079, 0.9), (9002, 1003, ""),
            (9003, 1005, 0), (9003, 1003, 17), (9003, 1004, 20),
            (99999, 1008, 1),
        ],
        portions=[(9001, 1, 1, 9999, "", "cup, sliced", 109)],
    )


def foundation_zip() -> bytes:
    return fdc_zip(
        "FoodData_Central_foundation_food_csv_2026-10-29",
        "foundation_food.csv",
        [(8001, "Apples, fuji, raw", 9, True), (8002, "Apples, gala, raw", 9, False)],
        [(8001, 2047, 60), (8001, 1062, 250), (8001, 1063, 11), (8001, 1005, 14)],
        portions=[(8001, 1, 1, 1000, "", "sliced", 110)],
    )


def synthetic_inputs() -> dict[tuple[str, str], bytes]:
    files = {("afcd", role): data for role, data in afcd_inputs().items()}
    files[("fdc_sr_legacy", "dataset_csv")] = sr_legacy_zip()
    files[("fdc_foundation", "dataset_csv")] = foundation_zip()
    return files


def synthetic_register(files: dict[tuple[str, str], bytes]) -> dict:
    """The real register's shape and attribution, with pins replaced by the synthetic files."""
    register = copy.deepcopy(json.loads(REGISTER_PATH.read_text(encoding="utf-8")))
    for source in register["sources"]:
        for pin in source["files"]:
            if not pin["build_input"]:
                continue
            data = files[(source["id"], pin["role"])]
            pin["url"] = f"https://example.test/{source['id']}/{pin['role']}"
            pin["bytes"] = len(data)
            pin["sha256"] = hashlib.sha256(data).hexdigest()
    return register


class FakeFetch:
    def __init__(self, files, register):
        self.by_url = {}
        for source in register["sources"]:
            for pin in source["files"]:
                if pin["build_input"]:
                    self.by_url[pin["url"]] = files[(source["id"], pin["role"])]
        self.calls: list[tuple[str, int]] = []
        self.override: dict[str, bytes] = {}

    def __call__(self, url: str, max_bytes: int) -> bytes:
        self.calls.append((url, max_bytes))
        return self.override.get(url, self.by_url[url])


@pytest.fixture
def setup(tmp_path):
    files = synthetic_inputs()
    register = synthetic_register(files)
    register_path = tmp_path / "register.json"
    register_path.write_text(json.dumps(register), encoding="utf-8")
    temp_root = tmp_path / "downloads"
    temp_root.mkdir()
    return {
        "files": files,
        "register": register,
        "register_path": register_path,
        "fetch": FakeFetch(files, register),
        "home": tmp_path / "home",
        "temp_root": temp_root,
        "tmp": tmp_path,
    }


def build(tool, setup, **overrides):
    arguments = {
        "register_path": setup["register_path"],
        "fetch": setup["fetch"],
        "home": setup["home"],
        "checkout": CHECKOUT,
        "temp_root": setup["temp_root"],
        "now": NOW,
    }
    arguments.update(overrides)
    return tool.run_build(**arguments)


@pytest.fixture
def built(tool, setup):
    summary = build(tool, setup)
    with library.FoodLibrary.open(Path(summary["path"])) as food_library:
        yield summary, food_library


def ref(source: str, key: str) -> str:
    versions = {"afcd": "2025-12", "fdc_sr_legacy": "2018-04", "fdc_foundation": "2026-10-29"}
    return f"{source}:{versions[source]}:{key}"


# -- build, pins and download -----------------------------------------------------------------


def test_build_downloads_each_pinned_input_into_a_new_temp_folder(tool, setup):
    summary = build(tool, setup)
    out = Path(summary["path"])
    assert out == setup["home"] / "foods" / "foods-20261211T093000Z.sqlite3"
    assert summary["foods"] == {"afcd": 7, "fdc_sr_legacy": 3, "fdc_foundation": 1}
    urls = [url for url, _limit in setup["fetch"].calls]
    assert len(urls) == 7 and len(set(urls)) == 7
    # Each download is capped at the pinned size.
    sizes = {pin["url"]: pin["bytes"] for s in setup["register"]["sources"] for pin in s["files"]}
    assert all(limit == sizes[url] for url, limit in setup["fetch"].calls)
    # The temp folder was removed and the output is read-only with its SHA-256 beside it.
    assert list(setup["temp_root"].iterdir()) == []
    assert library.read_sidecar(out) == library.sha256_file(out) == summary["sha256"]
    assert not os.stat(out).st_mode & stat.S_IWRITE


def test_download_hash_mismatch_is_refused_and_nothing_is_written(tool, setup):
    url = next(iter(setup["fetch"].by_url))
    data = bytearray(setup["fetch"].by_url[url])
    data[-1] ^= 0xFF
    setup["fetch"].override[url] = bytes(data)
    with pytest.raises(tool.BuildError) as error:
        build(tool, setup)
    assert error.value.code == "input-hash-mismatch"
    assert not (setup["home"] / "foods").exists() or not any((setup["home"] / "foods").iterdir())
    assert list(setup["temp_root"].iterdir()) == []


def test_download_larger_than_pin_is_refused(tool, setup):
    url = next(iter(setup["fetch"].by_url))
    setup["fetch"].override[url] = setup["fetch"].by_url[url] + b"x"
    with pytest.raises(tool.BuildError) as error:
        build(tool, setup)
    assert error.value.code == "download-too-large"


def test_offline_inputs_are_hash_checked_and_need_no_network(tool, setup):
    folder = setup["tmp"] / "inputs"
    folder.mkdir()
    for source in setup["register"]["sources"]:
        for pin in source["files"]:
            if pin["build_input"]:
                (folder / pin["file_name"]).write_bytes(setup["files"][(source["id"], pin["role"])])

    def no_network(url, max_bytes):
        raise AssertionError("network used")

    summary = build(tool, setup, inputs_dir=folder, fetch=no_network)
    assert summary["outcome"] == "built"

    name = setup["register"]["sources"][0]["files"][0]["file_name"]
    data = bytearray((folder / name).read_bytes())
    data[0] ^= 0x01
    (folder / name).write_bytes(bytes(data))
    with pytest.raises(tool.BuildError) as error:
        build(tool, setup, inputs_dir=folder, fetch=no_network, out=setup["tmp"] / "o.sqlite3")
    assert error.value.code == "input-hash-mismatch"


def test_offline_missing_input_is_refused(tool, setup):
    folder = setup["tmp"] / "empty"
    folder.mkdir()
    with pytest.raises(tool.BuildError) as error:
        build(tool, setup, inputs_dir=folder)
    assert error.value.code == "input-missing"


def test_output_inside_the_checkout_is_refused(tool, setup):
    with pytest.raises(tool.BuildError) as error:
        build(tool, setup, out=CHECKOUT / "foods-test.sqlite3")
    assert error.value.code == "output-inside-checkout"
    assert not (CHECKOUT / "foods-test.sqlite3").exists()
    assert setup["fetch"].calls == []


def test_existing_output_is_never_overwritten(tool, setup):
    build(tool, setup)
    setup["fetch"].calls.clear()
    with pytest.raises(tool.BuildError) as error:
        build(tool, setup)
    assert error.value.code == "output-exists"
    assert setup["fetch"].calls == []


def test_closed_licence_gate_refuses(tool, setup):
    register = setup["register"]
    register["sources"][0]["licence"]["nut02_gate"] = "fail"
    setup["register_path"].write_text(json.dumps(register), encoding="utf-8")
    with pytest.raises(tool.BuildError) as error:
        build(tool, setup)
    assert error.value.code == "licence-gate-closed"


def test_real_register_inputs_follow_the_lead_priority(tool):
    register = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
    inputs = tool.build_inputs(register)
    assert [source for source, _pin in inputs] == ["afcd"] * 5 + ["fdc_sr_legacy",
                                                                  "fdc_foundation"]
    assert all(pin["url"].startswith("https://") for _source, pin in inputs)


def test_cli_refuses_without_network_and_reports_json(tool, tmp_path, capsys):
    folder = tmp_path / "inputs"
    folder.mkdir()
    code = tool.main(["build", "--inputs", str(folder), "--out", str(tmp_path / "f.sqlite3")])
    assert code == tool.EXIT_REFUSED
    assert json.loads(capsys.readouterr().out)["error"] == "input-missing"
    with pytest.raises(SystemExit) as error:
        tool.main(["build", "--unknown"])
    assert error.value.code == tool.EXIT_USAGE


# -- archive caps (L5) ------------------------------------------------------------------------


def test_zip_bomb_member_over_the_size_cap_is_refused(tool):
    bomb = make_zip({"data/food.csv": b"0" * (3 * tool.MIB)})
    assert len(bomb) < 64 * 1024
    with pytest.raises(tool.BuildError) as error:
        tool.Archive(bomb, "bomb", tool.Caps(max_member_bytes=tool.MIB))
    assert error.value.code == "archive-member-too-large"


def test_zip_member_lying_about_its_size_is_refused(tool):
    data = bytearray(make_zip({"food.csv": b"1" * 200_000}))
    small = (1000).to_bytes(4, "little")
    local = data.index(b"PK\x03\x04")
    central = data.index(b"PK\x01\x02")
    data[local + 22 : local + 26] = small
    data[central + 24 : central + 28] = small
    archive = tool.Archive(bytes(data), "liar", tool.Caps())
    with pytest.raises(tool.BuildError) as error:
        archive.read("food.csv")
    assert error.value.code == "archive-member-unreadable"


def test_zip_total_size_and_member_count_caps(tool):
    two = make_zip({"a.csv": b"a" * 600_000, "b.csv": b"b" * 600_000})
    with pytest.raises(tool.BuildError) as error:
        tool.Archive(two, "total", tool.Caps(max_archive_bytes=tool.MIB))
    assert error.value.code == "archive-too-large"
    many = make_zip({f"m{i}.csv": b"x" for i in range(5)})
    with pytest.raises(tool.BuildError) as error:
        tool.Archive(many, "many", tool.Caps(max_members=3))
    assert error.value.code == "archive-too-many-members"


def test_members_are_read_by_exact_name_only(tool):
    archive = tool.Archive(make_zip({"dir/food.csv": "a", "dir2/food.csv": "b"}), "z", tool.Caps())
    with pytest.raises(tool.BuildError) as error:
        archive.find("food.csv")
    assert error.value.code == "archive-member-ambiguous"
    with pytest.raises(tool.BuildError) as error:
        archive.read("../food.csv")
    assert error.value.code == "archive-member-missing"


def test_build_never_extracts_archives_to_disk(tool):
    tree = ast.parse(Path(tool.__file__).read_text(encoding="utf-8"))
    called = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    assert not {"extractall", "extract"} & called


def test_row_column_and_cell_caps(tool):
    workbook = make_xlsx([("S", [["a"], ["b"], ["c"], ["d"]])])
    rows = tool.Workbook(workbook, "rows", tool.Caps(max_rows=3)).rows("xl/worksheets/sheet1.xml")
    with pytest.raises(tool.BuildError) as error:
        list(rows)
    assert error.value.code == "too-many-rows"

    wide = make_xlsx([("S", [["x"] * 8])])
    rows = tool.Workbook(wide, "wide", tool.Caps(max_columns=5)).rows("xl/worksheets/sheet1.xml")
    with pytest.raises(tool.BuildError) as error:
        list(rows)
    assert error.value.code == "too-many-columns"

    long_cell = make_xlsx([("S", [["y" * 50]])])
    book = tool.Workbook(long_cell, "long", tool.Caps(max_cell_chars=10))
    with pytest.raises(tool.BuildError) as error:
        list(book.rows("xl/worksheets/sheet1.xml"))
    assert error.value.code == "cell-too-long"

    csv_zip = make_zip({"d/food.csv": "fdc_id,description\n1,abcdefghijklmnop\n"})
    archive = tool.Archive(csv_zip, "csv", tool.Caps())
    with pytest.raises(tool.BuildError) as error:
        list(tool.csv_rows(archive, "food.csv", ("fdc_id",), tool.Caps(max_cell_chars=5)))
    assert error.value.code == "cell-too-long"


def test_xml_with_doctype_or_entities_is_refused(tool):
    doctype = b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa">]>'
    workbook = make_xlsx([("S", [["a"]])], sheet_prefix=doctype)
    with pytest.raises(tool.BuildError) as error:
        list(tool.Workbook(workbook, "dtd", tool.Caps()).rows("xl/worksheets/sheet1.xml"))
    assert error.value.code == "xml-declaration-refused"


def test_cap_breach_refuses_the_whole_build(tool, setup):
    with pytest.raises(tool.BuildError) as error:
        build(tool, setup, caps=tool.Caps(max_rows=6))
    assert error.value.code == "too-many-rows"
    assert not (setup["home"] / "foods").exists() or not any((setup["home"] / "foods").iterdir())


# -- values: three states, energy and carbohydrate basis --------------------------------------


def test_afcd_blank_zero_and_number_stay_distinct(built):
    _summary, food_library = built
    apple = food_library.lookup(ref("afcd", "T001"))
    nutrients = apple["nutrients"]
    assert nutrients["protein_g"] == {
        "per_100g": None, "state": "missing", "unit": "g", "derivation": None
    }
    assert nutrients["fat_g"]["state"] == "blr" and nutrients["fat_g"]["per_100g"] == 0
    assert nutrients["sodium_mg"]["state"] == "blr"
    assert nutrients["fibre_g"] == {
        "per_100g": 2.25, "state": "value", "unit": "g", "derivation": "Analysed"
    }
    # The per-100 g sheet, "with fibre" energy and "without sugar alcohols" carbohydrate.
    assert nutrients["energy_kj"]["per_100g"] == 111
    assert nutrients["carb_g"]["per_100g"] == 12.5
    assert nutrients["saturated_fat_g"]["per_100g"] == 0.5
    assert nutrients["energy_kcal"]["per_100g"] == pytest.approx(111 / 4.184)
    assert apple["energy_basis"] == "afcd_energy_with_dietary_fibre_equated_kj"
    assert apple["carb_basis"] == "afcd_available_carbohydrate_without_sugar_alcohols"
    assert apple["edible_portion_note"] == "92"
    assert library.BLR_LABEL == "0 or below the limit of reporting"


def test_blr_energy_stays_blr_in_kcal(tool):
    stats = tool.Stats()
    assert tool._afcd_value("0", stats) == ("blr", 0.0)
    assert tool._afcd_value(None, stats) == ("missing", None)
    assert tool._afcd_value("tr", stats) == ("missing", None)
    assert stats.unparsed_values == 1
    blr = {"per_100g": 0.0, "state": "blr", "unit": "kJ", "derivation": None}
    assert library._kcal(blr)["state"] == "blr"


def test_usda_energy_basis_order(built):
    _summary, food_library = built
    apples = food_library.lookup(ref("fdc_sr_legacy", "9001"))
    assert apples["energy_basis"] == "fdc_1008_kcal_times_4.184"
    assert apples["nutrients"]["energy_kj"]["per_100g"] == pytest.approx(52 * 4.184)
    assert apples["nutrients"]["energy_kcal"]["per_100g"] == pytest.approx(52)
    spinach = food_library.lookup(ref("fdc_sr_legacy", "9002"))
    assert spinach["energy_basis"] == "fdc_1062_kj"
    assert spinach["nutrients"]["energy_kj"]["per_100g"] == 97
    fuji = food_library.lookup(ref("fdc_foundation", "8001"))
    assert fuji["energy_basis"] == "fdc_2047_atwater_general_kcal_times_4.184"
    assert fuji["nutrients"]["energy_kj"]["per_100g"] == pytest.approx(60 * 4.184)
    beef = food_library.lookup(ref("fdc_sr_legacy", "9003"))
    assert beef["energy_basis"] is None
    assert beef["nutrients"]["energy_kj"]["state"] == "missing"
    assert beef["nutrients"]["energy_kcal"]["state"] == "missing"


def test_usda_available_carbohydrate_basis(built):
    _summary, food_library = built
    apples = food_library.lookup(ref("fdc_sr_legacy", "9001"))
    assert apples["carb_basis"] == "fdc_1005_by_difference_minus_1079_fibre"
    assert apples["nutrients"]["carb_g"]["per_100g"] == pytest.approx(13.8 - 2.4)
    # SR Legacy sugars come from 2000, not 1063.
    assert apples["nutrients"]["sugars_g"]["per_100g"] == 10.4
    spinach = food_library.lookup(ref("fdc_sr_legacy", "9002"))
    carbohydrate = spinach["nutrients"]["carb_g"]
    # 1005 minus 1079 below 0: the inputs disagree, so the value is missing, never 0.
    assert carbohydrate["per_100g"] is None and carbohydrate["state"] == "missing"
    assert carbohydrate["derivation"] == "FDC 1005 minus 1079 was negative; stored as missing"
    assert library.planning_nutrients(spinach)["nutrients"]["carb_g"] == {
        "amount": None, "state": "missing"
    }
    assert spinach["nutrients"]["protein_g"]["state"] == "missing"  # blank amount
    beef = food_library.lookup(ref("fdc_sr_legacy", "9003"))  # no fibre value
    assert beef["carb_basis"] is None
    assert beef["nutrients"]["carb_g"]["state"] == "missing"
    fuji = food_library.lookup(ref("fdc_foundation", "8001"))
    assert fuji["nutrients"]["carb_g"]["state"] == "missing"
    assert fuji["nutrients"]["sugars_g"]["per_100g"] == 11


def test_usda_lists_and_measures(built):
    summary, food_library = built
    assert food_library.lookup(ref("fdc_foundation", "8002")) is None  # not in the list file
    assert food_library.lookup(ref("fdc_sr_legacy", "99999")) is None
    assert food_library.lookup(ref("fdc_sr_legacy", "9001"))["measures"] == [
        {"label": "1 cup, sliced", "grams": 109.0}
    ]
    assert food_library.lookup(ref("fdc_foundation", "8001"))["measures"] == [
        {"label": "1 cup sliced", "grams": 110.0}
    ]
    assert food_library.lookup(ref("afcd", "T001"))["measures"] == []
    assert summary["values"]["negative_carb_stored_as_missing"] == 1
    assert "negative_carb_stored_as_0" not in summary["values"]


# -- allergens and supplements ----------------------------------------------------------------


def test_allergen_classification_and_fail_closed(built):
    _summary, food_library = built
    apple = food_library.allergens(ref("afcd", "T001"))
    assert apple["status"] == "classified" and apple["basis"] == "rule:fruit"
    assert set(apple["allergens"].values()) == {"none_known"}
    milk = food_library.allergens(ref("afcd", "T002"))
    assert milk["allergens"]["milk"] == "contains"
    assert [k for k, v in milk["allergens"].items() if v != "none_known"] == ["milk"]
    for key in ("T005", "T007"):  # no rule, and a word outside the rule ("dried")
        unknown = food_library.allergens(ref("afcd", key))
        assert unknown["status"] == "uncertain"
        assert set(unknown["allergens"].values()) == {"uncertain"}
    assert food_library.allergens(ref("fdc_sr_legacy", "9001"))["basis"] == "rule:fruit"
    assert food_library.allergens(ref("fdc_sr_legacy", "9003"))["basis"] == "rule:meat"


def test_recipes_are_uncertain_unless_every_ingredient_is_classified(built):
    _summary, food_library = built
    smoothie = food_library.allergens(ref("afcd", "T003"))
    assert smoothie["basis"] == "recipe" and smoothie["allergens"]["milk"] == "contains"
    mix = food_library.allergens(ref("afcd", "T004"))  # one ingredient is unclassified
    assert mix["status"] == "uncertain"
    assert set(mix["allergens"].values()) == {"uncertain"}


def test_conflicts_fail_closed(built):
    _summary, food_library = built
    assert food_library.conflicts(ref("afcd", "T001"), {"milk", "egg"}) is False
    assert food_library.conflicts(ref("afcd", "T003"), ["milk"]) is True
    assert food_library.conflicts(ref("afcd", "T005"), {"sesame"}) is True
    assert food_library.conflicts(ref("afcd", "T999"), {"sesame"}) is True
    with pytest.raises(library.FoodQueryError):
        food_library.conflicts(ref("afcd", "T001"), {"celery"})


def test_supplements_are_flagged_and_left_out_of_search(built):
    _summary, food_library = built
    assert food_library.lookup(ref("afcd", "T006"))["is_supplement"] is True
    assert food_library.search("protein powder") == []
    found = food_library.search("protein powder", include_supplements=True)
    assert [item["food_ref"] for item in found] == [ref("afcd", "T006")]


def _write_map(tmp_path: Path, **changes) -> Path:
    data = json.loads(ALLERGEN_MAP_PATH.read_text(encoding="utf-8"))
    data.update(changes)
    path = tmp_path / "map.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_trigger_words_make_a_matching_food_unclassified(tool, tmp_path):
    rules = [{"id": "r", "groups": ["g"], "contains": [], "terms": ["bean", "lupin"]}]
    amap = tool.load_allergen_map(_write_map(tmp_path, rules=rules))
    assert amap.classify("Bean, raw", ["G"]) == (frozenset(), "r")
    assert amap.classify("Bean, lupin", ["G"]) is None  # "lupin" triggers an absent allergen
    assert amap.classify("Bean, raw", ["Other group"]) is None


def test_allergen_map_implies_and_requires(tool):
    amap = tool.load_allergen_map(ALLERGEN_MAP_PATH)
    assert amap.classify("Wheat, whole, raw", ["Cereal grains and pasta"]) == (
        frozenset({"wheat", "gluten_cereals"}),
        "grains",
    )
    assert amap.classify("Fillet, raw", ["Finfish and Shellfish Products"]) is None
    # NUT-02c F1: a prawn contains crustacea and may carry sulphites, so it is classified with
    # sulphites `uncertain` (this test used to pin crustacea alone).
    prawn = amap.classify("Prawn, king, raw", ["Finfish and Shellfish Products"])
    assert prawn[0] == {"crustacea"}
    assert amap.uncertain_for("Prawn, king, raw", prawn[0]) == {"sulphites"}
    assert amap.classify("Egg and cheese", ["Dairy and Egg Products"]) is None


def test_allergen_map_is_closed_and_consistent(tool):
    data = json.loads(ALLERGEN_MAP_PATH.read_text(encoding="utf-8"))
    assert tuple(data["allergens"]) == library.ALLERGENS
    assert set(data["triggers"]) <= set(library.ALLERGENS)
    amap = tool.load_allergen_map(ALLERGEN_MAP_PATH)
    trigger_words = set(amap.triggers)
    assert not trigger_words & amap.neutral
    ids = [rule["id"] for rule in data["rules"]]
    assert len(ids) == len(set(ids))
    for rule in amap.rules:
        for term in rule.terms:
            implied = amap.close(set(rule.contains) | set(rule.term_contains.get(term, ())))
            missing = amap.triggers.get(term, frozenset()) - implied
            assert not missing, (rule.rule_id, term, missing)


# -- NUT-02c: health and food-safety review fixes (F1-F13) -------------------------------------

MEAT_GROUP = "Meat, poultry and game products and dishes"
FISH_GROUP = "Fish and seafood products and dishes"
MILK_GROUP = "Milk products and dishes"
FRUIT_GROUP = "Fruit products and dishes"


def _food(tool, key, name, groups, *, ingredients=()):
    return tool.FoodRecord(
        food_ref=ref("afcd", key),
        source="afcd",
        version="2025-12",
        source_id=key,
        name=name,
        group_path=tuple(groups),
        is_recipe=bool(ingredients),
        ingredients=tuple(ref("afcd", item) for item in ingredients),
    )


def _resolve(tool, *foods):
    amap = tool.load_allergen_map(ALLERGEN_MAP_PATH)
    return tool.resolve_allergens({food.food_ref: food for food in foods}, amap)


def _write_library(tool, tmp_path, foods, allergens) -> Path:
    out = tmp_path / "foods" / "foods-test.sqlite3"
    tool.write_library(
        out,
        synthetic_register(synthetic_inputs()),
        "0" * 64,
        tool.load_allergen_map(ALLERGEN_MAP_PATH),
        foods,
        allergens,
        "test",
        NOW.isoformat(),
        tool.Caps(),
    )
    return out


@pytest.mark.parametrize(
    ("name", "groups", "contains", "uncertain"),
    [
        # F1: crustacea may be treated with sulphites.
        ("Prawn, king, raw", [FISH_GROUP], {"crustacea"}, {"sulphites"}),
        ("Crab, mud, cooked", ["Finfish and Shellfish Products"], {"crustacea"}, {"sulphites"}),
        # F2: Grana-type and similar cheeses may contain egg lysozyme.
        ("Cheese, parmesan", [MILK_GROUP], {"milk"}, {"egg"}),
        ("Cheese, swiss", [MILK_GROUP], {"milk"}, {"egg"}),
        ("Cheese, cheddar", [MILK_GROUP], {"milk"}, set()),
        # F5: grapes may be shipped with sulphite sachets.
        ("Grapes, green, raw", [FRUIT_GROUP], set(), {"sulphites"}),
        # F4: milk powder may carry soy or egg lecithin.
        ("Milk, powder", [MILK_GROUP], None, None),
        ("Milk, cow, powdered", ["Dairy and Egg Products"], None, None),
        # F7: baked beans are a sauced product.
        ("Bean, baked", ["Legume and pulse products and dishes"], None, None),
        ("Beans, baked", ["Vegetables and Vegetable Products"], None, None),
        # F6: a generic word alone does not classify.
        ("Vegetables, frozen", ["Vegetables and Vegetable Products"], None, None),
        ("Vegetable, frozen", ["Vegetables and Vegetable Products"], None, None),
        ("Fruit, raw", ["Fruits and Fruit Juices"], None, None),
        ("Meat, raw", ["Beef Products"], None, None),
        # F3: processed and mixed-dish sub-groups are never classified by name.
        ("Chicken, breast", [MEAT_GROUP, "Processed meat"], None, None),
        ("Beef, silverside", [MEAT_GROUP, "Mixed dishes where beef is the major component"],
         None, None),
        ("Pork, loin", [MEAT_GROUP, "Sausages, frankfurts and saveloys"], None, None),
        ("Salmon, raw", [FISH_GROUP, "Canned fish"], None, None),
        # Still classified.
        # S3: mince may carry illegally added sulphites.
        ("Beef, mince, raw", ["Beef Products"], set(), {"sulphites"}),
        ("Lamb, minced, cooked", [MEAT_GROUP], set(), {"sulphites"}),
        # N1: word-start group matching after the group phrase removals (real-style names).
        ("Beef, rump, raw", [MEAT_GROUP, "Beef, sheep and pork, unprocessed"], set(), set()),
        ("Salmon, raw", [FISH_GROUP, "Fin fish (excluding commercially sterile)"], {"fish"},
         set()),
        ("Beef, rump, raw", [MEAT_GROUP, "Processed meat"], None, None),
        ("Salmon, raw", [FISH_GROUP, "Fish, commercially sterile"], None, None),
        ("Chicken, breast", [MEAT_GROUP, "Poultry"], set(), set()),
        ("Apple, baked", [FRUIT_GROUP], set(), set()),
        ("Salmon, baked", [FISH_GROUP], {"fish"}, set()),
        # NUT-11 S-fixtures: "unflavoured" is not "flavoured" (word start), so it classifies.
        ("Cheese, cheddar", [MILK_GROUP, "Dairy milk, unflavoured"], {"milk"}, set()),
        # Hyphens become spaces, so "freeze-dried" matches "dried" at a word start.
        ("Apple, raw", [FRUIT_GROUP, "Freeze-dried fruit"], None, None),
        # "prepacked" is its own term (map 2026-12-11.4); "packed" is not at its word start.
        ("Apple, raw", [FRUIT_GROUP, "Prepacked fruit"], None, None),
        ("Salmon, raw", [FISH_GROUP, "Fish, prepacked"], None, None),
    ],
)
def test_hidden_allergen_cases_against_the_real_map(tool, name, groups, contains, uncertain):
    food = _food(tool, "H1", name, groups)
    outcome = _resolve(tool, food)[food.food_ref]
    if contains is None:
        assert outcome == tool.UNCLASSIFIED
    else:
        assert outcome.basis.startswith("rule:")
        assert outcome.contains == contains and outcome.uncertain == uncertain


def test_allergen_map_review_fixes_are_in_the_map(tool):
    data = json.loads(ALLERGEN_MAP_PATH.read_text(encoding="utf-8"))
    rules = {rule["id"]: rule for rule in data["rules"]}
    assert data["exclude_group_terms"] == [
        "mixed dish", "dishes where", "processed", "sausage", "frankfurt", "saveloy", "takeaway",
        "homemade", "packed", "prepacked", "canned", "coated", "crumbed", "battered", "dried",
        "preserved", "flavoured", "substitute", "supplement", "formula", "commercial",
        "fast food", "restaurant", "meals",
    ]
    assert "dishes" not in data["exclude_group_terms"]
    crustacea = set(data["triggers"]["crustacea"])
    assert {w for w, a in data["term_uncertain"].items() if a == ["sulphites"]} == crustacea | {
        "grape", "grapes", "mince", "minced", "ground"
    }
    assert data["map_version"] == "2026-12-11.4"
    assert data["remove_group_phrases"] == ["excluding commercially sterile"]
    assert {w for w, a in data["term_uncertain"].items() if a == ["egg"]} == {
        "parmesan", "edam", "gouda", "swiss"
    }
    all_terms = set().union(*(rule["terms"] for rule in data["rules"]))
    assert set(data["term_uncertain"]) <= all_terms
    assert not {"powder", "powdered"} & set(rules["dairy"]["terms"])
    assert "baked" not in data["neutral_terms"]
    assert [rid for rid, rule in rules.items() if "baked" in rule["terms"]] == [
        "fruit", "meat", "seafood"
    ]
    assert "fruit" not in rules["fruit"]["requires_one_of"]
    assert not {"navel", "fuji", "seedless"} & set(rules["fruit"]["requires_one_of"])
    generic = {"vegetable", "leaf", "leaves", "head", "heads", "florets", "stalk", "baby",
               "english", "spring", "snow"}
    assert not generic & set(rules["vegetables"]["requires_one_of"])
    assert set(rules["meat"]["requires_one_of"]) == {
        "beef", "lamb", "mutton", "veal", "pork", "chicken", "turkey", "duck", "kangaroo",
        "venison", "goat", "rabbit",
    }


def test_group_terms_match_at_a_word_start_after_phrase_removal(tool):
    """N1: "unprocessed" is not "processed"; the sterile-excluding phrase is removed first."""
    amap = tool.load_allergen_map(ALLERGEN_MAP_PATH)
    assert not amap.excluded_group(["Beef, sheep and pork, unprocessed"])
    assert not amap.excluded_group(["Fin fish (excluding commercially sterile)"])
    assert amap.excluded_group(["Processed meat"])
    assert amap.excluded_group(["Fish, commercially sterile"])
    assert amap.excluded_group(["Sausages, frankfurts and saveloys"])
    assert amap.excluded_group(["Mixed dishes where poultry or game is the major component"])
    # "packed" is not at the word start of "prepacked"; "prepacked" is its own term (NUT-11).
    assert not tool._excluded("prepacked salad", ("packed",))
    assert amap.excluded_group(["Prepacked salad"])
    assert not amap.excluded_group(["Dairy milk, unflavoured"])  # "flavoured" mid-word
    assert amap.excluded_group(["Freeze-dried fruit"])  # the hyphen becomes a space
    assert tool._excluded("beef sheep and pork unprocessed", ("processed",)) is False


def test_allergen_map_refuses_missing_or_self_excluding_keys(tool, tmp_path):
    with pytest.raises(tool.BuildError) as error:
        tool.load_allergen_map(_write_map(tmp_path, exclude_group_terms=["products"]))
    assert error.value.code == "allergen-map-invalid"  # would disable every rule
    with pytest.raises(tool.BuildError):
        tool.load_allergen_map(_write_map(tmp_path, exclude_group_terms=[]))
    data = json.loads(ALLERGEN_MAP_PATH.read_text(encoding="utf-8"))
    for key in ("exclude_group_terms", "remove_group_phrases", "term_uncertain"):
        changed = {k: v for k, v in data.items() if k != key}
        path = tmp_path / f"no-{key}.json"
        path.write_text(json.dumps(changed), encoding="utf-8")
        with pytest.raises(tool.BuildError) as error:
            tool.load_allergen_map(path)
        assert error.value.code == "allergen-map-invalid"
    with pytest.raises(tool.BuildError):
        tool.load_allergen_map(_write_map(tmp_path, term_uncertain={"prawn": ["celery"]}))


def test_recipe_name_naming_an_absent_allergen_is_unclassified(tool):
    """F8: an ingredient row may be missing; the recipe's own name is checked too."""
    apple = _food(tool, "R1", "Apple, raw", [FRUIT_GROUP])
    walnut = _food(tool, "R2", "Walnuts, raw", ["Seed and nut products and dishes"])
    missing_row = _food(tool, "R3", "Apple and walnut salad", [FRUIT_GROUP], ingredients=["R1"])
    complete = _food(tool, "R4", "Apple and walnut salad", [FRUIT_GROUP],
                     ingredients=["R1", "R2"])
    result = _resolve(tool, apple, walnut, missing_row, complete)
    assert result[missing_row.food_ref] == tool.UNCLASSIFIED
    assert result[complete.food_ref].basis == "recipe"
    assert result[complete.food_ref].contains == {"tree_nuts"}


def test_per_allergen_uncertain_rows_reach_the_read_side(tool, tmp_path):
    """F1, F9, F11: rows, fail-closed reading, notices and labels."""
    prawn = _food(tool, "P1", "Prawn, king, raw", [FISH_GROUP])
    apple = _food(tool, "P2", "Apple, raw", [FRUIT_GROUP])
    salad = _food(tool, "P3", "Prawn and apple salad", [FISH_GROUP], ingredients=["P1", "P2"])
    lost = _food(tool, "P4", "Cheese, cheddar", [MILK_GROUP])
    odd = _food(tool, "P5", "Cheese, cheddar", [MILK_GROUP])
    foods = [prawn, apple, salad, lost, odd]
    allergens = _resolve(tool, *foods)
    # Simulate a build bug: a food that is not classified but has no allergen rows.
    allergens[lost.food_ref] = tool.AllergenResult("unclassified", frozenset())
    allergens[odd.food_ref] = tool.AllergenResult("legacy", frozenset())
    out = _write_library(tool, tmp_path, foods, allergens)
    with library.FoodLibrary.open(out) as food_library:
        result = food_library.allergens(prawn.food_ref)
        assert result["status"] == "classified" and result["basis"] == "rule:seafood"
        assert result["allergens"]["crustacea"] == "contains"
        assert result["allergens"]["sulphites"] == "uncertain"
        assert {k for k, v in result["allergens"].items() if v == "none_known"} == set(
            library.ALLERGENS
        ) - {"crustacea", "sulphites"}
        assert result["notices"] == library.allergen_notices()
        assert result["labels"] == {
            "contains": "Contains (curated allergen map)",
            "none_known": "Not found by the curated allergen map",
            "uncertain": "Not ruled out by the curated allergen map",
        }  # no food-level label: the food is classified
        assert food_library.conflicts(prawn.food_ref, {"sulphites"}) is True
        assert food_library.conflicts(prawn.food_ref, {"milk"}) is False
        # A recipe carries its ingredients' per-allergen uncertainty.
        recipe = food_library.allergens(salad.food_ref)
        assert recipe["basis"] == "recipe" and recipe["allergens"]["sulphites"] == "uncertain"
        assert food_library.conflicts(salad.food_ref, {"sulphites"}) is True
        # F9: no rows, but the basis is not a rule or recipe: uncertain for every allergen.
        for food in (lost, odd):
            unknown = food_library.allergens(food.food_ref)
            assert unknown["status"] == "uncertain"
            assert set(unknown["allergens"].values()) == {"uncertain"}
            assert unknown["labels"]["status_uncertain"] == "Allergens not checked for this food"
            assert food_library.conflicts(food.food_ref, {"milk"}) is True
            assert food_library.conflicts(food.food_ref, set()) is False
        assert food_library.conflicts(apple.food_ref, set()) is False
        assert food_library.lookup(lost.food_ref)["allergens"]["status"] == "uncertain"
        by_ref = {item["food_ref"]: item for item in food_library.search("cheese cheddar")}
        assert by_ref[odd.food_ref]["allergen_status"] == "uncertain"


def test_allergen_notices_are_carried_by_search_and_lookup(built):
    """F11: the N-3 limit notices travel with every allergen and search result."""
    _summary, food_library = built
    assert library.allergen_notices() == {
        "scope": "Only these allergens are checked. Add any other food you react to under "
        "Excluded foods.",
        "cross_contact": "Cross-contact during manufacture or cooking is not checked.",
        "generic_name": "Allergens are inferred from the food's generic name and group in the "
        "source database (AFCD or USDA FoodData Central), not from the label of the product you "
        "buy.",
        "plan_filter": "Filtered using your allergy and food entries and a curated allergen map. "
        "Not a guarantee; check labels. Cross-contact is not checked.",
        "pattern": "Eating pattern is judged from the food's generic name and group. Ingredients "
        "such as animal rennet or gelatine are not checked; check labels.",
        "intolerance": "Lactose is filtered as milk and gluten as wheat, barley, oats and rye, so "
        "lactose-free and gluten-free products are left out too. Cross-contact is not checked.",
    }
    for item in food_library.search("apple"):
        assert item["allergen_notices"] == library.allergen_notices()
    record = food_library.lookup(ref("afcd", "T001"))
    assert record["allergens"]["notices"] == library.allergen_notices()
    assert library.CONTAINS_LABEL == "Contains (curated allergen map)"
    assert library.NONE_KNOWN_LABEL == "Not found by the curated allergen map"
    assert library.UNCERTAIN_LABEL == "Not ruled out by the curated allergen map"
    assert library.UNCLASSIFIED_LABEL == "Allergens not checked for this food"
    assert "status_uncertain" not in record["allergens"]["labels"]  # T001 is classified
    dried = food_library.lookup(ref("afcd", "T007"))["allergens"]
    assert dried["status"] == "uncertain"
    assert dried["labels"]["status_uncertain"] == library.UNCLASSIFIED_LABEL


@pytest.mark.parametrize(
    ("name", "groups", "expected"),
    [
        ("Beverage, protein powder, chocolate", ["Beverages"], True),
        ("Protein-powder, whey", ["Beverages"], True),
        ("Meal replacement drink, vanilla", ["Beverages"], True),
        ("Shake, meal-replacement", ["Beverages"], True),
        ("Infant formula, powder", ["Baby Foods"], True),
        ("Multivitamin", ["Dietary supplements"], True),
        ("Milk, powder", ["Dairy and Egg Products"], False),
        ("Apple, raw", ["Fruits and Fruit Juices"], False),
    ],
)
def test_supplement_detection_includes_protein_powders_and_meal_replacements(
    tool, name, groups, expected
):
    """F12: `lookup()` exposes `is_supplement`, so planners can refuse these foods."""
    assert tool._is_supplement(name, groups) is expected


# -- read side --------------------------------------------------------------------------------


def test_search_orders_by_source_priority(built):
    _summary, food_library = built
    names = [(item["source"], item["name"]) for item in food_library.search("apple")]
    assert [source for source, _name in names][:2] == ["afcd", "afcd"]
    sources = [source for source, _name in names]
    assert sources.index("fdc_sr_legacy") < sources.index("fdc_foundation")
    assert food_library.search("apple red raw", limit=1)[0]["name"] == "Apple, red, raw"
    assert food_library.search("%") == []
    assert food_library.search("_") == []


@pytest.mark.parametrize(
    ("query", "limit"),
    [("", 5), ("   ", 5), ("a " * 9, 5), ("x" * 81, 5), (7, 5), ("apple", 0), ("apple", 51),
     ("apple", True)],
)
def test_search_rejects_bad_input(built, query, limit):
    _summary, food_library = built
    with pytest.raises(library.FoodQueryError):
        food_library.search(query, limit=limit)


@pytest.mark.parametrize("bad", ["", "afcd", "afcd:2025-12:T 1", "x" * 200, None, "a:b:c:d", "a:" + "b" * 41 + ":c"])
def test_lookup_rejects_bad_food_refs(built, bad):
    _summary, food_library = built
    with pytest.raises(library.FoodQueryError):
        food_library.lookup(bad)


def test_sources_carry_the_full_attribution_in_priority_order(built):
    _summary, food_library = built
    sources = food_library.sources()
    assert [item["source"] for item in sources] == ["afcd", "fdc_sr_legacy", "fdc_foundation"]
    register = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
    afcd = next(source for source in register["sources"] if source["id"] == "afcd")
    assert sources[0]["attribution"] == afcd["attribution"]
    assert sources[0]["required_notices"] == afcd["required_notices"]
    assert sources[0]["licence_url"] == afcd["licence"]["instruments"][0]["url"]
    assert sources[0]["licence_link_text"] == "FSANZ Data User Licence Agreement"
    assert sources[0]["version"] == "2025-12"
    assert len(sources[0]["input_sha256"]) == 5
    info = food_library.info()
    assert info["source_priority"] == ["afcd", "fdc_sr_legacy", "fdc_foundation"]
    assert info["allergen_map_version"] == json.loads(ALLERGEN_MAP_PATH.read_text())["map_version"]


def test_library_opens_read_only(built):
    _summary, food_library = built
    with pytest.raises(sqlite3.OperationalError):
        food_library._connection.execute("DELETE FROM food")


def test_open_checks_the_stored_sha256(tool, setup):
    path = Path(build(tool, setup)["path"])
    os.chmod(path, stat.S_IREAD | stat.S_IWRITE)
    with path.open("ab") as handle:
        handle.write(b"\0")
    with pytest.raises(library.FoodLibraryError) as error:
        library.FoodLibrary.open(path)
    assert error.value.code == "food-library-hash-mismatch"


def test_open_refuses_a_missing_or_malformed_sidecar(tool, setup):
    path = Path(build(tool, setup)["path"])
    sidecar = library.sidecar_path(path)
    os.chmod(sidecar, stat.S_IREAD | stat.S_IWRITE)
    sidecar.write_text(f"{'0' * 64}  other.sqlite3\n", encoding="ascii")
    with pytest.raises(library.FoodLibraryError) as error:
        library.FoodLibrary.open(path)
    assert error.value.code == "food-library-sidecar-invalid"
    sidecar.unlink()
    with pytest.raises(library.FoodLibraryError) as error:
        library.FoodLibrary.open(path)
    assert error.value.code == "food-library-sidecar-missing"


def test_latest_library_picks_the_newest_build(tool, setup):
    first = Path(build(tool, setup)["path"])
    second = Path(build(tool, setup, now=datetime(2026, 12, 12, tzinfo=UTC))["path"])
    assert library.latest_library(setup["home"]) == second != first
    assert library.latest_library(setup["tmp"] / "nowhere") is None


def test_read_side_does_not_import_the_build_readers():
    """L5: the workbook and archive readers stay in the build script."""
    forbidden = {"zipfile", "xml", "csv", "scripts", "urllib"}
    source = (CHECKOUT / "src" / "api" / "food_library.py").read_text(encoding="utf-8")
    imported = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert not imported & forbidden
    for path in (CHECKOUT / "src" / "api").rglob("*.py"):
        assert "scripts.food_library" not in path.read_text(encoding="utf-8"), path


def test_formats_match_the_planning_store_contract(built):
    """NUT-04 is the contract: allergen keys, food_ref shape and snapshot nutrient keys."""
    planning_store = importlib.import_module("api.planning_store")
    assert library.ALLERGENS == planning_store.ALLERGENS
    assert library.PLANNING_NUTRIENTS == planning_store.ITEM_NUTRIENTS
    _summary, food_library = built
    for food_ref in (ref("afcd", "T001"), ref("fdc_sr_legacy", "9001")):
        assert planning_store._FOOD_REF.fullmatch(food_ref)
    apple = food_library.lookup(ref("afcd", "T001"))
    snapshot = library.planning_nutrients(apple, grams=50)
    assert snapshot["nutrients"]["energy_kj"] == {"amount": "55.5", "state": "known"}
    assert snapshot["nutrients"]["protein_g"] == {"amount": None, "state": "missing"}
    assert snapshot["nutrients"]["fat_g"] == {"amount": "0", "state": "below_reporting_limit"}
    assert snapshot["nutrients"]["sodium_mg"] == {"amount": "0", "state": "below_reporting_limit"}
    assert set(snapshot) == {"nutrients"}  # no side list: the state carries the meaning
    item = {"food_ref": apple["food_ref"], "food_name": apple["name"], "grams": 50,
            "nutrients": snapshot["nutrients"]}
    assert planning_store._item(item)["nutrients"] == snapshot["nutrients"]
    with pytest.raises(library.FoodQueryError):
        library.planning_nutrients(apple, grams=0)
