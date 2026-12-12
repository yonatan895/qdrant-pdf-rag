"""Ingest orchestrator tests on synthetic fixtures: no live Qdrant or embedding service."""

import json
import os
import re
from pathlib import Path
from typing import ClassVar

import pytest

from mainframe_rag.ingest.ibm_pdf import sha256_file
from mainframe_rag.ingest.run_ingest import main
from tests.helpers_builder import staging_builder  # noqa: F401 — fixture
from tests.helpers_ingest_local import PointStore, filter_doc_id
from tests.helpers_ingest_local import (
    filter_doc_id as _filter_doc_id,  # noqa: F401 — sibling suites read it here
)

# Every real run publishes: run the builder against a fixed collection (tests/helpers_builder.py).
pytestmark = pytest.mark.usefixtures("staging_builder")


def test_dry_run_ingest(tmp_path, synthetic_pdf, capsys):
    progress = tmp_path / "inventory.jsonl"
    args = ["--src", str(synthetic_pdf.parent), "--progress", str(progress),
            "--workers", "1", "--dry-run"]
    assert main(args) == 0
    records = [json.loads(l) for l in progress.read_text().splitlines() if l.strip()]
    assert len(records) == 1
    rec = records[0]
    assert rec["doc_id"] == "SA22-0000-00"
    assert rec["pages"] == 8
    assert rec["chunks"] > 0
    assert rec["status"] == "dry"
    # Same sha256 -> skipped (ok). One capsys read at the end: the StreamHandler binds
    # stderr at creation.
    assert main(args) == 0
    assert len(progress.read_text().splitlines()) == 1
    done = [l for l in _stderr_json(capsys) if l.get("action") == "done"]
    assert len(done) == 2
    for summary in done:
        assert summary["files_ok"] == 1
        assert summary["files_failed"] == 0
        assert summary["chunks_upserted"] == 0
        assert summary["elapsed_ms"] >= 0


def _blank_pdf(path: Path) -> Path:
    import pymupdf

    with pymupdf.open() as doc:
        doc.new_page()
        doc.save(path)
    return path


@pytest.mark.parametrize("dry", [True, False], ids=["dry", "real"])
def test_zero_chunk_document_fails_identically_in_dry_and_real_runs(tmp_path, monkeypatch, dry):
    from mainframe_rag.ingest import run_ingest

    corpus = tmp_path / "corpus"
    corpus.mkdir()
    _blank_pdf(corpus / "scan.pdf")
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: _FakeQdrant())
    monkeypatch.setenv("EMBED_MODE", "hash")
    monkeypatch.delenv("DENSE_DIM", raising=False)
    progress = tmp_path / "inventory.jsonl"
    args = ["--src", str(corpus), "--progress", str(progress), "--workers", "1"]
    assert main([*args, "--dry-run"] if dry else args) == 1
    rec = json.loads(progress.read_text().splitlines()[0])
    assert (rec["status"], rec["error_type"]) == ("empty", "EmptyDocument")
    assert rec["error"] == "document produced zero chunks; nothing published"


def test_worker_qdrant_client_is_built_once_from_ingest_settings(monkeypatch):
    import httpx2
    import qdrant_client

    from mainframe_rag.config import Settings
    from mainframe_rag.ingest import run_ingest

    built = []
    monkeypatch.setattr(qdrant_client, "QdrantClient", lambda **kw: built.append(kw) or object())
    monkeypatch.setattr(run_ingest, "_worker_qdrant", None)
    settings = Settings(_env_file=None, qdrant_url="http://writer:6333", qdrant_api_key="writer-key",
                        qdrant_ingest_timeout_s=42)
    first = run_ingest._get_qdrant(settings)
    assert run_ingest._get_qdrant(settings) is first
    # Idle connections expire before Qdrant closes them.
    limits = httpx2.Limits(max_connections=100, max_keepalive_connections=20, keepalive_expiry=2.0)
    assert built == [
        {"url": "http://writer:6333", "api_key": "writer-key", "timeout": 42, "limits": limits}
    ]


def test_resolve_workers_is_a_cap(tmp_path):
    from mainframe_rag.config import Settings
    from mainframe_rag.ingest.run_ingest import resolve_workers

    settings = Settings(_env_file=None)
    assert resolve_workers(None, settings) >= 1
    assert resolve_workers(0, settings) == 1
    assert resolve_workers(-5, settings) == 1
    assert resolve_workers(10_000, settings) <= 2 * (__import__("os").cpu_count() or 2)


def test_corrupt_pdf_writes_typed_error_record(tmp_path, synthetic_pdf, capsys):
    bad = tmp_path / "corrupt.pdf"
    bad.write_bytes(b"this is not a pdf at all")
    progress = tmp_path / "inventory.jsonl"
    rc = main(["--src", str(tmp_path), "--progress", str(progress),
               "--workers", "1", "--dry-run"])
    assert rc == 1
    records = [json.loads(l) for l in progress.read_text().splitlines() if l.strip()]
    err = [r for r in records if r["status"] == "error"]
    assert err and err[0]["path"] == str(bad)
    assert err[0]["error_type"]
    done = [l for l in _stderr_json(capsys) if l.get("action") == "done"]
    assert len(done) == 1
    assert done[0]["files_failed"] == 1


def _crash_corpus(tmp_path, monkeypatch, crash_stems):
    from scripts.make_synthetic_pdf import build

    from mainframe_rag.ingest import run_ingest
    from tests.helpers_ingest_crash_worker import CRASH_PARSE_STEMS_ENV, crashing_parse_one

    corpus = tmp_path / "corpus"
    stems = [f"SA22-70{n}0-00" for n in range(4)]
    for n, stem in enumerate(stems):
        build(corpus / f"{stem}.pdf", doc_id=stem, title=f"Synthetic Reference {n}",
              message_id=f"IEA{n}00I")
    monkeypatch.setattr(run_ingest, "_parse_one", crashing_parse_one)
    monkeypatch.setenv(CRASH_PARSE_STEMS_ENV, ",".join(crash_stems))
    return corpus, {stem: str(corpus / f"{stem}.pdf") for stem in stems}


def test_crashed_parse_worker_is_quarantined_and_the_run_continues(tmp_path, monkeypatch, capsys):
    """A dying worker fails every in-flight parse: the run re-parses each pending file once and
    records only the file that kills a worker on its own."""
    corpus, paths = _crash_corpus(tmp_path, monkeypatch, ["SA22-7000-00"])
    progress = tmp_path / "inventory.jsonl"
    rc = main(["--src", str(corpus), "--progress", str(progress), "--workers", "1", "--dry-run"])
    assert rc == 1
    records = [json.loads(l) for l in progress.read_text().splitlines() if l.strip()]
    by_path = {r["path"]: r for r in records}
    assert len(records) == len(by_path) == 4, records
    crashed = by_path[paths["SA22-7000-00"]]
    assert (crashed["status"], crashed["error_type"]) == ("error", "BrokenProcessPool")
    assert [by_path[paths[s]]["status"] for s in ("SA22-7010-00", "SA22-7020-00", "SA22-7030-00")] == [
        "dry", "dry", "dry"]
    done = [l for l in _stderr_json(capsys) if l.get("action") == "done"]
    assert len(done) == 1 and done[0]["files_failed"] == 1


def test_crashed_parse_worker_blocks_publication_and_the_next_run_publishes(
    tmp_path, monkeypatch
):
    from mainframe_rag.ingest import run_ingest
    from tests.helpers_ingest_crash_worker import CRASH_PARSE_STEMS_ENV

    corpus, paths = _crash_corpus(tmp_path, monkeypatch, ["SA22-7010-00"])
    fake = _FakeQdrant()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    monkeypatch.setenv("EMBED_MODE", "hash")
    monkeypatch.delenv("DENSE_DIM", raising=False)
    progress = tmp_path / "inventory.jsonl"
    assert main(_migration_args(corpus, progress)) == 1
    records = [json.loads(l) for l in progress.read_text().splitlines() if l.strip()]
    assert {r["path"]: r["status"] for r in records} == {
        paths["SA22-7000-00"]: "upserted",
        paths["SA22-7010-00"]: "error",
        paths["SA22-7020-00"]: "upserted",
        paths["SA22-7030-00"]: "upserted",
    }
    stored = {(p.payload or {}).get("doc_id") for pts in fake._points.values() for p in pts}
    assert "SA22-7010-00" not in stored
    assert {"SA22-7000-00", "SA22-7020-00", "SA22-7030-00"} <= stored

    monkeypatch.delenv(CRASH_PARSE_STEMS_ENV)
    assert main(_migration_args(corpus, progress, "--reingest")) == 0
    stored = {(p.payload or {}).get("doc_id") for pts in fake._points.values() for p in pts}
    assert "SA22-7010-00" in stored


