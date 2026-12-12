"""Rejected citation lines of streamed answers, classified by rule (docs/eval.md, "Rejected
citation lines").

`--citation-capture` keeps, per answer, the raw model text (the joined stream), each supplied
excerpt's index, doc id and citation string, the validated list and the three rejection counters.
That file is private; every other output carries the counts of `class_counts` only.

The lines are what the agent's own parser rejects: the agent's citation functions in
`parse_answer`'s order, and each answer records whether their counts equal `parse_answer`'s
three counters (`reconciled`) and whether the rebuilt evidence gives the agent's validated list
(`reproduced`). Each line gets the first class that applies:

- formatting: under the rules in `_FORMATTING` (applied together to the line and to every
  allowed citation of that answer), the line equals exactly one allowed citation;
- location: it is led by a doc id supplied to that answer (a heading, page, title or added text
  that no allowed citation has);
- unsupplied: it is led by an IBM document number, or by a doc id supplied to another answer of
  the same run, that was not supplied to that answer;
- other: the rest (no document can be read from it).

usage: python -m mainframe_rag.eval.citation_classes CAPTURE   (prints the counts as JSON)
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCHEMA = "eval_answers_citations/1"
CLASSES = ("formatting", "location", "unsupplied", "other")
COUNTERS = ("shape_bad", "unmapped", "fragment")
REFUSAL = "refused: the file is not a citation capture"

_DASHES = dict.fromkeys(map(ord, "\u2010\u2011\u2012\u2013\u2014\u2015\u2212\ufe58\ufe63\uff0d"), "-")
_SEPARATOR_RE = re.compile(r"\s*(?:>>|>|\u203a|\u00bb|\u2192)\s*")
_PAGE_WORD_RE = re.compile(r",\s*(?:pp\.|pages?|pg\.)\s*(?=\S)", re.IGNORECASE)
_EMPHASIS_RE = re.compile(r"[*_`]+")
# The formatting rules, in the order they apply; casefold last so no rule can undo it.
_FORMATTING: tuple[tuple[str, Callable[[str], str]], ...] = (
    ("unicode form (NFKC)", lambda s: unicodedata.normalize("NFKC", s)),
    ("dash variants", lambda s: s.translate(_DASHES)),
    ("emphasis marks", lambda s: _EMPHASIS_RE.sub("", s)),
    ("heading separator", lambda s: _SEPARATOR_RE.sub(" > ", s)),
    ("page-word form", lambda s: _PAGE_WORD_RE.sub(", p. ", s)),
    ("whitespace", lambda s: " ".join(s.split())),
    ("trailing period", lambda s: s.removesuffix(".")),
    ("case", str.casefold),
)


def formatting_form(line: str) -> str:
    """The line with every formatting rule applied."""
    for _, rule in _FORMATTING:
        line = rule(line)
    return line


@dataclass
class CitationCapture:
    """One answer's private capture: `run_query` sets `row` when the stream has a final."""

    row: dict[str, Any] | None = None


def supplied_entries(raw: Any) -> list[dict[str, Any]] | None:
    """(index, doc id, citation) of each supplied excerpt; None when any entry is malformed."""
    if not isinstance(raw, list):
        return None
    out = []
    for item in raw:
        if not isinstance(item, dict):
            return None
        index, doc_id, cite = item.get("index"), item.get("doc_id"), item.get("citation")
        if type(index) is not int or not isinstance(doc_id, str) or not isinstance(cite, str):
            return None
        out.append({"index": index, "doc_id": doc_id, "citation": cite})
    return out


def prompt_evidence(supplied: Sequence[dict[str, Any]]) -> Any:
    """The agent's allowlist rebuilt from the supplied excerpts, as the chat body is."""
    from mainframe_rag.agent.answer import EvidenceEntry, PromptEvidence

    return PromptEvidence(entries=tuple(EvidenceEntry(
        prompt_index=s["index"], chunk_id="", doc_id=s["doc_id"], cite=s["citation"],
        truncated=False, included_chars=0, source_chars=0, est_tokens=0) for s in supplied))


