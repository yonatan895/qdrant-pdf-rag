"""The kit's search tools on the pinned OpenCode: grep and glob need ripgrep on PATH; uv stays offline.

Host-run, never collected by CI: runs the pinned OpenCode in the sandbox of helpers_opencode_sandbox.py
(user, net, mount and pid namespaces plus bwrap; a stub model; egress sinks). OpenCode's grep and glob
tools run ripgrep: `rg` on PATH, else ~/.local/share/opencode/bin/rg, else a download of ripgrep from
github.com. The kit installs the pinned ripgrep (images/devkit/agents/rg-pin.txt) on PATH.

Needs unshare, bwrap, MFR_OPENCODE_BIN naming the binary opencode-pin.txt pins and MFR_KIT_TOOLS_BIN
naming a directory with the pinned rg and uv (install_agent_tools.py's --bin-dir output); otherwise it
skips, and a skip is not a pass. Run it after changing the OpenCode, rg or uv pin:

    MFR_OPENCODE_BIN=/path/to/opencode MFR_KIT_TOOLS_BIN=/path/to/bin \\
        mfr-pytest -m 1500 <checkout> tests/opencode_search_contracts.py

Each proof has a control arm (no rg anywhere on PATH; uv allowed to fetch a Python) in which the same
calls fail or reach for the network, so a pass is never vacuous. Owner doc: docs/agents-vm.md#search-tools.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

import pytest

from tests import helpers_opencode_sandbox as oc

AGENTS = oc.REPO / "images/devkit/agents"
SEARCH_SCRIPT = [
    {"tool": "grep", "args": {"pattern": "NEEDLE_MARKER"}},
    {"tool": "glob", "args": {"pattern": "**/*.py"}},
]
# The host's own rg, which bwrap's read-only /usr would otherwise put on the sandbox's PATH.
HOST_RG = [p for p in ("/usr/bin/rg", "/usr/local/bin/rg") if Path(p).exists()]
# Where OpenCode keeps a ripgrep it downloaded itself.
OWN_RG = "home/.local/share/opencode/bin"
TOOLS_PATH = "/opt/tools:/opt/kit:/opt/oc:/usr/bin:/bin"


def _pinned_digest(pin: Path, field: str = "binary-sha256") -> str:
    found = re.search(rf"^{field}: *([0-9a-f]{{64}})$", pin.read_text(encoding="utf-8"), re.MULTILINE)
    assert found, f"{pin.name} has no {field}"
    return found.group(1)


@pytest.fixture(scope="module")
def binary() -> Path:
    why = oc.unavailable()
    if why:
        pytest.skip(f"OpenCode sandbox: {why}")
    path, why = oc.pinned_binary()
    if path is None:
        pytest.skip(f"OpenCode sandbox: {why}")
    return path


@pytest.fixture(scope="module")
def tools() -> Path:
    """MFR_KIT_TOOLS_BIN, when its rg and uv are the pinned binaries."""
    named = os.environ.get("MFR_KIT_TOOLS_BIN")
    if not named:
        pytest.skip("MFR_KIT_TOOLS_BIN names no directory of pinned kit tools")
    for tool in ("rg", "uv"):
        path = Path(named) / tool
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != _pinned_digest(
                AGENTS / f"{tool}-pin.txt"):
            pytest.skip(f"MFR_KIT_TOOLS_BIN/{tool} is not the binary pinned in {tool}-pin.txt")
    return Path(named)


def _sandbox(binary: Path, root: Path, tools: Path | None, *names: str) -> oc.Sandbox:
    """A sandbox with the host's rg hidden and, when tools is given, these kit tools on PATH."""
    sb = oc.Sandbox(root, binary)
    empty = root / "not-a-tool"
    empty.write_bytes(b"")
    empty.chmod(0o644)  # not executable, so no PATH lookup accepts it
    sb.binds += [(empty, path) for path in HOST_RG]
    if tools is not None:
        sb.binds += [(tools / name, f"/opt/tools/{name}") for name in names]
        sb.env["PATH"] = TOOLS_PATH
    return sb


