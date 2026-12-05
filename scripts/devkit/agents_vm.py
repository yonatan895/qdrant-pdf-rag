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
import importlib
import importlib.util
import json
import os
import pwd
import shutil
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

try:
    import tomllib
except ImportError:  # python3 before 3.11: quiet_hc then accepts only the file it writes itself
    tomllib = None  # type: ignore[assignment]

if TYPE_CHECKING:
    from ._agents_vm import config as _config
    from ._agents_vm import containers as _containers
    from ._agents_vm import fence as _fence
else:
    def _load_parts():
        if __package__:
            return (
                importlib.import_module("._agents_vm.config", __package__),
                importlib.import_module("._agents_vm.fence", __package__),
                importlib.import_module("._agents_vm.containers", __package__),
            )
        # Isolated-mode (-I) or spec_from_file_location execution: load sibling package by exact path
        # without mutating sys.path.
        pkg_name = "_agents_vm_local"
        pkg_dir = Path(__file__).resolve().parent / "_agents_vm"
        if pkg_name not in sys.modules:
            pkg_spec = importlib.util.spec_from_file_location(
                pkg_name, pkg_dir / "__init__.py", submodule_search_locations=[str(pkg_dir)],
            )
            assert pkg_spec and pkg_spec.loader
            pkg = importlib.util.module_from_spec(pkg_spec)
            sys.modules[pkg_name] = pkg
            pkg_spec.loader.exec_module(pkg)
        loaded = []
        for name in ("config", "fence", "containers"):
            full = f"{pkg_name}.{name}"
            if full not in sys.modules:
                spec = importlib.util.spec_from_file_location(full, pkg_dir / f"{name}.py")
                assert spec and spec.loader
                mod = importlib.util.module_from_spec(spec)
                sys.modules[full] = mod
                spec.loader.exec_module(mod)
            loaded.append(sys.modules[full])
        return tuple(loaded)

    _config, _fence, _containers = _load_parts()

ACKS_FILE = _config.ACKS_FILE
ACKS_MOUNT = _config.ACKS_MOUNT
ADVISOR = _config.ADVISOR
ADVISOR_CPUS = _config.ADVISOR_CPUS
ADVISOR_LLM = _config.ADVISOR_LLM
ADVISOR_LLM_CPUS = _config.ADVISOR_LLM_CPUS
ADVISOR_LLM_MIB = _config.ADVISOR_LLM_MIB
ADVISOR_LLM_PIDS = _config.ADVISOR_LLM_PIDS
ADVISOR_LLM_SPOOL = _config.ADVISOR_LLM_SPOOL
ADVISOR_MIB = _config.ADVISOR_MIB
ADVISOR_NOTES = _config.ADVISOR_NOTES
ADVISOR_PIDS = _config.ADVISOR_PIDS
ADVISOR_STATE = _config.ADVISOR_STATE
ADVISOR_TOOLS = _config.ADVISOR_TOOLS
BLOCKED_LABELS = _config.BLOCKED_LABELS
BROKER = _config.BROKER
BROKER_CA = _config.BROKER_CA
BROKER_CPUS = _config.BROKER_CPUS
BROKER_MIB = _config.BROKER_MIB
BROKER_PIDS = _config.BROKER_PIDS
CLONE_NEWUSER = _config.CLONE_NEWUSER
CONTAINER = _config.CONTAINER
CONTROLLER = _config.CONTROLLER
CONTROLLER_CPUS = _config.CONTROLLER_CPUS
CONTROLLER_GROUPS = _config.CONTROLLER_GROUPS
CONTROLLER_HOME = _config.CONTROLLER_HOME
CONTROLLER_MIB = _config.CONTROLLER_MIB
CONTROLLER_PIDS = _config.CONTROLLER_PIDS
CONTROLLER_UID = _config.CONTROLLER_UID
CONTROLLER_USER = _config.CONTROLLER_USER
DEFAULT_DECISIONS = _config.DEFAULT_DECISIONS
DEFAULT_GATE = _config.DEFAULT_GATE
DEFAULT_SITE_ENV = _config.DEFAULT_SITE_ENV
DEFAULT_TOOL_CPUS = _config.DEFAULT_TOOL_CPUS
DEFAULT_TOOL_MIB = _config.DEFAULT_TOOL_MIB
DELEGATED = _config.DELEGATED
DIGEST = _config.DIGEST
DROPIN = _config.DROPIN
ENOSYS = _config.ENOSYS
EPERM = _config.EPERM
GITLAB_PROJECT = _config.GITLAB_PROJECT
GITLAB_SECRET = _config.GITLAB_SECRET
GITLAB_TARGET = _config.GITLAB_TARGET
HC_CONFIG = _config.HC_CONFIG
HC_DIR = _config.HC_DIR
HC_FIX = _config.HC_FIX
HC_MAX_BYTES = _config.HC_MAX_BYTES
HC_MAX_NOTES_LINES = _config.HC_MAX_NOTES_LINES
HC_NOTES = _config.HC_NOTES
HC_QUIET = _config.HC_QUIET
HC_SOCKET = _config.HC_SOCKET
HOSTNAME = _config.HOSTNAME
IMAGE_REF = _config.IMAGE_REF
KIT_UID = _config.KIT_UID
LABEL = _config.LABEL
LIMIT_CPUS = _config.LIMIT_CPUS
LIMIT_MIB = _config.LIMIT_MIB
MIN_FREE_GIB = _config.MIN_FREE_GIB
MOUNT_PATH = _config.MOUNT_PATH
NFT_FENCE_CHAIN = _config.NFT_FENCE_CHAIN
NFT_FILE = _config.NFT_FILE
NFT_TABLE = _config.NFT_TABLE
NOTES_MOUNT = _config.NOTES_MOUNT
REQUEST_CPUS = _config.REQUEST_CPUS
REQUEST_MIB = _config.REQUEST_MIB
REQUIRED = _config.REQUIRED
RUN_USER = _config.RUN_USER
SECCOMP_DEFAULTS = _config.SECCOMP_DEFAULTS
SECCOMP_FILE = _config.SECCOMP_FILE
SECCOMP_GATED = _config.SECCOMP_GATED
SECCOMP_ROOT = _config.SECCOMP_ROOT
SECRETS = _config.SECRETS
SECRET_NAME = _config.SECRET_NAME
SIDE_TOOLS = _config.SIDE_TOOLS
TERMINAL = _config.TERMINAL
USER = _config.USER
USERNS = _config.USERNS
VOLUME_LABELS = _config.VOLUME_LABELS
Refused = _config.Refused
Site = _config.Site
blocked = _config.blocked
count = _config.count
gitlab_url = _config.gitlab_url
load_site = _config.load_site
networks = _config.networks
on_off = _config.on_off
ports = _config.ports
read_env = _config.read_env

