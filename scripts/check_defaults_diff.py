#!/usr/bin/env python3
"""List the defaults, constants and prompt bytes a git diff adds, changes or removes.

    check_defaults_diff.py report [--base REV] [--head REV] [--repo DIR]
    check_defaults_diff.py check --pr-body FILE [--base REV] [--head REV] [--repo DIR]

`report` prints a markdown table to paste under the PR body's "Defaults and constants"
heading. `check` exits 1 unless that section names every reported site, by its identifier
or by file:line (docs/agent-workflow.md#git-workflow). The diff runs from the merge base of
--base (default origin/main) and --head (default HEAD) to --head. Exit 2: usage or git error.

Python (.py files and extensionless files with a python shebang, outside tests/) is read by its
syntax tree, never by pattern. Each site is keyed by module, enclosing qualified name and kind,
not by line, so moved code is not a change and literal arithmetic is compared by value:
  constant  module- and class-level assignments (annotated too) of literal values: numbers,
            strings, bools, None, containers of literals, arithmetic and shifts of literals,
            and calls whose arguments are all literals (frozenset(...), re.compile(...))
  field     pydantic/dataclass Field(...)/field(...) defaults and their bounds
  prompt    module/class constants named *PROMPT* or *INSTRUCTION*, whatever their value
  param     function and method parameter defaults
  argparse  add_argument(default=...) and set_defaults(...)
  env       environment fallbacks: a call that passes an environment-style key (UPPER_SNAKE)
            then a fallback (os.environ.get, os.getenv, setdefault, and helpers such as
            env(KEY, default), _int(KEY, default), count(values, KEY, default, cap),
            on_off(values, KEY, "on")), and `<call with KEY> or <literal>`
  kwarg     literal keyword arguments whose name says bound or unit (limit_name below)
  bound     ordered comparisons (<, <=, >, >=) against a numeric literal other than 0, 1, -1
Config files are read leaf by leaf: *.env.example (commented assignments too), Helm values
files, chart templates' `default` arguments, values.schema.json defaults and bounds, the
dev kit's managed OpenCode JSON (images/devkit/agents/*.json), ENV/ARG in Containerfile* and
Dockerfile*. Any byte change to an instruction file (images/devkit/agents/instructions/**, the
controller notes) is reported as prompt bytes changed. A file that cannot be read or parsed is
reported as a site of its own, never skipped.
"""
from __future__ import annotations

import argparse
import ast
import bisect
import copy
import difflib
import hashlib
import json
import re
import shlex
import subprocess
import sys
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import yaml

SECTION = "Defaults and constants"
SHOWN_MAX = 72
ENV_GETTERS = frozenset(("get", "getenv", "setdefault"))
# Calls that take a key-shaped string but are not environment fallbacks.
NOT_ENV = frozenset(("getattr", "hasattr", "setattr", "pop", "delenv", "setenv", "unsetenv"))
# Calls of literals that build a value: these builders, and constructors (a capitalised name such
# as Limits(...) or Path(...)); never a method call like values.get("X") or os.environ.get("X").
VALUE_CALLS = frozenset(("frozenset", "set", "tuple", "list", "dict", "bytes", "int", "float", "str",
                         "re.compile", "timedelta", "datetime.timedelta"))
NOT_CONSTANT_CALLS = frozenset(("TypeVar", "NewType", "ParamSpec", "TypeVarTuple"))
WRITERS = frozenset(("write_text", "write", "write_bytes"))
FIELD_CALLS = frozenset(("Field", "field"))
FIELD_KEEP = ("default", "default_factory", "ge", "gt", "le", "lt", "multiple_of", "min_length",
              "max_length", "max_digits", "decimal_places", "alias", "validation_alias",
              "serialization_alias")
PROMPT_WORDS = ("PROMPT", "INSTRUCTION")
# A keyword argument is limit-like when its name is a bound, a retry/time policy word or carries a
# unit: those are the timeouts, retries, limits and sizes the PR-body rule lists. Names without
# such a word (mode=, name=, check=) are behaviour switches, read elsewhere or not at all.
LIMIT_EXACT = frozenset((
    "timeout", "timeouts", "retries", "retry", "tries", "attempts", "limit", "backoff", "deadline",
    "interval", "delay", "ttl", "maxsize", "threshold", "budget", "grace", "window", "jitter",
    "stagger", "period", "size", "capacity", "concurrency", "workers", "top_k",
    "ge", "gt", "le", "lt"))
LIMIT_PREFIXES = ("max_", "min_", "timeout_", "retry_", "retries_", "backoff_", "limit_")
LIMIT_SUFFIXES = (
    "_timeout", "_retries", "_retry", "_attempts", "_limit", "_limits", "_max", "_min",
    "_threshold", "_interval", "_delay", "_ttl", "_backoff", "_budget", "_window", "_size",
    "_s", "_ms", "_us", "_ns", "_sec", "_secs", "_seconds", "_minutes", "_hours", "_days",
    "_bytes", "_kb", "_kib", "_mb", "_mib", "_gb", "_gib", "_tokens", "_chars", "_pct",
    "_percent", "_ratio")
TRIVIAL_BOUNDS = (0, 1, -1)
SCHEMA_KEYS = frozenset(("default", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum",
                         "minLength", "maxLength", "minItems", "maxItems", "pattern", "enum"))
KIT_AGENTS = "images/devkit/agents/"
PROMPT_FILES = ("images/devkit/agents/controller-notes.md",
                "charts/mainframe-rag/files/openwebui/prompts.json")  # and the instructions dir