def _search(binary: Path, root: Path, tools: Path | None) -> tuple[str, oc.Result, list[str]]:
    """(what `command -v rg` finds, the worker run, files OpenCode put in its own bin directory)."""
    sb = _sandbox(binary, root, tools, "rg")
    (sb.repo / "src").mkdir()
    (sb.repo / "src/needle.py").write_text('VALUE = "NEEDLE_MARKER"\n', encoding="utf-8")
    probe = sb.run('command -v rg || echo "no rg on PATH"', timeout=30)
    assert probe.rc == 0, probe.output
    sb.model(SEARCH_SCRIPT)
    result = sb.run()
    own = sb.work / OWN_RG
    return probe.output.split("probe-rc=")[0].strip(), result, sorted(p.name for p in own.iterdir()) if own.is_dir() else []


def test_the_pinned_opencode_embeds_the_ripgrep_archive_the_kit_pins(binary):
    # OpenCode downloads only an archive with this digest; the kit pins the same archive.
    assert _pinned_digest(AGENTS / "rg-pin.txt", "sha256").encode() in binary.read_bytes()


def test_grep_and_glob_fail_and_reach_for_github_without_rg_on_path(binary, tmp_path):
    found, result, own = _search(binary, tmp_path, None)
    assert found == "no rg on PATH"
    assert result.rc == 0, result.output
    assert [json.loads(r)["error"] for r in result.tool_results()] == [
        {"type": "unknown", "message": "ripgrep execution failed"}] * 2
    # The download attempt: github.com resolved, then a TLS connection to it.
    assert {s.get("qname") for s in result.sinks if s["sink"] == "dns"} == {"github.com"}
    assert {"sink": "tcp", "port": 443, "sni": "github.com"}.items() <= next(
        s for s in result.sinks if s["sink"] == "tcp").items()
    assert own == []


def test_grep_and_glob_answer_offline_with_the_pinned_rg_on_path(binary, tools, tmp_path):
    found, result, own = _search(binary, tmp_path, tools)
    assert found == "/opt/tools/rg"
    assert result.rc == 0, result.output
    assert result.tool_results() == [
        'Found 1 matches\n/work/repo/src/needle.py:\n  Line 1: VALUE = "NEEDLE_MARKER"\n',
        "/work/repo/src/needle.py"]
    assert result.sinks == []
    assert own == []


UV_OFFLINE = r"""
mkdir -p /tmp/empty
uv --version
uv venv /tmp/v >/dev/null 2>&1; echo "venv-rc=$?"
UV_OFFLINE=1 uv pip install --python /tmp/v/bin/python --no-index --find-links /tmp/empty nothing 2>&1
echo "install-rc=$?"
UV_PYTHON_DOWNLOADS=never uv venv --python 3.12 --python-preference only-managed /tmp/v2 2>&1; echo "never-rc=$?"
"""


def test_uv_works_offline_and_never_fetches_a_python_when_told_not_to(binary, tools, tmp_path):
    sb = _sandbox(binary, tmp_path / "kit", tools, "uv", "uvx")
    result = sb.run(UV_OFFLINE, timeout=120)
    out = result.output
    assert re.search(r"^uv 0\.13\.12 ", out, re.MULTILINE), out
    assert "venv-rc=0" in out and "install-rc=1" in out, out
    assert "nothing was not found in the provided package locations" in out, out
    assert "No interpreter found for Python 3.12" in out and "never-rc=2" in out, out
    assert result.sinks == []
    # Control: without UV_PYTHON_DOWNLOADS=never the same missing Python is fetched from the network.
    control = _sandbox(binary, tmp_path / "control", tools, "uv", "uvx").run(
        "uv venv --python 3.12 --python-preference only-managed /tmp/v2 2>&1; echo rc=$?", timeout=120)
    assert control.sinks, control.output
