"""What a branch changes when its new keys are left unset, on every route and chart render.

    python -m tests.devtools.offpath --base REV_OR_TREE --head TREE --out NEW_DIR [--set KEY=VALUE ...]
    python -m tests.devtools.offpath --self-check --head TREE --out NEW_DIR

Each side runs tests/devtools/offpath_driver.py (this tool's copy) in its own process with
PYTHONPATH=<side>/src:<side> and cwd=<side>, against the side's own source and tests/fakes.py.
A --base revision is extracted with git archive into the out directory; no working tree is
switched. Surfaces, each a list of items with one digest:

  routes     the agent app's own route table, one item per path and method
  responses  status, headers and body, or the stream frames in order, of every recipe
  outbound   every HTTP request the app sends (prompts, token counts, embed, rerank, readiness)
  qdrant     every Qdrant client call (method and arguments) and the client's construction
  logs       every log record (logger, level, message, extras, the tree's own JSON line)
  openapi    the OpenAPI document, one item per operation and component
  chart      helm template of the side's chart, one item per rendered object, per profile

Volatile values (request ids, timestamps, durations, ports, process and thread ids) are
replaced by name, never dropped; the replacements are counted and the counts compared too.
All inputs are synthetic. Exit 0 identical, 1 differs, 2 could not run or a surface was
unavailable (a refused side, a missing Helm client, a seam an older tree lacks).

Limits: this proves "identical through the fakes and the Helm render". It does not prove a
real server's responses, a route without a recipe (listed under not_exercised), a route whose
recipes reach only a refusal (listed under refusal_only), behaviour with a key on (unless --set
turns it on for both sides), the ingest path, or the other FastAPI apps (the feedback service
and the two MCP servers). Items are compared as parsed, key-sorted JSON: a change only in key
order, whitespace or escaping of a body, frame or log line is not seen. The chart renders three
profiles (the chart's defaults, each ci/ values file, the suites' operator values), not every
feature combination. The serving gate runs for real but with a cache that never lapses mid-run.
A fake that differs between the sides can cause or hide a difference; the report names it.
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from typing import Any

import yaml

from tests.devtools.offpath_driver import MASKED_HEADERS, MASKED_KEYS, MASKED_VALUE_PATTERNS

TOOL_DIR = Path(__file__).resolve().parent
DRIVER = TOOL_DIR / "offpath_driver.py"
CHART_REL = Path("charts/mainframe-rag")
DRIVER_SURFACES = ("routes", "responses", "outbound", "qdrant", "logs", "openapi")
SURFACES = (*DRIVER_SURFACES, "chart")
FAKE_FILES = ("tests/fakes.py", "tests/helpers_helm.py")
EXIT_IDENTICAL, EXIT_DIFFERS, EXIT_UNAVAILABLE = 0, 1, 2
MASKS = {"keys": MASKED_KEYS, "headers": MASKED_HEADERS,
         "patterns": {label: p.pattern for label, p in MASKED_VALUE_PATTERNS}}
KEY_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
SHOWN_DIFFERENCES = 3
SNIPPET = 60
LIMITS = [
    "identical through the fakes and the Helm render only; a real server's responses are not proved",
    "a route without a recipe is listed under not_exercised and not compared beyond its route-table entry",
    "a route whose recipes reach only a refusal is listed under refusal_only",
    "behaviour with a key on is not proved unless --set turns it on for both sides",
    "the ingest path is not exercised",
    "the feedback service and the two MCP server apps are not exercised",
    "items are compared as parsed, key-sorted JSON: key order, whitespace and escaping changes are not seen",
    "the chart renders the defaults, each ci/ values file and the suites' operator values, not every combination",
    "the serving gate runs for real, with a cache that does not lapse during the run",
    "a fake that differs between the sides can cause or hide a difference (see fakes_differ)",
]


class OffpathError(Exception):
    """A run that cannot produce a trustworthy report (exit 2)."""


# ------------------------------------------------------------------------------ comparison


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _snippet(value: Any, other: Any) -> Any:
    """A bounded view of a value; strings around their first difference from the other side."""
    if isinstance(value, str):
        start = 0
        if isinstance(other, str):
            start = next((i for i, (x, y) in enumerate(zip(value, other, strict=False)) if x != y),
                         min(len(value), len(other)))
        lo = max(0, start - SNIPPET // 2)
        text = value[lo:lo + SNIPPET]
        return ("..." if lo else "") + text + ("..." if lo + SNIPPET < len(value) else "")
    text = json.dumps(value, sort_keys=True, ensure_ascii=False)
    return value if len(text) <= SNIPPET else text[:SNIPPET] + "..."


def differences(a: Any, b: Any, path: str = "", limit: int = 5) -> list[dict]:
    """The smallest paths at which two canonical values differ; list items are aligned by
    content, so one inserted call reads as one added element, not a shift of all after it."""
    out: list[dict] = []
    if type(a) is not type(b):
        return [{"path": path or "/", "base": _snippet(a, b), "head": _snippet(b, a)}]
    if isinstance(a, dict):
        for key in sorted(set(a) | set(b), key=str):
            if len(out) >= limit:
                break
            sub = f"{path}/{key}"
            if key not in a:
                out.append({"path": sub, "added": _snippet(b[key], None)})
            elif key not in b:
                out.append({"path": sub, "removed": _snippet(a[key], None)})
            elif a[key] != b[key]:
                out.extend(differences(a[key], b[key], sub, limit - len(out)))
        return out[:limit]
    if isinstance(a, list):
        keys_a = [digest(x) for x in a]
        keys_b = [digest(x) for x in b]
        matcher = difflib.SequenceMatcher(a=keys_a, b=keys_b, autojunk=False)
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if len(out) >= limit:
                break
            if tag == "equal":
                continue
            if tag == "replace" and i2 - i1 == j2 - j1:
                for k in range(i2 - i1):
                    out.extend(differences(a[i1 + k], b[j1 + k], f"{path}[{i1 + k}]", limit - len(out)))
                continue
            for k in range(i1, i2):
                out.append({"path": f"{path}[{k}]", "removed": _snippet(a[k], None)})
            for k in range(j1, j2):
                out.append({"path": f"{path}[{k}]", "added": _snippet(b[k], None)})
        return out[:limit]
    if a != b:
        return [{"path": path or "/", "base": _snippet(a, b), "head": _snippet(b, a)}]
    return []


def compare_surface(base: dict[str, Any] | None, head: dict[str, Any] | None) -> dict[str, Any]:
    """One surface's verdict: identical, differs, or unavailable when a side has no items."""
    if base is None or head is None:
        return {"status": "unavailable", "missing_on": [s for s, v in (("base", base), ("head", head))
                                                       if v is None]}
    added = sorted(set(head) - set(base))
    removed = sorted(set(base) - set(head))
    changed = sorted(k for k in set(base) & set(head) if digest(base[k]) != digest(head[k]))
    shown: list[dict] = []
    for key in sorted(added + removed + changed):
        if len(shown) >= SHOWN_DIFFERENCES:
            break
        if key in added:
            shown.append({"item": key, "change": "added"})
        elif key in removed:
            shown.append({"item": key, "change": "removed"})
        else:
            shown.append({"item": key, "change": "changed",
                          "differences": differences(base[key], head[key])})
    return {
        "status": "differs" if (added or removed or changed) else "identical",
        "base_digest": digest(base),
        "head_digest": digest(head),
        "items": {"base": len(base), "head": len(head)},
        "added": len(added),
        "removed": len(removed),
        "changed": len(changed),
        "differing_items": sorted(added + removed + changed),
        "first_differences": shown,
    }


