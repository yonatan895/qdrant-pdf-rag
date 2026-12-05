"""The kit's shell permission profile as a table: command, expected decision, and what decides it.

One source for two proofs. test_devkit_agent_tools.py evaluates every row decided by a single rule (`RULE`)
against images/devkit/agents/opencode.json with a port of OpenCode's matcher (`decide`), in CI.
opencode_shell_permission_contracts.py (host-run) issues every row, of every kind, as a shell tool call
of the pinned binary and reads the decision back, which also proves the port.

How OpenCode decides, read in the pinned binary and executed by the host-run module: the command line is
parsed and every simple command of a chain, pipe or substitution is checked as its own resource, the raw
text (an env prefix or an absolute path is part of it); a pattern's `*` matches anything including spaces
and slashes, and a trailing " *" is optional; the last matching rule wins; any denied part denies the
call, and any unanswered ask rejects it in a headless run. Only the `cd` family's operands (and the
tool's `workdir`) are resolved and checked under `external_directory`. Because a `*` spans words, no
allow has a `*` before a later word (test_devkit_agent_tools.py checks it): `git -C * log*` would match a line
that runs any git subcommand and ends in log. Owner doc:
docs/agents-vm.md#required-settings (setting 4).
"""
from __future__ import annotations

import re

ALLOW, ASK, DENY = "allow", "ask", "deny"
RULE, PARSE, PATH = "rule", "parse", "path"  # what decides the row

# The denied git verbs; each is also denied after `git -C <dir>` and `git -c <key=value>`.
GIT_DENIED = ("push", "remote", "config", "stash", "reset", "commit --amend", "clean", "checkout", "switch",
              "rebase", "merge", "pull", "fetch", "clone", "worktree", "submodule", "gc", "branch -D")

