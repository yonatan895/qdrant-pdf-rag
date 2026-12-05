#!/usr/bin/env python3
"""Gap orchestration VM for the dev kit's agents (owner doc: docs/agents-vm.md).

Standard library only, on the VM's python3 (3.9+). Values come from the private site env
file (default /etc/mfr-agents/site.env: KEY=VALUE, never executed, refused inside a git tree).
Subcommands render-fence, install-fence, proof, preflight, start, observe and connect: see the owner doc.
Messages are fixed text plus labels; addresses appear only in the rendered files and --output.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime
import errno
import hashlib
import ipaddress
import json
import math
import os
import pwd
import re
import shutil
import stat
import subprocess
import sys
import urllib.parse
from pathlib import Path

try:
    import tomllib
except ImportError:  # python3 before 3.11: quiet_hc then accepts only the file it writes itself
    tomllib = None  # type: ignore[assignment]

DEFAULT_SITE_ENV = "/etc/mfr-agents/site.env"
CONTAINER = "mfr-agents"
NFT_TABLE = "mfr_agents"
NFT_FENCE_CHAIN = "agents_egress"
NFT_FILE = "mfr-agents.nft"
DROPIN = "50-mfr-agents-egress.conf"
REQUIRED = ("MFR_VM_AGENTS_USER", "MFR_VM_DNS", "MFR_VM_GITLAB", "MFR_VM_GITLAB_PORTS", "MFR_VM_GITLAB_HOST",
            "MFR_VM_LITELLM", "MFR_VM_LITELLM_PORTS", "MFR_VM_LITELLM_BASE_URL", "MFR_VM_LLM_MODEL",
            "MFR_VM_BLOCKED", "MFR_VM_KIT_IMAGE", "MFR_VM_KIT_DIGEST", "MFR_VM_WORK", "MFR_VM_SIDE",
            "MFR_VM_GITLAB_REPO_URL", "MFR_VM_GITLAB_API", "MFR_VM_GITLAB_PROJECT")
# Negative controls the fence must refuse. pasta carries container traffic as the agents uid,
# so the host's loopback and own addresses are among them.
BLOCKED_LABELS = ("qdrant", "agent", "openshift-api", "internet", "host-loopback", "host-address")
# The kit's OpenShift-style arbitrary uid (group 0) lies outside the subuid range; keep-id maps
# the agents user onto it, so the user's files are the container user's without :U.
KIT_UID = 1000770000
USERNS = f"--userns=keep-id:uid={KIT_UID},gid=0"
RUN_USER = f"--user={KIT_UID}:0"
# Controllers the agents user's systemd service must delegate, or --memory, --cpus and
# the pids limit are silently unenforced.
DELEGATED = ("cpu", "memory", "pids")
VOLUME_LABELS = {"Z": ":Z", "z": ":z", "none": ""}
# Agent overhead for 1 controller + 3 workers, measured on a trial VM; the agents' own tools
# come on top (MFR_VM_TOOL_CPUS, MFR_VM_TOOL_MEMORY_MIB).
REQUEST_CPUS, REQUEST_MIB, LIMIT_CPUS, LIMIT_MIB = 2, 2048, 4, 4096
DEFAULT_TOOL_CPUS, DEFAULT_TOOL_MIB = 2, 4096
USER = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
LABEL = re.compile(r"[a-z][a-z0-9-]{0,31}")
HOSTNAME = re.compile(r"(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9-]{0,62})(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}))*")
TERMINAL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,63}")
IMAGE_REF = re.compile(r"[a-z0-9][a-z0-9._/:-]{0,254}")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
# No container the kit starts may create a user namespace: a worker's interpreter can run any command
# the shell policy refused, and a namespace of its own gives it private mounts over /run/secrets and
# its own network namespace (docs/agents-vm.md#container-boundary). Rootless Podman refuses
# --sysctl user.max_user_namespaces, so start derives a seccomp profile from Podman's own default
# (the first of SECCOMP_DEFAULTS) that refuses clone and unshare with CLONE_NEWUSER (EPERM) and
# clone3 (ENOSYS: its flags sit in memory seccomp cannot read; libc falls back to clone). It lives in
# MFR_VM_SIDE, which no container mounts.
SECCOMP_ROOT = Path("/")
SECCOMP_DEFAULTS = ("etc/containers/seccomp.json", "usr/share/containers/seccomp.json")
SECCOMP_FILE = "seccomp-no-userns.json"
SECCOMP_GATED = ("clone", "clone3", "unshare")
CLONE_NEWUSER = 0x10000000
EPERM, ENOSYS = 1, 38
SECRETS = ("mfr-dev-litellm",)  # the separate dev LiteLLM key
# git-credential-store line for the project token: mounted in the broker container only, never
# in mfr-agents, whose shell policy is not a boundary (worker code can read any file there).
GITLAB_SECRET = "mfr-gitlab-credentials"
BROKER = "mfr-gitlab-broker"
# The controller (docs/agents-vm.md#controller-isolation): the person's OpenCode TUI, git and shell run in
# their own container as CONTROLLER_UID, a subuid of the agents user in the same user namespace as
# mfr-agents. Every worker file belongs to the kit uid, another user to the controller: git refuses the
# workers' repositories there, and nothing the controller runs is the workers' to write. Its supplementary
# group 0 (the agents user's group) reads the decisions file and reaches the workers' hc core and the broker.
CONTROLLER = "mfr-controller"
CONTROLLER_UID = 2000
CONTROLLER_USER = f"--user={CONTROLLER_UID}:{CONTROLLER_UID}"
CONTROLLER_GROUPS = "--group-add=0"
CONTROLLER_HOME = "/home/ctl"
CONTROLLER_CPUS, CONTROLLER_MIB, CONTROLLER_PIDS = 2, 2048, 1024
# The workers' hc core listens in MFR_VM_SIDE/hc, not in /work/home's private state directory, so the
# controller can connect through a read-only mount.
HC_DIR = "/run/mfr-hc"
HC_SOCKET = f"{HC_DIR}/hc.sock"
# Tools the side containers run; start refuses an image without them.
SIDE_TOOLS = ("mfr-gitlab-broker", "mfr-gitlab")
BROKER_CPUS, BROKER_MIB, BROKER_PIDS = 1, 512, 256
BROKER_CA = "/etc/mfr-broker/gitlab-ca.pem"
# The advisor container (docs/agents-vm.md#advisor): /work read-only, the notes and its state
# read-write, no GitLab secret, and always --network=none with no LiteLLM key: it parses worker-written
# files. With the model stage on, its model relay (ADVISOR_LLM) alone holds the key and a network; it
# mounts the spool both share and nothing else (no /work).
ADVISOR = "mfr-advisor"
ADVISOR_TOOLS = ("mfr-advisor", "mfr-notes")
ADVISOR_CPUS, ADVISOR_MIB, ADVISOR_PIDS = 1, 1024, 256
ADVISOR_LLM = "mfr-advisor-llm"
ADVISOR_LLM_CPUS, ADVISOR_LLM_MIB, ADVISOR_LLM_PIDS = 1, 256, 64
ADVISOR_LLM_SPOOL = "/srv/mfr-advisor-llm"
# The relay's key: a Podman secret named by MFR_VM_ADVISOR_LLM_SECRET, by default the workers' dev key.
# A key of its own later is that one site line plus the secret.
SECRET_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
# Where the notes appear in mfr-agents (read-only) and in the advisor (read-write).
NOTES_MOUNT, ADVISOR_NOTES, ADVISOR_STATE = "/work/.mfr/notes", "/srv/mfr-notes", "/srv/mfr-advisor"
# Acknowledgements of the advisor's notes: the controller's own volume (MFR_VM_SIDE/acks, chowned to its uid),
# read-only in the advisor and in mfr-agents, where mfr-gitlab mr-draft counts the open notes
# (docs/agents-vm.md#advisor).
ACKS_MOUNT = "/srv/mfr-acks"
ACKS_FILE = f"{ACKS_MOUNT}/acks.jsonl"
GITLAB_TARGET = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
GITLAB_PROJECT = re.compile(r"[0-9]{1,12}|[A-Za-z0-9_][A-Za-z0-9._-]*(?:/[A-Za-z0-9_][A-Za-z0-9._-]*){1,9}")
# The maintainer's standing decisions (docs/agents-vm.md#standing-decisions): outside MFR_VM_WORK,
# mounted read-only at the same path. A path Podman's --volume syntax cannot misread.
DEFAULT_DECISIONS = "/etc/mfr-agents/standing-decisions.md"
# The site's gate record for the advisor's model stage (docs/agents-vm.md#advisor): the admin's file,
# mounted read-only into the advisor at the same path; without it the stage's notes are UNVALIDATED.
DEFAULT_GATE = "/etc/mfr-agents/advisor-gate.json"
MOUNT_PATH = re.compile(r"/[A-Za-z0-9._/-]{1,255}")

# herdr-core's settings under the container's HOME (MFR_VM_WORK/home): notes = false, so hc never
# types into an agent's terminal on its own (no notes to parent agents, no <hc> tags).
HC_CONFIG = (".config", "herdr-core", "config.toml")
HC_NOTES = re.compile(r"""\s*(?:notes|"notes"|'notes')\s*=""")  # a top-level notes line, bare or quoted
HC_QUIET = "notes = false\n"
HC_FIX = "fix or remove it (docs/agents-vm.md#run-the-agents-as-agents)"
HC_MAX_BYTES = 64 * 1024  # hc's config is a few lines; a larger file is refused unread
HC_MAX_NOTES_LINES = 32  # lines that look like a notes key tried in a rewrite; a key after them is refused


class Refused(Exception):
    """A fixed, operator-facing refusal."""


class Site:
    def __init__(self, values: dict[str, str], source: Path) -> None:
        self.source = source
        self.digest = hashlib.sha256(source.read_bytes()).hexdigest()
        self.user = values["MFR_VM_AGENTS_USER"]
        if not USER.fullmatch(self.user) or self.user == "root":
            raise Refused("MFR_VM_AGENTS_USER is not a plain unprivileged user name")
        self.dns = networks(values, "MFR_VM_DNS")
        self.gitlab = networks(values, "MFR_VM_GITLAB")
        self.litellm = networks(values, "MFR_VM_LITELLM")
        self.gitlab_ports = ports(values, "MFR_VM_GITLAB_PORTS")
        self.litellm_ports = ports(values, "MFR_VM_LITELLM_PORTS")
        self.gitlab_host = values["MFR_VM_GITLAB_HOST"]
        if not HOSTNAME.fullmatch(self.gitlab_host):
            raise Refused("MFR_VM_GITLAB_HOST is not a host name")
        self.base_url = values["MFR_VM_LITELLM_BASE_URL"]
        if not re.fullmatch(r"https://[A-Za-z0-9.-]+(:[0-9]{1,5})?(/[A-Za-z0-9._~/-]*)?", self.base_url):
            raise Refused("MFR_VM_LITELLM_BASE_URL is not an https URL")
        self.model = values["MFR_VM_LLM_MODEL"]
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}", self.model):
            raise Refused("MFR_VM_LLM_MODEL is not a plain model name")
        self.blocked = blocked(values["MFR_VM_BLOCKED"])
        self.image = values["MFR_VM_KIT_IMAGE"]
        if not IMAGE_REF.fullmatch(self.image) or "@" in self.image:
            raise Refused("MFR_VM_KIT_IMAGE is not a local image reference (name:tag)")
        self.image_digest = values["MFR_VM_KIT_DIGEST"]
        if not DIGEST.fullmatch(self.image_digest):
            raise Refused("MFR_VM_KIT_DIGEST is not sha256:<64 hex>")
        self.work = Path(values["MFR_VM_WORK"])
        if not self.work.is_absolute():
            raise Refused("MFR_VM_WORK is not an absolute path")
        self.decisions = Path(values.get("MFR_VM_DECISIONS") or DEFAULT_DECISIONS)
        if not MOUNT_PATH.fullmatch(str(self.decisions)) or ".." in self.decisions.parts:
            raise Refused("MFR_VM_DECISIONS is not an absolute path of letters, digits and ._/- only")
        if self.decisions == self.work or self.decisions.is_relative_to(self.work):
            raise Refused("MFR_VM_DECISIONS lies inside MFR_VM_WORK, where the workers can write; keep it "
                          f"outside (for example {DEFAULT_DECISIONS})")
        # Host directory of the side containers' state (run/, broker/): never under /work,
        # which worker code writes.
        self.side = Path(os.path.normpath(values["MFR_VM_SIDE"]))
        work = Path(os.path.normpath(str(self.work)))
        if not self.side.is_absolute():
            raise Refused("MFR_VM_SIDE is not an absolute path")
        if self.side == work or work in self.side.parents or self.side in work.parents:
            raise Refused("MFR_VM_SIDE must lie outside MFR_VM_WORK and must not contain it")
        if self.decisions == self.side or self.decisions.is_relative_to(self.side):
            raise Refused("MFR_VM_DECISIONS lies inside MFR_VM_SIDE, where the containers can write; keep it "
                          f"outside (for example {DEFAULT_DECISIONS})")
        self.gate = Path(values.get("MFR_VM_ADVISOR_GATE") or DEFAULT_GATE)
        if not MOUNT_PATH.fullmatch(str(self.gate)) or ".." in self.gate.parts:
            raise Refused("MFR_VM_ADVISOR_GATE is not an absolute path of letters, digits and ._/- only")
        if any(self.gate == d or self.gate.is_relative_to(d) for d in (self.work, self.side)):
            raise Refused("MFR_VM_ADVISOR_GATE lies inside MFR_VM_WORK or MFR_VM_SIDE, where agents can write; keep "
                          f"it outside (for example {DEFAULT_GATE})")
        self.gitlab_repo_url = gitlab_url(values["MFR_VM_GITLAB_REPO_URL"], self.gitlab_host,
                                          "MFR_VM_GITLAB_REPO_URL")
        self.gitlab_api = gitlab_url(values["MFR_VM_GITLAB_API"], self.gitlab_host, "MFR_VM_GITLAB_API")
        self.gitlab_project = values["MFR_VM_GITLAB_PROJECT"]
        if not GITLAB_PROJECT.fullmatch(self.gitlab_project) or ".." in self.gitlab_project:
            raise Refused("MFR_VM_GITLAB_PROJECT is not a numeric project id or a group/project path")
        # Optional PEM bundle of the site GitLab's private CA, for the broker container only.
        ca = values.get("MFR_VM_GITLAB_CA_FILE") or ""
        self.gitlab_ca = Path(os.path.normpath(ca)) if ca else None
        if self.gitlab_ca is not None:
            # Compared resolved: a leading // (which normpath keeps) or a symlink must not hide
            # that the file lies under one of these directories.
            real_ca, real_work, real_side = (Path(os.path.realpath(p)) for p in (self.gitlab_ca, work, self.side))
            if not self.gitlab_ca.is_absolute() or real_work in real_ca.parents or real_ca == real_work:
                raise Refused("MFR_VM_GITLAB_CA_FILE is not an absolute path outside MFR_VM_WORK")
            # MFR_VM_SIDE/run is mounted in mfr-agents, where worker code writes.
            if real_side in real_ca.parents or real_ca == real_side:
                raise Refused("MFR_VM_GITLAB_CA_FILE must lie outside MFR_VM_SIDE")
        self.gitlab_target = values.get("MFR_VM_GITLAB_TARGET") or "main"
        if (not GITLAB_TARGET.fullmatch(self.gitlab_target) or self.gitlab_target.endswith(".lock")
                or self.gitlab_target.startswith("agents")):
            raise Refused("MFR_VM_GITLAB_TARGET is not a plain branch name outside agents/")
        self.tool_cpus = count(values, "MFR_VM_TOOL_CPUS", DEFAULT_TOOL_CPUS, 64)
        self.tool_mib = count(values, "MFR_VM_TOOL_MEMORY_MIB", DEFAULT_TOOL_MIB, 262144)
        self.ssh_clients = networks(values, "MFR_VM_SSH_CLIENTS", optional=True)
        # Optional: the per-worker wall-clock limit for mfr-agent-workers, which owns the default.
        self.worker_time_limit = values.get("MFR_VM_WORKER_TIME_LIMIT_S") or ""
        if self.worker_time_limit and not (self.worker_time_limit.isdecimal()
                                           and 1 <= int(self.worker_time_limit) <= 86400):
            raise Refused("MFR_VM_WORKER_TIME_LIMIT_S is not a whole number of seconds from 1 to 86400")
        # Optional: how many workers run at once, for mfr-agent-workers, which owns the default.
        # The site file holds MFR_VM_* keys only; the container gets it as MFR_AGENTS_MAX_PARALLEL.
        self.max_parallel = values.get("MFR_VM_MAX_PARALLEL") or ""
        if self.max_parallel and not (self.max_parallel.isdecimal() and 1 <= int(self.max_parallel) <= 64):
            raise Refused("MFR_VM_MAX_PARALLEL is not a whole number from 1 to 64")
        # Optional: raises the free-space floor mfr-agent-workers start keeps on /work (it owns the default).
        self.min_free_gib = values.get("MFR_VM_MIN_FREE_GIB") or ""
        if self.min_free_gib and not (self.min_free_gib.isdecimal() and 2 <= int(self.min_free_gib) <= 1 << 20):
            raise Refused("MFR_VM_MIN_FREE_GIB is not a whole number of GiB from 2 to 1048576")
        label = values.get("MFR_VM_VOLUME_LABEL") or "Z"
        if label not in VOLUME_LABELS:
            raise Refused("MFR_VM_VOLUME_LABEL is Z (SELinux private, the default), z (shared) or none")
        self.volume_suffix = VOLUME_LABELS[label]
        # The advisor and the controller's line about a new note are on by default; the model stage is off by
        # default until the site's calibration gate record exists (docs/agents-vm.md#advisor).
        self.advisor = on_off(values, "MFR_VM_ADVISOR", "on")
        self.advisor_model = on_off(values, "MFR_VM_ADVISOR_MODEL", "off")
        self.advisor_send = values.get("MFR_VM_ADVISOR_SEND") or "controller"
        if self.advisor_send not in ("off", "controller"):
            raise Refused("MFR_VM_ADVISOR_SEND is off or controller")
        self.advisor_controller = values.get("MFR_VM_ADVISOR_CONTROLLER") or "ctl"
        if not TERMINAL.fullmatch(self.advisor_controller) or "/" in self.advisor_controller:
            raise Refused("MFR_VM_ADVISOR_CONTROLLER is not an hc terminal name")
        # The Podman secret the advisor's model relay mounts (docs/agents-vm.md#advisor).
        self.advisor_llm_secret = values.get("MFR_VM_ADVISOR_LLM_SECRET") or SECRETS[0]
        if not SECRET_NAME.fullmatch(self.advisor_llm_secret):
            raise Refused("MFR_VM_ADVISOR_LLM_SECRET is not a Podman secret name")
        if self.advisor_llm_secret == GITLAB_SECRET:
            raise Refused("MFR_VM_ADVISOR_LLM_SECRET names the GitLab token; it names a LiteLLM key")
        loopback = self.blocked["host-loopback"][0]
        if not loopback.is_loopback:
            raise Refused("the host-loopback negative control must be a loopback address (127.0.0.1)")
        allowed = self.dns + self.gitlab + self.litellm
        for label, (address, _) in self.blocked.items():
            if any(address in net for net in allowed):
                raise Refused(f"blocked target {label} lies inside an allowed address: "
                              "its negative control could never fail; fix MFR_VM_BLOCKED or the allow lists")


def gitlab_url(value: str, host: str, key: str) -> str:
    """An https URL on MFR_VM_GITLAB_HOST: the broker pushes and reads nowhere else."""
    parts = urllib.parse.urlsplit(value)
    if (parts.scheme != "https" or (parts.hostname or "").lower() != host.lower() or "@" in parts.netloc
            or parts.query or parts.fragment or not re.fullmatch(r"https://[A-Za-z0-9.:/_~%-]+", value)):
        raise Refused(f"{key} is not an https URL on MFR_VM_GITLAB_HOST (no credentials, query or fragment)")
    return value


def read_env(path: Path) -> dict[str, str]:
    """KEY=VALUE lines, optional matching quotes; never executed by a shell."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise Refused("the site env file is missing or unreadable") from None
    values: dict[str, str] = {}
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not re.fullmatch(r"MFR_VM_[A-Z0-9_]+", key) or key in values:
            raise Refused(f"site env line {number} is not a single MFR_VM_*=value assignment")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        if any(c in value for c in "$`\\;&|<>"):
            raise Refused(f"site env line {number} holds shell syntax; values are literal")
        values[key] = value
    missing = [key for key in REQUIRED if not values.get(key)]
    if missing:
        raise Refused("the site env file has no value for " + ", ".join(missing))
    return values


