"""Research layer model files (RESEARCH_LAYER §5.2 and §8, ADR-016).

Subcommands:

  fetch   Download the pinned local embedding model, `intfloat/multilingual-e5-large` as
          fastembed's ONNX build, into <research-home>\\models\\multilingual-e5-large\\<revision>
          and verify the size and SHA-256 of every file. Files already present and correct are
          kept. A file that does not match is deleted and the command fails.

  prices  Fetch OpenRouter's public chat model, embedding model and zero-data-retention
          endpoint lists (GET, no key), price the configured models (RD13) and refuse any
          without a compliant ZDR endpoint. Writes <research-home>\\ai\\model-prices.json and
          one `price_refresh` record to <research-home>\\ai\\model-requests.jsonl.

  parity  Embed 200 synthetic public-style passages with the hosted
          `intfloat/multilingual-e5-large` and with the pinned local copy, both with the
          "passage: " prefix and L2 normalisation, and 30 synthetic questions locally with
          "query: ". Passes when the median cosine similarity is at least 0.995, the minimum
          at least 0.98 and the top-10 neighbours of every question are the same set in both
          indexes (RESEARCH_LAYER §5.2). Writes <research-home>\\ai\\parity-result.json. Needs
          a fresh price table (`prices`), the OpenRouter key and the local model (`fetch`).
          `--dry-run` reads no key, loads no model and sends nothing; it prints the plan.

<research-home> defaults to %LOCALAPPDATA%\\PersonalHealthResearch; `--home` overrides it. The
model never goes inside the checkout. The download goes only to huggingface.co and its
`*.hf.co` file CDN over HTTPS, at a fixed revision, with a generic User-Agent and no token or
account header (RD1: a one-time model download from Hugging Face). `prices` and `parity` go
only to openrouter.ai (`api.research.model_client`). The key is read as
`api.openrouter_client.read_config` reads it (process environment, then the checkout's
`.env`) and is never printed.

Usage, from the checkout root:

  uv run --locked python -m scripts.research_model fetch [--home PATH]
  uv run --locked python -m scripts.research_model prices [--home PATH]
  uv run --locked python -m scripts.research_model parity [--home PATH] [--dry-run]

Exit codes: 0 verified, prices all compliant or parity passed; 1 download, verification,
request or configuration failure; 2 usage; 3 a configured model was refused (prices) or parity
failed.
"""

import argparse
import hashlib
import json
import os
import sys
import urllib.request
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import BinaryIO
from urllib.parse import quote, urlsplit

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "src"))

from api.research import embedding, model_client, spend

HOME_DIRECTORY_NAME = "PersonalHealthResearch"
DOWNLOAD_HOST = "huggingface.co"
CDN_SUFFIX = ".hf.co"
USER_AGENT = "research-model-fetch/1"
TIMEOUT_S = 60
MAX_REDIRECTS = 5
_BLOCK = 1024 * 1024

OpenUrl = Callable[[str], BinaryIO]


class FetchError(RuntimeError):
    """The model could not be downloaded or verified; carries a fixed code."""

    def __init__(self, code: str, name: str | None = None):
        super().__init__(f"{code}: {name}" if name else code)
        self.code = code
        self.name = name