@pytest.mark.parametrize(
    ("workers", "recorded"),
    [
        (1, 2),  # window 2 -> the floor of 3 crashes in a row
        (2, 3),  # window 4 -> 4 crashes in a row
    ],
)
def test_parse_workers_that_keep_dying_abort_the_run_unpublished(
    tmp_path, monkeypatch, workers, recorded
):
    """Pools that keep dying are not bad files: stop after max(3, window) crashes in a row; the
    crash that reaches the bound raises before it is recorded."""
    corpus, _ = _crash_corpus(
        tmp_path, monkeypatch, ["SA22-7000-00", "SA22-7010-00", "SA22-7020-00", "SA22-7030-00"])
    progress = tmp_path / "inventory.jsonl"
    with pytest.raises(RuntimeError, match="parse workers keep dying"):
        main(["--src", str(corpus), "--progress", str(progress), "--workers", str(workers),
              "--dry-run"])
    records = [json.loads(l) for l in progress.read_text().splitlines() if l.strip()]
    assert len(records) == recorded, records
    assert all(r["status"] == "error" for r in records)


def test_worker_found_dead_at_submit_requeues_and_the_next_run_converges(tmp_path, monkeypatch):
    """A worker that dies before the parent's next submit makes that submit raise
    BrokenProcessPool. The file being submitted never reached a worker, so it waits and is not a
    suspect. Submit 2 finds the first file's parse in flight: that file is re-parsed alone (submit
    3). Submit 4 finds the isolation pool's idle worker dead with nothing in flight: the pool is
    rebuilt at once. Every file publishes and the next ordinary run re-parses nothing."""
    from mainframe_rag.ingest import run_ingest
    from tests.helpers_ingest_crash_worker import worker_killed_before_submit

    corpus, paths = _crash_corpus(tmp_path, monkeypatch, [])
    failures: list[int] = []
    monkeypatch.setattr(run_ingest, "ProcessPoolExecutor", worker_killed_before_submit({2, 4}, failures))
    fake = _FakeQdrant()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    monkeypatch.setenv("EMBED_MODE", "hash")
    monkeypatch.delenv("DENSE_DIM", raising=False)
    progress = tmp_path / "inventory.jsonl"
    assert main(_migration_args(corpus, progress)) == 0
    assert failures == [2, 4]
    records = [json.loads(l) for l in progress.read_text().splitlines() if l.strip()]
    assert sorted((r["path"], r["status"]) for r in records) == sorted(
        (path, "upserted") for path in paths.values())
    stored = {(p.payload or {}).get("doc_id") for pts in fake._points.values() for p in pts}
    assert set(paths) <= stored

    ledger = progress.read_text()
    points = {name: sorted(str(p.id) for p in pts) for name, pts in fake._points.items()}
    failures.clear()
    assert main(_migration_args(corpus, progress)) == 0
    assert failures == [], "the injected kills fire once"
    # Every file skips as committed: nothing re-parsed, re-recorded or rewritten.
    assert progress.read_text() == ledger
    assert {name: sorted(str(p.id) for p in pts) for name, pts in fake._points.items()} == points


@pytest.mark.parametrize("submit", ["natural", "after-settle"])
def test_crashes_separated_by_returned_parses_never_reach_the_bound(tmp_path, monkeypatch, submit):
    """after-settle: each submit waits for the pool's accepted parses, so a crash is usually found
    at the next submit rather than at its future; the outcome is the same either way."""
    from scripts.make_synthetic_pdf import build

    from mainframe_rag.ingest import run_ingest
    from tests.helpers_ingest_crash_worker import (
        CRASH_PARSE_STEMS_ENV,
        crashing_parse_one,
        settled_submit_pool,
    )

    if submit == "after-settle":
        monkeypatch.setattr(run_ingest, "ProcessPoolExecutor", settled_submit_pool())

    corpus = tmp_path / "corpus"
    stems = [f"SA22-70{n}0-00" for n in range(7)]
    for n, stem in enumerate(stems):
        build(corpus / f"{stem}.pdf", doc_id=stem, title=f"Synthetic Reference {n}",
              message_id=f"IEA{n}00I")
    bad = stems[1::2]  # three crashers, each with a good neighbour in its window
    assert len(bad) == run_ingest._MIN_PARSE_CRASH_LIMIT  # the limit at --workers 1
    monkeypatch.setattr(run_ingest, "_parse_one", crashing_parse_one)
    monkeypatch.setenv(CRASH_PARSE_STEMS_ENV, ",".join(bad))
    progress = tmp_path / "inventory.jsonl"
    assert main(["--src", str(corpus), "--progress", str(progress), "--workers", "1",
                 "--dry-run"]) == 1
    records = [json.loads(l) for l in progress.read_text().splitlines() if l.strip()]
    assert sorted((r["path"].rsplit("/", 1)[1][:-4], r["status"]) for r in records) == sorted(
        (s, "error" if s in bad else "dry") for s in stems)


def _served_embed_corpus(tmp_path, monkeypatch, crash_stems=(), fail_stems=()):
    """Synthetic manuals parsed by real spawn workers that embed through the vLLM-shaped
    embedder (tests/helpers_ingest_crash_worker.py), each document over more than one request."""
    from scripts.make_synthetic_pdf import build

    from mainframe_rag.ingest import run_ingest
    from tests.helpers_ingest_crash_worker import (
        CRASH_PARSE_STEMS_ENV,
        EMBED_FAIL_STEMS_ENV,
        served_embed_parse_one,
    )

    corpus = tmp_path / "corpus"
    stems = ["SA22-7000-00", "SA22-7010-00", *fail_stems]
    for n, stem in enumerate(stems):
        build(corpus / f"{stem}.pdf", doc_id=stem, title=f"Synthetic Reference {n}",
              message_id=f"IEA{n}00I")
    fake = _FakeQdrant()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    monkeypatch.setattr(run_ingest, "_parse_one", served_embed_parse_one)
    monkeypatch.setenv(CRASH_PARSE_STEMS_ENV, ",".join(crash_stems))
    monkeypatch.setenv(EMBED_FAIL_STEMS_ENV, ",".join(fail_stems))
    for name, value in {
        "EMBED_MODE": "vllm", "EMBED_BASE_URL": "http://embed.invalid/v1", "EMBED_MODEL": "m",
        "EMBED_MODEL_REVISION": "r", "DENSE_DIM": "256", "EMBED_REQUEST_MAX_INPUTS": "2",
        "EMBED_API_KEY": "KEY-CANARY-7f3c",
    }.items():
        monkeypatch.setenv(name, value)
    return corpus


# onnxruntime's native logger writes its own diagnostics straight to fd 2 when the library loads
# in a process (on some hosts a device-discovery warning), outside Python logging and in its own
# format: "<date> <time> [W:onnxruntime:...". Only such a line is not the ingest's to format.
_ONNXRUNTIME_NATIVE_LINE = re.compile(
    r"(?:\x1b\[[0-9;]*m)?\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d+ \[[A-Z]:onnxruntime:"
)


def _logged_lines(capfd) -> list[dict]:
    """Every line the run wrote to stderr (parent and spawn workers share fd 2), each one whole
    JSON object in the parent's compact form; no key or manual text in any of them. The one
    exception is a diagnostic onnxruntime's native logger wrote itself."""
    err = capfd.readouterr().err
    assert "KEY-CANARY-7f3c" not in err and "invented lookaside facility" not in err
    lines = [line for line in err.splitlines()
             if line.strip() and not _ONNXRUNTIME_NATIVE_LINE.match(line)]
    events = [json.loads(line) for line in lines]
    assert [json.dumps(e, separators=(",", ":")) for e in events] == lines
    return events


class _Captured:
    def __init__(self, err: str) -> None:
        self._err = err

    def readouterr(self):
        return type("Out", (), {"out": "", "err": self._err})()


def test_logged_lines_skip_only_the_native_onnxruntime_diagnostic():
    """The log reader passes over a line onnxruntime's native logger wrote (plain or coloured, as
    a hosted runner shows it) and still refuses any other line that is not the parent's JSON."""
    native = ('2026-01-02 03:04:05.062541999 [W:onnxruntime:Default, device_discovery.cc:146 '
              'GetPciBusId] Skipping pci_bus_id for PCI path at "/sys/devices/x" because it did '
              'not match expected pattern')
    event = '{"level":"INFO","logger":"embed","action":"embed_requests"}'
    for line in (native, "\x1b[0;93m" + native + "\x1b[m"):
        assert _logged_lines(_Captured(f"{line}\n{event}\n")) == [json.loads(event)]
    for stray in ("WARNING:embed:request failed", "[W:onnxruntime:Default] no timestamp",
                  "worker 3: " + native):
        with pytest.raises(json.JSONDecodeError):
            _logged_lines(_Captured(f"{stray}\n{event}\n"))


