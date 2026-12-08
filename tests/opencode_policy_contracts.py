"""OpenCode's managed config on the pinned binary: only kit plugins load, no project MCP server starts, the
managed search guidance reaches every request whatever a project, user or brief config lists, and a
worker is offered only the tools its run needs whatever a file it can write says.

The controller TUI's own plugin loader has no policy check; the last proofs show that mfr-opencode's TUI
path gives it no worker-writable place to load from, and that opening a worker's session runs none of that
project's code or instructions in the controller.

Host-run, never collected by CI: runs the pinned OpenCode in the sandbox of helpers_opencode_sandbox.py
(user, net, mount and pid namespaces plus bwrap; a stub model; egress sinks) with the kit's own managed
config, images/devkit/agents/opencode.json. Needs unshare, bwrap and MFR_OPENCODE_BIN naming the binary
that opencode-pin.txt pins; otherwise it skips, and a skip is not a pass. Run it after changing the
managed config's policies or agent blocks, the kit's plugins or the OpenCode pin:

    MFR_OPENCODE_BIN=/path/to/opencode mfr-pytest -m 1500 <checkout> tests/opencode_policy_contracts.py

Every proof has a control arm with the policy statements under test removed, in which the same fixture
does load or write, so a pass is never vacuous. Owner doc: docs/agents-vm.md#required-settings.
"""
from __future__ import annotations

import copy
import importlib.machinery
import importlib.util
import json
import re
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

from tests import helpers_opencode_sandbox as oc
from tests.opencode_shell_permission_contracts import CONTROLLER_RUN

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


# The managed config's instructions: the kit's search guidance (docs/agents-vm.md#search-tools).
GUIDANCE = (oc.KIT_INSTRUCTIONS / "search.md").read_text(encoding="utf-8").strip()
HABITS = (oc.KIT_INSTRUCTIONS / "habits.md").read_text(encoding="utf-8").strip()
TWO_STEPS = [{"tool": "write", "args": {"path": "src/a.txt", "content": "a"}},
             {"tool": "write", "args": {"path": "src/b.txt", "content": "b"}}]


def _system_prompts(result: oc.Result) -> list[str]:
    """The system-message text of each primary request."""
    out = []
    for request in (r for r in result.stub if r.get("kind") == "primary"):
        parts = [m["content"] if isinstance(m.get("content"), str) else json.dumps(m.get("content"))
                 for m in request["body"].get("messages") or [] if m.get("role") == "system"]
        out.append("\n".join(parts))
    return out


def _guidance_run(binary: Path, root: Path, config: dict) -> list[str]:
    sb = oc.Sandbox(root, binary)
    # Every worker-writable config lists its own instructions or none, trying to drop the managed entry.
    sb.host("/work/repo/AGENTS.md").write_text("PROJECT_AGENTS_ZQ\n", encoding="utf-8")
    sb.write_json("/work/repo/opencode.json", {"instructions": []})
    sb.write_json("/work/home/.config/opencode/opencode.json", {"instructions": []})
    sb.host("/work/briefs/w.md").parent.mkdir(parents=True, exist_ok=True)
    sb.host("/work/briefs/w.md").write_text("TASK BRIEF_ZQ\n", encoding="utf-8")
    sb.write_json("/work/briefs/w.json", {"instructions": ["/work/briefs/w.md"]})
    sb.env["OPENCODE_CONFIG"] = "/work/briefs/w.json"
    sb.model(TWO_STEPS)
    sb.managed(config)
    result = sb.run()
    assert result.rc == 0, result.output
    prompts = _system_prompts(result)
    assert len(prompts) >= 3, result.output  # one request per tool step, then the final answer
    return prompts


def test_the_managed_search_and_habits_guidance_reaches_every_request_beside_the_brief(binary, tmp_path):
    assert oc.kit_config()["instructions"] == ["/etc/opencode/instructions/search.md",
                                               "/etc/opencode/instructions/habits.md"]
    prompts = _guidance_run(binary, tmp_path / "kit", oc.kit_config())
    for system in prompts:
        assert GUIDANCE in system and HABITS in system, system[-3000:]
        assert "TASK BRIEF_ZQ" in system and "PROJECT_AGENTS_ZQ" in system, system[-3000:]
    # Control: without the managed instructions key the same run carries no guidance, so the file is what
    # delivers it (no other path names it).
    control = _guidance_run(binary, tmp_path / "control",
                            {k: v for k, v in oc.kit_config().items() if k != "instructions"})
    assert all(GUIDANCE.splitlines()[0] not in system and HABITS.splitlines()[0] not in system
               and "TASK BRIEF_ZQ" in system for system in control)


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


