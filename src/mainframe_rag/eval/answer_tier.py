"""Harness L2 — answer tier: citation precision/recall, faithfulness judge,
truncation rate, syntax-shape compliance.

Where it sits
    L1 (mainframe_rag.eval.retrieval) gates retrieval deterministically
    against a snapshot-pinned index. L2 scores the ANSWER tier on the live
    stack (Qdrant + gateway-backed embedding and reasoning): retrieval
    metrics cannot see whether the reasoning model cites the right books,
    stays faithful to the excerpts it cites, finishes its output, or codes
    the construct the query asked for.

Judging contract (inherits the answer-tier eval's rules)
    The agent's citation validator (agent/cites.py via parse_answer) is the
    single source of truth for grounding; /v1/answer only ever returns
    validated citations, so this harness NEVER re-parses model text for
    citations.     Structural verdicts (refusal on answer rows, trap answered,
    zero validated citations on the LLM path, gold substrings, inferred-only
    citations) come from mainframe_rag.eval.answers runner — one judging path,
    not two. Grounding is explicit-provenance only (issue #269): the
    `citations_inferred` flag never counts toward `grounded_rate`.

    L2 adds four measurements, all pure additions to those rows:

    citation precision/recall (doc-level, vs expected_doc_ids)
        Which cited docs are in the entry's gold set (precision) and how
        much of the gold set was cited (recall). Citation strings are
        `[n] {hit.cite}`; because /v1/answer retrieves with the same
        retrieve_search call /v1/search makes (same query, no filters,
        deterministic index), each citation maps back to its hit by exact
        cite-string match — no doc-number regex guessing. L2 fetches that
        pool with a sibling /v1/search request as deep as the answer's own
        retrieval: `answer_hit_limit` from the settings the in-process app
        answers with (#1377; 8 before, while the answer took 16), recorded
        as `pool_depth` in the metrics. With candidate selection on, the
        answer's hits are picked from a wider candidate list, so a cited
        hit ranked below `answer_hit_limit` is still outside the pool. It
        fetches the pool rather than
        seeing the answer request's internal retrieval (the buffered
        response deliberately does not expose it), so it must run on the
        L1-pinned collection; any citation that does not map back to the
        fetched pool FAILS the row — P/R computed over a silently-wrong
        join would be worse than no measurement. One exception (#1377):
        with neighbour expansion on, L2 reads the streamed final, and a
        citation outside the pool is grounded when that final records it
        as a neighbour expansion added to a retrieved hit of the same
        document (judging.expansion_citation_excerpts). Nothing else
        outside the pool is.
    faithfulness (temp-0 NLI judge)
        The same local reasoning model judges, per grounded answer, whether
        the ANSWER is entailed by / contradicted by / unsupported-by the
        cited excerpts' text (claim-vs-excerpt prompting, temperature 0).
        The judge never sees the citation markers — only the evidence text
        and the answer body. Unparseable judge output is a structural FAIL
        (judge infrastructure must never silently pass a row); the label
        distribution is trend data, not a gate.
    relevance (L4 only, `relevance_enabled=True`)
        A second temp-0 judge labels the answer relevant/partial/irrelevant
        to the question — without excerpts, so it says nothing about
        grounding. L2 itself keeps its four measurements; harness_l4.py
        requests this leg and owns its thresholds. Unparseable output is a
        structural FAIL like faithfulness.
    truncation rate
        The app alerts finish_reason != stop per request in its logs (the
        response contract deliberately does not expose it). L2 runs the app
        in-process, captures those alert lines, and joins them to rows by
        request_id. Rate is trend data.
    syntax-shape compliance
        Syntax answer entries carry a `syntax_pattern` (authored in
        scripts/build_golden_corpus.py): the produced answer/script must
        match it. A miss is a structural FAIL — the query asked to code a
        construct and the answer must name it. Keyword-presence patterns by
        design; tighten per entry only after observing real outputs.

Gate vs trend
    Structural FAILs (grounding honesty + syntax misses + judge errors +
    request errors) gate the exit code, exactly like the answer-tier eval.
    Numeric rates (P/R, faithfulness, truncation) are recorded in the JSON
    report and the run manifest for trend inspection — reasoning-model
    sampling is not run-deterministic, so tolerance-gating them would gate
    noise. No retries: /v1/answer is single-shot by contract.

Execution shape
    In-process FastAPI TestClient against the live app, using production
    code and lifespan-built clients. Requires the live stack (Qdrant +
    gateway-backed embedding and reasoning); run eval:harness:l2 explicitly,
    never as part of plain pytest or a PR gate. Sampling uses the shared
    deterministic stratified round-robin.
"""

