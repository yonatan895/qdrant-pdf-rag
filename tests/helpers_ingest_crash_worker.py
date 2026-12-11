"""Test-only crash injection for ingest: a publisher process that terminates
after an acknowledged durable boundary, a parse worker that dies mid-run, and
a parse that never returns (a run interrupted while workers are busy). Also a
parse worker that embeds through the vLLM-shaped embedder without a server."""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
import time
from pathlib import Path


def main():
    from mainframe_rag.ingest import inventory, qdrant_io, representation, run_ingest

    parser = argparse.ArgumentParser()
    parser.add_argument("--boundary", required=True)
    parser.add_argument("--receipt", required=True, type=Path)
    parser.add_argument("--hold", action="store_true")
    options, ingest_args = parser.parse_known_args()
    if ingest_args[:1] == ["--"]:
        ingest_args = ingest_args[1:]

    stop_lock = threading.Lock()

    def stop():
        # Document writes use several threads even with one parse worker: exactly one callback may
        # write the receipt, and no other may truncate it between flush and os._exit.
        with stop_lock:
            with options.receipt.open("w") as receipt:
                receipt.write(options.boundary)
                receipt.flush()
                os.fsync(receipt.fileno())
            if options.hold:
                os.kill(os.getpid(), signal.SIGSTOP)
            os._exit(86)  # Deliberately bypass finally, atexit and Python lock cleanup.

    boundary = options.boundary
    if boundary in {"corpus-clone", "control-clone"}:
        owner, name = qdrant_io, "clone_collection"

        def matches(args, kwargs):
            source = args[2]
            return source.endswith("__completions") == (boundary == "control-clone")
    elif boundary == "pending":
        owner, name = representation, "write_manifest"

        def matches(args, kwargs):
            return kwargs.get("state") == "pending"
    elif boundary == "retired-inventory":
        owner, name = inventory, "append_record"

        def matches(args, kwargs):
            return args[1].status == "retired"
    else:
        owner, name = {
            "sidecar": (run_ingest, "write_publish_state"),
            "rekey": (representation, "rekey_manifest"),
            "invalidated": (run_ingest, "delete_completion"),
            "deleted": (run_ingest, "delete_by_revision"),
            "points": (run_ingest, "upsert_chunks"),
            "completion": (run_ingest, "write_completion"),
            "inventory": (run_ingest, "append_record"),
            "committed": (run_ingest, "commit_manifest"),
            "removals": (run_ingest, "apply_approved_removals"),
            "receipt": (run_ingest, "write_publication_metadata"),
            "cutover": (run_ingest, "swap_alias_to"),
            "cleanup": (run_ingest, "clear_publish_state"),
        }[boundary]

        def matches(args, kwargs):
            return True

    original = getattr(owner, name)

    def interrupted(*args, **kwargs):
        result = original(*args, **kwargs)
        if matches(args, kwargs):
            stop()
        return result

    setattr(owner, name, interrupted)
    return run_ingest.main(ingest_args)


# Names a file stem whose parse kills its worker process. Spawn workers
# inherit the parent's environment, so a test sets it before the run.
CRASH_PARSE_STEMS_ENV = "TEST_CRASH_PARSE_STEMS"


def crashing_parse_one(task):
    """Spawn-worker stand-in for run_ingest._parse_one: exits abruptly for a listed stem, as an
    OOM kill would, and parses everything else for real."""
    from mainframe_rag.ingest import run_ingest

    stems = os.environ.get(CRASH_PARSE_STEMS_ENV, "").split(",")
    if Path(task.path).stem in stems:
        os._exit(70)  # No exception, no cleanup: the pool sees a dead process.
    return run_ingest._parse_one(task)


EMBED_FAIL_STEMS_ENV = "TEST_EMBED_FAIL_STEMS"
_served_embed = {"fail": False}  # per worker process: the document being parsed fails its POSTs


def served_embed_parse_one(task):
    """Spawn-worker stand-in for run_ingest._parse_one: the real parse and the real
    VllmEmbedder, whose dense POSTs are answered in-process (every vector 0.1 at DENSE_DIM) and
    whose sparse leg is the hash encoder (the unit lane has no BM25 weights). A stem listed in
    TEST_CRASH_PARSE_STEMS kills the worker as crashing_parse_one does; for one listed in
    TEST_EMBED_FAIL_STEMS every dense POST answers 503."""
    import httpx2

    from mainframe_rag.ingest import embed, run_ingest

    stem = Path(task.path).stem
    if stem in os.environ.get(CRASH_PARSE_STEMS_ENV, "").split(","):
        os._exit(70)
    _served_embed["fail"] = stem in os.environ.get(EMBED_FAIL_STEMS_ENV, "").split(",")
    if run_ingest._worker_embedder is None:
        settings = run_ingest._load_worker_settings()

        def answer(request):
            if _served_embed["fail"]:
                return httpx2.Response(503)
            inputs = json.loads(request.content)["input"]
            data = [{"index": i, "embedding": [0.1] * settings.dense_dim} for i in range(len(inputs))]
            return httpx2.Response(200, json={"data": data})

        class HashSparseEmbedder(embed.VllmEmbedder):
            def sparse(self, texts):
                return embed.hash_sparse_embed(texts)

        client = httpx2.Client(transport=httpx2.MockTransport(answer))
        run_ingest._worker_embedder = HashSparseEmbedder(settings, client=client)
    return run_ingest._parse_one(task)


