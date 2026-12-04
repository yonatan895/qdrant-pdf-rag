"""Trace conformance of the real advisor, relay and acknowledgement against the notes
model (tests/specs/agent_notes.py; recorder: tests/specs/agents_conformance.py).

The real `Advisor.check` runs on the advisor world of tests/test_devkit_kit.py with its
candidates fixed (two notes, each citing one shell call of the ledger; the checks
that produce candidates are not the subject); `mfr-notes relay` and `ack` run
in-process against a fake hc whose controller terminal the test makes busy or
absent. Projection, from stored content only: whether each cited ledger line still
has the cited exit, the ids in `notes.jsonl`, the keys in the advisor's state.json,
relayed.json, the lines the fake hc typed, the controller's acks and an acks file
under /work. A crash is an exception raised right after a wrapped call returns: the
advisor and the relay have no cleanup that writes, and the advisor's memory is a
new `Advisor` after it. After every event both readers' `mfr-notes list --count`
must equal the open notes of the projection less the acknowledged ones.
"""

from __future__ import annotations

import hashlib
import importlib.machinery
import importlib.util
import io
import json
import time
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path

import pytest

from tests.specs import agent_notes as model
from tests.specs.agents_conformance import Conformance, Disagreement
from tests.test_devkit_kit import NOTES_BIN, AdvisorWorld, adv

# The checked configuration with room for the scenarios' environment moves.
CONFIG = replace(model.CONFIGS["core"], name="conformance", env_budget=4, witnesses=())
CHECKS = ("C3", "C7")  # candidate k's check, in the advisor's priority order
HC = """#!/bin/sh
case "$1" in
  send) [ -e "$FAKE_BUSY" ] && exit 10
        [ -e "$FAKE_ABSENT" ] && exit 1
        printf '%s\\n' "$*" >> "$FAKE_TYPED" ;;
esac
"""


