"""Where one answer spends its time between its stages, through the real app on counting fakes.

    python -m tests.devtools.profile_answer [--route /v1/chat] [--prior-turns K] [--excerpts E]
        [--gateway-delay-ms D] [--delay KIND=MS ...] [--count-stuck N] [--rerank] [--sweep]
        --out DIR

One in-process request through the agent app (its real lifespan, routes, retrieval, prompt build
and answer core) with counting fakes at the seams the HTTP suites swap: the model, the token
counter, the embedder, the reranker and the Qdrant reader. Each fake counts its calls and may
sleep a fixed delay. For each configuration the tool sends a warm-up request (discarded), one
plain request (the response's own stage timings and the outbound calls by kind) and one request
under cProfile with a CPU timer (local CPU by stage; fake sleeps are not CPU).

--excerpts sets ANSWER_HIT_LIMIT (the store fake holds twice as many points); --prior-turns is the
number of history messages before the new user message (CHAT_MAX_TURNS counts messages);
--count-stuck N makes the first N token counts answer the model window (a count that does not
fall; -1 for every count), the shape that runs the prompt-trim loop to its bound.

report.json carries counts and timings only: no request, prompt or answer text. The generated
corpus and questions are original word salad from a seeded generator.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import cProfile
import json
import logging
import os
import random
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from tests.devtools.profile_ingest import REPO_ROOT, _load_mock, host_sample

KINDS = ("token-count", "embed", "rerank", "model", "qdrant")
COLLECTION = "profile_answer"
_WORDS = (
    "valve", "controller", "ledger", "spool", "relay", "buffer", "cadence", "routine",
    "operator", "console", "setting", "record", "channel", "queue", "member", "library",
    "volume", "extent", "catalog", "limit", "interval", "request", "response", "restart",
    "status", "counter", "window", "pointer", "segment", "marker", "harbour", "lantern",
    "quarry", "meadow", "ember", "thistle", "copper", "orchard", "compares", "stores",
)


def _words(rng: random.Random, count: int) -> str:
    return " ".join(rng.choice(_WORDS) for _ in range(count))


def _text(rng: random.Random, chars: int) -> str:
    out: list[str] = []
    size = 0
    while size < chars:
        sentence = _words(rng, rng.randint(8, 16)).capitalize() + "."
        out.append(sentence)
        size += len(sentence) + 1
    return " ".join(out)[:chars]


# ---------------------------------------------------------------------------------------------
# Counting fakes
# ---------------------------------------------------------------------------------------------
class Calls:
    """Calls and fake waits by kind and by operation; a delay keyed by an operation (for example
    model.answer) wins over one keyed by its kind (model)."""

    def __init__(self, delays: dict[str, float]) -> None:
        self.delays = dict(delays)
        self.reset()

    def reset(self) -> None:
        self.counts = dict.fromkeys(KINDS, 0)
        self.ops: dict[str, int] = {}
        self.waited_ms: dict[str, float] = {}
        self.intervals: list[tuple[str, float, float]] = []

    def _note(self, kind: str, op: str) -> float:
        delay = self.delays.get(op, self.delays.get(kind, 0.0))
        self.counts[kind] += 1
        self.ops[op] = self.ops.get(op, 0) + 1
        if delay:
            self.waited_ms[op] = self.waited_ms.get(op, 0.0) + delay
        return delay / 1000.0

    def sync(self, kind: str, op: str) -> None:
        delay = self._note(kind, op)
        if delay:
            started = time.perf_counter()
            time.sleep(delay)
            self.intervals.append((op, started, time.perf_counter()))

    async def wait(self, kind: str, op: str) -> None:
        delay = self._note(kind, op)
        if delay:
            started = time.perf_counter()
            await asyncio.sleep(delay)
            self.intervals.append((op, started, time.perf_counter()))


class CountingEmbedder:
    """Dense query vectors are one embed request each; sparse query terms are local (BM25 in the
    product), so they are not an outbound call and are not counted as one."""

    def __init__(self, calls: Calls, dim: int) -> None:
        self.calls, self.dim = calls, dim

    def dense(self, texts):
        self.calls.sync("embed", "embed.dense")
        return [[1.0 / self.dim ** 0.5] * self.dim for _ in texts]

    def dense_query(self, queries):
        return self.dense(queries)

    def sparse(self, texts):
        return [([1, 2, 3], [1.0, 1.0, 1.0]) for _ in texts]

    def sparse_query(self, queries):
        return self.sparse(queries)


class CountingReranker:
    def __init__(self, calls: Calls) -> None:
        self.calls = calls

    def score(self, query, texts):
        self.calls.sync("rerank", "rerank.score")
        return [1.0 - i / (len(texts) + 1) for i in range(len(texts))]


class CountingTokenizer:
    """A remote counter: one request per count call. The count is the estimator's unless the
    call is one of the first count_stuck calls, which answer the whole model window."""

    remote_confirmed = True
    source = "devtools-counting"

    def __init__(self, calls: Calls, window: int, count_stuck: int) -> None:
        from mainframe_rag.agent.tokenizer import FallbackTokenizer

        self.calls, self.window, self.count_stuck = calls, window, count_stuck
        self._estimate = FallbackTokenizer()
        self._n = 0

    def _stuck(self) -> bool:
        self._n += 1
        return self.count_stuck < 0 or self._n <= self.count_stuck

    def count_tokens(self, text: str) -> int:
        self.calls.sync("token-count", "tokenize.text")
        return self.window if self._stuck() else self._estimate.count_tokens(text)

    def count_messages(self, messages, *, reasoning_effort=None) -> int:
        self.calls.sync("token-count", "tokenize.messages")
        if self._stuck():
            return self.window
        return self._estimate.count_messages(messages, reasoning_effort=reasoning_effort)


class CountingModel:
    """scripts/mock_vllm.py's replies: the excerpt-selection call keeps the first candidates, an
    answer cites hit 1, so the answer verifies. Operations: model.select and model.answer."""

    def __init__(self, calls: Calls) -> None:
        self.calls = calls
        self._mock = _load_mock(8)

    def _op_reply(self, messages) -> tuple[str, str]:
        plain = [{"role": m.role, "content": m.content} for m in messages]
        limit = self._mock._select_limit(plain)
        if limit is not None:
            return "model.select", self._mock._select_content(plain, limit)
        return "model.answer", self._mock._chat_content(plain)

    async def chat(self, messages, reasoning_effort=None, temperature=None):
        from mainframe_rag.ports import ChatResult, TokenUsage

        op, reply = self._op_reply(messages)
        await self.calls.wait("model", op)
        return ChatResult(content=reply, finish_reason="stop",
                          usage=TokenUsage(prompt_tokens=1, completion_tokens=1, total_tokens=2))

    async def chat_stream(self, messages, reasoning_effort=None, temperature=None):
        from mainframe_rag.ports import TokenUsage

        op, reply = self._op_reply(messages)
        await self.calls.wait("model", op)
        yield {"type": "token", "delta": reply, "ttft_ms": 0}
        yield {"type": "done", "finish_reason": "stop",
               "usage": TokenUsage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
               "ttft_ms": 0}


def make_store(calls: Calls, points: int, chunk_chars: int, seed: int):
    """tests/fakes.StoredChunksFake (retrieve and scroll with the server's semantics) plus the
    query calls retrieval makes; every call is counted as one Qdrant request."""
    from qdrant_client import models

    from mainframe_rag.ingest.chunk import make_chunk_id
    from tests.fakes import StoredChunksFake

    rng = random.Random(f"store:{seed}")
    payloads: dict[str, dict] = {}
    for i in range(points):
        doc, page = divmod(i, 8)
        rev = f"devtools-rev-{doc}"
        heading = f"Chapter {doc + 1} > Invented topic {page}"
        chunk_id = make_chunk_id(rev, heading, page, 0)
        payloads[chunk_id] = {
            "doc_id": f"ZZ91-{doc:04d}-00", "title": f"Invented Reference {doc}",
            "source_rev": rev, "heading_path": heading, "page_start": page, "page_end": page,
            "page_label": str(page + 1), "chunk_type": "narrative",
            "text": _text(rng, chunk_chars), "product": "z/OS", "version": "9.9",
            "message_ids": [],
        }
    ranked = list(payloads)

    class CountingStore(StoredChunksFake):
        async def query_batch_points(self, collection, requests, **_):
            await calls.wait("qdrant", "qdrant.query_batch_points")
            return [SimpleNamespace(points=self._scored(getattr(r, "limit", 10) or 10))
                    for r in requests]

        async def query_points(self, collection, query=None, using=None, limit=10, **_):
            await calls.wait("qdrant", "qdrant.query_points")
            return SimpleNamespace(points=self._scored(limit))

        def _scored(self, limit: int):
            return [models.ScoredPoint(id=pid, version=1, score=1.0 - n / (len(ranked) + 1),
                                       payload=dict(payloads[pid]))
                    for n, pid in enumerate(ranked[:limit])]

        async def retrieve(self, name, ids, **kwargs):
            await calls.wait("qdrant", "qdrant.retrieve")
            return await super().retrieve(name, ids, **kwargs)

        async def scroll(self, name, **kwargs):
            await calls.wait("qdrant", "qdrant.scroll")
            return await super().scroll(name, **kwargs)

        async def count(self, *args, **kwargs):
            await calls.wait("qdrant", "qdrant.count")
            return SimpleNamespace(count=len(payloads))

    return CountingStore(payloads)


# ---------------------------------------------------------------------------------------------
# Local CPU by stage: a fixed mapping from a function's file to a stage (first match wins). A
# C built-in's own time goes to the stage of the function that called it.
# ---------------------------------------------------------------------------------------------
CPU_STAGES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("fakes (not product)", ("tests/devtools/", "tests/fakes.py", "scripts/mock_vllm.py")),
    ("retrieval", ("mainframe_rag/retrieve/",)),
    ("prompt build and token counting", (
        "mainframe_rag/agent/answer.py", "mainframe_rag/agent/tokenizer.py",
        "mainframe_rag/agent/user_message.py", "mainframe_rag/agent/chat_turn.py",
        "mainframe_rag/agent/request_text.py")),
    ("excerpt expansion and selection", (
        "mainframe_rag/agent/answer_expand.py", "mainframe_rag/agent/answer_select.py")),
    ("evidence and citations", (
        "mainframe_rag/agent/evidence.py", "mainframe_rag/agent/cites.py")),
    ("answer core", (
        "mainframe_rag/agent/answer_core.py", "mainframe_rag/agent/model_adapter.py",
        "mainframe_rag/agent/core_ports.py", "mainframe_rag/agent/answer_research.py",
        "mainframe_rag/agent/answer_tools.py")),
    ("route, validation and serialisation", (
        "mainframe_rag/agent/", "mainframe_rag/ports.py", "fastapi/", "starlette/",
        "pydantic", "httpx", "h11", "json/", "anyio/")),
    ("telemetry and logging", (
        "opentelemetry/", "logging/", "mainframe_rag/logs.py", "mainframe_rag/tracing.py")),
    ("event loop and threads", ("asyncio/", "concurrent/", "threading.py", "selectors.py")),
    ("other", ("",)),
)
# Stages whose work runs inside a timed leg (embed_ms, qdrant_ms, rerank_ms, llm_ms): all other
# local CPU lands in unattributed_ms.
TIMED_STAGES = ("retrieval", "fakes (not product)")
# Outbound operations no stage timer covers: the excerpt-selection model call (llm_ms times the
# answer call only), the token counts of the prompt build, and excerpt expansion's reads.
UNTIMED_OPS = ("model.select", "tokenize.messages", "tokenize.text", "qdrant.retrieve",
               "qdrant.scroll", "qdrant.count")


def _union_ms(intervals: list[tuple[float, float]]) -> float:
    """Wall time covered by intervals, overlaps counted once."""
    total, end = 0.0, float("-inf")
    for start, stop in sorted(intervals):
        if stop <= end:
            continue
        total += stop - max(start, end)
        end = stop
    return total * 1000


def _stage_of(path: str) -> str:
    for stage, markers in CPU_STAGES:
        if any(marker in path for marker in markers):
            return stage
    return "other"


def cpu_by_stage(stats: dict) -> dict[str, float]:
    """Self CPU seconds per stage; a built-in's self time follows its callers."""
    out = {stage: 0.0 for stage, _ in CPU_STAGES}
    for (path, _line, _name), (_cc, _nc, tt, _ct, callers) in stats.items():
        if path != "~":
            out[_stage_of(path)] += tt
            continue
        if not callers:
            out["other"] += tt
            continue
        for caller, record in callers.items():
            caller_path = caller[0]
            out["other" if caller_path == "~" else _stage_of(caller_path)] += record[2]
    return {stage: round(seconds, 6) for stage, seconds in out.items()}


def top_untimed(stats: dict, n: int = 10) -> list[dict]:
    """The functions with the most own CPU outside the timed legs: the CPU part of
    unattributed_ms only (waits are in unattributed_split)."""
    rows = []
    for (path, line, name), (_cc, nc, tt, ct, _callers) in stats.items():
        if path == "~" or _stage_of(path) in TIMED_STAGES:
            continue
        rows.append((tt, ct, nc, path, line, name))
    rows.sort(reverse=True)
    return [{"function": f"{_short(p)}:{ln}:{nm}", "stage": _stage_of(p), "calls": nc,
             "self_ms": round(tt * 1000, 3), "cum_ms": round(ct * 1000, 3)}
            for tt, ct, nc, p, ln, nm in rows[:n]]


def _short(path: str) -> str:
    for marker in ("site-packages/", "src/", "lib/python"):
        if marker in path:
            return path.split(marker, 1)[1]
    return path


# ---------------------------------------------------------------------------------------------
# One configuration
# ---------------------------------------------------------------------------------------------
class _LogCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[dict] = []

    def emit(self, record: logging.LogRecord) -> None:
        try:
            payload = json.loads(record.getMessage())
        except (ValueError, TypeError):
            return
        if isinstance(payload, dict) and "elapsed_ms" in payload and "llm_ms" in payload:
            self.lines.append(payload)


def _settings_bounds() -> dict[str, tuple[object, object]]:
    from mainframe_rag.config import Settings

    out = {}
    for name in SWEPT:
        field = Settings.model_fields[name]
        ceiling = next((m.le for m in field.metadata if getattr(m, "le", None) is not None), None)
        out[name] = (field.default, ceiling)
    return out


# The prompt-shaping settings a sweep row moves together; chat_max_body_chars rises with them at
# the ceilings so the longest history is admitted rather than refused.
SWEPT = ("answer_hit_limit", "chat_max_turns", "chat_max_prior_turn_chars",
         "prompt_max_context_chars", "prompt_max_context_chars_complex",
         "prompt_max_chunk_chars", "prompt_max_chunk_chars_complex", "chat_max_body_chars",
         "llm_max_model_len")


def _base_env() -> dict[str, str]:
    stand_in = "http://127.0.0.1:9"
    return {
        "QDRANT_URL": stand_in, "QDRANT_COLLECTION": COLLECTION,
        "EMBED_MODE": "vllm", "EMBED_BASE_URL": f"{stand_in}/v1",
        "EMBED_MODEL": "stand-in-embed", "EMBED_MODEL_REVISION": "stand-in-rev", "DENSE_DIM": "8",
        "LLM_BASE_URL": f"{stand_in}/v1", "LLM_MODEL_REASONING": "stand-in-reasoning",
        # The app's own counter is replaced after start-up; "estimate" keeps start-up offline.
        "LLM_TOKEN_COUNT_SOURCE": "estimate",
        "HTTP_CONNECT_RETRIES": "0", "ORT_DISABLE_TELEMETRY": "1",
        "OTEL_EXPORTER_OTLP_ENDPOINT": "", "LOG_LEVEL": "INFO",
    }


def _question(rng: random.Random) -> str:
    return "How does the " + _words(rng, 6) + " behave after a restart?"


def _body(route: str, prior: int, prior_chars: int, rng: random.Random) -> dict:
    question = _question(rng)
    if route == "/v1/answer":
        return {"query": question}
    history = [{"role": "user" if i % 2 == 0 else "assistant", "content": _text(rng, prior_chars)}
               for i in range(prior)]
    if history and history[-1]["role"] == "user":
        history.append({"role": "assistant", "content": _text(rng, prior_chars)})
    return {"messages": [*history, {"role": "user", "content": question}]}


async def _one_config(cfg: dict) -> dict:
    import httpx

    from mainframe_rag.agent import app as app_mod
    from tests.fakes import ServingGateFake

    calls = Calls(cfg["delays"])
    env = {**_base_env(), **cfg["env"]}
    saved_env = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    seams = ("serving_gate", "llm", "tokenizer", "embedder", "reranker", "qdrant")
    saved_seams = {name: getattr(app_mod, name, None) for name in seams}
    app_mod.serving_gate = ServingGateFake()
    rng = random.Random(f"answer:{cfg['seed']}")
    capture = _LogCapture()
    root = logging.getLogger()
    saved_handlers, saved_level = list(root.handlers), root.level
    try:
        async with app_mod.lifespan(app_mod.app):
            settings = app_mod.settings
            root.handlers = [capture]
            app_mod.llm = CountingModel(calls)
            app_mod.tokenizer = CountingTokenizer(calls, settings.llm_max_model_len,
                                                  cfg["count_stuck"])
            app_mod.embedder = CountingEmbedder(calls, 8)
            app_mod.reranker = CountingReranker(calls) if cfg["rerank"] else None
            app_mod.qdrant = make_store(calls, max(2 * settings.answer_hit_limit, 16),
                                        cfg["chunk_chars"], cfg["seed"])
            transport = httpx.ASGITransport(app=app_mod.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://agent") as client:
                body = _body(cfg["route"], cfg["prior_turns"], settings.chat_max_prior_turn_chars,
                             rng)
                await client.post(cfg["route"], json=body, timeout=600)  # warm-up, discarded
                runs = {}
                for mode in ("plain", "cprofile"):
                    calls.reset()
                    capture.lines.clear()
                    if hasattr(app_mod.tokenizer, "_n"):
                        app_mod.tokenizer._n = 0
                    profile = cProfile.Profile(time.process_time) if mode == "cprofile" else None
                    cpu = time.process_time()
                    started = time.perf_counter()
                    if profile is not None:
                        profile.enable()
                    try:
                        resp = await client.post(cfg["route"], json=body, timeout=600)
                    finally:
                        if profile is not None:
                            profile.disable()
                    wall_ms = (time.perf_counter() - started) * 1000
                    cpu_ms = (time.process_time() - cpu) * 1000
                    runs[mode] = _measure(resp, capture, calls, wall_ms, cpu_ms, profile)
            applied = {name: getattr(settings, name) for name in SWEPT}
    finally:
        root.handlers, root.level = saved_handlers, saved_level
        for name, value in saved_seams.items():
            setattr(app_mod, name, value)
        for key, value in saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    return {"config": {k: v for k, v in cfg.items() if k != "env"}, "settings": applied,
            "env": cfg["env"], **runs}


def _server_timing(header: str | None) -> dict[str, int]:
    out = {}
    for part in (header or "").split(","):
        name, _, dur = part.strip().partition(";dur=")
        if name and dur:
            out[f"{name}_ms"] = int(float(dur))
    return out


def _measure(resp, capture: _LogCapture, calls: Calls, wall_ms: float, cpu_ms: float,
             profile) -> dict:
    line = capture.lines[-1] if capture.lines else {}
    stages = {k: line.get(k) for k in ("embed_ms", "qdrant_ms", "rerank_ms", "llm_ms", "ttft_ms")}
    elapsed = line.get("elapsed_ms")
    timed = sum(v for k, v in stages.items() if k != "ttft_ms" and isinstance(v, int))
    out = {
        "status": resp.status_code,
        "server_timing": _server_timing(resp.headers.get("server-timing")),
        "log_line": {k: line.get(k) for k in (
            "embed_ms", "qdrant_ms", "rerank_ms", "llm_ms", "ttft_ms", "elapsed_ms", "hits",
            "evidence", "units_omitted", "verification_state", "budget_verified")},
        "client_wall_ms": round(wall_ms, 2),
        "unattributed_ms": (elapsed - timed) if isinstance(elapsed, int) else None,
        "request_cpu_ms": round(cpu_ms, 1),
        "outbound_calls": dict(calls.counts),
        "outbound_ops": dict(sorted(calls.ops.items())),
        "fake_wait_ms": {k: round(v, 1) for k, v in sorted(calls.waited_ms.items())},
    }
    if isinstance(elapsed, int):
        # unattributed = elapsed - the summed stage timings. Stage timings summed over concurrent
        # work (two retrievals at once) count that time twice, so the split adds it back.
        timed = [(a, b) for op, a, b in calls.intervals if op not in UNTIMED_OPS]
        untimed = [(a, b) for op, a, b in calls.intervals if op in UNTIMED_OPS]
        twice = 1000 * sum(b - a for a, b in timed) - _union_ms(timed)
        outside = _union_ms(timed + untimed) - _union_ms(timed)
        out["unattributed_split"] = {
            "fake_waits_outside_timed_legs_ms": round(outside, 1),
            "timed_legs_counted_twice_ms": round(twice, 1),
            "local_work_and_other_ms": round(out["unattributed_ms"] - outside + twice, 1),
        }
    if profile is not None:
        stats = _stats(profile)
        out["local_cpu_s_by_stage"] = cpu_by_stage(stats)
        out["local_cpu_s_untimed"] = round(sum(
            v for k, v in out["local_cpu_s_by_stage"].items() if k not in TIMED_STAGES), 6)
        out["top_untimed_functions"] = top_untimed(stats)
    return out


def _stats(profile: cProfile.Profile) -> dict:
    import pstats

    return pstats.Stats(profile).stats


# ---------------------------------------------------------------------------------------------
# Rows
# ---------------------------------------------------------------------------------------------
def _config(args: argparse.Namespace, route: str, *, level: str = "custom", count_stuck=None,
            prior_turns=None, excerpts=None) -> dict:
    bounds = _settings_bounds()
    env: dict[str, str] = {}
    if level == "ceilings":
        for name, (_default, ceiling) in bounds.items():
            if ceiling is not None:
                env[name.upper()] = str(ceiling)
    turns_setting = int(env.get("CHAT_MAX_TURNS", bounds["chat_max_turns"][0]))
    hits = excerpts if excerpts is not None else int(
        env.get("ANSWER_HIT_LIMIT", bounds["answer_hit_limit"][0]))
    env["ANSWER_HIT_LIMIT"] = str(hits)
    if level == "custom" and args.prior_turns is not None:
        env.setdefault("CHAT_MAX_TURNS", str(max(turns_setting, args.prior_turns)))
    if args.rerank:
        env["RERANK_ENABLED"] = "true"
        env["RERANK_BASE_URL"] = "http://127.0.0.1:9/v1"
    delays = dict.fromkeys(KINDS, args.gateway_delay_ms)
    delays.update(args.delay)
    delays = {key: ms for key, ms in delays.items() if ms}
    return {
        "route": route, "level": level,
        "prior_turns": 0 if route == "/v1/answer" else (
            prior_turns if prior_turns is not None else turns_setting),
        "excerpts": hits, "count_stuck": args.count_stuck if count_stuck is None else count_stuck,
        "rerank": args.rerank, "delays": delays, "chunk_chars": args.chunk_chars,
        "seed": args.seed, "env": env,
    }


def rows_for(args: argparse.Namespace) -> list[dict]:
    if not args.sweep:
        return [_config(args, args.route, prior_turns=args.prior_turns, excerpts=args.excerpts)]
    rows = []
    for route in ("/v1/chat", "/v1/answer"):
        for level in ("defaults", "ceilings"):
            for stuck in (0, -1):
                rows.append(_config(args, route, level=level, count_stuck=stuck))
    return rows


LIMITS = (
    (
        "Every outbound call is a fake: the counts are the product's, the waits are the fixed delays "
        "given, not a model's or a server's."
    ),
    (
        "unattributed_ms is elapsed less the summed stage timings: it holds waits as well as CPU. "
        "Its split, from the fakes' wait intervals: waits of operations no stage timer covers "
        "(UNTIMED_OPS) outside every timed wait; stage time counted twice because legs ran "
        "concurrently; and the rest, local work and other (a blocking call in product code lands "
        "there). The fakes' waits stand in for the legs, so local work inside a leg is not split."
    ),
    (
        "Local CPU by stage and the untimed functions are CPU only, under cProfile with a CPU timer, "
        "which inflates call-heavy code; use them to name code, and the plain request for time."
    ),
    (
        "The token counter answers with the estimator (or the whole window when stuck): a real "
        "/tokenize count differs, so the number of trim rounds at the site can differ."
    ),
    (
        "The corpus is generated text of fixed chunk size; sparse query vectors are a fake, so the "
        "local BM25 query encoding is not in the figures."
    ),
    ("One shared host: figures carry the load average beside them."),
)


def _parse_delay(value: str) -> tuple[str, float]:
    key, _, ms = value.partition("=")
    if key.split(".")[0] not in KINDS:
        raise argparse.ArgumentTypeError(
            f"--delay takes KIND=MS or KIND.OPERATION=MS, KIND one of {', '.join(KINDS)}")
    return key, float(ms)


def _failed(row: dict) -> str | None:
    """Why a row's request failed, or None. The never-falling count's refusal (422 at the trim
    bound) is that row's expected outcome, not a failure."""
    for mode in ("plain", "cprofile"):
        status = row[mode]["status"]
        if status == 200 or (status == 422 and row["config"]["count_stuck"] == -1):
            continue
        return f"{row['config']['route']} {row['config']['level']}: {mode} request status {status}"
    return None


def profile(args: argparse.Namespace) -> dict:
    out: Path = args.out
    resolved = out.resolve()
    if resolved == REPO_ROOT or REPO_ROOT in resolved.parents:
        raise SystemExit(f"--out must be outside the repository ({REPO_ROOT})")
    out.mkdir(parents=True, exist_ok=True)
    args.delay = dict(args.delay or [])
    start = host_sample()
    rows, errors = [], []
    for cfg in rows_for(args):
        row = asyncio.run(_one_config(cfg))
        error = _failed(row)
        if error is not None:
            errors.append(error)
            row = {"config": row["config"], "error": error}  # no figures from a failed request
        else:
            row["expected_refusal"] = row["plain"]["status"] == 422
        rows.append(row)
    end = host_sample()
    import mainframe_rag

    cpus = os.cpu_count() or 1
    report = {
        "tool": "profile_answer",
        "host": {"cpus": cpus, "start": start, "end": end,
                 "under_load": max(start["loadavg"][0], end["loadavg"][0]) > cpus / 2,
                 "python": sys.version.split()[0], "mainframe_rag": mainframe_rag.__file__},
        "rows": rows,
        "errors": errors,
        "cpu_stage_mapping": {stage: list(markers) for stage, markers in CPU_STAGES},
        "timed_stages": TIMED_STAGES,
        "untimed_ops": UNTIMED_OPS,
        "limits": LIMITS,
    }
    (out / "report.json").write_text(json.dumps(report, indent=2))
    return report


def render(report: dict, path: Path) -> str:
    host = report["host"]
    lines = ["profile_answer", "limits:", *(f"  - {limit}" for limit in report["limits"]),
             (f"host: load {host['start']['loadavg']} at start, {host['end']['loadavg']} at end, "
              f"{host['cpus']} CPUs" + (" -- UNDER LOAD" if host["under_load"] else "")),
             f"report: {path}", ""]
    for row in report["rows"]:
        cfg = row["config"]
        head = (f"{cfg['route']} {cfg['level']} prior_turns={cfg['prior_turns']} "
                f"excerpts={cfg['excerpts']} count_stuck={cfg['count_stuck']}")
        if "error" in row:
            lines.append(f"{head}: ERROR {row['error']} (no figures)")
            continue
        plain = row["plain"]
        log = plain["log_line"]
        refusal = " (the expected refusal at the trim bound)" if row["expected_refusal"] else ""
        lines += [f"{head}: status {plain['status']}{refusal}",
                  "  outbound calls: " + ", ".join(f"{k} {v}" for k, v in
                                                   plain["outbound_calls"].items())]
        if plain["unattributed_ms"] is not None:
            split = plain["unattributed_split"]
            lines.append(
                f"  elapsed {log['elapsed_ms']} ms = embed {log['embed_ms']} + qdrant "
                f"{log['qdrant_ms']} + rerank {log['rerank_ms']} + llm {log['llm_ms']} + "
                f"unattributed {plain['unattributed_ms']}; unattributed = fake waits outside the "
                f"timed legs {split['fake_waits_outside_timed_legs_ms']} - stage time counted "
                f"twice {split['timed_legs_counted_twice_ms']} + local work and other "
                f"{split['local_work_and_other_ms']}")
        top = row["cprofile"].get("top_untimed_functions", [])[:3]
        lines.append(f"  untimed CPU under cProfile {row['cprofile'].get('local_cpu_s_untimed')} s"
                     " (CPU only): " + ", ".join(f"{f['function']} {f['self_ms']} ms" for f in top))
    for error in report["errors"]:
        lines.append(f"error: {error}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(__doc__ or "").split("\n\n")[0],
        epilog="limits:\n" + "\n".join(f"  - {limit}" for limit in LIMITS),
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--route", default="/v1/chat", choices=("/v1/chat", "/v1/answer"))
    parser.add_argument("--prior-turns", type=int, default=None)
    parser.add_argument("--excerpts", type=int, default=None)
    parser.add_argument("--gateway-delay-ms", type=float, default=0.0)
    parser.add_argument("--delay", type=_parse_delay, action="append", metavar="KIND=MS")
    parser.add_argument("--count-stuck", type=int, default=0)
    parser.add_argument("--rerank", action="store_true")
    parser.add_argument("--chunk-chars", type=int, default=3500)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--sweep", action="store_true")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    report = profile(args)
    print(render(report, args.out / "report.json"))
    return 1 if report["errors"] else 0


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        raise SystemExit(main())
