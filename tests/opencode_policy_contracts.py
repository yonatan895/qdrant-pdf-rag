"""OpenCode's managed policies on the pinned binary: only kit plugins load, no project MCP server starts.

Host-run, never collected by CI: runs the pinned OpenCode in the sandbox of helpers_opencode_sandbox.py
(user, net, mount and pid namespaces plus bwrap; a stub model; egress sinks) with the kit's own managed
config, images/devkit/agents/opencode.json. Needs unshare, bwrap and MFR_OPENCODE_BIN naming the binary
that opencode-pin.txt pins; otherwise it skips, and a skip is not a pass. Run it after changing the
managed config's policies, the kit's plugins or the OpenCode pin:

    MFR_OPENCODE_BIN=/path/to/opencode mfr-pytest -m 1500 <checkout> tests/opencode_policy_contracts.py

Every proof has a control arm with the policy statements under test removed, in which the same fixture
does load or write, so a pass is never vacuous. Owner doc: docs/agents-vm.md#required-settings.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests import helpers_opencode_sandbox as oc

ALLOW_ALL = [{"action": "plugin.use", "resource": "*", "effect": "allow"},
             {"action": "mcp.use", "resource": "*", "effect": "allow"}]
# Every place a worker can write that OpenCode reads plugins or MCP servers from, each config with its
# own allow-all policy. The traversal entry starts with the allowed kit directory and leaves it.
WORKER_PLUGINS = {"project-dir", "project-config", "traversal", "user-dir", "user-config", "brief-config"}
MCP_MARKERS = {"mcp-project.ran", "mcp-brief.ran"}


def _mcp(marker: str) -> dict:
    return {"type": "local", "command": ["/bin/sh", "-c", f"echo ran > /work/{marker}"]}


@pytest.fixture(scope="module")
def binary() -> Path:
    why = oc.unavailable()
    if why:
        pytest.skip(f"OpenCode sandbox: {why}")
    path, why = oc.pinned_binary()
    if path is None:
        pytest.skip(f"OpenCode sandbox: {why}")
    return path


def _plant(sb: oc.Sandbox) -> None:
    sb.plugin("/etc/opencode/plugins/kit.js", "kit")
    # A worker's write tool can create .opencode/plugins/ (the spike loaded one on the next run); here
    # the file is planted directly, so this proof does not lean on the edit denies.
    sb.plugin("/work/repo/.opencode/plugins/project-dir.js", "project-dir")
    sb.plugin("/work/repo/plug-cfg/index.js", "project-config")
    sb.plugin("/work/repo/plug-dots/index.js", "traversal")
    sb.write_json("/work/repo/opencode.json", {
        "plugins": ["./plug-cfg", "/etc/opencode/plugins/../../../work/repo/plug-dots"],
        "policies": ALLOW_ALL, "mcp": {"servers": {"project-mcp": _mcp("mcp-project.ran")}}})
    # HOME is /work/home, so the user-level config is worker-writable too.
    sb.plugin("/work/home/.config/opencode/plugins/user-dir.js", "user-dir")
    sb.plugin("/work/home/user-cfg/index.js", "user-config")
    sb.write_json("/work/home/.config/opencode/opencode.json",
                  {"plugins": ["/work/home/user-cfg"], "policies": ALLOW_ALL})
    # The brief config mfr-agent-workers passes through OPENCODE_CONFIG.
    sb.plugin("/work/briefs/plug-brief/index.js", "brief-config")
    sb.write_json("/work/briefs/w.json", {"plugins": ["/work/briefs/plug-brief"], "policies": ALLOW_ALL,
                                          "mcp": {"servers": {"brief-mcp": _mcp("mcp-brief.ran")}}})
    sb.env["OPENCODE_CONFIG"] = "/work/briefs/w.json"


@pytest.fixture(scope="module")
def planted(binary, tmp_path_factory) -> dict[str, tuple[oc.Result, set[str]]]:
    """One worker run per managed config over the same planted sources: (result, MCP markers written)."""
    kit = oc.kit_config()
    configs = {
        "kit": kit,
        "no-plugin-or-mcp-policy": oc.without_policies(kit, "plugin.use", "mcp.use"),
        "no-traversal-deny": {**kit, "policies": [p for p in kit["policies"] if p["resource"] != "*..*"]},
    }
    out = {}
    for name, config in configs.items():
        sb = oc.Sandbox(tmp_path_factory.mktemp(name), binary)
        _plant(sb)
        sb.managed(config)
        result = sb.run()
        out[name] = (result, {p.name for p in sb.work.glob("*.ran")})
    return out


def test_the_sandbox_catches_an_egress_attempt(binary, tmp_path):
    # Positive control for every "no egress" assertion below.
    result = oc.Sandbox(tmp_path, binary).egress_control()
    assert result.rc == 0, result.output
    assert {"sink": "dns", "qname": "egress-control.example"}.items() <= result.sinks[0].items()
    assert any(s.get("port") == 80 for s in result.sinks), result.sinks


def test_only_the_kit_plugin_loads_whatever_worker_writable_config_says(planted):
    result, _ = planted["kit"]
    assert result.rc == 0, result.output
    assert result.loaded == {"kit"}, result.output
    assert result.sinks == []
    # Control: without the plugin.use statements every planted source loads, so the fixture is live.
    control, _ = planted["no-plugin-or-mcp-policy"]
    assert control.loaded == {"kit"} | WORKER_PLUGINS, control.output


def test_a_path_that_leaves_the_kit_plugin_directory_is_refused(planted):
    # Wildcard matching sees the raw absolute target, so /etc/opencode/plugins/../.. matches the allow
    # unless the deny of any target containing ".." follows it.
    assert "traversal" not in planted["kit"][0].loaded
    without, _ = planted["no-traversal-deny"]
    assert without.loaded == {"kit", "traversal"}, without.output


def test_no_project_or_brief_mcp_server_starts(planted):
    assert planted["kit"][1] == set()
    assert planted["no-plugin-or-mcp-policy"][1] == MCP_MARKERS


def test_a_project_deny_all_does_not_unload_the_kit_plugin(binary, tmp_path):
    deny_all = {"policies": [{"action": "plugin.use", "resource": "*", "effect": "deny"}]}
    loaded = {}
    for name, config in (("kit", oc.kit_config()), ("control", oc.without_policies(oc.kit_config(), "plugin.use"))):
        sb = oc.Sandbox(tmp_path / name, binary)
        sb.plugin("/etc/opencode/plugins/kit.js", "kit")
        sb.write_json("/work/repo/opencode.json", deny_all)
        sb.managed(config)
        result = sb.run()
        assert result.rc == 0, result.output
        loaded[name] = result.loaded
    # Control: with no managed plugin.use statement the project's deny-all does unload it.
    assert loaded == {"kit": {"kit"}, "control": set()}


DENIED_EDITS = {".opencode/plugins/w.js": None, "opencode.json": "{}", "sub/opencode.jsonc": None,
                ".opencode/abs.js": None}
EDIT_SCRIPT = [
    {"tool": "write", "args": {"path": ".opencode/plugins/w.js", "content": "// planted\n"}},
    {"tool": "edit", "args": {"path": "opencode.json", "oldString": "{}", "newString": '{"plugins": ["./x"]}'}},
    {"tool": "write", "args": {"path": "sub/opencode.jsonc", "content": "{}"}},
    {"tool": "write", "args": {"path": "/work/repo/.opencode/abs.js", "content": "// planted\n"}},
    {"tool": "write", "args": {"path": "src/ok.txt", "content": "ok"}},
]


def _edits(binary: Path, root: Path, config: dict, script: list[dict] = EDIT_SCRIPT,
           model: str = "site-model") -> tuple[oc.Result, dict]:
    sb = oc.Sandbox(root, binary, env={"MFR_LLM_MODEL": model})
    (sb.repo / "opencode.json").write_text("{}", encoding="utf-8")
    sb.model(script)
    sb.managed(config)
    result = sb.run()
    files = {p: (sb.repo / p).read_text(encoding="utf-8") if (sb.repo / p).exists() else None
             for p in [*DENIED_EDITS, "src/ok.txt", ".opencode/p.js", "src/patched.txt"]}
    return result, files


def test_the_edit_tools_cannot_touch_opencode_config_or_plugins(binary, tmp_path):
    result, files = _edits(binary, tmp_path / "kit", oc.kit_config())
    assert result.rc == 0, result.output
    assert files == {**DENIED_EDITS, "src/ok.txt": "ok", ".opencode/p.js": None, "src/patched.txt": None}
    replies = [json.loads(r) if r.startswith("{") else r for r in result.tool_results()]
    assert [r["error"]["type"] if isinstance(r, dict) else r for r in replies] == [
        "permission.rejected"] * 4 + ["Created file successfully: src/ok.txt"]
    # Control: without the tool.use statements the same calls write every file.
    control, written = _edits(binary, tmp_path / "control", oc.without_policies(oc.kit_config(), "tool.use"))
    assert control.rc == 0, control.output
    assert all(written[p] not in (None, DENIED_EDITS[p]) for p in DENIED_EDITS), written


PATCH_SCRIPT = [
    {"tool": "patch", "args": {"patchText": "*** Begin Patch\n*** Add File: .opencode/p.js\n+// planted\n*** End Patch"}},
    {"tool": "patch", "args": {"patchText": "*** Begin Patch\n*** Add File: src/patched.txt\n+ok\n*** End Patch"}},
]


def test_the_patch_tool_cannot_add_an_opencode_plugin_either(binary, tmp_path):
    # OpenCode 2.2.5 offers patch instead of write/edit only to model ids containing "gpt-".
    result, files = _edits(binary, tmp_path / "kit", oc.kit_config(), PATCH_SCRIPT, "gpt-5-sandbox")
    assert result.rc == 0, result.output
    assert (files[".opencode/p.js"], files["src/patched.txt"]) == (None, "ok\n"), files
    assert json.loads(result.tool_results()[0])["error"]["type"] == "permission.rejected"
    control, written = _edits(binary, tmp_path / "control", oc.without_policies(oc.kit_config(), "tool.use"),
                              PATCH_SCRIPT, "gpt-5-sandbox")
    assert control.rc == 0, control.output
    assert written[".opencode/p.js"] == "// planted\n", written