from __future__ import annotations

import json
import logging
import re
import sys
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

from mainframe_rag.eval.answers import (
    AnswerCapture,
    ResponseJoin,
    answer_completeness,
    failure_bucket,
    inferred_index_off_gold,
    run_query,
    select_sample,
    why_mode,
)
from mainframe_rag.eval.judging import (
    JUDGE_LABELS,
    RELEVANCE_LABELS,
    JudgeError,
    cited_doc_ids,
    evidence_for_citations,
    evidence_for_expanded_citations,
    expansion_citation_excerpts,
    judge_chat,
    judge_messages,
    parse_judge_label,
    parse_relevance_label,
    precision_recall,
    relevance_messages,
)

# Shared citation-index shape ([n] / [n, m]); see the inference rule in
# agent/answer.py — parentheses are IBM-manual noise, never markers.
_INLINE_CITE_RE = re.compile(r"\[\s*\d+(?:\s*,\s*\d+)*\s*\]")


class _AlertCapture(logging.Handler):
    """Buffer the app's per-request JSON log lines (logger 'agent') so L2 can
    join finish_reason != stop alerts to the row that produced them. The
    response contract deliberately does not expose finish_reason; the log
    line is the documented signal (agent/app.py)."""

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.alerts: dict[str, str] = {}

    def emit(self, record: logging.LogRecord) -> None:
        try:
            payload = json.loads(record.getMessage())
        except json.JSONDecodeError:
            return
        if payload.get("action") == "answer_alert" and payload.get("alert") == "finish_reason_non_stop":
            rid = str(payload.get("request_id") or "")
            if rid:
                self.alerts[rid] = str(payload.get("finish_reason") or "non-stop")


def syntax_check(pattern: str, body: str, script: str | None) -> bool:
    """True when the produced answer (or its fenced script) matches the
    entry's syntax-shape gold. Compile errors fail closed via JudgeError —
    a broken pattern must gate loudly, never silently pass."""
    try:
        rx = re.compile(pattern)
    except re.error as exc:
        raise JudgeError(f"invalid syntax_pattern {pattern!r}: {exc}") from exc
    hay = f"{body}\n{script or ''}"
    return rx.search(hay) is not None


