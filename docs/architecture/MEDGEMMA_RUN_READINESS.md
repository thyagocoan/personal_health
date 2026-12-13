# MedGemma 2 E4B readiness and preflight

**TASK-032 · AI-01 · 8 December 2026 · Base `4ca059c`**

| Check | Evidence | State |
|---|---|---|
| Candidate and published documentation | Google publishes `google/medgemma-2-E4B-it` with a 128K-token published context window. The checkpoint listing is gated. The HAI-DEF terms and prohibited-use policy apply. [Google model card](https://developers.google.com/health-ai-developer-foundations/medgemma/model-card) · [Canonical checkpoint](https://huggingface.co/google/medgemma-2-E4B-it) · [Terms](https://developers.google.com/health-ai-developer-foundations/terms) | Documentation verified. Operator sign-off, artifact access and revision remain unverified. |
| Host capacity | Windows 11 Pro x64, Intel Core Ultra 7 165U, Intel integrated graphics, 31.46 GiB RAM, 15.65 GiB available at preflight and 421.57 GiB free on the workspace drive. Host values were observed with PowerShell CIM and drive checks. Integrated graphics acceleration is unverified. | Inventory only. Memory and storage availability vary with workload. |
| Project environment | `Get-Command` found no `litert_lm_main`, `litert-lm`, `vllm`, `ollama` or `nvidia-smi` on PATH. Python import discovery found neither `torch` nor `transformers` in the locked project environment. No approved loopback endpoint or artifact manifest was supplied for this run. | Runtime integration pending. |
| Non-AI baseline | `uv run --locked python -m src.api.medgemma_evaluation` exited 0. Evaluator v1.0.0 passed 8/8 cases, including 2/2 abstentions. Corpus SHA-256 `4ede413c0277a6c2f2efdde1e672c4bed9403256bd405983d928f265fac8d2df`. | Verified on the synthetic fixture set. |
| Live inference, peak memory and latency | Evaluator returned `local_model.status=not-run` with no configured local model runtime. Runtime memory returned `not-measured`. No accuracy, throughput, latency or model memory result was obtained. | Blocked pending approved access, pinned artifact and local runtime. |

## Proposed local configuration

Google's pre-converted LiteRT-LM E4B bundle is the more plausible first candidate on this shared-memory host. Google specifies a 4.69 GB bundle and approximately 4–5 GB active RAM under its documented mixed INT4/INT8 configurations. Google recommends an 8,192-token context, with a configurable LiteRT-LM limit up to 32,768 tokens. The figures are published reference values. The executable, Windows compatibility and CPU runtime overhead still require a local measurement. [Google AI Edge runtime specifications](https://developers.google.com/edge/litert-lm/models/medgemma-2)

The LiteRT-LM bundle is a distinct, gated artifact. Review the applicable terms and obtain operator approval for that artifact. Record both the canonical model and the exact bundle repository, commit SHA, file digest, runtime version and quantization. The evaluator currently expects an OpenAI-compatible local adapter at `/v1/chat/completions` whose model field is `google/medgemma-2-E4B-it`. Confirm that the adapter actually loads the pinned artifact and explains its model alias in the run record. A returned model name alone cannot attest revision or equivalence between quantizations. [LiteRT-LM bundle listing](https://huggingface.co/litert-community/medgemma-2-e4b-it-litert-lm) · [Evaluator interface](MEDGEMMA_EVALUATION.md)

## Authorized live-run checklist

1. Record the operator's terms and access decisions, pinned artifact identity, runtime build and text context. Keep the artifact outside the checkout and keep token values out of commands, reports and logs. Start with CPU, text, a small context and fixed generation settings. Keep the runtime egress blocked.
2. Bind the adapter to a literal loopback IP and dedicated port. Confirm that it serves the declared release locally. Leave clinical and application integrations disabled and use only the packaged public synthetic cases.
3. Capture the evaluator output and the exit code. Capture model process host peak working set from its known PID after warm-up and again at the end. Measure worker processes and device memory separately, if exposed by the runtime, with the method recorded. PowerShell `Get-Process -Id $runtimeProcessId | Select-Object PeakWorkingSet64` reports host working set for that process. It does not measure accelerator memory.
4. Repeat warm runs with the same settings and compare exact values, units, citation IDs, abstention, per-case latency, token counts where reported and resource use to the non-AI baseline. Flag unsupported answers, fabricated citations, missing abstention and output format failures. Report missing metrics explicitly. A pass on this fixture set only supports these cases and this exact config.

```powershell
uv run --locked python -m src.api.medgemma_evaluation `
  --runtime-url $localRuntimeUrl `
  --model-revision $approvedCheckpointCommit `
  --runtime-version $runtimeVersion `
  --quantization $runtimeQuantization
```

No checkpoint files were downloaded, terms accepted, credentials accessed or external service provisioned for this preflight. Keep the non-AI baseline available while live feasibility is unresolved.
