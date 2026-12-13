"""Build the local food library from the pinned public datasets (NUT-02).

    python -m scripts.food_library build [--inputs DIR] [--home DIR] [--out FILE]

Inputs and pins. `src/api/nutrition_sources.json` lists each input file with its URL, size and
SHA-256. Without `--inputs`, every build input is downloaded over HTTPS from its pinned URL into
a new, empty temp folder, which is deleted afterwards. With `--inputs`, the files the owner
already downloaded are read from DIR by their register file names, and no network is used.
Either way a file whose size or SHA-256 differs from its pin is refused before it is parsed.

Untrusted archives (L5). The USDA zips and the AFCD workbooks (xlsx is a zip) are read in memory,
member by member and by name, with the standard library. Nothing is extracted to disk. Member
count, member size, total decompressed size, rows, columns and cell length are capped; a breach
refuses the build. XML with a DOCTYPE or ENTITY declaration is refused. No third-party xlsx
reader is used, so no dependency is added.

Output. `<research-home>\\foods\\foods-<build>.sqlite3` by default, outside the checkout
(enforced). The file's SHA-256 is written beside it in `<file>.sha256`; `api.food_library`
checks it on every open. Existing files are never overwritten. The file holds public data only.

Nutrients. Three states per value: `value`, `blr` (AFCD stores results below the limit of
reporting as 0) and `missing` (blank or absent; never turned into 0). AFCD energy is "Energy with
dietary fibre, equated (kJ)" and carbohydrate is "Available carbohydrate, without sugar alcohols".
USDA energy is nutrient 1008 (kcal), else 2047 (Atwater general, kcal), else 1062 (kJ); USDA
available carbohydrate is 1005 (by difference) minus 1079 (total dietary fibre) when both exist;
a negative difference is stored as missing, with the reason in its derivation.
Each food records its `energy_basis` and `carb_basis`.

Exit codes: 0 built; 1 refused (pin mismatch, cap breach, unexpected format, network failure,
output exists or is inside the checkout); 2 usage.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import math
import os
import posixpath
import re
import shutil
import sqlite3
import stat
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
import zlib
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import urlparse
from xml.etree import ElementTree

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "src"))

from api import food_library as library
from api.local_sync import local_path
from api.research.config import DEFAULT_HOME

REGISTER_PATH = _REPO_ROOT / "src" / "api" / "nutrition_sources.json"
ALLERGEN_MAP_PATH = _REPO_ROOT / "src" / "api" / "food_allergens.json"
USER_AGENT = "personal-health-food-library/1"
DOWNLOAD_TIMEOUT_SECONDS = 120
SOURCE_IDS = ("afcd", "fdc_sr_legacy", "fdc_foundation")
AFCD_ROLES = (
    "food_details",
    "nutrient_profiles",
    "recipes",
    "nutrient_details",
    "food_group_information",
)
MIB = 1024 * 1024

EXIT_BUILT = 0
EXIT_REFUSED = 1
EXIT_USAGE = 2


class BuildError(Exception):
    """The build is refused. `code` is stable; `detail` is for the person running the build."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class Caps:
    """Limits for untrusted inputs. The largest real member is about 36 MB (SR Legacy)."""

    max_download_bytes: int = 64 * MIB
    max_members: int = 512
    max_member_bytes: int = 96 * MIB
    max_archive_bytes: int = 256 * MIB
    max_rows: int = 2_000_000
    max_columns: int = 1024
    max_cell_chars: int = 32_767
    max_shared_strings: int = 2_000_000


Fetch = Callable[[str, int], bytes]


# -- register and pins ------------------------------------------------------------------------


def load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def ordered_sources(register: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    sources = sorted(register["sources"], key=lambda source: source["priority"])
    ids = tuple(source["id"] for source in sources)
    if ids != SOURCE_IDS:
        raise BuildError("register-sources-unexpected", ",".join(ids))
    return sources


def build_inputs(register: Mapping[str, Any]) -> list[tuple[str, Mapping[str, Any]]]:
    """(source id, file pin) for every build input, in source priority order."""
    return [
        (source["id"], pin)
        for source in ordered_sources(register)
        for pin in source["files"]
        if pin.get("build_input")
    ]


def _safe_file_name(name: object) -> str:
    if (
        not isinstance(name, str)
        or name in {"", ".", ".."}
        or any(mark in name for mark in ("/", "\\", ":", "\x00"))
    ):
        raise BuildError("register-file-name-invalid", repr(name))
    return name


def check_pin(data: bytes, pin: Mapping[str, Any]) -> None:
    name = pin["file_name"]
    if len(data) != pin["bytes"]:
        raise BuildError("input-size-mismatch", f"{name}: {len(data)} != {pin['bytes']}")
    if hashlib.sha256(data).hexdigest() != pin["sha256"]:
        raise BuildError("input-hash-mismatch", name)


def https_fetch(url: str, max_bytes: int) -> bytes:
    """Download one pinned URL. HTTPS only, same host after redirects, size capped."""
    pinned = urlparse(url)
    if pinned.scheme != "https" or not pinned.hostname:
        raise BuildError("download-url-not-https", url)
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    chunks: list[bytes] = []
    size = 0
    try:
        # The scheme is checked above; the host is checked again after redirects.
        with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT_SECONDS) as response:
            final = urlparse(response.geturl())
            if final.scheme != "https" or final.hostname != pinned.hostname:
                raise BuildError("download-redirected-off-host", response.geturl())
            while chunk := response.read(MIB):
                size += len(chunk)
                if size > max_bytes:
                    raise BuildError("download-too-large", url)
                chunks.append(chunk)
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise BuildError("download-failed", f"{url}: {error}") from error
    return b"".join(chunks)


