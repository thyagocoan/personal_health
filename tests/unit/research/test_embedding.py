"""RESEARCH-07 local e5-large embedding adapter and `research_model.py fetch`.

Nothing here downloads or loads the real model. The real-model smoke test at the end runs only
when PHI_RESEARCH_MODEL_DIR names a directory that `research_model.py fetch` filled.
"""

import hashlib
import importlib.metadata
import importlib.util
import io
import json
import os
import socket
import sys
import types
from pathlib import Path

import numpy as np
import pytest

from api.research import embedding
from api.research.embedding import (
    DIMENSION,
    PASSAGE_PREFIX,
    PINNED_FILES,
    QUERY_PREFIX,
    E5Embedder,
    EmbeddingError,
    ModelIntegrityError,
    PinnedFile,
    l2_normalise,
    load_local_embedder,
    load_token_counter,
    verify_model_files,
)

REPO_ROOT = Path(__file__).resolve().parents[3]


def load_script():
    spec = importlib.util.spec_from_file_location(
        "research_model_script", REPO_ROOT / "scripts" / "research_model.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def fake_encode(calls: list):
    def encode(texts: list[str]) -> np.ndarray:
        calls.append(list(texts))
        rows = []
        for text in texts:
            seed = int.from_bytes(hashlib.sha256(text.encode()).digest()[:4], "big")
            rows.append(np.random.default_rng(seed).normal(size=DIMENSION) * 7.0)
        return np.asarray(rows, dtype=np.float32)

    return encode


def synthetic_pins(directory: Path, contents: dict[str, bytes]) -> tuple[PinnedFile, ...]:
    directory.mkdir(parents=True, exist_ok=True)
    pins = []
    for name, data in contents.items():
        (directory / name).write_bytes(data)
        pins.append(PinnedFile(name, len(data), hashlib.sha256(data).hexdigest()))
    return tuple(pins)


# ---------------------------------------------------------------------- prefixes and vectors


def test_queries_and_passages_get_the_e5_prefixes():
    assert (QUERY_PREFIX, PASSAGE_PREFIX) == ("query: ", "passage: ")
    calls: list = []
    embedder = E5Embedder(fake_encode(calls))
    queries = embedder.embed_queries(["ferritina baixa", "low ferritin"])
    passages = embedder.embed_passages(["Synthetic passage."])
    assert calls == [
        ["query: ferritina baixa", "query: low ferritin"],
        ["passage: Synthetic passage."],
    ]
    for vectors, rows in ((queries, 2), (passages, 1)):
        assert vectors.shape == (rows, DIMENSION)
        assert vectors.dtype == np.float32
        assert np.allclose(np.linalg.norm(vectors, axis=1), 1.0, atol=1e-5)


def test_the_same_text_differs_as_query_and_passage():
    embedder = E5Embedder(fake_encode([]))
    query = embedder.embed_queries(["synthetic text"])[0]
    passage = embedder.embed_passages(["synthetic text"])[0]
    assert not np.allclose(query, passage)


def test_empty_batch_does_not_call_the_model():
    calls: list = []
    vectors = E5Embedder(fake_encode(calls)).embed_passages([])
    assert vectors.shape == (0, DIMENSION) and calls == []


@pytest.mark.parametrize(
    ("texts", "code"),
    [
        ("a bare string", "input-not-a-list"),
        ([""], "input-empty"),
        (["   "], "input-empty"),
        ([None], "input-empty"),
        (["x" * (embedding.MAX_QUERY_CHARS + 1)], "input-too-long"),
        (["q"] * (embedding.MAX_BATCH + 1), "batch-too-large"),
    ],
)
def test_query_input_caps(texts, code):
    calls: list = []
    with pytest.raises(EmbeddingError) as error:
        E5Embedder(fake_encode(calls)).embed_queries(texts)
    assert error.value.code == code
    assert calls == []


def test_passage_cap_is_the_stored_body_cap():
    embedder = E5Embedder(fake_encode([]))
    embedder.embed_passages(["x" * embedding.MAX_PASSAGE_CHARS])
    with pytest.raises(EmbeddingError):
        embedder.embed_passages(["x" * (embedding.MAX_PASSAGE_CHARS + 1)])


@pytest.mark.parametrize(
    ("output", "code"),
    [
        (np.ones((1, DIMENSION - 1), dtype=np.float32), "output-shape-invalid"),
        (np.ones((1, 2, DIMENSION), dtype=np.float32), "output-shape-invalid"),
        (np.ones((1, DIMENSION), dtype=np.int64), "output-dtype-invalid"),
        (np.full((1, DIMENSION), np.nan, dtype=np.float32), "output-not-finite"),
        (np.zeros((1, DIMENSION), dtype=np.float32), "output-zero-vector"),
        (np.ones((2, DIMENSION), dtype=np.float32), "output-count-mismatch"),
    ],
)
def test_untrusted_model_output_is_checked(output, code):
    with pytest.raises(EmbeddingError) as error:
        E5Embedder(lambda texts: output).embed_passages(["one"])
    assert error.value.code == code


def test_l2_normalise_returns_unit_float32_rows():
    vectors = l2_normalise(np.arange(2 * DIMENSION, dtype=np.float64).reshape(2, DIMENSION) + 1)
    assert vectors.dtype == np.float32
    assert np.allclose(np.linalg.norm(vectors, axis=1), 1.0, atol=1e-6)


# ---------------------------------------------------------------------- pins and integrity


def test_pins_cover_the_files_fastembed_loads_for_this_model(monkeypatch):
    for name, value in embedding.OFFLINE_ENVIRONMENT.items():
        monkeypatch.setenv(name, value)
    from fastembed.text.pooled_embedding import PooledEmbedding

    assert importlib.metadata.version("fastembed") == embedding.FASTEMBED_VERSION
    [description] = [
        model
        for model in PooledEmbedding._list_supported_models()
        if model.model == embedding.MODEL_NAME
    ]
    assert description.dim == DIMENSION
    assert description.sources.hf == embedding.HF_REPOSITORY
    assert description.license == "mit"
    names = {pinned.name for pinned in PINNED_FILES}
    assert {description.model_file, *description.additional_files} <= names
    assert {"tokenizer.json", "tokenizer_config.json", "special_tokens_map.json"} <= names
    assert len(names) == len(PINNED_FILES)
    for pinned in PINNED_FILES:
        assert len(pinned.sha256) == 64 and int(pinned.sha256, 16) >= 0
        assert pinned.size > 0
    assert len(embedding.HF_REVISION) == 40
    assert sum(pinned.size for pinned in PINNED_FILES) > 2_200_000_000


def test_verify_accepts_matching_files_and_refuses_each_kind_of_mismatch(tmp_path):
    directory = tmp_path / "model"
    pins = synthetic_pins(directory, {"a.bin": b"synthetic-a", "b.json": b"{}"})
    verify_model_files(directory, pins)

    (directory / "b.json").write_bytes(b"[]")  # same size, different content
    with pytest.raises(ModelIntegrityError) as error:
        verify_model_files(directory, pins)
    assert (error.value.code, error.value.name) == ("hash-mismatch", "b.json")

    (directory / "b.json").write_bytes(b"{} ")
    with pytest.raises(ModelIntegrityError) as error:
        verify_model_files(directory, pins)
    assert error.value.code == "size-mismatch"

    (directory / "b.json").unlink()
    with pytest.raises(ModelIntegrityError) as error:
        verify_model_files(directory, pins)
    assert error.value.code == "missing-file"
    verify_model_files(directory, pins, only={"a.bin"})

    (directory / "b.json").mkdir()
    with pytest.raises(ModelIntegrityError) as error:
        verify_model_files(directory, pins)
    assert error.value.code == "not-a-regular-file"

    with pytest.raises(ModelIntegrityError) as error:
        verify_model_files(tmp_path / "absent", pins)
    assert error.value.code == "missing-directory"


def test_verify_refuses_a_linked_file(tmp_path):
    directory = tmp_path / "model"
    pins = synthetic_pins(directory, {"a.bin": b"synthetic-a"})
    real = tmp_path / "elsewhere.bin"
    real.write_bytes(b"synthetic-a")
    (directory / "a.bin").unlink()
    try:
        (directory / "a.bin").symlink_to(real)
    except OSError:
        pytest.skip("symlinks need extra rights on this Windows account")
    with pytest.raises(ModelIntegrityError) as error:
        verify_model_files(directory, pins)
    assert error.value.code == "not-a-regular-file"


def test_model_directory_is_under_the_research_home_by_revision(tmp_path):
    assert embedding.model_directory(tmp_path) == (
        tmp_path / "models" / "multilingual-e5-large" / embedding.HF_REVISION
    )


def test_load_refuses_a_tampered_model_before_fastembed_or_the_environment(tmp_path, monkeypatch):
    directory = tmp_path / "model"
    pins = synthetic_pins(directory, {"model.onnx": b"synthetic-onnx"})
    (directory / "model.onnx").write_bytes(b"synthetic-onnX")
    monkeypatch.setitem(sys.modules, "fastembed", None)  # any import would fail loudly
    for name in embedding.OFFLINE_ENVIRONMENT:
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(ModelIntegrityError) as error:
        load_local_embedder(directory, files=pins)
    assert error.value.code == "hash-mismatch"
    assert all(name not in os.environ for name in embedding.OFFLINE_ENVIRONMENT)


def test_load_is_offline_and_uses_only_the_pinned_directory(tmp_path, monkeypatch):
    directory = tmp_path / "model"
    pins = synthetic_pins(directory, {"model.onnx": b"synthetic-onnx"})
    seen: dict = {}

    class FakeTextEmbedding:
        def __init__(self, **kwargs):
            seen["kwargs"] = kwargs
            seen["env"] = {name: os.environ.get(name) for name in embedding.OFFLINE_ENVIRONMENT}

        def embed(self, texts, batch_size):
            seen.setdefault("texts", []).extend(texts)
            for _ in texts:
                yield np.full(DIMENSION, 3.0, dtype=np.float32)

    module = types.ModuleType("fastembed")
    module.TextEmbedding = FakeTextEmbedding
    monkeypatch.setitem(sys.modules, "fastembed", module)
    for name in embedding.OFFLINE_ENVIRONMENT:
        monkeypatch.delenv(name, raising=False)

    embedder = load_local_embedder(directory, files=pins, threads=2)
    vectors = embedder.embed_queries(["synthetic question"])

    assert seen["env"] == embedding.OFFLINE_ENVIRONMENT
    kwargs = seen["kwargs"]
    assert kwargs["model_name"] == "intfloat/multilingual-e5-large"
    assert kwargs["local_files_only"] is True
    assert kwargs["specific_model_path"] == str(directory)
    assert kwargs["cache_dir"] == str(directory)
    assert kwargs["providers"] == ["CPUExecutionProvider"]
    assert kwargs["threads"] == 2
    assert seen["texts"] == ["query: synthetic question"]
    assert np.allclose(np.linalg.norm(vectors, axis=1), 1.0)


def test_token_counter_refuses_a_tampered_tokenizer(tmp_path):
    directory = tmp_path / "model"
    pins = synthetic_pins(directory, {"tokenizer.json": b"{}"})
    (directory / "tokenizer.json").write_bytes(b"[]")
    with pytest.raises(ModelIntegrityError):
        load_token_counter(directory, files=pins)


# ---------------------------------------------------------------------- fetch


class FakeResponse(io.BytesIO):
    pass


def fake_opener(payloads: dict[str, bytes], requested: list[str]):
    def open_url(url: str):
        requested.append(url)
        return FakeResponse(payloads[url.rsplit("/", 1)[1]])

    return open_url


def test_fetch_downloads_verifies_and_skips_present_files(tmp_path):
    script = load_script()
    contents = {"config.json": b'{"synthetic": true}', "model.onnx": b"synthetic-weights"}
    pins = tuple(
        PinnedFile(name, len(data), hashlib.sha256(data).hexdigest())
        for name, data in contents.items()
    )
    requested: list[str] = []
    report = script.fetch(tmp_path, open_url=fake_opener(contents, requested), files=pins)
    directory = embedding.model_directory(tmp_path)
    assert report["verified"] is True and report["directory"] == str(directory)
    assert [entry["status"] for entry in report["files"]] == ["downloaded", "downloaded"]
    assert requested == [
        "https://huggingface.co/Qdrant/multilingual-e5-large-onnx/resolve/"
        f"{embedding.HF_REVISION}/{name}"
        for name in contents
    ]
    assert {path.name for path in directory.iterdir()} == set(contents)

    requested.clear()
    (directory / "model.onnx").write_bytes(b"synthetic-weightZ")  # tampered after fetch
    report = script.fetch(tmp_path, open_url=fake_opener(contents, requested), files=pins)
    assert [entry["status"] for entry in report["files"]] == ["present", "downloaded"]
    assert len(requested) == 1
    assert (directory / "model.onnx").read_bytes() == b"synthetic-weights"


@pytest.mark.parametrize(
    ("served", "code"),
    [
        (b"synthetic-weightZ", "hash-mismatch"),
        (b"synthetic-weights-and-more", "size-mismatch"),
        (b"short", "size-mismatch"),
    ],
)
def test_fetch_refuses_a_wrong_download_and_leaves_nothing(tmp_path, served, code):
    script = load_script()
    good = b"synthetic-weights"
    pins = (PinnedFile("model.onnx", len(good), hashlib.sha256(good).hexdigest()),)
    with pytest.raises(script.FetchError) as error:
        script.fetch(tmp_path, open_url=fake_opener({"model.onnx": served}, []), files=pins)
    assert (error.value.code, error.value.name) == (code, "model.onnx")
    directory = embedding.model_directory(tmp_path)
    assert list(directory.iterdir()) == []


def test_fetch_refuses_a_home_inside_the_checkout():
    script = load_script()
    with pytest.raises(script.FetchError) as error:
        script.fetch(REPO_ROOT / "tmp-research-home", open_url=fake_opener({}, []), files=())
    assert error.value.code == "home-inside-checkout"
    assert not (REPO_ROOT / "tmp-research-home").exists()


@pytest.mark.parametrize(
    ("url", "allowed"),
    [
        ("https://huggingface.co/Qdrant/x/resolve/abc/model.onnx", True),
        ("https://us.aws.cdn.hf.co/xet-bridge-us/abc", True),
        ("https://cas-bridge.xethub.hf.co/abc", True),
        ("http://huggingface.co/x", False),
        ("https://huggingface.co.example.org/x", False),
        ("https://evilhf.co/x", False),
        ("https://.hf.co/x", False),
        ("https://user:pw@huggingface.co/x", False),
        ("https://huggingface.co:8443/x", False),
        ("file:///C:/x", False),
    ],
)
def test_only_hugging_face_https_urls_are_allowed(url, allowed):
    assert load_script().allowed_url(url) is allowed


def test_redirects_off_the_allowlist_are_refused():
    script = load_script()
    handler = script._CheckedRedirects()
    with pytest.raises(script.FetchError) as error:
        handler.redirect_request(None, None, 302, "Found", {}, "http://example.org/x")
    assert error.value.code == "redirect-refused"


def test_default_open_refuses_a_url_off_the_allowlist():
    script = load_script()
    with pytest.raises(script.FetchError):
        script.default_open("https://example.org/model.onnx")


def test_main_reports_codes_only(tmp_path, monkeypatch, capsys):
    script = load_script()

    def failing(home):
        raise script.FetchError("hash-mismatch", "model.onnx_data")

    monkeypatch.setattr(script, "fetch", failing)
    assert script.main(["fetch", "--home", str(tmp_path)]) == 1
    assert json.loads(capsys.readouterr().out) == {
        "verified": False,
        "error": "hash-mismatch",
        "file": "model.onnx_data",
    }

    monkeypatch.setattr(script, "fetch", lambda home: {"verified": True, "home": str(home)})
    assert script.main(["fetch", "--home", str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out)["home"] == str(tmp_path)

    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    assert script.main(["fetch"]) == 1
    assert json.loads(capsys.readouterr().out)["error"] == "home-unknown"

    with pytest.raises(SystemExit) as exit_info:
        script.main(["bogus"])
    assert exit_info.value.code == 2


# ---------------------------------------------------------------------- opt-in real model


REAL_MODEL = os.environ.get("PHI_RESEARCH_MODEL_DIR")


@pytest.mark.skipif(not REAL_MODEL, reason="set PHI_RESEARCH_MODEL_DIR to a fetched model")
def test_real_model_smoke_offline(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("network access during an offline load")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    directory = Path(REAL_MODEL)
    count = load_token_counter(directory)
    assert 0 < count("Synthetic sentence about iron stores in adults.") < 40

    embedder = load_local_embedder(directory)
    queries = embedder.embed_queries(["ferritina baixa em adultos"])
    passages = embedder.embed_passages(
        [
            "Low serum ferritin indicates depleted iron stores in adults.",
            "Synthetic note about the weather and train timetables.",
        ]
    )
    assert queries.shape == (1, DIMENSION) and passages.shape == (2, DIMENSION)
    assert np.allclose(np.linalg.norm(passages, axis=1), 1.0, atol=1e-5)
    scores = passages @ queries[0]
    assert scores[0] > scores[1]
