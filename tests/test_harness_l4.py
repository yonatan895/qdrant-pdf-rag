"""Harness L4 (answer-quality gate) unit tests: pure functions, no stack.

Structural faults always fail; rate means gate against a committed reference with a
tolerance band; an uncomputed metric or bad reference fails closed.
"""

import json
from pathlib import Path

import pytest

from mainframe_rag.eval.quality import (
    ThresholdError,
    build_review_queue,
    gate_l4,
    load_thresholds,
    record_blockers,
    save_thresholds,
    summarize_l4,
)


def _run_metrics(**over):
    m = {
        "queries": 24,
        "structural_fails": 0,
        "errors": 0,
        "grounded_rate": 0.8,
        "citation_precision": 0.5,
        "citation_recall": 0.6,
        "truncation_rate": 0.1,
        "syntax_compliance": 0.9,
        "faithfulness": {"judge_errors": 0, "entailed": 0.7, "neutral": 0.2, "contradiction": 0.1},
        "relevance": {"judge_errors": 0, "relevant": 0.8, "partial": 0.1, "irrelevant": 0.1},
    }
    m.update(over)
    return m


def _run(rows=None, **over):
    return {"rows": rows or [], "metrics": _run_metrics(**over)}


def _thresholds(tolerance=0.05, metrics=None, meta=None):
    refs = {
        "grounded_rate": 0.8,
        "citation_precision": 0.5,
        "citation_recall": 0.6,
        "truncation_rate": 0.1,
        "syntax_compliance": 0.9,
        "faithfulness.entailed": 0.7,
        "faithfulness.contradiction": 0.1,
        "relevance.relevant": 0.8,
        "relevance.irrelevant": 0.1,
    }
    refs.update(metrics or {})
    meta_doc = {
        "tolerance": tolerance,
        "venue": "real_manuals",
        "embed_mode": "vllm",
        "llm_model_reasoning": "E4B",
        "updated": "2026-09-11",
    }
    meta_doc.update(meta or {})
    return {"_meta": meta_doc, "metrics": refs}


def test_summarize_means_rates_and_sums_faults():
    runs = [
        _run(grounded_rate=0.8, structural_fails=1, errors=1,
             by_verification_state={"accepted": 10, "unverified_draft": 2},
             state_mismatches=1,
             faithfulness={"judge_errors": 1, "entailed": 0.6, "neutral": 0.3, "contradiction": 0.1}),
        _run(grounded_rate=1.0, structural_fails=0, errors=0,
             by_verification_state={"accepted": 12},
             relevance={"judge_errors": 2, "relevant": 0.9, "partial": 0.1, "irrelevant": 0.0}),
    ]
    summary = summarize_l4(runs)
    assert summary["repeats"] == 2
    assert summary["queries_per_run"] == 24
    assert summary["structural_fails"] == 1
    assert summary["errors"] == 1
    assert summary["judge_errors"] == 3  # faithfulness + relevance legs
    assert summary["metrics"]["grounded_rate"] == pytest.approx(0.9)
    assert summary["metrics"]["relevance.relevant"] == pytest.approx(0.85)
    # Summed across repeats, report-only (never
    # in GATED_METRICS, so recording a reference cannot adopt it silently).
    assert summary["by_verification_state"] == {"accepted": 22, "unverified_draft": 2}
    assert summary["state_mismatches"] == 1


def test_gate_structural_fault_dominates_healthy_rates():
    summary = summarize_l4([_run(structural_fails=2), _run()])
    verdict, reasons, _ = gate_l4(summary, _thresholds())
    assert verdict == "fail"
    assert any("structural failure" in r for r in reasons)
    assert not any("grounded_rate" in r for r in reasons)


@pytest.mark.parametrize("runs,metric", [
    # syntax_compliance is None when a sample has no syntax rows.
    ([_run(syntax_compliance=None), _run(syntax_compliance=None)], "syntax_compliance"),
    # A leg missing from one repeat cannot be averaged over the others.
    ([_run(), _run(relevance={"judge_errors": 0})], "relevance.relevant"),
], ids=["none-everywhere", "missing-in-one-repeat"])
def test_gate_uncomputed_metric_fails_closed(runs, metric):
    verdict, reasons, _ = gate_l4(summarize_l4(runs), _thresholds())
    assert verdict == "fail"
    assert any(metric in r and "not computed" in r for r in reasons)


