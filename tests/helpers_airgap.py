"""Shared hermetic harness for scripts/airgap/*.sh tests.

Share builders, pin behavior: per-script env deltas, stub arms, and
fail-close assertions stay explicit at each call site. Only the
mechanical tree/run/sign/stub plumbing lives here.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

STUB_TOOL = "#!/bin/sh\nexit 0\n"

SYSTEM_DIRS = ("/usr/bin", "/bin")


def system_path(*front: str | os.PathLike[str], system_dirs: tuple[str, ...] = SYSTEM_DIRS) -> str:
    """A narrowed PATH: the `front` directories, then only the system tool directories.

    common.sh needs `python3`; the dev kit image has it only in /opt/app-root/bin,
    so when the system dirs lack it, the test interpreter's dir follows them."""
    dirs = [os.fspath(path) for path in front] + list(system_dirs)
    if shutil.which("python3", path=os.pathsep.join(system_dirs)) is None:
        interpreter = shutil.which("python3")
        if interpreter is not None:
            dirs.append(os.path.dirname(interpreter))
    return os.pathsep.join(dirs)


def set_openwebui_pin(tree: Path, digest: str) -> None:
    """Select an explicit Open WebUI pin state (ADR-0007), independently
    of the production pin, keeping its license record bound to the same state."""
    path = tree / "images.txt"
    updated, count = re.subn(
        r"^(ghcr\.io/yonatan895/qdrant-pdf-rag-openwebui:\S+)[ \t]+\S+$",
        lambda match: f"{match[1]} {digest}", path.read_text(), flags=re.MULTILINE,
    )
    assert count == 1
    path.write_text(updated)
    record = tree / "licenses" / "inventory.json"
    if record.is_file():
        inventory = json.loads(record.read_text())
        for component in inventory["components"]:
            if component["id"] == "image:openwebui":
                component["bind"]["digest"] = digest
        record.write_text(json.dumps(inventory, indent=2, sort_keys=True) + "\n")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def b64(text: str) -> str:
    """Base64 of a synthetic credential (the encoding the launchers read)."""
    return base64.b64encode(text.encode()).decode()


def write_stub(path: Path, content: str) -> Path:
    path.write_text(content)
    path.chmod(0o755)
    return path


def copy_rule_modules(tree: Path) -> None:
    """src/mainframe_rag's rules_version.py and its rule modules, as a release checkout has them."""
    from mainframe_rag.ingest.rules_version import rule_module_paths

    pkg = REPO / "src" / "mainframe_rag"
    for path in (pkg / "ingest" / "rules_version.py", *rule_module_paths()):
        rel = Path(path).relative_to(pkg)
        (tree / "src" / "mainframe_rag" / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(path, tree / "src" / "mainframe_rag" / rel)


def make_bin_tree(tmp_path: Path, scripts: list[str]) -> Path:
    """Create bin/ + scripts/airgap/ and copy the named scripts from the repo."""
    (tmp_path / "bin").mkdir(exist_ok=True)
    (tmp_path / "scripts" / "airgap").mkdir(parents=True, exist_ok=True)
    if any(name in scripts for name in ("deploy.sh", "ingest.sh", "validate.sh", "generations.sh")):
        shutil.copytree(REPO / "charts/mainframe-rag", tmp_path / "charts/mainframe-rag", dirs_exist_ok=True)
    if "deploy.sh" in scripts or "validate.sh" in scripts:
        # legacy_layout.py: the stored-layout preflight runs from both; it holds the live
        # generation to this checkout's extraction-rules version (the rule modules).
        scripts = [*scripts, "check_app_ownership.py", "check_route_exposure.py", "legacy_layout.py"]
        copy_rule_modules(tmp_path)
    if "common.sh" in scripts:
        # resolve_observability evaluates the values mapper's decisions;
        # validate.sh and config.sh invoke config_tool.py and operator_keys.py.
        # release_fact reads MANIFEST.txt and SHA256SUMS through release_facts.py.
        scripts = [*scripts, "model_config.py", "map_values.py", "operator_keys.py", "config_tool.py",
                   "site_eval_arms.py", "tunables.py", "release_facts.py"]
        # site_eval_arms.py loads the arms grammar and allow-list from the package, by path.
        (tmp_path / "src" / "mainframe_rag" / "eval").mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO / "src" / "mainframe_rag" / "eval" / "site_arms.py",
                    tmp_path / "src" / "mainframe_rag" / "eval" / "site_arms.py")
    if "pack.sh" in scripts:
        scripts = [*scripts, "reference_docs.py"]
    if any(name in scripts for name in ("pack.sh", "load.sh", "deploy.sh", "ingest.sh", "generations.sh")):
        scripts = [*scripts, "image_identity.sh", "image_manifest.py"]
    if any(name in scripts for name in ("deploy.sh", "ingest.sh", "generations.sh")):
        scripts = [*scripts, "check_pod_images.py"]
    if "deploy.sh" in scripts:
        scripts = [*scripts, "check_qdrant_render.py"]
    if "deploy.sh" in scripts or "validate.sh" in scripts:
        # The read-only release preflight deploy shares with validate.
        scripts = [*scripts, "preflight.sh", "check_qdrant_volumes.py"]
    if "ingest.sh" in scripts:
        scripts = [*scripts, "check_ingest_patch.py"]
    if any(name in scripts for name in ("ingest.sh", "generations.sh")):
        scripts = [*scripts, "one_shot_job.sh"]
    for f in scripts:
        shutil.copy(REPO / "scripts" / "airgap" / f, tmp_path / "scripts" / "airgap" / f)
    return tmp_path


