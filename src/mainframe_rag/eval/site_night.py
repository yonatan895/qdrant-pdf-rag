"""One night of the scheduled site evaluation (ADR-0020; docs/eval.md "Scheduled evaluation
at a site").

    python -m mainframe_rag.eval.site_night --root /lab

The pod the chart renders with SITE_EVAL_ENABLED runs this once per Job. A night is a Job: its
key is the Job's name (the pod's own job-name label, through the downward API), its window is
the scheduled one and its call ceiling covers every pod of it. Every state is derived from three
append-only kinds of file on the claim, so a pod can be killed anywhere and the same night run
again:

    ledger.jsonl                       start, part, comparison and night records
    nights/<job>/calls.jsonl           every generator call and answer charged before it starts
    nights/<job>/units.jsonl           one record per (row, run) asked
    gold/c<comparison>-p<part>.jsonl   generated questions (mode 0600) and their manifest

Everything but the gold files is built from an allow-list of numbers, identifiers, digests,
timestamps and closed words. No question, answer, excerpt or prompt text is written to a unit,
the ledger, the page, the receipt, a log line or an exception message. Nothing here is a golden
reader: the rows asked are generated and unreviewed, no baseline is written and no pass rate is
reported; the outputs rank runs on the same rows only.

Three seams carry everything that reaches a service (the identity reading, the question
generator, the agent process); the suite replaces only those.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import fcntl
import functools
import hashlib
import json
import math
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from signal import SIGKILL
from typing import Any, Protocol

LEDGER = "ledger.jsonl"
PAGE_HEAD = "SITE EVALUATION (text-free; nothing here was applied)"
GOLD_LABEL = "generated, unreviewed"
RUNS = ("base-1", "base-2")
# ran: the night asked or generated; idle: it had nothing to do and spent nothing (its plan is
# finished, or it waits after two comparisons too small); skipped: a condition stopped it before
# a call (or closed its comparison); failed: a fault somebody should see.
STATES = ("ran", "failed", "skipped", "idle")
REASONS = (
    "complete", "window_closed", "call_ceiling", "endpoint_pressure", "model_unreachable",
    "model_not_listed", "corpus_not_servable", "corpus_changed", "gold_too_small",
    "config_mismatch", "agent_not_started", "idle_no_arm", "idle_gold_too_small",
    "identity_changed", "interrupted", "rehearsed",
)
# The receipt of a process that found the ledger held by another: it wrote nothing.
LOCK_HELD = "lock_held"
EXIT_OK = 0
EXIT_CONDITION = 3
RECEIPT_MAX_BYTES = 4096
TERMINATION_LOG = "/dev/termination-log"

# Questions are generated in parts of this many sampled passages, so a killed pod loses little.
PART_PASSAGES = 10
# Answered passages per planned row a comparison may ask before it is too small: 12 lets 200
# rows complete at a usable-question rate of 0.10 (2,400 passages, 240 expected, 200 at about
# 2.7 standard deviations below). A passage whose call failed is not answered and not counted.
SAMPLES_PER_ROW = 12
REHEARSAL_PASSAGES = 20
REHEARSAL_ROWS = 2
# A rehearsal's sample order is seeded by its night's name above this base, a range no
# comparison number (a comparison's seed) reaches.
REHEARSAL_SEED_BASE = 1 << 40
# Once a comparison's sample order is spent, a passage whose call failed is asked again, up to
# this many times in all; one that failed every time is set aside, neither answered nor usable,
# so a passage the model can never answer cannot keep a comparison open for ever.
PASSAGE_ATTEMPTS = 3
# A night whose pods have started more often than this ends failed / interrupted: the Job
# ignores disruptions (podFailurePolicy), so nothing else bounds the pods of one night, and each
# killed pod can lose the result of the calls it had in flight (charged, never made twice
# uncharged).
MAX_POD_STARTS = 4
# The defaults are the maintainer's (2026-12-08): one answer at a time, and the night ends
# after three failed calls in a row. Both are site keys; the bounds are as built.
# At most four answers in flight: the night shares the model and its gateway key with the
# serving users. A batch is never wider than the stop and the ceiling allow (CallGate). Question
# generation stays one call at a time at every value: its sample order, de-duplication and stop
# at the wanted rows are sequential.
MAX_CONCURRENCY = 4
PRESSURE_STOP = 3
# 1 ends the night at the first failed call; above 10 a model that fails every call would be
# asked ten times, each a full timeout plus the pause, before the night ends.
MAX_STOP_AFTER_FAILURES = 10
# After two comparisons in a row end too small, nights wait idle; after this many idle nights
# the next night opens one probe comparison. While it has kept no row it may make at most
# PROBE_PASSAGES x the passage bound in calls (Plan.probe_calls), over every night and pod of
# it: closed too small as soon as PROBE_PASSAGES answered passages kept no row, closed spent
# (call_ceiling) when its calls are used up first; once it keeps a row it runs on as an
# ordinary comparison.
IDLE_NIGHTS_BEFORE_PROBE = 6
PROBE_PASSAGES = 20
MAX_CALLS = 20000
AGENT_START_S = 300.0
AGENT_REQUEST_TIMEOUT_S = 900.0

# A Job the CronJob creates is named <cronjob>-<minutes since the epoch of its scheduled time>.
SCHEDULED_JOB_RE = re.compile(r"rag-site-eval-([0-9]{1,12})")
JOB_NAME_RE = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
HAND_JOB = "by-hand"

# The serving integrations evaluation traffic must not reach, switched off in the agent
# process the night starts (and only there): feedback, metrics, z/OS reads and tool
# research. Each switch is set off and every other variable of its family (a tool list,
# an endpoint, a Secret, a key) is removed, so no setting that depends on the switch is left
# to fail validation or to be compared. Trace export is off by removing its family. Research
# mode stays as served: it adds model calls only to a request that asks for it, and the
# night's requests never do.
CHILD_SWITCHES = {
    "FEEDBACK_ENABLED": "false",
    "METRICS_ENABLED": "false",
    "ZOWE_MCP_ENABLED": "false",
    "TOOL_RESEARCH_ENABLED": "false",
}
CHILD_FAMILIES = ("FEEDBACK_", "METRICS_", "ZOWE_MCP_", "TOOL_RESEARCH_",
                  "OTEL_EXPORTER_OTLP_")

VERDICTS = ("pass", "fail")
FINISH_REASONS = ("stop", "length", "content_filter", "tool_calls", "abort", "other")
ERROR_CODES = (
    "request_error", "stream_incomplete", "stream_malformed", "stream_oversize",
    "malformed_response", "deadline_exceeded", "evidence_budget_exceeded", "internal",
    "invalid_request", "model_timeout", "not_configured", "overloaded",
    "prompt_budget_exceeded", "qdrant_unready", "representation_unavailable",
    "upstream_error", "http_error", "model_error", "other",
)
SIGNALS = ("gold_cited", "gold_packed", "verdict", "refused")
UNIT_FIELDS = (
    "night", "comparison", "row", "run", "settings", "verdict", "gold_packed", "gold_cited",
    "refused", "finish", "state", "prompt_tokens", "completion_tokens", "reasoning_tokens",
    "seconds", "error", "calls",
)


# A comparison closed for one of these reasons ends the night that closed it, with this record.
_ENDS_NIGHT = {
    "complete": ("ran", "complete"),
    "gold_too_small": ("skipped", "gold_too_small"),
    "corpus_changed": ("ran", "corpus_changed"),
    "call_ceiling": ("ran", "call_ceiling"),       # only a probe that spent its calls
}


class Unreachable(Exception):
    """The model endpoint or the store could not be read. Carries no message."""


class CorpusRefused(Exception):
    """The corpus cannot give generated questions (the generator's own refusals)."""


class ModelNotListed(Exception):
    """The endpoint's model listing was read and does not name the reasoning model."""


class GateStop(Exception):
    """The gate refused a call. Carries one closed reason (endpoint_pressure, window_closed,
    call_ceiling), never a message. Its own class, so neither the generator's per-passage catch
    nor a service-error catch takes it."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class PlanError(Exception):
    """A SITE_EVAL_* value outside its range or not a number (validate refuses it first)."""


@dataclass
class CallGate:
    """The one gate every generator call and every answer of a night passes (ADR-0020 decision
    11); the model calls inside an answer are the agent's, charged with the answer. Before a call it refuses, in this order: the stop (failed calls in a
    row have reached the key), the window (no call starts at or after its end), the ceiling (the
    call's upper-bound cost does not fit under the limit). A batch of answers is admitted as
    wide as the key allows and no wider than the stop and the ceiling allow: with f failed calls
    in a row so far, at most stop - f calls are in flight. The admitted calls are charged in the
    night's call file before any starts and settled after the last ends; each is followed by the
    pause in its own slot. A kill can lose a charged call's result, never make a call that is
    not charged; a charge with no settlement counts as that many failed calls. In a batch with a
    success its failures may be the last ones, so the count in a row restarts at them; a batch
    that failed entirely adds to it."""

    pause_s: float
    sleep: Callable[[float], None]
    now: Callable[[], float] = time.time
    stop: int = PRESSURE_STOP
    end: float = math.inf
    limit: int = MAX_CALLS
    path: Path | None = None
    run: Callable[[list[Callable[[], Any]]], list[Any]] | None = None
    tag: dict[str, Any] = field(default_factory=dict)
    spent: int = 0
    failed_in_row: int = 0
    batches: int = 0

    def refusal(self, cost: int) -> str | None:
        """Why one call of this cost would be refused now, or None."""
        if self.failed_in_row >= self.stop:
            return "endpoint_pressure"
        if self.now() >= self.end:
            return "window_closed"
        if self.spent + cost > self.limit:
            return "call_ceiling"
        return None

    def call(self, fn: Callable[[], Any], cost: int, start: bool = False) -> Any:
        """One call (question generation, or an agent start): admitted, charged, made, settled,
        then the pause. An exception from the call is a failed call and is raised again. An
        agent start has no pause after it, and one that returns leaves the failed calls in a
        row as they were: its start-up count is no evidence that the endpoint recovered."""
        reason = self.refusal(cost)
        if reason is not None:
            raise GateStop(reason)
        number = self._charge(1, cost, neutral=start)
        try:
            value = fn()
        except Exception:
            self._settle(number, 1, 1)
            if not start:
                self.sleep(self.pause_s)
            raise
        self._settle(number, 1, 0, neutral=start)
        if not start:
            self.sleep(self.pause_s)
        return value

    def batch(self, calls: Sequence[Callable[[], Any]], cost: int, concurrency: int,
              ok: Callable[[Any], bool]) -> list[Any]:
        """The first calls of calls, as many as are admitted together (at least one), made at
        once, each in its own slot followed by the pause; their results in order. Raises
        GateStop when not even one is admitted."""
        reason = self.refusal(cost)
        if reason is not None:
            raise GateStop(reason)
        width = 1
        while (width < min(concurrency, len(calls))
               and self.failed_in_row + width + 1 <= self.stop
               and self.spent + cost * (width + 1) <= self.limit):
            width += 1
        number = self._charge(width, cost)
        slots = [self._slot(call) for call in calls[:width]]
        if self.run is not None:
            results = self.run(slots)
        elif width == 1:
            results = [slots[0]()]
        else:
            with ThreadPoolExecutor(max_workers=width) as pool:
                futures = [pool.submit(slot) for slot in slots]
                results = [f.result() for f in futures]
        self._settle(number, width, sum(1 for r in results if not ok(r)))
        return results

    def _slot(self, call: Callable[[], Any]) -> Callable[[], Any]:
        def slot() -> Any:
            value = call()
            self.sleep(self.pause_s)          # this slot's pause after its call
            return value
        return slot

    def _charge(self, width: int, cost: int, neutral: bool = False) -> int:
        number = self.batches
        if self.path is not None:
            append_line(self.path, {"kind": "charge", "batch": number, "width": width,
                                    "calls": width * cost, **self.tag,
                                    **({"neutral": True} if neutral else {})})
        self.batches += 1
        self.spent += width * cost
        return number

    def _settle(self, number: int, width: int, failed: int, neutral: bool = False) -> None:
        if self.path is not None:
            append_line(self.path, {"kind": "settle", "batch": number, "failed": failed})
        if not (neutral and failed == 0):
            self._count(width, failed)

    def _count(self, width: int, failed: int) -> None:
        self.failed_in_row = failed if failed < width else self.failed_in_row + width

    def restore(self, records: Sequence[dict[str, Any]]) -> None:
        """The spend and the failures in a row of every earlier pod of the night, from its call
        file: a charge with no settlement counts as failed; a neutral one (an agent start)
        settled with no failure leaves the count as it was."""
        charges = {r["batch"]: r for r in records
                   if r.get("kind") == "charge" and type(r.get("batch")) is int}
        settled = {r["batch"]: r.get("failed") for r in records
                   if r.get("kind") == "settle" and type(r.get("batch")) is int}
        self.spent = sum(int(c.get("calls", 0)) for c in charges.values())
        self.batches = max(charges, default=-1) + 1
        self.failed_in_row = 0
        for number in sorted(charges):
            width = int(charges[number].get("width", 1))
            failed = settled.get(number)
            if charges[number].get("neutral") is True and failed == 0:
                continue
            self._count(width, failed if type(failed) is int else width)


@dataclass(frozen=True)
class Identity:
    """What a comparison's numbers belong to. Values stay in memory; records hold digests."""

    servable: bool
    release: str = ""
    build: str = ""
    model: str = ""
    settings: tuple[str, ...] = ()

    def digest(self, rows: int) -> str:
        return _digest([self.release, self.build, self.model, list(self.settings), rows])

    @property
    def release_digest(self) -> str:
        return _digest(self.release)

    @property
    def settings_digest(self) -> str:
        return _digest(list(self.settings))


@dataclass(frozen=True)
class GoldPart:
    """One part's kept rows and the generator's manifest. asked: the sample positions asked, in
    order; failed: those among them whose call failed (not answered); exhausted: a position
    asked for lies beyond the sample order; stopped: the gate's reason when it refused a call
    of the part (the passages finished before it are kept)."""

    rows: list[dict[str, Any]]
    manifest: dict[str, Any]
    asked: list[int]
    failed: list[int]
    exhausted: bool = False
    stopped: str | None = None


class IdentitySource(Protocol):
    def read(self) -> Identity: ...          # raises Unreachable
    def build(self) -> str | None: ...       # the corpus build now; None when unreadable


class Generator(Protocol):
    # Asks the passages at the given positions of the sample order of seed, every model call
    # through gate.call. Raises Unreachable or CorpusRefused.
    def part(self, *, seed: int, positions: Sequence[int], want: int | None, seen: set[str],
             gate: CallGate) -> GoldPart: ...


class AgentProcess(Protocol):
    settings: tuple[str, ...]                  # the process's own start-up list

    def ask(self, row: dict[str, Any]) -> dict[str, Any]: ...
    def stop(self) -> None: ...


class AgentLauncher(Protocol):
    def start(self, run: str) -> AgentProcess | None: ...   # None: no start-up line in time


class WindowedLauncher(AgentLauncher, Protocol):
    # A launcher that kills every agent process it starts at end (by now), so that none of its
    # model calls starts after the window: an answer it cut comes back as {"cut": True}.
    def stop_at(self, end: float, now: Callable[[], float]) -> None: ...


@dataclass(frozen=True)
class Plan:
    rows: int = 200
    window_minutes: int = 240
    max_calls: int = 600
    pause_s: float = 2.0
    unit_calls: int = 3        # model calls one answer can make, at most (prompts that fit)
    passage_calls: int = 2     # model calls one sampled passage can make, at most
    start_calls: int = 0       # model calls one agent process makes at its start, at most
    concurrency: int = 1       # answers in flight at once; generation is always one at a time
    stop_after_failures: int = PRESSURE_STOP

    @property
    def passage_budget(self) -> int:
        """Answered passages a comparison may ask before it is too small."""
        return self.rows * SAMPLES_PER_ROW

    @property
    def probe_calls(self) -> int:
        """Model calls a probe comparison may make while it has kept no row, over every night
        and pod of it: its PROBE_PASSAGES at their upper bound."""
        return PROBE_PASSAGES * self.passage_calls


def rehearsal_seed(job: str) -> int:
    """The rehearsal's sample order: seeded by its night's own name, in a range no comparison
    number reaches, so each night's rehearsal asks other passages and no comparison's sample
    order depends on a rehearsal."""
    return REHEARSAL_SEED_BASE + int(hashlib.sha256(job.encode()).hexdigest()[:8], 16)


def _answered(answer: Any) -> bool:
    return isinstance(answer, dict) and answer.get("error") is None


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode("utf-8")).hexdigest()[:12]


