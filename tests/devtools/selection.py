"""Ranked, timed test selection for a diff, with a guarded run that labels unstable tests.

    python -m tests.devtools.selection [--base REF] [--budget 2m|10m|full] [--json] [--run]
                                       [--host-factor F] [--rates FILE]

Changed paths are local_verify.changed_paths: committed since the merge-base with --base, plus
every dirty path. The selection is scripts/local_selection.py's, unchanged in meaning (import
closure, string references to a changed file, context-map evidence suites, broad inputs select
the whole tree), computed in one pass over an index of the word-boundary substrings of every
string literal, plus the repository-reference rule below. Inside it, tests are ranked by class,
cheapest first within each class (CI seconds from tests/unit-durations.json, times a host factor):

  A  changed test files
  B  tests whose own literals name a changed file, that import a changed module directly, or
     that the context map names for a changed boundary
  C  tests that import a changed module at distance 2
  D  the rest of local_selection's closure, then the tests the repository-reference rule adds
  E  the rest of the tree, when a broad input selects it

Repository-reference rule (derived from the test sources, no list): in every module under tests/,
a path expression rooted at a name bound to Path(__file__) (followed through .parent, .parents[k],
"/" with string constants, joinpath, resolve, str, and imports between test modules), or a string
literal that names a directory of the tree, refers to a repository path. A changed path at or
under that path selects the module; a glob, rglob, iterdir, os.walk or "git ls-files" call scans
it, and selects it for a changed path its pattern matches (rglob("*") on the root: every path).
A helper module's references select the test modules that import it.

--budget cuts the ranked list at that many estimated seconds on this host; full is everything.
--run refuses (exit 2) when SIGINT is ignored, another pytest runs from this tree, .tools/bin
lacks a pinned client the tests look up, or the interpreter does not import this tree's src;
then it runs the budget once in the foreground through ~/.local/bin/mfr-pytest and re-runs each
failed test once, alone. Exit codes: 0 selected, or ran and all passed; 1 real failures or an
incomplete run; 2 refused or no change; 3 only unstable failures (passed alone: never green).
The result file under $XDG_STATE_HOME/mainframe-rag/devtools/selection/ is a working record, not
acceptance evidence.
"""
from __future__ import annotations

import argparse
import ast
import contextlib
import dataclasses
import fnmatch
import hashlib
import json
import os
import posixpath
import re
import signal
import statistics
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import local_selection as ls
from scripts import local_verify as lv

DEFAULT_HOST_FACTOR = 1 / 1.6
WRAPPER = Path.home() / '.local/bin/mfr-pytest'
WRAPPER_MEMORY_MB = '2000'
REPORT_ENV = 'DEVTOOLS_SELECTION_REPORT'
MAX_RERUNS = 25
_RUN = re.compile(r'[\w./-]+')
_PATH_CONTINUATIONS = {'parent', 'parents', 'resolve', 'absolute', 'joinpath'}
_SCAN_METHODS = {'glob': False, 'rglob': True, 'iterdir': False}
_PATH_CALLS = ('Path', 'PurePath', 'PurePosixPath', 'str')


def state_dir() -> Path:
    base = os.environ.get('XDG_STATE_HOME') or str(Path.home() / '.local/state')
    return Path(base) / 'mainframe-rag' / 'devtools'


# --- repository-reference rule -------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class Reference:
    owner: str                # module name of the tests/ module holding the reference
    path: str                 # repository-relative path; '' is the root (scans only)
    pattern: str | None       # None: the path and everything under it; else a scan's pattern
    recursive: bool = True

    def matches(self, changed: str) -> bool:
        if self.pattern is None:
            return changed == self.path or changed.startswith(self.path + '/')
        if self.path and not changed.startswith(self.path + '/'):
            return False
        rel = changed[len(self.path) + 1:] if self.path else changed
        if not self.recursive and '/' in rel:
            return False
        return fnmatch.fnmatchcase(PurePosixPath(rel).name, self.pattern.rsplit('/', 1)[-1])

    def describe(self) -> str:
        if self.pattern is None:
            return f'names {self.path}'
        where = self.path or 'the repository'
        return f'scans {where} for {self.pattern}' + (' (recursive)' if self.recursive else '')


def _join(base: str | None, part: str) -> str | None:
    if base is None or part.startswith('/'):
        return None
    joined = posixpath.normpath(posixpath.join(base, part)) if base else posixpath.normpath(part)
    if joined == '.':
        return ''
    return None if joined.startswith('..') else joined


def _up(path: str | None, levels: int) -> str | None:
    if path is None:
        return None
    parts = [p for p in path.split('/') if p]
    return None if levels > len(parts) else '/'.join(parts[:len(parts) - levels])