PROBE = _fence.PROBE
admin_run = _fence.admin_run
agents_containers = _fence.agents_containers
agents_uid = _fence.agents_uid
install_fence = _fence.install_fence
live_fence_problems = _fence.live_fence_problems
no_userns_profile = _fence.no_userns_profile
probe_spec = _fence.probe_spec
render_dropin = _fence.render_dropin
render_fence = _fence.render_fence
render_nft = _fence.render_nft
require_agents_user = _fence.require_agents_user
run_probe = _fence.run_probe
seccomp_arg = _fence.seccomp_arg
verdict = _fence.verdict

advisor_args = _containers.advisor_args
broker_args = _containers.broker_args
controller_args = _containers.controller_args
decisions_args = _containers.decisions_args
gate_args = _containers.gate_args
keeper = _containers.keeper
plain_dirs = _containers.plain_dirs
preflight = _containers.preflight
preflight_problems = _containers.preflight_problems
read_only = _containers.read_only
readable_file = _containers.readable_file
relay_args = _containers.relay_args
run_args = _containers.run_args
shared_suffix = _containers.shared_suffix
side_containers = _containers.side_containers


def write_seccomp(site: Site, root: Path | None = None) -> Path:
    return _fence.write_seccomp(site, root or SECCOMP_ROOT)


def quiet_hc(work: Path) -> None:
    _containers.quiet_hc(work, tomllib)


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


def fence_leaks(site: Site) -> list[str]:
    """Labels of the negative controls this uid can reach now, from the host.

    The agents uid cannot read the ruleset (needs CAP_NET_ADMIN), so the fence is checked by its
    effect; valid only because the fence-off proof shows the targets answer without it."""
    spec, _, blocked_labels = probe_spec(site, "host")
    spec = {"connect": [item for item in spec["connect"] if item[0] in blocked_labels]}
    results = run_probe([sys.executable, "-I", "-c", PROBE, json.dumps(spec)])
    return [label for label in blocked_labels if results.get(label, "connected") == "connected"]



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