def worker_killed_before_submit(at: set[int], failures: list[int]):
    """ProcessPoolExecutor stand-in for run_ingest's parse pool. Before each submit numbered in
    `at` (counted across every pool the run builds), it SIGKILLs the pool's workers (as an OOM kill would) and waits
    until the pool is marked broken, so that submit raises BrokenProcessPool: the parent finds a
    worker dead at submit instead of at a completed future. Each raising submit's number is
    appended to `failures`."""
    from concurrent.futures import ProcessPoolExecutor
    from concurrent.futures.process import BrokenProcessPool

    calls = 0

    class KilledBeforeSubmit(ProcessPoolExecutor):
        def submit(self, fn, /, *args, **kwargs):
            nonlocal calls
            calls += 1
            if calls in at:
                workers = list(self._processes.values())
                assert workers, "no live worker to kill before this submit"
                for process in workers:
                    os.kill(process.pid, signal.SIGKILL)
                deadline = time.monotonic() + 30
                while not self._broken:
                    assert time.monotonic() < deadline, "the pool never noticed its dead worker"
                    time.sleep(0.01)
            try:
                return super().submit(fn, *args, **kwargs)
            except BrokenProcessPool:
                failures.append(calls)
                raise

    return KilledBeforeSubmit


def settled_submit_pool():
    """ProcessPoolExecutor stand-in for run_ingest's parse pool: each submit first waits until
    every parse this pool already accepted has finished. A worker killed by an earlier parse has
    then marked the pool broken before the next submit, as when the parent is slow to submit."""
    from concurrent.futures import ProcessPoolExecutor, wait

    class SettledSubmit(ProcessPoolExecutor):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.accepted = []

        def submit(self, fn, /, *args, **kwargs):
            wait(self.accepted)
            future = super().submit(fn, *args, **kwargs)
            self.accepted.append(future)
            return future

    return SettledSubmit


# Names file stems whose parse never returns, and the directory where each
# such worker announces itself (`<pid>.parsing`) before it blocks.
HANG_PARSE_STEMS_ENV = "TEST_HANG_PARSE_STEMS"
HANG_PARSE_DIR_ENV = "TEST_HANG_PARSE_DIR"


def hanging_parse_one(task):
    """Spawn-worker stand-in for run_ingest._parse_one: blocks forever for a listed stem (only a
    signal ends it) and parses everything else for real."""
    from mainframe_rag.ingest import run_ingest

    if Path(task.path).stem in os.environ.get(HANG_PARSE_STEMS_ENV, "").split(","):
        marker = Path(os.environ[HANG_PARSE_DIR_ENV]) / f"{os.getpid()}.parsing"
        marker.write_text(task.path)
        while True:
            time.sleep(60)
    return run_ingest._parse_one(task)


def hang_parse_main(ingest_args):
    """`python -m tests.helpers_ingest_crash_worker hang-parse -- <ingest args>`:
    the real ingest CLI with hanging_parse_one in its parse pool."""
    from mainframe_rag.ingest import run_ingest

    if ingest_args[:1] == ["--"]:
        ingest_args = ingest_args[1:]
    run_ingest._parse_one = hanging_parse_one
    return run_ingest.main(ingest_args)


def generations_crash_main(argv):
    """`python -m tests.helpers_ingest_crash_worker generations-crash --receipt R -- <args>`:
    the real generations CLI, killed (no cleanup) right after its first
    acknowledged snapshot delete."""
    from mainframe_rag.ingest import generations

    parser = argparse.ArgumentParser()
    parser.add_argument("--receipt", required=True, type=Path)
    options, args = parser.parse_known_args(argv)
    if args[:1] == ["--"]:
        args = args[1:]
    original = generations.delete_snapshot_on_peer

    def interrupted(*a, **k):
        original(*a, **k)
        with options.receipt.open("w") as receipt:
            receipt.write("snapshot-delete")
            receipt.flush()
            os.fsync(receipt.fileno())
        os._exit(86)

    generations.delete_snapshot_on_peer = interrupted
    return generations.main(args)


def disposal_crash_main(argv):
    """`python -m tests.helpers_ingest_crash_worker disposal-crash --step S --receipt R -- <args>`:
    the real generations CLI, killed (no cleanup) right after step S returns; `--step none` runs to
    the end. Nothing else is patched: the release's reader-awareness constant gates the disposal."""
    from mainframe_rag.ingest import disposal, generations

    parser = argparse.ArgumentParser()
    parser.add_argument("--step", required=True)
    parser.add_argument("--receipt", required=True, type=Path)
    options, args = parser.parse_known_args(argv)
    if args[:1] == ["--"]:
        args = args[1:]
    if options.step != "none":
        original = getattr(disposal, options.step)

        def interrupted(run):
            original(run)
            with options.receipt.open("w") as receipt:
                receipt.write(options.step)
                receipt.flush()
                os.fsync(receipt.fileno())
            os._exit(86)

        setattr(disposal, options.step, interrupted)
    return generations.main(args)


if __name__ == "__main__":
    if sys.argv[1:2] == ["disposal-crash"]:
        raise SystemExit(disposal_crash_main(sys.argv[2:]))
    if sys.argv[1:2] == ["generations-crash"]:
        raise SystemExit(generations_crash_main(sys.argv[2:]))
    if sys.argv[1:2] == ["hang-parse"]:
        raise SystemExit(hang_parse_main(sys.argv[2:]))
    raise SystemExit(main())
