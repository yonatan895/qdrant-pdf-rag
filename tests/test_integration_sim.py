"""End-to-end simulation tier (marker: ``integration``, run via ``sh scripts/tools/run-task.sh qa:sim``).

Real PDFs -> real ingest -> the pinned Qdrant (docker) -> the real agent app; only the model
is a stand-in (scripts/mock_vllm.py over loopback HTTP). Skips without docker; plain `pytest`
deselects it (pyproject addopts). The corpus is generated at runtime; no PDFs reach git."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import uuid
from contextlib import contextmanager, suppress
from pathlib import Path

import httpx2
import pytest
from fastapi.testclient import TestClient

from tests import live_agent_probes as native_probes
from tests.test_load_tier import _free_port, _spawn_agent, _stop_agent

pytestmark = pytest.mark.integration
model_server = native_probes.model_server

REPO_ROOT = Path(__file__).resolve().parents[1]


def _checkout_env() -> dict[str, str]:
    """Env for a spawned `python -m` running this checkout: conftest's sys.path fix does not
    reach the child, which would otherwise import a shared venv's editable install."""
    return {**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")}


MOCK_DIM = 32  # must equal the DENSE_DIM the vLLM-shaped variant declares

MOCK_SPEC = importlib.util.spec_from_file_location(
    "mock_vllm_sim", REPO_ROOT / "scripts" / "mock_vllm.py"
)


@pytest.fixture(scope="session")
def qdrant_url():
    """QDRANT_SIM_URL (a running server) wins; otherwise the pinned image on an ephemeral
    loopback port (lifecycle in scripts/qdrant_sim.py)."""
    from scripts.qdrant_sim import QdrantSimError, start_simulator

    try:
        sim = start_simulator(REPO_ROOT, os.environ.get("QDRANT_SIM_URL"))
    except QdrantSimError as exc:
        pytest.skip(str(exc))
    yield sim.url
    sim.stop()


@pytest.fixture(scope="session", autouse=True)
def _clean_sim_collections(qdrant_url):
    """Stale points from an earlier run would be re-upserted mid-tier on a warm server,
    perturbing score ordering."""
    httpx2.delete(f"{qdrant_url}/collections/sim-hash", timeout=10.0)
    for alias in (PUBLISH_ALIAS, SERVED_ALIAS, VLLM_ALIAS, CAPPED_ALIAS, CAPPED_REF_ALIAS):
        _drop_publish_fixture(qdrant_url, alias)
    yield


PUBLISH_ALIAS = "sim-publish"
# The agent refuses an unbound generation, so served corpora go through real alias
# publication, never the builder seam (tests/helpers_builder.py).
SERVED_ALIAS = "sim-served"
VLLM_ALIAS = "sim-vllm"
CAPPED_ALIAS = "sim-capped"
CAPPED_REF_ALIAS = "sim-uncut-ref"  # not a "sim-capped" prefix: the fixture drop is by prefix


def _drop_publish_fixture(qdrant_url: str, alias: str = PUBLISH_ALIAS) -> None:
    """Remove the alias and every generation with its completions, so a warm server cannot
    certify a stale live generation."""
    from qdrant_client import QdrantClient, models

    client = QdrantClient(url=qdrant_url, timeout=10)
    try:
        aliases = [a for a in client.get_aliases().aliases if a.alias_name == alias]
        if aliases:
            client.update_collection_aliases(
                [
                    models.DeleteAliasOperation(
                        delete_alias=models.DeleteAlias(alias_name=alias)
                    )
                ]
            )
        for desc in client.get_collections().collections:
            if desc.name.startswith(alias):
                client.delete_collection(desc.name)
    finally:
        client.close()


@contextmanager
def _serve_mock(**knobs: str):
    """MOCK_* knobs are read at import, so each fresh module instance keeps its own."""
    selected = {"MOCK_DIM": str(MOCK_DIM), **knobs}
    old = {name: os.environ.get(name) for name in selected}
    os.environ.update(selected)
    try:
        mod = importlib.util.module_from_spec(MOCK_SPEC)
        MOCK_SPEC.loader.exec_module(mod)
    finally:
        for name, value in old.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
    server = mod.ThreadingHTTPServer(("127.0.0.1", 0), mod.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture(scope="session")
def mock_url():
    with _serve_mock() as url:
        yield url


@pytest.fixture(scope="session")
def capped_mock_url():
    """The model stand-in with the site gateway's cut: an embed request over 2 inputs answers 504."""
    with _serve_mock(MOCK_EMBED_MAX_INPUTS="2") as url:
        yield url


@pytest.fixture(scope="session")
def corpus(tmp_path_factory) -> Path:
    from scripts.make_synthetic_pdf import build, build_plain

    root = tmp_path_factory.mktemp("sim-corpus")
    build(root / "SA22-0000-00.pdf")
    # Distinct message_id + title: identical bodies would tie in RRF and flip
    # top-1 between runs.
    build(
        root / "SA22-7777-01.pdf",
        doc_id="SA22-7777-01",
        title="Synthetic Initialization and Tuning Reference",
        message_id="IEB700I",
    )
    build_plain(root / "widget-guide.pdf")
    return root


def _bm25_cache_dir() -> str:
    """Verify the exact selected cache; never fall back from a bad explicit path."""
    from scripts.fetch_bm25_weights import prepared_bm25_cache

    return str(prepared_bm25_cache(REPO_ROOT))


def _ingest(
    monkeypatch,
    qdrant_url: str,
    collection: str,
    corpus: Path,
    progress: Path,
    embed: str = "hash",
    mock_url: str | None = None,
    bm25_cache: str | None = None,
    extra: tuple[str, ...] = (),
    *,
    publish: bool = False,
    expect_ok: bool = True,
) -> list[dict]:
    from mainframe_rag.ingest import run_ingest

    if publish:
        # Publication certifies a warm alias only against its own inventory, and inventories
        # are per-test, so each call gets a fresh published corpus.
        _drop_publish_fixture(qdrant_url, collection)
        monkeypatch.setenv("INGEST_ALIAS_PUBLISH", "true")
    monkeypatch.setenv("QDRANT_URL", qdrant_url)
    monkeypatch.setenv("QDRANT_COLLECTION", collection)
    monkeypatch.setenv("EMBED_MODE", embed)
    # Tests that do not select publication build their named collection through the
    # production builder on the real server (tests/helpers_builder.py).
    if os.environ.get("INGEST_ALIAS_PUBLISH") != "true":
        from tests.helpers_builder import use_staging_builder

        use_staging_builder(monkeypatch)
    if embed == "vllm":
        assert mock_url, "the vLLM-shaped variant needs the mock endpoint URL"
        monkeypatch.setenv("EMBED_BASE_URL", f"{mock_url}/v1")
        monkeypatch.setenv("EMBED_MODEL", "mock-embed")
        monkeypatch.setenv("EMBED_MODEL_REVISION", "mock-rev")
        monkeypatch.setenv("DENSE_DIM", str(MOCK_DIM))
        if bm25_cache:
            monkeypatch.setenv("BM25_CACHE_DIR", bm25_cache)
    # Close the previous variant's cached client: resetting the global alone leaks its httpx pool.
    previous_qdrant = run_ingest._worker_qdrant
    if previous_qdrant is not None:
        previous_qdrant.close()
    monkeypatch.setattr(run_ingest, "_worker_qdrant", None)
    monkeypatch.setattr(run_ingest, "_worker_embedder", None)
    rc = run_ingest.main(
        ["--src", str(corpus), "--progress", str(progress), "--workers", "1", *extra]
    )
    if expect_ok:
        assert rc == 0, f"ingest into {collection} failed"
    else:
        assert rc != 0, f"ingest into {collection} was expected to fail"
    if not progress.exists():
        return []
    return [json.loads(line) for line in progress.read_text().splitlines() if line.strip()]


@contextmanager
def _agent(
    monkeypatch,
    qdrant_url: str,
    mock_url: str,
    collection: str,
    *,
    embed: str = "hash",
    bm25_cache: str | None = None,
):
    from mainframe_rag.agent import app as app_mod

    monkeypatch.setenv("QDRANT_URL", qdrant_url)
    monkeypatch.setenv("QDRANT_COLLECTION", collection)
    monkeypatch.setenv("LLM_BASE_URL", f"{mock_url}/v1")
    monkeypatch.setenv("LLM_MODEL_REASONING", "mock-reasoning")
    monkeypatch.setenv("LLM_MAX_MODEL_LEN", "32768")  # this lane runs below the current default
    if embed == "hash":
        monkeypatch.setenv("EMBED_MODE", "hash")
        monkeypatch.setenv("ALLOW_HASH_MODE", "true")
    else:
        monkeypatch.setenv("EMBED_MODE", "vllm")
        monkeypatch.setenv("EMBED_BASE_URL", f"{mock_url}/v1")
        monkeypatch.setenv("EMBED_MODEL", "mock-embed")
        monkeypatch.setenv("EMBED_MODEL_REVISION", "mock-rev")
        monkeypatch.setenv("DENSE_DIM", str(MOCK_DIM))
        if bm25_cache:
            monkeypatch.setenv("BM25_CACHE_DIR", bm25_cache)
    # Lifespan preserves an injected gate: scope a fresh one to this client so a prior
    # TestClient's TTL does not leak, and restore any caller-owned gate.
    with monkeypatch.context() as agent_context:
        agent_context.setattr(app_mod, "serving_gate", None)
        with TestClient(app_mod.app) as client:
            yield client


_MESSAGE_CITE = (
    "SA22-0000-00 Synthetic Operating System Reference, "
    "Chapter 2 Operator messages > IEA500I, p. 1-6"
)


def test_pinned_qdrant_outlives_the_agent_pool_keepalive(qdrant_url):
    """The agent pool's keep-alive expiry must stay clear below the idle close measured on the
    wire, and the documented server timeout must still match the pin."""
    import re
    import socket
    import time
    from urllib.parse import urlsplit

    from mainframe_rag.config import QDRANT_CLIENT_KEEPALIVE_EXPIRY_S, QDRANT_SERVER_KEEPALIVE_S

    parts = urlsplit(qdrant_url)
    with socket.create_connection((parts.hostname, parts.port), timeout=15) as sock:
        sock.sendall(b"GET /readyz HTTP/1.1\r\nHost: qdrant\r\n\r\n")
        buf = b""
        while b"\r\n\r\n" not in buf:
            buf += sock.recv(4096)
        head, _, body = buf.partition(b"\r\n\r\n")
        assert head.startswith(b"HTTP/1.1 200")
        length = re.search(rb"(?im)^content-length:\s*(\d+)", head)
        assert length, "readyz must be length-delimited for the idle measurement"
        while len(body) < int(length.group(1)):
            body += sock.recv(4096)
        idle_from = time.monotonic()
        assert sock.recv(1) == b""  # blocks until the server closes the connection
        idle_close = time.monotonic() - idle_from
    assert QDRANT_CLIENT_KEEPALIVE_EXPIRY_S + 1.0 < idle_close <= QDRANT_SERVER_KEEPALIVE_S + 1.0


def _original_corpus(root: Path) -> Path:
    """Two one-line original PDFs under a path with a space, a pipe and a non-ASCII letter."""
    import pymupdf

    corpus = root / "original corpus | α"
    books = corpus / "original books"
    books.mkdir(parents=True)
    for name, text in (("a", "Original alpha fixture."), ("b", "Original beta fixture.")):
        with pymupdf.open() as document:
            document.new_page().insert_text((72, 72), text)
            document.save(books / f"manual {name}.pdf")
    return corpus


def test_fresh_alias_publication_at_4096_then_next_ingest_on_real_server(
        qdrant_url, tmp_path, monkeypatch):
    """A fresh logical name's first alias publication at the production dimension, then the
    next ordinary ingest on the same progress file: points and payloads stay identical, and a
    collection that only shares the logical name's prefix is never touched."""
    from qdrant_client import QdrantClient, models

    from mainframe_rag.config import Settings
    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.completion import acquire_publish_lock, release_run_lock

    corpus = _original_corpus(tmp_path)
    logical = "sim-fresh-" + uuid.uuid4().hex
    legacy = logical + "-legacy1024"
    state = tmp_path / "retained-data"
    state.mkdir(mode=0o700)
    progress = state / "ingest.jsonl"
    # An earlier owner's released publish lock stays in the progress directory; it must not block.
    release_run_lock(acquire_publish_lock(progress, logical))
    defaults = Settings.model_fields
    environment = {
        "QDRANT_URL": qdrant_url, "QDRANT_COLLECTION": logical, "INGEST_ALIAS_PUBLISH": "true",
        "EMBED_MODE": "vllm", "EMBED_MODEL": "mock-embed", "EMBED_MODEL_REVISION": "mock-rev",
        "DENSE_DIM": "4096", "BM25_CACHE_DIR": _bm25_cache_dir(),
        "BM25_MODEL": str(defaults["bm25_model"].default),
        "BM25_WEIGHTS_REVISION": str(defaults["bm25_weights_revision"].default),
        "DENSE_QUERY_PREFIX": "Original: ", "ACRONYM_EXPANSION_ENABLED": "false",
        "COMPARATIVE_SPLIT_ENABLED": "true", "DIAGNOSTIC_DUALPATH_ENABLED": "false",
        "CONTEXTUAL_EMBED_ENABLED": "false",
        "CONTEXT_MAX_CHARS": str(defaults["context_max_chars"].default),
        "EMBED_MAX_INPUT_CHARS": "0", "INGEST_MAX_PDF_BYTES": "0", "INGEST_MAX_DOC_PAGES": "0",
        "INGEST_MAX_DOC_CHUNKS": "0", "QUERY_MAX_CHARS": "2000",
    }
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("CONTEXT_LLM_MODEL", raising=False)
    client = QdrantClient(url=qdrant_url, timeout=10)
    try:
        client.create_collection(legacy, vectors_config={
            "dense": models.VectorParams(size=1024, distance=models.Distance.COSINE)})
        client.upsert(legacy, points=[models.PointStruct(
            id=1, vector={"dense": [1.0] + [0.0] * 1023},
            payload={"text": "Original preserved legacy fixture."})], wait=True)
        with _serve_mock(MOCK_DIM="4096") as url:
            monkeypatch.setenv("EMBED_BASE_URL", f"{url}/v1")
            previous = run_ingest._worker_qdrant
            if previous is not None:
                previous.close()
            monkeypatch.setattr(run_ingest, "_worker_qdrant", None)
            monkeypatch.setattr(run_ingest, "_worker_embedder", None)
            argv = ["--src", str(corpus), "--progress", str(progress), "--workers", "1"]
            assert run_ingest.main(argv) == 0
            points, offset = client.scroll(logical, limit=10, with_payload=True, with_vectors=True)
            assert offset is None and len(points) == 2
            assert {point.payload["text"] for point in points} == {
                "Original alpha fixture.", "Original beta fixture."}
            assert all(len(point.vector["dense"]) == 4096 for point in points)
            hit = client.query_points(logical, query=points[0].vector["dense"], using="dense",
                                      limit=1, with_payload=True)
            assert hit.points[0].payload["text"] == points[0].payload["text"]
            before = {point.id: point.payload for point in points}
            # The next ordinary run reuses the same progress file and publication.
            assert run_ingest.main(argv) == 0
        after, _ = client.scroll(logical, limit=10, with_payload=True)
        assert {point.id: point.payload for point in after} == before
        assert client.retrieve(legacy, ids=[1], with_payload=True)[0].payload == {
            "text": "Original preserved legacy fixture."}
    finally:
        aliases = [models.DeleteAliasOperation(delete_alias=models.DeleteAlias(alias_name=row.alias_name))
                   for row in client.get_aliases().aliases if row.alias_name.startswith(logical)]
        if aliases:
            client.update_collection_aliases(aliases)
        for row in client.get_collections().collections:
            if row.name.startswith(logical):
                client.delete_collection(row.name)
        client.close()


def test_ingest_real_server_and_resume(qdrant_url, corpus, tmp_path, monkeypatch):
    records = _ingest(monkeypatch, qdrant_url, "sim-hash", corpus, tmp_path / "inv.jsonl")
    assert [r["status"] for r in records] == ["upserted"] * 3
    assert all(r["chunks"] > 0 for r in records)
    assert sorted(r["doc_id"] for r in records) == ["SA22-0000-00", "SA22-7777-01", "widget-guide"]

    # Resume: fresh inventory, warm Qdrant -> qdrant-level sha skip, no new work.
    resume = _ingest(monkeypatch, qdrant_url, "sim-hash", corpus, tmp_path / "inv2.jsonl")
    assert [r["status"] for r in resume] == ["skipped"] * 3


def test_alias_publish_rekeys_manifest_across_clone(qdrant_url, corpus, tmp_path, monkeypatch):
    """A second publish clones live's points and markers, then must re-key the manifest with the
    real `retrieve` projection (`with_vectors=False` by default); in-memory fakes cannot show it."""
    from qdrant_client import QdrantClient
    from scripts.make_synthetic_pdf import build

    from mainframe_rag.config import Settings
    from mainframe_rag.ingest.qdrant_io import resolve_live_collection, scroll_all_points
    from mainframe_rag.ingest.representation import read_manifest

    monkeypatch.setenv("INGEST_ALIAS_PUBLISH", "true")
    local = tmp_path / "publish-corpus"
    local.mkdir()
    for pdf in corpus.iterdir():
        shutil.copy(pdf, local / pdf.name)
    progress = tmp_path / "inv.jsonl"
    first = _ingest(monkeypatch, qdrant_url, PUBLISH_ALIAS, local, progress)
    assert [r["status"] for r in first] == ["upserted"] * 3

    # A new document changes the corpus fingerprint, so the second publish must clone and re-key.
    build(
        local / "SA22-8888-02.pdf",
        doc_id="SA22-8888-02",
        title="Synthetic Data Set Utility Reference",
        message_id="IEC900I",
    )
    second = _ingest(monkeypatch, qdrant_url, PUBLISH_ALIAS, local, progress)
    # The progress file is append-only: the second run's records are the tail.
    second_records = second[len(first) :]
    # Unchanged documents are carried from live with no parse or inventory record; only the
    # new document upserts.
    assert [(r["doc_id"], r["status"]) for r in second_records] == [("SA22-8888-02", "upserted")]

    settings = Settings(
        _env_file=None,
        qdrant_url=qdrant_url,
        qdrant_collection=PUBLISH_ALIAS,
        embed_mode="hash",
        allow_hash_mode=True,
    )
    client = QdrantClient(url=qdrant_url, timeout=10)
    try:
        physical, legacy = resolve_live_collection(client, settings)
        assert legacy is False and physical is not None
        assert "__gen" in physical, "publish must serve a physical generation behind the alias"
        manifest = read_manifest(client, f"{physical}__completions")
        assert manifest is not None, "staging manifest must be readable after the clone + re-key"
        assert manifest.schema_version == 1
        points = scroll_all_points(
            client, physical, scroll_filter=None, with_payload=["doc_id"], page_size=100
        )
        assert {p.payload.get("doc_id") for p in points} == {
            "SA22-0000-00",
            "SA22-7777-01",
            "SA22-8888-02",
            "widget-guide",
        }
    finally:
        client.close()


CARRY_ALIAS = "sim-carry"


def test_alias_publish_carries_unchanged_documents_on_real_server(
    qdrant_url, mock_url, corpus, tmp_path, monkeypatch
):
    from qdrant_client import QdrantClient
    from scripts.make_synthetic_pdf import build

    from mainframe_rag.config import Settings
    from mainframe_rag.ingest.catalog import read_source_catalog
    from mainframe_rag.ingest.publish import verify_publication_seal
    from mainframe_rag.ingest.qdrant_io import resolve_live_collection

    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setenv("INGEST_ALIAS_PUBLISH", "true")
    cache = _bm25_cache_dir()
    _drop_publish_fixture(qdrant_url, CARRY_ALIAS)
    local = tmp_path / "carry-corpus"
    local.mkdir()
    for pdf in corpus.iterdir():
        shutil.copy(pdf, local / pdf.name)
    progress = tmp_path / "inv.jsonl"

    # A second endpoint: same API and model name, different (negated) vectors.
    with monkeypatch.context() as patch:
        patch.setenv("MOCK_DIM", str(MOCK_DIM))
        other = importlib.util.module_from_spec(MOCK_SPEC)
        MOCK_SPEC.loader.exec_module(other)
    original_embed = other._embed
    other_calls: list[str] = []

    def other_embed(text):
        other_calls.append(text)
        return [-x for x in original_embed(text)]

    other._embed = other_embed
    server = other.ThreadingHTTPServer(("127.0.0.1", 0), other.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    other_url = f"http://127.0.0.1:{server.server_address[1]}"
    settings = Settings(_env_file=None, qdrant_url=qdrant_url, qdrant_collection=CARRY_ALIAS,
                        embed_mode="hash", allow_hash_mode=True)
    client = QdrantClient(url=qdrant_url, timeout=30)

    def run(url, *extra):
        return _ingest(monkeypatch, qdrant_url, CARRY_ALIAS, local, progress, embed="vllm",
                       mock_url=url, bm25_cache=cache, extra=extra)

    def live():
        physical, _ = resolve_live_collection(client, settings)
        return physical

    def stored(physical):
        out = {}
        offset = None
        while True:
            page, offset = client.scroll(physical, limit=256, offset=offset,
                                         with_payload=True, with_vectors=True)
            for p in page:
                out[p.id] = (p.payload, p.vector)
            if offset is None or not page:
                return out

    def by_doc(points, doc_ids):
        return {pid: v for pid, v in points.items() if v[0]["doc_id"] in doc_ids}

    def carried_from(physical):
        markers = {}
        offset = None
        while True:
            page, offset = client.scroll(physical + "__completions", limit=256, offset=offset,
                                         with_payload=True)
            for p in page:
                if (p.payload or {}).get("doc_id"):
                    markers.setdefault(p.payload["doc_id"], []).append(
                        (p.payload["target_collection"], p.payload.get("carried_from")))
            if offset is None or not page:
                return markers

    try:
        first = run(mock_url)
        assert sorted(r["status"] for r in first) == ["upserted"] * 3
        gen1 = live()
        old_docs = {"SA22-0000-00", "SA22-7777-01", "widget-guide"}
        gen1_points = stored(gen1)
        assert other_calls == []

        build(local / "SA22-8888-02.pdf", doc_id="SA22-8888-02",
              title="Synthetic Data Set Utility Reference", message_id="IEC900I")
        second = run(other_url)[len(first):]
        assert [(r["doc_id"], r["status"]) for r in second] == [("SA22-8888-02", "upserted")]
        gen2 = live()
        assert gen2 != gen1
        gen2_points = stored(gen2)
        assert by_doc(gen2_points, old_docs) == by_doc(gen1_points, old_docs)
        new_points = by_doc(gen2_points, {"SA22-8888-02"})
        assert new_points and len(other_calls) == second[0]["chunks"] == len(new_points)
        assert stored(gen1) == gen1_points  # the retained old physical is untouched
        markers = carried_from(gen2)
        assert {d: markers[d] for d in old_docs} == {d: [(gen2, gen1)] for d in old_docs}
        assert markers["SA22-8888-02"] == [(gen2, None)]
        assert len(read_source_catalog(client, gen2 + "__completions")) == 4
        assert verify_publication_seal(client, gen2 + "__completions")

        before = len(progress.read_text().splitlines())
        run(other_url)
        assert live() == gen2 and len(progress.read_text().splitlines()) == before

        build(local / "SA22-9999-03.pdf", doc_id="SA22-9999-03",
              title="Synthetic Access Method Reference", message_id="IEC901I")
        calls_before = len(other_calls)
        third = run(other_url)[before:]
        assert [(r["doc_id"], r["status"]) for r in third] == [("SA22-9999-03", "upserted")]
        gen3 = live()
        carried = old_docs | {"SA22-8888-02"}
        assert by_doc(stored(gen3), carried) == by_doc(gen2_points, carried)
        markers = carried_from(gen3)
        assert {d: markers[d] for d in carried} == {d: [(gen3, gen2)] for d in carried}
        assert len(other_calls) - calls_before == third[0]["chunks"]
        assert verify_publication_seal(client, gen3 + "__completions")

        lines = len(progress.read_text().splitlines())
        forced = run(other_url, "--reingest")[lines:]
        assert sorted(r["status"] for r in forced) == ["upserted"] * 5
        gen4 = live()
        gen4_points = stored(gen4)
        assert all(v[1]["dense"] != gen1_points[pid][1]["dense"]
                   for pid, v in by_doc(gen4_points, old_docs).items())
        assert all(m[1] is None for ms in carried_from(gen4).values() for m in ms)
    finally:
        server.shutdown()
        server.server_close()
        client.close()
        _drop_publish_fixture(qdrant_url, CARRY_ALIAS)


PHRASE_ALIAS = "sim-phrase"
PHRASE_PROBE = "sim-phrase-probe"


class _WordVectors:
    """Search-side stand-in: one sparse term per word, one fixed dense vector."""

    @staticmethod
    def _sparse(text):
        import re
        import zlib

        ids = sorted({zlib.crc32(w.encode()) for w in re.findall(r"\w+", text.lower())})
        return ids, [1.0] * len(ids)

    def dense_query(self, queries):
        return [[1.0, 0.0] for _ in queries]

    def sparse_query(self, queries):
        return [self._sparse(q) for q in queries]


def _phrase_probe_collection(client, *, indexed: bool) -> None:
    """Generated chunks: one holds PROD.PAY.MASTER, one holds its qualifiers apart, one
    holds nothing of it, a Hebrew line holds it with a prefix letter glued on; one holds a
    name in lower case, four hold names with $, #, @ and a hyphen, and one holds their
    qualifiers apart."""
    from qdrant_client import models

    from mainframe_rag.ingest.qdrant_io import TEXT_PHRASE_FIELD, TEXT_PHRASE_INDEX

    if client.collection_exists(PHRASE_PROBE):
        client.delete_collection(PHRASE_PROBE)
    client.create_collection(
        PHRASE_PROBE,
        vectors_config={"dense": models.VectorParams(size=2, distance=models.Distance.COSINE)},
        sparse_vectors_config={"bm25": models.SparseVectorParams(modifier=models.Modifier.IDF)},
    )
    if indexed:
        client.create_payload_index(PHRASE_PROBE, field_name=TEXT_PHRASE_FIELD,
                                    field_schema=TEXT_PHRASE_INDEX, wait=True)
    texts = {
        1: "//STEP010 EXEC PGM=IEBGENER\n//SYSUT1 DD DSN=PROD.PAY.MASTER,DISP=SHR",
        2: "//STEP020 DD DSN=PROD.GL.MASTER,DISP=SHR\n//STEP030 DD DSN=TEST.PAY.HIST,DISP=OLD",
        3: "//STEP050 EXEC PGM=SORT\n//SORTIN DD DSN=TEST.GL.DAILY,DISP=SHR",
        4: "מעתיקים את בPROD.PAY.MASTER לסרט",  # a Hebrew prefix letter glued to the name
        5: "//SYSUT2 DD DSN=prod.pay.lower,DISP=SHR",  # a name stored in lower case
        6: "//SYSUT3 DD DSN=SYS1.PAY$X.MASTER,DISP=SHR",
        7: "//SYSUT4 DD DSN=SYS1.PAY#Y.MASTER,DISP=SHR",
        8: "//SYSUT5 DD DSN=SYS1.PAY@Z.MASTER,DISP=SHR",
        9: "//SYSUT6 DD DSN=SYS1.PAY-W.MASTER,DISP=SHR",
        # The qualifiers of those names apart.
        10: "//SYSUT7 DD DSN=SYS1.PAY.HIST,DISP=SHR\n//SYSUT8 DD DSN=X.MASTER.LIST,DISP=SHR",
    }
    client.upsert(PHRASE_PROBE, [
        models.PointStruct(
            id=pid, payload={"doc_id": f"SIM-JCL-{pid}", "text": text, "chunk_type": "narrative"},
            vector={"dense": {2: [1.0, 0.0], 4: [0.0, 1.0]}.get(pid, [0.6, 0.8]),
                    "bm25": models.SparseVector(indices=_WordVectors._sparse(text)[0],
                                                values=_WordVectors._sparse(text)[1])})
        for pid, text in texts.items()
    ], wait=True)


def test_the_text_phrase_index_on_the_pinned_server(
    qdrant_url, mock_url, corpus, tmp_path, monkeypatch, record_property
):
    """The full-text phrase index (docs/ingest.md section 8, docs/retrieval.md section 7c)
    on the pinned server: the ingest key's carried generation holds the index as the server
    reports it back (the read-back that keeps the next run steady), a later clone keeps the
    index's parameters, a phrase matches the chunk that holds a dotted name and not the one
    that holds its qualifiers apart (and, with the prefix list glued on, the Hebrew line that
    writes a prefix letter against the name; whether the bare phrase finds that line is
    recorded as `glued_prefix_bare_phrase`), and without the index the search with the agent key on
    still answers (the server's own answer is recorded as the `phrase_without_index`
    property)."""
    from qdrant_client import QdrantClient
    from scripts.make_synthetic_pdf import build

    from mainframe_rag.config import Settings
    from mainframe_rag.ingest.qdrant_io import (
        TEXT_PHRASE_FIELD,
        TEXT_PHRASE_INDEX,
        resolve_live_collection,
        text_phrase_index_state,
    )
    from mainframe_rag.retrieve.hebrew import parse_prefixes
    from mainframe_rag.retrieve.name_phrase import dataset_names, phrase_filter
    from mainframe_rag.retrieve.query import search

    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setenv("INGEST_ALIAS_PUBLISH", "true")
    monkeypatch.delenv("INGEST_TEXT_PHRASE_INDEX_ENABLED", raising=False)
    cache = _bm25_cache_dir()
    _drop_publish_fixture(qdrant_url, PHRASE_ALIAS)
    local = tmp_path / "phrase-corpus"
    local.mkdir()
    for pdf in corpus.iterdir():
        shutil.copy(pdf, local / pdf.name)
    progress = tmp_path / "inv.jsonl"
    settings = Settings(_env_file=None, qdrant_url=qdrant_url, qdrant_collection=PHRASE_ALIAS,
                        embed_mode="hash", allow_hash_mode=True)
    client = QdrantClient(url=qdrant_url, timeout=30)

    def run():
        return _ingest(monkeypatch, qdrant_url, PHRASE_ALIAS, local, progress, embed="vllm",
                       mock_url=mock_url, bm25_cache=cache)

    def live():
        return resolve_live_collection(client, settings)[0]

    def stored(physical):
        out, offset = {}, None
        while True:
            page, offset = client.scroll(physical, limit=256, offset=offset,
                                         with_payload=True, with_vectors=True)
            out.update({p.id: (p.payload, p.vector) for p in page})
            if offset is None or not page:
                return out

    def text_params(physical):
        params = client.get_collection(physical).payload_schema[TEXT_PHRASE_FIELD].params
        return (params.type, params.tokenizer, params.lowercase, params.phrase_matching)

    try:
        run()
        gen1 = live()
        assert text_phrase_index_state(client, gen1) == "absent"
        records = len(progress.read_text().splitlines())

        monkeypatch.setenv("INGEST_TEXT_PHRASE_INDEX_ENABLED", "true")
        run()
        gen2 = live()
        assert gen2 != gen1 and len(progress.read_text().splitlines()) == records
        assert stored(gen2) == stored(gen1)
        assert text_phrase_index_state(client, gen2) == "present"
        assert text_phrase_index_state(client, gen1) == "absent"
        run()
        assert live() == gen2

        build(local / "SA22-8888-02.pdf", doc_id="SA22-8888-02",
              title="Synthetic Data Set Utility Reference", message_id="IEC900I")
        run()
        gen3 = live()
        assert gen3 not in (gen1, gen2) and text_phrase_index_state(client, gen3) == "present"
        wanted = TEXT_PHRASE_INDEX
        assert text_params(gen3) == text_params(gen2) == (
            wanted.type, wanted.tokenizer, wanted.lowercase, wanted.phrase_matching)

        _phrase_probe_collection(client, indexed=True)
        bare, _ = client.scroll(PHRASE_PROBE, scroll_filter=phrase_filter(["PROD.PAY.MASTER"]),
                                limit=10)
        record_property("glued_prefix_bare_phrase", ",".join(sorted(str(p.id) for p in bare)))
        assert 1 in {p.id for p in bare} and 2 not in {p.id for p in bare}
        on = Settings(_env_file=None, retrieve_name_phrase_enabled=True)
        found, _ = client.scroll(PHRASE_PROBE, limit=10, scroll_filter=phrase_filter(
            ["PROD.PAY.MASTER"], parse_prefixes(on.query_hebrew_prefixes)))
        assert sorted(p.id for p in found) == [1, 4]
        for question, holder in (("prod.pay.lower", 5), ("SYS1.PAY$X.MASTER", 6),
                                 ("SYS1.PAY#Y.MASTER", 7), ("SYS1.PAY@Z.MASTER", 8),
                                 ("SYS1.PAY-W.MASTER", 9)):
            names = dataset_names(question)
            held, _ = client.scroll(PHRASE_PROBE, scroll_filter=phrase_filter(names), limit=20)
            assert names and holder in {p.id for p in held} and 10 not in {p.id for p in held}, question
        hits, _, _ = search(client, _WordVectors(), PHRASE_PROBE, "which job reads prod.pay.master",
                            limit=3, settings=on)
        assert hits[0].chunk_id == "1"

        _phrase_probe_collection(client, indexed=False)
        unindexed = []
        try:
            unindexed, _ = client.scroll(
                PHRASE_PROBE, scroll_filter=phrase_filter(["PROD.PAY.MASTER"]), limit=10)
            answer = "matched " + ",".join(str(p.id) for p in sorted(unindexed, key=lambda p: p.id))
        except Exception as exc:  # noqa: BLE001 - the server's answer is what is recorded
            answer = f"refused {type(exc).__name__} {getattr(exc, 'status_code', '')}".strip()
        record_property("phrase_without_index", answer)
        off, _, _ = search(client, _WordVectors(), PHRASE_PROBE, "which job reads PROD.PAY.MASTER",
                           limit=3, settings=Settings(_env_file=None))
        hits, _, _ = search(client, _WordVectors(), PHRASE_PROBE, "which job reads PROD.PAY.MASTER",
                            limit=3, settings=on)
        assert hits, answer
        if answer.startswith("refused") or 1 not in {p.id for p in unindexed}:
            assert [h.chunk_id for h in hits] == [h.chunk_id for h in off], answer
        else:
            assert hits[0].chunk_id == "1", answer
    finally:
        with suppress(Exception):
            client.delete_collection(PHRASE_PROBE)
        client.close()
        _drop_publish_fixture(qdrant_url, PHRASE_ALIAS)


@pytest.mark.parametrize("dim", [32, 1024, 4096])
def test_points_api_clone_reads_vectors_back_bit_identical(qdrant_url, dim):
    """Premise of the carry seal guard: Qdrant normalises COSINE vectors on insert, yet a
    points-API clone, chained twice, must read back bit-identical on the pinned image."""
    import random

    from qdrant_client import QdrantClient, models

    from mainframe_rag.config import Settings
    from mainframe_rag.ingest.qdrant_io import clone_collection, collection_vector_configs
    from mainframe_rag.ingest.seal import data_seal

    rng = random.Random(1372 + dim)
    names = [f"sim-bitstab-{dim}-{tag}-{uuid.uuid4().hex[:8]}" for tag in ("a", "b", "c")]
    settings = Settings(_env_file=None, qdrant_url=qdrant_url, qdrant_collection=names[0],
                        embed_mode="hash", allow_hash_mode=True)
    client = QdrantClient(url=qdrant_url, timeout=60)
    count = 3000 if dim < 4096 else 1500
    try:
        vectors_config, sparse_config = collection_vector_configs(dim)
        client.create_collection(names[0], vectors_config=vectors_config,
                                 sparse_vectors_config=sparse_config, on_disk_payload=True)
        points = []
        for i in range(count):
            dense = [rng.gauss(0.0, 1.0) for _ in range(dim)]
            if i % 2 == 0:  # half pre-normalised (the embedder's output), half raw
                norm = sum(x * x for x in dense) ** 0.5
                dense = [x / norm for x in dense]
            indices = sorted(rng.sample(range(1, 2**31 - 1), rng.randint(1, 40)))
            points.append(models.PointStruct(
                id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"bitstab|{dim}|{i}")),
                vector={"dense": dense, "bm25": models.SparseVector(
                    indices=indices, values=[rng.uniform(0.01, 9.0) for _ in indices])},
                payload={"doc_id": f"d{i % 7}", "text": f"chunk {i}"},
            ))
        for start in range(0, count, 250):
            client.upsert(names[0], points=points[start:start + 250], wait=True)
        clone_collection(client, settings, names[0], names[1])
        clone_collection(client, settings, names[1], names[2])

        def stored(name):
            out = {}
            offset = None
            while True:
                page, offset = client.scroll(name, limit=500, offset=offset,
                                             with_payload=False, with_vectors=True)
                for p in page:
                    out[p.id] = (tuple(p.vector["dense"]), tuple(p.vector["bm25"].indices),
                                 tuple(p.vector["bm25"].values))
                if offset is None or not page:
                    return out

        first, second, third = (stored(n) for n in names)
        assert len(first) == count
        differing = sum(1 for pid, vec in first.items() if second[pid] != vec or third[pid] != vec)
        assert differing == 0, f"{differing} of {count} points changed bits across the clone"
        # The carry guard's own computation: each copy under the source's binding.
        digests = {data_seal(client, n, build_id="b" * 32, alias="alias", physical=names[0],
                             gen_fp="g" * 16, corpus_fp="c" * 12)["sha256"] for n in names}
        assert len(digests) == 1
    finally:
        for name in names:
            with suppress(Exception):
                client.delete_collection(name)
        client.close()


def test_publication_by_physical_name_is_refused_on_real_server(
    qdrant_url, corpus, tmp_path, monkeypatch
):
    """A real Qdrant drops a collection's aliases with it, so the run must refuse, keep the serving
    generation intact, and let the next ordinary publication succeed."""
    import uuid

    import pytest
    from qdrant_client import QdrantClient

    from mainframe_rag.ingest import run_ingest

    monkeypatch.setenv("INGEST_ALIAS_PUBLISH", "true")
    alias = f"phys_target_{uuid.uuid4().hex[:8]}"
    local = tmp_path / "corpus"
    local.mkdir()
    for pdf in corpus.iterdir():
        shutil.copy(pdf, local / pdf.name)
    progress = tmp_path / "inv.jsonl"
    _ingest(monkeypatch, qdrant_url, alias, local, progress)
    client = QdrantClient(url=qdrant_url, timeout=30)
    try:
        def serving():
            return {a.alias_name: a.collection_name for a in client.get_aliases().aliases}[alias]

        physical = serving()
        points = client.count(physical, exact=True).count
        collections = {c.name for c in client.get_collections().collections}
        monkeypatch.setenv("QDRANT_COLLECTION", physical)
        previous = run_ingest._worker_qdrant
        if previous is not None:
            previous.close()
        monkeypatch.setattr(run_ingest, "_worker_qdrant", None)
        with pytest.raises(RuntimeError, match="publish through its logical alias"):
            run_ingest.main(["--src", str(local), "--progress", str(progress),
                             "--workers", "1", "--reingest"])
        assert serving() == physical, "the serving alias still names the same generation"
        assert client.collection_exists(physical)
        assert client.count(physical, exact=True).count == points
        assert {c.name for c in client.get_collections().collections} == collections
        _ingest(monkeypatch, qdrant_url, alias, local, progress)
        assert client.collection_exists(serving())
    finally:
        client.close()


def test_alias_publish_revision_migration_keeps_old_generation(
    qdrant_url, mock_url, corpus, tmp_path, monkeypatch
):
    from qdrant_client import QdrantClient, models

    from mainframe_rag.config import Settings
    from mainframe_rag.ingest.qdrant_io import resolve_live_collection, scroll_all_points
    from mainframe_rag.ingest.representation import STATE_COMMITTED, read_manifest_record

    _drop_publish_fixture(qdrant_url)
    monkeypatch.setenv("INGEST_ALIAS_PUBLISH", "true")
    monkeypatch.setenv("EMBED_MODEL_REVISION", "")
    local = tmp_path / "rev-corpus"
    local.mkdir()
    for pdf in corpus.iterdir():
        shutil.copy(pdf, local / pdf.name)
    progress = tmp_path / "inv.jsonl"
    first = _ingest(monkeypatch, qdrant_url, PUBLISH_ALIAS, local, progress)
    assert [r["status"] for r in first] == ["upserted"] * 3

    settings = Settings(
        _env_file=None,
        qdrant_url=qdrant_url,
        qdrant_collection=PUBLISH_ALIAS,
        embed_mode="hash",
        allow_hash_mode=True,
    )
    client = QdrantClient(url=qdrant_url, timeout=10)
    try:
        old, legacy = resolve_live_collection(client, settings)
        assert legacy is False and old is not None
        old_record = read_manifest_record(client, f"{old}__completions")
        assert old_record.state == STATE_COMMITTED
        assert old_record.manifest.embed_model_revision == ""

        monkeypatch.setenv("EMBED_MODEL_REVISION", "rev-2")
        second = _ingest(
            monkeypatch, qdrant_url, PUBLISH_ALIAS, local, progress, extra=("--reingest",)
        )
        second_records = second[len(first) :]
        assert sorted(r["status"] for r in second_records) == ["upserted"] * 3, (
            "a revision change re-embeds every walked document"
        )

        new, _ = resolve_live_collection(client, settings)
        assert new != old, "revision-only change must publish a distinct generation"
        assert client.collection_exists(old), "old physical retained for rollback"
        assert read_manifest_record(client, f"{old}__completions") == old_record, (
            "old generation keeps its contract (rollback selects matching metadata)"
        )
        new_record = read_manifest_record(client, f"{new}__completions")
        assert new_record is not None
        assert new_record.state == STATE_COMMITTED
        assert new_record.manifest.embed_model_revision == "rev-2"
        expected_docs = {"SA22-0000-00", "SA22-7777-01", "widget-guide"}
        for physical in (old, new):
            docs = {
                p.payload.get("doc_id")
                for p in scroll_all_points(
                    client, physical, scroll_filter=None, with_payload=["doc_id"], page_size=100
                )
            }
            assert docs == expected_docs

        # The real serving gate validates the migrated physical's own metadata.
        with _agent(monkeypatch, qdrant_url, mock_url, PUBLISH_ALIAS) as agent_client:
            health = agent_client.get("/healthz")
            assert health.status_code == 200
            assert health.json()["representation"] == "compatible"
            body = agent_client.post(
                "/v1/search", json={"query": "IEA500I operator message"}
            ).json()
            assert body["hits"], "the agent must serve the alias target's own generation"

        # Operator rollback: re-point the alias at the old generation. The
        # agent's next process sees rev-A data AND rev-A metadata together.
        client.update_collection_aliases(
            [
                models.DeleteAliasOperation(
                    delete_alias=models.DeleteAlias(alias_name=PUBLISH_ALIAS)
                ),
                models.CreateAliasOperation(
                    create_alias=models.CreateAlias(collection_name=old, alias_name=PUBLISH_ALIAS)
                ),
            ]
        )
        monkeypatch.setenv("EMBED_MODEL_REVISION", "")
        with _agent(monkeypatch, qdrant_url, mock_url, PUBLISH_ALIAS) as agent_client:
            health = agent_client.get("/healthz")
            assert health.status_code == 200
            assert health.json()["representation"] == "compatible"
            body = agent_client.post(
                "/v1/search", json={"query": "IEA500I operator message"}
            ).json()
            assert body["hits"], "rollback serves the old generation with its own contract"
    finally:
        client.close()


def test_forced_repair_publishes_distinct_generation_on_real_server(
    qdrant_url, corpus, tmp_path, monkeypatch
):
    from qdrant_client import QdrantClient

    from mainframe_rag.config import Settings
    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.qdrant_io import resolve_live_collection
    from mainframe_rag.ingest.representation import STATE_COMMITTED, read_manifest_record

    _drop_publish_fixture(qdrant_url)
    monkeypatch.setenv("INGEST_ALIAS_PUBLISH", "true")
    monkeypatch.setenv("EMBED_MODEL_REVISION", "")
    local = tmp_path / "repair-corpus"
    local.mkdir()
    for pdf in corpus.iterdir():
        shutil.copy(pdf, local / pdf.name)
    progress = tmp_path / "inv.jsonl"
    first = _ingest(monkeypatch, qdrant_url, PUBLISH_ALIAS, local, progress)
    assert [r["status"] for r in first] == ["upserted"] * 3

    settings = Settings(
        _env_file=None,
        qdrant_url=qdrant_url,
        qdrant_collection=PUBLISH_ALIAS,
        embed_mode="hash",
        allow_hash_mode=True,
    )
    client = QdrantClient(url=qdrant_url, timeout=10)
    try:
        old, legacy = resolve_live_collection(client, settings)
        assert legacy is False and old is not None
        old_record = read_manifest_record(client, f"{old}__completions")
        assert old_record.state == STATE_COMMITTED
        old_count = client.get_collection(old).points_count

        repaired = _ingest(
            monkeypatch, qdrant_url, PUBLISH_ALIAS, local, progress, extra=("--reingest",)
        )
        assert len(repaired) > len(first), "the repair re-embeds every walked document"
        new, _ = resolve_live_collection(client, settings)
        assert new != old
        assert new.endswith("_1"), f"expected a suffixed repair generation, got {new}"
        assert read_manifest_record(client, f"{old}__completions") == old_record
        assert client.get_collection(old).points_count == old_count, (
            "the serving generation must not be mutated by a repair"
        )
        new_record = read_manifest_record(client, f"{new}__completions")
        assert new_record is not None and new_record.state == STATE_COMMITTED

        # The next ordinary run (no --reingest) verifies read-only and allocates no collection.
        cols_before = {c.name for c in client.get_collections().collections}
        previous = run_ingest._worker_qdrant
        if previous is not None:
            previous.close()
        monkeypatch.setattr(run_ingest, "_worker_qdrant", None)
        monkeypatch.setattr(run_ingest, "_worker_embedder", None)
        assert (
            run_ingest.main(["--src", str(local), "--progress", str(progress), "--workers", "1"])
            == 0
        )
        current, _ = resolve_live_collection(client, settings)
        assert current == new
        assert {c.name for c in client.get_collections().collections} == cols_before, (
            "ordinary steady-state run must not create new collections"
        )
    finally:
        client.close()
        _drop_publish_fixture(qdrant_url)


def test_migration_scope_proof_blocks_unmarked_point_on_real_server(
    qdrant_url, corpus, tmp_path, monkeypatch
):
    from qdrant_client import QdrantClient, models

    from mainframe_rag.config import HASH_EMBED_DIM
    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.representation import (
        STATE_COMMITTED,
        STATE_PENDING,
        read_manifest_record,
    )

    collection = "sim-scope-proof"
    client = QdrantClient(url=qdrant_url, timeout=10)
    try:
        if client.collection_exists(collection):
            client.delete_collection(collection)
        if client.collection_exists(f"{collection}__completions"):
            client.delete_collection(f"{collection}__completions")
        monkeypatch.setenv("EMBED_MODEL_REVISION", "")
        progress = tmp_path / "inv.jsonl"
        first = _ingest(monkeypatch, qdrant_url, collection, corpus, progress)
        assert [r["status"] for r in first] == ["upserted"] * 3

        client.upsert(
            collection,
            points=[
                models.PointStruct(
                    id="00000000-0000-0000-0000-000000000391",
                    vector={
                        "dense": [0.0] * HASH_EMBED_DIM,
                        "bm25": models.SparseVector(indices=[0], values=[1.0]),
                    },
                    payload={
                        "doc_id": "SA99-0000-00",
                        "rules_v": "pre-rp2",
                        "source_rev": "rev-old",
                    },
                )
            ],
            wait=True,
        )

        monkeypatch.setenv("EMBED_MODEL_REVISION", "rev-2")
        previous = run_ingest._worker_qdrant
        if previous is not None:
            previous.close()
        monkeypatch.setattr(run_ingest, "_worker_qdrant", None)
        monkeypatch.setattr(run_ingest, "_worker_embedder", None)
        with pytest.raises(RuntimeError, match="searchable point"):
            run_ingest.main(
                ["--src", str(corpus), "--progress", str(progress), "--workers", "1", "--reingest"]
            )
        record = read_manifest_record(client, f"{collection}__completions")
        assert record is not None and record.state == STATE_PENDING, (
            "an incomplete scope proof leaves the contract pending"
        )
        kept = client.retrieve(
            collection, ids=["00000000-0000-0000-0000-000000000391"], with_payload=True
        )
        assert kept, "unknown data is preserved: refusal is never a deletion instruction"

        client.delete(
            collection,
            points_selector=models.PointIdsList(points=["00000000-0000-0000-0000-000000000391"]),
            wait=True,
        )
        previous = run_ingest._worker_qdrant
        if previous is not None:
            previous.close()
        monkeypatch.setattr(run_ingest, "_worker_qdrant", None)
        monkeypatch.setattr(run_ingest, "_worker_embedder", None)
        assert (
            run_ingest.main(
                ["--src", str(corpus), "--progress", str(progress), "--workers", "1", "--reingest"]
            )
            == 0
        )
        record = read_manifest_record(client, f"{collection}__completions")
        assert record is not None and record.state == STATE_COMMITTED
        assert record.manifest.embed_model_revision == "rev-2"
    finally:
        if client.collection_exists(f"{collection}__completions"):
            client.delete_collection(f"{collection}__completions")
        if client.collection_exists(collection):
            client.delete_collection(collection)
        client.close()


def test_revision_less_point_refuses_without_deletion_on_real_server(
    qdrant_url, corpus, tmp_path, monkeypatch
):
    """Pre-revision data is unsupported (no legacy bridge): the point survives byte-for-byte and
    the alias does not move."""
    from qdrant_client import QdrantClient, models

    from mainframe_rag.config import HASH_EMBED_DIM, Settings
    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.qdrant_io import resolve_live_collection
    from mainframe_rag.ingest.rules_version import extraction_rules_version

    _drop_publish_fixture(qdrant_url)
    monkeypatch.setenv("INGEST_ALIAS_PUBLISH", "true")
    local = tmp_path / "revision-less-corpus"
    local.mkdir()
    for pdf in corpus.iterdir():
        shutil.copy(pdf, local / pdf.name)
    progress = tmp_path / "inv.jsonl"
    first = _ingest(monkeypatch, qdrant_url, PUBLISH_ALIAS, local, progress)
    assert [r["status"] for r in first] == ["upserted"] * 3

    settings = Settings(
        _env_file=None,
        qdrant_url=qdrant_url,
        qdrant_collection=PUBLISH_ALIAS,
        embed_mode="hash",
        allow_hash_mode=True,
    )
    client = QdrantClient(url=qdrant_url, timeout=10)
    try:
        live, _ = resolve_live_collection(client, settings)
        assert live is not None
        point_id = "00000000-0000-0000-0000-000000000392"
        payload = {
            "doc_id": "SA22-7777-01",
            "sha256": "0" * 64,
            "rules_v": extraction_rules_version(),
            "text": "pre-revision text",
        }
        client.upsert(
            live,
            points=[
                models.PointStruct(
                    id=point_id,
                    vector={
                        "dense": [0.0] * HASH_EMBED_DIM,
                        "bm25": models.SparseVector(indices=[0], values=[1.0]),
                    },
                    payload=payload,
                )
            ],
            wait=True,
        )
        previous = run_ingest._worker_qdrant
        if previous is not None:
            previous.close()
        monkeypatch.setattr(run_ingest, "_worker_qdrant", None)
        monkeypatch.setattr(run_ingest, "_worker_embedder", None)

        with pytest.raises(RuntimeError, match="unmarked residue"):
            run_ingest.main(["--src", str(local), "--progress", str(progress), "--workers", "1"])

        assert resolve_live_collection(client, settings)[0] == live, "refusal moves no alias"
        kept = client.retrieve(live, ids=[point_id], with_payload=True)
        assert [point.payload for point in kept] == [payload], "unsupported data is never deleted"
    finally:
        client.close()
        _drop_publish_fixture(qdrant_url)


def test_search_end_to_end_deterministic(qdrant_url, mock_url, corpus, tmp_path, monkeypatch):
    _ingest(monkeypatch, qdrant_url, SERVED_ALIAS, corpus, tmp_path / "inv.jsonl", publish=True)
    with _agent(monkeypatch, qdrant_url, mock_url, SERVED_ALIAS) as client:
        body = client.post("/v1/search", json={"query": "IEA500I operator message"}).json()
        assert body["query_kind"] == "identifier"
        hits = body["hits"]
        assert hits, "message_ids filter must match the ingested message chunk"
        # Doc 2 carries IEB700I, so the filter scopes to doc 1. Equal-text chunks tie: pin the
        # scoping, the message chunk and determinism, not top-1.
        assert all(h["cite"].startswith("SA22-0000-00 ") for h in hits)
        assert _MESSAGE_CITE in {h["cite"] for h in hits}
        assert "IEA500I" in hits[0]["message_ids"]

        again = client.post("/v1/search", json={"query": "IEA500I operator message"}).json()
        assert again["query_kind"] == body["query_kind"]
        assert again["hits"] == body["hits"], (
            "retrieval must be deterministic for a fixed corpus+query"
        )

        second = client.post(
            "/v1/search", json={"query": "SA22-7777-01 initialization parameters"}
        ).json()
        assert second["query_kind"] == "identifier"
        assert second["hits"], "doc_id filter must match the second ingested document"
        assert {h["doc_id"] for h in second["hits"]} == {"SA22-7777-01"}
        assert all(
            "SA22-7777-01 Synthetic Initialization and Tuning Reference" in h["cite"]
            for h in second["hits"]
        )

        # A plain (no IBM signals) doc is retrievable under its stem doc_id.
        plain = client.post("/v1/search", json={"query": "widget torque buffer"}).json()
        assert plain["query_kind"] == "nl"
        assert plain["hits"], "lexical overlap must rank the plain doc"
        assert "widget-guide" in {h["doc_id"] for h in plain["hits"]}

        health = client.get("/healthz")
        assert health.status_code == 200
        assert health.json()["qdrant"] is True


def test_answer_deterministic(qdrant_url, mock_url, corpus, tmp_path, monkeypatch):
    _ingest(monkeypatch, qdrant_url, SERVED_ALIAS, corpus, tmp_path / "inv.jsonl", publish=True)
    with _agent(monkeypatch, qdrant_url, mock_url, SERVED_ALIAS) as client:
        search = client.post("/v1/search", json={"query": "IEA500I operator message"}).json()
        hit_cites = {h["cite"] for h in search["hits"]}

        body = client.post("/v1/answer", json={"query": "IEA500I operator message"}).json()
        assert body["citations"], "the mock echoes a retrieved cite -> validates"
        assert len(body["citations"]) == 1
        assert body["citations"][0] in hit_cites, "the echoed citation must be a retrieved hit"
        assert body["script"] is not None and "IOSCMDS LIST" in body["script"]
        assert body["answer"].startswith("Based on the retrieved excerpts")
        assert "Citations:" not in body["answer"]

        again = client.post("/v1/answer", json={"query": "IEA500I operator message"}).json()
        stable = {k: v for k, v in body.items() if k != "request_id"}
        stable_again = {k: v for k, v in again.items() if k != "request_id"}
        assert stable_again == stable, "the answer path must be deterministic end to end"


def test_ops_cli_real_agent_round_trip_and_recovery(
    qdrant_url, model_server, corpus, tmp_path, tmp_path_factory, monkeypatch
):
    collection = "sim-ops-" + uuid.uuid4().hex
    _ingest(monkeypatch, qdrant_url, collection, corpus, tmp_path / "ops-inventory.jsonl",
            publish=True)
    model_url, started, closed, _calls = model_server
    url, agent_process, _log = _spawn_agent(
        "ops", qdrant_url, model_url, collection, tmp_path_factory
    )
    environment = _checkout_env()
    # An integration fixture must never forward an operator's ambient key.
    for name in ("MAINFRAME_RAG_API_KEY", "MAINFRAME_RAG_URL"):
        environment.pop(name, None)

    def argv(*arguments):
        return [sys.executable, "-B", "-m", "mainframe_rag.ops", *arguments,
                "--base-url", url, "--format", "json"]

    def invoke(*arguments):
        result = subprocess.run(argv(*arguments), cwd=REPO_ROOT, env=environment,
                                capture_output=True, text=True, timeout=20, check=False)
        return result.returncode, json.loads(result.stdout), result.stderr

    def accepted(*arguments):
        code, response, _stderr = invoke(*arguments)
        assert code == 0 and response["ok"] is True
        answer = response["data"]
        assert answer["verification_state"] == "accepted"
        assert answer["answer"].startswith("Based on the retrieved excerpts")
        assert answer["citations"] == [_MESSAGE_CITE]
        assert answer["script_review_required"] is True
        return answer

    cancelled = None
    try:
        code, health, _stderr = invoke("health")
        assert code == 0 and health["data"]["status"] == "ok"
        code, search, _stderr = invoke("search", "IEA500I operator message")
        assert code == 0 and search["ok"] is True
        assert _MESSAGE_CITE in {hit["cite"] for hit in search["data"]["hits"]}
        assert all(hit["doc_id"] == "SA22-0000-00" for hit in search["data"]["hits"])
        accepted("answer", "IEA500I operator message")
        streamed = accepted("answer", "IEA500I operator message", "--stream")
        assert streamed["finish_reason"] == "stop"

        # /v1/search keeps the query cap; /v1/answer answers long input.
        code, rejected, stderr = invoke("search", "x" * 2001)
        assert code == 7 and rejected["ok"] is False
        assert rejected["error"]["code"] == "request_rejected"
        assert rejected["error"]["status"] == 422
        assert "x" * 100 not in stderr
        accepted("answer", "IEA500I operator message")

        started.clear()
        closed.clear()
        cancelled = subprocess.Popen(
            argv("answer", native_probes.CANCEL_QUERY, "--stream"),
            cwd=REPO_ROOT, env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True,
        )
        assert started.wait(10), "CLI never reached the held model stream"
        cancelled.send_signal(signal.SIGINT)
        stdout, stderr = cancelled.communicate(timeout=10)
        assert cancelled.returncode == 130
        response = json.loads(stdout)
        assert response["ok"] is False and response["error"]["code"] == "cancelled"
        assert "Provisional" not in stdout + stderr
        assert closed.wait(10), "CLI cancellation did not close the actual upstream"
        accepted("answer", "IEA500I operator message", "--stream")
    finally:
        if cancelled is not None and cancelled.poll() is None:
            cancelled.kill()
            cancelled.communicate(timeout=5)
        _stop_agent(agent_process)
        agent_process.wait(timeout=5)


def test_eval_retrieval_on_synthetic_corpus(qdrant_url, mock_url, corpus, tmp_path, monkeypatch):
    """Identifier queries must be perfect (filters guarantee them), the nl query reaches its doc
    within recall@5 (equal-text chunks tie, so not top-1); the baseline finds no regressions."""
    from mainframe_rag.config import load_settings
    from mainframe_rag.eval.datasets import GoldenEntry
    from mainframe_rag.eval.retrieval import (
        check_baseline,
        evaluate,
        update_baseline,
    )

    _ingest(monkeypatch, qdrant_url, SERVED_ALIAS, corpus, tmp_path / "inv.jsonl", publish=True)
    monkeypatch.setenv("QDRANT_URL", qdrant_url)
    monkeypatch.setenv("QDRANT_COLLECTION", SERVED_ALIAS)
    monkeypatch.setenv("EMBED_MODE", "hash")

    golden = [
        GoldenEntry(query="IEA500I operator message", expected_doc_ids=["SA22-0000-00"]),
        GoldenEntry(
            query="SA22-7777-01 initialization parameters", expected_doc_ids=["SA22-7777-01"]
        ),
        GoldenEntry(query="widget torque buffer", expected_doc_ids=["widget-guide"]),
    ]
    report = evaluate(golden, load_settings())
    assert report["failures"] == 0 and report["n"] == 3
    assert report["identifier"]["recall@1"] == 1.0
    assert report["identifier"]["mrr"] == 1.0
    assert report["nl"]["recall@5"] == 1.0
    # The serving gate's own verdict: the run measured what the agent serves.
    assert report["representation"]["servable"] is True
    assert report["representation"]["physical"]

    # A different attested embedding revision: the agent would refuse it, so the run reports
    # the representation as not servable.
    import os

    revision = os.environ.get("EMBED_MODEL_REVISION", "")
    monkeypatch.setenv("EMBED_MODEL_REVISION", revision + "-other")
    mismatched = evaluate(golden, load_settings())
    assert mismatched["n"] == 3
    assert mismatched["representation"]["servable"] is False
    assert mismatched["representation"]["outcome"] != "compatible"
    monkeypatch.setenv("EMBED_MODEL_REVISION", revision)

    baseline_path = tmp_path / "eval-baseline.json"
    update_baseline(report, baseline_path)
    import json

    baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    assert check_baseline(report, baseline) == []


def test_vllm_shaped_embed_variant(qdrant_url, mock_url, corpus, tmp_path, monkeypatch):
    """The prod embed path: dense over real HTTP to the mock vLLM endpoint,
    sparse via local fastembed BM25 (weights must already be cached)."""
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    cache = _bm25_cache_dir()

    records = _ingest(
        monkeypatch,
        qdrant_url,
        VLLM_ALIAS,
        corpus,
        tmp_path / "inv.jsonl",
        embed="vllm",
        mock_url=mock_url,
        bm25_cache=cache,
        publish=True,
    )
    assert [r["status"] for r in records] == ["upserted"] * 3

    with _agent(
        monkeypatch, qdrant_url, mock_url, VLLM_ALIAS, embed="vllm", bm25_cache=cache
    ) as client:
        body = client.post("/v1/search", json={"query": "IEA500I operator message"}).json()
        assert body["hits"], "vLLM-shaped embeds must retrieve the ingested message chunk"
        assert all(h["cite"].startswith("SA22-0000-00 ") for h in body["hits"])
        assert _MESSAGE_CITE in {h["cite"] for h in body["hits"]}

        health = client.get("/healthz")
        assert health.status_code == 200
        assert health.json() == {
            "status": "ok",
            "qdrant": True,
            "embed": True,
            "representation": "compatible",
            # The sim agent leaves RERANK_ENABLED at its default (off).
            "rerank": None,
        }


def _dense_by_text(qdrant_url: str, alias: str) -> dict[str, list[float]]:
    from qdrant_client import QdrantClient

    client = QdrantClient(url=qdrant_url, timeout=30)
    try:
        aliases = {a.alias_name: a.collection_name for a in client.get_aliases().aliases}
        assert alias in aliases, f"{alias} is not published: {sorted(aliases)}"
        live = aliases[alias]
        stored: dict[str, list[float]] = {}
        offset = None
        while True:
            page, offset = client.scroll(live, limit=256, offset=offset,
                                         with_payload=True, with_vectors=True)
            for point in page:
                stored[point.payload["text"]] = point.vector["dense"]
            if offset is None or not page:
                return stored
    finally:
        client.close()


def test_bounded_embed_requests_ingest_through_the_gateway_cut(
    qdrant_url, mock_url, capped_mock_url, corpus, tmp_path, monkeypatch
):
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    cache = _bm25_cache_dir()
    unbounded = {"EMBED_REQUEST_MAX_INPUTS": "256", "EMBED_REQUEST_MAX_CHARS": "1000000"}

    for name, value in unbounded.items():
        monkeypatch.setenv(name, value)
    _ingest(monkeypatch, qdrant_url, CAPPED_ALIAS, corpus, tmp_path / "cut.jsonl",
            embed="vllm", mock_url=capped_mock_url, bm25_cache=cache, publish=True,
            expect_ok=False)

    reference = _ingest(monkeypatch, qdrant_url, CAPPED_REF_ALIAS, corpus, tmp_path / "ref.jsonl",
                        embed="vllm", mock_url=mock_url, bm25_cache=cache, publish=True)
    assert [r["status"] for r in reference] == ["upserted"] * 3

    monkeypatch.setenv("EMBED_REQUEST_MAX_INPUTS", "2")
    bounded = _ingest(monkeypatch, qdrant_url, CAPPED_ALIAS, corpus, tmp_path / "bounded.jsonl",
                      embed="vllm", mock_url=capped_mock_url, bm25_cache=cache, publish=True)
    assert [r["status"] for r in bounded] == ["upserted"] * 3

    expected = _dense_by_text(qdrant_url, CAPPED_REF_ALIAS)
    assert len(expected) > 2 * len(bounded), "the corpus must need more than one request per document"
    assert _dense_by_text(qdrant_url, CAPPED_ALIAS) == expected


@pytest.mark.parametrize("policy", [{}, {"qdrant_shard_number": 1, "qdrant_replication_factor": 1,
                                         "qdrant_write_consistency_factor": 1}], ids=["unset", "1/1/1"])
def test_clone_of_4096_dim_points_fits_the_default_request_limit(qdrant_url, policy):
    """At 4096 dims one 1000-point scan page is ~52 MB of upsert JSON, over the pinned server's
    default 32 MiB request limit; a default-settings clone must still copy exactly."""
    import random

    from qdrant_client import QdrantClient, models

    from mainframe_rag.config import Settings
    from mainframe_rag.ingest.qdrant_io import clone_collection, collection_vector_configs

    dim, count = 4096, 1200
    rng = random.Random(1379)
    src, dst = (f"sim-clone-bytes-{tag}-{uuid.uuid4().hex[:8]}" for tag in ("src", "dst"))
    settings = Settings(_env_file=None, qdrant_url=qdrant_url, qdrant_collection=src,
                        embed_mode="hash", allow_hash_mode=True, **policy)
    assert settings.ingest_scan_page_size == 1000  # the default page, not a workaround
    client = QdrantClient(url=qdrant_url, timeout=120)
    try:
        vectors_config, sparse_config = collection_vector_configs(dim)
        client.create_collection(src, vectors_config=vectors_config,
                                 sparse_vectors_config=sparse_config, on_disk_payload=True)
        for start in range(0, count, 100):
            batch = []
            for i in range(start, min(start + 100, count)):
                dense = [rng.gauss(0.0, 1.0) for _ in range(dim)]
                norm = sum(x * x for x in dense) ** 0.5
                indices = sorted(rng.sample(range(1, 2**31 - 1), rng.randint(20, 120)))
                batch.append(models.PointStruct(
                    id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"clone-bytes|{i}")),
                    vector={"dense": [x / norm for x in dense], "bm25": models.SparseVector(
                        indices=indices, values=[rng.uniform(0.01, 9.0) for _ in indices])},
                    payload={"doc_id": f"d{i % 7}", "text": f"chunk {i} " + "x" * 1500},
                ))
            client.upsert(src, points=batch, wait=True)

        clone_collection(client, settings, src, dst)

        assert client.count(dst, exact=True).count == count
        offset, seen = None, 0
        while True:
            page, offset = client.scroll(src, limit=200, offset=offset,
                                         with_payload=True, with_vectors=True)
            copies = {p.id: p for p in client.retrieve(dst, [p.id for p in page],
                                                       with_payload=True, with_vectors=True)}
            for point in page:
                copy = copies[point.id]
                assert copy.vector["dense"] == point.vector["dense"]
                assert copy.vector["bm25"].indices == point.vector["bm25"].indices
                assert copy.vector["bm25"].values == point.vector["bm25"].values
                assert copy.payload == point.payload
            seen += len(page)
            if offset is None or not page:
                break
        assert seen == count
    finally:
        for name in (src, dst):
            with suppress(Exception):
                client.delete_collection(name)
        client.close()


