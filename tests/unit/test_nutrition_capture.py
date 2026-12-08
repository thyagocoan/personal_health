import pytest

from api.nutrition import NutritionInputError, calculate_diary
from api.nutrition_capture import capture_draft, confirm_capture


def _confirm(draft, **details):
    return confirm_capture({"synthetic": True, "draft": draft, "confirm": True, **details})


def test_barcode_candidate_is_only_a_preview_and_can_be_overridden():
    draft = capture_draft({"synthetic": True, "method": "barcode", "barcode": "0200000000011"})
    assert draft["status"] == "needs_review" and draft["review_required"] is True
    assert draft["candidates"] == [{"id": "fixture-oats", "name": "Fixture oats"}]
    with pytest.raises(NutritionInputError, match="choose a catalog food"):
        _confirm(draft, amount=1, unit="serving")
    confirmation = _confirm(draft, food_id="fixture-yogurt", amount="1.5", unit="serving")
    assert confirmation["entry"]["food_id"] == "fixture-yogurt"
    diary = calculate_diary({"synthetic": True, "entries": [confirmation["entry"]]})
    assert diary["entries"][0]["grams"] == "187.5"


def test_unknown_barcode_does_not_guess_and_tampered_preview_is_refused():
    draft = capture_draft({"synthetic": True, "method": "barcode", "barcode": "0200000000097"})
    assert draft["candidates"] == []
    draft["candidates"].append({"id": "fixture-oats", "name": "Fixture oats"})
    with pytest.raises(NutritionInputError, match="current synthetic preview"):
        _confirm(draft, food_id="fixture-oats", amount=1, unit="g")
    with pytest.raises(NutritionInputError, match="check digit"):
        capture_draft({"synthetic": True, "method": "barcode", "barcode": "0200000000096"})


@pytest.mark.parametrize("method", ["photo", "voice"])
def test_media_metadata_is_local_and_never_interpreted(method):
    request = {"synthetic": True, "method": method, "fixture_id": "example-metadata"}
    draft = capture_draft(request)
    assert draft["candidates"] == []
    assert _confirm(draft, food_id="fixture-oats", amount="40.2", unit="g")["method"] == method
    with pytest.raises(NutritionInputError):
        capture_draft({**request, "media": "example-image-or-audio"})


def test_hydration_preserves_fluid_and_normalizes_decimal_volume_on_confirmation():
    draft = capture_draft({"synthetic": True, "method": "hydration", "fluid_type": "water"})
    assert _confirm(draft, amount="1.125", unit="l")["entry"] == {
        "fluid_type": "water",
        "amount": "1.125",
        "unit": "l",
        "volume_ml": "1125",
    }
    with pytest.raises(NutritionInputError):
        _confirm(draft, amount=21, unit="l")
    with pytest.raises(NutritionInputError):
        _confirm(draft, amount=1, unit="g")
    with pytest.raises(NutritionInputError):
        confirm_capture(
            {"synthetic": True, "draft": draft, "confirm": False, "amount": 1, "unit": "l"}
        )