# A stdlib shadow a group-only change could plant next to a protected script:
# records that it ran, then hands over to the real module.
STDLIB_SHADOW = """\
import os as _os, sys as _sys
with open({marker!r}, "a") as _log:
    _log.write(f"{{__name__}} from {{__file__}}\\n")
_here = _os.path.dirname(_os.path.abspath(__file__))
_saved = _sys.path[:]
_sys.path[:] = [p for p in _saved if _os.path.abspath(p or _os.getcwd()) != _here]
del _sys.modules[__name__]
try:
    import importlib as _importlib
    _sys.modules[__name__] = _importlib.import_module(__name__)
finally:
    _sys.path[:] = _saved
"""


def plant_stdlib_shadows(tree: Path, places: dict[str, tuple[str, ...]], marker: Path, form: str,
                         python: str) -> list[str]:
    """Write a recording shadow of each named stdlib module into each directory.

    `form` is "py" or "pyc" (sourceless, compiled by `python`). Returns paths relative to `tree`."""
    planted = []
    for directory, names in places.items():
        for name in names:
            source = tree / directory / f"{name}.py"
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_text(STDLIB_SHADOW.format(marker=str(marker)))
            if form == "pyc":
                compiled = source.with_suffix(".pyc")
                subprocess.run([python, "-I", "-c", ("import py_compile, sys; "
                                "py_compile.compile(sys.argv[1], cfile=sys.argv[2], doraise=True)"),
                                str(source), str(compiled)], check=True, capture_output=True)
                source.unlink()
                source = compiled
            planted.append(str(source.relative_to(tree)))
    return planted


def copy_chart(tmp_path: Path) -> Path:
    (tmp_path / "charts").mkdir(exist_ok=True)
    dest = tmp_path / "charts" / next(REPO.glob("charts/qdrant-*.tgz")).name
    if not dest.exists():
        shutil.copy(next(REPO.glob("charts/qdrant-*.tgz")), dest)
    return dest


def copy_license_inputs(tmp_path: Path) -> None:
    """Everything scripts/license_inventory.py reads for a pack tree."""
    # Every vendored asset, not a fixed list: the checker binds each file in any
    # src/**/static/vendor directory, so a new vendored file must reach the tree too.
    vendor = sorted(
        p.relative_to(REPO).as_posix()
        for directory in REPO.glob("src/**/static/vendor")
        for p in directory.iterdir()
        if p.is_file()
    )
    notices = sorted(
        p.relative_to(REPO).as_posix()
        for p in (REPO / "licenses").rglob("*")
        if p.is_file() and p.name != "inventory.json"
    )
    for relative in ("licenses/inventory.json", *notices, "scripts/license_inventory.py", "scripts/devkit_key.py",
                     "pyproject.toml", "LICENSE",
                     "LICENSE.qdrant-skills", "NOTICE.qdrant-skills",
                     "LICENSE.mattpocock-skills", "NOTICE.mattpocock-skills",
                     ".agents/mattpocock-skills.sha256",
                     "LICENSE.pstack-skills", "NOTICE.pstack-skills",
                     ".agents/pstack-skills.sha256", "bm25-weights.sha256",
                     "scripts/airgap/reference-docs.json", "scripts/airgap/reference-docs-openshift.paths", *vendor):
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO / relative, target)


