"""Agent-side answer feedback: one record per finalized answer on
every path, nothing when disabled, never on the answer's critical path, and
the client's queue/delivery/rating outcomes."""

from __future__ import annotations

import asyncio
import json
from typing import ClassVar

import httpx2
import pytest

from mainframe_rag.agent import app as app_mod
from mainframe_rag.agent import gitlab_tool, splunk_tool
from mainframe_rag.config import Settings
from mainframe_rag.feedback.client import FeedbackClient
from mainframe_rag.feedback.store import REQUEST_ID_RE, AnswerRecord, Rating
from mainframe_rag.ports import ChatResult, TokenUsage
from tests.fakes import parse_sse_events as _parse_sse_events
from tests.helpers_agent_local import agent_client, agent_hit

QUERY = "IEA500I"

# Every path an answer is finalized on: answer and chat, JSON and stream.
_CALLS = [
    ("answer", lambda c: c.post("/v1/answer", json={"query": QUERY})),
    ("answer_stream", lambda c: c.post("/v1/answer?stream=true", json={"query": QUERY})),
    ("chat", lambda c: c.post("/v1/chat", json={"messages": [{"role": "user", "content": QUERY}]})),
    ("chat_stream", lambda c: c.post("/v1/chat", json={"messages": [{"role": "user", "content": QUERY}],
                                                         "stream": True})),
]
_CITE = "SA22-0000-00 Synthetic Reference, Chapter 2 > IEA500I, p. 1-6"


class _AnswerLLM:
    """A model that answers with one citation of the synthetic hit, JSON or streamed."""

    def chat(self, messages, reasoning_effort=None, temperature=None):
        return ChatResult(
            content=f"Reissue the command after initialization.\n\nCitations:\n- {_CITE}\n",
            finish_reason="stop",
            usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        )

    async def chat_stream(self, messages, reasoning_effort=None, temperature=None):
        yield {"type": "token", "delta": "Reissue the ", "ttft_ms": 5}
        yield {"type": "token", "delta": f"command after initialization.\n\nCitations:\n- {_CITE}\n"}
        yield {"type": "done", "finish_reason": "stop",
               "usage": TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15), "ttft_ms": 5}


def _search(*_args, **_kwargs):
    hit = agent_hit(text="IEA500I BEFORE IOS IOSCMDS COMMAND REJECTED, REASON=yy")
    return [hit], "identifier", {"embed_ms": 1, "qdrant_ms": 2}


def _client(monkeypatch, llm=None):
    """The real agent over the hermetic env, one synthetic hit per search and a citing model."""
    with agent_client(monkeypatch, llm=llm or _AnswerLLM(), search=_search) as client:
        yield client


class RecordingFeedback:

    instances: ClassVar[list[RecordingFeedback]] = []

    def __init__(self, settings):
        self.records: list[AnswerRecord] = []
        self.ratings: list[Rating] = []
        self.outcome = "ok"
        RecordingFeedback.instances.append(self)

    def start(self):
        pass

    def submit(self, record):
        self.records.append(record)

    async def rate(self, rating):
        self.ratings.append(rating)
        return self.outcome

    async def aclose(self, drain_timeout_s=2.0):
        pass


@pytest.fixture
def feedback_client(monkeypatch, synthetic_pdf, servable_representation_gate):
    monkeypatch.setenv("FEEDBACK_ENABLED", "true")
    monkeypatch.setenv("FEEDBACK_URL", "http://feedback.internal")
    monkeypatch.setenv("FEEDBACK_API_KEY", "feedback-test-token")
    RecordingFeedback.instances = []
    monkeypatch.setattr(app_mod, "FeedbackClient", RecordingFeedback)
    yield from _client(monkeypatch)


def _records():
    [instance] = RecordingFeedback.instances
    return instance.records


