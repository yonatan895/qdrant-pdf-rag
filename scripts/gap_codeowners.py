#!/usr/bin/env python3
"""Generate and check the gap fork's GitLab CODEOWNERS (GH#1118 F4, ADR-0009 section 6).

The air-gapped GitLab fork has no Verifier, so GitLab code-owner approvals
stand in for it. This writes `.gitlab/CODEOWNERS` with two sections:

- `[Gap maintainers]`: every path except `gap/` is owned by the gap
  maintainer group. The site floor, GitLab 17.0, has no `!` exclusion, so each tracked
  top-level entry except `gap` gets its own line (and `.gitlab/` always): a
  new top-level path changes the output, so hygiene fails until the file,
  itself protected, is regenerated.
- `[Protected list]`: the Verifier's protected list also needs one of the
  named approvers, the gap's Verifier decision.

The protected list has one source of truth: the paths `scripts/acceptance.py`
binds as Verifier-owned (`VERIFICATION_INPUTS`, which includes
`scripts/unit_evidence.py` INPUTS, every `taskfiles/*.yml` and the producer
workflows), plus the gap's own gates in GAP_GATES and every file the release
and kit signers and verifiers (SIGNING_ENTRY_POINTS) run or read by name,
SIGNING_CLOSURE, with every other module or package form of the names that
closure imports in the directories it imports them from (import_guards()).
No compiled Python file may be tracked at all. VERIFIER_LIST, SIGNING_CLOSURE
and the import directories and names are data, and
`tests/test_gap_codeowners.py` pins them upstream, where the Verifier guards
it: VERIFIER_LIST equal to the Verifier's lists, and SIGNING_CLOSURE equal to
the closure `tests/helpers_signing_closure.py` derives from the scripts, so a
new dependency fails that test until it is listed here. The owner group and
the approvers are arguments, so no site name enters upstream; `refresh` and
`check` read them back from the committed file, whose bytes are themselves on
the protected list.

The check imports nothing from the checkout: in the fork a group-only change
can edit any unprotected file, and a new top-level name matches no entry of
the generated file until it is regenerated, so only this check catches it.
The hygiene job runs it first, as
`python3 -I` (no script directory or cwd on sys.path, no PYTHON* variables),
so its whole closure is this protected file and the standard library.

Commands, from the checkout root (usage: ADR-0009 sections 4 and 6):
  write --group @GROUP --approver @USER [--approver @USER ...]
  refresh   rewrite the file for this checkout, keeping its owners
  check     the GitLab hygiene job: fail unless the committed file equals
            the generator output, no CODEOWNERS file shadows it and no
            compiled Python file is tracked

Exit codes: 0 ok, 1 check failed or refused, 2 usage. Messages are fixed.
Standard library only: the hygiene job runs it on the image's python3.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

# absolute(), not resolve(): the checkout root is where the script is called
# from, even through a symlinked scripts/ (as tests/test_gap_codeowners.py runs it).
ROOT = Path(__file__).absolute().parents[1]

TARGET = '.gitlab/CODEOWNERS'
# GitLab reads the first of these that exists and ignores the rest, so either
# one would silently replace the generated file.
SHADOWING = ('CODEOWNERS', 'docs/CODEOWNERS')
# acceptance.verification_inputs binds every taskfiles/*.yml (one level); a
# GitLab `*` does not cross `/`, so this pattern is the same set and also
# covers a taskfile added after the file was generated.
TASKFILES = 'taskfiles/*.yml'
# The Verifier's protected list as data, never imported: acceptance.py
# VERIFICATION_INPUTS (with unit_evidence.py INPUTS), every taskfile and the
# acceptance producers' workflows. The upstream equality test keeps it equal.
VERIFIER_LIST = (
    'pyproject.toml', 'tests/conftest.py', 'tests/ci_shard.py', 'scripts/unit_evidence.py',
    'requirements.dev.lock.txt', 'locks/cp314-linux-x86_64.json', 'scripts/prepare_python.py',
    'scripts/dependency_lock.py', 'scripts/agent_doctor.py',
    'scripts/review_tooling.py', 'scripts/ci_evidence.py', 'Taskfile.yml', 'scripts/tools/run-task.sh',
    'scripts/tools/task-pin.txt', 'scripts/check_hazard_sensitivity.py', 'tests/hazards/critical.json',
    TASKFILES,
    '.github/workflows/agent-context.yml', '.github/workflows/agent-probes.yml', '.github/workflows/ci.yml',
    '.github/workflows/e2e.yml', '.github/workflows/ha.yml', '.github/workflows/load.yml',
)
# The gap's own gates (ADR-0009 section 6). F6 adds the gap release pipeline
# and its signing files here when they exist; today's signers are the bundle
# and kit pack scripts. The generator is listed too: the hygiene job is only
# as strong as the check it runs. So is every code-owner file GitLab reads
# first: a merge request adding one needs the approver even without hygiene.
GAP_GATES = (
    '.gitlab-ci.yml',
    TARGET,
    'scripts/check_junit_clean.py',
    'scripts/gate_l1.py',
    'scripts/tools/devkit-pin.txt',
    'scripts/airgap/pack.sh',
    'scripts/devkit/pack.sh',
    'scripts/gap_codeowners.py',
    *SHADOWING,
)
# The entry points that pack, sign or verify a release or a dev kit (ADR-0009
# sections 4, 5 and 8): the bundle packer, its bootstrap and loader (whose
# sourced common.sh holds the live guard and its anchor checks), the kit
# packer and installer, and the release import.
SIGNING_ENTRY_POINTS = (
    'scripts/airgap/pack.sh', 'scripts/airgap/bootstrap.sh', 'scripts/airgap/load.sh',
    'scripts/devkit/pack.sh', 'scripts/devkit/install.sh', 'scripts/gap/import_release.sh',
    'scripts/gap/release.sh', 'scripts/gap/sign_vault.py',
)
# Every tracked file those entry points source, run, import or read by name
# (pins, manifests, files packed into the kit), derived by
# tests/helpers_signing_closure.py and pinned equal to it upstream. To
# regenerate: python3 -m tests.helpers_signing_closure (upstream checkout).
SIGNING_CLOSURE = (
    '.dockerignore', 'LICENSE', 'airgap.env.example', 'charts/mainframe-rag/files/openwebui/docs_pipe.py',
    'charts/mainframe-rag/files/openwebui/prompts.json',
    'charts/mainframe-rag/files/openwebui/provision_pipe.py',
    'charts/mainframe-rag/files/openwebui/provision_prompts.py',
    'charts/mainframe-rag/files/openwebui/rating_action.py',
    'charts/mainframe-rag/values.yaml', 'deploy/workspace/bastion.template.yaml', 'docs/adr/0009-gap-fork.md',
    'docs/runbooks/devkit-windows.md', 'images.txt', 'images/Containerfile.devkit',
    'images/Containerfile.devkit-rpms', 'images/devkit-packages.txt', 'images/devkit/agents/herdr-core-pin.txt',
    'images/devkit/agents/opencode-pin.txt', 'licenses/inventory.json', 'locks/cp314-linux-x86_64.json',
    'pyproject.toml', 'requirements.build.lock.txt', 'requirements.dev.lock.txt', 'requirements.lock.txt',
    'scripts/__init__.py', 'scripts/airgap/bootstrap.sh', 'scripts/airgap/check_app_ownership.py',
    'scripts/airgap/check_pod_images.py', 'scripts/airgap/check_route_exposure.py',
    'scripts/airgap/collection-policy.env', 'scripts/airgap/common.sh', 'scripts/airgap/image_identity.sh',
    'scripts/airgap/image_manifest.py', 'scripts/airgap/legacy_layout.py', 'scripts/airgap/load.sh',
    'scripts/airgap/map_values.py', 'scripts/airgap/model_config.py', 'scripts/airgap/pack.sh',
    'scripts/airgap/reference-docs.json', 'scripts/airgap/reference_docs.py', 'scripts/dependency_lock.py',
    'scripts/devkit/install.sh', 'scripts/devkit/issue_snapshot.py', 'scripts/devkit/pack.sh',
    'scripts/devkit/snapshot-issues.txt', 'scripts/devkit_key.py', 'scripts/gap/allowlist.py',
    'scripts/gap/image_layers.py', 'scripts/gap/import_release.sh', 'scripts/gap/release.py', 'scripts/gap/release.sh',
    'scripts/gap/sign_vault.py', 'scripts/image_inventory.py', 'scripts/license_inventory.py', 'scripts/tools/devkit-pin.txt',
    'scripts/tools/helm-pin.txt', 'scripts/tools/install-helm.sh', 'scripts/tools/install-task.sh',
    'scripts/tools/oc-pin.txt', 'scripts/tools/oras-pin.txt', 'scripts/tools/oras-windows-pin.txt',
    'scripts/tools/task-artifact.sh', 'scripts/tools/task-pin.txt',
)
# Where the closure's Python looks for the repository modules it imports: the
# directories it appends to sys.path (a script's own directory, the heredocs'
# scripts/), and every top-level repository name it imports through them,
# derived by tests/helpers_signing_closure.py and pinned equal upstream. A
# same-name package directory or module in any of these directories could load
# instead of the reviewed one (a package beats a module in the same directory, an
# earlier directory beats a later one), so each such form is protected, present or
# not (#588 N1 re-review R1, R4). Compiled forms (.so, .pyc, __pycache__/) are
# refused outright: see COMPILED.
SIGNING_IMPORT_DIRS = ('scripts', 'scripts/airgap', 'scripts/gap')
SIGNING_IMPORT_NAMES = (
    'allowlist', 'check_app_ownership', 'dependency_lock', 'devkit_key', 'image_inventory', 'image_layers',
    'image_manifest',
    'license_inventory', 'model_config', 'scripts', 'sign_vault',
)
# Compiled Python loads without its source: an extension module or bytecode
# beside a module (or an unchecked hash-based __pycache__ file) would run in a
# signer instead of the reviewed code, even under python3 -I (#588 N1 re-review
# R2, R3). None is ever tracked, anywhere in the fork.
COMPILED = re.compile(r'(?:^|/)__pycache__/|\.(?:pyc|pyo|so|pyd)$', re.IGNORECASE)
GROUP_SECTION = '[Gap maintainers]'
PROTECTED_SECTION = '[Protected list]'
UNOWNED = 'gap'
# A top-level name GitLab reads as a plain path: not a comment (#), exclusion
# (!), section ([, ^), glob or escape, and no whitespace.
NAME = re.compile(r'[A-Za-z0-9_.][A-Za-z0-9_.-]*')
HEADER = (
    '# Generated by scripts/gap_codeowners.py (ADR-0009 section 6). Do not edit by hand:',
    '# the GitLab hygiene job fails when this file differs from the generator output.',
    '# After an import, run: python3 -I scripts/gap_codeowners.py refresh',
)
# The group is a GitLab group path; each approver a single user handle, never
# a subgroup. Roles (`@@maintainer`), e-mail owners and whitespace are refused.
USER = r'@[A-Za-z0-9_][A-Za-z0-9_.-]*'
GROUP = re.compile(USER + r'(?:/[A-Za-z0-9_][A-Za-z0-9_.-]*)*')
APPROVER = re.compile(USER)
WRITE = '  python3 -I scripts/gap_codeowners.py write --group @GROUP --approver @USER\n'
DRIFT = ('FAIL: .gitlab/CODEOWNERS differs from the generator output (ADR-0009 section 6).\n'
         'Run: python3 -I scripts/gap_codeowners.py refresh, then commit the result in its own commit.\n'
         'If the file is missing or its owners are unreadable, write it with:\n' + WRITE)
# refresh keeps owners only when the file names them consistently; it never
# turns a hand-weakened line into the owners of every line.
UNREADABLE = ('FAIL: .gitlab/CODEOWNERS is missing, or does not name one group and one set of approvers\n'
              'on every entry, so refresh cannot keep its owners. Review it, then write it with:\n' + WRITE)
IO_ERROR = 'FAIL: .gitlab/CODEOWNERS or its directory cannot be read or written.\n'
GIT_ERROR = 'FAIL: git ls-files failed; run from a git checkout of the fork.\n'
NAME_ERROR = 'FAIL: a tracked top-level name cannot be a CODEOWNERS path; rename it.\n'
COMPILED_ERROR = ('FAIL: a tracked file is compiled Python (.pyc, .pyo, .so, .pyd or __pycache__/), which a\n'
                  'signer could load instead of its reviewed source. Remove it (ADR-0009 section 6).\n')
SHADOWED = ('FAIL: {path} exists, and GitLab would read it instead of .gitlab/CODEOWNERS.\n'
            'Remove it; .gitlab/CODEOWNERS is the only code-owner file (ADR-0009 section 6).\n')


class Refused(ValueError):
    """A fixed, user-facing refusal."""


def import_guards() -> tuple[str, ...]:
    """Each module and package form of SIGNING_IMPORT_NAMES in SIGNING_IMPORT_DIRS that is not the real one."""
    forms = {form for directory in SIGNING_IMPORT_DIRS for name in SIGNING_IMPORT_NAMES
             for form in (f'{directory}/{name}.py', f'{directory}/{name}/')}
    return tuple(sorted(forms - set(SIGNING_CLOSURE)))


def protected_paths() -> tuple[str, ...]:
    """The Verifier's protected list, the gap's gates, the signing closure and its import guards."""
    return tuple(sorted({*VERIFIER_LIST, *GAP_GATES, *SIGNING_CLOSURE, *import_guards()}))


def validate_owners(group: str, approvers: Sequence[str]) -> None:
    owners = [group, *approvers]
    if not (GROUP.fullmatch(group) and approvers and all(APPROVER.fullmatch(a) for a in approvers)):
        raise Refused('FAIL: give --group @group[/subgroup] and at least one --approver @user.\n')
    if len({owner.lower() for owner in owners}) != len(owners):
        raise Refused('FAIL: the group and the approvers must all be different.\n')


def group_owned(root: Path) -> tuple[str, ...]:
    """Each tracked top-level entry except gap/, as `name/` or `name`, plus `.gitlab/`.

    Refuses a tracked compiled Python file anywhere, gap/ included (COMPILED).
    """
    try:
        listed = subprocess.run(['git', '-C', str(root), 'ls-files', '-z'], capture_output=True,
                                check=True, timeout=60).stdout
    except (OSError, subprocess.SubprocessError):
        raise Refused(GIT_ERROR) from None
    entries = {'.gitlab/'}
    for raw in filter(None, listed.split(b'\0')):
        path = raw.decode('utf-8', 'replace')
        if COMPILED.search(path):
            raise Refused(COMPILED_ERROR)
        name, nested, _ = path.partition('/')
        if not NAME.fullmatch(name):
            raise Refused(NAME_ERROR)
        if name != UNOWNED:
            entries.add(name + '/' if nested else name)
    return tuple(sorted(entries))


def render(root: Path, group: str, approvers: Sequence[str]) -> str:
    validate_owners(group, approvers)
    named = ' '.join(approvers)
    lines = [*HEADER, '', GROUP_SECTION, *(f'/{entry} {group}' for entry in group_owned(root)),
             '', PROTECTED_SECTION, *(f'/{path} {named}' for path in protected_paths())]
    return '\n'.join(lines) + '\n'


def owners_of(text: str) -> tuple[str, list[str]]:
    """The one group and the one approver set every entry of the file names."""
    lines = text.split('\n')
    try:
        start, middle = lines.index(GROUP_SECTION), lines.index(PROTECTED_SECTION)
    except ValueError:
        raise Refused(UNREADABLE) from None
    grouped, protected = lines[start + 1:middle - 1], lines[middle + 1:]
    if protected[-1:] == ['']:
        protected.pop()
    groups = {tuple(line.split(' ')[1:]) for line in grouped}
    named = {tuple(line.split(' ')[1:]) for line in protected}
    if len(groups) != 1 or len(named) != 1:
        raise Refused(UNREADABLE)
    group, approvers = groups.pop(), list(named.pop())
    if len(group) != 1:
        raise Refused(UNREADABLE)
    try:
        validate_owners(group[0], approvers)
    except Refused:
        raise Refused(UNREADABLE) from None
    return group[0], approvers


def committed_text(root: Path, refusal: str) -> tuple[bytes, str]:
    target = root / TARGET
    if target.is_symlink() or not target.is_file():
        raise Refused(refusal)
    committed = target.read_bytes()
    try:
        return committed, committed.decode('utf-8')
    except UnicodeDecodeError:
        raise Refused(refusal) from None


def check(root: Path) -> None:
    for path in SHADOWING:
        if (root / path).exists() or (root / path).is_symlink():
            raise Refused(SHADOWED.format(path=path))
    committed, text = committed_text(root, DRIFT)
    try:
        owners = owners_of(text)
    except Refused:
        raise Refused(DRIFT) from None
    if render(root, *owners).encode('utf-8') != committed:
        raise Refused(DRIFT)


def write(root: Path, group: str, approvers: Sequence[str]) -> None:
    text = render(root, group, approvers)
    target = root / TARGET
    if target.is_symlink():
        raise Refused('FAIL: .gitlab/CODEOWNERS is a symlink; replace it with a regular file.\n')
    target.parent.mkdir(exist_ok=True)
    target.write_text(text, encoding='utf-8', newline='\n')


def refresh(root: Path) -> None:
    write(root, *owners_of(committed_text(root, UNREADABLE)[1]))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split('\n', 1)[0])
    parser.add_argument('--root', type=Path, default=ROOT, help=argparse.SUPPRESS)
    commands = parser.add_subparsers(dest='command', required=True)
    write_parser = commands.add_parser('write', help='write .gitlab/CODEOWNERS for the given owners')
    write_parser.add_argument('--group', required=True, help='the gap maintainer group, @group')
    write_parser.add_argument('--approver', action='append', required=True,
                              help='a named approver for the protected list, @user (repeatable)')
    commands.add_parser('refresh', help='rewrite .gitlab/CODEOWNERS, keeping its owners')
    commands.add_parser('check', help='fail unless .gitlab/CODEOWNERS equals the generator output')
    args = parser.parse_args(argv)
    root: Path = args.root
    try:
        if args.command == 'write':
            write(root, args.group, args.approver)
        elif args.command == 'refresh':
            refresh(root)
        else:
            check(root)
            print('OK: .gitlab/CODEOWNERS equals the generator output.')
    except Refused as refusal:
        sys.stderr.write(str(refusal))
        return 1
    except OSError:
        sys.stderr.write(IO_ERROR)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
