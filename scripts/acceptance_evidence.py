"""Read native CI receipts as bounded data for the approved-base acceptance policy.

Callers supply API records fetched by numeric ID, the current candidate, and
approved producer definitions. No artifact is imported, extracted or executed.
This normalizer does not publish checks or establish human review approval.
"""
from __future__ import annotations

import copy
import hashlib
import io
import json
import re
import stat
import xml.etree.ElementTree as ET
import zipfile
import zlib
from dataclasses import dataclass
from typing import Any

from scripts.ci_evidence import junit_bytes
from scripts.unit_evidence import validate as validate_unit_coverage

LIMIT = 16 * 1024 * 1024
# Caps decompressed members and their parsed JSON; downloads and archives stay under LIMIT.
# Unit evidence lists every test id per shard and grows with the suite (~18.7 MiB/shard at ~10.6k tests).
MEMBER_LIMIT = 64 * 1024 * 1024


@dataclass(frozen=True)
class NativeProducer:
    workflow: str
    job: str
    job_key: str
    lane: str
    artifact: str
    kind: str
    tests: bool = False
    structured: bool = False
    receipt_lane: str | None = None


# Native job names; they do not replace review_tooling's required-lane policy.
PRODUCERS = (
    NativeProducer('agent-context.yml', 'check-context', 'check-context', 'context_check', 'context', 'execution', True),
    NativeProducer('ci.yml', 'lint', 'lint', 'lint_and_types', 'lint', 'execution'),
    NativeProducer('ci.yml', 'unit (1/2)', 'unit', 'unit_tests', 'unit-1', 'execution', True),
    NativeProducer('ci.yml', 'unit (2/2)', 'unit', 'unit_tests', 'unit-2', 'execution', True),
    NativeProducer('ci.yml', 'sim', 'sim', 'simulation', 'sim', 'execution', True),
    NativeProducer('agent-probes.yml', 'agent-probes', 'agent-probes', 'agent_probes', 'agent-probes', 'execution', True),
    NativeProducer('ci.yml', 'gate-l1', 'gate-l1', 'gate_l1', 'gate-l1', 'execution', structured=True),
    NativeProducer('ci.yml', 'gate-l1', 'gate-l1', 'eval_retrieval', 'gate-l1',
                   'execution', structured=True, receipt_lane='gate_l1'),
    NativeProducer('ci.yml', 'hazards', 'hazards', 'hazards', 'hazards', 'execution', structured=True),
    NativeProducer('load.yml', 'load', 'load', 'load', 'load', 'execution', True),
    NativeProducer('ha.yml', 'ha', 'ha', 'ha', 'ha', 'execution', True),
    NativeProducer('e2e.yml', 'build', 'build', 'packaging', 'build', 'identity'),
    NativeProducer('e2e.yml', 'airgap-dryrun', 'airgap-dryrun', 'packaging', 'airgap-dryrun', 'identity'),
)


def require(condition: bool) -> None:
    if not condition:
        raise ValueError('native evidence identity or execution does not satisfy policy')


# GitHub serves at most 1,000 results for a filtered list; a later page reports total_count 0.
API_WINDOW = 1000
WINDOW_REPORT = 'list exceeds the GitHub 1000-result API window; evidence is incomplete'


class ListWindowExceeded(ValueError):
    """A list GitHub cannot serve completely; never a policy or identity verdict."""

    def __init__(self) -> None:
        super().__init__(WINDOW_REPORT)


def unit_producers(source: bytes, digest: str) -> tuple[NativeProducer, ...]:
    """Select only a supported layout from independently approved workflow bytes."""
    require(hashlib.sha256(source).hexdigest() == digest)
    text = source.decode('utf-8')
    names = re.findall(r'^    name: unit \(\$\{\{ matrix\.shard \}\}/([248])\)$', text, re.MULTILINE)
    matrices = re.findall(r'^        shard: \[([^\n]+)\]$', text, re.MULTILINE)
    require(len(names) == len(matrices) == 1)
    shards = int(names[0])
    require(matrices[0] == ', '.join(str(shard) for shard in range(1, shards + 1)))
    return tuple(NativeProducer('ci.yml', f'unit ({shard}/{shards})', 'unit', 'unit_tests',
                                f'unit-{shard}', 'execution', True)
                 for shard in range(1, shards + 1))


def object_json(raw: bytes) -> dict[str, Any]:
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('duplicate JSON key')
            result[key] = value
        return result
    require(len(raw) <= MEMBER_LIMIT)
    value = json.loads(raw, object_pairs_hook=unique)
    require(isinstance(value, dict))
    return value


