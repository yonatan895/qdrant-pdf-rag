"""Source-privacy canaries.

Query text, header values, exception bodies and document identifiers must be absent from
every telemetry surface while safe context remains, asserted through the real SDK exporters."""

from __future__ import annotations

import asyncio
import json
import logging

import pytest
from opentelemetry import trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)

from mainframe_rag import tracing as tracing_mod
from mainframe_rag.agent import answer_core as answer_core_mod
from mainframe_rag.agent import app as app_mod
from mainframe_rag.agent import metrics as metrics_mod
from mainframe_rag.logs import JsonFormatter, error_type
from mainframe_rag.ports import ChatResult, TokenUsage
from tests.helpers_agent_local import agent_client, agent_hit
from tests.test_metrics import _points

CANARY_QUERY = "canary-query-ZK7xq Kostenstelle"
CANARY_HEADER = "canary-header-QQ9vv"
CANARY_EXC = "canary-exc-XJ4zz"
CANARY_DOC = "CANARY-DOC-11"
CANARIES = (CANARY_QUERY, CANARY_HEADER, CANARY_EXC, CANARY_DOC)

FINITE_METRIC_LABELS = {
    "endpoint",
    "query_class",
    "outcome",
    "verification_state",
    "model",
}


def _provider():
    provider = TracerProvider()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return provider, exporter


def _hit(doc_id="SA22-0000-00"):
    return agent_hit(doc_id=doc_id, cite=f"{doc_id} Synthetic Reference, Chapter 2 > IEA500I, p. 1-6")


class MagicSearch:
    def __init__(self, exc=None, hits=None):
        self.exc = exc
        self.hits = hits if hits is not None else [_hit()]

    def __call__(self, *args, **kwargs):
        if self.exc:
            raise self.exc
        return list(self.hits), "identifier", {"embed_ms": 1, "qdrant_ms": 2}


class FakeLLM:
    def chat(self, messages, reasoning_effort=None, temperature=None):
        return ChatResult(
            content=(
                "Answer text.\n\n"
                "Citations:\n"
                "- SA22-0000-00 Synthetic Reference, Chapter 2 > IEA500I, p. 1-6\n"
            ),
            finish_reason="stop",
            usage=TokenUsage(),
        )


@pytest.fixture(autouse=True)
def _reset_provider(monkeypatch):
    monkeypatch.setattr(tracing_mod, "_provider", None)
    monkeypatch.setattr(trace, "set_tracer_provider", lambda _p: None)


@pytest.fixture
def client(monkeypatch, servable_representation_gate):
    provider, exporter = _provider()
    with agent_client(
        monkeypatch, llm=FakeLLM(), search=MagicSearch(),
        env={"OTEL_EXPORTER_OTLP_ENDPOINT": ""},
    ) as c:
        monkeypatch.setattr(app_mod, "tracer", provider.get_tracer("test"))
        monkeypatch.setattr(answer_core_mod, "tracer", provider.get_tracer("test"))
        yield c, exporter


@pytest.fixture
def metric_reader(monkeypatch):
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    monkeypatch.setattr(
        metrics_mod,
        "_instruments",
        metrics_mod.create_instruments(provider.get_meter("test")),
    )
    return reader


def _span_text(spans):
    """Complete SDK records, including attributes, events and status text."""
    return "\n".join(span.to_json() for span in spans)


def _metric_points(reader):
    return [
        point
        for rm in reader.get_metrics_data().resource_metrics
        for sm in rm.scope_metrics
        for metric in sm.metrics
        for point in metric.data.data_points
    ]


def _metric_text(reader):
    return "\n".join(
        item
        for point in _metric_points(reader)
        for pair in dict(point.attributes or {}).items()
        for item in (pair[0], str(pair[1]))
    )


def _metric_label_keys(reader):
    return {key for point in _metric_points(reader) for key in dict(point.attributes or {})}


def _formatted_logs(caplog):
    formatter = JsonFormatter()
    return [formatter.format(record) for record in caplog.records]


def test_error_type_never_exports_bodies():
    assert error_type(ValueError(CANARY_EXC)) == "ValueError"
    assert error_type(None) == "Error"
    assert CANARY_EXC not in error_type(ValueError(CANARY_EXC))


def test_success_hides_canaries_from_logs_and_spans(client, caplog, monkeypatch):
    c, exporter = client
    # The hit itself carries the identifier canary: proves doc ids stay
    # out of spans and logs while counts remain.
    monkeypatch.setattr(
        app_mod, "retrieve_search", MagicSearch(hits=[_hit(doc_id=CANARY_DOC)])
    )
    with caplog.at_level(logging.INFO):
        # Repeated requests must stay canary-free too (no per-request cache).
        for _ in range(2):
            resp = c.post(
                "/v1/search",
                json={"query": CANARY_QUERY},
                headers={"X-Canary-Probe": CANARY_HEADER},
            )
    assert resp.status_code == 200
    logs_blob = "\n".join(_formatted_logs(caplog))
    assert CANARY_QUERY not in logs_blob
    assert CANARY_HEADER not in logs_blob
    spans_blob = _span_text(exporter.get_finished_spans())
    assert exporter.get_finished_spans(), "success must render spans"
    assert CANARY_QUERY not in spans_blob
    assert CANARY_HEADER not in spans_blob
    assert CANARY_DOC not in spans_blob
    # Safe context remains: request identity, kind, counts.
    assert resp.json()["request_id"] in logs_blob
    root = next(s for s in exporter.get_finished_spans() if s.name == "v1.search")
    assert root.attributes["rag.query_kind"] == "identifier"
    assert root.attributes["rag.hits"] == 1


