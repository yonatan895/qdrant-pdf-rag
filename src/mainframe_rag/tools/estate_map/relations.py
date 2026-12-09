"""Relations of an estate snapshot: member-level facts and each job's effective picture.

Facts are one row per statement of one member. Derived rows are per job, after
INCLUDE insertion, procedure expansion, symbol substitution and DD overrides.
Every row carries the records that establish it. A value that cannot be settled
from the snapshot is "UNRESOLVED:<reason>[:<name>]": never dropped, never guessed.
The JCL rules are those of the MVS JCL Reference (procedures and symbols; the
EXEC, DD, INCLUDE, JCLLIB, PROC and SET statements); tests/test_estate_map_rules.py
holds one case per rule.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import NamedTuple

from mainframe_rag.tools.estate_map.cards import (
    JES_SELECTION,
    RECORD_CLASSES,
    STATEMENT,
    Member,
    Operand,
    Statement,
    read_member,
    runs,
    split_top,
    sublist,
    unquote,
)

UNRESOLVED = "UNRESOLVED:"
ROLES = ("jobs", "procs", "other")
# Procedures and INCLUDE groups nest 15 levels at most.
MAX_NESTING = 15
IN_STREAM_LIBRARY = "*INSTREAM"
JES_REASON = UNRESOLVED + "jes_proclib_selection:"
JOB_LEVEL_STEP = "*JOB"

# EXEC keyword parameters; any other NAME=value on an EXEC that calls a procedure assigns a symbol.
EXEC_KEYWORDS = frozenset({
    "ACCT", "ADDRSPC", "CCSID", "COND", "DPRTY", "DYNAMNBR", "MEMLIMIT", "PARM", "PARMDD",
    "PERFORM", "PGM", "PROC", "RD", "REGION", "REGIONX", "RLSTMOUT", "TIME", "TVSAMCOM", "TVSMSG",
})
# Symbols inside apostrophes are substituted only on these parameters.
SUBSTITUTED_IN_APOSTROPHES = frozenset({"ACCT", "AMP", "PARM", "PATH", "SUBSYS"})
# Statements that carry no relation of this slice.
IGNORED_OPERATIONS = frozenset({
    "AFTER", "BEFORE", "CNTL", "COMMAND", "CONCURRENT", "ENDCNTL", "ENDGROUP", "ENDSET", "EXPORT",
    "GJOB", "JOBGROUP", "JOBSET", "NOTIFY", "OUTPUT", "SCHEDULE", "SJOB", "XMIT",
})
# A JCL command statement ("// command operands", blank name field) carries a system command in
# the input stream; it names nothing this slice reads. The verbs and their abbreviations are
# written from memory of the MVS System Commands and JCL Reference, not checked against them:
# a site TYPRUN=SCAN job settles any doubt. SET is the JCL SET statement, so the SET command
# is recognised only by its abbreviation T.
COMMAND_VERBS = frozenset({
    "C", "CANCEL", "CD", "CHNGDUMP", "D", "DISPLAY", "DUMP", "E", "F", "G", "HALT", "L", "LOG", "M", "MN",
    "MODE", "MODIFY", "MONITOR", "MOUNT", "P", "PM", "RESET", "S", "SE", "SEND", "SLIP", "START", "STOP",
    "STOPMN", "SWAP", "T", "TRACE", "U", "UNLOAD", "V", "VARY", "W", "WRITELOG", "Z",
})
KNOWN_OPERATIONS = IGNORED_OPERATIONS | COMMAND_VERBS | {
    "DD", "ELSE", "ENDIF", "EXEC", "IF", "INCLUDE", "JCLLIB", "JOB", "PEND", "PROC", "SET", JES_SELECTION,
}
DD_KINDS = {"SYSOUT": "sysout", "DDNAME": "ddname_ref", "PATH": "path", "SUBSYS": "subsys"}


class Field(NamedTuple):
    """A field of a statement that holds a name, and how the walk over every statement reads it."""

    operation: str
    field: str  # the keyword as coded ("VOL=REF": the REF subparameter of VOL), "" for the first positional operand
    kind: str  # the kind of name it holds
    how: str  # how it is read (see NAME_FIELDS)


NAME_FIELD = "(NAME)"
EXPRESSION = "(EXPRESSION)"
# The fields the walk over every statement (name_coded) reads for names. How a field is read:
# "value" the operand's value; "first" its first subparameter when that is not a keyword; "ref"
# the REF subparameter; "each" every subparameter; "leading" the statement's first operand only;
# "name" the name field; "in_stream_name" the name field in a jobs library; "symbols" each symbol
# in it, as coded. A name no field of this table holds is still found by a query: the text index
# (Snapshot.seen) holds every run of every statement record read.
NAME_FIELDS: tuple[Field, ...] = (
    Field("DD", "DSN", "dataset", "value"),
    Field("DD", "DSNAME", "dataset", "value"),
    Field("DD", "DCB", "dataset", "first"),
    Field("DD", "LIKE", "dataset", "value"),
    Field("DD", "VOL=REF", "dataset", "ref"),
    Field("DD", "VOLUME=REF", "dataset", "ref"),
    Field("DD", "SECMODEL", "dataset", "first"),
    Field("EXEC", "PGM", "program", "leading"),
    Field("EXEC", "PROC", "proc", "leading"),
    Field("EXEC", "", "proc", "leading"),
    Field("INCLUDE", "MEMBER", "include", "value"),
    Field("JCLLIB", "ORDER", "dataset", "each"),
    Field("JOB", NAME_FIELD, "job", "name"),
    Field("PROC", NAME_FIELD, "proc", "in_stream_name"),
    Field("IF", EXPRESSION, "symbol", "symbols"),
)
# Operands that name a data set as a model or a reference: listed as coded, with no use and no
# disposition. From memory, not checked against the JCL Reference.
MODEL_OPERANDS = frozenset({"DCB", "LIKE", "VOL=REF", "VOLUME=REF", "SECMODEL"})

# A name of more than eight characters after an ampersand is not a symbol.
_SYMBOL_RE = re.compile(r"&&|&([A-Z0-9#@$]{1,8})(?![A-Z0-9#@$])(\.?)")
_LONE_AMPERSAND_RE = re.compile(r"(?<!&)&(?!&)")
_MEMBER_NAME_RE = re.compile(r"[A-Z@#$][A-Z0-9@#$]{0,7}")
_LIBRARY_NAME_RE = re.compile(r"[A-Z@#$][A-Z0-9@#$-]{0,7}(?:\.[A-Z@#$][A-Z0-9@#$-]{0,7}){0,21}")
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
# A data set name: qualifiers of 1-8 characters joined by periods, 44 characters at most, with
# a member or a generation number; or a temporary name. Anything else (a scheduler variable, an
# empty value left by a nullified symbol) is not a name and is never stated as a data set.
_QUALIFIED_RE = re.compile(r"[A-Z@#$][A-Z0-9@#$-]{0,7}(?:\.[A-Z@#$][A-Z0-9@#$-]{0,7}){0,21}")
_DATASET_SUFFIX_RE = re.compile(r"\((?:[A-Z@#$][A-Z0-9@#$]{0,7}|0|[+-]\d{1,3})\)")
_TEMPORARY_RE = re.compile(r"&&[A-Z@#$][A-Z0-9@#$]{0,7}(?:\([A-Z@#$][A-Z0-9@#$]{0,7}\))?")
_KEYWORD_PART_RE = re.compile(r"[A-Z0-9#@$]+=")
_SELECTION_KEY_RE = re.compile(r"(?:JOBPARM PROCLIB|MAIN PROC)=[A-Z0-9@#$]{1,8}")
MANIFEST_KEYS = ("libraries", "default_order", "system_symbols", "exec_keywords", "jes_proclib_selections")
# Places of the text index beside the record classes of cards.RECORD_CLASSES.
JOINED = "STATEMENTS READ OVER CONTINUATION RECORDS"
MEMBER_NAME = "MEMBER NAME"
JCLLIB_RESOLVED = "JCLLIB ENTRIES AS RESOLVED"
# The snapshot count of each record class (cards.RECORD_CLASSES), of the statement records holding
# text after their operands, and of the statements whose operands hold a symbol.
CLASS_COUNTS = dict(zip(RECORD_CLASSES, ("statement_records", "comment_records", "jes_records", "data_records",
                                         "control_records", "undecided_records"), strict=True))
COMMENT_FIELDS = "comment_fields"
SYMBOL_STATEMENTS = "statements_with_symbol"
MANIFEST_VALUES = "MANIFEST VALUES"
RELATIONS_PLACE = "{kind} RELATIONS"

Row = tuple[str | int, ...]


class EstateError(Exception):
    """A refused input; the message names files and lines, never member text."""


class Ref(NamedTuple):
    """One record of evidence: `token` is the text that record must hold."""

    role: str
    library: str
    member: str
    line: int
    token: str


@dataclass(frozen=True, slots=True)
class Value:
    text: str
    refs: tuple[Ref, ...] = ()

    @property
    def unresolved(self) -> bool:
        return self.text.startswith(UNRESOLVED)


Env = dict[str, Value]


@dataclass(frozen=True, slots=True)
class Library:
    name: str
    role: str
    exported: str
    folder: str


@dataclass(frozen=True, slots=True)
class Manifest:
    libraries: dict[str, Library]
    default_order: tuple[str, ...]
    system_symbols: frozenset[str]
    exec_keywords: frozenset[str]
    # The concatenation each JES procedure library selection stands for, as the site declares it.
    jes_proclib_selections: dict[str, tuple[str, ...]] = field(default_factory=dict)


@dataclass(slots=True)
class Snapshot:
    """Everything the store and the listing need; `rows[type][row]` is that row's evidence."""

    manifest: Manifest
    rows: dict[str, dict[Row, tuple[Ref, ...]]] = field(default_factory=dict)
    not_parsed: list[tuple[str, str, int, str]] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    lines: dict[tuple[str, str, int], str] = field(default_factory=dict)
    # (library, member) of every member read: libraries with role jobs or procs.
    members_read: set[tuple[str, str]] = field(default_factory=set)
    # The text index: (run, library, member, place) -> the records (or values) of that place that
    # hold the run, by number. Places: the statement records of a member read, its joined
    # statements, its name and its JCLLIB entries as resolved (library and member set), the
    # manifest's values and each kind of relation (library and member empty). Nothing of a record
    # of another class.
    seen: dict[tuple[str, str, str, str], set[int]] = field(default_factory=dict)
    # The libraries JCLLIB ORDER entries name: as each job resolves an entry, or as coded where no
    # symbol stands in it; and, as coded, each entry with a symbol not resolved where it stands;
    # each with who names it ("JOB <id>", or "MEMBER <LIB(MEMBER)>" for a member no job expanded).
    orders: dict[str, set[str]] = field(default_factory=dict)
    symbol_orders: dict[str, set[str]] = field(default_factory=dict)

    def saw(self, texts: Iterable[str], library: str, member: str, place: str, number: int,
            besides: frozenset[str] = frozenset()) -> None:
        """Note that record (or value) `number` of this place holds each run of `texts`, except
        the runs in `besides`."""
        for run in {run for text in texts for run in runs(text)} - besides:
            self.seen.setdefault((run, library, member, place), set()).add(number)

    def add(self, kind: str, row: Row, refs: tuple[Ref, ...]) -> None:
        self.rows.setdefault(kind, {}).setdefault(row, _unique(refs))

    def count(self, name: str, by: int = 1) -> None:
        self.counts[name] = self.counts.get(name, 0) + by

    @property
    def snapshot_date(self) -> str:
        return max(lib.exported for lib in self.manifest.libraries.values())

    @property
    def oldest_date(self) -> str:
        return min(lib.exported for lib in self.manifest.libraries.values())

    def unresolved_rows(self) -> int:
        return sum(1 for rows in self.rows.values() for row in rows if is_unresolved(row))


