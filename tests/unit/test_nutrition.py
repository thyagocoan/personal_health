import pytest

from api.nutrition import NutritionInputError, calculate_diary, synthetic_foods


def test_food_portions_use_explicit_units_and_keep_zero_separate_from_missing():
    result = calculate_diary(
        {
            "synthetic": True,
            "entries": [
                {
                    "food_id": "fixture-oats",
                    "amount": "0.1",
                    "unit": "kg",
                    "portion_kind": "estimated",
                },
                {"food_id": "fixture-yogurt", "amount": 1, "unit": "serving"},
            ],
        }
    )
    oats, yogurt = result["entries"]
    assert oats["grams"] == "100"
    assert oats["portion_kind"] == "estimated"
    assert oats["nutrients"]["sodium_mg"] == {"amount": "0", "state": "known", "unit": "mg"}
    assert oats["nutrients"]["calcium_mg"] == {"amount": None, "state": "missing", "unit": "mg"}
    assert yogurt["grams"] == "125"
    assert result["totals"]["energy_kcal"]["amount"] == "482.5"
    assert result["totals"]["calcium_mg"] == {"amount": "147.5", "state": "partial", "unit": "mg"}


def test_recipe_scales_from_explicit_cooked_mass_and_serving_yields():
    data = {
        "synthetic": True,
        "recipes": [
            {
                "id": "fixture-recipe",
                "ingredients": [
                    {"food_id": "fixture-oats", "amount": "40", "unit": "g"},
                    {"food_id": "fixture-yogurt", "amount": "1", "unit": "serving"},
                ],
                "yield_g": "120",
                "yield_servings": 3,
            }
        ],
        "entries": [
            {"recipe_id": "fixture-recipe", "amount": "1", "unit": "serving"},
            {"recipe_id": "fixture-recipe", "amount": "40", "unit": "g"},
        ],
    }
    result = calculate_diary(data)
    assert result["entries"][0]["grams"] == result["entries"][1]["grams"] == "40"
    assert result["entries"][0]["nutrients"] == result["entries"][1]["nutrients"]
    assert result["entries"][0]["nutrients"]["energy_kcal"]["amount"] == "85.833333"
    assert result["totals"]["energy_kcal"]["amount"] == "171.666667"
    assert result["totals"]["iron_mg"] == {"amount": "1.066667", "state": "partial", "unit": "mg"}


def test_recipe_with_serving_yield_keeps_mass_unknown():
    data = {
        "synthetic": True,
        "recipes": [
            {
                "id": "one",
                "ingredients": [{"food_id": "fixture-blueberries", "amount": "75", "unit": "g"}],
                "yield_servings": "1",
            }
        ],
        "entries": [{"recipe_id": "one", "amount": "1", "unit": "serving"}],
    }
    result = calculate_diary(data)
    assert result["entries"][0]["grams"] is None
    assert result["totals"]["iron_mg"] == {"amount": None, "state": "missing", "unit": "mg"}
    data["entries"][0]["unit"] = "g"
    with pytest.raises(NutritionInputError, match="mass yield"):
        calculate_diary(data)


@pytest.mark.parametrize("amount", [1.1, True, "-1", "1e2", "100001", "0", "0.0000001"])
def test_calculation_refuses_ambiguous_or_unbounded_amounts(amount):
    with pytest.raises(NutritionInputError):
        calculate_diary(
            {
                "synthetic": True,
                "entries": [{"food_id": "fixture-oats", "amount": amount, "unit": "g"}],
            }
        )


def test_catalog_provenance_and_empty_diary_unknown_totals():
    catalog = synthetic_foods()
    assert catalog[0]["provenance"] == {
        "catalog_id": "synthetic-local",
        "version": "1",
        "synthetic": True,
    }
    catalog[0]["nutrients_per_100g"]["energy_kcal"] = "0"
    assert synthetic_foods()[0]["nutrients_per_100g"]["energy_kcal"] == "375"
    assert (
        calculate_diary({"synthetic": True, "entries": []})["totals"]["energy_kcal"]["state"]
        == "missing"
    )
