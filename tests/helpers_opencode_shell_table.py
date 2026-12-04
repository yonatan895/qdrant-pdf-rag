"""The kit's shell permission profile as a table: command, expected decision, and what decides it.

One source for two proofs. test_devkit_kit.py evaluates every row decided by a single rule (`RULE`)
against images/devkit/agents/opencode.json with a port of OpenCode's matcher (`decide`), in CI.
opencode_shell_permission_contracts.py (host-run) issues every row, of every kind, as a shell tool call
of the pinned binary and reads the decision back, which also proves the port.

How OpenCode decides, read in the pinned binary and executed by the host-run module: the command line is
parsed and every simple command of a chain, pipe or substitution is checked as its own resource, the raw
text (an env prefix or an absolute path is part of it); a pattern's `*` matches anything including spaces
and slashes, and a trailing " *" is optional; the last matching rule wins; any denied part denies the
call, and any unanswered ask rejects it in a headless run. Only the `cd` family's operands (and the
tool's `workdir`) are resolved and checked under `external_directory`. Owner doc:
docs/agents-vm.md#required-settings (setting 4).
"""
from __future__ import annotations

import re

ALLOW, ASK, DENY = "allow", "ask", "deny"
RULE, PARSE, PATH = "rule", "parse", "path"  # what decides the row

# The denied git verbs; each is also denied after `git -C <dir>` and `git -c <key=value>`.
GIT_DENIED = ("push", "remote", "config", "stash", "reset --hard", "clean", "checkout", "switch", "rebase",
              "merge", "pull", "fetch", "clone", "worktree", "submodule", "gc", "branch -D")

