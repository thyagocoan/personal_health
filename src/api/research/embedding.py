"""Local dense embeddings with `intfloat/multilingual-e5-large` (RESEARCH_LAYER §5.2, RD5).

The model runs on the PC through fastembed's ONNX build `Qdrant/multilingual-e5-large-onnx`,
pinned by repository revision and by the SHA-256 and size of every file it loads. It is only
ever loaded from `<research-home>\\models\\multilingual-e5-large\\<revision>`, which
`scripts/research_model.py fetch` fills; loading never downloads. A directory whose files do
not match the pins is refused before any file is opened by fastembed or onnxruntime.

Prefix rule, from the model card (https://huggingface.co/intfloat/multilingual-e5-large,
checked 11 December 2026): every input starts with "query: " or "passage: ", even for
non-English text; "query: " for questions, "passage: " for the indexed text. fastembed adds no
prefix itself, so this module adds it.

Normalisation: the card L2-normalises after mean pooling. fastembed's `PooledEmbedding`, which
serves this model, mean-pools but does not normalise (fastembed 0.9.1,
`fastembed/text/pooled_embedding.py`), so this module normalises.

Model output is treated as untrusted: shape, dimension and finiteness are checked, and a zero
vector is refused.
"""

import hashlib
import os
import stat
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import numpy as np

MODEL_NAME = "intfloat/multilingual-e5-large"
MODEL_SLUG = "multilingual-e5-large"
HF_REPOSITORY = "Qdrant/multilingual-e5-large-onnx"
# Commit of 24 September 2026 (licence metadata only); the weights date from 16 January 2024.
HF_REVISION = "ac6781cd1cf88b8306a536d7c9d18a5bd57cc14b"
FASTEMBED_VERSION = "0.9.1"
DIMENSION = 1024
MAX_MODEL_TOKENS = 512
QUERY_PREFIX = "query: "
PASSAGE_PREFIX = "passage: "
MAX_BATCH = 256
MAX_QUERY_CHARS = 2_000
MAX_PASSAGE_CHARS = 20_000
_HASH_BLOCK = 4 * 1024 * 1024


@dataclass(frozen=True)
class PinnedFile:
    name: str
    size: int
    sha256: str


# Sizes and SHA-256 digests of the files fastembed loads for this model, at HF_REVISION. The
# large files' digests are the Hugging Face LFS object IDs (which are SHA-256 of the content);
# the small files were hashed after download. `sentencepiece.bpe.model` and `README.md` are
# not loaded and not fetched.
PINNED_FILES: tuple[PinnedFile, ...] = (
    PinnedFile(
        "config.json", 716, "1de8c3be1f344c0eefa4962480a006f8639f416dfafaa95a770e3cf4bceae6a4"
    ),
    PinnedFile(
        "model.onnx", 545_851, "1c09780c907c8a91a77a6ab1fd231f79e090d2907ca431223703dfebeed3d36c"
    ),
    PinnedFile(
        "model.onnx_data",
        2_235_363_328,
        "0cf1883fee81c63819a44e2ba0efa51d4043d9759685a4ebebbde97e0623d15c",
    ),
    PinnedFile(
        "special_tokens_map.json",
        964,
        "8c785abebea9ae3257b61681b4e6fd8365ceafde980c21970d001e834cf10835",
    ),
    PinnedFile(
        "tokenizer.json",
        17_082_756,
        "f59925fcb90c92b894cb93e51bb9b4a6105c5c249fe54ce1c704420ac39b81af",
    ),
    PinnedFile(
        "tokenizer_config.json",
        1_147,
        "f90024142df07163e5e6c5b9a6ad7c8c68b22a9112af11e3db4559a9ff90f737",
    ),
)

# The environment fastembed and huggingface_hub read; set before either is imported.
OFFLINE_ENVIRONMENT = {
    "HF_HUB_OFFLINE": "1",
    "HF_HUB_DISABLE_TELEMETRY": "1",
    "HF_HUB_DISABLE_IMPLICIT_TOKEN": "1",
    "DO_NOT_TRACK": "1",
}


class ModelIntegrityError(RuntimeError):
    """The model directory does not match the pins; carries a fixed code and the file name."""

    def __init__(self, code: str, name: str | None = None):
        super().__init__(f"{code}: {name}" if name else code)
        self.code = code
        self.name = name


