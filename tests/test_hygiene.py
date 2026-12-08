import ast
import collections
import os
import re
import subprocess
import sys
import tomllib
from fnmatch import fnmatch
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SKIP = {".venv", "venv", ".git", "output", "wheelhouse", "bundles"}


def test_repo_contains_no_pdf_or_adobe_catalogs():
    bad = []
    for p in ROOT.rglob("*"):
        if any(part in SKIP for part in p.parts):
            continue
        if p.suffix.lower() in {".pdf", ".pdx", ".idx"}:
            bad.append(p.relative_to(ROOT).as_posix())
    assert bad == [], f"binaries must not be committed: {bad}"


def _litellm_import_files(paths: list[Path], root: Path) -> list[str]:
    """Root-relative paths of files importing litellm (strings/URLs do not count)."""
    bad = []
    for p in paths:
        tree = ast.parse(p.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            imported = (
                [a.name for a in node.names]
                if isinstance(node, ast.Import)
                else [node.module or ""] if isinstance(node, ast.ImportFrom) else []
            )
            if any(name.split(".")[0] == "litellm" for name in imported):
                bad.append(str(p.relative_to(root)))
                break
    return bad


def _declares_litellm(deps: list[str]) -> list[str]:
    return [
        dep
        for dep in deps
        if re.split(r"[<>=!\[]", dep.strip())[0].strip().lower() == "litellm"
    ]


def test_litellm_is_only_imported_by_the_gateway_only_hooks():
    # scripts/gateway is excluded from product images; no product dependency or lock pin.
    scanned = [
        *(ROOT / "src").rglob("*.py"),
        *(ROOT / "scripts").rglob("*.py"),
        *(ROOT / "tests").rglob("*.py"),
    ]
    bad_files = _litellm_import_files(scanned, ROOT)
    assert sorted(bad_files) == ['scripts/gateway/scoped_passthrough.py',
                                 'scripts/gateway/strict_finish.py',
                                 'scripts/gateway/trace_privacy.py'], f"unexpected LiteLLM imports: {bad_files}"
    assert 'scripts/gateway' in (ROOT / '.dockerignore').read_text().splitlines()

    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = pyproject["project"]
    declared = _declares_litellm(project["dependencies"])
    assert declared == [], f"litellm must not return to pyproject dependencies: {declared}"

    bad_extras = {
        name: found
        for name, deps in project.get("optional-dependencies", {}).items()
        if (found := _declares_litellm(deps))
    }
    assert bad_extras == {}, f"litellm must not return to pyproject extras: {bad_extras}"

    lock = (ROOT / "requirements.lock.txt").read_text(encoding="utf-8")
    pins = [
        line for line in lock.splitlines() if line.strip().lower().startswith("litellm")
    ]
    assert pins == [], f"litellm must not return to the lockfile: {pins}"


# Importing any of these loads onnxruntime (qdrant_client imports fastembed, which imports it).
ORT_CARRIERS = {"onnxruntime", "fastembed", "qdrant_client"}
ORT_OPT_OUT = "ORT_DISABLE_TELEMETRY"
ORT_FORCED_OFF = f"os.environ['{ORT_OPT_OUT}'] = '1'"


def _own_statements(scope: ast.AST):
    """A scope's statements in source order; a nested function is its own scope."""
    for child in ast.iter_child_nodes(scope):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if isinstance(child, ast.stmt):
            yield child
        yield from _own_statements(child)


def _imported(node: ast.stmt) -> set[str]:
    if isinstance(node, ast.Import):
        return {alias.name.split(".")[0] for alias in node.names}
    if isinstance(node, ast.ImportFrom) and not node.level:
        return {(node.module or "").split(".")[0]}
    return set()


def _runtime_imports_before_opt_out(source: str, package_counts: bool = True) -> list[int]:
    """Lines that import an onnxruntime carrier while its usage telemetry may still be on.
    The opt-out is in force after the forcing assignment or, with package_counts, after an import of
    mainframe_rag (whose __init__ makes it): at module level, or earlier in the same function."""
    tree = ast.parse(source)

    def in_force(node: ast.stmt) -> bool:
        return ast.unparse(node) == ORT_FORCED_OFF or (
            package_counts and "mainframe_rag" in _imported(node))

    def unguarded(scope: ast.AST, on: bool) -> list[int]:
        bad = []
        for node in _own_statements(scope):
            if not on and _imported(node) & ORT_CARRIERS:
                bad.append(node.lineno)
            on = on or in_force(node)
        return bad

    module_on = any(in_force(node) for node in _own_statements(tree))
    bad = unguarded(tree, False)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            bad += unguarded(node, module_on)
    return sorted(bad)


def test_nothing_imports_the_embedding_runtime_before_its_usage_telemetry_is_off():
    # Every mainframe_rag.* import runs the package's first statements before anything else.
    package = ast.parse((ROOT / "src/mainframe_rag/__init__.py").read_text(encoding="utf-8"))
    assert [ast.unparse(node) for node in package.body[1:3]] == ["import os", ORT_FORCED_OFF]
    assert ast.get_docstring(package)
    # pytest imports tests/conftest.py before any test module, and it imports qdrant_client itself.
    conftest = (ROOT / "tests/conftest.py").read_text(encoding="utf-8")
    assert _runtime_imports_before_opt_out(conftest, package_counts=False) == []
    # Everything else starts on its own: the package or the assignment comes first.
    bad = {}
    for top in ("scripts", "integrations", "benchmarks", "images"):
        for path in sorted((ROOT / top).rglob("*.py")):
            if lines := _runtime_imports_before_opt_out(path.read_text(encoding="utf-8")):
                bad[path.relative_to(ROOT).as_posix()] = lines
    assert bad == {}, f"onnxruntime would load with its usage telemetry on: {bad}"


def test_runtime_import_order_check_flags_each_unguarded_shape():
    forced = "import os\n" + ORT_FORCED_OFF + "\n"
    cases = {
        "from qdrant_client import models\nimport mainframe_rag\n": [1],
        "import fastembed\n" + forced: [1],
        "def main():\n    from qdrant_client import QdrantClient\n    from mainframe_rag import config\n": [2],
        "def a():\n    import mainframe_rag\ndef b():\n    import onnxruntime\n": [4],
        "import os\nos.environ['ORT_DISABLE_TELEMETRY'] = '0'\nimport fastembed\n": [3],
        "import os\nos.environ.setdefault('ORT_DISABLE_TELEMETRY', '1')\nimport fastembed\n": [3],
        "from mainframe_rag import config\nfrom qdrant_client import models\n": [],
        "import mainframe_rag\ndef main():\n    import fastembed\n": [],
        "def main():\n    from mainframe_rag import config\n    from qdrant_client import QdrantClient\n": [],
        "import os\ndef acquire():\n    " + ORT_FORCED_OFF + "\n    from fastembed import SparseTextEmbedding\n": [],
        forced + "from qdrant_client import models\n": [],
    }
    assert {source: _runtime_imports_before_opt_out(source) for source in cases} == cases
    # tests/conftest.py is the first import of a test process: only the assignment counts there.
    assert _runtime_imports_before_opt_out(
        "import mainframe_rag\nfrom qdrant_client import models\n", package_counts=False) == [2]


@pytest.mark.parametrize("ambient", [None, "0"], ids=["unset", "set-to-0"])
@pytest.mark.parametrize("entry", ["mainframe_rag.agent.app", "mainframe_rag.ingest.run_ingest"])
def test_product_entry_points_leave_no_embedding_runtime_usage_files(tmp_path, entry, ambient):
    """The agent and ingest images start by importing these modules, and the first sparse embedding
    imports fastembed. onnxruntime loads with them and, unless its opt-out is already in force,
    writes a device id and a usage-event queue under HOME that longer-lived processes send."""
    home = tmp_path / "home"
    home.mkdir()
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "PYTHONPATH": str(ROOT / "src")}
    if ambient is not None:
        env[ORT_OPT_OUT] = ambient
    code = (
        "import importlib, sys\n"
        f"importlib.import_module({entry!r})\n"
        "from fastembed import SparseTextEmbedding\n"
        "import mainframe_rag\n"
        "print(mainframe_rag.__file__)\n"
        "print('onnxruntime' in sys.modules)\n"
    )
    run = subprocess.run([sys.executable, "-c", code], env=env, cwd=tmp_path, check=False,
                         capture_output=True, text=True, timeout=120)
    assert run.returncode == 0, run.stderr[-2000:]
    assert run.stdout.splitlines() == [str(ROOT / "src/mainframe_rag/__init__.py"), "True"]
    assert sorted(path.relative_to(home).as_posix() for path in home.rglob("*")) == []




