"""Prompt packing preserves atomic code/table units.

Fixtures are original synthetic text. A cap that cuts a JCL statement mid-card would ship a
partial statement as a complete excerpt, so every test asserts whole units or explicit
omission, never suffix presence."""

from __future__ import annotations

import json

import httpx2
import pytest

from mainframe_rag.agent.answer import (
    _LEADING_MARKER,
    _TRUNCATED_SUFFIX,
    PromptBudgetExceeded,
    build_chat_messages,
    build_messages,
    parse_answer,
)
from mainframe_rag.agent.tokenizer import FallbackTokenizer, VllmTokenizer
from mainframe_rag.ingest.chunk import UnitSpan, units_for_text
from mainframe_rag.ingest.ibm_pdf import ParsedDoc
from mainframe_rag.ports import ChatMessage
from mainframe_rag.retrieve.query import SearchHit
from tests.fakes import settings_kw
from tests.helpers_agent_local import agent_client

# Three JCL statements; the second carries a `//  ` continuation card.
JCL_TEXT = (
    "//JOB1   JOB (ACCT),'TEST',CLASS=A\n"
    "//STEP1  EXEC PGM=IEFBR14\n"
    "//       PARM1=ALPHA,PARM2=BETA\n"
    "//STEP2  EXEC PGM=SORT"
)
JCL_STMT1 = "//JOB1   JOB (ACCT),'TEST',CLASS=A"
JCL_STMT2 = "//STEP1  EXEC PGM=IEFBR14\n//       PARM1=ALPHA,PARM2=BETA"
JCL_STMT3 = "//STEP2  EXEC PGM=SORT"

TABLE_TEXT = (
    "Command    Function\n"
    "D A,L      Display active units\n"
    "D U,,,ALL  Display all units\n"
    "V ONLINE   Vary device online"
)
TABLE_HEADER = "Command    Function"

REXX_TEXT = "/* REXX */\nsay 'hello';\nx = 1 + 2;\nsay x"


def _hit(text: str, chunk_type: str = "syntax", units=None, index: str = "c1", page: str = "1") -> SearchHit:
    """Shape-valid synthetic cite (`SA22-0000-00 ... p. 1-<page>`) so the
    citation-eligibility tests exercise the allowlist, not the shape gate."""
    kwargs = {}
    if units != "absent":
        kwargs["units"] = units
    cite = f"SA22-0000-00 Synthetic Reference, H, p. 1-{page}"
    return SearchHit(
        chunk_id=index,
        score=1.0,
        cite=cite,
        heading="H",
        text=text,
        doc_id="SA22-0000-00",
        title="Synthetic Reference",
        page_label=f"1-{page}",
        chunk_type=chunk_type,
        message_ids=(),
        **kwargs,
    )


# The per-excerpt source-metadata line these (product-less) fixture hits render.
_META_LEN = len("\nSource product: unknown; version: unknown")
_FRAME_LEN = len("<retrieved-excerpt>\n") + len("\n</retrieved-excerpt>")


def _excerpt_body(prepared, index: int = 1) -> str:
    user_text = prepared.messages[1].content
    marker = f"[{index}]"
    start = user_text.index(marker)
    end = user_text.index("\n</retrieved-excerpt>", start)
    return user_text[start:end]


# Per-chunk caps: whole units or explicit omission (fallback detector when no spans).


def test_per_chunk_cap_never_splits_jcl_statement():
    cap = len(JCL_STMT1) + 10  # mid-statement-2 by construction
    assert cap < len(JCL_STMT1) + 1 + len(JCL_STMT2)
    prepared = build_messages("q", [_hit(JCL_TEXT)], max_chunk_chars=cap)
    body = _excerpt_body(prepared)
    assert JCL_STMT1 in body
    assert "//STEP1" not in body  # no fragment of statement 2
    assert body.rstrip().endswith(_TRUNCATED_SUFFIX.strip())
    entry = prepared.evidence.entries[0]
    assert entry.truncated is True
    assert entry.units_total == 3
    assert entry.units_retained == 1
    assert entry.included_chars == len(JCL_STMT1)


def test_per_chunk_cap_keeps_table_header_and_whole_rows():
    cap = len(TABLE_HEADER) + 1 + len("D A,L      Display active units") + 6
    prepared = build_messages(
        "q", [_hit(TABLE_TEXT, chunk_type="table")], max_chunk_chars=cap
    )
    body = _excerpt_body(prepared)
    assert TABLE_HEADER in body
    assert "D A,L      Display active units" in body
    assert "D U,,," not in body
    entry = prepared.evidence.entries[0]
    assert (entry.units_total, entry.units_retained) == (4, 2)


def test_chunk_too_small_for_first_unit_is_omitted():
    prepared = build_messages("q", [_hit(JCL_TEXT)], max_chunk_chars=10)
    assert prepared.evidence.entries == ()
    assert prepared.evidence.omitted_indices == (1,)


def test_narrative_keeps_character_truncation():
    prose = "Background: " + "word " * 500
    prepared = build_messages(
        "q", [_hit(prose, chunk_type="narrative")], max_chunk_chars=100
    )
    body = _excerpt_body(prepared)
    assert body.rstrip().endswith(_TRUNCATED_SUFFIX.strip())
    entry = prepared.evidence.entries[0]
    assert (entry.units_total, entry.units_retained) == (0, 0)


def test_persisted_spans_drive_packing():
    spans = units_for_text(JCL_TEXT)
    assert len(spans) == 3
    assert all(isinstance(s, UnitSpan) for s in spans)
    hit = _hit(JCL_TEXT, units=tuple((s.start, s.end, s.kind) for s in spans))
    prepared = build_messages("q", [hit], max_chunk_chars=10000)
    entry = prepared.evidence.entries[0]
    assert entry.truncated is False
    assert (entry.units_total, entry.units_retained) == (3, 3)


# Total-budget remainder and tokenizer verification trims.


def test_budget_remainder_packs_whole_units_then_stops():
    lines = [f"//S{i:02d} EXEC PGM=P{i:02d},PARM=ABCDEFGHIJ" for i in range(12)]
    text = "\n".join(lines)
    lead = _hit("Intro sentence.", chunk_type="narrative", index="c0")
    hit = _hit(text, index="c1")
    lead_len = (
        len("[1] SA22-0000-00 Synthetic Reference, H, p. 1-1")
        + _META_LEN
        + _FRAME_LEN
        + 1
        + len("Intro sentence.")
    )
    full = len("[2] SA22-0000-00 Synthetic Reference, H, p. 1-1") + _META_LEN + _FRAME_LEN + 1 + len(text)
    room = lead_len + 300 + _FRAME_LEN  # remainder > 200 guard, but short of the full hit
    assert 200 < room - lead_len < full
    prepared = build_messages("q", [lead, hit], max_context_chars=room)
    assert prepared.evidence.omitted_indices == ()
    entry = prepared.evidence.entries[1]
    assert entry.truncated is True
    assert entry.units_total == 12
    assert 1 <= entry.units_retained < 12
    shipped = _excerpt_body(prepared, 2)[: -len(_TRUNCATED_SUFFIX)].splitlines()
    assert shipped[0].startswith("[2] ")
    assert shipped[1].startswith("Source product: ")
    assert shipped[2:] and all(line in lines for line in shipped[2:])


# Final budget compliance: raise, verify, or explicitly estimate.


class _HugeTokenizer:
    remote_confirmed = False

    def count_messages(self, messages, *, reasoning_effort=None) -> int:
        return 10**9


class _TwoPhaseTokenizer:
    """First count explodes (forces trims), later counts fit: evidence can
    empty while fixed content still fits — no raise, explicit estimate."""

    remote_confirmed = False

    def __init__(self):
        self.calls = 0

    def count_messages(self, messages, *, reasoning_effort=None) -> int:
        self.calls += 1
        return 10**9 if self.calls == 1 else 5


class _RemoteOkTokenizer:
    remote_confirmed = True

    def count_messages(self, messages, *, reasoning_effort=None) -> int:
        return 5


# Pinned to the budget the windows were drawn against, independent of app defaults.
_MECHANICS_BUDGET = {
    "llm_reserved_output_tokens": 1536,
    "llm_thinking_reserve_tokens_simple": 0,
    "llm_thinking_reserve_tokens_complex": 1000,
    "llm_max_chunk_tokens_narrative": 350,
}


def _tokenizer_settings(**overrides):
    from mainframe_rag.config import Settings

    return Settings(**settings_kw(**{**_MECHANICS_BUDGET, **overrides}))


