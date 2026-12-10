"""Replay of CI unit failures against the selection: classified causes and catch rates per budget.

    python -m tests.devtools.replay ROWS [--trains FILE] --out DIR [--work DIR]

ROWS holds one failure or pass per line, from read-only gh calls:
    <sha> <branch> FAILED <tests/x.py::node>     a unit test failed in a CI attempt at that commit
    <sha> <branch> GREEN <run>/<attempt>         every unit job of a CI attempt passed at that commit
--trains is a JSON list of defects that a train's whole-tree run found in its members:
    {"train", "base" (main when the train was built), "member" (head), "branch", "test",
     "label": "diff-caused" | "interaction"}

Each failure is classified by rule, first match wins:
  time-budget   the failing test function asserts an upper bound (< or <=) and either reads a
                clock (monotonic, perf_counter, time, process_time) or bounds a value whose name
                says time (elapsed, seconds, duration, took, wall)
  flaky         a CI attempt at the same commit passed every unit job
  external      the test failed on three or more unrelated branches (two branches are related
                when a failing commit of one lies between the other's base on main and its
                failing commit, as a member inside a train)
  diff-caused   it failed on one branch, and the branch's own commits from it to its next green
                commit (or its merged head) touch the test file or a module the test imports
  unclassified  anything else, with the reason
Train records keep their label; "interaction" (two members together) is reported apart.

Over the diff-caused (branch, test file) pairs it replays tests.devtools.selection on the tree of
the first failing commit with the changes since its base on main, and reports the catch rate and
median minutes of each budget and rule class, the misses, and the selection seconds. It writes
report.md, pairs.jsonl, failures.jsonl and catch-rates.json (read by the selection) into --out.
Durations are today's tests/unit-durations.json applied to older trees.
"""
from __future__ import annotations

import argparse
import ast
import json
import shutil
import statistics
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import local_selection as ls

from tests.devtools import selection as sel

BUDGETS = {'2m': 120.0, '10m': 600.0, 'full': None}
CLOCKS = {'monotonic', 'perf_counter', 'time', 'process_time', 'monotonic_ns', 'perf_counter_ns'}
TIME_WORDS = ('elapsed', 'seconds', 'duration', 'took', 'wall')


def git(*args: str, check: bool = False) -> str:
    proc = subprocess.run(['git', '-C', str(ROOT), *args], capture_output=True, text=True,
                          check=check)
    return proc.stdout.strip() if proc.returncode == 0 else ''


def is_ancestor(a: str, b: str) -> bool:
    return subprocess.run(['git', '-C', str(ROOT), 'merge-base', '--is-ancestor', a, b],
                          capture_output=True, check=False).returncode == 0


def read_rows(path: Path) -> tuple[dict[str, dict], set[str]]:
    failures: dict[str, dict] = {}
    green: set[str] = set()
    for line in path.read_text(encoding='utf-8').splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        sha, branch, kind, what = parts[:4]
        full = git('rev-parse', '--verify', '--quiet', f'{sha}^{{commit}}')
        if kind == 'GREEN' and full:
            green.add(full)
        elif kind == 'FAILED':
            entry = failures.setdefault(full or sha, {'branch': branch, 'tests': set(),
                                                      'known': bool(full)})
            entry['tests'].add(what)
    return failures, green


def test_function(sha: str, node: str) -> ast.FunctionDef | None:
    path, _, rest = node.partition('::')
    name = rest.split('[', 1)[0].split('::')[-1]
    source = git('show', f'{sha}:{path}')
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    for item in ast.walk(tree):
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == name:
            return item  # type: ignore[return-value]
    return None


def _named(node: ast.AST) -> set[str]:
    return {n.id if isinstance(n, ast.Name) else n.attr for n in ast.walk(node)
            if isinstance(n, (ast.Name, ast.Attribute))}


def bounds_time(function: ast.AST) -> bool:
    """An upper-bound assertion on a clock reading or on a value named for time."""
    clock = any(isinstance(n, ast.Call) and (n.func.attr if isinstance(n.func, ast.Attribute)
                                             else getattr(n.func, 'id', '')) in CLOCKS
                for n in ast.walk(function))
    for node in ast.walk(function):
        if not isinstance(node, ast.Assert):
            continue
        for compare in ast.walk(node.test):
            if isinstance(compare, ast.Compare) and any(isinstance(o, (ast.Lt, ast.LtE))
                                                        for o in compare.ops):
                names = _named(compare.left)
                if clock or any(w in n.lower() for n in names for w in TIME_WORDS):
                    return True
    return False