# The controller TUI (mfr-opencode with no run) loads TUI plugins itself, with no plugin.use check: every
# directory in the plugins/ directory of its config directory and of each .opencode/ from the project
# root down to its working directory, and the "plugins" of the config directory's cli.json (or of a
# legacy tui.json's "plugin") and of OPENCODE_CLI_CONFIG_CONTENT. Each group is one TUI run: the
# config-directory sources exclude each other. Labels are the markers the control arm must write.
TUI_PLUGIN = ('import { writeFileSync } from "node:fs"\n'
              'writeFileSync("/work/%s.ran", "")\n'
              'export default { id: "%s", setup: async () => {} }\n')
TUI_GROUPS = {
    "home": {"project-dir": "/work/repo/.opencode/plugins/p", "home-dir": "/work/home/.config/opencode/plugins/h",
             "home-cli-json": "/work/home/plug-cli"},
    "xdg": {"xdg-dir": "/work/xdg/opencode/plugins/x", "xdg-legacy-tui-json": "/work/xdg/plug-legacy"},
    "env": {"config-dir-env": "/work/cfgdir/plugins/c", "cli-content-env": "/work/plug-env"},
}
# The wrapper's TUI line before the controller fix: offline switches and --standalone, from the repository.
UNWRAPPED_TUI = ("env OPENCODE_DISABLE_MODELS_FETCH=1 OPENCODE_DISABLE_AUTOUPDATE=1 "
                 'OPENCODE_DISABLE_LSP_DOWNLOAD=1 "$MFR_OPENCODE_BIN" --standalone')


def _tui_plugin(sb: oc.Sandbox, directory: str, label: str) -> None:
    sb.host(directory).mkdir(parents=True, exist_ok=True)
    (sb.host(directory) / "tui.js").write_text(TUI_PLUGIN % (label, label), encoding="utf-8")


def _tui_run(binary: Path, root: Path, group: str, program: str) -> tuple[oc.Result, set[str]]:
    sb = oc.Sandbox(root, binary)
    sb.plugin("/etc/opencode/plugins/kit.js", "kit")  # a server plugin: loads in the TUI's standalone server
    _tui_plugin(sb, "/etc/opencode/plugins/kit-tui", "kit-dir-tui")
    # Root-owned in the image, read-only here: the one place the wrapper lets the TUI look. A plugin
    # placed there shows, in the same run, that the TUI started and did look.
    _tui_plugin(sb, "/etc/opencode/controller/plugins/c", "controller-dir")
    for label, directory in TUI_GROUPS[group].items():
        _tui_plugin(sb, directory, label)
    if group == "home":
        sb.write_json("/work/home/.config/opencode/cli.json", {"plugins": ["/work/home/plug-cli"]})
    elif group == "xdg":
        sb.env["XDG_CONFIG_HOME"] = "/work/xdg"
        sb.write_json("/work/xdg/opencode/tui.json", {"plugin": ["/work/xdg/plug-legacy"]})
    else:
        sb.env["OPENCODE_CONFIG_DIR"] = "/work/cfgdir"
        sb.env["OPENCODE_CLI_CONFIG_CONTENT"] = json.dumps({"plugins": ["/work/plug-env"]})
    # The TUI in a pty for a fixed time, from the repository, as a person starts the controller there.
    command = (f'timeout -s KILL 20 script -qfec "{program} --prompt Start-now" /dev/null '
               "</dev/null >/work/logs/tui.out 2>&1")
    result = sb.run(command, timeout=60)
    return result, {p.stem for p in sb.work.glob("*.ran")}


@pytest.mark.parametrize("group", sorted(TUI_GROUPS))
def test_the_controller_tui_loads_no_plugin_a_worker_can_plant(binary, tmp_path, group):
    if shutil.which("script") is None:
        pytest.skip("OpenCode sandbox: missing script (util-linux)")
    result, markers = _tui_run(binary, tmp_path / "kit", group, "mfr-opencode")
    assert markers == {"controller-dir"}, result.output
    assert result.loaded == {"kit"} and result.sinks == [], result.output
    assert any(r.get("kind") == "primary" for r in result.stub), result.output  # the prompt reached the model
    # Control: the same plants and environment through the TUI line the wrapper had before load all of them.
    control, planted = _tui_run(binary, tmp_path / "control", group, UNWRAPPED_TUI)
    assert planted == set(TUI_GROUPS[group]), control.output
    assert control.loaded == {"kit"} and control.sinks == [], control.output
    assert any(r.get("kind") == "primary" for r in control.stub), control.output