def tar_gz(entries: list[tuple[tarfile.TarInfo, bytes | None]]) -> bytes:
    """A gzip tar of exactly these entries; byte-stable (gzip mtime 0) so pins match across calls."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for info, data in entries:
            if data is not None:
                info.size = len(data)
            archive.addfile(info, io.BytesIO(data) if data is not None else None)
    return gzip.compress(buffer.getvalue(), mtime=0)


def tar_file(name: str, data: bytes) -> tuple[tarfile.TarInfo, bytes]:
    info = tarfile.TarInfo(name)
    info.mode = 0o644
    return info, data


def tar_link(name: str, target: str, kind: bytes = tarfile.SYMTYPE) -> tuple[tarfile.TarInfo, None]:
    info = tarfile.TarInfo(name)
    info.type = kind
    info.linkname = target
    return info, None


def reference_docs_member(files: dict[str, bytes] | None = None, extra=()) -> bytes:
    """A reference-docs.tar.gz shaped like the one pack.sh ships:
    regular files under reference-docs/, with INDEX.md and a FILES.sha256 line
    for every other file. ``extra`` entries are appended unlisted."""
    files = dict(files if files is not None else {
        "sets/demo/LICENSE": b"Demo licence text\n",
        "sets/demo/docs/guide.md": b"# Demo guide\n",
        "project/README.md": b"Hello\n",
    })
    files.setdefault("INDEX.md", b"# Offline reference documentation\n")
    files["FILES.sha256"] = "".join(f"{sha256_bytes(data)}  {name}\n" for name, data in sorted(files.items())).encode()
    return tar_gz([tar_file(f"reference-docs/{name}", data) for name, data in sorted(files.items())] + list(extra))


# Two original doc sets for pack trees, shaped like codeload archives.
REFDOCS_FIXTURE_SETS = {
    "demo-guide": {
        "root": "demo-guide-0123abc",
        "files": {"LICENSE": b"MIT License\n\nCopyright (c) fixture authors\n", "docs/index.md": b"# Demo guide\n",
                  "docs/deep/page.md": b"A nested page.\n", "src/code.py": b"print('not docs')\n"},
        "license": "MIT", "license_files": ["LICENSE"], "include": ["docs/**"],
    },
    "demo-site": {
        "root": "demo-site-main",
        "files": {"COPYING": b"BSD 2-Clause fixture licence\n", "content/a.md": b"Site page A.\n",
                  "theme/app.js": b"// not kept\n"},
        "license": "BSD-2-Clause", "license_files": ["COPYING"], "include": ["content/*.md"],
    },
}


def write_reference_docs_fixture(tree: Path) -> Path:
    """Fake pinned doc sets for a pack tree: archives in a sha256-named cache,
    the tree's manifest and matching license records. Returns the cache."""
    from scripts import license_inventory as li

    cache = tree / "refdocs-cache"
    cache.mkdir(exist_ok=True)
    rows = []
    for ident, spec in REFDOCS_FIXTURE_SETS.items():
        data = tar_gz([tar_file(f"{spec['root']}/{name}", body) for name, body in spec["files"].items()])
        digest = sha256_bytes(data)
        (cache / digest).write_bytes(data)
        row = {"id": ident, "component": f"Fixture {ident}", "version": "1.0", "source": f"fixture/{ident}@0123abc",
               "url": f"https://example.invalid/{ident}.tar.gz", "sha256": digest, "license": spec["license"],
               "license_files": spec["license_files"], "include": spec["include"]}
        rows.append(row)
    (tree / "scripts/airgap/reference-docs.json").write_text(json.dumps({"schema_version": 1, "sets": rows}, indent=2) + "\n")
    record = tree / "licenses" / "inventory.json"
    inventory = json.loads(record.read_text())
    inventory["components"] = [c for c in inventory["components"] if c.get("kind") != "reference-docs"]
    for row in rows:
        inventory["components"].append({
            "approval_ref": "fixture", "class": li.expression_class(row["license"]),
            "bind": {"reference_docs": {"set": row["id"], **{k: row[k] for k in ("url", "sha256", "license_files")}}},
            "decision": {"date": "2026-10-31", "disposition": "fixture", "owner": "fixture"},
            "distributed_by_repo": True, "id": f"docs:{row['id']}", "kind": "reference-docs",
            "license_declared": "fixture", "license_spdx": row["license"], "name": row["component"],
            "obligation": "fixture obligation", "ships_in": ["reference-docs.tar.gz"],
            "spdx_basis": "license-file-text", "status": "approved"})
    record.write_text(json.dumps(inventory, indent=2, sort_keys=True) + "\n")
    return cache


def symlink_tools(tmp_path: Path, tools: tuple[str, ...]) -> None:
    for tool in tools:
        src = shutil.which(tool)
        if src and not (tmp_path / "bin" / tool).exists():
            (tmp_path / "bin" / tool).symlink_to(src)


def write_git_identity_stub(tree: Path, sha: str) -> None:
    """Stub HEAD/diff/index-flag git reads for fixtures that claim a packed release:
    common.sh::check_checkout_sha fails closed on an unresolvable checkout.
    Everything else is real git."""
    import shlex

    real = shutil.which("git")
    write_stub(tree / "bin" / "git", f"""#!/bin/sh
# The guard pins its reads with `-C <root> --work-tree=<root>`.
[ "$1" = -C ] && shift 2
case "$1" in --work-tree=*) shift ;; esac
case "$1" in
    rev-parse) [ "$2" = HEAD ] && {{ echo {shlex.quote(sha)}; exit 0; }} ;;
    diff) exit 0 ;;
    ls-files) exit 0 ;;
esac
exec {shlex.quote(real)} "$@"
""")


_MANIFEST_KEY: Path | None = None
_GAP_KEY: Path | None = None


def release_key() -> Path:
    """The throwaway upstream release signing key, one per test process."""
    global _MANIFEST_KEY
    if _MANIFEST_KEY is None:
        import tempfile

        _MANIFEST_KEY = gen_sign_keypair(Path(tempfile.mkdtemp(prefix="manifest-key-")))
    return _MANIFEST_KEY


def gap_release_key() -> Path:
    """The throwaway gap release signing key, one per test process,
    a different key from release_key()."""
    global _GAP_KEY
    if _GAP_KEY is None:
        import tempfile

        _GAP_KEY = gen_sign_keypair(Path(tempfile.mkdtemp(prefix="gap-key-")))
    return _GAP_KEY


