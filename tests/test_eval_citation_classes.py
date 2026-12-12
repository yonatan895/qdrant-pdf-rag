"""Rejected citation lines of streamed answers, classified by rule (docs/eval.md, "Rejected
citation lines"). The lines come from the agent's own citation functions and are reconciled with
parse_answer's three counters; every document, title and line here is invented."""

from __future__ import annotations

import json

import pytest

from mainframe_rag.eval import citation_classes as cc

E1 = "SA22-0000-00 Synthetic Reference, Chapter 2 > IEA500I, p. 1-6"
E2 = "SA22-0000-00 Synthetic Reference, Chapter 3 > IEA501I, p. 7"
E3 = "night-runbook Night Shift Runbook, Restart > Step 4, p. 2"
SUPPLIED = [{"index": 1, "doc_id": "SA22-0000-00", "citation": E1},
            {"index": 2, "doc_id": "SA22-0000-00", "citation": E2},
            {"index": 3, "doc_id": "night-runbook", "citation": E3}]


@pytest.mark.parametrize(("line", "expected"), [
    pytest.param("SA22-0000-00 synthetic reference, chapter 3 > iea501i, p. 7", "formatting",
                 id="N1-case"),
    pytest.param("SA22-0000-00 Synthetic Reference,  Chapter 3 >\tIEA501I, p. 7", "formatting",
                 id="N2-whitespace"),
    pytest.param(E2 + ".", "formatting", id="N3-trailing-period"),
    pytest.param("SA22-0000-00 Synthetic Reference, Chapter 2 > IEA500I, p. 1\u20136", "formatting",
                 id="N4-dash"),
    pytest.param("SA22-0000-00 Synthetic Reference, \uff23hapter 3 > IEA501I, p. 7", "formatting",
                 id="N5-unicode-form"),
    pytest.param("SA22-0000-00 Synthetic Reference, Chapter 3 > IEA501I, page 7", "formatting",
                 id="N6-page-word"),
    pytest.param("SA22-0000-00 Synthetic Reference, Chapter 3 \u203a IEA501I, p. 7", "formatting",
                 id="N7-heading-separator"),
    pytest.param("SA22-0000-00 Synthetic Reference, **Chapter 3** > IEA501I, p. 7", "formatting",
                 id="N8-emphasis"),
    pytest.param("SA22-0000-00 Synthetic Reference, Chapter 9 > Elsewhere, p. 7", "location",
                 id="heading-not-supplied"),
    pytest.param("SA22-0000-00 Synthetic Reference, Chapter 3 > IEA501I, p. 8", "location",
                 id="page-not-supplied"),
    pytest.param("night-runbook Night Shift Runbook, Restart > Step 5, p. 2", "location",
                 id="filename-stem-document"),
    pytest.param("SA22-0000-00 Synthetic Reference > Chapter 3 > IEA501I", "location",
                 id="fragment-of-a-supplied-document"),
    pytest.param("GC28-1111-00 Other Guide, Part 1 > Intro, p. 3", "unsupplied",
                 id="document-number-not-supplied"),
    pytest.param("day-runbook Day Runbook, Start > Step 1, p. 1", "unsupplied",
                 id="run-known-document-not-supplied"),
    pytest.param("see the restart notes", "other", id="no-document"),
    pytest.param("Restart-time checks come first, Part 2, p. 4", "other",
                 id="hyphenated-prose-word"),
    # Formatting and a real difference together is not formatting alone.
    pytest.param("SA22-0000-00 synthetic reference, chapter 9 > elsewhere, p. 7", "location",
                 id="formatting-plus-location"),
])
def test_each_rejected_line_gets_the_first_class_that_applies(line, expected):
    assert cc.classify_line(line, SUPPLIED, known_doc_ids={"day-runbook"}) == expected


def test_formatting_needs_exactly_one_allowed_citation():
    """Two supplied citations that differ only in case: a line that equals both under the
    formatting rules cannot say which one it meant."""
    upper = "SA22-0000-00 Synthetic Reference, Chapter 3 > IEA501I, p. 7"
    lower = "SA22-0000-00 Synthetic Reference, chapter 3 > iea501i, p. 7"
    supplied = [{"index": 1, "doc_id": "SA22-0000-00", "citation": upper},
                {"index": 2, "doc_id": "SA22-0000-00", "citation": lower}]
    line = "SA22-0000-00 SYNTHETIC REFERENCE, CHAPTER 3 > IEA501I, p. 7"
    assert cc.classify_line(line, supplied, known_doc_ids=set()) == "location"