def load_site(path: Path) -> Site:
    # The site addresses must never be committed: refuse a file inside a git work tree.
    probe = path.resolve().parent
    for parent in (probe, *probe.parents):
        if (parent / ".git").exists():
            raise Refused("the site env file is inside a git work tree; keep it outside git "
                          f"(for example {DEFAULT_SITE_ENV})")
    return Site(read_env(path), path)


def networks(values: dict[str, str], key: str, optional: bool = False) -> list:
    items = values.get(key, "").split()
    if not items and optional:
        return []
    if not items:
        raise Refused(f"{key} names no address")
    out = []
    for item in items:
        try:
            net = ipaddress.ip_network(item, strict=False)
        except ValueError:
            raise Refused(f"{key} holds a value that is not an IP address or CIDR "
                          "(the fence filters by address; resolve names at the site)") from None
        if net.prefixlen < (16 if net.version == 4 else 48):
            raise Refused(f"{key} holds a range broader than /16 (IPv4) or /48 (IPv6)")
        out.append(net)
    return out


def on_off(values: dict[str, str], key: str, default: str) -> bool:
    value = values.get(key) or default
    if value not in ("on", "off"):
        raise Refused(f"{key} is on or off")
    return value == "on"


def ports(values: dict[str, str], key: str) -> list[int]:
    out = []
    for item in values[key].split():
        if not item.isdigit() or not 1 <= int(item) <= 65535:
            raise Refused(f"{key} holds a value that is not a TCP port")
        out.append(int(item))
    return sorted(set(out))


