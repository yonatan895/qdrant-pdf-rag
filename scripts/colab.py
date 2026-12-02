#!/usr/bin/env python3
"""Manually owned Colab development runs: prepare, run, recover/stop.

No shell commands or Colab calls occur on import or during prepare. CLI
outputs may contain private paths; all raw outputs stay in the private run
directory. Only fixed diagnostics and the session-specific recovery command
are printed. Production model serving remains platform-owned.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import ipaddress
import json
import math
import os
import re
import selectors
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from mainframe_rag.serve.colab_profiles import (
    COLAB_PROFILES,
    COLAB_RERANK_PROFILES,
    admit,
    build_profile,
    profile_server,
    reasoning_window,
)
from mainframe_rag.serve.colab_storage import prove_qdrant_storage

if TYPE_CHECKING:
    from mainframe_rag.config import Settings
    from mainframe_rag.serve.colab_production import PreparedProduction

ROOT = Path(__file__).resolve().parents[1]
REMOTE_PROFILE = "/content/model-profile.json"
SESSION_LINE = re.compile(r"^\[([^\]]+)\] (\S+) \| Hardware: .* \| Shape: .* \| Variant: \S+$")
CAPTURE_LIMIT_BYTES = 64 * 1024
CAPTURE_POOLS = {"work": 4 * 1024 * 1024, "export": 256 * 1024, "release": 512 * 1024}
COMMAND_LOG_SLOTS = 32
MAX_CAPTURED_CHILDREN = 8
PIPE_DRAIN_GRACE_SECONDS = .2
# A healthy drain ends within that grace once it observes the exit, but a loaded
# host can schedule its thread late (#755). finish() waits this long before and
# after forcing stop, so late output is kept rather than truncated or refused.
PIPE_DRAIN_SCHEDULING_SECONDS = 1.0
SOURCE_LIMIT_BYTES = 32 * 1024 * 1024
SOURCE_FILE_LIMIT_BYTES = 4 * 1024 * 1024
SOURCE_ENTRY_LIMIT = 4096
TASK_BINARY_LIMIT_BYTES = 64 * 1024 * 1024
PREREQUISITE_LIMITS = {"inference_lock": 1024 * 1024, "transport_receipt": 64 * 1024,
                       "kubeconfig": 1024 * 1024, "inventory": 16 * 1024 * 1024,
                       "golden": 16 * 1024 * 1024, "source_inventory": 16 * 1024 * 1024,
                       "production_approval": 64 * 1024}
SOURCE_REQUIRED = ("scripts/colab.py", "scripts/colab_preflight.py", "scripts/colab_runtime.py",
                   "scripts/gateway/log_capture.py",
                   "src/mainframe_rag/serve/colab_profiles.py", "scripts/tools/run-task.sh",
                   "scripts/run_local_stack.sh", "scripts/run_local_gateway.sh", "scripts/probe_gateway.py",
                   "taskfiles/local.yml", "Taskfile.yml", "pyproject.toml", "requirements.lock.txt")
TRANSPORT_TOOLS = ("colab", "ssh", "ssh_keygen", "docker")
# The pinned google-colab-cli release whose argv and stdout this controller
# parses (#1358). It is also part of the CPU transport receipt identity.
COLAB_CLI_VERSION = "0.8.0"
# The controller's own bound on `colab new`; past it the CLI is killed while the
# allocation outcome may be unknown, so automatic release then refuses.
NEW_COMMAND_SECONDS = 180
# CLI 0.8.0 retries POST /tun/m/assign on 502/503/504 and read timeouts, and
# re-reads GET assign before each retry so an uncertain POST is not repeated.
# Its defaults (3 retries, 10/20/40 s backoff) outlive NEW_COMMAND_SECONDS when
# Colab answers 503 after about 31 s, as it did for G4 on 2026-11-22. Two
# retries at 10/20 s end that pattern in about 130 s. The per-request read
# timeout lets one slow allocation outlive AuthorizedSession's default and
# stays below NEW_COMMAND_SECONDS. Only `new` receives these values.
COLAB_NEW_ENVIRONMENT = {"COLAB_CLI_REQUEST_TIMEOUT": "150", "COLAB_CLI_ASSIGN_RETRIES": "2",
                         "COLAB_CLI_RETRY_BACKOFF": "10"}
NETWORK_RELEASE_SECONDS = 5
FINAL_USAGE_SECONDS = 5
# Transient account/control-plane failures (#746). A running budget poll may go
# unobserved this long after the last observation of the owned assignment: the
# CU cap and floor stay enforced through work_expiry from that observed rate.
USAGE_STALE_SECONDS = 120
RELEASE_RETRY_SECONDS = 5
DIAGNOSTIC_POLL_TIMEOUT_SECONDS = 10
EXPORT_WINDOW_MAX_SECONDS = 20
EXPORT_RELEASE_RESERVE_SECONDS = 30
EXPORT_RUNTIME_WAIT_SECONDS = 5
WAIT_HTTP_SECONDS = 20
TERMINATE_GRACE_SECONDS = 2
EVENT_HISTORY_LIMIT = 64
CU_HISTORY_LIMIT = 32
METADATA_PERSIST_SECONDS = 5
# Test-only timing scale (#1299): unset in production (1.0). When set by the
# test suite, scales runtime waits and command/cleanup windows proportionally
# while keeping CLI validation, manifests, and retry/deadline state machines intact.
TEST_TIME_SCALE_ENV = "COLAB_TEST_TIME_SCALE"
TEST_TIME_SCALE_BOUNDS = (0.01, 1.0)
MANIFEST_LIMIT_BYTES = 64 * 1024
QDRANT_CONFIG_PATHS = frozenset(f"/qdrant/config/{filename}" for filename in
                               ("initialize.sh", "config.yaml", "production.yaml", "local.yaml"))
# The existing bounded process owner caps the entire exchange, including slow
# headers/chunk framing; a socket idle timeout alone is not an absolute deadline.
QDRANT_READ = """
import http.client, json, os, sys
connection = http.client.HTTPConnection('127.0.0.1', int(sys.argv[1]), timeout=2)
try:
    body = sys.argv[3] or None
    headers = {'Content-Type': 'application/json'}
    if os.environ.get('QDRANT_API_KEY'):
        headers['api-key'] = os.environ['QDRANT_API_KEY']
    connection.request('GET' if body is None else 'POST', sys.argv[2], body=body, headers=headers)
    response = connection.getresponse()
    raw = response.read(65537)
    if response.status != 200 or len(raw) > 65536:
        raise ValueError()
    json.loads(raw.decode('utf-8'))
    sys.stdout.buffer.write(raw)
except Exception:
    sys.exit(2)
finally:
    connection.close()
"""


# Measurement inputs (#1195). Extra agent environment is frozen in the prepared
# manifest; these names stay with their owners (gateway legs and routing, any
# URL or endpoint, the index, credentials, the hash opt-in, the process itself)
# and are refused.
AGENT_ENV_LIMIT = 32
AGENT_ENV_NAME = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
AGENT_ENV_DENIED_PREFIXES = ("GATEWAY_", "PG_", "LITELLM_", "QDRANT_", "EMBED_", "RERANK_", "PRODUCTION_",
                             "LOCAL_", "PYTHON", "LD_", "DOCKER_", "KUBE", "RAG_COLAB_", "COLAB_TEST_")
AGENT_ENV_DENIED_SUFFIXES = ("_KEY", "_TOKEN", "_SECRET", "_PASSWORD", "_URL", "_URLS", "_ENDPOINT")
AGENT_ENV_DENIED = frozenset({"LLM_BASE_URL", "LLM_MODEL_REASONING", "DENSE_DIM", "ALLOW_HASH_MODE", "VENUE",
                              "PY", "PATH", "HOME", "CORPUS_DIR", "TMPDIR"})
# Ambient answer-path settings are never approved inputs (#1195 review B1).
# They can change prompt packing, output caps, retrieval, request limits or
# token counts, so the workload boundary clears them before the lane's own
# values and `config["agent_env"]` are applied. Documented caller inputs are
# not here: Qdrant role keys and other credentials (`*_KEY` etc.), gateway leg
# routing (`GATEWAY_*`, `PG_*`, `LITELLM_*`, `EMBED_*`, `RERANK_*`), `COLAB_*`,
# executable overrides, `PY`/`PATH` and the local-stack/ingest inputs.
AMBIENT_AGENT_PREFIXES = ("LLM_", "PROMPT_", "RRF_", "RETRIEVE_MAX_", "CHAT_", "ZOWE_MCP_")
AMBIENT_AGENT_NAMES = frozenset({
    "ACRONYM_EXPANSION_ENABLED", "ANSWER_CODING_MODE_ENABLED", "ANSWER_EXPAND_BUDGET",
    "ANSWER_EXPAND_ENABLED", "ANSWER_EXPAND_PER_HIT", "ANSWER_HIT_LIMIT", "ANSWER_SELECT_CANDIDATES",
    "ANSWER_SELECT_ENABLED",
    "ANSWER_SPL_MODE_ENABLED", "ANSWER_TIMEOUT_S", "COMPARATIVE_SPLIT_ENABLED",
    "DIAGNOSTIC_DUALPATH_ENABLED", "DENSE_HNSW_EF", "DENSE_QUANT_OVERSAMPLING",
    "DENSE_QUANT_RESCORE", "DENSE_QUERY_PREFIX", "EVIDENCE_MAX_BYTES", "EVIDENCE_TIMEOUT_S",
    "QUERY_MAX_CHARS", "SPLUNK_CONTEXT_MAX_CHARS", "REQUEST_DEADLINE_S",
    "REQUEST_MAX_CONCURRENT", "REQUEST_QUEUE_MAX", "REQUEST_QUEUE_WAIT_S",
    "REQUEST_MAX_BODY_BYTES", "REQUEST_BODY_BUDGET_BYTES",
})


def ambient_agent_setting(name: str) -> bool:
    """True for an answer-path setting that must never be inherited.

    Case-insensitive because the settings model accepts mixed-case aliases;
    the lane's own values are applied after the clear."""
    upper = name.upper()
    return upper.startswith(AMBIENT_AGENT_PREFIXES) or upper in AMBIENT_AGENT_NAMES


GATEWAY_SHAPES = ("local", "site")
REASONING_FLAGS = (("reasoning_model", "model_id"), ("reasoning_revision", "revision"),
                   ("reasoning_max_model_len", "max_model_len"), ("reasoning_max_num_seqs", "max_num_seqs"),
                   ("reasoning_parser", "reasoning_parser"))


class LabError(RuntimeError):
    """Fixed local diagnostic; upstream text is preserved privately only."""


class AssignmentBusy(LabError):
    """Another controller holds the host assignment lock (#789)."""

    def __init__(self, pid: int | None) -> None:
        super().__init__("another controller owns Colab on this host; no allocation attempted")
        self.pid = pid


class ToolFailure(LabError):
    """A local tool exited nonzero: possibly transient, unlike controller refusals (#746)."""


# Test-only seam (#588): a test sets this to capture the exception behind the
# fixed refusal line. Production never sets it, so the cause stays out of every
# user-visible stream.
refusal_cause_sink: Callable[[BaseException], None] | None = None


def test_time_scale() -> float:
    """Bounded test-only time scale; production leaves COLAB_TEST_TIME_SCALE unset (1.0)."""
    raw = os.environ.get(TEST_TIME_SCALE_ENV)
    if raw is None or raw == "":
        return 1.0
    try:
        value = float(raw)
    except ValueError as exc:
        raise LabError("test time scale must be finite and within its declared test bounds") from exc
    if not math.isfinite(value) or not TEST_TIME_SCALE_BOUNDS[0] <= value <= TEST_TIME_SCALE_BOUNDS[1]:
        raise LabError("test time scale must be finite and within its declared test bounds")
    return value


def scaled_seconds(seconds: float, *, minimum: float = 0.0) -> float:
    """Scale a runtime wait or window under COLAB_TEST_TIME_SCALE; unchanged in production."""
    scale = test_time_scale()
    if scale == 1.0:
        return seconds
    return max(min(seconds, minimum), seconds * scale)


def print_diagnostic(message: str, *, error: bool = False) -> None:
    """A closed/full diagnostic sink cannot interrupt owned release control."""
    with contextlib.suppress(OSError, ValueError):
        print(message, file=sys.stderr if error else sys.stdout, flush=True)


class CaptureBudget:
    """Persist raw-output reservations, including live children, across recovery.

    Work/export cannot spend the release pool. Exhausted or unwritable cleanup
    logs degrade to bounded memory capture so control commands still execute.
    These limits cover this controller's streams, not child-opened data files.
    """

    def __init__(self, state: Path):
        self.path = state / "capture-budget.json"
        self.lock = threading.Lock()
        self.used = {pool: 0 for pool in CAPTURE_POOLS}
        self.unavailable = False
        if self.path.exists() or self.path.is_symlink():
            try:
                if self.path.is_symlink() or self.path.stat().st_size > 4096:
                    raise ValueError("invalid capture budget")
                value = json.loads(self.path.read_text())
                if (type(value) is not dict or value.get("schema") != 1
                        or type(value.get("used")) is not dict or set(value["used"]) != set(CAPTURE_POOLS)):
                    raise ValueError("invalid capture budget")
                if not all(type(size) is int and 0 <= size <= CAPTURE_POOLS[pool]
                           for pool, size in value["used"].items()):
                    raise ValueError("invalid capture budget")
                self.used = value["used"]
            except (OSError, ValueError, KeyError, TypeError):
                self.unavailable = True

    def reserve(self, pool: str) -> int:
        with self.lock:
            available = 0 if self.unavailable else CAPTURE_POOLS[pool] - self.used[pool]
            size = min(2 * CAPTURE_LIMIT_BYTES, available)
            if pool == "work" and size < 2 * CAPTURE_LIMIT_BYTES:
                raise LabError("controller work output allowance exhausted; cleanup remains available")
            if not size:
                return 0
            self.used[pool] += size
            try:
                private_json(self.path, {"schema": 1, "used": self.used})
            except OSError:
                self.unavailable = True
                if pool == "work":
                    raise LabError("controller output budget cannot be persisted") from None
                return 0
            return size

    def finish(self, pool: str, reserved: int, written: int) -> None:
        with self.lock:
            self.used[pool] -= reserved - written
            if not self.unavailable:
                try:
                    private_json(self.path, {"schema": 1, "used": self.used})
                except OSError:
                    # The persisted reservation is conservative after a crash.
                    self.unavailable = True