def download_inputs(
    register: Mapping[str, Any], folder: Path, fetch: Fetch, caps: Caps
) -> dict[tuple[str, str], bytes]:
    """Download each build input into `folder` (new and empty) and check its pin."""
    if any(folder.iterdir()):
        raise BuildError("download-folder-not-empty", str(folder))
    loaded: dict[tuple[str, str], bytes] = {}
    for source_id, pin in build_inputs(register):
        name = _safe_file_name(pin["file_name"])
        limit = min(int(pin["bytes"]), caps.max_download_bytes)
        data = fetch(pin["url"], limit)
        if len(data) > limit:
            raise BuildError("download-too-large", name)
        check_pin(data, pin)
        descriptor = os.open(folder / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as target:
            target.write(data)
        loaded[(source_id, pin["role"])] = data
    return loaded


def read_inputs(
    register: Mapping[str, Any], folder: Path, caps: Caps
) -> dict[tuple[str, str], bytes]:
    """Read the owner's downloaded inputs from `folder` by register file name; check each pin."""
    loaded: dict[tuple[str, str], bytes] = {}
    for source_id, pin in build_inputs(register):
        path = folder / _safe_file_name(pin["file_name"])
        if not path.is_file():
            raise BuildError("input-missing", path.name)
        size = path.stat().st_size
        if size != pin["bytes"] or size > caps.max_download_bytes:
            raise BuildError("input-size-mismatch", f"{path.name}: {size} != {pin['bytes']}")
        data = path.read_bytes()
        check_pin(data, pin)
        loaded[(source_id, pin["role"])] = data
    return loaded


# -- archives (zip and xlsx), read in memory by member name -----------------------------------


class Archive:
    """A zip held in memory. Members are read by exact name; nothing is extracted to disk."""

    def __init__(self, data: bytes, label: str, caps: Caps) -> None:
        self.label = label
        self.caps = caps
        try:
            self._zip = zipfile.ZipFile(io.BytesIO(data))
            infos = self._zip.infolist()
        except (zipfile.BadZipFile, zipfile.LargeZipFile, ValueError) as error:
            raise BuildError("archive-invalid", label) from error
        if len(infos) > caps.max_members:
            raise BuildError("archive-too-many-members", f"{label}: {len(infos)}")
        self._members: dict[str, zipfile.ZipInfo] = {}
        total = 0
        for info in infos:
            if info.filename in self._members:
                raise BuildError("archive-duplicate-member", f"{label}: {info.filename}")
            if info.flag_bits & 0x1:
                raise BuildError("archive-member-encrypted", f"{label}: {info.filename}")
            if info.file_size > caps.max_member_bytes:
                raise BuildError("archive-member-too-large", f"{label}: {info.filename}")
            total += info.file_size
            self._members[info.filename] = info
        if total > caps.max_archive_bytes:
            raise BuildError("archive-too-large", f"{label}: {total}")
        self._read_total = 0

    def has(self, name: str) -> bool:
        return name in self._members

    def find(self, basename: str) -> str | None:
        """The one member whose last path part is `basename`, or None. Two matches refuse."""
        matches = [
            name
            for name in self._members
            if not name.endswith("/") and name.rsplit("/", 1)[-1] == basename
        ]
        if len(matches) > 1:
            raise BuildError("archive-member-ambiguous", f"{self.label}: {basename}")
        return matches[0] if matches else None

    def read(self, name: str) -> bytes:
        info = self._members.get(name)
        if info is None:
            raise BuildError("archive-member-missing", f"{self.label}: {name}")
        chunks: list[bytes] = []
        size = 0
        try:
            with self._zip.open(info) as handle:
                while chunk := handle.read(MIB):
                    size += len(chunk)
                    if size > self.caps.max_member_bytes:
                        raise BuildError("archive-member-too-large", f"{self.label}: {name}")
                    if self._read_total + size > self.caps.max_archive_bytes:
                        raise BuildError("archive-too-large", self.label)
                    chunks.append(chunk)
        except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError) as e:
            raise BuildError("archive-member-unreadable", f"{self.label}: {name}") from e
        self._read_total += size
        return b"".join(chunks)


_XML_DECLARATIONS = re.compile(rb"<!\s*(DOCTYPE|ENTITY)", re.IGNORECASE)
_CELL_REF = re.compile(r"^([A-Z]{1,3})[0-9]*$")
_RELATIONSHIP_ID = "id"


def _local(tag: object) -> str:
    return str(tag).rsplit("}", 1)[-1]


def _guard_xml(data: bytes, label: str) -> None:
    if _XML_DECLARATIONS.search(data):
        raise BuildError("xml-declaration-refused", label)


def _parse_xml(data: bytes, label: str) -> ElementTree.Element:
    _guard_xml(data, label)
    try:
        return ElementTree.fromstring(data)
    except ElementTree.ParseError as error:
        raise BuildError("xml-invalid", label) from error


def _column_index(reference: str) -> int:
    match = _CELL_REF.match(reference)
    if not match:
        raise BuildError("xlsx-cell-reference-invalid", reference)
    index = 0
    for letter in match.group(1):
        index = index * 26 + (ord(letter) - 64)
    return index - 1


def _text_of(element: ElementTree.Element) -> str:
    """Text of a shared string or inline string; phonetic runs are skipped."""
    parts: list[str] = []
    for child in element:
        tag = _local(child.tag)
        if tag == "t":
            parts.append(child.text or "")
        elif tag == "r":
            parts.extend(grand.text or "" for grand in child if _local(grand.tag) == "t")
    return "".join(parts)


class Workbook:
    """A minimal, read-only xlsx reader over `Archive` (values only, no formulas or styles)."""

    def __init__(self, data: bytes, label: str, caps: Caps) -> None:
        self.label = label
        self.caps = caps
        self.archive = Archive(data, label, caps)
        workbook = _parse_xml(self._member("xl/workbook.xml"), label)
        relationships = _parse_xml(self._member("xl/_rels/workbook.xml.rels"), label)
        targets: dict[str, tuple[str, str]] = {}
        for rel in relationships:
            if _local(rel.tag) == "Relationship":
                targets[rel.get("Id", "")] = (rel.get("Type", ""), rel.get("Target", ""))
        self.sheets: list[tuple[str, str]] = []
        for element in workbook.iter():
            if _local(element.tag) != "sheet":
                continue
            rel_id = next(
                (value for key, value in element.attrib.items()
                 if key.startswith("{") and _local(key) == _RELATIONSHIP_ID),
                None,
            )
            if rel_id is None or rel_id not in targets:
                raise BuildError("xlsx-sheet-unresolved", f"{label}: {element.get('name')}")
            self.sheets.append((element.get("name", ""), self._resolve(targets[rel_id][1])))
        shared = [target for kind, target in targets.values() if kind.endswith("/sharedStrings")]
        self._shared_member = self._resolve(shared[0]) if shared else None
        self._shared: list[str] | None = None

    def _member(self, name: str) -> bytes:
        if not self.archive.has(name):
            raise BuildError("xlsx-member-missing", f"{self.label}: {name}")
        return self.archive.read(name)

    def _resolve(self, target: str) -> str:
        target = target.replace("\\", "/")
        path = target[1:] if target.startswith("/") else posixpath.normpath("xl/" + target)
        if path.startswith(("../", "/")) or ":" in path:
            raise BuildError("xlsx-target-invalid", f"{self.label}: {target}")
        return path

    def _check_cell(self, text: str) -> str:
        if len(text) > self.caps.max_cell_chars:
            raise BuildError("cell-too-long", self.label)
        return text

    def _strings(self) -> list[str]:
        if self._shared is not None:
            return self._shared
        strings: list[str] = []
        if self._shared_member is not None and self.archive.has(self._shared_member):
            data = self.archive.read(self._shared_member)
            _guard_xml(data, self.label)
            try:
                for _event, element in ElementTree.iterparse(io.BytesIO(data), events=("end",)):
                    if _local(element.tag) != "si":
                        continue
                    if len(strings) >= self.caps.max_shared_strings:
                        raise BuildError("xlsx-too-many-strings", self.label)
                    strings.append(self._check_cell(_text_of(element)))
                    element.clear()
            except ElementTree.ParseError as error:
                raise BuildError("xml-invalid", self.label) from error
        self._shared = strings
        return strings

    def _cell(self, cell: ElementTree.Element) -> str | None:
        kind = cell.get("t")
        value: str | None = None
        for child in cell:
            tag = _local(child.tag)
            if tag == "v":
                value = child.text
            elif tag == "is":
                value = _text_of(child)
        if value is None or kind == "e":
            return None
        if kind == "s":
            strings = self._strings()
            try:
                value = strings[int(value)]
            except (ValueError, IndexError) as error:
                raise BuildError("xlsx-shared-string-invalid", self.label) from error
        text = self._check_cell(value).strip()
        return text or None

    def rows(self, member: str) -> Iterator[list[str | None]]:
        data = self.archive.read(member)
        _guard_xml(data, self.label)
        count = 0
        try:
            for _event, element in ElementTree.iterparse(io.BytesIO(data), events=("end",)):
                if _local(element.tag) != "row":
                    continue
                count += 1
                if count > self.caps.max_rows:
                    raise BuildError("too-many-rows", self.label)
                values: dict[int, str | None] = {}
                next_column = 0
                for cell in element:
                    if _local(cell.tag) != "c":
                        continue
                    reference = cell.get("r")
                    column = _column_index(reference) if reference else next_column
                    if column >= self.caps.max_columns:
                        raise BuildError("too-many-columns", self.label)
                    next_column = column + 1
                    values[column] = self._cell(cell)
                element.clear()
                width = max(values) + 1 if values else 0
                yield [values.get(index) for index in range(width)]
        except ElementTree.ParseError as error:
            raise BuildError("xml-invalid", self.label) from error


