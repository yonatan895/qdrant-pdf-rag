"""Where an ingest run spends its time outside the embedding calls, on generated documents.

    python -m tests.devtools.profile_ingest --docs N --pages P [--gateway-delay-ms D]
        [--workers W] [--bm25-cache DIR] --out DIR

Generates N original documents of P pages, then runs the real ingest control path
(run_ingest.main, not --dry-run) three times over them, each into a fresh store and inventory:

1. plain: no instrumentation; wall seconds and pages per second come from this pass.
2. cprofile: each parse worker runs its documents under cProfile and dumps its stats after every
   document; the merged worker stats give the stage table through ROW_ROOTS below.
3. tracemalloc: each worker traces the Python heap and records the peak of every stage.

The dense embedder is the product's own HTTP client pointed at scripts/mock_vllm.py, served from
a child process; --gateway-delay-ms is the stand-in's added delay per embed request. Sparse
vectors are the product's local BM25 (the pinned weights; nothing is downloaded). The store is an
in-memory double of the Qdrant client, or a real server when QDRANT_SIM_URL is set.

report.json carries ids, counts, digests and timings only; the generated corpus stays under --out,
which must be outside the repository. Nothing here ships: tests/ is in no image.
"""

from __future__ import annotations

import argparse
import cProfile
import hashlib
import importlib.util
import json
import logging
import os
import pstats
import random
import resource
import statistics
import subprocess
import sys
import threading
import time
import tracemalloc
import urllib.request
from collections.abc import Callable, Iterable
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[2]
MOCK_PATH = REPO_ROOT / "scripts" / "mock_vllm.py"
COLLECTION = "profile_ingest"

# ---------------------------------------------------------------------------------------------
# Stage mapping: function -> stage. A key is (path suffix, function name); "~" is a C built-in.
# A row's seconds are the time spent inside its roots, counted from the calls that enter the
# root set from outside it (pstats caller records), minus the rows nested inside it.
# ---------------------------------------------------------------------------------------------
_SOCKET = tuple(
    ("~", f"<method '{name}' of '_socket.socket' objects>")
    for name in ("recv_into", "recv", "sendall", "send", "connect", "connect_ex")
) + (("~", "<built-in method _socket.getaddrinfo>"),)

ROW_ROOTS: dict[str, tuple[tuple[str, str], ...]] = {
    "parse": (
        ("mainframe_rag/ingest/run_ingest.py", "parse_walked"),
        ("mainframe_rag/ingest/run_ingest.py", "read_walked_text"),
        ("mainframe_rag/ingest/ibm_pdf.py", "_extract_page_texts"),
        ("mainframe_rag/ingest/chrome.py", "strip_chrome"),
        ("mainframe_rag/ingest/text_doc.py", "read_header"),
        ("mainframe_rag/ingest/corpus_scan.py", "private_verified_copy"),
    ),
    "classify": (
        ("mainframe_rag/ingest/classify.py", "classify"),
        ("mainframe_rag/ingest/classify.py", "is_table_block"),
    ),
    "chunk": (("mainframe_rag/ingest/chunk.py", "make_chunks"),),
    "sparse vectors": (("mainframe_rag/ingest/embed.py", "sparse"),),
    "first use: BM25 model load": (("mainframe_rag/ingest/embed.py", "_bm25_model"),),
    "waiting on the gateway": _SOCKET,
    "dense request client work": (("mainframe_rag/ingest/embed.py", "dense"),),
    "embed text and batch prep": (("mainframe_rag/ingest/embed.py", "embed_batch"),),
    "worker other": (("mainframe_rag/ingest/run_ingest.py", "_parse_one"),),
}
# row -> rows whose time sits inside it and is reported on their own line.
NESTED: dict[str, tuple[str, ...]] = {
    "chunk": ("classify",),
    "sparse vectors": ("first use: BM25 model load",),
    "dense request client work": ("waiting on the gateway",),
    "embed text and batch prep": ("dense request client work", "sparse vectors"),
    "worker other": ("parse", "chunk", "embed text and batch prep"),
}
WORKER_ROWS = tuple(ROW_ROOTS)
# Report rows. The worker rows come from the merged worker profiles; "upsert call" is the
# product's own upsert timer (summed over upsert streams) less the store double's own time;
# the parent's main-thread CPU covers planning, completion checks and publication.
TABLE_ROWS = (
    "parse",
    "classify",
    "chunk",
    "sparse vectors",
    "waiting on the gateway",
    "upsert call",
    "everything else",
)
EVERYTHING_ELSE = (
    "dense request client work",
    "embed text and batch prep",
    "first use: BM25 model load",
    "worker other",
    "parent: publication content seal",
    "parent main thread CPU, other",
    "store double",
)


def _match(key: tuple[str, int, str], roots: Iterable[tuple[str, str]]) -> bool:
    path, _line, name = key
    return any(name == want and (path == "~" if suffix == "~" else path.endswith(suffix))
               for suffix, want in roots)