def test_snapshot_restore_keeps_coexisting_revisions(qdrant_url, tmp_path, monkeypatch):
    import pymupdf
    from qdrant_client import QdrantClient, models
    from scripts.make_synthetic_pdf import build_plain

    from mainframe_rag.config import Settings
    from mainframe_rag.ingest.qdrant_io import snapshot_collection, stored_doc_revisions

    collection = "sim-361"
    client = QdrantClient(url=qdrant_url, timeout=30)
    try:
        for name in (collection, f"{collection}__completions"):
            if client.collection_exists(name):
                client.delete_collection(name)
        # One stem, different bytes.
        corp_a = tmp_path / "corp-a"
        corp_b = tmp_path / "corp-b"
        corp_a.mkdir()
        corp_b.mkdir()
        build_plain(corp_a / "reference.pdf")
        build_plain(corp_b / "reference.pdf")
        doc = pymupdf.open(corp_b / "reference.pdf")
        page = doc.new_page()
        page.insert_text(
            (72, 72),
            "Edition 2 supplement\nRevised torque tables for the Mk II controller.",
            fontsize=11,
        )
        staged = corp_b / "reference.staged.pdf"
        doc.save(staged, garbage=4)
        doc.close()
        staged.replace(corp_b / "reference.pdf")

        rec_a = _ingest(
            monkeypatch,
            qdrant_url,
            collection,
            corp_a,
            tmp_path / "inv-a.jsonl",
            extra=("--vendor", "vendor-a", "--product", "product-x", "--version", "1.0"),
        )
        rec_b = _ingest(
            monkeypatch,
            qdrant_url,
            collection,
            corp_b,
            tmp_path / "inv-b.jsonl",
            extra=("--vendor", "vendor-b", "--product", "product-y", "--version", "2.0"),
        )
        assert [r["status"] for r in rec_a] == ["upserted"]
        assert [r["status"] for r in rec_b] == ["upserted"]
        assert rec_a[0]["doc_id"] == rec_b[0]["doc_id"] == "reference"
        assert rec_a[0]["source_rev"] != rec_b[0]["source_rev"]

        settings = Settings(
            _env_file=None,
            qdrant_url=qdrant_url,
            qdrant_collection=collection,
            embed_mode="hash",
            allow_hash_mode=True,
        )
        revs = stored_doc_revisions(client, settings, "reference")
        assert revs == {rec_a[0]["source_rev"], rec_b[0]["source_rev"]}
        before = client.get_collection(collection).points_count
        assert before == rec_a[0]["chunks"] + rec_b[0]["chunks"] > 0

        # Server-side revision scoping (the real keyword filter, not a fake).
        def _count(**matches):
            flt = models.Filter(
                must=[
                    models.FieldCondition(key=k, match=models.MatchValue(value=v))
                    for k, v in matches.items()
                ]
            )
            pts, _ = client.scroll(collection, scroll_filter=flt, limit=100)
            return pts

        got_a = _count(doc_id="reference", product="product-x", version="1.0")
        got_b = _count(doc_id="reference", product="product-y", version="2.0")
        assert len(got_a) == rec_a[0]["chunks"] and len(got_b) == rec_b[0]["chunks"]
        assert {p.payload["source_rev"] for p in got_a} == {rec_a[0]["source_rev"]}
        assert {p.payload["source_rev"] for p in got_b} == {rec_b[0]["source_rev"]}

        snap = snapshot_collection(client, collection)
        assert snap
        dl = httpx2.get(f"{qdrant_url}/collections/{collection}/snapshots/{snap}", timeout=120.0)
        assert dl.status_code == 200 and len(dl.content) > 0
        client.delete_collection(collection)
        assert client.collection_exists(collection) is False

        up = httpx2.post(
            f"{qdrant_url}/collections/{collection}/snapshots/upload?priority=snapshot",
            files={"snapshot": (snap, dl.content)},
            timeout=180.0,
        )
        assert up.status_code == 200, up.text[:500]
        assert client.get_collection(collection).points_count == before
        assert stored_doc_revisions(client, settings, "reference") == revs

        # Completions survived (separate collection, never deleted): a resume
        # with fresh inventory re-verifies instead of re-ingesting.
        resume_a = _ingest(
            monkeypatch,
            qdrant_url,
            collection,
            corp_a,
            tmp_path / "resume-a.jsonl",
            extra=("--vendor", "vendor-a", "--product", "product-x", "--version", "1.0"),
        )
        resume_b = _ingest(
            monkeypatch,
            qdrant_url,
            collection,
            corp_b,
            tmp_path / "resume-b.jsonl",
            extra=("--vendor", "vendor-b", "--product", "product-y", "--version", "2.0"),
        )
        assert [r["status"] for r in resume_a] == ["skipped"]
        assert [r["status"] for r in resume_b] == ["skipped"]
    finally:
        client.close()


