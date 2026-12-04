"""Trace conformance for the agents VM's specs (tests/specs/agent_*.py): the
recorder pattern of tests/specs/conformance.py, shared by models whose real
code is a few files and processes rather than one storage client.

A test runs the real code and calls `event(actor, what)` after each write the
code makes (a wrapper around the real function, or the test right after a real
command returns), `crash(actor, what)` where it killed a process between two
calls, and `environment(what)` after its own environment action. Each call
reads the stored state through the test's `read` (stored content only, never
the code's output) and must be explained by the acting actor's silent steps
(the projection unchanged) and then at most one step of that actor, of the
matching kind, whose target projects to the observation and which keeps every
invariant and step invariant; an observation equal to the last one stutters.
A model step's actor is its label up to the first colon. Invariants a
configuration pins as known violations on main (`Config.expected`) are not
enforced here: the model allows them there too.
"""

from __future__ import annotations

from collections.abc import Callable, Hashable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from tests.specs.checker import CRASH, ENV, STEP, Step
from tests.specs.conformance import Disagreement

__all__ = ["Conformance", "Disagreement"]


def actor_of(label: str) -> str:
    return label.split(":", 1)[0]


@dataclass
class Conformance:
    successors: Callable[[Any], Iterable[Step[Any]]]
    project: Callable[[Any], Hashable]
    read: Callable[[], Hashable]
    initial: Iterable[Any]
    invariants: Mapping[str, Callable[[Any], bool]]
    transitions: Mapping[str, Callable[[Any, Step[Any]], bool]]
    idle: Callable[[str, Any], bool] = lambda actor, s: True
    candidates: dict[Any, tuple[str, ...]] = field(default_factory=dict)
    last: Hashable = None
    trace: list[str] = field(default_factory=list)
    events: int = 0

    def start(self) -> None:
        self.last = self.read()
        self.candidates = {s: () for s in self.initial if self.project(s) == self.last}
        if not self.candidates:
            raise Disagreement(f"no initial model state projects to {self.last!r}")

    def _broken(self, s: Any, step: Step[Any]) -> str | None:
        for name, judge in self.transitions.items():
            if not judge(s, step):
                return name
        for name, holds in self.invariants.items():
            if not holds(step.target):
                return name
        return None

    def _steps(self, actor: str, s: Any) -> Iterable[Step[Any]]:
        return (step for step in self.successors(s) if actor_of(step.label) == actor)

    def _silent(self, actor: str) -> dict[Any, tuple[str, ...]]:
        seen = dict(self.candidates)
        todo = list(seen)
        while todo:
            s = todo.pop()
            for step in self._steps(actor, s):
                if step.kind == STEP and step.target not in seen and self.project(step.target) == self.project(s) \
                        and self._broken(s, step) is None:
                    seen[step.target] = (*seen[s], step.label)
                    todo.append(step.target)
        return seen

    def _fail(self, what: str, actor: str, observed: Hashable, why: list[str]) -> None:
        sample = sorted(self.candidates.values(), key=len)[:1]
        raise Disagreement(f"{what}: the model has no step to the observed state (actor {actor}, after "
                           f"{self.events} events)\n  observed: {observed!r}\n  model path: "
                           f"{' / '.join(sample[0][-6:]) if sample else '-'}\n"
                           f"  rejected: {'; '.join(why[:6]) or 'no step of this actor produces it'}")

    def _match(self, actor: str, what: str, kind: str) -> None:
        self.events += 1
        obs = self.read()
        if obs == self.last and kind != CRASH:
            return
        matched: dict[Any, tuple[str, ...]] = {}
        why: list[str] = []
        for s, path in self._silent(actor).items():
            for step in self._steps(actor, s):
                if step.kind != kind or self.project(step.target) != obs:
                    continue
                broken = self._broken(s, step)
                if broken:
                    why.append(f"{step.label} breaks {broken}")
                else:
                    matched.setdefault(step.target, (*path, step.label))
        if not matched:
            self._fail(what, actor, obs, why)
        self.candidates, self.last = matched, obs
        self.trace.append(f"{actor} {what} ~ {min(matched.values(), key=len)[-1]}")

    def event(self, actor: str, what: str) -> None:
        """A write by actor's real code (or a real command of actor that returned)."""
        self._match(actor, what, STEP)

    def crash(self, actor: str, what: str = "killed") -> None:
        """actor's process was killed right after its last recorded event (after its
        last write, a kill loses nothing: the actor is idle)."""
        if self.read() == self.last and any(self.idle(actor, s) for s in self._silent(actor)):
            self.end(actor)
            return
        self._match(actor, what, CRASH)

    def environment(self, what: str, during: str | None = None) -> None:
        """An environment move; `during`: the actor whose run it interrupts, whose silent
        steps so far (reads, rechecks) come first."""
        if during is not None:
            self.candidates = self._silent(during)
        self._match("E", what, ENV)

    def end(self, actor: str) -> None:
        """actor's run returned: some model path of silent steps leaves it idle."""
        done = {s: p for s, p in self._silent(actor).items() if self.idle(actor, s)}
        if not done:
            raise Disagreement(f"{actor} ended where the model cannot finish silently")
        self.candidates = done
        self.trace.append(f"{actor} ended")