def summarize_l2(results: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate L2 rows: rates are trend data, structural fails gate."""
    judged = [r for r in results if r.get("verdict") in ("pass", "fail")]
    answer_llm = [
        r for r in judged
        if r["expected_behavior"] == "answer" and r.get("path") == "llm"
    ]
    syntax_rows = [r for r in answer_llm if r.get("query_class") == "syntax"]

    def rate(num: int, den: int) -> float | None:
        return round(num / den, 4) if den else None

    precs = [r["citation_precision"] for r in judged if r.get("citation_precision") is not None]
    recs = [r["citation_recall"] for r in judged if r.get("citation_recall") is not None]
    labels = [r["judge_label"] for r in judged if r.get("judge_label") in JUDGE_LABELS]
    judge_errs = sum(1 for r in judged if r.get("judge_error"))
    relevances = [r["relevance_label"] for r in judged if r.get("relevance_label") in RELEVANCE_LABELS]
    relevance_errs = sum(1 for r in judged if r.get("relevance_error"))
    n_answer = len(answer_llm)
    metrics: dict[str, Any] = {
        "queries": len(results),
        "judged": len(judged),
        "errors": sum(1 for r in results if r.get("verdict") == "error"),
        "structural_fails": sum(1 for r in judged if r["verdict"] == "fail"),
        "answer_llm_n": n_answer,
        "grounded_rate": rate(
            sum(1 for r in answer_llm if r.get("citations") and not r.get("citations_inferred")),
            n_answer,
        ),
        "inferred_citations": sum(1 for r in judged if r.get("citations_inferred")),
        "citation_precision": round(sum(precs) / len(precs), 4) if precs else None,
        "citation_recall": round(sum(recs) / len(recs), 4) if recs else None,
        "truncation_rate": rate(sum(1 for r in answer_llm if r.get("truncated")), n_answer),
        "syntax_compliance": (
            round(sum(1 for r in syntax_rows if r.get("syntax_ok")) / len(syntax_rows), 4)
            if syntax_rows else None
        ),
        "syntax_n": len(syntax_rows),
        "faithfulness": {
            "judged": len(labels),
            "judge_errors": judge_errs,
            **{lbl: rate(sum(1 for l in labels if l == lbl), len(labels)) for lbl in JUDGE_LABELS},
        },
        "relevance": {
            "judged": len(relevances),
            "judge_errors": relevance_errs,
            **{
                lbl: rate(sum(1 for l in relevances if l == lbl), len(relevances))
                for lbl in RELEVANCE_LABELS
            },
        },
        "unmapped_citations": sum(len(r.get("unmatched_citations") or []) for r in judged),
        # Truncation attribution (issue #298): truncated share per served
        # query complexity. Unknown covers rows without the answer log join
        # (error rows, zero-hits path) — a missing signal, never a verdict.
        "by_complexity": _by_complexity_truncation(answer_llm, rate),
        # WHY slices (issue #299): P/R means per query class plus the
        # template-bucketed failure histogram, so the report reads off
        # which mode dominates instead of grepping row strings.
        "by_class": _by_class_pr(judged),
        "by_failure": _by_failure_histogram(judged),
        # Citation WHY shares (issue #299): one dominant mode per row plus
        # the inferred-path wrong-index counter.
        "by_why": _by_why(judged),
        "inferred_index_off_gold": sum(1 for r in judged if inferred_index_off_gold(r)),
    }
    # Answer completeness (issue #305): the share of gold-retrieved answer
    # rows whose validated citations cover every expected doc. This is the
    # issue's fix gate — a refusal or partial answer over retrieved gold is
    # incomplete. None when no judged row carried the pool join.
    metrics["answer_completeness_n"], metrics["answer_completeness"] = answer_completeness(judged)
    # Verification states (issue #365): the served state per judged row plus
    # the opt-in acceptance mismatches. The histogram is the acceptance-run
    # shape (dev golden rows all opt in; the frozen holdout opts in only
    # after an adjudicated re-freeze).
    by_state: Counter[str] = Counter(
        str(r.get("verification_state") or "unknown") for r in judged
    )
    metrics["by_verification_state"] = dict(sorted(by_state.items()))
    metrics["state_mismatches"] = sum(
        1
        for r in judged
        if r.get("expected_verification_state") is not None
        and r.get("verification_state") != r["expected_verification_state"]
    )
    # Claim-support slices (issue #365): entailment per query class so
    # procedure (syntax/diagnostic) and version-sensitive rows read apart
    # from the aggregate. Judge-assisted trend data, never an entailment
    # proof; the aggregate `faithfulness` block stays unchanged.
    metrics["faithfulness_by_class"] = _faithfulness_by_class(judged, rate)
    return metrics


def _faithfulness_by_class(
    judged: list[dict[str, Any]], rate: Callable[[int, int], float | None]
) -> dict[str, dict[str, Any]]:
    """Entailment/neutral/contradiction per query class (issue #365). The
    judge sees the cited hits' text (evidence_for_citations), so this
    measures claim support against the cited supplied evidence — advisory,
    never a runtime proof (docs/eval.md §5)."""
    out: dict[str, dict[str, Any]] = {}
    for cls in sorted({str(r.get("query_class") or "unknown") for r in judged}):
        rows = [r for r in judged if str(r.get("query_class") or "unknown") == cls]
        labels = [r["judge_label"] for r in rows if r.get("judge_label") in JUDGE_LABELS]
        out[cls] = {
            "judged": len(labels),
            **{
                lbl: rate(sum(1 for lbl_ in labels if lbl_ == lbl), len(labels))
                for lbl in JUDGE_LABELS
            },
        }
    return out


def _by_why(judged: list[dict[str, Any]]) -> dict[str, int]:
    """Dominant citation-WHY mode per row, template-stable. Pure."""
    hist: dict[str, int] = {}
    for r in judged:
        mode = why_mode(r)
        hist[mode] = hist.get(mode, 0) + 1
    return dict(sorted(hist.items()))


def _by_class_pr(judged: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Mean P/R per query class over rows that have the metric. Pure."""
    precs: dict[str, list[float]] = {}
    recs: dict[str, list[float]] = {}
    ns: dict[str, int] = {}
    for r in judged:
        cls = str(r.get("query_class") or "unknown")
        ns[cls] = ns.get(cls, 0) + 1
        if r.get("citation_precision") is not None:
            precs.setdefault(cls, []).append(r["citation_precision"])
        if r.get("citation_recall") is not None:
            recs.setdefault(cls, []).append(r["citation_recall"])
    out: dict[str, dict[str, Any]] = {}
    for cls in sorted(ns):
        out[cls] = {
            "n": ns[cls],
            "citation_precision": (
                round(sum(precs[cls]) / len(precs[cls]), 4) if cls in precs else None
            ),
            "citation_recall": (
                round(sum(recs[cls]) / len(recs[cls]), 4) if cls in recs else None
            ),
        }
    return out


def _by_failure_histogram(judged: list[dict[str, Any]]) -> dict[str, int]:
    """Template-bucketed failure counts (shared bucketing with eval_answers).
    Pure."""
    hist: dict[str, int] = {}
    for r in judged:
        for f in r.get("failures") or []:
            bucket = failure_bucket(f)
            hist[bucket] = hist.get(bucket, 0) + 1
    return dict(sorted(hist.items()))


def _by_complexity_truncation(
    answer_llm: list[dict[str, Any]], rate: Any
) -> dict[str, dict[str, int | float | None]]:
    """Truncated share per served query complexity (issue #298). Pure."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in answer_llm:
        groups.setdefault(row.get("query_complexity") or "unknown", []).append(row)
    return {
        complexity: {
            "n": len(crows),
            "truncated": sum(1 for r in crows if r.get("truncated")),
            "truncation_rate": rate(sum(1 for r in crows if r.get("truncated")), len(crows)),
        }
        for complexity, crows in sorted(groups.items())
    }


def gate_l2(metrics: dict[str, Any]) -> tuple[str, list[str]]:
    """Structural gate: L2 rates are trend data; only fails and errors hold
    the verdict (mirrors harness.py's gate shape)."""
    reasons: list[str] = []
    if metrics["structural_fails"]:
        reasons.append(f"{metrics['structural_fails']} structural failure(s)")
    if metrics["errors"]:
        reasons.append(f"{metrics['errors']} request error(s)")
    if metrics["faithfulness"]["judge_errors"]:
        reasons.append(f"{metrics['faithfulness']['judge_errors']} faithfulness judge error(s)")
    if metrics["relevance"]["judge_errors"]:
        reasons.append(f"{metrics['relevance']['judge_errors']} relevance judge error(s)")
    return ("hold" if reasons else "pass"), reasons


def write_summary(path: Path, results: list[dict[str, Any]], metrics: dict[str, Any]) -> None:
    f = metrics["faithfulness"]
    lines: list[str] = [
        "# Harness L2 — answer tier",
        "",
        f"- queries: {metrics['queries']} (judged {metrics['judged']}, errors {metrics['errors']})",
        (
            f"- citation pool depth: {metrics.get('pool_depth')} (sibling /v1/search hits, "
            "the answer's answer_hit_limit; records before #1377 used 8)"
        ),
        f"- grounded rate: {metrics['grounded_rate']} (n={metrics['answer_llm_n']} LLM-path answers)",
        (
            f"- answer completeness (gold in pool): {metrics.get('answer_completeness')} "
            f"(n={metrics.get('answer_completeness_n')}: answer rows whose expected docs were "
            "retrieved; share whose validated citations cover all of them)"
        ),
        (
            "- citation precision/recall (doc-level): "
            f"{metrics['citation_precision']} / {metrics['citation_recall']}  "
            "(precision: mean over rows with ≥1 citation; recall: over all answer rows "
            "with gold, zero cites = 0 — recall is the stricter half)"
        ),
        f"- truncation rate: {metrics['truncation_rate']} (non-stop finishes, from the app's alert logs)",
        (
            "- by complexity (served query complexity from the answer log line; "
            "unknown = rows without the join): "
            + ", ".join(
                f"{complexity} {block['truncated']}/{block['n']} ({block['truncation_rate']})"
                for complexity, block in (metrics.get("by_complexity") or {}).items()
            )
        ),
        (
            f"- syntax compliance: {metrics['syntax_compliance']} (n={metrics['syntax_n']})  "
            "(keyword-presence gold: the construct was NAMED, not that valid syntax was produced)"
        ),
        (
            f"- faithfulness: entailed {f['entailed']}, neutral {f['neutral']}, "
            f"contradiction {f['contradiction']} (judged {f['judged']}, judge errors {f['judge_errors']})"
        ),
        f"- structural fails: {metrics['structural_fails']} (gates), unmapped citations: {metrics['unmapped_citations']} (each fails its row)",
        "- by class P/R (means over rows carrying the metric): "
        + ", ".join(
            f"{cls} n={b['n']} P/R {b['citation_precision']}/{b['citation_recall']}"
            for cls, b in (metrics.get("by_class") or {}).items()
        ),
        "- by failure: "
        + ", ".join(
            f"{bucket} x{count}" for bucket, count in (metrics.get("by_failure") or {}).items()
        ),
        "- by citation WHY mode: "
        + ", ".join(
            f"{mode} x{count}" for mode, count in (metrics.get("by_why") or {}).items()
        )
        + f"; inferred indices off gold: {metrics.get('inferred_index_off_gold')}",
        "",
    ]
    fails = [r for r in results if r.get("verdict") in ("fail", "error")]
    if fails:
        lines.append("## Failures")
        for r in fails:
            lines.append(f"### {r['id']} ({r['verdict']}, {r['expected_behavior']})")
            lines.append(f"- query: {r['query']}")
            for failure in r.get("failures") or []:
                lines.append(f"- FAIL: {failure}")
            if r.get("judge_error"):
                lines.append(f"- judge error: {r['judge_error']}")
            if r.get("syntax_ok") is False:
                lines.append(f"- syntax pattern missed: {r.get('syntax_pattern')}")
            if r.get("citations") is not None:
                lines.append(f"- citations: {r['citations']}")
            lines.append("")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def apply_l2_measurements(
    row: dict[str, Any],
    entry: dict[str, Any],
    hits: list[dict[str, Any]],
    alerts: dict[str, str],
    expansion: ResponseJoin | None = None,
) -> None:
    """Attach the L2 measurements to one answer-tier row and fail closed on
    anything that would make a rate silently wrong. Pure function (no stack
    access) so hermetic tests fire every branch; the faithfulness judge
    stays in run_l2 because it needs the live client.

    Fail-closed rules (all structural, all gating):
      - a validated citation that does not map back to a hit — the join
        behind citation P/R is broken, so P/R must not present itself as an
        honest trend (the /v1/search pool can diverge from the agent's
        retrieval; run L2 on the L1-pinned collection and this fires only
        on real drift);
      - a missing request_id on an LLM-path row — truncation would read
        false by construction instead of being measured.

    `expansion` (#1377) is the row's `ResponseJoin` when its streamed final
    showed neighbour expansion ran. A citation the pool does not hold is
    then grounded only by `expansion_citation_excerpts` (a recorded
    neighbour of a retrieved hit of the same document, under a cite line
    no retrieved hit outside the pool shares) and listed in
    `expansion_citations`; every other citation keeps the rule above.
    """
    rid = row.get("request_id")
    if row.get("path") == "llm":
        if rid is None:
            row["truncated"] = None
            row.setdefault("failures", []).append("truncation unverifiable: response had no request_id")
            row["verdict"] = "fail"
        else:
            row["truncated"] = str(rid) in alerts

    cited, unmatched = cited_doc_ids(row.get("citations") or [], hits)
    if (
        unmatched and expansion is not None
        and expansion.hits is not None and expansion.supplied is not None
    ):
        added: list[str] = []
        for citation in unmatched:
            excerpts = expansion_citation_excerpts(
                citation, expansion.hits, expansion.supplied, hits)
            if excerpts:
                added.append(citation)
                cited.update(str(item["doc_id"]) for item in excerpts)
        if added:
            unmatched = [c for c in unmatched if c not in added]
            row["expansion_citations"] = added
    row["cited_doc_ids"] = sorted(cited)
    row["unmatched_citations"] = unmatched
    gold = set(entry.get("expected_doc_ids") or [])
    if row["expected_behavior"] == "answer" and gold:
        prec, rec = precision_recall(cited, gold)
        row["citation_precision"] = prec
        row["citation_recall"] = rec
    if unmatched and row.get("path") == "llm":
        row.setdefault("failures", []).append(
            f"{len(unmatched)} validated citation(s) not in the fetched hit set: {unmatched}"
        )
        row["verdict"] = "fail"

    # Answer-content floor (issue #192): validated citations over a vacuous
    # body are decoration, not grounding — a weak model emitting only a
    # copied Citations: section photographs healthy P/R over zero
    # substance. Inline [n] / [n, m] markers are the shared citation shape
    # (parentheses are manual noise, never stripped). Script answers are
    # exempt (code carries the substance); honest abstentions never reach
    # here (no citations) and stay judged by the refusal verdict.
    if (
        row.get("path") == "llm"
        and row.get("expected_behavior") == "answer"
        and (row.get("citations") or [])
        and not row.get("script")
        and not _INLINE_CITE_RE.sub("", row.get("answer") or "").strip()
    ):
        row.setdefault("failures", []).append(
            "answer body has no substantive prose outside citations: "
            "validated citations over a vacuous body"
        )
        row["verdict"] = "fail"

    # Syntax-shape gold: LLM-path rows with real model text only — a
    # zero-hits canned message is already a structural fail via the
    # answer-tier verdict.
    pattern = entry.get("syntax_pattern")
    if pattern and row.get("path") == "llm" and not row.get("failures"):
        row["syntax_pattern"] = pattern
        try:
            row["syntax_ok"] = syntax_check(pattern, row.get("answer") or "", row.get("script"))
            if not row["syntax_ok"]:
                row.setdefault("failures", []).append(f"syntax pattern missed: {pattern}")
                row["verdict"] = "fail"
        except JudgeError as exc:
            row["syntax_ok"] = None
            row.setdefault("failures", []).append(str(exc))
            row["verdict"] = "fail"


def run_l2(
    entries: list[dict[str, Any]],
    max_queries: int | None,
    judge_enabled: bool = True,
    relevance_enabled: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Live run: search rows (deterministic, same pool the agent answers
    from), /v1/answer per entry, then the L2 measurements. Returns (rows,
    metrics). ``relevance_enabled`` adds the answer-relevance judge (L4);
    L2 itself runs faithfulness only."""
    from fastapi.testclient import TestClient

    import mainframe_rag.agent.app as app_mod
    from mainframe_rag.agent.answer import HttpxLLMClient
    from mainframe_rag.config import load_settings

    settings = load_settings()
    # Pool depth (#1377, maintainer decision 2026-12-02): the answer's own
    # retrieval depth, read from the settings the in-process app answers
    # with, so a cited hit the answer retrieved at rank 9-16 maps to the pool.
    pool_depth = int(settings.answer_hit_limit)
    # Neighbour expansion on (the default since #1368): read the streamed
    # final, the only answer response that records which hits expansion added
    # (#1377). Off, the buffered request and row are what they always were.
    stream = getattr(settings, "answer_expand_enabled", False) is True
    sample = entries if max_queries is None else select_sample(entries, max_queries)
    print(f"[*] harness L2: {len(sample)} of {len(entries)} entries", file=sys.stderr)

    capture = _AlertCapture()
    logging.getLogger("agent").addHandler(capture)
    answers = AnswerCapture()
    logging.getLogger("agent").addHandler(answers)

    judge_client: Any = None
    if judge_enabled:
        judge_client = HttpxLLMClient(settings)

    results: list[dict[str, Any]] = []
    try:
        with TestClient(app_mod.app) as client:
            search_cache: dict[str, list[dict[str, Any]]] = {}

            def hits_for(query: str) -> list[dict[str, Any]]:
                if query not in search_cache:
                    resp = client.post("/v1/search", json={"query": query, "limit": pool_depth})
                    # TestClient returns JSON — hits are already plain dicts
                    search_cache[query] = (
                        list(resp.json().get("hits", [])) if resp.status_code == 200 else []
                    )
                return search_cache[query]

            for i, entry in enumerate(sample, 1):
                hits = hits_for(entry["query"])
                # WHY join (issue #299): the same sibling pool the
                # measurements below use travels with the row, so
                # retriever blame (gold never pooled) splits from reader
                # blame (gold pooled, uncited) without rejoining gold.
                # Sampling temperature (issue #596): L2/L4 stay on the server
                # default (None) — their thresholds were recorded under it,
                # so moving them to 0 needs its own threshold re-record PR.
                join = ResponseJoin() if stream else None
                row = run_query(client, entry, answers.signals, hits, temperature=None,
                                stream=stream, response_join=join)
                if stream and "client_first_token_ms" in row:
                    # The in-process client buffers the stream: its first-token
                    # time is the total time, so neither field is a measurement.
                    row["client_first_token_ms"] = row["decode_tps"] = None
                apply_l2_measurements(row, entry, hits, capture.alerts, join)

                # Faithfulness judge: grounded, non-refused model text.
                if (
                    judge_client is not None
                    and row.get("path") == "llm"
                    and row["expected_behavior"] == "answer"
                    and row.get("citations")
                    and not row.get("failures")
                ):
                    if join is not None and join.hits is not None and join.supplied is not None:
                        evidence, _unmapped = evidence_for_expanded_citations(
                            row["citations"], hits, join.hits, join.supplied)
                    else:
                        evidence, _unmapped = evidence_for_citations(row["citations"], hits)
                    try:
                        chat = judge_chat(judge_client, judge_messages(row["answer"], evidence))
                        row["judge_label"] = parse_judge_label(chat.content)
                    except Exception as exc:  # noqa: BLE001 — judge infra fails closed
                        row["judge_error"] = f"{type(exc).__name__}: {exc}"
                        row.setdefault("failures", []).append(f"faithfulness judge failed: {row['judge_error']}")
                        row["verdict"] = "fail"

                # Relevance judge (L4 only): same grounded, non-failed rows;
                # it sees only question + answer, never excerpts or markers.
                if (
                    relevance_enabled
                    and judge_client is not None
                    and row.get("path") == "llm"
                    and row["expected_behavior"] == "answer"
                    and row.get("citations")
                    and not row.get("failures")
                ):
                    try:
                        chat = judge_chat(
                            judge_client, relevance_messages(entry["query"], row["answer"])
                        )
                        row["relevance_label"] = parse_relevance_label(chat.content)
                    except Exception as exc:  # noqa: BLE001 — judge infra fails closed
                        row["relevance_error"] = f"{type(exc).__name__}: {exc}"
                        row.setdefault("failures", []).append(f"relevance judge failed: {row['relevance_error']}")
                        row["verdict"] = "fail"

                results.append(row)
                marker = row.get("verdict", "?").upper()
                extra = ""
                if row.get("judge_label"):
                    extra = f" judge={row['judge_label'][:4]}"
                if row.get("relevance_label"):
                    extra += f" rel={row['relevance_label'][:3]}"
                print(
                    f"[{i:>3}/{len(sample)}] {marker:5s} {row['id']:8s} {row['query'][:52]}{extra}",
                    file=sys.stderr,
                )
                for failure in row.get("failures") or []:
                    print(f"        FAIL {failure}", file=sys.stderr)
    finally:
        logging.getLogger("agent").removeHandler(capture)
        logging.getLogger("agent").removeHandler(answers)
        if judge_client is not None:
            judge_client.close()

    metrics = summarize_l2(results)
    # Recorded per run so reports at different depths are not compared as
    # like for like (records before #1377 used 8).
    metrics["pool_depth"] = pool_depth
    return results, metrics
