"""The ad hoc mutation runner's verdicts, judged on a tiny synthetic repository."""
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.devtools import mutate

ROOT = Path(__file__).resolve().parents[1]
CORE = "def double(value):\n    # the doubling rule\n    return value * 2\n"
TESTS = '''import os
import time
from pathlib import Path

from pkg.core import double


def test_double():
    assert double(2) == 4


def test_zero():
    assert double(0) == 0


def test_dump(tmp_path):
    import json
    import sys
    dumps = Path(os.environ["PROBE_DUMPS"])
    dumps.mkdir(exist_ok=True)
    seen = {"argv": sys.argv, "environ": dict(os.environ), "tmp_path": str(tmp_path),
            "cwd": os.getcwd(), "file": __file__}
    (dumps / str(len(list(dumps.iterdir())) + 1)).write_text(json.dumps(seen, sort_keys=True))


def test_alternating():
    counter = Path(os.environ["PROBE_COUNTER"])
    runs = int(counter.read_text()) + 1 if counter.exists() else 1
    counter.write_text(str(runs))
    assert runs % 2 == 1


def test_twice():
    assert double(1) == 2
    assert double(1) == 2


def test_slow():
    Path(os.environ["PROBE_PID"]).write_text(str(os.getpid()))
    time.sleep(60)


class TestGroup:
    def test_in_class(self):
        assert double(1) == 2
'''
FILES = {
    "pyproject.toml": "[tool.pytest.ini_options]\ntestpaths = [\"tests\"]\n",
    "src/pkg/__init__.py": "",
    "src/pkg/core.py": CORE,
    "tests/__init__.py": "",
    "tests/test_core.py": TESTS,
}


def _git(root, *args):
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path, monkeypatch):
    # The synthetic tests need no plugins; skipping their autoload keeps each inner run short.
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("PROBE_COUNTER", str(tmp_path / "counter"))
    monkeypatch.setenv("PROBE_PID", str(tmp_path / "pid"))
    monkeypatch.setenv("PROBE_DUMPS", str(tmp_path / "dumps"))
    root = tmp_path / "repo"
    for name, text in FILES.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    _git(root.parent, "init", "-q", str(root))
    _git(root, "add", ".")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "base")
    # An uncommitted edit and an untracked file: the check must leave both exactly as they are.
    (root / "src/pkg/core.py").write_text(CORE + "# local edit\n")
    (root / "secrets.json").write_text("{}\n")
    return root


def edit_args(repo, out, before, after, *tests, extra=()):
    return ["--repo", str(repo), "--out", str(out), "--runner", "plain", "--target", "src/pkg/core.py",
            "--before", before, "--after", after, *[f"--test=tests/test_core.py::{t}" for t in tests], *extra]


def check(repo, tmp_path, before, after, *tests, extra=(), out="out"):
    status = _git(repo, "status", "--porcelain", "--untracked-files=all")
    code = mutate.main(edit_args(repo, tmp_path / out, before, after, *tests, extra=extra))
    assert _git(repo, "status", "--porcelain", "--untracked-files=all") == status
    report = json.loads((tmp_path / out / "report.json").read_text())
    assert report["note"] == mutate.NOT_THE_GATE
    return code, report["results"][0]


def test_a_breaking_edit_is_killed_on_both_mutant_runs_between_two_green_baselines(repo, tmp_path, capsys):
    code, result = check(repo, tmp_path, "value * 2", "value * 3", "test_double",
                         extra=("--assertion", "assert double(2) == 4"))
    assert (code, result["verdict"]) == (0, "killed")
    runs = result["tests"][0]["runs"]
    assert [(r["side"], r["status"]) for r in runs] == [
        ("baseline", "pass"), ("mutant", "killed"), ("mutant", "killed"), ("baseline", "pass")]
    assert "killed on the named assertion" in capsys.readouterr().out