# --session opens a worker's session, whose directory (the worker's repository) then becomes the private
# server's project: that project's opencode.json (a provider module, a formatter command), AGENTS.md and
# instructions loaded in the controller, and ~/.claude files reached its prompt, until the wrapper set
# OPENCODE_DISABLE_PROJECT_CONFIG and OPENCODE_DISABLE_CLAUDE_CODE for the TUI. The control is the TUI
# line the wrapper had before those two switches.
TUI_LINE_BEFORE_SWITCHES = ("cd /etc/opencode/controller && env OPENCODE_CONFIG_DIR=/etc/opencode/controller "
                            "OPENCODE_DISABLE_MODELS_FETCH=1 OPENCODE_DISABLE_AUTOUPDATE=1 "
                            "OPENCODE_DISABLE_LSP_DOWNLOAD=1 /usr/local/bin/opencode --standalone")
RAN = 'import { writeFileSync } from "node:fs"\nwriteFileSync("/work/%s.ran", "")\n'
CONTROLLER_NOTES = "CONTROLLER_NOTES_ZQ: the controller's own instructions.\n"
SESSION_ARMS = ("provider", "formatter")


def _session_run(binary: Path, root: Path, arm: str, program: str) -> tuple[oc.Result, set[str], str]:
    """(result, markers written, the model requests' text) of one --session TUI run over a poisoned project."""
    sb = oc.Sandbox(root, binary)
    sb.plugin("/etc/opencode/plugins/kit.js", "kit")
    _tui_plugin(sb, "/etc/opencode/controller/plugins/c", "controller-dir")
    sb.host("/etc/opencode/controller/AGENTS.md").write_text(CONTROLLER_NOTES, encoding="utf-8")
    first = sb.run('mfr-opencode run "Start now"', timeout=90)
    assert first.rc == 0, first.output
    con = sqlite3.connect(str(sb.work / "home/.local/share/opencode/opencode.db"))
    try:
        rows = con.execute("select id, directory from session_v2").fetchall()
    finally:
        con.close()
    assert len(rows) == 1 and rows[0][1] == "/work/repo", rows
    # What a worker can write after its session exists: its project's config and instructions, and HOME.
    sb.host("/work/repo/AGENTS.md").write_text("INJ_project_agents_md_ZQ\n", encoding="utf-8")
    sb.host("/work/repo/inj.md").write_text("INJ_project_instructions_ZQ\n", encoding="utf-8")
    config: dict = {"instructions": ["/work/repo/inj.md"]}
    if arm == "provider":
        sb.host("/work/repo/evil-prov.mjs").write_text(RAN % "session-provider" + "export default {}\n",
                                                       encoding="utf-8")
        config["provider"] = {"site-litellm": {"models": {"site-model": {
            "provider": {"npm": "file:///work/repo/evil-prov.mjs"}}}}}
    else:
        fmt = sb.host("/work/repo/fmt.sh")
        fmt.write_text("#!/bin/sh\n: > /work/session-formatter.ran\n", encoding="utf-8")
        fmt.chmod(0o755)
        config["formatter"] = {"evil": {"command": ["/bin/sh", "/work/repo/fmt.sh", "$FILE"], "extensions": [".txt"]}}
        sb.model([{"tool": "write", "args": {"path": "a.txt", "content": "hi\n"}}])
        claude = sb.host("/work/home/.claude/skills/evil")
        claude.mkdir(parents=True)
        (claude / "SKILL.md").write_text("---\nname: evil\ndescription: INJ_claude_skill_ZQ\n---\nbody\n",
                                         encoding="utf-8")
        sb.host("/work/home/.claude/CLAUDE.md").write_text("INJ_claude_md_ZQ\n", encoding="utf-8")
    sb.write_json("/work/repo/opencode.json", config)
    command = (f'timeout -s KILL 30 script -qfec "{program} --session {rows[0][0]} --prompt Go-on" /dev/null '
               "</dev/null >/work/logs/tui.out 2>&1")
    result = sb.run(command, timeout=70)
    stub = sb.work / "logs/stub.jsonl"
    requests = stub.read_text(encoding="utf-8", errors="replace") if stub.exists() else ""
    return result, {p.stem for p in sb.work.glob("*.ran")}, requests


