"""GitLab quality-gate parity with GitHub CI, and proof that failures propagate.

Hermetic: job scripts run with stub tools under each JOB_SHELLS shell and every static rule
has negative controls. A real GitLab pipeline run is still required to prove runner, image,
service, child-pipeline and auto-cancel behavior.
"""
import ast
import copy
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest
import yaml
from scripts.acceptance_evidence import LANE_WITNESSES, PRODUCERS
from scripts.gitlab_lanes import (
    LANE_JOBS,
    NOT_RUN_LANES,
    PROBE_SELECTOR,
    child_config,
    probe_inputs,
    selected_jobs,
)
from scripts.review_tooling import ALL_KNOWN_LANES

from tests.helpers_posix_shells import fork_window_proofs, posix_shells

ROOT = Path(__file__).resolve().parents[1]
GITLAB = yaml.safe_load((ROOT / '.gitlab-ci.yml').read_text())
GITHUB = yaml.safe_load((ROOT / '.github/workflows/ci.yml').read_text())
REQUIRED_JOBS = {'hygiene', 'lint', 'test', 'hazards', 'sim', 'gate-l1', 'load', 'agent-probes'}
SELECTION_JOBS = {'select', 'lanes'}
UNIT_SHARDS = 4
# The unit lane's only selection options. Plugin loading mirrors scripts/unit_evidence.py
# run_shard: autoloading off, AnyIO and the shard plugin explicit, ambient options refused.
UNIT_PLUGIN_ARGS = ['-p', 'anyio.pytest_plugin', '-p', 'tests.ci_shard']
UNIT_SHARD_ARGS = [*UNIT_PLUGIN_ARGS, '--unit-shard=$CI_NODE_INDEX', '--unit-shards=$CI_NODE_TOTAL',
                   '--unit-durations=tests/unit-durations.json']
AUTOLOAD_OFF = 'export PYTEST_DISABLE_PLUGIN_AUTOLOAD=1'
# The plugin set GitHub's native unit evidence must record (scripts/unit_evidence.py).
GITHUB_UNIT_PLUGINS = ['_pytest', 'anyio.pytest_plugin', 'tests/ci_shard.py', 'tests/conftest.py']
# Job timeouts: each job's GitHub counterpart (workflow, job). A GitLab timeout
# may not exceed that job's timeout-minutes times the parallelism GitLab lacks.
TIMEOUT_COUNTERPARTS = {'select': ('ci.yml', 'select'), 'hygiene': ('agent-context.yml', 'check-context'),
                        'lint': ('ci.yml', 'lint'), 'test': ('ci.yml', 'unit'), 'hazards': ('ci.yml', 'hazards'),
                        'sim': ('ci.yml', 'sim'), 'gate-l1': ('ci.yml', 'gate-l1'),
                        'load': ('load.yml', 'load'), 'agent-probes': ('agent-probes.yml', 'agent-probes')}
WORKFLOWS = {'ci.yml': GITHUB, **{name: yaml.safe_load((ROOT / '.github/workflows' / name).read_text())
                                  for name in ('agent-context.yml', 'load.yml', 'agent-probes.yml')}}
# The gate rows the gap cannot produce (ADR-0009 section 6): Docker-driven peers, image build and Kind.
NOT_RUN = {'ha', 'packaging'}
# Job keys a service entry may carry: the GitLab 17.0 audit in docs/deploy.md lists no other.
SERVICE_KEYS = {'name', 'alias'}
# Job services by alias, and the repository each comes from. A service is named by the images.txt
# pin of its image, in digest form under the CI registry path: the site mirrors that digest by a
# registry-to-registry copy, so a tag is never enough (docs/deploy.md, image roles).
SERVICE_REPOSITORIES = {'qdrant': 'qdrant/qdrant', 'openobserve': 'openobserve/openobserve'}
SERVICE_JOBS = {'sim': {'qdrant'}, 'gate-l1': {'qdrant'}, 'load': {'qdrant'},
                'agent-probes': {'qdrant', 'openobserve'}}


def image_pins(images_text=None):
    """images.txt, the one owner of each image's digest: repository path -> pinned digest."""
    images_text = (ROOT / 'images.txt').read_text() if images_text is None else images_text
    return {line.split()[0].split('/', 1)[1].rsplit(':', 1)[0]: line.split()[1]
            for line in images_text.splitlines() if line.strip() and not line.startswith('#')}


IMAGE_PINS = image_pins()


def service_reference(repository, pins=None):
    """The only name a job may give the service image of `repository`."""
    return '${CI_APPROVED_REGISTRY}/' + repository + '@' + (IMAGE_PINS if pins is None else pins)[repository]


# The jobs whose pytest a project variable could narrow, and the step each refuses it before.
# The condition is the one scripts/unit_evidence.py requires of GitHub's unit producer.
AMBIENT_REFUSAL = 'if [ -n "${PYTEST_ADDOPTS:-}" ] || [ -n "${PYTEST_PLUGINS:-}" ]; then'
AMBIENT_JOBS = {'test': 'python -m pytest ', 'load': 'export PYTEST_ADDOPTS=', 'agent-probes': 'python -m pytest '}
# The five probes GitHub's acceptance requires by name; scripts/acceptance_evidence.py owns the list.
PROBE_WITNESSES = (
    'test_live_agent_contract_and_fresh_trace', 'test_live_agent_fixed_overlong_envelope',
    'test_live_agent_stream_final_matches_buffered', 'test_live_citation_only_generation_is_not_accepted',
    'test_live_agent_disconnect_closes_upstream_then_next_request')
# The disposable OpenObserve of tests/live_agent_probes.py: its settings, as its own container gets them.
PROBE_TEST = ROOT / 'tests/live_agent_probes.py'
# A service has no volume or tmpfs: the data directory and HOME of the test's container do not carry over.
O2_CONTAINER_ONLY = {'ZO_DATA_DIR'}
# GitLab's runner runs job scripts with bash under errexit and pipefail; the kit
# image's `sh` is bash (POSIX mode) and GitHub's is dash. Steps run under both
# where dash exists, and always on GitHub (posix_shells).
JOB_SHELLS = {'bash': ['-o', 'pipefail', '-e', '-c'], 'dash': ['-e', '-c']}
SELECT_SCRIPT = [
    'git fetch --no-tags origin "+refs/heads/${CI_DEFAULT_BRANCH}:refs/remotes/origin/${CI_DEFAULT_BRANCH}"',
    'BASE_SHA="$(git merge-base "refs/remotes/origin/${CI_DEFAULT_BRANCH}" "$CI_COMMIT_SHA")"',
    'python scripts/review_tooling.py profile --base "$BASE_SHA" --head "$CI_COMMIT_SHA" --out lanes-manifest.json',
    'python scripts/gitlab_lanes.py --manifest lanes-manifest.json --out lanes.yml',
]
LANES_TRIGGER = {'include': [{'artifact': 'lanes.yml', 'job': 'select'}], 'strategy': 'depend',
                 'forward': {'yaml_variables': False}}
# Integration-marked files that drive a local Docker daemon; the offline GitLab
# runner only has the Qdrant job service, so the sim lane omits them.
DOCKER_ONLY_SIM_FILES = {'tests/test_qdrant_auth.py', 'tests/test_openwebui_proxy_nginx.py'}
# Selection-narrowing or evidence-changing pytest options: the unit lane must
# run the complete eligible suite exactly as pyproject defines it (sharding
# aside, see UNIT_SHARD_ARGS).
NARROWING_FLAGS = ('-k', '-m', '-o', '-p', '--ignore', '--ignore-glob', '--deselect', '--lf',
                   '--ff', '--co', '--collect-only', '--unit-shard', '--unit-shards', '--unit-durations',
                   '--pyargs', '--continue-on-collection-errors')
MASKS = (r'\|\|\s*(true|:|exit\s+0)\b', r';\s*(true|:)\s*$', r'\bset\s+\+e\b', r'\bexit\s+0\b')
# Jobs run on the pinned dev workspace image (ADR-0009 section 8) and use its environment,
# Task and Helm instead of wheels and archives.
KIT_PIN = ROOT / 'scripts/tools/devkit-pin.txt'
KIT_REPOSITORY = '$CI_APPROVED_REGISTRY/qdrant-pdf-rag-devkit'
KIT_PYTHON = 'python3 scripts/prepare_python.py --kit --venv "$CI_PROJECT_DIR/.venv"'
KIT_TOOLS = 'sh scripts/devkit/link-tools.sh --task-archive "$CI_TASK_ARCHIVE"'
TOOL_JOBS = ('test', 'hazards', 'sim', 'load', 'agent-probes')
# Retired inputs (docs/release-notes.md): no job may read them again.
RETIRED_INPUTS = ('install-task.sh', 'install-helm.sh', 'CI_HELM_ARCHIVE', 'PIP_FIND_LINKS', 'PIP_INDEX_URL',
                  '--wheelhouse', '--internal-index')


def jobs(doc):
    return {k: v for k, v in doc.items()
            if isinstance(v, dict) and not k.startswith('.') and k not in ('workflow', 'default', 'variables')}


def merge(base, over):
    """GitLab's merge for `extends` and `include`: hashes deep-merge, the later side wins."""
    out = dict(base)
    for key, value in over.items():
        out[key] = merge(out[key], value) if isinstance(value, dict) and isinstance(out.get(key), dict) else value
    return out


def resolve(doc, name):
    job = doc[name]
    parents = job.get('extends', [])
    out = {}
    for parent in [parents] if isinstance(parents, str) else parents:
        out = merge(out, resolve(doc, parent))
    return merge(out, {k: v for k, v in job.items() if k != 'extends'})


def lines(job, key='script'):
    return [step for step in job.get(key, []) if isinstance(step, str)]


def pytest_line(job):
    found = [s for s in lines(job) if s.startswith(('pytest ', 'python -m pytest '))]
    return found[0] if len(found) == 1 else None


def tool_lines(text, tools=('ruff', 'mypy')):
    return [l.strip() for l in text.splitlines() if l.strip().split(' ')[0] in tools]


def github_step(job, needle):
    return next(s for s in GITHUB['jobs'][job]['steps'] if needle in s.get('run', ''))


def ignores(command):
    return {t.split('=', 1)[1] for t in shlex.split(command) if t.startswith('--ignore=')}


def expression_matches(expression, variables):
    """The rule expression forms this file may use, joined by &&: `$V`, `$V == "x"`, `$V != "x"`,
    `$V == null` (unset) and `$V =~ /re/` or `/re/i` (RE2; an unset variable never matches)."""
    for clause in (c.strip() for c in expression.split('&&')):
        compare = re.fullmatch(r'\$(\w+) (==|!=) (?:"([^"]*)"|(null))', clause)
        regex = re.fullmatch(r'\$(\w+) =~ /(.+)/(i?)', clause)
        bare = re.fullmatch(r'\$(\w+)', clause)
        assert compare or regex or bare, f'unsupported rule expression {expression!r}'
        if compare:
            value = variables.get(compare.group(1))
            equal = value is None if compare.group(4) else value == compare.group(3)
            matched = equal == (compare.group(2) == '==')
        elif regex:
            value = variables.get(regex.group(1))
            flags = re.IGNORECASE if regex.group(3) else 0
            matched = value is not None and re.search(regex.group(2), value, flags) is not None
        else:
            matched = bool(variables.get(bare.group(1)))
        if not matched:
            return False
    return True


def first_rule(rules, variables):
    return next((r for r in rules if 'if' not in r or expression_matches(r['if'], variables)), None)


def pipeline(doc, variables):
    """The pipeline GitLab creates for these predefined variables, or None when none is."""
    rule = first_rule(doc['workflow']['rules'], variables)
    if rule is None or rule.get('when') == 'never':
        return None
    scope = {**variables, **rule.get('variables', {})}
    names = set()
    for name in jobs(doc):
        job_rules = resolve(doc, name).get('rules')
        matched = {} if job_rules is None else first_rule(job_rules, scope)
        if matched is not None and matched.get('when', 'on_success') != 'never':
            names.add(name)
    return {'variables': rule.get('variables', {}), 'jobs': names,
            'auto_cancel': {**doc['workflow'].get('auto_cancel', {}), **rule.get('auto_cancel', {})}}


def child_doc(doc, config):
    """The child pipeline configuration: the included file, then the generated keys over it."""
    assert config['include'] == [{'local': '.gitlab-ci.yml'}]
    return merge(doc, {k: v for k, v in config.items() if k != 'include'})


# GitLab 17.0 is the floor (the site's minor is not disclosed): a draft is read
# from the title, as GitLab's own Gitlab::Regex.merge_request_draft reads it.
MR = {'CI_PIPELINE_SOURCE': 'merge_request_event', 'CI_MERGE_REQUEST_IID': '3',
      'CI_MERGE_REQUEST_TITLE': 'Add a feature'}
DRAFT_MR = {**MR, 'CI_MERGE_REQUEST_TITLE': 'Draft: Add a feature'}
DRAFT_TITLES = ('Draft: Add a feature', '[Draft] Add a feature', '(Draft) Add a feature',
                     'draft: Add a feature', 'DRAFT:Add a feature', '[DRAFT] x')
READY_TITLES = ('Add a feature', 'Fix Draft: parsing', 'Drafts: retention', 'Draft Add a feature',
                     ' Draft: leading space', 'Draft- x', '{Draft} x')
TAG = {'CI_PIPELINE_SOURCE': 'push', 'CI_COMMIT_TAG': 'v1.2.3'}
BRANCH = {'CI_PIPELINE_SOURCE': 'push', 'CI_COMMIT_BRANCH': 'feature'}
CHILD = {'CI_PIPELINE_SOURCE': 'parent_pipeline', 'CI_COMMIT_BRANCH': 'feature'}
# Doubt fails toward the gate: a ready title or no title.
GATE_SCENARIOS = {'merge request': MR, 'tag': TAG,
                  'merge request without a title': {k: v for k, v in MR.items() if k != 'CI_MERGE_REQUEST_TITLE'},
                  'CI_MERGE_REQUEST_DRAFT true with a ready title': {**MR, 'CI_MERGE_REQUEST_DRAFT': 'true'},
                  **{f'merge request titled {t!r}': {**MR, 'CI_MERGE_REQUEST_TITLE': t} for t in READY_TITLES}}
# Draft merge requests: every lane, no selection, but on wip (ADR-0009 section 2).
DRAFT_SCENARIOS = {f'draft merge request titled {t!r}': {**MR, 'CI_MERGE_REQUEST_TITLE': t}
                   for t in DRAFT_TITLES}
WIP_SCENARIOS = {
    'branch': BRANCH,
    'default branch': {'CI_PIPELINE_SOURCE': 'push', 'CI_COMMIT_BRANCH': 'main'},
    'scheduled': {'CI_PIPELINE_SOURCE': 'schedule', 'CI_COMMIT_BRANCH': 'main'},
}
NOT_ADMITTED = {
    # The merge request pipeline is the only one for a branch with an open MR.
    'branch with an open merge request': {**BRANCH, 'CI_OPEN_MERGE_REQUESTS': 'group/project!3'},
    'api call without a ref': {'CI_PIPELINE_SOURCE': 'api'},
}


def image_references(doc):
    default = doc.get('default', {}).get('image')
    refs = {'default image': default, 'CI_PYTHON_IMAGE': doc['variables']['CI_PYTHON_IMAGE']}
    for name, job in jobs(doc).items():
        if 'image' in job:
            refs[f'{name} image'] = job['image']
        for index, service in enumerate(job.get('services', [])):
            refs[f'{name} service {index}'] = service if isinstance(service, str) else service['name']
    return refs


def selection_of(command):
    """The pytest arguments that decide what a command collects (verbosity and the report path do not)."""
    tokens = shlex.split(command or '')
    if 'pytest' not in tokens:
        return []
    return [t for t in tokens[tokens.index('pytest') + 1:] if t != '-v' and not t.startswith('--junitxml=')]


def gate_options(job):
    """The `--name=value` options of a job's one clean-report gate step; None without exactly one."""
    gate = [s for s in lines(job) if s.startswith('python scripts/check_junit_clean.py ')]
    if len(gate) != 1:
        return None
    return dict(t.split('=', 1) for t in shlex.split(gate[0])[2:-1] if t.startswith('--') and '=' in t)


def kit_image(pin_text):
    """The job image a devkit-pin.txt text names; None while it records no digest."""
    digest = re.search(r'(?m)^digest: (sha256:[0-9a-f]{64})$', pin_text)
    return f'{KIT_REPOSITORY}@{digest.group(1)}' if digest else None


def kit_image_problem(doc, pin_text):
    if doc['variables']['CI_PYTHON_IMAGE'] != kit_image(pin_text):
        return ('scripts/tools/devkit-pin.txt and the .gitlab-ci.yml default must name the same published '
                'kit digest; record both in the pin PR')
    return None


def kit_violations(doc):
    """Python jobs use the kit's environment and tools, never a wheelhouse or an archive install."""
    found = []
    base = '\n'.join(lines(doc['.py-base'], 'before_script'))
    if KIT_PYTHON not in base or '/opt/devkit/locks' not in base or 'unset BASH_ENV ENV' not in base \
            or 'export PATH="$CI_PROJECT_DIR/.venv/bin:$PATH"' not in base:
        found.append('.py-base: Python does not come from the kit (prepare_python.py --kit)')
    all_jobs = jobs(doc)
    for name in ('lint', 'test', 'hazards', 'sim', 'gate-l1', 'load', 'agent-probes'):
        parents = all_jobs[name].get('extends', [])
        if '.py-base' not in ([parents] if isinstance(parents, str) else parents):
            found.append(f'{name}: does not run on the kit environment (.py-base)')
    for name in TOOL_JOBS:
        body = lines(all_jobs[name])
        if KIT_TOOLS not in body:
            found.append(f'{name}: Task and Helm do not come from the kit (link-tools.sh)')
            continue
        users = [i for i, s in enumerate(body) if 'agent_doctor' in s or 'run-task.sh' in s
                 or s.startswith(('pytest ', 'python -m pytest '))]
        if not users or body.index(KIT_TOOLS) > min(users):
            found.append(f'{name}: tools used before link-tools.sh verified them')
    refusal = [s for s in lines(all_jobs['hygiene']) if 'CI_HELM_ARCHIVE' in s]
    for name, node in doc.items():
        if not isinstance(node, dict):
            continue
        for key in ('script', 'before_script', 'after_script'):
            for step in lines(node, key):
                if step in refusal:
                    continue
                for retired in RETIRED_INPUTS:
                    if retired in step:
                        found.append(f'{name}: reads the retired {retired}')
    if len(refusal) != 1 or 'exit 1' not in refusal[0]:
        found.append('hygiene: the retired CI_HELM_ARCHIVE is not refused')
    return found