def test_revision_scoped_retirement_on_real_server(qdrant_url, tmp_path, monkeypatch):
    from qdrant_client import QdrantClient
    from qdrant_client.http import models
    from scripts.make_synthetic_pdf import build as make_pdf
    from scripts.make_synthetic_pdf import build_plain

    from mainframe_rag.config import Settings
    from mainframe_rag.ingest.completion import completion_collection_for
    from mainframe_rag.ingest.qdrant_io import stored_doc_revisions

    alias = "sim-pub-rev"
    monkeypatch.setenv("INGEST_ALIAS_PUBLISH", "true")
    monkeypatch.setenv("ALLOW_HASH_MODE", "true")

    client = QdrantClient(qdrant_url, timeout=30.0)
    try:
        for a in client.get_aliases().aliases:
            if a.alias_name == alias:
                client.update_collection_aliases(
                    change_aliases_operations=[
                        models.DeleteAliasOperation(
                            delete_alias=models.DeleteAlias(alias_name=alias)
                        )
                    ]
                )
        for c in client.get_collections().collections:
            if c.name.startswith(alias):
                client.delete_collection(c.name)

        corp = tmp_path / "corp"
        corp.mkdir()
        a_pdf = corp / "doc_a.pdf"
        make_pdf(a_pdf, doc_id="doc_a", title="Doc A Revision 1")
        build_plain(corp / "doc_b.pdf")

        progress_1 = tmp_path / "inv1.jsonl"
        rec_1 = _ingest(
            monkeypatch,
            qdrant_url,
            alias,
            corp,
            progress_1,
            extra=("--vendor", "v", "--product", "p", "--version", "1.0"),
        )
        assert [r["status"] for r in rec_1] == ["upserted", "upserted"]
        rev_1 = next(r["source_rev"] for r in rec_1 if r["doc_id"] == "doc_a")
        assert rev_1

        active_alias_1 = next(
            (a.collection_name for a in client.get_aliases().aliases if a.alias_name == alias),
            None,
        )
        assert active_alias_1 is not None

        make_pdf(a_pdf, doc_id="doc_a", title="Doc A Revision 2 (New Content)")
        progress_2 = tmp_path / "inv2.jsonl"
        # The prior inventory must contain rev_1.
        progress_2.write_text(progress_1.read_text())

        rec_2 = _ingest(
            monkeypatch,
            qdrant_url,
            alias,
            corp,
            progress_2,
            extra=(
                "--vendor",
                "v",
                "--product",
                "p",
                "--version",
                "2.0",
                "--retire-doc",
                f"doc_a@{rev_1}",
            ),
        )
        rev_2 = [r["source_rev"] for r in rec_2 if r["doc_id"] == "doc_a"][-1]
        assert rev_2 != rev_1

        active_alias = next(
            (a.collection_name for a in client.get_aliases().aliases if a.alias_name == alias),
            None,
        )
        assert active_alias is not None

        settings = Settings(
            _env_file=None,
            qdrant_url=qdrant_url,
            qdrant_collection=active_alias,
            embed_mode="hash",
            allow_hash_mode=True,
        )
        revs_live = stored_doc_revisions(client, settings, "doc_a")
        assert revs_live == {rev_2}

        completions_name = completion_collection_for(active_alias)
        pts, _ = client.scroll(
            completions_name,
            scroll_filter=models.Filter(
                must=[models.FieldCondition(key="doc_id", match=models.MatchValue(value="doc_a"))]
            ),
        )
        stored_comp_revs = {(p.payload or {}).get("source_rev") for p in pts}
        assert stored_comp_revs == {rev_2}

        # The next ordinary run is steady state: live still holds only rev_2.
        from mainframe_rag.ingest import run_ingest

        assert (
            run_ingest.main(
                [
                    "--src",
                    str(corp),
                    "--progress",
                    str(progress_2),
                    "--workers",
                    "1",
                    "--vendor",
                    "v",
                    "--product",
                    "p",
                    "--version",
                    "2.0",
                ]
            )
            == 0
        )
        revs_live_steady = stored_doc_revisions(client, settings, "doc_a")
        assert revs_live_steady == {rev_2}
    finally:
        client.close()