def test_a_comment_edit_kills_neither_an_alternating_test_nor_one_that_reads_its_surroundings(repo, tmp_path):
    code, result = check(repo, tmp_path, "# the doubling rule", "# the rule", "test_dump", "test_alternating")
    dump, alternating = result["tests"]
    assert (code, dump["verdict"], alternating["verdict"]) == (1, "survived", "not a kill")
    assert alternating["reason"] == "unstable (baseline pass, mutant killed, mutant survived, baseline not a kill)"
    # Argument vector, environment, tmp_path, working directory and file path: the same in all four runs.
    seen = [(tmp_path / "dumps" / str(step)).read_text() for step in (1, 2, 3, 4)]
    assert len(set(seen)) == 1


def test_a_named_test_that_does_not_notice_keeps_the_exit_red(repo, tmp_path, capsys):
    code, result = check(repo, tmp_path, "value * 2", "value * 3", "test_double", "test_zero")
    assert (code, result["verdict"]) == (1, "killed by some named tests")
    assert [e["verdict"] for e in result["tests"]] == ["killed", "survived"]
    assert "0 of 1 mutations killed by every named test; 1 killed by some" in capsys.readouterr().out


def test_an_absent_preimage_is_no_kill_and_runs_nothing(repo, tmp_path):
    code, result = check(repo, tmp_path, "value * 5", "value * 3", "test_double")
    assert (code, result["verdict"], result["tests"]) == (1, "not a kill", [])
    assert result["reason"].startswith("did not apply")


def test_an_edit_that_breaks_the_import_is_a_collection_error(repo, tmp_path):
    code, result = check(repo, tmp_path, "def double", "import pkg_absent\n\n\ndef double", "test_double")
    assert (code, result["verdict"], result["reason"]) == (1, "not a kill", "collection error")


def test_a_class_method_or_an_ambiguous_assertion_is_refused_before_any_run(repo, tmp_path):
    code, result = check(repo, tmp_path, "value * 2", "value * 3", "TestGroup::test_in_class")
    assert (code, result["verdict"], result["tests"]) == (2, "refused", [])
    code, result = check(repo, tmp_path, "value * 2", "value * 3", "test_twice", out="out2",
                         extra=("--assertion", "assert double(1) == 2"))
    assert (code, result["verdict"], result["reason"]) == (2, "refused", "assertion text is not unique in the test")


def test_worktree_copies_tracked_files_as_they_are_and_never_untracked_ones(repo, tmp_path):
    check(repo, tmp_path, "value * 5", "value * 3", "test_double", extra=("--worktree", "--keep"))
    copy = tmp_path / "out/adhoc/store/baseline"
    assert (copy / "src/pkg/core.py").read_text().endswith("# local edit\n")
    assert not (copy / "secrets.json").exists()
    assert not any(path.name == "secrets.json" for path in (tmp_path / "out").rglob("*"))


def test_sigterm_ends_the_test_removes_the_copies_and_reports_interrupted(repo, tmp_path):
    out = tmp_path / "out"
    tool = subprocess.Popen(
        [sys.executable, "-m", "tests.devtools.mutate", *edit_args(repo, out, "value * 2", "value * 3", "test_slow")],
        cwd=ROOT, env={**os.environ, "PYTHONPATH": str(ROOT)}, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True)
    pid_file, deadline = tmp_path / "pid", time.monotonic() + 30
    while not pid_file.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    time.sleep(0.1)
    tool.send_signal(signal.SIGTERM)
    _, stderr = tool.communicate(timeout=30)
    assert tool.returncode == 2
    assert stderr.startswith("mutate: interrupted by SIGTERM") and "Traceback" not in stderr
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)
    assert json.loads((out / "report.json").read_text())["interrupted"] == "SIGTERM"
    assert not (out / "source.tar").exists()
    assert sorted(path.name for path in (out / "adhoc").iterdir()) == ["store"]
    assert sorted(path.name for path in (out / "adhoc/store").iterdir()) == ["logs"]
