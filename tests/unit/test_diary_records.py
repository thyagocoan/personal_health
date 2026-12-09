import pytest

from api.diary_records import diary_snapshot
from api.nutrition import NutritionInputError


def test_diary_snapshot_preserves_original_inputs_and_calculation():
    portion = {"food_id": "fixture-oats", "amount": "40", "unit": "g"}
    snapshot = diary_snapshot(
        {"synthetic": True, "revision": 0, "day": "2026-12-08", "entries": [portion]}
    )
    assert snapshot["day"] == "2026-12-08"
    assert snapshot["entries"] == [portion]
    assert snapshot["calculation"]["totals"]["energy_kcal"]["amount"] == "150"
    assert snapshot["calculation"]["provenance"]["version"] == "1"
    with pytest.raises(NutritionInputError):
        diary_snapshot({"synthetic": True, "day": "20261208", "entries": []})
