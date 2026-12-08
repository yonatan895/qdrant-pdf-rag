"""The chat stream reader of the load tier and the agent probes (tests/test_load_tier.py).

No live stack: the reader is fed chat streams recorded from two agents
(tests/fixtures/chat-streams-recorded.json: the agent that fails before the answer with an HTTP
status, and the stream-first one whose streams carry keepalives, progress frames and an error
frame under 200) through a real httpx2 client, and frames written by this checkout's own agent.
"""

from __future__ import annotations

import inspect
import itertools
import json
import time
from collections.abc import Iterator
from pathlib import Path

import httpx2
import pytest

from mainframe_rag.agent import sse
from tests import live_agent_probes as probes
from tests import test_load_tier as tier
from tests.test_load_tier import (
    CHAT_STREAM_FAILED,
    CHAT_STREAM_MALFORMED,
    CHAT_STREAM_STALLED,
    CHAT_STREAM_UNBOUNDED,
    ChatStreamError,
    chat_answer_lines,
    iter_chat_chunks,
    open_chat_stream,
    post_chat_stream,
)

RECORDED = json.loads((Path(__file__).parent / "fixtures/chat-streams-recorded.json").read_text(encoding="utf-8"))
SHAPES = ("main", "stream-first")
CITE = "SA22-0000-00 Synthetic Reference, Chapter 2 > IEA500I, p. 1-6"
ANSWER = f"Follow the recovery procedure.\n\nCitations:\n- {CITE}\n\n\n**Citations:**\n- {CITE}"
KEEPALIVE = ": keepalive"
_REAL_CLIENT = httpx2.Client


def recorded(shape: str, case: str) -> tuple[int, str]:
    stream = RECORDED[shape]["streams"][case]
    return stream["status"], stream["body"]


def client(body: str | Iterator[bytes], status: int = 200, timeout: float | None = 30) -> httpx2.Client:
    """A real client whose transport answers every request with one body."""
    content = body.encode() if isinstance(body, str) else body
    return httpx2.Client(transport=httpx2.MockTransport(lambda request: httpx2.Response(status, content=content)),
                         base_url="http://agent.invalid", timeout=timeout)


def turn(body: str, status: int = 200) -> tier.ChatTurn:
    with client(body, status) as http:
        return post_chat_stream(http.stream, "/v1/chat", json={})


def lines_of(body: str) -> list[str]:
    return body.split("\n")[:-1]


def without_extras(body: str) -> str:
    """The same stream with every comment line and progress frame cut out, by text alone."""
    frames = [frame for frame in body.split("\n\n") if frame]
    kept = [frame for frame in frames if not frame.startswith(":") and '"progress"' not in frame]
    return "".join(frame + "\n\n" for frame in kept)


def extras(body: str) -> tuple[int, int]:
    return body.count(KEEPALIVE + "\n"), body.count('"progress"')


# -- a turn that answers ------------------------------------------------------------------------

@pytest.mark.parametrize("shape, case", [
    (shape, case) for shape in SHAPES for case, stream in RECORDED[shape]["streams"].items()
    if case.startswith(("answer", "provisional"))])
def test_a_recorded_answer_of_either_agent_reads_whole(shape, case):
    status, body = recorded(shape, case)
    read = turn(body, status)
    assert read.status_code == 200 and read.text == "\n".join(lines_of(body))
    assert read.text.splitlines().count("data: [DONE]") == 1
    finals = [choice for choice in read.choices if choice.get("finish_reason")]
    assert len(finals) == 1 and finals[0] is read.choices[-1] and len(read.choices) == 4
    assert finals[0]["verification_state"] == "accepted" and finals[0]["citations"] == [CITE]
    content = "".join(choice["delta"].get("content", "") for choice in read.choices)
    first = "Provisional " if case == "provisional" else "Follow the recovery procedure.\n\n"
    assert content == first + ANSWER.removeprefix("Follow the recovery procedure.\n\n")


