# Public evidence registry

Export the reviewed registry with `uv run --locked python -m src.api.evidence`.
The manifest contains source identities and revisions, review dates, usage rights,
applicability, stable citations, fixture digests and a canonical manifest digest.
Version the registry when the corpus or benchmark labels change.

The indexed fixtures are project-authored and synthetic. Official model, license
and search documentation appear as link metadata. Their content is excluded from the
index. The current cases test grounded fixture recall and unanswerable requests
without clinical claims, personal data or third-party full text.

The benchmark has six answerable questions with explicit citation labels and two
unanswerable prompts. Keep their results distinct when comparing retrieval and
answering systems. A new source needs a rights and applicability review before its
content can enter a published corpus.

## Retrieval benchmark

Run `uv run --locked python -m src.api.evidence_retrieval` for the deterministic
offline comparison. Add `--qdrant-url http://127.0.0.1:6333` to also test a
local Qdrant instance. The benchmark creates and removes a uniquely named scratch
collection containing synthetic fixtures and checks returned citation identifiers
and corpus metadata. See the [Qdrant Query Points API](https://api.qdrant.tech/api-reference/search/query-points).

The benchmark reports Recall@3, Precision@3, reciprocal rank and NDCG for each
retrieval method. Dense vectors here are reproducible concept vectors, and the
reranker uses deterministic phrase and term features. A live local run using
Qdrant 1.20.2 (image digest
`sha256:f60765106f26981dabc593d88fe4d0c8138893442c7c59d62257390891b65277`)
matched offline Recall@3. Sparse retrieval found 5 of 6 expected sources.
Dense retrieval, fusion and reranking each found 6 of 6. These are fixture results.