def keys_anywhere(node, key):
    if isinstance(node, dict):
        return (key in node) or any(keys_anywhere(v, key) for v in node.values())
    return isinstance(node, list) and any(keys_anywhere(v, key) for v in node)


# Rule forms the evaluator models. Anything else (changes:, exists:, manual or
# delayed `when`) could gate or defer a lane outside this test's model.
WORKFLOW_RULE_KEYS = {'if', 'when', 'variables', 'auto_cancel'}
JOB_RULE_KEYS = {'if', 'when'}


def rule_shape_violations(doc):
    found = []
    for rule in doc['workflow']['rules']:
        if set(rule) - WORKFLOW_RULE_KEYS or rule.get('when', 'always') not in ('always', 'never'):
            found.append(f'workflow rule {rule} is outside the modelled forms')
    for name, node in doc.items():
        for rule in (node.get('rules') or []) if isinstance(node, dict) and name != 'workflow' else []:
            if set(rule) - JOB_RULE_KEYS or rule.get('when', 'on_success') not in ('on_success', 'never'):
                found.append(f'{name}: rule {rule} can defer, gate or skip a lane silently')
    return found


# Above the GitLab 17.0 floor (docs/deploy.md#7-ci-inventory): never read.
ABOVE_FLOOR = ('CI_MERGE_REQUEST_DRAFT',)


def pipeline_violations(doc):
    """Pipeline shape: which jobs run where, on which runner tag."""
    found = rule_shape_violations(doc)
    text = yaml.safe_dump(doc)
    found += [f'{name} needs GitLab above the 17.0 floor' for name in ABOVE_FLOOR if name in text]
    for label, variables in GATE_SCENARIOS.items():
        run = pipeline(doc, variables)
        if run is None:
            found.append(f'{label} pipelines are not admitted')
            continue
        if run['jobs'] != REQUIRED_JOBS:
            found.append(f'{label} pipelines must run every lane directly, ran {sorted(run["jobs"])}')
        if run['variables'].get('CI_RUNNER_TAG') != 'gate':
            found.append(f'{label} pipelines must run on the gate runner tag')
    for label, variables in DRAFT_SCENARIOS.items():
        run = pipeline(doc, variables)
        if run is None:
            found.append(f'{label} pipelines are not admitted')
            continue
        if run['jobs'] != REQUIRED_JOBS:
            found.append(f'{label} pipelines must run every lane directly, ran {sorted(run["jobs"])}')
        if run['variables'].get('CI_RUNNER_TAG') != 'wip':
            found.append(f'{label} pipelines must run on the wip runner tag')
    for label, variables in WIP_SCENARIOS.items():
        run = pipeline(doc, variables)
        if run is None:
            found.append(f'{label} pipelines are not admitted')
            continue
        if run['jobs'] != SELECTION_JOBS:
            found.append(f'{label} pipelines must run only the lane selector, ran {sorted(run["jobs"])}')
        if run['variables'].get('CI_RUNNER_TAG') != 'wip':
            found.append(f'{label} pipelines must run on the wip runner tag')
    for label, variables in NOT_ADMITTED.items():
        if pipeline(doc, variables) is not None:
            found.append(f'{label}: a pipeline is created')
    tag = pipeline(doc, TAG)
    if tag and tag['auto_cancel'].get('on_new_commit') != 'none':
        found.append('tag pipelines can be auto-cancelled')
    for label, variables in {'merge request': MR, 'draft merge request': DRAFT_MR,
                             'branch': BRANCH, 'child': CHILD}.items():
        run = pipeline(doc, variables)
        if run and run['auto_cancel'].get('on_new_commit') != 'interruptible':
            found.append(f'{label} pipelines are not auto-cancelled by a newer commit')
    if set(LANE_JOBS.values()) != REQUIRED_JOBS:
        found.append('the lane generator does not map every lane job')
    unselected = pipeline(doc, CHILD)
    if unselected is None or unselected['jobs']:
        found.append('a child pipeline must run exactly the generated selection')
    # A merge request opened while the parent ran must not strand its trigger job.
    if pipeline(doc, {**CHILD, 'CI_OPEN_MERGE_REQUESTS': 'group/project!3'}) is None:
        found.append('a child pipeline is refused once a merge request is open')
    full = pipeline(child_doc(doc, child_config(sorted(REQUIRED_JOBS))), CHILD)
    if full is None or full['jobs'] != REQUIRED_JOBS or full['variables'].get('CI_RUNNER_TAG') != 'wip':
        found.append('a full selection does not run every lane on wip in the child pipeline')
    if doc['default'].get('tags') != ['$CI_RUNNER_TAG']:
        found.append('default runner tag is not the workflow-selected CI_RUNNER_TAG')
    if doc['default'].get('interruptible') is not True:
        found.append('jobs are not interruptible by default')
    for name, job in jobs(doc).items():
        resolved = resolve(doc, name)
        if 'tags' in resolved:
            found.append(f'{name}: overrides the runner tag')
        if 'rules' in job:
            found.append(f'{name}: rules must come from .gate-pipeline or .wip-pipeline')
        if 'trigger' in resolved and resolved.get('interruptible') is not True:
            found.append(f'{name}: trigger job is not interruptible')
        if resolved.get('interruptible', True) is not True:
            found.append(f'{name}: not interruptible')
    if lines(doc['select']) != SELECT_SCRIPT or doc['select'].get('variables', {}).get('GIT_DEPTH') != '0':
        found.append('select: must classify the full branch diff with review_tooling.py and the generator')
    if 'lanes.yml' not in doc['select'].get('artifacts', {}).get('paths', []):
        found.append('select: child configuration not retained')
    if doc['lanes'].get('trigger') != LANES_TRIGGER or doc['lanes'].get('needs') != ['select']:
        found.append('lanes: child pipeline must come from select, mirror its status and forward no YAML variables')
    return found


def violations(doc):
    """Every rule the GitLab definition must satisfy; empty means conforming."""
    found = []
    all_jobs = jobs(doc)
    for label, ref in image_references(doc).items():
        if 'CI_REGISTRY' in ref:
            found.append(f'{label}: derived from the GitLab registry, not the approved registry')
    if 'CI_APPROVED_REGISTRY' not in doc['variables']['CI_PYTHON_IMAGE']:
        found.append('CI_PYTHON_IMAGE default is not derived from CI_APPROVED_REGISTRY')
    if 'CI_APPROVED_REGISTRY' in doc['variables']:
        found.append('CI_APPROVED_REGISTRY must be operator-set, with no default')
    problem = kit_image_problem(doc, KIT_PIN.read_text())
    if problem:
        found.append(problem)
    for missing in sorted((REQUIRED_JOBS | SELECTION_JOBS) - set(all_jobs)):
        found.append(f'missing job {missing}')
    if keys_anywhere(doc, 'allow_failure'):
        found.append('allow_failure can turn a failure green')
    if keys_anywhere(doc, 'retry'):
        found.append('retry reruns a failed job, so a flaky failure turns green; GitHub reruns nothing by itself')
    for name in all_jobs:
        job = resolve(doc, name)
        if job.get('when', 'on_success') != 'on_success' or 'only' in job or 'except' in job:
            found.append(f'{name}: conditional job can be skipped silently')
        for key in ('script', 'before_script', 'after_script'):
            for step in lines(job, key):
                if 'NOTE_BODY=' in step:
                    continue  # advisory MR note; runs after the gate command
                if any(re.search(p, step, re.MULTILINE) for p in MASKS):
                    found.append(f'{name}: masked exit status in {key}')
    if found:
        return found
    found += pipeline_violations(doc)
    found += kit_violations(doc)
    if not doc['stages'].index('hygiene') < doc['stages'].index('test'):
        found.append('stage order')
    if all_jobs['lint'].get('stage') != 'hygiene':
        found.append('lint must be a hygiene-stage gate')
    expected = tool_lines(github_step('lint', 'ruff check')['run'])
    if lines(all_jobs['lint']) != expected:
        found.append('lint commands differ from the GitHub lint job')
    hygiene = '\n'.join(lines(all_jobs['hygiene']))
    if not tag_guard(doc) or 'CI_COMMIT_REF_PROTECTED' not in tag_guard(doc):
        found.append('hygiene: tag pipelines are not restricted to protected tags')
    pdf = re.search(r"grep -Ei '([^']+)'", github_step('unit', 'git ls-files')['run'])
    if 'scripts/check_agent_context.py' not in hygiene or not pdf or pdf.group(1) not in hygiene:
        found.append('hygiene lost the context check or the binary refusal')
    for name in ('test', 'sim', 'agent-probes'):
        job = all_jobs[name]
        body = lines(job)
        command = pytest_line(job)
        if command is None:
            found.append(f'{name}: exactly one pytest command required')
            continue
        report = re.search(r'--junitxml=(\S+)', command)
        gate = [i for i, s in enumerate(body) if s.startswith('python scripts/check_junit_clean.py ')]
        if not report or len(gate) != 1 or body[gate[0]].split()[-1] != report.group(1) \
                or gate[0] <= body.index(command):
            found.append(f'{name}: skip/xfail gate must follow pytest on the same report')
        if report and report.group(1) not in job.get('artifacts', {}).get('paths', []):
            found.append(f'{name}: report not retained')
        if job.get('artifacts', {}).get('when') != 'always':
            found.append(f'{name}: report must be retained on failure')
        if '-rs' not in command.split() and name == 'sim':
            found.append('sim: skip reasons must be reported')
    found += timeout_violations(doc)
    found += plugin_violations(doc)
    unit = shlex.split(pytest_line(all_jobs['test']) or '')
    unit = unit[3:] if unit[:3] == ['python', '-m', 'pytest'] else unit[1:]
    shard_args = [t for t in unit if t in UNIT_PLUGIN_ARGS or t.startswith('--unit-')]
    if shard_args != UNIT_SHARD_ARGS or all_jobs['test'].get('parallel') != UNIT_SHARDS:
        found.append(f'test: must run shard $CI_NODE_INDEX of parallel: {UNIT_SHARDS} with the GitHub layout')
    github_unit = github_step('unit', '--unit-shards=')['run']
    if '--unit-durations tests/unit-durations.json' not in github_unit:
        found.append('test: GitHub no longer balances shards with tests/unit-durations.json')
    rest = [t for t in unit if t not in shard_args]
    test_flags = [t for t in rest if any(t == f or t.startswith(f + '=') for f in NARROWING_FLAGS)]
    if test_flags:
        found.append(f'test: selection narrowed by {test_flags}')
    if not any(s.startswith('python scripts/agent_doctor.py --python') for s in lines(all_jobs['test'])):
        found.append('test: prerequisite doctor missing')
    if 'TASK_CONTRACTS_REQUIRE_RUNNER' not in all_jobs['test'].get('variables', {}):
        found.append('test: runner contracts may skip')
    sim = pytest_line(all_jobs['sim']) or ''
    github_sim = github_step('sim', 'pytest -m integration')['run']
    github_sim = re.search(r'python -m pytest (.*?) -v', github_sim).group(1)
    if '-m integration' not in sim or not ignores('x ' + github_sim) <= ignores(sim):
        found.append('sim: selection must cover the GitHub sim selection')
    if not ignores(sim) - ignores('x ' + github_sim) <= DOCKER_ONLY_SIM_FILES:
        found.append('sim: unapproved extra exclusions')
    if all_jobs['sim'].get('variables', {}).get('QDRANT_SIM_URL') is None:
        found.append('sim: no Qdrant service URL')
    if not any(s.startswith('python scripts/fetch_bm25_weights.py') and '--verify-only' in s
               for s in lines(all_jobs['sim'])):
        found.append('sim: BM25 cache not verified')
    first = lines(all_jobs['gate-l1'])[:1]
    github_gate = re.sub(r'\s*\\\n\s*', ' ', github_step('gate-l1', 'gate_l1.py')['run'])
    github_gate = re.search(r'-- (python scripts/gate_l1.py[^\n]*)', github_gate).group(1)
    if first != [github_gate.strip()]:
        found.append('gate-l1: first command must be the GitHub gate command')
    haz = '\n'.join(lines(all_jobs['hazards']))
    if 'qa:hazards' not in haz or 'qa:hazards' not in github_step('hazards', 'qa:hazards')['run']:
        found.append('hazards: catalogue not run')
    found += service_violations(doc)
    found += load_violations(doc)
    found += probe_violations(doc)
    found += whole_run_violations(doc)
    found += mapping_violations(LANE_JOBS, NOT_RUN_LANES, doc)
    return found


def github_env(workflow, job, key):
    return str(WORKFLOWS[workflow]['jobs'][job].get('env', {}).get(key, '')) or None


def hash_opt_in_violations(doc):
    """Hash embeddings are opted into exactly where the GitHub twin opts in, spelled as it spells it."""
    found = []
    if 'ALLOW_HASH_MODE' in doc.get('variables', {}) or 'ALLOW_HASH_MODE' in yaml.safe_dump(doc.get('default', {})):
        found.append('ALLOW_HASH_MODE is set for every job')
    for name in jobs(doc):
        counterpart = TIMEOUT_COUNTERPARTS.get(name)
        expected = github_env(*counterpart, 'ALLOW_HASH_MODE') if counterpart else None
        if resolve(doc, name).get('variables', {}).get('ALLOW_HASH_MODE') != expected:
            found.append(f'{name}: ALLOW_HASH_MODE differs from the GitHub job')
        if any('ALLOW_HASH_MODE' in step or 'EMBED_MODE' in step for key in ('script', 'before_script')
               for step in lines(resolve(doc, name), key)):
            found.append(f'{name}: embedding mode set in the script')
    return found


def service_violations(doc, pins=None):
    """Every job service is the images.txt pin of its image, in digest form under the CI registry path."""
    found = []
    for name, job in jobs(doc).items():
        aliases = []
        for service in job.get('services', []):
            aliases.append(service.get('alias') if isinstance(service, dict) else None)
            if not isinstance(service, dict) or set(service) != SERVICE_KEYS:
                found.append(f'{name}: a service may carry only {sorted(SERVICE_KEYS)} (GitLab 17.0 audit)')
                continue
            repository = SERVICE_REPOSITORIES.get(service['alias'])
            if repository is None or service['name'] != service_reference(repository, pins):
                found.append(f'{name}: service {service["alias"]} is not the images.txt pin of its image in '
                             'digest form under CI_APPROVED_REGISTRY (a tag is never enough)')
        if sorted(map(str, aliases)) != sorted(SERVICE_JOBS.get(name, ())):
            found.append(f'{name}: its services must be exactly {sorted(SERVICE_JOBS.get(name, ()))}')
    return found


def whole_run_violations(doc):
    """load and agent-probes pass only on their whole selection; the probes also on their named witnesses."""
    found = []
    task = yaml.safe_load((ROOT / 'taskfiles/quality.yml').read_text())['tasks']['load']['cmds'][-1]
    selections = {'load': selection_of(task), 'agent-probes': selection_of(pytest_line(jobs(doc)['agent-probes']))}
    for name, selection in selections.items():
        options = gate_options(jobs(doc)[name])
        lane = next(lane for lane, job in LANE_JOBS.items() if job == name)
        if options is None or not selection or shlex.split(options.get('--selection', '')) != selection:
            found.append(f'{name}: the gate must compare the report with what the selection the job runs collects')
        elif options.get('--witnesses') != (lane if lane in LANE_WITNESSES else None):
            found.append(f'{name}: the gate must require exactly the named witnesses GitHub requires of {lane}')
    return found


def load_violations(doc):
    """The load job runs GitHub's load command, unnarrowed and untuned, behind the clean-report gate."""
    found = []
    job = jobs(doc)['load']
    body = lines(job)
    github = '\n'.join(step.get('run', '') for step in WORKFLOWS['load.yml']['jobs']['load']['steps'])
    command = re.search(r'-- \\\n\s*(sh scripts/tools/run-task\.sh qa:load)\b', github)
    addopts = re.search(r'export PYTEST_ADDOPTS="--junitxml=\$RUNNER_TEMP/load\.xml"', github)
    if not command or not addopts:
        return ['load: the GitHub load job no longer runs qa:load with a JUnit report through PYTEST_ADDOPTS']
    runs = [i for i, s in enumerate(body) if 'run-task.sh' in s or s.startswith(('pytest ', 'python -m pytest '))]
    if [body[i] for i in runs] != [command.group(1)]:
        found.append('load: must run exactly the GitHub load command')
        return found
    exports = [i for i, s in enumerate(body) if 'PYTEST_ADDOPTS' in s and s.splitlines()[0] != AMBIENT_REFUSAL]
    report = re.fullmatch(r'export PYTEST_ADDOPTS="--junitxml=\$CI_PROJECT_DIR/(\S+)"', body[exports[0]]) \
        if len(exports) == 1 else None
    gate = [i for i, s in enumerate(body) if s.startswith('python scripts/check_junit_clean.py ')]
    if not report or exports[0] > runs[0]:
        found.append('load: the report path must reach pytest through PYTEST_ADDOPTS alone, as on GitHub')
    elif len(gate) != 1 or body[gate[0]].split()[-1] != report.group(1) or gate[0] <= runs[0]:
        found.append('load: skip/xfail gate must follow the tier on the same report')
    elif f'rm -f {report.group(1)}' not in body[:runs[0]]:
        found.append('load: a stale report could satisfy the gate')
    elif report.group(1) not in job.get('artifacts', {}).get('paths', []) \
            or job.get('artifacts', {}).get('when') != 'always':
        found.append('load: report must be retained on failure')
    if job.get('variables', {}).get('QDRANT_SIM_URL') is None:
        found.append('load: no Qdrant service URL')
    # The tier reads its concurrency and duration knobs from the environment: GitHub sets none.
    if 'LOAD_' in yaml.safe_dump({k: v for k, v in resolve(doc, 'load').items() if k != 'artifacts'}):
        found.append('load: a tier knob is set; GitHub runs the defaults')
    return found


def probe_container_settings():
    """ZO_* settings the test's own OpenObserve container is started with (literal values only)."""
    return dict(re.findall(r'(ZO_[A-Z_]+)=([\w./]+)\\n', PROBE_TEST.read_text()))


