"""Embedder construction and requests: hash mode (deterministic, offline, CI/dev
only), vLLM dispatch, BM25 query/document encoders and request bounds."""

import math

from mainframe_rag.config import HASH_EMBED_DIM, Settings
from mainframe_rag.ingest.embed import build_embedder, hash_dense_embed, hash_sparse_embed
from mainframe_rag.ports import Embedder


def _hash_settings() -> Settings:
    return Settings(embed_mode="hash", _env_file=None)


def test_hash_embedder_is_deterministic_normalized_and_offline():
    text = "the widget torque buffer reached capacity WDG001I"
    vecs = hash_dense_embed(["IEA500I BEFORE IOS IOSCMDS COMMAND REJECTED", "torque the widget"])
    assert len(vecs) == 2
    for v in vecs:
        assert len(v) == HASH_EMBED_DIM
        assert abs(math.sqrt(sum(x * x for x in v)) - 1.0) < 1e-9
    assert hash_dense_embed([text]) == hash_dense_embed([text])
    assert hash_sparse_embed([text]) == hash_sparse_embed([text])
    assert hash_dense_embed(["torque wrench calibration"]) != hash_dense_embed(["mainframe channel subsystem"])
    assert hash_dense_embed([""]) == [[0.0] * HASH_EMBED_DIM]
    idx, vals = hash_sparse_embed(["torque the widget screws; torque specs"])[0]
    assert idx == sorted(idx) and len(idx) == len(vals)
    assert all(0 <= i < (1 << 31) for i in idx)
    assert all(v > 0 for v in vals)
    # Dispatch needs no EMBED_BASE_URL (no network).
    embedder = build_embedder(_hash_settings())
    assert isinstance(embedder, Embedder)
    assert len(embedder.dense(["IEA500I"])[0]) == HASH_EMBED_DIM


def test_vllm_mode_with_base_url_dispatches_to_vllm_embedder_not_hash():
    """Construction needs no network even with embed_base_url set."""
    from mainframe_rag.ingest.embed import HashEmbedder, VllmEmbedder

    s = Settings(embed_mode="vllm", embed_base_url="http://embed.invalid/v1",
                 embed_model="m", dense_dim=1024, _env_file=None)
    embedder = build_embedder(s)
    assert isinstance(embedder, VllmEmbedder)
    assert not isinstance(embedder, HashEmbedder)
    assert isinstance(build_embedder(_hash_settings()), HashEmbedder)


def test_hash_mode_needs_no_dense_dim_and_rejects_vllm_requirement():
    import pytest

    s = Settings(embed_mode="hash", dense_dim=None, _env_file=None)
    assert s.require_dense_dim() == HASH_EMBED_DIM
    with pytest.raises(RuntimeError, match="vLLM-only"):
        s.require_embed()


def test_vllm_embedder_encodes_queries_and_documents_with_their_own_bm25_encoder(monkeypatch):
    """FastEmbed's BM25 document encoder saturates term frequency; a query must use the query
    encoder (each distinct term at weight 1), or a repeated term is weighted like a document's."""
    from types import SimpleNamespace

    import numpy as np

    from mainframe_rag.ingest import embed as embed_mod

    calls: list[tuple[str, list[str]]] = []

    class FakeBm25:
        def embed(self, texts):
            calls.append(("embed", list(texts)))
            return [SimpleNamespace(indices=np.array([7, 9]), values=np.array([1.899, 1.67])) for _ in texts]

        def query_embed(self, queries):
            calls.append(("query_embed", list(queries)))
            return [SimpleNamespace(indices=np.array([7, 9]), values=np.array([1, 1])) for _ in queries]

    monkeypatch.setattr(embed_mod, "_bm25_model", lambda name, cache_dir: FakeBm25())
    embedder = embed_mod.VllmEmbedder(Settings(embed_mode="vllm", _env_file=None))

    assert embedder.sparse(["IEFBR14 abend IEFBR14 abend code"]) == [([7, 9], [1.899, 1.67])]
    queries = embedder.sparse_query(["IEFBR14 abend IEFBR14 abend code"])
    assert queries == [([7, 9], [1.0, 1.0])]
    assert all(type(v) is float for _, values in queries for v in values)
    assert calls == [
        ("embed", ["IEFBR14 abend IEFBR14 abend code"]),
        ("query_embed", ["IEFBR14 abend IEFBR14 abend code"]),
    ]
    assert embedder.sparse_query([]) == [] and len(calls) == 2


def test_hash_sparse_query_matches_sparse_so_hash_baselines_hold():
    embedder = build_embedder(_hash_settings())
    text = "torque the widget screws; torque specs"
    assert embedder.sparse_query([text]) == embedder.sparse([text]) == hash_sparse_embed([text])


