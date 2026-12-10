"""Capture one tree's observable surfaces through that tree's own test doubles.

Run by `tests.devtools.offpath`, once per side, by file path::

    python -P offpath_driver.py --tree TREE --capture FILE [--set KEY=VALUE ...]

with PYTHONPATH=TREE/src:TREE and cwd=TREE, so the side imports only its own source and its
own tests/fakes.py. Every outbound HTTP request of the app (model, token count, embed, rerank)
is answered by an in-process responder at the httpx2 transport, the Qdrant client is a
recorder over the tree's fakes, and every log record is taken at Logger.handle. All inputs
are synthetic. Exit 0 captured, 2 refused or a seam missing (the capture says which).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import dataclasses
import hashlib
import io
import json
import logging
import os
import re
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

EXIT_OK = 0
EXIT_UNAVAILABLE = 2

# The hermetic environment of every side. vLLM-mode embedding (never hash mode) so query
# embedding goes over HTTP and is captured; every host name is reserved and never resolved.
HERMETIC_ENV = {
    "QDRANT_URL": "http://qdrant.offpath.invalid:6333",
    "EMBED_MODE": "vllm",
    "EMBED_BASE_URL": "http://embed.offpath.invalid/v1",
    "EMBED_MODEL": "offpath-embed",
    "EMBED_MODEL_REVISION": "offpath-rev-1",
    "DENSE_DIM": "4",
    "LLM_BASE_URL": "http://llm.offpath.invalid/v1",
    "LLM_MODEL_REASONING": "offpath-reasoning",
    "HTTP_CONNECT_RETRIES": "0",
}

# Values replaced (never dropped) before comparison, by exact name. Each replacement is
# counted per surface, and the counts are compared like any other item.
# Applied to responses and logs only: outbound requests and Qdrant calls carry no volatile
# value through the fakes, so nothing there is masked.
MASKED_KEYS = {
    "request_id": "request id",
    "created": "timestamp",
    "ts": "timestamp",
    "elapsed_ms": "durations",
    "ttft_ms": "durations",
    "embed_ms": "durations",
    "qdrant_ms": "durations",
    "rerank_ms": "durations",
    "llm_ms": "durations",
}
MASKED_HEADERS = {
    "date": "timestamp",
    "x-request-id": "request id",
    "server-timing": "durations",
    "content-length": "length of a masked body",
}
# Values whose shape alone marks them volatile, wherever they appear.
MASKED_VALUE_PATTERNS = (
    ("request id", re.compile(r"chatcmpl-[0-9a-f]{8,}")),
    ("object address", re.compile(r" at 0x[0-9a-f]+")),
)
# The Prometheus exposition (GET /metrics with METRICS_ENABLED on): only what two runs of the
# same tree were shown to vary. Per-process samples, measured durations, the per-process
# instance id. Counts of requests and outcomes stay compared.
METRICS_MASKS = (
    ("per-process sample", re.compile(r"^((?:process|python_gc)_\S+ )\S+$", re.MULTILINE)),
    ("durations", re.compile(r"^(\S+_seconds_(?:sum|bucket)(?:\{[^}]*\})? )\S+$", re.MULTILINE)),
    ("process id", re.compile(r'(service_instance_id=")[^"]*(")')),
)
# Outbound request headers left out of the comparison, with the reason; none so far, since two
# runs of the same tree send the same headers.
OUTBOUND_HEADERS_EXCLUDED: dict[str, str] = {}
_KEY_VALUE = re.compile(r'("(' + "|".join(map(re.escape, MASKED_KEYS)) + r')"\s*:\s*)'
                        r'("(?:[^"\\]|\\.)*"|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)')

ANSWER_QUERY = "IEA500I restart the widget service"
DOC_ID = "SYN-0001-00"
SITE_DOC_ID = "SITE-PROC-WIDGET"
HEADING = "Chapter 2 > IEA500I"


# ---------------------------------------------------------------------------------- canon/mask


def canon(value: Any) -> Any:
    """A JSON-able, order-stable form of an argument, payload or response."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return "NaN" if value != value else value  # noqa: PLR0124 - NaN is the one value unequal to itself
    if isinstance(value, bytes):
        try:
            return canon(json.loads(value))
        except ValueError:
            return {"bytes": hashlib.sha256(value).hexdigest(), "len": len(value)}
    if isinstance(value, dict):
        return {str(k): canon(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple)):
        return [canon(v) for v in value]
    if isinstance(value, (set, frozenset)):
        return sorted((canon(v) for v in value), key=lambda v: json.dumps(v, sort_keys=True))
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        with contextlib.suppress(Exception):  # a model that cannot dump is shown by repr
            return {"__type__": type(value).__name__, **canon(dump(mode="json"))}
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {"__type__": type(value).__name__, **canon(dataclasses.asdict(value))}
    if isinstance(value, SimpleNamespace):
        return canon(vars(value))
    tolist = getattr(value, "tolist", None)
    if callable(tolist):
        return canon(tolist())
    return {"__repr__": repr(value)}