@pytest.mark.parametrize("endpoint,call", _CALLS)
def test_every_finalized_answer_is_recorded_exactly_once(feedback_client, endpoint, call):
    response = call(feedback_client)
    assert response.status_code == 200
    [record] = _records()
    assert record.endpoint == endpoint
    assert record.query == QUERY
    assert REQUEST_ID_RE.fullmatch(record.request_id)
    assert record.answer
    telemetry = record.telemetry
    assert telemetry["verification_state"] in ("accepted", "unverified_draft", "insufficient_evidence",
                                               "generation_incomplete")
    assert {"prompt_tokens", "budget_verified", "units_omitted", "llm_model", "reasoning_effort"} <= set(telemetry)
    assert all(v is None or isinstance(v, (bool, int, float, str)) for v in telemetry.values())
    if endpoint == "answer":
        assert record.request_id == response.json()["request_id"]
    if endpoint == "answer_stream":
        [final] = [p for n, p in _parse_sse_events(response.text) if n == "final"]
        assert record.request_id == final["request_id"]


def test_disabled_feedback_builds_no_client_and_records_nothing(monkeypatch, synthetic_pdf,
                                                                 servable_representation_gate):
    monkeypatch.delenv("FEEDBACK_ENABLED", raising=False)

    def refuse(*_a, **_k):
        raise AssertionError("no feedback client may exist when FEEDBACK_ENABLED is off")

    monkeypatch.setattr(app_mod, "FeedbackClient", refuse)
    for client in _client(monkeypatch):
        assert app_mod.feedback is None
        assert client.post("/v1/answer", json={"query": QUERY}).status_code == 200


@pytest.mark.parametrize("stream", [False, True])
def test_zos_observation_history_suppresses_feedback_and_next_manual_turn_records(
    feedback_client, stream
):
    """ADR-0012 D6: history carrying the z/OS observation marker suppresses
    the record; the next manual-only turn records normally."""
    obs_messages = [
        {"role": "user", "content": "Show SYS1.PARMLIB(IEASYS00)"},
        {"role": "assistant", "content": f"Observed {app_mod.ZOS_OBSERVATION_MARKER}: LFAREA=1G"},
        {"role": "user", "content": QUERY},
    ]
    r_suppressed = feedback_client.post(
        "/v1/chat", json={"messages": obs_messages, "stream": stream}
    )
    assert r_suppressed.status_code == 200
    assert _records() == []

    r_manual = feedback_client.post(
        "/v1/chat", json={"messages": [{"role": "user", "content": QUERY}], "stream": stream}
    )
    assert r_manual.status_code == 200
    [record] = _records()
    assert record.query == QUERY


def test_splunk_observation_history_suppresses_feedback_with_the_tool_unlisted(feedback_client):
    """A chat whose history carries a Splunk observation stays out of the store whatever the
    tool switch says (rows are never stored), as the z/OS marker does: here the tool is off."""
    assert app_mod.splunk_gateway is None
    messages = [
        {"role": "user", "content": "Which steps of PAYJOB1 failed?"},
        {"role": "assistant", "content": f"{splunk_tool.SPLUNK_OBSERVATION_MARKER} failed-steps days=3: STEP2 S0C7"},
        {"role": "user", "content": QUERY},
    ]
    assert feedback_client.post("/v1/chat", json={"messages": messages}).status_code == 200
    assert _records() == []


def test_gitlab_observation_history_suppresses_feedback_with_the_tools_unlisted(feedback_client):
    """As the Splunk marker: a chat whose history carries a GitLab observation stays out of the
    store whatever the tool switch says; here no GitLab tool is listed."""
    assert app_mod.gitlab_gateway is None
    messages = [
        {"role": "user", "content": "What builds the app?"},
        {"role": "assistant", "content": f"{gitlab_tool.GITLAB_OBSERVATION_MARKER} project=team/app file=ci/build.yml"},
        {"role": "user", "content": QUERY},
    ]
    assert feedback_client.post("/v1/chat", json={"messages": messages}).status_code == 200
    assert _records() == []