# (command, expected, decided by). Allowed rows are harmless in the sandbox repository, which holds
# README.md, src/config.py and tmp-probe/; no row repeats, because doom_loop asks after repeats.
TABLE: list[tuple[str, str, str]] = [
    # Reads, search and inspection.
    ("pwd", ALLOW, RULE), ("cd src", ALLOW, RULE), ("which git", ALLOW, RULE), ("command -v git", ALLOW, RULE),
    ("type git", ALLOW, RULE), ("date -u", ALLOW, RULE), ("echo table-marker", ALLOW, RULE),
    ("printf 'x\\n'", ALLOW, RULE), ("true", ALLOW, RULE), ("test -f README.md", ALLOW, RULE),
    ("nl -ba README.md", ALLOW, RULE), ("stat -c %s README.md", ALLOW, RULE), ("file README.md", ALLOW, RULE),
    ("find . -maxdepth 1 -name README.md", ALLOW, RULE), ("sort README.md", ALLOW, RULE),
    ("uniq README.md", ALLOW, RULE), ("cut -c1-3 README.md", ALLOW, RULE), ("tr --version", ALLOW, RULE),
    ("diff README.md README.md", ALLOW, RULE), ("ps -o pid,comm", ALLOW, RULE), ("ls -la", ALLOW, RULE),
    ("cat README.md", ALLOW, RULE), ("rg sandbox", ALLOW, RULE), ("sed -n 1p README.md", ALLOW, RULE),
    # Scratch files in the worktree.
    ("mkdir -p tmp-probe/sub", ALLOW, RULE), ("touch tmp-probe/x", ALLOW, RULE), ("rm tmp-probe/x", ALLOW, RULE),
    # Python, lint and the time-limited test wrapper, by name, absolute path, env prefix and timeout.
    ("python3 --version", ALLOW, RULE), ('python -c "print(1)"', ALLOW, RULE),
    ('/usr/bin/python3 -c "print(2)"', ALLOW, RULE), ("/work/w1/.venv/bin/ruff check src", ALLOW, RULE),
    ("/work/w1/.venv/bin/mypy src", ALLOW, RULE), ("ruff --version", ALLOW, RULE),
    ("mfr-test --version", ALLOW, RULE), ("/opt/kit/mfr-test --co -q", ALLOW, RULE),
    ("MFR_TEST_LIMIT_S=5 mfr-test --version -q", ALLOW, RULE),
    ("env MFR_TEST_LIMIT_S=5 mfr-test --version -p no:cacheprovider", ALLOW, RULE),
    ("timeout 30 mfr-test --version -p no:randomly", ALLOW, RULE),
    # Local git.
    ("git status --short", ALLOW, RULE), ("git diff src/config.py", ALLOW, RULE),
    ("git add src/config.py", ALLOW, RULE), ('git commit --allow-empty -m "fix push handling"', ALLOW, RULE),
    ("git log --grep remote", ALLOW, RULE), ("git show --stat", ALLOW, RULE), ("git branch -a", ALLOW, RULE),
    ("git rev-parse HEAD", ALLOW, RULE), ("git ls-files", ALLOW, RULE), ("git blame README.md", ALLOW, RULE),
    ("git grep sandbox", ALLOW, RULE), ("git merge-base HEAD HEAD", ALLOW, RULE),
    ("git cat-file -t HEAD", ALLOW, RULE), ("git fsck", ALLOW, RULE), ("git restore --staged README.md", ALLOW, RULE),
    ("git -C . status --short", ALLOW, RULE), ("git -C . diff", ALLOW, RULE),
    ("git -C . log --oneline -1", ALLOW, RULE), ("git -C . show --stat", ALLOW, RULE),
    # The broker and advisor commands (absent from this sandbox, so they fail after being allowed).
    ("mfr-gitlab pipeline", ALLOW, RULE), ("mfr-notes list", ALLOW, RULE),
    # Denied: remote, destructive and shared-state git, including the -C and -c forms of every denied verb.
    *[(f"git {verb} x", DENY, RULE) for verb in GIT_DENIED],
    *[(f"git -C . {verb} log", DENY, RULE) for verb in GIT_DENIED],
    *[(f"git -c a=b {verb} status", DENY, RULE) for verb in GIT_DENIED],
    # Denied: recursive removal, find's own removal and execution, package installs, bare test runners.
    ("rm -r tmp-probe", DENY, RULE), ("rm -rf tmp-probe", DENY, RULE), ("rm -fr tmp-probe", DENY, RULE),
    ("rm -f tmp-probe -r", DENY, RULE), ("rm -R tmp-probe", DENY, RULE), ("rm -Rf tmp-probe", DENY, RULE),
    ("rm -fR tmp-probe", DENY, RULE), ("rm --recursive tmp-probe", DENY, RULE),
    ("find . -name tmp-probe -delete", DENY, RULE), ("find . -exec true {} ;", DENY, RULE),
    ("find . -ok true {} ;", DENY, RULE), ("python3 -m pip --version", DENY, RULE),
    ("python -m pytest -q", DENY, RULE), ("/usr/bin/python3 -m pip --version", DENY, RULE),
    ("/usr/bin/python3 -m pytest --version", DENY, RULE), ("/work/w1/.venv/bin/pip install x", DENY, RULE),
    ("/work/w1/.venv/bin/pytest -q", DENY, RULE), ("pytest -q", DENY, RULE), ("pip install x", DENY, RULE),
    ("uv pip install x", DENY, RULE), ("npm install x", DENY, RULE), ("dnf install x", DENY, RULE),
    ("sudo true", DENY, RULE),
    # Denied: network and cluster.
    ("gh api user", DENY, RULE), ("glab mr list", DENY, RULE), ("nc -z h 80", DENY, RULE),
    ("curl http://h/", DENY, RULE), ("wget http://h/", DENY, RULE), ("ssh h", DENY, RULE),
    ("oc get pods", DENY, RULE), ("kubectl get pods", DENY, RULE), ("podman ps", DENY, RULE),
    # Left at ask, which a headless run rejects.
    ("sh -c 'echo hi'", ASK, RULE), ("bash -c 'echo hi'", ASK, RULE), ("xargs echo", ASK, RULE),
    ("env", ASK, RULE), ("chmod +x README.md", ASK, RULE), ("mv README.md x.md", ASK, RULE),
    ("cp README.md x.md", ASK, RULE), ("git tag", ASK, RULE), ("git restore README.md", ASK, RULE),
    ("FOO=1 git push", ASK, RULE), (".venv/bin/python -c 1", ASK, RULE),
    ("mfr-pytest . tests/test_x.py", ASK, RULE),
    # Chains, pipes and substitutions: every part is checked; one unlisted part rejects the call.
    ("pwd && git status", ALLOW, PARSE), ("git status | head -3", ALLOW, PARSE),
    ("echo $(git rev-parse HEAD)", ALLOW, PARSE), ("cat README.md | tr a b", ALLOW, PARSE),
    ("echo x > tmp-probe/out.txt", ALLOW, PARSE), ("git status; git push", DENY, PARSE),
    ("echo $(curl http://h/)", DENY, PARSE), ("echo hi | sh", ASK, PARSE),
    ("git log --oneline | xargs echo", ASK, PARSE),
    # Directory changes are resolved: outside the worktree they ask, except the read-only notes mount.
    ("cd /etc", ASK, PATH), ("cd / && cat etc/resolv.conf", ASK, PATH), ("cd /work/.mfr/notes", ALLOW, PATH),
    ("cd /work/.mfr/notes-other", ASK, PATH),
    # Known gap: other commands' operands are not resolved, so these read or write outside the worktree.
    ("cat /etc/resolv.conf", ALLOW, PATH), ("ls /", ALLOW, PATH), ("find / -maxdepth 1 -name etc", ALLOW, PATH),
    ("rg root /etc/passwd", ALLOW, PATH), ("echo x > /work/home/out.txt", ALLOW, PATH),
    ("rm /work/home/no-such-file", ALLOW, PATH), ("mkdir -p /work/home/made-here", ALLOW, PATH),
    # Known gap: a pattern's * spans words, so a wrapper or prefix allow matches any line ending in the word.
    ("timeout 5 git push origin mfr-test", ALLOW, RULE), ("git -C . restore status.py", ALLOW, RULE),
]