def count(values: dict[str, str], key: str, default: int, limit: int) -> int:
    raw = values.get(key)
    if raw is None or raw == "":
        return default
    if not raw.isdigit() or int(raw) > limit:
        raise Refused(f"{key} is not a whole number up to {limit}")
    return int(raw)


def blocked(raw: str) -> dict[str, tuple]:
    out: dict[str, tuple] = {}
    for item in raw.split():
        label, sep, target = item.partition("=")
        host, colon, port = target.rpartition(":")
        if not sep or not colon or not LABEL.fullmatch(label) or label in out or not port.isdigit():
            raise Refused("MFR_VM_BLOCKED entries are label=address:port, one label each")
        try:
            address = ipaddress.ip_address(host.strip("[]"))
        except ValueError:
            raise Refused("MFR_VM_BLOCKED addresses are IP literals") from None
        if not 1 <= int(port) <= 65535:
            raise Refused("MFR_VM_BLOCKED holds a port outside 1-65535")
        out[label] = (address, int(port))
    missing = [label for label in BLOCKED_LABELS if label not in out]
    if missing:
        raise Refused("MFR_VM_BLOCKED has no negative control for " + ", ".join(missing))
    return out


# --- fence -------------------------------------------------------------------


def agents_uid(site: Site, uid: int | None) -> int:
    if uid is not None:
        return uid
    try:
        return pwd.getpwnam(site.user).pw_uid
    except KeyError:
        raise Refused("the agents user does not exist on this host; create it first") from None


def render_nft(site: Site, uid: int) -> str:
    if uid == 0:
        raise Refused("the agents user must not be root")
    lines = [f"# Egress fence for the agents user (uid {uid}), primary layer.",
             f"# Rendered by scripts/devkit/agents_vm.py from a site env file (sha256 {site.digest}).",
             "# Re-render instead of editing. Loading it replaces the whole table.",
             f"table inet {NFT_TABLE}", f"delete table inet {NFT_TABLE}", f"table inet {NFT_TABLE} {{"]
    sets = (("dns", site.dns), ("gitlab", site.gitlab), ("litellm", site.litellm))
    for name, nets in sets:
        for family, kind in ((4, "ipv4_addr"), (6, "ipv6_addr")):
            members = [str(n) for n in nets if n.version == family]
            if members:
                lines.append(f"    set {name}{family} {{ type {kind}; flags interval; "
                             f"elements = {{ {', '.join(members)} }}; }}")
    # Positive uid match only: socketless packets (IPv6 ND, kernel NFS, WireGuard) cannot match
    # `meta skuid` and must stay in the base chain's accept policy instead of reaching the drop.
    lines += ["    chain output {", "        type filter hook output priority filter; policy accept;",
              f"        meta skuid {uid} jump {NFT_FENCE_CHAIN}", "    }",
              f"    chain {NFT_FENCE_CHAIN} {{",
              # No blanket loopback accept: pasta reaches the host's local services as
              # this uid. A local DNS stub (127.0.0.53) passes only through the DNS set.
              "        ct state established,related accept"]

    def rule(name: str, nets: list, proto: str, port_list: list[int]) -> None:
        for family, match in ((4, "ip"), (6, "ip6")):
            if any(n.version == family for n in nets):
                lines.append(f"        {match} daddr @{name}{family} {proto} dport "
                             f"{{ {', '.join(str(p) for p in port_list)} }} accept")

    rule("dns", site.dns, "udp", [53])
    rule("dns", site.dns, "tcp", [53])
    rule("gitlab", site.gitlab, "tcp", site.gitlab_ports)
    rule("litellm", site.litellm, "tcp", site.litellm_ports)
    lines += ['        counter drop comment "mfr-agents egress fence: not GitLab, LiteLLM or DNS"', "    }", "}", ""]
    return "\n".join(lines)


def render_dropin(site: Site, uid: int) -> str:
    allowed = " ".join(str(n) for n in site.dns + site.gitlab + site.litellm)
    lines = [f"# Egress fence for the agents user (uid {uid}), second layer: cgroup/eBPF",
             "# filtering for every process in the user's slice, Podman's libpod scopes included.",
             f"# Rendered by scripts/devkit/agents_vm.py from a site env file (sha256 {site.digest}).",
             "# localhost: this filter applies in every network namespace of the slice, so without it",
             "# the container's own loopback is cut, and OpenCode's --standalone run reaches its child",
             "# server over 127.0.0.1 there. The host's loopback stays shut by the nftables layer, which",
             "# matches this uid in the host's namespace, where pasta's host-side sockets live.",
             "[Slice]", "IPAddressDeny=any", "IPAddressAllow=localhost", f"IPAddressAllow={allowed}"]
    if site.ssh_clients:
        # Both directions are filtered: admit the viewers' SSH sessions (nftables still refuses
        # agents-owned connections to them).
        lines.append("IPAddressAllow=" + " ".join(str(n) for n in site.ssh_clients))
    return "\n".join(lines) + "\n"


def render_fence(site: Site, uid: int, out: Path) -> list[Path]:
    out.mkdir(parents=True, exist_ok=True)
    nft = out / NFT_FILE
    nft.write_text(render_nft(site, uid), encoding="utf-8")
    dropin = out / f"user-{uid}.slice.d" / DROPIN
    dropin.parent.mkdir(parents=True, exist_ok=True)
    dropin.write_text(render_dropin(site, uid), encoding="utf-8")
    return [nft, dropin]


def admin_run(argv: list[str], after: str = "nothing was changed") -> subprocess.CompletedProcess:
    """One admin tool call; a missing or unrunnable tool is a fixed refusal, never a traceback."""
    try:
        return subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False)
    except OSError:
        raise Refused(f"{argv[0]} is not installed or cannot run; {after}") from None


def live_fence_problems(listing: str, uid: int) -> list[str]:
    """Read-back of `nft -j list table`: the output chain only jumps the agents uid into
    the fence chain, and the fence chain ends in a drop."""
    try:
        items = json.loads(listing)["nftables"]
        chains = {i["chain"]["name"]: i["chain"] for i in items if "chain" in i}
        rules: dict[str, list] = {}
        for item in items:
            if "rule" in item:
                rules.setdefault(item["rule"]["chain"], []).append(item["rule"]["expr"])
    except (ValueError, TypeError, KeyError):
        return ["the listing is not nftables JSON"]
    problems = []
    base = chains.get("output") or {}
    if (base.get("type"), base.get("hook"), base.get("policy")) != ("filter", "output", "accept"):
        problems.append("no output hook chain with policy accept")
    dispatch = [{"match": {"op": "==", "left": {"meta": {"key": "skuid"}}, "right": uid}},
                {"jump": {"target": NFT_FENCE_CHAIN}}]
    if rules.get("output") != [dispatch]:
        problems.append(f"the output chain does not only jump uid {uid} into {NFT_FENCE_CHAIN}")
    fence = rules.get(NFT_FENCE_CHAIN) or [[]]
    if NFT_FENCE_CHAIN not in chains or not any("drop" in expr for expr in fence[-1]):
        problems.append(f"{NFT_FENCE_CHAIN} does not end in a drop")
    return problems


