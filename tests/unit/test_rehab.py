from copy import deepcopy

import pytest

from api.rehab import RehabInputError, rehab_diary, rehab_evidence, review_rehab_plan


def _consent(scope):
    return {
        "id": "fixture-consent",
        "version": 1,
        "scope": scope,
        "status": "granted",
        "recorded_on": "2026-01-01",
    }


def _plan():
    return {
        "synthetic": True,
        "consent": _consent("rehab_plan_review"),
        "plan": {
            "id": "fixture-plan",
            "version": 1,
            "created_on": "2026-01-02",
            "activities": ["walking", "rest"],
            "evidence_refs": [{"id": "rehab-review-evidence", "version": 1}],
        },
    }


def _with_review():
    payload = _plan()
    preview = review_rehab_plan(payload)
    assert preview["status"] == "pending_review" and preview["review"] is None
    payload["review"] = {
        "plan_id": "fixture-plan",
        "plan_version": 1,
        "plan_digest": preview["plan_digest"],
        "consent_id": "fixture-consent",
        "consent_version": 1,
        "reviewer": "synthetic-clinician",
        "reviewed_on": "2026-01-02",
        "decision": "approved",
    }
    return payload


def test_dated_diary_sorts_self_reports_and_preserves_missing_observations():
    result = rehab_diary(
        {
            "synthetic": True,
            "consent": _consent("rehab_diary"),
            "entries": [
                {
                    "id": "day-two",
                    "day": "2026-01-02",
                    "activity": "rest",
                    "next_morning_discomfort": 0,
                },
                {
                    "id": "day-one",
                    "day": "2026-01-01",
                    "activity": "walking",
                    "duration_minutes": 20,
                    "adherence": "completed",
                    "footwear": "usual",
                    "function_rating": 5,
                },
            ],
        }
    )
    assert result["source"] == "synthetic_self_report"
    assert [entry["id"] for entry in result["entries"]] == ["day-one", "day-two"]
    assert result["entries"][1]["next_morning_discomfort"] == 0
    assert "first_step_discomfort" not in result["entries"][1]


@pytest.mark.parametrize(
    "change",
    [
        {"day": "2026-02-29"},
        {"activity_discomfort": True},
        {"activity_discomfort": 11},
        {"prescribed_dose": "fixture"},
    ],
)
def test_diary_rejects_invalid_or_prescriptive_fields(change):
    with pytest.raises(RehabInputError):
        rehab_diary(
            {
                "synthetic": True,
                "consent": _consent("rehab_diary"),
                "entries": [
                    {"id": "fixture-event", "day": "2026-01-02", "activity": "rest", **change}
                ],
            }
        )


def test_review_records_synthetic_decision_and_binds_plan_and_consent_contents():
    payload = _with_review()
    result = review_rehab_plan(payload)
    assert result["review"]["decision"] == "approved"
    assert result["status"] == "review_recorded" and result["clinical_authorization"] is False
    assert result["plan"]["evidence_refs"] == [{"id": rehab_evidence()[1]["id"], "version": 1}]

    for section, field, value in (
        ("plan", "version", 2),
        ("plan", "activities", ["running"]),
        ("consent", "version", 2),
        ("consent", "recorded_on", "2025-12-31"),
    ):
        changed = deepcopy(payload)
        changed[section][field] = value
        with pytest.raises(RehabInputError, match="different plan or consent"):
            review_rehab_plan(changed)


def test_unapproved_consent_unrecognized_evidence_and_backdated_review_fail_closed():
    payload = _with_review()
    payload["review"]["reviewed_on"] = "2026-01-01"
    with pytest.raises(RehabInputError, match="predates"):
        review_rehab_plan(payload)
    payload["plan"]["evidence_refs"][0]["version"] = 2
    with pytest.raises(RehabInputError, match="evidence revision"):
        review_rehab_plan(payload)
    payload["consent"]["status"] = "revoked"
    with pytest.raises(RehabInputError, match="active consent"):
        review_rehab_plan(payload)