def compare_captures(base: dict, head: dict) -> dict[str, dict]:
    """Per-surface verdicts of two side captures (driver surfaces plus chart)."""
    out = {}
    for surface in SURFACES:
        out[surface] = compare_surface((base.get("surfaces") or {}).get(surface),
                                       (head.get("surfaces") or {}).get(surface))
    return out


def overall_exit(surfaces: dict[str, dict]) -> int:
    statuses = {v["status"] for v in surfaces.values()}
    if "unavailable" in statuses:
        return EXIT_UNAVAILABLE
    return EXIT_DIFFERS if "differs" in statuses else EXIT_IDENTICAL


# ------------------------------------------------------------------------------ sides


def _git(tree: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(tree), *args], capture_output=True, text=True, check=False)
    if r.returncode:
        raise OffpathError(f"git {' '.join(args)} failed in {tree}: {r.stderr.strip()[:200]}")
    return r.stdout.strip()


def _toplevel(path: Path) -> Path | None:
    r = subprocess.run(["git", "-C", str(path), "rev-parse", "--show-toplevel"],
                       capture_output=True, text=True, check=False)
    return Path(r.stdout.strip()).resolve() if r.returncode == 0 else None


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return True


def prepare_out(out: Path, trees: list[Path]) -> Path:
    out = out.resolve()
    roots = {t.resolve() for t in trees}
    for t in trees:
        top = _toplevel(t)
        if top is not None:
            roots.add(top)
    tool_top = _toplevel(TOOL_DIR)
    if tool_top is not None:
        roots.add(tool_top)
    for root in roots:
        if _inside(out, root):
            raise OffpathError(f"--out {out} is inside {root}: captures hold prompts and bodies, "
                               "keep them outside every repository")
    if out.exists() and any(out.iterdir()):
        raise OffpathError(f"--out {out} exists and is not empty: give a new directory")
    out.mkdir(parents=True, exist_ok=True)
    return out


