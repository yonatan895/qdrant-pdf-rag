"""Two read-only checks of a text document (docs/install_and_ops.md section 4.5.1).

    python3 -m mainframe_rag.tools.text_check plan FILE [FILE ...]
    python3 -m mainframe_rag.tools.text_check stored FILE [--collection NAME] [--questions FILE]
    python3 -m mainframe_rag.tools.text_check stored - --name NAME < FILE

FILE is the document under its corpus name: the stem is the document id. With "-" the
document is read from standard input and --name gives that name, so a check run inside a
pod (oc exec -i) leaves no copy of the document there. Each check
prints one JSON line per file holding ids, digests, counts, line numbers and states. No
line of a document or of a question is printed, logged or written.

plan, before a file is placed in the corpus, needs no service. It runs ingest's own
reader and chunker and reports what ingest would refuse (the name, bytes that are not
UTF-8, a heading ingest skips by name, the size and line bounds, no text), the pages,
outline entries and chunks it would store, whether a Markdown file's header block is
recognised (header_block: recognised, near_form when one blank added or removed on one
line would make it so, not_recognised, or plain_text), whether its Source is stored split
or only whole (header_source_form: split, whole, or none without fields), and how many
header keys each chunk would carry (header_fields: the eight, the three parts of Source
when it splits, the Version line and each English line stored, so 0 or 8 to 14; never a value),
how many tag characters the reader drops (tag_characters_dropped, a count), and the numbers of the lines
that look like literal credentials (the converter's pattern, tools/text_to_pdf.py). Ingest itself does
not look for credentials: review those lines before the file enters the corpus.

stored, after an ingest, needs the serving Qdrant and its read-only key. It reads the
document's stored points by document id and answers three questions:

- is the stored revision this file (the stored sha256 is the file's);
- are the stored chunks what this release's rules make of the file (chunk ids and chunk
  text, recomputed here with the stored vendor, product and version labels);
- is every source line in the stored chunks. This one does not go through the chunker: it
  takes the file's own lines, each in the form the reader stores it (text_doc.markdown_lines
  for Markdown), and looks for each, blanks aside, inside one stored chunk, or
  across the end of one chunk and the start of another where the chunker cut a long
  paragraph by length. A line the reader changes by its declared rules (docs/ingest.md
  section 2: removed characters, heading marks, an escape backslash) is counted apart and
  looked for in its stored form; a line longer than a
  chunk is counted, not searched.

With --questions (one question per line) stored also counts, on the lexical leg only, how
many of the questions' terms occur in the stored chunks: the sparse model's own tokens,
the same model the agent searches with. It makes no model call and says nothing about the
dense leg.

Exit 0: every result is "ok" (plan) or "pass" (stored). Exit 1: any other result.
Exit 2: refused (fixed message).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import unicodedata
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path
from typing import Any

from mainframe_rag.ingest.chunk import SECTION_MAX_CHARS, make_chunks
from mainframe_rag.ingest.ibm_pdf import drop_tag_characters, sanitize_keeping_tags
from mainframe_rag.ingest.identity import parsed_source_rev
from mainframe_rag.ingest.rules_version import extraction_rules_version
from mainframe_rag.ingest.text_doc import (
    FIELD_LINE_MAX_CHARS,
    HEADER_LINES,
    HEADER_SEPARATOR,
    TextDocumentNotUtf8,
    header_fields,
    markdown_lines,
    read_header,
    text_document,
)
from mainframe_rag.ingest.walk import MARKDOWN_SUFFIX, is_text_document

PAYLOAD_KEYS = ["doc_id", "text", "sha256", "source_rev", "rules_v", "vendor", "product", "version"]
SCROLL_PAGE = 256
# How far into a line plan's near-form check edits the title line and the lines under the field
# lines: their marks and labels lie within it ("English summary:" is the longest label). A field
# line is edited anywhere, when one blank can bring it within the form's length.
NEAR_FORM_WINDOW = 32
# A title line and field lines in the form, each with the value "x": one edited line is judged
# by header_fields in their place, so the other lines of the file are not read again.
_FORM_LINES = ("# x", *(HEADER_SEPARATOR.join(f"{label}: x" for label, _ in labels) for labels in HEADER_LINES))


class Refused(Exception):
    """A fixed refusal; the message carries no path, document text or upstream text."""


def _visible(text: str) -> str:
    return "".join(text.split())


def _right_to_left(text: str) -> bool:
    return any(unicodedata.bidirectional(ch) in ("R", "AL") for ch in text)


def _held(wanted: str, stored: Sequence[str]) -> bool:
    """True when the line is inside one stored chunk, or runs from the end of one chunk into
    the start of another (the chunker cuts a paragraph longer than a chunk by length, and
    the next chunk may repeat the end of the one before it)."""
    if any(wanted in text for text in stored):
        return True
    ends = max((n for n in range(len(wanted) - 1, 0, -1) if any(t.endswith(wanted[:n]) for t in stored)), default=0)
    if not ends:
        return False
    return any(any(t.startswith(wanted[n:]) for t in stored) for n in range(1, ends + 1))


def source_line_counts(raw: bytes, markdown: bool, stored_texts: Iterable[str]) -> dict[str, int]:
    """The file's own non-blank lines against the stored chunk texts, blanks aside."""
    stored = [_visible(text) for text in stored_texts]
    counts = dict.fromkeys(
        ("source_lines", "source_lines_stored", "source_lines_stored_in_declared_form",
         "source_lines_not_stored", "source_lines_longer_than_a_chunk",
         "right_to_left_lines", "right_to_left_lines_stored"), 0)
    lines = raw.decode("utf-8").removeprefix("\N{ZERO WIDTH NO-BREAK SPACE}").splitlines()
    sanitized = [sanitize_keeping_tags(line) for line in lines]
    # The reader's stored form of each line: a heading's words, a line without its escape, read
    # with the tag characters and stored without them.
    forms = ([form for form, _ in markdown_lines(sanitized)] if markdown
             else [drop_tag_characters(line) for line in sanitized])
    for line, declared in zip(lines, forms, strict=True):
        if not line.strip():
            continue
        counts["source_lines"] += 1
        rtl = _right_to_left(line)
        counts["right_to_left_lines"] += rtl
        if len(line) > SECTION_MAX_CHARS:
            counts["source_lines_longer_than_a_chunk"] += 1
            continue
        as_written = declared == line
        wanted = _visible(declared)
        if not wanted:  # a line of removed characters only: nothing is left to store
            counts["source_lines_stored_in_declared_form"] += 1
        elif _held(wanted, stored):
            counts["source_lines_stored" if as_written else "source_lines_stored_in_declared_form"] += 1
            counts["right_to_left_lines_stored"] += rtl
        else:
            counts["source_lines_not_stored"] += 1
    return counts


