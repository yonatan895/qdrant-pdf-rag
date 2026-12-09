#!/usr/bin/env python3
"""Refuse to take application resources from another Helm release.

Input: kubectl get -f <rendered app> --ignore-not-found -o json, never Secrets; empty stdout means
no objects, so the caller must reject a failed kubectl first, and must serialize app operations in
its namespace. Only the fixed first-party inventory can be adopted from the old renderer."""
import json
import re
import sys

# Only identities that look like Kubernetes ones are named in a refusal;
# anything else (and every value, annotation or label) stays out of output.
_IDENTITY = re.compile(r'[A-Za-z0-9][A-Za-z0-9./-]{0,252}')


class Refused(ValueError):
    """A refusal naming the object it judged: apiVersion, kind, name only."""

    def __init__(self, reason, item):
        meta = item.get('metadata') if isinstance(item.get('metadata'), dict) else {}
        parts = [item.get('apiVersion'), item.get('kind'), meta.get('name')]
        shown = [p if isinstance(p, str) and _IDENTITY.fullmatch(p) else '<invalid>' for p in parts]
        super().__init__(f'{reason}: {shown[0]} {shown[1]}/{shown[2]}')

ALLOWED = {
    ('apps/v1', 'Deployment', 'rag-agent'),
    ('v1', 'Service', 'rag-agent'),
    ('v1', 'ServiceAccount', 'rag-agent'),
    ('route.openshift.io/v1', 'Route', 'rag-agent'),
    ('monitoring.coreos.com/v1', 'ServiceMonitor', 'rag-agent'),
    ('networking.k8s.io/v1', 'NetworkPolicy', 'rag-agent-ingress'),
    ('apps/v1', 'Deployment', 'jaeger'),
    ('v1', 'Service', 'jaeger'),
    ('v1', 'ConfigMap', 'jaeger-config'),
    ('v1', 'PersistentVolumeClaim', 'jaeger-badger'),
    # OpenObserve backend and otelcol collector (ADR-0006): the deploy after
    # the one that created them must find them in the live inventory.
    ('apps/v1', 'Deployment', 'openobserve'),
    ('v1', 'Service', 'openobserve'),
    ('v1', 'PersistentVolumeClaim', 'openobserve-data'),
    ('networking.k8s.io/v1', 'NetworkPolicy', 'openobserve-egress-deny'),
    ('apps/v1', 'Deployment', 'otelcol'),
    ('v1', 'ConfigMap', 'otelcol-config'),
    ('networking.k8s.io/v1', 'NetworkPolicy', 'otelcol-egress'),
    # Answer-feedback service (ADR-0005). None is a disabled-cleanup entry; the claim
    # (helm.sh/resource-policy: keep) is never deleted by any deploy path.
    ('apps/v1', 'StatefulSet', 'rag-feedback'),
    ('v1', 'Service', 'rag-feedback'),
    ('v1', 'PersistentVolumeClaim', 'rag-feedback-data'),
    ('networking.k8s.io/v1', 'NetworkPolicy', 'rag-feedback-ingress'),
    ('monitoring.coreos.com/v1', 'ServiceMonitor', 'rag-feedback'),
    # Open WebUI docs front end (ADR-0007): its own objects only; the claim
    # (helm.sh/resource-policy: keep) is never in a cleanup inventory.
    ('apps/v1', 'Deployment', 'rag-openwebui'),
    ('v1', 'Service', 'rag-openwebui'),
    ('v1', 'ConfigMap', 'rag-openwebui-pipe'),
    # Always rendered with Open WebUI, and with OPENWEBUI_IDP_CA_FILE.
    ('v1', 'ConfigMap', 'rag-openwebui-proxy'),
    ('v1', 'ConfigMap', 'rag-openwebui-idp-ca'),
    ('v1', 'PersistentVolumeClaim', 'rag-openwebui-data'),
    ('networking.k8s.io/v1', 'NetworkPolicy', 'rag-openwebui'),
    ('route.openshift.io/v1', 'Route', 'rag-openwebui'),
    # Splunk gateway (ADR-0015), default off. None is a disabled-cleanup entry
    # (none holds data): SPLUNK_GATEWAY_ENABLED=false lets the release prune them.
    ('apps/v1', 'Deployment', 'rag-splunk-gateway'),
    ('v1', 'Service', 'rag-splunk-gateway'),
    ('v1', 'ConfigMap', 'rag-splunk-gateway'),
    ('networking.k8s.io/v1', 'NetworkPolicy', 'rag-splunk-gateway'),
    # GitLab gateway (ADR-0014), default off; likewise disabled-cleanup entries:
    # GITLAB_GATEWAY_ENABLED=false lets the release prune them.
    ('apps/v1', 'Deployment', 'rag-gitlab-gateway'),
    ('v1', 'Service', 'rag-gitlab-gateway'),
    ('v1', 'ConfigMap', 'rag-gitlab-gateway'),
    ('networking.k8s.io/v1', 'NetworkPolicy', 'rag-gitlab-gateway'),
    # Read-only z/OS FTP bridge (ADR-0012), default off. Likewise none is a
    # disabled-cleanup entry (the ConfigMap exists in ftps mode only).
    ('apps/v1', 'Deployment', 'rag-mcp-ftp'),
    ('v1', 'Service', 'rag-mcp-ftp'),
    ('v1', 'ConfigMap', 'rag-mcp-ftp'),
    ('networking.k8s.io/v1', 'NetworkPolicy', 'rag-mcp-ftp'),
    # Scheduled site evaluation, default off. Neither is a disabled-cleanup entry:
    # SITE_EVAL_ENABLED=false lets the release prune the CronJob, and the claim
    # (helm.sh/resource-policy: keep) is never deleted by any deploy path.
    ('batch/v1', 'CronJob', 'rag-site-eval'),
    ('v1', 'PersistentVolumeClaim', 'rag-site-eval'),
}


