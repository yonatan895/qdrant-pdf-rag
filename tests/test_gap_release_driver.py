"""Gap release driver (scripts/gap/release_driver.py, docs/runbooks/gap-release.md).

Step order, the two stops, resume, the state-file cases, the inputs a recorded step counts for,
where a promotion may go, pass-through of each step's own refusal and the gate table. Pack, assemble, verify, bootstrap and rehearse-check are the real ones on a
throwaway fork and base bundle; the pipeline of a bootstrapped workspace is a stand-in stage that
runs the real checkout guard and gap stage guard of common.sh against a fake kubectl.
"""
from __future__ import annotations

import fcntl
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import pytest
from scripts.gap import release_driver as rd

from tests.helpers_airgap import GAP_TOOLS, REPO, write_signed_manifest
from tests.test_gap_release import (  # noqa: F401 — `keypairs` is a fixture
    _FAKE_KUBECTL,
    CTX,
    LIVE_NS,
    LIVE_REG,
    REH_NS,
    REH_REG,
    _build_fixture,
    _git,
    _installed_release,
    _sign_external_vault_style,
    _tag_src_change,
    keypairs,
)

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

TAG = "gap-release-1"

# The bundle's Task entry and pipeline, reduced to what a writing stage does first (the checkout
# guard, then the gap stage guard) and last (the promotion record, then the closing line).
_RUN_TASK = """#!/bin/sh
[ "${1:-}" = airgap:pipeline ] || { echo "unexpected task: ${1:-}" >&2; exit 64; }
exec sh scripts/airgap/stage.sh
"""
_STAGE = f"""#!/bin/sh
. "$(dirname -- "$0")/common.sh"
MANIFEST=$(find_manifest)
check_checkout_sha
check_gap_release_stage "$MANIFEST"
printf '%s|%s|%s|%s\\n' "$REPO_ROOT" "${{GAP_PROMOTE_IDENTITY:-}}" \\
    "${{GAP_REHEARSAL_INSTALLED_WORKSPACE:-}}" "${{GAP_REHEARSAL_KUBE_CONTEXT:-}}" >> "$FAKE_STAGE_LOG"
if [ -n "${{FAKE_STAGE_EXIT:-}}" ]; then echo "FAIL: the stage refused" >&2; exit "$FAKE_STAGE_EXIT"; fi
if [ -n "${{FAKE_STAGE_HOLD:-}}" ]; then : > "$FAKE_STAGE_HOLD"; sleep 120; fi
record_gap_promotion
if [ "$AIRGAP_DRYRUN" = 1 ]; then
    echo "   {rd.PIPELINE_DRYRUN}"
elif [ -n "${{FAKE_STAGE_NO_INGEST:-}}" ]; then
    echo "   {rd.PIPELINE_LIVE_NO_INGEST}"
else
    echo "   {rd.PIPELINE_LIVE}"
fi
"""

# A step that exits 0 and prints what it is told, for the postcondition cases: FAKE_STEP is
# "<script name>:<first argument>". Every other command runs under the real sh.
_STAND_IN_SH = """#!/bin/sh
if [ -n "${FAKE_STEP:-}" ] && [ "${1##*/}:${2:-}" = "$FAKE_STEP" ]; then
    [ -z "${FAKE_STEP_OUT:-}" ] || printf '%s\\n' "$FAKE_STEP_OUT"
    exit 0
fi
exec /bin/sh "$@"
"""
OTHER_NS = "mfr-other"


def _bundle_tree() -> dict[str, bytes]:
    files = {f"scripts/gap/{name}": (REPO / "scripts/gap" / name).read_bytes() for name in GAP_TOOLS}
    for rel in ("scripts/airgap/common.sh", "scripts/airgap/image_manifest.py"):
        files[rel] = (REPO / rel).read_bytes()
    files["scripts/tools/run-task.sh"] = _RUN_TASK.encode()
    files["scripts/airgap/stage.sh"] = _STAGE.encode()
    return files


