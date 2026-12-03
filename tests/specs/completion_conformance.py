"""Trace conformance of the real ingest run against the per-document
completion model (tests/specs/doc_completion.py; the pilot's recorder for the
publication model is tests/specs/conformance.py).

A test-side recorder wraps the storage client's mutating calls, the sidecar
writes and the parent's ledger append, and the test announces its own
environment actions (an edit, a removed sidecar, a lost progress file).
After each event it reads the stored state back and projects it onto the
model's observable fields for one tracked path; the other documents are the
model's abstract actor and are not projected. The checker carries the set of
model states consistent with every observation so far.

Matching. An event that changes nothing projected stutters. Otherwise it is
explained by the acting actor's silent steps (projection unchanged) followed
by one model step whose target equals the observation (exact), or whose
source and target bracket it atom by atom (pending: points between NONE,
PART and FULL in order, every other atom one of the two values). A pending
step must be completed by the following events with no other step between:
the model merges u1's and u2's per-revision writes, the clone (sidecar, data
copy, completions copy) and the cutover (alias swap, sidecar clear) into one
step each. Every matched step must keep the invariants and step invariants.
The order of writes inside a merged step is not checked here: for the clone
and the cutover it is owned by the publication model's conformance
(tests/specs/conformance.py); u1's and u2's per-revision writes are
order-insensitive.

Faults and crashes. An injected fault is declared by the injecting wrapper
(``Conformance.inject``) and moves the candidates through the model's
``fault:`` step at that point; a fault is never inferred. Only a
``KeyboardInterrupt`` (the test's crash, raised right after a real step
returns) may take a model crash step. A run that returns, with any exit code,
or raises anything else must reach idle through ordinary silent steps (the
rc 1 and coverage-refusal steps), and a run where the model must start (a
recorded build, changed inputs) must take at least one step. Fault and
crash targets keep the invariants too. A stop inside a pending step is a
disagreement. At the end of each run the stored state is read again.

Projection (per tracked revision, numbered by the first observation of the
tracked file's bytes, which is the model's allocation order): the file's
current revision; the count of changes to the other files (epoch); per build
(the alias target as live, the sidecar's staging), each revision's points
(payload sha256; FULL at the chunk count ``_upsert_one`` was given) and
its markers (``target_collection`` the build: own; the build's ancestor,
the sidecar's ``previous`` when it was recorded: ancestor; anything else
certifies nothing and is not projected); the latest ledger record
(``load_inventory``: status, revision of its sha256 except for an
``error``, whose sha256 no consumer reads and the parse failure leaves
empty, and revision of its source_rev); and the revisions complete ledger
lines stamped (the model's history variable). Not projected: the run state,
the seal guard, inputs, the previous build, snapshots, receipts, digests and
content. No product code changes and no product logging is added.
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from tests.specs import doc_completion as model
from tests.specs.checker import CRASH, ENV, STEP, Step
from tests.specs.conformance import Disagreement
from tests.specs.doc_completion import COMPLETE, FULL, NONE, PART, Config, Slot, State

CONFIG = Config("conformance", max_revs=64, reissue=True, empty_revs=True, reverts=True, max_epoch=64,
                parse_faults=True, store_faults=("u0", "u1", "u2", "u3", "u4", "u5"), other_failures=True,
                lost_ledger=True, rollback=True, dry_runs=True, abandon=True)
MUTATING = ("create_collection", "delete_collection", "upsert", "delete", "set_payload", "overwrite_payload",
            "update_collection_aliases", "create_snapshot", "recover_snapshot", "delete_snapshot")

Proj = tuple[Any, ...]


def _ledger(rec: model.Rec | None) -> tuple[str, int | None, int | None] | None:
    return None if rec is None else (rec.status, None if rec.status == "error" else rec.hashed, rec.stamped)


def project(s: State) -> Proj:
    return (s.file, s.epoch, s.live, s.staging, _ledger(s.ledger), s.recorded)


def _slot_between(before: Slot, after: Slot, seen: Slot) -> bool:
    low, high = sorted((before.points, after.points))
    return low <= seen.points <= high and seen.own in (before.own, after.own) and seen.anc in (before.anc, after.anc)


def _build_between(before: tuple[Slot, ...] | None, after: tuple[Slot, ...] | None,
                   seen: tuple[Slot, ...] | None, n: int) -> bool:
    if (seen is not None) not in (before is not None, after is not None):
        return False
    empty = (Slot(),) * n
    b, a, o = before or empty, after or empty, seen or empty
    return len(b) == len(a) == len(o) and all(_slot_between(*slots) for slots in zip(b, a, o, strict=True))


def between(before: Proj, after: Proj, seen: Proj) -> bool:
    """The observation lies between a step's source and target, atom by atom."""
    if seen in (before, after) or len(before[2]) != len(after[2]):
        return False
    n = len(after[2])
    return (all(seen[i] in (before[i], after[i]) for i in (0, 1, 4, 5))
            and _build_between(before[2], after[2], seen[2], n) and _build_between(before[3], after[3], seen[3], n))