def check(document, namespace, disabled=False):
    if not isinstance(document, dict):
        raise ValueError('invalid resource inventory')
    items = document.get('items') if document.get('kind') == 'List' else [document]
    if not isinstance(items, list):
        raise ValueError('invalid resource inventory')
    for item in items:
        if not isinstance(item, dict):
            raise ValueError('invalid resource inventory')
        meta = item.get('metadata', {})
        if ((item.get('apiVersion'), item.get('kind'), meta.get('name')) not in ALLOWED
                or meta.get('namespace') != namespace):
            raise Refused('unexpected application resource inventory', item)
        if disabled and (item.get('kind'), meta.get('name')) not in {
            ('Deployment', 'jaeger'), ('Service', 'jaeger'),
            ('ConfigMap', 'jaeger-config'), ('ServiceAccount', 'rag-agent'),
            ('Route', 'rag-agent'), ('ServiceMonitor', 'rag-agent'),
        }:
            raise Refused('unexpected disabled application resource', item)
        annotations = meta.get('annotations', {})
        labels = meta.get('labels', {})
        if annotations.get('meta.helm.sh/release-name', 'mainframe-rag') != 'mainframe-rag':
            raise Refused('application resource belongs to another Helm release', item)
        if annotations.get('meta.helm.sh/release-namespace', namespace) != namespace:
            raise Refused('application resource belongs to another Helm namespace', item)
        if labels.get('app.kubernetes.io/managed-by', 'Helm') != 'Helm':
            raise Refused('application resource has another deployment manager', item)
        if meta.get('ownerReferences'):
            raise Refused('application resource has a controller owner', item)


if __name__ == '__main__':
    try:
        raw = sys.stdin.read()
        document = json.loads(raw) if raw.strip() else {'kind': 'List', 'items': []}
        disabled = sys.argv[2:] == ['--disabled']
        check(document, sys.argv[1], disabled=disabled)
        if disabled:
            # Emit only deletion identities, never PodSpec/configuration data.
            items = document['items'] if document.get('kind') == 'List' else [document]
            if not items:
                sys.exit(0)
            json.dump({'apiVersion': 'v1', 'kind': 'List', 'items': [
                {'apiVersion': item['apiVersion'], 'kind': item['kind'],
                 'metadata': {'name': item['metadata']['name'],
                              'namespace': item['metadata']['namespace']}}
                for item in items
            ]}, sys.stdout)
    except Refused as exc:
        sys.exit(f'FAIL: application ownership preflight refused ({exc}); '
                 'inspect resource ownership before retrying')
    except (ValueError, KeyError, TypeError, IndexError, AttributeError):
        sys.exit('FAIL: application ownership preflight refused; inspect resource ownership before retrying')
