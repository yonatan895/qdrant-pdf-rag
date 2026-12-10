"""Run one named textual mutation, or the catalogued hazards, against named tests.

A reviewer names one wrong edit and the tests that should notice it; the tool copies the
committed tree (or, with --worktree, the tree as it is) outside the repository twice, applies
the edit to one copy only, runs each named test on the unchanged copy and then on the mutant,
and judges the pair with the catalogue runner's own rules (scripts/check_hazard_sensitivity.py,
imported, never edited). The working tree is never written.

    python -m tests.devtools.mutate --target src/pkg/mod.py --before 'a' --after 'b'
        --test tests/test_mod.py::test_x [--assertion 'assert ...'] --out /new/dir
    python -m tests.devtools.mutate --hazard scope-losing-fallback --out /new/dir
    python -m tests.devtools.mutate --all-hazards --out /new/dir

Tests run through the host's memory and slot guard (~/.local/bin/mfr-pytest) when it exists,
otherwise as plain `python -m pytest` with the copy's src on PYTHONPATH (the gap). The guard
unsets ALLOW_HASH_MODE, so a baseline that needs it is reported as an environment failure,
never forced. Exit 0: every mutation killed; 1: any survived or not a kill; 2: could not run.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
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
SOURCE_EXCLUDED = (".tools",)


class CannotRun(RuntimeError):
    """The check could not be run at all (exit 2), as opposed to a mutation not killed."""


class _AnyAssertion(str):
    """Stands in for an unnamed assertion: equal to any non-empty assertion line.

    The catalogue runner's other kill rules (one failure, in the named test function, an
    AssertionError at its last frame) still apply unchanged.
    """

    def __eq__(self, other: object) -> bool:
        return isinstance(other, str) and bool(other.strip())

    __hash__ = str.__hash__


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout


def tree_status(repo: Path) -> str:
    """The working tree's status, untracked files included: the tool must leave it unchanged."""
    return _git(repo, "status", "--porcelain", "--untracked-files=all")


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def build_source(repo: Path, archive: Path, *, worktree: bool) -> dict:
    """Write the tree to test as a tar: HEAD by git archive, or every file as it is now."""
    head = _git(repo, "rev-parse", "HEAD").strip()
    if not worktree:
        _git(repo, "archive", "--format=tar", "-o", str(archive), head)
        return {"head": head, "source": "HEAD (committed tree only)"}
    names = _git(repo, "ls-files", "-z", "--cached", "--others", "--exclude-standard").split("\0")
    kept = sorted({name for name in names if name and name.split("/")[0] not in SOURCE_EXCLUDED
                   and ((repo / name).is_file() or (repo / name).is_symlink())})
    with tarfile.open(archive, "w") as tar:
        for name in kept:
            tar.add(repo / name, arcname=name, recursive=False)
    changed = len([line for line in tree_status(repo).splitlines() if line])
    return {"head": head, "source": "working tree as it is (uncommitted changes included)",
            "uncommitted_paths": changed}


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


def pytest_command(copy: Path, node: str, xml: Path, runner: str) -> list[str]:
    selection = ["-o", "addopts=", "-m", "not integration", node, "-q", "--capture=tee-sys",
                 "--tb=short", f"--junitxml={xml}", "-p", "no:cacheprovider"]
    if runner == "guard":
        return [str(GUARD), "-m", GUARD_MEMORY_MB, str(copy), *selection]
    return [sys.executable, "-m", "pytest", *selection]


