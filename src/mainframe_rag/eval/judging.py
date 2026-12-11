"""L2 judge prompts, call parameters, labels and cited-evidence measurement.
Importing it performs no model, storage, or application setup."""
from __future__ import annotations

import json
import re
from typing import Any

from mainframe_rag.ports import ChatMessage

# The judge needs the claims' context, not the pool (8 capped excerpts can exceed 25k chars).
JUDGE_MAX_EVIDENCE_CHARS = 6000

CITE_PREFIX_RE = re.compile(r"^\s*\[\d+\]\s*")
# Citation-index shape [n] / [n, m] (agent/answer.py rule); parentheses are manual noise.
INLINE_CITE_RE = re.compile(r"\[\s*\d+(?:\s*,\s*\d+)*\s*\]")
JUDGE_LABELS = ("entailed", "neutral", "contradiction")
RELEVANCE_LABELS = ("relevant", "partial", "irrelevant")
JSON_BLOCK_RE = re.compile(r"\{.*\}", re.DOTALL)

# Temp 0 + explicit low effort: at the server default the judge spent 1200+ reasoning tokens
# and put its chain of thought in the content channel, so no JSON label appeared.
JUDGE_REASONING_EFFORT = "low"


class JudgeError(RuntimeError):
    """Judge output could not be parsed into a label — structural FAIL."""


def gold_text(body: str, script: object) -> str:
    """The body plus the extracted script: where a parser puts a code fence never changes gold."""
    if isinstance(script, str) and script.strip():
        return f"{body}\n{script.strip()}"
    return body


def judge_chat(client: Any, messages: list[ChatMessage]) -> Any:
    """The one judge call shape (temperature 0, bounded effort) for every judge leg."""
    return client.chat(messages, temperature=0.0, reasoning_effort=JUDGE_REASONING_EFFORT)


