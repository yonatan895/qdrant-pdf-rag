"""Container argument builders, preflight, and hc config quieting for agents_vm.py."""
from __future__ import annotations

import contextlib
import errno
import math
import os
import stat
from pathlib import Path
from typing import Any

from .config import (
    ACKS_FILE,
    ACKS_MOUNT,
    ADVISOR,
    ADVISOR_CPUS,
    ADVISOR_LLM,
    ADVISOR_LLM_CPUS,
    ADVISOR_LLM_MIB,
    ADVISOR_LLM_PIDS,
    ADVISOR_LLM_SPOOL,
    ADVISOR_MIB,
    ADVISOR_NOTES,
    ADVISOR_PIDS,
    ADVISOR_STATE,
    BROKER,
    BROKER_CA,
    BROKER_CPUS,
    BROKER_MIB,
    BROKER_PIDS,
    CONTAINER,
    CONTROLLER,
    CONTROLLER_CPUS,
    CONTROLLER_GROUPS,
    CONTROLLER_HOME,
    CONTROLLER_MIB,
    CONTROLLER_PIDS,
    CONTROLLER_USER,
    DELEGATED,
    GITLAB_SECRET,
    HC_CONFIG,
    HC_DIR,
    HC_FIX,
    HC_MAX_BYTES,
    HC_MAX_NOTES_LINES,
    HC_NOTES,
    HC_QUIET,
    HC_SOCKET,
    LIMIT_CPUS,
    LIMIT_MIB,
    NOTES_MOUNT,
    REQUEST_CPUS,
    REQUEST_MIB,
    RUN_USER,
    SECRETS,
    USERNS,
    Refused,
    Site,
)
from .fence import agents_uid, seccomp_arg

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


def _toml_same(value: object) -> object:
    """A comparable form of a parsed TOML value: tables by key, and nan equal to nan."""
    if isinstance(value, dict):
        return ("table", tuple(sorted((key, _toml_same(item)) for key, item in value.items())))
    if isinstance(value, list):
        return ("array", tuple(_toml_same(item) for item in value))
    if isinstance(value, float) and math.isnan(value):
        return ("nan",)
    return (type(value).__name__, value)


def _toml_table(text: str, parser: Any) -> dict | None:
    try:
        return parser.loads(text)
    except (ValueError, RecursionError):  # TOMLDecodeError is a ValueError; so is an integer over the digit limit
        return None


def _hc_quieted(old: str, parser: Any) -> str:
    """old with hc's top-level notes set to false and every other value unchanged, or Refused.

    Decided from the parsed tables, never from the text alone: a candidate is accepted only when
    tomllib.loads(candidate) equals {**tomllib.loads(old), "notes": False} (nan equal to nan). A file without
    a top-level notes key is only prefixed. A file with one gets the prefix and loses one line that looks
    like a notes key; each such line is tried in turn, so a line inside a multiline string or after a
    multi-line array is never mistaken for the key. Before python 3.11 (no tomllib) only an absent file or
    the file this writes is accepted."""
    if parser is None:
        if old in ("", HC_QUIET):
            return HC_QUIET
        raise Refused("the hc config file under MFR_VM_WORK/home holds settings that this python3 cannot "
                      "check (tomllib needs python 3.11 or later); " + HC_FIX)
    before = _toml_table(old, parser)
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
            after = _toml_table(text, parser)
            if after is not None and _toml_same(after) == want:
                return text
    except RecursionError:
        pass
    raise Refused("the hc config file under MFR_VM_WORK/home sets notes in a form start cannot rewrite; "
                  "set notes = false at its top or remove it (docs/agents-vm.md#run-the-agents-as-agents)")


def quiet_hc(work: Path, parser: Any) -> None:
    """Make `notes = false` hc's top-level notes setting under work/home; keep every other setting.

    Idempotent. Refused with a fixed message, the file untouched, when the file is not a readable regular file,
    is larger than HC_MAX_BYTES, is not valid TOML, or sets notes in a form that a parse of the rewrite does not
    confirm (_hc_quieted); and when a directory or the file cannot be created or written (nothing is left
    staged). No OSError escapes as a traceback.
    The directories under MFR_VM_WORK are writable from the container, so this walks them by directory
    descriptor with O_NOFOLLOW: it runs on the host as the agents user and never writes where a
    symbolic link points; a link at the file itself is replaced, not followed."""
    try:
        _quiet_hc(work, parser)
    except OSError:
        raise Refused("the hc config file under MFR_VM_WORK/home or a directory on its path cannot be written; "
                      + HC_FIX) from None


def _quiet_hc(work: Path, parser: Any) -> None:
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
        text = _hc_quieted(old, parser)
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