def _header_capturing_embedder(api_key):
    from types import SimpleNamespace

    from mainframe_rag.ingest.embed import VllmEmbedder

    seen: dict = {}

    class FakeHttp:
        def post(self, url, json, **kwargs):
            seen.update(kwargs)
            return SimpleNamespace(
                status_code=200,
                raise_for_status=lambda: None,
                json=lambda: {
                    "data": [{"index": i, "embedding": [0.1] * 8} for i in range(len(json["input"]))]
                },
            )

    settings = Settings(
        embed_mode="vllm",
        embed_base_url="http://mock:8000/v1",
        embed_model="mock-model",
        dense_dim=8,
        embed_api_key=api_key,
        _env_file=None,
    )
    return VllmEmbedder(settings, client=FakeHttp()), seen


def test_vllm_embedder_auth_header_present_only_when_key_set():
    embedder, seen = _header_capturing_embedder("sk-test-embed")
    embedder.dense(["hi"])
    assert seen["headers"] == {"Authorization": "Bearer sk-test-embed"}
    embedder, seen = _header_capturing_embedder(None)
    embedder.dense(["hi"])
    assert seen["headers"] == {}


def _counting_vllm_embedder(**overrides):
    from types import SimpleNamespace

    from mainframe_rag.ingest.embed import VllmEmbedder

    posts: list[list[str]] = []

    class FakeHttp:
        def post(self, url, json, **kwargs):
            posts.append(list(json["input"]))
            return SimpleNamespace(
                raise_for_status=lambda: None,
                json=lambda: {
                    "data": [{"index": i, "embedding": [0.1] * 8} for i in range(len(json["input"]))]
                },
            )

    settings = Settings(
        embed_mode="vllm",
        embed_base_url="http://mock:8000/v1",
        embed_model="mock-model",
        dense_dim=8,
        dense_query_prefix="Q: ",
        _env_file=None,
        **overrides,
    )
    return VllmEmbedder(settings, client=FakeHttp()), posts


def test_embed_bound_refuses_before_the_post_and_never_truncates():
    """Refused with counts only: the endpoint is never called for the batch (not even its in-bound
    members) and nothing is truncated. The bound counts the query prefix."""
    import pytest

    from mainframe_rag.ingest.bounds import EmbedInputTooLarge

    embedder, posts = _counting_vllm_embedder(embed_max_input_chars=50)
    with pytest.raises(EmbedInputTooLarge) as caught:
        embedder.dense(["short", "x" * 51, "y" * 60])
    assert posts == []
    assert (caught.value.limit, caught.value.largest, caught.value.count) == (50, 60, 2)
    assert "xxxx" not in str(caught.value), "message carries counts only, never input text"

    # At the bound is accepted and sent byte-identically.
    embedder.dense(["z" * 50])
    assert posts == [["z" * 50]]

    prefixed, qposts = _counting_vllm_embedder(embed_max_input_chars=10)
    prefixed.dense_query(["1234567"])  # "Q: " + 7 chars == 10
    assert qposts == [["Q: 1234567"]]
    with pytest.raises(EmbedInputTooLarge):
        prefixed.dense_query(["12345678"])
    assert len(qposts) == 1


def test_embed_bound_default_is_unbounded_legacy_behaviour():
    embedder, posts = _counting_vllm_embedder()
    embedder.dense(["J" * 43301])
    assert posts == [["J" * 43301]]


def _recording_vllm_embedder(**overrides):
    """Answers with text-derived vectors in reversed index order, so a test proves the caller
    re-sorts by index and keeps results aligned to inputs."""
    from types import SimpleNamespace

    from mainframe_rag.ingest.embed import VllmEmbedder

    posts: list[list[str]] = []

    class FakeHttp:
        def post(self, url, json, **kwargs):
            posts.append(list(json["input"]))
            data = [
                {"index": i, "embedding": [float(len(text)), float(ord(text[0]))]}
                for i, text in enumerate(json["input"])
            ]
            return SimpleNamespace(
                raise_for_status=lambda: None, json=lambda: {"data": data[::-1]}
            )

    settings = Settings(
        embed_mode="vllm",
        embed_base_url="http://mock:8000/v1",
        embed_model="mock-model",
        dense_dim=2,
        _env_file=None,
        **overrides,
    )
    return VllmEmbedder(settings, client=FakeHttp()), posts