def entered_seconds(stats: dict, roots: Iterable[tuple[str, str]]) -> float:
    """Seconds inside the root set, counted on entry from outside it (no double count when one
    root calls another). A root with no recorded caller started the profile: its own total."""
    roots = tuple(roots)
    members = {key for key in stats if _match(key, roots)}
    total = 0.0
    for key in members:
        _cc, _nc, _tt, cum, callers = stats[key]
        if not callers:
            total += cum
            continue
        total += sum(record[3] for caller, record in callers.items() if caller not in members)
    return total


def exclusive_rows(stats: dict) -> dict[str, float]:
    """Each ROW_ROOTS row less the rows NESTED inside it."""
    raw = {row: entered_seconds(stats, roots) for row, roots in ROW_ROOTS.items()}
    return {row: max(0.0, raw[row] - sum(raw[n] for n in NESTED.get(row, ()))) for row in raw}


def stage_table(worker_rows: dict[str, float], *, upsert_s: float, store_s: float,
                parent_cpu_s: float, seal_cpu_s: float = 0.0) -> dict:
    """The fixed table from exclusive worker rows (a profile's or the timers'): seconds, share
    of the summed work and the everything-else breakdown."""
    other = {
        "dense request client work": worker_rows["dense request client work"],
        "embed text and batch prep": worker_rows["embed text and batch prep"],
        "first use: BM25 model load": worker_rows["first use: BM25 model load"],
        "worker other": worker_rows["worker other"],
        "parent: publication content seal": seal_cpu_s,
        "parent main thread CPU, other": max(0.0, parent_cpu_s - seal_cpu_s),
        "store double": store_s,
    }
    seconds = {
        "parse": worker_rows["parse"],
        "classify": worker_rows["classify"],
        "chunk": worker_rows["chunk"],
        "sparse vectors": worker_rows["sparse vectors"],
        "waiting on the gateway": worker_rows["waiting on the gateway"],
        "upsert call": max(0.0, upsert_s - store_s),
        "everything else": sum(other.values()),
    }
    total = sum(seconds.values())
    rows = [
        {"stage": row, "seconds": round(seconds[row], 4),
         "share": round(seconds[row] / total, 4) if total else 0.0}
        for row in TABLE_ROWS
    ]
    breakdown = [{"row": row, "seconds": round(other[row], 4)} for row in EVERYTHING_ELSE]
    local = total - seconds["waiting on the gateway"]
    return {"rows": rows, "everything_else": breakdown, "total_s": round(total, 4),
            "local_s": round(local, 4)}


def top_functions(stats: dict, n: int = 15) -> list[dict]:
    ranked = sorted(stats.items(), key=lambda item: item[1][3], reverse=True)
    return [
        {"function": f"{_short(path)}:{line}:{name}", "calls": nc, "cum_s": round(cum, 4),
         "self_s": round(tt, 4)}
        for (path, line, name), (_cc, nc, tt, cum, _callers) in ranked[:n]
    ]


def top_local_functions(stats: dict, n: int = 3) -> list[dict]:
    """By self time, leaving out the gateway's socket waits and the profiler's own wrapper."""
    ranked = sorted(
        ((key, value) for key, value in stats.items()
         if not _match(key, _SOCKET) and "disable' of '_lsprof" not in key[2]),
        key=lambda item: item[1][2], reverse=True)
    return [{"function": f"{_short(k[0])}:{k[1]}:{k[2]}", "self_s": round(v[2], 4),
             "cum_s": round(v[3], 4)} for k, v in ranked[:n]]


def _short(path: str) -> str:
    for marker in ("site-packages/", "src/", "lib/python"):
        if marker in path:
            return path.split(marker, 1)[1]
    return path


# ---------------------------------------------------------------------------------------------
# Generated documents: original text, varied per document and page (never only the metadata).
# ---------------------------------------------------------------------------------------------
_WORDS = (
    "valve", "controller", "ledger", "spool", "relay", "buffer", "cadence", "routine",
    "operator", "console", "setting", "record", "channel", "queue", "member", "library",
    "volume", "extent", "catalog", "limit", "interval", "request", "response", "restart",
    "status", "counter", "window", "pointer", "segment", "marker", "invented", "sample",
    "harbour", "lantern", "quarry", "meadow", "ember", "thistle", "copper", "orchard",
    "compares", "stores", "keeps", "rejects", "writes", "reads", "selects", "releases",
    "moves", "waits", "checks",
)


def _sentence(rng: random.Random) -> str:
    words = [rng.choice(_WORDS) for _ in range(rng.randint(8, 18))]
    return " ".join(words).capitalize() + "."


def _paragraph(rng: random.Random, sentences: int) -> str:
    return " ".join(_sentence(rng) for _ in range(sentences))


