"""Export a reviewed public source manifest separately from synthetic benchmarks."""

import argparse
import hashlib
import json
from dataclasses import asdict, dataclass
from typing import Literal

from .evidence import Chunk
from .evidence_retrieval import PublicCorpus

CURATION_VERSION = "1.0.0"
REVIEWED_AT = "2026-12-08"
CC_BY_4 = "https://creativecommons.org/licenses/by/4.0/"


@dataclass(frozen=True, slots=True)
class ReviewedSource:
    source_id: str
    revision: str
    locator: str
    title: str
    attribution: str
    source_url: str
    rights_url: str
    rights: str
    decision: Literal["reviewed-summary", "metadata-only"]
    applicability: str
    limitations: str
    summary: str | None = None

    @property
    def citation_id(self) -> str:
        return f"{self.source_id}@{self.revision}#{self.locator}"


REVIEWED_SOURCES = (
    ReviewedSource(
        source_id="E-H01",
        revision="2020-v6-a62",
        locator="design-and-principle",
        title="Real-time pressure mapping smart insole system based on a controllable "
        "vertical pore dielectric layer",
        attribution="Juan Tao, Ming Dong, Li Li, Chunfeng Wang, Jing Li, Yue Liu, "
        "Rongrong Bao and Caofeng Pan (2020). DOI 10.1038/s41378-020-0171-1.",
        source_url="https://www.nature.com/articles/s41378-020-0171-1",
        rights_url=CC_BY_4,
        rights="Publisher lists CC BY 4.0. Project summary paraphrases the paper. "
        "Preserve attribution and license notice. Check separate credits before reusing media.",
        decision="reviewed-summary",
        applicability="Engineering precedent for capacitive insole readout.",
        limitations="The array, dielectric and electronics differ from the proposed "
        "256-intersection design. The paper does not establish performance of our hardware.",
        summary="The paper reports about 28 array readings per second from a "
        "24-channel capacitive insole setup.",
    ),
    ReviewedSource(
        source_id="E-H02",
        revision="2024-v24-i15-a4918",
        locator="methods-data-collection",
        title="Center of Pressure Measurement Accuracy via Insoles with a Reduced "
        "Pressure Sensor Number during Gaits",
        attribution="P. X. Fuchs, W.-H. Chen and T.-Y. Shiang (2024). DOI 10.3390/s24154918.",
        source_url="https://www.mdpi.com/1424-8220/24/15/4918",
        rights_url=CC_BY_4,
        rights="Publisher lists CC BY 4.0. Project summary paraphrases the paper. "
        "Preserve attribution and license notice.",
        decision="reviewed-summary",
        applicability="Design precedent for evaluating sensor placement and "
        "center-of-pressure reconstruction.",
        limitations="The reduced layouts were simulated from existing recordings. "
        "Commercial sensor performance does not establish accuracy of our coupon.",
        summary="The authors used a commercial 99-sensor capacitive insole at "
        "100 Hz and reported a calibration range of 20 to 600 kPa.",
    ),
    ReviewedSource(
        source_id="E-C01-ACR",
        revision="2025-update-published-2026",
        locator="bibliographic-record",
        title="ACR Appropriateness Criteria: Chronic Foot Pain, Update 2025",
        attribution="ACR Expert Panel on Musculoskeletal Imaging (2026). "
        "DOI 10.1016/j.jacr.2026.01.012.",
        source_url="https://pubmed.ncbi.nlm.nih.gov/41701128/",
        rights_url="https://pubmed.ncbi.nlm.nih.gov/41701128/#copyright",
        rights="The publisher's copyright statement reserves rights. No article text reproduced.",
        decision="metadata-only",
        applicability="Bibliographic reference for clinician-led evaluation of imaging options.",
        limitations="Clinical applicability and any text reuse require separate review. "
        "The register does not support test ordering.",
    ),
    ReviewedSource(
        source_id="E-N01",
        revision="licence-checked-2026-12-08",
        locator="data-user-licence",
        title="Australian Food Composition Database data user licence",
        attribution="Food Standards Australia New Zealand",
        source_url="https://www.foodstandards.gov.au/science-data/food-nutrient-databases/afcd",
        rights_url="https://www.foodstandards.gov.au/science-data/monitoringnutrients/afcd/"
        "datauserlicenceagreement",
        rights="FSANZ-specific terms have conditions for distribution and modification, "
        "including required notices and attribution. This record includes no nutrient data.",
        decision="metadata-only",
        applicability="Primary licensing reference before packaging Australian nutrition data.",
        limitations="Evaluate the exact dataset release and intended redistribution before use.",
    ),
    ReviewedSource(
        source_id="E-N02",
        revision="licence-checked-2026-12-08",
        locator="api-guide-licensing",
        title="FoodData Central API Guide",
        attribution="U.S. Department of Agriculture, Agricultural Research Service",
        source_url="https://fdc.nal.usda.gov/api-guide/",
        rights_url="https://fdc.nal.usda.gov/api-guide/#licensing",
        rights="USDA publishes FoodData Central data under CC0 1.0 and requests attribution. "
        "This record includes no nutrient data.",
        decision="metadata-only",
        applicability="Primary licensing reference before packaging USDA nutrition data.",
        limitations="Study the chosen release and data type before comparing nutrient values.",
    ),
)


def curation_manifest() -> dict:
    """Return a change-detectable public export with review state for each item."""
    manifest = {
        "curation_version": CURATION_VERSION,
        "reviewed_at": REVIEWED_AT,
        "visibility": "public",
        "sources": [
            asdict(source) | {"citation_id": source.citation_id} for source in REVIEWED_SOURCES
        ],
    }
    canonical = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return manifest | {"sha256": hashlib.sha256(canonical.encode("utf-8")).hexdigest()}


def benchmark_curation() -> dict:
    """Build an isolated index from only the approved summaries and validate its citations."""
    sources = {
        source.source_id: source
        for source in REVIEWED_SOURCES
        if source.decision == "reviewed-summary" and source.summary
    }
    chunks = tuple(
        Chunk(source.source_id, source.revision, source.locator, source.title, source.summary)
        for source in sources.values()
    )
    corpus = PublicCorpus(chunks)
    cases = [
        ("vertical pore dielectric layer 24-channel", "E-H01"),
        ("center of pressure reduced sensor number 99-sensor calibration range", "E-H02"),
    ]
    results = []
    for query, source_id in cases:
        citation = sources[source_id].citation_id
        ranks = corpus.rank(query)
        results.append(
            {
                "query": query,
                "expected": citation,
                "ranks": {name: order[:1] for name, order in ranks.items()},
                "correct_at_1": {name: order[:1] == [citation] for name, order in ranks.items()},
            }
        )
    return {
        "version": CURATION_VERSION,
        "manifest_sha256": curation_manifest()["sha256"],
        "indexed_citations": sorted(corpus.chunks),
        "cases": results,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--benchmark", action="store_true")
    options = parser.parse_args()
    print(json.dumps(benchmark_curation() if options.benchmark else curation_manifest(), indent=2))