def test_dense_requests_stay_within_the_char_and_input_bounds_in_order():
    """The vectors come back aligned to the inputs across request boundaries."""
    embedder, posts = _recording_vllm_embedder(
        embed_request_max_chars=1000, embed_request_max_inputs=3
    )
    texts = ["a" * 400, "b" * 400, "c" * 300, "d" * 10, "e" * 10, "f" * 10, "g" * 10]
    vectors = embedder.dense(texts)
    assert posts == [
        ["a" * 400, "b" * 400],  # + c would be 1100 chars
        ["c" * 300, "d" * 10, "e" * 10],  # the input cap
        ["f" * 10, "g" * 10],
    ]
    assert vectors == [[float(len(t)), float(ord(t[0]))] for t in texts]


def test_an_input_over_the_request_char_bound_is_sent_alone_and_whole():
    embedder, posts = _recording_vllm_embedder(
        embed_request_max_chars=1000, embed_request_max_inputs=16
    )
    texts = ["s" * 10, "L" * 5000, "t" * 10]
    vectors = embedder.dense(texts)
    assert posts == [["s" * 10], ["L" * 5000], ["t" * 10]]
    assert vectors == [[10.0, float(ord("s"))], [5000.0, float(ord("L"))], [10.0, float(ord("t"))]]


def test_default_request_bounds_split_a_full_ingest_batch():
    """Defaults: 48,000 chars and 16 inputs per request; site-sized chunks are ~3,100 chars."""
    embedder, posts = _recording_vllm_embedder()
    embedder.dense(["x" * 3100] * 128)
    assert [len(p) for p in posts] == [15] * 8 + [8]
    assert all(sum(map(len, p)) <= 48_000 for p in posts)
    small, small_posts = _recording_vllm_embedder()
    small.dense(["y" * 100] * 40)
    assert [len(p) for p in small_posts] == [16, 16, 8]


def _log_events(caplog, level):
    import json as _json

    return [_json.loads(r.getMessage()) for r in caplog.records
            if r.name == "embed" and r.levelno == level]


def test_embed_request_diagnostics_log_counts_never_text(caplog):
    """A split call logs one INFO summary; a single-request call (an agent query) logs none."""
    import logging

    caplog.set_level(logging.INFO, logger="embed")
    embedder, _posts = _recording_vllm_embedder(
        embed_request_max_chars=1000, embed_request_max_inputs=2
    )
    embedder.dense(["q" * 300, "r" * 300, "s" * 300])
    [summary] = _log_events(caplog, logging.INFO)
    assert {k: summary[k] for k in ("action", "requests", "inputs", "chars")} == {
        "action": "embed_requests", "requests": 2, "inputs": 3, "chars": 900}
    assert summary["max_request_ms"] >= 0 and summary["elapsed_ms"] >= summary["max_request_ms"]
    caplog.clear()
    embedder.dense(["one query"])
    assert _log_events(caplog, logging.INFO) == []
    assert "qqq" not in caplog.text and "one query" not in caplog.text


def test_failed_and_slow_embed_requests_warn_with_shape_and_status(caplog):
    """A gateway-cut request (504) warns, then its error propagates unchanged (no retry); slow
    means over half the client timeout."""
    import logging

    import httpx2
    import pytest

    from mainframe_rag.ingest.embed import VllmEmbedder

    caplog.set_level(logging.INFO, logger="embed")

    class GatewayCut:
        def post(self, url, json, **kwargs):
            return httpx2.Response(504, request=httpx2.Request("POST", url))

    settings = Settings(embed_mode="vllm", embed_base_url="http://mock:8000/v1",
                        embed_model="mock-model", dense_dim=2, _env_file=None)
    with pytest.raises(httpx2.HTTPStatusError):
        VllmEmbedder(settings, client=GatewayCut()).dense(["c" * 40, "d" * 60])
    [event] = _log_events(caplog, logging.WARNING)
    assert {k: event[k] for k in ("action", "result", "error_type", "status", "inputs", "chars")} == {
        "action": "embed_request", "result": "error", "error_type": "HTTPStatusError",
        "status": 504, "inputs": 2, "chars": 100}
    assert "ccc" not in caplog.text

    caplog.clear()
    slow, _posts = _recording_vllm_embedder(embed_timeout_s=0.0)
    slow.dense(["e" * 5])
    [event] = _log_events(caplog, logging.WARNING)
    assert {k: event[k] for k in ("action", "result", "inputs", "chars")} == {
        "action": "embed_request", "result": "slow", "inputs": 1, "chars": 5}

