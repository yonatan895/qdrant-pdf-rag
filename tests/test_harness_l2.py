"""Harness L2 (answer tier) unit tests: pure functions, no stack.

Structural fails gate, rates are trend data; citations map to hits by exact cite-string
match (the agent's validator owns parsing); the judge fails closed on unparseable output.
"""

import logging
import re

import pytest

from mainframe_rag.eval.answer_tier import (
    _AlertCapture,
    apply_l2_measurements,
    gate_l2,
    summarize_l2,
    syntax_check,
)
from mainframe_rag.eval.judging import (
    JUDGE_REASONING_EFFORT,
    JudgeError,
    cited_doc_ids,
    judge_chat,
    judge_messages,
    parse_judge_label,
    parse_relevance_label,
    precision_recall,
)


def _hit(cite: str, doc_id: str, text: str = "LFAREA=(1M)") -> dict:
    return {"cite": cite, "doc_id": doc_id, "text": text}


HITS = [
    _hit("SA23-1380-70 z/OS MVS Init Tuning Ref, p. 100", "SA23-1380-70"),
    _hit("SC34-6428-08 CICS Sys Def, p. 55", "SC34-6428-08"),
]


# ---------------------------------------------------------------- citation mapping

def test_cited_doc_ids_maps_and_records_unmatched():
    docs, unmatched = cited_doc_ids(
        ["[1] SA23-1380-70 z/OS MVS Init Tuning Ref, p. 100",
         "[3] GC34-6442-07 CICS Messages, p. 116"],
        HITS,
    )
    assert docs == {"SA23-1380-70"}
    assert unmatched == ["[3] GC34-6442-07 CICS Messages, p. 116"]


# ---------------------------------------------------------------- precision / recall

def test_precision_recall_semantics():
    p, r = precision_recall({"A", "X", "Y"}, {"A", "B"})
    assert p == pytest.approx(1 / 3) and r == 0.5
    # Zero validated citations on an answer row is a recall miss, not a
    # denominator gap — the row must pull the average down.
    assert precision_recall(set(), {"A"}) == (None, 0.0)
    # Abstain rows carry no gold and stay out of the denominators.
    assert precision_recall({"A"}, set()) == (None, None)


# ---------------------------------------------------------------- judge

def test_run_l2_stays_on_server_default_temperature(monkeypatch):
    """L2 thresholds were recorded at the server default; moving L2/L4 to temperature 0 needs
    its own threshold re-record."""
    import fastapi.testclient

    from mainframe_rag.eval import answer_tier

    sent: list[object] = []

    def fake_run_query(client, entry, *args, **kwargs):
        sent.append(kwargs.get("temperature", "MISSING"))
        return {
            "id": entry["id"],
            "query": entry["query"],
            "query_class": entry["query_class"],
            "expected_behavior": entry["expected_behavior"],
            "verdict": "pass",
            "failures": [],
            "warns": [],
            "answer": "LFAREA is set in IEASYSxx.",
            "citations": [],
            "citations_inferred": False,
            "request_id": "r1",
            "path": "llm",
        }

    class _SearchClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def post(self, path, json=None):
            assert path == "/v1/search"

            class _Resp:
                status_code = 200

                @staticmethod
                def json():
                    return {"hits": []}

            return _Resp()

    monkeypatch.setattr(answer_tier, "run_query", fake_run_query)
    monkeypatch.setattr(fastapi.testclient, "TestClient", _SearchClient)
    entry = {
        "id": "CMP-01",
        "query": "What does IEA500I mean?",
        "query_class": "message_id",
        "expected_behavior": "answer",
        "expected_doc_ids": [],
    }
    results, _ = answer_tier.run_l2([entry], 1, judge_enabled=False)
    assert [r["verdict"] for r in results] == ["pass"]
    assert sent == [None]


def test_judge_messages_never_contain_citation_markers():
    # The agent's validator owns citation semantics; the judge sees only the
    # evidence text and the answer body. No bracket-index citation marker may
    # reach the judge in either message, and both inputs must be present.
    evidence = "LFAREA=(1M) syntax..."
    answer = "Set LFAREA=(1M) in IEASYSxx."
    msgs = judge_messages(answer, evidence)
    for m in msgs:
        assert re.search(r"\[\d+\]", m.content) is None, m.content
        assert "SA23-1380-70" not in m.content
    assert evidence in msgs[1].content and answer in msgs[1].content
    assert msgs[0].role == "system" and msgs[1].role == "user"
    assert "contradiction" in msgs[0].content


def test_judge_chat_pins_temperature_and_reasoning_effort():
    # The judge must not run on the server-default effort: at default the model
    # put its CoT in the content channel and the JSON label never appeared.
    # Both judge legs share this one call shape.
    calls: list[tuple[list, dict]] = []

    class _Client:
        def chat(self, messages, **kwargs):
            calls.append((messages, kwargs))
            return object()

    msgs = judge_messages("A.", "E.")
    judge_chat(_Client(), msgs)
    assert calls == [(msgs, {"temperature": 0.0, "reasoning_effort": JUDGE_REASONING_EFFORT})]
    assert JUDGE_REASONING_EFFORT == "low"


# ---------------------------------------------------------------- truncation capture

def _emit(handler: _AlertCapture, payload: str) -> None:
    record = logging.LogRecord("agent", logging.WARNING, "p", 1, payload, None, None)
    handler.emit(record)


def test_alert_capture_joins_request_ids():
    h = _AlertCapture()
    _emit(h, '{"request_id": "abc", "action": "answer_alert", "alert": "finish_reason_non_stop", "finish_reason": "length"}')
    _emit(h, '{"request_id": "def", "action": "answer", "citations": 2}')  # not an alert
    _emit(h, "not json at all")  # never crashes the handler
    assert h.alerts == {"abc": "length"}


# ---------------------------------------------------------------- apply_l2_measurements

def _entry(eid: str = "X", behavior: str = "answer", gold: list | None = None, pattern: str | None = None) -> dict:
    e: dict = {"id": eid, "query": "q", "query_class": "syntax", "expected_behavior": behavior}
    if gold is not None:
        e["expected_doc_ids"] = gold
    if pattern:
        e["syntax_pattern"] = pattern
    return e


def _llm_row(rid: str = "X", **kw) -> dict:
    """One L2 row: the fields apply_l2_measurements writes plus the summary's."""
    row = {
        "id": rid, "query": "q", "query_class": "syntax", "expected_behavior": "answer",
        "verdict": "pass", "failures": [], "path": "llm", "citations": [],
        "request_id": "abc", "answer": "body", "script": None,
        "cited_doc_ids": ["D1"], "truncated": False, "syntax_ok": True,
    }
    row.update(kw)
    return row


def test_apply_fail_closed_on_unmatched_citation():
    # A validated citation that does not map back to the fetched pool means
    # the P/R join is broken — the row must fail, not degrade quietly.
    row = _llm_row(citations=["[1] SA23-1380-70 z/OS MVS Init Tuning Ref, p. 100", "[2] GC34-6442-07 CICS, p. 9"])
    apply_l2_measurements(row, _entry(gold=["SA23-1380-70"]), HITS, alerts={})
    assert row["verdict"] == "fail"
    assert any("not in the fetched hit set" in f for f in row["failures"])
    assert row["citation_precision"] == 1.0  # mapped subset still recorded
    assert row["unmatched_citations"] == ["[2] GC34-6442-07 CICS, p. 9"]


def test_apply_missing_request_id_fails_closed():
    # A silent truncated=false on a missing join key would undercount the
    # truncation story — the row must fail instead.
    row = _llm_row(request_id=None)
    apply_l2_measurements(row, _entry(gold=["SA23-1380-70"]), HITS, alerts={})
    assert row["truncated"] is None
    assert row["verdict"] == "fail"
    assert any("truncation unverifiable" in f for f in row["failures"])


def test_apply_syntax_miss_fails_row():
    row = _llm_row(answer="prose without the construct")
    apply_l2_measurements(row, _entry(gold=["SA23-1380-70"], pattern=r"\)REQ"), HITS, alerts={})
    assert row["syntax_ok"] is False
    assert row["verdict"] == "fail"
    assert any("syntax pattern missed" in f for f in row["failures"])


# ---------------------------------------------------------------- summarize + gate

def test_summarize_rates_and_structural_counts():
    rows = [
        _llm_row("A", citations=["[1] c"], citation_precision=1.0, citation_recall=1.0,
                 judge_label="entailed"),
        _llm_row("B", verdict="fail", failures=["x"], citations=["[1] c"],
                 judge_label="contradiction"),
        _llm_row("C", path="zero_hits", citations=[]),
        _llm_row("D", verdict="error", failures=["HTTP 502"]),
    ]
    m = summarize_l2(rows)
    assert m["structural_fails"] == 1
    assert m["errors"] == 1
    assert m["answer_llm_n"] == 2  # C is zero-hits, D is an error — both excluded
    assert m["grounded_rate"] == 1.0
    assert m["citation_precision"] == 1.0 and m["citation_recall"] == 1.0
    assert m["faithfulness"]["entailed"] == 0.5 and m["faithfulness"]["contradiction"] == 0.5
    assert m["syntax_compliance"] == 1.0


def test_gate_passes_on_rates_and_holds_on_fails():
    good = summarize_l2([_llm_row("A", judge_label="entailed")])
    assert gate_l2(good) == ("pass", [])
    bad = summarize_l2([_llm_row("B", verdict="fail", failures=["syntax pattern missed: x"])])
    verdict, reasons = gate_l2(bad)
    assert verdict == "hold" and reasons
    judge_bad = summarize_l2([_llm_row("C", judge_error="JudgeError: junk")])
    assert gate_l2(judge_bad)[0] == "hold"