@pytest.mark.parametrize(("level", "summaries"), [("INFO", 2), ("WARNING", 0)])
def test_spawn_workers_log_in_the_parent_format_at_its_level(
    tmp_path, monkeypatch, capfd, level, summaries
):
    """A parse worker's lines reach the ingest output as the parent's do: one embedding summary
    per document embedded and one warning per failed request, envelope and level as the
    parent's lines, nothing doubled; no line per HTTP request."""
    corpus = _served_embed_corpus(tmp_path, monkeypatch, fail_stems=["SA22-7020-00"])
    progress = tmp_path / "inventory.jsonl"
    assert main(["--src", str(corpus), "--progress", str(progress), "--workers", "2",
                 "--log-level", level]) == 1
    events = _logged_lines(capfd)
    records = {json.loads(l)["path"].rsplit("/", 1)[1]: json.loads(l)
               for l in progress.read_text().splitlines() if l.strip()}
    assert records.pop("SA22-7020-00.pdf")["status"] == "error"
    records = list(records.values())
    assert [r["status"] for r in records] == ["upserted", "upserted"]

    [failed] = [e for e in events if e.get("action") == "embed_request"]
    assert (failed["result"], failed["status"], failed["level"], failed["logger"]) == (
        "error", 503, "WARNING", "embed")
    assert not [e for e in events if e["logger"] == "httpx2"]
    embedded = [e for e in events if e.get("action") == "embed_requests"]
    assert len(embedded) == summaries
    if summaries:
        assert sorted(e["inputs"] for e in embedded) == sorted(r["chunks"] for r in records)
        assert all(e["requests"] == -(-e["inputs"] // 2) for e in embedded)
        [done] = [e for e in events if e.get("action") == "done"]
        for event in [*embedded, failed, done]:
            assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d", event["ts"])
        assert {e["level"] for e in embedded} == {"INFO"}
        assert {e["logger"] for e in embedded} == {"embed"} and done["logger"] == "ingest"
    else:
        assert all(e["level"] in ("WARNING", "ERROR", "CRITICAL") for e in events)


def test_a_rebuilt_parse_pool_keeps_the_worker_logging(tmp_path, monkeypatch, capfd):
    """A worker of the pool rebuilt after a crash logs as the first pool's workers do."""
    corpus = _served_embed_corpus(tmp_path, monkeypatch, crash_stems=["SA22-7000-00"])
    progress = tmp_path / "inventory.jsonl"
    assert main(["--src", str(corpus), "--progress", str(progress), "--workers", "1"]) == 1
    events = _logged_lines(capfd)
    records = {json.loads(l)["path"].rsplit("/", 1)[1]: json.loads(l)
               for l in progress.read_text().splitlines() if l.strip()}
    assert records["SA22-7000-00.pdf"]["error_type"] == "BrokenProcessPool"
    survivor = records["SA22-7010-00.pdf"]
    assert survivor["status"] == "upserted"
    # One worker takes the crasher first, so the survivor's parse fails with the first pool and
    # is requeued: its embedding ran in a rebuilt pool.
    [requeued] = [i for i, e in enumerate(events)
                  if e.get("action") == "parse_requeued" and e["path"] == survivor["path"]]
    embedded = [(i, e) for i, e in enumerate(events) if e.get("action") == "embed_requests"]
    assert [e["inputs"] for _i, e in embedded] == [survivor["chunks"]]
    assert embedded[0][0] > requeued


def _session_processes(sid: int) -> dict[int, str]:
    """Live (non-zombie) processes in session `sid` -> state; reparented orphans keep the session,
    so this finds every descendant of a `start_new_session` child."""
    found = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text()
        except OSError:
            continue  # exited while scanning
        state, _ppid, _pgrp, session = stat.rsplit(")", 1)[1].split()[:4]
        if int(session) == sid and state != "Z":
            found[int(entry.name)] = state
    return found


def _wait_until(predicate, seconds: float, what: str) -> None:
    import time

    deadline = time.monotonic() + seconds
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out after {seconds}s waiting for {what}")
        time.sleep(0.05)


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="needs Linux /proc")
def test_sigterm_mid_run_stops_every_worker_and_the_next_run_completes(tmp_path):
    """The exit status stays death by SIGTERM and the ledger keeps exactly what was recorded."""
    import contextlib
    import signal
    import subprocess
    import sys

    from scripts.make_synthetic_pdf import build

    from tests.helpers_ingest_crash_worker import HANG_PARSE_DIR_ENV, HANG_PARSE_STEMS_ENV

    repo = Path(__file__).resolve().parents[1]
    corpus = tmp_path / "corpus"
    stems = [f"SA22-71{n}0-00" for n in range(4)]
    for n, stem in enumerate(stems):
        build(corpus / f"{stem}.pdf", doc_id=stem, title=f"Synthetic Reference {n}",
              message_id=f"IEA{n}10I")
    slow = set(stems[:2])  # two workers busy in a parse, the third idle
    markers = tmp_path / "parsing"
    markers.mkdir()
    progress = tmp_path / "inventory.jsonl"
    args = ["--src", str(corpus), "--progress", str(progress), "--workers", "3", "--dry-run"]
    env = {**os.environ, "PYTHONPATH": str(repo / "src"),
           HANG_PARSE_STEMS_ENV: ",".join(sorted(slow)), HANG_PARSE_DIR_ENV: str(markers)}

    def recorded() -> dict[str, str]:
        if not progress.exists():
            return {}
        rows = [json.loads(l) for l in progress.read_text().splitlines() if l.strip()]
        assert len(rows) == len({r["path"] for r in rows}), rows
        return {Path(r["path"]).stem: r["status"] for r in rows}

    log = tmp_path / "ingest.log"
    with log.open("w") as output:  # a file, not a PIPE: an orphan could hold it open
        process = subprocess.Popen(
            [sys.executable, "-m", "tests.helpers_ingest_crash_worker", "hang-parse", "--", *args],
            cwd=repo, env=env, stdout=output, stderr=subprocess.STDOUT, start_new_session=True,
        )
    try:
        _wait_until(lambda: len(list(markers.iterdir())) == len(slow)
                    and len(recorded()) == len(stems) - len(slow), 120,
                    "the fast documents recorded and the slow ones parsing")
        assert process.poll() is None, log.read_text()
        tree = set(_session_processes(process.pid)) - {process.pid}
        busy = {int(m.name.split(".")[0]) for m in markers.iterdir()}
        assert busy <= tree and len(tree) >= 4, (busy, tree)  # 3 workers + resource tracker
        ledger = progress.read_bytes()

        process.send_signal(signal.SIGTERM)
        assert process.wait(timeout=30) == -signal.SIGTERM, log.read_text()
        _wait_until(lambda: not _session_processes(process.pid), 15,
                    f"no process left in the ingest session ({_session_processes(process.pid)})")
        assert progress.read_bytes() == ledger
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=10)

    rerun = subprocess.run(
        [sys.executable, "-m", "mainframe_rag.ingest.run_ingest", *args],
        cwd=repo, env={**os.environ, "PYTHONPATH": str(repo / "src")},
        capture_output=True, text=True, timeout=300, check=False,
    )
    assert rerun.returncode == 0, rerun.stderr[-2000:]
    assert recorded() == dict.fromkeys(stems, "dry")


def test_sigterm_inside_a_spawn_stops_workers_only_after_it_returns(monkeypatch):
    """A child started inside pool.submit but not yet registered would escape the stop, so a
    SIGTERM there is held until submit returns, never dropped."""
    import signal

    from mainframe_rag.ingest import run_ingest

    guard = run_ingest._WorkersDieWithRun()
    spawned, stops = [], []
    monkeypatch.setattr(guard, "_stop", lambda: stops.append(len(spawned)))
    with guard.spawning():
        guard._handle(signal.SIGTERM, None)
        assert stops == []
        spawned.append("worker")
    assert stops == [1]
    guard._handle(signal.SIGTERM, None)  # outside a spawn: at once
    assert stops == [1, 1]


class _CrashSemanticsPool:
    """A listed stem simulates a worker crash: every pending future fails with BrokenProcessPool
    and the pool refuses later submits; a resubmitted suspect waits. `submissions`: (stem,
    is_resubmission, in-flight) per submit."""

    crash_stems: ClassVar[frozenset[str]] = frozenset()
    submissions: ClassVar[list[tuple[str, bool, list[tuple[str, bool]]]]] = []
    seen: ClassVar[set[str]] = set()

    def __init__(self, max_workers=None, mp_context=None, **_):
        import queue
        import threading

        self.lock = threading.Lock()
        self.queue: queue.Queue = queue.Queue()
        self.in_flight: list = []
        self.broken = False
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def submit(self, fn, task):
        from concurrent.futures import Future
        from concurrent.futures.process import BrokenProcessPool
        from pathlib import Path

        stem = Path(task.path).stem
        with self.lock:
            if self.broken:
                raise BrokenProcessPool("pool is broken")
            resubmission = stem in self.seen
            self.seen.add(stem)
            self.in_flight = [entry for entry in self.in_flight if not entry[0].done()]
            self.submissions.append((stem, resubmission, [(s, r) for _, s, r in self.in_flight]))
            future: Future = Future()
            self.in_flight.append((future, stem, resubmission))
        self.queue.put((future, fn, task, stem, resubmission))
        return future

    def _run(self):
        import time
        from concurrent.futures.process import BrokenProcessPool

        while (item := self.queue.get()) is not None:
            future, fn, task, stem, resubmission = item
            if future.done():
                continue
            if resubmission:
                time.sleep(0.5)
            if stem in self.crash_stems:
                with self.lock:
                    self.broken = True
                    for pending, _, _ in self.in_flight:
                        if not pending.done():
                            pending.set_exception(BrokenProcessPool("worker died"))
                return
            try:
                future.set_result(fn(task))
            except Exception as exc:  # noqa: BLE001 — surfaced through the future
                future.set_exception(exc)

    def shutdown(self, wait=True):
        self.queue.put(None)
        if wait:
            self.thread.join()


