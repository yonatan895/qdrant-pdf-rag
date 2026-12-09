"""The real HTTP acceptance checker rejects false success on every wire shape."""
import importlib.util
import json
from pathlib import Path

import httpx2
import pytest

SPEC = importlib.util.spec_from_file_location('ci_application_contracts',
    Path(__file__).resolve().parents[1] / 'scripts/ci/application_contracts.py')
assert SPEC and SPEC.loader
contracts = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(contracts)


def stream(*, openai, failure=False):
    final = {'finish_reason': 'stop', 'citations': ['original synthetic, p. 1'],
             'citations_inferred': False}
    error = {'code': 'upstream_error', 'message': 'stream failed'}
    if openai:
        chunks = [{'choices': [{'delta': {'content': 'synthetic answer'}, 'finish_reason': None}]},
                  {'error': error} if failure else {'choices': [{'delta': {}, **final}]}]
        return ''.join(f'data: {json.dumps(c)}\n\n' for c in chunks) + 'data: [DONE]\n\n'
    return ('event: token\ndata: {"delta":"synthetic answer"}\n\n' +
            ('event: error\ndata: ' + json.dumps(error) if failure else
             'event: final\ndata: ' + json.dumps(final)) + '\n\n')


def test_stream_success_and_reported_failure():
    for openai in (False, True):
        for failure in (False, True):
            text = stream(openai=openai, failure=failure)
            contracts.check_stream(text, openai=openai, failure=failure)
            with pytest.raises(AssertionError):
                contracts.check_stream(text, openai=openai, failure=not failure)


@pytest.mark.parametrize('openai,fault', [
    *[(False, fault) for fault in ('empty', 'incomplete-frame', 'missing-terminal',
                                    'invalid-json', 'length-finish', 'no-cites',
                                    'inferred-cites', 'duplicate-terminal', 'late-token')],
    (True, 'missing-terminal'), (True, 'no-cites'), (True, 'late-token')])
def test_bad_stream_never_counts_as_success(openai, fault):
    text = stream(openai=openai)
    if fault == 'empty':
        text = ''
    elif fault == 'incomplete-frame':
        text = text.rstrip()
    elif fault == 'missing-terminal':
        text = text.split('\n\n')[0] + '\n\n'
    elif fault == 'invalid-json':
        text = text.replace('"stop"', 'bad-json')
    elif fault == 'length-finish':
        text = text.replace('"stop"', '"length"')
    elif fault == 'no-cites':
        text = text.replace('["original synthetic, p. 1"]', '[]')
    elif fault == 'inferred-cites':
        text = text.replace('false', 'true')
    elif fault == 'duplicate-terminal':
        text += text
    elif fault == 'late-token':
        token = text.split('\n\n')[0] + '\n\n'
        text = text.replace('data: [DONE]', token + 'data: [DONE]') if openai else text + token
    with pytest.raises((AssertionError, ValueError, KeyError, TypeError)):
        contracts.check_stream(text, openai=openai, failure=False)


def progress(step=1, kind='search', state='started'):
    return 'data: ' + json.dumps({'choices': [], 'progress': {'step': step, 'kind': kind, 'state': state}}) + '\n\n'


@pytest.mark.parametrize('failure', [False, True])
def test_comment_lines_and_progress_frames_leave_a_chat_stream_what_it_was(failure):
    text = (': keepalive\n\n' + progress() + ': keepalive\n\n' + progress(state='done')
            + progress(2, 'answering') + stream(openai=True, failure=failure))
    contracts.check_stream(text, openai=True, failure=failure)
    with pytest.raises(AssertionError):
        contracts.check_stream(text, openai=True, failure=not failure)


@pytest.mark.parametrize('frame', [
    'data: {"choices": []}\n\n', progress(0), progress(kind='other'), progress(state='failed'),
    'data: {"choices": [], "progress": "search"}\n\n'])
def test_frame_without_a_choice_outside_the_progress_vocabulary_fails_the_stream(frame):
    with pytest.raises((AssertionError, LookupError)):
        contracts.check_stream(frame + stream(openai=True), openai=True, failure=False)