def test_gate_holds_on_judge_error_alone():
    m = summarize_l2([_llm_row("A", judge_error="JudgeError: unparseable")])
    # the judge failing closed must hold the gate even with no other failure
    assert m["faithfulness"]["judge_errors"] == 1
    verdict, reasons = gate_l2(m)
    assert verdict == "hold"
    assert any("judge" in r for r in reasons)


def test_apply_fails_vacuous_body_with_validated_citations():
    # A weak model emitting only a copied Citations: section
    # photographs healthy P/R over zero substance — the row must fail.
    row = _llm_row(answer="   ", citations=["[2] SC34-6428-08 CICS Sys Def, p. 55"])
    apply_l2_measurements(row, _entry(gold=["SC34-6428-08"]), HITS, alerts={})
    assert row["verdict"] == "fail"
    assert any("no substantive prose" in f for f in row["failures"])


@pytest.mark.parametrize("relevance_enabled,search_failure", [(True, False), (False, True)])
def test_run_l2_http_sequence_attribution_and_next_run(monkeypatch, relevance_enabled, search_failure):
    import json
    from types import SimpleNamespace

    from fastapi import FastAPI

    from mainframe_rag import config
    from mainframe_rag.agent import answer as answer_mod
    from mainframe_rag.agent import app as app_mod
    from mainframe_rag.eval.answer_tier import run_l2

    app = FastAPI()
    events = []
    clients = []
    state = {"fail": search_failure, "signals": True, "answers": 0}
    logger = logging.getLogger("agent")
    monkeypatch.setattr(logger, "level", logging.INFO)
    prior_handlers = list(logger.handlers)

    @app.post("/v1/search")
    def search(body: dict):
        assert body["limit"] == 16  # the stub settings' answer_hit_limit
        events.append(("search", body["query"]))
        if state["fail"]:
            raise RuntimeError("synthetic search failed")
        return {"hits": [{"cite": "Synthetic reference p. 1", "doc_id": "doc", "text": "Use the documented command."}]}

    @app.post("/v1/answer")
    def answer(body: dict):
        events.append(("answer", body["query"]))
        state["answers"] += 1
        rid = f"request-{state['answers']}"
        if state["signals"]:
            logger.info(json.dumps({"action": "answer", "request_id": rid,
                                    "completion_tokens": state["answers"], "finish_reason": "stop"}))
            if state["answers"] == 1:
                logger.warning(json.dumps({"action": "answer_alert", "request_id": rid,
                                           "alert": "finish_reason_non_stop", "finish_reason": "length"}))
        return {"request_id": rid, "answer": "Use the documented command.",
                "citations": [] if body["query"] == "missing" else ["[1] Synthetic reference p. 1"]}

    class Judge:
        def __init__(self, settings):
            self.closed = False
            clients.append(self)

        def chat(self, messages, *, temperature, reasoning_effort):
            assert temperature == 0.0
            assert reasoning_effort == "low"
            faithfulness = messages[1].content.startswith("EXCERPTS:")
            events.append(("judge", "faithfulness" if faithfulness else "relevance"))
            return SimpleNamespace(content='{"label":"entailed"}' if faithfulness else '{"label":"relevant"}')

        def close(self):
            self.closed = True

    monkeypatch.setattr(app_mod, "app", app)
    monkeypatch.setattr(answer_mod, "HttpxLLMClient", Judge)
    monkeypatch.setattr(config, "load_settings",
                        lambda: SimpleNamespace(answer_hit_limit=16, llm_max_model_len=262144))
    entries = [_entry("A", gold=["doc"]), _entry("B", gold=["doc"]),
               {**_entry("C", gold=["doc"]), "query": "missing"}]
    judge_events = [("judge", "faithfulness")]
    if relevance_enabled:
        judge_events.append(("judge", "relevance"))
    expected = [("search", "q"), ("answer", "q"), *judge_events,
                ("answer", "q"), *judge_events, ("search", "missing"), ("answer", "missing")]

    if search_failure:
        with pytest.raises(RuntimeError, match="synthetic search failed"):
            run_l2(entries, None, relevance_enabled=relevance_enabled)
        assert events == [("search", "q")]
    else:
        rows, metrics = run_l2(entries, None, relevance_enabled=relevance_enabled)
        assert events == expected
        assert [row["verdict"] for row in rows] == ["pass", "pass", "fail"]
        assert [row["completion_tokens"] for row in rows] == [1, 2, 3]
        assert [row["truncated"] for row in rows] == [True, False, False]
        assert metrics["structural_fails"] == 1 and metrics["pool_depth"] == 16
    assert logger.handlers == prior_handlers
    assert len(clients) == 1 and clients[0].closed

    # Same request ids and queries in the next ordinary run must not inherit
    # either the previous cache or its answer/alert records.
    events.clear()
    state.update(fail=False, signals=False, answers=0)
    rows, metrics = run_l2(entries, None, relevance_enabled=relevance_enabled)
    assert events == expected
    assert [row["verdict"] for row in rows] == ["pass", "pass", "fail"]
    assert [row["completion_tokens"] for row in rows] == [None, None, None]
    assert [row["truncated"] for row in rows] == [False, False, False]
    assert metrics["structural_fails"] == 1
    assert logger.handlers == prior_handlers
    assert len(clients) == 2 and all(client.closed for client in clients)


def test_judge_labels_parse_and_fail_closed_on_junk():
    assert parse_judge_label('The judgment:\n```json\n{"label": "contradiction"}\n```\nDone.') == "contradiction"
    assert parse_relevance_label('```json\n{"label": "irrelevant"}\n```') == "irrelevant"
    for parse in (parse_judge_label, parse_relevance_label):
        for junk in ('{"label": "mostly_true"}', "I think the answer is supported."):
            with pytest.raises(JudgeError):
                parse(junk)


def test_syntax_check_miss_is_false_and_bad_pattern_fails_closed():
    assert syntax_check(r"(?m)^\s*//", "Here is the JCL:", "//DD1 DD DSN=X") is True
    assert syntax_check(r"\)REQ", "A plain prose answer.", None) is False
    with pytest.raises(JudgeError):
        syntax_check(r"([unclosed", "answer", None)


def test_apply_truncation_join_and_content_floor_exemptions():
    cite = ["[2] SC34-6428-08 CICS Sys Def, p. 55"]
    gold = _entry(gold=["SC34-6428-08"])
    row = _llm_row(request_id="abc", answer="Set the value in the member. [1]", citations=cite)
    apply_l2_measurements(row, gold, HITS, alerts={"abc": "length"})
    assert row["truncated"] is True and row["verdict"] == "pass"
    # Index markers alone are not substance; exempt: no cites, script, abstain.
    row = _llm_row(answer="[1]", citations=cite)
    apply_l2_measurements(row, gold, HITS, alerts={})
    assert row["verdict"] == "fail"
    for kw, entry in (
        ({"answer": "   ", "citations": []}, gold),
        ({"answer": "   ", "script": "//SYSIN DD *", "citations": cite}, gold),
        ({"answer": "   ", "expected_behavior": "abstain", "citations": cite},
         _entry(behavior="abstain", gold=["SC34-6428-08"])),
    ):
        row = _llm_row(**kw)
        apply_l2_measurements(row, entry, HITS, alerts={})
        assert not any("no substantive prose" in f for f in row["failures"]), kw


def test_gate_holds_on_relevance_judge_error_alone():
    m = summarize_l2([_llm_row("A", judge_label="entailed", relevance_error="JudgeError: junk")])
    assert m["relevance"]["judge_errors"] == 1
    verdict, reasons = gate_l2(m)
    assert verdict == "hold"
    assert any("relevance judge" in r for r in reasons)


def test_judge_evidence_is_bounded_before_the_prompt():
    from mainframe_rag.eval.judging import JUDGE_MAX_EVIDENCE_CHARS, evidence_for_citations

    hits = [_hit("SA23-1380-70 z/OS MVS Init Tuning Ref, p. 100", "SA23-1380-70", "x" * (JUDGE_MAX_EVIDENCE_CHARS * 2))]
    evidence, unmapped = evidence_for_citations(["[1] SA23-1380-70 z/OS MVS Init Tuning Ref, p. 100"], hits)
    assert unmapped == []
    assert len(evidence) < JUDGE_MAX_EVIDENCE_CHARS + 100
    assert evidence.endswith("[truncated for the judge]")


# -------------------------------------------- neighbour expansion join


def _judge_join(passages_unmapped: tuple[list[str], list[str]]) -> tuple[str, list[str]]:
    """The judge's evidence within the window bound (the passages joined) and the unmapped."""
    from mainframe_rag.eval.judge_evidence import PASSAGE_SEPARATOR

    passages, unmapped = passages_unmapped
    return PASSAGE_SEPARATOR.join(passages), unmapped


def test_pool_join_keeps_the_first_match_for_shared_cites():
    """Same-page chunks share a cite line; the judge sees the first hit's text once per citation."""
    from mainframe_rag.eval.judge_evidence import cited_passages
    from mainframe_rag.eval.judging import citation_to_hit

    shared_cite = "SA23-1380-70 z/OS MVS Init Tuning Ref, IEASYSxx > LFAREA, p. 100"
    hits = [
        _hit(shared_cite, "SA23-1380-70", "Parent chunk step 1."),
        _hit("SC34-6428-08 CICS Sys Def, p. 55", "SC34-6428-08", "Unrelated chunk."),
        _hit(shared_cite, "SC34-6428-08", "Same-page chunk step 2."),
    ]
    assert citation_to_hit(f"[3] {shared_cite}", hits) == hits[0]
    assert cited_doc_ids([shared_cite, f"[3] {shared_cite}"], hits) == ({"SA23-1380-70"}, [])
    assert _judge_join(cited_passages([shared_cite, shared_cite], hits)) == (
        "Parent chunk step 1.\n\n---\n\nParent chunk step 1.", [])