def mask(value: Any, counts: dict[str, int]) -> Any:
    """Replace volatile values by name; JSON text inside strings is parsed first."""
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            label = MASKED_KEYS.get(key)
            if label is not None and item is not None:
                counts[label] = counts.get(label, 0) + 1
                out[key] = f"<{label}>"
            else:
                out[key] = mask(item, counts)
        return out
    if isinstance(value, list):
        return [mask(v, counts) for v in value]
    if isinstance(value, str):
        stripped = value.strip()
        if stripped[:1] in "{[" and stripped[-1:] in "}]":
            try:
                parsed = json.loads(stripped)
            except ValueError:
                parsed = None
            if isinstance(parsed, (dict, list)):
                # The parsed fields for a readable diff, and the exact text as emitted.
                return {"__json__": mask(canon(parsed), {}), "__text__": mask_text(value, counts)}
        return mask_text(value, counts)
    return value


def mask_text(text: str, counts: dict[str, int]) -> str:
    """The exact text with only the named volatile values replaced (JSON keys and shapes)."""
    def by_key(m: re.Match) -> str:
        label = MASKED_KEYS[m.group(2)]
        counts[label] = counts.get(label, 0) + 1
        return f'{m.group(1)}"<{label}>"'

    text = _KEY_VALUE.sub(by_key, text)
    for label, pattern in MASKED_VALUE_PATTERNS:
        text, hits = pattern.subn(f"<{label}>", text)
        if hits:
            counts[label] = counts.get(label, 0) + hits
    return text


def mask_metrics(text: str, counts: dict[str, int]) -> str:
    for label, pattern in METRICS_MASKS:
        text, hits = pattern.subn(lambda m, lab=label: m.group(1) + f"<{lab}>" + (
            m.group(2) if m.re.groups > 1 else ""), text)
        if hits:
            counts[label] = counts.get(label, 0) + hits
    return text


def mask_headers(headers: list[tuple[str, str]], counts: dict[str, int]) -> list[list[str]]:
    out = []
    for name, val in headers:
        label = MASKED_HEADERS.get(name.lower())
        if label is not None:
            counts[label] = counts.get(label, 0) + 1
            out.append([name.lower(), f"<{label}>"])
        else:
            out.append([name.lower(), mask(val, counts)])
    return sorted(out)


# ---------------------------------------------------------------------------------- recorders


class Capture:
    """Per-surface buckets; the current bucket is the recipe in flight."""

    def __init__(self) -> None:
        self.bucket = "lifespan:start"
        self.outbound: dict[str, list] = {}
        self.qdrant: dict[str, list] = {}
        self.logs: dict[str, list] = {}
        self.stdio: dict[str, dict[str, list[str]]] = {}

    def add(self, surface: dict[str, list], item: Any) -> None:
        surface.setdefault(self.bucket, []).append(item)


CAP = Capture()


def _sse(chunks: list[dict]) -> bytes:
    return "".join(f"data: {json.dumps(c)}\n\n" for c in chunks).encode() + b"data: [DONE]\n\n"