def test_forced_migration_retry_retains_verified_document_on_real_qdrant(qdrant_url, tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from qdrant_client import QdrantClient, models
    from scripts.make_synthetic_pdf import build

    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.publish import publish_state_path

    alias = "sim-resume-forced"
    monkeypatch.setenv("ALLOW_HASH_MODE", "true")
    monkeypatch.setenv("INGEST_ALIAS_PUBLISH", "true")
    monkeypatch.setenv("INGEST_UPSERT_STREAMS", "1")
    monkeypatch.setattr(run_ingest, "ProcessPoolExecutor", lambda max_workers, mp_context, **_: ThreadPoolExecutor(max_workers=max_workers))
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    build(corpus / "a.pdf", doc_id="SA22-7000-00")
    build(corpus / "b.pdf", doc_id="SA22-7000-01")
    progress = tmp_path / "inventory.jsonl"
    _ingest(monkeypatch, qdrant_url, alias, corpus, progress)
    client = QdrantClient(url=qdrant_url, timeout=30)
    try:
        live = next(a.collection_name for a in client.get_aliases().aliases if a.alias_name == alias)
        monkeypatch.setenv("EMBED_MODEL_REVISION", "resume-synthetic-revision")
        real_upsert = run_ingest._upsert_one

        def fail_second(doc, *args, **kwargs):
            if doc.doc_id == "SA22-7000-01":
                raise RuntimeError("synthetic interrupted document")
            return real_upsert(doc, *args, **kwargs)

        monkeypatch.setattr(run_ingest, "_upsert_one", fail_second)
        argv = ["--src", str(corpus), "--progress", str(progress), "--workers", "1", "--reingest"]
        assert run_ingest.main(argv) == 1
        staging = json.loads(publish_state_path(progress, alias).read_text())["staging"]
        assert next(a.collection_name for a in client.get_aliases().aliases if a.alias_name == alias) == live
        filter_a = models.Filter(must=[models.FieldCondition(key="doc_id", match=models.MatchValue(value="SA22-7000-00"))])

        def stored_a():
            points, offset = client.scroll(staging, scroll_filter=filter_a, limit=100, with_payload=True, with_vectors=True)
            assert points and offset is None
            return [p.model_dump() for p in points]

        before = stored_a()
        real_parse = run_ingest._parse_one
        parsed = []

        def observed_parse(args):
            parsed.append(Path(args[0]).name)
            return real_parse(args)

        monkeypatch.setattr(run_ingest, "_parse_one", observed_parse)
        monkeypatch.setattr(run_ingest, "_upsert_one", real_upsert)
        assert run_ingest.main(argv) == 0
        assert parsed == ["b.pdf"]
        assert stored_a() == before
        assert next(a.collection_name for a in client.get_aliases().aliases if a.alias_name == alias) == staging
        parsed.clear()
        assert run_ingest.main(argv[:-1]) == 0
        assert parsed == []
    finally:
        aliases = [a for a in client.get_aliases().aliases if a.alias_name == alias]
        if aliases:
            client.update_collection_aliases([models.DeleteAliasOperation(delete_alias=models.DeleteAlias(alias_name=alias))])
        for collection in client.get_collections().collections:
            if collection.name.startswith(alias + "__gen"):
                client.delete_collection(collection.name)
        client.close()

def _dense_reuse_corpus(root: Path) -> Path:
    """Three text documents of 90 sections each: more chunks than the drift guard samples."""
    root.mkdir()
    for n in (1, 2, 3):
        sections = [f"## Step {n}.{k}\n\nRun job QZR{n}{k:03d} after window {k}. " + "Check the log. " * (k % 23)
                    for k in range(90)]
        (root / f"SITE-REUSE-{n}.md").write_text(f"# Reuse notes {n}\n\n" + "\n\n".join(sections) + "\n")
    return root


def _reuse_lines(err: str) -> list[dict]:
    rows = []
    for line in err.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and str(row.get("action", "")).startswith("dense_reuse"):
            rows.append(row)
    return rows


def test_dense_reuse_report_stores_what_fresh_stores_on_the_pinned_server(qdrant_url, tmp_path, monkeypatch, capsys):
    """On the pinned server, across an extraction-rules change: a --reingest build with
    INGEST_DENSE_REUSE=report stores the same points (ids, payloads, dense and sparse vectors)
    as one with fresh; it logs a passing guard and a hit for every chunk, whose fresh vector
    matches the stored float32 one; a --reingest repair over a live of the same rules logs
    rules_equal and reads no stored vector of live."""
    from concurrent.futures import ThreadPoolExecutor

    from qdrant_client import QdrantClient

    from mainframe_rag.ingest import qdrant_io, rules_version, run_ingest

    monkeypatch.setenv("ALLOW_HASH_MODE", "true")
    monkeypatch.setenv("INGEST_ALIAS_PUBLISH", "true")
    monkeypatch.setattr(run_ingest, "ProcessPoolExecutor", lambda max_workers, mp_context, **_: ThreadPoolExecutor(max_workers=max_workers))
    corpus = _dense_reuse_corpus(tmp_path / "corpus")
    current = rules_version.extraction_rules_version

    def rules(version):
        for module in (run_ingest, qdrant_io):
            monkeypatch.setattr(module, "extraction_rules_version", current if version is None else (lambda: version))

    vector_reads: list[str] = []
    real_retrieve = QdrantClient.retrieve

    def retrieve(self, collection_name, ids, *args, **kwargs):
        if kwargs.get("with_vectors"):
            vector_reads.append(collection_name)
        return real_retrieve(self, collection_name, ids, *args, **kwargs)

    monkeypatch.setattr(QdrantClient, "retrieve", retrieve)
    client = QdrantClient(url=qdrant_url, timeout=30)
    stored, lives, evidence = {}, {}, {}
    try:
        for key in ("fresh", "report"):
            alias = f"sim-reuse-{key}"
            _drop_publish_fixture(qdrant_url, alias)
            progress = tmp_path / key / "inventory.jsonl"
            progress.parent.mkdir()
            monkeypatch.delenv("INGEST_DENSE_REUSE", raising=False)
            rules("0123456789abcdef")
            _ingest(monkeypatch, qdrant_url, alias, corpus, progress)
            lives[key] = next(a.collection_name for a in client.get_aliases().aliases if a.alias_name == alias)
            rules(None)
            monkeypatch.setenv("INGEST_DENSE_REUSE", key)
            capsys.readouterr()
            vector_reads.clear()
            _ingest(monkeypatch, qdrant_url, alias, corpus, progress, extra=("--reingest",))
            built = next(a.collection_name for a in client.get_aliases().aliases if a.alias_name == alias)
            assert built != lives[key]
            stored[key] = _stored(qdrant_url, built)
            lines = _reuse_lines(capsys.readouterr().err)
            if key == "fresh":
                assert lines == [] and lives[key] not in vector_reads
                continue
            chunks = len(stored[key])
            start, *docs, done = lines
            guard = start["guard"]
            assert (start["result"], start["reason"], start["live"]) == ("report", None, lives[key])
            assert (guard["sampled"], guard["admitted"]) == (200, 200)
            assert guard["median"] >= 0.9999 and guard["minimum"] >= 0.9999
            assert sorted(d["doc_id"] for d in docs) == ["SITE-REUSE-1", "SITE-REUSE-2", "SITE-REUSE-3"]
            assert (done["documents"], done["chunks"], done["hits"], done["hit_rate"], done["errors"]) == (
                3, chunks, chunks, 1.0, 0)
            assert done["cosine"]["min"] >= 0.9999
            evidence = {"start": start, "done": done}
        assert chunks > 200 and stored["report"] == stored["fresh"]

        # A live of these rules: a --reingest repair with report names the reason and reads no
        # stored vector of live.
        _drop_publish_fixture(qdrant_url, "sim-reuse-same")
        progress = tmp_path / "same" / "inventory.jsonl"
        progress.parent.mkdir()
        _ingest(monkeypatch, qdrant_url, "sim-reuse-same", corpus, progress)
        live = next(a.collection_name for a in client.get_aliases().aliases if a.alias_name == "sim-reuse-same")
        capsys.readouterr()
        vector_reads.clear()
        _ingest(monkeypatch, qdrant_url, "sim-reuse-same", corpus, progress, extra=("--reingest",))
        lines = _reuse_lines(capsys.readouterr().err)
        assert [(r["result"], r["reason"], r["live"], r["guard"]) for r in lines] == [("fresh", "rules_equal", live, None)]
        assert live not in vector_reads
        # The logged figures, shown with -rP.
        sys.stderr.write(json.dumps({**evidence, "ineligible": lines[0], "live_vector_reads": vector_reads.count(live)}) + "\n")
    finally:
        client.close()
        for key in ("fresh", "report", "same"):
            _drop_publish_fixture(qdrant_url, f"sim-reuse-{key}")



@pytest.mark.parametrize(
    ("operations", "fault"),
    [
        (("repair", "retire", "change"), "before"),
        (("change", "repair", "retire"), "after"),
    ],
)
def test_bounded_publication_trace_on_real_server(
    qdrant_url, tmp_path, monkeypatch, operations, fault
):
    from qdrant_client import QdrantClient

    from tests.helpers_publication_lifecycle import exercise_publication_trace

    _drop_publish_fixture(qdrant_url)
    client = QdrantClient(url=qdrant_url, timeout=30)
    try:
        exercise_publication_trace(
            tmp_path, monkeypatch, client, operations, fault, PUBLISH_ALIAS
        )
    finally:
        client.close()
        _drop_publish_fixture(qdrant_url)


def test_publication_and_disposal_conform_to_the_model_on_real_server(qdrant_url, tmp_path, monkeypatch):
    from qdrant_client import QdrantClient

    from mainframe_rag.ingest import disposal, generations
    from mainframe_rag.ingest.publish import publication_metadata_point_id
    from tests.helpers_publication_lifecycle import exercise_publication_trace
    from tests.specs.conformance import recording

    _drop_publish_fixture(qdrant_url)
    monkeypatch.setenv("QDRANT_URL", qdrant_url)
    client = QdrantClient(url=qdrant_url, timeout=30)
    progress = tmp_path / "trace.jsonl"

    def cli(*argv):
        lines: list[str] = []
        return generations.main(list(argv), out=lines.append), lines

    try:
        with recording(monkeypatch, client, PUBLISH_ALIAS, progress, writers=QdrantClient) as conformance:
            exercise_publication_trace(tmp_path, monkeypatch, client, ("change", "repair", "retire"), "after",
                                       PUBLISH_ALIAS)
            oldest = conformance.storage.names[0] + "__completions"
            (receipt,) = client.retrieve(oldest, [publication_metadata_point_id(oldest)], with_payload=True)
            dispose = ("dispose", "--progress", str(progress), "--build-id", receipt.payload["build_id"])
            rc, lines = cli(*dispose)
            assert rc == 0, lines
            digest = next(line.split()[-1] for line in lines if line.startswith("PLAN DIGEST "))
            execute = (*dispose, "--execute", "--plan-digest", digest, "--readers-stopped",
                       "2026-11-28T10:00:00Z", "--recovery-ref", "CHG-SIM", "--operator", "sim-op")
            real = disposal.step_alias

            def stopped(run):
                real(run)
                raise KeyboardInterrupt  # the process dies after S2

            with monkeypatch.context() as patched:
                patched.setattr(disposal, "step_alias", stopped)
                with pytest.raises(KeyboardInterrupt):
                    cli(*execute)
            for _ in range(2):
                rc, lines = cli(*execute)
                assert rc == 0, lines
        print("\n".join(conformance.trace))
        assert {(s.builds[0].tomb, s.builds[0].data, s.builds[0].audit) for s in conformance.candidates} == {
            ("retired", False, 1)}
    finally:
        client.close()


def test_a_retiring_tombstone_on_the_serving_build_recovers_as_documented_on_real_server(
        qdrant_url, tmp_path, monkeypatch):
    """docs/ingest.md (data disposal): a hand alias move between S1's re-read and the
    tombstone write leaves a retiring tombstone on the serving build; both documented
    recoveries, the tombstone-point delete through the REST API and alias back plus rerun."""
    import json
    import subprocess
    import sys
    import urllib.request

    from qdrant_client import QdrantClient, models

    from mainframe_rag.ingest import generations
    from mainframe_rag.ingest.publish import verify_publication_seal
    from mainframe_rag.ingest.retirement import read_tombstone
    from tests.helpers_publication_lifecycle import exercise_publication_trace
    from tests.test_ingest_disposal import _DOC_TOMBSTONE_ID

    _drop_publish_fixture(qdrant_url)
    monkeypatch.setenv("QDRANT_URL", qdrant_url)
    client = QdrantClient(url=qdrant_url, timeout=30)
    progress = tmp_path / "trace.jsonl"

    def cli(*argv):
        lines: list[str] = []
        return generations.main(list(argv), out=lines.append), lines

    def listed():
        rc, lines = cli("list", "--progress", str(progress), "--format", "json")
        assert rc == 0, lines
        return {r["generation"]["build_id"]: r["generation"] for r in map(json.loads, lines) if "generation" in r}

    def point_alias_at(physical):
        client.update_collection_aliases(change_aliases_operations=[
            models.DeleteAliasOperation(delete_alias=models.DeleteAlias(alias_name=PUBLISH_ALIAS)),
            models.CreateAliasOperation(create_alias=models.CreateAlias(collection_name=physical,
                                                                        alias_name=PUBLISH_ALIAS))])

    def gate_view():
        """The serving gate's build validation on this server; the representation comparison
        it starts from is not under test here and answers compatible for the alias target."""
        import asyncio
        from types import SimpleNamespace

        from mainframe_rag.agent import serving as serving_mod
        from mainframe_rag.ports import AsyncReaderAdapter

        serving = {a.alias_name: a.collection_name for a in client.get_aliases().aliases}[PUBLISH_ALIAS]

        async def representation(*_):
            return serving, "compatible", []

        with monkeypatch.context() as patched:
            patched.setattr(serving_mod, "resolve_representation_generation", representation)
            got = asyncio.run(serving_mod.resolve_published_generation(
                AsyncReaderAdapter(client), SimpleNamespace(qdrant_collection=PUBLISH_ALIAS), "rules"))
        return got.physical, got.servable, getattr(got, "retirement", "unread")

    try:
        exercise_publication_trace(tmp_path, monkeypatch, client, ("change", "repair", "retire"), "after",
                                   PUBLISH_ALIAS)
        live = {a.alias_name: a.collection_name for a in client.get_aliases().aliases}[PUBLISH_ALIAS]
        (target,) = [g for g in listed().values() if g["disposable"]][:1]
        physical, control = target["physical"], target["control"]
        dispose = ("dispose", "--progress", str(progress), "--build-id", target["build_id"])
        real_upsert = QdrantClient.upsert

        def window(*args):  # the move lands after S1's re-read and before the tombstone write
            rc, lines = cli(*dispose)
            assert rc == 0, lines
            digest = next(line.split()[-1] for line in lines if line.startswith("PLAN DIGEST "))

            def upsert(self, collection_name, *a, points, **k):
                if collection_name == control and (points[0].payload or {}).get("state") == "retiring":
                    point_alias_at(physical)
                return real_upsert(self, collection_name, *a, points=points, **k)

            execute = (*dispose, "--execute", "--plan-digest", digest, "--readers-stopped",
                       "2026-11-28T10:00:00Z", "--recovery-ref", "CHG-SIM", "--operator", "sim-op")
            with monkeypatch.context() as patched:
                patched.setattr(QdrantClient, "upsert", upsert)
                rc, lines = cli(*execute)
            assert rc == generations.EXIT_REFUSED and not any(line.startswith("S2 ") for line in lines), lines
            assert listed()[target["build_id"]]["phase"] == "retiring"
            assert client.collection_exists(physical) and read_tombstone(client, control)["state"] == "retiring"
            return execute

        # Kept serving on purpose: served and signalled, then delete the one tombstone point
        # (documented REST call); the next validation serves it with no signal.
        window()
        assert gate_view() == (physical, True, "retiring")
        point = subprocess.run([sys.executable, "-c", _DOC_TOMBSTONE_ID, control], capture_output=True,
                               text=True, check=True).stdout.strip()
        request = urllib.request.Request(f"{qdrant_url}/collections/{control}/points/delete?wait=true",
                                         data=json.dumps({"points": [point]}).encode(), method="POST",
                                         headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=30) as response:
            assert json.load(response)["status"] == "ok"
        after = listed()[target["build_id"]]
        assert after["phase"] == "live" and after["tombstone"] is None and read_tombstone(client, control) is None
        assert verify_publication_seal(client, control, page_size=64)
        assert gate_view() == (physical, True, None)

        # Not meant: alias back to the plan's live build, then the same command converges.
        point_alias_at(live)
        execute = window()
        point_alias_at(live)
        rc, lines = cli(*execute)
        assert rc == 0, lines
        assert listed()[target["build_id"]]["phase"] == "retired" and not client.collection_exists(physical)
    finally:
        client.close()
        _drop_publish_fixture(qdrant_url)
        _drop_publish_fixture(qdrant_url)


def test_document_completion_conforms_to_the_model_on_real_server(qdrant_url, tmp_path, monkeypatch):
    """Traces recorded by tests/specs/completion_conformance.py: an edit and its
    cutover, a crash after the lineage delete and the recovering reruns, then a
    dry run and the ordinary runs that still replace the published revision."""
    from concurrent.futures import ThreadPoolExecutor

    from qdrant_client import QdrantClient

    from mainframe_rag.ingest import run_ingest
    from tests.specs.completion_conformance import recording
    from tests.test_specs_completion_conformance import TRACKED, World, _crash_after, _point

    _drop_publish_fixture(qdrant_url)
    monkeypatch.setenv("QDRANT_URL", qdrant_url)
    # Parse in threads, as the unit lane does, so the recorder sees one process.
    monkeypatch.setattr(run_ingest, "ProcessPoolExecutor",
                        lambda max_workers, mp_context, **_: ThreadPoolExecutor(max_workers=max_workers))
    client = QdrantClient(url=qdrant_url, timeout=30)
    world = World(tmp_path, monkeypatch, client=client, alias=PUBLISH_ALIAS)
    try:
        with recording(monkeypatch, client, PUBLISH_ALIAS, world.progress, world.corpus, TRACKED,
                       writers=QdrantClient) as conformance:
            world.c = conformance
            assert world.run() == 0
            conformance.start()
            world.edit(1)
            assert world.run() == 0
            assert conformance.converged() and world.serving() == {1}
            world.edit(2)
            with monkeypatch.context() as patched:
                _crash_after(patched, *_point(world, "u2"))
                with pytest.raises(KeyboardInterrupt):
                    world.run()
            assert world.run() == 0
            assert conformance.converged() and world.serving() == {2}
            world.edit(3)
            assert world.run("--dry-run") == 0
            assert [world.run(), world.run()] == [0, 0]
            assert conformance.converged() and world.serving() == {3}
        print("\n".join(conformance.trace))
    finally:
        client.close()
        _drop_publish_fixture(qdrant_url)


def test_post_cutover_missing_control_preserves_retry_on_real_server(
    qdrant_url, tmp_path, monkeypatch
):
    from qdrant_client import QdrantClient, models

    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.inventory import load_inventory
    from mainframe_rag.ingest.publish import publish_state_path
    from mainframe_rag.ingest.representation import manifest_point_id
    from tests.helpers_publication_lifecycle import TEXTS, _records, _write_source

    _drop_publish_fixture(qdrant_url)
    client = QdrantClient(url=qdrant_url, timeout=30)
    alias = PUBLISH_ALIAS
    corpus = tmp_path / "finalization-corpus"
    corpus.mkdir()
    progress = tmp_path / "finalization.jsonl"
    monkeypatch.setenv("EMBED_MODE", "hash")
    monkeypatch.setenv("ALLOW_HASH_MODE", "true")
    monkeypatch.setenv("INGEST_ALIAS_PUBLISH", "true")
    monkeypatch.setenv("QDRANT_COLLECTION", alias)
    monkeypatch.setenv("DENSE_DIM", "256")
    monkeypatch.setenv("EMBED_MODEL_REVISION", "")
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: client)

    def run(*extra):
        return run_ingest.main([
            "--src", str(corpus), "--progress", str(progress), "--workers", "1", *extra,
        ])

    def target():
        return next(a.collection_name for a in client.get_aliases().aliases if a.alias_name == alias)

    try:
        for name, text in TEXTS.items():
            _write_source(corpus, name, text)
        assert run() == 0
        old = target()
        from mainframe_rag.ingest.catalog import read_source_catalog
        from mainframe_rag.ingest.publish import verify_build_catalog

        catalog = {e["doc_id"]: e for e in read_source_catalog(client, old + "__completions")}
        assert set(catalog) == set(TEXTS)
        for name, entry in catalog.items():
            assert (entry["pages"], entry["page_labels"], entry["indexed_pages"]) == (
                {"first": 0, "last": 0}, {"first": None, "last": None}, 1)
            stored = client.count(old, count_filter=models.Filter(must=[models.FieldCondition(
                key="doc_id", match=models.MatchValue(value=name))]), exact=True).count
            assert entry["chunk_count"] == stored >= 1
        assert verify_build_catalog(client, old + "__completions") is True
        retained = (_records(client, old), _records(client, old + "__completions"))
        (corpus / "beta.pdf").unlink()
        original_swap = run_ingest.swap_alias_to

        def interrupted(*args, **kwargs):
            original_swap(*args, **kwargs)
            raise RuntimeError("cutover completed before interruption")

        with monkeypatch.context() as patch:
            patch.setattr(run_ingest, "swap_alias_to", interrupted)
            with pytest.raises(RuntimeError, match="cutover completed before interruption"):
                run("--retire-doc", "beta")
        current = target()
        assert current != old
        controls = current + "__completions"
        state = publish_state_path(progress, alias)
        state_bytes, progress_bytes = state.read_bytes(), progress.read_bytes()
        published = (_records(client, current), _records(client, controls))
        manifest = client.retrieve(
            controls, [manifest_point_id(controls)], with_payload=True, with_vectors=True
        )[0]
        client.delete(
            controls, points_selector=models.PointIdsList(points=[manifest.id]), wait=True
        )
        with pytest.raises(RuntimeError, match="predates the representation manifest"):
            run("--retire-doc", "beta")
        assert state.read_bytes() == state_bytes
        assert progress.read_bytes() == progress_bytes
        assert target() == current
        assert _records(client, current) == published[0]

        # Explicit fixture recovery restores exact saved control bytes/vectors.
        # Production never repairs corrupt live controls merely to pass a gate.
        client.upsert(
            controls,
            points=[models.PointStruct(id=manifest.id, payload=manifest.payload, vector=manifest.vector)],
            wait=True,
        )
        assert run("--retire-doc", "beta") == 0
        assert not state.exists()
        assert next(r for r in load_inventory(progress).values() if r.doc_id == "beta").status == "retired"
        for _ in range(2):
            assert run() == 0
            assert target() == current
            assert (_records(client, current), _records(client, controls)) == published
            assert (_records(client, old), _records(client, old + "__completions")) == retained
        assert [
            (payload["doc_id"], payload["text"]) for payload, _ in _records(client, current).values()
        ] == [("alpha", TEXTS["alpha"])]
    finally:
        client.close()
        _drop_publish_fixture(qdrant_url)