def test_packed_join_maps_shared_cites_to_every_packed_entry():
    """A bare citation maps to every packed entry carrying its line; a [n] prefix to that slot."""
    from mainframe_rag.eval.judging import packed_citation_hits, packed_cited_doc_ids

    shared_cite = "SA23-1380-70 z/OS MVS Init Tuning Ref, IEASYSxx > LFAREA, p. 100"
    hits = [
        _hit(shared_cite, "SA23-1380-70", "Parent chunk step 1."),
        _hit("SC34-6428-08 CICS Sys Def, p. 55", "SC34-6428-08", "Unrelated chunk."),
        {**_hit(shared_cite, "SA23-1380-71", "Same-page neighbour step 2."), "neighbour_of": "c1"},
    ]
    assert packed_citation_hits(f"[3] {shared_cite}", hits) == [hits[2]]
    assert packed_citation_hits(shared_cite, hits) == [hits[0], hits[2]]
    assert packed_citation_hits("SX00-0000-00 Absent, p. 1", hits) == []

    supplied = [
        {"index": 1, "citation": shared_cite, "doc_id": "SA23-1380-70", "text": "Parent slice."},
        {"index": 17, "citation": shared_cite, "doc_id": "SA23-1380-71", "text": "Neighbour slice."},
    ]
    assert packed_citation_hits(f"[17] {shared_cite}", supplied) == [supplied[1]]
    # A prefix whose slot does not carry the cite falls back to the bare line.
    assert packed_citation_hits(f"[9] {shared_cite}", supplied) == supplied
    assert packed_cited_doc_ids([shared_cite, "SX00-0000-00 Absent, p. 1"], supplied) == (
        {"SA23-1380-70", "SA23-1380-71"}, ["SX00-0000-00 Absent, p. 1"])


def _excerpt(index: int, cite: str, doc_id: str, text: str) -> dict:
    return {"index": index, "citation": cite, "duplicate_citation": False, "doc_id": doc_id,
            "title": "Synthetic Reference", "heading": "Guide > Procedure", "page_label": "5",
            "pdf_page_start": 5, "pdf_page_end": 5, "start_char": 0, "end_char": len(text),
            "source_chars": len(text), "truncated_start": False, "truncated_end": False,
            "text_clipped": False, "text": text}


def _run_l2_buffered(monkeypatch, pool: list[dict], supplied: list[dict]):
    """Stub app: /v1/search returns 'pool', buffered /v1/answer cites every distinct line of
    'supplied'. Returns the row, the metrics and the faithfulness judge's prompts."""
    import json
    from types import SimpleNamespace

    from fastapi import FastAPI

    from mainframe_rag import config
    from mainframe_rag.agent import answer as answer_mod
    from mainframe_rag.agent import app as app_mod
    from mainframe_rag.eval.answer_tier import run_l2

    app = FastAPI()
    prompts: list[str] = []

    @app.post("/v1/search")
    def search(body: dict):
        return {"hits": pool}

    @app.post("/v1/answer")
    def answer(body: dict):
        logging.getLogger("agent").info(
            json.dumps({"action": "answer", "request_id": "req-1", "finish_reason": "stop"}))
        return {"request_id": "req-1", "answer": "Open the panel, then verify the status.",
                "citations": list(dict.fromkeys(x["citation"] for x in supplied)),
                "citations_inferred": False, "inferred_indices": [],
                "verification_state": "accepted", "script": None,
                "supplied_evidence": supplied, "evidence_omitted": 0}

    class Judge:
        def __init__(self, settings):
            pass

        def chat(self, messages, *, temperature, reasoning_effort):
            prompts.append(messages[1].content)
            return SimpleNamespace(content='{"label": "entailed"}')

        def close(self):
            pass

    monkeypatch.setattr(app_mod, "app", app)
    monkeypatch.setattr(answer_mod, "HttpxLLMClient", Judge)
    monkeypatch.setattr(config, "load_settings",
                        lambda: SimpleNamespace(answer_hit_limit=16, llm_max_model_len=262144))
    rows, metrics = run_l2([_entry("EXP-1", gold=["SA23-1380-70"])], None, judge_enabled=True)
    [row] = rows
    return row, metrics, prompts


def test_l2_judge_sees_the_first_pool_hit_for_a_shared_cite(monkeypatch):
    """Expand off: the judge reads the first pool hit only, not both packed texts."""
    cite = "SA23-1380-70 Synthetic Reference, Guide > Procedure, p. 5"
    pool = [_hit(cite, "SA23-1380-70", "STEP1 open the panel."),
            _hit(cite, "SA23-1380-70", "STEP2 verify the status.")]
    supplied = [_excerpt(1, cite, "SA23-1380-70", "STEP1 open the panel."),
                _excerpt(2, cite, "SA23-1380-70", "STEP2 verify the status.")]
    row, metrics, prompts = _run_l2_buffered(monkeypatch, pool, supplied)
    assert row["verdict"] == "pass", row["failures"]
    assert prompts == [
        "EXCERPTS:\nSTEP1 open the panel.\n\nANSWER:\nOpen the panel, then verify the status."]
    assert (row["citation_precision"], row["citation_recall"]) == (1.0, 1.0)
    assert metrics["faithfulness"]["judged"] == 1


def test_l2_pool_drift_still_fails_closed(monkeypatch):
    """Expand off: no judge call, even though the citation maps to the response's own evidence."""
    cite = "SA23-1380-70 Synthetic Reference, Guide > Procedure, p. 5"
    pool = [_hit("SC34-6428-08 CICS Sys Def, p. 55", "SC34-6428-08", "Unrelated chunk.")]
    supplied = [_excerpt(1, cite, "SA23-1380-70", "STEP1 open the panel.")]
    row, metrics, prompts = _run_l2_buffered(monkeypatch, pool, supplied)
    assert row["verdict"] == "fail"
    assert row["unmatched_citations"] == [cite]
    assert row["failures"] == [f"1 validated citation(s) not in the fetched hit set: {[cite]}"]
    assert row["citation_precision"] is None and row["citation_recall"] == 0.0
    assert row["hit_doc_ids"] == ["SC34-6428-08"] and row["gold_retrieved"] is False
    assert prompts == []
    assert metrics["structural_fails"] == 1 and metrics["unmapped_citations"] == 1


def test_l2_keeps_the_pool_join_when_more_was_packed_than_pooled(monkeypatch):
    """The buffered body has no 'hits' to show expansion ran, so more packed excerpts than pool
    hits keep the pool join; a citation outside the pool fails closed."""
    cite, deep = ("SA23-1380-70 Synthetic Reference, Guide > Procedure, p. 5",
                  "SA23-1380-70 Synthetic Reference, Guide > Procedure, p. 6")
    pool = [_hit(cite, "SA23-1380-70", "STEP1 open the panel.")]
    supplied = [_excerpt(1, cite, "SA23-1380-70", "STEP1 open the panel."),
                _excerpt(2, deep, "SA23-1380-70", "STEP3 save the changes.")]
    row, _, prompts = _run_l2_buffered(monkeypatch, pool, supplied)
    assert row["verdict"] == "fail"
    assert row["unmatched_citations"] == [deep]
    assert row["hit_doc_ids"] == ["SA23-1380-70"]
    assert prompts == []


# ------------------------------- expansion provenance in L2/L4

_PARENT_CITE = "SA23-1380-70 Synthetic Reference, Guide > Procedure, p. 5"
_NEIGHBOUR_CITE = "SA23-1380-70 Synthetic Reference, Guide > Procedure, p. 6"
_L2_ANSWER = "Open the panel, then verify the status."


def _response_hit(chunk_id: str, cite: str, doc_id: str, text: str, parent: str | None = None) -> dict:
    hit = {"chunk_id": chunk_id, "score": 0.5, **_hit(cite, doc_id, text)}
    return hit if parent is None else {**hit, "neighbour_of": parent}


