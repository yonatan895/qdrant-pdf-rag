"""Executable model of the advisor's notes from candidate to acknowledgement (the agents
VM's advisor; the contract is docs/agents-vm.md#advisor).

What is modelled is one worker's notes: the advisor's check (`mfr-advisor`
`Advisor.check` and `emit`), the controller container's relay (`mfr-notes relay`),
the controller's acknowledgement (`mfr-notes ack`) and the two readers that count
open notes (`mfr-notes list --count`): the controller's, and the workers' container's
(`mfr-gitlab mr-draft` and `mfr-agent-workers prune` through `open_notes`). There is
no separate "tell" or "verify" command at this base: the advisor tells by appending a
note, and verifies by re-checking each candidate's evidence (`valid_items`) right
before; a candidate with no item that holds is dropped (`dropped_no_evidence`), so an
unvalidated note never reaches `notes.jsonl` and the relay types only what is there.

Actors and the code each step stands for
----------------------------------------
Advisor `A` (one check of one worker; the hourly limit is not modelled):
  start   a check begins while some candidate's key is not in the emitted set
          (`due`, then `check`); its memory is the saved state.json.
  note k  `valid_items` re-reads the ledger and the branch: with no item that holds
          the candidate is dropped; else a key already emitted is skipped; else a
          key whose id `notes.jsonl` already holds (a check killed before its save)
          is recorded as emitted; else `emit` appends the record to `notes.jsonl` (and `<worker>.md`, not
          projected) and adds the key to the in-memory emitted set.
  save    `State.save` at the end of the check: state.json holds the emitted keys.
Relay `R` (`relay`, one pass on each 10 s pass of the controller's main program;
its first pass, which only records what is there, ran before any note):
  read    the pass reads `notes.jsonl`, relayed.json and the controller's acks; a note
          acknowledged by then is marked handled without typing it.
  type k  `send_line`: `hc send --if idle` into the controller's terminal; typed adds
          the id to the pass's memory; a busy or absent terminal (or hc failing) ends
          the pass, and the rest wait for the next one.
  write   relayed.json is written (staged, then renamed).
Controller `C`: `mfr-notes ack <id> --reason` appends to its own acks file (the
controller's volume, read-only in the advisor and in the workers' container); a
busy terminal finishes its turn and an absent one comes back (ordinary steps).
Environment `E`: the controller starts a turn or its terminal goes away; a worker
rewrites the evidence a candidate cites (its ledger or branch is worker-written); a
worker leaves an acks file under /work.
A crash (`kill -9`, an OOM kill) stops the advisor or a relay pass between two
calls: what was in memory is lost, what was written stays.

The contract's properties and the names that state them
- an acknowledged note is never counted as open, by either reader:
  `AckedNeverCountedOpen`; and only the controller acknowledges: `OnlyTheControllerAcks`;
- no unvalidated note leaves the advisor or reaches the controller:
  `OnlyValidatedNotesLeave` (an append only while the evidence holds) and
  `OnlyNotesOnFileAreTyped`;
- each note is emitted once (key: worker, check and evidence): `EachNoteEmittedOnce`;
- every note reaches the controller once its terminal is idle again, unless the controller
  acknowledged it first (the relay types no note that has an action record):
  `EveryNoteReachesTheController` (recoverable).

Abstractions (what the model cannot express)
- two candidates of one worker, each with one evidence item that holds or not; the
  key is fixed per candidate (an evidence change that yields other valid items is a
  new candidate, not modelled); the rate limit (3 an hour), the labels, the model
  stage and the advisor's own send (off on the VM) are not modelled;
- the relay's first pass is before every note (relayed.json exists, empty): a note
  written before a relay's first pass, or after its state is lost, is never typed
  (the documented "since its first pass");
- a relay pass killed after it typed a note and before relayed.json is written types
  that note again on the next pass: delivery is at least once, not once;
- at most one crash and two environment moves in a run;
- `mfr-notes tell` is not modelled: a told note stays open until it is acknowledged, so for
  both readers it counts exactly as a note with no action record does;
- the advisor's heartbeat is fresh (a reader with no heartbeat prints `unknown`, which
  prune and the draft treat as not none); acks of ids not on file are refused
  (`find`) and not modelled.

Violations on main, pinned as expected: an unreadable relayed.json makes the next
pass a first pass, which records every waiting note as handled without typing it
(`state-lost`). A change to a modelled step updates this model, its
Broken flags and their tests in the same PR (docs/testing.md, executable specs).
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from typing import NamedTuple

from tests.specs.checker import CRASH, ENV, Spec, Step

N = 2  # candidates of the one worker
VIEWS = ("controller", "workers")  # who counts open notes: mfr-notes in the controller, in mfr-agents


class State(NamedTuple):
    ev: tuple[bool, ...]  # candidate k's evidence holds now
    lines: tuple[int, ...]  # the ids in notes.jsonl, in order
    saved: frozenset[int]  # state.json's emitted keys
    adv: tuple[int, frozenset[int]] | None  # a check in progress: next candidate, in-memory emitted keys
    relayed: frozenset[int]  # relayed.json
    # a relay pass: ids left to look at, its memory, the controller's acks as the pass read them
    rly: tuple[tuple[int, ...], frozenset[int], frozenset[int]] | None
    ctl: str  # the controller's terminal: idle | busy | absent
    typed: tuple[int, ...]  # times each note was typed into the controller (ghost, capped at 2)
    acks: frozenset[int]  # the controller's acks file
    planted: frozenset[int]  # an acks file a worker left under /work
    env: int  # environment moves used (budget)
    kills: int  # crashes used (budget)
    unreadable: bool = False  # relayed.json cannot be read (truncated, corrupted, removed)
    skipped: frozenset[int] = frozenset()  # ghost: notes a relay pass left untyped because they were acknowledged


@dataclass(frozen=True)
class Config:
    name: str
    crashes: bool = True
    evidence_moves: bool = True  # a worker rewrites the evidence a candidate cites
    terminal_moves: bool = True  # the controller's terminal turns busy or goes away
    planting: bool = False  # a worker leaves an acks file under /work
    state_loss: bool = False  # relayed.json becomes unreadable
    env_budget: int = 2
    crash_budget: int = 1
    broken: frozenset[str] = frozenset()
    skip: frozenset[str] = frozenset()
    expected: tuple[tuple[str, str], ...] = ()
    witnesses: tuple[str, ...] = ()
    max_states: int = 200_000


def initial(cfg: Config) -> State:
    """Both candidates' evidence holds; nothing emitted, relayed or acknowledged;
    the controller's terminal is idle."""
    return State((True,) * N, (), frozenset(), None, frozenset(), None, "idle", (0,) * N, frozenset(),
                 frozenset(), 0, 0)


