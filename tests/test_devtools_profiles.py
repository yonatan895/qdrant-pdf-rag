"""The standing profiles under tests/devtools: the ingest stage mapping and wall-clock account,
and the answer's outbound calls. Each outcome is checked on synthetic profiles or a tiny run (two
one-page documents; one answer request)."""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
import time
import types

import pytest

from tests.conftest import _HermeticAsyncQdrant
from tests.devtools import profile_answer, profile_ingest
from tests.helpers_logging import restored_logging


def _module(monkeypatch, tmp_path, name: str, source: str) -> types.ModuleType:
    """A module loaded from a file of its own, registered in sys.modules for the test only."""
    path = tmp_path / f"{name.replace('.', '_')}.py"
    path.write_text(source)
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setitem(sys.modules, name, module)
    return module


def _probe_package(monkeypatch, tmp_path) -> types.ModuleType:
    """A package whose make_chunks now lives in another file and is imported by a second
    module, as a product function is after a move."""
    home = _module(monkeypatch, tmp_path, "devtools_probe",
                   "import time\n\n\ndef make_chunks(seconds):\n    time.sleep(seconds)\n")
    user = types.ModuleType("devtools_probe.user")
    user.make_chunks = home.make_chunks  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "devtools_probe.user", user)
    return user


def test_a_moved_function_stays_in_its_row_and_a_gone_name_is_stale(monkeypatch, tmp_path):
    user = _probe_package(monkeypatch, tmp_path)
    mapping = (("chunk", "devtools_probe", "make_chunks"),
               ("parse", "devtools_probe", "parse_renamed_away"))
    frames, restore = profile_ingest._install_frames(mapping=mapping)
    try:
        user.make_chunks(0.02)  # called through the importing module, not the defining one
    finally:
        restore()
    assert frames.calls == {"devtools_probe.make_chunks": 1}
    assert frames.seconds["chunk"] >= 0.02
    gone = profile_ingest.unresolved(mapping)
    check = profile_ingest.stale_mapping(mapping, gone, {"timers": frames.calls})
    assert check["stale"] == ["devtools_probe.parse_renamed_away (no such name)"]


def test_an_unmapped_hot_function_is_named_with_its_caller():
    loader = ("/x/run_ingest.py", 842, "_load_worker_settings")
    sleep = ("~", 0, "<built-in method time.sleep>")
    small = ("~", 0, "<built-in method builtins.len>")
    stats_by_row = {"worker other": {
        sleep: (10, 10, 0.30, 0.30, {loader: (10, 10, 0.30, 0.30)}),
        small: (5, 5, 0.001, 0.001, {loader: (5, 5, 0.001, 0.001)}),
    }}
    unmapped = profile_ingest.unmapped_functions(stats_by_row, total_s=2.0)
    assert [(u["function"], u["called_from"]) for u in unmapped] == [
        ("~:0:<built-in method time.sleep>", "/x/run_ingest.py:842:_load_worker_settings")]


def test_a_one_time_load_is_never_ranked_as_a_local_cost():
    """cProfile inflates the BM25 first use many times over; ranking follows the timers rows."""
    genexpr = ("/x/fastembed/common/utils.py", 91, "<genexpr>")
    textpage = ("~", 0, "<built-in method pymupdf._extra.page_get_textpage>")
    tokenize = ("/x/fastembed/sparse/bm25.py", 200, "_stem")
    recv = ("~", 0, "<method 'recv_into' of '_socket.socket' objects>")

    def entry(tt: float) -> tuple:
        return (1, 1, tt, tt, {})

    stats_by_row = {"first use: BM25 model load": {genexpr: entry(1.30)},
                    "parse": {textpage: entry(1.10)}, "sparse vectors": {tokenize: entry(0.20)},
                    "waiting on the gateway": {recv: entry(2.0)}}
    timers = {"parse": 1.0, "sparse vectors": 0.30, "first use: BM25 model load": 0.29,
              "waiting on the gateway": 2.0}
    ranked = profile_ingest.functions_by_row(stats_by_row, timers)
    top = profile_ingest.top_local_functions(ranked)
    assert [(t["row"], t["function"]) for t in top] == [
        ("parse", "~:0:<built-in method pymupdf._extra.page_get_textpage>"),
        ("sparse vectors", "/x/fastembed/sparse/bm25.py:200:_stem")]