def test_a_failing_feedback_client_never_changes_the_answer(feedback_client, monkeypatch):
    baseline = feedback_client.post("/v1/answer", json={"query": QUERY}).json()

    def explode(record):
        raise RuntimeError("feedback store down")

    monkeypatch.setattr(RecordingFeedback.instances[0], "submit", explode)
    again = feedback_client.post("/v1/answer", json={"query": QUERY})
    assert again.status_code == 200
    assert again.json()["answer"] == baseline["answer"]
    assert again.json()["verification_state"] == baseline["verification_state"]


def test_enabled_feedback_requires_its_endpoint_and_token():
    with pytest.raises(ValueError, match="FEEDBACK_URL and FEEDBACK_API_KEY"):
        Settings(_env_file=None, feedback_enabled=True, feedback_url="http://feedback.internal")


def _settings(**overrides):
    values = {"feedback_url": "http://feedback.internal", "feedback_api_key": "feedback-test-token",
              **overrides}
    return Settings(_env_file=None, feedback_enabled=True, **values)


def _record(rid="0123456789ab"):
    return AnswerRecord(request_id=rid, endpoint="answer", query="q", answer="a")


@pytest.mark.anyio
async def test_full_queue_drops_without_blocking_and_delivery_failures_are_absorbed(monkeypatch):
    outcomes = []
    monkeypatch.setattr("mainframe_rag.feedback.client.record_feedback_record", outcomes.append)
    seen = []

    def handler(request):
        seen.append((request.url.path, request.headers["authorization"]))
        return httpx2.Response(500)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as http:
        client = FeedbackClient(_settings(feedback_queue_size=1), client=http)
        client.submit(_record("aaaaaaaaaaaa"))
        client.submit(_record("bbbbbbbbbbbb"))  # queue of one is full: dropped, not awaited
        assert outcomes == ["dropped"]
        client.start()
        await asyncio.wait_for(client._queue.join(), 2)
        await client.aclose()
    assert outcomes == ["dropped", "failed"]
    assert seen == [("/v1/answers", "Bearer feedback-test-token")]


@pytest.mark.anyio
@pytest.mark.parametrize("status,body,outcome", [
    (201, {"id": 1, "endpoint": "console", "verification_state": "accepted"}, "ok"),
    (404, {"code": "unknown_answer"}, "unknown"),
    (422, {"code": "invalid_request"}, "invalid"),
    (503, {}, "unavailable"),
])
async def test_rating_outcomes_are_fixed_and_counted_only_when_accepted(monkeypatch, status, body, outcome):
    counted = []
    monkeypatch.setattr("mainframe_rag.feedback.client.record_feedback_rating",
                        lambda *a, **k: counted.append((a, k)))
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(
            lambda request: httpx2.Response(status, json=body))) as http:
        client = FeedbackClient(_settings(), client=http)
        result = await client.rate(Rating(request_id="0123456789ab", rating="bad", reasons=["wrong"]))
        await client.aclose()
    assert result == outcome
    if outcome == "ok":
        assert counted == [(("bad", ["wrong"]), {"endpoint": "console", "verification_state": "accepted"})]
    else:
        assert counted == []


@pytest.mark.anyio
@pytest.mark.parametrize("status,code", [(401, "unauthorized"), (405, "method_not_allowed"),
                                         (500, "internal_error"), (404, "not_found")])
