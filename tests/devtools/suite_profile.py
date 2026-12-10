"""Opt-in suite profile: where test time goes, by phase, fixture, subprocess and sleep.

Load it the way tests.ci_shard is loaded, and name an output directory::

    python -m pytest -p tests.devtools.suite_profile --suite-profile OUT tests/test_x.py

Without --suite-profile the plugin patches nothing and writes nothing. With it, the run writes
OUT/profile.json (per test, fixture, subprocess and sleep) and OUT/summary.txt (the shares).
--suite-profile-cprofile also writes OUT/session.prof (cProfile, main thread, whole session).

What is recorded, standard library only:
- per test: setup, call and teardown seconds from the report hooks, and the outcome;
- per fixture definition: setup seconds (inclusive, and its own share without fixtures it
  pulled in by request.getfixturevalue), the number of setups and of tests that requested it;
- per subprocess started through subprocess.Popen (subprocess.run and check_output included):
  the program's base name and argument count (never the arguments), wall seconds from start to
  reap, and the seconds the starting thread was blocked in Popen start, wait and communicate;
- per time.sleep call site: seconds and calls, by test, phase and fixture.
For each reaped subprocess it also records the CPU seconds of the children reaped meanwhile
(os.times: the child and the descendants it waited for) and the span of the kernel's last pid
across its life (system-wide, so an upper bound on the processes it started).

Main-thread time partitions each test's setup + call + teardown into: subprocess (blocked in
Popen), asleep (time.sleep outside a Popen wait), fixture (fixture setup without those two),
other setup, body (call without the above) and teardown (without the above). Sleeps and
subprocesses on other threads are listed but excluded from the partition (they overlap).
Not seen: processes started without subprocess.Popen (os.system, os.posix_spawn, os.fork),
grandchildren (a helm started by a shell script is inside the shell's seconds), sleeps bound
before the plugin loaded (from time import sleep in a module imported earlier), asyncio.sleep.
"""

from __future__ import annotations

import contextlib
import cProfile
import json
import os
import shutil
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

_clock = time.perf_counter
_real_sleep = time.sleep
_real_init = subprocess.Popen.__init__
_real_wait = subprocess.Popen.wait
_real_communicate = subprocess.Popen.communicate
_state = None


def pytest_addoption(parser):
    group = parser.getgroup('suite-profile')
    group.addoption('--suite-profile', metavar='DIR', default=None,
                    help='Write a time profile of this run (phases, fixtures, subprocesses, sleeps) to DIR.')
    group.addoption('--suite-profile-cprofile', action='store_true', default=False,
                    help='With --suite-profile, also write one cProfile file for the session.')


@pytest.hookimpl(tryfirst=True)
def pytest_load_initial_conftests(early_config, parser, args):
    # Patch before conftest files import product modules, so their sleeps are seen too.
    out = getattr(early_config.known_args_namespace, 'suite_profile', None)
    if out:
        _activate(out, getattr(early_config.known_args_namespace, 'suite_profile_cprofile', False))


def pytest_configure(config):
    out = config.getoption('--suite-profile')
    if not out:
        return
    _activate(out, config.getoption('--suite-profile-cprofile'))
    config.pluginmanager.register(_state, 'suite-profile-recorder')


def pytest_unconfigure(config):
    global _state
    if _state is not None:
        _state.stop()
        _state = None


def _activate(out, with_cprofile):
    global _state
    if _state is None:
        _state = _Recorder(Path(out), with_cprofile)
        _state.start()


def _program(args, kwargs):
    """The program's base name and argument count; never the arguments themselves."""
    if kwargs.get('shell'):
        return os.path.basename(os.fsdecode(kwargs.get('executable') or '/bin/sh')), None
    if isinstance(args, (str, bytes, os.PathLike)):
        first, argc = args, 0
    elif isinstance(args, (list, tuple)) and args:
        first, argc = args[0], len(args) - 1
    else:
        return 'unknown', None
    try:
        return os.path.basename(os.fsdecode(kwargs.get('executable') or first)), argc
    except TypeError:
        return 'unknown', argc


def _last_pid():
    """The kernel's most recent pid (system-wide): a span across a child is an upper bound on what it started."""
    try:
        with open('/proc/loadavg', 'rb') as handle:
            return int(handle.read().split()[-1])
    except (OSError, ValueError, IndexError):
        return None


def _median_start(argv):
    times = []
    for _ in range(5):
        start = _clock()
        try:
            proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL)
        except OSError:
            return None
        _real_wait(proc)
        times.append(_clock() - start)
    return round(statistics.median(times), 6)