def _anchor_of(key: Path) -> Path:
    anchor = key.parent / "trusted-release-signing.pub"
    if not anchor.exists():
        subprocess.run(["openssl", "pkey", "-in", str(key), "-pubout", "-out", str(anchor)],
                       check=True, capture_output=True)
    return anchor


def release_anchor() -> Path:
    """The release trust anchor for release_key(): its public key in a file of
    its own, outside any bundle (what an operator obtains out of band and
    exports as SNEAKERNET_TRUSTED_PUB)."""
    return _anchor_of(release_key())


def gap_release_anchor() -> Path:
    """The gap trust anchor for gap_release_key(), outside any bundle (what an
    operator exports as SNEAKERNET_GAP_TRUSTED_PUB)."""
    return _anchor_of(gap_release_key())


GAP_MANIFEST_LINES = (
    "gap_base: " + "1" * 40 + "\n"
    "gap_issue: GL#1\n"
    "gap_tag: gap-release-1\n"
    "gap_tree: " + "2" * 40 + "\n"
)


def write_signed_manifest(dist: Path, content: str, *, origin: str | None = "upstream",
                          key: Path | None = None, gap_fields: bool = True) -> None:
    """Write dist/MANIFEST.txt plus a real SHA256SUMS/.sig/.pub chain over it.
    `origin` adds the signed `origin:` line (None omits it), `key` replaces the
    upstream key, and `gap_fields` with origin "gap" adds valid gap_* lines."""
    key = key or release_key()
    if origin is not None:
        content = content + ("" if content.endswith("\n") or not content else "\n") + f"origin: {origin}\n"
        if origin == "gap" and gap_fields and "gap_base:" not in content:
            content = content + GAP_MANIFEST_LINES
    dist.mkdir(parents=True, exist_ok=True)
    (dist / "MANIFEST.txt").write_text(content)
    (dist / "SHA256SUMS").write_text(f"{sha256_bytes(content.encode())}  MANIFEST.txt\n")
    (dist / "sneakernet-signing.pub").unlink(missing_ok=True)
    sign_sums(dist, key)



def operator_lane_tool_env(state: Path, base: dict[str, str]) -> tuple[str, dict[str, str]]:
    """(airgap.env text, the site-env values) of the Open WebUI operator lane as its closing
    tool-research step leaves the file: the example, BASE (the lane's edited keys), the
    lane's model lines from the workflow, then what `acceptance.sh operator site-env` and
    `tools-env` print with the lane's state directory STATE. The lane's `prepare` writes
    the IdP CA the site lines name; here it is any certificate that loads. The gateway CA
    ConfigMap line is left out: the stub clusters hold none, and the lane's earlier deploys
    read the real one."""
    lane = {"KIND_NAME": "gapbox", "APP_NS": base["NAMESPACE"], "OWUI_STATE": str(state),
            "KUBECTL": str(state / "no-kubectl")}
    printed = [
        subprocess.run(["sh", str(REPO / "scripts/openwebui/acceptance.sh"), "operator", name], check=True,
                       capture_output=True, text=True, env={**os.environ, **lane}).stdout
        for name in ("site-env", "tools-env")
    ]
    workflow = (REPO / ".github/workflows/e2e.yml").read_text()
    models = re.search(r"\n +else\n +cat >> airgap\.env <<'EOF'\n(.*?)\n +EOF\n", workflow, re.DOTALL)
    assert models, "the lane's model lines moved"
    site = dict(line.split("=", 1) for line in printed[0].splitlines())
    ca_file = Path(site["OPENWEBUI_IDP_CA_FILE"])
    assert ca_file == state / "pki" / "ca.crt"
    ca_file.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=lane-idp-ca",
                    "-keyout", str(state / "pki" / "ca.key"), "-out", str(ca_file)], check=True, capture_output=True)
    text = (
        (REPO / "airgap.env.example").read_text()
        + "".join(f"{key}={value}\n" for key, value in base.items())
        + "".join(line.strip() + "\n" for line in models.group(1).splitlines() if "GATEWAY_CA_CONFIGMAP" not in line)
        + "".join(printed)
    )
    return text, site


def connected_checkout(env: dict, explicit=()) -> dict:
    """Set AIRGAP_UNVERIFIED_CHECKOUT=1 + CI_REHEARSAL=1 on a live fixture: plain-copy
    trees are not signed releases and would be refused first. Dry-run gets
    nothing; keys named in `explicit` keep the caller's choice."""
    dryrun = env.get("AIRGAP_DRYRUN", "").lower() in ("1", "true", "yes")
    if not dryrun:
        for key in ("AIRGAP_UNVERIFIED_CHECKOUT", "CI_REHEARSAL"):
            if key not in explicit:
                env[key] = "1"
    return env


def run_sh(script: Path, env: dict, cwd: Path):
    return subprocess.run(['sh', str(script)], capture_output=True, text=True, env=env, cwd=cwd, check=False)


def gen_sign_keypair(artdir: Path, key_name: str = "signing.key") -> Path:
    key = artdir / key_name
    subprocess.run(
        ["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048",
         "-out", str(key)],
        check=True,
        capture_output=True,
    )
    return key