def stuck(s: State, cfg: Config = CONFIG) -> bool:
    """No sequence of ordinary steps (no environment, fault or crash) from s
    reaches the recoverability goal."""
    seen, todo = {s}, [s]
    while todo:
        state = todo.pop()
        if model.converged(state):
            return False
        for step in model.run_steps(cfg, state):
            if step.kind == STEP and step.target not in seen:
                seen.add(step.target)
                todo.append(step.target)
    return True


@dataclass
class Storage:
    """Reads the stored state for one tracked path through the client's read
    surface (the storage double or the real QdrantClient) and the files the
    run writes beside the progress file."""

    client: Any
    alias: str
    progress: Path
    corpus: Path
    tracked: str  # file name of the tracked document in the corpus
    shas: list[str] = field(default_factory=list)  # revision index -> sha256 of the file bytes
    revs: dict[str, int] = field(default_factory=dict)  # source_rev -> revision index
    chunks: dict[int, int] = field(default_factory=dict)  # revision index -> chunk count
    ancestors: dict[str, str | None] = field(default_factory=dict)  # build -> the live it was cloned from
    others: str | None = None
    epoch: int = 0

    def learn_rev(self, sha256: str, source_rev: str) -> None:
        if sha256 in self.shas:
            self.revs.setdefault(source_rev, self.shas.index(sha256))

    def learn_chunks(self, sha256: str, count: int) -> None:
        if sha256 in self.shas:
            self.chunks.setdefault(self.shas.index(sha256), count)

    def file_index(self) -> int:
        sha = hashlib.sha256((self.corpus / self.tracked).read_bytes()).hexdigest()
        if sha not in self.shas:
            self.shas.append(sha)
        return self.shas.index(sha)

    def _epoch(self) -> int:
        digest = hashlib.sha256()
        for path in sorted(self.corpus.iterdir()):
            if path.name != self.tracked and path.is_file():
                digest.update(path.name.encode() + b"\0" + hashlib.sha256(path.read_bytes()).digest())
        value = digest.hexdigest()
        if self.others is not None and value != self.others:
            self.epoch += 1
        self.others = value
        return self.epoch

    def _collections(self) -> set[str]:
        if hasattr(self.client, "get_collections"):
            return {c.name for c in self.client.get_collections().collections}
        return set(self.client.collections)

    def _scroll(self, collection: str) -> Iterator[dict]:
        offset = None
        while True:
            page, offset = self.client.scroll(collection, limit=256, offset=offset, with_payload=True)
            yield from (dict(p.payload or {}) for p in page)
            if offset is None:
                return

    def _level(self, rev: int, count: int) -> int:
        if count == 0:
            return NONE
        if rev not in self.chunks:
            raise Disagreement(f"points of revision {rev} stored with no _upsert_one call seen")
        return FULL if count == self.chunks[rev] else PART

    def _slots(self, build: str | None, present: set[str]) -> tuple[Slot, ...] | None:
        if build is None:
            return None
        n = len(self.shas)
        points, own, anc = [0] * n, [False] * n, [False] * n
        if build in present:
            for payload in self._scroll(build):
                if payload.get("sha256") in self.shas:
                    rev = self.shas.index(payload["sha256"])
                    points[rev] += 1
                    if payload.get("source_rev"):
                        self.learn_rev(payload["sha256"], payload["source_rev"])
        control = build + "__completions"
        if control in present:
            for payload in self._scroll(control):
                if payload.get("doc_id") and payload.get("sha256") in self.shas:
                    rev = self.shas.index(payload["sha256"])
                    target = payload.get("target_collection")
                    if target == build:
                        own[rev] = True
                    elif target is not None and target == self.ancestors.get(build):
                        anc[rev] = True
        return tuple(Slot(self._level(x, points[x]), own[x], anc[x]) for x in range(n))

    def _ledger(self) -> tuple[tuple[str, int | None, int | None] | None, frozenset[int]]:
        from mainframe_rag.ingest.inventory import load_inventory

        if not self.progress.exists():
            return None, frozenset()
        lines = []
        for line in self.progress.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if Path(row.get("path", "")).name == self.tracked:
                lines.append(row)
                if row.get("source_rev") and row.get("sha256"):
                    self.learn_rev(row["sha256"], row["source_rev"])
        recorded = frozenset(self.revs[row["source_rev"]] for row in lines
                             if row.get("status") in COMPLETE and row.get("source_rev") in self.revs)
        latest = [rec for path, rec in load_inventory(self.progress).items() if Path(path).name == self.tracked]
        if not latest:
            return None, recorded
        rec = latest[0]
        hashed = None if rec.status == "error" or rec.sha256 not in self.shas else self.shas.index(rec.sha256)
        if rec.source_rev and rec.source_rev not in self.revs:
            raise Disagreement(f"ledger names source_rev {rec.source_rev!r}, never seen for the tracked path")
        return (rec.status, hashed, self.revs[rec.source_rev] if rec.source_rev else None), recorded

    def read(self) -> Proj:
        from mainframe_rag.ingest.publish import publish_state_path

        file = self.file_index()
        epoch = self._epoch()
        ledger, recorded = self._ledger()
        present = self._collections()
        aliases = {a.alias_name: a.collection_name for a in self.client.get_aliases().aliases}
        path = publish_state_path(self.progress, self.alias)
        sidecar: dict[str, Any] = json.loads(path.read_text()) if path.exists() else {}
        staging: str | None = sidecar.get("staging")
        if staging is not None:
            self.ancestors.setdefault(staging, sidecar.get("previous"))
        live = self._slots(aliases.get(self.alias), present)
        return (file, epoch, live, self._slots(staging, present), ledger, recorded)