def _site_layer_paths_on_github(root: Path, env: dict[str, str]) -> list[str]:
    """gap/ and .gitlab/ belong only to the GitLab fork (ADR-0009); upstream never tracks them."""
    if env.get("GITHUB_ACTIONS") != "true":
        return []
    return [name for name in ("gap", ".gitlab") if (root / name).exists()]


def test_github_never_tracks_the_gap_site_layer(tmp_path):
    assert _site_layer_paths_on_github(ROOT, dict(os.environ)) == []
    (tmp_path / "gap").mkdir()
    (tmp_path / ".gitlab").mkdir()
    assert _site_layer_paths_on_github(tmp_path, {"GITHUB_ACTIONS": "true"}) == ["gap", ".gitlab"]
    assert _site_layer_paths_on_github(tmp_path, {}) == []


def _exe_mode_violations(root: Path) -> list[str]:
    """Ruff EXE001/EXE002 over the CI ruff scope, from the git index: ruff skips its
    EXE checks on WSL/Windows."""
    from scripts.local_verify import CI_LINT_SCRIPTS

    out = subprocess.run(
        ["git", "ls-files", "-s", "-z"], cwd=root, check=True, capture_output=True
    ).stdout.decode()
    bad = []
    for entry in filter(None, out.split("\0")):
        meta, path = entry.split("\t", 1)
        mode = meta.split()[0]
        if mode not in {"100644", "100755"} or not path.endswith(".py"):
            continue
        if not (path.startswith(("src/", "tests/")) or path in CI_LINT_SCRIPTS):
            continue
        if not (root / path).is_file():
            continue
        shebang = (root / path).read_bytes().startswith(b"#!")
        if shebang and mode != "100755":
            bad.append(f"{path}: shebang but mode {mode} (EXE001)")
        elif mode == "100755" and not shebang:
            bad.append(f"{path}: mode 100755 without shebang (EXE002)")
    return bad


