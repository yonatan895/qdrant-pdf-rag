"""Egress fence rendering/install, probe helpers, and no-userns seccomp for agents_vm.py."""
from __future__ import annotations

import json
import os
import pwd
import subprocess
from pathlib import Path

from .config import (
    CLONE_NEWUSER,
    CONTAINER,
    DROPIN,
    ENOSYS,
    EPERM,
    NFT_FENCE_CHAIN,
    NFT_FILE,
    NFT_TABLE,
    SECCOMP_DEFAULTS,
    SECCOMP_FILE,
    SECCOMP_GATED,
    SECCOMP_ROOT,
    Refused,
    Site,
)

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