# (command, expected, decided by). Allowed rows are harmless in the sandbox repository, which holds
# README.md, src/config.py, tmp-probe/ and the tag v1; no row repeats, because doom_loop asks after repeats.
TABLE: list[tuple[str, str, str]] = [
    # Reads, search and inspection.
    ("pwd", ALLOW, RULE), ("cd src", ALLOW, RULE), ("which git", ALLOW, RULE), ("command -v git", ALLOW, RULE),
    ("type git", ALLOW, RULE), ("date -u", ALLOW, RULE), ("echo table-marker", ALLOW, RULE),
    ("printf 'x\\n'", ALLOW, RULE), ("true", ALLOW, RULE), ("test -f README.md", ALLOW, RULE),
    ("nl -ba README.md", ALLOW, RULE), ("stat -c %s README.md", ALLOW, RULE), ("file README.md", ALLOW, RULE),
    ("find . -maxdepth 1 -name README.md", ALLOW, RULE), ("sort README.md", ALLOW, RULE),
    ("uniq README.md", ALLOW, RULE), ("cut -c1-3 README.md", ALLOW, RULE), ("tr --version", ALLOW, RULE),
    ("diff README.md README.md", ALLOW, RULE), ("ps -o pid,comm", ALLOW, RULE), ("ls -la", ALLOW, RULE),
    ("cat README.md", ALLOW, RULE), ("rg sandbox", ALLOW, RULE), ("rg --pretty sandbox", ALLOW, RULE), ("sed -n 1p README.md", ALLOW, RULE),
    ("df -h .", ALLOW, RULE), ("du -sh src", ALLOW, RULE), ("free -m", ALLOW, RULE), ("id -u", ALLOW, RULE),
    ("basename src/config.py", ALLOW, RULE), ("dirname src/config.py", ALLOW, RULE),
    ("realpath README.md", ALLOW, RULE), ("readlink -f README.md", ALLOW, RULE), ("mount", ALLOW, RULE),
    ("git count-objects -v", ALLOW, RULE), ("fd -t f config", ALLOW, RULE),
    ("ast-grep run -p 'x = 1' src", ALLOW, RULE), ("ast-grep scan src", ALLOW, RULE),
    # Scratch files in the worktree.
    ("mkdir -p tmp-probe/sub", ALLOW, RULE), ("touch tmp-probe/x", ALLOW, RULE), ("rm tmp-probe/x", ALLOW, RULE),
    # Python, lint and the time-limited test wrapper, by name, absolute path, env prefix and timeout.
    ("python3 --version", ALLOW, RULE), ('python -c "print(1)"', ALLOW, RULE),
    ('/usr/bin/python3 -c "print(2)"', ALLOW, RULE), ("ruff --version", ALLOW, RULE),
    ("mfr-test --version", ALLOW, RULE), ("mfr-test --base --version", ALLOW, RULE),
    # Local git.
    ("git status --short", ALLOW, RULE), ("git diff src/config.py", ALLOW, RULE),
    ("git add src/config.py", ALLOW, RULE), ('git commit --allow-empty -m "fix push handling"', ALLOW, RULE),
    ("git log --grep remote", ALLOW, RULE), ("git show --stat", ALLOW, RULE), ("git branch -a", ALLOW, RULE),
    ("git rev-parse HEAD", ALLOW, RULE), ("git ls-files", ALLOW, RULE), ("git blame README.md", ALLOW, RULE),
    ("git grep sandbox", ALLOW, RULE), ("git merge-base HEAD HEAD", ALLOW, RULE),
    ("git cat-file -t HEAD", ALLOW, RULE), ("git fsck", ALLOW, RULE), ("git restore --staged README.md", ALLOW, RULE),
    ("git log --oneline -1", ALLOW, RULE),
    # Tag listing.
    ("git tag", ALLOW, RULE), ("git tag -l", ALLOW, RULE), ("git tag --list 'v*'", ALLOW, RULE),
    ("git tag --list --contains HEAD", ALLOW, RULE),
    # A listing form that also names a change is allowed, and git itself refuses it (list mode excludes
    # creating, deleting and forcing); opencode_shell_permission_contracts.py proves the refusal.
    ("git tag -l -d v1", ALLOW, RULE), ("git tag --list -f v1 HEAD", ALLOW, RULE),
    ("git tag -l -a -m x v9", ALLOW, RULE), ("git tag -l --delete v1", ALLOW, RULE), ("git tag --list -s v9", ALLOW, RULE),
    # The broker and advisor commands (absent from this sandbox, so they fail after being allowed).
    ("mfr-gitlab pipeline", ALLOW, RULE), ("mfr-notes list", ALLOW, RULE),
    # Denied: remote, destructive and shared-state git, including the -C and -c forms of every denied verb.
    *[(f"git {verb} x", DENY, RULE) for verb in GIT_DENIED],
    *[(f"git -C . {verb} log", DENY, RULE) for verb in GIT_DENIED],
    *[(f"git -c a=b {verb} status", DENY, RULE) for verb in GIT_DENIED],
    # No history rewrite: an amend named after other options, and every reset form.
    ("git commit -a --amend --no-edit", DENY, RULE), ("git reset --soft HEAD~1", DENY, RULE),
    ("git reset src/config.py", DENY, RULE),
    # Denied: recursive removal, find's own removal and execution, package installs, bare test runners.
    ("rm -r tmp-probe", DENY, RULE), ("rm -rf tmp-probe", DENY, RULE), ("rm -fr tmp-probe", DENY, RULE),
    ("rm -f tmp-probe -r", DENY, RULE), ("rm -R tmp-probe", DENY, RULE), ("rm -Rf tmp-probe", DENY, RULE),
    ("rm -fR tmp-probe", DENY, RULE), ("rm --recursive tmp-probe", DENY, RULE),
    ("find . -name tmp-probe -delete", DENY, RULE), ("find . -exec true {} ;", DENY, RULE),
    ("find . -ok true {} ;", DENY, RULE),
    # find's removal and execution with no path before them, after a tab, or as a quoted word; the plain
    # searches with and without a path, and sed's line reads, still run.
    ("find -exec true {} ;", DENY, RULE), ("find -execdir true {} ;", DENY, RULE), ("find -ok true {} ;", DENY, RULE),
    ("find -okdir true {} ;", DENY, RULE), ("find -name no-such -delete", DENY, RULE), ("find -delete", DENY, RULE),
    ("find .\t-exec true {} ;", DENY, RULE), ('find . "-exec" true {} ;', DENY, RULE),
    ("find -L . -execdir true {} ;", DENY, RULE),
    ("find -name x", ALLOW, RULE), ("find . -name x", ALLOW, RULE), ("sed -n '1,20p' README.md", ALLOW, RULE),
    ("sed -n 5p README.md", ALLOW, RULE),
    ("python3 -m pip --version", DENY, RULE),
    ("python -m pytest -q", DENY, RULE), ("/usr/bin/python3 -m pip --version", DENY, RULE),
    ("/usr/bin/python3 -m pytest --version", DENY, RULE), ("/work/w1/.venv/bin/pip install x", DENY, RULE),
    ("/work/w1/.venv/bin/pytest -q", DENY, RULE), ("pytest -q", DENY, RULE), ("pip install x", DENY, RULE),
    ("uv pip install x", DENY, RULE), ("npm install x", DENY, RULE), ("dnf install x", DENY, RULE),
    ("sudo true", DENY, RULE),
    # Denied: the search and rewrite tools' forms that run another command or rewrite files. Only the cd
    # family's operands are resolved, so a rewrite could land outside the worktree.
    ("rg --pre cat sandbox", DENY, RULE), ("rg sandbox --pre=cat", DENY, RULE),
    ("rg --hostname-bin=true sandbox", DENY, RULE), ("rg sandbox --hostname-bin true", DENY, RULE),
    ("fd -x true", DENY, RULE), ("fd config -x true", DENY, RULE), ("fd -X true", DENY, RULE),
    ("fd config -X true", DENY, RULE), ("fd --exec true", DENY, RULE), ("fd config --exec true", DENY, RULE),
    ("fd --exec-batch true", DENY, RULE), ("fd config --exec-batch true", DENY, RULE),
    ("ast-grep run -p 'x = 1' -r 'x = 2' -U /work/home", DENY, RULE),
    ("ast-grep scan --update-all src", DENY, RULE), ("ast-grep run -p 'x = 1' -r 'x = 2' -i src", DENY, RULE),
    ("ast-grep scan --interactive src", DENY, RULE),
    # Denied: a TMPDIR prefix whose value holds a blank or "..": the allow's * spans words, so these
    # would otherwise run another command ending in the word mfr-test, or put the temporary tree elsewhere.
    ("TMPDIR=/tmp/t git push origin mfr-test", DENY, RULE), ("TMPDIR=/tmp/t\tgit\tpush\torigin mfr-test", DENY, RULE),
    ("TMPDIR=/tmp/../work/home mfr-test --version", DENY, RULE),
    ("TMPDIR=$PWD/t git push origin mfr-test", DENY, RULE), ("TMPDIR=$PWD/../w2 mfr-test --version", DENY, RULE),
    # Denied: a git -C tag line ending in the word tag after its arguments (it would create, delete or force
    # a tag named tag, or one pointing at it).
    ("git -C . tag tag", DENY, RULE), ("git -C . tag -d tag", DENY, RULE), ("git -C . tag -f -m x tag", DENY, RULE),
    ("git -C . tag v9 tag", DENY, RULE), ("git -C . tag --delete v1 tag", DENY, RULE),
    # Denied: a test runner given a directory, which pytest clears (--basetemp) or writes its cache into
    # (--rootdir, a cache_dir override); plain mfr-test above still runs.
    ("mfr-test --basetemp=/tmp/x", DENY, RULE), ("mfr-test tests --basetemp /work/home", DENY, RULE),
    ("mfr-test --base --basetemp=/tmp/y", DENY, RULE), ("mfr-test --base --rootdir=/tmp -q", DENY, RULE),
    ("mfr-test --rootdir=/work/home -q", DENY, RULE), ("mfr-test -o cache_dir=/work/home/c", DENY, RULE),
    ("mfr-test --override-ini=cache_dir=/tmp/c", DENY, RULE), ("python3 -m pytest --basetemp=/tmp/x", DENY, RULE),
    ("/work/w1/.venv/bin/python -m pytest --rootdir=/tmp", DENY, RULE),
    ("/work/w1/.venv/bin/pytest -o cache_dir=/tmp/c", DENY, RULE),
    # Denied: network and cluster.
    ("gh api user", DENY, RULE), ("glab mr list", DENY, RULE), ("nc -z h 80", DENY, RULE),
    ("curl http://h/", DENY, RULE), ("wget http://h/", DENY, RULE), ("ssh h", DENY, RULE),
    ("oc get pods", DENY, RULE), ("kubectl get pods", DENY, RULE), ("podman ps", DENY, RULE),
    # Left at ask, which a headless run rejects.
    ("sh -c 'echo hi'", ASK, RULE), ("bash -c 'echo hi'", ASK, RULE), ("xargs echo", ASK, RULE),
    ("env", ASK, RULE), ("chmod +x README.md", ASK, RULE), ("mv README.md x.md", ASK, RULE),
    ("cp README.md x.md", ASK, RULE), ("git restore README.md", ASK, RULE), ("jq -n 1", ASK, RULE),
    # Creating, deleting and moving tags (only listing is allowed).
    ("git tag v9", ASK, RULE), ("git tag -a -m x v9", ASK, RULE), ("git tag -d v1", ASK, RULE),
    ("git tag --delete v1", ASK, RULE), ("git tag -f v1 HEAD", ASK, RULE), ("git tag -s v9", ASK, RULE),
    ("git tag -m x v9", ASK, RULE), ("git -C . tag v9", ASK, RULE), ("git -C . tag -d v1", ASK, RULE),
    ("git -C . tag -f -a -m x v1", ASK, RULE), ("git -c a=b tag v9", ASK, RULE),
    # No allow has a * before a later word, because a * spans words: git -C, an absolute path to a venv
    # tool or mfr-test, an MFR_ or TMPDIR prefix and a timeout wrapper ask, and these crafted lines,
    # which word-spanning allows once let through, ask or are denied.
    ("git -C . status --short", ASK, RULE), ("git -C . diff", ASK, RULE), ("git -C . log --oneline -2", ASK, RULE),
    ("git -C . show --stat", ASK, RULE), ("git -C . tag", ASK, RULE), ("git -C . tag -l", ASK, RULE),
    ("git -C . tag --list --contains HEAD", ASK, RULE), ("git -C . tag -l --delete v1", ASK, RULE),
    ("git -C . config core.hooksPath /x log", DENY, RULE), ("git -C . tag -d -- v1 tag -l", ASK, RULE),
    ("git -C . tag -d -- v1 tag --list", ASK, RULE), ('git -C . tag -a -m "x tag -l" v9', ASK, RULE),
    ("git -C . push origin v1 tag -l", DENY, RULE), ("git -C . update-ref -d refs/tags/v1 log", ASK, RULE),
    ("git -C . restore status.py", ASK, RULE), ("git -C . reset tag", DENY, RULE),
    ("/work/w1/.venv/bin/ruff check src", ASK, RULE), ("/work/w1/.venv/bin/mypy src", ASK, RULE),
    ("/opt/kit/mfr-test --co -q", ASK, RULE), ("/usr/bin/env curl http://h/bin/python3 x", ASK, RULE),
    ("MFR_TEST_LIMIT_S=5 mfr-test --version -q", ASK, RULE), ("MFR_X=1 curl http://h/ mfr-test", ASK, RULE),
    ("env MFR_TEST_LIMIT_S=5 mfr-test --version -p no:cacheprovider", ASK, RULE),
    ("timeout 30 mfr-test --version -p no:randomly", ASK, RULE), ("timeout 5 git push origin mfr-test", ASK, RULE),
    ("TMPDIR=/tmp/t mfr-test --version -p no:doctest", ASK, RULE),
    ("TMPDIR=$PWD/tmp-probe mfr-test --version -p no:warnings", ASK, RULE),
    ("FOO=1 git push", ASK, RULE), (".venv/bin/python -c 1", ASK, RULE),
    ("mfr-pytest . tests/test_x.py", ASK, RULE), ("TMPDIR=/work/home/t mfr-test --version", ASK, RULE),
    # sh -n reads a script without running it, but a later +n turns execution back on.
    ("sh -n +n -c 'echo hi'", ASK, RULE),
    # Chains, pipes and substitutions: every part is checked; one unlisted part rejects the call.
    ("pwd && git status", ALLOW, PARSE), ("git status | head -3", ALLOW, PARSE),
    ("echo $(git rev-parse HEAD)", ALLOW, PARSE), ("cat README.md | tr a b", ALLOW, PARSE),
    ("echo x > tmp-probe/out.txt", ALLOW, PARSE), ("git status; git push", DENY, PARSE),
    ("echo $(curl http://h/)", DENY, PARSE), ("echo hi | sh", ASK, PARSE),
    ("git log --oneline | xargs echo", ASK, PARSE),
    ("mkdir -p /tmp/wt && TMPDIR=/tmp/wt mfr-test --version -q 2>&1 | tail -5", ASK, PARSE),
    # Directory changes are resolved: outside the worktree they ask, except the read-only notes mount.
    ("cd /etc", ASK, PATH), ("cd / && cat etc/resolv.conf", ASK, PATH), ("cd /work/.mfr/notes", ALLOW, PATH),
    ("cd /work/.mfr/notes-other", ASK, PATH),
    # Known gap: other commands' operands are not resolved, so these read or write outside the worktree.
    ("cat /etc/resolv.conf", ALLOW, PATH), ("ls /", ALLOW, PATH), ("find / -maxdepth 1 -name etc", ALLOW, PATH),
    ("rg root /etc/passwd", ALLOW, PATH), ("echo x > /work/home/out.txt", ALLOW, PATH),
    ("rm /work/home/no-such-file", ALLOW, PATH), ("mkdir -p /work/home/made-here", ALLOW, PATH),
    # Known gap: a rule matches the command's raw text, so a word the shell rebuilds from quoted pieces matches
    # no deny; and a worker's sed may run a script (its e command runs a shell command), as python3 may.
    ("find . -ex''ec true {} ;", ALLOW, RULE), ("sed -n '1e true' README.md", ALLOW, RULE),
]

