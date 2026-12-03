"""Unit tests for scripts/verify_golden.py pure logic (no Qdrant/network)."""

import json
from collections import Counter, defaultdict
from pathlib import Path

from scripts.build_golden_corpus import must_not_message_errors
from scripts.verify_golden import (
    CorpusFacts,
    DocFacts,
    find_duplicate_queries,
    load_entries,
    verify_entry,
)

from mainframe_rag.eval.datasets import GoldenEntry


def _facts() -> CorpusFacts:
    return CorpusFacts(
        docs={
            "SC23-6883-70": DocFacts(
                pages={"4-12", "5-1"},
                headings=["chapter 4 > mounting", "chapter 9 > editing"],
                message_ids={"EZD1205I"},
                title="NFS Guide",
            ),
            "SA23-2230-60": DocFacts(pages={"2-1"}, headings=["chapter 2"], message_ids=set(), title="Old book"),
            "SA38-0677-70": DocFacts(pages={"7-1"}, headings=["iea500i"], message_ids={"IEA500I", "IEA501I"}, title="Messages"),
            "SA38-0674-70": DocFacts(pages={"3-1"}, headings=["csv"], message_ids={"IEA501I"}, title="Other messages"),
        },
        msg_docs={"IEA501I": {"SA38-0674-70", "SA38-0677-70"}, "EZD1205I": {"SC23-6883-70"}},
        points=4,
    )


def test_verify_entry_clean_pass():
    entry = GoldenEntry(
        id="doc-01",
        query="SC23-6883-70",
        query_class="doc_number",
        expected_doc_ids=["SC23-6883-70"],
        expected_heading="Mounting",
        expected_page="4-12",
        source="operator-history",
    )
    fails, warns = verify_entry(entry, _facts())
    assert fails == [] and warns == []


def test_verify_entry_fails_on_unknown_docs():
    entry = GoldenEntry(query="x", expected_doc_ids=["NOPE-1"], must_not_retrieve=["NOPE-2"])
    fails, _ = verify_entry(entry, _facts())
    assert any("NOPE-1" in f for f in fails)
    assert any("NOPE-2" in f for f in fails)
    dup = GoldenEntry(query="x", expected_doc_ids=["SC23-6883-70", "SC23-6883-70"])
    fails, _ = verify_entry(dup, _facts())
    assert any("duplicate expected_doc_ids" in f for f in fails)


def test_verify_entry_fails_on_missing_heading_and_page():
    entry = GoldenEntry(
        query="q",
        expected_doc_ids=["SC23-6883-70"],
        expected_heading="Nonexistent",
        expected_page="9-99",
    )
    fails, _ = verify_entry(entry, _facts())
    assert any("heading" in f for f in fails)
    assert any("page" in f for f in fails)


def test_verify_entry_message_id_must_be_in_expected_doc_payload():
    entry = GoldenEntry(
        id="msg-01",
        query="IEA500I rejected before IOS init",
        query_class="message_id",
        expected_doc_ids=["SA38-0677-70"],
        source="operator-history",
    )
    fails, warns = verify_entry(entry, _facts())
    assert fails == [] and warns == []  # IEA500I is in SA38-0677-70's payload

    entry_bad = GoldenEntry(
        id="msg-02",
        query="EZD1205I odd code",
        query_class="message_id",
        expected_doc_ids=["SA38-0677-70"],
        source="operator-history",
    )
    fails, _ = verify_entry(entry_bad, _facts())
    assert any("EZD1205I" in f for f in fails)


def test_verify_entry_broken_sibling_trap_fails():
    """Broken: the expected doc carries the sibling ID but not the query's own message ID."""
    entry = GoldenEntry(
        id="msg-02",
        query="EZD1205I code",
        query_class="message_id",
        expected_doc_ids=["SA38-0677-70"],
        must_not_message_ids=["IEA501I"],
        source="operator-history",
    )
    fails, _ = verify_entry(entry, _facts())
    assert any("trap is broken" in f for f in fails)