def side_info(tree: Path, source: str) -> dict[str, Any]:
    info: dict[str, Any] = {"tree": str(tree), "source": source}
    if source == "worktree":
        info["commit"] = _git(tree, "rev-parse", "HEAD")
        info["dirty"] = bool(_git(tree, "status", "--porcelain", "--untracked-files=no"))
    info["env_file_present"] = (tree / ".env").exists()
    info["files"] = {rel: _file_digest(tree / rel) for rel in FAKE_FILES}
    return info


def _file_digest(path: Path) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def extract_rev(repo: Path, rev: str, dest: Path) -> str:
    commit = _git(repo, "rev-parse", "--verify", f"{rev}^{{commit}}")
    dest.mkdir(parents=True)
    archive = subprocess.run(["git", "-C", str(repo), "archive", "--format=tar", commit],
                             capture_output=True, check=False)
    if archive.returncode:
        raise OffpathError(f"git archive {commit} failed: {archive.stderr.decode()[:200]}")
    tar_path = dest.parent / (dest.name + ".tar")
    tar_path.write_bytes(archive.stdout)
    with tarfile.open(tar_path) as tar:
        tar.extractall(dest, filter="data")
    tar_path.unlink()
    return commit


def child_env(tree: Path, bm25: str | None = None) -> dict[str, str]:
    """An allowlisted environment: nothing from the caller's shell reaches the app's settings."""
    env = {
        "PATH": os.pathsep.join([str(Path(sys.executable).parent), "/usr/bin", "/bin"]),
        "HOME": os.environ.get("HOME", "/nonexistent"),
        "LANG": "C.UTF-8",
        "TZ": "UTC",
        "PYTHONHASHSEED": "0",
        "PYTHONDONTWRITEBYTECODE": "1",
        "ORT_DISABLE_TELEMETRY": "1",
        "HF_HUB_OFFLINE": "1",
        "PYTHONPATH": os.pathsep.join([str(tree / "src"), str(tree)]),
    }
    if bm25:
        env["BM25_CACHE_DIR"] = bm25
    return env


def bm25_cache_dir() -> str:
    for candidate in (os.environ.get("BM25_CACHE_DIR"), os.environ.get("SIM_BM25_CACHE_DIR")):
        if candidate and Path(candidate).is_dir():
            return candidate
    top = _toplevel(TOOL_DIR)
    for root in filter(None, (top, Path(_git(TOOL_DIR, "rev-parse", "--path-format=absolute",
                                                "--git-common-dir")).parent if top else None)):
        candidate = root / "bundles" / "bm25-weights"
        if candidate.is_dir():
            return str(candidate)
    raise OffpathError("no local BM25 weights: set BM25_CACHE_DIR (or SIM_BM25_CACHE_DIR) to the "
                       "pinned bundles/bm25-weights directory; the tool never downloads")