def rejected_lines(raw: str, supplied: Sequence[dict[str, Any]]) -> list[tuple[str, str]]:
    """(line, counter) for every line `parse_answer` counts, in its order, through the agent's
    own fence handling and citation functions. `capture_row` checks the counts against
    `parse_answer`'s, so a parser change that this order misses shows as not reconciled."""
    from mainframe_rag.agent.answer import FENCE_RE, SCRIPT_LANGS
    from mainframe_rag.agent.cites import (
        extract_body_and_citations,
        extract_trailing_citations,
        is_citation_shaped,
        split_unauthorized_citations,
    )

    evidence = prompt_evidence(supplied)
    allowed = evidence.allowed_citations
    doc_ids = frozenset(e.doc_id for e in evidence.entries if e.doc_id)
    parts: list[str] = []
    cursor = 0
    for match in FENCE_RE.finditer(raw):
        parts.append(raw[cursor:match.start()])
        cursor = match.end()
        lang = match.group(1).strip().lower()
        if lang not in SCRIPT_LANGS and lang not in ("thought", "thinking"):
            parts.append(match.group(2).strip())
    parts.append(raw[cursor:])
    prefix, trailing = extract_trailing_citations("".join(parts), allowed, doc_ids)
    body, lines = extract_body_and_citations(prefix, doc_ids, allowed)
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for line in [*lines, *trailing]:
        if line in allowed or line in seen:
            continue
        seen.add(line)
        out.append((line, "unmapped" if is_citation_shaped(line, doc_ids) else "shape_bad"))
    for line in split_unauthorized_citations(body, allowed, doc_ids)[1]:
        if line in seen:
            continue
        seen.add(line)
        out.append((line, "unmapped" if is_citation_shaped(line, doc_ids) else "fragment"))
    return out


def _audit(raw: str, supplied: Sequence[dict[str, Any]], citations: list[str]
           ) -> tuple[list[tuple[str, str]], dict[str, int], bool, Any]:
    """(rejected lines, `parse_answer`'s counters, whether the lines reconcile with them, the
    parsed answer) for one answer."""
    from mainframe_rag.agent.answer import parse_answer

    parsed = parse_answer(raw, prompt_evidence(supplied))
    lines = rejected_lines(raw, supplied)
    kinds = Counter(counter for _, counter in lines)
    counters = {name: getattr(parsed, f"cites_rejected_{name}") for name in COUNTERS}
    return lines, counters, all(kinds[n] == counters[n] for n in COUNTERS), parsed


def capture_row(raw: str, final: dict[str, Any], answer: str | None = None) -> dict[str, Any] | None:
    """The private fields of one streamed answer; None when its evidence is malformed or empty
    (the zero-hits path sends canned text, not model text). `answer` is the agent's own body
    (the `/v1/answer` final) when the transport sends one."""
    supplied = supplied_entries(final.get("supplied_evidence"))
    citations = final.get("citations")
    if (not supplied or not isinstance(citations, list)
            or not all(isinstance(c, str) for c in citations)):
        return None
    _, counters, reconciled, parsed = _audit(raw, supplied, citations)
    return {
        "raw_text": raw,
        "supplied": supplied,
        "citations": list(citations),
        **{f"cites_rejected_{name}": counters[name] for name in COUNTERS},
        "reconciled": reconciled,
        "reproduced": parsed.citations == citations and (answer is None or parsed.answer == answer),
    }


def _led_by(line: str, doc_ids: Iterable[str]) -> str | None:
    """The longest doc id that leads `line` as a whole word."""
    return max((d for d in doc_ids if d and line.startswith(d + " ")), key=len, default=None)