def row_order(row: Row) -> tuple[tuple[int, int, str], ...]:
    """The order rows are stored and listed in: numbers before texts, item by item."""
    return tuple((0, item, "") if isinstance(item, int) else (1, 0, item) for item in row)


def is_unresolved(row: Row) -> bool:
    return any(isinstance(item, str) and item.startswith(UNRESOLVED) for item in row)


def _unique(refs: tuple[Ref, ...] | list[Ref]) -> tuple[Ref, ...]:
    return tuple(dict.fromkeys(refs))


def job_id(library: str, member: str, number: int = 0) -> str:
    """"LIB(MEMBER)"; a member holding more than one job gives "LIB(MEMBER)#n" for its n-th job."""
    return f"{library}({member})" + (f"#{number}" if number else "")


def is_dataset_name(text: str) -> bool:
    if text.startswith("&&"):
        return bool(_TEMPORARY_RE.fullmatch(text))
    base, paren, rest = text.partition("(")
    if not _QUALIFIED_RE.fullmatch(base) or len(base) > 44:
        return False
    return not paren or bool(_DATASET_SUFFIX_RE.fullmatch(paren + rest))


def is_member_name(text: str) -> bool:
    return bool(_MEMBER_NAME_RE.fullmatch(text))


def checked(value: Value, valid: Callable[[str], bool], reason: str) -> Value:
    """A resolved value that is not a name of its kind becomes unresolved, with the value."""
    if value.unresolved or valid(value.text):
        return value
    return Value(f"{UNRESOLVED}{reason}:{value.text}", value.refs)


