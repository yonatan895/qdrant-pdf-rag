"""Read whole on the answer path: with READ_WHOLE_ENABLED on, the whole text document or library
member a hit is from is packed, in document order, by a token budget, with named companions.
Points come from the real reader, chunker and ingest writer in qdrant-client's local store;
the model is scripted. Expected orders are the chunker's own, never recomputed by the stage."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from mainframe_rag.agent import answer_whole
from mainframe_rag.agent.answer import priced_excerpt_tokens
from mainframe_rag.agent.answer_core import AnswerCoreDeps, AnswerCoreInput, execute_answer_core
from mainframe_rag.agent.core_ports import RetrievalResult
from mainframe_rag.agent.model_adapter import ModelAdapter
from mainframe_rag.agent.tokenizer import FallbackTokenizer
from mainframe_rag.config import Settings
from mainframe_rag.ports import AsyncReaderAdapter, ChatResult, TokenUsage
from mainframe_rag.retrieve.query import SearchHit, hit_from_payload, window_slot

COLLECTION = "whole"
QUESTION = "How is the widget service restarted?"
FIRST_FACT = "Set the restart dial to seven before anything else."
LAST_FACT = "Confirm the lamp is green before you leave the room."
SYMBOLS = "SYSCLONE symbol definitions for the site."


def _settings(**overrides) -> Settings:
    return Settings(
        _env_file=None, llm_base_url="http://llm.internal/v1", llm_model_reasoning="test-model",
        embed_mode="hash", allow_hash_mode=True, qdrant_collection=COLLECTION, dense_dim=2,
        answer_select_enabled=False, **overrides)


def _procedure() -> bytes:
    """Twelve steps, a page each: the two facts are eleven pages apart, far past the
    neighbour window of two pages."""
    filler = "Keep the operator log open and note each reading in it. " * 8
    steps = []
    for n in range(1, 13):
        fact = FIRST_FACT if n == 1 else LAST_FACT if n == 12 else ""
        steps.append(f"## Step {n}\n\n{fact} {filler}\n\n{filler}")
    return ("# Widget restart\n\n" + "\n\n".join(steps) + "\n").encode()


def _repeating() -> bytes:
    """A procedure whose heading paths repeat as site procedures do: "Notes" three times (two
    of them adjacent) and "Step 1 > Check" twice, each occurrence one or more chunks."""
    filler = "Write the reading down and initial the line before going on. " * 30

    def section(heading: str, paragraphs: int) -> str:
        return heading + "\n\n" + "\n\n".join([filler] * paragraphs)

    parts = [section("## Step 1", 1), section("### Check", 2), section("### Check", 3),
             section("## Notes", 1), section("## Notes", 2), section("## Step 2", 1), section("## Notes", 2)]
    return ("# Widget checks\n\n" + "\n\n".join(parts) + "\n").encode()


@pytest.fixture(scope="module")
def store():
    """(sync client, chunks by document) for a long procedure, a distractor procedure, a
    manual page and a converted library of two members."""
    from qdrant_client import QdrantClient, models

    from mainframe_rag.ingest.chunk import make_chunks
    from mainframe_rag.ingest.ibm_pdf import ParsedDoc
    from mainframe_rag.ingest.qdrant_io import upsert_chunks
    from mainframe_rag.ingest.text_doc import text_document

    client = QdrantClient(":memory:")
    client.create_collection(
        COLLECTION, vectors_config={"dense": models.VectorParams(size=2, distance=models.Distance.COSINE)},
        sparse_vectors_config={"bm25": models.SparseVectorParams()})
    settings = _settings()
    docs: dict[str, list] = {}

    def put(parsed, pages) -> None:
        chunks = make_chunks(parsed, list(pages), None)
        upsert_chunks(client, settings, parsed, chunks, [([1.0, 0.0], ([1], [1.0])) for _ in chunks])
        docs[parsed.doc_id] = chunks

    for name, raw in (("SITE-PROC-RESTART", _procedure()), ("SITE-PROC-REPEAT", _repeating()),
                      ("SITE-PROC-OTHER", b"# Other\n\n## Only\n\nA distractor procedure.\n"),
                      ("SITE-PROC-PARTS", b"## PARTA\n\nFirst part text.\n\n## PARTB\n\nSecond part text.\n")):
        text = text_document(raw, Path(f"{name}.md"))
        put(text.parsed, text.page_texts)
    put(ParsedDoc(path=Path("widget-guide.pdf"), sha256="7" * 64, doc_id="widget-guide",
                  title="Widget Guide", toc=((1, "Restart", 1),), page_count=1),
        ["Restart\nThe manual's own restart note."])
    members = ["//MEMA JOB\n" + "\n".join(f"//S{n:03d} EXEC PGM=IEFBR14" for n in range(400)),
               "SYMDEF(&SYSA='A')\n" + SYMBOLS]
    put(ParsedDoc(path=Path("SITE-PROCLIB.pdf"), sha256="8" * 64, doc_id="SITE-PROCLIB",
                  title="Site proclib", toc=((1, "MEMA", 2), (1, "MEMB", 3)), page_count=3),
        ["", *members])
    # A library outline naming one member twice (the converter refuses that; another PDF tool
    # need not): the member's chunks then form two runs, each numbered from 0.
    put(ParsedDoc(path=Path("SITE-LIBREP.pdf"), sha256="9" * 64, doc_id="SITE-LIBREP",
                  title="Site library", toc=((1, "MEMA", 2), (1, "MEMC", 3), (1, "MEMA", 4)), page_count=4),
        ["", members[0], "//MEMC JOB\n//S EXEC PGM=IEFBR14",
         "\n".join(f"//T{n:03d} EXEC PGM=IEFBR14" for n in range(150))])
    yield client, docs
    client.close()


def _hit(client, chunk) -> SearchHit:
    [record] = client.retrieve(COLLECTION, ids=[chunk.chunk_id], with_payload=True)
    return hit_from_payload(str(record.id), record.payload, 0.5)


class _Search:
    def __init__(self, hits):
        self.hits = hits

    async def __call__(self, query, *, product, version, settings, limit=None):
        return RetrievalResult(list(self.hits), "nl", {})


class _Model:
    def __init__(self) -> None:
        self.calls: list = []
        self.usage = TokenUsage()

    def chat(self, messages, reasoning_effort=None, temperature=None, max_tokens=None):
        self.calls.append(messages)
        return ChatResult(content="An answer [1].", finish_reason="stop", usage=self.usage)


def _root():
    from opentelemetry.sdk.trace import TracerProvider

    return TracerProvider().get_tracer("test").start_span("root")


async def _answer(client, hits, reader=None, **overrides):
    model, root = _Model(), _root()
    deps = AnswerCoreDeps(
        settings=_settings(**overrides), llm=ModelAdapter(model), retrieve=_Search(hits),
        tokenizer=FallbackTokenizer(), neighbours=reader or AsyncReaderAdapter(client))
    out = await execute_answer_core(AnswerCoreInput(query=QUESTION), deps, parent_span=root)
    return out, model, dict(root.attributes)


def _packed(out) -> list[str]:
    return [entry.chunk_id for entry in out.evidence.entries]


def _ids(chunks) -> list[str]:
    return [chunk.chunk_id for chunk in chunks]


def _price(client, chunks) -> int:
    return sum(priced_excerpt_tokens(_hit(client, chunk)) for chunk in chunks)


def _line(read, found, too_long=0, unread=0, missing=0) -> str:
    return (f"Documents read whole: {read} of {found}; too long: {too_long}; "
            f"not read in time: {unread}; not found or incomplete: {missing}.\n\n")


class _Losing(AsyncReaderAdapter):
    """The store loses one point: from the scroll only (`counted`), or from both reads; or
    its scroll returns `instead`, a point outside the filter, in the lost one's place."""

    def __init__(self, client, lost: str, counted: bool, instead=None) -> None:
        super().__init__(client)
        self.lost, self.counted, self.instead = lost, counted, instead

    async def scroll(self, *args, **kwargs):
        page, offset = await super().scroll(*args, **kwargs)
        kept = [r for r in page if str(r.id) != self.lost]
        return kept + [self.instead] * (len(page) - len(kept) if self.instead else 0), offset

    async def count(self, *args, **kwargs):
        result = await super().count(*args, **kwargs)
        return result if self.counted else type(result)(count=result.count - 1)


