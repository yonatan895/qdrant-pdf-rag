"""Dev kit image contracts: every command the gap scripts call is in the built image, and the
runtime uid cannot change OpenCode's managed config or its kit plugin directory.

Checks KIT_COMMANDS against the image (test_devkit_kit.py checks the recipe). Needs Docker and
MFR_DEVKIT_IMAGE or the local devkit-pin.txt digest (never pulled), else it skips (not a pass).
Run after changing the kit's RPMs, tools, base or /etc/opencode, or when a gap script calls a new
command. The plugin-directory check fails on a kit pinned before that directory existed."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.helpers_devkit_commands import KIT_COMMANDS

REPO = Path(__file__).resolve().parent.parent
# The arbitrary non-root UID in group 0 that OpenShift restricted-v2 assigns (devkit.yml).
SMOKE_USER = "1000770000:0"


def _image() -> str:
    explicit = os.environ.get("MFR_DEVKIT_IMAGE")
    if explicit:
        return explicit
    digest = re.search(r"^digest: *(sha256:[0-9a-f]{64})$",
                       (REPO / "scripts/tools/devkit-pin.txt").read_text(encoding="utf-8"), re.MULTILINE)
    assert digest, "scripts/tools/devkit-pin.txt has no digest"
    return f"ghcr.io/yonatan895/qdrant-pdf-rag-devkit@{digest.group(1)}"


@pytest.fixture(scope="module")
def image() -> str:
    if shutil.which("docker") is None:
        pytest.skip("docker is not available")
    name = _image()
    if subprocess.run(["docker", "image", "inspect", name], capture_output=True, check=False).returncode != 0:
        pytest.skip(f"{name} is not present locally (never pulled here)")
    return name


@pytest.fixture(scope="module")
def resolved(image) -> dict[str, tuple[str, str]]:
    """{command: (path from `command -v` on the image's own PATH, owning RPM or '-')}."""
    probe = (
        'for c in "$@"; do p=$(command -v "$c" 2>/dev/null) || p=-; '
        'o=-; case "$p" in /*) o=$(rpm -qf --qf "%{NAME}" "$p" 2>/dev/null) || o=-;; esac; '
        'printf "%s\\t%s\\t%s\\n" "$c" "$p" "$o"; done')
    run = subprocess.run(["docker", "run", "--rm", "--network", "none", "--user", SMOKE_USER, image,
                          "sh", "-c", probe, "sh", *sorted(KIT_COMMANDS)],
                         capture_output=True, text=True, timeout=120, check=False)
    assert run.returncode == 0, run.stderr[-2000:]
    out: dict[str, tuple[str, str]] = {}
    for line in run.stdout.splitlines():
        name, path, owner = line.split("\t")
        out[name] = (path, owner)
    assert set(out) == set(KIT_COMMANDS)
    return out


def test_every_gap_command_is_on_the_kit_images_path(resolved):
    missing = sorted(name for name, (path, _) in resolved.items() if path == "-")
    assert missing == [], f"the kit image lacks commands the gap scripts call: {missing}"


def test_each_command_comes_from_its_recorded_provider(resolved):
    wrong = []
    for name, provider in sorted(KIT_COMMANDS.items()):
        path, owner = resolved[name]
        kind, _, detail = provider.partition(":")
        if kind == "rpm":
            ok = owner == detail
        elif kind in ("tool", "kit-bin"):
            ok = path == f"/usr/local/bin/{name}" and owner == "-"
        elif kind == "app-root":
            ok = path == f"/opt/app-root/bin/{name}"
        else:
            ok = False
        if not ok:
            wrong.append(f"{name}: recorded {provider}, image has {path} (rpm {owner})")
    assert wrong == []


# Each attempt as the runtime uid; "refused" unless the write took effect.
MANAGED_WRITES = r"""
for d in /etc/opencode /etc/opencode/plugins /etc/opencode/controller; do stat -c "%n %u:%g %a" "$d"; done
ls -A /etc/opencode/controller
try() { if sh -c "$2" 2>/dev/null; then echo "$1 written"; else echo "$1 refused"; fi; }
try plugin-file 'echo x > /etc/opencode/plugins/x.js'
try plugin-dir-rename 'mv /etc/opencode/plugins /etc/opencode/p2'
try plugin-dir-chmod 'chmod 0777 /etc/opencode/plugins'
try config-overwrite 'echo {} > /etc/opencode/opencode.json'
try config-rename 'mv /etc/opencode/opencode.json /etc/opencode/o2'
try controller-file 'mkdir -p /etc/opencode/controller/plugins'
try controller-rename 'mv /etc/opencode/controller /etc/opencode/c2'
"""


def test_the_runtime_uid_cannot_write_the_managed_config_or_the_kit_plugin_directory(image):
    # The managed policy loads plugins only from /etc/opencode/plugins (docs/agents-vm.md#required-settings);
    # the controller TUI looks only in the empty /etc/opencode/controller (docs/agents-vm.md#controller-plugins).
    run = subprocess.run(["docker", "run", "--rm", "--network", "none", "--user", SMOKE_USER, image,
                          "sh", "-c", MANAGED_WRITES], capture_output=True, text=True, timeout=120, check=False)
    assert run.returncode == 0, run.stderr[-2000:]
    assert run.stdout.splitlines() == [
        "/etc/opencode 0:0 755", "/etc/opencode/plugins 0:0 755", "/etc/opencode/controller 0:0 755",
        "plugin-file refused", "plugin-dir-rename refused", "plugin-dir-chmod refused",
        "config-overwrite refused", "config-rename refused", "controller-file refused", "controller-rename refused"]


# A worker run as the runtime uid, offline, against the stub model inside the container: it reaches the
# stub only through the managed config's provider, so this proves OpenCode reads that config.
WORKER_RUN = r"""
set -u
mkdir -p /tmp/h /tmp/r && cd /tmp/r
python3 -I /probe/helpers_opencode_stub.py 4010 /tmp/stub.jsonl /tmp/mode.json &
i=0; while [ ! -e /tmp/stub.jsonl.ready ] && [ $i -lt 100 ]; do sleep 0.1; i=$((i+1)); done
HOME=/tmp/h MFR_LLM_BASE_URL=http://127.0.0.1:4010/v1 MFR_LLM_MODEL=site-model \
  timeout 120 mfr-opencode run "Start now" >/tmp/run.log 2>&1
echo "rc=$?"
python3 -I -c 'import json, os; p = "/tmp/stub.jsonl"; rs = map(json.loads, open(p)) if os.path.exists(p) else []
print(json.dumps(sorted({(r["kind"], r["body"].get("model")) for r in rs if "body" in r})))'
"""


def test_a_worker_as_the_runtime_uid_runs_on_the_managed_config(image, tmp_path):
    secret = tmp_path / "key"
    secret.write_text("image-contract-not-a-key\n")
    secret.chmod(0o644)
    run = subprocess.run(["docker", "run", "--rm", "--network", "none", "--memory", "1g", "--user", SMOKE_USER,
                          "-v", f"{REPO / 'tests'}:/probe:ro", "-v", f"{secret}:/run/secrets/mfr-dev-litellm:ro",
                          image, "sh", "-c", WORKER_RUN], capture_output=True, text=True, timeout=300, check=False)
    lines = run.stdout.splitlines()
    assert lines[:1] == ["rc=0"], run.stdout[-2000:] + run.stderr[-2000:]
    assert ["primary", "site-model"] in json.loads(lines[-1]), lines