def load_manifest(path: Path) -> Manifest:
    """The operator's manifest. Raises EstateError for anything it does not define."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise EstateError(f"{path.name}: not readable as JSON") from exc
    if not isinstance(raw, dict) or set(raw) - set(MANIFEST_KEYS):
        raise EstateError(f"manifest: expected the keys {', '.join(MANIFEST_KEYS)} only")
    libraries: dict[str, Library] = {}
    entries = raw.get("libraries")
    if not isinstance(entries, dict) or not entries:
        raise EstateError("manifest: libraries must name at least one library")
    for name, entry in entries.items():
        if not _LIBRARY_NAME_RE.fullmatch(name) or len(name) > 44:
            raise EstateError(f"manifest: {name!r} is not a library name")
        if not isinstance(entry, dict) or set(entry) - {"role", "exported", "folder"}:
            raise EstateError(f"manifest: library {name} takes role, exported and folder only")
        role, exported, folder = entry.get("role"), entry.get("exported"), entry.get("folder", name)
        if role not in ROLES:
            raise EstateError(f"manifest: library {name} needs a role, one of {', '.join(ROLES)}")
        if not isinstance(exported, str) or not _DATE_RE.fullmatch(exported):
            raise EstateError(f"manifest: library {name} needs exported as YYYY-MM-DD")
        try:
            date.fromisoformat(exported)
        except ValueError as exc:
            raise EstateError(f"manifest: library {name} needs exported as YYYY-MM-DD") from exc
        if not isinstance(folder, str) or not folder or "/" in folder or "\\" in folder or folder.startswith("."):
            raise EstateError(f"manifest: library {name} has an unusable folder name")
        libraries[name] = Library(name, role, exported, folder)
    names: dict[str, tuple[str, ...]] = {}
    for key in ("default_order", "system_symbols", "exec_keywords"):
        value = raw.get(key, [])
        if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
            raise EstateError(f"manifest: {key} must be a list of names")
        names[key] = tuple(value)
    selections = raw.get("jes_proclib_selections", {})
    if not isinstance(selections, dict):
        raise EstateError("manifest: jes_proclib_selections maps a selection to a list of libraries")
    declared: dict[str, tuple[str, ...]] = {}
    for selection, order in selections.items():
        if not _SELECTION_KEY_RE.fullmatch(selection):
            raise EstateError(f"manifest: {selection!r} is not a selection; write JOBPARM PROCLIB=name or MAIN PROC=name")
        if not isinstance(order, list) or not all(isinstance(item, str) and item for item in order):
            raise EstateError(f"manifest: jes_proclib_selections {selection} must be a list of library names")
        declared[selection] = tuple(order)
    return Manifest(libraries, names["default_order"], frozenset(names["system_symbols"]),
                    frozenset(names["exec_keywords"]), declared)


def member_name(file_name: str) -> str:
    """The PDS member name of an exported file (upper-cased, one extension dropped)."""
    base = file_name.rsplit(".", 1)[0] if "." in file_name[1:] else file_name
    name = base.upper()
    if not _MEMBER_NAME_RE.fullmatch(name):
        raise EstateError(f"{file_name!r}: not a PDS member name (1-8 of A-Z 0-9 @ # $, not starting with a digit)")
    return name


def read_records(path: Path, encoding: str) -> list[str]:
    """Records of a member file, read as the text converter reads them."""
    try:
        text = path.read_bytes().decode(encoding)
    except (UnicodeDecodeError, LookupError) as exc:
        raise EstateError(f"{path.parent.name}/{path.name}: cannot decode as {encoding}; pass --encoding") from exc
    lines = text.removeprefix("﻿").replace("\r\n", "\n").split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return [line.expandtabs(8) for line in lines]


def _sublist_offsets(value: str) -> list[tuple[int, str]]:
    """(offset, text) of the subparameters of `(A,B)` or of the single value."""
    if value.startswith("(") and value.endswith(")"):
        return [(offset + 1, part) for offset, part in split_top(value[1:-1])]
    return [(0, value)] if value else []


def _token(operand: Operand, offset: int = 0, text: str | None = None) -> tuple[int, str]:
    """(record, text on that record) for the part of an operand value starting at `offset`."""
    part = operand.value[offset:] if text is None else text
    if not operand.lines:
        return operand.line, part
    line = operand.lines[offset]
    end = offset
    while end < offset + len(part) and operand.lines[end] == line:
        end += 1
    return line, operand.value[offset:end].rstrip()


def _as_coded(text: str, valid: Callable[[str], bool], reason: str) -> str:
    """A name as a member that was not expanded codes it: with a symbol it is not a name yet."""
    if _LONE_AMPERSAND_RE.search(text):
        return f"{UNRESOLVED}not_expanded:{text}"
    return text if valid(text) else f"{UNRESOLVED}{reason}:{text}"


def _has_symbol(statement: Statement) -> bool:
    """Whether the statement's operands hold a symbol reference (an ampersand and a name)."""
    return any(match.group(1) for operand in statement.operands for match in _SYMBOL_RE.finditer(operand.value))


def _token_of(statement: Statement) -> str:
    """Text the first record of a statement holds: its name, or its operation; none for the SYSIN
    the system generates, whose record is data and is not kept."""
    if statement.generated:
        return ""
    if statement.op == JES_SELECTION:
        return statement.operands[0].value
    return statement.name or statement.op


Emitted = list[tuple[str, Row, tuple[Ref, ...]]]


@dataclass(slots=True)
class _Walk:
    """Where a statement of one member stands, read in record order: the name field of the
    last EXEC before it (inside an in-stream definition, the last EXEC of that definition),
    and the named DD a concatenated DD follows."""

    lib: str
    member: str
    role: str
    step: str = ""
    outer: list[str] = field(default_factory=list)
    ddname: str = ""
    index: int = -1

    def ref(self, line: int, token: str) -> tuple[Ref, ...]:
        return (Ref("statement", self.lib, self.member, line, token),)

    def coded(self, statement: Statement, field: Field, operand: Operand, text: str, offset: int = 0,
              part: str | None = None) -> Emitted:
        """The name_coded row of a value that is a name as coded; none for any other value
        (a symbol, a backward reference, NULLFILE, a scheduler variable)."""
        valid = is_dataset_name if field.kind == "dataset" else is_member_name
        if text == "NULLFILE" or _LONE_AMPERSAND_RE.search(text) or not valid(text):
            return []
        line, token = _token(operand, offset, part)
        row = (self.lib, self.member, line, statement.op, field.field, field.kind, text)
        return [("name_coded", row, self.ref(line, token))]

    def name_field(self, statement: Statement, field: Field) -> Emitted:
        if not is_member_name(statement.name):
            return []
        row = (self.lib, self.member, statement.line, statement.op, field.field, field.kind, statement.name)
        return [("name_coded", row, self.ref(statement.line, statement.name))]


def _symbol_refs(operand: Operand) -> Iterator[tuple[str, int]]:
    """(symbol, offset) of each symbol reference the system would substitute in an operand:
    outside apostrophes, and inside them only on the parameters that allow it."""
    base = (operand.key or "").split(".")[0]
    quoted = False
    position = 0
    value = operand.value
    while position < len(value):
        ch = value[position]
        if ch == "'":
            quoted = not quoted
            position += 1
            continue
        match = _SYMBOL_RE.match(value, position) if ch == "&" else None
        if match is None:
            position += 1
            continue
        if match.group(1) and (not quoted or base in SUBSTITUTED_IN_APOSTROPHES):
            yield match.group(1), position
        position = match.end()


def _first_subparameter(value: str) -> list[tuple[int, str]]:
    """(offset, text) of the first subparameter when it is not a keyword (DCB=name, DCB=(name,...))."""
    parts = _sublist_offsets(value)[:1]
    return [(offset, part) for offset, part in parts if not _KEYWORD_PART_RE.match(part)]


def _ref_subparameter(value: str, key: str) -> list[tuple[int, str]]:
    """(offset, text) of the value of a KEY= subparameter: VOL=REF=name, VOL=(...,REF=name)."""
    prefix = key + "="
    if value.startswith(prefix):
        return [(len(prefix), value[len(prefix) :])]
    return [(offset + len(prefix), part[len(prefix) :]) for offset, part in _sublist_offsets(value)
            if value.startswith("(") and part.startswith(prefix)]


def _names(walk: _Walk, statement: Statement) -> Emitted:
    """The name_coded rows of one statement: every field NAME_FIELDS says the walk reads."""
    out: Emitted = []
    operands = statement.operands
    for spec in _FIELDS_WALKED.get(statement.op, ()):
        if spec.how == "name" or (spec.how == "in_stream_name" and walk.role == "jobs"):
            out += walk.name_field(statement, spec)
        elif spec.how == "symbols":
            for operand in operands:
                for symbol, offset in _symbol_refs(operand):
                    line, token = _token(operand, offset, "&" + symbol)
                    row = (walk.lib, walk.member, line, statement.op, spec.field, spec.kind, symbol)
                    out.append(("name_coded", row, walk.ref(line, token)))
        elif spec.how == "leading":
            if operands and (operands[0].key or "") == spec.field:
                out += walk.coded(statement, spec, operands[0], unquote(operands[0].value))
        else:
            key, _, sub = spec.field.partition("=")
            for operand in (o for o in operands if o.key == key and o.value):
                if spec.how == "value":
                    places = [(0, operand.value)]
                elif spec.how == "each":
                    places = _sublist_offsets(operand.value)
                elif spec.how == "first":
                    places = _first_subparameter(operand.value)
                else:
                    places = _ref_subparameter(operand.value, sub)
                for offset, part in places:
                    out += walk.coded(statement, spec, operand, unquote(part), offset, part)
    return out


def _visit_nothing(walk: _Walk, statement: Statement, here: bool) -> Emitted:
    return []


def _visit_job(walk: _Walk, statement: Statement, here: bool) -> Emitted:
    walk.step, walk.ddname, walk.index = "", "", -1
    return []


def _visit_proc(walk: _Walk, statement: Statement, here: bool) -> Emitted:
    # An in-stream definition names a procedure (NAME_FIELDS); a cataloged procedure is looked
    # up by its member name, whatever its PROC statement's name field says.
    walk.outer.append(walk.step)
    walk.step = ""
    return []