def test_corrupt_retirement_record_refuses_before_real_deletion(qdrant_url, tmp_path, monkeypatch):
    from qdrant_client import QdrantClient

    from tests.test_ingest_publish import _exercise_corrupt_retirement_retry

    _drop_publish_fixture(qdrant_url)
    client = QdrantClient(url=qdrant_url, timeout=30)
    try:
        _exercise_corrupt_retirement_retry(tmp_path, monkeypatch, client, PUBLISH_ALIAS)
    finally:
        client.close()
        _drop_publish_fixture(qdrant_url)


@pytest.mark.parametrize("operation", ["change", "repair", "retire"])
def test_inflight_and_warm_http_readers_keep_verified_generation(
    qdrant_url, mock_url, tmp_path, monkeypatch, operation
):
    import asyncio
    from concurrent.futures import ThreadPoolExecutor

    from qdrant_client import QdrantClient, models

    from mainframe_rag.agent import app as app_mod
    from mainframe_rag.agent.serving import ServingGate
    from mainframe_rag.config import Settings
    from mainframe_rag.ingest.qdrant_io import swap_alias_to
    from mainframe_rag.ingest.representation import manifest_point_id
    from tests.helpers_publication_lifecycle import REPLACEMENT, TEXTS, _records, _write_source

    # Model an already-expired prior gate (a previous lifespan's TTL) without sleeps.
    monkeypatch.setattr(app_mod, "serving_gate", ServingGate(0))
    _drop_publish_fixture(qdrant_url)
    monkeypatch.setenv("INGEST_ALIAS_PUBLISH", "true")
    monkeypatch.setenv("ALLOW_HASH_MODE", "true")
    monkeypatch.setenv("EMBED_MODEL_REVISION", "")
    monkeypatch.setenv("DENSE_DIM", "256")
    monkeypatch.setenv("REPRESENTATION_CACHE_TTL_S", "300")
    corpus = tmp_path / "reader-corpus"
    corpus.mkdir()
    for name, text in TEXTS.items():
        _write_source(corpus, name, text)
    progress = tmp_path / "reader-progress.jsonl"
    _ingest(monkeypatch, qdrant_url, PUBLISH_ALIAS, corpus, progress)
    writer = QdrantClient(url=qdrant_url, timeout=30)
    entered, release = threading.Event(), threading.Event()
    seen = []

    def target():
        return next(
            a.collection_name for a in writer.get_aliases().aliases if a.alias_name == PUBLISH_ALIAS
        )

    def texts(response):
        assert response.status_code == 200, response.text
        hits = response.json()["hits"]
        result = {hit["doc_id"]: hit["text"] for hit in hits}
        assert len(hits) == len(result), "one literal chunk per document, no duplicate revisions"
        return result

    try:
        old = target()
        retained = (_records(writer, old), _records(writer, old + "__completions"))
        with _agent(monkeypatch, qdrant_url, mock_url, PUBLISH_ALIAS) as http:
            query = {"query": "reactor cooling channel", "limit": 10}
            assert texts(http.post("/v1/search", json=query)) == TEXTS
            original = app_mod.qdrant.query_batch_points

            async def delayed(collection_name, *args, **kwargs):
                seen.append(collection_name)
                if not entered.is_set():
                    entered.set()
                    assert await asyncio.to_thread(release.wait, 30), "publisher never released reader"
                return await original(collection_name, *args, **kwargs)

            monkeypatch.setattr(app_mod.qdrant, "query_batch_points", delayed)
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(http.post, "/v1/search", json=query)
                try:
                    assert entered.wait(15), "search never reached its real storage query"
                    assert seen == [old]
                    expected = dict(TEXTS)
                    extra = ()
                    if operation == "change":
                        (corpus / "alpha.pdf").unlink()
                        _write_source(corpus, "alpha", REPLACEMENT)
                        expected["alpha"] = REPLACEMENT
                    elif operation == "retire":
                        (corpus / "beta.pdf").unlink()
                        del expected["beta"]
                        extra = ("--retire-doc", "beta")
                    else:
                        extra = ("--reingest",)
                    _ingest(monkeypatch, qdrant_url, PUBLISH_ALIAS, corpus, progress, extra=extra)
                    new = target()
                    assert new != old
                finally:
                    release.set()
                assert texts(future.result(timeout=30)) == TEXTS

            assert texts(http.post("/v1/search", json=query)) == TEXTS
            assert seen[-1] == old, "warm cache must retain its validated binding"
            # Fresh admission must reject successor control loss, without querying it.
            controls = new + "__completions"
            manifest = writer.retrieve(
                controls, [manifest_point_id(controls)], with_payload=True, with_vectors=True
            )[0]
            writer.delete(
                controls, points_selector=models.PointIdsList(points=[manifest.id]), wait=True
            )
            assert http.get("/healthz").status_code == 503
            queries_before_refusal = len(seen)
            assert http.post("/v1/search", json=query).status_code == 503
            assert len(seen) == queries_before_refusal
            writer.upsert(
                controls,
                points=[models.PointStruct(id=manifest.id, payload=manifest.payload, vector=manifest.vector)],
                wait=True,
            )
            assert http.get("/healthz").status_code == 200
            assert texts(http.post("/v1/search", json=query)) == expected
            assert seen[-1] == new

            settings = Settings(_env_file=None, qdrant_collection=PUBLISH_ALIAS)
            swap_alias_to(writer, settings, old, new)
            assert http.get("/healthz").status_code == 200
            assert texts(http.post("/v1/search", json=query)) == TEXTS
            assert seen[-1] == old
            assert PUBLISH_ALIAS not in seen, "storage must receive physical names, never the alias"
            assert (_records(writer, old), _records(writer, old + "__completions")) == retained
    finally:
        release.set()
        writer.close()
        _drop_publish_fixture(qdrant_url)

def test_interrupted_first_build_resumes_on_real_qdrant_only_under_reingest(
    tmp_path, monkeypatch, qdrant_url,
):
    from concurrent.futures import ThreadPoolExecutor

    from qdrant_client import QdrantClient

    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.publish import publish_state_path
    from tests.helpers_publication_lifecycle import TEXTS, _records, _write_source

    _drop_publish_fixture(qdrant_url)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    for name, text in TEXTS.items():
        _write_source(corpus, name, text)
    progress = tmp_path / "progress.jsonl"
    for name, value in (("QDRANT_URL", qdrant_url), ("QDRANT_COLLECTION", PUBLISH_ALIAS),
                        ("ALLOW_HASH_MODE", "true"), ("EMBED_MODE", "hash"), ("DENSE_DIM", "256"),
                        ("EMBED_MODEL_REVISION", ""), ("INGEST_ALIAS_PUBLISH", "true")):
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(run_ingest, "ProcessPoolExecutor",
                        lambda max_workers, mp_context, **_: ThreadPoolExecutor(max_workers=max_workers))
    original_parse, original_upsert = run_ingest._parse_one, run_ingest._upsert_one
    parsed: list[str] = []
    fail = {"beta": True}

    def capture_parse(args):
        parsed.append(Path(args[0]).stem)
        return original_parse(args)

    def interrupted_upsert(doc, *args, **kwargs):
        if fail["beta"] and "beta" in doc.doc_id.lower():
            raise RuntimeError("synthetic connection interruption")
        return original_upsert(doc, *args, **kwargs)

    monkeypatch.setattr(run_ingest, "_parse_one", capture_parse)
    monkeypatch.setattr(run_ingest, "_upsert_one", interrupted_upsert)

    def ingest(*extra):
        previous = run_ingest._worker_qdrant
        if previous is not None:
            previous.close()
        monkeypatch.setattr(run_ingest, "_worker_qdrant", None)
        monkeypatch.setattr(run_ingest, "_worker_embedder", None)
        return run_ingest.main(["--src", str(corpus), "--progress", str(progress), "--workers", "1", *extra])

    client = QdrantClient(url=qdrant_url, timeout=10)

    def aliases():
        return {a.alias_name: a.collection_name for a in client.get_aliases().aliases}

    def stored():
        return {c.name: _records(client, c.name) for c in client.get_collections().collections
                if c.name.startswith(PUBLISH_ALIAS)}

    try:
        assert ingest() == 1
        assert PUBLISH_ALIAS not in aliases()  # A partial corpus is never published.
        staging = json.loads(publish_state_path(progress, PUBLISH_ALIAS).read_text())["staging"]
        def alpha_records():
            return {key: value for key, value in _records(client, staging).items()
                    if "alpha" in str(value[0].get("doc_id", "")).lower()}

        alpha = alpha_records()
        assert alpha
        fail["beta"] = False
        before = stored()
        parsed.clear()
        with pytest.raises(RuntimeError, match="unfinished representation migration"):
            ingest()
        assert parsed == [] and stored() == before and PUBLISH_ALIAS not in aliases()

        assert ingest("--reingest") == 0
        assert parsed == ["beta"]
        assert aliases()[PUBLISH_ALIAS] == staging
        assert alpha_records() == alpha  # The verified checkpoint is reused unchanged.
        parsed.clear()
        assert ingest() == 0
        assert parsed == []  # The next ordinary operation is read-only.
    finally:
        client.close()
        _drop_publish_fixture(qdrant_url)


@pytest.mark.parametrize("boundary", [
    "sidecar", "corpus-clone", "control-clone", "rekey", "pending",
    "invalidated", "deleted", "points", "completion", "inventory", "committed", "removals", "receipt",
    "cutover", "retired-inventory", "cleanup", "writer-lock",
])
def test_publisher_process_death_resumes_same_build(
    tmp_path, monkeypatch, qdrant_url, boundary,
):
    import signal
    import subprocess
    import sys
    import time

    from qdrant_client import QdrantClient

    from mainframe_rag.ingest.publish import publish_state_path
    from tests.helpers_publication_lifecycle import TEXTS, _records, _write_source

    _drop_publish_fixture(qdrant_url)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    wanted = {**TEXTS, "gamma": "The green reactor uses the eastern cooling channel."}
    for name, text in wanted.items():
        _write_source(corpus, name, text)
    progress = tmp_path / "progress.jsonl"
    monkeypatch.setenv("ALLOW_HASH_MODE", "true")
    monkeypatch.setenv("EMBED_MODE", "hash")
    monkeypatch.setenv("DENSE_DIM", "256")
    monkeypatch.setenv("EMBED_MODEL_REVISION", "")
    monkeypatch.setenv("INGEST_ALIAS_PUBLISH", "true")
    _ingest(monkeypatch, qdrant_url, PUBLISH_ALIAS, corpus, progress)
    client = QdrantClient(url=qdrant_url, timeout=10)
    receipt = tmp_path / "boundary.txt"
    child_log = tmp_path / "publisher.log"
    state_path = publish_state_path(progress, PUBLISH_ALIAS)

    def target():
        return next(a.collection_name for a in client.get_aliases().aliases
                    if a.alias_name == PUBLISH_ALIAS)

    def pair(physical):
        return (_records(client, physical), _records(client, physical + "__completions"))

    def collections():
        return {c.name for c in client.get_collections().collections
                if c.name.startswith(PUBLISH_ALIAS)}

    def kill_owned_group(process):
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=10)

    old = target()
    retained = pair(old)
    before_collections = collections()
    retire = boundary in {"removals", "retired-inventory", "cleanup"}
    if retire:
        for name in ("beta", "gamma"):
            (corpus / f"{name}.pdf").unlink()
            del wanted[name]
        extra = ("--retire-doc", "beta", "--retire-doc", "gamma")
    else:
        extra = ("--reingest",)
    if boundary in {"pending", "committed"}:
        monkeypatch.setenv("EMBED_MODEL_REVISION", "rev-2")
    args = ["--src", str(corpus), "--progress", str(progress), "--workers", "1", *extra]
    worker = [sys.executable, "-m", "tests.helpers_ingest_crash_worker",
              "--boundary", "sidecar" if boundary == "writer-lock" else boundary,
              "--receipt", str(receipt)]
    if boundary == "writer-lock":
        worker.append("--hold")
    try:
        # A file, not a PIPE: orphaned pool workers cannot keep communicate open.
        with child_log.open("w") as output:
            process = subprocess.Popen(
                [*worker, "--", *args], cwd=REPO_ROOT, env=_checkout_env(),
                stdout=output, stderr=subprocess.STDOUT, start_new_session=True,
            )
            try:
                if boundary == "writer-lock":
                    deadline = time.monotonic() + 30
                    while not receipt.exists() and process.poll() is None and time.monotonic() < deadline:
                        time.sleep(0.05)
                    assert receipt.exists(), child_log.read_text()
                    assert process.poll() is None
                    saved_state = state_path.read_bytes()
                    saved_inventory = progress.read_bytes()
                    loser_log = tmp_path / "competing-writer.log"
                    loser_args = list(args)
                    loser_args[loser_args.index("--progress") + 1] = str(tmp_path / "other-progress.jsonl")
                    with loser_log.open("w") as loser_output:
                        loser = subprocess.Popen(
                            [sys.executable, "-m", "mainframe_rag.ingest.run_ingest", *loser_args],
                            cwd=REPO_ROOT, env=_checkout_env(), stdout=loser_output,
                            stderr=subprocess.STDOUT, start_new_session=True,
                        )
                        try:
                            assert loser.wait(timeout=30) != 0
                        finally:
                            kill_owned_group(loser)
                    assert "concurrent publishers for the same target are rejected" in loser_log.read_text()
                    assert process.poll() is None
                    assert state_path.read_bytes() == saved_state
                    assert progress.read_bytes() == saved_inventory
                    assert collections() == before_collections
                else:
                    assert process.wait(timeout=60) == 86, child_log.read_text()
                assert receipt.read_text() == ("sidecar" if boundary == "writer-lock" else boundary)
            finally:
                kill_owned_group(process)
        assert pair(old) == retained
        if boundary == "cleanup":
            assert not state_path.exists()
            recorded = target()
        else:
            recorded = json.loads(state_path.read_text())["staging"]
            assert recorded != old
            assert target() == (recorded if boundary in {"cutover", "retired-inventory"} else old)
        if boundary == "retired-inventory":
            retired_rows = [json.loads(line) for line in progress.read_text().splitlines()
                            if json.loads(line).get("status") == "retired"]
            assert len(retired_rows) == 1  # Two removals authorized, only one finalized.
        # A cleaned-up publish takes the next ordinary operation, not a new repair.
        _ingest(monkeypatch, qdrant_url, PUBLISH_ALIAS, corpus, progress,
                extra=() if boundary == "cleanup" else extra)
        assert target() == recorded
        assert not state_path.exists()
        assert pair(old) == retained
        published = pair(recorded)
        by_doc = {}
        for payload, _ in published[0].values():
            by_doc.setdefault(payload["doc_id"], []).append(payload["text"])
        assert by_doc == {name: [text] for name, text in wanted.items()}
        markers = [p for p, _ in published[1].values() if "expected_chunks" in p]
        assert {p["doc_id"] for p in markers} == set(wanted)
        assert all(p["expected_chunks"] == 1 and p["target_collection"] == recorded for p in markers)
        after_collections = collections()
        assert after_collections == before_collections | {recorded, recorded + "__completions"}
        for _ in range(2):
            _ingest(monkeypatch, qdrant_url, PUBLISH_ALIAS, corpus, progress)
            assert target() == recorded
            assert pair(recorded) == published
            assert pair(old) == retained
            assert collections() == after_collections
            assert not state_path.exists()
    finally:
        client.close()
        _drop_publish_fixture(qdrant_url)