def citation_to_hit(citation: str, hits: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The hit behind a validated citation by exact cite match; None when absent (never guessed)."""
    cite = CITE_PREFIX_RE.sub("", citation)
    for h in hits:
        if h.get("cite") == cite:
            return h
    return None


def cited_doc_ids(citations: list[str], hits: list[dict[str, Any]]) -> tuple[set[str], list[str]]:
    """Doc ids behind validated citations, plus the citations that map to none."""
    docs: set[str] = set()
    unmatched: list[str] = []
    for c in citations:
        hit = citation_to_hit(c, hits)
        if hit is None:
            unmatched.append(c)
        else:
            docs.add(str(hit.get("doc_id") or ""))
    return docs, unmatched


def _packed_cite(item: dict[str, Any]) -> str | None:
    """`citation` of a SuppliedExcerpt or `cite` of a response hit; None unless a string."""
    raw = item.get("citation") if "citation" in item else item.get("cite")
    return raw if isinstance(raw, str) else None


def packed_citation_hits(citation: str, packed: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every packed entry carrying a citation's cite line (neighbours repeat their parent's);
    a `[n]` prefix whose slot carries the line selects that slot alone. Expanded responses
    only: the sibling-pool join keeps `citation_to_hit`."""
    match = CITE_PREFIX_RE.match(citation)
    cite = citation[match.end():] if match is not None else citation
    if match is not None:
        slot = int(citation[: match.end()].strip().strip("[]"))
        if any(type(item.get("index")) is int for item in packed):
            exact = [item for item in packed
                     if type(item.get("index")) is int and item["index"] == slot
                     and _packed_cite(item) == cite]
            if exact:
                return exact
        elif 1 <= slot <= len(packed) and _packed_cite(packed[slot - 1]) == cite:
            return [packed[slot - 1]]
    return [item for item in packed if _packed_cite(item) == cite]


def packed_cited_doc_ids(
    citations: list[str], packed: list[dict[str, Any]]
) -> tuple[set[str], list[str]]:
    """`cited_doc_ids` over an expanded response's packed join (`packed_citation_hits`)."""
    docs: set[str] = set()
    unmatched: list[str] = []
    for c in citations:
        matched = packed_citation_hits(c, packed)
        if not matched:
            unmatched.append(c)
        docs.update(str(item.get("doc_id") or "") for item in matched)
    return docs, unmatched


def _split_citation(citation: str) -> tuple[str, int | None]:
    """(cite line, `[n]` prompt slot or None) of a validated citation."""
    match = CITE_PREFIX_RE.match(citation)
    if match is None:
        return citation, None
    return citation[match.end():], int(citation[: match.end()].strip().strip("[]"))


def _expansion_added(
    cite: str, hits: list[dict[str, Any]], supplied: list[dict[str, Any]],
    pool: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Supplied excerpts under `cite` that expansion added; [] unless the response accounts
    for the whole line."""
    pooled = {h["chunk_id"] for h in pool if isinstance(h.get("chunk_id"), str)}
    retrieved = {h["chunk_id"]: h.get("doc_id") for h in hits
                 if isinstance(h.get("chunk_id"), str) and "neighbour_of" not in h}

    def added_by_expansion(hit: dict[str, Any]) -> bool:
        parent, doc_id = hit.get("neighbour_of"), hit.get("doc_id")
        return (isinstance(parent, str) and isinstance(doc_id, str) and bool(doc_id)
                and retrieved.get(parent) == doc_id)

    # Fail closed: an unpooled retrieved hit under the line could be what the answer cited.
    if any(h.get("cite") == cite and not added_by_expansion(h)
           and not (isinstance(h.get("chunk_id"), str) and h["chunk_id"] in pooled)
           for h in hits):
        return []
    added: list[dict[str, Any]] = []
    for item in supplied:
        if item.get("citation") != cite:
            continue
        index = item.get("index")
        if type(index) is not int or not 1 <= index <= len(hits):
            return []
        hit = hits[index - 1]
        if hit.get("cite") != cite or hit.get("doc_id") != item.get("doc_id"):
            return []
        if added_by_expansion(hit):
            added.append(item)
    return added


def expansion_citation_excerpts(
    citation: str, hits: list[dict[str, Any]], supplied: list[dict[str, Any]],
    pool: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Supplied excerpts behind a citation that neighbour expansion added (recorded slot, cite,
    doc_id, and a retrieved same-doc `neighbour_of` parent); the whole line fails closed to [].
    A bare citation maps every added excerpt, `[n]` only slot n; retrieved hits never."""
    cite, slot = _split_citation(citation)
    added = _expansion_added(cite, hits, supplied, pool)
    return added if slot is None else [item for item in added if item["index"] == slot]


def precision_recall(cited: set[str], gold: set[str]) -> tuple[float | None, float | None]:
    """Doc-level citation precision/recall; an empty denominator stays None so abstain rows
    and zero-hit paths never dilute the averages."""
    if not gold:
        return None, None
    if not cited:
        return None, 0.0
    inter = len(cited & gold)
    return inter / len(cited), inter / len(gold)


def judge_messages(answer: str, evidence: str) -> list[ChatMessage]:
    """NLI claim-vs-excerpt prompt; the judge never sees citation markers (validator-owned)."""
    return [
        ChatMessage(
            role="system",
            content=(
                "You are a strict grounding judge for a retrieval-augmented "
                "answer system. You are given manual EXCERPTS and an ANSWER "
                'produced from them. Reply with exactly one JSON object: '
                '{"label": "entailed"} when every factual claim in the ANSWER '
                'is supported by the EXCERPTS, {"label": "contradiction"} '
                'when the EXCERPTS contradict a claim, {"label": "neutral"} '
                "when the ANSWER makes claims the EXCERPTS neither support "
                "nor contradict. No other text."
            ),
        ),
        ChatMessage(role="user", content=f"EXCERPTS:\n{evidence}\n\nANSWER:\n{answer}"),
    ]


def relevance_messages(question: str, answer: str) -> list[ChatMessage]:
    """Answer-relevance prompt, apart from faithfulness: no excerpts, no citation markers."""
    return [
        ChatMessage(
            role="system",
            content=(
                "You are a strict answer-relevance judge for a "
                "retrieval-augmented question answering system. Given a "
                "QUESTION and an ANSWER, reply with exactly one JSON object: "
                '{"label": "relevant"} when the ANSWER directly addresses the '
                'QUESTION, {"label": "partial"} when it addresses only part '
                'of the QUESTION or drifts off-topic, {"label": "irrelevant"} '
                "when it does not address the QUESTION. No other text."
            ),
        ),
        ChatMessage(role="user", content=f"QUESTION:\n{question}\n\nANSWER:\n{answer}"),
    ]


def _parse_label(text: str, labels: tuple[str, ...]) -> str:
    """One label from the judge's JSON reply (fences/prose tolerated); otherwise JudgeError."""
    m = JSON_BLOCK_RE.search(text)
    if m:
        try:
            label = json.loads(m.group(0)).get("label")
        except json.JSONDecodeError:
            label = None
        if label in labels:
            return label
    raise JudgeError(f"unparseable judge reply: {text[:120]!r}")


def parse_judge_label(text: str) -> str:
    """Faithfulness label (entailed/neutral/contradiction)."""
    return _parse_label(text, JUDGE_LABELS)


def parse_relevance_label(text: str) -> str:
    """Relevance label (relevant/partial/irrelevant)."""
    return _parse_label(text, RELEVANCE_LABELS)


def evidence_for_citations(citations: list[str], hits: list[dict[str, Any]]) -> tuple[str, list[str]]:
    """Bounded excerpt text behind the cited hits, plus the unmapped citations."""
    texts: list[str] = []
    unmapped: list[str] = []
    for c in citations:
        hit = citation_to_hit(c, hits)
        if hit is None:
            unmapped.append(c)
        else:
            texts.append(str(hit.get("text") or ""))
    return _bounded_evidence(texts), unmapped


def _bounded_evidence(texts: list[str]) -> str:
    evidence = "\n\n---\n\n".join(texts)
    if len(evidence) > JUDGE_MAX_EVIDENCE_CHARS:
        evidence = evidence[:JUDGE_MAX_EVIDENCE_CHARS] + "\n…[truncated for the judge]"
    return evidence


def evidence_for_expanded_citations(
    citations: list[str], pool: list[dict[str, Any]],
    hits: list[dict[str, Any]], supplied: list[dict[str, Any]],
) -> tuple[str, list[str]]:
    """`evidence_for_citations` for an expanded streamed final: a `[n]` naming an added excerpt
    reads it alone; a pooled cite reads the pool hit plus (bare) its added excerpts, its own chunk
    once; an unpooled cite reads its added excerpts, or is unmapped without any."""
    texts: list[str] = []
    unmapped: list[str] = []
    for c in citations:
        cite, slot = _split_citation(c)
        added = _expansion_added(cite, hits, supplied, pool)
        exact = [item for item in added if item["index"] == slot]
        hit = citation_to_hit(c, pool)
        if exact:
            chosen = exact
        elif hit is not None:
            texts.append(str(hit.get("text") or ""))
            pooled_id = hit.get("chunk_id")
            chosen = [] if slot is not None else [
                item for item in added
                if not isinstance(pooled_id, str) or hits[item["index"] - 1].get("chunk_id") != pooled_id
            ]
        else:
            chosen = added if slot is None else []
            if not chosen:
                unmapped.append(c)
        texts.extend(str(item.get("text") or "") for item in chosen)
    return _bounded_evidence(texts), unmapped