def merged_head(sha: str, main: list[str]) -> str | None:
    """The branch head a first-parent merge on main brought in with this commit."""
    lo, hi = 0, len(main) - 1
    if not main or not is_ancestor(sha, main[0]):
        return None
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if is_ancestor(sha, main[mid]):
            lo = mid
        else:
            hi = mid - 1
    parents = git('rev-list', '--parents', '-n', '1', main[lo]).split()
    return parents[2] if len(parents) > 2 else None


def base_of(sha: str, main: list[str]) -> str:
    """The branch's base on main: the main commit before the merge that brought it in."""
    if not main or not is_ancestor(sha, main[0]):
        return git('merge-base', sha, 'origin/main')
    lo, hi = 0, len(main) - 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if is_ancestor(sha, main[mid]):
            lo = mid
        else:
            hi = mid - 1
    merge = main[lo]
    if merge == sha:
        return git('rev-parse', f'{sha}^1')
    base = git('merge-base', sha, f'{merge}^1')
    return base if base and base != sha else git('rev-parse', f'{sha}^1')


def unrelated_groups(shas_by_branch: dict[str, set[str]], base: dict[str, str]) -> int:
    branches = sorted(shas_by_branch)
    group = {b: b for b in branches}

    def find(b: str) -> str:
        while group[b] != b:
            b = group[b]
        return b

    for i, a in enumerate(branches):
        for b in branches[i + 1:]:
            if any(x == y or _inside(x, y, base) or _inside(y, x, base)
                   for x in shas_by_branch[a] for y in shas_by_branch[b]):
                group[find(a)] = find(b)
    return len({find(b) for b in branches})


def _inside(x: str, y: str, base: dict[str, str]) -> bool:
    """x is one of y's own commits: an ancestor of y that its base on main does not contain."""
    return is_ancestor(x, y) and not (base.get(y) and is_ancestor(x, base[y]))


def forward_files(graph: ls.Graph, test: str) -> set[str]:
    imports: dict[str, set[str]] = defaultdict(set)
    for target, importers in graph.importers.items():
        for importer in importers:
            imports[importer].add(target)
    module = ls.module_name(test)
    seen, stack = {module}, [module]
    while stack:
        for target in imports.get(stack.pop() or '', ()):
            if target not in seen:
                seen.add(target)
                stack.append(target)
    return {graph.paths[m] for m in seen if m in graph.paths}


class Trees:
    """Extracted trees (Python files and the context map) and their indexes, one per commit.

    Only Python files are extracted: a non-Python changed path is never reported unmapped here.
    """

    def __init__(self, work: Path):
        self.work = work
        self.cache: dict[str, tuple[sel.Index, float]] = {}

    def index(self, sha: str) -> tuple[sel.Index, float]:
        if sha not in self.cache:
            target = self.work / sha[:12]
            shutil.rmtree(target, ignore_errors=True)
            target.mkdir(parents=True)
            archive = subprocess.Popen(['git', '-C', str(ROOT), 'archive', sha, 'src', 'scripts',
                                        'tests', 'docs/agent-workflow.md', 'pyproject.toml'],
                                       stdout=subprocess.PIPE)
            subprocess.run(['tar', '-x', '-C', str(target), '--wildcards', '*.py',
                            'docs/agent-workflow.md', 'pyproject.toml'], stdin=archive.stdout,
                           check=True)
            archive.wait()
            listing = git('ls-tree', '-r', '-d', '--name-only', sha).splitlines()
            started = time.perf_counter()
            index = sel.build_index(target, dirs=frozenset(listing))
            self.cache[sha] = (index, time.perf_counter() - started)
        return self.cache[sha]


def classify(failures: dict[str, dict], green: set[str], main: list[str], trees: Trees) -> list[dict]:
    by_test: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    for sha, entry in failures.items():
        for node in entry['tests']:
            by_test[node.split('[', 1)[0]][entry['branch']].add(sha)
    base = {sha: base_of(sha, main) for sha, entry in failures.items() if entry['known']}
    groups = {test: unrelated_groups(branches, base) for test, branches in by_test.items()}
    green_by_branch: dict[str, list[str]] = defaultdict(list)
    for sha, entry in failures.items():
        if sha in green:
            green_by_branch[entry['branch']].append(sha)
    rows = []
    for sha, entry in sorted(failures.items()):
        for node in sorted(entry['tests']):
            rows.append(_classify_one(sha, entry, node, green, groups, main, trees))
    return rows