def probe_violations(doc):
    """The agent-probes job runs GitHub's probe commands against Qdrant and OpenObserve job services."""
    found = []
    job = jobs(doc)['agent-probes']
    body = lines(job)
    variables = job.get('variables', {})
    github = WORKFLOWS['agent-probes.yml']['jobs']['agent-probes']['steps']
    runs = [' '.join(step.get('run', '').split()) for step in github]
    doctor = next((r for r in runs if r.startswith('python scripts/agent_doctor.py ')), None)
    probes = next((r.split(' -- ', 1)[1] for r in runs if ' -- python -m pytest ' in r), None)
    if not doctor or not probes:
        return ['agent-probes: the GitHub job no longer runs the doctor and one pytest command']
    command = pytest_line(job) or ''
    selection = [t for t in shlex.split(command) if not t.startswith('--junitxml=')]
    if selection != [t for t in shlex.split(probes) if not t.startswith('--junitxml=')]:
        found.append('agent-probes: must run exactly the GitHub probe selection')
    if doctor not in body or (command in body and body.index(doctor) > body.index(command)):
        found.append('agent-probes: the GitHub prerequisite doctor must run before the probes')
    if variables.get('QDRANT_SIM_URL') != 'http://qdrant:6333' \
            or variables.get('OPENOBSERVE_PROBE_URL') != 'http://openobserve:5080':
        found.append('agent-probes: the probes are not pointed at the job services')
    if 'OPENOBSERVE_PROBE_URL' not in PROBE_TEST.read_text():
        found.append('agent-probes: the probe suite no longer accepts a running OpenObserve')
    # One reference, to a variable GitLab itself expands: a persisted one (CI_PIPELINE_ID, CI_JOB_ID,
    # CI_JOB_TOKEN) is expanded only by the runner, and a token must never become a service password.
    password = str(variables.get('ZO_ROOT_USER_PASSWORD', ''))
    if not variables.get('ZO_ROOT_USER_EMAIL') or not re.fullmatch(r'[^$]*\$\{CI_COMMIT_SHA\}[^$]*', password):
        found.append('agent-probes: the OpenObserve root user must be set and its password derived from the '
                     'commit sha alone, never a committed literal')
    container = probe_container_settings()
    if not {'ZO_LOCAL_MODE', 'ZO_TELEMETRY', 'ZO_HTTP_ADDR'} <= set(container):
        found.append('agent-probes: the container settings of the probe suite could not be read')
    for key, value in container.items():
        if key not in O2_CONTAINER_ONLY and variables.get(key) != value:
            found.append(f'agent-probes: {key} differs from the probe suite\'s own container')
    extra = {k for k in variables if k.startswith('ZO_')} - set(container) - {'ZO_ROOT_USER_EMAIL',
                                                                             'ZO_ROOT_USER_PASSWORD'}
    if extra:
        found.append(f'agent-probes: OpenObserve settings the probe suite does not use: {sorted(extra)}')
    return found + hash_opt_in_violations(doc)


def github_selector(workflow, job):
    """The text that decides whether a GitHub producer job runs: its `if`, and its own select job."""
    document = WORKFLOWS[workflow]['jobs']
    text = str(document[job].get('if', ''))
    if 'needs.select.outputs.required' in text:
        text += '\n'.join(step.get('run', '') for step in document['select']['steps'])
    return text


def mapping_violations(lane_jobs, not_run, doc):
    """Both directions of the gate-row map: every classifier lane names its GitLab producer or is
    NOT RUN, and a GitLab job claims a lane only as the counterpart of the GitHub job producing it."""
    found = []
    if set(not_run) != NOT_RUN:
        found.append(f'NOT RUN rows must be exactly {sorted(NOT_RUN)}')
    if set(lane_jobs) & set(not_run):
        found.append('a lane is both produced and NOT RUN')
    if set(lane_jobs) | set(not_run) != set(ALL_KNOWN_LANES):
        found.append('every classifier lane must name its GitLab job or be NOT RUN, and no other lane may')
    producers = {}
    for producer in PRODUCERS:
        producers.setdefault(producer.lane, set()).add((producer.workflow, producer.job_key))
    for lane, job in sorted(lane_jobs.items()):
        if job not in jobs(doc):
            found.append(f'{lane}: {job} is not a GitLab job')
        elif {TIMEOUT_COUNTERPARTS.get(job)} != producers.get(lane):
            found.append(f'{lane}: {job} is not the counterpart of the GitHub job that produces the lane')
        elif lane != 'context_check' and f"'{lane}'" not in github_selector(*TIMEOUT_COUNTERPARTS[job]):
            found.append(f'{lane}: GitHub does not select its producer by this lane')
    return found


def timeout_ceiling(name, doc):
    """Minutes: the GitHub counterpart's timeout-minutes times the parallelism GitLab lacks."""
    workflow, counterpart = TIMEOUT_COUNTERPARTS[name]
    github = WORKFLOWS[workflow]['jobs'][counterpart]
    runs = '\n'.join(step.get('run', '') for step in github['steps'])
    gitlab = '\n'.join(lines(jobs(doc)[name]))
    if name == 'test':  # GitHub's matrix shards against GitLab's parallel jobs
        factor = len(github['strategy']['matrix']['shard']) / jobs(doc)[name].get('parallel', 1)
    elif name == 'sim':  # sim_parallel.py processes against one serial pytest
        factor = int(re.search(r'sim_parallel\.py --shards (\d+)', runs).group(1))
    elif name == 'hazards':  # qa:hazards workers (Task default 1)
        worker = re.search(r'\bWORKERS=(\d+)', gitlab)
        factor = int(re.search(r'\bWORKERS=(\d+)', runs).group(1)) / (int(worker.group(1)) if worker else 1)
    else:
        factor = 1
    return github['timeout-minutes'] * factor


def timeout_violations(doc):
    """Every job that can take one has a bounded timeout; GitLab refuses one on a trigger job."""
    found = []
    for name in jobs(doc):
        resolved = resolve(doc, name)
        if 'trigger' in resolved:
            if 'timeout' in resolved:
                found.append(f'{name}: GitLab rejects timeout on a trigger job')
            continue
        value = str(resolved.get('timeout', ''))
        minutes = re.fullmatch(r'([1-9][0-9]*)m', value)
        if name not in TIMEOUT_COUNTERPARTS:
            found.append(f'{name}: no GitHub counterpart bounds its timeout')
        elif not minutes:
            found.append(f'{name}: needs a timeout in whole minutes (for example 10m), has {value or "none"}')
        elif int(minutes.group(1)) > timeout_ceiling(name, doc):
            found.append(f'{name}: timeout {value} exceeds its GitHub-derived ceiling')
    return found


def plugin_violations(doc):
    """The unit lane loads exactly GitHub's producer plugins; sim autoloads as GitHub's sim does.

    No pytest option reaches a lane from outside its script: the three jobs a project variable could
    narrow refuse it before they run, and no job or global variable is a pytest one."""
    found = []
    body = lines(jobs(doc)['test'])
    command = pytest_line(jobs(doc)['test'])
    unit = shlex.split(command or '')
    if AUTOLOAD_OFF not in body or command is None or body.index(AUTOLOAD_OFF) > body.index(command):
        found.append(f'test: plugins autoload; GitHub\'s unit producer runs with them off ({AUTOLOAD_OFF})')
    if [t for t in unit if t in UNIT_PLUGIN_ARGS] != UNIT_PLUGIN_ARGS:
        found.append(f'test: must load exactly {" ".join(UNIT_PLUGIN_ARGS)}, as GitHub\'s unit producer does')
    for name, guarded in AMBIENT_JOBS.items():
        steps = lines(jobs(doc)[name])
        ambient = [i for i, s in enumerate(steps) if 'PYTEST_ADDOPTS' in s and 'PYTEST_PLUGINS' in s and 'exit 1' in s]
        after = [i for i, s in enumerate(steps) if s.startswith(guarded)]
        if len(ambient) != 1 or len(after) != 1 or ambient[0] > after[0] \
                or steps[ambient[0]].splitlines()[0] != AMBIENT_REFUSAL:
            found.append(f'{name}: ambient PYTEST_ADDOPTS/PYTEST_PLUGINS not refused before pytest')
    scopes = {'every job': doc.get('variables', {}), **{n: resolve(doc, n).get('variables', {}) for n in jobs(doc)}}
    for scope, variables in scopes.items():
        for key in sorted(k for k in variables if k.startswith('PYTEST_')):
            found.append(f'{scope}: {key} is a job variable; no pytest option is set outside a script')
    github_sim = yaml.safe_dump(GITHUB['jobs']['sim'])
    gitlab_sim = yaml.safe_dump(resolve(doc, 'sim'))
    if ('PYTEST_DISABLE_PLUGIN_AUTOLOAD' in github_sim) != ('PYTEST_DISABLE_PLUGIN_AUTOLOAD' in gitlab_sim):
        found.append('sim: plugin loading differs from the GitHub sim job')
    return found


def tag_guard(doc):
    return next((s for s in lines(jobs(doc)['hygiene']) if 'CI_COMMIT_TAG' in s), None)


def mutated(mutator):
    doc = copy.deepcopy(GITLAB)
    mutator(doc)
    return doc

def test_current_gitlab_definition_conforms():
    assert violations(GITLAB) == []


def test_every_gate_row_names_its_gitlab_producer_or_is_not_run():
    # Independent expectation of the whole map: the rows of the gap release record's gate table.
    assert LANE_JOBS == {
        'context_check': 'hygiene', 'lint_and_types': 'lint', 'unit_tests': 'test', 'hazards': 'hazards',
        'simulation': 'sim', 'gate_l1': 'gate-l1', 'eval_retrieval': 'gate-l1', 'load': 'load',
        'agent_probes': 'agent-probes'}
    assert set(NOT_RUN_LANES) == {'ha', 'packaging'} and len(NOT_RUN_LANES) == 2
    assert set(LANE_JOBS) | set(NOT_RUN_LANES) == set(ALL_KNOWN_LANES)
    # GitHub runs one gate-l1 job for both lanes, so one GitLab gate-l1 job produces both rows.
    selector = GITHUB['jobs']['gate-l1']['if']
    assert "'gate_l1'" in selector and "'eval_retrieval'" in selector and ' || ' in selector
    assert mapping_violations(LANE_JOBS, NOT_RUN_LANES, GITLAB) == []


MAPPING_CONTROLS = {
    'eval_retrieval left without a producer': lambda m, n: m.pop('eval_retrieval'),
    'eval_retrieval produced by the sim job': lambda m, n: m.update(eval_retrieval='sim'),
    'load produced by the sim job': lambda m, n: m.update(load='sim'),
    'agent_probes produced by the load job': lambda m, n: m.update(agent_probes='load'),
    'gate_l1 produced by the agent-probes job': lambda m, n: m.update(gate_l1='agent-probes'),
    'ha claimed by the sim job': lambda m, n: (m.update(ha='sim'), n.remove('ha')),
    'packaging claimed by the hazards job': lambda m, n: (m.update(packaging='hazards'), n.remove('packaging')),
    'load both produced and NOT RUN': lambda m, n: n.append('load'),
    'load moved back to NOT RUN': lambda m, n: (m.pop('load'), n.append('load')),
    'ha dropped from the map': lambda m, n: n.remove('ha'),
    'a lane the classifier does not know': lambda m, n: m.update(browser='test'),
    'a lane mapped to a job that does not exist': lambda m, n: m.update(load='load-tier'),
}


@pytest.mark.parametrize('name', sorted(MAPPING_CONTROLS))
def test_gate_row_map_rejects_each_wrong_or_missing_producer(name):
    lane_jobs, not_run = dict(LANE_JOBS), list(NOT_RUN_LANES)
    MAPPING_CONTROLS[name](lane_jobs, not_run)
    assert mapping_violations(lane_jobs, not_run, GITLAB), f'{name} was not detected'


PROBE_CASE = '''from tests.live_agent_probes import o2_backend  # noqa: F401


def test_backend(o2_backend):
    print('BACKEND', *o2_backend[:2], *o2_backend[2])
'''


@pytest.mark.parametrize('label, change, passes, docker_used', [
    ('a running OpenObserve is used as it is', {}, True, False),
    ('its root user is required, never guessed', {'ZO_ROOT_USER_PASSWORD': None}, False, False),
    # GitHub sets no address: the suite still starts its own pinned container.
    ('no address starts the container', {'OPENOBSERVE_PROBE_URL': None}, False, True),
])
def test_probe_suite_reaches_openobserve_by_address_or_by_its_own_container(tmp_path, label, change, passes,
                                                                             docker_used):
    class Health(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200 if self.path == '/healthz' else 404)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Health)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    origin = f'http://127.0.0.1:{server.server_port}'
    bin_dir, case = tmp_path / 'bin', tmp_path / 'case'
    bin_dir.mkdir()
    case.mkdir()
    (bin_dir / 'docker').write_text(f'#!/bin/sh\necho "docker $*" >> {shlex.quote(str(tmp_path / "docker.log"))}\nexit 1\n')
    (bin_dir / 'docker').chmod(0o755)
    (case / 'test_case.py').write_text(PROBE_CASE)
    env = {**os.environ, 'PATH': f'{bin_dir}:{os.environ["PATH"]}', 'PYTEST_ADDOPTS': '',
           'PYTHONPATH': os.pathsep.join((str(ROOT), str(ROOT / 'src'))),
           'OPENOBSERVE_PROBE_URL': origin + '/', 'ZO_ROOT_USER_EMAIL': 'probe@openobserve.invalid',
           'ZO_ROOT_USER_PASSWORD': 'synthetic-root-password'}
    for key, value in change.items():
        env.pop(key) if value is None else env.update({key: value})
    try:
        proc = subprocess.run([sys.executable, '-m', 'pytest', '-o', 'addopts=', '-p', 'no:cacheprovider', '-q',
                               '-s', '-rs', '--rootdir', str(case), str(case)], cwd=case, check=False,
                              capture_output=True, text=True, env=env, timeout=120)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert (proc.returncode == 0) is passes, proc.stdout + proc.stderr
    assert 'skipped' not in proc.stdout  # a missing prerequisite is an error, never a skip
    assert (tmp_path / 'docker.log').exists() is docker_used, label
    if passes:
        assert (f'BACKEND {origin} {origin}/api/default probe@openobserve.invalid synthetic-root-password'
                in proc.stdout)


def test_sim_exclusions_are_exactly_the_docker_driving_integration_files():
    for name in DOCKER_ONLY_SIM_FILES:
        assert '"docker"' in (ROOT / name).read_text() or "'docker'" in (ROOT / name).read_text()
    # Every other integration-marked file must reach Qdrant through QDRANT_SIM_URL.
    marked = re.compile(r'^(@pytest\.mark\.integration|pytestmark\s*=.*integration)', re.MULTILINE)
    skipped = DOCKER_ONLY_SIM_FILES | {'tests/test_load_tier.py', 'tests/test_ha_cluster.py',
                                       'tests/test_review_tooling.py'}
    checked = []
    for path in sorted((ROOT / 'tests').glob('test_*.py')):
        rel = f'tests/{path.name}'
        if rel not in skipped and marked.search(path.read_text()):
            checked.append(rel)
            assert '["docker"' not in path.read_text(), rel
    assert 'tests/test_integration_sim.py' in checked and 'tests/test_mcp_sim.py' in checked


def replace(job, prefix, new):
    index = next(i for i, s in enumerate(job['script']) if s.startswith(prefix))
    job['script'][index] = new


def extend(job, prefix, suffix):
    index = next(i for i, s in enumerate(job['script']) if s.startswith(prefix))
    job['script'][index] += suffix


UNIT_LINE = pytest_line(GITLAB['test'])


def workflow_rule(doc, needle):
    return next(r for r in doc['workflow']['rules'] if r['if'] == needle)


DRAFT_RULE = ('$CI_PIPELINE_SOURCE == "merge_request_event"'
              ' && $CI_MERGE_REQUEST_TITLE =~ /^(\\[draft\\]|\\(draft\\)|draft:)/i')


def set_unit_line(doc, line):
    doc['test']['script'][doc['test']['script'].index(UNIT_LINE)] = line


