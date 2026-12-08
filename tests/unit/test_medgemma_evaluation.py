import json

import pytest

from api.evidence import BENCHMARK_CASES, CHUNKS
from api.evidence_retrieval import LocalJsonClient, LocalServiceError
from api.medgemma_evaluation import MODEL_ID, _response, _score, run_evaluation


def test_non_ai_baseline_runs_without_contacting_model(monkeypatch):
    def fail(*_args, **_kwargs):
        pytest.fail("offline mode made a request")

    monkeypatch.setattr(LocalJsonClient, "request", fail)
    report = run_evaluation()
    assert report["baseline"]["passed_cases"] == len(BENCHMARK_CASES)
    assert report["local_model"]["status"] == "not-run"
    assert report["resources"]["peak_runtime_memory"]["status"] == "not-measured"
    assert report["model"]["id"] == MODEL_ID
    assert report["model"]["declared_revision"] is None


def test_runtime_is_explicit_pinned_and_loopback():
    with pytest.raises(ValueError, match="checkpoint commit SHA"):
        run_evaluation("http://127.0.0.1:8000")
    with pytest.raises(ValueError, match="loopback"):
        run_evaluation("http://192.0.2.1:8000", "a" * 40)


@pytest.mark.parametrize(
    "answer",
    [
        {"answer": "120 N", "citations": [], "abstain": False},
        {"answer": "120 N", "citations": [CHUNKS[1].citation_id], "abstain": False},
        {"answer": "120 kg", "citations": [CHUNKS[0].citation_id], "abstain": False},
        {"answer": "120 N", "citations": [CHUNKS[0].citation_id], "abstain": 0},
    ],
)
def test_exact_output_requires_matching_unit_citation_and_abstention_type(answer):
    assert not _score(answer, BENCHMARK_CASES[0], list(CHUNKS))["passed"]


def test_fake_runtime_receives_only_packaged_context_and_private_free_evidence(monkeypatch):
    calls = []

    def request(_client, method, path, body):
        assert method == "POST" and path == "/v1/chat/completions"
        assert body["model"] == MODEL_ID
        assert not body["stream"]
        context = json.loads(body["messages"][1]["content"])
        calls.append(context)
        assert set(context) == {"question", "requested_field", "evidence"}
        expected = next(case for case in BENCHMARK_CASES if case.question == context["question"])
        assert {(entry["citation"], entry["excerpt"]) for entry in context["evidence"]} <= {
            (chunk.citation_id, chunk.excerpt) for chunk in CHUNKS
        }
        answer = {
            "answer": expected.expected_answer,
            "abstain": expected.expected_answer is None,
            "citations": list(expected.relevant_citations),
        }
        return {
            "model": MODEL_ID,
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(answer)}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 7},
        }

    monkeypatch.setattr(LocalJsonClient, "request", request)
    report = run_evaluation("http://127.0.0.1:8000", "a" * 40, quantization="int4")
    assert len(calls) == len(BENCHMARK_CASES)
    assert report["local_model"]["passed_cases"] == len(BENCHMARK_CASES)
    assert report["local_model"]["cases"][0]["runtime_reported_token_counts"]["prompt_tokens"] == 10
    assert report["model"]["declared_quantization"] == "int4"
    assert report["model"]["revision_attested_by_runtime"] is False


def test_rejects_repeated_json_properties():
    with pytest.raises(LocalServiceError, match="strict JSON"):
        _response(
            {
                "model": MODEL_ID,
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": '{"answer": null, "answer": null}'},
                    }
                ],
            }
        )