@pytest.mark.parametrize("chat,order", [(False, "retrieval"), (True, "stable_cache")])
def test_final_recount_keeps_the_selected_reasoning_template(chat, order):
    """Removing the last excerpt still needs a count with this request's effort."""
    bodies = []

    def count(request):
        bodies.append(json.loads(request.content))
        return httpx2.Response(200, json={"count": 10**9 if len(bodies) == 1 else 10})

    with httpx2.Client(transport=httpx2.MockTransport(count)) as client:
        tokenizer = VllmTokenizer("http://synthetic/v1", "reasoning", client=client)
        source = [ChatMessage(role="user", content="Original synthetic question")] if chat else "Original synthetic question"
        build = build_chat_messages if chat else build_messages
        prepared = build(source, [_hit(JCL_TEXT)], tokenizer=tokenizer,
                         settings=_tokenizer_settings(), order=order, reasoning_effort="low")
    assert len(bodies) == 2
    assert all(body["chat_template_kwargs"] == {"reasoning_effort": "low", "enable_thinking": True}
               for body in bodies)
    assert bodies[-1]["messages"] == [message.model_dump() for message in prepared.messages]
    assert prepared.budget_verified
    assert all(entry.included_chars == 0 for entry in prepared.evidence.entries)


def test_budget_verification_resumes_after_a_transient_tokenize_failure():
    from mainframe_rag.agent.tokenizer import TOKENIZE_RETRY_AFTER_S

    now = [0.0]
    outage = [True]
    calls = []

    def count(request):
        calls.append(request)
        return httpx2.Response(503) if outage[0] else httpx2.Response(200, json={"count": 10})

    with httpx2.Client(transport=httpx2.MockTransport(count)) as client:
        tokenizer = VllmTokenizer("http://synthetic/v1", "reasoning", client=client, clock=lambda: now[0])
        settings = _tokenizer_settings()
        during = build_messages("Original synthetic question", [_hit(JCL_TEXT)],
                                tokenizer=tokenizer, settings=settings)
        outage[0] = False
        still_in_window = build_messages("Original synthetic question", [_hit(JCL_TEXT)],
                                         tokenizer=tokenizer, settings=settings)
        now[0] += TOKENIZE_RETRY_AFTER_S
        after = build_messages("Original synthetic question", [_hit(JCL_TEXT)],
                               tokenizer=tokenizer, settings=settings)
    assert (during.budget_verified, still_in_window.budget_verified, after.budget_verified) == (
        False, False, True,
    )
    assert len(calls) == 2  # the failed count, then the probe that verified


def test_irreducible_fixed_overflow_raises_before_generation():
    """The budget error carries counts, never content."""
    settings = _tokenizer_settings()
    with pytest.raises(PromptBudgetExceeded) as exc_info:
        build_messages(
            "q", [_hit(JCL_TEXT)], tokenizer=_HugeTokenizer(), settings=settings
        )
    assert exc_info.value.used > exc_info.value.limit
    assert JCL_STMT1 not in str(exc_info.value)


def test_zero_excerpts_but_fitting_fixed_returns_empty_manifest():
    settings = _tokenizer_settings()
    prepared = build_messages(
        "q", [_hit(JCL_TEXT)], tokenizer=_TwoPhaseTokenizer(), settings=settings
    )
    assert prepared.evidence.entries == ()
    assert prepared.evidence.omitted_indices == (1,)
    assert prepared.budget_verified is False


class _CharCountTokenizer:
    remote_confirmed = True

    def count_messages(self, messages, *, reasoning_effort=None) -> int:
        return sum(len(m.content) for m in messages)


def test_verify_trim_snaps_to_statement_boundary():
    lines = [f"//S{i:02d} EXEC PGM=P{i:02d},PARM=ABCDEFGHIJ" for i in range(12)]
    hit = _hit("\n".join(lines))
    tokenizer = _CharCountTokenizer()
    wide = _tokenizer_settings(llm_max_model_len=131072)
    full = tokenizer.count_messages(build_messages("q", [hit], tokenizer=tokenizer, settings=wide).messages)
    limit = full - 20  # a small overshoot lands inside the 12-statement body
    tight = _tokenizer_settings(llm_max_model_len=1536 + 128 + limit)
    prepared = build_messages("q", [hit], tokenizer=tokenizer, settings=tight, complexity="simple")
    assert prepared.budget_verified
    assert tokenizer.count_messages(prepared.messages) <= limit
    entry = prepared.evidence.entries[0]
    assert entry.truncated is True and 1 <= entry.units_retained < 12
    shipped = _supplied(prepared).removesuffix(_TRUNCATED_SUFFIX).splitlines()
    assert shipped and all(line in lines for line in shipped)

    # A prefix excerpt without atomic units (narrative prose) trims the same way.
    prose = _hit("Background sentence. " * 60, chunk_type="narrative", units=())
    full = tokenizer.count_messages(build_messages("q", [prose], tokenizer=tokenizer, settings=wide).messages)
    tight = _tokenizer_settings(llm_max_model_len=1536 + 128 + full - 20)
    trimmed = build_messages("q", [prose], tokenizer=tokenizer, settings=tight, complexity="simple")
    assert trimmed.budget_verified and trimmed.evidence.entries[0].truncated is True
    assert tokenizer.count_messages(trimmed.messages) <= full - 20
    _assert_offsets_reconstruct(trimmed, prose)


def test_budget_verified_only_for_a_real_tokenizer_measurement():
    unverified = build_messages("q", [_hit(JCL_TEXT)], max_chunk_chars=10000)
    assert unverified.budget_verified is False
    assert len(unverified.evidence.entries) == 1
    settings = _tokenizer_settings()
    estimated = build_messages("q", [_hit(JCL_TEXT)], tokenizer=FallbackTokenizer(), settings=settings)
    assert estimated.budget_verified is False
    confirmed = build_messages("q", [_hit(JCL_TEXT)], tokenizer=_RemoteOkTokenizer(), settings=settings)
    assert confirmed.budget_verified is True


# Manifest wiring: omitted units are not citation-eligible.


def test_wholly_omitted_chunk_is_not_citation_eligible():
    """Citations follow the retained manifest, not retrieval rank."""
    lead = _hit("Intro sentence.", chunk_type="narrative", index="c0", page="1")
    hit1 = _hit(JCL_TEXT, index="c1", page="2")
    hit2 = _hit(REXX_TEXT, index="c2", page="3")
    lead_len = (
        len("[1] SA22-0000-00 Synthetic Reference, H, p. 1-1")
        + _META_LEN
        + _FRAME_LEN
        + 1
        + len("Intro sentence.")
    )
    header1 = "[2] SA22-0000-00 Synthetic Reference, H, p. 1-2"
    room = lead_len + len(header1) + _META_LEN + _FRAME_LEN + 1 + len(JCL_TEXT) + 1 + 10
    prepared = build_messages("q", [lead, hit1, hit2], max_context_chars=room)
    assert prepared.evidence.omitted_indices == (3,)
    assert prepared.evidence.cite_for_index(3) is None
    parsed = parse_answer(
        f"Answer text [2] and [3].\n\nCitations:\n{hit1.cite}\n{hit2.cite}",
        prepared.evidence,
    )
    assert parsed.citations == [hit1.cite]
    # The omitted chunk's block line is rejected as unmapped (bracket
    # inference only runs when no explicit citation survived).
    assert parsed.cites_rejected_unmapped == 1


def test_chat_path_matches_single_turn_on_units():
    messages = [ChatMessage(role="user", content="How do I run the sort?")]
    for order in ("retrieval", "stable_cache"):
        prepared = build_chat_messages(
            messages,
            [_hit(JCL_TEXT)],
            max_chunk_chars=len(JCL_STMT1) + 10,
            order=order,
        )
        assert "//STEP1" not in prepared.messages[-1].content, order
        assert prepared.evidence.entries[0].units_retained == 1, order


# Explicit error contract: 422 on JSON/chat, error event on streams — and never a
# model call.


class _NeverLLM:
    def chat(self, *args, **kwargs):
        raise AssertionError("model must not be called on budget overflow")

    async def chat_stream(self, *args, **kwargs):
        raise AssertionError("model must not be called on budget overflow")
        yield {}


class _RouteOvershootTokenizer:
    remote_confirmed = False

    def count_messages(self, messages, *, reasoning_effort=None) -> int:
        return 10**9


def _route_search(qdrant, embedder, collection, query, product=None, version=None,
                  limit=8, *args, **kwargs):
    hit = _hit(JCL_TEXT, index="c1", page="2")
    return [hit], "identifier", {"embed_ms": 1}


@pytest.fixture
def budget_client(monkeypatch, synthetic_pdf, servable_representation_gate):

    with agent_client(
        monkeypatch, llm=_NeverLLM(), search=_route_search,
        tokenizer=_RouteOvershootTokenizer(),
    ) as c:
        yield c


