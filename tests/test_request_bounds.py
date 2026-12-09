"""Request admission, total deadline and embed-input bound.

Hermetic: the real FastAPI app over raw ASGI in one event loop (so a stream can be held open
and a client disconnect delivered) with fake retrieval and model legs; the body-bound socket
tests serve it with uvicorn on loopback port 0."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import re
import urllib.parse
from pathlib import Path

import pytest

from mainframe_rag.agent import admission as admission_mod
from mainframe_rag.agent import app as app_mod
from mainframe_rag.agent import sse as sse_mod
from mainframe_rag.agent.admission import AdmissionController, AdmissionRejected, BodyBudget
from mainframe_rag.agent.tokenizer import FallbackTokenizer
from mainframe_rag.ingest.bounds import EmbedInputTooLarge
from mainframe_rag.ports import ChatResult, TokenUsage
from tests.helpers_agent_local import set_agent_env, sse_events
from tests.test_agent_api import FakeLLM, _hit

OVERLOADED = {"code": "overloaded", "message": "the service is at capacity; retry later"}
DEADLINE = {"code": "deadline_exceeded", "message": "request deadline exceeded"}
RETRIEVAL_FAILED = {"code": "upstream_error", "message": "retrieval failed"}
INVALID = {"code": "invalid_request", "message": "request body failed validation"}


@pytest.fixture
def env(monkeypatch, servable_representation_gate):
    set_agent_env(monkeypatch)
    return monkeypatch


class _Call:
    """One in-flight ASGI request: records the response, can disconnect."""

    def __init__(
        self,
        path: str,
        body: dict,
        query: str = "",
        method: str = "POST",
        form: bool = False,
        framing: str | None = None,
        chunks: list[bytes | None] | None = None,
        declared: int | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        # framing: None sends no length header, "length" a Content-Length (`declared` or the
        # payload size), "chunked" sends `chunks` (a trailing None stalls the upload until
        # disconnect). `receives` counts body reads by the app.
        self.framing = framing
        self.declared = declared
        self.extra_headers = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
        self.receives = 0
        self.method = method
        self.path = path
        self.query = query.encode()
        self.content_type = b"application/x-www-form-urlencoded" if form else b"application/json"
        self.payload = (
            urllib.parse.urlencode(body).encode() if form else json.dumps(body).encode()
        )
        self._chunks: list[bytes | None] = list(chunks) if chunks is not None else [self.payload]
        self.status: int | None = None
        self.headers: dict[str, str] = {}
        self.body = b""
        self.first_chunk = asyncio.Event()
        self._disconnect = asyncio.Event()
        self.task: asyncio.Task | None = None

    async def _receive(self):
        if self._chunks and self._chunks[0] is not None:
            self.receives += 1
            chunk = self._chunks.pop(0)
            return {"type": "http.request", "body": chunk, "more_body": bool(self._chunks)}
        await self._disconnect.wait()
        return {"type": "http.disconnect"}

    async def _send(self, message):
        if message["type"] == "http.response.start":
            self.status = message["status"]
            self.headers = {k.decode().lower(): v.decode() for k, v in message["headers"]}
        elif message["type"] == "http.response.body":
            self.body += message.get("body", b"")
            if message.get("body"):
                self.first_chunk.set()

    def start(self) -> _Call:
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": self.method,
            "scheme": "http",
            "path": self.path,
            "raw_path": self.path.encode(),
            "query_string": self.query,
            "root_path": "",
            "headers": [(b"content-type", self.content_type), *self._framing_headers(),
                        *self.extra_headers],
            "client": ("127.0.0.1", 1),
            "server": ("test", 80),
        }
        self.task = asyncio.ensure_future(app_mod.app(scope, self._receive, self._send))
        return self

    def _framing_headers(self) -> list[tuple[bytes, bytes]]:
        if self.framing == "length":
            size = len(self.payload) if self.declared is None else self.declared
            return [(b"content-length", str(size).encode())]
        if self.framing == "chunked":
            return [(b"transfer-encoding", b"chunked")]
        return []

    def disconnect(self) -> None:
        self._disconnect.set()

    async def done(self) -> _Call:
        assert self.task is not None
        await asyncio.wait_for(self.task, 5)
        return self

    def json(self) -> dict:
        return json.loads(self.body)


async def _until(predicate, what: str, timeout: float = 5.0) -> None:
    end = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > end:
            raise AssertionError(f"timed out waiting for {what}")
        await asyncio.sleep(0.005)


class BlockingSearch:
    """Async retrieval double that parks until released; records cancellation."""

    def __init__(self) -> None:
        self.calls = 0
        self.cancelled = 0
        self.gate = asyncio.Event()

    async def __call__(self, *args, **kwargs):
        self.calls += 1
        try:
            await self.gate.wait()
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        return [_hit()], "identifier", {"embed_ms": 1, "qdrant_ms": 2}


class InstantSearch:
    def __init__(self) -> None:
        self.calls = 0

    async def __call__(self, *args, **kwargs):
        self.calls += 1
        return [_hit()], "identifier", {"embed_ms": 1, "qdrant_ms": 2}


class ParkedStreamLLM(FakeLLM):
    """Streams one token, then parks until cancelled (a slow model leg)."""

    def __init__(self) -> None:
        super().__init__()
        self.closed = asyncio.Event()

    async def chat_stream(self, messages, *args, **kwargs):
        try:
            yield {"type": "token", "delta": "Reissue the command", "ttft_ms": 1}
            await asyncio.Event().wait()
        finally:
            self.closed.set()


@contextlib.asynccontextmanager
async def _serving(monkeypatch, search, llm=None):
    """Real lifespan (settings from env) plus the same fakes the TestClient
    fixture installs, unwound on every exit path."""
    cm = app_mod.lifespan(app_mod.app)
    await cm.__aenter__()
    monkeypatch.setattr(app_mod, "retrieve_search", search)
    monkeypatch.setattr(app_mod, "llm", llm or FakeLLM())
    monkeypatch.setattr(app_mod, "tokenizer", FallbackTokenizer())
    try:
        yield
    finally:
        await cm.__aexit__(None, None, None)


def _run(coro_factory):
    asyncio.run(coro_factory())


SEARCH = ("/v1/search", {"query": "IEA500I"})


def _stream_call(endpoint):
    """(path, JSON body) of one endpoint's streaming surface."""
    if endpoint == "console":
        return "/ui/chat/stream", {"messages": [{"role": "user", "content": "IEA500I"}]}
    if endpoint == "answer":
        return "/v1/answer", {"query": "IEA500I", "stream": True}
    return "/v1/chat", {
        "messages": [{"role": "user", "content": "IEA500I"}], "stream": True,
    }


# ------------------------------------------------------------ controller unit


def test_controller_never_exceeds_active_or_queue_and_is_fifo():
    async def main():
        ctl = AdmissionController(max_active=2, max_queue=2, queue_wait_s=5)
        a, b = await ctl.acquire(), await ctl.acquire()
        order: list[str] = []

        async def waiter(name):
            t = await ctl.acquire()
            order.append(name)
            return t

        w1 = asyncio.ensure_future(waiter("w1"))
        await _until(lambda: ctl.queued == 1, "w1 queued")
        w2 = asyncio.ensure_future(waiter("w2"))
        await _until(lambda: ctl.queued == 2, "w2 queued")
        with pytest.raises(AdmissionRejected) as full:
            await ctl.acquire()
        assert full.value.reason == admission_mod.REASON_QUEUE_FULL
        assert ctl.active == 2 and ctl.queued == 2

        a.release()
        t1 = await asyncio.wait_for(w1, 1)
        assert order == ["w1"] and ctl.active == 2 and ctl.queued == 1
        # A new arrival cannot overtake the queued waiter.
        b.release()
        t2 = await asyncio.wait_for(w2, 1)
        assert order == ["w1", "w2"] and ctl.active == 2 and ctl.queued == 0
        t1.release()
        t2.release()
        assert ctl.active == 0

    _run(main)


def test_controller_release_is_idempotent():
    async def main():
        ctl = AdmissionController(max_active=1)
        t = await ctl.acquire()
        t.release()
        t.release()
        assert ctl.active == 0
        again = await ctl.acquire()
        assert ctl.active == 1
        again.release()

    _run(main)


def test_controller_queue_timeout_leaves_no_waiter_and_no_leak():
    async def main():
        ctl = AdmissionController(max_active=1, max_queue=1, queue_wait_s=0.05)
        holder = await ctl.acquire()
        with pytest.raises(AdmissionRejected) as timed_out:
            await ctl.acquire()
        assert timed_out.value.reason == admission_mod.REASON_QUEUE_TIMEOUT
        assert ctl.queued == 0 and ctl.active == 1
        with pytest.raises(AdmissionRejected):  # an exhausted caller deadline never queues
            await ctl.acquire(0.0)
        assert ctl.queued == 0
        holder.release()
        assert ctl.active == 0
        (await ctl.acquire()).release()  # next ordinary request is admitted

    _run(main)


def test_controller_cancelled_waiter_that_was_just_granted_returns_the_slot():
    async def main():
        ctl = AdmissionController(max_active=1, max_queue=1, queue_wait_s=5)
        holder = await ctl.acquire()
        waiter = asyncio.ensure_future(ctl.acquire())
        await _until(lambda: ctl.queued == 1, "waiter queued")
        holder.release()  # hands the slot to the waiter's future ...
        waiter.cancel()  # ... which is cancelled before it resumes
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert ctl.active == 0 and ctl.queued == 0
        (await ctl.acquire()).release()

    _run(main)


# ------------------------------------------------------------------ admission


def test_default_settings_impose_no_limit(env):
    async def main():
        search = BlockingSearch()
        async with _serving(env, search):
            calls = [_Call(*SEARCH).start() for _ in range(6)]
            await _until(lambda: search.calls == 6, "all six requests in the retrieval leg")
            search.gate.set()
            for c in calls:
                assert (await c.done()).status == 200

    _run(main)


def test_overload_returns_stable_code_does_no_work_and_recovers(env):
    env.setenv("REQUEST_MAX_CONCURRENT", "1")

    async def main():
        search = BlockingSearch()
        async with _serving(env, search):
            first = _Call(*SEARCH).start()
            await _until(lambda: search.calls == 1, "first request holding the slot")
            assert app_mod.admission.active == 1

            refused = await _Call(*SEARCH).start().done()
            assert refused.status == 503
            assert refused.json() == OVERLOADED
            assert refused.headers["retry-after"] == "1"
            assert search.calls == 1, "a refused request must not start any work"

            search.gate.set()
            assert (await first.done()).status == 200
            assert app_mod.admission.active == 0

            nxt = await _Call(*SEARCH).start().done()  # next ordinary request
            assert nxt.status == 200 and nxt.json()["hits"]
            assert app_mod.admission.active == 0 and app_mod.admission.queued == 0

    _run(main)


@pytest.mark.parametrize(
    ("path", "body", "query"),
    [
        ("/v1/answer", {"query": "IEA500I"}, ""),
        ("/v1/chat", {"messages": [{"role": "user", "content": "IEA500I"}]}, ""),
        ("/v1/chat/completions", {"messages": [{"role": "user", "content": "IEA500I"}]}, ""),
    ],
)
def test_every_product_endpoint_is_admitted(env, path, body, query):
    env.setenv("REQUEST_MAX_CONCURRENT", "1")

    async def main():
        search = BlockingSearch()
        async with _serving(env, search):
            holder = _Call("/v1/search", SEARCH[1]).start()
            await _until(lambda: search.calls == 1, "slot held")
            refused = await _Call(path, body, query).start().done()
            assert (refused.status, refused.json()) == (503, OVERLOADED)
            assert search.calls == 1
            search.gate.set()
            await holder.done()

    _run(main)


def test_probes_are_never_admitted_or_limited(env):
    env.setenv("REQUEST_MAX_CONCURRENT", "1")

    async def main():
        search = BlockingSearch()
        async with _serving(env, search):
            holder = _Call(*SEARCH).start()
            await _until(lambda: search.calls == 1, "slot held")
            probe = await _Call("/livez", {}, method="GET").start().done()
            assert (probe.status, probe.json()) == (200, {"status": "alive"})
            search.gate.set()
            await holder.done()

    _run(main)


def test_bounded_queue_admits_in_order_and_refuses_beyond_it(env):
    env.setenv("REQUEST_MAX_CONCURRENT", "1")
    env.setenv("REQUEST_QUEUE_MAX", "1")
    env.setenv("REQUEST_QUEUE_WAIT_S", "5")

    async def main():
        search = BlockingSearch()
        async with _serving(env, search):
            first = _Call(*SEARCH).start()
            await _until(lambda: search.calls == 1, "first holds the slot")
            queued = _Call(*SEARCH).start()
            await _until(lambda: app_mod.admission.queued == 1, "second queued")
            third = await _Call(*SEARCH).start().done()
            assert (third.status, third.json()) == (503, OVERLOADED)
            assert search.calls == 1, "queued and refused requests have started nothing"

            search.gate.set()
            assert (await first.done()).status == 200
            assert (await queued.done()).status == 200
            assert search.calls == 2
            assert app_mod.admission.active == 0 and app_mod.admission.queued == 0

    _run(main)


def test_queue_wait_expiry_is_the_overload_code(env):
    env.setenv("REQUEST_MAX_CONCURRENT", "1")
    env.setenv("REQUEST_QUEUE_MAX", "1")
    env.setenv("REQUEST_QUEUE_WAIT_S", "0.05")

    async def main():
        search = BlockingSearch()
        async with _serving(env, search):
            first = _Call(*SEARCH).start()
            await _until(lambda: search.calls == 1, "first holds the slot")
            late = await _Call(*SEARCH).start().done()
            assert (late.status, late.json()) == (503, OVERLOADED)
            assert app_mod.admission.queued == 0
            search.gate.set()
            await first.done()

    _run(main)


def test_stream_holds_slot_until_disconnect_then_releases_exactly_once(env):
    env.setenv("REQUEST_MAX_CONCURRENT", "1")

    async def main():
        llm = ParkedStreamLLM()
        async with _serving(env, InstantSearch(), llm):
            stream = _Call("/v1/answer", {"query": "IEA500I"}, "stream=true").start()
            await asyncio.wait_for(stream.first_chunk.wait(), 5)
            assert stream.status == 200 and app_mod.admission.active == 1

            refused = await _Call(*SEARCH).start().done()
            assert (refused.status, refused.json()) == (503, OVERLOADED)

            stream.disconnect()
            await stream.done()
            await asyncio.wait_for(llm.closed.wait(), 5)  # model leg torn down
            assert app_mod.admission.active == 0

            after = await _Call(*SEARCH).start().done()
            assert after.status == 200
            assert app_mod.admission.active == 0

    _run(main)


def test_slot_is_released_when_the_request_fails(env):
    env.setenv("REQUEST_MAX_CONCURRENT", "1")

    async def main():
        async def broken(*a, **k):
            raise RuntimeError("upstream exploded with secret text")

        async with _serving(env, broken):
            failed = await _Call(*SEARCH).start().done()
            assert failed.status == 502
            assert "secret" not in failed.body.decode()
            assert app_mod.admission.active == 0
            app_mod.retrieve_search = InstantSearch()
            assert (await _Call(*SEARCH).start().done()).status == 200

    _run(main)


# ------------------------------------------------------------------- deadline


def test_deadline_cancels_the_leg_cleanly_and_the_next_request_runs(env):
    env.setenv("REQUEST_MAX_CONCURRENT", "1")
    env.setenv("REQUEST_DEADLINE_S", "0.2")

    async def main():
        search = BlockingSearch()
        async with _serving(env, search):
            expired = await _Call(*SEARCH).start().done()
            assert (expired.status, expired.json()) == (504, DEADLINE)
            assert search.cancelled == 1, "the awaiting retrieval leg is cancelled"
            assert app_mod.admission.active == 0

            monkey = InstantSearch()
            app_mod.retrieve_search = monkey
            nxt = await _Call(*SEARCH).start().done()
            assert nxt.status == 200 and monkey.calls == 1

    _run(main)


def test_deadline_bounds_the_queue_wait_too(env):
    env.setenv("REQUEST_MAX_CONCURRENT", "1")
    env.setenv("REQUEST_QUEUE_MAX", "1")
    env.setenv("REQUEST_QUEUE_WAIT_S", "60")
    env.setenv("REQUEST_DEADLINE_S", "30")

    async def main():
        search = BlockingSearch()
        async with _serving(env, search):
            first = _Call(*SEARCH).start()
            await _until(lambda: search.calls == 1, "first holds the slot")
            # Shrink the deadline for the waiter only; the queue wait cap is
            # min(queue_wait_s, remaining deadline).
            env.setattr(app_mod.settings, "request_deadline_s", 0.1)
            started = asyncio.get_running_loop().time()
            late = await _Call(*SEARCH).start().done()
            assert (late.status, late.json()) == (503, OVERLOADED)
            assert asyncio.get_running_loop().time() - started < 3
            assert app_mod.admission.queued == 0
            search.gate.set()
            await first.done()

    _run(main)


def test_deadline_mid_stream_ends_with_terminal_error_frame_and_frees_the_slot(env):
    env.setenv("REQUEST_MAX_CONCURRENT", "1")
    env.setenv("REQUEST_DEADLINE_S", "0.3")

    async def main():
        llm = ParkedStreamLLM()
        async with _serving(env, InstantSearch(), llm):
            call = await _Call("/v1/answer", {"query": "IEA500I"}, "stream=true").start().done()
            text = call.body.decode()
            assert call.status == 200
            assert "event: token" in text and "event: error" in text
            assert "event: final" not in text, "an expired stream must not claim completion"
            await asyncio.wait_for(llm.closed.wait(), 5)
            assert app_mod.admission.active == 0
            assert (await _Call(*SEARCH).start().done()).status == 200

    _run(main)


# ------------------------------------------------------------ embed-input bound


@pytest.mark.parametrize("endpoint", ["search", "chat"])
def test_oversize_query_is_rejected_before_any_model_call(env, endpoint):
    prefix_len = len(app_mod.Settings.model_fields["dense_query_prefix"].default)
    env.setenv("EMBED_MAX_INPUT_CHARS", str(prefix_len + 40))

    def body(text):
        if endpoint == "chat":
            return "/v1/chat", {"messages": [{"role": "user", "content": text}]}
        return f"/v1/{endpoint}", {"query": text}

    async def main():
        search = InstantSearch()
        llm = FakeLLM()
        async with _serving(env, search, llm):
            over = await _Call(*body("x" * 41)).start().done()
            assert (over.status, over.json()) == (422, INVALID)
            assert search.calls == 0 and llm.calls == 0, "no embed/retrieval/LLM work"

            at_limit = await _Call(*body("x" * 40)).start().done()
            assert at_limit.status == 200 and search.calls == 1

    _run(main)


@pytest.mark.parametrize("endpoint", ["search", "chat"])
def test_embedder_refusal_backstop_is_a_422_not_an_upstream_error(env, endpoint):
    async def refuse(*a, **k):
        raise EmbedInputTooLarge(100, 150, 1)

    def body():
        if endpoint == "chat":
            return "/v1/chat", {"messages": [{"role": "user", "content": "IEA500I"}]}
        return f"/v1/{endpoint}", {"query": "IEA500I"}

    async def main():
        llm = FakeLLM()
        async with _serving(env, refuse, llm):
            resp = await _Call(*body()).start().done()
            assert (resp.status, resp.json()) == (422, INVALID)
            assert llm.calls == 0

    _run(main)


def test_default_embed_bound_is_off_and_long_queries_pass_unchanged(env):
    async def main():
        search = InstantSearch()
        async with _serving(env, search):
            ok = await _Call("/v1/search", {"query": "x" * 1999}).start().done()
            assert ok.status == 200 and search.calls == 1

    _run(main)


# -------------------------------------------------------------------- console


def test_console_shares_the_admission_slot_and_deadline(env):
    env.setenv("UI_ENABLED", "true")
    env.setenv("REQUEST_MAX_CONCURRENT", "1")

    async def main():
        search = BlockingSearch()
        async with _serving(env, search):
            holder = _Call(*SEARCH).start()
            await _until(lambda: search.calls == 1, "API request holds the slot")

            stream = await _Call(
                "/ui/chat/stream", {"messages": [{"role": "user", "content": "IEA500I"}]}
            ).start().done()
            assert (stream.status, stream.json()) == (503, OVERLOADED)

            form = await _Call(
                "/ui/chat", {"message": "IEA500I", "messages": ""}, form=True
            ).start().done()
            assert form.status == 502  # fixed console banner, not a stack or upstream text
            assert b"overloaded" not in form.body and b"capacity" not in form.body
            assert search.calls == 1, "console refusals start no work either"
            search.gate.set()
            await holder.done()
            assert app_mod.admission.active == 0

    _run(main)


