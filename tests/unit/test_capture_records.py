import pytest

from api.capture_records import capture_snapshot
from api.nutrition import NutritionInputError
from api.nutrition_capture import capture_draft


@pytest.mark.parametrize(
    ("method", "fixture_id"), [("photo", "photo-blurry"), ("voice", "voice-ambiguous")]
)
def test_ambiguous_capture_requires_explicit_selection(method, fixture_id):
    draft = capture_draft({"synthetic": True, "method": method, "fixture_id": fixture_id})
    assert len(draft["candidates"]) == 2 and draft["review_required"]
    confirmation = {
        "synthetic": True,
        "draft": draft,
        "confirm": True,
        "amount": "1",
        "unit": "serving",
    }
    payload = {
        "synthetic": True,
        "type": "confirmation",
        "revision": 0,
        "day": "2026-12-08",
        "confirmation": confirmation,
    }
    with pytest.raises(NutritionInputError):
        capture_snapshot(payload)
    confirmation["food_id"] = draft["candidates"][1]["id"]
    saved = capture_snapshot(payload)
    assert saved["entry"]["food_id"] == confirmation["food_id"]
    assert saved["reviewed_draft"] == draft