def test_full_build_identity_survives_real_sealed_retry(qdrant_url, tmp_path, monkeypatch):
    from qdrant_client import QdrantClient

    from tests.test_ingest_publish import _exercise_build_uuid_recovery

    _drop_publish_fixture(qdrant_url)
    client = QdrantClient(url=qdrant_url, timeout=30)
    try:
        _exercise_build_uuid_recovery(tmp_path, monkeypatch, client, PUBLISH_ALIAS)
    finally:
        client.close()
        _drop_publish_fixture(qdrant_url)


@pytest.mark.parametrize("damage", ["lost-document", "dense", "sparse"])
def test_retained_content_seal_detects_real_stored_content_loss(qdrant_url, tmp_path, monkeypatch, damage):
    from qdrant_client import QdrantClient

    from tests.test_ingest_publish import _exercise_retained_content_seal

    _drop_publish_fixture(qdrant_url)
    client = QdrantClient(url=qdrant_url, timeout=30)
    try:
        _exercise_retained_content_seal(tmp_path, monkeypatch, client, PUBLISH_ALIAS, damage)
    finally:
        client.close()
        _drop_publish_fixture(qdrant_url)


def test_retained_snapshot_disposal_on_real_server(qdrant_url, tmp_path, monkeypatch):
    import time

    from qdrant_client import QdrantClient

    from mainframe_rag.ingest import generations
    from mainframe_rag.ingest.publish import verify_publication_seal
    from tests.helpers_publication_lifecycle import TEXTS, _records, _write_source

    _drop_publish_fixture(qdrant_url)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    for name, text in TEXTS.items():
        _write_source(corpus, name, text)
    progress = tmp_path / "progress.jsonl"
    monkeypatch.setenv("ALLOW_HASH_MODE", "true")
    monkeypatch.setenv("EMBED_MODE", "hash")
    monkeypatch.setenv("DENSE_DIM", "256")
    monkeypatch.setenv("EMBED_MODEL_REVISION", "")
    monkeypatch.setenv("INGEST_ALIAS_PUBLISH", "true")
    client = QdrantClient(url=qdrant_url, timeout=30)

    def target():
        return next(a.collection_name for a in client.get_aliases().aliases if a.alias_name == PUBLISH_ALIAS)

    def snapshots(physical):
        return sorted(s.name for s in client.list_snapshots(physical))

    def collections():
        return {c.name for c in client.get_collections().collections if c.name.startswith(PUBLISH_ALIAS)}

    def cli(*argv):
        lines: list[str] = []
        rc = generations.main(list(argv), out=lines.append)
        return rc, lines

    try:
        physicals = []
        for extra in ("gamma", "delta", None):
            _ingest(monkeypatch, qdrant_url, PUBLISH_ALIAS, corpus, progress)
            physicals.append(target())
            if extra:
                _write_source(corpus, extra, f"The {extra} reactor uses the {extra} cooling channel.")
        p1, p2, p3 = physicals
        assert len(set(physicals)) == 3
        # The swap snapshots only the superseded physical: give live one too, and G1 a
        # second (a distinct name needs a later second) so a mid-run crash is not vacuous.
        client.create_snapshot(p3, wait=True)
        time.sleep(1.2)
        client.create_snapshot(p1, wait=True)
        before = {p: snapshots(p) for p in physicals}
        assert [len(before[p]) for p in physicals] == [2, 1, 1]
        # An operator's pre-change snapshot of G1's control collection
        # (runbook step 1 takes one per collection). It is never disposed.
        control1 = p1 + "__completions"
        client.create_snapshot(control1, wait=True)
        control_before = client.list_snapshots(control1)
        assert len(control_before) == 1 and control_before[0].size > 0
        control_name, control_bytes = control_before[0].name, control_before[0].size

        rc, lines = cli("list", "--progress", str(progress), "--format", "json")
        assert rc == 0
        rows = [json.loads(line) for line in lines]
        listed = {r["generation"]["physical"]: r["generation"] for r in rows if "generation" in r}
        assert set(listed) == set(physicals)
        assert [listed[p]["phase"] for p in physicals] == ["retained", "retained", "live"]
        assert listed[p2]["reasons"] == ["KEEP_N"] and listed[p1]["disposable"]
        assert (listed[p2]["rank"], listed[p1]["rank"]) == (1, 2)
        g1 = listed[p1]["build_id"]
        assert sorted(s["name"] for s in listed[p1]["snapshots"]) == before[p1]
        assert all(s["size_bytes"] > 0 and len(s["checksum"]) == 64 for s in listed[p1]["snapshots"])
        assert listed[p1]["size"]["data_bytes"] is None
        assert listed[p1]["size"]["snapshot_bytes"] == sum(s["size_bytes"] for s in listed[p1]["snapshots"])
        assert rows[-1]["summary"]["peers_complete"] is True
        assert [s["name"] for s in listed[p1]["control_snapshots"]] == [control_name]
        assert control_name not in {s["name"] for s in listed[p1]["snapshots"]}
        assert listed[p1]["size"]["control_snapshot_bytes"] == control_bytes
        rc, text = cli("list", "--progress", str(progress))
        assert rc == 0
        assert [line for line in text if control_name in line] == [(
            f"  CONTROL_SNAPSHOT peer 0 ({generations.endpoint_label(qdrant_url)}) {control1} {control_name} "
            f"{control_bytes} bytes created {control_before[0].creation_time}; "
            "retained (control collection, never disposed)")]

        kept = {p: (_records(client, p), _records(client, p + "__completions")) for p in physicals}
        aliases = {a.alias_name: a.collection_name for a in client.get_aliases().aliases}
        all_collections = collections()

        rc, lines = cli("dispose-snapshots", "--progress", str(progress), "--build-id", listed[p2]["build_id"],
                        "--execute", "--recovery-ref", "CHG-SIM")
        assert rc == generations.EXIT_REFUSED
        rc, lines = cli("dispose-snapshots", "--progress", str(progress), "--build-id", g1)
        assert rc == 0 and any(line.startswith("DRY RUN") for line in lines)
        assert snapshots(p1) == before[p1]
        assert any(line.startswith("  RETAIN ") and control_name in line for line in lines)
        assert not any(line.startswith("  DELETE ") and control_name in line for line in lines)

        receipt = tmp_path / "crash.txt"
        log = tmp_path / "crash.log"
        with log.open("w") as output:
            process = subprocess.Popen(
                [sys.executable, "-m", "tests.helpers_ingest_crash_worker", "generations-crash",
                 "--receipt", str(receipt), "--", "dispose-snapshots", "--progress", str(progress),
                 "--build-id", g1, "--execute", "--recovery-ref", "CHG-SIM"],
                cwd=REPO_ROOT, env=_checkout_env(), stdout=output, stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            assert process.wait(timeout=120) == 86, log.read_text()
        assert receipt.read_text() == "snapshot-delete"
        assert len(snapshots(p1)) == 1  # one deleted, the run died before the next

        rc, lines = cli("dispose-snapshots", "--progress", str(progress), "--build-id", g1,
                        "--execute", "--recovery-ref", "CHG-SIM")
        assert rc == 0, lines
        assert snapshots(p1) == []
        assert snapshots(control1) == [control_name]
        assert lines[-1].startswith("DONE deleted 1 data snapshot(s), ")
        assert (f"verified on all 1 peer(s): 0 data snapshots of the named builds remain; 1 control "
                f"snapshot(s), {control_bytes} bytes, of the named builds remain") in lines[-1]
        assert snapshots(p2) == before[p2] and snapshots(p3) == before[p3]
        assert collections() == all_collections
        assert {a.alias_name: a.collection_name for a in client.get_aliases().aliases} == aliases
        assert {p: (_records(client, p), _records(client, p + "__completions")) for p in physicals} == kept
        assert verify_publication_seal(client, p1 + "__completions")
        assert verify_publication_seal(client, p2 + "__completions")
        rc, lines = cli("dispose-snapshots", "--progress", str(progress), "--build-id", g1,
                        "--execute", "--recovery-ref", "CHG-SIM")
        assert rc == 0 and any("DONE deleted 0" in line for line in lines)
        record = generations.disposal_record_path(progress, PUBLISH_ALIAS).read_text().splitlines()
        # Audit only: the killed run recorded its intent but not the outcome.
        assert [json.loads(line)["event"] for line in record] == [
            "planned", "deleting", "planned", "deleting", "deleted", "done", "planned", "done"]

        # The next ordinary operations: a corpus addition publishes, a steady rerun writes nothing.
        _write_source(corpus, "epsilon", "The epsilon reactor uses the upper cooling channel.")
        _ingest(monkeypatch, qdrant_url, PUBLISH_ALIAS, corpus, progress)
        p4 = target()
        assert p4 not in physicals
        published = (_records(client, p4), _records(client, p4 + "__completions"))
        steady = collections()
        _ingest(monkeypatch, qdrant_url, PUBLISH_ALIAS, corpus, progress)
        assert target() == p4 and collections() == steady
        assert (_records(client, p4), _records(client, p4 + "__completions")) == published
        rc, lines = cli("list", "--progress", str(progress), "--format", "json")
        after = {r["generation"]["physical"]: r["generation"] for r in map(json.loads, lines) if "generation" in r}
        assert after[p1]["snapshots"] == [] and after[p1]["phase"] == "retained"
        assert [s["name"] for s in after[p1]["control_snapshots"]] == [control_name]
        assert after[p3]["phase"] == "retained" and after[p4]["live"]
    finally:
        # A collection delete orphans its snapshot files (v1.19.2): remove them first.
        with suppress(Exception):
            for desc in client.get_collections().collections:
                if desc.name.startswith(PUBLISH_ALIAS):
                    for s in client.list_snapshots(desc.name):
                        client.delete_snapshot(desc.name, s.name, wait=True)
        client.close()
        _drop_publish_fixture(qdrant_url)


def _publish_env(monkeypatch):
    monkeypatch.setenv("ALLOW_HASH_MODE", "true")
    monkeypatch.setenv("EMBED_MODE", "hash")
    monkeypatch.setenv("DENSE_DIM", "256")
    monkeypatch.setenv("EMBED_MODEL_REVISION", "")
    monkeypatch.setenv("INGEST_ALIAS_PUBLISH", "true")


@pytest.mark.parametrize("retired", ["newest-marker", "oldest-marker"])
def test_a_retire_only_publication_ranks_after_its_predecessor(qdrant_url, tmp_path, monkeypatch, retired):
    """A staging clone copies live's markers and a retire-only publication embeds nothing, yet it
    must rank after its predecessor (retained generations rank by newest marker time)."""
    from qdrant_client import QdrantClient

    from mainframe_rag.ingest import generations
    from tests.helpers_publication_lifecycle import TEXTS, _write_source

    _drop_publish_fixture(qdrant_url)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    for name, text in {**TEXTS, "gamma": "The green reactor uses the eastern cooling channel."}.items():
        _write_source(corpus, name, text)
    progress = tmp_path / "progress.jsonl"
    _publish_env(monkeypatch)
    client = QdrantClient(url=qdrant_url, timeout=30)

    def target():
        return next(a.collection_name for a in client.get_aliases().aliases if a.alias_name == PUBLISH_ALIAS)

    def markers(physical):
        points, _ = client.scroll(physical + "__completions", limit=100, with_payload=True)
        return [p.payload for p in points if "expected_chunks" in (p.payload or {})]

    try:
        _ingest(monkeypatch, qdrant_url, PUBLISH_ALIAS, corpus, progress)
        first = target()
        before = markers(first)
        assert len(before) == 3 and len({m["finished_at"] for m in before}) == 3
        ordered = sorted(before, key=lambda m: m["finished_at"])
        doc = (ordered[-1] if retired == "newest-marker" else ordered[0])["doc_id"]
        (corpus / f"{doc}.pdf").unlink()
        _ingest(monkeypatch, qdrant_url, PUBLISH_ALIAS, corpus, progress, extra=("--retire-doc", doc))
        second = target()
        assert second != first
        after = markers(second)
        assert {m["doc_id"] for m in after} == {m["doc_id"] for m in before} - {doc}
        # Every marker of the retire-only generation is its own, written by this publication.
        assert all(m["target_collection"] == second for m in after)
        assert min(m["finished_at"] for m in after) > max(m["finished_at"] for m in before)
        newest_first, _ = generations._marker_summary(client, first + "__completions", 100)
        newest_second, _ = generations._marker_summary(client, second + "__completions", 100)
        assert newest_first == ordered[-1]["finished_at"] and newest_second > newest_first
    finally:
        client.close()
        _drop_publish_fixture(qdrant_url)


def test_data_disposal_lifecycle_on_real_server(qdrant_url, mock_url, tmp_path, monkeypatch, capsys):
    import time

    from qdrant_client import QdrantClient, models

    from mainframe_rag.ingest import build, generations
    from mainframe_rag.ingest.build import build_aliases
    from mainframe_rag.ingest.disposal import data_disposal_record_path as disposal_record
    from mainframe_rag.ingest.publish import (
        publication_metadata_point_id,
        verify_build_catalog,
        verify_publication_seal,
    )
    from mainframe_rag.ingest.retirement import decode_tombstone, tombstone_point_id
    from tests.helpers_publication_lifecycle import TEXTS, _records, _write_source

    _drop_publish_fixture(qdrant_url)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    for name, text in TEXTS.items():
        _write_source(corpus, name, text)
    progress = tmp_path / "progress.jsonl"
    _publish_env(monkeypatch)
    client = QdrantClient(url=qdrant_url, timeout=30)
    stopped = "2026-11-28T10:00:00Z"

    def aliases():
        return {a.alias_name: a.collection_name for a in client.get_aliases().aliases
                if a.alias_name.startswith(PUBLISH_ALIAS)}

    def target():
        return aliases()[PUBLISH_ALIAS]

    def snapshots(physical):
        return sorted(s.name for s in client.list_snapshots(physical))

    def collections():
        return {c.name for c in client.get_collections().collections if c.name.startswith(PUBLISH_ALIAS)}

    def cli(*argv):
        lines: list[str] = []
        rc = generations.main(list(argv), out=lines.append)
        return rc, lines

    def listed():
        rc, lines = cli("list", "--progress", str(progress), "--format", "json")
        assert rc == 0
        return {r["generation"]["physical"]: r["generation"] for r in map(json.loads, lines) if "generation" in r}

    def stored_tombstone(control):
        points = client.retrieve(control, ids=[tombstone_point_id(control)], with_payload=True)
        return points[0].payload if points else None

    unavailable = b'{"code":"evidence_unavailable","message":"the requested evidence is not available"}'
    question = {"query": "amber reactor northern cooling channel"}

    def minted():
        with _agent(monkeypatch, qdrant_url, mock_url, PUBLISH_ALIAS) as http:
            response = http.post("/v1/search", json=question)
            assert response.status_code == 200, response.text
            hit = next(h for h in response.json()["hits"] if "amber" in h["text"])
        assert hit["reference"]
        return hit["reference"], hit["chunk_id"], hit["text"]

    def exact(*references):
        with _agent(monkeypatch, qdrant_url, mock_url, PUBLISH_ALIAS) as http:
            return [http.get(f"/v1/evidence/{reference}") for reference in references]

    def stored_text(physical, chunk_id):
        return client.retrieve(physical, [chunk_id], with_payload=True)[0].payload["text"]

    def killed_after(step, *argv):
        receipt = tmp_path / f"{step}.txt"
        log = tmp_path / f"{step}.log"
        with log.open("w") as output:
            process = subprocess.Popen(
                [sys.executable, "-m", "tests.helpers_ingest_crash_worker", "disposal-crash", "--step", step,
                 "--receipt", str(receipt), "--", *argv],
                cwd=REPO_ROOT, env=_checkout_env(), stdout=output, stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            code = process.wait(timeout=180)
        return code, (receipt.read_text() if receipt.exists() else None), log.read_text()

    try:
        physicals = []
        refs = []
        for extra in ("gamma", "delta", None):
            _ingest(monkeypatch, qdrant_url, PUBLISH_ALIAS, corpus, progress)
            physicals.append(target())
            refs.append(minted())
            if extra:
                _write_source(corpus, extra, f"The {extra} reactor uses the {extra} cooling channel.")
        p1, p2, p3 = physicals
        c1, c2, c3 = (p + "__completions" for p in physicals)
        client.create_snapshot(p3, wait=True)
        time.sleep(1.2)
        client.create_snapshot(p1, wait=True)  # an operator's second snapshot of the old generation
        assert [len(snapshots(p)) for p in physicals] == [2, 1, 1]
        gens = listed()
        g1, g2 = gens[p1]["build_id"], gens[p2]["build_id"]
        data_alias, control_alias = build_aliases(PUBLISH_ALIAS, g1)
        # One reference per build, each naming its own build id; all three read back
        # the text stored in their own generation while G1 and G2 are retained.
        (ref1, chunk1, text1), (ref2, chunk2, text2), (ref3, chunk3, text3) = refs
        assert len({ref1, ref2, ref3}) == 3 and "amber reactor" in text1
        for physical, chunk, text in zip(physicals, (chunk1, chunk2, chunk3), (text1, text2, text3), strict=True):
            assert stored_text(physical, chunk) == text
        assert [(r.status_code, r.json().get("build_id"), r.json().get("text")) for r in exact(ref1, ref2, ref3)] == [
            (200, g1, text1), (200, g2, text2), (200, gens[p3]["build_id"], text3)]

        def others_still_read():
            return [(r.status_code, r.json().get("text")) for r in exact(ref2, ref3)] == [(200, text2), (200, text3)]

        def g1_refused():
            (response,) = exact(ref1)
            return response.status_code == 404 and response.content == unavailable
        # The kept generation's unchanged documents were carried from the build being disposed of.
        carried = [p for p, _ in _records(client, c2).values() if p.get("carried_from")]
        assert carried and {p["carried_from"] for p in carried} == {p1}

        control_before = _records(client, c1)
        kept_before = {n: _records(client, n) for n in (p2, c2, p3, c3)}
        aliases_before = aliases()
        everything = collections()
        untouched = (aliases_before, everything, {p: snapshots(p) for p in physicals})

        def nothing_changed():
            return (aliases(), collections(), {p: snapshots(p) for p in physicals}) == untouched and \
                _records(client, c1) == control_before

        # Dry run: the plan and its digest; nothing changes. The kept build is refused (keep-N).
        dispose = ("dispose", "--progress", str(progress), "--build-id", g1)
        rc, lines = cli(*dispose)
        assert rc == 0 and any(f"kept and verified: {g2}" in line for line in lines), lines
        digest = next(line.split()[-1] for line in lines if line.startswith("PLAN DIGEST "))
        assert sum(line.strip().startswith("DELETE snapshot") for line in lines) == 2
        rc, _ = cli("dispose", "--progress", str(progress), "--build-id", g2)
        assert rc == generations.EXIT_REFUSED and "KEEP_N" in capsys.readouterr().err

        # The documented command, `python -m`: each refusal keeps its own code and exit 4,
        # for the data disposal and for the two earlier commands.
        def module(*argv):
            return subprocess.run([sys.executable, "-m", "mainframe_rag.ingest.generations", *argv],
                                  cwd=REPO_ROOT, env=_checkout_env(), capture_output=True, text=True,
                                  stdin=subprocess.DEVNULL, timeout=180, check=False)

        g3 = gens[p3]["build_id"]
        for argv, code in (
            (("dispose", "--progress", str(progress), "--build-id", g2), "E_NOT_DISPOSABLE: " + g2 + " (KEEP_N)"),
            (("dispose", "--progress", str(progress), "--build-id", g3), "E_NOT_DISPOSABLE: " + g3 + " (LIVE)"),
            (("dispose", "--progress", str(progress), "--build-id", g1, "--execute", "--plan-digest", digest,
              "--readers-stopped", stopped), "E_RECOVERY_REF_REQUIRED"),
            (("dispose", "--progress", str(progress), "--build-id", g1, "--plan-digest", "xyz"), "E_PLAN_DIGEST"),
            (("dispose-snapshots", "--progress", str(progress), "--build-id", g2), "E_NOT_DISPOSABLE: " + g2 + " (KEEP_N)"),
            (("dispose-snapshots", "--progress", str(progress), "--build-id", g3), "E_NOT_DISPOSABLE: " + g3 + " (LIVE)"),
        ):
            refused = module(*argv)
            assert refused.returncode == generations.EXIT_REFUSED, (argv, refused.stderr[-400:])
            assert f"FAIL: {code}" in refused.stderr, (argv, refused.stderr[-400:])
        via_module = module("dispose", "--progress", str(progress), "--build-id", g1)
        assert via_module.returncode == 0 and f"PLAN DIGEST {digest}" in via_module.stdout
        assert module("list", "--progress", str(progress)).returncode == 0
        # Another existing inventory elsewhere is not the alias's own.
        foreign = tmp_path / "elsewhere" / "inventory.jsonl"
        foreign.parent.mkdir()
        foreign.write_text(progress.read_text())
        unbound = module("dispose", "--progress", str(foreign), "--build-id", g1)
        assert unbound.returncode == generations.EXIT_REFUSED and "E_PROGRESS_UNBOUND" in unbound.stderr
        assert [p.name for p in foreign.parent.iterdir()] == ["inventory.jsonl"]
        execute = (*dispose, "--execute", "--plan-digest", digest, "--readers-stopped", stopped,
                   "--recovery-ref", "CHG-SIM", "--operator", "sim-op")
        # The release's own constant allows the execution (the reader refuses tombstoned
        # builds); the refusals above changed nothing.
        assert build.READERS_REFUSE_TOMBSTONED_BUILDS is True
        assert nothing_changed() and stored_tombstone(c1) is None

        # S1, then death: the tombstone is stored, nothing is deleted yet.
        code, at, log = killed_after("step_tombstone", *execute)
        assert (code, at) == (86, "step_tombstone"), log
        assert stored_tombstone(c1)["state"] == "retiring"
        assert aliases() == aliases_before and collections() == everything and len(snapshots(p1)) == 2
        # The retiring window: both immutable aliases resolve and the old text is
        # still stored, yet the agent refuses the retiring build; the others read on.
        assert aliases()[data_alias] == p1 and stored_text(p1, chunk1) == text1
        assert g1_refused() and others_still_read()
        assert listed()[p1]["phase"] == "retiring" and listed()[p2]["rank"] == 1
        with pytest.raises(RuntimeError, match="does not match its seal"):
            verify_publication_seal(client, c1)  # the tombstone is inside the control seal: no rollback point
        # S2, then death: only the data build alias is gone.
        code, at, log = killed_after("step_alias", *execute)
        assert (code, at) == (86, "step_alias"), log
        assert aliases() == {k: v for k, v in aliases_before.items() if k != data_alias}
        assert collections() == everything and len(snapshots(p1)) == 2
        assert stored_text(p1, chunk1) == text1 and g1_refused() and others_still_read()
        # S3, then death: the snapshots are gone, the collection is still there.
        code, at, log = killed_after("step_snapshots", *execute)
        assert (code, at) == (86, "step_snapshots"), log
        assert snapshots(p1) == [] and collections() == everything
        # S4, then death: the collection is gone, the tombstone still says retiring.
        code, at, log = killed_after("step_collection", *execute)
        assert (code, at) == (86, "step_collection"), log
        assert collections() == everything - {p1} and stored_tombstone(c1)["state"] == "retiring"
        assert listed()[p1]["phase"] == "retiring"
        assert g1_refused() and others_still_read()
        # The same command again, as documented (`python -m`, nothing patched), finishes;
        # once more it reports and writes nothing.
        finished = module(*execute)
        assert finished.returncode == 0 and "DONE build" in finished.stdout, finished.stderr[-600:]
        done = _records(client, c1)
        again = module(*execute)
        assert again.returncode == 0 and "ALREADY RETIRED" in again.stdout and _records(client, c1) == done
        # The decided outcome for the disposed build; the kept and the live build read their
        # stored text; search and an answer on the live alias work.
        assert g1_refused() and others_still_read()
        assert minted() == (ref3, chunk3, text3)
        with _agent(monkeypatch, qdrant_url, mock_url, PUBLISH_ALIAS) as http:
            answer = http.post("/v1/answer", json=question)
            assert answer.status_code == 200 and answer.json()["answer"], answer.text

        assert collections() == everything - {p1}
        assert aliases() == {k: v for k, v in aliases_before.items() if k != data_alias}
        assert aliases()[control_alias] == c1 and target() == p3
        after = dict(done)
        payload, _vector = after.pop(tombstone_point_id(c1))
        assert after == control_before  # markers, manifest, receipt, catalog entries: payloads and vectors
        assert decode_tombstone(payload, c1)["state"] == "retired"
        assert (payload["build_id"], payload["data_collection"], payload["plan_digest"]) == (g1, p1, digest)
        assert payload["keep"] == {"n": 1, "kept_build_ids": [g2], "below_keep_override": False}
        assert (payload["readers_stopped_at"], payload["recovery_ref"], payload["operator"]) == (
            stopped, "CHG-SIM", "sim-op")
        assert len(payload["snapshots"]) == 2 and payload["data_points"] == 2
        assert payload["completion"] == {"resumed": True, "readers_stopped_at": stopped, "operator": "sim-op",
                                         "recovery_ref": "CHG-SIM", "kept_unverified": []}
        audit = [json.loads(line)["event"] for line in
                 disposal_record(progress, PUBLISH_ALIAS).read_text().splitlines()]
        assert audit == ["started", "resumed", "resumed", "resumed", "resumed", "retired"]
        assert payload["content_seal"] == control_before[publication_metadata_point_id(c1)][0]["content_seal"]
        assert {n: _records(client, n) for n in (p2, c2, p3, c3)} == kept_before
        assert snapshots(p2) == untouched[2][p2] and snapshots(p3) == untouched[2][p3]
        for control in (c2, c3):  # the kept (carried from the disposed build) and the live generation
            assert verify_publication_seal(client, control) and verify_build_catalog(client, control)
        with pytest.raises(Exception, match="Not found"):
            verify_publication_seal(client, c1)  # a retired build can never pass a seal check: its data is gone
        gens = listed()
        assert gens[p1]["phase"] == "retired" and gens[p1]["tombstone"]["state"] == "retired"
        assert gens[p1]["points"] is None and gens[p1]["snapshots"] == []
        assert gens[p2]["phase"] == "retained" and gens[p3]["live"]
        # The layout preflight and the placement verifier read the stored state and pass.
        env = {**_checkout_env(), "QDRANT_URL": qdrant_url, "QDRANT_COLLECTION": PUBLISH_ALIAS}
        layout = subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts/airgap/legacy_layout.py"), "check", "--collection", PUBLISH_ALIAS],
            env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60, check=False)
        assert layout.returncode == 0 and "LAYOUT ok" in layout.stdout, layout.stderr
        placement = subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts/verify_placement.py"), "--expect-single-node",
             "--peer-url", qdrant_url],
            env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=120, check=False)
        assert placement.returncode == 0, placement.stdout + placement.stderr

        # The next ordinary operations: a corpus addition publishes, a steady rerun writes nothing.
        _write_source(corpus, "epsilon", "The epsilon reactor uses the upper cooling channel.")
        _ingest(monkeypatch, qdrant_url, PUBLISH_ALIAS, corpus, progress)
        p4 = target()
        assert p4 not in physicals
        published = (_records(client, p4), _records(client, p4 + "__completions"))
        steady = collections()
        _ingest(monkeypatch, qdrant_url, PUBLISH_ALIAS, corpus, progress)
        assert target() == p4 and collections() == steady
        assert (_records(client, p4), _records(client, p4 + "__completions")) == published
        assert _records(client, c1) == done
        assert g1_refused() and others_still_read()  # G3 is retained now, G2 still kept
        # Republishing the disposed build's corpus derives its old name: the retired control
        # reserves it, so the build gets a suffixed name and the tombstone is untouched.
        for name in ("gamma", "delta", "epsilon"):
            (corpus / f"{name}.pdf").unlink()
        _ingest(monkeypatch, qdrant_url, PUBLISH_ALIAS, corpus, progress,
                extra=("--retire-doc", "gamma", "--retire-doc", "delta", "--retire-doc", "epsilon"))
        p5 = target()
        assert p5 == p1 + "_1" and p1 not in collections()
        assert _records(client, c1) == done
        assert {p["doc_id"] for p, _ in _records(client, p5).values()} == set(TEXTS)
        gens = listed()
        assert gens[p5]["live"] and gens[p1]["phase"] == "retired" and gens[p4]["phase"] == "retained"
        assert gens[p4]["rank"] == 1 and gens[p3]["rank"] == 2 and gens[p2]["rank"] == 3
        # The republished corpus is a new build under a new name: its own reference reads its
        # own stored text, and the old build id still resolves to nothing.
        ref5, chunk5, text5 = minted()
        assert ref5 != ref1 and chunk5 == chunk1 and text5 == text1 == stored_text(p5, chunk5)
        (republished,) = exact(ref5)
        assert (republished.status_code, republished.json()["build_id"]) == (200, gens[p5]["build_id"])
        assert gens[p5]["build_id"] != g1 and g1_refused()

        # Were the disposed name recreated, the server would list no snapshot of it.
        client.create_collection(p1, vectors_config={"dense": models.VectorParams(size=4, distance=models.Distance.COSINE)})
        try:
            assert client.list_snapshots(p1) == []
            # The old name recreated and its data build alias put back by hand: the tombstone
            # in the kept control still decides, the old reference is never read from it.
            client.update_collection_aliases([models.CreateAliasOperation(
                create_alias=models.CreateAlias(collection_name=p1, alias_name=data_alias))])
            assert aliases()[data_alias] == p1 and g1_refused()
        finally:
            client.update_collection_aliases([models.DeleteAliasOperation(
                delete_alias=models.DeleteAlias(alias_name=data_alias))])
            client.delete_collection(p1)
    finally:
        client.close()
        _drop_publish_fixture(qdrant_url)