def sign_sums(artdir: Path, key: Path | None = None) -> None:
    key = key or (artdir / "signing.key")
    if not (artdir / "sneakernet-signing.pub").exists():
        subprocess.run(
            ["openssl", "pkey", "-in", str(key), "-pubout",
             "-out", str(artdir / "sneakernet-signing.pub")],
            check=True,
            capture_output=True,
        )
    subprocess.run(
        ["openssl", "dgst", "-sha256", "-sign", str(key),
         "-out", str(artdir / "SHA256SUMS.sig"), str(artdir / "SHA256SUMS")],
        check=True,
        capture_output=True,
    )


def gen_other_pub(tmp_path: Path, name: str = "other") -> Path:
    other = tmp_path / f"{name}.key"
    subprocess.run(
        ["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048",
         "-out", str(other)],
        check=True,
        capture_output=True,
    )
    pub = tmp_path / f"{name}.pub"
    subprocess.run(
        ["openssl", "pkey", "-in", str(other), "-pubout", "-out", str(pub)],
        check=True,
        capture_output=True,
    )
    return pub


def skopeo_stub(digest_char: str, materialize: bool = False) -> str:
    """Canned `inspect` digest + optional oci-archive materialization (pack.sh "pulls" into tars)."""
    digest = "sha256:" + digest_char * 64
    materialize_arm = ""
    if materialize:
        materialize_arm = """for arg in "$@"; do
  case "$arg" in
    oci-archive:*)
      dest="${arg#oci-archive:}"
      mkdir -p "$(dirname "$dest")"
      printf 'stub-image-tar\\n' > "$dest"
      ;;
  esac
done
"""
    return f"""#!/bin/sh
if [ "$1" = "inspect" ]; then
  printf '{digest}\\n'
  printf '%s\\n' "$@" >> "$SKOPEO_LOG"
  exit 0
fi
{materialize_arm}printf '%s\\n' "$@" >> "$SKOPEO_LOG"
exit 0
"""


def assert_no_placeholders(text: str) -> None:
    assert "__" not in text


def assert_pull_secret_wired(rendered: str, name: str) -> None:
    assert re.search(f'^([ ]*)imagePullSecrets:\\n\\1  - name: {re.escape(name)}$', rendered, re.MULTILINE)


def install_rendering_helm(tree: Path) -> None:
    """Use real Helm for rendering, record rather than execute live mutations."""
    import shlex

    helm = shutil.which('helm')
    if not helm:
        raise RuntimeError('pinned Helm is required for deployment render tests')
    shutil.copytree(REPO / 'charts/mainframe-rag', tree / 'charts/mainframe-rag', dirs_exist_ok=True)
    write_stub(tree / 'bin/helm', '''#!/bin/sh
if [ -n "${HELM_LOG:-}" ]; then printf '%s\\n' "$@" >> "$HELM_LOG"; fi
case "$1" in
    template|lint|version) exec ''' + shlex.quote(helm) + ''' "$@" ;;
    upgrade) exit 0 ;;
    *) exit 2 ;;
esac
''')


def rendered_container(rendered: str, name: str) -> dict:
    import yaml

    for doc in yaml.safe_load_all(rendered):
        if doc and doc.get('kind') in ('Deployment', 'Job'):
            for container in doc['spec']['template']['spec']['containers']:
                if container['name'] == name:
                    return container
    raise AssertionError(f'container {name} missing from rendered resources')


def rendered_env(rendered: str, name: str) -> dict:
    return {entry['name']: entry.get('value', entry.get('valueFrom'))
            for entry in rendered_container(rendered, name)['env']}


class FakeHttpServer:
    """Loopback HTTP server for trace-backend and Qdrant tests; records every request.

    `respond(request) -> (status, json_body)`; request has method, path, query, headers, body."""

    def __init__(self, respond):
        import http.server
        import threading
        from urllib.parse import parse_qs, urlsplit

        self.requests: list[dict] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _handle(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                parts = urlsplit(self.path)
                request = {
                    "method": self.command, "path": parts.path, "query": parse_qs(parts.query),
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": json.loads(raw) if raw else None,
                }
                outer.requests.append(request)
                status, body = respond(request)
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PUT = do_DELETE = _handle

            def log_message(self, *args):
                pass

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        # shutdown() waits for the next poll (default every 0.5 s); poll often so close() is quick.
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.01},
                                        daemon=True)
        self._thread.start()

    def close(self):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