def _witness_base_name(name: Any) -> Any:
    """Strip pytest's trailing ``[params]`` so a parametrized witness still matches."""
    if isinstance(name, str) and name.endswith(']') and '[' in name:
        return name.split('[', 1)[0]
    return name


# Tests a lane's report must hold by name, whatever its counts say: JUnit classname, then base names.
# One owner for both CIs: acceptance below and the offline GitLab gate (scripts/check_junit_clean.py).
LANE_WITNESSES: dict[str, tuple[str, tuple[str, ...]]] = {
    'agent_probes': ('tests.live_agent_probes', (
        'test_live_agent_contract_and_fresh_trace',
        'test_live_agent_fixed_overlong_envelope',
        'test_live_agent_stream_final_matches_buffered',
        # A live answer made only of citations is refused.
        'test_live_citation_only_generation_is_not_accepted',
        'test_live_agent_disconnect_closes_upstream_then_next_request',
    )),
}


def require_witnesses(lane: str, junit: bytes) -> None:
    """Refuse a JUnit report that lacks, or repeats, a named witness of `lane`.

    Counts cannot stand in for named witnesses. Group by base name; several records
    for one witness pass only as distinct parametrized cases, never exact duplicates."""
    classname, names = LANE_WITNESSES[lane]
    groups: dict[tuple[Any, Any], list[Any]] = {}
    for case in ET.fromstring(junit).iter('testcase'):
        key = (case.get('classname'), _witness_base_name(case.get('name')))
        groups.setdefault(key, []).append(case.get('name'))
    for name in names:
        members = groups.get((classname, name), [])
        require(bool(members))
        require(len(set(members)) == len(members))
        require(len(members) == 1 or all(member != name for member in members))


# zipfile caps inflated output per read only for deflate; other methods inflate a whole chunk at once.
_BOUNDED_METHODS = frozenset({zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED})
_READ_CHUNK = 1024 * 1024


def _bounded_member(archive: zipfile.ZipFile, item: zipfile.ZipInfo) -> bytes:
    """Inflate one member in chunks; refuse as soon as it passes min(declared size, MEMBER_LIMIT).

    zipfile silently truncates a stream at the declared size and checks the CRC there, so the reader
    opens the member with one read of headroom past the bound (a read returns at most
    max(request, zipfile's minimum read) <= _READ_CHUNK bytes) and refuses the overrun itself.
    """
    require(item.compress_type in _BOUNDED_METHODS)
    bound = min(item.file_size, MEMBER_LIMIT)
    probe = copy.copy(item)
    probe.file_size = bound + 1 + _READ_CHUNK
    parts, size = [], 0
    with archive.open(probe) as stream:
        while chunk := stream.read(min(_READ_CHUNK, bound + 1 - size)):
            size += len(chunk)
            require(size <= bound)
            parts.append(chunk)
    require(size == item.file_size)
    return b''.join(parts)


def artifact_members(raw: bytes, digest: str) -> dict[str, bytes]:
    require(len(raw) <= LIMIT and digest == 'sha256:' + hashlib.sha256(raw).hexdigest())
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            entries = archive.infolist()
            require(1 <= len(entries) <= 3)
            require(sum(item.file_size for item in entries) <= MEMBER_LIMIT)
            result = {}
            for item in entries:
                require(item.filename in {'evidence.json', 'tests.xml', 'results.json'})
                require(item.filename not in result and not item.is_dir())
                require(not stat.S_ISLNK(item.external_attr >> 16))
                require(not item.flag_bits & 1)
                result[item.filename] = _bounded_member(archive, item)
            require('evidence.json' in result)
            return result
    except (ValueError, zipfile.BadZipFile, zlib.error, EOFError, OSError, NotImplementedError):
        # A malformed archive is the fixed policy refusal, never zipfile, zlib or codec text.
        raise ValueError('native evidence identity or execution does not satisfy policy') from None