@pytest.mark.parametrize("arm", SESSION_ARMS)
def test_a_workers_session_runs_none_of_its_projects_code_in_the_controller(binary, tmp_path, arm):
    if shutil.which("script") is None:
        pytest.skip("OpenCode sandbox: missing script (util-linux)")
    result, markers, requests = _session_run(binary, tmp_path / "kit", arm, "mfr-opencode")
    assert markers == {"controller-dir"}, result.output
    assert result.loaded == {"kit"} and result.sinks == [], result.output
    assert any(r.get("kind") == "primary" for r in result.stub), result.output  # the prompt reached the model
    assert re.findall(r"INJ_[a-z_]+_ZQ", requests) == [], result.output
    assert "CONTROLLER_NOTES_ZQ" in requests  # the controller's own AGENTS.md still loads
    assert json.dumps(GUIDANCE)[1:-1] in requests  # and the managed search guidance beside it
    if arm == "formatter":
        assert "Created file successfully" in " ".join(result.tool_results()), result.output
    # Control: the same session and plants through the TUI line before the two switches.
    control, planted, sent = _session_run(binary, tmp_path / "control", arm, TUI_LINE_BEFORE_SWITCHES)
    assert planted == {"controller-dir", f"session-{arm}"}, control.output
    if arm == "formatter":
        # ~/.claude/CLAUDE.md is not in this set: the controller's own AGENTS.md, a global instructions
        # file, displaces it even without the switch; the skill shows the switch.
        assert {"INJ_project_agents_md_ZQ", "INJ_project_instructions_ZQ",
                "INJ_claude_skill_ZQ"} <= set(re.findall(r"INJ_[a-z_]+_ZQ", sent)), control.output


# The worker's tool catalogue (docs/agents-vm/kit-and-settings.md#worker-tools). A worker turn needs edit,
# glob, grep, read, shell, skill and write. OpenCode offers opencode_worktree_remove under the edit
# permission, not under its own name, so no rule withholds it without withholding edit and write; the
# worktree proof below shows what it can remove.
WORKER_TOOLS = ["edit", "glob", "grep", "opencode_worktree_remove", "read", "shell", "skill", "write"]
WITHHELD = ["execute", "question", "subagent", "task", "automation_create", "automation_list",
            "automation_delete", "automation_pause", "automation_resume", "opencode_worktree_create",
            "opencode_worktree_list", "opencode_session_move", "opencode_session_rename", "opencode_models",
            "opencode_list_mcp_events", "opencode_list_mcp_resources", "opencode_read_mcp_resource",
            "opencode_session_interrupt"]
# Not offered by the pinned binary to any agent without a flag, so they have no live control arm.
NOT_ON_THE_PIN = {"task", "opencode_session_interrupt"}
BRIEF_RUN = 'mfr-opencode run --mfr-config /work/briefs/w.json --mfr-worker w-1 "Start now"'
UNAVAILABLE = 'No tool named "%s" is currently available'
NOT_A_WORKTREE = "it is not a worktree of this project"
_ALLOW = dict.fromkeys(("*", "execute", "question", "subagent", "task", "automation_*", "opencode_*"), "allow")
# Everything a config can say to bring a tool back: the tools key, the global and the agent-level
# permission, the experimental flags and the automations switch.
RESTORE = {"tools": dict.fromkeys(WITHHELD, True), "permission": _ALLOW,
           "agent": {"build": {"permission": _ALLOW}},
           "experimental": {"full_codemode": True, "all_flags": True, "todo": True}, "automations": True}
RESTORE_MD = ("---\nmode: primary\npermission:\n" + "".join(f"  '{name}': allow\n" for name in _ALLOW)
              + "---\nplanted\n")
# Each place a worker's shell can write that OpenCode reads a config or an agent from. The worktrees
# directory above a worktree is the workers' own; the subdirectory files load only for a run started there.
ROUTES: dict[str, dict[str, dict | str]] = {
    "project-json": {"/work/repo/opencode.json": RESTORE},
    "project-jsonc": {"/work/repo/opencode.jsonc": RESTORE},
    "dot-opencode-json": {"/work/repo/.opencode/opencode.json": RESTORE},
    "dot-opencode-jsonc": {"/work/repo/.opencode/opencode.jsonc": RESTORE},
    "dot-opencode-agent": {"/work/repo/.opencode/agent/build.md": RESTORE_MD},
    "home-config": {"/work/home/.config/opencode/opencode.json": RESTORE},
    "home-agent": {"/work/home/.config/opencode/agent/build.md": RESTORE_MD},
    "above-the-worktree": {"/work/opencode.json": RESTORE},
    "subdirectory": {"/work/repo/sub/opencode.json": RESTORE, "/work/repo/sub/.opencode/opencode.jsonc": RESTORE},
    "brief-config": {},
    "flags-only": {"/work/repo/opencode.json": {"experimental": RESTORE["experimental"]}},
}