def agents_containers(root: Path, uid: int) -> bool:
    """Whether a Podman container of the agents user runs: each has a conmon monitor
    process of that uid (readable from /proc without privilege)."""
    proc = root / "proc"
    for status in proc.glob("[0-9]*/status") if proc.is_dir() else []:
        try:
            fields = dict(line.split(":", 1) for line in status.read_text(encoding="utf-8").splitlines()
                          if ":" in line)
        except OSError:
            continue  # the process ended meanwhile
        name = fields.get("Name", "").strip()
        real_uid = (fields.get("Uid", "").split() or [""])[0]
        if name in ("conmon", "conmonrs") and real_uid == str(uid):
            return True
    return False


def install_fence(site: Site, uid: int, root: Path, remove: bool) -> None:
    """Converges: installing again replaces the table and rewrites the same files;
    removing again finds no table and no files, which is the state it wants."""
    nft_dir = root / "etc/nftables"
    dropin_dir = root / f"etc/systemd/system/user-{uid}.slice.d"
    if remove:
        # A running container would keep running unfenced: refuse instead.
        if agents_containers(root, uid):
            raise Refused("a Podman container of the agents user is running; stop it first (as agents: "
                          f"podman stop {CONTAINER}), then remove the fence")
        if admin_run(["nft", "delete", "table", "inet", NFT_TABLE]).returncode != 0 and \
                admin_run(["nft", "list", "table", "inet", NFT_TABLE]).returncode == 0:
            raise Refused("nft could not delete the loaded table; nothing else was changed")
        (nft_dir / NFT_FILE).unlink(missing_ok=True)
        (dropin_dir / DROPIN).unlink(missing_ok=True)
    else:
        nft_dir.mkdir(parents=True, exist_ok=True)
        staged = nft_dir / f".{NFT_FILE}.new"
        staged.write_text(render_nft(site, uid), encoding="utf-8")
        try:
            for argv in (["nft", "-c", "-f", str(staged)], ["nft", "-f", str(staged)]):
                if admin_run(argv).returncode != 0:
                    raise Refused("nft refused the rendered table; nothing was changed")
            listed = admin_run(["nft", "-j", "list", "table", "inet", NFT_TABLE])
            problems = live_fence_problems(listed.stdout, uid) if listed.returncode == 0 else ["it is not loaded"]
            if problems:
                raise Refused("the loaded nftables table is not the rendered fence (" + "; ".join(problems) +
                              "); the drop-in was not installed; run install-fence again")
            staged.replace(nft_dir / NFT_FILE)
        finally:
            staged.unlink(missing_ok=True)
        dropin_dir.mkdir(parents=True, exist_ok=True)
        (dropin_dir / DROPIN).write_text(render_dropin(site, uid), encoding="utf-8")
    if admin_run(["systemctl", "daemon-reload"], "check the drop-in by hand").returncode != 0:
        raise Refused("systemctl daemon-reload failed; check the drop-in by hand")


# --- proof -------------------------------------------------------------------

# Runs unchanged on the host's python3 and in the kit image. argv[1] is JSON {connect: [[label,
# host, port], ...], resolve: [label, name]|null, loopback: label|null}; connects run in parallel
# (5 s timeout). loopback is the 127.0.0.1 path OpenCode's --standalone client takes.
PROBE = r"""
import json, socket, sys, threading
spec = json.loads(sys.argv[1])
out = {}
def connect(label, host, port):
    try:
        socket.create_connection((host, port), timeout=5).close()
        out[label] = "connected"
    except OSError as error:
        out[label] = "failed:" + type(error).__name__
threads = [threading.Thread(target=connect, args=item) for item in spec["connect"]]
for thread in threads:
    thread.start()
for thread in threads:
    thread.join()
if spec.get("loopback"):
    try:
        with socket.socket() as server:
            server.settimeout(5)
            server.bind(("127.0.0.1", 0))
            server.listen(1)
            with socket.create_connection(server.getsockname(), timeout=5) as client:
                peer = server.accept()[0]
                with peer:
                    peer.settimeout(5)
                    client.sendall(b"q")
                    peer.sendall(peer.recv(1))
                    ok = client.recv(1) == b"q"
        out[spec["loopback"]] = "connected" if ok else "failed:NoEcho"
    except OSError as error:
        out[spec["loopback"]] = "failed:" + type(error).__name__
if spec.get("resolve"):
    label, name = spec["resolve"]
    try:
        socket.getaddrinfo(name, 443, type=socket.SOCK_STREAM)
        out[label] = "connected"
    except OSError as error:
        out[label] = "failed:" + type(error).__name__
print(json.dumps(out, sort_keys=True))
"""
LOOPBACK_LABEL = "container:loopback"


def probe_spec(site: Site, place: str = "host") -> tuple[dict, list[str], list[str]]:
    """(spec, labels that must connect, labels that must fail with the fence on).

    In a container the host's loopback is host.containers.internal (via pasta), and the
    container's own loopback must work fenced or not (OpenCode's workers use it)."""
    connect = []
    allowed = []
    for name, nets, port_list in (("gitlab", site.gitlab, site.gitlab_ports),
                                  ("litellm", site.litellm, site.litellm_ports)):
        for index, net in enumerate(nets, 1):
            for port in port_list:
                # Labels carry no address: they are printed, the addresses are not.
                label = f"{name}{index}:{port}"
                connect.append([label, str(net.network_address), port])
                allowed.append(label)
    blocked_labels = []
    for label, (address, port) in sorted(site.blocked.items()):
        host = "host.containers.internal" if place == "container" and label == "host-loopback" else str(address)
        connect.append([f"blocked:{label}", host, port])
        blocked_labels.append(f"blocked:{label}")
    allowed.append("dns:resolve")
    spec = {"connect": connect, "resolve": ["dns:resolve", site.gitlab_host], "loopback": None}
    if place == "container":
        spec["loopback"] = LOOPBACK_LABEL
        allowed.append(LOOPBACK_LABEL)
    return spec, allowed, blocked_labels


def verdict(results: dict[str, str], allowed: list[str], blocked_labels: list[str], fence_off: bool) -> list[str]:
    """Problems with one probe run; empty means it passed."""
    problems = []
    missing = [label for label in allowed + blocked_labels if label not in results]
    if missing:
        return ["the probe returned no result for " + ", ".join(missing)]
    for label in allowed:
        if results[label] != "connected":
            problems.append(f"{label} must connect but {results[label]} "
                            "(fence too tight, or a wrong site address)")
    for label in blocked_labels:
        if fence_off and results[label] != "connected":
            problems.append(f"{label} did not connect with the fence off ({results[label]}): this negative "
                            "control cannot prove the fence; give it a target that answers")
        if not fence_off and results[label] == "connected":
            problems.append(f"{label} connected with the fence on: the fence leaks")
    return problems


def run_probe(argv: list[str]) -> dict[str, str]:
    try:
        done = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=300,
                              check=False)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    try:
        data = json.loads(done.stdout.strip().splitlines()[-1]) if done.returncode == 0 and done.stdout else {}
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


def require_agents_user(site: Site, action: str) -> str:
    """The fence matches the agents uid only, so `action` runs as that account or not at all.
    A uid with no passwd entry (the kit's arbitrary uid in a CI job) is not `agents`: fail closed."""
    try:
        me = pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        me = None
    if me != site.user:
        raise Refused(f"run {action} as the agents user: the fence matches that uid only")
    return site.user


def proof(site: Site, fence_off: bool, where: str) -> tuple[int, dict]:
    me = require_agents_user(site, "the proof")
    if where in ("container", "controller", "both"):
        preflight(site)
        write_seccomp(site)
    places = ("host", "container", "controller") if where == "both" else (where,)
    runs: dict[str, dict] = {}
    record: dict[str, object] = {
        "mode": "fence-off" if fence_off else "fenced", "user": me,
        "site_env_sha256": site.digest, "image": site.image, "image_digest": site.image_digest,
        "time": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "runs": runs}
    failed = False
    for place in places:
        spec, allowed, blocked_labels = probe_spec(site, "host" if place == "host" else "container")
        encoded = json.dumps(spec)
        if place == "host":
            argv = [sys.executable, "-I", "-c", PROBE, encoded]
        else:
            # The controller's uid is a subuid, but its traffic, like the workers', leaves through
            # the agents user's pasta: the same fence must hold for it.
            user = [RUN_USER] if place == "container" else [CONTROLLER_USER, CONTROLLER_GROUPS]
            argv = ["podman", "run", "--rm", "--init", "--pull=never", seccomp_arg(site), USERNS, *user, site.image,
                    "python3", "-I", "-c", PROBE, encoded]
        results = run_probe(argv)
        problems = verdict(results, allowed, blocked_labels, fence_off)
        failed = failed or bool(problems)
        runs[place] = {"results": results, "problems": problems,
                                 "verdict": "fail" if problems else "pass"}
        for label in allowed + blocked_labels:
            print(f"proof: {place} {label} {results.get(label, 'no-result')}")
        for problem in problems:
            print(f"proof: {place} FAIL {problem}")
        print(f"proof: {place} {'FAIL' if problems else 'PASS'} ({'fence-off' if fence_off else 'fenced'})")
    return (1 if failed else 0), record