# ---- files ---------------------------------------------------------------------------------

def append_line(path: Path, record: dict[str, Any]) -> None:
    """Append one JSON line and sync it. A torn last line (power loss) is closed by a newline
    first, so it stays a line of its own: counted, never repaired."""
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, sort_keys=True, ensure_ascii=True, allow_nan=False).encode()
    with open(path, "ab+") as fh:
        fh.seek(0, os.SEEK_END)
        if fh.tell():
            fh.seek(-1, os.SEEK_END)
            if fh.read(1) != b"\n":
                fh.write(b"\n")
        fh.write(line + b"\n")
        fh.flush()
        os.fsync(fh.fileno())


def write_gold(path: Path, data: bytes) -> None:
    """The house private writer: a new file, mode 0600, never an existing path."""
    from mainframe_rag.eval.gold_candidates import write_private

    path.parent.mkdir(parents=True, exist_ok=True)
    write_private(path, data)


def read_lines(path: Path) -> tuple[list[dict[str, Any]], int]:
    """Records of a JSON-lines file and the number of lines that could not be read."""
    records: list[dict[str, Any]] = []
    torn = 0
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return records, torn
    for line in data.split(b"\n"):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError:
            torn += 1
            continue
        if isinstance(record, dict):
            records.append(record)
        else:
            torn += 1
    return records, torn