@pytest.mark.parametrize(("runs", "verdict", "queue", "reason"), [
    (None, "pass", [], None),
    # A metric inside the tolerance band is a human-review item, not a fail:
    # exactly that metric (and no other) enters the review queue.
    ([{"grounded_rate": 0.77}] * 2, "hold", ["grounded_rate"], ("borderline",)),
    # Clearly outside the band fails, naming the metric and the direction.
    ([{"grounded_rate": 0.60}] * 2, "fail", [], ("grounded_rate", "outside")),
    # A lower-is-better metric clearly over its reference fails.
    ([{"truncation_rate": 0.30}] * 2, "fail", [], ("truncation_rate",)),
])
def test_gate_verdict_bands(runs, verdict, queue, reason):
    summary = summarize_l4([_run(**kw) for kw in (runs or [{}, {}])])
    got, reasons, borderline = gate_l4(summary, _thresholds())
    assert got == verdict, reasons
    assert borderline == queue
    if reason is None:
        assert reasons == []
    else:
        # Base semantics: the metric name and the verdict word share one reason.
        assert any(all(text in r for text in reason) for r in reasons), reasons


def test_load_thresholds_missing_or_malformed_fails_closed(tmp_path: Path):
    with pytest.raises(ThresholdError):
        load_thresholds(tmp_path / "nope.json")
    missing_metric = _thresholds()
    del missing_metric["metrics"]["truncation_rate"]
    missing_tier = _thresholds()
    del missing_tier["_meta"]["llm_model_reasoning"]
    for ref in (missing_metric, missing_tier, _thresholds(tolerance=2.0)):
        path = tmp_path / "ref.json"
        path.write_text(json.dumps(ref))
        with pytest.raises(ThresholdError):
            load_thresholds(path)


def test_save_thresholds_records_mode_and_rounds(tmp_path: Path):
    class _S:
        qdrant_collection = "real_manuals"
        embed_mode = "vllm"
        llm_model_reasoning = "E4B"

    summary = summarize_l4([_run(), _run()])
    path = tmp_path / "ref.json"
    doc = save_thresholds(path, summary, _S(), repeats=3)
    assert doc["_meta"]["venue"] == "real_manuals"
    assert doc["_meta"]["embed_mode"] == "vllm"
    assert doc["_meta"]["llm_model_reasoning"] == "E4B"
    assert doc["_meta"]["tolerance"] == 0.15
    assert doc["metrics"]["grounded_rate"] == 0.8
    assert load_thresholds(path)["metrics"]["relevance.relevant"] == 0.8


def test_l4_reports_record_the_citation_pool_depth(tmp_path: Path):
    """Report-only: never gated, recorded in a new reference's _meta, and an older reference
    without it (depth 8) still loads."""
    from mainframe_rag.eval.quality import write_summary

    summary = summarize_l4([_run(pool_depth=16), _run(pool_depth=16)])
    assert summary["pool_depth"] == 16
    assert "pool_depth" not in summary["metrics"]
    # Repeats that disagree, or a run without the record, give no single depth.
    assert summarize_l4([_run(pool_depth=16), _run(pool_depth=12)])["pool_depth"] is None
    assert summarize_l4([_run(), _run(pool_depth=16)])["pool_depth"] is None

    class _S:
        qdrant_collection = "real_manuals"
        embed_mode = "vllm"
        llm_model_reasoning = "E4B"

    ref_path = tmp_path / "ref.json"
    recorded = save_thresholds(ref_path, summary, _S(), repeats=2)
    assert recorded["_meta"]["pool_depth"] == 16
    assert "pool_depth" not in recorded["metrics"]
    assert load_thresholds(ref_path)["_meta"]["pool_depth"] == 16

    old_path = tmp_path / "old.json"
    old_path.write_text(json.dumps(_thresholds()))
    old = load_thresholds(old_path)
    out = tmp_path / "summary.md"
    write_summary(out, summary, "pass", [], old, tmp_path / "queue.json", 0)
    assert ("- citation pool depth: 16 (reference: not recorded; older records used 8)"
            in out.read_text().splitlines())
    write_summary(out, summary, "pass", [], recorded, tmp_path / "queue.json", 0)
    assert "- citation pool depth: 16 (reference: 16)" in out.read_text().splitlines()