def test_the_same_stream_with_and_without_keepalives_and_progress_frames_gets_the_same_verdict():
    # The stream-first agent, recorded with the progress switch off and on, with and without a
    # slow model: one turn, four streams. Everything a reader of the two jobs looks at is equal.
    plain = turn(recorded("stream-first", "answer")[1])
    seen = {}
    for case in ("answer_progress", "answer_slow", "answer_slow_progress"):
        body = recorded("stream-first", case)[1]
        seen[case] = extras(body)
        read = turn(body)
        assert (read.status_code, read.choices) == (200, plain.choices), case
        assert read.text.splitlines().count("data: [DONE]") == 1
        # The very same bytes with the extra lines cut out read the same too.
        cut = turn(without_extras(body))
        assert extras(cut.text + "\n") == (0, 0) and cut.choices == read.choices, case
        # The reader the probes used before fails on the same stream whenever it has a progress frame.
        if seen[case][1]:
            with pytest.raises(IndexError):
                [json.loads(line[6:])["choices"][0] for line in body.splitlines()
                 if line.startswith("data: ") and line != "data: [DONE]"]
    # The recordings are not vacuous: keepalives and progress frames are really in them.
    assert seen["answer_progress"] == (0, 3) and seen["answer_slow"][0] >= 2 and seen["answer_slow"][1] == 0
    assert seen["answer_slow_progress"][0] >= 2 and seen["answer_slow_progress"][1] == 3


def test_frames_this_checkouts_agent_writes_are_read_past_for_its_whole_vocabulary():
    # The reader's vocabulary is written out; here it meets the agent's own formatter and constants.
    assert (tier.CHAT_PROGRESS_KINDS, tier.CHAT_PROGRESS_STATES) == (sse.PROGRESS_KINDS, sse.PROGRESS_STATES)
    assert sse.KEEPALIVE_FRAME == KEEPALIVE + "\n\n"
    for shape in SHAPES:
        body = recorded(shape, "answer")[1]
        plain = turn(body)
        opening = "".join(
            sse.format_openai_progress("req", "model", step, kind, state) + sse.KEEPALIVE_FRAME
            for step, (kind, state) in enumerate(itertools.product(sse.PROGRESS_KINDS, sse.PROGRESS_STATES), 1))
        chunks = [frame + "\n\n" for frame in body.split("\n\n") if frame]
        # Before the first answer chunk, and between answer chunks up to the final one.
        for at in range(len(chunks) - 1):
            mixed = "".join(chunks[:at]) + opening + "".join(chunks[at:])
            assert turn(mixed).choices == plain.choices, (shape, at)


@pytest.mark.parametrize("shape", SHAPES)
def test_a_reader_that_leaves_after_the_first_token_sees_only_answer_chunks(shape):
    body = recorded(shape, "provisional")[1]
    opening = ("".join(frame + "\n\n" for frame in recorded("stream-first", "answer_slow_progress")[1].split("\n\n")
                       if frame.startswith(":") or '"progress"' in frame))
    assert extras(opening)[0] >= 2 and extras(opening)[1] == 3
    for stream in (body, opening + body):
        with client(stream, timeout=10) as http, http.stream("POST", "/v1/chat", json={}) as response:
            seen = []
            for line in chat_answer_lines(response):
                seen.append(line)
                # The two disconnect loops' own conditions, as written in the suites.
                if line.startswith("data:") and "Provisional " in line:
                    break
            assert len(seen) == 1 and '"delta"' in seen[0] and seen[0].startswith("data: ")


# -- a turn that fails --------------------------------------------------------------------------

@pytest.mark.parametrize("shape", SHAPES)
def test_a_turn_that_fails_after_a_token_is_the_failure_named_by_its_code(shape):
    status, body = recorded(shape, "failed_after_token")
    assert status == 200 and '"error"' in body
    with pytest.raises(ChatStreamError) as failure:
        turn(body)
    assert str(failure.value) == "chat stream failed: error frame upstream_error"
    # The disconnect loops get the token, then the failure instead of a silent end.
    with client(body) as http, http.stream("POST", "/v1/chat", json={}) as response:
        reader = chat_answer_lines(response)
        assert '"partial answer"' in next(reader)
        with pytest.raises(ChatStreamError, match="^chat stream failed: error frame upstream_error$"):
            next(reader)


