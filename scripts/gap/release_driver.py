#!/usr/bin/env python3
"""Gap release driver: the runbook's release steps as one resumable command.

Owner doc: docs/runbooks/gap-release.md ("Release driver"); decisions in ADR-0009 §5. The driver
only starts the existing commands (scripts/gap/release.sh pack, assemble, verify and
rehearse-check, the bundle's bootstrap.sh and the airgap pipeline of a bootstrapped workspace)
and returns a failing command's exit code as it is, so every refusal is the step's own. It
holds no authority: it never signs and takes no key, credential or bypass. It stops with exit 0
and one fixed line where a person acts: the signature, and the promotion, which runs only when
this invocation carries the release identity, and only where the typed production values point
(Driver._check_promotion). A recorded step counts only for the inputs it was done with
(Driver.inputs): a step that only reads runs again when they changed, a recorded step that wrote
is refused. Standard library only (runs under python3 -I).
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tarfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

STATE_NAME = "release-driver.state.json"
LOCK_NAME = "release-driver.lock"
SIGNATURE_NAME = "SHA256SUMS.sig"
STATE_VERSION = "2"

# Runbook order. verify is read-only: it runs again in every invocation that executes bundle
# code, so its record feeds the gate table and never lets a later step skip it.
STEPS: tuple[str, ...] = (
    "pack", "assemble", "verify", "rehearsal-bootstrap", "rehearse-check", "rehearsal-pipeline",
    "promote-bootstrap", "promote-pipeline",
)
ORDERED: tuple[str, ...] = tuple(step for step in STEPS if step != "verify")
BEFORE_PROMOTION: tuple[str, ...] = ORDERED[:-1]
BOOTSTRAPS: tuple[str, ...] = ("rehearsal-bootstrap", "promote-bootstrap")
# Steps that only read. When the inputs of a recorded one changed it runs again; a recorded step
# that wrote (every other one) is refused instead: it is neither assumed nor repeated.
READ_ONLY: tuple[str, ...] = ("verify", "rehearse-check")
REHEARSAL: tuple[str, ...] = ("rehearsal-bootstrap", "rehearse-check", "rehearsal-pipeline")
# unconfirmed: the promotion pipeline only (PROMOTE_UNCONFIRMED).
STATUSES = ("started", "done", "failed", "unconfirmed")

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
REFUSE_INPUTS = _REFUSED + ("the recorded step {step} was done with another bundle, workspace or target than this "
                            "run has; nothing was run")
REFUSE_POSTCONDITION = _REFUSED + "{step} exited 0 but its postcondition does not hold; the step was not recorded"
REFUSE_EARLY_PROMOTE = _REFUSED + "--promote was given before the rehearsal completed; nothing was run"
REFUSE_PROMOTED_IDENTITY = _REFUSED + ("--promote does not name the release identity that was promoted; "
                                       "nothing was run")
# Before a promotion starts anything (Driver._check_promotion). Settings that are not plain
# assignments get the first line too: they are refused, not guessed.
REFUSE_PROMOTE_TARGET = _REFUSED + ("the promotion workspace's settings do not name the namespace and registry this "
                                    "command line gives; nothing was run")
REFUSE_PROMOTE_RECORD = _REFUSED + ("the bundle's stage would not write the promotion record this driver reads "
                                    "(another form, or a directory at its path); nothing was run")
REFUSE_BUSY = _REFUSED + "another run holds this release workspace; nothing was run"
REFUSE_DIRS = _REFUSED + ("--rehearsal-dir and --promote-dir must be two directories of their own, absent or "
                          "empty before their bootstrap; nothing was run")
REFUSE_PATH = _REFUSED + "a path in the release workspace is unreadable or unwritable"
# Two ends that leave a step recorded as started. A person reads them to decide whether to rerun a
# promotion, so each says that the step may have finished. Ctrl-C is exit 130.
_RUNNING = "the step that was running is not recorded as done and may have completed; a rerun runs it again"
REFUSE_OUTPUT = "STOP: gap release driver stopped: its standard output was closed; " + _RUNNING
INTERRUPTED = "STOP: gap release driver interrupted: " + _RUNNING
# The promotion pipeline exited 0, so its deploy may have been made, without the record or the
# closing line read after it (exit 1, then and on every rerun): a rerun must not deploy again.
PROMOTE_UNCONFIRMED = ("STOP: gap release driver stopped: the promotion pipeline exited 0 without the record or "
                       "closing line the driver reads; the deploy is recorded as made and a rerun does not deploy "
                       "again: confirm the promotion by hand (runbook step 8)")

# What the steps print when they complete (parity with their sources is pinned by test).
PIPELINE_LIVE = "PIPELINE STAGES COMPLETE: deployment, ingest and smoke passed"
PIPELINE_LIVE_NO_INGEST = "PIPELINE STAGES COMPLETE: deployment and smoke passed; ingest NOT RUN"
PIPELINE_DRYRUN = "PIPELINE DRY-RUN COMPLETE: rendering passed; live acceptance NOT RUN"
BOOTSTRAP_DONE = "SUCCESS: Sneakernet bootstrap completed successfully."
REHEARSE_READY = "REHEARSE READY "
# The target rehearse-check resolved, and the one each writing stage of a declared rehearsal resolved.
READY_TARGET = REHEARSE_READY + "namespace={namespace} registry={registry} context={context} "
STAGE_REHEARSAL = "==> Gap release rehearsal: "
STAGE_TARGET = (STAGE_REHEARSAL + "namespace={namespace} registry={registry} context={context} "
                "(installed release namespace={prod_namespace})")
_PACKED = re.compile(r"PACKED ([0-9a-f]{40}) ([0-9a-f]{64})")
_ASSEMBLED = re.compile(r"ASSEMBLED ([0-9a-f]{40}) ([0-9a-f]{64}) ([0-9a-f]{64})")
_VERIFIED = re.compile(r"VERIFIED ([0-9a-f]{40}) ([0-9a-f]{64})")
_HEX40 = re.compile(r"[0-9a-f]{40}")
_HEX64 = re.compile(r"[0-9a-f]{64}")

DEFAULT_WORKSPACE = "qdrant-pdf-rag"  # bootstrap.sh's own default for AIRGAP_WORKSPACE
PROMOTION_MARKER = "dist/gap-promotion.txt"  # written by the declared promotion deploy (common.sh)
# What that record names of this release (runbook step 8): the bundle and the workspace. Its
# namespace and registry lines are the promotion workspace's settings, which the driver holds to
# the typed production values before the deploy (PROMOTE_TARGET) and does not read again after it:
# a refusal then would follow a deploy that completed.
MARKER_LINES: tuple[str, ...] = ("gap_promotion: 1", "release_identity: {identity}", "workspace: {workspace}")
# The bundle's own stage source, read (never started) in the promotion workspace before the deploy
# for the form in which it writes that record: a release that writes another form is refused
# before it deploys, not after.
STAGE_SOURCE = "scripts/airgap/common.sh"
RECORD_FORM = "printf '" + "".join(line.format(identity="%s", workspace="%s") + "\\n" for line in MARKER_LINES)
# Where a promotion goes, and the option that states it (rehearse-check holds the installed
# release to the same two options).
PROMOTE_TARGET: tuple[tuple[str, str], ...] = (("NAMESPACE", "--prod-namespace"),
                                               ("INTERNAL_REGISTRY", "--prod-registry"))
# The operator settings that decide where a workspace deploys (release.py resolves the same ones).
# Names and plain values: of a settings file only these assignments enter a digest.
TARGET_KEYS: tuple[str, ...] = ("NAMESPACE", "INTERNAL_REGISTRY", "QDRANT_RELEASE", "KC", "KUBECONFIG",
                                "HELM_KUBECONTEXT")
_TARGET_ASSIGNMENT = re.compile(rf"(?:{'|'.join(TARGET_KEYS)})\+?=")
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\+?=")
# plain_setting: what a value may consist of, and what a line may not hold (a carriage return or
# NUL, a command or parameter substitution, a continuation, a "#" inside a word).
_PLAIN_VALUE = re.compile(r"[A-Za-z0-9._:/-]*")
_NOT_PLAIN = re.compile(r"[\r\x00`]|\$[({]|\\$|\S#")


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
NOTE_UNCONFIRMED = "promotion pipeline exited 0; its record is not confirmed: confirm it by hand"
# The table's first line says where its rows come from: the state file is no evidence of a rehearsal.
TABLE_SOURCE = "rows from the driver's own progress record"


class DriverRefusal(Exception):
    """One of the driver's own fixed refusal lines."""


