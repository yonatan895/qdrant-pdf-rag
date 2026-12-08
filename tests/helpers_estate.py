"""Synthetic estate for the estate map tests: a model, its oracle and a renderer.

Every name is invented here. Three layers, kept apart on purpose:
  1. a semantic model (jobs, procedures, INCLUDE groups) built from a seed;
  2. the oracle: rows and their evidence computed from the model only, never from rendered text;
  3. a renderer that writes the model as members with seeded surface variety (continuations,
     comments, sequence columns, in-stream data that looks like JCL, operand order, DISP forms)
     and records on which record each model element landed. The DISP form it chooses is
     recorded on the model element ("form"), since rows state the DISP as coded: the oracle
     reads that choice, so the model must be rendered before the oracle runs.
Strings holding FAKE or NOTREAL appear only in comments, in-stream data and the records after a
job's null statement (AFTER_NULL): a row naming one is a leak, unless it is a member-level row
of an AFTER_NULL record. The oracle shares no code with the parser.
"""

from __future__ import annotations

import json
import random
import re
import shutil
from collections import defaultdict
from pathlib import Path
from typing import Any

SYSTEM_SYMS = ("SYSNAME", "SYSPLEX", "SYSCLONE", "SYSUID", "SYSR1")
DEFAULT_ORDER = ["PROD.PROCLIB", "PROD.INCLLIB"]
JOBLIB = "PROD.JCLLIB"
NOT_EXPORTED = "VEND.PROCLIB"
LIBRARIES = {
    "PROD.JCLLIB": "jobs", "PROD.PROCLIB": "procs", "TEST.PROCLIB": "procs", "PROD.INCLLIB": "procs",
    "SYS1.PARMLIB": "other",
}
SNAPSHOT_DATE = "2026-12-08"
APPS = ["PAY", "GL", "INV", "CRM", "BIL", "STK", "HR", "TAX"]
PGMS = ["PAYCALC", "PAYPRNT", "GLPOST", "GLEXTR", "INVUPD", "INVRPT", "CRMLOAD", "BILRUN", "STKVAL",
        "TAXCALC", "HRSYNC"]
UTILS = ["IEBGENER", "IEFBR14", "SORT", "IDCAMS"]
CONDS = ["(4,LT)", "(0,NE)", "((4,LT,STEP010),(8,LE))", "EVEN", "(8,GE,STEP010)"]
IFS = ["STEP010.RC = 0", "RC < 8", "STEP010.RC GT 4 | STEP010.ABEND", "ABEND", "^STEP010.RUN"]
STAR_TRAPS = [" SORT FIELDS=(1,10,CH,A)", " DSN=FAKE.CARD.DS,DISP=SHR", "  INCLUDE MEMBER=FAKEINC",
              " REPRO INFILE(IN) OUTDATASET(FAKE.IDCAMS.DS)", " EXEC PGM=NOTREAL", " &FAKESYM IN DATA",
              "  SET HLQ=FAKE"]
DATA_TRAPS = ["//FAKESTEP EXEC PGM=NOTREAL", "//FAKEDD   DD DSN=FAKE.INSTREAM.DS,DISP=SHR",
              "//         SET HLQ=FAKE", "//FAKECALL EXEC FAKEPROC,HLQ=FAKE", "// INCLUDE MEMBER=FAKEINC",
              "//FAKEJOB  JOB (FAKE),CLASS=A"]
TRAP_COMMENTS = ["WAS DSN=FAKE.OLD.DS,DISP=SHR", "SEE PROC FAKEPROC", "EXEC PGM=NOTREAL REMOVED",
                 "INCLUDE MEMBER=FAKEINC LATER", "USES &FAKESYM", "DON'T CHANGE"]
# Records after a job's null statement: read, part of no job, listed only as their member codes them.
AFTER_NULL = ("//TRAILER  EXEC PGM=NOTREAL", "//FAKEDD   DD DSN=FAKE.AFTER.NULL,DISP=SHR")
COMMENT_CARDS = ["//* NIGHTLY CYCLE", "//*STEP999 EXEC PGM=NOTREAL",
                 "//*OLDDD   DD DSN=FAKE.COMMENTED.DS,DISP=SHR", "//* &FAKESYM IS NOT USED",
                 "//*        SET HLQ=FAKE", "//*", "//* CALLS FAKEPROC,HLQ=FAKE"]
IN_T = [("&HLQ..{app}.MASTER", "SHR", 6), ("PROD.{app}.REF", "SHR", 4), ("&HLQ..{app}.E&ENV..TRANS", "OLD", 4),
        ("&HLQ..{app}.HIST(0)", "SHR", 3), ("&LIB(&MEM)", "SHR", 2), ("&HLQ..{app}.D&RUNDT", "SHR", 2)]
OUT_T = [("&HLQ..{app}.EXTRACT", "NEW", 5), ("&HLQ..{app}.HIST(+1)", "NEW", 3), ("&&T{k}", "NEW", 3),
         ("&HLQ..{app}.LOG", "MOD", 3), ("&HLQ..{app}.&SYSNAME..AUDIT", "MOD", 1)]
PARMLIB_MEMBERS = {
    "PROGA1": ["/* NOT JCL: DSNAME(FAKE.PARM.LOAD) */", "APF ADD DSNAME(FAKE.AUTH.LOAD) SMS"],
    "COMMND00": ["COM='S FAKEPROC'", "//FAKEJOB  JOB (FAKE)", "//X EXEC PGM=NOTREAL"],
}

Model = dict[str, Any]
Rows = dict[str, set[tuple[Any, ...]]]

# The name rules of the row schema, written again here so that the oracle shares nothing with
# the parser: qualifiers of 1-8 characters, 44 in all, with a member or a generation; a
# temporary name; a member name.
_MEMBER = r"[A-Z@#$][A-Z0-9@#$]{0,7}"
_QUALIFIER = r"[A-Z@#$][A-Z0-9@#$-]{0,7}"


def is_dsname(text: str) -> bool:
    if text.startswith("&&"):
        return bool(re.fullmatch(rf"&&{_MEMBER}(\({_MEMBER}\))?", text))
    base, _, rest = text.partition("(")
    return (len(base) <= 44 and bool(re.fullmatch(rf"{_QUALIFIER}(\.{_QUALIFIER})*", base))
            and (not rest or bool(re.fullmatch(rf"({_MEMBER}|0|[+-][0-9]{{1,3}})\)", rest))))


def is_member(text: str) -> bool:
    return bool(re.fullmatch(_MEMBER, text))


def as_coded(text: str, valid: Any, reason: str) -> str:
    """A name as a member no job reached codes it: one holding a symbol is not a name yet."""
    if symbols_of(text):
        return f"UNRESOLVED:not_expanded:{text}"
    return text if valid(text) else f"UNRESOLVED:{reason}:{text}"


def ds(dsn: str | None, disp: str | None = None) -> Model:
    return {"dsn": dsn, "disp": disp}


def dd(name: str, kind: str = "ds", items: list[Model] | None = None, lines: list[str] | None = None,
       dlm: str | None = None, endmark: bool = True, form: str = "*") -> Model:
    return {"name": name, "kind": kind, "items": items or [], "lines": lines or [], "dlm": dlm,
            "endmark": endmark, "form": form}


