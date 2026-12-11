"""Shared test doubles; never imported by src/.

Behavior-pinning knobs (batch vs fallback, str vs ChatResult, digest chars) stay explicit
arguments so a shared-helper change cannot silently flip a fallback pin into a success pin.
"""

from __future__ import annotations

import contextlib
import json
import sys
import uuid
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))

from qdrant_client import models

from mainframe_rag.agent.answer import EvidenceEntry, PromptEvidence
from mainframe_rag.retrieve.query import SearchHit

GOLDEN_FILES = ("evals/golden.jsonl", "evals/paraphrase.jsonl", "evals/holdout.jsonl")


def iter_golden_queries():
    """Yield (file, query) across the golden sets."""
    import json

    for name in GOLDEN_FILES:
        p = REPO_ROOT / name
        for line in p.read_text().splitlines():
            line = line.strip()
            if line:
                yield name, json.loads(line)["query"]


def make_point(pid: str, score: float = 1.0) -> models.ScoredPoint:
    return models.ScoredPoint(
        id=pid,
        version=1,
        score=score,
        payload={
            "doc_id": "SA22-0000-00",
            "title": "Synthetic Reference",
            "heading_path": "Chapter 2 > IEA500I",
            "page_label": "1-6",
            "page_start": 5,
            "chunk_type": "message",
            "product": "z/OS",
            "version": "9.9",
            "message_ids": ["IEA500I"],
            "text": "IEA500I synthetic text",
        },
    )


def make_hit(
    chunk_id: str = "abc123",
    doc_id: str = "SA22-0000-00",
    score: float = 0.42,
    heading: str = "Heading",
    text: str = "Body text",
    page_label: str = "1",
    rerank_score: float | None = None,
) -> SearchHit:
    return SearchHit(
        chunk_id=chunk_id,
        score=score,
        cite=f"{doc_id} Manual, {heading}, p. {page_label}",
        heading=heading,
        text=text,
        doc_id=doc_id,
        title="Manual",
        page_label=page_label,
        chunk_type="narrative",
        message_ids=(),
        rerank_score=rerank_score,
    )


def make_evidence(cites: list[str] | set[str]) -> PromptEvidence:
    """Parser-test manifest double: prompt labels follow list order, or sorted order for a set.
    Only `cite` and `prompt_index` are read by parse_answer; identity fields are synthetic."""
    ordered = cites if isinstance(cites, list) else sorted(cites)
    return PromptEvidence(
        entries=tuple(
            EvidenceEntry(
                prompt_index=i,
                chunk_id=f"chunk-{i}",
                doc_id=f"DOC{i}",
                cite=cite,
                truncated=False,
                included_chars=0,
                source_chars=0,
                est_tokens=0,
            )
            for i, cite in enumerate(ordered, 1)
        )
    )


class QdrantFake:
    """Retrieval-leg double with batched prefetch support."""

    def __init__(self, dense, sparse):
        self._dense, self._sparse = dense, sparse
        self.queries = []
        self.batch_requests = []

    def query_points(self, collection, query, using, limit, query_filter, with_payload, **_):
        self.queries.append({"using": using, "filter": query_filter, "with_payload": with_payload})
        points = self._dense if using == "dense" else self._sparse
        return SimpleNamespace(points=list(points))

    def query_batch_points(self, collection, requests, **_):
        self.batch_requests.extend(requests)
        results = []
        for req in requests:
            self.queries.append(
                {"using": req.using, "filter": req.filter, "with_payload": req.with_payload}
            )
            points = self._dense if req.using == "dense" else self._sparse
            results.append(SimpleNamespace(points=list(points)))
        return results


def batch_via_query_points(self, collection, requests, **_):
    """`query_batch_points` for a double: one `query_points` answer per
    request, in order, like the real client's batch of the same requests."""
    return [
        self.query_points(collection, query=r.query, using=r.using, limit=r.limit,
                          query_filter=r.filter, with_payload=r.with_payload)
        for r in requests
    ]