# -- tables -----------------------------------------------------------------------------------

Predicate = Callable[[str], bool]
HEADER_SCAN_ROWS = 30
# Explanatory sheets list column names down a column; they are never data tables.
SKIPPED_SHEETS = frozenset({"contents", "notes", "read me", "readme"})


def normalise_header(text: str | None) -> str:
    return " ".join((text or "").lower().split())


def _equals(*names: str) -> Predicate:
    return lambda header: header in names


def _pattern(expression: str) -> Predicate:
    compiled = re.compile(expression)
    return lambda header: bool(compiled.match(header))


@dataclass
class Table:
    sheet: str
    columns: dict[str, int]
    rows: Iterator[list[str | None]]

    def value(self, row: list[str | None], key: str) -> str | None:
        index = self.columns.get(key)
        if index is None or index >= len(row):
            return None
        return row[index]


def find_table(
    workbook: Workbook,
    required: Mapping[str, Predicate],
    optional: Mapping[str, Predicate] | None = None,
    sheet_filter: Callable[[str], bool] | None = None,
) -> Table | None:
    """The first sheet whose header row (within the first rows) has every required column."""
    optional = optional or {}
    for sheet_name, member in workbook.sheets:
        if normalise_header(sheet_name) in SKIPPED_SHEETS:
            continue
        if sheet_filter is not None and not sheet_filter(sheet_name):
            continue
        rows = workbook.rows(member)
        for _ in range(HEADER_SCAN_ROWS):
            row = next(rows, None)
            if row is None:
                break
            headers = [normalise_header(cell) for cell in row]
            found = {key: [i for i, h in enumerate(headers) if test(h)] for key, test in
                     required.items()}
            if not all(found.values()):
                continue
            columns: dict[str, int] = {}
            for key, test in {**required, **optional}.items():
                matches = found.get(key) or [i for i, h in enumerate(headers) if test(h)]
                if len(matches) > 1:
                    raise BuildError("column-ambiguous", f"{workbook.label}: {key}")
                if matches:
                    columns[key] = matches[0]
            return Table(sheet_name, columns, rows)
    return None


def require_table(
    workbook: Workbook,
    required: Mapping[str, Predicate],
    optional: Mapping[str, Predicate] | None = None,
    sheet_filter: Callable[[str], bool] | None = None,
) -> Table:
    table = find_table(workbook, required, optional, sheet_filter)
    if table is None:
        raise BuildError(
            "table-not-found",
            f"{workbook.label}: no sheet has columns {', '.join(sorted(required))}",
        )
    return table


def csv_rows(
    archive: Archive, basename: str, required: Sequence[str], caps: Caps
) -> Iterator[dict[str, str]]:
    member = archive.find(basename)
    if member is None:
        raise BuildError("archive-member-missing", f"{archive.label}: {basename}")
    text = io.TextIOWrapper(io.BytesIO(archive.read(member)), encoding="utf-8-sig", newline="")
    reader = csv.reader(text)
    try:
        header = next(reader, None)
        if header is None:
            raise BuildError("csv-empty", f"{archive.label}: {basename}")
        if len(header) > caps.max_columns:
            raise BuildError("too-many-columns", f"{archive.label}: {basename}")
        missing = [name for name in required if name not in header]
        if missing:
            raise BuildError("csv-columns-missing", f"{basename}: {', '.join(missing)}")
        for count, row in enumerate(reader, start=1):
            if count > caps.max_rows:
                raise BuildError("too-many-rows", f"{archive.label}: {basename}")
            if len(row) > caps.max_columns:
                raise BuildError("too-many-columns", f"{archive.label}: {basename}")
            for cell in row:
                if len(cell) > caps.max_cell_chars:
                    raise BuildError("cell-too-long", f"{archive.label}: {basename}")
            yield dict(zip(header, row, strict=False))
    except (csv.Error, UnicodeDecodeError) as error:
        raise BuildError("csv-invalid", f"{archive.label}: {basename}") from error


# -- food records -----------------------------------------------------------------------------

_SOURCE_KEY = re.compile(r"^[0-9A-Za-z.\-_]{1,40}$")


@dataclass
class FoodRecord:
    food_ref: str
    source: str
    version: str
    source_id: str
    name: str
    group_path: tuple[str, ...] = ()
    is_supplement: bool = False
    derivation: str | None = None
    is_recipe: bool = False
    ingredients: tuple[str, ...] = ()
    nutrients: dict[str, tuple[str, float | None, str | None]] = field(default_factory=dict)
    energy_basis: str | None = None
    carb_basis: str | None = None
    edible_portion_note: str | None = None
    measures: list[tuple[str, float]] = field(default_factory=list)

    @property
    def food_group(self) -> str | None:
        return self.group_path[-1] if self.group_path else None


@dataclass
class Stats:
    foods: dict[str, int] = field(default_factory=dict)
    skipped_rows: dict[str, int] = field(default_factory=dict)
    unparsed_values: int = 0
    blr_values: int = 0
    missing_values: int = 0
    negative_carb_stored_as_missing: int = 0
    duplicate_values: int = 0
    warnings: list[str] = field(default_factory=list)

    def skip(self, source: str) -> None:
        self.skipped_rows[source] = self.skipped_rows.get(source, 0) + 1


def _number(text: str | None, stats: Stats) -> float | None:
    """A finite, non-negative number, or None. Text that is not a number counts as unparsed."""
    if text is None or not text.strip():
        return None
    try:
        value = float(text)
    except ValueError:
        stats.unparsed_values += 1
        return None
    if not math.isfinite(value) or value < 0:
        stats.unparsed_values += 1
        return None
    return value


