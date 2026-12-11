"""Where an ingest run spends its time outside the embedding calls, on generated documents.

    python -m tests.devtools.profile_ingest --docs N --pages P [--gateway-delay-ms D]
        [--workers W] [--bm25-cache DIR] [--passes plain,timers,cprofile,tracemalloc] --out DIR

Generates N original documents of P pages, then runs the real ingest control path
(run_ingest.main, not --dry-run) once per pass, each into a fresh store and inventory:

1. plain: no instrumentation; wall seconds and pages per second come from this pass.
2. timers: a perf_counter frame around every STAGE_MAP entry in each worker; the stage table and
   its shares come from this pass (its overhead is about 1x).
3. cprofile: each worker runs its documents under cProfile; used only to name the functions
   inside a row, beside each row's inflation over the timers pass.
4. tracemalloc: each worker traces the Python heap and records the peak of every stage.

Every pass also accounts for the parent's main thread by wall clock, so its rows add up to the
pass's wall time, with what no span holds shown as "in no row".

The dense embedder is the product's own HTTP client pointed at scripts/mock_vllm.py, served from
a child process; --gateway-delay-ms is the stand-in's added delay per embed request. Sparse
vectors are the product's local BM25 (the pinned weights; nothing is downloaded). The store is an
in-memory double of the Qdrant client, or a real server when QDRANT_SIM_URL is set.

report.json carries ids, counts, digests and timings only; the generated corpus stays under --out,
which must be a new or empty directory outside the repository. Nothing here ships: tests/ is in
no image.
"""

from __future__ import annotations

import argparse
import cProfile
import hashlib
import importlib
import importlib.util
import json
import logging
import marshal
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
from collections.abc import Callable
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[2]
MOCK_PATH = REPO_ROOT / "scripts" / "mock_vllm.py"
COLLECTION = "profile_ingest"

# ---------------------------------------------------------------------------------------------
# Stage mapping, one list for both passes. An entry names a live object (module, attribute path).
# The timers pass wraps that object wherever a mainframe_rag module holds it; the cProfile pass
# finds the same function by its code object (file, first line, name), so a function that moves
# to another file stays in its row. A row's seconds are the time spent inside its roots, counted
# on the calls that enter the root set from outside it, less the rows nested inside it.
# ---------------------------------------------------------------------------------------------
STAGE_MAP: tuple[tuple[str, str, str], ...] = (
    ("parse", "mainframe_rag.ingest.run_ingest", "parse_walked"),
    ("parse", "mainframe_rag.ingest.run_ingest", "read_walked_text"),
    ("parse", "mainframe_rag.ingest.run_ingest", "extract_page_texts_counted"),
    ("parse", "mainframe_rag.ingest.run_ingest", "strip_chrome"),
    ("parse", "mainframe_rag.ingest.run_ingest", "read_header"),
    ("parse", "mainframe_rag.ingest.run_ingest", "private_verified_copy"),
    ("classify", "mainframe_rag.ingest.chunk", "classify"),
    ("classify", "mainframe_rag.ingest.chunk", "is_table_block"),
    ("chunk", "mainframe_rag.ingest.run_ingest", "make_chunks"),
    ("sparse vectors", "mainframe_rag.ingest.embed", "VllmEmbedder.sparse"),
    ("first use: BM25 model load", "mainframe_rag.ingest.embed", "_bm25_model"),
    ("waiting on the gateway", "httpx2", "Client.post"),
    ("dense request client work", "mainframe_rag.ingest.embed", "VllmEmbedder.dense"),
    ("embed text and batch prep", "mainframe_rag.ingest.run_ingest", "embed_batch"),
    ("worker other", "mainframe_rag.ingest.run_ingest", "_parse_one"),
)
# Entries only text documents reach: idle on a PDF corpus, so not reported as stale.
IDLE_ON_PDF = frozenset({"read_walked_text", "read_header"})
# Rows that are a cost paid once per worker process: never ranked as a local hot spot.
ONE_TIME = ("first use: BM25 model load",)
# Rows that are waiting, not local work.
NOT_LOCAL = ("waiting on the gateway",)
# row -> rows whose time sits inside it and is reported on their own line.
NESTED: dict[str, tuple[str, ...]] = {
    "chunk": ("classify",),
    "sparse vectors": ("first use: BM25 model load",),
    "dense request client work": ("waiting on the gateway",),
    "embed text and batch prep": ("dense request client work", "sparse vectors"),
    "worker other": ("parse", "chunk", "embed text and batch prep"),
}
WORKER_ROWS = tuple(dict.fromkeys(row for row, _module, _attr in STAGE_MAP))
# Report rows. The worker rows come from the timers pass; "upsert call" is a timer around the
# product's upsert (summed over upsert streams) less the store double's own time; the parent's
# main-thread CPU covers planning, completion checks and publication.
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
UNMAPPED_SHARE = 0.01