class EmbedderFake:
    """Embedder protocol double: deterministic vectors, no network."""

    def dense(self, texts):
        return [[0.1] * 4 for _ in texts]

    def dense_query(self, queries):
        return self.dense(queries)

    def sparse(self, texts):
        return [([3], [1.0]) for _ in texts]

    def sparse_query(self, queries):
        return self.sparse(queries)


class RerankerFake:
    def __init__(self, score_map: dict[str, float] | None = None) -> None:
        self.score_map = score_map or {}
        self.call_count = 0
        self.last_texts: list[str] = []

    def score(self, query: str, texts: list[str]) -> list[float]:
        self.call_count += 1
        self.last_texts = texts
        return [self.score_map.get(t, 0.5) for t in texts]


class PromotingRerankerFake(RerankerFake):
    """Scores later candidates highest: without the trap gate it would
    promote the trap doc to top-1."""

    def score(self, query: str, texts: list[str]) -> list[float]:
        self.call_count += 1
        return [float(i) for i in range(len(texts))]


class PostResp:
    def __init__(self, payload, status_code: int = 200):
        self._payload = payload
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        if callable(self._payload):
            return self._payload()
        return self._payload

    def __await__(self):
        # HttpxLLMClient awaits .post() on the async path and calls it plainly on
        # the sync path; awaiting returns self so one fake serves both.
        async def _self():
            return self

        return _self().__await__()


class StreamResp:
    def __init__(self, lines):
        self._lines = lines

    def raise_for_status(self):
        return None

    async def aiter_lines(self):
        for line in self._lines:
            yield line

    def __iter__(self):
        return iter(self._lines)

    def iter_lines(self):
        return iter(self._lines)


class TokenizerPostFake:
    """Capturing POST double for VllmTokenizer tests: answers {"count": N}; `status_code`,
    `raises` and `extra` override it for downgrade pins; `capture` records url/json/headers."""

    def __init__(
        self,
        count: int | None = 7,
        status_code: int = 200,
        extra: dict | None = None,
        raises: BaseException | None = None,
        capture: dict | None = None,
    ):
        self.count = count
        self.status_code = status_code
        self.extra = extra or {}
        self.raises = raises
        self.capture = capture if capture is not None else {}
        self.calls: list[str] = []

    def post(self, url, json, timeout=5.0, headers=None):
        if self.raises is not None:
            self.calls.append(url)
            raise self.raises
        self.calls.append(url)
        self.capture["url"] = url
        self.capture["json"] = json
        self.capture["headers"] = headers
        payload = dict(self.extra)
        if self.count is not None:
            payload = {"count": self.count, **payload}
        return SimpleNamespace(status_code=self.status_code, json=lambda: payload)


class HttpxStreamFake:
    """Async+sync stream/post double for HttpxLLMClient tests."""

    def __init__(self, lines=None, payload=None, capture: dict | None = None):
        self.lines = lines or []
        self.payload = payload or {}
        self.capture = capture if capture is not None else {}
        self.stream_bodies: list = []
        self.post_bodies: list = []

    @asynccontextmanager
    async def stream(self, method, url, json=None, headers=None):
        self.capture["method"] = method
        self.capture["url"] = url
        self.capture["json"] = json
        self.capture["headers"] = headers
        self.stream_bodies.append(json)
        yield StreamResp(self.lines)

    @contextmanager
    def stream_sync(self, method, url, json=None, headers=None):
        self.capture["method"] = method
        self.capture["url"] = url
        self.capture["json"] = json
        self.capture["headers"] = headers
        self.stream_bodies.append(json)
        yield StreamResp(self.lines)

    def post(self, url, json=None, timeout=None, headers=None):
        self.capture["url"] = url
        self.capture["json"] = json
        self.capture["headers"] = headers
        self.post_bodies.append(json)
        return PostResp(self.payload)