# The tags scripts/airgap/load.sh pushes for the two service images: true names of the runtime
# images, never of a job service.
QDRANT_TAG = '${CI_APPROVED_REGISTRY}/qdrant/qdrant:v1.19.2-unprivileged'
OPENOBSERVE_TAG = '${CI_APPROVED_REGISTRY}/openobserve/openobserve:v1.1.2'
NEGATIVE_CONTROLS = {
    'allow_failure on unit lane': lambda d: d['test'].update(allow_failure=True),
    'allow_failure on the child trigger': lambda d: d['lanes'].update(allow_failure=True),
    'allow_failure in a template': lambda d: d['.py-base'].update(allow_failure=True),
    'manual unit lane': lambda d: d['test'].update(when='manual'),
    'pytest status masked': lambda d: set_unit_line(d, UNIT_LINE + ' || true'),
    'skip gate removed from unit': lambda d: d['test']['script'].remove(
        'python scripts/check_junit_clean.py unit-junit.xml'),
    'skip gate before pytest': lambda d: d['test']['script'].insert(
        0, d['test']['script'].pop()),
    'report not retained': lambda d: d['test'].pop('artifacts'),
    'unit selection narrowed by -k': lambda d: set_unit_line(d, UNIT_LINE + ' -k "not slow"'),
    'unit not sharded': lambda d: d['test'].pop('parallel'),
    'unit sharded into 8 jobs': lambda d: d['test'].update(parallel=8),
    'every shard runs shard 1': lambda d: set_unit_line(
        d, UNIT_LINE.replace('--unit-shard="$CI_NODE_INDEX"', '--unit-shard=1')),
    'shard plugin not loaded': lambda d: set_unit_line(d, UNIT_LINE.replace('-p tests.ci_shard ', '')),
    'round-robin instead of the durations layout': lambda d: set_unit_line(
        d, UNIT_LINE.replace(' --unit-durations=tests/unit-durations.json', '')),
    'extra plugin in the unit lane': lambda d: set_unit_line(d, UNIT_LINE + ' -p no:randomly'),
    'doctor removed': lambda d: d['test']['script'].remove(
        'python scripts/agent_doctor.py --python "$(command -v python)"'),
    'runner contracts allowed to skip': lambda d: d['test']['variables'].clear(),
    'ruff scope shrunk': lambda d: d['lint']['script'].__setitem__(0, 'ruff check src tests'),
    'sim narrowed beyond docker-only': lambda d: extend(d['sim'], 'python -m pytest ',
                                                         ' --ignore=tests/test_mcp_sim.py'),
    'sim service by latest': lambda d: d['sim']['services'][0].update(
        name='${CI_APPROVED_REGISTRY}/qdrant/qdrant:latest'),
    'sim service by the tag the load pushes': lambda d: d['sim']['services'][0].update(name=QDRANT_TAG),
    'sim service by tag and digest': lambda d: d['sim']['services'][0].update(
        name=QDRANT_TAG + '@' + IMAGE_PINS['qdrant/qdrant']),
    'sim service by a digest images.txt does not pin': lambda d: d['sim']['services'][0].update(
        name='${CI_APPROVED_REGISTRY}/qdrant/qdrant@sha256:' + '0' * 64),
    'gate-l1 service by the tag the load pushes': lambda d: d['gate-l1']['services'][0].update(name=QDRANT_TAG),
    'gate-l1 service is the pin of another image': lambda d: d['gate-l1']['services'][0].update(
        name=service_reference('openobserve/openobserve')),
    'gate-l1 service under the pin of another image': lambda d: d['gate-l1']['services'][0].update(
        name='${CI_APPROVED_REGISTRY}/qdrant/qdrant@' + IMAGE_PINS['openobserve/openobserve']),
    'gate-l1 service removed': lambda d: d['gate-l1'].pop('services'),
    'sim with a second, unreviewed service': lambda d: d['sim']['services'].append(
        {'name': service_reference('openobserve/openobserve'), 'alias': 'openobserve'}),
    'retry on the load job': lambda d: d['load'].update(retry=2),
    'retry on the agent-probes job, on failures only': lambda d: d['agent-probes'].update(
        retry={'max': 1, 'when': 'script_failure'}),
    'retry as a default for every job': lambda d: d['default'].update(retry=1),
    'sim service from the GitLab registry': lambda d: d['sim']['services'][0].update(
        name=d['sim']['services'][0]['name'].replace('CI_APPROVED_REGISTRY', 'CI_REGISTRY')),
    'job image from the GitLab registry': lambda d: d['variables'].update(
        CI_PYTHON_IMAGE='$CI_REGISTRY/ci/python:3.14'),
    'hardcoded registry host for the job image': lambda d: d['variables'].update(
        CI_PYTHON_IMAGE='registry.example.invalid/ci/python:3.14'),
    'approved registry given a default': lambda d: d['variables'].update(
        CI_APPROVED_REGISTRY='$CI_REGISTRY/ci'),
    'job image is the pre-kit Python image': lambda d: d['variables'].update(
        CI_PYTHON_IMAGE='$CI_APPROVED_REGISTRY/ci/python:3.14'),
    'job image is the kit by a mutable tag': lambda d: d['variables'].update(
        CI_PYTHON_IMAGE=KIT_REPOSITORY + ':latest'),
    'Python from a wheelhouse': lambda d: d['.py-base'].update(before_script=[
        'python scripts/prepare_python.py --python "$(command -v python)" --wheelhouse "$PIP_FIND_LINKS"']),
    'image activation can reorder PATH in bash children': lambda d: d['.py-base']['before_script'].remove(
        'unset BASH_ENV ENV'),
    'Python job outside the kit environment': lambda d: d['gate-l1'].update(extends='.gate-pipeline'),
    'Helm from an archive': lambda d: d['sim']['script'].insert(
        1, 'sh scripts/tools/install-helm.sh --archive "$CI_HELM_ARCHIVE"'),
    'unit tools not from the kit': lambda d: d['test']['script'].remove(KIT_TOOLS),
    'hazards tools not from the kit': lambda d: replace(
        d['hazards'], 'sh scripts/devkit/link-tools.sh', 'sh scripts/tools/install-task.sh --archive x'),
    'tools linked after the doctor': lambda d: d['sim']['script'].append(
        d['sim']['script'].pop(d['sim']['script'].index(KIT_TOOLS))),
    'retired Helm archive accepted': lambda d: d['hygiene']['script'].remove(
        next(s for s in d['hygiene']['script'] if 'CI_HELM_ARCHIVE' in s)),
    'tag pipelines not admitted': lambda d: d['workflow']['rules'].remove(
        workflow_rule(d, '$CI_COMMIT_TAG')),
    'branch pipelines not admitted': lambda d: d['workflow']['rules'].pop(),
    'child pipeline not admitted': lambda d: d['workflow']['rules'].pop(0),
    'open merge request runs a duplicate branch pipeline': lambda d: d['workflow']['rules'].remove(
        workflow_rule(d, '$CI_COMMIT_BRANCH && $CI_OPEN_MERGE_REQUESTS')),
    'merge request pipelines on wip': lambda d: workflow_rule(
        d, '$CI_PIPELINE_SOURCE == "merge_request_event"')['variables'].update(CI_RUNNER_TAG='wip'),
    'draft merge requests on gate': lambda d: workflow_rule(d, DRAFT_RULE)['variables'].update(
        CI_RUNNER_TAG='gate'),
    'draft merge request rule removed': lambda d: d['workflow']['rules'].remove(workflow_rule(d, DRAFT_RULE)),
    'every merge request on wip': lambda d: workflow_rule(d, DRAFT_RULE).update(
        {'if': '$CI_PIPELINE_SOURCE == "merge_request_event"'}),
    'draft rule matches a ready merge request': lambda d: workflow_rule(d, DRAFT_RULE).update(
        {'if': '$CI_PIPELINE_SOURCE == "merge_request_event" && $CI_MERGE_REQUEST_TITLE'}),
    'draft rule needs GitLab 17.10': lambda d: workflow_rule(d, DRAFT_RULE).update(
        {'if': '$CI_PIPELINE_SOURCE == "merge_request_event" && $CI_MERGE_REQUEST_DRAFT == "true"'}),
    'draft rule also reads the 17.10 variable': lambda d: d['workflow']['rules'].insert(1, {
        'if': '$CI_PIPELINE_SOURCE == "merge_request_event" && $CI_MERGE_REQUEST_DRAFT == "true"',
        'variables': {'CI_RUNNER_TAG': 'wip'}}),
    'draft merge requests run no lanes': lambda d: d['.gate-pipeline']['rules'].insert(
        0, {'if': '$CI_MERGE_REQUEST_TITLE =~ /^draft:/i', 'when': 'never'}),
    'draft merge requests run the selector': lambda d: d['.wip-pipeline']['rules'].append(
        {'if': '$CI_MERGE_REQUEST_TITLE =~ /^draft:/i'}),
    'draft merge request pipelines never auto-cancelled': lambda d: workflow_rule(d, DRAFT_RULE).update(
        auto_cancel={'on_new_commit': 'none'}),
    'draft title regex unanchored': lambda d: workflow_rule(d, DRAFT_RULE).update(
        {'if': DRAFT_RULE.replace('/^(', '/(')}),
    'draft title regex case-sensitive': lambda d: workflow_rule(d, DRAFT_RULE).update({'if': DRAFT_RULE[:-1]}),
    'draft title regex without the colon': lambda d: workflow_rule(d, DRAFT_RULE).update(
        {'if': DRAFT_RULE.replace('draft:)', 'draft)')}),
    'draft title regex misses a GitLab prefix': lambda d: workflow_rule(d, DRAFT_RULE).update(
        {'if': DRAFT_RULE.replace('|\\(draft\\)', '')}),
    'draft rule after the ready merge request rule': lambda d: d['workflow']['rules'].insert(
        3, d['workflow']['rules'].pop(d['workflow']['rules'].index(workflow_rule(d, DRAFT_RULE)))),
    'tag pipelines on wip': lambda d: workflow_rule(d, '$CI_COMMIT_TAG')['variables'].update(
        CI_RUNNER_TAG='wip'),
    'branch pipelines on gate': lambda d: d['workflow']['rules'][-1]['variables'].update(CI_RUNNER_TAG='gate'),
    'child pipelines on gate': lambda d: d['workflow']['rules'][0]['variables'].update(CI_RUNNER_TAG='gate'),
    'a job pins its own runner tag': lambda d: d['sim'].update(tags=['wip']),
    'no auto-cancel on a newer commit': lambda d: d['workflow'].pop('auto_cancel'),
    'tag pipelines can be auto-cancelled': lambda d: workflow_rule(d, '$CI_COMMIT_TAG').pop('auto_cancel'),
    'jobs not interruptible by default': lambda d: d['default'].pop('interruptible'),
    'one job not interruptible': lambda d: d['sim'].update(interruptible=False),
    'child trigger not interruptible': lambda d: d['lanes'].pop('interruptible'),
    'lane jobs run in branch pipelines': lambda d: d['.gate-pipeline']['rules'].append(
        {'if': '$CI_COMMIT_BRANCH'}),
    'tag pipelines lose the lanes': lambda d: d['.gate-pipeline']['rules'].pop(),
    'lane job with its own rules': lambda d: d['sim'].update(rules=[{'if': '$CI_COMMIT_TAG'}]),
    'manual lanes in tag pipelines': lambda d: d['.gate-pipeline']['rules'][-1].update(when='manual'),
    'merge request lanes gated on changed paths': lambda d: d['.gate-pipeline']['rules'][0].update(
        changes=['src/**/*']),
    'delayed merge request lanes': lambda d: d['.gate-pipeline']['rules'][0].update(when='delayed'),
    'manual selector': lambda d: d['.wip-pipeline']['rules'][-1].update(when='manual'),
    'workflow rule gated on changed paths': lambda d: d['workflow']['rules'][-1].update(changes=['src/**/*']),
    'selector runs inside the child pipeline': lambda d: d['.wip-pipeline']['rules'].pop(0),
    'selector diff is only the newest push': lambda d: d['select']['script'].__setitem__(
        1, 'BASE_SHA="$CI_COMMIT_BEFORE_SHA"'),
    'selector bypasses the classifier': lambda d: d['select']['script'].__setitem__(
        2, 'python scripts/review_tooling.py profile --files README.md --out lanes-manifest.json'),
    'selector on a shallow clone': lambda d: d['select'].pop('variables'),
    'child status not mirrored': lambda d: d['lanes']['trigger'].pop('strategy'),
    'YAML variables forwarded to the child': lambda d: d['lanes']['trigger'].update(
        forward={'yaml_variables': True}),
    'child configuration not from select': lambda d: d['lanes']['trigger'].update(
        include=[{'local': '.gitlab-ci.yml'}]),
    'tag guard removed': lambda d: d['hygiene']['script'].remove(tag_guard(d)),
    'tag guard ignores protection': lambda d: d['hygiene']['script'].__setitem__(
        d['hygiene']['script'].index(tag_guard(d)), tag_guard(d).replace('CI_COMMIT_REF_PROTECTED', 'X')),
    'gate-l1 args changed': lambda d: d['gate-l1']['script'].__setitem__(
        0, d['gate-l1']['script'][0].replace('--delta eval-delta.md', '')),
    'hazards removed': lambda d: d.pop('hazards'),
    'load job removed': lambda d: d.pop('load'),
    'load runs a narrowed pytest instead of the Task': lambda d: replace(
        d['load'], 'sh scripts/tools/run-task.sh', 'python -m pytest -m integration tests/test_load_tier.py -k search'),
    'load Task given an extra argument': lambda d: extend(d['load'], 'sh scripts/tools/run-task.sh', ' -- -k search'),
    'load skip gate removed': lambda d: d['load']['script'].remove(
        next(s for s in d['load']['script'] if s.startswith('python scripts/check_junit_clean.py '))),
    'load skip gate reads another report': lambda d: replace(
        d['load'], 'python scripts/check_junit_clean.py', 'python scripts/check_junit_clean.py sim-junit.xml'),
    'load report not retained': lambda d: d['load'].pop('artifacts'),
    'load keeps a stale report': lambda d: d['load']['script'].remove('rm -f load-junit.xml'),
    'load report option after the tier': lambda d: d['load']['script'].append(d['load']['script'].pop(
        next(i for i, s in enumerate(d['load']['script']) if s.startswith('export PYTEST_ADDOPTS')))),
    'load gate without the collection comparison': lambda d: replace(
        d['load'], 'python scripts/check_junit_clean.py', 'python scripts/check_junit_clean.py load-junit.xml'),
    'load gate compares with a narrower collection': lambda d: replace(
        d['load'], 'python scripts/check_junit_clean.py',
        'python scripts/check_junit_clean.py --selection="-m integration tests/test_load_tier.py -k search" '
        'load-junit.xml'),
    'load gate asks for witnesses GitHub does not require of it': lambda d: replace(
        d['load'], 'python scripts/check_junit_clean.py',
        'python scripts/check_junit_clean.py --selection="-m integration tests/test_load_tier.py" '
        '--witnesses=agent_probes load-junit.xml'),
    'load selection narrowed through PYTEST_ADDOPTS': lambda d: extend(
        d['load'], 'export PYTEST_ADDOPTS', ' && export PYTEST_ADDOPTS="$PYTEST_ADDOPTS -k search"'),
    'load tier knob lowered': lambda d: d['load']['variables'].update(LOAD_SEARCH_DURATION_S='1'),
    'load tier knob lowered in the script': lambda d: d['load']['script'].insert(
        0, 'export LOAD_STREAMS=1'),
    'load without the Qdrant service address': lambda d: d['load']['variables'].pop('QDRANT_SIM_URL'),
    'load service by the tag the load pushes': lambda d: d['load']['services'][0].update(name=QDRANT_TAG),
    'load opts into hash mode for the job': lambda d: d['load']['variables'].update(ALLOW_HASH_MODE='true'),
    'load outside the kit environment': lambda d: d['load'].update(extends='.gate-pipeline'),
    'load tools not from the kit': lambda d: d['load']['script'].remove(KIT_TOOLS),
    'agent-probes job removed': lambda d: d.pop('agent-probes'),
    'agent-probes selection narrowed by -k': lambda d: extend(
        d['agent-probes'], 'python -m pytest ', ' -k contract'),
    'agent-probes selection deselects a probe': lambda d: extend(
        d['agent-probes'], 'python -m pytest ', ' --deselect tests/live_agent_probes.py::test_live_agent_fixed_overlong_envelope'),
    'agent-probes runs another file': lambda d: replace(
        d['agent-probes'], 'python -m pytest ',
        'python -m pytest -m integration tests/test_load_tier.py -v --junitxml=agent-probes-junit.xml'),
    'agent-probes skip gate removed': lambda d: d['agent-probes']['script'].remove(
        next(s for s in d['agent-probes']['script'] if s.startswith('python scripts/check_junit_clean.py '))),
    'agent-probes report not retained': lambda d: d['agent-probes'].pop('artifacts'),
    'agent-probes doctor removed': lambda d: d['agent-probes']['script'].remove(
        'python scripts/agent_doctor.py --profile load --python "$(command -v python)"'),
    'agent-probes doctor on the unit profile': lambda d: replace(
        d['agent-probes'], 'python scripts/agent_doctor.py', 'python scripts/agent_doctor.py --python "$(command -v python)"'),
    'agent-probes without the OpenObserve service': lambda d: d['agent-probes']['services'].pop(),
    'agent-probes OpenObserve by the tag the load pushes': lambda d: d['agent-probes']['services'][1].update(
        name=OPENOBSERVE_TAG),
    'agent-probes OpenObserve by tag and digest': lambda d: d['agent-probes']['services'][1].update(
        name=OPENOBSERVE_TAG + '@' + IMAGE_PINS['openobserve/openobserve']),
    'agent-probes OpenObserve by latest': lambda d: d['agent-probes']['services'][1].update(
        name='${CI_APPROVED_REGISTRY}/openobserve/openobserve:latest'),
    'agent-probes OpenObserve by a digest images.txt does not pin': lambda d: d['agent-probes']['services'][
        1].update(name='${CI_APPROVED_REGISTRY}/openobserve/openobserve@sha256:' + '0' * 64),
    'agent-probes OpenObserve from another repository path': lambda d: d['agent-probes']['services'][1].update(
        name='${CI_APPROVED_REGISTRY}/library/openobserve@' + IMAGE_PINS['openobserve/openobserve']),
    'agent-probes OpenObserve is the pin of another image': lambda d: d['agent-probes']['services'][1].update(
        name=service_reference('otel/opentelemetry-collector-contrib')),
    'agent-probes OpenObserve outside the approved registry': lambda d: d['agent-probes']['services'][1].update(
        name='openobserve/openobserve@' + IMAGE_PINS['openobserve/openobserve']),
    'agent-probes gate without the collection comparison': lambda d: replace(
        d['agent-probes'], 'python scripts/check_junit_clean.py',
        'python scripts/check_junit_clean.py --witnesses=agent_probes agent-probes-junit.xml'),
    'agent-probes gate compares with a narrower collection': lambda d: replace(
        d['agent-probes'], 'python scripts/check_junit_clean.py',
        'python scripts/check_junit_clean.py --selection="-m integration tests/live_agent_probes.py -k contract" '
        '--witnesses=agent_probes agent-probes-junit.xml'),
    'agent-probes gate compares with another file': lambda d: replace(
        d['agent-probes'], 'python scripts/check_junit_clean.py',
        'python scripts/check_junit_clean.py --selection="-m integration tests/test_load_tier.py" '
        '--witnesses=agent_probes agent-probes-junit.xml'),
    'agent-probes gate without the named witnesses': lambda d: replace(
        d['agent-probes'], 'python scripts/check_junit_clean.py',
        'python scripts/check_junit_clean.py --selection="-m integration tests/live_agent_probes.py" '
        'agent-probes-junit.xml'),
    'agent-probes OpenObserve from the GitLab registry': lambda d: d['agent-probes']['services'][1].update(
        name=d['agent-probes']['services'][1]['name'].replace('CI_APPROVED_REGISTRY', 'CI_REGISTRY')),
    'agent-probes Qdrant service by the tag the load pushes': lambda d: d['agent-probes']['services'][0].update(
        name=QDRANT_TAG),
    'agent-probes not pointed at the OpenObserve service': lambda d: d['agent-probes']['variables'].pop(
        'OPENOBSERVE_PROBE_URL'),
    'agent-probes not pointed at the Qdrant service': lambda d: d['agent-probes']['variables'].pop('QDRANT_SIM_URL'),
    'agent-probes committed OpenObserve password': lambda d: d['agent-probes']['variables'].update(
        ZO_ROOT_USER_PASSWORD='Committed-pass-Aa1!'),
    'agent-probes OpenObserve password from a runner-expanded variable': lambda d: d['agent-probes'][
        'variables'].update(ZO_ROOT_USER_PASSWORD='Aa1!${CI_PIPELINE_ID}${CI_COMMIT_SHA}'),
    'agent-probes OpenObserve password from the job token': lambda d: d['agent-probes']['variables'].update(
        ZO_ROOT_USER_PASSWORD='Aa1!${CI_JOB_TOKEN}'),
    'agent-probes OpenObserve telemetry left on': lambda d: d['agent-probes']['variables'].pop('ZO_TELEMETRY'),
    'agent-probes OpenObserve given an unreviewed setting': lambda d: d['agent-probes']['variables'].update(
        ZO_AUTH_DISABLED='true'),
    'agent-probes without the hash-mode opt-in': lambda d: d['agent-probes']['variables'].pop('ALLOW_HASH_MODE'),
    'agent-probes hash-mode opt-in spelled differently': lambda d: d['agent-probes']['variables'].update(
        ALLOW_HASH_MODE='1'),
    'hash mode opted in for every job': lambda d: d['variables'].update(ALLOW_HASH_MODE='true'),
    'hash mode opted in on the sim job': lambda d: d['sim']['variables'].update(ALLOW_HASH_MODE='true'),
    'hash mode forced in a script': lambda d: d['gate-l1']['script'].insert(0, 'export EMBED_MODE=hash'),
    'service configured outside the audited keys': lambda d: d['agent-probes']['services'][1].update(
        variables={'ZO_ROOT_USER_PASSWORD': 'Committed-pass-Aa1!'}),
    'service entrypoint overridden': lambda d: d['load']['services'][0].update(entrypoint=['/bin/true']),
    'agent-probes outside the kit environment': lambda d: d['agent-probes'].update(extends='.gate-pipeline'),
    'agent-probes with its own rules': lambda d: d['agent-probes'].update(rules=[{'if': '$CI_COMMIT_TAG'}]),
    'load not interruptible': lambda d: d['load'].update(interruptible=False),
    'agent-probes pins its own runner tag': lambda d: d['agent-probes'].update(tags=['gate']),
    'load allowed to fail': lambda d: d['load'].update(allow_failure=True),
    'manual agent-probes': lambda d: d['agent-probes'].update(when='manual'),
}
# Each weakening below must be caught by its own rule, not only by another one.
TIMEOUT_CONTROLS = {
    'unit job without a timeout': lambda d: d['test'].pop('timeout'),
    'select job without a timeout': lambda d: d['select'].pop('timeout'),
    'timeout above the GitHub-derived ceiling': lambda d: d['sim'].update(timeout='61m'),
    'unit timeout not scaled down with more shards': lambda d: d['test'].update(parallel=8),
    'hazards timeout not scaled down with more workers': lambda d: replace(
        d['hazards'], 'sh scripts/tools/run-task.sh qa:hazards', lines(d['hazards'])[-1] + ' WORKERS=8'),
    'timeout not in whole minutes': lambda d: d['lint'].update(timeout='1h'),
    'timeout on the trigger job': lambda d: d['lanes'].update(timeout='5m'),
    'load job without a timeout': lambda d: d['load'].pop('timeout'),
    'load timeout above the GitHub job': lambda d: d['load'].update(timeout='21m'),
    'agent-probes timeout above the GitHub job': lambda d: d['agent-probes'].update(timeout='16m'),
}
PLUGIN_CONTROLS = {
    'unit plugins autoload': lambda d: d['test']['script'].remove(AUTOLOAD_OFF),
    'unit autoload disabled only by a YAML variable': lambda d: (
        d['test']['script'].remove(AUTOLOAD_OFF), d['test']['variables'].update(PYTEST_DISABLE_PLUGIN_AUTOLOAD='1')),
    'unit autoload disabled after pytest': lambda d: d['test']['script'].append(
        d['test']['script'].pop(d['test']['script'].index(AUTOLOAD_OFF))),
    'AnyIO plugin not loaded': lambda d: set_unit_line(d, UNIT_LINE.replace('-p anyio.pytest_plugin ', '')),
    'ambient pytest options accepted': lambda d: d['test']['script'].remove(
        next(s for s in d['test']['script'] if 'PYTEST_PLUGINS' in s)),
    'sim plugin loading differs from GitHub': lambda d: d['sim']['variables'].update(
        PYTEST_DISABLE_PLUGIN_AUTOLOAD='1'),
    'load takes ambient pytest options': lambda d: d['load']['script'].remove(
        next(s for s in d['load']['script'] if 'PYTEST_PLUGINS' in s)),
    'load refuses ambient pytest options only after setting its own': lambda d: d['load']['script'].append(
        d['load']['script'].pop(next(i for i, s in enumerate(d['load']['script']) if 'PYTEST_PLUGINS' in s))),
    'load refuses only one of the two ambient options': lambda d: replace(
        d['load'], AMBIENT_REFUSAL, next(s for s in d['load']['script'] if 'PYTEST_PLUGINS' in s).replace(
            ' || [ -n "${PYTEST_PLUGINS:-}" ]', '')),
    'agent-probes takes ambient pytest options': lambda d: d['agent-probes']['script'].remove(
        next(s for s in d['agent-probes']['script'] if 'PYTEST_PLUGINS' in s)),
    'agent-probes refuses ambient pytest options only after pytest': lambda d: d['agent-probes']['script'].append(
        d['agent-probes']['script'].pop(
            next(i for i, s in enumerate(d['agent-probes']['script']) if 'PYTEST_PLUGINS' in s))),
    'a job variable narrows agent-probes': lambda d: d['agent-probes']['variables'].update(
        PYTEST_ADDOPTS='-k contract'),
    'a job variable narrows sim': lambda d: d['sim']['variables'].update(PYTEST_ADDOPTS='-k contract'),
    'a job variable gives load a plugin': lambda d: d['load']['variables'].update(PYTEST_PLUGINS='other.plugin'),
    'a global variable narrows every job': lambda d: d['variables'].update(PYTEST_ADDOPTS='-k contract'),
}
NEGATIVE_CONTROLS.update(TIMEOUT_CONTROLS)
NEGATIVE_CONTROLS.update(PLUGIN_CONTROLS)