def test_ci_lint_scope_shebang_and_exec_bit_agree_in_the_git_index():
    assert _exe_mode_violations(ROOT) == []


def test_exe_mode_check_flags_both_directions_in_a_fixture_repo(tmp_path):
    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "scripts" / "review_tooling.py").write_text("#!/usr/bin/env python3\nx = 1\n")
    (tmp_path / "tests" / "test_plain.py").write_text("x = 1\n")
    (tmp_path / "tests" / "test_ok.py").write_text("#!/usr/bin/env python3\n")
    (tmp_path / "scripts" / "outside_scope.py").write_text("#!/usr/bin/env python3\n")
    git("add", ".")
    # Index modes are set explicitly: the working tree's exec bits are irrelevant.
    git("update-index", "--chmod=-x", "scripts/review_tooling.py")
    git("update-index", "--chmod=+x", "tests/test_plain.py", "tests/test_ok.py")
    assert _exe_mode_violations(tmp_path) == [
        "scripts/review_tooling.py: shebang but mode 100644 (EXE001)",
        "tests/test_plain.py: mode 100755 without shebang (EXE002)",
    ]


# ---------------------------------------------------------------- citations
# Committed text describes behavior and points at ADRs and owner docs, never at
# tracker numbers. Dated records keep theirs.