def _load_notes():
    loader = importlib.machinery.SourceFileLoader("mfr_notes_conf", str(NOTES_BIN))
    spec = importlib.util.spec_from_loader("mfr_notes_conf", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class Killed(BaseException):
    """The process stops right after the wrapped call returned."""


class World:
    def __init__(self, tmp: Path, monkeypatch: pytest.MonkeyPatch, *, cfg: model.Config = CONFIG):
        self.cfg = cfg
        self.w = w = AdvisorWorld(tmp / "advisor")
        self.lines = [w.shell("cmd-b", 1), w.shell("cmd-a", 1)]  # candidate k cites ledger line lines[k]
        self.items = [{"type": "cmd", "n": n, "exit": 1} for n in self.lines]
        self.keys = [hashlib.sha256("|".join(["w-1", check, json.dumps(item, sort_keys=True)]).encode()).hexdigest()
                     for check, item in zip(CHECKS, self.items, strict=True)]
        self.ids = [key[:16] for key in self.keys]
        self.notes = _load_notes()
        hc = tmp / "hc"
        hc.write_text(HC)
        hc.chmod(0o755)
        self.busy, self.absent, self.typed = tmp / "busy", tmp / "absent", tmp / "typed.log"
        self.acks = tmp / "side/acks/acks.jsonl"
        self.planted = w.work / ".mfr/acks.jsonl"
        self.relay_state = tmp / "home/.local/state/mfr-notes/relayed.json"
        self.relay_state.parent.mkdir(parents=True)
        self.relay_state.write_text("[]")  # the relay's first pass ran before any note
        for key, value in {"MFR_NOTES_DIR": str(w.notes), "MFR_NOTES_ACKS": str(self.acks), "HOME": str(tmp / "home"),
                           "MFR_HC_BIN": str(hc), "MFR_ADVISOR_CONTROLLER": "ctl", "FAKE_BUSY": str(self.busy),
                           "FAKE_ABSENT": str(self.absent), "FAKE_TYPED": str(self.typed), "MFR_WORKER": ""}.items():
            monkeypatch.setenv(key, value)
        self.env = w.env(MFR_ADVISOR_ACKS=str(self.acks))
        self.kill_at: tuple[str, int] | None = None
        self.calls = {"A": 0, "R": 0}
        candidates = [adv.note(check, f"headline {check}", "Title", "Act", [item])
                      for check, item in zip(CHECKS, self.items, strict=True)]
        monkeypatch.setattr(adv, "run_checks", lambda *args: [dict(c) for c in candidates])
        for name in ("append_line", "write_atomic"):  # the real functions, not an earlier world's wrappers
            monkeypatch.setattr(adv, name, self._after("A", getattr(getattr(adv, name), "__wrapped__", getattr(adv, name))))
        monkeypatch.setattr(self.notes, "send_line", self._after("R", self.notes.send_line))
        invariants, transitions, _ = model.make_properties(cfg)
        pinned = {name for name, _ in cfg.expected}
        self.c = Conformance(
            successors=lambda s: model.successors(cfg, s), project=self.project, read=self.read,
            initial=(model.initial(cfg),), invariants={k: v for k, v in invariants.items() if k not in pinned},
            transitions=transitions,
            idle=lambda actor, s: (s.adv is None) if actor == "A" else (s.rly is None) if actor == "R" else True)
        self.advisor = adv.Advisor(adv.Config(self.env))
        self.c.start()

    @staticmethod
    def project(s: model.State) -> tuple:
        return (s.ev, s.lines, s.saved, None if s.unreadable else s.relayed, s.typed, s.acks, s.planted, s.ctl,
                s.unreadable)

    def _after(self, actor: str, fn):
        def wrapped(*args, **kwargs):
            result = fn(*args, **kwargs)
            self.calls[actor] += 1
            self.c.event(actor, fn.__name__)
            self.check_counts()
            if self.kill_at == (actor, self.calls[actor]):
                raise Killed
            return result
        wrapped.__wrapped__ = fn  # type: ignore[attr-defined]
        return wrapped

    def _ids(self, path: Path) -> list[int]:
        out = []
        if path.is_file():
            for line in path.read_text().splitlines():
                ident = json.loads(line).get("id")
                out.append(self.ids.index(ident))
        return out

    def read(self) -> tuple:
        ledger = self.w.ledger.read_text().splitlines()
        ev = tuple(json.loads(ledger[n - 1]).get("exit") == 1 for n in self.lines)
        state = self.w.state / "state.json"
        saved = frozenset(self.keys.index(key) for key in json.loads(state.read_text())["emitted"]) \
            if state.is_file() else frozenset()
        try:
            relayed: frozenset[int] | None = frozenset(self.ids.index(ident)
                                                       for ident in json.loads(self.relay_state.read_text()))
        except ValueError:
            relayed = None
        typed_lines = self.typed.read_text().splitlines() if self.typed.is_file() else []
        typed = tuple(min(sum(f"note {ident} " in line for line in typed_lines), 2) for ident in self.ids)
        ctl = "busy" if self.busy.exists() else "absent" if self.absent.exists() else "idle"
        return (ev, tuple(self._ids(self.w.notes / "notes.jsonl")), saved, relayed, typed,
                frozenset(self._ids(self.acks)), frozenset(self._ids(self.planted)), ctl, relayed is None)

    def count(self, acks: Path) -> str:
        (self.w.notes / "advisor.json").write_text(json.dumps({"epoch": int(time.time())}))
        out = io.StringIO()
        with redirect_stdout(out), pytest.MonkeyPatch.context() as m:
            m.setenv("MFR_NOTES_ACKS", str(acks))
            assert self.notes.main(["list", "--worker", "w-1", "--count"]) == 0
        return out.getvalue().strip()

    def check_counts(self) -> None:
        _ev, lines, _saved, _relayed, _typed, acks, _planted, _ctl, _unreadable = self.read()
        want = str(sum(1 for k in lines if k not in acks))
        # The controller reads its own volume; the workers' container the same file, read-only.
        for reader, path in (("controller", self.acks), ("workers", self.reader_acks())):
            if self.count(path) != want:
                raise Disagreement(f"count: the {reader}' mfr-notes counts {self.count(path)} open notes, the "
                                   f"model {want}")

    def reader_acks(self) -> Path:
        return self.acks  # run_args: MFR_NOTES_ACKS names the read-only mount of the controller's volume

    # --- actors ---------------------------------------------------------------------

    def check(self, kill_after: int | None = None) -> bool:
        """One real check; True when it was killed."""
        self.calls["A"] = 0
        self.kill_at = None if kill_after is None else ("A", kill_after)
        try:
            self.advisor.scan()
            self.advisor.check("w-1", adv.read_decisions(self.advisor.cfg), time.time())
        except Killed:
            self.c.crash("A")
            self.advisor = adv.Advisor(adv.Config(self.env))  # restarted: its memory is state.json
            return True
        finally:
            self.kill_at = None
        self.c.end("A")
        return False

    def relay(self, kill_after: int | None = None) -> bool:
        """One real relay pass; True when it was killed."""
        self.calls["R"] = 0
        self.kill_at = None if kill_after is None else ("R", kill_after)
        try:
            assert self.notes.main(["relay"]) == 0
        except Killed:
            self.c.crash("R")
            return True
        finally:
            self.kill_at = None
        self.c.event("R", "relayed.json")
        self.c.end("R")
        self.check_counts()
        return False

    def ack(self, k: int) -> None:
        with redirect_stdout(io.StringIO()):
            assert self.notes.main(["ack", self.ids[k], "--reason", "read it"]) == 0
        self.c.event("C", "ack")
        self.check_counts()

    def evidence(self, k: int, holds: bool) -> None:
        text = self.w.ledger.read_text().splitlines(keepends=True)
        n = self.lines[k] - 1
        text[n] = text[n].replace('"exit": 0', '"exit": 1') if holds else text[n].replace('"exit": 1', '"exit": 0')
        self.w.ledger.write_text("".join(text))
        self.c.environment(f"the worker rewrites the evidence of {k}")

    def terminal(self, state: str) -> None:
        for flag in (self.busy, self.absent):
            flag.unlink(missing_ok=True)
        if state == "busy":
            self.busy.touch()
            self.c.environment("the controller starts a turn")
        elif state == "absent":
            self.absent.touch()
            self.c.environment("the controller's terminal goes away")
        else:
            self.c.event("C" if self.c.last[7] == "busy" else "O", "the terminal is idle again")

    def converged(self) -> bool:
        return all(model.RECOVERABLE["EveryNoteReachesTheController"](s) for s in self.c.candidates)


def test_notes_are_validated_relayed_once_idle_and_acked_as_the_model_allows(tmp_path, monkeypatch):
    r = World(tmp_path, monkeypatch)
    r.evidence(0, holds=False)
    r.check()  # candidate 0 dropped (no evidence holds), 1 emitted
    assert r.c.last[1] == (1,)
    r.evidence(0, holds=True)
    r.terminal("busy")
    r.check()
    r.relay()  # busy: nothing typed
    r.terminal("idle")
    r.relay()
    assert r.converged(), "\n".join(r.c.trace)
    r.ack(1)
    r.ack(0)
    assert r.count(r.acks) == "0"
    print("\n".join(r.c.trace))


def test_an_absent_controller_keeps_the_note_pending(tmp_path, monkeypatch):
    r = World(tmp_path, monkeypatch)
    r.check()
    r.terminal("absent")
    r.relay()
    assert not r.converged()
    r.terminal("idle")
    r.relay()
    assert r.converged(), "\n".join(r.c.trace)


@pytest.mark.parametrize("actor", ["A", "R"])
def test_a_kill_after_every_write_then_ordinary_runs_conform(tmp_path, monkeypatch, actor):
    """A check (or a relay pass) killed right after its n-th write, then an ordinary
    check and relay pass; n grows until a run finishes."""
    n = 1
    while True:
        r = World(tmp_path / f"n{n}", monkeypatch)
        if actor == "R":
            r.check()
        if not (r.check if actor == "A" else r.relay)(kill_after=n):
            break
        r.check()
        r.relay()
        r.relay()
        assert r.converged(), "\n".join(r.c.trace)
        n += 1
    # The advisor writes the repository shim, the two notes (notes.jsonl and the .md each) and its
    # state; the relay types two notes.
    assert n - 1 == (6 if actor == "A" else 2), "\n".join(r.c.trace)


def test_pinned_defect_an_unreadable_relay_state_swallows_a_waiting_note(tmp_path, monkeypatch):
    """Pinned defect (the model's state-lost configuration): a relay pass that cannot read
    relayed.json takes itself for the first pass and records every note on file as handled
    without typing it, so a note that waited for a busy controller never reaches it. The fix
    must flip this test (the note is typed once the controller is idle)."""
    r = World(tmp_path, monkeypatch, cfg=replace(model.CONFIGS["state-lost"], name="conformance", env_budget=4))
    r.check()
    r.terminal("busy")
    r.relay()  # the notes wait
    r.relay_state.write_text('["trunc')
    r.c.environment("relayed.json becomes unreadable")
    r.terminal("idle")
    r.relay()
    r.relay()
    assert not r.typed.exists()  # never typed
    assert sorted(json.loads(r.relay_state.read_text())) == sorted(r.ids)  # yet recorded as handled
    assert not r.converged()


# --- teeth: the real code with one step changed must fail on a named event -----------


def test_a_relay_that_settles_an_absent_controller_does_not_conform(tmp_path, monkeypatch):
    r = World(tmp_path, monkeypatch)
    send = r.notes.send_line
    monkeypatch.setattr(r.notes, "send_line", lambda target, note: send(target, note) or r.absent.exists())
    r.check()
    r.terminal("absent")
    with pytest.raises(Disagreement, match="^relayed.json: "):
        r.relay()


def test_an_advisor_that_skips_the_evidence_recheck_does_not_conform(tmp_path, monkeypatch):
    r = World(tmp_path, monkeypatch)
    monkeypatch.setattr(adv, "valid_items", lambda cfg, worker, repo, check, items, lines: list(items))
    r.evidence(0, holds=False)
    with pytest.raises(Disagreement, match="^append_line: "):
        r.check()


def test_readers_that_cannot_see_the_controllers_acks_do_not_conform(tmp_path, monkeypatch):
    r = World(tmp_path, monkeypatch)
    monkeypatch.setattr(r, "reader_acks", lambda: tmp_path / "not-mounted/acks.jsonl")
    r.check()
    with pytest.raises(Disagreement, match="^count: the workers' mfr-notes counts 2 open notes, the model 1"):
        r.ack(0)