def _stub_l2_stack(monkeypatch, pool: list[dict], answer_fields: dict, *, expand_enabled: bool,
                   hit_limit: int = 16, window: int = 262144):
    """/v1/search returns 'pool' cut to the limit; /v1/answer serves 'answer_fields' buffered
    or as the SSE 'final'. Returns the judge prompts and the answer and search request bodies."""
    import json
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.responses import JSONResponse, Response

    from mainframe_rag import config
    from mainframe_rag.agent import answer as answer_mod
    from mainframe_rag.agent import app as app_mod

    app = FastAPI()
    prompts: list[str] = []
    requests: list[dict] = []
    searches: list[dict] = []
    # The answer log line reaches the row's signal join at INFO only.
    monkeypatch.setattr(logging.getLogger("agent"), "level", logging.INFO)

    @app.post("/v1/search")
    def search(body: dict):
        searches.append(body)
        return {"hits": pool[: body["limit"]]}

    @app.post("/v1/answer")
    def answer(body: dict):
        requests.append(body)
        logging.getLogger("agent").info(
            json.dumps({"action": "answer", "request_id": "req-1", "finish_reason": "stop"}))
        if body.get("stream") is not True:
            return JSONResponse({k: v for k, v in answer_fields.items() if k != "hits"})
        final = {"type": "final", **answer_fields, "finish_reason": "stop", "ttft_ms": 5,
                 "usage": {"prompt_tokens": 9, "completion_tokens": 4, "reasoning_tokens": 0,
                           "total_tokens": 13}}
        return Response(f"event: token\ndata: {{\"delta\": \"x\"}}\n\nevent: final\ndata: {json.dumps(final)}\n\n",
                        media_type="text/event-stream")

    class Judge:
        def __init__(self, settings):
            pass

        def chat(self, messages, *, temperature, reasoning_effort):
            if not messages[1].content.startswith("EXCERPTS:"):
                return SimpleNamespace(content='{"label": "relevant"}')
            prompts.append(messages[1].content)
            return SimpleNamespace(content='{"label": "entailed"}')

        def close(self):
            pass

    monkeypatch.setattr(app_mod, "app", app)
    monkeypatch.setattr(answer_mod, "HttpxLLMClient", Judge)
    monkeypatch.setattr(config, "load_settings",
                        lambda: SimpleNamespace(answer_expand_enabled=expand_enabled,
                                                answer_hit_limit=hit_limit,
                                                llm_max_model_len=window))
    return prompts, requests, searches


def _run_l2_stub(monkeypatch, pool: list[dict], answer_fields: dict, *, expand_enabled: bool,
                 window: int = 262144):
    """run_l2 over '_stub_l2_stack'. Returns the row, the metrics, the
    faithfulness judge's prompts and the /v1/answer request bodies."""
    from mainframe_rag.eval.answer_tier import run_l2

    prompts, requests, _ = _stub_l2_stack(monkeypatch, pool, answer_fields,
                                          expand_enabled=expand_enabled, window=window)
    rows, metrics = run_l2([_entry("EXP-1", gold=["SA23-1380-70"])], None, judge_enabled=True)
    [row] = rows
    return row, metrics, prompts, requests


def _answer_fields(citations: list[str], supplied: list[dict], hits: list[dict]) -> dict:
    return {"request_id": "req-1", "answer": _L2_ANSWER, "citations": citations,
            "citations_inferred": False, "inferred_indices": [],
            "verification_state": "accepted", "script": None,
            "supplied_evidence": supplied, "evidence_omitted": 0, "hits": hits}


def test_l2_grounds_a_cited_neighbour_that_expansion_added(monkeypatch):
    """Grounded when the streamed final records 'neighbour_of' a retrieved hit of the same
    document; the judge sees that excerpt's text."""
    pool = [_hit(_PARENT_CITE, "SA23-1380-70", "STEP1 open the panel.")]
    hits = [_response_hit("c1", _PARENT_CITE, "SA23-1380-70", "STEP1 open the panel."),
            _response_hit("c2", _NEIGHBOUR_CITE, "SA23-1380-70", "STEP2 verify the status. Stored tail.",
                          parent="c1")]
    supplied = [_excerpt(1, _PARENT_CITE, "SA23-1380-70", "STEP1 open the panel."),
                _excerpt(2, _NEIGHBOUR_CITE, "SA23-1380-70", "STEP2 verify the status.")]
    citations = [f"[1] {_PARENT_CITE}", f"[2] {_NEIGHBOUR_CITE}"]
    row, metrics, prompts, requests = _run_l2_stub(
        monkeypatch, pool, _answer_fields(citations, supplied, hits), expand_enabled=True)
    assert requests == [{"query": "q", "temperature": None, "stream": True}]
    assert row["verdict"] == "pass", row["failures"]
    assert row["unmatched_citations"] == []
    assert row["expansion_citations"] == [f"[2] {_NEIGHBOUR_CITE}"]
    assert row["cited_doc_ids"] == ["SA23-1380-70"]
    assert (row["citation_precision"], row["citation_recall"]) == (1.0, 1.0)
    assert prompts == [
        "EXCERPTS:\nSTEP1 open the panel.\n\n---\n\nSTEP2 verify the status.\n\nANSWER:\n" + _L2_ANSWER]
    assert row["request_id"] == "req-1" and row["truncated"] is False
    assert metrics["structural_fails"] == 0 and metrics["unmapped_citations"] == 0
    assert metrics["faithfulness"]["judged"] == 1


@pytest.mark.parametrize("hits,supplied", [
    pytest.param(
        [_response_hit("c1", _PARENT_CITE, "SA23-1380-70", "STEP1."),
         _response_hit("c2", _NEIGHBOUR_CITE, "SA23-1380-70", "STEP2."),
         _response_hit("c3", "SA23-1380-70 Synthetic Reference, Guide > Procedure, p. 7",
                       "SA23-1380-70", "STEP3.", parent="c1")],
        [_excerpt(1, _PARENT_CITE, "SA23-1380-70", "STEP1."),
         _excerpt(2, _NEIGHBOUR_CITE, "SA23-1380-70", "STEP2.")],
        id="retrieved-hit-outside-the-pool"),
    pytest.param(
        [_response_hit("c1", _PARENT_CITE, "SA23-1380-70", "STEP1."),
         _response_hit("c2", _NEIGHBOUR_CITE, "SA23-1380-70", "STEP2.", parent="c9")],
        [_excerpt(1, _PARENT_CITE, "SA23-1380-70", "STEP1."),
         _excerpt(2, _NEIGHBOUR_CITE, "SA23-1380-70", "STEP2.")],
        id="parent-not-in-the-response"),
    pytest.param(
        [_response_hit("c1", _PARENT_CITE, "SA23-1380-70", "STEP1."),
         _response_hit("c2", _NEIGHBOUR_CITE, "SC34-6428-08", "STEP2.", parent="c1")],
        [_excerpt(1, _PARENT_CITE, "SA23-1380-70", "STEP1."),
         _excerpt(2, _NEIGHBOUR_CITE, "SC34-6428-08", "STEP2.")],
        id="neighbour-of-another-document"),
    pytest.param(
        [_response_hit("c1", _PARENT_CITE, "SA23-1380-70", "STEP1."),
         _response_hit("c2", "SA23-1380-70 Synthetic Reference, Guide > Procedure, p. 7",
                       "SA23-1380-70", "STEP3.", parent="c1"),
         _response_hit("c3", _NEIGHBOUR_CITE, "SA23-1380-70", "STEP2.", parent="c2")],
        [_excerpt(1, _PARENT_CITE, "SA23-1380-70", "STEP1."),
         _excerpt(3, _NEIGHBOUR_CITE, "SA23-1380-70", "STEP2.")],
        id="parent-is-itself-a-neighbour"),
    pytest.param(
        [_response_hit("c1", _PARENT_CITE, "SA23-1380-70", "STEP1."),
         _response_hit("c2", "SA23-1380-70 Synthetic Reference, Guide > Procedure, p. 7",
                       "SA23-1380-70", "STEP3.", parent="c1")],
        [_excerpt(1, _PARENT_CITE, "SA23-1380-70", "STEP1."),
         _excerpt(2, _NEIGHBOUR_CITE, "SA23-1380-70", "STEP2.")],
        id="supplied-slot-is-another-chunk"),
    pytest.param(
        [_response_hit("c1", _PARENT_CITE, "SA23-1380-70", "STEP1."),
         _response_hit("c2", "SA23-1380-70 Synthetic Reference, Guide > Procedure, p. 7",
                       "SA23-1380-70", "STEP3.", parent="c1")],
        [_excerpt(1, _PARENT_CITE, "SA23-1380-70", "STEP1."),
         _excerpt(2, "SA23-1380-70 Synthetic Reference, Guide > Procedure, p. 7",
                  "SA23-1380-70", "STEP3.")],
        id="neither-retrieved-nor-expanded"),
    pytest.param(
        # Slot 2 is a retrieved hit the pool lacks; it shares
        # its line with the neighbour expansion added in slot 3.
        [_response_hit("c1", _PARENT_CITE, "SA23-1380-70", "STEP1."),
         _response_hit("c2", _NEIGHBOUR_CITE, "SA23-1380-70", "STEP2 retrieved."),
         _response_hit("c3", _NEIGHBOUR_CITE, "SA23-1380-70", "STEP2 neighbour.", parent="c1")],
        [_excerpt(1, _PARENT_CITE, "SA23-1380-70", "STEP1."),
         _excerpt(2, _NEIGHBOUR_CITE, "SA23-1380-70", "STEP2 retrieved."),
         _excerpt(3, _NEIGHBOUR_CITE, "SA23-1380-70", "STEP2 neighbour.")],
        id="slot-of-a-retrieved-hit-sharing-a-neighbours-line"),
    pytest.param(
        # The same line, the retrieved hit trimmed out of the prompt: the
        # response still shows a retrieved hit under it that the pool lacks.
        [_response_hit("c1", _PARENT_CITE, "SA23-1380-70", "STEP1."),
         _response_hit("c2", _NEIGHBOUR_CITE, "SA23-1380-70", "STEP2 neighbour.", parent="c1"),
         _response_hit("c3", _NEIGHBOUR_CITE, "SA23-1380-70", "STEP2 retrieved.")],
        [_excerpt(1, _PARENT_CITE, "SA23-1380-70", "STEP1."),
         _excerpt(2, _NEIGHBOUR_CITE, "SA23-1380-70", "STEP2 neighbour.")],
        id="omitted-retrieved-hit-sharing-a-neighbours-line"),
    pytest.param(
        # The prefix names a slot that is not the added excerpt.
        [_response_hit("c1", _PARENT_CITE, "SA23-1380-70", "STEP1."),
         _response_hit("c2", "SA23-1380-70 Synthetic Reference, Guide > Procedure, p. 7",
                       "SA23-1380-70", "STEP3."),
         _response_hit("c3", _NEIGHBOUR_CITE, "SA23-1380-70", "STEP2.", parent="c1")],
        [_excerpt(1, _PARENT_CITE, "SA23-1380-70", "STEP1."),
         _excerpt(2, "SA23-1380-70 Synthetic Reference, Guide > Procedure, p. 7",
                  "SA23-1380-70", "STEP3."),
         _excerpt(3, _NEIGHBOUR_CITE, "SA23-1380-70", "STEP2.")],
        id="prefix-names-another-slot"),
])
def test_l2_still_fails_a_citation_expansion_did_not_add(monkeypatch, hits, supplied):
    """Outside the pool, anything but a recorded same-document neighbour of a retrieved hit fails
    without a judge call."""
    pool = [_hit(_PARENT_CITE, "SA23-1380-70", "STEP1.")]
    citations = [f"[1] {_PARENT_CITE}", f"[2] {_NEIGHBOUR_CITE}"]
    row, metrics, prompts, requests = _run_l2_stub(
        monkeypatch, pool, _answer_fields(citations, supplied, hits), expand_enabled=True)
    assert requests[0]["stream"] is True
    assert row["verdict"] == "fail"
    assert row["unmatched_citations"] == [f"[2] {_NEIGHBOUR_CITE}"]
    assert row["failures"] == [
        f"1 validated citation(s) not in the fetched hit set: {[f'[2] {_NEIGHBOUR_CITE}']}"]
    assert "expansion_citations" not in row
    assert prompts == []
    assert metrics["structural_fails"] == 1 and metrics["unmapped_citations"] == 1