def run_one(copy: Path, node: str, stem: Path, runner: str, timeout: float) -> dict:
    """Run one node id in one copy, in its own session; return exit code, timing, drift."""
    env = dict(os.environ)
    for name in ("PYTEST_ADDOPTS", "ALLOW_HASH_MODE"):
        env.pop(name, None)
    env.update(PYTHONUNBUFFERED="1", ORT_DISABLE_TELEMETRY="1")
    if runner == "plain":
        env["PYTHONPATH"] = str(copy / "src")
        env["PATH"] = str(copy / ".tools/bin") + os.pathsep + env.get("PATH", "")
    private = stem.with_name(stem.name + "-env")
    for key, directory in (("TMPDIR", "tmp"), ("XDG_CACHE_HOME", "cache"),
                           ("PYTHONPYCACHEPREFIX", "bytecode")):
        (private / directory).mkdir(parents=True)
        env[key] = str(private / directory)
    env["PYTEST_DEBUG_TEMPROOT"] = env["TMPDIR"]
    xml = stem.with_suffix(".xml")
    before = source_state(copy)
    start = time.monotonic()
    timed_out = False
    previous = subreaper(1)
    try:
        with stem.with_suffix(".log").open("w") as log:
            process = subprocess.Popen(pytest_command(copy, node, xml, runner), cwd=copy, env=env,
                                       stdin=subprocess.DEVNULL, stdout=log,
                                       stderr=subprocess.STDOUT, start_new_session=True)
            try:
                process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
            finally:
                leaked, drained = clean_group(process)
    finally:
        subreaper(previous)
    if not drained:
        raise CannotRun("an owned test process group could not be drained; copies kept")
    shutil.rmtree(private)
    return {"exit_code": process.returncode, "seconds": round(time.monotonic() - start, 3),
            "timed_out": timed_out, "left_processes": leaked,
            "source_drift": changed_sources(copy, before), "xml": xml,
            "log": stem.with_suffix(".log")}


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
    named = [tool for tool in missing_tools if tool in text]
    if named or (missing_tools and "skipped" in cause):
        return "tool missing: " + ", ".join(named or missing_tools)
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


def _summarise_run(run: dict, out: Path) -> dict:
    return {"exit_code": run["exit_code"], "seconds": run["seconds"],
            "log": str(run["log"].relative_to(out))}


def check_mutation(mutation: dict, archive: Path, out: Path, tools: Path | None, runner: str,
                   timeout: float, keep: bool) -> dict:
    """Baseline and mutant for each named test; one overall verdict."""
    started = time.monotonic()
    place = out / mutation["id"]
    result = {"id": mutation["id"], "target": mutation["target"],
              "occurrences": mutation["occurrences"],
              "before_sha256": _digest(mutation["before"]), "after_sha256": _digest(mutation["after"]),
              "assertion_named": mutation["assertion"] is not None, "tests": []}
    baseline_copy, mutant_copy = place / "baseline", place / "mutant"
    missing = make_copy(archive, baseline_copy, tools)
    make_copy(archive, mutant_copy, tools)
    result["tools_missing"] = missing
    try:
        try:
            apply_mutation(mutant_copy, mutation)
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
            entry: dict = {"test": node}
            run = run_one(baseline_copy, node, place / f"baseline-{index}", runner, timeout)
            entry["baseline"] = {**_summarise_run(run, out),
                                 **judge(run, spec, baseline=True, missing_tools=missing)}
            if entry["baseline"]["status"] == "pass":
                run = run_one(mutant_copy, node, place / f"mutant-{index}", runner, timeout)
                entry["mutant"] = {**_summarise_run(run, out),
                                   **judge(run, spec, baseline=False, missing_tools=missing)}
                outcome = entry["mutant"]
            else:
                outcome = entry["baseline"]
            entry["verdict"], entry["reason"] = outcome["status"], outcome.get("reason")
            result["tests"].append(entry)
        verdicts = [entry["verdict"] for entry in result["tests"]]
        if "killed" in verdicts:
            result["verdict"], result["reason"] = "killed", None
        elif verdicts and all(v == "survived" for v in verdicts):
            result["verdict"], result["reason"] = "survived", None
        else:
            first = next(e for e in result["tests"] if e["verdict"] != "survived")
            result["verdict"], result["reason"] = "not a kill", first["reason"]
        return result
    finally:
        result["seconds"] = round(time.monotonic() - started, 3)
        # A run that raised (an undrained process group) keeps its copies for inspection.
        if not keep and "verdict" in result:
            for copy in (baseline_copy, mutant_copy):
                shutil.rmtree(copy, ignore_errors=True)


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
    seconds = f"{result.get('seconds', 0):.1f} s"
    if result["verdict"] == "killed":
        killers = [e["test"] for e in result["tests"] if e["verdict"] == "killed"]
        others = [f"{e['test']}: {e['verdict']}" + (f" ({e['reason']})" if e["reason"] else "")
                  for e in result["tests"] if e["verdict"] != "killed"]
        detail = "on the named assertion" if result["assertion_named"] else "on an assertion"
        also = f"; not killed by {'; '.join(others)}" if others else ""
        return f"{result['id']}: killed {detail} by {', '.join(killers)}{also} ({seconds})"
    if result["verdict"] == "survived":
        return f"{result['id']}: survived ({seconds})"
    return f"{result['id']}: not a kill: {result['reason']} ({seconds})"


def parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m tests.devtools.mutate",
                                     description=__doc__.split("\n\n")[0])
    parser.add_argument("--repo", type=Path, default=REPO, help="the checkout to copy (default: this one)")
    parser.add_argument("--out", type=Path, required=True, help="a new directory outside the repository")
    parser.add_argument("--target")
    parser.add_argument("--before")
    parser.add_argument("--after")
    parser.add_argument("--occurrences", type=int, default=1)
    parser.add_argument("--test", action="append", default=[], help="a node id; repeatable")
    parser.add_argument("--assertion", help="the assertion line that must fail (default: any)")
    parser.add_argument("--id", default="adhoc", help="a name for the ad hoc mutation in the report")
    parser.add_argument("--hazard", action="append", help="a catalogue id; repeatable")
    parser.add_argument("--all-hazards", action="store_true")
    parser.add_argument("--worktree", action="store_true",
                        help="copy the working tree as it is, uncommitted changes included")
    parser.add_argument("--runner", choices=("auto", "guard", "plain"), default="auto",
                        help="guard: ~/.local/bin/mfr-pytest; plain: python -m pytest (auto: guard if present)")
    parser.add_argument("--timeout", type=float, default=600.0,
                        help="seconds per pytest run, guard queueing included (a timeout is never a kill)")
    parser.add_argument("--keep", action="store_true", help="keep the baseline and mutant copies")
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


def main(argv: list[str] | None = None) -> int:
    args = parse(argv)
    print(NOT_THE_GATE, flush=True)
    try:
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
        archive = out / "source.tar"
        report = {"schema_version": 1, "note": NOT_THE_GATE, "runner": runner,
                  "catalogue_runner_sha256": file_hash(Path(catalogue_runner.__file__)),
                  "variables_not_set": list(RUNNER_ONLY_VARIABLES), **extra,
                  **build_source(repo, archive, worktree=args.worktree), "results": []}
        print(f"source: {report['source']} at {report['head'][:12]}; runner: {runner}", flush=True)
        tools = tools_directory(repo)
        report["tools"] = str(tools) if tools else None
        started = time.monotonic()
        for mutation in mutations:
            result = check_mutation(mutation, archive, out, tools, runner, args.timeout, args.keep)
            report["results"].append(result)
            print(_line(result), flush=True)
            (out / "report.json").write_text(json.dumps(report, indent=2, default=str) + "\n")
        archive.unlink()
        report["seconds"] = round(time.monotonic() - started, 3)
        report["working_tree_unchanged"] = tree_status(repo) == status
        report["killed"] = sum(r["verdict"] == "killed" for r in report["results"])
        (out / "report.json").write_text(json.dumps(report, indent=2, default=str) + "\n")
    except (CannotRun, subprocess.CalledProcessError, OSError, ValueError, KeyError) as exc:
        detail = exc if isinstance(exc, CannotRun) else type(exc).__name__
        print(f"mutate: could not run: {detail}", file=sys.stderr)
        return 2
    if not report["working_tree_unchanged"]:
        print("mutate: could not run: the working tree changed during the check", file=sys.stderr)
        return 2
    print(f"{report['killed']} of {len(report['results'])} killed; report: {out / 'report.json'}")
    return 0 if report["killed"] == len(report["results"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