def source_bytes(path: Path, name: Path | None = None, *, utf8: bool = True) -> tuple[bytes, Path]:
    """(bytes, corpus name) of the file, or of standard input when the path is "-". utf8:
    refuse bytes that are not UTF-8 (plan reports them per file instead)."""
    from_stdin = str(path) == "-"
    if from_stdin and name is None:
        raise Refused("standard input needs --name, the file's corpus name")
    named = Path(name.name) if from_stdin and name is not None else path
    if not is_text_document(named):
        raise Refused("the file is not a text document (.md or .txt)")
    try:
        raw = sys.stdin.buffer.read() if from_stdin else path.read_bytes()
    except OSError:
        raise Refused("the file cannot be read") from None
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        if utf8:
            raise Refused(str(TextDocumentNotUtf8())) from None
    return raw, named


def check_stored(raw: bytes, path: Path, points: Sequence[tuple[str, dict[str, Any]]]) -> dict[str, Any]:
    """The receipt for one document (its bytes and corpus name) and the stored points of its
    document id: (point id, payload)."""
    sha = hashlib.sha256(raw).hexdigest()
    receipt: dict[str, Any] = {
        "check": "text_document_stored",
        "doc_id": path.stem,
        "source_sha256": sha,
        "rules_version": extraction_rules_version(),
        "stored_rules_versions": sorted({str(p.get("rules_v")) for _, p in points}),
        "chunks_stored": len(points),
    }
    if not points:
        return {**receipt, "result": "not_stored"}
    receipt.update(source_line_counts(
        raw, path.suffix.lower() == MARKDOWN_SUFFIX, (str(p.get("text", "")) for _, p in points)
    ))
    mine = [(pid, p) for pid, p in points if p.get("sha256") == sha]
    if not mine:
        return {**receipt, "result": "other_revision"}
    labels = mine[0][1]
    text = text_document(
        raw, path, vendor=labels.get("vendor"), product=labels.get("product"),
        version=labels.get("version"), sha256=sha,
    )
    expected = {c.chunk_id: c.text for c in make_chunks(text.parsed, list(text.page_texts), None)}
    stored = {pid: str(p.get("text", "")) for pid, p in points}
    receipt.update(
        chunks_expected=len(expected),
        chunk_ids_matching=len(expected.keys() & stored.keys()),
        chunk_texts_equal=sum(1 for cid, body in expected.items() if stored.get(cid) == body),
        source_rev_matching=sum(1 for _, p in points if p.get("source_rev") == parsed_source_rev(text.parsed)),
    )
    whole = (
        len(points) == len(expected) == receipt["chunk_ids_matching"] == receipt["chunk_texts_equal"]
        and receipt["source_rev_matching"] == len(points)
        and receipt["source_lines_not_stored"] == 0
    )
    return {**receipt, "result": "pass" if whole else "fail"}


