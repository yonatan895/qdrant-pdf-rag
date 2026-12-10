"""The ad hoc mutation runner's verdicts, judged on a tiny synthetic repository."""
import json
import subprocess

import pytest

from tests.devtools import mutate

CORE = "def double(value):\n    # the doubling rule\n    return value * 2\n"
TEST = "from pkg.core import double\n\n\ndef test_double():\n    assert double(2) == 4\n"
FILES = {
    "pyproject.toml": "[tool.pytest.ini_options]\ntestpaths = [\"tests\"]\n",
    "src/pkg/__init__.py": "",
    "src/pkg/core.py": CORE,
    "tests/__init__.py": "",
    "tests/test_core.py": TEST,
}


def _git(root, *args):
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    for name, text in FILES.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    _git(root.parent, "init", "-q", str(root))
    _git(root, "add", ".")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "base")
    # An uncommitted edit and an untracked file: the check must leave both exactly as they are.
    (root / "src/pkg/core.py").write_text(CORE + "# local edit\n")
    (root / "notes.txt").write_text("untracked\n")
    return root


def check(repo, tmp_path, before, after, *extra):
    status = _git(repo, "status", "--porcelain", "--untracked-files=all")
    code = mutate.main(["--repo", str(repo), "--out", str(tmp_path / "out"), "--runner", "plain",
                        "--target", "src/pkg/core.py", "--before", before, "--after", after,
                        "--test", "tests/test_core.py::test_double", *extra])
    assert _git(repo, "status", "--porcelain", "--untracked-files=all") == status
    report = json.loads((tmp_path / "out/report.json").read_text())
    assert report["note"] == mutate.NOT_THE_GATE
    return code, report["results"][0]


def test_a_breaking_edit_is_killed_on_the_named_assertion(repo, tmp_path):
    code, result = check(repo, tmp_path, "value * 2", "value * 3", "--assertion", "assert double(2) == 4")
    assert (code, result["verdict"]) == (0, "killed")


def test_an_equivalent_edit_survives(repo, tmp_path):
    code, result = check(repo, tmp_path, "# the doubling rule", "# the rule that doubles")
    assert (code, result["verdict"]) == (1, "survived")


def test_an_absent_preimage_is_no_kill_and_runs_nothing(repo, tmp_path):
    code, result = check(repo, tmp_path, "value * 5", "value * 3")
    assert (code, result["verdict"], result["tests"]) == (1, "not a kill", [])
    assert result["reason"].startswith("did not apply")


def test_an_edit_that_breaks_the_import_is_a_collection_error(repo, tmp_path):
    code, result = check(repo, tmp_path, "def double", "import pkg_absent\n\n\ndef double")
    assert (code, result["verdict"], result["reason"]) == (1, "not a kill", "collection error")
    assert result["tests"][0]["baseline"]["status"] == "pass"