class SlowOpenAIUpstream:
    """Real-socket OpenAI-compatible chat upstream on 127.0.0.1, scripted per request kind
    (`stream`/`post`): length_reasoning_only, stall, token_then_stall, answer or trickle. Records
    every body (`raw` = socket bytes) and notices a client disconnect while a script runs."""

    ANSWER = (
        "Reissue the command.\n\nCitations:\n"
        "- SA22-0000-00 Synthetic Reference, Chapter 2 > IEA500I, p. 1-6"
    )

    def __init__(self, stream: str = "answer", post: str = "answer", step_s: float = 0.02):
        import threading

        self.scripts = {True: stream, False: post}
        self.step_s = step_s
        self.requests: list[dict] = []
        self.disconnects = 0
        self.finished = 0
        self._changed = threading.Condition()
        self._loop = None
        self._server = None
        self._thread = None
        self.port = 0

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def __enter__(self):
        import asyncio
        import threading

        ready = threading.Event()

        async def main():
            self._loop = asyncio.get_running_loop()
            self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
            self.port = self._server.sockets[0].getsockname()[1]
            ready.set()
            async with self._server:
                await self._server.serve_forever()

        def run():
            with contextlib.suppress(asyncio.CancelledError):
                asyncio.run(main())

        self._thread = threading.Thread(target=run, daemon=True)
        self._thread.start()
        assert ready.wait(5)
        return self

    def __exit__(self, *exc):
        import asyncio

        async def stop():
            self._server.close()
            for task in asyncio.all_tasks():
                if task is not asyncio.current_task():
                    task.cancel()

        asyncio.run_coroutine_threadsafe(stop(), self._loop)
        self._thread.join(5)

    def wait_for(self, predicate, timeout: float = 5.0) -> bool:
        with self._changed:
            return self._changed.wait_for(lambda: predicate(self), timeout)

    def _note(self, **delta) -> None:
        with self._changed:
            for key, value in delta.items():
                setattr(self, key, getattr(self, key) + value)
            self._changed.notify_all()

    async def _handle(self, reader, writer) -> None:
        import asyncio

        try:
            head = await reader.readuntil(b"\r\n\r\n")
            length = 0
            for line in head.split(b"\r\n"):
                if line.lower().startswith(b"content-length:"):
                    length = int(line.split(b":")[1])
            raw = await reader.readexactly(length)
            body = json.loads(raw)
        except (asyncio.IncompleteReadError, ConnectionError):
            writer.close()
            return
        is_stream = bool(body.get("stream"))
        with self._changed:
            self.requests.append({"stream": is_stream, "body": body, "raw": raw})
            self._changed.notify_all()
        script = self.scripts[is_stream]
        # EOF on the read side while a script is running = the caller left.
        watcher = asyncio.ensure_future(reader.read())

        async def pause(seconds: float) -> bool:
            done, _ = await asyncio.wait({watcher}, timeout=seconds)
            return not done

        async def send(data: str) -> None:
            writer.write(data.encode())
            await writer.drain()

        def sse(delta: dict, finish: str | None = None) -> str:
            frame = {"choices": [{"delta": delta, "finish_reason": finish}]}
            return f"data: {json.dumps(frame)}\n\n"

        try:
            if is_stream:
                await send("HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                           "Connection: close\r\n\r\n")
            if script == "stall":
                alive = await pause(3600)
            elif script == "token_then_stall":
                await send(sse({"content": "Partial "}))
                alive = await pause(3600)
            elif script == "trickle":
                alive = True
                while alive:
                    await send(sse({"reasoning_content": "thinking "}))
                    alive = await pause(self.step_s)
            elif script == "length_reasoning_only":
                alive = True
                if is_stream:
                    for _ in range(3):
                        await send(sse({"reasoning_content": "thinking "}))
                        alive = alive and await pause(self.step_s)
                    await send(sse({}, "length") + "data: [DONE]\n\n")
                else:
                    await self._json(send, {"content": "", "reasoning_content": "x"}, "length")
            else:  # "answer"
                alive = True
                if is_stream:
                    await send(sse({"content": self.ANSWER}))
                    await send(sse({}, "stop") + "data: [DONE]\n\n")
                else:
                    await self._json(send, {"content": self.ANSWER}, "stop")
            self._note(finished=1) if alive else self._note(disconnects=1)
        except (ConnectionError, asyncio.CancelledError):
            self._note(disconnects=1)
        finally:
            watcher.cancel()
            writer.close()

    @staticmethod
    async def _json(send, message: dict, finish: str) -> None:
        payload = json.dumps({"choices": [{"message": message, "finish_reason": finish}]})
        await send("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                   f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n{payload}")


class NonPropagatingGateway:
    """Real-socket gateway stand-in forwarding one request to `upstream`: when the caller leaves,
    a streamed request is cancelled upstream but a buffered one keeps waiting for the engine, as
    the pinned LiteLLM does."""

    def __init__(self, upstream):
        import threading

        self.upstream = upstream
        self._loop = None
        self._server = None
        self._thread = None
        self._ready = threading.Event()
        self.port = 0

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def __enter__(self):
        import asyncio
        import threading

        async def main():
            self._loop = asyncio.get_running_loop()
            self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
            self.port = self._server.sockets[0].getsockname()[1]
            self._ready.set()
            async with self._server:
                await self._server.serve_forever()

        def run():
            with contextlib.suppress(asyncio.CancelledError):
                asyncio.run(main())

        self._thread = threading.Thread(target=run, daemon=True)
        self._thread.start()
        assert self._ready.wait(5)
        return self

    def __exit__(self, *exc):
        import asyncio

        async def stop():
            self._server.close()
            for task in asyncio.all_tasks():
                if task is not asyncio.current_task():
                    task.cancel()

        asyncio.run_coroutine_threadsafe(stop(), self._loop)
        self._thread.join(5)

    async def _handle(self, reader, writer) -> None:
        import asyncio

        upstream_writer = None
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            length = 0
            for line in head.split(b"\r\n"):
                if line.lower().startswith(b"content-length:"):
                    length = int(line.split(b":")[1])
            raw = await reader.readexactly(length)
            is_stream = bool(json.loads(raw).get("stream"))
            up_reader, upstream_writer = await asyncio.open_connection("127.0.0.1", self.upstream.port)
            upstream_writer.write(head + raw)
            await upstream_writer.drain()

            async def pump():
                while chunk := await up_reader.read(65536):
                    writer.write(chunk)
                    await writer.drain()

            relay = asyncio.ensure_future(pump())
            if is_stream:
                gone = asyncio.ensure_future(reader.read())
                await asyncio.wait({relay, gone}, return_when=asyncio.FIRST_COMPLETED)
                gone.cancel()
                relay.cancel()  # a streamed request leaves with its caller: the engine is told
            await relay  # buffered: waits for the engine whether or not the caller is still there
        except (asyncio.IncompleteReadError, ConnectionError, asyncio.CancelledError):
            pass
        finally:
            if upstream_writer is not None:
                upstream_writer.close()
            writer.close()


def manifest_envelope(settings, rules_v, completions, *, state=None, **manifest_overrides):
    """Stored-manifest point payload; overrides apply to the manifest model (e.g.
    embed_model_revision="rev-2" for drift). `state=None` is a pre-state payload (committed)."""
    from mainframe_rag.ingest.representation import (
        _MANIFEST_KEY_PREFIX,
        build_manifest,
        digest_of,
    )

    manifest = build_manifest(settings, rules_v)
    if manifest_overrides:
        manifest = manifest.model_copy(update=manifest_overrides)
    payload = {
        "record_type": _MANIFEST_KEY_PREFIX,
        "target_collection": completions,
        "manifest_digest": digest_of(manifest),
        "manifest": manifest.model_dump(mode="json"),
    }
    if state is not None:
        payload["state"] = state
    return payload


class ServingManifestQdrant:
    """Async Qdrant double serving one manifest envelope (or none): envelope=None reads as legacy
    with points=True, empty with points=False; explode=True raises on every call (→ `unknown`).
    No alias is defined, so the configured name resolves as a flat collection."""

    def __init__(self, envelope=None, points=True, explode=False):
        self.envelope = envelope
        self.points = points
        self.explode = explode

    def _refuse(self):
        if self.explode:
            raise ConnectionError("refused")

    async def get_aliases(self):
        self._refuse()
        return SimpleNamespace(aliases=[])

    async def collection_exists(self, name):
        self._refuse()
        return self.envelope is not None or self.points

    async def retrieve(self, name, ids, *, with_payload=True, with_vectors=False):
        self._refuse()
        from mainframe_rag.ingest.representation import manifest_point_id

        if self.envelope is None or manifest_point_id(name) not in {str(i) for i in ids}:
            return []
        return [SimpleNamespace(id=manifest_point_id(name), payload=self.envelope if with_payload else None,
                                vector=None)]

    async def scroll(self, name, *, scroll_filter=None, limit=10, with_payload=None,
                     offset=None):
        self._refuse()
        if not self.points:
            return [], None
        return [SimpleNamespace(payload={"doc_id": "D"})], None

    def close(self):
        pass


class ServingGateFake:
    """Serving-generation gate double: one fixed generation, or `physical=None` to bind to the
    configured collection (flat local deployment)."""

    def __init__(self, physical=None, outcome="compatible", details=(), binding=None):
        self.physical = physical
        self.outcome = outcome
        self.details = tuple(details)
        self.binding = binding
        self.calls: list[tuple[str, bool]] = []
        self.invalidations = 0

    async def generation(self, client, settings, rules_v, *, fresh=False):
        from mainframe_rag.agent.serving import ServingGeneration

        self.calls.append((settings.qdrant_collection, fresh))
        return ServingGeneration(
            physical=self.physical or settings.qdrant_collection,
            outcome=self.outcome,
            details=self.details,
            binding=self.binding,
        )

    def invalidate(self):
        self.invalidations += 1


def published_build(alias, physical, build_id="12345678-1234-4234-8234-123456789abc"):
    """Immutable build aliases and the publication control record for one
    published generation, in the shape the serving gate validates. Returns
    (aliases, publications) to merge into an AliasQdrant."""
    control = physical + "__completions"
    data_alias = f"{alias}__build_{build_id}"
    aliases = {data_alias: physical, data_alias + "__completions": control}
    publication = {"record_type": "publication-metadata", "target_collection": control,
                   "build_schema": 1, "build_id": build_id, "logical_alias": alias,
                   "data_collection": physical, "gen_fp": "recipe", "corpus_fp": "corpus"}
    return aliases, {control: publication}


def retirement_tombstone(alias, physical, build_id="12345678-1234-4234-8234-123456789abc", state="retiring"):
    """The retirement tombstone data disposal stores in the control of the build
    `published_build` returns, in the shape `decode_tombstone` accepts."""
    retired = state == "retired"
    stamp = "2026-11-28T10:00:00Z"
    return {
        "record_type": "retirement-tombstone", "tombstone_schema": 1,
        "target_collection": physical + "__completions", "build_id": build_id, "logical_alias": alias,
        "data_collection": physical, "gen_fp": "recipe", "corpus_fp": "corpus", "state": state,
        "content_seal": None, "source_catalog": None, "data_points": 1, "snapshots": [],
        "keep": {"n": 1, "kept_build_ids": [], "below_keep_override": False},
        "readers_stopped_at": stamp, "recovery_ref": "CHG-1", "operator": "op", "plan_digest": "0" * 64,
        "tool_release": None, "created_at": stamp, "retired_at": stamp if retired else None,
        "completion": {"resumed": False, "readers_stopped_at": stamp, "operator": "op", "recovery_ref": "CHG-1",
                       "kept_unverified": []} if retired else None,
    }


class AliasQdrant:
    """Async Qdrant double for the serving gate: scripted aliases, physical collections and
    `manifests` (completion collection -> payload or None); `points` names collections holding
    points; `tombstones` (control collection -> payload) are points at the tombstone id.
    Reads are async, like the agent's client."""

    def __init__(self, aliases=None, manifests=None, points=(), publications=None, tombstones=None):
        self.aliases = dict(aliases or {})
        self.manifests = dict(manifests or {})
        self.publications = dict(publications or {})
        self.tombstones = dict(tombstones or {})
        self.points = set(points)
        self.retrieved: list[str] = []
        self.writes: list[str] = []  # any mutating call records here (read-only proof)

    async def get_aliases(self):
        return SimpleNamespace(
            aliases=[
                SimpleNamespace(alias_name=a, collection_name=p)
                for a, p in sorted(self.aliases.items())
            ]
        )

    async def collection_exists(self, name):
        return name in self.manifests or name in self.publications or name in self.points

    async def retrieve(self, name, ids, *, with_payload=True, with_vectors=False):
        from mainframe_rag.ingest.publish import publication_metadata_point_id
        from mainframe_rag.ingest.representation import manifest_point_id
        from mainframe_rag.ingest.retirement import tombstone_point_id

        self.retrieved.append(name)
        stored = {manifest_point_id(name): self.manifests.get(name),
                  publication_metadata_point_id(name): self.publications.get(name),
                  tombstone_point_id(name): self.tombstones.get(name)}
        return [SimpleNamespace(id=str(point_id), payload=stored[str(point_id)] if with_payload else None,
                                vector=None)
                for point_id in ids if stored.get(str(point_id)) is not None]

    async def scroll(self, name, *, scroll_filter=None, limit=10, with_payload=None,
                     offset=None):
        return ([SimpleNamespace(payload={"doc_id": "D"})] if name in self.points else []), None

    def upsert(self, collection_name, points, **kwargs):
        self.writes.append(f"upsert:{collection_name}")

    def update_collection_aliases(self, change_aliases_operations):
        self.writes.append("update_collection_aliases")

    def delete_collection(self, collection_name):
        self.writes.append(f"delete_collection:{collection_name}")

    def close(self):
        pass


class FaultingAliasQdrant(AliasQdrant):
    """AliasQdrant whose one named read raises `ConnectionError` while `fault` names it; `reads`
    counts every store read and `faulted` every raised one. Reads in resolution order: `alias`, `physical-exists`,
    `manifest-exists`, `manifest` (or `legacy-scroll` when no manifest is stored),
    `control-aliases` (the alias lookup after the manifest read), `publication`."""

    SENTINEL = "upstream-detail-must-not-leak"

    def __init__(self, *args, fault=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fault = fault
        self.reads = 0
        self.faulted = 0
        self._manifest_read = False

    def _read(self, name):
        self.reads += 1
        if name == self.fault:
            self.faulted += 1
            raise ConnectionError(f"{name} read failed: {self.SENTINEL}")

    async def get_aliases(self):
        name = "control-aliases" if self._manifest_read else "alias"
        self._manifest_read = False
        self._read(name)
        return await super().get_aliases()

    async def collection_exists(self, name):
        self._read("manifest-exists" if name.endswith("__completions") else "physical-exists")
        return await super().collection_exists(name)

    async def retrieve(self, name, ids, *, with_payload=True, with_vectors=False):
        from mainframe_rag.ingest.representation import manifest_point_id

        manifest = manifest_point_id(name) in [str(i) for i in ids]
        self._read("manifest" if manifest else "publication")
        records = await super().retrieve(name, ids, with_payload=with_payload, with_vectors=with_vectors)
        self._manifest_read = self._manifest_read or manifest
        return records

    async def scroll(self, name, *, scroll_filter=None, limit=10, with_payload=None, offset=None):
        self._read("legacy-scroll")
        return await super().scroll(name, scroll_filter=scroll_filter, limit=limit,
                                    with_payload=with_payload, offset=offset)


class StoredChunksFake:
    """Async read-only double of stored points: `retrieve` with a payload projection, `count`, and
    `scroll` with the pinned server's semantics (exact or inclusive-range `must`, integer-UUID order,
    `limit`, `next_page_offset`). Calls are recorded; `before(op)` runs before each answer."""

    def __init__(self, payloads: dict[str, dict], before=None):
        self.payloads = dict(payloads)
        self.before = before
        self.calls: list[dict] = []

    @staticmethod
    def _project(payload: dict, with_payload) -> dict | None:
        if with_payload is True:
            return dict(payload)
        if not with_payload:
            return None
        return {key: payload[key] for key in with_payload if key in payload}

    @staticmethod
    def _matches(payload: dict, flt) -> bool:
        for cond in (flt.must if flt is not None else None) or []:
            if getattr(cond, "is_empty", None) is not None:
                # The server's IsEmpty: the key is missing, null or an empty list.
                if payload.get(cond.is_empty.key) not in (None, []):
                    return False
                continue
            value = payload.get(cond.key)
            if cond.match is not None and value != cond.match.value:
                return False
            if cond.range is not None and not (
                isinstance(value, int) and cond.range.gte <= value <= cond.range.lte
            ):
                return False
        return True

    async def retrieve(self, name, ids, *, with_payload=True, with_vectors=False):
        self.calls.append({"op": "retrieve", "collection": name, "ids": list(ids),
                           "with_payload": with_payload})
        assert with_vectors is False
        if self.before is not None:
            await self.before("retrieve")
        return [SimpleNamespace(id=i, payload=self._project(self.payloads[i], with_payload),
                                vector=None)
                for i in ids if i in self.payloads]

    async def count(self, name, *, count_filter=None, exact=True):
        self.calls.append({"op": "count", "collection": name, "filter": count_filter})
        if self.before is not None:
            await self.before("count")
        return SimpleNamespace(count=sum(1 for p in self.payloads.values() if self._matches(p, count_filter)))

    async def scroll(self, name, *, scroll_filter=None, limit=10, with_payload=True, offset=None):
        self.calls.append({"op": "scroll", "collection": name, "filter": scroll_filter,
                           "limit": limit, "with_payload": with_payload})
        assert offset is None
        if self.before is not None:
            await self.before("scroll")
        matching = [i for i in sorted(self.payloads, key=lambda i: uuid.UUID(i).int)
                    if self._matches(self.payloads[i], scroll_filter)]
        page = [SimpleNamespace(id=i, payload=self._project(self.payloads[i], with_payload))
                for i in matching[:limit]]
        return page, (matching[limit] if len(matching) > limit else None)


def settings_kw(**overrides) -> dict:
    base = {
        "llm_base_url": "http://llm.internal:8000/v1",
        "llm_model_reasoning": "trial-reasoning-model",
        "_env_file": None,
    }
    base.update(overrides)
    return base


def vllm_models_mock(routes: dict[str, list[str]]):
    """httpx2.get double for /models discovery: match a url substring to a
    list of served ids. Unmatched urls (e.g. the OTEL collector probe the
    resolver also fires) answer 404, which probes tolerate."""

    def mock_get(url, timeout=None, headers=None):
        from unittest.mock import MagicMock

        for substr, ids in routes.items():
            if substr in url:
                mock_resp = MagicMock()
                mock_resp.status_code = 200
                mock_resp.json.return_value = {"data": [{"id": i} for i in ids]}
                return mock_resp
        mock_resp = MagicMock()
        mock_resp.status_code = 404
        return mock_resp

    return mock_get


def embedding_mock(dim: int = 1024):
    """httpx2.post double for the embeddings probe (dim discovery)."""

    def mock_post(url, json=None, timeout=None, headers=None):
        from unittest.mock import MagicMock

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"data": [{"embedding": [0.1] * dim}]}
        return mock_resp

    return mock_post


def parse_sse_events(text: str) -> list[tuple[str, dict]]:
    """(event name, JSON data) pairs of an SSE body, in order."""
    events = []
    for frame in text.split("\n\n"):
        name = None
        data = None
        for line in frame.split("\n"):
            if line.startswith("event: "):
                name = line[7:].strip()
            elif line.startswith("data: "):
                data = line[6:]
        if name and data:
            events.append((name, json.loads(data)))
    return events
