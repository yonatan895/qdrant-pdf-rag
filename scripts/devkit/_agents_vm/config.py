"""Site configuration, constants, and validation for scripts/devkit/agents_vm.py."""
from __future__ import annotations

import hashlib
import ipaddress
import os
import re
import urllib.parse
from pathlib import Path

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

MIN_FREE_GIB = 20  # mfr-agent-workers' own default floor for /work; MFR_VM_MIN_FREE_GIB replaces it (2 at least)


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
        # The advisor is on by default; the controller's line about each new note is off by default (the
        # controller reads open notes in the one mfr-notes digest each collect prints); the model stage is off
        # by default until the site's calibration gate record exists (docs/agents-vm.md#advisor).
        self.advisor = on_off(values, "MFR_VM_ADVISOR", "on")
        self.advisor_model = on_off(values, "MFR_VM_ADVISOR_MODEL", "off")
        self.advisor_send = values.get("MFR_VM_ADVISOR_SEND") or "off"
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