def test_no_file_starts_while_a_suspect_parses_alone(tmp_path, monkeypatch):
    """A suspect must parse alone: if a file started beside it crashed, the innocent suspect
    would be recorded as the culprit."""
    import time

    from mainframe_rag.ingest import run_ingest

    real_parse = run_ingest._parse_one
    corpus, paths = _crash_corpus(tmp_path, monkeypatch, [])
    monkeypatch.setattr(run_ingest, "_parse_one", real_parse)  # in-process; the pool crashes
    monkeypatch.setattr(_CrashSemanticsPool, "crash_stems", frozenset({"SA22-7010-00"}))
    monkeypatch.setattr(_CrashSemanticsPool, "submissions", [])
    monkeypatch.setattr(_CrashSemanticsPool, "seen", set())
    monkeypatch.setattr(run_ingest, "ProcessPoolExecutor", _CrashSemanticsPool)
    real_upsert = run_ingest._upsert_one

    def slow_upsert(*args, **kwargs):
        time.sleep(0.1)  # still in flight when the suspect starts, done before it ends
        return real_upsert(*args, **kwargs)

    monkeypatch.setattr(run_ingest, "_upsert_one", slow_upsert)
    fake = _FakeQdrant()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    monkeypatch.setenv("EMBED_MODE", "hash")
    monkeypatch.delenv("DENSE_DIM", raising=False)
    progress = tmp_path / "inventory.jsonl"
    assert main(_migration_args(corpus, progress)) == 1

    submissions = _CrashSemanticsPool.submissions
    assert ("SA22-7010-00", True) in {(stem, resub) for stem, resub, _ in submissions}
    beside_a_suspect = [
        (stem, in_flight) for stem, resub, in_flight in submissions
        if in_flight and (resub or any(r for _, r in in_flight))
    ]
    assert beside_a_suspect == [], beside_a_suspect
    records = [json.loads(l) for l in progress.read_text().splitlines() if l.strip()]
    assert {r["path"]: r["status"] for r in records} == {
        paths["SA22-7000-00"]: "upserted",
        paths["SA22-7010-00"]: "error",
        paths["SA22-7020-00"]: "upserted",
        paths["SA22-7030-00"]: "upserted",
    }


def _stderr_json(capsys) -> list[dict]:
    out = capsys.readouterr().err
    lines = []
    for line in out.splitlines():
        if line.strip():
            try:
                parsed = json.loads(line)
            except ValueError:
                continue
            if isinstance(parsed, dict):
                lines.append(parsed)
    return lines


class _FakeQdrant(PointStore):
    """Stored collections default to CURRENT rules ("" = pre-versioning); sample_rules_v
    models a mixed one."""

    def __init__(self, stored_sha: str | None = None, stored_rules_v: str | None = None,
                 sample_rules_v: str | None = None):
        from mainframe_rag.ingest.rules_version import extraction_rules_version

        super().__init__()
        self.stored_sha = stored_sha
        self.stored_rules_v = (
            extraction_rules_version() if stored_rules_v is None else stored_rules_v
        )
        self.sample_rules_v = (
            self.stored_rules_v if sample_rules_v is None else sample_rules_v
        )

    def scroll(self, collection_name, *, scroll_filter=None, limit=1,
               with_payload=None, offset=None):
        from types import SimpleNamespace

        if with_payload == ["rules_v"] and filter_doc_id(scroll_filter) is None:
            # Startup rules gate sample: empty collection vs versioned points.
            # Doc-level reads below serve stored points only.
            if self.stored_sha is None and not self.collections.get(collection_name):
                return [], None
            if self.collections.get(collection_name):
                return [self.collections[collection_name][0]], None
            return [SimpleNamespace(payload={"rules_v": self.sample_rules_v})], None
        return super().scroll(collection_name, scroll_filter=scroll_filter,
                              limit=limit, with_payload=with_payload, offset=offset)


def test_upsert_path_counters_with_fake_qdrant(tmp_path, synthetic_pdf, capsys, monkeypatch):
    from mainframe_rag.ingest import run_ingest

    monkeypatch.setenv("EMBED_MODE", "hash")
    monkeypatch.delenv("DENSE_DIM", raising=False)
    fake = _FakeQdrant()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    progress = tmp_path / "inventory.jsonl"
    rc = main(["--src", str(synthetic_pdf.parent), "--progress", str(progress), "--workers", "1"])
    assert rc == 0
    from mainframe_rag.config import Settings as _Settings

    main_collection = _Settings(_env_file=None).qdrant_collection
    main_sent = sum(n for collection, n in fake.upsert_calls if collection == main_collection)
    assert main_sent > 0
    fake.upsert_calls.clear()
    deletes_after_first = fake.deletes
    progress.unlink()
    assert main(["--src", str(synthetic_pdf.parent), "--progress", str(progress), "--workers", "1"]) == 0
    done = [l for l in _stderr_json(capsys) if l.get("action") == "done"]
    assert done[0]["files_ok"] == 1
    assert done[0]["chunks_upserted"] == main_sent
    assert done[-1]["files_ok"] == 1
    assert done[-1]["chunks_upserted"] == 0
    assert fake.upsert_calls == [] and fake.deletes == deletes_after_first


def test_builder_refuses_a_real_run_without_a_staging_build(
    tmp_path, synthetic_pdf, capsys, monkeypatch
):
    """Refused before any lock or storage write; a dry run still plans without one."""
    import pytest
    from opentelemetry import trace

    from mainframe_rag.config import Settings
    from mainframe_rag.ingest import run_ingest

    monkeypatch.setenv("EMBED_MODE", "hash")
    monkeypatch.delenv("DENSE_DIM", raising=False)
    fake = _FakeQdrant()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    settings = Settings(_env_file=None)
    tracer = trace.NoOpTracerProvider().get_tracer("test")
    root = trace.INVALID_SPAN
    progress = tmp_path / "real.jsonl"
    with pytest.raises(RuntimeError, match="writes only a publication staging generation"):
        run_ingest._run_impl(
            synthetic_pdf.parent, progress, 1, None, False, settings, tracer, root
        )
    assert fake._points == {} and not progress.exists()
    assert not (tmp_path / "real.jsonl.lock").exists()
    dry = tmp_path / "dry.jsonl"
    assert run_ingest._run_impl(
        synthetic_pdf.parent, dry, 1, None, True, settings, tracer, root
    ) == 0
    assert fake._points == {}
    assert not [l for l in _stderr_json(capsys) if l.get("action") == "in_place_deprecated"]


def test_embed_failfast_upserts_nothing(tmp_path, synthetic_pdf, monkeypatch):
    """Embedding runs in the parse workers, so an embed failure fails the task before upsert."""
    from mainframe_rag.ingest import run_ingest

    fake = _FakeQdrant()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    monkeypatch.delenv("EMBED_BASE_URL", raising=False)
    monkeypatch.delenv("EMBED_MODEL", raising=False)
    monkeypatch.setenv("EMBED_MODE", "vllm")
    monkeypatch.setenv("EMBED_MODEL_REVISION", "test-rev")
    monkeypatch.setenv("DENSE_DIM", "256")
    progress = tmp_path / "inventory.jsonl"
    rc = main(["--src", str(synthetic_pdf.parent), "--progress", str(progress), "--workers", "1"])
    assert rc == 1
    # The run-level representation manifest is still written (pending); no doc point is upserted.
    from mainframe_rag.config import Settings as _Settings

    main_collection = _Settings(_env_file=None).qdrant_collection
    assert all(c != main_collection for c, _ in fake.upsert_calls), \
        "a doc whose embed failed must never be upserted"
    records = [json.loads(l) for l in progress.read_text().splitlines() if l.strip()]
    assert records and all(r["status"] == "error" for r in records)
    assert all(r["error_type"] == "RuntimeError" for r in records)


def test_worker_embed_batches_by_batch_size(synthetic_pdf, monkeypatch):
    from mainframe_rag.config import Settings
    from mainframe_rag.ingest import run_ingest

    embed_calls: list[int] = []
    original_embed_batch = run_ingest.embed_batch

    def mock_embed_batch(chunks, product, version, title, embedder, contexts=None):
        embed_calls.append(len(chunks))
        return original_embed_batch(chunks, product, version, title, embedder, contexts)

    # The validator floors batch_size at 16; bypass it to force slicing at 2.
    test_settings = Settings(batch_size=16, embed_mode="hash")
    object.__setattr__(test_settings, "batch_size", 2)
    monkeypatch.setattr(run_ingest, "_load_worker_settings", lambda: test_settings)
    monkeypatch.setattr(run_ingest, "embed_batch", mock_embed_batch)

    task = (str(synthetic_pdf), None, None, None, str(synthetic_pdf.parent), sha256_file(synthetic_pdf), True, None)
    _rec, _parsed, chunks, vectors, contexts = run_ingest._parse_one(task)
    assert len(chunks) > 2
    assert contexts == {}
    assert len(chunks) > 2
    assert all(c <= 2 for c in embed_calls), f"every embed call must be <= batch_size=2: {embed_calls}"
    assert sum(embed_calls) == len(chunks)
    assert len(vectors) == len(chunks)