def run_driver(tree: Path, capture: Path, sets: dict[str, str], *, bm25: str | None = None,
               pythonpath_tree: Path | None = None) -> subprocess.Popen:
    env = child_env(pythonpath_tree or tree, bm25)
    cmd = [sys.executable, "-P", str(DRIVER), "--tree", str(tree), "--capture", str(capture)]
    for key, value in sets.items():
        cmd += ["--set", f"{key}={value}"]
    log = open(capture.with_suffix(".log"), "wb")  # noqa: SIM115 - closed by the caller's wait
    return subprocess.Popen(cmd, cwd=tree, env=env, stdout=log, stderr=subprocess.STDOUT)


def wait_captures(procs: dict[str, tuple[subprocess.Popen, Path]]) -> dict[str, dict]:
    out = {}
    for side, (proc, capture) in procs.items():
        try:
            proc.wait(timeout=900)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        if capture.is_file():
            out[side] = json.loads(capture.read_text())
        else:
            out[side] = {"unavailable": {"seam": "driver", "error": f"exit {proc.returncode}, "
                                         f"no capture (see {capture.with_suffix('.log')})"}}
        out[side]["exit"] = proc.returncode
    return out


# ------------------------------------------------------------------------------ chart


def find_helm(trees: list[Path]) -> Path | None:
    candidates = [t / ".tools" / "bin" / "helm" for t in trees]
    top = _toplevel(TOOL_DIR)
    if top is not None:
        candidates.append(top / ".tools" / "bin" / "helm")
    found = shutil.which("helm")
    if found:
        candidates.append(Path(found))
    return next((c for c in candidates if c.is_file() and os.access(c, os.X_OK)), None)


def chart_profiles(head: Path, base: Path, out: Path) -> tuple[dict[str, list[Path]], dict]:
    """Values inputs, the same for both sides and taken from the head: the chart's defaults,
    each ci/ values file over the defaults, and the suites' synthetic operator values."""
    prof_dir = out / "chart-inputs"
    prof_dir.mkdir(exist_ok=True)
    profiles: dict[str, list[Path]] = {"values.yaml": []}
    inputs: dict[str, Any] = {}
    names = sorted({p.name for t in (head, base) for p in (t / CHART_REL / "ci").glob("*.yaml")})
    for name in names:
        src = head / CHART_REL / "ci" / name
        if not src.is_file():
            src = base / CHART_REL / "ci" / name
        profiles[f"ci/{name}"] = [src]
        inputs[f"ci/{name}"] = {"from": "head" if src.is_relative_to(head) else "base",
                                "differs_between_sides": (_file_digest(head / CHART_REL / "ci" / name)
                                                          != _file_digest(base / CHART_REL / "ci" / name))}
    script = ("import json; from tests.helpers_helm import base_values; "
              "print(json.dumps(base_values()))")
    r = subprocess.run([sys.executable, "-P", "-c", script],
                       cwd=head, env=child_env(head), capture_output=True, text=True, check=False)
    if r.returncode == 0:
        values = prof_dir / "operator-values.yaml"
        values.write_text(yaml.safe_dump(json.loads(r.stdout)))
        profiles["tests/helpers_helm base_values"] = [values]
        inputs["tests/helpers_helm base_values"] = {"from": "head"}
    else:
        inputs["tests/helpers_helm base_values"] = {"error": r.stderr.strip().splitlines()[-1:]}
    return profiles, inputs


def render_chart(helm: Path, tree: Path, profiles: dict[str, list[Path]],
                 cache: dict[str, dict] | None) -> dict[str, Any]:
    chart = tree / CHART_REL
    key = _tree_digest(chart) if cache is not None else ""
    if cache is not None and key in cache:
        return cache[key]
    items: dict[str, Any] = {}
    for name, files in profiles.items():
        cmd = [str(helm), "template", "offpath", str(chart), "--namespace", "offpath"]
        for f in files:
            cmd += ["-f", str(f)]
        r = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if r.returncode:
            last = (r.stderr.strip().splitlines() or ["(no message)"])[0]
            items[f"{name} :: render failed"] = last[:300]
            continue
        for doc in yaml.safe_load_all(r.stdout):
            if not doc:
                continue
            meta = doc.get("metadata") or {}
            items[f"{name} :: {doc.get('kind')}/{meta.get('namespace', '')}/{meta.get('name')}"] = doc
    if cache is not None:
        cache[key] = items
    return items


