"""The standing profiles under tests/devtools: the ingest stage table and the answer's outbound
calls. Each outcome is checked on a tiny run (two one-page documents; one answer request)."""

from __future__ import annotations

import argparse
import json

import pytest

from tests.devtools import profile_answer, profile_ingest


def _key(path: str, name: str) -> tuple[str, int, str]:
    return (path, 1, name)


def test_stage_rows_count_each_second_once_and_take_nested_stages_out():
    """A row is the time entered into its roots from outside them, less the rows inside it."""
    src = "/x/src/mainframe_rag/ingest/"
    parse_one = _key(src + "run_ingest.py", "_parse_one")
    parse = _key(src + "run_ingest.py", "parse_walked")
    chunk = _key(src + "chunk.py", "make_chunks")
    classify = _key(src + "classify.py", "classify")
    table = _key(src + "classify.py", "is_table_block")
    batch = _key(src + "embed.py", "embed_batch")
    dense = _key(src + "embed.py", "dense")
    post = _key("/x/site-packages/httpcore/_sync/http11.py", "_receive_event")
    recv = ("~", 0, "<method 'recv_into' of '_socket.socket' objects>")
    sparse = _key(src + "embed.py", "sparse")
    load = _key(src + "embed.py", "_bm25_model")

    def entry(cum: float, **callers: tuple) -> tuple:
        return (1, 1, 0.0, cum, dict(callers.values()) if callers else {})

    stats = {
        parse_one: entry(2.0),
        parse: entry(0.5, a=(parse_one, (1, 1, 0.0, 0.5))),
        chunk: entry(1.0, a=(parse_one, (1, 1, 0.0, 1.0))),
        # classify enters from the chunker (0.3 s) and calls is_table_block (0.1 s of it), which
        # the chunker also calls directly (0.05 s): 0.35 s in all, the inner call counted once.
        classify: entry(0.3, a=(chunk, (1, 1, 0.0, 0.3))),
        table: entry(0.15, a=(classify, (1, 1, 0.0, 0.1)), b=(chunk, (1, 1, 0.0, 0.05))),
        batch: entry(0.4, a=(parse_one, (1, 1, 0.0, 0.4))),
        dense: entry(0.3, a=(batch, (1, 1, 0.0, 0.3))),
        post: entry(0.25, a=(dense, (1, 1, 0.0, 0.25))),
        recv: entry(0.2, a=(post, (1, 1, 0.0, 0.2))),
        sparse: entry(0.06, a=(batch, (1, 1, 0.0, 0.06))),
        load: entry(0.01, a=(sparse, (1, 1, 0.0, 0.01))),
    }
    rows = profile_ingest.exclusive_rows(stats)
    expected = {
        "parse": 0.5, "classify": 0.35, "chunk": 0.65, "waiting on the gateway": 0.2,
        "dense request client work": 0.1, "sparse vectors": 0.05,
        "first use: BM25 model load": 0.01, "embed text and batch prep": 0.04,
        "worker other": 0.1,
    }
    assert {row: round(seconds, 6) for row, seconds in rows.items()} == expected
    assert round(sum(rows.values()), 6) == 2.0  # the worker's document time, each second once


class _StubBM25:
    """Stands in for the pinned BM25 weights, which the unit lane does not carry."""

    class _Vector:
        def __init__(self, values: list) -> None:
            self._values = values

        def tolist(self) -> list:
            return list(self._values)

    def embed(self, texts):
        for _ in texts:
            yield type("Doc", (), {"indices": self._Vector([1]), "values": self._Vector([1.0])})()


@pytest.fixture(scope="module")
def ingest_report(tmp_path_factory):
    """Two one-page documents through the real ingest control path, parsing in a thread (a
    spawned pool and its imports would cost seconds); the stage frames are the same."""
    from mainframe_rag.ingest import embed

    out = tmp_path_factory.mktemp("profile-ingest")
    args = argparse.Namespace(out=out / "run", docs=2, pages=1, workers=1, gateway_delay_ms=0.0,
                              dense_dim=64, seed=0, bm25_cache=str(out))
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(embed, "_bm25_model", lambda name, cache: _StubBM25())
        report = profile_ingest.profile(args, parse_in_threads=True, passes=("plain", "timers"))
    return report, (out / "run" / "report.json").read_text()


def test_ingest_report_tables_every_stage_of_a_complete_run(ingest_report):
    report, _text = ingest_report
    plain, timers = report["passes"]["plain"], report["passes"]["timers"]
    assert plain["statuses"] == ["upserted"] and plain["points_stored"] == plain["chunks"] > 0
    assert plain["gateway"]["embed_inputs"] == plain["chunks"]
    rows = timers["stage_table"]["rows"]
    assert [row["stage"] for row in rows] == list(profile_ingest.TABLE_ROWS)
    assert all(row["seconds"] >= 0 for row in rows)
    assert sum(row["share"] for row in rows) == pytest.approx(1.0, abs=0.01)
    by_stage = {row["stage"]: row["seconds"] for row in rows}
    assert by_stage["parse"] > 0 and by_stage["waiting on the gateway"] > 0
    assert report["summary"]["pages_per_s"] > 0
    assert set(report["limits"]) == set(profile_ingest.LIMITS)


def test_ingest_report_carries_no_document_text(ingest_report):
    _report, text = ingest_report
    assert json.loads(text)["corpus_digest"]
    for word in ("thistle", "orchard", "lantern", "Invented Controller Reference"):
        assert word not in text


@pytest.fixture(scope="module")
def answer_row(tmp_path_factory):
    """One /v1/answer request whose first four token counts answer the whole window (so the
    prompt is counted five times) and whose answer call waits 100 ms."""
    out = tmp_path_factory.mktemp("profile-answer")
    report = profile_answer.profile(argparse.Namespace(
        out=out, route="/v1/answer", prior_turns=None, excerpts=None, gateway_delay_ms=0.0,
        delay=[("model.answer", 100.0)], count_stuck=4, rerank=False, chunk_chars=600, seed=0,
        sweep=False))
    return report["rows"][0]["plain"]


def test_answer_report_counts_each_outbound_call_by_kind(answer_row):
    assert answer_row["status"] == 200
    assert set(answer_row["outbound_calls"]) == set(profile_answer.KINDS)
    assert answer_row["outbound_calls"]["token-count"] == 5
    assert answer_row["outbound_calls"]["embed"] >= 1
    assert answer_row["outbound_calls"]["qdrant"] >= 1


def test_answer_model_wait_is_in_llm_ms_not_in_unattributed_ms(answer_row):
    assert answer_row["log_line"]["llm_ms"] >= 100
    assert answer_row["unattributed_ms"] < 100