def question_term_counts(questions: Sequence[str], stored_texts: Sequence[str], model: Any) -> dict[str, int]:
    """Lexical leg only: the sparse model's terms of each question against the terms of the
    document's stored chunks."""
    vocabulary: set[int] = set()
    for vector in model.embed(list(stored_texts)):
        vocabulary.update(int(i) for i in vector.indices)
    terms = [{int(i) for i in vector.indices} for vector in model.query_embed(list(questions))]
    return {
        "questions": len(terms),
        "questions_with_no_term_in_document": sum(1 for found in terms if not found & vocabulary),
        "query_terms": sum(len(found) for found in terms),
        "query_terms_in_document": sum(len(found & vocabulary) for found in terms),
    }


def stored_points(client: Any, collection: str, doc_id: str) -> list[tuple[str, dict[str, Any]]]:
    from qdrant_client import models

    flt = models.Filter(must=[models.FieldCondition(key="doc_id", match=models.MatchValue(value=doc_id))])
    found: list[tuple[str, dict[str, Any]]] = []
    offset = None
    while True:
        points, offset = client.scroll(
            collection, scroll_filter=flt, limit=SCROLL_PAGE, offset=offset,
            with_vectors=False, with_payload=PAYLOAD_KEYS,
        )
        found.extend((str(p.id), dict(p.payload or {})) for p in points)
        if offset is None:
            return found


def _client_and_settings() -> tuple[Any, Any]:
    from qdrant_client import QdrantClient

    from mainframe_rag.config import load_settings, qdrant_pool_limits

    settings = load_settings()
    client = QdrantClient(
        url=settings.qdrant_url, api_key=settings.qdrant_api_key,
        timeout=settings.qdrant_timeout_s, limits=qdrant_pool_limits(settings.qdrant_url),
    )
    return client, settings


def _sparse_model(settings: Any) -> Any:
    from mainframe_rag.ingest.embed import _bm25_model

    return _bm25_model(settings.bm25_model, settings.bm25_cache_dir)