def _visit_pend(walk: _Walk, statement: Statement, here: bool) -> Emitted:
    walk.step = walk.outer.pop() if walk.outer else ""
    return []


def _visit_exec(walk: _Walk, statement: Statement, here: bool) -> Emitted:
    walk.step, walk.ddname, walk.index = statement.name, "", -1
    first = statement.operands[0] if statement.operands else None
    if here or first is None or first.key not in (None, "PGM", "PROC"):
        return []
    text = unquote(first.value)
    if first.key == "PGM" and first.value.startswith("*."):
        value = UNRESOLVED + "referback_program"
    else:
        value = _as_coded(text, is_member_name, "not_a_member_name")
    line, token = _token(first)
    return [("member_program" if first.key == "PGM" else "member_proc",
             (walk.lib, walk.member, walk.step, value), walk.ref(line, token))]


def _visit_dd(walk: _Walk, statement: Statement, here: bool) -> Emitted:
    walk.ddname, walk.index = (statement.name, 0) if statement.name else (walk.ddname, walk.index + 1)
    if here:
        return []
    operands = statement.operands
    dsn = next((o for o in operands if o.key in ("DSN", "DSNAME") and o.value), None)
    if statement.in_stream or dsn is None or unquote(dsn.value) == "NULLFILE":
        return []
    if any(o.key == "SYSOUT" or (o.key is None and o.value == "DUMMY") for o in operands):
        return []
    text = unquote(dsn.value)
    dataset = (UNRESOLVED + "referback" if text.startswith("*.")
               else _as_coded(text, is_dataset_name, "not_a_data_set_name"))
    disp = next((o for o in operands if o.key == "DISP"), None)
    line, token = _token(dsn)
    refs = (*walk.ref(line, token), *((Ref("disp", walk.lib, walk.member, disp.line, "DISP="),) if disp else ()))
    row = (walk.lib, walk.member, walk.step, walk.ddname, max(walk.index, 0), dataset, disp.value if disp else "")
    return [("member_dd", row, refs)]


def _visit_include(walk: _Walk, statement: Statement, here: bool) -> Emitted:
    operand = next((o for o in statement.operands if o.key == "MEMBER"), None)
    if here or operand is None:
        return []
    line, token = _token(operand)
    group = _as_coded(unquote(operand.value), is_member_name, "not_a_member_name")
    return [("member_include", (walk.lib, walk.member, walk.step, group), walk.ref(line, token))]


# The member-level row of each statement the parser recognises that no job's expansion reached,
# by operation, beside the walk's place in the member. Every known operation has an entry
# (tests/test_estate_map.py checks it), so a new one cannot be added without saying what it
# gives; the names each one codes are NAME_FIELDS' business (_names).
_VISITS: dict[str, Callable[[_Walk, Statement, bool], Emitted]] = {
    "DD": _visit_dd, "EXEC": _visit_exec, "INCLUDE": _visit_include, "JOB": _visit_job, "PEND": _visit_pend,
    "PROC": _visit_proc,
    **dict.fromkeys(("ELSE", "ENDIF", "IF", "JCLLIB", "SET", JES_SELECTION, *IGNORED_OPERATIONS, *COMMAND_VERBS),
                    _visit_nothing),
}
_FIELDS_WALKED: dict[str, tuple[Field, ...]] = {
    operation: tuple(f for f in NAME_FIELDS if f.operation == operation) for operation in {f.operation for f in NAME_FIELDS}
}


@dataclass(frozen=True, slots=True)
class _Located:
    statement: Statement
    library: str
    member: str
    includes: tuple[Ref, ...]  # the INCLUDE statements that inserted it, innermost first


@dataclass(slots=True)
class _Row:
    """One DD statement: a named DD or one element of its concatenation."""

    kind: str | None  # None: no parameter that says what the DD is
    dsn: Value | None
    back_reference: bool
    disp: Value | None
    statement: Ref
    record: Ref  # the first record of the DD statement, as an "overrides" reference
    disp_ref: Ref | None
    location: tuple[Ref, ...]
    origin: str
    overrides: Ref | None = None
    scope: str | None = None  # coded on a calling step: the step path prefix its references start from

    coded: bool = False  # some parameter was coded, even one this slice does not read

    @property
    def blank(self) -> bool:
        return not self.coded


@dataclass(slots=True)
class _DD:
    name: str
    rows: list[_Row]
    target: str | None = None
    applied: bool = False


@dataclass(slots=True)
class _Step:
    name: str
    path: str
    calls_procedure: bool
    first: bool
    located: _Located
    refs: tuple[Ref, ...]
    dds: list[_DD] = field(default_factory=list)
    procedure: str = ""
    procedure_operand: Operand | None = None
    env: Env = field(default_factory=dict)
    if_context: tuple[str, ...] = ()
    caller_sets: set[str] = field(default_factory=set)


@dataclass(slots=True)
class _Job:
    library: str
    member: str
    number: int = 0  # n of "LIB(MEMBER)#n" when the member holds more than one job
    # The search order after JCLLIB: the declared order, the concatenation the site declared for
    # the job's JES selection, or one UNRESOLVED entry naming a selection nobody declared.
    base: list[tuple[str, str]] = field(default_factory=list)
    order: list[tuple[str, str]] = field(default_factory=list)
    selection: Ref | None = None
    in_stream: dict[str, list[Statement]] = field(default_factory=dict)
    sequence: int = 0
    ordinal: int = 0
    table: dict[tuple[str, str], tuple[Value, tuple[Ref, ...]]] = field(default_factory=dict)

    @property
    def id(self) -> str:
        return job_id(self.library, self.member, self.number)

    def chosen(self, found: str, rule: str) -> tuple[Ref, ...]:
        """The JES selection record, as evidence of a lookup that went past JCLLIB."""
        if self.selection is None or not (rule == "declared_order" or found.startswith(JES_REASON)):
            return ()
        return (self.selection,)


@dataclass(slots=True)
class _Call:
    """What the calling EXEC passes to a procedure body."""

    prefix: str = ""
    if_context: tuple[str, ...] = ()
    overrides: list[_DD] = field(default_factory=list)
    calls: tuple[Ref, ...] = ()
    cond_all: str | None = None
    cond_step: dict[str, str] = field(default_factory=dict)
    depth: int = 0
    # Rows of the caller that refer back to a DD the procedure had not reached yet.
    deferred: list[tuple[str, str, int, _Row, tuple[Ref, ...]]] = field(default_factory=list)


def _referred(hit: tuple[Value, tuple[Ref, ...]] | None) -> Value:
    """The value a backward reference takes: the name of the DD it found, on the evidence of
    what established that name (not its DISP)."""
    if hit is None:
        return Value(UNRESOLVED + "referback")
    return Value(hit[0].text, tuple(ref._replace(role="target") if ref.role == "statement" else ref
                                    for ref in hit[1] if ref.role not in ("disp", "overrides")))


def _normal_if(expression: str) -> str:
    text = " ".join(expression.split())
    if text.startswith("(") and text.endswith(")"):
        depth = 0
        for index, ch in enumerate(text):
            depth += ch == "("
            depth -= ch == ")"
            if depth == 0 and index < len(text) - 1:
                return text
        return text[1:-1].strip()
    return text