@contextlib.contextmanager
def ledger_lock(root: Path) -> Iterator[bool]:
    """An exclusive advisory lock on the ledger for the life of the process (the kernel drops
    it when the process dies). Yields False at once when another process holds it."""
    root.mkdir(parents=True, exist_ok=True)
    fd = os.open(root / LEDGER, os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True
    finally:
        os.close(fd)


def scheduled_minute(job: str) -> int | None:
    """The scheduled minute of a Job the CronJob created; None for any other name."""
    match = SCHEDULED_JOB_RE.fullmatch(job)
    return int(match.group(1)) if match else None


def exit_code(state: str) -> int:
    """0 when the night ran or was idle; 3 when it failed or was skipped for a condition
    somebody should see (the CronJob fails the Job on 3, with no second pod)."""
    return EXIT_OK if state in ("ran", "idle") else EXIT_CONDITION


def _waits(closed: dict[str, Any]) -> bool:
    """A closed comparison after which, twice in a row, nights wait: too small, or a probe that
    spent its calls without keeping a row (failed calls are no evidence either way)."""
    return closed.get("reason") == "gold_too_small" or (
        closed.get("reason") == "call_ceiling" and closed.get("probe") is True)


# ---- the night -----------------------------------------------------------------------------

@dataclass
class Night:
    root: Path
    job: str
    plan: Plan
    identity: IdentitySource
    generator: Generator
    agents: AgentLauncher
    now: Callable[[], float] = time.time
    sleep: Callable[[float], None] = time.sleep
    anchor: float = 0.0
    # Runs one batch of answers, each call in its own slot, results in the batch's order. None:
    # inline for one, a thread per slot above one. Tests inject a runner on the fake clock.
    batch: Callable[[list[Callable[[], Any]]], list[Any]] | None = None
    gate: CallGate = field(init=False)

    def __post_init__(self) -> None:
        # One gate for the whole night: a failed generator call and a failed answer count
        # toward the same failures in a row; _begin gives it the window and the call file.
        self.gate = CallGate(self.plan.pause_s, self.sleep, self.now,
                             self.plan.stop_after_failures, limit=self.plan.max_calls,
                             run=self.batch)

    @property
    def spent(self) -> int:
        return self.gate.spent

    @property
    def by_hand(self) -> bool:
        return scheduled_minute(self.job) is None

    @property
    def ledger_path(self) -> Path:
        return self.root / LEDGER

    @property
    def units_path(self) -> Path:
        return self.root / "nights" / self.job / "units.jsonl"

    @property
    def calls_path(self) -> Path:
        return self.root / "nights" / self.job / "calls.jsonl"

    def records(self) -> list[dict[str, Any]]:
        return read_lines(self.ledger_path)[0]

    def _log(self, record: dict[str, Any]) -> None:
        append_line(self.ledger_path, record)

    # -- state derived from the files --

    def _terminal(self, night: str) -> dict[str, Any] | None:
        return next((r for r in self.records()
                     if r.get("kind") == "night" and r.get("night") == night), None)

    def _errors(self) -> Counter[str]:
        """The night's failed calls by closed word, over every pod of it: failed answers from
        its units, failed generator calls from its call file."""
        errors = Counter(str(u["error"]) for u in read_lines(self.units_path)[0] if u.get("error"))
        records = read_lines(self.calls_path)[0]
        gold = {r.get("batch") for r in records
                if r.get("kind") == "charge" and r.get("step") == "gold"}
        failed = sum(int(r.get("failed", 0)) for r in records
                     if r.get("kind") == "settle" and r.get("batch") in gold)
        if failed:
            errors["model_error"] += failed
        return errors

    def _comparison_charges(self, comparison: int) -> int:
        """Model calls charged to a comparison's question generation, over every night."""
        total = 0
        for path in sorted((self.root / "nights").glob("*/calls.jsonl")):
            total += sum(int(r.get("calls", 0)) for r in read_lines(path)[0]
                         if r.get("kind") == "charge" and r.get("comparison") == comparison
                         and r.get("step") == "gold")
        return total

    def _part_path(self, comparison: Any, part: Any) -> Path:
        return self.root / "gold" / f"c{comparison}-p{part}.jsonl"

    def _part_manifest(self, comparison: Any, part: Any) -> dict[str, Any] | None:
        """A part's manifest when its digest matches the part's bytes; else None (orphan)."""
        path = self._part_path(comparison, part)
        try:
            manifest = json.loads(path.with_name(path.name + ".manifest.json").read_bytes())
            data = path.read_bytes()
        except (OSError, ValueError):
            return None
        if not isinstance(manifest, dict):
            return None
        if manifest.get("rows_sha256") != hashlib.sha256(data).hexdigest():
            return None
        return manifest

    def _parts(self, comparison: int) -> tuple[list[int], int, int]:
        """(complete part numbers, next fresh part number, orphan files) of a comparison."""
        numbers: set[int] = set()
        for path in (self.root / "gold").glob(f"c{comparison}-p*.jsonl"):
            tail = path.name[len(f"c{comparison}-p"):-len(".jsonl")]
            if tail.isdigit():
                numbers.add(int(tail))
        for r in self.records():
            if r.get("kind") == "part" and r.get("comparison") == comparison:
                numbers.add(int(r.get("part", 0)))
        complete = sorted(n for n in numbers if self._part_manifest(comparison, n) is not None)
        files = {n for n in numbers if self._part_path(comparison, n).exists()}
        return complete, (max(numbers) + 1 if numbers else 0), len(files - set(complete))

    def _own_parts(self, comparison: int) -> list[int]:
        """The complete parts this night opened."""
        return [p for p in sorted({int(r.get("part", 0)) for r in self.records()
                                   if r.get("kind") == "part" and r.get("night") == self.job
                                   and r.get("comparison") == comparison})
                if self._part_manifest(comparison, p) is not None]

    def _progress(self, comparison: int, parts: Sequence[int]) -> tuple[int, list[int]]:
        """(answered passages, the next part's sample positions) over a comparison's complete
        parts. A passage whose call failed is not answered: it never counts toward the
        comparison being too small, and once the sample order is spent it is asked again, up to
        PASSAGE_ATTEMPTS times in all. No position left: the order is spent."""
        asked: set[int] = set()
        answered: set[int] = set()
        failures: Counter[int] = Counter()
        spent_order = False
        for part in parts:
            manifest = self._part_manifest(comparison, part) or {}
            failed = {p for p in manifest.get("failed") or [] if type(p) is int}
            for position in manifest.get("positions") or []:
                if type(position) is not int:
                    continue
                asked.add(position)
                if position in failed:
                    failures[position] += 1
                else:
                    answered.add(position)
            spent_order = spent_order or manifest.get("exhausted") is True
        if not spent_order:
            cursor = max(asked, default=-1) + 1
            return len(answered), list(range(cursor, cursor + PART_PASSAGES))
        again = sorted(p for p, n in failures.items()
                       if p not in answered and n < PASSAGE_ATTEMPTS)
        return len(answered), again[:PART_PASSAGES]

    def _gold_rows(self, comparison: int, parts: Sequence[int]) -> list[dict[str, Any]]:
        rows: dict[str, dict[str, Any]] = {}
        for part in parts:
            for row in read_lines(self._part_path(comparison, part))[0]:
                if isinstance(row.get("id"), str):
                    rows.setdefault(row["id"], row)
        return sorted(rows.values(), key=lambda r: r["id"])

    def _units(self, comparison: int, own_night_only: bool = False) -> dict[tuple[str, str], dict[str, Any]]:
        """Every unit of a comparison on file; the first record of a (row, run) wins."""
        found: dict[tuple[str, str], dict[str, Any]] = {}
        paths = ([self.units_path] if own_night_only
                 else sorted((self.root / "nights").glob("*/units.jsonl")))
        for path in paths:
            for unit in read_lines(path)[0]:
                if unit.get("comparison") == comparison:
                    found.setdefault((str(unit.get("row")), str(unit.get("run"))), unit)
        return found

    def _comparisons(self) -> tuple[dict[int, dict[str, Any]], dict[int, dict[str, Any]]]:
        opened: dict[int, dict[str, Any]] = {}
        closed: dict[int, dict[str, Any]] = {}
        for r in self.records():
            if r.get("kind") == "comparison" and isinstance(r.get("comparison"), int):
                (opened if r.get("state") == "open" else closed).setdefault(r["comparison"], r)
        return opened, closed

    # -- stop rules --

    def _stop(self, cost: int) -> str | None:
        """The gate's refusal of a step that would cost this much, asked before the step starts
        (a part, an agent process): the stop, the scheduled window (a late start or a replaced
        pod ends with it), the ceiling with what the step can cost."""
        return self.gate.refusal(cost)

    # -- records --

    def _close(self, state: str, reason: str, **facts: Any) -> int:
        assert state in STATES and reason in REASONS
        record = {"kind": "night", "night": self.job, "state": state, "reason": reason,
                  "calls": self.gate.spent, "at": int(self.now()), **facts}
        errors = self._errors()
        if errors:
            record["errors"] = dict(sorted(errors.items()))
        self._log(record)
        return exit_code(state)

    def _close_comparison(self, comparison: int, state: str, reason: str, **facts: Any) -> None:
        if comparison in self._comparisons()[1]:
            return  # closed once; a repeat after a kill does not close it twice
        assert reason in REASONS
        self._log({"kind": "comparison", "comparison": comparison, "state": state,
                   "reason": reason, "night": self.job, **facts})

    # -- the night --

    def _begin(self) -> int | None:
        """The records every run of a night starts with. Returns the night's exit code when it
        is already decided (finished, killed after closing its comparison, or started more
        often than MAX_POD_STARTS), else None."""
        done = self._terminal(self.job)
        if done is not None:  # a second run of a finished night changes nothing
            return exit_code(str(done.get("state")))
        records = self.records()
        ended = {r.get("night") for r in records if r.get("kind") == "night"}
        for night in sorted({str(r.get("night")) for r in records if r.get("kind") == "start"}):
            if night != self.job and night not in ended:
                self._log({"kind": "night", "night": night, "state": "failed",
                           "reason": "interrupted", "at": int(self.now())})
        self._log({"kind": "start", "night": self.job, "at": int(self.now())})
        minute = scheduled_minute(self.job)
        starts = [int(r["at"]) for r in self.records()
                  if r.get("kind") == "start" and r.get("night") == self.job]
        self.anchor = float(minute * 60 if minute is not None else min(starts))
        self.gate.end = self.anchor + self.plan.window_minutes * 60
        self.gate.path = self.calls_path
        self.gate.restore(read_lines(self.calls_path)[0])
        closed_here = next((c for c in self._comparisons()[1].values()
                            if c.get("night") == self.job and c.get("reason") in _ENDS_NIGHT), None)
        if closed_here is not None:  # killed after closing its comparison, before its own record
            state, reason = _ENDS_NIGHT[str(closed_here["reason"])]
            facts: dict[str, Any] = {"comparison": closed_here["comparison"]}
            if reason == "complete":
                planned = int(closed_here.get("rows", 0)) * len(RUNS)
                facts["units"] = f"{planned}/{planned}"
            return self._close(state, reason, **facts)
        if len(starts) > MAX_POD_STARTS:
            # The Job ignores disruptions, so only this bounds the pods of one night.
            return self._close("failed", "interrupted", starts=len(starts))
        return None

    def refuse(self, state: str, reason: str) -> int:
        """A night that cannot start (its configuration does not load): the same start and
        terminal records as any night, and no call."""
        decided = self._begin()
        if decided is not None:
            return decided
        return self._close(state, reason)

    def _idle_since_last_close(self) -> int:
        """Nights that waited idle after the newest comparison closed (in ledger order); a
        rehearsal's wait is its own."""
        count = 0
        for r in self.records():
            if r.get("kind") == "comparison" and r.get("state") != "open":
                count = 0
            elif (r.get("kind") == "night" and r.get("reason") == "idle_gold_too_small"
                  and r.get("phase") != "rehearsal"):
                count += 1
        return count

    def _rehearsal_waited(self, release: str) -> int | None:
        """After two rehearsals in a row under a release kept no row from answered passages,
        nights wait idle; after IDLE_NIGHTS_BEFORE_PROBE of them the next night rehearses again
        (over other passages). Returns the waiting night's number, or None to rehearse."""
        tried: list[str] = []
        idle = 0
        for r in self.records():
            if (r.get("kind") != "night" or r.get("phase") != "rehearsal"
                    or r.get("release") != release):
                continue
            if r.get("reason") == "idle_gold_too_small":
                idle += 1
            else:
                tried.append(str(r.get("reason")))
                idle = 0
        if tried[-2:] == ["gold_too_small", "gold_too_small"] and idle < IDLE_NIGHTS_BEFORE_PROBE:
            return idle + 1
        return None

    def run(self) -> int:
        decided = self._begin()
        if decided is not None:
            return decided
        if self.now() >= self.gate.end:
            # A pod that starts after its window reads nothing and calls nothing.
            return self._close("ran", "window_closed")
        try:
            ident = self.identity.read()
        except Unreachable:
            return self._close("failed", "model_unreachable")
        except ModelNotListed:
            return self._close("failed", "model_not_listed")
        if not ident.servable:
            return self._close("skipped", "corpus_not_servable")
        digest = ident.digest(self.plan.rows)
        opened, closed = self._comparisons()
        current = next((opened[c] for c in sorted(opened, reverse=True) if c not in closed), None)
        if current is not None and current.get("identity") != digest:
            self._close_comparison(current["comparison"], "void", "identity_changed")
            current = None
        if self.by_hand or not any(
                r.get("kind") == "night" and r.get("reason") == "rehearsed"
                and r.get("release") == ident.release_digest for r in self.records()):
            return self._rehearse(ident)
        if current is None:
            same = [closed[c] for c in sorted(closed)
                    if opened.get(c, {}).get("identity") == digest]
            if same and same[-1].get("reason") == "complete":
                return self._close("idle", "idle_no_arm", comparison=same[-1]["comparison"])
            probe = False
            if len(same) >= 2 and all(_waits(c) for c in same[-2:]):
                # Waiting is left without a person: after IDLE_NIGHTS_BEFORE_PROBE idle
                # nights, one probe comparison, bounded in calls by Plan.probe_calls.
                waited = self._idle_since_last_close()
                if waited < IDLE_NIGHTS_BEFORE_PROBE:
                    return self._close("idle", "idle_gold_too_small", waited=waited + 1)
                probe = True
            number = max([0, *opened, *closed]) + 1
            record: dict[str, Any] = {
                "kind": "comparison", "comparison": number, "state": "open",
                "identity": digest, "settings": ident.settings_digest,
                "rows": self.plan.rows, "night": self.job}
            if probe:
                record["probe"] = True
            self._log(record)
            current = record
        return self._compare(int(current["comparison"]), ident, probe=current.get("probe") is True)

    @staticmethod
    def _gold_facts(kept: int, answered: int) -> dict[str, Any]:
        """Kept rows, answered passages and the usable-question rate (kept per answered)."""
        return {"kept": kept, "answered": answered,
                "rate": round(kept / answered, 3) if answered else None}

    def _compare(self, comparison: int, ident: Identity, probe: bool = False) -> int:
        plan = self.plan
        complete = self._parts(comparison)[0]
        rows = self._gold_rows(comparison, complete)
        while len(rows) < plan.rows:
            answered, positions = self._progress(comparison, complete)
            facts = self._gold_facts(len(rows), answered)
            # Too small only on answered passages: a model fault never voids a comparison.
            if (answered >= plan.passage_budget or not positions
                    or (probe and not rows and answered >= PROBE_PASSAGES)):
                self._close_comparison(comparison, "void", "gold_too_small", **facts)
                return self._close("skipped", "gold_too_small", comparison=comparison, **facts)
            grant = len(positions) * plan.passage_calls
            left = plan.probe_calls - self._comparison_charges(comparison) if probe and not rows else None
            self.gate.limit = plan.max_calls if left is None else min(
                plan.max_calls, self.gate.spent + max(0, left))
            stop = self._stop(grant)
            if stop is not None:
                if stop == "call_ceiling" and left is not None and left < grant:
                    # The probe spent its calls without keeping a row: closed, and the wait
                    # starts over (failed calls are no evidence about the corpus).
                    self._close_comparison(comparison, "void", "call_ceiling", probe=True, **facts)
                return self._close("ran", stop, comparison=comparison, phase="gold", **facts)
            ended = self._generate(comparison, self._parts(comparison)[1], seed=comparison,
                                   positions=positions, want=None, rows=rows)
            complete = self._parts(comparison)[0]
            rows = self._gold_rows(comparison, complete)
            if ended is not None:
                facts = self._gold_facts(len(rows), self._progress(comparison, complete)[0])
                return self._close(*ended, comparison=comparison, phase="gold", **facts)
        self.gate.limit = plan.max_calls
        facts = self._gold_facts(len(rows), self._progress(comparison, complete)[0])
        rows = rows[: plan.rows]

        have = self._units(comparison)
        stop = None
        for run in RUNS:
            todo = [r for r in rows if (r["id"], run) not in have]
            if not todo:
                continue
            outcome = self._ask_run(comparison, run, todo, ident)
            if outcome in ("agent_not_started", "config_mismatch"):
                return self._close("failed", outcome, comparison=comparison)
            if outcome is not None:
                stop = outcome
                break
        build = self.identity.build()
        if build is None:
            return self._close("failed", "model_unreachable", comparison=comparison)
        if build != ident.build:
            self._close_comparison(comparison, "void", "corpus_changed")
            return self._close("ran", "corpus_changed", comparison=comparison)
        have = self._units(comparison)
        planned = len(rows) * len(RUNS)
        on_file = sum(1 for r in rows for run in RUNS if (r["id"], run) in have)
        if on_file == planned:
            parts = self._parts(comparison)[0]
            self._close_comparison(comparison, "closed", "complete",
                                   **closing_numbers(rows, have, [
                                       self._part_manifest(comparison, p) or {} for p in parts]))
        return self._close("ran", stop or "complete", comparison=comparison,
                           units=f"{on_file}/{planned}", **facts)

    def _generate(self, comparison: int, part: int, *, seed: int, positions: Sequence[int],
                  want: int | None, rows: Sequence[dict[str, Any]]) -> tuple[str, str] | None:
        """Mark the part, ask its positions through the gate, write what was asked under a fresh
        name, then its manifest. Returns the (state, reason) that ends the night, or None when
        the part asked every position it could. A part the gate cut keeps the passages finished
        before the refused call; the rest are asked by a later part."""
        from mainframe_rag.eval.gold_candidates import question_key

        self._log({"kind": "part", "night": self.job, "comparison": comparison, "part": part})
        seen = {question_key(str(r.get("query", ""))) for r in rows}
        self.gate.tag = {"comparison": comparison, "step": "gold"}
        try:
            got = self.generator.part(seed=seed, positions=list(positions), want=want,
                                      seen=seen, gate=self.gate)
        except Unreachable:
            return "failed", "model_unreachable"
        except CorpusRefused:
            return "skipped", "corpus_not_servable"
        if got.asked or got.exhausted:     # an empty part past the end still marks the order spent
            data = b"".join(json.dumps(r, ensure_ascii=False, sort_keys=True).encode("utf-8") + b"\n"
                            for r in got.rows)
            path = self._part_path(comparison, part)
            write_gold(path, data)
            manifest: dict[str, Any] = {key: got.manifest[key] for key in ("counts", "seed", "rules_version")
                                        if key in got.manifest}
            manifest.update(rows_sha256=hashlib.sha256(data).hexdigest(), label=GOLD_LABEL,
                            positions=list(got.asked), failed=list(got.failed),
                            exhausted=got.exhausted, stopped=got.stopped)
            write_gold(path.with_name(path.name + ".manifest.json"),
                       (json.dumps(manifest, sort_keys=True) + "\n").encode("utf-8"))
        if got.stopped is not None:
            failed = comparison == 0 and got.stopped == "endpoint_pressure"
            return ("failed" if failed else "ran"), got.stopped
        return None

    def _ask_run(self, comparison: int, run: str, todo: Sequence[dict[str, Any]],
                 ident: Identity) -> str | None:
        """One agent process asks every row of one run through the night's gate, in batches the
        gate admits (at most plan.concurrency answers, fewer near the stop or the ceiling); the
        units are written in row order. No agent process starts when the gate would refuse its
        first answer. Returns the reason that ends the night, or None when the run's rows are
        all on file."""
        stop = self._stop(self.plan.start_calls + self.plan.unit_calls)
        if stop is not None:
            return stop
        self.gate.tag = {"comparison": comparison, "step": "start"}
        # The agent's own model calls (selection, prompt counts, the answer, its recovery) are
        # not gated one by one: its process is killed at the window's end, start-up included.
        stop_at = getattr(self.agents, "stop_at", None)
        if callable(stop_at):
            stop_at(self.gate.end, self.now)
        if self.plan.start_calls:
            # Its start-up prompt count is a model call: charged and gated like any other.
            try:
                agent = self.gate.call(functools.partial(self.agents.start, run),
                                       self.plan.start_calls, start=True)
            except GateStop as stop_:
                return stop_.reason
        else:
            agent = self.agents.start(run)
        if agent is None:
            return "window_closed" if self.now() >= self.gate.end else "agent_not_started"
        self.gate.tag = {"comparison": comparison, "step": "ask"}
        try:
            if tuple(agent.settings) != tuple(ident.settings):
                return "config_mismatch"
            rows = list(todo)
            at = 0
            while at < len(rows):
                batch = rows[at:at + self.plan.concurrency]
                try:
                    answers = self.gate.batch([functools.partial(agent.ask, row) for row in batch],
                                              self.plan.unit_calls, self.plan.concurrency, _answered)
                except GateStop as stop_:
                    return stop_.reason
                cut = False
                for row, answer in zip(batch, answers, strict=False):
                    if isinstance(answer, dict) and answer.get("cut") is True:
                        # Cut at the window's end: not asked (no unit, not a failed call; the
                        # charge stays), asked again by a later night.
                        cut = True
                        continue
                    append_line(self.units_path, self._unit(comparison, row, run, ident, answer))
                if cut:
                    return "window_closed"
                at += len(answers)
        finally:
            agent.stop()
        return None

    def _unit(self, comparison: int, row: dict[str, Any], run: str, ident: Identity,
              answer: dict[str, Any]) -> dict[str, Any]:
        """The allow-list: every field is set here from a closed rule, nothing is copied."""
        error = answer.get("error")
        unit: dict[str, Any] = {
            "night": self.job, "comparison": comparison, "row": _row_id(row.get("id")),
            "run": run, "settings": ident.settings_digest, "calls": self.plan.unit_calls,
            "error": _word(error, ERROR_CODES) if error is not None else None,
        }
        answered = unit["error"] is None
        unit.update(
            verdict=_word(answer.get("verdict"), VERDICTS) if answered else None,
            gold_packed=_flag(answer.get("gold_packed")) if answered else None,
            gold_cited=_flag(answer.get("gold_cited")) if answered else None,
            refused=_flag(answer.get("refused")) if answered else None,
            finish=_word(answer.get("finish"), FINISH_REASONS) if answered else None,
            state=_word(answer.get("state"), _verification_states()) if answered else None,
            prompt_tokens=_count(answer.get("prompt_tokens")),
            completion_tokens=_count(answer.get("completion_tokens")),
            reasoning_tokens=_count(answer.get("reasoning_tokens")),
            seconds=_seconds(answer.get("seconds")),
        )
        assert tuple(sorted(unit)) == tuple(sorted(UNIT_FIELDS))
        return unit

    def _rehearse(self, ident: Identity) -> int:
        """Every step at the smallest size: up to REHEARSAL_PASSAGES sampled from the night's
        own sample order, REHEARSAL_ROWS kept, each asked in both runs through the gate. Its
        rows are comparison 0, in no comparison's numbers. It passes when every answer it asked
        was answered; the stop key alone ends its asking."""
        facts: dict[str, Any] = {"phase": "rehearsal", "release": ident.release_digest}
        if not self.by_hand:
            waited = self._rehearsal_waited(ident.release_digest)
            if waited is not None:
                return self._close("idle", "idle_gold_too_small", waited=waited, **facts)
        complete = self._own_parts(0)
        if not complete:
            positions = list(range(REHEARSAL_PASSAGES))
            stop = self._stop(len(positions) * self.plan.passage_calls)
            if stop is not None:
                return self._close("failed" if stop == "endpoint_pressure" else "ran", stop, **facts)
            ended = self._generate(0, self._parts(0)[1], seed=rehearsal_seed(self.job),
                                   positions=positions, want=REHEARSAL_ROWS, rows=[])
            if ended is not None:
                return self._close(*ended, **facts)
            complete = self._own_parts(0)
        manifests = [self._part_manifest(0, p) or {} for p in complete]
        rows = self._gold_rows(0, complete)[:REHEARSAL_ROWS]
        if not rows:
            stopped = next((m["stopped"] for m in manifests if m.get("stopped") in REASONS), None)
            if stopped is not None:     # a replacement pod of a night the gate ended
                return self._close("failed" if stopped == "endpoint_pressure" else "ran", stopped, **facts)
            # Kept nothing from passages it answered: too small (it counts toward the wait). A
            # passage whose call failed is no evidence about the corpus: the model's fault.
            failed = any(m.get("failed") for m in manifests)
            return self._close("failed", "endpoint_pressure" if failed else "gold_too_small",
                               kept=0, **facts)
        for run in RUNS:
            have = self._units(0, own_night_only=True)
            todo = [r for r in rows if (r["id"], run) not in have]
            if not todo:
                continue
            outcome = self._ask_run(0, run, todo, ident)
            if outcome in ("agent_not_started", "config_mismatch", "endpoint_pressure"):
                return self._close("failed", outcome, **facts)
            if outcome is not None:
                return self._close("ran", outcome, **facts)
        have = self._units(0, own_night_only=True)
        if any(u.get("error") for u in have.values()):
            # Asked to the end below the stop, and an answer failed: not a pass.
            return self._close("failed", "endpoint_pressure", **facts)
        asked = sum(1 for r in rows for run in RUNS if (r["id"], run) in have)
        return self._close("ran", "rehearsed", kept=len(rows),
                           units=f"{asked}/{len(rows) * len(RUNS)}", **facts)


# ---- closed-rule field builders --------------------------------------------------------------

def _verification_states() -> tuple[str, ...]:
    from mainframe_rag.agent.answer import VERIFICATION_STATES

    return tuple(sorted(VERIFICATION_STATES))


def _word(value: Any, allowed: Sequence[str]) -> str:
    return value if isinstance(value, str) and value in allowed else "other"


def _flag(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _count(value: Any) -> int | None:
    return value if type(value) is int and 0 <= value < 10**9 else None


def _seconds(value: Any) -> float | None:
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        return None
    return round(float(value), 3)


_ROW_ID_RE = re.compile(r"GEN-[0-9a-f]{12}")


def _row_id(value: Any) -> str:
    return value if isinstance(value, str) and _ROW_ID_RE.fullmatch(value) else "invalid"


# ---- closing numbers -------------------------------------------------------------------------

def _percentiles(values: Sequence[float]) -> dict[str, float] | None:
    if not values:
        return None
    ordered = sorted(values)

    def at(q: float) -> float:
        return round(ordered[min(len(ordered) - 1, max(0, math.ceil(q * len(ordered)) - 1))], 3)

    return {"p50": at(0.5), "p95": at(0.95)}


def resolution(n: int, flip_rate: float) -> float | None:
    """The smallest net difference a later comparison of n rows against one baseline run
    could find (power 0.8, two-sided 0.05), when rows already differ at `flip_rate` between
    identical runs: n = (1.96 sqrt(pd) + 0.84 sqrt(pd - D^2))^2 / D^2 with pd = flip + D."""
    if n <= 0:
        return None

    def needed(d: float) -> float:
        pd = min(1.0, flip_rate + d)
        return (1.96 * math.sqrt(pd) + 0.84 * math.sqrt(max(0.0, pd - d * d))) ** 2 / (d * d)

    if needed(1.0) > n:
        return None
    low, high = 1e-6, 1.0
    for _ in range(60):
        mid = (low + high) / 2
        if needed(mid) <= n:
            high = mid
        else:
            low = mid
    return round(high, 4)


def closing_numbers(rows: Sequence[dict[str, Any]], have: dict[tuple[str, str], dict[str, Any]],
                    manifests: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """The numbers a baseline-only comparison closes with: counts, never text, never a rate
    presented as a result."""
    from mainframe_rag.eval.retrieval import OVERLAP_BANDS, overlap_band

    units = [have[(r["id"], run)] for r in rows for run in RUNS]
    answered = [u for u in units if u.get("error") is None]
    dropped: Counter[str] = Counter()
    kept = sampled = 0
    for m in manifests:
        counts = m.get("counts") or {}
        kept += int(counts.get("kept", 0))
        sampled += int(counts.get("sampled", 0))
        dropped.update({str(k): int(v) for k, v in (counts.get("dropped") or {}).items() if v})
    bands = Counter(overlap_band(r.get("lexical_overlap")) for r in rows)
    differ: dict[str, int] = {}
    for signal in SIGNALS:
        count = 0
        for r in rows:
            a, b = (have[(r["id"], run)] for run in RUNS)
            if a.get("error") is None and b.get("error") is None \
                    and a.get(signal) is not None and b.get(signal) is not None \
                    and a.get(signal) != b.get(signal):
                count += 1
        differ[signal] = count
    both = sum(1 for r in rows if all(have[(r["id"], run)].get("error") is None for run in RUNS))
    cited_known = sum(1 for r in rows if all(
        have[(r["id"], run)].get("gold_cited") is not None for run in RUNS))
    flip = differ["gold_cited"] / cited_known if cited_known else 0.0
    return {
        "rows": len(rows), "gold": GOLD_LABEL, "sampled": sampled, "kept": kept,
        "dropped": dict(sorted(dropped.items())),
        "bands": {band: bands[band] for band in OVERLAP_BANDS},
        "answered_both": both,
        "differ": differ,
        "refusals": {run: sum(1 for r in rows if have[(r["id"], run)].get("refused") is True)
                     for run in RUNS},
        "truncations": {run: sum(1 for r in rows if have[(r["id"], run)].get("finish") == "length")
                        for run in RUNS},
        "errors": {run: sum(1 for r in rows if have[(r["id"], run)].get("error") is not None)
                   for run in RUNS},
        "prompt_tokens": _percentiles([u["prompt_tokens"] for u in answered
                                       if u.get("prompt_tokens") is not None]),
        "completion_tokens": _percentiles([u["completion_tokens"] for u in answered
                                           if u.get("completion_tokens") is not None]),
        "seconds": _percentiles([u["seconds"] for u in answered if u.get("seconds") is not None]),
        "resolution": resolution(len(rows), flip),
    }


# ---- page and receipt ------------------------------------------------------------------------

def receipt(root: Path) -> str:
    """The last night as one JSON line of numbers and closed words (a termination message)."""
    records, torn = read_lines(root / LEDGER)
    nights = [r for r in records if r.get("kind") == "night"]
    last = nights[-1] if nights else {}
    out = {
        "v": 1, "night": last.get("night"), "state": last.get("state"),
        "reason": last.get("reason"), "comparison": last.get("comparison"),
        "units": last.get("units"), "calls": last.get("calls"), "kept": last.get("kept"),
        "errors": last.get("errors") or {}, "rate": last.get("rate"), "nights": len(nights),
        **{f"{state}_nights": sum(1 for n in nights if n.get("state") == state)
           for state in STATES},
        "torn": torn,
    }
    text = json.dumps(out, sort_keys=True, ensure_ascii=True)
    if len(text.encode()) > RECEIPT_MAX_BYTES:
        out["errors"] = {}
        text = json.dumps(out, sort_keys=True, ensure_ascii=True)
    return text


def page(root: Path, last: int = 14) -> str:
    """The ledger rendered as text: recent nights, then every closed comparison."""
    records, torn = read_lines(root / LEDGER)
    lines = [PAGE_HEAD, f"questions: {GOLD_LABEL}; runs compared on the same rows only", ""]
    lines.append(f"{'night':<40}{'state':<9}{'reason':<22}{'comp':<6}{'units':<10}{'calls':<7}errors")
    for r in [x for x in records if x.get("kind") == "night"][-last:]:
        errors = ",".join(f"{k}={v}" for k, v in sorted((r.get("errors") or {}).items())) or "-"
        lines.append(f"{r.get('night')!s:<40}{r.get('state')!s:<9}{r.get('reason')!s:<22}"
                     f"{r.get('comparison', '-')!s:<6}{r.get('units', '-')!s:<10}"
                     f"{r.get('calls', '-')!s:<7}{errors}")
    lines.append("")
    for state in STATES:
        lines.append(f"nights {state}: {sum(1 for x in records if x.get('kind') == 'night' and x.get('state') == state)}")
    lines.append("")
    for c in [x for x in records if x.get("kind") == "comparison" and x.get("state") != "open"]:
        head = f"comparison {c.get('comparison')}: {c.get('state')} ({c.get('reason')})"
        if c.get("reason") == "complete":
            differ = c.get("differ") or {}
            head += (
                f"  rows {c.get('rows')}  questions kept {c.get('kept')} of {c.get('sampled')} sampled"
                f"\n    dropped by filter: {_pairs(c.get('dropped'))}"
                f"\n    overlap bands: {_pairs(c.get('bands'))}"
                f"\n    rows that differ between base-1 and base-2: {_pairs(differ)}"
                f"\n    refusals: {_pairs(c.get('refusals'))}  truncations: {_pairs(c.get('truncations'))}"
                f"  errors: {_pairs(c.get('errors'))}"
                f"\n    prompt tokens {_pairs(c.get('prompt_tokens'))}  completion tokens "
                f"{_pairs(c.get('completion_tokens'))}  seconds per call {_pairs(c.get('seconds'))}"
                f"\n    smallest difference a comparison of this size could find at this flip rate: "
                f"{c.get('resolution')}")
        lines.append(head)
    if torn:
        lines.append(f"ledger lines that could not be read: {torn}")
    gold = root / "gold"
    if gold.is_dir():
        orphans = 0
        for path in gold.glob("c*-p*.jsonl"):
            manifest = path.with_name(path.name + ".manifest.json")
            try:
                ok = json.loads(manifest.read_bytes()).get("rows_sha256") == hashlib.sha256(
                    path.read_bytes()).hexdigest()
            except (OSError, ValueError, AttributeError):
                ok = False
            orphans += 0 if ok else 1
        if orphans:
            lines.append(f"question parts without a matching manifest (never read): {orphans}")
    return "\n".join(lines) + "\n"


def _pairs(value: Any) -> str:
    if not isinstance(value, dict) or not value:
        return "-"
    return " ".join(f"{k}={v}" for k, v in value.items())


# ---- the real seams --------------------------------------------------------------------------

@contextlib.contextmanager
def _environ(env: dict[str, str]) -> Iterator[None]:
    saved = dict(os.environ)
    os.environ.clear()
    os.environ.update(env)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


def child_env(base: dict[str, str]) -> dict[str, str]:
    """The one derivation of the agent process's environment from the pod's: every variable
    of a switched family removed, then each switch set off. The expected start-up list is
    read from this same environment (expected_settings), so the two cannot differ."""
    env = {k: v for k, v in base.items() if not k.startswith(CHILD_FAMILIES)}
    env.update(CHILD_SWITCHES)
    return env


def expected_settings(env: dict[str, str]) -> tuple[str, ...]:
    """The start-up list the agent process must report: the serving list with the switches.
    Raises pydantic's ValidationError when that environment does not load."""
    from mainframe_rag.config import Settings

    with _environ(child_env(env)):
        return tuple(Settings().away_from_default())


def _counts_through_completions(settings: Any) -> bool:
    """Whether the agent can count a prompt with a max_tokens=1 completion
    (agent/tokenizer.py build_tokenizer): completion_usage always, auto once /tokenize answers
    as not served, which the night cannot know beforehand; tokenize and estimate never."""
    return (getattr(settings, "llm_token_count_source", "auto") in ("auto", "completion_usage")
            and bool(getattr(settings, "llm_base_url", ""))
            and bool(getattr(settings, "llm_model_reasoning", "")))


def call_bounds(settings: Any) -> tuple[int, int]:
    """(model calls one answer can make, model calls one sampled passage can make), at most:
    selection when enabled (one more request with LLM_STREAM), one prompt count when it can go
    through a completion, the streamed answer and its one permitted recovery request; two
    generator calls per passage (each one more with LLM_STREAM). A prompt that must be trimmed
    adds one count per trim round (agent/answer.py), not counted here: the ceiling is exact in
    model requests when prompts fit."""
    stream = 2 if settings.llm_stream else 1
    count = 1 if _counts_through_completions(settings) else 0
    unit = 2 + count + (stream if settings.answer_select_enabled else 0)
    return unit, 2 * stream


def start_calls(settings: Any) -> int:
    """Model calls one agent process makes at its start, at most: auto's one start-up count."""
    return int(getattr(settings, "llm_token_count_source", "auto") == "auto"
               and _counts_through_completions(settings))


def rehearsal_calls(unit: int, passage: int, start: int) -> int:
    """A rehearsal's charge at its upper bound: its passages, its answers in both runs, and the
    start of one agent process per run."""
    return (REHEARSAL_PASSAGES * passage + REHEARSAL_ROWS * len(RUNS) * unit
            + len(RUNS) * start)


def _worst_settings() -> Any:
    from types import SimpleNamespace

    return SimpleNamespace(llm_stream=True, answer_select_enabled=True,
                           llm_token_count_source="auto", llm_base_url="x", llm_model_reasoning="m")


# The smallest SITE_EVAL_MAX_CALLS that can make progress: the rehearsal's upper bound with
# LLM_STREAM, selection and completion prompt counts on (validate's floor carries the number).
MIN_CALLS = rehearsal_calls(*call_bounds(_worst_settings()), start_calls(_worst_settings()))


def _service_errors() -> tuple[type[BaseException], ...]:
    """What a store or model endpoint raises when it cannot answer; a programming error is
    none of these and crashes the night (no record; the pod log names its class)."""
    import httpx2
    from qdrant_client.http.exceptions import ApiException

    return (OSError, httpx2.HTTPError, ApiException, ValueError, RuntimeError)


class SiteIdentity:
    def __init__(self, settings: Any, expected: tuple[str, ...], release: str) -> None:
        self._settings = settings
        self._expected = expected
        self._release = release

    def _generation(self) -> Any:
        from qdrant_client import AsyncQdrantClient

        from mainframe_rag.agent.serving import ServingGate
        from mainframe_rag.config import qdrant_pool_limits
        from mainframe_rag.ingest.rules_version import extraction_rules_version

        async def read() -> Any:
            client = AsyncQdrantClient(url=self._settings.qdrant_url,
                                       api_key=self._settings.qdrant_api_key,
                                       timeout=self._settings.qdrant_timeout_s,
                                       limits=qdrant_pool_limits(self._settings.qdrant_url))
            try:
                return await ServingGate(0.0).generation(
                    client, self._settings, extraction_rules_version(), fresh=True)
            finally:
                await client.close()

        return asyncio.run(read())

    def read(self) -> Identity:
        from mainframe_rag.eval.gold_candidates import _endpoint_lists_model

        listed = _endpoint_lists_model(self._settings)
        if listed is None:      # the listing could not be read
            raise Unreachable
        if listed is False:     # read, and the reasoning model id is not in it
            raise ModelNotListed
        try:
            generation = self._generation()
        except _service_errors():
            raise Unreachable from None
        if not generation.servable or generation.binding is None:
            return Identity(servable=False)
        return Identity(servable=True, release=self._release,
                        build=str(generation.binding.build_id),
                        model=str(self._settings.llm_model_reasoning), settings=self._expected)

    def build(self) -> str | None:
        try:
            generation = self._generation()
        except _service_errors():
            return None
        if not generation.servable or generation.binding is None:
            return None
        return str(generation.binding.build_id)


class _GatedModel:
    """The generator's model behind the night's gate: each completion admitted, charged, made,
    settled and followed by the pause (CallGate.call). A refused call leaves the part
    (GateStop); a failed one is the generator's model_error for that passage."""

    def __init__(self, model: Any, gate: CallGate, per_call: int) -> None:
        self._model = model
        self._gate = gate
        self._per_call = per_call
        self.stopped: str | None = None

    def complete(self, system: str, user: str) -> str:
        try:
            return str(self._gate.call(lambda: self._model.complete(system, user), self._per_call))
        except GateStop as stop:
            self.stopped = stop.reason
            raise


class SiteGenerator:
    """gold_candidates' sampler, prompts and filters, asked in parts of one sample list."""

    def __init__(self, settings: Any, per_call: int, client: Any = None, model: Any = None) -> None:
        self._settings = settings
        self._per_call = per_call
        self._client: Any = client
        self._model: Any = model
        self._corpus: Any = None
        self._classes: list[str] = []
        self._samples: dict[int, list[Any]] = {}

    def part(self, *, seed: int, positions: Sequence[int], want: int | None, seen: set[str],
             gate: CallGate) -> GoldPart:
        from mainframe_rag.agent.answer import HttpxLLMClient
        from mainframe_rag.eval import gold_candidates as gc
        from mainframe_rag.eval.datasets import DatasetError

        settings = self._settings
        model = _GatedModel(self._model if self._model is not None else gc._LLMModel(
            HttpxLLMClient(settings), settings.llm_reasoning_effort_simple), gate, self._per_call)
        outcomes: list[str | None] = []
        try:
            if self._corpus is None:
                if self._client is None:
                    from qdrant_client import QdrantClient

                    from mainframe_rag.config import qdrant_pool_limits

                    self._client = QdrantClient(url=settings.qdrant_url,
                                                api_key=settings.qdrant_api_key,
                                                timeout=settings.qdrant_timeout_s,
                                                limits=qdrant_pool_limits(settings.qdrant_url))
                corpus = gc.scan_corpus(self._client, collection=settings.qdrant_collection,
                                        classes=("diagnostic",))
                self._classes = [c for c in gc.TARGET_CLASSES if any(
                    gc.eligible_classes(p, [c]) for p in corpus.identities)]
                self._corpus = gc.Corpus(
                    corpus.alias, corpus.physical, corpus.identities, corpus.rules_version,
                    Counter(c for p in corpus.identities
                            for c in gc.eligible_classes(p, self._classes)))
            if seed not in self._samples:
                # The whole eligible corpus in the sampler's order: the order is the same
                # prefix for any count, so a part is a set of positions in it.
                self._samples[seed] = gc.stratified_sample(
                    self._corpus.identities, count=len(self._corpus.identities),
                    classes=self._classes, seed=seed)
            order = self._samples[seed]
            chosen = [p for p in positions if 0 <= p < len(order)]
            rows, manifest = gc.ask_samples(
                self._client, model, self._corpus, [order[p] for p in chosen],
                collection=settings.qdrant_collection, count=len(chosen) or 1,
                classes=self._classes, seed=seed, model_label=str(settings.llm_model_reasoning),
                model_request=gc.describe_model_request(settings), seen=seen, want=want,
                stop_on=(GateStop,), outcomes=outcomes)
        except (gc.Refused, DatasetError):
            raise CorpusRefused from None
        except _service_errors():
            raise Unreachable from None
        asked = chosen[:len(outcomes)]
        return GoldPart(
            rows=rows, manifest=manifest, asked=asked,
            failed=[p for p, code in zip(asked, outcomes, strict=True) if code == "model_error"],
            exhausted=(model.stopped is None and len(asked) == len(chosen) < len(positions)),
            stopped=model.stopped)


def answer_fields(row: dict[str, Any], entry: dict[str, Any]) -> dict[str, Any]:
    """The named fields of one judged eval row the night keeps. The join: an excerpt packed
    into the prompt is final hits[index - 1] (same doc id); it is gold when that hit's chunk is
    one of the row's gold chunks, and cited when the answer cited the excerpt."""
    from mainframe_rag.agent.answer import is_abstention
    from mainframe_rag.eval.answers import export_failure_label

    if row.get("verdict") == "error":
        failures = row.get("failures") or ["request error"]
        return {"error": error_code(export_failure_label(str(failures[0]))),
                "seconds": (row.get("elapsed_ms") or 0) / 1000}
    gold = {str(c) for c in entry.get("gold_chunk_ids") or []}
    hits = row.get("final_hits") or []
    packed: bool | None = None
    cited: bool | None = None
    meta = row.get("supplied_evidence_meta")
    if isinstance(meta, list):
        packed, cited = False, False
        unknown = False
        for item in meta:
            index = item.get("index")
            if type(index) is not int or not 1 <= index <= len(hits):
                continue
            hit = hits[index - 1]
            if hit.get("doc_id") != item.get("doc_id") or hit.get("chunk_id") not in gold:
                continue
            packed = True
            if item.get("cited") is True:
                cited = True
            elif item.get("cited") is None:
                unknown = True
        if not cited and unknown:
            cited = None
    answer = row.get("answer")
    return {
        "verdict": row.get("verdict"), "gold_packed": packed, "gold_cited": cited,
        "refused": bool(isinstance(answer, str) and is_abstention(answer)),
        "finish": row.get("finish_reason"), "state": row.get("verification_state"),
        "prompt_tokens": row.get("prompt_tokens"),
        "completion_tokens": row.get("completion_tokens"),
        "reasoning_tokens": row.get("reasoning_tokens"),
        "seconds": (row.get("elapsed_ms") or 0) / 1000,
    }


_CODED_RE = re.compile(r"(?:HTTP \d{3}|stream error) \(([a-z_?]+)\)")


def error_code(label: str) -> str:
    """An export failure label (answers.export_failure_label) as one closed word."""
    coded = _CODED_RE.fullmatch(label)
    if coded is not None:
        return _word(coded.group(1), ERROR_CODES) if coded.group(1) != "?" else "http_error"
    fixed = {"request error": "request_error", "malformed answer response": "malformed_response"}
    if label in fixed:
        return fixed[label]
    from mainframe_rag.eval.measurement import STREAM_INCOMPLETE, STREAM_MALFORMED, STREAM_OVERSIZE

    streams = {STREAM_INCOMPLETE: "stream_incomplete", STREAM_MALFORMED: "stream_malformed",
               STREAM_OVERSIZE: "stream_oversize"}
    return streams.get(label, "other")


class _WindowCut:
    """Kills an agent process (and its process group) with SIGKILL at end, as read by now: a
    draining server would go on making model calls after SIGTERM. fired_at (monotonic) is set
    before the kill, so an answer that came back as an error after it is known to be cut."""

    def __init__(self, proc: subprocess.Popen[bytes], end: float, now: Callable[[], float]) -> None:
        self._proc = proc
        self._end = end
        self._now = now
        self._done = threading.Event()
        self.fired_at: float | None = None
        self._thread = threading.Thread(target=self._watch, name="site-eval-window-cut", daemon=True)
        if math.isfinite(end):
            self._thread.start()

    def _watch(self) -> None:
        while not self._done.is_set():
            left = self._end - self._now()
            if left <= 0:
                self.fired_at = time.monotonic()
                with contextlib.suppress(OSError):
                    os.killpg(self._proc.pid, SIGKILL)
                with contextlib.suppress(OSError):
                    self._proc.kill()
                return
            # At most a second between reads, so a stepped clock is seen within one.
            self._done.wait(min(left, 1.0))

    def cancel(self) -> None:
        self._done.set()


class SiteAgent:
    """One agent process on 127.0.0.1; its output goes to a file under /tmp, never the pod log."""

    def __init__(self, proc: subprocess.Popen[bytes], port: int, settings: tuple[str, ...],
                 log_path: Path, cut: _WindowCut | None = None) -> None:
        import httpx2

        self._proc = proc
        self._log_path = log_path
        self._cut = cut
        self.settings = settings
        self._client = httpx2.Client(base_url=f"http://127.0.0.1:{port}",
                                     timeout=AGENT_REQUEST_TIMEOUT_S)

    def ask(self, row: dict[str, Any]) -> dict[str, Any]:
        from mainframe_rag.eval.answers import run_query

        started = time.monotonic()
        judged = run_query(self._client, row, temperature=0.0, stream=True)
        returned = time.monotonic()
        fields = answer_fields(judged, row)
        fired = self._cut.fired_at if self._cut is not None else None
        if fields.get("error") is not None and fired is not None and fired <= returned:
            return {"cut": True}
        if fields.get("seconds") is None:
            fields["seconds"] = time.monotonic() - started
        return fields

    def stop(self) -> None:
        if self._cut is not None:
            self._cut.cancel()
        self._client.close()
        self._proc.terminate()
        try:
            self._proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self._proc.kill()
            self._proc.wait()
        self._log_path.unlink(missing_ok=True)


def startup_settings(log_text: str) -> tuple[str, ...] | None:
    """The agent's start-up list of settings away from default, from its own log line."""
    for line in log_text.splitlines():
        start = line.find("{")
        if start < 0 or "settings_away_from_default" not in line:
            continue
        try:
            record = json.loads(line[start:])
        except ValueError:
            continue
        values = record.get("settings") if isinstance(record, dict) else None
        if record.get("action") == "settings_away_from_default" and isinstance(values, list):
            return tuple(str(v) for v in values)
    return None


class SiteAgents:
    def __init__(self, env: dict[str, str], tmp: Path, start_s: float = AGENT_START_S,
                 argv: Sequence[str] | None = None) -> None:
        self._env = child_env(env)
        self._tmp = tmp
        self._start_s = start_s
        self._argv = list(argv) if argv is not None else [
            sys.executable, "-m", "uvicorn", "mainframe_rag.agent.app:app", "--host", "127.0.0.1"]
        self._end = math.inf
        self._now: Callable[[], float] = time.time

    def stop_at(self, end: float, now: Callable[[], float]) -> None:
        self._end, self._now = end, now

    def start(self, run: str) -> SiteAgent | None:
        import httpx2

        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        fd, name = tempfile.mkstemp(prefix=f"site-eval-agent-{run}-", suffix=".log", dir=self._tmp)
        log_path = Path(name)
        with os.fdopen(fd, "wb") as out:
            proc = subprocess.Popen([*self._argv, "--port", str(port)], env=self._env,
                                    stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                    start_new_session=True)
        cut = _WindowCut(proc, self._end, self._now)      # armed at spawn: start-up included
        deadline = time.monotonic() + self._start_s
        settings: tuple[str, ...] | None = None
        while time.monotonic() < deadline and proc.poll() is None:
            if settings is None:
                settings = startup_settings(log_path.read_text(encoding="utf-8", errors="replace"))
            if settings is not None:
                try:
                    if httpx2.get(f"http://127.0.0.1:{port}/livez", timeout=2.0).status_code == 200:
                        return SiteAgent(proc, port, settings, log_path, cut)
                except httpx2.HTTPError:
                    pass
            time.sleep(0.5)
        cut.cancel()
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        log_path.unlink(missing_ok=True)
        return None


# ---- command line ----------------------------------------------------------------------------

_INT_RE = re.compile(r"[0-9]{1,6}")


def _bounded(env: dict[str, str], name: str, low: float, high: float, default: float,
             integer: bool = True) -> float:
    """An unset or empty key is its default; any other value outside the key's form or range
    raises PlanError (validate refuses it first: such a value was set by hand). The chart
    renders an integer key as digits and a number as Helm prints it (which may use an
    exponent)."""
    raw = env.get(name, "").strip()
    if not raw:
        return default
    if integer and not _INT_RE.fullmatch(raw):
        raise PlanError
    try:
        value = float(raw)
    except ValueError:
        raise PlanError from None
    if not math.isfinite(value) or not low <= value <= high:
        raise PlanError
    return value


def plan_from_env(env: dict[str, str], settings: Any) -> Plan:
    unit, passage = call_bounds(settings)
    concurrency = int(_bounded(env, "SITE_EVAL_CONCURRENCY", 1, MAX_CONCURRENCY, 1))
    admitted = int(getattr(settings, "request_max_concurrent", 0) or 0)
    if admitted and concurrency > admitted:
        # The night's own agent would refuse the extra answers, and a refusal counts as a
        # failed call: a night that could only ever end as endpoint pressure.
        raise PlanError
    return Plan(rows=int(_bounded(env, "SITE_EVAL_ROWS", 48, 400, 200)),
                window_minutes=int(_bounded(env, "SITE_EVAL_WINDOW_MINUTES", 30, 720, 240)),
                max_calls=int(_bounded(env, "SITE_EVAL_MAX_CALLS", MIN_CALLS, MAX_CALLS, 600)),
                pause_s=_bounded(env, "SITE_EVAL_PAUSE_S", 0, 60, 2, integer=False),
                unit_calls=unit, passage_calls=passage, concurrency=concurrency,
                start_calls=start_calls(settings),
                stop_after_failures=int(_bounded(env, "SITE_EVAL_STOP_AFTER_FAILURES", 1,
                                                 MAX_STOP_AFTER_FAILURES, PRESSURE_STOP)))


def job_name(env: dict[str, str]) -> str:
    raw = env.get("SITE_EVAL_JOB", "")
    return raw if JOB_NAME_RE.fullmatch(raw) else HAND_JOB


def write_receipt(path: Path, text: str) -> None:
    # Outside a pod there may be no termination log; the page still prints.
    with contextlib.suppress(OSError):
        path.write_text(text + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="One night of the scheduled site evaluation (text-free records only).")
    parser.add_argument("--root", type=Path, required=True, help="the evaluation claim")
    parser.add_argument("--termination-log", type=Path, default=Path(TERMINATION_LOG))
    args = parser.parse_args(argv)
    try:
        return _main(args.root, args.termination_log)
    except Exception as exc:  # noqa: BLE001 — a crash prints its class only, never a message
        print(f"site evaluation: stopped without a record ({type(exc).__name__})", file=sys.stderr)
        return 1


class _NoSeam:
    """The seams of a night that ends before any is used (its configuration did not load)."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError("a refused night uses no seam")


def _main(root: Path, termination_log: Path, env: dict[str, str] | None = None) -> int:
    env = dict(os.environ) if env is None else env
    with ledger_lock(root) as held:
        if not held:
            print("site evaluation: another process holds the ledger; nothing was written")
            write_receipt(termination_log, json.dumps(
                {"v": 1, "state": LOCK_HELD, "night": job_name(env)}, sort_keys=True))
            return EXIT_CONDITION
        from pydantic import ValidationError

        from mainframe_rag.config import Settings

        try:
            expected = expected_settings(env)
            with _environ(child_env(env)):
                settings = Settings()
            plan = plan_from_env(env, settings)
        except (ValidationError, PlanError):
            # The configuration does not load: a terminal record and a receipt, never the
            # validation text (it can quote a value).
            code = Night(root=root, job=job_name(env), plan=Plan(), identity=_NoSeam(),
                         generator=_NoSeam(), agents=_NoSeam()).refuse("failed", "config_mismatch")
        else:
            night = Night(
                root=root, job=job_name(env), plan=plan,
                identity=SiteIdentity(settings, expected, env.get("IMAGE_SHA", "")),
                generator=SiteGenerator(settings, plan.passage_calls // 2),
                agents=SiteAgents(env, Path(tempfile.gettempdir())),
            )
            code = night.run()
        print(page(root), end="")
        write_receipt(termination_log, receipt(root))
        return code


if __name__ == "__main__":
    raise SystemExit(main())