@pytest.mark.parametrize("anchor,condense,active,mode", [
    (False, False, CANARY_QUERY, "literal"),
    (True, False, CANARY_QUERY, "anchored"),
    (True, False, f"{CANARY_QUERY} IEA500I", "literal"),
    (False, True, CANARY_QUERY, "condensed"),
])
def test_follow_up_mode_is_a_text_free_root_attribute(
    client, caplog, monkeypatch, anchor, condense, active, mode
):
    """From a fixed vocabulary, never the follow-up or antecedent text."""
    c, exporter = client
    monkeypatch.setattr(app_mod.settings, "chat_followup_anchor_enabled", anchor)
    monkeypatch.setattr(app_mod.settings, "chat_condense_enabled", condense)
    messages = [
        {"role": "user", "content": f"{CANARY_QUERY} opener"},
        {"role": "assistant", "content": "Original synthetic answer"},
        {"role": "user", "content": active},
    ]
    with caplog.at_level(logging.INFO):
        resp = c.post("/v1/chat", json={"messages": messages})
    assert resp.status_code == 200
    spans = exporter.get_finished_spans()
    root = next(s for s in spans if s.name == "v1.chat")
    assert root.attributes["rag.followup_mode"] == mode
    # A first turn is no follow-up: its root span has no follow-up mode.
    exporter.clear()
    assert c.post("/v1/chat", json={"messages": messages[-1:]}).status_code == 200
    first = next(s for s in exporter.get_finished_spans() if s.name == "v1.chat")
    assert "rag.followup_mode" not in first.attributes
    assert CANARY_QUERY not in _span_text(spans)
    assert CANARY_QUERY not in "\n".join(_formatted_logs(caplog))


class _SelectingLLM(FakeLLM):
    """FakeLLM whose candidate-selection call (told apart by its candidate
    list) returns `reply` or raises it."""

    def __init__(self, reply):
        self.reply = reply
        self.select_calls = 0

    def chat(self, messages, reasoning_effort=None, temperature=None):
        if "Candidate excerpts:" not in messages[-1].content:
            return super().chat(messages, reasoning_effort, temperature)
        self.select_calls += 1
        if isinstance(self.reply, Exception):
            raise self.reply
        return ChatResult(content=self.reply, finish_reason="stop", usage=TokenUsage())


@pytest.mark.parametrize("path,stream,root_name", [
    ("/v1/answer", False, "v1.answer"),
    ("/v1/answer", True, "v1.answer"),
    ("/v1/chat", False, "v1.chat"),
    ("/v1/chat", True, "v1.chat"),
    ("/ui/chat", False, "ui.chat"),
])
@pytest.mark.parametrize("reply,attributes,kept", [
    ("[2]", {"rag.select_mode": "selected", "rag.select_selected": 1}, 1),
    (f"[2] {CANARY_EXC}",
     {"rag.select_mode": "fallback", "rag.select_reason": "invalid_output", "rag.select_selected": 0}, 0),
    (RuntimeError(" / ".join(CANARIES)),
     {"rag.select_mode": "fallback", "rag.select_reason": "model_error", "rag.select_selected": 0}, 0),
])
def test_candidate_selection_records_only_labels_and_counts(
    client, caplog, monkeypatch, path, stream, root_name, reply, attributes, kept
):
    """One `answer.select` child per model call; no span or log carries the question, a
    candidate, the reply or its error text. The hit the client receives is the selection."""
    c, exporter = client
    hits = [_hit(doc_id=f"{CANARY_DOC}-{n}") for n in range(3)]
    llm = _SelectingLLM(reply)
    monkeypatch.setattr(app_mod, "retrieve_search", MagicSearch(hits=hits))
    monkeypatch.setattr(app_mod, "llm", llm)
    monkeypatch.setattr(app_mod.settings, "answer_select_enabled", True)
    monkeypatch.setattr(app_mod.settings, "answer_hit_limit", 1)
    monkeypatch.setattr(app_mod.settings, "ui_enabled", True)
    with caplog.at_level(logging.INFO):
        if path == "/ui/chat":
            resp = c.post(path, data={"message": CANARY_QUERY, "messages": ""})
        elif path == "/v1/answer":
            resp = c.post(path, json={"query": CANARY_QUERY, "stream": stream})
        else:
            resp = c.post(path, json={"messages": [{"role": "user", "content": CANARY_QUERY}],
                                      "stream": stream})
    assert resp.status_code == 200
    assert llm.select_calls == 1
    assert f"{CANARY_DOC}-{kept}" in resp.text
    assert [f"{CANARY_DOC}-{n}" in resp.text for n in range(3) if n != kept] == [False, False]
    spans = exporter.get_finished_spans()
    root = next(s for s in spans if s.name == root_name)
    assert {k: v for k, v in root.attributes.items() if k.startswith("rag.select")} == {
        "rag.select_candidates": 3, "rag.select_pinned": 0, **attributes,
    }
    children = [s for s in spans if s.name == "answer.select"]
    assert len(children) == 1 and children[0].parent.span_id == root.context.span_id
    assert dict(children[0].attributes) == {"rag.select_candidates": 3}
    spans_blob, logs_blob = _span_text(spans), "\n".join(_formatted_logs(caplog))
    for canary in CANARIES:
        assert canary not in spans_blob, f"{canary} leaked into spans"
        assert canary not in logs_blob, f"{canary} leaked into stdout JSON"


class _RecordingLLM(FakeLLM):
    def __init__(self):
        self.prompts: list[str] = []

    def chat(self, messages, reasoning_effort=None, temperature=None):
        self.prompts.append(messages[-1].content)
        return super().chat(messages, reasoning_effort, temperature)


_OFF_FOLLOW_UP = [{"role": "user", "content": "What does IEA500I mean?"},
                  {"role": "assistant", "content": "Earlier."},
                  {"role": "user", "content": "What should the operator do next?"}]
_ANSWER_ROOT = ["http.request_id", "rag.citations", "rag.evidence", "rag.has_script", "rag.hits",
                "rag.query_kind", "rag.stream"]