class _Recorder:
    def __init__(self, out, with_cprofile):
        self.out = out
        self.with_cprofile = with_cprofile
        self.profiler = None
        self.lock = threading.Lock()
        self.local = threading.local()
        self.main = threading.main_thread()
        self.nodeid = None
        self.phase = None
        self.fixture_stack = []
        self.tests = {}
        self.fixtures = {}
        self.fixture_tests = {}
        self.fixture_time = {}
        self.blocked = {}
        self.processes = []
        self.sleeps = {}
        self.calibration = {}
        self.started = time.time()

    # -- patching --------------------------------------------------------------------------
    def start(self):
        recorder = self

        def sleep(seconds):
            start = _clock()
            try:
                return _real_sleep(seconds)
            finally:
                if not getattr(recorder.local, 'waiting', 0):
                    recorder.add_sleep(_clock() - start, sys._getframe(1))

        def popen_init(proc, args, *rest, **kwargs):
            program, argc = _program(args, kwargs)
            record = {'test': recorder.nodeid, 'phase': recorder.phase, 'fixture': recorder.fixture(),
                      'program': program, 'argc': argc, 'main_thread': recorder.on_main(),
                      'wall_s': None, 'started': False}
            record['pid0'] = _last_pid()
            record['cpu0'] = sum(os.times()[2:4])
            start = _clock()
            try:
                _real_init(proc, args, *rest, **kwargs)
                record['started'] = True
            finally:
                end = _clock()
                record['t0'] = start
                recorder.add_blocked(record, end - start)
                with recorder.lock:
                    recorder.processes.append(record)
                if record['started']:
                    with contextlib.suppress(AttributeError):
                        proc._suite_profile_record = record

        def blocking(real):
            def wrapper(proc, *args, **kwargs):
                recorder.local.waiting = getattr(recorder.local, 'waiting', 0) + 1
                start = _clock()
                try:
                    return real(proc, *args, **kwargs)
                finally:
                    recorder.local.waiting -= 1
                    end = _clock()
                    record = getattr(proc, '_suite_profile_record', None)
                    if recorder.local.waiting == 0 and record is not None:
                        recorder.add_blocked(record, end - start)
                    if record is not None and record['wall_s'] is None and proc.returncode is not None:
                        record['wall_s'] = round(end - record['t0'], 6)
                        # Children's CPU reaped meanwhile (this child and the descendants it waited for);
                        # other threads' children can add to it.
                        record['subtree_cpu_s'] = round(sum(os.times()[2:4]) - record['cpu0'], 6)
                        pid1 = _last_pid()
                        if pid1 is not None and record['pid0'] is not None and pid1 >= record['pid0']:
                            record['pid_span'] = pid1 - record['pid0']
            wrapper.__wrapped__ = real
            return wrapper

        popen_init.__wrapped__ = _real_init
        sleep.__wrapped__ = _real_sleep
        self.calibration = {name: _median_start(argv) for name, argv in (
            ('sh', ['sh', '-c', ':']), ('python', [sys.executable, '-c', 'pass']),
            ('python -I -S', [sys.executable, '-I', '-S', '-c', 'pass']),
            ('git', ['git', '--version']), ('helm', ['helm', 'version', '--short']))
            if shutil.which(argv[0])}
        time.sleep = sleep
        subprocess.Popen.__init__ = popen_init
        subprocess.Popen.wait = blocking(_real_wait)
        subprocess.Popen.communicate = blocking(_real_communicate)
        if self.with_cprofile:
            self.profiler = cProfile.Profile()
            self.profiler.enable()

    def stop(self):
        time.sleep = _real_sleep
        subprocess.Popen.__init__ = _real_init
        subprocess.Popen.wait = _real_wait
        subprocess.Popen.communicate = _real_communicate
        if self.profiler is not None:
            self.profiler.disable()
            self.profiler = None

    # -- context ---------------------------------------------------------------------------
    def on_main(self):
        return threading.current_thread() is self.main

    def fixture(self):
        return self.fixture_stack[-1][0] if self.fixture_stack and self.on_main() else None

    def key(self):
        return (self.nodeid, self.phase, self.fixture())

    def add_sleep(self, seconds, frame):
        site = f"{frame.f_globals.get('__name__', '?')}:{frame.f_code.co_name}"
        key = (self.nodeid, self.phase, self.fixture(), site, self.on_main())
        with self.lock:
            entry = self.sleeps.setdefault(key, [0.0, 0])
            entry[0] += seconds
            entry[1] += 1

    def add_blocked(self, record, seconds):
        record['blocked_s'] = record.get('blocked_s', 0.0) + seconds
        if record['main_thread']:
            key = (record['test'], record['phase'], record['fixture'])
            with self.lock:
                self.blocked[key] = self.blocked.get(key, 0.0) + seconds

    # -- hooks -----------------------------------------------------------------------------
    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_protocol(self, item, nextitem):
        self.nodeid = item.nodeid
        try:
            return (yield)
        finally:
            self.reap_late(item.nodeid)
            self.nodeid = self.phase = None

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_setup(self, item):
        self.phase = 'setup'
        info = getattr(item, '_fixtureinfo', None)
        for name in getattr(item, 'fixturenames', ()):
            defs = info.name2fixturedefs.get(name) if info is not None else None
            if defs:
                key = self.fixture_key(defs[-1])
                self.fixture_tests[key] = self.fixture_tests.get(key, 0) + 1
        return (yield)

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_call(self, item):
        self.phase = 'call'
        return (yield)

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_teardown(self, item, nextitem):
        self.phase = 'teardown'
        return (yield)

    @staticmethod
    def fixture_key(fixturedef):
        base = getattr(fixturedef, 'baseid', '') or ''
        return f'{base}::{fixturedef.argname}' if base else fixturedef.argname

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_fixture_setup(self, fixturedef, request):
        key = self.fixture_key(fixturedef)
        frame = [key, 0.0]
        self.fixture_stack.append(frame)
        start = _clock()
        try:
            return (yield)
        finally:
            elapsed = _clock() - start
            self.fixture_stack.pop()
            if self.fixture_stack:
                self.fixture_stack[-1][1] += elapsed
            entry = self.fixtures.setdefault(key, {'scope': fixturedef.scope, 'setups': 0,
                                                   'setup_s': 0.0, 'self_s': 0.0})
            entry['setups'] += 1
            entry['setup_s'] += elapsed
            entry['self_s'] += elapsed - frame[1]
            slot = (self.nodeid, self.phase)
            self.fixture_time[slot] = self.fixture_time.get(slot, 0.0) + elapsed - frame[1]

    def pytest_runtest_logreport(self, report):
        entry = self.tests.setdefault(report.nodeid, {'setup': 0.0, 'call': 0.0, 'teardown': 0.0,
                                                      'outcome': 'passed'})
        entry[report.when] = round(report.duration, 6)
        if report.failed:
            entry['outcome'] = 'failed' if report.when == 'call' else 'error'
        elif report.skipped and entry['outcome'] == 'passed':
            entry['outcome'] = 'skipped'

    def reap_late(self, nodeid):
        # Reaped by poll() or by asyncio, or still running: wall seconds unknown, counted as such.
        for record in self.processes:
            if record['test'] == nodeid and record['started'] and record['wall_s'] is None:
                record['open_after_test'] = True

    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self, session, exitstatus):
        if self.profiler is not None:
            self.profiler.disable()
        self.out.mkdir(parents=True, exist_ok=True)
        data = self.data()
        (self.out / 'profile.json').write_text(json.dumps(data, indent=1, sort_keys=True) + '\n')
        (self.out / 'summary.txt').write_text(summary_text(data))
        if self.profiler is not None:
            self.profiler.dump_stats(str(self.out / 'session.prof'))
            self.profiler = None

    def pytest_terminal_summary(self, terminalreporter):
        terminalreporter.write_line(f'suite profile: {self.out / "summary.txt"}')

    # -- output ----------------------------------------------------------------------------
    def data(self):
        processes = []
        for record in self.processes:
            row = {k: record.get(k) for k in ('test', 'phase', 'fixture', 'program', 'argc', 'main_thread',
                                               'wall_s', 'started', 'open_after_test', 'subtree_cpu_s', 'pid_span')}
            row['blocked_s'] = round(record.get('blocked_s', 0.0), 6)
            row['reaped_in_wait'] = record['wall_s'] is not None
            processes.append(row)
        sleeps = [{'test': t, 'phase': p, 'fixture': f, 'site': s, 'main_thread': m,
                   'seconds': round(v[0], 6), 'calls': v[1]}
                  for (t, p, f, s, m), v in sorted(self.sleeps.items(), key=lambda kv: -kv[1][0])]
        fixtures = {k: {**v, 'setup_s': round(v['setup_s'], 6), 'self_s': round(v['self_s'], 6),
                        'tests': self.fixture_tests.get(k, 0)} for k, v in self.fixtures.items()}
        partition = {}
        for nodeid, entry in self.tests.items():
            partition[nodeid] = self.partition(nodeid, entry)
        return {'schema_version': 1, 'python': sys.version.split()[0], 'started_unix': round(self.started, 3),
                'loadavg_end': list(os.getloadavg()), 'calibration_s': self.calibration,
                'tests': self.tests, 'partition': partition, 'fixtures': fixtures,
                'subprocesses': processes, 'sleeps': sleeps}

    def partition(self, nodeid, entry):
        sub = {k: v for k, v in self.blocked.items() if k[0] == nodeid}
        slp = {}
        for (t, p, f, _site, main), (seconds, _calls) in self.sleeps.items():
            if t == nodeid and main:
                slp[(t, p, f)] = slp.get((t, p, f), 0.0) + seconds
        in_fixture = sum(v for k, v in sub.items() if k[2]) + sum(v for k, v in slp.items() if k[2])

        def loose(phase):
            return (sum(v for k, v in sub.items() if k[1] == phase and not k[2])
                    + sum(v for k, v in slp.items() if k[1] == phase and not k[2]))
        fixture = {phase: self.fixture_time.get((nodeid, phase), 0.0) for phase in ('setup', 'call', 'teardown')}
        result = {
            'subprocess': sum(sub.values()),
            'asleep': sum(slp.values()),
            'fixture': sum(fixture.values()) - in_fixture,
            'setup_other': entry['setup'] - fixture['setup'] - loose('setup'),
            'body': entry['call'] - fixture['call'] - loose('call'),
            'teardown': entry['teardown'] - fixture['teardown'] - loose('teardown'),
        }
        return {k: round(v, 6) for k, v in result.items()}