CITATION = re.compile(
    r"(?<![&{\w])#\d{3,5}(?!\w)"          # #NNNN (not &#8250;, ${#v}, colour hex)
    r"|(?<=\w)#\d{3,5}(?!\w)"             # GH#NNNN
    r"|\b(?:issues|pull)/\d+"             # issue and pull links
    r"|\b[Ii]ssues? \d+|\bPRs? \d+"       # "issue NNNN", "PR NN"
)
# Spans that look like citations and are not: each pattern names its reason.
NOT_CITATION = (
    re.compile(r"refs/pull/\d+/merge"),                        # a GitHub merge ref
    re.compile(r"\bprojects/(?:\d+|[\w.-]+(?:%2F[\w.-]+)+)/issues/\d+"),  # GitLab API path (id or encoded path)
    re.compile(r"\brepos/[\w.-]+/[\w.-]+/issues/\d+"),         # GitHub REST API path
    re.compile(r"\b(?:Verifier|Catalogue anchors) PR \d+:"),  # workflow display title
    re.compile(r"--[\w-]+:\s*#[0-9A-Fa-f]{3,8}\b"),            # CSS custom property colour
    re.compile(r"#\d+-[a-z][\w-]*"),                          # numbered heading anchor
)
CITATION_SCOPE = ("src/", "scripts/", "tests/", "charts/", "docs/", "AGENTS.md", "airgap.env.example")
# Dated records and vendored or generated data keep the references they were written with.
CITATION_EXCLUDED = (
    "docs/records/*", "docs/release-notes.md", "tests/fixtures/*", "*.json",
    "src/mainframe_rag/webui/static/vendor/*",
)
# Byte-pinned or byte-digested files: an edit changes a recorded identity.
CITATION_PINNED = {
    **dict.fromkeys(("src/mainframe_rag/regexes.py", *(f"src/mainframe_rag/ingest/{m}.py" for m in (
        "ibm_pdf", "chrome", "chunk", "classify", "walk", "identity", "payload"))),
        "payload rule module: its bytes are the rules version"),
    **dict.fromkeys(("src/mainframe_rag/ingest/run_ingest.py", "src/mainframe_rag/ingest/bounds.py",
                     *(f"src/mainframe_rag/retrieve/{m}.py" for m in ("query", "rewrite", "split", "filters", "screen"))),
                    "former recipe source, no longer digested (ADR-0019 D1); its citations await their own sweep"),
    "scripts/fetch_bm25_weights.py": "hashed with the pinned BM25 weights",
    **dict.fromkeys(("tests/conftest.py", "tests/ci_shard.py", "scripts/unit_evidence.py",
                     "scripts/prepare_python.py", "scripts/dependency_lock.py", "scripts/agent_doctor.py"),
                    "unit-evidence input"),
    **dict.fromkeys(("scripts/review_tooling.py", "scripts/ci_evidence.py", "scripts/tools/run-task.sh",
                     "scripts/check_hazard_sensitivity.py"), "digested by the review and evidence tooling"),
    "scripts/tools/*-pin.txt": "tool pin record",
    "charts/mainframe-rag/files/openwebui/rating_action.py": "byte copy of the Action pinned by ACTION_SHA256",
    "charts/mainframe-rag/files/openwebui/proxy.nginx.conf": "pinned proxy configuration",
    "charts/mainframe-rag/templates/openwebui-proxy-configmap.yaml": "pinned proxy configuration",
}
# Single lines that must keep their bytes: (path, line pattern, reason).
CITATION_LINES = (
    ("charts/mainframe-rag/templates/_helpers.tpl", r"# Pasted images \(|# The repository rating Action",
     "text that replace removes from the pinned proxy.nginx.conf, so it must equal those lines"),
    ("tests/test_helm_chart_contracts.py", r"# Pasted images \(|# The repository rating Action",
     "pins the _helpers.tpl lines that mirror the pinned proxy.nginx.conf"),
    ("scripts/build_golden_corpus.py", r'^\s+"DOC-03": ',
     "adjudication note written into the golden corpus; the builder rewrites the holdout pin"),
    ("tests/test_license_inventory.py", r"issuecomment-\d+",
     "asserts the approval references the licence inventory records"),
    ("tests/test_review_tooling.py", r"'owner'\), '#\d+'\)",
     "a deferred finding's owner is an issue reference in the review tooling's schema"),
    ("tests/test_devkit_pack_install.py", r"issue #\d+ comment \d+ matches a credential pattern",
     "the issue snapshot tool names the issue it snapshots"),
)