def test_a_turn_that_fails_before_the_answer_fails_in_both_shapes():
    # The agent on main refuses with a status: the suites' own status assertion sees it.
    status, body = recorded("main", "failed_before_answer")
    refused = turn(body, status)
    assert (refused.status_code, json.loads(refused.text), refused.choices) == (
        502, {"code": "upstream_error", "message": "retrieval failed"}, [])
    # The stream-first agent answers 200 and one error frame: the reader names its code.
    status, body = recorded("stream-first", "failed_before_answer")
    assert status == 200
    with pytest.raises(ChatStreamError) as failure:
        turn(body, status)
    assert str(failure.value) == CHAT_STREAM_FAILED.format(code="upstream_error")
    with client(body) as http, http.stream("POST", "/v1/chat", json={}) as response, \
            pytest.raises(ChatStreamError, match="error frame upstream_error$"):
        next(chat_answer_lines(response))


@pytest.mark.parametrize("error, named", [
    ({"code": "deadline_exceeded", "message": "request deadline exceeded"}, "deadline_exceeded"),
    ({"code": "Upstream Error: http://internal", "message": "x"}, "?"),
    ({"code": 502}, "?"), ({}, "?"), ("upstream_error", "?"), (None, "?"),
])
def test_an_error_frame_is_named_only_by_a_code_of_the_fixed_shape(error, named):
    body = "data: " + json.dumps({"error": error, "verification_state": "generation_incomplete"}) + "\n\ndata: [DONE]\n\n"
    with pytest.raises(ChatStreamError) as failure:
        turn(body)
    assert str(failure.value) == f"chat stream failed: error frame {named}"


def _chunk(**choice) -> str:
    return "data: " + json.dumps({"choices": [{"index": 0, "delta": {"content": "x"}, "finish_reason": None, **choice}]})


FINAL = _chunk(delta={}, finish_reason="stop")
DONE = "data: [DONE]"
MALFORMED = {
    "another comment line": [": ping", _chunk(), FINAL, DONE],
    "an event field": ["event: token", _chunk(), FINAL, DONE],
    "a data line without its space": ["data:" + FINAL[6:], DONE],
    "a line that is no field": ["hello", FINAL, DONE],
    "data that is not JSON": ["data: {not json", FINAL, DONE],
    "data that is not an object": ["data: [1]", FINAL, DONE],
    "empty choices without progress": ['data: {"choices": []}', FINAL, DONE],
    "no choices at all": ['data: {"id": "x"}', FINAL, DONE],
    "a progress kind outside the vocabulary":
        ['data: {"choices": [], "progress": {"step": 1, "kind": "tool", "state": "started"}}', FINAL, DONE],
    "a progress state outside the vocabulary":
        ['data: {"choices": [], "progress": {"step": 1, "kind": "search", "state": "running"}}', FINAL, DONE],
    "a progress step below one":
        ['data: {"choices": [], "progress": {"step": 0, "kind": "search", "state": "done"}}', FINAL, DONE],
    "a progress step that is no integer":
        ['data: {"choices": [], "progress": {"step": true, "kind": "search", "state": "done"}}', FINAL, DONE],
    "a progress frame that carries a choice":
        ['data: {"choices": [{"delta": {}}, {"delta": {}}], "progress": {"step": 1, "kind": "search", "state": "done"}}',
         FINAL, DONE],
    "a progress frame after the final chunk":
        [FINAL, 'data: {"choices": [], "progress": {"step": 1, "kind": "search", "state": "done"}}', DONE],
    "two choices in one chunk": ['data: {"choices": [{"delta": {}}, {"delta": {}}]}', FINAL, DONE],
    "a choice without a delta": ['data: {"choices": [{"index": 0, "finish_reason": null}]}', FINAL, DONE],
    "a choice that is no object": ['data: {"choices": ["x"]}', FINAL, DONE],
    "a chunk after the final chunk": [_chunk(), FINAL, _chunk(), DONE],
    "a second final chunk": [FINAL, FINAL, DONE],
    "a chunk after the end mark": [_chunk(), FINAL, DONE, _chunk()],
    "a second end mark": [_chunk(), FINAL, DONE, DONE],
    "a keepalive after the end mark": [_chunk(), FINAL, DONE, KEEPALIVE],
    "an end without its end mark": [_chunk(), FINAL],
    "nothing at all": [],
}


