"""The standing-decisions mount of scripts/devkit/agents_vm.py under real rootless Podman.

Not collected by default: needs rootless Podman with a subuid range and a local image with
`sh` and `cat` named by MFR_PODMAN_IMAGE (never pulled), otherwise it skips, and a skip is
not a pass. Run after changing the decisions mount in agents_vm.py, with mfr-pytest under the
heavy lock. The container argv takes the mount and env from agents_vm.decisions_args and the
user mapping from agents_vm, as start does."""
from __future__ import annotations

import os
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest
from scripts.devkit import agents_vm as vm

SITE = """\
MFR_VM_AGENTS_USER=agents
MFR_VM_DNS=192.0.2.53
MFR_VM_GITLAB=192.0.2.10
MFR_VM_GITLAB_PORTS=443
MFR_VM_GITLAB_HOST=gitlab.site.example
MFR_VM_LITELLM=198.51.100.0/28
MFR_VM_LITELLM_PORTS=443
MFR_VM_LITELLM_BASE_URL=https://litellm.site.example/v1
MFR_VM_LLM_MODEL=site-reasoning
MFR_VM_BLOCKED=qdrant=203.0.113.6:6333 agent=203.0.113.7:8000 openshift-api=203.0.113.8:6443 \
internet=203.0.113.9:443 host-loopback=127.0.0.1:22 host-address=192.0.2.99:22
MFR_VM_KIT_IMAGE=localhost/qdrant-pdf-rag-devkit:testkey
MFR_VM_KIT_DIGEST=sha256:abababababababababababababababababababababababababababababababab
MFR_VM_WORK={work}
MFR_VM_DECISIONS={decisions}
MFR_VM_SIDE=/home/agents/side
MFR_VM_MIN_FREE_GIB=2
MFR_VM_GITLAB_REPO_URL=https://gitlab.site.example/group/project.git
MFR_VM_GITLAB_API=https://gitlab.site.example/api/v4
MFR_VM_GITLAB_PROJECT=group/project
"""


def _podman(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    done = subprocess.run(["podman", *args], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          timeout=120, check=False)
    if check:
        assert done.returncode == 0, done.stderr[-2000:]
    return done


@pytest.fixture
def image() -> str:
    if shutil.which("podman") is None or os.getuid() == 0:
        pytest.skip("rootless podman is not available")
    name = os.environ.get("MFR_PODMAN_IMAGE", "")
    if not name or _podman("image", "exists", name, check=False).returncode != 0:
        pytest.skip("MFR_PODMAN_IMAGE names no local image (never pulled here)")
    return name


def _site(tmp_path: Path, decisions: Path) -> vm.Site:
    path = tmp_path / "site.env"
    path.write_text(SITE.format(work=tmp_path / "work", decisions=decisions))
    return vm.load_site(path)


def _container(image: str, site: vm.Site) -> str:
    name = f"mfr-decisions-contract-{uuid.uuid4().hex[:12]}"
    _podman("run", "-d", "--rm", "--name", name, "--init", "--pull=never", "--network=none", "--memory=128m",
            "--cap-drop=all", "--security-opt=no-new-privileges", vm.USERNS, vm.RUN_USER,
            *vm.decisions_args(site), image, "sleep", "600")
    return name


def _read(name: str, path: Path) -> str:
    return _podman("exec", name, "cat", str(path)).stdout


def test_the_decisions_file_is_read_only_inside_and_only_in_place_edits_reach_it(image, tmp_path):
    decisions = tmp_path / "etc/standing-decisions.md"
    decisions.parent.mkdir()
    decisions.write_text("- 2026-12-01 first\n")
    site = _site(tmp_path, decisions)
    name = _container(image, site)
    try:
        env = _podman("exec", name, "sh", "-c", 'id -u; printf %s "$MFR_DECISIONS_FILE"').stdout.split()
        assert env == [str(vm.KIT_UID), str(decisions)]
        assert _read(name, decisions) == "- 2026-12-01 first\n"
        refused = _podman("exec", name, "sh", "-c", f"echo x >> {decisions}", check=False)
        assert refused.returncode != 0 and "Read-only file system" in refused.stderr
        # In place (open, truncate, write: cp, tee): the container sees the new text.
        with decisions.open("r+") as handle:
            handle.truncate(0)
            handle.write("- 2026-12-01 first\n- 2026-12-04 second\n")
        assert _read(name, decisions) == "- 2026-12-01 first\n- 2026-12-04 second\n"
        # Replaced by rename (sed -i, most editors' save): the bind mount keeps the old inode,
        # so the container never sees the change. Hence edit in place, or restart the container.
        replacement = decisions.with_name("standing-decisions.md.new")
        replacement.write_text("- 2026-12-05 third\n")
        replacement.replace(decisions)
        assert _read(name, decisions) == "- 2026-12-01 first\n- 2026-12-04 second\n"
        # What mfr-agent-workers detects it by: the inode it still sees has no links left.
        assert _podman("exec", name, "stat", "-c", "%h", str(decisions)).stdout.strip() == "0"
    finally:
        _podman("rm", "-f", "-t", "0", name, check=False)


def test_a_group_readable_file_the_agents_user_does_not_own_is_readable_inside(image, tmp_path):
    """The site file is root:agents 0640: readable through its group only. keep-id maps the
    agents user's group onto the container's gid 0, which the kit user runs as."""
    decisions = tmp_path / "etc/standing-decisions.md"
    decisions.parent.mkdir()
    decisions.write_text("- 2026-12-01 group\n")
    decisions.chmod(0o640)
    _podman("unshare", "chown", "1:0", str(decisions))  # another owner, the agents user's group
    assert decisions.stat().st_uid != os.getuid() and decisions.stat().st_gid == os.getgid()
    name = _container(image, _site(tmp_path, decisions))
    try:
        assert _read(name, decisions) == "- 2026-12-01 group\n"
    finally:
        _podman("rm", "-f", "-t", "0", name, check=False)
        _podman("unshare", "rm", "-f", str(decisions), check=False)