@pytest.mark.parametrize("path,payload,root_name,root_keys,timing", [
    ("/v1/answer", {"query": "plain question"}, "v1.answer", _ANSWER_ROOT, True),
    ("/v1/answer", {"query": "plain question", "stream": True}, "v1.answer", _ANSWER_ROOT, True),
    ("/v1/chat", {"messages": [{"role": "user", "content": "plain question"}]}, "v1.chat",
     ["http.request_id", "rag.stream"], False),
    ("/v1/chat", {"messages": _OFF_FOLLOW_UP}, "v1.chat",
     ["http.request_id", "rag.followup_mode", "rag.stream"], False),
])
@pytest.mark.parametrize("select", [False, True])
def test_neighbour_expansion_off_leaves_the_request_as_it_was(
    client, monkeypatch, path, payload, root_name, root_keys, timing, select
):
    """ANSWER_EXPAND_ENABLED is on by default; off, no stored point is read, one excerpt is
    prompted and no expansion attribute or `answer.expand` span appears."""
    from mainframe_rag.agent import answer_expand

    async def never(*args, **kwargs):
        raise AssertionError("neighbour expansion entered with the stage off")

    c, exporter = client
    llm = _RecordingLLM()
    monkeypatch.setattr(answer_expand, "expand_hits", never)
    monkeypatch.setattr(app_mod, "qdrant", _FailingStore())
    monkeypatch.setattr(app_mod, "llm", llm)
    monkeypatch.setattr(app_mod.settings, "answer_select_enabled", select)
    monkeypatch.setattr(app_mod.settings, "answer_expand_enabled", False)
    resp = c.post(path, json=payload)
    assert resp.status_code == 200
    assert len(llm.prompts) == 1 and llm.prompts[0].count("IEA500I synthetic text") == 1
    assert "[1]" in llm.prompts[0] and "[2]" not in llm.prompts[0]
    spans = exporter.get_finished_spans()
    root = next(s for s in spans if s.name == root_name)
    assert sorted(k for k in root.attributes if not k.startswith("rag.select")) == root_keys
    assert "answer.expand" not in {s.name for s in spans}
    assert resp.headers.get("server-timing", "").split(", ")[:2] == (
        ["embed;dur=1", "qdrant;dur=2"] if timing else [""])


class _FailingStore:
    async def retrieve(self, *args, **kwargs):
        raise RuntimeError(" / ".join(CANARIES))

    scroll = retrieve


@pytest.mark.parametrize("path,stream,root_name", [
    ("/v1/answer", False, "v1.answer"),
    ("/v1/answer", True, "v1.answer"),
    ("/v1/chat", False, "v1.chat"),
    ("/v1/chat", True, "v1.chat"),
    ("/ui/chat", False, "ui.chat"),
])
@pytest.mark.parametrize("fails,attributes,hit_count", [
    (False, {"rag.expand_mode": "expanded", "rag.expand_added": 2, "rag.expand_hits": 1,
             "rag.expand_stopped": 0, "rag.expand_budget_cut": 0}, 3),
    (True, {"rag.expand_mode": "fallback", "rag.expand_reason": "lookup_error",
            "rag.expand_added": 0, "rag.expand_hits": 0, "rag.expand_stopped": 0,
            "rag.expand_budget_cut": 0}, 1),
])
def test_neighbour_expansion_records_only_labels_and_counts(
    client, caplog, monkeypatch, path, stream, root_name, fails, attributes, hit_count
):
    """`rag.hits` counts hits offered to packing (neighbours included), `rag.expand_added` the
    neighbours; no span or log carries the question, a stored field or the store's error."""
    from tests.fakes import StoredChunksFake
    from tests.test_answer_expand import Corpus

    c, exporter = client
    labels = ("A#0", "A#1", "A#2")
    corpus = Corpus().add([("A", [(3, 3)] * 3)],
                          scope={label: {"doc_id": CANARY_DOC, "title": CANARY_HEADER} for label in labels})
    monkeypatch.setattr(app_mod, "retrieve_search", MagicSearch(hits=[corpus.hit("A#1")]))
    monkeypatch.setattr(app_mod, "qdrant", _FailingStore() if fails else StoredChunksFake(corpus.payloads))
    monkeypatch.setattr(app_mod.settings, "answer_expand_enabled", True)
    monkeypatch.setattr(app_mod.settings, "ui_enabled", True)
    with caplog.at_level(logging.INFO):
        if path == "/ui/chat":
            resp = c.post(path, data={"message": CANARY_QUERY, "messages": ""})
        elif path == "/v1/answer":
            resp = c.post(path, json={"query": CANARY_QUERY, "stream": stream})
        else:
            resp = c.post(path, json={"messages": [{"role": "user", "content": CANARY_QUERY}],
                                      "stream": stream})
    assert resp.status_code == 200
    spans = exporter.get_finished_spans()
    root = next(s for s in spans if s.name == root_name)
    assert {k: v for k, v in root.attributes.items() if k.startswith("rag.expand")} == attributes
    # Only /v1/answer puts rag.hits on its root span.
    assert root.attributes.get("rag.hits") == (hit_count if path == "/v1/answer" else None)
    children = [s for s in spans if s.name == "answer.expand"]
    assert len(children) == 1 and children[0].parent.span_id == root.context.span_id
    assert dict(children[0].attributes) == {"rag.expand_parents": 1}
    spans_blob, logs_blob = _span_text(spans), "\n".join(_formatted_logs(caplog))
    for canary in CANARIES:
        assert canary not in spans_blob, f"{canary} leaked into spans"
        assert canary not in logs_blob, f"{canary} leaked into stdout JSON"


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("depth,effort", [("quick", "low"), ("thorough", "high"), ("standard", "medium")])
def test_answer_depth_records_only_the_resolved_effort(client, caplog, monkeypatch, stream, depth, effort):
    """Recorded in the existing prompt.build and llm.chat effort attributes."""
    c, exporter = client
    monkeypatch.setattr(app_mod.settings, "llm_reasoning_efforts", "low,medium,high")
    monkeypatch.setattr(app_mod.settings, "llm_reasoning_effort_simple", "medium")
    monkeypatch.setattr(app_mod.settings, "llm_reasoning_effort_complex", "medium")
    with caplog.at_level(logging.INFO):
        resp = c.post("/v1/chat", json={"messages": [{"role": "user", "content": CANARY_QUERY}],
                                        "stream": stream, "reasoning_depth": depth})
    assert resp.status_code == 200
    spans = exporter.get_finished_spans()
    assert [s.attributes["rag.reasoning_effort"] for s in spans if s.name == "prompt.build"] == [effort]
    assert [s.attributes["llm.reasoning_effort"] for s in spans if s.name == "llm.chat"] == [effort]
    assert CANARY_QUERY not in _span_text(spans)
    assert CANARY_QUERY not in "\n".join(_formatted_logs(caplog))


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("plan_reply", "expected_root", "expected_rounds"),
    [
        (
            '{"query": "CANARY-FOLLOWUP-QUERY-9991"}',
            {
                "rag.research_mode": "searched",
                "rag.research_rounds": 2,
                "rag.research_searches": 2,
                "rag.research_stop_reason": "model_done",
            },
            [
                {"rag.research_round": 1, "rag.research_hits": 1, "rag.research_new_hits": 1},
                {"rag.research_round": 2, "rag.research_hits": 0, "rag.research_new_hits": 0},
            ],
        ),
        (
            f"bad reply {CANARY_EXC}",
            {
                "rag.research_mode": "planned",
                "rag.research_rounds": 1,
                "rag.research_searches": 1,
                "rag.research_stop_reason": "malformed_reply",
            },
            [{"rag.research_round": 1, "rag.research_hits": 0, "rag.research_new_hits": 0}],
        ),
        (
            RuntimeError(f"CANARY-FOLLOWUP-QUERY-9991 {CANARY_EXC}"),
            {
                "rag.research_mode": "planned",
                "rag.research_rounds": 1,
                "rag.research_searches": 1,
                "rag.research_stop_reason": "plan_error",
            },
            [{"rag.research_round": 1, "rag.research_hits": 0, "rag.research_new_hits": 0}],
        ),
    ],
)
def test_research_mode_hides_followup_query_from_spans_logs_and_feedback(
    client, caplog, monkeypatch, stream, plan_reply, expected_root, expected_rounds
):
    """ADR-0013 D8: the root span records mode/rounds/searches/stop_reason, round spans counts
    only; follow-up query text never enters spans, logs or the feedback record."""
    c, exporter = client
    followup_canary = "CANARY-FOLLOWUP-QUERY-9991"
    h1 = _hit(doc_id=f"{CANARY_DOC}-1")
    h2 = _hit(doc_id=f"{CANARY_DOC}-2").model_copy(update={"chunk_id": "followup-chunk-2"})
    search_count = 0

    def research_search(*_args, **_kwargs):
        nonlocal search_count
        search_count += 1
        return ([h1] if search_count == 1 else [h2]), "nl", {"embed_ms": 1, "qdrant_ms": 1}

    class _ResearchLLM(FakeLLM):
        def __init__(self):
            super().__init__()
            self._step = 0

        def chat(self, messages, reasoning_effort=None, temperature=None):
            if any("JSON object" in m.content for m in messages):
                self._step += 1
                if self._step == 1:
                    if isinstance(plan_reply, Exception):
                        raise plan_reply
                    return ChatResult(content=plan_reply, finish_reason="stop")
                return ChatResult(content='{"done": true}', finish_reason="stop")
            return super().chat(messages, reasoning_effort, temperature)

    recorded_feedback: list[object] = []

    class _CaptureFeedback:
        def submit(self, record):
            recorded_feedback.append(record)

    monkeypatch.setattr(app_mod.settings, "research_mode_enabled", True)
    monkeypatch.setattr(app_mod.settings, "request_deadline_s", 270.0)
    monkeypatch.setattr(app_mod, "retrieve_search", research_search)
    monkeypatch.setattr(app_mod, "llm", _ResearchLLM())
    monkeypatch.setattr(app_mod, "feedback", _CaptureFeedback())

    with caplog.at_level(logging.INFO):
        resp = c.post(
            "/v1/chat",
            json={
                "messages": [{"role": "user", "content": CANARY_QUERY}],
                "stream": stream,
                "research_mode": True,
            },
        )
    assert resp.status_code == 200
    spans = exporter.get_finished_spans()
    root = next(s for s in spans if s.name == "v1.chat")
    assert {k: v for k, v in root.attributes.items() if k.startswith("rag.research")} == expected_root
    round_spans = [s for s in spans if s.name == "answer.research_round"]
    assert len(round_spans) == len(expected_rounds)
    for span, expected_attrs in zip(round_spans, expected_rounds, strict=True):
        assert span.parent.span_id == root.context.span_id
        assert dict(span.attributes) == expected_attrs

    spans_blob = _span_text(spans)
    logs_blob = "\n".join(_formatted_logs(caplog))
    for canary in (*CANARIES, followup_canary):
        assert canary not in spans_blob, f"{canary} leaked into spans"
        assert canary not in logs_blob, f"{canary} leaked into stdout JSON"

    assert len(recorded_feedback) == 1
    feedback_blob = repr(recorded_feedback[0])
    assert followup_canary not in feedback_blob