def _fix_commit(sha: str, branch: str, green: set[str], main: list[str]) -> str | None:
    later = [g for g in green if g != sha and is_ancestor(sha, g)]
    if later:
        return min(later, key=lambda g: int(git('show', '-s', '--format=%ct', g) or 0))
    head = merged_head(sha, main)
    if head and head != sha:
        return head
    tip = git('rev-parse', '--verify', '--quiet', f'origin/{branch}')
    return tip if tip and tip != sha and is_ancestor(sha, tip) else None


def _classify_one(sha: str, entry: dict, node: str, green: set[str], groups: dict[str, int],
                  main: list[str], trees: Trees) -> dict:
    row = {'sha': sha[:12], 'branch': entry['branch'], 'test': node}
    if not entry['known']:
        return {**row, 'cause': 'unclassified', 'why': 'commit not in the local clone'}
    function = test_function(sha, node)
    if function is not None and bounds_time(function):
        return {**row, 'cause': 'time-budget', 'why': 'asserts an upper bound on time'}
    if sha in green:
        return {**row, 'cause': 'flaky', 'why': 'an attempt at the same commit passed'}
    count = groups[node.split('[', 1)[0]]
    if count >= 3:
        return {**row, 'cause': 'external', 'why': f'failed on {count} unrelated branches'}
    if count == 2:
        return {**row, 'cause': 'unclassified', 'why': 'failed on two unrelated branches'}
    fix = _fix_commit(sha, entry['branch'], green, main)
    if fix is None:
        return {**row, 'cause': 'unclassified', 'why': 'no later green commit or merged head'}
    # Only the branch's own commits after the failure: not what a merge from main brought in.
    own = ['log', '--no-merges', '--format=', '--name-only', fix, f'^{sha}']
    fix_base = base_of(fix, main)
    touched = {p for p in git(*own, *([f'^{fix_base}'] if fix_base else [])).splitlines() if p}
    test_file = node.split('::', 1)[0]
    index, _ = trees.index(sha)
    needed = forward_files(index.graph, test_file) | {test_file}
    if touched & needed:
        return {**row, 'cause': 'diff-caused', 'fix': fix[:12],
                'why': 'the fix touched ' + ', '.join(sorted(touched & needed)[:3])}
    return {**row, 'cause': 'unclassified', 'fix': fix[:12],
            'why': 'the fix touched neither the test nor a module it imports'}


def replay_pair(sha: str, base: str, test: str, trees: Trees,
                recorded: tuple[dict[str, float], float], factor: float) -> dict:
    changed = [p for p in git('diff', '--name-only', base, sha).splitlines() if p]
    index, build_s = trees.index(sha)
    result = sel.plan(index, changed, recorded)
    order = [r.test for r in result.ranked]
    position = order.index(test) if test in order else None
    seconds = [r.seconds * factor for r in result.ranked]
    rank = result.ranked[position].rank if position is not None else None
    budgets: dict[str, dict] = {}
    classes: dict[str, dict] = {}
    row: dict = {'sha': sha[:12], 'base': base[:12], 'test': test, 'changed': len(changed),
           'tier': result.selection.tier, 'rank': rank,
           'stock': test in result.selection.tests, 'by_references': test in result.added_by_references,
           'at_min': round(sum(seconds[:position + 1]) / 60, 2) if position is not None else None,
           'build_s': round(build_s, 2), 'select_s': result.select_s, 'budgets': budgets,
           'classes': classes}
    for name, budget in BUDGETS.items():
        n = sel.cut(result.ranked, budget, factor)
        budgets[name] = {'caught': position is not None and position < n,
                                'min': round(sum(seconds[:n]) / 60, 2)}
    for upto in 'ABCDE':
        items = [s for r, s in zip(result.ranked, seconds, strict=True) if r.rank <= upto]
        classes[upto] = {'caught': rank is not None and rank <= upto,
                                'min': round(sum(items) / 60, 2)}
    stock_items = [s for r, s in zip(result.ranked, seconds, strict=True)
                   if r.test in result.selection.tests]
    classes['stock'] = {'caught': row['stock'], 'min': round(sum(stock_items) / 60, 2)}
    closure = [s for r, s in zip(result.ranked, seconds, strict=True)
               if r.test in result.selection.reasons]
    classes['closure'] = {'caught': test in result.selection.reasons,
                          'min': round(sum(closure) / 60, 2)}
    return row


