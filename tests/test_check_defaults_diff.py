"""scripts/check_defaults_diff.py: the default sites a diff adds, changes or removes, and the
PR-body gate over them. Each test writes a base and a head commit into a fresh git repository."""
from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from scripts import check_defaults_diff as cdd

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_defaults_diff.py"


class Repo:
    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "scanner@example.invalid")
        self.git("config", "user.name", "scanner")
        self.git("config", "commit.gpgsign", "false")

    def git(self, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True,
                              text=True).stdout

    def commit(self, files: dict[str, str], tag: str) -> None:
        for path, text in files.items():
            target = self.root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(textwrap.dedent(text).lstrip("\n"), encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", tag)
        self.git("tag", tag)

    def changes(self) -> list[cdd.Change]:
        return cdd.scan(self.root, "base", "head")


def diff(tmp_path: Path, base: dict[str, str], head: dict[str, str]) -> list[cdd.Change]:
    repo = Repo(tmp_path / "repo")
    repo.commit(base, "base")
    repo.commit(head, "head")
    return repo.changes()


def rows(changes: list[cdd.Change]) -> set[tuple[str, str, str, str, str]]:
    return {(c.status, c.kind, c.ident, c.old, c.new) for c in changes}


# --- Python sites ----------------------------------------------------------------------------

def test_module_and_class_constants_compare_by_value(tmp_path):
    base = {"pkg/limits.py": """
        PAGE_BYTES = 64 * 1024
        SHIFTED = 1 << 20
        RATE: float = 0.5
        NAMES = ("alpha", "beta")
        CHOICES = frozenset(("a", "b"))
        PATTERN = re.compile(r"[a-z]{1,8}")
        GONE = 3
        __all__ = ["PAGE_BYTES"]

        class Policy:
            attempts = 3
            label: str = "plain"
        """}
    head = {"pkg/limits.py": """
        import re

        PAGE_BYTES = 65536
        SHIFTED = 1 << 21
        RATE: float = 0.75
        NAMES = ("alpha", "beta", "gamma")
        CHOICES = frozenset(("a", "b"))
        PATTERN = re.compile(r"[a-z]{1,16}")
        NEW_LIMIT = 9
        __all__ = ["PAGE_BYTES", "NEW_LIMIT"]

        class Policy:
            attempts = 5
            label: str = "plain"
        """}
    assert rows(diff(tmp_path, base, head)) == {
        ("changed", "constant", "SHIFTED", "1 << 20", "1 << 21"),
        ("changed", "constant", "RATE", "0.5", "0.75"),
        ("changed", "constant", "NAMES", "('alpha', 'beta')", "('alpha', 'beta', 'gamma')"),
        ("changed", "text", "PATTERN", "re.compile('[a-z]{1,8}')", "re.compile('[a-z]{1,16}')"),
        ("added", "constant", "NEW_LIMIT", "", "9"),
        ("removed", "constant", "GONE", "3", ""),
        ("changed", "constant", "Policy.attempts", "3", "5"),
    }


def test_set_literals_compare_as_sets(tmp_path):
    base = {"pkg/sets.py": 'KINDS = {"prose", "table", "code"}\n'}
    head = {"pkg/sets.py": 'KINDS = {"code", "prose", "table"}\n'}
    assert diff(tmp_path, base, head) == []


def test_a_second_assignment_of_a_name_is_an_addition_where_it_was_written(tmp_path):
    base = {"pkg/tail.py": "TAIL = 64 * 1024\nOTHER = 1\n"}
    head = {"pkg/tail.py": "TAIL = 64 * 1024\nOTHER = 1\nTAIL = 65536\n"}
    [change] = diff(tmp_path, base, head)
    assert (change.status, change.ident, change.line, change.new) == ("added", "TAIL", 3, "65536")


def test_moving_code_or_reformatting_a_value_is_not_a_change(tmp_path):
    base = {"pkg/move.py": """
        LIMIT = 10

        def first():
            run(timeout=30)
        """}
    head = {"pkg/move.py": """
        '''A docstring that pushes every line down.'''

        LIMIT = (
            10
        )


        def second():
            run(timeout=30)
        """}
    assert diff(tmp_path, base, head) == []


def test_an_inserted_twin_is_reported_at_its_own_line(tmp_path):
    base = {"pkg/keys.py": """
        KEYS = [
            Key("A_ONE", SECTION, min_value=1),
            Key("A_TWO", SECTION, min_value=1),
        ]
        """}
    head = {"pkg/keys.py": """
        KEYS = [
            Key("A_ONE", SECTION, min_value=1),
            Key("A_NEW", SECTION, min_value=1),
            Key("A_TWO", SECTION, min_value=1),
        ]
        """}
    assert [(c.status, c.ident, c.line) for c in diff(tmp_path, base, head)] == [
        ("added", "Key(min_value=)", 3)]


def test_field_defaults_and_bounds_but_not_descriptions(tmp_path):
    base = {"pkg/settings.py": """
        class Settings(BaseSettings):
            batch: int = Field(default=16, ge=1, le=256, description="old words")
            ratio: float = Field(0.5, ge=0)
            plain_timeout_s: int = 30
        """}
    head = {"pkg/settings.py": """
        class Settings(BaseSettings):
            batch: int = Field(default=16, ge=1, le=512, description="new words")
            ratio: float = Field(0.5, ge=0)
            plain_timeout_s: int = 45
        """}
    assert rows(diff(tmp_path, base, head)) == {
        ("changed", "field", "Settings.batch", "default=16, ge=1, le=256",
         "default=16, ge=1, le=512"),
        ("changed", "constant", "Settings.plain_timeout_s", "30", "45"),
    }


def test_prompt_constants_report_any_byte_change_without_printing_the_text(tmp_path):
    base = {"src/pkg/answer.py": """
        SYSTEM_PROMPT = "Answer briefly." + SUFFIX
        EXTRA_INSTRUCTIONS = f"Cite {SOURCE}."
        PROMPT_WORDS = ("PROMPT",)
        """}
    head = {"src/pkg/answer.py": """
        SYSTEM_PROMPT = "Answer briefly and cite." + SUFFIX
        EXTRA_INSTRUCTIONS = f"Cite {SOURCE}."
        PROMPT_WORDS = ("PROMPT", "TEMPLATE")
        """}
    change, words = diff(tmp_path, base, head)
    assert (words.kind, words.new) == ("constant", "('PROMPT', 'TEMPLATE')")
    assert (change.status, change.kind, change.ident) == ("changed", "prompt", "SYSTEM_PROMPT")
    assert change.old.startswith("sha256 ") and change.new.startswith("prompt bytes changed (sha256 ")
    assert change.old[7:] not in change.new and "Answer" not in change.old + change.new


def test_parameter_defaults_skip_none_and_callables(tmp_path):
    base = {"pkg/api.py": """
        def fetch(url, retries=3, *, budget=DEFAULT_BUDGET, clock=time.time, cwd=None):
            pass

        class Client:
            def call(self, wait_s=1.5):
                pass
        """}
    head = {"pkg/api.py": """
        def fetch(url, retries=4, *, budget=LARGE_BUDGET, clock=time.monotonic, cwd=None,
                  label=""):
            pass

        class Client:
            def call(self, wait_s=None):
                pass
        """}
    assert rows(diff(tmp_path, base, head)) == {
        ("changed", "param", "fetch(retries=)", "3", "4"),
        ("changed", "param", "fetch(budget=)", "DEFAULT_BUDGET", "LARGE_BUDGET"),
        ("removed", "param", "Client.call(wait_s=)", "1.5", ""),
    }


def test_argparse_defaults(tmp_path):
    base = {"tools/cli.py": """
        def parser():
            p = argparse.ArgumentParser()
            p.add_argument("-n", "--older-than", type=int, default=7)
            p.add_argument("--name", default=None)
            p.set_defaults(mode="fast", handler=run)
            return p
        """}
    head = {"tools/cli.py": """
        def parser():
            p = argparse.ArgumentParser()
            p.add_argument("-n", "--older-than", type=int, default=14)
            p.add_argument("--name", default=None)
            p.add_argument("--every", default=CHECK_S)
            p.set_defaults(mode="slow", handler=run)
            return p
        """}
    assert rows(diff(tmp_path, base, head)) == {
        ("changed", "argparse", "--older-than", "7", "14"),
        ("added", "argparse", "--every", "", "CHECK_S"),
        ("changed", "argparse", "mode=", "'fast'", "'slow'"),
    }


def test_environment_fallbacks_through_os_and_the_repositorys_helpers(tmp_path):
    base = {"pkg/env.py": """
        def load(values):
            host = os.environ.get("APP_HOST", "localhost")
            port = _int("APP_PORT", 21)
            cpus = count(values, "APP_TOOL_CPUS", DEFAULT_CPUS, 64)
            advisor = on_off(values, "APP_ADVISOR", "on")
            label = values.get("APP_LABEL") or "Z"
            token = os.getenv("APP_TOKEN", "")
            flags = getattr(os, "O_NOFOLLOW", 0)
            env.pop("APP_GONE", None)
        """}
    head = {"pkg/env.py": """
        def load(values):
            host = os.environ.get("APP_HOST", "0.0.0.0")
            port = _int("APP_PORT", 2121)
            cpus = count(values, "APP_TOOL_CPUS", DEFAULT_CPUS, 128)
            advisor = on_off(values, "APP_ADVISOR", "off")
            label = values.get("APP_LABEL") or "z"
            token = os.getenv("APP_TOKEN", "")
            flags = getattr(os, "O_NOFOLLOW", 1)
            env.pop("APP_GONE", "x")
            os.environ.setdefault("APP_RUNTIME_DIR", "/run/app")
        """}
    assert rows(diff(tmp_path, base, head)) == {
        ("changed", "env", "APP_HOST", "'localhost'", "'0.0.0.0'"),
        ("changed", "env", "APP_PORT", "21", "2121"),
        ("changed", "env", "APP_TOOL_CPUS", "DEFAULT_CPUS, 64", "DEFAULT_CPUS, 128"),
        ("changed", "env", "APP_ADVISOR", "'on'", "'off'"),
        ("changed", "env", "APP_LABEL", "or 'Z'", "or 'z'"),
        ("added", "env", "APP_RUNTIME_DIR", "", "'/run/app'"),
    }


def test_limit_named_keyword_arguments(tmp_path):
    base = {"pkg/calls.py": """
        def work():
            run(cmd, timeout=120, check=True)
            connect(path, max_retries=3, mode="ro")
            fetch(url, read_timeout=None, chunk_bytes=4096, key=values.get("x"))
            show(width=80)
        """}
    head = {"pkg/calls.py": """
        def work():
            run(cmd, timeout=1300, check=False)
            connect(path, max_retries=3, mode="rw")
            fetch(url, read_timeout=5.0, chunk_bytes=8192, key=values.get("y"))
            show(width=120)
        """}
    assert rows(diff(tmp_path, base, head)) == {
        ("changed", "kwarg", "run(timeout=)", "120", "1300"),
        ("changed", "kwarg", "fetch(read_timeout=)", "None", "5.0"),
        ("changed", "kwarg", "fetch(chunk_bytes=)", "4096", "8192"),
    }


@pytest.mark.parametrize("name", ["timeout", "connect_timeout", "retries", "max_items", "min_free",
                                  "poll_s", "wait_ms", "body_bytes", "limit", "backoff",
                                  "page_size", "max_tokens"])
def test_limit_name_accepts_bounds_retries_and_units(name):
    assert cdd.limit_name(name)


@pytest.mark.parametrize("name", ["mode", "check", "encoding", "name", "text", "cwd", "status",
                                  "maximal", "sizes_seen"])
def test_limit_name_rejects_switches_and_labels(name):
    assert not cdd.limit_name(name)


def test_ordered_comparisons_against_literals_are_bounds(tmp_path):
    base = {"pkg/check.py": """
        def days(value):
            if int(value) > 3650:
                raise ValueError
            if not 1 <= int(value) <= 64:
                raise ValueError
            if free < 2 * before:
                return False
            if not 2 <= floor <= 1 << 20:
                return False
            if count > 0 or rc == 2 or len(parts) != 3 or index + 2 < len(parts):
                return True
        """}
    head = {"pkg/check.py": """
        def days(value):
            if int(value) > 365:
                raise ValueError
            if not 1 <= int(value) <= 128:
                raise ValueError
            if free < 3 * before:
                return False
            if not 2 <= floor <= 1 << 30:
                return False
            if count > 0 or rc == 5 or len(parts) != 4 or index + 3 < len(parts):
                return True
        """}
    assert rows(diff(tmp_path, base, head)) == {
        ("changed", "bound", "int(value) > 365", "3650", "365"),
        ("changed", "bound", "1 <= int(value) <= 128", "1, 64", "1, 128"),
        ("changed", "bound", "free < 3 * before", "2", "3"),
        ("changed", "bound", "2 <= floor <= 1 << 30", "2, 1 << 20", "2, 1 << 30"),
    }


def test_a_dict_literal_written_to_a_file_is_config_and_a_logged_one_is_not(tmp_path):
    base = {"pkg/conf.py": """
        def setup(path):
            path.write_text(json.dumps({"snapshot": True, "tools": {"edit": True}}) + "\\n")
            log.info(json.dumps({"event": "start", "attempt": 1}))
        """}
    head = {"pkg/conf.py": """
        def setup(path):
            path.write_text(json.dumps({"snapshot": False, "tools": {"edit": False}}) + "\\n")
            log.info(json.dumps({"event": "begin", "attempt": 2}))
        """}
    assert rows(diff(tmp_path, base, head)) == {
        ("changed", "config", "snapshot", "True", "False"),
        ("changed", "config", "tools.edit", "True", "False"),
    }


def test_extensionless_python_scripts_are_python_and_shell_scripts_are_not(tmp_path):
    base = {"bin/worker": "#!/usr/bin/env python3\nSTAGGER_S = 20\n",
            "bin/launch": "#!/bin/sh\nSTAGGER_S=20\n"}
    head = {"bin/worker": "#!/usr/bin/env python3\nSTAGGER_S = 30\n",
            "bin/launch": "#!/bin/sh\nSTAGGER_S=30\n"}
    [change] = diff(tmp_path, base, head)
    assert (change.path, change.ident, change.old, change.new) == ("bin/worker", "STAGGER_S", "20",
                                                                   "30")


def test_files_under_tests_are_not_scanned(tmp_path):
    base = {"tests/helpers_limits.py": "LIMIT = 1\n", "pkg/tests/fixture.py": "LIMIT = 1\n"}
    head = {"tests/helpers_limits.py": "LIMIT = 2\n", "pkg/tests/fixture.py": "LIMIT = 2\n"}
    assert diff(tmp_path, base, head) == []


def test_a_renamed_file_compares_with_its_old_self(tmp_path):
    body = "".join(f"KEEP_{i} = {i}\n" for i in range(30))
    repo = Repo(tmp_path / "repo")
    repo.commit({"pkg/old_name.py": body + "MOVED = 1\n", "pkg/same.py": "SAME = 1\n" + body},
                "base")
    repo.git("mv", "pkg/old_name.py", "pkg/new_name.py")
    repo.git("mv", "pkg/same.py", "pkg/renamed_only.py")
    repo.commit({"pkg/new_name.py": body + "MOVED = 2\n"}, "head")
    [change] = repo.changes()
    assert (change.status, change.path, change.ident, change.line) == (
        "changed", "pkg/new_name.py", "MOVED", 31)


def test_a_file_that_does_not_parse_is_reported_not_skipped(tmp_path):
    changes = diff(tmp_path, {"pkg/mod.py": "LIMIT = 1\n"}, {"pkg/mod.py": "LIMIT = (\n"})
    assert {(c.status, c.kind, c.ident) for c in changes} == {
        ("added", "unparsed", "pkg/mod.py"), ("removed", "constant", "LIMIT")}


# --- Config files and prompt files -----------------------------------------------------------

def test_env_example_leaves_set_and_commented(tmp_path):
    base = {"deploy/site.env.example": """
        # The registry.
        REGISTRY=registry.example.internal
        WORKERS=4            # how many at once
        # CACHE_SIZE=          # default 500Gi
        """}
    head = {"deploy/site.env.example": """
        # The registry, now described differently.
        REGISTRY=registry.example.internal
        WORKERS=8            # how many at once
        # CACHE_SIZE=200Gi     # default 500Gi
        NEW_FLOOR_GIB=
        """}
    assert rows(diff(tmp_path, base, head)) == {
        ("changed", "env-example", "WORKERS", "4", "8"),
        ("changed", "env-example", "CACHE_SIZE", "(empty)", "200Gi"),
        ("added", "env-example", "NEW_FLOOR_GIB", "", "(empty)"),
    }


def test_containerfile_env_and_arg(tmp_path):
    base = {"images/Containerfile.app": """
        ARG BASE_TAG=3.14
        FROM base:${BASE_TAG}
        # ENV COMMENTED=1
        ENV APP_MODE=prod \\
            APP_WORKERS=2
        ENV LEGACY_FORM some value
        ARG BUILD_ID
        """}
    head = {"images/Containerfile.app": """
        ARG BASE_TAG=3.15
        FROM base:${BASE_TAG}
        # ENV COMMENTED=2
        ENV APP_MODE=prod \\
            APP_WORKERS=4
        ENV LEGACY_FORM other value
        ARG BUILD_ID=dev
        """}
    assert rows(diff(tmp_path, base, head)) == {
        ("changed", "containerfile", "BASE_TAG", "ARG 3.14", "ARG 3.15"),
        ("changed", "containerfile", "APP_WORKERS", "ENV 2", "ENV 4"),
        ("changed", "containerfile", "LEGACY_FORM", "ENV some value", "ENV other value"),
        ("changed", "containerfile", "BUILD_ID", "ARG (unset)", "ARG dev"),
    }


def test_managed_opencode_json_leaves_with_their_lines(tmp_path):
    base = {"images/devkit/agents/opencode.json": """
        {
          "instructions": ["/etc/a.md"],
          "agent": {"build": {"permission": {
            "bash": {"*": "ask", "rm *": "deny"}
          }}},
          "limit": 10
        }
        """}
    head = {"images/devkit/agents/opencode.json": """
        {
          "instructions": ["/etc/a.md", "/etc/b.md"],
          "agent": {"build": {"permission": {
            "bash": {"*": "ask", "rm *": "deny",
                     "*prune*--force*": "deny"}
          }}},
          "limit": 10
        }
        """}
    changes = diff(tmp_path, base, head)
    assert {(c.status, c.ident, c.line) for c in changes} == {
        ("changed", "instructions", 2),
        ("added", "agent.build.permission.bash.*prune*--force*", 5),
    }


def test_helm_values_templates_and_schema_bounds(tmp_path):
    base = {
        "charts/app/values.yaml": "gateway:\n  port: 443\n  cidrs: []\n  name: gw\n",
        "charts/app/templates/deploy.yaml": (
            'policy: {{ .Values.image.pullPolicy | default "IfNotPresent" }}\n'
            'extra: {{ $o.oidc | default dict }} {{ $o.name | default "" }}\n'),
        "charts/app/values.schema.json": (
            '{"properties": {"port": {"type": "integer", "minimum": 1, "maximum": 65535,'
            ' "description": "old"}}}\n'),
    }
    head = {
        "charts/app/values.yaml": "gateway:\n  port: 8443\n  cidrs: [10.0.0.0/8]\n  name: gw\n",
        "charts/app/templates/deploy.yaml": (
            'policy: {{ .Values.image.pullPolicy | default "Always" }}\n'
            'extra: {{ $o.oidc | default dict }} {{ $o.name | default "" }}\n'
            'more: {{ $o.other | default "" }}\n'),
        "charts/app/values.schema.json": (
            '{"properties": {"port": {"type": "integer", "minimum": 1024, "maximum": 65535,'
            ' "description": "new"}}}\n'),
    }
    assert {(c.status, c.kind, c.ident) for c in diff(tmp_path, base, head)} == {
        ("changed", "helm-values", "gateway.port"),
        ("changed", "helm-values", "gateway.cidrs"),
        ("changed", "helm-default", ".Values.image.pullPolicy"),
        ("changed", "schema", "properties.port.minimum"),
    }


def test_instruction_files_report_prompt_bytes(tmp_path):
    base = {"images/devkit/agents/instructions/search.md": "Search first.\n"}
    head = {"images/devkit/agents/instructions/search.md": "Search first, then read.\n",
            "charts/app/files/notes.json": "{}\n",
            "charts/mainframe-rag/files/openwebui/prompts.json": "[]\n",
            "images/devkit/agents/instructions/habits.md": "Keep notes.\n",
            "images/devkit/agents/controller-notes.md": "Read the notes.\n"}
    changes = diff(tmp_path, base, head)
    assert {(c.status, c.kind, c.ident) for c in changes} == {
        ("changed", "prompt-file", "images/devkit/agents/instructions/search.md"),
        ("added", "prompt-file", "images/devkit/agents/instructions/habits.md"),
        ("added", "prompt-file", "images/devkit/agents/controller-notes.md"),
        ("added", "prompt-file", "charts/mainframe-rag/files/openwebui/prompts.json"),
    }
    assert sorted(c.new.split(" (")[0] for c in changes) == [
        "prompt bytes added", "prompt bytes added", "prompt bytes added", "prompt bytes changed"]


# --- Report and gate -------------------------------------------------------------------------

GATE_BASE = {
    "bin/worker": "#!/usr/bin/env python3\nMIN_FREE_GIB = 20\nPATTERN = 'a|b'\n",
    "tools/vm.py": "MIN_FREE_GIB = 20\n\ndef go():\n    run(a, timeout=5)\n    run(b, timeout=7)\n",
}
GATE_HEAD = {
    "bin/worker": "#!/usr/bin/env python3\nMIN_FREE_GIB = 30\nPATTERN = 'a|b|`c`'\n",
    "tools/vm.py": "MIN_FREE_GIB = 25\nMFR_VM_MIN_FREE_GIB = 2\n\ndef go():\n"
                   "    run(a, timeout=9)\n    run(b, timeout=11)\n",
}
# The rest of the sites, named so each test isolates one rule.
OTHERS = "- `PATTERN`, `MFR_VM_MIN_FREE_GIB`, tools/vm.py:5, tools/vm.py:6\n"


@pytest.fixture
def gate(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.commit(GATE_BASE, "base")
    repo.commit(GATE_HEAD, "head")
    body = tmp_path / "body.md"

    def check(text: str) -> tuple[int, str]:
        body.write_text(text, encoding="utf-8")
        done = subprocess.run(
            [sys.executable, str(SCRIPT), "check", "--pr-body", str(body), "--base", "base",
             "--head", "head", "--repo", str(repo.root)], capture_output=True, text=True,
            check=False)
        return done.returncode, done.stdout + done.stderr

    check.repo = repo  # type: ignore[attr-defined]
    return check


def test_the_pasted_report_passes_the_gate(gate):
    table = cdd.report(gate.repo.changes())
    assert "a\\|b\\|" in table and "`` " in table  # | escaped, backticks fenced
    code, out = gate(f"## Summary\n\nWords.\n\n{table}\n## Tests\n\nNone.\n")
    assert (code, out) == (0, 'ok: the "Defaults and constants" section names all 6 default sites\n')


def test_a_missing_site_fails_with_the_fixed_message_and_the_list(gate):
    code, out = gate("## Defaults and constants\n\n- bin/worker:2 and ./bin/worker:3\n"
                     "- tools/vm.py:1-2, tools/vm.py:5\n")
    assert code == 1
    assert out == ('FAIL: the PR body\'s "Defaults and constants" section does not name 1 of 6 '
                   "default sites by identifier or file:line:\n"
                   "- changed tools/vm.py:6 kwarg run(timeout=)\n")


def test_no_section_fails(gate):
    code, out = gate("## Summary\n\n`MIN_FREE_GIB` and everything else.\n")
    assert code == 1
    assert out.startswith('FAIL: the PR body has no "Defaults and constants" section')


def test_identifiers_shared_across_files_need_their_file(gate):
    code, out = gate("### Defaults and constants\n\n- `MIN_FREE_GIB` 20 -> 30 and 25\n" + OTHERS)
    assert code == 1
    assert "bin/worker:2 constant MIN_FREE_GIB" in out and "tools/vm.py:1 constant" in out
    code, out = gate("### Defaults and constants\n\n- worker: `MIN_FREE_GIB`\n"
                     "- vm.py `MIN_FREE_GIB`\n" + OTHERS)
    assert (code, out[:3]) == (0, "ok:")


def test_identifiers_shared_within_a_file_need_their_lines(gate):
    code, out = gate("## Defaults and constants\n\n- bin/worker:2-3, tools/vm.py:1-2\n"
                     "- tools/vm.py `run(timeout=)` 5 -> 9 and 7 -> 11\n")
    assert code == 1
    assert "tools/vm.py:5 kwarg" in out and "tools/vm.py:6 kwarg" in out


def test_a_wide_range_names_nothing(gate):
    code, out = gate("## Defaults and constants\n\n- tools/vm.py:1-99 and bin/worker:1-99\n")
    assert code == 1
    assert out.splitlines()[0].endswith("does not name 6 of 6 default sites by identifier or "
                                        "file:line:")


def test_an_identifier_counts_only_in_a_code_span(gate):
    body = "## Defaults and constants\n\n- bin/worker:2, tools/vm.py:1-2, tools/vm.py:5-6\n"
    code, out = gate(body + "- the PATTERN changed\n")
    assert code == 1 and "constant PATTERN" not in out and "text PATTERN" in out
    code, _ = gate(body + "- the `PATTERN` changed\n")
    assert code == 0


def test_a_longer_identifier_does_not_name_a_shorter_one(gate):
    code, out = gate("## Defaults and constants\n\n- `MFR_VM_MIN_FREE_GIB` in vm.py and worker\n"
                     "- `PATTERN`; tools/vm.py:5-6\n")
    assert code == 1
    assert "constant MIN_FREE_GIB" in out


def test_a_mention_outside_the_section_does_not_count(gate):
    code, _ = gate("## Defaults and constants\n\n- `PATTERN`\n\n## Notes\n\n"
                   "bin/worker:2 tools/vm.py:1-2 tools/vm.py:5-6\n")
    assert code == 1


def test_a_diff_without_sites_passes_without_a_section(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.commit({"README.md": "one\n"}, "base")
    repo.commit({"README.md": "two\n"}, "head")
    body = tmp_path / "body.md"
    body.write_text("## Summary\n", encoding="utf-8")
    assert cdd.main(["check", "--pr-body", str(body), "--base", "base", "--head", "head",
                     "--repo", str(repo.root)]) == 0
    assert cdd.report(repo.changes()).splitlines()[2].startswith("None:")


def test_usage_and_git_errors_exit_2(tmp_path, capsys):
    repo = Repo(tmp_path / "repo")
    repo.commit({"a.py": "A = 1\n"}, "base")
    with pytest.raises(SystemExit) as exit_:
        cdd.main(["check", "--repo", str(repo.root)])
    assert exit_.value.code == 2
    assert cdd.main(["report", "--base", "no-such-rev", "--repo", str(repo.root)]) == 2
    assert capsys.readouterr().err.endswith("check --repo, --base and --head\n")
