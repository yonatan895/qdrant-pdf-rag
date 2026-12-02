"""Trace conformance of the real publication code against the model (#1211 phase 2).

A test-side recorder wraps the storage client's mutating calls and the
product's file writes (sidecar, audit line). After each event it reads the
stored state back and projects it onto the model's observable fields. The
checker carries the set of model states consistent with every observation so
far. An event must be explained by the acting run's steps that leave the
projection unchanged (lock, rechecks, refusals) followed by at most one step
that produces exactly the observation. An event that changes nothing stored
stutters. Every model state on a matched path must satisfy the invariants,
and every step the step invariants. A run that returns must reach idle
silently; a run that raises or exits non-zero may take a crash step. No product code changes and
no product logging is added: the recorder only wraps real functions.

Projected per build (numbered by first observation, the model's allocation
order): data collection, control collection, publication receipt, immutable
data and control aliases (any alias but the serving one), tombstone state,
listed snapshots of either collection, retired audit lines; plus the serving
alias and the alias inventory's sidecar (staging, previous). Not projected:
point content, the lock, a sidecar's suffixed allocation, the tombstone's
recovery reference after the start.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from tests.specs import publication as model
from tests.specs.checker import CRASH, ENV, STEP, Step
from tests.specs.publication import MAIN, Build, Config, Op, Pub, Rd, Sidecar, State

CONFIG = Config("conformance", retained=0, max_builds=64, dispose=True, hand_alias_moves=True,
                control_snapshots=True, data_snapshots=True)
MUTATING = ("create_collection", "delete_collection", "upsert", "delete", "set_payload", "overwrite_payload",
            "update_collection_aliases", "create_snapshot", "recover_snapshot", "delete_snapshot")


class Disagreement(BaseException):
    """The real code did something the model does not allow. A BaseException,
    so a product `except Exception` around the recorded call cannot turn it
    into an ordinary refusal."""


Proj = tuple[Any, ...]


def project(s: State) -> Proj:
    sc = s.sidecars[MAIN]
    return (tuple((b.data, b.control, b.sealed, b.dalias, b.calias, b.tomb, b.dsnap, b.csnap, b.audit)
                  for b in s.builds),
            s.serving, None if sc is None else (sc.staging, sc.previous))


@dataclass
class Storage:
    """Reads the stored state through the client's read surface (the real
    QdrantClient or a test double) and the files beside the progress file."""

    client: Any
    alias: str
    progress: Path
    names: list[str] = field(default_factory=list)  # build index -> data collection

    def _collections(self) -> set[str]:
        if hasattr(self.client, "get_collections"):
            return {c.name for c in self.client.get_collections().collections}
        return set(self.client.collections)

    def _snapshots(self, collection: str, present: set[str]) -> bool:
        if hasattr(self.client, "list_snapshots"):
            return collection in present and bool(self.client.list_snapshots(collection))
        return bool(getattr(self.client, "snapshots", {}).get(collection))

    def _point(self, collection: str, point_id: str, present: set[str]) -> dict | None:
        if collection not in present:
            return None
        found = self.client.retrieve(collection, [point_id], with_payload=True)
        return dict(found[0].payload or {}) if found else None

    def _index(self, name: str) -> int:
        if name not in self.names:
            self.names.append(name)
        return self.names.index(name)

    def read(self) -> Proj:
        from mainframe_rag.ingest.disposal import data_disposal_record_path
        from mainframe_rag.ingest.publish import publication_metadata_point_id, publish_state_path
        from mainframe_rag.ingest.retirement import tombstone_point_id

        present = self._collections()
        aliases = {a.alias_name: a.collection_name for a in self.client.get_aliases().aliases}
        path = publish_state_path(self.progress, self.alias)
        sidecar = json.loads(path.read_text()) if path.exists() else None
        if sidecar is not None:
            for name in (sidecar["previous"], sidecar["staging"]):
                if name is not None:
                    self._index(name)
        for name in sorted(present):
            base = name.removesuffix("__completions")
            if base.startswith(self.alias) and base != self.alias:
                self._index(base)
        serving = aliases.get(self.alias)
        if serving is not None:
            self._index(serving)
        record = data_disposal_record_path(self.progress, self.alias)
        retired = [json.loads(line).get("physical") for line in
                   (record.read_text().splitlines() if record.exists() else [])
                   if json.loads(line).get("event") == "retired"]
        others = {target for name, target in aliases.items() if name != self.alias}
        builds = []
        for name in self.names:
            control = name + "__completions"
            tomb = self._point(control, tombstone_point_id(control), present)
            builds.append((name in present, control in present,
                           self._point(control, publication_metadata_point_id(control), present) is not None,
                           name in others, control in others, None if tomb is None else tomb.get("state"),
                           self._snapshots(name, present), self._snapshots(control, present),
                           retired.count(name)))
        sc = None if sidecar is None else (
            self.names.index(sidecar["staging"]),
            None if sidecar["previous"] is None else self.names.index(sidecar["previous"]))
        return (tuple(builds), None if serving is None else self.names.index(serving), sc)


def initial_states(proj: Proj) -> set[State]:
    """Model states with this projection, every actor idle and unlocked."""
    builds = tuple(Build(data=d, control=c, sealed=s, dalias=da, calias=ca, published=da or ca, tomb=t,
                         dsnap=dsnap, csnap=csnap, audit=a, ref=t is not None)
                   for d, c, s, da, ca, t, dsnap, csnap, a in proj[0])
    sidecars: list[tuple[Sidecar | None, ...]] = [(None, None, None)]
    if proj[2] is not None:
        sidecars = [(Sidecar(proj[2][0], proj[2][1], suffixed), None, None) for suffixed in (False, True)]
    return {State(builds, proj[1], sc, (None, None, None), (Pub(),), Op(), Rd(), frozenset())
            for sc in sidecars}


def _actor_steps(cfg: Config, actor: str, s: State) -> Iterator[Step[State]]:
    if actor == "P0":
        yield from model.publisher(cfg, s, 0)
    elif actor == "D":
        yield from model.operator(cfg, s)
    else:
        yield from model.environment(cfg, s)


def _idle(actor: str, s: State) -> bool:
    if actor == "P0":
        return s.pubs[0].pc == "idle" and s.locks[MAIN] is None
    if actor == "D":
        return s.op.pc == "idle" and all(lock is None for lock in s.locks)
    return True


@dataclass
class Conformance:
    storage: Storage
    cfg: Config = CONFIG
    actor: str = "ENV"
    candidates: dict[State, tuple[str, ...]] = field(default_factory=dict)
    last: Proj | None = None
    trace: list[str] = field(default_factory=list)  # matched model steps, for the report
    events: int = 0
    closed: bool = False  # after the recording block: wrappers pass calls through unchecked

    def start(self) -> None:
        self.last = self.storage.read()
        self.candidates = {s: () for s in initial_states(self.last)}

    def _check(self, s: State, step: Step[State]) -> str | None:
        for name, judge in model.TRANSITIONS.items():
            if not judge(s, step):
                return name
        for name, holds in model.INVARIANTS.items():
            if not holds(step.target):
                return name
        return None

    def _silent(self) -> dict[State, tuple[str, ...]]:
        """Candidates plus every state the actor reaches through ordinary
        steps that leave the projection unchanged."""
        seen = dict(self.candidates)
        todo = list(seen)
        while todo:
            s = todo.pop()
            for step in _actor_steps(self.cfg, self.actor, s):
                if step.kind == STEP and step.target not in seen and project(step.target) == project(s) \
                        and self._check(s, step) is None:
                    seen[step.target] = (*seen[s], step.label)
                    todo.append(step.target)
        return seen

    def _fail(self, what: str, why: list[str]) -> None:
        sample = sorted(self.candidates.values(), key=len)[:1]
        raise Disagreement(f"{what} (actor {self.actor}, after {self.events} events)\n"
                           f"  observed: {self.storage.read()}\n"
                           f"  model path: {' / '.join(sample[0][-6:]) if sample else '-'}\n"
                           f"  rejected: {'; '.join(why[:6]) or 'no step of this actor produces it'}")

    def event(self, what: str) -> None:
        self.events += 1
        obs = self.storage.read()
        if obs == self.last:
            return
        matched: dict[State, tuple[str, ...]] = {}
        why: list[str] = []
        for s, path in self._silent().items():
            for step in _actor_steps(self.cfg, self.actor, s):
                if step.kind != (ENV if self.actor == "ENV" else STEP) or project(step.target) != obs:
                    continue
                broken = self._check(s, step)
                if broken:
                    why.append(f"{step.label} breaks {broken}")
                else:
                    matched.setdefault(step.target, (*path, step.label))
        if not matched:
            self._fail(f"{what}: the model has no step to the observed state", why)
        self.candidates, self.last = matched, obs
        self.trace.append(f"{self.actor} {what} ~ {min(matched.values(), key=len)[-1]}")

    def end(self, stopped: bool) -> None:
        reach = self._silent()
        done = {s: p for s, p in reach.items() if _idle(self.actor, s)}
        if stopped:
            for s, path in reach.items():
                for step in _actor_steps(self.cfg, self.actor, s):
                    if step.kind == CRASH:
                        done.setdefault(step.target, (*path, step.label))
        if not done:
            self._fail("run ended where the model cannot " + ("stop" if stopped else "finish silently"), [])
        self.candidates = done
        self.trace.append(f"{self.actor} {'stopped' if stopped else 'ended'}")


class Recorder:
    """Installs the wrappers; one Conformance per storage world."""

    def __init__(self, conformance: Conformance) -> None:
        self.c = conformance
        self.lock = threading.RLock()
        self.depth = 0

    def _after(self, what: str, fn: Callable[..., Any]) -> Callable[..., Any]:
        def wrapped(*args: Any, **kwargs: Any) -> Any:
            try:
                return fn(*args, **kwargs)
            finally:
                if not self.c.closed:
                    with self.lock:
                        self.c.event(what)
        return wrapped

    def _run(self, actor: str, fn: Callable[..., Any]) -> Callable[..., Any]:
        def wrapped(*args: Any, **kwargs: Any) -> Any:
            if self.c.closed:
                return fn(*args, **kwargs)
            with self.lock:
                outer, self.c.actor = self.c.actor, actor
            try:
                try:
                    result = fn(*args, **kwargs)
                except Disagreement:
                    raise
                except BaseException:
                    self.c.end(stopped=True)
                    raise
                # A failed run (non-zero exit) stops like a crash: nothing more is written.
                self.c.end(stopped=result != 0)
            finally:
                self.c.actor = outer
            return result
        return wrapped

    def wrap_client(self, monkeypatch: pytest.MonkeyPatch, client: Any, methods: Iterable[str] = MUTATING) -> None:
        """`client` is a client instance or the class of the clients a CLI connects."""
        for name in methods:
            if hasattr(client, name):
                monkeypatch.setattr(client, name, self._after(name, getattr(client, name)))

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from mainframe_rag.ingest import disposal, generations, run_ingest

        for name in ("write_publish_state", "clear_publish_state"):
            monkeypatch.setattr(run_ingest, name, self._after(name, getattr(run_ingest, name)))
        monkeypatch.setattr(disposal, "_record_retired_once",
                            self._after("audit", disposal._record_retired_once))
        monkeypatch.setattr(run_ingest, "main", self._run("P0", run_ingest.main))
        monkeypatch.setattr(generations, "main", self._run("D", generations.main))


@contextmanager
def recording(monkeypatch: pytest.MonkeyPatch, client: Any, alias: str, progress: Path, *,
              writers: Any = None, names: Iterable[str] = ()) -> Iterator[Conformance]:
    """Record every publication and disposal run against the storage `client`
    reads (`writers`: the instance or class whose calls write it, default the
    client). `names`: the builds already stored, oldest first."""
    conformance = Conformance(Storage(client, alias, progress, list(names)))
    recorder = Recorder(conformance)
    recorder.wrap_client(monkeypatch, client if writers is None else writers)
    recorder.install(monkeypatch)
    conformance.start()
    try:
        yield conformance
    finally:
        conformance.closed = True