def run(
    path: Path, *, name: Path | None = None, collection: str | None = None, questions: Path | None = None
) -> dict[str, Any]:
    raw, path = source_bytes(path, name)  # refuse the file before anything is asked of the store
    asked: list[str] = []
    if questions is not None:
        try:
            asked = [line.strip() for line in questions.read_text(encoding="utf-8").splitlines() if line.strip()]
        except (OSError, UnicodeDecodeError):
            raise Refused("the questions file cannot be read as UTF-8") from None
    try:
        client, settings = _client_and_settings()
        target = collection or settings.qdrant_collection
        points = stored_points(client, target, path.stem)
    except Exception:  # noqa: BLE001 - upstream text may hold addresses or payload
        raise Refused("the collection could not be read") from None
    receipt = {**check_stored(raw, path, points), "collection": target}
    if asked and points:
        try:
            model = _sparse_model(settings)
        except Exception:  # noqa: BLE001 - a missing weights directory names local paths
            raise Refused("the sparse model could not be loaded") from None
        receipt.update(question_term_counts(asked, [str(p.get("text", "")) for _, p in points], model))
    return receipt


def _one_blank_edits(line: str, window: int) -> Iterator[str]:
    """`line` with one space added, or one space or tab removed, before position `window`."""
    for p in range(min(len(line), window) + 1):
        yield line[:p] + " " + line[p:]
        # Removing any one of a run of the same blank gives one line: try the run's first.
        if p < len(line) and line[p] in " \t" and (p == 0 or line[p - 1] != line[p]):
            yield line[:p] + line[p + 1:]


def _near_form(head: Sequence[str]) -> bool:
    """Whether one blank added or removed on one line puts a Markdown file's head in the header
    block's form; `header_fields` is the only judge. Only the line out of the form is edited:
    the one title or field line out of it, judged in place of the same line of `_FORM_LINES`,
    or else the first line under them out of the form, found by halving. So the head is read a
    bounded number of times, each read linear, and an edit of a title or field line reads only
    that line."""
    head = tuple(head)
    first = len(HEADER_LINES) + 1
    if len(head) < first:
        return False
    if header_fields(head[:first]):
        good, bad = first, len(head)  # the head reads to `good` lines and not to `bad`
        while bad - good > 1:
            middle = (good + bad) // 2
            if header_fields(head[:middle]):
                good = middle
            else:
                bad = middle
        n = bad - 1
        return any(header_fields((*head[:n], edited)) and header_fields((*head[:n], edited, *head[n + 1:]))
                   for edited in _one_blank_edits(head[n], NEAR_FORM_WINDOW))

    def alone(n: int, line: str) -> bool:
        return bool(header_fields((*_FORM_LINES[:n], line, *_FORM_LINES[n + 1:])))

    out = [n for n in range(first) if not alone(n, head[n])]
    if len(out) != 1:
        return False
    n = out[0]
    # Blanks at the end of a field line are not read, so they are not edited.
    line = head[n] if n == 0 else head[n].rstrip(" \t")
    window = NEAR_FORM_WINDOW if n == 0 else FIELD_LINE_MAX_CHARS + 1
    if len(line) > window and n:
        return False
    for edited in _one_blank_edits(line, window):
        if alone(n, edited):
            # The lines under the field lines read the same whatever the field lines hold.
            return bool(header_fields((*head[:n], edited, *head[n + 1:])))
    return False


def header_block(head: Sequence[str], fields: Sequence[tuple[str, str]]) -> str:
    """plan's word for a Markdown file's header block: `recognised` when it has fields,
    `near_form` when one blank added or removed on one line would give it them, else
    `not_recognised`."""
    if fields:
        return "recognised"
    return "near_form" if _near_form(head) else "not_recognised"


