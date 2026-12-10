"""Flake census: which unit tests lie, from CI's own JUnit evidence (no network call).

Run it from the repository root::

    python -m tests.devtools.flake_census EVIDENCE_DIR [--repo .] [--out report.json]
    python -m tests.devtools.flake_census --signals [--repo .] [--out signals.json]

The two download commands are printed by --help. Input layout (GitHub)::

    EVIDENCE_DIR/runs.json                                  gh run list --json ... (branch, head sha, date)
    EVIDENCE_DIR/<run id>/evidence-unit-<N>-attempt-<M>/tests.xml
    EVIDENCE_DIR/<run id>/evidence-unit-<N>-attempt-<M>/evidence.json   (optional: execution_sha)

Other CI (GitLab JUnit files): EVIDENCE_DIR/<pipeline id>/<any job dir>[-attempt-<M>]/<file>.xml and
EVIDENCE_DIR/<pipeline id>/run.json holding {"branch", "head_sha", "created_at"}.

Each failing test gets one class, in this order (every matching signal is listed as well):
  flaky           failed and passed at the same commit (a later attempt, or another run of it);
  diff-caused     failed on one branch, and its first later pass came after a commit that touched
                  the test file or a repository file it imports or names (needs --repo with git);
  shared-surface  failed on three or more branches in the window;
  timing          across green runs its duration has a coefficient of variation above --cv
                  (mean at least --cv-min-mean s, at least --cv-min-runs runs), or its slowest green
                  duration is within 20% of a time limit its own source asserts (an upper-bound proxy:
                  the whole test's duration stands in for the asserted interval);
  unclassified    everything else, by name, with the signals that were seen.
Failures per 100 runs count a run listed green in runs.json but not downloaded as a run where every
test passed (the download may then skip green runs; the timing class needs some of them).
Reports carry test ids, counts, digests and seconds, never failure text.
"""

from __future__ import annotations

import argparse
import ast
import base64
import hashlib
import json
import re
import statistics
import subprocess
import sys
from collections import defaultdict
from pathlib import Path
from xml.etree import ElementTree as ET

CLASSES = ('flaky', 'diff-caused', 'shared-surface', 'timing', 'unclassified')
ATTEMPT = re.compile(r'attempt-(\d+)')
SHARD = re.compile(r'unit-(\d+)')
MAX_XML = 64 * 1024 * 1024
CLOCK_CALLS = {'time.time', 'time.monotonic', 'time.perf_counter', 'monotonic', 'perf_counter',
               'datetime.now', 'datetime.utcnow', 'datetime.datetime.now', 'date.today',
               'datetime.date.today', 'datetime.today'}
WALL_CALLS = {'time.time', 'datetime.now', 'datetime.utcnow', 'datetime.datetime.now', 'date.today',
              'datetime.date.today', 'datetime.today'}
DOWNLOAD = '''download (30 days, read-only; each run download costs about 9 REST calls of the account's
5,000 an hour, so read "gh api rate_limit --jq .resources.core.remaining" first and pace it):
  gh run list -R OWNER/REPO -w ci.yml -L 2000 --created ">=YYYY-MM-DD" \\
     --json databaseId,headBranch,headSha,conclusion,attempt,createdAt,event > DIR/runs.json
  python3 -c 'import json,sys; [print(r["databaseId"]) for r in json.load(open(sys.argv[1]))]' DIR/runs.json |
     xargs -P 2 -I{} sh -c 'sleep 30; gh run download {} -R OWNER/REPO -p "evidence-unit-*" -D DIR/{}'
Failing, re-run and cancelled runs matter most; green runs only feed the timing class, so a sample
of them is enough (a green run not downloaded counts as all-passed in the per-100-runs figures).
Optional, to see shards cancelled at their time limit (they upload no JUnit), per cancelled run:
  gh api "repos/OWNER/REPO/actions/runs/ID/jobs?per_page=100&filter=all" \\
     --jq '[.jobs[]|{name,conclusion,started_at,completed_at,run_attempt}]' > DIR/ID/jobs.json
Each run is about 15 MB zipped and 200 MB unpacked, nearly all of it unit_coverage in evidence.json;
the census reads only that file's identity keys, so the file may be cut to them.'''