async def test_unexpected_rating_status_is_unavailable_and_logged_by_status(caplog, status, code):
    """Only the service's unknown_answer 404 means "not recorded"; a route 404
    (a wrong FEEDBACK_URL prefix) is a misconfiguration and must be visible."""
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(
            lambda request: httpx2.Response(status, json={"code": code,
                                                          "message": "SYNTHETIC-UPSTREAM"}))) as http:
        client = FeedbackClient(_settings(), client=http)
        with caplog.at_level("WARNING", logger="feedback"):
            result = await client.rate(Rating(request_id=RID, rating="bad", comment="SYNTHETIC-COMMENT"))
        await client.aclose()
    assert result == "unavailable"
    [line] = [json.loads(r.getMessage()) for r in caplog.records]
    assert (line["action"], line["error"], line["status"]) == ("feedback_rating", "status", status)
    assert "SYNTHETIC" not in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize("body", [b"", b"<html>proxy</html>", b"[1, 2]", b"null"])
async def test_accepted_rating_with_an_odd_body_is_still_ok(monkeypatch, body):
    """A 201 means the service stored the rating; an unparseable body only
    loses the metric labels, never turns a stored rating into a 500."""
    counted = []
    monkeypatch.setattr("mainframe_rag.feedback.client.record_feedback_rating",
                        lambda *a, **k: counted.append(k))
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(
            lambda request: httpx2.Response(201, content=body))) as http:
        client = FeedbackClient(_settings(), client=http)
        assert await client.rate(Rating(request_id=RID, rating="good")) == "ok"
        await client.aclose()
    assert counted == [{"endpoint": "unknown", "verification_state": None}]


@pytest.mark.anyio
@pytest.mark.parametrize("body,outcome", [(b"", "recorded"), (b'{"recorded": true}', "recorded"),
                                          (b'{"recorded": false}', "duplicate"), (b"[]", "recorded")])
async def test_delivered_record_is_labelled_by_the_body_only_when_it_says_so(monkeypatch, body, outcome):
    outcomes = []
    monkeypatch.setattr("mainframe_rag.feedback.client.record_feedback_record", outcomes.append)
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(
            lambda request: httpx2.Response(201, content=body))) as http:
        client = FeedbackClient(_settings(), client=http)
        client.start()
        client.submit(_record())
        await asyncio.wait_for(client._queue.join(), 2)
        await client.aclose()
    assert outcomes == [outcome]


@pytest.mark.anyio
async def test_unreachable_service_is_unavailable_and_logs_no_text(caplog):
    def handler(request):
        raise httpx2.ConnectError("refused", request=request)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as http:
        client = FeedbackClient(_settings(), client=http)
        with caplog.at_level("WARNING", logger="feedback"):
            result = await client.rate(Rating(request_id="0123456789ab", rating="bad",
                                              comment="SYNTHETIC-COMMENT-TEXT"))
        await client.aclose()
    assert result == "unavailable"
    assert "SYNTHETIC-COMMENT-TEXT" not in caplog.text
    assert json.loads(caplog.records[-1].getMessage())["error"] == "ConnectError"


RID = "0123456789ab"


@pytest.mark.parametrize("outcome,status,code", [
    ("ok", 201, None),
    ("unknown", 404, "unknown_answer"),
    ("invalid", 422, "invalid_request"),
    ("unavailable", 503, "feedback_unavailable"),
])
def test_rating_maps_store_outcomes_to_fixed_responses(feedback_client, outcome, status, code):
    RecordingFeedback.instances[0].outcome = outcome
    response = feedback_client.post("/v1/feedback", json={
        "request_id": RID, "rating": "bad", "reasons": ["incomplete"], "comment": "SYNTHETIC"})
    assert response.status_code == status
    if code is not None:
        assert response.json()["code"] == code
    [rating] = RecordingFeedback.instances[0].ratings
    assert (rating.request_id, rating.rating, rating.reasons, rating.comment) == (
        RID, "bad", ["incomplete"], "SYNTHETIC")


def test_rater_is_never_taken_from_a_forwarded_header(feedback_client):
    """The agent port is reachable without the OAuth proxy, so a forwarded
    user header proves nothing."""
    feedback_client.post("/v1/feedback", json={"request_id": RID, "rating": "good"},
                         headers={"X-Forwarded-User": "operator-a",
                                  "X-OpenWebUI-User-Id": "owui-user-a"})
    forwarded = RecordingFeedback.instances[0].ratings[-1].model_dump()
    assert "rater" not in forwarded and "operator-a" not in json.dumps(forwarded)
    assert "owui-user-a" not in json.dumps(forwarded)