Key = tuple[str, int, str]


def _resolve(module: str, attr: str) -> tuple[object, str, object]:
    """(owner, name, object) for a mapping entry; ImportError or AttributeError when gone."""
    owner: object = importlib.import_module(module)
    obj = owner
    for part in attr.split("."):
        owner, obj = obj, getattr(obj, part)
    return owner, attr.rsplit(".", 1)[-1], obj


def unresolved(mapping=STAGE_MAP) -> list[str]:
    """The entries that no longer name a live object."""
    gone = []
    for _row, module, attr in mapping:
        try:
            _resolve(module, attr)
        except (ImportError, AttributeError):
            gone.append(f"{module}.{attr} (no such name)")
    return gone


def stale_mapping(mapping, gone: list[str], calls_by_pass: dict[str, dict[str, int]]) -> dict:
    """Entries that no longer resolve, and entries a pass that ran never called (the product no
    longer goes through the wrapped name). Text-only entries idle on a PDF corpus are listed
    apart."""
    stale = list(gone)
    idle = []
    for _row, module, attr in mapping:
        label = f"{module}.{attr}"
        if any(g.startswith(label + " ") for g in gone) or not calls_by_pass:
            continue
        missing = [name for name, calls in calls_by_pass.items() if not calls.get(label, 0)]
        if not missing:
            continue
        if attr in IDLE_ON_PDF and len(missing) == len(calls_by_pass):
            idle.append(label)
            continue
        stale.append(f"{label} (no call in the {', '.join(missing)} pass)")
    return {"stale": stale, "idle_on_this_corpus": idle}


def _local_rows(row_seconds: dict[str, float]) -> list[str]:
    """Rows that are local work, largest first: one-time loads and waits are left out."""
    return sorted((r for r in row_seconds if r not in ONE_TIME + NOT_LOCAL),
                  key=lambda r: row_seconds[r], reverse=True)


def functions_by_row(stats_by_row: dict[str, dict], row_seconds: dict[str, float], *,
                     per_row: int = 3) -> list[dict]:
    """Local rows in the order of row_seconds (the timers pass), each with the functions that hold
    most of its own profile's self time. A row's profile runs only while that row is the
    innermost one, so a function is named in the row that called it."""
    out = []
    for row in _local_rows(row_seconds):
        stats = stats_by_row.get(row, {})
        ranked = sorted(stats.items(), key=lambda kv: kv[1][2], reverse=True)
        out.append({"row": row, "row_seconds": round(row_seconds[row], 4), "functions": [
            {"function": _label(key), "self_s_cprofile": round(value[2], 4)}
            for key, value in ranked[:per_row] if value[2] > 0]})
    return out


def top_local_functions(ranked: list[dict], n: int = 3) -> list[dict]:
    """The leading function of each of the n largest local rows."""
    return [{"row": r["row"], **r["functions"][0]} for r in ranked if r["functions"]][:n]