class _Paths:
    """Evaluates path expressions of one module to repository-relative paths."""

    def __init__(self, rel: str, env: dict[str, str]):
        self.rel, self.env = rel, env

    def ev(self, node: ast.AST) -> str | None:
        if isinstance(node, ast.Name):
            return self.env.get(node.id)
        if isinstance(node, ast.Attribute) and node.attr == 'parent':
            return _up(self.ev(node.value), 1)
        if (isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute)
                and node.value.attr == 'parents' and isinstance(node.slice, ast.Constant)
                and isinstance(node.slice.value, int)):
            return _up(self.ev(node.value.value), node.slice.value + 1)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            right = node.right
            if isinstance(right, ast.Constant) and isinstance(right.value, str):
                return _join(self.ev(node.left), right.value)
            return None
        if isinstance(node, ast.Call):
            return self._call(node)
        return None

    def _call(self, node: ast.Call) -> str | None:
        func = node.func
        if isinstance(func, ast.Name) and func.id in _PATH_CALLS and len(node.args) == 1:
            arg = node.args[0]
            if isinstance(arg, ast.Name) and arg.id == '__file__':
                return self.rel
            return self.ev(arg)
        if isinstance(func, ast.Attribute) and func.attr in ('resolve', 'absolute') and not node.args:
            return self.ev(func.value)
        if isinstance(func, ast.Attribute) and func.attr == 'joinpath':
            path = self.ev(func.value)
            for arg in node.args:
                if not (isinstance(arg, ast.Constant) and isinstance(arg.value, str)):
                    return None
                path = _join(path, arg.value)
            return path
        return None


@dataclasses.dataclass
class _Module:
    """One traversal of a tests/ module: what the reference rule reads from it."""
    rel: str
    nodes: list[tuple[ast.AST, ast.AST | None]]   # (node, parent) for every node
    assigned: list[tuple[str, ast.AST]]
    imports: list[ast.ImportFrom]
    which: set[str]
    params: set[str]                                # function parameter names: never a fixed path

    @classmethod
    def read(cls, rel: str, tree: ast.AST) -> _Module:
        nodes: list[tuple[ast.AST, ast.AST | None]] = [(tree, None)]
        stack = [tree]
        while stack:
            node = stack.pop()
            for field in node._fields:
                value = getattr(node, field, None)
                children = value if isinstance(value, list) else (value,)
                for child in children:
                    if isinstance(child, ast.AST):
                        nodes.append((child, node))
                        stack.append(child)
        assigned: list[tuple[str, ast.AST]] = []
        imports: list[ast.ImportFrom] = []
        which: set[str] = set()
        params = {node.arg for node, _ in nodes if isinstance(node, ast.arg)}
        for node, _ in nodes:
            if isinstance(node, ast.Assign) and len(node.targets) == 1 \
                    and isinstance(node.targets[0], ast.Name):
                assigned.append((node.targets[0].id, node.value))
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value:
                assigned.append((node.target.id, node.value))
            elif isinstance(node, ast.ImportFrom) and not node.level:
                imports.append(node)
            elif isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant) \
                    and isinstance(node.args[0].value, str):
                func = node.func
                if (func.attr if isinstance(func, ast.Attribute) else getattr(func, 'id', '')) == 'which':
                    which.add(node.args[0].value)
        return cls(rel, nodes, assigned, imports, which, params)


def _environment(module: _Module, imported: dict[str, str]) -> dict[str, str]:
    """Names bound to one repository path by every assignment of that name in the module."""
    rel, assigned = module.rel, module.assigned
    env = dict(imported)
    for _ in range(4):
        paths = _Paths(rel, env)
        values: dict[str, set[str | None]] = defaultdict(set)
        for name, value in assigned:
            values[name].add(paths.ev(value))
        new = {n: p for n, p in imported.items() if n not in values}
        new.update({n: p for n, v in values.items() if len(v) == 1 for p in v if p is not None})
        new = {n: p for n, p in new.items() if n not in module.params}
        if new == env:
            break
        env = new
    return env


def _scan_of_git(call: ast.Call, paths: _Paths) -> list[tuple[str, str | None]]:
    """The paths a "git ls-files" argv literal scans; empty when the call is not one."""
    if not call.args or not isinstance(call.args[0], (ast.List, ast.Tuple)):
        return []
    words = [e.value if isinstance(e, ast.Constant) and isinstance(e.value, str) else None
             for e in call.args[0].elts]
    if 'git' not in words or 'ls-files' not in words or words.index('git') > words.index('ls-files'):
        return []
    cwd = next((kw.value for kw in call.keywords if kw.arg == 'cwd'), None)
    base = '' if cwd is None else paths.ev(cwd)
    if base is None:
        return []
    if '--' in words:
        specs = words[words.index('--') + 1:]
        if specs and all(s is not None for s in specs):
            joined = [_join(base, s) for s in specs if s is not None]
            return [(j, None) for j in joined if j]
    return [(base, '*')]


def _maximal(node: ast.AST, parent: ast.AST | None) -> bool:
    """True when the path expression is not continued by its parent expression."""
    if isinstance(parent, ast.BinOp) and parent.left is node and isinstance(parent.op, ast.Div):
        return False
    if isinstance(parent, ast.Attribute) and (parent.attr in _PATH_CONTINUATIONS
                                              or parent.attr in _SCAN_METHODS):
        return False
    if isinstance(parent, ast.Subscript) and parent.value is node:
        return False
    if isinstance(parent, ast.Call) and isinstance(parent.func, ast.Name) \
            and parent.func.id in _PATH_CALLS:
        return False
    return not (isinstance(parent, (ast.Assign, ast.AnnAssign)) and parent.value is node)


