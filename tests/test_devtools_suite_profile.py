"""The suite profile plugin and the flake census report what was planted, and change no outcome."""

import base64
import json
import os
import subprocess
import sys
from pathlib import Path

from tests.devtools import flake_census

ROOT = Path(__file__).resolve().parents[1]
PLANTED = '''import subprocess
import time

import pytest


@pytest.fixture
def slow_fixture():
    time.sleep(0.3)
    yield


def test_planted(slow_fixture):
    subprocess.run(['sleep', '0.3'], check=True)
    time.sleep(0.2)


def test_nothing_patched():
    assert type(time.sleep).__name__ == 'builtin_function_or_method'
    assert subprocess.Popen.__init__.__module__ == 'subprocess'
'''


def inner_pytest(tmp_path, test, *options):
    (tmp_path / 'test_planted.py').write_text(PLANTED)
    (tmp_path / 'pytest.ini').write_text('[pytest]\n')
    env = {k: v for k, v in os.environ.items() if k not in {'PYTEST_ADDOPTS', 'PYTEST_PLUGINS'}}
    env['PYTHONPATH'] = str(ROOT)
    return subprocess.run(
        [sys.executable, '-m', 'pytest', '-p', 'tests.devtools.suite_profile', '-p', 'no:cacheprovider',
         '-c', str(tmp_path / 'pytest.ini'), '--rootdir', str(tmp_path), *options, f'test_planted.py::{test}'],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60, check=False)


def test_profile_reports_the_planted_fixture_subprocess_and_sleep(tmp_path):
    out = tmp_path / 'profile'
    done = inner_pytest(tmp_path, 'test_planted', '--suite-profile', str(out))
    assert done.returncode == 0, done.stdout[-2000:]
    data = json.loads((out / 'profile.json').read_text())
    node = 'test_planted.py::test_planted'
    # Tolerance: never less than planted (less 10 ms of clock grain), at most 0.5 s more on a loaded host.
    fixture = data['fixtures']['test_planted.py::slow_fixture']
    assert 0.29 <= fixture['setup_s'] <= 0.8 and fixture['tests'] == 1
    (process,) = data['subprocesses']
    assert (process['test'], process['phase'], process['program'], process['argc']) == (node, 'call', 'sleep', 1)
    assert 0.29 <= process['wall_s'] <= 0.8
    sleeps = {(s['phase'], s['fixture']): s['seconds'] for s in data['sleeps'] if s['test'] == node}
    assert set(sleeps) == {('setup', 'test_planted.py::slow_fixture'), ('call', None)}
    assert 0.29 <= sleeps['setup', 'test_planted.py::slow_fixture'] <= 0.8
    assert 0.19 <= sleeps['call', None] <= 0.7
    part = data['partition'][node]
    test = data['tests'][node]
    assert abs(sum(part.values()) - (test['setup'] + test['call'] + test['teardown'])) < 0.01


def test_without_the_option_nothing_is_patched_or_written(tmp_path):
    done = inner_pytest(tmp_path, 'test_nothing_patched')
    assert done.returncode == 0, done.stdout[-2000:]
    assert 'suite profile' not in done.stdout


