"""Read side of the local food library (NUT-02, design NUTRITION_AND_CALENDAR §2.2).

The library is a public, unencrypted SQLite file built offline by `scripts/food_library.py`
under `<research-home>\\foods\\foods-<build>.sqlite3`. It holds no personal data. Its SHA-256 is
stored beside it in `<file>.sha256`, and every open checks it (L5) before the file is opened
read-only (`mode=ro`). A mismatch, a missing sidecar or an unknown schema is refused.

Nutrient values have three states (lead decision, 11 Dec 2026):

- `value`: a number from the source, or derived from source numbers;
- `blr`: AFCD stores results below the limit of reporting as 0. Such a value is kept as 0 with
  this state and must be shown as "0 or below the limit of reporting", never as a plain 0;
- `missing`: the source has no value (an AFCD blank means "not analysed"). Never shown as 0.

Allergens use the closed FSANZ set below. A food is either classified by the curated map
(`src/api/food_allergens.json`) or `uncertain` for every allergen, and `uncertain` fails closed:
`conflicts()` treats it as a match. A classified food can still be `uncertain` for single
allergens a name word may hide (for example sulphites on prawns). The map reads the food's
generic AFCD or USDA name and group, not the label of the product bought, so `none_known` never
means the food is free of an allergen. Cross-contact is not modelled. The notices below carry
these limits to every caller (N-3 c, d).

This module must not import the build-time archive or workbook readers.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any, Self

SCHEMA_VERSION = "1"
FOODS_DIRECTORY = "foods"
FILE_PREFIX = "foods-"
FILE_SUFFIX = ".sqlite3"
SIDECAR_SUFFIX = ".sha256"
KJ_PER_KCAL = 4.184

# Order matters: it is the display order.
NUTRIENTS: dict[str, str] = {
    "energy_kj": "kJ",
    "protein_g": "g",
    "fat_g": "g",
    "saturated_fat_g": "g",
    "carb_g": "g",
    "sugars_g": "g",
    "fibre_g": "g",
    "sodium_mg": "mg",
}
DERIVED_NUTRIENTS: dict[str, str] = {"energy_kcal": "kcal"}
VALUE_STATES = ("value", "blr", "missing")
BLR_LABEL = "0 or below the limit of reporting"

# FSANZ declarable allergens, with tree nuts grouped and barley, oats and rye grouped as
# gluten_cereals (design §2.2). Closed set.
ALLERGENS = (
    "peanut",
    "tree_nuts",
    "milk",
    "egg",
    "sesame",
    "fish",
    "crustacea",
    "molluscs",
    "soy",
    "wheat",
    "gluten_cereals",
    "lupin",
    "sulphites",
)
ALLERGEN_BASES = ("contains", "uncertain")

# Limit notices (N-3 c, d; NUT-02c F11). Every allergen and search result carries them, so the
# plan, the planner and the UI cannot leave them out.
ALLERGEN_SCOPE_NOTICE = (
    "Only these allergens are checked. Add any other food you react to under Excluded foods."
)
CROSS_CONTACT_NOTICE = "Cross-contact during manufacture or cooking is not checked."
PLAN_FILTER_NOTICE = (
    "Filtered using your allergy and food entries and a curated allergen map. Not a guarantee; "
    "check labels. Cross-contact is not checked."
)
GENERIC_NAME_NOTICE = (
    "Allergens are inferred from the food's generic name and group in the source database "
    "(AFCD or USDA FoodData Central), not from the label of the product you buy."
)
# Eating pattern and intolerance limits (NUT-02d S2). The intolerance text matches
# `nutrition_plan._INTOLERANCE_ALLERGENS`: lactose -> milk; gluten -> wheat and gluten_cereals
# (barley, oats and rye).
PATTERN_NOTICE = (
    "Eating pattern is judged from the food's generic name and group. Ingredients such as animal "
    "rennet or gelatine are not checked; check labels."
)
INTOLERANCE_NOTICE = (
    "Lactose is filtered as milk and gluten as wheat, barley, oats and rye, so lactose-free and "
    "gluten-free products are left out too. Cross-contact is not checked."
)
# UI labels: `none_known` is never shown as "free" or "safe" (NUT-02d S1).
CONTAINS_LABEL = "Contains (curated allergen map)"
NONE_KNOWN_LABEL = "Not found by the curated allergen map"
UNCERTAIN_LABEL = "Not ruled out by the curated allergen map"
# Food-level label, only for a food whose allergen status is `uncertain`.
UNCLASSIFIED_LABEL = "Allergens not checked for this food"


def allergen_notices() -> dict[str, str]:
    """The allergen limit notices, keyed for the UI (a fresh dict per call)."""
    return {
        "scope": ALLERGEN_SCOPE_NOTICE,
        "cross_contact": CROSS_CONTACT_NOTICE,
        "generic_name": GENERIC_NAME_NOTICE,
        "plan_filter": PLAN_FILTER_NOTICE,
        "pattern": PATTERN_NOTICE,
        "intolerance": INTOLERANCE_NOTICE,
    }


def allergen_labels() -> dict[str, str]:
    """Display labels for the per-allergen states `contains`, `none_known` and `uncertain`."""
    return {
        "contains": CONTAINS_LABEL,
        "none_known": NONE_KNOWN_LABEL,
        "uncertain": UNCERTAIN_LABEL,
    }


def is_classified_basis(basis: object) -> bool:
    """Only a rule or a fully classified recipe counts; anything else fails closed (F9)."""
    return isinstance(basis, str) and (basis == "recipe" or basis.startswith("rule:"))


SEARCH_MAX_CHARS = 80
SEARCH_MAX_TOKENS = 8
SEARCH_MAX_LIMIT = 50
FOOD_REF_MAX_CHARS = 120
_FOOD_REF = re.compile(r"^[A-Za-z0-9_.-]{1,40}:[A-Za-z0-9_.-]{1,40}:[A-Za-z0-9_.-]{1,40}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_SEARCH_SQL = """
SELECT food.food_ref, food.name, food.source, food.food_group, food.is_supplement,
       food.allergen_basis