class ModelResponder:
    """Answers every outbound HTTP request in-process and records its method, URL and body."""

    def __init__(self, answer: str, dim: int) -> None:
        self.answer = answer
        self.dim = dim

    def respond(self, request: Any, body: bytes) -> Any:
        import httpx2

        url = str(request.url)
        path = request.url.path
        parsed = canon(body) if body else None
        headers = [[k, v] for k, v in request.headers.multi_items()
                   if k.lower() not in OUTBOUND_HEADERS_EXCLUDED]
        CAP.add(CAP.outbound, {"method": request.method, "url": url, "headers": headers,
                               "body": parsed})
        data = parsed if isinstance(parsed, dict) else {}
        if path.endswith("/chat/completions"):
            usage = {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}
            if data.get("stream"):
                words = self.answer.split(" ")
                chunks = [{"id": "chatcmpl-offpath", "object": "chat.completion.chunk", "created": 0,
                           "model": data.get("model"),
                           "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""},
                                        "finish_reason": None}]}]
                for i, word in enumerate(words):
                    piece = word if i == 0 else " " + word
                    chunks.append({"id": "chatcmpl-offpath", "object": "chat.completion.chunk",
                                   "created": 0, "model": data.get("model"),
                                   "choices": [{"index": 0, "delta": {"content": piece},
                                                "finish_reason": None}]})
                chunks.append({"id": "chatcmpl-offpath", "object": "chat.completion.chunk",
                               "created": 0, "model": data.get("model"),
                               "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                               "usage": usage})
                return httpx2.Response(200, content=_sse(chunks),
                                       headers={"content-type": "text/event-stream"})
            return httpx2.Response(200, json={
                "id": "chatcmpl-offpath", "object": "chat.completion", "created": 0,
                "model": data.get("model"),
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": self.answer}}],
                "usage": usage})
        if path.endswith("/tokenize"):
            size = len(json.dumps(data, sort_keys=True))
            return httpx2.Response(200, json={"count": size // 4 + 1, "max_model_len": 1048576})
        if path.endswith("/embeddings"):
            inputs = data.get("input") or []
            inputs = [inputs] if isinstance(inputs, str) else inputs
            return httpx2.Response(200, json={"data": [
                {"index": i, "object": "embedding", "embedding": [0.1] * self.dim}
                for i in range(len(inputs))]})
        if path.endswith(("/rerank", "/score")):
            docs = data.get("documents") or data.get("text_2") or data.get("texts") or []
            return httpx2.Response(200, json={
                "results": [{"index": i, "relevance_score": 0.5} for i in range(len(docs))],
                "data": [{"index": i, "score": 0.5} for i in range(len(docs))]})
        if path == "/readyz":
            return httpx2.Response(200, text="all shards are ready")
        if path.endswith("/models"):
            return httpx2.Response(200, json={"data": [{"id": "offpath-reasoning"},
                                                       {"id": "offpath-embed"}]})
        return httpx2.Response(404, json={"error": "offpath responder: no such endpoint"})


def install_transport(responder: ModelResponder) -> None:
    import httpx2

    def handle(_self, request):
        return responder.respond(request, request.read())

    async def handle_async(_self, request):
        return responder.respond(request, await request.aread())

    httpx2.HTTPTransport.handle_request = handle
    httpx2.AsyncHTTPTransport.handle_async_request = handle_async


class RecordingQdrant:
    """Every Qdrant client call, recorded by method and arguments, answered by the tree's
    fakes: the serving store (aliases, manifest, publication) by AliasQdrant, stored chunks
    by StoredChunksFake, ranked search by QdrantFake."""

    def __init__(self, store: Any, stored: Any, ranked: Any, physical: str) -> None:
        self._store, self._stored, self._ranked, self._physical = store, stored, ranked, physical

    def __getattr__(self, name: str):
        if name.startswith("__"):
            raise AttributeError(name)

        async def call(*args, **kwargs):
            CAP.add(CAP.qdrant, {"method": name, "args": canon(list(args)),
                                 "kwargs": canon(kwargs)})
            return await self._dispatch(name, args, kwargs)

        return call

    async def _dispatch(self, name: str, args: tuple, kwargs: dict) -> Any:
        if name in ("close", "aclose"):
            return None
        if name in ("query_points", "query_batch_points"):
            result = getattr(self._ranked, name)(*args, **kwargs)
            return await result if asyncio.iscoroutine(result) else result
        collection = args[0] if args else kwargs.get("collection_name", kwargs.get("name"))
        if name in ("retrieve", "scroll") and collection == self._physical:
            return await getattr(self._stored, name)(*args, **kwargs)
        target = getattr(self._store, name, None)
        if target is None:
            raise RuntimeError(f"offpath Qdrant double has no {name}")
        result = target(*args, **kwargs)
        return await result if asyncio.iscoroutine(result) else result


class _Tee(io.TextIOBase):
    """sys.stdout or sys.stderr: every write is kept for the recipe in flight, then passed on."""

    def __init__(self, name: str, stream) -> None:
        self.name, self.stream = name, stream

    def write(self, text: str) -> int:
        CAP.stdio.setdefault(CAP.bucket, {}).setdefault(self.name, []).append(text)
        return self.stream.write(text)

    def flush(self) -> None:
        self.stream.flush()

    def fileno(self) -> int:
        return self.stream.fileno()

    def isatty(self) -> bool:
        return False


def install_stdio_capture() -> None:
    sys.stdout = _Tee("stdout", sys.stdout)
    sys.stderr = _Tee("stderr", sys.stderr)


def install_log_capture(formatter_factory) -> None:
    """Every record any logger emits, at Logger.handle (the app replaces root handlers)."""
    standard = set(vars(logging.LogRecord("n", 0, "p", 0, "m", (), None))) | {"message", "asctime"}
    original = logging.Logger.handle
    formatter = formatter_factory() if formatter_factory else None

    def handle(self, record):
        try:
            message = record.getMessage()
        except Exception as exc:  # noqa: BLE001 - an unformattable record is itself a finding
            message = f"<unformattable {type(exc).__name__}>"
        extras = {k: canon(v) for k, v in vars(record).items() if k not in standard}
        item = {"logger": record.name, "level": record.levelname, "message": message,
                "extras": extras, "exc": record.exc_info[0].__name__ if record.exc_info else None}
        if formatter is not None:
            try:
                item["formatted"] = formatter.format(record)
            except Exception as exc:  # noqa: BLE001
                item["formatted"] = f"<unformattable {type(exc).__name__}>"
        CAP.add(CAP.logs, item)
        return original(self, record)

    logging.Logger.handle = handle


# ---------------------------------------------------------------------------------- recipes

CHAT = {"messages": [{"role": "user", "content": ANSWER_QUERY}]}


def _follow_up(cite: str) -> dict:
    return {"messages": [
        {"role": "user", "content": ANSWER_QUERY},
        {"role": "assistant", "content": "Restart it.\n\nCitations:\n- " + cite},
        {"role": "user", "content": "and then what about IEA500I?"}]}


def _first_reference(ctx: dict) -> str:
    """A reference value from the search recipe's response, else a fixed unknown one."""
    def walk(node):
        if isinstance(node, dict):
            for key in ("reference", "evidence_ref", "evidence_reference"):
                if isinstance(node.get(key), str):
                    return node[key]
            for item in node.values():
                found = walk(item)
                if found:
                    return found
        if isinstance(node, list):
            for item in node:
                found = walk(item)
                if found:
                    return found
        return None
    return walk(ctx.get("search")) or "offpath-unknown-reference"


MALFORMED = {"content": b"{not json", "headers": {"content-type": "application/json"}}

# (path, method) -> [(recipe name, request kwargs or a function of the context)]. A route of
# the app's table without an entry is reported under not_exercised, never skipped silently.
RECIPES: dict[tuple[str, str], list[tuple[str, Any]]] = {
    ("/openapi.json", "GET"): [("get", {})],
    ("/openapi.json", "HEAD"): [("head", {})],
    ("/docs", "GET"): [("get", {})],
    ("/docs", "HEAD"): [("head", {})],
    ("/docs/oauth2-redirect", "GET"): [("get", {})],
    ("/docs/oauth2-redirect", "HEAD"): [("head", {})],
    ("/redoc", "GET"): [("get", {})],
    ("/redoc", "HEAD"): [("head", {})],
    ("/metrics", "GET"): [("get", {})],
    ("/healthz", "GET"): [("get", {})],
    ("/livez", "GET"): [("get", {})],
    ("/v1/search", "POST"): [
        ("query", {"json": {"query": "IEA500I"}}),
        ("empty-query", {"json": {"query": ""}}),
        ("malformed", MALFORMED),
    ],
    ("/v1/evidence/{reference}", "GET"): [
        ("from-search", lambda ctx: {"path": "/v1/evidence/" + _first_reference(ctx)}),
        ("unknown", {"path": "/v1/evidence/offpath-unknown-reference"}),
    ],
    ("/v1/sources", "GET"): [("list", {})],
    ("/v1/answer", "POST"): [
        ("answer", {"json": {"query": ANSWER_QUERY}}),
        ("stream", {"json": {"query": ANSWER_QUERY, "stream": True}}),
        ("malformed", MALFORMED),
    ],
    ("/v1/feedback", "POST"): [
        ("rating", {"json": {"request_id": "0" * 12, "rating": "good"}}),
        ("malformed", MALFORMED),
    ],
    ("/v1/chat", "POST"): [
        ("turn", {"json": CHAT}),
        ("stream", {"json": {**CHAT, "stream": True}}),
        ("follow-up", lambda ctx: {"json": _follow_up(ctx["cite"])}),
        ("no-messages", {"json": {"messages": []}}),
        ("malformed", MALFORMED),
    ],
    ("/v1/chat/completions", "POST"): [
        ("turn", {"json": CHAT}),
        ("stream", {"json": {**CHAT, "stream": True}}),
        ("malformed", MALFORMED),
    ],
}
# Requests outside the route table: the framework's not-found and wrong-method answers.
EXTRA_RECIPES = [
    ("not-found", "GET", "/offpath-no-such-route", {}),
    ("wrong-method", "GET", "/v1/answer", {}),
]
SEARCH_RECIPE = ("/v1/search", "POST", "query")


def route_table(app) -> list[dict]:
    """The app's effective routes, included routers flattened; an object of a kind this
    driver does not know is listed under its type name, so it is never skipped silently."""
    rows = []
    for path, methods, name, endpoint, kind in _flatten(app.routes):
        for method in sorted(methods or ["*"]):
            rows.append({"path": path, "method": method, "name": name,
                         "endpoint": getattr(endpoint, "__qualname__", repr(endpoint)),
                         "kind": kind})
    return rows


def _flatten(routes, prefix: str = ""):
    for route in routes:
        contexts = getattr(route, "effective_route_contexts", None)
        if callable(contexts):  # a router included by reference (newer FastAPI)
            for ctx in contexts():
                original = getattr(ctx, "original_route", None) or ctx
                yield (prefix + ctx.path, getattr(original, "methods", None),
                       getattr(original, "name", None), getattr(ctx, "endpoint", None),
                       type(original).__name__)
            continue
        path = getattr(route, "path", None)
        children = getattr(route, "routes", None)
        if path is not None and not children:
            yield (prefix + path, getattr(route, "methods", None), getattr(route, "name", None),
                   getattr(route, "endpoint", None), type(route).__name__)
        elif children:
            yield from _flatten(children, prefix + (path or ""))
        else:
            yield (f"<{type(route).__name__}>", None, None, None, type(route).__name__)


def _response_item(resp, counts: dict[str, int], *, metrics: bool = False) -> dict:
    """Status, headers and the exact body text (named masks only). A stream is shown as its
    events, split by the SSE rule (a blank line ends an event), so a boundary change differs;
    a JSON body is also shown parsed, for a readable diff."""
    ctype = resp.headers.get("content-type", "")
    item: dict[str, Any] = {"status": resp.status_code,
                            "headers": mask_headers(list(resp.headers.multi_items()), counts)}
    text = mask_text(resp.content.decode("utf-8", errors="backslashreplace"), counts)
    if metrics:
        text = mask_metrics(text, counts)
    if "text/event-stream" in ctype:
        item["events"] = text.split("\n\n")
        return item
    if "json" in ctype:
        with contextlib.suppress(ValueError):
            item["body"] = mask(canon(resp.json()), {})
    item["text"] = text
    return item


# ---------------------------------------------------------------------------------- run


def _under(path: str | None, root: str) -> bool:
    return bool(path) and os.path.realpath(path).startswith(root + os.sep)


def foreign_modules(tree: str) -> list[str]:
    """Loaded product or test modules whose file lies outside the tree."""
    out = []
    for name, module in sorted(sys.modules.items()):
        if name == "mainframe_rag" or name.startswith(("mainframe_rag.", "tests.")) or name == "tests":
            path = getattr(module, "__file__", None)
            if path and not _under(path, tree) and not name.startswith("tests.devtools"):
                out.append(f"{name}={path}")
    return out


def _refuse(capture_path: Path, reason: str, **detail) -> int:
    capture_path.write_text(json.dumps({"refused": reason, **detail}, indent=1, sort_keys=True))
    print(json.dumps({"refused": reason, **detail}), file=sys.stderr)
    return EXIT_UNAVAILABLE


def _unavailable(capture_path: Path, seam: str, exc: BaseException) -> int:
    detail = {"seam": seam, "error": f"{type(exc).__name__}: {str(exc)[:300]}"}
    capture_path.write_text(json.dumps({"unavailable": detail}, indent=1, sort_keys=True))
    print(json.dumps({"unavailable": detail}), file=sys.stderr)
    return EXIT_UNAVAILABLE


def _corpus(models) -> tuple[dict[str, dict], list[Any]]:
    payloads: dict[str, dict] = {}
    for ordinal in range(3):
        chunk_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"offpath/{DOC_ID}/{ordinal}"))
        payloads[chunk_id] = {
            "doc_id": DOC_ID, "title": "Synthetic Reference", "source_rev": "offpath-rev",
            "heading_path": HEADING, "page_start": 5 + ordinal, "page_end": 5 + ordinal,
            "page_label": str(6 + ordinal), "chunk_type": "message", "product": "z/OS",
            "version": "9.9", "message_ids": ["IEA500I"],
            "text": f"IEA500I synthetic text part {ordinal}: restart the widget service.",
            "sha256": "c" * 64,
        }
    # A site text document with the optional header-block payload fields.
    site_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"offpath/{SITE_DOC_ID}/0"))
    payloads[site_id] = {
        "doc_id": SITE_DOC_ID, "title": "Widget restart procedure", "source_rev": "offpath-rev",
        "heading_path": "Restart", "page_start": 0, "page_end": 0, "page_label": "1",
        "chunk_type": "narrative", "product": None, "version": None, "message_ids": [],
        "text": "Stop the widget task, then start it again and check for IEA500I.",
        "sha256": "d" * 64, "text_kind": "markdown",
        "header_kind": "procedure", "header_area": "OFFPATH-AREA", "header_audience": "operators",
        "header_owner": "OFFPATH-OWNER", "header_status": "current", "header_version": "1.0",
        "header_reviewed": "not stated", "header_review_by": "not stated",
        "header_source": "offpath.docx, sha256 " + "e" * 64 + ", migrated not stated",
        "header_source_file": "offpath.docx", "header_source_sha256": "e" * 64,
        "header_migrated": "not stated",
    }
    ids = list(payloads)
    ranked = (ids[1], site_id, ids[0])
    points = [models.ScoredPoint(id=pid, version=1, score=0.9 - 0.1 * n, payload=dict(payloads[pid]))
              for n, pid in enumerate(ranked)]
    return payloads, points