def _tree_digest(root: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(root.rglob("*")):
        if p.is_file():
            h.update(str(p.relative_to(root)).encode() + b"\0" + p.read_bytes() + b"\0")
    return h.hexdigest()


# ------------------------------------------------------------------------------ report


def build_report(base_side: dict, head_side: dict, captures: dict[str, dict],
                 surfaces: dict[str, dict], extra: dict) -> dict[str, Any]:
    for side, info in (("base", base_side), ("head", head_side)):
        cap = captures.get(side, {})
        info["mainframe_rag"] = cap.get("mainframe_rag")
        info["driver_exit"] = cap.get("exit")
        for key in ("refused", "unavailable"):
            if key in cap:
                info[key] = cap[key]
    fakes_differ = sorted(rel for rel in FAKE_FILES
                          if base_side["files"].get(rel) != head_side["files"].get(rel))
    head_cap = captures.get("head", {})
    base_cap = captures.get("base", {})
    def counts(cap: dict) -> dict[str, int]:
        table = cap.get("routes") or []
        return {"route_table": len(table), "exercised": len(table) - len(cap.get("not_exercised") or [])}

    report = {
        "sides": {"base": base_side, "head": head_side},
        "surfaces": surfaces,
        "not_exercised": {"base": base_cap.get("not_exercised"), "head": head_cap.get("not_exercised")},
        "refusal_only": {"base": base_cap.get("refusal_only"), "head": head_cap.get("refusal_only")},
        "routes": {"base": counts(base_cap), "head": counts(head_cap)},
        "settings_away_from_default": {"base": base_cap.get("settings_away_from_default"),
                                       "head": head_cap.get("settings_away_from_default")},
        "fakes_differ": fakes_differ,
        "env": head_cap.get("env"),
        "limits": LIMITS,
        **extra,
    }
    report["exit"] = overall_exit(surfaces)
    return report


def summary(report: dict) -> str:
    sides = report["sides"]

    def label(info: dict) -> str:
        commit = (info.get("commit") or "?")[:8]
        dirty = " dirty" if info.get("dirty") else ""
        return f"{commit} ({info['source']}{dirty})"

    lines = [f"offpath  base {label(sides['base'])}  head {label(sides['head'])}"]
    if report.get("set"):
        lines.append("  --set " + " ".join(f"{k}={v}" for k, v in report["set"].items()))
    for name, verdict in report["surfaces"].items():
        status = verdict["status"]
        if status == "unavailable":
            lines.append(f"  {name:<10} unavailable")
            continue
        n = verdict["items"]["head"]
        text = f"  {name:<10} {status:<10} {n} items"
        if status == "differs":
            text += (f"; +{verdict['added']} -{verdict['removed']} ~{verdict['changed']}: "
                     + ", ".join(verdict["differing_items"][:3]))
        lines.append(text)
    for side in ("base", "head"):
        info = sides[side]
        for key in ("refused", "unavailable"):
            if key in info:
                lines.append(f"  {side} {key}: {json.dumps(info[key])[:200]}")
    for side in ("base", "head"):
        nx = report["not_exercised"].get(side) or []
        routes = report["routes"][side]
        lines.append(f"  {side} routes: {routes['route_table']} in the table, {routes['exercised']} "
                     f"exercised, {len(nx)} not exercised" + (f": {', '.join(nx)}" if nx else ""))
    refused = report["refusal_only"].get("head") or []
    if refused:
        lines.append(f"  head routes reached only as a refusal: {', '.join(refused)}")
    failed = report.get("chart_profiles_failing_on_both_sides") or []
    if failed:
        lines.append(f"  chart profiles failing on both sides (not evidence): {', '.join(failed)}")
    lines.append(f"  fakes differing between sides: {', '.join(report['fakes_differ']) or 'none'}")
    word = {0: "IDENTICAL", 1: "DIFFERS", 2: "COULD NOT RUN"}[report["exit"]]
    lines.append(f"result: {word} (exit {report['exit']})  report: {report.get('report_path', '')}")
    return "\n".join(lines)


# ------------------------------------------------------------------------------ run


def compare_trees(base: Path, head: Path, out: Path, sets: dict[str, str], helm: Path | None,
                  profiles: dict[str, list[Path]], chart_cache: dict | None, label: str) -> tuple[dict, dict]:
    """Capture both sides (in parallel) and compare; returns (captures, surface verdicts)."""
    work = out / label
    work.mkdir(parents=True, exist_ok=True)
    bm25 = bm25_cache_dir()
    procs = {side: (run_driver(tree, work / f"{side}.json", sets, bm25=bm25), work / f"{side}.json")
             for side, tree in (("base", base), ("head", head))}
    charts = {}
    for side, tree in (("base", base), ("head", head)):
        charts[side] = render_chart(helm, tree, profiles, chart_cache) if helm else None
    captures = wait_captures(procs)
    for side in ("base", "head"):
        cap = captures[side]
        if "surfaces" in cap:
            cap["surfaces"]["chart"] = charts[side]
    return captures, compare_captures(captures["base"], captures["head"])


def failing_on_both(captures: dict) -> list[str]:
    def failed(cap):
        chart = (cap.get("surfaces") or {}).get("chart") or {}
        return {k.split(" :: ")[0] for k in chart if k.endswith(":: render failed")}
    return sorted(failed(captures.get("base", {})) & failed(captures.get("head", {})))


def parse_sets(items: list[str]) -> dict[str, str]:
    sets = {}
    for item in items:
        key, sep, value = item.partition("=")
        if not sep or not KEY_RE.match(key):
            raise OffpathError(f"--set wants KEY=VALUE with an upper-case key, got {item!r}")
        sets[key] = value
    return sets


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m tests.devtools.offpath",
        description=__doc__.split("\n\n")[0],
        epilog=__doc__.split("\n\n", 1)[1],
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", help="a worktree directory or a git revision of the head's repository")
    parser.add_argument("--head", required=True, help="a worktree directory")
    parser.add_argument("--out", required=True, help="a new directory outside every repository")
    parser.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                        help="the same environment value on both sides (repeatable)")
    parser.add_argument("--self-check", action="store_true",
                        help="prove the tool on the head: identical runs and planted differences")
    args = parser.parse_args(argv)
    started = time.monotonic()
    try:
        sets = parse_sets(args.set)
        head = Path(args.head).resolve()
        if not (head / "src" / "mainframe_rag").is_dir():
            raise OffpathError(f"--head {head} has no src/mainframe_rag")
        if args.self_check:
            out = prepare_out(Path(args.out), [head])
            return self_check(head, out, sets)
        if not args.base:
            raise OffpathError("--base is required (a worktree directory or a revision)")
        base_arg = Path(args.base)
        trees = [head] + ([base_arg] if base_arg.is_dir() else [])
        out = prepare_out(Path(args.out), trees)
        if base_arg.is_dir():
            base = base_arg.resolve()
            base_side = side_info(base, "worktree")
        else:
            base = out / "base-tree"
            commit = extract_rev(head, args.base, base)
            base_side = side_info(base, f"rev {args.base}, extracted")
            base_side["commit"] = commit
        head_side = side_info(head, "worktree")
        helm = find_helm([head, base])
        profiles, inputs = chart_profiles(head, base, out)
        captures, surfaces = compare_trees(base, head, out, sets, helm, profiles, {}, "run")
        if helm is None:
            surfaces["chart"] = {"status": "unavailable", "reason": "no helm client found"}
        helm_version = None
        if helm is not None:
            helm_version = subprocess.run([str(helm), "version", "--short"], capture_output=True,
                                          text=True, check=False).stdout.strip()
        report = build_report(base_side, head_side, captures, surfaces, {
            "set": sets,
            "tool": {"driver": str(DRIVER), "driver_sha256": _file_digest(DRIVER),
                     "python": sys.executable, "helm": str(helm) if helm else None,
                     "helm_version": helm_version},
            "chart_inputs": inputs,
            "chart_profiles_failing_on_both_sides": failing_on_both(captures),
            "masks": MASKS,
            "inputs": "synthetic only (a generated three-chunk corpus and fixed questions)",
            "wall_s": round(time.monotonic() - started, 1),
        })
        report["report_path"] = str(out / "report.json")
        (out / "report.json").write_text(json.dumps(report, indent=1, sort_keys=True, ensure_ascii=False))
        print(summary(report))
        return report["exit"]
    except OffpathError as exc:
        print(f"offpath: {exc}", file=sys.stderr)
        return EXIT_UNAVAILABLE