def test_a_function_is_named_in_the_row_that_called_it(monkeypatch, tmp_path):
    """Each row's profile runs only while it is the innermost frame: a helper both rows could
    reach is named only in the row that called it."""
    home = _module(monkeypatch, tmp_path, "devtools_rows", (
        "import time\n\n\ndef burn(seconds):\n    end = time.perf_counter() + seconds\n"
        "    while time.perf_counter() < end:\n        pass\n\n\n"
        "def inner():\n    burn(0.02)\n\n\ndef outer():\n    inner()\n"))
    mapping = (("parse", "devtools_rows", "outer"), ("chunk", "devtools_rows", "inner"))
    frames, restore = profile_ingest._install_frames(profiles=True, mapping=mapping)
    try:
        home.outer()
    finally:
        restore()
    named = {stage: {key[2] for key in _stats(prof)} for stage, prof in frames.profiles.items()}
    assert "burn" in named["chunk"] and "burn" not in named["parse"]
    assert frames.seconds["chunk"] >= 0.02 > frames.seconds["parse"]


def _stats(prof) -> dict:
    import pstats

    return pstats.Stats(prof).stats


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


PARENT_SLEEP_S = 0.25


@pytest.fixture(scope="module")
def ingest_report(tmp_path_factory):
    """Two one-page documents through the real ingest control path, parsing in a thread (a
    spawned pool and its imports would cost seconds); the stage frames are the same. The
    parent's run summary is planted with a sleep no stage times."""
    from mainframe_rag.ingest import embed, run_ingest

    out = tmp_path_factory.mktemp("profile-ingest")
    args = argparse.Namespace(out=out / "run", docs=2, pages=1, workers=1, gateway_delay_ms=0.0,
                              dense_dim=64, seed=0, bm25_cache=str(out))
    original_summary = run_ingest._log_summary

    def slow_summary(*a, **k):
        time.sleep(PARENT_SLEEP_S)
        return original_summary(*a, **k)

    with restored_logging(), pytest.MonkeyPatch.context() as mp:
        mp.setattr(embed, "_bm25_model", lambda name, cache: _StubBM25())
        mp.setattr(run_ingest, "_log_summary", slow_summary)
        report = profile_ingest.profile(args, parse_in_threads=True, passes=("plain", "timers"))
    return report, (out / "run" / "report.json").read_text()


def test_a_parent_sleep_lands_in_the_wall_account(ingest_report):
    report, _text = ingest_report
    for result in report["passes"].values():
        account = result["parent_wall_account"]
        rows = {r["row"]: r["seconds"] for r in account["rows"]}
        assert sum(rows.values()) == pytest.approx(account["wall_s"], abs=0.002)
        assert rows["in no row"] >= PARENT_SLEEP_S


def test_ingest_report_tables_every_stage_of_a_complete_run(ingest_report):
    report, _text = ingest_report
    plain, timers = report["passes"]["plain"], report["passes"]["timers"]
    assert plain["statuses"] == ["upserted"] and plain["points_stored"] == plain["chunks"] > 0
    assert plain["gateway"]["embed_inputs"] == plain["chunks"]
    rows = timers["stage_table"]["rows"]
    assert [row["stage"] for row in rows] == list(profile_ingest.TABLE_ROWS)
    assert sum(row["share"] for row in rows) == pytest.approx(1.0, abs=0.01)
    by_stage = {row["stage"]: row["seconds"] for row in rows}
    assert by_stage["parse"] > 0 and by_stage["waiting on the gateway"] > 0
    assert report["mapping_check"]["stale"] == []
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
    with restored_logging(), pytest.MonkeyPatch.context() as mp:
        mp.setattr("qdrant_client.AsyncQdrantClient", _HermeticAsyncQdrant)
        report = profile_answer.profile(argparse.Namespace(
            out=out, route="/v1/answer", prior_turns=None, excerpts=None, gateway_delay_ms=0.0,
            delay=[("model.answer", 100.0)], count_stuck=4, rerank=False, chunk_chars=600,
            seed=0, sweep=False))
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