def run(tree: str, capture_path: Path, sets: dict[str, str]) -> int:
    import mainframe_rag

    if not _under(mainframe_rag.__file__, tree):
        return _refuse(capture_path, "side imports another tree's source",
                       mainframe_rag=mainframe_rag.__file__, tree=tree)
    try:
        from tests import fakes
    except Exception as exc:  # noqa: BLE001
        return _unavailable(capture_path, "tests/fakes.py", exc)
    if not _under(fakes.__file__, tree):
        return _refuse(capture_path, "side imports another tree's fakes",
                       fakes=fakes.__file__, tree=tree)
    for key in list(os.environ):
        if key in HERMETIC_ENV or key in sets:
            del os.environ[key]
    os.environ.update(HERMETIC_ENV)
    os.environ.update(sets)
    try:
        import httpx2
        import qdrant_client
        from fastapi.testclient import TestClient
        from qdrant_client import models

        from mainframe_rag.agent import app as app_mod
        from mainframe_rag.agent.serving import ServingGate
        from mainframe_rag.config import load_settings
        from mainframe_rag.ingest.rules_version import extraction_rules_version
        from mainframe_rag.retrieve.query import hit_from_payload
    except Exception as exc:  # noqa: BLE001
        return _unavailable(capture_path, "import", exc)
    _ = httpx2
    try:
        from mainframe_rag.logs import JsonFormatter
    except ImportError:
        JsonFormatter = None

    settings = load_settings()
    alias = settings.qdrant_collection
    physical = f"{alias}__genoffpath"
    control = f"{physical}__completions"
    payloads, points = _corpus(models)
    try:
        build_aliases, publications = fakes.published_build(alias, physical)
        store = fakes.AliasQdrant(
            aliases={alias: physical, **build_aliases},
            manifests={control: fakes.manifest_envelope(settings, extraction_rules_version(), control)},
            points={physical}, publications=publications)
        stored = fakes.StoredChunksFake(payloads)
        ranked = fakes.QdrantFake(points, points)
    except Exception as exc:  # noqa: BLE001
        return _unavailable(capture_path, "tests/fakes.py store doubles", exc)
    first = next(iter(payloads))
    cite = hit_from_payload(first, payloads[first], 1.0).cite
    site = next(k for k, v in payloads.items() if v["doc_id"] == SITE_DOC_ID)
    site_cite = hit_from_payload(site, payloads[site], 1.0).cite
    answer = (f"Restart the widget service after IEA500I.\n\nCitations:\n- {cite}\n"
              f"- {site_cite}\n")
    install_transport(ModelResponder(answer, int(HERMETIC_ENV["DENSE_DIM"])))
    install_log_capture(JsonFormatter)
    install_stdio_capture()
    constructed: list = []

    def qdrant_factory(*args, **kwargs):
        constructed.append({"args": canon(list(args)), "kwargs": canon(kwargs)})
        return RecordingQdrant(store, stored, ranked, physical)

    qdrant_client.AsyncQdrantClient = qdrant_factory
    # One validation at start-up and one per readiness probe: the TTL never lapses mid-run, so
    # which request re-validates does not depend on the host's speed.
    app_mod.serving_gate = ServingGate(10**9)

    app = app_mod.app
    responses: dict[str, Any] = {}
    counts: dict[str, dict[str, int]] = {"responses": {}, "logs": {}, "stdio": {}}
    ctx: dict[str, Any] = {"cite": cite}
    exercised: list[str] = []
    with TestClient(app, raise_server_exceptions=False) as client:
        startup_settings = canon(app_mod.settings.away_from_default()) if hasattr(
            app_mod.settings, "away_from_default") else None
        table = route_table(app)  # after start-up: a route added there is listed too
        plan = []
        for row in table:
            for name, spec in RECIPES.get((row["path"], row["method"]), []):
                plan.append((row["path"], row["method"], name, spec))
        plan.sort(key=lambda p: (p[:3] != SEARCH_RECIPE, ))  # search first: evidence reads it
        for path, method, name, spec in plan:
            kw = dict(spec(ctx) if callable(spec) else spec)
            url = kw.pop("path", path)
            key = f"{method} {path} {name}"
            CAP.bucket = key
            resp = client.request(method, url, **kw)
            if (path, method, name) == SEARCH_RECIPE:
                try:
                    ctx["search"] = resp.json()
                except ValueError:
                    ctx["search"] = None
            responses[key] = _response_item(resp, counts["responses"],
                                            metrics=path == "/metrics")
            exercised.append(f"{method} {path}")
        for name, method, url, kw in EXTRA_RECIPES:
            key = f"{method} {url} {name}"
            CAP.bucket = key
            responses[key] = _response_item(client.request(method, url, **kw), counts["responses"])
        CAP.bucket = "lifespan:stop"
    sys.stdout.flush()
    sys.stderr.flush()
    sys.stdout, sys.stderr = sys.__stdout__, sys.__stderr__
    openapi = canon(app.openapi())
    foreign = foreign_modules(tree)
    if foreign:
        return _refuse(capture_path, "side imports another tree's source", modules=foreign[:20],
                       tree=tree)
    not_exercised = sorted({f"{r['method']} {r['path']}" for r in table} - set(exercised))
    answered: dict[str, list[int]] = {}
    for key, item in responses.items():
        method, path, _name = key.split(" ", 2)
        answered.setdefault(f"{method} {path}", []).append(item["status"])
    refusal_only = sorted(route for route, codes in answered.items()
                          if route in exercised and all(code >= 400 for code in codes))

    capture = {
        "tree": tree,
        "mainframe_rag": mainframe_rag.__file__,
        "fakes": fakes.__file__,
        "python": sys.version.split()[0],
        "env": {**HERMETIC_ENV, **sets},
        "settings_away_from_default": startup_settings,
        "routes": table,
        "not_exercised": not_exercised,
        "refusal_only": refusal_only,
        "surfaces": {
            "routes": {f"{r['method']} {r['path']}": r for r in table},
            "responses": responses,
            "outbound": canon(CAP.outbound),
            "qdrant": {**canon(CAP.qdrant), "client construction": canon(constructed)},
            "logs": {k: mask(canon(v), counts["logs"]) for k, v in CAP.logs.items()},
            "stdio": {k: {name: mask_text("".join(parts), counts["stdio"]).split("\n")
                          for name, parts in sorted(streams.items())}
                      for k, streams in CAP.stdio.items()},
            "openapi": openapi_items(openapi),
        },
    }
    for surface, hits in counts.items():
        capture["surfaces"][surface]["masks applied"] = dict(sorted(hits.items()))
    capture_path.write_text(json.dumps(capture, indent=1, sort_keys=True, ensure_ascii=False))
    return EXIT_OK


def openapi_items(doc: dict) -> dict[str, Any]:
    items: dict[str, Any] = {}
    for key, value in doc.items():
        if key == "paths":
            for path, ops in value.items():
                for method, op in ops.items():
                    items[f"path {method.upper()} {path}"] = op
        elif key == "components":
            for section, entries in value.items():
                for name, schema in entries.items():
                    items[f"component {section}/{name}"] = schema
        else:
            items[f"document {key}"] = value
    return items


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--tree", required=True)
    parser.add_argument("--capture", required=True)
    parser.add_argument("--set", action="append", default=[], metavar="KEY=VALUE")
    args = parser.parse_args(argv)
    sets = dict(item.split("=", 1) for item in args.set)
    tree = os.path.realpath(args.tree)
    capture = Path(args.capture)
    try:
        return run(tree, capture, sets)
    except Exception as exc:  # noqa: BLE001 - a crashed side is unavailable, not identical
        return _unavailable(capture, "driver", exc)


if __name__ == "__main__":
    sys.exit(main())