_OFF_POOL = [
    _hit(_PARENT_CITE, "SA23-1380-70", "STEP1 open the panel."),
    _hit("SC34-6428-08 CICS Sys Def, p. 55", "SC34-6428-08", "Unrelated chunk."),
    _hit(_PARENT_CITE, "SA23-1380-70", "STEP2 verify the status."),
]
_OFF_SUPPLIED = [
    _excerpt(1, _PARENT_CITE, "SA23-1380-70", "STEP1 open the panel."),
    _excerpt(2, "SC34-6428-08 CICS Sys Def, p. 55", "SC34-6428-08", "Unrelated chunk."),
    _excerpt(3, _PARENT_CITE, "SA23-1380-70", "STEP2 verify the status."),
]
_OFF_CITATIONS = [f"[1] {_PARENT_CITE}", "[2] SC34-6428-08 CICS Sys Def, p. 55"]
# The row and metrics run_l2 produced for this fixture on origin/main a61f304e,
# 'elapsed_ms' removed: the expand-off output to preserve.
_OFF_ROW: dict = {'abstention_zeroed': False,
 'answer': 'Open the panel, then verify the status.',
 'budget_verified': None,
 'citation_precision': 0.5,
 'citation_recall': 1.0,
 'citations': ['[1] SA23-1380-70 Synthetic Reference, Guide > Procedure, p. 5',
               '[2] SC34-6428-08 CICS Sys Def, p. 55'],
 'citations_header_present': None,
 'citations_inferred': False,
 'cited_doc_ids': ['SA23-1380-70', 'SC34-6428-08'],
 'cites_rejected_shape_bad': None,
 'cites_rejected_unmapped': None,
 'client_first_token_ms': None,
 'completion_tokens': None,
 'decode_tps': None,
 'domain': None,
 'evidence_omitted': 0,
 'expected_behavior': 'answer',
 'expected_doc_ids': ['SA23-1380-70'],
 'expected_verification_state': None,
 'failures': [],
 'final_hits': None,
 'finish_reason': 'stop',
 'gold_retrieved': True,
 'hit_doc_ids': ['SA23-1380-70', 'SC34-6428-08', 'SA23-1380-70'],
 'id': 'EXP-1',
 'inferred_indices': [],
 'inline_bracket_present': None,
 'judge_label': 'entailed',
 'llm_ms': None,
 'path': 'llm',
 'prompt_tokens': None,
 'query': 'q',
 'query_class': 'syntax',
 'query_complexity': None,
 'reasoning_tokens': None,
 'request_id': 'req-1',
 'script': None,
 'script_review_required': False,
 'supplied_doc_n': 2,
 'supplied_evidence_meta': [{'cited': False,
                             'doc_id': 'SA23-1380-70',
                             'duplicate_citation': False,
                             'end_char': 21,
                             'index': 1,
                             'page_label': '5',
                             'pdf_page_end': 5,
                             'pdf_page_start': 5,
                             'source_chars': 21,
                             'start_char': 0,
                             'text_clipped': False,
                             'text_sha256': 'dd2a0405a8eaf571285794760aca94eacce69f67ac6b611f2de17afcdcfd0a5d',
                             'truncated_end': False,
                             'truncated_start': False},
                            {'cited': False,
                             'doc_id': 'SC34-6428-08',
                             'duplicate_citation': False,
                             'end_char': 16,
                             'index': 2,
                             'page_label': '5',
                             'pdf_page_end': 5,
                             'pdf_page_start': 5,
                             'source_chars': 16,
                             'start_char': 0,
                             'text_clipped': False,
                             'text_sha256': '835b369459ab359d29d727a05aceaf296e15ddd75e3cacc08b9147d419824d5f',
                             'truncated_end': False,
                             'truncated_start': False},
                            {'cited': False,
                             'doc_id': 'SA23-1380-70',
                             'duplicate_citation': False,
                             'end_char': 24,
                             'index': 3,
                             'page_label': '5',
                             'pdf_page_end': 5,
                             'pdf_page_start': 5,
                             'source_chars': 24,
                             'start_char': 0,
                             'text_clipped': False,
                             'text_sha256': '90123c7d90aebaa66c18fc6f7526f3290e2d62270c0bf9b9b02dff0b0766d7f8',
                             'truncated_end': False,
                             'truncated_start': False}],
 'supplied_n': 3,
 'temperature': None,
 'total_tokens': None,
 'trap_type': None,
 'truncated': False,
 'ttft_ms': None,
 'units_omitted': None,
 'unmatched_citations': [],
 'verdict': 'pass',
 'verification_state': 'accepted',
 'warns': []}
_OFF_METRICS: dict = {'answer_completeness': 1.0,
 'answer_completeness_n': 1,
 'answer_llm_n': 1,
 'by_class': {'syntax': {'citation_precision': 0.5, 'citation_recall': 1.0, 'n': 1}},
 'by_complexity': {'unknown': {'n': 1, 'truncated': 0, 'truncation_rate': 0.0}},
 'by_failure': {},
 'by_verification_state': {'accepted': 1},
 'by_why': {'cited_explicit': 1},
 'citation_precision': 0.5,
 'citation_recall': 1.0,
 'errors': 0,
 'faithfulness': {'contradiction': 0.0,
                  'entailed': 1.0,
                  'judge_errors': 0,
                  'judged': 1,
                  'neutral': 0.0},
 'faithfulness_by_class': {'syntax': {'contradiction': 0.0,
                                      'entailed': 1.0,
                                      'judged': 1,
                                      'neutral': 0.0}},
 'grounded_rate': 1.0,
 'inferred_citations': 0,
 'inferred_index_off_gold': 0,
 'judged': 1,
 'queries': 1,
 'relevance': {'irrelevant': None,
               'judge_errors': 0,
               'judged': 0,
               'partial': None,
               'relevant': None},
 'state_mismatches': 0,
 'structural_fails': 0,
 'syntax_compliance': 0.0,
 'syntax_n': 1,
 'truncation_rate': 0.0,
 'unmapped_citations': 0}
_OFF_PROMPTS = [
    "EXCERPTS:\nSTEP1 open the panel.\n\n---\n\nUnrelated chunk.\n\nANSWER:\n" + _L2_ANSWER]


def test_l2_expansion_off_keeps_the_buffered_request_and_row(monkeypatch):
    """Request, row, metrics and judge prompt equal the recorded expand-off output."""
    hits = [_response_hit(f"c{n}", h["cite"], h["doc_id"], h["text"])
            for n, h in enumerate(_OFF_POOL, 1)]
    row, metrics, prompts, requests = _run_l2_stub(
        monkeypatch, _OFF_POOL, _answer_fields(_OFF_CITATIONS, _OFF_SUPPLIED, hits),
        expand_enabled=False)
    assert requests == [{"query": "q", "temperature": None}]
    assert isinstance(row.pop("elapsed_ms"), int)
    # Additions to the recorded output: the row records the size of the evidence the judge was
    # given and whether any of it was cut, and the removed-fragment count (None: no log join);
    # the run records its pool depth and judging rule.
    assert row == {**_OFF_ROW, "judge_evidence_chars": 44, "judge_evidence_cut": False,
                   "cites_rejected_fragment": None}
    assert metrics.pop("judge_evidence_rule")["version"] == "2"
    assert metrics == {**_OFF_METRICS, "pool_depth": 16,
                       "faithfulness": {**_OFF_METRICS["faithfulness"],
                                        "evidence_n": 1, "evidence_cut": 0, "unjudged": 0}}
    assert prompts == _OFF_PROMPTS