def validate_hazard_report(report: dict[str, Any], execution: str, policy: dict[str, Any] | None) -> None:
    """Require every approved challenge and its intended behavioral kill."""
    require(isinstance(policy, dict))
    assert policy is not None
    catalogue_bytes = policy['catalogue']
    approved_bytes = policy.get('approved_catalogue', catalogue_bytes)
    if approved_bytes != catalogue_bytes:
        # The caller's decision validation establishes trust; recheck the structural boundary
        # before consuming candidate data.
        from scripts.verifier_approval import allowed_anchor_change

        allowed_anchor_change(approved_bytes, catalogue_bytes)
    catalogue = object_json(approved_bytes)
    require(catalogue['schema_version'] == 1)
    hazards = catalogue['hazards']
    require(isinstance(hazards, list) and bool(hazards))
    expected = {hazard['id']: hazard for hazard in hazards}
    require(len(expected) == len(hazards))
    anchors = {hazard['id']: hazard for hazard in object_json(catalogue_bytes)['hazards']}
    require(type(report.get('schema_version')) is int and report['schema_version'] == 1)
    require(report.get('candidate_sha') == execution)
    require(report.get('catalogue_sha256') == hashlib.sha256(catalogue_bytes).hexdigest())
    require(report.get('runner_sha256') == policy['runner_sha256'])
    require(report.get('complete_catalogue') is True and report.get('passed') is True)
    results = report['results']
    require(isinstance(results, list) and len(results) == len(expected))
    seen = set()
    for result in results:
        require(isinstance(result, dict) and isinstance(result.get('id'), str))
        identity = result['id']
        require(identity in expected and identity not in seen)
        seen.add(identity)
        hazard = expected[identity]
        require(all(result.get(key) == hazard[source] for key, source in (
            ('contract', 'contract'), ('target', 'target'), ('expected_test', 'test'),
            ('expected_assertion', 'assertion'))))
        replacement = result.get('replacement')
        expected_replacement = {key: anchors[identity][key] for key in ('before', 'after')}
        expected_replacement.update({key: hazard[key] for key in ('occurrences', 'target_role')})
        require(isinstance(replacement, dict) and replacement == expected_replacement)
        require(all(type(replacement[key]) is type(value) for key, value in expected_replacement.items()))
        baseline, mutation = result.get('baseline'), result.get('mutation')
        require(isinstance(baseline, dict) and isinstance(mutation, dict))
        require(baseline.get('status') == 'baseline_pass' and type(baseline.get('exit_code')) is int
                and baseline['exit_code'] == 0)
        require(mutation.get('status') == 'killed_by_behavior' and type(mutation.get('exit_code')) is int
                and mutation['exit_code'] == 1 and mutation.get('cause') == hazard['assertion'])


def require_same_merge(candidate: dict[str, Any], current: dict[str, Any], other: dict[str, Any]) -> None:
    """Accept another test-merge commit only as the current one's content twin.

    GitHub regenerates test merges with new SHAs; compare independently fetched trees, never supplied ones.
    """
    require(current['sha'] == candidate['execution_sha'])
    parents = [candidate['base_sha'], candidate['head_sha']]
    require([parent['sha'] for parent in other['parents']] == parents)
    require([parent['sha'] for parent in current['parents']] == parents)
    tree = other['commit']['tree']['sha']
    require(isinstance(tree, str) and re.fullmatch('[a-f0-9]{40}', tree) is not None)
    require(tree == current['commit']['tree']['sha'])