def _streaming_vllm_embedder(post, **overrides):
    """A vLLM embedder over a fake client whose `post(inputs)` decides each response; the
    fake records the order requests start in and the most ever in flight at once."""
    import threading

    import httpx2

    from mainframe_rag.ingest.embed import VllmEmbedder

    lock = threading.Lock()
    seen = {"started": [], "in_flight": 0, "max_in_flight": 0}

    class FakeHttp:
        def post(self, url, json, **kwargs):
            inputs = list(json["input"])
            with lock:
                seen["started"].append(inputs)
                seen["in_flight"] += 1
                seen["max_in_flight"] = max(seen["max_in_flight"], seen["in_flight"])
            try:
                status = post(inputs)
            finally:
                with lock:
                    seen["in_flight"] -= 1
            request = httpx2.Request("POST", url)
            if status != 200:
                return httpx2.Response(status, request=request)
            return httpx2.Response(200, request=request, json={"data": [
                {"index": i, "embedding": [float(len(t)), float(ord(t[0]))]}
                for i, t in reversed(list(enumerate(inputs)))]})

    settings = Settings(embed_mode="vllm", embed_base_url="http://mock:8000/v1",
                        embed_model="mock-model", dense_dim=2, embed_request_max_inputs=1,
                        _env_file=None, **overrides)
    return VllmEmbedder(settings, client=FakeHttp()), seen


def test_parallel_dense_requests_return_vectors_in_input_order_whatever_order_they_end(caplog):
    """The first request ends only after the second has: the vectors still follow the inputs,
    and the summary names the streams."""
    import logging
    import threading

    caplog.set_level(logging.INFO, logger="embed")
    second_done = threading.Event()

    def post(inputs):
        if inputs == ["aa"]:
            assert second_done.wait(5), "the second request never ran beside the first"
        if inputs == ["bbb"]:
            second_done.set()
        return 200

    embedder, seen = _streaming_vllm_embedder(post, embed_request_streams=2)
    texts = ["aa", "bbb", "c", "dddd", "e"]
    assert embedder.dense(texts) == [[float(len(t)), float(ord(t[0]))] for t in texts]
    assert sorted(seen["started"]) == [[t] for t in sorted(texts)]
    [summary] = _log_events(caplog, logging.INFO)
    assert {k: summary[k] for k in ("action", "requests", "inputs", "streams")} == {
        "action": "embed_requests", "requests": 5, "inputs": 5, "streams": 2}


def test_dense_requests_in_flight_never_exceed_the_streams_setting():
    """Each request waits until three are in flight together: three streams reach exactly
    three; the default sends one at a time, in input order."""
    import threading

    gate = threading.Barrier(3, timeout=5)

    def post(inputs):
        gate.wait()
        return 200

    embedder, seen = _streaming_vllm_embedder(post, embed_request_streams=3)
    texts = [chr(ord("a") + i) * (i + 1) for i in range(9)]
    assert embedder.dense(texts) == [[float(len(t)), float(ord(t[0]))] for t in texts]
    assert seen["max_in_flight"] == 3

    serial, serial_seen = _streaming_vllm_embedder(lambda inputs: 200)
    assert serial.dense(texts) == [[float(len(t)), float(ord(t[0]))] for t in texts]
    assert serial_seen["started"] == [[t] for t in texts]
    assert serial_seen["max_in_flight"] == 1


def test_a_failed_parallel_request_starts_no_further_group_and_raises_the_first_in_input_order(caplog):
    """Three groups in flight all fail, each with its own status, finishing second, first and last
    in input order: the first group's error is raised, neither the first nor the last to finish.
    No fourth group starts, and every failure warns with its shape."""
    import logging
    import threading

    import httpx2
    import pytest

    caplog.set_level(logging.INFO, logger="embed")
    second_failed, first_failed = threading.Event(), threading.Event()

    class FirstFailureLogged(logging.Handler):
        def emit(self, record):
            if '"chars": 1,' in record.getMessage():
                first_failed.set()

    def post(inputs):
        if inputs == ["a"]:
            assert second_failed.wait(5)
            return 502
        if inputs == ["bb"]:
            second_failed.set()
            return 504
        if inputs == ["ccc"]:
            assert first_failed.wait(5)
            return 500
        return 200

    handler = FirstFailureLogged()
    logging.getLogger("embed").addHandler(handler)
    try:
        embedder, seen = _streaming_vllm_embedder(post, embed_request_streams=3)
        with pytest.raises(httpx2.HTTPStatusError) as caught:
            embedder.dense(["a", "bb", "ccc", "dddd"])
    finally:
        logging.getLogger("embed").removeHandler(handler)
    assert caught.value.response.status_code == 502
    assert sorted(seen["started"]) == [["a"], ["bb"], ["ccc"]]
    warnings = _log_events(caplog, logging.WARNING)
    assert sorted((w["status"], w["chars"]) for w in warnings) == [(500, 3), (502, 1), (504, 2)]
    assert _log_events(caplog, logging.INFO) == []