@pytest.mark.parametrize('name', sorted(NEGATIVE_CONTROLS))
def test_static_rules_reject_each_weakened_definition(name):
    doc = mutated(lambda d: NEGATIVE_CONTROLS[name](d))
    assert violations(doc), f'{name} was not detected'


@pytest.mark.parametrize('rule, name', [*[(timeout_violations, n) for n in sorted(TIMEOUT_CONTROLS)],
                                        *[(plugin_violations, n) for n in sorted(PLUGIN_CONTROLS)]])
def test_timeout_and_plugin_rules_each_catch_their_weakening(rule, name):
    controls = {**TIMEOUT_CONTROLS, **PLUGIN_CONTROLS}
    assert rule(GITLAB) == []
    assert rule(mutated(lambda d: controls[name](d))), f'{name} was not detected by {rule.__name__}'


def test_timeouts_are_the_scaled_github_ceilings():
    # Independent expectation: GitHub's timeout-minutes (select 5, check-context 5,
    # lint 10, unit 15 over 8 shards, hazards 10 with 4 workers, sim 20 over 3
    # processes, gate-l1 15, load 20, agent-probes 15) scaled to GitLab's 4 shards, 1 worker and 1 process.
    assert {n: timeout_ceiling(n, GITLAB) for n in TIMEOUT_COUNTERPARTS} == {
        'select': 5, 'hygiene': 5, 'lint': 10, 'test': 30, 'hazards': 40, 'sim': 60, 'gate-l1': 15,
        'load': 20, 'agent-probes': 15}
    # sim takes 40m, under its 60m ceiling: 60m is GitLab's default project timeout
    # and would not bound a hung sim holding the single `gate` slot.
    assert {n: resolve(GITLAB, n)['timeout'] for n in TIMEOUT_COUNTERPARTS} == {
        'select': '5m', 'hygiene': '5m', 'lint': '10m', 'test': '30m', 'hazards': '40m', 'sim': '40m',
        'gate-l1': '15m', 'load': '20m', 'agent-probes': '15m'}


# ---- behavior: execute the real job scripts with stub tools -----------------

STUB_PYTHON = '''#!/bin/sh
if [ "$1" = -m ] && [ "$2" = pytest ]; then shift 2; exec pytest "$@"; fi
printf '%s\\n' "$*" >> "$STUB_LOG"
case "$*" in
  *check_junit_clean*) exec "$REAL_PYTHON" "$@" ;;
  *fetch_bm25*) exit "${BM25_STATUS:-0}" ;;
  *agent_doctor*) exit "${DOCTOR_STATUS:-0}" ;;
  *gate_l1*) exit "${GATE_STATUS:-0}" ;;
esac
exit 0
'''

JUNIT = {
    'clean': '<testsuite><testcase name="a"/><testcase name="b"/></testsuite>',
    'skipped': '<testsuite><testcase name="a"/><testcase name="b"><skipped type="pytest.skip"/>'
               '</testcase></testsuite>',
    'xfail': '<testsuite><testcase name="a"/><testcase name="b"><skipped type="pytest.xfail"/>'
             '</testcase></testsuite>',
    'failure': '<testsuite><testcase name="a"><failure message="x"/></testcase></testsuite>',
    'error': '<testsuite><testcase name="a"><error message="x"/></testcase></testsuite>',
    'empty': '<testsuite/>',
    'garbage': 'not xml',
    'doctype': '<!DOCTYPE x><testsuite><testcase name="a"/></testsuite>',
}
# The load and agent-probes gates collect their selection for real in the staged checkout:
# two stand-in test files, and by hand the report a whole run of each writes.
STAGED_TESTS = {
    'tests/test_load_tier.py': 'import pytest\n\npytestmark = pytest.mark.integration\n\n\n'
                               'def test_search():\n    pass\n\n\ndef test_streams():\n    pass\n',
    'tests/live_agent_probes.py': 'import pytest\n\npytestmark = pytest.mark.integration\n\n\n' + ''.join(
        f'def {name}():\n    pass\n\n\n' for name in PROBE_WITNESSES[:-1]) + (
        '@pytest.mark.parametrize("path", ["/v1/answer", "/v1/chat/completions"])\n'
        f'def {PROBE_WITNESSES[-1]}(path):\n    pass\n\n\ndef test_live_agent_other_probe():\n    pass\n'),
}
WHOLE_RUN = {
    'load': [('tests.test_load_tier', 'test_search'), ('tests.test_load_tier', 'test_streams')],
    'agent-probes': [*[('tests.live_agent_probes', name) for name in PROBE_WITNESSES[:-1]],
                     ('tests.live_agent_probes', PROBE_WITNESSES[-1] + '[/v1/answer]'),
                     ('tests.live_agent_probes', PROBE_WITNESSES[-1] + '[/v1/chat/completions]'),
                     ('tests.live_agent_probes', 'test_live_agent_other_probe')],
}


def junit_report(cases):
    return '<testsuite>' + ''.join(f'<testcase classname="{c}" name="{n}"/>' for c, n in cases) + '</testsuite>'


def clean_report(job):
    """A clean report for a job: for load and agent-probes, the whole run of the staged selection."""
    return junit_report(WHOLE_RUN[job]) if job in WHOLE_RUN else JUNIT['clean']


def stage(tmp_path):
    for name in ('scripts/__init__.py', 'scripts/check_junit_clean.py', 'scripts/ci_evidence.py',
                 'scripts/acceptance_evidence.py', 'scripts/unit_evidence.py'):
        (tmp_path / name).parent.mkdir(exist_ok=True)
        shutil.copy(ROOT / name, tmp_path / name)
    for name, text in STAGED_TESTS.items():
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(text)
    tools = tmp_path / 'scripts/tools'
    tools.mkdir(exist_ok=True)
    (tmp_path / 'scripts/devkit').mkdir(exist_ok=True)
    (tmp_path / 'scripts/devkit/link-tools.sh').write_text(
        'printf \'link-tools %s\\n\' "$*" >> "$STUB_LOG"\nexit "${LINK_STATUS:-0}"\n')
    # The Task launcher: the tier's pytest gets its report path from PYTEST_ADDOPTS alone.
    (tools / 'run-task.sh').write_text(
        'printf \'run-task %s addopts=%s\\n\' "$*" "${PYTEST_ADDOPTS-unset}" >> "$STUB_LOG"\n'
        'for a in ${PYTEST_ADDOPTS-}; do case "$a" in --junitxml=*) out="${a#--junitxml=}";; esac; done\n'
        'if [ "${JUNIT_KIND:-clean}" != none ]; then printf \'%s\' "$JUNIT_BODY" > "$out"; fi\n'
        'exit "${TASK_STATUS:-0}"\n')
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / 'python').write_text(STUB_PYTHON)
    (bin_dir / 'curl').write_text('#!/bin/sh\necho curl >> "$STUB_LOG"\n')
    for name in ('ruff', 'mypy'):
        (bin_dir / name).write_text(
            '#!/bin/sh\nprintf \'%s %s\\n\' "$(basename "$0")" "$*" >> "$STUB_LOG"\n'
            'if [ -n "$FAIL_ON" ]; then case "$(basename "$0") $*" in "$FAIL_ON"*) exit 1;; esac; fi\n')
    (bin_dir / 'pytest').write_text(
        '#!/bin/sh\nprintf \'pytest %s\\n\' "$*" >> "$STUB_LOG"\n'
        'printf \'pytest-env autoload=%s\\n\' "${PYTEST_DISABLE_PLUGIN_AUTOLOAD-unset}" >> "$STUB_LOG"\n'
        'for a in "$@"; do case "$a" in --junitxml=*) out="${a#--junitxml=}";; esac; done\n'
        'if [ "${JUNIT_KIND:-clean}" != none ]; then printf \'%s\' "$JUNIT_BODY" > "$out"; fi\n'
        'exit "${PYTEST_STATUS:-0}"\n')
    for path in bin_dir.iterdir():
        path.chmod(0o755)
    return bin_dir


@pytest.fixture(params=posix_shells())
def shell(request):
    return request.param


@pytest.mark.parametrize(('github', 'dash', 'expected'), [
    (None, '/usr/bin/dash', ('bash', 'dash')),
    ('true', '/usr/bin/dash', ('bash', 'dash')),
    # A GitHub runner without dash still collects the dash cases, which then fail.
    ('true', None, ('bash', 'dash')),
    (None, None, ('bash',)),
    ('', None, ('bash',)),
], ids=['dash-installed', 'github', 'github-without-dash', 'kit', 'github-empty'])
def test_dash_cases_are_collected_where_dash_exists_and_always_on_github(github, dash, expected):
    environ = {} if github is None else {'GITHUB_ACTIONS': github}
    assert posix_shells(environ, lambda name: dash if name == 'dash' else f'/usr/bin/{name}') == expected
    assert set(expected) <= JOB_SHELLS.keys()


@pytest.mark.parametrize(('github', 'cc', 'sh', 'expected'), [
    (None, '/usr/bin/cc', '/usr/bin/dash', True),
    # A GitHub runner without the prerequisites still collects the proofs, which then fail.
    ('true', None, '/usr/bin/bash', True),
    (None, None, '/usr/bin/dash', False),
    (None, '/usr/bin/cc', '/usr/bin/bash', False),
    ('', None, '/usr/bin/bash', False),
], ids=['cc-and-dash', 'github-without-them', 'no-cc', 'sh-is-bash', 'kit'])
def test_fork_window_proofs_are_collected_where_they_can_run_and_always_on_github(github, cc, sh, expected):
    environ = {} if github is None else {'GITHUB_ACTIONS': github}
    tools = {'cc': cc, 'sh': '/usr/bin/sh'}
    assert fork_window_proofs(environ, tools.get, lambda path: sh if path == '/usr/bin/sh' else path) is expected


def shell_run(tmp_path, shell, script, env, cwd):
    """Run job steps under `shell` as GitLab's runner would, with `sh` on PATH resolving to it."""
    path = shutil.which(shell)
    assert path, f'{shell} is required: GitLab job steps are proven under both bash and dash'
    sh_dir = tmp_path / f'sh-{shell}'
    sh_dir.mkdir(exist_ok=True)
    if not (sh_dir / 'sh').is_symlink():
        (sh_dir / 'sh').symlink_to(path)
    env = {**env, 'PATH': f'{sh_dir}:{env.get("PATH", os.environ["PATH"])}'}
    return subprocess.run([path, *JOB_SHELLS[shell], script], cwd=cwd, check=False, env=env,
                          capture_output=True, text=True)


SHELL_PROBE = """\
printf 'outer=%s pipefail=%s\\n' "$(basename "$(readlink /proc/$$/exe)")" \\
    "$(if [ -n "${BASH_VERSION:-}" ] && shopt -oq pipefail; then echo on; else echo off; fi)"
sh -c 'printf "inner=%s posix=%s\\n" "$(basename "$(readlink /proc/$$/exe)")" \\
    "$(if [ -n "${BASH_VERSION:-}" ] && shopt -oq posix; then echo on; else echo off; fi)"'
"""


def test_job_steps_and_the_sh_they_start_run_under_the_selected_shell(tmp_path, shell):
    # Guards the two-shell proof itself.
    proc = shell_run(tmp_path, shell, SHELL_PROBE, dict(os.environ), tmp_path)
    assert proc.returncode == 0, proc.stderr
    expected = {'bash': 'outer=bash pipefail=on\ninner=bash posix=on\n',
                'dash': 'outer=dash pipefail=off\ninner=dash posix=off\n'}
    assert proc.stdout == expected[shell]


def run_job(tmp_path, job, *, start=None, doc=None, shell='bash', **env):
    """Run (a tail of) a job's script lines as GitLab would: fail fast, no -u noise."""
    bin_dir = stage(tmp_path)
    steps = lines((doc or GITLAB)[job])
    if start:
        steps = steps[next(i for i, s in enumerate(steps) if s.startswith(start)):]
    log = tmp_path / 'log'
    log.write_text('')
    base = {**os.environ, 'PATH': f'{bin_dir}:{os.environ["PATH"]}', 'STUB_LOG': str(log),
            'REAL_PYTHON': sys.executable, 'CI_PROJECT_DIR': str(tmp_path)}
    for key in ('CI_TASK_ARCHIVE', 'CI_HELM_ARCHIVE', 'CI_BM25_CACHE_DIR', 'FAIL_ON', 'LINK_STATUS',
                'GITLAB_TOKEN', 'CI_MERGE_REQUEST_IID', 'PYTEST_ADDOPTS', 'PYTEST_PLUGINS',
                'PYTEST_DISABLE_PLUGIN_AUTOLOAD'):
        base.pop(key, None)
    proc = shell_run(tmp_path, shell, '\n'.join(steps), {**base, **env}, tmp_path)
    return proc, log.read_text()