def git(repo, *args):
    return subprocess.run(['git', '-C', str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()


def junit(cases):
    rows = []
    for node, (outcome, seconds) in cases.items():
        value = base64.b64encode(node.encode()).decode()
        inner = {'failed': '<failure message="AssertionError: planted">x</failure>',
                 'passed': ''}[outcome]
        rows.append(f'<testcase classname="c" name="n" time="{seconds}"><properties>'
                    f'<property name="native_nodeid" value="{value}" /></properties>{inner}</testcase>')
    return f'<?xml version="1.0"?><testsuites><testsuite>{"".join(rows)}</testsuite></testsuites>'


def test_census_classifies_one_planted_case_of_each_class(tmp_path):
    repo = tmp_path / 'repo'
    (repo / 'tests').mkdir(parents=True)
    git(tmp_path, 'init', '-q', str(repo))
    (repo / 'mod.py').write_text('VALUE = 1\n')
    (repo / 'tests/test_d.py').write_text('import mod\n\n\ndef test_d():\n    assert mod.VALUE == 2\n')
    git(repo, 'add', '.')
    git(repo, '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qm', 'a')
    broken = git(repo, 'rev-parse', 'HEAD')
    (repo / 'mod.py').write_text('VALUE = 2\n')
    git(repo, '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qam', 'b')
    fixed = git(repo, 'rev-parse', 'HEAD')

    D, F, S, T, U = (f'tests/test_{x}.py::test_{x}' for x in 'dfstu')
    green = {S: ('passed', 0.1), F: ('passed', 0.1)}
    runs = [  # run id, attempt, branch, commit, day, outcomes
        (1, 1, 'b1', broken, 1, {D: ('failed', 0.1)}),
        (2, 1, 'b1', fixed, 2, {D: ('passed', 0.1)}),
        (3, 1, 'b2', 'c' * 40, 3, {F: ('failed', 0.1)}),
        (3, 2, 'b2', 'c' * 40, 3, {F: ('passed', 0.1)}),
        *[(10 + i, 1, f's{i}', f'{i}' * 40, 4, {S: ('failed', 0.1)}) for i in range(3)],
        (20, 1, 't', 'e' * 40, 5, {T: ('failed', 0.1)}),
        *[(30 + i, 1, 'main', f'{i}a' * 20, 6 + i, {**green, T: ('passed', s)})
          for i, s in enumerate((0.1, 0.1, 0.1, 0.1, 0.1, 3.0))],
        (40, 1, 'u', 'f' * 40, 20, {U: ('failed', 0.1)}),
    ]
    evidence = tmp_path / 'evidence'
    listed = []
    for run, attempt, branch, commit, day, cases in runs:
        job = evidence / str(run) / f'evidence-unit-1-attempt-{attempt}'
        job.mkdir(parents=True)
        (job / 'tests.xml').write_text(junit(cases))
        (job / 'evidence.json').write_text(json.dumps({'execution_sha': commit, 'head_sha': commit}))
        listed.append({'databaseId': run, 'headBranch': branch, 'headSha': commit, 'conclusion': 'success',
                       'createdAt': f'2026-11-{day:02d}T00:00:00Z'})
    (evidence / 'runs.json').write_text(json.dumps(listed))

    out = tmp_path / 'report.json'
    assert flake_census.main([str(evidence), '--repo', str(repo), '--out', str(out)]) == 0
    report = json.loads(out.read_text())
    assert {t: r['class'] for t, r in report['tests'].items()} == {
        F: 'flaky', D: 'diff-caused', S: 'shared-surface', T: 'timing', U: 'unclassified'}
    assert 'no-later-run' in report['tests'][U]['signals']


def test_census_refuses_a_junit_with_a_doctype_and_reads_the_rest(tmp_path):
    good = tmp_path / '1' / 'evidence-unit-1-attempt-1'
    bad = tmp_path / '1' / 'evidence-unit-2-attempt-1'
    for job in (good, bad):
        job.mkdir(parents=True)
    (good / 'tests.xml').write_text(junit({'tests/test_a.py::test_a': ('failed', 0.1)}))
    (bad / 'tests.xml').write_text('<?xml version="1.0"?><!DOCTYPE x [<!ENTITY e "e">]><testsuites/>')
    out = tmp_path / 'report.json'
    assert flake_census.main([str(tmp_path), '--out', str(out)]) == 0
    report = json.loads(out.read_text())
    assert report['junit_files_refused'] == ['1/evidence-unit-2-attempt-1/tests.xml']
    assert report['failing_tests'] == 1


def test_census_names_a_shard_cancelled_at_the_limit_in_force(tmp_path):
    run = tmp_path / "7"
    run.mkdir()
    (tmp_path / "runs.json").write_text(json.dumps([
        {"databaseId": 7, "headBranch": "b", "headSha": "a" * 40, "conclusion": "cancelled",
         "createdAt": "2026-12-01T00:00:00Z"}]))
    jobs = [{"name": f"unit ({n}/8)", "conclusion": "cancelled" if n == 2 else "success",
             "started_at": "2026-12-01T00:00:00Z", "completed_at": f"2026-12-01T00:{15 if n == 2 else 9}:20Z"}
            for n in range(1, 9)]
    (run / "jobs.json").write_text(json.dumps(jobs))
    out = tmp_path / "report.json"
    assert flake_census.main([str(tmp_path), "--shard-limit", "15", "--shard-limit", "25@2026-12-09T20:22:42Z",
                              "--out", str(out)]) == 0
    shards = json.loads(out.read_text())["runs_with_missing_shards"]["7"]["shards"]
    assert shards == [{"shard": 2, "attempt": 1, "job_conclusion": "cancelled", "minutes": 15.3, "at_limit": True}]


def test_signals_name_a_fixed_port_a_fixed_path_a_wall_clock_assert_and_sigint(tmp_path):
    (tmp_path / 'tests').mkdir()
    (tmp_path / 'tests/test_x.py').write_text('''import datetime, signal, socket, time


def test_port():
    socket.socket().bind(('127.0.0.1', 8080))


def test_path():
    open('/tmp/fixed', 'w')


def test_clock():
    start = time.monotonic()
    assert time.monotonic() - start < 2
    assert datetime.date.today().year == 2026


def test_interrupt(proc):
    proc.send_signal(signal.SIGINT)
''')
    out = tmp_path / 'signals.json'
    assert flake_census.main(['--signals', '--repo', str(tmp_path), '--out', str(out)]) == 0
    found = {k: sorted(s['test'].split('::')[1] for s in v['sites'])
             for k, v in json.loads(out.read_text()).items()}
    assert found == {'fixed-port': ['test_port'], 'fixed-path-write': ['test_path'],
                     'wall-clock-assert': ['test_clock'], 'duration-limit-assert': ['test_clock'],
                     'sigint': ['test_interrupt']}