# Client error and log text is a fixed contract: operators, tests and hand-copied
# Splunk searches match it byte for byte, so these exact strings keep their
# citation. Each entry allows that many occurrences in that file only.
FIXED_CONTRACT = "fixed contract: client error or log text"
GUARD = "tests/test_hygiene.py"
CITATION_FIXED: dict[tuple[str, str], int] = {
    ('charts/mainframe-rag/templates/_helpers.tpl',
     'openwebui.enabled=true needs the repository-owned docs Pipe (#1072) at charts/mainframe-rag/files/openwebui/docs_pipe.py; refusing a front end without its only model'): 1,
    ('charts/mainframe-rag/templates/_helpers.tpl',
     "zosRead.enabled=true refused without zosRead.pipeSecret.secretName: the agent reads z/OS only for requests that carry the docs Pipe's secret (ADR-0012 D3(e), #1400). Create the Secret (key pipe-secret) and set it, or keep z/OS reads off (ZOS_READ_ENABLED=false in airgap.env)"): 1,
    ('charts/mainframe-rag/templates/_helpers.tpl',
     'zosRead.enabled=true refused: the docs Pipe this chart ships has no z/OS audit tag (ADR-0012 D3(d)), so reads would be unattributed. z/OS reads need a release whose Pipe carries it (#1397); until then keep z/OS reads off (ZOS_READ_ENABLED=false in airgap.env)'): 1,
    ('scripts/airgap/bootstrap.sh',
     '==> 5. Unpacking the reference docs to ./$DEST_DIR/dist/reference-docs (GH#1174)'): 1,
    ('scripts/airgap/common.sh',
     'OPENWEBUI_ENABLED=true needs the Open WebUI digest recorded in images.txt (currently sha256:PENDING, pending #1073 qualification); record it on the connected host and repack, or opt out with OPENWEBUI_ENABLED=false'): 1,
    ('scripts/airgap/common.sh',
     'rendered $2 manifest must wire QDRANT_API_KEY to secretKeyRef key read-only-api-key (issue #366)'): 1,
    ('scripts/airgap/common.sh',
     'rendered $2 manifest wires QDRANT_API_KEY to the full-access key (issue #366: serving must use read-only-api-key)'): 1,
    ('scripts/airgap/common.sh',
     'rendered $2 manifest wires a read-only Qdrant key into the ingest path (issue #366: ingest must keep api-key)'): 1,
    ('scripts/airgap/deploy.sh',
     "==> Notice: the console Route authenticates any OpenShift user (oauth-proxy --email-domain=*, no SAR); restrict the cohort with the site's approved mechanism (issue #373)"): 1,
    ('scripts/airgap/model_config.py',
     'in-place ingest was retired (#360): alias publication is the only '): 1,
    ('scripts/airgap/model_config.py',
     "requests that carry the docs Pipe's secret (ADR-0012 D3(e), #1400). Create the Secret (key "): 1,
    ('scripts/airgap/operator_keys.py',
     'in-place ingest was retired (#360); alias publication is always on — remove INGEST_ALIAS_PUBLISH'): 1,
    ('scripts/airgap/pack.sh',
     '==> Reference docs (pinned upstream doc sets + project docs; GH#1174)'): 1,
    ('scripts/airgap/validate.sh',
     '    Notice: the console Route authenticates any OpenShift user (oauth-proxy --email-domain=*, no SAR); the cohort restriction is a site decision (issue #373)'): 1,
    ('scripts/airgap/validate.sh',
     '==> 4c. airgap:deploy read-only preflight (issue #1301)'): 1,
    ('scripts/airgap/validate.sh',
     'ingest template wires a read-only Qdrant key into the ingest path (issue #366)'): 1,
    ('scripts/airgap/validate.sh',
     'prod agent template must wire QDRANT_API_KEY to read-only-api-key (issue #366)'): 1,
    ('scripts/airgap/validate.sh',
     'prod agent template wires QDRANT_API_KEY to the full-access key (issue #366)'): 1,
    ('scripts/eval_retrieval.py',
     'exit 2 so a skip cannot read as pass (issue #159)'): 1,
    ('scripts/gate_l1.py',
     'FAIL: {golden_error} (issue #267)'): 1,
    ('scripts/gate_l1.py',
     'and the numbers would not be comparable (issue #267)'): 1,
    ('scripts/gate_l1.py',
     're-record it via `sh scripts/tools/run-task.sh eval:baseline` in a dedicated PR (issue #267)'): 1,
    ('scripts/openwebui/adfs_claims_check.py',
     'tool call may go out with no token (#1088 item 3)'): 1,
    ('scripts/run_local_stack.sh',
     "site-shaped gateway probe failed: the reasoning leg most likely rejects reasoning_effort (the site shape has no argument allow-list); this shape is a candidate venue for plumbing only and is not validated for quality. #1193's argument probe must record the site's actual parameter behavior before any arm is used as a baseline."): 1,
    ('src/mainframe_rag/config.py',
     'in-place ingest was retired (#360): alias publication is the only '): 1,
    ('src/mainframe_rag/eval/miss_triage.py',
     'no selected answer row carries final_hits: the report predates #1191 or was '): 1,
    ('src/mainframe_rag/ingest/placement.py',
     '(snapshot-gated replica/rebuild migration, issue #360) — '): 1,
    ('src/mainframe_rag/ingest/publish.py',
     '(issue #360)'): 3,
    ('src/mainframe_rag/ingest/publish.py',
     '(snapshot-gated replica/rebuild migration, issue #360; '): 1,
    ('src/mainframe_rag/ingest/publish.py',
     'cannot certify an unknown policy (issue #360)'): 1,
    ('src/mainframe_rag/ingest/publish.py',
     'collections — placement unverifiable (issue #360)'): 1,
    ('src/mainframe_rag/ingest/publish.py',
     'configure every expected peer (issue #360)'): 1,
    ('src/mainframe_rag/ingest/publish.py',
     'placement unverifiable (issue #360)'): 1,
    ('src/mainframe_rag/ingest/publish.py',
     'topology (issue #360)'): 2,
    ('src/mainframe_rag/ingest/publish.py',
     'unknown topology (issue #360)'): 1,
    ('src/mainframe_rag/ingest/publish.py',
     '{collection}: placement {verdict.state}: {detail} (issue #360)'): 2,
    ('src/mainframe_rag/ingest/publish.py',
     '{staging}: cluster {cluster.state}: {detail} (issue #360)'): 1,
    ('src/mainframe_rag/ingest/qdrant_io.py',
     'migrate with a snapshot-gated replica operation (issue #360) or '): 1,
    ('tests/test_helm_chart_contracts.py',
     'docs Pipe (#1072)'): 1,
    ('tests/test_helm_chart_contracts.py',
     "for requests that carry the docs Pipe's secret (ADR-0012 D3(e), #1400). Create the Secret (key "): 1,
    ('tests/test_local_stack_sh.py',
     '#1193'): 1,
    ('tests/test_map_values.py',
     "requests that carry the docs Pipe's secret (ADR-0012 D3(e), #1400). Create the Secret (key "): 1,
    ('tests/test_miss_triage.py',
     'predates #1191'): 1,
}