class Refused(ValueError):
    """An input file the census will not parse (too large, DOCTYPE or ENTITY, malformed)."""


def read_junit(path):
    raw = path.read_bytes()
    if len(raw) > MAX_XML or b'<!DOCTYPE' in raw or b'<!ENTITY' in raw:
        raise Refused(path.name)
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        raise Refused(path.name) from None
    rows = []
    for case in root.iter('testcase'):
        node = None
        for prop in case.findall('./properties/property'):
            if prop.get('name') == 'native_nodeid':
                try:
                    node = base64.b64decode(prop.get('value', ''), validate=True).decode('utf-8')
                except (ValueError, UnicodeDecodeError):
                    raise Refused(path.name) from None
        if node is None:
            node = f"{case.get('classname', '')}::{case.get('name', '')}"
        bad = case.find('failure')
        if bad is None:
            bad = case.find('error')
        if bad is not None:
            outcome = 'failed'
        elif case.find('skipped') is not None:
            outcome = 'skipped'
        else:
            outcome = 'passed'
        try:
            seconds = float(case.get('time', '0'))
        except ValueError:
            seconds = 0.0
        rows.append((node, outcome, seconds, signature(bad)))
    return rows


def signature(element):
    """Exception type and a digest of the failure's first line: groups failure modes, carries no text."""
    if element is None:
        return None
    first = (element.get('message') or '').split('\n', 1)[0]
    kind = re.match(r'([A-Za-z_][\w.]*)(?::|$)', first)
    digest = hashlib.sha256(first.encode('utf-8', 'replace')).hexdigest()[:12]
    return f"{kind.group(1) if kind else element.tag}#{digest}"


def read_identity(path):
    """The identity keys of evidence.json, without parsing the unit_coverage block that follows them."""
    try:
        with path.open('rb') as handle:
            head = handle.read(64 * 1024).decode('utf-8', 'replace')
    except OSError:
        return {}
    cut = head.find('\n  "unit_coverage":')
    try:
        if cut >= 0:
            return json.loads(head[:cut].rstrip().rstrip(',') + '\n}')
        if len(head) < 64 * 1024:
            return json.loads(head)
    except ValueError:
        pass
    return {}


def load(evidence):
    runs = {}
    listed = evidence / 'runs.json'
    if listed.is_file():
        for row in json.loads(listed.read_text()):
            runs[str(row['databaseId'])] = {'branch': row.get('headBranch'), 'head_sha': row.get('headSha'),
                                            'created_at': row.get('createdAt'),
                                            'conclusion': row.get('conclusion')}
    observations = []
    shards = defaultdict(set)
    refused = []
    for run_dir in sorted(p for p in evidence.iterdir() if p.is_dir() and not p.name.startswith('.')):
        run = runs.setdefault(run_dir.name, {})
        own = run_dir / 'run.json'
        if own.is_file():
            run.update(json.loads(own.read_text()))
        for xml in sorted(run_dir.rglob('*.xml')):
            job = xml.parent
            attempt = int(m.group(1)) if (m := ATTEMPT.search(job.name)) else 1
            shard = int(m.group(1)) if (m := SHARD.search(job.name)) else None
            identity = read_identity(job / 'evidence.json')
            commit = identity.get('execution_sha') or run.get('head_sha')
            head = identity.get('head_sha') or run.get('head_sha')
            try:
                rows = read_junit(xml)
            except Refused:
                refused.append(str(xml.relative_to(evidence)))
                continue
            shards[run_dir.name].add((shard, attempt))
            where = {'run': run_dir.name, 'attempt': attempt, 'shard': shard, 'commit': commit, 'head': head,
                     'branch': run.get('branch'), 'created_at': run.get('created_at') or ''}
            observations.extend(Row(sys.intern(node), outcome, seconds, sig, where)
                                for node, outcome, seconds, sig in rows)
    return runs, observations, shards, refused


class Row(tuple):
    """One test's result in one JUnit file; the run fields are shared by every row of that file."""
    __slots__ = ()

    def __new__(cls, test, outcome, seconds, signature, where):
        return tuple.__new__(cls, (test, outcome, seconds, signature, where))

    def __getitem__(self, key):
        if isinstance(key, str):
            index = ('test', 'outcome', 'seconds', 'signature').index(key) if key in (
                'test', 'outcome', 'seconds', 'signature') else None
            return tuple.__getitem__(self, index) if index is not None else tuple.__getitem__(self, 4)[key]
        return tuple.__getitem__(self, key)