def test_bulk_load_disables_and_restores_indexing(tmp_path, synthetic_pdf, monkeypatch):
    """HNSW builds must not compete with a bulk load; default off."""
    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.qdrant_io import (
        BULK_INDEXING_THRESHOLD_KB,
        DEFAULT_INDEXING_THRESHOLD_KB,
    )

    fake = _FakeQdrant()
    fake.events: list[tuple[str, object]] = []
    original_upsert = fake.upsert

    def upsert(collection_name, *, points, wait=True):
        fake.events.append(("upsert", len(points)))
        return original_upsert(collection_name, points=points, wait=wait)

    def update_collection(collection_name, *, optimizer_config):
        fake.events.append(("indexing_threshold", optimizer_config.indexing_threshold))
        return True

    fake.upsert = upsert
    fake.update_collection = update_collection
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    monkeypatch.setenv("EMBED_MODE", "hash")
    monkeypatch.delenv("DENSE_DIM", raising=False)
    monkeypatch.setenv("INGEST_BULK_LOAD", "true")
    progress = tmp_path / "inventory.jsonl"
    rc = main(["--src", str(synthetic_pdf.parent), "--progress", str(progress), "--workers", "1"])
    assert rc == 0
    thresholds = [v for kind, v in fake.events if kind == "indexing_threshold"]
    assert thresholds[0] == BULK_INDEXING_THRESHOLD_KB, "indexing disabled before the load"
    assert thresholds[-1] == DEFAULT_INDEXING_THRESHOLD_KB, "restored after the load"
    upsert_idx = [i for i, (kind, _) in enumerate(fake.events) if kind == "upsert"]
    assert upsert_idx, "the run must have upserted points"
    assert upsert_idx[0] > 0 and upsert_idx[-1] < len(fake.events) - 1, (
        "restore happens strictly after all upserts"
    )


def test_parse_one_error_isolation_and_picklability(tmp_path):
    import pickle

    from mainframe_rag.ingest.run_ingest import _parse_one

    bad_pdf = tmp_path / "corrupt_worker.pdf"
    bad_pdf.write_bytes(b"not a valid pdf file")

    record, parsed, chunks, vectors, contexts = _parse_one(
        (str(bad_pdf), "IBM", "z/OS", "3.2", str(tmp_path), "test_sha", True, None)
    )

    assert record.status == "error"
    assert record.error_type is not None
    assert record.error is not None
    assert record.path == str(bad_pdf)
    assert chunks == []
    assert vectors == []
    assert contexts == {}

    serialized = pickle.dumps((record, parsed, chunks, vectors, contexts))
    unpacked_rec, _unpacked_parsed, unpacked_chunks, unpacked_vectors, unpacked_contexts = pickle.loads(serialized)

    assert unpacked_rec.status == "error"
    assert unpacked_rec.error_type == record.error_type
    assert unpacked_rec.error == record.error
    assert unpacked_chunks == []
    assert unpacked_vectors == []
    assert unpacked_contexts == {}


def test_private_copy_enospc_fails_only_that_document_and_leaves_no_scratch(tmp_path, monkeypatch):
    """The error record is fixed text (no errno, no path); the next document still ingests."""
    import errno
    from concurrent.futures import ThreadPoolExecutor

    from scripts.make_synthetic_pdf import build

    from mainframe_rag.ingest import run_ingest

    corpus = tmp_path / "corpus"
    stems = ["SA22-7000-00", "SA22-7010-00"]
    for n, stem in enumerate(stems):
        build(corpus / f"{stem}.pdf", doc_id=stem, title=f"Synthetic Reference {n}",
              message_id=f"IEA{n}00I")
    scratch = tmp_path / "work" / "parse-tmp"  # absent: the worker creates it, 0700
    monkeypatch.setenv("INGEST_PARSE_TMP_DIR", str(scratch))
    monkeypatch.setattr(run_ingest, "_worker_settings", None)

    class _InlinePool(ThreadPoolExecutor):
        def __init__(self, max_workers=None, mp_context=None, **_):
            super().__init__(max_workers=max_workers)

    monkeypatch.setattr(run_ingest, "ProcessPoolExecutor", _InlinePool)
    import builtins

    from mainframe_rag.ingest import corpus_scan

    real_copy = run_ingest.private_verified_copy
    seen: list[str] = []

    def counting_copy(path, corpus_root, walk_sha, tmp_dir):
        seen.append(tmp_dir)
        return real_copy(path, corpus_root, walk_sha, tmp_dir)

    def full_disk_open(file, mode="r", *args, **kwargs):
        handle = builtins.open(file, mode, *args, **kwargs)  # noqa: SIM115
        if mode == "wb" and stems[0] in str(file):  # the scratch side of the first document
            handle.write(b"x" * 64)  # a half-written copy
            handle.close()
            raise OSError(errno.ENOSPC, "No space left on device", str(file))
        return handle

    monkeypatch.setattr(run_ingest, "private_verified_copy", counting_copy)
    monkeypatch.setattr(corpus_scan, "open", full_disk_open, raising=False)
    fake = _FakeQdrant()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    monkeypatch.setenv("EMBED_MODE", "hash")
    monkeypatch.delenv("DENSE_DIM", raising=False)
    progress = tmp_path / "inventory.jsonl"
    assert main(_migration_args(corpus, progress)) == 1

    records = {
        Path(r["path"]).stem: r
        for r in (json.loads(l) for l in progress.read_text().splitlines() if l.strip())
    }
    failed = records[stems[0]]
    assert (failed["status"], failed["error_type"]) == ("error", "ParseScratchError")
    assert failed["error"] == (
        "parse_scratch_failed: the private copy of the document could not be written"
    )
    assert records[stems[1]]["status"] == "upserted"
    assert len(seen) == 2
    assert all(Path(d).parent == scratch for d in seen)
    assert list(scratch.iterdir()) == []
    assert scratch.stat().st_mode & 0o777 == 0o700
    stored = {(p.payload or {}).get("doc_id") for pts in fake._points.values() for p in pts}
    assert stems[1] in stored and stems[0] not in stored


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
def test_unreadable_source_keeps_its_own_error_type_not_a_scratch_error(
    plain_pdf, tmp_path, monkeypatch
):
    import shutil

    from mainframe_rag.config import Settings
    from mainframe_rag.ingest import run_ingest

    pdf = tmp_path / "locked.pdf"
    shutil.copy(plain_pdf, pdf)
    sha = sha256_file(pdf)
    pdf.chmod(0)
    try:
        monkeypatch.setattr(
            run_ingest, "_load_worker_settings", lambda: Settings(embed_mode="hash", _env_file=None)
        )
        record = run_ingest._parse_one((str(pdf), None, None, None, str(tmp_path), sha, False, None))[0]
    finally:
        pdf.chmod(0o600)
    assert record.status == "error"
    assert record.error_type == "PermissionError"


# ------------------------------------------------ representation migration ---
def _migration_args(corpus, progress, *extra):
    return ["--src", str(corpus), "--progress", str(progress), "--workers", "1", *extra]


def _marker_generations(fake, collection):
    comp = f"{collection}__completions"
    return {
        (p.payload or {}).get("generation_id")
        for p in fake._points.get(comp, [])
        if (p.payload or {}).get("doc_id")
    }


def _second_doc(corpus):
    from scripts.make_synthetic_pdf import build

    build(
        corpus / "SA22-7777-01.pdf",
        doc_id="SA22-7777-01",
        title="Synthetic Initialization and Tuning Reference",
        message_id="IEB700I",
    )


def test_revision_change_blocks_skip_and_force_reembeds(tmp_path, synthetic_pdf, monkeypatch):
    """The fingerprint embeds the operator revision, so A markers are ineligible under B. The
    evidence is the marker generation id, never unchanged text or point ids."""
    import pytest

    from mainframe_rag.config import Settings
    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.completion import doc_generation_id
    from mainframe_rag.ingest.ibm_pdf import sha256_file
    from mainframe_rag.ingest.representation import STATE_COMMITTED, read_manifest_record
    from mainframe_rag.ingest.rules_version import extraction_rules_version

    monkeypatch.setenv("EMBED_MODE", "hash")
    monkeypatch.delenv("DENSE_DIM", raising=False)
    monkeypatch.setenv("EMBED_MODEL_REVISION", "rev-A")
    fake = _FakeQdrant()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    progress = tmp_path / "inventory.jsonl"
    args = _migration_args(synthetic_pdf.parent, progress)
    assert main(args) == 0
    a_model = Settings(_env_file=None, embed_model_revision="rev-A")
    b_model = Settings(_env_file=None, embed_model_revision="rev-B")
    sha = sha256_file(synthetic_pdf)
    rules_v = extraction_rules_version()
    a_gen = doc_generation_id(a_model, sha, rules_v, "||")
    b_gen = doc_generation_id(b_model, sha, rules_v, "||")
    assert a_gen != b_gen, "revision-only change must alter the generation identity"
    assert _marker_generations(fake, a_model.qdrant_collection) == {a_gen}

    monkeypatch.setenv("EMBED_MODEL_REVISION", "rev-B")
    with pytest.raises(RuntimeError, match="representation drift on embed_model_revision"):
        main(list(args))
    assert _marker_generations(fake, a_model.qdrant_collection) == {a_gen}, \
        "refused run deletes or rewrites nothing"

    assert main([*args, "--reingest"]) == 0
    assert _marker_generations(fake, a_model.qdrant_collection) == {b_gen}
    record = read_manifest_record(fake, f"{a_model.qdrant_collection}__completions")
    assert record.state == STATE_COMMITTED
    assert record.manifest.embed_model_revision == "rev-B"