def _page_text(rng: random.Random, doc: int, page: int, message_id: str | None) -> str:
    parts: list[str] = []
    if message_id:
        parts += [f"{message_id} INVENTED CONDITION {rng.randint(10, 99)} REPORTED",
                  "Explanation: " + _paragraph(rng, 4),
                  "System action: " + _paragraph(rng, 2),
                  "Operator response: " + _paragraph(rng, 2)]
    else:
        parts += [_paragraph(rng, 8), _paragraph(rng, 6)]
    kind = (doc + page) % 4
    if kind == 1:
        parts.append("\n".join(
            [f"//ZZ{doc:03d}{page:02d} JOB (ACCT),'PROFILE',CLASS=A",
             f"//STEP{page:02d}  EXEC PGM=ZZUTIL{rng.randint(1, 9)}",
             f"//SYSIN    DD DSN=ZZ.SAMPLE.D{doc:03d}.P{page:02d},DISP=SHR",
             "//SYSPRINT DD SYSOUT=*"]))
    elif kind == 2:
        rows = [f"{rng.choice(_WORDS):<12}{rng.randint(1, 999):>6}   {rng.choice(_WORDS)}"
                for _ in range(6)]
        table = "\n".join(rows)
        parts.append(f"Table {page}. Invented settings\n\nName        Value   Meaning\n{table}")
    parts += [_paragraph(rng, 7), _paragraph(rng, 7)]
    return "\n\n".join(parts)


def generate_corpus(directory: Path, docs: int, pages: int, seed: int = 0) -> list[Path]:
    """The given number of PDFs, each of the given pages: a title page, chapters of five pages,
    message entries with ids of their own, a JCL-like block and a table on some pages, running
    header and footer lines (chrome). Text comes from a seeded generator, so bodies differ."""
    import pymupdf

    directory.mkdir(parents=True, exist_ok=True)
    out: list[Path] = []
    for d in range(docs):
        rng = random.Random(f"{seed}:{d}")
        doc_id = f"ZZ90-{d:04d}-00"
        title = f"Invented Controller Reference {d}"
        pdf = pymupdf.open()
        toc: list[list] = []
        for p in range(pages):
            if p == 0:
                text = f"{title}\n{doc_id}\n\nGenerated for profiling only. " + _paragraph(rng, 3)
            else:
                chapter = (p - 1) // 5 + 1
                if (p - 1) % 5 == 0:
                    toc.append([1, f"Chapter {chapter}. Invented topic {rng.choice(_WORDS)}", p + 1])
                message_id = f"ZZM{d:03d}{p:02d}I" if chapter % 2 == 0 else None
                if message_id:
                    toc.append([2, message_id, p + 1])
                text = _page_text(rng, d, p, message_id)
            page = pdf.new_page()
            w, h = page.rect.width, page.rect.height
            if page.insert_textbox(pymupdf.Rect(50, 55, w - 50, h - 60), text, fontsize=8) < 0:
                raise RuntimeError("generated page text does not fit its page")
            page.insert_textbox(pymupdf.Rect(60, 25, w - 60, 45), f"{doc_id} {title}", fontsize=7)
            page.insert_textbox(pymupdf.Rect(60, h - 50, w - 60, h - 30), f"Page {p + 1}", fontsize=7)
        if toc:
            pdf.set_toc(toc)
        path = directory / f"{doc_id}.pdf"
        pdf.save(path)
        pdf.close()
        out.append(path)
    return out


# ---------------------------------------------------------------------------------------------
# The gateway stand-in: scripts/mock_vllm.py's handler in a child process, with a fixed added
# delay per embed request and a fixed vector, so the stand-in's own work stays small.
# ---------------------------------------------------------------------------------------------
def _load_mock(dim: int):
    previous = os.environ.get("MOCK_DIM")
    os.environ["MOCK_DIM"] = str(dim)
    try:
        spec = importlib.util.spec_from_file_location("devtools_mock_vllm", MOCK_PATH)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        if previous is None:
            os.environ.pop("MOCK_DIM", None)
        else:
            os.environ["MOCK_DIM"] = previous
    return mod


def gateway_server(delay_ms: float, dim: int) -> ThreadingHTTPServer:
    mod = _load_mock(dim)
    vector = json.dumps([round(1.0 / dim ** 0.5, 6)] * dim)
    counts = {"embed_requests": 0, "embed_inputs": 0}
    lock = threading.Lock()

    class Handler(mod.Handler):
        def _embeddings(self) -> None:
            req = self._read_json()
            if req is None:
                return
            inputs = req.get("input")
            inputs = [inputs] if isinstance(inputs, str) else list(inputs or [])
            with lock:
                counts["embed_requests"] += 1
                counts["embed_inputs"] += len(inputs)
            if delay_ms > 0:
                time.sleep(delay_ms / 1000.0)
            data = ",".join(
                f'{{"object":"embedding","index":{i},"embedding":{vector}}}'
                for i in range(len(inputs)))
            self._send(200, f'{{"object":"list","model":"mock-embed","data":[{data}]}}')

        def do_GET(self) -> None:
            if self.path == "/devtools/stats":
                with lock:
                    body = {**counts, "cpu_s": round(time.process_time(), 4)}
                self._send(200, body)
            else:
                super().do_GET()

        def log_message(self, fmt: str, *args) -> None:
            return

    return ThreadingHTTPServer(("127.0.0.1", 0), Handler)