def top_functions(stats_by_row: dict[str, dict], n: int = 15) -> list[dict]:
    """Self time over the local rows' profiles (cumulative time stops at row boundaries, so it
    is not ranked here); one-time loads and waits left out."""
    rows = []
    for row, stats in stats_by_row.items():
        if row in ONE_TIME + NOT_LOCAL:
            continue
        rows += [(value[2], value[1], row, key) for key, value in stats.items()]
    rows.sort(reverse=True)
    return [{"function": _label(key), "row": row, "calls": nc, "self_s_cprofile": round(tt, 4)}
            for tt, nc, row, key in rows[:n]]


def unmapped_functions(stats_by_row: dict[str, dict], total_s: float,
                       mapping=STAGE_MAP) -> list[dict]:
    """Functions that ran in no named row ("worker other" was the innermost frame) and hold more
    than UNMAPPED_SHARE of the pass's worker time, with the caller they were most called from."""
    roots = {attr.rsplit(".", 1)[-1] for row, _m, attr in mapping if row == "worker other"}
    out = []
    for key, value in stats_by_row.get("worker other", {}).items():
        tt, callers = value[2], value[4]
        if key[2] in roots or not total_s or tt / total_s <= UNMAPPED_SHARE:
            continue
        top = max(callers.items(), key=lambda kv: kv[1][2])[0] if callers else None
        out.append({"function": _label(key), "self_s_cprofile": round(tt, 4),
                    "called_from": _label(top) if top else None})
    return sorted(out, key=lambda r: r["self_s_cprofile"], reverse=True)


def stage_table(worker_rows: dict[str, float], *, upsert_s: float, store_s: float,
                parent_cpu_s: float, seal_cpu_s: float = 0.0) -> dict:
    """The fixed table from the timers pass's exclusive worker rows: seconds, share of the
    summed work and the everything-else breakdown."""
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


def parent_wall_account(wall_s: float, *, before_pool_s: float, pool_wall_s: float,
                        pool_cpu_s: float, seal_wall_s: float) -> dict:
    """The parent's main thread by wall clock: named spans, then what no span holds."""
    rows = {
        "start-up before the parse pool (settings, scan, plan)": before_pool_s,
        "parse pool phase: parent CPU (submit, collect, inventory)": pool_cpu_s,
        "parse pool phase: parent waiting on workers and upsert streams":
            max(0.0, pool_wall_s - pool_cpu_s),
        "publication: content seal": seal_wall_s,
    }
    named = sum(rows.values())
    rows["in no row"] = wall_s - named
    return {"wall_s": round(wall_s, 4), "rows_sum_s": round(named, 4),
            "rows": [{"row": k, "seconds": round(v, 4)} for k, v in rows.items()]}


def _label(key: Key) -> str:
    path, line, name = key
    return f"{_short(path)}:{line}:{name}"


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
    """Exclusive seconds per stage (a frame's time less its child frames'), calls per mapping
    entry, and optionally the Python-heap peak per stage under tracemalloc (a nested peak also
    counts for its callers) or one cProfile profile per stage, switched on only while that stage
    is the innermost frame. The frames wrap the STAGE_MAP entries: one mapping for every pass."""

    def __init__(self, memory: bool = False, profiles: bool = False) -> None:
        self.memory = memory
        self.profiles: dict[str, cProfile.Profile] | None = {} if profiles else None
        self.open: list[list] = []  # [stage, started, child_seconds, heap_at_start, heap_peak]
        self.seconds: dict[str, float] = {}
        self.peaks: dict[str, int] = {}
        self.calls: dict[str, int] = {}

    def _fold(self) -> None:
        peak = tracemalloc.get_traced_memory()[1]
        for frame in self.open:
            frame[4] = max(frame[4], peak)
        tracemalloc.reset_peak()

    def _switch(self, leave: str | None, enter: str | None) -> None:
        if self.profiles is None:
            return
        if leave is not None:
            self.profiles[leave].disable()
        if enter is not None:
            self.profiles.setdefault(enter, cProfile.Profile()).enable()

    def wrap(self, stage: str, fn: Callable, label: str | None = None) -> Callable:
        def wrapper(*args, **kwargs):
            if label is not None:
                self.calls[label] = self.calls.get(label, 0) + 1
            outer = self.open[-1][0] if self.open else None
            self._switch(outer, stage)
            if self.memory:
                self._fold()
            heap = tracemalloc.get_traced_memory()[0] if self.memory else 0
            frame = [stage, time.perf_counter(), 0.0, heap, 0]
            self.open.append(frame)
            try:
                return fn(*args, **kwargs)
            finally:
                elapsed = time.perf_counter() - frame[1]
                if self.memory:
                    self._fold()
                    self.peaks[stage] = max(self.peaks.get(stage, 0), frame[4] - frame[3])
                self.open.pop()
                self.seconds[stage] = self.seconds.get(stage, 0.0) + elapsed - frame[2]
                if self.open:
                    self.open[-1][2] += elapsed
                self._switch(stage, outer)
        wrapper.__wrapped__ = fn  # type: ignore[attr-defined]
        return wrapper

    def dump(self, out: Path, pid: int) -> None:
        for stage, prof in (self.profiles or {}).items():
            prof.dump_stats(out / f"worker-{pid}-{_slug(stage)}.prof")


