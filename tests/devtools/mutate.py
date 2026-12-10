"""Run one named textual mutation, or the catalogued hazards, against named tests.

A reviewer names one wrong edit and the tests that should notice it. The tool makes two copies
of the committed tree (or, with --worktree, of the tracked files as they are) outside the
repository and applies the edit to one copy only, right after it is made. Each named test then
runs four times at one path: the unchanged copy, the edited copy, the edited copy, the unchanged
copy, each moved into that path in turn. Each run is judged with the catalogue runner's own rules
(scripts/check_hazard_sensitivity.py, imported, never edited). The working tree is never written.

    python -m tests.devtools.mutate --target src/pkg/mod.py --before 'a' --after 'b'
        --test tests/test_mod.py::test_x [--assertion 'assert ...'] --out /new/dir
    python -m tests.devtools.mutate --hazard scope-losing-fallback --out /new/dir
    python -m tests.devtools.mutate --all-hazards --out /new/dir

Tests run through the host's memory and slot guard (~/.local/bin/mfr-pytest) when it exists,
otherwise as plain 'python -m pytest' with the copy's src on PYTHONPATH (the gap). The guard
unsets ALLOW_HASH_MODE, so a baseline that needs it is reported as an environment failure,
never forced. Exit 0: every mutation killed by every named test; 1: anything else; 2: could
not run (a refused node id or assertion, an interruption, a changed working tree).
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import scripts.check_hazard_sensitivity as catalogue_runner
from scripts.check_hazard_sensitivity import (
    HazardError,
    apply_mutation,
    assess,
    changed_sources,
    clean_group,
    file_hash,
    source_state,
    subreaper,
)

NOT_THE_GATE = "ad hoc mutation check on the dev host: not the catalogue gate"
REPO = Path(__file__).resolve().parents[2]
CATALOGUE = "tests/hazards/critical.json"
GUARD = Path.home() / ".local/bin/mfr-pytest"
GUARD_MEMORY_MB = "2000"
PINNED_TOOLS = ("task", "helm")
# Variables the catalogue runner sets for its tests and this tool does not (see the module doc).
RUNNER_ONLY_VARIABLES = ("ALLOW_HASH_MODE", "AIRGAP_TASK_ARCHIVE")
# Baseline, mutant, mutant, baseline: a test that alternates or drifts cannot pass as a kill.
SEQUENCE = ("baseline", "mutant", "mutant", "baseline")
RUN_BASIS = "4 runs: " + ", ".join(SEQUENCE)
UNNAMED = "(any assert in the test function; no assertion named)"
SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
LIMIT = ("killed means: both unchanged runs passed and both edited runs failed on the assertion, in "
         "the fixed order baseline, mutant, mutant, baseline. A test that fails at random, "
         "independently of the edit, reads killed by chance at most 1 time in 16 (it must pass twice "
         "and fail twice in that order). A test whose failures come in runs of two or more consecutive "
         "executions can read killed every time. So killed is evidence only for a stable test; the "
         "flake census is where stability is established.")


class CannotRun(RuntimeError):
    """The check could not be run at all (exit 2), as opposed to a mutation not killed."""


class Interrupted(BaseException):
    """SIGINT, SIGTERM or SIGHUP: unwind, end the test's process group, remove the copies."""


class _AnyAssertion(str):
    """Stands in for an unnamed assertion: equal to any non-empty assertion line.

    The catalogue runner's assess() compares the failing line with == and Python tries this
    subclass's __eq__ first; its other kill rules (one failure, in the named test function, an
    AssertionError at its last frame) still apply unchanged. A committed case kills without
    --assertion, so a change to that comparison shows.
    """

    def __eq__(self, other: object) -> bool:
        return isinstance(other, str) and bool(other.strip())

    __hash__ = str.__hash__


def _on_signal(signum: int, _frame: object) -> None:
    for number in SIGNALS:  # a second signal must not break the cleanup of the first
        signal.signal(number, signal.SIG_IGN)
    raise Interrupted(signal.Signals(signum).name)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout


def tree_status(repo: Path) -> str:
    """The working tree's status, untracked files included: the tool must leave it unchanged."""
    return _git(repo, "status", "--porcelain", "--untracked-files=all")


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def build_source(repo: Path, archive: Path, *, worktree: bool) -> dict:
    """Write the tree to test as a tar: HEAD by git archive, or the tracked files as they are."""
    head = _git(repo, "rev-parse", "HEAD").strip()
    if not worktree:
        _git(repo, "archive", "--format=tar", "-o", str(archive), head)
        return {"head": head, "source": "HEAD (committed tree only)"}
    # Tracked paths only, each in its working-tree version; untracked files are never copied.
    names = sorted({name for name in _git(repo, "ls-files", "-z", "--cached").split("\0") if name})
    with tarfile.open(archive, "w") as tar:
        for name in names:
            if (repo / name).is_symlink() or (repo / name).is_file():
                tar.add(repo / name, arcname=name, recursive=False)
    changed = _git(repo, "status", "--porcelain", "--untracked-files=no").splitlines()
    return {"head": head, "source": "tracked files as they are in the working tree "
                                    "(uncommitted modifications included, untracked files not)",
            "modified_tracked_paths": len(changed)}


def tools_directory(repo: Path) -> Path | None:
    """The main checkout's .tools (where the pinned Task and Helm live), else this checkout's."""
    common = Path(_git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").strip())
    for candidate in (common.parent / ".tools", repo / ".tools"):
        if candidate.is_dir():
            return candidate.resolve()
    return None


def make_copy(archive: Path, copy: Path, tools: Path | None) -> list[str]:
    """Extract the source into a new directory; link .tools; return the pinned tools missing."""
    copy.mkdir(parents=True)
    with tarfile.open(archive) as source:
        source.extractall(copy, filter="data")
    if tools is not None and not (copy / ".tools").exists():
        (copy / ".tools").symlink_to(tools, target_is_directory=True)
    return [name for name in PINNED_TOOLS if not (copy / ".tools/bin" / name).is_file()]


def node_problem(copy: Path, node: str, assertion: str | None) -> str | None:
    """Why a node id cannot be judged by the catalogue runner's rules, before anything runs."""
    path, separator, name = node.partition("::")
    if not separator or not name:
        return "name one test function as path::name"
    if "::" in name:
        return "a test method inside a class is not supported (the catalogue runner's verdict " \
               "matches module-level test functions only)"
    try:
        text = (copy / path).read_text()
        body = ast.parse(text).body
    except (OSError, SyntaxError, ValueError):
        return f"the test file {path} cannot be read"
    function = name.split("[")[0]
    found = [item for item in body if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
             and item.name == function]
    if not found:
        return f"no module-level test function {function} in {path}"
    if assertion is None:
        return None
    # The line assess() compares: equal to the assertion, or the assertion followed by a message.
    lines = (ast.get_source_segment(text, found[-1]) or "").splitlines()
    count = sum(line.strip() == assertion or line.strip().startswith(assertion + ",") for line in lines)
    if count == 0:
        return "assertion text is not in the test"
    if count > 1:
        return "assertion text is not unique in the test"
    return None


def pytest_command(copy: Path, node: str, xml: Path, runner: str) -> list[str]:
    selection = ["-o", "addopts=", "-m", "not integration", node, "-q", "-rs", "--capture=tee-sys",
                 "--tb=short", f"--junitxml={xml}", "-p", "no:cacheprovider"]
    if runner == "guard":
        return [str(GUARD), "-m", GUARD_MEMORY_MB, str(copy), *selection]
    return [sys.executable, "-m", "pytest", *selection]


def run_one(run: Path, node: str, runner: str, timeout: float) -> dict:
    """Run one node id in run/tree, in its own session; return exit code, timing, drift.

    Every path and variable the test can see is the same for all four runs: run/tree, run/tmp
    (TMPDIR and pytest's base temp), run/cache, run/bytecode, run/result.xml and run/output.log.
    The tool moves each side's copy and bytecode in before a run and moves them, the log and the
    result out afterwards, so which side ran is recorded only in report.json.
    """
    copy = run / "tree"
    env = dict(os.environ)
    for name in ("PYTEST_ADDOPTS", "ALLOW_HASH_MODE"):
        env.pop(name, None)
    env.update(PYTHONUNBUFFERED="1", ORT_DISABLE_TELEMETRY="1")
    if runner == "plain":
        env["PYTHONPATH"] = str(copy / "src")
        env["PATH"] = str(copy / ".tools/bin") + os.pathsep + env.get("PATH", "")
    env.update(TMPDIR=str(run / "tmp"), XDG_CACHE_HOME=str(run / "cache"),
               PYTHONPYCACHEPREFIX=str(run / "bytecode"), PYTEST_DEBUG_TEMPROOT=str(run / "tmp"))
    xml = run / "result.xml"
    before = source_state(copy)
    start = time.monotonic()
    timed_out = False
    previous = subreaper(1)
    try:
        with (run / "output.log").open("w") as log:
            process = subprocess.Popen(pytest_command(copy, node, xml, runner), cwd=copy, env=env,
                                       stdin=subprocess.DEVNULL, stdout=log,
                                       stderr=subprocess.STDOUT, start_new_session=True)
            try:
                process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
            finally:  # also on an interruption: no test process outlives the tool
                leaked, drained = clean_group(process)
    finally:
        subreaper(previous)
    if not drained:
        raise CannotRun("an owned test process group could not be drained; copies kept")
    return {"exit_code": process.returncode, "seconds": round(time.monotonic() - start, 3),
            "timed_out": timed_out, "left_processes": leaked,
            "source_drift": changed_sources(copy, before)}


def run_in_turn(place: Path, side: str, node: str, name: str, runner: str, timeout: float) -> dict:
    """Move one side's copy (never edited after it was made) and its bytecode into place/run,
    run once, then move them back and file the log and result under store/logs/<name>.

    Bytecode stays per side because both sides run at one path: a shared directory could serve
    one side's bytecode to the other, while within a side the sources there never change.
    """
    run, store = place / "run", place / "store"
    moved: list[tuple[Path, Path]] = []
    try:
        for source, target in ((store / side, run / "tree"), (store / f"bytecode-{side}", run / "bytecode")):
            source.rename(target)
            moved.append((source, target))
        for fresh in ("tmp", "cache"):
            (run / fresh).mkdir()
        result = run_one(run, node, runner, timeout)
    finally:
        for source, target in reversed(moved):
            target.rename(source)
        for fresh in ("tmp", "cache"):
            shutil.rmtree(run / fresh, ignore_errors=True)
        for produced, suffix in (("output.log", ".log"), ("result.xml", ".xml")):
            if (run / produced).exists():
                (run / produced).rename(store / "logs" / (name + suffix))
    return {**result, "xml": store / "logs" / (name + ".xml"), "log": store / "logs" / (name + ".log")}


def _log_text(run: dict) -> str:
    try:
        return run["log"].read_text(errors="replace")
    except OSError:
        return ""


def _process_reason(run: dict) -> str | None:
    """A reason from how the process ended, before any result file is read."""
    code = run["exit_code"]
    if run["timed_out"]:
        return "timeout"
    if run["left_processes"]:
        return "the test left descendant processes"
    if run["source_drift"]:
        return "the test changed the copy's source"
    # A node id whose module, or a conftest, fails to import ends with exit 4, not 2.
    if code in (2, 4) and any(sign in _log_text(run) for sign in
                              ("ERROR collecting", "ImportError while loading conftest")):
        return "collection error"
    if code == 2:
        return "collection error"
    if code == 3:
        return "pytest internal error"
    if code == 4 and "ERROR: not found" in _log_text(run):
        return "zero tests ran: the node id was not found"
    if code in (4, 5):
        return "zero tests ran"
    if code is None or code < 0 or code > 5:
        return f"the run ended abnormally (exit {code}; a signal or the memory cap)"
    return None


def _baseline_reason(run: dict, cause: str, missing_tools: list[str]) -> str:
    """Why an unchanged copy did not pass: environment, a missing tool, or the test itself."""
    text = _log_text(run)
    variables = [name for name in RUNNER_ONLY_VARIABLES if name in text]
    if variables:
        return "environment: the baseline needs " + ", ".join(variables)
    named = [tool for tool in missing_tools
             if f".tools/bin/{tool}" in text or f"{tool} is required" in text]
    if named:
        return "tool missing: " + ", ".join(f"{tool} (no .tools/bin/{tool} in the copy)" for tool in named)
    return "baseline did not pass: " + cause


def judge(run: dict, spec: dict, *, baseline: bool, missing_tools: list[str]) -> dict:
    """One run's status under the catalogue runner's rules, with a reason when it is no kill."""
    reason = _process_reason(run)
    if reason is None:
        verdict = assess(run["xml"], run["exit_code"], spec, baseline=baseline)
        status = verdict["status"]
    else:
        verdict, status = {"cause": reason}, "invalid"
    if baseline:
        if status == "baseline_pass":
            return {"status": "pass"}
        if reason in ("collection error", "timeout") or reason and reason.startswith("zero tests ran"):
            return {"status": "not a kill", "reason": "baseline " + reason}
        return {"status": "not a kill",
                "reason": _baseline_reason(run, verdict.get("cause", status), missing_tools)}
    if status == "killed_by_behavior":
        return {"status": "killed", "message_sha256": _digest(verdict.get("failure_message", ""))}
    if status == "survived":
        return {"status": "survived"}
    return {"status": "not a kill", "reason": verdict.get("cause", status)}


def four_run_verdict(runs: list[dict]) -> tuple[str, str | None]:
    """Killed only when both baselines pass and both mutant runs fail on the named assertion."""
    if runs[0]["status"] != "pass" or len(runs) < len(SEQUENCE):
        return "not a kill", runs[-1].get("reason")
    first, second = runs[1], runs[2]
    if runs[3]["status"] == "pass" and (first["status"], first.get("reason")) == \
            (second["status"], second.get("reason")):
        return first["status"], first.get("reason")
    outcomes = ", ".join(f"{run['side']} {run['status']}" for run in runs)
    return "not a kill", f"unstable ({outcomes})"


def _summarise_run(run: dict, out: Path) -> dict:
    return {"exit_code": run["exit_code"], "seconds": run["seconds"],
            "log": str(run["log"].relative_to(out))}


def check_mutation(mutation: dict, archive: Path, out: Path, tools: Path | None, runner: str,
                   timeout: float, keep: bool) -> dict:
    """Four runs for each named test at one path; one overall verdict."""
    started = time.monotonic()
    place = out / mutation["id"]
    result = {"id": mutation["id"], "target": mutation["target"],
              "occurrences": mutation["occurrences"],
              "before_sha256": _digest(mutation["before"]), "after_sha256": _digest(mutation["after"]),
              "assertion_named": mutation["assertion"] is not None, "run_basis": RUN_BASIS,
              "tests": []}
    store = place / "store"
    missing = make_copy(archive, store / "baseline", tools)
    make_copy(archive, store / "mutant", tools)
    for directory in ("bytecode-baseline", "bytecode-mutant", "logs"):
        (store / directory).mkdir()
    (place / "run").mkdir()
    result["tools_missing"] = missing
    try:
        problems = [problem for node in mutation["tests"]
                    if (problem := node_problem(store / "baseline", node, mutation["assertion"]))]
        if problems:
            result.update(verdict="refused", reason=problems[0])
            return result
        try:
            apply_mutation(store / "mutant", mutation)
        except HazardError as exc:
            result.update(verdict="not a kill", reason=f"did not apply ({exc})")
            return result
        except SyntaxError:
            result.update(verdict="not a kill", reason="collection error (the edit does not compile)")
            return result
        except OSError as exc:
            result.update(verdict="not a kill", reason=f"did not apply ({type(exc).__name__})")
            return result
        for index, node in enumerate(mutation["tests"]):
            spec = {"test": node, "assertion": mutation["assertion"] or _AnyAssertion("")}
            runs: list[dict] = []
            for step, side in enumerate(SEQUENCE, 1):
                run = run_in_turn(place, side, node, f"{index}-{step}-{side}", runner, timeout)
                runs.append({"side": side, **_summarise_run(run, out),
                             **judge(run, spec, baseline=side == "baseline", missing_tools=missing)})
                if runs[0]["status"] != "pass" or runs[-1].get("reason") == "timeout":
                    break  # an unchanged copy that fails, or a timeout, ends this test's runs
            verdict, reason = four_run_verdict(runs)
            result["tests"].append({"test": node, "runs": runs, "verdict": verdict, "reason": reason})
        verdicts = [entry["verdict"] for entry in result["tests"]]
        if all(v == "killed" for v in verdicts):
            result.update(verdict="killed", reason=None)
        elif "killed" in verdicts:
            result.update(verdict="killed by some named tests", reason=None)
        elif all(v == "survived" for v in verdicts):
            result.update(verdict="survived", reason=None)
        else:
            result.update(verdict="not a kill", reason=next(
                e["reason"] for e in result["tests"] if e["verdict"] != "survived"))
        return result
    except CannotRun:
        keep = True  # an undrained process group may still be writing: keep its copies
        raise
    finally:
        result["seconds"] = round(time.monotonic() - started, 3)
        if not keep:
            shutil.rmtree(place / "run", ignore_errors=True)
            for directory in ("baseline", "mutant", "bytecode-baseline", "bytecode-mutant"):
                shutil.rmtree(store / directory, ignore_errors=True)


def load_hazards(repo: Path, selected: list[str] | None) -> tuple[list[dict], str]:
    path = repo / CATALOGUE
    catalogue = json.loads(path.read_text())
    hazards = catalogue.get("hazards") or []
    known = [h["id"] for h in hazards]
    if selected and set(selected) - set(known):
        raise CannotRun("unknown hazard id: " + ", ".join(sorted(set(selected) - set(known))))
    chosen = [h for h in hazards if not selected or h["id"] in selected]
    return ([{"id": h["id"], "target": h["target"], "before": h["before"], "after": h["after"],
              "occurrences": h["occurrences"], "tests": [h["test"]], "assertion": h["assertion"]}
             for h in chosen], file_hash(path))


def _line(result: dict) -> str:
    basis = f"{RUN_BASIS}; " if result["tests"] else ""
    tail = f" ({basis}{result.get('seconds', 0):.1f} s)"
    if result["verdict"] == "killed":
        detail = "on the named assertion" if result["assertion_named"] else UNNAMED
        killers = ", ".join(e["test"] for e in result["tests"])
        return f"{result['id']}: killed {detail} by {killers}{tail}"
    if len(result["tests"]) > 1:
        labels = "; ".join(f"{e['test']}: {e['verdict']}" + (f": {e['reason']}" if e["reason"] else "")
                           for e in result["tests"])
        return f"{result['id']}: {result['verdict']}: {labels}{tail}"
    reason = f": {result['reason']}" if result["reason"] else ""
    return f"{result['id']}: {result['verdict']}{reason}{tail}"


def parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m tests.devtools.mutate",
                                     description=__doc__.split("\n\n")[0], epilog=LIMIT)
    parser.add_argument("--repo", type=Path, default=REPO, help="the checkout to copy (default: this one)")
    parser.add_argument("--out", type=Path, required=True, help="a new directory outside the repository")
    parser.add_argument("--target")
    parser.add_argument("--before")
    parser.add_argument("--after")
    parser.add_argument("--occurrences", type=int, default=1)
    parser.add_argument("--test", action="append", default=[],
                        help="a module-level test function's node id; repeatable; each must kill")
    parser.add_argument("--assertion", help="the assertion line that must fail, once in the test "
                                            "(default: any assert in the test function)")
    parser.add_argument("--id", default="adhoc", help="a name for the ad hoc mutation in the report")
    parser.add_argument("--hazard", action="append", help="a catalogue id; repeatable")
    parser.add_argument("--all-hazards", action="store_true")
    parser.add_argument("--worktree", action="store_true",
                        help="copy the tracked files as they are in the working tree (uncommitted "
                             "modifications included); untracked files are never copied, whatever "
                             ".gitignore says")
    parser.add_argument("--runner", choices=("auto", "guard", "plain"), default="auto",
                        help="guard: ~/.local/bin/mfr-pytest; plain: python -m pytest (auto: guard if present)")
    parser.add_argument("--timeout", type=float, default=600.0,
                        help="seconds per pytest run, guard queueing included (a timeout is never a kill)")
    parser.add_argument("--keep", action="store_true",
                        help="keep the baseline and mutant copies and the source archive")
    return parser.parse_args(argv)