def _group(program):
    name = program or 'unknown'
    if name.startswith('python'):
        return 'python'
    return name


def summary_text(data):
    """Plain-text shares from one profile.json (ids, counts and seconds only)."""
    lines = []
    tests = data['tests']
    total = sum(t['setup'] + t['call'] + t['teardown'] for t in tests.values())
    outcomes = {}
    for t in tests.values():
        outcomes[t['outcome']] = outcomes.get(t['outcome'], 0) + 1
    lines.append(f"tests {len(tests)} {dict(sorted(outcomes.items()))}; test seconds {total:.2f}; "
                 f"load at end {' '.join(f'{x:.2f}' for x in data['loadavg_end'])}")
    parts = {}
    for p in data['partition'].values():
        for k, v in p.items():
            parts[k] = parts.get(k, 0.0) + v
    lines.append('main-thread partition (seconds, share of test seconds):')
    for k in ('subprocess', 'asleep', 'fixture', 'setup_other', 'body', 'teardown'):
        v = parts.get(k, 0.0)
        lines.append(f'  {k:12} {v:9.2f}  {100 * v / total if total else 0:5.1f}%')
    lines.append('fixtures by own setup seconds (top 10): seconds, setups, tests, scope, fixture')
    ranked = sorted(data['fixtures'].items(), key=lambda kv: -kv[1]['self_s'])[:10]
    for k, v in ranked:
        lines.append(f"  {v['self_s']:8.2f} {v['setups']:6} {v['tests']:6}  {v['scope']:8} {k}")
    lines.append(f"subprocess start-up calibration (median of 5, seconds): {data['calibration_s']}")
    lines.append('subprocesses by program: count, wall s, blocked s, median wall s, start-up estimate s, '
                 'subtree CPU s, pid span (upper bound on processes started)')
    by = {}
    for p in data['subprocesses']:
        g = by.setdefault(_group(p['program']), [0, 0.0, 0.0, [], 0.0, 0])
        g[0] += 1
        g[1] += p['wall_s'] or 0.0
        g[2] += p['blocked_s']
        if p['wall_s'] is not None:
            g[3].append(p['wall_s'])
        g[4] += p.get('subtree_cpu_s') or 0.0
        g[5] += p.get('pid_span') or 0
    for name, (n, wall, blocked, walls, cpu, span) in sorted(by.items(), key=lambda kv: -kv[1][2]):
        cal = data['calibration_s'].get(name)
        est = f'{n * cal:.2f}' if cal else '-'
        med = f'{statistics.median(walls):.3f}' if walls else '-'
        lines.append(f'  {name:14} {n:6} {wall:9.2f} {blocked:9.2f} {med:>8} {est:>8} {cpu:9.2f} {span:8}')
    lines.append('sleeps by call site (top 15): seconds, calls, tests, main thread, site')
    sites = {}
    for s in data['sleeps']:
        g = sites.setdefault((s['site'], s['main_thread']), [0.0, 0, set()])
        g[0] += s['seconds']
        g[1] += s['calls']
        g[2].add(s['test'])
    for (site, main), (sec, calls, ts) in sorted(sites.items(), key=lambda kv: -kv[1][0])[:15]:
        lines.append(f'  {sec:8.2f} {calls:7} {len(ts):6} {"main" if main else "other":5} {site}')
    return '\n'.join(lines) + '\n'