class Estate:
    """Reads the libraries of a manifest and derives the relations of every job."""

    def __init__(self, manifest: Manifest, src: Path, encoding: str = "utf-8") -> None:
        self.manifest = manifest
        self.src = src
        self.encoding = encoding
        self.snapshot = Snapshot(manifest)
        self.members: dict[tuple[str, str], Member] = {}
        self.keywords = EXEC_KEYWORDS | manifest.exec_keywords
        # (library, member, line) of every statement some job's expansion reached.
        self.reached: set[tuple[str, str, int]] = set()
        # (library, member, line) of every JCLLIB statement a job's search order took.
        self.jcllib_read: set[tuple[str, str, int]] = set()

    # ------------------------------------------------------------------ loading and facts
    def load(self) -> None:
        snap = self.snapshot
        for name in sorted(self.manifest.libraries):
            library = self.manifest.libraries[name]
            folder = self.src / library.folder
            if not folder.is_dir():
                raise EstateError(f"library {name}: folder {library.folder!r} not found under --src")
            seen: dict[str, str] = {}
            for entry in sorted(folder.iterdir()):
                if entry.name.startswith("."):
                    continue
                if entry.is_symlink() or not entry.is_file():
                    raise EstateError(f"{library.folder}/{entry.name}: not a regular file")
                member = member_name(entry.name)
                if member in seen:
                    raise EstateError(f"{library.folder}: {entry.name!r} and {seen[member]!r} are the same member")
                seen[member] = entry.name
                snap.count("members")
                if library.role == "other":
                    snap.count("members_not_read")
                    continue
                records = read_records(entry, self.encoding)
                parsed = read_member(records)
                snap.members_read.add((name, member))
                self.index_text(name, member, parsed)
                self.members[(name, member)] = parsed
                snap.count("records", parsed.records)
                for place in parsed.classes:
                    snap.count(CLASS_COUNTS[place])
                snap.count(COMMENT_FIELDS, parsed.comment_fields)
                snap.count(SYMBOL_STATEMENTS, sum(1 for statement in parsed.every if _has_symbol(statement)))
                snap.count("statements", len(parsed.every))
                snap.count("in_stream_records", parsed.in_stream_records)
                for item in parsed.not_parsed:
                    snap.not_parsed.append((name, member, item.line, item.what))
                self.facts(library, member, parsed)

    def index_text(self, library: str, member: str, parsed: Member) -> None:
        """Every run of what the reader kept of each statement record of a member read (never a
        record of another class, a comments field or columns 72-80); each run a statement's
        continuation records hold only once joined; the member's name, alone and as LIB(MEMBER)."""
        snap = self.snapshot
        for number, kept in enumerate(parsed.kept, 1):
            if kept:
                snap.saw((kept,), library, member, STATEMENT, number)
        for numbers, joined in parsed.joined:
            alone = frozenset(run for number in numbers for run in runs(parsed.kept[number - 1]))
            snap.saw((joined,), library, member, JOINED, numbers[0], alone)
        snap.saw((member, f"{library}({member})"), library, member, MEMBER_NAME, 1)

    def index_values(self) -> None:
        """Every value the manifest states, and every text value of every relation row (an
        UNRESOLVED one as its reason and its value): the names the tool derives stand here."""
        snap = self.snapshot
        manifest = self.manifest
        values = [text for _, lib in sorted(manifest.libraries.items())
                  for text in (lib.name, lib.role, lib.exported, lib.folder)]
        values += [*manifest.default_order, *sorted(manifest.system_symbols), *sorted(manifest.exec_keywords)]
        values += [text for selection, order in sorted(manifest.jes_proclib_selections.items())
                   for text in (selection, *order)]
        for number, value in enumerate(values, 1):
            snap.saw((value,), "", "", MANIFEST_VALUES, number)
        for kind in sorted(snap.rows):
            place = RELATIONS_PLACE.format(kind=kind.upper())
            for number, row in enumerate(sorted(snap.rows[kind], key=row_order), 1):
                texts = [item[len(UNRESOLVED) :].replace(":", " ", 1) if item.startswith(UNRESOLVED) else item
                         for item in row if isinstance(item, str)]
                snap.saw(texts, "", "", place, number)

    def symbols_in(self, operand: Operand) -> Iterator[tuple[str, int]]:
        """(symbol, offset) for each symbol reference the system would substitute in an operand."""
        return _symbol_refs(operand)

    def facts(self, library: Library, member: str, parsed: Member) -> None:
        snap = self.snapshot
        lib = library.name
        statements = parsed.statements
        job_cards = [s for s in statements if s.op == "JOB"]
        if library.role == "jobs":
            for card in job_cards:
                snap.add("job_card", (lib, member, card.name), (Ref("statement", lib, member, card.line, card.name),))
            if len(job_cards) > 1:
                snap.add("multi_job_member", (lib, member),
                         tuple(Ref("statement", lib, member, c.line, c.name) for c in job_cards))
                snap.count("members_with_more_than_one_job")
        for statement in parsed.every:
            op = statement.op
            if op not in KNOWN_OPERATIONS or (op in COMMAND_VERBS and statement.name):
                # A command statement has a blank name field: a named one is no statement.
                snap.not_parsed.append((lib, member, statement.line, "unknown operation"))
                continue
            if op not in ("IF", JES_SELECTION):
                for operand in statement.operands:
                    for symbol, offset in self.symbols_in(operand):
                        line, _ = _token(operand, offset)
                        snap.add("symbol_use", (lib, member, symbol), (Ref("statement", lib, member, line, "&" + symbol),))
            if op == "JCLLIB":
                position = 0
                for operand in statement.operands:
                    if operand.key != "ORDER":
                        continue
                    for offset, part in _sublist_offsets(operand.value):
                        line, token = _token(operand, offset, part)
                        snap.add("jcllib", (lib, member, position, unquote(part)), (Ref("statement", lib, member, line, token),))
                        position += 1
            elif op in ("SET", "PROC"):
                for operand in statement.operands:
                    if operand.key:
                        snap.add("symbol_def", (lib, member, operand.key, op, unquote(operand.value)),
                                 (Ref("statement", lib, member, operand.line, operand.key + "="),))
            elif op == "INCLUDE":
                for operand in statement.operands:
                    if operand.key == "MEMBER":
                        snap.add("include", (lib, member, operand.value),
                                 (Ref("statement", lib, member, operand.line, operand.value),))
            elif op == "EXEC" and statement.operands:
                first = statement.operands[0]
                if first.key in (None, "PROC"):
                    snap.add("proc_call", (lib, member, statement.name, first.value),
                             (Ref("statement", lib, member, first.line, first.value),))
                    for operand in statement.operands[1:]:
                        if operand.key and "." not in operand.key and operand.key not in self.keywords:
                            snap.add("symbol_def", (lib, member, operand.key, "EXEC", unquote(operand.value)),
                                     (Ref("statement", lib, member, operand.line, operand.key + "="),))

    # ------------------------------------------------------------------ substitution and lookup
    def substitute(self, text: str, env: Env) -> Value:
        """`text` with its symbols replaced once, or the first reason it cannot be."""
        refs: list[Ref] = []
        reasons: list[str] = []

        def replace(match: re.Match[str]) -> str:
            name = match.group(1)
            if not name:
                return match.group(0)
            value = env.get(name)
            if value is None:
                kind = "system_symbol" if name in self.manifest.system_symbols else "symbol_undefined"
                reasons.append(f"{kind}:{name}")
                return match.group(0)
            refs.extend(value.refs)
            if value.unresolved:
                reasons.append(value.text[len(UNRESOLVED):])
            return value.text

        out = _SYMBOL_RE.sub(replace, text)
        if reasons:
            return Value(UNRESOLVED + reasons[0], _unique(refs))
        if _LONE_AMPERSAND_RE.search(out):
            return Value(UNRESOLVED + "residual_symbol", _unique(refs))
        return Value(out, _unique(refs))

    def assigned(self, operand: Operand, env: Env, ref: Ref, extra: tuple[Ref, ...] = ()) -> Value:
        """The value a SET, PROC or EXEC operand assigns: text in apostrophes is taken as
        written, anything else is substituted where it stands."""
        raw = operand.value
        if raw.startswith("'"):
            return Value(unquote(raw), (ref, *extra))
        value = self.substitute(raw, env)
        return Value(value.text, _unique((ref, *extra, *value.refs)))

    def lookup(self, job: _Job, name: str) -> tuple[str, str]:
        """(library, rule) of the member a PROC or INCLUDE name resolves to, walking JCLLIB and
        then the declared order; or (UNRESOLVED reason, "")."""
        for library, rule in job.order:
            if library.startswith(UNRESOLVED):
                return library, ""
            known = self.manifest.libraries.get(library)
            if known is None or known.role == "other":
                return f"{UNRESOLVED}search_library_not_in_snapshot:{library}", ""
            if (library, name) in self.members:
                return library, rule
        return "", ""

    # ------------------------------------------------------------------ one job
    def select(self, job: _Job, statements: list[Statement]) -> None:
        """The search order after JCLLIB for one job. A JES record that chooses the procedure
        library concatenation makes the declared order the wrong one to walk, unless the site
        declared that selection's concatenation in the manifest."""
        chosen = [statement for statement in statements if statement.op == JES_SELECTION]
        if not chosen:
            job.base = [(library, "declared_order") for library in self.manifest.default_order]
            return
        for statement in chosen:
            # Every selection the job codes is a fact of the job, whatever its lookups do: one
            # the manifest does not declare names a concatenation no library read stands for.
            operand = statement.operands[0]
            self.snapshot.add("jes_selection", (job.id, statement.name),
                              (Ref("statement", job.library, job.member, operand.line, operand.value),))
        first = chosen[0]
        job.selection = Ref("selection", job.library, job.member, first.operands[0].line, first.operands[0].value)
        declared = self.manifest.jes_proclib_selections.get(first.name)
        if declared is not None and len({statement.name for statement in chosen}) == 1:
            job.base = [(library, "declared_order") for library in declared]
        else:
            job.base = [(JES_REASON + first.name, "")]

    def not_expanded(self) -> None:
        """One walk over every statement of every read member: the names each statement codes
        (name_coded), and for a statement no job's expansion reached, its member-level row as
        coded. Counts each read member as expanded, not expanded or holding no statement."""
        snap = self.snapshot
        for (lib, member), parsed in sorted(self.members.items()):
            role = self.manifest.libraries[lib].role
            walk = _Walk(lib, member, role)
            reached = False
            for statement in parsed.every:
                here = (lib, member, statement.line) in self.reached
                reached = reached or here
                if statement.op == "JCLLIB" and (lib, member, statement.line) not in self.jcllib_read:
                    # No job substituted its symbols: each entry is named as coded.
                    for operand in (o for o in statement.operands if o.key == "ORDER"):
                        for part in (unquote(p) for p in sublist(operand.value)):
                            named = snap.symbol_orders if _LONE_AMPERSAND_RE.search(part) else snap.orders
                            named.setdefault(part, set()).add(f"MEMBER {job_id(lib, member)}")
                visit = _VISITS.get(statement.op)
                if visit is None:
                    continue  # an unknown operation: listed as not parsed
                for kind, row, refs in (*visit(walk, statement, here), *_names(walk, statement)):
                    snap.add(kind, row, refs)
            if not parsed.every:
                snap.count("members_without_statement")
            elif reached:
                snap.count("members_expanded")
            else:
                first_statement = parsed.every[0]
                reason = "no_job_statement" if role == "jobs" else "not_reached"
                snap.add("member_not_expanded", (lib, member, reason),
                         (Ref("statement", lib, member, first_statement.line, _token_of(first_statement)),))
                snap.count("members_not_expanded")

    def run(self) -> Snapshot:
        self.load()
        for (library, member), parsed in sorted(self.members.items()):
            if self.manifest.libraries[library].role != "jobs":
                continue
            statements = list(parsed.statements)
            # Each JOB statement starts a job that runs to the next one; what stands before the
            # first JOB statement belongs to no job.
            starts = [index for index, statement in enumerate(statements) if statement.op == "JOB"]
            for number, start in enumerate(starts, 1):
                end = starts[number] if number < len(starts) else len(statements)
                self.snapshot.count("jobs")
                job = _Job(library, member, number if len(starts) > 1 else 0)
                self.select(job, statements[start:end])
                job.order = list(job.base)
                self.stream(job, statements[start:end], library, member, {}, _Call())
        self.not_expanded()
        self.index_values()
        snap = self.snapshot
        snap.not_parsed.sort()
        # The records of each relation's evidence, as the reader kept them: statement records only.
        for rows in snap.rows.values():
            for refs in rows.values():
                for ref in refs:
                    read = self.members.get((ref.library, ref.member))
                    if read is not None and 0 < ref.line <= len(read.kept) and read.kept[ref.line - 1]:
                        snap.lines[(ref.library, ref.member, ref.line)] = read.kept[ref.line - 1]
        return snap

    def flow(self, job: _Job, statements: list[Statement], library: str, member: str, includes: tuple[Ref, ...],
             env: Env, calls: tuple[Ref, ...], where: Callable[[], str],
             held: Callable[[], bool]) -> Iterator[_Located]:
        """Statements in order with INCLUDE groups inserted where they stand. Inside an in-stream
        procedure definition an INCLUDE stays a statement: it is inserted when the procedure runs."""
        for statement in statements:
            if statement.op != "INCLUDE" or held():
                yield _Located(statement, library, member, includes)
                continue
            self.reached.add((library, member, statement.line))
            operand = next((o for o in statement.operands if o.key == "MEMBER"), None)
            if operand is None:
                self.snapshot.not_parsed.append((library, member, statement.line, "INCLUDE without MEMBER"))
                continue
            ref = Ref("include", library, member, operand.line, operand.value)
            name = checked(self.substitute(operand.value, env), is_member_name, "not_a_member_name")
            chain = (ref, *includes)
            evidence = (Ref("statement", *ref[1:]), *includes, *calls, *name.refs)
            if name.unresolved:
                self.snapshot.add("include_use", (job.id, where(), operand.value, name.text, ""), evidence)
                continue
            found, rule = self.lookup(job, name.text)
            evidence = (*evidence, *job.chosen(found, rule))
            if not rule:
                reason = found or UNRESOLVED + "include_not_in_snapshot"
                self.snapshot.add("include_use", (job.id, where(), name.text, reason, ""), evidence)
                continue
            self.snapshot.add("include_use", (job.id, where(), name.text, found, rule), evidence)
            if len(chain) > MAX_NESTING:
                self.snapshot.not_parsed.append((library, member, statement.line, "INCLUDE nested deeper than 15"))
                continue
            group = list(self.members[(found, name.text)].statements)
            yield from self.flow(job, group, found, name.text, chain, env, calls, where, held)

    def dd_row(self, located: _Located, env: Env, origin: str, calls: tuple[Ref, ...]) -> _Row:
        statement, lib, member = located.statement, located.library, located.member
        record = Ref("overrides", lib, member, statement.line,
                     "" if statement.generated else statement.name.rpartition(".")[2] or "DD")
        row = _Row(None, None, False, None, Ref("statement", *record[1:]), record, None,
                   (*located.includes, *calls), origin, coded=bool(statement.operands))
        if statement.in_stream:
            row.kind = "instream"
            return row
        dummy = sysout = False
        for operand in statement.operands:
            key = operand.key
            if key is None:
                dummy = dummy or operand.value == "DUMMY"
            elif key in DD_KINDS:
                row.kind = row.kind or DD_KINDS[key]
                sysout = sysout or DD_KINDS[key] == "sysout"
            elif key in ("DSN", "DSNAME") and operand.value:
                raw = operand.value
                text = unquote(raw)
                line, token = _token(operand)
                row.statement = Ref("statement", lib, member, line, token)
                if text == "NULLFILE":
                    dummy = True
                    continue
                row.kind = "ds"
                if text.startswith("*."):
                    row.dsn, row.back_reference = Value(text), True
                elif raw.startswith("'"):
                    lone = _LONE_AMPERSAND_RE.search(text)
                    row.dsn = checked(Value(UNRESOLVED + "residual_symbol" if lone else text),
                                      is_dataset_name, "not_a_data_set_name")
                else:
                    row.dsn = checked(self.substitute(text, env), is_dataset_name, "not_a_data_set_name")
            elif key == "DISP":
                # As coded, status and dispositions alike: the JCL states the disposition, not
                # what the program does with the data set.
                row.disp = self.substitute(operand.value, env)
                row.disp_ref = Ref("disp", lib, member, operand.line, "DISP=")
        if sysout:
            # A DSNAME on a sysout DD only names the data set the system creates for it.
            row.kind, row.dsn, row.back_reference = "sysout", None, False
        if dummy:
            row.kind = "dummy"
        return row

    def stream(self, job: _Job, statements: list[Statement], library: str, member: str, env: Env,
               call: _Call) -> dict[str, Value]:
        """Run the statements of a job or of a procedure body; returns the symbols its SET
        statements assigned, with their last values."""
        snap = self.snapshot
        top = call.depth == 0
        current: list[_Step | None] = [None]
        if_stack = list(call.if_context)
        local_if: list[str] = []
        collecting: list[list[Statement] | None] = [None]
        execs = 0
        assigned_here: dict[str, Value] = {}
        job_level = _Step(JOB_LEVEL_STEP, JOB_LEVEL_STEP, False, False,
                          _Located(statements[0], library, member, ()), ()) if top and statements else None

        def where() -> str:
            step = current[0]
            return step.path if step is not None else call.prefix.rstrip(".")

        def emit_dds(step: _Step) -> None:
            local: dict[str, tuple[Value, tuple[Ref, ...]]] = {}
            for dd in step.dds:
                for index, row in enumerate(dd.rows):
                    chain = (*((row.overrides,) if row.overrides else ()), *row.location, *step.refs[1:])
                    if row.kind != "ds" or row.dsn is None:
                        snap.add("dd_other", (job.id, step.path, dd.name, row.kind or "no_dsn"),
                                 (row.statement, *chain))
                        continue
                    base = (row.statement, *((row.disp_ref,) if row.disp_ref else ()), *chain)
                    value = row.dsn
                    if row.back_reference:
                        parts = value.text[2:].split(".")
                        prefix = call.prefix if row.scope is None else row.scope
                        hit = (local.get(parts[0]) if len(parts) == 1
                               else job.table.get((prefix + ".".join(parts[:-1]), parts[-1])))
                        if hit is None and row.scope is not None and len(parts) > 1:
                            # Every DD of the procedure comes before the DDs coded on the calling
                            # step, so this may name a later step of the procedure.
                            call.deferred.append((step.path, dd.name, index, row, base))
                            continue
                        value = _referred(hit)
                    evidence = self.dd(job, step.path, dd.name, index, row, value, base)
                    if index == 0:
                        local.setdefault(dd.name, (value, evidence))

        def apply_overrides(step: _Step) -> None:
            for over in call.overrides:
                if over.applied or not (over.target == step.name or (over.target is None and step.first)):
                    continue
                over.applied = True
                hit = next((dd for dd in step.dds if dd.name == over.name), None)
                if hit is None:
                    step.dds.append(_DD(over.name, over.rows))
                    continue
                for index, new in enumerate(over.rows):
                    if index >= len(hit.rows):
                        hit.rows.append(new)
                        continue
                    old = hit.rows[index]
                    if new.blank:
                        continue
                    location = _unique((*new.location, *old.location))
                    if new.kind is None or (new.kind == "ds" and new.dsn is None):
                        if new.disp is not None and old.kind == "ds":
                            old.disp, old.disp_ref = new.disp, new.disp_ref
                            old.origin, old.overrides, old.location = "override", old.record, location
                        continue
                    if new.kind == "ds" and new.disp is None and old.disp is not None:
                        new.disp, new.disp_ref = old.disp, old.disp_ref
                    new.origin, new.overrides, new.location = "override", old.record, location
                    hit.rows[index] = new

        def finish() -> dict[str, Value]:
            step, current[0] = current[0], None
            if step is None:
                return {}
            if not step.calls_procedure:
                apply_overrides(step)
                emit_dds(step)
                return {}
            return self.call_procedure(job, step, call, library, member)

        def close_step() -> None:
            step = current[0]
            returned = finish()
            if step is None:
                return
            for symbol, value in returned.items():
                if symbol in step.caller_sets:
                    continue
                # A SET inside a procedure holds after it, on the evidence of the EXEC that brought it in.
                env[symbol] = Value(value.text, _unique((*value.refs, Ref("call", *step.refs[0][1:]))))
                assigned_here[symbol] = env[symbol]

        flow = self.flow(job, statements, library, member, (), env, call.calls, where,
                         lambda: collecting[0] is not None)
        for located in flow:
            statement = located.statement
            op = statement.op
            lib, mem = located.library, located.member
            held = collecting[0]
            if held is not None:
                if op == "PEND":
                    collecting[0] = None
                else:
                    held.append(statement)
                continue
            if op == "PROC" and top and statement.name:
                # An in-stream procedure counts for the EXEC statements after it only. Its
                # definition is expanded when an EXEC calls it, not when the job reads past it.
                close_step()
                body = [statement]
                collecting[0] = body
                job.in_stream.setdefault(statement.name, body)
                continue
            self.reached.add((lib, mem, statement.line))
            if op == "PROC":
                continue
            if op == "JCLLIB" and top:
                self.jcllib_read.add((lib, mem, statement.line))
                order: list[tuple[str, str]] = []
                for operand in statement.operands:
                    if operand.key == "ORDER":
                        for part in sublist(operand.value):
                            value = self.substitute(unquote(part), env)
                            library = unquote(part) if value.unresolved else value.text
                            named = snap.symbol_orders if value.unresolved else snap.orders
                            named.setdefault(library, set()).add(f"JOB {job.id}")
                            if not value.unresolved:
                                snap.saw((library,), lib, mem, JCLLIB_RESOLVED, statement.line)
                            order.append((library, "jcllib"))
                job.order = order + job.base
            elif op == "SET":
                before = dict(env)
                for operand in statement.operands:
                    if not operand.key:
                        continue
                    ref = Ref("symbol", lib, mem, operand.line, operand.key + "=")
                    env[operand.key] = self.assigned(operand, before, ref, located.includes)
                    assigned_here[operand.key] = env[operand.key]
                    step = current[0]
                    if step is not None and step.calls_procedure:
                        step.caller_sets.add(operand.key)
            elif op == "IF":
                expression = _normal_if(statement.operands[0].value)
                if_stack.append("IF " + expression)
                local_if.append(expression)
            elif op == "ELSE" and local_if:
                if_stack[-1] = "ELSE " + local_if[-1]
            elif op == "ENDIF" and local_if:
                if_stack.pop()
                local_if.pop()
            elif op == "EXEC":
                close_step()
                execs += 1
                if not statement.operands:
                    snap.not_parsed.append((lib, mem, statement.line, "EXEC without a program or procedure"))
                    continue
                first = statement.operands[0]
                # Characters before a period in the name field are not part of the step name.
                coded_name = statement.name.rpartition(".")[2]
                name = coded_name or f"*{execs}"
                path = call.prefix + name
                line, token = _token(first)
                refs = (Ref("statement", lib, mem, line, token), *located.includes, *call.calls)
                if top:
                    snap.add("job_step", (job.id, job.ordinal, coded_name, "PGM" if first.key == "PGM" else "PROC",
                                          first.value), refs)
                    job.ordinal += 1
                if first.key == "PGM":
                    if first.value.startswith("*."):
                        program = Value(UNRESOLVED + "referback_program")
                    else:
                        program = checked(self.substitute(unquote(first.value), env), is_member_name, "not_a_member_name")
                    snap.add("program_run", (job.id, path, job.sequence, program.text), _unique((*refs, *program.refs)))
                    job.sequence += 1
                    cond = next((o.value for o in statement.operands[1:] if o.key == "COND"), "")
                    if call.cond_all is not None:
                        cond = call.cond_all
                    cond = call.cond_step.get(coded_name, cond)
                    if cond or if_stack:
                        snap.add("cond_ctx", (job.id, path, cond, " / ".join(if_stack)), refs)
                    current[0] = _Step(name, path, False, execs == 1, located, refs)
                elif first.key in (None, "PROC"):
                    current[0] = _Step(name, path, True, execs == 1, located, refs, procedure=first.value,
                                       procedure_operand=first, env=dict(env), if_context=tuple(if_stack))
                else:
                    snap.not_parsed.append((lib, mem, statement.line, "EXEC without a program or procedure"))
            elif op == "DD":
                if statement.name.count(".") > 1:
                    snap.not_parsed.append((lib, mem, statement.line, "DD name with more than one period"))
                    continue
                step = current[0]
                if step is None:
                    if job_level is None:
                        snap.not_parsed.append((lib, mem, statement.line, "DD before the first EXEC of a procedure"))
                        continue
                    step = job_level
                if not step.calls_procedure:
                    origin = "include" if located.includes else ("job" if top else "proc")
                    row = self.dd_row(located, env, origin, call.calls)
                    if statement.name == "" and step.dds:
                        step.dds[-1].rows.append(row)
                    else:
                        step.dds.append(_DD(statement.name.rpartition(".")[2], [row]))
                else:
                    row = self.dd_row(located, env, "added", call.calls)
                    row.scope = call.prefix
                    if statement.name == "" and step.dds:
                        step.dds[-1].rows.append(row)
                    else:
                        target, _, ddname = statement.name.rpartition(".")
                        previous = step.dds[-1].target if step.dds else None
                        step.dds.append(_DD(ddname, [row], target=target or previous))
        close_step()
        if job_level is not None and job_level.dds:
            emit_dds(job_level)
        return assigned_here

    def call_procedure(self, job: _Job, step: _Step, call: _Call, library: str, member: str) -> dict[str, Value]:
        """Resolve the procedure a step calls and run its body; returns the symbols SET inside."""
        snap = self.snapshot
        operand = step.procedure_operand
        assert operand is not None
        located = step.located
        statement = located.statement
        name = checked(self.substitute(step.procedure, step.env), is_member_name, "not_a_member_name")
        body: list[Statement] | None = None
        found, rule = "", ""
        body_library, body_member = "", ""
        called = (Ref("call", *step.refs[0][1:]), *step.refs[1:])
        if name.unresolved:
            found = name.text
        elif name.text in job.in_stream:
            found, rule, body = IN_STREAM_LIBRARY, "instream", job.in_stream[name.text]
            body_library, body_member = job.library, job.member
        else:
            found, rule = self.lookup(job, name.text)
            if rule:
                body = list(self.members[(found, name.text)].statements)
                body_library, body_member = found, name.text
            else:
                found = found or UNRESOLVED + "proc_not_in_snapshot"
        if body:
            self.reached.add((body_library, body_member, body[0].line))
        shown = step.procedure if name.unresolved else name.text
        evidence = _unique((*step.refs, *name.refs, *job.chosen(found, rule)))
        snap.add("proc_use", (job.id, step.path, shown, found, rule), evidence)
        new: Env = dict(step.env)
        if body and body[0].op == "PROC":
            defaults: Env = {}
            for default in body[0].operands:
                if default.key and default.key not in defaults:
                    ref = Ref("symbol", body_library, body_member, default.line, default.key + "=")
                    defaults[default.key] = self.assigned(default, step.env, ref)
            new.update(defaults)
        given: set[str] = set()
        declared = {operand.key for operand in body[0].operands if operand.key} if body and body[0].op == "PROC" else set()
        cond_all: str | None = None
        cond_step: dict[str, str] = {}
        for over in statement.operands[1:]:
            key = over.key
            if not key:
                continue
            base, _, qualifier = key.partition(".")
            if base in self.keywords:
                if base == "COND":
                    if qualifier:
                        cond_step[qualifier] = over.value
                    else:
                        cond_all = over.value
                continue
            if qualifier or key in given:
                continue
            given.add(key)
            ref = Ref("symbol", located.library, located.member, over.line, key + "=")
            value = self.assigned(over, step.env, ref, located.includes)
            snap.add("proc_override", (job.id, step.path, key, value.text),
                     _unique((Ref("statement", *ref[1:]), *located.includes, *call.calls, *value.refs[1:])))
            new[key] = value
        if body is None:
            for dd in step.dds:
                path = f"{step.path}.{dd.target}" if dd.target else step.path
                placed = _Step(dd.target or "", path, False, False, located, called)
                for row in dd.rows:
                    row.origin = "caller"
                placed.dds.append(dd)
                self.emit_unplaced(job, placed, found)
            return {}
        if call.depth >= MAX_NESTING:
            snap.not_parsed.append((located.library, located.member, statement.line, "procedures nested deeper than 15"))
            return {}
        # Overriding DD statements follow the order of the procedure's steps; one that names a
        # step before a step already named is not applied.
        order: dict[str, int] = {}
        for inside in body:
            if inside.op == "EXEC":
                order.setdefault(inside.name.rpartition(".")[2], len(order))
        reached = 0
        for dd in step.dds:
            position = order.get(dd.target, -1) if dd.target else 0
            if 0 <= position < reached:
                first = dd.rows[0].record
                snap.not_parsed.append((first.library, first.member, first.line,
                                        "overriding DD names a procedure step before one already named"))
                dd.applied = True
            reached = max(reached, position)
        inner = _Call(step.path + ".", step.if_context, step.dds, called, cond_all, cond_step, call.depth + 1)
        assigned = self.stream(job, body[1:] if body[0].op == "PROC" else body, body_library, body_member, new, inner)
        for late_path, ddname, index, row, chain in inner.deferred:
            parts = (row.dsn.text if row.dsn else "")[2:].split(".")
            hit = job.table.get(((row.scope or "") + ".".join(parts[:-1]), parts[-1]))
            self.dd(job, late_path, ddname, index, row, _referred(hit), chain)
        for dd in step.dds:
            if not dd.applied:
                snap.add("override_orphan", (job.id, step.path, f"{dd.target or ''}.{dd.name}"),
                         _unique((dd.rows[0].statement, *dd.rows[0].location, *called)))
        # A symbol the calling EXEC or the PROC statement assigned is local to the procedure.
        return {symbol: value for symbol, value in assigned.items() if symbol not in given and symbol not in declared}

    def dd(self, job: _Job, path: str, name: str, index: int, row: _Row, value: Value,
           base: tuple[Ref, ...]) -> tuple[Ref, ...]:
        """Add one data set row; the first of a DD is what later backward references find."""
        disp = row.disp or Value("")
        evidence = _unique((*base, *value.refs, *disp.refs))
        self.snapshot.add("dd", (job.id, path, name, index, value.text, disp.text, row.origin), evidence)
        if index == 0:
            job.table.setdefault((path, name), (value, evidence))
        return evidence

    def emit_unplaced(self, job: _Job, step: _Step, reason: str) -> None:
        """DD statements coded for a procedure that is not in the snapshot: their data sets are
        still what the job names, so they are rows, with origin "caller". A DISP the caller did
        not code is the procedure's if the DD overrides one of its statements, so it is as
        unresolved as the procedure is, for the same reason."""
        snap = self.snapshot
        for dd in step.dds:
            for index, row in enumerate(dd.rows):
                base = (row.statement, *((row.disp_ref,) if row.disp_ref else ()), *row.location, *step.refs)
                if row.kind != "ds" or row.dsn is None:
                    snap.add("dd_other", (job.id, step.path, dd.name, row.kind or "no_dsn"), base)
                    continue
                value = Value(UNRESOLVED + "referback") if row.back_reference else row.dsn
                disp = row.disp or Value(reason)
                snap.add("dd", (job.id, step.path, dd.name, index, value.text, disp.text, row.origin),
                         _unique((*base, *value.refs, *disp.refs)))


def build_snapshot(manifest_path: Path, src: Path, encoding: str = "utf-8") -> Snapshot:
    """Read the manifest and its libraries under `src` and derive every relation."""
    return Estate(load_manifest(manifest_path), src, encoding).run()