_TOOL_SECRET = "telemetry-pipe-secret_0123456789-abcdefgh"
# The mode's own secret (ADR-0017 D4), which the Pipe's tool-research entry sends in the
# read's header pair; `_TOOL_SECRET` is the z/OS read's, which that entry never sends.
_ENTRY_SECRET = "telemetry-entry-secret_9876543210-zyxwvut"
_TOOL_HEADERS = {"X-Zos-Pipe-Secret": _ENTRY_SECRET, "X-Zos-Audit-Tag": "ab" * 32}
_READ_HEADERS = {"X-Zos-Pipe-Secret": _TOOL_SECRET, "X-Zos-Audit-Tag": "ab" * 32}
_TOOL_QUESTION = "What does LFAREA in SYS1.PARMLIB(IEASYS00) mean?"


class _ToolBridge:
    """A bridge double whose every read returns canary text."""

    def __init__(self):
        self.calls = []

    def call_tool(self, name, arguments, timeout_s=None):
        self.calls.append((name, arguments))
        return {"content": [{"type": "text", "text": f"LFAREA={CANARY_DOC}-MEMBER\n"}], "isError": False}

    def close(self):
        return None


def _tool_setup(monkeypatch, exporter_tracer, replies):
    from mainframe_rag.agent import answer_tools, live_state

    class _PlanningLLM(FakeLLM):
        def chat(self, messages, reasoning_effort=None, temperature=None):
            if messages[0].content == answer_tools.PLAN_SYSTEM_PROMPT:
                return ChatResult(content=replies.pop(0), finish_reason="stop")
            return super().chat(messages, reasoning_effort, temperature)

    bridge = _ToolBridge()
    monkeypatch.setattr(app_mod, "llm", _PlanningLLM())
    monkeypatch.setattr(app_mod, "zowe_mcp", bridge)
    monkeypatch.setattr(app_mod.settings, "zowe_mcp_enabled", True)
    monkeypatch.setattr(app_mod.settings, "zowe_mcp_pipe_secret", _TOOL_SECRET)
    monkeypatch.setattr(app_mod.settings, "tool_research_entry_secret", _ENTRY_SECRET)
    monkeypatch.setattr(answer_tools, "tracer", exporter_tracer)
    monkeypatch.setattr(live_state, "tracer", exporter_tracer)
    return bridge