def _slug(stage: str) -> str:
    return "".join(c if c.isalnum() else "-" for c in stage)


def _install_frames(memory: bool = False, profiles: bool = False,
                    mapping=STAGE_MAP) -> tuple[_StageFrames, Callable[[], None]]:
    """Wrap every mapping entry in this process (a worker-other root is wrapped per call by
    _profiled_parse_one): on its class for a method, and for a function in every loaded module of
    the entry's package that holds it, so each import site goes through the frame. Returns the
    frames and an undo. An entry that no longer resolves is skipped (the parent reports it)."""
    frames = _StageFrames(memory, profiles)
    undo: list[tuple[object, str, object]] = []
    for stage, module, attr in mapping:
        if stage == "worker other":
            continue
        try:
            owner, name, obj = _resolve(module, attr)
        except (ImportError, AttributeError):
            continue
        wrapper = frames.wrap(stage, obj, f"{module}.{attr}")  # type: ignore[arg-type]
        if isinstance(owner, type):
            sites: list[tuple[object, str]] = [(owner, name)]
        else:
            package = module.split(".")[0]
            sites = [(mod, key) for mod_name, mod in list(sys.modules.items())
                     if mod is not None and mod_name.split(".")[0] == package
                     for key, value in list(vars(mod).items()) if value is obj]
        for site, key in sites:
            undo.append((site, key, getattr(site, key)))
            setattr(site, key, wrapper)
    if memory:
        tracemalloc.start()

    def restore() -> None:
        for site, key, original in reversed(undo):
            setattr(site, key, original)
        if memory:
            tracemalloc.stop()

    return frames, restore