def _serve_gateway(delay_ms: float, dim: int, port_file: Path) -> None:
    server = gateway_server(delay_ms, dim)
    port_file.write_text(str(server.server_address[1]))
    server.serve_forever()


def gateway_stats(url: str) -> dict:
    with urllib.request.urlopen(f"{url}/devtools/stats", timeout=10) as resp:
        return json.loads(resp.read())


# ---------------------------------------------------------------------------------------------
# The store double: tests/helpers_ingest_local.PointStore with alias and snapshot operations
# (as the publication suite's double has them), every call timed so its own cost is reported.
# ---------------------------------------------------------------------------------------------
def make_store(dim: int):
    from tests.helpers_ingest_local import PointStore

    class TimedStore(PointStore):
        def __init__(self) -> None:
            super().__init__(dim, exists=False)
            self.snapshots: dict[str, dict[str, list]] = {}
            self._snap = 0
            self.seconds = 0.0
            self._lock = threading.Lock()

        def update_collection_aliases(self, ops):
            for op in ops:
                delete = getattr(op, "delete_alias", None)
                create = getattr(op, "create_alias", None)
                if delete is not None:
                    self.aliases.pop(delete.alias_name, None)
                elif create is not None:
                    self.aliases[create.alias_name] = create.collection_name
            return True

        def create_snapshot(self, collection, *, wait=True):
            self._snap += 1
            name = f"{collection}-snap{self._snap}.snapshot"
            self.snapshots.setdefault(collection, {})[name] = list(self.collections[collection])
            return SimpleNamespace(name=name)

        def recover_snapshot(self, collection, location, *, priority=None, wait=True):
            src, snap = location.split("/")[-2:]
            self.collections[collection] = list(self.snapshots[src][snap])
            return True

    def timed(fn: Callable) -> Callable:
        def wrapper(self, *args, **kwargs):
            started = time.perf_counter()
            try:
                return fn(self, *args, **kwargs)
            finally:
                with self._lock:
                    self.seconds += time.perf_counter() - started
        return wrapper

    for name in ("get_aliases", "collection_exists", "get_collection", "create_collection",
                 "delete_collection", "create_payload_index", "update_collection", "scroll",
                 "retrieve", "upsert", "delete", "update_collection_aliases", "create_snapshot",
                 "recover_snapshot"):
        setattr(TimedStore, name, timed(getattr(TimedStore, name)))
    return TimedStore()


# ---------------------------------------------------------------------------------------------
# Worker side: run_ingest submits _parse_one by its module-level name, so the parent points
# that name at _profiled_parse_one; a spawned worker imports this module and calls the original.
# ---------------------------------------------------------------------------------------------
PASSES = ("plain", "timers", "cprofile", "tracemalloc")
_ENV_MODE = "DEVTOOLS_PROFILE_MODE"
_ENV_DIR = "DEVTOOLS_PROFILE_DIR"
_worker: dict = {}


def _original_parse_one():
    from mainframe_rag.ingest import run_ingest

    original = _worker.get("original")
    if original is None:
        original = run_ingest._parse_one
        if original is _profiled_parse_one:
            original = _worker["parent_original"]
        _worker["original"] = original
    return original


class _StageFrames:
    """Exclusive seconds per stage (a frame's time less its child frames'), and with memory the
    Python-heap peak per stage under tracemalloc (a nested peak also counts for its callers).
    The frames wrap the same functions ROW_ROOTS names, so both passes share one mapping."""

    def __init__(self, memory: bool) -> None:
        self.memory = memory
        self.open: list[list] = []  # [stage, started, child_seconds, heap_at_start, heap_peak]
        self.seconds: dict[str, float] = {}
        self.peaks: dict[str, int] = {}

    def _fold(self) -> None:
        peak = tracemalloc.get_traced_memory()[1]
        for frame in self.open:
            frame[4] = max(frame[4], peak)
        tracemalloc.reset_peak()

    def wrap(self, stage: str, fn: Callable) -> Callable:
        def wrapper(*args, **kwargs):
            if self.memory:
                self._fold()
            heap = tracemalloc.get_traced_memory()[0] if self.memory else 0
            frame = [stage, time.perf_counter(), 0.0, heap, 0]
            self.open.append(frame)
            try:
                return fn(*args, **kwargs)
            finally:
                if self.memory:
                    self._fold()
                    self.peaks[stage] = max(self.peaks.get(stage, 0), frame[4] - frame[3])
                self.open.pop()
                elapsed = time.perf_counter() - frame[1]
                self.seconds[stage] = self.seconds.get(stage, 0.0) + elapsed - frame[2]
                if self.open:
                    self.open[-1][2] += elapsed
        return wrapper