def _scans(node: ast.Call, paths: _Paths, owner: str) -> set[Reference]:
    func, found = node.func, set()
    if isinstance(func, ast.Attribute) and func.attr in _SCAN_METHODS:
        base = paths.ev(func.value)
        if base is not None:
            arg = node.args[0] if node.args else None
            pattern = arg.value if isinstance(arg, ast.Constant) and isinstance(arg.value, str) \
                else '*'
            recursive = _SCAN_METHODS[func.attr] or '**' in pattern or '/' in pattern
            found.add(Reference(owner, base, pattern, recursive))
    elif (isinstance(func, ast.Attribute) and func.attr == 'walk'
          and isinstance(func.value, ast.Name) and func.value.id == 'os' and node.args):
        base = paths.ev(node.args[0])
        if base is not None:
            found.add(Reference(owner, base, '*', True))
    else:
        for git_base, git_pattern in _scan_of_git(node, paths):
            found.add(Reference(owner, git_base, git_pattern, True))
    return found


def references(module: _Module, env: dict[str, str], dirs: frozenset[str],
               owner: str) -> set[Reference]:
    rel = module.rel
    paths, found = _Paths(rel, env), set()
    for node, parent in module.nodes:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = node.value.strip('/')
            if '/' in text and text in dirs:
                found.add(Reference(owner, text, None))
            continue
        if isinstance(node, ast.Call):
            found |= _scans(node, paths, owner)
        if not isinstance(node, (ast.Name, ast.BinOp, ast.Call, ast.Attribute, ast.Subscript)):
            continue
        if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            continue
        path = paths.ev(node)
        if path and path != rel and _maximal(node, parent):
            found.add(Reference(owner, path, None))
    return found


def _test_count(tree: ast.AST) -> int:
    count = 0
    for node in getattr(tree, 'body', []):
        members = node.body if isinstance(node, ast.ClassDef) else [node]
        count += sum(1 for m in members if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))
                     and m.name.startswith('test'))
    return count


def tree_dirs(root: Path) -> frozenset[str]:
    """Every directory holding a tracked or untracked file (git), else every directory on disk."""
    listed = subprocess.run(['git', 'ls-files', '-co', '--exclude-standard', '-z'], cwd=root,
                            capture_output=True, check=False)
    files = [f for f in listed.stdout.decode(errors='replace').split('\0') if f] \
        if listed.returncode == 0 else []
    if not files:
        files = [p.relative_to(root).as_posix() for p in root.rglob('*') if p.is_file()]
    dirs: set[str] = set()
    for f in files:
        parts = f.split('/')[:-1]
        dirs.update('/'.join(parts[:i]) for i in range(1, len(parts) + 1))
    return frozenset(dirs)


# --- index and selection -------------------------------------------------------------------


@dataclasses.dataclass
class Index:
    root: Path
    graph: ls.Graph
    words: dict[str, frozenset[str]]       # word-boundary substring -> modules whose literal holds it
    references: tuple[Reference, ...]
    which: frozenset[str]                  # tool names the tests look up with which()
    test_counts: dict[str, int]            # test path -> test functions (for unrecorded files)
    seconds: dict[str, float]              # graph and index build seconds
    _closures: dict[str, frozenset[str]] = dataclasses.field(default_factory=dict)
    _file_hits: dict[str, frozenset[str]] = dataclasses.field(default_factory=dict)
    _odd: dict[str, frozenset[str]] = dataclasses.field(default_factory=dict)

    def closure(self, module: str) -> frozenset[str]:
        if module not in self._closures:
            self._closures[module] = frozenset(ls._closure(self.graph, {module}))
        return self._closures[module]

    def naming(self, words: list[str]) -> set[str]:
        """Modules with a literal naming one of the words under local_selection's boundaries."""
        found: set[str] = set()
        for word in words:
            if _RUN.fullmatch(word):
                found |= self.words.get(word, frozenset())
                continue
            if word not in self._odd:
                pattern = re.compile(r'(?<![\w.-])' + re.escape(word) + r'(?![\w])')
                self._odd[word] = frozenset(m for m, lits in self.graph.strings.items()
                                            if any(pattern.search(s) for s in lits))
            found |= self._odd[word]
        return found

    def tests_of(self, modules: set[str] | frozenset[str]) -> set[str]:
        paths = self.graph.paths
        return {paths[m] for m in modules if m in paths and ls.is_test_module(paths[m])}

    def file_hits(self, path: str) -> frozenset[str]:
        """Test paths reached through the modules that name the file, and their importers."""
        if path not in self._file_hits:
            modules: set[str] = set()
            for module in self.naming(words_of(path)):
                modules |= self.closure(module)
            self._file_hits[path] = frozenset(self.tests_of(modules))
        return self._file_hits[path]