# -- repository facts (local git only) ------------------------------------------------------
def git(repo, *args):
    done = subprocess.run(['git', '-C', str(repo), *args], capture_output=True, text=True, check=False)
    return done.stdout if done.returncode == 0 else None


def test_deps(repo, commit, test_file):
    """The test file, repository modules it imports, and repository paths named in its literals."""
    source = git(repo, 'show', f'{commit}:{test_file}')
    if source is None:
        return None
    deps = {test_file}
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return deps
    files = set((git(repo, 'ls-tree', '-r', '--name-only', commit) or '').splitlines())
    names = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names.append(node.module)
            names += [f'{node.module}.{a.name}' for a in node.names]
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and '/' in node.value:
            text = node.value.strip()
            if text in files:
                deps.add(text)
    for name in names:
        path = name.replace('.', '/')
        for candidate in (f'{path}.py', f'{path}/__init__.py', f'src/{path}.py', f'src/{path}/__init__.py'):
            if candidate in files:
                deps.add(candidate)
    return deps


def time_limits(repo, commit, test_node):
    """Numeric limits the test function asserts against a clock-derived value (seconds)."""
    path, _, name = test_node.partition('::')
    name = re.sub(r'\[.*$', '', name.split('::')[-1])
    source = git(repo, 'show', f'{commit}:{path}') if repo else None
    if source is None:
        return []
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return [limit for _, kind, limit in clock_asserts(node) if kind == 'duration-limit']
    return []