def _span_shape(spans):
    """Names, parents and every attribute but clock readings and the request id."""
    by_id = {s.context.span_id: s.name for s in spans}
    return sorted(
        (s.name, by_id.get(s.parent.span_id) if s.parent else None, tuple(sorted(
            (k, v) for k, v in s.attributes.items()
            if not k.endswith("_ms") and k != "http.request_id")), tuple(e.name for e in s.events),
         s.status.status_code.name)
        for s in spans
    )


def _tool_mode(monkeypatch, on: bool) -> None:
    monkeypatch.setattr(app_mod.settings, "tool_research_enabled", on)
    monkeypatch.setattr(app_mod, "tool_catalogue", ("dataset_read",) if on else ())


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("body", [{}, {"tool_research": None}])
def test_tool_research_on_leaves_the_spans_and_headers_of_an_unasking_request_unchanged(
    client, monkeypatch, stream, body,
):
    """ADR-0017: with the mode on, a request without the field has the same spans and
    response headers as with the mode off (the ADR-0012 read included)."""
    c, exporter = client
    _tool_setup(monkeypatch, app_mod.tracer, [])
    payload = {"messages": [{"role": "user", "content": _TOOL_QUESTION}], "stream": stream, **body}

    def run(on: bool):
        _tool_mode(monkeypatch, on)
        exporter.clear()
        resp = c.post("/v1/chat", json=payload, headers=_READ_HEADERS)
        assert resp.status_code == 200
        volatile = {"x-request-id", "server-timing", "content-length", "traceparent"}
        headers = {k: v for k, v in resp.headers.items() if k.lower() not in volatile}
        return _span_shape(exporter.get_finished_spans()), headers, sorted(resp.headers)

    off, on = run(False), run(True)
    assert off == on
    names = {name for name, *_ in on[0]}
    assert "live.fetch" in names and "answer.tool_step" not in names
    assert "tool_research" not in repr(on[0])


@pytest.mark.parametrize("body", [
    {"tool_research": True, "stream": True}, {"tool_research": True},
    {"tool_research": False, "stream": True},
])
@pytest.mark.parametrize("headers", [
    {}, {"X-Zos-Pipe-Secret": _ENTRY_SECRET}, {"X-Zos-Audit-Tag": "ab" * 32},
    # The z/OS read's secret with a tag (what an ordinary entry sends), a wrong secret with a
    # tag, and the mode's secret under another header name: the same refusal, the same spans.
    {"X-Zos-Pipe-Secret": _TOOL_SECRET, "X-Zos-Audit-Tag": "ab" * 32},
    {"X-Zos-Pipe-Secret": _ENTRY_SECRET[:-1] + "x", "X-Zos-Audit-Tag": "ab" * 32},
    {"X-Other-Secret": _ENTRY_SECRET, "X-Zos-Audit-Tag": "ab" * 32},
])
def test_tool_research_refusal_spans_do_not_tell_mode_off_from_missing_credentials(
    client, monkeypatch, body, headers,
):
    """ADR-0017 D4, G2: the same status, body, headers and spans either way."""
    c, exporter = client
    bridge = _tool_setup(monkeypatch, app_mod.tracer, [])
    payload = {"messages": [{"role": "user", "content": _TOOL_QUESTION}], **body}

    def run(on: bool, sent: dict):
        _tool_mode(monkeypatch, on)
        exporter.clear()
        resp = c.post("/v1/chat", json=payload, headers=sent)
        fixed = {k: v for k, v in resp.headers.items() if k.lower() != "x-request-id"}
        return resp.status_code, resp.json(), fixed, _span_shape(exporter.get_finished_spans())

    off = run(False, _TOOL_HEADERS)
    assert off[:2] == (422, {"code": "tool_research_disabled",
                             "message": "tool research is not enabled on this deployment"})
    assert run(True, headers) == off
    assert bridge.calls == []


@pytest.mark.parametrize(("second_reply", "stop"), [
    ('{"done": true}', "model_done"),
    (f'{{"tool": "dataset_read", "args": {{"dataset": "SYS1.{CANARY_EXC}.*"}}}}', "invalid_arguments"),
    (f"read this next: {CANARY_EXC}", "malformed_reply"),
])
def test_tool_research_hides_member_planning_and_argument_text_from_spans_logs_and_feedback(
    client, caplog, monkeypatch, second_reply, stop,
):
    """ADR-0017 D4, G5: closed labels and counts only; observation text, planning replies and
    refused arguments never enter spans, logs or the feedback store."""
    c, exporter = client
    replies = ['{"tool": "dataset_read", "args": {"dataset": "SYS1.PROCLIB(CANARYMB)"}}', second_reply]
    bridge = _tool_setup(monkeypatch, app_mod.tracer, replies)
    _tool_mode(monkeypatch, True)
    # The search is listed too, so the second planning call is made after the last permitted
    # read (with the read alone nothing would be left to offer and the loop would end there).
    monkeypatch.setattr(app_mod, "tool_catalogue", ("dataset_read", "manuals_search"))
    recorded: list[object] = []

    class _Capture:
        def submit(self, record):
            recorded.append(record)

    monkeypatch.setattr(app_mod, "feedback", _Capture())
    with caplog.at_level(logging.DEBUG):
        resp = c.post("/v1/chat", headers=_TOOL_HEADERS, json={
            "messages": [{"role": "user", "content": _TOOL_QUESTION}],
            "stream": True, "tool_research": True})
    assert resp.status_code == 200 and f"{CANARY_DOC}-MEMBER" not in resp.text
    assert [args["dataset"] for _, args in bridge.calls] == [
        "SYS1.PARMLIB(IEASYS00)", "SYS1.PROCLIB(CANARYMB)"]
    spans = exporter.get_finished_spans()
    root = next(s for s in spans if s.name == "v1.chat")
    assert {k: v for k, v in root.attributes.items() if k.startswith("rag.tool_research")} == {
        "rag.tool_research_steps": 2, "rag.tool_research_calls": 2,
        "rag.tool_research_searches": 0, "rag.tool_research_stop_reason": stop,
    }
    assert root.attributes["rag.select_reason"] == "tool_research"
    steps = [dict(s.attributes) for s in spans if s.name == "answer.tool_step"]
    assert steps[0] == {"rag.tool_step": 1, "rag.tool_step_action": "tool",
                        "rag.tool_step_source": "zos", "rag.tool_step_outcome": "complete"}
    assert steps[1] == {"rag.tool_step": 2, "rag.tool_step_action": {
        "model_done": "done", "invalid_arguments": "refused", "malformed_reply": "malformed"}[stop]}
    assert all(s.parent.span_id == root.context.span_id
               for s in spans if s.name == "answer.tool_step")
    spans_blob, logs_blob = _span_text(spans), "\n".join(_formatted_logs(caplog))
    # Validated target names are audit data (logs only); nothing else of a read is recorded.
    for canary in (CANARY_EXC, f"{CANARY_DOC}-MEMBER", "CANARYMB", "IEASYS00", _TOOL_SECRET, _ENTRY_SECRET):
        assert canary not in spans_blob, f"{canary} leaked into spans"
    for canary in (CANARY_EXC, f"{CANARY_DOC}-MEMBER", _TOOL_SECRET, _ENTRY_SECRET):
        assert canary not in logs_blob, f"{canary} leaked into logs"
    assert _ENTRY_SECRET not in resp.text and _ENTRY_SECRET not in dict(resp.headers).values()
    assert recorded == []


