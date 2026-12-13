# Run MedGemma 2 E4B locally on Windows

The owner selected the LiteRT-LM bundle for the first synthetic benchmark on 9 December 2026. Start on CPU with text inputs and an 8,192-token context. Revisit cloud inference if the runtime fails on the workstation or measured latency is unsuitable. The published bundle uses mixed INT4/INT8 quantization. Use synthetic fixtures and keep the model server on loopback.

## Get the approved artifact

Sign in to the [bundle page](https://huggingface.co/litert-community/medgemma-2-e4b-it-litert-lm), review the terms, and request access. After access is granted, use a read token with access to that repository when `hf auth login` prompts. Run in PowerShell with `uv` available. The download goes outside the Git checkout. Allow room for the 4.69 GB download and a second copy in the runtime registry.

```powershell
uv tool install huggingface_hub
uv tool install 'litert-lm==0.20.1'
uv tool update-shell
```

Reopen PowerShell if the tools are missing from PATH. Run the remaining steps from the Personal Health checkout when invoking the evaluator.

```powershell
hf auth login
$revision = '077ef7b1dcf9f25bc846966d45fbe7f9264a3ddc'
$modelDir = Join-Path $env:LOCALAPPDATA 'PersonalHealthModels'
hf download litert-community/medgemma-2-e4b-it-litert-lm medgemma-2-e4b-it.litertlm --revision $revision --local-dir $modelDir
$modelFile = Join-Path $modelDir 'medgemma-2-e4b-it.litertlm'
Get-FileHash $modelFile -Algorithm SHA256
litert-lm run $modelFile --backend=cpu --max-num-tokens=8192 --prompt='Reply with the word ready.'
```

Stop at any failed command and resolve it before continuing. A successful smoke test means the runtime loaded the artifact and produced text.

## Run the fixture benchmark

Import the pinned local file under the model ID the evaluator sends. Merge the following model entry into `%USERPROFILE%\.litert-lm\config.json`, preserving any existing settings.

```powershell
litert-lm import $modelFile google/medgemma-2-E4B-it
```

```json
{
  "models": {
    "google/medgemma-2-E4B-it": { "backend": "cpu", "max_num_tokens": 8192 }
  }
}
```

Start the server in one terminal and leave it running.

```powershell
litert-lm serve --host 127.0.0.1 --port 9379
```

The evaluator landed in the synthetic stack. If it is missing from your checkout, use `feat/task-032-medgemma-readiness` in a separate checkout or wait for the stack to land on `main`. In a second PowerShell terminal, from a checkout containing the evaluator, run:

```powershell
$revision = '077ef7b1dcf9f25bc846966d45fbe7f9264a3ddc'
uv run --locked python -m src.api.medgemma_evaluation
uv run --locked python -m src.api.medgemma_evaluation --runtime-url http://127.0.0.1:9379 --model-revision $revision --runtime-version 0.20.1 --quantization 'mixed INT4/INT8'
```

Record the file hash, runtime version, CPU, exit status, eight fixture results, citations, abstentions, latency and peak working set of the runtime process. Compare against the non-AI baseline of 8/8, including 2/2 abstentions. If Windows compatibility, loading, or benchmark execution fails, record the error and the last successful step in [HEA-3](https://linear.app/thyagocoan/issue/HEA-3/run-the-live-medgemma-benchmark-task-032).

[Google LiteRT-LM instructions](https://developers.google.com/edge/litert-lm/models/medgemma-2) · [Evaluator details](MEDGEMMA_EVALUATION.md)