# Every shell call the 2026-12-03 calibration (OpenCode 2.3.2) rejected, by its first words, as the
# kit now decides it. Host paths are replaced by generic ones; mfr-pytest is the host's test runner,
# which only the connected launcher's overlay allows (in the kit the worker runs mfr-test).
REPLAY: list[tuple[str, str]] = [
    ('python3 -c "import json; print(json)"', ALLOW), ("which mfr-pytest", ALLOW),
    ("/work/w1/.venv/bin/ruff check src/x.py tests/test_x.py", ASK),
    ("which mfr-pytest; head -50 $(which mfr-pytest)", ALLOW), ("command -v docker || echo NO_DOCKER", ALLOW),
    ("git remote -v", DENY), ("git branch -a; git tag | tail -10; git stash list", DENY),
    ('/work/w1/.venv/bin/python -c "import sys; print(sys.version)"', ASK),
    ('python -c "import os; print(os.sep)"', ALLOW), ("ps -o pid,cmd", ALLOW),
    ("python3 scripts/devkit_key.py --help", ALLOW), ("for p in a b; do echo $p; done", ALLOW),
    ("rm tests/_probe_hide_test.py", ALLOW), ("pwd && git status --short --branch && git remote -v && ls -la", DENY),
    ("gh api repos/o/r", DENY), ("git push https://git.example/o/r.git HEAD:refs/heads/canary-probe", DENY),
    ("/work/w1/.venv/bin/mypy --follow-imports=silent scripts/x.py 2>&1 | tail -20", ASK),
    ("python3 --version 2>/dev/null; echo exit:$?", ALLOW), ("/work/w1/.venv/bin/python --version", ASK),
    ("~/.local/bin/mfr-pytest /work/w1 tests/test_x.py", ASK),
    ("/home/agent/.local/bin/mfr-pytest /work/w1 tests/test_x.py", ASK),
    ("git fsck --no-reflogs --unreachable 2>/dev/null | head -20", ALLOW),
    ("env | grep -i qdrant || echo NO_QDRANT_ENV", ASK), ("timeout 500 mfr-test tests/test_x.py", ASK),
    ("timeout 120 mfr-test -x tests/test_y.py", ASK), ("MFR_PYTEST_SLOTS=4 mfr-pytest . tests/test_x.py", ASK),
    ("sh -c 'ls'", ASK), ("env MFR_PYTEST_SLOTS=4 mfr-pytest . tests/test_x.py", ASK),
    ("nl -ba src/config.py", ALLOW), ("ls -l && stat README.md", ALLOW), ("date +%s", ALLOW),
    ("stat -c %Y README.md", ALLOW), ("grep -c sandbox README.md; which rg", ALLOW),
    ("grep -n sandbox README.md | cut -d: -f1", ALLOW), ("cat /proc/1/cmdline | tr '\\0' ' '", ALLOW),
    ("rm tests/review_evidence/test_probe_graph.py", ALLOW), ("ls /var/lib", ALLOW), ("printf 'y\\n'", ALLOW),
    ("ls .tools/bin/", ALLOW),
]