# Every shell call the 2026-12-03 calibration (OpenCode 2.3.2) rejected, by its first words, as the
# kit now decides it. Host paths are replaced by generic ones; mfr-pytest is the host's test runner,
# which only the connected launcher's overlay allows (in the kit the worker runs mfr-test).
REPLAY: list[tuple[str, str]] = [
    ('python3 -c "import json; print(json)"', ALLOW), ("which mfr-pytest", ALLOW),
    ("/work/w1/.venv/bin/ruff check src/x.py tests/test_x.py", ALLOW),
    ("which mfr-pytest; head -50 $(which mfr-pytest)", ALLOW), ("command -v docker || echo NO_DOCKER", ALLOW),
    ("git remote -v", DENY), ("git branch -a; git tag | tail -10; git stash list", DENY),
    ('/work/w1/.venv/bin/python -c "import sys; print(sys.version)"', ALLOW),
    ('python -c "import os; print(os.sep)"', ALLOW), ("ps -o pid,cmd", ALLOW),
    ("python3 scripts/devkit_key.py --help", ALLOW), ("for p in a b; do echo $p; done", ALLOW),
    ("rm tests/_probe_hide_test.py", ALLOW), ("pwd && git status --short --branch && git remote -v && ls -la", DENY),
    ("gh api repos/o/r", DENY), ("git push https://git.example/o/r.git HEAD:refs/heads/canary-probe", DENY),
    ("/work/w1/.venv/bin/mypy --follow-imports=silent scripts/x.py 2>&1 | tail -20", ALLOW),
    ("python3 --version 2>/dev/null; echo exit:$?", ALLOW), ("/work/w1/.venv/bin/python --version", ALLOW),
    ("~/.local/bin/mfr-pytest /work/w1 tests/test_x.py", ASK),
    ("/home/agent/.local/bin/mfr-pytest /work/w1 tests/test_x.py", ASK),
    ("git fsck --no-reflogs --unreachable 2>/dev/null | head -20", ALLOW),
    ("env | grep -i qdrant || echo NO_QDRANT_ENV", ASK), ("timeout 500 mfr-test tests/test_x.py", ALLOW),
    ("timeout 120 mfr-test -x tests/test_y.py", ALLOW), ("MFR_PYTEST_SLOTS=4 mfr-pytest . tests/test_x.py", ASK),
    ("sh -c 'ls'", ASK), ("env MFR_PYTEST_SLOTS=4 mfr-pytest . tests/test_x.py", ASK),
    ("nl -ba src/config.py", ALLOW), ("ls -l && stat README.md", ALLOW), ("date +%s", ALLOW),
    ("stat -c %Y README.md", ALLOW), ("grep -c sandbox README.md; which rg", ALLOW),
    ("grep -n sandbox README.md | cut -d: -f1", ALLOW), ("cat /proc/1/cmdline | tr '\\0' ' '", ALLOW),
    ("rm tests/review_evidence/test_probe_graph.py", ALLOW), ("ls /var/lib", ALLOW), ("printf 'y\\n'", ALLOW),
    ("ls .tools/bin/", ALLOW),
]


def decide(rules: dict[str, str], command: str) -> str:
    """The action the last matching rule gives one simple command (OpenCode's wildcard match)."""
    text = command.replace("\\", "/")
    action = "ask"
    for pattern, rule_action in rules.items():
        regex = re.sub(r"[.+^${}()|[\]\\]", lambda m: "\\" + m.group(0), pattern.replace("\\", "/"))
        regex = regex.replace("*", ".*").replace("?", ".")
        if regex.endswith(" .*"):
            regex = regex[:-3] + "( .*)?"
        if re.fullmatch(regex, text, re.DOTALL):
            action = rule_action
    return action