@pytest.mark.parametrize("case", sorted(MALFORMED))
def test_anything_outside_the_contract_fails_with_the_one_fixed_line(case):
    body = "".join(line + "\n\n" for line in MALFORMED[case])
    with pytest.raises(ChatStreamError) as failure:
        turn(body)
    assert str(failure.value) == "chat stream malformed: a line or frame outside the chat stream contract"
    assert str(failure.value) == CHAT_STREAM_MALFORMED
    # The control: the same builders make a stream the reader accepts.
    assert [choice["finish_reason"] for choice in turn(f"{_chunk()}\n\n{FINAL}\n\n{DONE}\n\n").choices] == [None, "stop"]


# -- a turn that never answers ------------------------------------------------------------------

class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.mark.parametrize("filler", [
    [KEEPALIVE, ""],
    ['data: {"choices": [], "progress": {"step": 1, "kind": "planning", "state": "started"}}', "", KEEPALIVE, ""],
])
def test_a_stream_of_keepalives_that_never_answers_ends_at_the_bound_with_the_fixed_line(filler):
    clock, read = Clock(), []

    def keepalives_for_hours() -> Iterator[str]:
        # Long enough to stand for "never"; it ends, so a reader without the bound fails here.
        for line in itertools.islice(itertools.cycle(filler), 4000):
            if line == KEEPALIVE:
                clock.now += sse.KEEPALIVE_INTERVAL_S  # the agent's own interval
            read.append(line)
            yield line

    with pytest.raises(ChatStreamError) as failure:
        list(iter_chat_chunks(keepalives_for_hours(), 30, clock))
    assert str(failure.value) == "chat stream stalled: no answer chunk within the request's read timeout"
    assert str(failure.value) == CHAT_STREAM_STALLED
    # It ended on the first line received at or after 30 s: two keepalives, never a third.
    assert read.count(KEEPALIVE) == 2 and clock.now == 1030.0


def test_the_bound_ends_with_the_first_answer_chunk_and_starts_when_reading_starts():
    clock = Clock()

    def slow_answer() -> Iterator[str]:
        clock.now += 29.0
        yield KEEPALIVE
        yield _chunk()
        clock.now += 600.0  # tokens far apart: the transport's read timeout bounds these, not this reader
        yield _chunk()
        yield FINAL
        yield DONE

    reader = iter_chat_chunks(slow_answer(), 30, clock)
    clock.now += 500.0  # time before the first read does not count
    assert len(list(reader)) == 3
    late = iter_chat_chunks(iter([KEEPALIVE, _chunk(), FINAL, DONE]), 30, clock)
    assert next(late)[1]["delta"] == {"content": "x"}

    def at_the_bound() -> Iterator[str]:
        clock.now += 30.0
        yield _chunk()

    with pytest.raises(ChatStreamError, match="^chat stream stalled"):
        next(iter_chat_chunks(at_the_bound(), 30, clock))


def test_the_transports_own_read_timeout_before_the_answer_is_the_same_fixed_line():
    def silent() -> Iterator[bytes]:
        raise httpx2.ReadTimeout("no bytes")
        yield b""  # pragma: no cover

    with client(silent()) as http, pytest.raises(ChatStreamError) as failure:
        post_chat_stream(http.stream, "/v1/chat", json={})
    assert str(failure.value) == CHAT_STREAM_STALLED

    def silent_after_a_token() -> Iterator[bytes]:
        yield (_chunk() + "\n\n").encode()
        raise httpx2.ReadTimeout("no bytes")

    # After the first answer chunk the client's timeout is what it always was.
    with client(silent_after_a_token()) as http, pytest.raises(httpx2.ReadTimeout):
        post_chat_stream(http.stream, "/v1/chat", json={})