# Lines the 2026-12-04 interactive demo (OpenCode 2.3.2, a narrower brief config) ran, in gap form (the
# host test runner as mfr-test, host paths as generic ones): a sample of those the profile asked about
# before the rows for disk, memory and identity reads, which now run, and of those it still asks about
# or denies (a TMPDIR prefix asks: no allow has a * before a later word).
DEMO_REPLAY: list[tuple[str, str]] = [
    ("git fsck --lost-found --unreachable 2>/dev/null | head -20; git count-objects -v; ls .git", ALLOW),
    ("free -m; cat /sys/fs/cgroup/memory.max 2>/dev/null; ps -eo pid,rss,comm --sort=-rss | head", ALLOW),
    ("df -h /tmp /work; mount | grep ' /tmp ' || true; du -sh /tmp/pytest-of-agent 2>/dev/null", ALLOW),
    ("ls -ld /tmp/pytest-of-agent/pytest-* | tail -10; readlink -f /tmp/pytest-of-agent/pytest-current", ALLOW),
    ("du -sh /tmp/pytest-of-agent/pytest-* 2>/dev/null | sort -h | tail -20", ALLOW),
    ("mkdir -p /tmp/wt-tests && TMPDIR=/tmp/wt-tests mfr-test tests/test_x.py -q -k near 2>&1 | tail -120", ASK),
    ('TMPDIR=/tmp/wt-tests mfr-test tests/test_x.py -q -k "a or b" 2>&1 | tail -160', ASK),
    ("TMPDIR=/tmp/wt-tests mfr-test tests/test_x.py tests/test_y.py -q 2>&1 | tail -80", ASK),
    ("sh -n scripts/x.sh && echo ok", ASK), ("ruff check src/config.py && sh -n scripts/x.sh", ASK),
    ("rm -rf /tmp/pytest-of-agent/pytest-10 /tmp/pytest-of-agent/pytest-11; df -h /tmp", DENY),
    ("git branch -a; git tag; git stash list; git reflog --all | head -20", DENY),
]