def normalize_native(
    *, candidate: dict[str, Any], producer: NativeProducer,
    run: dict[str, Any], job: dict[str, Any], artifact: dict[str, Any],
    execution_commit: dict[str, Any], candidate_commit: dict[str, Any], archive: bytes,
    policy_digest: str, producer_digest: str, workflow_digest: str, workflow_source: bytes,
    hazard_policy: dict[str, Any] | None = None,
    unit_policy: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Reject stale/misattributed receipts before returning a native lane result.

    `run` is the attempt that executed `job` (a failed-jobs rerun may carry an earlier one forward).
    Selection, pagination, actor authorization and the pre-publication currentness recheck stay the caller's.
    """
    require(hashlib.sha256(workflow_source).hexdigest() == workflow_digest)
    require(run['event'] == 'pull_request')
    require(run['path'] == '.github/workflows/' + producer.workflow)
    require(run['repository']['id'] == candidate['repository_id'])
    require(run['repository']['full_name'] == candidate['repository'])
    require(run['head_sha'] == candidate['head_sha'])
    require(run['head_repository']['id'] == candidate['head_repository_id'])
    require(run['status'] == 'completed')
    require(job['run_id'] == run['id'] and job['run_attempt'] == run['run_attempt'])
    require(job['head_sha'] == candidate['head_sha'] and job['name'] == producer.job)
    require(job['status'] == 'completed' and job['conclusion'] == 'success')
    require(type(job['id']) is int and job['id'] > 0)
    require(artifact['expired'] is False)
    require(artifact['name'] == f"evidence-{producer.artifact}-attempt-{run['run_attempt']}")
    binding = artifact['workflow_run']
    require(binding['id'] == run['id'] and binding['repository_id'] == candidate['repository_id'])
    require(binding['head_sha'] == candidate['head_sha'])
    require(binding['head_repository_id'] == run['head_repository']['id'])
    files = artifact_members(archive, artifact['digest'])
    report = object_json(files['evidence.json'])
    expected = {
        'schema_version': 1, 'repository': candidate['repository'],
        'repository_id': candidate['repository_id'], 'pull_request': candidate['number'],
        'head_sha': candidate['head_sha'], 'base_sha': candidate['base_sha'],
        'event': 'pull_request', 'run_id': run['id'], 'run_attempt': run['run_attempt'],
        'job_key': producer.job_key, 'job_name': producer.job,
        'lane': producer.receipt_lane or producer.lane,
        'actor_id': run['actor']['id'], 'triggering_actor': run['triggering_actor']['login'],
        'workflow_ref': f"{candidate['repository']}/.github/workflows/{producer.workflow}@refs/pull/{candidate['number']}/merge",
        'policy_sha256': policy_digest, 'producer_sha256': producer_digest,
        'evidence_kind': producer.kind,
    }
    require(all(type(report.get(key)) is type(value) and report.get(key) == value
                for key, value in expected.items()))
    require(report['passed'] is True and type(report['exit_code']) is int and report['exit_code'] == 0)
    # API head_sha is the PR head, the checkout SHA the merge; the commit API, not the receipt, gives parents.
    require(report['execution_sha'] == execution_commit['sha'])
    require_same_merge(candidate, candidate_commit, execution_commit)
    parents = [candidate['base_sha'], candidate['head_sha']]
    require(report['execution_parents'] == parents)
    require(report['workflow_sha'] == execution_commit['sha'])
    counts = report['tests']
    if producer.tests:
        require(isinstance(counts, dict))
        require(type(counts.get('executed')) is int and counts['executed'] > 0)
        require(all(type(counts.get(key)) is int and counts[key] == 0
                    for key in ('failed', 'errors', 'skipped')))
        if producer.lane == 'context_check':
            # The unittest producer emits no JUnit: its approved code is the authority.
            require('tests.xml' not in files)
        else:
            require(junit_bytes(files['tests.xml']) == counts)
            if producer.lane in LANE_WITNESSES:
                require_witnesses(producer.lane, files['tests.xml'])
    else:
        require(counts is None and 'tests.xml' not in files)
    unit_coverage = None
    if producer.lane == 'unit_tests':
        if unit_policy is None:
            raise ValueError("native unit selection policy is required")
        layout = re.fullmatch(r'unit \(([1-8])/([248])\)', producer.job)
        require(layout is not None)
        assert layout is not None
        shard, shards = map(int, layout.groups())
        unit_coverage = validate_unit_coverage(report['unit_coverage'], shard, files['tests.xml'],
                                              unit_policy, shards=shards)
    if producer.structured:
        require(report['result_sha256'] == hashlib.sha256(files['results.json']).hexdigest())
        structured = object_json(files['results.json'])
        if producer.lane == 'hazards':
            validate_hazard_report(structured, execution_commit['sha'], hazard_policy)
    else:
        require('results.json' not in files)
        structured = None
    return {'lane': producer.lane, 'status': 'success', 'run_id': run['id'],
            'run_attempt': run['run_attempt'], 'job_id': job['id'],
            'artifact_id': artifact['id'], 'artifact_digest': artifact['digest'],
            'execution_sha': execution_commit['sha'], 'tests': counts, 'results': structured,
            'unit_coverage': unit_coverage}


def _past_window(total: int | None, rows: list[dict[str, Any]]) -> bool:
    """Only an already failing total check at the window edge is named as the window."""
    return total is not None and total >= API_WINDOW and len(rows) == API_WINDOW


def paginate(get, endpoint: str, key: str | None = None, *, identity_key: str = "id") -> list[dict[str, Any]]:
    """Read every native page; truncation, duplicate IDs and changing totals fail."""
    rows: list[dict[str, Any]] = []
    require(identity_key in {"id", "filename"})
    ids: set[int | str] = set()
    total = None
    for page in range(1, 101):
        separator = '&' if '?' in endpoint else '?'
        response = get(f'{endpoint}{separator}per_page=100&page={page}')
        batch = response[key] if key else response
        require(isinstance(batch, list) and len(batch) <= 100)
        if key and 'total_count' in response:
            count = response['total_count']
            require(type(count) is int and count >= 0)
            if total is None:
                total = count
            if count != total and _past_window(total, rows):
                raise ListWindowExceeded()
            require(count == total)
        for row in batch:
            require(isinstance(row, dict))
            identity = row.get(identity_key)
            require(type(identity) is (int if identity_key == 'id' else str))
            require(identity not in ids)
            ids.add(identity)
            rows.append(row)
        if len(batch) < 100:
            if total is not None and len(rows) != total and _past_window(total, rows):
                raise ListWindowExceeded()
            require(total is None or len(rows) == total)
            return rows
    raise ValueError('native API pagination limit reached; evidence is incomplete')