@pytest.mark.parametrize('failing, expected_after', [
    ('', 3), ('ruff check', 0), ('mypy src', 1)])
def test_lint_job_fails_when_any_tool_fails(tmp_path, shell, failing, expected_after):
    proc, log = run_job(tmp_path, 'lint', shell=shell, FAIL_ON=failing)
    assert (proc.returncode == 0) == (failing == ''), proc.stderr
    executed = log.splitlines()
    # Fail fast: nothing after the failing command runs, and it is the last one.
    assert len(executed) == (3 if not failing else expected_after + 1)
    if failing:
        assert executed[-1].startswith(failing)


@pytest.mark.parametrize('job, report, tail, kind, pytest_status, passes', [
    *[('test', 'unit-junit.xml', 'rm -f unit-junit.xml', kind, status, passes) for kind, status, passes in (
        ('clean', 0, True),
        ('clean', 1, False),        # pytest itself failed
        ('failure', 0, False),      # report records a failure although status was 0
        ('skipped', 0, False),      # skipped tests are not a pass
        ('xfail', 0, False),        # xfail-laden shard is not a pass
        ('empty', 0, False),        # nothing executed
        ('garbage', 0, False),
        ('none', 0, False))],       # pytest produced no report at all
    *[('sim', 'sim-junit.xml', 'rm -f sim-junit.xml', kind, status, passes) for kind, status, passes in (
        ('clean', 0, True), ('clean', 1, False), ('skipped', 0, False))],
    *[(job, f'{job}-junit.xml', f'rm -f {job}-junit.xml', kind, status, passes)
      for job in ('load', 'agent-probes') for kind, status, passes in (
        ('clean', 0, True), ('clean', 1, False), ('failure', 0, False), ('skipped', 0, False),
        ('xfail', 0, False), ('empty', 0, False), ('none', 0, False))]])
def test_unit_and_sim_jobs_reject_every_non_clean_outcome(
        tmp_path, shell, job, report, tail, kind, pytest_status, passes):
    body = clean_report(job) if kind == 'clean' else JUNIT.get(kind, '')
    proc, log = run_job(tmp_path, job, start=tail, shell=shell, JUNIT_KIND=kind, JUNIT_BODY=body,
                        PYTEST_STATUS=str(pytest_status), TASK_STATUS=str(pytest_status))
    assert (proc.returncode == 0) is passes, proc.stdout + proc.stderr
    if pytest_status:
        assert 'check_junit_clean' not in log  # a failing run stops before the gate


@pytest.mark.parametrize('job, report', [('test', 'unit-junit.xml'), ('load', 'load-junit.xml'),
                                         ('agent-probes', 'agent-probes-junit.xml')])
def test_stale_report_cannot_satisfy_the_gate(tmp_path, shell, job, report):
    # A clean report left by an earlier run must not survive a run that writes none.
    (tmp_path / report).write_text(clean_report(job))
    proc, _ = run_job(tmp_path, job, start=f'rm -f {report}', shell=shell, JUNIT_KIND='none')
    assert proc.returncode != 0


@pytest.mark.parametrize('failing_env, passes', [
    ({}, True), ({'CI_TASK_ARCHIVE': None}, False), ({'LINK_STATUS': '2'}, False), ({'TASK_STATUS': '1'}, False),
    # A pytest option set on the project is refused: it would reach the Task's pytest and narrow the tier.
    ({'PYTEST_ADDOPTS': '-k search --junitxml=elsewhere.xml'}, False), ({'PYTEST_PLUGINS': 'other.plugin'}, False)])
def test_load_job_runs_the_github_task_with_only_the_report_option(tmp_path, shell, failing_env, passes):
    env = {'CI_TASK_ARCHIVE': str(tmp_path / 'task.tgz'), 'JUNIT_BODY': clean_report('load')}
    for key, value in failing_env.items():
        if value is None:
            env.pop(key)
        else:
            env[key] = value
    proc, log = run_job(tmp_path, 'load', shell=shell, **env)
    assert (proc.returncode == 0) is passes, proc.stdout + proc.stderr
    ran = [l for l in log.splitlines() if l.startswith('run-task ')]
    refused = any(key in env for key in ('PYTEST_ADDOPTS', 'PYTEST_PLUGINS'))
    if 'CI_TASK_ARCHIVE' not in env or 'LINK_STATUS' in env or refused:
        assert ran == []  # the tools are verified, and ambient options refused, before anything runs
    else:
        assert ran == [f'run-task qa:load addopts=--junitxml={tmp_path}/load-junit.xml']
        assert log.splitlines()[0] == f'link-tools --task-archive {env["CI_TASK_ARCHIVE"]}'
    if refused:
        assert 'PYTEST_ADDOPTS or PYTEST_PLUGINS is set; the load lane takes neither' in proc.stderr
        assert all(env[key] not in proc.stderr for key in failing_env)
        assert not (tmp_path / 'elsewhere.xml').exists() and not (tmp_path / 'load-junit.xml').exists()
    assert ('load-junit.xml' in ''.join(l for l in log.splitlines() if 'check_junit_clean.py' in l)) is passes
    if passes:
        # The gate's own collection inherits the job's report option and must not rewrite the report.
        assert (tmp_path / 'load-junit.xml').read_text() == clean_report('load')


@pytest.mark.parametrize('failing_env, passes', [
    ({}, True), ({'DOCTOR_STATUS': '2'}, False), ({'CI_TASK_ARCHIVE': None}, False), ({'LINK_STATUS': '2'}, False),
    # The ambient option that collected 1 of the probes with no refusal, and a plugin from the project.
    ({'PYTEST_ADDOPTS': '-k fixed_overlong'}, False), ({'PYTEST_PLUGINS': 'other.plugin'}, False)])
def test_agent_probes_job_prerequisites_fail_before_pytest(tmp_path, shell, failing_env, passes):
    env = {'CI_TASK_ARCHIVE': str(tmp_path / 'task.tgz'), 'JUNIT_BODY': clean_report('agent-probes')}
    for key, value in failing_env.items():
        if value is None:
            env.pop(key)
        else:
            env[key] = value
    proc, log = run_job(tmp_path, 'agent-probes', shell=shell, **env)
    assert (proc.returncode == 0) is passes, proc.stdout + proc.stderr
    assert ('pytest ' in log) is passes
    if passes:
        executed = log.splitlines()
        assert executed.index('scripts/agent_doctor.py --profile load --python ' + str(tmp_path / 'bin/python')) \
            < next(i for i, l in enumerate(executed) if l.startswith('pytest '))
        selection = next(l for l in executed if l.startswith('pytest '))
        assert selection == ('pytest -m integration tests/live_agent_probes.py -v '
                             '--junitxml=agent-probes-junit.xml')
    if any(key in env for key in ('PYTEST_ADDOPTS', 'PYTEST_PLUGINS')):
        assert 'PYTEST_ADDOPTS or PYTEST_PLUGINS is set; the agent-probes lane takes neither' in proc.stderr
        assert all(env[key] not in proc.stderr for key in failing_env)


def gate(tmp_path, report, *options, **env):
    """Run the staged clean-report gate on a report text, as the jobs' last step does."""
    stage(tmp_path)
    (tmp_path / 'report.xml').write_text(report)
    base = {k: v for k, v in os.environ.items() if k not in ('PYTEST_ADDOPTS', 'PYTEST_PLUGINS')}
    return subprocess.run([sys.executable, 'scripts/check_junit_clean.py', *options, 'report.xml'], cwd=tmp_path,
                          check=False, capture_output=True, text=True, env={**base, **env})


PARTIAL_RUNS = {
    'the whole selection': (lambda cases: cases, True),
    'one test of the selection': (lambda cases: cases[:1], False),
    'all but the last test': (lambda cases: cases[:-1], False),
    'the right count, one test run twice in place of another': (lambda cases: [*cases[:-1], cases[0]], False),
    'a test the selection does not collect, added': (lambda cases: [*cases, (cases[0][0], 'test_elsewhere')], False),
    'the right names under another module': (lambda cases: [('tests.other', n) for _, n in cases], False),
}


@pytest.mark.parametrize('job', sorted(WHOLE_RUN))
@pytest.mark.parametrize('label', sorted(PARTIAL_RUNS))
def test_load_and_agent_probes_pass_only_on_a_report_of_their_whole_selection(tmp_path, shell, job, label):
    # The job's own steps from the report's removal on: only the report the run wrote differs.
    change, passes = PARTIAL_RUNS[label]
    proc, log = run_job(tmp_path, job, start=f'rm -f {job}-junit.xml', shell=shell,
                        CI_TASK_ARCHIVE=str(tmp_path / 'task.tgz'), JUNIT_BODY=junit_report(change(WHOLE_RUN[job])))
    assert (proc.returncode == 0) is passes, proc.stdout + proc.stderr
    assert 'check_junit_clean.py' in log
    if not passes:
        assert 'FAIL: the report holds' in proc.stderr and 'the selection collects' in proc.stderr


def test_a_partial_run_names_the_tests_it_left_out(tmp_path):
    cases = WHOLE_RUN['agent-probes']
    proc = gate(tmp_path, junit_report(cases[:1]), '--selection=-m integration tests/live_agent_probes.py')
    assert proc.returncode == 1
    assert (f'FAIL: the report holds 1 tests but the selection collects {len(cases)}; {len(cases) - 1} collected '
            'tests are not in the report and 0 reported tests are not in the collection') in proc.stderr
    assert f'not run: tests.live_agent_probes::{cases[1][1]}' in proc.stderr


@pytest.mark.parametrize('ambient', [{}, {'PYTEST_ADDOPTS': '-k search --junitxml=report.xml'},
                                     {'PYTEST_PLUGINS': 'no_such_plugin_module'},
                                     {'FORCE_COLOR': '1', 'PY_COLORS': '1'}])
def test_the_gate_collection_takes_no_ambient_option_and_never_rewrites_the_report(tmp_path, ambient):
    # In the load job PYTEST_ADDOPTS still names the report when the gate runs: a collection that
    # inherited it would replace the report with an empty one, and one narrowed by it would agree
    # with a narrowed run. Forced colour (a project, group or runner variable) would colour the
    # lines the gate parses: the collection asks for none, so a whole report still passes.
    whole, narrowed = junit_report(WHOLE_RUN['load']), junit_report(WHOLE_RUN['load'][:1])
    proc = gate(tmp_path, whole, '--selection=-m integration tests/test_load_tier.py', **ambient)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert (tmp_path / 'report.xml').read_text() == whole
    proc = gate(tmp_path, narrowed, '--selection=-m integration tests/test_load_tier.py', **ambient)
    assert proc.returncode == 1 and 'the selection collects 2' in proc.stderr
    assert (tmp_path / 'report.xml').read_text() == narrowed


@pytest.mark.parametrize('selection', ['-m integration tests/absent_file.py', '-m integration --no-such-option',
                                       '-m no_such_marker tests/test_load_tier.py', ''])
def test_a_selection_that_collects_nothing_or_fails_is_not_a_pass(tmp_path, selection):
    proc = gate(tmp_path, junit_report(WHOLE_RUN['load']), f'--selection={selection}')
    assert proc.returncode == 1 and proc.stderr.startswith('FAIL: ')


AWKWARD_IDS = '''import pytest


@pytest.mark.parametrize("value", ["/v1/chat/completions", "a.b", "x y", "br[ack]et", "a::b", "", "-k x"])
def test_param(value):
    pass


@pytest.mark.parametrize("left", [1, 2])
@pytest.mark.parametrize("right", ["/a", "/b"])
def test_matrix(left, right):
    pass


class TestGroup:
    def test_method(self):
        pass

    @pytest.mark.parametrize("value", ["p/q.r"])
    def test_param_method(self, value):
        pass
'''


@pytest.mark.parametrize('narrowing, passes', [((), True), (('-k', 'matrix'), False),
                                               (('--deselect', 'tests/test_ids.py::TestGroup::test_method'), False)])
def test_the_gate_reads_real_pytest_reports_of_awkward_ids_as_pytest_writes_them(tmp_path, narrowing, passes):
    # The report is pytest's own, so the node-id mapping is checked against the installed writer.
    stage(tmp_path)
    (tmp_path / 'tests/test_ids.py').write_text(AWKWARD_IDS)
    base = {k: v for k, v in os.environ.items() if k not in ('PYTEST_ADDOPTS', 'PYTEST_PLUGINS')}
    run = subprocess.run([sys.executable, '-m', 'pytest', '-o', 'addopts=', '-p', 'no:cacheprovider', '-q',
                          '--junitxml=report.xml', 'tests/test_ids.py', *narrowing], cwd=tmp_path, check=False,
                         capture_output=True, text=True, env=base)
    assert run.returncode == 0, run.stdout + run.stderr
    proc = subprocess.run([sys.executable, 'scripts/check_junit_clean.py', '--selection=tests/test_ids.py',
                           'report.xml'], cwd=tmp_path, check=False, capture_output=True, text=True, env=base)
    assert (proc.returncode == 0) is passes, proc.stdout + proc.stderr
    if passes:
        assert 'ok: the report holds exactly the 13 tests the selection collects' in proc.stdout


WITNESS_REPORTS = {
    'the five named probes': (lambda names: names, True),
    'one probe': (lambda names: names[:1], False),
    'four of the five': (lambda names: names[:-1], False),
    'the citation-only probe missing': (lambda names: [n for n in names if 'citation_only' not in n], False),
    'a named probe twice': (lambda names: [*names, names[0]], False),
    'a named probe as distinct parametrized cases': (
        lambda names: [*names[:-1], names[-1] + '[/v1/answer]', names[-1] + '[/v1/chat]'], True),
    'a parametrized case twice': (lambda names: [*names[:-1], names[-1] + '[a]', names[-1] + '[a]'], False),
    'five other probes': (lambda names: [f'test_other_{i}' for i in range(5)], False),
}


@pytest.mark.parametrize('label', sorted(WITNESS_REPORTS))
def test_agent_probes_gate_requires_the_named_witnesses_github_acceptance_requires(tmp_path, label):
    change, passes = WITNESS_REPORTS[label]
    report = junit_report([('tests.live_agent_probes', name) for name in change(list(PROBE_WITNESSES))])
    proc = gate(tmp_path, report, '--witnesses=agent_probes')
    assert (proc.returncode == 0) is passes, proc.stdout + proc.stderr
    # Counts alone accept every one of these reports: the witness rule is what refuses.
    assert gate(tmp_path, report).returncode == 0
    if not passes:
        assert 'FAIL: the report lacks a named witness of agent_probes, or repeats one' in proc.stderr
    wrong_module = report.replace('tests.live_agent_probes', 'tests.unrelated')
    assert gate(tmp_path, wrong_module, '--witnesses=agent_probes').returncode == 1


def test_the_named_witnesses_have_one_owner_and_exist_in_the_probe_suite():
    assert LANE_WITNESSES == {'agent_probes': ('tests.live_agent_probes', PROBE_WITNESSES)}
    defined = {node.name for node in ast.parse(PROBE_TEST.read_text()).body if isinstance(node, ast.FunctionDef)}
    assert set(PROBE_WITNESSES) <= defined
    # GitHub's acceptance and the GitLab gate both call the owner; neither holds a list of its own.
    for path in ('scripts/acceptance_evidence.py', 'scripts/check_junit_clean.py', '.gitlab-ci.yml'):
        text = (ROOT / path).read_text()
        assert sum(text.count(name) for name in PROBE_WITNESSES) == (5 if path.endswith('evidence.py') else 0)
    assert "require_witnesses(producer.lane, files['tests.xml'])" in (ROOT / 'scripts/acceptance_evidence.py').read_text()
    proc = subprocess.run([sys.executable, str(ROOT / 'scripts/check_junit_clean.py'), '--witnesses=load',
                           os.devnull], check=False, capture_output=True, text=True)
    # A lane with no named witnesses cannot be asked for them: a usage error, before any report is read.
    assert proc.returncode == 2 and 'no named witnesses are defined for that lane' in proc.stderr


@pytest.mark.parametrize('failing_env, passes', [
    ({}, True), ({'BM25_STATUS': '3'}, False), ({'DOCTOR_STATUS': '2'}, False),
    ({'CI_TASK_ARCHIVE': None}, False), ({'LINK_STATUS': '2'}, False)])
def test_sim_job_prerequisites_fail_before_pytest(tmp_path, shell, failing_env, passes):
    env = {'CI_TASK_ARCHIVE': str(tmp_path / 'task.tgz'),
           'CI_BM25_CACHE_DIR': str(tmp_path / 'bm25'), 'JUNIT_BODY': JUNIT['clean']}
    for key, value in failing_env.items():
        if value is None:
            env.pop(key)
        else:
            env[key] = value
    proc, log = run_job(tmp_path, 'sim', shell=shell, **env)
    assert (proc.returncode == 0) is passes, proc.stdout + proc.stderr
    assert ('pytest ' in log) is passes
    if 'CI_TASK_ARCHIVE' in env:
        assert f'link-tools --task-archive {env["CI_TASK_ARCHIVE"]}' in log.splitlines()
    if passes:
        selection = next(l for l in log.splitlines() if l.startswith('pytest '))
        assert '-m integration' in selection and '--junitxml=sim-junit.xml' in selection


@pytest.mark.parametrize('status', [0, 1])
def test_gate_l1_regression_fails_the_job_and_posts_no_note(tmp_path, shell, status):
    (tmp_path / 'eval-delta.md').write_text('delta')
    proc, log = run_job(tmp_path, 'gate-l1', shell=shell, GATE_STATUS=str(status),
                        GITLAB_TOKEN='synthetic' if status else '',
                        CI_MERGE_REQUEST_IID='3' if status else '')
    assert proc.returncode == status, proc.stderr
    assert 'gate_l1.py' in log
    assert 'curl' not in log  # a failed gate never reaches the advisory MR note


# ---- the real junit writer, not a hand-written report -----------------------