FORMATTED = "SA22-0000-00 Synthetic Reference, Chapter 3 \u203a IEA501I, p. 7."
RAW_EACH = (
    "IEA501I reports a restart.\n"
    "SA22-0000-00 Synthetic Reference > Chapter 3 > IEA501I\n"
    "\nCitations:\n"
    f"- {E1}\n"
    f"- {FORMATTED}\n"
    "- SA22-0000-00 Synthetic Reference, Chapter 9 > Elsewhere, p. 7\n"
    "- GC28-1111-00 Other Guide, Part 1 > Intro, p. 3\n"
    "- see the restart notes\n"
)
RAW_ZERO = ("IEA500I reports a rejected command.\n\n"
            "Citations:\n- GC28-1111-00 Other Guide, Part 1 > Intro, p. 3\n")


def test_rejected_lines_reconcile_with_the_agents_counters():
    """Every line parse_answer counts, in its order, with the counter that counted it."""
    from mainframe_rag.agent.answer import parse_answer

    row = cc.capture_row(RAW_EACH, {"citations": [E1], "supplied_evidence": SUPPLIED})
    assert cc.rejected_lines(RAW_EACH, SUPPLIED) == [
        (FORMATTED, "unmapped"),
        ("SA22-0000-00 Synthetic Reference, Chapter 9 > Elsewhere, p. 7", "unmapped"),
        ("GC28-1111-00 Other Guide, Part 1 > Intro, p. 3", "unmapped"),
        ("see the restart notes", "shape_bad"),
        ("SA22-0000-00 Synthetic Reference > Chapter 3 > IEA501I", "fragment"),
    ]
    parsed = parse_answer(RAW_EACH, cc.prompt_evidence(SUPPLIED))
    assert (row["cites_rejected_shape_bad"], row["cites_rejected_unmapped"],
            row["cites_rejected_fragment"]) == (parsed.cites_rejected_shape_bad,
                                                parsed.cites_rejected_unmapped,
                                                parsed.cites_rejected_fragment) == (1, 3, 1)
    assert row["raw_text"] == RAW_EACH
    assert row["supplied"] == SUPPLIED
    assert row["citations"] == [E1]


EXPECTED_COUNTS = {
    "rows": 3, "answers": 2, "not_captured": 1, "answers_with_rejected": 2,
    "zero_validated": 1, "not_reconciled": 0, "not_reproduced": 0, "lines": 6,
    "by_class": {"formatting": 1, "location": 2, "unsupplied": 2, "other": 1},
    "by_counter": {
        "shape_bad": {"formatting": 0, "location": 0, "unsupplied": 0, "other": 1},
        "unmapped": {"formatting": 1, "location": 1, "unsupplied": 2, "other": 0},
        "fragment": {"formatting": 0, "location": 1, "unsupplied": 0, "other": 0},
    },
}


def test_the_report_mode_prints_numbers_per_class_and_per_counter(tmp_path, capsys):
    rows = [
        {"id": "A", **cc.capture_row(RAW_EACH, {"citations": [E1], "supplied_evidence": SUPPLIED})},
        {"id": "B", **cc.capture_row(RAW_ZERO, {"citations": [], "supplied_evidence": SUPPLIED})},
        {"id": "C", "raw_text": None},
    ]
    assert cc.class_counts(rows) == EXPECTED_COUNTS
    path = tmp_path / "citations.json"
    path.write_text(json.dumps({"schema": cc.SCHEMA, "rows": rows}))
    assert cc.main([str(path)]) == 0
    out = capsys.readouterr()
    assert json.loads(out.out) == EXPECTED_COUNTS
    assert "Elsewhere" not in out.out + out.err


def test_a_capture_the_parser_does_not_reproduce_is_counted():
    """The validated list is the agent's: rebuilt evidence that gives another list (an older or
    different agent) is counted as not reproduced."""
    rows = [{"id": "A", **cc.capture_row(RAW_EACH, {"citations": [E2], "supplied_evidence": SUPPLIED})}]
    assert cc.class_counts(rows)["not_reproduced"] == 1


@pytest.mark.parametrize("content", [
    "not json",
    json.dumps({"schema": "other", "rows": []}),
    json.dumps({"schema": "eval_answers_citations/1", "rows": [{"raw_text": 1}]}),
    json.dumps({"schema": "eval_answers_citations/1",
                "rows": [{"raw_text": "x", "citations": [], "supplied": [{"index": 1}]}]}),
])
def test_an_unreadable_capture_is_refused_with_a_fixed_message(tmp_path, capsys, content):
    path = tmp_path / "citations.json"
    path.write_text(content)
    assert cc.main([str(path)]) == 2
    assert capsys.readouterr().err.strip() == cc.REFUSAL