def _profiled_parse_one(task):
    mode = os.environ.get(_ENV_MODE, "plain")
    out = Path(os.environ[_ENV_DIR])
    original = _original_parse_one()
    pid = os.getpid()
    state = _worker.setdefault("state", {"docs": 0, "seconds": [], "first_call_epoch": time.time()})
    if mode != "plain" and "frames" not in _worker:
        _worker["frames"] = _install_frames(memory=mode == "tracemalloc",
                                            profiles=mode == "cprofile")[0]
    frames = _worker.get("frames")
    if frames is not None:
        original = frames.wrap("worker other", original,
                               "mainframe_rag.ingest.run_ingest._parse_one")
    started = time.perf_counter()
    try:
        return original(task)
    finally:
        state["docs"] += 1
        state["seconds"].append(round(time.perf_counter() - started, 4))
        # A worker may be stopped without an exit hook: write after every document.
        if frames is not None:
            frames.dump(out, pid)
        record = {
            "pid": pid,
            "docs": state["docs"],
            "doc_seconds": state["seconds"],
            "maxrss_kb": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
            "stage_peak_bytes": dict(frames.peaks) if frames else {},
            "stage_seconds": dict(frames.seconds) if frames else {},
            "stage_calls": dict(frames.calls) if frames else {},
            "first_call_epoch": state["first_call_epoch"],
            "last_end_epoch": time.time(),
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
    from mainframe_rag.ingest import seal as seal_mod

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
              "_worker_settings", "ProcessPoolExecutor", "_execute")}
    saved_digest = seal_mod._collection_digest
    # Parent main thread, by wall clock: the parse-pool phase (run_ingest._execute) and the
    # publication's content seal, which reads and hashes every stored point.
    marks: dict = {"pool": [], "seal_wall_s": 0.0, "seal_cpu_s": 0.0, "in_pool": False}

    def timed_digest(*args, **kwargs):
        wall, cpu = time.perf_counter(), time.thread_time()
        try:
            return saved_digest(*args, **kwargs)
        finally:
            if not marks["in_pool"]:
                marks["seal_wall_s"] += time.perf_counter() - wall
                marks["seal_cpu_s"] += time.thread_time() - cpu

    def timed_execute(*args, **kwargs):
        mark = {"start": time.perf_counter(), "start_epoch": time.time(),
                "cpu": time.thread_time()}
        marks["in_pool"] = True
        try:
            return saved["_execute"](*args, **kwargs)
        finally:
            marks["in_pool"] = False
            mark["end"] = time.perf_counter()
            mark["end_epoch"] = time.time()
            mark["cpu"] = time.thread_time() - mark["cpu"]
            marks["pool"].append(mark)

    seal_mod._collection_digest = timed_digest
    run_ingest._execute = timed_execute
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
            lambda max_workers, mp_context, **_: ThreadPoolExecutor(max_workers=max_workers))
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
    workers_seen = [json.loads(p.read_text()) for p in sorted(workdir.glob("worker-*.json"))]
    pool = marks["pool"]
    account = parent_wall_account(
        wall,
        before_pool_s=(pool[0]["start"] - started) if pool else 0.0,
        pool_wall_s=sum(m["end"] - m["start"] for m in pool),
        pool_cpu_s=sum(m["cpu"] for m in pool),
        seal_wall_s=marks["seal_wall_s"])
    if pool and workers_seen:
        first = min(w["first_call_epoch"] for w in workers_seen)
        last = max(w["last_end_epoch"] for w in workers_seen)
        account["pool_phase_detail"] = {
            "of which: until the first document starts in a worker (spawn, imports)":
                round(first - pool[0]["start_epoch"], 4),
            "of which: after the last document ends (upserts left, pool shutdown)":
                round(pool[-1]["end_epoch"] - last, 4),
        }
    result = {
        "mode": mode,
        "rc": rc,
        "wall_s": round(wall, 3),
        "parent_wall_account": account,
        "parent_main_thread_cpu_s": round(parent_cpu, 3),
        "parent_content_seal_cpu_s": round(marks["seal_cpu_s"], 3),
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
        "workers": workers_seen,
    }
    result["pages_per_s"] = round(result["pages"] / wall, 2) if wall else 0.0
    _require_complete(result)
    summed = dict.fromkeys(WORKER_ROWS, 0.0)
    calls: dict[str, int] = {}
    for worker in workers_seen:
        for row, seconds in worker["stage_seconds"].items():
            summed[row] += seconds
        for label, count in worker["stage_calls"].items():
            calls[label] = calls.get(label, 0) + count
    if mode != "plain":
        result["worker_rows_s"] = {row: round(s, 4) for row, s in summed.items()}
        result["mapping_calls"] = calls
    if mode == "timers":
        result["stage_table"] = stage_table(
            summed, upsert_s=upsert_timer["seconds"],
            store_s=store.seconds if store is not None else 0.0, parent_cpu_s=parent_cpu,
            seal_cpu_s=marks["seal_cpu_s"])
    if mode == "cprofile":
        stats_by_row = _merge_profiles(workdir)
        # One-time loads are inflated many times over under cProfile: not in the denominator.
        result["unmapped"] = unmapped_functions(
            stats_by_row, sum(s for row, s in summed.items() if row not in ONE_TIME))
        result["top_functions_self"] = top_functions(stats_by_row)
        result["_stats_by_row"] = stats_by_row  # used by the report, not written
    return result