def _install_frames(memory: bool) -> tuple[_StageFrames, Callable[[], None]]:
    """Wrap the ROW_ROOTS functions in this process; returns the frames and an undo."""
    import httpx2

    from mainframe_rag.ingest import chunk as chunk_mod
    from mainframe_rag.ingest import embed as embed_mod
    from mainframe_rag.ingest import run_ingest

    frames = _StageFrames(memory)
    targets = [
        *((run_ingest, name, "parse") for name in (
            "parse_walked", "read_walked_text", "strip_chrome", "_extract_page_texts",
            "read_header", "private_verified_copy")),
        (run_ingest, "make_chunks", "chunk"),
        (run_ingest, "embed_batch", "embed text and batch prep"),
        (chunk_mod, "classify", "classify"),
        (chunk_mod, "is_table_block", "classify"),
        (embed_mod.VllmEmbedder, "sparse", "sparse vectors"),
        (embed_mod, "_bm25_model", "first use: BM25 model load"),
        (embed_mod.VllmEmbedder, "dense", "dense request client work"),
        (httpx2.Client, "post", "waiting on the gateway"),
    ]
    undo = [(owner, name, owner.__dict__[name]) for owner, name, _stage in targets]
    for owner, name, stage in targets:
        setattr(owner, name, frames.wrap(stage, owner.__dict__[name]))
    if memory:
        tracemalloc.start()

    def restore() -> None:
        for owner, name, original in undo:
            setattr(owner, name, original)
        if memory:
            tracemalloc.stop()

    return frames, restore


def _profiled_parse_one(task):
    mode = os.environ.get(_ENV_MODE, "plain")
    out = Path(os.environ[_ENV_DIR])
    original = _original_parse_one()
    pid = os.getpid()
    state = _worker.setdefault("state", {"docs": 0, "seconds": []})
    if mode in ("timers", "tracemalloc") and "frames" not in _worker:
        _worker["frames"] = _install_frames(memory=mode == "tracemalloc")[0]
    frames = _worker.get("frames")
    if frames is not None:
        original = frames.wrap("worker other", original)
    profile = _worker.get("profile")
    if mode == "cprofile" and profile is None:
        profile = _worker["profile"] = cProfile.Profile()
    started = time.perf_counter()
    try:
        if profile is not None:
            profile.enable()
        try:
            return original(task)
        finally:
            if profile is not None:
                profile.disable()
    finally:
        state["docs"] += 1
        state["seconds"].append(round(time.perf_counter() - started, 4))
        # A worker may be stopped without an exit hook: write after every document.
        if profile is not None:
            profile.dump_stats(out / f"worker-{pid}.prof")
        record = {
            "pid": pid,
            "docs": state["docs"],
            "doc_seconds": state["seconds"],
            "maxrss_kb": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
            "stage_peak_bytes": dict(frames.peaks) if frames else {},
            "stage_seconds": dict(frames.seconds) if frames else {},
        }
        (out / f"worker-{pid}.json").write_text(json.dumps(record))


# ---------------------------------------------------------------------------------------------
# One pass
# ---------------------------------------------------------------------------------------------
class _DoneCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.done: dict | None = None

    def emit(self, record: logging.LogRecord) -> None:
        try:
            payload = json.loads(record.getMessage())
        except (ValueError, TypeError):
            return
        if isinstance(payload, dict) and payload.get("action") == "done":
            self.done = payload


def _env(gateway_url: str, dim: int, bm25_cache: str, workdir: Path) -> dict[str, str]:
    return {
        "EMBED_MODE": "vllm",
        "EMBED_BASE_URL": f"{gateway_url}/v1",
        "EMBED_MODEL": "mock-embed",
        "EMBED_MODEL_REVISION": "mock-rev",
        "DENSE_DIM": str(dim),
        "BM25_CACHE_DIR": bm25_cache,
        "QDRANT_COLLECTION": COLLECTION,
        "QDRANT_URL": os.environ.get("QDRANT_SIM_URL") or "http://127.0.0.1:9",
        "CONTEXTUAL_EMBED_ENABLED": "false",
        "INGEST_PARSE_TMP_DIR": str(workdir / "parse-tmp"),
        "ORT_DISABLE_TELEMETRY": "1",
        "LOG_LEVEL": "INFO",
        "OTEL_EXPORTER_OTLP_ENDPOINT": "",
    }


