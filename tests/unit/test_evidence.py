import hashlib
import json

from api.evidence import BENCHMARK_CASES, CHUNKS, SOURCES, registry_manifest


def test_registry_has_reproducible_content_digest_and_unique_ids():
    manifest = registry_manifest()
    digest = manifest.pop("sha256")
    canonical = json.dumps(manifest, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    assert hashlib.sha256(canonical.encode("utf-8")).hexdigest() == digest
    assert len({source.source_id for source in SOURCES}) == len(SOURCES)
    assert len({chunk.citation_id for chunk in CHUNKS}) == len(CHUNKS)
    assert len({case.query_id for case in BENCHMARK_CASES}) == len(BENCHMARK_CASES)


def test_citations_resolve_to_synthetic_source_revision_and_expected_fact():
    sources = {(source.source_id, source.revision): source for source in SOURCES}
    citations = {chunk.citation_id: chunk for chunk in CHUNKS}
    for chunk in CHUNKS:
        source = sources[chunk.source_id, chunk.source_revision]
        assert source.kind == "synthetic"
        assert source.rights and source.applicability
        assert chunk.sha256 == hashlib.sha256(chunk.excerpt.encode("utf-8")).hexdigest()
    for case in BENCHMARK_CASES:
        assert bool(case.relevant_citations) == (case.expected_answer is not None)
        for citation in case.relevant_citations:
            assert f"{case.fact_key} = {case.expected_answer}." in citations[citation].excerpt