FROM food JOIN source ON source.source = food.source
WHERE lower(food.name) LIKE ? ESCAPE '\\' AND lower(food.name) LIKE ? ESCAPE '\\'
  AND lower(food.name) LIKE ? ESCAPE '\\' AND lower(food.name) LIKE ? ESCAPE '\\'
  AND lower(food.name) LIKE ? ESCAPE '\\' AND lower(food.name) LIKE ? ESCAPE '\\'
  AND lower(food.name) LIKE ? ESCAPE '\\' AND lower(food.name) LIKE ? ESCAPE '\\'
  AND (? = 1 OR food.is_supplement = 0)
ORDER BY source.priority, (lower(food.name) LIKE ? ESCAPE '\\') DESC,
         length(food.name), food.name
LIMIT ?
"""


class FoodQueryError(ValueError):
    """Bad caller input (query, limit, food reference or allergen). Routes map it to 4xx."""


class FoodLibraryError(Exception):
    """The library file is missing, altered or not a food library this code understands."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sidecar_path(path: Path) -> Path:
    return path.with_name(path.name + SIDECAR_SUFFIX)


def sidecar_text(path: Path, sha256: str) -> str:
    """The `sha256sum` line stored beside a built library."""
    return f"{sha256}  {path.name}\n"


def read_sidecar(path: Path) -> str:
    sidecar = sidecar_path(path)
    try:
        text = sidecar.read_text(encoding="ascii")
    except FileNotFoundError as error:
        raise FoodLibraryError("food-library-sidecar-missing", sidecar.name) from error
    except (OSError, UnicodeDecodeError) as error:
        raise FoodLibraryError("food-library-sidecar-unreadable", sidecar.name) from error
    parts = text.strip().split()
    if len(parts) != 2 or not _SHA256.match(parts[0]) or parts[1] != path.name:
        raise FoodLibraryError("food-library-sidecar-invalid", sidecar.name)
    return parts[0]