@dataclass
class Conformance:
    storage: Storage
    cfg: Config = CONFIG
    actor: str = "ENV"  # "R" (an ingest run) or "ENV"
    candidates: dict[State, tuple[str, ...]] = field(default_factory=dict)
    pending: dict[tuple[State, State], tuple[str, ...]] = field(default_factory=dict)
    last: Proj | None = None
    trace: list[str] = field(default_factory=list)  # matched model steps, for the report
    events: int = 0
    moved: bool = False  # the current run has taken a model step
    closed: bool = True  # before start() and after the recording block: wrappers only learn

    def start(self) -> None:
        """Begin at the model's initial state: revision 0 published, recorded."""
        self.last = self.storage.read()
        s0 = model.initial(self.cfg)
        if project(s0) != self.last:
            raise Disagreement(f"start: stored {self.last} is not the model's initial {project(s0)}")
        self.candidates, self.closed = {s0: ()}, False

    def _steps(self, s: State) -> Iterator[Step[State]]:
        if self.actor == "R":
            yield from (st for st in model.run_steps(self.cfg, s) if st.kind == STEP)
        else:
            yield from model.environment(self.cfg, s)

    def _check(self, s: State, step: Step[State]) -> str | None:
        for name, judge in model.TRANSITIONS.items():
            if not judge(s, step):
                return name
        for name, holds in model.INVARIANTS.items():
            if not holds(step.target):
                return name
        return None

    def _silent(self) -> dict[State, tuple[str, ...]]:
        seen = dict(self.candidates)
        todo = list(seen)
        while todo:
            s = todo.pop()
            for step in self._steps(s):
                if step.target not in seen and project(step.target) == project(s) and self._check(s, step) is None:
                    seen[step.target] = (*seen[s], step.label)
                    todo.append(step.target)
        return seen

    def _fail(self, what: str, why: Iterable[str] = ()) -> None:
        sample = sorted(self.candidates.values(), key=len)[:1] or sorted(self.pending.values(), key=len)[:1]
        reasons = list(why)
        raise Disagreement(f"{what} (actor {self.actor}, after {self.events} events)\n"
                           f"  observed: {self.storage.read()}\n"
                           f"  model path: {' / '.join(sample[0][-6:]) if sample else '-'}\n"
                           f"  rejected: {'; '.join(reasons[:6]) or 'no step of this actor produces it'}")

    def event(self, what: str) -> None:
        self.events += 1
        obs = self.storage.read()
        if obs == self.last:
            return
        matched: dict[State, tuple[str, ...]] = {}
        pending: dict[tuple[State, State], tuple[str, ...]] = {}
        why: list[str] = []

        def judge(s: State, step: Step[State], path: tuple[str, ...]) -> None:
            target = project(step.target)
            if target != obs and not between(project(s), target, obs):
                return
            broken = self._check(s, step)
            if broken:
                why.append(f"{step.label} breaks {broken}")
            elif target == obs:
                matched.setdefault(step.target, path)
            else:
                pending.setdefault((s, step.target), path)

        for (s, target), path in self.pending.items():
            judge(s, Step(path[-1], target), path)
        for s, path in self._silent().items():
            for step in self._steps(s):
                judge(s, step, (*path, step.label))
        if not matched and not pending:
            self._fail(f"{what}: the model has no step to the observed state", why)
        self.candidates, self.pending, self.last, self.moved = matched, pending, obs, True
        if matched:
            self.trace.append(f"{self.actor} {what} ~ {min(matched.values(), key=len)[-1]}")

    def environment(self, what: str) -> None:
        """The test changed the environment (a file, the sidecar, the ledger)."""
        outer, self.actor = self.actor, "ENV"
        try:
            self.event(what)
        finally:
            self.actor = outer

    def inject(self, pc: str) -> None:
        """A wrapper is about to fail the run at model pc (or "other": another document)."""
        if self.closed:
            return
        if self.pending:
            self._fail(f"fault at {pc} inside a multi-write step")
        chosen: dict[State, tuple[str, ...]] = {}
        for s, path in self._silent().items():
            for step in model.run_steps(self.cfg, s):
                other = step.label == "fault: another document fails"
                if step.kind == ENV and step.label.startswith("fault:") and (
                        other if pc == "other" else (not other and s.run is not None and s.run.pc == pc)) \
                        and self._check(s, step) is None:
                    chosen.setdefault(step.target, (*path, step.label))
        if not chosen:
            self._fail(f"fault at {pc}: the model has no such fault here")
        self.candidates, self.moved = chosen, True
        self.trace.append(f"{self.actor} fault at {pc}")

    def begin(self) -> None:
        self.moved = False

    def end(self, crashed: bool) -> None:
        self.event("end-of-run reread")
        if self.pending:
            self._fail("run stopped inside a multi-write step")
        if self.actor == "ENV":
            return
        # Ordinary silent steps from the candidates, remembering whether the
        # run has stepped at all: a state where the model must start a run
        # (a recorded build to resume, or changed inputs) is no end state for
        # a run that took no step.
        reach = {(s, self.moved): p for s, p in self.candidates.items()}
        todo = list(reach)
        while todo:
            s, moved = node = todo.pop()
            for step in model.run_steps(self.cfg, s):
                nxt = (step.target, True)
                if step.kind == STEP and nxt not in reach and project(step.target) == project(s) \
                        and self._check(s, step) is None:
                    reach[nxt] = (*reach[node], step.label)
                    todo.append(nxt)
        done: dict[State, tuple[str, ...]] = {}
        for (s, moved), path in reach.items():
            if s.run is None and (moved or not any(model.run_steps(self.cfg, s))):
                done.setdefault(s, path)
            if crashed:
                for step in model.run_steps(self.cfg, s):
                    if step.kind == CRASH and self._check(s, step) is None:
                        done.setdefault(step.target, (*path, step.label))
        if not done:
            self._fail("run ended where the model cannot " + ("stop" if crashed else "finish silently"))
        self.candidates = done
        self.trace.append(f"R {'crashed' if crashed else 'ended'}")

    def converged(self) -> bool:
        return bool(self.candidates) and all(model.converged(s) for s in self.candidates)

    def stuck(self) -> bool:
        return bool(self.candidates) and all(stuck(s, self.cfg) for s in self.candidates)