class _Unmet(Exception):
    """A step exited 0 without the result the runbook states for it."""


class _Unconfirmed(Exception):
    """The promotion pipeline exited 0 and may have deployed, without what is read after the deploy."""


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
    # Per step, the digests of the inputs it ran with (Driver.inputs). Digests only: no site value.
    inputs: dict[str, dict[str, str]] = field(default_factory=dict)

    def body(self) -> dict[str, object]:
        return {
            "version": STATE_VERSION, "tag": self.tag, "base_identity": self.base_identity, "sha": self.sha,
            "release_identity": self.release_identity, "gap_base": self.gap_base,
            "tarball_sha256": self.tarball_sha256, "dirs": self.dirs, "steps": self.steps, "inputs": self.inputs,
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
        steps_raw, inputs_raw = raw["steps"], raw["inputs"]
        if not isinstance(steps_raw, dict) or not isinstance(inputs_raw, dict):
            raise TypeError("steps")
        state = State(dirs=_str_map(raw["dirs"]), steps={name: _str_map(rec) for name, rec in steps_raw.items()},
                      inputs={name: _str_map(rec) for name, rec in inputs_raw.items()}, **scalars)
    except (OSError, ValueError, KeyError, TypeError):
        raise DriverRefusal(REFUSE_STATE) from None
    if not set(state.steps) <= set(STEPS) or not set(state.dirs) <= set(BOOTSTRAPS):
        raise DriverRefusal(REFUSE_STATE)
    if not set(state.inputs) <= set(STEPS):
        raise DriverRefusal(REFUSE_STATE)
    if any(record.get("status") not in STATUSES for record in state.steps.values()):
        raise DriverRefusal(REFUSE_STATE)
    if any(record.get("status") == "unconfirmed" for step, record in state.steps.items() if step != ORDERED[-1]):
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
    try:
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)  # an interrupted write leaves the state as it was and no file beside it


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _digest(*parts: str) -> str:
    return hashlib.sha256(json.dumps(parts).encode("utf-8")).hexdigest()