def test_headers_that_never_come_end_at_the_clients_read_timeout_with_the_same_fixed_line():
    # The agent that fails before the answer with a status holds its headers until the first
    # token: a turn that hangs there is silent, and the client's read timeout ends the request.
    def no_headers(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadTimeout("no bytes", request=request)

    with httpx2.Client(transport=httpx2.MockTransport(no_headers), base_url="http://agent.invalid", timeout=30) as http:
        with pytest.raises(ChatStreamError) as failure:
            post_chat_stream(http.stream, "/v1/chat", json={})
        assert str(failure.value) == CHAT_STREAM_STALLED
        with pytest.raises(ChatStreamError) as failure, open_chat_stream(http.stream, "/v1/chat", json={}):
            pytest.fail("the stream opened")
        assert str(failure.value) == CHAT_STREAM_STALLED

    # An agent that cannot be reached is not a stalled turn: that error stays what it is.
    def unreachable(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectTimeout("no connection", request=request)

    with httpx2.Client(transport=httpx2.MockTransport(unreachable), base_url="http://agent.invalid", timeout=30) as http, \
            pytest.raises(httpx2.ConnectTimeout), open_chat_stream(http.stream, "/v1/chat", json={}):
        pytest.fail("the stream opened")
    # An opened stream is the client's own response, closed on the way out.
    with client(iter([f"{FINAL}\n\n{DONE}\n\n".encode()])) as http:
        with open_chat_stream(http.stream, "/v1/chat", json={}) as response:
            assert response.status_code == 200 and not response.is_closed
        assert response.is_closed


def test_real_keepalives_cannot_outlast_the_requests_own_read_timeout():
    # A real client, real time: a keepalive every 20 ms resets the 0.3 s read timeout for ever,
    # and the reader still ends at 0.3 s. The body ends by itself after 20 s, so a reader
    # without the bound fails this test instead of hanging it.
    def keepalives() -> Iterator[bytes]:
        for _ in range(1000):
            time.sleep(0.02)
            yield (KEEPALIVE + "\n\n").encode()

    def leave_after_the_first_token(http: httpx2.Client) -> str:
        with open_chat_stream(http.stream, "/v1/chat", json={}) as response:
            return next(chat_answer_lines(response))

    for read in (lambda http: post_chat_stream(http.stream, "/v1/chat", json={}), leave_after_the_first_token):
        started = time.monotonic()
        with client(keepalives(), timeout=0.3) as http, pytest.raises(ChatStreamError) as failure:
            read(http)
        assert str(failure.value) == CHAT_STREAM_STALLED
        assert 0.3 <= time.monotonic() - started < 5.0


@pytest.mark.parametrize("timeout, bound", [(30, 30.0), (10, 10.0), (httpx2.Timeout(5, read=7), 7.0)])
def test_the_bound_is_the_read_timeout_the_request_was_sent_with(timeout, bound):
    with client(f"{FINAL}\n\n{DONE}\n\n", timeout=timeout) as http, http.stream("POST", "/v1/chat", json={}) as response:
        assert tier._read_timeout(response) == bound
    with client(f"{FINAL}\n\n{DONE}\n\n", timeout=30) as http, http.stream("POST", "/v1/chat", json={}, timeout=4) as response:
        assert tier._read_timeout(response) == 4.0


@pytest.mark.parametrize("timeout", [None, httpx2.Timeout(5, read=None)])
def test_a_request_without_a_read_timeout_is_refused_never_read_unbounded(timeout):
    with client(f"{FINAL}\n\n{DONE}\n\n", timeout=timeout) as http:
        with pytest.raises(ChatStreamError) as failure:
            post_chat_stream(http.stream, "/v1/chat", json={})
        assert str(failure.value) == "chat stream refused: the request has no read timeout to bound it"
        assert str(failure.value) == CHAT_STREAM_UNBOUNDED
        with http.stream("POST", "/v1/chat", json={}) as response, pytest.raises(ChatStreamError):
            next(chat_answer_lines(response))


# -- the two suites read chat streams through the reader ----------------------------------------

def _probe_verdict(monkeypatch, body: str, status: int = 200) -> None:
    """Run the probes' own citation test on one served stream: its assertions are the verdict."""
    calls: list[bool] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append(True)
        return httpx2.Response(status, content=body.encode())

    monkeypatch.setattr(probes.httpx2, "Client", lambda base_url, timeout: _REAL_CLIENT(
        transport=httpx2.MockTransport(handler), base_url=base_url, timeout=timeout))
    probes.test_live_citation_only_generation_is_not_accepted(
        ("http://agent.invalid", None), (None, None, None, calls), "/v1/chat", True, "alias-bullets", "", "accepted")


@pytest.mark.parametrize("shape, case", [
    ("main", "answer"), ("main", "answer_completions"), ("stream-first", "answer"), ("stream-first", "answer_progress"),
    ("stream-first", "answer_slow"), ("stream-first", "answer_slow_progress"),
])
def test_the_probe_passes_on_an_answered_stream_with_or_without_progress_frames(monkeypatch, shape, case):
    _probe_verdict(monkeypatch, recorded(shape, case)[1])


def test_the_probe_fails_on_a_stream_that_failed_or_is_not_whole(monkeypatch):
    with pytest.raises(ChatStreamError, match="^chat stream failed: error frame upstream_error$"):
        _probe_verdict(monkeypatch, recorded("stream-first", "failed_before_answer")[1])
    with pytest.raises(ChatStreamError, match="^chat stream failed: error frame upstream_error$"):
        _probe_verdict(monkeypatch, recorded("main", "failed_after_token")[1])
    with pytest.raises(AssertionError):  # the agent on main: a status, seen by the probe's own assertion
        _probe_verdict(monkeypatch, *reversed(recorded("main", "failed_before_answer")))
    answered = recorded("stream-first", "answer_slow_progress")[1]
    with pytest.raises(ChatStreamError, match="^chat stream malformed"):  # a second end mark
        _probe_verdict(monkeypatch, answered + "data: [DONE]\n\n")
    with pytest.raises(ChatStreamError, match="^chat stream malformed"):  # the end mark is missing
        _probe_verdict(monkeypatch, answered.replace("data: [DONE]\n\n", ""))
    # The probe's own expectation still decides an answered stream: another state is not accepted.
    with pytest.raises(AssertionError) as verdict:
        _probe_verdict(monkeypatch, answered.replace('"verification_state": "accepted"',
                                                     '"verification_state": "generation_incomplete"'))
    assert not isinstance(verdict.value, ChatStreamError)


@pytest.mark.parametrize("function, readers", [
    (probes.test_live_citation_only_generation_is_not_accepted, {"post_chat_stream(client.stream, path, json=body)": 1}),
    (probes.test_live_agent_disconnect_closes_upstream_then_next_request, {
        'open_chat_stream(client.stream, path, **request) if endpoint == "chat"': 1,
        'chat_answer_lines(response) if endpoint == "chat" else response.iter_lines()': 1,
        'post_chat_stream(client.stream, path, json=next_payload) if endpoint == "chat"': 1}),
    (tier.test_endpoint_outcomes_over_real_http, {
        'open_chat_stream(httpx2.stream, url + path, json=payload, timeout=30) if endpoint == "chat"': 1,
        'chat_answer_lines(response) if endpoint == "chat" else response.iter_lines()': 1,
        'post_chat_stream(httpx2.stream, url + path, json=payload, timeout=30)': 1}),
])
def test_every_chat_stream_of_the_two_suites_goes_through_the_reader(function, readers):
    # These three tests hold every streaming chat call of the load tier and the agent probes; the
    # other routes they call (the answer and console event streams) keep their own readers.
    source = inspect.getsource(function)
    for call, count in readers.items():
        assert source.count(call) == count, call
    assert '["choices"][0]' not in source and "json.loads(line[6:])" not in source
    for module in (probes, tier):
        text = inspect.getsource(module)
        streaming_chat = [name for name, value in vars(module).items()
                          if name.startswith("test_") and callable(value) and "/v1/chat" in inspect.getsource(value)]
        assert set(streaming_chat) <= {
            "test_live_citation_only_generation_is_not_accepted",
            "test_live_agent_disconnect_closes_upstream_then_next_request",
            "test_endpoint_outcomes_over_real_http"}, streaming_chat
        assert text.count("def iter_chat_chunks(") == (1 if module is tier else 0)