class FakeQdrant:
    """In-memory Qdrant REST fake matching observed 1.19 behaviour: `exists` is true for
    aliases too; `DELETE` of an absent/alias name answers `result: false`; absent reads 404;
    snapshot listings vanish with the collection. Writes need the writer key.
    `faults` maps `"<op>[:<collection>]"` to a count of upcoming HTTP 500s (a crash there);
    `bad_snapshots` lists collections whose snapshot listing omits the checksum."""

    READ_KEY = "reader-key-0123456789abcdef"
    WRITE_KEY = "writer-key-fedcba9876543210"
    WRITE_OPS = frozenset({"create", "index", "upsert", "delete", "snapshot_create", "aliases_update"})

    def __init__(self):
        self.collections: dict[str, dict] = {}
        self.aliases: dict[str, str] = {}
        self.faults: dict[str, int] = {}
        self.bad_snapshots: set[str] = set()
        # collection -> callable(fake) run inside its next snapshot create
        # (a concurrent write while the snapshot is taken).
        self.on_snapshot: dict[str, object] = {}
        self.ops: list[str] = []
        self._snap = 0
        self.server = FakeHttpServer(self.respond)
        self.url = self.server.url

    def close(self):
        self.server.close()

    # -- fixtures --------------------------------------------------------
    def add_snapshot(self, name, *, points, label="stale"):
        """A snapshot file already listed for `name` (an older backup, or one
        left by an earlier incarnation): valid size and checksum."""
        entry = {"name": f"{name}-{label}-2026-10-01.snapshot", "creation_time": "2026-10-01T00:00:00",
                 "size": 4096 + points, "checksum": hashlib.sha256(f"{name}{label}".encode()).hexdigest()}
        self.collections[name]["snapshots"].append(entry)
        return entry

    def add_collection(self, name, points, *, size=4, schema=None):
        self.collections[name] = {
            "config": {"params": {"vectors": {"dense": {"size": size, "distance": "Cosine"}},
                                  "sparse_vectors": {"bm25": {"modifier": "idf"}},
                                  "shard_number": 1, "replication_factor": 1,
                                  "write_consistency_factor": 1, "on_disk_payload": True},
                       "hnsw_config": {"m": 16, "ef_construct": 100}, "quantization_config": None},
            "payload_schema": dict(schema or {}),
            "points": {str(p["id"]): json.loads(json.dumps(p)) for p in points},
            "snapshots": [],
        }

    def ids(self, name):
        return sorted(self.collections[name]["points"])

    # -- server ----------------------------------------------------------
    def _fault(self, label):
        for key in (label, label.split(":", 1)[0]):
            if self.faults.get(key, 0) > 0:
                self.faults[key] -= 1
                return True
        return False

    def respond(self, request):
        method, path = request["method"], request["path"]
        parts = [p for p in path.split("/") if p]
        body = request["body"] or {}
        op, name = self._route(method, parts)
        self.ops.append(f"{op}:{name}" if name else op)
        key = request["headers"].get("api-key")
        if key not in (self.READ_KEY, self.WRITE_KEY):
            return 401, {"status": {"error": "Must provide an API key"}}
        if op in self.WRITE_OPS and key != self.WRITE_KEY:
            return 403, {"status": {"error": "read-only key"}}
        if self._fault(f"{op}:{name}" if name else op):
            return 500, {"status": {"error": "injected"}}
        coll = self.collections.get(name) if name else None
        ok = lambda result: (200, {"result": result, "status": "ok"})
        missing = (404, {"status": {"error": f"Collection `{name}` doesn't exist!"}})
        if op == "aliases_get":
            return ok({"aliases": [{"alias_name": a, "collection_name": c} for a, c in self.aliases.items()]})
        if op == "aliases_update":
            for action in body.get("actions", []):
                if "delete_alias" in action:
                    self.aliases.pop(action["delete_alias"]["alias_name"], None)
                if "create_alias" in action:
                    spec = action["create_alias"]
                    if spec["collection_name"] not in self.collections:
                        return 404, {"status": {"error": "target missing"}}
                    self.aliases[spec["alias_name"]] = spec["collection_name"]
            return ok(True)
        if op == "exists":
            return ok({"exists": name in self.collections or name in self.aliases})
        if op == "delete":
            if name in self.collections:
                del self.collections[name]
                return ok(True)
            return ok(False)
        if op == "create":
            if name in self.collections or name in self.aliases:
                return 409, {"status": {"error": "exists"}}
            self.collections[name] = {"config": {"params": {k: body.get(k) for k in (
                "vectors", "sparse_vectors", "shard_number", "replication_factor",
                "write_consistency_factor", "on_disk_payload")},
                "hnsw_config": body.get("hnsw_config"), "quantization_config": body.get("quantization_config")},
                "payload_schema": {}, "points": {}, "snapshots": []}
            return ok(True)
        if coll is None:
            return missing
        if op == "info":
            return ok({"status": "green", "points_count": len(coll["points"]),
                       "config": coll["config"], "payload_schema": coll["payload_schema"]})
        if op == "index":
            schema = body["field_schema"]
            coll["payload_schema"][body["field_name"]] = (
                {"data_type": schema} if isinstance(schema, str) else {"data_type": schema["type"], "params": schema})
            return ok({"status": "completed"})
        if op == "upsert":
            for point in body["points"]:
                coll["points"][str(point["id"])] = json.loads(json.dumps(point))
            return ok({"status": "completed"})
        if op == "retrieve":
            found = [self._out(coll["points"][str(i)], True) for i in body["ids"] if str(i) in coll["points"]]
            return ok(found)
        if op == "scroll":
            ordered = sorted(coll["points"])
            start = ordered.index(str(body["offset"])) if "offset" in body else 0
            page = ordered[start:start + body.get("limit", 10)]
            following = ordered[start + len(page)] if start + len(page) < len(ordered) else None
            with_data = body.get("with_vector") or body.get("with_payload")
            return ok({"points": [self._out(coll["points"][i], with_data) for i in page],
                       "next_page_offset": following})
        if op == "snapshot_list":
            listed = [dict(s) for s in coll["snapshots"]]
            if name in self.bad_snapshots:
                for entry in listed:
                    entry["checksum"] = None
            return ok(listed)
        if op == "snapshot_create":
            hook = self.on_snapshot.pop(name, None)
            if hook is not None:
                hook(self)
            self._snap += 1
            entry = {"name": f"{name}-peer-2026-10-27-{self._snap:02d}.snapshot",
                     "creation_time": f"2026-10-27T00:00:{self._snap:02d}",
                     "size": 4096 + len(coll["points"]),
                     "checksum": hashlib.sha256(f"{name}{self._snap}".encode()).hexdigest()}
            coll["snapshots"].append(entry)
            return ok(dict(entry))
        return 400, {"status": {"error": f"unsupported {method} {path}"}}

    @staticmethod
    def _out(point, with_data):
        if with_data:
            return json.loads(json.dumps(point))
        return {"id": point["id"]}

    @staticmethod
    def _route(method, parts):
        if parts == ["aliases"] and method == "GET":
            return "aliases_get", ""
        if parts == ["collections", "aliases"] and method == "POST":
            return "aliases_update", ""
        if len(parts) < 2 or parts[0] != "collections":
            return "unknown", ""
        name, rest = parts[1], parts[2:]
        table = {
            ("GET", ()): "info", ("PUT", ()): "create", ("DELETE", ()): "delete",
            ("GET", ("exists",)): "exists", ("PUT", ("index",)): "index",
            ("PUT", ("points",)): "upsert", ("POST", ("points",)): "retrieve",
            ("POST", ("points", "scroll")): "scroll",
            ("GET", ("snapshots",)): "snapshot_list", ("POST", ("snapshots",)): "snapshot_create",
        }
        return table.get((method, tuple(rest)), "unknown"), name