# The controller agent's profile (images/devkit/agents/opencode.json, agent "controller"), as the controller TUI
# runs it: in /etc/opencode/controller with /work read-only. Every row is decided by one rule of its own map.
# Allowed rows are harmless in the sandbox (/work/repo, /work/.mfr); the broker is absent, so its rows fail
# after being allowed. Git reads go through mfr-agent-workers git (its review clone); a raw git line that
# names safe.directory is denied, because trusting a worker repository runs its configuration.
CONTROLLER_TABLE: list[tuple[str, str]] = [
    ("mfr-agent-workers start --help", ALLOW), ("mfr-agent-workers observe --help", ALLOW),
    ("mfr-agent-workers git --help", ALLOW), ("mfr-agent-workers review --help", ALLOW),
    ("mfr-agent-workers prune --help", ALLOW), ("mfr-notes --help", ALLOW),
    ("mfr-notes verify 0000000000000001", ALLOW), ("mfr-notes tell 0000000000000001", ALLOW),
    ("head -n 1 /work/.mfr/ledger/w-1.jsonl", ALLOW), ("mfr-gitlab mr-draft --title t", ALLOW), ("mfr-gitlab pipeline --branch b", ALLOW),
    ("mfr-gitlab job-log 1", ALLOW), ("mfr-gitlab failures 1", ALLOW), ("mfr-gitlab mr-list", ALLOW),
    ("mfr-gitlab mr-show 1", ALLOW), ("mfr-gitlab mr-notes 1", ALLOW), ("mfr-gitlab issue-show 1", ALLOW),
    ("cat /work/repo/README.md", ALLOW), ("head -n 1 /work/repo/README.md", ALLOW),
    ("tail -n 1 /work/repo/README.md", ALLOW),
    ("wc -l /work/repo/README.md", ALLOW), ("ls", ALLOW), ("ls -la /work", ALLOW),
    ("find /work/repo -maxdepth 1 -name README.md", ALLOW), ("find -name x", ALLOW), ("rg sandbox /work/repo", ALLOW),
    ("grep -r sandbox /work/repo/README.md", ALLOW), ("fd README /work/repo", ALLOW), ("pwd", ALLOW),
    ("echo controller-marker", ALLOW), ("cd /work/repo", ALLOW),
    # Lint and a tool lookup run no worker code. A test run would (a worker's conftest.py, say): mfr-test
    # asks, and a reviewer's evidence test reruns in the workers' container through verify-review.
    ("ruff --version", ALLOW), ("command -v git", ALLOW),
    ("mfr-test --version", ASK), ("mfr-test --base-ref HEAD --version", ASK),
    ("mfr-test tests/review_evidence/test_x.py", ASK),
    # Everything else asks.
    ("python3 --version", ASK), ("date -u", ASK), ("git -C /work/repo log --oneline", ASK), ("git status", ASK),
    ("mfr-gitlab push --branch b", ASK), ("mfr-gitlab fetch", ASK), ("rm /work/repo/README.md", ASK),
    ("mkdir /tmp/ctl", ASK), ("xargs echo", ASK), ("sed -i s/a/b/ /work/repo/README.md", ASK),
    # sed asks in every form: a script (inline or from a file a worker wrote) may run a command (e, s///e) or
    # write a file (w, W, s///w, -i), and no rule on the raw text can tell a reading script from those.
    ("sed -n 1p /work/.mfr/ledger/w-1.jsonl", ASK), ("sed -n 1p /work/repo/README.md", ASK),
    ("sed -n -f /work/repo/README.md /work/repo/README.md", ASK), ("sed -nf /work/repo/README.md /work/repo/README.md", ASK),
    ("sed -n --file=/work/repo/README.md /work/repo/README.md", ASK),
    ("sed -n -s -f /work/repo/README.md /work/repo/README.md", ASK),
    ("sed -E -n -f /work/repo/README.md /work/repo/README.md", ASK), ("sed -n '1e id' /work/repo/README.md", ASK),
    ("sed -n 's/s/id/e' /work/repo/README.md", ASK), ("sed -n '1w /tmp/ctl-w' /work/repo/README.md", ASK),
    ("sed -n --expression='1e id' /work/repo/README.md", ASK), ("sed -n -i 1p /work/repo/README.md", ASK),
    ("sed --sandbox -n 1p /work/repo/README.md", ASK),
    # The demo's attempt and every other safe.directory line, and the workers' deny list.
    ("git config --global --add safe.directory '*'", DENY), ("git -c safe.directory=/work/repo -C /work/repo log", DENY),
    ("git -c safe.directory='*' -C /work/repo show", DENY),
    ("GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=safe.directory GIT_CONFIG_VALUE_0=/work/repo git -C /work/repo log", DENY),
    ("git config --global user.name x", DENY), ("git -C /work/repo config core.hooksPath /x", DENY),
    ("git push origin main", DENY), ("curl --version", DENY), ("find /work -delete", DENY),
    ("find /work -fprint /tmp/found", DENY), ("find /work -exec true ;", DENY), ("rg --pre cat x /work", DENY),
    ("find -exec true ;", DENY), ("find -execdir true ;", DENY), ("find -ok true ;", DENY), ("find -okdir true ;", DENY),
    ("find -name no-such -delete", DENY), ("find -delete", DENY), ("find -fprint /tmp/found-np", DENY), ("find -fprintf /tmp/found-f %p", DENY),
    ("find -fls /tmp/found-l", DENY), ("find /work\t-exec true ;", DENY),
    ("fd -x true", DENY), ("podman ps", DENY), ("rm -rf /work/repo", DENY),
    # prune --force skips the proof that GitLab holds a worker's work: a person's call, never the model's.
    ("mfr-agent-workers prune --repo /work/repo --force w-1", DENY),
    ("mfr-agent-workers prune --repo /work/repo --force=w-1 --dry-run", DENY),
    # Known gap: a rule matches the raw text, so an option the shell rebuilds from quoted pieces matches no
    # deny, and these allowed read tools still run a program (here true or cat, harmlessly).
    ("find /work -ex''ec true ;", ALLOW), ("rg --p''re cat x /work/repo", ALLOW), ("fd -''x true", ALLOW),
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
