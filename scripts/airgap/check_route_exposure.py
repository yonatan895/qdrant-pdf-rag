#!/usr/bin/env python3
"""Fail-closed Route exposure checks: no Route reaches the agent (ADR-0018), and Open WebUI
only through its own Route (ADR-0007 R3).

[--openwebui=enabled|disabled[:CA_FILE:HOST]] inventory NS SVC... | verify-openwebui NS CA_FILE
HOST. stdin is kubectl JSON that may hold TLS keys: only fixed fields are read, only validated
names echoed; empty is a refusal."""
import json
import re
import sys
from pathlib import Path

# Run as a file (python3 -I): the sibling, searched after the standard library.
sys.path.append(str(Path(__file__).resolve().parent))
from check_app_ownership import check as check_ownership

OWNED = 'rag-agent'
OWNED_OPENWEBUI = 'rag-openwebui'
ROUTE_API = 'route.openshift.io/v1'
NAME = re.compile(r'^[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?$')


def _fail(message):
    raise ValueError(message)


def _label(name):
    return name if isinstance(name, str) and NAME.match(name) else '(invalid name)'


def _route_items(document, namespace):
    if not isinstance(document, dict):
        _fail('invalid Route inventory')
    items = document.get('items') if document.get('kind') == 'List' else [document]
    if not isinstance(items, list):
        _fail('invalid Route inventory')
    for item in items:
        if not isinstance(item, dict) or item.get('kind') != 'Route' or item.get('apiVersion') != ROUTE_API:
            _fail('unexpected Route inventory')
        meta = item.get('metadata')
        if not isinstance(meta, dict) or meta.get('namespace') != namespace or not isinstance(item.get('spec'), dict):
            _fail('unexpected Route inventory')
    return items


def _backends(spec):
    """Service names the Route sends traffic to, primary and alternates."""
    names = []
    to = spec.get('to')
    if not isinstance(to, dict):
        _fail('Route has no backend')
    if to.get('kind', 'Service') == 'Service':
        names.append(to.get('name'))
    alternates = spec.get('alternateBackends') or []
    if not isinstance(alternates, list):
        _fail('invalid Route alternateBackends')
    for alt in alternates:
        if not isinstance(alt, dict):
            _fail('invalid Route alternateBackends')
        if alt.get('kind', 'Service') == 'Service':
            names.append(alt.get('name'))
    return names


def inventory(document, namespace, protected, openwebui=None):
    """Refuse any Route backing a protected Service but the owned rag-openwebui Route; return
    the state lines. A chart-owned rag-agent Route is the retired console Route (ADR-0018):
    'owned-route-present' (deploy deletes it before the release); a foreign one refuses.
    `openwebui` is None (front end not considered) or (mode, ca_text, host); rag-openwebui is
    then protected."""
    owned_state = ''
    owui_state = ''
    if openwebui is not None:
        protected = {*protected, OWNED_OPENWEBUI}
    for item in _route_items(document, namespace):
        name = item['metadata'].get('name')
        spec = item['spec']
        if openwebui is not None and name == OWNED_OPENWEBUI:
            check_ownership(item, namespace)
            owui_mode, owui_ca, owui_host = openwebui
            owui_state = 'openwebui-route-present'
            if owui_mode == 'enabled' and spec.get('alternateBackends'):
                _fail('Route rag-openwebui has alternateBackends the release does not own; '
                      'delete the Route (oc delete route rag-openwebui) and re-run so it is recreated')
            stray = sorted(set(_backends(spec)) & (protected - {OWNED_OPENWEBUI}))
            if stray:
                _fail('Route rag-openwebui exposes a protected Service other than rag-openwebui; '
                      'delete it (oc delete route rag-openwebui) and re-run')
            if owui_mode == 'enabled' and owui_ca is not None:
                try:
                    verify_openwebui(item, namespace, owui_ca, owui_host)
                except ValueError:
                    owui_state = 'openwebui-route-incompatible'
            continue
        if name == OWNED:
            check_ownership(item, namespace)
            owned_state = 'owned-route-present'
            continue
        exposed = sorted(set(_backends(spec)) & protected)
        if exposed:
            _fail(f'Route {_label(name)} exposes a protected Service; remove or retarget it '
                  '(no Route may reach the agent HTTP port, Qdrant or the feedback store)')
    return '\n'.join(state for state in (owned_state, owui_state) if state)


def verify_openwebui(document, namespace, ca_text, host):
    items = _route_items(document, namespace)
    if len(items) != 1 or items[0]['metadata'].get('name') != OWNED_OPENWEBUI:
        _fail('Route rag-openwebui is missing or not unique')
    spec = items[0]['spec']
    to = spec.get('to') or {}
    problems = []
    if to.get('kind', 'Service') != 'Service' or to.get('name') != OWNED_OPENWEBUI:
        problems.append('to')
    if spec.get('alternateBackends'):
        problems.append('alternateBackends')
    if (spec.get('port') or {}).get('targetPort') != 'https':
        problems.append('port.targetPort')
    if not host or spec.get('host') != host:
        problems.append('host')
    tls = spec.get('tls') or {}
    if tls.get('termination') != 'reencrypt':
        problems.append('tls.termination')
    if tls.get('insecureEdgeTerminationPolicy') != 'Redirect':
        problems.append('tls.insecureEdgeTerminationPolicy')
    live_ca = tls.get('destinationCACertificate')
    if not ca_text.strip() or not isinstance(live_ca, str) or live_ca.strip() != ca_text.strip():
        problems.append('tls.destinationCACertificate')
    if problems:
        _fail('live Route rag-openwebui differs from the reencrypt contract in: ' + ', '.join(problems))


def _openwebui_option(argv):
    """Strip a leading --openwebui=... option; return (argv, option or None)."""
    if len(argv) > 1 and argv[1].startswith('--openwebui='):
        mode, _, rest = argv[1][len('--openwebui='):].partition(':')
        if mode not in ('enabled', 'disabled'):
            _fail('usage')
        ca_text, host = None, ''
        if rest:
            ca_file, sep, host = rest.rpartition(':')
            if not sep or not ca_file or mode != 'enabled':
                _fail('usage')
            ca_text = Path(ca_file).read_text(encoding='utf-8')
        return [argv[0], *argv[2:]], (mode, ca_text, host)
    return argv, None


def main(argv):
    try:
        raw = sys.stdin.read()
        if not raw.strip():
            _fail('empty Route inventory')
        document = json.loads(raw)
        argv, openwebui = _openwebui_option(argv)
        command = argv[1] if len(argv) > 1 else ''
        if command == 'inventory' and len(argv) >= 3:
            state = inventory(document, argv[2], {OWNED, *argv[3:]}, openwebui=openwebui)
            if state:
                print(state)
        elif command == 'verify-openwebui' and len(argv) == 5 and openwebui is None:
            verify_openwebui(document, argv[2], Path(argv[3]).read_text(encoding='utf-8'), argv[4])
        else:
            _fail('usage')
    except (ValueError, KeyError, TypeError, AttributeError, OSError) as exc:
        text = str(exc) if isinstance(exc, ValueError) else 'invalid Route data'
        sys.exit(f'FAIL: Route exposure preflight refused: {text}')


if __name__ == '__main__':
    main(sys.argv)