class ProcessCapture:
    """Drain two nonblocking pipes; keep fixed prefixes and discard the rest."""

    def __init__(self, process: subprocess.Popen, paths: dict[str, Path],
                 budget: CaptureBudget, pool: str, reserved: int, *, retain: bool):
        self.process = process
        self.budget = budget
        self.pool = pool
        self.reserved = reserved
        self.retain = retain
        self.output = {name: bytearray() for name in ("stdout", "stderr")}
        self.truncated = {name: False for name in self.output}
        self.sizes = {name: 0 for name in self.output}
        self.written = 0
        self.log_failed = False
        self.held_pipes = False
        self.stop = threading.Event()
        self.streams = {}
        try:
            for name, path in paths.items():
                if not reserved:
                    continue
                try:
                    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC
                                         | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
                    self.streams[name] = os.fdopen(descriptor, "wb", buffering=0)
                except OSError:
                    if pool == "work":
                        raise
                    self.log_failed = True
            self.thread = threading.Thread(target=self.drain, daemon=True)
            self.thread.start()
        except BaseException:
            for stream in self.streams.values():
                stream.close()
            budget.finish(pool, reserved, 0)
            raise

    def drain(self) -> None:
        exited_at = None
        try:
            with selectors.DefaultSelector() as selector:
                for name in self.output:
                    pipe = getattr(self.process, name)
                    os.set_blocking(pipe.fileno(), False)
                    selector.register(pipe, selectors.EVENT_READ, name)

                def read_pipe(key, limit: int) -> int | None:
                    try:
                        data = os.read(key.fd, limit)
                    except BlockingIOError:
                        return None
                    if not data:
                        selector.unregister(key.fileobj)
                        return 0
                    name = key.data
                    kept = data[:max(0, CAPTURE_LIMIT_BYTES - self.sizes[name])]
                    self.truncated[name] |= len(kept) != len(data)
                    self.sizes[name] += len(kept)
                    if self.retain:
                        self.output[name].extend(kept)
                    stream = self.streams.get(name)
                    raw = kept[:max(0, self.reserved - self.written)]
                    if stream is not None and raw:
                        try:
                            self.written += stream.write(raw)
                        except OSError:
                            self.log_failed = True
                            stream.close()
                            del self.streams[name]
                    return len(data)

                while selector.get_map() and not self.stop.is_set():
                    if self.process.poll() is not None:
                        if exited_at is None:
                            exited_at = time.monotonic()
                        elif time.monotonic() - exited_at >= PIPE_DRAIN_GRACE_SECONDS:
                            # A delayed reader may still need to consume EOF on
                            # closed pipes. Probe without waiting, bounded by
                            # the remaining prefix plus one overflow byte.
                            for key in list(selector.get_map().values()):
                                remaining = CAPTURE_LIMIT_BYTES - self.sizes[key.data] + 1
                                while remaining > 0:
                                    size = read_pipe(key, min(8192, remaining))
                                    if not size:
                                        break
                                    remaining -= size
                            self.held_pipes = bool(selector.get_map())
                            for key in selector.get_map().values():
                                self.truncated[key.data] = True
                            break
                    for key, _ in selector.select(.025):
                        read_pipe(key, 8192)
                if self.stop.is_set():
                    for key in selector.get_map().values():
                        self.truncated[key.data] = True
        except OSError:
            self.log_failed = True
            self.truncated = {name: True for name in self.output}
        finally:
            for name in self.output:
                getattr(self.process, name).close()
            for stream in self.streams.values():
                stream.close()
            self.budget.finish(self.pool, self.reserved, self.written)

    def finish(self) -> None:
        self.thread.join(PIPE_DRAIN_GRACE_SECONDS + PIPE_DRAIN_SCHEDULING_SECONDS)
        if self.thread.is_alive():
            self.stop.set()
            self.thread.join(PIPE_DRAIN_SCHEDULING_SECONDS)
        if self.thread.is_alive():
            raise LabError("owned output drain did not stop within its bounded grace")