def _code(text: str | None) -> str | None:
    if text is None:
        return None
    text = text.strip()
    if re.fullmatch(r"\d+\.0+", text):
        text = text.split(".", 1)[0]
    return text or None


SUPPLEMENT_WORDS = ("supplement", "formula", "protein powder", "meal replacement")


def _is_supplement(name: str, group_path: Sequence[str]) -> bool:
    """Supplements, formulas, protein powders and meal replacements (NUT-02c F12).

    They stay in the library, flagged, so search can hide them and planners can refuse them.
    """
    texts = [_words(text) for text in (name, *group_path)]
    return any(word in text for text in texts for word in SUPPLEMENT_WORDS)


# -- AFCD -------------------------------------------------------------------------------------

AFCD_ENERGY_BASIS = "afcd_energy_with_dietary_fibre_equated_kj"
AFCD_CARB_BASIS = "afcd_available_carbohydrate_without_sugar_alcohols"
AFCD_NUTRIENT_COLUMNS: dict[str, Predicate] = {
    "energy_kj": _pattern(r"^energy with dietary fibre, equated \(kj\)$"),
    "protein_g": _pattern(r"^protein( \(g\))?$"),
    "fat_g": _pattern(r"^fat,? total( \(g\))?$"),
    "saturated_fat_g": _pattern(r"^total saturated fatty acids,? equated( \(g\))?$"),
    "carb_g": _pattern(r"^available carbohydrate,? without sugar alcohols( \(g\))?$"),
    "sugars_g": _pattern(r"^total sugars( \(g\))?$"),
    "fibre_g": _pattern(r"^total dietary fibre( \(g\))?$"),
    "sodium_mg": _pattern(r"^sodium \(na\) \(mg\)$"),
}
AFCD_KEY = _equals("public food key")
AFCD_NAME = _equals("food name")
AFCD_CLASSIFICATION = _equals("classification", "classification id", "classification code")
AFCD_CLASSIFICATION_NAME = _equals(
    "classification name", "food group name", "classification description", "food group"
)
AFCD_DERIVATION = _equals("derivation")
AFCD_PORTION = _pattern(r"^analysed portion")
AFCD_RECIPE_KEY = _equals("public food key", "recipe public food key", "recipe key")
AFCD_INGREDIENT_KEY = _pattern(r"^ingredient .*key$")


def _per_100g_sheet(name: str) -> bool:
    text = normalise_header(name).replace(" ", "")
    return "per100g" in text and "ml" not in text


def _afcd_value(text: str | None, stats: Stats) -> tuple[str, float | None]:
    value = _number(text, stats)
    if value is None:
        stats.missing_values += 1
        return "missing", None
    if value == 0:
        stats.blr_values += 1
        return "blr", 0.0
    return "value", value


def parse_afcd(
    inputs: Mapping[str, bytes], version: str, caps: Caps, stats: Stats
) -> list[FoodRecord]:
    for role in AFCD_ROLES:
        if role not in inputs:
            raise BuildError("input-missing", f"afcd {role}")
    groups = _afcd_groups(Workbook(inputs["food_group_information"], "AFCD food groups", caps))
    details = _afcd_details(Workbook(inputs["food_details"], "AFCD food details", caps))
    recipes = _afcd_recipes(Workbook(inputs["recipes"], "AFCD recipes", caps), stats)
    profiles = Workbook(inputs["nutrient_profiles"], "AFCD nutrient profiles", caps)
    table = require_table(
        profiles,
        {"key": AFCD_KEY, "name": AFCD_NAME, **AFCD_NUTRIENT_COLUMNS},
        {"classification": AFCD_CLASSIFICATION, "derivation": AFCD_DERIVATION},
        sheet_filter=_per_100g_sheet,
    )
    foods: list[FoodRecord] = []
    seen: set[str] = set()
    for row in table.rows:
        key = table.value(row, "key")
        name = table.value(row, "name")
        if key is None and name is None:
            continue
        if key is None or name is None or not _SOURCE_KEY.match(key):
            stats.skip("afcd")
            continue
        if key in seen:
            raise BuildError("duplicate-food-key", f"afcd {key}")
        seen.add(key)
        detail = details.get(key, {})
        code = _code(detail.get("classification") or table.value(row, "classification"))
        group_path = _group_path(code, groups, detail.get("classification_name"))
        derivation = detail.get("derivation") or table.value(row, "derivation")
        nutrients: dict[str, tuple[str, float | None, str | None]] = {}
        for nutrient in AFCD_NUTRIENT_COLUMNS:
            state, value = _afcd_value(table.value(row, nutrient), stats)
            nutrients[nutrient] = (state, value, None if state == "missing" else derivation)
        ingredients = tuple(f"afcd:{version}:{item}" for item in sorted(recipes.get(key, ())))
        foods.append(
            FoodRecord(
                food_ref=f"afcd:{version}:{key}",
                source="afcd",
                version=version,
                source_id=key,
                name=name,
                group_path=group_path,
                is_supplement=_is_supplement(name, group_path),
                derivation=derivation,
                is_recipe=key in recipes or normalise_header(derivation).startswith("recipe"),
                ingredients=ingredients,
                nutrients=nutrients,
                energy_basis=AFCD_ENERGY_BASIS,
                carb_basis=AFCD_CARB_BASIS,
                edible_portion_note=detail.get("portion"),
            )
        )
    if not foods:
        raise BuildError("source-empty", "afcd")
    return foods


def _afcd_groups(workbook: Workbook) -> dict[str, str]:
    table = require_table(
        workbook, {"code": AFCD_CLASSIFICATION, "name": AFCD_CLASSIFICATION_NAME}
    )
    groups: dict[str, str] = {}
    for row in table.rows:
        code = _code(table.value(row, "code"))
        name = table.value(row, "name")
        if code and name:
            groups.setdefault(code, name)
    if not groups:
        raise BuildError("source-empty", "afcd food groups")
    return groups


def _group_path(
    code: str | None, groups: Mapping[str, str], fallback: str | None
) -> tuple[str, ...]:
    path: list[str] = []
    if code:
        for length in range(1, len(code) + 1):
            name = groups.get(code[:length])
            if name and name not in path:
                path.append(name)
    if fallback and fallback not in path:
        path.append(fallback)
    return tuple(path)


def _afcd_details(workbook: Workbook) -> dict[str, dict[str, str | None]]:
    # Key and name in one row: a header row, not a list of column definitions.
    table = require_table(
        workbook,
        {"key": AFCD_KEY, "name": AFCD_NAME},
        {
            "classification": AFCD_CLASSIFICATION,
            "classification_name": AFCD_CLASSIFICATION_NAME,
            "derivation": AFCD_DERIVATION,
            "portion": AFCD_PORTION,
        },
    )
    details: dict[str, dict[str, str | None]] = {}
    for row in table.rows:
        key = table.value(row, "key")
        if key is None:
            continue
        details.setdefault(
            key,
            {name: table.value(row, name) for name in
             ("classification", "classification_name", "derivation", "portion")},
        )
    return details