def real_pytest_report(tmp_path, body, *args):
    case = tmp_path / 'case'
    case.mkdir()
    (case / 'test_case.py').write_text('import pytest\n' + body)
    report = tmp_path / 'report.xml'
    subprocess.run([sys.executable, '-m', 'pytest', '-o', 'addopts=', '-p', 'no:cacheprovider',
                    '-q', f'--junitxml={report}', '--rootdir', str(case), str(case), *args],
                   cwd=case, check=False, capture_output=True, text=True,
                   env={**os.environ, 'PYTEST_ADDOPTS': ''})
    return subprocess.run([sys.executable, str(ROOT / 'scripts/check_junit_clean.py'), str(report)],
                          check=False, capture_output=True, text=True)


@pytest.mark.parametrize('body, passes', [
    ('def test_ok():\n    assert True\n', True),
    ('def test_ok():\n    assert True\n\n@pytest.mark.skip\ndef test_s():\n    pass\n', False),
    ('def test_ok():\n    assert True\n\n@pytest.mark.xfail\ndef test_x():\n    assert False\n', False),
    ('import missing_module_for_collection_error\n', False),
])
def test_real_pytest_reports_classify_as_the_gate_requires(tmp_path, body, passes):
    result = real_pytest_report(tmp_path, body)
    assert (result.returncode == 0) is passes, result.stdout + result.stderr


def test_junit_gate_uses_the_github_evidence_counting_rule():
    from scripts.ci_evidence import junit_bytes
    for kind, raw in JUNIT.items():
        try:
            counts = junit_bytes(raw.encode())
        except (ValueError, ET.ParseError):
            counts = None
        clean = counts is not None and not any(counts[k] for k in ('failed', 'errors', 'skipped'))
        assert clean is (kind == 'clean'), kind


# ---- pipeline shape: gate, wip and lane selection --------------------------

@pytest.mark.parametrize('label', sorted(GATE_SCENARIOS))
def test_merge_request_and_tag_pipelines_run_every_lane_directly_on_gate(label):
    run = pipeline(GITLAB, GATE_SCENARIOS[label])
    assert run is not None
    assert run['jobs'] == REQUIRED_JOBS  # no selector, no child: the gate runs every lane
    assert run['variables'] == {'CI_RUNNER_TAG': 'gate'}
    assert GITLAB['default']['tags'] == ['$CI_RUNNER_TAG']
    assert resolve(GITLAB, 'test')['parallel'] == UNIT_SHARDS


@pytest.mark.parametrize('label', sorted(DRAFT_SCENARIOS))
def test_a_draft_merge_request_runs_every_lane_directly_on_wip(label):
    # Marking a merge request ready starts no new pipeline, so a draft pipeline
    # may be the one a merge rests on: no selection, but off the gate slot.
    run = pipeline(GITLAB, DRAFT_SCENARIOS[label])
    assert run is not None
    assert run['jobs'] == REQUIRED_JOBS and not run['jobs'] & SELECTION_JOBS
    assert run['variables'] == {'CI_RUNNER_TAG': 'wip'}
    assert run['auto_cancel'] == {'on_new_commit': 'interruptible'}
    assert resolve(GITLAB, 'test')['parallel'] == UNIT_SHARDS


def test_only_a_draft_merge_request_leaves_the_gate():
    assert pipeline(GITLAB, {**MR, 'CI_MERGE_REQUEST_DRAFT': 'true'})['variables'] == {'CI_RUNNER_TAG': 'gate'}
    assert pipeline(GITLAB, {**DRAFT_MR, 'CI_MERGE_REQUEST_DRAFT': 'false'})['variables'] == {
        'CI_RUNNER_TAG': 'wip'}
    for title in READY_TITLES:
        assert pipeline(GITLAB, {**MR, 'CI_MERGE_REQUEST_TITLE': title})['variables'] == {
            'CI_RUNNER_TAG': 'gate'}, title
    # A tag never matches a draft rule, even if draft variables leaked into its scope.
    tag = pipeline(GITLAB, {**TAG, 'CI_MERGE_REQUEST_DRAFT': 'true', 'CI_MERGE_REQUEST_TITLE': 'Draft: x'})
    assert tag['variables'] == {'CI_RUNNER_TAG': 'gate'} and tag['jobs'] == REQUIRED_JOBS
    assert tag['auto_cancel'] == {'on_new_commit': 'none'}


@pytest.mark.parametrize('label', sorted(WIP_SCENARIOS))
def test_branch_pipelines_run_the_selector_and_its_child_on_wip(label):
    run = pipeline(GITLAB, WIP_SCENARIOS[label])
    assert run is not None
    assert run['jobs'] == SELECTION_JOBS
    assert run['variables'] == {'CI_RUNNER_TAG': 'wip'}
    lanes = resolve(GITLAB, 'lanes')
    assert lanes['trigger']['include'] == [{'artifact': 'lanes.yml', 'job': 'select'}]
    assert lanes['trigger']['strategy'] == 'depend' and lanes['needs'] == ['select']
    child = pipeline(GITLAB, {**WIP_SCENARIOS[label], 'CI_PIPELINE_SOURCE': 'parent_pipeline'})
    assert child is not None and child['variables'] == {'CI_RUNNER_TAG': 'wip'}
    assert child['jobs'] == set()  # nothing runs in a child unless the generator selects it


@pytest.mark.parametrize('label', sorted(NOT_ADMITTED))
def test_no_duplicate_or_refless_pipeline_is_created(label):
    assert pipeline(GITLAB, NOT_ADMITTED[label]) is None


def test_every_job_is_interruptible_and_nothing_cancels_a_tag_pipeline():
    assert GITLAB['default']['interruptible'] is True
    for name in jobs(GITLAB):
        job = resolve(GITLAB, name)
        assert job.get('interruptible', GITLAB['default']['interruptible']) is True, name
        if 'trigger' in job:  # default keywords are not relied on for a trigger job
            assert GITLAB[name]['interruptible'] is True
    assert pipeline(GITLAB, TAG)['auto_cancel'] == {'on_new_commit': 'none'}
    assert not keys_anywhere(GITLAB, 'allow_failure')


@pytest.mark.parametrize('variables', [MR, DRAFT_MR, BRANCH, CHILD],
                         ids=['merge request', 'draft merge request', 'branch', 'child'])
def test_a_newer_commit_cancels_older_merge_request_and_branch_pipelines(variables):
    assert pipeline(GITLAB, variables)['auto_cancel'] == {'on_new_commit': 'interruptible'}


# ---- the select job, run for real on synthetic histories ---------------------

SELECT_INPUTS = ('scripts/__init__.py', 'scripts/review_tooling.py', 'scripts/gitlab_lanes.py',
                 'src/mainframe_rag/ingest/rules_version.py', PROBE_SELECTOR)
GIT_ENV = {'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_AUTHOR_NAME': 'ci',
           'GIT_AUTHOR_EMAIL': 'ci@example.invalid', 'GIT_COMMITTER_NAME': 'ci',
           'GIT_COMMITTER_EMAIL': 'ci@example.invalid'}


def git(cwd, *args):
    return subprocess.run(['git', *args], cwd=cwd, check=True, capture_output=True, text=True,
                          env={**os.environ, **GIT_ENV}).stdout.strip()


def python_on_path(tmp_path):
    """A `python` that is this interpreter, as the job image's python is."""
    bin_dir = tmp_path / 'pybin'
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / 'python').write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
    (bin_dir / 'python').chmod(0o755)
    return bin_dir


def run_select(tmp_path, commits, shell='bash', inputs=SELECT_INPUTS):
    """Push `main`, branch off it, commit `commits`, then run the real select job in a fresh clone."""
    seed = tmp_path / 'seed'
    seed.mkdir()
    git(seed, 'init', '-q', '-b', 'main')
    for name in (*inputs, '.gitlab-ci.yml'):
        (seed / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / name, seed / name)
    (seed / 'README.md').write_text('seed\n')
    git(seed, 'add', '.')
    git(seed, 'commit', '-q', '-m', 'seed')
    git(tmp_path, 'clone', '-q', '--bare', str(seed), 'origin.git')
    work = tmp_path / 'work'
    git(tmp_path, 'clone', '-q', '--branch', 'main', str(tmp_path / 'origin.git'), 'work')
    git(work, 'checkout', '-q', '-b', 'feature')
    for files in commits:
        for name, text in files.items():
            (work / name).parent.mkdir(parents=True, exist_ok=True)
            (work / name).write_text(text)
        git(work, 'add', '.')
        git(work, 'commit', '-q', '-m', 'change')
    # GitLab checks out the pipeline SHA detached, with only that ref fetched.
    git(work, 'checkout', '-q', '--detach')
    git(work, 'update-ref', '-d', 'refs/remotes/origin/main')
    git(work, 'branch', '-q', '-D', 'main')
    env = {**os.environ, **GIT_ENV, 'PATH': f'{python_on_path(tmp_path)}:{os.environ["PATH"]}',
           'CI_DEFAULT_BRANCH': 'main', 'CI_COMMIT_SHA': git(work, 'rev-parse', 'HEAD'),
           'PYTHONPATH': ''}
    env.pop('GITHUB_OUTPUT', None)
    proc = shell_run(tmp_path, shell, '\n'.join(lines(GITLAB['select'])), env, work)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    config = yaml.safe_load((work / 'lanes.yml').read_text())
    return pipeline(child_doc(GITLAB, config), CHILD), proc.stdout


@pytest.mark.parametrize('label, commits, expected, not_run', [
    ('prose only', [{'docs/notes.md': 'x\n'}], {'hygiene'}, set()),
    ('tests only', [{'tests/test_config.py': 'x = 1\n'}], {'hygiene', 'lint', 'test', 'hazards'}, set()),
    # The base is the merge base, not the previous push: a docs push after a
    # storage change (whose pipeline was auto-cancelled) still selects sim.
    # A storage change selects the load tier, and no HTTP probes: the classifier decides, as on GitHub.
    ('storage then prose', [{'src/mainframe_rag/ingest/chunker.py': 'x = 1\n'}, {'README.md': 'y\n'}],
     REQUIRED_JOBS - {'agent-probes'}, {'ha'}),
    ('agent code', [{'src/mainframe_rag/agent/app.py': 'x = 1\n'}],
     REQUIRED_JOBS - {'gate-l1'}, set()),
    # GitHub's agent-probes selector also runs for its own inputs, which select no agent_probes lane.
    ('an input of the probe suite', [{'scripts/check_live.py': 'x = 1\n'}],
     {'hygiene', 'lint', 'test', 'hazards', 'agent-probes'}, set()),
    ('unmapped path fails closed', [{'unmapped/thing.bin': 'x\n'}], REQUIRED_JOBS, {'ha', 'packaging'}),
    ('GitLab pipeline definition', [{'.gitlab-ci.yml': '# changed\n', 'pyproject.toml': '\n'}],
     REQUIRED_JOBS, {'packaging'}),
    ('no change against the default branch', [], REQUIRED_JOBS, {'ha', 'packaging'}),
])
def test_select_job_child_pipeline_runs_exactly_the_classified_lanes(tmp_path, shell, label, commits, expected,
                                                                     not_run):
    child, output = run_select(tmp_path, commits, shell)
    assert child is not None and child['variables'] == {'CI_RUNNER_TAG': 'wip'}
    assert child['jobs'] == expected, output
    reported = [l for l in output.splitlines() if l.startswith('NOT RUN (no GitLab job): ')]
    # Lanes with no GitLab job are named, never counted as run; a produced lane is never named.
    assert set(' '.join(reported).split(': ', 1)[-1].split() if reported else ()) == not_run, output


def test_select_job_runs_every_lane_when_the_probe_selector_cannot_be_read(tmp_path, shell):
    inputs = tuple(name for name in SELECT_INPUTS if name != PROBE_SELECTOR)
    child, output = run_select(tmp_path, [{'docs/notes.md': 'x\n'}], shell, inputs=inputs)
    assert child['jobs'] == REQUIRED_JOBS, output
    assert f'agent-probes selector unreadable: {PROBE_SELECTOR}' in output


def test_the_probe_selector_paths_are_read_from_the_github_workflow(tmp_path):
    # Independent reading: the select step's own Python literal, evaluated.
    step = next(s['run'] for s in WORKFLOWS['agent-probes.yml']['jobs']['select']['steps']
                if 'own_inputs' in s.get('run', ''))
    literal = re.search(r'own_inputs = (\{.*?\})', step, re.DOTALL).group(1)
    expected = ast.literal_eval(literal)
    assert probe_inputs() == frozenset(expected) and 'tests/live_agent_probes.py' in expected
    assert "'agent_probes' in manifest['required_lanes'] or bool(own_inputs.intersection(" in step
    for broken in ("own_inputs = {'a.py', path}\n", "own_inputs = {}\n", 'no selector\n',
                   "own_inputs = {'a.py'}\nown_inputs = {'b.py'}\n"):
        (tmp_path / PROBE_SELECTOR).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / PROBE_SELECTOR).write_text(broken)
        assert probe_inputs(tmp_path) is None, broken
    assert probe_inputs(tmp_path / 'absent') is None


@pytest.mark.parametrize('manifest, expected', [
    ({'required_lanes': ['context_check', 'packaging'], 'changed_paths': ['charts/x.yaml']}, {'hygiene'}),
    ({'required_lanes': ['context_check', 'new_lane'], 'changed_paths': ['a.py']}, REQUIRED_JOBS),
    ({'required_lanes': [], 'changed_paths': ['scripts/check_junit_clean.py']}, REQUIRED_JOBS),
    ({'required_lanes': ['eval_retrieval'], 'changed_paths': ['a.py']}, {'hygiene', 'gate-l1'}),
    ({'required_lanes': ['load', 'agent_probes', 'ha'], 'changed_paths': ['a.py']},
     {'hygiene', 'load', 'agent-probes'}),
    ({'required_lanes': ['context_check'], 'changed_paths': ['tests/live_agent_probes.py']},
     {'hygiene', 'agent-probes'}),
])
def test_generator_fails_closed_on_unknown_lanes_and_pipeline_inputs(manifest, expected):
    assert set(selected_jobs(manifest)[0]) == expected


@pytest.mark.parametrize('raw', ['not json', '[]', '{"required_lanes": "unit_tests", "changed_paths": []}',
                                 '{"changed_paths": []}'])
def test_generator_refuses_an_unreadable_manifest(tmp_path, raw):
    (tmp_path / 'manifest.json').write_text(raw)
    proc = subprocess.run([sys.executable, str(ROOT / 'scripts/gitlab_lanes.py'), '--manifest',
                           str(tmp_path / 'manifest.json'), '--out', str(tmp_path / 'lanes.yml')],
                          check=False, capture_output=True, text=True)
    assert proc.returncode == 2 and 'cannot select lanes' in proc.stderr
    assert not (tmp_path / 'lanes.yml').exists()


# ---- unit shards: GitLab's parallel index reaches the shard plugin -----------

@pytest.mark.parametrize('index', range(1, UNIT_SHARDS + 1))
def test_each_parallel_job_runs_its_own_shard_of_four(tmp_path, shell, index):
    proc, log = run_job(tmp_path, 'test', start='rm -f unit-junit.xml', shell=shell, JUNIT_BODY=JUNIT['clean'],
                        CI_NODE_INDEX=str(index), CI_NODE_TOTAL=str(UNIT_SHARDS))
    assert proc.returncode == 0, proc.stderr
    argv = shlex.split(next(l for l in log.splitlines() if l.startswith('pytest ')))
    assert [a for a in argv if a.startswith('--unit-')] == [
        f'--unit-shard={index}', '--unit-shards=4', '--unit-durations=tests/unit-durations.json']


def unit_steps(line):
    """The test job's steps from its ambient-option refusal through pytest, with `line` as the pytest command."""
    body = lines(GITLAB['test'])
    start = next(i for i, s in enumerate(body) if 'PYTEST_PLUGINS' in s)
    return '\n'.join([*body[start:body.index(UNIT_LINE)], line])


def test_a_job_without_parallel_variables_cannot_pass_as_a_shard(tmp_path):
    # Without GitLab's parallel variables the shard options are empty; the real plugin refuses them.
    unset = UNIT_LINE.replace('$CI_NODE_INDEX', '').replace('$CI_NODE_TOTAL', '')
    env = {k: v for k, v in os.environ.items() if not k.startswith(('PYTEST_', 'CI_NODE_'))}
    proc = shell_run(tmp_path, 'bash', unit_steps(unset.replace('--junitxml=unit-junit.xml', '--collect-only')),
                     {**env, 'PATH': f'{python_on_path(tmp_path)}:{os.environ["PATH"]}'}, ROOT)
    assert proc.returncode == 4 and 'unit-shard' in proc.stderr, proc.stdout + proc.stderr


COLLECTOR = """import os


def pytest_collection_finish(session):
    with open(os.environ['COLLECTED_OUT'], 'w', encoding='utf-8') as handle:
        handle.write('\\n'.join(item.nodeid for item in session.items))
"""


def collect(tmp_path, command, label, **env):
    out = tmp_path / f'{label}.txt'
    clean = {k: v for k, v in os.environ.items()
             if k not in ('PYTEST_ADDOPTS', 'PYTEST_PLUGINS', 'PYTEST_DISABLE_PLUGIN_AUTOLOAD', 'CI_NODE_INDEX',
                          'CI_NODE_TOTAL')}
    proc = shell_run(tmp_path, 'bash', unit_steps(command),
                     {**clean, 'PATH': f'{python_on_path(tmp_path)}:{os.environ["PATH"]}',
                      'PYTHONPATH': str(tmp_path), 'COLLECTED_OUT': str(out), **env}, ROOT)
    assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-2000:]
    return out.read_text(encoding='utf-8').splitlines()


def test_four_shards_are_a_disjoint_complete_partition_of_the_real_collection(tmp_path):
    from scripts.unit_evidence import select_nodes
    (tmp_path / 'unit_collector.py').write_text(COLLECTOR)
    collect_only = UNIT_LINE.replace('--junitxml=unit-junit.xml',
                                     '--collect-only -p no:cacheprovider -p unit_collector')
    assert collect_only != UNIT_LINE
    unsharded = re.sub(r' --unit-[a-z-]+=\S+', '', collect_only)
    full = collect(tmp_path, unsharded, 'full')
    assert len(full) == len(set(full)) > 100
    assert 'tests/test_ci_gitlab_parity.py::' + sys._getframe().f_code.co_name in full
    shards = [collect(tmp_path, collect_only, f'shard-{index}', CI_NODE_INDEX=str(index),
                      CI_NODE_TOTAL=str(UNIT_SHARDS)) for index in range(1, UNIT_SHARDS + 1)]
    assert all(shards)
    assert sum(len(shard) for shard in shards) == len(full)  # disjoint ...
    assert set().union(*map(set, shards)) == set(full)       # ... and complete
    durations = (ROOT / 'tests/unit-durations.json').read_text(encoding='utf-8')
    for index, shard in enumerate(shards, start=1):  # the layout GitHub's producer computes for 4
        assert sorted(shard) == select_nodes(full, index, UNIT_SHARDS, durations)