def _merge_profiles(workdir: Path) -> dict[str, dict]:
    """Each row's profiles from every worker, merged: row -> pstats entries."""
    slugs = {_slug(row): row for row in WORKER_ROWS}
    merged: dict[str, pstats.Stats] = {}
    for path in sorted(workdir.glob("worker-*-*.prof")):
        stage = slugs.get(path.stem.split("-", 2)[2])
        with path.open("rb") as handle:
            if stage is None or not marshal.load(handle):
                continue
        if stage in merged:
            merged[stage].add(str(path))
        else:
            merged[stage] = pstats.Stats(str(path))
    return {stage: stats.stats for stage, stats in merged.items()}  # type: ignore[attr-defined]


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
        "Generated documents are not manuals: absolute pages per second do not transfer, and stage "
        "shares hold at this document shape and size only (fixed first-use costs weigh more in a "
        "small run: parse was 0.37 of the work at 10x5 and 0.52 at 40x25)."
    ),
    (
        "The store is a double unless QDRANT_SIM_URL is set: the upsert row is the client's work "
        "against the double, not a server's; a real-server run is a later addition."
    ),
    (
        "The stand-in gateway's delay is fixed, not a model's; it returns one fixed vector, so the "
        "delay-0 gateway row is local HTTP client framing and transport plus the stand-in."
    ),
    (
        "One shared host: compare figures only with the load average beside them; a run whose load "
        "exceeded half the CPU count is marked under load."
    ),
    (
        "Stage rows are process-seconds summed over workers, not wall time. The parent's wall-clock "
        "account is the table that adds up to wall time; what no span holds is its 'in no row'."
    ),
    (
        "Shares come from the timers pass (overhead about 1x). cProfile inflates call-heavy code "
        "unevenly (each row's factor is printed): it only names functions inside a row, and one-time "
        "loads are not ranked."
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
        "entries": [{"row": row, "object": f"{module}.{attr}"} for row, module, attr in STAGE_MAP],
        "nested": NESTED,
        "table_rows": TABLE_ROWS,
        "everything_else": EVERYTHING_ELSE,
        "one_time_rows": ONE_TIME,
        "rule": ("one mapping for every pass: each entry's object is wrapped in a frame wherever "
                 "the product holds it; a row's seconds are its frames' time less the frames "
                 "nested in them (timers pass); in the cProfile pass each row has its own "
                 "profile, on only while the row is the innermost frame, so a function is named "
                 "in the row that called it; upsert call = a timer around run_ingest._upsert_one "
                 "(summed over streams) less the store double's own time; parent CPU rows = "
                 "main-thread CPU of run_ingest.main with the content seal "
                 "(seal._collection_digest) on its own line"),
        "parent_wall_account": ("parent main thread by wall clock: before the parse pool (start "
                                "of run_ingest.main to run_ingest._execute), the pool phase "
                                "split into the parent's CPU and its waiting, the content seal, "
                                "and 'in no row' = wall less those spans (completion checks, "
                                "publication other than the seal, the summary)"),
        "unmapped": (f"a function in no named row holding more than {UNMAPPED_SHARE:.0%} of the "
                     "profiled worker time"),
        "stale": ("an entry that no longer resolves, or that a pass which ran never called; "
                  f"entries only text documents reach ({', '.join(sorted(IDLE_ON_PDF))}) are "
                  "listed as idle on this corpus instead"),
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


def _refuse_used_out(out: Path) -> None:
    if out.exists() and any(out.iterdir()):
        raise SystemExit(f"--out {out} is not empty (an earlier or interrupted run): "
                         "give a new directory")


def _default_bm25() -> str | None:
    for name in ("BM25_CACHE_DIR", "SIM_BM25_CACHE_DIR"):
        if os.environ.get(name):
            return os.environ[name]
    return None


def profile(args: argparse.Namespace, *, parse_in_threads: bool = False,
            passes: tuple[str, ...] = PASSES) -> dict:
    out: Path = args.out
    _refuse_inside_repo(out)
    _refuse_used_out(out)
    bm25 = args.bm25_cache or _default_bm25()
    if not bm25:
        raise SystemExit("--bm25-cache (or BM25_CACHE_DIR / SIM_BM25_CACHE_DIR) is required: "
                         "sparse vectors use the pinned local weights, nothing is downloaded")
    out.mkdir(parents=True, exist_ok=True)
    host_start = host_sample()
    corpus = out / "corpus"
    paths = generate_corpus(corpus, args.docs, args.pages, seed=args.seed)
    server: ThreadingHTTPServer | None = None
    child: subprocess.Popen | None = None
    if parse_in_threads:
        server = gateway_server(args.gateway_delay_ms, args.dense_dim)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_address[1]}"
    else:
        port_file = out / "gateway.port"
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

    check = _cross_pass(results)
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
        "mapping_check": check,
        "stage_mapping": _mapping_for_report(),
        "limits": LIMITS,
    }
    (out / "report.json").write_text(json.dumps(report, indent=2))
    return report