# ------------------------------------------------------------------------------ self-check

# Planted source edits, each applied once to a scratch copy of the head (never a monkeypatch),
# with the surfaces it must be reported on. Where an edit truthfully reaches a second surface
# the set says so: the HTTP client logs every request it sends at INFO.
PLANTS: list[dict[str, Any]] = [
    {"name": "one byte in the system prompt", "file": "src/mainframe_rag/agent/answer.py",
     "pattern": r'^(SYSTEM_PROMPT = \(\n\s*")(\w)',
     "repl": lambda m: m.group(1) + m.group(2).swapcase(), "expect": {"outbound"}},
    {"name": "one extra Qdrant call on the search path", "file": "src/mainframe_rag/retrieve/query.py",
     "pattern": r"^( +)(responses = await client\.query_batch_points\(collection, "
                r"requests=\[dense_req, sparse_req\]\))$",
     "repl": r"\1await client.collection_exists(collection)\n\1\2", "expect": {"qdrant"}},
    {"name": "one extra token-count request", "file": "src/mainframe_rag/agent/tokenizer.py",
     "pattern": r'^( +)(count = self\._remote_count\(f"\{self\._origin\}/tokenize", payload, '
                r"_tokenize_count\))$",
     "repl": r'\1self._remote_count(f"{self._origin}/tokenize", payload, _tokenize_count)\n\1\2',
     "expect": {"outbound", "logs"}},
    {"name": "one new log line on the chat path", "file": "src/mainframe_rag/agent/app.py",
     "pattern": r"^( +)(req = await _read_chat_request\(request, owner\))$",
     "repl": r'\1\2\n\1log.info("offpath planted line")', "expect": {"logs"}},
    {"name": "one changed error message", "file": "src/mainframe_rag/agent/app.py",
     "pattern": r'^(    return "invalid_request", )"request body failed validation"$',
     "repl": r'\1"request body failed validatioN"',
     "expect": {"responses"}},
    {"name": "one added environment variable in the agent Deployment",
     "file": "charts/mainframe-rag/templates/agent-deployment.yaml",
     "pattern": r'^( +)(\{\{- include "mainframe-rag\.agentEnv" \. \| nindent 12 \}\})$',
     "repl": r'\1\2\n\1- name: OFFPATH_PLANTED\n\1  value: "1"', "expect": {"chart"}},
    {"name": "a route added without a recipe", "file": "src/mainframe_rag/agent/app.py",
     "pattern": r"\Z",
     "repl": '\n\n@app.get("/v1/offpath-planted")\nasync def offpath_planted() -> dict:\n    return {}\n',
     # GET /openapi.json serves the document, so its response changes with it.
     "expect": {"routes", "openapi", "responses"}, "not_exercised": "GET /v1/offpath-planted"},
]
IDENTICAL_RUNS = 3