def test_l2_streamed_row_without_a_neighbour_keeps_the_pool_join(monkeypatch):
    """Same join fields and judge prompt as the buffered row for the multi-hit fixture; pool
    drift still fails closed."""
    hits = [_response_hit(f"c{n}", h["cite"], h["doc_id"], h["text"])
            for n, h in enumerate(_OFF_POOL, 1)]
    row, metrics, prompts, requests = _run_l2_stub(
        monkeypatch, _OFF_POOL, _answer_fields(_OFF_CITATIONS, _OFF_SUPPLIED, hits),
        expand_enabled=True)
    assert requests == [{"query": "q", "temperature": None, "stream": True}]
    joined = ("verdict", "failures", "citations", "cited_doc_ids", "unmatched_citations",
              "citation_precision", "citation_recall", "hit_doc_ids", "gold_retrieved",
              "judge_label", "truncated", "request_id", "path")
    assert {key: row[key] for key in joined} == {key: _OFF_ROW[key] for key in joined}
    assert "expansion_citations" not in row
    assert prompts == _OFF_PROMPTS
    # In-process the response is buffered: no first-token time is claimed.
    assert row["client_first_token_ms"] is None and row["decode_tps"] is None

    drifted = [_hit("SC34-6428-08 CICS Sys Def, p. 55", "SC34-6428-08", "Unrelated chunk.")]
    row, metrics, prompts, _ = _run_l2_stub(
        monkeypatch, drifted, _answer_fields([f"[1] {_PARENT_CITE}"], _OFF_SUPPLIED, hits),
        expand_enabled=True)
    assert row["verdict"] == "fail" and row["unmatched_citations"] == [f"[1] {_PARENT_CITE}"]
    assert prompts == [] and metrics["unmapped_citations"] == 1


_LONG_CITE = "SA23-1380-70 Synthetic Reference, Guide > Procedure, p. 9"


def _cited_pool_row(monkeypatch, texts: list[str], window: int = 262144):
    """run_l2 with expansion off over one pool hit per text, every one of them cited."""
    pool = [_hit(f"{_LONG_CITE}{n}", "SA23-1380-70", text) for n, text in enumerate(texts)]
    hits = [_response_hit(f"c{n}", h["cite"], h["doc_id"], h["text"]) for n, h in enumerate(pool, 1)]
    supplied = [_excerpt(n, h["cite"], h["doc_id"], h["text"]) for n, h in enumerate(pool, 1)]
    return _run_l2_stub(monkeypatch, pool,
                        _answer_fields([h["cite"] for h in pool], supplied, hits),
                        expand_enabled=False, window=window)


def test_l2_judge_reads_a_cited_passage_past_six_thousand_characters_whole(monkeypatch, tmp_path):
    """Support that sits past the first 6,000 characters of what the answer cited reaches the
    judge when the served window holds it; the row and the summary say nothing was cut."""
    from mainframe_rag.eval.answer_tier import write_summary

    passage = "STEP1 open the panel. " + "Filler sentence. " * 500 + "STEP2 verify the status."
    assert len(passage) == 8546
    row, metrics, prompts, _ = _cited_pool_row(monkeypatch, [passage])
    assert row["verdict"] == "pass", row["failures"]
    assert prompts == [f"EXCERPTS:\n{passage}\n\nANSWER:\n{_L2_ANSWER}"]
    assert (row["judge_evidence_chars"], row["judge_evidence_cut"]) == (8546, False)
    assert (metrics["faithfulness"]["evidence_n"], metrics["faithfulness"]["evidence_cut"]) == (1, 0)
    write_summary(tmp_path / "l2.md", [row], metrics)
    rule = metrics["judge_evidence_rule"]
    assert (f"- judge evidence: rule {rule['version']} ({rule['sha256'][:12]}), cut on 0 of 1 "
            "judged answers (records without a rule cut it at 6,000 characters)"
            ) in (tmp_path / "l2.md").read_text().splitlines()


def test_l2_judge_evidence_past_the_window_bound_is_cut_per_passage_and_marked(monkeypatch):
    """Above the window's bound no cited passage is dropped whole: a short one stays whole, the
    long one keeps what is left and ends with the cut marker, and the row and metrics say so."""
    from mainframe_rag.eval.judge_evidence import JUDGE_RESERVED_TOKENS

    short, long = "P1-HEAD " + "x" * 100, "P2-HEAD " + "y" * 8000
    # One character per token: 6,100 characters of evidence fit beside the answer and the reserve.
    window = JUDGE_RESERVED_TOKENS + len(_L2_ANSWER) + 6100
    row, metrics, prompts, _ = _cited_pool_row(monkeypatch, [short, long], window=window)
    # 6,100 - 7 (separator) - 108 (the short passage) - 27 (the marker) = 5,958 of the long one.
    evidence = f"{short}\n\n---\n\n{long[:5958]}\n…[truncated for the judge]"
    assert len(evidence) == 6100
    assert prompts == [f"EXCERPTS:\n{evidence}\n\nANSWER:\n{_L2_ANSWER}"]
    assert (row["judge_evidence_chars"], row["judge_evidence_cut"]) == (108 + 7 + 8008, True)
    assert (metrics["faithfulness"]["evidence_n"], metrics["faithfulness"]["evidence_cut"]) == (1, 1)
    assert metrics["faithfulness"]["unjudged"] == 0


def test_l2_row_whose_evidence_cannot_get_six_thousand_characters_is_not_judged(monkeypatch, tmp_path):
    """At a 4,096 window the judge could not see even the old rule's 6,000 characters: the row is
    not judged (no call, no label), stays out of the faithfulness rates and is counted apart."""
    from mainframe_rag.eval.answer_tier import write_summary

    passage = "STEP1 open the panel. " + "Filler sentence. " * 500 + "STEP2 verify the status."
    row, metrics, prompts, _ = _cited_pool_row(monkeypatch, [passage], window=4096)
    assert prompts == []
    assert "judge_label" not in row and row["verdict"] == "pass", row["failures"]
    assert row["judge_unjudged"] == "the cited evidence does not fit the judge's window"
    assert row["judge_evidence_chars"] == 8546
    f = metrics["faithfulness"]
    assert (f["judged"], f["entailed"], f["unjudged"], f["evidence_n"]) == (0, None, 1, 0)
    write_summary(tmp_path / "l2.md", [row], metrics)
    assert ("- judge evidence not judged: 1 answers whose cited evidence does not fit the judge's "
            "window (out of the faithfulness rates)") in (tmp_path / "l2.md").read_text().splitlines()


def test_judge_evidence_never_shows_a_cited_passage_as_the_marker_alone():
    """When even the bound cannot give every cut passage one character, nothing is shown."""
    from mainframe_rag.eval.judge_evidence import judge_evidence

    assert judge_evidence(["a" * 50] * 300, 6000) == (None, 300 * 50 + 299 * 7, True)


@pytest.mark.parametrize("expand_enabled", [False, True], ids=["expand-off", "expand-on"])
@pytest.mark.parametrize("hit_limit,rank,grounded", [
    pytest.param(16, 9, True, id="depth16-rank9"),
    pytest.param(16, 16, True, id="depth16-rank16"),
    pytest.param(16, 17, False, id="depth16-rank17"),
    pytest.param(12, 12, True, id="depth12-rank12"),
    pytest.param(12, 13, False, id="depth12-rank13"),
])
def test_l2_pool_depth_follows_answer_hit_limit(monkeypatch, tmp_path, expand_enabled, hit_limit,
                                                rank, grounded):
    """Expansion off and on: a cited hit within the depth grounds, one below fails its row with
    no judge call; metrics and the markdown summary record the depth."""
    from mainframe_rag.eval.answer_tier import run_l2, write_summary

    ranked = [_hit(f"SYN-{n:04d}-00 Synthetic Reference, p. {n}", f"SYN-{n:04d}-00", f"Chunk {n}.")
              for n in range(1, 21)]
    cited = ranked[rank - 1]
    hits = [_response_hit(f"c{n}", h["cite"], h["doc_id"], h["text"])
            for n, h in enumerate(ranked[:rank], 1)]
    supplied = [_excerpt(1, cited["cite"], cited["doc_id"], cited["text"])]
    prompts, _, searches = _stub_l2_stack(
        monkeypatch, ranked, _answer_fields([cited["cite"]], supplied, hits),
        expand_enabled=expand_enabled, hit_limit=hit_limit)
    rows, metrics = run_l2([_entry("DEPTH-1", gold=[cited["doc_id"]])], None, judge_enabled=True)
    [row] = rows
    assert searches == [{"query": "q", "limit": hit_limit}]
    assert metrics["pool_depth"] == hit_limit
    write_summary(tmp_path / "l2.md", rows, metrics)
    assert (f"- citation pool depth: {hit_limit} (sibling /v1/search hits, the answer's "
            "answer_hit_limit; older records used 8)") in (tmp_path / "l2.md").read_text().splitlines()
    if grounded:
        assert row["verdict"] == "pass", row["failures"]
        assert row["unmatched_citations"] == [] and row["cited_doc_ids"] == [cited["doc_id"]]
        assert (row["citation_precision"], row["citation_recall"]) == (1.0, 1.0)
        assert prompts == [f"EXCERPTS:\n{cited['text']}\n\nANSWER:\n{_L2_ANSWER}"]
        assert metrics["structural_fails"] == 0
    else:
        assert row["verdict"] == "fail"
        assert row["unmatched_citations"] == [cited["cite"]]
        assert row["failures"] == [
            f"1 validated citation(s) not in the fetched hit set: {[cited['cite']]}"]
        assert prompts == []
        assert metrics["structural_fails"] == 1 and metrics["unmapped_citations"] == 1


