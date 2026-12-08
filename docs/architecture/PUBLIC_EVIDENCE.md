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