@pytest.mark.anyio
async def test_a_text_document_is_packed_whole_in_document_order_at_its_best_hits_place(store):
    client, docs = store
    procedure = docs["SITE-PROC-RESTART"]
    manual = docs["widget-guide"][0]
    out, model, attributes = await _answer(
        client, [_hit(client, manual), _hit(client, procedure[1])], read_whole_enabled=True)
    assert _packed(out) == [manual.chunk_id, *_ids(procedure)]
    prompt = model.calls[-1][-1].content
    assert prompt.index(FIRST_FACT) < prompt.index(LAST_FACT)
    assert out.answer.startswith(
        "Documents read whole: 1 of 1; too long: 0; not read in time: 0; not found or incomplete: 0.\n\n")
    assert attributes["rag.read_whole_chunks"] == len(procedure)


@pytest.mark.anyio
@pytest.mark.parametrize("short,read,line", [
    pytest.param(0, True, _line(1, 1), id="fits-exactly"),
    pytest.param(1, False, _line(0, 1, too_long=1), id="one-token-short"),
])
async def test_the_budget_boundary_reads_a_document_that_fits_and_packs_one_that_does_not_as_before(
    store, short, read, line
):
    client, docs = store
    procedure = docs["SITE-PROC-RESTART"]
    out, _, _ = await _answer(client, [_hit(client, procedure[1])], read_whole_enabled=True,
                              read_whole_token_budget=_price(client, procedure) - short)
    before, _, _ = await _answer(client, [_hit(client, procedure[1])])
    assert (_packed(out) == _ids(procedure)) is read
    if not read:
        assert _packed(out) == _packed(before) and procedure[-1].chunk_id not in _packed(out)
    assert out.answer.startswith(line)