def test_interrupted_migration_stays_pending_until_forced_resume(
    tmp_path, synthetic_pdf, monkeypatch
):
    """A crash before the first document rewrite must not let A vectors skip as B."""
    import pytest

    from mainframe_rag.config import Settings
    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.representation import (
        STATE_COMMITTED,
        STATE_PENDING,
        begin_manifest,
        read_manifest_record,
    )
    from mainframe_rag.ingest.rules_version import extraction_rules_version

    monkeypatch.setenv("EMBED_MODE", "hash")
    monkeypatch.delenv("DENSE_DIM", raising=False)
    monkeypatch.setenv("EMBED_MODEL_REVISION", "rev-A")
    fake = _FakeQdrant()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    progress = tmp_path / "inventory.jsonl"
    args = _migration_args(synthetic_pdf.parent, progress)
    assert main(args) == 0
    model_a = Settings(_env_file=None, embed_model_revision="rev-A")
    markers_a = _marker_generations(fake, model_a.qdrant_collection)

    model_b = Settings(_env_file=None, embed_model_revision="rev-B")
    comp = f"{model_b.qdrant_collection}__completions"
    begin_manifest(fake, comp, model_b, extraction_rules_version())
    assert read_manifest_record(fake, comp).state == STATE_PENDING

    monkeypatch.setenv("EMBED_MODEL_REVISION", "rev-B")
    with pytest.raises(RuntimeError, match="unfinished representation migration"):
        main(list(args))
    assert _marker_generations(fake, model_a.qdrant_collection) == markers_a

    assert main([*args, "--reingest"]) == 0
    record = read_manifest_record(fake, comp)
    assert record.state == STATE_COMMITTED
    assert record.manifest.embed_model_revision == "rev-B"


def test_partial_migration_failure_leaves_pending_then_resume_commits(
    tmp_path, synthetic_pdf, monkeypatch
):
    import shutil

    import pytest

    from mainframe_rag.config import Settings
    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.representation import (
        STATE_COMMITTED,
        STATE_PENDING,
        read_manifest_record,
    )

    corpus = tmp_path / "corpus"
    corpus.mkdir()
    shutil.copy(synthetic_pdf, corpus / synthetic_pdf.name)
    monkeypatch.setenv("EMBED_MODE", "hash")
    monkeypatch.delenv("DENSE_DIM", raising=False)
    monkeypatch.setenv("EMBED_MODEL_REVISION", "rev-A")
    fake = _FakeQdrant()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    progress = tmp_path / "inventory.jsonl"
    args = _migration_args(corpus, progress)
    assert main(args) == 0
    collection = Settings(_env_file=None).qdrant_collection
    comp = f"{collection}__completions"

    bad = corpus / "broken.pdf"
    bad.write_bytes(b"not a pdf")
    monkeypatch.setenv("EMBED_MODEL_REVISION", "rev-B")
    assert main([*args, "--reingest"]) == 1
    record = read_manifest_record(fake, comp)
    assert record.state == STATE_PENDING, "failures must not certify the contract"
    with pytest.raises(RuntimeError, match="unfinished representation migration"):
        main(list(args))

    bad.unlink()
    assert main([*args, "--reingest"]) == 0
    record = read_manifest_record(fake, comp)
    assert record.state == STATE_COMMITTED
    assert record.manifest.embed_model_revision == "rev-B"


def test_stale_generation_marker_blocks_commit(tmp_path, synthetic_pdf, monkeypatch):
    """A walk that no longer covers every stored doc cannot commit while old markers remain."""
    import shutil

    import pytest

    from mainframe_rag.config import Settings
    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.representation import (
        STATE_PENDING,
        read_manifest_record,
    )

    corpus = tmp_path / "corpus"
    corpus.mkdir()
    shutil.copy(synthetic_pdf, corpus / synthetic_pdf.name)
    _second_doc(corpus)
    monkeypatch.setenv("EMBED_MODE", "hash")
    monkeypatch.delenv("DENSE_DIM", raising=False)
    monkeypatch.setenv("EMBED_MODEL_REVISION", "rev-A")
    fake = _FakeQdrant()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    progress = tmp_path / "inventory.jsonl"
    args = _migration_args(corpus, progress)
    assert main(args) == 0
    collection = Settings(_env_file=None).qdrant_collection
    comp = f"{collection}__completions"
    assert len(_marker_generations(fake, collection)) == 2

    second = corpus / "SA22-7777-01.pdf"
    second.unlink()
    monkeypatch.setenv("EMBED_MODEL_REVISION", "rev-B")
    with pytest.raises(RuntimeError, match="representation migration incomplete"):
        main([*args, "--reingest"])
    assert read_manifest_record(fake, comp).state == STATE_PENDING

    shutil.copy(synthetic_pdf, corpus / synthetic_pdf.name)  # no-op keeper
    _second_doc(corpus)
    assert main([*args, "--reingest"]) == 0
    assert len(_marker_generations(fake, collection)) == 2
    assert read_manifest_record(fake, comp).state == "committed"


def test_limit_is_refused_on_every_real_run(tmp_path, synthetic_pdf, monkeypatch):
    """A partial walk must never reach a collection, so --limit is refused before any write."""
    import shutil

    import pytest

    from mainframe_rag.ingest import run_ingest

    corpus = tmp_path / "corpus"
    corpus.mkdir()
    shutil.copy(synthetic_pdf, corpus / synthetic_pdf.name)
    _second_doc(corpus)
    monkeypatch.setenv("EMBED_MODE", "hash")
    monkeypatch.delenv("DENSE_DIM", raising=False)
    fake = _FakeQdrant()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    progress = tmp_path / "inventory.jsonl"
    with pytest.raises(RuntimeError, match="refuses --limit on a real run"):
        main(_migration_args(corpus, progress, "--limit", "1"))
    assert fake._points == {}, "the refusal precedes every write"
    assert not progress.exists()


def test_unmarked_searchable_point_blocks_migration_commit(tmp_path, synthetic_pdf, monkeypatch):
    import pytest

    from mainframe_rag.config import Settings
    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.representation import STATE_PENDING, read_manifest_record

    monkeypatch.setenv("EMBED_MODE", "hash")
    monkeypatch.delenv("DENSE_DIM", raising=False)
    fake = _FakeQdrant()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    collection = Settings(_env_file=None).qdrant_collection
    from types import SimpleNamespace

    fake._points[collection] = [
        SimpleNamespace(
            id="legacy-unmarked",
            payload={"doc_id": "SA99-0000-00", "rules_v": "pre-rp2", "source_rev": "rev-old"},
        )
    ]
    # Versioned under rev-A: the rev-B run is an ordinary re-embed migration.
    from mainframe_rag.ingest.representation import STATE_COMMITTED, write_manifest
    from mainframe_rag.ingest.rules_version import extraction_rules_version

    monkeypatch.setenv("EMBED_MODEL_REVISION", "rev-A")
    write_manifest(fake, f"{collection}__completions", Settings(_env_file=None),
                   extraction_rules_version(), state=STATE_COMMITTED)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    # Publication needs a non-empty corpus; the walked doc is not the unmarked point.
    import shutil

    shutil.copy(synthetic_pdf, corpus / synthetic_pdf.name)
    progress = tmp_path / "inventory.jsonl"
    monkeypatch.setenv("EMBED_MODEL_REVISION", "rev-B")
    with pytest.raises(RuntimeError, match="searchable point"):
        main(_migration_args(corpus, progress, "--reingest"))
    comp = f"{collection}__completions"
    record = read_manifest_record(fake, comp)
    assert record is not None and record.state == STATE_PENDING, (
        "an incomplete scope proof must leave the contract pending"
    )
    assert any(
        str(getattr(p, "id", "")) == "legacy-unmarked"
        for p in fake._points[collection]
    ), "unknown data is preserved: refusal is never a deletion instruction"


def test_upsert_failure_log_carries_error_type_not_exception_text(
    tmp_path, synthetic_pdf, capsys, monkeypatch
):
    from mainframe_rag.ingest import run_ingest

    monkeypatch.setenv("EMBED_MODE", "hash")
    monkeypatch.delenv("DENSE_DIM", raising=False)
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: _FakeQdrant())

    def boom(*args, **kwargs):
        raise ConnectionError("SECRET-XYZ upstream body")

    monkeypatch.setattr(run_ingest, "_upsert_one", boom)
    progress = tmp_path / "inventory.jsonl"
    assert main(["--src", str(synthetic_pdf.parent), "--progress", str(progress), "--workers", "1"]) != 0
    err = capsys.readouterr().err
    assert "SECRET-XYZ" not in err
    events = [json.loads(l) for l in err.splitlines() if l.startswith("{")]
    errors = [e for e in events if e.get("action") == "error"]
    assert errors and errors[0]["error_type"] == "ConnectionError"


# ------------------------------------------------------------------- bounds ---