def test_verify_entry_same_volume_sibling_trap_allowed():
    """The expected doc carries both the query's ID and the must_not sibling."""
    entry = GoldenEntry(
        id="msg-03",
        query="IEA500I explanation",
        query_class="message_id",
        expected_doc_ids=["SA38-0677-70"],
        must_not_message_ids=["IEA501I"],
        source="operator-history",
    )
    fails, warns = verify_entry(entry, _facts())
    assert not any("trap is broken" in f for f in fails)
    assert fails == [] and warns == []


def test_verify_entry_nonexistent_sibling_trap_fails():
    entry = GoldenEntry(
        id="msg-04",
        query="q",
        query_class="message_id",
        expected_doc_ids=["SC23-6883-70"],
        must_not_message_ids=["ZZZ9999I"],
        source="operator-history",
    )
    fails, _ = verify_entry(entry, _facts())
    assert any("does not exist" in f for f in fails)


def _builder_msg_docs() -> defaultdict[str, Counter]:
    """The builder's payload map: message id -> Counter of doc ids carrying it."""
    msg_docs: defaultdict[str, Counter] = defaultdict(Counter)
    msg_docs["IEF450I"]["DOC-B"] += 1
    msg_docs["IEF450I"]["DOC-S"] += 1
    msg_docs["IEF451I"]["DOC-A"] += 1
    msg_docs["IEF451I"]["DOC-S"] += 1
    return msg_docs


def _builder_entry(id_: str, docs: list[str], must_not: list[str], query: str = "What does IEF450I report?") -> dict:
    return {"id": id_, "query": query, "expected_doc_ids": docs, "must_not_message_ids": must_not}


def test_builder_reports_trap_inside_expected_doc_without_query_id():
    """Broken: DOC-A carries the trap IEF451I but not the query's own IEF450I."""
    msg_docs = _builder_msg_docs()
    errors = must_not_message_errors(_builder_entry("SYN-1", ["DOC-A"], ["IEF451I"]), msg_docs)
    assert errors == [
        ("SYN-1: must_not id IEF451I present inside expected doc DOC-A which does not carry "
         "the query's own message id; trap is broken")
    ]
    assert sorted(msg_docs) == ["IEF450I", "IEF451I"]  # the lookups insert no stray keys


def test_builder_allows_same_volume_sibling_and_unrelated_expected_doc():
    msg_docs = _builder_msg_docs()
    # DOC-S carries both the query's id and the trap: one page documenting adjacent messages.
    assert must_not_message_errors(_builder_entry("SYN-2", ["DOC-S"], ["IEF451I"]), msg_docs) == []
    # DOC-B does not carry the trap at all.
    assert must_not_message_errors(_builder_entry("SYN-3", ["DOC-B"], ["IEF451I"]), msg_docs) == []
    assert sorted(msg_docs) == ["IEF450I", "IEF451I"]


def test_builder_query_id_absent_from_corpus_leaves_later_absent_trap_checks_intact():
    """A query id the corpus lacks is not inserted, so a later entry naming it as a trap is still absent."""
    msg_docs = _builder_msg_docs()
    first = must_not_message_errors(_builder_entry("SYN-4", ["DOC-A"], ["IEF451I"], "What does IEF452I report?"),
                                    msg_docs)
    assert first == [
        ("SYN-4: must_not id IEF451I present inside expected doc DOC-A which does not carry "
         "the query's own message id; trap is broken")
    ]
    assert "IEF452I" not in msg_docs
    later = must_not_message_errors(_builder_entry("SYN-5", ["DOC-B"], ["IEF452I"]), msg_docs)
    assert later == ["SYN-5: must_not message id IEF452I absent from corpus"]