@pytest.mark.parametrize(("stop", "new", "cap"), [
    ("model_done", 1, 24), ("no_new_hits", 0, 24), ("packed_cap", 0, 1)])
def test_tool_research_search_hides_the_query_from_spans_logs_metrics_and_feedback(
    client, caplog, monkeypatch, metric_reader, stop, new, cap,
):
    """ADR-0017 D3, D4, G5: a model-written query, which may derive from observation text,
    reaches the retrieval call and nothing else: closed labels and counts in spans and the
    audit line, and an answer record that holds no query. The same holds when the search adds
    nothing and ends the loop, and when it is refused at research mode's packed cap."""
    c, exporter = client
    query = f"IEA500I reason codes {CANARY_EXC}"
    _tool_setup(monkeypatch, app_mod.tracer, [
        json.dumps({"tool": "manuals_search", "args": {"query": query}}), '{"done": true}'])
    monkeypatch.setattr(app_mod.settings, "tool_research_enabled", True)
    monkeypatch.setattr(app_mod.settings, "research_max_packed_excerpts", cap)
    monkeypatch.setattr(app_mod, "tool_catalogue", ("dataset_read", "manuals_search"))
    searched: list[str] = []

    class _Recorded(MagicSearch):
        def __call__(self, *args, **kwargs):
            searched.append(args[3])
            hits, kind, timings = super().__call__(*args, **kwargs)
            if args[3] == query and new:
                hits.append(hits[0].model_copy(update={"chunk_id": "followup-chunk"}))
            return hits, kind, timings

    monkeypatch.setattr(app_mod, "retrieve_search", _Recorded())
    recorded: list[object] = []

    class _Capture:
        def submit(self, record):
            recorded.append(record)

    monkeypatch.setattr(app_mod, "feedback", _Capture())
    with caplog.at_level(logging.DEBUG):
        resp = c.post("/v1/chat", headers=_TOOL_HEADERS, json={
            "messages": [{"role": "user", "content": "What is IEA500I?"}],
            "stream": True, "tool_research": True})
    refused = stop == "packed_cap"
    assert resp.status_code == 200 and searched[1:] == ([] if refused else [query])
    spans = exporter.get_finished_spans()
    root = next(s for s in spans if s.name == "v1.chat")
    assert {k: v for k, v in root.attributes.items() if k.startswith("rag.tool_research")} == {
        "rag.tool_research_steps": 2 if stop == "model_done" else 1,
        "rag.tool_research_calls": 0,
        "rag.tool_research_searches": 0 if refused else 1,
        "rag.tool_research_stop_reason": stop,
    }
    made = {"rag.tool_step": 1, "rag.tool_step_action": "tool", "rag.tool_step_source": "manuals",
            "rag.tool_step_outcome": "complete", "rag.tool_step_hits": 1 + new,
            "rag.tool_step_new_hits": new}
    assert [dict(s.attributes) for s in spans if s.name == "answer.tool_step"] == {
        "model_done": [made, {"rag.tool_step": 2, "rag.tool_step_action": "done"}],
        "no_new_hits": [made],
        "packed_cap": [{"rag.tool_step": 1, "rag.tool_step_action": "refused"}],
    }[stop]
    logs_blob = "\n".join(_formatted_logs(caplog))
    assert ('"source":"manuals"' in logs_blob) is not refused
    assert ('"tools":["manuals_search"]' in logs_blob) is not refused
    for blob, where in ((_span_text(spans), "spans"), (logs_blob, "logs"),
                        (_metric_text(metric_reader), "metric labels"), (resp.text, "the response"),
                        (repr(recorded), "the feedback record")):
        assert CANARY_EXC not in blob, f"the follow-up query leaked into {where}"
    assert len(recorded) == 1  # a search-only turn is recorded, without the query


def test_failure_hides_canaries_but_keeps_error_type(client, caplog, monkeypatch):
    c, exporter = client
    monkeypatch.setattr(
        app_mod, "retrieve_search", MagicSearch(exc=RuntimeError(CANARY_EXC))
    )
    with caplog.at_level(logging.INFO):
        resp = c.post(
            "/v1/search",
            json={"query": CANARY_QUERY},
            headers={"X-Canary-Probe": CANARY_HEADER},
        )
    assert resp.status_code == 502
    logs_blob = "\n".join(_formatted_logs(caplog))
    for canary in CANARIES:
        assert canary not in logs_blob, f"{canary} leaked into stdout JSON"
    assert "RuntimeError" in logs_blob
    spans = exporter.get_finished_spans()
    assert spans, "failure must still render spans"
    spans_blob = _span_text(spans)
    for canary in CANARIES:
        assert canary not in spans_blob, f"{canary} leaked into spans"
    root = next(s for s in spans if s.name == "v1.search")
    assert root.status.status_code == trace.StatusCode.ERROR
    assert root.status.description == "RuntimeError"
    assert any(
        e.name == "exception"
        and e.attributes.get("exception.type") == "RuntimeError"
        for e in root.events
    )