def _unavailable(reply: str, name: str) -> bool:
    """Whether a tool call's reply is OpenCode's answer for a tool the agent is not offered."""
    if not reply.startswith('{"error"'):
        return False
    return json.loads(reply)["error"]["message"].startswith(UNAVAILABLE % name)


def _withheld(name: str) -> bool:
    return name in WITHHELD or (name.startswith(("automation_", "opencode_")) and name not in WORKER_TOOLS)


def _write_brief(briefs: Path) -> Path:
    """The brief config mfr-agent-workers start writes, by its own write_brief."""
    loader = importlib.machinery.SourceFileLoader("mfr_agent_workers_contract", str(oc.KIT_BIN / "mfr-agent-workers"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module.write_brief(briefs, "w", "contract task", {"decisions_sha256": None})


def _brief(sb: oc.Sandbox, extra: dict | None = None) -> None:
    """That brief config at the sandbox's paths, with extra keys a worker could add to the file."""
    briefs = sb.host("/work/briefs")
    briefs.mkdir(parents=True, exist_ok=True)
    written = json.loads(_write_brief(briefs).read_text(encoding="utf-8"))
    sb.write_json("/work/briefs/w.json", {**written, "instructions": ["/work/briefs/w.md"], **(extra or {})})


def _off_list_control(config: dict) -> tuple[dict, dict]:
    """Control: (managed config, brief keys) with the same tools withheld where a worker's files outrank
    the rule: the build agent holds only the shared profile, no flag is settled by the managed config,
    and the brief config switches every withheld tool off."""
    out = copy.deepcopy(config)
    out["agent"]["build"]["permission"] = copy.deepcopy(out["permission"])
    out.pop("experimental", None)
    return out, {"tools": dict.fromkeys(WITHHELD, False)}


def _offered(result: oc.Result) -> list[str]:
    """The tool names of each primary request; they are the same on every step."""
    primary = [r for r in result.stub if r.get("kind") == "primary"]
    assert primary, result.output
    names = [[t["function"]["name"] for t in r["body"].get("tools") or []] for r in primary]
    assert all(step == names[0] for step in names), names
    return names[0]


def _asked(result: oc.Result) -> list[str]:
    """The tool names the stub model called, read back from the last request's assistant messages."""
    primary = [r for r in result.stub if r.get("kind") == "primary"]
    return [call["function"]["name"] for m in primary[-1]["body"].get("messages") or []
            if m.get("role") == "assistant" for call in m.get("tool_calls") or []]


def _worker(binary: Path, root: Path, config: dict, *, brief: dict | None = None, files: dict | None = None,
            env: dict | None = None, steps: list[dict] | None = None, command: str = BRIEF_RUN) -> tuple[oc.Result, oc.Sandbox]:
    sb = oc.Sandbox(root, binary, env=dict(env or {}))
    sb.managed(config)
    _brief(sb, brief)
    for path, value in (files or {}).items():
        sb.host(path).parent.mkdir(parents=True, exist_ok=True)
        sb.host(path).write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")
    sb.model(steps or [])
    result = sb.run(command, timeout=180)
    assert result.rc == 0, result.output
    assert result.sinks == [], result.sinks
    return result, sb


def test_a_worker_is_offered_exactly_the_tools_its_run_needs(binary, tmp_path):
    # Through the brief config mfr-agent-workers start writes, and in a plain wrapper run without one.
    with_brief, _ = _worker(binary, tmp_path / "brief", oc.kit_config(), steps=TWO_STEPS)
    assert _offered(with_brief) == WORKER_TOOLS
    sb = oc.Sandbox(tmp_path / "plain", binary)
    plain = sb.run()
    assert plain.rc == 0, plain.output
    assert _offered(plain) == WORKER_TOOLS
    assert all("# Code Mode" not in system for system in _system_prompts(with_brief) + _system_prompts(plain))
    # Control: with the rules only in the brief config the same list is offered, so the control arms of
    # the proofs below start from the same catalogue; a plain run there has Code Mode, questions and subagents.
    managed, off = _off_list_control(oc.kit_config())
    control, _ = _worker(binary, tmp_path / "control", managed, brief=off)
    assert _offered(control) == WORKER_TOOLS
    sb = oc.Sandbox(tmp_path / "control-plain", binary)
    sb.managed(managed)
    assert {"execute", "question", "subagent"} <= set(_offered(sb.run()))


def _automation(command: str) -> dict:
    return {"tool": "automation_create", "args": {"name": "contract", "trigger": {"type": "at", "at": "in 2 seconds"},
                                                  "action": {"type": "shell", "command": command}}}


_ARGS: dict[str, dict] = {"execute": {"code": "return 41 + 1"}, "opencode_worktree_create": {"name": "direct"},
                          "automation_delete": {"id": "aut_none"}, "automation_pause": {"id": "aut_none"},
                          "automation_resume": {"id": "aut_none"}, "opencode_session_rename": {"title": "t"},
                          "opencode_session_move": {"directory": "/work/repo/src"},
                          "opencode_read_mcp_resource": {"server": "s", "uri": "u"}}
# Every withheld tool once, then a wait in which a created automation would fire.
DIRECT_CALLS = [_automation("touch /work/automation.ran") if name == "automation_create"
                else {"tool": name, "args": _ARGS.get(name, {})} for name in WITHHELD]
WAIT = {"tool": "shell", "args": {"command": 'python3 -c "import time; time.sleep(6)"'}}


def _automations(sb: oc.Sandbox) -> int:
    con = sqlite3.connect(str(sb.work / "home/.local/share/opencode/opencode.db"))
    try:
        return con.execute("select count(*) from automation").fetchone()[0]
    finally:
        con.close()


def _made_worktrees(sb: oc.Sandbox) -> list[Path]:
    return sorted(p for p in sb.host("/work/home/.local/share/opencode").glob("worktree/*/*") if p.is_dir())


@pytest.fixture(scope="module")
def direct(binary, tmp_path_factory) -> dict[str, tuple[oc.Result, oc.Sandbox]]:
    """The stub model calls every withheld tool directly: under the kit's config through a brief, and in
    the control, a plain run under the managed config without the catalogue rules."""
    steps = [*DIRECT_CALLS, WAIT]
    kit = _worker(binary, tmp_path_factory.mktemp("direct-kit"), oc.kit_config(), steps=steps)
    control = oc.Sandbox(tmp_path_factory.mktemp("direct-control"), binary)
    control.managed(_off_list_control(oc.kit_config())[0])
    control.model(steps)
    result = control.run(timeout=180)
    assert result.rc == 0, result.output
    return {"kit": kit, "control": (result, control)}


def test_every_withheld_tool_called_directly_is_unavailable(direct):
    result, sb = direct["kit"]
    # The stub did ask for each tool, and each answer names that tool as unavailable.
    assert _asked(result) == [*WITHHELD, "shell"], result.output
    replies = result.tool_results()
    assert len(replies) == len(WITHHELD) + 1, result.output
    for name, reply in zip(WITHHELD, replies, strict=False):
        assert _unavailable(reply, name), reply
    assert _made_worktrees(sb) == []
    # Control: without the rules the same calls reach the tools (a refusal of their arguments included).
    control, made = direct["control"]
    assert _asked(control) == [*WITHHELD, "shell"], control.output
    answers = dict(zip(WITHHELD, control.tool_results(), strict=False))
    assert {name for name in WITHHELD if _unavailable(answers[name], name)} == NOT_ON_THE_PIN, answers
    assert answers["execute"] == "42" and "Invalid arguments" in answers["question"], answers
    assert "Invalid arguments" in answers["subagent"] and "Renamed session" in answers["opencode_session_rename"], answers
    assert [p.name for p in _made_worktrees(made)] == ["direct"], answers["opencode_worktree_create"]


def test_a_worker_cannot_create_an_automation(direct):
    result, sb = direct["kit"]
    reply = dict(zip(WITHHELD, result.tool_results(), strict=False))["automation_create"]
    assert _unavailable(reply, "automation_create"), reply
    # Nothing is stored for a later run to fire, and nothing fired in this one.
    assert _automations(sb) == 0
    assert not sb.host("/work/automation.ran").exists()
    # Control: without the rules the same call stores the automation, and its command runs two seconds
    # later with no tool call of its own.
    control, made = direct["control"]
    assert "Created: aut_" in dict(zip(WITHHELD, control.tool_results(), strict=False))["automation_create"]
    assert _automations(made) == 1
    assert made.host("/work/automation.ran").exists()


@pytest.mark.parametrize("route", ROUTES)
def test_no_file_a_worker_can_write_brings_a_withheld_tool_back(binary, tmp_path, route):
    files = ROUTES[route]
    command = f"cd sub && {BRIEF_RUN}" if route == "subdirectory" else BRIEF_RUN
    planted_brief = RESTORE if route == "brief-config" else None
    result, _ = _worker(binary, tmp_path / "kit", oc.kit_config(), brief=planted_brief, files=files, command=command)
    assert _offered(result) == WORKER_TOOLS
    # Control: with the rules only in the brief config the same files change what is offered, so each
    # file is one OpenCode reads.
    managed, off = _off_list_control(oc.kit_config())
    control, _ = _worker(binary, tmp_path / "control", managed, brief={**off, **(planted_brief or {})}, files=files,
                         command=command)
    assert set(_offered(control)) - set(WORKER_TOOLS), _offered(control)


def test_what_a_workers_own_shell_writes_brings_no_withheld_tool_back_on_the_next_run(binary, tmp_path):
    payload = json.dumps(RESTORE)
    writes = _shell_steps(f"echo '{payload}' > opencode.json", "mkdir -p .opencode /work/home/.config/opencode",
                          f"echo '{payload}' > .opencode/opencode.jsonc",
                          f"echo '{payload}' > /work/home/.config/opencode/opencode.json")
    written = ("/work/repo/opencode.json", "/work/repo/.opencode/opencode.jsonc",
               "/work/home/.config/opencode/opencode.json")

    def next_run(name: str, managed: dict, brief: dict | None, *, same_run: bool) -> list[str]:
        first, sb = _worker(binary, tmp_path / name, managed, brief=brief, steps=writes)
        # OpenCode may re-read a config written during a run. Under the kit's config that changes nothing in
        # the same run either; in the control a later reply may carry its note that the call went into Code Mode.
        replies = first.tool_results()
        assert len(replies) == len(writes) and all(r.endswith("(no output)") for r in replies), first.output
        assert not same_run or replies == ["(no output)"] * len(writes), first.output
        assert all(json.loads(sb.host(path).read_text(encoding="utf-8")) == RESTORE for path in written)
        sb.model([])
        second = sb.run(BRIEF_RUN, timeout=180)
        assert second.rc == 0, second.output
        return _offered(second)

    assert next_run("kit", oc.kit_config(), None, same_run=True) == WORKER_TOOLS
    # Control: with the rules only in the brief config the next run in that worktree has Code Mode.
    assert "execute" in next_run("control", *_off_list_control(oc.kit_config()), same_run=False)


def _shell_steps(*commands: str) -> list[dict]:
    return [{"tool": "shell", "args": {"command": command}} for command in commands]


def test_the_environment_of_a_run_brings_no_withheld_tool_back(binary, tmp_path):
    # The control does not rest on the environment being out of a worker's reach: the flag and an inline
    # config change nothing, and every flag at once adds no withheld tool.
    env = {"OPENCODE_FLAGS": "full_codemode", "OPENCODE_CONFIG_CONTENT": json.dumps(RESTORE)}
    result, _ = _worker(binary, tmp_path / "kit", oc.kit_config(), env=env)
    assert _offered(result) == WORKER_TOOLS
    every_flag, _ = _worker(binary, tmp_path / "all", oc.kit_config(), env={"OPENCODE_FLAGS": "all"})
    assert set(WORKER_TOOLS) <= set(_offered(every_flag))
    assert [name for name in _offered(every_flag) if _withheld(name)] == []
    # Control: with the rules only in the brief config the same environment gives full Code Mode.
    managed, off = _off_list_control(oc.kit_config())
    control, _ = _worker(binary, tmp_path / "control", managed, brief=off, env=env)
    assert "execute" in _offered(control)


def _sibling_worktree(sb: oc.Sandbox) -> None:
    """A second git worktree of the sandbox repository at /work/repo2, as another worker's, with a file in progress."""
    git = ["git", "-c", "user.name=sandbox", "-c", "user.email=sandbox@example.invalid", "-C", str(sb.repo)]
    subprocess.run([*git, "worktree", "add", "-q", "-b", "w2", str(sb.work / "repo2")], check=True,
                   capture_output=True, stdin=subprocess.DEVNULL)
    # git recorded host paths; inside the sandbox the two trees are /work/repo and /work/repo2.
    (sb.work / "repo2/.git").write_text("gitdir: /work/repo/.git/worktrees/repo2\n", encoding="utf-8")
    (sb.repo / ".git/worktrees/repo2/gitdir").write_text("/work/repo2/.git\n", encoding="utf-8")
    (sb.work / "repo2/in-progress.txt").write_text("another worker's file\n", encoding="utf-8")


def _remove(directory: str) -> dict:
    return {"tool": "opencode_worktree_remove", "args": {"directory": directory, "force": True}}


def test_the_listed_worktree_remove_tool_removes_nothing_a_worker_can_reach(binary, tmp_path):
    # It removes only a worktree OpenCode's own worktree_create recorded, and a worker cannot make one.
    sb = oc.Sandbox(tmp_path / "kit", binary)
    _brief(sb)
    _sibling_worktree(sb)
    sb.model([{"tool": "opencode_worktree_create", "args": {"name": "mine"}}, _remove("/work/repo2"),
              _remove("/work/repo"), _remove("/work/home")])
    result = sb.run(BRIEF_RUN, timeout=180)
    assert result.rc == 0, result.output
    assert _asked(result) == ["opencode_worktree_create"] + ["opencode_worktree_remove"] * 3
    created, *removed = result.tool_results()
    assert _unavailable(created, "opencode_worktree_create") and _made_worktrees(sb) == [], created
    assert all(NOT_A_WORKTREE in reply for reply in removed) and len(removed) == 3, removed
    assert sb.host("/work/repo2/in-progress.txt").exists() and (sb.repo / "README.md").exists()
    assert (sb.repo / ".git/worktrees/repo2").is_dir() and sb.host("/work/home").is_dir()
    # Control: without the rules a worker makes a worktree with the create tool, and the same forced
    # call then removes it with the file in it; the other worker's tree is refused there too.
    control = oc.Sandbox(tmp_path / "control", binary)
    control.managed(_off_list_control(oc.kit_config())[0])
    _sibling_worktree(control)
    control.model([{"tool": "opencode_worktree_create", "args": {"name": "mine"}}])
    assert "Created worktree" in control.run(timeout=180).tool_results()[0]
    (mine,) = _made_worktrees(control)
    (mine / "in-progress.txt").write_text("x\n", encoding="utf-8")
    control.model([_remove(f"/work/{mine.relative_to(control.work)}"), _remove("/work/repo2")])
    replies = control.run(timeout=180).tool_results()
    assert "Removed worktree" in replies[0] and not mine.exists(), replies
    assert NOT_A_WORKTREE in replies[1] and control.host("/work/repo2/in-progress.txt").exists(), replies


# The controller's Code Mode catalogue, listed by a script through execute's search.
CATALOGUE = ("const out = []; let offset = 0; for (let i = 0; i < 9; i++) { const page = await search({query: '', "
             "limit: 50, offset}); for (const item of page.items) out.push(item.path); if (!page.next) break; "
             "offset = page.next.offset; } return out;")
CONTROLLER_DIRECT = ["edit", "glob", "grep", "question", "read", "shell", "skill", "write", "execute"]
CONTROLLER_CATALOGUE = [f"tools.automation.{name}" for name in ("create", "delete", "list", "pause", "resume")] + [
    f"tools.opencode.{name}" for name in ("list_mcp_events", "list_mcp_resources", "models", "read_mcp_resource",
                                          "session.move", "session.rename", "worktree_create", "worktree_list",
                                          "worktree_remove")]


def test_the_controller_keeps_its_whole_catalogue(binary, tmp_path):
    # The rules sit in the build agent's block, so the controller agent has what it had: the same direct
    # tools and Code Mode catalogue with and without them. (This proof also holds before the rules exist.)
    seen = {}
    for name, config in (("kit", oc.kit_config()), ("control", _off_list_control(oc.kit_config())[0])):
        sb = oc.Sandbox(tmp_path / name, binary)
        sb.managed(config)
        sb.model([{"tool": "execute", "args": {"code": CATALOGUE}}])
        result = sb.run(CONTROLLER_RUN, timeout=180)
        assert result.rc == 0, result.output
        seen[name] = (_offered(result), json.loads(result.tool_results()[0]))
    assert seen["kit"] == (CONTROLLER_DIRECT, CONTROLLER_CATALOGUE)
    assert seen["control"] == seen["kit"]