@pytest.mark.anyio
async def test_a_member_read_whole_brings_each_named_companion_once_after_it(store):
    client, docs = store
    mema, memb = ([c for c in docs["SITE-PROCLIB"] if c.heading_path == name] for name in ("MEMA", "MEMB"))
    out, _, _ = await _answer(
        client, [_hit(client, mema[1]), _hit(client, docs["SITE-PROC-OTHER"][0])],
        read_whole_enabled=True, read_whole_libraries="SITE-PROCLIB",
        read_whole_companions="SITE-PROCLIB(MEMB),SITE-PROCLIB(MEMB),SITE-PROC-OTHER")
    assert _packed(out) == [*_ids(mema), *_ids(memb), *_ids(docs["SITE-PROC-OTHER"])]
    assert out.answer.startswith(_line(3, 3))


@pytest.mark.anyio
async def test_a_companion_inside_a_document_already_read_is_packed_and_counted_once(store):
    client, docs = store
    mema = [c for c in docs["SITE-PROCLIB"] if c.heading_path == "MEMA"]
    parts = docs["SITE-PROC-PARTS"]
    hits = [_hit(client, mema[0]), _hit(client, parts[1])]
    out, _, _ = await _answer(client, hits, read_whole_enabled=True, read_whole_libraries="SITE-PROCLIB",
                              read_whole_companions="SITE-PROC-PARTS(PARTA)")
    before, _, _ = await _answer(client, hits)
    # Expansion's neighbour from the next member stays, as it does with the key off.
    [memb] = [c.chunk_id for c in docs["SITE-PROCLIB"] if c.heading_path == "MEMB"]
    assert memb in _packed(before)
    assert _packed(out) == [*_ids(mema), *_ids(parts), memb]
    assert out.answer.startswith(_line(2, 2))


def _unit(docs, unit: str) -> list:
    doc, _, member = unit.partition("(")
    return [c for c in docs[doc] if not member or c.heading_path == member.rstrip(")")]


@pytest.mark.anyio
@pytest.mark.parametrize("unit", [
    pytest.param("SITE-PROC-REPEAT", id="text-document"),
    pytest.param("SITE-LIBREP(MEMA)", id="library-member"),
])
async def test_a_unit_whose_heading_path_repeats_is_read_whole_in_document_order(store, unit):
    client, docs = store
    chunks = _ids(_unit(docs, unit))
    hits = [_hit(client, _unit(docs, unit)[-1])]
    out, _, _ = await _answer(client, hits, read_whole_enabled=True, read_whole_libraries="SITE-LIBREP")
    before, _, _ = await _answer(client, hits)
    packed = _packed(out)
    at = packed.index(chunks[0])
    assert packed[at:at + len(chunks)] == chunks
    assert [i for i in packed if i not in chunks] == [i for i in _packed(before) if i not in chunks]
    assert out.answer.startswith(_line(1, 1))