PLUGIN_PROBE = """import inspect
import json
import os
import sysconfig
from pathlib import Path


def classify(name, path, root, site_dirs):
    # The names tests/ci_shard.py records for GitHub's native unit evidence. A module
    # installed in this interpreter's site-packages is named, even when the environment
    # sits inside the checkout; any other module under the rootdir is reported
    # by its relative path, so one that loads only from the checkout stays visible.
    if name == '_pytest' or name.startswith('_pytest.'):
        return '_pytest'
    if path:
        resolved = Path(path).resolve()
        if any(resolved.is_relative_to(site) for site in site_dirs):
            return name
        if resolved.is_relative_to(root):
            return str(resolved.relative_to(root))
    return name


def pytest_collection_finish(session):
    root = Path(str(session.config.rootpath)).resolve()
    site_dirs = {Path(sysconfig.get_path(key)).resolve() for key in ('purelib', 'platlib')}
    seen = set()
    for _name, plugin in session.config.pluginmanager.list_name_plugin():
        if plugin is None:
            continue
        module = plugin if inspect.ismodule(plugin) else inspect.getmodule(
            plugin if inspect.isclass(plugin) else type(plugin))
        name = getattr(module, '__name__', '')
        if name == __name__:
            continue
        seen.add(classify(name, getattr(module, '__file__', None), root, site_dirs))
    with open(os.environ['PLUGINS_OUT'], 'w', encoding='utf-8') as handle:
        json.dump(sorted(seen), handle)
"""


def test_the_plugin_probe_names_installed_modules_and_reports_checkout_modules_by_path(tmp_path):
    # An environment inside the checkout (a worktree's .venv) still installs
    # AnyIO, so it is named as on GitHub; a module that loads only because it sits
    # under the checkout (an editable install, a shadow) is still reported by path.
    (tmp_path / 'plugin_probe.py').write_text(PLUGIN_PROBE)
    spec = importlib.util.spec_from_file_location('plugin_probe', tmp_path / 'plugin_probe.py')
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    root = (tmp_path / 'checkout').resolve()
    site = root / '.venv/lib/python3.14/site-packages'
    outside = (tmp_path / 'elsewhere/lib/python3.14/site-packages').resolve()
    cases = {
        ('anyio.pytest_plugin', site / 'anyio/pytest_plugin.py'): 'anyio.pytest_plugin',
        ('anyio.pytest_plugin', outside / 'anyio/pytest_plugin.py'): 'anyio.pytest_plugin',
        ('anyio.pytest_plugin', root / 'anyio/pytest_plugin.py'): 'anyio/pytest_plugin.py',
        ('extra.plugin', root / 'src/extra/plugin.py'): 'src/extra/plugin.py',
        ('tests.conftest', root / 'tests/conftest.py'): 'tests/conftest.py',
        ('_pytest.terminal', site / '_pytest/terminal.py'): '_pytest',
        ('builtin_plugin', None): 'builtin_plugin',
    }
    for (name, path), expected in cases.items():
        assert probe.classify(name, path and str(path), root, {site, outside}) == expected, (name, path)


# Mutations of the job line: each adds one plugin the GitHub producer does not load.
EXTRA_PLUGINS = {'extra plugin outside the checkout': ('extra_plugin', 'extra_plugin'),
                 'extra installed plugin': ('pytest_cov.plugin', 'pytest_cov.plugin'),
                 'extra plugin inside the checkout': ('scripts.gitlab_lanes', 'scripts/gitlab_lanes.py')}


@pytest.mark.parametrize('variant', ['job', 'autoload left on', 'AnyIO not loaded', *EXTRA_PLUGINS])
def test_the_unit_job_loads_exactly_the_github_producer_plugins(tmp_path, shell, variant):
    assert f"record['plugins'] == {GITHUB_UNIT_PLUGINS!r}" in (ROOT / 'scripts/unit_evidence.py').read_text()
    (tmp_path / 'plugin_probe.py').write_text(PLUGIN_PROBE)
    line = UNIT_LINE.replace('--junitxml=unit-junit.xml', '--collect-only -p no:cacheprovider -p plugin_probe')
    if variant == 'AnyIO not loaded':
        line = line.replace('-p anyio.pytest_plugin ', '')
    if variant in EXTRA_PLUGINS:
        (tmp_path / 'extra_plugin.py').write_text('')
        line = line.replace('-p plugin_probe', f'-p plugin_probe -p {EXTRA_PLUGINS[variant][0]}')
    steps = unit_steps(line)
    if variant == 'autoload left on':
        steps = steps.replace(AUTOLOAD_OFF + '\n', '')
    clean = {k: v for k, v in os.environ.items() if not k.startswith(('PYTEST_', 'CI_NODE_'))}
    out = tmp_path / 'plugins.json'
    proc = shell_run(tmp_path, shell, steps, {
        **clean, 'PATH': f'{python_on_path(tmp_path)}:{os.environ["PATH"]}', 'PYTHONPATH': str(tmp_path),
        'PLUGINS_OUT': str(out), 'CI_NODE_INDEX': '1', 'CI_NODE_TOTAL': str(UNIT_SHARDS)}, ROOT)
    if variant == 'autoload left on':
        # The explicit AnyIO plugin collides with its autoloaded entry point: the job fails, never widens.
        assert proc.returncode != 0 and 'already registered' in proc.stdout + proc.stderr
        assert not out.exists()
        return
    assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-2000:]
    plugins = json.loads(out.read_text())
    assert (plugins == GITHUB_UNIT_PLUGINS) is (variant == 'job'), plugins
    if variant in EXTRA_PLUGINS:
        assert sorted([*GITHUB_UNIT_PLUGINS, EXTRA_PLUGINS[variant][1]]) == plugins


@pytest.mark.parametrize('ambient', [{}, {'PYTEST_ADDOPTS': '-k nothing'}, {'PYTEST_PLUGINS': 'other.plugin'},
                                     {'PYTEST_DISABLE_PLUGIN_AUTOLOAD': ''}])
def test_the_unit_job_refuses_ambient_pytest_options_and_keeps_autoload_off(tmp_path, shell, ambient):
    # A project or pipeline variable outranks the YAML: the script itself refuses and exports.
    proc, log = run_job(tmp_path, 'test', start='rm -f unit-junit.xml', shell=shell, JUNIT_BODY=JUNIT['clean'],
                        CI_NODE_INDEX='1', CI_NODE_TOTAL=str(UNIT_SHARDS), **ambient)
    refused = any(ambient.get(k) for k in ('PYTEST_ADDOPTS', 'PYTEST_PLUGINS'))
    assert (proc.returncode == 0) is not refused, proc.stdout + proc.stderr
    assert ('pytest ' in log) is not refused
    if refused:
        assert 'PYTEST_ADDOPTS or PYTEST_PLUGINS is set' in proc.stderr
        assert all(v not in proc.stderr for v in ambient.values())
    else:
        assert 'pytest-env autoload=1' in log.splitlines()


# ---- release pipelines from immutable tags and approved-registry images --------

@pytest.mark.parametrize('env, passes', [
    ({}, True),                                                   # branch / MR pipeline
    ({'CI_COMMIT_TAG': 'v1.2.3', 'CI_COMMIT_REF_PROTECTED': 'true'}, True),
    ({'CI_COMMIT_TAG': 'v1.2.3', 'CI_COMMIT_REF_PROTECTED': 'false'}, False),
    ({'CI_COMMIT_TAG': 'v1.2.3'}, False),                         # protection unknown
])
def test_hygiene_refuses_a_tag_pipeline_unless_the_tag_is_protected(tmp_path, shell, env, passes):
    base = {k: v for k, v in os.environ.items() if not k.startswith('CI_')}
    proc = shell_run(tmp_path, shell, tag_guard(GITLAB), {**base, **env}, tmp_path)
    assert (proc.returncode == 0) is passes, proc.stderr
    if not passes:
        assert 'v1.2.3' in proc.stderr and 'protected' in proc.stderr


def test_job_and_service_images_come_only_from_the_operator_set_registry():
    references = image_references(GITLAB)
    assert references['default image'] == '$CI_PYTHON_IMAGE'
    assert references['CI_PYTHON_IMAGE'].startswith(KIT_REPOSITORY + '@sha256:')
    services = {k: v for k, v in references.items() if 'service' in k}
    assert set(services) == {'sim service 0', 'gate-l1 service 0', 'load service 0', 'agent-probes service 0',
                             'agent-probes service 1'}
    openobserve = services.pop('agent-probes service 1')
    assert re.fullmatch(r'\$\{CI_APPROVED_REGISTRY\}/openobserve/openobserve@sha256:[0-9a-f]{64}', openobserve)
    assert openobserve.rsplit('@', 1)[1] in (ROOT / 'images.txt').read_text()
    for ref in services.values():
        assert ref.startswith('${CI_APPROVED_REGISTRY}/qdrant/qdrant@sha256:')
    text = (ROOT / '.gitlab-ci.yml').read_text()
    code = '\n'.join(l for l in text.splitlines() if not l.lstrip().startswith('#'))
    assert 'CI_REGISTRY' not in code
    # The registry is an operator variable: no host, URL or credential in the file.
    assert not re.search(r'https?://(?!qdrant:6333|openobserve:5080)|\.(internal|local|corp)\b|glpat-', text)


def test_every_job_service_is_the_images_txt_pin_in_digest_form():
    # The image-role contract (docs/deploy.md): a job service is the images.txt manifest digest of
    # its image, which the site mirrors registry to registry into the CI path. The load procedure
    # pushes one platform image per tag and never that digest, so a tag names the runtime image
    # and is refused as a service reference.
    images = (ROOT / 'images.txt').read_text()
    expected = {}
    # A second reading of images.txt, by its lines, independent of image_pins.
    for repository, tag in (('qdrant/qdrant', 'v1.19.2-unprivileged'), ('openobserve/openobserve', 'v1.1.2')):
        (digest,) = re.findall(rf'(?m)^docker\.io/{re.escape(repository)}:{re.escape(tag)}\s+(sha256:[0-9a-f]{{64}})$',
                               images)
        expected[repository] = '${CI_APPROVED_REGISTRY}/' + repository + '@' + digest
        assert service_reference(repository) == expected[repository]
    named = {label: ref for label, ref in image_references(GITLAB).items() if 'service' in label}
    assert named == {**{f'{job} service 0': expected['qdrant/qdrant'] for job in SERVICE_JOBS},
                     'agent-probes service 1': expected['openobserve/openobserve']}
    assert service_violations(GITLAB) == []
    # images.txt owns the digest: when a pin moves, every reference to the old one is refused.
    stale = 'sha256:' + 'f' * 64
    moved = image_pins(images.replace(IMAGE_PINS['openobserve/openobserve'], stale))
    assert [v.split(':')[0] for v in service_violations(GITLAB, moved)] == ['agent-probes']
    moved = image_pins(images.replace(IMAGE_PINS['qdrant/qdrant'], stale))
    assert sorted(v.split(':')[0] for v in service_violations(GITLAB, moved)) == sorted(SERVICE_JOBS)
    # The load procedure pushes both images by tag, one platform image each, never by a digest.
    load = (ROOT / 'scripts/airgap/load.sh').read_text()
    assert 'is not a single-image manifest' in load
    for repository in expected:
        assert re.search(rf'(?m)^\s*load \S+ "\$INTERNAL_REGISTRY/{re.escape(repository)}:[\w.-]+" \w+$', load)
        assert f'{repository}@' not in load
    # The owner document names both images in that form, their readers and the mirror step.
    deploy = (ROOT / 'docs/deploy.md').read_text()
    row = next(line for line in deploy.splitlines() if line.startswith('| CI job services |'))
    for repository in expected:
        assert f'`{repository}@sha256:<images.txt digest>`' in row
    for job in SERVICE_JOBS:
        assert f'`{job}`' in row, job
    assert 'so a tag is never enough' in row and 'registry-to-registry copy that preserves the digest' in row
    step = ' '.join(deploy[deploy.index(row) + len(row):].split('\n\n')[1].split())
    assert 'The load procedure does not put these digests in the registry; the CI services come from the mirror ' \
           'step.' in step
    for phrase in ('For each of the two images', '`skopeo inspect` against the `images.txt` digest',
                   'CI pull-only robot', '`allowed_services`'):
        assert phrase in step, phrase
    # It links the release-import step that says when the mirror step is due, and that step is there.
    assert '[ADR-0009 §4](adr/0009-gap-fork.md#4-release-import-procedure), step 1 ("Job services")' in step
    procedure = (ROOT / 'docs/adr/0009-gap-fork.md').read_text().split('\n## 4. Release import procedure\n')[1]
    job_services = ' '.join(procedure.split('\n## ')[0].split('**Job services.**')[1].split('\n2. ')[0].split())
    assert job_services.startswith('When the release adds or changes a job service image')
    assert '[deploy](../deploy.md#quay-image-roles)' in job_services and '<a id="quay-image-roles"></a>' in deploy
    assert job_services.endswith('do not push the import branch until the `skopeo inspect` proof of that step passes.')


def test_documented_quay_roles_match_the_image_paths_load_sh_pushes():
    load = (ROOT / 'scripts/airgap/load.sh').read_text()
    paths = set(re.findall(r'\$INTERNAL_REGISTRY/([\w./-]+)(?::|\b)', load))
    assert {'qdrant/qdrant', 'openobserve/openobserve', 'qdrant-pdf-rag-ingest',
            'qdrant-pdf-rag-agent'} <= paths
    assert 'openshift4/ose-oauth-proxy' not in paths  # the console sidecar is retired (ADR-0018)
    deploy = (ROOT / 'docs/deploy.md').read_text()
    example = (ROOT / 'airgap.env.example').read_text()
    for path in sorted(paths):
        assert f'`{path}' in deploy, path
    assert 'CI_APPROVED_REGISTRY' in deploy and 'CI_APPROVED_REGISTRY' in example
    assert 'INTERNAL_REGISTRY' in deploy


# ---- the dev kit job image (ADR-0009 section 8) ------------------

def test_the_default_job_image_is_exactly_the_kit_pin():
    pin = KIT_PIN.read_text()
    digest = re.search(r'(?m)^digest: (sha256:\S+)$', pin).group(1)
    assert re.fullmatch(r'sha256:[0-9a-f]{64}', digest), (
        'scripts/tools/devkit-pin.txt and the .gitlab-ci.yml default must name the same published kit digest; '
        'record both in the pin PR')
    assert GITLAB['variables']['CI_PYTHON_IMAGE'] == f'$CI_APPROVED_REGISTRY/qdrant-pdf-rag-devkit@{digest}'
    assert kit_image_problem(GITLAB, pin) is None
    # A pin bump without the default, and a default bump without the pin, both fail;
    # so does a pin that records no pushed digest.
    assert kit_image_problem(GITLAB, pin.replace(digest, 'sha256:' + 'f' * 64))
    assert kit_image_problem(GITLAB, pin.replace(digest, 'sha256:PENDING'))
    other = mutated(lambda d: d['variables'].update(CI_PYTHON_IMAGE=f'{KIT_REPOSITORY}@sha256:{"e" * 64}'))
    assert kit_image_problem(other, pin)
    # The repository is the documented Quay role path that scripts/devkit/install.sh writes.
    assert '| `qdrant-pdf-rag-devkit:<kit key>` |' in (ROOT / 'docs/deploy.md').read_text()


def py_base_script(tmp_path, kit_present):
    """.py-base's kit step, with the image's lock directory relocated under tmp_path."""
    locks = tmp_path / 'opt/devkit/locks'
    if kit_present:
        locks.mkdir(parents=True)
    step = next(s for s in lines(GITLAB['.py-base'], 'before_script') if KIT_PYTHON in s)
    return step.replace('/opt/devkit/locks', str(locks))


@pytest.mark.parametrize('kit_present, prepare_status, passes', [
    (True, 0, True), (True, 2, False), (False, 0, False)])
def test_python_jobs_run_only_on_the_kit_environment(tmp_path, shell, kit_present, prepare_status, passes):
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    (bin_dir / 'python3').write_text('#!/bin/sh\nprintf \'%s\\n\' "$*" >> "$STUB_LOG"\nexit "$PREPARE_STATUS"\n')
    (bin_dir / 'python3').chmod(0o755)
    log = tmp_path / 'log'
    log.write_text('')
    env = {**{k: v for k, v in os.environ.items() if not k.startswith(('CI_', 'PIP_'))},
           'PATH': f'{bin_dir}:{os.environ["PATH"]}', 'STUB_LOG': str(log), 'CI_PROJECT_DIR': str(tmp_path),
           'PREPARE_STATUS': str(prepare_status)}
    proc = shell_run(tmp_path, shell, py_base_script(tmp_path, kit_present), env, tmp_path)
    assert (proc.returncode == 0) is passes, proc.stderr
    if kit_present:
        assert log.read_text() == f'scripts/prepare_python.py --kit --venv {tmp_path}/.venv\n'
    else:
        assert log.read_text() == ''
        assert 'not the dev kit image' in proc.stderr and 'CI_PYTHON_IMAGE unset' in proc.stderr


@pytest.mark.parametrize('value, passes', [(None, True), ('', True), ('/runner/helm archive.tgz', False)])
def test_hygiene_refuses_the_retired_helm_archive_variable(tmp_path, shell, value, passes):
    step = next(s for s in lines(GITLAB['hygiene']) if 'CI_HELM_ARCHIVE' in s)
    env = {k: v for k, v in os.environ.items() if not k.startswith('CI_')}
    if value is not None:
        env['CI_HELM_ARCHIVE'] = value
    proc = shell_run(tmp_path, shell, step, env, tmp_path)
    assert (proc.returncode == 0) is passes, proc.stderr
    if not passes:
        assert 'CI_HELM_ARCHIVE is retired' in proc.stderr and 'link-tools.sh' in proc.stderr
        assert value not in proc.stderr