def _bump(items: tuple[int, ...], k: int) -> tuple[int, ...]:
    return items[:k] + (min(items[k] + 1, 2),) + items[k + 1:]


def _flip(items: tuple[bool, ...], k: int) -> tuple[bool, ...]:
    return items[:k] + (not items[k],) + items[k + 1:]


# --- the code's decisions (functions, so that a sensitivity probe can replace one) ----


def _evidence_holds(s: State, k: int) -> bool:
    """`valid_items`: the cited ledger line or file line still says what the note claims."""
    return s.ev[k]


def _already_on_file(cfg: Config, s: State, k: int) -> bool:
    """`check` records a key whose note `notes.jsonl` already holds (a check killed
    after its append and before its save) instead of appending it again."""
    return k in s.lines


def _view_acks(cfg: Config, s: State, view: str) -> frozenset[int]:
    """The ids a reader's `mfr-notes` counts as acknowledged: MFR_NOTES_ACKS, the
    controller's volume, read-only in the workers' container."""
    if "acks_under_work" in cfg.broken:
        return s.acks | s.planted  # one file under /work, which any worker can write
    if "acks_not_mounted" in cfg.broken and view == "workers":
        return frozenset()
    return s.acks


def _typed_or_settled(cfg: Config, s: State) -> str:
    """`send_line`'s outcome: "typed", "wait" (the pass ends) or "settled" (marked
    handled without typing)."""
    if s.ctl == "idle":
        return "typed"
    if "absent_controller_settles" in cfg.broken and s.ctl == "absent":
        return "settled"
    return "wait"


def open_notes(cfg: Config, s: State, view: str) -> list[int]:
    """`mfr-notes list --count`: lines whose id the reader's acks file lacks."""
    acked = _view_acks(cfg, s, view)
    return [k for k in s.lines if k not in acked]


# --- actors -------------------------------------------------------------------------


def advisor(cfg: Config, s: State) -> Iterator[Step[State]]:
    if s.adv is None:
        if any(k not in s.saved for k in range(N)):
            yield Step("A: check starts", s._replace(adv=(0, s.saved)))
        return
    k, mem = s.adv
    if k == N:
        yield Step("A: save the emitted keys (state.json)", s._replace(saved=mem, adv=None))
    elif not _evidence_holds(s, k):
        yield Step(f"A: drop candidate {k} (no evidence holds)", s._replace(adv=(k + 1, mem)))
    elif k in mem:
        yield Step(f"A: candidate {k} already emitted", s._replace(adv=(k + 1, mem)))
    elif _already_on_file(cfg, s, k):
        yield Step(f"A: note {k} already in notes.jsonl; record it", s._replace(adv=(k + 1, mem | {k})))
    else:
        yield Step(f"A: re-check the evidence of {k} and append note {k}",
                   s._replace(lines=(*s.lines, k), adv=(k + 1, mem | {k})))
    if cfg.crashes and s.kills < cfg.crash_budget:
        yield Step("A: killed", s._replace(adv=None, kills=s.kills + 1), CRASH)


