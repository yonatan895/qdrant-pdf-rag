"""The devtools selection: equal to local_selection, catches the planted defects, labels reruns."""
import os
import signal
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from scripts import local_selection

from tests.devtools import selection

ROOT = Path(__file__).resolve().parents[1]

CONTEXT_MAP = """\
<!-- context-map:start -->
| Contract | Owner | Boundary | Evidence | Note |
|---|---|---|---|---|
| Thing | x | [b](../src/mainframe_rag/b.py) | [t](../tests/test_evidence.py) | y |
<!-- context-map:end -->
"""

SYNTHETIC = {
    'src/mainframe_rag/__init__.py': '',
    'src/mainframe_rag/a.py': 'X = 1\n',
    'src/mainframe_rag/b.py': 'from mainframe_rag import a\n',
    'src/mainframe_rag/lonely.py': 'Y = 2\n',
    'src/mainframe_rag/harnessed.py': 'Z = 3\n',
    'scripts/__init__.py': '',
    'scripts/a.py': 'A = 1\n',
    'scripts/a/__init__.py': '',
    'scripts/a/b.py': 'B = 2\n',
    'scripts/x/__init__.py': '',
    'scripts/x/foo.py': 'F = 3\n',
    'tests/__init__.py': '',
    'tests/helpers_thing.py': 'from mainframe_rag import b\n',
    'tests/test_imports.py': 'from tests import helpers_thing\n',
    'tests/test_names.py': "PATHS = ['scripts/x/foo.py', 'scripts.a.b', 'see foo.py', 'scripts/a.py-x']\n",
    'tests/test_evidence.py': 'def test_e():\n    pass\n',
    'tests/test_local_verify.py': "HARNESS = 'src/mainframe_rag/harnessed.py'\n",
    'docs/agent-workflow.md': CONTEXT_MAP,
}


def test_the_one_pass_selection_equals_local_selection_on_overlapping_names(tmp_path):
    for rel, text in SYNTHETIC.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding='utf-8')
    index = selection.build_index(tmp_path)
    changed = ['src/mainframe_rag/a.py', 'src/mainframe_rag/b.py', 'scripts/a.py', 'scripts/a/b.py',
               'scripts/x/foo.py', 'tests/helpers_thing.py', 'tests/test_names.py',
               'src/mainframe_rag/deleted.py', 'src/mainframe_rag/lonely.py',
               'src/mainframe_rag/harnessed.py', 'docs/notes.md']
    for paths in [changed, *([p] for p in changed)]:
        assert selection.select(index, paths) == local_selection.select(paths, root=tmp_path)
    whole = selection.select(index, changed)
    assert whole.unmapped == ('src/mainframe_rag/lonely.py',)
    assert whole.harness == ('src/mainframe_rag/harnessed.py',)
    assert set(whole.reasons['tests/test_names.py']) >= {'scripts/a/b.py', 'scripts/x/foo.py'}


@pytest.fixture(scope='module')
def real_tree():
    return selection.build_index(ROOT), selection.durations(ROOT)


@pytest.mark.parametrize(('changed', 'expected'), [
    ('src/mainframe_rag/config.py', 'tests/test_config.py'),
    ('scripts/airgap/tunables.py', 'tests/test_tunables_registry.py'),
    ('scripts/airgap/tunables.py', 'tests/test_airgap_operator_config.py'),
    ('charts/mainframe-rag/templates/agent-deployment.yaml', 'tests/test_helm_chart_contracts.py'),
    ('tests/fixtures/planted/run.sh', 'tests/test_hygiene.py'),
    ('tests/conftest.py', 'tests/test_config.py'),
], ids=['default', 'tunable-registry', 'tunable-operator', 'chart-template', 'fixture-script',
        'conftest-whole-tree'])
def test_a_planted_change_selects_the_test_that_guards_it(real_tree, changed, expected):
    index, recorded = real_tree
    ranked = selection.plan(index, [changed], recorded).ranked
    assert expected in {item.test for item in ranked}


def _project(tmp_path: Path, files: dict[str, str]) -> Path:
    project = tmp_path / 'project'
    project.mkdir()
    (project / 'pytest.ini').write_text('[pytest]\n', encoding='utf-8')
    for name, text in files.items():
        (project / name).write_text(textwrap.dedent(text), encoding='utf-8')
    return project


PROJECT = {
    'test_real.py': """\
        import pytest

        @pytest.mark.parametrize('value', ['a b[c]'])
        def test_fails(value):
            assert value == 'other'
        """,
    'test_order.py': """\
        STATE = []

        def test_first():
            STATE.append(1)

        def test_needs_a_fresh_module():
            assert STATE == []
        """,
    'test_ok.py': """\
        def test_ok():
            pass
        """,
}


def _label(tmp_path: Path, targets: list[str]) -> dict:
    project = _project(tmp_path, PROJECT)
    env = {k: v for k, v in os.environ.items() if k != 'PYTEST_ADDOPTS'}
    env.update(PYTHONPATH=str(ROOT), PYTEST_DISABLE_PLUGIN_AUTOLOAD='1')
    command = [sys.executable, '-m', 'pytest', '-q', '-p', 'no:cacheprovider',
               '-p', 'tests.devtools.selection', f'--rootdir={project}']
    return selection.run_and_label(command, targets, cwd=project, env=env, work=tmp_path / 'work',
                                   echo=False)


def test_a_real_failure_and_an_order_dependent_one_get_separate_labels(tmp_path):
    result = _label(tmp_path, ['test_real.py', 'test_order.py', 'test_ok.py'])
    assert result['failed_again'] == ['test_real.py::test_fails[a b[c]]']
    assert result['passed_alone_unstable'] == ['test_order.py::test_needs_a_fresh_module']
    assert result['exit'] == 1


def test_only_unstable_failures_exit_three_never_zero(tmp_path):
    result = _label(tmp_path, ['test_order.py'])
    assert (result['exit'], result['failed_again']) == (3, [])


def test_a_run_started_with_sigint_ignored_is_refused(tmp_path):
    env = dict(os.environ, PYTHONPATH=str(ROOT), XDG_STATE_HOME=str(tmp_path))
    proc = subprocess.run([sys.executable, '-m', 'tests.devtools.selection', '--run'], cwd=ROOT,
                          env=env, capture_output=True, text=True, timeout=60, check=False,
                          preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_IGN))
    assert proc.returncode == 2
    assert proc.stdout.startswith('selection: refused: this process ignores SIGINT')