def test_l4_reports_record_the_judge_evidence_rule(tmp_path: Path):
    """Report-only like the pool depth: one rule for every repeat or none, recorded in a new
    reference's _meta; a reference without it is named as the older 6,000-character cut."""
    from mainframe_rag.eval.quality import write_summary

    rule = {"version": "2", "sha256": "ab" * 32}
    summary = summarize_l4([_run(judge_evidence_rule=rule), _run(judge_evidence_rule=rule)])
    assert summary["judge_evidence_rule"] == rule
    assert summarize_l4([_run(judge_evidence_rule=rule), _run()])["judge_evidence_rule"] is None

    class _S:
        qdrant_collection = "real_manuals"
        embed_mode = "vllm"
        llm_model_reasoning = "E4B"

    recorded = save_thresholds(tmp_path / "ref.json", summary, _S(), repeats=2)
    assert recorded["_meta"]["judge_evidence_rule"] == rule
    assert "judge_evidence_rule" not in recorded["metrics"]
    assert load_thresholds(tmp_path / "ref.json")["_meta"]["judge_evidence_rule"] == rule

    old_path = tmp_path / "old.json"
    old_path.write_text(json.dumps(_thresholds()))
    out = tmp_path / "summary.md"
    write_summary(out, summary, "pass", [], load_thresholds(old_path), tmp_path / "queue.json", 0)
    assert ("- judge evidence rule: 2 (abababababab) (reference: not recorded; older records cut "
            "the evidence at 6,000 characters)") in out.read_text().splitlines()
    write_summary(out, summary, "pass", [], recorded, tmp_path / "queue.json", 0)
    assert ("- judge evidence rule: 2 (abababababab) (reference: 2 (abababababab))"
            in out.read_text().splitlines())


@pytest.mark.parametrize("entailed", [0.7, 0.2], ids=["rates-in-band", "rates-out-of-band"])
def test_l4_does_not_compare_faithfulness_judged_under_another_evidence_rule(tmp_path: Path, entailed):
    """A run judged under the new evidence rule against a reference with no recorded rule (the
    old 6,000-character prefix): faithfulness is not compared, so those rates can neither pass
    nor fail the gate; the other metrics gate as before and the verdict holds, never passes."""
    from mainframe_rag.eval.quality import write_summary

    rule = {"version": "2", "sha256": "ab" * 32}
    faith = {"judge_errors": 0, "entailed": entailed, "neutral": 0.1, "contradiction": 0.1}
    summary = summarize_l4([_run(judge_evidence_rule=rule, faithfulness=faith)] * 2)
    reason = ("faithfulness not compared: the run judged under evidence rule 2 (abababababab), "
              "the reference under rule 1 (not recorded; the first 6,000 characters); record a "
              "reference under the run's rule to compare")
    assert gate_l4(summary, _thresholds()) == ("hold", [reason], [])
    out = tmp_path / "summary.md"
    write_summary(out, summary, "hold", [reason], _thresholds(), tmp_path / "queue.json", 0)
    lines = out.read_text().splitlines()
    assert "| faithfulness.entailed | min | 0.7000 | " + f"{entailed:.4f} | not comparable |" in lines
    # Another metric outside its band still fails, with the comparison named as not made.
    worse = summarize_l4([_run(judge_evidence_rule=rule, faithfulness=faith, grounded_rate=0.1)] * 2)
    verdict, reasons, _ = gate_l4(worse, _thresholds())
    assert verdict == "fail" and reasons[-1] == reason


def test_l4_compares_faithfulness_under_the_same_evidence_rule():
    rule = {"version": "2", "sha256": "ab" * 32}
    low = {"judge_errors": 0, "entailed": 0.2, "neutral": 0.1, "contradiction": 0.1}
    summary = summarize_l4([_run(judge_evidence_rule=rule, faithfulness=low)] * 2)
    verdict, reasons, _ = gate_l4(summary, _thresholds(meta={"judge_evidence_rule": rule}))
    assert verdict == "fail" and reasons[0].startswith("faithfulness.entailed 0.2000 outside")
    assert gate_l4(summarize_l4([_run(judge_evidence_rule=rule)] * 2),
                   _thresholds(meta={"judge_evidence_rule": rule}))[0] == "pass"


def test_record_blockers_allow_structural_debt():
    # Product structural fails are a finding, not broken measurement —
    # they gate every run on their own and must not block recording.
    assert record_blockers(summarize_l4([_run(structural_fails=3), _run()])) == []


@pytest.mark.parametrize(("broken", "needle"), [
    ({"errors": 1}, "request error"),
    ({"faithfulness": {"judge_errors": 1, "entailed": 0.5, "neutral": 0.5, "contradiction": 0.0}},
     "judge infra"),
    ({"syntax_compliance": None}, "uncomputed"),
])
def test_record_blockers_reject_broken_measurement(broken, needle):
    blockers = record_blockers(summarize_l4([_run(**broken), _run()]))
    assert any(needle in b for b in blockers), blockers


def _row(rid, **over):
    row = {
        "id": rid,
        "query": f"q-{rid}",
        "query_class": "message_id",
        "expected_behavior": "answer",
        "verdict": "pass",
        "failures": [],
        "judge_label": "entailed",
        "relevance_label": "relevant",
        "truncated": False,
        "citations": ["[1] c"],
        "citation_precision": 1.0,
        "citation_recall": 1.0,
    }
    row.update(over)
    return row