# --- Upgrade across an extraction-rules change: two releases, one store ---------------------
# The earlier release (A) and this checkout (B) each run in their own interpreter against one
# Qdrant and one ingest work directory (the inventory and the publish sidecar, as on the
# ingest-work claim). The order is the one airgap:pipeline runs when the rules changed
# (docs/install_and_ops.md "Upgrade across a rules change"): build B's generation while A
# serves, switch, B serves; going back is the alias re-point, then A.

UPGRADE_FROM = "5bdf0ece68d3564f2a94ce62a9db3fb3a1272b60"  # the release at the site before the re-embed
UPGRADE_ALIAS = "sim-upgrade"
UPGRADE_QUERY = "IEA500I operator message"
UPGRADE_PDF_IDS = {"SA22-0000-00", "SA22-7777-01", "widget-guide"}
UPGRADE_TEXT_ID = "ops-notes"
UPGRADE_TEXT_QUERY = "ZQXRUN nightly batch window"
UNAVAILABLE = {"code": "representation_unavailable", "message": "the retrieval generation is not available"}


@pytest.fixture(scope="module")
def earlier_release_tree(tmp_path_factory) -> Path:
    """The earlier release's src/ (git archive of UPGRADE_FROM). The dependency locks of the two
    releases are identical, so both trees run on this interpreter's packages."""
    present = subprocess.run(["git", "-C", str(REPO_ROOT), "cat-file", "-e", f"{UPGRADE_FROM}^{{commit}}"],
                             capture_output=True, check=False)
    if present.returncode != 0:
        pytest.skip(f"release {UPGRADE_FROM[:8]} is not in this clone (git fetch origin {UPGRADE_FROM})")
    root = tmp_path_factory.mktemp("earlier-release")
    archive = subprocess.run(["git", "-C", str(REPO_ROOT), "archive", "--format=tar", UPGRADE_FROM, "src"],
                             capture_output=True, check=True)
    subprocess.run(["tar", "-x", "-C", str(root)], input=archive.stdout, check=True)
    return root


def _tree_env(tree: Path, qdrant_url: str, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in ("QDRANT_API_KEY", "ALLOW_HASH_MODE")}
    env.update(PYTHONPATH=str(tree / "src"), QDRANT_URL=qdrant_url, QDRANT_COLLECTION=UPGRADE_ALIAS,
               EMBED_MODE="hash", INGEST_ALIAS_PUBLISH="true", EMBED_MODEL_REVISION="",
               PYTHONUNBUFFERED="1", ORT_DISABLE_TELEMETRY="1")
    env.update(extra)
    return env


def _tree_rules(tree: Path) -> str:
    out = subprocess.run(
        [sys.executable, "-c", "from mainframe_rag.ingest.rules_version import extraction_rules_version as v; print(v())"],
        env=_tree_env(tree, ""), cwd=tree, capture_output=True, text=True, check=True)
    return out.stdout.strip()


def _tree_ingest(tree: Path, qdrant_url: str, corpus: Path, progress: Path, *extra: str,
                 log: Path, env: dict[str, str] | None = None) -> subprocess.Popen:
    with open(log, "a") as out:
        return subprocess.Popen(
            [sys.executable, "-m", "mainframe_rag.ingest.run_ingest", "--src", str(corpus),
             "--progress", str(progress), "--workers", "1", *extra],
            env=_tree_env(tree, qdrant_url, **(env or {})), cwd=tree, stdout=out, stderr=subprocess.STDOUT)


def _ingest_run(tree, qdrant_url, corpus, progress, *extra, log, env=None) -> tuple[int, list[dict]]:
    """Exit status and the inventory records this run appended."""
    before = progress.read_text().count("\n") if progress.exists() else 0
    proc = _tree_ingest(tree, qdrant_url, corpus, progress, *extra, log=log, env=env)
    rc = proc.wait(timeout=600)
    lines = progress.read_text().splitlines() if progress.exists() else []
    return rc, [json.loads(line) for line in lines[before:] if line.strip()]


def _tree_agent(tree: Path, qdrant_url: str, mock_url: str, log: Path):
    """Start the tree's agent under uvicorn. Returns (url, proc) once /healthz is 200, or
    (None, proc) when the process exited during startup."""
    import time

    port = _free_port()
    env = _tree_env(tree, qdrant_url, ALLOW_HASH_MODE="true", LLM_BASE_URL=f"{mock_url}/v1",
                    LLM_MODEL_REASONING="mock-reasoning", LLM_MAX_MODEL_LEN="32768")
    with open(log, "w") as out:
        proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "mainframe_rag.agent.app:app", "--host", "127.0.0.1",
             "--port", str(port), "--log-level", "warning"],
            env=env, cwd=tree, stdout=out, stderr=subprocess.STDOUT)
    url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return None, proc
        with suppress(httpx2.HTTPError):
            if httpx2.get(f"{url}/healthz", timeout=2.0).status_code == 200:
                return url, proc
        time.sleep(0.3)
    proc.kill()
    raise AssertionError(f"agent from {tree} neither served nor exited: {log.read_text()[-1500:]}")


def _stop(proc: subprocess.Popen | None) -> None:
    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()


def _alias_target(qdrant_url: str) -> str | None:
    aliases = httpx2.get(f"{qdrant_url}/aliases", timeout=10).json()["result"]["aliases"]
    return next((a["collection_name"] for a in aliases if a["alias_name"] == UPGRADE_ALIAS), None)


def _collections(qdrant_url: str) -> set[str]:
    listed = httpx2.get(f"{qdrant_url}/collections", timeout=10).json()["result"]["collections"]
    return {c["name"] for c in listed}


def _stored(qdrant_url: str, physical: str) -> dict[str, tuple]:
    """Every point of a collection: id -> (payload, vectors), as stored."""
    from qdrant_client import QdrantClient

    client = QdrantClient(url=qdrant_url, timeout=30)
    try:
        points, offset = {}, None
        while True:
            page, offset = client.scroll(physical, limit=256, offset=offset, with_payload=True, with_vectors=True)
            for p in page:
                vectors = {k: (v.model_dump() if hasattr(v, "model_dump") else v) for k, v in (p.vector or {}).items()}
                points[str(p.id)] = (json.dumps(p.payload, sort_keys=True),
                                     tuple(sorted((k, json.dumps(v, sort_keys=True)) for k, v in vectors.items())))
            if offset is None:
                return points
    finally:
        client.close()


def _changed(before: dict[str, tuple], after: dict[str, tuple]) -> list[str]:
    """Point ids added, removed, or whose payload or vectors differ (empty when identical)."""
    def what(pid: str) -> str:
        if pid not in after or pid not in before:
            return "removed" if pid not in after else "added"
        if before[pid][0] != after[pid][0]:
            return "payload"
        return "vectors " + ",".join(n for (n, v), (_, w) in zip(before[pid][1], after[pid][1], strict=False) if v != w)

    return [f"{pid}: {what(pid)}" for pid in sorted(set(before) | set(after)) if before.get(pid) != after.get(pid)]


def _doc_points(content: dict[str, tuple]) -> dict[str, set[str]]:
    by_doc: dict[str, set[str]] = {}
    for pid, (payload, _) in content.items():
        doc = json.loads(payload).get("doc_id")
        if doc:
            by_doc.setdefault(doc, set()).add(pid)
    return by_doc


def _refused_at_startup(tree: Path, log: Path) -> bool:
    """The agent's log ends in the lifespan refusal of an unservable generation. Logs withhold
    exception text, so the refusal is named by its raise site in that tree's app.py."""
    app = tree / "src" / "mainframe_rag" / "agent" / "app.py"
    lines = app.read_text().splitlines()
    message = next(i for i, line in enumerate(lines) if "agent refuses a {generation.outcome} collection" in line)
    raise_line = max(i for i in range(message) if "raise RuntimeError(" in lines[i]) + 1
    traces = [json.loads(line)["trace"] for line in log.read_text().splitlines()
              if "rendered traceback withheld" in line]
    return bool(traces) and traces[-1].splitlines()[-1] == f"{app}:lifespan:{raise_line}"


def _search(url: str, query: str = UPGRADE_QUERY) -> httpx2.Response:
    return httpx2.post(f"{url}/v1/search", json={"query": query}, timeout=30)


def _layout_run(qdrant_url: str, *args: str) -> subprocess.CompletedProcess:
    """scripts/airgap/legacy_layout.py, the deploy preflight and the going-back step, as run."""
    return subprocess.run(
        [sys.executable, "-I", str(REPO_ROOT / "scripts" / "airgap" / "legacy_layout.py"), *args,
         "--collection", UPGRADE_ALIAS],
        input="sim-writer-key\n", env={"QDRANT_URL": qdrant_url, "PATH": os.environ.get("PATH", "")},
        capture_output=True, text=True, check=False)


def _layout(qdrant_url: str, *args: str) -> list[str]:
    out = _layout_run(qdrant_url, *args)
    assert out.returncode == 0, out.stdout + out.stderr
    return out.stdout.splitlines()


def _upgrade_corpus(root: Path) -> Path:
    from scripts.make_synthetic_pdf import build, build_plain

    build(root / "SA22-0000-00.pdf")
    build(root / "SA22-7777-01.pdf", doc_id="SA22-7777-01",
          title="Synthetic Initialization and Tuning Reference", message_id="IEB700I")
    build_plain(root / "widget-guide.pdf")
    (root / f"{UPGRADE_TEXT_ID}.md").write_text(
        "# Nightly batch window\n\nThe ZQXRUN job opens the nightly batch window on the rehearsal "
        "system.\nOperators hold ZQXRUN while the window is closed.\n")
    return root


def _volume(work: Path) -> dict[str, bytes]:
    """The ingest-work volume's files (inventory, publish state, record, locks), by name."""
    return {p.name: p.read_bytes() for p in sorted(work.iterdir()) if p.is_file()}


def test_upgrade_across_a_rules_change_serves_until_the_switch_and_goes_back(
    qdrant_url, mock_url, earlier_release_tree, tmp_path
):
    import time

    earlier, later = earlier_release_tree, REPO_ROOT
    rules_a, rules_b = _tree_rules(earlier), _tree_rules(later)
    assert rules_a != rules_b, "the rehearsal needs two releases whose extraction rules differ"
    _drop_publish_fixture(qdrant_url, UPGRADE_ALIAS)
    corpus = _upgrade_corpus(tmp_path / "corpus")
    work = tmp_path / "ingest-work"  # one inventory and sidecar directory for both releases
    work.mkdir()
    progress = work / "inventory.jsonl"
    logs = tmp_path / "logs"
    logs.mkdir()
    agents: list[subprocess.Popen] = []
    try:
        # 1. A publishes and answers.
        rc, records = _ingest_run(earlier, qdrant_url, corpus, progress, log=logs / "a-ingest.log")
        assert rc == 0, (logs / "a-ingest.log").read_text()[-2000:]
        gen_a = _alias_target(qdrant_url)
        assert gen_a is not None
        a_data, a_control = _stored(qdrant_url, gen_a), _stored(qdrant_url, gen_a + "__completions")
        assert set(_doc_points(a_data)) == UPGRADE_PDF_IDS, "the earlier release takes PDFs only"
        assert _layout(qdrant_url, "check", "--rules", rules_a)[-1] == "LAYOUT ok"
        url_a, proc = _tree_agent(earlier, qdrant_url, mock_url, logs / "a-agent.log")
        agents.append(proc)
        assert url_a is not None, (logs / "a-agent.log").read_text()[-2000:]
        first = _search(url_a)
        assert first.status_code == 200 and first.json()["hits"]
        first_docs = [hit["doc_id"] for hit in first.json()["hits"]]

        # The deploy preflight of B names the change and the generation to go back to.
        check = _layout(qdrant_url, "check", "--rules", rules_b)
        assert check[-2:] == [f"LIVE {gen_a} {rules_a}", "LAYOUT rules_changed"]

        # 2. B's ordinary ingest refuses before any write: no copy of A, nothing on ingest-work.
        names, volume = _collections(qdrant_url), _volume(work)
        rc, records = _ingest_run(later, qdrant_url, corpus, progress, log=logs / "b-ordinary.log")
        assert rc != 0, "an ordinary ingest across a rules change must refuse"
        assert "extraction-rules mismatch" in (logs / "b-ordinary.log").read_text()
        assert not any(r.get("status") == "upserted" for r in records)
        assert _alias_target(qdrant_url) == gen_a
        assert _collections(qdrant_url) == names and _volume(work) == volume
        assert not _changed(a_data, _stored(qdrant_url, gen_a))
        assert not _changed(a_control, _stored(qdrant_url, gen_a + "__completions"))
        # A's own ordinary ingest still runs afterwards: steady over its generation.
        rc, records = _ingest_run(earlier, qdrant_url, corpus, progress, log=logs / "a-after-refusal.log")
        assert rc == 0, (logs / "a-after-refusal.log").read_text()[-2000:]
        assert not any(r.get("status") == "upserted" for r in records)
        assert _alias_target(qdrant_url) == gen_a and _collections(qdrant_url) == names
        assert not _changed(a_data, _stored(qdrant_url, gen_a))

        # 5a. B's agent refuses A's generation at startup, before the switch.
        url_b, proc = _tree_agent(later, qdrant_url, mock_url, logs / "b-agent-early.log")
        agents.append(proc)
        assert url_b is None and proc.returncode != 0
        assert _refused_at_startup(later, logs / "b-agent-early.log")

        # 3. B's re-ingest runs while A is polled: every poll answers until the switch.
        polls: list[tuple[float, int, str | None]] = []
        build = _tree_ingest(later, qdrant_url, corpus, progress, "--reingest", log=logs / "b-reingest.log")
        while build.poll() is None:
            status = _search(url_a).status_code
            polls.append((time.monotonic(), status, _alias_target(qdrant_url)))  # alias read after the answer
            time.sleep(0.2)
        assert build.returncode == 0, (logs / "b-reingest.log").read_text()[-2000:]
        gen_b = _alias_target(qdrant_url)
        assert gen_b not in (None, gen_a)
        before = [status for _, status, alias in polls if alias == gen_a]
        assert before and set(before) == {200}, f"A stopped answering before the switch: {polls}"

        # 4. After the switch A gives its fixed 503; its generation and contract are intact.
        switched = next((at for at, _, alias in polls if alias == gen_b), time.monotonic())
        deadline = time.monotonic() + 20
        while (answer := _search(url_a)).status_code == 200 and time.monotonic() < deadline:
            time.sleep(0.2)
        assert answer.status_code == 503 and answer.json() == UNAVAILABLE
        print(f"\n[upgrade] A answered {len(before)} polls during the build; first 503 "
              f"{time.monotonic() - switched:.1f}s after the switch was seen")
        assert not _changed(a_data, _stored(qdrant_url, gen_a))
        assert not _changed(a_control, _stored(qdrant_url, gen_a + "__completions"))
        assert _layout(qdrant_url, "check", "--rules", rules_b)[-1] == "LAYOUT ok"

        # 5b. B serves its generation: the same PDF documents and chunk ids, and the text document.
        b_data = _stored(qdrant_url, gen_b)
        b_docs = _doc_points(b_data)
        assert set(b_docs) == UPGRADE_PDF_IDS | {UPGRADE_TEXT_ID}
        a_docs = _doc_points(a_data)
        for doc in UPGRADE_PDF_IDS:
            assert b_docs[doc] == a_docs[doc], f"{doc}: chunk ids changed across the re-embed"
        text_chunks = [json.loads(b_data[pid][0]) for pid in b_docs[UPGRADE_TEXT_ID]]
        assert any("ZQXRUN" in chunk.get("text", "") for chunk in text_chunks)
        url_b, proc = _tree_agent(later, qdrant_url, mock_url, logs / "b-agent.log")
        agents.append(proc)
        assert url_b is not None, (logs / "b-agent.log").read_text()[-2000:]
        assert httpx2.get(f"{url_b}/healthz", timeout=10).json()["representation"] == "compatible"
        assert _search(url_b).status_code == 200
        found = _search(url_b, UPGRADE_TEXT_QUERY).json()["hits"]
        assert UPGRADE_TEXT_ID in {hit["doc_id"] for hit in found}
        b_control = _stored(qdrant_url, gen_b + "__completions")

        # 6. Going back. The wrong order first: A's agent refuses B's generation.
        _stop(agents[0])
        url_a, proc = _tree_agent(earlier, qdrant_url, mock_url, logs / "a-agent-wrong-order.log")
        agents.append(proc)
        assert url_a is None and proc.returncode != 0
        assert _refused_at_startup(earlier, logs / "a-agent-wrong-order.log")
        # The re-point (the written step), then A: it answers as in step 1, and B is kept.
        assert _layout(qdrant_url, "rollback", "--to", gen_a)[-1] == (
            f"STATE re-pointed: alias {UPGRADE_ALIAS} -> {gen_a} (was {gen_b}, kept)")
        assert _alias_target(qdrant_url) == gen_a
        deadline = time.monotonic() + 20
        while (answer := _search(url_b)).status_code == 200 and time.monotonic() < deadline:
            time.sleep(0.2)
        assert answer.status_code == 503 and answer.json() == UNAVAILABLE, "B kept serving after going back"
        url_a, proc = _tree_agent(earlier, qdrant_url, mock_url, logs / "a-agent-back.log")
        agents.append(proc)
        assert url_a is not None, (logs / "a-agent-back.log").read_text()[-2000:]
        again = _search(url_a)
        assert again.status_code == 200
        assert [hit["doc_id"] for hit in again.json()["hits"]] == first_docs
        assert not _changed(a_data, _stored(qdrant_url, gen_a))
        assert not _changed(b_data, _stored(qdrant_url, gen_b))
        assert not _changed(b_control, _stored(qdrant_url, gen_b + "__completions"))

        # 7. The next ordinary operations after going back. The inventory's latest records are
        # B's (other rules), so A's ordinary ingest refuses its live-generation verification:
        # it writes nothing, the alias stays, and A keeps answering (docs/install_and_ops.md
        # "Upgrade across a rules change", going back).
        rc, records = _ingest_run(earlier, qdrant_url, corpus, progress, log=logs / "a-after-back.log")
        assert rc != 0 and records == [], (logs / "a-after-back.log").read_text()[-2000:]
        assert "fails verification for" in (logs / "a-after-back.log").read_text()
        assert _alias_target(qdrant_url) == gen_a
        assert not _changed(a_data, _stored(qdrant_url, gen_a))
        assert _search(url_a).status_code == 200
        # B's ordinary ingest while A is live again is refused before any write, so the
        # forward re-point below leaves B's next run nothing to trip on.
        names, volume = _collections(qdrant_url), _volume(work)
        rc, records = _ingest_run(later, qdrant_url, corpus, progress, log=logs / "b-while-back.log")
        assert rc != 0 and "extraction-rules mismatch" in (logs / "b-while-back.log").read_text()
        assert _collections(qdrant_url) == names and _volume(work) == volume
        assert _layout(qdrant_url, "rollback", "--to", gen_b)[-1].startswith(
            f"STATE re-pointed: alias {UPGRADE_ALIAS} -> {gen_b}")
        names = _collections(qdrant_url)
        rc, records = _ingest_run(later, qdrant_url, corpus, progress, log=logs / "b-after.log")
        assert rc == 0, (logs / "b-after.log").read_text()[-2000:]
        assert not any(r.get("status") == "upserted" for r in records), records
        assert _alias_target(qdrant_url) == gen_b
        assert not _changed(b_data, _stored(qdrant_url, gen_b))
        assert _collections(qdrant_url) == names, "an ordinary run after the re-point allocates nothing"
    finally:
        for proc in agents:
            _stop(proc)
        _drop_publish_fixture(qdrant_url, UPGRADE_ALIAS)


