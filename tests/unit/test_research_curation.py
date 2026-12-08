import hashlib
import json
from urllib.parse import urlsplit

from api.evidence import registry_manifest
from api.research_curation import CC_BY_4, curation_manifest


def test_reviewed_manifest_has_stable_ids_rights_and_canonical_digest():
    manifest = curation_manifest()
    digest = manifest.pop("sha256")
    canonical = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    assert hashlib.sha256(canonical.encode("utf-8")).hexdigest() == digest
    sources = manifest["sources"]
    assert len({record["source_id"] for record in sources}) == len(sources)
    assert len({record["citation_id"] for record in sources}) == len(sources)
    for record in sources:
        expected = f"{record['source_id']}@{record['revision']}#{record['locator']}"
        assert record["citation_id"] == expected
        assert all(record[key] for key in ("attribution", "rights", "applicability", "limitations"))
        assert urlsplit(record["source_url"]).scheme == "https"
        assert urlsplit(record["rights_url"]).scheme == "https"
        if record["decision"] == "reviewed-summary":
            assert record["rights_url"] == CC_BY_4
            assert record["summary"]
        else:
            assert record["decision"] == "metadata-only"
            assert record["summary"] is None


def test_reviewed_curation_does_not_change_synthetic_benchmark_corpus():
    synthetic = registry_manifest()
    curated = curation_manifest()
    assert {chunk["citation_id"] for chunk in synthetic["chunks"]}.isdisjoint(
        record["citation_id"] for record in curated["sources"]
    )
    assert synthetic["sha256"] == "4ede413c0277a6c2f2efdde1e672c4bed9403256bd405983d928f265fac8d2df"


def test_rebuilds_isolated_curated_benchmark_without_metadata_only_sources():
    from api.research_curation import benchmark_curation

    report = benchmark_curation()
    assert len(report["indexed_citations"]) == 2
    assert all(case["correct_at_1"]["rerank"] for case in report["cases"])