def test_expansion_citation_excerpts_follow_the_prompt_slot():
    """A bare citation maps to every added excerpt carrying its line; a [n] prefix selects that
    slot's added excerpt only. The excerpt, not the stored hit, is returned."""
    from mainframe_rag.eval.judging import expansion_citation_excerpts

    pool = [_response_hit("c1", _PARENT_CITE, "SA23-1380-70", "STEP1.")]
    hits = [_response_hit("c1", _PARENT_CITE, "SA23-1380-70", "STEP1."),
            _response_hit("c2", _NEIGHBOUR_CITE, "SA23-1380-70", "STEP2 stored.", parent="c1"),
            _response_hit("c3", _NEIGHBOUR_CITE, "SA23-1380-70", "STEP3 stored.", parent="c1")]
    supplied = [_excerpt(1, _PARENT_CITE, "SA23-1380-70", "STEP1."),
                _excerpt(2, _NEIGHBOUR_CITE, "SA23-1380-70", "STEP2."),
                _excerpt(3, _NEIGHBOUR_CITE, "SA23-1380-70", "STEP3.")]

    def excerpts(citation, hits=hits, supplied=supplied, pool=pool):
        return expansion_citation_excerpts(citation, hits, supplied, pool)

    assert excerpts(_NEIGHBOUR_CITE) == supplied[1:]
    assert excerpts(f"[3] {_NEIGHBOUR_CITE}") == [supplied[2]]
    # A prefix naming any other slot grounds nothing (no fallback to the line).
    assert excerpts(f"[1] {_NEIGHBOUR_CITE}") == []
    assert excerpts(f"[3] {_NEIGHBOUR_CITE}", supplied=supplied[:2]) == []
    # A retrieved hit is never grounded by this join; nor is an omitted excerpt.
    assert excerpts(f"[1] {_PARENT_CITE}") == []
    assert excerpts(_PARENT_CITE) == []
    assert excerpts(_NEIGHBOUR_CITE, supplied=supplied[:1]) == []


def test_a_line_shared_with_an_unpooled_retrieved_hit_grounds_nothing():
    """Grounded only when every hit and excerpt under the line is an added neighbour or pooled;
    pooling the retrieved hit restores it."""
    from mainframe_rag.eval.judging import expansion_citation_excerpts

    pool = [_response_hit("c1", _PARENT_CITE, "SA23-1380-70", "STEP1.")]
    hits = [_response_hit("c1", _PARENT_CITE, "SA23-1380-70", "STEP1."),
            _response_hit("c2", _NEIGHBOUR_CITE, "SA23-1380-70", "STEP2 retrieved."),
            _response_hit("c3", _NEIGHBOUR_CITE, "SA23-1380-70", "STEP2 neighbour.", parent="c1")]
    supplied = [_excerpt(1, _PARENT_CITE, "SA23-1380-70", "STEP1."),
                _excerpt(2, _NEIGHBOUR_CITE, "SA23-1380-70", "STEP2 retrieved."),
                _excerpt(3, _NEIGHBOUR_CITE, "SA23-1380-70", "STEP2 neighbour.")]
    for citation in (_NEIGHBOUR_CITE, f"[2] {_NEIGHBOUR_CITE}", f"[3] {_NEIGHBOUR_CITE}"):
        assert expansion_citation_excerpts(citation, hits, supplied, pool) == []
        # The retrieved hit trimmed out of the prompt changes nothing.
        assert expansion_citation_excerpts(citation, hits, [supplied[0], supplied[2]], pool) == []
    pooled = [*pool, hits[1]]
    assert expansion_citation_excerpts(_NEIGHBOUR_CITE, hits, supplied, pooled) == [supplied[2]]
    # A pool without chunk ids cannot vouch for a chunk.
    anonymous = [*pool, _hit(_NEIGHBOUR_CITE, "SA23-1380-70", "STEP2 retrieved.")]
    assert expansion_citation_excerpts(f"[3] {_NEIGHBOUR_CITE}", hits, supplied, anonymous) == []


def test_expanded_judge_evidence_reads_the_cited_neighbour_excerpts():
    """A bare line reads the pool hit and every excerpt added under it; a [n] prefix reads that
    excerpt alone; a citation neither pooled nor added adds no text."""
    from mainframe_rag.eval.judge_evidence import cited_passages, expanded_cited_passages

    pool = [_response_hit("c1", _PARENT_CITE, "SA23-1380-70", "STEP1.")]
    hits = [_response_hit("c1", _PARENT_CITE, "SA23-1380-70", "STEP1."),
            _response_hit("c2", _PARENT_CITE, "SA23-1380-70", "STEP2 stored.", parent="c1"),
            _response_hit("c3", _NEIGHBOUR_CITE, "SA23-1380-70", "STEP3 stored.", parent="c1")]
    supplied = [_excerpt(1, _PARENT_CITE, "SA23-1380-70", "STEP1."),
                _excerpt(2, _PARENT_CITE, "SA23-1380-70", "STEP2."),
                _excerpt(3, _NEIGHBOUR_CITE, "SA23-1380-70", "STEP3.")]

    def evidence(*citations):
        return _judge_join(expanded_cited_passages(list(citations), pool, hits, supplied))

    assert evidence(_PARENT_CITE) == ("STEP1.\n\n---\n\nSTEP2.", [])
    assert evidence(f"[2] {_PARENT_CITE}") == ("STEP2.", [])
    assert evidence(f"[1] {_PARENT_CITE}") == ("STEP1.", [])
    assert evidence(_NEIGHBOUR_CITE, "SX00-0000-00 Absent, p. 1") == (
        "STEP3.", ["SX00-0000-00 Absent, p. 1"])
    assert evidence(f"[1] {_NEIGHBOUR_CITE}") == ("", [f"[1] {_NEIGHBOUR_CITE}"])
    # With no excerpt added under a line the text is the pool join's.
    assert _judge_join(expanded_cited_passages([_PARENT_CITE], pool, hits[:1], supplied[:1])) == (
        _judge_join(cited_passages([_PARENT_CITE], pool)))


def test_a_pooled_chunk_expansion_added_again_is_judged_once(monkeypatch):
    """Selection can drop a pooled chunk that expansion then adds back as a
    neighbour: the pool grounds its citation and its text reaches the judge once."""
    from mainframe_rag.eval.judge_evidence import expanded_cited_passages

    pool = [_response_hit("c1", _PARENT_CITE, "SA23-1380-70", "STEP1 open the panel."),
            _response_hit("c4", _NEIGHBOUR_CITE, "SA23-1380-70", "STEP2 verify the status.")]
    hits = [pool[0], {**pool[1], "neighbour_of": "c1"}]
    supplied = [_excerpt(1, _PARENT_CITE, "SA23-1380-70", "STEP1 open the panel."),
                _excerpt(2, _NEIGHBOUR_CITE, "SA23-1380-70", "STEP2 verify the status.")]
    once = "STEP1 open the panel.\n\n---\n\nSTEP2 verify the status."
    assert _judge_join(expanded_cited_passages(
        [_PARENT_CITE, _NEIGHBOUR_CITE], pool, hits, supplied)) == (once, [])
    assert _judge_join(expanded_cited_passages(
        [f"[1] {_PARENT_CITE}", f"[2] {_NEIGHBOUR_CITE}"], pool, hits, supplied)) == (once, [])
    row, _, prompts, _ = _run_l2_stub(
        monkeypatch, pool, _answer_fields([_PARENT_CITE, _NEIGHBOUR_CITE], supplied, hits),
        expand_enabled=True)
    assert row["verdict"] == "pass", row["failures"]
    assert "expansion_citations" not in row
    assert prompts == [f"EXCERPTS:\n{once}\n\nANSWER:\n{_L2_ANSWER}"]


def _real_run_l2(monkeypatch, *, expand: str, retrieved: list, cited: str, payloads: dict,
                 limits: list | None = None):
    """The real run_l2 over the real app lifespan with doubles for retrieval (asked limits go to
    'limits'), the chunk reader, the model (cites 'cited') and the judge. Candidate selection
    is off; ANSWER_HIT_LIMIT is 16. Returns the row, the metrics and the judge's prompts."""
    from types import SimpleNamespace

    import fastapi.testclient as testclient_mod

    from mainframe_rag.agent import answer as answer_mod
    from mainframe_rag.agent import app as app_mod
    from mainframe_rag.eval.answer_tier import run_l2
    from mainframe_rag.ports import ChatResult, TokenUsage
    from tests.fakes import StoredChunksFake
    from tests.helpers_agent_local import set_agent_env

    set_agent_env(monkeypatch, ANSWER_EXPAND_ENABLED=expand, ANSWER_SELECT_ENABLED="false",
                  ANSWER_HIT_LIMIT="16")

    def search(*_args, **kwargs):
        if limits is not None:
            limits.append(kwargs.get("limit"))
        return list(retrieved[: kwargs.get("limit") or len(retrieved)]), "nl", {
            "embed_ms": 1, "qdrant_ms": 2}

    class Model:
        def chat(self, messages, *args, **kwargs):
            return ChatResult(content=f"Restart it from the panel.\n\nCitations:\n- {cited}\n",
                              finish_reason="stop", usage=TokenUsage())

    class Client(testclient_mod.TestClient):
        def __enter__(self):
            client = super().__enter__()
            monkeypatch.setattr(app_mod, "llm", Model())
            monkeypatch.setattr(app_mod, "qdrant", StoredChunksFake(payloads))
            return client

    prompts: list[str] = []

    class Judge:
        def __init__(self, settings):
            pass

        def chat(self, messages, *, temperature, reasoning_effort):
            prompts.append(messages[1].content)
            return SimpleNamespace(content='{"label": "entailed"}')

        def close(self):
            pass

    monkeypatch.setattr(app_mod, "retrieve_search", search)
    monkeypatch.setattr(testclient_mod, "TestClient", Client)
    monkeypatch.setattr(answer_mod, "HttpxLLMClient", Judge)
    entry = {**_entry("EXP-REAL", gold=["SYN-0001-00"]),
             "query": "How do I restart the widget service?"}
    rows, metrics = run_l2([entry], None, judge_enabled=True)
    [row] = rows
    return row, metrics, prompts