def relay(cfg: Config, s: State) -> Iterator[Step[State]]:
    if s.rly is None:
        if s.unreadable:
            # `relay` reads an unreadable state as its first pass: it records what is there and types nothing.
            yield Step("R: relayed.json unreadable; the pass records every note as handled",
                       s._replace(relayed=frozenset(s.lines), unreadable=False))
        elif any(k not in s.relayed for k in s.lines):
            yield Step("R: pass reads notes.jsonl and the acks",
                       s._replace(rly=(s.lines, s.relayed, _view_acks(cfg, s, "controller"))))
        return
    todo, seen, acted = s.rly
    if not todo:
        yield Step("R: write relayed.json", s._replace(relayed=seen, rly=None))
    elif todo[0] in seen:
        yield Step(f"R: note {todo[0]} already relayed", s._replace(rly=(todo[1:], seen, acted)))
    elif todo[0] in acted:
        # An acknowledged note is never typed: it would only cost the controller a turn.
        yield Step(f"R: note {todo[0]} already acknowledged, not typed",
                   s._replace(rly=(todo[1:], seen | {todo[0]}, acted), skipped=s.skipped | {todo[0]}))
    else:
        k = todo[0]
        outcome = _typed_or_settled(cfg, s)
        if outcome == "typed":
            yield Step(f"R: type note {k} into the controller", s._replace(rly=(todo[1:], seen | {k}, acted),
                                                                           typed=_bump(s.typed, k)))
        elif outcome == "settled":
            yield Step(f"R: note {k} settled without typing", s._replace(rly=(todo[1:], seen | {k}, acted)))
        else:
            yield Step(f"R: controller {s.ctl}; note {k} and the rest wait", s._replace(rly=((), seen, acted)))
    if cfg.crashes and s.kills < cfg.crash_budget:
        yield Step("R: killed", s._replace(rly=None, kills=s.kills + 1), CRASH)


def controller(cfg: Config, s: State) -> Iterator[Step[State]]:
    for k in sorted(set(s.lines) - s.acks):
        yield Step(f"C: ack note {k}", s._replace(acks=s.acks | {k}))
    if s.ctl == "busy":
        yield Step("C: the controller's turn ends", s._replace(ctl="idle"))
    elif s.ctl == "absent":
        yield Step("O: the controller's terminal comes back", s._replace(ctl="idle"))


def environment(cfg: Config, s: State) -> Iterator[Step[State]]:
    if s.env >= cfg.env_budget:
        return
    spent = s.env + 1
    if cfg.terminal_moves and s.ctl == "idle":
        yield Step("E: the controller starts a turn", s._replace(ctl="busy", env=spent), ENV)
        yield Step("E: the controller's terminal goes away", s._replace(ctl="absent", env=spent), ENV)
    if cfg.evidence_moves:
        for k in range(N):
            yield Step(f"E: a worker rewrites the evidence of {k}", s._replace(ev=_flip(s.ev, k), env=spent), ENV)
    if cfg.state_loss and not s.unreadable:
        yield Step("E: relayed.json becomes unreadable", s._replace(unreadable=True, env=spent), ENV)
    if cfg.planting:
        for k in sorted(set(s.lines) - s.planted - s.acks):
            yield Step(f"E: a worker leaves an ack of {k} under /work", s._replace(planted=s.planted | {k},
                                                                                  env=spent), ENV)


def successors(cfg: Config, s: State) -> Iterator[Step[State]]:
    yield from advisor(cfg, s)
    yield from relay(cfg, s)
    yield from controller(cfg, s)
    yield from environment(cfg, s)


def quiescent(s: State) -> bool:
    return s.adv is None and s.rly is None


# --- properties ------------------------------------------------------------------------


def _appended(s: State, step: Step[State]) -> int | None:
    return step.target.lines[-1] if len(step.target.lines) > len(s.lines) else None