def test_console_stream_deadline_is_a_terminal_error_frame(env):
    env.setenv("UI_ENABLED", "true")
    env.setenv("REQUEST_MAX_CONCURRENT", "1")
    env.setenv("REQUEST_DEADLINE_S", "0.3")

    async def main():
        llm = ParkedStreamLLM()
        async with _serving(env, InstantSearch(), llm):
            call = await _Call(
                "/ui/chat/stream", {"messages": [{"role": "user", "content": "IEA500I"}]}
            ).start().done()
            text = call.body.decode()
            assert call.status == 200
            assert "event: error" in text and "event: final" not in text
            await asyncio.wait_for(llm.closed.wait(), 5)
            assert app_mod.admission.active == 0

    _run(main)


def test_console_non_stream_deadline_renders_the_fixed_banner_and_frees_the_slot(env):
    env.setenv("UI_ENABLED", "true")
    env.setenv("REQUEST_MAX_CONCURRENT", "1")
    env.setenv("REQUEST_DEADLINE_S", "0.2")

    async def main():
        search = BlockingSearch()
        async with _serving(env, search):
            form = await _Call(
                "/ui/chat", {"message": "IEA500I", "messages": ""}, form=True
            ).start().done()
            assert form.status == 502 and b"could not complete" in form.body
            assert search.cancelled == 1 and app_mod.admission.active == 0

    _run(main)


# -------------------------------------------------------------------- metrics


def test_admission_metrics_are_bounded_and_fail_open(monkeypatch):
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    from mainframe_rag.agent import metrics as metrics_mod

    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    monkeypatch.setattr(
        metrics_mod, "_instruments", metrics_mod.create_instruments(provider.get_meter("t"))
    )
    metrics_mod.record_admission("search", delta=1, wait_s=0.25)
    metrics_mod.record_admission("search", delta=-1)
    metrics_mod.record_admission_rejected("search", "queue_full")
    metrics_mod.record_admission("not-an-endpoint", delta=1)  # unbounded label: ignored

    data = reader.get_metrics_data()
    points = {
        m.name: m.data.data_points
        for rm in data.resource_metrics
        for sm in rm.scope_metrics
        for m in sm.metrics
    }
    assert points["rag.admission.inflight"][0].value == 0
    assert dict(points["rag.admission.inflight"][0].attributes) == {"endpoint": "search"}
    assert points["rag.admission.wait"][0].count == 1
    assert dict(points["rag.admission.rejected"][0].attributes) == {
        "endpoint": "search",
        "reason": "queue_full",
    }
    assert len(points["rag.admission.inflight"]) == 1


@pytest.mark.parametrize("termination", ["success", "refusal", "deadline", "disconnect"])
def test_exact_storage_read_shares_admission_and_releases_for_next_request(env, termination):
    from tests.test_evidence_service import (
        BUILD_A,
        LOGICAL,
        TEXT,
        _expected_envelope,
        _expected_ref,
        _world,
    )

    env.setenv("QDRANT_COLLECTION", LOGICAL)
    env.setenv("REQUEST_MAX_CONCURRENT", "1")
    if termination == "deadline":
        env.setenv("REQUEST_DEADLINE_S", "0.2")

    async def main():
        entered, gate, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()
        qd = _world(serving=True)

        async def storage_wait(name, ids):
            entered.set()
            try:
                await gate.wait()
            finally:
                closed.set()

        qd.before_retrieve = storage_wait
        search = InstantSearch()
        async with _serving(env, search), contextlib.AsyncExitStack() as cleanup:
            cleanup.callback(gate.set)  # release the parked read even on failure
            env.setattr(app_mod, "qdrant", qd)
            ref = _expected_ref(BUILD_A, _expected_envelope())
            holder = _Call(f"/v1/evidence/{ref}", {}, "max_bytes=4" if termination == "refusal" else "", method="GET").start()
            await asyncio.wait_for(entered.wait(), 2)
            refused = await _Call(f"/v1/evidence/{ref}", {}, method="GET").start().done()
            ordinary = await _Call(*SEARCH).start().done()
            assert (refused.status, refused.json()) == (503, OVERLOADED)
            assert (ordinary.status, ordinary.json()) == (503, OVERLOADED)
            assert search.calls == 0 and qd.calls.count("retrieve") == 1
            assert app_mod.admission.active == 1
            assert (await _Call("/livez", {}, method="GET").start().done()).status == 200
            if termination == "disconnect":
                assert holder.task is not None
                holder.task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await holder.task
            else:
                if termination != "deadline":
                    gate.set()
                await holder.done()
                expected = {"success": 200, "refusal": 413, "deadline": 504}[termination]
                assert holder.status == expected
                if termination == "deadline":
                    assert holder.json() == DEADLINE
            assert closed.is_set() and app_mod.admission.active == 0
            gate.set()
            next_read = await _Call(f"/v1/evidence/{ref}", {}, method="GET").start().done()
            assert next_read.status == 200 and next_read.json()["text"] == TEXT
            assert (await _Call(*SEARCH).start().done()).status == 200
            assert app_mod.admission.active == 0

    _run(main)


@pytest.mark.parametrize("endpoint", ["answer", "chat", "console"])
def test_stream_deadline_closes_stalled_asgi_send_and_admits_next_queued_request(env, endpoint):
    env.setenv("REQUEST_MAX_CONCURRENT", "1")
    env.setenv("REQUEST_QUEUE_MAX", "1")
    env.setenv("REQUEST_DEADLINE_S", "0.4")
    env.setenv("UI_ENABLED", "true")

    async def main():
        llm = ParkedStreamLLM()
        async with _serving(env, InstantSearch(), llm):
            send_entered, send_closed = asyncio.Event(), asyncio.Event()
            released = []
            release = admission_mod.AdmissionTicket.release

            def record_release(ticket):
                if ticket.held:
                    released.append(ticket)
                return release(ticket)

            env.setattr(admission_mod.AdmissionTicket, "release", record_release)
            path, body = _stream_call(endpoint)
            call = _Call(path, body)
            actual_send = call._send

            async def blocked_send(message):
                if message["type"] == "http.response.body" and message.get("body"):
                    send_entered.set()
                    try:
                        await asyncio.Event().wait()
                    finally:
                        send_closed.set()
                await actual_send(message)

            call._send = blocked_send
            call.start()
            await asyncio.wait_for(send_entered.wait(), 3)
            await asyncio.sleep(0.06)
            next_call = _Call(*SEARCH).start()
            await _until(lambda: app_mod.admission.queued == 1, "ordinary request queued")
            await call.done()
            assert send_closed.is_set() and llm.closed.is_set()
            assert llm.calls <= 1 and b"event: final" not in call.body
            await next_call.done()
            assert next_call.status == 200
            assert app_mod.admission.active == app_mod.admission.queued == 0
            assert len(released) == 2 and released[0] is not released[1]
            assert (await _Call(*SEARCH).start().done()).status == 200

    _run(main)


@pytest.mark.parametrize("endpoint", ["answer", "console"])
def test_producer_deadline_terminal_frames_share_one_absolute_delivery_grace(env, endpoint):
    env.setenv("REQUEST_MAX_CONCURRENT", "1")
    env.setenv("REQUEST_DEADLINE_S", "0.2")
    env.setenv("UI_ENABLED", "true")

    async def main():
        llm = ParkedStreamLLM()
        async with _serving(env, InstantSearch(), llm):
            path, body = _stream_call(endpoint)
            call = _Call(path, body)
            actual_send = call._send
            grace_started = None
            sends = 0

            async def slow_terminal_send(message):
                nonlocal grace_started, sends
                wire = message.get("body", b"")
                if message["type"] == "http.response.body" and (
                    grace_started is not None or b"event: error" in wire or b'"error"' in wire
                ):
                    if grace_started is None:
                        grace_started = asyncio.get_running_loop().time()
                    sends += 1
                    await asyncio.sleep(0.65)
                await actual_send(message)

            call._send = slow_terminal_send
            await call.start().done()
            assert grace_started is not None and sends >= 2
            assert asyncio.get_running_loop().time() - grace_started < 1.35
            assert llm.closed.is_set() and app_mod.admission.active == 0
            assert b"event: final" not in call.body
            assert (await _Call(*SEARCH).start().done()).status == 200

    _run(main)


@pytest.mark.parametrize("endpoint", ["chat", "console"])
def test_deadline_and_admission_include_the_closing_asgi_body_send(env, endpoint):
    env.setenv("REQUEST_MAX_CONCURRENT", "1")
    env.setenv("REQUEST_QUEUE_MAX", "1")
    env.setenv("REQUEST_DEADLINE_S", "0.4")
    env.setenv("UI_ENABLED", "true")

    async def main():
        async with _serving(env, InstantSearch()):
            closing = asyncio.Event()
            path, body = _stream_call(endpoint)
            call = _Call(path, body)
            actual_send = call._send

            async def block_closing_body(message):
                if message["type"] == "http.response.body" and not message.get("more_body", False):
                    closing.set()
                    await asyncio.Event().wait()
                await actual_send(message)

            call._send = block_closing_body
            call.start()
            await asyncio.wait_for(closing.wait(), 3)
            assert app_mod.admission.active == 1
            await asyncio.sleep(0.06)
            next_call = _Call(*SEARCH).start()
            await _until(lambda: app_mod.admission.queued == 1, "next request queued")
            await call.done()
            await next_call.done()
            assert next_call.status == 200 and app_mod.admission.active == 0

    _run(main)


# -------------------------------------------------------- request-body budget

MIB = 1 << 20
TOO_LARGE_1MIB = {"code": "invalid_request", "message": f"request body exceeds the {MIB}-byte limit"}
CHAT = ("/v1/chat", {"messages": [{"role": "user", "content": "IEA500I"}]})


def test_body_budget_is_fifo_and_never_exceeds_capacity():
    async def main():
        budget = BodyBudget(100)
        a = await budget.acquire(60, 1)
        assert budget.in_use == 60
        big = asyncio.ensure_future(budget.acquire(70, 5))
        await _until(lambda: budget.waiting == 1, "big waits")
        small = asyncio.ensure_future(budget.acquire(10, 5))
        await _until(lambda: budget.waiting == 2, "small queued behind big")
        await asyncio.sleep(0.01)
        assert not small.done(), "a late small body never overtakes a queued large one"
        a.release()
        a.release()  # idempotent
        b = await asyncio.wait_for(big, 1)
        s = await asyncio.wait_for(small, 1)
        assert budget.in_use == 80 and budget.waiting == 0
        assert b.waited_s > 0
        b.release()
        s.release()
        assert budget.in_use == 0

    _run(main)


def test_body_budget_timeout_refuses_and_a_leaving_head_lets_followers_in():
    async def main():
        budget = BodyBudget(100)
        holder = await budget.acquire(50, 1)
        with pytest.raises(AdmissionRejected) as refused:
            await budget.acquire(60, 0)  # no wait allowed
        assert refused.value.reason == admission_mod.REASON_BODY_BUDGET
        head = asyncio.ensure_future(budget.acquire(60, 0.05))
        await _until(lambda: budget.waiting == 1, "head waits")
        follower = asyncio.ensure_future(budget.acquire(40, 5))
        await _until(lambda: budget.waiting == 2, "follower queued")
        with pytest.raises(AdmissionRejected):
            await head  # times out ...
        f = await asyncio.wait_for(follower, 1)  # ... and the follower fits now
        assert budget.in_use == 90 and budget.waiting == 0
        f.release()
        holder.release()
        assert budget.in_use == 0

    _run(main)


def test_body_budget_cancelled_waiter_that_was_just_granted_returns_the_bytes():
    async def main():
        budget = BodyBudget(100)
        holder = await budget.acquire(100, 1)
        waiter = asyncio.ensure_future(budget.acquire(100, 5))
        await _until(lambda: budget.waiting == 1, "waiter queued")
        holder.release()  # hands the bytes to the waiter's future ...
        waiter.cancel()  # ... which is cancelled before it resumes
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert budget.in_use == 0 and budget.waiting == 0
        (await budget.acquire(100, 0)).release()
        assert BodyBudget().capacity == 0  # import-time instance: unlimited
        assert (await BodyBudget().acquire(10**12, 0)).nbytes == 0

    _run(main)


def _body_env(env, *, budget=MIB, wait="0.2"):
    env.setenv("REQUEST_MAX_BODY_BYTES", str(MIB))
    env.setenv("REQUEST_BODY_BUDGET_BYTES", str(budget))
    env.setenv("REQUEST_QUEUE_WAIT_S", wait)


@pytest.mark.parametrize("path", ["/v1/search", "/v1/answer", "/v1/chat", "/ui/chat"])
def test_declared_over_cap_body_is_refused_before_anything_reads_it(env, path):
    _body_env(env)

    async def main():
        search = InstantSearch()
        async with _serving(env, search):
            call = _Call(path, {"query": "IEA500I"}, framing="length", declared=MIB + 1).start()
            await call.done()
            assert (call.status, call.json()) == (413, TOO_LARGE_1MIB)
            assert "connection" not in call.headers, "the server discards the rest; a close would reset it"
            assert call.receives == 0 and search.calls == 0
            assert app_mod.body_budget.in_use == 0

    _run(main)


