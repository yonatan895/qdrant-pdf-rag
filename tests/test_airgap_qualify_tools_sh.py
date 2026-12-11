"""scripts/airgap/qualify_tools.sh: the site's one command for the tool-research qualification
(ADR-0017 D8). Hermetic: the cluster client is a recording fake, so each test proves which calls
ran: one exec of the module in the agent pod, or none."""

from __future__ import annotations

import json
import subprocess

import pytest

from tests.helpers_airgap import make_bin_tree, system_path, write_stub

NS = "site-ns"
FAKE_KC = r'''#!/usr/bin/env python3
import json, os, sys
with open(os.environ["FAKE_KC_LOG"], "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\n")
print('{"probe":"tools","check":"tools.summary","status":"fail"}')
sys.exit(int(os.environ.get("FAKE_KC_EXIT", "0")))
'''


@pytest.fixture
def tree(tmp_path):
    make_bin_tree(tmp_path, ["common.sh", "qualify_tools.sh"])
    for name in ("kubectl", "oc"):
        write_stub(tmp_path / "bin" / name, FAKE_KC)
    return tmp_path


def _run(tree, *args, **env):
    full = {"PATH": system_path(tree / "bin"), "NAMESPACE": NS,
            "FAKE_KC_LOG": str(tree / "calls.jsonl"), **env}
    return subprocess.run(["sh", str(tree / "scripts" / "airgap" / "qualify_tools.sh"), *args],
                          env=full, cwd=tree, capture_output=True, text=True, timeout=60,
                          check=False)


def _calls(tree):
    path = tree / "calls.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_it_execs_the_module_in_the_agent_pod_once_and_keeps_its_receipt_and_exit_code(tree):
    result = _run(tree, "--tools", "dataset_read", "--repeats", "5", "--calibration",
                  FAKE_KC_EXIT="1")
    assert result.returncode == 1, result.stderr
    assert result.stdout == '{"probe":"tools","check":"tools.summary","status":"fail"}\n'
    assert _calls(tree) == [["-n", NS, "exec", "deploy/rag-agent", "-c", "agent", "--", "python3",
                             "-m", "mainframe_rag.eval.tool_qualification", "--tools",
                             "dataset_read", "--repeats", "5", "--calibration"]]


def test_it_passes_every_qualified_tool_through_once_and_its_usage_names_each(tree):
    """The wrapper's case list and usage copy the tools the agent lets an operator list
    (config.TOOL_RESEARCH_QUALIFIED_TOOLS): a tool added there fails here until the wrapper takes it."""
    from mainframe_rag.config import TOOL_RESEARCH_QUALIFIED_TOOLS

    tools = ",".join(reversed(TOOL_RESEARCH_QUALIFIED_TOOLS))
    assert _run(tree, "--tools", tools).returncode == 0
    assert _calls(tree)[0][-2:] == ["--tools", tools]
    usage = _run(tree, "--help").stdout
    assert [tool for tool in TOOL_RESEARCH_QUALIFIED_TOOLS if tool not in usage] == []


@pytest.mark.parametrize("args", [["--tools", "dataset_read;id"], ["--tools", "read_file,read_file"],
                                  ["--tools", "splunk_search,splunk_search"], ["--tools", "read_file,"],
                                  ["--tools", "zos_read"], ["--repeats", "0"], ["--rows"]])
def test_an_argument_outside_its_grammar_is_refused_before_any_cluster_call(tree, args):
    result = _run(tree, *args)
    assert result.returncode == 2 and result.stderr.startswith("FAIL: ")
    assert _calls(tree) == []