def link_tree(src: Path, dest: Path) -> None:
    """A scratch copy of a worktree's files (tracked and unignored): hard links, so a planted
    edit must replace its file, never write through it."""
    listing = subprocess.run(["git", "-C", str(src), "ls-files", "-z", "--cached", "--others",
                              "--exclude-standard"], capture_output=True, check=True).stdout
    for rel in sorted(set(filter(None, listing.decode().split("\0")))):
        s, d = src / rel, dest / rel
        if not s.exists() and not s.is_symlink():
            continue
        d.parent.mkdir(parents=True, exist_ok=True)
        if s.is_symlink():
            d.symlink_to(os.readlink(s))
            continue
        try:
            os.link(s, d)
        except OSError:
            shutil.copy2(s, d)


def apply_plant(tree: Path, plant: dict) -> None:
    path = tree / plant["file"]
    text = path.read_text(encoding="utf-8")
    new, hits = re.subn(plant["pattern"], plant["repl"], text, flags=re.MULTILINE)
    if hits != 1:
        raise OffpathError(f"plant {plant['name']!r}: anchor matched {hits} times in {plant['file']}")
    path.unlink()  # a hard link: replace the file, the head's copy stays untouched
    path.write_text(new, encoding="utf-8")


def self_check(head: Path, out: Path, sets: dict[str, str]) -> int:
    started = time.monotonic()
    helm = find_helm([head])
    if helm is None:
        print("offpath self-check: no helm client found; the chart surface is unavailable")
        return EXIT_UNAVAILABLE
    pristine = out / "pristine"
    link_tree(head, pristine)
    profiles, _ = chart_profiles(head, head, out)
    rows: list[dict[str, Any]] = []

    def record(name: str, ok: bool, detail: str, seconds: float) -> None:
        rows.append({"check": name, "pass": ok, "detail": detail, "seconds": round(seconds, 1)})
        print(f"{'PASS' if ok else 'FAIL'}  {name}: {detail} ({seconds:.1f} s)", flush=True)

    for run in range(1, IDENTICAL_RUNS + 1):
        t = time.monotonic()
        captures, surfaces = compare_trees(pristine, pristine, out, sets, helm, profiles, None,
                                           f"identical-{run}")
        bad = {k: v["status"] for k, v in surfaces.items() if v["status"] != "identical"}
        flapping = sorted({f"{k}: {i}" for k, v in surfaces.items()
                           for i in v.get("differing_items", [])})[:5]
        record(f"base against base, run {run}", not bad,
               "every surface identical" if not bad else f"{bad} {flapping}", time.monotonic() - t)
    cache: dict[str, dict] = {}
    for index, plant in enumerate(PLANTS, 1):
        t = time.monotonic()
        tree = out / f"plant-{index}"
        link_tree(head, tree)
        try:
            apply_plant(tree, plant)
        except OffpathError as exc:
            record(plant["name"], False, str(exc), time.monotonic() - t)
            continue
        captures, surfaces = compare_trees(pristine, tree, out, sets, helm, profiles, cache,
                                           f"plant-{index}-run")
        differing = {k for k, v in surfaces.items() if v["status"] == "differs"}
        unavailable = {k for k, v in surfaces.items() if v["status"] == "unavailable"}
        ok = differing == plant["expect"] and not unavailable
        detail = (f"differs on {sorted(differing) or 'nothing'}, expected {sorted(plant['expect'])}"
                  + (f"; unavailable {sorted(unavailable)}" if unavailable else ""))
        wanted = plant.get("not_exercised")
        if wanted:
            listed = wanted in (captures["head"].get("not_exercised") or [])
            ok = ok and listed
            detail += f"; {wanted} {'is' if listed else 'is NOT'} under not_exercised"
        record(plant["name"], ok, detail, time.monotonic() - t)
        rows[-1]["first_differences"] = {k: v["first_differences"] for k, v in surfaces.items()
                                         if v["status"] == "differs"}
    t = time.monotonic()
    refusal = out / "refusal"
    refusal.mkdir()
    proc = run_driver(pristine, refusal / "side.json", sets, bm25=bm25_cache_dir(), pythonpath_tree=head)
    cap = wait_captures({"side": (proc, refusal / "side.json")})["side"]
    record("a side importing another tree is refused", cap["exit"] == EXIT_UNAVAILABLE and "refused" in cap,
           f"exit {cap['exit']}, {'refused' if 'refused' in cap else 'NOT refused'}",
           time.monotonic() - t)
    passed = all(r["pass"] for r in rows)
    result = {"head": str(head), "commit": _git(head, "rev-parse", "HEAD"),
              "dirty": bool(_git(head, "status", "--porcelain", "--untracked-files=no")), "checks": rows,
              "pass": passed, "wall_s": round(time.monotonic() - started, 1)}
    (out / "self-check.json").write_text(json.dumps(result, indent=1))
    print(f"self-check: {'PASS' if passed else 'FAIL'} ({sum(r['pass'] for r in rows)}/{len(rows)}) "
          f"in {result['wall_s']} s; {out / 'self-check.json'}")
    return EXIT_IDENTICAL if passed else EXIT_DIFFERS


if __name__ == "__main__":
    sys.exit(main())
