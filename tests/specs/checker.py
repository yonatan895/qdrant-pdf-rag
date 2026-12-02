"""A small explicit-state model checker for executable specs (issue #1211).

Stdlib only, no plugin: a spec is an immutable initial state, a successor
function of guarded actions, and named predicates. `check` explores every
interleaving breadth first within the spec's bounds and reports, per name,
the shortest trace to a violation of

- an invariant (a predicate every reachable state satisfies),
- a transition invariant (a predicate over one step: before, step, after),
- deadlock (a state with no ordinary step whose `quiescent` predicate is
  false; crash and environment moves do not count as progress),
- a recoverability goal (from every reachable state some goal state stays
  reachable through ordinary steps alone: runs, reruns and refusals, never a
  crash or an environment move; computed by backward reachability over the
  explored graph).

Recoverability is possibility, not inevitability: some schedule of ordinary
steps, by any actor, reaches a goal. A refusal that loops back to the same
state counts as progress for the deadlock check, so a refuse-forever state is
caught only by a recoverability goal.

Witnesses are predicates the spec claims are reachable; a witness never
reached means the model is vacuous for what it was meant to show. Traces
list step labels from the initial state. States must be hashable and
successors must come out in a deterministic order (no set iteration).
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable, Hashable, Iterable, Mapping
from dataclasses import dataclass, field

STEP = "step"  # an ordinary action of the code, including a refusal
CRASH = "crash"  # a process stops between two calls; locks held by fcntl are released
ENV = "env"  # something outside the modelled code acts (an operator, a fault)


@dataclass(frozen=True)
class Step[S: Hashable]:
    label: str
    target: S
    kind: str = STEP


@dataclass(frozen=True)
class Spec[S: Hashable]:
    name: str
    initial: tuple[S, ...]
    successors: Callable[[S], Iterable[Step[S]]]
    invariants: Mapping[str, Callable[[S], bool]]
    quiescent: Callable[[S], bool]
    transition_invariants: Mapping[str, Callable[[S, Step[S]], bool]] = field(default_factory=dict)
    recoverable: Mapping[str, Callable[[S], bool]] = field(default_factory=dict)
    witnesses: Mapping[str, Callable[[S], bool]] = field(default_factory=dict)
    max_states: int = 500_000


@dataclass(frozen=True)
class Violation:
    kind: str  # invariant | transition | deadlock | unrecoverable
    name: str
    trace: tuple[str, ...]
    state: Hashable

    def render(self) -> str:
        steps = "\n".join(f"  {i + 1:>3}. {label}" for i, label in enumerate(self.trace))
        return f"{self.kind} {self.name} after {len(self.trace)} step(s):\n{steps}\n  state: {self.state!r}"


@dataclass
class Report:
    spec: str
    states: int
    transitions: int
    depth: int
    seconds: float
    violations: dict[str, Violation]
    reached: frozenset[str]
    missed: frozenset[str]

    @property
    def ok(self) -> bool:
        return not self.violations and not self.missed

    def summary(self) -> str:
        bad = ", ".join(sorted(self.violations)) or "none"
        return (f"{self.spec}: {self.states} states, {self.transitions} transitions, depth {self.depth}, "
                f"{self.seconds:.2f} s; violations: {bad}; witnesses missed: {sorted(self.missed) or 'none'}")


class StateBoundExceeded(RuntimeError):
    """The spec reached more states than its bound: tighten the configuration."""


def check[S: Hashable](spec: Spec[S]) -> Report:
    started = time.monotonic()
    index: dict[S, int] = {}
    states: list[S] = []
    parent: list[tuple[int, str] | None] = []
    level: list[int] = []
    edges: list[list[int]] = []  # targets of ordinary steps only
    violations: dict[str, Violation] = {}
    reached: set[str] = set()

    def trace(i: int) -> tuple[str, ...]:
        labels: list[str] = []
        while (link := parent[i]) is not None:
            i, label = link
            labels.append(label)
        return tuple(reversed(labels))

    def record(kind: str, name: str, i: int, extra: str | None = None) -> None:
        key = name if kind != "deadlock" else "deadlock"
        if key not in violations:
            labels = trace(i) + ((extra,) if extra else ())
            violations[key] = Violation(kind, name, labels, states[i])

    def visit(state: S, link: tuple[int, str] | None) -> int:
        found = index.get(state)
        if found is not None:
            return found
        i = len(states)
        if i >= spec.max_states:
            raise StateBoundExceeded(f"{spec.name}: more than {spec.max_states} states")
        index[state] = i
        states.append(state)
        parent.append(link)
        level.append(0 if link is None else level[link[0]] + 1)
        edges.append([])
        for name, holds in spec.invariants.items():
            if not holds(state):
                record("invariant", name, i)
        for name, seen in spec.witnesses.items():
            if name not in reached and seen(state):
                reached.add(name)
        queue.append(i)
        return i

    queue: deque[int] = deque()
    for state in spec.initial:
        visit(state, None)
    transitions = 0
    while queue:
        i = queue.popleft()
        state = states[i]
        progress = False
        for step in spec.successors(state):
            transitions += 1
            progress = progress or step.kind == STEP
            for name, holds in spec.transition_invariants.items():
                if not holds(state, step):
                    record("transition", name, i, step.label)
            target = visit(step.target, (i, step.label))
            if step.kind == STEP:
                edges[i].append(target)
        if not progress and not spec.quiescent(state):
            record("deadlock", "deadlock", i)
    for name, goal in spec.recoverable.items():
        # Backward closure of the goal states: what can still reach one.
        back: list[list[int]] = [[] for _ in states]
        for source, targets in enumerate(edges):
            for target in targets:
                back[target].append(source)
        alive = [goal(state) for state in states]
        frontier = [i for i, ok in enumerate(alive) if ok]
        while frontier:
            j = frontier.pop()
            for source in back[j]:
                if not alive[source]:
                    alive[source] = True
                    frontier.append(source)
        stuck = next((i for i, ok in enumerate(alive) if not ok), None)
        if stuck is not None:  # ids follow BFS order, so this is a shortest trace
            record("unrecoverable", name, stuck)
    return Report(
        spec=spec.name, states=len(states), transitions=transitions, depth=max(level, default=0),
        seconds=time.monotonic() - started, violations=violations, reached=frozenset(reached),
        missed=frozenset(spec.witnesses) - frozenset(reached),
    )