def run_pass(name: str, corpus: Path, out: Path, *, workers: int, mode: str, store_dim: int,
             gateway_url: str, parse_in_threads: bool = False) -> dict:
    """One real ingest of the corpus into a fresh store and inventory, instrumented by mode."""
    from mainframe_rag.ingest import run_ingest

    # The importable module, not __main__: spawned workers resolve the patched name by module.
    this = importlib.import_module("tests.devtools.profile_ingest")
    if parse_in_threads and mode == "cprofile":
        raise ValueError("the cprofile pass needs worker processes (one profiler per process)")
    workdir = out / f"pass-{name}"
    workdir.mkdir(parents=True, exist_ok=False)
    os.environ[_ENV_MODE] = mode
    os.environ[_ENV_DIR] = str(workdir)
    real_server = bool(os.environ.get("QDRANT_SIM_URL"))
    store = None if real_server else make_store(store_dim)
    saved = {name_: getattr(run_ingest, name_) for name_ in
             ("_parse_one", "_upsert_one", "_get_qdrant", "_worker_qdrant", "_worker_embedder",
              "_worker_settings", "ProcessPoolExecutor")}
    from mainframe_rag.ingest import seal as seal_mod

    saved_digest = seal_mod._collection_digest
    seal_timer = {"cpu_s": 0.0}

    def timed_digest(*args, **kwargs):
        # The publication's content seal reads and hashes every stored point on the main thread.
        cpu = time.thread_time()
        try:
            return saved_digest(*args, **kwargs)
        finally:
            seal_timer["cpu_s"] += time.thread_time() - cpu

    seal_mod._collection_digest = timed_digest
    upsert_timer = {"seconds": 0.0, "calls": 0}
    upsert_lock = threading.Lock()
    original_upsert = saved["_upsert_one"]

    def timed_upsert(*args, **kwargs):
        # The same span as the product's own upsert timer, unrounded (its summary rounds to 0.1 s).
        started_ = time.perf_counter()
        try:
            return original_upsert(*args, **kwargs)
        finally:
            with upsert_lock:
                upsert_timer["seconds"] += time.perf_counter() - started_
                upsert_timer["calls"] += 1

    run_ingest._upsert_one = timed_upsert
    this._worker["parent_original"] = saved["_parse_one"]
    run_ingest._parse_one = this._profiled_parse_one
    run_ingest._worker_qdrant = None
    run_ingest._worker_embedder = None
    run_ingest._worker_settings = None
    if store is not None:
        run_ingest._get_qdrant = lambda settings: store
    if parse_in_threads:
        from concurrent.futures import ThreadPoolExecutor

        run_ingest.ProcessPoolExecutor = (
            lambda max_workers, mp_context: ThreadPoolExecutor(max_workers=max_workers))
    restore_frames = None
    if parse_in_threads and mode in ("timers", "tracemalloc"):
        # Parse threads share this process: wrap once here and undo after the pass.
        this._worker["frames"], restore_frames = _install_frames(memory=mode == "tracemalloc")
    capture = _DoneCapture()
    logger = logging.getLogger("ingest")
    logger.addHandler(capture)
    gw_before = gateway_stats(gateway_url)
    progress = workdir / "inventory.jsonl"
    cpu0 = time.thread_time()
    started = time.perf_counter()
    try:
        rc = run_ingest.main(["--src", str(corpus), "--progress", str(progress),
                              "--workers", str(workers)])
    finally:
        wall = time.perf_counter() - started
        parent_cpu = time.thread_time() - cpu0
        logger.removeHandler(capture)
        for key, value in saved.items():
            setattr(run_ingest, key, value)
        seal_mod._collection_digest = saved_digest
        if restore_frames is not None:
            restore_frames()
        if parse_in_threads:
            this._worker.clear()
    gw_after = gateway_stats(gateway_url)
    records = [json.loads(line) for line in progress.read_text().splitlines() if line.strip()]
    stored = _stored_points(store) if store is not None else None
    result = {
        "mode": mode,
        "rc": rc,
        "wall_s": round(wall, 3),
        "parent_main_thread_cpu_s": round(parent_cpu, 3),
        "parent_content_seal_cpu_s": round(seal_timer["cpu_s"], 3),
        "product": capture.done,
        "documents": len(records),
        "statuses": sorted({r.get("status") for r in records}),
        "pages": sum(r.get("pages", 0) for r in records),
        "chunks": sum(r.get("chunks", 0) for r in records),
        "points_stored": stored,
        "store_double_s": round(store.seconds, 4) if store is not None else None,
        "upsert_call_s": round(upsert_timer["seconds"], 4),
        "upsert_calls": upsert_timer["calls"],
        "gateway": {
            "embed_requests": gw_after["embed_requests"] - gw_before["embed_requests"],
            "embed_inputs": gw_after["embed_inputs"] - gw_before["embed_inputs"],
            "stand_in_cpu_s": round(gw_after["cpu_s"] - gw_before["cpu_s"], 3),
        },
        "doc_seconds_product": [r.get("seconds") for r in records],
        "workers": [json.loads(p.read_text()) for p in sorted(workdir.glob("worker-*.json"))],
    }
    result["pages_per_s"] = round(result["pages"] / wall, 2) if wall else 0.0
    _require_complete(result)
    if mode == "cprofile":
        profiles = sorted(str(p) for p in workdir.glob("worker-*.prof"))
        stats = pstats.Stats(*profiles).stats if profiles else {}
        result["stage_table"] = stage_table(
            exclusive_rows(stats), upsert_s=upsert_timer["seconds"],
            store_s=store.seconds if store is not None else 0.0, parent_cpu_s=parent_cpu,
            seal_cpu_s=seal_timer["cpu_s"])
        result["top_functions"] = top_functions(stats)
        result["top_local_self_time"] = top_local_functions(stats)
        result["worker_profiles"] = len(profiles)
    if mode == "timers":
        summed = dict.fromkeys(WORKER_ROWS, 0.0)
        for worker in result["workers"]:
            for row, seconds in worker["stage_seconds"].items():
                summed[row] += seconds
        result["stage_table"] = stage_table(
            summed, upsert_s=upsert_timer["seconds"],
            store_s=store.seconds if store is not None else 0.0, parent_cpu_s=parent_cpu,
            seal_cpu_s=seal_timer["cpu_s"])
    return result


