"""One night of the scheduled site evaluation (ADR-0020; docs/eval.md "Scheduled evaluation
at a site").

    python -m mainframe_rag.eval.site_night --root /lab

The pod the chart renders with SITE_EVAL_ENABLED runs this once per Job. A night is a Job: its
key is the Job's name (the pod's own job-name label, through the downward API), its window is
the scheduled one and its call ceiling covers every pod of it. Every state is derived from three
append-only kinds of file on the claim, so a pod can be killed anywhere and the same night run
again:

    ledger.jsonl                       start, spend, comparison and night records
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
import hashlib
import json
import math
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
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
# The defaults are the maintainer's (2026-12-08): one answer at a time, and the night ends
# after three failed calls in a row. Both are site keys; the bounds are as built.
# At most four answers in flight: the night shares the model and its gateway key with the
# serving users, and a batch is counted against the ceiling before it is asked, so a larger
# batch only adds calls made after a stop. Question generation stays one call at a time at
# every value: its sample order, de-duplication and stop at the wanted rows are sequential.
MAX_CONCURRENCY = 4
PRESSURE_STOP = 3
# 1 ends the night at the first failed call; above 10 a model that fails every call would be
# asked ten times, each a full timeout plus the pause, before the night ends.
MAX_STOP_AFTER_FAILURES = 10
# After two comparisons in a row end too small, nights wait idle; after this many idle nights
# the next night opens one probe comparison, which is closed too small again as soon as
# PROBE_PASSAGES answered passages have kept no row (at most PROBE_PASSAGES x the passage
# bound in calls), and otherwise runs on as an ordinary comparison.
IDLE_NIGHTS_BEFORE_PROBE = 6
PROBE_PASSAGES = 20
# The smallest SITE_EVAL_MAX_CALLS that can make progress: the rehearsal's upper bound with
# LLM_STREAM and selection on (20 passages x 4 + 4 answers x 4 = 96 counted calls), rounded.
MIN_CALLS = 100
MAX_CALLS = 20000
AGENT_START_S = 300.0
AGENT_REQUEST_TIMEOUT_S = 900.0

# A Job the CronJob creates is named <cronjob>-<minutes since the epoch of its scheduled time>.
SCHEDULED_JOB_RE = re.compile(r"rag-site-eval-([0-9]{1,12})")
JOB_NAME_RE = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
HAND_JOB = "by-hand"

# The serving integrations evaluation traffic must not reach, switched off in the agent
# process the night starts (and only there): feedback, metrics, the console, z/OS reads and
# tool research. Each switch is set off and every other variable of its family (a tool list,
# an endpoint, a Secret, a key) is removed, so no setting that depends on the switch is left
# to fail validation or to be compared. Trace export is off by removing its family. Research
# mode stays as served: it adds model calls only to a request that asks for it, and the
# night's requests never do.
CHILD_SWITCHES = {
    "FEEDBACK_ENABLED": "false",
    "METRICS_ENABLED": "false",
    "UI_ENABLED": "false",
    "ZOWE_MCP_ENABLED": "false",
    "TOOL_RESEARCH_ENABLED": "false",
}
CHILD_FAMILIES = ("FEEDBACK_", "METRICS_", "UI_", "ZOWE_MCP_", "TOOL_RESEARCH_",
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
}


class Unreachable(Exception):
    """The model endpoint or the store could not be read. Carries no message."""


class CorpusRefused(Exception):
    """The corpus cannot give generated questions (the generator's own refusals)."""


class ModelNotListed(Exception):
    """The endpoint's model listing was read and does not name the reasoning model."""


class EndpointPressure(Exception):
    """The plan's number of model calls in a row failed, in whatever step: the night ends. Its own
    class, so neither the generator's per-passage catch nor a service-error catch takes it."""


class PlanError(Exception):
    """A SITE_EVAL_* value outside its range or not a number (validate refuses it first)."""


@dataclass
class CallGate:
    """The load envelope every model call of a night passes, generation and asking alike:
    after each call the pause, and the count of failed calls in a row, which raises
    EndpointPressure at `stop`. A call made in a batch of answers pauses in its own slot and
    is counted by the night in row order (count)."""

    pause_s: float
    sleep: Callable[[float], None]
    stop: int = PRESSURE_STOP
    failed_in_row: int = 0

    def after(self, ok: bool) -> None:
        self.sleep(self.pause_s)
        self.count(ok)

    def count(self, ok: bool) -> None:
        if ok:
            self.failed_in_row = 0
            return
        self.failed_in_row += 1
        if self.failed_in_row >= self.stop:
            raise EndpointPressure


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
    """One part's kept rows, the generator's manifest, and the model calls it made (an upper
    bound). `model_errors` counts sampled passages whose call failed, `failed_calls` the
    failed calls; `pressure` marks a part the gate stopped (nothing of it is kept)."""

    rows: list[dict[str, Any]]
    manifest: dict[str, Any]
    calls: int
    sampled: int
    model_errors: int
    failed_calls: int = 0
    pressure: bool = False


class IdentitySource(Protocol):
    def read(self) -> Identity: ...          # raises Unreachable
    def build(self) -> str | None: ...       # the corpus build now; None when unreadable


class Generator(Protocol):
    # Asks the passages at [start, start + size) of the comparison's sample order, every call
    # through `gate`. Raises Unreachable or CorpusRefused.
    def part(self, *, seed: int, start: int, size: int, want: int | None, seen: set[str],
             gate: CallGate) -> GoldPart: ...


class AgentProcess(Protocol):
    settings: tuple[str, ...]                  # the process's own start-up list

    def ask(self, row: dict[str, Any]) -> dict[str, Any]: ...
    def stop(self) -> None: ...


class AgentLauncher(Protocol):
    def start(self, run: str) -> AgentProcess | None: ...   # None: no start-up line in time


@dataclass(frozen=True)
class Plan:
    rows: int = 200
    window_minutes: int = 240
    max_calls: int = 600
    pause_s: float = 2.0
    unit_calls: int = 3        # model calls one answer can make, at most
    passage_calls: int = 2     # model calls one sampled passage can make, at most
    concurrency: int = 1       # answers in flight at once; generation is always one at a time
    stop_after_failures: int = PRESSURE_STOP

    @property
    def passage_budget(self) -> int:
        """Answered passages a comparison may ask before it is too small."""
        return self.rows * SAMPLES_PER_ROW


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
    spent: int = 0
    anchor: float = 0.0
    errors: Counter[str] = field(default_factory=Counter)
    # Runs one batch of answers, each call in its own slot, results in the batch's order. None:
    # inline for one, a thread per slot above one. Tests inject a runner on the fake clock.
    batch: Callable[[list[Callable[[], Any]]], list[Any]] | None = None
    gate: CallGate = field(init=False)

    def __post_init__(self) -> None:
        # One gate for the whole night: a failed generator call and a failed answer count
        # toward the same failures in a row.
        self.gate = CallGate(self.plan.pause_s, self.sleep, self.plan.stop_after_failures)

    @property
    def by_hand(self) -> bool:
        return scheduled_minute(self.job) is None

    @property
    def ledger_path(self) -> Path:
        return self.root / LEDGER

    @property
    def units_path(self) -> Path:
        return self.root / "nights" / self.job / "units.jsonl"

    def records(self) -> list[dict[str, Any]]:
        return read_lines(self.ledger_path)[0]

    def _log(self, record: dict[str, Any]) -> None:
        append_line(self.ledger_path, record)

    # -- state derived from the files --

    def _terminal(self, night: str) -> dict[str, Any] | None:
        return next((r for r in self.records()
                     if r.get("kind") == "night" and r.get("night") == night), None)

    def _spent(self) -> int:
        """Model calls of this night over every pod of it: each generation debit (settled by
        its part's manifest, or by a settle record) plus every unit on file."""
        records = self.records()
        settled = {(r.get("comparison"), r.get("part")): r.get("calls", 0)
                   for r in records if r.get("kind") == "settled"}
        total = 0
        for r in records:
            if r.get("kind") != "spend" or r.get("night") != self.job:
                continue
            key = (r.get("comparison"), r.get("part"))
            manifest = self._part_manifest(*key)
            if manifest is not None:
                total += int(manifest.get("calls", 0))
            else:
                total += int(settled.get(key, r.get("calls", 0)))
        for unit in read_lines(self.units_path)[0]:
            total += int(unit.get("calls", 0))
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
            if r.get("kind") == "spend" and r.get("comparison") == comparison:
                numbers.add(int(r.get("part", 0)))
        complete = sorted(n for n in numbers if self._part_manifest(comparison, n) is not None)
        files = {n for n in numbers if self._part_path(comparison, n).exists()}
        return complete, (max(numbers) + 1 if numbers else 0), len(files - set(complete))

    def _progress(self, comparison: int, parts: Sequence[int]) -> tuple[int, int, bool]:
        """(next position in the sample order, answered passages, sample order exhausted)
        over a comparison's complete parts. A passage whose call failed is asked (it moves the
        position) but not answered: it never counts toward the comparison being too small."""
        cursor = answered = 0
        exhausted = False
        for part in parts:
            manifest = self._part_manifest(comparison, part) or {}
            counts = manifest.get("counts") or {}
            sampled = int(counts.get("sampled", 0))
            failed = int((counts.get("dropped") or {}).get("model_error", 0))
            cursor += sampled
            answered += max(0, sampled - failed)
            exhausted = exhausted or bool(manifest.get("exhausted"))
        return cursor, answered, exhausted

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
        """The window is the scheduled one (a late start or a replaced pod ends with it); the
        ceiling counts what the next step can cost before it is spent."""
        if self.now() >= self.anchor + self.plan.window_minutes * 60:
            return "window_closed"
        if self.spent + cost > self.plan.max_calls:
            return "call_ceiling"
        return None

    # -- records --

    def _close(self, state: str, reason: str, **facts: Any) -> int:
        assert state in STATES and reason in REASONS
        record = {"kind": "night", "night": self.job, "state": state, "reason": reason,
                  "calls": self.spent, "at": int(self.now()), **facts}
        if self.errors:
            record["errors"] = dict(sorted(self.errors.items()))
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
        is already decided (finished, or killed after closing its comparison), else None."""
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
        first = min(int(r["at"]) for r in self.records()
                    if r.get("kind") == "start" and r.get("night") == self.job)
        self.anchor = float(minute * 60 if minute is not None else first)
        self.spent = self._spent()
        self.errors = Counter(str(u["error"]) for u in read_lines(self.units_path)[0] if u.get("error"))
        closed_here = next((c for c in self._comparisons()[1].values()
                            if c.get("night") == self.job and c.get("reason") in _ENDS_NIGHT), None)
        if closed_here is not None:  # killed after closing its comparison, before its own record
            state, reason = _ENDS_NIGHT[str(closed_here["reason"])]
            facts: dict[str, Any] = {"comparison": closed_here["comparison"]}
            if reason == "complete":
                planned = int(closed_here.get("rows", 0)) * len(RUNS)
                facts["units"] = f"{planned}/{planned}"
            return self._close(state, reason, **facts)
        return None

    def refuse(self, state: str, reason: str) -> int:
        """A night that cannot start (its configuration does not load): the same start and
        terminal records as any night, and no call."""
        decided = self._begin()
        if decided is not None:
            return decided
        return self._close(state, reason)

    def _idle_since_last_close(self) -> int:
        """Nights that waited idle after the newest comparison closed (in ledger order)."""
        count = 0
        for r in self.records():
            if r.get("kind") == "comparison" and r.get("state") != "open":
                count = 0
            elif r.get("kind") == "night" and r.get("reason") == "idle_gold_too_small":
                count += 1
        return count

    def run(self) -> int:
        decided = self._begin()
        if decided is not None:
            return decided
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
            if len(same) >= 2 and all(c.get("reason") == "gold_too_small" for c in same[-2:]):
                # Waiting is left without a person: after IDLE_NIGHTS_BEFORE_PROBE idle
                # nights, one probe comparison, bounded by PROBE_PASSAGES answered passages.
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
        complete, fresh, _ = self._parts(comparison)
        rows = self._gold_rows(comparison, complete)
        while len(rows) < plan.rows:
            cursor, answered, exhausted = self._progress(comparison, complete)
            facts = self._gold_facts(len(rows), answered)
            # Too small only on answered passages: a model fault never voids a comparison.
            if (answered >= plan.passage_budget or exhausted
                    or (probe and not rows and answered >= PROBE_PASSAGES)):
                self._close_comparison(comparison, "void", "gold_too_small", **facts)
                return self._close("skipped", "gold_too_small", comparison=comparison, **facts)
            grant = PART_PASSAGES * plan.passage_calls
            stop = self._stop(grant)
            if stop is not None:
                return self._close("ran", stop, comparison=comparison, phase="gold", **facts)
            ended = self._generate(comparison, fresh, seed=comparison, start=cursor,
                                   size=PART_PASSAGES, want=None, rows=rows)
            if ended is not None:
                return self._close(*ended, comparison=comparison, phase="gold", **facts)
            complete, fresh, _ = self._parts(comparison)
            rows = self._gold_rows(comparison, complete)
        facts = self._gold_facts(len(rows), self._progress(comparison, complete)[1])
        rows = rows[: plan.rows]

        have = self._units(comparison)
        stop = None
        for run in RUNS:
            todo = [r for r in rows if (r["id"], run) not in have]
            if not todo:
                continue
            stop = self._stop(plan.unit_calls)
            if stop:
                break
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

    def _generate(self, comparison: int, part: int, *, seed: int, start: int, size: int,
                  want: int | None, rows: Sequence[dict[str, Any]]) -> tuple[str, str] | None:
        """Debit, ask one part through the gate, write it under a fresh name, then its
        manifest. Returns the (state, reason) that ends the night, or None when the part is
        complete. A part the gate stopped is settled at the calls made and never written: its
        passages are asked again by a later part."""
        from mainframe_rag.eval.gold_candidates import question_key

        grant = size * self.plan.passage_calls
        self._log({"kind": "spend", "night": self.job, "comparison": comparison, "part": part,
                   "calls": grant})
        self.spent = self._spent()
        seen = {question_key(str(r.get("query", ""))) for r in rows}
        try:
            got = self.generator.part(seed=seed, start=start, size=size, want=want, seen=seen,
                                      gate=self.gate)
        except Unreachable:
            return "failed", "model_unreachable"
        except CorpusRefused:
            self._log({"kind": "settled", "comparison": comparison, "part": part, "calls": 0})
            self.spent = self._spent()
            return "skipped", "corpus_not_servable"
        if got.failed_calls:
            self.errors["model_error"] += got.failed_calls
        if got.pressure:
            self._log({"kind": "settled", "comparison": comparison, "part": part,
                       "calls": min(got.calls, grant)})
            self.spent = self._spent()
            return "ran" if comparison else "failed", "endpoint_pressure"
        data = b"".join(json.dumps(r, ensure_ascii=False, sort_keys=True).encode("utf-8") + b"\n"
                        for r in got.rows)
        path = self._part_path(comparison, part)
        write_gold(path, data)
        manifest: dict[str, Any] = {key: got.manifest[key] for key in ("counts", "seed", "rules_version")
                    if key in got.manifest}
        manifest.update(rows_sha256=hashlib.sha256(data).hexdigest(),
                        calls=min(got.calls, grant), label=GOLD_LABEL,
                        exhausted=want is None and got.sampled < size)
        write_gold(path.with_name(path.name + ".manifest.json"),
                   (json.dumps(manifest, sort_keys=True) + "\n").encode("utf-8"))
        self.spent = self._spent()
        return None

    def _ask_run(self, comparison: int, run: str, todo: Sequence[dict[str, Any]],
                 ident: Identity) -> str | None:
        """One agent process asks every row of one run through the night's gate, in batches of
        at most plan.concurrency answers: every answer of a batch is counted against the
        ceiling before the batch is asked, each slot pauses after its call, and the units are
        written and their failures counted in row order. Up to concurrency - 1 answers of the
        batch in which the stop is reached have already been made. Returns the reason that
        ends the night, or None when the run's rows are all on file."""
        agent = self.agents.start(run)
        if agent is None:
            return "agent_not_started"
        try:
            if tuple(agent.settings) != tuple(ident.settings):
                return "config_mismatch"
            rows = list(todo)
            at = 0
            while at < len(rows):
                width, stop = 0, None
                for k in range(min(self.plan.concurrency, len(rows) - at)):
                    stop = self._stop(self.plan.unit_calls * (k + 1))
                    if stop:
                        break
                    width = k + 1
                if not width:
                    return stop
                batch = rows[at:at + width]
                at += width
                answers = self._ask_batch(agent, batch)
                for row, answer in zip(batch, answers, strict=True):
                    unit = self._unit(comparison, row, run, ident, answer)
                    append_line(self.units_path, unit)
                    self.spent += unit["calls"]
                    if unit["error"] is not None:
                        self.errors[unit["error"]] += 1
                    try:
                        if self.plan.concurrency == 1:
                            self.gate.after(unit["error"] is None)
                        else:
                            self.gate.count(unit["error"] is None)
                    except EndpointPressure:
                        return "endpoint_pressure"
        finally:
            agent.stop()
        return None

    def _ask_batch(self, agent: AgentProcess, batch: list[dict[str, Any]]) -> list[Any]:
        if self.plan.concurrency == 1:
            return [agent.ask(row) for row in batch]      # the gate pauses after the record

        def slot(row: dict[str, Any]) -> Callable[[], Any]:
            def call() -> Any:
                answer = agent.ask(row)
                self.gate.sleep(self.gate.pause_s)        # this slot's pause after its call
                return answer
            return call

        calls = [slot(row) for row in batch]
        if self.batch is not None:
            return self.batch(calls)
        with ThreadPoolExecutor(max_workers=len(calls)) as pool:
            futures = [pool.submit(call) for call in calls]
            return [f.result() for f in futures]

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
        """Every step at the smallest size: up to REHEARSAL_PASSAGES sampled, REHEARSAL_ROWS
        kept, each asked in both runs. Its rows are comparison 0, in no comparison's numbers."""
        own_parts = sorted({int(r.get("part", 0)) for r in self.records()
                            if r.get("kind") == "spend" and r.get("night") == self.job
                            and r.get("comparison") == 0})
        complete = [p for p in own_parts if self._part_manifest(0, p) is not None]
        if not complete:
            grant = REHEARSAL_PASSAGES * self.plan.passage_calls
            stop = self._stop(grant)
            if stop:
                return self._close("ran", stop, phase="rehearsal")
            ended = self._generate(0, self._parts(0)[1], seed=0, start=0,
                                   size=REHEARSAL_PASSAGES, want=REHEARSAL_ROWS, rows=[])
            if ended is not None:
                return self._close(*ended, phase="rehearsal")
            complete = [p for p in sorted({int(r.get("part", 0)) for r in self.records()
                                           if r.get("kind") == "spend"
                                           and r.get("night") == self.job
                                           and r.get("comparison") == 0})
                        if self._part_manifest(0, p) is not None]
        rows = self._gold_rows(0, complete)[:REHEARSAL_ROWS]
        if not rows:
            return self._close("failed", "gold_too_small", phase="rehearsal", kept=0)
        for run in RUNS:
            have = self._units(0, own_night_only=True)
            if any(u.get("error") for u in have.values()):
                break
            todo = [r for r in rows if (r["id"], run) not in have]
            if not todo:
                continue
            outcome = self._ask_run(0, run, todo, ident)
            if outcome in ("agent_not_started", "config_mismatch"):
                return self._close("failed", outcome, phase="rehearsal")
            if outcome in ("window_closed", "call_ceiling"):
                return self._close("ran", outcome, phase="rehearsal")
        have = self._units(0, own_night_only=True)
        if any(u.get("error") for u in have.values()):
            return self._close("failed", "endpoint_pressure", phase="rehearsal")
        asked = sum(1 for r in rows for run in RUNS if (r["id"], run) in have)
        return self._close("ran", "rehearsed", release=ident.release_digest, kept=len(rows),
                           units=f"{asked}/{len(rows) * len(RUNS)}")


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


def call_bounds(settings: Any) -> tuple[int, int]:
    """(model calls one answer can make, model calls one sampled passage can make), at most:
    selection when enabled (one more request with LLM_STREAM), the streamed answer and its one
    permitted recovery request; two generator calls per passage (each one more with LLM_STREAM)."""
    stream = 2 if settings.llm_stream else 1
    unit = 2 + (stream if settings.answer_select_enabled else 0)
    return unit, 2 * stream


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
        from mainframe_rag.ingest.rules_version import extraction_rules_version

        async def read() -> Any:
            client = AsyncQdrantClient(url=self._settings.qdrant_url,
                                       api_key=self._settings.qdrant_api_key,
                                       timeout=self._settings.qdrant_timeout_s)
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
    """The generator's model with the night's gate: calls counted, the pause after each, a
    failed call counted toward the three in a row (EndpointPressure leaves the part)."""

    def __init__(self, model: Any, gate: CallGate) -> None:
        self._model = model
        self._gate = gate
        self.calls = 0
        self.failed = 0

    def complete(self, system: str, user: str) -> str:
        from mainframe_rag.eval.gold_candidates import ModelCallError

        self.calls += 1
        try:
            reply = str(self._model.complete(system, user))
        except ModelCallError:
            self.failed += 1
            self._gate.after(False)
            raise
        self._gate.after(True)
        return reply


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

    def part(self, *, seed: int, start: int, size: int, want: int | None, seen: set[str],
             gate: CallGate) -> GoldPart:
        from mainframe_rag.agent.answer import HttpxLLMClient
        from mainframe_rag.eval import gold_candidates as gc
        from mainframe_rag.eval.datasets import DatasetError

        settings = self._settings
        model = _GatedModel(self._model if self._model is not None else gc._LLMModel(
            HttpxLLMClient(settings), settings.llm_reasoning_effort_simple), gate)
        try:
            if self._corpus is None:
                if self._client is None:
                    from qdrant_client import QdrantClient

                    self._client = QdrantClient(url=settings.qdrant_url,
                                                api_key=settings.qdrant_api_key,
                                                timeout=settings.qdrant_timeout_s)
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
                # prefix for any count, so a part is a slice of it at its position.
                self._samples[seed] = gc.stratified_sample(
                    self._corpus.identities, count=len(self._corpus.identities),
                    classes=self._classes, seed=seed)
            chosen = self._samples[seed][start:start + size]
            rows, manifest = gc.ask_samples(
                self._client, model, self._corpus, chosen,
                collection=settings.qdrant_collection, count=len(chosen) or 1,
                classes=self._classes, seed=seed, model_label=str(settings.llm_model_reasoning),
                model_request=gc.describe_model_request(settings), seen=seen, want=want)
        except EndpointPressure:
            return GoldPart(rows=[], manifest={}, calls=model.calls * self._per_call, sampled=0,
                            model_errors=0, failed_calls=model.failed, pressure=True)
        except (gc.Refused, DatasetError):
            raise CorpusRefused from None
        except _service_errors():
            raise Unreachable from None
        counts = manifest["counts"]
        return GoldPart(rows=rows, manifest=manifest, calls=model.calls * self._per_call,
                        sampled=int(counts["sampled"]),
                        model_errors=int(counts["dropped"].get("model_error", 0)),
                        failed_calls=model.failed)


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


class SiteAgent:
    """One agent process on 127.0.0.1; its output goes to a file under /tmp, never the pod log."""

    def __init__(self, proc: subprocess.Popen[bytes], port: int, settings: tuple[str, ...],
                 log_path: Path) -> None:
        import httpx2

        self._proc = proc
        self._log_path = log_path
        self.settings = settings
        self._client = httpx2.Client(base_url=f"http://127.0.0.1:{port}",
                                     timeout=AGENT_REQUEST_TIMEOUT_S)

    def ask(self, row: dict[str, Any]) -> dict[str, Any]:
        from mainframe_rag.eval.answers import run_query

        started = time.monotonic()
        judged = run_query(self._client, row, temperature=0.0, stream=True)
        fields = answer_fields(judged, row)
        if fields.get("seconds") is None:
            fields["seconds"] = time.monotonic() - started
        return fields

    def stop(self) -> None:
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

    def start(self, run: str) -> SiteAgent | None:
        import httpx2

        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        fd, name = tempfile.mkstemp(prefix=f"site-eval-agent-{run}-", suffix=".log", dir=self._tmp)
        log_path = Path(name)
        with os.fdopen(fd, "wb") as out:
            proc = subprocess.Popen([*self._argv, "--port", str(port)], env=self._env,
                                    stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        deadline = time.monotonic() + self._start_s
        settings: tuple[str, ...] | None = None
        while time.monotonic() < deadline and proc.poll() is None:
            if settings is None:
                settings = startup_settings(log_path.read_text(encoding="utf-8", errors="replace"))
            if settings is not None:
                try:
                    if httpx2.get(f"http://127.0.0.1:{port}/livez", timeout=2.0).status_code == 200:
                        return SiteAgent(proc, port, settings, log_path)
                except httpx2.HTTPError:
                    pass
            time.sleep(0.5)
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
