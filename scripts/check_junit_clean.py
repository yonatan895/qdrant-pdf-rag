#!/usr/bin/env python3
"""Fail unless a pytest JUnit report shows executed tests and no skip/xfail/failure.

Offline GitLab gate (pytest's exit status lets skip/xfail pass); reuses ci_evidence.junit_bytes'
counting rule so both CIs reject the same reports. With --selection the report must also hold
exactly the tests that pytest selection collects, so a narrowed or partial run is not a pass;
with --witnesses it must hold the lane's named witnesses, by the rule GitHub's acceptance
applies (scripts/acceptance_evidence.py owns the names). It never grants acceptance by itself.
"""
from __future__ import annotations

import argparse
import os
import re
import shlex
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.ci_evidence import junit_bytes

# Options a project variable could narrow a run with: the collection below never inherits them.
AMBIENT = ('PYTEST_ADDOPTS', 'PYTEST_PLUGINS')


def junit_key(nodeid: str) -> tuple[str, str]:
    """The (classname, name) pytest's JUnit writer records for a node id."""
    path, bracket, params = nodeid.partition('[')
    names = path.split('::')
    names[0] = re.sub(r'\.py$', '', names[0].replace('/', '.'))
    names[-1] += bracket + params
    return '.'.join(names[:-1]), names[-1]


def collected(selection: str) -> Counter[tuple[str, str]]:
    """What `selection` collects, read from a fresh pytest that inherits no ambient option.

    Its output is parsed, so it is never coloured, whatever FORCE_COLOR or PY_COLORS say."""
    if not shlex.split(selection):
        raise ValueError('no selection')
    env = {key: value for key, value in os.environ.items() if key not in AMBIENT}
    proc = subprocess.run(
        [sys.executable, '-m', 'pytest', '-o', 'addopts=', '-p', 'no:cacheprovider', '--collect-only', '-q',
         '--disable-warnings', '--color=no', *shlex.split(selection)],
        cwd=ROOT, env=env, capture_output=True, text=True, check=False)
    listed = proc.stdout.split('\n\n', 1)[0].splitlines()
    total = re.search(r'(?m)^(\d+)(?:/\d+)? tests? collected\b', proc.stdout)
    if proc.returncode or not total or int(total.group(1)) != len(listed) or not listed \
            or not all('::' in line for line in listed):
        raise ValueError('selection not collected')
    return Counter(junit_key(line) for line in listed)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(allow_abbrev=False,
                                     usage='check_junit_clean.py [--selection=PYTEST_ARGS] [--witnesses=LANE] JUNIT_XML')
    parser.add_argument('--selection')
    parser.add_argument('--witnesses')
    parser.add_argument('report')
    args = parser.parse_args(argv)
    require_witnesses = None
    if args.witnesses is not None:
        # Imported only here: the lanes without named witnesses keep their import surface.
        from scripts import acceptance_evidence
        if args.witnesses not in acceptance_evidence.LANE_WITNESSES:
            parser.error('no named witnesses are defined for that lane')
        require_witnesses = acceptance_evidence.require_witnesses
    try:
        raw = Path(args.report).read_bytes()
        counts = junit_bytes(raw)
    except (OSError, ValueError, ET.ParseError):
        print('FAIL: test report missing, unreadable or empty', file=sys.stderr)
        return 1
    bad = {key: counts[key] for key in ('failed', 'errors', 'skipped') if counts[key]}
    if bad:
        print(f'FAIL: executed={counts["executed"]} but {bad}; skips and xfails are not '
              'passes in this lane', file=sys.stderr)
        return 1
    print(f'ok: {counts["executed"]} tests executed, none skipped, xfailed or failing')
    if args.selection is not None:
        try:
            expected = collected(args.selection)
        except (OSError, ValueError):
            print('FAIL: the selection could not be collected, so the report cannot be shown to be whole',
                  file=sys.stderr)
            return 1
        executed = Counter((case.get('classname') or '', case.get('name') or '')
                           for case in ET.fromstring(raw).iter('testcase'))
        if executed != expected:
            missing = sorted((expected - executed).elements())
            print(f'FAIL: the report holds {counts["executed"]} tests but the selection collects '
                  f'{sum(expected.values())}; {len(missing)} collected tests are not in the report and '
                  f'{sum((executed - expected).values())} reported tests are not in the collection',
                  file=sys.stderr)
            for classname, name in missing[:5]:
                print(f'  not run: {classname}::{name}', file=sys.stderr)
            return 1
        print(f'ok: the report holds exactly the {sum(expected.values())} tests the selection collects')
    if require_witnesses is not None:
        try:
            require_witnesses(args.witnesses, raw)
        except ValueError:
            print(f'FAIL: the report lacks a named witness of {args.witnesses}, or repeats one; '
                  'counts cannot stand in for named witnesses', file=sys.stderr)
            return 1
        print(f'ok: every named witness of {args.witnesses} is in the report')
    return 0


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1:]))
