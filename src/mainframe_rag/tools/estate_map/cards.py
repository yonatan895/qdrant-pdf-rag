"""JCL records of one member as logical statements.

Rules follow the MVS JCL Reference chapters on statement format (fields,
continuation, comments) and on the DD statement (in-stream data). A record that
is a comment, a JES control statement or in-stream data never becomes a
statement. Records after a null statement and before the next JOB statement are read
by the same rules but kept apart (Member.after_end): they belong to no job, and are
read only so that the names they code can still be listed. A JES record that chooses
the procedure library concatenation is kept as a statement of its own (JES_SELECTION),
so the job's lookups can say so.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# Parameters end before column 72; column 72 marks a continued comments field.
LAST_PARAMETER_COLUMN = 71
# A continued parameter field resumes in columns 4-16; text in apostrophes resumes in column 16.
CONTINUATION_FIRST_COLUMN = 4
CONTINUATION_LAST_COLUMN = 16

NO_PARAMETER_OPERATIONS = frozenset({"ELSE", "ENDIF", "PEND", "ENDCNTL", "ENDSET", "ENDGROUP"})
_THEN_RE = re.compile(r"(?<![A-Z0-9#@$.])THEN(?![A-Z0-9#@$.])")
_KEYWORD_RE = re.compile(r"([A-Z0-9#@$.]+)=(.*)", re.DOTALL)
_DEFAULT_DELIMITER = "/*"
_XMIT_DLM_RE = re.compile(r"\bDLM=('[^']*'|[^\s,]+)")
# A JES2 /*JOBPARM PROCLIB= (or P=) or a JES3 //*MAIN PROC= chooses the job's procedure library
# concatenation; the library it names is the installation's, not a statement of this member.
_JOBPARM_PROCLIB_RE = re.compile(r"(?:^|,)((?:PROCLIB|P)=([^,]*))")
_MAIN_PROC_RE = re.compile(r"(?:^|,)(PROC=([^,]*))")
JES_SELECTION = "JESPROCLIB"

# The class of each record of a member, as the reader takes it (Member.classes); the answer of a
# query names a place by these words.
STATEMENT = "STATEMENT RECORDS"  # a // record (not //*) read as JCL, continuations and null statements included
COMMENT = "COMMENT AND JES3 RECORDS"  # a //* record outside data
JES = "JES2 AND DELIMITER RECORDS"  # a /* record outside data, or a delimiter coded by DLM=
DATA = "IN-STREAM DATA RECORDS"  # data after DD *, DD DATA, XMIT, //*DATASET, or with no DD before it
CONTROL = "CNTL GROUP RECORDS"  # records between CNTL and ENDCNTL
RECORD_CLASSES = (STATEMENT, COMMENT, JES, DATA, CONTROL)

# A name-like run: what lies between separators, upper-cased. JCL ends an operand, a subparameter
# or a quoted value at white space, a comma, an equals sign or an apostrophe, and no data set,
# member, program or symbol name holds one; every other character stays in the run, so a
# qualified name, a member or generation in parentheses, a path, a symbol (&NAME, &&TEMP), a
# scheduler variable (%%NAME) and a name with special characters are each one run. Records,
# queries, manifest values and relation values are all cut by this one rule, and runs are kept as
# the text holds them, so a run of a query occurs in the text exactly when it is part of a run.
_SEPARATORS_RE = re.compile(r"[\s,=']+")
_IDENTIFIER_RE = re.compile(r"^(?://\*?|/\*)")


def runs(text: str) -> list[str]:
    """The name-like runs of a text, in order."""
    return [run for run in _SEPARATORS_RE.split(text.upper()) if run]


def name_of(run: str) -> str:
    """The name a run holds: without the identifier a JCL record starts with (//, //* or /*:
    //STEP1 is STEP1) and without the parentheses of a list around it: "(A", "A)" and "(A)" are
    A, while "LIB(MEM)" and "GDG(+1)" keep theirs. A run with nothing else is itself."""
    whole = run
    run = _IDENTIFIER_RE.sub("", run)
    while run.startswith("("):
        close = _closing(run)
        if 0 < close < len(run) - 1:
            break  # "(A)B": the parenthesis closes inside the run
        run = run[1:close] if close > 0 else run[1:]
    while run.endswith(")") and run.count(")") > run.count("("):
        run = run[:-1]
    return run or whole


def _closing(run: str) -> int:
    """The index of the parenthesis that closes the one the run starts with, or -1."""
    depth = 0
    for index, ch in enumerate(run):
        depth += (ch == "(") - (ch == ")")
        if depth == 0:
            return index
    return -1


@dataclass(frozen=True, slots=True)
class Operand:
    """One top-level operand: `key` is None for a positional one; `line` is the record that
    holds the first character of `value`."""

    key: str | None
    value: str
    line: int
    lines: tuple[int, ...] = ()  # the record of each character of `value`, when it spans records


@dataclass(frozen=True, slots=True)
class Statement:
    line: int
    name: str
    op: str
    operands: tuple[Operand, ...]
    in_stream: bool = False  # DD * or DD DATA: its data records were skipped
    generated: str = ""  # a SYSIN DD * the system generates for data with no DD: the data's first word


@dataclass(frozen=True, slots=True)
class NotParsed:
    line: int
    what: str


@dataclass(frozen=True, slots=True)
class Member:
    statements: tuple[Statement, ...]  # what the system reads as JCL
    not_parsed: tuple[NotParsed, ...]
    records: int
    in_stream_records: int  # data records skipped, with or without a DD statement before them
    # Statements after a null statement and before the next JOB statement: part of no job.
    after_end: tuple[Statement, ...] = ()
    classes: tuple[str, ...] = ()  # the class of each record (RECORD_CLASSES)
    # (record numbers, parameter field) of each statement whose parameter field the reader joins
    # over more than one record, as the statement reads it.
    joined: tuple[tuple[tuple[int, ...], str], ...] = ()

    @property
    def every(self) -> tuple[Statement, ...]:
        """Every statement of the member, in record order, those after the end of a job included."""
        if not self.after_end:
            return self.statements
        return tuple(sorted((*self.statements, *self.after_end), key=lambda statement: statement.line))


def unquote(value: str) -> str:
    """The value without its enclosing apostrophes; a doubled apostrophe inside is one."""
    if len(value) >= 2 and value[0] == "'" and value[-1] == "'":
        return value[1:-1].replace("''", "'")
    return value


def split_top(text: str) -> list[tuple[int, str]]:
    """(offset, text) of each comma-separated part outside apostrophes and parentheses."""
    parts: list[tuple[int, str]] = []
    depth = 0
    quoted = False
    start = 0
    for index, ch in enumerate(text):
        if ch == "'":
            quoted = not quoted
        elif quoted:
            continue
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append((start, text[start:index]))
            start = index + 1
    parts.append((start, text[start:]))
    return [(offset, part) for offset, part in parts if part]


def sublist(value: str) -> list[str]:
    """Subparameters of `(A,B)`; a value without parentheses is its own single subparameter.
    Empty positions are kept, so `(,CATLG)` gives ["", "CATLG"]."""
    if not (value.startswith("(") and value.endswith(")")):
        return [value]
    inner = value[1:-1]
    out: list[str] = []
    depth = 0
    quoted = False
    start = 0
    for index, ch in enumerate(inner):
        if ch == "'":
            quoted = not quoted
        elif quoted:
            continue
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            out.append(inner[start:index])
            start = index + 1
    out.append(inner[start:])
    return out


def _parameter_field(text: str, quoted: bool) -> tuple[str, bool]:
    """Read a parameter field from `text`: (field, still inside apostrophes). A blank outside
    apostrophes ends the field; what follows is the comments field."""
    for index, ch in enumerate(text):
        if ch == "'":
            quoted = not quoted
        elif ch == " " and not quoted:
            return text[:index], False
    return text, quoted


def _operand_field(record: str, start: int) -> str:
    """The operand field of a JES record: from the first nonblank after `start` to the next blank."""
    return record[start:LAST_PARAMETER_COLUMN].lstrip(" ").split(" ", 1)[0]


class _Reader:
    def __init__(self, records: list[str]) -> None:
        self.records = records
        self.index = 0
        self.statements: list[Statement] = []
        self.after_end: list[Statement] = []
        self.ended = False  # after a null statement, until the next JOB statement
        self.not_parsed: list[NotParsed] = []
        self.in_stream_records = 0
        self.broken_at = 0
        self.classes: list[str | None] = [None] * len(records)
        self.joined: list[tuple[tuple[int, ...], str]] = []

    def data(self, index: int) -> None:
        """Count the record at `index` as in-stream data."""
        self.in_stream_records += 1
        self.classes[index] = DATA

    def emit(self, statement: Statement) -> None:
        if statement.op == "JOB" and statement.name:
            self.ended = False
        (self.after_end if self.ended else self.statements).append(statement)

    def starts_job(self, index: int) -> bool:
        """After the end of a job, only a JOB statement matters to the system: it starts the
        next job wherever it stands, data or not."""
        if not (self.ended and self.is_jcl(index)):
            return False
        name, op, _ = self.head(index)
        return bool(name) and op == "JOB"

    def card(self, index: int) -> str:
        return self.records[index][:LAST_PARAMETER_COLUMN]

    def is_comment(self, index: int) -> bool:
        return self.records[index].startswith("//*")

    def is_jcl(self, index: int) -> bool:
        record = self.records[index]
        return record.startswith("//") and not record.startswith("//*")

    def next_continuation(self, index: int) -> int | None:
        """Index of the record that continues the statement at `index`: the next record that is
        not a comment statement, when it is a JCL record with a blank in column 3."""
        following = index + 1
        while following < len(self.records) and self.is_comment(following):
            following += 1
        if following < len(self.records) and self.is_jcl(following) and self.card(following)[2:3] in ("", " "):
            return following
        return None

    def skip_comment_continuation(self, index: int) -> int:
        """A nonblank in column 72 continues the comments field on the next record."""
        while self.records[index][LAST_PARAMETER_COLUMN : LAST_PARAMETER_COLUMN + 1].strip():
            following = self.next_continuation(index)
            if following is None:
                break
            index = following
        return index

    def read_parameters(self, first: int, rest: str) -> tuple[str, list[int], int] | None:
        """The whole parameter field of the statement starting at record `first`, the record
        number of each of its characters, and the index of its last record; None when a
        continuation is missing or starts outside its columns (`broken_at` is then the last
        record of the statement)."""
        field, quoted = _parameter_field(rest, False)
        lines = [first + 1] * len(field)
        index = first
        while True:
            if quoted:
                # Text in apostrophes runs through column 71 and resumes in column 16.
                pad = LAST_PARAMETER_COLUMN - len(self.card(index))
                field += " " * pad
                lines += [index + 1] * pad
                following = self.next_continuation(index)
                if following is None:
                    self.broken_at = index
                    return None
                if self.card(following)[2 : CONTINUATION_LAST_COLUMN - 1].strip():
                    self.broken_at = following
                    return None
                more = self.card(following)[CONTINUATION_LAST_COLUMN - 1 :]
            elif field.endswith(","):
                following = self.next_continuation(index)
                if following is None:
                    self.broken_at = index
                    return None
                body = self.card(following)[2:]
                more = body.lstrip(" ")
                start_column = 3 + len(body) - len(more)
                if not more:
                    # A null statement after a continued record is a blank comments field: the
                    # statement has no more parameters.
                    return field[:-1], lines[:-1], following
                if not CONTINUATION_FIRST_COLUMN <= start_column <= CONTINUATION_LAST_COLUMN:
                    # The misplaced record belongs to the statement it fails to continue.
                    self.broken_at = following
                    return None
            else:
                return field, lines, self.skip_comment_continuation(index)
            index = following
            part, quoted = _parameter_field(more, quoted)
            field += part
            lines += [index + 1] * len(part)

    def read_if(self, first: int, rest: str) -> tuple[str, tuple[int, ...], int] | None:
        """The relational expression of an IF statement, which may continue over records
        until THEN, with the record of each of its characters."""
        text = rest
        lines = [first + 1] * len(rest)
        index = first
        while not _THEN_RE.search(text):
            following = self.next_continuation(index)
            if following is None:
                return None
            index = following
            more = " " + self.card(index)[2:].strip()
            text += more
            lines += [index + 1] * len(more)
        before = _THEN_RE.split(text)[0]
        start = len(before) - len(before.lstrip())
        expression = before.strip()
        return expression, tuple(lines[start : start + len(expression)]), index

    def skip_data(self, first: int, operands: tuple[Operand, ...], slashes_end: bool) -> None:
        """Skip records that are data: after DD * (ended by /* or the next // record), after
        DD DATA and XMIT (ended by /*), or up to the DLM delimiter when one is coded. A coded
        delimiter that never comes leaves the statement counted as not parsed."""
        delimiter = next((unquote(o.value).replace("&&", "&") for o in operands if o.key == "DLM"), None)
        while self.index < len(self.records):
            record = self.records[self.index]
            if self.starts_job(self.index):
                return
            if delimiter is not None:
                if record.startswith(delimiter):
                    self.classes[self.index] = JES
                    self.index += 1
                    return
                if slashes_end and record.startswith("//") and not self.is_comment(self.index):
                    # JES2 ends DD * data here, JES3 reads on to the delimiter: not decided here.
                    self.not_parsed.append(NotParsed(self.index + 1, "// record in DD * data that has a DLM"))
            elif record.startswith(_DEFAULT_DELIMITER):
                # A JES2 statement ends DD * data and is still a JES2 statement.
                selection = self.jes_selection(self.index)
                if selection is not None:
                    self.emit(selection)
                self.index += 1
                return
            elif slashes_end and record.startswith("//"):
                return
            self.data(self.index)
            self.index += 1
        if delimiter is not None:
            self.not_parsed.append(NotParsed(first + 1, "delimiter missing"))

    def skip_until(self, prefix: str) -> None:
        while self.index < len(self.records):
            if self.starts_job(self.index):
                return
            record = self.records[self.index]
            self.index += 1
            if record.startswith(prefix):
                return
            self.data(self.index - 1)

    def head(self, index: int) -> tuple[str, str, str]:
        """(name, operation, rest) of the JCL record at `index`."""
        body = self.card(index)[2:]
        if body[:1] == " ":
            name, rest = "", body.lstrip(" ")
        else:
            name, _, rest = body.partition(" ")
            rest = rest.lstrip(" ")
        op, _, rest = rest.partition(" ")
        return name, op, rest.lstrip(" ")

    def jes_selection(self, first: int) -> Statement | None:
        """The procedure library selection a JES2 /*JOBPARM or JES3 //*MAIN record codes,
        as a statement named "JOBPARM PROCLIB=x" or "MAIN PROC=x"; None when it codes none.
        A JES3 statement whose operands end with a comma continues on the next //* record."""
        record = self.records[first]
        if record.startswith("/*JOBPARM "):
            found = _JOBPARM_PROCLIB_RE.search(_operand_field(record, len("/*JOBPARM")))
            if found:
                return Statement(first + 1, f"JOBPARM PROCLIB={found.group(2)}", JES_SELECTION,
                                 (Operand(None, found.group(1), first + 1),))
            return None
        if not record.startswith("//*MAIN "):
            return None
        index, field = first, _operand_field(record, len("//*MAIN"))
        while True:
            found = _MAIN_PROC_RE.search(field)
            if found:
                return Statement(first + 1, f"MAIN PROC={found.group(2)}", JES_SELECTION,
                                 (Operand(None, found.group(1), index + 1),))
            index += 1
            if not (field.endswith(",") and index < len(self.records) and self.records[index].startswith("//*")):
                return None
            field = _operand_field(self.records[index], 3)

    def operands(self, field: str, lines: list[int]) -> tuple[Operand, ...]:
        out = []
        for offset, part in split_top(field):
            match = _KEYWORD_RE.fullmatch(part)
            key, value = (match.group(1), match.group(2)) if match else (None, part)
            start = offset + len(part) - len(value)
            span = tuple(lines[start : start + len(value)])
            first = span[0] if span else lines[offset]
            out.append(Operand(key, value, first, span if len(set(span)) > 1 else ()))
        return tuple(out)

    def run(self) -> None:
        in_control_group = False
        while self.index < len(self.records):
            first = self.index
            record = self.records[first]
            selection = self.jes_selection(first)
            if selection is not None:
                self.emit(selection)
                self.index += 1
                continue
            if record.startswith("//*DATASET"):
                self.index += 1
                self.skip_until("//*ENDDATASET")
                continue
            if record.startswith("/*XMIT"):
                self.index += 1
                coded = _XMIT_DLM_RE.search(record[:LAST_PARAMETER_COLUMN])
                self.skip_data(first, (Operand("DLM", coded.group(1), first + 1),) if coded else (), False)
                continue
            if not record.startswith("//") or self.is_comment(first):
                self.index += 1
                if record.strip() and not record.startswith(("//", "/*")):
                    # Data with no DD statement before it: the system generates //SYSIN DD *.
                    self.data(first)
                    word = record.split()[0][:LAST_PARAMETER_COLUMN]
                    self.emit(Statement(first + 1, "SYSIN", "DD", (Operand(None, "*", first + 1),),
                                        in_stream=True, generated=word))
                    self.skip_data(first, (), True)
                continue
            if not self.card(first)[2:].strip():
                # A null statement ends the job; what follows up to the next JOB statement is
                # read, as part of no job.
                self.index += 1
                self.ended = True
                in_control_group = False
                continue
            name, op, rest = self.head(first)
            if in_control_group and not self.starts_job(first):
                # Records between CNTL and ENDCNTL are program control statements, not JCL.
                in_control_group = op != "ENDCNTL"
                if in_control_group:
                    self.classes[first] = CONTROL
                self.index += 1
                continue
            if not op:
                self.not_parsed.append(NotParsed(first + 1, "no operation"))
                self.index += 1
                continue
            if op == "IF":
                read = self.read_if(first, rest)
                if read is None:
                    self.not_parsed.append(NotParsed(first + 1, "IF without THEN"))
                    self.index += 1
                    continue
                expression, spans, last = read
                line = spans[0] if spans else first + 1
                spans = spans if len(set(spans)) > 1 else ()
                self.emit(Statement(first + 1, name, op, (Operand(None, expression, line, spans),)))
                self.index = last + 1
                continue
            in_control_group = False
            if op in NO_PARAMETER_OPERATIONS:
                self.emit(Statement(first + 1, name, op, ()))
                self.index = self.skip_comment_continuation(first) + 1
                continue
            parameters = self.read_parameters(first, rest)
            if parameters is None:
                self.not_parsed.append(NotParsed(first + 1, "broken continuation"))
                self.index = self.broken_at + 1
                continue
            field, lines, last = parameters
            spanned = tuple(sorted(set(lines)))
            if len(spanned) > 1:
                self.joined.append((spanned, field))
            operands = self.operands(field, lines)
            self.index = last + 1
            in_stream = op == "DD" and bool(operands) and operands[0].key is None and operands[0].value in ("*", "DATA")
            if in_stream:
                self.skip_data(first, operands, operands[0].value == "*")
            elif op == "XMIT":
                self.skip_data(first, operands, False)
            elif op == "CNTL":
                in_control_group = True
            self.emit(Statement(first + 1, name, op, operands, in_stream=in_stream))


def read_member(records: list[str]) -> Member:
    """Statements of one member, in order, with what could not be read."""
    reader = _Reader(records)
    reader.run()
    classes = tuple(given or _record_class(record) for given, record in zip(reader.classes, records, strict=True))
    return Member(tuple(reader.statements), tuple(reader.not_parsed), len(records), reader.in_stream_records,
                  tuple(reader.after_end), classes, tuple(reader.joined))


def _record_class(record: str) -> str:
    """The class of a record the reader did not take as data or a CNTL group record."""
    if record.startswith("//*"):
        return COMMENT
    if record.startswith("//"):
        return STATEMENT
    return JES if record.startswith("/*") else DATA