def _afcd_recipes(workbook: Workbook, stats: Stats) -> dict[str, set[str]]:
    table = find_table(workbook, {"recipe": AFCD_RECIPE_KEY, "ingredient": AFCD_INGREDIENT_KEY})
    if table is None:
        stats.warnings.append(
            "afcd-recipes-table-not-found: every recipe-derived food is allergen-uncertain"
        )
        return {}
    recipes: dict[str, set[str]] = {}
    for row in table.rows:
        recipe = table.value(row, "recipe")
        ingredient = table.value(row, "ingredient")
        if recipe is None:
            continue
        items = recipes.setdefault(recipe, set())
        # A row without an ingredient key cannot be classified, so it keeps the recipe uncertain.
        items.add(ingredient if ingredient and _SOURCE_KEY.match(ingredient) else "?")
    return recipes


# -- USDA FoodData Central --------------------------------------------------------------------

FDC_NUTRIENTS: dict[int, str] = {
    1003: "g",
    1004: "g",
    1005: "g",
    1008: "kcal",
    1062: "kj",
    1063: "g",
    1079: "g",
    1093: "mg",
    1258: "g",
    2000: "g",
    2047: "kcal",
}
FDC_DIRECT = {1003: "protein_g", 1004: "fat_g", 1258: "saturated_fat_g", 1079: "fibre_g",
              1093: "sodium_mg"}
FDC_LIST_FILE = {"fdc_sr_legacy": "sr_legacy_food.csv", "fdc_foundation": "foundation_food.csv"}


def parse_fdc(
    data: bytes, source: str, version: str, caps: Caps, stats: Stats
) -> list[FoodRecord]:
    label = f"FDC {source}"
    archive = Archive(data, label, caps)
    listed = {
        row["fdc_id"].strip()
        for row in csv_rows(archive, FDC_LIST_FILE[source], ("fdc_id",), caps)
        if row.get("fdc_id", "").strip()
    }
    categories = {
        row["id"].strip(): row["description"].strip()
        for row in csv_rows(archive, "food_category.csv", ("id", "description"), caps)
    }
    units: dict[int, str] = {}
    for row in csv_rows(archive, "nutrient.csv", ("id", "unit_name"), caps):
        try:
            nutrient_id = int(row["id"])
        except ValueError:
            continue
        if nutrient_id in FDC_NUTRIENTS:
            unit = row["unit_name"].strip().lower()
            if unit != FDC_NUTRIENTS[nutrient_id]:
                raise BuildError("fdc-unit-unexpected", f"{source} {nutrient_id}: {unit}")
            units[nutrient_id] = unit
    foods: dict[str, FoodRecord] = {}
    for row in csv_rows(archive, "food.csv", ("fdc_id", "description", "food_category_id"), caps):
        fdc_id = row["fdc_id"].strip()
        if fdc_id not in listed:
            continue
        name = row["description"].strip()
        if not name or not _SOURCE_KEY.match(fdc_id):
            stats.skip(source)
            continue
        if fdc_id in foods:
            raise BuildError("duplicate-food-key", f"{source} {fdc_id}")
        category = categories.get(row["food_category_id"].strip())
        group_path = (category,) if category else ()
        foods[fdc_id] = FoodRecord(
            food_ref=f"{source}:{version}:{fdc_id}",
            source=source,
            version=version,
            source_id=fdc_id,
            name=name,
            group_path=group_path,
            is_supplement=_is_supplement(name, group_path),
        )
    unlisted = len(listed - set(foods))
    if unlisted:
        stats.skipped_rows[source] = stats.skipped_rows.get(source, 0) + unlisted
    amounts: dict[str, dict[int, float | None]] = {}
    for row in csv_rows(archive, "food_nutrient.csv", ("fdc_id", "nutrient_id", "amount"), caps):
        fdc_id = row["fdc_id"].strip()
        if fdc_id not in foods:
            continue
        try:
            nutrient_id = int(row["nutrient_id"])
        except ValueError:
            continue
        if nutrient_id not in units:
            continue
        values = amounts.setdefault(fdc_id, {})
        if nutrient_id in values:
            stats.duplicate_values += 1
            continue
        values[nutrient_id] = _number(row["amount"], stats)
    for fdc_id, food in foods.items():
        _fdc_nutrients(food, amounts.get(fdc_id, {}), stats)
    _fdc_measures(archive, foods, caps, stats)
    if not foods:
        raise BuildError("source-empty", source)
    return list(foods.values())


def _fdc_nutrients(food: FoodRecord, values: Mapping[int, float | None], stats: Stats) -> None:
    def put(key: str, value: float | None, derivation: str | None) -> None:
        if value is None:
            stats.missing_values += 1
            food.nutrients[key] = ("missing", None, None)
        else:
            food.nutrients[key] = ("value", value, derivation)

    for nutrient_id, key in FDC_DIRECT.items():
        put(key, values.get(nutrient_id), f"FDC nutrient {nutrient_id}")
    if values.get(2000) is not None:
        put("sugars_g", values[2000], "FDC nutrient 2000")
    else:
        put("sugars_g", values.get(1063), "FDC nutrient 1063")

    if values.get(1008) is not None:
        food.energy_basis = "fdc_1008_kcal_times_4.184"
        put("energy_kj", values[1008] * library.KJ_PER_KCAL, "FDC nutrient 1008 (kcal) x 4.184")
    elif values.get(2047) is not None:
        food.energy_basis = "fdc_2047_atwater_general_kcal_times_4.184"
        put("energy_kj", values[2047] * library.KJ_PER_KCAL, "FDC nutrient 2047 (kcal) x 4.184")
    elif values.get(1062) is not None:
        food.energy_basis = "fdc_1062_kj"
        put("energy_kj", values[1062], "FDC nutrient 1062 (kJ)")
    else:
        put("energy_kj", None, None)

    by_difference = values.get(1005)
    fibre = values.get(1079)
    if by_difference is not None and fibre is not None:
        food.carb_basis = "fdc_1005_by_difference_minus_1079_fibre"
        available = by_difference - fibre
        if available < 0:
            # The inputs disagree; store missing with the reason rather than invent a value.
            stats.negative_carb_stored_as_missing += 1
            stats.missing_values += 1
            food.nutrients["carb_g"] = (
                "missing",
                None,
                "FDC 1005 minus 1079 was negative; stored as missing",
            )
        else:
            put("carb_g", available, "FDC 1005 minus 1079")
    else:
        put("carb_g", None, None)