def classify_line(line: str, supplied: Sequence[dict[str, Any]], known_doc_ids: Iterable[str]) -> str:
    """The first class that applies to one rejected line (module docstring)."""
    from mainframe_rag.agent.cites import _DOCNO_LED_RE

    form = formatting_form(line)
    if sum(formatting_form(a) == form for a in {s["citation"] for s in supplied}) == 1:
        return "formatting"
    supplied_ids = {s["doc_id"] for s in supplied}
    if _led_by(line, supplied_ids) is not None:
        return "location"
    if _DOCNO_LED_RE.match(line) or _led_by(line, set(known_doc_ids) - supplied_ids) is not None:
        return "unsupplied"
    return "other"


def class_counts(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Counts only: rows, captured answers and their rejected lines by class and by counter.
    Everything is recomputed from each row's raw text, supplied excerpts and validated list;
    a row whose capture found its body differing from the agent's stays not reproduced."""
    captured = [r for r in rows if isinstance(r.get("raw_text"), str)]
    known = {s["doc_id"] for r in captured for s in r["supplied"]}
    by_class = dict.fromkeys(CLASSES, 0)
    by_counter = {name: dict.fromkeys(CLASSES, 0) for name in COUNTERS}
    with_rejected = lines_n = not_reconciled = not_reproduced = 0
    for row in captured:
        lines, _, reconciled, parsed = _audit(row["raw_text"], row["supplied"], row["citations"])
        not_reconciled += not reconciled
        not_reproduced += parsed.citations != row["citations"] or row.get("reproduced") is False
        with_rejected += bool(lines)
        lines_n += len(lines)
        for line, counter in lines:
            cls = classify_line(line, row["supplied"], known)
            by_class[cls] += 1
            by_counter[counter][cls] += 1
    return {
        "rows": len(rows),
        "answers": len(captured),
        "not_captured": len(rows) - len(captured),
        "answers_with_rejected": with_rejected,
        "zero_validated": sum(1 for r in captured if r["supplied"] and not r["citations"]),
        "not_reconciled": not_reconciled,
        "not_reproduced": not_reproduced,
        "lines": lines_n,
        "by_class": by_class,
        "by_counter": by_counter,
    }


def summary_line(counts: dict[str, Any]) -> str:
    """The summary's one line: numbers only."""
    classes = ", ".join(f"{cls} {counts['by_class'][cls]}" for cls in CLASSES)
    return (f"- rejected citation lines: {counts['lines']} in {counts['answers_with_rejected']} "
            f"of {counts['answers']} captured answers ({classes}); zero validated "
            f"{counts['zero_validated']}, not reconciled {counts['not_reconciled']}, "
            f"not reproduced {counts['not_reproduced']}")


def capture_document(rows: Sequence[dict[str, Any]], endpoint: str,
                     counts: dict[str, Any]) -> dict[str, Any]:
    """The private file: its schema, the endpoint, the counts and one row per result."""
    return {"schema": SCHEMA, "endpoint": endpoint, "metrics": counts, "rows": list(rows)}


def _valid_row(row: Any) -> bool:
    if not isinstance(row, dict):
        return False
    if row.get("raw_text") is None:
        return True
    return (isinstance(row["raw_text"], str)
            and supplied_entries(row.get("supplied")) == row.get("supplied")
            and isinstance(row.get("citations"), list)
            and all(isinstance(c, str) for c in row["citations"]))


def read_capture(path: Path) -> list[dict[str, Any]]:
    """The rows of a capture file; ValueError on any defect."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(REFUSAL) from exc
    if (not isinstance(data, dict) or data.get("schema") != SCHEMA
            or not isinstance(data.get("rows"), list) or not all(map(_valid_row, data["rows"]))):
        raise ValueError(REFUSAL)
    rows: list[dict[str, Any]] = data["rows"]
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Count the rejected citation lines of a private citation capture by class "
                    "(numbers only; the capture stays where it is)")
    parser.add_argument("capture", type=Path, help="the file --citation-capture wrote")
    args = parser.parse_args(argv)
    try:
        rows = read_capture(args.capture)
    except ValueError:
        print(REFUSAL, file=sys.stderr)
        return 2
    print(json.dumps(class_counts(rows), indent=1, sort_keys=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