def _file_digest(path: Path) -> str:
    return _sha256_file(path) if path.is_file() else "absent"


def target_settings(path: Path) -> list[str] | None:
    """The TARGET_KEYS assignments of an operator settings file, in file order and as sh reads their
    quoting; [] without a file. None when the target cannot be read from the file's own text:
    anything but a list of assignments (a condition, a command, a sourced file, eval, a
    parameter expansion that assigns, text sh would not parse) or a target value built from a
    variable or a command. Such settings never equal a recorded fingerprint."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except (OSError, UnicodeDecodeError):
        return None
    lexer = shlex.shlex(text, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        return None
    if not all(_ASSIGNMENT.match(token) or token in ("export", ";") for token in tokens):
        return None
    assignments = [token for token in tokens if _TARGET_ASSIGNMENT.match(token)]
    return None if any("$" in token or "`" in token for token in assignments) else assignments


def plain_setting(path: Path, key: str) -> str | None:
    """The value sh leaves in `key` after sourcing the settings file at `path`, when the file's own
    text decides it beyond doubt; "" when the file does not set it, or is absent; None otherwise.

    A promotion is held to this reading, so it is narrower than target_settings (whose doubt only
    costs a rerun): where shlex and sh could read a file differently the answer is None. Every
    line is a comment or stands on its own: assignments only, after an optional leading
    `export`, separated by blanks or ";", with every quote closed on its line and none of
    _NOT_PLAIN (sh keeps a "#" inside a word and a carriage return, joins a line that ends in a
    backslash, and reads quotes inside a substitution on their own). `key` itself is assigned
    with "=" under its unquoted name, to a value of _PLAIN_VALUE characters; the last one counts.
    """
    try:
        text = path.read_bytes().decode("utf-8")  # as written: no newline translation
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeDecodeError):
        return None
    value = ""
    for line in text.split("\n"):
        if line.lstrip(" \t").startswith("#"):
            continue
        if _NOT_PLAIN.search(line):
            return None
        lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        try:
            tokens = list(lexer)
        except ValueError:
            return None
        commands: list[list[str]] = [[]]
        for token in tokens:
            if token == ";":
                commands.append([])
            else:
                commands[-1].append(token)
        for index, command in enumerate(commands):
            words = command[1:] if command[:1] == ["export"] else command
            if not words:
                if command or index < len(commands) - 1:
                    return None  # a bare export, or nothing before a ";"
                continue
            if not all(_ASSIGNMENT.match(word) for word in words):
                return None
            for word in words:
                name, _, assigned = word.partition("=")
                if name == key + "+" or (name == key and not _PLAIN_VALUE.fullmatch(assigned)):
                    return None
                if name == key:
                    value = assigned
        # The name itself is written without a quote or a backslash, or sh reads no assignment there.
        code = re.split(r"(?:^|[ \t])#", line, maxsplit=1)[0]
        if sum(token.partition("=")[0] == key for token in tokens) != len(re.findall(rf"(?:^|[ \t;]){key}=", code)):
            return None
    return value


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
        try:
            for raw in proc.stdout:
                sys.stdout.buffer.write(raw)
                sys.stdout.buffer.flush()
                line = raw.decode("utf-8", "replace").strip()
                if keep(line):
                    kept.append(line)
            code = proc.wait()
        except KeyboardInterrupt:
            # The terminal sent the interrupt to the step as well. Let it end before the driver
            # does (a second interrupt gives up the wait); its output is no longer read.
            proc.stdout.close()
            proc.wait()
            raise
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
        self._base_identity: str | None = None

    # --- paths ---------------------------------------------------------------------------

    def workspace(self, bootstrap: str) -> Path:
        return self.dirs[bootstrap] / self.env.get("AIRGAP_WORKSPACE", DEFAULT_WORKSPACE)

    def tarball(self) -> Path:
        return self.work_dir / f"qdrant-pdf-rag-{self.state.sha}.tar"

    def base_identity(self) -> str:
        if self._base_identity is None:
            self._base_identity = bundle_identity(self.base_bundle)
        return self._base_identity

    def _save(self) -> None:
        save_state(self.state_path, self.state)

    # --- the inputs a recorded step counts for ---------------------------------------------

    def inputs(self, step: str) -> dict[str, str]:
        """The digests of what `step` depends on, as this command line, this environment and the
        workspaces show it now. Compared with the ones recorded when the step started (_counts).
        No digest holds the remote (it may carry a token), a key, or any assignment of a settings
        file but the TARGET_KEYS.

        release / bundle: the tag, the base bundle's identity and, after pack, the commit and the
        identity of out/SHA256SUMS. tarball (verify): the checksum assemble wrote beside it.
        workspace: the bootstrap directory and the workspace in it. target (the rehearsal): the
        five typed target values and the installed workspace. settings (rehearse-check, until the
        rehearsal pipeline is recorded: nothing runs in that workspace afterwards): the TARGET_KEYS
        of both workspaces' airgap.env and of the environment, and both MANIFESTs; "" when they
        cannot be read statically, which never equals a record. Not the login: the typed context
        and the stage guard cover it, and the promotion runs in another one.
        """
        args = self.args
        request_file, sums = self.work_dir / "request.txt", self.work_dir / "out" / "SHA256SUMS"
        if step == "pack":
            return {"release": _digest(args.tag, self.base_identity())}
        request = _read_kv(request_file) if request_file.is_file() else {}
        parts = {"bundle": _digest(args.tag, self.base_identity(), request.get("sha", ""), _file_digest(sums))}
        if step == "verify":
            sidecar = Path(str(self.tarball()) + ".sha256")
            parts["tarball"] = _digest(sidecar.read_text(encoding="utf-8") if sidecar.is_file() else "absent")
        if step in ("assemble", "verify"):
            return parts
        bootstrap = "rehearsal-bootstrap" if step in REHEARSAL else "promote-bootstrap"
        parts["workspace"] = _digest(str(self.dirs[bootstrap]), str(self.workspace(bootstrap)))
        if step in ("rehearse-check", "rehearsal-pipeline"):
            parts["target"] = _digest(args.rehearsal_namespace, args.prod_namespace, args.rehearsal_registry,
                                      args.prod_registry, args.kube_context, str(self.repo_root))
            if step == "rehearse-check" and not self.state.done("rehearsal-pipeline"):
                parts["settings"] = self._rehearsal_settings()
        return parts

    def _rehearsal_settings(self) -> str:
        workspace = self.workspace("rehearsal-bootstrap")
        files = [target_settings(root / "airgap.env") for root in (workspace, self.repo_root)]
        if None in files or self.env.get("AIRGAP_ENV"):  # another settings file would be resolved
            return ""
        exported = [f"{key}={self.env[key]}" for key in TARGET_KEYS if key in self.env]
        manifests = [_file_digest(root / "dist" / "MANIFEST.txt") for root in (workspace, self.repo_root)]
        return _digest(json.dumps([files, exported, manifests]))

    def _counts(self, step: str) -> bool:
        recorded = self.state.inputs.get(step, {})
        return all(value and recorded.get(name) == value for name, value in self.inputs(step).items())

    def _forget(self, steps: Sequence[str]) -> None:
        for step in steps:
            self.state.steps.pop(step, None)
            self.state.inputs.pop(step, None)

    def _reconcile(self) -> None:
        """A recorded step counts only for the inputs it was done with. The first recorded step
        whose inputs changed, and every step after it, is no longer done: a step that only reads
        runs again; a recorded step that wrote is refused, because it completed for the old inputs
        and is neither assumed for the new ones nor repeated. What is left of a failed or
        interrupted step, and of verify, for other inputs is dropped, so no gate row rests on it."""
        state = self.state
        for index, step in enumerate(ORDERED):
            if not state.done(step):
                break
            if self._counts(step):
                continue
            wrote = [step] if step not in READ_ONLY else [name for name in ORDERED[index + 1:] if state.done(name)]
            if wrote:
                raise DriverRefusal(REFUSE_INPUTS.format(step=wrote[0]))
            self._forget(ORDERED[index:])
            break
        self._forget([step for step in state.steps if not self._counts(step)])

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
        # The tarball's own bytes are verify's to judge, before any bundle code, in every run.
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
        """The record the promotion deploy wrote names this bundle and this workspace."""
        workspace = self.workspace("promote-bootstrap")
        marker = workspace / PROMOTION_MARKER
        if marker.is_symlink() or not marker.is_file():
            return False
        written = marker.read_text(encoding="utf-8").splitlines()
        return all(line.format(identity=self.state.release_identity, workspace=os.path.realpath(workspace))
                   in written for line in MARKER_LINES)

    def _check_promotion(self) -> None:
        """Before a promotion starts anything, verify included: what can be known of it without it.

        Where it goes. NAMESPACE and INTERNAL_REGISTRY as the stage will resolve them (common.sh: a
        non-empty value exported in this shell, else the workspace's settings file) are exactly the
        typed production values; one that is not set is not defaulted. A file the stage would
        read otherwise than its text shows, and another file chosen with AIRGAP_ENV, are refused
        as unreadable. The cluster is not compared: no production context is typed, so the live
        login stays the person's.

        What it leaves. The bundle's own stage writes the promotion record in the form the
        postcondition reads (MARKER_LINES), and no directory sits where the record goes (the
        stage would only warn). That the record was written, with this identity and this
        workspace, and the pipeline's closing line are known only after the deploy and stay there.
        """
        workspace = self.workspace("promote-bootstrap")
        elsewhere = bool(self.env.get("AIRGAP_ENV"))
        for key, option in PROMOTE_TARGET:
            value = self.env.get(key) or (None if elsewhere else plain_setting(workspace / "airgap.env", key))
            if value is None or value != getattr(self.args, option[2:].replace("-", "_")):
                raise DriverRefusal(REFUSE_PROMOTE_TARGET)
        try:
            stage = (workspace / STAGE_SOURCE).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            stage = ""
        if RECORD_FORM not in stage or PROMOTION_MARKER not in stage or (workspace / PROMOTION_MARKER).is_dir():
            raise DriverRefusal(REFUSE_PROMOTE_RECORD)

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
        if name in ORDERED:
            self._forget(ORDERED[ORDERED.index(name) + 1:])  # nothing recorded after a step that runs again
        self.state.steps[name] = {"status": "started"}
        self.state.inputs[name] = self.inputs(name)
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
        except _Unconfirmed:
            self.state.steps[name] = {"status": "unconfirmed"}
            self._save()
            raise DriverRefusal(PROMOTE_UNCONFIRMED) from None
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
            state.base_identity = self.base_identity()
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
        args = self.args
        ready = READY_TARGET.format(namespace=args.rehearsal_namespace, registry=args.rehearsal_registry,
                                    context=args.kube_context)

        def post(kept: list[str]) -> dict[str, str]:
            if len(kept) != 1 or not kept[0].startswith(ready):  # READY, and for the typed target
                raise _Unmet
            return {}

        workspace = self.workspace("rehearsal-bootstrap")
        return self._step("rehearse-check", [
            "sh", self.release_sh, "rehearse-check", "--rehearsal-workspace", str(workspace),
            "--rehearsal-namespace", args.rehearsal_namespace, "--prod-namespace", args.prod_namespace,
            "--rehearsal-registry", args.rehearsal_registry, "--prod-registry", args.prod_registry,
            "--kube-context", args.kube_context,
            "--candidate-manifest", str(workspace / "dist" / "MANIFEST.txt"),
            "--installed-manifest", str(self.repo_root / "dist" / "MANIFEST.txt"),
        ], cwd=None, keep=lambda line: line.startswith(REHEARSE_READY), post=post)

    def _pipeline(self, name: str, bootstrap: str, declared: Mapping[str, str]) -> int:
        args = self.args
        closing = (PIPELINE_LIVE, PIPELINE_LIVE_NO_INGEST, PIPELINE_DRYRUN)
        rehearsed = STAGE_TARGET.format(namespace=args.rehearsal_namespace, registry=args.rehearsal_registry,
                                        context=args.kube_context, prod_namespace=args.prod_namespace)

        def post(kept: list[str]) -> dict[str, str]:
            closed = [line for line in kept if line in closing]
            stages = [line for line in kept if line not in closing]
            if PIPELINE_DRYRUN in closed:
                raise _Unmet  # a dry run deployed nothing
            # A promotion that exited 0 otherwise may have deployed. What only the deploy shows (its
            # record, its closing line) is then missing after it: never a reason to deploy again.
            if name == "promote-pipeline" and (not closed or not self._promotion_holds()):
                raise _Unconfirmed
            if not closed:
                raise _Unmet
            # Every writing stage of a rehearsal states the target it resolved: the typed one.
            if name == "rehearsal-pipeline" and (not stages or any(line != rehearsed for line in stages)):
                raise _Unmet
            return {"ingest": "ran" if closed[-1] == PIPELINE_LIVE else "not-run"}

        return self._step(name, ["sh", "scripts/tools/run-task.sh", "airgap:pipeline"],
                          cwd=self.workspace(bootstrap), post=post, env={**self.env, **declared},
                          keep=lambda line: line in closing or line.startswith(STAGE_REHEARSAL))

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
        if state.base_identity and state.base_identity != self.base_identity():
            raise DriverRefusal(REFUSE_BASE)
        self._recheck()
        self._check_dirs()
        if state.status("promote-pipeline") == "unconfirmed":
            raise DriverRefusal(PROMOTE_UNCONFIRMED)  # recorded as made: a person's, whatever this run asks
        self._reconcile()
        if self.args.promote and not all(state.done(step) for step in BEFORE_PROMOTION):
            raise DriverRefusal(REFUSE_EARLY_PROMOTE)
        if self.args.promote and state.done("promote-pipeline") and self.args.promote != state.release_identity:
            raise DriverRefusal(REFUSE_PROMOTED_IDENTITY)
        if self.args.promote and not state.done("promote-pipeline"):
            self._check_promotion()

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
        elif state.status("promote-pipeline") == "unconfirmed":
            cells["promotion-identity"] = (NOT_RUN, NOTE_UNCONFIRMED)
        return [(row.check, row.required, *cells.get(row.key, (NOT_RUN, ""))) for row in GATE_ROWS]

    def print_gate_table(self) -> None:
        state = self.state
        print(f"GATE TABLE {state.tag} sha={state.sha or 'unknown'} "
              f"release_identity={state.release_identity or 'unknown'} ({TABLE_SOURCE})")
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
    except KeyboardInterrupt:
        print(INTERRUPTED, file=sys.stderr)
        return 130
    except DriverRefusal as refusal:
        print(str(refusal), file=sys.stderr)
        return 1
    except BrokenPipeError:
        # The reader is gone: send what is still buffered nowhere, so the interpreter's exit says nothing more.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        print(REFUSE_OUTPUT, file=sys.stderr)
        return 1
    except (OSError, ValueError, tarfile.TarError):
        print(REFUSE_PATH, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