# --- seccomp: no user namespaces ------------------------------------------------


def no_userns_profile(default: object) -> dict:
    """Podman's default profile with clone, clone3 and unshare taken out of every rule and put back
    gated: clone and unshare only without CLONE_NEWUSER (clone's flags are its second argument on
    s390), clone3 never. Everything else the default allows or refuses stays as it is."""
    if not isinstance(default, dict) or not isinstance(default.get("syscalls"), list):
        raise Refused("Podman's default seccomp profile is not a profile; the admin reinstalls containers-common")
    profile = dict(default)
    rules = []
    for rule in default["syscalls"]:
        if not isinstance(rule, dict):
            raise Refused("Podman's default seccomp profile is not a profile; the admin reinstalls containers-common")
        names = rule.get("names") if "names" in rule else [rule.get("name")]
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            raise Refused("Podman's default seccomp profile is not a profile; the admin reinstalls containers-common")
        kept = [n for n in names if n not in SECCOMP_GATED]
        if kept:
            rules.append({**{k: v for k, v in rule.items() if k != "name"}, "names": kept})

    def flag(index: int, value: int) -> list[dict]:
        return [{"index": index, "value": CLONE_NEWUSER, "valueTwo": value, "op": "SCMP_CMP_MASKED_EQ"}]

    s390 = ["s390", "s390x"]
    for names, index, arches in ((["unshare"], 0, {}), (["clone"], 0, {"excludes": {"arches": s390}}),
                                 (["clone"], 1, {"includes": {"arches": s390}})):
        rules.append({"names": names, "action": "SCMP_ACT_ALLOW", "args": flag(index, 0), **arches})
        rules.append({"names": names, "action": "SCMP_ACT_ERRNO", "errnoRet": EPERM,
                      "args": flag(index, CLONE_NEWUSER), **arches})
    rules.append({"names": ["clone3"], "action": "SCMP_ACT_ERRNO", "errnoRet": ENOSYS})
    profile["syscalls"] = rules
    return profile


def write_seccomp(site: Site, root: Path | None = None) -> Path:
    """Write MFR_VM_SIDE/seccomp-no-userns.json from the VM's default profile (an admin override in
    /etc/containers first, as Podman reads it), replacing the file whole. Refused without one."""
    for relative in SECCOMP_DEFAULTS:
        source = (root or SECCOMP_ROOT) / relative
        try:
            text = source.read_text(encoding="utf-8")
        except FileNotFoundError:
            continue
        except (OSError, UnicodeDecodeError):
            raise Refused("Podman's default seccomp profile is unreadable; the admin reinstalls containers-common") \
                from None
        try:
            default = json.loads(text)
        except ValueError:
            raise Refused("Podman's default seccomp profile is not a profile; the admin reinstalls containers-common") \
                from None
        break
    else:
        raise Refused("no default seccomp profile (/usr/share/containers/seccomp.json); the admin installs "
                      "containers-common (docs/agents-vm.md#container-boundary)")
    site.side.mkdir(parents=True, exist_ok=True)
    target = site.side / SECCOMP_FILE
    staged = site.side / (SECCOMP_FILE + ".new")
    staged.write_text(json.dumps(no_userns_profile(default), indent=1) + "\n", encoding="utf-8")
    staged.chmod(0o644)
    os.replace(staged, target)
    return target


def seccomp_arg(site: Site) -> str:
    """Every container the kit starts carries this; write_seccomp makes the file first."""
    return f"--security-opt=seccomp={site.side / SECCOMP_FILE}"


# --- container -----------------------------------------------------------------


def run_args(site: Site) -> list[str]:
    cpus = LIMIT_CPUS + site.tool_cpus
    mib = LIMIT_MIB + site.tool_mib
    argv = ["podman", "run", "-d", "--name", CONTAINER, "--init", "--pull=never",
            f"--cpus={cpus}", f"--memory={mib}m", f"--memory-swap={mib}m",
            f"--memory-reservation={REQUEST_MIB}m", f"--cpu-shares={REQUEST_CPUS * 1024}",
            "--pids-limit=4096", "--cap-drop=all", "--security-opt=no-new-privileges", seccomp_arg(site),
            USERNS, RUN_USER,
            # Shared with the controller (and the advisor), which mount it read-only.
            f"--volume={site.work}:/work{shared_suffix(site)}",
            # The broker's socket and spool, shared with the broker container and the controller.
            f"--volume={site.side / 'run'}:/run/mfr{shared_suffix(site)}",
            # The workers' hc core socket, which the controller reaches read-only.
            f"--volume={site.side / 'hc'}:{HC_DIR}{shared_suffix(site)}", f"--env=HC_SOCKET={HC_SOCKET}",
            "--env=HOME=/work/home",
            # No OpenShift credentials anywhere on this path: the image's oc/kubectl find none.
            "--env=KUBECONFIG=/dev/null",
            f"--env=MFR_LLM_BASE_URL={site.base_url}", f"--env=MFR_LLM_MODEL={site.model}"]
    if site.worker_time_limit:
        argv.append(f"--env=MFR_AGENT_TIME_LIMIT_S={site.worker_time_limit}")
    if site.max_parallel:
        argv.append(f"--env=MFR_AGENTS_MAX_PARALLEL={site.max_parallel}")
    if site.min_free_gib:
        argv.append(f"--env=MFR_AGENT_MIN_FREE_GIB={site.min_free_gib}")
    if site.advisor:
        # The advisor's notes, read-only inside the worktree mount, and the controller's acknowledgements,
        # read-only: a worker's draft merge request counts only the notes still open, and no worker can ack.
        argv += [f"--volume={site.side / 'notes'}:{NOTES_MOUNT}{read_only(shared_suffix(site))}",
                 f"--volume={site.side / 'acks'}:{ACKS_MOUNT}{read_only(shared_suffix(site))}",
                 f"--env=MFR_NOTES_ACKS={ACKS_FILE}"]
    argv += [f"--secret={name}" for name in SECRETS]
    return argv


def keeper(umask: str, relay: bool = False) -> list[str]:
    """A container's main program: keep an hc core running with the container's environment (hc server
    status starts one when none answers). In mfr-agents umask 002 makes the core's sockets group-writable,
    so the controller's group 0 can connect; nothing else there is that group's but the kit uid's. With
    relay (the controller, MFR_VM_ADVISOR_SEND=controller) each pass also types the line about each new
    advisor note into the controller's own terminal (mfr-notes relay)."""
    step = " mfr-notes relay >/dev/null 2>&1;" if relay else ""
    loop = (f"umask {umask}; while :; do hc server status >/dev/null 2>&1 || hc server start >/dev/null 2>&1;"
            f"{step} sleep 10; done")
    return ["sh", "-c", loop]


def decisions_args(site: Site) -> list[str]:
    """The read-only mount of the standing-decisions file and its path for the tools, or nothing
    when the file does not exist. No SELinux relabel: the file is the admin's, not the agents'.
    A single-file bind mount keeps the inode it found, so the file is edited in place."""
    path = site.decisions
    try:
        mode = path.stat().st_mode
    except FileNotFoundError:
        return []
    except OSError:
        raise Refused("the agents user cannot reach MFR_VM_DECISIONS; the admin keeps it in a directory "
                      "agents can search") from None
    if not stat.S_ISREG(mode):
        raise Refused("MFR_VM_DECISIONS is not a regular file")
    if not os.access(path, os.R_OK):
        raise Refused("the agents user cannot read MFR_VM_DECISIONS; the admin gives it root:agents 0640")
    return [f"--volume={path}:{path}:ro", f"--env=MFR_DECISIONS_FILE={path}"]


def gate_args(site: Site) -> list[str]:
    """The read-only mount of the advisor's gate record and its path, or nothing when the file does not
    exist (the model stage's notes are then UNVALIDATED). Like the decisions file, the admin's own."""
    path = site.gate
    try:
        mode = path.stat().st_mode
    except FileNotFoundError:
        return []
    except OSError:
        raise Refused("the agents user cannot reach MFR_VM_ADVISOR_GATE; the admin keeps it in a directory "
                      "agents can search") from None
    if not stat.S_ISREG(mode) or not os.access(path, os.R_OK):
        raise Refused("MFR_VM_ADVISOR_GATE is not a regular file the agents user can read; the admin gives it "
                      "root:agents 0640")
    return [f"--volume={path}:{path}:ro", f"--env=MFR_ADVISOR_GATE_FILE={path}"]


def shared_suffix(site: Site) -> str:
    """A directory two containers mount needs the shared label: with :Z each container's
    private label would lock the other out."""
    return "" if site.volume_suffix == "" else ":z"


def read_only(suffix: str) -> str:
    return ":ro" + ("," + suffix[1:] if suffix else "")