INSTRUCTIONS_DIR = "images/devkit/agents/instructions/"


def limit_name(name: str) -> bool:
    low = name.lower()
    return (low in LIMIT_EXACT or low.startswith(LIMIT_PREFIXES)
            or low.endswith(LIMIT_SUFFIXES))


def env_shaped(text: str) -> bool:
    """UPPER_SNAKE with at least one underscore: QDRANT_URL, MFR_VM_MAX_PARALLEL."""
    parts = text.split("_")
    return (len(parts) > 1 and text[:1].isalpha() and text.isupper()
            and all(part and part.isalnum() and part.isascii() for part in parts))


@dataclass(frozen=True)
class Site:
    kind: str
    key: tuple[object, ...]  # identity within the file: never the line
    ident: str
    line: int
    shown: str  # the value's text, one line; the report cuts it
    same: str  # equality token: equal tokens mean an unchanged value
    context: str = ""  # the surrounding call or comparison, to align twins in source order


@dataclass(frozen=True)
class Change:
    status: str  # added, changed or removed
    path: str
    line: int
    kind: str
    ident: str
    old: str
    new: str
    token: str = ""  # the value's equality token, to recognise a site that only moved


def shown(text: str) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= SHOWN_MAX else flat[:SHOWN_MAX - 3] + "..."


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# --- Python ----------------------------------------------------------------------------------

class NotLiteral(Exception):
    """The expression is not built from literals alone."""


def dotted(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = dotted(node.value)
        return f"{base}.{node.attr}" if base else None
    return None


def callee(node: ast.Call) -> str:
    name = dotted(node.func)
    return name if name else "<call>"


def number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def fold(node: ast.expr) -> object:
    """The value of a literal expression, in a canonical form; NotLiteral otherwise."""
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, (ast.Tuple, ast.List)):
        return (type(node).__name__, tuple(fold(item) for item in node.elts))
    if isinstance(node, ast.Set):
        return ("Set", tuple(sorted(repr(fold(item)) for item in node.elts)))
    if isinstance(node, ast.Dict):
        pairs = []
        for key, value in zip(node.keys, node.values, strict=True):
            if key is None:
                raise NotLiteral
            pairs.append((repr(fold(key)), repr(fold(value))))
        return ("Dict", tuple(sorted(pairs)))
    if isinstance(node, ast.UnaryOp):
        operand = fold(node.operand)
        if isinstance(node.op, ast.USub) and number(operand):
            return -operand  # type: ignore[operator]
        if isinstance(node.op, ast.UAdd) and number(operand):
            return operand
        if isinstance(node.op, ast.Invert) and isinstance(operand, int):
            return ~operand
        raise NotLiteral
    if isinstance(node, ast.BinOp):
        return arithmetic(node.op, fold(node.left), fold(node.right))
    if isinstance(node, ast.Call):
        name = dotted(node.func)
        last = name.rsplit(".", 1)[-1] if name else ""
        if (not name or last in NOT_CONSTANT_CALLS
                or not (name in VALUE_CALLS or last[:1].isupper())
                or not (node.args or node.keywords)
                or any(isinstance(arg, ast.Starred) for arg in node.args)
                or any(kw.arg is None for kw in node.keywords)):
            raise NotLiteral
        return ("Call", name, tuple(fold(arg) for arg in node.args),
                tuple(sorted((str(kw.arg), repr(fold(kw.value))) for kw in node.keywords)))
    raise NotLiteral


def arithmetic(op: ast.operator, left: object, right: object) -> object:
    if isinstance(left, str) and isinstance(right, str) and isinstance(op, ast.Add):
        return left + right
    if not (number(left) and number(right)):
        raise NotLiteral
    a, b = left, right
    try:
        if isinstance(op, ast.Add):
            return a + b  # type: ignore[operator]
        if isinstance(op, ast.Sub):
            return a - b  # type: ignore[operator]
        if isinstance(op, ast.Mult):
            return a * b  # type: ignore[operator]
        if isinstance(op, ast.Div):
            return a / b  # type: ignore[operator]
        if isinstance(op, ast.FloorDiv):
            return a // b  # type: ignore[operator]
        if isinstance(op, ast.Mod):
            return a % b  # type: ignore[operator]
        if isinstance(op, ast.Pow) and abs(b) <= 64 and abs(a) <= 1 << 32:  # type: ignore[arg-type]
            return a ** b  # type: ignore[operator]
        if isinstance(a, int) and isinstance(b, int) and 0 <= b <= 256:
            if isinstance(op, ast.LShift):
                return a << b
            if isinstance(op, ast.RShift):
                return a >> b
        if isinstance(a, int) and isinstance(b, int):
            if isinstance(op, ast.BitOr):
                return a | b
            if isinstance(op, ast.BitAnd):
                return a & b
            if isinstance(op, ast.BitXor):
                return a ^ b
    except (ArithmeticError, ValueError):
        pass
    raise NotLiteral


def textual(value: object) -> bool:
    """A string, or a call of strings only (re.compile("...")): names, paths, messages, patterns."""
    if isinstance(value, (str, bytes)):
        return True
    return (isinstance(value, tuple) and len(value) == 4 and value[0] == "Call"
            and bool(value[2]) and all(isinstance(arg, str) for arg in value[2]))


def literal(node: ast.expr) -> str | None:
    """The equality token of a literal expression, or None."""
    try:
        return repr(fold(node))
    except NotLiteral:
        return None


def expression(node: ast.expr) -> str:
    """The equality token of any expression: its value when literal, else its tree."""
    token = literal(node)
    return token if token is not None else ast.dump(node)