def _cross_pass(results: dict) -> dict:
    """What needs two passes: each cProfile row's inflation over the timers row, the functions
    named inside the timers pass's largest rows, and the mapping check over every pass."""
    timers, prof = results.get("timers"), results.get("cprofile")
    stats_by_row = prof.pop("_stats_by_row", {}) if prof else {}
    if prof:
        timer_rows = timers["worker_rows_s"] if timers else {}
        prof["rows_vs_timers"] = [
            {"row": row, "cprofile_s": seconds, "timers_s": timer_rows.get(row),
             "inflation": round(seconds / timer_rows[row], 2) if timer_rows.get(row) else None,
             "one_time": row in ONE_TIME}
            for row, seconds in prof["worker_rows_s"].items()]
        prof["functions_by_row"] = functions_by_row(stats_by_row,
                                                    timer_rows or prof["worker_rows_s"])
        prof["top_local_functions"] = top_local_functions(prof["functions_by_row"])
        prof["ranked_by"] = "timers pass" if timer_rows else "cprofile pass (no timers pass ran)"
    calls_by_pass = {name: r["mapping_calls"] for name, r in results.items()
                     if "mapping_calls" in r}
    check = stale_mapping(STAGE_MAP, unresolved(), calls_by_pass)
    check["unmapped"] = prof["unmapped"] if prof else None
    return check


def _summary(results: dict) -> dict:
    summary: dict = {}
    plain = results.get("plain")
    if plain:
        summary["pages_per_s"] = plain["pages_per_s"]
        summary["wall_s"] = plain["wall_s"]
        summary["embed_requests"] = plain["gateway"]["embed_requests"]
        summary["chunks"] = plain["chunks"]
    timers = results.get("timers")
    if timers:
        table = timers["stage_table"]
        summary["stage_share"] = {r["stage"]: r["share"] for r in table["rows"]}
        summary["local_ms_per_page"] = round(1000 * table["local_s"] / max(1, timers["pages"]), 3)
    for name in ("timers", "cprofile"):
        measured = results.get(name)
        if measured and plain:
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