@pytest.mark.parametrize("expand", ["false", "true"])
def test_l2_grounds_a_cited_rank_9_hit_in_the_answer_deep_pool(
    monkeypatch, servable_representation_gate, expand
):
    """An 8-deep pool would fail the row closed; the pool asks for answer_hit_limit (16), like
    the answer's retrieval. Off, the judge reads the pool hit; on, also the added neighbour."""
    from mainframe_rag.eval.answer_tier import gate_l2
    from tests.test_answer_expand import Corpus

    corpus = Corpus().add([("A", [(3, 3), (4, 4), (4, 4)])]
                          + [(f"S{n}", [(100 * n, 100 * n)]) for n in range(1, 8)])
    top, neighbour, deep = corpus.hit("A#0", 0.99), corpus.hit("A#1"), corpus.hit("A#2", 0.2)
    assert neighbour.cite == deep.cite != top.cite
    retrieved = [top, *(corpus.hit(f"S{n}#0", 0.9 - n / 100) for n in range(1, 8)), deep]
    limits: list = []
    row, metrics, prompts = _real_run_l2(
        monkeypatch, expand=expand, retrieved=retrieved, cited=deep.cite, payloads=corpus.payloads,
        limits=limits)
    # The sibling /v1/search pool, then the answer's retrieval: one depth.
    assert limits == [16, 16]
    assert metrics["pool_depth"] == 16
    assert row["citations"] == [deep.cite]
    # Nine retrieved hits; on, one neighbour more (the other page-4 chunk is the rank-9 hit).
    assert row["supplied_n"] == (10 if expand == "true" else 9)
    assert row["verdict"] == "pass", row["failures"]
    assert row["unmatched_citations"] == [] and row["cited_doc_ids"] == ["SYN-0001-00"]
    assert "expansion_citations" not in row
    evidence = "A#2\n\n---\n\nA#1" if expand == "true" else "A#2"
    assert prompts == [f"EXCERPTS:\n{evidence}\n\nANSWER:\nRestart it from the panel."]
    assert metrics["structural_fails"] == 0 and metrics["unmapped_citations"] == 0
    assert gate_l2(metrics) == ("pass", [])


def test_l2_real_run_grounds_a_next_page_neighbour(monkeypatch, servable_representation_gate):
    """Grounded by its recorded provenance under a line no retrieved hit carries."""
    from tests.test_answer_expand import Corpus

    corpus = Corpus().add([("A", [(3, 3), (4, 4)])])
    top, neighbour = corpus.hit("A#0", 0.99), corpus.hit("A#1")
    row, metrics, prompts = _real_run_l2(
        monkeypatch, expand="true", retrieved=[top], cited=neighbour.cite, payloads=corpus.payloads)
    assert row["verdict"] == "pass", row["failures"]
    assert row["expansion_citations"] == [neighbour.cite] and row["unmatched_citations"] == []
    assert prompts == ["EXCERPTS:\nA#1\n\nANSWER:\nRestart it from the panel."]
    assert metrics["structural_fails"] == 0


@pytest.mark.parametrize("neighbour_page,grounded_by_expansion,evidence", [
    pytest.param(4, True, "A#1", id="next-page-neighbour"),
    pytest.param(3, False, "A#0\n\n---\n\nA#1", id="same-page-neighbour"),
])
def test_l2_join_round_trips_the_agent_stream_final(
    monkeypatch, servable_representation_gate, neighbour_page, grounded_by_expansion, evidence
):
    """A next-page neighbour is grounded by provenance; a same-page neighbour repeats its
    parent's line, so the pool grounds it and the judge reads both excerpts."""
    from mainframe_rag.agent import app as app_mod
    from mainframe_rag.eval.answer_tier import apply_l2_measurements
    from mainframe_rag.eval.answers import ResponseJoin, run_query
    from mainframe_rag.eval.judge_evidence import expanded_cited_passages
    from mainframe_rag.ports import ChatResult, TokenUsage
    from tests.fakes import StoredChunksFake
    from tests.helpers_agent_local import agent_client
    from tests.test_answer_expand import Corpus

    corpus = Corpus().add([("A", [(3, 3), (neighbour_page, neighbour_page)])])
    retrieved, neighbour = corpus.hit("A#0"), corpus.hit("A#1")
    assert (neighbour.cite != retrieved.cite) is grounded_by_expansion

    class Model:
        def chat(self, messages, *args, **kwargs):
            return ChatResult(content=f"Restart it from the panel.\n\nCitations:\n- {neighbour.cite}\n",
                              finish_reason="stop", usage=TokenUsage())

    def search(*_args, **_kwargs):
        return [retrieved], "nl", {"embed_ms": 1, "qdrant_ms": 2}

    entry = {**_entry("EXP-RT", gold=["SYN-0001-00"]), "query": "How do I restart the widget service?"}
    with agent_client(monkeypatch, llm=Model(), search=search,
                      env={"ANSWER_EXPAND_ENABLED": "true"}) as client:
        monkeypatch.setattr(app_mod, "qdrant", StoredChunksFake(corpus.payloads))
        pool = client.post("/v1/search", json={"query": entry["query"], "limit": 8}).json()["hits"]
        join = ResponseJoin()
        row = run_query(client, entry, None, pool, temperature=None, stream=True, response_join=join)
    assert [hit["chunk_id"] for hit in pool] == [retrieved.chunk_id]
    assert row["citations"] == [neighbour.cite]
    assert join.hits is not None and join.supplied is not None
    apply_l2_measurements(row, entry, pool, {}, expansion=join)
    assert row["verdict"] == "pass", row["failures"]
    assert row["unmatched_citations"] == []
    assert row.get("expansion_citations") == ([neighbour.cite] if grounded_by_expansion else None)
    assert row["cited_doc_ids"] == ["SYN-0001-00"]
    assert _judge_join(expanded_cited_passages(
        row["citations"], pool, join.hits, join.supplied)) == (evidence, [])


def _stored_report(tmp_path, rows: list[tuple[str, list[str]]]):
    """An answer-eval report kept with excerpt text: per row the answer, its cited flags and texts."""
    import json

    path = tmp_path / "report.json"
    results = []
    for n, (answer, texts) in enumerate(rows, 1):
        results.append({
            "id": f"R{n}", "path": "llm", "expected_behavior": "answer", "verdict": "pass",
            "failures": [], "answer": answer, "citations": [f"SYN-0001-00 Synthetic, p. {n}"],
            "supplied_evidence_meta": [{"index": i, "cited": True} for i, _ in enumerate(texts, 1)]
                                      + [{"index": len(texts) + 1, "cited": False}],
            "supplied_evidence_text": [{"index": i, "text": t} for i, t in enumerate(texts, 1)]
                                      + [{"index": len(texts) + 1, "text": "UNCITED"}],
        })
    path.write_text(json.dumps({"params": {"keep_evidence_text": True}, "results": results}))
    return path


def test_rule_comparison_rejudges_stored_answers_under_both_rules_and_prints_counts(
        monkeypatch, tmp_path, capsys):
    """Same stored answers, judged once per evidence rule; the output holds counts only."""
    import json
    from types import SimpleNamespace

    from mainframe_rag import config
    from mainframe_rag.agent import answer as answer_mod
    from mainframe_rag.eval import judge_rule_compare

    long = "Opening line. " + "Filler sentence. " * 400 + "SUPPORT-TAIL"
    report = _stored_report(tmp_path, [("Short answer.", ["SUPPORT-TAIL short."]),
                                       ("Long answer.", [long])])
    seen: list[str] = []

    class Judge:
        def __init__(self, settings):
            pass

        def chat(self, messages, *, temperature, reasoning_effort):
            seen.append(messages[1].content)
            supported = "SUPPORT-TAIL" in messages[1].content
            return SimpleNamespace(content='{"label": "%s"}' % ("entailed" if supported else "neutral"))

        def close(self):
            pass

    monkeypatch.setattr(answer_mod, "HttpxLLMClient", Judge)
    monkeypatch.setattr(config, "load_settings", lambda: SimpleNamespace(llm_max_model_len=262144))
    assert judge_rule_compare.main(["--report", str(report)]) == 0
    out = capsys.readouterr().out
    assert json.loads(out) == {
        "answers": 2, "judged_both": 2, "verdicts_equal": 1,
        "verdicts_changed": {"neutral->entailed": 1}, "old_rule_cut": 1,
        "new_rule_unjudged": 0, "judge_errors": 0}
    assert len(seen) == 4 and not any(word in out for word in ("SUPPORT", "Filler", "answer."))


def test_rule_comparison_refuses_a_report_without_evidence_text(tmp_path, capsys):
    import json

    from mainframe_rag.eval import judge_rule_compare

    path = tmp_path / "report.json"
    path.write_text(json.dumps({"params": {"keep_evidence_text": False}, "results": []}))
    assert judge_rule_compare.main(["--report", str(path)]) == 2
    assert capsys.readouterr().err.strip() == (
        "judge-rule comparison: the report holds no evidence text; rerun the answer eval "
        "with --keep-evidence-text")