def _citation_spans(line: str) -> list[re.Match[str]]:
    spared = [m.span() for p in NOT_CITATION for m in p.finditer(line)]
    return [m for m in CITATION.finditer(line)
            if not any(a <= m.start() and m.end() <= b for a, b in spared)]


def _citations(line: str) -> list[str]:
    return [m.group() for m in _citation_spans(line)]


def _fixed_cover(line: str, match: re.Match[str], fixed: list[str]) -> tuple[str, int] | None:
    """The longest fixed string occurrence on the line that contains the citation."""
    for text in fixed:
        for occ in re.finditer(re.escape(text), line):
            if occ.start() <= match.start() and match.end() <= occ.end():
                return text, occ.start()
    return None


def _tracked(root: Path, *scope: str) -> list[str]:
    out = subprocess.run(["git", "ls-files", "-z", "--", *scope], cwd=root, check=True, capture_output=True)
    return [p for p in out.stdout.decode().split("\0") if p]


def _citation_violations(root: Path) -> list[str]:
    lines = [(path, re.compile(pattern)) for path, pattern, _ in CITATION_LINES]
    fixed: dict[str, list[str]] = {}
    for path, text in sorted(CITATION_FIXED, key=lambda k: -len(k[1])):
        fixed.setdefault(path, []).append(text)
        fixed.setdefault(GUARD, []).append(text)  # the allow-list itself quotes them
    bad = []
    for path in _tracked(root, *CITATION_SCOPE):
        if any(fnmatch(path, g) for g in (*CITATION_EXCLUDED, *CITATION_PINNED)):
            continue
        try:
            text = (root / path).read_text(encoding="utf-8")
        except (UnicodeDecodeError, FileNotFoundError):
            continue
        used: collections.Counter[str] = collections.Counter()
        for number, line in enumerate(text.splitlines(), 1):
            found = _citation_spans(line)
            if not found or any(p == path and rx.search(line) for p, rx in lines):
                continue
            covers = {m: _fixed_cover(line, m, fixed.get(path, [])) for m in found}
            used.update(text_ for text_, _ in set(filter(None, covers.values())))
            loose = [m.group() for m, cover in covers.items() if cover is None]
            if loose:
                bad.append(f"{path}:{number}: {', '.join(loose)}")
        for key, count in used.items():
            if path != GUARD and count > CITATION_FIXED[(path, key)]:
                bad.append(f"{path}: fixed string occurs {count} times, allowed {CITATION_FIXED[(path, key)]}: {key}")
    return bad