# Operator keys release d53595e honoured that later releases refuse.
# Values are distinctive sentinels so a leak into any output is detectable.
RETIRED_ENV_KEYS = (
    "REGISTRY_INTERNAL",
    "OPENSHIFT_NAMESPACE",
    "VLLM_BASE_URL",
    "JAEGER_ENABLED",
    "JAEGER_QUERY_URL",
)
RETIRED_ENV_VALUES = {key: f"sentinel-{key.lower().replace('_', '-')}" for key in RETIRED_ENV_KEYS}

# An airgap.env shaped like d53595e's example after an operator filled it in:
# every legacy key uncommented next to keys that are still current.
D53595E_SHAPED_ENV = """\
INTERNAL_REGISTRY=registry.example.internal/mainframe-rag
REGISTRY_INTERNAL=sentinel-registry-internal
NAMESPACE=mainframe-rag              # legacy alias: OPENSHIFT_NAMESPACE
OPENSHIFT_NAMESPACE=sentinel-openshift-namespace
GATEWAY_BASE_URL=https://sample-api/v1
VLLM_BASE_URL=sentinel-vllm-base-url
JAEGER_ENABLED=false
JAEGER_QUERY_URL=sentinel-jaeger-query-url
INGEST_ALIAS_PUBLISH=true
"""


# The fixed refusal for the retired console switch (ADR-0018 D4): any non-empty
# value, false included, stops the stage before any cluster call.
UI_ENABLED_RETIRED_LINE = (
    "  UI_ENABLED (retired in 8a5e606): remove it; the operator console was removed "
    "and Open WebUI is the only front end"
)


def retired_keys_listed(stderr: str) -> list[str]:
    """Keys named in the refusal, read from its fixed one-key-per-line layout."""
    return re.findall(r"(?m)^  ([A-Z][A-Z0-9_]+) \(retired in ", stderr)


# --- gap release stage fixtures (rehearsal / promotion) -----------------------

GAP_TOOLS = ("release.py", "allowlist.py", "sign_vault.py", "image_layers.py")


def copy_gap_tools(tree: Path) -> None:
    """Every release workspace ships scripts/gap/: the deploy-path rehearsal guard
    runs the workspace's own release.py."""
    (tree / "scripts" / "gap").mkdir(parents=True, exist_ok=True)
    for name in GAP_TOOLS:
        shutil.copy(REPO / "scripts" / "gap" / name, tree / "scripts" / "gap" / name)


def installed_workspace(root: Path, env_text: str, manifest_text: str = "") -> Path:
    """The installed (live) release's workspace as rehearse-check resolves it: the
    shipped common.sh, its own untracked airgap.env and its packed MANIFEST."""
    ws = root / "installed"
    (ws / "scripts" / "airgap").mkdir(parents=True, exist_ok=True)
    shutil.copy(REPO / "scripts" / "airgap" / "common.sh", ws / "scripts" / "airgap" / "common.sh")
    (ws / "airgap.env").write_text(env_text)
    (ws / "dist").mkdir(exist_ok=True)
    (ws / "dist" / "MANIFEST.txt").write_text(manifest_text or "sha: " + "0" * 40 + "\n")
    return ws