def test_every_rate_outcome_has_a_fixed_response():
    from typing import get_args

    from mainframe_rag.feedback.client import RateOutcome
    from mainframe_rag.feedback.rating import FEEDBACK_OUTCOMES

    assert set(FEEDBACK_OUTCOMES) == set(get_args(RateOutcome))


def test_rating_contract_loads_without_the_console():
    """The /v1/feedback contract belongs to the feedback package: it imports with no
    console module, template engine or application singleton (ADR-0005)."""
    import subprocess
    import sys
    from pathlib import Path

    src = Path(__file__).resolve().parents[1] / "src"
    probe = (
        "import sys\n"
        "from mainframe_rag.feedback.rating import (FEEDBACK_DISABLED_TEXT, FEEDBACK_OUTCOMES,\n"
        "    UiFeedbackRequest, rate, rating_response)\n"
        "loaded = sorted(m for m in sys.modules if m == 'jinja2' or m.startswith(\n"
        "    ('mainframe_rag.webui', 'mainframe_rag.agent.app', 'jinja2.')))\n"
        "assert not loaded, loaded\n"
    )
    done = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=False,
                          env={"PYTHONPATH": str(src), "PATH": ""})
    assert done.returncode == 0, done.stderr


def test_rating_route_uses_the_feedback_package_contract_and_keeps_rating(feedback_client):
    """The rating route takes the feedback package's body model, and an
    ordinary rating after a store outage records like any other."""
    from typing import get_type_hints

    from mainframe_rag.feedback import rating

    assert get_type_hints(app_mod.rate_answer)["req"] is rating.UiFeedbackRequest
    store = RecordingFeedback.instances[0]
    store.outcome = "unavailable"
    failed = feedback_client.post("/v1/feedback", json={"request_id": RID, "rating": "good"})
    assert (failed.status_code, failed.json()["code"]) == (503, "feedback_unavailable")
    store.outcome = "ok"
    response = feedback_client.post("/v1/feedback", json={"request_id": RID, "rating": "neutral",
                                                          "reasons": ["too_slow"]})
    assert (response.status_code, response.json()) == (201, {"status": "recorded"})
    assert [(r.request_id, r.rating, r.reasons) for r in store.ratings] == [
        (RID, "good", []), (RID, "neutral", ["too_slow"])]


def test_openapi_describes_the_rating_route_as_before():
    """Open WebUI's rating Action depends on this wire shape: /openapi.json still
    publishes the pinned /v1/feedback operation and body schema (prose aside)."""
    from pathlib import Path

    pinned = json.loads((Path(__file__).parent / "fixtures" / "openapi-feedback.json").read_text())
    app_mod.app.openapi_schema = None
    spec = app_mod.app.openapi()
    operation = dict(spec["paths"]["/v1/feedback"]["post"])
    assert operation.pop("description")
    assert operation == pinned["operation"]
    for name, schema in pinned["schemas"].items():
        published = dict(spec["components"]["schemas"][name])
        assert published.pop("description")
        assert published == schema, name


@pytest.mark.parametrize("body", [
    {"request_id": "not-an-id", "rating": "good"},
    {"request_id": RID, "rating": "excellent"},
    {"request_id": RID, "rating": "good", "answer": "client-supplied answer text"},
    {"request_id": RID, "rating": "good", "rater": "owui-user-a"},
    {"request_id": RID, "rating": "good", "comment": "x" * 2001},
    {"request_id": RID, "rating": "bad", "reasons": ["wrong", "wrong"]},
])
def test_invalid_rating_never_reaches_the_store(feedback_client, body):
    response = feedback_client.post("/v1/feedback", json=body)
    assert (response.status_code, response.json()["code"]) == (422, "invalid_request")
    assert RecordingFeedback.instances[0].ratings == []