def _fdc_measures(
    archive: Archive, foods: Mapping[str, FoodRecord], caps: Caps, stats: Stats
) -> None:
    if archive.find("food_portion.csv") is None:
        return
    unit_names: dict[str, str] = {}
    if archive.find("measure_unit.csv") is not None:
        for row in csv_rows(archive, "measure_unit.csv", ("id", "name"), caps):
            unit_names[row["id"].strip()] = row["name"].strip()
    for row in csv_rows(archive, "food_portion.csv", ("fdc_id", "gram_weight"), caps):
        food = foods.get(row["fdc_id"].strip())
        grams = _number(row.get("gram_weight"), stats)
        if food is None or grams is None or grams <= 0:
            continue
        parts: list[str] = []
        amount = _number(row.get("amount"), stats)
        if amount is not None:
            parts.append(f"{amount:g}")
        unit = unit_names.get((row.get("measure_unit_id") or "").strip(), "")
        if unit and unit.lower() != "undetermined":
            parts.append(unit)
        for key in ("modifier", "portion_description"):
            text = (row.get(key) or "").strip()
            if text and text not in parts:
                parts.append(text)
        label = " ".join(parts).strip()[:200]
        if label:
            food.measures.append((label, grams))


# -- allergens --------------------------------------------------------------------------------


def _words(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text.lower()).split())


@dataclass(frozen=True)
class AllergenRule:
    rule_id: str
    groups: frozenset[str]
    contains: frozenset[str]
    terms: frozenset[str]
    term_contains: Mapping[str, frozenset[str]]
    requires_one_of: frozenset[str]

    def match(self, tokens: Sequence[str], neutral: frozenset[str]) -> frozenset[str] | None:
        found: set[str] = set(self.contains)
        has_term = False
        for token in tokens:
            if token in self.terms:
                has_term = True
                found |= self.term_contains.get(token, frozenset())
            elif token in neutral or token.isdigit():
                continue
            else:
                return None
        if not has_term:
            return None
        if self.requires_one_of and not self.requires_one_of & set(tokens):
            return None
        return frozenset(found)


class AllergenResult(NamedTuple):
    """One food's allergen outcome.

    `contains` is None when the food is unclassified (uncertain for every allergen). For a
    classified food, `uncertain` holds the allergens a name word may hide (`term_uncertain`).
    """

    basis: str
    contains: frozenset[str] | None
    uncertain: frozenset[str] = frozenset()


UNCLASSIFIED = AllergenResult("unclassified", None)


@dataclass(frozen=True)
class AllergenMap:
    version: str
    sha256: str
    implies: Mapping[str, frozenset[str]]
    remove_phrases: tuple[str, ...]
    neutral: frozenset[str]
    triggers: Mapping[str, frozenset[str]]
    rules: tuple[AllergenRule, ...]
    exclude_group_terms: tuple[str, ...] = ()
    term_uncertain: Mapping[str, frozenset[str]] = field(default_factory=dict)
    remove_group_phrases: tuple[str, ...] = ()

    def tokens(self, name: str) -> list[str]:
        return _remove_phrases(_words(name), self.remove_phrases).split()

    def excluded_group(self, group_path: Sequence[str]) -> bool:
        """True when any group on the path is a mixed-dish, processed or similar group (F3).

        A term matches at the start of a word (`processed` matches "Processed meat" but not
        "unprocessed"), after the `remove_group_phrases` removals (NUT-02d N1).
        """
        return any(
            _excluded(_remove_phrases(_words(group), self.remove_group_phrases),
                      self.exclude_group_terms)
            for group in group_path
        )

    def uncertain_for(self, name: str, contains: frozenset[str]) -> frozenset[str]:
        """Allergens a word of `name` may hide (`term_uncertain`), less those it contains."""
        found: set[str] = set()
        for token in self.tokens(name):
            found |= self.term_uncertain.get(token, frozenset())
        return self.close(found) - contains

    def classify(self, name: str, group_path: Sequence[str]) -> tuple[frozenset[str], str] | None:
        """(allergens, rule ids) when one or more rules fully classify the food, else None.

        A food under an excluded group (mixed dishes, processed foods and similar) is never
        classified by its name (N-3 b); an AFCD recipe can still resolve through its ingredients.
        """
        if self.excluded_group(group_path):
            return None
        groups = {_words(group) for group in group_path}
        tokens = self.tokens(name)
        matched: list[tuple[str, frozenset[str]]] = []
        for rule in self.rules:
            if not groups & rule.groups:
                continue
            result = rule.match(tokens, self.neutral)
            if result is not None:
                matched.append((rule.rule_id, result))
        if not matched:
            return None
        contains = self.close(set().union(*(found for _rule, found in matched)))
        for token in tokens:
            if self.triggers.get(token, frozenset()) - contains:
                return None
        return contains, "+".join(rule_id for rule_id, _found in matched)

    def close(self, allergens: set[str]) -> frozenset[str]:
        result = set(allergens)
        for allergen in list(result):
            result |= self.implies.get(allergen, frozenset())
        return frozenset(result)


def _remove_phrases(text: str, phrases: Sequence[str]) -> str:
    """`text` (already `_words`) without any of `phrases`, matched as whole words."""
    text = f" {text} "
    changed = True
    while changed:
        changed = False
        for phrase in phrases:
            marker = f" {phrase} "
            if marker in text:
                text = text.replace(marker, " ")
                changed = True
    return " ".join(text.split())


def _excluded(group_words: str, terms: Sequence[str]) -> bool:
    """True when a term starts at a word start in `group_words` (`\\bterm`)."""
    return any(re.search(rf"\b{re.escape(term)}", group_words) for term in terms)


def load_allergen_map(path: Path) -> AllergenMap:
    raw = path.read_bytes()
    data = json.loads(raw)
    allergens = tuple(data["allergens"])
    if allergens != library.ALLERGENS:
        raise BuildError("allergen-map-invalid", "allergen list differs from the closed set")
    known = set(allergens)

    def allergen_set(values: Sequence[str]) -> frozenset[str]:
        unknown = set(values) - known
        if unknown:
            raise BuildError("allergen-map-invalid", f"unknown allergen {min(unknown)}")
        return frozenset(values)

    triggers: dict[str, set[str]] = {}
    for allergen, words in data["triggers"].items():
        allergen_set([allergen])
        for word in words:
            triggers.setdefault(word, set()).add(allergen)
    rules = []
    for rule in data["rules"]:
        terms = frozenset(rule["terms"])
        term_contains = {term: allergen_set(values) for term, values in
                         rule.get("term_contains", {}).items()}
        requires = frozenset(rule.get("requires_one_of", ()))
        if not set(term_contains) <= terms or not requires <= terms:
            raise BuildError("allergen-map-invalid", f"rule {rule['id']}: unknown term")
        rules.append(
            AllergenRule(
                rule_id=rule["id"],
                groups=frozenset(_words(group) for group in rule["groups"]),
                contains=allergen_set(rule["contains"]),
                terms=terms,
                term_contains=term_contains,
                requires_one_of=requires,
            )
        )
    # These keys are required: a map without them must not silently classify more foods.
    if not isinstance(data.get("exclude_group_terms"), list) or not data["exclude_group_terms"]:
        raise BuildError("allergen-map-invalid", "exclude_group_terms missing")
    if not isinstance(data.get("remove_group_phrases"), list):
        raise BuildError("allergen-map-invalid", "remove_group_phrases missing")
    if not isinstance(data.get("term_uncertain"), dict):
        raise BuildError("allergen-map-invalid", "term_uncertain missing")
    exclude = tuple(_words(str(term)) for term in data["exclude_group_terms"])
    group_phrases = tuple(_words(str(phrase)) for phrase in data["remove_group_phrases"])
    if not all(exclude) or not all(group_phrases):
        raise BuildError("allergen-map-invalid", "empty group term or phrase")
    for rule in rules:
        if any(_excluded(_remove_phrases(group, group_phrases), exclude) for group in rule.groups):
            raise BuildError("allergen-map-invalid", f"rule {rule.rule_id}: group is excluded")
    term_uncertain = {word: allergen_set(values) for word, values in
                      data["term_uncertain"].items()}
    return AllergenMap(
        version=data["map_version"],
        sha256=hashlib.sha256(raw).hexdigest(),
        implies={key: allergen_set(values) for key, values in data["implies"].items()},
        remove_phrases=tuple(_words(phrase) for phrase in data["remove_phrases"]),
        neutral=frozenset(data["neutral_terms"]),
        triggers={word: frozenset(values) for word, values in triggers.items()},
        rules=tuple(rules),
        exclude_group_terms=exclude,
        term_uncertain=term_uncertain,
        remove_group_phrases=group_phrases,
    )