def words_of(path: str) -> list[str]:
    """The words local_selection._tokens builds patterns from, for one file."""
    words = [path]
    name = ls.module_name(path)
    if name:
        words.append(name)
    base = PurePosixPath(path).name
    if (path.startswith('scripts/') or not path.endswith('.py')) and base != '__init__.py':
        words.append(base)
    return words


def _candidates(literal: str) -> set[str]:
    """Every substring a word could match at local_selection's word boundaries."""
    found: set[str] = set()
    for run in _RUN.finditer(literal):
        text = run.group()
        starts = [0] + [i + 1 for i, c in enumerate(text) if c == '/']
        ends = [i for i, c in enumerate(text) if c in './-'] + [len(text)]
        found.update(text[a:b] for a in starts for b in ends if b > a)
    return found


def build_index(root: Path = ROOT, graph: ls.Graph | None = None,
                dirs: frozenset[str] | None = None) -> Index:
    started = time.perf_counter()
    graph = graph or ls.build_graph(root)
    graph_s = time.perf_counter() - started
    words: dict[str, set[str]] = defaultdict(set)
    for module, literals in graph.strings.items():
        for literal in literals:
            for candidate in _candidates(literal):
                words[candidate].add(module)
    dirs = tree_dirs(root) if dirs is None else dirs
    modules, which, counts = {}, set(), {}
    for module, rel in graph.paths.items():
        if not rel.startswith('tests/'):
            continue
        try:
            tree = ast.parse((root / rel).read_text(encoding='utf-8'), filename=rel)
        except (OSError, SyntaxError, UnicodeDecodeError):
            continue
        modules[module] = _Module.read(rel, tree)
        which |= modules[module].which
        if ls.is_test_module(rel):
            counts[rel] = _test_count(tree)
    envs = {m: _environment(mod, {}) for m, mod in modules.items()}
    for _ in range(2):
        for module, mod in modules.items():
            imported = {}
            for node in mod.imports:
                source = envs.get(node.module or '', {})
                for alias in node.names:
                    if alias.name in source:
                        imported[alias.asname or alias.name] = source[alias.name]
            envs[module] = _environment(mod, imported)
    refs = set()
    for module, mod in modules.items():
        refs |= references(mod, envs[module], dirs, module)
    return Index(root, graph, {k: frozenset(v) for k, v in words.items()},
                 tuple(sorted(refs, key=lambda r: (r.owner, r.path, r.pattern or '', r.recursive))),
                 frozenset(which), counts,
                 {'graph': round(graph_s, 2), 'index': round(time.perf_counter() - started - graph_s, 2)})


def select(index: Index, changed: list[str], *, force_t2: bool = False) -> ls.Selection:
    """local_selection.select, computed from the index (equal output, one pass over literals)."""
    root, graph = index.root, index.graph
    reasons: dict[str, set[str]] = defaultdict(set)
    broad, unmapped, harness = [], [], []
    for path in sorted(set(changed)):
        if ls._match_any(path, ls.BROAD_PATTERNS):
            broad.append(path)
            continue
        name = ls.module_name(path)
        affected = index.closure(name) if name else frozenset()
        files = {path} | {graph.paths[m] for m in affected if m in graph.paths}
        hits = index.tests_of(affected)
        for file in files:
            hits |= index.file_hits(file)
        hits |= set(graph.evidence.get(path, ()))
        for test in hits:
            reasons[test].add(path)
        if hits and hits <= ls.HARNESS_TESTS:
            harness.append(path)
        if not hits and (root / path).exists() and ls._match_any(path, ls.GUARDED_PATTERNS):
            unmapped.append(path)
    tier = 'T2' if broad or force_t2 else 'T1'
    tests = set(reasons) - ls.HARNESS_TESTS
    if tier == 'T2':
        tests |= {t for t in ls.all_unit_modules(root)
                  if t not in ls.SLOW_MODULES and t not in ls.HARNESS_TESTS}
    return ls.Selection(tier, tuple(sorted(tests)),
                        {k: tuple(sorted(v)) for k, v in sorted(reasons.items())
                         if k not in ls.HARNESS_TESTS},
                        tuple(broad), tuple(unmapped), tuple(harness))


@dataclasses.dataclass(frozen=True)
class Ranked:
    test: str
    rank: str             # A..E
    seconds: float        # CI seconds
    recorded: bool        # False: estimated from the test count times the default
    reason: str


@dataclasses.dataclass(frozen=True)
class Plan:
    changed: tuple[str, ...]
    selection: ls.Selection
    ranked: tuple[Ranked, ...]
    added_by_references: tuple[str, ...]
    select_s: float


def durations(root: Path, path: Path | None = None) -> tuple[dict[str, float], float]:
    data = json.loads((path or root / 'tests/unit-durations.json').read_text(encoding='utf-8'))
    per_file: dict[str, float] = defaultdict(float)
    for node, ms in data['ms'].items():
        per_file[node.split('::', 1)[0]] += ms / 1000
    return dict(per_file), data.get('default_ms', 5) / 1000


