"""Task runner-boundary contracts for issue #402 (D-gate: final Task-only interface).

Exercises the ACTUAL pinned Task binary against the migrated Taskfiles with
inert process-boundary recorders in temporary workspaces. Expectations below
are hardcoded (independent of the YAML under test); the YAML is the
implementation, the recorder log is the evidence.

Make/Task parity and historical-pre-402 suites were retired with the Makefile
shim at the D-gate; the old→new map lives in docs/task-runner.md#inventory.

Needs a provisioned Task binary (scripts/tools/install-task.sh): TASK_BIN,
then .tools/bin/task, then PATH `task`, with `task --version` matching
scripts/tools/task-pin.txt. Without it these tests SKIP, unless
TASK_CONTRACTS_REQUIRE_RUNNER=1 is set (designated CI lane), where a missing
or mismatched binary FAILS instead of passing silently.

Hermetic: no venv installs, no Docker/GPU/model/cluster, no network, no
private config. Only stdlib (runnable with the system interpreter).
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from typing import ClassVar

from tests.helpers_simulator import prepare_simulator

REPO = Path(__file__).resolve().parents[1]
PIN_VERSION = ""
for _line in (REPO / "scripts/tools/task-pin.txt").read_text(encoding="utf-8").splitlines():
    if _line.startswith("version:"):
        PIN_VERSION = _line.split(":", 1)[1].strip().lstrip("v")
REQUIRE_RUNNER = os.environ.get("TASK_CONTRACTS_REQUIRE_RUNNER") == "1"

# Environment keys the recorders capture per invocation. Deliberately an
# allowlist (never the whole environment): failure output must not leak
# unrelated caller configuration, let alone secret-bearing variables.
# Defined once: the shell-embedded recorders below are generated from this
# tuple, so the logged set cannot drift between copies.
LOGGED_ENV_KEYS = ("EMBED_MODE", "VENUE", "PYTHONPATH", "LLM_STREAM", "UI_ENABLED",
                   "ROLE", "MODEL", "SERVED_NAME", "CONTAINER_NAME", "PORT", "BUDGET_PROFILE", "BUDGET_PYTHON",
                   "GATEWAY_PORT", "GATEWAY_PROBE_MAX_TOKENS", "CORPUS_DIR", "LOCAL_INGEST_PROGRESS", "LOCAL_INGEST_REINGEST", "LOCAL_AGENT_PORT", "O2_PORT",
                   "SIM_CONTAINER", "SIM_PORT",
                   "GPU_MEM", "MAX_LEN", "SEQS", "LOCAL_STACK_DRYRUN",
                   "LLM_MAX_MODEL_LEN", "LLM_REASONING_EFFORT_COMPLEX",
                   "OWUI_STATE", "KIND_NAME", "APP_NS")

# Python tuple literal rendered into the shell recorders below.
_LOGGED_KEYS_LITERAL = "(" + ", ".join(f'"{key}"' for key in LOGGED_ENV_KEYS) + ",)"

RECORDER = """#!/bin/sh
# Inert boundary recorder: appends one JSON line per invocation, then exits
# with $RECORDER_EXIT (default 0). Never touches the network or services.
python3 - "$RECORDER_LOG" "$RECORDER_TAG" "$@" <<'PYEOF'
import json, os, sys
log, tag, argv = sys.argv[1], sys.argv[2], sys.argv[3:]
keys = __LOGGED_ENV_KEYS__
with open(log, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"tag": tag, "argv": argv, "cwd": os.getcwd(),
                         "env": {k: os.environ.get(k) for k in keys}}) + "\\n")
PYEOF
exit "${RECORDER_EXIT:-0}"
""".replace("__LOGGED_ENV_KEYS__", _LOGGED_KEYS_LITERAL)

VENV_FAKE = """#!/bin/sh
# Fake .venv interpreter: answers `-V` from $FAKE_PY_VERSION without logging
# (status probes stay observable through rebuild/skip behavior), records all
# real preparation invocations as JSON. Does not implement artifact semantics.
if [ "$1" = "-V" ]; then echo "${FAKE_PY_VERSION:-Python 3.14.5}"; exit 0; fi
python3 - "$RECORDER_LOG" "venv-python" "$@" <<'PYEOF'
import json, os, sys
log, tag, argv = sys.argv[1], sys.argv[2], sys.argv[3:]
keys = __LOGGED_ENV_KEYS__
with open(log, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"tag": tag, "argv": argv, "cwd": os.getcwd(),
                         "env": {k: os.environ.get(k) for k in keys}}) + "\\n")
ret = int(os.environ.get("RECORDER_EXIT", "0"))
if ret != 0:
    sys.exit(ret)