def step(name: str, pgm: str | None = None, proc: str | None = None, over: dict[str, str] | None = None,
         dds: list[Model] | None = None, cond: str | None = None, includes: list[str] | None = None,
         ddover: list[list[Any]] | None = None, parm: str | None = None, style: int = 0,
         xkw: list[str] | None = None) -> Model:
    return {"t": "step", "name": name, "pgm": pgm, "proc": proc, "over": over or {}, "dds": dds or [],
            "cond": cond, "includes": includes or [], "ddover": ddover or [], "parm": parm, "style": style,
            "xkw": xkw or []}


def pick(rng: random.Random, table: list[tuple[str, str, int]], n: int) -> list[tuple[str, str, int]]:
    out = []
    pool = list(table)
    for _ in range(n):
        if not pool:
            break
        c = rng.choices(pool, weights=[w for _, _, w in pool])[0]
        pool.remove(c)
        out.append(c)
    return out


def trap_instream(rng: random.Random, name: str = "SYSIN") -> Model:
    r = rng.random()
    if r < 0.6:
        return dd(name, "instream", lines=rng.sample(STAR_TRAPS, 3), endmark=rng.random() < 0.6, form="*")
    if r < 0.8:
        return dd(name, "instream", lines=rng.sample(DATA_TRAPS, 3), form="DATA")
    return dd(name, "instream", lines=[*rng.sample(DATA_TRAPS, 3), "/* NOT THE END"], dlm="@@", form="DATA")


def make_proc(rng: random.Random, app: str, inner: str | None = None, style: int = 0) -> Model:
    params = {"HLQ": rng.choice(["PROD", "FIN"]), "ENV": rng.choice(["P", "Q"])}
    steps = []
    for k in range(rng.randint(1, 3)):
        st = step(f"PS{k + 1}0", pgm=rng.choice(PGMS))
        for j, (t, disp, _) in enumerate(pick(rng, IN_T, rng.randint(1, 2))):
            t = t.format(app=app, k=k)
            if "&LIB" in t:
                params.setdefault("LIB", "PROD.CNTL")
                params.setdefault("MEM", app + "CTL")
            st["dds"].append(dd(f"INPUT{j + 1}", items=[ds(t, disp)]))
        for j, (t, disp, _) in enumerate(pick(rng, OUT_T, rng.randint(0, 2))):
            coded = disp if not t.startswith("&&") or rng.random() < 0.5 else None
            st["dds"].append(dd(f"OUTPUT{j + 1}", items=[ds(t.format(app=app, k=k), coded)]))
        if rng.random() < 0.25:
            st["dds"][0]["items"].append(ds(f"PROD.{app}.REF2", "SHR"))
        st["dds"].append(dd("SYSPRINT", "sysout"))
        if rng.random() < 0.4:
            st["includes"].append(rng.choice(["STDLIB", "APPLIB"]))
        if rng.random() < 0.35:
            st["dds"].append(trap_instream(rng))
        if rng.random() < 0.25:
            st["cond"] = rng.choice(CONDS[:2] + CONDS[3:4])
        if rng.random() < 0.2:
            st["parm"] = rng.choice(["'&ENV'", "'DSN=FAKE.PARM.DS,X'", "'A,B C'", "'IT''S &ENV'"])
        steps.append(st)
    if style == 1:
        steps[0]["pgm"] = "&PROG"
        params["PROG"] = rng.choice(PGMS)
    if inner:
        over = rng.choice([{}, {"HLQ": "&HLQ"}, {"ENV": "X"}, {"HLQ": "FIN", "ENV": "&ENV"}])
        steps.insert(rng.randint(0, len(steps)), step("CALL1", proc=inner, style=rng.randint(0, 1), over=over))
    return {"params": params, "steps": steps}


def job_pgm_step(rng: random.Random, name: str, app: str, symok: bool) -> Model:
    st = step(name, pgm=rng.choice(PGMS + UTILS))
    hlq = "&HLQ." if symok and rng.random() < 0.6 else "PROD"
    ins = [(f"{hlq}.{app}.MASTER", "SHR"), (f"PROD.{app}.REF", "SHR"), (f"{hlq}.{app}.EXTRACT", "OLD"),
           (f"{hlq}.{app}.HIST(-1)", "SHR"), (f"PROD.CNTL({app}CTL)", "SHR")]
    outs: list[tuple[str, str | None]] = [(f"{hlq}.{app}.REPORT", "NEW"), (f"{hlq}.{app}.HIST(+1)", "NEW"),
                                          ("&&WORK", None), (f"{hlq}.{app}.LOG", "MOD")]
    for j, (t, disp) in enumerate(rng.sample(ins, rng.randint(1, 2))):
        st["dds"].append(dd(f"IN{j + 1}", items=[ds(t, disp)]))
    for j, (t, odisp) in enumerate(rng.sample(outs, rng.randint(0, 2))):
        st["dds"].append(dd(f"OUT{j + 1}", items=[ds(t, odisp)]))
    if rng.random() < 0.2:
        st["dds"][0]["items"].append(ds(f"PROD.{app}.REF2", "SHR"))
        st["dds"][0]["items"].append(ds("PROD.COMMON.REF", "SHR"))
    st["dds"].append(dd("SYSPRINT", "sysout"))
    if rng.random() < 0.45:
        st["dds"].append(trap_instream(rng))
    if rng.random() < 0.2:
        st["includes"].append(rng.choice(["STDLIB", "RPTDD"]))
    if rng.random() < 0.2:
        st["cond"] = rng.choice(CONDS)
    if rng.random() < 0.15:
        st["parm"] = rng.choice(["'DSN=FAKE.PARM.DS,X'", "'A,B C'", "'&CYCLE'" if symok else "'X'"])
    return st


def job_proc_step(rng: random.Random, name: str, app: str, procnames: list[str], symok: bool) -> Model:
    st = step(name, proc=rng.choice(procnames), style=rng.randint(0, 1))
    choices = [("HLQ", "TEST"), ("ENV", "T"), ("RUNDT", "261208"), ("LIB", "TEST.CNTL"), ("MEM", "ALTCTL"),
               ("PROG", "ALTPGM")]
    if symok:
        choices.append(("HLQ", "&HLQ"))
    for s, v in rng.sample(choices, rng.randint(0, 3)):
        st["over"][s] = v
    r = rng.random()
    if r < 0.2:
        st["ddover"].append(["PS10", dd("INPUT1", items=[ds(f"TEST.{app}.OVERRIDE", "SHR")])])
    elif r < 0.3:
        st["ddover"].append(["PS10", dd("OUTPUT1", items=[ds(f"TEST.{app}.ALTOUT", "NEW")])])
    elif r < 0.4:
        st["ddover"].append(["PS20", dd("EXTRA1", items=[ds(f"PROD.{app}.ADDED", "SHR"), ds("PROD.COMMON.REF", "SHR")])])
    elif r < 0.45:
        st["ddover"].append(["PS10", dd("SYSPRINT", "dummy")])
    if rng.random() < 0.15:
        st["cond"] = rng.choice(CONDS)
    if rng.random() < 0.1:
        st["xkw"] = ["PARM.PS10='X,Y'", "REGION.PS10=64M"]
    return st