@pytest.mark.anyio
@pytest.mark.parametrize("unit,lost,counted,swap", [
    pytest.param("SITE-PROC-RESTART", 1, True, False, id="middle-lost-from-the-scroll"),
    pytest.param("SITE-PROC-RESTART", -1, True, False, id="last-lost-from-the-scroll"),
    pytest.param("MEMA", 1, False, False, id="middle-of-a-section-missing-from-the-store"),
    pytest.param("SITE-PROC-REPEAT", 4, False, False, id="middle-of-a-repeated-headings-run-missing-from-the-store"),
    pytest.param("MEMA", -1, True, True, id="another-members-chunk-in-the-last-ones-place"),
])
async def test_a_document_missing_a_chunk_is_not_read_whole_and_packs_as_before(store, unit, lost, counted, swap):
    """The count catches a chunk the fetch lost; the ordinal runs catch a section's chunk the
    store itself lacks; the member check catches a point outside the member. A section's last
    chunks, or a whole section, the store lacks are invisible to all three (docs)."""
    client, docs = store
    chunks = docs.get(unit) or [c for c in docs["SITE-PROCLIB"] if c.heading_path == unit]
    hits = [_hit(client, chunks[3])]
    instead = None
    if swap:
        [memb] = [c for c in docs["SITE-PROCLIB"] if c.heading_path == "MEMB"]
        [instead] = client.retrieve(COLLECTION, ids=[memb.chunk_id], with_payload=True)
    losing = _Losing(client, chunks[lost].chunk_id, counted, instead)
    out, _, attributes = await _answer(client, hits, losing, read_whole_enabled=True,
                                       read_whole_libraries="SITE-PROCLIB")
    before, _, _ = await _answer(client, hits, losing)
    assert _packed(out) == _packed(before)
    assert out.answer.startswith(_line(0, 1, missing=1))
    assert attributes["rag.read_whole_incomplete" if counted else "rag.read_whole_unordered"] == 1


@pytest.mark.anyio
@pytest.mark.parametrize("reason", ["lookup_error", "timeout"])
async def test_a_failed_or_slow_read_packs_the_hits_as_found_and_says_none_was_read_whole(
    store, caplog, reason
):
    client, docs = store
    procedure = docs["SITE-PROC-RESTART"]

    class _Failing(AsyncReaderAdapter):
        async def count(self, *args, **kwargs):
            if reason == "timeout":
                await asyncio.Event().wait()  # never set: the stage's own bound ends it
            raise ConnectionError("store-detail-canary")

    with caplog.at_level("DEBUG"):
        out, _, attributes = await _answer(client, [_hit(client, procedure[1])], _Failing(client),
                                           read_whole_enabled=True, read_whole_budget_s=0.05)
    before, _, _ = await _answer(client, [_hit(client, procedure[1])])
    assert _packed(out) == _packed(before)
    assert out.answer.startswith(_line(0, 1, unread=1))
    assert attributes["rag.read_whole_reason"] == reason
    assert "canary" not in caplog.text and "canary" not in out.answer


@pytest.mark.anyio
@pytest.mark.parametrize("companions", ["", "SITE-PROCLIB(MEMB)"])
async def test_the_site_probe_judges_the_named_document_alone_and_prints_counts_and_digests_only(
    store, companions
):
    from mainframe_rag.eval import read_whole_probe

    client, docs = store
    model, ticks = _Model(), iter(range(0, 100, 1))
    model.usage = TokenUsage(prompt_tokens=1234)
    receipt = await read_whole_probe.probe(
        _settings(read_whole_companions=companions), "SITE-PROCLIB", "MEMA",
        store=AsyncReaderAdapter(client), model=model,
        tokenizer=FallbackTokenizer(), release="a" * 40, clock=lambda: next(ticks) / 10)
    stored = sum(1 for c in docs["SITE-PROCLIB"] if c.heading_path == "MEMA")
    memb = sum(1 for c in docs["SITE-PROCLIB"] if c.heading_path == "MEMB") if companions else 0
    [record, summary] = [__import__("json").loads(line) for line in receipt.lines()]
    assert record == {
        "probe": "read_whole", "check": "read_whole.one_document", "status": "pass",
        "read_whole": True, "chunks_stored": stored, "chunks_packed": stored,
        "companions_read": int(bool(companions)), "companion_chunks": memb, "prompt_tokens": 1234,
        "stage_ms": 100, "first_token_ms": 100, "total_ms": 200, "finish": "stop",
        "document": read_whole_probe.digest("SITE-PROCLIB(MEMA)"),
        "release": read_whole_probe.digest("a" * 40), "model": read_whole_probe.digest("test-model")}
    assert summary["status"] == "pass" and receipt.exit_code() == 0
    text = "\n".join(receipt.lines())
    assert not any(s in text for s in (read_whole_probe.QUESTION, SYMBOLS, "SITE-PROC", "MEMA", "An answer"))