def _logged_action(log: Path, action: str) -> dict:
    """The last JSON log record of one ingest action (its fields, as logged)."""
    found = []
    for line in log.read_text().splitlines():
        with suppress(ValueError):
            record = json.loads(line)
            if isinstance(record, dict) and record.get("action") == action:
                found.append(record)
    assert found, f"no {action} record in {log}: {log.read_text()[-1500:]}"
    return found[-1]


def test_a_held_re_embed_switches_in_a_short_step_and_a_failed_deploy_goes_back(
    qdrant_url, mock_url, earlier_release_tree, tmp_path
):
    """The two-step form (INGEST_HOLD_BEFORE_SWITCH): the long build stops before the switch,
    the operator's later short step switches, and a deploy that then fails is undone by the
    written way back."""
    import time

    earlier, later = earlier_release_tree, REPO_ROOT
    _drop_publish_fixture(qdrant_url, UPGRADE_ALIAS)
    corpus = _upgrade_corpus(tmp_path / "corpus")
    work = tmp_path / "ingest-work"
    work.mkdir()
    progress = work / "inventory.jsonl"
    logs = tmp_path / "logs"
    logs.mkdir()
    hold = {"INGEST_HOLD_BEFORE_SWITCH": "true"}
    agents: list[subprocess.Popen] = []
    try:
        rc, _ = _ingest_run(earlier, qdrant_url, corpus, progress, log=logs / "a-ingest.log")
        assert rc == 0, (logs / "a-ingest.log").read_text()[-2000:]
        gen_a = _alias_target(qdrant_url)
        assert gen_a is not None
        a_data, a_control = _stored(qdrant_url, gen_a), _stored(qdrant_url, gen_a + "__completions")
        url_a, proc = _tree_agent(earlier, qdrant_url, mock_url, logs / "a-agent.log")
        agents.append(proc)
        assert url_a is not None, (logs / "a-agent.log").read_text()[-2000:]
        first_docs = [hit["doc_id"] for hit in _search(url_a).json()["hits"]]
        assert first_docs

        def a_unchanged() -> None:
            assert _alias_target(qdrant_url) == gen_a
            assert not _changed(a_data, _stored(qdrant_url, gen_a))
            assert not _changed(a_control, _stored(qdrant_url, gen_a + "__completions"))

        # 1. The held build: A answers throughout and afterwards; nothing that serves moves.
        started = time.monotonic()
        polls: list[int] = []
        build = _tree_ingest(later, qdrant_url, corpus, progress, "--reingest", log=logs / "b-held.log", env=hold)
        while build.poll() is None:
            polls.append(_search(url_a).status_code)
            time.sleep(0.2)
        held_s = time.monotonic() - started
        assert build.returncode == 0, (logs / "b-held.log").read_text()[-2000:]
        held = _logged_action(logs / "b-held.log", "publish_held")
        candidate = held["staging"]
        assert held["live"] == gen_a and candidate != gen_a
        assert set(polls) <= {200}, f"A stopped answering during the held build: {polls}"
        a_unchanged()
        after_hold = _search(url_a)
        assert after_hold.status_code == 200
        assert [hit["doc_id"] for hit in after_hold.json()["hits"]] == first_docs
        c_data, c_control = _stored(qdrant_url, candidate), _stored(qdrant_url, candidate + "__completions")
        c_docs = _doc_points(c_data)
        assert set(c_docs) == UPGRADE_PDF_IDS | {UPGRADE_TEXT_ID}, "the held build is the whole new generation"
        assert any(json.loads(c_control[pid][0]).get("record_type") == "publication-metadata" for pid in c_control), (
            "the held build is sealed")
        names = _collections(qdrant_url)
        # The going-back step refuses the held build: it never served, and the short step's final
        # check and A's safety snapshot have not happened.
        refused = _layout_run(qdrant_url, "rollback", "--to", candidate)
        assert refused.returncode != 0 and "E_REPOINT_NOT_PUBLISHED" in refused.stderr, refused.stdout + refused.stderr
        a_unchanged()

        # 2. A second held run embeds nothing and changes nothing.
        rc, records = _ingest_run(later, qdrant_url, corpus, progress, "--reingest", log=logs / "b-held-2.log", env=hold)
        assert rc == 0, (logs / "b-held-2.log").read_text()[-2000:]
        assert not any(r.get("status") == "upserted" for r in records), records
        assert _logged_action(logs / "b-held-2.log", "publish_held")["staging"] == candidate
        assert not _changed(c_data, _stored(qdrant_url, candidate))
        assert not _changed(c_control, _stored(qdrant_url, candidate + "__completions"))
        a_unchanged()

        # 3. During the hold, A's ordinary ingest refuses the recorded build of other inputs.
        rc, records = _ingest_run(earlier, qdrant_url, corpus, progress, log=logs / "a-during-hold.log")
        assert rc != 0 and records == [], (logs / "a-during-hold.log").read_text()[-2000:]
        a_unchanged()

        # 4. The corpus changes between the held build and the short step: refused, never
        # half-published; the same bytes back, and the short step goes on.
        late = corpus / "late-notes.md"
        late.write_text("# Late note\n\nAdded while the build was held.\n")
        rc, records = _ingest_run(later, qdrant_url, corpus, progress, "--reingest", log=logs / "b-changed.log")
        assert rc != 0 and not any(r.get("status") == "upserted" for r in records)
        assert "for different inputs" in (logs / "b-changed.log").read_text()
        a_unchanged()
        assert not _changed(c_data, _stored(qdrant_url, candidate))
        assert _collections(qdrant_url) == names
        late.unlink()

        # 5. The short step: embeds nothing, switches to exactly the content that was held.
        started = time.monotonic()
        rc, records = _ingest_run(later, qdrant_url, corpus, progress, "--reingest", log=logs / "b-switch.log")
        short_s = time.monotonic() - started
        assert rc == 0, (logs / "b-switch.log").read_text()[-2000:]
        assert not any(r.get("status") == "upserted" for r in records), records
        assert _alias_target(qdrant_url) == candidate
        assert not _changed(c_data, _stored(qdrant_url, candidate))
        assert not _changed(a_data, _stored(qdrant_url, gen_a))
        print(f"\n[upgrade, two steps] held build {held_s:.1f}s ({len(polls)} polls, all answered); "
              f"short step {short_s:.1f}s, no document embedded")

        # 5b. Killed between the switch and the deploy, the same command again (INGEST_REINGEST is
        # still set): it finishes, embedding, building and allocating nothing, however often.
        switched_names = _collections(qdrant_url)
        for attempt in range(2):
            rc, records = _ingest_run(later, qdrant_url, corpus, progress, "--reingest",
                                      log=logs / f"b-rerun-after-switch-{attempt}.log")
            assert rc == 0, (logs / f"b-rerun-after-switch-{attempt}.log").read_text()[-2000:]
            assert not any(r.get("status") == "upserted" for r in records), records
            assert _alias_target(qdrant_url) == candidate
            assert _collections(qdrant_url) == switched_names
            assert not _changed(c_data, _stored(qdrant_url, candidate))

        # 6. B's deploy fails (no agent of B starts): A's pods, still running, give the fixed 503.
        deadline = time.monotonic() + 20
        while (answer := _search(url_a)).status_code == 200 and time.monotonic() < deadline:
            time.sleep(0.2)
        assert answer.status_code == 503 and answer.json() == UNAVAILABLE
        # The written way back: the re-point, and A's running pods answer again as before.
        assert _layout(qdrant_url, "rollback", "--to", gen_a)[-1] == (
            f"STATE re-pointed: alias {UPGRADE_ALIAS} -> {gen_a} (was {candidate}, kept)")
        deadline = time.monotonic() + 20
        while (answer := _search(url_a)).status_code != 200 and time.monotonic() < deadline:
            time.sleep(0.2)
        assert answer.status_code == 200, "A did not answer again after the re-point"
        assert [hit["doc_id"] for hit in answer.json()["hits"]] == first_docs
        a_unchanged()
        assert not _changed(c_data, _stored(qdrant_url, candidate))

        # 7. Retrying the upgrade after going back: re-point forward to the kept new generation
        # (nothing embedded), and B's agent (its deploy) serves it.
        assert _layout(qdrant_url, "rollback", "--to", candidate)[-1] == (
            f"STATE re-pointed: alias {UPGRADE_ALIAS} -> {candidate} (was {gen_a}, kept)")
        url_b, proc = _tree_agent(later, qdrant_url, mock_url, logs / "b-agent-retry.log")
        agents.append(proc)
        assert url_b is not None, (logs / "b-agent-retry.log").read_text()[-2000:]
        assert UPGRADE_TEXT_ID in {hit["doc_id"] for hit in _search(url_b, UPGRADE_TEXT_QUERY).json()["hits"]}

        # 8. The next ordinary operation after the finished upgrade: one added document is the
        # only one embedded, and B answers from it.
        (corpus / "late-notes.md").write_text("# Late note\n\nThe QWVLATE window follows ZQXRUN.\n")
        rc, records = _ingest_run(later, qdrant_url, corpus, progress, log=logs / "b-add-one.log")
        assert rc == 0, (logs / "b-add-one.log").read_text()[-2000:]
        assert [r["doc_id"] for r in records if r.get("status") == "upserted"] == ["late-notes"], records
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if "late-notes" in {hit["doc_id"] for hit in _search(url_b, "QWVLATE window").json()["hits"]}:
                break
            time.sleep(0.3)
        else:
            raise AssertionError("B did not answer from the added document")
        assert not _changed(a_data, _stored(qdrant_url, gen_a))
    finally:
        for proc in agents:
            _stop(proc)
        _drop_publish_fixture(qdrant_url, UPGRADE_ALIAS)


def _form(qdrant_url: str, physical: str) -> str | None:
    """The dense quantization the server reports for a generation, read as ingest reads it."""
    from qdrant_client import QdrantClient

    from mainframe_rag.ingest.qdrant_io import dense_quantization_form

    client = QdrantClient(url=qdrant_url, timeout=30)
    try:
        return dense_quantization_form(client, physical)
    finally:
        client.close()


def _logged(log: Path, action: str) -> list[dict]:
    found = []
    for line in log.read_text().splitlines():
        with suppress(ValueError):
            record = json.loads(line)
            if isinstance(record, dict) and record.get("action") == action:
                found.append({k: v for k, v in record.items() if k not in ("ts", "level", "logger")})
    return found


def test_an_upgrade_with_the_dense_quantization_key_set_builds_once_and_a_key_change_only_carries(
    qdrant_url, mock_url, earlier_release_tree, tmp_path
):
    """DENSE_QUANTIZATION=turboquant_bits4 set before a held upgrade: the one re-embed builds the
    candidate 4-bit. The key changed back before the short step: the short step switches to the
    4-bit candidate, embedding nothing, and says so. With INGEST_REINGEST still set, each later
    key change builds the key's form by clone and carry (4-bit to INT8, then INT8 to 4-bit),
    embedding nothing; the ordinary run after it is steady, and B answers from the 4-bit
    generation (docs/ingest.md, "What a publish run builds")."""
    earlier, later = earlier_release_tree, REPO_ROOT
    _drop_publish_fixture(qdrant_url, UPGRADE_ALIAS)
    corpus = _upgrade_corpus(tmp_path / "corpus")
    work = tmp_path / "ingest-work"
    work.mkdir()
    progress = work / "inventory.jsonl"
    logs = tmp_path / "logs"
    logs.mkdir()
    bits4, int8 = {"DENSE_QUANTIZATION": "turboquant_bits4"}, {"DENSE_QUANTIZATION": "scalar_int8"}
    agents: list[subprocess.Popen] = []
    try:
        rc, _ = _ingest_run(earlier, qdrant_url, corpus, progress, log=logs / "a-ingest.log")
        assert rc == 0, (logs / "a-ingest.log").read_text()[-2000:]
        gen_a = _alias_target(qdrant_url)
        assert gen_a is not None and _form(qdrant_url, gen_a) == "scalar_int8"
        a_data = _stored(qdrant_url, gen_a)
        docs = len(UPGRADE_PDF_IDS) + 1

        # 1. The held re-embed with the key set: one build, its candidate 4-bit; A untouched.
        rc, records = _ingest_run(later, qdrant_url, corpus, progress, "--reingest", log=logs / "b-held.log",
                                  env={**bits4, "INGEST_HOLD_BEFORE_SWITCH": "true"})
        assert rc == 0, (logs / "b-held.log").read_text()[-2000:]
        assert len([r for r in records if r.get("status") == "upserted"]) == docs
        candidate = _logged_action(logs / "b-held.log", "publish_held")["staging"]
        assert _alias_target(qdrant_url) == gen_a and not _changed(a_data, _stored(qdrant_url, gen_a))
        assert _form(qdrant_url, candidate) == "turboquant_bits4"
        assert _logged(logs / "b-held.log", "dense_quantization")[-1] == {
            "action": "dense_quantization", "alias": UPGRADE_ALIAS, "candidate": candidate,
            "form": "turboquant_bits4", "selected": "turboquant_bits4"}
        c_data = _stored(qdrant_url, candidate)

        # 2. The key changed before the short step: the switch goes to the 4-bit candidate, says so
        # before switching, and embeds nothing.
        rc, records = _ingest_run(later, qdrant_url, corpus, progress, "--reingest", log=logs / "b-switch.log",
                                  env=int8)
        assert rc == 0, (logs / "b-switch.log").read_text()[-2000:]
        assert not any(r.get("status") == "upserted" for r in records), records
        assert _alias_target(qdrant_url) == candidate and not _changed(c_data, _stored(qdrant_url, candidate))
        assert {"action": "dense_quantization", "alias": UPGRADE_ALIAS, "candidate": candidate,
                "form": "turboquant_bits4", "selected": "scalar_int8"} in _logged(logs / "b-switch.log", "dense_quantization")

        # 3. INGEST_REINGEST still set; each key change builds by clone and carry, nothing embedded.
        served = candidate
        for step, (env, form) in enumerate(((int8, "scalar_int8"), (bits4, "turboquant_bits4"))):
            log = logs / f"b-key-{step}.log"
            rc, records = _ingest_run(later, qdrant_url, corpus, progress, "--reingest", log=log, env=env)
            assert rc == 0, log.read_text()[-2000:]
            assert not any(r.get("status") == "upserted" for r in records), records
            built = _alias_target(qdrant_url)
            assert built not in (gen_a, served) and _form(qdrant_url, built) == form
            assert _logged_action(log, "done")["carried"] == docs, log.read_text()[-2000:]
            assert _doc_points(_stored(qdrant_url, built)) == _doc_points(c_data)
            served = built

        # 4. The ordinary run with the key unchanged: steady; B answers from the 4-bit generation.
        names = _collections(qdrant_url)
        rc, records = _ingest_run(later, qdrant_url, corpus, progress, log=logs / "b-ordinary.log", env=bits4)
        assert rc == 0, (logs / "b-ordinary.log").read_text()[-2000:]
        assert not any(r.get("status") == "upserted" for r in records), records
        assert _alias_target(qdrant_url) == served and _collections(qdrant_url) == names
        url_b, proc = _tree_agent(later, qdrant_url, mock_url, logs / "b-agent.log")
        agents.append(proc)
        assert url_b is not None, (logs / "b-agent.log").read_text()[-2000:]
        assert UPGRADE_TEXT_ID in {hit["doc_id"] for hit in _search(url_b, UPGRADE_TEXT_QUERY).json()["hits"]}
        assert not _changed(a_data, _stored(qdrant_url, gen_a))
    finally:
        for proc in agents:
            _stop(proc)
        _drop_publish_fixture(qdrant_url, UPGRADE_ALIAS)


def test_name_sweep_finds_every_whole_name_through_the_phrase_index_on_the_pinned_server(qdrant_url):
    """Premise of the name sweep (docs/retrieval.md section 7d), which local mode cannot show:
    on the pinned server, with the full-text phrase index ingest builds, the sweep returns
    exactly the chunks written out below for each name: ASCII case folded, national
    characters, a name in parentheses or apostrophes, a Hebrew prefix written onto the name
    (found through its own phrase) and one joined by a hyphen. A name with a Hebrew letter
    written after it is the named not-found class: the server's word tokenizer joins them.
    A subset answer fails, and so does a server that does return the joined suffix (the
    coverage line would then name a class that does not exist). The collection config reads
    `present`."""
    import asyncio

    from qdrant_client import AsyncQdrantClient, QdrantClient, models

    from mainframe_rag.agent.where_used import phrase_index_state
    from mainframe_rag.ingest.qdrant_io import collection_vector_configs, ensure_payload_indexes
    from mainframe_rag.retrieve.name_sweep import SweepLimits, sweep

    texts = {
        1: "//IN       DD DSN=PROD.PAY.MASTER,DISP=SHR",
        2: "Restore prod.pay.master from the weekly backup.",
        3: "//OLD      DD DSN=PROD.PAY.MASTER.OLD,DISP=SHR",
        4: "//SYM      DD DSN=&HLQ..PAY.MASTER,DISP=SHR",
        5: "//S1       EXEC PGM=IEFBR14\n//* IEFBR14 ALLOCATES PROD.PAY.MASTER(+1)",
        6: "//S2       EXEC PGM=XIEFBR14,PARM='IEFBR14X'",
        7: "//PROCS    JCLLIB ORDER=(SYS1.PROCLIB,SYS2.PROCLIB)",
        8: "//NAT      DD DSN=PAY#01.A$B.C@D(MEMBER1),DISP=SHR",
        9: "//S3       EXEC PGM=HPGM01,PARM='HPGM01 PROD.PAY.MASTER'",
        10: "MOUNT FILESYSTEM('OMVS.PAY.ZFS001') TYPE(ZFS)",
        11: "קראו את בPROD.PAY.MASTER בבוקר",
        12: "ה-SYS1.PROCLIB מכיל את הנהלים",
        13: "גיבוי PROD.PAY.MASTERים ישנים",
        14: "בIEFBR14 מוקצה הקובץ",
    }
    expected = {
        "PROD.PAY.MASTER": {1, 2, 5, 9, 11},
        "IEFBR14": {5, 14},
        "SYS1.PROCLIB": {7, 12},
        "PROCLIB": {7, 12},
        "PAY#01.A$B.C@D": {8},
        "HPGM01": {9},
        "OMVS.PAY.ZFS001": {10},
    }
    collection = f"sim-namesweep-{uuid.uuid4().hex[:8]}"
    client = QdrantClient(url=qdrant_url, timeout=30)
    try:
        vectors_config, sparse_config = collection_vector_configs(4)
        client.create_collection(collection, vectors_config=vectors_config,
                                 sparse_vectors_config=sparse_config, on_disk_payload=True)
        ensure_payload_indexes(client, collection, text_phrase=True)
        client.upsert(collection, wait=True, points=[
            models.PointStruct(id=n, vector={"dense": [0.1, 0.2, 0.3, 0.4]}, payload={
                "text": text, "doc_id": f"SITE-D{n % 3}", "heading_path": f"M{n}",
                "page_start": 0, "page_end": 0, "chunk_type": "narrative"})
            for n, text in texts.items()
        ])

        async def run():
            reader = AsyncQdrantClient(url=qdrant_url, timeout=30)
            try:
                state = await phrase_index_state(reader, collection)
                found = {name: await sweep(reader, collection, name, SweepLimits(100, 10, 30.0),
                                           prefixes=("ב", "ה"))
                         for name in expected}
            finally:
                await reader.close()
            return state, found

        state, found = asyncio.run(run())
        assert state == "present"
        for name, result in found.items():
            assert result.cut == "none", name
            assert {int(m.chunk_id) for g in result.groups for m in g.matches} == expected[name], name
    finally:
        client.delete_collection(collection)