def test_find_duplicate_queries():
    entries = [
        GoldenEntry(query="Same Query", expected_doc_ids=["SC23-6883-70"]),
        GoldenEntry(query="same query ", expected_doc_ids=["SC23-6883-70"]),
        GoldenEntry(query="other", expected_doc_ids=["SC23-6883-70"]),
    ]
    assert find_duplicate_queries(entries) == [("same query", 2)]


def test_load_entries_collects_per_line_errors(tmp_path: Path):
    path = tmp_path / "golden.jsonl"
    path.write_text(
        json.dumps({"query": "ok", "expected_doc_ids": ["SC23-6883-70"]}) + "\n"
        + "not json\n"
        + json.dumps({"query": "x", "expected_behavior": "abstain", "expected_doc_ids": ["D"]}) + "\n",
        encoding="utf-8",
    )
    entries, errors = load_entries(path)
    assert len(entries) == 1
    assert len(errors) == 2
    assert "line 2" in errors[0] and "line 3" in errors[1]


def _code_facts() -> CorpusFacts:
    return CorpusFacts(
        docs={
            "SA99-0665-00": DocFacts(
                pages={"154", "401–402", "500"},
                headings=["chapter 2. system completion codes"],
                code_pages={"0C4": {"154"}, "B37": {"401–402"}},
                title="Codes",
            ),
            "SA99-0001-00": DocFacts(pages={"12"}, headings=["chapter 1"], title="Prose guide"),
        },
        points=4,
    )


def test_verify_entry_system_code_binds_doc_and_page():
    """A code lookup is bound to the system_codes payload the
    prefilter reads, and its page to a chunk carrying that code."""
    ok = GoldenEntry(id="SYS-01", query="What does abend SB37 mean?", query_class="message_id",
                     expected_doc_ids=["SA99-0665-00"], expected_page="401–402", source="s")
    assert verify_entry(ok, _code_facts()) == ([], [])

    # Page exists in the doc, but no chunk on it carries the code.
    wrong_page = GoldenEntry(id="SYS-02", query="What does abend SB37 mean?", query_class="message_id",
                             expected_doc_ids=["SA99-0665-00"], expected_page="500", source="s")
    fails, _ = verify_entry(wrong_page, _code_facts())
    assert any("not a page of a chunk carrying 'B37'" in f for f in fails)

    # Code not stored in the expected doc at all.
    wrong_doc = GoldenEntry(id="SYS-03", query="What does abend S0C4 mean?", query_class="message_id",
                            expected_doc_ids=["SA99-0001-00"], source="s")
    fails, _ = verify_entry(wrong_doc, _code_facts())
    assert any("'0C4' from query not in expected docs' system_codes" in f for f in fails)


def test_verify_entry_code_mention_outside_lookup_rows_is_not_bound():
    """A diagnostic question can mention a code while its answer lives in a
    book that discusses it in prose; only lookup rows are bound."""
    entry = GoldenEntry(id="DIA-1", query="A program abended S0C4 in the dump: which guide covers it?",
                        query_class="diagnostic", expected_doc_ids=["SA99-0001-00"], source="s")
    assert verify_entry(entry, _code_facts()) == ([], [])


def test_verify_entry_checks_gold_chunk_ids_when_present():
    facts = _facts()
    facts.chunk_ids = {"c1", "c2"}
    ok = GoldenEntry(
        id="GEN-1",
        query="Which lever opens the valve?",
        query_class="diagnostic",
        expected_doc_ids=["SC23-6883-70"],
        source="generated",
        status="adjudicated",
        reviewers=["alice"],
        reviewed_by="alice",
        reviewed_at="2026-11-21",
        gold_chunk_ids=["c1", "c2"],
    )
    assert verify_entry(ok, facts) == ([], [])

    missing = ok.model_copy(update={"gold_chunk_ids": ["c1", "c-missing"]})
    fails, _ = verify_entry(missing, facts)
    assert any("c-missing" in f for f in fails)