@pytest.mark.parametrize(
    ("path", "stream", "endpoint", "failure"),
    [
        ("/v1/answer", False, "answer", "sync_retrieval"),
        ("/v1/answer", True, "answer", "awaited_retrieval"),
        ("/v1/chat", False, "chat", "sync_condensation"),
        ("/v1/chat", True, "chat", "awaited_condensation"),
        ("/v1/chat/completions", True, "chat", "awaited_retrieval"),
        ("/ui/chat", False, "console", "sync_retrieval"),
        ("/ui/chat", False, "console", "awaited_condensation"),
        ("/ui/chat/stream", True, "console", "sync_retrieval"),
        ("/ui/chat/stream", True, "console", "awaited_condensation"),
    ],
)
def test_attachment_failures_hide_canaries(
    client, metric_reader, caplog, monkeypatch, path, stream, endpoint, failure,
):
    """Escaping failures must be private before SDK export."""
    connection, exporter = client
    calls = []

    def fail_sync(*args, **kwargs):
        calls.append(failure)
        raise RuntimeError(" / ".join(CANARIES))

    async def fail_awaited(*args, **kwargs):
        await asyncio.sleep(0)
        fail_sync(*args, **kwargs)

    fail = fail_awaited if failure.startswith("awaited") else fail_sync
    condensation = failure.endswith("condensation")
    if condensation:
        monkeypatch.setattr(answer_core_mod, "condense_query", fail)
        monkeypatch.setattr(app_mod.settings, "chat_condense_enabled", True)
    else:
        monkeypatch.setattr(app_mod, "retrieve_search", fail)
    monkeypatch.setattr(app_mod.settings, "ui_enabled", True)
    messages = [
        {"role": "user", "content": "Original synthetic question"},
        {"role": "assistant", "content": "Original synthetic answer"},
        {"role": "user", "content": CANARY_QUERY},
    ]
    headers = {
        "X-Canary-Probe": CANARY_HEADER,
        "traceparent": "00-1234567890abcdef1234567890abcdef-abcdef1234567890-01",
    }
    with caplog.at_level(logging.INFO):
        if path == "/ui/chat":
            response = connection.post(path, headers=headers, data={
                "message": CANARY_QUERY, "messages": json.dumps(messages[:-1]),
            })
        else:
            payload = {} if endpoint == "console" else {"stream": stream}
            payload.update({"query": CANARY_QUERY} if endpoint == "answer" else {"messages": messages})
            response = connection.post(path, headers=headers, json=payload)
    # Anchored follow-ups run the literal and anchor legs concurrently, so both call
    # retrieve_search before fail-fast surfaces the single failure.
    expected_calls = (
        [failure, failure]
        if endpoint in {"chat", "console"} and not condensation
        else [failure]
    )
    assert calls == expected_calls
    # The console retrieves before its stream opens: the failure is the JSON envelope, never
    # a post-header error frame. A /v1/chat* stream has started its response before it
    # retrieves: the same code and message are its one error frame, and everything recorded
    # below (root span, RED labels, request count) is what the envelope's request records.
    if path == "/ui/chat":
        assert response.status_code == 502
        assert "The reasoning agent could not complete this request." in response.text
    elif endpoint == "chat" and stream:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        frames = [json.loads(line[len("data: "):]) for line in response.text.splitlines()
                  if line.startswith("data: {")]
        assert frames == [{"error": {"code": "upstream_error", "message": "retrieval failed"},
                           "verification_state": "generation_incomplete"}]
        assert response.text.endswith("data: [DONE]\n\n") and ": keepalive" not in response.text
        for canary in CANARIES:
            assert canary not in response.text
    else:
        assert response.status_code == 502
        assert response.headers["content-type"].startswith("application/json")
        assert response.json() == {"code": "upstream_error", "message": "retrieval failed"}

    spans = exporter.get_finished_spans()
    assert spans, "failure must still render spans"
    logs_blob = "\n".join(_formatted_logs(caplog))
    spans_blob = _span_text(spans)
    metrics_blob = _metric_text(metric_reader)
    for canary in CANARIES:
        assert canary not in spans_blob, f"{canary} leaked into spans"
        assert canary not in logs_blob, f"{canary} leaked into stdout JSON"
        assert canary not in metrics_blob, f"{canary} leaked into metric labels"
    assert _metric_label_keys(metric_reader) <= FINITE_METRIC_LABELS
    root_name = "ui.chat" if endpoint == "console" else f"v1.{endpoint}"
    roots = [span for span in spans if span.name == root_name]
    assert len(roots) == 1
    root = roots[0]
    expected_type = "RuntimeError"
    assert root.status.status_code == trace.StatusCode.ERROR
    assert root.status.description == expected_type
    assert [dict(event.attributes) for event in root.events if event.name == "exception"] == [
        {"exception.type": expected_type},
    ]
    assert root.kind == trace.SpanKind.SERVER
    assert root.context.trace_id == 0x1234567890ABCDEF1234567890ABCDEF
    assert root.parent.span_id == 0xABCDEF1234567890
    assert len(root.attributes["http.request_id"]) == 12
    assert root.attributes["http.request_id"] in logs_blob
    if condensation:
        children = [span for span in spans if span.name == "chat.condense"]
        assert len(children) == 1
        assert children[0].parent.span_id == root.context.span_id
    counts = _points(metric_reader, "rag.requests.total")
    assert len(counts) == 1 and counts[0].value == 1
    assert dict(counts[0].attributes) == {
        "endpoint": endpoint, "outcome": "upstream_error", "query_class": "unknown",
    }
    assert sum(point.count for point in _points(metric_reader, "rag.request.duration")) == 1


@pytest.mark.parametrize(
    "enabled,end_on_exit,awaited",
    [(True, False, True), (True, True, False), (False, False, False)],
)
def test_safe_attachment_preserves_parent_and_lifetime(enabled, end_on_exit, awaited):
    provider, exporter = _provider()
    span_tracer = (
        provider.get_tracer("attachment") if enabled else trace.NoOpTracerProvider().get_tracer("off")
    )
    root = tracing_mod.start_span(span_tracer, "root")
    ambient = trace.get_current_span()

    async def escape():
        with tracing_mod.use_span(root, end_on_exit=end_on_exit):
            assert trace.get_current_span() is root
            with tracing_mod.start_as_current_span(span_tracer, "child"):
                pass
            if awaited:
                await asyncio.sleep(0)
            raise RuntimeError(CANARY_EXC)

    try:
        with pytest.raises(RuntimeError, match=CANARY_EXC):
            asyncio.run(escape())
        assert trace.get_current_span() is ambient
        assert root.is_recording() == (enabled and not end_on_exit)
        if not end_on_exit:
            app_mod._span_error(root, RuntimeError(CANARY_EXC))
            root.end()
        spans = exporter.get_finished_spans()
        assert CANARY_EXC not in _span_text(spans)
        if enabled:
            assert {span.name for span in spans} == {"root", "child"}
            child = next(span for span in spans if span.name == "child")
            assert child.parent.span_id == root.get_span_context().span_id
            finished_root = next(span for span in spans if span.name == "root")
            assert finished_root.status.status_code == (
                trace.StatusCode.UNSET if end_on_exit else trace.StatusCode.ERROR
            )
            assert [dict(event.attributes) for event in finished_root.events] == (
                [] if end_on_exit else [{"exception.type": "RuntimeError"}]
            )
        else:
            assert not spans
    finally:
        provider.shutdown()