def render(report: dict, path: Path) -> str:
    """The printed report: limits first, then the tables that add up, then the rankings."""
    s, host, results = report["settings"], report["host"], report["passes"]
    lines = [(f"profile_ingest: {s['docs']} documents x {s['pages']} pages, {s['workers']} "
              f"worker(s), gateway delay {s['gateway_delay_ms']:g} ms, store {s['store']}"),
             "limits:", *(f"  - {limit}" for limit in report["limits"]),
             (f"host: load {host['start']['loadavg']} at start, {host['end']['loadavg']} at end, "
              f"{host['cpus']} CPUs" + (" -- UNDER LOAD" if host["under_load"] else "")),
             f"report: {path}", "",
             ("parent main thread, wall clock (s): the rows add up to the pass's wall time")]
    passes = [p for p in PASSES if p in results]
    accounts = {p: results[p]["parent_wall_account"] for p in passes}
    names = [r["row"] for r in accounts[passes[0]]["rows"]]
    details = list(accounts[passes[0]].get("pool_phase_detail", {}))
    width = max(len(n) for n in ["wall", *names, *(f"  {d}" for d in details)]) + 2
    lines.append(f"  {'':{width}}" + "".join(f"{p:>12}" for p in passes))
    lines.append(f"  {'wall':{width}}" + "".join(f"{accounts[p]['wall_s']:>12.3f}" for p in passes))
    for i, name in enumerate(names):
        if name == "in no row":
            lines.append(f"  {'sum of the named rows':{width}}" + "".join(
                f"{accounts[p]['rows_sum_s']:>12.3f}" for p in passes))
        lines.append(f"  {name:{width}}" + "".join(
            f"{accounts[p]['rows'][i]['seconds']:>12.3f}" for p in passes))
        if name.startswith("parse pool phase: parent waiting"):
            for label in details:
                lines.append(f"  {'  ' + label:{width}}" + "".join(
                    f"{accounts[p].get('pool_phase_detail', {}).get(label, 0.0):>12.3f}"
                    for p in passes))
    timers = results.get("timers")
    if timers:
        table = timers["stage_table"]
        lines += ["", ("work by stage, timers pass (process-seconds over all workers; shares at "
                       "this shape only)")]
        lines += [f"  {r['stage']:28}{r['seconds']:>9.3f} s{r['share']:>8.1%}"
                  for r in table["rows"]]
        lines += [f"    everything else: {e['row']:40}{e['seconds']:>9.3f} s"
                  for e in table["everything_else"]]
        lines.append(f"  {'sum of the rows':28}{table['total_s']:>9.3f} s")
    summary = report["summary"]
    if "pages_per_s" in summary:
        lines.append(f"  pages per second (plain pass, wall): {summary['pages_per_s']}")
    prof = results.get("cprofile")
    if prof:
        lines += ["", ("cProfile pass: rows against the timers pass (it ranks functions inside "
                       "a row; it is not a measure of their cost)")]
        for r in prof["rows_vs_timers"]:
            factor = f"x{r['inflation']}" if r["inflation"] is not None else "-"
            note = "  one-time, not ranked" if r["one_time"] else ""
            lines.append(f"  {r['row']:28}{r['cprofile_s']:>9.3f} s  {factor:>7}{note}")
        lines.append(f"top local functions (rows ranked by the {prof['ranked_by']}; each named "
                     "inside its row by cProfile)")
        for i, f in enumerate(prof["top_local_functions"], 1):
            lines.append(f"  {i}. {f['row']}: {f['function']} (self {f['self_s_cprofile']} s "
                         "under cProfile)")
    check = report["mapping_check"]
    lines += ["", "mapping check:",
              "  unmapped: " + (", ".join(f"{u['function']} {u['self_s_cprofile']} s (from "
                                          f"{u['called_from']})" for u in check.get("unmapped")
                                          or []) or "none"),
              *(f"  stale mapping: {name}" for name in check.get("stale", [])),
              "  idle on this corpus: " + (", ".join(check.get("idle_on_this_corpus", []))
                                          or "none")]
    if not check.get("stale"):
        lines.append("  stale mapping: none")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(__doc__ or "").split("\n\n")[0],
        epilog="limits:\n" + "\n".join(f"  - {limit}" for limit in LIMITS),
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--docs", type=int, default=2)
    parser.add_argument("--pages", type=int, default=1)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--gateway-delay-ms", type=float, default=0.0)
    parser.add_argument("--dense-dim", type=int, default=4096,
                        help="vector size the stand-in returns (default: the shipped DENSE_DIM)")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--bm25-cache", default=None)
    parser.add_argument("--out", type=Path, help="a new or empty directory outside the repository")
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
    print(render(report, args.out / "report.json"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
