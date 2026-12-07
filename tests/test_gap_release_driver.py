"""Gap release driver (scripts/gap/release_driver.py, docs/runbooks/gap-release.md).

Step order, the two stops, resume, the state-file cases, pass-through of each step's own refusal
and the gate table. Pack, assemble, verify, bootstrap and rehearse-check are the real ones on a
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
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
from scripts.gap import release_driver as rd

from tests.helpers_airgap import GAP_TOOLS, REPO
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
record_gap_promotion
if [ "$AIRGAP_DRYRUN" = 1 ]; then
    echo "   {rd.PIPELINE_DRYRUN}"
elif [ -n "${{FAKE_STAGE_NO_INGEST:-}}" ]; then
    echo "   {rd.PIPELINE_LIVE_NO_INGEST}"
else
    echo "   {rd.PIPELINE_LIVE}"
fi
"""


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

    def drive(self, *extra: str, env: dict[str, str] | None = None, **over: str) -> subprocess.CompletedProcess[str]:
        flags = {
            "tag": self.tag, "remote": str(self.remote), "base-bundle": str(self.base), "work-dir": str(self.work),
            "rehearsal-dir": str(self.rehearsal_dir), "promote-dir": str(self.promote_dir),
            "rehearsal-namespace": REH_NS, "prod-namespace": LIVE_NS, "rehearsal-registry": REH_REG,
            "prod-registry": LIVE_REG, "kube-context": CTX,
        }
        flags.update({key.replace("_", "-"): value for key, value in over.items()})
        argv = [arg for key, value in flags.items() for arg in (f"--{key}", value)]
        return self._proc([sys.executable, "-I", str(self.installed / "scripts/gap/release_driver.py"),
                           *argv, *extra], env, self.root)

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
    common = (REPO / "scripts/airgap/common.sh").read_text(encoding="utf-8")
    assert f"_GAP_PROMOTION_MARKER={rd.PROMOTION_MARKER} " in common and "release_identity: %s" in common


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
    (tree / "scripts/airgap/pipeline.sh").write_text(
        "echo '>>> STAGE 5/5: SMOKE VERIFICATION'\n" + "".join(f'echo "   {line}"\n' for line in closing),
        encoding="utf-8")
    code, kept = rd._run(["sh", "scripts/tools/run-task.sh", "airgap:pipeline"], cwd=tree,
                         env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
                         keep=lambda line: line in closing)
    assert (code, kept) == (0, list(closing))


def test_the_driver_takes_no_key_and_adds_no_switch_that_weakens_a_step():
    source = (REPO / "scripts/gap/release_driver.py").read_text(encoding="utf-8")
    flags = set(re.findall(r'add_argument\("(--[a-z-]+)"', source))
    assert flags == {"--tag", "--remote", "--base-bundle", "--work-dir", "--rehearsal-dir", "--promote-dir",
                     "--rehearsal-namespace", "--prod-namespace", "--rehearsal-registry", "--prod-registry",
                     "--kube-context", "--promote"}
    # The only environment it sets is the stage declaration of the pipeline it starts; it reads
    # AIRGAP_WORKSPACE as bootstrap.sh does and nothing else.
    assert set(re.findall(r'"((?:GAP|AIRGAP|SNEAKERNET|CI|MFR)_[A-Z_]+)"', source)) == {
        "GAP_REHEARSAL_INSTALLED_WORKSPACE", "GAP_REHEARSAL_KUBE_CONTEXT", "GAP_PROMOTE_IDENTITY",
        "AIRGAP_WORKSPACE"}
    # Every step is one of the runbook's commands; pack gets no session or label argument.
    for forbidden in ("--session-dir", "--signed-label", "--skip-load", "--skip-ingest", "--dry-run",
                      "sign_vault", "vault-sign", "key-sign", "pack.sh"):
        assert forbidden not in source