def test_committed_text_cites_no_issue_or_pull_request_numbers():
    assert _citation_violations(ROOT) == []


def test_citation_pattern_separates_citations_from_lookalikes():
    n = "1" + "234"  # built here so this file holds no literal citation
    for text in (f"(#{n})", f"GH#{n} F1", f"issues/{n}", f"pull/{n}", f"issue {n}", f"Issues {n}", f"PR {n}"):
        assert _citations(text), text
    for text in ("${#var}", "x=${#parts[@]}", "--border: #334155;", "--accent: #0284c7;", "--bg: #000000;",
                 "&#8250;_", "&#9679; &#8230;", "refs/pull/3/merge", "/api/v4/projects/7/issues/5/notes", "/api/v4/projects/group%2Fproject/issues/1",
                 "repos/synthetic/repository/issues/3/comments", "Verifier PR 3: approve", "#15", "ADR-0012 D3",
                 "[section 3.10](#310-managing-collections--real-world-ingest)"):
        assert not _citations(text), text


def test_spec_models_cite_no_commits():
    # Broken flags and expected violations describe defects in words (tests/specs/__init__.py).
    sha = re.compile(r"\b(?=[0-9a-f]*[a-f])(?=[0-9a-f]*[0-9])[0-9a-f]{7,40}\b")
    bad = [f"{path}:{n}" for path in _tracked(ROOT, "tests/specs/")
           for n, line in enumerate((ROOT / path).read_text(encoding="utf-8").splitlines(), 1) if sha.search(line)]
    assert bad == []


def test_fixed_strings_spare_only_themselves(tmp_path):
    path, text = next((p, t) for (p, t), n in CITATION_FIXED.items() if p == "scripts/gate_l1.py" and n == 1)
    n = "4" + "321"
    (tmp_path / "scripts").mkdir()
    target = tmp_path / path
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    for body, want in ((f'x = "{text}"\n', []),
                       (f'x = "{text}"\ny = "other (#{n})"\n', [f"{path}:2: #{n}"]),
                       (f'x = "{text}"\ny = "{text}"\n', [f"{path}: fixed string occurs 2 times, allowed 1: {text}"])):
        target.write_text(body, encoding="utf-8")
        subprocess.run(["git", "add", path], cwd=tmp_path, check=True)
        assert _citation_violations(tmp_path) == want


def test_citation_allow_lists_name_tracked_files():
    tracked = _tracked(ROOT)
    for pattern in (*CITATION_PINNED, *(path for path, _, _ in CITATION_LINES)):
        assert any(fnmatch(path, pattern) for path in tracked), pattern
    for (path, text), count in CITATION_FIXED.items():  # a stale fixed string is dropped
        assert (ROOT / path).read_text(encoding="utf-8").count(text) >= count, (path, text)
