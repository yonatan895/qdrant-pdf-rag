#!/usr/bin/env python3
"""Gap release driver: the runbook's release steps as one resumable command.

Owner doc: docs/runbooks/gap-release.md ("Release driver"); decisions in ADR-0009 §5. The driver
only starts the existing commands (scripts/gap/release.sh pack, assemble, verify and
rehearse-check, the bundle's bootstrap.sh and the airgap pipeline of a bootstrapped workspace)
and returns a failing command's exit code as it is, so every refusal is the step's own. It
holds no authority: it never signs and takes no key, credential or bypass. It stops with exit 0
and one fixed line where a person acts: the signature, and the promotion, which runs only when
this invocation carries the release identity. Standard library only (runs under python3 -I).
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import tarfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

STATE_NAME = "release-driver.state.json"
LOCK_NAME = "release-driver.lock"
SIGNATURE_NAME = "SHA256SUMS.sig"
STATE_VERSION = "1"

# Runbook order. verify is read-only: it runs again in every invocation that executes bundle
# code, so its record feeds the gate table and never lets a later step skip it.
STEPS: tuple[str, ...] = (
    "pack", "assemble", "verify", "rehearsal-bootstrap", "rehearse-check", "rehearsal-pipeline",
    "promote-bootstrap", "promote-pipeline",
)
ORDERED: tuple[str, ...] = tuple(step for step in STEPS if step != "verify")
BEFORE_PROMOTION: tuple[str, ...] = ORDERED[:-1]
BOOTSTRAPS: tuple[str, ...] = ("rehearsal-bootstrap", "promote-bootstrap")
STATUSES = ("started", "done", "failed")

# The two points where a person acts (exit 0), and the end of the release.
STOP_SIGNATURE = "STOP signature-needed"
STOP_PROMOTE = "STOP promote-needed"
PROMOTED = "PROMOTED {sha} {identity}"

# The driver's own refusals (exit 1). A step's refusal is never one of these: it is the step's.
_REFUSED = "STOP: gap release driver refused: "
REFUSE_STATE = _REFUSED + ("the state file is not one this driver wrote (unreadable, unknown version or "
                           "edited by hand); nothing was run")
REFUSE_TAG = _REFUSED + "the state file belongs to another tag; nothing was run"
REFUSE_BASE = _REFUSED + "the state file belongs to another base release; nothing was run"
REFUSE_STALE = _REFUSED + "the recorded step {step} no longer matches the release workspace; nothing was run"
REFUSE_POSTCONDITION = _REFUSED + "{step} exited 0 but its postcondition does not hold; the step was not recorded"
REFUSE_EARLY_PROMOTE = _REFUSED + "--promote was given before the rehearsal completed; nothing was run"
REFUSE_BUSY = _REFUSED + "another run holds this release workspace; nothing was run"
REFUSE_DIRS = _REFUSED + ("--rehearsal-dir and --promote-dir must be two directories of their own, absent or "
                          "empty before their bootstrap; nothing was run")
REFUSE_PATH = _REFUSED + "a path in the release workspace is unreadable or unwritable"

# What the steps print when they complete (parity with their sources is pinned by test).
PIPELINE_LIVE = "PIPELINE STAGES COMPLETE: deployment, ingest and smoke passed"
PIPELINE_LIVE_NO_INGEST = "PIPELINE STAGES COMPLETE: deployment and smoke passed; ingest NOT RUN"
PIPELINE_DRYRUN = "PIPELINE DRY-RUN COMPLETE: rendering passed; live acceptance NOT RUN"
BOOTSTRAP_DONE = "SUCCESS: Sneakernet bootstrap completed successfully."
REHEARSE_READY = "REHEARSE READY "
_PACKED = re.compile(r"PACKED ([0-9a-f]{40}) ([0-9a-f]{64})")
_ASSEMBLED = re.compile(r"ASSEMBLED ([0-9a-f]{40}) ([0-9a-f]{64}) ([0-9a-f]{64})")
_VERIFIED = re.compile(r"VERIFIED ([0-9a-f]{40}) ([0-9a-f]{64})")
_HEX40 = re.compile(r"[0-9a-f]{40}")
_HEX64 = re.compile(r"[0-9a-f]{64}")

DEFAULT_WORKSPACE = "qdrant-pdf-rag"  # bootstrap.sh's own default for AIRGAP_WORKSPACE
PROMOTION_MARKER = "dist/gap-promotion.txt"  # written by the declared promotion deploy (common.sh)


@dataclass(frozen=True)
class GateRow:
    key: str
    check: str
    required: str


# The Gate rows of docs/gap-release-record.md, in its order (pinned equal by test).
GATE_ROWS: tuple[GateRow, ...] = (
    GateRow("tag-pipeline", "Tag pipeline on `gate`, every lane", "always"),
    GateRow("licence", "Licence check on the tagged tree", "always"),
    GateRow("verify", "`release.sh verify` from the installed release (`VERIFIED` line)", "always"),
    GateRow("rehearsal-bootstrap", "Rehearsal bootstrap with both anchors, sha and member checksums", "always"),
    GateRow("registry-load",
            'Authenticated TLS registry load (same digests as the base: record "identical digest")', "always"),
    GateRow("gateway-probe", "Gateway probe from the application pod", "always"),
    GateRow("full-pipeline", "Full pipeline on a synthetic corpus, no skipped ingest, search or tracing", "always"),
    GateRow("image-reconciliation", "Running image digest reconciliation (rehearsal, and again at promotion)",
            "always"),
    GateRow("answers", "Cited answer, follow-up, chat aliases, stream completion, traces", "always"),
    GateRow("site-acceptance", "Site OpenShift acceptance (go-live checks)", "always"),
    GateRow("packaging-extras",
            "PVC writes, pod replacement and trace recovery, repeat deploy and ingest, snapshot restore",
            "when the delta selects `packaging`"),
    GateRow("open-webui", "Open WebUI checks (needs a rehearsal host and IdP client)",
            "when the delta touches the docs front end"),
    GateRow("lanes", "`load`, `agent_probes`, `ha`, `eval_retrieval` lanes", "when selected"),
    GateRow("teardown", "Rehearsal teardown: namespace empty", "always"),
    GateRow("promotion-identity", "Promotion: sha256 of `SHA256SUMS` equals the release identity above", "always"),
)
# The driver writes PASS, FAIL or NOT RUN only. INHERITED and WAIVED need a person's evidence
# (the base release's record, the second approver), so they are written in the record, never here.
PASS, FAIL, NOT_RUN = "PASS", "FAIL", "NOT RUN"
NOTE_PIPELINE_ONLY = "rehearsal pipeline completed; the driver does not collect this row's evidence"
NOTE_FULL_PIPELINE = ("rehearsal pipeline completed ({ingest}); the corpus kind and skipped checks are not "
                      "collected by the driver")
EVIDENCE_BOOTSTRAP = "bootstrap exit 0; workspace HEAD and dist/SHA256SUMS match the release identity"
EVIDENCE_PROBE = "rehearsal pipeline completed live; it runs the probe after the rollout"
EVIDENCE_PROMOTION = f"promotion deploy recorded this release identity in {PROMOTION_MARKER}"


class DriverRefusal(Exception):
    """One of the driver's own fixed refusal lines."""