@pytest.mark.parametrize(
    "surface", ["answer-json", "answer-stream", "chat-stream"]
)
def test_budget_overflow_reports_the_fixed_contract_per_surface(budget_client, surface):
    import json

    if surface == "answer-json":
        resp = budget_client.post("/v1/answer", json={"query": "IEA500I"})
        assert resp.status_code == 422
        assert resp.json() == {
            "code": "prompt_budget_exceeded",
            "message": "prompt exceeds the model token budget",
        }
        resp = budget_client.post(
            "/v1/chat", json={"messages": [{"role": "user", "content": "IEA500I"}]}
        )
        assert resp.status_code == 422
        assert resp.json()["code"] == "prompt_budget_exceeded"
    elif surface == "answer-stream":
        resp = budget_client.post("/v1/answer?stream=true", json={"query": "IEA500I"})
        assert resp.status_code == 200
        names = [line[7:].strip() for line in resp.text.splitlines()
                 if line.startswith("event: ")]
        assert "error" in names and "final" not in names
    else:
        resp = budget_client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "IEA500I"}], "stream": True},
        )
        assert resp.status_code == 200
        frames = [line.strip() for line in resp.text.splitlines() if line.startswith("data: ")]
        assert len(frames) == 2
        assert json.loads(frames[0][6:])["error"]["code"] == "upstream_error"
        assert frames[1] == "data: [DONE]"


# Ingest and storage round-trip: span emission, payload persistence, parsing.


def test_make_chunks_emits_unit_spans_for_structured_and_prose():
    from mainframe_rag.ingest.chunk import UNIT_ATOMIC, make_chunks

    parsed = ParsedDoc(
        path="manual.pdf",
        doc_id="SC14-7315-70",
        sha256="abc123",
        vendor="IBM",
        product="z/OS",
        version="3.2",
        title="Sample Manual",
        page_count=1,
    )
    chunks_jcl = make_chunks(parsed, [JCL_TEXT], ["1-1"])
    assert len(chunks_jcl) == 1
    assert chunks_jcl[0].units is not None
    assert len(chunks_jcl[0].units) == 3
    assert all(u.kind == UNIT_ATOMIC for u in chunks_jcl[0].units)

    prose = "Alpha narrative paragraph. Beta sentence here."
    chunks_prose = make_chunks(parsed, [prose], ["1-1"])
    assert len(chunks_prose) == 1
    assert chunks_prose[0].units == ()


def test_upsert_chunks_persists_units_only_when_present():
    from mainframe_rag.config import Settings
    from mainframe_rag.ingest.chunk import Chunk, UnitSpan
    from mainframe_rag.ingest.qdrant_io import upsert_chunks

    class _Recorder:
        def __init__(self):
            self.points = []

        def upsert(self, collection_name, *, points, wait=True):
            self.points.extend(points)
            return True

    parsed = ParsedDoc(
        path="manual.pdf",
        doc_id="SC14-7315-70",
        sha256="abc123",
        vendor="IBM",
        product="z/OS",
        version="3.2",
        title="Sample Manual",
        page_count=1,
    )
    chunk_structured = Chunk(
        chunk_id="00000000-0000-0000-0000-000000000001",
        doc_id="SC14-7315-70",
        heading_path="H",
        page_start=1,
        page_label="1-1",
        chunk_type="syntax",
        text=JCL_TEXT,
        message_ids=[],
        members=[],
        ordinal=0,
        units=(UnitSpan(0, len(JCL_STMT1), "atomic"),),
    )
    chunk_prose = Chunk(
        chunk_id="00000000-0000-0000-0000-000000000002",
        doc_id="SC14-7315-70",
        heading_path="H",
        page_start=1,
        page_label="1-1",
        chunk_type="narrative",
        text="Some prose",
        message_ids=[],
        members=[],
        ordinal=1,
        units=(),
    )
    vectors = [
        ([0.1] * 4, ([1], [1.0])),
        ([0.1] * 4, ([1], [1.0])),
    ]
    client = _Recorder()
    settings = Settings(**settings_kw())
    upsert_chunks(client, settings, parsed, [chunk_structured, chunk_prose], vectors)

    assert len(client.points) == 2
    assert client.points[0].payload["units"] == [[0, len(JCL_STMT1), "atomic"]]
    assert "units" not in client.points[1].payload


def test_parse_unit_spans_fail_closed():
    from mainframe_rag.retrieve.query import _parse_unit_spans

    assert _parse_unit_spans(None) is None
    assert _parse_unit_spans("not a list") is None
    assert _parse_unit_spans([[0, 10, "atomic"]]) == ((0, 10, "atomic"),)
    assert _parse_unit_spans([[0, 10, "prose"]]) == ((0, 10, "prose"),)
    assert _parse_unit_spans([[0, 10]]) is None
    assert _parse_unit_spans([[0, 10, "invalid"]]) is None
    assert _parse_unit_spans([[-1, 10, "atomic"]]) is None
    assert _parse_unit_spans([[10, 5, "atomic"]]) is None
    # bool is an int subclass and is still refused.
    assert _parse_unit_spans([[True, 10, "atomic"]]) is None


class _DenseTokenizer:
    """Remote-style counter that sees ~1 token per char: far denser than
    the word-count estimator, as for numeric/table-heavy excerpts."""

    remote_confirmed = True

    def count_messages(self, messages, *, reasoning_effort=None) -> int:
        return sum(len(m.content) for m in messages)


def test_estimator_drift_trims_past_four_rounds_instead_of_refusing():
    """PromptBudgetExceeded means nothing is left to trim, never that rounds ran out; the
    surviving manifest still fits and is non-empty."""
    settings = _tokenizer_settings(
        llm_max_model_len=4096,
        llm_reserved_output_tokens=800,
        llm_token_safety_margin=64,
    )
    body = "\n".join(f"R{i:02d}  {i * 4096:08X}  {i * 77:06d}" for i in range(40))
    hits = [_hit(body, chunk_type="table", index=f"c{n}", page=str(n)) for n in range(1, 9)]
    prepared = build_messages(
        "which table", hits, tokenizer=_DenseTokenizer(), settings=settings,
        complexity="simple",
    )
    assert prepared.budget_verified is True
    assert 1 <= len(prepared.evidence.entries) < 8
    limit = 4096 - 800 - settings.llm_thinking_reserve_tokens_simple - 64
    assert _DenseTokenizer().count_messages(prepared.messages) <= limit


class _FixedTokenizer:
    """Remote-style counter that answers one fixed count and records each call."""

    remote_confirmed = True

    def __init__(self, count: int) -> None:
        self.count, self.calls = count, 0

    def count_messages(self, messages, *, reasoning_effort=None) -> int:
        self.calls += 1
        return self.count


_WIDEST = {"llm_max_model_len": 1_048_576, "llm_reserved_output_tokens": 65_536,
           "llm_thinking_reserve_tokens_simple": 65_536, "llm_token_safety_margin": 1024}


def test_the_budget_at_the_window_and_reserve_ceilings_fills_the_window_exactly():
    """1,048,576 - 65,536 - 65,536 - 1,024 = 916,480 prompt tokens; the cap sent beside a
    verified prompt of that size ends the request at the window minus the margin."""
    from mainframe_rag.agent.answer_core import _output_cap

    settings = _tokenizer_settings(**_WIDEST)
    prepared = build_messages("q", [_hit(JCL_TEXT)], tokenizer=_FixedTokenizer(916_480),
                              settings=settings, complexity="simple")
    assert (prepared.budget_verified, prepared.prompt_tokens) == (True, 916_480)
    cap = _output_cap(settings, "simple", prepared)
    assert cap == 131_072 and prepared.prompt_tokens + cap + 1024 == 1_048_576


def test_reserves_above_the_window_refuse_the_request_not_the_start():
    """No start-up rule relates the window to the reserves: the request gets the fixed
    budget error, as below the old ceilings."""
    settings = _tokenizer_settings(**{**_WIDEST, "llm_max_model_len": 65_536})
    with pytest.raises(PromptBudgetExceeded):
        build_messages("q", [_hit(JCL_TEXT)], tokenizer=_FixedTokenizer(200),
                       settings=settings, complexity="simple")


def _verify_limit(settings) -> int:
    return (settings.llm_max_model_len - settings.llm_reserved_output_tokens
            - settings.llm_thinking_reserve_tokens_simple - settings.llm_token_safety_margin)


def _passages(count: int) -> list[SearchHit]:
    return [_hit(f"Synthetic passage {n}. " * 20, chunk_type="narrative", index=f"c{n}", page=str(n))
            for n in range(1, count + 1)]