def test_metric_labels_hide_canaries_and_stay_finite(
    client, metric_reader, monkeypatch
):
    c, _exporter = client
    monkeypatch.setattr(
        app_mod, "retrieve_search", MagicSearch(exc=RuntimeError(CANARY_EXC))
    )
    c.post("/v1/search", json={"query": CANARY_QUERY})
    monkeypatch.setattr(app_mod, "retrieve_search", MagicSearch())
    c.post("/v1/search", json={"query": CANARY_QUERY})
    blob = _metric_text(metric_reader)
    for canary in CANARIES:
        assert canary not in blob, f"{canary} leaked into metric labels"
    assert _metric_label_keys(metric_reader) <= FINITE_METRIC_LABELS


def test_exception_frames_carry_no_message_or_source():
    try:
        raise ValueError(CANARY_EXC)
    except ValueError:
        import sys

        line = JsonFormatter().format(
            logging.makeLogRecord(
                {"msg": "failed", "levelname": "ERROR", "name": "t", "exc_info": sys.exc_info()}
            )
        )
    payload = json.loads(line)
    assert payload["error_type"] == "ValueError"
    assert CANARY_EXC not in line
    assert "test_telemetry_privacy.py" in payload["trace"]


def test_attachment_privacy_negative_control(client, metric_reader, caplog, monkeypatch):
    """Restoring SDK attachment defaults must trip the endpoint canary."""
    monkeypatch.setattr(app_mod, "use_span", trace.use_span)
    with pytest.raises(AssertionError, match="leaked into spans"):
        test_attachment_failures_hide_canaries(
            client, metric_reader, caplog, monkeypatch,
            "/v1/answer", False, "answer", "sync_retrieval",
        )


def _settings_of_a_pod_with_no_variable(monkeypatch):
    from mainframe_rag.config import Settings

    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
    return Settings(_env_file=None)


def test_the_start_up_list_names_every_changed_setting_and_shows_no_free_text(monkeypatch):
    """Every Settings field, none listed here: a text in it (a secret, a URL, a path, a
    model name) is named and never shown; a number or a boolean is shown, and so is a word
    of a closed choice. An untouched pod lists nothing."""
    plain = _settings_of_a_pod_with_no_variable(monkeypatch)
    assert plain.away_from_default() == []
    fields = type(plain).model_fields
    assert len(fields) > 150
    for name in fields:
        key = name.upper()
        assert plain.model_copy(update={name: CANARY_HEADER}).away_from_default() == [key], name
        assert plain.model_copy(update={name: 987654321}).away_from_default() == [f"{key}=987654321"], name
        assert plain.model_copy(update={name: 0.125}).away_from_default() == [f"{key}=0.125"], name
        if isinstance(getattr(plain, name), bool):
            flipped = not getattr(plain, name)
            assert plain.model_copy(update={name: flipped}).away_from_default() == [f"{key}={str(flipped).lower()}"]
    # A closed choice shows its word; the same word in a free-text field is only named.
    assert plain.model_copy(update={"prompt_order": "stable_cache", "llm_model_reasoning": "stable_cache"},
                            ).away_from_default() == ["LLM_MODEL_REASONING", "PROMPT_ORDER=stable_cache"]


def test_the_start_up_list_reads_the_pods_own_variables(monkeypatch):
    plain = _settings_of_a_pod_with_no_variable(monkeypatch)
    for key, text in {"QDRANT_API_KEY": CANARY_HEADER, "LLM_BASE_URL": f"http://{CANARY_EXC}.invalid/v1",
                      "ANSWER_HIT_LIMIT": "24", "EMBED_TIMEOUT_S": "45.5", "CHAT_STREAM_PROGRESS_ENABLED": "true",
                      "LLM_TOKEN_COUNT_SOURCE": "estimate"}.items():
        monkeypatch.setenv(key, text)
    assert type(plain)(_env_file=None).away_from_default() == [
        "QDRANT_API_KEY", "EMBED_TIMEOUT_S=45.5", "LLM_BASE_URL", "ANSWER_HIT_LIMIT=24",
        "CHAT_STREAM_PROGRESS_ENABLED=true", "LLM_TOKEN_COUNT_SOURCE=estimate"]


def test_the_agent_logs_its_changed_settings_once_at_start_and_none_of_their_text(
    monkeypatch, servable_representation_gate,
):
    """The start-up line through the real lifespan and the JSON formatter: a secret and a
    model name the pod was given are named, a number is shown, and no log line of the start
    carries their text."""
    lines: list[str] = []

    class Keep(logging.Handler):
        def emit(self, record):
            lines.append(JsonFormatter().format(record))

    keep = Keep()
    logging.getLogger("agent").addHandler(keep)  # configure_logging replaces the root's handlers
    try:
        with agent_client(monkeypatch, llm=FakeLLM(), search=MagicSearch(), env={
            "OTEL_EXPORTER_OTLP_ENDPOINT": "", "QDRANT_API_KEY": CANARY_HEADER,
            "LLM_MODEL_REASONING": CANARY_DOC, "ANSWER_HIT_LIMIT": "24",
        }):
            held = app_mod.settings.away_from_default()
    finally:
        logging.getLogger("agent").removeHandler(keep)
    started = [json.loads(line) for line in lines if "settings_away_from_default" in line]
    assert len(started) == 1 and started[0]["settings"] == held
    assert {"QDRANT_API_KEY", "LLM_MODEL_REASONING", "ANSWER_HIT_LIMIT=24"} <= set(held)
    blob = "\n".join(lines)
    assert lines and not any(canary in blob for canary in CANARIES)
