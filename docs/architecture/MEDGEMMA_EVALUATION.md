# MedGemma 2 E4B evaluation

Run `uv run --locked python -m src.api.medgemma_evaluation` for the non-AI
baseline against the public synthetic evidence registry. The baseline passed all
eight cases, including two abstentions. The evaluator checks exact fixture answers,
valid and relevant citations, and abstention when the benchmark offers no answer.
This small synthetic benchmark measures those behaviors under controlled conditions.

The candidate is Google's `google/medgemma-2-E4B-it`. Google publishes a 128K
token context window. The checkpoint requires gated access under HAI-DEF terms.
Record the terms review and approved artifact access before configuring a local
runtime. [Model card](https://developers.google.com/health-ai-developer-foundations/medgemma/model-card)
· [Checkpoint](https://huggingface.co/google/medgemma-2-E4B-it)
· [HAI-DEF terms](https://developers.google.com/health-ai-developer-foundations/terms)

The selected first live run uses the [LiteRT-LM Windows benchmark](MEDGEMMA_LITERT_WINDOWS.md). It tests the pinned quantized bundle separately from the canonical model weights.

For an approved runtime, pass `--runtime-url http://127.0.0.1:PORT` and
`--model-revision CHECKPOINT_COMMIT_SHA`. The runtime must expose an OpenAI-compatible
chat completion endpoint and load the declared revision. Record runtime version and
quantization when known. The report includes per-case latency, runtime-reported
token counts if available, citation and abstention scores, and runtime failures.
Measure peak runtime memory separately, together with machine and runtime details.
The report labels the revision as operator-declared.

Live inference remains pending gated checkpoint access and a configured local
runtime. No model latency, memory use or live accuracy has been measured. The
evaluator and fallback operate independently of the application and use the
synthetic benchmark only.

The [host and checkpoint preflight](MEDGEMMA_RUN_READINESS.md) records model
access, tested fallback results, and the procedure for a pinned local run.