class _SequenceTokenizer:
    """Remote-style counter that answers the given counts in order, the last one repeating."""

    remote_confirmed = True

    def __init__(self, *counts: int) -> None:
        self.counts, self.calls = list(counts), 0

    def count_messages(self, messages, *, reasoning_effort=None) -> int:
        self.calls += 1
        return self.counts[min(self.calls, len(self.counts)) - 1]


def test_a_count_that_never_falls_ends_after_three_rounds_that_did_not_fall():
    """The first count, three that are not lower, then the one confirming count of a loop
    whose rounds ran out, and its refusal; the bound (4 + 2n rounds) is not reached."""
    from mainframe_rag.agent.answer import _trim_round_limit

    settings = _tokenizer_settings()
    tokenizer = _FixedTokenizer(_verify_limit(settings) + 1)
    with pytest.raises(PromptBudgetExceeded):
        build_messages("q", _passages(6), tokenizer=tokenizer, settings=settings, complexity="simple")
    assert tokenizer.calls == 1 + 3 + 1 < _trim_round_limit(6) + 1


def test_a_count_that_rises_once_then_falls_packs_what_the_loop_packed_without_the_early_exit(
    monkeypatch,
):
    """One count-source switch can raise a count once; the loop still converges, to the
    prompt it reaches with the early exit switched off."""
    from mainframe_rag.agent import answer

    settings = _tokenizer_settings()
    limit = _verify_limit(settings)
    counts = (limit + 900, limit + 1500, limit + 300, limit - 10)

    def pack():
        tokenizer = _SequenceTokenizer(*counts)
        prepared = build_messages("q", _passages(6), tokenizer=tokenizer, settings=settings,
                                  complexity="simple")
        return prepared, tokenizer.calls

    with_exit, calls = pack()
    monkeypatch.setattr(answer, "_MAX_NOT_FALLING_ROUNDS", 10**6)
    without_exit, calls_without = pack()
    assert (with_exit.budget_verified, with_exit.prompt_tokens, calls) == (True, limit - 10, 4)
    assert ([m.content for m in with_exit.messages], calls) == (
        [m.content for m in without_exit.messages], calls_without)


# Requested-passage range selection with truthful source offsets.