def plan(args: argparse.Namespace, repo: Path) -> tuple[list[dict], dict]:
    adhoc = any(v is not None for v in (args.target, args.before, args.after)) or args.test
    catalogued = bool(args.hazard) or args.all_hazards
    if adhoc == catalogued:
        raise CannotRun("name either one edit (--target/--before/--after/--test) or --hazard/--all-hazards")
    if catalogued:
        mutations, digest = load_hazards(repo, None if args.all_hazards else args.hazard)
        return mutations, {"catalogue_sha256": digest, "complete_catalogue": args.all_hazards}
    if None in (args.target, args.before, args.after) or not args.test:
        raise CannotRun("an ad hoc edit needs --target, --before, --after and at least one --test")
    if not args.id.replace("-", "").isalnum():
        raise CannotRun("--id takes letters, digits and hyphens")
    return [{"id": args.id, "target": args.target, "before": args.before, "after": args.after,
             "occurrences": args.occurrences, "tests": args.test, "assertion": args.assertion}], {}


def _write(out: Path, report: dict) -> None:
    (out / "report.json").write_text(json.dumps(report, indent=2, default=str) + "\n")


def run(args: argparse.Namespace, state: dict) -> int:
    repo = Path(_git(args.repo, "rev-parse", "--show-toplevel").strip()).resolve()
    out = args.out.absolute()
    if out.resolve().is_relative_to(repo):
        raise CannotRun("--out must be outside the repository")
    if out.exists():
        raise CannotRun("--out must name a new directory")
    mutations, extra = plan(args, repo)
    runner = args.runner if args.runner != "auto" else ("guard" if GUARD.is_file() else "plain")
    status = tree_status(repo)
    out.mkdir(parents=True)
    state["out"], state["archive"] = out, out / "source.tar"
    report = {"schema_version": 1, "note": NOT_THE_GATE, "runner": runner, "run_basis": RUN_BASIS,
              "catalogue_runner_sha256": file_hash(Path(catalogue_runner.__file__)),
              "variables_not_set": list(RUNNER_ONLY_VARIABLES), **extra, "results": []}
    state["report"] = report
    report.update(build_source(repo, state["archive"], worktree=args.worktree))
    print(f"source: {report['source']} at {report['head'][:12]}; runner: {runner}", flush=True)
    tools = tools_directory(repo)
    report["tools"] = str(tools) if tools else None
    started = time.monotonic()
    for mutation in mutations:
        result = check_mutation(mutation, state["archive"], out, tools, runner, args.timeout, args.keep)
        report["results"].append(result)
        print(_line(result), flush=True)
        _write(out, report)
    if not args.keep:
        state["archive"].unlink()
    report["seconds"] = round(time.monotonic() - started, 3)
    report["working_tree_unchanged"] = tree_status(repo) == status
    verdicts = [r["verdict"] for r in report["results"]]
    report["killed_by_every_named_test"] = verdicts.count("killed")
    report["killed_by_some_named_tests"] = verdicts.count("killed by some named tests")
    _write(out, report)
    if not report["working_tree_unchanged"]:
        raise CannotRun("the working tree changed during the check")
    print(f"{report['killed_by_every_named_test']} of {len(verdicts)} mutations killed by every named "
          f"test; {report['killed_by_some_named_tests']} killed by some; report: {out / 'report.json'}")
    if "refused" in verdicts:
        return 2
    return 0 if report["killed_by_every_named_test"] == len(verdicts) else 1


def main(argv: list[str] | None = None) -> int:
    args = parse(argv)
    print(NOT_THE_GATE, flush=True)
    state: dict = {}
    previous = {number: signal.signal(number, _on_signal) for number in SIGNALS}
    try:
        return run(args, state)
    except (Interrupted, KeyboardInterrupt) as exc:
        name = str(exc) or "SIGINT"
        if not args.keep and state.get("archive"):
            state["archive"].unlink(missing_ok=True)
        if state.get("report") is not None:
            state["report"]["interrupted"] = name
            _write(state["out"], state["report"])
        kept = "copies kept" if args.keep else "copies removed"
        print(f"mutate: interrupted by {name}; test processes ended, {kept}", file=sys.stderr)
        return 2
    except (CannotRun, subprocess.CalledProcessError, OSError, ValueError, KeyError) as exc:
        detail = exc if isinstance(exc, CannotRun) else type(exc).__name__
        print(f"mutate: could not run: {detail}", file=sys.stderr)
        return 2
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


if __name__ == "__main__":
    raise SystemExit(main())