def unset(node: ast.expr) -> bool:
    """None and "" mean "no default": a change to or from them shows as an addition or removal."""
    return isinstance(node, ast.Constant) and node.value in (None, "")


def default_value(node: ast.expr) -> bool:
    """A parameter or option default worth listing: a literal other than None and "", or a
    reference to a constant (DEFAULT_LIMIT, config.TIMEOUT_S). Callables and None are seams."""
    if unset(node):
        return False
    if literal(node) is not None:
        return True
    name = dotted(node)
    return bool(name) and env_shaped(str(name).rsplit(".", 1)[-1]) or (
        bool(name) and str(name).rsplit(".", 1)[-1].isupper())


def scope(qual: list[str]) -> str:
    return ".".join(qual) if qual else "<module>"


class PythonSites:
    """The default sites of one Python module."""

    def __init__(self, tree: ast.Module) -> None:
        self.sites: list[Site] = []
        self.consumed: set[int] = set()
        self.qual: list[str] = []
        self.level(tree.body, [])
        self.visit(tree)

    def add(self, kind: str, key: tuple[object, ...], ident: str, node: ast.AST, value: str,
            same: str, context: ast.AST | None = None) -> None:
        self.sites.append(Site(kind, key, ident, getattr(node, "lineno", 0), " ".join(value.split()),
                               same, ast.dump(context) if context is not None else ""))

    # Module and class level: assignments.
    def level(self, body: list[ast.stmt], qual: list[str]) -> None:
        for stmt in body:
            if isinstance(stmt, ast.ClassDef):
                self.level(stmt.body, [*qual, stmt.name])
            elif isinstance(stmt, ast.Assign):
                for target in stmt.targets:
                    self.assignment(stmt, target, stmt.value, qual)
            elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
                self.assignment(stmt, stmt.target, stmt.value, qual)
            elif isinstance(stmt, (ast.If, ast.Try, ast.TryStar, ast.With, ast.For, ast.While)):
                for block in ("body", "orelse", "finalbody"):
                    self.level(getattr(stmt, block, []), qual)
                for handler in getattr(stmt, "handlers", []):
                    self.level(handler.body, qual)

    def assignment(self, stmt: ast.stmt, target: ast.expr, value: ast.expr,
                   qual: list[str]) -> None:
        if isinstance(target, ast.Tuple) and isinstance(value, ast.Tuple):
            if len(target.elts) == len(value.elts):
                for item, item_value in zip(target.elts, value.elts, strict=True):
                    self.assignment(stmt, item, item_value, qual)
            return
        if not isinstance(target, ast.Name) or target.id.startswith("__"):
            return
        name = ".".join([*qual, target.id])
        key = ("assign", name)
        if (isinstance(value, ast.Call) and dotted(value.func)
                and str(dotted(value.func)).rsplit(".", 1)[-1] in FIELD_CALLS):
            parts = {kw.arg: kw.value for kw in value.keywords if kw.arg in FIELD_KEEP}
            if value.args and "default" not in parts:
                parts["default"] = value.args[0]
            if parts:
                self.consumed.add(id(value))
                text = ", ".join(f"{k}={ast.unparse(v)}" for k, v in sorted(parts.items()))
                same = repr(sorted((k, expression(v)) for k, v in parts.items()))
                self.add("field", key, name, stmt, text, same)
            return
        token = literal(value)
        prompt_like = token is None or isinstance(fold(value), str)
        if any(word in target.id.upper() for word in PROMPT_WORDS) and prompt_like:
            self.consumed.add(id(value))
            text = ast.unparse(value)
            self.add("prompt", key, name, stmt, f"sha256 {digest(text.encode())[:12]}",
                     expression(value))
            return
        if token is not None:
            self.consumed.add(id(value))
            self.add("text" if textual(fold(value)) else "constant", key, name, stmt,
                     ast.unparse(value), token)

    # Everywhere: parameters, calls, comparisons.
    def visit(self, node: ast.AST) -> None:
        if id(node) in self.consumed:
            return
        if isinstance(node, ast.ClassDef):
            for child in (*node.decorator_list, *node.bases, *node.keywords):
                self.visit(child)
            self.nested(node.name, node.body)
            return
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            self.parameters(node)
            for child in (*node.decorator_list, *node.args.defaults,
                          *(d for d in node.args.kw_defaults if d is not None)):
                self.visit(child)
            self.nested(node.name, node.body)
            return
        if isinstance(node, ast.Call):
            self.call(node)
        elif isinstance(node, ast.BoolOp):
            self.fallback(node)
        elif isinstance(node, ast.Compare):
            self.bound(node)
        for child in ast.iter_child_nodes(node):
            self.visit(child)

    def nested(self, name: str, body: list[ast.stmt]) -> None:
        self.qual.append(name)
        for stmt in body:
            self.visit(stmt)
        self.qual.pop()

    def parameters(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        args = node.args
        positional = [*args.posonlyargs, *args.args]
        pairs = list(zip(positional[len(positional) - len(args.defaults):], args.defaults,
                         strict=True))
        pairs += [(a, d) for a, d in zip(args.kwonlyargs, args.kw_defaults, strict=True)
                  if d is not None]
        qual = ".".join([*self.qual, node.name])
        for arg, default in pairs:
            if not default_value(default):
                continue
            self.add("param", ("param", qual, arg.arg), f"{qual}({arg.arg}=)", default,
                     ast.unparse(default), expression(default))

    def call(self, node: ast.Call) -> None:
        name = callee(node)
        last = name.rsplit(".", 1)[-1]
        where = scope(self.qual)
        if last == "add_argument":
            options = [a.value for a in node.args
                       if isinstance(a, ast.Constant) and isinstance(a.value, str)]
            option = max(options, key=lambda o: (o.startswith("--"), len(o)), default="?")
            receiver = ast.dump(node.func.value) if isinstance(node.func, ast.Attribute) else ""
            for kw in node.keywords:
                if kw.arg == "default" and default_value(kw.value):
                    self.add("argparse", ("argparse", where, receiver, option), option, node,
                             ast.unparse(kw.value), expression(kw.value), node)
        elif last == "set_defaults":
            for kw in node.keywords:
                token = literal(kw.value) if kw.arg else None
                if token is not None:
                    self.add("argparse", ("set_defaults", where, kw.arg), f"{kw.arg}=", node,
                             ast.unparse(kw.value), token)
        self.environment(node, name, last, where)
        # A dict literal written to a file is a config file: write_text(json.dumps({...})),
        # json.dump({...}, handle). A dumped dict that is logged or sent is a record, not config.
        if last == "dump" and node.args and isinstance(node.args[0], ast.Dict):
            self.serialized(node.args[0], where, name, ())
        if last in WRITERS:
            for inner in (n for arg in node.args for n in ast.walk(arg)):
                if (isinstance(inner, ast.Call) and callee(inner).endswith("dumps")
                        and inner.args and isinstance(inner.args[0], ast.Dict)):
                    self.serialized(inner.args[0], where, callee(inner), ())
        for kw in node.keywords:
            if kw.arg and limit_name(kw.arg) and last != "add_argument":
                token = literal(kw.value)
                if token is not None:
                    self.add("kwarg", ("kwarg", where, name, kw.arg), f"{last}({kw.arg}=)", kw,
                             ast.unparse(kw.value), token, node)

    def serialized(self, node: ast.Dict, where: str, name: str, path: tuple[str, ...]) -> None:
        """A dict literal written out as JSON or YAML is a config file: one site per literal leaf."""
        for key, value in zip(node.keys, node.values, strict=True):
            if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
                continue
            inner = (*path, key.value)
            if isinstance(value, ast.Dict):
                self.serialized(value, where, name, inner)
                continue
            token = literal(value)
            if token is not None and not unset(value):
                self.add("config", ("config", where, name, inner), ".".join(inner), value,
                         ast.unparse(value), token)

    def environment(self, node: ast.Call, name: str, last: str, where: str) -> None:
        if last in NOT_ENV:
            return
        for index, arg in enumerate(node.args):
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                if not env_shaped(arg.value):
                    continue
                rest = [*node.args[index + 1:],
                        *(kw.value for kw in node.keywords if kw.arg in ("default", "fallback"))]
                getter = last in ENV_GETTERS
                if all(unset(item) for item in rest):
                    return
                if getter or any(literal(item) is not None for item in rest):
                    text = ", ".join(ast.unparse(item) for item in rest)
                    same = repr([expression(item) for item in rest])
                    self.add("env", ("env", where, arg.value, name), arg.value, node, text, same,
                             node)
                return

    def fallback(self, node: ast.BoolOp) -> None:
        """`values.get(KEY) or "Z"`: an environment read with a literal fallback."""
        if not isinstance(node.op, ast.Or) or len(node.values) < 2:
            return
        first, last = node.values[0], node.values[-1]
        token = literal(last)
        if not isinstance(first, ast.Call) or token is None or unset(last):
            return
        keys = [a.value for a in first.args if isinstance(a, ast.Constant)
                and isinstance(a.value, str) and env_shaped(a.value)]
        if keys and callee(first).rsplit(".", 1)[-1] not in NOT_ENV:
            self.add("env", ("env-or", scope(self.qual), keys[0], callee(first)), keys[0], node,
                     f"or {ast.unparse(last)}", token)

    def bound(self, node: ast.Compare) -> None:
        if not any(isinstance(op, (ast.Lt, ast.LtE, ast.Gt, ast.GtE)) for op in node.ops):
            return
        found: list[ast.expr] = []
        for operand in (node.left, *node.comparators):
            sides = [operand]
            # A scale factor is a bound's part (2 * before); an offset (index + 2) is not.
            if (isinstance(operand, ast.BinOp) and literal(operand) is None
                    and isinstance(operand.op, (ast.Mult, ast.Div, ast.FloorDiv, ast.LShift))):
                sides = [operand.left, operand.right]
            for side in sides:
                try:
                    value = fold(side)
                except NotLiteral:
                    continue
                if number(value):
                    found.append(side)
        values = [fold(side) for side in found]
        if not any(value not in TRIVIAL_BOUNDS for value in values):
            return
        marked = {id(side) for side in found}
        shape = copy.deepcopy(node)
        for original, twin in zip(ast.walk(node), ast.walk(shape), strict=True):
            if id(original) in marked:
                twin.__class__ = ast.Name
                twin.__dict__.clear()
                twin.__dict__.update(id="_N", ctx=ast.Load())
        text = ", ".join(ast.unparse(side) for side in found)
        self.add("bound", ("bound", scope(self.qual), ast.dump(shape)), shown(ast.unparse(node)),
                 node, text, repr(values), node)


def python_sites(data: bytes) -> list[Site]:
    return PythonSites(ast.parse(data.decode("utf-8"))).sites


# --- Config files ----------------------------------------------------------------------------

def env_example_sites(data: bytes) -> list[Site]:
    sites = []
    for number_, raw in enumerate(data.decode("utf-8").splitlines(), 1):
        line = raw.strip()
        commented = line.startswith("#")
        line = line.lstrip("#").strip()
        line = line.removeprefix("export ").strip()
        key, sep, value = line.partition("=")
        if not sep or not env_shaped(key) and not key.isupper() or " " in key or not key:
            continue
        if value[:1] in ("'", '"'):
            end = value.find(value[0], 1)
            value = value[: end + 1] if end > 0 else value
        else:
            cut = [i for i, ch in enumerate(value) if ch == "#" and (i == 0 or value[i - 1] in " \t")]
            value = value[: cut[0]] if cut else value
        value = value.strip()
        kind_key = ("env-example", "commented" if commented else "set", key)
        sites.append(Site("env-example", kind_key, key, number_, shown(value or "(empty)"), value))
    return sites


def containerfile_sites(data: bytes) -> list[Site]:
    sites = []
    logical: list[tuple[int, str]] = []
    pending: list[str] = []
    start = 0
    for number_, raw in enumerate(data.decode("utf-8").splitlines(), 1):
        stripped = raw.strip()
        if stripped.startswith("#") or (not stripped and not pending):
            continue
        if not pending:
            start = number_
        if stripped.endswith("\\"):
            pending.append(stripped[:-1])
            continue
        pending.append(stripped)
        logical.append((start, " ".join(pending)))
        pending = []
    for line, text in logical:
        word, _, rest = text.partition(" ")
        instruction = word.upper()
        if instruction not in ("ENV", "ARG"):
            continue
        rest = rest.strip()
        try:
            tokens = shlex.split(rest, posix=True)
        except ValueError:
            tokens = rest.split()
        if instruction == "ENV" and tokens and "=" not in tokens[0]:
            name, _, legacy = rest.partition(" ")
            pairs: list[tuple[str, str | None]] = [(name, legacy.strip())]
        else:
            pairs = [(t.partition("=")[0], t.partition("=")[2] if "=" in t else None)
                     for t in tokens]
        for name, value in pairs:
            text_value = "(unset)" if value is None else value or "(empty)"
            sites.append(Site("containerfile", ("containerfile", instruction, name), name, line,
                              shown(f"{instruction} {text_value}"), repr(value)))
    return sites


class JsonLeaves:
    """A JSON reader that keeps each member's line; leaves are scalars and scalar lists."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.pos = 0
        self.newlines = [i for i, ch in enumerate(text) if ch == "\n"]
        self.leaves: list[tuple[tuple[str, ...], int, object]] = []

    def line(self, pos: int) -> int:
        return bisect.bisect_left(self.newlines, pos) + 1

    def space(self) -> None:
        while self.pos < len(self.text) and self.text[self.pos] in " \t\r\n":
            self.pos += 1

    def parse(self) -> list[tuple[tuple[str, ...], int, object]]:
        self.space()
        value = self.value((), self.line(self.pos))
        self.space()
        if self.pos != len(self.text):
            raise ValueError("trailing data")
        if not isinstance(value, (dict, list)) or value == [] or value == {}:
            self.leaves.append(((), 1, value))
        return self.leaves

    def value(self, path: tuple[str, ...], line: int) -> object:
        self.space()
        ch = self.text[self.pos: self.pos + 1]
        if ch == "{":
            return self.obj(path)
        if ch == "[":
            return self.array(path, line)
        if ch == '"':
            return self.string()
        end = self.pos
        while end < len(self.text) and self.text[end] not in ",]} \t\r\n":
            end += 1
        token = self.text[self.pos:end]
        self.pos = end
        return json.loads(token)

    def string(self) -> str:
        end = self.pos + 1
        while self.text[end] != '"':
            end += 2 if self.text[end] == "\\" else 1
        token = self.text[self.pos: end + 1]
        self.pos = end + 1
        return str(json.loads(token))

    def expect(self, ch: str) -> None:
        self.space()
        if self.text[self.pos: self.pos + 1] != ch:
            raise ValueError(f"expected {ch}")
        self.pos += 1

    def member(self, path: tuple[str, ...], line: int) -> object:
        value = self.value(path, line)
        if not isinstance(value, (dict, list)) or value in ([], {}):
            self.leaves.append((path, line, value))
        return value

    def obj(self, path: tuple[str, ...]) -> dict[str, object]:
        self.expect("{")
        out: dict[str, object] = {}
        self.space()
        if self.text[self.pos: self.pos + 1] == "}":
            self.pos += 1
            return out
        while True:
            self.space()
            line = self.line(self.pos)
            key = self.string()
            self.expect(":")
            out[key] = self.member((*path, key), line)
            self.space()
            if self.text[self.pos: self.pos + 1] == ",":
                self.pos += 1
                continue
            self.expect("}")
            return out

    def array(self, path: tuple[str, ...], line: int) -> list[object]:
        self.expect("[")
        start = len(self.leaves)
        items: list[object] = []
        self.space()
        if self.text[self.pos: self.pos + 1] == "]":
            self.pos += 1
            return items
        while True:
            self.space()
            items.append(self.member((*path, str(len(items))), self.line(self.pos)))
            self.space()
            if self.text[self.pos: self.pos + 1] == ",":
                self.pos += 1
                continue
            self.expect("]")
            break
        if not any(isinstance(item, (dict, list)) for item in items):
            # A list of scalars is one leaf: ["a", "b"] -> ["a", "b", "c"] is one change.
            del self.leaves[start:]
            self.leaves.append((path, line, items))
            return items
        return items


def json_sites(data: bytes, keep: Callable[[tuple[str, ...]], bool] = lambda path: True,
               kind: str = "json") -> list[Site]:
    sites = []
    for path, line, value in JsonLeaves(data.decode("utf-8")).parse():
        if not keep(path):
            continue
        token = json.dumps(value, sort_keys=True)
        ident = ".".join(path) or "<root>"
        sites.append(Site(kind, (kind, path), ident, line, shown(token), token))
    return sites


def schema_sites(data: bytes) -> list[Site]:
    return json_sites(data, lambda path: bool(path) and path[-1] in SCHEMA_KEYS
                      or len(path) > 1 and path[-2] in SCHEMA_KEYS, "schema")


def yaml_sites(data: bytes) -> list[Site]:
    sites: list[Site] = []

    def walk(node: yaml.Node, path: tuple[str, ...], line: int) -> None:
        if isinstance(node, yaml.MappingNode):
            if not node.value:
                leaf(path, line, "{}")
            for key, value in node.value:
                walk(value, (*path, str(key.value)), key.start_mark.line + 1)
        elif isinstance(node, yaml.SequenceNode):
            if all(isinstance(item, yaml.ScalarNode) for item in node.value):
                leaf(path, line, json.dumps([(i.tag, i.value) for i in node.value]))
            else:
                for index, item in enumerate(node.value):
                    walk(item, (*path, str(index)), item.start_mark.line + 1)
        elif isinstance(node, yaml.ScalarNode):
            leaf(path, line, json.dumps([node.tag, node.value]))

    def leaf(path: tuple[str, ...], line: int, token: str) -> None:
        value = json.loads(token)
        text = value[1] if isinstance(value, list) and len(value) == 2 and isinstance(
            value[0], str) and value[0].startswith("tag:") else token
        sites.append(Site("helm-values", ("helm-values", path), ".".join(path) or "<root>", line,
                          shown(str(text) if text != "" else "(empty)"), token))

    for document, root in enumerate(yaml.compose_all(data.decode("utf-8"), Loader=yaml.SafeLoader)):
        if root is not None:
            walk(root, (str(document),) if document else (), root.start_mark.line + 1)
    return sites


def template_tokens(action: str) -> Iterator[tuple[int, str]]:
    """Go-template action tokens with offsets: strings, parentheses, pipes and words."""
    pos = 0
    while pos < len(action):
        ch = action[pos]
        if ch.isspace():
            pos += 1
        elif ch in "()|":
            yield pos, ch
            pos += 1
        elif ch in "\"'`":
            end = pos + 1
            while end < len(action) and action[end] != ch:
                end += 2 if action[end] == "\\" and ch != "`" else 1
            yield pos, action[pos: end + 1]
            pos = end + 1
        else:
            end = pos
            while end < len(action) and not action[end].isspace() and action[end] not in "()|":
                end += 1
            yield pos, action[pos:end]
            pos = end


def numeric(text: str) -> bool:
    try:
        float(text)
    except ValueError:
        return False
    return True


def template_sites(data: bytes) -> list[Site]:
    text = data.decode("utf-8")
    sites = []
    pos = 0
    while (start := text.find("{{", pos)) >= 0:
        end = text.find("}}", start + 2)
        if end < 0:
            break
        tokens = list(template_tokens(text[start + 2:end]))
        pos = end + 2
        for index, (offset, token) in enumerate(tokens):
            if token != "default" or index + 1 >= len(tokens):
                continue
            argument = tokens[index + 1][1]
            quoted = argument[:1] in ("\"", "'", "`") and len(argument) > 2
            if not (quoted or argument in ("true", "false") or numeric(argument)):
                continue  # dict, list, "" and variables are structure or no default
            subject = "?"
            if index and tokens[index - 1][1] == "|":
                for _, earlier in reversed(tokens[:index - 1]):
                    if earlier.startswith((".", "$")):
                        subject = earlier
                        break
            elif index + 2 < len(tokens) and tokens[index + 2][1].startswith((".", "$")):
                subject = tokens[index + 2][1]
            line = text.count("\n", 0, start + 2 + offset) + 1
            sites.append(Site("helm-default", ("helm-default", subject), subject, line,
                              shown(f"default {argument}"), argument))
    return sites


def prompt_file_sites(data: bytes, path: str) -> list[Site]:
    return [Site("prompt-file", ("prompt-file",), path, 1,
                 f"sha256 {digest(data)[:12]}, {len(data)} B", digest(data))]


# --- The diff --------------------------------------------------------------------------------

def category(path: str, data: bytes) -> str | None:
    pure = PurePosixPath(path)
    name = pure.name
    if "tests" in pure.parts[:-1] or name == "conftest.py":
        return None
    if path.startswith(INSTRUCTIONS_DIR) or path in PROMPT_FILES:
        return "prompt-file"
    if name.endswith(".py"):
        return "python"
    if "." not in name and data.startswith(b"#!") and b"python" in data.split(b"\n", 1)[0]:
        return "python"
    if name.endswith(".env.example"):
        return "env-example"
    if name.startswith(("Containerfile", "Dockerfile")):
        return "containerfile"
    if name.endswith(".schema.json"):
        return "schema"
    if path.startswith(KIT_AGENTS) and name.endswith(".json") and "/" not in path[len(KIT_AGENTS):]:
        return "json"
    if pure.suffix in (".yaml", ".yml") and (name.startswith("values") or (
            pure.parts[:1] == ("charts",) and "values" in name)):
        return "helm-values"
    if pure.parts[:1] == ("charts",) and "templates" in pure.parts:
        return "helm-template"
    return None


def sites_of(kind: str, path: str, data: bytes) -> list[Site]:
    try:
        if kind == "python":
            return python_sites(data)
        if kind == "env-example":
            return env_example_sites(data)
        if kind == "containerfile":
            return containerfile_sites(data)
        if kind == "schema":
            return schema_sites(data)
        if kind == "json":
            return json_sites(data)
        if kind == "helm-values":
            return yaml_sites(data)
        if kind == "helm-template":
            return template_sites(data)
        return prompt_file_sites(data, path)
    except (SyntaxError, ValueError, UnicodeDecodeError, IndexError, yaml.YAMLError,
            RecursionError):
        return [Site("unparsed", ("unparsed",), path, 1,
                     f"could not be parsed ({digest(data)[:12]}): list it by hand", digest(data))]


def diff_sites(base: list[Site], head: list[Site], base_path: str, head_path: str) -> list[Change]:
    """Pair sites by key; equal values pair first, so an inserted twin is one addition."""
    groups: dict[tuple[str, tuple[object, ...]], tuple[list[Site], list[Site]]] = defaultdict(
        lambda: ([], []))
    for site in base:
        groups[(site.kind, site.key)][0].append(site)
    for site in head:
        groups[(site.kind, site.key)][1].append(site)
    changes = []
    for olds, news in groups.values():
        # Align in source order with the surrounding code, so an inserted twin is reported
        # where it was inserted; within each differing stretch, equal values pair first.
        matcher = difflib.SequenceMatcher(None, [(s.same, s.context) for s in olds],
                                          [(s.same, s.context) for s in news], autojunk=False)
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag != "equal":
                changes += stretch(olds[i1:i2], news[j1:j2], base_path, head_path)
    return moved_out(changes)


def stretch(olds: list[Site], news: list[Site], base_path: str, head_path: str) -> list[Change]:
    changes = []
    left = list(olds)
    unmatched = []
    for new in news:
        twin = next((old for old in left if old.same == new.same), None)
        if twin is None:
            unmatched.append(new)
        else:
            left.remove(twin)
    for old, new in zip(left, unmatched, strict=False):
        changes.append(Change("changed", head_path, new.line, new.kind, new.ident, old.shown,
                              prompt_note("changed", new)))
    for new in unmatched[len(left):]:
        changes.append(Change("added", head_path, new.line, new.kind, new.ident, "",
                              prompt_note("added", new), new.same))
    for old in left[len(unmatched):]:
        changes.append(Change("removed", base_path, old.line, old.kind, old.ident, old.shown, "",
                              old.same))
    return changes


def prompt_note(status: str, site: Site) -> str:
    """Prompt text is never printed: its new value reads "prompt bytes changed (sha256 ...)"."""
    if site.kind in ("prompt", "prompt-file"):
        return f"prompt bytes {status} ({site.shown})"
    return site.shown


def moved_out(changes: list[Change]) -> list[Change]:
    """Drop a removal and an addition of the same identifier and value: the site only moved
    (to another function, say), its value did not change."""
    removed = [c for c in changes if c.status == "removed"]
    out = []
    for change in changes:
        if change.status == "added":
            twin = next((r for r in removed if (r.kind, r.ident, r.token)
                         == (change.kind, change.ident, change.token)), None)
            if twin is not None:
                removed.remove(twin)
                continue
        out.append(change)
    return [c for c in out if c.status != "removed" or c in removed]


def git(repo: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True).stdout


def changed_files(repo: Path, base: str, head: str) -> list[tuple[str | None, str | None]]:
    """(base path, head path) of each changed file; None on the side where it is absent."""
    fields = git(repo, "diff", "--name-status", "-z", "-M", base, head).decode().split("\0")
    out: list[tuple[str | None, str | None]] = []
    index = 0
    while index < len(fields) and fields[index]:
        status = fields[index][:1]
        if status in ("R", "C"):
            old, new = fields[index + 1], fields[index + 2]
            out.append((old if status == "R" else None, new))
            index += 3
            continue
        path = fields[index + 1]
        out.append((None if status == "A" else path, None if status == "D" else path))
        index += 2
    return out


def scan(repo: Path, base: str, head: str) -> list[Change]:
    merge_base = git(repo, "merge-base", base, head).decode().strip()
    changes: list[Change] = []
    for old_path, new_path in changed_files(repo, merge_base, head):
        old = git(repo, "show", f"{merge_base}:{old_path}") if old_path else b""
        new = git(repo, "show", f"{head}:{new_path}") if new_path else b""
        kind = (category(new_path, new) if new_path else None) or (
            category(old_path, old) if old_path else None)
        if kind is None:
            continue
        before = sites_of(kind, str(old_path), old) if old_path else []
        after = sites_of(kind, str(new_path), new) if new_path else []
        changes += diff_sites(before, after, str(old_path or new_path), str(new_path or old_path))
    return sorted(changes, key=lambda c: (c.path, c.line, c.kind, c.ident, c.status))


# --- Report and gate -------------------------------------------------------------------------

def cell(text: str) -> str:
    if not text:
        return ""
    text = text.replace("|", "\\|")
    return f"`` {text} ``" if "`" in text else f"`{text}`"


def window(old: str, new: str) -> tuple[str, str]:
    """Both values cut to SHOWN_MAX characters around their first difference."""
    if len(old) <= SHOWN_MAX and len(new) <= SHOWN_MAX:
        return old, new
    if not (old and new):
        return shown(old) if old else "", shown(new) if new else ""
    start = 0
    while start < min(len(old), len(new)) and old[start] == new[start]:
        start += 1
    start = max(0, start - 20)

    def cut(text: str) -> str:
        part = text[start: start + SHOWN_MAX - 6]
        return ("..." if start else "") + part + ("..." if start + len(part) < len(text) else "")

    return cut(old), cut(new)


def report(changes: list[Change]) -> str:
    lines = [f"### {SECTION}", ""]
    if not changes:
        lines.append("None: the diff adds, changes or removes no default site the scanner reads.")
        return "\n".join(lines) + "\n"
    lines += ["| Change | Location | Kind | Identifier | Old | New |", "|---|---|---|---|---|---|"]
    for c in changes:
        old, new = window(c.old, c.new)
        lines.append(f"| {c.status} | {cell(f'{c.path}:{c.line}')} | {c.kind} | {cell(c.ident)} "
                     f"| {cell(old)} | {cell(new)} |")
    return "\n".join(lines) + "\n"


def section(body: str) -> str | None:
    """The text under the first heading that starts with "Defaults and constants"."""
    lines = body.splitlines()
    for index, line in enumerate(lines):
        stripped = line.strip()
        level = len(stripped) - len(stripped.lstrip("#"))
        title = stripped.lstrip("#").strip().strip("*_ ").lower()
        if not level or not title.startswith(SECTION.lower()):
            continue
        out = []
        fenced = False
        for following in lines[index + 1:]:
            text = following.strip()
            if text.startswith(("```", "~~~")):
                fenced = not fenced
            elif not fenced and text.startswith("#") and len(text) - len(text.lstrip("#")) <= level:
                break
            out.append(following)
        return "\n".join(out)
    return None


RANGE_MAX = 5  # a file:a-b range names at most this many lines, so 1-9999 names nothing
WORD = re.compile(r"[A-Za-z0-9_-]")
LOCATION = re.compile(r"([^\s`|()\[\]<>'\",;]+):(\d+)(?:-(\d+))?")


def mentions(text: str, word: str) -> bool:
    start = text.find(word)
    while start >= 0:
        before = text[start - 1: start]
        after = text[start + len(word): start + len(word) + 1]
        if not (before and WORD.match(before)) and not (after and WORD.match(after)):
            return True
        start = text.find(word, start + 1)
    return False


def code_spans(line: str) -> list[str]:
    """The contents of a markdown line's code spans (`x`, `` x ``)."""
    spans = []
    pos = 0
    while (start := line.find("`", pos)) >= 0:
        width = len(line[start:]) - len(line[start:].lstrip("`"))
        fence = "`" * width
        end = line.find(fence, start + width)
        while end >= 0 and line[end + width: end + width + 1] == "`":
            end = line.find(fence, end + width + 1)
        if end < 0:
            break
        spans.append(line[start + width:end].strip())
        pos = end + width
    return spans


def missing(changes: list[Change], body: str) -> list[Change]:
    """The sites the section does not name. A site is named by its file:line (a range of at most
    RANGE_MAX lines counts), or by its identifier in a code span: alone when no other site has that
    identifier, else on a line that also names its file, when no other site in that file has it."""
    text = body.replace("\\|", "|")
    idents = Counter(c.ident for c in changes)
    per_file = Counter((c.path, c.ident) for c in changes)
    basenames = Counter(PurePosixPath(p).name for p in {c.path for c in changes})
    spans: list[tuple[str, int, int]] = []
    for match in LOCATION.finditer(text):
        lo = int(match[2])
        hi = int(match[3] or lo)
        if 0 <= hi - lo < RANGE_MAX:
            spans.append((match[1].removeprefix("./"), lo, hi))
    out = []
    for c in changes:
        names = {c.path}
        if basenames[PurePosixPath(c.path).name] == 1:
            names.add(PurePosixPath(c.path).name)
        if any(name in names and lo <= c.line <= hi for name, lo, hi in spans):
            continue
        rows = [row for row in text.splitlines()
                if any(mentions(code, c.ident) for code in code_spans(row))]
        if rows and (idents[c.ident] == 1 or per_file[(c.path, c.ident)] == 1
                     and any(mentions(row, name) for row in rows for name in names)):
            continue
        out.append(c)
    return out


def listing(changes: list[Change]) -> str:
    return "\n".join(f"- {c.status} {c.path}:{c.line} {c.kind} {c.ident}" for c in changes)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("mode", choices=("report", "check"))
    parser.add_argument("--base", default="origin/main")
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--repo", default=".")
    parser.add_argument("--pr-body", help="the PR body (markdown) for check")
    args = parser.parse_args(argv)
    if args.mode == "check" and not args.pr_body:
        parser.error("check needs --pr-body FILE")
    try:
        changes = scan(Path(args.repo), args.base, args.head)
    except subprocess.CalledProcessError as exc:
        print(f"error: git failed (rc {exc.returncode}); check --repo, --base and --head",
              file=sys.stderr)
        return 2
    if args.mode == "report":
        print(report(changes), end="")
        return 0
    try:
        body = Path(args.pr_body).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        print("error: the PR body file could not be read", file=sys.stderr)
        return 2
    if not changes:
        print("ok: the diff adds, changes or removes no default site")
        return 0
    text = section(body)
    if text is None:
        print(f'FAIL: the PR body has no "{SECTION}" section; the diff has {len(changes)} '
              "default sites (paste the table from report):")
        print(listing(changes))
        return 1
    absent = missing(changes, text)
    if absent:
        print(f'FAIL: the PR body\'s "{SECTION}" section does not name {len(absent)} of '
              f"{len(changes)} default sites by identifier or file:line:")
        print(listing(absent))
        return 1
    print(f'ok: the "{SECTION}" section names all {len(changes)} default sites')
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