def _bounded_task(pdf):
    return (str(pdf), None, None, None, str(pdf.parent), sha256_file(pdf), True, None)


def _spy_embed(monkeypatch):
    from mainframe_rag.ingest import run_ingest

    calls: list[int] = []
    real = run_ingest.embed_batch

    def spy(chunks, *a, **k):
        calls.append(len(chunks))
        return real(chunks, *a, **k)

    monkeypatch.setattr(run_ingest, "embed_batch", spy)
    return calls


@pytest.mark.parametrize(
    ("override", "dimension"),
    [
        ({"ingest_max_pdf_bytes": 100}, "pdf_bytes"),
        ({"ingest_max_doc_pages": 3}, "pages"),
        ({"ingest_max_doc_chunks": 2}, "chunks"),
        ({"embed_max_input_chars": 40}, None),
    ],
)
def test_document_bounds_refuse_before_embedding_with_an_error_record(
    synthetic_pdf, monkeypatch, override, dimension
):
    """The error record carries counts only; defaults stay unbounded."""
    from mainframe_rag.config import Settings
    from mainframe_rag.ingest import run_ingest

    monkeypatch.setattr(
        run_ingest, "_load_worker_settings", lambda: Settings(embed_mode="hash", _env_file=None, **override)
    )
    embed_calls = _spy_embed(monkeypatch)
    record, _parsed, chunks, vectors, contexts = run_ingest._parse_one(_bounded_task(synthetic_pdf))
    assert record.status == "error"
    assert record.error_type == ("EmbedInputTooLarge" if dimension is None else "DocumentTooLarge")
    if dimension:
        assert dimension in record.error
    assert (chunks, vectors, contexts) == ([], [], {})
    assert embed_calls == [], "no embed call for a refused document"


def test_oversize_document_is_never_upserted_or_completed_and_next_run_succeeds(
    tmp_path, synthetic_pdf, monkeypatch
):
    from mainframe_rag.ingest import run_ingest

    fake = _FakeQdrant()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    monkeypatch.setenv("EMBED_MODE", "hash")
    monkeypatch.delenv("DENSE_DIM", raising=False)
    monkeypatch.setenv("INGEST_MAX_DOC_CHUNKS", "1")
    progress = tmp_path / "inventory.jsonl"
    args = ["--src", str(synthetic_pdf.parent), "--progress", str(progress), "--workers", "1"]
    assert main(args) == 1
    # Only the representation-manifest point is written: no chunk points, no completion.
    assert fake.upsert_calls == [(fake.upsert_calls[0][0], 1)], fake.upsert_calls
    manifest_collection = fake.upsert_calls[0][0]
    assert manifest_collection.endswith("_completions"), manifest_collection
    records = [json.loads(l) for l in progress.read_text().splitlines() if l.strip()]
    assert [r["status"] for r in records] == ["error"]
    assert records[0]["error_type"] == "DocumentTooLarge"

    # The contract stays pending; the documented recovery is a forced re-run.
    monkeypatch.delenv("INGEST_MAX_DOC_CHUNKS")
    assert main([*args, "--reingest"]) == 0
    assert sum(n for _, n in fake.upsert_calls) > 0


@pytest.mark.parametrize(
    ("parts", "cli", "labels"),
    [
        (("IBM", "zOS|x", "2.5"), {}, "ibm|zos\\|x|2.5"),
        (("IBM", "zOS", "2|5"), {}, "ibm|zos|2\\|5"),
        (("IBM", "zOS", "2.5"), {"vendor": "a|b"}, "a\\|b|zos|2.5"),
        (("IBM", "zOS", "2.5"), {"product": "p|q"}, "ibm|p\\|q|2.5"),
        (("IBM", "zOS", "2.5"), {"version": "1|2"}, "ibm|zos|1\\|2"),
    ],
)
def test_pipe_in_a_label_is_escaped_into_the_key_on_the_worker_path(
    plain_pdf, tmp_path, monkeypatch, parts, cli, labels
):
    """The record, every chunk id and the embed calls share one escaped key."""
    import shutil

    from mainframe_rag.config import Settings
    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.chunk import make_chunk_id

    pdf = tmp_path.joinpath(*parts, "guide.pdf")
    pdf.parent.mkdir(parents=True)
    shutil.copy(plain_pdf, pdf)
    monkeypatch.setattr(
        run_ingest, "_load_worker_settings", lambda: Settings(embed_mode="hash", _env_file=None)
    )
    embed_calls = _spy_embed(monkeypatch)
    sha = sha256_file(pdf)
    task = (str(pdf), cli.get("vendor"), cli.get("product"), cli.get("version"), str(tmp_path), sha, True, None)
    record, _parsed, chunks, vectors, _contexts = run_ingest._parse_one(task)
    assert record.status != "error" and record.error_type is None
    assert record.source_rev == f"{labels}|{sha}"
    assert chunks and len(vectors) == len(chunks) and sum(embed_calls) == len(chunks)
    assert [c.chunk_id for c in chunks] == [
        make_chunk_id(record.source_rev, c.heading_path, c.page_start, c.ordinal) for c in chunks
    ]


def test_pipe_label_document_ingests_beside_a_valid_one_with_distinct_keys(
    tmp_path, synthetic_pdf, plain_pdf, monkeypatch
):
    import shutil

    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.ibm_pdf import sha256_file

    root = tmp_path / "corpus"
    good = root / "IBM" / "zOS" / "2.5" / "good.pdf"
    bad = root / "IBM" / "zOS|x" / "2.5" / "bad.pdf"
    for dest, src in ((good, plain_pdf), (bad, synthetic_pdf)):
        dest.parent.mkdir(parents=True)
        shutil.copy(src, dest)
    fake = _FakeQdrant()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    monkeypatch.setenv("EMBED_MODE", "hash")
    monkeypatch.delenv("DENSE_DIM", raising=False)
    progress = tmp_path / "inventory.jsonl"
    args = ["--src", str(root), "--progress", str(progress), "--workers", "1"]
    assert main(args) == 0
    records = {Path(r["path"]).name: r for r in map(json.loads, progress.read_text().splitlines()) if r}
    assert records["bad.pdf"]["status"] == "upserted"
    assert records["bad.pdf"]["source_rev"] == f"ibm|zos\\|x|2.5|{sha256_file(bad)}"
    assert records["good.pdf"]["status"] == "upserted"
    assert records["good.pdf"]["source_rev"] == f"ibm|zos|2.5|{sha256_file(good)}"


@pytest.mark.parametrize(
    "stem",
    [
        "ctrl\x01name",
        "rtl\u202egnp",
        "zw\u200bname",
        "bom\ufeffname",
        "iso\u2066name",
        "soft\u00adhyphen",
        "line\u2028sep",
        "para\u2029sep",
        "tag\U000e0041name",
    ],
    ids=[
        "control", "rtl-override", "zero-width", "bom", "isolate",
        "soft-hyphen", "line-separator", "paragraph-separator", "tag-char",
    ],
)
def test_filename_doc_id_with_hidden_characters_is_refused_with_a_fixed_error(
    plain_pdf, tmp_path, monkeypatch, stem
):
    """The rule module does not sanitize filename-stem doc_ids; the error names no file."""
    import shutil

    from mainframe_rag.config import Settings
    from mainframe_rag.ingest import run_ingest

    pdf = tmp_path / f"{stem}.pdf"
    shutil.copy(plain_pdf, pdf)
    monkeypatch.setattr(
        run_ingest, "_load_worker_settings", lambda: Settings(embed_mode="hash", _env_file=None)
    )
    embed_calls = _spy_embed(monkeypatch)
    task = (str(pdf), None, None, None, str(tmp_path), sha256_file(pdf), True, None)
    record, _parsed, chunks, vectors, contexts = run_ingest._parse_one(task)
    assert record.status == "error"
    assert record.error_type == "DocIdRefused"
    assert record.error == (
        "doc_id_hidden_characters: document id contains control, bidirectional-override "
        "or zero-width characters; document refused"
    )
    assert (chunks, vectors, contexts) == ([], [], {})
    assert embed_calls == []


def test_clean_filename_doc_id_is_not_refused(plain_pdf, tmp_path, monkeypatch):
    import shutil

    from mainframe_rag.config import Settings
    from mainframe_rag.ingest import run_ingest

    pdf = tmp_path / "café guide-1\u00a0x\ufe0f.pdf"  # NBSP and a variation selector stay allowed
    shutil.copy(plain_pdf, pdf)
    monkeypatch.setattr(
        run_ingest, "_load_worker_settings", lambda: Settings(embed_mode="hash", _env_file=None)
    )
    _spy_embed(monkeypatch)
    task = (str(pdf), None, None, None, str(tmp_path), sha256_file(pdf), True, None)
    record = run_ingest._parse_one(task)[0]
    assert record.status != "error", record.error