def plan(index: Index, changed: list[str], recorded: tuple[dict[str, float], float]) -> Plan:
    started = time.perf_counter()
    selection = select(index, changed)
    graph, (per_file, default_s) = index.graph, recorded
    narrow = [p for p in sorted(set(changed)) if p not in selection.broad]
    rank: dict[str, tuple[str, str]] = {}

    def offer(test: str, cls: str, why: str) -> None:
        if test not in ls.HARNESS_TESTS and (test not in rank or cls < rank[test][0]):
            rank[test] = (cls, why)

    for path in narrow:
        if ls.is_test_module(path) and (index.root / path).exists():
            offer(path, 'A', 'changed test file')
        for test in index.tests_of(index.naming(words_of(path))):
            offer(test, 'B', f'names {path}')
        for test in graph.evidence.get(path, ()):
            offer(test, 'B', f'context map suite for {path}')
        name = ls.module_name(path)
        if not name:
            continue
        frontier, seen = {name}, {name}
        for distance in (1, 2):
            frontier = {i for m in frontier for i in graph.importers.get(m, ()) if i not in seen}
            seen |= frontier
            for test in index.tests_of(frontier):
                offer(test, 'B' if distance == 1 else 'C', f'imports {name} (distance {distance})')
    for test in selection.tests:
        if test in selection.reasons:
            offer(test, 'D', 'import closure or a module naming: '
                  + ', '.join(selection.reasons[test][:3]))
    added = set()
    for ref in index.references:
        hit = next((p for p in narrow if ref.matches(p)), None)
        if hit is None:
            continue
        owner = graph.paths[ref.owner]
        tests = {owner} if ls.is_test_module(owner) else index.tests_of(index.closure(ref.owner))
        for test in tests:
            if test not in selection.tests and test not in ls.HARNESS_TESTS:
                added.add(test)
            via = '' if test == owner else f' (via {owner})'
            offer(test, 'D', f'{ref.describe()}{via}: {hit}')
    for test in selection.tests:
        offer(test, 'E', 'broad input selects the whole tree: ' + ', '.join(selection.broad))

    def cost(test: str) -> tuple[float, bool]:
        if test in per_file:
            return per_file[test], True
        return index.test_counts.get(test, 1) * default_s, False

    ranked = []
    for test, (cls, why) in rank.items():
        seconds, known = cost(test)
        ranked.append(Ranked(test, cls, round(seconds, 2), known, why))
    ranked.sort(key=lambda r: (r.rank, r.seconds, r.test))
    return Plan(tuple(sorted(set(changed))), selection, tuple(ranked), tuple(sorted(added)),
                round(time.perf_counter() - started, 3))


def budget_seconds(budget: str) -> float | None:
    if budget == 'full':
        return None
    match = re.fullmatch(r'(\d+)([sm])', budget)
    if not match:
        raise ValueError(f'refused: budget {budget!r}: use full or a number with s or m (2m, 10m)')
    return int(match.group(1)) * (60 if match.group(2) == 'm' else 1)


def cut(ranked: tuple[Ranked, ...], budget: float | None, factor: float) -> int:
    """How many of the ranked files fit the budget (host seconds), in order."""
    if budget is None:
        return len(ranked)
    total = 0.0
    for count, item in enumerate(ranked):
        total += item.seconds * factor
        if total > budget:
            return count
    return len(ranked)


# --- host factor, catch rates, load --------------------------------------------------------


def host_factor(explicit: float | None) -> tuple[float, str]:
    if explicit:
        return explicit, 'given with --host-factor'
    found = []
    folder = state_dir() / 'selection'
    for item in sorted(folder.glob('*.json'), reverse=True)[:50] if folder.is_dir() else ():
        try:
            run = json.loads(item.read_text(encoding='utf-8')).get('run', {})
        except (OSError, ValueError):
            continue
        if run.get('host_factor') and not run.get('loaded'):
            found.append(run['host_factor'])
        if len(found) == 5:
            break
    if found:
        return statistics.median(found), f'measured: median of the last {len(found)} recorded runs'
    return DEFAULT_HOST_FACTOR, 'default 1/1.6, no recorded run on a quiet host'


def catch_rate(rates: Path, budget: str) -> str:
    try:
        data = json.loads(rates.read_text(encoding='utf-8'))
        entry = data['budgets'][budget]
    except (OSError, ValueError, KeyError):
        return 'not measured'
    return (f"{entry['caught']} of {entry['of']} diff-caused (branch, test file) pairs "
            f"({100 * entry['caught'] / max(entry['of'], 1):.0f}%), replay {data.get('generated', '?')}")


def host_load() -> dict:
    meminfo = Path('/proc/meminfo').read_text().splitlines()
    mem = next((int(line.split()[1]) // 1024 for line in meminfo
                if line.startswith('MemAvailable:')), None)
    return {'mem_available_mb': mem, 'loadavg': Path('/proc/loadavg').read_text().split()[:3]}


# --- preflight and run ---------------------------------------------------------------------