PYEOF
exit "${RECORDER_EXIT:-0}"
""".replace("__LOGGED_ENV_KEYS__", _LOGGED_KEYS_LITERAL)


def find_task() -> str | None:
    candidates: list[str] = []
    env_bin = os.environ.get("TASK_BIN")
    if env_bin:
        candidates.append(env_bin)
    candidates.append(str(REPO / ".tools/bin/task"))
    which = shutil.which("task")
    if which:
        candidates.append(which)
    for candidate in candidates:
        try:
            proc = subprocess.run(
                [candidate, "--version"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                timeout=15, check=False, text=True,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if proc.returncode == 0 and proc.stdout.strip() == PIN_VERSION:
            return candidate
    return None


class TaskContractsTests(unittest.TestCase):
    def setUp(self):
        self.task_bin = find_task()
        if self.task_bin is None:
            if REQUIRE_RUNNER:
                self.fail(
                    f"pinned Task v{PIN_VERSION} unavailable "
                    "(TASK_BIN, .tools/bin/task, PATH); required lane must fail, not skip"
                )
            self.skipTest(f"pinned Task v{PIN_VERSION} not provisioned; see scripts/tools/install-task.sh")
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        shutil.copy(REPO / "Taskfile.yml", self.root / "Taskfile.yml")
        shutil.copytree(REPO / "taskfiles", self.root / "taskfiles")
        (self.root / "scripts").mkdir()
        shutil.copy(REPO / "scripts/local_lane_budget.sh", self.root / "scripts")
        self.log = self.root / "calls.jsonl"

    def run_task(self, *args: str, cwd: Path | None = None, extra_env: dict | None = None) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        env.pop("TASK_BIN", None)
        # An exported value overrides a task's `env:` binding, so an ambient
        # PYTHONPATH (worktree setups) would mask the bound one asserted here (#789).
        env.pop("PYTHONPATH", None)
        # Mirror the documented session-local setup (install script prints the
        # export): the pinned binary's directory leads PATH so nested
        # `task --list` discovery resolves to the same verified runner.
        env["PATH"] = os.path.dirname(self.task_bin) + os.pathsep + env.get("PATH", "")
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [self.task_bin, "--taskfile", str(self.root / "Taskfile.yml"),
             "--dir", str(cwd or self.root), *args],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            timeout=60, check=False, text=True, env=env, cwd=str(cwd or self.root),
        )

    def reset_log(self) -> None:
        self.log.unlink(missing_ok=True)

    def calls(self) -> list[dict]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines() if line.strip()]

    def make_recorder(self, path: Path, tag: str = "PYREC", exit_code: int = 0,
                        fail_on: tuple = ()) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        text = RECORDER
        if fail_on:
            cases = "".join(f'        *"{token}"*) exit 3;;\n' for token in fail_on)
            text = text.replace('exit "${RECORDER_EXIT:-0}"\n',
                                'case " $* " in\n' + cases + 'esac\nexit "${RECORDER_EXIT:-0}"\n', 1)
        path.write_text(text, encoding="utf-8")
        path.chmod(0o755)
        self.recorder_env = {
            "RECORDER_LOG": str(self.log),
            "RECORDER_TAG": tag,
            "RECORDER_EXIT": str(exit_code),
        }

    def make_venv_fake(self, version: str = "Python 3.14.5") -> None:
        """Fake .venv interpreter with a controllable `-V` identity string."""
        path = self.root / ".venv/bin/python"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(VENV_FAKE, encoding="utf-8")
        path.chmod(0o755)
        self.recorder_env = {
            "RECORDER_LOG": str(self.log),
            "RECORDER_TAG": "venv-python",
            "RECORDER_EXIT": "0",
            "FAKE_PY_VERSION": version,
        }

    def make_tool_recorder(self, name: str) -> None:
        """Fake `helm`/`docker` on a workspace-local bin dir (argv recorded)."""
        bindir = self.root / "bin"
        bindir.mkdir(parents=True, exist_ok=True)
        path = bindir / name
        path.write_text(RECORDER.replace('"$RECORDER_TAG"', f'"tool-{name}"'), encoding="utf-8")
        path.chmod(0o755)

    def make_script_recorder(self, name: str) -> None:
        """Stand-in owner script (e.g. run_local_stack.sh) logging argv+env."""
        path = self.root / "scripts" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(RECORDER.replace('"$RECORDER_TAG"', f'"script-{name}"'), encoding="utf-8")
        path.chmod(0o755)

    def copy_repo_script(self, name: str) -> None:
        """Use the shipped script (tests the real artifact, not a copy)."""
        dest = self.root / "scripts" / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO / "scripts" / name, dest)
        dest.chmod(0o755)

    def make_airgap_fixtures(self, file_env: dict | None = None) -> None:
        """Real common.sh (precedence under test) + fixture airgap.env."""
        airgap = self.root / "scripts/airgap"
        airgap.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO / "scripts/airgap/common.sh", airgap / "common.sh")
        lines = [f"{k}={v}" for k, v in (file_env or {}).items()]
        (self.root / "airgap.env").write_text("\n".join(lines) + "\n" if lines else "",
                                              encoding="utf-8")

    def make_airgap_stage_double(self, name: str = "deploy.sh") -> None:
        """Deploy/pipeline double: real precedence, inert stage, logs resolved keys."""
        airgap = self.root / "scripts/airgap"
        airgap.mkdir(parents=True, exist_ok=True)
        (airgap / name).write_text(
            '#!/bin/sh\n'
            '# Test double for scripts/airgap/<stage>.sh: sources the shipped\n'
            '# common.sh (precedence under test), then records resolved values.\n'
            '. "$(dirname "$0")/common.sh"\n'
            'python3 - "$@" <<\'PYEOF\'\n'
            'import json, os, sys\n'
            'keys = ("INTERNAL_REGISTRY", "NAMESPACE", "EMBED_MODE", "CORPUS_PVC",\n'
            '        "AIRGAP_DRYRUN", "IMAGE_SHA", "STORAGE_CLASS", "QUERY", "AIRGAP_ENV",\n'
            '        "OPENWEBUI_ENABLED", "OPENWEBUI_SECRET", "OPENWEBUI_HOST",\n'
            '        "OPENWEBUI_OIDC_PROVIDER_URL", "OPENWEBUI_OIDC_CLIENT_ID",\n'
            '        "OPENWEBUI_OIDC_ALLOWED_ROLES", "OPENWEBUI_OIDC_ADMIN_ROLES",\n'
            '        "OPENWEBUI_IDP_EGRESS_CIDRS", "ROUTE_DESTINATION_CA_FILE")\n'
            'with open(os.environ["RECORDER_LOG"], "a") as fh:\n'
            '    fh.write(json.dumps({"tag": "airgap-stage", "argv": sys.argv[1:],\n'
            '                         "cwd": os.getcwd(),\n'
            '                         "resolved": {k: os.environ.get(k) for k in keys}}) + "\\n")\n'
            'PYEOF\n',
            encoding="utf-8")
        (airgap / name).chmod(0o755)

    def airgap_calls(self) -> list[dict]:
        return [c for c in self.calls() if c.get("tag") == "airgap-stage"]

    def tool_env(self) -> dict:
        """Recorder env plus workspace bin dir leading PATH (task dir kept)."""
        env = dict(self.recorder_env)
        env["PATH"] = os.pathsep.join([
            str(self.root / "bin"),
            os.path.dirname(self.task_bin),
            os.environ.get("PATH", ""),
        ])
        return env

    def make_artifact_fixtures(self) -> None:
        """Minimal inputs the artifact tasks fingerprint (content inert)."""
        import hashlib
        self.copy_repo_script("dependency_lock.py")
        wheel_digest = hashlib.sha256(b"fake-wheel-content\n").hexdigest()
        requirement = f"fake-pkg==1.0.0 --hash=sha256:{wheel_digest}\n"
        (self.root / "requirements.lock.txt").write_text(requirement)
        (self.root / "locks").mkdir(exist_ok=True)
        (self.root / "locks/cp314-linux-x86_64.json").write_text(json.dumps({
            "schema_version": 1, "target": "cp314-gil-linux-x86_64-glibc2.34",
            "resolver": {"name": "pip", "version": "26.2.2"},
            "profiles": {"runtime": {"requirements": "requirements.lock.txt",
                "sha256": hashlib.sha256(requirement.encode()).hexdigest(), "packages": ["fake-pkg"]}},
            "packages": {"fake-pkg": {"version": "1.0.0",
                "wheel": "fake_pkg-1.0.0-py3-none-any.whl", "sha256": wheel_digest}},
        }))
        data = b"synthetic-weights-content\n"
        digest = hashlib.sha256(data).hexdigest()
        (self.root / "bm25-weights.sha256").write_text(f"{digest}  weights.bin\n", encoding="utf-8")
        fetch = self.root / "scripts/fetch_bm25_weights.py"
        fetch.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO / "scripts/fetch_bm25_weights.py", fetch)

    def pip_calls(self) -> list[dict]:
        return [c for c in self.calls() if c["tag"] == "venv-python"]

    def tool_calls(self, name: str) -> list[dict]:
        return [c for c in self.calls() if c["tag"] == f"tool-{name}"]

    def script_calls(self, name: str) -> list[dict]:
        return [c for c in self.calls() if c["tag"] == f"script-{name}"]

    def assertEnvSubset(self, call: dict, expected: dict) -> None:
        for key, value in expected.items():
            self.assertEqual(call["env"].get(key), value, key)

    def prepare_controlled_runner(self):
        self.copy_repo_script("tools/run-task.sh")
        installed = self.root / ".tools/bin/task"
        installed.parent.mkdir(parents=True)
        # A symlink keeps hermetic tests small; the launcher hashes its target.
        installed.symlink_to(self.task_bin)
        digest = hashlib.sha256(Path(self.task_bin).read_bytes()).hexdigest()
        (self.root / "scripts/tools/task-pin.txt").write_text(
            f"version: v{PIN_VERSION}\nbinary-sha256: {digest}\n")

    def run_controlled(self, *args, extra_env=None, cwd=None):
        env = dict(os.environ)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            ["sh", str(self.root / "scripts/tools/run-task.sh"), *args],
            cwd=cwd or self.root, env=env, capture_output=True, text=True,
            timeout=30, check=False)

    def test_controlled_runner_ignores_inherited_controls_and_private_dotenv(self):
        self.prepare_controlled_runner()
        self.make_venv_fake()
        # The upstream binary reads .env experiments even without dotenv: in YAML.
        # Initialization in scripts/tools must never read this root private file.
        (self.root / ".env").write_text("TASK_X_ENV_PRECEDENCE=1\nTOKEN=SECRET-SENTINEL\n")
        values = {**self.recorder_env, "TASK_DRY": "1", "TASK_PY": "false",
                  "TASK_X_ENV_PRECEDENCE": "1", "TASK_TEMP_DIR": "/forbidden",
                  "TASK_CONCURRENCY": "invalid", "EMBED_MODE": "hash"}
        for _ in range(2):
            proc = self.run_controlled("eval:retrieval", "EMBED_MODE=vllm", extra_env=values)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertNotIn("SECRET-SENTINEL", proc.stdout + proc.stderr)
        self.assertEqual(len(self.calls()), 2, "requested verification must rerun")
        for call in self.calls():
            self.assertEqual(call["env"]["EMBED_MODE"], "vllm")
            self.assertEqual(call["argv"][1:4], ["--suite", "dev", "--check"])
            self.assertEqual(call["cwd"], str(self.root))

    def test_controlled_discovery_and_literal_focused_selection(self):
        self.prepare_controlled_runner()
        (self.root / "sub dir").mkdir()
        # A read of the private file would block; discovery must not open it.
        os.mkfifo(self.root / ".env")
        before = {p.relative_to(self.root): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        for args in ((), ("help",), ("--list", "--json"), ("airgap:dryrun", "--summary")):
            proc = self.run_controlled(*args, cwd=self.root / "sub dir")
            self.assertEqual(proc.returncode, 0, proc.stderr)
        after = {p.relative_to(self.root): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        self.assertEqual(before, after)
        self.make_venv_fake()
        literal = "tests/a space;$(touch SENTINEL)אב.py"
        proc = self.run_controlled("qa:unit", "--", literal, "-q", extra_env=self.recorder_env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.calls()[-1]["argv"], ["-m", "pytest", literal, "-q"])
        self.assertFalse((self.root / "SENTINEL").exists())

    def test_controlled_runner_rejects_corruption_config_and_path_overrides(self):
        self.prepare_controlled_runner()
        for args in (("--taskfile=other.yml",), ("-tother.yml",), ("-gl",),
                     ("--parallel",), ("--force",), ("TASK_PY=false",)):
            proc = self.run_controlled(*args)
            self.assertEqual(proc.returncode, 2, proc.stderr)
        for relative in (".taskrc.yml", "scripts/tools/.env"):
            config = self.root / relative
            config.write_text("PRIVATE-SENTINEL [invalid config")
            proc = self.run_controlled("--list")
            self.assertEqual(proc.returncode, 2, proc.stderr)
            self.assertNotIn("PRIVATE-SENTINEL", proc.stdout + proc.stderr)
            config.unlink()
        installed = self.root / ".tools/bin/task"
        installed.unlink()
        installed.write_text("#!/bin/sh\ntouch SHOULD-NOT-RUN\n")
        installed.chmod(0o755)
        proc = self.run_controlled("--list")
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("checksum mismatch", proc.stderr)
        self.assertFalse((self.root / "SHOULD-NOT-RUN").exists())
        installed.unlink()
        proc = self.run_controlled("--list")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("absent", proc.stderr)

    def test_controlled_runner_refusals_name_their_fix(self):
        # C7 (#1118): each refusal keeps exit 2 and names the command that
        # fixes it, for the connected host and the air gap where they differ.
        # Expected text is literal here, independent of run-task.sh.
        task_fix = ("connected fix: sh scripts/tools/install-task.sh; air-gap fix: sh scripts/tools/install-task.sh"
                    " --archive /absolute/path/to/bundle/task_linux_amd64.tar.gz")
        root_hint = "run-task: run the fix from the checkout root, then retry"
        self.prepare_controlled_runner()

        def refused(*args, expected, extra_env=None, script=None):
            if script is None:
                proc = self.run_controlled(*args, extra_env=extra_env)
            else:
                proc = subprocess.run(["sh", str(script), *args], cwd=script.parents[2],
                                      env={**os.environ, **(extra_env or {})}, capture_output=True,
                                      text=True, timeout=30, check=False)
            self.assertEqual(proc.returncode, 2, proc.stderr)
            self.assertIn(expected, proc.stderr)
            self.assertIn(root_hint, proc.stderr)
            self.assertNotIn("PRIVATE-SENTINEL", proc.stdout + proc.stderr)
            self.assertNotIn(str(self.root), proc.stderr, "real paths never appear in a refusal")
            return proc

        hint = ("unsupported runner override; fix: drop it and pass task arguments after --, e.g. "
                "sh scripts/tools/run-task.sh qa:unit -- tests/test_agent_doctor.py -q")
        for args in (("--taskfile=PRIVATE-SENTINEL",), ("TASK_PRIVATE=PRIVATE-SENTINEL",)):
            refused(*args, expected=hint)
        home = self.root / "home"
        (home / "xdg/task").mkdir(parents=True)
        clean = {"HOME": str(home), "XDG_CONFIG_HOME": str(home / "xdg")}
        for path, shown in ((home / ".taskrc.yml", "$HOME/.taskrc.yml"),
                            (home / "xdg/task/taskrc.yaml", "$XDG_CONFIG_HOME/task/taskrc.yaml"),
                            (self.root / "scripts/tools/.taskrc.yaml", "scripts/tools/.taskrc.yaml"),
                            (self.root / "scripts/.taskrc.yml", "scripts/.taskrc.yml"),
                            (self.root / ".taskrc.yml", ".taskrc.yml")):
            with self.subTest(config=shown):
                path.write_text("PRIVATE-SENTINEL [invalid config")
                refused("--list", extra_env=clean, expected=(
                    f'inherited Task configuration {shown} is unsupported and was not read; '
                    f'fix: mv "{shown}" "{shown}.disabled"'))
                path.unlink()
        # Above the checkout the file is shown checkout-relative, as ../ segments.
        nested = self.root / "outer/checkout"
        (nested / "scripts/tools").mkdir(parents=True)
        (nested / ".tools/bin").mkdir(parents=True)
        shutil.copy(self.root / "scripts/tools/run-task.sh", nested / "scripts/tools")
        shutil.copy(self.root / "scripts/tools/task-pin.txt", nested / "scripts/tools")
        (nested / ".tools/bin/task").symlink_to(self.task_bin)
        for path, shown in ((self.root / "outer/.taskrc.yml", "../.taskrc.yml"),
                            (self.root / ".taskrc.yaml", "../../.taskrc.yaml")):
            with self.subTest(config=shown):
                path.write_text("PRIVATE-SENTINEL")
                refused("--list", extra_env=clean, script=nested / "scripts/tools/run-task.sh",
                        expected=f'fix: mv "{shown}" "{shown}.disabled"')
                path.unlink()
        dotenv = self.root / "scripts/tools/.env"
        dotenv.write_text("TOKEN=PRIVATE-SENTINEL")
        refused("--list", extra_env=clean,
                expected="fix: mv scripts/tools/.env scripts/tools/.env.disabled")
        dotenv.unlink()
        # A non-x86_64 platform is refused before any other check.
        fake = self.root / "fakebin"
        fake.mkdir()
        (fake / "uname").write_text('#!/bin/sh\ncase "$1" in -s) echo Darwin;; *) echo arm64;; esac\n')
        (fake / "uname").chmod(0o755)
        refused("--list", extra_env={**clean, "PATH": f"{fake}:{os.environ['PATH']}"},
                expected="fix: run from a Linux x86_64 host or WSL2 (uname -sm must print: Linux x86_64)")
        pin = self.root / "scripts/tools/task-pin.txt"
        good_pin = pin.read_text()
        pin.write_text(f"version: v{PIN_VERSION}\n")
        refused("--list", extra_env=clean,
                expected="Task binary digest is missing from the pin; fix: git checkout -- scripts/tools/task-pin.txt")
        pin.write_text(good_pin)
        installed = self.root / ".tools/bin/task"
        installed.unlink()
        installed.write_text("#!/bin/sh\ntouch SHOULD-NOT-RUN\n")
        installed.chmod(0o755)
        refused("--list", extra_env=clean, expected="Task binary checksum mismatch; reinstall from the pinned archive: "
                + task_fix)
        self.assertFalse((self.root / "SHOULD-NOT-RUN").exists())
        installed.unlink()
        refused("--list", extra_env=clean, expected="pinned .tools/bin/task absent; " + task_fix)

    def test_refusal_fix_commands_exist(self):
        # Every command a run-task or doctor refusal names must be real: the
        # task in the pinned runner's list, the script on disk and each flag
        # accepted by that script.
        import ast
        launcher = (REPO / "scripts/tools/run-task.sh").read_text(encoding="utf-8")
        fixes = [m.group(1).replace('\\"', '"')
                 for m in re.finditer(r'(?:fail |TASK_FIX=)"((?:[^"\\]|\\.)*)"', launcher)]
        # The doctor's messages are its string literals (implicit concatenation
        # folds into one constant; f-string fields become X).
        for node in ast.walk(ast.parse((REPO / "scripts/agent_doctor.py").read_text(encoding="utf-8"))):
            if isinstance(node, ast.JoinedStr):
                fixes.append("".join(v.value if isinstance(v, ast.Constant) else "X" for v in node.values))
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                fixes.append(node.value)
        fixes = [fix for fix in fixes if "fix" in fix]
        self.assertGreater(len(fixes), 25)
        # Under CI=true the pinned runner colours its list unless told not to.
        listed = self.run_task("--list-all", "--color=false", extra_env={"CI": "true"})
        self.assertEqual(listed.returncode, 0, listed.stdout)
        tasks = set(re.findall(r"^\* ([\w:-]+):", listed.stdout, re.MULTILINE))
        named_tasks, named_scripts = set(), set()
        for fix in fixes:
            named_tasks.update(re.findall(r"sh scripts/tools/run-task\.sh ([a-z][\w:-]*)", fix))
            for script, args in re.findall(r"(scripts/[\w/.-]+\.(?:py|sh))((?: [^;&()]*)?)", fix):
                named_scripts.add(script)
                source = (REPO / script).read_text(encoding="utf-8")
                for flag in re.findall(r"(?<!\S)(--[a-z][a-z-]*)", args):
                    self.assertTrue(f'"{flag}"' in source or f"{flag})" in source or f"'{flag}'" in source,
                                    f"{script} does not accept {flag}")
        self.assertEqual(named_tasks - tasks, set())
        self.assertTrue({"dev:setup", "artifacts:qdrant", "artifacts:bm25", "qa:unit"} <= named_tasks, named_tasks)
        self.assertTrue({"scripts/tools/install-task.sh", "scripts/tools/install-helm.sh",
                         "scripts/prepare_python.py", "scripts/fetch_bm25_weights.py"} <= named_scripts,
                        named_scripts)
        for script in named_scripts:
            self.assertTrue((REPO / script).is_file(), script)
        for tracked in ("scripts/tools/task-pin.txt", "scripts/tools/helm-pin.txt", "pyproject.toml", "images.txt",
                        "requirements.dev.lock.txt", "locks/cp314-linux-x86_64.json", "charts/qdrant-1.19.2.tgz"):
            self.assertTrue((REPO / tracked).is_file(), tracked)
        self.assertIn('<a id="scope"></a>', (REPO / "docs/task-runner.md").read_text(encoding="utf-8"))

    def test_multi_family_selection_does_not_leak_eval_defaults(self):
        self.make_venv_fake()
        self.make_airgap_fixtures({"EMBED_MODE": "vllm"})
        self.make_airgap_stage_double()
        proc = self.run_task("eval:retrieval", "airgap:deploy", extra_env=self.recorder_env)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertEqual(self.calls()[0]["env"]["EMBED_MODE"], "hash")
        self.assertEqual(self.airgap_calls()[0]["resolved"]["EMBED_MODE"], "vllm")

    def test_controlled_cancellation_reaches_foreground_owner_and_cleanup(self):
        self.prepare_controlled_runner()
        self.make_venv_fake()
        owner = self.root / "scripts/run_local_vllm.sh"
        owner.write_text(
            '#!/bin/sh\nset -eu\n'
            'trap \'rm -f owned-resource; echo stopped > cleaned; exit 23\' INT TERM\n'
            'touch owned-resource ready\nwhile :; do sleep 0.1; done\n')
        for sig in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(signal=sig):
                proc = subprocess.Popen(
                    ["sh", str(self.root / "scripts/tools/run-task.sh"), "local:llm"],
                    cwd=self.root, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    start_new_session=True)
                try:
                    deadline = time.monotonic() + 10
                    while not (self.root / "ready").exists() and time.monotonic() < deadline:
                        if proc.poll() is not None:
                            self.fail(proc.communicate())
                        time.sleep(0.02)
                    self.assertTrue((self.root / "ready").exists())
                    os.killpg(proc.pid, sig)
                    proc.communicate(timeout=10)
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertTrue((self.root / "cleaned").exists())
                    self.assertFalse((self.root / "owned-resource").exists())
                finally:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(proc.pid, signal.SIGKILL)
                    proc.communicate(timeout=10)
                (self.root / "ready").unlink()
                (self.root / "cleaned").unlink()

    def test_verification_fails_closed_without_venv(self):
        # Named failure-before-effects matrix consolidating the former
        # per-task duplicate and the tool-env duplicate: every verification
        # entry refuses a missing interpreter before effects, never installs,
        # and logs no invocation — in a plain and a workspace-bin environment.
        self.recorder_env = {"RECORDER_LOG": str(self.log), "RECORDER_TAG": "x",
                             "RECORDER_EXIT": "0"}
        for task_name in ("qa:lint", "qa:typecheck", "qa:unit", "qa:deps"):
            for env_mode in ("plain", "tooled"):
                with self.subTest(task=task_name, env=env_mode):
                    self.reset_log()
                    shutil.rmtree(self.root / ".venv", ignore_errors=True)
                    extra = self.tool_env() if env_mode == "tooled" else None
                    proc = self.run_task(task_name, extra_env=extra)
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertIn("missing development environment", proc.stdout)
                    self.assertIn("task dev:setup", proc.stdout)
                    if task_name == "qa:deps":
                        self.assertIn("disposable temporary venv", proc.stdout)
                    self.assertFalse((self.root / ".venv").exists(),
                                     "verification must never create .venv")
                    self.assertEqual(self.calls(), [])

    def test_unit_default_argv_runs_once(self):
        self.make_recorder(self.root / ".venv/bin/python")
        proc = self.run_task("qa:unit", extra_env=self.recorder_env)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        calls = self.calls()
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["argv"], ["scripts/agent_doctor.py", "--python", ".venv/bin/python"])
        self.assertEqual(calls[1]["argv"], ["-m", "pytest", "tests", "-v"])
        self.assertEqual(calls[0]["cwd"], str(self.root))

    def test_dependency_refresh_task_transports_explicit_inputs(self):
        self.make_venv_fake()
        literal = "wheels space אב;$(touch SENTINEL)"
        proc = self.run_task("qa:deps", f"WHEELHOUSE={literal}", "PROFILE=runtime",
                             extra_env=self.recorder_env)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        calls = self.pip_calls()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["argv"], [
            "scripts/verify_dependency_refresh.py", "--profile", "runtime",
            "--wheelhouse", literal, "--python", ".venv/bin/python",
        ])
        self.assertFalse((self.root / "SENTINEL").exists())

    def test_hazard_paths_reach_runner_without_shell_interpretation(self):
        self.make_recorder(self.root / "python with spaces")
        output = str(self.root / "evidence $(touch PWNED)")
        proc = self.run_task("qa:hazards", f"PY={self.root / 'python with spaces'}",
                             f"OUT={output}", extra_env=self.recorder_env)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertEqual(self.calls()[0]["argv"], [
            "scripts/check_hazard_sensitivity.py", "--python", str(self.root / "python with spaces"),
            "--out", output,
            "--workers", "1",
        ])
        self.assertFalse((self.root / "PWNED").exists())

    def test_check_runs_lint_typecheck_unit_in_order(self):
        # Happens-before/failure-stop relation per #508: the three stages run
        # in order with their pinned scope. Repeated prerequisite invocations
        # are not pinned here; gating is proven by the failure-stop tests.
        self.make_recorder(self.root / ".venv/bin/python")
        proc = self.run_task("qa:check", extra_env=self.recorder_env)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        staged = [c["argv"] for c in self.calls() if c["argv"][:1] == ["-m"]]
        scripts = ["scripts/eval_retrieval.py", "scripts/review_tooling.py",
                   "scripts/ci_evidence.py", "scripts/acceptance_evidence.py",
                   "scripts/devkit_key.py", "scripts/devkit/isolation_proof.py",
                   "scripts/devkit/issue_snapshot.py", "scripts/extension_surface.py",
                   "scripts/gitlab_lanes.py", "scripts/release_archive.py",
                   "scripts/gap/ci_status.py", "scripts/gap/release.py",
                   "scripts/gap/allowlist.py", "scripts/gap/sign_vault.py",
                   "scripts/gap/image_layers.py"]
        self.assertEqual(staged, [
            ["-m", "ruff", "check", "src", "tests", *scripts],
            ["-m", "mypy", "src"],
            ["-m", "mypy", "--follow-imports=silent", *scripts],
            ["-m", "pytest", "tests", "-v"],
        ])

    @staticmethod
    def ci_lint_commands() -> list[list[str]]:
        """The ruff/mypy argv of CI's lint_and_types lane, read from ci.yml itself."""
        text = (REPO / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        step = re.search(r"--lane lint_and_types .*? -- bash -e -c '\n(.*?)\n\s*'\n", text, re.DOTALL)
        assert step, "ci.yml lint_and_types evidence step not found"
        commands = [line.split() for line in step.group(1).splitlines() if line.strip()]
        assert commands and all(argv[0] in ("ruff", "mypy") for argv in commands), commands
        return commands

    def test_lint_and_typecheck_cover_exactly_ci_lint_scope(self):
        # C4 (#1118): a local green must mean CI's lint lane is green too. The
        # expectation is CI's own command list, so a scope change on either
        # side without the other fails here.
        self.make_recorder(self.root / ".venv/bin/python")
        local = []
        for task_name in ("qa:lint", "qa:typecheck"):
            self.reset_log()
            proc = self.run_task(task_name, extra_env=self.recorder_env)
            self.assertEqual(proc.returncode, 0, proc.stdout)
            local += [c["argv"][1:] for c in self.calls() if c["argv"][:1] == ["-m"]]
        self.assertEqual(local, self.ci_lint_commands())
        # The scope list is Taskfile-level: neither a CLI assignment nor the
        # environment can narrow it into a false green.
        self.reset_log()
        proc = self.run_task("qa:lint", "CI_LINT_SCRIPTS=", extra_env={
            **self.recorder_env, "CI_LINT_SCRIPTS": "scripts/none.py"})
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertEqual([c["argv"][1:] for c in self.calls()], [self.ci_lint_commands()[0]])

    def test_lint_failure_stops_check_before_typecheck(self):
        self.make_recorder(self.root / ".venv/bin/python", fail_on=("ruff",))
        proc = self.run_task("qa:check", extra_env=self.recorder_env)
        self.assertNotEqual(proc.returncode, 0)
        staged = [c["argv"] for c in self.calls() if c["argv"][:1] == ["-m"]]
        self.assertEqual(len(staged), 1, "a failed lint must stop the sequence")
        self.assertIn("ruff", staged[0])

    def test_failed_prerequisite_never_starts_pytest(self):
        self.make_recorder(self.root / ".venv/bin/python")
        for name in ("qa:unit", "qa:check"):
            self.reset_log()
            proc = self.run_task(name, extra_env={**self.recorder_env, "RECORDER_EXIT": "2"})
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual([c["argv"] for c in self.calls()], [
                ["scripts/agent_doctor.py", "--python", ".venv/bin/python"],
            ])

    def test_profile_values_reach_doctor_exactly(self):
        self.make_recorder(self.root / "pyrec")
        for profile, expected in (("sim", "sim"), ("false", "false"), ("0", "0"), ("", "")):
            with self.subTest(profile=repr(profile)):
                self.reset_log()
                proc = self.run_task("dev:doctor", f"PY={self.root / 'pyrec'}", f"PROFILE={profile}",
                                     extra_env=self.recorder_env)
                self.assertEqual(proc.returncode, 0, proc.stdout)
                calls = self.calls()
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0]["argv"], ["scripts/agent_doctor.py", "--profile", expected])

    def test_wheelhouse_preparation_failure_stops_image_build(self):
        self.make_venv_fake()
        self.make_artifact_fixtures()
        self.make_tool_recorder("docker")
        proc = self.run_task("artifacts:images", extra_env=dict(self.tool_env(), RECORDER_EXIT="1"))
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(self.tool_calls("docker"), [])
        self.assertEqual(len(self.pip_calls()), 1)

    def test_bm25_model_selection_reaches_fetcher(self):
        self.make_venv_fake()
        self.make_artifact_fixtures()
        env = self.tool_env()
        proc = self.run_task("artifacts:bm25", extra_env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertEqual(
            [c["argv"] for c in self.pip_calls()],
            [["scripts/fetch_bm25_weights.py", "--model", "Qdrant/bm25",
              "--out", "bundles/bm25-weights", "--verify-manifest", "bm25-weights.sha256"]])
        proc = self.run_task("artifacts:bm25", "BM25_MODEL=Other/model", extra_env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertEqual(self.pip_calls()[-1]["argv"][2], "Other/model")
        # This recorder proves literal forwarding only; supported-model and
        # cache lifecycle outcomes belong to test_bm25_weights.py.

    def test_chart_check_fails_closed_then_passes(self):
        proc = self.run_task("artifacts:chart-check")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("charts/qdrant-*.tgz missing", proc.stdout)
        self.assertIn("task artifacts:chart-fetch", proc.stdout)
        charts = self.root / "charts"
        charts.mkdir()
        (charts / "qdrant-1.19.2.tgz").write_text("fixture", encoding="utf-8")
        proc = self.run_task("artifacts:chart-check")
        self.assertEqual(proc.returncode, 0, proc.stdout)

    def test_helm_render_verifies_chart_first_with_fixed_sets(self):
        self.make_tool_recorder("helm")
        self.make_venv_fake()
        env = self.tool_env()
        charts = self.root / "charts"
        charts.mkdir()
        (charts / "qdrant-1.19.2.tgz").write_text("fixture", encoding="utf-8")
        proc = self.run_task("artifacts:helm-render", extra_env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        calls = self.tool_calls("helm")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["argv"], [
            "template", "qdrant", "charts/qdrant-1.19.2.tgz", "-f", "charts/qdrant-openshift.values.yaml",
            "--set", "image.repository=PLACEHOLDER_REGISTRY/qdrant/qdrant",
            "--set", "imagePullSecrets[0].name=PLACEHOLDER_PULL_SECRET",
            "--set", "persistence.storageClassName=PLACEHOLDER_STORAGE_CLASS",
            "--set", "snapshotPersistence.storageClassName=PLACEHOLDER_STORAGE_CLASS",
        ])
        self.assertEqual(calls[0]["cwd"], str(self.root))

    def test_helm_render_refuses_without_chart(self):
        self.make_tool_recorder("helm")
        self.make_venv_fake()
        proc = self.run_task("artifacts:helm-render", extra_env=self.tool_env())
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(self.tool_calls("helm"), [], "helm must not run before chart verification")

    def test_app_chart_lint_and_render_use_the_fake_open_webui_site_inputs(self):
        # #1118 B2: the bare defaults fail closed (Open WebUI is default-on), so
        # both tasks pass the documented fake site inputs; nothing else changes.
        self.make_tool_recorder("helm")
        self.make_venv_fake()
        site = ["-f", "charts/mainframe-rag/ci/openwebui-site-values.yaml"]
        for task, argv in (("artifacts:app-helm-lint", ["lint", "charts/mainframe-rag", *site]),
                           ("artifacts:app-helm-render",
                            ["template", "app", "charts/mainframe-rag", "--namespace", "mainframe-rag", *site])):
            with self.subTest(task=task):
                self.log.unlink(missing_ok=True)
                proc = self.run_task(task, extra_env=self.tool_env())
                self.assertEqual(proc.returncode, 0, proc.stdout)
                self.assertEqual([c["argv"] for c in self.tool_calls("helm")], [argv])

    def test_openwebui_image_builds_only_its_own_context_with_the_selected_tag(self):
        self.make_tool_recorder("docker")
        self.make_venv_fake()
        for args, tag in (((), "mainframe-rag/openwebui:v0.13.4-slim"),
                          (("OPENWEBUI_IMAGE=ghcr.io/o/qdrant-pdf-rag-openwebui:x y",),
                           "ghcr.io/o/qdrant-pdf-rag-openwebui:x y")):
            with self.subTest(args=args):
                self.log.unlink(missing_ok=True)
                proc = self.run_task("artifacts:openwebui-image", *args, extra_env=self.tool_env())
                self.assertEqual(proc.returncode, 0, proc.stdout)
                self.assertEqual([c["argv"] for c in self.tool_calls("docker")], [[
                    "build", "-f", "images/openwebui/Containerfile", "-t", tag, "images/openwebui"]])

    def test_openwebui_dev_tasks_dispatch_to_their_owner_scripts(self):
        # #1107 tasks; KIND_NAME/APP_NS/OWUI_STATE from the Task CLI reach the scripts.
        self.recorder_env = {"RECORDER_LOG": str(self.log), "RECORDER_TAG": "x", "RECORDER_EXIT": "0"}
        self.make_script_recorder("openwebui/dev.sh")
        self.make_script_recorder("openwebui/acceptance.sh")
        state = "/private state;$(touch SENTINEL)"
        cases = (
            ("local:openwebui:dev-up", "dev.sh", [["up"]]),
            ("local:openwebui:dev-dry-run", "dev.sh", [["--dry-run", "up"]]),
            ("local:openwebui:dev-down", "dev.sh", [["down"]]),
            ("local:openwebui:acceptance", "acceptance.sh", [["deploy"], ["run"]]),
        )
        for task, script, argvs in cases:
            with self.subTest(task=task):
                self.log.unlink(missing_ok=True)
                proc = self.run_task(task, f"OWUI_STATE={state}", "KIND_NAME=kind-x", "APP_NS=ns-x",
                                     extra_env=self.tool_env())
                self.assertEqual(proc.returncode, 0, proc.stdout)
                calls = self.script_calls(f"openwebui/{script}")
                self.assertEqual([c["argv"] for c in calls], argvs)
                for call in calls:
                    self.assertEqual(call["env"]["OWUI_STATE"], state)
                    if script == "acceptance.sh":
                        self.assertEqual((call["env"]["KIND_NAME"], call["env"]["APP_NS"]), ("kind-x", "ns-x"))
                self.assertFalse((self.root / "SENTINEL").exists())
        # A failed deploy never runs the checks.
        self.log.unlink(missing_ok=True)
        proc = self.run_task("local:openwebui:acceptance", extra_env={**self.tool_env(), "RECORDER_EXIT": "3"})
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual([c["argv"] for c in self.script_calls("openwebui/acceptance.sh")], [["deploy"]])

    def test_images_builds_preparations_then_images_in_order(self):
        self.make_venv_fake()
        self.make_artifact_fixtures()
        self.make_tool_recorder("docker")
        env = self.tool_env()
        proc = self.run_task("artifacts:images", "IMAGE_TAG=abc123", "BUNDLE_DIR=alt", extra_env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertEqual(
            [c["argv"] for c in self.pip_calls()],
            [["scripts/dependency_lock.py", "prepare", "--profile", "runtime", "--directory", "alt/wheelhouse"],
             ["scripts/fetch_bm25_weights.py", "--model", "Qdrant/bm25",
              "--out", "alt/bm25-weights", "--verify-manifest", "bm25-weights.sha256"]])
        docker = [c["argv"] for c in self.tool_calls("docker")]
        self.assertEqual(len(docker), 2)
        self.assertEqual(docker[0][:7], ["build", "--build-context", "wheelhouse=alt/wheelhouse",
                                         "--build-context", "bm25=alt/bm25-weights",
                                         "-f", "images/Containerfile.ingest"])
        self.assertIn("mainframe-rag/ingest:abc123", docker[0])
        self.assertIn("images/Containerfile.agent", docker[1])
        self.assertIn("mainframe-rag/agent:abc123", docker[1])
        for call in self.tool_calls("docker"):
            self.assertEqual(call["cwd"], str(self.root))

    def test_single_image_reverifies_transferred_bytes_and_transports_literal_inputs(self):
        import sys

        self.make_artifact_fixtures()
        self.make_recorder(self.root / 'bin/docker', tag='tool-docker')
        literal = 'inputs space אב;$(touch SENTINEL)'
        bundle = self.root / literal
        wheelhouse = bundle / 'wheelhouse'
        wheelhouse.mkdir(parents=True)
        wheel = wheelhouse / 'fake_pkg-1.0.0-py3-none-any.whl'
        wheel.write_bytes(b'fake-wheel-content\n')
        model = bundle / 'bm25-weights/models--Qdrant--bm25'
        snapshot = model / ('snapshots/' + 'a' * 40)
        snapshot.mkdir(parents=True)
        weights = snapshot / 'weights.bin'
        weights.write_bytes(b'synthetic-weights-content\n')
        (model / 'refs').mkdir()
        (model / 'refs/main').write_text('a' * 40)
        for role in ('ingest', 'agent'):
            args = ('artifacts:image', f'ROLE={role}', f'IMAGE_NAME=test/{role}',
                    'IMAGE_TAG=abc123', f'BUNDLE_DIR={literal}', f'PY={sys.executable}')
            process = self.run_task(*args, extra_env=self.tool_env())
            self.assertEqual(process.returncode, 0, process.stdout)
            self.assertEqual(self.tool_calls('docker')[-1]['argv'], [
                'build', '--build-context', f'wheelhouse={literal}/wheelhouse',
                '--build-context', f'bm25={literal}/bm25-weights', '-f',
                f'images/Containerfile.{role}', '-t', f'test/{role}:abc123', '.'])
        self.assertFalse((self.root / 'SENTINEL').exists())
        self.assertFalse((self.root / '.venv').exists())
        count = len(self.tool_calls('docker'))
        for member in (wheel, weights):
            original = member.read_bytes()
            member.write_bytes(b'corrupted transport bytes')
            process = self.run_task(*args, extra_env=self.tool_env())
            self.assertNotEqual(process.returncode, 0, process.stdout)
            self.assertEqual(len(self.tool_calls('docker')), count)
            self.assertEqual(member.read_bytes(), b'corrupted transport bytes')
            member.write_bytes(original)
            process = self.run_task(*args, extra_env=self.tool_env())
            self.assertEqual(process.returncode, 0, process.stdout)
            count += 1
        process = self.run_task(*args, extra_env={**self.tool_env(), 'RECORDER_EXIT': '7'})
        self.assertNotEqual(process.returncode, 0)

    def test_single_image_refuses_unknown_or_missing_role_before_any_build(self):
        self.make_recorder(self.root / 'bin/docker', tag='tool-docker')
        for role in ('', 'other', '../agent', 'agent;$(touch SENTINEL)'):
            process = self.run_task('artifacts:image', f'ROLE={role}', 'IMAGE_NAME=test/agent',
                                    'IMAGE_TAG=abc123', extra_env=self.tool_env())
            self.assertNotEqual(process.returncode, 0)
        self.assertEqual(self.tool_calls('docker'), [])
        self.assertFalse((self.root / 'SENTINEL').exists())

    def test_retrieval_transports_required_operation_and_literal_output(self):
        self.make_venv_fake()
        output = "report space אב;$(touch SENTINEL)"
        for task, suite, operation in (
            ("retrieval", "dev", "--check"),
            ("paraphrase", "paraphrase", "--check"),
            ("baseline", "dev", "--update-baseline"),
        ):
            with self.subTest(task=task):
                self.reset_log()
                proc = self.run_task(f"eval:{task}", f"BUNDLE_DIR={output}",
                                     extra_env=self.tool_env())
                self.assertEqual(proc.returncode, 0, proc.stdout)
                calls = self.pip_calls()
                self.assertEqual(len(calls), 1)
                argv = calls[0]["argv"]
                self.assertEqual(argv[:4], ["scripts/eval_retrieval.py", "--suite", suite, operation])
                self.assertEqual(argv[4], "--out")
                self.assertTrue(argv[5].startswith(output + "/"))
                self.assertFalse((self.root / "SENTINEL").exists())
        # Mode/venue/precedence and actual verdicts live in test_eval_gate.

    def test_holdout_transports_forced_rc_venue(self):
        self.make_venv_fake()
        env = self.tool_env()
        # Neither a CLI nor an ambient VENUE=dev can override holdout's
        # VENUE=rc (TR433-F1); the Python owner is the only delegate.
        for args, ambient in ((("VENUE=dev",), {}), ((), {"VENUE": "dev"}),
                              (("VENUE=dev",), {"VENUE": "dev"})):
            with self.subTest(args=args, ambient=ambient):
                self.reset_log()
                proc = self.run_task("eval:holdout", *args, extra_env={**env, **ambient})
                self.assertEqual(proc.returncode, 0, proc.stdout)
                calls = self.pip_calls()
                self.assertEqual(len(calls), 1)
                self.assertEnvSubset(calls[0], {"EMBED_MODE": "hash", "VENUE": "rc"})
                self.assertIn("evals/holdout.jsonl", calls[0]["argv"])
        # Pin refusal and recovery run through the real CLI in test_eval_gate.

    def test_answer_eval_agent_url_is_optional_and_roundtrips_exactly(self):
        self.make_venv_fake()
        env = self.tool_env()
        target = "http://agent:8087/route אב;$(touch SENTINEL)/'quoted'"
        ambient = "http://ambient-agent:8087/other"
        for args, value, expected in (
            ((), "", None),
            ((f"AGENT_URL={target}",), ambient, target),
            (("AGENT_URL=",), ambient, None),
            ((), ambient, ambient),
        ):
            with self.subTest(args=args, ambient=value):
                self.reset_log()
                proc = self.run_task("eval:answers", *args, extra_env=dict(env, AGENT_URL=value))
                self.assertEqual(proc.returncode, 0, proc.stdout)
                argv = self.pip_calls()[0]["argv"]
                if expected is None:
                    self.assertNotIn("--agent-url", argv)
                else:
                    self.assertEqual(argv[argv.index("--agent-url") + 1], expected)
                self.assertFalse((self.root / "SENTINEL").exists())

    def test_bench_verify_and_load_carry_no_mode_exports(self):
        self.make_venv_fake()
        self.make_tool_recorder("python3base")
        env = self.tool_env()
        for task_name in ("eval:bench", "eval:verify-golden"):
            with self.subTest(task=task_name):
                self.reset_log()
                proc = self.run_task(task_name, extra_env=env)
                self.assertEqual(proc.returncode, 0, proc.stdout)
                self.assertEnvSubset(self.pip_calls()[0], {"EMBED_MODE": None, "VENUE": None})
        self.reset_log()
        proc = self.run_task("eval:load", "PY=python3base", "AGENT_URL=http://x:9999", extra_env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        base_calls = self.tool_calls("python3base")
        self.assertEqual(len(base_calls), 1)
        self.assertEqual(base_calls[0]["argv"], [
            "scripts/loadtest.py", "--url", "http://x:9999"])
        self.assertEnvSubset(base_calls[0], {"EMBED_MODE": None, "VENUE": None})

    def test_capture_pool_transports_bundle_and_explicit_paths(self):
        self.make_venv_fake()
        env = self.tool_env()
        proc = self.run_task("eval:capture-pool", extra_env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        argv = self.pip_calls()[0]["argv"]
        self.assertEqual(argv[argv.index("--bundle-dir") + 1], "bundles")
        self.assertNotIn("--golden", argv)
        self.assertNotIn("--out", argv)
        self.reset_log()
        self.assertNotIn("--depth", argv)
        self.reset_log()
        proc = self.run_task(
            "eval:capture-pool", "OUT=/tmp/x.jsonl", "GOLDEN=g.jsonl", "DEPTH=200", extra_env=env
        )
        self.assertEqual(proc.returncode, 0, proc.stdout)
        argv = self.pip_calls()[0]["argv"]
        self.assertEqual(argv[argv.index("--out") + 1], "/tmp/x.jsonl")
        self.assertEqual(argv[argv.index("--golden") + 1], "g.jsonl")
        self.assertEqual(argv[argv.index("--depth") + 1], "200")

    def test_feedback_tasks_transport_paths_and_flags_exactly(self):
        self.make_venv_fake()
        env = self.tool_env()
        proc = self.run_task("feedback:export", "DB=/d/a b.sqlite3", "OUT=/o/x y.jsonl",
                             extra_env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        argv = self.pip_calls()[0]["argv"]
        self.assertEqual(argv[:3], ["-m", "mainframe_rag.feedback.exchange", "export"])
        self.assertEqual(argv[argv.index("--db") + 1], "/d/a b.sqlite3")
        self.assertEqual(argv[argv.index("--out") + 1], "/o/x y.jsonl")
        self.assertNotIn("--retention-days", argv)
        self.reset_log()
        proc = self.run_task("feedback:import", "IN=/o/x y.jsonl", "DB=/d/a b.sqlite3",
                             "MERGE=1", "KEEP_EXISTING=1", "RETENTION_DAYS=30", extra_env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        argv = self.pip_calls()[0]["argv"]
        self.assertEqual(argv[:3], ["-m", "mainframe_rag.feedback.exchange", "import"])
        self.assertEqual(argv[argv.index("--in") + 1], "/o/x y.jsonl")
        self.assertEqual(argv[argv.index("--db") + 1], "/d/a b.sqlite3")
        self.assertEqual(argv[argv.index("--retention-days") + 1], "30")
        self.assertIn("--merge", argv)
        self.assertIn("--keep-existing", argv)
        self.reset_log()
        proc = self.run_task("feedback:import", "IN=a", "DB=b", extra_env=env)
        argv = self.pip_calls()[0]["argv"]
        self.assertNotIn("--merge", argv)
        self.assertNotIn("--keep-existing", argv)

    def test_feedback_report_task_transports_paths_and_flags_exactly(self):
        self.make_venv_fake()
        env = self.tool_env()
        proc = self.run_task("feedback:report", "IN=/o/x y.jsonl", extra_env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        argv = self.pip_calls()[0]["argv"]
        self.assertEqual(argv[:2], ["-m", "mainframe_rag.feedback.report"])
        self.assertEqual(argv[argv.index("--in") + 1], "/o/x y.jsonl")
        self.assertNotIn("--out", argv)
        self.assertNotIn("--format", argv)
        self.reset_log()
        proc = self.run_task("feedback:report", "IN=a", "OUT=/o/r r.json", "FORMAT=json",
                             extra_env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        argv = self.pip_calls()[0]["argv"]
        self.assertEqual(argv[argv.index("--out") + 1], "/o/r r.json")
        self.assertEqual(argv[argv.index("--format") + 1], "json")

    def test_harness_l3_transports_only_explicit_baseline(self):
        self.make_venv_fake()
        env = self.tool_env()
        proc = self.run_task("eval:harness:l3", extra_env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        argv = self.pip_calls()[0]["argv"]
        self.assertNotIn("--baseline", argv)
        self.reset_log()
        proc = self.run_task("eval:harness:l3", "EMBED_MODE=vllm", extra_env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        argv = self.pip_calls()[0]["argv"]
        self.assertNotIn("--baseline", argv)
        self.reset_log()
        proc = self.run_task("eval:harness:l3", "EMBED_MODE=vllm", "HARNESS_L3_BASELINE=c.json",
                             extra_env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        argv = self.pip_calls()[0]["argv"]
        self.assertEqual(argv[argv.index("--baseline") + 1], "c.json")

    def test_local_acceptance_dispatches_exact_arguments(self):
        self.prepare_controlled_runner()
        self.make_venv_fake()
        literal = "/private/a space;$(touch SENTINEL).json"
        result = self.run_controlled("local:check", "--", "--report", literal,
                                     extra_env=self.recorder_env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls()[0]["argv"], ["scripts/check_live.py", "--report", literal])
        self.assertFalse((self.root / "SENTINEL").exists())
        result = self.run_controlled("local:check", "--", "--help",
                                     extra_env={**self.recorder_env, "RECORDER_EXIT": "1"})
        self.assertNotEqual(result.returncode, 0)

    def test_query_optional_flags_and_literal_values(self):
        self.make_recorder(self.root / ".venv/bin/python")
        env = self.tool_env()
        proc = self.run_task("local:query", extra_env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        calls = self.calls()
        self.assertEqual(calls[0]["argv"], ["scripts/query_demo.py", "--embed-mode", "hash"])
        # #777: the local 8 GB lane budget reaches the tool unless a window is declared.
        self.assertEnvSubset(calls[0], {"PYTHONPATH": ".", "EMBED_MODE": "hash",
                                        "LLM_MAX_MODEL_LEN": "4096", "LLM_REASONING_EFFORT_COMPLEX": "high"})
        self.reset_log()
        sentinel = "a b$c;`echo PWNED`"
        proc = self.run_task("local:query", f"QUERY={sentinel}", "LIMIT=5", "LIMIT2=",
                             extra_env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        calls = self.calls()
        self.assertEqual(calls[0]["argv"], ["scripts/query_demo.py", "--query", sentinel,
                                            "--limit", "5", "--embed-mode", "hash"])
        self.assertFalse((self.root / "PWNED").exists())

    def test_vllm_launcher_env_exact(self):
        self.make_venv_fake()
        self.make_script_recorder("run_local_vllm.sh")
        env = self.tool_env()
        # Defaults, the direct CLI form and ambient values; CLI wins a conflict
        # on MODEL/PORT (TR434-F2).
        for task, args, ambient, expected in (
            ("local:llm", (), {}, {"ROLE": "reasoning"}),
            ("local:llm", ("MODEL=approved-local-model", "PORT=8100", "GPU_MEM=0.7",
                           "MAX_LEN=4096", "SEQS=4", "BUDGET_PROFILE=custom-profile"), {},
             {"ROLE": "reasoning", "MODEL": "approved-local-model", "PORT": "8100",
              "GPU_MEM": "0.7", "MAX_LEN": "4096", "SEQS": "4", "BUDGET_PROFILE": "custom-profile"}),
            ("local:llm", ("MODEL=cli-model", "PORT=8100"),
             {"MODEL": "ambient-model", "PORT": "9999"},
             {"ROLE": "reasoning", "MODEL": "cli-model", "PORT": "8100"}),
            ("local:llm", (), {"MODEL": "ambient-only-model", "PORT": "8200"},
             {"ROLE": "reasoning", "MODEL": "ambient-only-model", "PORT": "8200"}),
            ("local:embed", ("ROLE=x", "MODEL=m", "PORT=1234"), {},
             {"ROLE": "x", "MODEL": "m", "PORT": "1234"}),
        ):
            with self.subTest(task=task, args=args):
                self.reset_log()
                proc = self.run_task(task, *args, extra_env={**env, **ambient})
                self.assertEqual(proc.returncode, 0, proc.stdout)
                calls = self.script_calls("run_local_vllm.sh")
                self.assertEqual(len(calls), 1)
                self.assertEnvSubset(calls[0], expected)
                if not args:
                    budget = calls[0]["env"].get("BUDGET_PYTHON")
                    self.assertTrue(budget.startswith("/") and budget.endswith("/.venv/bin/python"), budget)

    def test_local_model_served_name_round_trip(self):
        self.make_venv_fake()
        self.make_script_recorder("run_local_vllm.sh")
        name = "vendor/model with spaces|literal;$(touch PWNED)"
        for task in ("local:llm", "local:embed", "local:rerank"):
            with self.subTest(task=task):
                self.reset_log()
                proc = self.run_task(task, "MODEL=/immutable/revision", f"SERVED_NAME={name}",
                                     extra_env=dict(self.tool_env(), SERVED_NAME="ambient-name"))
                self.assertEqual(proc.returncode, 0, proc.stdout)
                self.assertEnvSubset(self.script_calls("run_local_vllm.sh")[0],
                                     {"MODEL": "/immutable/revision", "SERVED_NAME": name})
                self.assertFalse((self.root / "PWNED").exists())
                self.reset_log()
                proc = self.run_task(task, extra_env=dict(self.tool_env(), SERVED_NAME="ambient-name"))
                self.assertEqual(proc.returncode, 0, proc.stdout)
                self.assertEnvSubset(self.script_calls("run_local_vllm.sh")[0],
                                     {"SERVED_NAME": "ambient-name"})

    def test_gateway_down_ignores_absent_resources(self):
        self.recorder_env = {"RECORDER_LOG": str(self.log), "RECORDER_TAG": "x", "RECORDER_EXIT": "1"}
        self.make_tool_recorder("docker")
        proc = self.run_task("local:gateway:down", extra_env=self.tool_env())
        self.assertEqual(proc.returncode, 0, proc.stdout)
        docker = [c["argv"] for c in self.tool_calls("docker")]
        self.assertEqual(docker, [
            ["stop", "local-litellm-gateway", "local-litellm-gateway-pg"],
            ["network", "rm", "local-litellm-gateway-net"]])
        self.reset_log()
        proc = self.run_task("local:gateway:down", "GATEWAY_NAME=g", "PG_NAME=p", "PG_NET=n",
                             extra_env=self.tool_env())
        self.assertEqual(proc.returncode, 0, proc.stdout)
        docker = [c["argv"] for c in self.tool_calls("docker")]
        self.assertEqual(docker, [["stop", "g", "p"], ["network", "rm", "n"]])

    def test_qdrant_tasks_delegate_to_helper(self):
        simulator_env = prepare_simulator(self.root, self.log)
        self.recorder_env = {"RECORDER_LOG": str(self.log), "RECORDER_TAG": "x", "RECORDER_EXIT": "0"}
        env = {**self.tool_env(), **simulator_env}
        proc = self.run_task("local:qdrant:up", "SIM_CONTAINER=custom", extra_env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        docker = [c["argv"] for c in self.tool_calls("docker") if c["argv"][:2] != ["image", "inspect"]]
        self.assertEqual(docker[0], ["container", "inspect", "custom"])
        self.assertIn("--name", docker[1])
        self.assertIn("custom", docker[1])
        self.reset_log()
        proc = self.run_task("local:qdrant:down", extra_env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertEqual([c["argv"] for c in self.tool_calls("docker")], [["stop", "qdrant-sim"]])
        self.reset_log()
        # Conflicting ambient vs CLI: CLI wins over ambient SIM_CONTAINER (TR434-F1)
        proc = self.run_task("local:qdrant:down", "SIM_CONTAINER=requested-sim",
                             extra_env=dict(env, SIM_CONTAINER="ambient-sim"))
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertEqual([c["argv"] for c in self.tool_calls("docker")], [["stop", "requested-sim"]])
        self.reset_log()
        proc = self.run_task("local:qdrant:up", "SIM_CONTAINER=requested-sim", "SIM_PORT=6334",
                             extra_env=dict(env, SIM_CONTAINER="ambient-sim", SIM_PORT="6333"))
        self.assertEqual(proc.returncode, 0, proc.stdout)
        docker = [c["argv"] for c in self.tool_calls("docker") if c["argv"][:2] != ["image", "inspect"]]
        self.assertEqual(docker[0], ["container", "inspect", "requested-sim"])
        self.assertIn("requested-sim", docker[1])
        self.assertIn("127.0.0.1:6334:6333", docker[1])
        self.reset_log()
        # Explicit empty fails closed (TR434-F1)
        proc = self.run_task("local:qdrant:up", "SIM_CONTAINER=", extra_env=env)
        self.assertNotEqual(proc.returncode, 0)

    def test_stack_forwards_only_set_vars(self):
        self.make_venv_fake()
        self.make_script_recorder("run_local_stack.sh")
        env = self.tool_env()
        for args, ambient, expected in (
            (("CORPUS_DIR=/data", "GATEWAY_PORT=4001", "GATEWAY_PROBE_MAX_TOKENS=512",
              "LOCAL_INGEST_PROGRESS=/private state/inventory.jsonl"),
             {"GATEWAY_PROBE_MAX_TOKENS": "16", "LOCAL_INGEST_PROGRESS": "ambient-inventory"},
             {"CORPUS_DIR": "/data", "GATEWAY_PORT": "4001", "GATEWAY_PROBE_MAX_TOKENS": "512",
              "LOCAL_INGEST_PROGRESS": "/private state/inventory.jsonl",
              "LOCAL_AGENT_PORT": None, "O2_PORT": None, "LOCAL_STACK_DRYRUN": None}),
            # Direct CLI and ambient LOCAL_STACK_DRYRUN both reach the script;
            # a conflicting CLI value wins (TR434-F2).
            (("LOCAL_STACK_DRYRUN=1",), {}, {"LOCAL_STACK_DRYRUN": "1"}),
            ((), {"LOCAL_STACK_DRYRUN": "1"}, {"LOCAL_STACK_DRYRUN": "1"}),
            (("LOCAL_STACK_DRYRUN=0",), {"LOCAL_STACK_DRYRUN": "1"}, {"LOCAL_STACK_DRYRUN": "0"}),
        ):
            with self.subTest(args=args):
                self.reset_log()
                proc = self.run_task("local:stack", *args, extra_env={**env, **ambient})
                self.assertEqual(proc.returncode, 0, proc.stdout)
                calls = self.script_calls("run_local_stack.sh")
                self.assertEqual(len(calls), 1)
                self.assertEnvSubset(calls[0], expected)

    def test_stack_explicit_empty_progress_overrides_ambient_to_the_default(self):
        self.make_venv_fake()
        self.make_script_recorder("run_local_stack.sh")
        env = dict(self.tool_env(), LOCAL_INGEST_PROGRESS="/old/inventory.jsonl")
        proc = self.run_task("local:stack", "LOCAL_INGEST_PROGRESS=", extra_env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        call = self.script_calls("run_local_stack.sh")[0]
        self.assertEnvSubset(call, {"LOCAL_INGEST_PROGRESS": None})
        shutil.copyfile(REPO / "scripts/run_local_stack.sh", self.root / "scripts/run_local_stack.sh")
        logs = self.root / "default logs"
        proc = self.run_task("local:stack", "LOCAL_INGEST_PROGRESS=", "LOCAL_STACK_DRYRUN=1",
                             f"CORPUS_DIR={self.root}", extra_env=dict(env, LOCAL_STACK_LOG_DIR=str(logs)))
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertIn(f"--progress {logs}/local-stack-ingest-progress.jsonl", proc.stdout)
        self.assertNotIn("/old/inventory.jsonl", proc.stdout)

    def test_stack_forwards_reingest_only_when_selected(self):
        # Issue #737: the contract's resume remedy reaches the supervisor only
        # as an explicit choice; an explicit empty value disarms an ambient one.
        self.make_venv_fake()
        self.make_script_recorder("run_local_stack.sh")
        env = self.tool_env()
        for args, ambient, expected in (((), None, None), (("LOCAL_INGEST_REINGEST=1",), None, "1"),
                                        (("LOCAL_INGEST_REINGEST=",), "1", None)):
            extra = env if ambient is None else dict(env, LOCAL_INGEST_REINGEST=ambient)
            proc = self.run_task("local:stack", *args, extra_env=extra)
            self.assertEqual(proc.returncode, 0, proc.stdout)
            self.assertEnvSubset(self.script_calls("run_local_stack.sh")[0], {"LOCAL_INGEST_REINGEST": expected})
            self.reset_log()
        shutil.copyfile(REPO / "scripts/run_local_stack.sh", self.root / "scripts/run_local_stack.sh")
        proc = self.run_task("local:stack", "LOCAL_INGEST_REINGEST=1", "LOCAL_STACK_DRYRUN=1",
                             f"CORPUS_DIR={self.root}", extra_env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertIn("--reingest (collection", proc.stdout)
        proc = self.run_task("local:stack", "LOCAL_INGEST_REINGEST=", "LOCAL_STACK_DRYRUN=1",
                             f"CORPUS_DIR={self.root}", extra_env=dict(env, LOCAL_INGEST_REINGEST="1"))
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertNotIn("--reingest", proc.stdout)

    def test_qdrant_forward_bridges_explicit_inputs_and_requires_a_namespace(self):
        # Issue #751: one supervised loopback forward; values travel as argv.
        self.make_venv_fake()
        proc = self.run_task("local:qdrant:forward", extra_env=self.recorder_env)
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(self.pip_calls(), [])
        proc = self.run_task("local:qdrant:forward", "QDRANT_FORWARD_NAMESPACE=rag-colab-706-4096",
                             "QDRANT_FORWARD_KUBECONFIG=/private kube/config", "QDRANT_FORWARD_CONTEXT=kind-rag-kind",
                             extra_env=self.recorder_env)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertEqual(self.pip_calls()[0]["argv"], [
            "scripts/kube_forward.py", "--namespace", "rag-colab-706-4096", "--service", "qdrant",
            "--local-port", "16333", "--remote-port", "6333", "--kubectl", "kubectl",
            "--kubeconfig", "/private kube/config", "--context", "kind-rag-kind"])

    def test_agent_stream_port_and_ui(self):
        self.make_venv_fake()
        env = self.tool_env()
        proc = self.run_task("local:agent", extra_env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        calls = self.pip_calls()
        self.assertEqual(len(calls), 1)
        self.assertEnvSubset(calls[0], {"LLM_STREAM": "true", "UI_ENABLED": None})
        self.assertIn("--port", calls[0]["argv"])
        self.assertEqual(calls[0]["argv"][calls[0]["argv"].index("--port") + 1], "8080")
        self.reset_log()
        proc = self.run_task("local:agent", "UI_ENABLED=true", "PORT=9090", extra_env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        calls = self.pip_calls()
        self.assertEnvSubset(calls[0], {"LLM_STREAM": "true", "UI_ENABLED": "true"})
        self.assertEqual(calls[0]["argv"][calls[0]["argv"].index("--port") + 1], "9090")

    def test_sim_and_load_use_fixed_tiers(self):
        self.make_venv_fake()
        env = self.tool_env()
        for task, profile, command in (
            ("qa:sim", "sim", ["-m", "pytest", "-m", "integration",
                               "--ignore=tests/test_load_tier.py",
                               "--ignore=tests/test_ha_cluster.py", "-v", "-rs"]),
            ("qa:load", "load", ["-m", "pytest", "-m", "integration", "tests/test_load_tier.py", "-v"]),
            ("qa:ha", "ha", ["-m", "pytest", "-m", "integration", "tests/test_ha_cluster.py", "-v"]),
        ):
            with self.subTest(task=task):
                self.reset_log()
                proc = self.run_task(task, extra_env=env)
                self.assertEqual(proc.returncode, 0, proc.stdout)
                calls = self.pip_calls()
                self.assertEqual(calls[0]["argv"],
                                 ["scripts/agent_doctor.py", "--profile", profile, "--python", ".venv/bin/python"])
                self.assertEqual(calls[1]["argv"], command)

    def test_explicit_empty_operator_stays_unset_and_absent_never_defaults(self):
        self.recorder_env = {"RECORDER_LOG": str(self.log), "RECORDER_TAG": "x", "RECORDER_EXIT": "0"}
        self.make_airgap_fixtures({"INTERNAL_REGISTRY": "file-reg"})
        self.make_airgap_stage_double("deploy.sh")
        proc = self.run_task("airgap:deploy", "INTERNAL_REGISTRY=", extra_env=self.tool_env())
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertEqual(self.airgap_calls()[0]["resolved"]["INTERNAL_REGISTRY"], "file-reg")
        self.reset_log()
        self.make_airgap_fixtures({})
        proc = self.run_task("airgap:deploy", extra_env=self.tool_env())
        self.assertEqual(proc.returncode, 0, proc.stdout)
        resolved = self.airgap_calls()[0]["resolved"]
        self.assertEqual((resolved["QUERY"], resolved["EMBED_MODE"]), ("", ""))

    # Operator stages and the script each Task wrapper runs (retire-legacy's
    # script name differs from the task name).
    AIRGAP_STAGES: ClassVar[dict[str, str]] = {"pack": "pack.sh", "load": "load.sh", "deploy": "deploy.sh",
                     "ingest": "ingest.sh", "smoke": "smoke.sh", "validate": "validate.sh",
                     "pipeline": "pipeline.sh", "retire-legacy": "retire_legacy.sh", "config": "config.sh"}
    # airgap.env.example names these two as GitLab CI/CD variables read by
    # .gitlab-ci.yml, "not from this file"; no air-gap script reads them.
    CI_ONLY_EXAMPLE_NAMES: ClassVar[frozenset[str]] = frozenset({"CI_APPROVED_REGISTRY", "CI_PYTHON_IMAGE"})

    @staticmethod
    def example_operator_keys() -> set[str]:
        """Every key airgap.env.example assigns or shows commented out,
        derived from the file itself (never a copied list)."""
        text = (REPO / "airgap.env.example").read_text(encoding="utf-8")
        return set(re.findall(r"(?m)^#?[ \t]*([A-Z][A-Z0-9_]*)=", text)) - TaskContractsTests.CI_ONLY_EXAMPLE_NAMES

    def test_ci_only_example_names_are_not_operator_keys(self):
        text = (REPO / "airgap.env.example").read_text(encoding="utf-8")
        gitlab = (REPO / ".gitlab-ci.yml").read_text(encoding="utf-8")
        airgap = "".join(p.read_text(encoding="utf-8") for p in (REPO / "scripts/airgap").iterdir() if p.is_file())
        for name in self.CI_ONLY_EXAMPLE_NAMES:
            self.assertRegex(text, rf"(?m)^#[ \t]*{name}=", name)
            self.assertIn(name, gitlab, name)
            self.assertIsNone(re.search(rf"\b{name}\b", airgap), name)

    def test_every_example_key_crosses_the_task_cli_and_beats_the_file(self):
        """#1118 B1: each airgap.env.example key (plus the retired keys, which
        must reach their refusal) arrives through every operator stage from the
        Task CLI, and an ambient value beats the file through the real common.sh
        snapshot. A new example key that misses OPERATOR_ENV_KEYS or the Task
        bridge fails here instead of being silently dropped or file-won."""
        from scripts.airgap.model_config import RETIRED_KEYS

        keys = sorted(self.example_operator_keys())
        retired = sorted(key for key, _, _ in RETIRED_KEYS)
        self.assertGreater(len(keys), 90)
        common = (REPO / "scripts/airgap/common.sh").read_text(encoding="utf-8")
        snapshot = set(re.search(r'OPERATOR_ENV_KEYS="([^"]+)"', common).group(1).split())
        self.assertEqual(sorted(set(keys) - snapshot), [], "missing from OPERATOR_ENV_KEYS (file would win)")
        self.assertEqual(sorted(set(retired) & snapshot), [], "retired keys are refused, not snapshotted")
        self.make_airgap_fixtures({key: f"file-{key}" for key in keys})
        self.recorder_env = {"RECORDER_LOG": str(self.log)}
        recorded = keys + retired
        for script in self.AIRGAP_STAGES.values():
            (self.root / "scripts/airgap" / script).write_text(
                '#!/bin/sh\n. "$(dirname "$0")/common.sh"\npython3 - <<\'PY\'\nimport json, os\n'
                + f'keys = {recorded!r}\n'
                + 'with open(os.environ["RECORDER_LOG"], "a") as fh:\n'
                + '    fh.write(json.dumps({k: os.environ.get(k) for k in keys}) + "\\n")\nPY\n',
                encoding="utf-8")
        cli = {key: f"cli {key} Ω ;$(touch SENTINEL) ' \"\t\nend" for key in recorded}
        ambient = {key: f"ambient-{key}" for key in keys}
        for stage in self.AIRGAP_STAGES:
            for mode in ("cli", "ambient"):
                with self.subTest(stage=stage, mode=mode):
                    self.log.unlink(missing_ok=True)
                    args = tuple(f"{k}={v}" for k, v in cli.items()) if mode == "cli" else ()
                    proc = self.run_task(f"airgap:{stage}", *args, extra_env={**self.tool_env(), **ambient})
                    self.assertEqual(proc.returncode, 0, proc.stdout)
                    got = json.loads(self.log.read_text(encoding="utf-8"))
                    if mode == "cli":
                        self.assertEqual(got, cli)
                    else:
                        self.assertEqual({k: got[k] for k in keys}, ambient)
                        self.assertEqual({k: got[k] for k in retired}, dict.fromkeys(retired, ""))
                    self.assertFalse((self.root / "SENTINEL").exists())

    def test_task_cli_forwards_the_retired_keys_to_their_refusal(self):
        """#1070 review B1, #1118 B1: `run-task airgap:validate OPENSHIFT_NAMESPACE=x`
        reaches common.sh's retired-key refusal instead of being dropped: the
        stage refuses with the fixed migration text, never the value."""
        from scripts.airgap.model_config import RETIRED_KEYS

        self.make_airgap_fixtures({})
        shutil.copy(REPO / "scripts/airgap/model_config.py", self.root / "scripts/airgap/model_config.py")
        self.recorder_env = {"RECORDER_LOG": str(self.log)}
        for script in self.AIRGAP_STAGES.values():
            (self.root / "scripts/airgap" / script).write_text(
                '#!/bin/sh\n. "$(dirname "$0")/common.sh"\nrefuse_retired_keys\n'
                'echo reached >> "$RECORDER_LOG"\n', encoding="utf-8")
        cases = [("validate", key, ref) for key, ref, _ in RETIRED_KEYS]
        cases += [(stage, "OPENSHIFT_NAMESPACE", "547d04d") for stage in self.AIRGAP_STAGES]
        for stage, key, ref in cases:
            with self.subTest(stage=stage, key=key):
                self.log.unlink(missing_ok=True)
                proc = self.run_task(f"airgap:{stage}", f"{key}=retired-sentinel-value",
                                     extra_env=self.tool_env())
                self.assertNotEqual(proc.returncode, 0, proc.stdout)
                self.assertIn(f"{key} (retired in {ref})", proc.stdout)
                self.assertNotIn("retired-sentinel-value", proc.stdout)
                self.assertFalse(self.log.exists(), "the stage must not run past the refusal")
        # The next ordinary invocation, without the retired key, runs.
        proc = self.run_task("airgap:validate", extra_env=self.tool_env())
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertEqual(self.log.read_text(encoding="utf-8"), "reached\n")

    def test_retire_legacy_wrapper_passes_flags_after_the_separator(self):
        self.make_airgap_fixtures({})
        self.make_script_recorder("airgap/retire_legacy.sh")
        self.recorder_env = {"RECORDER_LOG": str(self.log), "RECORDER_TAG": "x", "RECORDER_EXIT": "0"}
        proc = self.run_task("airgap:retire-legacy", "--", "--stage", "copy",
                             "--confirm", "mainframe_manuals", "--space-verified",
                             extra_env=self.tool_env())
        self.assertEqual(proc.returncode, 0, proc.stdout)
        calls = self.script_calls("airgap/retire_legacy.sh")
        self.assertEqual([c["argv"] for c in calls],
                         [["--stage", "copy", "--confirm", "mainframe_manuals", "--space-verified"]])
        self.assertEqual(calls[0]["cwd"], str(self.root))

    def test_bridge_set_matches_operator_keys(self):
        common = (REPO / "scripts/airgap/common.sh").read_text(encoding="utf-8")
        keys = re.search(r'OPERATOR_ENV_KEYS="([^"]+)"', common).group(1).split()
        self.assertIn("AIRGAP_ENV", keys, "AIRGAP_ENV must be an operator key")
        self.make_airgap_fixtures({})
        self.recorder_env = {"RECORDER_LOG": str(self.log)}
        values = {key: f"cli {key} Ω ;$(touch SENTINEL) ' \"\t\nend" for key in keys}
        values.update(AIRGAP_ENV=str(self.root / "airgap.env"),
                      AIRGAP_DRYRUN="0", UI_ENABLED="false")
        ambient = {key: f"ambient {key}" for key in keys}
        # Exercise the public stages, not the number/indentation of YAML maps.
        # Existing precedence cases below separately exercise real common.sh.
        for stage in ("pack", "load", "deploy", "ingest", "smoke", "validate", "pipeline"):
            script = self.root / "scripts/airgap" / f"{stage}.sh"
            script.write_text(
                '#!/bin/sh\npython3 - <<\'PY\'\nimport json, os\n'
                + f'keys = {keys!r}\n'
                + 'with open(os.environ["RECORDER_LOG"], "a") as fh:\n'
                + '    fh.write(json.dumps({k: os.environ.get(k) for k in keys}) + "\\n")\nPY\n',
                encoding="utf-8")
            for mode in ("cli", "ambient", "empty"):
                with self.subTest(stage=stage, mode=mode):
                    self.reset_log()
                    expected = values if mode == "cli" else ambient if mode == "ambient" else dict.fromkeys(keys, "")
                    args = () if mode == "ambient" else tuple(f"{k}={v}" for k, v in expected.items())
                    proc = self.run_task(f"airgap:{stage}", *args,
                                         extra_env={**self.tool_env(), **ambient})
                    self.assertEqual(proc.returncode, 0, proc.stdout)
                    self.assertEqual(json.loads(self.log.read_text(encoding="utf-8")), expected)
                    self.assertFalse((self.root / "SENTINEL").exists())

    def test_operator_precedence_three_way_conflict(self):
        # Three conflicting values: ambient env, CLI, and env file (TR435-F1)
        # CLI wins over ambient and file; ambient wins over file.
        self.recorder_env = {"RECORDER_LOG": str(self.log), "RECORDER_TAG": "x", "RECORDER_EXIT": "0"}
        self.make_airgap_fixtures({"INTERNAL_REGISTRY": "file-reg", "NAMESPACE": "file-ns", "CORPUS_PVC": "file-pvc"})
        self.make_airgap_stage_double("deploy.sh")
        proc = self.run_task("airgap:deploy", "NAMESPACE=cli-ns",
                             extra_env=dict(self.tool_env(), NAMESPACE="ambient-ns", INTERNAL_REGISTRY="ambient-reg"))
        self.assertEqual(proc.returncode, 0, proc.stdout)
        resolved = self.airgap_calls()[0]["resolved"]
        self.assertEqual(resolved["NAMESPACE"], "cli-ns", "CLI must override ambient and file")
        self.assertEqual(resolved["INTERNAL_REGISTRY"], "ambient-reg", "ambient must override file when CLI unset")
        self.assertEqual(resolved["CORPUS_PVC"], "file-pvc", "file applies when CLI and ambient unset")

    def test_airgap_env_selector_cli_and_ambient_precedence(self):
        # TR435-F2: AIRGAP_ENV selector directs common.sh to source the chosen file
        self.recorder_env = {"RECORDER_LOG": str(self.log), "RECORDER_TAG": "x", "RECORDER_EXIT": "0"}
        # Default airgap.env
        self.make_airgap_fixtures({"INTERNAL_REGISTRY": "default-file-reg", "NAMESPACE": "default-file-ns"})
        # Custom file
        custom_env = self.root / "custom.env"
        custom_env.write_text("INTERNAL_REGISTRY=custom-file-reg\nNAMESPACE=custom-file-ns\n", encoding="utf-8")
        # Ambient env file
        ambient_env = self.root / "ambient.env"
        ambient_env.write_text("INTERNAL_REGISTRY=ambient-file-reg\nNAMESPACE=ambient-file-ns\n", encoding="utf-8")
        self.make_airgap_stage_double("deploy.sh")
        # CLI selector overrides ambient selector and default airgap.env
        proc = self.run_task("airgap:deploy", f"AIRGAP_ENV={custom_env}",
                             extra_env=dict(self.tool_env(), AIRGAP_ENV=str(ambient_env)))
        self.assertEqual(proc.returncode, 0, proc.stdout)
        resolved = self.airgap_calls()[0]["resolved"]
        self.assertEqual(resolved["INTERNAL_REGISTRY"], "custom-file-reg")
        self.assertEqual(resolved["NAMESPACE"], "custom-file-ns")
        self.reset_log()
        # Ambient selector applies when CLI selector unset
        proc = self.run_task("airgap:deploy",
                             extra_env=dict(self.tool_env(), AIRGAP_ENV=str(ambient_env)))
        self.assertEqual(proc.returncode, 0, proc.stdout)
        resolved = self.airgap_calls()[0]["resolved"]
        self.assertEqual(resolved["INTERNAL_REGISTRY"], "ambient-file-reg")
        self.assertEqual(resolved["NAMESPACE"], "ambient-file-ns")

    def test_airgap_env_missing_file_fails_task_invocation(self):
        # Issue #478: Task invocation parses through the same shipped
        # common.sh, so a missing selection refuses identically and the
        # stage double (recorder) is never reached — zero mutations.
        self.recorder_env = {"RECORDER_LOG": str(self.log), "RECORDER_TAG": "x", "RECORDER_EXIT": "0"}
        self.make_airgap_fixtures({"INTERNAL_REGISTRY": "default-file-reg", "NAMESPACE": "default-file-ns"})
        self.make_airgap_stage_double("deploy.sh")
        missing = self.root / "poc-478-missing.env"
        self.assertFalse(missing.exists())
        proc = self.run_task("airgap:deploy", f"AIRGAP_ENV={missing}",
                             extra_env=dict(self.tool_env(), AIRGAP_ENV=str(missing)))
        self.assertNotEqual(proc.returncode, 0)
        # run_task merges stderr into stdout.
        self.assertIn(f"AIRGAP_ENV selects '{missing}'", proc.stdout)
        self.assertEqual(self.airgap_calls(), [])

    def test_dryrun_fixed_params_win(self):
        self.recorder_env = {"RECORDER_LOG": str(self.log), "RECORDER_TAG": "x", "RECORDER_EXIT": "0"}
        self.make_airgap_fixtures({"INTERNAL_REGISTRY": "file-reg"})
        self.make_airgap_stage_double("pipeline.sh")
        # An ambient opt-out (CI job environments set one) does not turn the
        # default-on front end off in the fixed dry-run (#1118 B2).
        proc = self.run_task("airgap:dryrun", "INTERNAL_REGISTRY=evil-reg", "OPENWEBUI_HOST=evil.example",
                             extra_env=dict(self.tool_env(), OPENWEBUI_ENABLED="false"))
        self.assertEqual(proc.returncode, 0, proc.stdout)
        calls = self.airgap_calls()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["argv"], ["--dry-run"])
        resolved = calls[0]["resolved"]
        self.assertEqual(resolved["AIRGAP_DRYRUN"], "1")
        self.assertEqual(resolved["INTERNAL_REGISTRY"], "registry.example.internal/mainframe-rag")
        self.assertEqual(resolved["NAMESPACE"], "mainframe-rag")
        self.assertEqual(resolved["STORAGE_CLASS"], "gp3-csi")
        self.assertIsNone(resolved["QUERY"], "unrelated keys stay absent, never defaulted")
        # The fake site inputs of charts/mainframe-rag/ci/openwebui-site-values.yaml.
        self.assertEqual({k: resolved[k] for k in resolved if k.startswith("OPENWEBUI_")}, {
            "OPENWEBUI_ENABLED": "true",
            "OPENWEBUI_SECRET": "owui-test-secrets",
            "OPENWEBUI_HOST": "docs.example.invalid",
            "OPENWEBUI_OIDC_PROVIDER_URL": "https://idp.example.invalid/.well-known/openid-configuration",
            "OPENWEBUI_OIDC_CLIENT_ID": "test-client",
            "OPENWEBUI_OIDC_ALLOWED_ROLES": "test-users",
            "OPENWEBUI_OIDC_ADMIN_ROLES": "test-admins",
            "OPENWEBUI_IDP_EGRESS_CIDRS": "192.0.2.0/24",
        })
        self.assertEqual(resolved["ROUTE_DESTINATION_CA_FILE"], "charts/mainframe-rag/ci/openwebui-route-ca.pem")

    def test_dev_setup_completion_stamp(self):
        # dev:setup requires both .venv/bin/python AND .venv/.setup-complete.
        # If .venv/bin/python exists but .setup-complete is missing (simulated failed pip install),
        # dev:setup must NOT skip; it must re-run cmds.
        self.recorder_env = {"RECORDER_LOG": str(self.log), "RECORDER_TAG": "x", "RECORDER_EXIT": "0"}
        self.make_tool_recorder("fake-pip")
        py_path = self.root / "bin/fakepy"
        py_path.write_text(
            '#!/bin/sh\n'
            'if [ "$1" = "scripts/prepare_python.py" ]; then\n'
            '    mkdir -p .venv/bin\n'
            '    touch .venv/bin/python\n'
            '    chmod +x .venv/bin/python\n'
            '    exit 0\n'
            'fi\n'
            'exit 0\n',
            encoding="utf-8")
        py_path.chmod(0o755)

        # 1. First run: status fails, cmds run, stamp is created
        proc = self.run_task("dev:setup", "PY=fakepy", extra_env=self.tool_env())
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertTrue((self.root / ".venv/.setup-complete").is_file(), "stamp must be written on success")

        # 2. Status passes when stamp exists (up-to-date)
        proc = self.run_task("dev:setup", "PY=fakepy", extra_env=self.tool_env())
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertIn('Task "dev:setup" is up to date', proc.stdout)

        # 3. If stamp is removed while interpreter exists (partial setup), status fails and it re-runs
        (self.root / ".venv/.setup-complete").unlink()
        proc = self.run_task("dev:setup", "PY=fakepy", extra_env=self.tool_env())
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertNotIn('Task "dev:setup" is up to date', proc.stdout)
        self.assertTrue((self.root / ".venv/.setup-complete").is_file(), "stamp re-created on retry")

    def test_dev_clean_bounded_retention(self):
        self.recorder_env = {"RECORDER_LOG": str(self.log), "RECORDER_TAG": "x", "RECORDER_EXIT": "0"}
        keepers = [".tools/bin/task", "dist/keep.tar", "airgap.env"]
        removable = [".venv/bin/python", ".pytest_cache/x", ".mypy_cache/x", ".ruff_cache/x",
                     "bundles/wheelhouse/f.whl", "output/demo-pdfs/a.pdf",
                     "dist/drop.txt", "dist/scratch/y"]
        for name in keepers + removable:
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("fixture", encoding="utf-8")
        (self.root / ".tools/bin/task").chmod(0o755)
        proc = self.run_task("dev:clean", extra_env=self.tool_env())
        self.assertEqual(proc.returncode, 0, proc.stdout)
        for name in removable:
            self.assertFalse((self.root / name).exists(), name)
        for name in keepers:
            self.assertTrue((self.root / name).is_file(), name)
        self.assertTrue((self.root / "Taskfile.yml").is_file(), "tracked sources survive clean")
        self.assertTrue((self.root / "dist").is_dir(), "dist survives for its kept archives")

if __name__ == "__main__":
    unittest.main()