def test_progress_frame_after_the_final_chunk_fails_the_stream():
    text = stream(openai=True).replace('data: [DONE]', progress().strip() + '\n\ndata: [DONE]')
    with pytest.raises((AssertionError, LookupError)):
        contracts.check_stream(text, openai=True, failure=False)


@pytest.mark.parametrize('failure', [False, True])
@pytest.mark.parametrize('code,named', [('deadline_exceeded', ' error deadline_exceeded'),
                                        ('Bearer sk-not-a-code', '')])
def test_chat_stream_failed_by_another_code_is_neither_outcome_and_names_only_a_code(failure, code, named):
    """A chat turn that fails after its headers for another reason than the answer call (here the
    deadline, after progress frames) is not a success and not the expected model failure."""
    error = {'error': {'code': code, 'message': 'request deadline exceeded'},
             'verification_state': 'generation_incomplete'}
    text = progress() + 'data: ' + json.dumps(error) + '\n\ndata: [DONE]\n\n'
    contracts.step('/v1/chat stream')
    with pytest.raises(AssertionError):
        contracts.check_stream(text, openai=True, failure=failure)
    assert contracts.STEP[0] == '/v1/chat stream' + named


class AppClient:
    """The agent API with the console unmounted: every /ui path answers the 404 envelope."""

    def __init__(self, *, failure=False, false_success=False):
        self.failure, self.false_success = failure, false_success
        self.calls = []
        self.gets = []

    def get(self, path):
        self.gets.append(path)
        if path.startswith('/ui'):
            return httpx2.Response(404, json={'code': 'not_found', 'message': 'not found'})
        return httpx2.Response(200, json={'status': 'ok'})

    def post(self, path, *, json):
        self.calls.append((path, dict(json)))  # the checker reuses a body for its stream request
        failure = self.failure and not self.false_success
        if path.startswith('/ui'):
            return httpx2.Response(404, json={'code': 'not_found', 'message': 'not found'})
        if json.get('stream'):
            return httpx2.Response(200, text=stream(openai=path.startswith('/v1/chat'), failure=failure),
                                   headers={'content-type': 'text/event-stream'})
        if failure:
            return httpx2.Response(502, json={'code': 'upstream_error', 'message': 'answer failed'})
        return httpx2.Response(200, json={'answer': 'synthetic answer', 'citations': ['synthetic, p. 1'],
            'citations_inferred': False, 'choices': [{'finish_reason': 'stop',
                'message': {'content': 'synthetic answer'}}]})


@pytest.mark.parametrize('failure,streams_only', [(False, False), (True, False), (False, True)])
def test_checker_reaches_all_http_paths(failure, streams_only):
    client = AppClient(failure=failure)
    contracts.run(client, failure=failure, streams_only=streams_only)
    assert {path for path, _ in client.calls} == {'/v1/answer', '/v1/chat', '/v1/chat/completions'}
    assert client.gets == ([] if failure else ['/healthz'])
    assert sum(bool(body.get('stream')) for _, body in client.calls) == 3
    if not failure and not streams_only:
        assert sum(len(body.get('messages', [])) == 3 for _, body in client.calls) == 2


def test_expected_failure_rejects_false_success():
    with pytest.raises(AssertionError):
        contracts.run(AppClient(failure=True, false_success=True), failure=True, streams_only=False)


def test_failed_readiness_names_its_step_and_components_without_echoing_text():
    class Degraded(AppClient):
        def get(self, path):
            return httpx2.Response(503, json={'status': 'degraded', 'qdrant': True, 'embed': True,
                                              'representation': 'unknown', 'rerank': None,
                                              'detail': 'private sentinel text'})

    with pytest.raises(AssertionError):
        contracts.run(Degraded(), failure=False, streams_only=False)
    assert contracts.STEP[0] == ('healthz {"embed": true, "http": 503, "qdrant": true, '
                                 '"representation": "unknown", "rerank": null, "status": "degraded"}')
    assert contracts.readiness({'status': 'Free text with spaces', 'qdrant': 'Yes!'}) == {}