def release_identity(bundle_dir: Path) -> str:
    """The gap release identity the record states: the sha256 of the signed SHA256SUMS."""
    return sha256_bytes((bundle_dir / "SHA256SUMS").read_bytes())


def record_gap_promotion(tree: Path, identity: str, namespace: str, registry: str) -> None:
    """Record a promotion of `tree` the way a successful promotion deploy does (common.sh
    markers, path/inode, NAMESPACE, INTERNAL_REGISTRY), for suites that cannot run deploy.sh."""
    probe = tree / "scripts" / "airgap" / "record-promotion-probe.sh"
    probe.write_text('. "$(dirname -- "$0")/common.sh"\n'
                     '_record_gap_promotion "$(_gap_promotion_text "$1")"\n')
    env = {"PATH": system_path(tree / "bin"), "NAMESPACE": namespace, "INTERNAL_REGISTRY": registry}
    try:
        r = subprocess.run(["sh", str(probe), identity], capture_output=True, text=True, env=env, cwd=tree,
                           check=False)
    finally:
        probe.unlink()
    assert r.returncode == 0, r.stdout + r.stderr
    assert (tree / "dist" / "gap-promotion.txt").is_file()


# A stop that reaches a just-started child before it has run any of its own code:
# the child still has its parent's caught TERM handler then, and dash drops a
# signal taken there when it resets that handler. This preload holds one shell
# child inside fork() until a signal has arrived (at most 5 s) and half a second
# more, so the stop lands in that window. Which child: with HOLD_AFTER_TRAP set,
# each shell's first child after each TERM trap; with HOLD_ARM naming a file, the
# next child of the shell that finds the file (and removes it). With HOLD_PARENT set,
# the shell itself is held instead, after that fork and until a signal (at most 5 s):
# its stop then lands before it has stored the child's pid. HOLD_STARTED is touched
# when a hold begins, HOLD_PROOF when a signal ended one.
HOLD_NEW_CHILD_C = r"""
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

extern char *program_invocation_short_name;
static int armed;

static int is_shell(void) {
    const char *name = program_invocation_short_name;
    return !strcmp(name, "sh") || !strcmp(name, "dash") || !strcmp(name, "bash");
}

static void touch(const char *variable) {
    const char *path = getenv(variable);
    if (path)
        close(open(path, O_WRONLY | O_CREAT | O_APPEND, 0600));
}

int sigaction(int sig, const struct sigaction *act, struct sigaction *old) {
    int (*real)(int, const struct sigaction *, struct sigaction *) =
        (int (*)(int, const struct sigaction *, struct sigaction *))dlsym(RTLD_NEXT, "sigaction");
    if (sig == SIGTERM && act && act->sa_handler != SIG_DFL && act->sa_handler != SIG_IGN
            && is_shell() && getenv("HOLD_AFTER_TRAP"))
        armed = 1;
    return real(sig, act, old);
}

pid_t fork(void) {
    pid_t (*real)(void) = (pid_t (*)(void))dlsym(RTLD_NEXT, "fork");
    const char *arm = getenv("HOLD_ARM");
    int hold = armed;
    armed = 0;
    if (arm && is_shell() && unlink(arm) == 0)
        hold = 1;
    pid_t pid = real();
    int parent = getenv("HOLD_PARENT") != NULL;
    if (hold && pid >= 0 && (pid == 0) != parent) {
        struct timespec first = {5, 0}, more = {0, 500000000};
        touch("HOLD_STARTED");
        if (nanosleep(&first, NULL) == -1 && errno == EINTR) {
            touch("HOLD_PROOF");
            while (!parent && nanosleep(&more, &more) == -1 && errno == EINTR)
                ;
        }
    }
    return pid;
}
"""


def hold_preload(directory: Path) -> Path:
    """Builds HOLD_NEW_CHILD_C into `directory`. Needs a C compiler and `sh` being dash (the
    only shell the hold places the window for); tests using it are collected only where both
    exist and always on GitHub (helpers_posix_shells.fork_window_proof), so a missing one fails."""
    cc = shutil.which("cc")
    sh = shutil.which("sh", path=system_path())
    assert cc is not None, "the fork-window preload needs a C compiler (cc)"
    assert sh is not None and os.path.realpath(sh).endswith("/dash"), "the fork-window preload needs sh to be dash"
    source = directory / "hold-new-child.c"
    source.write_text(HOLD_NEW_CHILD_C)
    library = directory / "hold-new-child.so"
    subprocess.run([cc, "-shared", "-fPIC", "-o", str(library), str(source), "-ldl"],
                   check=True, capture_output=True)
    return library


def session_processes(sid: int) -> list[int]:
    """Pids still in session `sid` (not zombies), from /proc."""
    alive = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/stat") as stat:
                fields = stat.read().rsplit(")", 1)[1].split()
        except OSError:
            continue
        if int(fields[3]) == sid and fields[0] != "Z":
            alive.append(int(entry))
    return alive