def allowed_url(url: str) -> bool:
    """HTTPS to huggingface.co or its `*.hf.co` CDN, default port, no credentials."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    return (
        parts.scheme == "https"
        and parts.username is None
        and parts.password is None
        and parts.port in (None, 443)
        and (host == DOWNLOAD_HOST or (host.endswith(CDN_SUFFIX) and len(host) > len(CDN_SUFFIX)))
    )


class _CheckedRedirects(urllib.request.HTTPRedirectHandler):
    max_redirections = MAX_REDIRECTS

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not allowed_url(newurl):
            raise FetchError("redirect-refused")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def default_open(url: str) -> BinaryIO:
    if not allowed_url(url):
        raise FetchError("url-refused")
    opener = urllib.request.build_opener(_CheckedRedirects())
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
    return opener.open(request, timeout=TIMEOUT_S)


def file_url(name: str) -> str:
    return (
        f"https://{DOWNLOAD_HOST}/{embedding.HF_REPOSITORY}/resolve/"
        f"{embedding.HF_REVISION}/{quote(name)}"
    )


def default_home() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    if not base:
        raise FetchError("home-unknown")
    return Path(base) / HOME_DIRECTORY_NAME


def _inside_checkout(path: Path) -> bool:
    try:
        path.resolve().relative_to(_REPO_ROOT)
    except ValueError:
        return False
    return True


def _download(directory: Path, pinned: embedding.PinnedFile, open_url: OpenUrl) -> None:
    final = directory / pinned.name
    partial = directory / f"{pinned.name}.part"
    partial.unlink(missing_ok=True)
    digest = hashlib.sha256()
    received = 0
    try:
        with open_url(file_url(pinned.name)) as response, open(partial, "xb") as out:
            while block := response.read(_BLOCK):
                received += len(block)
                if received > pinned.size:
                    raise FetchError("size-mismatch", pinned.name)
                digest.update(block)
                out.write(block)
        if received != pinned.size:
            raise FetchError("size-mismatch", pinned.name)
        if digest.hexdigest() != pinned.sha256:
            raise FetchError("hash-mismatch", pinned.name)
        os.replace(partial, final)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise


def fetch(
    home: Path,
    *,
    open_url: OpenUrl = default_open,
    files: Sequence[embedding.PinnedFile] = embedding.PINNED_FILES,
) -> dict:
    """Download missing or wrong files, then verify every pinned file. Returns a report."""
    directory = embedding.model_directory(Path(home))
    if _inside_checkout(directory):
        raise FetchError("home-inside-checkout")
    directory.mkdir(parents=True, exist_ok=True)
    report = []
    for pinned in files:
        try:
            embedding.verify_file(directory, pinned)
            status = "present"
        except embedding.ModelIntegrityError as error:
            if error.code == "not-a-regular-file":
                raise FetchError(error.code, pinned.name) from None
            (directory / pinned.name).unlink(missing_ok=True)
            _download(directory, pinned, open_url)
            status = "downloaded"
        report.append(
            {"name": pinned.name, "size": pinned.size, "sha256": pinned.sha256, "status": status}
        )
    try:
        embedding.verify_model_files(directory, files)
    except embedding.ModelIntegrityError as error:
        raise FetchError(error.code, error.name) from None
    return {
        "model": embedding.MODEL_NAME,
        "repository": embedding.HF_REPOSITORY,
        "revision": embedding.HF_REVISION,
        "directory": str(directory),
        "total_bytes": sum(pinned.size for pinned in files),
        "files": report,
        "verified": True,
    }


def _command_fetch(args: argparse.Namespace) -> int:
    try:
        home = Path(args.home) if args.home else default_home()
        report = fetch(home)
    except FetchError as error:
        print(json.dumps({"verified": False, "error": error.code, "file": error.name}))
        return 1
    except OSError as error:
        # Network and disk errors: report the class only.
        print(json.dumps({"verified": False, "error": type(error).__name__}))
        return 1
    print(json.dumps(report, indent=2))
    return 0


# ---------------------------------------------------------------------- prices and parity (RESEARCH-08)

AI_DIRECTORY = "ai"
PRICE_FILE = "model-prices.json"
LEDGER_FILE = "model-requests.jsonl"
PARITY_FILE = "parity-result.json"
PARITY_MODEL = spend.DEFAULT_MODELS["embed_bulk"]
PARITY_MEDIAN_MIN = 0.995
PARITY_MIN = 0.98
PARITY_TOP_K = 10
PARITY_BATCH = 50
# Used by --dry-run when no fresh price table is present: $0.01 per million input tokens, the
# endpoints/zdr price of the DeepInfra endpoint on 11 December 2026.
ASSUMED_EMBED_USD_PER_TOKEN = "0.00000001"

# Synthetic topics in English, Portuguese and Spanish. They are generic public-research
# subjects, not taken from any owner record.
_PARITY_TOPICS = (
    ("vitamin D status", "níveis de vitamina D", "niveles de vitamina D"),
    ("serum ferritin", "ferritina sérica", "ferritina sérica"),
    ("glycated haemoglobin", "hemoglobina glicada", "hemoglobina glucosilada"),
    ("LDL cholesterol", "colesterol LDL", "colesterol LDL"),
    ("thyroid-stimulating hormone", "hormônio tireoestimulante", "hormona estimulante de tiroides"),
    ("sleep duration", "duração do sono", "duración del sueño"),
    ("resistance training", "treino de força", "entrenamiento de fuerza"),
    (
        "high-intensity interval training",
        "treino intervalado de alta intensidade",
        "entrenamiento interválico de alta intensidad",
    ),
    ("resting heart rate", "frequência cardíaca de repouso", "frecuencia cardíaca en reposo"),
    ("blood pressure", "pressão arterial", "presión arterial"),
    ("vitamin B12", "vitamina B12", "vitamina B12"),
    ("C-reactive protein", "proteína C reativa", "proteína C reactiva"),
    ("kidney function", "função renal", "función renal"),
    ("liver enzymes", "enzimas hepáticas", "enzimas hepáticas"),
    ("omega-3 fatty acids", "ácidos graxos ômega-3", "ácidos grasos omega-3"),
    ("dietary fibre", "fibra alimentar", "fibra dietética"),
    ("daily step count", "contagem diária de passos", "recuento diario de pasos"),
    ("cardiorespiratory fitness", "aptidão cardiorrespiratória", "capacidad cardiorrespiratoria"),
    ("body composition", "composição corporal", "composición corporal"),
    ("uric acid", "ácido úrico", "ácido úrico"),
    ("testosterone", "testosterona", "testosterona"),
    ("cortisol rhythm", "ritmo do cortisol", "ritmo del cortisol"),
    (
        "heart rate variability",
        "variabilidade da frequência cardíaca",
        "variabilidad de la frecuencia cardíaca",
    ),
    ("triglycerides", "triglicerídeos", "triglicéridos"),
    ("fasting glucose", "glicemia de jejum", "glucosa en ayunas"),
    ("iron deficiency anaemia", "anemia ferropriva", "anemia ferropénica"),
    ("magnesium intake", "ingestão de magnésio", "ingesta de magnesio"),
    ("sodium intake", "consumo de sódio", "consumo de sodio"),
    ("endurance running", "corrida de resistência", "carrera de resistencia"),
    ("commuting by bicycle", "deslocamento de bicicleta", "desplazamiento en bicicleta"),
    ("sedentary time", "tempo sedentário", "tiempo sedentario"),
    ("bone mineral density", "densidade mineral óssea", "densidad mineral ósea"),
    (
        "gut microbiome diversity",
        "diversidade do microbioma intestinal",
        "diversidad del microbioma intestinal",
    ),
    ("caffeine consumption", "consumo de cafeína", "consumo de cafeína"),
    ("alcohol intake", "consumo de álcool", "consumo de alcohol"),
    ("influenza vaccination", "vacinação contra a gripe", "vacunación antigripal"),
    ("platelet count", "contagem de plaquetas", "recuento de plaquetas"),
    ("white blood cell count", "contagem de leucócitos", "recuento de leucocitos"),
    ("lipoprotein(a)", "lipoproteína(a)", "lipoproteína(a)"),
    ("apolipoprotein B", "apolipoproteína B", "apolipoproteína B"),
)
_PARITY_QUESTIONS = 30


def parity_corpus() -> tuple[list[str], list[str]]:
    """200 synthetic public-style passages and 30 synthetic questions, in three languages."""
    passages, questions = [], []
    for index, (en, pt, es) in enumerate(_PARITY_TOPICS):
        n = 40 + (index * 37) % 900
        weeks = 4 + index % 20
        years = 2 + index % 15
        studies = 5 + index % 40
        passages += [
            (
                f"In a randomised controlled trial of {n} adults, the authors compared changes in "
                f"{en} after {weeks} weeks between the intervention and control groups."
            ),
            (
                f"This prospective cohort followed {n * 3} participants for {years} years and "
                f"reported associations between {en} and incident cardiovascular events."
            ),
            (
                f"Uma revisão sistemática de {studies} estudos resumiu as evidências publicadas "
                f"sobre {pt} em adultos mais velhos."
            ),
            (
                f"Un estudio transversal con {n + 11} voluntarios describió la distribución de "
                f"{es} según la edad y el sexo."
            ),
            (
                f"A registered trial is recruiting {n + 5} volunteers to test how {en} "
                f"responds to a structured {weeks}-week programme."
                if index % 2 == 0
                else f"Um ensaio registrado avaliará {pt} em {n + 5} voluntários durante "
                f"{weeks} semanas."
            ),
        ]
        if index < _PARITY_QUESTIONS:
            questions.append(
                (
                    f"What does published research report about {en} in adults?",
                    f"O que os estudos publicados relatam sobre {pt} em adultos?",
                    f"¿Qué informan los estudios publicados sobre {es} en adultos?",
                )[index % 3]
            )
    return passages, questions


def corpus_sha256(passages: Sequence[str], questions: Sequence[str]) -> str:
    digest = hashlib.sha256()
    for text in [*passages, "\x00", *questions]:
        digest.update(text.encode("utf-8") + b"\n")
    return digest.hexdigest()


def compare_vectors(local_passages, hosted_passages, local_questions, *, k: int = PARITY_TOP_K):
    """Parity metrics between two L2-normalised passage matrices, with local query vectors."""
    import numpy as np

    local_passages = np.asarray(local_passages, dtype=np.float64)
    hosted_passages = np.asarray(hosted_passages, dtype=np.float64)
    local_questions = np.asarray(local_questions, dtype=np.float64)
    if local_passages.shape != hosted_passages.shape or local_passages.shape[0] < k:
        raise FetchError("parity-shape-mismatch")
    cosines = np.sum(local_passages * hosted_passages, axis=1)
    local_scores = local_questions @ local_passages.T
    hosted_scores = local_questions @ hosted_passages.T
    same_set = same_order = 0
    for local_row, hosted_row in zip(local_scores, hosted_scores, strict=True):
        local_top = [int(i) for i in np.argsort(-local_row, kind="stable")[:k]]
        hosted_top = [int(i) for i in np.argsort(-hosted_row, kind="stable")[:k]]
        same_set += set(local_top) == set(hosted_top)
        same_order += local_top == hosted_top
    median = float(np.median(cosines))
    minimum = float(np.min(cosines))
    questions = int(local_questions.shape[0])
    return {
        "passages": int(local_passages.shape[0]),
        "questions": questions,
        "cosine_median": round(median, 6),
        "cosine_min": round(minimum, 6),
        "cosine_p05": round(float(np.percentile(cosines, 5)), 6),
        "below_min": int(np.sum(cosines < PARITY_MIN)),
        "top_k": k,
        "top_k_same_set": same_set,
        "top_k_same_order": same_order,
        "passed": bool(
            median >= PARITY_MEDIAN_MIN and minimum >= PARITY_MIN and same_set == questions
        ),
    }


def _ai_directory(home: Path) -> Path:
    directory = Path(home) / AI_DIRECTORY
    if _inside_checkout(directory):
        raise FetchError("home-inside-checkout")
    return directory


def _now() -> datetime:
    return datetime.now(UTC)


def prices(home: Path, *, client: model_client.ModelClient, now=_now) -> dict:
    """Refresh the price table for the configured models; one `price_refresh` record."""
    directory = _ai_directory(home)
    ledger = spend.JsonlLedger(directory / LEDGER_FILE)
    wanted = sorted(set(spend.DEFAULT_MODELS.values()))
    try:
        lists = client.fetch_public_lists()
        table = spend.build_price_table(
            lists["models"], lists["embedding_models"], lists["zdr"], wanted, now=now()
        )
    except model_client.ModelClientError as error:
        _record_refresh(ledger, now(), error.code, error.http_status)
        raise FetchError(error.code) from None
    except spend.SpendError as error:
        _record_refresh(ledger, now(), "list-invalid", 200)
        raise FetchError(error.code) from None
    table.save(directory / PRICE_FILE)
    _record_refresh(ledger, now(), "ok", 200)
    models = {}
    for name, price in table.models.items():
        entry = {"kind": price.kind, "compliant": price.compliant, "refusal": price.refusal}
        if price.compliant:
            per_million = Decimal(1_000_000)
            entry.update(
                {
                    "canonical_slug": price.canonical_slug,
                    "zdr_providers": list(price.providers),
                    "input_usd_per_million_max": str(
                        max(p.input_usd for p in price.prices) * per_million
                    ),
                    "output_usd_per_million_max": str(
                        max(p.output_usd for p in price.prices) * per_million
                    ),
                    "long_context_tiers": any(p.tiers for p in price.prices),
                    "response_format": "response_format" in price.parameters,
                    "structured_outputs": "structured_outputs" in price.parameters,
                    "temperature": "temperature" in price.parameters,
                }
            )
        models[name] = entry
    return {
        "fetched_at": table.fetched_at.isoformat(),
        "price_table": str(directory / PRICE_FILE),
        "models": models,
        "all_compliant": all(price.compliant for price in table.models.values()),
    }


def _record_refresh(ledger, at: datetime, outcome: str, status: int | None) -> None:
    ledger.record(
        spend.ModelRequestRecord(
            at=at,
            feature="price_refresh",
            model=spend.PRICE_REFRESH_MODEL,
            outcome=outcome,
            includes_owner_question=False,
            http_status=status,
        )
    )


def parity_plan(home: Path | None, *, now=_now) -> dict:
    """What `parity` would send, without a key, a model or the network."""
    passages, questions = parity_corpus()
    prefixed = [embedding.PASSAGE_PREFIX + text for text in passages]
    batches = [prefixed[i : i + PARITY_BATCH] for i in range(0, len(prefixed), PARITY_BATCH)]
    body_bytes = [
        len(
            json.dumps(
                {
                    "model": PARITY_MODEL,
                    "input": batch,
                    "provider": dict(model_client.PROVIDER_POLICY),
                },
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode("utf-8")
        )
        for batch in batches
    ]
    bound = sum(len(t.encode("utf-8")) + model_client.EMBED_SPECIAL_TOKENS for t in prefixed)
    price_source = "assumed"
    worst = spend.to_usd(Decimal(ASSUMED_EMBED_USD_PER_TOKEN) * bound)
    if home is not None:
        try:
            table = spend.PriceTable.load(_ai_directory(home) / PRICE_FILE)
            price = table.require(PARITY_MODEL, now(), kind="embedding")
            worst = sum(
                (
                    spend.worst_case_usd(
                        price,
                        sum(len(t.encode()) + model_client.EMBED_SPECIAL_TOKENS for t in batch),
                        0,
                    )
                    for batch in batches
                ),
                Decimal(0),
            )
            price_source = "price-table"
        except (spend.SpendError, FetchError) as error:
            price_source = f"assumed ({error.code})"
    return {
        "dry_run": True,
        "host": model_client.HOST,
        "path": model_client.EMBEDDINGS_PATH,
        "model": PARITY_MODEL,
        "provider": dict(model_client.PROVIDER_POLICY),
        "passages": len(passages),
        "questions_embedded_locally": len(questions),
        "requests": len(batches),
        "request_bytes_max": max(body_bytes),
        "input_token_bound": bound,
        "worst_case_usd": str(worst),
        "price_source": price_source,
        "corpus_sha256": corpus_sha256(passages, questions),
        "thresholds": {
            "cosine_median_min": PARITY_MEDIAN_MIN,
            "cosine_min": PARITY_MIN,
            "top_k_same_set": PARITY_TOP_K,
        },
    }


def parity(
    home: Path, *, client: model_client.ModelClient, local: embedding.Embedder, now=_now
) -> dict:
    """Run the parity gate; writes the result file whether it passes or not."""
    import numpy as np

    directory = _ai_directory(home)
    passages, questions = parity_corpus()
    hosted, norms, served, providers = [], [], set(), set()
    cost, requests = Decimal(0), 0
    for start in range(0, len(passages), PARITY_BATCH):
        result = client.embed_passages(passages[start : start + PARITY_BATCH], model=PARITY_MODEL)
        hosted.append(result.vectors)
        norms.append(result.raw_norms)
        served.add(result.model)
        providers.add(result.provider or "unreported")
        cost += result.cost_usd
        requests += result.requests
    hosted_vectors = np.concatenate(hosted)
    raw_norms = np.concatenate(norms)
    local_passages = local.embed_passages(passages)
    local_questions = local.embed_queries(questions)
    metrics = compare_vectors(local_passages, hosted_vectors, local_questions)
    report = {
        "checked_at": now().isoformat(),
        "model": PARITY_MODEL,
        "served_models": sorted(served),
        "providers": sorted(providers),
        "local_repository": embedding.HF_REPOSITORY,
        "local_revision": embedding.HF_REVISION,
        "prefix": embedding.PASSAGE_PREFIX.strip(),
        "normalisation": "l2-both-sides",
        "hosted_raw_norm_median": round(float(np.median(raw_norms)), 6),
        "corpus_sha256": corpus_sha256(passages, questions),
        "requests": requests,
        "cost_usd": str(cost),
        "thresholds": {
            "cosine_median_min": PARITY_MEDIAN_MIN,
            "cosine_min": PARITY_MIN,
            "top_k_same_set": PARITY_TOP_K,
        },
        **metrics,
    }
    directory.mkdir(parents=True, exist_ok=True)
    partial = directory / f"{PARITY_FILE}.part"
    partial.write_text(json.dumps(report, indent=2), "utf-8")
    os.replace(partial, directory / PARITY_FILE)
    return report


def _load_key() -> model_client.ApiKey:
    """The key as the lab cross-check reads it; only a reason code ever leaves this function."""
    from api import openrouter_client

    config, reason = openrouter_client.config_status()
    if config is None:
        raise FetchError(reason or "key-missing")
    try:
        return model_client.ApiKey(config.key)
    except model_client.ModelClientError as error:
        raise FetchError(error.code) from None


def _command_prices(args: argparse.Namespace) -> int:
    try:
        home = Path(args.home) if args.home else default_home()
        report = prices(home, client=model_client.ModelClient())
    except FetchError as error:
        print(json.dumps({"refreshed": False, "error": error.code}))
        return 1
    except OSError as error:
        print(json.dumps({"refreshed": False, "error": type(error).__name__}))
        return 1
    print(json.dumps(report, indent=2))
    return 0 if report["all_compliant"] else 3


def _command_parity(args: argparse.Namespace) -> int:
    try:
        if args.dry_run:
            try:
                home = Path(args.home) if args.home else default_home()
            except FetchError:
                home = None
            print(json.dumps(parity_plan(home), indent=2))
            return 0
        home = Path(args.home) if args.home else default_home()
        directory = _ai_directory(home)
        table = spend.PriceTable.load(directory / PRICE_FILE)
        guard = spend.SpendGuard(spend.JsonlLedger(directory / LEDGER_FILE), spend.Caps())
        client = model_client.ModelClient(_load_key(), table, guard)
        local = embedding.load_local_embedder(embedding.model_directory(home))
        report = parity(home, client=client, local=local)
    except (FetchError, spend.SpendError, model_client.ModelClientError) as error:
        print(json.dumps({"passed": False, "error": error.code}))
        return 1
    except embedding.ModelIntegrityError as error:
        print(json.dumps({"passed": False, "error": error.code, "file": error.name}))
        return 1
    except embedding.EmbeddingError as error:
        print(json.dumps({"passed": False, "error": error.code}))
        return 1
    except OSError as error:
        print(json.dumps({"passed": False, "error": type(error).__name__}))
        return 1
    print(json.dumps(report, indent=2))
    return 0 if report["passed"] else 3


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="research_model", description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    fetch_parser = commands.add_parser("fetch", help="download and verify the pinned model")
    fetch_parser.add_argument("--home", help="research home (default %%LOCALAPPDATA%%\\...)")
    fetch_parser.set_defaults(handler=_command_fetch)
    prices_parser = commands.add_parser("prices", help="refresh model prices and ZDR checks")
    prices_parser.add_argument("--home", help="research home (default %%LOCALAPPDATA%%\\...)")
    prices_parser.set_defaults(handler=_command_prices)
    parity_parser = commands.add_parser("parity", help="hosted against local embedding parity")
    parity_parser.add_argument("--home", help="research home (default %%LOCALAPPDATA%%\\...)")
    parity_parser.add_argument(
        "--dry-run", action="store_true", help="print the plan; no key, model or network"
    )
    parity_parser.set_defaults(handler=_command_parity)
    args = parser.parse_args(argv)
    return args.handler(args)


if __name__ == "__main__":
    sys.exit(main())
