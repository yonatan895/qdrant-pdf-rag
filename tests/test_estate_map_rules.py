"""Estate map: one hand-written case per JCL rule the parser implements.

Each case was checked against the z/OS MVS JCL Reference; the docstring names the chapter.
Members are original text written for these tests (no vendor or site source), and every
expectation was written from the rule, not from the parser's output.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from mainframe_rag.tools.estate_map.relations import (
    UNRESOLVED,
    EstateError,
    Snapshot,
    build_snapshot,
)
from tests import helpers_estate as G

JOB = "R.JCLLIB(J1)"
HEAD = "//J1       JOB (A),'RULES'\n"


def snap(root: Path, job: str, procs: dict[str, str] | None = None, *, order: tuple[str, ...] = ("R.PROCLIB",),
         symbols: tuple[str, ...] = (), more: dict[str, str] | None = None) -> Snapshot:
    members = {"R.JCLLIB/J1": job, **{f"R.PROCLIB/{name}": text for name, text in (procs or {}).items()},
               **(more or {})}
    manifest = G.write_libraries(root, members, roles={"R.PROCLIB": "procs"}, order=order, symbols=symbols)
    return build_snapshot(manifest, root)


def rows(snapshot: Snapshot, kind: str) -> list[tuple[Any, ...]]:
    """Rows of one type without the job id, sorted."""
    return sorted((row[1:] for row in snapshot.rows.get(kind, {})), key=repr)


def data_sets(snapshot: Snapshot) -> list[tuple[Any, ...]]:
    """(step path, ddname, index, data set, disp, origin) in step, DD and index order."""
    return sorted(rows(snapshot, "dd"), key=lambda r: (r[0], r[1], r[2]))


def evidence(snapshot: Snapshot, kind: str, row: tuple[Any, ...]) -> set[tuple[str, str, int]]:
    """(role, member, line) of a row given without its job id."""
    return {(ref.role, ref.member, ref.line) for ref in snapshot.rows[kind][(JOB, *row)]}


def unresolved(reason: str) -> str:
    return UNRESOLVED + reason


# --- records and statements -------------------------------------------------------------
def test_a_statement_continues_after_a_comma_and_comments_are_not_operands(tmp_path):
    """Chapter 3 (Format of statements), Continuing JCL statements; Chapter 10 (Comment
    statement): text after the blank that ends the parameter field is comments, a comment
    statement may stand between continued records."""
    job = HEAD + (
        "//S1       EXEC PGM=RPGM1\n"
        "//IN       DD DSN=R.DATA.ONE,      WAS DSN=R.FAKE.A,DISP=OLD\n"
        "//* A COMMENT BETWEEN, DSN=R.FAKE.B\n"
        "//             DISP=SHR            NOT DISP=MOD\n")
    s = snap(tmp_path, job)
    assert data_sets(s) == [("S1", "IN", 0, "R.DATA.ONE", "SHR", "job")]
    assert evidence(s, "dd", ("S1", "IN", 0, "R.DATA.ONE", "SHR", "job")) == {("statement", "J1", 3), ("disp", "J1", 5)}
    assert s.not_parsed == []


def test_a_continuation_starts_in_columns_4_to_16(tmp_path):
    """Chapter 3 (Format of statements), Continuing JCL statements: the continued parameter
    field starts in columns 4 through 16. A record that starts later is not a continuation of
    the parameters; the statement is reported as not parsed, not guessed."""
    job = HEAD + (
        "//S1       EXEC PGM=RPGM1\n"
        "//A        DD DSN=R.DATA.A,\n"
        "// DISP=OLD\n"
        "//B        DD DSN=R.DATA.B,\n"
        "//             DISP=OLD\n"
        "//C        DD DSN=R.DATA.C,\n"
        "//              DISP=OLD\n"
        "//D        DD DSN=R.DATA.D,DISP=SHR\n")
    s = snap(tmp_path, job)
    assert data_sets(s) == [("S1", "A", 0, "R.DATA.A", "OLD", "job"), ("S1", "B", 0, "R.DATA.B", "OLD", "job"),
                            ("S1", "D", 0, "R.DATA.D", "SHR", "job")]
    assert [(member, line) for _, member, line, _ in s.not_parsed] == [("J1", 7)]


def test_a_parameter_in_apostrophes_runs_to_column_71_and_resumes_in_column_16(tmp_path):
    """Chapter 3 (Format of statements), Continuing JCL statements: a parameter enclosed in
    apostrophes is continued by coding through column 71 and resuming in column 16."""
    first = "//S1       EXEC PGM=RPGM1,PARM='"
    first += "X" * (71 - len(first))
    job = HEAD + first + "\n" + "//" + " " * 13 + "//FAKE DD DSN=R.FAKE.Q,DISP=SHR',COND=(4,LT)\n" + (
        "//IN       DD DSN=R.DATA.Q,DISP=SHR\n")
    s = snap(tmp_path, job)
    assert rows(s, "program_run") == [("S1", 0, "RPGM1")]
    assert data_sets(s) == [("S1", "IN", 0, "R.DATA.Q", "SHR", "job")]
    assert rows(s, "cond_ctx") == [("S1", "(4,LT)", "")]
    assert s.not_parsed == []


def test_a_nonblank_in_column_72_continues_the_comments_field(tmp_path):
    """Chapter 3 (Format of statements), Continuing JCL statements (comments field): with a
    nonblank character in column 72 the next record continues the comments."""
    first = "//S1       EXEC PGM=RPGM1         THE COMMENT GOES ON".ljust(71) + "X"
    job = HEAD + first + "\n" + (
        "//             PGM=NOTREAL,COND=EVEN\n"
        "//IN       DD DSN=R.DATA.C72,DISP=SHR\n")
    s = snap(tmp_path, job)
    assert rows(s, "program_run") == [("S1", 0, "RPGM1")]
    assert rows(s, "cond_ctx") == []
    assert data_sets(s) == [("S1", "IN", 0, "R.DATA.C72", "SHR", "job")]
    assert s.not_parsed == []


def test_columns_73_to_80_are_not_part_of_the_statement(tmp_path):
    """Chapter 3 (Format of statements), JCL statement fields: columns 73-80 hold an
    identification or sequence number, never operands."""
    job = HEAD.rstrip("\n").ljust(72) + "00000100\n" + (
        "//S1       EXEC PGM=RPGM1".ljust(72) + "00000200\n"
        + "//IN       DD DSN=R.DATA.SEQ".ljust(72) + "DISP=OLD\n"
        + "//OUT      DD DSN=R.DATA.S2,DISP=SHR".ljust(72) + "00000400\n")
    s = snap(tmp_path, job)
    assert data_sets(s) == [("S1", "IN", 0, "R.DATA.SEQ", "", "job"), ("S1", "OUT", 0, "R.DATA.S2", "SHR", "job")]


def test_a_null_statement_ends_the_job(tmp_path):
    """Chapter 22 (Null statement): // with blanks ends the job; records after it are not
    statements of this job."""
    job = HEAD + (
        "//S1       EXEC PGM=RPGM1\n"
        "//IN       DD DSN=R.DATA.N,DISP=SHR\n"
        "//\n"
        "//S2       EXEC PGM=NOTREAL\n"
        "//IN       DD DSN=R.FAKE.N,DISP=SHR\n")
    s = snap(tmp_path, job)
    assert rows(s, "program_run") == [("S1", 0, "RPGM1")]
    assert data_sets(s) == [("S1", "IN", 0, "R.DATA.N", "SHR", "job")]
    assert rows(s, "job_step") == [(0, "S1", "PGM", "RPGM1")]


def test_in_stream_data_ends_at_its_delimiter_and_holds_no_statements(tmp_path):
    """Chapter 12 (DD statement), * parameter, DATA parameter and DLM parameter; Chapter 14
    (Delimiter statement): DD * data ends at /* or at the next // record; DD DATA data may
    hold // records and ends at /*, or only at the delimiter DLM names. For DD * with DLM the
    reference gives JES2 and JES3 different answers for a // record in the data, so such a
    record is reported with its line and not decided."""
    job = HEAD + (
        "//S1       EXEC PGM=RPGM1\n"
        "//SYSIN    DD *\n"
        " DSN=R.FAKE.A,DISP=SHR\n"
        "//AFTER    DD DSN=R.DATA.AFTER,DISP=SHR\n"
        "//DATA1    DD DATA\n"
        "//FAKES    EXEC PGM=NOTREAL\n"
        "//FAKEDD   DD DSN=R.FAKE.B,DISP=SHR\n"
        "/*\n"
        "//DLM1     DD DATA,DLM=ZZ\n"
        "//FAKEDD2  DD DSN=R.FAKE.C,DISP=SHR\n"
        "/*\n"
        "ZZ\n"
        "//DLM2     DD *,DLM=YY\n"
        "//MAYBE    DD DSN=R.FAKE.D,DISP=SHR\n"
        "YY\n"
        "//LAST     DD DSN=R.DATA.LAST,DISP=OLD\n")
    s = snap(tmp_path, job)
    assert rows(s, "program_run") == [("S1", 0, "RPGM1")]
    assert data_sets(s) == [("S1", "AFTER", 0, "R.DATA.AFTER", "SHR", "job"),
                            ("S1", "LAST", 0, "R.DATA.LAST", "OLD", "job")]
    assert rows(s, "dd_other") == [("S1", "DATA1", "instream"), ("S1", "DLM1", "instream"),
                                   ("S1", "DLM2", "instream"), ("S1", "SYSIN", "instream")]
    assert [(member, line) for _, member, line, _ in s.not_parsed] == [("J1", 15)]
    assert s.counts["in_stream_records"] == 6


def test_comment_and_jes_control_statements_give_no_rows(tmp_path):
    """Chapter 10 (Comment statement); Chapter 30 (JES2 control statements); Chapter 31
    (JES3 control statements): //* records and /* control records are not JCL statements."""
    job = HEAD + (
        "/*JOBPARM SYSAFF=*\n"
        "//*MAIN CLASS=NOTREAL\n"
        "//* //S0 EXEC PGM=NOTREAL\n"
        "//S1       EXEC PGM=RPGM1\n"
        "/*ROUTE PRINT LOCAL\n"
        "//*FAKEDD  DD DSN=R.FAKE.J,DISP=SHR\n"
        "//IN       DD DSN=R.DATA.J,DISP=SHR\n")
    s = snap(tmp_path, job)
    assert rows(s, "program_run") == [("S1", 0, "RPGM1")]
    assert data_sets(s) == [("S1", "IN", 0, "R.DATA.J", "SHR", "job")]
    assert s.not_parsed == []


def test_a_statement_the_parser_cannot_use_is_reported_with_its_line(tmp_path):
    """Chapter 3 (Format of statements), operation field: an operation that is not a JCL
    statement produces no rows; it is counted as not parsed with its record."""
    job = HEAD + (
        "//S1       EXEC PGM=RPGM1\n"
        "//X1       WHATEVER DSN=R.FAKE.X,DISP=SHR\n"
        "//IN       DD DSN=R.DATA.X,DISP=SHR\n")
    s = snap(tmp_path, job)
    assert [(library, member, line) for library, member, line, _ in s.not_parsed] == [("R.JCLLIB", "J1", 3)]
    assert data_sets(s) == [("S1", "IN", 0, "R.DATA.X", "SHR", "job")]


# --- symbols ----------------------------------------------------------------------------
def test_a_period_ends_a_symbol_and_two_periods_leave_one(tmp_path):
    """Chapter 5 (Procedures and symbols), Using system symbols and JCL symbols (coding
    symbols): a period after a symbol is a delimiter and is removed; two periods leave one;
    a symbol also ends at any character that cannot be part of a name."""
    job = HEAD + (
        "//         SET HLQ=RSYS,Q=DAY,M=MEM1\n"
        "//S1       EXEC PGM=RPGM1\n"
        "//A        DD DSN=&HLQ..DATA,DISP=SHR\n"
        "//B        DD DSN=&HLQ.X.DATA,DISP=SHR\n"
        "//C        DD DSN=R.&Q&HLQ..Z,DISP=SHR\n"
        "//D        DD DSN=R.LIB(&M),DISP=SHR\n"
        "//E        DD DSN=R.&Q..G(+1),DISP=(NEW,CATLG)\n")
    s = snap(tmp_path, job)
    assert [(r[1], r[3], r[4]) for r in data_sets(s)] == [
        ("A", "RSYS.DATA", "SHR"), ("B", "RSYSX.DATA", "SHR"), ("C", "R.DAYRSYS.Z", "SHR"),
        ("D", "R.LIB(MEM1)", "SHR"), ("E", "R.DAY.G(+1)", "(NEW,CATLG)")]
    assert evidence(s, "dd", ("S1", "C", 0, "R.DAYRSYS.Z", "SHR", "job")) == {
        ("statement", "J1", 6), ("disp", "J1", 6), ("symbol", "J1", 2)}
    assert sorted(s.rows["symbol_def"]) == [("R.JCLLIB", "J1", "HLQ", "SET", "RSYS"),
                                            ("R.JCLLIB", "J1", "M", "SET", "MEM1"),
                                            ("R.JCLLIB", "J1", "Q", "SET", "DAY")]
    assert sorted(row[2] for row in s.rows["symbol_use"]) == ["HLQ", "M", "Q"]


def test_exec_value_beats_proc_default_beats_set(tmp_path):
    """Chapter 5 (Procedures and symbols), Using system symbols and JCL symbols (determining
    equivalent JCL): the value on the calling EXEC statement is used before the default on
    the PROC statement, and that before a SET statement."""
    proc = (
        "//RP1      PROC A=PROCA,B=PROCB\n"
        "//P1       EXEC PGM=RPGM1\n"
        "//IN       DD DSN=&A..&B..&D,DISP=SHR\n")
    job = HEAD + (
        "//         SET A=SETA,B=SETB,D=SETD\n"
        "//S1       EXEC RP1,A=EXECA\n")
    s = snap(tmp_path, job, {"RP1": proc})
    row = ("S1.P1", "IN", 0, "EXECA.PROCB.SETD", "SHR", "proc")
    assert data_sets(s) == [row]
    assert evidence(s, "dd", row) == {("statement", "RP1", 3), ("disp", "RP1", 3), ("call", "J1", 3),
                                      ("symbol", "J1", 3), ("symbol", "RP1", 1), ("symbol", "J1", 2)}
    assert rows(s, "proc_override") == [("S1", "A", "EXECA")]


def test_a_set_statement_holds_from_where_it_stands(tmp_path):
    """Chapter 27 (SET statement): a SET value applies to the statements after it until the
    next SET of that symbol; a use before any SET has no value from it."""
    job = HEAD + (
        "//S0       EXEC PGM=RPGM1\n"
        "//A        DD DSN=R.&V,DISP=SHR\n"
        "//         SET V=ONE\n"
        "//S1       EXEC PGM=RPGM1\n"
        "//A        DD DSN=R.&V,DISP=SHR\n"
        "//         SET V=TWO\n"
        "//S2       EXEC PGM=RPGM1\n"
        "//A        DD DSN=R.&V,DISP=SHR\n")
    s = snap(tmp_path, job)
    assert data_sets(s) == [("S0", "A", 0, unresolved("symbol_undefined:V"), "SHR", "job"),
                            ("S1", "A", 0, "R.ONE", "SHR", "job"), ("S2", "A", 0, "R.TWO", "SHR", "job")]
    assert ("symbol", "J1", 4) in evidence(s, "dd", ("S1", "A", 0, "R.ONE", "SHR", "job"))
    assert evidence(s, "dd", ("S2", "A", 0, "R.TWO", "SHR", "job")) == {
        ("statement", "J1", 9), ("disp", "J1", 9), ("symbol", "J1", 7)}
    assert evidence(s, "dd", ("S0", "A", 0, unresolved("symbol_undefined:V"), "SHR", "job")) >= {("statement", "J1", 3)}


def test_a_set_value_is_substituted_when_the_set_is_read(tmp_path):
    """Chapter 27 (SET statement): a symbol in a SET value takes the value it has when the
    SET statement is processed; a later SET of that symbol does not change it."""
    job = HEAD + (
        "//         SET A=R1\n"
        "//         SET B=&A..X\n"
        "//         SET A=R2\n"
        "//         SET C=&NEVER..Y\n"
        "//S1       EXEC PGM=RPGM1\n"
        "//P        DD DSN=&B,DISP=SHR\n"
        "//Q        DD DSN=&C,DISP=SHR\n"
        "//R        DD DSN=&A..Z,DISP=SHR\n")
    s = snap(tmp_path, job)
    assert [(r[1], r[3]) for r in data_sets(s)] == [
        ("P", "R1.X"), ("Q", unresolved("symbol_undefined:NEVER")), ("R", "R2.Z")]
    assert evidence(s, "dd", ("S1", "P", 0, "R1.X", "SHR", "job")) == {
        ("statement", "J1", 7), ("disp", "J1", 7), ("symbol", "J1", 3), ("symbol", "J1", 2)}


def test_a_set_statement_inside_an_if_construct_is_not_conditional(tmp_path):
    """Chapter 27 (SET statement) and Chapter 18 (IF/THEN/ELSE/ENDIF statement construct): a
    SET statement takes effect when the JCL is converted, whatever the IF tests at run time."""
    job = HEAD + (
        "//S1       EXEC PGM=RPGM1\n"
        "//         IF (S1.RC = 99) THEN\n"
        "//         SET W=INIF\n"
        "//         ENDIF\n"
        "//S2       EXEC PGM=RPGM2\n"
        "//A        DD DSN=R.&W,DISP=SHR\n")
    s = snap(tmp_path, job)
    assert data_sets(s) == [("S2", "A", 0, "R.INIF", "SHR", "job")]
    assert rows(s, "cond_ctx") == []


def test_a_set_statement_in_an_include_group_holds_after_the_group(tmp_path):
    """Chapter 19 (INCLUDE statement) and Chapter 27 (SET statement): an INCLUDE group may
    hold SET statements; they apply to the statements after the INCLUDE statement."""
    job = HEAD + (
        "//         INCLUDE MEMBER=RSYMS\n"
        "//S1       EXEC PGM=RPGM1\n"
        "//A        DD DSN=R.&G,DISP=SHR\n")
    s = snap(tmp_path, job, {"RSYMS": "//* SYMBOLS OF THE GROUP\n//         SET G=FROMINC\n"})
    assert data_sets(s) == [("S1", "A", 0, "R.FROMINC", "SHR", "job")]
    assert evidence(s, "dd", ("S1", "A", 0, "R.FROMINC", "SHR", "job")) == {
        ("statement", "J1", 4), ("disp", "J1", 4), ("symbol", "RSYMS", 2), ("include", "J1", 2)}
    assert rows(s, "include_use") == [("", "RSYMS", "R.PROCLIB", "declared_order")]


def test_a_symbol_given_no_value_is_removed(tmp_path):
    """Chapter 5 (Procedures and symbols), Using system symbols and JCL symbols (nullifying
    symbols): SYM= with nothing after the equal sign gives the symbol a null value."""
    job = HEAD + (
        "//         SET N=\n"
        "//S1       EXEC PGM=RPGM1\n"
        "//A        DD DSN=R.A&N..B,DISP=SHR\n"
        "//B        DD DSN=R.X&N,DISP=SHR\n")
    s = snap(tmp_path, job)
    assert [(r[1], r[3]) for r in data_sets(s)] == [("A", "R.A.B"), ("B", "R.X")]
    assert sorted(s.rows["symbol_def"]) == [("R.JCLLIB", "J1", "N", "SET", "")]


def test_a_symbol_in_a_data_set_name_in_apostrophes_is_not_given_a_value(tmp_path):
    """Chapter 5 (Procedures and symbols), Using system symbols and JCL symbols (coding
    symbols in apostrophes): substitution inside apostrophes is done for a few parameters
    only (PARM and ACCT on EXEC; AMP, PATH and SUBSYS on DD), not for DSNAME. The row is
    unresolved: no value is made up for it."""
    job = HEAD + (
        "//         SET H=RQ\n"
        "//S1       EXEC PGM=RPGM1,PARM='&H'\n"
        "//A        DD DSN='&H..DATA',DISP=SHR\n"
        "//B        DD DSN=&H..DATA,DISP=SHR\n")
    s = snap(tmp_path, job)
    assert [(r[1], r[3]) for r in data_sets(s)] == [("A", unresolved("residual_symbol")), ("B", "RQ.DATA")]


def test_a_single_ampersand_name_without_a_value_is_reported_not_guessed(tmp_path):
    """Chapter 12 (DD statement), DSNAME parameter (temporary data sets): &&name is a
    temporary data set. The reference also reads a single-ampersand name that has no symbol
    value as a temporary data set; this tool cannot see a value given at submission, so it
    reports symbol_undefined instead of deciding."""
    job = HEAD + (
        "//S1       EXEC PGM=RPGM1\n"
        "//T        DD DSN=&&TEMP1,DISP=(NEW,PASS)\n"
        "//W        DD DSN=&WORK,DISP=(NEW,PASS)\n")
    s = snap(tmp_path, job)
    assert [(r[1], r[3]) for r in data_sets(s)] == [("T", "&&TEMP1"), ("W", unresolved("symbol_undefined:WORK"))]


def test_a_system_symbol_has_no_value_in_the_jcl_unless_set_gives_one(tmp_path):
    """Chapter 5 (Procedures and symbols), Using system symbols and JCL symbols: system
    symbols get their values from the system that converts the job; a JCL symbol of the same
    name defined in the job is used first."""
    job = HEAD + (
        "//S1       EXEC PGM=RPGM1\n"
        "//A        DD DSN=R.&SYSNAME..LOG,DISP=SHR\n"
        "//         SET SYSNAME=RS01\n"
        "//S2       EXEC PGM=RPGM1\n"
        "//A        DD DSN=R.&SYSNAME..LOG,DISP=SHR\n")
    s = snap(tmp_path, job, symbols=("SYSNAME",))
    assert [(r[0], r[3]) for r in data_sets(s)] == [("S1", unresolved("system_symbol:SYSNAME")), ("S2", "R.RS01.LOG")]


def test_exec_keywords_are_not_symbols(tmp_path):
    """Chapter 16 (EXEC statement), parameters: EXEC procname and EXEC PROC=procname call a
    procedure; the EXEC keyword parameters (and their keyword.procstepname forms) are not
    symbol values."""
    proc = "//RP1      PROC V=0\n//P1       EXEC PGM=RPGM&V\n"
    job = HEAD + (
        "//S1       EXEC RP1,REGION=0M,PARM.P1='A,B',V=1,TIME=5\n"
        "//S2       EXEC PROC=RP1,V=2,COND.P1=EVEN\n"
        "//S3       EXEC PGM=RPGM3,REGION=4M,TIME=(1,30),ACCT=(R1)\n")
    s = snap(tmp_path, job, {"RP1": proc})
    assert rows(s, "proc_override") == [("S1", "V", "1"), ("S2", "V", "2")]
    assert rows(s, "program_run") == [("S1.P1", 0, "RPGM1"), ("S2.P1", 1, "RPGM2"), ("S3", 2, "RPGM3")]
    assert rows(s, "job_step") == [(0, "S1", "PROC", "RP1"), (1, "S2", "PROC", "RP1"), (2, "S3", "PGM", "RPGM3")]
    assert evidence(s, "program_run", ("S2.P1", 1, "RPGM2")) == {
        ("statement", "RP1", 2), ("call", "J1", 3), ("symbol", "J1", 3)}


# --- procedures and INCLUDE groups ------------------------------------------------------
def test_procedures_are_found_in_stream_first_then_jcllib_then_the_declared_order(tmp_path):
    """Chapter 20 (JCLLIB statement), ORDER parameter; Chapter 5 (Procedures and symbols),
    In-stream procedures and Cataloged procedures: an in-stream procedure is used first, then
    the JCLLIB libraries in their order, then the system procedure libraries, which the
    manifest declares."""
    job = HEAD + (
        "//         JCLLIB ORDER=(R.ALTLIB)\n"
        "//RP3      PROC\n"
        "//I1       EXEC PGM=INSTRM\n"
        "//         PEND\n"
        "//S1       EXEC RP1\n"
        "//S2       EXEC RP3\n"
        "//S3       EXEC RP4\n")
    procs = {"RP1": "//P1       EXEC PGM=FROMDEF\n", "RP3": "//P1       EXEC PGM=WRONG\n",
             "RP4": "//P1       EXEC PGM=ONLYDEF\n"}
    s = snap(tmp_path, job, procs, more={"R.ALTLIB/RP1": "//P1       EXEC PGM=FROMALT\n"})
    assert rows(s, "proc_use") == [("S1", "RP1", "R.ALTLIB", "jcllib"), ("S2", "RP3", "*INSTREAM", "instream"),
                                   ("S3", "RP4", "R.PROCLIB", "declared_order")]
    assert rows(s, "program_run") == [("S1.P1", 0, "FROMALT"), ("S2.I1", 1, "INSTRM"), ("S3.P1", 2, "ONLYDEF")]
    assert sorted(s.rows["jcllib"]) == [("R.JCLLIB", "J1", 0, "R.ALTLIB")]
    assert evidence(s, "program_run", ("S2.I1", 1, "INSTRM")) == {("statement", "J1", 4), ("call", "J1", 7)}


def test_a_library_that_was_not_exported_and_is_searched_first_leaves_the_call_unresolved(tmp_path):
    """Chapter 20 (JCLLIB statement), ORDER parameter: libraries are searched in the order
    coded. A member found in a later library may be shadowed by one in an earlier library that
    is not in the snapshot, so the library is not guessed."""
    job = HEAD + (
        "//         JCLLIB ORDER=(V.NOTHERE,R.ALTLIB)\n"
        "//S1       EXEC RP1\n"
        "//S2       EXEC PGM=RPGM2\n")
    s = snap(tmp_path, job, {"RP1": "//P1       EXEC PGM=FROMDEF\n"},
             more={"R.ALTLIB/RP1": "//P1       EXEC PGM=FROMALT\n"})
    assert rows(s, "proc_use") == [("S1", "RP1", unresolved("search_library_not_in_snapshot:V.NOTHERE"), "")]
    assert rows(s, "program_run") == [("S2", 0, "RPGM2")]
    assert evidence(s, "proc_use", ("S1", "RP1", unresolved("search_library_not_in_snapshot:V.NOTHERE"), "")) == {
        ("statement", "J1", 3)}


def test_a_procedure_no_searched_library_holds_is_unresolved(tmp_path):
    """Chapter 5 (Procedures and symbols), Cataloged procedures: a procedure is a member of a
    procedure library; when no searched library of the snapshot holds it the call says so."""
    job = HEAD + (
        "//S1       EXEC RPGONE,Q=1\n"
        "//P1.IN    DD DSN=R.DATA.CALLER,DISP=SHR\n"
        "//P1.OUT   DD DSN=R.DATA.NODISP\n")
    s = snap(tmp_path, job)
    missing = unresolved("proc_not_in_snapshot")
    assert rows(s, "proc_use") == [("S1", "RPGONE", missing, "")]
    assert rows(s, "program_run") == []
    assert rows(s, "proc_override") == [("S1", "Q", "1")]
    # A DISP the caller does not code is the unread procedure's, or NEW for a DD it adds:
    # the members do not say which, so it is not NEW.
    assert data_sets(s) == [("S1.P1", "IN", 0, "R.DATA.CALLER", "SHR", "caller"),
                            ("S1.P1", "OUT", 0, "R.DATA.NODISP", missing, "caller")]


def test_a_cataloged_procedure_needs_no_proc_statement(tmp_path):
    """Chapter 25 (PROC statement): the PROC statement is optional in a cataloged procedure;
    the member name is the procedure name."""
    job = HEAD + "//S1       EXEC RP5\n"
    s = snap(tmp_path, job, {"RP5": "//P1       EXEC PGM=RPGM5\n//IN       DD DSN=R.DATA.P5,DISP=OLD\n"})
    assert rows(s, "program_run") == [("S1.P1", 0, "RPGM5")]
    assert data_sets(s) == [("S1.P1", "IN", 0, "R.DATA.P5", "OLD", "proc")]


PROC_TWO_STEPS = (
    "//RP1      PROC\n"
    "//P1       EXEC PGM=RPGM1,COND=(0,NE)\n"
    "//IN       DD DSN=R.PROC.IN,DISP=SHR,UNIT=SYSDA\n"
    "//OUT      DD DSN=R.PROC.OUT,DISP=(NEW,CATLG)\n"
    "//P2       EXEC PGM=RPGM2\n"
    "//IN       DD DSN=R.PROC.IN2,DISP=SHR\n")


def test_an_overriding_dd_replaces_only_the_parameters_it_codes(tmp_path):
    """Chapter 5 (Procedures and symbols), Modifying procedures (overriding DD statements):
    an overriding DD named procstepname.ddname changes the parameters it codes and keeps the
    others; a ddname the step does not have is added to the step."""
    job = HEAD + (
        "//S1       EXEC RP1\n"
        "//P1.IN    DD DSN=R.JOB.IN\n"
        "//P1.OUT   DD DISP=MOD\n"
        "//P1.NEW   DD DSN=R.JOB.ADDED,DISP=SHR\n")
    s = snap(tmp_path, job, {"RP1": PROC_TWO_STEPS})
    assert data_sets(s) == [
        ("S1.P1", "IN", 0, "R.JOB.IN", "SHR", "override"), ("S1.P1", "NEW", 0, "R.JOB.ADDED", "SHR", "added"),
        ("S1.P1", "OUT", 0, "R.PROC.OUT", "MOD", "override"), ("S1.P2", "IN", 0, "R.PROC.IN2", "SHR", "proc")]
    assert evidence(s, "dd", ("S1.P1", "IN", 0, "R.JOB.IN", "SHR", "override")) == {
        ("statement", "J1", 3), ("disp", "RP1", 3), ("overrides", "RP1", 3), ("call", "J1", 2)}
    assert evidence(s, "dd", ("S1.P1", "OUT", 0, "R.PROC.OUT", "MOD", "override")) == {
        ("statement", "RP1", 4), ("disp", "J1", 4), ("overrides", "RP1", 4), ("call", "J1", 2)}
    assert rows(s, "override_orphan") == []


def test_a_dd_without_a_step_name_goes_to_the_step_of_the_override_before_it(tmp_path):
    """Chapter 5 (Procedures and symbols), Modifying procedures (overriding and adding DD
    statements): a DD after the calling EXEC without procstepname applies to the step named
    by the override before it, or to the first step when none came before."""
    job = HEAD + (
        "//S1       EXEC RP1\n"
        "//IN       DD DSN=R.FIRST,DISP=OLD\n"
        "//S2       EXEC RP1\n"
        "//P2.IN    DD DSN=R.SECOND,DISP=OLD\n"
        "//EXTRA    DD DSN=R.EXTRA,DISP=SHR\n")
    s = snap(tmp_path, job, {"RP1": PROC_TWO_STEPS})
    assert [r for r in data_sets(s) if r[5] != "proc"] == [
        ("S1.P1", "IN", 0, "R.FIRST", "OLD", "override"),
        ("S2.P2", "EXTRA", 0, "R.EXTRA", "SHR", "added"), ("S2.P2", "IN", 0, "R.SECOND", "OLD", "override")]
    assert ("S2.P1", "IN", 0, "R.PROC.IN", "SHR", "proc") in data_sets(s)
    assert ("S1.P2", "IN", 0, "R.PROC.IN2", "SHR", "proc") in data_sets(s)


def test_a_concatenation_is_overridden_one_dd_at_a_time(tmp_path):
    """Chapter 5 (Procedures and symbols), Modifying procedures (overriding concatenated DD
    statements): each overriding DD replaces the DD in the same position; a DD statement with
    a blank parameter field leaves its position as the procedure has it."""
    proc = (
        "//P1       EXEC PGM=RPGM1\n"
        "//LIB      DD DSN=R.LIB.ONE,DISP=SHR\n"
        "//         DD DSN=R.LIB.TWO,DISP=SHR\n"
        "//         DD DSN=R.LIB.THREE,DISP=SHR\n")
    job = HEAD + (
        "//S1       EXEC RP1\n"
        "//P1.LIB   DD\n"
        "//         DD DSN=R.LIB.MINE,DISP=OLD\n")
    s = snap(tmp_path, job, {"RP1": proc})
    assert data_sets(s) == [("S1.P1", "LIB", 0, "R.LIB.ONE", "SHR", "proc"),
                            ("S1.P1", "LIB", 1, "R.LIB.MINE", "OLD", "override"),
                            ("S1.P1", "LIB", 2, "R.LIB.THREE", "SHR", "proc")]
    assert rows(s, "dd_other") == []


def test_an_override_that_names_no_step_of_the_procedure_is_a_finding(tmp_path):
    """Chapter 5 (Procedures and symbols), Modifying procedures: an overriding DD names a
    step of the procedure. One that names a step the procedure does not have changes nothing
    in it; it is listed, never applied to another step."""
    job = HEAD + (
        "//S1       EXEC RP1\n"
        "//NOPE.IN  DD DSN=R.ORPHAN,DISP=SHR\n")
    s = snap(tmp_path, job, {"RP1": PROC_TWO_STEPS})
    assert rows(s, "override_orphan") == [("S1", "NOPE.IN")]
    assert all(r[5] == "proc" for r in data_sets(s)) and len(data_sets(s)) == 3
    assert evidence(s, "override_orphan", ("S1", "NOPE.IN")) == {("statement", "J1", 3), ("call", "J1", 2)}


def test_nested_procedures_pass_values_down_and_overrides_reach_one_level(tmp_path):
    """Chapter 5 (Procedures and symbols), Nested procedures: a value given on an EXEC or
    PROC statement holds in the procedures nested below it unless one of them defines the
    symbol itself; an overriding DD reaches only the procedure the EXEC calls, and a step
    that calls a procedure cannot be its target."""
    outer = "//RPO      PROC\n//O1       EXEC RPI\n"
    inner = (
        "//RPI      PROC Z=INNERZ\n"
        "//I1       EXEC PGM=RPGM1\n"
        "//IN       DD DSN=R.&Q..&Z,DISP=SHR\n")
    job = HEAD + (
        "//S1       EXEC RPO,Q=JOBQ,Z=OUTERZ\n"
        "//O1.IN    DD DSN=R.NOPE,DISP=SHR\n")
    s = snap(tmp_path, job, {"RPO": outer, "RPI": inner})
    row = ("S1.O1.I1", "IN", 0, "R.JOBQ.INNERZ", "SHR", "proc")
    assert data_sets(s) == [row]
    assert evidence(s, "dd", row) == {("statement", "RPI", 3), ("disp", "RPI", 3), ("call", "RPO", 2),
                                      ("call", "J1", 2), ("symbol", "J1", 2), ("symbol", "RPI", 1)}
    assert rows(s, "override_orphan") == [("S1", "O1.IN")]
    assert rows(s, "proc_use") == [("S1", "RPO", "R.PROCLIB", "declared_order"),
                                   ("S1.O1", "RPI", "R.PROCLIB", "declared_order")]


def test_a_procedure_that_calls_itself_ends(tmp_path):
    """Chapter 5 (Procedures and symbols), Nested procedures: procedures nest to fifteen
    levels. Deeper calls are not expanded and are counted as not parsed."""
    job = HEAD + "//S1       EXEC RLOOP\n"
    s = snap(tmp_path, job, {"RLOOP": "//L1       EXEC PGM=RPGM1\n//L2       EXEC RLOOP\n"})
    assert len(rows(s, "program_run")) == 15
    assert len(s.not_parsed) == 1 and s.not_parsed[0][:3] == ("R.PROCLIB", "RLOOP", 2)


def test_include_groups_nest_and_their_statements_belong_to_the_step_they_land_in(tmp_path):
    """Chapter 19 (INCLUDE statement): the statements of the group replace the INCLUDE
    statement; a group may hold INCLUDE statements; groups are found like procedures."""
    job = HEAD + (
        "//S1       EXEC PGM=RPGM1\n"
        "//         INCLUDE MEMBER=RG1\n"
        "//OWN      DD DSN=R.OWN,DISP=SHR\n"
        "//         INCLUDE MEMBER=RGNONE\n")
    procs = {"RG1": "//G1       DD DSN=R.G.ONE,DISP=SHR\n//         INCLUDE MEMBER=RG2\n",
             "RG2": "//G2       DD DSN=R.G.TWO,DISP=OLD\n"}
    s = snap(tmp_path, job, procs)
    assert data_sets(s) == [("S1", "G1", 0, "R.G.ONE", "SHR", "include"), ("S1", "G2", 0, "R.G.TWO", "OLD", "include"),
                            ("S1", "OWN", 0, "R.OWN", "SHR", "job")]
    assert evidence(s, "dd", ("S1", "G2", 0, "R.G.TWO", "OLD", "include")) == {
        ("statement", "RG2", 1), ("disp", "RG2", 1), ("include", "RG1", 2), ("include", "J1", 3)}
    assert rows(s, "include_use") == [("S1", "RG1", "R.PROCLIB", "declared_order"),
                                      ("S1", "RG2", "R.PROCLIB", "declared_order"),
                                      ("S1", "RGNONE", unresolved("include_not_in_snapshot"), "")]


# --- DD and EXEC parameters -------------------------------------------------------------
def test_a_backward_reference_takes_the_name_of_the_earlier_dd(tmp_path):
    """Chapter 4 (Syntax of parameters), Backward references; Chapter 12 (DD statement),
    DSNAME parameter; Chapter 16 (EXEC statement), PGM parameter: *.ddname, *.stepname.ddname
    and *.stepname.procstepname.ddname name an earlier DD statement of the job. PGM=*... names
    a program in a data set and is left to run time."""
    proc = "//P1       EXEC PGM=RPGMP\n//PA       DD DSN=R.IN.PROC,DISP=SHR\n"
    job = HEAD + (
        "//S1       EXEC PGM=RPGM1\n"
        "//A        DD DSN=R.BASE.A,DISP=SHR\n"
        "//B        DD DSN=*.A,DISP=SHR\n"
        "//S2       EXEC PGM=RPGM2\n"
        "//C        DD DSN=*.S1.A,DISP=OLD\n"
        "//D        DD DSN=*.S9.A,DISP=OLD\n"
        "//S3       EXEC RP1\n"
        "//S4       EXEC PGM=RPGM4\n"
        "//E        DD DSN=*.S3.P1.PA,DISP=SHR\n"
        "//S5       EXEC PGM=*.S1.A\n")
    s = snap(tmp_path, job, {"RP1": proc})
    assert [(r[0], r[1], r[3], r[4]) for r in data_sets(s)] == [
        ("S1", "A", "R.BASE.A", "SHR"), ("S1", "B", "R.BASE.A", "SHR"), ("S2", "C", "R.BASE.A", "OLD"),
        ("S2", "D", unresolved("referback"), "OLD"), ("S3.P1", "PA", "R.IN.PROC", "SHR"),
        ("S4", "E", "R.IN.PROC", "SHR")]
    assert evidence(s, "dd", ("S1", "B", 0, "R.BASE.A", "SHR", "job")) == {
        ("statement", "J1", 4), ("disp", "J1", 4), ("target", "J1", 3)}
    assert rows(s, "program_run")[-1] == ("S5", 4, unresolved("referback_program"))


def test_cond_on_the_calling_exec_applies_to_every_step_and_cond_procstep_to_one(tmp_path):
    """Chapter 16 (EXEC statement), COND parameter (on an EXEC statement that calls a
    procedure): COND without a procstepname replaces COND on every step of the procedure;
    COND.procstepname applies to that step."""
    job = HEAD + (
        "//S1       EXEC RP1,COND=(8,LT)\n"
        "//S2       EXEC RP1,COND.P2=EVEN\n")
    s = snap(tmp_path, job, {"RP1": PROC_TWO_STEPS})
    assert rows(s, "cond_ctx") == [("S1.P1", "(8,LT)", ""), ("S1.P2", "(8,LT)", ""), ("S2.P1", "(0,NE)", ""),
                                   ("S2.P2", "EVEN", "")]


def test_steps_inside_if_and_else_carry_the_expression(tmp_path):
    """Chapter 18 (IF/THEN/ELSE/ENDIF statement construct): the steps between IF and ELSE run
    when the expression is true, those between ELSE and ENDIF when it is false; constructs
    nest."""
    job = HEAD + (
        "//S1       EXEC PGM=RPGM1\n"
        "//CHK      IF (S1.RC = 0) THEN\n"
        "//S2       EXEC PGM=RPGM2\n"
        "//         IF  S2.ABEND  THEN\n"
        "//S2A      EXEC PGM=RPGM2A\n"
        "//         ENDIF\n"
        "//         ELSE\n"
        "//S3       EXEC PGM=RPGM3,COND=EVEN\n"
        "//         ENDIF\n"
        "//S4       EXEC PGM=RPGM4\n")
    s = snap(tmp_path, job)
    assert rows(s, "cond_ctx") == [("S2", "", "IF S1.RC = 0"), ("S2A", "", "IF S1.RC = 0 / IF S2.ABEND"),
                                   ("S3", "EVEN", "ELSE S1.RC = 0")]
    assert [r[1] for r in rows(s, "job_step")] == ["S1", "S2", "S2A", "S3", "S4"]


def test_disp_is_stated_as_coded_and_empty_when_not_coded(tmp_path):
    """Chapter 12 (DD statement), DISP parameter: the status and both dispositions are what
    the statement codes. A row states them as coded and never infers an access from them or
    a status the statement omits."""
    job = HEAD + (
        "//S1       EXEC PGM=RPGM1\n"
        "//A        DD DSN=R.D.A,UNIT=SYSDA,SPACE=(TRK,1)\n"
        "//B        DD DSN=R.D.B,DISP=(,CATLG,DELETE)\n"
        "//C        DD DSN=R.D.C,DISP=(OLD,DELETE)\n"
        "//D        DD DISP=MOD,DSN=R.D.D\n"
        "//E        DD DSNAME=R.D.E,DISP=(SHR)\n"
        "//F        DD DSN=R.D.F,DISP=SHARE\n"
        "//G        DD DSN=R.D.G,DISP=(MOD,DELETE,DELETE)\n"
        "//H        DD DSN=R.D.H,DISP=(NEW,PASS)\n")
    s = snap(tmp_path, job)
    assert [(r[1], r[3], r[4]) for r in data_sets(s)] == [
        ("A", "R.D.A", ""), ("B", "R.D.B", "(,CATLG,DELETE)"), ("C", "R.D.C", "(OLD,DELETE)"),
        ("D", "R.D.D", "MOD"), ("E", "R.D.E", "(SHR)"), ("F", "R.D.F", "SHARE"),
        ("G", "R.D.G", "(MOD,DELETE,DELETE)"), ("H", "R.D.H", "(NEW,PASS)")]
    assert evidence(s, "dd", ("S1", "A", 0, "R.D.A", "", "job")) == {("statement", "J1", 3)}


def test_dd_statements_that_name_no_data_set_are_kept_apart(tmp_path):
    """Chapter 12 (DD statement), DUMMY, SYSOUT, DDNAME, PATH and SUBSYS parameters and
    DSNAME=NULLFILE: none of them names a cataloged data set."""
    job = HEAD + (
        "//JOBLIB   DD DSN=R.JOB.LOADLIB,DISP=SHR\n"
        "//S1       EXEC PGM=RPGM1\n"
        "//A        DD SYSOUT=*\n"
        "//B        DD DUMMY\n"
        "//C        DD DSN=NULLFILE\n"
        "//D        DD DDNAME=LATER\n"
        "//E        DD PATH='/r/data/file'\n"
        "//F        DD SUBSYS=(RSUB,'OPT')\n"
        "//G        DD UNIT=SYSDA,SPACE=(TRK,1)\n")
    s = snap(tmp_path, job)
    assert rows(s, "dd_other") == [("S1", "A", "sysout"), ("S1", "B", "dummy"), ("S1", "C", "dummy"),
                                   ("S1", "D", "ddname_ref"), ("S1", "E", "path"), ("S1", "F", "subsys"),
                                   ("S1", "G", "no_dsn")]
    assert data_sets(s) == [("*JOB", "JOBLIB", 0, "R.JOB.LOADLIB", "SHR", "job")]


def test_each_job_of_a_member_with_two_jobs_is_expanded_and_a_member_without_one_is_listed(tmp_path):
    """Chapter 21 (JOB statement): a JOB statement starts a job, which runs to the next one.
    A member that holds two is flagged and each job is expanded under its own id. A member of
    a job library with no JOB statement is not a job: what it names is listed as coded there,
    and the member is counted as read but not expanded."""
    two = (
        "//JA       JOB (A),'ONE'\n//S1       EXEC PGM=RPGM1\n"
        "//JB       JOB (A),'TWO'\n//S1       EXEC PGM=RPGM2\n")
    s = snap(tmp_path, HEAD + "//S1       EXEC PGM=RPGM0\n",
             more={"R.JCLLIB/TWOJOBS": two, "R.JCLLIB/NOJOB": "//S1       EXEC PGM=NOTREAL\n"})
    assert sorted(s.rows["job_card"]) == [("R.JCLLIB", "J1", "J1"), ("R.JCLLIB", "TWOJOBS", "JA"),
                                          ("R.JCLLIB", "TWOJOBS", "JB")]
    assert sorted(s.rows["multi_job_member"]) == [("R.JCLLIB", "TWOJOBS")]
    assert sorted(s.rows["program_run"]) == [(JOB, "S1", 0, "RPGM0"), ("R.JCLLIB(TWOJOBS)#1", "S1", 0, "RPGM1"),
                                             ("R.JCLLIB(TWOJOBS)#2", "S1", 0, "RPGM2")]
    assert s.counts["members_with_more_than_one_job"] == 1 and s.counts["jobs"] == 3
    assert sorted(s.rows["member_not_expanded"]) == [("R.JCLLIB", "NOJOB", "no_job_statement")]
    assert sorted(s.rows["member_program"]) == [("R.JCLLIB", "NOJOB", "S1", "NOTREAL")]
    assert s.counts["members_not_expanded"] == 1


# --- what a member states that no job's expansion reaches --------------------------------
def test_a_record_that_is_not_jcl_before_the_job_statement_does_not_hide_it(tmp_path):
    """Chapter 21 (JOB statement), Location in the JCL: the JOB statement is the first
    statement of a job; a record before it that is not JCL (a scheduler directive left in the
    exported member) belongs to no job and gives no rows."""
    job = "%%SET %%ODATE=%%$ODATE\n" + HEAD + "//S1       EXEC PGM=RPGM1\n//IN       DD DSN=R.DATA.IN,DISP=SHR\n"
    s = snap(tmp_path, job)
    assert rows(s, "program_run") == [("S1", 0, "RPGM1")]
    assert data_sets(s) == [("S1", "IN", 0, "R.DATA.IN", "SHR", "job")]
    assert rows(s, "dd_other") == [] and "member_not_expanded" not in s.rows


def test_statements_no_job_reaches_are_rows_of_their_member_as_coded(tmp_path):
    """Chapter 5 (Procedures and symbols), Using cataloged and in-stream procedures: a
    procedure runs only where an EXEC calls it. A procedure no exported job calls, an INCLUDE
    group nobody includes, an in-stream procedure no EXEC calls and a job library member with
    no JOB statement are still read: their DD and EXEC PGM statements are rows of the member,
    as coded there, and never relations of a job."""
    job = HEAD + (
        "//LOCAL    PROC\n"
        "//LS1      EXEC PGM=RLOCAL\n"
        "//LOUT     DD DSN=R.LOCAL.OUT,DISP=(NEW,CATLG)\n"
        "//         PEND\n"
        "//S1       EXEC RUSED\n")
    procs = {
        "RUSED": "//RUSED    PROC\n//U1       EXEC PGM=RUSEDPGM\n//IN       DD DSN=R.USED.IN,DISP=SHR\n",
        "RSTC": ("//RSTC     PROC HLQ=R\n//P1       EXEC PGM=RSTCPGM\n//LOG      DD DSN=R.STC.LOG,DISP=MOD\n"
                 "//         DD DSN=&HLQ..STC.TWO,DISP=SHR\n//BACK     DD DSN=*.P1.LOG,DISP=SHR\n"
                 "//OUT      DD SYSOUT=*\n"),
        "RINCL": "//GRPDD    DD DSN=R.GROUP.DD\n",
    }
    s = snap(tmp_path, job, procs, more={"R.JCLLIB/FRAG": "//F1       EXEC PGM=RFRAG\n//FIN      DD DSN=R.FRAG.IN,DISP=OLD\n"})
    assert rows(s, "program_run") == [("S1.U1", 0, "RUSEDPGM")]
    assert sorted(s.rows["member_not_expanded"]) == [
        ("R.JCLLIB", "FRAG", "no_job_statement"), ("R.PROCLIB", "RINCL", "not_reached"),
        ("R.PROCLIB", "RSTC", "not_reached")]
    assert sorted(s.rows["member_program"]) == [
        ("R.JCLLIB", "FRAG", "F1", "RFRAG"), ("R.JCLLIB", "J1", "LS1", "RLOCAL"), ("R.PROCLIB", "RSTC", "P1", "RSTCPGM")]
    assert sorted(s.rows["member_dd"]) == [
        ("R.JCLLIB", "FRAG", "F1", "FIN", 0, "R.FRAG.IN", "OLD"),
        ("R.JCLLIB", "J1", "LS1", "LOUT", 0, "R.LOCAL.OUT", "(NEW,CATLG)"),
        ("R.PROCLIB", "RINCL", "", "GRPDD", 0, "R.GROUP.DD", ""),
        ("R.PROCLIB", "RSTC", "P1", "BACK", 0, unresolved("referback"), "SHR"),
        ("R.PROCLIB", "RSTC", "P1", "LOG", 0, "R.STC.LOG", "MOD"),
        ("R.PROCLIB", "RSTC", "P1", "LOG", 1, unresolved("not_expanded:&HLQ..STC.TWO"), "SHR")]
    refs = s.rows["member_dd"][("R.PROCLIB", "RSTC", "P1", "LOG", 0, "R.STC.LOG", "MOD")]
    assert {(r.role, r.member, r.line) for r in refs} == {("statement", "RSTC", 3), ("disp", "RSTC", 3)}
    assert s.counts["members_not_expanded"] == 3


# --- JES procedure library selection -----------------------------------------------------
SELECTED = "//RSEL     PROC\n//P1       EXEC PGM=RSELPGM\n"


def test_a_jes_procedure_library_selection_leaves_a_declared_order_hit_unresolved(tmp_path):
    """Chapter 30 (JES2 control statements), /*JOBPARM PROCLIB; Chapter 31 (JES3 control
    statements), //*MAIN PROC: the job names the procedure library concatenation the system
    searches, so the operator's declared order is not the one the job uses. JCLLIB comes
    first either way."""
    cases = {
        "JOBPARM PROCLIB=PROC02": (HEAD + "/*JOBPARM SYSAFF=*,PROCLIB=PROC02\n//S1       EXEC RSEL\n", 2),
        "JOBPARM PROCLIB=PROC03": (HEAD + "/*JOBPARM P=PROC03  COMMENT\n//S1       EXEC RSEL\n", 2),
        "MAIN PROC=02": (HEAD + "//*MAIN CLASS=A,\n//*PROC=02\n//S1       EXEC RSEL\n", 3),
    }
    for number, (selection, (job, line)) in enumerate(cases.items()):
        s = snap(tmp_path / str(number), job, {"RSEL": SELECTED})
        assert rows(s, "proc_use") == [("S1", "RSEL", unresolved(f"jes_proclib_selection:{selection}"), "")], selection
        assert rows(s, "program_run") == [], selection
        assert ("selection", "J1", line) in evidence(s, "proc_use", rows(s, "proc_use")[0]), selection
        assert sorted(s.rows["member_not_expanded"]) == [("R.PROCLIB", "RSEL", "not_reached")]
        # The selection is a fact of the job, on its record, whatever the job's lookups do.
        assert rows(s, "jes_selection") == [(selection,)], selection
        assert evidence(s, "jes_selection", (selection,)) == {("statement", "J1", line)}, selection
    # A comment or a JOBPARM without PROCLIB selects nothing; JCLLIB still decides first.
    s = snap(tmp_path / "plain", HEAD + "/*JOBPARM SYSAFF=*  P=X IS A COMMENT\n//*MAIN CLASS=A\n//S1       EXEC RSEL\n",
             {"RSEL": SELECTED})
    assert rows(s, "proc_use") == [("S1", "RSEL", "R.PROCLIB", "declared_order")]
    assert rows(s, "jes_selection") == []
    s = snap(tmp_path / "jcllib", HEAD + "/*JOBPARM PROCLIB=PROC02\n// JCLLIB ORDER=R.PROCLIB\n//S1       EXEC RSEL\n",
             {"RSEL": SELECTED}, order=())
    assert rows(s, "proc_use") == [("S1", "RSEL", "R.PROCLIB", "jcllib")]
    assert rows(s, "jes_selection") == [("JOBPARM PROCLIB=PROC02",)]
    # A JES2 statement that ends DD * data still selects.
    after_data = HEAD + "//S0       EXEC PGM=RPGM0\n//IN       DD *\nDATA\n/*JOBPARM PROCLIB=PROC02\n//S1       EXEC RSEL\n"
    s = snap(tmp_path / "data", after_data, {"RSEL": SELECTED})
    assert rows(s, "proc_use") == [("S1", "RSEL", unresolved("jes_proclib_selection:JOBPARM PROCLIB=PROC02"), "")]
    assert ("selection", "J1", 5) in evidence(s, "proc_use", rows(s, "proc_use")[0])
    assert evidence(s, "jes_selection", ("JOBPARM PROCLIB=PROC02",)) == {("statement", "J1", 5)}


def test_a_selection_the_site_declares_resolves_through_its_concatenation(tmp_path):
    """The manifest key jes_proclib_selections names the libraries a selection stands for;
    a job that codes two different selections stays unresolved whatever is declared."""
    def build(root: Path, job: str, declared: dict[str, list[str]]) -> Snapshot:
        members = {"R.JCLLIB/J1": job, "R.PROCLIB/RSEL": SELECTED, "R.PROC2/RSEL": SELECTED.replace("RSELPGM", "RSEL2")}
        manifest = G.write_libraries(root, members, roles={"R.PROCLIB": "procs", "R.PROC2": "procs"}, order=("R.PROCLIB",))
        raw = json.loads(manifest.read_text())
        raw["jes_proclib_selections"] = declared
        manifest.write_text(json.dumps(raw))
        return build_snapshot(manifest, root)

    job = HEAD + "/*JOBPARM PROCLIB=PROC02\n//S1       EXEC RSEL\n"
    s = build(tmp_path / "a", job, {"JOBPARM PROCLIB=PROC02": ["R.PROC2"]})
    assert rows(s, "proc_use") == [("S1", "RSEL", "R.PROC2", "declared_order")]
    assert rows(s, "program_run") == [("S1.P1", 0, "RSEL2")]
    assert ("selection", "J1", 2) in evidence(s, "proc_use", ("S1", "RSEL", "R.PROC2", "declared_order"))
    two = HEAD + "/*JOBPARM PROCLIB=PROC02\n//*MAIN PROC=03\n//S1       EXEC RSEL\n"
    s = build(tmp_path / "b", two, {"JOBPARM PROCLIB=PROC02": ["R.PROC2"], "MAIN PROC=03": ["R.PROC2"]})
    assert rows(s, "proc_use") == [("S1", "RSEL", unresolved("jes_proclib_selection:JOBPARM PROCLIB=PROC02"), "")]
    assert rows(s, "jes_selection") == [("JOBPARM PROCLIB=PROC02",), ("MAIN PROC=03",)]
    for bad in ({"JOBPARM PROCLIB=": ["R.PROC2"]}, {"PROCLIB=PROC02": ["R.PROC2"]}, {"MAIN PROC=02": "R.PROC2"}):
        with pytest.raises(EstateError, match="jes_proclib_selections|not a selection"):
            build(tmp_path / "c", job, bad)


# --- names a DD codes outside DSN=, and symbols in an IF expression --------------------------
def coded(snapshot: Snapshot) -> list[tuple[Any, ...]]:
    """name_coded rows of J1 other than those of the DSN, PGM, procedure, JOB and JCLLIB fields."""
    usual = {"DSN", "DSNAME", "PGM", "PROC", "", "ORDER", "(NAME)"}
    return sorted(row[2:] for row in snapshot.rows.get("name_coded", {}) if row[1] == "J1" and row[4] not in usual)


def test_a_data_set_a_dd_names_as_a_model_or_a_reference_is_coded_and_a_back_reference_is_not(tmp_path):
    """Chapter 12 (DD statement), DCB, LIKE, VOLUME and SECMODEL parameters; from memory, not
    checked against the reference: the first subparameter of DCB, the value of LIKE, the REF
    subparameter of VOLUME and the first subparameter of SECMODEL name a data set, or (DCB and
    REF) refer back to a DD with an asterisk; REFDD and DDNAME name a DD. Each data set name is a
    name_coded row of its operand on the record holding it; a reference gives none; none of them
    is a dd row."""
    job = HEAD + (
        "//S1       EXEC PGM=RPGM1\n"
        "//DX       DD DSN=R.X.NEW,DISP=(NEW,CATLG),DCB=R.MODEL.DSCB,\n"
        "//            LIKE=R.LIKE.DS,VOL=REF=R.VOLREF.DS\n"
        "//DY       DD DSN=R.Y.NEW,DCB=(R.MODEL.TWO,BLKSIZE=0),\n"
        "//            VOL=(PRIVATE,,,,REF=R.VOLREF.TWO),\n"
        "//            SECMODEL=(R.SEC.PROF,GENERIC)\n"
        "//DZ       DD DSN=R.Z.NEW,VOLUME=REF=R.VOLREF.THREE,SECMODEL=R.SEC.TWO\n"
        "//DB       DD DSN=R.B.NEW,DCB=*.DX,VOL=REF=*.S1.DX,REFDD=*.DY\n"
        "//DR       DD DDNAME=SYSIN,DCB=(RECFM=FB,LRECL=80)\n")
    s = snap(tmp_path, job)
    assert coded(s) == sorted([
        (3, "DD", "DCB", "dataset", "R.MODEL.DSCB"), (4, "DD", "LIKE", "dataset", "R.LIKE.DS"),
        (4, "DD", "VOL=REF", "dataset", "R.VOLREF.DS"), (5, "DD", "DCB", "dataset", "R.MODEL.TWO"),
        (6, "DD", "VOL=REF", "dataset", "R.VOLREF.TWO"), (7, "DD", "SECMODEL", "dataset", "R.SEC.PROF"),
        (8, "DD", "VOLUME=REF", "dataset", "R.VOLREF.THREE"), (8, "DD", "SECMODEL", "dataset", "R.SEC.TWO")])
    assert [row[3] for row in data_sets(s)] == ["R.B.NEW", "R.X.NEW", "R.Y.NEW", "R.Z.NEW"]
    assert s.not_parsed == []


def test_a_symbol_in_an_if_expression_is_coded_on_the_record_that_holds_it(tmp_path):
    """Chapter 17 (IF/THEN/ELSE/ENDIF statement construct); from memory, not checked: a symbol
    may stand in the relational expression, and an ampersand followed by a blank is the AND
    operator. The symbol is a name_coded row of the IF statement on the record holding it,
    continued records included; no symbol_use row says the system substitutes it there."""
    job = HEAD + (
        "//S1       EXEC PGM=RPGM1\n"
        "//CHK1     IF (S1.RC = &RCMAX) THEN\n"
        "//S2       EXEC PGM=RPGM2\n"
        "//         ENDIF\n"
        "//CHK2     IF (S1.RC = 0 & S2.RC = 0 |\n"
        "//            S1.RC = &RCALT) THEN\n"
        "//S3       EXEC PGM=RPGM3\n"
        "//         ENDIF\n")
    s = snap(tmp_path, job)
    assert coded(s) == [(3, "IF", "(EXPRESSION)", "symbol", "RCMAX"), (7, "IF", "(EXPRESSION)", "symbol", "RCALT")]
    tokens = {ref.token for row, refs in s.rows["name_coded"].items() if row[5] == "symbol" for ref in refs}
    assert tokens == {"&RCMAX", "&RCALT"}
    assert "symbol_use" not in s.rows or not s.rows["symbol_use"]


# --- names that are not names ------------------------------------------------------------
def test_a_value_that_is_not_a_name_is_unresolved_and_never_a_data_set_or_a_program(tmp_path):
    """Chapter 12 (DD statement), DSNAME parameter; Chapter 16 (EXEC statement), PGM
    parameter: a data set name is qualifiers of 1-8 characters, 44 at most, with a member or
    a generation; a program or member name is 1-8 characters. A scheduler variable left in a
    member, or an empty value a nullified symbol leaves, is neither: it is stated unresolved
    with its value."""
    job = HEAD + (
        "//S1       EXEC PGM=RPGM1\n"
        "//A        DD DSN=R.PAY.D%%ODATE,DISP=SHR\n"
        "//B        DD DSN=R.GDG(+1),DISP=(NEW,CATLG)\n"
        "//C        DD DSN=&&TMP(MEM1),DISP=(NEW,PASS)\n"
        "//D        DD DSN='R.QUOTED.NAME',DISP=SHR\n"
        "//E        DD DSN=R.TOOLONGQUAL.X,DISP=SHR\n"
        "//S2       EXEC PGM=%%PROG\n"
        "//S3       EXEC RNULL,DS=\n")
    procs = {"RNULL": "//RNULL    PROC DS=R.DEFAULT\n//P1       EXEC PGM=RPGM2\n//IN       DD DSN=&DS,DISP=SHR\n"}
    s = snap(tmp_path, job, procs)
    assert [(r[1], r[3]) for r in data_sets(s)] == [
        ("A", unresolved("not_a_data_set_name:R.PAY.D%%ODATE")), ("B", "R.GDG(+1)"), ("C", "&&TMP(MEM1)"),
        ("D", "R.QUOTED.NAME"), ("E", unresolved("not_a_data_set_name:R.TOOLONGQUAL.X")),
        ("IN", unresolved("not_a_data_set_name:"))]
    assert rows(s, "program_run") == [("S1", 0, "RPGM1"), ("S2", 1, unresolved("not_a_member_name:%%PROG")),
                                      ("S3.P1", 2, "RPGM2")]
    s = snap(tmp_path / "proc", HEAD + "//S1       EXEC PROC=R%%X\n// INCLUDE MEMBER=%%INC\n")
    assert rows(s, "proc_use") == [("S1", "R%%X", unresolved("not_a_member_name:R%%X"), "")]
    assert rows(s, "include_use") == [("S1", "%%INC", unresolved("not_a_member_name:%%INC"), "")]