def resolve_allergens(
    foods: Mapping[str, FoodRecord], amap: AllergenMap
) -> dict[str, AllergenResult]:
    """Per food: its `AllergenResult`. `contains` None means unclassified (uncertain for all)."""
    result: dict[str, AllergenResult] = {}
    visiting: set[str] = set()

    def resolve(ref: str) -> AllergenResult:
        if ref in result:
            return result[ref]
        food = foods.get(ref)
        if food is None or ref in visiting:
            return UNCLASSIFIED
        visiting.add(ref)
        try:
            own = amap.classify(food.name, food.group_path)
            if not food.is_recipe:
                outcome = (
                    UNCLASSIFIED
                    if own is None
                    else AllergenResult(
                        f"rule:{own[1]}", own[0], amap.uncertain_for(food.name, own[0])
                    )
                )
            else:
                outcome = _recipe(food, own)
        finally:
            visiting.discard(ref)
        result[ref] = outcome
        return outcome

    def _recipe(food: FoodRecord, own: tuple[frozenset[str], str] | None) -> AllergenResult:
        # N-3 (b): a recipe is classified only when every ingredient is classified.
        if not food.ingredients:
            return UNCLASSIFIED
        found: set[str] = set(own[0]) if own else set()
        uncertain: set[str] = set()
        for ingredient in food.ingredients:
            outcome = resolve(ingredient)
            if outcome.contains is None:
                return UNCLASSIFIED
            found |= outcome.contains
            uncertain |= outcome.uncertain
        contains = amap.close(found)
        # F8: the recipe's own name must not name an allergen its ingredients do not hold
        # (for example a missing ingredient row).
        for token in amap.tokens(food.name):
            if amap.triggers.get(token, frozenset()) - contains:
                return UNCLASSIFIED
        uncertain = (amap.close(uncertain) | amap.uncertain_for(food.name, contains)) - contains
        return AllergenResult("recipe", contains, frozenset(uncertain))

    for ref in foods:
        resolve(ref)
    return result