@pytest.mark.anyio
async def test_read_whole_off_never_enters_the_stage_and_changes_nothing(store, monkeypatch):
    """Seam: with the switch off, every other read-whole key set changes no prompt byte,
    hit, answer or span attribute."""
    client, docs = store

    async def never(*args, **kwargs):
        raise AssertionError("read whole entered with the switch off")

    hits = [_hit(client, docs["SITE-PROCLIB"][1]), _hit(client, docs["SITE-PROC-RESTART"][1])]
    plain = await _answer(client, hits)
    monkeypatch.setattr(answer_whole, "read_whole", never)
    keyed = await _answer(client, hits, read_whole_libraries="SITE-PROCLIB",
                          read_whole_companions="SITE-PROC-OTHER", read_whole_token_budget=1024,
                          read_whole_max_documents=1, read_whole_budget_s=1.0)
    assert (keyed[0], keyed[1].calls, keyed[2]) == (plain[0], plain[1].calls, plain[2])
    assert not any(key.startswith("rag.read_whole") for key in keyed[2])


def _restart_and_pdf_hits(client, docs) -> list[SearchHit]:
    """A procedure chunk ranked first, then every chunk of the three PDFs (never read whole)."""
    pdf = [c for name in ("SITE-PROCLIB", "SITE-LIBREP", "widget-guide") for c in docs[name]]
    return [_hit(client, docs["SITE-PROC-RESTART"][1]), *(_hit(client, c) for c in pdf)]


@pytest.mark.anyio
@pytest.mark.parametrize("model_len", [24576, 32768])
async def test_a_document_read_whole_is_whole_with_the_reading_window_on(store, model_len):
    """The window reads the procedure's chunks around its hit; read whole then packs the
    procedure. Those chunks are the document's, not the window's: at a budget that binds, the
    procedure and the retrieved hits are packed exactly as with the window off."""
    client, docs = store
    procedure = _ids(docs["SITE-PROC-RESTART"])
    hits = _restart_and_pdf_hits(client, docs)
    runs = {}
    for window_on in (False, True):
        out, _, attributes = await _answer(client, hits, read_whole_enabled=True,
                                           llm_max_model_len=model_len, answer_window_enabled=window_on)
        runs[window_on] = out, attributes
    (off, _), (on, attributes) = runs[False], runs[True]
    shown = {*procedure, *(hit.chunk_id for hit in hits)}

    def entries(out):
        return [(e.prompt_index, e.chunk_id, e.start_char, e.included_chars, e.truncated)
                for e in out.evidence.entries if e.chunk_id in shown]

    assert attributes["rag.expand_window_added"] > 0
    assert entries(on) == entries(off)
    assert _packed(on)[:len(procedure)] == procedure
    assert [window_slot(hit) for hit in on.hits if hit.chunk_id in procedure] == [None] * len(procedure)


@pytest.mark.anyio
async def test_a_window_chunk_outside_any_document_read_whole_keeps_its_place_in_the_window(store):
    """The mirror case: the PDFs' window chunks keep the slots they have with read whole off."""
    client, docs = store
    procedure = set(_ids(docs["SITE-PROC-RESTART"]))
    hits = [_hit(client, docs[name][0]) for name in ("SITE-PROC-RESTART", "SITE-PROCLIB", "SITE-LIBREP")]
    slots = []
    for whole in (False, True):
        out, _, _ = await _answer(client, hits, read_whole_enabled=whole, llm_max_model_len=32768,
                                  answer_window_enabled=True)
        slots.append({hit.chunk_id: window_slot(hit) for hit in out.hits
                      if hit.chunk_id not in procedure and window_slot(hit) is not None})
    assert slots[0] and slots[1] == slots[0]