class Refused(Exception):
    """One fixed line: why nothing ran."""


def sigint_ignored() -> bool:
    if signal.getsignal(signal.SIGINT) is signal.SIG_IGN:
        return True
    try:
        status = Path('/proc/self/status').read_text()
    except OSError:
        return False
    mask = next((line.split()[1] for line in status.splitlines() if line.startswith('SigIgn:')), '0')
    return bool(int(mask, 16) & (1 << (signal.SIGINT - 1)))


def preflight_process(root: Path) -> None:
    if sigint_ignored():
        raise Refused('refused: this process ignores SIGINT (started as a background job?); '
                      'tests that interrupt a child would fail; run it in the foreground')
    if lv.stray_pytest(root):
        raise Refused('refused: another pytest already runs from this tree; wait for it')


def _pins(root: Path) -> dict[str, str]:
    pins = {}
    for record in sorted((root / 'scripts/tools').glob('*-pin.txt')):
        fields = dict(line.split(':', 1) for line in record.read_text(encoding='utf-8').splitlines()
                      if ':' in line and not line.startswith('#'))
        digest = fields.get('binary-sha256', '').strip()
        if digest and 'linux' in fields.get('platforms', ''):
            pins[record.name.removesuffix('-pin.txt')] = digest
    return pins


def wrapper_python(root: Path) -> Path:
    """The interpreter ~/.local/bin/mfr-pytest uses: this tree's .venv, else the main checkout's."""
    own = root / '.venv/bin/python'
    if os.access(own, os.X_OK):
        return own
    common = lv.git(root, 'rev-parse', '--path-format=absolute', '--git-common-dir')
    return Path(common).parent / '.venv/bin/python' if common else own


def preflight_tools(root: Path, index: Index) -> None:
    for tool, digest in _pins(root).items():
        if tool not in index.which:
            continue
        binary = root / '.tools/bin' / tool
        actual = hashlib.sha256(binary.read_bytes()).hexdigest() if binary.is_file() else None
        if actual != digest:
            raise Refused(f'refused: .tools/bin lacks the pinned {tool} client '
                          f"(scripts/tools/{tool}-pin.txt); link the main checkout's .tools")
    env = dict(os.environ, PYTHONPATH=str(root / 'src'),
               PATH=os.pathsep.join([str(root / '.tools/bin'), os.environ.get('PATH', '')]))
    try:
        lv.check_interpreter(root, wrapper_python(root), env)
    except lv.Refusal:
        raise Refused("refused: the interpreter the run would use does not import this "
                      "worktree's src; run dev:setup in this worktree") from None


def _rows(report: Path) -> list[dict]:
    if not report.is_file():
        return []
    return [json.loads(line) for line in report.read_text(encoding='utf-8').splitlines() if line]


def outcomes(report: Path) -> dict[str, str]:
    """nodeid -> failed | passed | skipped: failed when any phase failed."""
    result: dict[str, str] = {}
    for row in _rows(report):
        node, outcome = row['nodeid'], row['outcome']
        if outcome == 'failed' or result.get(node) == 'failed':
            result[node] = 'failed'
        elif row['when'] == 'call' or outcome == 'skipped':
            result[node] = outcome
    return result