@contextmanager
def assignment_lock():
    """Serialize Colab ownership across run states on this host, before CU checks.

    This is independent of the caller's existing host resource lock. Keep the
    inode stable: deleting a held lock would permit two concurrent owners.
    """
    # COLAB_ASSIGNMENT_LOCK_DIR lets the test suite give each test a private
    # lock directory; unset, the host-wide path is unchanged.
    override = os.environ.get("COLAB_ASSIGNMENT_LOCK_DIR")
    directory = Path(override) if override else Path("/tmp") / f"mainframe-rag-colab-{os.geteuid()}"
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise LabError("Colab assignment lock directory must be private and owned")
    # Never truncate on open: the holder's PID is replaced only after flock succeeds.
    descriptor = os.open(directory / "assignment.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(descriptor, "r+b", buffering=0) as lock:
        info = os.fstat(lock.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise LabError("Colab assignment lock must be private and owned")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            recorded = lock.read(32).strip()
            raise AssignmentBusy(int(recorded) if recorded.isdigit() else None) from exc
        lock.truncate(0)
        lock.write(f"{os.getpid()}\n".encode())
        yield


@contextmanager
def state_lock(state: Path, *, recovery: bool):
    # A prepared allocation must create its durable lock before doing work.
    # Recovery reuses that same inode without requiring state-directory writes.
    flags = os.O_RDONLY if recovery else os.O_WRONLY | os.O_CREAT
    descriptor = os.open(state / "run.lock", flags | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, 0o600)
    with os.fdopen(descriptor, "rb" if recovery else "ab") as lock:
        info = os.fstat(lock.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise LabError("run ownership lock must be private, regular and owned")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise LabError("another controller owns this run; interrupt it before recovery") from exc
        yield


def private_json(path: Path, value: dict) -> None:
    encoded = json.dumps(value, indent=2) + "\n"
    if path.name == "manifest.json" and len(encoded.encode()) > MANIFEST_LIMIT_BYTES:
        raise LabError("controller manifest exceeded its bounded metadata envelope")
    temporary = path.with_suffix(path.suffix + ".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        stream.write(encoded)
    os.replace(temporary, path)


def external(path: Path, *, repository_root: Path | None = None) -> Path:
    path = path.expanduser().absolute()
    repository_root = ROOT if repository_root is None else repository_root
    common = Path(subprocess.check_output(
        ["git", "-C", str(repository_root), "rev-parse", "--path-format=absolute", "--git-common-dir"],
        text=True, timeout=5).strip()).parent
    if path.resolve().is_relative_to(repository_root) or path.resolve().is_relative_to(common):
        raise LabError("private state/corpus/evidence must be outside a Git checkout")
    return path


def executable(value: str) -> str:
    found = shutil.which(value)
    if not found:
        raise LabError("a required local executable is unavailable; prepare it explicitly")
    return str(Path(found).absolute())


def digest_file(path: Path, limit: int) -> str:
    """Hash an owned regular input in small chunks; never read corpora/weights."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise LabError("declared identity input must be a bounded regular file")
        digest = hashlib.sha256()
        consumed = 0
        while raw := stream.read(min(65536, limit - consumed + 1)):
            consumed += len(raw)
            if consumed > limit:
                raise LabError("declared identity input grew beyond its bound")
            digest.update(raw)
    return digest.hexdigest()


def read_bounded_input(path: Path, limit: int) -> bytes:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise LabError("declared prerequisite must be a bounded regular file")
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise LabError("declared prerequisite grew beyond its bound")
    return raw


def source_paths(root: Path) -> list[Path]:
    """Enumerate only the bounded execution owners, never environments/data."""
    paths = {root / name for name in SOURCE_REQUIRED}
    pending = [root / name for name in ("scripts", "src/mainframe_rag", "taskfiles")]
    entries = 0
    while pending:
        with os.scandir(pending.pop()) as directory:
            for entry in directory:
                entries += 1
                if entries > SOURCE_ENTRY_LIMIT:
                    raise LabError("candidate source inventory exceeded its bounded entry count")
                if entry.name.startswith(".") or entry.name in ("__pycache__", "build", "dist"):
                    continue
                if entry.is_symlink():
                    raise LabError("candidate execution source cannot be a symlink")
                if entry.is_dir(follow_symlinks=False):
                    pending.append(Path(entry.path))
                elif not entry.name.endswith((".pyc", ".pyo")):
                    paths.add(Path(entry.path))
    return sorted(paths)


def source_identity(root: Path) -> dict:
    """Bind execution owners, including dirty/new source, without traversing data."""
    total = 0
    digest = hashlib.sha256()
    paths = source_paths(root)
    for path in paths:
        total += path.stat().st_size
        if total > SOURCE_LIMIT_BYTES:
            raise LabError("candidate execution source exceeded its bounded byte inventory")
        record = [path.relative_to(root).as_posix(), digest_file(path, SOURCE_FILE_LIMIT_BYTES)]
        digest.update(json.dumps(record, separators=(",", ":")).encode() + b"\n")
    return {"source_sha256": digest.hexdigest(), "source_files": len(paths), "source_bytes": total}


def candidate_identity(root: Path, *, source_root: Path | None = None) -> dict:
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True, timeout=10).strip()
    if not re.fullmatch(r"[0-9a-f]{40}", head):
        raise LabError("cannot establish the exact prepared candidate")
    return {"development_sha": head, **source_identity(root if source_root is None else source_root)}


def task_pin(root: Path) -> str:
    raw = read_bounded_input(root / "scripts/tools/task-pin.txt", 64 * 1024).decode()
    pins = re.findall(r"^binary-sha256: *([0-9a-f]{64}) *$", raw, re.MULTILINE)
    if len(pins) != 1:
        raise LabError("execution Task pin must declare one exact binary digest")
    return pins[0]


def check_source_configuration(root: Path) -> None:
    for path in (root / ".env", root / "scripts/tools/.env"):
        if path.exists() or path.is_symlink():
            raise LabError("execution requires explicit environment inputs; private checkout dotenv is unsupported")


def copy_execution_source(source: Path, destination: Path, candidate: dict) -> dict:
    """Publish once: at most 32MiB source plus one already-pinned 64MiB tool."""
    destination.mkdir(mode=0o700)
    total = 0
    for path in source_paths(source):
        raw = read_bounded_input(path, SOURCE_FILE_LIMIT_BYTES)
        total += len(raw)
        if total > SOURCE_LIMIT_BYTES:
            raise LabError("execution source copy exceeded its bounded byte inventory")
        target = destination / path.relative_to(source)
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        mode = 0o500 if path.stat().st_mode & 0o111 else 0o400
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(raw)
    expected = {key: candidate[key] for key in ("source_sha256", "source_files", "source_bytes")}
    if source_identity(destination) != expected:
        raise LabError("execution source changed during its bounded snapshot copy")
    pin = task_pin(destination)
    task_source = (source / ".tools/bin/task").resolve(strict=True)
    task_target = destination / ".tools/bin/task"
    task_target.parent.mkdir(parents=True, mode=0o700)
    copied = 0
    digest = hashlib.sha256()
    input_descriptor = os.open(task_source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(input_descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or not info.st_mode & 0o111 or info.st_size > TASK_BINARY_LIMIT_BYTES:
            raise LabError("pinned Task executable exceeds its bounded regular-file envelope")
        descriptor = os.open(task_target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o500)
        with os.fdopen(descriptor, "wb") as output:
            while raw := stream.read(min(65536, TASK_BINARY_LIMIT_BYTES - copied + 1)):
                copied += len(raw)
                if copied > TASK_BINARY_LIMIT_BYTES:
                    raise LabError("pinned Task executable grew beyond its copy envelope")
                digest.update(raw)
                output.write(raw)
    if digest.hexdigest() != pin or digest_file(task_target, TASK_BINARY_LIMIT_BYTES) != pin:
        raise LabError("execution Task binary differs from its exact source pin")
    directories = {destination, task_target.parent, task_target.parent.parent}
    for path in source_paths(destination):
        directories.update(path.parents[:len(path.relative_to(destination).parts) - 1])
    for directory in sorted(directories, key=lambda path: len(path.parts), reverse=True):
        directory.chmod(0o500)
    return {"root": str(destination), "source": expected, "task_sha256": pin, "task_bytes": copied}


def object_digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def tool_identity(tools: dict) -> dict:
    return {name: digest_file(Path(path).resolve(strict=True), 128 * 1024 * 1024)
            for name, path in sorted(tools.items())}


def prerequisite_identity(config: dict) -> dict:
    return {name: digest_file(Path(config[name]), limit)
            for name, limit in PREREQUISITE_LIMITS.items() if config.get(name)}


def cpu_transport_profile(profile: dict) -> dict:
    return {key: value for key, value in profile.items()
            if key not in ("deadline_seconds", "expires_at", "inference_lock_sha256")}


def transport_identity(config: dict, bridge: str) -> dict:
    return {"verified": True, "bridge": bridge, "gateway_image": config["gateway_image"],
            "cli_version": COLAB_CLI_VERSION, "network_name": config["gateway_network"],
            "gateway_name": config["gateway_name"],
            "reasoning_url": f"http://{bridge}:{config['reasoning_port']}/v1",
            "embedding_url": f"http://{bridge}:{config['embedding_port']}/v1",
            "forwards": [{"bind": address, "local_port": config[local],
                          "remote_host": "127.0.0.1", "remote_port": remote}
                         for local, remote in (("reasoning_port", 8000), ("embedding_port", 8001))
                         for address in ("127.0.0.1", bridge)]}


def validate_gpu_prerequisites(manifest: dict, bridge: str, state: Path) -> None:
    if not manifest["profile"]["accelerator"]:
        return
    config = manifest["config"]
    if not config.get("inference_lock") or not config.get("transport_receipt"):
        raise LabError("GPU allocation requires the approved inference lock and released CPU transport receipt")
    # Both import paths use the same stdlib runtime owner; no duplicate parser.
    if TYPE_CHECKING or __package__:
        from scripts.colab_runtime import validate_inference_lock
    else:
        from colab_runtime import validate_inference_lock
    try:
        validate_inference_lock(state / "inference.lock", manifest["profile"].get("inference_lock_sha256"))
    except (OSError, RuntimeError, ValueError, TypeError):
        raise LabError("GPU inference lock failed immutable reference validation") from None
    raw = read_bounded_input(state / "cpu-transport-receipt.input.json", PREREQUISITE_LIMITS["transport_receipt"])
    receipt = json.loads(raw)
    expected_cpu = cpu_transport_profile(build_profile("COLAB_CPU_TRANSPORT"))
    if (type(receipt) is not dict or type(receipt.get("schema")) is not int or receipt.get("schema") != 1
            or receipt.get("kind") != "colab-cpu-transport"
            or receipt.get("candidate") != manifest["prepared_identity"]["candidate"]
            or object_digest(receipt.get("cpu_profile")) != object_digest(expected_cpu)
            or receipt.get("tools_sha256") != {name: manifest["prepared_identity"]["tools_sha256"][name]
                                              for name in TRANSPORT_TOOLS}
            or object_digest(receipt.get("transport")) != object_digest(transport_identity(config, bridge))
            or receipt.get("workload_succeeded") is not True or receipt.get("released") is not True):
        raise LabError("CPU transport receipt does not prove this candidate and probed transport identity")
    evidence = receipt.get("release_evidence")
    if (type(evidence) is not dict or evidence.get("absent") is not True
            or not re.fullmatch(r"rag-[0-9a-f]{16}", str(receipt.get("session", "")))
            or not isinstance(receipt.get("endpoint"), str) or not receipt["endpoint"]
            or evidence.get("session") != receipt["session"] or evidence.get("endpoint") != receipt["endpoint"]
            or type(evidence.get("observed_at")) not in (int, float)
            or type(receipt.get("completed_at")) not in (int, float)
            or not 0 < evidence["observed_at"] <= receipt["completed_at"] <= time.time() + 5):
        raise LabError("CPU transport receipt lacks exact successful owned-session absence proof")


def production_approval(config: dict, profile: dict) -> dict:
    def unique_fields(pairs):
        result = {}
        for name, value in pairs:
            if name in result:
                raise LabError("production approval repeats a field")
            result[name] = value
        return result

    approval = json.loads(read_bounded_input(Path(config["production_approval"]),
                                            PREREQUISITE_LIMITS["production_approval"]),
                          object_pairs_hook=unique_fields)
    if (type(approval) is not dict or set(approval) != {
            "schema", "pooling_producer", "census_producer", "source_scan"}
            or type(approval["schema"]) is not int or approval["schema"] != 1):
        raise LabError("production requires the exact independently reviewed approval schema")
    scan = approval["source_scan"]
    if (type(scan) is not dict or set(scan) != {"max_entries", "max_bytes", "deadline_seconds"}
            or any(type(value) is not int or value <= 0 for value in scan.values())
            or scan["deadline_seconds"] > profile["deadline_seconds"]):
        raise LabError("production requires explicit positive source scan ceilings within its deadline")
    config["production_scan"] = scan
    return approval


def production_runtime(profile: dict, inference_lock: Path) -> tuple[Settings, dict]:
    from mainframe_rag.config import Settings

    if TYPE_CHECKING or __package__:
        from scripts.colab_runtime import validate_inference_lock
    else:
        from colab_runtime import validate_inference_lock
    server = profile_server(profile, "embed")
    model = {"EMBED_MODE": "vllm", "EMBED_MODEL": server["model_id"],
             "EMBED_MODEL_REVISION": server["revision"], "DENSE_DIM": str(profile["dense_dim"])}
    if any(name.upper() in model and value != model[name.upper()] for name, value in os.environ.items()):
        raise LabError("explicit embedding environment conflicts with the selected reference profile")
    # BaseSettings supports this runtime option; the model plugin omits it.
    settings = Settings(_env_file=None, embed_mode="vllm", embed_model=server["model_id"],  # type: ignore[call-arg]
                        embed_model_revision=server["revision"], dense_dim=profile["dense_dim"])
    pins = validate_inference_lock(inference_lock, profile["inference_lock_sha256"])
    return settings, pins


def prepare_production_admission(config: dict, profile: dict, state: Path,
                                 execution_root: Path, approval: dict) -> PreparedProduction:
    from mainframe_rag.serve.colab_production import ScanBounds, prepare_production

    settings, pins = production_runtime(profile, state / "inference.lock")
    scan = config["production_scan"]
    return prepare_production(
        config, profile, state=state, settings=settings, runtime_pins=pins,
        pooling_producer=approval["pooling_producer"], census_producer=approval["census_producer"],
        recipe_root=execution_root, bounds=ScanBounds(scan["max_entries"], scan["max_bytes"]),
        deadline=time.monotonic() + scan["deadline_seconds"])


def agent_environment(pairs: list[str] | None, profile: dict) -> dict[str, str]:
    """Validate `--agent-env NAME=VALUE` inputs for the prepared manifest.

    Any agent setting may ride here (the lane names none of them), except the
    names another owner controls. Names that are agent settings are checked
    against the settings model now, so a bad value fails before allocation.
    Diagnostics never echo a value."""
    values: dict[str, str] = {}
    for pair in pairs or ():
        name, separator, value = pair.partition("=")
        if (not separator or not AGENT_ENV_NAME.fullmatch(name) or name in values
                or name in AGENT_ENV_DENIED or name.startswith(AGENT_ENV_DENIED_PREFIXES)
                or name.endswith(AGENT_ENV_DENIED_SUFFIXES)
                or len(value) > 4096 or not value.isprintable()):
            raise LabError("agent environment needs distinct NAME=VALUE pairs outside the lane-owned names")
        values[name] = value
    if len(values) > AGENT_ENV_LIMIT:
        raise LabError("agent environment exceeds its declared entry limit")
    if not values:
        return values
    if not profile["accelerator"] or profile["name"] in COLAB_RERANK_PROFILES:
        raise LabError("agent environment needs a profile with a reasoning server")
    from pydantic import ValidationError

    from mainframe_rag.config import Settings

    window = reasoning_window(profile)
    fields = {"llm_max_model_len": str(window), "llm_reasoning_effort_simple": "medium",
              "llm_reasoning_effort_complex": "medium", "llm_reasoning_efforts": "low,medium,xhigh"}
    fields.update({name.lower(): value for name, value in values.items()
                   if name.lower() in Settings.model_fields})
    try:
        # BaseSettings supports this runtime option; the model plugin omits it.
        settings = Settings(_env_file=None, **fields)  # type: ignore[call-arg, arg-type]
    except ValidationError:
        raise LabError("agent environment fails the agent settings validation") from None
    if settings.llm_max_model_len > window:
        raise LabError("agent window exceeds the served reasoning window")
    return values


def prepare(args: argparse.Namespace, *, source_root: Path | None = None) -> int:
    test_time_scale()
    state = external(args.state)
    if state.exists() or state.is_symlink():
        raise LabError("run state already exists; use a fresh per-run directory")
    source_root = ROOT if source_root is None else source_root.absolute()
    log_capture = source_root / "scripts/gateway/log_capture.py"
    if log_capture.is_symlink() or not log_capture.is_file():
        raise LabError("native bounded gateway capture source is required before preparing a run")
    reasoning = {key: getattr(args, flag) for flag, key in REASONING_FLAGS
                 if getattr(args, flag) is not None}
    profile = build_profile(args.profile, embed_max_len=args.embedding_max_len,
                            deadline_seconds=args.deadline_seconds, reasoning=reasoning or None)
    agent_env = agent_environment(args.agent_env, profile)
    if args.profile in COLAB_RERANK_PROFILES and args.dataset == "production":
        # #862: no reasoning server, so no answer lane, census admission or ingest.
        raise LabError("rerank measurement profiles are retrieval-only and synthetic; production needs a reasoning profile")
    if not re.fullmatch(r"[^\s]+@sha256:[0-9a-f]{64}", args.gateway_image):
        raise LabError("gateway image must be the existing gateway owner's digest pin")
    docker_gateway = None
    if args.docker_gateway is not None:
        try:
            address = ipaddress.IPv4Address(args.docker_gateway)
        except ipaddress.AddressValueError as exc:
            raise LabError("explicit Docker gateway must be a numeric RFC1918 IPv4 address") from exc
        if not any(address in ipaddress.IPv4Network(network)
                   for network in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")):
            raise LabError("explicit Docker gateway must be a numeric RFC1918 IPv4 address")
        docker_gateway = str(address)
    for port in (args.reasoning_port, args.embedding_port, args.qdrant_port):
        if not 1024 <= port <= 65535:
            raise LabError("local ports must be distinct unprivileged TCP ports")
    if len({args.reasoning_port, args.embedding_port, args.qdrant_port}) != 3:
        raise LabError("local ports must be distinct unprivileged TCP ports")
    if not math.isfinite(args.cu_cap) or not 0 < args.cu_cap <= 200:
        raise LabError("CU cap must be finite, positive and at most 200")
    if not math.isfinite(args.cu_floor) or not 0 <= args.cu_floor < 200:
        raise LabError("CU floor must be finite and within the monthly envelope")
    if type(args.poll_seconds) not in (int, float) or not math.isfinite(args.poll_seconds) or not 1 <= args.poll_seconds <= 5:
        raise LabError("poll interval must be finite and between one and five seconds")
    if args.ingest_reingest and args.dataset != "production":
        raise LabError("ingest reingest is an explicit production resume choice")
    gateway_name = os.environ.get("GATEWAY_NAME") or "local-litellm-gateway"
    gateway_network = os.environ.get("PG_NET") or f"{gateway_name}-net"
    if not all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value)
               for value in (gateway_name, gateway_network)):
        raise LabError("gateway and network names must be bounded Docker object names")
    config = {"dataset": args.dataset, "gateway_image": args.gateway_image,
              "docker_gateway": docker_gateway,
              "gateway_name": gateway_name, "gateway_network": gateway_network,
              "gateway_debug": "0",
              "gateway_limits": {"GATEWAY_MEMORY_MIB": "2048", "PG_MEMORY_MIB": "512",
                                 "GATEWAY_LOG_MAX_BYTES": "8388608",
                                 "GATEWAY_DOCKER_LOG_MAX_BYTES": "8388608", "GATEWAY_DOCKER_LOG_FILES": "2"},
              "reasoning_port": args.reasoning_port, "embedding_port": args.embedding_port,
              "qdrant_port": args.qdrant_port, "cu_cap": args.cu_cap, "cu_floor": args.cu_floor,
              "namespace": args.namespace, "qdrant_service": args.qdrant_service,
              "kube_context": args.kube_context, "poll_seconds": args.poll_seconds,
              # Frozen per run (issue #737): approval covers the choice; the
              # ingest publisher alone decides whether checkpoints are reused.
              "ingest_reingest": args.ingest_reingest}
    # Measurement inputs (#1195) are recorded only when given, so a prepare
    # without them writes the manifest it always wrote. Approval binds them
    # through config_sha256; nothing is read from the environment at run time.
    if agent_env:
        config["agent_env"] = agent_env
    if args.gateway_shape != "local":
        config["gateway_shape"] = args.gateway_shape
    for key in ("corpus", "golden", "inventory", "source_inventory", "embedding_evidence",
                "production_approval", "data_state", "kubeconfig",
                "inference_lock", "transport_receipt"):
        value = getattr(args, key)
        config[key] = str(external(value)) if value else None
    if args.dataset == "production":
        if not all(config[key] for key in ("corpus", "golden", "inventory", "data_state",
                                           "source_inventory", "embedding_evidence", "production_approval",
                                           "inference_lock", "transport_receipt",
                                           "kubeconfig", "kube_context", "namespace", "qdrant_service")):
            raise LabError("production requires complete independent census/runtime inputs and explicit retained Kind PVC inputs")
        if not profile["accelerator"]:
            raise LabError("production census admission requires the selected native GPU profile")
        if not Path(config["corpus"]).is_dir() or not Path(config["golden"]).is_file():
            raise LabError("production corpus directory and grounded evaluation file must already exist")
        data = Path(config["data_state"])
        if (data.is_symlink() or not data.is_dir() or data.stat().st_mode & 0o077
                or not (data / "retained-index-binding.json").is_file()):
            raise LabError("retained binding is unknown; explicit fresh index or rebuild decision required")
        approval = production_approval(config, profile)
    for key in ("inference_lock", "transport_receipt", "kubeconfig"):
        if config[key] and not Path(config[key]).is_file():
            raise LabError("a declared private prerequisite file is missing")
    if config["inference_lock"]:
        profile["inference_lock_sha256"] = digest_file(Path(config["inference_lock"]), PREREQUISITE_LIMITS["inference_lock"])
    tools = {key: executable(getattr(args, key)) for key in ("colab", "ssh", "docker", "ssh_keygen")}
    if args.dataset == "production":
        tools["kubectl"] = executable(args.kubectl)
    state.mkdir(parents=True, mode=0o700)
    state.chmod(0o700)
    check_source_configuration(source_root)
    candidate = candidate_identity(ROOT, source_root=source_root)
    origin = {"git_root": str(ROOT), "source_root": str(source_root)}
    execution = copy_execution_source(source_root, state / "execution", candidate)
    interpreter = str(Path(sys.executable).absolute())
    execution["interpreter"] = interpreter
    execution["interpreter_sha256"] = digest_file(Path(interpreter).resolve(strict=True), 128 * 1024 * 1024)
    manifest = {"schema": 1, "session": "rag-" + uuid.uuid4().hex[:16], "endpoint": None,
                "phase": "prepared", "allocation_attempted": False,
                "created_at": time.time(), "development_sha": candidate["development_sha"],
                "config": config, "profile": profile, "tools": tools, "events": [],
                "origin": origin, "execution": execution}
    private_json(state / "model-profile.json", profile)
    snapshots = {}
    for name, filename in (("inference_lock", "inference.lock"),
                           ("transport_receipt", "cpu-transport-receipt.input.json")):
        if config.get(name):
            raw = read_bounded_input(Path(config[name]), PREREQUISITE_LIMITS[name])
            descriptor = os.open(state / filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(raw)
            snapshots[name] = hashlib.sha256(raw).hexdigest()
    prerequisites = prerequisite_identity(config)
    if any(digest != prerequisites[name] for name, digest in snapshots.items()):
        raise LabError("private prerequisite changed while preparing its owned snapshot")
    if args.dataset == "production":
        admission = prepare_production_admission(config, profile, state, state / "execution", approval)
        frozen = {name.casefold() for name in (*admission.environment, *admission.unset_environment)}
        if any(name.casefold() in frozen for name in agent_env):
            # Refused here, before any allocation; the run re-checks (#1195).
            raise LabError("agent environment names a frozen production setting")
        manifest["production"] = admission.manifest
    manifest["prepared_identity"] = {
        "candidate": candidate, "config_sha256": object_digest(config), "profile_sha256": object_digest(profile),
        "tools_sha256": tool_identity(tools), "tools_config_sha256": object_digest(tools),
        "prerequisites_sha256": prerequisites, "snapshots_sha256": snapshots,
        "model_profile_sha256": digest_file(state / "model-profile.json", 64 * 1024),
        "origin_sha256": object_digest(origin), "execution_sha256": object_digest(execution),
    }
    private_json(state / "manifest.json", manifest)
    print(f"Prepared private run: {state}")
    print("No runtime allocated. Run requires explicit --approve-cu and prior maintainer authorization.")
    return 0


def initialize_fresh(args: argparse.Namespace, *, source_root: Path | None = None) -> int:
    """One local operation, no deferred dispatch, cloud tools or paid-run snapshot."""
    from mainframe_rag.serve.colab_production import ScanBounds, initialize_fresh_binding

    test_time_scale()
    state = external(args.state)
    if state.exists() or state.is_symlink():
        raise LabError("initialization state already exists; select a fresh private operation directory")
    if not 1024 <= args.qdrant_port <= 65535 or not 1 <= args.deadline_seconds <= 300:
        raise LabError("initialization requires an unprivileged port and a finite deadline of at most 300 seconds")
    source = ROOT if source_root is None else source_root.absolute()
    check_source_configuration(source)
    profile = build_profile(args.profile, embed_max_len=args.embedding_max_len,
                            deadline_seconds=args.deadline_seconds)
    config: dict = {name: str(external(getattr(args, name))) for name in (
        "corpus", "golden", "inventory", "source_inventory", "embedding_evidence", "production_approval",
        "data_state", "kubeconfig", "inference_lock")}
    config.update(dataset="production", namespace=args.namespace, kube_context=args.kube_context,
                  qdrant_service=args.qdrant_service, qdrant_port=args.qdrant_port)
    profile["inference_lock_sha256"] = digest_file(Path(config["inference_lock"]), PREREQUISITE_LIMITS["inference_lock"])
    approval = production_approval(config, profile)
    settings, pins = production_runtime(profile, Path(config["inference_lock"]))
    if args.collection != settings.qdrant_collection:
        raise LabError("explicit fresh collection must match QDRANT_COLLECTION native settings")
    tools = {"kubectl": executable(args.kubectl)}
    candidate, tool_hashes, prerequisites = candidate_identity(ROOT, source_root=source), tool_identity(tools), prerequisite_identity(config)
    state.mkdir(parents=True, mode=0o700)
    state.chmod(0o700)
    private_json(state / "manifest.json", {
        "schema": 1, "session": "rag-" + uuid.uuid4().hex[:16], "purpose": "fresh-index-initialization",
        "phase": "initializing", "allocation_attempted": False, "endpoint": None,
        "created_at": time.time(), "config": config, "profile": profile, "tools": tools,
        "candidate": candidate, "tools_sha256": tool_hashes, "prerequisites_sha256": prerequisites,
    })
    run = Run(state, local_initialization=True)
    run.expiry = time.time() + args.deadline_seconds
    run.work_expiry = run.expiry - min(5, args.deadline_seconds / 3)
    try:
        proof = run.inspect_qdrant_storage()
        run.forward_qdrant(proof)

        def recheck() -> None:
            run.check_qdrant(proof)
            if (candidate_identity(ROOT, source_root=source) != candidate or tool_identity(tools) != tool_hashes
                    or prerequisite_identity(config) != prerequisites):
                raise LabError("initialization candidate/tool/input identities changed")

        scan = config["production_scan"]
        run.manifest["initialization"] = initialize_fresh_binding(
            config, profile, collection=args.collection, storage_proof=proof, settings=settings,
            runtime_pins=pins, pooling_producer=approval["pooling_producer"], census_producer=approval["census_producer"],
            recipe_root=source, bounds=ScanBounds(scan["max_entries"], scan["max_bytes"]),
            deadline=time.monotonic() + min(scan["deadline_seconds"], run.work_expiry - time.time()),
            read_qdrant=lambda path, body: run.read_qdrant(path, body, api_key=settings.qdrant_api_key),
            recheck_producer=recheck)
        run.manifest["phase"] = "initialized"
        run.save("fresh_binding_committed")
    finally:
        # This operation never owns a Colab assignment or gateway. Cloud cleanup
        # would be the wrong authority; release only its exact local forward.
        previous = {sig: signal.signal(sig, signal.SIG_IGN) for sig in (signal.SIGINT, signal.SIGTERM)}
        run.expiry = time.time() + 5
        try:
            # Include a command whose own finally was interrupted before reaping.
            for child in list(run.captures):
                run.terminate(child)
            run.manifest["local_forward_released"] = True
            run.save("initialization_forward_released")
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
    print_diagnostic("Fresh private index binding initialized; ordinary production preparation is now required.")
    return 0


class Run:
    def __init__(self, state: Path, *, local_initialization: bool = False):
        test_time_scale()
        self.state = state.expanduser().absolute()
        if self.state.is_symlink() or self.state.stat().st_uid != os.geteuid() or self.state.stat().st_mode & 0o077:
            raise LabError("run state must be private and owned by the current user")
        self.manifest = json.loads(read_bounded_input(self.state / "manifest.json", MANIFEST_LIMIT_BYTES))
        if self.manifest.get("schema") != 1 or not re.fullmatch(r"rag-[0-9a-f]{16}", self.manifest.get("session", "")):
            raise LabError("invalid run ownership manifest")
        if local_initialization:
            if self.manifest.get("purpose") != "fresh-index-initialization" or self.manifest.get("phase") != "initializing":
                raise LabError("local initializer requires its own fresh operation manifest")
            self.origin_root = self.origin_source_root = self.execution_root = ROOT
        else:
            if self.manifest.get("purpose") is not None:
                raise LabError("local initialization state cannot authorize cloud run or stop")
            origin, execution = self.manifest["origin"], self.manifest["execution"]
            self.origin_root = Path(origin["git_root"])
            self.origin_source_root = Path(origin["source_root"])
            self.execution_root = self.state / "execution"
            if (not self.origin_root.is_absolute() or not self.origin_source_root.is_absolute()
                    or execution["root"] != str(self.execution_root)):
                raise LabError("invalid original/execution source ownership")
        # Snapshot dispatch has no .git. Git/private-path validation always
        # belongs to the original repository, not the relocated source root.
        self.state = external(self.state, repository_root=self.origin_root)
        self.config = self.manifest["config"]
        self.profile = self.manifest["profile"]
        self.tools = self.manifest["tools"]
        self.children: list[subprocess.Popen] = []
        self.runtime: subprocess.Popen | None = None
        self.tunnel: subprocess.Popen | None = None
        self.workload: subprocess.Popen | None = None
        self.qdrant_forward: subprocess.Popen | None = None
        self.expiry = math.inf
        self.work_expiry = math.inf
        self.cleanup_phase_expiry: float | None = None
        self.sequence = 0
        self.output_budget = CaptureBudget(self.state)
        self.captures: dict[subprocess.Popen, ProcessCapture] = {}
        self.reaped_groups: set[subprocess.Popen] = set()
        self.last_metadata_persist: float | None = None
        self.cleanup_in_progress = False
        self.cleanup_metadata_failed = False
        self.metadata_warning_printed = False
        self.production: PreparedProduction | None = None

    def production_admission(self) -> PreparedProduction:
        from mainframe_rag.serve.colab_production import load_prepared_production
        if self.production is None:
            self.production = load_prepared_production(
                self.manifest["production"], state=self.state, data_state=Path(self.config["data_state"]))
        return self.production

    def validate_execution(self) -> None:
        check_source_configuration(self.execution_root)
        execution = self.manifest["execution"]
        info = self.execution_root.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077
                or self.execution_root.is_symlink()
                or source_identity(self.execution_root) != execution["source"]
                or task_pin(self.execution_root) != execution["task_sha256"]
                or digest_file(self.execution_root / ".tools/bin/task", TASK_BINARY_LIMIT_BYTES)
                != execution["task_sha256"]
                or (self.execution_root / ".tools/bin/task").stat().st_size != execution["task_bytes"]
                or self.manifest["prepared_identity"].get("execution_sha256") != object_digest(execution)
                or self.manifest["prepared_identity"].get("origin_sha256") != object_digest(self.manifest["origin"])):
            raise LabError("owned execution snapshot or pinned tool bytes changed")

    def execution_environment(self) -> dict[str, str]:
        env = dict(os.environ)
        env.update(PY=self.manifest["execution"]["interpreter"],
                   PYTHONPATH=os.pathsep.join((str(self.execution_root / "src"), str(self.execution_root))),
                   PYTHONDONTWRITEBYTECODE="1")
        return env

    def bootstrap(self, args: argparse.Namespace) -> None:
        interpreter = self.manifest["execution"]["interpreter"]
        if args.command == "run":
            self.validate_prepared()
        argv = [interpreter, "-B", str(self.execution_root / "scripts/colab.py"),
                args.command, "--state", str(self.state)]
        if args.command == "run":
            argv += ["--approve-cu", str(args.approve_cu), *args.workload]
        # No account/run lock or cloud operation exists yet. The fresh image
        # imports app/owner modules only from verified execution source.
        os.execve(interpreter, argv, self.execution_environment())

    def save(self, event: str) -> None:
        now = time.time()
        self.record_history("events", "event_history", {"event": event, "time": now}, EVENT_HISTORY_LIMIT)
        previous = getattr(self, "last_metadata_persist", None)
        if (event == "cu_observed_best_effort" and previous is not None
                and 0 <= now - previous < METADATA_PERSIST_SECONDS):
            return
        try:
            private_json(self.state / "manifest.json", self.manifest)
        except (OSError, LabError):
            if not getattr(self, "cleanup_in_progress", False):
                raise
            self.cleanup_metadata_failed = True
            self.manifest["metadata_persistence_failed"] = True
            if not getattr(self, "metadata_warning_printed", False):
                self.metadata_warning_printed = True
                print_diagnostic("Cleanup metadata could not be persisted; exact VM release continues without acceptance.",
                                 error=True)
            return
        self.last_metadata_persist = now

    def record_history(self, key: str, summary_key: str, value: dict, limit: int) -> dict:
        history = self.manifest.setdefault(key, [])
        summary = self.manifest.setdefault(summary_key, {"total": len(history), "dropped": 0})
        history.append(value)
        summary["total"] += 1
        excess = max(0, len(history) - limit)
        del history[:excess]
        summary["dropped"] += excess
        return summary

    def validate_prepared(self, *, running: bool = False) -> None:
        self.validate_execution()
        check_source_configuration(self.origin_source_root)
        prepared = self.manifest.get("prepared_identity", {})
        profile = dict(self.profile)
        if running and profile.pop("expires_at", None) != self.work_expiry:
            raise LabError("remote deadline no longer matches the owned work deadline")
        snapshots = {name: digest_file(self.state / filename, PREREQUISITE_LIMITS[name])
                     for name, filename in (("inference_lock", "inference.lock"),
                                            ("transport_receipt", "cpu-transport-receipt.input.json"))
                     if self.config.get(name)}
        execution = self.manifest["execution"]
        if (prepared.get("candidate") != candidate_identity(self.origin_root, source_root=self.origin_source_root)
                or execution["interpreter"] != str(Path(sys.executable).absolute())
                or digest_file(Path(execution["interpreter"]).resolve(strict=True), 128 * 1024 * 1024)
                != execution["interpreter_sha256"]
                or self.manifest.get("development_sha") != prepared["candidate"]["development_sha"]
                or prepared.get("config_sha256") != object_digest(self.config)
                or prepared.get("profile_sha256") != object_digest(profile)
                or prepared.get("tools_config_sha256") != object_digest(self.tools)
                or prepared.get("tools_sha256") != tool_identity(self.tools)
                or prepared.get("prerequisites_sha256") != prerequisite_identity(self.config)
                or prepared.get("snapshots_sha256") != snapshots
                or prepared.get("model_profile_sha256") != digest_file(self.state / "model-profile.json", 64 * 1024)):
            raise LabError("prepared candidate/configuration/prerequisite bytes changed; prepare a fresh run")

    def capture_report(self, capture: ProcessCapture) -> None:
        report = self.manifest.setdefault("controller_capture", {
            "stream_limit_bytes": CAPTURE_LIMIT_BYTES, "pool_limits_bytes": CAPTURE_POOLS,
            "stdout_truncated": False, "stderr_truncated": False, "log_failed": False,
            "descendant_pipes_incomplete": False,
        })
        for name in ("stdout", "stderr"):
            report[name + "_truncated"] |= capture.truncated[name]
        report["log_failed"] |= capture.log_failed or self.output_budget.unavailable
        report["descendant_pipes_incomplete"] |= capture.held_pipes

    def capture(self, process: subprocess.Popen, paths: dict[str, Path], pool: str,
                reserved: int, *, retain: bool) -> ProcessCapture:
        try:
            capture = ProcessCapture(process, paths, self.output_budget, pool, reserved, retain=retain)
        except BaseException:
            self.terminate(process)
            for name in ("stdout", "stderr"):
                getattr(process, name).close()
            raise
        self.captures[process] = capture
        return capture

    def command(self, argv: list[str], *, seconds: float = 30, cleanup: bool = False,
                allow_failure: bool = False,
                require_complete_stdout: bool = True, sensitive: bool = False,
                env: dict | None = None, stdout_observer: Callable[[str], None] | None = None,
                cleanup_deadline: float | None = None) -> subprocess.CompletedProcess:
        if type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds <= 0:
            raise LabError("local tool timeout must be finite and positive")
        deadline = (min(self.expiry, self.cleanup_phase_expiry if self.cleanup_phase_expiry is not None else math.inf)
                    if cleanup else self.work_expiry)
        if cleanup_deadline is not None:
            now = time.time()
            network_release = scaled_seconds(NETWORK_RELEASE_SECONDS, minimum=0.5)
            if (not cleanup or type(cleanup_deadline) not in (int, float)
                    or not math.isfinite(cleanup_deadline)
                    or not now < cleanup_deadline <= now + network_release):
                raise LabError("independent network cleanup requires its bounded control deadline")
            deadline = cleanup_deadline
        remaining = deadline - time.time()
        if remaining <= 0:
            raise LabError("run deadline reached")
        pool = ("export" if cleanup and (self.cleanup_phase_expiry is not None or cleanup_deadline is not None)
                else "release" if cleanup else "work")
        reserved = self.output_budget.reserve(pool)
        self.sequence += 1
        try:
            process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, start_new_session=True, cwd=self.execution_root, env=env)
        except BaseException:
            self.output_budget.finish(pool, reserved, 0)
            raise
        stem = f"command-{pool}-{self.sequence % COMMAND_LOG_SLOTS:02}"
        paths = {} if sensitive else {name: self.state / f"{stem}.{name}.log"
                                      for name in ("stdout", "stderr")}
        capture = self.capture(process, paths, pool, reserved, retain=True)
        timeout = min(seconds, remaining)
        until = time.monotonic() + timeout
        observed_bytes = 0

        def observe_stdout() -> None:
            nonlocal observed_bytes
            size = len(capture.output["stdout"])
            if stdout_observer is not None and size != observed_bytes:
                observed_bytes = size
                stdout_observer(bytes(capture.output["stdout"]).decode("utf-8", errors="replace"))

        try:
            while process.poll() is None:
                observe_stdout()
                if require_complete_stdout and capture.truncated["stdout"]:
                    raise LabError("local tool stdout exceeded its bound; partial identity is refused")
                if time.monotonic() >= until:
                    raise subprocess.TimeoutExpired(argv, timeout)
                wait = min(.01, max(0.0, until - time.monotonic()))
                if wait > 0:
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        process.wait(timeout=wait)
        finally:
            # Signal the owned group even when its root already exited: an
            # inherited pipe held by a descendant must not keep capture alive.
            try:
                try:
                    if process.poll() is not None:
                        capture.finish()
                    observe_stdout()
                finally:
                    self.terminate(process)
            finally:
                # Ownership is emitted before the network probe. Preserve that
                # bounded observation even when timeout or Ctrl-C interrupts it.
                observe_stdout()
        stdout, stderr = (bytes(capture.output[name]).decode("utf-8", errors="replace")
                          for name in ("stdout", "stderr"))
        result = subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)
        if require_complete_stdout and capture.truncated["stdout"]:
            raise LabError("local tool stdout exceeded its bound; partial identity is refused")
        if capture.log_failed and not cleanup:
            raise LabError("controller output could not be retained within its bounded log")
        if result.returncode and not allow_failure:
            raise ToolFailure("local tool operation failed; details retained in private run state")
        return result

    def colab_argv(self, command: str, *args: str) -> list[str]:
        return [self.tools["colab"], "--auth", "oauth2", "--config",
                str(self.state / "colab-sessions.json"), command, *args]

    def colab(self, command: str, *args: str, **kwargs) -> subprocess.CompletedProcess:
        # Only these pinned CLI stdout contracts establish identity/account
        # state. Progress from upload/download/new/exec is diagnostic output.
        kwargs.setdefault("require_complete_stdout", command in ("version", "sessions", "usage"))
        if command == "new":
            kwargs.setdefault("env", {**os.environ, **COLAB_NEW_ENVIRONMENT})
        return self.command(self.colab_argv(command, *args), **kwargs)

    def sessions(self, *, cleanup: bool = False) -> dict[str, str]:
        output = self.colab("sessions", cleanup=cleanup, seconds=5 if cleanup else 30).stdout
        found = {}
        for line in output.splitlines():
            match = SESSION_LINE.fullmatch(line.strip())
            if match:
                name, endpoint = match.groups()
                if name in found:
                    raise LabError("duplicate active session identity")
                found[name] = endpoint
        if not found and "[colab] No active sessions found on server." not in output:
            raise LabError("unable to parse pinned Colab session output")
        return found

    def owned(self, *, cleanup: bool = False) -> bool:
        assignments = self.sessions(cleanup=cleanup)
        endpoint = assignments.get(self.manifest["session"])
        if endpoint is None:
            if self.manifest["allocation_attempted"] and self.manifest["endpoint"] is None:
                raise LabError("allocation outcome is unknown; automatic release cannot be verified")
            if self.manifest["endpoint"] in assignments.values():
                raise LabError("owned endpoint is active without its local name; automatic stop is refused")
            return False
        if self.manifest["endpoint"] is None:
            if not self.manifest["allocation_attempted"]:
                raise LabError("refusing to adopt a session not allocated by this run")
            self.manifest["endpoint"] = endpoint
            self.save("session_bound")
        elif endpoint != self.manifest["endpoint"]:
            raise LabError("owned session endpoint changed; automatic stop is refused")
        return True

    def observe_usage(self, *, cleanup: bool = False, seconds: float = 30,
                      allow_failure: bool = False) -> dict | None:
        """Read actual pinned CLI usage without making it a release prerequisite."""
        result = self.colab("usage", cleanup=cleanup, seconds=seconds, allow_failure=allow_failure)
        if result.returncode:
            return None
        output = result.stdout
        balance_match = re.search(r"Current balance: ([0-9.]+) compute units", output)
        rate_match = re.search(r"Usage rate: ([0-9.]+)/hr", output)
        assignments_match = re.search(r"Active assignments: ([0-9]+)", output)
        if balance_match is None or rate_match is None or assignments_match is None:
            raise LabError("cannot verify current CU balance/rate")
        try:
            balance = float(balance_match[1])
            rate = float(rate_match[1])
            assignments = int(assignments_match[1])
        except (TypeError, ValueError) as exc:
            raise LabError("cannot verify current CU balance/rate") from exc
        if not all(math.isfinite(value) for value in (balance, rate)):
            raise LabError("cannot verify current CU balance/rate")
        existing = self.manifest.get("cu_observations", [])
        if "cu_summary" not in self.manifest and existing:
            self.manifest["cu_summary"] = {
                "total": len(existing), "dropped": 0, "first": existing[0], "last": existing[-1],
                "min_balance": min(item["balance"] for item in existing),
                "max_rate_per_hour": max(item["rate_per_hour"] for item in existing),
            }
        observation = {"time": time.time(), "balance": balance, "rate_per_hour": rate, "assignments": assignments}
        summary = self.record_history("cu_observations", "cu_summary", observation, CU_HISTORY_LIMIT)
        summary.setdefault("first", observation)
        summary.update(last=observation, min_balance=min(summary.get("min_balance", balance), balance),
                       max_rate_per_hour=max(summary.get("max_rate_per_hour", rate), rate))
        return observation

    def final_usage(self) -> bool:
        """Retain final best-effort account evidence without spending stop's reserve."""
        previous_expiry = self.cleanup_phase_expiry
        now = time.time()
        usage_seconds = scaled_seconds(FINAL_USAGE_SECONDS, minimum=0.3)
        self.cleanup_phase_expiry = now + min(usage_seconds, max(0.0, self.expiry - now) / 4)
        try:
            observation = self.observe_usage(cleanup=True, seconds=usage_seconds)
            if observation is None:
                raise LabError("cannot verify current CU balance/rate")
            starting = self.manifest.get("starting_balance")
            spent = (max(0.0, starting - observation["balance"])
                     if type(starting) in (int, float) and math.isfinite(starting) else None)
            self.manifest["final_cu_observation"] = {"status": "available", **observation,
                                                      "spent_since_start": spent}
            self.save("final_cu_usage_available")
            return True
        except (LabError, OSError, ValueError, KeyError, subprocess.SubprocessError, KeyboardInterrupt):
            self.manifest["final_cu_observation"] = {"status": "unavailable", "time": time.time(),
                                                      "reason": "usage_unavailable"}
            self.save("final_cu_usage_unavailable")
            return False
        finally:
            self.cleanup_phase_expiry = previous_expiry

    def budget(self, *, initial: bool = False) -> None:
        self.check_qdrant()
        try:
            observation = self.observe_usage(allow_failure=not initial)
        except subprocess.TimeoutExpired:
            if initial:
                raise
            observation = None
        if observation is None:
            # Only a poll that failed to run is tolerated; unparseable output
            # still refuses. The last observation must include the owned
            # assignment, or its rate cannot bound work_expiry (#746).
            last = self.manifest.get("cu_summary", {}).get("last", {})
            if not last.get("assignments") or time.time() - last["time"] >= USAGE_STALE_SECONDS:
                raise LabError("CU usage could not be observed within its bounded tolerance")
            self.manifest["cu_poll_failures"] = self.manifest.get("cu_poll_failures", 0) + 1
            self.save("cu_observation_unavailable")
            return
        balance, rate, assignments = (observation[key] for key in ("balance", "rate_per_hour", "assignments"))
        if initial:
            if assignments:
                raise LabError("another Colab assignment is active; this controller never stops it")
            self.manifest["starting_balance"] = balance
            if balance < self.config["cu_floor"] + self.config["cu_cap"]:
                raise LabError("CU balance cannot cover the approved cap plus reserve floor")
        elif assignments > 1:
            raise LabError("additional account assignments prevent attributable CU budgeting")
        if balance <= self.config["cu_floor"]:
            raise LabError("CU reserve floor reached")
        spent = max(0.0, self.manifest["starting_balance"] - balance)
        if spent >= self.config["cu_cap"]:
            raise LabError("approved CU cap reached")
        if rate > 0:
            remaining_cu = min(self.config["cu_cap"] - spent,
                               balance - self.config["cu_floor"])
            self.work_expiry = min(self.work_expiry, time.time() + remaining_cu / rate * 3600 - self.cleanup_reserve)
        self.save("cu_observed_best_effort")

    def spawn(self, argv: list[str], name: str, *, env: dict | None = None) -> subprocess.Popen:
        if len(self.children) >= MAX_CAPTURED_CHILDREN or not re.fullmatch(r"[a-z][a-z0-9-]{0,31}", name):
            raise LabError("owned child/log identity limit reached")
        reserved = self.output_budget.reserve("work")
        try:
            child = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     env=env, start_new_session=True, cwd=self.execution_root)
        except BaseException:
            self.output_budget.finish("work", reserved, 0)
            raise
        self.capture(child, {stream: self.state / f"{name}.{stream}.log"
                             for stream in ("stdout", "stderr")}, "work", reserved, retain=False)
        self.children.append(child)
        return child

    def terminate(self, child: subprocess.Popen) -> None:
        try:
            if child not in self.reaped_groups:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(child.pid, signal.SIGTERM)
                if child.poll() is None:
                    grace = scaled_seconds(TERMINATE_GRACE_SECONDS, minimum=0.5)
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        child.wait(timeout=min(grace, max(.01, self.expiry - time.time())))
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(child.pid, signal.SIGKILL)
                child.wait(timeout=.25)
                self.reaped_groups.add(child)
        finally:
            capture = self.captures.pop(child, None)
            if capture is not None:
                capture.finish()
                self.capture_report(capture)

    def free_port(self, address: str, port: int) -> None:
        with socket.socket() as listener:
            # Match a reusable transport listener after a prior owned run has
            # quiesced; TIME_WAIT is not an active listener or new allocation.
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                listener.bind((address, port))
            except OSError as exc:
                raise LabError("required local address/port is unavailable; no runtime allocated") from exc

    def kubectl(self, *args: str) -> list[str]:
        return [self.tools["kubectl"], "--kubeconfig", self.config["kubeconfig"],
                "--context", self.config["kube_context"], "--namespace", self.config["namespace"], *args]

    def inspect_qdrant_storage(self) -> dict:
        """Prove selected Kubernetes storage without assuming a retained ledger."""
        service = self.qdrant_object("service", self.config["qdrant_service"])
        metadata = service.get("metadata")
        if (not isinstance(metadata, dict) or metadata.get("name") != self.config["qdrant_service"]
                or metadata.get("namespace") != self.config["namespace"]):
            raise LabError("selected Qdrant service identity changed")
        spec = service.get("spec")
        if not isinstance(spec, dict):
            raise LabError("selected Qdrant service selector is unavailable")
        selector = spec.get("selector")
        if (not isinstance(selector, dict) or not selector
                or not all(isinstance(key, str) and isinstance(value, str) for key, value in selector.items())):
            raise LabError("selected Qdrant service selector is unavailable")
        labels = ",".join(f"{key}={value}" for key, value in sorted(selector.items()))
        listing = json.loads(self.command(self.kubectl("get", "pods", "-l", labels, "-o", "json"),
                                          sensitive=True).stdout)
        if not isinstance(listing, dict) or not isinstance(listing.get("items"), list):
            raise LabError("selected Qdrant pod inventory is incomplete")
        pods = listing["items"]
        return prove_qdrant_storage(
            service, pods,
            read_pvc=lambda name: self.qdrant_object("pvc", name),
            read_pv=lambda name: self.qdrant_object("pv", name),
            read_storage_class=lambda name: self.qdrant_object("storageclass", name),
            read_node=lambda name: self.qdrant_object("node", name),
            read_container_file=self.qdrant_config,
        )

    def forward_qdrant(self, proof: dict) -> None:
        port = self.config["qdrant_port"]
        self.free_port("127.0.0.1", port)
        self.qdrant_forward = self.spawn(self.kubectl("port-forward", "--address", "127.0.0.1",
                                                     f"pod/{proof['pod_name']}", f"{port}:6333"), "qdrant-forward")
        self.wait_http(f"http://127.0.0.1:{port}/readyz", self.qdrant_forward)
        self.check_qdrant(proof)
        self.manifest["persistent_qdrant"] = {**proof, "url": f"http://127.0.0.1:{port}"}
        self.save("persistent_qdrant_admitted")

    def persistent_qdrant(self) -> None:
        """Keep the ordinary retained-ledger gate before starting its forward."""
        proof = self.inspect_qdrant_storage()
        if self.config["dataset"] == "production":
            from mainframe_rag.serve.colab_production import verify_retained_target
            self.manifest["production_progress"] = verify_retained_target(self.production_admission(), proof)
        self.forward_qdrant(proof)

    def read_qdrant(self, path: str, body: dict | None, *, api_key: str | None) -> dict:
        """Bound read-only initialization responses; no proxies, redirects or raw logging."""
        remaining = self.work_expiry - time.time()
        if remaining <= 0:
            raise LabError("fresh target inventory deadline expired")
        used = self.manifest.setdefault("initialization_response_bytes", 0)
        limit = min(CAPTURE_LIMIT_BYTES, 4 * 1024 * 1024 - used)
        if limit <= 0:
            raise LabError("fresh target inventory byte allowance exhausted")
        self.check_qdrant()
        response = self.command([sys.executable, "-I", "-B", "-c", QDRANT_READ, str(self.config["qdrant_port"]),
                                 path, "" if body is None else json.dumps(body)], seconds=remaining,
                                sensitive=True, env={**os.environ, "QDRANT_API_KEY": api_key or ""})
        size = len(response.stdout.encode("utf-8"))
        if size > limit:
            raise LabError("fresh target response exceeds its bounded complete inventory")
        self.manifest["initialization_response_bytes"] = used + size
        value = json.loads(response.stdout)
        if type(value) is not dict:
            raise LabError("fresh target response is incomplete")
        return value

    def qdrant_object(self, kind: str, name: str) -> dict:
        # Pod specifications/annotations may also contain private configuration.
        value = json.loads(self.command(self.kubectl("get", kind, name, "-o", "json"),
                                       sensitive=True).stdout)
        if not isinstance(value, dict):
            raise LabError("Qdrant API object is incomplete")
        return value

    def qdrant_config(self, pod: str, container: str, path: str) -> str:
        if path not in QDRANT_CONFIG_PATHS:
            raise LabError("Qdrant config read is outside the fixed proof paths")
        return self.command(self.kubectl("exec", pod, "-c", container, "--", "cat", path),
                            seconds=10, sensitive=True).stdout

    def check_qdrant(self, proof: dict | None = None) -> None:
        proof = self.manifest.get("persistent_qdrant") if proof is None else proof
        if proof is None and self.config["dataset"] != "production":
            return
        if not proof or self.qdrant_forward is None or self.qdrant_forward.poll() is not None:
            raise LabError("owned retained Qdrant forward is unavailable")
        pod = self.qdrant_object("pod", proof["pod_name"])
        metadata, status = pod.get("metadata", {}), pod.get("status", {})
        if not isinstance(metadata, dict) or not isinstance(status, dict):
            raise LabError("retained Qdrant producer identity or readiness changed")
        statuses, conditions = status.get("containerStatuses", []), status.get("conditions", [])
        if (not isinstance(statuses, list) or not isinstance(conditions, list)
                or any(not isinstance(item, dict) for item in (*statuses, *conditions))):
            raise LabError("retained Qdrant producer identity or readiness changed")
        containers = [item for item in statuses
                      if item.get("name") == proof["container_name"]]
        # Volume/spec/mount identity is established by the storage owner for
        # this pod/container lifetime. Administrator mutation is not a lease.
        if (metadata.get("name") != proof["pod_name"] or metadata.get("uid") != proof["pod_uid"]
                or metadata.get("namespace") != proof["namespace"] or metadata.get("deletionTimestamp")
                or status.get("phase") != "Running"
                or not any(item.get("type") == "Ready" and item.get("status") == "True"
                           for item in conditions)
                or len(containers) != 1 or containers[0].get("ready") is not True
                or not isinstance(containers[0].get("state"), dict)
                or "running" not in containers[0].get("state", {})
                or containers[0].get("containerID") != proof["container_id"]
                or containers[0].get("imageID") != proof["image_id"]
                or self.qdrant_forward.poll() is not None):
            raise LabError("retained Qdrant producer identity or readiness changed")

    def wait_http(self, url: str, child: subprocess.Popen) -> None:
        until = min(self.work_expiry, time.time() + scaled_seconds(WAIT_HTTP_SECONDS, minimum=3.0))
        while time.time() < until and child.poll() is None:
            try:
                with urllib.request.urlopen(url, timeout=min(2, max(.01, until - time.time()))) as response:
                    if response.status == 200:
                        return
            except OSError:
                pass
            time.sleep(scaled_seconds(.05, minimum=.01))
        raise LabError("owned local transport did not become reachable")

    def diagnostic_stage(self, stage: str) -> dict:
        until = min(self.work_expiry, time.time() + scaled_seconds(1200, minimum=10.0))
        destination = self.state / "remote-diagnostics.json"
        poll_timeout = scaled_seconds(DIAGNOSTIC_POLL_TIMEOUT_SECONDS, minimum=0.5)
        while time.time() < until:
            if self.runtime and self.runtime.poll() is not None:
                raise LabError("remote runtime exited before readiness; diagnostics retained privately")
            if self.tunnel and self.tunnel.poll() is not None:
                raise LabError("owned SSH tunnel was lost")
            try:
                result = self.colab("download", "-s", self.manifest["session"], "/content/colab-diagnostics.json",
                                    str(destination), seconds=poll_timeout, allow_failure=True)
            except subprocess.TimeoutExpired:
                # One slow poll means "not ready yet" (#746): readiness stays
                # bounded by `until`, and liveness/budget checks still run.
                self.manifest["diagnostic_poll_timeouts"] = self.manifest.get("diagnostic_poll_timeouts", 0) + 1
                result = None
            if result is not None and result.returncode == 0:
                diagnostic = json.loads(read_bounded_input(destination, CAPTURE_LIMIT_BYTES))
                if type(diagnostic) is not dict:
                    raise LabError("remote diagnostic must be a bounded JSON object")
                if diagnostic["stage"] == stage:
                    return diagnostic
                if diagnostic["stage"] == "failed":
                    raise LabError("remote runtime reported a failure")
                if diagnostic["stage"] in ("stopping", "stopped"):
                    raise LabError("remote runtime is shutting down")
            self.budget()
            time.sleep(scaled_seconds(self.config["poll_seconds"], minimum=.02))
        raise LabError("remote readiness exceeded the run budget")

    def transport(self, bridge: str) -> None:
        if not self.owned():
            raise LabError("owned session vanished before SSH; refusing auto-allocation")
        key = self.state / "id_ed25519_colab_rag"
        self.command([self.tools["ssh_keygen"], "-q", "-t", "ed25519", "-N", "", "-f", str(key), "-C", self.manifest["session"]])
        key.chmod(0o600)
        # In 0.8.0 named proxy mode auto-creates missing names. Unnamed mode
        # only resolves the sole live record in this run's private store;
        # empty/pruned/ambiguous stores refuse without allocating anything.
        proxy = shlex.join(self.colab_argv("ssh", "--proxy-mode", "--identity", str(key)))
        configuration = self.state / "ssh_config"
        configuration.write_text("Host rag-colab\n  HostName colab-runtime\n  User root\n"
                                 f"  IdentityFile {json.dumps(str(key))}\n  IdentitiesOnly yes\n"
                                 f"  ProxyCommand {proxy}\n  StrictHostKeyChecking accept-new\n"
                                 f"  UserKnownHostsFile {json.dumps(str(self.state / 'known_hosts'))}\n"
                                 "  ExitOnForwardFailure yes\n  ServerAliveInterval 10\n  ServerAliveCountMax 2\n")
        argv = [self.tools["ssh"], "-F", str(configuration), "-N"]
        for local, remote in ((self.config["reasoning_port"], 8000), (self.config["embedding_port"], 8001)):
            for address in ("127.0.0.1", bridge):
                argv += ["-L", f"{address}:{local}:127.0.0.1:{remote}"]
        argv.append("rag-colab")
        self.tunnel = self.spawn(argv, "ssh")
        for port in (self.config["reasoning_port"], self.config["embedding_port"]):
            self.wait_http(f"http://127.0.0.1:{port}/health", self.tunnel)
        self.probe_gateway_network(bridge)
        self.manifest["transport"] = transport_identity(self.config, bridge)
        self.save("host_and_gateway_network_transport_verified")

    def gateway_environment(self, bridge: str) -> dict[str, str]:
        env = self.execution_environment()
        # Ambient answer-path settings are not in the prepared approval
        # (#1195 review B1): an unprepared `LLM_RESERVED_OUTPUT_TOKENS` or
        # `LLM_STREAM` would silently change prompt packing, caps and counts.
        # Clear them before the lane's own values below; `environment()`
        # applies `config["agent_env"]` afterwards, so prepared values win.
        for name in tuple(env):
            if ambient_agent_setting(name):
                del env[name]
        identity = transport_identity(self.config, bridge)
        ownership = self.manifest.get("gateway_network", {})
        env.update(PG_NET=self.config["gateway_network"], GATEWAY_NAME=self.config["gateway_name"],
                   LITELLM_IMAGE=identity["gateway_image"], GATEWAY_DOCKER_BIN=self.tools["docker"],
                   GATEWAY_DEBUG=self.config["gateway_debug"],
                   GATEWAY_RUN_OWNER=self.manifest["session"],
                   GATEWAY_REASONING_URL=identity["reasoning_url"], GATEWAY_EMBED_URL=identity["embedding_url"],
                   GATEWAY_TRANSPORT_NETWORK_ID=ownership.get("network_id", ""),
                   GATEWAY_TRANSPORT_NETWORK_CREATED="1" if ownership.get("created") is True else "0")
        env.update(self.config["gateway_limits"])
        # The gateway render is the prepared one (#1195), never the caller's
        # ambient value: absent means the script's own default. The same
        # holds for the other render switches (#1201 review B1): an exported
        # GATEWAY_TOKENIZE=off would drop /tokenize, GATEWAY_REASONING=off the
        # reasoning route; the retrieval-only lane sets its own "off" below.
        for name in ("GATEWAY_SHAPE", "GATEWAY_TOKENIZE", "GATEWAY_REASONING"):
            env.pop(name, None)
        if self.config.get("gateway_shape"):
            env["GATEWAY_SHAPE"] = self.config["gateway_shape"]
        return env

    def observe_gateway_network(self, raw: str, bridge: str) -> bool:
        try:
            value = json.loads(raw)
        except ValueError:
            return False
        expected = transport_identity(self.config, bridge)
        if (type(value) is not dict
                or set(value) != {"network_name", "network_id", "created", "gateway_image", "reasoning_url", "embedding_url"}
                or type(value["created"]) is not bool or type(value["network_id"]) is not str
                or not re.fullmatch(r"[0-9a-f]{64}", value["network_id"])
                or any(value[key] != expected[key]
                       for key in ("network_name", "gateway_image", "reasoning_url", "embedding_url"))):
            return False
        previous = self.manifest.get("gateway_network")
        if previous is not None and value != previous:
            return False
        if previous is None:
            self.manifest["gateway_network"] = value
            self.manifest["gateway_network_bridge"] = bridge
            self.save("gateway_network_ownership_observed")
        return True

    def probe_gateway_network(self, bridge: str) -> None:
        accepted = False

        def observe(raw: str) -> None:
            nonlocal accepted
            accepted = self.observe_gateway_network(raw, bridge)

        result = self.command(["sh", str(self.execution_root / "scripts/run_local_gateway.sh"), "transport-probe"],
                              env=self.gateway_environment(bridge), seconds=20, allow_failure=True,
                              stdout_observer=observe)
        if result.returncode or not accepted:
            raise LabError("gateway owner could not prove the exact network and backend addresses")
        # Only a successful native fresh-owner check admits later daemon
        # discovery. A pre-existing matching label cannot be adopted on failure.
        self.manifest["gateway_container_owner"] = self.manifest["session"]
        self.save("gateway_container_owner_admitted")

    def release_gateway_network(self) -> None:
        ownership = self.manifest.get("gateway_network")
        if ownership is None:
            return
        owner = self.manifest.get("gateway_container_owner")
        if owner is not None and owner != self.manifest["session"]:
            raise LabError("gateway container ownership changed; automatic release is refused")
        env = self.gateway_environment(self.manifest["gateway_network_bridge"])
        env["GATEWAY_RUN_OWNER"] = owner or ""
        # Mandatory VM stop/absence runs first. This separate bounded control
        # window may finish after that absolute deadline and cannot spend the
        # Colab release capture pool or postpone its mandatory operations.
        release_seconds = scaled_seconds(NETWORK_RELEASE_SECONDS, minimum=0.5)
        self.command(["sh", str(self.execution_root / "scripts/run_local_gateway.sh"), "transport-release"],
                     env=env,
                     seconds=release_seconds, cleanup=True,
                     cleanup_deadline=time.time() + release_seconds,
                     require_complete_stdout=False)
        self.manifest["gateway_network_cleanup"] = {"completed": True,
                                                     "owned_removed_or_absent": ownership["created"],
                                                     "preexisting_preserved": not ownership["created"]}
        if owner is not None:
            self.manifest["gateway_container_cleanup"] = {"completed": True, "owner": owner,
                                                          "owned_removed_or_absent": True}
        self.save("gateway_network_cleanup_complete")

    def environment(self, bridge: str) -> dict[str, str]:
        env = self.gateway_environment(bridge)
        if self.profile["accelerator"] and self.profile["name"] in COLAB_RERANK_PROFILES:
            # #862 retrieval-only sandbox: embed + rerank legs through the real
            # gateway, no reasoning leg. The reranker owns the first model slot
            # (the :8000 forward), so GATEWAY_REASONING_URL, which transport
            # operations use for that slot, is not a handoff name here.
            embedding, reranker = profile_server(self.profile, "embed"), profile_server(self.profile, "rerank")
            env.pop("GATEWAY_REASONING_URL", None)
            env.update(GATEWAY_REASONING="off",
                       GATEWAY_RERANK_URL=f"http://{bridge}:{self.config['reasoning_port']}/v1",
                       GATEWAY_RERANK_MODEL=reranker["model_id"],
                       GATEWAY_EMBED_URL=f"http://{bridge}:{self.config['embedding_port']}/v1",
                       GATEWAY_EMBED_MODEL=embedding["model_id"],
                       GATEWAY_EMBED_MODEL_REVISION=embedding["revision"],
                       DENSE_DIM="4096", RERANK_ENABLED="true", LITELLM_IMAGE=self.config["gateway_image"],
                       GATEWAY_ENV_FILE=str(self.state / "gateway.env"),
                       LOCAL_STACK_LOG_DIR=str(self.state))
        elif self.profile["accelerator"]:
            env.update(GATEWAY_REASONING_URL=f"http://{bridge}:{self.config['reasoning_port']}/v1",
                       GATEWAY_EMBED_URL=f"http://{bridge}:{self.config['embedding_port']}/v1",
                       GATEWAY_REASONING_MODEL=profile_server(self.profile, "reasoning")["model_id"],
                       GATEWAY_EMBED_MODEL=profile_server(self.profile, "embed")["model_id"],
                       GATEWAY_EMBED_MODEL_REVISION=profile_server(self.profile, "embed")["revision"],
                       DENSE_DIM="4096", RERANK_ENABLED="false",
                       LLM_MAX_MODEL_LEN=str(reasoning_window(self.profile)),
                       LLM_REASONING_EFFORT_SIMPLE="medium", LLM_REASONING_EFFORT_COMPLEX="medium",  # #917
                       LLM_REASONING_EFFORTS="low,medium,xhigh",  # Qwen3.8 template domain (#748)
                       GATEWAY_PROBE_MAX_TOKENS="512", LITELLM_IMAGE=self.config["gateway_image"],
                       GATEWAY_ENV_FILE=str(self.state / "gateway.env"),
                       LOCAL_STACK_LOG_DIR=str(self.state))
            # Prepared extra agent settings (#1195): effort defaults, an agent
            # window below the served one, reserves, request-body extras.
            env.update(self.config.get("agent_env", {}))
        if self.config["dataset"] == "production":
            from mainframe_rag.serve.colab_production import verify_workload_environment
            prepared = self.production_admission()
            operation = {
                "CORPUS_DIR": str(Path(self.config["corpus"]).resolve(strict=True)),
                "PRODUCTION_CORPUS_DIR": str(Path(self.config["corpus"]).resolve(strict=True)),
                "PRODUCTION_GOLDEN_PATH": str(Path(self.config["golden"]).resolve(strict=True)),
                "QDRANT_URL": self.manifest["persistent_qdrant"]["url"],
                "LOCAL_INGEST_PROGRESS": self.manifest["production_progress"], "LOCAL_STACK_DRYRUN": "0",
                "LOCAL_INGEST_REINGEST": "1" if self.config.get("ingest_reingest") is True else "0",
                "PY": self.manifest["execution"]["interpreter"], "PYTHONPATH": str(self.execution_root / "src"),
                "GATEWAY_EMBED_MODEL": profile_server(self.profile, "embed")["model_id"],
                "GATEWAY_EMBED_MODEL_REVISION": profile_server(self.profile, "embed")["revision"],
                "RERANK_ENABLED": "false",
            }
            # The native gateway generates these canonical Settings exports
            # later. Ambient aliases must not override those fresh leg values.
            gateway_legs = {"LLM_BASE_URL", "LLM_MODEL_REASONING", "LLM_API_KEY", "EMBED_BASE_URL", "EMBED_API_KEY",
                            "RERANK_BASE_URL", "RERANK_MODEL", "RERANK_API_KEY"}
            protected_names = set(prepared.environment) | set(prepared.unset_environment) | set(operation)
            protected_names.update(gateway_legs | {"PYTHONHOME"})
            protected = {name.casefold() for name in protected_names}
            if any(name.casefold() in protected for name in self.config.get("agent_env", {})):
                raise LabError("prepared agent environment names a frozen production setting")
            for name in tuple(env):
                if name.casefold() in protected:
                    del env[name]
            env.update(prepared.environment)
            # Preserve canonical paths/interpreter, even when caller settings
            # changed between prepare and run. Never encode optional None as ''.
            env.update(operation)
            verify_workload_environment(prepared, env, execution_root=self.execution_root,
                                        expected_interpreter=self.manifest["execution"]["interpreter"],
                                        cwd=self.execution_root)
        # Only controlled, non-secret values are written for a second local terminal.
        keys = {key for key in env if key not in os.environ or env[key] != os.environ[key]}
        unsets: set[str] = set()
        alias_cleanup = ""
        if self.config["dataset"] == "production":
            # A second terminal may have different values or case aliases;
            # publish the whole frozen contract, including explicit absence.
            keys.update(prepared.environment)
            keys.update(operation)
            unsets.update(set(prepared.unset_environment) | gateway_legs | {"PYTHONHOME"})
            patterns = ["".join(f"[{char.lower()}{char.upper()}]" if char.isalpha() else char for char in key)
                        for key in sorted(protected_names)]
            # Enumerate names in the sourcing terminal, never evaluate values.
            # Clearing only aliases seen by this process misses a later shell.
            alias_cleanup = (
                "for RAG_COLAB_ENV_KEY in $(env | sed -n 's/^\\([A-Za-z_][A-Za-z0-9_]*\\)=.*/\\1/p'); do\n"
                '  case "$RAG_COLAB_ENV_KEY" in\n'
                f"    {'|'.join(patterns)}) unset \"$RAG_COLAB_ENV_KEY\" ;;\n"
                "  esac\ndone\nunset RAG_COLAB_ENV_KEY\n"
            )
        (self.state / "handoff.env").write_text(
            alias_cleanup + "".join(f"unset {key}\n" for key in sorted(unsets))
            + "".join(f"export {key}={shlex.quote(env[key])}\n" for key in sorted(keys)))
        if self.config["dataset"] != "production":
            # Sandbox lane (#742): the same model routing and gateway ownership
            # for a stack started from the operator's own checkout, so the
            # interpreter and import path stay the caller's, not the snapshot's.
            sandbox = sorted(keys - {"PY", "PYTHONPATH", "PYTHONDONTWRITEBYTECODE"})
            (self.state / "sandbox.env").write_text(
                "".join(f"export {key}={shlex.quote(env[key])}\n" for key in sandbox))
        return env

    def cleanup(self) -> bool:
        self.cleanup_in_progress = True
        self.cleanup_metadata_failed = False
        try:
            return self._cleanup()
        finally:
            # Later ordinary saves must fail closed again. Historical failure
            # remains in the manifest; a new durable recovery may still finish.
            self.cleanup_in_progress = False

    def _cleanup(self) -> bool:
        ok = True
        session = self.manifest["session"]
        # Quiesce ingest/evaluation before stopping the model or exporting a
        # report. The transport remains alive until the writer has exited.
        if self.workload is not None:
            try:
                self.terminate(self.workload)
                self.save("local_workload_quiesced")
            except (LabError, OSError, subprocess.SubprocessError):
                ok = False
                self.save("local_workload_stop_failed")
        if self.manifest["allocation_attempted"]:
            if test_time_scale() < 1.0 and math.isfinite(self.expiry):
                remaining = self.expiry - time.time()
                if remaining > 0:
                    self.expiry = time.time() + scaled_seconds(remaining, minimum=0.9)
            # Export gets at most a third of the remaining cleanup window and
            # at most 20 seconds. Preserve time for independent release even
            # when its first ownership check or download stalls.
            remaining = max(0.0, self.expiry - time.time())
            export_max = scaled_seconds(EXPORT_WINDOW_MAX_SECONDS, minimum=1.0)
            release_reserve = scaled_seconds(EXPORT_RELEASE_RESERVE_SECONDS, minimum=1.5)
            self.cleanup_phase_expiry = min(time.time() + export_max,
                                            self.expiry - min(release_reserve, remaining * 2 / 3))
            try:
                if self.owned(cleanup=True):
                    control = self.state / "stop-control"
                    control.write_text("stop\n")
                    # Upload and download share the bounded export window (#740):
                    # the stop signal gets at most half, and its timeout or
                    # failure never skips the download. Without the signal the
                    # runtime packages nothing, so the download then fails visibly.
                    try:
                        upload = self.colab("upload", "-s", session, str(control), "/content/colab-stop",
                                            cleanup=True, seconds=max(.1, (self.cleanup_phase_expiry - time.time()) / 2),
                                            allow_failure=True, require_complete_stdout=False)
                        if upload.returncode:
                            self.save("artifact_stop_signal_failed")
                    except subprocess.SubprocessError:
                        self.save("artifact_stop_signal_failed")
                    if self.runtime:
                        runtime_wait = scaled_seconds(EXPORT_RUNTIME_WAIT_SECONDS, minimum=0.25)
                        wait = min(runtime_wait, self.cleanup_phase_expiry - time.time())
                        if wait > 0:
                            with contextlib.suppress(subprocess.TimeoutExpired):
                                self.runtime.wait(timeout=wait)
                    result = self.colab("download", "-s", session, "/content/colab-artifacts.tgz",
                                        str(self.state / "colab-artifacts.tgz"), cleanup=True,
                                        seconds=max(.1, self.cleanup_phase_expiry - time.time()),
                                        allow_failure=True, require_complete_stdout=False)
                    if result.returncode:
                        ok = False
                        self.save("artifact_export_failed")
            except (LabError, OSError, subprocess.SubprocessError):
                ok = False
                self.save("artifact_export_unavailable")
            finally:
                self.cleanup_phase_expiry = None
            # Account failures are explicit, but cannot skip or consume the
            # independent VM stop/absence operations below.
            if not self.final_usage():
                ok = False
            # Export failure is isolated from the mandatory VM release attempt.
            # An unverified release keeps billing, so a failed tool call or a
            # still-active session repeats stop plus the absence check until
            # the hard deadline (#746). Ownership refusals are never retried.
            retry_seconds = scaled_seconds(RELEASE_RETRY_SECONDS, minimum=0.05)
            while True:
                retry = True
                try:
                    if self.owned(cleanup=True):
                        self.colab("stop", "-s", session, cleanup=True, seconds=10, require_complete_stdout=False)
                    if not self.owned(cleanup=True):
                        self.manifest["released"] = True
                        self.manifest["release_evidence"] = {"session": session, "endpoint": self.manifest["endpoint"],
                                                              "absent": True, "observed_at": time.time()}
                        self.save("session_release_absence_verified")
                        break
                except (ToolFailure, OSError, subprocess.SubprocessError):
                    pass
                except LabError:
                    retry = False
                if retry and time.time() + retry_seconds < self.expiry:
                    self.manifest["release_retries"] = self.manifest.get("release_retries", 0) + 1
                    self.save("session_release_retrying")
                    time.sleep(retry_seconds)
                    continue
                ok = False
                self.manifest["released"] = False
                self.save("session_release_unverified")
                break
        for child in reversed(self.children):
            try:
                self.terminate(child)
            except (LabError, OSError, subprocess.SubprocessError):
                ok = False
        try:
            self.release_gateway_network()
        except (LabError, OSError, ValueError, KeyError, subprocess.SubprocessError):
            ok = False
            self.manifest["gateway_network_cleanup"] = {"completed": False}
            if self.manifest.get("gateway_container_owner") is not None:
                self.manifest["gateway_container_cleanup"] = {"completed": False}
            self.save("gateway_network_cleanup_failed")
        if self.manifest.get("released"):
            for filename in ("id_ed25519_colab_rag", "id_ed25519_colab_rag.pub"):
                try:
                    (self.state / filename).unlink(missing_ok=True)
                except OSError:
                    ok = False
                    self.manifest["private_key_cleanup_failed"] = True
                    self.save("private_key_cleanup_failed")
        self.manifest["phase"] = "released" if self.manifest.get("released") else "cleanup_required"
        ok = ok and not self.cleanup_metadata_failed
        self.save("cleanup_complete" if ok else "cleanup_incomplete")
        ok = ok and not self.cleanup_metadata_failed
        if not ok:
            print_diagnostic("Cleanup/export incomplete; inspect private evidence and use the recovery command.", error=True)
        return ok

    def run(self, approval: float, workload: list[str]) -> int:
        if self.manifest["phase"] != "prepared" or approval != self.config["cu_cap"]:
            raise LabError("fresh prepared run and exact per-run CU approval are required")
        cli_store = self.state / "colab-sessions.json"
        if cli_store.exists() or cli_store.is_symlink():
            raise LabError("fresh run cannot adopt pre-existing private CLI session state")
        self.validate_prepared()
        start = time.time()
        duration = self.profile["deadline_seconds"]
        self.cleanup_reserve = min(90, duration / 3)
        self.expiry = start + duration
        self.work_expiry = self.expiry - self.cleanup_reserve
        self.manifest.update(started_at=start, expires_at=self.expiry, approved_cu=approval)
        self.profile["expires_at"] = self.work_expiry
        self.save("run_approved")
        print_diagnostic("Manual recovery: " + shlex.join(self.colab_argv("stop", "-s", self.manifest["session"])))
        status = 1
        try:
            if self.config["dataset"] == "production":
                from mainframe_rag.serve.colab_production import (
                    NATIVE_WORKLOAD,
                    verify_production_sources,
                )
                if workload and tuple(workload) != NATIVE_WORKLOAD:
                    raise LabError("production requires the native workload without wrappers or overrides")
                seconds = min(self.config["production_scan"]["deadline_seconds"], self.work_expiry - time.time())
                verify_production_sources(self.production_admission(), deadline=time.monotonic() + seconds)
            if not re.search(rf"\b{re.escape(COLAB_CLI_VERSION)}\b", self.colab("version").stdout):
                raise LabError(f"google-colab-cli {COLAB_CLI_VERSION} is required")
            bridge = self.config.get("docker_gateway")
            if bridge is None:
                bridge = self.command([self.tools["docker"], "network", "inspect", "bridge", "--format", "{{(index .IPAM.Config 0).Gateway}}"]).stdout.strip()
            address = ipaddress.ip_address(bridge)
            if address.version != 4 or address.is_unspecified or address.is_multicast or bridge == "127.0.0.1":
                raise LabError("Docker bridge gateway must be a specific IPv4 address")
            for port in (self.config["reasoning_port"], self.config["embedding_port"]):
                for host in ("127.0.0.1", bridge):
                    self.free_port(host, port)
            self.command([self.tools["docker"], "image", "inspect", self.config["gateway_image"]],
                         require_complete_stdout=False)
            # Prove the relocated pinned entry/config path before allocating
            # paid resources. Task's owner keeps inherited-config refusal.
            self.command(["sh", str(self.execution_root / "scripts/tools/run-task.sh"),
                          "local:stack", "--summary"], env=self.execution_environment(),
                         require_complete_stdout=False)
            if self.config["dataset"] == "production":
                self.persistent_qdrant()
            self.budget(initial=True)
            if self.manifest["session"] in self.sessions():
                raise LabError("generated session name already exists; refusing to adopt it")
            self.profile["expires_at"] = self.work_expiry
            self.validate_prepared(running=True)
            validate_gpu_prerequisites(self.manifest, bridge, self.state)
            self.manifest["allocation_attempted"] = True
            self.manifest["phase"] = "allocating"
            self.save("allocation_attempted")
            argv = ["-s", self.manifest["session"]]
            if self.profile["accelerator"]:
                argv += ["--gpu", self.profile["accelerator"]]
            self.colab("new", *argv, seconds=NEW_COMMAND_SECONDS)
            if not self.owned():
                raise LabError("new runtime was not found in active assignments")
            self.budget()
            self.profile["expires_at"] = self.work_expiry
            private_json(self.state / "model-profile.json", self.profile)
            for local, remote in ((self.state / "model-profile.json", REMOTE_PROFILE),
                                  (self.execution_root / "src/mainframe_rag/serve/colab_profiles.py", "/content/colab_profiles.py")):
                self.colab("upload", "-s", self.manifest["session"], str(local), remote)
            if self.config["inference_lock"]:
                self.colab("upload", "-s", self.manifest["session"], str(self.state / "inference.lock"), "/content/inference.lock")
            preflight = self.colab("exec", "-s", self.manifest["session"], "--timeout", "180", "--env",
                                   f"RAG_COLAB_PROFILE={REMOTE_PROFILE}", "-f", str(self.execution_root / "scripts/colab_preflight.py"),
                                   seconds=180, allow_failure=True)
            census = self.state / "preflight.json"
            self.colab("download", "-s", self.manifest["session"], "/content/colab-preflight.json", str(census))
            observed = json.loads(census.read_text())
            admit(self.profile, observed)
            if preflight.returncode or not observed.get("admitted"):
                raise LabError("remote preflight refused the assigned resources")
            self.save("remote_resources_admitted")
            runtime = self.spawn(self.colab_argv("exec", "-s", self.manifest["session"],
                                  "--timeout", str(max(1, int(self.work_expiry - time.time()))), "--env",
                                  f"RAG_COLAB_PROFILE={REMOTE_PROFILE}", "--env",
                                  f"RAG_COLAB_DEVELOPMENT_SHA={self.manifest['development_sha']}",
                                  "-f", str(self.execution_root / "scripts/colab_runtime.py")), "runtime")
            self.runtime = runtime
            self.diagnostic_stage("transport_ready")
            self.transport(bridge)
            tunnel = self.tunnel
            if tunnel is None:
                raise LabError("owned SSH tunnel was not established")
            control = self.state / "transport-control"
            control.write_text("verified\n")
            self.colab("upload", "-s", self.manifest["session"], str(control), "/content/colab-transport-ok")
            diagnostic = self.diagnostic_stage("ready")
            if self.config["dataset"] == "production":
                from mainframe_rag.serve.colab_production import verify_runtime_evidence
                verify_runtime_evidence(self.production_admission(), diagnostic)
            # The workload learns its private state and work deadline (#742), so
            # a sandbox hold can end cleanly before the controller's deadline.
            workload_env = {**self.environment(bridge), "RAG_COLAB_STATE": str(self.state),
                            "RAG_COLAB_WORK_EXPIRY": repr(self.work_expiry)}
            child = self.spawn(workload or (["/bin/true"] if not self.profile["accelerator"]
                                            else ["sh", "scripts/tools/run-task.sh", "local:stack"]), "workload", env=workload_env)
            self.workload = child
            self.manifest["phase"] = "running"
            self.save("local_workload_started")
            next_budget = time.time()
            poll_wait = scaled_seconds(self.config["poll_seconds"], minimum=.02)
            budget_interval = scaled_seconds(30, minimum=0.5)
            while child.poll() is None:
                if time.time() >= self.work_expiry:
                    raise LabError("run work deadline/CU envelope reached")
                if tunnel.poll() is not None or runtime.poll() is not None:
                    raise LabError("owned model transport/runtime was lost")
                if time.time() >= next_budget:
                    self.budget()
                    next_budget = time.time() + budget_interval
                with contextlib.suppress(subprocess.TimeoutExpired):
                    child.wait(timeout=poll_wait)
            if tunnel.poll() is not None or runtime.poll() is not None:
                raise LabError("owned model transport/runtime was lost before workload completion")
            self.check_qdrant()
            status = child.returncode
            self.manifest["workload_succeeded"] = status == 0
            self.save("local_workload_finished")
        except (LabError, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
            status = 1
            self.manifest["failure_type"] = type(exc).__name__
            if isinstance(exc, LabError):
                # Controller-authored fixed text only; OS/upstream text never enters the record.
                self.manifest["failure_reason"] = str(exc)
            self.save("run_failed")
            print_diagnostic("Colab run failed; private evidence and exact recovery command retained.", error=True)
        except KeyboardInterrupt:
            status = 130
            self.save("run_interrupted")
        finally:
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            cleanup_ok = self.cleanup()
            if not cleanup_ok:
                status = status or 1
            if (status == 0 and cleanup_ok and not self.profile["accelerator"]
                    and self.manifest.get("workload_succeeded") is True and self.manifest.get("released") is True
                    and self.manifest.get("release_evidence", {}).get("absent") is True):
                try:
                    receipt = {"schema": 1, "kind": "colab-cpu-transport",
                               "candidate": self.manifest["prepared_identity"]["candidate"],
                               "cpu_profile": cpu_transport_profile(self.profile),
                               "tools_sha256": {name: self.manifest["prepared_identity"]["tools_sha256"][name]
                                                for name in TRANSPORT_TOOLS},
                               "transport": self.manifest["transport"], "session": self.manifest["session"],
                               "endpoint": self.manifest["endpoint"], "workload_succeeded": True,
                               "released": True, "release_evidence": self.manifest["release_evidence"],
                               "completed_at": time.time()}
                    if len(json.dumps(receipt).encode()) > PREREQUISITE_LIMITS["transport_receipt"] // 2:
                        raise LabError("CPU transport receipt exceeded its bounded envelope")
                    private_json(self.state / "transport-receipt.json", receipt)
                    self.save("cpu_transport_receipt_created_after_release")
                except (LabError, OSError, KeyError, ValueError):
                    status = 1
                    self.save("cpu_transport_receipt_unavailable")
        return status


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__)
    commands = result.add_subparsers(dest="command", required=True)
    prep = commands.add_parser("prepare", help="local files only; never allocate or authenticate")
    prep.add_argument("--state", type=Path, required=True)
    prep.add_argument("--profile", choices=COLAB_PROFILES, default="COLAB_G4_BF16")
    prep.add_argument("--dataset", choices=("production", "synthetic"), default="production")
    prep.add_argument("--gateway-image", required=True)
    prep.add_argument("--docker-gateway", help="explicit numeric RFC1918 host listener; default: native Docker bridge")
    for name in ("corpus", "golden", "inventory", "source-inventory", "embedding-evidence",
                 "production-approval", "data-state", "kubeconfig", "inference-lock", "transport-receipt"):
        prep.add_argument("--" + name, type=Path)
    for name in ("kube-context", "namespace", "qdrant-service"):
        prep.add_argument("--" + name)
    for name, default in (("colab", "colab"), ("ssh", "ssh"), ("ssh-keygen", "ssh-keygen"),
                          ("docker", "docker"), ("kubectl", "kubectl")):
        prep.add_argument("--" + name, default=default)
    # First model slot (remote :8000): reasoning, or the reranker in the #862 profiles.
    prep.add_argument("--reasoning-port", type=int, default=8000)
    prep.add_argument("--embedding-port", type=int, default=8001)
    prep.add_argument("--qdrant-port", type=int, default=16333)
    prep.add_argument("--embedding-max-len", type=int, default=8192)
    prep.add_argument("--deadline-seconds", type=int, default=7200)
    prep.add_argument("--cu-cap", type=float, default=20)
    prep.add_argument("--cu-floor", type=float, default=10)
    prep.add_argument("--poll-seconds", type=float, default=1)
    prep.add_argument("--ingest-reingest", action="store_true",
                      help="production only: explicit ingest --reingest, the contract's pending-build resumption")
    # Measurement inputs (#1195): part of the prepared manifest the approval
    # binds; omitted flags keep the reference values and today's manifest.
    prep.add_argument("--reasoning-model", help="Hugging Face repository id of the reasoning model")
    prep.add_argument("--reasoning-revision", help="its 40-hex revision (required for a non-reference model)")
    prep.add_argument("--reasoning-max-model-len", type=int, help="served reasoning window (4096-131072)")
    prep.add_argument("--reasoning-max-num-seqs", type=int, help="served reasoning concurrency (1-64)")
    prep.add_argument("--reasoning-parser", help="vLLM reasoning parser name, or 'none' to serve without one")
    prep.add_argument("--agent-env", action="append", metavar="NAME=VALUE",
                      help="extra agent setting frozen into the run (repeatable; lane-owned names refused)")
    prep.add_argument("--gateway-shape", choices=GATEWAY_SHAPES, default="local",
                      help="'site': no /tokenize pass-through and no argument allow-list")
    fresh = commands.add_parser("initialize-fresh")
    fresh.add_argument("--state", type=Path, required=True)
    fresh.add_argument("--collection", required=True)
    fresh.add_argument("--profile", default="COLAB_G4_BF16",
                       choices=[name for name in COLAB_PROFILES[1:] if name not in COLAB_RERANK_PROFILES])
    for name in ("corpus", "golden", "inventory", "source-inventory", "embedding-evidence", "production-approval",
                 "data-state", "kubeconfig", "inference-lock"):
        fresh.add_argument("--" + name, type=Path, required=True)
    for name in ("kube-context", "namespace", "qdrant-service"):
        fresh.add_argument("--" + name, required=True)
    fresh.add_argument("--kubectl", default="kubectl")
    fresh.add_argument("--qdrant-port", type=int, default=16333)
    fresh.add_argument("--embedding-max-len", type=int, default=8192)
    fresh.add_argument("--deadline-seconds", type=int, default=180)
    for name in ("run", "stop"):
        command = commands.add_parser(name)
        command.add_argument("--state", type=Path, required=True)
        if name == "run":
            command.add_argument("--approve-cu", type=float, required=True)
            command.add_argument("workload", nargs=argparse.REMAINDER)
    return result


def main(argv: list[str] | None = None, *, bootstrap: bool = True, source_root: Path | None = None) -> int:
    os.umask(0o077)
    args = parser().parse_args(argv)
    try:
        if args.command == "prepare":
            return prepare(args, source_root=source_root)
        if args.command == "initialize-fresh":
            signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
            try:
                return initialize_fresh(args, source_root=source_root)
            except KeyboardInterrupt:
                raise LabError("fresh initialization interrupted; inspect private state before ordinary preparation") from None
        run = Run(args.state)
        run.validate_execution()
        if bootstrap and ROOT.resolve() != run.execution_root.resolve():
            run.bootstrap(args)
        with assignment_lock(), state_lock(run.state, recovery=args.command == "stop"):
            if args.command == "stop":
                run.expiry = time.time() + 60
                return 0 if run.cleanup() else 1
            signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
            workload = args.workload[1:] if args.workload[:1] == ["--"] else args.workload
            return run.run(args.approve_cu, workload)
    except AssignmentBusy as exc:
        holder = f"PID {exc.pid}" if exc.pid is not None else "an unrecorded PID"
        print_diagnostic(f"Colab assignment lock is held by {holder}; no allocation attempted.", error=True)
        return 2
    except (LabError, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        if refusal_cause_sink is not None:
            refusal_cause_sink(exc)
        print_diagnostic("Colab controller refused invalid/missing prerequisites; no acceptance claimed.", error=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