def _stored_points(store) -> int:
    physical = store.aliases.get(COLLECTION, COLLECTION)
    return len(store.collections.get(physical, []))


def _require_complete(result: dict) -> None:
    """A report counts only a run whose every document was embedded and stored."""
    problems = []
    if result["rc"] != 0:
        problems.append(f"ingest exit code {result['rc']}")
    if result["statuses"] != ["upserted"]:
        problems.append(f"document statuses {result['statuses']}")
    if result["points_stored"] is not None and result["points_stored"] != result["chunks"]:
        problems.append(f"{result['points_stored']} points stored for {result['chunks']} chunks")
    if result["gateway"]["embed_inputs"] != result["chunks"]:
        problems.append(f"{result['gateway']['embed_inputs']} embed inputs for "
                        f"{result['chunks']} chunks")
    if problems:
        raise RuntimeError("the profiled ingest did not do the work: " + "; ".join(problems))


# ---------------------------------------------------------------------------------------------
# Host facts and limits
# ---------------------------------------------------------------------------------------------
def host_sample() -> dict:
    load = Path("/proc/loadavg").read_text().split()[:3]
    mem = 0
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable:"):
            mem = int(line.split()[1])
    return {"loadavg": [float(x) for x in load], "mem_available_kb": mem,
            "at": time.strftime("%Y-%m-%dT%H:%M:%S")}


LIMITS = (
    (
        "Generated documents are not manual-shaped: stage shares transfer, absolute pages per second "
        "do not."
    ),
    (
        "The store is a double unless QDRANT_SIM_URL is set: the upsert row is the client's work "
        "only, not a server's; a real-server run is a later addition."
    ),
    (
        "The stand-in gateway's delay is fixed, not a model's; it returns one fixed vector, so its "
        "own work is small and the delay-0 gateway row is local transport plus the stand-in."
    ),
    (
        "One shared host: compare figures only with the load average recorded beside them; a figure "
        "taken above a load of half the CPU count is marked under_load."
    ),
    (
        "Stage seconds are summed over worker processes (process-seconds of work), not wall time; "
        "the cprofile pass runs slower than the plain one (overhead factor in the report)."
    ),
    (
        "Parent-side figures are timers, not a profile: cProfile on CPython 3.14 misattributes "
        "concurrent threads, and the upsert streams are threads."
    ),
    (
        "tracemalloc peaks are the Python heap only; maxrss_kb is the whole worker (native memory "
        "included) and is a high-water mark over the worker's life."
    ),
)


def _mapping_for_report() -> dict:
    return {
        "roots": {row: [f"{s}:{n}" for s, n in roots] for row, roots in ROW_ROOTS.items()},
        "nested": NESTED,
        "table_rows": TABLE_ROWS,
        "everything_else": EVERYTHING_ELSE,
        "rule": ("row seconds = time inside the row's roots entered from outside them, less "
                 "the rows nested in it; upsert call = a timer around run_ingest._upsert_one (the "
                 "product's upsert span, summed over streams) less the store double's own time; "
                 "parent rows = main-thread CPU of run_ingest.main, the content seal "
                 "(seal._collection_digest) on a line of its own"),
        "timers": ("the timers pass wraps the same roots with a perf_counter frame (a frame's "
                   "time less its child frames'); its gateway row wraps httpx2.Client.post, so "
                   "it holds the client's HTTP framing as well as the socket wait the profile "
                   "row holds"),
    }


def _corpus_digest(paths: list[Path]) -> str:
    h = hashlib.sha256()
    for path in paths:
        h.update(path.name.encode())
        h.update(hashlib.sha256(path.read_bytes()).digest())
    return h.hexdigest()[:16]


def _refuse_inside_repo(out: Path) -> None:
    resolved = out.resolve()
    if resolved == REPO_ROOT or REPO_ROOT in resolved.parents:
        raise SystemExit(f"--out must be outside the repository ({REPO_ROOT})")


def _default_bm25() -> str | None:
    for name in ("BM25_CACHE_DIR", "SIM_BM25_CACHE_DIR"):
        if os.environ.get(name):
            return os.environ[name]
    return None


