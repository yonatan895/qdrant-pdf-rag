"""scripts/airgap/read_whole_probe.sh: one probe run in the agent pod, names refused first.

Hermetic: the cluster client is a recording fake that answers an exec with a fixed receipt."""

from __future__ import annotations

import json
import subprocess

import pytest

from tests.helpers_airgap import make_bin_tree, system_path, write_stub

FAKE_KC = r'''#!/usr/bin/env python3
import json, os, sys
with open(os.environ["FAKE_KC_LOG"], "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\n")
print('{"probe": "read_whole"}')
sys.exit(1)
'''


@pytest.fixture
def tree(tmp_path):
    make_bin_tree(tmp_path, ["common.sh", "read_whole_probe.sh"])
    for name in ("kubectl", "oc"):
        write_stub(tmp_path / "bin" / name, FAKE_KC)
    return tmp_path


def _run(tree, **env):
    full = {"PATH": system_path(tree / "bin"), "NAMESPACE": "site-ns", "FAKE_KC_LOG": str(tree / "calls.jsonl"),
            **env}
    done = subprocess.run(["sh", str(tree / "scripts" / "airgap" / "read_whole_probe.sh")], env=full, cwd=tree,
                          capture_output=True, text=True, timeout=60, check=False)
    log = tree / "calls.jsonl"
    return done, [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def test_one_exec_runs_the_probe_on_the_named_member_and_passes_its_receipt_and_exit_code(tree):
    done, calls = _run(tree, DOCUMENT="SITE-PROCLIB", MEMBER="IEASYM00")
    assert calls == [["-n", "site-ns", "exec", "deploy/rag-agent", "--", "python3", "-m",
                      "mainframe_rag.eval.read_whole_probe", "--document", "SITE-PROCLIB", "--member", "IEASYM00"]]
    assert (done.returncode, done.stdout) == (1, '{"probe": "read_whole"}\n')


@pytest.mark.parametrize("document", [pytest.param("a b; id", id="not-an-id"), pytest.param("A" * 129, id="too-long")])
def test_a_name_that_is_not_a_stored_id_is_refused_before_any_cluster_call(tree, document):
    done, calls = _run(tree, DOCUMENT=document)
    assert done.returncode != 0 and calls == [] and document not in done.stderr