def test_rating_route_records_and_says_feedback_disabled_when_off(monkeypatch, synthetic_pdf,
                                                                  servable_representation_gate):
    """Open WebUI's rating Action posts to /v1/feedback: it records a rating, and
    with feedback off it answers the fixed feedback_disabled refusal."""
    monkeypatch.setenv("FEEDBACK_ENABLED", "true")
    monkeypatch.setenv("FEEDBACK_URL", "http://feedback.internal")
    monkeypatch.setenv("FEEDBACK_API_KEY", "feedback-test-token")
    RecordingFeedback.instances = []
    monkeypatch.setattr(app_mod, "FeedbackClient", RecordingFeedback)
    for client in _client(monkeypatch):
        response = client.post("/v1/feedback", json={"request_id": RID, "rating": "good"})
        assert (response.status_code, response.json()) == (201, {"status": "recorded"})
        [rating] = RecordingFeedback.instances[0].ratings
        assert (rating.request_id, rating.rating) == (RID, "good")
        monkeypatch.setattr(app_mod, "feedback", None)
        response = client.post("/v1/feedback", json={"request_id": RID, "rating": "good"})
        assert (response.status_code, response.json()["code"]) == (404, "feedback_disabled")


@pytest.mark.parametrize("endpoint,call", _CALLS)
def test_zero_hit_declines_are_recorded_on_every_path(feedback_client, monkeypatch, endpoint, call):
    """A no-evidence decline is exactly the answer `wrongly_declined` rates."""
    monkeypatch.setattr(app_mod, "retrieve_search",
                        lambda *a, **k: ([], "nl", {"embed_ms": 1, "qdrant_ms": 2}))
    response = call(feedback_client)
    assert response.status_code == 200
    [record] = _records()
    assert record.endpoint == endpoint and record.query == QUERY
    assert record.telemetry["verification_state"] == "insufficient_evidence"
    assert record.telemetry["hits"] == 0


def test_record_carries_supplied_evidence_identities_and_finalize_time(feedback_client, monkeypatch):
    import time

    monkeypatch.setenv("IMAGE_SHA", "a" * 40)
    before = time.time()
    feedback_client.post("/v1/answer", json={"query": QUERY})
    [record] = _records()
    assert record.supplied and all(isinstance(c, str) for c in record.supplied)
    assert before <= record.finalized_at <= time.time()
    assert record.telemetry["release"] == "a" * 40
    from mainframe_rag.ingest.rules_version import extraction_rules_version

    assert record.telemetry["extraction_rules_version"] == extraction_rules_version()


def test_shutdown_unpublishes_the_client(monkeypatch, synthetic_pdf, servable_representation_gate):
    monkeypatch.setenv("FEEDBACK_ENABLED", "true")
    monkeypatch.setenv("FEEDBACK_URL", "http://feedback.internal")
    monkeypatch.setenv("FEEDBACK_API_KEY", "feedback-test-token")
    monkeypatch.setattr(app_mod, "FeedbackClient", RecordingFeedback)
    for _ in _client(monkeypatch):
        assert app_mod.feedback is not None
    assert app_mod.feedback is None


def test_answer_path_logs_never_carry_query_or_answer_text(feedback_client, caplog):
    canary = "SYNTHETIC-CANARY-QUERY-7731"
    with caplog.at_level("DEBUG"):
        feedback_client.post("/v1/answer", json={"query": f"{QUERY} {canary}"})
        feedback_client.post("/v1/chat", json={"messages": [{"role": "user", "content": f"{QUERY} {canary}"}],
                                                "stream": True})
    assert [r.query for r in _records()] == [f"{QUERY} {canary}"] * 2
    assert canary not in caplog.text


