#!/usr/bin/env python3
"""The upstream/gap extension surface (ADR-0009 §9): derive it from the code,
compare it with the committed snapshot, refresh the snapshot.

Each category (env keys, retired keys, tasks, chart values, script flags, gap paths, bundle
layout) is derived from its owner, never a hand list. An item leaving the surface needs a
`- removed` release note whose migration (retired key, refusing stub, fixed refusal), or
retirement by an accepted ADR, is verified here. Refresh: .venv/bin/python scripts/extension_surface.py --write
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
SNAPSHOT = Path("tests/fixtures/extension-surface.json")
RELEASE_NOTES = Path("docs/release-notes.md")
ADR = Path("docs/adr/0009-gap-fork.md")
ADR_DIR = ADR.parent
IMPORT_SCRIPT = Path("scripts/gap/import_release.sh")
EXAMPLE = Path("airgap.env.example")
MODEL_CONFIG = Path("scripts/airgap/model_config.py")
PACK = Path("scripts/airgap/pack.sh")
GAP_RELEASE = Path("scripts/gap/release.py")
DEPLOY = Path("scripts/airgap/deploy.sh")
AIRGAP_TASKS = Path("taskfiles/airgap.yml")
MAP_VALUES = Path("scripts/airgap/map_values.py")
ROUTE_CA = Path("charts/mainframe-rag/ci/openwebui-route-ca.pem")
IDP_CA = Path("tests/fixtures/extension-surface-idp-ca.pem")  # A loadable certificate; no key exists.
SPLUNK_CONFIG = Path("tests/fixtures/extension-surface-splunk-gateway.json")
GITLAB_CONFIG = Path("tests/fixtures/extension-surface-gitlab-gateway.json")
INPUTS = (EXAMPLE, Path("scripts/__init__.py"), Path("scripts/airgap"), Path("Taskfile.yml"),
          Path("taskfiles"), ADR_DIR, IMPORT_SCRIPT, GAP_RELEASE, ROUTE_CA, IDP_CA, SPLUNK_CONFIG, GITLAB_CONFIG,
          RELEASE_NOTES, SNAPSHOT,
          # validate's allow-list of keys a site evaluation arm may set, shared with the night.
          Path("src/mainframe_rag/eval/site_arms.py"),
          # The deploy mapper reads the Splunk gateway's site field-name rule from this data file.
          Path("src/mainframe_rag/gateways/smf_templates.json"))
CATEGORIES = ("airgap_env_keys", "retired_env_keys", "task_names", "chart_values",
              "script_flags", "gap_paths", "bundle_layout")
REFRESH = ".venv/bin/python scripts/extension_surface.py --write"
ADDED = "extension surface: {category} `{item}` was added; refresh the snapshot: " + REFRESH
REMOVED = ("extension surface: {category} `{item}` was removed or renamed without a migration "
           "and a release note; keep the old name working, refuse it with a fixed message "
           "naming the new one, or retire it by an accepted ADR; add a `- removed` line to "
           "docs/release-notes.md, then refresh "
           "the snapshot (ADR-0009 §9): " + REFRESH)
UNREFRESHED = ("extension surface: {category} `{item}` was removed with its migration and release "
               "note; refresh the snapshot: " + REFRESH)
BROKEN = ("extension surface: the release note for {category} `{item}` names a migration the "
          "code does not provide: {reason}")
NOTE = re.compile(r"^- removed `(?P<category>[a-z_]+):(?P<item>[^`]+)`"
                  r"(?:; retired by ADR-(?P<adr>\d{4})"
                  r"|(?:; replaced by `(?P<replacement>[^`]+)`)?"
                  r"; migration: (?P<kind>retired-key|refusal) in `(?P<evidence>[^`]+)`)\s*$",
                  re.MULTILINE)
# A retired task fails when invoked, so it needs no refusal. Every other category is an input
# an operator, a values file or the gap can still supply, so its retirement keeps a refusal.
RETIRED_NEEDS_NO_REFUSAL = ("task_names",)
_ACCEPTED = re.compile(r"^- \*\*Status:\*\* accepted\b", re.MULTILINE)

# Selects every optional block of the values mapping.
_DIGEST = "sha256:" + "0" * 64
MAXIMAL_INPUT = {
    "INTERNAL_REGISTRY": "registry.example.invalid", "NAMESPACE": "surface", "QDRANT_RELEASE": "qdrant",
    "IMAGE_SHA": "0" * 40, "EMBED_BASE_URL": "http://embed.example.invalid/v1", "EMBED_MODEL": "embed",
    "EMBED_MODEL_REVISION": "rev", "DENSE_DIM": "8", "STORAGE_CLASS": "block", "PULL_SECRET": "pull",
    "METRICS_ENABLED": "true", "SERVICEMONITOR_ENABLED": "true",
    "OTEL_DEPLOYMENT_ENVIRONMENT": "env", "OTEL_SERVICE_NAME": "svc", "OPENOBSERVE_RUN_AS_ID": "1000",
    "AGENT_NETWORK_POLICY": "true", "AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES": "monitoring",
    "FEEDBACK_ENABLED": "true", "FEEDBACK_SECRET": "feedback",
    "SITE_EVAL_ENABLED": "true", "SITE_EVAL_START": "01:30", "SITE_EVAL_WINDOW_MINUTES": "240",
    "SITE_EVAL_MAX_CALLS": "600", "SITE_EVAL_PAUSE_S": "2", "SITE_EVAL_ROWS": "200",
    "SITE_EVAL_CONCURRENCY": "1", "SITE_EVAL_STOP_AFTER_FAILURES": "3",
    "SITE_EVAL_ARMS": "ANSWER_HIT_LIMIT:32,ANSWER_SELECT_ENABLED:false",
    "OPENWEBUI_ENABLED": "true", "OPENWEBUI_SECRET": "owui", "OPENWEBUI_HOST": "docs.example.invalid",
    "OPENWEBUI_OIDC_PROVIDER_URL": "https://idp.example.invalid/.well-known/openid-configuration",
    "OPENWEBUI_OIDC_CLIENT_ID": "client", "OPENWEBUI_OIDC_ALLOWED_ROLES": "users",
    "OPENWEBUI_OIDC_ADMIN_ROLES": "admins", "OPENWEBUI_IDP_EGRESS_CIDRS": "192.0.2.0/24",
    "OPENWEBUI_RATINGS_ENABLED": "true",
    "SPLUNK_GATEWAY_ENABLED": "true", "SPLUNK_GATEWAY_AUTH_MODE": "oidc", "SPLUNK_GATEWAY_SECRET": "splunk",
    "SPLUNK_GATEWAY_APPROVED_ROLES": "users,admins",
    "SPLUNK_EGRESS_CIDRS": "192.0.2.10/32", "SPLUNK_EGRESS_PORT": "8089",
    "SPLUNK_GATEWAY_IDP_EGRESS_CIDRS": "192.0.2.20/32", "SPLUNK_GATEWAY_IDP_EGRESS_PORT": "443",
    "GITLAB_GATEWAY_ENABLED": "true", "GITLAB_GATEWAY_AUTH_MODE": "oidc", "GITLAB_GATEWAY_SECRET": "gitlab",
    "GITLAB_GATEWAY_APPROVED_ROLES": "users,admins",
    "GITLAB_GATEWAY_EGRESS_CIDRS": "192.0.2.40/32", "GITLAB_GATEWAY_EGRESS_PORT": "443",
    "GITLAB_GATEWAY_IDP_EGRESS_CIDRS": "192.0.2.20/32", "GITLAB_GATEWAY_IDP_EGRESS_PORT": "443",
    "TEAM_MODEL_EGRESS_CIDRS": "198.51.100.0/24", "TEAM_MODEL_EGRESS_PORT": "443",
    "TEAM_TOOLS_GROUP_ID": "00000000-0000-4000-8000-000000000000",
    "LLM_BASE_URL": "http://llm.example.invalid/v1", "LLM_MODEL_REASONING": "reasoner",
    "CHAT_CONDENSE_ENABLED": "true", "CHAT_MAX_TURNS": "10", "CHAT_MAX_PRIOR_TURN_CHARS": "1000",
    "CHAT_FOLLOWUP_ANCHOR_ENABLED": "false", "ANSWER_HIT_LIMIT": "8", "RETRIEVE_MAX_CHUNKS_PER_DOC": "3",
    "ANSWER_CODING_MODE_ENABLED": "true", "ANSWER_SPL_MODE_ENABLED": "true", "CHAT_IMAGES_ENABLED": "true", "RESEARCH_MODE_ENABLED": "true", "LLM_IMAGE_TOKEN_RESERVE": "6144",
    "ANSWER_SELECT_ENABLED": "true", "ANSWER_EXPAND_ENABLED": "true", "CHAT_IMAGE_MAX_BYTES": "5242880",
    "CHAT_IMAGE_MAX_COUNT": "3", "CHAT_IMAGE_MAX_PIXELS": "4194304",
    "LLM_MAX_MODEL_LEN": "4096", "LLM_RESERVED_OUTPUT_TOKENS": "256",
    "LLM_THINKING_RESERVE_TOKENS_SIMPLE": "0", "LLM_THINKING_RESERVE_TOKENS_COMPLEX": "0",
    "LLM_REASONING_EFFORT_SIMPLE": "medium", "LLM_REASONING_EFFORT_COMPLEX": "medium",
    "LLM_REASONING_EFFORTS": "low,medium", "LLM_STREAM": "true",
    "LLM_EXTRA_BODY": '{"chat_template_kwargs": {"enable_thinking": true}}', "LLM_EFFORT_TRANSPORT": "chat_template",
    "LLM_TOKEN_COUNT_SOURCE": "auto",
    "REQUEST_DEADLINE_S": "200", "REQUEST_MAX_CONCURRENT": "4", "REQUEST_QUEUE_MAX": "4",
    "REQUEST_QUEUE_WAIT_S": "30", "REQUEST_MAX_BODY_BYTES": "25165824", "REQUEST_BODY_BUDGET_BYTES": "134217728",
    "RERANK_ENABLED": "true", "RERANK_BASE_URL": "http://rerank.example.invalid/v1",
    "GATEWAY_API_KEY_SECRET": "gw", "GATEWAY_API_KEY_SECRET_KEY": "key", "GATEWAY_CA_CONFIGMAP": "ca",
    "CORPUS_PVC": "corpus", "INGEST_WORKERS": "2", "EMBED_MAX_INPUT_CHARS": "8000", "EMBED_REQUEST_MAX_CHARS": "32000", "EMBED_REQUEST_MAX_INPUTS": "8", "EMBED_TIMEOUT_S": "90.5", "QDRANT_INGEST_TIMEOUT_S": "300", "INGEST_WORK_SIZE": "10Gi", "INGEST_REINGEST": "true",
    "INGEST_RETIRE_DOCS": "doc", "INGEST_AUTHORIZE_FROM_CATALOG": "true", "CONTEXTUAL_EMBED_ENABLED": "true",
    "CONTEXT_LLM_BASE_URL": "http://context.example.invalid/v1", "CONTEXT_LLM_MODEL": "context",
    "QDRANT_PEER_URLS": "http://peer.example.invalid:6333", "QDRANT_SHARD_NUMBER": "1",
    "QDRANT_REPLICATION_FACTOR": "1", "QDRANT_WRITE_CONSISTENCY_FACTOR": "1",
    "QDRANT_DATA_SIZE": "1Gi", "QDRANT_SNAPSHOT_SIZE": "1Gi",
    **{f"{prefix}_{res}_{kind}": ("1" if res == "CPU" else "1Gi")
       for prefix in ("QDRANT", "INGEST", "AGENT", "SPLUNK_GATEWAY", "GITLAB_GATEWAY") for res in ("CPU", "MEMORY") for kind in ("REQUEST", "LIMIT")},
    **{f"IMAGE_DIGEST_{role}": _DIGEST
       for role in ("AGENT", "INGEST", "OPENWEBUI", "OPENWEBUI_PROXY")},
}


# z/OS reads (ADR-0012) refuse extra agent namespaces, so a second input turns them off
# and selects every z/OS block.
ZOS_INPUT = {
    "AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES": "",
    "ZOS_READ_ENABLED": "true", "ZOS_READ_DRY_RUN": "true", "ZOS_READ_SECRET": "zos",
    "ZOS_BRIDGE_TOKEN_SECRET": "zos-bridge", "ZOS_READ_PIPE_SECRET": "zos-pipe",
    "ZOS_READ_AUDIT_SECRET": "zos-audit", "ZOS_READ_AUDIT_SECRET_KEY": "audit-key",
    "ZOS_READ_APPROVED_ROLES": "users,admins", "ZOS_READ_DATASET_ALLOWLIST": "SYS1.PARMLIB(IEASYS00)",
    "ZOS_READ_ENABLED_TOOLS": "dataset_read,job_status,jes_spool_read", "ZOS_READ_JES_JOBNAME_PREFIXES": "TEAM",
    "ZOS_READ_JES_OWNER_PREFIXES": "TEAM", "ZOS_FTP_HOST": "zos.example.invalid", "ZOS_FTP_HOST_IP": "192.0.2.30",
    "ZOS_FTP_PORT": "21", "ZOS_FTP_PASSIVE_PORTS": "50000-50100", "ZOS_FTP_TRANSPORT_MODE": "ftps",
    "ZOS_FTP_ENCODING": "latin-1", "ZOS_BRIDGE_NODES": "worker-a",
    "TOOL_RESEARCH_ENABLED": "true", "TOOL_RESEARCH_TOOLS": "dataset_read",
    "TOOL_RESEARCH_PIPE_SECRET": "tools-pipe",
    # splunk_search's keys, written whenever set (the tool itself is not listed: the mapper refuses
    # it until ADR-0017 D6's deadline can be set): the agent's own gateway Secret, the paced-check
    # record and every SMF source's site names.
    "TOOL_RESEARCH_SPLUNK_SECRET": "tools-splunk", "TOOL_RESEARCH_SPLUNK_PACED_CHECK": "true",
    "TOOL_RESEARCH_SPLUNK_SMF30": ("index=main,sourcetype=s,retention_days=1,job=a,step=b,procstep=c,program=d,"
                                   "completion=e,abend=f,subtype=g"),
    "TOOL_RESEARCH_SPLUNK_SMF14_15": "index=main,sourcetype=s,retention_days=1,job=a,dataset=b,record_type=c",
    "TOOL_RESEARCH_SPLUNK_SMF62_64": "index=main,sourcetype=s,retention_days=1,job=a,dataset=b,record_type=c",
    # The agent's own GitLab gateway Secret, written whenever set (no GitLab read listed).
    "TOOL_RESEARCH_GITLAB_SECRET": "tools-gitlab",
    # With z/OS reads on the entry's audit-tag key is the read's, named again.
    "TOOL_RESEARCH_AUDIT_SECRET": "zos-audit", "TOOL_RESEARCH_AUDIT_SECRET_KEY": "audit-key",
    # The mode's start-up bound: the mapper refuses the maximal input's 200 s with the mode on.
    "REQUEST_DEADLINE_S": "270",
    **{f"ZOS_BRIDGE_{res}_{kind}": ("1" if res == "CPU" else "1Gi") for res in ("CPU", "MEMORY") for kind in ("REQUEST", "LIMIT")},
}


def retired_keys(root: Path) -> dict[str, str]:
    """RETIRED_KEYS of the tree at `root` ({key: migration text}), read without importing it."""
    tree = ast.parse((root / MODEL_CONFIG).read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.AnnAssign | ast.Assign):
            targets = [node.target] if isinstance(node, ast.AnnAssign) else node.targets
            if any(isinstance(t, ast.Name) and t.id == "RETIRED_KEYS" for t in targets):
                assert node.value is not None
                return {key: text for key, _ref, text in ast.literal_eval(node.value)}
    raise ValueError("model_config.py defines no RETIRED_KEYS")


def env_keys(root: Path) -> list[str]:
    text = (root / EXAMPLE).read_text(encoding="utf-8")
    return sorted(set(re.findall(r"(?m)^#?[ \t]*([A-Z][A-Z0-9_]*)=", text)))


# Shell: a quoted string, a refusing command, and the commands a stub may run.
_QUOTED = re.compile(r'"(?:\\.|[^"\\])*"|\'[^\']*\'')
_SHELL_REFUSES = re.compile(r"\bdie\b|\bexit [1-9]|\bfalse\b")
_IMPORT_REFUSES = re.compile(r"\bdie\b|\bstop\b|\bexit [1-9]|\bfalse\b")  # The import script's stop().
_STUB_COMMAND = re.compile(r"(?:echo|printf|die)\b[^|&<>]*(?:>&2)?|exit [1-9][0-9]*|false")


def token(name: str, text: str) -> bool:
    """`name` occurs in `text` as a whole token: `-h` is not inside `--help`."""
    return re.search(r"(?<![A-Za-z0-9_.-])" + re.escape(name) + r"(?![A-Za-z0-9_-])", text) is not None


def _shell_lines(text: str) -> list[tuple[str, str]]:
    """Per line: (code with one-line quoted strings blanked and comments removed, the quoted text)."""
    lines = []
    for line in text.splitlines():
        strings: list[str] = []

        def blank(match: re.Match[str], strings: list[str] = strings) -> str:
            strings.append(match.group(0)[1:-1])
            return '""'

        code = _QUOTED.sub(blank, line)
        comment = re.search(r"(?:^|\s)#", code)
        if comment:
            code = code[:comment.start()]
            strings = strings[:code.count('""')]
        lines.append((code, "\n".join(strings)))
    return lines


def _stub(text: str) -> str | None:
    """The messages of a body that only refuses, or None. A refusal behind a condition or next
    to any other command is not a stub."""
    lines = _shell_lines(text)
    code = "\n".join(line for line, _strings in lines)
    code = re.sub(r"(^|[;\n])\s*\{(?=\s)", r"\1", code)  # A brace group is transparent.
    code = re.sub(r"(?<=[;\s])\}(?=\s*(?:$|[;\n]))", "", code)
    commands = [c.strip() for c in re.split(r"[;\n]", code) if c.strip()]
    if (commands and all(_STUB_COMMAND.fullmatch(c) for c in commands)
            and any(re.match(r"die\b|exit|false", c) for c in commands)):
        return "\n".join(strings for _line, strings in lines)
    return None


def _refusals(path: str, text: str) -> list[str]:
    """The messages of each executable refusal in an owner file (Python raise/die/exit calls,
    shell lines that die or exit non-zero; `stop` in the import script)."""
    if path.endswith(".py"):
        messages = []
        for node in ast.walk(ast.parse(text)):
            target: ast.AST | None = None
            if isinstance(node, ast.Raise):
                target = node.exc
            elif isinstance(node, ast.Call) and (
                    (isinstance(node.func, ast.Name) and node.func.id in ("die", "exit"))
                    or (isinstance(node.func, ast.Attribute) and node.func.attr == "exit")):
                target = node
            if target is not None:
                messages.append("\n".join(c.value for c in ast.walk(target)
                                          if isinstance(c, ast.Constant) and isinstance(c.value, str)))
        return messages
    refuses = _IMPORT_REFUSES if path == IMPORT_SCRIPT.as_posix() else _SHELL_REFUSES
    return [strings for code, strings in _shell_lines(text) if refuses.search(code)]


class Surface(dict[str, list[str]]):
    """The derived surface, plus refusing stubs left under old names:
    {(category, item): (owner file, refusal text)}."""

    def __init__(self, items: dict[str, list[str]], stubs: dict[tuple[str, str], tuple[str, str]]):
        super().__init__(items)
        self.stubs = stubs


def task_names(root: Path, stubs: dict[tuple[str, str], tuple[str, str]]) -> list[str]:
    names: list[str] = []

    def add(prefix: str, path: str) -> None:
        document = yaml.safe_load((root / path).read_text(encoding="utf-8"))
        for name, task in (document.get("tasks") or {}).items():
            if not (isinstance(task, dict) and task.get("desc") and not task.get("internal")):
                continue
            commands = [c.get("cmd", "") if isinstance(c, dict) else c for c in task.get("cmds") or ()]
            body = "\n".join(c for c in commands if isinstance(c, str))
            refusal = (_stub(body) if commands and all(isinstance(c, str) for c in commands)
                       and not task.get("deps") else None)
            for alias in (name, *(task.get("aliases") or ())):
                if refusal is not None:
                    stubs[("task_names", prefix + alias)] = (path, refusal)
                else:
                    names.append(prefix + alias)
        if path == "Taskfile.yml":
            for namespace, include in (document.get("includes") or {}).items():
                add(namespace + ":", include["taskfile"].removeprefix("./") if isinstance(include, dict)
                    else str(include).removeprefix("./"))

    add("", "Taskfile.yml")
    return sorted(set(names))


# Operator-supplied objects: their keys are the operator's data, not chart surface.
_OPAQUE_VALUES = ("models.reasoning.extraBody",)


def _leaf_paths(node: object, prefix: str) -> list[str]:
    if isinstance(node, dict) and node and not prefix.endswith(_OPAQUE_VALUES):
        return [path for key, value in node.items() for path in _leaf_paths(value, f"{prefix}.{key}")]
    return [prefix]


def chart_values(root: Path) -> list[str]:
    with tempfile.TemporaryDirectory() as scratch:
        environment = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONPATH": str(root),
                       "ROUTE_DESTINATION_CA_FILE": str(root / ROUTE_CA),
                       "OPENWEBUI_IDP_CA_FILE": str(root / IDP_CA),
                       # The Splunk gateway's site files: a synthetic config and a loadable CA.
                       "SPLUNK_GATEWAY_CONFIG_FILE": str(root / SPLUNK_CONFIG),
                       "SPLUNK_GATEWAY_CA_FILE": str(root / IDP_CA),
                       # The GitLab gateway's, likewise.
                       "GITLAB_GATEWAY_CONFIG_FILE": str(root / GITLAB_CONFIG),
                       "GITLAB_GATEWAY_CA_FILE": str(root / IDP_CA),
                       # The z/OS bridge's site CA: the same loadable certificate.
                       "ZOS_FTP_CA_FILE": str(root / IDP_CA)}
        retired = retired_keys(root)
        environment.update({key: value for key, value in MAXIMAL_INPUT.items() if key not in retired})
        app: set[str] = set()
        # The deploy's own values too: the site evaluation's arms reach only the release the
        # deploy renders (the ingest and generations values carry none).
        for label, selected, flags in (("maximal", environment, []),
                                       ("deploy", environment, ["--without-ingest-job"]),
                                       ("z/OS", {**environment, **ZOS_INPUT}, [])):
            out = Path(scratch) / "values.yaml"
            mapped = subprocess.run([sys.executable, "-m", "scripts.airgap.map_values", "--out", str(out), *flags],
                                    cwd=root, env=selected, capture_output=True, text=True, check=False)
            if mapped.returncode != 0:
                raise ValueError(f"map_values.py refused the {label} input: " + mapped.stderr.strip()[-400:])
            app |= {path[1:] for path in _leaf_paths(yaml.safe_load(out.read_text(encoding="utf-8")), "")}
        sizing = subprocess.run([sys.executable, "-m", "scripts.airgap.model_config", "--qdrant-sizing"],
                                cwd=root, env=environment, capture_output=True, text=True, check=False)
        if sizing.returncode != 0:
            raise ValueError("model_config.py --qdrant-sizing refused the maximal input")
    deploy = (root / DEPLOY).read_text(encoding="utf-8")
    # --set and --set-string, with list indices (imagePullSecrets[0].name) and null forms.
    qdrant = set(re.findall(r'--set(?:-string)? "?([A-Za-z][A-Za-z0-9_.\[\]]*)=', deploy))
    qdrant |= {line.split("=", 1)[0] for line in sizing.stdout.split()}
    return sorted([f"mainframe-rag:{path}" for path in app] + [f"qdrant:{path}" for path in qdrant])


def script_flags(root: Path, stubs: dict[tuple[str, str], tuple[str, str]]) -> list[str]:
    tasks = (root / AIRGAP_TASKS).read_text(encoding="utf-8")
    items: list[str] = []
    for script in sorted(set(re.findall(r"sh scripts/airgap/([a-z_]+\.sh)", tasks))):
        owner = f"scripts/airgap/{script}"
        text = (root / owner).read_text(encoding="utf-8")
        loop = re.search(r'(?ms)^(?:for \w+ in "\$@"|while \[ "\$#" -gt 0 \]); do$(.*?)^done$', text)
        arms: dict[str, list[str]] = {}
        for label, body in re.findall(r"(?ms)^\s*(-[-A-Za-z0-9|]*)\)(.*?);;", loop.group(1) if loop else ""):
            for flag in (part for part in label.split("|") if part.startswith("-")):
                arms.setdefault(flag, []).append(body)
        for flag, bodies in sorted(arms.items()):
            refusals = [_stub(body) for body in bodies]
            if all(message is not None for message in refusals):
                stubs[("script_flags", f"{script} {flag}")] = (owner, "\n".join(m or "" for m in refusals))
            else:
                items.append(f"{script} {flag}")
    inputs = re.search(r'(?m)^ *INPUTS="([A-Z_ ]+)"$', (root / IMPORT_SCRIPT).read_text(encoding="utf-8"))
    if not inputs:
        raise ValueError(f"{IMPORT_SCRIPT} no longer has its INPUTS line")
    items.extend(f"import-script {name}" for name in inputs[1].split())
    return sorted(items)


def gap_paths(root: Path) -> list[str]:
    adr = (root / ADR).read_text(encoding="utf-8")
    section = adr[adr.index("## 3. Site layer"):adr.index("## 4. Release import procedure")]
    paths: set[str] = set()
    for first_cell in re.findall(r"(?m)^\| ([^|]*`[^|]*) \|", section):
        paths.update(re.findall(r"`([^`]+)`", first_cell))
    return sorted(paths)


def bundle_layout(root: Path) -> list[str]:
    text = (root / PACK).read_text(encoding="utf-8")
    joined = text.replace("\\\n", " ")
    assignments = dict(re.findall(r'(?m)^\s*([A-Z_]+)="([^"$]+)"', text))

    def name(word: str) -> str:
        word = word.strip('"')
        whole = re.fullmatch(r"\$\{?([A-Z_]+)\}?", word)
        if whole and whole[1] in assignments:
            return assignments[whole[1]]
        return re.sub(r'"?\$\{?([A-Z_]+)\}?"?', r"{\1}", word)

    command = re.search(r'(?m)^tar -C "\$DIST" -cf "\$OUT_TARBALL" (.*)$', joined)
    tarball = re.search(r'(?m)^OUT_TARBALL="\$DIST/([^"]+)"', text)
    manifest = re.search(r'(?ms)^echo "==> MANIFEST"$(.*?)^\} > "\$DIST/MANIFEST.txt"$', text)
    if not command or not tarball or not manifest:
        raise ValueError("pack.sh no longer has the tar command, OUT_TARBALL or the MANIFEST block")
    outer = name(tarball[1])
    items = [f"tarball {outer}", f"tarball {outer}.sha256"]
    items += [f"member {name(word)}" for word in command[1].split()]
    items += [f"manifest {field}" for field in re.findall(r'echo "([a-z0-9_]+): ', manifest[1])]
    gap = re.search(r"(?ms)^GAP_MANIFEST_FIELDS: tuple\[str, \.\.\.\] = \((.*?)\)$",
                    (root / GAP_RELEASE).read_text(encoding="utf-8"))
    if not gap:
        raise ValueError("scripts/gap/release.py no longer has GAP_MANIFEST_FIELDS")
    items += [f"manifest {field}" for field in re.findall(r'"([a-z0-9_]+)"', gap[1])]
    return sorted(set(items))


def derive(root: Path = ROOT) -> Surface:
    stubs: dict[tuple[str, str], tuple[str, str]] = {}
    items = {
        "airgap_env_keys": env_keys(root),
        "retired_env_keys": sorted(retired_keys(root)),
        "task_names": task_names(root, stubs),
        "chart_values": chart_values(root),
        "script_flags": script_flags(root, stubs),
        "gap_paths": gap_paths(root),
        "bundle_layout": bundle_layout(root),
    }
    return Surface(items, stubs)


def _split(category: str, item: str) -> tuple[str, str]:
    """(scope, name): `pipeline.sh --dry-run` -> (`pipeline.sh `, `--dry-run`)."""
    if category in ("script_flags", "bundle_layout"):
        scope, name = item.split(" ", 1)
        return scope + " ", name
    if category == "chart_values":
        scope, name = item.split(":", 1)
        return scope + ":", name
    return "", item


def _owners(category: str, item: str) -> tuple[str, ...]:
    """The files that may hold a fixed refusal for an item that has no structural one."""
    scope, _name = _split(category, item)
    if category == "chart_values":
        return (MAP_VALUES.as_posix(),) if scope == "mainframe-rag:" else (DEPLOY.as_posix(),)
    if category == "bundle_layout":
        return (*(f"scripts/airgap/{name}" for name in ("pack.sh", "bootstrap.sh", "load.sh", "common.sh")),
                GAP_RELEASE.as_posix())
    if category == "gap_paths" or scope == "import-script ":  # The import script reads gap/.
        return (IMPORT_SCRIPT.as_posix(),)
    return ()


def _names(text: str, category: str, item: str) -> bool:
    """`text` names the item, as `item`, `category:item` or its bare name without the scope
    (`sbom.json` for `member sbom.json`), or names a dotted parent of a chart value
    (`images.oauthProxy` covers `images.oauthProxy.tag`), each as a whole token. A chart path
    counts only with at least two segments: a bare `route` names nothing."""
    if token(item, text) or token(f"{category}:{item}", text):
        return True
    scope, name = _split(category, item)
    if category in ("bundle_layout", "script_flags"):
        return token(name, text)
    if category != "chart_values":
        return False
    parts = name.split(".")
    for parent in (".".join(parts[:n]) for n in range(1, len(parts) + 1)):
        if not re.search(r"[.\[]", parent):  # One segment: a plain word, not a path.
            continue
        for form in (parent, scope + parent, f"{category}:{scope}{parent}"):
            # A parent is a whole path: `images.oauthProxy.digest` does not name `images.oauthProxy`.
            if re.search(r"(?<![A-Za-z0-9_.-])" + re.escape(form) + r"(?![A-Za-z0-9_-]|\.[A-Za-z0-9_])", text):
                return True
    return False


def _retiring_adr(root: Path, number: str, category: str, item: str) -> bool:
    """ADR-`number` is accepted and names the item (`_names`)."""
    found = sorted((root / ADR_DIR).glob(f"{number}-*.md"))
    if len(found) != 1:
        return False
    text = found[0].read_text(encoding="utf-8")
    return bool(_ACCEPTED.search(text)) and _names(text, category, item)


def _tested(root: Path, name: str) -> bool:
    """A test module names the retired input, as the proof that its refusal refuses."""
    return any(token(name, path.read_text(encoding="utf-8")) for path in sorted((root / "tests").glob("test_*.py")))


def retirement_problem(root: Path, note: re.Match[str], current: Surface) -> str | None:
    """Why a `retired by ADR-NNNN` note is not a valid retirement, or None."""
    category, item = note["category"], note["item"]
    if not _retiring_adr(root, note["adr"], category, item):
        return f"ADR-{note['adr']} is not an accepted record in `{ADR_DIR}` that names `{item}`"
    if category in RETIRED_NEEDS_NO_REFUSAL:
        return None
    scope, old = _split(category, item)
    if category in ("airgap_env_keys", "retired_env_keys"):
        refused = old in retired_keys(root)
    elif category == "script_flags" and scope != "import-script ":
        stub = current.stubs.get((category, item))
        refused = stub is not None and token(old, stub[1])
    else:
        refused = any(token(old, message) for owner in _owners(category, item) if (root / owner).is_file()
                      for message in _refusals(owner, (root / owner).read_text(encoding="utf-8")))
    if not refused:
        return f"a retired {category} input keeps an executable fixed refusal naming `{old}` in its owner"
    if not _tested(root, old):
        return f"no test module names the retired input `{old}`"
    return None


def migration_problem(root: Path, note: re.Match[str], current: Surface) -> str | None:
    """Why the owner code does not provide the migration a release note names, or None."""
    category, evidence, kind = note["category"], note["evidence"], note["kind"]
    if note["adr"]:
        return retirement_problem(root, note, current)
    scope, old = _split(category, note["item"])
    new = note["replacement"]
    if new and scope + new not in current[category]:
        return f"the replacement `{new}` is not in the current {category}"
    if kind == "retired-key":
        if category != "airgap_env_keys" or evidence != MODEL_CONFIG.as_posix():
            return f"a retired-key refusal is an airgap_env_keys entry in `{MODEL_CONFIG}`"
        retired = retired_keys(root)
        if old not in retired:
            return f"`{old}` is not in RETIRED_KEYS"
        if new and not token(new, retired[old]):
            return f"the RETIRED_KEYS message for `{old}` does not name `{new}`"
        return None
    if not new:
        return "a refusal names the replacement (`; replaced by`)"
    if category in ("task_names", "script_flags") and scope != "import-script ":
        stub = current.stubs.get((category, note["item"]))
        if stub is None:
            return f"`{note['item']}` is not a refusing stub in its owner file"
        if evidence != stub[0]:
            return f"the refusal for `{note['item']}` is in `{stub[0]}`"
        if not token(new, stub[1]):
            return f"the refusal for `{note['item']}` does not name `{new}`"
        return None
    if evidence not in _owners(category, note["item"]):
        return f"a {category} refusal is in one of: " + ", ".join(f"`{o}`" for o in _owners(category, note["item"]))
    text = (root / evidence).read_text(encoding="utf-8")
    for message in _refusals(evidence, text):
        if token(old, message) and token(new, message):
            return None
    return f"`{evidence}` has no refusal line naming `{old}` and `{new}`"


def release_notes(root: Path) -> dict[tuple[str, str], re.Match[str]]:
    path = root / RELEASE_NOTES
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    return {(note["category"], note["item"]): note for note in NOTE.finditer(text)}


def load_snapshot(root: Path) -> dict[str, dict[str, list[str]]]:
    path = root / SNAPSHOT
    data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {"current": {}, "removed": {}}
    return {part: {category: data[part].get(category, []) for category in CATEGORIES}
            for part in ("current", "removed")}


def _problems(root: Path, current: Surface) -> list[tuple[bool, str]]:
    """(blocks a refresh, fixed message) for each difference between the code and the snapshot."""
    snapshot = load_snapshot(root)
    notes = release_notes(root)
    problems: list[tuple[bool, str]] = []
    for category in CATEGORIES:
        now, before = set(current[category]), set(snapshot["current"][category])
        problems += [(False, ADDED.format(category=category, item=item)) for item in sorted(now - before)]
        for item in sorted(before - now):
            note = notes.get((category, item))
            if note is None or migration_problem(root, note, current) is not None:
                problems.append((True, REMOVED.format(category=category, item=item)))
            else:
                problems.append((False, UNREFRESHED.format(category=category, item=item)))
        for item in sorted(set(snapshot["removed"][category]) - now):
            note = notes.get((category, item))
            reason = "no `- removed` line" if note is None else migration_problem(root, note, current)
            if reason:
                problems.append((True, BROKEN.format(category=category, item=item, reason=reason)))
    return problems


def compare(root: Path = ROOT) -> list[str]:
    """Fixed-message problems between the code and the snapshot; empty means equal."""
    return [message for _blocking, message in _problems(root, derive(root))]


def write(root: Path = ROOT) -> list[str]:
    """Refresh the snapshot; refuse (and write nothing) while a removal lacks its migration and note."""
    current = derive(root)
    blocking = [message for blocks, message in _problems(root, current) if blocks]
    if blocking:
        return blocking
    snapshot = load_snapshot(root)
    removed = {category: sorted((set(snapshot["removed"][category]) | set(snapshot["current"][category]))
                                - set(current[category])) for category in CATEGORIES}
    document = {
        "_about": ("The upstream/gap extension surface (ADR-0009 section 9), derived by "
                   "scripts/extension_surface.py. Do not edit by hand; refresh: " + REFRESH),
        "current": dict(current),
        "removed": removed,
    }
    (root / SNAPSHOT).write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    return []


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--write", action="store_true", help="refresh the committed snapshot")
    args = parser.parse_args(argv)
    problems = write() if args.write else compare()
    for problem in problems:
        print(problem, file=sys.stderr)
    if not problems and args.write:
        print(f"wrote {SNAPSHOT}")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