def plan(path: Path) -> dict[str, Any]:
    """What ingest would make of one file, with the worker's own refusals (run_ingest)."""
    from mainframe_rag.config import load_settings
    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.bounds import DocumentTooLarge, require_document_within
    from mainframe_rag.tools.text_to_pdf import _secret_lines

    raw, path = source_bytes(path, utf8=False)
    try:
        lines = raw.decode("utf-8").splitlines()
    except UnicodeDecodeError:
        return {"check": "text_document_plan", "doc_id": path.stem, "result": "refused",
                "refusal": TextDocumentNotUtf8.code}
    settings = load_settings()
    receipt: dict[str, Any] = {
        "check": "text_document_plan",
        "doc_id": path.stem,
        "source_sha256": hashlib.sha256(raw).hexdigest(),
        "rules_version": extraction_rules_version(),
        "bytes": len(raw),
        "longest_line_chars": max((len(line) for line in lines), default=0),
        "secret_like_lines": _secret_lines(lines),
    }
    try:
        run_ingest.require_text_doc_id(path)
        require_document_within("text_bytes", len(raw), settings.ingest_max_text_bytes)
        text = text_document(raw, path, sha256=receipt["source_sha256"], header=False)
        require_document_within(
            "text_line_chars",
            max((len(line) for page in text.page_texts for line in page.split("\n")), default=0),
            settings.ingest_max_text_line_chars,
        )
        run_ingest.require_kept_headings(text.parsed)
    except (run_ingest.TextDocIdRefused, run_ingest.TextHeadingSkipped) as exc:
        return {**receipt, "result": "refused", "refusal": exc.code}
    except DocumentTooLarge as exc:
        return {**receipt, "result": "refused", "refusal": f"over_bound_{exc.dimension}"}
    # As in ingest, the header block is read only after every refusal above.
    head = text.head
    text = read_header(text)
    chunks = make_chunks(text.parsed, list(text.page_texts), None)
    types: dict[str, int] = {}
    for chunk in chunks:
        types[chunk.chunk_type] = types.get(chunk.chunk_type, 0) + 1
    markdown = path.suffix.lower() == MARKDOWN_SUFFIX
    receipt.update(
        pages=text.parsed.page_count, outline_entries=len(text.parsed.toc), chunks=len(chunks),
        chunk_types=types, title_is_doc_id=text.parsed.title == text.parsed.doc_id,
        # Whether the header block was recognised, whether Source splits, as closed words, and
        # how many header_ keys every chunk would carry; never a value (docs/ingest.md, "Header
        # block fields").
        header_block=header_block(head, text.parsed.header_fields) if markdown else "plain_text",
        header_fields=len(text.parsed.header_fields),
        header_source_form=("split" if any(key == "header_migrated" for key, _ in text.parsed.header_fields)
                            else "whole" if text.parsed.header_fields else "none"),
        # Tag characters the reader does not store (docs/ingest.md section 2): a count, never text.
        tag_characters_dropped=text.parsed.tag_characters_dropped,
    )
    if not chunks:
        return {**receipt, "result": "refused", "refusal": "no_text"}
    return {**receipt, "result": "review_secret_like_lines" if receipt["secret_like_lines"] else "ok"}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m mainframe_rag.tools.text_check",
        description="Read-only checks of a text document (.md, .txt). Ids, counts and states only.",
    )
    sub = parser.add_subparsers(dest="kind", required=True)
    planned = sub.add_parser("plan", help="what ingest would store or refuse; needs no service")
    planned.add_argument("files", type=Path, nargs="+", help="files under their corpus names")
    stored = sub.add_parser("stored", help="do the stored chunks hold the file's text; reads Qdrant")
    stored.add_argument("file", type=Path, help='the file under its corpus name, or "-" for standard input')
    stored.add_argument("--name", type=Path, help='with "-": the corpus name of the file, e.g. SITE-X-1.md')
    stored.add_argument("--collection", help="collection or alias to read (default: the configured one)")
    stored.add_argument("--questions", type=Path,
                        help="UTF-8 file, one question per line: counts their terms on the lexical leg")
    args = parser.parse_args(argv)
    try:
        if args.kind == "plan":
            receipts = [plan(path) for path in args.files]
            good = "ok"
        else:
            receipts = [run(args.file, name=args.name, collection=args.collection, questions=args.questions)]
            good = "pass"
    except Refused as exc:
        print(f"text_check: refused: {exc}", file=sys.stderr)
        return 2
    for receipt in receipts:
        print(json.dumps(receipt, sort_keys=True))
    return 0 if all(receipt["result"] == good for receipt in receipts) else 1


if __name__ == "__main__":
    raise SystemExit(main())