def summarise(pairs: list[dict]) -> dict:
    def rate(key: str, kind: str) -> dict:
        caught = sum(1 for p in pairs if p[kind][key]['caught'])
        minutes = [p[kind][key]['min'] for p in {p['sha']: p for p in pairs}.values()]
        return {'caught': caught, 'of': len(pairs),
                'median_min': round(statistics.median(minutes), 1) if minutes else None}

    return {'budgets': {b: rate(b, 'budgets') for b in BUDGETS},
            'classes': {c: rate(c, 'classes') for c in CLASS_ROWS}}


CLASS_ROWS = {'A': 'A changed tests', 'B': 'A+B', 'C': 'A+B+C',
              'closure': 'local_selection rules on the non-broad paths (no whole-tree escalation)',
              'stock': 'local_selection as qa:local runs it (T1, or T2 when broad)',
              'D': 'A..D (adds the repository-reference rule)', 'E': 'A..E (whole tree when broad)'}


def _table(title: str, key: str, names: dict[str, str], views: list[tuple[str, dict]]) -> list[str]:
    head = '| ' + title + ' | ' + ' | '.join(f'{v} | median min' for v, _ in views) + ' |'
    lines = ['', head, '|' + '---|' * (1 + 2 * len(views))]
    for name, label in names.items():
        cells = [f"{s[key][name]['caught']} of {s[key][name]['of']} | {s[key][name]['median_min']}"
                 for _, s in views]
        lines.append(f'| {label} | ' + ' | '.join(cells) + ' |')
    return lines


def report(rows: list[dict], pairs: list[dict], interactions: list[dict], undecided: list[dict],
           views: list[tuple[str, dict]], factor: float) -> str:
    causes: dict[str, int] = defaultdict(int)
    for row in rows:
        causes[row['cause']] += 1
    stamp = time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())
    defects = {(p['source'], p['test']) for p in interactions}
    lines = ['# Replay of CI failures against the selection', '',
             (f'Generated {stamp}; host factor {factor:.3f}; durations: '
              'tests/unit-durations.json of the replaying tree.'), '',
             '## Failures by cause (test nodes)', '']
    lines += [f'- {cause}: {count}' for cause, count in sorted(causes.items())]
    lines += ['', (f'Units are (branch, test file) pairs. Diff-caused pairs: {len(pairs)}. '
                   f'Interaction defects (two members together; not in any rate): {len(defects)} '
                   f'({len(interactions)} member records).'),
              '', '## Catch rate by budget']
    lines += _table('Budget', 'budgets', {b: b for b in BUDGETS}, views)
    lines += ['', '## Catch rate by rule class (cumulative)']
    lines += _table('Class', 'classes', CLASS_ROWS, views)
    lines += ['', '## Misses at full (every replayed pair: diff-caused, undecided, interaction)', '']
    lines += [f"- {p['source']}: {p['branch']} {p['test']} ({p['changed']} changed paths): "
              'not selected by any rule'
              for p in [*pairs, *undecided, *interactions] if not p['budgets']['full']['caught']]
    lines += ['', '## Late catches (diff-caused; caught at full, not at 10m)', '']
    lines += [f"- {p['branch']} {p['test']}: class {p['rank']} at {p['at_min']} min"
              for p in pairs if p['budgets']['full']['caught'] and not p['budgets']['10m']['caught']]
    builds = [p['build_s'] for p in pairs]
    selects = [p['select_s'] for p in pairs]
    if builds:
        lines += ['', (f'Selection seconds: index build median {statistics.median(builds):.1f} s '
                       f'(max {max(builds):.1f}); selection median '
                       f'{statistics.median(selects):.3f} s (max {max(selects):.3f}).')]
    lines += ['', '## Unclassified', '']
    lines += [f"- {r['branch']} {r['test']}: {r['why']}" for r in rows if r['cause'] == 'unclassified']
    return '\n'.join(lines) + '\n'