# -- output -----------------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE source (
    source TEXT PRIMARY KEY, version TEXT NOT NULL, name TEXT NOT NULL,
    priority INTEGER NOT NULL UNIQUE, licence TEXT NOT NULL, licence_url TEXT,
    licence_link_text TEXT, attribution TEXT NOT NULL, required_notices TEXT NOT NULL,
    retrieved_on TEXT NOT NULL, sha256 TEXT NOT NULL
);
CREATE TABLE food (
    food_ref TEXT PRIMARY KEY, source TEXT NOT NULL REFERENCES source(source),
    version TEXT NOT NULL, source_id TEXT NOT NULL, name TEXT NOT NULL, food_group TEXT,
    is_supplement INTEGER NOT NULL CHECK (is_supplement IN (0, 1)),
    edible_portion_note TEXT, derivation TEXT,
    is_recipe INTEGER NOT NULL CHECK (is_recipe IN (0, 1)),
    energy_basis TEXT, carb_basis TEXT, allergen_basis TEXT NOT NULL
);
CREATE TABLE nutrient_value (
    food_ref TEXT NOT NULL REFERENCES food(food_ref), nutrient TEXT NOT NULL,
    per_100g REAL, state TEXT NOT NULL CHECK (state IN ('value', 'blr', 'missing')),
    unit TEXT NOT NULL, derivation TEXT,
    PRIMARY KEY (food_ref, nutrient),
    CHECK ((state = 'missing') = (per_100g IS NULL)),
    CHECK (state <> 'blr' OR per_100g = 0)
);
CREATE TABLE measure (
    food_ref TEXT NOT NULL REFERENCES food(food_ref), label TEXT NOT NULL,
    grams REAL NOT NULL CHECK (grams > 0)
);
CREATE TABLE allergen (
    food_ref TEXT NOT NULL REFERENCES food(food_ref), allergen TEXT NOT NULL,
    basis TEXT NOT NULL CHECK (basis IN ('contains', 'uncertain')),
    PRIMARY KEY (food_ref, allergen)
);
CREATE INDEX food_source_name ON food(source, name);
CREATE INDEX measure_food ON measure(food_ref);
"""


def write_library(
    out: Path,
    register: Mapping[str, Any],
    register_sha256: str,
    amap: AllergenMap,
    foods: Sequence[FoodRecord],
    allergens: Mapping[str, AllergenResult],
    build_id: str,
    built_at: str,
    caps: Caps,
) -> str:
    out.parent.mkdir(parents=True, exist_ok=True)
    sidecar = library.sidecar_path(out)
    if out.exists() or sidecar.exists():
        raise BuildError("output-exists", str(out))
    partial = out.with_name(out.name + ".partial")
    if partial.exists():
        partial.unlink()
    connection = sqlite3.connect(partial)
    try:
        connection.executescript(SCHEMA)
        meta = {
            "schema_version": library.SCHEMA_VERSION,
            "build_id": build_id,
            "built_at": built_at,
            "register_version": register["register_version"],
            "register_sha256": register_sha256,
            "allergen_map_version": amap.version,
            "allergen_map_sha256": amap.sha256,
            "source_priority": ",".join(SOURCE_IDS),
            "kj_per_kcal": str(library.KJ_PER_KCAL),
            "caps": json.dumps(asdict(caps), sort_keys=True),
        }
        connection.executemany("INSERT INTO meta VALUES (?, ?)", sorted(meta.items()))
        for source in ordered_sources(register):
            inputs = [pin for pin in source["files"] if pin.get("build_input")]
            instrument = source["licence"]["instruments"][0]
            connection.execute(
                "INSERT INTO source VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    source["id"],
                    source["release_date"],
                    f"{source['name']}, {source['release']}",
                    source["priority"],
                    instrument["identifier"],
                    instrument["url"],
                    source["licence_link_text"],
                    source["attribution"],
                    json.dumps(source["required_notices"]),
                    max(pin["retrieved_on"] for pin in inputs),
                    ",".join(pin["sha256"] for pin in inputs),
                ),
            )
        for food in foods:
            basis, contained, uncertain = allergens[food.food_ref]
            connection.execute(
                "INSERT INTO food VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    food.food_ref,
                    food.source,
                    food.version,
                    food.source_id,
                    food.name,
                    food.food_group,
                    int(food.is_supplement),
                    food.edible_portion_note,
                    food.derivation,
                    int(food.is_recipe),
                    food.energy_basis,
                    food.carb_basis,
                    basis,
                ),
            )
            values = []
            for key, unit in library.NUTRIENTS.items():
                state, value, derivation = food.nutrients.get(key, ("missing", None, None))
                values.append((food.food_ref, key, value, state, unit, derivation))
            connection.executemany("INSERT INTO nutrient_value VALUES (?, ?, ?, ?, ?, ?)", values)
            connection.executemany(
                "INSERT INTO measure VALUES (?, ?, ?)",
                [(food.food_ref, label, grams) for label, grams in food.measures],
            )
            if contained is None:
                rows = [(food.food_ref, name, "uncertain") for name in library.ALLERGENS]
            else:
                # `contains` wins over a per-allergen `uncertain` (both fail closed).
                rows = [
                    (food.food_ref, name, "contains" if name in contained else "uncertain")
                    for name in library.ALLERGENS
                    if name in contained or name in uncertain
                ]
            connection.executemany("INSERT INTO allergen VALUES (?, ?, ?)", rows)
        connection.commit()
        connection.execute("VACUUM")
    finally:
        connection.close()
    if out.exists():
        partial.unlink()
        raise BuildError("output-exists", str(out))
    os.rename(partial, out)
    digest = library.sha256_file(out)
    descriptor = os.open(sidecar, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    with os.fdopen(descriptor, "w", encoding="ascii", newline="\n") as target:
        target.write(library.sidecar_text(out, digest))
    for path in (out, sidecar):
        os.chmod(path, stat.S_IREAD | stat.S_IRGRP | stat.S_IROTH)
    return digest


# -- build ------------------------------------------------------------------------------------


def run_build(
    *,
    register_path: Path = REGISTER_PATH,
    allergen_map_path: Path = ALLERGEN_MAP_PATH,
    inputs_dir: Path | None = None,
    fetch: Fetch | None = None,
    home: Path = DEFAULT_HOME,
    out: Path | None = None,
    checkout: Path = _REPO_ROOT,
    caps: Caps = Caps(),
    temp_root: Path | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    build_id = moment.strftime("%Y%m%dT%H%M%SZ")
    if out is None:
        out = library.foods_directory(home) / f"{library.FILE_PREFIX}{build_id}{library.FILE_SUFFIX}"
    try:
        out = local_path(Path(out), checkout.resolve())
    except ValueError as error:
        raise BuildError("output-inside-checkout", str(out)) from error
    if out.exists() or library.sidecar_path(out).exists():
        raise BuildError("output-exists", str(out))
    register_bytes = register_path.read_bytes()
    register = json.loads(register_bytes)
    amap = load_allergen_map(allergen_map_path)
    _check_licence_gate(register)

    if inputs_dir is not None:
        inputs = read_inputs(register, inputs_dir, caps)
    else:
        folder = Path(tempfile.mkdtemp(prefix="phi-food-inputs-", dir=temp_root))
        try:
            inputs = download_inputs(register, folder, fetch or https_fetch, caps)
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    stats = Stats()
    versions = {source["id"]: source["release_date"] for source in register["sources"]}
    foods: list[FoodRecord] = []
    afcd_inputs = {role: data for (source, role), data in inputs.items() if source == "afcd"}
    foods.extend(parse_afcd(afcd_inputs, versions["afcd"], caps, stats))
    for source in ("fdc_sr_legacy", "fdc_foundation"):
        data = inputs.get((source, "dataset_csv"))
        if data is None:
            raise BuildError("input-missing", source)
        foods.extend(parse_fdc(data, source, versions[source], caps, stats))
    by_ref = {food.food_ref: food for food in foods}
    if len(by_ref) != len(foods):
        raise BuildError("duplicate-food-ref")
    allergens = resolve_allergens(by_ref, amap)
    for food in foods:
        stats.foods[food.source] = stats.foods.get(food.source, 0) + 1
    digest = write_library(
        out,
        register,
        hashlib.sha256(register_bytes).hexdigest(),
        amap,
        foods,
        allergens,
        build_id,
        moment.isoformat(timespec="seconds"),
        caps,
    )
    classified = sum(1 for outcome in allergens.values() if outcome.contains is not None)
    return {
        "outcome": "built",
        "path": str(out),
        "sha256": digest,
        "build_id": build_id,
        "foods": stats.foods,
        "supplements": sum(1 for food in foods if food.is_supplement),
        "recipes": sum(1 for food in foods if food.is_recipe),
        "allergens": {"classified": classified, "uncertain": len(foods) - classified},
        "values": {
            "blr": stats.blr_values,
            "missing": stats.missing_values,
            "unparsed": stats.unparsed_values,
            "duplicates_ignored": stats.duplicate_values,
            "negative_carb_stored_as_missing": stats.negative_carb_stored_as_missing,
        },
        "skipped_rows": stats.skipped_rows,
        "warnings": stats.warnings,
    }


def _check_licence_gate(register: Mapping[str, Any]) -> None:
    for source in ordered_sources(register):
        licence = source["licence"]
        if not licence.get("local_personal_use_permitted") or not str(
            licence.get("nut02_gate", "")
        ).startswith("pass"):
            raise BuildError("licence-gate-closed", source["id"])


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):  # type: ignore[override]
        self.print_usage(sys.stderr)
        print(json.dumps({"outcome": "failed", "error": "usage", "detail": message}))
        raise SystemExit(EXIT_USAGE)


def main(argv: Sequence[str] | None = None) -> int:
    parser = _Parser(prog="python -m scripts.food_library", description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("build", help="Build the local food library")
    build.add_argument("--inputs", type=Path, help="Folder with the downloaded input files")
    build.add_argument("--home", type=Path, default=DEFAULT_HOME,
                       help="Research home (default %%LOCALAPPDATA%%\\PersonalHealthResearch)")
    build.add_argument("--out", type=Path, help="Output file (default <home>\\foods\\...)")
    args = parser.parse_args(argv)
    try:
        summary = run_build(inputs_dir=args.inputs, home=args.home, out=args.out)
    except BuildError as error:
        print(json.dumps({"outcome": "refused", "error": error.code, "detail": error.detail}))
        return EXIT_REFUSED
    print(json.dumps(summary, indent=2))
    return EXIT_BUILT


if __name__ == "__main__":
    raise SystemExit(main())