@pytest.mark.parametrize(("path", "body"), [SEARCH, CHAT])
def test_streamed_over_cap_body_is_the_fixed_413_not_a_parse_failure(env, path, body):
    """Past the cap a body with no declared length gets the 413 envelope (never the framework's
    400/422), its budget is returned and the next ordinary request is served."""
    _body_env(env, budget=2 * MIB)
    red: list[tuple[str, str]] = []
    real_record = app_mod.record_request

    def spy_record(endpoint, outcome, *args, **kwargs):
        red.append((endpoint, outcome))
        return real_record(endpoint, outcome, *args, **kwargs)

    env.setattr(app_mod, "record_request", spy_record)
    rejected: list[tuple] = []
    env.setattr(app_mod, "record_admission_rejected", lambda *a: rejected.append(a))

    async def main():
        search = InstantSearch()
        async with _serving(env, search):
            chunks = [b"x" * (MIB // 2)] * 3
            call = await _Call(path, body, framing="chunked", chunks=chunks).start().done()
            assert (call.status, call.json()) == (413, TOO_LARGE_1MIB)
            assert "connection" not in call.headers
            assert search.calls == 0
            assert app_mod.body_budget.in_use == 0
            # One RED record for the refusal (the app's swallowed reaction and
            # the middleware's envelope never both count); no admission label.
            assert [outcome for _, outcome in red] == ["invalid_request"]
            assert rejected == []
            ok = await _Call(path, body, framing="chunked").start().done()
            assert ok.status == 200 and search.calls == 1
            assert app_mod.body_budget.in_use == 0

    _run(main)


def test_body_waits_for_budget_without_reading_then_gets_the_overload_code(env):
    _body_env(env)

    async def main():
        search = InstantSearch()
        async with _serving(env, search):
            holder = await app_mod.body_budget.acquire(MIB, 1)
            waiting = _Call(*SEARCH, framing="length").start()
            await _until(lambda: app_mod.body_budget.waiting == 1, "request waits for budget")
            assert waiting.receives == 0, "a waiting request reads nothing"
            probe = await _Call("/livez", {}, method="GET").start().done()
            assert (probe.status, probe.json()) == (200, {"status": "alive"})
            refused = await waiting.done()
            assert (refused.status, refused.json()) == (503, OVERLOADED)
            assert refused.headers["retry-after"] == "1"
            assert "connection" not in refused.headers
            assert refused.receives == 0 and search.calls == 0
            assert app_mod.body_budget.waiting == 0

            queued = _Call(*SEARCH, framing="length").start()
            await _until(lambda: app_mod.body_budget.waiting == 1, "next request waits")
            holder.release()
            served = await queued.done()
            assert served.status == 200 and search.calls == 1
            assert "connection" not in served.headers
            assert app_mod.body_budget.in_use == 0

    _run(main)


def test_chat_is_admitted_before_its_body_is_read_or_budgeted(env):
    """Admission first on /v1/chat*: a refused or queued chat has read no byte
    and holds no budget, so the admission queue keeps its immediate refusal."""
    env.setenv("REQUEST_MAX_CONCURRENT", "1")
    env.setenv("REQUEST_QUEUE_MAX", "1")
    _body_env(env, wait="5")

    async def main():
        search = BlockingSearch()
        async with _serving(env, search):
            holder = _Call(*SEARCH, framing="length").start()
            await _until(lambda: search.calls == 1, "search holds the slot")
            held = app_mod.body_budget.in_use
            assert held == len(holder.payload)
            queued = _Call(*CHAT, framing="length").start()
            await _until(lambda: app_mod.admission.queued == 1, "chat queued for admission")
            assert queued.receives == 0 and app_mod.body_budget.in_use == held
            refused = await _Call(*CHAT, framing="length").start().done()
            assert (refused.status, refused.json()) == (503, OVERLOADED)
            assert refused.receives == 0 and app_mod.body_budget.in_use == held
            # Kept open: the server discards the unread body after the response,
            # so a client still uploading receives the envelope, not a reset.
            assert "connection" not in refused.headers
            search.gate.set()
            assert (await holder.done()).status == 200
            assert (await queued.done()).status == 200
            assert queued.receives == 1 and "connection" not in queued.headers
            assert app_mod.body_budget.in_use == 0 and app_mod.admission.active == 0

    _run(main)


def test_chat_core_runs_without_the_raw_body_or_parsed_json_on_the_request(env):
    """The bytes and the parsed dict are locals of the parse, never cached on
    the Request, which lives as long as the response."""
    _body_env(env)
    seen: list[tuple[bool, bool]] = []
    real = app_mod._chat_response

    async def spy(req, response, owner):
        seen.append((hasattr(owner.request, "_body"), hasattr(owner.request, "_json")))
        return await real(req, response, owner)

    env.setattr(app_mod, "_chat_response", spy)

    async def main():
        async with _serving(env, InstantSearch()):
            ok = await _Call(*CHAT, framing="length").start().done()
            assert ok.status == 200

    _run(main)
    assert seen == [(False, False)]


def test_admitted_chat_waits_for_body_budget_then_gets_the_overload_code(env):
    _body_env(env)

    async def main():
        async with _serving(env, InstantSearch()):
            holder = await app_mod.body_budget.acquire(MIB, 1)
            refused = await _Call(*CHAT, framing="length").start().done()
            assert (refused.status, refused.json()) == (503, OVERLOADED)
            assert refused.headers["retry-after"] == "1" and refused.receives == 0
            holder.release()
            ok = await _Call(*CHAT, framing="length").start().done()
            assert ok.status == 200 and app_mod.body_budget.in_use == 0

    _run(main)


def test_chat_stream_holds_its_body_bytes_until_disconnect_then_releases_them(env):
    _body_env(env, wait="5")

    async def main():
        llm = ParkedStreamLLM()
        async with _serving(env, InstantSearch(), llm):
            body = {"messages": [{"role": "user", "content": "IEA500I"}], "stream": True}
            stream = _Call("/v1/chat", body, framing="length").start()
            await asyncio.wait_for(stream.first_chunk.wait(), 5)
            assert stream.status == 200
            assert app_mod.body_budget.in_use == len(stream.payload)
            stream.disconnect()
            await stream.done()
            await asyncio.wait_for(llm.closed.wait(), 5)
            assert app_mod.body_budget.in_use == 0
            after = await _Call(*CHAT, framing="length").start().done()
            assert after.status == 200 and app_mod.body_budget.in_use == 0

    _run(main)


def test_chat_disconnect_mid_upload_releases_slot_and_budget(env):
    env.setenv("REQUEST_MAX_CONCURRENT", "1")
    _body_env(env, wait="5")

    async def main():
        search = InstantSearch()
        async with _serving(env, search):
            call = _Call(*CHAT, framing="chunked", chunks=[b'{"messages": ', None]).start()
            await _until(lambda: call.receives == 1, "first chunk read")
            call.disconnect()
            await call.done()
            assert search.calls == 0
            assert app_mod.admission.active == 0 and app_mod.body_budget.in_use == 0
            after = await _Call(*CHAT, framing="length").start().done()
            assert after.status == 200

    _run(main)


@contextlib.asynccontextmanager
async def _uvicorn(monkeypatch, search):
    """The app behind a real uvicorn socket (h11, as deployed), port 0."""
    import uvicorn

    async with _serving(monkeypatch, search):
        config = uvicorn.Config(app_mod.app, host="127.0.0.1", port=0, lifespan="off", log_level="warning")
        server = uvicorn.Server(config)
        task = asyncio.create_task(server.serve())
        while not server.started:
            await asyncio.sleep(0.01)
        try:
            yield server.servers[0].sockets[0].getsockname()[1]
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, 10)


async def _read_http_response(reader) -> tuple[int, dict[str, str], bytes]:
    head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1").split("\r\n")
    headers = dict(line.lower().split(": ", 1) for line in head[1:] if ": " in line)
    body = await reader.readexactly(int(headers["content-length"]))
    return int(head[0].split()[1]), headers, body


@pytest.mark.parametrize("framing", ["length", "chunked"])
@pytest.mark.parametrize("path,payload", [SEARCH, CHAT], ids=["search", "chat"])
def test_over_cap_upload_on_a_real_socket_gets_the_413_and_is_never_buffered(env, path, payload, framing):
    """The rest of the body is discarded, never buffered (traced allocations stay far below the
    upload), and the same keep-alive connection then serves an ordinary request."""
    import tracemalloc

    _body_env(env)
    total, piece = 16 * MIB, b"x" * (256 * 1024)
    ordinary = json.dumps(payload).encode()

    async def main():
        search = InstantSearch()
        async with _uvicorn(env, search) as port:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            framing_header = (b"Content-Length: %d" % total if framing == "length"
                              else b"Transfer-Encoding: chunked")
            writer.write(b"POST " + path.encode() + b" HTTP/1.1\r\nHost: t\r\n"
                         b"Content-Type: application/json\r\n" + framing_header + b"\r\n\r\n")

            async def upload():
                for _ in range(total // len(piece)):
                    writer.write(b"%x\r\n%s\r\n" % (len(piece), piece) if framing == "chunked" else piece)
                    await writer.drain()
                if framing == "chunked":
                    writer.write(b"0\r\n\r\n")
                    await writer.drain()

            tracemalloc.start()
            try:
                tracemalloc.reset_peak()
                sending = asyncio.create_task(upload())
                status, headers, body = await asyncio.wait_for(_read_http_response(reader), 20)
                await asyncio.wait_for(sending, 20)
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            assert (status, json.loads(body)) == (413, TOO_LARGE_1MIB)
            assert "connection" not in headers
            assert search.calls == 0
            assert peak < total // 4, f"over-cap body buffered: traced peak {peak} bytes"
            writer.write(b"POST " + path.encode() + b" HTTP/1.1\r\nHost: t\r\n"
                         b"Content-Type: application/json\r\nContent-Length: %d\r\n\r\n" % len(ordinary)
                         + ordinary)
            await writer.drain()
            status, _, _ = await asyncio.wait_for(_read_http_response(reader), 20)
            assert status == 200 and search.calls == 1
            writer.close()
            await _until(lambda: app_mod.body_budget.in_use == 0, "budget returned")

    _run(main)


@pytest.mark.parametrize("call", [SEARCH, CHAT], ids=["search", "chat"])
def test_stalled_upload_ends_at_the_deadline_and_releases_budget_and_slot(env, call):
    """Budget bytes (and on chat the admission slot) are held only until the request deadline;
    the next ordinary request is served."""
    _body_env(env, wait="5")
    env.setenv("REQUEST_DEADLINE_S", "0.5")
    env.setenv("REQUEST_MAX_CONCURRENT", "1")
    env.setenv("REQUEST_QUEUE_MAX", "0")
    red: list[str] = []
    real_record = app_mod.record_request

    def spy_record(endpoint, outcome, *args, **kwargs):
        red.append(outcome)
        return real_record(endpoint, outcome, *args, **kwargs)

    env.setattr(app_mod, "record_request", spy_record)

    async def main():
        search = InstantSearch()
        async with _serving(env, search):
            stalled = _Call(*call, framing="chunked", chunks=[b'{"', None]).start()
            await _until(lambda: stalled.receives == 1, "upload started")
            assert app_mod.body_budget.in_use == MIB
            refused = await stalled.done()
            assert (refused.status, refused.json()) == (504, DEADLINE)
            assert search.calls == 0 and red == ["deadline_exceeded"]
            assert app_mod.body_budget.in_use == 0 and app_mod.admission.active == 0
            ok = await _Call(*call, framing="length").start().done()
            assert ok.status == 200 and search.calls == 1
            assert app_mod.body_budget.in_use == 0 and app_mod.admission.active == 0

    _run(main)


@pytest.mark.parametrize("switches_on", [False, True])
@pytest.mark.parametrize("during", ["plan", "read", "silent-read"])
def test_tool_research_disconnect_cancels_the_stage_and_the_next_request_is_served(env, during,
                                                                                   switches_on,
                                                                                   caplog):
    """A client that leaves during a planning call or a read of the tool-research stage
    (ADR-0017), which runs inside the response stream: the wait is cancelled, nothing is
    written after the disconnect, no further planning call or read is made, the answer model
    is never called, slot and bytes are released once, and an ordinary chat follows. A read
    that was started has exactly one audit line, written when its worker thread ends: when the
    bridge answers after the client left ("read"), and when it never answers and the call
    ends on its own timeout ("silent-read")."""
    import threading
    import time

    from mainframe_rag.agent import answer_tools
    from tests.test_chat_api import _ENTRY_SECRET, _PIPE_SECRET, _TOOL_HEADERS

    env.setenv("REQUEST_MAX_CONCURRENT", "1")
    _body_env(env, wait="5")
    red: list[str] = []
    real_record = app_mod.record_request

    def spy_record(endpoint, outcome, *args, **kwargs):
        red.append(outcome)
        return real_record(endpoint, outcome, *args, **kwargs)

    env.setattr(app_mod, "record_request", spy_record)
    release = threading.Event()

    class Bridge:
        def __init__(self) -> None:
            self.calls = 0

        def call_tool(self, name, arguments, timeout_s=None):
            self.calls += 1
            if during == "read":
                release.wait(20)
            if during == "silent-read":
                time.sleep(0.6)
                raise TimeoutError("bridge said STREAM-FIRST-ERROR-CANARY")
            return {"content": [{"type": "text", "text": "PARM=1\n"}], "isError": False}

        def close(self) -> None:
            return None

    class Planner(FakeLLM):
        def __init__(self) -> None:
            super().__init__()
            self.plans = 0
            self.cancelled = 0
            self.streams = 0

        async def _plan(self) -> ChatResult:
            self.plans += 1
            if during == "plan":
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    self.cancelled += 1
                    raise
            target = f"SYS1.DATA.N{self.plans}"
            return ChatResult(content=json.dumps({"tool": "dataset_read", "args": {"dataset": target}}))

        def chat(self, messages, **kwargs):
            if messages[0].content == answer_tools.PLAN_SYSTEM_PROMPT:
                return self._plan()
            return super().chat(messages, kwargs.get("reasoning_effort"), kwargs.get("temperature"))

        async def chat_stream(self, messages, *args, **kwargs):
            self.streams += 1
            yield {"type": "token", "delta": "unreachable", "ttft_ms": 1}

    async def main():
        search, planner, bridge = InstantSearch(), Planner(), Bridge()
        async with _serving(env, search, planner):
            _capture_logs(caplog)
            for name, value in {"zowe_mcp_enabled": True, "zowe_mcp_pipe_secret": _PIPE_SECRET,
                                "tool_research_enabled": True,
                                "tool_research_entry_secret": _ENTRY_SECRET,
                                "tool_research_tools": "dataset_read",
                                # Every other switch of the research train on, or off.
                                "research_mode_enabled": switches_on,
                                "chat_stream_progress_enabled": switches_on}.items():
                env.setattr(app_mod.settings, name, value)
            env.setattr(app_mod, "zowe_mcp", bridge)
            env.setattr(app_mod, "tool_catalogue", ("dataset_read",))
            body = {**CHAT[1], "stream": True, "tool_research": True}
            call = _Call(CHAT[0], body, framing="length", headers=_TOOL_HEADERS).start()
            await _until(lambda: (planner.plans, bridge.calls) == ((1, 0) if during == "plan" else (1, 1)),
                         "the stage is waiting on its call")
            assert app_mod.admission.active == 1
            await asyncio.sleep(0.1)  # the frame of the step that is now waiting has arrived
            written = len(call.body)
            left_at = asyncio.get_running_loop().time()
            call.disconnect()
            await call.done()
            assert asyncio.get_running_loop().time() - left_at < 1.0
            release.set()
            await asyncio.sleep(0.9 if during == "silent-read" else 0.2)
            assert len(call.body) == written and b'"error"' not in call.body
            assert (planner.plans, bridge.calls) == ((1, 0) if during == "plan" else (1, 1))
            assert planner.cancelled == (1 if during == "plan" else 0) and planner.streams == 0
            assert red == ["client_disconnect"]
            audits = [json.loads(r.getMessage()) for r in caplog.records
                      if '"live_fetch"' in r.getMessage()]
            assert [(a["step"], a["source"]) for a in audits] == (
                [] if during == "plan" else [(1, "zos")])
            assert not any("answer_alert" in r.getMessage() for r in caplog.records)
            assert not any("CANARY" in r.getMessage() for r in caplog.records)
            assert app_mod.admission.active == 0 and app_mod.body_budget.in_use == 0
            env.setattr(app_mod.settings, "tool_research_enabled", False)
            after = await _Call(*CHAT, framing="length").start().done()
            assert after.status == 200 and red == ["client_disconnect", "ok"]
            assert (planner.plans, bridge.calls) == ((1, 0) if during == "plan" else (1, 1))

    try:
        _run(main)
    finally:
        release.set()


def test_openapi_describes_the_chat_request_body_as_before():
    """The chat handler parses its own body; /openapi.json still publishes exactly the pinned
    request body, schemas, 422 response and description for both chat routes."""
    pinned = json.loads((Path(__file__).parent / "fixtures" / "openapi-chat-body.json").read_text())
    app_mod.app.openapi_schema = None
    spec = app_mod.app.openapi()
    for path, expected in pinned["operations"].items():
        operation = spec["paths"][path]["post"]
        assert {"requestBody": operation["requestBody"], "422": operation["responses"]["422"],
                "description": operation["description"]} == expected
    for name, schema in pinned["schemas"].items():
        assert spec["components"]["schemas"][name] == schema, name
    refs = re.findall(r'"\$ref": "#/components/schemas/([^"]+)"', json.dumps(spec))
    assert set(refs) <= set(spec["components"]["schemas"]), "every reference resolves"


# ------------------------------------------------------------ stream keepalive and progress


class _CompressedClockLoop(asyncio.SelectorEventLoop):
    """Event loop on a compressed clock: when nothing is ready for a short real moment, the clock
    jumps to the next timer, so minutes of model silence pass in milliseconds of real time."""

    REAL_WAIT_S = 0.02

    def __init__(self) -> None:
        super().__init__()
        self.skipped = 0.0
        select = self._selector.select  # type: ignore[attr-defined]

        def compressed(timeout=None):
            events = select(self.REAL_WAIT_S if timeout is None else min(timeout, self.REAL_WAIT_S))
            if not events and timeout is not None and timeout > self.REAL_WAIT_S:
                self.skipped += timeout - self.REAL_WAIT_S
            return events

        self._selector.select = compressed  # type: ignore[attr-defined]

    def time(self) -> float:
        return super().time() + self.skipped


def _run_compressed(coro_factory):
    asyncio.run(coro_factory(), loop_factory=_CompressedClockLoop)


ANSWER_TEXT = (
    "Reissue the command after initialization completes.\n\n"
    "Citations:\n- SA22-0000-00 Synthetic Reference, Chapter 2 > IEA500I, p. 1-6\n"
)
THINK_S = 600.0
# Loop-clock bound on each await of a compressed test: a hang fails instead of stalling the run.
VIRTUAL_BOUND_S = 3600.0
# The contract's frame, interval and progress (docs/agent.md section 3), stated independently.
KEEPALIVE = b": keepalive\n\n"
KEEPALIVE_INTERVAL_S = 15.0
# A research-mode turn whose one planning call asks for nothing more, as it is stated live.
RESEARCH_PROGRESS = [
    {"step": 1, "kind": "search", "state": "started"},
    {"step": 1, "kind": "search", "state": "done"},
    {"step": 2, "kind": "planning", "state": "started"},
    {"step": 2, "kind": "planning", "state": "done"},
    {"step": 3, "kind": "answering", "state": "started"},
]


@pytest.fixture
def research_env(env):
    """Research mode on, with the request deadline its start-up check requires (a real-clock
    budget no compressed test reaches)."""
    env.setenv("RESEARCH_MODE_ENABLED", "true")
    env.setenv("REQUEST_DEADLINE_S", "3000")
    return env


class ThinkingStreamLLM(FakeLLM):
    """A paced reasoning model: silent for `think_s` (loop clock) before its first token, as while
    it thinks, then a pause of `pause_s` mid-answer and a stop finish. A buffered call (the
    research planner, or a buffered answer) thinks as long and returns `reply`."""

    def __init__(self, think_s: float, pause_s: float = 0.0, reply: str = '{"done": true}') -> None:
        super().__init__()
        self.think_s = think_s
        self.pause_s = pause_s
        self.reply = reply
        self.planning_calls = 0
        self.closed = asyncio.Event()

    async def chat(self, messages, reasoning_effort=None, temperature=None):
        self.planning_calls += 1
        return ChatResult(content=self.reply, finish_reason="stop", usage=TokenUsage())

    async def chat_stream(self, messages, *args, **kwargs):
        try:
            await asyncio.sleep(self.think_s)
            half = len(ANSWER_TEXT) // 2
            yield {"type": "token", "delta": ANSWER_TEXT[:half], "ttft_ms": 1}
            await asyncio.sleep(self.pause_s)
            yield {"type": "token", "delta": ANSWER_TEXT[half:]}
            yield {"type": "done", "finish_reason": "stop", "usage": TokenUsage()}
        finally:
            self.closed.set()


class _TimedCall(_Call):
    """A call that stamps every response message with the loop clock."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.requested_at: float | None = None
        self.started_at: float | None = None
        self.chunks: list[tuple[float, bytes]] = []
        self.keepalive = asyncio.Event()

    def start(self) -> _TimedCall:
        self.requested_at = asyncio.get_running_loop().time()
        super().start()
        return self

    async def _send(self, message):
        await super()._send(message)
        now = asyncio.get_running_loop().time()
        if message["type"] == "http.response.start":
            self.started_at = now
        elif message.get("body"):
            self.chunks.append((now, message["body"]))
            if message["body"] == KEEPALIVE:
                self.keepalive.set()


def _chat_body(**extra) -> tuple[str, dict]:
    return "/v1/chat", {"messages": [{"role": "user", "content": "IEA500I"}], "stream": True, **extra}


def _chat_frames(body: bytes) -> list[dict]:
    """The `data:` JSON frames of a chat stream as an OpenAI client reads them: comment lines are
    skipped, and the stream must end with [DONE]."""
    raw = body.decode()
    assert raw.rstrip().endswith("data: [DONE]")
    return [p for _, p in sse_events(raw.rstrip().removesuffix("data: [DONE]"))]


def _chat_text(frames: list[dict]) -> tuple[str, str | None]:
    chunks = [f for f in frames if f.get("choices")]
    text = "".join(c["choices"][0]["delta"].get("content") or "" for c in chunks)
    return text, chunks[-1]["choices"][0]["finish_reason"] if chunks else None


def _normalized(body: bytes) -> bytes:
    """A stream with its per-request id and clock fields fixed, for byte comparison."""
    body = re.sub(rb'"id": "chatcmpl-[0-9a-f]+"', b'"id": "ID"', body)
    body = re.sub(rb'"request_id": "[0-9a-f]+"', b'"request_id": "ID"', body)
    return re.sub(rb'"created": [0-9]+', b'"created": 0', body)


def test_research_stream_gets_a_keepalive_every_interval_until_the_first_answer_token(research_env):
    """A paced model thinks 10 minutes (compressed clock) before its first token: a research-mode
    stream starts at once and, measured from the request, sends a comment at least every
    interval until that token, then none; with the switch on it states its search and its
    planning call as they start and end; the answer an OpenAI client reads is unchanged."""
    env = research_env
    env.setenv("CHAT_STREAM_PROGRESS_ENABLED", "true")

    async def main():
        llm = ThinkingStreamLLM(THINK_S, pause_s=4 * KEEPALIVE_INTERVAL_S)
        async with _serving(env, InstantSearch(), llm):
            call = _TimedCall(*_chat_body(research_mode=True)).start()
            await asyncio.wait_for(call.task, VIRTUAL_BOUND_S)
        assert llm.planning_calls >= 1, "the research stage ran"
        assert call.status == 200 and call.started_at is not None and call.requested_at is not None
        assert call.started_at - call.requested_at < 1.0, "the response starts before the stage"
        first_token = next(i for i, (_, chunk) in enumerate(call.chunks) if b'"content"' in chunk)
        window = [call.requested_at, call.started_at] + [at for at, _ in call.chunks[: first_token + 1]]
        assert window[-1] - call.started_at >= THINK_S, "the first token came after the think time"
        gaps = [b - a for a, b in itertools.pairwise(window)]
        assert max(gaps) <= KEEPALIVE_INTERVAL_S + 1.0, f"a hop saw {max(gaps):.0f} s of silence"
        before = [chunk for _, chunk in call.chunks[:first_token] if chunk == KEEPALIVE]
        assert len(before) >= THINK_S // KEEPALIVE_INTERVAL_S - 1
        after = [chunk for _, chunk in call.chunks[first_token:] if chunk == KEEPALIVE]
        assert after == [], "no keepalive after the first answer token, even across a pause"
        frames = _chat_frames(call.body)
        assert [f["progress"] for f in frames if "progress" in f] == RESEARCH_PROGRESS
        for frame in frames:
            if "progress" in frame:
                assert frame["choices"] == [] and set(frame) == {
                    "id", "object", "created", "model", "choices", "progress"}
        text, finish = _chat_text(frames)
        assert text.startswith(ANSWER_TEXT) and finish == "stop"
        assert "keepalive" not in text and "progress" not in text

    _run_compressed(main)


@pytest.mark.parametrize("surface, enabled", [
    ("answer", "true"), ("console", "true"),
])
def test_streams_outside_the_opted_in_operation_get_no_new_frames(research_env, surface, enabled):
    """Pin: through the same 10-minute silence, the streams that are not chat turns (/v1/answer
    and the console), with the switch on, carry no comment and no progress frame."""
    env = research_env
    env.setenv("CHAT_STREAM_PROGRESS_ENABLED", enabled)
    env.setenv("UI_ENABLED", "true")

    async def main():
        async with _serving(env, InstantSearch(), ThinkingStreamLLM(THINK_S)):
            path, body = _stream_call(surface)
            call = _TimedCall(path, body).start()
            await asyncio.wait_for(call.task, VIRTUAL_BOUND_S)
        assert call.status == 200
        assert b": keepalive" not in call.body and b'"progress"' not in call.body
        assert b"Reissue the command" in call.body

    _run_compressed(main)


@pytest.mark.parametrize("surface, enabled", [
    ("chat", "true"), ("chat", "false"), ("chat-research", "false"),
])
def test_chat_streams_get_the_keepalive_always_and_progress_frames_by_the_switch(
    research_env, surface, enabled,
):
    """Through a 25 s first retrieval and a 10-minute model silence (compressed clock), every
    streaming chat turn, ordinary or research mode, starts at once and is never silent for
    longer than the interval, measured from the request, until its first answer token. With
    the switch off it carries no progress frame; with it on an ordinary turn states its search
    and its answer call."""
    env = research_env
    env.setenv("CHAT_STREAM_PROGRESS_ENABLED", enabled)

    async def main():
        async with _serving(env, _SlowSearch(25.0), ThinkingStreamLLM(THINK_S)):
            extra = {"research_mode": True} if surface == "chat-research" else {}
            call = _TimedCall(*_chat_body(**extra)).start()
            await asyncio.wait_for(call.task, VIRTUAL_BOUND_S)
        assert call.status == 200 and call.started_at is not None and call.requested_at is not None
        assert call.started_at - call.requested_at < 1.0, "the response starts before retrieval"
        first_token = next(i for i, (_, chunk) in enumerate(call.chunks) if b'"content"' in chunk)
        window = [call.requested_at, call.started_at] + [at for at, _ in call.chunks[: first_token + 1]]
        assert window[-1] - call.requested_at >= THINK_S + 25.0
        gaps = [b - a for a, b in itertools.pairwise(window)]
        assert max(gaps) <= KEEPALIVE_INTERVAL_S + 1.0, f"a hop saw {max(gaps):.0f} s of silence"
        assert [c for _, c in call.chunks[first_token:] if c == KEEPALIVE] == []
        frames = _chat_frames(call.body)
        assert [f["progress"] for f in frames if "progress" in f] == ([
            {"step": 1, "kind": "search", "state": "started"},
            {"step": 1, "kind": "search", "state": "done"},
            {"step": 2, "kind": "answering", "state": "started"},
        ] if enabled == "true" else [])
        text, finish = _chat_text(frames)
        assert text.startswith(ANSWER_TEXT) and finish == "stop"

    _run_compressed(main)


def test_buffered_research_answer_never_carries_a_keepalive(research_env):
    """Pin: a buffered research-mode answer with the switch on stays one JSON document."""
    env = research_env
    env.setenv("CHAT_STREAM_PROGRESS_ENABLED", "true")

    async def main():
        async with _serving(env, InstantSearch(), FakeLLM()):
            call = await _Call("/v1/chat", {"messages": [{"role": "user", "content": "IEA500I"}],
                                            "research_mode": True}).start().done()
        assert call.status == 200
        assert b": keepalive" not in call.body and b'"progress"' not in call.body
        assert call.json()["choices"][0]["message"]["content"]

    _run(main)


@pytest.mark.parametrize("research", [False, True])
def test_progress_switch_adds_progress_frames_to_a_chat_stream_and_nothing_else(env, research):
    """What stays identical and what is new on a chat stream. The switch adds progress frames
    and nothing else: with them removed the stream is byte for byte the stream with the switch
    off (ids and clocks normalized), on an ordinary and on a research-mode turn. A turn that
    never waits an interval carries no comment; its content frames, final frame and usage are
    those a client read before, and its frames with content come after every progress frame."""
    if research:
        env.setenv("RESEARCH_MODE_ENABLED", "true")
        env.setenv("REQUEST_DEADLINE_S", "3000")
    bodies = {}
    for enabled in ("false", "true"):
        env.setenv("CHAT_STREAM_PROGRESS_ENABLED", enabled)

        async def main():
            async with _serving(env, InstantSearch(), ThinkingStreamLLM(0.0)):
                extra = {"research_mode": True} if research else {}
                return (await _Call(*_chat_body(**extra)).start().done()).body

        bodies[enabled] = _normalized(asyncio.run(main()))
    assert bodies["true"] != bodies["false"], "the switch adds frames"
    assert b'"progress"' not in bodies["false"] and b": keepalive" not in bodies["false"]
    stripped = re.sub(rb'data: \{[^\n]*"progress"[^\n]*\n\n', b"", bodies["true"])
    assert stripped == bodies["false"], "only progress frames are added"
    assert bodies["true"].rindex(b'"progress"') < bodies["true"].index(b'"content"')
    frames = _chat_frames(bodies["false"])
    text, finish = _chat_text(frames)
    assert text.startswith(ANSWER_TEXT) and finish == "stop" and b"[DONE]" in bodies["false"]
    assert frames[-1]["choices"][0]["verification_state"]


def test_disconnect_during_keepalives_frees_the_slot_and_the_next_stream_completes(research_env):
    env = research_env
    env.setenv("REQUEST_MAX_CONCURRENT", "1")
    env.setenv("CHAT_STREAM_PROGRESS_ENABLED", "true")

    async def main():
        llm = ThinkingStreamLLM(THINK_S)
        async with _serving(env, InstantSearch(), llm):
            stream = _TimedCall(*_chat_body(research_mode=True)).start()
            seen = asyncio.ensure_future(stream.keepalive.wait())
            await asyncio.wait({seen, stream.task}, return_when=asyncio.FIRST_COMPLETED)
            assert stream.keepalive.is_set(), "no keepalive during the model's silence"
            assert app_mod.admission.active == 1
            stream.disconnect()
            await asyncio.wait_for(stream.task, VIRTUAL_BOUND_S)
            await asyncio.wait_for(llm.closed.wait(), VIRTUAL_BOUND_S)
            assert app_mod.admission.active == 0
            env.setattr(app_mod, "llm", ThinkingStreamLLM(0.0))
            following = _TimedCall(*_chat_body()).start()
            await asyncio.wait_for(following.task, VIRTUAL_BOUND_S)
            assert following.status == 200
            text, finish = _chat_text(_chat_frames(following.body))
            assert text.startswith(ANSWER_TEXT) and finish == "stop"
            assert app_mod.admission.active == 0

    _run_compressed(main)


def test_keepalive_interval_is_below_every_hop_idle_limit():
    """The comment must reach each hop before its idle limit: the smallest default a hop falls
    back to is the OpenShift router's 30 s (scripts/openwebui/checks.py)."""
    from tests.helpers_openwebui import docs_pipe

    hop_limits = [30.0, docs_pipe.Pipe.Valves().TIMEOUT_S, 300.0, 600.0]
    assert sse_mod.KEEPALIVE_INTERVAL_S == KEEPALIVE_INTERVAL_S < min(hop_limits)
    assert sse_mod.KEEPALIVE_FRAME.encode() == KEEPALIVE


def test_progress_frames_take_only_the_closed_vocabulary():
    # ADR-0017 D6's kinds: a manuals search, planning, answering, and a source read.
    assert sse_mod.PROGRESS_KINDS == ("search", "planning", "answering", "read")
    assert sse_mod.PROGRESS_STATES == ("started", "done")
    frame = sse_mod.format_openai_progress("chatcmpl-x", "m", 3, "planning", "started")
    assert json.loads(frame.removeprefix("data: "))["progress"] == {
        "step": 3, "kind": "planning", "state": "started"}
    frame = sse_mod.format_openai_progress("chatcmpl-x", "m", 2, "read", "done")
    assert json.loads(frame.removeprefix("data: "))["progress"] == {
        "step": 2, "kind": "read", "state": "done"}
    for step, kind, state in [(0, "planning", "started"), (1, "SYS1.PARMLIB", "done"),
                              (1, "planning", "IEA500I"), (True, "planning", "done")]:
        with pytest.raises(ValueError):
            sse_mod.format_openai_progress("chatcmpl-x", "m", step, kind, state)


def test_stream_progress_switch_defaults_off():
    assert app_mod.Settings(_env_file=None).chat_stream_progress_enabled is False


# ------------------------------------------------------------ mode operation deadline


class _SlowSearch(InstantSearch):
    """Retrieval that takes delay_s before it returns its hit."""

    def __init__(self, delay_s: float) -> None:
        super().__init__()
        self.delay_s = delay_s

    async def __call__(self, *args, **kwargs):
        await asyncio.sleep(self.delay_s)
        return await super().__call__(*args, **kwargs)


class _ModeLLM(FakeLLM):
    """Tool-research model legs: each planning call replies done at once; the answer stream is
    silent for think_s before its first token, or (think_s None) parks after one token until
    cancelled."""

    def __init__(self, think_s: float | None) -> None:
        super().__init__()
        self.think_s = think_s
        self.plans = 0
        self.closed = asyncio.Event()

    def chat(self, messages, *args, **kwargs):
        from mainframe_rag.agent import answer_tools

        if messages[0].content == answer_tools.PLAN_SYSTEM_PROMPT:
            self.plans += 1
            return ChatResult(content='{"done": true}')
        return super().chat(messages, kwargs.get("reasoning_effort"), kwargs.get("temperature"))

    async def chat_stream(self, messages, *args, **kwargs):
        try:
            if self.think_s is None:
                yield {"type": "token", "delta": "Reissue the command", "ttft_ms": 1}
                await asyncio.Event().wait()
            await asyncio.sleep(self.think_s)
            yield {"type": "token", "delta": ANSWER_TEXT, "ttft_ms": 1}
            yield {"type": "done", "finish_reason": "stop", "usage": TokenUsage()}
        finally:
            self.closed.set()


class _IdleBridge:
    def call_tool(self, name, arguments, timeout_s=None):
        raise AssertionError("no read is planned in these tests")

    def close(self) -> None:
        return None


def _mode_on(env, *, mode_deadline_s: float) -> dict[str, str]:
    """Tool research switched on inside a running app, with its own operation deadline
    (0 = unset) and no answer reserve; returns the docs Pipe's headers a mode request needs."""
    from tests.test_chat_api import _ENTRY_SECRET, _PIPE_SECRET, _TOOL_HEADERS

    for name, value in {"zowe_mcp_enabled": True, "zowe_mcp_pipe_secret": _PIPE_SECRET,
                        "tool_research_entry_secret": _ENTRY_SECRET,
                        "tool_research_enabled": True, "tool_research_tools": "dataset_read",
                        "tool_research_answer_reserve_s": 0.0,
                        "research_mode_enabled": True,
                        "tool_research_deadline_s": mode_deadline_s}.items():
        env.setattr(app_mod.settings, name, value)
    env.setattr(app_mod, "zowe_mcp", _IdleBridge())
    env.setattr(app_mod, "tool_catalogue", ("dataset_read",))
    return _TOOL_HEADERS


@pytest.mark.parametrize("mode_deadline_s, completes", [(8.0, True), (0.0, False)])
def test_mode_request_runs_on_its_own_deadline_past_the_request_deadline(env, mode_deadline_s,
                                                                        completes):
    """A tool-research request (ADR-0017 D6) is bounded by the mode's operation deadline instead
    of the request deadline, through its whole stream: retrieval alone and the model's silence
    alone each outlast the request deadline, and the answer completes. With the mode deadline
    unset the same request ends at the request deadline: the response has started, so the
    fixed code and message of the 504 are the stream's one error frame."""
    env.setenv("REQUEST_MAX_CONCURRENT", "1")
    env.setenv("REQUEST_DEADLINE_S", "0.3")

    async def main():
        llm = _ModeLLM(think_s=0.6)
        async with _serving(env, _SlowSearch(0.6), llm):
            headers = _mode_on(env, mode_deadline_s=mode_deadline_s)
            call = await _Call(*_chat_body(tool_research=True), headers=headers).start().done()
            if completes:
                assert call.status == 200
                text, finish = _chat_text(_chat_frames(call.body))
                assert text.startswith(ANSWER_TEXT) and finish == "stop"
                assert b"deadline_exceeded" not in call.body
                assert llm.plans == 1, "the stage measures its time against the mode deadline"
            else:
                assert call.status == 200
                assert [f["error"] for f in _error_frames(call)] == [DEADLINE]
                assert b"Reissue the command" not in call.body
                assert llm.plans == 0
            assert app_mod.admission.active == 0

    _run(main)


@pytest.mark.parametrize("stalls", ["retrieval", "answer"])
def test_mode_deadline_below_the_request_deadline_ends_the_mode_request_first(env, stalls):
    """A mode deadline shorter than the request deadline is the one that ends a mode request:
    before the answer call the frame carries the fixed code and message of the 504 and the
    retrieval in flight is cancelled; during it, the terminal frame of every expired stream."""
    env.setenv("REQUEST_MAX_CONCURRENT", "1")
    env.setenv("REQUEST_DEADLINE_S", "60")

    async def main():
        llm = _ModeLLM(think_s=None)
        search = BlockingSearch() if stalls == "retrieval" else InstantSearch()
        async with _serving(env, search, llm):
            headers = _mode_on(env, mode_deadline_s=1.0)
            started = asyncio.get_running_loop().time()
            call = await _Call(*_chat_body(tool_research=True), headers=headers).start().done()
            assert 0.9 < asyncio.get_running_loop().time() - started < 4.5
            if stalls == "retrieval":
                assert call.status == 200
                assert [f["error"] for f in _error_frames(call)] == [DEADLINE]
                assert search.cancelled == 1
            else:
                assert call.status == 200
                errors = [f["error"] for f in _chat_frames(call.body) if "error" in f]
                # The terminal frame of an expired open stream, as on every other stream.
                assert errors == [{"code": "upstream_error", "message": "stream failed"}]
                assert _chat_text(_chat_frames(call.body))[1] != "stop"
                await asyncio.wait_for(llm.closed.wait(), 5)
            assert app_mod.admission.active == 0

    _run(main)


@pytest.mark.parametrize("path, extra, piped", [
    ("/v1/chat", {"stream": True}, False),
    ("/v1/chat", {"stream": True, "tool_research": False}, True),
    ("/v1/chat", {"stream": True, "research_mode": True}, False),
    ("/v1/chat", {}, False),
    ("/v1/search", None, False),
])
def test_requests_outside_the_mode_keep_the_request_deadline(env, path, extra, piped):
    """The mode's operation deadline bounds mode requests only: with it set far above the
    request deadline, every other request (research mode included) still ends at the request
    deadline with the fixed code and message: the 504 on a buffered route and on search, the
    stream's one error frame on a chat stream, whose response has already started."""
    env.setenv("REQUEST_MAX_CONCURRENT", "1")
    env.setenv("REQUEST_DEADLINE_S", "0.3")

    async def main():
        search = BlockingSearch()
        async with _serving(env, search, _ModeLLM(think_s=0.0)):
            headers = _mode_on(env, mode_deadline_s=60.0)
            body = SEARCH[1] if extra is None else {**CHAT[1], **extra}
            started = asyncio.get_running_loop().time()
            call = await _Call(path, body, headers=headers if piped else None).start().done()
            if extra and extra.get("stream"):
                assert call.status == 200
                assert [f["error"] for f in _error_frames(call)] == [DEADLINE]
            else:
                assert (call.status, call.json()) == (504, DEADLINE)
            assert asyncio.get_running_loop().time() - started < 4
            assert search.cancelled == 1 and app_mod.admission.active == 0

    _run(main)


# ------------------------------------------------------------ tool-research stream keepalive


TOOL_TARGET = "SYS1.DATA.N1"
TOOL_QUERY = "IEA500I reason code 08 KEEPALIVE-QUERY-CANARY"
TOOL_READ_TEXT = "PARM=KEEPALIVE-READ-CANARY\n"
TOOL_THINK_S = 240.0
TOOL_PLAN_S = 6.0
# The scripted turn below: a model-chosen read, a model-written search, then done.
TOOL_SCRIPT = (
    json.dumps({"tool": "dataset_read", "args": {"dataset": TOOL_TARGET}}),
    json.dumps({"tool": "manuals_search", "args": {"query": TOOL_QUERY}}),
    '{"done": true}',
)
# A question whose own words name a dataset, so the deterministic read (step 0) is made too.
TOOL_QUESTION = "What does LFAREA in SYS1.PARMLIB(IEASYS00) mean for IEA500I?"


class _PacedToolLLM(FakeLLM):
    """Tool-research model legs on the loop clock: each planning call takes plan_s and returns
    the next scripted reply; the answer stream is silent for think_s, then sends its first
    token, pauses pause_s and finishes, or (fails) raises instead of a first token."""

    def __init__(self, think_s: float, *, plan_s: float = 0.0, pause_s: float = 0.0,
                 fails: bool = False) -> None:
        super().__init__()
        self.think_s, self.plan_s, self.pause_s, self.fails = think_s, plan_s, pause_s, fails
        self.script = list(TOOL_SCRIPT)
        self.plans = 0
        self.closed = asyncio.Event()

    async def _plan(self) -> ChatResult:
        self.plans += 1
        await asyncio.sleep(self.plan_s)
        return ChatResult(content=self.script.pop(0), finish_reason="stop", usage=TokenUsage())

    def chat(self, messages, *args, **kwargs):
        from mainframe_rag.agent import answer_tools

        if messages[0].content == answer_tools.PLAN_SYSTEM_PROMPT:
            return self._plan()
        return super().chat(messages, kwargs.get("reasoning_effort"), kwargs.get("temperature"))

    async def chat_stream(self, messages, *args, **kwargs):
        try:
            await asyncio.sleep(self.think_s)
            if self.fails:
                raise RuntimeError("model down KEEPALIVE-ERROR-CANARY")
            half = len(ANSWER_TEXT) // 2
            yield {"type": "token", "delta": ANSWER_TEXT[:half], "ttft_ms": 1}
            await asyncio.sleep(self.pause_s)
            yield {"type": "token", "delta": ANSWER_TEXT[half:]}
            yield {"type": "done", "finish_reason": "stop", "usage": TokenUsage()}
        finally:
            self.closed.set()


class _ReadingBridge:
    def call_tool(self, name, arguments, timeout_s=None):
        return {"content": [{"type": "text", "text": TOOL_READ_TEXT}], "isError": False}

    def close(self) -> None:
        return None


def _tools_on(env, *, progress_switch: bool, mode_deadline_s: float = 0.0) -> dict[str, str]:
    """Tool research on with a read and a manuals search to offer, and the stream-progress
    switch (which opts in research-mode streams) as given; returns the Pipe's headers."""
    headers = _mode_on(env, mode_deadline_s=mode_deadline_s)
    env.setattr(app_mod.settings, "tool_research_tools", "dataset_read,manuals_search")
    env.setattr(app_mod, "tool_catalogue", ("dataset_read", "manuals_search"))
    env.setattr(app_mod, "zowe_mcp", _ReadingBridge())
    env.setattr(app_mod.settings, "chat_stream_progress_enabled", progress_switch)
    return headers


def _tool_progress(frames: list[dict]) -> list[dict]:
    """The progress objects of a tool-research stream, checked for their fixed shape: steps
    numbered from 1 without a gap, each stated once as `started` and then once as `done` with
    the same number and kind, the first retrieval first, the answer call (started only) last,
    closed words only. The exact sequence of a scripted stage is pinned on the real clock
    (tests/test_chat_api.py): on the compressed clock a slow worker thread may end the stage
    early, which these tests allow."""
    stated = [f["progress"] for f in frames if "progress" in f]
    for frame in frames:
        if "progress" in frame:
            assert frame["choices"] == [] and set(frame) == {
                "id", "object", "created", "model", "choices", "progress"}
            assert set(frame["progress"]) == {"step", "kind", "state"}
    assert stated[-1] == {"step": stated[-1]["step"], "kind": "answering", "state": "started"}
    pairs = stated[:-1]
    assert len(pairs) % 2 == 0, "every step before the answer call has started and ended"
    for number, (begun, ended) in enumerate(itertools.batched(pairs, 2, strict=True), start=1):
        assert begun == {"step": number, "kind": begun["kind"], "state": "started"}
        assert ended == {"step": number, "kind": begun["kind"], "state": "done"}
        assert begun["kind"] in ("search", "planning", "read")
    assert stated[-1]["step"] == len(pairs) // 2 + 1
    assert stated[0]["kind"] == "search"
    return stated


def _answer_token(chunks: list[tuple[float, bytes]]) -> int:
    """Index of the first chunk that carries model text (the ledger before it is the agent's)."""
    return next(i for i, (_, chunk) in enumerate(chunks) if b"Reissue the command" in chunk)


@pytest.mark.parametrize("progress_switch", [False, True])
@pytest.mark.parametrize("path", ["/v1/chat", "/v1/chat/completions"])
def test_tool_research_stream_gets_keepalives_and_its_steps_until_the_first_answer_token(
    env, path, progress_switch,
):
    """ADR-0017 D6: a tool-research turn whose planning calls take 6 s each and whose model
    thinks 4 minutes (compressed clock) before its first token starts its response at once and
    is never silent for longer than the interval, measured from the request: each step's
    `started` frame is sent when the step starts and its `done` frame when it ends, then a
    comment at least every interval until the first answer token and none after it. The
    agent's own ledger text does not end the comments. The stream-progress switch makes no
    difference. No frame carries a dataset name, the query, the text read or a planning reply."""
    env.setenv("REQUEST_DEADLINE_S", "3000")

    async def main():
        llm = _PacedToolLLM(TOOL_THINK_S, plan_s=TOOL_PLAN_S, pause_s=4 * KEEPALIVE_INTERVAL_S)
        async with _serving(env, InstantSearch(), llm):
            headers = _tools_on(env, progress_switch=progress_switch)
            body = {"messages": [{"role": "user", "content": TOOL_QUESTION}], "stream": True,
                    "tool_research": True}
            call = _TimedCall(path, body, headers=headers).start()
            await asyncio.wait_for(call.task, VIRTUAL_BOUND_S)
        assert call.status == 200 and call.started_at is not None, call.body
        assert call.requested_at is not None
        assert call.started_at - call.requested_at < 1.0, "the response starts before the stage"
        first_token = _answer_token(call.chunks)
        window = [call.requested_at, call.started_at] + [at for at, _ in call.chunks[: first_token + 1]]
        assert window[-1] - call.started_at >= TOOL_THINK_S, "the first token came after the think time"
        gaps = [b - a for a, b in itertools.pairwise(window)]
        assert max(gaps) <= KEEPALIVE_INTERVAL_S + 1.0, f"a hop saw {max(gaps):.0f} s of silence"
        before = [chunk for _, chunk in call.chunks[:first_token] if chunk == KEEPALIVE]
        assert len(before) >= TOOL_THINK_S // KEEPALIVE_INTERVAL_S - 1
        after = [chunk for _, chunk in call.chunks[first_token:] if chunk == KEEPALIVE]
        assert after == [], "no keepalive after the first answer token, even across a pause"
        # The ledger is agent text sent before the model's first token: comments go on after it.
        ledger = next(i for i, (_, chunk) in enumerate(call.chunks) if b"Live reads for this answer" in chunk)
        assert ledger < first_token
        after_ledger = [c for _, c in call.chunks[ledger:first_token] if c == KEEPALIVE]
        assert len(after_ledger) >= TOOL_THINK_S // KEEPALIVE_INTERVAL_S - 1
        frames = _chat_frames(call.body)
        stated = _tool_progress(frames)
        # Step 0 read the dataset the user named: the step after the first retrieval.
        assert stated[2] == {"step": 2, "kind": "read", "state": "started"}
        timed = [(at, json.loads(chunk.decode().removeprefix("data: "))["progress"])
                 for at, chunk in call.chunks if b'"progress"' in chunk]
        sent = [chunk for _, chunk in call.chunks if b'"progress"' in chunk]
        assert [p for _, p in timed] == stated, "one send per progress frame"
        # Live, not replayed: a planning call's two frames are a planning call apart, and
        # the first frame leaves with the headers.
        assert timed[0][0] - call.requested_at < 1.0
        begun = {p["step"]: at for at, p in timed if p["state"] == "started"}
        planned = [at - begun[p["step"]] for at, p in timed
                   if (p["kind"], p["state"]) == ("planning", "done")]
        assert planned and min(planned) >= TOOL_PLAN_S - 0.5, planned
        assert llm.plans == len(planned)
        added = b"".join(sent + before).decode()
        for secret in (TOOL_TARGET, "SYS1", "IEASYS00", "LFAREA", "CANARY", "PARM", "dataset_read",
                       "manuals_search", "args", "IEA500I", "Live reads"):
            assert secret not in added
        text, finish = _chat_text(frames)
        assert text.startswith("Live reads for this answer:") and ANSWER_TEXT in text
        assert finish == "stop" and "keepalive" not in text and '"progress"' not in text

    _run_compressed(main)


# The docs Pipe's status text for each progress pair a tool stage sends, written out here on
# purpose: the Pipe's own table is the thing under test.
PIPE_STEP_TEXTS = {
    ("search", "started"): "Searching the documentation…",
    ("search", "done"): "Searched the documentation",
    ("read", "started"): "Reading a live source…",
    ("read", "done"): "Live read finished",
    ("planning", "started"): "Planning the next step…",
    ("planning", "done"): "Planned the next step",
    ("answering", "started"): "Writing the answer…",
}


def test_the_docs_pipe_shows_every_step_of_a_tool_research_stream_and_no_keepalive(env):
    """ADR-0017 D6, producer to consumer: the bytes the agent's handler sends for a
    tool-research turn whose model thinks 4 minutes (compressed clock), keepalive comments
    and progress frames included, go through the docs Pipe's own stream reader. Each progress
    frame becomes one fixed status, numbered without a gap; a keepalive becomes nothing; the
    content is the agent's ledger and answer."""
    from tests.test_openwebui_docs_pipe import docs_pipe

    env.setenv("REQUEST_DEADLINE_S", "3000")

    async def main():
        llm = _PacedToolLLM(TOOL_THINK_S, plan_s=TOOL_PLAN_S)
        async with _serving(env, InstantSearch(), llm):
            headers = _tools_on(env, progress_switch=False)
            body = {"messages": [{"role": "user", "content": TOOL_QUESTION}], "stream": True,
                    "tool_research": True}
            call = _TimedCall("/v1/chat", body, headers=headers).start()
            await asyncio.wait_for(call.task, VIRTUAL_BOUND_S)
        assert call.status == 200, call.body
        sent = _tool_progress(_chat_frames(call.body))
        assert {"step": 2, "kind": "read", "state": "done"} in sent
        wire = call.body.decode().splitlines()
        assert wire.count(KEEPALIVE.decode().strip()) >= TOOL_THINK_S // KEEPALIVE_INTERVAL_S - 1

        async def lines():
            for line in wire:
                yield line

        shown: list[str] = []

        async def status(text: str) -> None:
            shown.append(text)

        final: dict = {}
        content = "".join([delta async for delta in docs_pipe._deltas(lines(), final, [], status)])
        assert shown == [
            f"Step {p['step']}: {PIPE_STEP_TEXTS[p['kind'], p['state']]}" for p in sent]
        assert content.startswith("Live reads for this answer:") and ANSWER_TEXT in content
        assert final["finish_reason"] == "stop"
        assert "keepalive" not in content + "".join(shown)
        assert '"progress"' not in content

    _run_compressed(main)


def test_tool_research_stream_that_fails_before_any_token_ends_its_keepalives(env):
    """A tool-research answer call that fails after 100 s of silence (compressed clock): the
    comments run until the fixed error frame and stop there; the stream ends, the slot is free."""
    env.setenv("REQUEST_DEADLINE_S", "3000")
    env.setenv("REQUEST_MAX_CONCURRENT", "1")

    async def main():
        llm = _PacedToolLLM(100.0, fails=True)
        async with _serving(env, InstantSearch(), llm):
            headers = _tools_on(env, progress_switch=False)
            call = _TimedCall(*_chat_body(tool_research=True), headers=headers).start()
            await asyncio.wait_for(call.task, VIRTUAL_BOUND_S)
            assert app_mod.admission.active == 0
        assert call.status == 200 and call.started_at is not None
        failed = next(i for i, (_, chunk) in enumerate(call.chunks) if b'"error"' in chunk)
        window = [call.started_at] + [at for at, _ in call.chunks[: failed + 1]]
        assert max(b - a for a, b in itertools.pairwise(window)) <= KEEPALIVE_INTERVAL_S + 1.0
        assert sum(1 for _, chunk in call.chunks[:failed] if chunk == KEEPALIVE) >= 100 // KEEPALIVE_INTERVAL_S - 1
        assert [chunk for _, chunk in call.chunks[failed:] if chunk == KEEPALIVE] == []
        frames = _chat_frames(call.body)
        assert [f["error"] for f in frames if "error" in f] == [
            {"code": "upstream_error", "message": "stream failed"}]
        _tool_progress(frames)
        assert b"CANARY" not in b"".join(
            chunk for _, chunk in call.chunks if b"Live reads" not in chunk)

    _run_compressed(main)


def test_tool_research_deadline_during_keepalives_ends_the_stream_with_the_terminal_frame(env):
    """The mode's operation deadline (100 s here) expires while the answer model is still
    silent: the comments run up to it, the stream ends with the fixed terminal frame of an
    expired stream and no comment after it, the answer call is closed and the slot is free."""
    env.setenv("REQUEST_DEADLINE_S", "3000")
    env.setenv("REQUEST_MAX_CONCURRENT", "1")

    async def main():
        llm = _PacedToolLLM(THINK_S)
        async with _serving(env, InstantSearch(), llm):
            headers = _tools_on(env, progress_switch=False, mode_deadline_s=100.0)
            call = _TimedCall(*_chat_body(tool_research=True), headers=headers).start()
            await asyncio.wait_for(call.task, VIRTUAL_BOUND_S)
            await asyncio.wait_for(llm.closed.wait(), VIRTUAL_BOUND_S)
            assert app_mod.admission.active == 0
        assert call.status == 200 and call.started_at is not None
        ended = next(i for i, (_, chunk) in enumerate(call.chunks) if b'"error"' in chunk)
        window = [call.started_at] + [at for at, _ in call.chunks[: ended + 1]]
        assert 60.0 <= window[-1] - call.started_at <= 101.0, "the mode deadline ended the stream"
        assert max(b - a for a, b in itertools.pairwise(window)) <= KEEPALIVE_INTERVAL_S + 1.0
        assert sum(1 for _, chunk in call.chunks[:ended] if chunk == KEEPALIVE) >= 3
        assert [chunk for _, chunk in call.chunks[ended:] if chunk == KEEPALIVE] == []
        frames = _chat_frames(call.body)
        assert [f["error"] for f in frames if "error" in f] == [
            {"code": "upstream_error", "message": "stream failed"}]
        assert b"Reissue the command" not in call.body
        _tool_progress(frames)

    _run_compressed(main)


def test_tool_research_disconnect_during_keepalives_frees_the_slot_and_the_next_stream_completes(env):
    """A client that leaves while a tool-research stream is sending comments: the answer call is
    closed, the slot is released, and an ordinary stream follows, unchanged."""
    env.setenv("REQUEST_DEADLINE_S", "3000")
    env.setenv("REQUEST_MAX_CONCURRENT", "1")

    async def main():
        llm = _PacedToolLLM(THINK_S)
        async with _serving(env, InstantSearch(), llm):
            headers = _tools_on(env, progress_switch=False)
            stream = _TimedCall(*_chat_body(tool_research=True), headers=headers).start()
            seen = asyncio.ensure_future(stream.keepalive.wait())
            await asyncio.wait({seen, stream.task}, return_when=asyncio.FIRST_COMPLETED)
            assert stream.keepalive.is_set(), "no keepalive during the model's silence"
            assert app_mod.admission.active == 1
            stream.disconnect()
            await asyncio.wait_for(stream.task, VIRTUAL_BOUND_S)
            await asyncio.wait_for(llm.closed.wait(), VIRTUAL_BOUND_S)
            assert app_mod.admission.active == 0
            assert b"Reissue the command" not in stream.body
            env.setattr(app_mod, "llm", ThinkingStreamLLM(0.0))
            following = _TimedCall(*_chat_body()).start()
            await asyncio.wait_for(following.task, VIRTUAL_BOUND_S)
            assert following.status == 200
            assert b": keepalive" not in following.body and b'"progress"' not in following.body
            text, finish = _chat_text(_chat_frames(following.body))
            assert text.startswith(ANSWER_TEXT) and finish == "stop"
            assert app_mod.admission.active == 0

    _run_compressed(main)


@pytest.mark.parametrize("surface", ["chat", "chat-research"])
def test_tool_research_on_leaves_other_streams_without_new_frames(env, surface):
    """Pin: with tool research on, a stream that does not ask for it (an ordinary one, or a
    research-mode one with the stream-progress switch off) carries no progress frame through a
    10-minute silence: only the comments every streaming chat turn has."""
    env.setenv("REQUEST_DEADLINE_S", "3000")

    async def main():
        async with _serving(env, InstantSearch(), ThinkingStreamLLM(THINK_S)):
            _tools_on(env, progress_switch=False)
            extra = {"research_mode": True} if surface == "chat-research" else {}
            call = _TimedCall(*_chat_body(**extra)).start()
            await asyncio.wait_for(call.task, VIRTUAL_BOUND_S)
        assert call.status == 200
        assert b'"progress"' not in call.body
        assert call.body.count(KEEPALIVE) >= THINK_S // KEEPALIVE_INTERVAL_S - 1
        stripped = call.body.replace(KEEPALIVE, b"")
        assert b"keepalive" not in stripped and b"Reissue the command" in stripped

    _run_compressed(main)


# ------------------------------------------------------------ stream-first chat turns
#
# A streaming chat turn starts its response once the request is validated and admitted; every
# wait on the model, the embedder, Qdrant or the z/OS bridge is inside the stream, and a failure
# there is the stream's one error frame with the code and message its HTTP error has.

UPSTREAM = {"code": "upstream_error", "message": "retrieval failed"}
SEARCH_ASK = json.dumps({"tool": "manuals_search", "args": {"query": TOOL_QUERY}})
READ_ASK = json.dumps({"tool": "dataset_read", "args": {"dataset": TOOL_TARGET}})


class _ScriptLLM(FakeLLM):
    """Scripted planning replies (the last one repeats), each after `plan_s`; an answer stream
    that completes at once. Counts planning calls, their cancellations and answer streams."""

    def __init__(self, *script: str, plan_s: float = 0.0) -> None:
        super().__init__()
        self.script = list(script) or ['{"done": true}']
        self.plan_s = plan_s
        self.plans = self.cancelled = self.streams = 0

    async def _plan(self) -> ChatResult:
        self.plans += 1
        try:
            await asyncio.sleep(self.plan_s)
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        reply = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        return ChatResult(content=reply, finish_reason="stop", usage=TokenUsage())

    def chat(self, messages, *args, **kwargs):
        from mainframe_rag.agent import answer_tools

        if messages[0].content == answer_tools.PLAN_SYSTEM_PROMPT:
            return self._plan()
        return super().chat(messages, kwargs.get("reasoning_effort"), kwargs.get("temperature"))

    async def chat_stream(self, messages, *args, **kwargs):
        self.streams += 1
        yield {"type": "token", "delta": ANSWER_TEXT, "ttft_ms": 1}
        yield {"type": "done", "finish_reason": "stop", "usage": TokenUsage()}


class _PhasedSearch:
    """Retrieval double: call number `at` (1 = the first retrieval) does `then`: parks until
    released ("block"), raises ("fail"), is refused by the embedder ("refuse"), raises a
    cancellation nobody asked for ("cancelled"), parks and is slow to unwind when cancelled
    ("linger"), or parks and, once cancelled, takes `unwind_s` and then fails ("stall"). Every
    other call returns one hit; a later call returns a new one, so a model-written search adds
    an excerpt."""

    def __init__(self, at: int = 0, then: str = "block", unwind_s: float = 0.4) -> None:
        self.at, self.then, self.unwind_s = at, then, unwind_s
        self.calls = self.cancelled = 0
        self.gate = asyncio.Event()
        self.unwound = asyncio.Event()

    async def __call__(self, *args, **kwargs):
        self.calls += 1
        number = self.calls
        if number == self.at:
            if self.then == "fail":
                raise RuntimeError("qdrant said STREAM-FIRST-ERROR-CANARY")
            if self.then == "refuse":
                raise EmbedInputTooLarge(100, 150, 1)
            if self.then == "cancelled":
                raise asyncio.CancelledError
            try:
                await self.gate.wait()
            except asyncio.CancelledError:
                self.cancelled += 1
                if self.then in ("linger", "stall"):
                    with contextlib.suppress(asyncio.CancelledError):
                        await asyncio.sleep(self.unwind_s)
                self.unwound.set()
                if self.then == "stall":
                    raise RuntimeError("qdrant said STREAM-FIRST-ERROR-CANARY") from None
                raise
        hit = _hit() if number == 1 else _hit().model_copy(update={"chunk_id": f"later-{number}"})
        return [hit], "identifier", {"embed_ms": 1, "qdrant_ms": 2}


class _Feedback:
    def __init__(self) -> None:
        self.records: list[object] = []

    def submit(self, record) -> None:
        self.records.append(record)


def _capture_logs(caplog) -> None:
    """Put pytest's log capture back on the root logger: the lifespan, entered inside the
    test call, configures logging and drops the handler pytest had installed."""
    import logging

    logging.getLogger().addHandler(caplog.handler)
    caplog.set_level(logging.INFO)


def _accounting(env, caplog):
    """A function returning, and clearing, what the requests since its last call left behind:
    RED records with their label sets, the agent's warning and error log lines (ids and numbers
    scrubbed), and each chat root span's status, events and abort marks. Call it inside
    `_serving`: the lifespan installs its own tracer and log handlers."""
    import logging

    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    provider, exporter = TracerProvider(), InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    env.setattr(app_mod, "tracer", provider.get_tracer("test"))
    _capture_logs(caplog)
    records: list[tuple] = []
    real_record = app_mod.record_request

    def spy_record(endpoint, outcome, *args, **kwargs):
        labels = {k: v for k, v in sorted(kwargs.items()) if k != "elapsed_s" and v is not None}
        records.append((endpoint, outcome, args, labels))
        return real_record(endpoint, outcome, *args, **kwargs)

    env.setattr(app_mod, "record_request", spy_record)

    def take() -> dict:
        logs = [(r.levelname, re.sub(r'"request_id": "[^"]*"|\d+(\.\d+)?', "#", r.getMessage()))
                for r in caplog.records if r.name == "agent" and r.levelno >= logging.WARNING]
        spans = [(s.status.status_code.name, s.status.description,
                  [(e.name, dict(e.attributes or {})) for e in s.events],
                  sorted(k for k in (s.attributes or {}) if k.endswith("_aborted")))
                 for s in exporter.get_finished_spans() if s.name == "v1.chat"]
        audits = [json.loads(r.getMessage()) for r in caplog.records
                  if '"live_fetch"' in r.getMessage()]
        left = {"red": list(records), "logs": logs, "spans": spans, "audits": audits}
        records.clear()
        exporter.clear()
        caplog.clear()
        return left

    return take


def _tool_body(question: str = "IEA500I") -> tuple[str, dict]:
    return "/v1/chat", {"messages": [{"role": "user", "content": question}], "stream": True,
                        "tool_research": True}


def _error_frames(call: _Call) -> list[dict]:
    """The error frames of a failed stream, after checking its end: the error frame is the last
    frame, [DONE] follows it, and nothing (no comment either) follows that."""
    raw = call.body.decode()
    assert raw.endswith("data: [DONE]\n\n"), raw[-200:]
    frames = _chat_frames(call.body)
    assert frames and "error" in frames[-1], frames[-1:]
    tail = raw[raw.rindex('data: {"error"'):]
    assert tail.count("\n\n") == 2 and ": keepalive" not in tail
    assert all("error" in f or "progress" in f for f in frames), "no answer frame"
    return [f for f in frames if "error" in f]


def test_tool_research_response_starts_before_the_first_retrieval(env):
    """The headers and the first step's frame are sent while the first retrieval is still held
    open: nothing that waits on the embedder or Qdrant runs before the response starts."""
    async def main():
        search, llm = _PhasedSearch(at=1), _ScriptLLM()
        async with _serving(env, search, llm):
            headers = _tools_on(env, progress_switch=False)
            call = _TimedCall(*_tool_body(), headers=headers).start()
            await _until(lambda: search.calls == 1 and call.chunks, "the first frame")
            assert call.status == 200 and not search.gate.is_set()
            assert [f["progress"] for f in sse_frames(call.body)] == [
                {"step": 1, "kind": "search", "state": "started"}]
            assert llm.plans == 0 and llm.streams == 0
            search.gate.set()
            await call.done()
            text, finish = _chat_text(_chat_frames(call.body))
            assert ANSWER_TEXT in text and finish == "stop"
            assert app_mod.admission.active == 0

    _run(main)


def sse_frames(body: bytes) -> list[dict]:
    """The `data:` JSON frames received so far of a stream that may still be open."""
    return [json.loads(line[5:]) for line in body.decode().splitlines()
            if line.startswith("data:") and line[5:].strip() != "[DONE]"]


@pytest.mark.parametrize("failure", ["retrieval", "refusal", "deadline", "search", "search-refusal"])
def test_failed_tool_research_stream_is_the_http_errors_code_message_and_record(env, caplog, failure):
    """A tool-research turn that fails after its response started (the first retrieval fails,
    is refused by the embedder or outlasts the deadline; a model-written search fails or is
    refused) ends with exactly one error frame, then [DONE]. The frame carries the code and
    message of the HTTP error a buffered request gets for the same failure, and the turn leaves
    the same RED record and label set, the same warning and error log lines and the same root
    span status. No answer call, no feedback record, the slot is free, and the next
    tool-research turn and the next ordinary turn are served."""
    env.setenv("REQUEST_MAX_CONCURRENT", "1")
    env.setenv("REQUEST_DEADLINE_S", "0.4" if failure == "deadline" else "30")
    then = {"retrieval": "fail", "search": "fail", "refusal": "refuse", "search-refusal": "refuse",
            "deadline": "block"}[failure]
    later = failure.startswith("search")

    async def main():
        feedback = _Feedback()
        async with _serving(env, _PhasedSearch(at=1, then=then)):
            take = _accounting(env, caplog)
            env.setattr(app_mod, "feedback", feedback)
            # The buffered request: the HTTP error whose code, message and record are the rule.
            buffered = await _Call(*CHAT).start().done()
            expected = take()
            status = {"retrieval": 502, "search": 502, "refusal": 422, "search-refusal": 422,
                      "deadline": 504}[failure]
            assert buffered.status == status and len(expected["red"]) == 1, buffered.body
            assert set(expected["red"][0][3]) <= {"query_class"}, "no label but the default class"
            assert len(expected["spans"]) == 1 and expected["logs"]

            search = _PhasedSearch(at=2 if later else 1, then=then)
            llm = _ScriptLLM(SEARCH_ASK, '{"done": true}')
            env.setattr(app_mod, "retrieve_search", search)
            env.setattr(app_mod, "llm", llm)
            headers = _tools_on(env, progress_switch=False)
            call = await _TimedCall(*_tool_body(), headers=headers).start().done()
            assert call.status == 200 and call.headers["content-type"].startswith("text/event-stream")
            assert _error_frames(call) == [
                {"error": buffered.json(), "verification_state": "generation_incomplete"}]
            left = take()
            audits = left.pop("audits")
            expected.pop("audits")
            assert left == expected
            assert [(a["step"], a["source"], a["degraded"]) for a in audits] == (
                [(1, "manuals", "upstream_error")] if later else [])
            stated = [f["progress"] for f in _chat_frames(call.body) if "progress" in f]
            assert stated[-1]["state"] == "started", "the failed step is never stated as ended"
            assert llm.streams == 0 and llm.plans == (1 if later else 0)
            assert feedback.records == [] and app_mod.admission.active == 0
            assert b"CANARY" not in call.body and "CANARY" not in json.dumps(left)

            # The next ordinary operations, each recorded once.
            env.setattr(app_mod, "retrieve_search", InstantSearch())
            env.setattr(app_mod, "llm", _ScriptLLM())
            again = await _TimedCall(*_tool_body(), headers=headers).start().done()
            assert _chat_text(_chat_frames(again.body))[1] == "stop"
            plain = await _Call(*_chat_body()).start().done()
            assert _chat_text(_chat_frames(plain.body))[1] == "stop"
            after = take()
            assert [r[1] for r in after["red"]] == ["ok", "ok"] and len(feedback.records) == 2
            assert [s[0] for s in after["spans"]] == ["UNSET", "UNSET"]
            assert app_mod.admission.active == 0

    _run(main)


# The Open WebUI lane's slow-model check (scripts/openwebui: stream_probe.py times a stream on the
# client's side of the socket, checks.py judges it) on the handler's own streams.


def _lane(name: str):
    """A module of the Open WebUI lane, loaded from its file as the lane runs it."""
    import importlib.util
    import sys

    path = Path(__file__).resolve().parent.parent / "scripts" / "openwebui" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"paced_lane_{name}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _as_read(call: _TimedCall) -> tuple[float, list[tuple[float, bytes]]]:
    """A timed call as the lane's probe reads a stream: the seconds from the request to the
    headers, and (seconds, line) for each line of each send."""
    assert call.requested_at is not None and call.started_at is not None
    zero = call.requested_at
    return call.started_at - zero, [
        (at - zero, line) for at, chunk in call.chunks for line in chunk.splitlines() if line]


def _line(lines: list[tuple[float, bytes]], part: bytes) -> int:
    """Index of the first line that holds `part`."""
    return next(i for i, (_, line) in enumerate(lines) if part in line)


def _frame_line(payload: dict) -> bytes:
    return b"data: " + json.dumps(payload).encode()


LANE_STREAM_S = 4 * KEEPALIVE_INTERVAL_S


def test_the_lanes_slow_model_check_passes_the_handlers_tool_stream_and_names_each_broken_one(env):
    """The lane's probe and checks, given the lines and send times of the handler's own
    tool-research stream (planning calls of 6 s, a model that thinks 4 minutes and pauses a
    minute mid-answer, compressed clock): the response start, the silence, the steps and the
    answer all pass. Each way the product could be wrong, made by changing that recording
    alone, fails the check that states it and no other: a late start; no comment after the
    agent's ledger, none at all, one after the first model token, a comment that is not the
    keepalive; the steps replayed just before the answer, a step that never ends, a progress
    frame that carries a text; a stream without [DONE], without its final frame, without the
    validated citations, with the answer in one burst, or with an error frame."""
    env.setenv("REQUEST_DEADLINE_S", "3000")
    probe, checks = _lane("stream_probe"), _lane("checks")
    assert (probe.KEEPALIVE + b"\n\n").decode() == sse_mod.KEEPALIVE_FRAME
    assert checks.KEEPALIVE_INTERVAL_S == sse_mod.KEEPALIVE_INTERVAL_S == KEEPALIVE_INTERVAL_S
    assert (probe.KINDS, probe.STATES) == (sse_mod.PROGRESS_KINDS, sse_mod.PROGRESS_STATES)

    async def main():
        llm = _PacedToolLLM(TOOL_THINK_S, plan_s=TOOL_PLAN_S, pause_s=LANE_STREAM_S)
        async with _serving(env, InstantSearch(), llm):
            headers = _tools_on(env, progress_switch=False)
            call = _TimedCall(*_tool_body(TOOL_QUESTION), headers=headers).start()
            await asyncio.wait_for(call.task, VIRTUAL_BOUND_S)
        assert call.status == 200, call.body
        headers_s, lines = _as_read(call)
        kinds = tuple(p["kind"] for p in _tool_progress(_chat_frames(call.body)) if p["state"] == "started")
        good = {"start": True, "silence": True, "steps": True, "answer": True}

        def judged(read: list[tuple[float, bytes]], started_s: float = headers_s) -> dict[str, bool]:
            turn = {"status": 200, **probe.summarize(started_s, read)}
            made = [checks.check_stream_start("t", turn), checks.check_stream_silence("t", turn, TOOL_THINK_S),
                    checks.check_stream_steps("t", turn, kinds, TOOL_PLAN_S),
                    checks.check_stream_answer("t", turn, LANE_STREAM_S, "tool")]
            return {verdict.name.removeprefix("paced-t-"): verdict.ok for verdict in made}

        assert judged(lines) == good
        ledger, token = _line(lines, b"Live reads for this answer"), _line(lines, b"Reissue the command")
        token_at, comment = lines[token][0], KEEPALIVE.strip()
        before, after = lines[:token], lines[token:]
        stated = [line for line in before if b'"progress"' in line[1]]
        step_one = json.loads(stated[0][1].removeprefix(b"data: "))
        step_one["progress"]["query"] = "IEA500I"
        broken = [
            ("start", lines, 5.0),
            ("silence", [w for i, w in enumerate(lines) if not (ledger < i < token and w[1] == comment)], headers_s),
            ("silence", [w for w in lines if w[1] != comment], headers_s),
            ("silence", [*lines[:token + 1], (token_at + 1.0, comment), *lines[token + 1:]], headers_s),
            ("silence", [*before, (token_at - 0.01, b": still thinking"), *after], headers_s),
            ("steps", [*(w for w in before if w not in stated), *((token_at - 0.01, w[1]) for w in stated), *after],
             headers_s),
            ("steps", [w for i, w in enumerate(lines) if i != _line(lines, b'"state": "done"')], headers_s),
            ("steps", [(w[0], _frame_line(step_one)) if w is stated[0] else w for w in lines], headers_s),
            ("answer", lines[:-1], headers_s),
            ("answer", [w for w in lines if b'"finish_reason": "stop"' not in w[1]], headers_s),
            ("answer", [w for w in lines if b"**Citations:**" not in w[1]], headers_s),
            ("answer", [*before, *((token_at, line) for _, line in after)], headers_s),
            ("answer", [*lines[:-1], (lines[-1][0], _frame_line({"error": UPSTREAM})), lines[-1]], headers_s),
        ]
        for number, (failing, read, started_s) in enumerate(broken):
            assert lines[-1][1] == b"data: [DONE]" and read != lines or started_s != headers_s
            assert judged(read, started_s) == {**good, failing: False}, (number, failing)

    _run_compressed(main)


def test_the_lanes_checks_tell_its_scripted_tool_turn_from_the_one_whose_search_fails(env):
    """The lane's own tool-research turn through the handler (real clock): the question names
    a dataset, the planner asks for one search and then ends the stage. The checks find
    exactly those steps, one complete read and one search, and the docs Pipe shows the texts
    the lane expects in Open WebUI. The same turn with the model-written search failing is
    the lane's failed turn: one error frame with the fixed code and message, then [DONE];
    the Pipe shows the steps up to that search. Neither passes as the other, and a failed
    stream with a second error frame, answer text, a frame after the error, no [DONE],
    another code or message, or the failed step stated as ended does not pass."""
    from tests.test_openwebui_docs_pipe import docs_pipe

    env.setenv("REQUEST_DEADLINE_S", "30")
    probe, checks = _lane("stream_probe"), _lane("checks")
    assert checks.STREAM_FAILURE == UPSTREAM
    assert checks.PIPE_FAILED == docs_pipe.FAILED and checks.PIPE_STEP == docs_pipe.PROGRESS
    assert docs_pipe.ERROR_MESSAGES["upstream_error"] == checks.PIPE_FAILURE_TEXT
    shown_texts = {key: text for key, text in docs_pipe.PROGRESS_TEXTS.items() if key != ("answering", "done")}
    assert shown_texts == checks.PIPE_STEP_TEXTS

    async def shown_by_the_pipe(call: _TimedCall) -> list[str]:
        async def wire():
            for line in call.body.decode().splitlines():
                yield line

        shown: list[str] = []

        async def status(text: str) -> None:
            shown.append(text)

        with contextlib.suppress(docs_pipe._Failure):
            async for _ in docs_pipe._deltas(wire(), {}, [], status):
                pass
        return shown

    async def main():
        async with _serving(env, InstantSearch()):
            headers = _tools_on(env, progress_switch=False)

            async def ask(search) -> tuple[_TimedCall, dict]:
                env.setattr(app_mod, "retrieve_search", search)
                env.setattr(app_mod, "llm", _ScriptLLM(SEARCH_ASK, '{"done": true}'))
                call = await _TimedCall(*_tool_body(TOOL_QUESTION), headers=headers).start().done()
                assert call.status == 200, call.body
                return call, {"status": 200, **probe.summarize(*_as_read(call))}

            call, answered = await ask(_PhasedSearch())
            steps = checks.check_stream_steps("t", answered, checks.TOOL_TURN_STEPS)
            assert steps.ok and steps.detail["steps"] == list(checks.TOOL_TURN_STEPS), steps.detail
            calls = checks.check_stream_calls("t", answered)
            assert calls.ok and calls.detail["tool_research"]["stop_reason"] == "model_done", calls.detail
            assert answered["ledger"] is True and answered["cited_lines"] == answered["citations"] == 1
            assert await shown_by_the_pipe(call) == checks.pipe_step_texts(checks.TOOL_TURN_STEPS)
            assert not checks.check_stream_failed("t", answered).ok
            assert not checks.check_stream_steps("t", answered, checks.TOOL_FAILED_STEPS).ok
            assert checks.tool_turn_steps(answered) == checks.TOOL_TURN_STEPS

            # A search that returns only what the turn already holds ends the stage itself:
            # no second planning call, and the final frame's stop reason names the steps.
            call, nothing_new = await ask(InstantSearch())
            fewer = checks.tool_turn_steps(nothing_new)
            assert fewer == checks.TOOL_STEPS_BY_STOP["no_new_hits"] != checks.TOOL_TURN_STEPS
            steps = checks.check_stream_steps("t", nothing_new, fewer)
            assert steps.ok and steps.detail["steps"] == list(fewer), steps.detail
            calls = checks.check_stream_calls("t", nothing_new)
            assert calls.ok and calls.detail["tool_research"]["stop_reason"] == "no_new_hits", calls.detail
            assert await shown_by_the_pipe(call) == checks.pipe_step_texts(fewer)
            assert not checks.check_stream_steps("t", nothing_new, checks.TOOL_TURN_STEPS).ok
            assert not checks.check_stream_steps("t", answered, fewer).ok

            call, failed = await ask(_PhasedSearch(at=2, then="fail"))
            verdict = checks.check_stream_failed("t", failed)
            assert verdict.ok, verdict.detail
            assert await shown_by_the_pipe(call) == checks.pipe_step_texts(checks.TOOL_FAILED_STEPS)
            assert not checks.check_stream_calls("t", failed).ok
            assert not checks.check_stream_answer("t", failed, 2.0, "tool").ok
            assert not checks.check_stream_steps("t", failed, checks.TOOL_TURN_STEPS).ok

            started_s, lines = _as_read(call)
            error = _line(lines, b'"error"')
            assert [line for _, line in lines[error:]] == [_frame_line({
                "error": UPSTREAM, "verification_state": "generation_incomplete"}), b"data: [DONE]"]
            at = lines[error][0]
            text = _frame_line({"choices": [{"index": 0, "delta": {"content": "IEA500I"}, "finish_reason": None}]})
            ended = _frame_line({"id": "x", "object": "chat.completion.chunk", "created": 0, "model": "m",
                                 "choices": [], "progress": {"step": 4, "kind": "search", "state": "done"}})
            for number, read in enumerate([
                [*lines[:error], lines[error], *lines[error:]],
                [*lines[:error], (at, text), *lines[error:]],
                [*lines[:error + 1], (at, ended), lines[-1]],
                lines[:-1],
                [(w[0], w[1].replace(b"upstream_error", b"internal_error")) for w in lines],
                [(w[0], w[1].replace(b"retrieval failed", b"qdrant said no")) for w in lines],
                [*lines[:error], (at, ended), *lines[error:]],
            ]):
                assert not checks.check_stream_failed("t", {"status": 200, **probe.summarize(started_s, read)}).ok, number
            for key, value in (("status", 502), ("headers_s", 4.0), ("error", "silence")):
                assert not checks.check_stream_failed("t", {**failed, key: value}).ok, key

    _run(main)


class _StandInPlanner(_ScriptLLM):
    """Planning calls answered by the model stand-in's own planner (scripts/mock_vllm.py), from
    the handler's planning messages as the gateway hands them on: role and content."""

    def __init__(self, stand_in) -> None:
        super().__init__()
        self.stand_in = stand_in
        self.unscripted = 0

    async def _planned(self, messages) -> ChatResult:
        self.plans += 1
        wire = [{"role": m.role, "content": m.content} for m in messages]
        kind = self.stand_in._plan_kind(wire)
        if kind is None:
            self.unscripted += 1
        content = "An ordinary answer." if kind is None else self.stand_in._plan_content(kind, wire)
        return ChatResult(content=content, finish_reason="stop", usage=TokenUsage())

    def chat(self, messages, *args, **kwargs):
        from mainframe_rag.agent import answer_tools

        if messages[0].content == answer_tools.PLAN_SYSTEM_PROMPT:
            return self._planned(messages)
        return super().chat(messages, *args, **kwargs)


class _QueriedSearch:
    """Retrieval double that keeps each query as it received it and fails the one that
    carries REFUSED (any case), as the stand-in embedder does; a later call adds a hit."""

    def __init__(self, refused: str) -> None:
        self.refused = refused.lower()
        self.queries: list[str] = []

    async def __call__(self, client, embedder, collection, query, *args, **kwargs):
        self.queries.append(query)
        if self.refused in query.lower():
            raise RuntimeError("the embedder refused the input")
        number = len(self.queries)
        hit = _hit() if number == 1 else _hit().model_copy(update={"chunk_id": f"later-{number}"})
        return [hit], "identifier", {"embed_ms": 1, "qdrant_ms": 2}


def test_the_stand_ins_planner_makes_the_lanes_tool_turn_and_its_failing_query_reaches_the_embedder(env):
    """The lane's two tool-research questions through the handler, the model stand-in's own
    planner answering the handler's planning calls. The marked question: one read, the
    stand-in's query to the search as written, the stage ended by the planner; the lane's
    checks pass. With the fault marker: the search receives the query with the stand-in
    embedder's refusal token, the retrieval code hands that query to the embedder with the
    token in it, and the turn is the lane's failed turn. No planning call goes unscripted."""
    import importlib.util

    from mainframe_rag.retrieve import query as retrieve_query

    env.setenv("REQUEST_DEADLINE_S", "30")
    for key, value in (("MOCK_PACED_MARKER", "ZQPACEDSTANDIN"), ("MOCK_PACED_FAULT_MARKER", "ZQFAILSEARCH"),
                       ("MOCK_PACED_PLAN_MS", "0")):
        env.setenv(key, value)
    spec = importlib.util.spec_from_file_location(
        "paced_lane_mock_vllm", Path(__file__).resolve().parent.parent / "scripts" / "mock_vllm.py")
    assert spec is not None and spec.loader is not None
    stand_in = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(stand_in)
    token = stand_in.EMBED_FAULT_TOKEN
    probe, checks = _lane("stream_probe"), _lane("checks")
    question = f"{TOOL_QUESTION} ZQPACEDSTANDIN"

    async def main():
        async with _serving(env, InstantSearch()):
            headers = _tools_on(env, progress_switch=False)

            async def ask(text: str) -> tuple[_QueriedSearch, _StandInPlanner, dict]:
                search, llm = _QueriedSearch(token), _StandInPlanner(stand_in)
                env.setattr(app_mod, "retrieve_search", search)
                env.setattr(app_mod, "llm", llm)
                call = await _TimedCall(*_tool_body(text), headers=headers).start().done()
                assert call.status == 200, call.body
                assert llm.unscripted == 0
                return search, llm, {"status": 200, **probe.summarize(*_as_read(call))}

            search, llm, good = await ask(question)
            assert search.queries[1:] == [stand_in.PLAN_QUERY] and llm.plans == 2
            assert checks.tool_turn_steps(good) == checks.TOOL_TURN_STEPS
            steps = checks.check_stream_steps("t", good, checks.TOOL_TURN_STEPS)
            assert steps.ok and checks.check_stream_calls("t", good).ok, steps.detail

            search, llm, failed = await ask(f"{question} ZQFAILSEARCH")
            assert search.queries[1:] == [f"{stand_in.PLAN_QUERY} {token}"] and llm.plans == 1
            assert token not in search.queries[0]
            verdict = checks.check_stream_failed("t", failed)
            assert verdict.ok, verdict.detail

            # The real retrieval, at the serving settings, hands that query to the embedder
            # with the token in it (whatever expansion or split it applies first).
            embedded: list[str] = []

            class _Embedder:
                def dense_query(self, queries: list[str]) -> list[list[float]]:
                    embedded.extend(queries)
                    raise RuntimeError("refused by the stand-in embedder")

                def sparse_query(self, queries: list[str]) -> list[tuple[list[int], list[float]]]:
                    return [([], []) for _ in queries]

            with pytest.raises(RuntimeError, match="refused by the stand-in embedder"):
                await retrieve_query.async_search(None, _Embedder(), "c", search.queries[1], settings=app_mod.settings)
            assert embedded and any(token.lower() in leg.lower() for leg in embedded)

    _run(main)


@pytest.mark.parametrize("kind", ["tool", "ordinary"])
def test_unexpected_fault_before_the_answer_is_the_fixed_internal_frame(env, caplog, kind):
    """A programming fault inside the stream, before the answer call, on a tool-research turn
    and on an ordinary one: one error frame with the
    fixed `internal` code and message, then [DONE]; one `unhandled` log line, the root span
    marked, the outcome `internal`; no exception text anywhere a client or a label can see."""
    async def main():
        llm = _ScriptLLM()
        async with _serving(env, InstantSearch(), llm):
            take = _accounting(env, caplog)
            headers = _tools_on(env, progress_switch=False)

            async def broken(*args, **kwargs):
                raise RuntimeError("stage broke STREAM-FIRST-ERROR-CANARY")

            if kind == "tool":
                env.setattr(app_mod, "_attach_tool_research", broken)
                call = await _TimedCall(*_tool_body(), headers=headers).start().done()
            else:
                env.setattr(app_mod, "_attach_zos_observation", broken)
                call = await _TimedCall(*_chat_body()).start().done()
            assert call.status == 200
            assert _error_frames(call) == [
                {"error": {"code": "internal", "message": "internal error"},
                 "verification_state": "generation_incomplete"}]
            left = take()
            assert [(r[0], r[1], r[3]) for r in left["red"]] == [("chat", "internal", {})]
            assert [(level, "unhandled" in line, "RuntimeError" in line)
                    for level, line in left["logs"]] == [("ERROR", True, True)]
            assert [s[:2] for s in left["spans"]] == [("ERROR", "RuntimeError")]
            assert b"CANARY" not in call.body and "CANARY" not in json.dumps(left["logs"])
            assert llm.streams == 0 and app_mod.admission.active == 0

    _run(main)


def test_deadline_frame_follows_the_end_of_work_that_is_slow_to_unwind(env):
    """The deadline passes during a first retrieval that takes 0.4 s to unwind once cancelled:
    the retrieval has ended before the deadline frame is sent, the frame and [DONE] are still
    delivered, and no planning call or search starts afterwards."""
    env.setenv("REQUEST_DEADLINE_S", "0.3")

    async def main():
        search, llm = _PhasedSearch(at=1, then="linger"), _ScriptLLM()
        async with _serving(env, search, llm):
            headers = _tools_on(env, progress_switch=False)
            call = _TimedCall(*_tool_body(), headers=headers).start()
            await _until(lambda: b'"error"' in call.body, "the deadline frame")
            assert search.unwound.is_set(), "the frame was sent while the retrieval was still unwinding"
            await call.done()
            assert [f["error"] for f in _error_frames(call)] == [DEADLINE]
            await asyncio.sleep(0.1)
            assert (search.calls, llm.plans, llm.streams) == (1, 0, 0)
            assert app_mod.admission.active == 0

    _run(main)


@pytest.mark.parametrize("during", ["retrieval", "search"])
def test_tool_research_disconnect_during_a_search_ends_the_request_at_once(env, caplog, during):
    """A client that leaves during the first retrieval or a model-written search: the search is
    cancelled and the request ends within a second, nothing is written after the disconnect,
    no further planning call, search or answer call is made, and the turn is recorded as a
    disconnect before the response (no answer was being written). A model-written search that
    was started has its one audit line. The next turn is served."""
    env.setenv("REQUEST_MAX_CONCURRENT", "1")
    at = 1 if during == "retrieval" else 2

    async def main():
        search, llm = _PhasedSearch(at=at), _ScriptLLM(SEARCH_ASK)
        async with _serving(env, search, llm):
            take = _accounting(env, caplog)
            headers = _tools_on(env, progress_switch=False)
            call = _TimedCall(*_tool_body(), headers=headers).start()
            await _until(lambda: search.calls == at and call.chunks, "the search is in flight")
            written = len(call.chunks)
            left_at = asyncio.get_running_loop().time()
            call.disconnect()
            await call.done()
            assert asyncio.get_running_loop().time() - left_at < 1.0
            await asyncio.sleep(0.2)
            assert len(call.chunks) == written and b'"error"' not in call.body
            assert (search.calls, search.cancelled, llm.streams) == (at, 1, 0)
            assert llm.plans == (0 if during == "retrieval" else 1)
            left = take()
            assert [(r[1], r[3]) for r in left["red"]] == [
                ("client_disconnect", {"query_class": "unknown"})]
            assert [(level, '"outcome": "client_disconnect"' in line, "answer_alert" in line)
                    for level, line in left["logs"]] == [("WARNING", True, False)]
            assert left["spans"] == [("UNSET", None, [], ["rag.request_aborted"])]
            assert [(a["step"], a["source"], a["degraded"]) for a in left["audits"]] == (
                [] if during == "retrieval" else [(1, "manuals", "timeout")])
            assert app_mod.admission.active == 0
            env.setattr(app_mod, "retrieve_search", InstantSearch())
            env.setattr(app_mod, "llm", _ScriptLLM())
            after = await _TimedCall(*_tool_body(), headers=headers).start().done()
            assert _chat_text(_chat_frames(after.body))[1] == "stop"
            assert [r[1] for r in take()["red"]] == ["ok"]

    _run(main)


def _spin(seconds: float) -> None:
    """CPU-bound Python for `seconds`: a leg that never releases the GIL voluntarily."""
    import time as time_mod

    end = time_mod.monotonic() + seconds
    while time_mod.monotonic() < end:
        sum(range(2000))


@pytest.mark.parametrize("legs, kind", [("threads", "tool"), ("threads", "ordinary"), ("loop", "tool")])
def test_keepalive_keeps_its_interval_while_search_legs_block(env, legs, kind):
    """Real clock, interval set to 0.25 s: a first retrieval whose two legs take 2 s, one
    sleeping and one CPU-bound, in worker threads as the product runs them. The response starts
    at once and no two writes are further apart than the interval plus scheduling slack. The
    control runs the same legs on the event loop and shows the measurement would see a held
    loop."""
    import time as time_mod

    env.setattr(app_mod, "KEEPALIVE_INTERVAL_S", 0.25)

    async def blocking_search(*args, **kwargs):
        if legs == "threads":
            await asyncio.gather(asyncio.to_thread(time_mod.sleep, 2.0), asyncio.to_thread(_spin, 2.0))
        else:
            time_mod.sleep(1.0)  # noqa: ASYNC251 - the control holds the loop on purpose
            _spin(1.0)
        return [_hit()], "identifier", {"embed_ms": 1, "qdrant_ms": 2}

    async def main():
        async with _serving(env, blocking_search, _ScriptLLM()):
            headers = _tools_on(env, progress_switch=False)
            requested = time_mod.monotonic()
            stamps: list[float] = []
            call = (_TimedCall(*_tool_body(), headers=headers) if kind == "tool"
                    else _TimedCall(*_chat_body()))
            send = call._send

            async def stamped(message):
                stamps.append(time_mod.monotonic() - requested)
                await send(message)

            call._send = stamped
            await call.start().done()
        assert call.status == 200 and _chat_text(_chat_frames(call.body))[1] == "stop"
        gaps = [b - a for a, b in itertools.pairwise([0.0, *stamps])]
        if legs == "threads":
            assert stamps[0] < 0.2, "the headers wait for nothing"
            assert max(gaps) <= 0.25 + 0.35, f"a hop saw {max(gaps):.2f} s of silence"
            assert call.body.count(KEEPALIVE) >= 4
        else:
            assert max(gaps) >= 1.5, "the control must show a held loop"

    _run(main)


# ------------------------------------------------------------ every kind of streaming chat turn

FOLLOW_UP = [{"role": "user", "content": "What is IEA500I?"},
             {"role": "assistant", "content": "A system message."},
             {"role": "user", "content": "How do I recover from it?"}]


class _GatedLLM(FakeLLM):
    """Every buffered model call (condensation, an image read, a research planning call) is
    counted; call number `at` parks until released ("block") or raises ("fail"); the others
    return `reply`. The answer stream completes at once."""

    def __init__(self, at: int = 0, then: str = "block", reply: str = '{"done": true}') -> None:
        super().__init__()
        self.at, self.then, self.reply = at, then, reply
        self.chats = self.ended = self.cancelled = self.streams = 0
        self.gate = asyncio.Event()

    async def chat(self, messages, *args, **kwargs):
        self.chats += 1
        if self.chats == self.at:
            if self.then == "fail":
                raise RuntimeError("model said STREAM-FIRST-ERROR-CANARY")
            try:
                await self.gate.wait()
            except asyncio.CancelledError:
                self.cancelled += 1
                raise
        self.ended += 1
        return ChatResult(content=self.reply, finish_reason="stop", usage=TokenUsage())

    async def chat_stream(self, messages, *args, **kwargs):
        self.streams += 1
        yield {"type": "token", "delta": ANSWER_TEXT, "ttft_ms": 1}
        yield {"type": "done", "finish_reason": "stop", "usage": TokenUsage()}


class _SleepingBridge:
    """A z/OS bridge whose read takes `seconds` in its worker thread."""

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self.calls = 0

    def call_tool(self, name, arguments, timeout_s=None):
        import time as time_mod

        self.calls += 1
        time_mod.sleep(self.seconds)
        return {"content": [{"type": "text", "text": TOOL_READ_TEXT}], "isError": False}

    def close(self) -> None:
        return None


def _turn(env, kind: str) -> tuple[tuple[str, dict], dict[str, str] | None]:
    """((path, body), headers) of one kind of streaming chat turn, with what it needs switched
    on inside the running app. Call inside `_serving`."""
    from tests.test_chat_api import _PIPE_HEADERS, _PIPE_SECRET
    from tests.test_chat_images import _parts, _png, _url

    if kind == "follow-up":
        env.setattr(app_mod.settings, "chat_condense_enabled", True)
        return ("/v1/chat", {"messages": FOLLOW_UP, "stream": True}), None
    if kind == "image":
        env.setattr(app_mod.settings, "chat_images_enabled", True)
        content = _parts(None, _url(_png()))
        return ("/v1/chat", {"messages": [{"role": "user", "content": content}], "stream": True}), None
    if kind == "research":
        env.setattr(app_mod.settings, "research_mode_enabled", True)
        return _chat_body(research_mode=True), None
    if kind == "read":
        for name, value in {"zowe_mcp_enabled": True, "zowe_mcp_pipe_secret": _PIPE_SECRET}.items():
            env.setattr(app_mod.settings, name, value)
        return ("/v1/chat", {"messages": [{"role": "user", "content": TOOL_QUESTION}],
                             "stream": True}), _PIPE_HEADERS
    assert kind == "ordinary"
    return _chat_body(), None


@pytest.mark.parametrize("kind", ["ordinary", "follow-up", "image", "research"])
def test_chat_response_starts_before_any_remote_call_has_ended(env, kind):
    """For each kind of streaming chat turn the first call that waits on someone else (the
    first retrieval; a follow-up's condensation call; an image read) is held open: the headers
    are sent while it is still in flight and no remote call has ended."""
    async def main():
        search, llm = _PhasedSearch(at=1), _GatedLLM(at=1)
        async with _serving(env, search, llm):
            (path, body), headers = _turn(env, kind)
            call = _TimedCall(path, body, headers=headers).start()
            await _until(lambda: call.status is not None and search.calls + llm.chats >= 1,
                         "the response to start")
            assert call.status == 200 and call.headers["content-type"].startswith("text/event-stream")
            # Whichever call came first is still held; nothing remote has ended.
            assert llm.ended == 0 and not search.gate.is_set() and llm.streams == 0
            assert (llm.chats == 1 and search.calls == 0) is (kind in ("follow-up", "image"))
            assert (search.calls == 1 and llm.chats == 0) is (kind in ("ordinary", "research"))
            search.gate.set()
            llm.gate.set()
            await call.done()
            text, finish = _chat_text(_chat_frames(call.body))
            assert ANSWER_TEXT in text and finish == "stop"
            assert app_mod.admission.active == 0

    _run(main)


# (kind of turn, what fails, the buffered request's status, the RED outcome, the levels of the
# warning and error lines it leaves): each failure after admission that ends a turn before its
# answer call. An image read's failure is on its INFO line only.
STREAM_FAILURES = [
    ("ordinary", "retrieval", 502, "upstream_error", ["ERROR"]),
    ("ordinary", "refusal", 422, "invalid_request", ["WARNING"]),
    ("ordinary", "retrieval-deadline", 504, "deadline_exceeded", ["WARNING", "WARNING"]),
    ("follow-up", "condensation-deadline", 504, "deadline_exceeded", ["WARNING", "WARNING"]),
    ("research", "follow-up-search", 502, "upstream_error", ["ERROR"]),
    ("research", "planning-deadline", 504, "deadline_exceeded", ["WARNING", "WARNING"]),
    ("read", "read-deadline", 504, "deadline_exceeded", ["WARNING", "WARNING"]),
    ("image", "image-read", 502, "upstream_error", []),
    ("image", "image-read-timeout", 504, "model_timeout", []),
]


def _failing_legs(failure: str) -> tuple[_PhasedSearch, _GatedLLM]:
    """Fresh retrieval and model doubles that produce `failure`."""
    search, llm = _PhasedSearch(), _GatedLLM()
    if failure in ("retrieval", "refusal", "retrieval-deadline"):
        search = _PhasedSearch(at=1, then={"retrieval": "fail", "refusal": "refuse"}.get(failure, "block"))
    elif failure in ("condensation", "image-read"):
        llm = _GatedLLM(at=1, then="fail")
    elif failure in ("condensation-deadline", "planning-deadline", "image-read-timeout"):
        llm = _GatedLLM(at=1)
    elif failure == "follow-up-search":
        search = _PhasedSearch(at=2, then="fail")
        llm = _GatedLLM(reply='{"query": "IEA500I recovery steps"}')
    return search, llm


@pytest.mark.parametrize("kind, failure, status, outcome, levels", STREAM_FAILURES)
def test_failed_chat_stream_is_the_buffered_requests_http_error_in_a_frame(
    env, caplog, kind, failure, status, outcome, levels,
):
    """Every failure that ends a streaming chat turn before its answer call (the first
    retrieval fails, the embedder refuses the input, a research-mode follow-up search
    fails, the deadline passes in the first retrieval, in condensation, in a research planning
    call or in the turn's z/OS read, an image-only turn's read fails or times out): the same
    request sent buffered gets the HTTP error; sent as a stream it gets status 200 and exactly
    one error frame with that error's code and message, then [DONE], and leaves the same RED
    record and label set, the same warning and error log lines and the same root span status.
    No answer call, no feedback record, a free slot, and the next turn is served. A z/OS read
    that was started has its one audit line, written when its worker thread ends."""
    env.setenv("REQUEST_MAX_CONCURRENT", "1")
    env.setenv("REQUEST_DEADLINE_S", "0.5" if "deadline" in failure else "30")
    audits: list[dict] = []

    async def main():
        feedback = _Feedback()
        async with _serving(env, InstantSearch()):
            take = _accounting(env, caplog)
            env.setattr(app_mod, "feedback", feedback)
            env.setattr(app_mod.settings, "chat_image_read_timeout_s", 0.2)
            env.setattr(app_mod, "zowe_mcp", _SleepingBridge(1.0))
            (path, body), headers = _turn(env, kind)
            seen = []
            for stream in (False, True):
                search, llm = _failing_legs(failure)
                env.setattr(app_mod, "retrieve_search", search)
                env.setattr(app_mod, "llm", llm)
                call = await _TimedCall(path, {**body, "stream": stream}, headers=headers).start().done()
                left = take()
                audits.extend(left.pop("audits"))
                seen.append((call, left))
                assert llm.streams == 0 and app_mod.admission.active == 0
                assert b"CANARY" not in call.body and "CANARY" not in json.dumps(left)
            (buffered, expected), (streamed, left) = seen
            assert buffered.status == status, buffered.body
            assert [(r[0], r[1]) for r in expected["red"]] == [("chat", outcome)]
            assert [level for level, _ in expected["logs"]] == levels
            assert streamed.status == 200
            assert streamed.headers["content-type"].startswith("text/event-stream")
            assert _error_frames(streamed) == [
                {"error": buffered.json(), "verification_state": "generation_incomplete"}]
            assert left == expected
            assert feedback.records == []
            # The next ordinary turn, recorded once.
            env.setattr(app_mod, "retrieve_search", InstantSearch())
            env.setattr(app_mod, "llm", _GatedLLM())
            env.setenv("REQUEST_DEADLINE_S", "30")
            env.setattr(app_mod.settings, "request_deadline_s", 30.0)
            plain = await _Call(*_chat_body()).start().done()
            assert _chat_text(_chat_frames(plain.body))[1] == "stop"
            after = take()
            assert [r[1] for r in after["red"]] == ["ok"] and len(feedback.records) == 1
            assert [s[0] for s in after["spans"]] == ["UNSET"] and app_mod.admission.active == 0
            # One audit line for the read each of the two requests started, none otherwise.
            reads = 2 if kind == "read" else 0
            audits.extend(after["audits"])
            await _until(lambda: audits.extend(take()["audits"]) or len(audits) >= reads,
                         "each started read's audit line")
            await asyncio.sleep(0.1)
            audits.extend(take()["audits"])
            assert [a["action"] for a in audits] == ["live_fetch"] * reads

    _run(main)


@pytest.mark.parametrize("kind, during", [
    ("ordinary", "retrieval"), ("follow-up", "condensation"), ("research", "planning"),
    ("image", "image-read"), ("read", "read"),
])
def test_chat_disconnect_before_the_answer_ends_the_request_at_once(env, caplog, kind, during):
    """A client that leaves an ordinary, follow-up, research-mode or image stream before its
    answer call, or during an ordinary turn's z/OS read: the call in flight is cancelled (a
    read's worker thread ends on its own) and the request ends within a second, nothing is
    written, no further search, planning call or answer call is made, and the turn is recorded
    as a disconnect before the response. The next turn is served."""
    env.setenv("REQUEST_MAX_CONCURRENT", "1")

    async def main():
        search = _PhasedSearch(at=1 if during == "retrieval" else 0)
        llm = _GatedLLM(at=0 if during == "retrieval" else 1)
        async with _serving(env, search, llm):
            take = _accounting(env, caplog)
            bridge = _SleepingBridge(1.5)
            env.setattr(app_mod, "zowe_mcp", bridge)
            (path, body), headers = _turn(env, kind)
            call = _TimedCall(path, body, headers=headers).start()
            held = {"retrieval": lambda: search.calls == 1,
                    "read": lambda: bridge.calls == 1}.get(during, lambda: llm.chats == 1)
            await _until(lambda: call.status == 200 and held(), "the call is in flight")
            before = (search.calls, llm.chats)
            left_at = asyncio.get_running_loop().time()
            call.disconnect()
            await call.done()
            assert asyncio.get_running_loop().time() - left_at < 1.0
            await asyncio.sleep(0.2)
            assert call.body == b"" and (search.calls, llm.chats) == before and llm.streams == 0
            assert search.cancelled + llm.cancelled == (0 if during == "read" else 1)
            left = take()
            assert [(r[1], r[3]) for r in left["red"]] == [
                ("client_disconnect", {"query_class": "unknown"})]
            assert [(level, '"outcome": "client_disconnect"' in line, "answer_alert" in line)
                    for level, line in left["logs"]] == [("WARNING", True, False)]
            assert left["spans"] == [("UNSET", None, [], ["rag.request_aborted"])]
            assert app_mod.admission.active == 0
            env.setattr(app_mod, "retrieve_search", InstantSearch())
            env.setattr(app_mod, "llm", _GatedLLM())
            after = await _Call(*_chat_body()).start().done()
            assert _chat_text(_chat_frames(after.body))[1] == "stop"
            assert [r[1] for r in take()["red"]] == ["ok"]

    _run(main)


def test_chat_stream_on_a_real_socket_starts_at_once_and_a_closed_client_cancels_the_search(env):
    """uvicorn on loopback (h11, as deployed), keepalive interval 0.2 s: the response headers
    and a comment reach the client while the first retrieval is still held open; the client
    then closes its connection, the retrieval is cancelled, no answer call is made and the
    slot is free. The server learns of the disconnect from the socket, not from a failed send."""
    env.setenv("REQUEST_MAX_CONCURRENT", "1")
    env.setattr(app_mod, "KEEPALIVE_INTERVAL_S", 0.2)

    async def main():
        search = _PhasedSearch(at=1)
        async with _uvicorn(env, search) as port:
            llm = _GatedLLM()
            env.setattr(app_mod, "llm", llm)
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            payload = json.dumps(_chat_body()[1]).encode()
            writer.write(b"POST /v1/chat HTTP/1.1\r\nHost: test\r\nContent-Type: application/json\r\n"
                         + f"Content-Length: {len(payload)}\r\n\r\n".encode() + payload)
            await writer.drain()
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
            assert head.startswith(b"HTTP/1.1 200") and b"text/event-stream" in head.lower()
            comment = await asyncio.wait_for(reader.readuntil(b": keepalive\n\n"), 3)
            assert b"data:" not in comment
            assert search.calls == 1 and not search.gate.is_set() and app_mod.admission.active == 1
            writer.close()
            await writer.wait_closed()
            await _until(lambda: search.cancelled == 1 and app_mod.admission.active == 0,
                         "the closed client to cancel the search", timeout=2.0)
            assert llm.streams == 0 and llm.chats == 0

    _run(main)


@pytest.mark.parametrize("failure", ["retrieval", "deadline", "answer"])
def test_keepalive_window_is_closed_before_an_error_frame_is_written(env, failure):
    """Interval 0.05 s; the stream fails after several intervals of comments (the first
    retrieval fails; the deadline passes in it; the answer call fails before a token). When
    the error frame is handed to the transport the turn's keepalive window is already closed,
    and nothing but [DONE] follows that frame although the receiver takes several intervals to
    read each of the two. The second half alone would not show a keepalive left running: the
    ticker measures its interval from the last completed write, under the lock writes hold."""
    env.setattr(app_mod, "KEEPALIVE_INTERVAL_S", 0.05)
    env.setenv("REQUEST_DEADLINE_S", "0.3" if failure == "deadline" else "30")
    closed: list[bool] = []

    class Watched(app_mod._KeepaliveSend):
        async def send(self, message) -> None:
            if b'"error"' in message.get("body", b""):
                closed.append(self._done())
            await super().send(message)

    class SlowReader(_TimedCall):
        async def _send(self, message):
            body = message.get("body", b"")
            if b'"error"' in body or b"[DONE]" in body:
                await asyncio.sleep(0.2)
            await super()._send(message)

    class FailingAnswer(FakeLLM):
        async def chat_stream(self, messages, *args, **kwargs):
            await asyncio.sleep(0.25)
            raise RuntimeError("model said STREAM-FIRST-ERROR-CANARY")
            yield {}

    async def failing_search(*args, **kwargs):
        await asyncio.sleep(0.25 if failure == "retrieval" else 30)
        raise RuntimeError("qdrant said STREAM-FIRST-ERROR-CANARY")

    expected = {"retrieval": {"code": "upstream_error", "message": "retrieval failed"},
                "deadline": DEADLINE,
                "answer": {"code": "upstream_error", "message": "stream failed"}}[failure]

    async def main():
        search = InstantSearch() if failure == "answer" else failing_search
        async with _serving(env, search, FailingAnswer()):
            env.setattr(app_mod, "_KeepaliveSend", Watched)
            call = await SlowReader(*_chat_body()).start().done()
            assert [f["error"] for f in _error_frames(call)] == [expected]
            assert closed == [True], "the window closes before the frame, not with the stream"
            head, _, tail = call.body.partition(b'data: {"error"')
            assert head.count(KEEPALIVE) >= 3 and KEEPALIVE not in tail
            assert app_mod.admission.active == 0

    _run(main)


# ------------------------------------------------------------ what the turn's records say

INTERNAL = {"code": "internal", "message": "internal error"}


class _SilentModel(FakeLLM):
    """Planning calls end at once; the answer stream is opened and never yields."""

    def __init__(self) -> None:
        super().__init__()
        self.streams = 0

    def chat(self, messages, *args, **kwargs):
        async def done() -> ChatResult:
            return ChatResult(content='{"done": true}', finish_reason="stop", usage=TokenUsage())

        return done()

    async def chat_stream(self, messages, *args, **kwargs):
        self.streams += 1
        await asyncio.Event().wait()
        yield {}


class _HeldCall(_TimedCall):
    """A call whose receiver stops reading at the first body write that contains `marker`."""

    def __init__(self, *args, marker: bytes, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.marker = marker
        self.held = asyncio.Event()

    async def _send(self, message):
        if self.marker in message.get("body", b""):
            self.held.set()
            await asyncio.Event().wait()
        await super()._send(message)


@pytest.mark.parametrize("route, leaves", [
    ("chat", "prompt-build"), ("tool", "prompt-build"),
    ("chat", "model-call"), ("tool", "model-call"),
    ("chat", "no-excerpts"), ("answer", "prompt-build"),
])
def test_a_streaming_chat_turn_is_an_answer_from_its_model_call_on(env, caplog, route, leaves):
    """The work before the answer has ended and the prompt is still being built when the client
    leaves: no model call was made, so a chat turn (ordinary or tool research) is a disconnect
    before the response: `client_disconnect`, no `rag.stream_aborted`, no `answer_alert`.
    Once the model has been called, or while the fixed text of a turn with no excerpts is being
    written, the client left an answer: `answer_alert` and `generation_incomplete`. The
    /v1/answer stream, which shares the answer core, keeps its accounting: its response starts
    after retrieval, so the same moment is an aborted answer there. The next turn is served."""
    from mainframe_rag.agent import answer_core

    env.setenv("REQUEST_MAX_CONCURRENT", "1")

    async def main():
        llm = _SilentModel()

        async def no_hits(*args, **kwargs):
            return [], "natural_language", {"embed_ms": 1, "qdrant_ms": 2}

        search = no_hits if leaves == "no-excerpts" else InstantSearch()
        async with _serving(env, search, llm):
            take = _accounting(env, caplog)
            building = asyncio.Event()
            build = answer_core._build_prepared_prompt

            async def slow_build(*args, **kwargs):
                building.set()
                await asyncio.sleep(30)
                return await build(*args, **kwargs)

            if leaves == "prompt-build":
                env.setattr(answer_core, "_build_prepared_prompt", slow_build)
            headers = _tools_on(env, progress_switch=False) if route == "tool" else None
            path, body = (_tool_body() if route == "tool" else
                          _stream_call("answer") if route == "answer" else _chat_body())
            if leaves == "no-excerpts":
                call = _HeldCall(path, body, headers=headers, marker=b'"content"').start()
                await asyncio.wait_for(call.held.wait(), 5)
            else:
                call = _TimedCall(path, body, headers=headers).start()
                await _until(lambda: building.is_set() or llm.streams == 1, "the answer core")
            assert call.status == 200
            call.disconnect()
            await call.done()
            assert llm.streams == (1 if leaves == "model-call" else 0)
            left = take()
            (endpoint, outcome, _args, labels), = left["red"]
            assert (endpoint, outcome) == ("answer" if route == "answer" else "chat", "client_disconnect")
            spans = [s for s in left["spans"]] if route != "answer" else None
            if route != "answer" and leaves == "prompt-build":
                assert labels == {"query_class": "unknown"}
                assert [(level, '"outcome": "client_disconnect"' in line, "answer_alert" in line)
                        for level, line in left["logs"]] == [("WARNING", True, False)]
                assert spans == [("UNSET", None, [], ["rag.request_aborted"])]
            else:
                assert labels["verification_state"] == "generation_incomplete"
                assert [(level, "answer_alert" in line and '"alert": "client_disconnect"' in line)
                        for level, line in left["logs"]] == [("WARNING", True)]
                assert spans is None or spans == [("UNSET", None, [], ["rag.stream_aborted"])]
            assert app_mod.admission.active == 0
            env.setattr(answer_core, "_build_prepared_prompt", build)
            env.setattr(app_mod, "retrieve_search", InstantSearch())
            env.setattr(app_mod, "llm", _ScriptLLM())
            after = await _Call(*_chat_body()).start().done()
            assert _chat_text(_chat_frames(after.body))[1] == "stop"
            assert [r[1] for r in take()["red"]] == ["ok"]

    _run(main)


@pytest.mark.parametrize("kind, at", [("ordinary", 1), ("research", 2), ("tool", 2)])
def test_a_leg_that_raises_a_cancellation_nobody_asked_for_is_the_internal_failure(
    env, caplog, kind, at,
):
    """Nobody left and no deadline passed, yet a leg raises CancelledError by itself (the first
    retrieval; a research-mode follow-up search; a tool-research turn's model-written search):
    the stream ends with the fixed `internal` error frame and [DONE], and the turn is recorded
    as an internal failure (one `unhandled` error line, the root span marked, the outcome
    `internal`), not as a client that left. No answer call; the next turn is served."""
    env.setenv("REQUEST_MAX_CONCURRENT", "1")

    async def main():
        search = _PhasedSearch(at=at, then="cancelled")
        llm = (_ScriptLLM(SEARCH_ASK, '{"done": true}') if kind == "tool"
               else _GatedLLM(reply='{"query": "IEA500I recovery steps"}'))
        async with _serving(env, search, llm):
            take = _accounting(env, caplog)
            if kind == "tool":
                (path, body), headers = _tool_body(), _tools_on(env, progress_switch=False)
            else:
                (path, body), headers = _turn(env, kind)
            call = await _TimedCall(path, body, headers=headers).start().done()
            assert call.status == 200 and search.calls == at
            assert _error_frames(call) == [
                {"error": INTERNAL, "verification_state": "generation_incomplete"}]
            left = take()
            assert [(r[0], r[1], r[3]) for r in left["red"]] == [("chat", "internal", {})]
            assert [(level, '"action": "unhandled"' in line, '"error": "CancelledError"' in line)
                    for level, line in left["logs"]] == [("ERROR", True, True)]
            assert [s[:2] + s[3:] for s in left["spans"]] == [("ERROR", "CancelledError", [])]
            assert [(a["step"], a["source"], a["degraded"]) for a in left["audits"]] == (
                [(1, "manuals", "timeout")] if kind == "tool" else [])
            assert llm.streams == 0 and app_mod.admission.active == 0
            env.setattr(app_mod, "retrieve_search", InstantSearch())
            env.setattr(app_mod, "llm", _ScriptLLM())
            after = await _Call(*_chat_body()).start().done()
            assert _chat_text(_chat_frames(after.body))[1] == "stop"
            assert [r[1] for r in take()["red"]] == ["ok"]

    _run(main)


@pytest.mark.parametrize("tool", [False, True])
def test_a_leg_that_fails_while_the_deadline_stops_it_is_the_turns_one_failure(env, caplog, tool):
    """The deadline passes during the first retrieval; the search, once cancelled, fails
    within the time the request waits for it. The buffered request is that failure (the leg's
    502, not a 504). The stream carries the same code and message in its frame and leaves the
    same record: one failure, never a deadline frame over a retrieval record."""
    env.setenv("REQUEST_MAX_CONCURRENT", "1")
    env.setenv("REQUEST_DEADLINE_S", "0.3")

    async def main():
        search = _PhasedSearch(at=1, then="stall", unwind_s=0.2)
        async with _serving(env, search, _ScriptLLM()):
            take = _accounting(env, caplog)
            headers = _tools_on(env, progress_switch=False) if tool else {}
            body = _tool_body() if tool else _chat_body()
            if not tool:
                buffered = await _Call(body[0], {**body[1], "stream": False}).start().done()
                assert (buffered.status, buffered.json()) == (502, RETRIEVAL_FAILED)
                expected = take()
                assert [r[1] for r in expected["red"]] == ["upstream_error"]
                assert [level for level, _ in expected["logs"]] == ["ERROR"]
                search.calls = search.cancelled = 0
                search.unwound.clear()
            call = await _TimedCall(*body, headers=headers).start().done()
            assert search.cancelled == 1 and search.unwound.is_set()
            assert [f["error"] for f in _error_frames(call)] == [RETRIEVAL_FAILED]
            left = take()
            assert [r[1] for r in left["red"]] == ["upstream_error"]
            assert [(level, '"chat_retrieval"' in line) for level, line in left["logs"]] == [
                ("ERROR", True)]
            if not tool:
                assert left == expected
            assert app_mod.admission.active == 0

    _run(main)


@pytest.mark.parametrize("ends, at", [("deadline", 1), ("disconnect", 2)])
def test_work_that_outlasts_the_stop_wait_adds_nothing_to_the_ended_request(env, caplog, ends, at):
    """A search that, once cancelled, takes longer to unwind than the request waits for it and
    then fails (the first retrieval when the deadline passes; a tool-research turn's
    model-written search when the client leaves). The request ends without it and is recorded
    for what ended it. When the search fails afterwards nothing more is recorded: no log line
    at warning level or above from any logger (no retrieval error for a request that had none,
    no write to the ended span, no exception left for asyncio to report), no second RED
    record, no span. A model-written search still gets its one audit line. The slot is free
    and the next turn is served while the search is still unwinding."""
    import gc
    import logging

    env.setenv("REQUEST_MAX_CONCURRENT", "1")
    env.setenv("REQUEST_DEADLINE_S", "0.3" if ends == "deadline" else "30")

    async def main():
        search = _PhasedSearch(at=at, then="stall", unwind_s=1.5)
        llm = _ScriptLLM(SEARCH_ASK, '{"done": true}')
        async with _serving(env, search, llm):
            take = _accounting(env, caplog)
            headers = _tools_on(env, progress_switch=False)
            call = _TimedCall(*_tool_body(), headers=headers).start()
            await _until(lambda: search.calls == at and call.chunks, "the search is in flight")
            if ends == "disconnect":
                call.disconnect()
            await call.done()
            assert search.cancelled == 1 and not search.unwound.is_set()
            first = take()
            if ends == "deadline":
                assert [f["error"] for f in _error_frames(call)] == [DEADLINE]
                assert [r[1] for r in first["red"]] == ["deadline_exceeded"]
                assert [("WARNING", "deadline_exceeded" in line) for _, line in first["logs"]] == (
                    [(level, True) for level, _ in first["logs"]])
            else:
                assert b'"error"' not in call.body
                assert [r[1] for r in first["red"]] == ["client_disconnect"]
                assert ['"outcome": "client_disconnect"' in line for _, line in first["logs"]] == [True]
            assert len(first["spans"]) == 1 and first["audits"] == []
            assert app_mod.admission.active == 0
            # The next turn is served beside the search that is still unwinding.
            env.setattr(app_mod, "retrieve_search", InstantSearch())
            env.setattr(app_mod, "llm", _ScriptLLM())
            env.setattr(app_mod.settings, "request_deadline_s", 30.0)
            after = await _Call(*_chat_body()).start().done()
            assert _chat_text(_chat_frames(after.body))[1] == "stop"
            assert [r[1] for r in take()["red"]] == ["ok"]

            await asyncio.wait_for(search.unwound.wait(), 3)
            await asyncio.sleep(0.1)
            gc.collect()
            noise = [(r.name, r.levelname, r.getMessage()) for r in caplog.records
                     if r.levelno >= logging.WARNING]
            assert noise == []
            late = take()
            assert (late["red"], late["logs"], late["spans"]) == ([], [], [])
            assert [(a["step"], a["source"], a["degraded"]) for a in late["audits"]] == (
                [(1, "manuals", "upstream_error")] if at == 2 else [])
            assert "CANARY" not in json.dumps(late)
        gc.collect()
        assert [r.getMessage() for r in caplog.records if r.name == "asyncio"] == []

    _run(main)


@pytest.mark.parametrize("over", ["anchor", "expanded"])
def test_embed_bound_refusal_that_needs_no_model_call_stays_an_http_error_on_a_stream(
    env, caplog, over,
):
    """A follow-up whose previous user message (the anchor the first retrieval also searches)
    is over the embed-input bound, and a message whose acronym-expanded form is: the agent can
    decide both alone, so a streaming request gets the buffered request's 422 JSON, the same
    record and the same log line, before any response stream starts and without a search. The
    retrieval double refuses as the embedder does, which is where the buffered request is
    refused."""
    from mainframe_rag.agent.user_message import effective_retrieval_text
    from mainframe_rag.ingest.bounds import require_embed_inputs_within

    class _BoundedSearch(InstantSearch):
        async def __call__(self, *args, **kwargs):
            found = await super().__call__(*args, **kwargs)
            text = kwargs["query"] if "query" in kwargs else args[3]
            bound = app_mod.settings
            require_embed_inputs_within(
                [bound.dense_query_prefix + effective_retrieval_text(text, bound)],
                bound.embed_max_input_chars)
            return found

    if over == "anchor":
        messages = [
            {"role": "user", "content": "What is the meaning of the initialization phase "
                                        + "and the phase that follows it " * 3},
            {"role": "assistant", "content": "It is the start."},
            {"role": "user", "content": "and what does it mean then"}]
    else:
        messages = [{"role": "user", "content": "How is the SMF buffer flushed"}]

    async def main():
        search = _BoundedSearch()
        async with _serving(env, search):
            take = _accounting(env, caplog)
            bound = app_mod.settings
            env.setattr(bound, "acronym_expansion_enabled", over == "expanded")
            env.setattr(bound, "embed_max_input_chars", len(bound.dense_query_prefix) + 40)
            active = messages[-1]["content"]
            assert len(active) <= 40 < len(effective_retrieval_text(messages[0]["content"], bound))
            def refusal_lines() -> list[dict]:
                lines = [json.loads(r.getMessage()) for r in caplog.records
                         if r.name == "agent" and r.levelname == "WARNING"]
                return [{k: v for k, v in line.items() if k != "request_id"} for line in lines]

            buffered = await _Call("/v1/chat", {"messages": messages}).start().done()
            refused = refusal_lines()
            assert [(line["action"], line["error"]) for line in refused] == [
                ("chat", "EmbedInputTooLarge")]
            assert refused[0]["limit"] < refused[0]["largest"]
            expected, searched = take(), search.calls
            assert buffered.status == 422 and buffered.json() == INVALID and searched >= 1
            assert [(r[0], r[1]) for r in expected["red"]] == [("chat", "invalid_request")]
            assert [(level, '"error": "EmbedInputTooLarge"' in line)
                    for level, line in expected["logs"]] == [("WARNING", True)]
            streamed = await _TimedCall("/v1/chat", {"messages": messages, "stream": True}).start().done()
            assert streamed.status == 422 and streamed.json() == INVALID
            assert streamed.headers["content-type"].startswith("application/json")
            assert refusal_lines() == refused, "the same line, with the same sizes"
            assert take() == expected
            assert search.calls == searched, "refused before the stream, without a search"
            assert app_mod.admission.active == 0
            # Within the bound the same stream is served.
            env.setattr(bound, "embed_max_input_chars", 0)
            fine = await _TimedCall("/v1/chat", {"messages": messages, "stream": True}).start().done()
            assert _chat_text(_chat_frames(fine.body))[1] == "stop"

    _run(main)


_PROSE = ("What is the meaning of the initialization phase "
          + "and the phase that follows it " * 3).strip()


@pytest.mark.parametrize("messages, acronyms, room, refused", [
    # A follow-up is anchored on the previous user message: that text is a search leg.
    ([_PROSE, "and what does it mean then"], False, 40, True),
    ([_PROSE, "and what does it mean then"], False, len(_PROSE), False),
    # No anchor leg: the active message names an identifier, or repeats the previous one.
    ([_PROSE, "What does IEF403I mean then"], False, 40, False),
    (["and what does it mean then", "and what does it mean then"], False, 40, False),
    # The acronym-expanded text is what is embedded: one character decides.
    (["How is the SMF buffer flushed"], True, 61, True),
    (["How is the SMF buffer flushed"], True, 62, False),
    (["How is the SMF buffer flushed"], False, 29, False),
    # A split query embeds its paths, never the whole text expanded.
    (["compare the SMF buffer of JES2 versus JES3 handling"], True, 93, False),
    (["compare the SMF buffer of JES2 versus JES3 handling"], True, 92, True),
    # A text that names an identifier is embedded as it is.
    (["What does abend S0C4 mean in the SMF exit"], True, 41, False),
])
def test_streamed_chat_turn_is_refused_for_the_embed_bound_exactly_when_the_buffered_one_is(
    env, messages, acronyms, room, refused,
):
    """The embed-input bound is `room` characters after the dense prefix. Each leg runs the
    real search against a canned store with the remote embedder's own bound check in place of
    its POST, so the buffered request says what the search refuses. The same turn sent as a
    stream is refused before its headers in exactly those cases, and served in the others."""
    from mainframe_rag.ingest.bounds import require_embed_inputs_within
    from mainframe_rag.ports import AsyncReaderAdapter
    from mainframe_rag.retrieve.query import async_search
    from tests.conftest import FakeEmbedder, FakeQdrant, _point

    class _Bounded(FakeEmbedder):
        def dense_query(self, queries):
            bound = app_mod.settings
            require_embed_inputs_within(
                [bound.dense_query_prefix + q for q in queries], bound.embed_max_input_chars)
            return super().dense_query(queries)

    class _RealLegs(InstantSearch):
        async def __call__(self, *args, **kwargs):
            found = await super().__call__(*args, **kwargs)
            store = AsyncReaderAdapter(FakeQdrant(dense=[_point("d1")], sparse=[_point("s1")]))
            await async_search(store, _Bounded(), "c", kwargs.get("query", args[3:4] and args[3]),
                               settings=app_mod.settings)
            return found

    turns = []
    for index, text in enumerate(messages):
        if index:
            turns.append({"role": "assistant", "content": "It is the start."})
        turns.append({"role": "user", "content": text})

    async def main():
        async with _serving(env, _RealLegs()):
            bound = app_mod.settings
            env.setattr(bound, "acronym_expansion_enabled", acronyms)
            env.setattr(bound, "embed_max_input_chars", len(bound.dense_query_prefix) + room)
            buffered = await _Call("/v1/chat", {"messages": turns}).start().done()
            assert buffered.status == (422 if refused else 200), buffered.body
            streamed = await _TimedCall("/v1/chat", {"messages": turns, "stream": True}).start().done()
            assert streamed.status == buffered.status
            if refused:
                assert streamed.json() == buffered.json() == INVALID
            else:
                frames = _chat_frames(streamed.body)
                assert not [f for f in frames if "error" in f] and _chat_text(frames)[1] == "stop"
            assert app_mod.admission.active == 0

    _run(main)
