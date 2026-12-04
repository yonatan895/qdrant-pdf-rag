"""Prune's crash matrix (docs/agents-vm.md#retention-and-disk): prune SIGKILLed at its k-th external call
(git, hc, mfr-opencode, mfr-notes, mfr-gitlab), for every k, then run again. Host-run: one fresh set of
workers and two prune runs per k is too slow for the unit lane.

    mfr-pytest <worktree> tests/agents_prune_crash_contracts.py

Every stop converges: the next ordinary prune leaves w-done and w-idle pruned exactly once (a done record,
no tree, no branch, their evidence byte for byte in the archive, their sessions gone), keeps the others
whole, and the pruned w-idle starts again.
"""

import json
import os

import pytest

from tests import test_devkit_kit as kit
from tests.test_devkit_kit import pruning, workers_repo  # noqa: F401 - fixtures

# Kills prune (the caller, when it is mfr-agent-workers) at its {k}-th external call, then runs the real tool.
CRASH_AT = """#!/bin/sh
if tr '\\0' ' ' < /proc/$PPID/cmdline | grep -q mfr-agent-workers; then
  n=$(( $(cat "{count}" 2>/dev/null || echo 0) + 1 ))
  echo "$n" > "{count}"
  if [ "$n" -eq {k} ]; then kill -9 "$PPID"; exit 1; fi
fi
exec "{real}" "$@"
"""
CALLS = 48  # more than one prune of this fixture makes; a k past the last call is an unstopped run


def _arm(ctx, k: int) -> None:
    tmp = ctx["tmp"]
    shims = tmp / "crash"
    shims.mkdir()
    count = tmp / "calls"
    env = ctx["env"]
    real = {"git": kit.shutil.which("git"), "mfr-opencode": str(tmp / "mfr-opencode"), "mfr-notes": str(tmp / "mfr-notes")}
    for name, path in real.items():
        (shims / name).write_text(CRASH_AT.format(count=count, k=k, real=path))
        (shims / name).chmod(0o755)
    for var in ("MFR_HC_BIN", "MFR_GITLAB_BIN"):
        shim = shims / var.lower()
        shim.write_text(CRASH_AT.format(count=count, k=k, real=env[var]))
        shim.chmod(0o755)
        env[var] = str(shim)
    env["PATH"] = f"{shims}:{env['PATH']}"


@pytest.mark.parametrize("k", range(1, CALLS + 1))
def test_a_prune_killed_at_any_call_converges_on_the_next_run(pruning, k):  # noqa: F811
    ctx = pruning
    briefs = ctx["briefs"]
    originals = {path: path.read_bytes() for name, ident in (("w-done", "done"), ("w-idle", "idle")) for path in (
        briefs / f"{name}.md", briefs / f"{name}.json", briefs / f"{name}.meta.json",
        ctx["state"] / f"ledger/{name}.jsonl", ctx["handoff"] / f"{ident}.md")}
    saved = dict(ctx["env"])
    _arm(ctx, k)
    stopped = kit._prune(ctx)
    calls = int((ctx["tmp"] / "calls").read_text())
    assert stopped.returncode == (-9 if k <= calls else 0), (k, calls, stopped.stdout, stopped.stderr)
    if k == CALLS:
        assert calls < CALLS, "the matrix no longer reaches prune's last call: raise CALLS"
    ctx["env"].clear()
    ctx["env"].update(saved)
    done = kit._prune(ctx)
    assert done.returncode == 0, done.stdout + done.stderr
    for name in ("w-done", "w-idle"):
        archives = sorted((ctx["state"] / "archive").glob(f"{name}-2*"))
        assert len(archives) == 1, (k, archives)
        assert json.loads((archives[0] / "prune.json").read_text())["state"] == "done"
        assert not (ctx["worktrees"] / name).exists()
        assert f"agents/{name}" not in kit._git(ctx["repo"], "branch", "--list")
        for path, data in originals.items():
            if path.name.startswith(name) or path.name == f"{name[2:]}.md":
                kind = "handoff" if path.parent == ctx["handoff"] else path.parent.name
                assert (archives[0] / kind / path.name).read_bytes() == data, (k, path)
                assert not path.exists()
    assert kit._session_ids(ctx) == ["ses_ahead1", "ses_dirty2", "ses_other", "ses_young3"]
    for kept in ("w-ahead", "w-dirty", "w-young"):
        assert (ctx["worktrees"] / kept).is_dir() and (briefs / f"{kept}.meta.json").is_file()
    ctx["tasks"].write_text("idle\tAgain\n")
    again = kit._workers(ctx, "start", "--repo", str(ctx["repo"]), "--tasks", str(ctx["tasks"]))
    assert again.returncode == 0, again.stdout + again.stderr
    assert os.path.isdir(ctx["worktrees"] / "w-idle")