def profile(args: argparse.Namespace, *, parse_in_threads: bool = False,
            passes: tuple[str, ...] = PASSES) -> dict:
    out: Path = args.out
    _refuse_inside_repo(out)
    out.mkdir(parents=True, exist_ok=True)
    host_start = host_sample()
    corpus = out / "corpus"
    paths = generate_corpus(corpus, args.docs, args.pages, seed=args.seed)
    bm25 = args.bm25_cache or _default_bm25()
    if not bm25:
        raise SystemExit("--bm25-cache (or BM25_CACHE_DIR / SIM_BM25_CACHE_DIR) is required: "
                         "sparse vectors use the pinned local weights, nothing is downloaded")
    server: ThreadingHTTPServer | None = None
    child: subprocess.Popen | None = None
    if parse_in_threads:
        server = gateway_server(args.gateway_delay_ms, args.dense_dim)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_address[1]}"
    else:
        port_file = out / "gateway.port"
        port_file.unlink(missing_ok=True)
        child = subprocess.Popen(
            [sys.executable, "-m", "tests.devtools.profile_ingest", "--serve-gateway",
             "--gateway-delay-ms", str(args.gateway_delay_ms), "--dense-dim", str(args.dense_dim),
             "--port-file", str(port_file)],
            cwd=REPO_ROOT, stdin=subprocess.DEVNULL)
        deadline = time.monotonic() + 30
        while not port_file.exists() or not port_file.read_text():
            if child.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError("the gateway stand-in did not start")
            time.sleep(0.05)
        url = f"http://127.0.0.1:{port_file.read_text()}"
    env = _env(url, args.dense_dim, bm25, out)
    saved_env = {k: os.environ.get(k) for k in (*env, _ENV_MODE, _ENV_DIR)}
    os.environ.update(env)
    results: dict[str, dict] = {}
    try:
        for name in passes:
            results[name] = run_pass(
                name, corpus, out, workers=args.workers, mode=name, store_dim=args.dense_dim,
                gateway_url=url, parse_in_threads=parse_in_threads)
    finally:
        for key, value in saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        if server is not None:
            server.shutdown()
            server.server_close()
        if child is not None:
            child.terminate()
            child.wait(timeout=10)
    host_end = host_sample()
    import mainframe_rag

    cpus = os.cpu_count() or 1
    under_load = max(host_start["loadavg"][0], host_end["loadavg"][0]) > cpus / 2
    report = {
        "tool": "profile_ingest",
        "settings": {"docs": args.docs, "pages": args.pages, "workers": args.workers,
                     "gateway_delay_ms": args.gateway_delay_ms, "dense_dim": args.dense_dim,
                     "seed": args.seed, "parse_in_threads": parse_in_threads,
                     "store": "real server" if os.environ.get("QDRANT_SIM_URL") else "double"},
        "corpus_digest": _corpus_digest(paths),
        "host": {"cpus": cpus, "start": host_start, "end": host_end, "under_load": under_load,
                 "python": sys.version.split()[0], "mainframe_rag": mainframe_rag.__file__},
        "passes": results,
        "summary": _summary(results),
        "stage_mapping": _mapping_for_report(),
        "limits": LIMITS,
    }
    (out / "report.json").write_text(json.dumps(report, indent=2))
    return report


def _summary(results: dict) -> dict:
    summary: dict = {}
    plain = results.get("plain")
    if plain:
        summary["pages_per_s"] = plain["pages_per_s"]
        summary["wall_s"] = plain["wall_s"]
        summary["embed_requests"] = plain["gateway"]["embed_requests"]
        summary["chunks"] = plain["chunks"]
    for name in ("timers", "cprofile"):
        measured = results.get(name)
        if not measured:
            continue
        table = measured["stage_table"]
        summary[f"stage_share_{name}"] = {r["stage"]: r["share"] for r in table["rows"]}
        summary[f"local_ms_per_page_{name}"] = round(
            1000 * table["local_s"] / max(1, measured["pages"]), 3)
        if plain:
            summary[f"overhead_factor_{name}"] = round(measured["wall_s"] / plain["wall_s"], 2)
    peaks = [w["maxrss_kb"] for r in results.values() for w in r["workers"]]
    if peaks:
        summary["worker_maxrss_kb_max"] = max(peaks)
    mem = results.get("tracemalloc")
    if mem:
        stage_peaks: dict[str, int] = {}
        for w in mem["workers"]:
            for stage, peak in w["stage_peak_bytes"].items():
                stage_peaks[stage] = max(stage_peaks.get(stage, 0), peak)
        summary["stage_python_heap_peak_bytes"] = stage_peaks
    if plain and plain["doc_seconds_product"]:
        summary["doc_seconds_median"] = statistics.median(plain["doc_seconds_product"])
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--docs", type=int, default=2)
    parser.add_argument("--pages", type=int, default=1)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--gateway-delay-ms", type=float, default=0.0)
    parser.add_argument("--dense-dim", type=int, default=4096,
                        help="vector size the stand-in returns (default: the shipped DENSE_DIM)")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--bm25-cache", default=None)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--passes", default=",".join(PASSES))
    parser.add_argument("--serve-gateway", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--port-file", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.serve_gateway:
        _serve_gateway(args.gateway_delay_ms, args.dense_dim, args.port_file)
        return 0
    if args.out is None:
        parser.error("--out is required")
    report = profile(args, passes=tuple(p for p in args.passes.split(",") if p))
    print(json.dumps({"report": str(args.out / "report.json"), "summary": report["summary"]},
                     indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
