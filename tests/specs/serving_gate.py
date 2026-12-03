"""Executable model of the agent's serving gate as a reader of the publication lifecycle.

What is modelled is main's code. One or two agent pods each hold the gate's
TTL cache while the publication lifecycle moves the alias, tombstones and
deletes builds. The lifecycle is model 1 itself: `tests/specs/publication.py`'s
`successors` run unchanged as environment steps over its own state, and the
gate reads only what the code reads from it (`fresh_verdict`). Practice and
rules: tests/specs/__init__.py.

Time is counted in TTL windows (`REPRESENTATION_CACHE_TTL_S`). A window
boundary ages every cache entry and every "became bad" mark; an entry
stamped in one window is fresh through it, may reach its TTL at any point of
the next (an early-expiry step) and is gone at the second boundary. "Later
than one TTL after X" is "after the second boundary since X": by then more
than one TTL has passed, whenever in its window X happened.

Steps and the code they stand for (pod `A<k>`)
  alias read   the start of `ServingGate.generation` under its lock:
               `resolve_serving_generation`'s `get_aliases` and
               `collection_exists` (the alias target, or nothing: `empty`).
               A fault here raises (`fault: alias`).
  validate     the rest of `resolve_published_generation` and the stamp:
               `serving_outcome` (manifest in the physical's own control),
               the second `get_aliases`, the publication record and
               `require_published_binding` (`build_phase` with no tombstone:
               both immutable build aliases decide published/retained), then
               `_cached`/`_checked_at` written and `_failed` cleared. A fault here
               is swallowed into the result `unknown` (`fault: control`).
  request      `app.serving_generation`: a fresh cached result binds or
               refuses; else a fresh cached failure refuses; else it takes
               the lock and resolves. A request that waits on the lock re-reads
               the cache afterwards, so it is modelled as arriving then.
               A request-path raise is recorded in `_failed` for the TTL.
  answer       the retrieval on `bound_settings` (the validated physical):
               answered when that collection still holds data, else an error.
  probe        `evaluate_healthz`: `generation(fresh=True)`, which bypasses
               the cache and replaces `_cached` with its result; a raise is
               reported unready and not recorded.
  startup      the lifespan: `invalidate()`, then `generation(fresh=True)`; a
               raise starts the pod with nothing cached.
  expiry       `_fresh`: an entry stamped in the previous window reaches its TTL.
  boundary     a TTL window boundary passes.
Environment: every model 1 step (cutover, data disposal S1..S5, a hand move of
the serving alias), a storage fault on one read, and the disposal launcher's
reader stop: the agent is scaled to 0 before a disposal step and back after
the run (`reader_stop`). Without it is the unsupported online disposal, which
also covers the launcher restoring the agent with a warning while the Job's
pod was not seen to stop (docs/ingest.md "Data disposal").

Accepted-state lists, in this model's verdicts (`servable` is compatible or
record_only_drift; `refused` is unknown or legacy):
  request gate  `SERVABLE_OUTCOMES` with a physical: servable only;
  readiness     `evaluate_healthz`: servable or empty (`READY`);
  startup       refuses reembed_required, legacy, pending; starts on the rest,
                unknown included.
The one difference between readiness and requests is `empty`: ready so the
deploy-then-ingest bootstrap cannot deadlock, while every request is refused.
A raising probe leaves a cached result in place, so a pod can report unready
while requests are still served for up to one TTL.

Not modelled
- representation drift: every published build's manifest matches, so
  reembed_required and pending (and the startup refusal) are unreachable;
- a published build is never unsealed in model 1; "unsealed" is read as the
  gate's `sealed` phase, a build without its immutable build aliases;
- model 1's crashes, its exact reader and its snapshot disposal are off to
  bound the state space (the gate reads no sidecar, lock, snapshot or audit line);
- the stream body after the bind: an answer is one read of the bound physical;
- more than one request in flight per pod (one that waits on the lock
  re-reads the cache, the same as arriving after the lock);
- the cached exception object (its traceback growth is not a state);
- outside `slow-resolution`, a resolution ends in the window it began.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from typing import Any, NamedTuple

from tests.specs import publication as lifecycle
from tests.specs.checker import ENV, STEP, Spec, Step

SERVABLE, EMPTY, REFUSED = "servable", "empty", "refused"
READY = (SERVABLE, EMPTY)
EXPIRED = 2  # window boundaries after its stamp by which an entry is gone
LATE = 2  # window boundaries after which more than one TTL has passed


class Entry(NamedTuple):
    """`_cached`: the validated physical, its verdict and who stamped it."""

    build: int | None
    verdict: str
    age: int = 0
    wrong: int | None = None  # boundaries since it stopped matching a fresh resolution
    by: str = "request"  # request | probe | startup
    fault: bool = False  # the stamping resolution met a storage fault


class Failure(NamedTuple):
    """`_failed`: a recorded resolution exception."""

    age: int = 0
    by: str = "request"


class Pod(NamedTuple):
    phase: str = "starting"  # starting | up | down
    result: Entry | None = None
    failed: Failure | None = None
    res: tuple[str, int | None] | None = None  # the lock holder and the physical its alias read named
    req: str = "idle"  # idle | resolving | bound
    bound: int | None = None


class State(NamedTuple):
    store: lifecycle.State
    pods: tuple[Pod, ...]
    bad: tuple[int | None, ...]  # per build: boundaries since it became retiring, retired or alias-less
    changed: int  # boundaries since a fresh resolution's answer last changed (slow-resolution only)
    ghosts: frozenset[str]


@dataclass(frozen=True)
class Config:
    name: str
    lifecycle: lifecycle.Config
    pods: int = 1
    faults: tuple[str, ...] = ("alias",)  # alias: the alias read raises; control: a later read is swallowed
    reader_stop: bool = True
    forbidden_moves: bool = True  # False: no hand move onto a retiring build (docs/ingest.md forbids it)
    slow_resolution: bool = False
    broken: frozenset[str] = frozenset()
    skip: frozenset[str] = frozenset()
    # Known violations on main (property, what happens); fixing the code flips the test.
    expected: tuple[tuple[str, str], ...] = ()
    witnesses: tuple[str, ...] = ()
    max_states: int = 300_000


# --- what the gate reads ------------------------------------------------------


def _target(p: lifecycle.State) -> int | None:
    """`resolve_serving_generation`: the alias target when its collection exists."""
    t = p.serving
    return t if t is not None and p.builds[t].data else None


def _validate(p: lifecycle.State, i: int | None) -> str:
    """The manifest in the physical's own control, the publication record and both
    immutable build aliases; the retirement tombstone is not read."""
    if i is None:
        return EMPTY
    b = p.builds[i]
    return SERVABLE if b.control and b.sealed and b.dalias and b.calias else REFUSED


def fresh_verdict(p: lifecycle.State) -> tuple[int | None, str]:
    """What a resolution that ran entirely now would stamp."""
    t = _target(p)
    return t, _validate(p, t)


def _bad(b: lifecycle.Build) -> bool:
    return b.published and (b.tomb is not None or not (b.dalias and b.calias))


def _bad_ages(p: lifecycle.State, before: tuple[int | None, ...]) -> tuple[int | None, ...]:
    return tuple(
        ((before[i] if i < len(before) and before[i] is not None else 0) if _bad(b) else None)
        for i, b in enumerate(p.builds))


def initial(cfg: Config) -> State:
    store = lifecycle.initial(cfg.lifecycle)
    return State(store, tuple(Pod() for _ in range(cfg.pods)), _bad_ages(store, ()), 0, frozenset())


# --- the store moves (model 1) --------------------------------------------------


def _rejudge(pod: Pod, verdict: tuple[int | None, str]) -> Pod:
    e = pod.result
    if e is None:
        return pod
    wrong = None if (e.build, e.verdict) == verdict else (0 if e.wrong is None else e.wrong)
    return pod._replace(result=e._replace(wrong=wrong))


def _moved(cfg: Config, s: State, store: lifecycle.State) -> State:
    verdict = fresh_verdict(store)
    changed = s.changed if verdict == fresh_verdict(s.store) or not cfg.slow_resolution else 0
    return State(store, tuple(_rejudge(pod, verdict) for pod in s.pods), _bad_ages(store, s.bad),
                 changed, s.ghosts)


def _agent_down(s: State) -> bool:
    return all(pod.phase == "down" for pod in s.pods)


def store_steps(cfg: Config, s: State) -> Iterator[Step[State]]:
    for step in lifecycle.successors(cfg.lifecycle, s.store):
        # The launcher runs the disposal Job only with the agent at 0.
        if cfg.reader_stop and step.label.startswith("D:") and not _agent_down(s):
            continue
        t = step.target.serving
        if (not cfg.forbidden_moves and step.label.startswith("operator re-points") and t is not None
                and step.target.builds[t].tomb is not None):
            continue
        yield Step(f"lifecycle {step.label}", _moved(cfg, s, step.target), ENV)
    if cfg.reader_stop:
        if not any(pod.phase == "down" for pod in s.pods):
            yield Step("launcher scales the agent to 0", s._replace(
                pods=tuple(Pod(phase="down") for _ in s.pods)), ENV)
        elif s.store.op.pc == "idle":
            yield Step("launcher scales the agent back", s._replace(
                pods=tuple(Pod() for _ in s.pods)), ENV)


# --- one pod ------------------------------------------------------------------


def _put(s: State, k: int, pod: Pod, ghost: str | None = None) -> State:
    pods = s.pods[:k] + (pod,) + s.pods[k + 1:]
    return s._replace(pods=pods, ghosts=s.ghosts | {ghost} if ghost else s.ghosts)


def _alias_read(cfg: Config, s: State, k: int, owner: str) -> Iterator[Step[State]]:
    pod, me = s.pods[k], f"A{k}"
    t = _target(s.store)
    held = pod._replace(res=(owner, t), req="resolving" if owner == "request" else pod.req)
    yield Step(f"{me}: {owner} takes the lock; alias read names {t}", _put(s, k, held))
    if "alias" not in cfg.faults:
        return
    if owner == "request":
        failed = pod._replace(failed=Failure(0, owner), req="idle")
        yield Step(f"{me}: request alias read raises; failure recorded; 503", _put(s, k, failed), ENV)
    elif owner == "probe":
        recorded = pod._replace(failed=Failure(0, owner)) if "fresh_failure_recorded" in cfg.broken else pod
        yield Step(f"{me}: probe alias read raises; unready", _put(s, k, recorded), ENV)
    else:
        yield Step(f"{me}: startup alias read raises; starts with nothing cached",
                   _put(s, k, pod._replace(phase="up")), ENV)


def _stamp(cfg: Config, s: State, k: int) -> Iterator[Step[State]]:
    pod, me = s.pods[k], f"A{k}"
    assert pod.res is not None
    owner, i = pod.res
    outcomes = [(_validate(s.store, i), False)]
    if "control" in cfg.faults and i is not None:
        outcomes.append((REFUSED, True))
    now = fresh_verdict(s.store)
    for verdict, fault in outcomes:
        wrong = None if (i, verdict) == now else (0 if fault else s.changed)
        stamped = _stamped(pod, Entry(i, verdict, 0, wrong, owner, fault))
        ghost = None
        if owner == "request":
            stamped = (stamped._replace(req="bound", bound=i) if verdict == SERVABLE
                       else stamped._replace(req="idle"))
        elif owner == "probe":
            ready = verdict in READY or "readiness_ignores_outcome" in cfg.broken
            ghost = "ready-unservable" if ready and verdict not in READY else None
        else:
            stamped = stamped._replace(phase="up")
        how = "a read fails: unknown" if fault else verdict
        yield Step(f"{me}: {owner} validates {i}: {how}; stamped", _put(s, k, stamped, ghost),
                   ENV if fault else STEP)


def _stamped(pod: Pod, entry: Entry) -> Pod:
    """`_cached` and `_checked_at` written, `_failed` cleared, the lock released."""
    return pod._replace(result=entry, failed=None, res=None)


def _request(cfg: Config, s: State, k: int) -> Iterator[Step[State]]:
    pod, me = s.pods[k], f"A{k}"
    e, f = pod.result, pod.failed
    if e is not None:
        if e.verdict == SERVABLE:
            yield Step(f"{me}: request bound to cached {e.build}", _put(s, k, pod._replace(req="bound", bound=e.build)))
        else:
            ghost = "refused-by-fresh-fault" if e.fault and e.by != "request" else None
            yield Step(f"{me}: request refused from cached {e.verdict}", _put(s, k, pod, ghost))
    elif f is not None:
        ghost = "refused-by-fresh-fault" if f.by != "request" else None
        yield Step(f"{me}: request refused from the cached failure", _put(s, k, pod, ghost))
    elif pod.res is None:
        yield from _alias_read(cfg, s, k, "request")


def _answer(cfg: Config, s: State, k: int) -> Iterator[Step[State]]:
    pod, me = s.pods[k], f"A{k}"
    i = s.store.serving if "request_reads_alias" in cfg.broken else pod.bound
    done = pod._replace(req="idle", bound=None)
    if i is None or not s.store.builds[i].data:
        yield Step(f"{me}: data of {i} gone: error", _put(s, k, done))
        return
    ghost = None
    if i != pod.bound:
        ghost = "answered-unvalidated"
    elif (age := s.bad[i]) is not None and age >= LATE:
        ghost = "answered-bad-late"
    yield Step(f"{me}: request answered from {i}", _put(s, k, done, ghost))


def pod_steps(cfg: Config, s: State, k: int) -> Iterator[Step[State]]:
    pod, me = s.pods[k], f"A{k}"
    if pod.phase == "down":
        return
    if pod.res is not None:
        yield from _stamp(cfg, s, k)
    elif pod.phase == "starting":
        yield from _alias_read(cfg, s, k, "startup")
    if pod.phase != "up":
        return
    if pod.req == "idle":
        yield from _request(cfg, s, k)
    elif pod.req == "bound":
        yield from _answer(cfg, s, k)
    if pod.res is None:
        yield from _alias_read(cfg, s, k, "probe")
    if pod.result is not None and pod.result.age == EXPIRED - 1:
        yield Step(f"{me}: cached result reaches its TTL", _put(s, k, pod._replace(result=None)))
    if pod.failed is not None and pod.failed.age == EXPIRED - 1:
        yield Step(f"{me}: cached failure reaches its TTL", _put(s, k, pod._replace(failed=None)))


def _aged(pod: Pod) -> Pod:
    e, f = pod.result, pod.failed
    if e is not None:
        e = None if e.age + 1 >= EXPIRED else e._replace(
            age=e.age + 1, wrong=None if e.wrong is None else min(e.wrong + 1, LATE))
    if f is not None:
        f = None if f.age + 1 >= EXPIRED else f._replace(age=f.age + 1)
    return pod._replace(result=e, failed=f)


def _boundary(cfg: Config, s: State) -> State:
    return s._replace(
        pods=tuple(_aged(pod) for pod in s.pods),
        bad=tuple(None if a is None else min(a + 1, LATE) for a in s.bad),
        changed=min(s.changed + 1, LATE) if cfg.slow_resolution else 0)


def successors(cfg: Config, s: State) -> Iterator[Step[State]]:
    for k in range(len(s.pods)):
        yield from pod_steps(cfg, s, k)
    if cfg.slow_resolution or all(pod.res is None for pod in s.pods):
        yield Step("a TTL window boundary passes", _boundary(cfg, s))
    yield from store_steps(cfg, s)


# --- properties -----------------------------------------------------------------


def quiescent(s: State) -> bool:
    return all(pod.res is None and pod.req == "idle" for pod in s.pods)


INVARIANTS = {
    # Retiring, retired or without an immutable build alias for more than one TTL.
    "NoLateAnswerFromBadBuild": lambda s: "answered-bad-late" not in s.ghosts,
    "AnswerFromValidatedBuild": lambda s: "answered-unvalidated" not in s.ghosts,
    # docs/agent.md: a failed fresh validation never refuses requests by itself.
    "FreshValidationNeverRefusesRequests": lambda s: "refused-by-fresh-fault" not in s.ghosts,
    # Readiness and the request gate differ only by the stated empty bootstrap.
    "ReadyOnlyIfServableOrEmpty": lambda s: "ready-unservable" not in s.ghosts,
    # No usable entry disagrees with a fresh resolution later than one TTL after the store changed.
    "ConvergesWithinTTL": lambda s: all(pod.result is None or pod.result.wrong != LATE for pod in s.pods),
}

RECOVERABLE = {
    # Every running pod can drop what disagrees with a fresh resolution (no state pins it).
    "PodsConverge": lambda s: all(
        pod.phase == "down" or (pod.phase == "up" and pod.res is None and pod.failed is None
                                and (pod.result is None or pod.result.wrong is None))
        for pod in s.pods),
}


def _bound(s: State) -> Iterator[tuple[Pod, lifecycle.Build]]:
    for pod in s.pods:
        if pod.req == "bound" and pod.bound is not None:
            yield pod, s.store.builds[pod.bound]


WITNESSES = {
    "probe-result-serves-request": lambda s: any(
        p.req == "bound" and p.result is not None and p.result.by == "probe" for p in s.pods),
    "bound-to-superseded": lambda s: any(p.bound != s.store.serving for p, _ in _bound(s)),
    "stale-cache-after-cutover": lambda s: any(
        p.result is not None and p.result.verdict == SERVABLE and p.result.wrong is not None for p in s.pods),
    "failure-cached": lambda s: any(p.failed is not None for p in s.pods),
    "probe-fault-cached": lambda s: any(
        p.result is not None and p.result.fault and p.result.by != "request" for p in s.pods),
    "unready-while-serving": lambda s: any(
        p.phase == "up" and p.res is None and p.result is not None and p.result.verdict == SERVABLE
        for p in s.pods),
    "empty-ready": lambda s: any(
        p.result is not None and p.result.verdict == EMPTY and p.result.by == "probe" for p in s.pods),
    "served-after-first-publication": lambda s: any(p.req == "bound" for p in s.pods),
    "pods-disagree": lambda s: len({p.result.build for p in s.pods if p.result is not None
                                    and p.result.verdict == SERVABLE}) > 1,
    "stale-entry-stamped-late": lambda s: any(
        p.result is not None and p.result.wrong is not None and p.result.wrong > p.result.age for p in s.pods),
    "answering-retiring": lambda s: any(b.tomb == lifecycle.RETIRING and b.data for _, b in _bound(s)),
    "answering-alias-less": lambda s: any(not b.dalias and b.data for _, b in _bound(s)),
    "bound-to-retired": lambda s: any(b.tomb == lifecycle.RETIRED for _, b in _bound(s)),
    "alias-less-target-refused": lambda s: any(
        p.result is not None and p.result.verdict == REFUSED and not p.result.fault for p in s.pods),
    "retiring-target-served": lambda s: (t := s.store.serving) is not None
    and s.store.builds[t].tomb == lifecycle.RETIRING and any(p.bound == t for p, _ in _bound(s)),
    "build-retired": lambda s: any(b.tomb == lifecycle.RETIRED for b in s.store.builds),
    "served-after-retirement": lambda s: any(b.tomb == lifecycle.RETIRED for b in s.store.builds)
    and any(p.req == "bound" for p in s.pods),
}


def _lc(name: str, **change: Any) -> lifecycle.Config:
    return replace(lifecycle.CONFIGS[name], crashes=False, witnesses=(), expected=(), **change)


_GATE_IGNORES_TOMBSTONE = (
    "the gate never reads the retirement tombstone, so a serving alias that names a retiring build "
    "(S1 stored while the alias was moved onto the target, or a hand move onto a retiring build) is "
    "answered for as long as it stays the alias target; only exact reads refuse it")

CONFIGS = {
    # Nothing published yet: empty is ready, every request refused, then the first cutover.
    "bootstrap": Config("bootstrap", _lc("first-publish"),
                        witnesses=("empty-ready", "served-after-first-publication", "failure-cached")),
    # Two cutovers under traffic and probes; only the alias read faults (it raises).
    "cutover": Config("cutover", _lc("publish"),
                      witnesses=("probe-result-serves-request", "bound-to-superseded", "stale-cache-after-cutover",
                                 "failure-cached", "unready-while-serving")),
    # The swallowed fault too: a probe's unknown is stamped where requests read it.
    "control-faults": Config("control-faults", _lc("publish", max_builds=2), faults=("alias", "control"),
                             expected=(("FreshValidationNeverRefusesRequests", (
                                 "a probe or startup validation that meets a fault after the alias read "
                                 "stamps unknown as the cached result, refusing requests for up to the "
                                 "TTL after the store is back; only a raised fault is kept out")),),
                             witnesses=("probe-fault-cached",)),
    "two-pods": Config("two-pods", _lc("publish", max_builds=2), pods=2, faults=(),
                       witnesses=("pods-disagree", "bound-to-superseded")),
    # A resolution may span a window boundary: the TTL runs from the stamp, not the alias read.
    "slow-resolution": Config("slow-resolution", _lc("publish", max_builds=2), faults=(), slow_resolution=True,
                              expected=(("ConvergesWithinTTL", (
                                  "the TTL is stamped when the resolution ends, so a pod whose alias "
                                  "read preceded a move keeps the old build for one TTL after the "
                                  "slow resolution ends: one TTL plus one resolution after the move")),),
                              witnesses=("stale-entry-stamped-late",)),
    # Disposal of a superseded build with the readers stopped, as the launcher runs it.
    "disposal": Config("disposal", _lc("dispose-read", reader=False, reader_faults=False),
                       witnesses=("build-retired", "served-after-retirement")),
    # Unsupported: disposal with the agent running. Expected: no reader lease (docs/agent.md).
    "online-disposal": Config("online-disposal",
                              _lc("dispose-read", retained=1, max_builds=4, reader=False, reader_faults=False),
                              reader_stop=False, faults=(),
                              expected=(("NoLateAnswerFromBadBuild", (
                                  "documented limit: TTL expiry does not drain a request already bound, "
                                  "so a build disposed of beside a running agent is answered after its "
                                  "tombstone; the launcher stops the readers for this reason")),),
                              witnesses=("answering-retiring", "answering-alias-less", "bound-to-retired")),
    # Hand moves of the serving alias beside disposal (model 1's own configuration).
    # Skipped: the docs forbid a hand move onto a retiring build, so serving it is the operator's.
    "hand-alias-move": Config("hand-alias-move", _lc("hand-alias-move"), faults=(),
                              skip=frozenset({"NoLateAnswerFromBadBuild"}),
                              witnesses=("retiring-target-served", "alias-less-target-refused")),
    # Only the hand moves the docs allow: S1 still tombstones a build the alias was moved onto.
    "hand-alias-move-allowed": Config("hand-alias-move-allowed", _lc("hand-alias-move"), faults=(),
                                      forbidden_moves=False,
                                      expected=(("NoLateAnswerFromBadBuild", _GATE_IGNORES_TOMBSTONE),),
                                      witnesses=("retiring-target-served",)),
}


@dataclass(frozen=True)
class Broken:
    """A reproduction of a real past defect: the configuration that reaches it,
    the property that must catch it, where it was found and how it was fixed."""

    config: str
    catches: str
    source: str
    fixed_in: str
    extra: frozenset[str] = field(default_factory=frozenset)


BROKEN = {
    "readiness_ignores_outcome": Broken(
        "control-faults", "ReadyOnlyIfServableOrEmpty",
        "escaped to main: /healthz answered HTTP 200 whatever the representation outcome (the outcome was "
        "a JSON label), so a pod stayed ready whatever it would serve. Composed here with today's request "
        "gate, which refuses that outcome, so the flag shows a ready pod refusing every request",
        "/healthz returns 503 for every outcome outside compatible, record_only_drift and empty"),
    "request_reads_alias": Broken(
        "cutover", "AnswerFromValidatedBuild",
        "escaped to main: the contract check read the alias-derived name and retrieval went through the "
        "alias, so a request could read a generation whose contract was never checked. Composed here with "
        "today's gate: the request validates a build, then reads whatever the alias names when it answers",
        "the gate resolves the alias to its physical and every retrieval path binds to that physical"),
    "fresh_failure_recorded": Broken(
        "cutover", "FreshValidationNeverRefusesRequests",
        "found in review before merge: a raising readiness probe or startup validation filled the failure "
        "cache requests read, refusing requests for the TTL after the store was back",
        "ServingGate.generation records a failure only when fresh is false"),
}


def spec(cfg: Config) -> Spec[State]:
    return Spec(
        name=cfg.name + ("" if not cfg.broken else " +" + ",".join(sorted(cfg.broken))),
        initial=(initial(cfg),),
        successors=lambda s: successors(cfg, s),
        invariants={k: v for k, v in INVARIANTS.items() if k not in cfg.skip},
        quiescent=quiescent,
        recoverable={k: v for k, v in RECOVERABLE.items() if k not in cfg.skip},
        witnesses={k: WITNESSES[k] for k in cfg.witnesses},
        max_states=cfg.max_states,
    )


def broken_config(flag: str) -> Config:
    b = BROKEN[flag]
    return replace(CONFIGS[b.config], broken=frozenset({flag}) | b.extra)