class Recorder:
    def __init__(self, conformance: Conformance) -> None:
        self.c = conformance
        self.lock = threading.RLock()

    def _after(self, what: str, fn: Callable[..., Any]) -> Callable[..., Any]:
        def wrapped(*args: Any, **kwargs: Any) -> Any:
            try:
                return fn(*args, **kwargs)
            finally:
                if not self.c.closed:
                    with self.lock:
                        self.c.event(what)
        return wrapped

    def _run(self, fn: Callable[..., Any]) -> Callable[..., Any]:
        def wrapped(argv: list[str] | None = None) -> Any:
            if self.c.closed:
                return fn(argv)
            # A dry run takes no lock and is the model's environment step.
            self.c.actor = "ENV" if "--dry-run" in (argv or ()) else "R"
            self.c.begin()
            try:
                try:
                    result = fn(argv)
                except Disagreement:
                    raise
                except KeyboardInterrupt:
                    self.c.end(crashed=True)
                    raise
                except BaseException:
                    self.c.end(crashed=False)
                    raise
                self.c.end(crashed=False)
            finally:
                self.c.actor = "ENV"
            return result
        return wrapped

    def install(self, monkeypatch: pytest.MonkeyPatch, writers: Any) -> None:
        """`writers`: the client instance, or the class of the clients the CLI connects."""
        from mainframe_rag.ingest import run_ingest

        for name in MUTATING:
            if hasattr(writers, name):
                monkeypatch.setattr(writers, name, self._after(name, getattr(writers, name)))
        for name in ("write_publish_state", "clear_publish_state", "append_record"):
            monkeypatch.setattr(run_ingest, name, self._after(name, getattr(run_ingest, name)))
        storage = self.c.storage
        source_rev, upsert_one = run_ingest.walked_source_rev, run_ingest._upsert_one

        def learn_rev(parsed: Any) -> str:
            rev = source_rev(parsed)
            storage.learn_rev(parsed.sha256, rev)
            return rev

        def learn_chunks(parsed: Any, chunks: list, *args: Any, **kwargs: Any) -> Any:
            storage.learn_chunks(parsed.sha256, len(chunks))
            return upsert_one(parsed, chunks, *args, **kwargs)

        monkeypatch.setattr(run_ingest, "walked_source_rev", learn_rev)
        monkeypatch.setattr(run_ingest, "_upsert_one", learn_chunks)
        monkeypatch.setattr(run_ingest, "main", self._run(run_ingest.main))


@contextmanager
def recording(monkeypatch: pytest.MonkeyPatch, client: Any, alias: str, progress: Path, corpus: Path,
              tracked: str, *, writers: Any = None) -> Iterator[Conformance]:
    """Record every ingest run against `client` for the tracked file of
    `corpus` (which must exist). The first publication runs unchecked (the
    wrappers only learn chunk counts and revisions); ``start()`` begins the
    check at the model's initial state. `writers`: the instance or class whose
    calls write the store (default `client`, which the recorder also reads)."""
    conformance = Conformance(Storage(client, alias, progress, corpus, tracked))
    conformance.storage.file_index()
    Recorder(conformance).install(monkeypatch, client if writers is None else writers)
    try:
        yield conformance
    finally:
        conformance.closed = True