def test_review_queue_selects_weak_rows_only():
    clean = _row("A")
    neutral = _row("B", judge_label="neutral")
    partial = _row("C", relevance_label="partial")
    truncated = _row("D", truncated=True)
    failed = _row("E", verdict="fail", failures=["syntax pattern missed"])
    queue = build_review_queue([{"rows": [clean, neutral, partial, truncated, failed], "metrics": {}}])
    assert [r["id"] for r in queue] == ["B", "C", "D", "E"]
    assert queue[0]["faithfulness"] == ["neutral"]
    assert queue[1]["relevance"] == ["partial"]
    assert queue[3]["failures"] == ["run 1: syntax pattern missed"]


def test_main_exit_2_when_reference_missing(tmp_path: Path, monkeypatch, capfd):
    from scripts.harness_l4 import main as l4_main

    from mainframe_rag import config
    from mainframe_rag.config import Settings

    monkeypatch.delenv("VENUE", raising=False)
    monkeypatch.setattr(
        config, "load_settings",
        lambda: Settings(embed_mode="hash", qdrant_collection="test-corpus", _env_file=None),
    )
    rc = l4_main(["--thresholds", str(tmp_path / "nope.json")])
    assert rc == 2
    assert "no L4 reference" in capfd.readouterr().err


def test_l4_repeats_preserve_sample_and_judge_legs(monkeypatch):
    from scripts import harness_l4

    entries = [{"id": "original-fixture"}]
    calls = []

    def measure(actual_entries, max_queries, **kwargs):
        assert actual_entries is entries
        calls.append((max_queries, kwargs))
        return [{"repeat": len(calls)}], {"queries": 1}

    monkeypatch.setattr(harness_l4, "run_l2", measure)
    result = harness_l4.run_l4(entries, 7, 3)
    assert calls == [(7, {"judge_enabled": True, "relevance_enabled": True})] * 3
    assert result == [{"rows": [{"repeat": n}], "metrics": {"queries": 1}} for n in (1, 2, 3)]


def test_l4_judge_reads_a_cited_neighbour_that_expansion_added(monkeypatch):
    """On shipped defaults (expansion on) each repeat grounds a neighbour by provenance."""
    from scripts import harness_l4

    from tests.test_harness_l2 import (
        _NEIGHBOUR_CITE,
        _PARENT_CITE,
        _answer_fields,
        _entry,
        _excerpt,
        _hit,
        _response_hit,
        _stub_l2_stack,
    )

    pool = [_hit(_PARENT_CITE, "SA23-1380-70", "STEP1 open the panel.")]
    hits = [_response_hit("c1", _PARENT_CITE, "SA23-1380-70", "STEP1 open the panel."),
            _response_hit("c2", _NEIGHBOUR_CITE, "SA23-1380-70", "STEP2 verify the status.", parent="c1")]
    supplied = [_excerpt(1, _PARENT_CITE, "SA23-1380-70", "STEP1 open the panel."),
                _excerpt(2, _NEIGHBOUR_CITE, "SA23-1380-70", "STEP2 verify the status.")]
    prompts, requests, _ = _stub_l2_stack(
        monkeypatch, pool, _answer_fields([_PARENT_CITE, _NEIGHBOUR_CITE], supplied, hits),
        expand_enabled=True)
    runs = harness_l4.run_l4([_entry("EXP-1", gold=["SA23-1380-70"])], None, 2)
    assert requests == [{"query": "q", "temperature": None, "stream": True}] * 2
    prompt = ("EXCERPTS:\nSTEP1 open the panel.\n\n---\n\nSTEP2 verify the status.\n\n"
              "ANSWER:\nOpen the panel, then verify the status.")
    assert prompts == [prompt, prompt]
    for run in runs:
        [row] = run["rows"]
        assert row["verdict"] == "pass", row["failures"]
        assert row["expansion_citations"] == [_NEIGHBOUR_CITE]
        assert (row["judge_label"], row["relevance_label"]) == ("entailed", "relevant")
        assert run["metrics"]["structural_fails"] == 0 and run["metrics"]["unmapped_citations"] == 0
        assert run["metrics"]["pool_depth"] == 16  # the stub settings' answer_hit_limit
    assert summarize_l4(runs)["pool_depth"] == 16


def test_classify_max_direction_has_a_borderline_band_before_fail():
    """A lower-is-better metric slightly over its reference is borderline (a
    reviewer's call), clearly over is fail, at or under is pass."""
    from mainframe_rag.eval.quality import classify

    assert classify(0.10, 0.10, 0.05, "max") == "pass"
    assert classify(0.13, 0.10, 0.05, "max") == "borderline"
    assert classify(0.20, 0.10, 0.05, "max") == "fail"
