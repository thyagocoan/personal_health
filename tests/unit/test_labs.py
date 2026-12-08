import pytest

from api.labs import normalize_report, verified_trends


def report(report_id="first", unit="mg/L", value="1500", amends=None):
    return {
        "report_id": report_id,
        "synthetic": True,
        "amends": amends,
        "collected_at": "2026-01-04T09:00:00+11:00",
        "observations": [{"code": "fixture-protein", "unit": unit, "value": value, "flag": "H"}],
    }


def test_verified_observations_preserve_source_values_and_units():
    raw = report()
    checked = normalize_report(raw)["observations"][0]
    assert checked["value"] == "1.500"
    assert checked["original_value"] == "1500" and checked["original_unit"] == "mg/L"
    assert checked["flag"] == "H" and checked["collected_at"] == "2026-01-03T22:00:00Z"
    assert verified_trends([raw], [])["series"] == []
    assert verified_trends([raw], [checked["review_id"]])["series"][0]["observations"] == [checked]
    with pytest.raises(ValueError, match="current"):
        verified_trends([report(value="1501")], [checked["review_id"]])


def test_amendment_requires_new_review_and_incompatible_units_stay_separate():
    original = report()
    replacement = report("replacement", unit="g/L", value="1.6", amends="first")
    other = report("other", unit="units/L", value="10")
    key_original = normalize_report(original)["observations"][0]["review_id"]
    key_new = normalize_report(replacement)["observations"][0]["review_id"]
    key_other = normalize_report(other)["observations"][0]["review_id"]
    raw = [original, replacement, other]
    assert verified_trends(raw, [key_original])["series"] == []
    assert [series["unit"] for series in verified_trends(raw, [key_new, key_other])["series"]] == [
        "g/L",
        "units/L",
    ]


def test_trends_use_instant_order_with_mixed_timestamp_precision():
    first = report("first") | {"collected_at": "2026-01-04T08:00:00Z"}
    later = report("later") | {"collected_at": "2026-01-04T08:00:00.1Z"}
    reports = [later, first]
    reviewed = [normalize_report(raw)["observations"][0]["review_id"] for raw in reports]
    series = verified_trends(reports, reviewed)["series"]
    assert [point["report_id"] for point in series[0]["observations"]] == ["first", "later"]


@pytest.mark.parametrize("offset", ["+12:60", "-24:00", "+11:00:30"])
def test_lab_timestamp_rejects_nonstandard_offsets(offset):
    raw = report() | {"collected_at": f"2026-01-04T08:00:00{offset}"}
    with pytest.raises(ValueError, match="ISO timestamp"):
        normalize_report(raw)