class World:
    """A fork with a tagged gap release, its base bundle, the installed release that holds the
    driver, a fake cluster, and empty directories for the two workspaces."""

    def __init__(self, root: Path, keys: dict[str, Path], *, factory_images: bool = False) -> None:
        self.root, self.keys, self.tag = root, keys, TAG
        self.fx = _build_fixture(root, keys, base_files=_bundle_tree(), factory_images=factory_images)
        self.remote, self.base = Path(self.fx["remote"]), Path(self.fx["base_tar"])
        self.sha = str(self.fx["merge_sha"])
        self.installed = _installed_release(root / "installed", keys["up_priv"],
                                            extra=("scripts/gap/release_driver.py",))
        self.work = root / "work" / TAG
        self.rehearsal_dir, self.promote_dir = root / "rehearsal", root / "promote"
        self.rehearsal_ws = self.rehearsal_dir / "qdrant-pdf-rag"
        self.promote_ws = self.promote_dir / "qdrant-pdf-rag"
        (root / "bin").mkdir()
        self.kubectl = root / "bin" / "kubectl"
        self.kubectl.write_text(_FAKE_KUBECTL, encoding="utf-8")
        self.kubectl.chmod(0o755)
        (root / "context").write_text(CTX + "\n", encoding="utf-8")
        self.cluster = root / "cluster"
        self.cluster.mkdir()
        self.session = root / "session"
        self.session.mkdir()
        self.stage_log, self.kube_log = root / "stage.log", root / "kubectl.log"
        self.settings(self.installed, LIVE_NS, LIVE_REG)
        self.env = {
            "PATH": f"{root / 'bin'}:{os.environ['PATH']}", "HOME": str(root), "TMPDIR": str(root),
            "SNEAKERNET_TRUSTED_PUB": str(keys["up_pub"]), "SNEAKERNET_GAP_TRUSTED_PUB": str(keys["gap_pub"]),
            "MFR_SESSION_DIR": str(self.session), "FAKE_KUBE_CTX": str(root / "context"),
            "FAKE_KUBE_DIR": str(self.cluster), "FAKE_KUBE_LOG": str(self.kube_log),
            "FAKE_STAGE_LOG": str(self.stage_log),
        }

    def settings(self, workspace: Path, namespace: str, registry: str) -> None:
        """What a person puts in a workspace's untracked airgap.env."""
        (workspace / "airgap.env").write_text(
            f"NAMESPACE='{namespace}'\nINTERNAL_REGISTRY='{registry}'\nKC='{self.kubectl}'\n", encoding="utf-8")

    def _proc(self, cmd: list[str], env: dict[str, str] | None, cwd: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(cmd, env={**self.env, **(env or {})}, cwd=cwd, capture_output=True, text=True,
                              check=False, timeout=600)

    def command(self, *extra: str, **over: str) -> list[str]:
        flags = {
            "tag": self.tag, "remote": str(self.remote), "base-bundle": str(self.base), "work-dir": str(self.work),
            "rehearsal-dir": str(self.rehearsal_dir), "promote-dir": str(self.promote_dir),
            "rehearsal-namespace": REH_NS, "prod-namespace": LIVE_NS, "rehearsal-registry": REH_REG,
            "prod-registry": LIVE_REG, "kube-context": CTX,
        }
        flags.update({key.replace("_", "-"): value for key, value in over.items()})
        argv = [arg for key, value in flags.items() for arg in (f"--{key}", value)]
        return [sys.executable, "-I", str(self.installed / "scripts/gap/release_driver.py"), *argv, *extra]

    def drive(self, *extra: str, env: dict[str, str] | None = None, **over: str) -> subprocess.CompletedProcess[str]:
        return self._proc(self.command(*extra, **over), env, self.root)

    def stand_in(self, step: str, out: str) -> dict[str, str]:
        """The environment in which `step` ("<script name>:<first argument>") exits 0 printing `out`."""
        stand_in = self.root / "bin" / "sh"
        stand_in.write_text(_STAND_IN_SH, encoding="utf-8")
        stand_in.chmod(0o755)
        return {"FAKE_STEP": step, "FAKE_STEP_OUT": out}

    def rehearse_check(self, namespace: str = REH_NS) -> subprocess.CompletedProcess[str]:
        """rehearse-check by hand, as step 7 writes it."""
        return self.release_sh(
            "rehearse-check", "--rehearsal-workspace", str(self.rehearsal_ws), "--rehearsal-namespace", namespace,
            "--prod-namespace", LIVE_NS, "--rehearsal-registry", REH_REG, "--prod-registry", LIVE_REG,
            "--kube-context", CTX, "--candidate-manifest", str(self.rehearsal_ws / "dist/MANIFEST.txt"),
            "--installed-manifest", str(self.installed / "dist/MANIFEST.txt"))

    def in_use(self, namespace: str) -> Path:
        objects = self.cluster / f"{namespace}.json"
        objects.write_text('{"items": [{"metadata": {"name": "rag-agent"}}]}', encoding="utf-8")
        return objects

    def release_sh(self, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        """A step run by hand, as the runbook writes it."""
        return self._proc(["sh", str(self.installed / "scripts/gap/release.sh"), *args], env, self.installed)

    def sign(self) -> None:
        """The person's part of the signature stop: sign outside, copy the signature in."""
        _sign_external_vault_style(self.work / "out" / "SHA256SUMS", self.keys["gap_priv"],
                                   self.work / rd.SIGNATURE_NAME)

    def to_signature_stop(self) -> str:
        first = self.drive()
        assert _last(first) == rd.STOP_SIGNATURE, first.stdout + first.stderr
        return self.identity()

    def to_promote_stop(self) -> str:
        identity = self.to_signature_stop()
        self.sign()
        assert self.drive().returncode == 1  # the rehearsal workspace still has the example settings
        self.settings(self.rehearsal_ws, REH_NS, REH_REG)
        rehearsed = self.drive()
        assert _last(rehearsed) == rd.STOP_PROMOTE, rehearsed.stdout + rehearsed.stderr
        self.settings(self.promote_ws, LIVE_NS, LIVE_REG)
        return identity

    def identity(self) -> str:
        return rd._read_kv(self.work / "request.txt")["release_identity"]

    def state_path(self) -> Path:
        return self.work / rd.STATE_NAME

    def state(self) -> rd.State:
        state = rd.load_state(self.state_path())
        assert state is not None
        return state

    def statuses(self) -> dict[str, str]:
        return {name: record["status"] for name, record in self.state().steps.items()}

    def stage_runs(self) -> list[str]:
        return self.stage_log.read_text(encoding="utf-8").splitlines() if self.stage_log.exists() else []

    def listings(self) -> int:
        return len(self.kube_log.read_text(encoding="utf-8").splitlines()) if self.kube_log.exists() else 0


@pytest.fixture
def world(tmp_path: Path, keypairs: dict[str, Path]) -> World:  # noqa: F811
    return World(tmp_path, keypairs)


def _last(proc: subprocess.CompletedProcess[str]) -> str:
    lines = proc.stdout.strip().splitlines()
    return lines[-1] if lines else ""


def _table(proc: subprocess.CompletedProcess[str]) -> dict[str, tuple[str, str]]:
    """The last gate table a run printed: check -> (status, evidence)."""
    lines = proc.stdout.splitlines()
    start = max(i for i, line in enumerate(lines) if line.startswith("GATE TABLE "))
    assert lines[start].endswith(" (rows from the driver's own progress record)")
    assert lines[start + 1:start + 3] == ["| Check | Required | Status | Evidence / reason |", "|---|---|---|---|"]
    rows: dict[str, tuple[str, str]] = {}
    for line in lines[start + 3:]:
        if not line.startswith("| "):
            break
        check, _required, status, evidence = (cell.strip() for cell in line.strip("|").split(" | "))
        rows[check] = (status, evidence)
    return rows


def _statuses(proc: subprocess.CompletedProcess[str]) -> dict[str, str]:
    by_key = {row.check: row.key for row in rd.GATE_ROWS}
    return {by_key[check]: status for check, (status, _evidence) in _table(proc).items()}


def _refused(proc: subprocess.CompletedProcess[str], line: str) -> None:
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert proc.stderr == line + "\n"
    assert "==> gap release step" not in proc.stdout


def test_one_command_runs_the_release_and_stops_only_for_the_signature_and_the_promotion(world: World):
    first = world.drive()
    assert first.returncode == 0, first.stdout + first.stderr
    assert _last(first) == rd.STOP_SIGNATURE
    identity = world.identity()
    assert f"PACKED {world.sha} {identity}" in first.stdout
    assert world.statuses() == {"pack": "done"}
    assert set(_statuses(first).values()) == {rd.NOT_RUN}

    assert first.stdout.count(f"release_identity: {identity}") == 1
    # Still no signature: the identity is printed again and pack is not repeated.
    packed_at = (world.work / "request.txt").stat().st_mtime_ns
    again = world.drive()
    assert (again.returncode, _last(again)) == (0, rd.STOP_SIGNATURE)
    assert again.stdout.count(f"release_identity: {identity}") == 1 and "PACKED" not in again.stdout
    assert (world.work / "request.txt").stat().st_mtime_ns == packed_at

    # Signed: assemble, verify and the rehearsal bootstrap run; rehearse-check then refuses the
    # workspace's example settings with its own message, and nothing reached the cluster stage.
    world.sign()
    unset = world.drive()
    assert unset.returncode == 1 and "rehearsal refused" in unset.stderr
    assert world.statuses() == {"pack": "done", "assemble": "done", "verify": "done",
                                "rehearsal-bootstrap": "done", "rehearse-check": "failed"}
    assert world.stage_runs() == []

    world.settings(world.rehearsal_ws, REH_NS, REH_REG)
    rehearsed = world.drive()
    assert (rehearsed.returncode, _last(rehearsed)) == (0, rd.STOP_PROMOTE), rehearsed.stdout + rehearsed.stderr
    # Completed steps were not repeated; verify ran again before bundle code did.
    assert "ASSEMBLED" not in rehearsed.stdout and "PACKED" not in rehearsed.stdout
    assert rehearsed.stdout.count(rd.BOOTSTRAP_DONE) == 1  # the promotion workspace only
    assert rehearsed.stdout.splitlines()[0] == "==> gap release step: verify"
    # The stage saw the rehearsal declared against the installed release and the typed context.
    assert world.stage_runs() == [f"{world.rehearsal_ws}||{world.installed}|{CTX}"]
    assert _statuses(rehearsed) == {
        **dict.fromkeys((row.key for row in rd.GATE_ROWS), rd.NOT_RUN),
        "verify": rd.PASS, "rehearsal-bootstrap": rd.PASS, "gateway-probe": rd.PASS,
    }
    assert not (world.promote_ws / rd.PROMOTION_MARKER).exists()

    # No flag, no promotion, however often the command is rerun; nothing runs at all. The
    # rehearsal workspace may be removed once the rehearsal is over.
    shutil.rmtree(world.rehearsal_dir)
    idle = world.drive()
    assert (idle.returncode, _last(idle)) == (0, rd.STOP_PROMOTE)
    assert "==> gap release step" not in idle.stdout and len(world.stage_runs()) == 1

    # The promotion stage refuses an identity that is not the bundle's, in its own words.
    world.settings(world.promote_ws, LIVE_NS, LIVE_REG)
    wrong = world.drive("--promote", "0" * 64)
    assert wrong.returncode == 1
    assert "GAP_PROMOTE_IDENTITY is not this bundle's release identity" in wrong.stderr
    assert world.statuses()["promote-pipeline"] == "failed"
    assert not (world.promote_ws / rd.PROMOTION_MARKER).exists()

    promoted = world.drive("--promote", identity)
    assert promoted.returncode == 0, promoted.stdout + promoted.stderr
    assert _last(promoted) == f"PROMOTED {world.sha} {identity}"
    assert world.stage_runs()[-1] == f"{world.promote_ws}|{identity}||"
    assert f"release_identity: {identity}" in (world.promote_ws / rd.PROMOTION_MARKER).read_text().splitlines()
    assert _statuses(promoted)["promotion-identity"] == rd.PASS

    runs = len(world.stage_runs())
    done = world.drive()
    assert (done.returncode, _last(done)) == (0, f"PROMOTED {world.sha} {identity}")
    assert "==> gap release step" not in done.stdout and len(world.stage_runs()) == runs

    # Neither the state file nor the table holds the remote or the deploy target.
    state_text = world.state_path().read_text(encoding="utf-8")
    table_text = "\n".join(line for line in promoted.stdout.splitlines() if line.startswith(("| ", "GATE TABLE")))
    for private in (str(world.remote), REH_NS, LIVE_NS, REH_REG, LIVE_REG, CTX):
        assert private not in state_text and private not in table_text


def test_promotion_needs_the_typed_identity_on_this_invocation_and_a_finished_rehearsal(world: World):
    identity = world.to_signature_stop()
    before = world.state_path().read_bytes()
    _refused(world.drive("--promote", identity), rd.REFUSE_EARLY_PROMOTE)
    world.sign()
    _refused(world.drive("--promote", identity), rd.REFUSE_EARLY_PROMOTE)
    assert world.state_path().read_bytes() == before and not world.rehearsal_dir.exists()

    assert world.drive().returncode == 1
    world.settings(world.rehearsal_ws, REH_NS, REH_REG)
    assert _last(world.drive()) == rd.STOP_PROMOTE
    world.settings(world.promote_ws, LIVE_NS, LIVE_REG)

    # A promotion that failed is not taken up again by a rerun without the flag.
    failed = world.drive("--promote", identity, env={"FAKE_STAGE_EXIT": "9"})
    assert failed.returncode == 9 and failed.stderr == "FAIL: the stage refused\n"
    assert world.statuses()["promote-pipeline"] == "failed"
    runs = len(world.stage_runs())
    idle = world.drive()
    assert (idle.returncode, _last(idle)) == (0, rd.STOP_PROMOTE) and len(world.stage_runs()) == runs

    # Nor is one that crashed after it started.
    state = world.state()
    state.steps["promote-pipeline"] = {"status": "started"}
    rd.save_state(world.state_path(), state)
    idle = world.drive()
    assert (idle.returncode, _last(idle)) == (0, rd.STOP_PROMOTE) and len(world.stage_runs()) == runs
    assert "==> gap release step" not in idle.stdout

    # The bundle is verified again before a promotion runs its code: a tarball that changed
    # since the rehearsal stops there, with verify's own refusal.
    tarball = world.work / f"qdrant-pdf-rag-{world.sha}.tar"
    signed_bytes = tarball.read_bytes()
    with tarfile.open(tarball, "r:") as archive:
        members = [(member, archive.extractfile(member).read()) for member in archive.getmembers()]
    with tarfile.open(tarball, "w:") as archive:
        for member, data in members:
            if member.name == "PACKING_RECORD.txt":
                data += b"changed after the rehearsal\n"
                member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    swapped = world.drive("--promote", identity)
    assert swapped.returncode == 1 and swapped.stderr.startswith("STOP: "), swapped.stderr
    assert world.statuses()["verify"] == "failed" and len(world.stage_runs()) == runs
    tarball.write_bytes(signed_bytes)

    # A rehearsal declared in the shell together with the promotion is the stage's to refuse.
    both = world.drive("--promote", identity, env={"GAP_REHEARSAL_KUBE_CONTEXT": CTX})
    assert both.returncode == 1 and "declares both a rehearsal and a promotion" in both.stderr

    promoted = world.drive("--promote", identity)
    assert _last(promoted) == f"PROMOTED {world.sha} {identity}", promoted.stdout + promoted.stderr


def test_a_state_file_from_another_release_or_edited_by_hand_is_refused_before_any_step(world: World):
    world.to_signature_stop()
    good = world.state_path().read_bytes()
    packed_at = (world.work / "request.txt").stat().st_mtime_ns

    # Another tag in this release workspace.
    _refused(world.drive(tag="gap-release-2"), rd.REFUSE_TAG)

    # Another base release: a bundle with a different checksum list.
    other_base = world.root / "other-base"
    shutil.copytree(Path(world.fx["base_dir"]), other_base)
    with (other_base / "SHA256SUMS").open("a", encoding="utf-8") as handle:
        handle.write("0" * 64 + "  extra-member\n")
    _refused(world.drive(base_bundle=str(other_base)), rd.REFUSE_BASE)

    # Edited by hand to a later step: the checksum no longer matches.
    edited = json.loads(good)
    edited["steps"]["assemble"] = {"status": "done"}
    world.state_path().write_text(json.dumps(edited), encoding="utf-8")
    _refused(world.drive(), rd.REFUSE_STATE)

    # Edited with a recomputed checksum: the step it claims left nothing in the workspace.
    world.state_path().write_bytes(good)
    forged = world.state()
    forged.steps["assemble"] = {"status": "done"}
    rd.save_state(world.state_path(), forged)
    _refused(world.drive(), rd.REFUSE_STALE.format(step="assemble"))

    # A later step recorded past one that never completed is not a state the driver writes.
    forged = rd.State(tag=TAG, steps={"rehearsal-pipeline": {"status": "done"}})
    rd.save_state(world.state_path(), forged)
    _refused(world.drive(), rd.REFUSE_STATE)

    # A torn or foreign file.
    world.state_path().write_bytes(good[: len(good) // 2])
    _refused(world.drive(), rd.REFUSE_STATE)

    # Stale: the workspace no longer holds what the recorded pack left.
    world.state_path().write_bytes(good)
    sums = world.work / "out" / "SHA256SUMS"
    kept = sums.read_bytes()
    sums.write_bytes(kept + b"\n")
    _refused(world.drive(), rd.REFUSE_STALE.format(step="pack"))
    sums.write_bytes(kept)

    # None of the refusals ran a step or rewrote the state; the good state resumes.
    assert world.state_path().read_bytes() == good
    assert (world.work / "request.txt").stat().st_mtime_ns == packed_at
    # A temporary file left by an interrupted state write is not read.
    (world.work / (rd.STATE_NAME + ".tmp.1")).write_text("{", encoding="utf-8")
    assert _last(world.drive()) == rd.STOP_SIGNATURE


def test_a_step_that_crashed_is_run_again_and_a_completed_one_is_not(world: World):
    identity = world.to_signature_stop()

    # Pack crashed: recorded as started, half its members missing. The rerun packs to the same identity.
    state = world.state()
    state.steps["pack"] = {"status": "started"}
    rd.save_state(world.state_path(), state)
    for member in ("MANIFEST.txt", "SHA256SUMS"):
        (world.work / "out" / member).unlink()
    repacked = world.drive()
    assert _last(repacked) == rd.STOP_SIGNATURE and f"PACKED {world.sha} {identity}" in repacked.stdout
    assert world.statuses() == {"pack": "done"}

    world.sign()
    assert world.drive().returncode == 1
    world.settings(world.rehearsal_ws, REH_NS, REH_REG)

    # The rehearsal pipeline fails with its own exit code, then crashes; each rerun runs the
    # pipeline again and never the completed steps before it (rehearse-check would now find the
    # namespace in use).
    failed = world.drive(env={"FAKE_STAGE_EXIT": "7"})
    assert failed.returncode == 7 and failed.stderr == "FAIL: the stage refused\n"
    assert world.statuses()["rehearse-check"] == "done" and world.statuses()["rehearsal-pipeline"] == "failed"
    assert _statuses(failed)["full-pipeline"] == rd.FAIL and _statuses(failed)["gateway-probe"] == rd.NOT_RUN
    listings = world.listings()
    (world.cluster / f"{REH_NS}.json").write_text('{"items": [{"metadata": {"name": "rag-agent"}}]}')
    state = world.state()
    state.steps["rehearsal-pipeline"] = {"status": "started"}
    rd.save_state(world.state_path(), state)
    resumed = world.drive()
    assert _last(resumed) == rd.STOP_PROMOTE, resumed.stdout + resumed.stderr
    assert len(world.stage_runs()) == 2 and world.listings() == listings
    assert "REHEARSE READY" not in resumed.stdout and rd.BOOTSTRAP_DONE in resumed.stdout

    # A bootstrap that crashed after it began is run again in the directory it recorded. What
    # the crash left is bootstrap's to judge: its refusal is the same by hand and driven.
    state = world.state()
    state.steps["promote-bootstrap"] = {"status": "started"}
    rd.save_state(world.state_path(), state)
    (world.promote_ws / "dist" / "MANIFEST.txt").unlink()
    staging = world.promote_ws / "dist" / ".bootstrap-staging"
    staging.mkdir()
    by_hand = world._proc(["sh", "bootstrap.sh"], None, world.promote_dir)
    driven = world.drive()
    assert (driven.returncode, driven.stderr) == (by_hand.returncode, by_hand.stderr)
    assert driven.returncode == 1 and "interrupted bootstrap staging found" in driven.stderr
    assert world.statuses()["promote-bootstrap"] == "failed"
    staging.rmdir()
    again = world.drive()
    assert _last(again) == rd.STOP_PROMOTE, again.stdout + again.stderr
    assert world.statuses()["promote-bootstrap"] == "done" and len(world.stage_runs()) == 2


def test_pack_assemble_and_verify_refusals_reach_the_operator_unchanged(world: World):
    pack_args = ("pack", "--tag", TAG, "--remote", str(world.remote), "--base-bundle", str(world.base),
                 "--work-dir", str(world.work))
    # Pack in a session that holds a cluster login: the runbook forbids it, and pack says so.
    (world.session / "private").mkdir()
    (world.session / "private" / "kubeconfig").write_text("apiVersion: v1\n", encoding="utf-8")
    by_hand, driven = world.release_sh(*pack_args), world.drive()
    assert (driven.returncode, driven.stderr) == (by_hand.returncode, by_hand.stderr)
    assert driven.returncode == 1 and "cluster session kubeconfig is present" in driven.stderr
    assert world.statuses() == {"pack": "failed"} and not (world.work / "out").exists()
    assert rd.STOP_SIGNATURE not in driven.stdout
    (world.session / "private" / "kubeconfig").unlink()
    identity = world.to_signature_stop()

    # Assemble with a signature the gap anchor does not verify.
    signature = world.work / rd.SIGNATURE_NAME
    signature.write_bytes(b"not a signature")
    by_hand = world.release_sh("assemble", "--work-dir", str(world.work), "--signature", str(signature))
    driven = world.drive()
    assert (driven.returncode, driven.stderr) == (by_hand.returncode, by_hand.stderr)
    assert driven.returncode == 1 and driven.stderr.startswith("STOP: ")
    assert world.statuses() == {"pack": "done", "assemble": "failed"}
    assert not (world.work / "signed.sha256").exists()
    signature.unlink()

    # Verify after the tag moved on the remote.
    world.sign()
    _git(world.remote, "tag", "-f", "-a", TAG, "-m", "Gap release 1\n\nGap-Release: GL#42", str(world.fx["base_sha"]))
    driven = world.drive()
    by_hand = world.release_sh("verify", "--bundle", str(world.work / f"qdrant-pdf-rag-{world.sha}.tar"),
                               "--base-bundle", str(world.base), "--remote", str(world.remote))
    assert (driven.returncode, driven.stderr) == (by_hand.returncode, by_hand.stderr)
    assert driven.returncode == 1 and driven.stderr.startswith("STOP: ")
    assert world.statuses() == {"pack": "done", "assemble": "done", "verify": "failed"}
    assert _statuses(driven)["verify"] == rd.FAIL
    assert not world.rehearsal_dir.exists()  # no bundle code ran after a failed verify

    _git(world.remote, "tag", "-f", "-a", TAG, "-m", "Gap release 1\n\nGap-Release: GL#42", world.sha)
    resumed = world.drive()
    assert "==> gap release step: verify" in resumed.stdout and world.statuses()["verify"] == "done"
    assert _table(resumed)[next(row.check for row in rd.GATE_ROWS if row.key == "verify")] == (
        rd.PASS, f"VERIFIED {world.sha} {identity}")


def test_rehearsal_refusals_reach_the_operator_unchanged_and_a_dry_run_is_not_a_rehearsal(world: World):
    world.to_signature_stop()
    world.sign()
    assert world.drive().returncode == 1
    world.settings(world.rehearsal_ws, REH_NS, REH_REG)

    # rehearse-check on a namespace that is in use.
    in_use = world.cluster / f"{REH_NS}.json"
    in_use.write_text('{"items": [{"metadata": {"name": "rag-agent"}}]}', encoding="utf-8")
    by_hand = world.release_sh(
        "rehearse-check", "--rehearsal-workspace", str(world.rehearsal_ws), "--rehearsal-namespace", REH_NS,
        "--prod-namespace", LIVE_NS, "--rehearsal-registry", REH_REG, "--prod-registry", LIVE_REG,
        "--kube-context", CTX, "--candidate-manifest", str(world.rehearsal_ws / "dist/MANIFEST.txt"),
        "--installed-manifest", str(world.installed / "dist/MANIFEST.txt"))
    driven = world.drive()
    assert (driven.returncode, driven.stderr) == (by_hand.returncode, by_hand.stderr)
    assert driven.returncode == 1 and "is not empty" in driven.stderr and world.stage_runs() == []
    in_use.unlink()

    # A typed context that is not the session's: rehearse-check refuses before any stage.
    other = world.drive(kube_context="another/context")
    assert other.returncode == 1 and "--kube-context does not match" in other.stderr and world.stage_runs() == []

    # A dry-run pipeline exits 0 but is not a rehearsal: it is not recorded and no row passes on it.
    dry = world.drive(env={"AIRGAP_DRYRUN": "1"})
    assert dry.returncode == 1
    assert dry.stderr.splitlines()[-1] == rd.REFUSE_POSTCONDITION.format(step="rehearsal-pipeline")
    assert world.statuses()["rehearsal-pipeline"] == "failed" and rd.STOP_PROMOTE not in dry.stdout
    assert _statuses(dry)["gateway-probe"] == rd.NOT_RUN
    assert not world.promote_dir.exists()

    # The stage's own guard, by hand and driven: a login to another cluster after the check.
    (world.root / "context").write_text("another/context\n", encoding="utf-8")
    declared = {"GAP_REHEARSAL_INSTALLED_WORKSPACE": str(world.installed), "GAP_REHEARSAL_KUBE_CONTEXT": CTX}
    by_hand = world._proc(["sh", "scripts/tools/run-task.sh", "airgap:pipeline"], declared, world.rehearsal_ws)
    driven = world.drive()
    assert (driven.returncode, driven.stderr) == (by_hand.returncode, by_hand.stderr)
    assert driven.returncode == 1 and "gap release rehearsal refused" in driven.stderr
    (world.root / "context").write_text(CTX + "\n", encoding="utf-8")

    # A live run with ingest skipped completes the step; the full-pipeline row stays NOT RUN.
    live = world.drive(env={"FAKE_STAGE_NO_INGEST": "1"})
    assert _last(live) == rd.STOP_PROMOTE, live.stdout + live.stderr
    assert world.state().steps["rehearsal-pipeline"] == {"status": "done", "ingest": "not-run"}
    status, evidence = _table(live)[next(row.check for row in rd.GATE_ROWS if row.key == "full-pipeline")]
    assert status == rd.NOT_RUN and "ingest NOT RUN" in evidence


def test_a_release_that_replaces_an_image_layer_takes_the_same_steps(tmp_path: Path, keypairs: dict[str, Path]):  # noqa: F811
    world = World(tmp_path, keypairs, factory_images=True)
    world.tag, world.sha = "gap-src-1", _tag_src_change(world.remote)
    world.work = tmp_path / "work" / world.tag
    identity = world.to_signature_stop()
    assert "replaced" in (world.work / "out" / "PACKING_RECORD.txt").read_text(encoding="utf-8")
    world.sign()
    assert world.drive().returncode == 1  # rehearse-check: the workspace has no rehearsal settings yet
    assert world.statuses()["verify"] == "done" and world.statuses()["rehearsal-bootstrap"] == "done"
    assert (world.rehearsal_ws / "src/app.py").read_text(encoding="utf-8") == "X = 2\n"
    world.settings(world.rehearsal_ws, REH_NS, REH_REG)
    rehearsed = world.drive()
    assert _last(rehearsed) == rd.STOP_PROMOTE, rehearsed.stdout + rehearsed.stderr
    assert _statuses(rehearsed)["verify"] == rd.PASS and identity == world.state().release_identity


def test_workspace_directories_are_two_of_their_own_and_never_one_in_use(world: World):
    _refused(world.drive(promote_dir=str(world.rehearsal_dir)), rd.REFUSE_DIRS)
    _refused(world.drive(rehearsal_dir=str(world.work / "rehearsal")), rd.REFUSE_DIRS)
    _refused(world.drive(promote_dir=str(world.installed)), rd.REFUSE_DIRS)
    world.rehearsal_dir.mkdir()
    (world.rehearsal_dir / "kept-for-rollback").write_text("x", encoding="utf-8")
    _refused(world.drive(), rd.REFUSE_DIRS)
    # A workspace name that leaves its directory would put both workspaces in one place.
    _refused(world.drive(rehearsal_dir=str(world.root / "r2"), env={"AIRGAP_WORKSPACE": str(world.root / "shared")}),
             rd.REFUSE_DIRS)
    assert not world.state_path().exists() and not (world.work / "out").exists()

    # Once a bootstrap is recorded, another directory for it is another release workspace.
    world.rehearsal_dir = world.root / "r3"
    world.rehearsal_ws = world.rehearsal_dir / "qdrant-pdf-rag"
    world.to_promote_stop()
    _refused(world.drive(rehearsal_dir=str(world.root / "r4")), rd.REFUSE_STALE.format(step="rehearsal-bootstrap"))


def test_a_second_run_on_the_same_release_workspace_is_refused(world: World):
    world.work.mkdir(parents=True)
    with (world.work / rd.LOCK_NAME).open("a", encoding="utf-8") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        _refused(world.drive(), rd.REFUSE_BUSY)
    assert not world.state_path().exists()


def _only(passing: tuple[str, ...]) -> dict[str, str]:
    return {**dict.fromkeys((row.key for row in rd.GATE_ROWS), rd.NOT_RUN), **dict.fromkeys(passing, rd.PASS)}


def test_a_recorded_rehearse_check_counts_only_for_the_target_and_settings_it_checked(world: World):
    world.to_signature_stop()
    world.sign()
    assert world.drive().returncode == 1  # the rehearsal settings are not filled yet
    check = "==> gap release step: rehearse-check"

    def checked_then_the_pipeline_failed() -> int:
        world.settings(world.rehearsal_ws, REH_NS, REH_REG)
        world.settings(world.installed, LIVE_NS, LIVE_REG)
        failed = world.drive(env={"FAKE_STAGE_EXIT": "7"})
        assert failed.returncode == 7 and check in failed.stdout, failed.stdout + failed.stderr
        assert world.statuses()["rehearse-check"] == "done" and world.statuses()["rehearsal-pipeline"] == "failed"
        return len(world.stage_runs())

    # The rehearsal is moved to a namespace that holds objects. The recorded check was for the
    # other namespace, so it runs again and its own refusal comes through, as by hand.
    runs = checked_then_the_pipeline_failed()
    world.in_use(OTHER_NS)
    world.settings(world.rehearsal_ws, OTHER_NS, REH_REG)
    by_hand = world.rehearse_check(OTHER_NS)
    moved = world.drive(rehearsal_namespace=OTHER_NS)
    assert (moved.returncode, moved.stderr) == (by_hand.returncode, by_hand.stderr)
    assert moved.returncode == 1 and "is not empty" in moved.stderr and len(world.stage_runs()) == runs
    # The pipeline that failed ran on the other target: it is no evidence for this one.
    assert _statuses(moved) == _only(("verify", "rehearsal-bootstrap"))
    assert world.statuses() == {"pack": "done", "assemble": "done", "verify": "done",
                                "rehearsal-bootstrap": "done", "rehearse-check": "failed"}
    # The state that run left is one the driver reads: an ordinary rerun says the same.
    again = world.drive(rehearsal_namespace=OTHER_NS)
    assert (again.returncode, again.stderr) == (moved.returncode, moved.stderr)
    assert len(world.stage_runs()) == runs

    # Each input of the check, changed on its own after the check passed: the check runs again
    # before any stage does, and refuses in its own words.
    def changed(expected: str, env: dict[str, str] | None = None, **over: str) -> None:
        rerun = world.drive(env=env, **over)
        assert rerun.returncode == 1 and check in rerun.stdout and expected in rerun.stderr, rerun.stderr
        assert len(world.stage_runs()) == runs and world.statuses()["rehearse-check"] == "failed"

    runs = checked_then_the_pipeline_failed()
    world.settings(world.rehearsal_ws, OTHER_NS, REH_REG)  # the settings only; the command line as before
    changed("--rehearsal-namespace does not match")
    runs = checked_then_the_pipeline_failed()
    world.settings(world.installed, "mfr-prod-2", LIVE_REG)  # the installed release's settings
    changed("--prod-namespace does not match")
    runs = checked_then_the_pipeline_failed()
    changed("--prod-registry does not match", prod_registry="reg.example/other")
    runs = checked_then_the_pipeline_failed()
    changed("--kube-context does not match", kube_context="another/context")
    runs = checked_then_the_pipeline_failed()
    changed("rehearsal refused", env={"NAMESPACE": OTHER_NS})  # a target key exported in the shell
    # A failed rehearsal left objects in its namespace. The same command from the same shell goes on
    # to the pipeline, as by hand. From a shell that exports a kubeconfig or a Helm context the
    # recorded check no longer stands: it runs again, and its own line says what to do.
    for exported in ({"HELM_KUBECONTEXT": CTX}, {"KUBECONFIG": str(world.root / "context")}):
        runs = checked_then_the_pipeline_failed()
        left = world.in_use(REH_NS)
        retried = world.drive(env={"FAKE_STAGE_EXIT": "7"})
        assert retried.returncode == 7 and check not in retried.stdout and len(world.stage_runs()) == runs + 1
        again = world.drive(env=exported)
        assert again.returncode == 1 and check in again.stdout and len(world.stage_runs()) == runs + 1
        assert again.stderr.count("\n") == 1 and again.stderr.startswith(
            f"STOP: rehearsal refused: target namespace {REH_NS} is not empty ("), again.stderr
        assert again.stderr.endswith("run the rehearsal teardown procedure first\n")
        left.unlink()  # the teardown
        assert world.drive(env={**exported, "FAKE_STAGE_EXIT": "7"}).returncode == 7
        assert world.statuses()["rehearse-check"] == "done" and len(world.stage_runs()) == runs + 2
    # The check compares the two MANIFESTs (fixed-tag images): another installed one, another check.
    runs = checked_then_the_pipeline_failed()
    head = _git(world.installed, "rev-parse", "HEAD").stdout.strip()
    write_signed_manifest(world.installed / "dist", f"sha: {head}\nqdrant_digest: sha256:{'a' * 64}\n",
                          key=world.keys["up_priv"])
    rechecked = world.drive(env={"FAKE_STAGE_EXIT": "7"})
    assert check in rechecked.stdout and len(world.stage_runs()) <= runs + 1, rechecked.stdout + rechecked.stderr
    write_signed_manifest(world.installed / "dist", f"sha: {head}\n", key=world.keys["up_priv"])

    # Unchanged inputs: the recorded check stands and the cluster is not listed again.
    runs, listings = checked_then_the_pipeline_failed(), world.listings()
    resumed = world.drive(env={"FAKE_STAGE_EXIT": "7"})
    assert resumed.returncode == 7 and check not in resumed.stdout
    assert len(world.stage_runs()) == runs + 1 and world.listings() == listings

    # Settings whose target cannot be read from the file's text never equal a record: the check
    # runs before every pipeline.
    settings = world.rehearsal_ws / "airgap.env"
    settings.write_text(settings.read_text(encoding="utf-8").replace(f"NAMESPACE='{REH_NS}'",
                                                                     f"NS='{REH_NS}'\nNAMESPACE=\"$NS\""), encoding="utf-8")
    for _ in range(2):
        opaque = world.drive(env={"FAKE_STAGE_EXIT": "7"})
        assert opaque.returncode == 7 and check in opaque.stdout
    world.settings(world.rehearsal_ws, REH_NS, REH_REG)
    rehearsed = world.drive()
    assert _last(rehearsed) == rd.STOP_PROMOTE, rehearsed.stdout + rehearsed.stderr
    assert _statuses(rehearsed) == _only(("verify", "rehearsal-bootstrap", "gateway-probe"))


def test_a_completed_rehearsal_and_promotion_count_only_for_the_target_they_ran_on(world: World):
    identity = world.to_promote_stop()
    good, runs = world.state_path().read_bytes(), len(world.stage_runs())

    # Another target on the command line after the rehearsal completed: the recorded rehearsal is
    # not evidence for it, and a completed deploy is neither assumed nor repeated.
    refusal = rd.REFUSE_INPUTS.format(step="rehearsal-pipeline")
    for change in ({"rehearsal_namespace": OTHER_NS}, {"rehearsal_registry": "reg.example/other"},
                   {"prod_namespace": "mfr-prod-2"}, {"prod_registry": "reg.example/other"},
                   {"kube_context": "another/context"}):
        _refused(world.drive(**change), refusal)
        _refused(world.drive("--promote", identity, **change), refusal)
    assert world.state_path().read_bytes() == good and len(world.stage_runs()) == runs
    assert not (world.promote_ws / rd.PROMOTION_MARKER).exists()
    # The command line it was rehearsed with still stands at the stop. The rehearsal workspace's
    # settings are not read once its pipeline is recorded: nothing runs there again.
    world.settings(world.rehearsal_ws, OTHER_NS, REH_REG)
    idle = world.drive()
    assert (idle.returncode, _last(idle)) == (0, rd.STOP_PROMOTE) and "==> gap release step" not in idle.stdout
    assert _statuses(idle) == _only(("verify", "rehearsal-bootstrap", "gateway-probe"))

    promoted = world.drive("--promote", identity)
    assert _last(promoted) == f"PROMOTED {world.sha} {identity}", promoted.stdout + promoted.stderr
    runs, good = len(world.stage_runs()), world.state_path().read_bytes()

    # The recorded promotion is checked again on every run against what the deploy wrote: this
    # identity and this workspace.
    marker = world.promote_ws / rd.PROMOTION_MARKER
    kept = marker.read_text(encoding="utf-8")
    assert kept.splitlines()[:3] == ["gap_promotion: 1", f"release_identity: {identity}",
                                     f"workspace: {world.promote_ws}"]
    stale = rd.REFUSE_STALE.format(step="promote-pipeline")
    for text in (kept.replace(identity, "0" * 64), kept.replace(f"workspace: {world.promote_ws}", "workspace: /work/x"),
                 kept.replace("gap_promotion: 1\n", ""), ""):
        assert text != kept
        marker.write_text(text, encoding="utf-8")
        _refused(world.drive(), stale)
    marker.unlink()
    _refused(world.drive(), stale)
    marker.write_text(kept, encoding="utf-8")
    # Another target on the command line after PROMOTED is refused like before it.
    _refused(world.drive(prod_namespace="mfr-prod-2"), refusal)

    # After PROMOTED a wrong identity is refused as it is before the promotion; the right one
    # and none end with the same line, and nothing runs.
    _refused(world.drive("--promote", "0" * 64), rd.REFUSE_PROMOTED_IDENTITY)
    for extra in ((), ("--promote", identity)):
        done = world.drive(*extra)
        assert (done.returncode, _last(done)) == (0, f"PROMOTED {world.sha} {identity}")
        assert "==> gap release step" not in done.stdout and _statuses(done)["promotion-identity"] == rd.PASS
    assert len(world.stage_runs()) == runs and world.state_path().read_bytes() == good


def test_promotion_waits_for_every_step_before_it_and_takes_the_identity_only_as_the_record_writes_it(world: World):
    identity = world.to_signature_stop()
    world.sign()
    assert world.drive().returncode == 1
    world.settings(world.rehearsal_ws, REH_NS, REH_REG)
    assert world.drive(env={"FAKE_STAGE_EXIT": "7"}).returncode == 7

    def early() -> None:
        before, runs = world.state_path().read_bytes(), len(world.stage_runs())
        _refused(world.drive("--promote", identity), rd.REFUSE_EARLY_PROMOTE)
        assert world.state_path().read_bytes() == before and len(world.stage_runs()) == runs

    # rehearse-check is recorded, the rehearsal pipeline is not.
    assert world.statuses()["rehearse-check"] == "done" and world.statuses()["rehearsal-pipeline"] == "failed"
    early()
    assert _last(world.drive()) == rd.STOP_PROMOTE
    world.settings(world.promote_ws, LIVE_NS, LIVE_REG)
    good = world.state_path().read_bytes()
    # The rehearsal is recorded, the bootstrap of the promotion workspace is not.
    for record in ({"status": "failed", "exit": "1"}, {"status": "started"}):
        state = world.state()
        state.steps["promote-bootstrap"] = record
        rd.save_state(world.state_path(), state)
        early()
    world.state_path().write_bytes(good)

    # The identity as the record writes it: 64 lower-case hex characters and nothing around them.
    letter = next(char for char in identity if char in "abcdef")
    runs = len(world.stage_runs())
    for typed in (identity.upper(), identity.replace(letter, letter.upper(), 1), f" {identity}", f"{identity} ",
                  f"{identity}\n", f"sha256:{identity}", identity[:63], identity + "0", ""):
        assert typed != identity
        refused = world.drive("--promote", typed)
        assert refused.returncode == 2 and "the release identity is 64 lower-case hex characters" in refused.stderr
        assert "==> gap release step" not in refused.stdout
    assert world.state_path().read_bytes() == good and len(world.stage_runs()) == runs
    assert not (world.promote_ws / rd.PROMOTION_MARKER).exists()


def test_a_step_that_exits_0_without_what_its_runbook_step_states_is_not_recorded(world: World):
    identity = world.to_signature_stop()
    world.sign()

    def unmet(step: str, stand_in: str, out: str, *extra: str) -> subprocess.CompletedProcess[str]:
        run = world.drive(*extra, env=world.stand_in(stand_in, out))
        assert run.returncode == 1, run.stdout + run.stderr
        assert run.stderr.splitlines()[-1] == rd.REFUSE_POSTCONDITION.format(step=step)
        assert world.statuses()[step] == "failed"
        assert rd.STOP_PROMOTE not in run.stdout and "PROMOTED" not in run.stdout
        return run

    # verify: no VERIFIED line, or one for another commit or another identity.
    for line in ("", f"VERIFIED {world.sha} {'0' * 64}", f"VERIFIED {'0' * 40} {identity}"):
        run = unmet("verify", "release.sh:verify", line)
        assert _statuses(run)["verify"] == rd.FAIL and not world.rehearsal_dir.exists()

    # bootstrap: its closing line over a directory that is not the release's verified checkout.
    run = unmet("rehearsal-bootstrap", "bootstrap.sh:", rd.BOOTSTRAP_DONE)
    assert _statuses(run)["rehearsal-bootstrap"] == rd.FAIL
    assert world.drive().returncode == 1  # the real bootstrap; rehearse-check refuses the example settings
    assert world.statuses()["rehearsal-bootstrap"] == "done"
    world.settings(world.rehearsal_ws, REH_NS, REH_REG)

    # rehearse-check: no READY line, or one that names another target than the one typed.
    ready = "qdrant_release=qdrant app_release=mainframe-rag"
    for line in ("", rd.READY_TARGET.format(namespace=OTHER_NS, registry=REH_REG, context=CTX) + ready,
                 rd.READY_TARGET.format(namespace=REH_NS, registry=REH_REG, context="another/context") + ready):
        unmet("rehearse-check", "release.sh:rehearse-check", line)
        assert world.stage_runs() == []

    # The rehearsal pipeline: no closing line, no line from the stage guard, a guard line for
    # another target, or a dry-run line.
    here = rd.STAGE_TARGET.format(namespace=REH_NS, registry=REH_REG, context=CTX, prod_namespace=LIVE_NS)
    there = rd.STAGE_TARGET.format(namespace=OTHER_NS, registry=REH_REG, context=CTX, prod_namespace=LIVE_NS)
    live = f"   {rd.PIPELINE_LIVE}"
    for out in (here, live, f"{there}\n{live}", f"{here}\n{there}\n{live}", f"{here}\n   {rd.PIPELINE_DRYRUN}\n{live}"):
        run = unmet("rehearsal-pipeline", "run-task.sh:airgap:pipeline", out)
        assert _statuses(run)["gateway-probe"] == rd.NOT_RUN and not world.promote_dir.exists()
    assert world.stage_runs() == []
    rehearsed = world.drive()
    assert _last(rehearsed) == rd.STOP_PROMOTE, rehearsed.stdout + rehearsed.stderr
    world.settings(world.promote_ws, LIVE_NS, LIVE_REG)

    # The promotion pipeline as a dry run deployed nothing: not recorded, and a rerun may run it.
    run = unmet("promote-pipeline", "run-task.sh:airgap:pipeline", f"   {rd.PIPELINE_DRYRUN}", "--promote", identity)
    assert _statuses(run)["promotion-identity"] == rd.NOT_RUN

    # The promotion pipeline exited 0 as after a live deploy, without the record that deploy writes
    # or without its closing line: the deploy may have been made, and only now can that be seen.
    # It is recorded as made and the run stops for a person; no rerun starts the stage again,
    # whatever the flag (without the stand-in a started stage would be the real one).
    good = world.state_path().read_bytes()
    for out in (live, ""):
        world.state_path().write_bytes(good)
        made = world.drive("--promote", identity, env=world.stand_in("run-task.sh:airgap:pipeline", out))
        assert made.returncode == 1 and made.stderr.splitlines()[-1] == rd.PROMOTE_UNCONFIRMED, made.stderr
        assert world.statuses()["promote-pipeline"] == "unconfirmed" and "PROMOTED" not in made.stdout
        assert (rd.NOT_RUN, rd.NOTE_UNCONFIRMED) in _table(made).values()
        kept, runs = world.state_path().read_bytes(), len(world.stage_runs())
        for extra in (("--promote", identity), (), ("--promote", "0" * 64)):
            _refused(world.drive(*extra), rd.PROMOTE_UNCONFIRMED)
        assert world.state_path().read_bytes() == kept and len(world.stage_runs()) == runs
    assert not (world.promote_ws / rd.PROMOTION_MARKER).exists()
    # Only the promotion can be recorded so.
    state = world.state()
    del state.steps["promote-pipeline"]
    state.steps["promote-bootstrap"] = {"status": "unconfirmed"}
    rd.save_state(world.state_path(), state)
    _refused(world.drive(), rd.REFUSE_STATE)


def test_a_recorded_step_is_checked_again_by_what_its_files_contain(world: World):
    world.to_signature_stop()
    world.sign()
    assert world.drive().returncode == 1  # assembled, verified and bootstrapped; the settings are not filled
    assert world.statuses()["assemble"] == "done" and world.statuses()["rehearsal-bootstrap"] == "done"
    good = world.state_path().read_bytes()

    def stale(step: str, path: Path, content: bytes) -> None:
        kept = path.read_bytes()
        assert content != kept
        path.chmod(0o644)
        path.write_bytes(content)
        _refused(world.drive(), rd.REFUSE_STALE.format(step=step))
        path.write_bytes(kept)
        assert world.state_path().read_bytes() == good

    # assemble: the signed identity it recorded, and the checksum it wrote beside the tarball.
    tarball = world.work / f"qdrant-pdf-rag-{world.sha}.tar"
    stale("assemble", world.work / "signed.sha256", b"0" * 64 + b"\n")
    stale("assemble", Path(f"{tarball}.sha256"), f"{'0' * 64}  {tarball.name}\n".encode())

    # The bootstrapped workspace: the checksums of the signed members, the origin, the commit.
    dist = world.rehearsal_ws / "dist"
    stale("rehearsal-bootstrap", dist / "SHA256SUMS", (dist / "SHA256SUMS").read_bytes() + b"\n")
    manifest = (dist / "MANIFEST.txt").read_bytes()
    stale("rehearsal-bootstrap", dist / "MANIFEST.txt", manifest.replace(b"origin: gap\n", b"origin: upstream\n"))
    _git(world.rehearsal_ws, "commit", "-q", "--allow-empty", "-m", "another commit")
    _refused(world.drive(), rd.REFUSE_STALE.format(step="rehearsal-bootstrap"))
    _git(world.rehearsal_ws, "reset", "-q", "--hard", world.sha)

    # Restored: the same state resumes.
    resumed = world.drive()
    assert resumed.returncode == 1 and "rehearsal refused" in resumed.stderr
    assert resumed.stdout.count("==> gap release step") == 2  # verify and rehearse-check


def test_a_promotion_goes_only_where_the_typed_production_values_point(world: World):
    identity = world.to_promote_stop()
    settings = world.promote_ws / "airgap.env"
    live, third = settings.read_text(encoding="utf-8"), "mfr-third"
    assert f"NAMESPACE='{LIVE_NS}'\n" in live and f"INTERNAL_REGISTRY='{LIVE_REG}'\n" in live

    def held(text: str = live, env: dict[str, str] | None = None) -> None:
        settings.write_text(text, encoding="utf-8")
        good, runs = world.state_path().read_bytes(), len(world.stage_runs())
        for _ in range(2):  # a refusal leaves nothing that a rerun could take up
            _refused(world.drive("--promote", identity, env=env), rd.REFUSE_PROMOTE_TARGET)
        assert world.state_path().read_bytes() == good and len(world.stage_runs()) == runs
        assert not (world.promote_ws / rd.PROMOTION_MARKER).exists()

    def moved() -> None:
        # Another namespace or registry than the typed one, in the workspace's settings or exported
        # in the shell (the stage takes a non-empty export over the file): by hand each of these
        # deploys there. The driver refuses before verify, the stage or any record.
        held(env={"NAMESPACE": third})
        held(env={"INTERNAL_REGISTRY": "reg.example/third"})
        held(live.replace(LIVE_NS, third))
        held(live + f"NAMESPACE={third}\n")  # the last assignment counts
        for spelled in (LIVE_REG + "/", LIVE_REG.upper(), "reg.example/third"):
            held(live.replace(LIVE_REG, spelled))
        # Not set is not the stage's default namespace, and never the typed one.
        held(live.replace(f"NAMESPACE='{LIVE_NS}'\n", ""))
        held(live.replace(f"INTERNAL_REGISTRY='{LIVE_REG}'\n", ""))
        held(env={"NAMESPACE": LIVE_NS + " "})

    moved()
    # Settings the stage would read otherwise than their text shows, or from another file, are
    # refused with the same line, not guessed.
    held(live.replace(f"NAMESPACE='{LIVE_NS}'", f"NS='{LIVE_NS}'\nNAMESPACE=\"$NS\""))
    held(live + "INTERNAL_REGISTRY+=/x\n")
    held(live.replace("\n", "\r\n"))
    held(live + ". ./site.env\n")
    held(live + "STORAGE_CLASS=block#don't\nNAMESPACE=x\nPULL_SECRET=p#won't\n")
    elsewhere = world.root / "site.env"
    elsewhere.write_text(live, encoding="utf-8")
    held(env={"AIRGAP_ENV": str(elsewhere)})

    # The same after a promotion that started and failed: its record changes nothing.
    settings.write_text(live, encoding="utf-8")
    assert world.drive("--promote", identity, env={"FAKE_STAGE_EXIT": "9"}).returncode == 9
    assert world.statuses()["promote-pipeline"] == "failed"
    moved()
    # Without the flag nothing would deploy, so nothing is compared: the stop stands.
    settings.write_text(live.replace(LIVE_NS, third), encoding="utf-8")
    idle = world.drive()
    assert (idle.returncode, _last(idle)) == (0, rd.STOP_PROMOTE) and "==> gap release step" not in idle.stdout

    # The typed values, as the stage resolves them: an export beats the file, an empty one does not.
    promoted = world.drive("--promote", identity, env={"NAMESPACE": LIVE_NS, "INTERNAL_REGISTRY": ""})
    assert _last(promoted) == f"PROMOTED {world.sha} {identity}", promoted.stdout + promoted.stderr
    record = (world.promote_ws / rd.PROMOTION_MARKER).read_text(encoding="utf-8").splitlines()
    assert record[-2:] == [f"namespace: {LIVE_NS}", f"internal_registry: {LIVE_REG}"]
    # After PROMOTED nothing deploys, and the settings are not read again.
    done = world.drive("--promote", identity)
    assert (done.returncode, _last(done)) == (0, f"PROMOTED {world.sha} {identity}")
    assert "==> gap release step" not in done.stdout


def test_what_the_promotion_record_needs_is_checked_before_the_deploy(world: World):
    identity = world.to_promote_stop()
    stage, marker = world.promote_ws / rd.STAGE_SOURCE, world.promote_ws / rd.PROMOTION_MARKER
    source = stage.read_text(encoding="utf-8")

    def held() -> None:
        good, runs = world.state_path().read_bytes(), len(world.stage_runs())
        _refused(world.drive("--promote", identity), rd.REFUSE_PROMOTE_RECORD)
        assert world.state_path().read_bytes() == good and len(world.stage_runs()) == runs

    # A later release whose stage writes the record in another form or place than the installed
    # driver reads: refused before the deploy, where it used to be found after it.
    for later in (source.replace(r"\nworkspace: %s\n", r"\npath: %s\n"),
                  source.replace(r"gap_promotion: 1\n", r"gap_promotion: 2\n"),
                  source.replace(r"release_identity: %s\nworkspace: %s\n", r"workspace: %s\nrelease_identity: %s\n"),
                  source.replace(f"={rd.PROMOTION_MARKER} ", "=dist/promotion.txt "), ""):
        assert later != source
        stage.write_text(later, encoding="utf-8")
        held()
    stage.unlink()
    held()
    stage.write_text(source, encoding="utf-8")
    # A directory where the record goes: the stage would deploy, warn and exit 0.
    marker.mkdir()
    held()
    marker.rmdir()
    assert not marker.exists()

    # Only the deploy shows whether the record was written: that stays in the postcondition
    # (the stand-in step above), and a promotion that wrote it is recorded.
    promoted = world.drive("--promote", identity)
    assert _last(promoted) == f"PROMOTED {world.sha} {identity}", promoted.stdout + promoted.stderr
    assert marker.read_text(encoding="utf-8").splitlines()[:3] == [
        "gap_promotion: 1", f"release_identity: {identity}", f"workspace: {world.promote_ws}"]


def test_a_setting_is_read_for_a_promotion_only_where_sh_reads_the_same(tmp_path: Path):
    settings = tmp_path / "airgap.env"
    assert rd.plain_setting(settings, "NAMESPACE") == "" and rd.plain_setting(tmp_path, "NAMESPACE") is None

    def sourced(key: str = "NAMESPACE") -> tuple[int, str]:
        """What the stage's own way of loading the file (sh, set -eu) leaves in key."""
        proc = subprocess.run(["sh", "-euc", f'. "$1"; printf %s "${{{key}-}}"', "sh", str(settings)], cwd=tmp_path,
                              env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)}, capture_output=True, text=True,
                              check=False, timeout=60)
        return proc.returncode, proc.stdout

    plain = {
        "": "", "STORAGE_CLASS=block\n": "", "NAMESPACE=\n": "", "NAMESPACE=''\n": "",
        "NAMESPACE=prod\n": "prod", "NAMESPACE='prod'\n": "prod", 'NAMESPACE="prod"\n': "prod", "NAMESPACE=prod": "prod",
        "export NAMESPACE=prod\n": "prod", "\t NAMESPACE=prod\n": "prod", "NAMESPACE=pr\\od\n": "prod",
        "NAMESPACE=other\nNAMESPACE=prod\n": "prod", "NAMESPACE=prod\nNAMESPACE=\n": "",
        "PULL_SECRET='x y' NAMESPACE=prod\n": "prod", "NAMESPACE=prod;STORAGE_CLASS=block\n": "prod",
        "NAMESPACE=prod; export STORAGE_CLASS=block;\n": "prod", "NAMESPACE=prod # a note\n": "prod",
        "STORAGE_CLASS=block # NAMESPACE=old\nNAMESPACE=prod\n": "prod",
        "# NAMESPACE=other\nNAMESPACE=prod\n": "prod", "# don't\nNAMESPACE=prod\n  # it's\n": "prod",
        "# a comment that ends in a backslash \\\nNAMESPACE=prod\n": "prod",
        "OPENWEBUI_OIDC_ADMIN_ROLES='DOMAIN\\docs-admins'\nNAMESPACE=prod\n": "prod",
        'CORPUS="$HOME/corpus"\nNAMESPACE=prod\n': "prod",
        "INTERNAL_REGISTRY=reg.example:5000/mfr-1\nNAMESPACE=prod\n": "prod",
    }
    # Texts a looser reading takes as NAMESPACE=prod and sh does not: sh keeps a "#" inside a
    # word and a carriage return, joins a continued line, reads on through an open quote, and
    # leaves nothing behind from a subshell, a background command or a command's own prefix.
    misread = (
        "NAMESPACE=prod#x\n", "NAMESPACE=prod\r\n", "STORAGE_CLASS=block#don't\nNAMESPACE=prod\nPULL_SECRET=p#won't\n",
        "PULL_SECRET='\nNAMESPACE=prod\n'\n", "STORAGE_CLASS=block\\\nNAMESPACE=prod\n",
        'PULL_SECRET="$(echo " NAMESPACE=prod X=")"\n',
        "NAMESPACE=prod &\n", "NAMESPACE=prod | true\n", "(NAMESPACE=prod)\n", "NAMESPACE=prod true\n",
        "NAMESPACE=prod; unset NAMESPACE\n", "NAMESPACE=prod\nNAMESPACE=$HOME\n",
    )
    # Texts whose reading is not the file's own, or that sh would not load.
    unclear = (
        "NAMESPACE+=prod\n", "NAMESPACE=pr\nNAMESPACE+=od\n", "NAMESPACE=`echo prod`\n", "NAMESPACE=~\n",
        "NAMESPACE='pr od'\n", "NAMESPACE=a{b,c}\n", '"NAMESPACE"=prod\n', 'NAME"SPACE"=prod\n', "N\\AMESPACE=prod\n",
        "NAMESPACE=prod export\n", "export\nNAMESPACE=prod\n", "export NAMESPACE\n", ";NAMESPACE=prod\n",
        "NAMESPACE=prod;;\n", ". ./other.env\nNAMESPACE=prod\n", "if true; then NAMESPACE=prod; fi\n",
        "{ NAMESPACE=prod; }\n", "readonly NAMESPACE=prod\n", "NAMESPACE=prod\\\n", "NAMESPACE='unterminated\n",
        "NAMESPACE=prod\x00\n", 'PULL_SECRET="${HOME:-" NAMESPACE=prod X="}"\n',
    )
    for text in (*plain, *misread, *unclear):
        settings.write_bytes(text.encode("utf-8"))
        read = rd.plain_setting(settings, "NAMESPACE")
        assert read == plain.get(text), repr(text)
        if read is not None:
            assert sourced() == (0, read), repr(text)
        if text in misread:
            assert sourced()[1] != "prod", repr(text)
    settings.write_text("NAMESPACE=prod\nINTERNAL_REGISTRY='reg.example:5000/mfr-1'\n", encoding="utf-8")
    assert rd.plain_setting(settings, "INTERNAL_REGISTRY") == sourced("INTERNAL_REGISTRY")[1] == "reg.example:5000/mfr-1"
    # The settings a new workspace starts from read as plain: its values are compared, not refused.
    example = REPO / "airgap.env.example"
    assert rd.plain_setting(example, "NAMESPACE") == "mainframe-rag" and rd.plain_setting(example, "INTERNAL_REGISTRY")


def test_an_interrupt_or_a_closed_output_ends_with_one_fixed_line_and_records_no_step_as_done(world: World):
    # The reader of the output is gone before the first step: one line, and nothing was started.
    read_end, write_end = os.pipe()
    os.close(read_end)
    try:
        closed = subprocess.run(world.command(), env=world.env, cwd=world.root, stdout=write_end,
                                stderr=subprocess.PIPE, text=True, check=False, timeout=600)
    finally:
        os.close(write_end)
    assert (closed.returncode, closed.stderr) == (1, rd.REFUSE_OUTPUT + "\n")
    assert not world.state_path().exists() and not (world.work / "out").exists()

    world.to_signature_stop()
    world.sign()
    assert world.drive().returncode == 1
    world.settings(world.rehearsal_ws, REH_NS, REH_REG)

    # Ctrl-C while the rehearsal pipeline runs reaches the driver and the step, as from a terminal.
    hold = world.root / "stage-started"
    # (A test runner may itself run with interrupts ignored, which a child inherits: start the
    # driver with the default disposition, as a terminal does.)
    as_from_a_terminal = "import os, signal, sys; signal.signal(signal.SIGINT, signal.SIG_DFL); os.execv(sys.argv[1], sys.argv[1:])"
    proc = subprocess.Popen([sys.executable, "-c", as_from_a_terminal, *world.command()],
                            env={**world.env, "FAKE_STAGE_HOLD": str(hold)}, cwd=world.root,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
    try:
        deadline = time.monotonic() + 120
        while not hold.exists():
            assert proc.poll() is None and time.monotonic() < deadline
            time.sleep(0.05)
        os.killpg(proc.pid, signal.SIGINT)
        out, err = proc.communicate(timeout=120)
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate()
    assert proc.returncode == 130, out + err
    assert err == rd.INTERRUPTED + "\n" and "STOP " not in out and "GATE TABLE" not in out
    assert world.statuses()["rehearsal-pipeline"] == "started" and len(world.stage_runs()) == 1
    assert not list(world.work.glob(rd.STATE_NAME + ".tmp.*"))

    # Nothing holds the release workspace afterwards, and the interrupted step runs again.
    resumed = world.drive()
    assert _last(resumed) == rd.STOP_PROMOTE, resumed.stdout + resumed.stderr
    assert "==> gap release step: rehearsal-pipeline" in resumed.stdout and len(world.stage_runs()) == 2


def test_only_the_target_keys_of_a_settings_file_are_fingerprinted(tmp_path: Path):
    settings = tmp_path / "airgap.env"
    assert rd.target_settings(settings) == []
    settings.write_text(
        "# NAMESPACE=commented\n"
        "export NAMESPACE='mfr-reh'; TRACE_QUERY_PASSWORD=not-read\n"
        'INTERNAL_REGISTRY="reg.example:5000/mfr"   # a note\n'
        "PULL_SECRET=pull\nSTORAGE_CLASS=block\nKC=/usr/bin/oc\nKCX=other\n", encoding="utf-8")
    assert rd.target_settings(settings) == ["NAMESPACE=mfr-reh", "INTERNAL_REGISTRY=reg.example:5000/mfr",
                                            "KC=/usr/bin/oc"]
    # A target whose text comes from elsewhere, anything but a list of assignments, and a file sh
    # would not read as written.
    for opaque in ('NAMESPACE="$NS"\n', "KC=`which oc`\n", ". ./site.env\n", "source site.env\n", 'eval "NAMESPACE=x"\n',
                   ": ${NAMESPACE:=mfr-reh}\n", '[ -n "$LAB" ] && NAMESPACE=lab\n', "export NAMESPACE\n",
                   "if true; then NAMESPACE=lab; fi\n", "readonly NAMESPACE=mfr-reh\n", "NAMESPACE='unterminated\n"):
        settings.write_text(opaque, encoding="utf-8")
        assert rd.target_settings(settings) is None
    assert rd.TARGET_KEYS == ("NAMESPACE", "INTERNAL_REGISTRY", "QDRANT_RELEASE", "KC", "KUBECONFIG", "HELM_KUBECONTEXT")


def test_gate_rows_are_the_record_templates_and_the_driver_never_writes_inherited_or_waived():
    template = (REPO / "docs/gap-release-record.md").read_text(encoding="utf-8")
    gate = template.split("## Gate", 1)[1]
    rows = [tuple(cell.strip() for cell in line.strip().strip("|").split(" | "))
            for line in gate.splitlines() if line.startswith("| ") and not line.startswith("| Check")]
    assert [(row.check, row.required) for row in rd.GATE_ROWS] == [(check, required) for check, required, *_ in rows]
    assert all(status == rd.NOT_RUN for _check, _required, status, *_ in rows)
    # The states the record defines; the driver's own are three of them.
    for state in ("PASS", "INHERITED", "WAIVED", "NOT RUN", "FAIL"):
        assert f"`{state}`" in gate
    assert {rd.PASS, rd.FAIL, rd.NOT_RUN} == {"PASS", "FAIL", "NOT RUN"}
    source = (REPO / "scripts/gap/release_driver.py").read_text(encoding="utf-8")
    assert not re.search(r'"(INHERITED|WAIVED)"', source)


def test_the_completion_lines_the_driver_reads_are_the_ones_the_steps_print():
    pipeline = (REPO / "scripts/airgap/pipeline.sh").read_text(encoding="utf-8")
    for line in (rd.PIPELINE_LIVE, rd.PIPELINE_LIVE_NO_INGEST, rd.PIPELINE_DRYRUN):
        assert f'echo "   {line}"' in pipeline
    assert f'echo "{rd.BOOTSTRAP_DONE}"' in (REPO / "scripts/airgap/bootstrap.sh").read_text(encoding="utf-8")
    release = (REPO / "scripts/gap/release.py").read_text(encoding="utf-8")
    for marker in ('print(f"PACKED {sha} {release_identity}")',
                   'print(f"ASSEMBLED {sha} {release_identity} {tar_sha256}")',
                   'print(f"VERIFIED {sha} {release_identity}")', f'print(f"{rd.REHEARSE_READY}namespace='):
        assert marker in release
    # The lines that name a target: rehearse-check's, and the stage guard's in every writing stage.
    joined = re.sub(r'"\s*\n\s*f"', "", release)
    resolved = {"namespace": "{reh.namespace}", "registry": "{reh.registry}", "context": "{reh.context}"}
    assert f'print(f"{rd.READY_TARGET.format(**resolved)}' in joined
    assert f'print(f"{rd.STAGE_TARGET.format(**resolved, prod_namespace="{live.namespace}")}")' in joined
    common = (REPO / rd.STAGE_SOURCE).read_text(encoding="utf-8")
    assert f"_GAP_PROMOTION_MARKER={rd.PROMOTION_MARKER} " in common and "release_identity: %s" in common
    assert rd.RECORD_FORM in common  # what the driver looks for in a bundle's stage before a promotion
    # The promotion record's fields, as the declared deploy writes them.
    written = next(line for line in common.splitlines() if "printf 'gap_promotion: 1" in line)
    fields = written.split("'")[1].split("\\n")
    assert [re.sub(r"\{[a-z]+\}", "%s", line) for line in rd.MARKER_LINES] == fields[:3]
    assert fields[3:] == ["workspace_inode: %s", "namespace: %s", "internal_registry: %s"]


def test_the_pipelines_closing_line_reaches_the_driver_through_the_pinned_task_entry(tmp_path: Path):
    """The driver reads the pipeline's closing line from the Task entry's stdout: the pinned
    runner and the shipped Taskfile pass it on as the pipeline printed it."""
    from tests.test_taskfile_contracts import find_task

    task = find_task()
    if task is None:
        if os.environ.get("TASK_CONTRACTS_REQUIRE_RUNNER") == "1":
            pytest.fail("pinned Task unavailable; the required lane must fail, not skip")
        pytest.skip("pinned Task not provisioned; see scripts/tools/install-task.sh")
    tree = tmp_path / "workspace"
    (tree / ".tools/bin").mkdir(parents=True)
    shutil.copy2(task, tree / ".tools/bin/task")
    (tree / "scripts/tools").mkdir(parents=True)
    for name in ("run-task.sh", "task-pin.txt"):
        shutil.copy(REPO / "scripts/tools" / name, tree / "scripts/tools" / name)
    shutil.copy(REPO / "Taskfile.yml", tree / "Taskfile.yml")
    shutil.copytree(REPO / "taskfiles", tree / "taskfiles")
    (tree / "scripts/airgap").mkdir()
    closing = (rd.PIPELINE_LIVE, rd.PIPELINE_LIVE_NO_INGEST, rd.PIPELINE_DRYRUN)
    # A writing stage's statement of its rehearsal target passes through the same way.
    stage = rd.STAGE_TARGET.format(namespace=REH_NS, registry=REH_REG, context=CTX, prod_namespace=LIVE_NS)
    (tree / "scripts/airgap/pipeline.sh").write_text(
        f"echo '{stage}'\necho '>>> STAGE 5/5: SMOKE VERIFICATION'\n"
        + "".join(f'echo "   {line}"\n' for line in closing), encoding="utf-8")
    code, kept = rd._run(["sh", "scripts/tools/run-task.sh", "airgap:pipeline"], cwd=tree,
                         env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
                         keep=lambda line: line in closing or line.startswith(rd.STAGE_REHEARSAL))
    assert (code, kept) == (0, [stage, *closing])


def test_the_driver_takes_no_key_and_adds_no_switch_that_weakens_a_step():
    source = (REPO / "scripts/gap/release_driver.py").read_text(encoding="utf-8")
    flags = set(re.findall(r'add_argument\("(--[a-z-]+)"', source))
    assert flags == {"--tag", "--remote", "--base-bundle", "--work-dir", "--rehearsal-dir", "--promote-dir",
                     "--rehearsal-namespace", "--prod-namespace", "--rehearsal-registry", "--prod-registry",
                     "--kube-context", "--promote"}
    # The only environment it sets is the stage declaration of the pipeline it starts; it reads
    # AIRGAP_WORKSPACE as bootstrap.sh does, and AIRGAP_ENV and the deploy-target keys only to tell
    # whether a recorded rehearse-check still stands. No key, token or anchor variable.
    assert set(re.findall(r'"((?:GAP|AIRGAP|SNEAKERNET|CI|MFR)_[A-Z_]+)"', source)) == {
        "GAP_REHEARSAL_INSTALLED_WORKSPACE", "GAP_REHEARSAL_KUBE_CONTEXT", "GAP_PROMOTE_IDENTITY",
        "AIRGAP_WORKSPACE", "AIRGAP_ENV"}
    assert not re.search(r'"[A-Z_]*(?:KEY|TOKEN|PASSWORD|SECRET)[A-Z_]*"', source)
    # Every step is one of the runbook's commands; pack gets no session or label argument.
    for forbidden in ("--session-dir", "--signed-label", "--skip-load", "--skip-ingest", "--dry-run",
                      "sign_vault", "vault-sign", "key-sign", "pack.sh"):
        assert forbidden not in source