def advisor_args(site: Site, decisions: list[str], model: bool | None = None) -> list[str]:
    """The advisor: /work read-only, the notes and its state read-write, the standing decisions and the
    gate record read-only, no GitLab secret, and always no network and no key: it parses worker-written
    files. With the model stage on (model, default site.advisor_model) it shares only the relay's spool
    (relay_args), which posts its requests, and is told the model's name so the gate record can be
    matched against it. The workers' hc core socket is a file (read-only here), so the labels need no
    network. It never reaches the controller's core: with MFR_VM_ADVISOR_SEND=controller the controller
    types the line itself
    (docs/agents-vm.md#controller-isolation)."""
    on = site.advisor_model if model is None else model
    stage = ["--env=MFR_ADVISOR_MODEL=on",
             f"--volume={site.side / 'advisor-llm'}:{ADVISOR_LLM_SPOOL}{shared_suffix(site)}",
             f"--env=MFR_ADVISOR_LLM_SPOOL={ADVISOR_LLM_SPOOL}", f"--env=MFR_LLM_MODEL={site.model}"] \
        if on else ["--env=MFR_ADVISOR_MODEL=off"]
    return ["podman", "run", "-d", "--name", ADVISOR, "--init", "--pull=never", "--restart=on-failure",
            f"--cpus={ADVISOR_CPUS}", f"--memory={ADVISOR_MIB}m", f"--memory-swap={ADVISOR_MIB}m",
            f"--pids-limit={ADVISOR_PIDS}", "--cap-drop=all", "--security-opt=no-new-privileges",
            seccomp_arg(site), USERNS, RUN_USER,
            f"--volume={site.work}:/work{read_only(shared_suffix(site))}",
            f"--volume={site.side / 'notes'}:{ADVISOR_NOTES}{shared_suffix(site)}",
            f"--volume={site.side / 'advisor'}:{ADVISOR_STATE}{site.volume_suffix}",
            f"--volume={site.side / 'hc'}:{HC_DIR}{read_only(shared_suffix(site))}",
            f"--volume={site.side / 'acks'}:{ACKS_MOUNT}{read_only(shared_suffix(site))}",
            *decisions, *gate_args(site),
            f"--env=HOME={ADVISOR_STATE}/home", "--env=KUBECONFIG=/dev/null",
            f"--env=MFR_ADVISOR_NOTES={ADVISOR_NOTES}", f"--env=MFR_ADVISOR_STATE={ADVISOR_STATE}",
            f"--env=MFR_ADVISOR_HC_SOCKET={HC_SOCKET}", f"--env=MFR_ADVISOR_ACKS={ACKS_FILE}",
            "--env=MFR_ADVISOR_SEND=off", "--network=none",
            *stage, site.image, ADVISOR, "watch"]


def relay_args(site: Site) -> list[str]:
    """The advisor's model relay (mfr-advisor-llm): the one advisor container with a LiteLLM key and a
    network. It mounts the spool it shares with the advisor and nothing else: no /work, no notes, no
    decisions, no GitLab secret. The URL and model are the site's; the request files give only the
    messages. It shares the agents uid, so the egress fence (GitLab, LiteLLM, DNS) bounds its network;
    that it posts only to MFR_VM_LITELLM_BASE_URL is its own code's guarantee."""
    return ["podman", "run", "-d", "--name", ADVISOR_LLM, "--init", "--pull=never", "--restart=on-failure",
            f"--cpus={ADVISOR_LLM_CPUS}", f"--memory={ADVISOR_LLM_MIB}m", f"--memory-swap={ADVISOR_LLM_MIB}m",
            f"--pids-limit={ADVISOR_LLM_PIDS}", "--cap-drop=all", "--security-opt=no-new-privileges",
            seccomp_arg(site), USERNS, RUN_USER, "--read-only",
            f"--volume={site.side / 'advisor-llm'}:{ADVISOR_LLM_SPOOL}{shared_suffix(site)}",
            "--env=HOME=/tmp", "--env=KUBECONFIG=/dev/null",
            f"--env=MFR_ADVISOR_LLM_SPOOL={ADVISOR_LLM_SPOOL}",
            f"--env=MFR_LLM_BASE_URL={site.base_url}", f"--env=MFR_LLM_MODEL={site.model}",
            f"--env=MFR_ADVISOR_LLM_KEY_FILE=/run/secrets/{site.advisor_llm_secret}",
            f"--secret={site.advisor_llm_secret}", site.image, ADVISOR_LLM]


def broker_args(site: Site) -> list[str]:
    """The container that alone holds the GitLab token: no /work, no LiteLLM key."""
    ca = []
    if site.gitlab_ca is not None:
        # Read-only; the shared label when labels are on, so the file is relabelled, never made private.
        ca = [f"--volume={site.gitlab_ca}:{BROKER_CA}:ro{',z' if site.volume_suffix else ''}",
              f"--env=MFR_GL_CA_FILE={BROKER_CA}"]
    return ["podman", "run", "-d", "--name", BROKER, "--init", "--pull=never", "--restart=on-failure",
            f"--cpus={BROKER_CPUS}", f"--memory={BROKER_MIB}m", f"--memory-swap={BROKER_MIB}m",
            f"--pids-limit={BROKER_PIDS}", "--cap-drop=all", "--security-opt=no-new-privileges",
            seccomp_arg(site), USERNS, RUN_USER,
            f"--volume={site.side / 'run'}:/run/mfr{shared_suffix(site)}",
            f"--volume={site.side / 'broker'}:/srv/mfr-broker{site.volume_suffix}",
            "--env=HOME=/srv/mfr-broker/home", "--env=KUBECONFIG=/dev/null",
            f"--env=MFR_GL_REPO_URL={site.gitlab_repo_url}", f"--env=MFR_GL_API={site.gitlab_api}",
            f"--env=MFR_GL_PROJECT={site.gitlab_project}", f"--env=MFR_GL_TARGET={site.gitlab_target}",
            f"--env=MFR_GL_HOST={site.gitlab_host}", *ca, f"--secret={GITLAB_SECRET}",
            site.image, BROKER]


def controller_args(site: Site) -> list[str]:
    """The controller's container: its own uid and HOME (MFR_VM_SIDE/controller, chowned to that uid by
    :U), the workers' trees and hc socket read-only, the broker socket, the dev LiteLLM key and no
    GitLab token. Its egress leaves through the agents user's pasta, so the fence applies."""
    ro = read_only(shared_suffix(site))
    home = ":U" + (f",{site.volume_suffix.lstrip(':')}" if site.volume_suffix else "")
    argv = ["podman", "run", "-d", "--name", CONTROLLER, "--init", "--pull=never",
            f"--cpus={CONTROLLER_CPUS}", f"--memory={CONTROLLER_MIB}m", f"--memory-swap={CONTROLLER_MIB}m",
            f"--pids-limit={CONTROLLER_PIDS}", "--cap-drop=all", "--security-opt=no-new-privileges",
            seccomp_arg(site), USERNS, CONTROLLER_USER, CONTROLLER_GROUPS,
            f"--volume={site.side / 'controller'}:{CONTROLLER_HOME}{home}",
            f"--volume={site.work}:/work{ro}",
            f"--volume={site.side / 'hc'}:{HC_DIR}{ro}",
            f"--volume={site.side / 'run'}:/run/mfr{shared_suffix(site)}",
            f"--env=HOME={CONTROLLER_HOME}", "--env=KUBECONFIG=/dev/null",
            f"--env=MFR_WORKERS_HC_SOCKET={HC_SOCKET}", f"--env=MFR_LEDGER_DIR={CONTROLLER_HOME}/ledger",
            f"--env=MFR_LLM_BASE_URL={site.base_url}", f"--env=MFR_LLM_MODEL={site.model}"]
    if site.advisor:
        # The advisor's notes, read-only, where mfr-agents has them; the line about a new note is typed
        # into the controller's terminal by the controller itself (keeper, mfr-notes relay).
        shared = shared_suffix(site).lstrip(":")
        argv += [f"--volume={site.side / 'notes'}:{NOTES_MOUNT}{ro}",
                 f"--volume={site.side / 'acks'}:{ACKS_MOUNT}:U" + (f",{shared}" if shared else ""),
                 f"--env=MFR_NOTES_ACKS={ACKS_FILE}",
                 f"--env=MFR_ADVISOR_SEND={site.advisor_send}",
                 f"--env=MFR_ADVISOR_CONTROLLER={site.advisor_controller}"]
    return argv + [f"--secret={name}" for name in SECRETS]


def readable_file(path: Path) -> bool:
    try:
        if not stat.S_ISREG(os.stat(path).st_mode):
            return False
        with open(path, "rb") as handle:
            handle.read(1)
    except OSError:
        return False
    return True


def side_containers(site: Site, gitlab_secret: bool, decisions: list[str] | None = None,
                    relay_secret: bool = True) -> list[tuple[str, list[str]]]:
    """(name, full podman argv) of each side container, started before mfr-agents
    (docs/agents-vm.md#side-containers). The model relay starts before the advisor, and only with the
    model stage on and its secret present (relay_secret); without the secret the stage stays off."""
    containers = []
    if gitlab_secret:
        containers.append((BROKER, broker_args(site)))
    if site.advisor:
        model = site.advisor_model and relay_secret
        if model:
            containers.append((ADVISOR_LLM, relay_args(site)))
        containers.append((ADVISOR, advisor_args(site, decisions or [], model)))
    return containers


def plain_dirs(root: Path, names: tuple[str, ...]) -> None:
    """Create root/names... without following a link: the tree under MFR_VM_WORK is the workers'."""
    fds = [os.open(root, os.O_RDONLY | os.O_DIRECTORY)]
    try:
        for name in names:
            with contextlib.suppress(FileExistsError):
                os.mkdir(name, 0o755, dir_fd=fds[-1])
            try:
                fds.append(os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fds[-1]))
            except OSError as error:
                raise Refused("the notes mount point MFR_VM_WORK/.mfr/notes is not a plain directory; remove it "
                              "(docs/agents-vm.md#advisor)") from error
    finally:
        for fd in fds:
            os.close(fd)


