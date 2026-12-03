"""End-to-end simulation tier (marker: ``integration``, run via ``sh scripts/tools/run-task.sh qa:sim``).

Real PDFs -> real ingest into a real Qdrant server (docker, the images.txt
pin) -> agent endpoints over the real app. The model is the only stand-in:
scripts/mock_vllm.py serves deterministic embeddings and a deterministic
reasoning chat over real loopback HTTP, and retrieval runs hash or vLLM-shaped
embed paths exactly as configured. No retrieval/LLM code is monkeypatched.

Skips cleanly when docker (or the pinned image) is unavailable, so the
required pytest gate stays hermetic: plain `pytest` deselects this module via
`-m 'not integration'` (pyproject addopts). Corpus is generated at runtime;
no PDFs ever reach git.
"""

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
from tests import test_colab_production
from tests.test_load_tier import _spawn_agent, _stop_agent

pytestmark = pytest.mark.integration
original_inputs = test_colab_production.original_inputs
model_server = native_probes.model_server

REPO_ROOT = Path(__file__).resolve().parents[1]


def _checkout_env() -> dict[str, str]:
    """Child-process environment that runs this checkout's code: pytest's
    sys.path fix (conftest) does not reach a spawned `python -m`, which would
    otherwise import whatever an editable install in a shared venv names."""
    return {**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")}


MOCK_DIM = 32  # must equal the DENSE_DIM the vLLM-shaped variant declares

MOCK_SPEC = importlib.util.spec_from_file_location(
    "mock_vllm_sim", REPO_ROOT / "scripts" / "mock_vllm.py"
)


@pytest.fixture(scope="session")
def qdrant_url():
    """QDRANT_SIM_URL wins (a running server, e.g. `sh scripts/tools/run-task.sh local:qdrant:up`);
    otherwise run the pinned image on an ephemeral loopback port. Lifecycle
    lives in scripts/qdrant_sim.py (shared with the benchmark harness)."""
    from scripts.qdrant_sim import QdrantSimError, start_simulator

    try:
        sim = start_simulator(REPO_ROOT, os.environ.get("QDRANT_SIM_URL"))
    except QdrantSimError as exc:
        pytest.skip(str(exc))
    yield sim.url
    sim.stop()


@pytest.fixture(scope="session", autouse=True)
def _clean_sim_collections(qdrant_url):
    """Sessions must be independent on a warm server: stale points from an
    earlier run (fresh PDF timestamps change every sha) would otherwise be
    deleted-and-reupserted mid-tier, perturbing score ordering."""
    httpx2.delete(f"{qdrant_url}/collections/sim-hash", timeout=10.0)
    for alias in (PUBLISH_ALIAS, SERVED_ALIAS, VLLM_ALIAS, CAPPED_ALIAS, CAPPED_REF_ALIAS):
        _drop_publish_fixture(qdrant_url, alias)
    yield


PUBLISH_ALIAS = "sim-publish"
# Served corpora are published: the agent refuses an unbound generation, so
# anything it serves goes through real alias publication, never the builder
# seam (tests/helpers_builder.py).
SERVED_ALIAS = "sim-served"
VLLM_ALIAS = "sim-vllm"
CAPPED_ALIAS = "sim-capped"
CAPPED_REF_ALIAS = "sim-uncut-ref"  # not a "sim-capped" prefix: the fixture drop is by prefix


def _drop_publish_fixture(qdrant_url: str, alias: str = PUBLISH_ALIAS) -> None:
    """Remove an alias-publish fixture's state (alias + every generation and
    its completions) so a warm server cannot certify a stale live generation."""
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
    """Serve a fresh mock_vllm module instance; knobs are its MOCK_* settings,
    read at import, so each instance keeps its own."""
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
    """The model stand-in: deterministic embeddings + chat over real HTTP."""
    with _serve_mock() as url:
        yield url


@pytest.fixture(scope="session")
def capped_mock_url():
    """The model stand-in behind a stand-in for the site gateway's backend
    cut (issue #1406): an embed request with more than 2 inputs answers 504."""
    with _serve_mock(MOCK_EMBED_MAX_INPUTS="2") as url:
        yield url


@pytest.fixture(scope="session")
def corpus(tmp_path_factory) -> Path:
    from scripts.make_synthetic_pdf import build, build_plain

    root = tmp_path_factory.mktemp("sim-corpus")
    build(root / "SA22-0000-00.pdf")
    # Distinct message_id + title: identical bodies would tie in RRF and flip
    # top-1 between runs (review round 1 blocker).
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
        # A fresh published corpus per call: inventories are per-test, and
        # publication certifies a warm alias only against its own inventory.
        _drop_publish_fixture(qdrant_url, collection)
        monkeypatch.setenv("INGEST_ALIAS_PUBLISH", "true")
    monkeypatch.setenv("QDRANT_URL", qdrant_url)
    monkeypatch.setenv("QDRANT_COLLECTION", collection)
    monkeypatch.setenv("EMBED_MODE", embed)
    # Every real run publishes (in-place ingest retired, #360). Tests that
    # exercise publication select it explicitly; the rest (shared corpora
    # re-ingested with fresh inventories, migration and restore pins) build
    # their named collection through the production builder on the real
    # server (tests/helpers_builder.py).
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
    # Cached parent-side globals from a previous variant must not leak in.
    # Close the previous client before dropping it — resetting the global
    # alone would leak its httpx pool on every ingest.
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
    # The window this lane ran at before #1274 raised the default.
    monkeypatch.setenv("LLM_MAX_MODEL_LEN", "32768")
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
    # Each helper invocation models a fresh agent process. Lifespan preserves
    # an injected gate, so a prior TestClient's configured TTL must not leak.
    # Scope this patch to the client lifetime and restore any caller-owned gate.
    with monkeypatch.context() as agent_context:
        agent_context.setattr(app_mod, "serving_gate", None)
        with TestClient(app_mod.app) as client:
            yield client


_MESSAGE_CITE = (
    "SA22-0000-00 Synthetic Operating System Reference, "
    "Chapter 2 Operator messages > IEA500I, p. 1-6"
)


def test_pinned_qdrant_outlives_the_agent_pool_keepalive(qdrant_url):
    """#1128: measure, on the wire, when the pinned server closes an idle
    keep-alive connection. The agent pool's expiry must stay clear below it,
    and the documented server timeout must still match the pin."""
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


def test_fresh_binding_then_native_publication_and_next_ingest_on_real_server(
        qdrant_url, original_inputs, tmp_path, monkeypatch):
    """Logical storage boundary only: original fixtures and deterministic HTTP embeddings."""
    from qdrant_client import QdrantClient, models

    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.serve import colab_production as production
    from tests import test_colab_production as fixtures

    config, profile, arguments, _ = original_inputs
    logical = "sim-colab-fresh-" + uuid.uuid4().hex
    legacy = logical + "-legacy1024"
    arguments["settings"] = arguments["settings"].model_copy(update={
        "qdrant_collection": logical, "bm25_cache_dir": _bm25_cache_dir(), "ingest_alias_publish": True})
    fixtures._complete(original_inputs)
    (Path(config["data_state"]) / production.LEDGER_FILENAME).unlink()
    proof = {"namespace": config["namespace"], "claim_uid": "fixture-claim", "pv_uid": "fixture-pv",
             "storage_path": "/qdrant/storage"}
    # A separate instance of the existing deterministic HTTP model boundary.
    with monkeypatch.context() as patch:
        patch.setenv("MOCK_DIM", "4096")
        mod = importlib.util.module_from_spec(MOCK_SPEC)
        MOCK_SPEC.loader.exec_module(mod)
    server = mod.ThreadingHTTPServer(("127.0.0.1", 0), mod.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    client = QdrantClient(url=qdrant_url, timeout=10)
    try:
        client.create_collection(legacy, vectors_config={"dense": models.VectorParams(size=1024, distance=models.Distance.COSINE)})
        client.upsert(legacy, points=[models.PointStruct(id=1, vector={"dense": [1.0] + [0.0] * 1023},
                                                        payload={"text": "Original preserved legacy fixture."})], wait=True)

        def read(path, body):
            response = httpx2.request("GET" if body is None else "POST", qdrant_url + path, json=body, timeout=5)
            response.raise_for_status()
            return response.json()

        initialized = production.initialize_fresh_binding(
            config, profile, collection=logical, storage_proof=proof,
            census_producer={"development_sha": "6" * 40, "source_sha256": "7" * 64},
            read_qdrant=read, recheck_producer=lambda: None, **arguments)
        assert initialized["acceptance_certified"] is False
        state = tmp_path / "ordinary-after-initialization"
        state.mkdir(mode=0o700)
        prepared = production.prepare_production(config, profile, state=state,
            census_producer={"development_sha": "6" * 40, "source_sha256": "7" * 64}, **arguments)
        progress = Path(production.verify_retained_target(prepared, proof))
        for name, value in prepared.environment.items():
            monkeypatch.setenv(name, value)
        for name in prepared.unset_environment:
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("QDRANT_URL", qdrant_url)
        monkeypatch.setenv("EMBED_BASE_URL", f"http://127.0.0.1:{server.server_address[1]}/v1")
        previous = run_ingest._worker_qdrant
        if previous is not None:
            previous.close()
        monkeypatch.setattr(run_ingest, "_worker_qdrant", None)
        monkeypatch.setattr(run_ingest, "_worker_embedder", None)
        argv = ["--src", config["corpus"], "--progress", str(progress), "--workers", "1"]
        assert run_ingest.main(argv) == 0
        points, offset = client.scroll(logical, limit=10, with_payload=True, with_vectors=True)
        assert offset is None and len(points) == 2
        assert {point.payload["text"] for point in points} == {"Original alpha fixture.", "Original beta fixture."}
        assert all(len(point.vector["dense"]) == 4096 for point in points)
        hit = client.query_points(logical, query=points[0].vector["dense"], using="dense", limit=1, with_payload=True)
        assert hit.points[0].payload["text"] == points[0].payload["text"]
        before = {point.id: point.payload for point in points}
        # Ordinary steady-state operation reuses the same ledger/progress/build.
        assert run_ingest.main(argv) == 0
        after, _ = client.scroll(logical, limit=10, with_payload=True)
        assert {point.id: point.payload for point in after} == before
        assert client.retrieve(legacy, ids=[1], with_payload=True)[0].payload == {
            "text": "Original preserved legacy fixture."}
    finally:
        server.shutdown()
        server.server_close()
        aliases = [models.DeleteAliasOperation(delete_alias=models.DeleteAlias(alias_name=row.alias_name))
                   for row in client.get_aliases().aliases if row.alias_name.startswith(logical)]
        if aliases:
            client.update_collection_aliases(aliases)
        for row in client.get_collections().collections:
            if row.name.startswith(logical):
                client.delete_collection(row.name)
        client.close()


def test_ingest_real_server_and_resume(qdrant_url, corpus, tmp_path, monkeypatch):
    """The builder recovers a lost inventory through the Qdrant-level sha
    skip (a fresh inventory against a warm collection does no new work)."""
    records = _ingest(monkeypatch, qdrant_url, "sim-hash", corpus, tmp_path / "inv.jsonl")
    assert [r["status"] for r in records] == ["upserted"] * 3
    assert all(r["chunks"] > 0 for r in records)
    assert sorted(r["doc_id"] for r in records) == ["SA22-0000-00", "SA22-7777-01", "widget-guide"]

    # Resume: fresh inventory, warm Qdrant -> qdrant-level sha skip, no new work.
    resume = _ingest(monkeypatch, qdrant_url, "sim-hash", corpus, tmp_path / "inv2.jsonl")
    assert [r["status"] for r in resume] == ["skipped"] * 3


def test_alias_publish_rekeys_manifest_across_clone(qdrant_url, corpus, tmp_path, monkeypatch):
    """Issue #391 F5 against the real server: a second publish (changed
    corpus -> new staging generation) clones live's points AND completion
    markers, then must re-key the manifest with the real retrieve projection
    (`retrieve` defaults to `with_vectors=False`). Before the fix the re-key
    silently failed, the inner preflight read the inherited data as legacy,
    and publication aborted; the permissive in-memory fakes hid it."""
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

    # A new document changes the corpus fingerprint -> a distinct staging
    # generation, so the second publish must clone + re-key live metadata.
    build(
        local / "SA22-8888-02.pdf",
        doc_id="SA22-8888-02",
        title="Synthetic Data Set Utility Reference",
        message_id="IEC900I",
    )
    second = _ingest(monkeypatch, qdrant_url, PUBLISH_ALIAS, local, progress)
    # The progress file is append-only: the second run's records are the tail.
    second_records = second[len(first) :]
    # Issue #1372 contract change: the three unchanged documents are
    # carried from live into the cloned staging, with no parse and no
    # inventory record, so only the new document upserts. Before the F5 fix
    # this run aborted instead — the un-rekeyed manifest read as legacy
    # during the inner preflight.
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
    """Issue #1372 on the real server with the vLLM-shaped embed path: after
    a corpus addition, only the new document is embedded. The second run's
    endpoint returns different vectors under the same declared model and
    revision (the URL is outside the contract), so a re-embedded old document
    would show. Old documents keep the retained old physical's exact ids,
    payloads and vectors; the catalog lists every revision; the seal
    verifies; the next run is already live; a further addition carries from a
    carried generation; --reingest re-embeds everything."""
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


@pytest.mark.parametrize("dim", [32, 1024, 4096])
def test_points_api_clone_reads_vectors_back_bit_identical(qdrant_url, dim):
    """Issue #1372 premise for the carry seal guard: a COSINE vector that the
    points API reads back and re-upserts (`clone_collection`) must read back
    bit-identical, chained over two clones, so a clone's content seal under
    the source build's binding equals the source's own. Proven for the pinned
    image on this host's CPU; Qdrant normalises on insert, so a last-bit
    difference would show here as a digest mismatch."""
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
    """Real-server semantics for the physical-target misconfiguration: a
    real Qdrant drops a collection's aliases with it, so "migrating" the
    serving physical as a legacy layout would leave the logical alias with
    nothing to serve. The run must refuse, leave the serving generation and
    its points intact, and the next ordinary publication must succeed."""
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
    """Issue #391 F2/F3/F4 against the real server: a revision-only change
    derives a distinct staging generation, re-embeds there, and swaps only
    after the contract commits; the old physical keeps its points AND its
    rev-A manifest, and the agent (real serving gate) serves the alias
    target's own contract before, during the migrated state, and after an
    operator alias rollback."""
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

        # Issue #391 F3/F4: the real serving gate resolves the alias to the
        # migrated physical, validates ITS metadata, and serves.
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
    """Issue #391 current packet, real clone/alias semantics: a forced
    same-contract rebuild (--reingest) publishes a suffixed repair
    generation, keeps the old physical and its manifest byte-identical, and
    swaps the alias only after verification; the next ordinary run is
    steady state (no new collection)."""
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

        # Next ordinary run WITHOUT --reingest: live is steady state, the
        # run verifies read-only and allocates no new collection.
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
    """Issue #391 current packet, real storage semantics: the commit-time
    membership proof reads real scroll projections; an unmarked old-rules
    point blocks the migration commit, the contract stays pending, and the
    point survives the refusal. A complete walk afterward commits (rev-B)."""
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
    """Pre-revision data is unsupported (no legacy bridge): on a real server a
    point without `source_rev` under a walked doc_id refuses the ordinary
    re-run before cutover. The point survives byte-for-byte and the alias
    does not move."""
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
        # The filter scopes to doc 1 only (doc 2 carries IEB700I) — every hit
        # must come from it. Do not pin top-1 across equal-text chunks; pin
        # the scoping, the presence of the message chunk, and determinism.
        assert all(h["cite"].startswith("SA22-0000-00 ") for h in hits)
        assert _MESSAGE_CITE in {h["cite"] for h in hits}
        assert "IEA500I" in hits[0]["message_ids"]

        again = client.post("/v1/search", json={"query": "IEA500I operator message"}).json()
        # request_id is per-request by design; the result set must be identical.
        assert again["query_kind"] == body["query_kind"]
        assert again["hits"] == body["hits"], (
            "retrieval must be deterministic for a fixed corpus+query"
        )

        # doc_id filter scopes to the second document.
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
        # request_id is per-request by design; answer/citations/script must be identical.
        stable = {k: v for k, v in body.items() if k != "request_id"}
        stable_again = {k: v for k, v in again.items() if k != "request_id"}
        assert stable_again == stable, "the answer path must be deterministic end to end"


def test_ops_cli_real_agent_round_trip_and_recovery(
    qdrant_url, model_server, corpus, tmp_path, tmp_path_factory, monkeypatch
):
    """The shipped CLI consumes actual FastAPI output, including after cancellation."""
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

        # /v1/search keeps the query cap; /v1/answer answers long input (#1192).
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
    """The eval harness (scripts/eval_retrieval.py) scores the real pipeline:
    identifier queries must be perfect on the synthetic corpus (filters
    guarantee them); the nl query must reach its doc within recall@5
    (membership, never top-1 across equal-text chunks). Baseline checking
    must produce zero regressions."""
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

    # Same collection, a different attested embedding revision: the agent
    # would refuse it, so the run still yields trend numbers but reports the
    # representation as not servable (gates and baselines refuse it).
    import os

    revision = os.environ.get("EMBED_MODEL_REVISION", "")
    monkeypatch.setenv("EMBED_MODEL_REVISION", revision + "-other")
    mismatched = evaluate(golden, load_settings())
    assert mismatched["n"] == 3
    assert mismatched["representation"]["servable"] is False
    assert mismatched["representation"]["outcome"] != "compatible"
    monkeypatch.setenv("EMBED_MODEL_REVISION", revision)

    # Baseline roundtrip & check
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
        # Doc 2 carries IEB700I, so the message_ids filter scopes to doc 1.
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
    """Every stored point of the alias's live generation: chunk text -> dense vector."""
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
    """Issue #1406: behind a gateway that cuts any embed request over 2
    inputs, one request per document (the pre-#1406 shape) fails ingest,
    while EMBED_REQUEST_MAX_INPUTS=2 ingests every document. The stored
    chunks and dense vectors equal an unbounded run's against the uncut
    endpoint: request splitting changes nothing that is stored."""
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
    """Issue #1379: at the production 4096 dimensions one 1000-point scan page
    is about 52 MB of upsert JSON, over the pinned server's default 32 MiB
    request limit, so the staging clone was rejected. With default settings
    (scan page 1000, default copy request budget) the clone of more than one
    page completes, and the copy holds exactly the source's ids, vectors and
    payloads."""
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


def test_361_inplace_snapshot_restore_keeps_coexisting_revisions(qdrant_url, tmp_path, monkeypatch):
    """Issue #361 closure against the real server: two same-stem editions
    ingested as separate corpora (the joint walk still aborts — unit-tested)
    coexist under one printed doc_id; a snapshot restores the generation
    after the collection is lost, with both revisions, server-side
    product/version scoping, and completion re-verification intact."""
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
        # One stem, different bytes: the issue's overwrite pair.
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

        # Snapshot (the 361B runbook step 1), then lose the collection.
        snap = snapshot_collection(client, collection)
        assert snap
        dl = httpx2.get(f"{qdrant_url}/collections/{collection}/snapshots/{snap}", timeout=120.0)
        assert dl.status_code == 200 and len(dl.content) > 0
        client.delete_collection(collection)
        assert client.collection_exists(collection) is False

        # Operator rollback: restore the snapshot, then re-verify.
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
    """R-REV (issue #391): explicit retirement of revision A on a real Qdrant
    server preserves sibling revision B across publication cutover."""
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
        # Clean existing test collections/aliases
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

        # Replace doc_a with Revision 2
        make_pdf(a_pdf, doc_id="doc_a", title="Doc A Revision 2 (New Content)")
        progress_2 = tmp_path / "inv2.jsonl"
        # Copy inv1 forward so prior inventory contains rev_1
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

        # Check aliases on real server
        active_alias = next(
            (a.collection_name for a in client.get_aliases().aliases if a.alias_name == alias),
            None,
        )
        assert active_alias is not None

        # Verify live collection contains doc_a@rev_2 and doc_b, but NOT doc_a@rev_1
        settings = Settings(
            _env_file=None,
            qdrant_url=qdrant_url,
            qdrant_collection=active_alias,
            embed_mode="hash",
            allow_hash_mode=True,
        )
        revs_live = stored_doc_revisions(client, settings, "doc_a")
        assert revs_live == {rev_2}

        # Check completions collection
        completions_name = completion_collection_for(active_alias)
        pts, _ = client.scroll(
            completions_name,
            scroll_filter=models.Filter(
                must=[models.FieldCondition(key="doc_id", match=models.MatchValue(value="doc_a"))]
            ),
        )
        stored_comp_revs = {(p.payload or {}).get("source_rev") for p in pts}
        assert stored_comp_revs == {rev_2}

        # Subsequent ordinary run on real server: steady state recognizes rev_2 without re-embedding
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
    """An interrupted migration keeps actual completed payloads/vectors on retry."""
    from concurrent.futures import ThreadPoolExecutor

    from qdrant_client import QdrantClient, models
    from scripts.make_synthetic_pdf import build

    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.publish import publish_state_path

    alias = "sim-resume-forced"
    monkeypatch.setenv("ALLOW_HASH_MODE", "true")
    monkeypatch.setenv("INGEST_ALIAS_PUBLISH", "true")
    monkeypatch.setenv("INGEST_UPSERT_STREAMS", "1")
    monkeypatch.setattr(run_ingest, "ProcessPoolExecutor", lambda max_workers, mp_context: ThreadPoolExecutor(max_workers=max_workers))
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
    """Same literal oracle as the unit traces, with actual clone/alias storage."""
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
    """#1211 phase 2 on the pinned server: the bounded publication trace (an
    interrupted cutover, the operator's rollback and roll-forward), then the
    disposal of the oldest build stopped after S2 and rerun twice, recorded
    by tests/specs/conformance.py: every stored state is one the model allows."""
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
        _drop_publish_fixture(qdrant_url)


def test_document_completion_conforms_to_the_model_on_real_server(qdrant_url, tmp_path, monkeypatch):
    """The per-document completion traces on the pinned server, recorded by
    tests/specs/completion_conformance.py: an edit and its cutover, a crash
    after the lineage delete and the reruns that recover, then a dry run and
    the refusals that follow (the model's pinned violation)."""
    from concurrent.futures import ThreadPoolExecutor

    from qdrant_client import QdrantClient

    from mainframe_rag.ingest import run_ingest
    from tests.specs.completion_conformance import recording
    from tests.test_specs_completion_conformance import TRACKED, World, _crash_after, _point

    _drop_publish_fixture(qdrant_url)
    monkeypatch.setenv("QDRANT_URL", qdrant_url)
    # Parse in threads, as the unit lane does, so the recorder sees one process.
    monkeypatch.setattr(run_ingest, "ProcessPoolExecutor",
                        lambda max_workers, mp_context: ThreadPoolExecutor(max_workers=max_workers))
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
            assert [world.run(), world.run()] == ["refused: residue"] * 2
            assert conformance.stuck() and world.serving() == {2}
        print("\n".join(conformance.trace))
    finally:
        client.close()
        _drop_publish_fixture(qdrant_url)


def test_post_cutover_missing_control_preserves_retry_on_real_server(
    qdrant_url, tmp_path, monkeypatch
):
    """Invalid live controls must not consume an interrupted retirement's recovery state."""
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
        # Source catalog (#827) through the real client: one sealed entry per
        # one-page source, bound by the receipt, chunk counts from the store.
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
    """An actual delayed SDK query remains bound across publication and rollback."""
    import asyncio
    from concurrent.futures import ThreadPoolExecutor

    from qdrant_client import QdrantClient, models

    from mainframe_rag.agent import app as app_mod
    from mainframe_rag.agent.serving import ServingGate
    from mainframe_rag.config import Settings
    from mainframe_rag.ingest.qdrant_io import swap_alias_to
    from mainframe_rag.ingest.representation import manifest_point_id
    from tests.helpers_publication_lifecycle import REPLACEMENT, TEXTS, _records, _write_source

    # A previous in-process app lifespan may have a different configured TTL.
    # Model an already-expired prior gate deterministically, without sleeps.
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
    """Issue #737 on the real server: no live generation, a failed first build,
    a refused ordinary retry, then the explicit --reingest resume."""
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
                        lambda max_workers, mp_context: ThreadPoolExecutor(max_workers=max_workers))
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
    """Real publisher death, including partial retirement and live lock ownership."""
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
    """#1373 PR 1 on the pinned server: three published generations, list them
    with snapshot sizes, delete the oldest retained generation's snapshots,
    kill the process after the first delete, rerun, then prove that live and
    kept snapshots, every collection and control record are unchanged and
    that an ordinary ingest and publication still succeed."""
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
        # #1408: an operator's pre-change snapshot of G1's control collection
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
    """#1373 review N7 on the pinned server. The keep guard orders retained
    generations by their newest completion-marker time. A staging clone
    copies live's markers verbatim and a retire-only publication embeds
    nothing, so it must be shown that such a publication still ranks after
    its predecessor: also when the retired document held the predecessor's
    newest marker (an inversion, not only a tie, would otherwise follow)."""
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
    """#1373 on the pinned server, disposal (PR 2) and the reader (PR 3),
    with nothing patched in the product: the release's own constant lets the
    module CLI execute. Exact reads go through the real agent app at every
    stop: a build that is `retiring` (both immutable aliases and its stored
    text still present) or `retired` is the fixed 404, the kept and live
    builds read back their stored text, and search and answers on the live
    alias keep working. Three published generations; the
    oldest is disposed of with the process killed after each of the first
    four steps and rerun. Then stored content is inspected, not metadata:
    the data collection, its alias and snapshots are gone and stay gone if
    the name is recreated; the control collection is byte-equal plus a
    retired tombstone; the kept and live generations are byte-equal and
    verify against their seals; and the next ordinary operations succeed
    (a corpus addition, a steady rerun, a republication of the disposed
    build's corpus, which gets a suffixed name)."""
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
        """A search on the live alias through a fresh agent: the reference,
        chunk id and text of its amber-reactor hit, from the wire."""
        with _agent(monkeypatch, qdrant_url, mock_url, PUBLISH_ALIAS) as http:
            response = http.post("/v1/search", json=question)
            assert response.status_code == 200, response.text
            hit = next(h for h in response.json()["hits"] if "amber" in h["text"])
        assert hit["reference"]
        return hit["reference"], hit["chunk_id"], hit["text"]

    def exact(*references):
        """Exact reads through a fresh agent (a new process would see the same)."""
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

        # The documented command, `python -m`: each refusal keeps its own code and exit 4
        # (review B1 of #1393), for the data disposal and for the two earlier commands.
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
        # Another existing inventory elsewhere is not the alias's own (review N3).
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
        # The window that was fail-open: both immutable aliases resolve and the old text is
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

        # Stored content after the disposal.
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

        # Q2, directly: were the disposed name recreated, the server would list no snapshot of it.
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