def dotted(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = dotted(node.value)
        return f'{base}.{node.attr}' if base else None
    return None


def clock_calls(node):
    return {name for sub in ast.walk(node) if isinstance(sub, ast.Call) and (name := dotted(sub.func)) in CLOCK_CALLS}


def clock_asserts(function):
    """(line, kind, limit) for each assert that compares a clock reading with a numeric constant."""
    derived = set()
    found = []
    for node in ast.walk(function):
        if isinstance(node, ast.Assign) and clock_calls(node.value):
            derived |= {t.id for t in node.targets if isinstance(t, ast.Name)}
    for node in ast.walk(function):
        if not isinstance(node, ast.Assert) or not isinstance(node.test, ast.Compare):
            continue
        sides = [node.test.left, *node.test.comparators]
        numbers = [s.value for s in sides if isinstance(s, ast.Constant) and isinstance(s.value, (int, float))
                   and not isinstance(s.value, bool)]
        calls = clock_calls(node.test)
        uses = {n.id for s in sides for n in ast.walk(s) if isinstance(n, ast.Name)} & derived
        if calls & WALL_CALLS:
            found.append((node.lineno, 'wall-clock', None))
        elif (calls or uses) and numbers:
            found.append((node.lineno, 'duration-limit', float(min(numbers))))
    return found


# -- classification --------------------------------------------------------------------------
def classify(observations, repo=None, cv_limit=1.0, cv_min_mean=0.1, cv_min_runs=5, unread_green=0):
    by_test = defaultdict(list)
    for row in observations:
        by_test[row['test']].append(row)
    results = {}
    for test, rows in by_test.items():
        failures = [r for r in rows if r['outcome'] == 'failed']
        if not failures:
            continue
        signals = []
        passed_commits = {r['commit'] for r in rows if r['outcome'] == 'passed' and r['commit']}
        same = sorted({r['run'] for r in failures if r['commit'] in passed_commits})
        if same:
            signals.append('flaky')
        branches = sorted({r['branch'] for r in failures if r['branch']})
        diff = None
        touched = []
        if len(branches) == 1 and not same:
            diff = diff_signal(repo, test, rows, branches[0], touched)
            signals.append(diff)
        if len(branches) >= 3:
            signals.append('shared-surface')
        green = [r['seconds'] for r in rows if r['outcome'] == 'passed']
        cv = None
        if len(green) >= cv_min_runs and statistics.mean(green) >= cv_min_mean:
            cv = statistics.pstdev(green) / statistics.mean(green)
            if cv > cv_limit:
                signals.append('timing')
        limits = time_limits(repo, failures[-1]['head'], test) if repo else []
        near = [x for x in limits if green and max(green) >= 0.8 * x]
        if near and 'timing' not in signals:
            signals.append('timing')
        later = [r for r in rows if r['created_at'] > max(f['created_at'] for f in failures)]
        if len(rows) == len(failures) and not later:
            signals.append('no-later-run')
        cls = next((c for c in CLASSES[:-1] if c in signals), 'unclassified')
        results[test] = {
            'class': cls, 'signals': signals, 'failures': len(failures), 'runs': len({(r['run'], r['attempt'])
                                                                                     for r in rows}),
            'per_100_runs': round(100 * len(failures) / (len({r['run'] for r in rows}) + unread_green), 2),
            'branches': branches,
            'failed_runs': sorted({r['run'] for r in failures}), 'same_commit_pass_runs': same,
            'signatures': sorted({r['signature'] for r in failures if r['signature']}),
            'green_cv': None if cv is None else round(cv, 3), 'green_runs': len(green),
            'asserted_limits_s': limits, 'diff_touched': touched,
        }
    return results


def diff_signal(repo, test, rows, branch, touches):
    """diff-caused, or why not: the first pass after the last failure, and what that commit touched."""
    if repo is None:
        return 'diff-unknown:no-repo'
    ordered = sorted((r for r in rows if r['branch'] == branch), key=lambda r: r['created_at'])
    last_fail = None
    for row in ordered:
        if row['outcome'] == 'failed':
            last_fail = row
        elif row['outcome'] == 'passed' and last_fail is not None:
            changed = git(repo, 'diff', '--name-only', last_fail['head'], row['head'])
            deps = test_deps(repo, row['head'], test.split('::', 1)[0])
            if changed is None or deps is None:
                return 'diff-unknown:commit-missing'
            touched = set(changed.splitlines()) & deps
            touches.extend(sorted(touched))
            return 'diff-caused' if touched else 'passed-after-unrelated-commit'
    return 'no-pass-after-failure'


def limit_at(limits, created_at):
    """The unit job's time limit in force when the run was created: the latest MINUTES[@SINCE] not after it."""
    chosen = None
    for minutes, since in sorted(limits, key=lambda item: item[1]):
        if since <= (created_at or ''):
            chosen = minutes
    return chosen


def missing_shards(evidence, runs, shards, limits):
    """Unit shard attempts that left no JUnit, with the job's conclusion and minutes when the run
    directory holds jobs.json (gh api .../runs/ID/jobs?filter=all): a shard cancelled at its time
    limit uploads no JUnit, so only the job record can tell it from a superseded or crashed one.
    Without jobs.json a run reports the shard numbers that have no JUnit in any attempt."""
    found = {}
    for run_dir in sorted(p for p in evidence.iterdir() if p.is_dir() and not p.name.startswith('.')):
        run = run_dir.name
        seen = shards.get(run, set())
        jobs = {}
        if (run_dir / 'jobs.json').is_file():
            for job in json.loads((run_dir / 'jobs.json').read_text()):
                m = re.fullmatch(r'unit \((\d+)/(\d+)\)', job.get('name', ''))
                if m:
                    jobs[(int(m.group(1)), int(job.get('run_attempt') or 1))] = job
        if jobs:
            missing = sorted(key for key in jobs if key not in seen)
        else:
            numbers = {s for s, _ in seen if s is not None}
            missing = [(n, None) for n in sorted(set(range(1, max([*numbers, 8]) + 1)) - numbers)] if numbers else []
        limit = limit_at(limits, runs.get(run, {}).get('created_at'))
        rows = []
        for shard, attempt in missing:
            job = jobs.get((shard, attempt), {})
            if job.get('conclusion') == 'success':
                continue  # it ran green; its JUnit was not downloaded
            minutes = _minutes(job.get('started_at'), job.get('completed_at'))
            rows.append({'shard': shard, 'attempt': attempt, 'job_conclusion': job.get('conclusion'),
                         'minutes': minutes, 'at_limit': job.get('conclusion') == 'cancelled'
                         and None not in (minutes, limit) and minutes >= limit - 0.5})
        if rows:
            found[run] = {'conclusion': runs.get(run, {}).get('conclusion'), 'shards': rows}
    return found


def _minutes(start, end):
    from datetime import datetime
    try:
        return round((datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds() / 60, 1)
    except (TypeError, ValueError):
        return None


def report(evidence, repo, args):
    runs, observations, shards, refused = load(evidence)
    runs_read = len(shards)
    # A run listed green but not downloaded failed no test: count it in the denominators.
    unread_green = sum(1 for run, meta in runs.items() if meta.get('conclusion') == 'success' and run not in shards)
    results = classify(observations, repo, args.cv, args.cv_min_mean, args.cv_min_runs, unread_green)
    counts = {c: sorted(t for t, r in results.items() if r['class'] == c) for c in CLASSES}
    failed_rows = sum(r['failures'] for r in results.values())
    return {
        'schema_version': 1,
        'runs_listed': len([r for r in runs.values() if r.get('conclusion') is not None]),
        'runs_listed_by_conclusion': _count(r.get('conclusion') for r in runs.values()
                                            if r.get('conclusion') is not None),
        'runs_read': runs_read, 'junit_files_refused': refused,
        'tests_seen': len({r['test'] for r in observations}),
        'failing_tests': len(results), 'failed_test_runs': failed_rows,
        'runs_listed_green_not_read': unread_green,
        'failures_per_100_runs_read': round(100 * failed_rows / runs_read, 2) if runs_read else None,
        'failures_per_100_runs_known': round(100 * failed_rows / (runs_read + unread_green), 2)
        if runs_read + unread_green else None,
        'per_class': {c: len(v) for c, v in counts.items()}, 'tests_by_class': counts,
        'tests': results, 'runs_with_missing_shards': missing_shards(evidence, runs, shards, args.shard_limit or [(25.0, '')]),
        'thresholds': {'cv': args.cv, 'cv_min_mean_s': args.cv_min_mean, 'cv_min_runs': args.cv_min_runs,
                       'limit_margin': 0.2, 'shared_surface_branches': 3, 'shard_limits': args.shard_limit or [(25.0, '')]},
    }


def _count(values):
    out = defaultdict(int)
    for value in values:
        out[str(value)] += 1
    return dict(sorted(out.items()))


# -- static signal checks ----------------------------------------------------------------------
def signals(repo):
    """Tests that bind a fixed port, write a fixed path, read the wall clock in an assert, or use SIGINT."""
    found = {'fixed-port': [], 'fixed-path-write': [], 'wall-clock-assert': [], 'duration-limit-assert': [],
             'sigint': []}
    for path in sorted((repo / 'tests').rglob('*.py')):
        rel = path.relative_to(repo).as_posix()
        if rel.startswith('tests/devtools/'):
            continue
        try:
            tree = ast.parse(path.read_text(encoding='utf-8'))
        except (SyntaxError, UnicodeDecodeError):
            continue
        for function in ast.walk(tree):
            if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            where = f'{rel}::{function.name}'
            is_test = function.name.startswith('test') and path.name.startswith('test_')
            for line, kind, limit in clock_asserts(function) if is_test else ():
                key = 'wall-clock-assert' if kind == 'wall-clock' else 'duration-limit-assert'
                found[key].append({'test': where, 'line': line, 'limit_s': limit})
            for node in ast.walk(function):
                port = fixed_port(node)
                if port:
                    found['fixed-port'].append({'test': where, 'line': node.lineno, 'port': port})
                target = fixed_write(node)
                if target:
                    found['fixed-path-write'].append({'test': where, 'line': node.lineno})
            if is_test and uses_sigint(function):
                found['sigint'].append({'test': where})
    for key, rows in found.items():
        unique = {row['test'] for row in rows}
        found[key] = {'tests': len(unique), 'sites': rows}
    return found


def fixed_port(node):
    if not isinstance(node, ast.Call):
        return None
    name = dotted(node.func) or (f'.{node.func.attr}' if isinstance(node.func, ast.Attribute) else '')
    if name.endswith(('.bind', 'create_server', 'Server', 'create_connection')) and node.args:
        first = node.args[0]
        if isinstance(first, ast.Tuple) and len(first.elts) >= 2:
            port = first.elts[1]
            if isinstance(port, ast.Constant) and isinstance(port.value, int) and port.value > 0:
                return port.value
    if name.endswith(('uvicorn.run', 'uvicorn.Config', 'Config')) and 'uvicorn' in name:
        for kw in node.keywords:
            if kw.arg == 'port' and isinstance(kw.value, ast.Constant) and kw.value.value:
                return kw.value.value
    return None


def fixed_write(node):
    if not isinstance(node, ast.Call):
        return None
    name = dotted(node.func) or ''

    def absolute(arg):
        return (isinstance(arg, ast.Constant) and isinstance(arg.value, str) and arg.value.startswith('/')
                and not arg.value.startswith(('/dev/', '/proc/')))
    if name == 'open' and node.args and absolute(node.args[0]):
        mode = node.args[1] if len(node.args) > 1 else next((k.value for k in node.keywords if k.arg == 'mode'), None)
        if isinstance(mode, ast.Constant) and isinstance(mode.value, str) and set(mode.value) & set('wax+'):
            return node.args[0].value
    if name in {'os.makedirs', 'os.mkdir', 'shutil.rmtree', 'os.remove', 'os.unlink'} and node.args \
            and absolute(node.args[0]):
        return node.args[0].value
    if isinstance(node.func, ast.Attribute) and node.func.attr in {
            'write_text', 'write_bytes', 'mkdir', 'touch', 'unlink'}:
        inner = node.func.value
        if isinstance(inner, ast.Call) and dotted(inner.func) in {'Path', 'pathlib.Path'} and inner.args \
                and absolute(inner.args[0]):
            return inner.args[0].value
    return None


def uses_sigint(function):
    """Sends or expects the SIGINT signal (a raised KeyboardInterrupt alone needs no signal delivery)."""
    for node in ast.walk(function):
        if isinstance(node, ast.Attribute) and node.attr == 'SIGINT':
            return True
        if isinstance(node, ast.Name) and node.id == 'SIGINT':
            return True
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in {'SIGINT', 'INT'}:
            return True
    return any('SIGINT' in ast.unparse(deco) for deco in function.decorator_list)


def shard_limit(text):
    minutes, _, since = text.partition('@')
    return float(minutes), since


def main(argv=None):
    parser = argparse.ArgumentParser(prog='python -m tests.devtools.flake_census', description=__doc__,
                                     epilog=DOWNLOAD, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('evidence', nargs='?', type=Path, help='directory of downloaded CI evidence')
    parser.add_argument('--repo', type=Path, default=None, help='git checkout for diff-caused and limits')
    parser.add_argument('--out', type=Path, default=None, help='write the JSON report here (default: stdout)')
    parser.add_argument('--signals', action='store_true', help='static signal checks of --repo (or .) only')
    parser.add_argument('--cv', type=float, default=1.0,
                        help='coefficient of variation above which a test is timing (default 1.0: the top 1%% of '
                             'tests of 0.1 s or more over 30 days of CI to 2026-12-10)')
    parser.add_argument('--cv-min-mean', type=float, default=0.1)
    parser.add_argument('--cv-min-runs', type=int, default=5)
    parser.add_argument('--shard-limit', type=shard_limit, action='append', metavar='MINUTES[@SINCE]',
                        help="the unit job's timeout-minutes in ci.yml, from an ISO time on (repeatable; "
                             "default 25): a cancelled shard that ran this long hit it")
    args = parser.parse_args(argv)
    if args.signals:
        data = signals((args.repo or Path('.')).resolve())
    elif args.evidence is None or not args.evidence.is_dir():
        parser.error('an evidence directory is required (see the download commands below)')
    else:
        data = report(args.evidence, args.repo.resolve() if args.repo else None, args)
    text = json.dumps(data, indent=1, sort_keys=True) + '\n'
    if args.out:
        args.out.write_text(text)
        if not args.signals:
            print(json.dumps({'per_class': data['per_class'], 'runs_read': data['runs_read'],
                              'failures_per_100_runs_known': data['failures_per_100_runs_known']}))
    else:
        sys.stdout.write(text)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