def preflight_problems(site: Site, root: Path = Path("/"), uid: int | None = None) -> list[str]:
    """What rootless Podman needs on the VM before the agents run."""
    if uid is None:
        uid = agents_uid(site, None)
    problems = []
    for name in ("subuid", "subgid"):
        ranges = []
        path = root / "etc" / name
        for line in path.read_text(encoding="utf-8").splitlines() if path.is_file() else []:
            fields = line.strip().split(":")
            if len(fields) == 3 and fields[0] in (site.user, str(uid)) and fields[2].isdigit():
                ranges.append(int(fields[2]))
        if not ranges or max(ranges) < 65536:
            problems.append(f"/etc/{name} gives {site.user} no range of at least 65536 ids "
                            f"(admin: usermod --add-{name}s START-END {site.user})")
    if not (root / "sys/fs/cgroup/cgroup.controllers").is_file():
        problems.append("the host does not run cgroups v2; rootless Podman cannot enforce the limits")
    service = root / f"sys/fs/cgroup/user.slice/user-{uid}.slice/user@{uid}.service/cgroup.controllers"
    have = set(service.read_text(encoding="utf-8").split()) if service.is_file() else set()
    missing = [c for c in DELEGATED if c not in have]
    if missing:
        problems.append(f"user@{uid}.service does not delegate {' '.join(missing)}: --memory, --cpus and the pids "
                        "limit would be silently unenforced (admin: a Delegate=cpu memory pids drop-in for "
                        "user@.service, then log in again)")
    if not (root / "var/lib/systemd/linger" / site.user).exists():
        problems.append(f"linger is off for {site.user}: the container would stop at logout "
                        f"(admin: loginctl enable-linger {site.user})")
    return problems


def preflight(site: Site, root: Path = Path("/"), uid: int | None = None) -> None:
    problems = preflight_problems(site, root, uid)
    if problems:
        raise Refused("preflight failed: " + "; ".join(problems))


def fence_leaks(site: Site) -> list[str]:
    """Labels of the negative controls this uid can reach now, from the host.

    The agents uid cannot read the ruleset (needs CAP_NET_ADMIN), so the fence is checked by its
    effect; valid only because the fence-off proof shows the targets answer without it."""
    spec, _, blocked_labels = probe_spec(site, "host")
    spec = {"connect": [item for item in spec["connect"] if item[0] in blocked_labels]}
    results = run_probe([sys.executable, "-I", "-c", PROBE, json.dumps(spec)])
    return [label for label in blocked_labels if results.get(label, "connected") == "connected"]


def _toml_same(value: object) -> object:
    """A comparable form of a parsed TOML value: tables by key, and nan equal to nan."""
    if isinstance(value, dict):
        return ("table", tuple(sorted((key, _toml_same(item)) for key, item in value.items())))
    if isinstance(value, list):
        return ("array", tuple(_toml_same(item) for item in value))
    if isinstance(value, float) and math.isnan(value):
        return ("nan",)
    return (type(value).__name__, value)


def _toml_table(text: str) -> dict | None:
    try:
        return tomllib.loads(text)
    except (ValueError, RecursionError):  # TOMLDecodeError is a ValueError; so is an integer over the digit limit
        return None


def _hc_quieted(old: str) -> str:
    """old with hc's top-level notes set to false and every other value unchanged, or Refused.

    Decided from the parsed tables, never from the text alone: a candidate is accepted only when
    tomllib.loads(candidate) equals {**tomllib.loads(old), "notes": False} (nan equal to nan). A file without
    a top-level notes key is only prefixed. A file with one gets the prefix and loses one line that looks
    like a notes key; each such line is tried in turn, so a line inside a multiline string or after a
    multi-line array is never mistaken for the key. Before python 3.11 (no tomllib) only an absent file or
    the file this writes is accepted."""
    if tomllib is None:
        if old in ("", HC_QUIET):
            return HC_QUIET
        raise Refused("the hc config file under MFR_VM_WORK/home holds settings that this python3 cannot "
                      "check (tomllib needs python 3.11 or later); " + HC_FIX)
    before = _toml_table(old)
    if before is None:
        raise Refused("the hc config file under MFR_VM_WORK/home is not valid TOML; " + HC_FIX) from None
    if before.get("notes") is False:
        return old
    if "notes" in before:
        lines = old.splitlines()
        found = [i for i, line in enumerate(lines) if HC_NOTES.match(line)][:HC_MAX_NOTES_LINES]
        candidates = ["\n".join([HC_QUIET.rstrip("\n"), *lines[:i], *lines[i + 1:]]) + "\n" for i in found]
    else:
        candidates = [HC_QUIET + old + ("\n" if old and not old.endswith("\n") else "")]
    try:
        want = _toml_same({**before, "notes": False})
        for text in candidates:
            after = _toml_table(text)
            if after is not None and _toml_same(after) == want:
                return text
    except RecursionError:
        pass
    raise Refused("the hc config file under MFR_VM_WORK/home sets notes in a form start cannot rewrite; "
                  "set notes = false at its top or remove it (docs/agents-vm.md#run-the-agents-as-agents)")


def quiet_hc(work: Path) -> None:
    """Make `notes = false` hc's top-level notes setting under work/home; keep every other setting.

    Idempotent. Refused with a fixed message, the file untouched, when the file is not a readable regular file,
    is larger than HC_MAX_BYTES, is not valid TOML, or sets notes in a form that a parse of the rewrite does not
    confirm (_hc_quieted); and when a directory or the file cannot be created or written (nothing is left
    staged). No OSError escapes as a traceback.
    The directories under MFR_VM_WORK are writable from the container, so this walks them by directory
    descriptor with O_NOFOLLOW: it runs on the host as the agents user and never writes where a
    symbolic link points; a link at the file itself is replaced, not followed."""
    try:
        _quiet_hc(work)
    except OSError:
        raise Refused("the hc config file under MFR_VM_WORK/home or a directory on its path cannot be written; "
                      + HC_FIX) from None


def _quiet_hc(work: Path) -> None:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fds = [os.open(work, os.O_RDONLY | os.O_DIRECTORY)]
    try:
        for name in ("home", *HC_CONFIG[:-1]):
            with contextlib.suppress(FileExistsError):
                os.mkdir(name, dir_fd=fds[-1])
            try:
                fds.append(os.open(name, flags, dir_fd=fds[-1]))
            except OSError as error:
                raise Refused("the hc config path under MFR_VM_WORK/home is not a plain directory; remove "
                              "it (docs/agents-vm.md#run-the-agents-as-agents)") from error
        here, name = fds[-1], HC_CONFIG[-1]
        try:
            # O_NONBLOCK: a FIFO planted there opens at once instead of waiting for a writer.
            current = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=here)
        except FileNotFoundError:
            old = ""
        except OSError as error:
            if error.errno != errno.ELOOP:  # unreadable, or a socket (ENXIO)
                raise Refused("the hc config file under MFR_VM_WORK/home is not a readable regular file; "
                              + HC_FIX) from None
            old = ""  # a link: replaced below, never followed
        else:
            try:
                if not stat.S_ISREG(os.fstat(current).st_mode):
                    raise Refused("the hc config file under MFR_VM_WORK/home is not a readable regular file; "
                                  + HC_FIX)
                with os.fdopen(current, "rb", closefd=False) as stream:
                    raw = stream.read(HC_MAX_BYTES + 1)  # bounded: a larger file is never read whole
                if len(raw) > HC_MAX_BYTES:
                    raise Refused(f"the hc config file under MFR_VM_WORK/home is larger than {HC_MAX_BYTES // 1024} "
                                  "KiB; " + HC_FIX)
            finally:
                os.close(current)
            try:
                old = raw.decode("utf-8")
            except UnicodeDecodeError:
                raise Refused("the hc config file under MFR_VM_WORK/home is not valid TOML; " + HC_FIX) from None
        text = _hc_quieted(old)
        if old == text:
            return
        if len(text.encode("utf-8")) > HC_MAX_BYTES:  # the next start would refuse its own rewrite
            raise Refused(f"the hc config file under MFR_VM_WORK/home is larger than {HC_MAX_BYTES // 1024} "
                          "KiB; " + HC_FIX)
        staged = name + ".mfr-new"
        with contextlib.suppress(FileNotFoundError):
            os.unlink(staged, dir_fd=here)
        out = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=here)
        try:
            with os.fdopen(out, "w", encoding="utf-8") as stream:
                stream.write(text)
            os.replace(staged, name, src_dir_fd=here, dst_dir_fd=here)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(staged, dir_fd=here)
            raise
    finally:
        for fd in fds:
            os.close(fd)


MIN_FREE_GIB = 20  # mfr-agent-workers' own default floor for /work; MFR_VM_MIN_FREE_GIB replaces it (2 at least)


def free_floor_gib(site: Site) -> int:
    """The free space start keeps: the site's MFR_VM_MIN_FREE_GIB (checked at load), else 20 GiB."""
    return int(site.min_free_gib or MIN_FREE_GIB)


def free_bytes(path: Path) -> int:
    """Free bytes an unprivileged writer may use on the filesystem holding path (or its nearest parent)."""
    while not path.exists() and path != path.parent:
        path = path.parent
    stat = os.statvfs(path)
    return stat.f_bavail * stat.f_frsize


def disk_problems(site: Site, graph_root: str) -> list[str]:
    """The host directories the containers grow under that have less free than the floor: the workers'
    /work, the side containers' state, and Podman's image store (old kit images stay there)."""
    floor = free_floor_gib(site) << 30
    places = [("MFR_VM_WORK", site.work), ("MFR_VM_SIDE", site.side)]
    if graph_root.startswith("/"):
        places.append(("Podman's image store", Path(graph_root)))
    low = []
    for label, path in places:
        with contextlib.suppress(OSError):
            if free_bytes(path) < floor:
                low.append(label)
    return low