@pytest.mark.anyio
async def test_shutdown_counts_every_undelivered_record_as_dropped(monkeypatch):
    outcomes = []
    monkeypatch.setattr("mainframe_rag.feedback.client.record_feedback_record", outcomes.append)
    gate = asyncio.Event()

    async def hang(request):
        await gate.wait()
        return httpx2.Response(201, json={"recorded": True})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(hang)) as http:
        client = FeedbackClient(_settings(feedback_drain_timeout_s=0.05), client=http)
        client.start()
        for rid in ("aaaaaaaaaaaa", "bbbbbbbbbbbb", "cccccccccccc"):
            client.submit(_record(rid))
        await asyncio.sleep(0.05)  # the worker is now blocked on the first delivery
        await client.aclose()
    assert outcomes == ["dropped"] * 3


@pytest.mark.anyio
async def test_client_and_service_agree_over_real_http(tmp_path, monkeypatch):
    """Proven by the stored content; a wrong token is a counted failure."""
    import socket
    import threading
    import time

    import uvicorn

    from mainframe_rag.feedback.service import create_app
    from mainframe_rag.feedback.store import FeedbackStore

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    store = FeedbackStore(tmp_path / "feedback.sqlite3")
    # The service strips Secret whitespace exactly as the agent's header does.
    server = uvicorn.Server(uvicorn.Config(create_app(store, "feedback-test-token\n"),
                                           host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started:
        assert time.monotonic() < deadline, "feedback service did not start"
        await asyncio.sleep(0.02)
    url = f"http://127.0.0.1:{port}"
    outcomes: list[str] = []
    monkeypatch.setattr("mainframe_rag.feedback.client.record_feedback_record", outcomes.append)
    try:
        client = FeedbackClient(_settings(feedback_url=url + "/"))
        client.start()
        record = AnswerRecord(request_id=RID, endpoint="chat", query="q text", answer="a text",
                              citations=["c1"], supplied=["c1", "c2"],
                              telemetry={"verification_state": "accepted", "ttft_ms": 12.5},
                              finalized_at=1_000.0)
        client.submit(record)
        client.submit(record)  # a duplicate delivery: first record wins
        await asyncio.wait_for(client._queue.join(), 5)
        assert await client.rate(Rating(request_id=RID, rating="neutral")) == "ok"
        assert await client.rate(Rating(request_id=RID, rating="bad", reasons=["incomplete"],
                                        comment="c")) == "ok"
        assert await client.rate(Rating(request_id="ffffffffffff", rating="good")) == "unknown"
        await client.aclose()
        assert outcomes == ["recorded", "duplicate"]

        stored = store.answer(RID)
        assert stored is not None
        assert {k: stored[k] for k in ("endpoint", "query", "answer", "citations", "supplied",
                                       "telemetry", "created_at")} == {
            "endpoint": "chat", "query": "q text", "answer": "a text", "citations": ["c1"],
            "supplied": ["c1", "c2"], "telemetry": {"verification_state": "accepted", "ttft_ms": 12.5},
            "created_at": 1_000.0}
        rated = store.rating(RID)
        assert rated is not None
        assert (rated["rating"], rated["reasons"], rated["comment"]) == ("bad", ["incomplete"], "c")
        assert store.rating("ffffffffffff") is None

        outcomes.clear()
        wrong = FeedbackClient(_settings(feedback_url=url, feedback_api_key="not-the-token"))
        wrong.start()
        try:
            wrong.submit(_record("bbbbbbbbbbbb"))
            await asyncio.wait_for(wrong._queue.join(), 5)
            assert await wrong.rate(Rating(request_id=RID, rating="good")) == "unavailable"
        finally:
            await wrong.aclose()
        assert outcomes == ["failed"]
        assert store.answer("bbbbbbbbbbbb") is None
        assert store.rating(RID)["rating"] == "bad"
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        store.close()