def _pytest(command: list[str], targets: list[str], report: Path, cwd: Path, env: dict[str, str],
            log: Path, echo: bool) -> int:
    report.unlink(missing_ok=True)
    env = dict(env, **{REPORT_ENV: str(report)})
    with open(log, 'w', encoding='utf-8') as sink:
        proc = subprocess.Popen([*command, *targets], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        assert proc.stdout is not None
        for line in proc.stdout:
            sink.write(line)
            if echo:
                sys.stdout.write(line)
        return proc.wait()


def run_and_label(command: list[str], targets: list[str], *, cwd: Path, env: dict[str, str],
                  work: Path, echo: bool = True) -> dict:
    """One run of the targets; each failed test re-run once, alone, to label it. Never green."""
    work.mkdir(parents=True, exist_ok=True)
    started = time.perf_counter()
    code = _pytest(command, targets, work / 'run.jsonl', cwd, env, work / 'run.log', echo)
    wall = time.perf_counter() - started
    first = outcomes(work / 'run.jsonl')
    failed = sorted(n for n, o in first.items() if o == 'failed')
    real, unstable, not_rerun = [], [], []
    for count, node in enumerate(failed):
        if count >= MAX_RERUNS:
            not_rerun.append({'test': node, 'why': f'more than {MAX_RERUNS} failures'})
            continue
        report = work / f'rerun-{count}.jsonl'
        rerun_code = _pytest(command, [node], report, cwd, env, work / f'rerun-{count}.log', False)
        alone = outcomes(report).get(node)
        if alone == 'failed':
            real.append(node)
        elif alone == 'passed':
            unstable.append(node)
        else:
            not_rerun.append({'test': node, 'why': f'no result for it alone (exit {rerun_code})'})
    incomplete = (code != 0 and not failed) or not first   # nothing recorded is never a pass
    exit_code = 1 if real or not_rerun or incomplete else 3 if unstable else 0
    spent: dict[str, float] = defaultdict(float)
    for row in _rows(work / 'run.jsonl'):
        spent[row['nodeid'].split('::', 1)[0]] += row.get('duration', 0.0)
    return {'exit': exit_code, 'pytest_exit': code, 'wall_s': round(wall, 1), 'tests': len(first),
            'failed_again': real, 'passed_alone_unstable': unstable, 'could_not_rerun': not_rerun,
            'incomplete': incomplete, 'file_seconds': dict(spent)}


def pytest_runtest_logreport(report) -> None:  # pytest hook, with -p tests.devtools.selection
    _record(report.nodeid, report.when, report.outcome, getattr(report, 'duration', 0.0))


def pytest_collectreport(report) -> None:  # pytest hook
    if report.failed:
        _record(report.nodeid, 'collect', 'failed', 0.0)


def _record(nodeid: str, when: str, outcome: str, duration: float) -> None:
    target = os.environ.get(REPORT_ENV)
    if target:
        with open(target, 'a', encoding='utf-8') as sink:
            sink.write(json.dumps({'nodeid': nodeid, 'when': when, 'outcome': outcome,
                                   'duration': duration}) + '\n')


# --- command line --------------------------------------------------------------------------


def changed_against(root: Path, base: str) -> tuple[dict, list[str]]:
    state = {'head': lv.git(root, 'rev-parse', 'HEAD') or None,
             'base': {'ref': base, 'sha': lv.git(root, 'merge-base', 'HEAD', base) or None},
             'dirty': lv.dirty_paths(lv.git_status(root))}
    return state, lv.changed_paths(root, state)


def defaults_report(root: Path, base: str, changed: list[str]) -> str | None:
    if not any(p.startswith(('src/', 'scripts/airgap/')) for p in changed):
        return None
    proc = subprocess.run([sys.executable, 'scripts/check_defaults_diff.py', 'report', '--base', base,
                           '--repo', str(root)], cwd=root, capture_output=True, text=True,
                          check=False, timeout=300)
    return proc.stdout.strip() or f'(check_defaults_diff exited {proc.returncode} with no report)'


def render(record: dict) -> str:
    sel, ranked, n, factor = (record['selection'], record['ranked'], record['in_budget'],
                              record['host_factor'])
    head = (f"selection: {len(record['changed'])} changed paths against {record['base']} "
            f"(merge-base {(record['base_sha'] or '?')[:8]}), head {(record['head'] or '?')[:8]}")
    rules = (f"rules: {sel['tier']}; graph {record['seconds']['graph']} s, index "
             f"{record['seconds']['index']} s, selection {record['seconds']['select']} s; "
             f"host factor {factor:.3f} ({record['host_factor_source']})")
    lines = [head, rules]
    if sel['broad']:
        lines.append('broad input: the whole tree is selected, as qa:local does: '
                     + ', '.join(sel['broad']))
    lines += [f'unmapped: no rule selects a test for {p} (qa:local refuses it)' for p in sel['unmapped']]
    inside, outside = ranked[:n], ranked[n:]

    def minutes(items: list[dict]) -> str:
        return f"{sum(i['seconds'] for i in items) * factor / 60:.1f} min"

    lines.append(f"budget {record['budget']}: {len(inside)} files, about {minutes(inside)}; "
                 f"left out {len(outside)} files, about {minutes(outside)}; "
                 f"catch rate in the replay: {record['catch_rate']}")
    for item in inside:
        mark = '' if item['recorded'] else ' (no recorded duration: test count x default)'
        lines.append(f"  {item['rank']} {item['test']}  {item['seconds'] * factor:.0f} s{mark}  "
                     f"{item['reason']}")
    if outside:
        lines.append('left out, first by rank: ' + ', '.join(
            f"{i['rank']} {i['test']}" for i in outside[:8]) + (' ...' if len(outside) > 8 else ''))
    if record['added_by_references']:
        lines.append(f"the repository-reference rule adds {len(record['added_by_references'])} "
                     'files to what local_selection selects')
    lines.append('command: ' + ' '.join(record['command']))
    return '\n'.join(lines)


def _report_run(outcome: dict) -> None:
    print(f"\nselection: ran {outcome['tests']} tests in {outcome['wall_s']} s, pytest exit "
          f"{outcome['pytest_exit']}; failed again (real): {len(outcome['failed_again'])}; "
          f"passed alone (unstable, not green): {len(outcome['passed_alone_unstable'])}; "
          f"could not re-run: {len(outcome['could_not_rerun'])}")
    for node in outcome['failed_again']:
        print(f'  real: {node}')
    for node in outcome['passed_alone_unstable']:
        print(f'  unstable: {node}')
    for item in outcome['could_not_rerun']:
        print(f"  could not re-run: {item['test']} ({item['why']})")
    if outcome['incomplete']:
        print('  the run did not complete, or recorded no test: not a pass')


def _run(root: Path, index: Index, files: list[str], recorded: dict[str, float],
         work: Path, host_load_start: dict) -> dict:
    if not files:
        raise Refused('refused: the budget holds no test file; widen --budget')
    preflight_tools(root, index)
    if not WRAPPER.exists():
        raise Refused('not run: no ~/.local/bin/mfr-pytest on this host; run the command above')
    command = [str(WRAPPER), '-m', WRAPPER_MEMORY_MB, str(root),
               '-p', 'no:cacheprovider', '-p', 'tests.devtools.selection']
    outcome = run_and_label(command, files, cwd=root, env=dict(os.environ), work=work)
    spent = outcome.pop('file_seconds')
    estimate = sum(recorded[f] for f in spent if f in recorded)
    actual = sum(s for f, s in spent.items() if f in recorded)
    complete = not outcome['incomplete'] and not outcome['could_not_rerun']
    outcome['host_factor'] = round(actual / estimate, 3) if estimate and complete else None
    outcome['load_end'] = host_load()
    busiest = max(float(outcome['load_end']['loadavg'][0]), float(host_load_start['loadavg'][0]))
    outcome['loaded'] = busiest > (os.cpu_count() or 1) / 2   # a loaded run never sets the factor
    return outcome


def main(argv: list[str] | None = None) -> int:
    """With --json, one JSON document on stdout at the end; everything else goes to stderr."""
    args = _parser().parse_args(argv)
    if not args.json:
        return _main(args)
    with contextlib.redirect_stdout(sys.stderr):
        code = _main(args)
    print(json.dumps(args.record, indent=1))
    return code


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog='python -m tests.devtools.selection',
                                     description=__doc__.split('\n\n')[0])
    parser.add_argument('--base', default='origin/main')
    parser.add_argument('--budget', default='10m', help='2m, 10m, full, or N s / N m')
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--run', action='store_true')
    parser.add_argument('--host-factor', type=float)
    parser.add_argument('--rates', type=Path, default=state_dir() / 'replay' / 'catch-rates.json')
    return parser