class _Unmet(Exception):
    """A step exited 0 without the result the runbook states for it."""


@dataclass
class State:
    tag: str
    base_identity: str = ""
    sha: str = ""
    release_identity: str = ""
    gap_base: str = ""
    tarball_sha256: str = ""
    dirs: dict[str, str] = field(default_factory=dict)
    steps: dict[str, dict[str, str]] = field(default_factory=dict)

    def body(self) -> dict[str, object]:
        return {
            "version": STATE_VERSION, "tag": self.tag, "base_identity": self.base_identity, "sha": self.sha,
            "release_identity": self.release_identity, "gap_base": self.gap_base,
            "tarball_sha256": self.tarball_sha256, "dirs": self.dirs, "steps": self.steps,
        }

    def status(self, step: str) -> str:
        return self.steps.get(step, {}).get("status", "")

    def done(self, step: str) -> bool:
        return self.status(step) == "done"


def _checksum(body: Mapping[str, object]) -> str:
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _str_map(value: object) -> dict[str, str]:
    if not isinstance(value, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in value.items()):
        raise ValueError("not a string map")
    return dict(value)


def load_state(path: Path) -> State | None:
    """The state this driver wrote, or None when there is none. Anything else is refused: a
    checksum that does not match (a hand edit or a torn file), an unknown version or step, and
    a step recorded after one that did not complete."""
    if not path.exists() and not path.is_symlink():
        return None
    try:
        if path.is_symlink() or not path.is_file():
            raise ValueError("not a plain file")
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise TypeError("not an object")
        recorded = raw.pop("checksum", None)
        if recorded != _checksum(raw) or raw.get("version") != STATE_VERSION:
            raise ValueError("checksum or version")
        scalars = {name: raw[name] for name in ("tag", "base_identity", "sha", "release_identity", "gap_base",
                                                "tarball_sha256")}
        if not all(isinstance(value, str) for value in scalars.values()):
            raise ValueError("field type")
        steps_raw = raw["steps"]
        if not isinstance(steps_raw, dict):
            raise TypeError("steps")
        state = State(dirs=_str_map(raw["dirs"]), steps={name: _str_map(rec) for name, rec in steps_raw.items()},
                      **scalars)
    except (OSError, ValueError, KeyError, TypeError):
        raise DriverRefusal(REFUSE_STATE) from None
    if not set(state.steps) <= set(STEPS) or not set(state.dirs) <= set(BOOTSTRAPS):
        raise DriverRefusal(REFUSE_STATE)
    if any(record.get("status") not in STATUSES for record in state.steps.values()):
        raise DriverRefusal(REFUSE_STATE)
    open_seen = False
    for step in ORDERED:
        if open_seen and step in state.steps:
            raise DriverRefusal(REFUSE_STATE)
        open_seen = open_seen or not state.done(step)
    if "verify" in state.steps and not state.done("assemble"):
        raise DriverRefusal(REFUSE_STATE)
    return state