def start(site: Site) -> int:
    preflight(site)
    require_agents_user(site, "start")
    if os.environ.get("KUBECONFIG") or (Path.home() / ".kube").exists():
        raise Refused("this account holds OpenShift credentials (KUBECONFIG or ~/.kube); the agents "
                      "user must have none (docs/agents-vm.md#accounts)")
    if shutil.which("podman") is None:
        raise Refused("podman is not on PATH; the VM runs the kit under rootless Podman")
    leaks = fence_leaks(site)
    if leaks:
        raise Refused("the egress fence is not in force for this user: " + ", ".join(leaks) +
                      " connected (or gave no result); the admin runs install-fence "
                      "(docs/agents-vm.md#egress-fence-as-the-admin)")

    def podman(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["podman", *args], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              check=False)

    low = disk_problems(site, podman("info", "--format", "{{.Store.GraphRoot}}").stdout.strip())
    if low:
        floor = free_floor_gib(site)
        raise Refused(f"under {floor} GiB free for " + ", ".join(low) + "; prune finished workers "
                      "(mfr-agent-workers prune), remove old kit images or free space; no container was started")
    inspected = podman("image", "inspect", "--format", "{{.Digest}}", site.image)
    if inspected.returncode != 0 or inspected.stdout.strip() != site.image_digest:
        raise Refused("MFR_VM_KIT_IMAGE is not loaded at MFR_VM_KIT_DIGEST; load the kit image first "
                      "(docs/agents-vm.md#load-the-kit-image)")
    for name in SECRETS:
        if podman("secret", "exists", name).returncode != 0:
            raise Refused(f"the Podman secret {name} does not exist; create it from the dev LiteLLM key file")
    if site.gitlab_ca is not None and not readable_file(site.gitlab_ca):
        raise Refused("MFR_VM_GITLAB_CA_FILE is missing, unreadable or not a regular file; give the PEM "
                      "bundle of the site GitLab's CA (docs/agents-vm.md#site-inputs)")
    mount = decisions_args(site)
    if not mount:
        print("start: standing-decisions=absent (no file at MFR_VM_DECISIONS); the workers start without one")
    probe = " && ".join(f"command -v {tool} >/dev/null" for tool in SIDE_TOOLS)
    write_seccomp(site)
    if podman("run", "--rm", "--pull=never", "--network=none", seccomp_arg(site), USERNS, RUN_USER, site.image,
              "sh", "-c", probe).returncode != 0:
        raise Refused("the kit image lacks mfr-gitlab-broker or mfr-gitlab; load a kit built from this "
                      "release (docs/agents-vm.md#load-the-kit-image)")
    if site.advisor:
        probe = " && ".join(f"command -v {tool} >/dev/null" for tool in ADVISOR_TOOLS)
        if podman("run", "--rm", "--pull=never", "--network=none", seccomp_arg(site), USERNS, RUN_USER,
                  site.image, "sh", "-c", probe).returncode != 0:
            raise Refused("the kit image lacks mfr-advisor or mfr-notes; load a kit built from this release, or "
                          "set MFR_VM_ADVISOR=off (docs/agents-vm.md#load-the-kit-image)")
    relay_secret = True
    if site.advisor and site.advisor_model:
        if podman("run", "--rm", "--pull=never", "--network=none", seccomp_arg(site), USERNS, RUN_USER,
                  site.image, "sh", "-c", f"command -v {ADVISOR_LLM} >/dev/null").returncode != 0:
            raise Refused("the kit image lacks mfr-advisor-llm; load a kit built from this release, or set "
                          "MFR_VM_ADVISOR_MODEL=off (docs/agents-vm.md#load-the-kit-image)")
        relay_secret = podman("secret", "exists", site.advisor_llm_secret).returncode == 0
        if not relay_secret:
            print(f"start: advisor-model=unconfigured (no Podman secret {site.advisor_llm_secret}, "
                  "MFR_VM_ADVISOR_LLM_SECRET); the advisor runs its mechanical checks only")
    gitlab_secret = podman("secret", "exists", GITLAB_SECRET).returncode == 0
    if not gitlab_secret:
        print(f"agents-vm: the Podman secret {GITLAB_SECRET} does not exist: the GitLab broker does not "
              "start and mfr-gitlab answers GL020 (docs/agents-vm.md#gitlab-broker)", file=sys.stderr)
    # quiet_hc creates work/home itself, by descriptor: a link the workers left there is refused, not followed.
    for directory in (site.side / "run", site.side / "broker" / "home", site.side / "hc", site.side / "controller",
                      site.side / "notes", site.side / "acks", site.side / "advisor" / "home",
                      site.side / "advisor-llm", site.work):
        directory.mkdir(parents=True, exist_ok=True)
    (site.side / "hc").chmod(0o770)  # the kit uid and group 0 (the controller); no one else
    quiet_hc(site.work)
    if site.advisor:
        plain_dirs(site.work, (".mfr", "notes"))
    for _, argv in side_containers(site, gitlab_secret, mount, relay_secret):
        done = subprocess.run(argv, stdin=subprocess.DEVNULL, check=False)
        if done.returncode != 0:
            return done.returncode
    for argv in ([*run_args(site), *mount, site.image, *keeper("002")],
                 [*controller_args(site), *mount, site.image,
                  *keeper("022", relay=site.advisor and site.advisor_send == "controller")]):
        done = subprocess.run(argv, stdin=subprocess.DEVNULL, check=False)
        if done.returncode != 0:
            return done.returncode
    return 0


def observe() -> int:
    """Forced command of a view-only key: never a shell, never typing into a terminal. It runs
    mfr-agent-workers observe in the controller's container (its uid is not the workers', so no worker
    can reach the process that filters what the viewer's terminal receives)."""
    requested = os.environ.get("SSH_ORIGINAL_COMMAND", "").strip()
    name = requested.removeprefix("controller/")
    if requested and not (TERMINAL.fullmatch(name) and ".." not in name
                          and (name == requested or "/" not in name)):
        print("observe: name one terminal (for example w-1) or nothing to list them", file=sys.stderr)
        return 2
    # Rootless Podman finds containers via HOME and XDG_RUNTIME_DIR: keep the account's own
    # (sshd sets HOME; a uid with no passwd entry keeps whatever it has).
    env = dict(os.environ)
    if "HOME" not in env:
        with contextlib.suppress(KeyError):
            env["HOME"] = pwd.getpwuid(os.getuid()).pw_dir
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    argv = ["podman", "exec", CONTROLLER, "mfr-agent-workers", "observe"] if not requested else \
        ["podman", "exec", "-it", CONTROLLER, "mfr-agent-workers", "observe", requested]
    os.execvpe(argv[0], argv, env)
    return 127  # not reached


CONNECT = {"workers": CONTAINER, "ctl": CONTROLLER}  # a connect key's role: the container whose core it reaches
CONNECT_PATH = "/usr/local/bin:/usr/bin:/bin"  # only when the login gave no PATH


def connect(role: str) -> int:
    """Forced command of a full-control key (one herdr-app machine row per role): runs exactly
    podman exec -i <container> hc connect, so hc's API flows over the SSH session's stdin and stdout. The
    role comes from the key's own authorized_keys line; SSH_ORIGINAL_COMMAND and any further argument (hc
    appends its own sh -c or cmd /d /c line) are ignored. Podman gets the login's HOME, XDG_RUNTIME_DIR and
    PATH and nothing else, so no variable the client sends can point it at other containers or settings.
    Nothing is printed on stdout (it is the protocol channel) and nothing is logged."""
    container = CONNECT.get(role)
    if container is None:
        print("connect: name workers or ctl", file=sys.stderr)
        return 2
    env = {"PATH": os.environ.get("PATH") or CONNECT_PATH,
           "XDG_RUNTIME_DIR": os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"}
    home = os.environ.get("HOME")
    if not home:
        with contextlib.suppress(KeyError):
            home = pwd.getpwuid(os.getuid()).pw_dir
    if home:
        env["HOME"] = home
    argv = ["podman", "exec", "-i", container, "hc", "connect"]
    try:
        os.execvpe(argv[0], argv, env)
    except OSError:
        print("connect: podman could not be started", file=sys.stderr)
    return 127


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["connect"]:
        # Before argparse: hc's appended line (sh -c ..., --help) is never parsed, and a bad role is never echoed.
        return connect(argv[1] if len(argv) > 1 else "")
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("render-fence", "install-fence", "proof", "start", "preflight"):
        p = sub.add_parser(name)
        p.add_argument("--site-env", type=Path, default=Path(DEFAULT_SITE_ENV))
        if name in ("render-fence", "install-fence", "preflight"):
            p.add_argument("--uid", type=int)
        if name == "preflight":
            p.add_argument("--root", type=Path, default=Path("/"))
        if name == "render-fence":
            p.add_argument("--out", type=Path, required=True)
        if name == "install-fence":
            p.add_argument("--root", type=Path, default=Path("/"))
            p.add_argument("--remove", action="store_true")
        if name == "proof":
            p.add_argument("--fence-off", action="store_true")
            p.add_argument("--where", choices=("host", "container", "controller", "both"), default="both")
            p.add_argument("--output", type=Path)
    sub.add_parser("observe")
    sub.add_parser("connect", help="workers or ctl: hc connect in that container (a full-control key's command)")
    args = parser.parse_args(argv)
    try:
        if args.command == "observe":
            return observe()
        site = load_site(args.site_env)
        if args.command == "render-fence":
            for path in render_fence(site, agents_uid(site, args.uid), args.out):
                print(f"render-fence: wrote {path}")
            return 0
        if args.command == "install-fence":
            install_fence(site, agents_uid(site, args.uid), args.root, args.remove)
            print("install-fence: " + ("removed the fence" if args.remove else "loaded the fence"))
            return 0
        if args.command == "preflight":
            preflight(site, args.root, args.uid)
            print("preflight: subuid/subgid, cgroups v2, delegation of cpu memory pids and linger are in place")
            return 0
        if args.command == "proof":
            rc, record = proof(site, args.fence_off, args.where)
            if args.output:
                args.output.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            return rc
        return start(site)
    except Refused as error:
        print(f"agents-vm: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