def foods_directory(research_home: Path) -> Path:
    return research_home / FOODS_DIRECTORY


def latest_library(research_home: Path) -> Path | None:
    """The newest built library in `<research-home>\\foods` (build ids sort by time)."""
    folder = foods_directory(research_home)
    if not folder.is_dir():
        return None
    candidates = sorted(
        item
        for item in folder.glob(f"{FILE_PREFIX}*{FILE_SUFFIX}")
        if item.is_file() and sidecar_path(item).is_file()
    )
    return candidates[-1] if candidates else None


def _stat_key(path: Path) -> tuple[int, int]:
    stat = path.stat()
    return stat.st_size, stat.st_mtime_ns


class FoodLibrary:
    """Read-only access to one built food library. Thread-safe for concurrent readers."""

    def __init__(self, path: Path, connection: sqlite3.Connection, meta: dict[str, str]) -> None:
        self.path = path
        self._connection = connection
        self._lock = threading.Lock()
        self.meta = meta

    @classmethod
    def open(cls, path: Path) -> FoodLibrary:
        path = Path(path)
        if not path.is_file():
            raise FoodLibraryError("food-library-missing", path.name)
        expected = read_sidecar(path)
        before = _stat_key(path)
        actual = sha256_file(path)
        if actual != expected:
            raise FoodLibraryError("food-library-hash-mismatch", path.name)
        try:
            connection = sqlite3.connect(
                f"{path.resolve().as_uri()}?mode=ro", uri=True, check_same_thread=False
            )
        except sqlite3.Error as error:
            raise FoodLibraryError("food-library-unreadable", path.name) from error
        try:
            if _stat_key(path) != before:
                raise FoodLibraryError("food-library-changed-during-open", path.name)
            meta = dict(connection.execute("SELECT key, value FROM meta").fetchall())
        except sqlite3.Error as error:
            connection.close()
            raise FoodLibraryError("food-library-unreadable", path.name) from error
        except FoodLibraryError:
            connection.close()
            raise
        if meta.get("schema_version") != SCHEMA_VERSION:
            connection.close()
            raise FoodLibraryError("food-library-schema-unsupported", str(meta.get("schema_version")))
        return cls(path, connection, meta)

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _all(self, sql: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
        with self._lock:
            return self._connection.execute(sql, params).fetchall()

    # -- queries -------------------------------------------------------------------------------

    def info(self) -> dict[str, Any]:
        counts = dict(self._all("SELECT source, COUNT(*) FROM food GROUP BY source"))
        return {
            "build_id": self.meta.get("build_id"),
            "built_at": self.meta.get("built_at"),
            "register_version": self.meta.get("register_version"),
            "allergen_map_version": self.meta.get("allergen_map_version"),
            "source_priority": self.meta.get("source_priority", "").split(","),
            "foods": counts,
            "sha256": read_sidecar(self.path),
        }

    def groups(self) -> list[str]:
        """Every food group name in the built library, as stored, sorted."""
        rows = self._all(
            "SELECT DISTINCT food_group FROM food WHERE food_group IS NOT NULL ORDER BY food_group"
        )
        return [row[0] for row in rows]

    def sources(self) -> list[dict[str, Any]]:
        """Attribution for every source, in priority order, as the UI must show it."""
        rows = self._all(
            "SELECT source, version, name, priority, licence, licence_url, licence_link_text,"
            " attribution, required_notices, retrieved_on, sha256 FROM source ORDER BY priority"
        )
        return [
            {
                "source": row[0],
                "version": row[1],
                "name": row[2],
                "priority": row[3],
                "licence": row[4],
                "licence_url": row[5],
                "licence_link_text": row[6],
                "attribution": row[7],
                "required_notices": json.loads(row[8]),
                "retrieved_on": row[9],
                "input_sha256": row[10].split(","),
            }
            for row in rows
        ]

    def search(
        self, query: str, *, limit: int = 20, include_supplements: bool = False
    ) -> list[dict[str, Any]]:
        """Foods whose name holds every query word, in source priority order."""
        tokens = _query_tokens(query)
        if not isinstance(limit, int) or isinstance(limit, bool):
            raise FoodQueryError("limit must be an integer")
        if not 1 <= limit <= SEARCH_MAX_LIMIT:
            raise FoodQueryError(f"limit must be between 1 and {SEARCH_MAX_LIMIT}")
        # A fixed statement: unused word slots get '%', which matches every name.
        words = [f"%{_like_escape(token)}%" for token in tokens]
        words += ["%"] * (SEARCH_MAX_TOKENS - len(words))
        params = (*words, int(include_supplements), f"{_like_escape(' '.join(tokens))}%", limit)
        rows = self._all(_SEARCH_SQL, params)
        return [
            {
                "food_ref": row[0],
                "name": row[1],
                "source": row[2],
                "food_group": row[3],
                "is_supplement": bool(row[4]),
                # "classified" means the map placed the food; it does not mean every allergen
                # was checked (single allergens can still be `uncertain`, see `allergens()`).
                "allergen_status": "classified" if is_classified_basis(row[5]) else "uncertain",
                "allergen_notices": allergen_notices(),
            }
            for row in rows
        ]

    def lookup(self, food_ref: str) -> dict[str, Any] | None:
        _check_food_ref(food_ref)
        rows = self._all(
            "SELECT food_ref, name, source, version, source_id, food_group, is_supplement,"
            " is_recipe, derivation, edible_portion_note, energy_basis, carb_basis"
            " FROM food WHERE food_ref = ?",
            (food_ref,),
        )
        if not rows:
            return None
        row = rows[0]
        nutrients: dict[str, dict[str, Any]] = {
            key: {"per_100g": None, "state": "missing", "unit": unit, "derivation": None}
            for key, unit in NUTRIENTS.items()
        }
        for nutrient, value, state, unit, derivation in self._all(
            "SELECT nutrient, per_100g, state, unit, derivation FROM nutrient_value"
            " WHERE food_ref = ?",
            (food_ref,),
        ):
            if nutrient in nutrients:
                nutrients[nutrient] = {
                    "per_100g": value,
                    "state": state,
                    "unit": unit,
                    "derivation": derivation,
                }
        nutrients["energy_kcal"] = _kcal(nutrients["energy_kj"])
        measures = [
            {"label": label, "grams": grams}
            for label, grams in self._all(
                "SELECT label, grams FROM measure WHERE food_ref = ? ORDER BY rowid", (food_ref,)
            )
        ]
        return {
            "food_ref": row[0],
            "name": row[1],
            "source": row[2],
            "version": row[3],
            "source_id": row[4],
            "food_group": row[5],
            "is_supplement": bool(row[6]),
            "is_recipe": bool(row[7]),
            "derivation": row[8],
            "edible_portion_note": row[9],
            "energy_basis": row[10],
            "carb_basis": row[11],
            "nutrients": nutrients,
            "measures": measures,
            "allergens": self.allergens(food_ref),
        }

    def allergens(self, food_ref: str) -> dict[str, Any] | None:
        """Per-allergen state: `contains`, `uncertain` or `none_known`.

        `none_known` means the curated map did not find this allergen from the food's generic
        name and group; this does not mean the food is free of it. Cross-contact is not checked.
        A food whose basis is not a rule or a classified recipe is `uncertain` for every
        allergen, whatever its rows say (F9).
        """
        _check_food_ref(food_ref)
        basis_rows = self._all("SELECT allergen_basis FROM food WHERE food_ref = ?", (food_ref,))
        if not basis_rows:
            return None
        basis = basis_rows[0][0]
        classified = is_classified_basis(basis)
        if classified:
            states = dict.fromkeys(ALLERGENS, "none_known")
            for allergen, state in self._all(
                "SELECT allergen, basis FROM allergen WHERE food_ref = ?", (food_ref,)
            ):
                if allergen in states:
                    states[allergen] = state if state in ALLERGEN_BASES else "uncertain"
        else:
            states = dict.fromkeys(ALLERGENS, "uncertain")
        labels = allergen_labels()
        if not classified:
            labels["status_uncertain"] = UNCLASSIFIED_LABEL
        return {
            "status": "classified" if classified else "uncertain",
            "basis": basis,
            "allergens": states,
            "labels": labels,
            "notices": allergen_notices(),
        }

    def conflicts(self, food_ref: str, allergens: set[str] | frozenset[str] | list[str]) -> bool:
        """True when the food contains, or may contain, any listed allergen. Fails closed."""
        wanted = set(allergens)
        unknown = wanted - set(ALLERGENS)
        if unknown:
            raise FoodQueryError(f"unknown allergen: {min(unknown)}")
        result = self.allergens(food_ref)
        if result is None:
            return True
        if wanted and result["status"] != "classified":
            return True
        return any(result["allergens"][name] != "none_known" for name in wanted)


def _kcal(energy: dict[str, Any]) -> dict[str, Any]:
    state = energy["state"]
    value = energy["per_100g"]
    if state == "missing" or value is None:
        return {"per_100g": None, "state": "missing", "unit": "kcal", "derivation": None}
    return {
        "per_100g": value / KJ_PER_KCAL,
        "state": state,
        "unit": "kcal",
        "derivation": "kJ / 4.184",
    }


#: Keys of the planning store's per-item snapshot (`api.planning_store.ITEM_NUTRIENTS`).
PLANNING_NUTRIENTS = (
    "energy_kj",
    "energy_kcal",
    "protein_g",
    "fat_g",
    "saturated_fat_g",
    "carb_g",
    "sugars_g",
    "fibre_g",
    "sodium_mg",
)
_PLANNING_MAX = 9_999_999.9999


def planning_nutrients(record: dict[str, Any], grams: float = 100.0) -> dict[str, Any]:
    """A `lookup()` record as the planning store's snapshot for `grams` of the food.

    The planning snapshot has three states: `known` (a decimal amount), `below_reporting_limit`
    (amount "0"; the source reported a result under its limit of reporting as 0, so the plan can
    show "0 or below the limit of reporting" rather than a real 0) and `missing` (amount None;
    a missing value never becomes 0).
    """
    if isinstance(grams, bool) or not isinstance(grams, int | float) or not 0 < grams <= 10_000:
        raise FoodQueryError("grams must be a number above 0 and at most 10000")
    nutrients: dict[str, dict[str, Any]] = {}
    for key in PLANNING_NUTRIENTS:
        entry = record["nutrients"][key]
        if entry["state"] == "missing" or entry["per_100g"] is None:
            nutrients[key] = {"amount": None, "state": "missing"}
            continue
        if entry["state"] == "blr":
            nutrients[key] = {"amount": "0", "state": "below_reporting_limit"}
            continue
        amount = min(entry["per_100g"] * grams / 100, _PLANNING_MAX)
        text = f"{amount:.4f}".rstrip("0").rstrip(".")
        nutrients[key] = {"amount": text if text not in {"", "-0"} else "0", "state": "known"}
    return {"nutrients": nutrients}


def _query_tokens(query: object) -> list[str]:
    if not isinstance(query, str):
        raise FoodQueryError("query must be text")
    text = " ".join(query.split()).lower()
    if not text:
        raise FoodQueryError("query is empty")
    if len(text) > SEARCH_MAX_CHARS:
        raise FoodQueryError(f"query is longer than {SEARCH_MAX_CHARS} characters")
    tokens = text.split(" ")
    if len(tokens) > SEARCH_MAX_TOKENS:
        raise FoodQueryError(f"query has more than {SEARCH_MAX_TOKENS} words")
    return tokens


def _like_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _check_food_ref(food_ref: object) -> None:
    if (
        not isinstance(food_ref, str)
        or len(food_ref) > FOOD_REF_MAX_CHARS
        or not _FOOD_REF.match(food_ref)
    ):
        raise FoodQueryError("food_ref is not valid")