def _main(args: argparse.Namespace) -> int:
    root = ROOT
    args.record = {'refused': None}
    try:
        budget = budget_seconds(args.budget)
        if args.run:
            preflight_process(root)
        state, changed = changed_against(root, args.base)
    except (Refused, lv.Refusal, ValueError) as error:
        print(f'selection: {error}')
        args.record = {'refused': str(error)}
        return 2
    if not changed:
        print(f'selection: no change against {args.base}; nothing to select')
        args.record = {'refused': f'no change against {args.base}'}
        return 2
    load_start = host_load()
    index = build_index(root)
    recorded = durations(root)
    result = plan(index, changed, recorded)
    factor, source = host_factor(args.host_factor)
    n = cut(result.ranked, budget, factor)
    files = [r.test for r in result.ranked[:n]]
    command = ([str(WRAPPER), '-m', WRAPPER_MEMORY_MB, str(root), *files, '-p', 'no:cacheprovider']
               if WRAPPER.exists() else
               [f'PYTHONPATH={root}/src', 'python', '-m', 'pytest', '-p', 'no:cacheprovider', *files])
    stamp = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())
    record = {'schema': 1, 'when': stamp, 'root': str(root), 'base': args.base,
              'base_sha': state['base']['sha'], 'head': state['head'], 'dirty': state['dirty'],
              'changed': list(result.changed), 'selection': result.selection.as_record(),
              'ranked': [dataclasses.asdict(r) for r in result.ranked], 'in_budget': n,
              'added_by_references': list(result.added_by_references), 'budget': args.budget,
              'host_factor': factor, 'host_factor_source': source,
              'catch_rate': catch_rate(args.rates, args.budget),
              'seconds': {**index.seconds, 'select': result.select_s}, 'command': command,
              'load_start': load_start, 'defaults_report': defaults_report(root, args.base, changed)}
    args.record = record
    if record['defaults_report'] and any(p.startswith(('src/', 'scripts/airgap/'))
                                         for p in state['dirty']):
        record['defaults_report'] += ('\n(dirty paths are not in this report: it reads committed '
                                      'changes only; commit, then run it again)')
    out_dir = state_dir() / 'selection'
    out_dir.mkdir(parents=True, exist_ok=True)
    result_file = out_dir / f"{stamp}-{(state['head'] or 'nohead')[:8]}.json"
    print(render(record))
    if record['defaults_report']:
        print('\nDefaults and constants (scripts/check_defaults_diff.py report):\n'
              + record['defaults_report'])
    code = 0
    if args.run:
        try:
            record['run'] = _run(root, index, files, recorded[0], out_dir / f'{stamp}-run',
                                 load_start)
        except Refused as error:
            print(f'selection: {error}')
            record['run'] = {'refused': str(error)}
            code = 2
        else:
            _report_run(record['run'])
            code = record['run']['exit']
    record['result_file'] = str(result_file)
    result_file.write_text(json.dumps(record, indent=1), encoding='utf-8')
    print(f'result file: {result_file}')
    return code


if __name__ == '__main__':
    sys.exit(main())