class EmbeddingError(ValueError):
    """Bad input to, or bad output from, the embedder; carries a fixed code."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def model_directory(research_home: Path) -> Path:
    """`<research-home>\\models\\multilingual-e5-large\\<revision>`."""
    return Path(research_home) / "models" / MODEL_SLUG / HF_REVISION


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while block := handle.read(_HASH_BLOCK):
            digest.update(block)
    return digest.hexdigest()


def verify_file(directory: Path, pinned: PinnedFile) -> None:
    """Refuse a missing, linked, wrong-sized or wrong-hashed file."""
    path = Path(directory) / pinned.name
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        raise ModelIntegrityError("missing-file", pinned.name) from None
    if not stat.S_ISREG(info.st_mode) or path.is_symlink() or path.is_junction():
        raise ModelIntegrityError("not-a-regular-file", pinned.name)
    if info.st_size != pinned.size:
        raise ModelIntegrityError("size-mismatch", pinned.name)
    if sha256_file(path) != pinned.sha256:
        raise ModelIntegrityError("hash-mismatch", pinned.name)


def verify_model_files(
    directory: Path,
    files: Sequence[PinnedFile] = PINNED_FILES,
    *,
    only: Iterable[str] | None = None,
) -> None:
    """Check every pinned file (or the named subset) before anything loads it."""
    directory = Path(directory)
    if directory.is_symlink() or directory.is_junction() or not directory.is_dir():
        raise ModelIntegrityError("missing-directory")
    wanted = set(only) if only is not None else None
    for pinned in files:
        if wanted is None or pinned.name in wanted:
            verify_file(directory, pinned)


def model_files_present(directory: Path, files: Sequence[PinnedFile] = PINNED_FILES) -> bool:
    """Whether every pinned file is a regular file of the pinned size (RESEARCH-LIVE status).

    No hashing: the status is polled, and the job and the search verify the hashes before they
    load anything (`verify_model_files`). Never raises.
    """
    try:
        directory = Path(directory)
        if directory.is_symlink() or directory.is_junction() or not directory.is_dir():
            return False
        for pinned in files:
            path = directory / pinned.name
            info = os.lstat(path)
            if not stat.S_ISREG(info.st_mode) or info.st_size != pinned.size:
                return False
    except (OSError, ValueError):
        return False
    return True


def apply_offline_environment() -> None:
    """Force offline, no-telemetry Hugging Face settings for this process."""
    os.environ.update(OFFLINE_ENVIRONMENT)


# ---------------------------------------------------------------------- vectors


def l2_normalise(vectors: np.ndarray) -> np.ndarray:
    """Validate a (n, DIMENSION) array and return it L2-normalised as float32."""
    array = np.asarray(vectors)
    if array.ndim != 2 or array.shape[1] != DIMENSION:
        raise EmbeddingError("output-shape-invalid")
    if not np.issubdtype(array.dtype, np.floating):
        raise EmbeddingError("output-dtype-invalid")
    array = array.astype(np.float64, copy=False)
    if not np.all(np.isfinite(array)):
        raise EmbeddingError("output-not-finite")
    norms = np.linalg.norm(array, axis=1, keepdims=True)
    if np.any(norms < 1e-12):
        raise EmbeddingError("output-zero-vector")
    return (array / norms).astype(np.float32)


Encoder = Callable[[list[str]], np.ndarray]


class Embedder(Protocol):
    def embed_queries(self, texts: Sequence[str]) -> np.ndarray: ...

    def embed_passages(self, texts: Sequence[str]) -> np.ndarray: ...


class E5Embedder:
    """Adds the e5 prefixes, caps the input, validates and normalises the output.

    `encode` takes already-prefixed strings and returns a (n, DIMENSION) array. In production
    it wraps fastembed (`load_local_embedder`); tests inject a fake.
    """

    model_name = MODEL_NAME
    revision = HF_REVISION
    dimension = DIMENSION

    def __init__(self, encode: Encoder):
        self._encode = encode

    def _run(self, prefix: str, texts: Sequence[str], limit: int) -> np.ndarray:
        if isinstance(texts, str):
            raise EmbeddingError("input-not-a-list")
        batch = list(texts)
        if not batch:
            return np.zeros((0, DIMENSION), dtype=np.float32)
        if len(batch) > MAX_BATCH:
            raise EmbeddingError("batch-too-large")
        for text in batch:
            if not isinstance(text, str) or not text.strip():
                raise EmbeddingError("input-empty")
            if len(text) > limit:
                raise EmbeddingError("input-too-long")
        vectors = l2_normalise(self._encode([prefix + text for text in batch]))
        if vectors.shape[0] != len(batch):
            raise EmbeddingError("output-count-mismatch")
        return vectors

    def embed_queries(self, texts: Sequence[str]) -> np.ndarray:
        """Search questions, with the "query: " prefix."""
        return self._run(QUERY_PREFIX, texts, MAX_QUERY_CHARS)

    def embed_passages(self, texts: Sequence[str]) -> np.ndarray:
        """Indexed chunk bodies, with the "passage: " prefix."""
        return self._run(PASSAGE_PREFIX, texts, MAX_PASSAGE_CHARS)


def load_local_embedder(
    directory: Path,
    *,
    threads: int | None = None,
    batch_size: int = 16,
    files: Sequence[PinnedFile] = PINNED_FILES,
) -> E5Embedder:
    """Verify the pinned files, then load the ONNX model offline on the CPU.

    Hashing the 2.2 GB weights takes a few seconds; it runs on every load, so a file replaced
    after `fetch` is refused.
    """
    directory = Path(directory)
    verify_model_files(directory, files)
    apply_offline_environment()
    from fastembed import TextEmbedding  # imported after the offline environment is set

    model = TextEmbedding(
        model_name=MODEL_NAME,
        cache_dir=str(directory),
        threads=threads,
        providers=["CPUExecutionProvider"],
        local_files_only=True,
        specific_model_path=str(directory),
    )

    def encode(prefixed: list[str]) -> np.ndarray:
        return np.stack(list(model.embed(prefixed, batch_size=batch_size)))

    return E5Embedder(encode)


# ---------------------------------------------------------------------- tokens


def load_token_counter(
    directory: Path, files: Sequence[PinnedFile] = PINNED_FILES
) -> Callable[[str], int]:
    """The model's own tokenizer as a counter for `chunking.chunk_item`.

    Counts exclude the special tokens and the prefix; `chunking.MAX_CHUNK_TOKENS` (480) leaves
    room for both under the model's 512-token limit. Truncation is switched off so long text
    is counted in full.
    """
    directory = Path(directory)
    verify_model_files(directory, files, only={"tokenizer.json"})
    from tokenizers import Tokenizer

    tokenizer = Tokenizer.from_file(str(directory / "tokenizer.json"))
    tokenizer.no_truncation()
    tokenizer.no_padding()

    def count(text: str) -> int:
        return len(tokenizer.encode(text, add_special_tokens=False).ids)

    return count