def make_estate(seed: int, njobs: int) -> Model:
    rng = random.Random(seed)
    estate: Model = {"seed": seed, "procs": {}, "includes": {}, "jobs": {}}
    nproc = max(11, njobs // 4)
    names: list[str] = []
    for p in range(nproc):
        app = APPS[p % 8]
        name = f"{app}P{p:03d}" if p < 1000 else f"{app[:2]}P{p:X}"
        inner = None
        if p >= 3 and p % 4 == 3:
            inner = names[p - 3]
        if p >= 8 and p % 8 == 0:
            inner = names[p - 1]
        estate["procs"]["PROD.PROCLIB/" + name] = make_proc(rng, app, inner, style=1 if p % 5 == 2 else 0)
        names.append(name)
    for p in range(0, nproc, max(1, nproc // 2 if nproc < 24 else 12)):
        estate["procs"]["TEST.PROCLIB/" + names[p]] = make_proc(rng, APPS[p % 8], None, 0)
    estate["procs"]["TEST.PROCLIB/TESTONLY"] = make_proc(rng, "PAY", None, 0)
    names.append("TESTONLY")
    inc = estate["includes"]
    inc["PROD.INCLLIB/STDLIB"] = {"dds": [dd("STEPLIB", items=[ds("PROD.LOADLIB", "SHR"),
                                                              ds("PROD.COMMON.LOADLIB", "SHR")])]}
    inc["PROD.INCLLIB/APPLIB"] = {"dds": [dd("APPLOAD", items=[ds("&HLQ..APP.LOADLIB", "SHR")])],
                                  "includes": ["COMMDD"]}
    inc["PROD.INCLLIB/COMMDD"] = {"dds": [dd("SYSUDUMP", "sysout"), dd("ABNLTERM", "dummy"),
                                          dd("CEEOPTS", items=[ds("PROD.CEE.OPTS", "SHR")])]}
    inc["PROD.INCLLIB/STDSYMS"] = {"sets": [["HLQ", "PROD"], ["ENV", "P"], ["CYCLE", "D"]]}
    inc["PROD.INCLLIB/RPTDD"] = {"dds": [dd("REPORT", "sysout"), dd("RPTFILE", items=[ds("&HLQ..RPT.FILE", "MOD")])]}
    inc["TEST.PROCLIB/STDSYMS"] = {"sets": [["HLQ", "TEST"], ["ENV", "T"], ["CYCLE", "D"]]}
    for i in range(njobs):
        app = APPS[i % 8]
        member = f"{app}J{i:03d}" if i < 1000 else f"{app[:2]}J{i:05X}"
        job: Model = {"jobname": member if i % 3 else f"{app}D{i:03d}"[:8], "jcllib": [], "body": [],
                      "seq": i % 5 == 3, "null_end": i % 4 == 1, "jes2": i % 6 == 2, "notes": i % 3}
        mode, k = i % 4, i % 40
        body = job["body"]
        if mode == 1:
            body.append({"t": "set", "pairs": [["HLQ", "TEST"]]})
        elif mode == 2:
            body.append({"t": "set", "pairs": [["HLQ", "PROD"], ["ENV", "Q"]]})
            body.append({"t": "set", "pairs": [["CYCLE", "D"]]})
        elif mode == 3:
            body.append({"t": "include", "name": "STDSYMS"})
        symok = mode != 0
        job["jcllib"] = {1: ["TEST.PROCLIB"], 4: ["TEST.PROCLIB", "PROD.PROCLIB"],
                         6: ["PROD.PROCLIB", "TEST.PROCLIB"]}.get(i % 7, [])
        pool = names if "TEST.PROCLIB" in job["jcllib"] else names[:-1]
        steps: list[Model] = []
        for s in range(rng.randint(2, 5)):
            nm = f"STEP{(s + 1) * 10:03d}"
            steps.append(job_proc_step(rng, nm, app, pool, symok) if rng.random() < 0.5
                         else job_pgm_step(rng, nm, app, symok))
        if steps[0]["proc"]:
            steps[0] = job_pgm_step(rng, "STEP010", app, symok)
            steps[0]["cond"] = None
        if not any(d["name"] == "OUT1" for d in steps[0]["dds"]):
            steps[0]["dds"].insert(0, dd("OUT1", items=[ds(f"PROD.{app}.STAGE", "NEW")]))
        # deliberate cases, by position so every estate of 40 jobs or more has each
        if k == 5:
            steps.append(step("SCHD010", pgm="PAYCALC", dds=[dd("DAILY", items=[ds(f"PROD.{app}.D&ODATE", "SHR")])]))
        if k == 7:
            steps.append(step("SYSS010", pgm="GLPOST", dds=[dd("AUDIT", items=[ds("PROD.&SYSNAME..AUDIT", "MOD")])]))
        if k == 9:
            steps.append(step("VEND010", proc="SORTPROC", over={"HLQ": "PROD"},
                              ddover=[["SORT", dd("SORTIN", items=[ds(f"PROD.{app}.UNSORTED", "SHR")])]]))
        if k == 11:
            steps.append(step("MISS010", pgm="INVRPT", includes=["MISSINC"], dds=[dd("SYSPRINT", "sysout")]))
        if k == 13:
            steps.append(step("ORPH010", proc=names[0], ddover=[["PSX0", dd("NOPE", items=[ds(f"PROD.{app}.ORPHAN", "SHR")])]]))
        if k == 15:
            steps.append(step("BACK010", pgm="*.STEP010.OUT1", dds=[dd("SYSPRINT", "sysout")]))
        if k == 17:
            body.append({"t": "iproc", "name": "LOCALP", "proc": make_proc(rng, app, None, 0)})
            steps.append(step("INST010", proc="LOCALP", over={"HLQ": "TEST"}))
        if k == 19:
            steps.append({"t": "set", "pairs": [["HLQ", "FIN"]]})
            steps.append(step("RSET010", pgm="TAXCALC", dds=[dd("LATE", items=[ds(f"&HLQ..{app}.LATE", "SHR")])]))
        if k == 21:
            steps.append(step("REFB010", pgm="IEBGENER", dds=[dd("SYSUT1", items=[ds("*.STEP010.OUT1", "OLD")]),
                                                               dd("SYSUT2", items=[ds("*.NOSTEP.NODD", "OLD")])]))
        if k in (23, 24, 25):
            steps.append(step("TSO010", pgm="IKJEFT01", dds=[
                dd("SYSTSPRT", "sysout"),
                dd("SYSTSIN", "instream", lines=[f" %{APPS[k % 4]}RX{k % 4 + 1:02d} PROD", " PROFILE NOPREFIX"], form="*")]))
        if k == 27:
            steps.append(step("UNQL010", proc=names[1], ddover=[[None, dd("INPUT1", items=[ds(f"TEST.{app}.UNQUAL", "SHR")])]]))
        if k == 29:
            steps.append(step("DISP010", proc=names[2], ddover=[["PS10", dd("INPUT1", items=[ds(None, "OLD")])]]))
        if k == 31:
            steps.append(step("DLM010", pgm="IDCAMS", dds=[
                dd("SYSIN", "instream", lines=[*DATA_TRAPS[:4], "/* STILL DATA"], dlm="$$", form="DATA"),
                dd("AFTER", items=[ds(f"PROD.{app}.AFTERDLM", "SHR")])]))
        if k == 33:
            steps.append(step("NEST010", proc=names[8] if len(names) > 9 else names[3],
                              over={"RUNDT": "&CYCLE.01"} if symok else {}))
        if k == 35:
            # A JCLLIB library that was not exported stands ahead of the declared order.
            job["jcllib"] = [NOT_EXPORTED, *job["jcllib"]]
        if mode == 2 and len(steps) >= 3:
            steps = [steps[0], {"t": "if", "expr": rng.choice(IFS), "then": [steps[1]],
                                "else": [steps[2]] if i % 8 == 2 else []}, *steps[3:]]
        body.extend(steps)
        estate["jobs"][member] = job
    return estate


# ---------------------------------------------------------------- oracle (from the model only)
Supply = frozenset[tuple[str, Any]]  # (evidence role, mark key) pairs
NONE: Supply = frozenset()


def symbols_of(text: str | None) -> list[str]:
    out: list[str] = []
    i = 0
    t = text or ""
    while i < len(t):
        if t.startswith("&&", i):
            i += 2
            continue
        if t[i] == "&":
            j = i + 1
            while j < len(t) and (t[j].isalnum() or t[j] in "#@$") and j - i - 1 < 8:
                j += 1
            if j > i + 1:
                out.append(t[i + 1:j])
            i = j
        else:
            i += 1
    return out


def substitute(t: str, env: dict[str, tuple[str, Supply]]) -> tuple[str, Supply]:
    out: list[str] = []
    used: set[tuple[str, Any]] = set()
    bad: str | None = None
    i = 0
    while i < len(t):
        if t.startswith("&&", i):
            out.append("&&")
            i += 2
        elif t[i] == "&":
            j = i + 1
            while j < len(t) and (t[j].isalnum() or t[j] in "#@$") and j - i - 1 < 8:
                j += 1
            name = t[i + 1:j]
            if not name:
                out.append("&")
                i += 1
                continue
            if name in env:
                value, supply = env[name]
                used |= supply
                if value.startswith("UNRESOLVED:"):
                    bad = bad or value
                out.append(value)
            else:
                kind = "system_symbol" if name in SYSTEM_SYMS else "symbol_undefined"
                bad = bad or f"UNRESOLVED:{kind}:{name}"
            if j < len(t) and t[j] == ".":
                j += 1
            i = j
        else:
            out.append(t[i])
            i += 1
    return (bad if bad else "".join(out)), frozenset(used)


def member_facts(rows: Rows, lib: str, member: str, steps: list[Model], params: dict[str, str] | None = None,
                 sets: list[list[str]] | tuple[()] = (), dds: list[Model] | tuple[()] = ()) -> None:
    def use(text: str | None) -> None:
        for s in symbols_of(text):
            rows["symbol_use"].add((lib, member, s))

    for s, v in (params or {}).items():
        rows["symbol_def"].add((lib, member, s, "PROC", v))
    for s, v in sets:
        rows["symbol_def"].add((lib, member, s, "SET", v))
    for d in dds:
        for it in d["items"]:
            use(it["dsn"])
    for st in steps:
        use(st["pgm"])
        use(st["parm"])
        for s, v in st["over"].items():
            rows["symbol_def"].add((lib, member, s, "EXEC", v))
            use(v)
        for d in st["dds"] + [o[1] for o in st["ddover"]]:
            for it in d["items"]:
                use(it["dsn"])
        if st["proc"]:
            rows["proc_call"].add((lib, member, st["name"], st["proc"]))
        for n in st["includes"]:
            rows["include"].add((lib, member, n))


def flat_steps(items: list[Model]) -> Any:
    for it in items:
        if it["t"] == "step":
            yield it
        elif it["t"] == "if":
            yield from flat_steps(it["then"])
            yield from flat_steps(it["else"])


Env = dict[str, tuple[str, Supply]]


def oracle(estate: Model) -> tuple[dict[str, list[tuple[Any, ...]]], dict[tuple[str, tuple[Any, ...]], Supply]]:
    """(rows by type, evidence by (type, row)). Evidence is a set of (role, mark key); the
    renderer says on which record each mark key landed."""
    rows: Rows = defaultdict(set)
    evidence: dict[tuple[str, tuple[Any, ...]], Supply] = {}
    procs, incs = estate["procs"], estate["includes"]
    reached: set[str] = set()  # "LIB/MEMBER" of every procedure and INCLUDE group a job reached

    def add(kind: str, row: tuple[Any, ...], items: Any = ()) -> None:
        rows[kind].add(row)
        evidence.setdefault((kind, row), frozenset(items))

    for key, p in procs.items():
        lib, name = key.split("/")
        member_facts(rows, lib, name, p["steps"], p["params"])
    for key, inc in incs.items():
        lib, name = key.split("/")
        member_facts(rows, lib, name, [], None, inc.get("sets", []), inc.get("dds", []))
        for n in inc.get("includes", []):
            rows["include"].add((lib, name, n))

    def expand(member: str, job: Model) -> None:
        jid = f"{JOBLIB}({member})"
        rows["job_card"].add((JOBLIB, member, job["jobname"]))
        for n, lib in enumerate(job["jcllib"]):
            rows["jcllib"].add((JOBLIB, member, n, lib))
        order = [(lib, "jcllib") for lib in job["jcllib"]] + [(lib, "declared_order") for lib in DEFAULT_ORDER]
        allsets = [pr for it in job["body"] if it["t"] == "set" for pr in it["pairs"]]
        member_facts(rows, JOBLIB, member, list(flat_steps(job["body"])), None, allsets)
        for it in job["body"]:
            if it["t"] == "iproc":
                member_facts(rows, JOBLIB, member, it["proc"]["steps"], it["proc"]["params"])
            if it["t"] == "include":
                rows["include"].add((JOBLIB, member, it["name"]))
        state = {"seq": 0, "ord": 0}
        instream: dict[str, Model] = {}
        table: dict[tuple[str, str], tuple[str, Supply]] = {}

        def find(name: str, members: Model) -> tuple[str, str]:
            for lib, rule in order:
                if LIBRARIES.get(lib, "other") == "other":
                    return f"UNRESOLVED:search_library_not_in_snapshot:{lib}", ""
                if f"{lib}/{name}" in members:
                    reached.add(f"{lib}/{name}")
                    return lib, rule
            return "", ""

        def include(name: str, mark: Any, path: str, env: Env, target: list[Any], chain: Supply,
                    calls: Supply) -> None:
            lib, rule = find(name, incs)
            here = frozenset({("include", mark)})
            row = (jid, path, name, lib if rule else (lib or "UNRESOLVED:include_not_in_snapshot"), rule)
            add("include_use", row, {("statement", mark)} | chain | calls)
            if not rule:
                return
            inc = incs[f"{lib}/{name}"]
            for pair in inc.get("sets", []):
                env[pair[0]] = (pair[1], frozenset({("symbol", ("set", id(pair)))}) | here | chain)
            for d in inc.get("dds", []):
                target.append((d, "include", here | chain))
            for n, inner in enumerate(inc.get("includes", [])):
                include(inner, ("ginc", id(inc), n), path, env, target, here | chain, calls)

        def resolve_dd(d: Model, origin: str, env: Env, where: Supply) -> Model:
            out = []
            for it in d["items"]:
                t = it["dsn"]
                value: tuple[str, Any] | None
                if t is None:
                    value = None
                elif t.startswith("*."):
                    value = ("*", tuple(t[2:].split(".")))
                else:
                    text, supply = substitute(t, env)
                    if not text.startswith("UNRESOLVED:") and not is_dsname(text):
                        text = f"UNRESOLVED:not_a_data_set_name:{text}"
                    value = (text, supply)
                out.append({"value": value, "disp": it["disp"], "item": it, "disp_item": it, "orig": it,
                            "origin": origin, "where": where, "base": None})
            return {"name": d["name"], "kind": d["kind"], "rows": out}

        def emit(path: str, eff: list[Model], calls: Supply, prefix: str, uncoded: str = "") -> None:
            for e in eff:
                if e["kind"] != "ds":
                    rows["dd_other"].add((jid, path, e["name"], e["kind"]))
                    continue
                for n, r in enumerate(e["rows"]):
                    if r["value"] is None:
                        rows["dd_other"].add((jid, path, e["name"], "no_dsn"))
                        continue
                    text, supply = r["value"]
                    items = {("statement", ("dsn", id(r["item"])))} | r["where"] | calls
                    if text == "*":
                        hit = table.get((prefix + ".".join(supply[:-1]), supply[-1]))
                        if hit is None:
                            text, supply = "UNRESOLVED:referback", NONE
                        else:
                            text = hit[0]
                            supply = frozenset(("target" if role == "statement" else role, k) for role, k in hit[1]
                                               if role not in ("disp", "overrides"))
                    items |= supply
                    if r["disp"] is not None:
                        items.add(("disp", ("disp", id(r["disp_item"]))))
                    if r["base"] is not None:
                        items.add(("overrides", ("dd", id(r["base"]))))
                    coded = r["disp_item"]["form"] if r["disp"] is not None else uncoded
                    row = (jid, path, e["name"], n, text, coded, r["origin"])
                    add("dd", row, items)
                    if n == 0:
                        table.setdefault((path, e["name"]), (text, evidence[("dd", row)]))

        def run(st: Model, path: str, env: Env, ifctx: list[str], calls: Supply,
                overrides: list[tuple[Model, Env, Supply]], cond_all: str | None, prefix: str) -> None:
            here = ("exec", id(st))
            if st["pgm"]:
                cond = cond_all if cond_all is not None else (st["cond"] or "")
                if cond or ifctx:
                    add("cond_ctx", (jid, path, cond, " / ".join(ifctx)))
                if st["pgm"].startswith("*."):
                    prog, supply = "UNRESOLVED:referback_program", NONE
                else:
                    prog, supply = substitute(st["pgm"], env)
                    if not prog.startswith("UNRESOLVED:") and not is_member(prog):
                        prog = f"UNRESOLVED:not_a_member_name:{prog}"
                add("program_run", (jid, path, state["seq"], prog), {("statement", here)} | calls | supply)
                state["seq"] += 1
                base: list[Any] = [(d, "job" if not calls else "proc", NONE) for d in st["dds"]]
                for n, name in enumerate(st["includes"]):
                    include(name, ("sinc", id(st), n), path, env, base, NONE, calls)
                eff = [resolve_dd(d, origin, env, where) for d, origin, where in base]
                for od, oenv, ocalls in overrides:
                    new = resolve_dd(od, "added", oenv, ocalls)
                    hit = next((e for e in eff if e["name"] == od["name"]), None)
                    if hit is None:
                        eff.append(new)
                    elif hit["kind"] == "ds" and new["kind"] == "ds":
                        old, row = hit["rows"][0], new["rows"][0]
                        if row["value"] is not None:
                            old["value"], old["item"] = row["value"], row["item"]
                        if row["disp"] is not None:
                            old["disp"], old["disp_item"] = row["disp"], row["item"]
                        old["base"], old["origin"] = old["orig"], "override"
                    else:
                        for row in new["rows"]:
                            row["origin"] = "override"
                            row["base"] = hit["rows"][0]["orig"] if hit["rows"] else None
                        eff[eff.index(hit)] = new
                emit(path, eff, calls, prefix)
                return
            name = st["proc"]
            proc: Model | None
            if name in instream:
                lib, rule, proc = "*INSTREAM", "instream", instream[name]
            else:
                lib, rule = find(name, procs)
                proc = procs.get(f"{lib}/{name}") if rule else None
                lib = lib or "UNRESOLVED:proc_not_in_snapshot"
            add("proc_use", (jid, path, name, lib, rule), {("statement", here)} | calls)
            new_env = dict(env)
            if proc:
                for s, v in proc["params"].items():
                    new_env[s] = (v, frozenset({("symbol", ("param", id(proc), s))}))
            for s, v in st["over"].items():
                text, supply = substitute(v, env) if "&" in v else (v, NONE)
                add("proc_override", (jid, path, s, text), {("statement", ("over", id(st), s))} | calls | supply)
                new_env[s] = (text, frozenset({("symbol", ("over", id(st), s))}) | supply)
            inner_calls = calls | {("call", here)}
            if not proc:
                for target, od in st["ddover"]:
                    placed = resolve_dd(od, "caller", env, NONE)
                    emit(f"{path}.{target}" if target else path, [placed], inner_calls, prefix, lib)
                return
            names = [p["name"] for p in proc["steps"]]
            per_step: dict[int, list[tuple[Model, Env, Supply]]] = defaultdict(list)
            for target, od in st["ddover"]:
                index = 0 if target is None else (names.index(target) if target in names else None)
                if index is None or not proc["steps"][index]["pgm"]:
                    coded = od["items"][0] if od["items"] and od["items"][0]["dsn"] is not None else None
                    proof = {("statement", ("dsn", id(coded)))} | inner_calls if coded else ()
                    add("override_orphan", (jid, path, f"{target or ''}.{od['name']}"), proof)
                else:
                    per_step[index].append((od, env, calls))
            for n, ps in enumerate(proc["steps"]):
                run(ps, f"{path}.{ps['name']}", new_env, ifctx, inner_calls, per_step[n], st["cond"], path + ".")

        def walk(items: list[Model], env: Env, ifctx: list[str]) -> None:
            for it in items:
                if it["t"] == "set":
                    for pair in it["pairs"]:
                        env[pair[0]] = (pair[1], frozenset({("symbol", ("set", id(pair)))}))
                elif it["t"] == "include":
                    include(it["name"], ("jinc", id(it)), "", env, [], NONE, NONE)
                elif it["t"] == "iproc":
                    instream[it["name"]] = it["proc"]
                elif it["t"] == "if":
                    walk(it["then"], env, [*ifctx, "IF " + it["expr"]])
                    walk(it["else"], env, [*ifctx, "ELSE " + it["expr"]])
                else:
                    kind = "PGM" if it["pgm"] else "PROC"
                    rows["job_step"].add((jid, state["ord"], it["name"], kind, it["pgm"] or it["proc"]))
                    state["ord"] += 1
                    run(it, it["name"], env, ifctx, NONE, [], None, "")

        walk(job["body"], {}, [])

    for member, job in estate["jobs"].items():
        expand(member, job)

    # Procedures and INCLUDE groups no job reached: their DD and EXEC PGM statements as coded.
    def member_dds(lib: str, name: str, step_name: str, dds: list[tuple[str, Model]]) -> None:
        for prefix, d in dds:
            if d["kind"] != "ds":
                continue
            for n, it in enumerate(d["items"]):
                if it["dsn"] is None:
                    continue
                value = ("UNRESOLVED:referback" if it["dsn"].startswith("*.")
                         else as_coded(it["dsn"], is_dsname, "not_a_data_set_name"))
                coded = it["form"] if it["disp"] is not None else ""
                items = {("statement", ("dsn", id(it)))} | ({("disp", ("disp", id(it)))} if it["disp"] else set())
                add("member_dd", (lib, name, step_name, prefix + d["name"], n, value, coded), items)

    for key, p in procs.items():
        if key in reached:
            continue
        lib, name = key.split("/")
        rows["member_not_expanded"].add((lib, name, "not_reached"))
        for st in p["steps"]:
            called = as_coded(st["pgm"] or st["proc"], is_member, "not_a_member_name")
            add("member_program" if st["pgm"] else "member_proc", (lib, name, st["name"], called),
                {("statement", ("exec", id(st)))})
            member_dds(lib, name, st["name"], [("", d) for d in st["dds"]]
                       + [((target + ".") if target else "", d) for target, d in st["ddover"]])
            for n, group in enumerate(st["includes"]):
                add("member_include", (lib, name, st["name"], as_coded(group, is_member, "not_a_member_name")),
                    {("statement", ("sinc", id(st), n))})
    for key, inc in incs.items():
        if key not in reached:
            lib, name = key.split("/")
            rows["member_not_expanded"].add((lib, name, "not_reached"))
            member_dds(lib, name, "", [("", d) for d in inc.get("dds", [])])
            for n, group in enumerate(inc.get("includes", [])):
                add("member_include", (lib, name, "", as_coded(group, is_member, "not_a_member_name")),
                    {("statement", ("ginc", id(inc), n))})
    # Statements after a null statement belong to no job: listed as their member codes them.
    for member, job in estate["jobs"].items():
        if job["null_end"]:
            rows["member_program"].add((JOBLIB, member, "TRAILER", "NOTREAL"))
            rows["member_dd"].add((JOBLIB, member, "TRAILER", "FAKEDD", 0, "FAKE.AFTER.NULL", "SHR"))
    return {k: sorted(v, key=repr) for k, v in rows.items()}, evidence


def coded_names(estate: Model) -> set[tuple[str, str]]:
    """(kind, name) of every name the members of the read libraries code in a naming field, as
    coded (apostrophes removed, nothing substituted): what the name_coded rows must hold. A value
    holding a symbol, a backward reference or NULLFILE is not a name as coded."""
    out: set[tuple[str, str]] = set()

    def name(kind: str, text: str | None) -> None:
        if text is None:
            return
        text = text[1:-1] if len(text) > 1 and text[0] == text[-1] == "'" else text
        valid = is_dsname if kind == "dataset" else is_member
        if text != "NULLFILE" and not re.search(r"(?<!&)&(?!&)", text) and valid(text):
            out.add((kind, text))

    def dds(items: list[Model]) -> None:
        for d in items:
            for it in d["items"] if d["kind"] == "ds" else []:
                name("dataset", it["dsn"])

    def steps(items: list[Model]) -> None:
        for st in items:
            name("program", st["pgm"]) if st["pgm"] else name("proc", st["proc"])
            dds([*st["dds"], *(d for _, d in st["ddover"])])
            for group in st["includes"]:
                name("include", group)

    def body(items: list[Model]) -> None:
        for it in items:
            if it["t"] == "include":
                name("include", it["name"])
            elif it["t"] == "iproc":
                name("proc", it["name"])
                steps(it["proc"]["steps"])
            elif it["t"] == "if":
                body(it["then"])
                body(it["else"] or [])
            elif it["t"] == "step":
                steps([it])

    for proc in estate["procs"].values():
        steps(proc["steps"])
    for inc in estate["includes"].values():
        dds(inc.get("dds", []))
        for group in inc.get("includes", []):
            name("include", group)
    for job in estate["jobs"].values():
        name("job", job["jobname"])
        for lib in job["jcllib"]:
            name("dataset", lib)
        body(job["body"])
        if job["null_end"]:
            name("program", "NOTREAL")
            name("dataset", "FAKE.AFTER.NULL")
    return out


# ---------------------------------------------------------------- renderer (surface variety)
DISP_FORMS = {"SHR": ["SHR", "(SHR)", "(SHR,KEEP)"], "OLD": ["OLD", "(OLD,KEEP)", "(OLD,DELETE)"],
              "NEW": ["(NEW,CATLG,DELETE)", "(NEW,PASS)", "(NEW,CATLG)", "(,CATLG,DELETE)", "NEW"],
              "MOD": ["MOD", "(MOD,CATLG)", "(MOD,KEEP)"]}
Marks = dict[Any, tuple[str, str, int]]


def split_commas(text: str) -> list[str]:
    tokens, current, quoted = [], "", False
    for ch in text:
        current += ch
        if ch == "'":
            quoted = not quoted
        elif ch == "," and not quoted:
            tokens.append(current)
            current = ""
    if current:
        tokens.append(current)
    return tokens


class Writer:
    """The records of one member, and where each model element landed in them."""

    def __init__(self, rng: random.Random, lib: str, member: str, marks: Marks) -> None:
        self.rng, self.lib, self.member, self.marks = rng, lib, member, marks
        self.lines: list[str] = []

    def mark(self, key: Any, line: int | None = None) -> None:
        self.marks[key] = (self.lib, self.member, len(self.lines) + 1 if line is None else line)

    def raw(self, *lines: str) -> None:
        self.lines.extend(lines)

    def stmt(self, name: str, op: str, operands: list[str], keys: list[Any] | None = None,
             comment_ok: bool = True, first: Any = None) -> None:
        """One statement, continued after any comma; keys[i] marks the record of operand i, and
        `first` marks the statement's first record."""
        rng = self.rng
        head = "//" + name.ljust(rng.choice([8, 8, 9, 10])) + " " + op
        start = len(self.lines) + 1
        if first is not None:
            self.mark(first, start)
        if not operands:
            self.lines.append(head)
            return
        lines: list[str] = []
        current = head + " " * rng.choice([1, 1, 2, 3])
        opened = False
        for index, operand in enumerate(operands):
            tokens = split_commas(operand + ("," if index < len(operands) - 1 else ""))
            for position, token in enumerate(tokens):
                if opened and (len(current) + len(token) > 71 or rng.random() < 0.18):
                    comment = rng.choice(TRAP_COMMENTS)
                    if comment_ok and rng.random() < 0.3 and len(current) + len(comment) + 1 <= 71:
                        current += " " + comment
                    lines.append(current)
                    current = "//" + " " * rng.randint(1, 13)
                if position == 0 and keys and keys[index] is not None:
                    self.mark(keys[index], start + len(lines))
                current += token
                opened = True
        comment = rng.choice(TRAP_COMMENTS)
        if comment_ok and rng.random() < 0.15 and len(current) + len(comment) + 2 <= 71:
            current += "  " + comment
        lines.append(current)
        assert all(len(x) <= 71 for x in lines), lines
        self.lines.extend(lines)


def quote(rng: random.Random, value: str) -> str:
    """A symbol value as coded: a value holding a symbol is never in apostrophes (a symbol in
    apostrophes is not substituted there); one with a period always is."""
    if "&" in value:
        return value
    plain = bool(value) and all(c.isalnum() or c in "#@$" for c in value)
    return value if plain and rng.random() < 0.8 else f"'{value}'"


def render_dd(w: Writer, d: Model, prefix: str = "") -> None:
    rng = w.rng
    name = prefix + d["name"]
    if d["kind"] == "sysout":
        w.stmt(name, "DD", [rng.choice(["SYSOUT=*", "SYSOUT=A", "SYSOUT=(X,,STD)"])])
        return
    if d["kind"] == "dummy":
        w.stmt(name, "DD", ["DUMMY"])
        return
    if d["kind"] == "instream":
        w.stmt(name, "DD", [d["form"]] + (["DLM=" + d["dlm"]] if d["dlm"] else []), comment_ok=False)
        w.raw(*d["lines"])
        if d["dlm"]:
            w.raw(d["dlm"])
        elif d["form"] == "DATA" or d["endmark"]:
            w.raw("/*")
        return
    for n, it in enumerate(d["items"]):
        ops: list[tuple[str, Any]] = []
        if it["dsn"] is not None:
            ops.append((rng.choice(["DSN=", "DSN=", "DSNAME="]) + it["dsn"], ("dsn", id(it))))
        if it["disp"] is not None:
            it["form"] = rng.choice(DISP_FORMS[it["disp"]])
            ops.append(("DISP=" + it["form"], ("disp", id(it))))
        if it["disp"] in ("NEW", None) and it["dsn"] and not it["dsn"].startswith("*."):
            extra = rng.sample(["UNIT=SYSDA", "SPACE=(CYL,(5,1),RLSE)", "DCB=(RECFM=FB,LRECL=80,BLKSIZE=0)"],
                               rng.randint(1, 3))
            ops += [(x, None) for x in extra]
        elif rng.random() < 0.1:
            ops.append(("VOL=SER=PRD001", None))
        rng.shuffle(ops)
        w.stmt(name if n == 0 else "", "DD", [o for o, _ in ops], [k for _, k in ops], first=("dd", id(it)))


def render_step(w: Writer, st: Model) -> None:
    rng = w.rng
    if rng.random() < 0.25:
        w.raw(rng.choice(COMMENT_CARDS))
    keys: list[Any] = [("exec", id(st))]
    if st["pgm"]:
        ops = ["PGM=" + st["pgm"]]
    else:
        ops = [("PROC=" if st["style"] else "") + st["proc"]]
        for s, v in st["over"].items():
            ops.append(f"{s}={quote(rng, v)}")
            keys.append(("over", id(st), s))
        ops += st["xkw"]
    if st["parm"]:
        ops.append("PARM=" + st["parm"])
    if st["cond"]:
        ops.append("COND=" + st["cond"])
    if st["pgm"] and rng.random() < 0.2:
        ops.append("REGION=0M")
    keys += [None] * (len(ops) - len(keys))
    w.stmt(st["name"], "EXEC", ops, keys)
    for d in st["dds"]:
        render_dd(w, d)
        if rng.random() < 0.08:
            w.raw(rng.choice(COMMENT_CARDS))
    for n, name in enumerate(st["includes"]):
        w.stmt(rng.choice(["", "INC1"]), "INCLUDE", ["MEMBER=" + name], [("sinc", id(st), n)])
    for target, d in st["ddover"]:
        render_dd(w, d, (target + ".") if target else "")


def render_proc_body(w: Writer, name: str, proc: Model, pend: bool = False) -> None:
    params = list(proc["params"].items())
    w.stmt(name, "PROC", [f"{s}={quote(w.rng, v)}" for s, v in params], [("param", id(proc), s) for s, _ in params])
    w.raw(f"//* PROCEDURE {name}")
    for st in proc["steps"]:
        render_step(w, st)
    if pend:
        w.stmt(w.rng.choice(["", "ENDP"]), "PEND", [])


def render_items(w: Writer, items: list[Model]) -> None:
    rng = w.rng
    for it in items:
        if it["t"] == "set":
            w.stmt(rng.choice(["", "SETS"]), "SET", [f"{s}={quote(rng, v)}" for s, v in it["pairs"]],
                   [("set", id(pair)) for pair in it["pairs"]])
        elif it["t"] == "include":
            w.stmt("", "INCLUDE", ["MEMBER=" + it["name"]], [("jinc", id(it))])
        elif it["t"] == "iproc":
            render_proc_body(w, it["name"], it["proc"], pend=True)
        elif it["t"] == "if":
            expr = it["expr"] if rng.random() < 0.5 else f"({it['expr']})"
            w.raw("//" + rng.choice(["", "CHK1"]).ljust(8) + " IF " + expr + " THEN")
            render_items(w, it["then"])
            if it["else"]:
                w.raw("//         ELSE")
                render_items(w, it["else"])
            w.raw("//         ENDIF")
        else:
            render_step(w, it)


def render_job(w: Writer, job: Model) -> None:
    rng = w.rng
    ops = [f"(ACCT{rng.randint(1, 9)})", "'" + rng.choice(["NIGHTLY RUN", "BATCH, DAILY", "OPS"]) + "'",
           "CLASS=A", "MSGCLASS=X"]
    w.stmt(job["jobname"], "JOB", ops, comment_ok=False)
    if job["jes2"]:
        w.raw("/*JOBPARM SYSAFF=*", "/*ROUTE PRINT LOCAL")
    w.raw(*COMMENT_CARDS[:job["notes"]])
    if job["jcllib"]:
        value = ",".join(job["jcllib"])
        single = len(job["jcllib"]) == 1 and rng.random() < 0.5
        w.stmt(rng.choice(["", "LIBS"]), "JCLLIB", ["ORDER=" + (value if single else f"({value})")])
    if rng.random() < 0.2:
        w.stmt("OUT1", "OUTPUT", ["CLASS=A", "DEST=LOCAL"])
    render_items(w, job["body"])
    if job["null_end"]:
        w.raw("//", *AFTER_NULL)


def render(estate: Model) -> tuple[dict[str, list[str]], Marks]:
    """({"LIB/MEMBER": records}, marks). Each member is rendered from its own seed, so an
    unchanged member is byte-identical after an edit elsewhere."""
    files: dict[str, list[str]] = {}
    marks: Marks = {}

    def writer(lib: str, name: str) -> Writer:
        return Writer(random.Random(f"{estate['seed']}|{lib}|{name}"), lib, name, marks)

    for key, proc in estate["procs"].items():
        lib, name = key.split("/")
        w = writer(lib, name)
        render_proc_body(w, name, proc)
        files[key] = w.lines
    for key, inc in estate["includes"].items():
        lib, name = key.split("/")
        w = writer(lib, name)
        w.raw(f"//* INCLUDE GROUP {name}")
        if inc.get("sets"):
            w.stmt("", "SET", [f"{s}={quote(w.rng, v)}" for s, v in inc["sets"]],
                   [("set", id(pair)) for pair in inc["sets"]])
        for d in inc.get("dds", []):
            render_dd(w, d)
        for n, inner in enumerate(inc.get("includes", [])):
            w.stmt("", "INCLUDE", ["MEMBER=" + inner], [("ginc", id(inc), n)])
        files[key] = w.lines
    for member, job in estate["jobs"].items():
        w = writer(JOBLIB, member)
        render_job(w, job)
        files[f"{JOBLIB}/{member}"] = (
            [f"{line.ljust(72)}{(n + 1) * 100:08d}" for n, line in enumerate(w.lines)] if job["seq"] else w.lines
        )
    for member, lines in PARMLIB_MEMBERS.items():
        files["SYS1.PARMLIB/" + member] = lines
    return files, marks


def manifest() -> Model:
    return {
        "libraries": {lib: {"role": role, "exported": SNAPSHOT_DATE} for lib, role in LIBRARIES.items()},
        "default_order": DEFAULT_ORDER,
        "system_symbols": list(SYSTEM_SYMS),
    }


def write_estate(files: dict[str, list[str]], root: Path) -> Path:
    """Write rendered members and the manifest under `root`; returns the manifest path."""
    shutil.rmtree(root, ignore_errors=True)
    for key, lines in files.items():
        path = root / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    path = root / "manifest.json"
    path.write_text(json.dumps(manifest(), indent=1) + "\n", encoding="utf-8")
    return path


def located_evidence(evidence: dict[tuple[str, tuple[Any, ...]], Supply],
                     marks: Marks) -> dict[tuple[str, tuple[Any, ...]], set[tuple[str, str, str, int]]]:
    """The oracle's evidence with each mark key replaced by (library, member, record)."""
    return {key: {(role, *marks[mark]) for role, mark in items} for key, items in evidence.items()}


# ---------------------------------------------------------------- seeded edits
EDITS = (
    "job DD dataset", "PROC default (indirect)", "INCLUDE DD dataset (indirect)", "JCLLIB order", "step added",
    "step removed", "PROC DD disposition (indirect)", "DD override added", "comment statements (no relation changes)",
    "in-stream data (no relation changes)", "SET value", "PROC program (indirect)", "PROC member deleted",
    "sequence columns (no relation changes)", "job name on the JOB statement", "EXEC symbol value",
    "INCLUDE SET value (indirect)", "nested PROC call symbol value (indirect)", "INCLUDE member deleted",
    "PROC DD added (indirect)",
)


def apply_edit(estate: Model, number: int) -> None:
    """Apply edit `number` (an index of EDITS) to the model in place; the choice of the member is
    seeded by the number."""
    rng = random.Random(1000 + number)
    jobs, procs, incs = estate["jobs"], estate["procs"], estate["includes"]
    names = sorted(jobs)
    prod = sorted(k for k in procs if k.startswith("PROD."))

    def tops(job: Model) -> list[Model]:
        return list(flat_steps(job["body"]))

    def job_with(wanted: Any) -> Model:
        return jobs[rng.choice([j for j in names if wanted(jobs[j])])]

    def literal_items(job: Model) -> list[Model]:
        return [it for s in tops(job) if s["pgm"] for d in s["dds"] if d["kind"] == "ds" for it in d["items"]
                if it["dsn"] and "&" not in it["dsn"] and not it["dsn"].startswith("*")]

    if number == 0:
        rng.choice(literal_items(job_with(literal_items)))["dsn"] = "PROD.EDIT.D1"
    elif number == 1:
        procs[rng.choice(prod)]["params"]["HLQ"] = "EDITHLQ"
    elif number == 2:
        incs["PROD.INCLLIB/STDLIB"]["dds"][0]["items"][0]["dsn"] = "PROD.EDIT.LOADLIB"
    elif number == 3:
        job_with(lambda x: not x["jcllib"] and any(s["proc"] for s in tops(x)))["jcllib"] = ["TEST.PROCLIB"]
    elif number == 4:
        added = step("EDIT010", pgm="EDITPGM", dds=[dd("EDITDD", items=[ds("PROD.EDIT.NEW", "SHR")])])
        jobs[rng.choice(names)]["body"].append(added)
    elif number == 5:
        job_with(lambda x: x["body"][-1]["t"] == "step")["body"].pop()
    elif number == 6:
        rng.choice([it for k in prod for s in procs[k]["steps"] for d in s["dds"] for it in d["items"]
                    if it["disp"] == "SHR"])["disp"] = "OLD"
    elif number == 7:
        job = job_with(lambda x: any(s["proc"] and not s["ddover"] for s in tops(x)))
        target = next(s for s in tops(job) if s["proc"] and not s["ddover"])
        target["ddover"].append(["PS10", dd("INPUT1", items=[ds("PROD.EDIT.OVR", "SHR")])])
    elif number == 8:
        job = jobs[rng.choice(names)]
        job["notes"] = (job["notes"] + 1) % 4
    elif number == 9:
        data = rng.choice([d for j in names for s in tops(jobs[j]) for d in s["dds"]
                           if d["kind"] == "instream" and d["name"] != "SYSTSIN"])
        data["lines"] = [*data["lines"][:1], " DSN=FAKE.EDIT.CARD,DISP=SHR", *data["lines"][1:]]
    elif number == 10:
        job = job_with(lambda x: any(it["t"] == "set" for it in x["body"]))
        next(it for it in job["body"] if it["t"] == "set")["pairs"][0][1] = "EDITV"
    elif number == 11:
        next(s for s in procs[rng.choice(prod)]["steps"] if s["pgm"])["pgm"] = "EDITPGM2"
    elif number == 12:
        called = {"PROD.PROCLIB/" + s["proc"] for j in names for s in tops(jobs[j]) if s["proc"]}
        del procs[rng.choice(sorted(called & set(prod)))]
    elif number == 13:
        job = jobs[rng.choice(names)]
        job["seq"] = not job["seq"]
    elif number == 14:
        jobs[rng.choice(names)]["jobname"] = "EDITJOB1"
    elif number == 15:
        job = job_with(lambda x: any(s["proc"] for s in tops(x)))
        next(s for s in tops(job) if s["proc"])["over"]["ENV"] = "M"
    elif number == 16:
        incs["PROD.INCLLIB/STDSYMS"]["sets"][0][1] = "EDITP"
    elif number == 17:
        outer = procs[rng.choice([k for k in prod if any(s["proc"] for s in procs[k]["steps"])])]
        next(s for s in outer["steps"] if s["proc"])["over"] = {"ENV": "Z"}
    elif number == 18:
        del incs["PROD.INCLLIB/COMMDD"]
    elif number == 19:
        target = next(s for s in procs[rng.choice(prod)]["steps"] if s["pgm"])
        target["dds"].append(dd("EDITADD", items=[ds("&HLQ..EDIT.ADDED", "MOD")]))
    else:
        raise ValueError(number)


def write_libraries(root: Path, members: dict[str, str], *, roles: dict[str, str] | None = None,
                    order: tuple[str, ...] = (), symbols: tuple[str, ...] = (),
                    dates: dict[str, str] | None = None) -> Path:
    """Write hand-written members ({"LIB/MEMBER": text}) and a manifest; returns the manifest path.
    A library is "jobs" when its name ends in JCLLIB and "procs" otherwise, unless `roles` says."""
    libraries = {key.split("/")[0] for key in members} | set(roles or {})
    described = {}
    for library in sorted(libraries):
        role = (roles or {}).get(library, "jobs" if library.endswith("JCLLIB") else "procs")
        described[library] = {"role": role, "exported": (dates or {}).get(library, SNAPSHOT_DATE)}
        (root / library).mkdir(parents=True, exist_ok=True)
    for key, text in members.items():
        (root / key).write_text(text if text.endswith("\n") else text + "\n", encoding="utf-8")
    path = root / "manifest.json"
    path.write_text(json.dumps({"libraries": described, "default_order": list(order),
                                "system_symbols": list(symbols)}, indent=1) + "\n", encoding="utf-8")
    return path