@pytest.mark.parametrize(
    ("case", "fake_kwargs", "env", "extra", "match"),
    [
        ("rules_mismatch", {"stored_sha": "c" * 64, "stored_rules_v": "0123456789abcdef"}, {}, (),
         "extraction-rules mismatch"),
        # A pre-versioning collection cannot prove which rules extracted its payloads.
        ("legacy_unversioned", {"stored_sha": "c" * 64, "stored_rules_v": ""}, {}, (),
         "predates extraction-rules"),
        # A force flag may bypass rejection of old data, never the
        # requirement to identify the new representation.
        ("unattested_revision", {}, {"EMBED_MODE": "vllm", "DENSE_DIM": "256"}, ("--reingest",),
         "EMBED_MODEL_REVISION"),
        ("contextual_on_hash", {}, {"CONTEXTUAL_EMBED_ENABLED": "true"}, (), "requires embed_mode=vllm"),
        # Mode dispatch: refused before the publication lock, build record or staging.
        ("contextual_on_hash_publish", {},
         {"CONTEXTUAL_EMBED_ENABLED": "true", "INGEST_ALIAS_PUBLISH": "true"}, (),
         "requires embed_mode=vllm"),
        ("retire_dry_run", {}, {}, ("--retire-doc", "SA22-7000-00", "--dry-run"), "requires a real run"),
    ],
)
def test_failed_preflight_starts_no_workers_and_writes_nothing(
    tmp_path, synthetic_pdf, monkeypatch, case, fake_kwargs, env, extra, match
):
    import copy

    from mainframe_rag.ingest import run_ingest

    fake = _FakeQdrant(**fake_kwargs)
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    monkeypatch.setenv("EMBED_MODE", "hash")
    monkeypatch.delenv("DENSE_DIM", raising=False)
    monkeypatch.delenv("EMBED_MODEL_REVISION", raising=False)
    monkeypatch.delenv("CONTEXTUAL_EMBED_ENABLED", raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    pools: list[object] = []

    def no_pool(*a, **k):
        pools.append(k)
        raise AssertionError("parse worker pool started after a failed preflight")

    monkeypatch.setattr(run_ingest, "ProcessPoolExecutor", no_pool)
    before = copy.deepcopy(
        (fake._points, fake.upserts, fake.upsert_calls, fake.deletes, fake.created_collections)
    )
    progress = tmp_path / "inventory.jsonl"
    with pytest.raises(RuntimeError, match=match):
        main(_migration_args(synthetic_pdf.parent, progress, *extra))
    assert pools == []
    after = (fake._points, fake.upserts, fake.upsert_calls, fake.deletes, fake.created_collections)
    assert after == before, f"{case}: storage mutated before the refusal"
    assert not progress.exists() or progress.read_text() == ""
    if case in ("contextual_on_hash_publish", "retire_dry_run"):
        # Dispatch refusals precede every lock, so no lock/state file exists.
        assert sorted(p.name for p in tmp_path.iterdir()) == [], f"{case}: lock or state written"


def test_combined_in_flight_window_bounds_parse_and_upsert_work(tmp_path, monkeypatch):
    """Parse plus unread upsert futures never exceed max(2, workers * 2), so slow upserts
    cannot pile parsed documents and vectors up in the parent."""
    import threading
    from concurrent.futures import ThreadPoolExecutor as RealThreads

    from scripts.make_synthetic_pdf import build

    from mainframe_rag.ingest import run_ingest

    corpus = tmp_path / "corpus"
    for n in range(4):
        build(corpus / f"SA22-70{n}0-00.pdf", doc_id=f"SA22-70{n}0-00",
              title=f"Synthetic Reference {n}", message_id=f"IEA{n}00I")
    monkeypatch.setenv("EMBED_MODE", "hash")
    monkeypatch.delenv("DENSE_DIM", raising=False)
    fake = _FakeQdrant()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    lock = threading.Lock()
    state = {"in_flight": 0, "peak": 0, "submitted": 0}

    class Recording(RealThreads):
        def __init__(self, max_workers=None, mp_context=None, **_):
            super().__init__(max_workers=max_workers)

        def submit(self, fn, /, *args, **kwargs):
            future = super().submit(fn, *args, **kwargs)
            with lock:
                state["in_flight"] += 1
                state["submitted"] += 1
                state["peak"] = max(state["peak"], state["in_flight"])
            real_result = future.result
            consumed = []

            def result(timeout=None):
                if not consumed:
                    consumed.append(True)
                    with lock:
                        state["in_flight"] -= 1
                return real_result(timeout)

            future.result = result
            return future

    monkeypatch.setattr(run_ingest, "ProcessPoolExecutor", Recording)
    monkeypatch.setattr(run_ingest, "ThreadPoolExecutor", Recording)
    progress = tmp_path / "inventory.jsonl"
    assert main(_migration_args(corpus, progress)) == 0
    assert state["submitted"] == 8  # 4 parses + 4 upserts
    assert state["peak"] <= 2, state  # workers=1 -> window = max(2, 1 * 2)
    assert state["in_flight"] == 0


def test_synthetic_corp_manuals_ingest_dry_run(tmp_path, capsys):
    from scripts.make_synthetic_pdf import CORP_MANUALS, build_corp_manuals

    corpus = tmp_path / "corp"
    paths = build_corp_manuals(corpus)
    assert [p.stem for p in paths] == sorted(CORP_MANUALS)
    assert main(["--src", str(corpus), "--dry-run", "--progress", str(tmp_path / "inv.jsonl")]) == 0
    assert '"pdfs":3' in capsys.readouterr().err


def test_parse_one_opens_pdf_once_and_matches_parse_pdf(synthetic_pdf, plain_pdf, tmp_path, monkeypatch):
    """One open document serves metadata and pages, and the parsed fields match parse_pdf."""
    import shutil

    import pymupdf

    from mainframe_rag.config import Settings
    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.ibm_pdf import parse_pdf, sha256_file

    monkeypatch.setattr(
        run_ingest, "_load_worker_settings", lambda: Settings(embed_mode="hash", _env_file=None)
    )
    real_open = pymupdf.open
    opens = 0

    def counting_open(*args, **kwargs):
        nonlocal opens
        opens += 1
        return real_open(*args, **kwargs)

    monkeypatch.setattr(pymupdf, "open", counting_open)
    for src_pdf in (synthetic_pdf, plain_pdf):
        corpus = tmp_path / src_pdf.stem
        corpus.mkdir()
        pdf = corpus / src_pdf.name
        shutil.copy(src_pdf, pdf)
        sha = sha256_file(pdf)
        opens = 0
        expected = parse_pdf(pdf, corpus_root=corpus, sha256=sha)
        assert opens == 1

        opens = 0
        record, parsed, chunks, _vectors, _ = run_ingest._parse_one(
            run_ingest.ParseTask(str(pdf), None, None, None, str(corpus), sha, False, None)
        )
        assert record.status != "error", record.error
        assert opens == 1, f"expected 1 pymupdf.open call, got {opens}"
        assert parsed.doc_id == expected.doc_id
        assert parsed.title == expected.title
        assert parsed.product == expected.product
        assert parsed.version == expected.version
        assert parsed.vendor == expected.vendor
        assert parsed.toc == expected.toc
        assert parsed.page_count == expected.page_count
        assert chunks


def test_plan_batches_completion_checks_without_n_plus_one_scrolls(tmp_path, monkeypatch):
    from scripts.make_synthetic_pdf import build

    from mainframe_rag.config import Settings
    from mainframe_rag.ingest import run_ingest
    from mainframe_rag.ingest.completion import source_labels
    from mainframe_rag.ingest.rules_version import extraction_rules_version

    corpus = tmp_path / "corpus"
    corpus.mkdir()
    for i in range(4):
        build(
            corpus / f"SA22-800{i}-00.pdf",
            doc_id=f"SA22-800{i}-00",
            title=f"Synthetic Plan Doc {i}",
            message_id=f"IEB80{i}I",
        )
    monkeypatch.setenv("EMBED_MODE", "hash")
    monkeypatch.delenv("DENSE_DIM", raising=False)
    fake = _FakeQdrant()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    progress = tmp_path / "inventory.jsonl"
    assert main(_migration_args(corpus, progress)) == 0

    scroll_log: list[str] = []
    exists_log: list[str] = []
    real_scroll = fake.scroll
    real_exists = fake.collection_exists

    def log_scroll(collection, *args, **kwargs):
        scroll_log.append(collection)
        return real_scroll(collection, *args, **kwargs)

    def log_exists(collection):
        exists_log.append(collection)
        return real_exists(collection)

    monkeypatch.setattr(fake, "scroll", log_scroll)
    monkeypatch.setattr(fake, "collection_exists", log_exists)

    settings = Settings(embed_mode="hash", _env_file=None)
    plan = run_ingest._plan(
        corpus,
        progress,
        settings,
        client=fake,
        prewalked=None,
        limit=None,
        dry_run=False,
        rules_v=extraction_rules_version(),
        src_labels=source_labels(None, None, None),
        force_reingest=False,
        resume_checkpoints=False,
        vendor=None,
        product=None,
        version=None,
        cache_path=None,
    )
    assert plan.skipped_ok == 4 and plan.tasks == []
    comp = settings.qdrant_collection + "__completions"
    assert scroll_log.count(comp) == 1, f"expected 1 control scroll, got {scroll_log}"
    assert exists_log.count(comp) == 1, f"expected 1 control exists check, got {exists_log}"
    assert scroll_log.count(settings.qdrant_collection) == 1, f"expected 1 data scroll, got {scroll_log}"