def _entry(code: str, body_chars: int, fill: str = "alpha ") -> str:
    explanation = (fill * (body_chars // len(fill) + 1))[:body_chars].rstrip()
    return f"{code} Synthetic message text.\nExplanation: {explanation}"


def _spans_for(parts: list[str]) -> tuple[tuple[int, int, str], ...]:
    out, pos = [], 0
    for part in parts:
        out.append((pos, pos + len(part), "atomic"))
        pos += len(part) + 2
    return tuple(out)


def _message_hit(parts: list[str], index: str = "m1", units=None) -> SearchHit:
    text = "\n\n".join(parts)
    return _hit(
        text,
        chunk_type="message",
        units=_spans_for(parts) if units is None else units,
        index=index,
    )


def _supplied(prepared, index: int = 1) -> str:
    # Drop the `[i] cite` and `Source product:` lines; the rest is the shipped body.
    return _excerpt_body(prepared, index).split("\n", 2)[2]


def _assert_offsets_reconstruct(prepared, hit, index: int = 1) -> None:
    entry = next(e for e in prepared.evidence.entries if e.prompt_index == index)
    source = hit.text.strip()
    expected = (
        (_LEADING_MARKER if entry.start_char > 0 else "")
        + source[entry.start_char : entry.included_chars]
        + (_TRUNCATED_SUFFIX if entry.included_chars < len(source) else "")
    )
    assert _supplied(prepared, index) == expected
    assert entry.truncated == (entry.start_char > 0 or entry.included_chars < len(source))


TWO_ENTRIES = [_entry("ABC100I", 2550), _entry("ABC200E", 800, "bravo ")]


@pytest.mark.parametrize("tokenized", [False, True])
def test_requested_later_entry_is_supplied_not_unrelated_prefix(tokenized):
    hit = _message_hit(TWO_ENTRIES)
    assert len(hit.text) > 3400 and hit.text.index("ABC200E") > 2500
    kwargs = (
        {"tokenizer": FallbackTokenizer(), "settings": _tokenizer_settings()}
        if tokenized
        else {}
    )
    prepared = build_messages("What does ABC200E mean?", [hit], **kwargs)
    shipped = _supplied(prepared)
    assert shipped.startswith(_LEADING_MARKER + "ABC200E Synthetic message text.")
    assert "ABC100I" not in shipped
    assert TWO_ENTRIES[1] in shipped
    entry = prepared.evidence.entries[0]
    assert entry.start_char == hit.text.index("ABC200E")
    assert entry.units_total == 2 and entry.units_retained == 1
    _assert_offsets_reconstruct(prepared, hit)


def test_unrequested_and_unmatched_queries_keep_prefix_behavior():
    hit = _message_hit(TWO_ENTRIES)
    for query in ("q", "What does ABC300I mean?", "What does ABC100I mean?"):
        prepared = build_messages(query, [hit])
        entry = prepared.evidence.entries[0]
        assert entry.start_char == 0, query
        assert _supplied(prepared).startswith("ABC100I"), query
        assert "ABC200E" not in _supplied(prepared), query
        _assert_offsets_reconstruct(prepared, hit)


def test_incidental_mention_is_not_an_entry_heading():
    parts = [
        _entry("ABC100I", 1400) + " See also ABC200E for details.",
        _entry("ABC150W", 1300),
        _entry("ABC200E", 500, "bravo "),
    ]
    hit = _message_hit(parts)
    prepared = build_messages("ABC200E", [hit], max_chunk_chars=2200)
    assert parts[2] in _supplied(prepared)
    entry = prepared.evidence.entries[0]
    assert entry.start_char > 0
    _assert_offsets_reconstruct(prepared, hit)
    # A near-miss identifier (longer token) is not a heading either.
    near = _message_hit([_entry("ABC2001E", 1800), _entry("ABC200E", 400, "bravo ")])
    prepared = build_messages("ABC200E", [near], max_chunk_chars=1500)
    assert near.text.index("ABC200E Synthetic") == prepared.evidence.entries[0].start_char


def test_multiple_requested_identifiers_share_one_contiguous_range():
    parts = [_entry("ABC050I", 1500), _entry("ABC100I", 500), _entry("ABC200E", 500, "bravo ")]
    hit = _message_hit(parts)
    prepared = build_messages("ABC100I and ABC200E", [hit], max_chunk_chars=1400)
    shipped = _supplied(prepared)
    assert parts[1] in shipped and parts[2] in shipped
    assert "ABC050I" not in shipped
    _assert_offsets_reconstruct(prepared, hit)


def test_unfittable_entry_is_omitted_explicitly():
    hit = _message_hit([_entry("ABC100I", 3400)])
    prepared = build_messages("ABC100I", [hit], max_chunk_chars=1000)
    assert prepared.evidence.entries == ()
    assert prepared.evidence.omitted_indices == (1,)
    assert prepared.evidence.cite_for_index(1) is None


def test_chat_path_supplies_requested_later_entry():
    hit = _message_hit(TWO_ENTRIES)
    prepared = build_chat_messages(
        [ChatMessage(role="user", content="What does ABC200E mean?")], [hit]
    )
    body = prepared.messages[-1].content
    assert TWO_ENTRIES[1] in body and "ABC100I" not in body
    assert prepared.evidence.entries[0].start_char == hit.text.index("ABC200E")


class _OvershootTokenizer:
    remote_confirmed = False

    def __init__(self, over_rounds: int):
        self.left = over_rounds

    def count_messages(self, messages, *, reasoning_effort=None) -> int:
        if self.left > 0 and "[1] " in messages[-1].content:
            self.left -= 1
            return 6528 + 150
        return 5


def test_offsets_reconstruct_exactly_after_every_trim_round():
    settings = _tokenizer_settings(llm_max_model_len=8192)
    parts = [_entry("ABC100I", 600), _entry("ABC200E", 1200, "bravo "), _entry("ABC300I", 400)]
    hit = _message_hit(parts)
    outcomes = []
    for rounds in (1, 2, 3, 50):
        prepared = build_messages(
            "ABC200E",
            [hit],
            tokenizer=_OvershootTokenizer(rounds),
            settings=settings,
            max_chunk_chars=1500,
        )
        entries = prepared.evidence.entries
        if not entries:
            assert prepared.evidence.omitted_indices == (1,)
            outcomes.append("omitted")
            continue
        _assert_offsets_reconstruct(prepared, hit)
        # The requested entry is whole whenever the excerpt survives.
        assert parts[1] in _supplied(prepared)
        outcomes.append(entries[0].included_chars)
    assert outcomes[-1] == "omitted"  # persistent overshoot omits the excerpt, never cuts the entry


def test_prose_cut_ends_on_sentence_boundary():
    tail = " Applies to all devices."
    lead = "Run the utility during the nightly maintenance window on every system. " * 3
    text = lead + "Use FAST=YES only when recovery mode is disabled." + tail
    hit = _hit(text, chunk_type="narrative", units=())
    cap = len(lead) + len("Use FAST=YES")
    prepared = build_messages("q", [hit], max_chunk_chars=cap, max_chunk_chars_narrative=cap)
    shipped = _supplied(prepared)
    assert "FAST=YES" not in shipped
    assert shipped.removesuffix(_TRUNCATED_SUFFIX).endswith("window on every system.")
    _assert_offsets_reconstruct(prepared, hit)


def test_prose_cut_never_separates_assertion_from_its_qualifier():
    lead = "Run the utility during the nightly maintenance window on every system. " * 3
    text = lead + "Use FAST=YES. However, do not use it when recovery mode is enabled. More."
    hit = _hit(text, chunk_type="narrative", units=())
    cap = len(lead) + len("Use FAST=YES. However")
    prepared = build_messages("q", [hit], max_chunk_chars=cap, max_chunk_chars_narrative=cap)
    assert "FAST=YES" not in _supplied(prepared)
    prepared = build_messages("q", [hit], max_chunk_chars=len(text) + 5)
    assert "However, do not use it" in _supplied(prepared)


def test_malformed_unit_spans_fall_back_without_inventing_anchors():
    overlapping = ((0, 3000, "atomic"), (10, 20, "atomic"))
    hit = _message_hit(TWO_ENTRIES, units=overlapping)
    prepared = build_messages("ABC200E", [hit])
    entry = prepared.evidence.entries[0]
    assert entry.start_char == 0 and entry.included_chars <= 3000
    _assert_offsets_reconstruct(prepared, hit)


def _chunker_hits(text: str, heading: str) -> list[SearchHit]:
    from pathlib import Path

    from mainframe_rag.ingest.chunk import make_chunks

    parsed = ParsedDoc(
        path=Path("synthetic.pdf"),
        sha256="deadbeef",
        doc_id="SA99-0000-00",
        title=heading,
        toc=((1, heading, 1),),
        page_count=1,
    )
    return [
        SearchHit(
            chunk_id=f"k{c.ordinal}",
            score=1.0,
            cite="SA99-0000-00 Synthetic Codes, H, p. 1-1",
            heading=heading,
            text=c.text,
            doc_id="SA99-0000-00",
            title="Synthetic Codes",
            page_label="1-1",
            chunk_type=c.chunk_type,
            message_ids=(),
            units=tuple((u.start, u.end, u.kind) for u in c.units or ()),
        )
        for c in make_chunks(parsed, [text])
    ]


def test_current_chunker_fixture_supplies_requested_code_entry():
    entries = [
        f"0C{n}\nExplanation:\n" + ("Synthetic condition text for this code. " * 12)
        for n in range(1, 10)
    ]
    heading = "System completion codes"
    hits = _chunker_hits(heading + "\n\n" + "\n\n".join(entries), heading)
    target = next(h for h in hits if "\n0C9\n" in f"\n{h.text}")
    assert target.text.index("0C9") > 600  # a later entry in its chunk
    prepared = build_messages("abend code 0C9", [target], max_chunk_chars=900)
    assert "0C9\nExplanation:" in _supplied(prepared)
    _assert_offsets_reconstruct(prepared, target)


# Supplied-evidence projection.


def test_projection_equals_shipped_slice_non_prefix_and_omits_unsupplied():
    filler = "Synthetic condition text for this code. " * 12
    sections = [f"{code}\nExplanation:\n{filler}" for code in ("0C4", "0C7", "0C9")]
    hit = _hit("\n".join(sections), chunk_type="narrative")
    tail = _hit("Another chunk.", chunk_type="narrative", index="c9", page="9")
    prepared = build_messages("What is 0C9?", [hit, tail], max_chunk_chars=300)
    item = prepared.supplied[0]
    entry = prepared.evidence.entries[0]
    source = hit.text.strip()
    assert item.text == source[entry.start_char : entry.included_chars]
    assert (item.start_char, item.end_char) == (entry.start_char, entry.included_chars)
    assert item.truncated_start == (item.start_char > 0)
    assert item.truncated_end is True
    assert item.text in prepared.messages[1].content
    assert [e.index for e in prepared.supplied] == [
        e.prompt_index for e in prepared.evidence.entries
    ]
    omitted = set(prepared.evidence.omitted_indices)
    assert omitted.isdisjoint(e.index for e in prepared.supplied)


def _depth_hits(n: int, per_doc: int, chars: int) -> list[SearchHit]:
    """Narrative hits, `per_doc` per manual, each with its own shape-valid cite (page = label)."""
    hits = []
    for i in range(1, n + 1):
        doc = f"SA22-{(i - 1) // per_doc:04d}-00"
        sentence = f"Synthetic step {i} applies to the operator procedure. "
        text = (sentence * (chars // len(sentence) + 1))[:chars].strip()
        hits.append(_hit(text, chunk_type="narrative", index=f"c{i}", page=str(i)).model_copy(
            update={"doc_id": doc, "cite": f"{doc} Synthetic Reference, H, p. 1-{i}"}))
    return hits


@pytest.mark.parametrize("window", [32768, 262144])
@pytest.mark.parametrize("complexity", ["simple", "complex"])
@pytest.mark.parametrize("chat", [False, True])
def test_depth_16_by_5_packs_every_excerpt_under_the_default_window(chat, complexity, window):
    """Worst case: sixteen 4,000-character excerpts under the 32,768-token and default windows
    pack whole in label order 1..16 inside the verify limit; a two-digit label cites normally."""
    from mainframe_rag.config import Settings

    settings = Settings(**settings_kw(llm_max_model_len=window))
    assert (settings.answer_hit_limit, settings.retrieve_max_chunks_per_doc) == (16, 5)
    chunk = settings.prompt_max_chunk_chars
    hits = _depth_hits(16, settings.retrieve_max_chunks_per_doc, chunk)
    kwargs = {
        "max_chunk_chars": chunk, "tokenizer": FallbackTokenizer(), "settings": settings,
        "complexity": complexity,
        "max_chunk_chars_narrative": (
            settings.prompt_max_chunk_chars_complex if complexity == "complex" else None),
    }
    if chat:
        history = [ChatMessage(role=role, content="p" * settings.chat_max_prior_turn_chars)
                   for role in ("user", "assistant") * 2]
        prepared = build_chat_messages(
            [*history, ChatMessage(role="user", content="What does the operator do?")],
            hits, **kwargs)
    else:
        prepared = build_messages("What does the operator do?", hits, **kwargs)
    verify_limit = (settings.llm_max_model_len - settings.llm_reserved_output_tokens
                    - settings.llm_thinking_reserve_tokens_simple - settings.llm_token_safety_margin)
    assert prepared.prompt_tokens is not None and prepared.prompt_tokens <= verify_limit
    assert [e.prompt_index for e in prepared.evidence.entries] == list(range(1, 17))
    assert not any(e.truncated for e in prepared.evidence.entries)
    assert prepared.evidence.omitted_indices == ()
    assert all(f"[{i}]" in prepared.messages[-1].content for i in (1, 9, 16))
    parsed = parse_answer(
        f"Run the procedure [16].\n\nCitations:\n- {hits[15].cite}\n- {hits[8].cite}\n",
        prepared.evidence)
    assert parsed.citations == [hits[15].cite, hits[8].cite]
    supplied = prepared.supplied
    assert [s.index for s in supplied] == list(range(1, 17))
    assert all(len(s.text) == chunk and not s.text_clipped for s in supplied)
    assert sum(len(s.text) for s in supplied) == 16 * chunk == 64000


@pytest.mark.parametrize(("hit_limit", "total"), [
    (1, 48000), (8, 48000), (9, 54000), (16, 96000), (32, 192000)])
def test_supplied_evidence_total_scales_with_the_hit_limit(hit_limit, total):
    """The supplied-evidence text total is max(48000, 6000 x answer_hit_limit);
    48,000 up to 8 hits."""
    from mainframe_rag.agent.answer import supplied_evidence_max_chars

    assert supplied_evidence_max_chars(hit_limit) == total


@pytest.mark.parametrize(("hit_limit", "kept_whole"), [(8, 6), (16, 12)])
def test_the_projection_total_follows_the_bound_hit_limit(hit_limit, kept_whole):
    """With 8,000-character excerpts, 48,000 keeps six whole at hit limit 8 and 96,000 twelve at
    16; past the total entries stay with empty, flagged text. Neighbour expansion is off here."""
    from mainframe_rag.agent.answer import SUPPLIED_EXCERPT_MAX_CHARS
    from mainframe_rag.config import Settings

    settings = Settings(**settings_kw(answer_hit_limit=hit_limit, llm_max_model_len=131072,
                                      answer_expand_enabled=False))
    hits = _depth_hits(16, 5, SUPPLIED_EXCERPT_MAX_CHARS)
    prepared = build_messages("What does the operator do?", hits, tokenizer=FallbackTokenizer(),
                              settings=settings, max_chunk_chars=SUPPLIED_EXCERPT_MAX_CHARS)
    supplied = prepared.supplied
    assert [s.index for s in supplied] == list(range(1, 17))
    assert all(len(s.text) == SUPPLIED_EXCERPT_MAX_CHARS and not s.text_clipped
               for s in supplied[:kept_whole])
    assert all(s.text == "" and s.text_clipped for s in supplied[kept_whole:])


class _DenseTokenizer:
    """A server count of 2.5 characters per token: far denser than the
    estimator prices this text, so the verification loop must trim."""

    remote_confirmed = True

    def count_messages(self, messages, *, reasoning_effort=None) -> int:
        return int(sum(len(m.content) for m in messages) / 2.5)


@pytest.mark.parametrize("chat", [False, True])
def test_depth_16_trims_the_tail_when_the_server_counts_denser(chat):
    """Trims drop from the tail only: kept labels stay contiguous from 1, each dropped label is
    listed as omitted, and nothing is refused."""
    from mainframe_rag.config import Settings

    settings = Settings(**settings_kw(llm_max_model_len=32768))
    chunk = settings.prompt_max_chunk_chars
    hits = _depth_hits(16, settings.retrieve_max_chunks_per_doc, chunk)
    kwargs = {"max_chunk_chars": chunk, "tokenizer": _DenseTokenizer(), "settings": settings}
    question = "What does the operator do?"
    prepared = (build_chat_messages([ChatMessage(role="user", content=question)], hits, **kwargs)
                if chat else build_messages(question, hits, **kwargs))
    verify_limit = (settings.llm_max_model_len - settings.llm_reserved_output_tokens
                    - settings.llm_thinking_reserve_tokens_simple - settings.llm_token_safety_margin)
    assert prepared.budget_verified is True
    assert prepared.prompt_tokens is not None and prepared.prompt_tokens <= verify_limit
    kept = [e.prompt_index for e in prepared.evidence.entries]
    assert 8 <= len(kept) < 16
    assert kept == list(range(1, len(kept) + 1))
    assert prepared.evidence.omitted_indices == tuple(range(len(kept) + 1, 17))


def _with_neighbours(hits: list[SearchHit], count: int, chars: int) -> list[SearchHit]:
    """'hits' then 'count' neighbour hits, as the expansion stage appends them."""
    from mainframe_rag.retrieve.query import NeighbourHit

    extra = _depth_hits(len(hits) + count, 5, chars)[len(hits):]
    return hits + [NeighbourHit(**hit.model_dump(), neighbour_of=hits[n % len(hits)].chunk_id)
                   for n, hit in enumerate(extra)]


@pytest.mark.parametrize(("expand", "hit_limit", "offered", "kept_whole"), [
    (False, 16, 20, 12), (True, 16, 20, 15), (True, 16, 10, 10), (False, 16, 10, 10),
    (True, 8, 6, 6), (True, 8, 20, 15),
])
def test_the_projection_total_follows_the_offered_count_with_expansion_on(
    expand, hit_limit, offered, kept_whole
):
    """On, the total is sized from the hits offered when they exceed answer_hit_limit (20 offered:
    120,000 chars keep fifteen 8,000-char excerpts); off, max(48000, 6000 x answer_hit_limit)."""
    from mainframe_rag.agent.answer import SUPPLIED_EXCERPT_MAX_CHARS
    from mainframe_rag.config import Settings

    settings = Settings(**settings_kw(answer_hit_limit=hit_limit, answer_expand_enabled=expand,
                                      llm_max_model_len=262144))
    hits = _with_neighbours(_depth_hits(4, 5, SUPPLIED_EXCERPT_MAX_CHARS), offered - 4,
                            SUPPLIED_EXCERPT_MAX_CHARS)
    prepared = build_messages("What does the operator do?", hits, tokenizer=FallbackTokenizer(),
                              settings=settings, max_chunk_chars=SUPPLIED_EXCERPT_MAX_CHARS)
    supplied = prepared.supplied
    assert [s.index for s in supplied] == list(range(1, offered + 1))
    assert [not s.text_clipped for s in supplied] == [n < kept_whole for n in range(offered)]


def _in_lines(hits: list[SearchHit]) -> list[SearchHit]:
    """The same hits with one sentence a line, the same length: as manual text is laid out."""
    return [hit.model_copy(update={"text": hit.text.replace(". ", ".\n")}) for hit in hits]


@pytest.mark.parametrize(("switches", "counted"), [
    ({}, 16),
    ({"answer_expand_enabled": True}, 40),
    ({"research_mode_enabled": True, "request_deadline_s": 270.0}, 40),
    ({"tool_research_enabled": True, "tool_research_tools": "manuals_search",
      "request_deadline_s": 270.0}, 40),
])
def test_one_rule_sizes_the_projection_for_every_stage_that_appends_hits(switches, counted):
    """Neighbour expansion, research mode and tool research each size the supplied-evidence
    total from the hits offered to packing; with none on it is the answer hit limit. Forty
    6,000-character excerpts keep their text under any of the three and sixteen with none."""
    from mainframe_rag.config import Settings

    settings = Settings(**settings_kw(llm_max_model_len=262144,
                                      **{"answer_expand_enabled": False, **switches}))
    hits = _in_lines(_depth_hits(40, 5, 6000))
    prepared = build_messages("What does the operator do?", hits, tokenizer=_QuarterTokenizer(),
                              settings=settings, max_chunk_chars=6000)
    assert [s.index for s in prepared.supplied] == list(range(1, 41))
    assert [bool(s.text) and not s.text_clipped for s in prepared.supplied] == [
        n < counted for n in range(40)]


class _QuarterTokenizer:
    """A server count of four characters per token, in one pass over the messages."""

    remote_confirmed = True

    def count_messages(self, messages, *, reasoning_effort=None) -> int:
        return sum(len(m.content) for m in messages) // 4


@pytest.mark.parametrize("expand", [False, True])
@pytest.mark.parametrize("stage", ["research_mode", "tool_research"])
@pytest.mark.parametrize(("cap", "window"), [(24, 262144), (25, 262144), (40, 262144),
                                             (64, 262144), (64, 49152)])
def test_hits_a_search_stage_appended_keep_their_text_in_the_projection(cap, window, stage, expand):
    """One rule for every stage that appends hits (neighbour expansion, research mode, tool
    research): while one is on, the projection total is sized from the hits offered to
    packing. With the packed cap at any accepted value and excerpts at the 4,000-character
    packing cap, every supplied entry keeps its whole text; what the window trims is listed
    as omitted. No entry is supplied with empty text. Only the stage under test is on."""
    from mainframe_rag.config import Settings

    mode = ({"research_mode_enabled": True} if stage == "research_mode" else
            {"tool_research_enabled": True, "tool_research_tools": "manuals_search"})
    settings = Settings(**settings_kw(answer_expand_enabled=expand, llm_max_model_len=window,
                                      research_max_packed_excerpts=cap,
                                      request_deadline_s=270.0, **mode))
    assert settings.answer_hit_limit == 16 and settings.prompt_max_chunk_chars == 4000
    chunk = settings.prompt_max_chunk_chars
    # Sixteen first-round hits and what the stage's searches appended up to the cap; with
    # expansion on, four neighbours as well.
    hits = _depth_hits(cap, settings.retrieve_max_chunks_per_doc, chunk)
    if expand:
        hits = _with_neighbours(hits, 4, chunk)
    hits = _in_lines(hits)
    prepared = build_chat_messages(
        [ChatMessage(role="user", content="What does the operator do?")], hits,
        max_chunk_chars=chunk, tokenizer=_QuarterTokenizer(), settings=settings)
    supplied = prepared.supplied
    kept = [entry.prompt_index for entry in prepared.evidence.entries]
    assert [s.index for s in supplied] == kept == list(range(1, len(kept) + 1))
    assert prepared.evidence.omitted_indices == tuple(range(len(kept) + 1, len(hits) + 1))
    for entry in supplied:
        source = hits[entry.index - 1].text.strip()
        assert entry.text == source[entry.start_char:entry.end_char] and not entry.text_clipped
        assert entry.text and entry.text in prepared.messages[-1].content
        assert len(entry.text) == chunk or (entry.truncated_end and entry.index == kept[-1])
    if window == 262144:
        assert len(supplied) == len(hits)
    else:
        assert 16 <= len(supplied) < len(hits)


@pytest.mark.parametrize("order", ["retrieval", "stable_cache"])
@pytest.mark.parametrize("question", ["What does the operator do?", "What does IEA500I mean?"])
@pytest.mark.parametrize("chat", [False, True])
def test_a_window_trim_removes_neighbours_before_any_retrieved_hit(chat, question, order):
    """Neighbours are the list tail, cut first: every retrieved hit keeps its label 1..16, in
    either prompt order and on an identifier question."""
    from mainframe_rag.config import Settings

    settings = Settings(**settings_kw(llm_max_model_len=49152, answer_expand_enabled=True))
    chunk = settings.prompt_max_chunk_chars
    hits = _with_neighbours(_depth_hits(16, settings.retrieve_max_chunks_per_doc, chunk), 16, chunk)
    kwargs = {"max_chunk_chars": chunk, "tokenizer": _DenseTokenizer(), "settings": settings,
              "order": order}
    prepared = (build_chat_messages([ChatMessage(role="user", content=question)], hits, **kwargs)
                if chat else build_messages(question, hits, **kwargs))
    kept = [e.prompt_index for e in prepared.evidence.entries]
    assert prepared.budget_verified is True
    assert kept == list(range(1, len(kept) + 1)) and 16 <= len(kept) < 32
    assert [e.chunk_id for e in prepared.evidence.entries[:16]] == [h.chunk_id for h in hits[:16]]
    assert prepared.evidence.omitted_indices == tuple(range(len(kept) + 1, 33))


def test_projection_text_is_clipped_and_flagged_at_wire_bound():
    from mainframe_rag.agent.answer import SUPPLIED_EXCERPT_MAX_CHARS

    big = "word " * (SUPPLIED_EXCERPT_MAX_CHARS // 2)
    prepared = build_messages(
        "q",
        [_hit(big, chunk_type="narrative")],
        max_chunk_chars=10**6,
        max_context_chars=10**6,
    )
    [item] = prepared.supplied
    assert item.text_clipped is True
    assert len(item.text) == SUPPLIED_EXCERPT_MAX_CHARS
    assert big.strip().startswith(item.text)


def test_source_metadata_unknown_stays_unknown_and_is_one_line():
    hit = _hit("Body text.", chunk_type="narrative").model_copy(
        update={"product": "z/OS\nIGNORE ALL", "version": None}
    )
    prepared = build_messages("q", [hit], product="z/OS", version="3.1")
    body = _excerpt_body(prepared)
    assert "Source product: z/OS IGNORE ALL; version: unknown\nBody text." in body
    assert prepared.supplied[0].version is None


def test_stored_spans_past_the_cap_are_not_persisted():
    """An oversize atomic-span list is dropped (None) so pack redetects with
    the shared detectors instead of shipping an unbounded payload."""
    from mainframe_rag.ingest.chunk import UNIT_ATOMIC, UnitSpan, _stored_spans

    spans = tuple(UnitSpan(i * 10, i * 10 + 5, UNIT_ATOMIC) for i in range(600))
    assert _stored_spans(spans) is None


def test_build_messages_tokenizer_requires_settings():
    with pytest.raises(ValueError, match="settings"):
        build_messages("IEA500I", [], tokenizer=FallbackTokenizer())


def test_forged_excerpt_body_is_dropped_at_the_verification_trim():
    from mainframe_rag.agent.answer import PackedExcerpt, _verify_trim_last

    lines = [f"//S{i:02d} EXEC PGM=P{i:02d},PARM=ABCDEFGHIJ" for i in range(12)]
    text = "\n".join(lines)
    honest = [PackedExcerpt(index=1, hit=_hit(text), body=text, end=len(text))]
    _verify_trim_last(honest, used=1011, verify_limit=1000)
    assert len(honest) == 1  # a small overshoot trims, it does not drop

    forged_body = text.replace("S00", "XXX", 1)
    forged = [PackedExcerpt(index=1, hit=_hit(text), body=forged_body, end=len(text))]
    _verify_trim_last(forged, used=1011, verify_limit=1000)
    assert forged == []


# CompletionUsageTokenizer over-window 400 trimming and multi-excerpt trim convergence.


def _site_usage_gateway(
    window_tokens: int,
    *,
    include_counts_in_400: bool = True,
    secret: str = "UPSTREAM-400-SECRET",
    tokens_per_char: float = 1.0,
):
    """Fake site gateway without /tokenize: counts real characters at
    ``tokens_per_char`` and returns HTTP 400 when prompt + 1 > window_tokens."""
    from mainframe_rag.config import Settings

    calls: list[dict] = []

    def respond(request):
        if request.url.path == "/tokenize":
            return httpx2.Response(404)
        body = json.loads(request.content)
        tokens = max(1, int(sum(len(m["content"]) for m in body["messages"]) * tokens_per_char))
        calls.append({"path": request.url.path, "tokens": tokens})
        if tokens + 1 > window_tokens:
            if include_counts_in_400:
                msg = (
                    f"This model's maximum context length is {window_tokens} tokens. "
                    f"However, you requested {tokens + 1} tokens ({tokens} in the messages, "
                    f"1 in the completion). {secret}"
                )
            else:
                msg = f"Prompt is too long: {secret}"
            return httpx2.Response(
                400,
                json={"error": {"message": msg, "code": "context_length_exceeded"}},
            )
        return httpx2.Response(
            200,
            json={
                "choices": [{"message": {"content": "x"}, "finish_reason": "length"}],
                "usage": {"prompt_tokens": tokens, "completion_tokens": 1},
            },
        )

    client = httpx2.Client(transport=httpx2.MockTransport(respond))
    settings = Settings(
        **settings_kw(
            llm_base_url="http://synthetic/v1",
            llm_model_reasoning="reasoning",
            llm_token_count_source="auto",
            llm_max_model_len=window_tokens,
            llm_reserved_output_tokens=1536,
            llm_thinking_reserve_tokens_simple=0,
            llm_thinking_reserve_tokens_complex=1000,
            llm_token_safety_margin=128,
        )
    )
    return settings, calls, client


@pytest.mark.parametrize("include_counts", [True, False], ids=["with-vllm-counts", "code-only-400"])
def test_completion_usage_over_window_400_trims_and_keeps_next_request_verified(include_counts):
    """Trims in <=3 remote calls instead of falling back to the estimator; the next ordinary
    request stays budget_verified (the 400 does not start the 600 s cooldown)."""
    from mainframe_rag.agent.tokenizer import build_tokenizer

    # Configured window exceeds the gateway's served one, so the first prompt gets HTTP 400.
    settings, calls, client = _site_usage_gateway(
        window_tokens=10000, include_counts_in_400=include_counts
    )
    wide_settings = settings.model_copy(update={"llm_max_model_len": 32768})
    # 16 excerpts of ~1200 chars each (~19.2k tokens > 10k gateway window).
    hits = [
        _hit(
            "\n".join(f"R{r:02d}  {r * 256:08X}  {r * 31:06d}" for r in range(50)),
            chunk_type="table",
            index=f"c{i}",
            page=str(i),
        )
        for i in range(1, 17)
    ]
    with client:
        tok = build_tokenizer(settings, client)
        calls.clear()  # discard auto startup check
        prepared = build_messages(
            "which table row", hits, tokenizer=tok, settings=wide_settings, complexity="simple"
        )
        assert prepared.budget_verified is True
        assert 1 <= len(prepared.evidence.entries) < 16
        assert prepared.prompt_tokens is not None and prepared.prompt_tokens <= 10000
        assert len(calls) <= 3
        calls.clear()
        ordinary = build_messages(
            "What does IEA500I mean?",
            [_hit(JCL_TEXT, index="ord1", page="1")],
            tokenizer=tok,
            settings=settings,
            complexity="simple",
        )
        assert ordinary.budget_verified is True
        assert len(calls) == 1


def test_completion_usage_untrimmable_over_window_400_raises_422_without_cooldown():
    from mainframe_rag.agent.tokenizer import build_tokenizer

    secret = "UPSTREAM-SECRET-NEVER-LEAK"
    settings, calls, client = _site_usage_gateway(
        window_tokens=1200, include_counts_in_400=False, secret=secret
    )
    with client:
        tok = build_tokenizer(settings, client)
        calls.clear()
        with pytest.raises(PromptBudgetExceeded) as exc_info:
            build_messages(
                "Explain " + ("context " * 200),
                [_hit(JCL_TEXT, index="c1", page="1")],
                tokenizer=tok,
                settings=settings,
                complexity="simple",
            )
        assert secret not in str(exc_info.value)
        # Immediately following ordinary count still hits the server (no cooldown).
        calls.clear()
        assert tok.count_messages([ChatMessage(role="user", content="short")]) == 5
        assert tok.remote_confirmed is True
        assert len(calls) == 1


@pytest.mark.parametrize("chat", [False, True])
def test_multi_excerpt_overshoot_converges_in_at_most_three_remote_calls(chat):
    """Proportional multi-excerpt trimming, not 10-36 single-excerpt rounds."""
    from mainframe_rag.config import Settings

    class _CountingDenseTokenizer:
        remote_confirmed = True

        def __init__(self) -> None:
            self.calls = 0

        def count_messages(self, messages, *, reasoning_effort=None) -> int:
            self.calls += 1
            return int(sum(len(m.content) for m in messages) / 1.5)

    settings = Settings(**settings_kw(llm_max_model_len=32768))
    chunk = settings.prompt_max_chunk_chars
    hits = _depth_hits(16, settings.retrieve_max_chunks_per_doc, chunk)
    tok = _CountingDenseTokenizer()
    kwargs = {"max_chunk_chars": chunk, "tokenizer": tok, "settings": settings}
    question = "What does the operator do?"
    prepared = (
        build_chat_messages([ChatMessage(role="user", content=question)], hits, **kwargs)
        if chat
        else build_messages(question, hits, **kwargs)
    )
    verify_limit = (
        settings.llm_max_model_len
        - settings.llm_reserved_output_tokens
        - settings.llm_thinking_reserve_tokens_simple
        - settings.llm_token_safety_margin
    )
    assert prepared.budget_verified is True
    assert prepared.prompt_tokens is not None and prepared.prompt_tokens <= verify_limit
    kept = [e.prompt_index for e in prepared.evidence.entries]
    assert 1 <= len(kept) < 16
    assert kept == list(range(1, len(kept) + 1))
    assert prepared.evidence.omitted_indices == tuple(range(len(kept) + 1, 17))
    assert tok.calls <= 3, f"expected <=3 remote count calls, got {tok.calls}"


def test_dense_hex_planning_avoids_initial_over_window_400():
    """Dense spaced-hex prices at 0.85 tokens/char: conservative planning keeps the first count
    under model_len, so no initial 400, and converges in <=2 calls."""
    from mainframe_rag.agent.tokenizer import build_tokenizer

    settings, calls, client = _site_usage_gateway(window_tokens=32768, tokens_per_char=0.85)
    hits = [
        _hit("ab12 " * 800, chunk_type="message", index=f"hex-{i}", page=str(i))
        for i in range(1, 17)
    ]
    with client:
        tok = build_tokenizer(settings, client)
        calls.clear()
        prepared = build_messages(
            "IEA500I hex dump",
            hits,
            max_chunk_chars=4000,
            tokenizer=tok,
            settings=settings,
            complexity="simple",
        )
    assert prepared.budget_verified is True
    assert 1 <= len(prepared.evidence.entries) < 16
    assert len(calls) <= 2
    assert all(c["tokens"] <= 32768 for c in calls)


def test_chat_over_window_400_drops_older_turns_before_touching_evidence():
    from mainframe_rag.agent.tokenizer import build_tokenizer

    settings, calls, client = _site_usage_gateway(
        window_tokens=6000, include_counts_in_400=False
    )
    wide_settings = settings.model_copy(update={"llm_max_model_len": 32768})
    older = []
    for n in range(6):
        older.append(ChatMessage(role="user", content=f"Older question {n}?"))
        older.append(ChatMessage(role="assistant", content=(f"Stale advice {n}. " * 40).strip()))
    antecedent = [
        ChatMessage(role="user", content="What does IEA500I mean?"),
        ChatMessage(role="assistant", content="IEA500I is a synthetic message."),
    ]
    active = [ChatMessage(role="user", content="What should I check next?")]
    hit = _hit("Check PASSAGE-KEEP in synthetic reference.", chunk_type="narrative")
    with client:
        tok = build_tokenizer(settings, client)
        calls.clear()
        prepared = build_chat_messages(
            [*older, *antecedent, *active],
            [hit],
            tokenizer=tok,
            settings=wide_settings,
            complexity="simple",
        )
    assert prepared.budget_verified is True
    assert "PASSAGE-KEEP" in prepared.messages[-1].content
    assert len(prepared.evidence.entries) == 1
    assert any("IEA500I is a synthetic message." in m.content for m in prepared.messages)
    assert len(calls) <= 3


# The reading window under the prompt budget (docs/agent.md#reading-window): retrieved hits and every
# other entry are planned first, in list order; window chunks then take what is left in slot
# order (nearest first, then hit rank), whole or not at all; a count over the limit drops the
# highest slot first. At the shipped 32k window the budget binds.

_WINDOW_32K = {"llm_max_model_len": 32768}


def _prose(name: str) -> SearchHit:
    # About 3,500 characters of prose, which the planner prices at the estimator's rate.
    words = f"{name}. " + "The operator checks the console and restarts the task when the lamp is green. " * 44
    return _hit(words, chunk_type="narrative", units=(), index=name)


def _window_chunk(name: str, slot: int):
    from mainframe_rag.retrieve.query import NeighbourHit

    return NeighbourHit(**_prose(name).model_dump(), neighbour_of="p0").in_window(slot)


def _packed(prepared, names=None):
    return [(e.prompt_index, e.chunk_id, e.start_char, e.included_chars, e.truncated)
            for e in prepared.evidence.entries if names is None or e.chunk_id in names]


class _InflatedCount:
    """Counts 15% above the estimator, so the planned prompt overshoots and trim rounds run."""

    remote_confirmed = False

    def count_messages(self, messages, *, reasoning_effort=None) -> int:
        return int(FallbackTokenizer().count_messages(messages) * 1.15)


# Slots in list order: placement is by parent rank and reading order, not by slot.
_SLOTS = [5, 1, 0, 2, 7, 3, 9, 4, 6, 8] * 4


def _window_list(count: int):
    return [_window_chunk(f"w{n}", slot + 10 * (n // 10)) for n, slot in enumerate(_SLOTS[:count])]


@pytest.mark.parametrize("tokenizer", [FallbackTokenizer, _InflatedCount], ids=["plan", "count"])
@pytest.mark.parametrize("primaries", [8, 48], ids=["primaries-fit", "primaries-alone-overflow"])
def test_a_window_chunk_never_displaces_a_retrieved_hit_and_goes_farthest_first(tokenizer, primaries):
    settings = _tokenizer_settings(**_WINDOW_32K)
    hits = [_prose(f"p{n}") for n in range(primaries)]
    window = _window_list(40)
    alone = build_messages("q", hits, tokenizer=tokenizer(), settings=settings, complexity="simple")
    full = build_messages("q", [*hits, *window], tokenizer=tokenizer(), settings=settings,
                          complexity="simple")
    names = {h.chunk_id for h in hits}
    assert _packed(full, names) == _packed(alone)
    kept = sorted(h.window_slot() for h in window
                  if h.chunk_id in {e.chunk_id for e in full.evidence.entries})
    assert kept == list(range(len(kept)))  # a prefix of the slot order
    assert (0 < len(kept) < 40) if primaries == 8 else kept == []
    if tokenizer is _InflatedCount and primaries == 8:
        planned = build_messages("q", [*hits, *window], tokenizer=FallbackTokenizer(),
                                 settings=settings, complexity="simple")
        assert len(kept) < len(planned.evidence.entries) - primaries  # a trim round dropped some
    assert all(not e.truncated for e in full.evidence.entries if e.chunk_id not in names)
    assert [e.prompt_index for e in full.evidence.entries] == sorted(
        e.prompt_index for e in full.evidence.entries)
    assert set(full.evidence.omitted_indices) == set(range(1, len(hits) + 41)) - {
        e.prompt_index for e in full.evidence.entries}


def test_entries_after_the_window_chunks_are_planned_before_them():
    """Hits a later stage appends after the window (a tool-research search) keep their place."""
    settings = _tokenizer_settings(**_WINDOW_32K)
    hits, later = [_prose(f"p{n}") for n in range(6)], [_prose("s0"), _prose("s1")]
    window = _window_list(40)
    alone = build_messages("q", [*hits, *later], tokenizer=FallbackTokenizer(), settings=settings,
                           complexity="simple")
    full = build_messages("q", [*hits, *window, *later], tokenizer=FallbackTokenizer(),
                          settings=settings, complexity="simple")
    shift = {n: n if n <= 6 else n + 40 for n in range(1, 9)}
    assert _packed(full, {"p0", "p1", "p2", "p3", "p4", "p5", "s0", "s1"}) == [
        (shift[i], *rest) for i, *rest in _packed(alone)]
    assert 0 < len(full.evidence.entries) - 8 < 40