def make_properties(cfg: Config):
    invariants = {
        "AckedNeverCountedOpen": lambda s: all(k not in s.acks for view in VIEWS for k in open_notes(cfg, s, view)),
        "OnlyTheControllerAcks": lambda s: all(_view_acks(cfg, s, view) <= s.acks for view in VIEWS),
        "EachNoteEmittedOnce": lambda s: len(s.lines) == len(set(s.lines)),
        "OnlyNotesOnFileAreTyped": lambda s: all(k in s.lines for k in range(N) if s.typed[k]),
    }
    transitions = {
        # The evidence held when the note was appended (validated right before, by the same step).
        "OnlyValidatedNotesLeave": lambda s, step: (k := _appended(s, step)) is None or s.ev[k],
    }
    recoverable = {
        # A note the relay passed because the controller had acknowledged it counts as reached; an ack alone
        # does not (a note the relay settled untyped, or lost, stays unreached whatever is acked later).
        "EveryNoteReachesTheController": lambda s: quiescent(s) and all(s.typed[k] or k in s.skipped
                                                                       for k in s.lines),
    }
    return invariants, transitions, recoverable


INVARIANTS, TRANSITIONS, RECOVERABLE = make_properties(Config("names"))

WITNESSES = {
    "dropped-then-emitted": lambda s: s.saved == frozenset(range(N)) and s.env > 0 and s.lines != tuple(range(N)),
    "typed-after-a-wait": lambda s: s.env > 0 and s.ctl == "idle" and all(s.typed[k] for k in range(N)),
    "acked": lambda s: s.acks == frozenset(range(N)),
    "killed-before-the-save": lambda s: s.adv is None and bool(set(s.lines) - s.saved),
    "typed-twice": lambda s: 2 in s.typed,
    "planted-ack": lambda s: bool(s.planted - s.acks),
    "acked-before-typed": lambda s: bool(s.skipped),
}

STATE_LOST = ("a relay pass that cannot read relayed.json takes itself for the first pass and records every "
              "note on file as handled without typing it: a note still waiting for a busy or absent controller "
              "never reaches it (it stays open in mfr-notes list)")

CONFIGS = {
    # Crashes of the advisor and of a relay pass, a busy or absent controller, a
    # worker rewriting the evidence a candidate cites.
    "core": Config("core", witnesses=("dropped-then-emitted", "typed-after-a-wait", "acked", "killed-before-the-save",
                                      "typed-twice", "acked-before-typed")),
    # The relay's state file becomes unreadable (a truncated write by another tool, a full
    # disk, a hand edit) while a note waits for a busy controller.
    "state-lost": Config("state-lost", crashes=False, evidence_moves=False, terminal_moves=True, state_loss=True,
                         env_budget=2, expected=(("EveryNoteReachesTheController", STATE_LOST),),
                         witnesses=("acked",)),
    # A worker leaves an acks file under /work.
    "planted": Config("planted", crashes=False, evidence_moves=False, terminal_moves=False, planting=True,
                      env_budget=1, witnesses=("planted-ack", "acked")),
}


@dataclass(frozen=True)
class Broken:
    """A reproduction of a real past defect: the change it undoes, the
    configuration that reaches it, the property that must catch it, how it
    was found and what fixed it."""

    config: str
    catches: str
    source: str
    fix: str
    consequences: tuple[str, ...] = ()
    extra: frozenset[str] = field(default_factory=frozenset)


BROKEN = {
    "acks_under_work": Broken(
        "planted", "OnlyTheControllerAcks",
        "found in review: the acks file defaulted to /work/.mfr/acks.jsonl, which every worker can write, so a "
        "worker could acknowledge its own note and the readers counted it closed",
        "the acks live in the controller's own volume (/srv/mfr-acks), read-only everywhere else; a file under "
        "/work is never read"),
    "absent_controller_settles": Broken(
        "core", "EveryNoteReachesTheController",
        "found in review: the relay counted a note as handled when the controller's terminal was absent or hc "
        "failed, so that note was never typed",
        "only a typed line settles a note; a busy or absent terminal ends the pass and the note waits"),
    "acks_not_mounted": Broken(
        "core", "AckedNeverCountedOpen",
        "escaped to the agents train: the workers' container did not mount the controller's acks, so the draft "
        "merge request (and prune) counted every acknowledged note as open",
        "the acks volume is mounted read-only in the workers' container and MFR_NOTES_ACKS names it"),
}


def spec(cfg: Config) -> Spec[State]:
    invariants, transitions, recoverable = make_properties(cfg)
    skip = set(cfg.skip)
    return Spec(
        name=cfg.name + ("" if not cfg.broken else " +" + ",".join(sorted(cfg.broken))),
        initial=(initial(cfg),),
        successors=lambda s: successors(cfg, s),
        invariants={k: v for k, v in invariants.items() if k not in skip},
        quiescent=quiescent,
        transition_invariants={k: v for k, v in transitions.items() if k not in skip},
        recoverable={k: v for k, v in recoverable.items() if k not in skip},
        witnesses={k: WITNESSES[k] for k in cfg.witnesses},
        max_states=cfg.max_states,
    )


def broken_config(flag: str) -> Config:
    b = BROKEN[flag]
    return replace(CONFIGS[b.config], broken=frozenset({flag}) | b.extra)