def _first_failures(rows: list[dict], cause: str, skip: set) -> dict[tuple[str, str], str]:
    first: dict[tuple[str, str], tuple[int, str]] = {}
    for row in rows:
        key = (row['branch'], row['test'].split('::', 1)[0])
        if row['cause'] != cause or key in skip:
            continue
        sha = git('rev-parse', row['sha'])
        if not sha:
            continue
        when = int(git('show', '-s', '--format=%ct', sha) or 0)
        if key not in first or when < first[key][0]:
            first[key] = (when, sha)
    return {key: sha for key, (_, sha) in first.items()}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog='python -m tests.devtools.replay',
                                     description=__doc__.split('\n\n')[0])
    parser.add_argument('rows', type=Path)
    parser.add_argument('--trains', type=Path)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--work', type=Path)
    parser.add_argument('--host-factor', type=float, default=sel.DEFAULT_HOST_FACTOR)
    args = parser.parse_args(argv)
    args.out.mkdir(parents=True, exist_ok=True)
    trees = Trees(args.work or args.out / 'work')
    recorded = sel.durations(ROOT)
    main_line = git('rev-list', '--first-parent', 'origin/main').splitlines()
    failures, green = read_rows(args.rows)
    rows = classify(failures, green, main_line, trees)

    def replay_all(found: dict[tuple[str, str], str], source: str) -> list[dict]:
        return [{**replay_pair(sha, base_of(sha, main_line), test, trees, recorded,
                               args.host_factor), 'branch': branch, 'source': source}
                for (branch, test), sha in sorted(found.items())]

    caused = _first_failures(rows, 'diff-caused', set())
    pairs = replay_all(caused, 'ci')
    interactions: list[dict] = []
    for record in json.loads(args.trains.read_text(encoding='utf-8')) if args.trains else ():
        member = git('rev-parse', record['member'])
        base = git('merge-base', member, git('rev-parse', record['base']))
        pair = {**replay_pair(member, base, record['test'], trees, recorded, args.host_factor),
                'branch': record['branch'], 'source': f"train {record['train']}"}
        (interactions if record['label'] == 'interaction' else pairs).append(pair)
    undecided = replay_all(_first_failures(rows, 'unclassified', set(caused)), 'ci unclassified')
    shutil.rmtree(trees.work, ignore_errors=True)
    summary = summarise(pairs)
    strict = summarise([p for p in pairs if not p['source'].startswith('train ')])
    bracket = summarise(pairs + undecided)
    views = [('diff-caused', summary), ('diff-caused, non-train', strict),
             ('diff-caused + unclassified', bracket)]
    with open(args.out / 'failures.jsonl', 'w', encoding='utf-8') as sink:
        sink.writelines(json.dumps(r) + '\n' for r in rows)
    with open(args.out / 'pairs.jsonl', 'w', encoding='utf-8') as sink:
        sink.writelines(json.dumps(p) + '\n' for p in [*pairs, *interactions, *undecided])
    dates = sorted(d for d in (git('show', '-s', '--format=%cs', sha) for sha in {*failures, *green})
                   if d)
    counts = {'whole_tree': sum(1 for p in pairs if p['tier'] == 'T2'),
              'changed_test': sum(1 for p in pairs if p['rank'] == 'A' and p['tier'] != 'T2'),
              'train_records': sum(1 for p in pairs if p['source'].startswith('train ')),
              'ranking_rules': sum(1 for p in pairs if p['tier'] != 'T2' and p['rank'] != 'A'),
              'ranking_rules_train': sum(1 for p in pairs if p['tier'] != 'T2' and p['rank'] != 'A'
                                         and p['source'].startswith('train ')),
              'interactions': len({(p['source'], p['test']) for p in interactions})}
    rates = {'generated': time.strftime('%Y-%m-%d', time.gmtime()), 'host_factor': args.host_factor,
             'window': [dates[0], dates[-1]] if dates else None, 'pairs': counts,
             'budgets': summary['budgets'], 'classes': summary['classes'], 'non_train': strict,
             'with_unclassified': bracket}
    (args.out / 'catch-rates.json').write_text(json.dumps(rates, indent=1), encoding='utf-8')
    (args.out / 'report.md').write_text(report(rows, pairs, interactions, undecided, views,
                                               args.host_factor),
                                        encoding='utf-8')
    print(f"replay: {len(rows)} failed test nodes, {len(pairs)} diff-caused pairs; full catches "
          f"{summary['budgets']['full']['caught']} of {summary['budgets']['full']['of']}; "
          f"with {len(undecided)} unclassified pairs: {bracket['budgets']['full']['caught']} of "
          f"{bracket['budgets']['full']['of']}; report {args.out / 'report.md'}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