def save_state(path: Path, state: State) -> None:
    body = state.body()
    text = json.dumps({**body, "checksum": _checksum(body)}, indent=2, sort_keys=True) + "\n"
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_kv(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition("=")
        if sep:
            out[key.strip()] = value.strip()
    return out


def bundle_identity(bundle: Path) -> str:
    """sha256 of a bundle's SHA256SUMS (a tarball or an unpacked directory); "" when unreadable.
    Used only to tell one base release from another: pack and verify do the trusting."""
    try:
        if bundle.is_dir():
            return _sha256_file(bundle / "SHA256SUMS")
        with tarfile.open(bundle, "r:") as archive:
            member = archive.getmember("SHA256SUMS")
            handle = archive.extractfile(member) if member.isreg() and member.size <= (1 << 20) else None
            return hashlib.sha256(handle.read()).hexdigest() if handle is not None else ""
    except (OSError, KeyError, tarfile.TarError):
        return ""


def _git_head(workspace: Path, env: Mapping[str, str]) -> str:
    clean = {key: value for key, value in env.items() if not key.startswith("GIT_")}
    try:
        proc = subprocess.run(["git", "-C", str(workspace), "rev-parse", "HEAD"], env=clean,
                              capture_output=True, text=True, check=False, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _run(cmd: Sequence[str], *, cwd: Path | None, env: Mapping[str, str],
         keep: Callable[[str], bool]) -> tuple[int, list[str]]:
    """Run one step where the person stands (cwd None), as when typed by hand. Its stdout is passed
    on line by line and its stderr is its own; only the lines keep() accepts (the closed
    completion lines) are held."""
    sys.stdout.flush()
    kept: list[str] = []
    with subprocess.Popen(list(cmd), cwd=cwd, env=dict(env), stdout=subprocess.PIPE) as proc:
        assert proc.stdout is not None
        for raw in proc.stdout:
            sys.stdout.buffer.write(raw)
            sys.stdout.buffer.flush()
            line = raw.decode("utf-8", "replace").strip()
            if keep(line):
                kept.append(line)
        code = proc.wait()
        return (128 - code if code < 0 else code), kept  # a signal reads as the shell reports it


def _nested(one: Path, other: Path) -> bool:
    return one == other or one in other.parents or other in one.parents


class Driver:
    def __init__(self, args: argparse.Namespace, env: Mapping[str, str], repo_root: Path) -> None:
        self.args = args
        self.env = dict(env)
        self.repo_root = repo_root
        self.work_dir: Path = args.work_dir.resolve()
        self.base_bundle: Path = args.base_bundle
        self.release_sh = str(repo_root / "scripts" / "gap" / "release.sh")
        self.state_path = self.work_dir / STATE_NAME
        self.state = State(tag=args.tag)
        self.dirs = {"rehearsal-bootstrap": args.rehearsal_dir.resolve(),
                     "promote-bootstrap": args.promote_dir.resolve()}
        self._verified = False

    # --- paths ---------------------------------------------------------------------------

    def workspace(self, bootstrap: str) -> Path:
        return self.dirs[bootstrap] / self.env.get("AIRGAP_WORKSPACE", DEFAULT_WORKSPACE)

    def tarball(self) -> Path:
        return self.work_dir / f"qdrant-pdf-rag-{self.state.sha}.tar"

    def _save(self) -> None:
        save_state(self.state_path, self.state)

    # --- what a recorded step left in the workspace ----------------------------------------

    def _pack_holds(self) -> bool:
        request_file, sums = self.work_dir / "request.txt", self.work_dir / "out" / "SHA256SUMS"
        if not request_file.is_file() or not sums.is_file():
            return False
        request = _read_kv(request_file)
        state = self.state
        return (bool(_HEX40.fullmatch(state.sha)) and bool(_HEX64.fullmatch(state.release_identity))
                and request.get("tag") == state.tag and request.get("sha") == state.sha
                and request.get("gap_base") == state.gap_base
                and request.get("release_identity") == state.release_identity
                and _sha256_file(sums) == state.release_identity)

    def _assemble_holds(self) -> bool:
        marker, tarball = self.work_dir / "signed.sha256", self.tarball()
        sidecar = Path(str(tarball) + ".sha256")
        if not (marker.is_file() and tarball.is_file() and sidecar.is_file()):
            return False
        return (marker.read_text(encoding="utf-8").strip() == self.state.release_identity
                and sidecar.read_text(encoding="utf-8") == f"{self.state.tarball_sha256}  {tarball.name}\n")

    def _bootstrap_holds(self, bootstrap: str) -> bool:
        workspace = self.workspace(bootstrap)
        sums, manifest = workspace / "dist" / "SHA256SUMS", workspace / "dist" / "MANIFEST.txt"
        if self.state.dirs.get(bootstrap) != str(self.dirs[bootstrap]) or not (sums.is_file() and manifest.is_file()):
            return False
        return (_sha256_file(sums) == self.state.release_identity
                and "origin: gap" in manifest.read_text(encoding="utf-8").splitlines()
                and _git_head(workspace, self.env) == self.state.sha)

    def _promotion_holds(self) -> bool:
        marker = self.workspace("promote-bootstrap") / PROMOTION_MARKER
        if marker.is_symlink() or not marker.is_file():
            return False
        return f"release_identity: {self.state.release_identity}" in marker.read_text(encoding="utf-8").splitlines()

    def _recheck(self) -> None:
        """A recorded step counts only while the workspace still shows what it left."""
        holds: dict[str, Callable[[], bool]] = {
            "pack": self._pack_holds,
            "assemble": self._assemble_holds,
            "rehearsal-bootstrap": lambda: self._bootstrap_holds("rehearsal-bootstrap"),
            "promote-bootstrap": lambda: self._bootstrap_holds("promote-bootstrap"),
            "promote-pipeline": self._promotion_holds,
        }
        if self.state.done("rehearsal-pipeline"):
            del holds["rehearsal-bootstrap"]  # the rehearsal is over: its workspace may be gone
        for step, check in holds.items():
            if self.state.done(step) and not check():
                raise DriverRefusal(REFUSE_STALE.format(step=step))
        for bootstrap in BOOTSTRAPS:
            recorded = self.state.dirs.get(bootstrap)
            if recorded is not None and recorded != str(self.dirs[bootstrap]):
                raise DriverRefusal(REFUSE_STALE.format(step=bootstrap))

    def _check_dirs(self) -> None:
        rehearsal, promote = self.dirs["rehearsal-bootstrap"], self.dirs["promote-bootstrap"]
        if _nested(rehearsal, promote):
            raise DriverRefusal(REFUSE_DIRS)
        for bootstrap, directory in self.dirs.items():
            if any(_nested(directory, other) for other in (self.work_dir, self.repo_root)):
                raise DriverRefusal(REFUSE_DIRS)
            inside = self.workspace(bootstrap).resolve()
            if directory not in inside.parents:
                raise DriverRefusal(REFUSE_DIRS)
            if bootstrap not in self.state.dirs and directory.exists() and (
                    not directory.is_dir() or any(directory.iterdir())):
                raise DriverRefusal(REFUSE_DIRS)

    # --- running a step ----------------------------------------------------------------------

    def _step(self, name: str, cmd: Sequence[str], *, cwd: Path | None, keep: Callable[[str], bool],
              post: Callable[[list[str]], dict[str, str]], env: Mapping[str, str] | None = None) -> int:
        print(f"==> gap release step: {name}", flush=True)
        self.state.steps[name] = {"status": "started"}
        self._save()
        code, kept = _run(cmd, cwd=cwd, env=self.env if env is None else env, keep=keep)
        if code != 0:
            self.state.steps[name] = {"status": "failed", "exit": str(code)}
            self._save()
            return code
        try:
            record = post(kept)
        except _Unmet:
            self.state.steps[name] = {"status": "failed", "exit": "0"}
            self._save()
            raise DriverRefusal(REFUSE_POSTCONDITION.format(step=name)) from None
        self.state.steps[name] = {"status": "done", **record}
        self._save()
        return 0

    def _pack(self) -> int:
        def post(kept: list[str]) -> dict[str, str]:
            match = _PACKED.fullmatch(kept[-1]) if kept else None
            request_file = self.work_dir / "request.txt"
            if match is None or not request_file.is_file():
                raise _Unmet
            request = _read_kv(request_file)
            state = self.state
            state.sha, state.release_identity = match.group(1), match.group(2)
            state.gap_base = request.get("gap_base", "")
            state.base_identity = bundle_identity(self.base_bundle)
            if not (_HEX40.fullmatch(state.gap_base) and state.base_identity and self._pack_holds()):
                raise _Unmet
            return {}

        return self._step("pack", ["sh", self.release_sh, "pack", "--tag", self.args.tag, "--remote",
                                   self.args.remote, "--base-bundle", str(self.base_bundle), "--work-dir",
                                   str(self.work_dir)],
                          cwd=None, keep=lambda line: _PACKED.fullmatch(line) is not None, post=post)

    def _assemble(self) -> int:
        def post(kept: list[str]) -> dict[str, str]:
            match = _ASSEMBLED.fullmatch(kept[-1]) if kept else None
            if match is None or (match.group(1), match.group(2)) != (self.state.sha, self.state.release_identity):
                raise _Unmet
            self.state.tarball_sha256 = match.group(3)
            if not self._assemble_holds():
                raise _Unmet
            return {}

        return self._step("assemble", ["sh", self.release_sh, "assemble", "--work-dir", str(self.work_dir),
                                       "--signature", str(self.work_dir / SIGNATURE_NAME)],
                          cwd=None, keep=lambda line: _ASSEMBLED.fullmatch(line) is not None, post=post)

    def _verify(self) -> int:
        """Read-only, so never trusted from state: once per invocation, before any bundle code."""
        if self._verified:
            return 0

        def post(kept: list[str]) -> dict[str, str]:
            match = _VERIFIED.fullmatch(kept[-1]) if kept else None
            if match is None or (match.group(1), match.group(2)) != (self.state.sha, self.state.release_identity):
                raise _Unmet
            return {}

        code = self._step("verify", ["sh", self.release_sh, "verify", "--bundle", str(self.tarball()),
                                     "--base-bundle", str(self.base_bundle), "--remote", self.args.remote],
                          cwd=None, keep=lambda line: _VERIFIED.fullmatch(line) is not None, post=post)
        self._verified = code == 0
        return code

    def _bootstrap(self, name: str) -> int:
        directory = self.dirs[name]

        def post(kept: list[str]) -> dict[str, str]:
            if BOOTSTRAP_DONE not in kept or not self._bootstrap_holds(name):
                raise _Unmet
            return {}

        # Recorded before the first write, so a rerun after a crash knows this directory is its own.
        self.state.dirs[name] = str(directory)
        self.state.steps[name] = {"status": "started"}
        self._save()
        directory.mkdir(parents=True, exist_ok=True)
        with tarfile.open(self.tarball(), "r:") as archive:
            archive.extractall(directory, filter="data")
        return self._step(name, ["sh", "bootstrap.sh"], cwd=directory, keep=lambda line: line == BOOTSTRAP_DONE,
                          post=post)

    def _rehearse_check(self) -> int:
        def post(kept: list[str]) -> dict[str, str]:
            if not kept:
                raise _Unmet
            return {}

        workspace = self.workspace("rehearsal-bootstrap")
        args = self.args
        return self._step("rehearse-check", [
            "sh", self.release_sh, "rehearse-check", "--rehearsal-workspace", str(workspace),
            "--rehearsal-namespace", args.rehearsal_namespace, "--prod-namespace", args.prod_namespace,
            "--rehearsal-registry", args.rehearsal_registry, "--prod-registry", args.prod_registry,
            "--kube-context", args.kube_context,
            "--candidate-manifest", str(workspace / "dist" / "MANIFEST.txt"),
            "--installed-manifest", str(self.repo_root / "dist" / "MANIFEST.txt"),
        ], cwd=None, keep=lambda line: line.startswith(REHEARSE_READY), post=post)

    def _pipeline(self, name: str, bootstrap: str, declared: Mapping[str, str]) -> int:
        def post(kept: list[str]) -> dict[str, str]:
            if not kept or PIPELINE_DRYRUN in kept:
                raise _Unmet
            if name == "promote-pipeline" and not self._promotion_holds():
                raise _Unmet
            return {"ingest": "ran" if kept[-1] == PIPELINE_LIVE else "not-run"}

        closing = (PIPELINE_LIVE, PIPELINE_LIVE_NO_INGEST, PIPELINE_DRYRUN)
        return self._step(name, ["sh", "scripts/tools/run-task.sh", "airgap:pipeline"],
                          cwd=self.workspace(bootstrap), keep=lambda line: line in closing, post=post,
                          env={**self.env, **declared})

    # --- the release ---------------------------------------------------------------------------

    def run(self) -> int:
        self.work_dir.mkdir(parents=True, exist_ok=True)
        with (self.work_dir / LOCK_NAME).open("a", encoding="utf-8") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise DriverRefusal(REFUSE_BUSY) from None
            return self._drive()

    def _drive(self) -> int:
        loaded = load_state(self.state_path)
        if loaded is not None:
            self.state = loaded
        state = self.state
        if state.tag != self.args.tag:
            raise DriverRefusal(REFUSE_TAG)
        if state.base_identity and state.base_identity != bundle_identity(self.base_bundle):
            raise DriverRefusal(REFUSE_BASE)
        self._recheck()
        self._check_dirs()
        if self.args.promote and not all(state.done(step) for step in BEFORE_PROMOTION):
            raise DriverRefusal(REFUSE_EARLY_PROMOTE)

        try:
            return self._steps()
        except DriverRefusal:
            self.print_gate_table()
            raise

    def _steps(self) -> int:
        state = self.state
        packed_before = state.done("pack")
        if not packed_before:
            code = self._pack()
            if code != 0:
                return self._failed(code)
        if not state.done("assemble"):
            if not os.path.lexists(self.work_dir / SIGNATURE_NAME):
                if packed_before:  # pack prints the identity itself when it runs
                    print(f"release_identity: {state.release_identity}")
                return self._stop(STOP_SIGNATURE)
            code = self._assemble()
            if code != 0:
                return self._failed(code)
        declared_rehearsal = {"GAP_REHEARSAL_INSTALLED_WORKSPACE": str(self.repo_root),
                              "GAP_REHEARSAL_KUBE_CONTEXT": self.args.kube_context}
        remaining: tuple[tuple[str, Callable[[], int]], ...] = (
            ("rehearsal-bootstrap", lambda: self._bootstrap("rehearsal-bootstrap")),
            ("rehearse-check", self._rehearse_check),
            ("rehearsal-pipeline",
             lambda: self._pipeline("rehearsal-pipeline", "rehearsal-bootstrap", declared_rehearsal)),
            ("promote-bootstrap", lambda: self._bootstrap("promote-bootstrap")),
        )
        for name, step in remaining:
            if state.done(name):
                continue
            code = self._verify() or step()
            if code != 0:
                return self._failed(code)
        if state.done("promote-pipeline"):
            return self._stop(PROMOTED.format(sha=state.sha, identity=state.release_identity))
        if not self.args.promote:
            return self._stop(STOP_PROMOTE)
        code = self._verify() or self._pipeline("promote-pipeline", "promote-bootstrap",
                                                {"GAP_PROMOTE_IDENTITY": self.args.promote})
        if code != 0:
            return self._failed(code)
        return self._stop(PROMOTED.format(sha=state.sha, identity=state.release_identity))

    def _failed(self, code: int) -> int:
        self.print_gate_table()
        return code

    def _stop(self, line: str) -> int:
        self.print_gate_table()
        print(line, flush=True)
        return 0

    # --- the gate table ------------------------------------------------------------------------

    def gate_table(self) -> list[tuple[str, str, str, str]]:
        state = self.state
        cells: dict[str, tuple[str, str]] = {}

        def exit_note(step: str) -> str:
            return f"{step} exit {state.steps[step].get('exit', '')}"

        if state.done("verify"):
            cells["verify"] = (PASS, f"VERIFIED {state.sha} {state.release_identity}")
        elif state.status("verify") == "failed":
            cells["verify"] = (FAIL, exit_note("verify"))
        if state.done("rehearsal-bootstrap"):
            cells["rehearsal-bootstrap"] = (PASS, EVIDENCE_BOOTSTRAP)
        elif state.status("rehearsal-bootstrap") == "failed":
            cells["rehearsal-bootstrap"] = (FAIL, exit_note("rehearsal-bootstrap"))
        if state.done("rehearsal-pipeline"):
            ingest = "ingest ran" if state.steps["rehearsal-pipeline"].get("ingest") == "ran" else "ingest NOT RUN"
            cells["gateway-probe"] = (PASS, EVIDENCE_PROBE)
            cells["full-pipeline"] = (NOT_RUN, NOTE_FULL_PIPELINE.format(ingest=ingest))
            for key in ("registry-load", "image-reconciliation", "answers"):
                cells[key] = (NOT_RUN, NOTE_PIPELINE_ONLY)
        elif state.status("rehearsal-pipeline") == "failed":
            cells["full-pipeline"] = (FAIL, exit_note("rehearsal-pipeline"))
        if state.done("promote-pipeline"):
            cells["promotion-identity"] = (PASS, EVIDENCE_PROMOTION)
        elif state.status("promote-pipeline") == "failed":
            cells["promotion-identity"] = (NOT_RUN, exit_note("promote-pipeline"))
        return [(row.check, row.required, *cells.get(row.key, (NOT_RUN, ""))) for row in GATE_ROWS]

    def print_gate_table(self) -> None:
        state = self.state
        print(f"GATE TABLE {state.tag} sha={state.sha or 'unknown'} "
              f"release_identity={state.release_identity or 'unknown'}")
        print("| Check | Required | Status | Evidence / reason |")
        print("|---|---|---|---|")
        for check, required, status, evidence in self.gate_table():
            print(f"| {check} | {required} | {status} | {evidence} |")
        sys.stdout.flush()


def _identity(value: str) -> str:
    if not _HEX64.fullmatch(value):
        raise argparse.ArgumentTypeError("the release identity is 64 lower-case hex characters")
    return value


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Gap release driver (docs/runbooks/gap-release.md): runs the release steps in order, "
                    "records each completed step in the release workspace and resumes after it. Rerun the "
                    "same command line after each stop; add --promote only to promote.")
    parser.add_argument("--tag", required=True)
    parser.add_argument("--remote", required=True, help="read-only GitLab URL (never stored)")
    parser.add_argument("--base-bundle", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, required=True, help="the release workspace of this tag")
    parser.add_argument("--rehearsal-dir", type=Path, required=True,
                        help="absent or empty directory the rehearsal workspace is bootstrapped in")
    parser.add_argument("--promote-dir", type=Path, required=True,
                        help="absent or empty directory the promotion workspace is bootstrapped in")
    parser.add_argument("--rehearsal-namespace", required=True)
    parser.add_argument("--prod-namespace", required=True)
    parser.add_argument("--rehearsal-registry", required=True)
    parser.add_argument("--prod-registry", required=True)
    parser.add_argument("--kube-context", required=True, help="the rehearsal cluster's context name")
    parser.add_argument("--promote", type=_identity, default=None, metavar="RELEASE_IDENTITY",
                        help="promote: the release identity as the merged record states it")
    args = parser.parse_args(argv)
    driver = Driver(args, os.environ, Path(__file__).resolve().parents[2])
    try:
        return driver.run()
    except DriverRefusal as refusal:
        print(str(refusal), file=sys.stderr)
        return 1
    except (OSError, ValueError, tarfile.TarError):
        print(REFUSE_PATH, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
