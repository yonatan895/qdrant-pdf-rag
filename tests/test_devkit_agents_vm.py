"""Gap orchestration VM (scripts/devkit/agents_vm.py): site config, fence, proof, seccomp, containers, viewer."""

import json
import os
import pwd
import re
import shutil
import socket
import stat
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from scripts.devkit import agents_vm as vm

from tests.helpers_airgap import REPO
from tests.helpers_devkit_kit import _gate, _listen, _load_workers, adv

# --- gap orchestration VM: egress fence, proof, container ---------------------------

# Documentation-only addresses (RFC 5737): never a site's.
SITE_ENV = """\
# test site inputs
MFR_VM_AGENTS_USER=agents
MFR_VM_DNS=192.0.2.53
MFR_VM_GITLAB=192.0.2.10
MFR_VM_GITLAB_PORTS=443 22
MFR_VM_GITLAB_HOST=gitlab.site.example
MFR_VM_LITELLM="198.51.100.0/28"
MFR_VM_LITELLM_PORTS=443
MFR_VM_LITELLM_BASE_URL=https://litellm.site.example/v1
MFR_VM_LLM_MODEL=site-reasoning
MFR_VM_BLOCKED=qdrant=203.0.113.6:6333 agent=203.0.113.7:8000 openshift-api=203.0.113.8:6443 internet=203.0.113.9:443 host-loopback=127.0.0.1:22 host-address=192.0.2.99:22
MFR_VM_KIT_IMAGE=localhost/qdrant-pdf-rag-devkit:testkey
MFR_VM_KIT_DIGEST=sha256:%s
MFR_VM_WORK=/home/agents/work
MFR_VM_SIDE=/home/agents/side
MFR_VM_GITLAB_REPO_URL=https://gitlab.site.example/group/project.git
MFR_VM_GITLAB_API=https://gitlab.site.example/api/v4
MFR_VM_GITLAB_PROJECT=group/project
""" % ("ab" * 32)


def _site(tmp_path, text=SITE_ENV, **override):
    lines = [line for line in text.splitlines() if line.split("=", 1)[0] not in override]
    lines += [f"{k}={v}" for k, v in override.items()]
    path = tmp_path / "site.env"
    path.write_text("\n".join(lines) + "\n")
    return path


def _agents_account(monkeypatch):
    """Account name for MFR_VM_AGENTS_USER. A kit CI job runs as an arbitrary uid with no
    passwd entry, and the workers' container gives that uid a numeric name (the uid itself);
    either way give it an entry Site accepts, as the VM's agents user has."""
    try:
        name = pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        name = None
    if name is not None and vm.USER.fullmatch(name) and name != "root":
        return name
    entry = pwd.struct_passwd(("agents", "x", os.getuid(), os.getgid(), "", "/nonexistent", "/sbin/nologin"))
    real = pwd.getpwuid
    monkeypatch.setattr(pwd, "getpwuid", lambda uid: entry if uid == os.getuid() else real(uid))
    return "agents"


@pytest.mark.parametrize("name", ["1000770000", "root", "Agents", None, "kit_user"])
def test_the_agents_account_fixture_gives_every_uid_a_name_start_accepts(tmp_path, monkeypatch, name):
    real = pwd.getpwuid

    def entry(uid):
        if uid != os.getuid():
            return real(uid)
        if name is None:
            raise KeyError(f"getpwuid(): uid not found: {uid}")
        return pwd.struct_passwd((name, "x", uid, os.getgid(), "", "/work", "/bin/sh"))

    monkeypatch.setattr(pwd, "getpwuid", entry)
    account = _agents_account(monkeypatch)
    # A plain name is kept; a numeric, root, upper-case or missing one becomes the stub entry.
    assert account == ("kit_user" if name == "kit_user" else "agents")
    assert pwd.getpwuid(os.getuid()).pw_name == account
    assert vm.load_site(_site(tmp_path, MFR_VM_AGENTS_USER=account)).user == account


def _no_passwd_entry(monkeypatch):
    """Simulate the kit's passwd-less CI uid."""
    def missing(uid):
        raise KeyError(f"getpwuid(): uid not found: {uid}")
    monkeypatch.setattr(pwd, "getpwuid", missing)


def test_fence_renders_an_skuid_allow_list_then_drop_and_the_slice_second_layer(tmp_path):
    out = tmp_path / "fence"
    done = vm.main(["render-fence", "--site-env", str(_site(tmp_path)), "--uid", "1500", "--out", str(out)])
    assert done == 0
    nft = (out / "mfr-agents.nft").read_text()
    def chain(name):
        body = nft.split(f"chain {name} {{", 1)[1].split("\n    }", 1)[0]
        return [line.strip() for line in body.splitlines() if line.strip()]

    # Only a positive uid match enters the fence: a packet with no socket
    # owner (IPv6 neighbour discovery, kernel NFS/iSCSI/WireGuard sockets) cannot match
    # `meta skuid`, so it must fall to the base chain's accept, never to the drop.
    assert chain("output") == [
        "type filter hook output priority filter; policy accept;",
        "meta skuid 1500 jump agents_egress",
    ]
    assert chain("agents_egress") == [
        "ct state established,related accept",
        "ip daddr @dns4 udp dport { 53 } accept",
        "ip daddr @dns4 tcp dport { 53 } accept",
        "ip daddr @gitlab4 tcp dport { 22, 443 } accept",
        "ip daddr @litellm4 tcp dport { 443 } accept",
        'counter drop comment "mfr-agents egress fence: not GitLab, LiteLLM or DNS"',
    ]
    assert "skuid !=" not in nft and nft.count("meta skuid") == 1
    assert "elements = { 192.0.2.53/32 }" in nft and "elements = { 198.51.100.0/28 }" in nft
    # The negative controls are never allowed, nor is loopback: pasta reaches host-local
    # services as the agents uid, so no blanket `oifname "lo" accept`.
    assert "203.0.113." not in nft and "127.0.0.1" not in nft and '"lo"' not in nft
    assert nft.startswith("# Egress fence") and "table inet mfr_agents\ndelete table inet mfr_agents\n" in nft
    dropin = (out / "user-1500.slice.d/50-mfr-agents-egress.conf").read_text().splitlines()
    # The slice layer is cgroup eBPF over every netns of the slice: without localhost it cuts
    # the container loopback OpenCode's --standalone client needs (nftables keeps the host's shut).
    assert dropin[dropin.index("[Slice]"):] == [
        "[Slice]", "IPAddressDeny=any", "IPAddressAllow=localhost",
        "IPAddressAllow=192.0.2.53/32 192.0.2.10/32 198.51.100.0/28"]


@pytest.mark.parametrize("override, message", [
    ({"MFR_VM_GITLAB": "gitlab.site.example"}, "MFR_VM_GITLAB holds a value that is not an IP address or CIDR"),
    ({"MFR_VM_LITELLM": "0.0.0.0/0"}, "MFR_VM_LITELLM holds a range broader than /16"),
    ({"MFR_VM_BLOCKED": "qdrant=198.51.100.3:6333 agent=203.0.113.7:8000 openshift-api=203.0.113.8:6443 "
                        "internet=203.0.113.9:443 host-loopback=127.0.0.1:22 host-address=192.0.2.99:22"},
     "blocked target qdrant lies inside an allowed address: its negative control could never fail"),
    ({"MFR_VM_BLOCKED": "qdrant=203.0.113.6:6333 agent=203.0.113.7:8000"},
     "MFR_VM_BLOCKED has no negative control for openshift-api, internet, host-loopback, host-address"),
    ({"MFR_VM_BLOCKED": "qdrant=203.0.113.6:6333 agent=203.0.113.7:8000 openshift-api=203.0.113.8:6443 "
                        "internet=203.0.113.9:443 host-loopback=192.0.2.98:22 host-address=192.0.2.99:22"},
     "the host-loopback negative control must be a loopback address"),
    ({"MFR_VM_VOLUME_LABEL": "U"}, "MFR_VM_VOLUME_LABEL is Z (SELinux private, the default), z (shared) or none"),
    ({"MFR_VM_AGENTS_USER": "root"}, "MFR_VM_AGENTS_USER is not a plain unprivileged user name"),
    ({"MFR_VM_DNS": "$(id)"}, "site env line"),
    ({"MFR_VM_KIT_DIGEST": ""}, "the site env file has no value for MFR_VM_KIT_DIGEST"),
])
def test_fence_refuses_unsafe_or_unprovable_site_inputs(tmp_path, capsys, override, message):
    out = tmp_path / "fence"
    assert vm.main(["render-fence", "--site-env", str(_site(tmp_path, **override)), "--uid", "1500",
                    "--out", str(out)]) == 2
    assert capsys.readouterr().err.startswith(f"agents-vm: {message}")
    assert not out.exists()


def test_site_env_inside_a_git_work_tree_is_refused(tmp_path, capsys):
    (tmp_path / ".git").mkdir()
    (tmp_path / "private").mkdir()
    path = tmp_path / "private/site.env"
    path.write_text(SITE_ENV)
    assert vm.main(["render-fence", "--site-env", str(path), "--uid", "1500", "--out", str(tmp_path / "f")]) == 2
    assert "inside a git work tree" in capsys.readouterr().err


def _nft_listing(uid: int, *, op: str = "==", verdict: str = "jump") -> str:
    """`nft -j list table inet mfr_agents` as nftables 1.1.6 prints the loaded fence."""
    dispatch = {"jump": {"target": "agents_egress"}} if verdict == "jump" else {"accept": None}
    items = [
        {"metainfo": {"version": "1.1.6", "json_schema_version": 1}},
        {"table": {"family": "inet", "name": "mfr_agents", "handle": 5}},
        {"chain": {"family": "inet", "table": "mfr_agents", "name": "output", "handle": 1, "type": "filter",
                   "hook": "output", "prio": 0, "policy": "accept"}},
        {"chain": {"family": "inet", "table": "mfr_agents", "name": "agents_egress", "handle": 2}},
        {"rule": {"family": "inet", "table": "mfr_agents", "chain": "output", "handle": 4, "expr": [
            {"match": {"op": op, "left": {"meta": {"key": "skuid"}}, "right": uid}}, dispatch]}},
        {"rule": {"family": "inet", "table": "mfr_agents", "chain": "agents_egress", "handle": 7, "expr": [
            {"counter": {"packets": 0, "bytes": 0}}, {"drop": None}]}},
    ]
    return json.dumps({"nftables": items})


@pytest.fixture
def fence_host(tmp_path, monkeypatch):
    """A stateful fake nft (the table is loaded or not) and systemctl, logging each call."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    ctx = {"log": tmp_path / "calls.log", "loaded": tmp_path / "nft.loaded", "listing": tmp_path / "nft.json",
           "root": tmp_path / "root", "site": _site(tmp_path), "bin": bin_dir}
    (bin_dir / "nft").write_text(f"""#!/bin/sh
echo "nft $*" >> "{ctx['log']}"
case "$1" in
  -c) exit ${{NFT_RC:-0}} ;;
  -f) [ "${{NFT_RC:-0}}" = 0 ] || exit 1; touch "{ctx['loaded']}"; exit 0 ;;
  -j) [ -f "{ctx['loaded']}" ] || exit 1; cat "{ctx['listing']}"; exit 0 ;;
  list) [ -f "{ctx['loaded']}" ] ;;
  delete) [ -f "{ctx['loaded']}" ] || exit 1; rm "{ctx['loaded']}" ;;
  *) exit 64 ;;
esac
""")
    (bin_dir / "systemctl").write_text(f'#!/bin/sh\necho "systemctl $*" >> "{ctx["log"]}"\n')
    for tool in ("nft", "systemctl"):
        (bin_dir / tool).chmod(0o755)
    ctx["listing"].write_text(_nft_listing(1500))
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    return ctx


def _fence(ctx, *extra: str) -> int:
    return vm.main(["install-fence", "--site-env", str(ctx["site"]), "--uid", "1500", "--root", str(ctx["root"]),
                    *extra])


def _calls(ctx) -> list[str]:
    lines = ctx["log"].read_text().splitlines() if ctx["log"].exists() else []
    ctx["log"].unlink(missing_ok=True)
    return lines


def test_install_fence_checks_before_loading_and_removes_for_the_negative_control(fence_host, monkeypatch):
    ctx = fence_host
    root = ctx["root"]
    nft_file = root / "etc/nftables/mfr-agents.nft"
    dropin = root / "etc/systemd/system/user-1500.slice.d/50-mfr-agents-egress.conf"
    assert _fence(ctx) == 0
    staged = root / "etc/nftables/.mfr-agents.nft.new"
    # Check, load, then read the live table back before anything else is installed.
    assert _calls(ctx) == [f"nft -c -f {staged}", f"nft -f {staged}", "nft -j list table inet mfr_agents",
                           "systemctl daemon-reload"]
    assert nft_file.read_text().count("meta skuid 1500 jump agents_egress") == 1
    assert dropin.is_file() and not staged.exists()
    installed = (nft_file.read_bytes(), dropin.read_bytes())
    # Installing again converges on the same files and the same live table.
    assert _fence(ctx) == 0 and (nft_file.read_bytes(), dropin.read_bytes()) == installed
    assert ctx["loaded"].exists() and not staged.exists()
    _calls(ctx)
    monkeypatch.setenv("NFT_RC", "1")
    nft_file.write_text("previous\n")
    assert _fence(ctx) == 2
    assert nft_file.read_text() == "previous\n" and not staged.exists()
    monkeypatch.delenv("NFT_RC")
    _calls(ctx)
    assert _fence(ctx, "--remove") == 0
    assert _calls(ctx) == ["nft delete table inet mfr_agents", "systemctl daemon-reload"]
    assert not nft_file.exists() and not dropin.exists() and not ctx["loaded"].exists()
    # Removing again converges: no table to delete is the state remove wants.
    assert _fence(ctx, "--remove") == 0
    assert _calls(ctx) == ["nft delete table inet mfr_agents", "nft list table inet mfr_agents",
                           "systemctl daemon-reload"]
    # The next ordinary operation after removal: the fence installs again.
    assert _fence(ctx) == 0 and ctx["loaded"].exists() and nft_file.read_bytes() == installed[0]


def test_install_fence_without_nft_refuses_cleanly_and_changes_nothing(fence_host, capsys):
    ctx = fence_host
    (ctx["bin"] / "nft").unlink()
    root = ctx["root"]
    assert _fence(ctx) == 2
    assert capsys.readouterr().err == "agents-vm: nft is not installed or cannot run; nothing was changed\n"
    assert not (root / "etc/nftables/.mfr-agents.nft.new").exists()
    assert not (root / "etc/nftables/mfr-agents.nft").exists()
    assert not (root / "etc/systemd/system/user-1500.slice.d/50-mfr-agents-egress.conf").exists()
    assert _calls(ctx) == []
    # --remove cannot tell whether a table is still loaded: it refuses and keeps the files.
    dropin = root / "etc/systemd/system/user-1500.slice.d/50-mfr-agents-egress.conf"
    dropin.parent.mkdir(parents=True)
    dropin.write_text("kept\n")
    assert _fence(ctx, "--remove") == 2
    assert capsys.readouterr().err == "agents-vm: nft is not installed or cannot run; nothing was changed\n"
    assert dropin.read_text() == "kept\n" and _calls(ctx) == []


@pytest.mark.parametrize("listing", [
    _nft_listing(1500, op="!=", verdict="accept"),  # socket-less packets reach the drop
    _nft_listing(1501),                              # another uid
    "not json",
], ids=["skuid-not-equal-accept", "another-uid", "unreadable"])
def test_install_fence_refuses_a_live_table_that_does_not_dispatch_only_the_agents_uid(fence_host, capsys, listing):
    ctx = fence_host
    ctx["listing"].write_text(listing)
    assert _fence(ctx) == 2
    assert capsys.readouterr().err.startswith("agents-vm: the loaded nftables table is not the rendered fence")
    # Nothing past the failed read-back: no drop-in, no daemon-reload.
    assert not (ctx["root"] / "etc/systemd/system/user-1500.slice.d/50-mfr-agents-egress.conf").exists()
    assert _calls(ctx)[-1] == "nft -j list table inet mfr_agents"


def test_remove_refuses_while_an_agents_container_runs(fence_host, capsys):
    ctx = fence_host
    assert _fence(ctx) == 0
    _calls(ctx)
    proc = ctx["root"] / "proc"
    for pid, name, uid in (("41", "conmon", 1600), ("42", "sshd", 1500), ("43", "conmon", 1500)):
        (proc / pid).mkdir(parents=True)
        (proc / pid / "status").write_text(f"Name:\t{name}\nState:\tS (sleeping)\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\n")
    assert _fence(ctx, "--remove") == 2
    assert capsys.readouterr().err.startswith(
        "agents-vm: a Podman container of the agents user is running; stop it first")
    # The fence stays whole: the container would otherwise run unfenced.
    assert _calls(ctx) == [] and ctx["loaded"].exists()
    assert (ctx["root"] / "etc/nftables/mfr-agents.nft").exists()
    shutil.rmtree(proc / "43")
    assert _fence(ctx, "--remove") == 0 and not ctx["loaded"].exists()


def _results(allowed, blocked, ok_allowed=True, ok_blocked=False):
    out = {label: "connected" if ok_allowed else "failed:TimeoutError" for label in allowed}
    out.update({label: "connected" if ok_blocked else "failed:TimeoutError" for label in blocked})
    return out


def test_proof_verdict_needs_the_allow_list_open_and_every_negative_control_shut(tmp_path):
    site = vm.load_site(_site(tmp_path))
    spec, allowed, blocked = vm.probe_spec(site)
    assert allowed == ["gitlab1:22", "gitlab1:443", "litellm1:443", "dns:resolve"]
    assert blocked == ["blocked:agent", "blocked:host-address", "blocked:host-loopback", "blocked:internet",
                       "blocked:openshift-api", "blocked:qdrant"]
    assert spec["resolve"] == ["dns:resolve", "gitlab.site.example"]
    targets = {label: host for label, host, _ in spec["connect"]}
    assert targets["blocked:host-loopback"] == "127.0.0.1"
    # Inside a container 127.0.0.1 is the container itself: the host's loopback is
    # reached through pasta as host.containers.internal, so that is the probe there.
    inside = {label: host for label, host, _ in vm.probe_spec(site, "container")[0]["connect"]}
    assert inside["blocked:host-loopback"] == "host.containers.internal"
    assert {k: v for k, v in inside.items() if k != "blocked:host-loopback"} == {
        k: v for k, v in targets.items() if k != "blocked:host-loopback"}
    assert vm.verdict(_results(allowed, blocked), allowed, blocked, fence_off=False) == []
    leak = _results(allowed, blocked)
    leak["blocked:openshift-api"] = "connected"
    assert vm.verdict(leak, allowed, blocked, fence_off=False) == [
        "blocked:openshift-api connected with the fence on: the fence leaks"]
    tight = _results(allowed, blocked)
    tight["litellm1:443"] = "failed:ConnectionRefusedError"
    assert vm.verdict(tight, allowed, blocked, fence_off=False)[0].startswith("litellm1:443 must connect")
    # Fence off: the same negative controls must connect, or they prove nothing.
    assert vm.verdict(_results(allowed, blocked, ok_blocked=True), allowed, blocked, fence_off=True) == []
    assert vm.verdict(_results(allowed, blocked), allowed, blocked, fence_off=True)[0].startswith(
        "blocked:agent did not connect with the fence off")
    assert vm.verdict({}, allowed, blocked, fence_off=False)[0].startswith("the probe returned no result")


def test_proof_probes_real_sockets_and_fails_on_a_reachable_negative_control(tmp_path, capsys, monkeypatch):
    """Host run on loopback: GitLab and LiteLLM on 127.0.0.1, negative controls on 127.0.0.2;
    then one control listens and the same proof must fail."""
    gitlab, litellm = _listen("127.0.0.1"), _listen("127.0.0.1")
    shut = [_listen("127.0.0.2") for _ in range(6)]
    ports = [s.getsockname()[1] for s in shut]
    for s in shut:
        s.close()
    blocked_env = " ".join(f"{label}=127.0.0.2:{port}"
                           for label, port in zip(("qdrant", "agent", "openshift-api", "internet", "host-loopback",
                                                   "host-address"), ports, strict=True))
    env = _site(tmp_path, MFR_VM_AGENTS_USER=_agents_account(monkeypatch), MFR_VM_DNS="127.0.0.53",
                MFR_VM_GITLAB="127.0.0.1", MFR_VM_GITLAB_PORTS=str(gitlab.getsockname()[1]),
                MFR_VM_GITLAB_HOST="localhost", MFR_VM_LITELLM="127.0.0.1",
                MFR_VM_LITELLM_PORTS=str(litellm.getsockname()[1]), MFR_VM_BLOCKED=blocked_env,
                MFR_VM_GITLAB_REPO_URL="https://localhost/group/project.git",
                MFR_VM_GITLAB_API="https://localhost/api/v4")
    try:
        record = tmp_path / "proof.json"
        assert vm.main(["proof", "--site-env", str(env), "--where", "host", "--output", str(record)]) == 0
        printed = capsys.readouterr().out
        assert printed.splitlines()[-1] == "proof: host PASS (fenced)"
        assert "127.0.0" not in printed  # labels only on stdout; addresses stay in the private record
        run = json.loads(record.read_text())["runs"]["host"]
        assert run["verdict"] == "pass" and run["results"]["blocked:qdrant"].startswith("failed:")
        leak = socket.socket()
        leak.bind(("127.0.0.2", ports[2]))
        leak.listen(1)
        try:
            assert vm.main(["proof", "--site-env", str(env), "--where", "host"]) == 1
            assert "proof: host FAIL blocked:openshift-api connected with the fence on: the fence leaks" in \
                capsys.readouterr().out
        finally:
            leak.close()
    finally:
        gitlab.close()
        litellm.close()


def test_proof_probes_from_the_controllers_uid_too(tmp_path, monkeypatch, seccomp_default):
    site = vm.load_site(_site(tmp_path, MFR_VM_SIDE=str(tmp_path / "side")))
    monkeypatch.setattr(vm, "require_agents_user", lambda *_: "agents")
    monkeypatch.setattr(vm, "preflight", lambda *_a, **_k: None)
    seen = []
    monkeypatch.setattr(vm, "run_probe", lambda argv: seen.append(argv) or {})
    vm.proof(site, False, "both")
    host, container, controller = seen
    assert host[0] == sys.executable
    assert "--user=1000770000:0" in container and "--user=2000:2000" not in container
    assert {"--user=2000:2000", "--group-add=0", "--userns=keep-id:uid=1000770000,gid=0"} <= set(controller)
    assert controller[-1] == container[-1]  # the same container-side probe spec
    no_userns = f"--security-opt=seccomp={site.side / vm.SECCOMP_FILE}"
    assert no_userns in container and no_userns in controller and (site.side / vm.SECCOMP_FILE).is_file()
    seen.clear()
    vm.proof(site, False, "controller")
    assert len(seen) == 1 and "--user=2000:2000" in seen[0]


def test_proof_refuses_to_run_as_another_user(tmp_path, capsys):
    assert vm.main(["proof", "--site-env", str(_site(tmp_path, MFR_VM_AGENTS_USER="nobody-else")),
                    "--where", "host"]) == 2
    assert "run the proof as the agents user" in capsys.readouterr().err


def test_container_proof_checks_its_own_loopback_which_opencode_workers_need(tmp_path):
    """Inside the container the proof needs its own loopback to work, fenced or not;
    on the host the agents uid's loopback is a negative control."""
    site = vm.load_site(_site(tmp_path))
    spec, allowed, blocked = vm.probe_spec(site, "container")
    assert spec["loopback"] == "container:loopback" and "container:loopback" in allowed
    assert "container:loopback" not in blocked
    host_spec, host_allowed, _ = vm.probe_spec(site, "host")
    assert not host_spec.get("loopback") and "container:loopback" not in host_allowed
    # The probe code itself: a listener on its own 127.0.0.1, one byte each way.
    done = subprocess.run([sys.executable, "-I", "-c", vm.PROBE,
                           json.dumps({"connect": [], "resolve": None, "loopback": "container:loopback"})],
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60, check=True)
    assert json.loads(done.stdout) == {"container:loopback": "connected"}
    # A missing result fails the verdict, fenced or not.
    results = _results(allowed, blocked)
    del results["container:loopback"]
    assert vm.verdict(results, allowed, blocked, fence_off=False)[0].startswith("the probe returned no result")
    results["container:loopback"] = "failed:TimeoutError"
    assert vm.verdict(results, allowed, blocked, fence_off=True)[0].startswith("container:loopback must connect")


# A default profile in the shape Podman's containers-common ships: the three gated calls in one allow
# rule with others, one in an old single-name rule, and an unrelated rule of its own.
SECCOMP_DEFAULT = {"defaultAction": "SCMP_ACT_ERRNO", "defaultErrnoRet": 38,
                   "syscalls": [{"names": ["read", "clone", "clone3", "unshare", "setns"], "action": "SCMP_ACT_ALLOW"},
                                {"name": "unshare", "action": "SCMP_ACT_ALLOW"},
                                {"names": ["setns"], "action": "SCMP_ACT_ERRNO", "errnoRet": 1,
                                 "excludes": {"caps": ["CAP_SYS_ADMIN"]}}]}


@pytest.fixture
def seccomp_default(tmp_path, monkeypatch):
    root = tmp_path / "seccomp-root"
    (root / "usr/share/containers").mkdir(parents=True)
    (root / "usr/share/containers/seccomp.json").write_text(json.dumps(SECCOMP_DEFAULT))
    monkeypatch.setattr(vm, "SECCOMP_ROOT", root)
    return root


@pytest.fixture
def start_host(tmp_path, monkeypatch, seccomp_default):
    """`start` as the agents user against a fake podman; preflight's host checks pass."""
    log = tmp_path / "podman.log"
    fake = tmp_path / "bin/podman"
    fake.parent.mkdir()
    fake.write_text(f"""#!/bin/sh
echo "podman $*" >> "{log}"
case "$1 $2" in
  "image inspect") echo "sha256:{'ab' * 32}" ;;
  "secret exists") [ "$3" = mfr-gitlab-credentials ] && [ -n "$FAKE_NO_GITLAB_SECRET" ] && exit 1
      [ "$3" = mfr-advisor-litellm ] && [ -n "$FAKE_NO_RELAY_SECRET" ] && exit 1 ;;
  "run --rm") case "$*" in
      *mfr-advisor-llm*) [ -n "$FAKE_NO_RELAY_TOOL" ] && exit 1 ;;
      *mfr-advisor*) [ -n "$FAKE_NO_ADVISOR_TOOLS" ] && exit 1 ;;
      *) [ -n "$FAKE_NO_SIDE_TOOLS" ] && exit 1 ;;
    esac ;;
esac
exit 0
""")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}:{os.environ['PATH']}")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("KUBECONFIG", raising=False)
    monkeypatch.setattr(vm, "preflight", lambda *args, **kwargs: None)
    monkeypatch.setattr(vm, "free_bytes", lambda path: 1 << 40)  # the host's disk is the test's to set
    shut = [_listen("127.0.0.2") for _ in range(6)]
    ports = [s.getsockname()[1] for s in shut]
    for s in shut:
        s.close()
    blocked_env = " ".join(f"{label}=127.0.0.2:{port}" for label, port in zip(vm.BLOCKED_LABELS, ports, strict=True))
    site = _site(tmp_path, MFR_VM_AGENTS_USER=_agents_account(monkeypatch), MFR_VM_BLOCKED=blocked_env,
                 MFR_VM_WORK=str(tmp_path / "work"), MFR_VM_SIDE=str(tmp_path / "side"))
    return {"log": log, "site": site, "ports": dict(zip(vm.BLOCKED_LABELS, ports, strict=True))}


def test_start_runs_the_container_only_while_the_fence_refuses_every_negative_control(start_host, capsys):
    ctx = start_host
    assert vm.main(["start", "--site-env", str(ctx["site"])]) == 0
    runs = [line for line in ctx["log"].read_text().splitlines() if line.startswith("podman run -d")]
    assert [line.split("--name ", 1)[1].split()[0] for line in runs] == [
        "mfr-gitlab-broker", "mfr-advisor", "mfr-agents", "mfr-controller"]
    ctx["log"].unlink()
    # One negative control answers: the fence is not in force for this uid (not
    # installed, removed, or another user), so no container starts.
    leak = socket.socket()
    leak.bind(("127.0.0.2", ctx["ports"]["openshift-api"]))
    leak.listen(1)
    try:
        assert vm.main(["start", "--site-env", str(ctx["site"])]) == 2
    finally:
        leak.close()
    err = capsys.readouterr().err
    assert err.startswith("agents-vm: the egress fence is not in force for this user: blocked:openshift-api "
                          "connected")
    assert "127.0.0" not in err
    assert not ctx["log"].exists()  # not even an image inspect


def test_start_quiets_hc_in_the_containers_home(start_host):
    assert vm.main(["start", "--site-env", str(start_host["site"])]) == 0
    config = start_host["site"].parent / "work/home/.config/herdr-core/config.toml"
    assert config.read_text() == "notes = false\n"


def test_quiet_hc_keeps_other_settings_replaces_top_level_notes_and_is_idempotent(tmp_path):
    config = tmp_path / "home/.config/herdr-core/config.toml"
    config.parent.mkdir(parents=True)
    config.write_text('wait_timeout = 120\n  notes=true\nnotes_quiet = 5\n[machines.dev]\nnotes = 1\n')
    vm.quiet_hc(tmp_path)
    want = 'notes = false\nwait_timeout = 120\nnotes_quiet = 5\n[machines.dev]\nnotes = 1\n'
    assert config.read_text() == want
    inode = config.stat().st_ino
    vm.quiet_hc(tmp_path)
    assert config.read_text() == want and config.stat().st_ino == inode  # no rewrite when already quiet
    assert sorted(p.name for p in config.parent.iterdir()) == ["config.toml"]


HC_REFUSED = r"^the hc config file under MFR_VM_WORK/home "
HC_NOT_REGULAR = HC_REFUSED + r"is not a readable regular file; fix or remove it \(docs/agents-vm.md#run-the-agents-as-agents\)$"


def _hc_config(root, text):
    config = root / "home/.config/herdr-core/config.toml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(text)
    return config


def test_quiet_hc_rewrites_a_quoted_notes_key_hc_would_read(tmp_path):
    # '"notes" = 9' is the same TOML key as notes: prefixing notes = false would make a duplicate key,
    # a file hc refuses, and hc's default notes = true would come back.
    config = _hc_config(tmp_path, 'wait_timeout = 120\n"notes" = 9\n')
    vm.quiet_hc(tmp_path)
    assert tomllib.loads(config.read_text()) == {"notes": False, "wait_timeout": 120}


def test_quiet_hc_keeps_a_multiline_string_that_holds_a_notes_line(tmp_path):
    original = 'msg = """\nnotes = true\n"""\n'
    config = _hc_config(tmp_path, original)
    vm.quiet_hc(tmp_path)
    assert config.read_text() == "notes = false\n" + original
    assert tomllib.loads(config.read_text()) == {"notes": False, "msg": "notes = true\n"}


@pytest.mark.parametrize(("text", "want"), [
    # A notes line inside a multiline string, then the key: only the key's line goes.
    ('msg = """\nnotes = true\n"""\nnotes = 9\n', 'notes = false\nmsg = """\nnotes = true\n"""\n'),
    # nan is equal to itself in the check, so a valid file holding one is not refused.
    ("x = nan\nnotes = true\n", "notes = false\nx = nan\n"),
    ("x = -nan\n", "notes = false\nx = -nan\n"),
    # Lines of a multi-line array that start with "[" are not a table header: the notes key after them is
    # still the top-level one, and a notes key in a later table is kept.
    ("x = [\n  [1],\n  [2],\n]\nnotes = true\n[t]\nnotes = 1\n", "notes = false\nx = [\n  [1],\n  [2],\n]\n[t]\nnotes = 1\n"),
])
def test_quiet_hc_rewrites_valid_files_the_parse_confirms(tmp_path, text, want):
    config = _hc_config(tmp_path, text)
    vm.quiet_hc(tmp_path)
    assert config.read_text() == want
    after, before = tomllib.loads(want), tomllib.loads(text)
    assert after["notes"] is False and set(after) == set(before) | {"notes"}
    assert sorted(p.name for p in config.parent.iterdir()) == ["config.toml"]


@pytest.mark.parametrize("text", ["notes.x = 1\n", "[notes]\nx = 1\n", '"\\u006eotes" = true\n',
                                  "notes = [\n  1,\n]\n"])
def test_quiet_hc_refuses_a_notes_setting_it_cannot_rewrite_and_leaves_the_file(tmp_path, text):
    config = _hc_config(tmp_path, text)
    with pytest.raises(vm.Refused, match=HC_REFUSED + r"sets notes in a form start cannot rewrite; set notes = "
                                         r"false at its top or remove it \(docs/agents-vm.md#run-the-agents-as-agents\)$"):
        vm.quiet_hc(tmp_path)
    assert config.read_text() == text
    assert sorted(p.name for p in config.parent.iterdir()) == ["config.toml"]


@pytest.mark.parametrize("raw", [b"notes = true\nnotes = true\n", b"wait_timeout = \n", b"a = '\xff'\n",
                                 b"x = " + b"9" * 5000 + b"\n", b"x = " + b"[" * 5000 + b"]" * 5000 + b"\n"])
def test_quiet_hc_refuses_a_file_that_is_not_valid_toml(tmp_path, raw):
    config = tmp_path / "home/.config/herdr-core/config.toml"
    config.parent.mkdir(parents=True)
    config.write_bytes(raw)
    with pytest.raises(vm.Refused, match=HC_REFUSED + r"is not valid TOML; fix or remove it "
                                         r"\(docs/agents-vm.md#run-the-agents-as-agents\)$") as caught:
        vm.quiet_hc(tmp_path)
    assert caught.value.__cause__ is None and caught.value.__suppress_context__
    assert config.read_bytes() == raw


def test_quiet_hc_refuses_a_file_over_its_size_bound_without_reading_it_whole(tmp_path):
    config = tmp_path / "home/.config/herdr-core/config.toml"
    config.parent.mkdir(parents=True)
    with open(config, "wb") as sparse:
        sparse.truncate(1 << 30)
    with pytest.raises(vm.Refused, match=HC_REFUSED + r"is larger than 64 KiB; fix or remove it "
                                         r"\(docs/agents-vm.md#run-the-agents-as-agents\)$"):
        vm.quiet_hc(tmp_path)
    assert config.stat().st_size == 1 << 30
    # A file whose rewrite would pass the bound is refused too: the next start would refuse its own output.
    config.write_text("#" * (vm.HC_MAX_BYTES - 1) + "\n")
    with pytest.raises(vm.Refused, match=HC_REFUSED + r"is larger than 64 KiB; "):
        vm.quiet_hc(tmp_path)
    # A rewrite at the bound is written, and the next start keeps it.
    config.write_text("#" * (vm.HC_MAX_BYTES - len(vm.HC_QUIET) - 1) + "\n")
    vm.quiet_hc(tmp_path)
    assert config.stat().st_size == vm.HC_MAX_BYTES and config.read_text().startswith("notes = false\n#")
    vm.quiet_hc(tmp_path)
    assert config.stat().st_size == vm.HC_MAX_BYTES


HC_UNWRITABLE = (HC_REFUSED + r"or a directory on its path cannot be written; fix or remove it "
                 r"\(docs/agents-vm.md#run-the-agents-as-agents\)$")


@pytest.mark.parametrize("blocked", ["home", "home/.config/herdr-core", "staged"])
def test_quiet_hc_refuses_with_a_fixed_message_when_it_cannot_write(tmp_path, blocked):
    # An unwritable directory on the path, or a directory where the staged copy goes: a fixed message,
    # never an OSError traceback.
    config_dir = tmp_path / "home/.config/herdr-core"
    if blocked == "staged":
        config_dir.mkdir(parents=True)
        (config_dir / "config.toml.mfr-new").mkdir()
        (config_dir / "config.toml.mfr-new/x").write_text("")
    else:
        (tmp_path / blocked).mkdir(parents=True)
        (tmp_path / blocked).chmod(0o555)
    try:
        if blocked != "staged" and os.access(tmp_path / blocked, os.W_OK):
            pytest.skip("running as root: an unwritable directory cannot be made")
        with pytest.raises(vm.Refused, match=HC_UNWRITABLE) as caught:
            vm.quiet_hc(tmp_path)
        assert caught.value.__cause__ is None and caught.value.__suppress_context__
    finally:
        if blocked != "staged":
            (tmp_path / blocked).chmod(0o755)
    assert not (config_dir / "config.toml").exists()


def test_quiet_hc_without_tomllib_accepts_only_its_own_file(tmp_path, monkeypatch):
    monkeypatch.setattr(vm, "tomllib", None)  # python3 before 3.11
    vm.quiet_hc(tmp_path)
    config = tmp_path / "home/.config/herdr-core/config.toml"
    assert config.read_text() == "notes = false\n"
    vm.quiet_hc(tmp_path)
    config.write_text("notes = false\nwait_timeout = 120\n")
    with pytest.raises(vm.Refused, match=HC_REFUSED + r"holds settings that this python3 cannot check "):
        vm.quiet_hc(tmp_path)
    assert config.read_text() == "notes = false\nwait_timeout = 120\n"


def test_quiet_hc_refuses_a_directory_at_the_file(tmp_path):
    config = tmp_path / "home/.config/herdr-core/config.toml"
    config.mkdir(parents=True)
    with pytest.raises(vm.Refused, match=HC_NOT_REGULAR):
        vm.quiet_hc(tmp_path)
    assert config.is_dir() and not any(config.iterdir())


def test_quiet_hc_refuses_a_socket_or_an_unreadable_file_at_the_file(tmp_path, monkeypatch):
    config_dir = tmp_path / "home/.config/herdr-core"
    config_dir.mkdir(parents=True)
    monkeypatch.chdir(config_dir)  # a relative bind keeps the socket path under its length limit
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind("config.toml")
        with pytest.raises(vm.Refused, match=HC_NOT_REGULAR):
            vm.quiet_hc(tmp_path)
        assert stat.S_ISSOCK((config_dir / "config.toml").lstat().st_mode)
    (config_dir / "config.toml").unlink()
    (config_dir / "config.toml").write_text("notes = true\n")
    (config_dir / "config.toml").chmod(0o000)
    try:
        if os.access(config_dir / "config.toml", os.R_OK):
            pytest.skip("running as root: an unreadable file cannot be made")
        with pytest.raises(vm.Refused, match=HC_NOT_REGULAR):
            vm.quiet_hc(tmp_path)
    finally:
        (config_dir / "config.toml").chmod(0o644)
    assert (config_dir / "config.toml").read_text() == "notes = true\n"


def test_quiet_hc_refuses_a_fifo_at_the_file_without_waiting(tmp_path):
    config = tmp_path / "home/.config/herdr-core/config.toml"
    config.parent.mkdir(parents=True)
    os.mkfifo(config)
    # In a child process: a blocking open would wait for a writer forever, so a regression must fail
    # by the timeout, not hang the suite.
    code = ("import importlib.util, pathlib, sys\n"
            "spec = importlib.util.spec_from_file_location('vm', sys.argv[1])\n"
            "vm = importlib.util.module_from_spec(spec); spec.loader.exec_module(vm)\n"
            "try:\n    vm.quiet_hc(pathlib.Path(sys.argv[2]))\n"
            "except vm.Refused as refused:\n    print(refused)\n")
    done = subprocess.run([sys.executable, "-I", "-c", code, str(REPO / "scripts/devkit/agents_vm.py"), str(tmp_path)],
                          capture_output=True, text=True, timeout=30, check=False, stdin=subprocess.DEVNULL)
    assert done.returncode == 0, done.stderr
    assert done.stdout == ("the hc config file under MFR_VM_WORK/home is not a readable regular file; fix or "
                           "remove it (docs/agents-vm.md#run-the-agents-as-agents)\n")
    assert stat.S_ISFIFO(config.lstat().st_mode)


def test_quiet_hc_never_writes_through_a_link_the_container_planted(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("host file\n")
    # A link at the file itself is replaced, never followed.
    config_dir = tmp_path / "work/home/.config/herdr-core"
    config_dir.mkdir(parents=True)
    (config_dir / "config.toml").symlink_to(outside / "keep.txt")
    vm.quiet_hc(tmp_path / "work")
    assert (outside / "keep.txt").read_text() == "host file\n"
    assert not (config_dir / "config.toml").is_symlink()
    assert (config_dir / "config.toml").read_text() == "notes = false\n"
    # A link anywhere on the directory path is refused with a fixed message, and nothing is written there.
    for linked in ("home", "home/.config", "home/.config/herdr-core"):
        work = tmp_path / f"w-{linked.count('/')}"
        (work / linked).parent.mkdir(parents=True, exist_ok=True)
        (work / linked).symlink_to(outside, target_is_directory=True)
        with pytest.raises(vm.Refused, match=r"^the hc config path under MFR_VM_WORK/home is not a plain directory; "
                                             r"remove it \(docs/agents-vm.md#run-the-agents-as-agents\)$"):
            vm.quiet_hc(work)
        assert sorted(p.name for p in outside.iterdir()) == ["keep.txt"]


def test_start_refuses_another_user_before_any_probe(start_host, capsys, tmp_path):
    (tmp_path / "other").mkdir()
    other = _site(tmp_path / "other", MFR_VM_AGENTS_USER="nobody-else")
    assert vm.main(["start", "--site-env", str(other)]) == 2
    assert "run start as the agents user" in capsys.readouterr().err
    assert not start_host["log"].exists()


def test_a_uid_without_a_passwd_entry_is_never_the_agents_user(start_host, capsys, tmp_path, monkeypatch):
    """Fail closed: neither the proof nor start runs, and no KeyError traceback."""
    _no_passwd_entry(monkeypatch)
    (tmp_path / "proof").mkdir()
    proof_site = _site(tmp_path / "proof", MFR_VM_AGENTS_USER="agents")
    assert vm.main(["proof", "--site-env", str(proof_site), "--where", "host"]) == 2
    assert "run the proof as the agents user" in capsys.readouterr().err
    assert vm.main(["start", "--site-env", str(start_host["site"])]) == 2
    assert "run start as the agents user" in capsys.readouterr().err
    assert not start_host["log"].exists()


def test_container_runs_with_init_the_sized_limits_and_no_openshift_credentials(tmp_path):
    site = vm.load_site(_site(tmp_path))
    argv = vm.run_args(site)
    assert argv[:2] == ["podman", "run"] and "--init" in argv  # setting 5
    # Rootless Podman cannot map the kit's uid with its default userns.
    assert {"--userns=keep-id:uid=1000770000,gid=0", "--user=1000770000:0"} <= set(argv)
    # The controller (and the advisor) mount /work read-only, so /work always takes the shared label.
    assert "--volume=/home/agents/work:/work:z" in argv
    alone = vm.run_args(vm.load_site(_site(tmp_path, MFR_VM_ADVISOR="off")))
    assert "--volume=/home/agents/work:/work:z" in alone and not [a for a in alone if "notes" in a]
    assert "--volume=/home/agents/work:/work:z" in vm.run_args(vm.load_site(_site(tmp_path, MFR_VM_VOLUME_LABEL="z")))
    assert "--volume=/home/agents/work:/work" in vm.run_args(vm.load_site(_site(tmp_path, MFR_VM_VOLUME_LABEL="none")))
    # Agent overhead (requests 2 CPU / 2 GiB, limits 4 CPU / 4 GiB) plus the tools' default 2 CPU / 4 GiB.
    assert {"--cpus=6", "--memory=8192m", "--memory-swap=8192m", "--memory-reservation=2048m",
            "--cpu-shares=2048"} <= set(argv)
    assert "--env=KUBECONFIG=/dev/null" in argv and "--secret=mfr-dev-litellm" in argv
    assert not [a for a in argv if "kube" in a.lower() and a != "--env=KUBECONFIG=/dev/null"]
    assert "--env=MFR_LLM_MODEL=site-reasoning" in argv
    bigger = vm.run_args(vm.load_site(_site(tmp_path, MFR_VM_TOOL_CPUS="4", MFR_VM_TOOL_MEMORY_MIB="8192")))
    assert {"--cpus=8", "--memory=12288m", "--memory-reservation=2048m"} <= set(bigger)
    # The worker time limit reaches mfr-agent-workers only when the site sets it; it owns the default.
    assert not [a for a in argv if "TIME_LIMIT" in a]
    limited = vm.run_args(vm.load_site(_site(tmp_path, MFR_VM_WORKER_TIME_LIMIT_S="5400")))
    assert [a for a in limited if "TIME_LIMIT" in a] == ["--env=MFR_AGENT_TIME_LIMIT_S=5400"]
    for bad in ("0", "86401", "1h"):
        with pytest.raises(vm.Refused, match="^MFR_VM_WORKER_TIME_LIMIT_S is not a whole number of seconds"):
            vm.load_site(_site(tmp_path, MFR_VM_WORKER_TIME_LIMIT_S=bad))
    # Likewise how many workers run at once: the site key reaches mfr-agents only when set.
    assert not [a for a in argv if "MAX_PARALLEL" in a]
    paced = vm.run_args(vm.load_site(_site(tmp_path, MFR_VM_MAX_PARALLEL="12")))
    assert [a for a in paced if "MAX_PARALLEL" in a] == ["--env=MFR_AGENTS_MAX_PARALLEL=12"]
    for bad in ("0", "65", "four"):
        with pytest.raises(vm.Refused, match="^MFR_VM_MAX_PARALLEL is not a whole number from 1 to 64"):
            vm.load_site(_site(tmp_path, MFR_VM_MAX_PARALLEL=bad))

    # Likewise the free-space floor on /work: only a site that sets it passes it on, raised or lowered
    # to the 2 GiB stop floor at least.
    assert not [a for a in argv if "MIN_FREE" in a]
    for value in ("64", "2"):
        chosen = vm.run_args(vm.load_site(_site(tmp_path, MFR_VM_MIN_FREE_GIB=value)))
        assert [a for a in chosen if "MIN_FREE" in a] == [f"--env=MFR_AGENT_MIN_FREE_GIB={value}"]
    for bad in ("1", "0", "1048577", "20G"):
        with pytest.raises(vm.Refused, match="^MFR_VM_MIN_FREE_GIB is not a whole number of GiB from 2 to 1048576$"):
            vm.load_site(_site(tmp_path, MFR_VM_MIN_FREE_GIB=bad))


def test_start_refuses_before_any_container_while_a_place_the_containers_grow_in_is_short_of_space(
        start_host, capsys, monkeypatch):
    ctx = start_host
    site = vm.load_site(ctx["site"])
    monkeypatch.setattr(vm, "free_bytes", lambda path: (5 << 30) if path == site.side else (1 << 40))
    assert vm.main(["start", "--site-env", str(ctx["site"])]) == 2
    assert capsys.readouterr().err.endswith(
        "under 20 GiB free for MFR_VM_SIDE; prune finished workers (mfr-agent-workers prune), remove old kit "
        "images or free space; no container was started\n")
    assert not [ln for ln in ctx["log"].read_text().splitlines() if ln.startswith("podman run")]
    # The image store too, as podman info names it; the site key raises the floor for all of them.
    monkeypatch.setattr(vm, "free_bytes", lambda path: (30 << 30) if str(path) == "/srv/graph" else (1 << 40))
    fake = Path(shutil.which("podman"))
    fake.write_text(fake.read_text().replace('case "$1 $2" in\n', 'case "$1 $2" in\n  "info --format") echo /srv/graph ;;\n', 1))
    assert vm.main(["start", "--site-env", str(ctx["site"])]) == 0
    raised = ctx["site"].with_name("raised.env")
    raised.write_text(ctx["site"].read_text() + "MFR_VM_MIN_FREE_GIB=32\n")
    assert vm.main(["start", "--site-env", str(raised)]) == 2
    assert "under 32 GiB free for Podman's image store;" in capsys.readouterr().err
    # A site that lowers the floor starts with 5 GiB free where the default refused.
    monkeypatch.setattr(vm, "free_bytes", lambda path: (5 << 30) if path == site.side else (1 << 40))
    lowered = ctx["site"].with_name("lowered.env")
    lowered.write_text(ctx["site"].read_text() + "MFR_VM_MIN_FREE_GIB=2\n")
    assert vm.main(["start", "--site-env", str(lowered)]) == 0, capsys.readouterr().err


NEWUSER = 0x10000000
GATED = [
    {"names": ["unshare"], "action": "SCMP_ACT_ALLOW",
     "args": [{"index": 0, "value": NEWUSER, "valueTwo": 0, "op": "SCMP_CMP_MASKED_EQ"}]},
    {"names": ["unshare"], "action": "SCMP_ACT_ERRNO", "errnoRet": 1,
     "args": [{"index": 0, "value": NEWUSER, "valueTwo": NEWUSER, "op": "SCMP_CMP_MASKED_EQ"}]},
    {"names": ["clone"], "action": "SCMP_ACT_ALLOW",
     "args": [{"index": 0, "value": NEWUSER, "valueTwo": 0, "op": "SCMP_CMP_MASKED_EQ"}],
     "excludes": {"arches": ["s390", "s390x"]}},
    {"names": ["clone"], "action": "SCMP_ACT_ERRNO", "errnoRet": 1,
     "args": [{"index": 0, "value": NEWUSER, "valueTwo": NEWUSER, "op": "SCMP_CMP_MASKED_EQ"}],
     "excludes": {"arches": ["s390", "s390x"]}},
    {"names": ["clone"], "action": "SCMP_ACT_ALLOW",
     "args": [{"index": 1, "value": NEWUSER, "valueTwo": 0, "op": "SCMP_CMP_MASKED_EQ"}],
     "includes": {"arches": ["s390", "s390x"]}},
    {"names": ["clone"], "action": "SCMP_ACT_ERRNO", "errnoRet": 1,
     "args": [{"index": 1, "value": NEWUSER, "valueTwo": NEWUSER, "op": "SCMP_CMP_MASKED_EQ"}],
     "includes": {"arches": ["s390", "s390x"]}},
    {"names": ["clone3"], "action": "SCMP_ACT_ERRNO", "errnoRet": 38},
]


def test_the_no_userns_profile_gates_clone_and_unshare_and_keeps_the_rest_of_the_default():
    """clone and unshare stay allowed without CLONE_NEWUSER and answer EPERM with it; clone3, whose flags
    seccomp cannot read, answers ENOSYS so libc falls back to clone. The default's other rules are kept."""
    profile = vm.no_userns_profile(SECCOMP_DEFAULT)
    assert {k: v for k, v in profile.items() if k != "syscalls"} == {"defaultAction": "SCMP_ACT_ERRNO",
                                                                     "defaultErrnoRet": 38}
    assert profile["syscalls"] == [
        {"names": ["read", "setns"], "action": "SCMP_ACT_ALLOW"},
        {"names": ["setns"], "action": "SCMP_ACT_ERRNO", "errnoRet": 1, "excludes": {"caps": ["CAP_SYS_ADMIN"]}},
        *GATED]
    assert SECCOMP_DEFAULT["syscalls"][0]["names"] == ["read", "clone", "clone3", "unshare", "setns"]  # not mutated
    for bad in ([], {"syscalls": {}}, {"syscalls": [1]}, {"syscalls": [{"names": "clone"}]}):
        with pytest.raises(vm.Refused, match="^Podman's default seccomp profile is not a profile"):
            vm.no_userns_profile(bad)


def test_the_no_userns_profile_comes_from_the_vms_own_default_and_an_etc_override_wins(tmp_path, seccomp_default):
    site = vm.load_site(_site(tmp_path, MFR_VM_SIDE=str(tmp_path / "side")))
    path = vm.write_seccomp(site)
    assert path == site.side / "seccomp-no-userns.json" and path.stat().st_mode & 0o777 == 0o644
    assert json.loads(path.read_text())["syscalls"][2:] == GATED
    override = {"defaultAction": "SCMP_ACT_ERRNO", "syscalls": [{"names": ["write", "clone"], "action": "SCMP_ACT_ALLOW"}]}
    (seccomp_default / "etc/containers").mkdir(parents=True)
    (seccomp_default / "etc/containers/seccomp.json").write_text(json.dumps(override))
    assert json.loads(vm.write_seccomp(site).read_text())["syscalls"] == [
        {"names": ["write"], "action": "SCMP_ACT_ALLOW"}, *GATED]
    assert sorted(p.name for p in site.side.iterdir()) == ["seccomp-no-userns.json"]
    (seccomp_default / "etc/containers/seccomp.json").write_text("{not json")
    with pytest.raises(vm.Refused, match="^Podman's default seccomp profile is not a profile"):
        vm.write_seccomp(site)
    with pytest.raises(vm.Refused, match=r"^no default seccomp profile \(/usr/share/containers/seccomp.json\)"):
        vm.write_seccomp(site, root=tmp_path / "empty")


def test_every_container_start_runs_carries_the_no_userns_profile(start_host):
    """The image probes and the containers start runs: none can create a user namespace
    (agents_vm_controller_contracts.py proves it under rootless Podman). By default two probes and four
    containers; with the model stage on, a third probe and the relay."""
    assert vm.main(["start", "--site-env", str(start_host["site"])]) == 0
    side = vm.load_site(start_host["site"]).side
    no_userns = f"--security-opt=seccomp={side / 'seccomp-no-userns.json'}"
    runs = [line.split() for line in start_host["log"].read_text().splitlines() if line.startswith("podman run")]
    assert len(runs) == 6 and all(no_userns in run for run in runs)
    start_host["log"].unlink()
    start_host["site"].write_text(start_host["site"].read_text() + "MFR_VM_ADVISOR_MODEL=on\n")
    assert vm.main(["start", "--site-env", str(start_host["site"])]) == 0
    runs = [line.split() for line in start_host["log"].read_text().splitlines() if line.startswith("podman run")]
    assert len(runs) == 8 and all(no_userns in run for run in runs)
    assert json.loads((side / "seccomp-no-userns.json").read_text())["syscalls"][2:] == GATED
    site = vm.load_site(start_host["site"])
    for argv in (vm.run_args(site), vm.controller_args(site), vm.broker_args(site), vm.advisor_args(site, []),
                 vm.relay_args(site)):
        assert no_userns in argv and "--cap-drop=all" in argv


def test_start_refuses_a_dangling_link_at_the_work_home_before_any_container(start_host, capsys, tmp_path):
    work = vm.load_site(start_host["site"]).work
    work.mkdir(parents=True, exist_ok=True)
    (work / "home").symlink_to(tmp_path / "missing", target_is_directory=True)
    assert vm.main(["start", "--site-env", str(start_host["site"])]) == 2
    assert capsys.readouterr().err == ("agents-vm: the hc config path under MFR_VM_WORK/home is not a plain "
                                       "directory; remove it (docs/agents-vm.md#run-the-agents-as-agents)\n")
    assert not [line for line in start_host["log"].read_text().splitlines() if line.startswith("podman run -d")]


def test_start_mounts_the_standing_decisions_file_read_only_at_its_own_path(start_host, capsys, tmp_path):
    ctx = start_host
    decisions = tmp_path / "etc/standing-decisions.md"
    site = _site(tmp_path, text=ctx["site"].read_text(), MFR_VM_DECISIONS=str(decisions))
    assert vm.main(["start", "--site-env", str(site)]) == 0
    assert capsys.readouterr().out == ("start: standing-decisions=absent (no file at MFR_VM_DECISIONS); "
                                       "the workers start without one\n")
    run = next(line for line in ctx["log"].read_text().splitlines()
               if line.startswith("podman run -d --name mfr-agents"))
    assert "MFR_DECISIONS_FILE" not in run and str(decisions) not in run
    ctx["log"].unlink()
    decisions.parent.mkdir()
    decisions.write_text("- 2026-12-04 one\n")
    assert vm.main(["start", "--site-env", str(site)]) == 0
    assert capsys.readouterr().out == ""
    run = next(line for line in ctx["log"].read_text().splitlines()
               if line.startswith("podman run -d --name mfr-agents")).split()
    # Read-only, no relabel (the file is the admin's), and named for the tools inside.
    assert f"--volume={decisions}:{decisions}:ro" in run and f"--env=MFR_DECISIONS_FILE={decisions}" in run
    assert run[run.index(vm.load_site(site).image) + 1:][:2] == ["sh", "-c"]
    ctx["log"].unlink()
    decisions.chmod(0o000)
    try:
        if os.access(decisions, os.R_OK):
            pytest.skip("this user reads a 0000 file (root)")
        assert vm.main(["start", "--site-env", str(site)]) == 2
    finally:
        decisions.chmod(0o640)
    assert capsys.readouterr().err == ("agents-vm: the agents user cannot read MFR_VM_DECISIONS; the admin gives it "
                                       "root:agents 0640\n")
    assert not [line for line in ctx["log"].read_text().splitlines() if line.startswith("podman run")]
    # A directory the agents user cannot search: a fixed refusal, never "absent" or a traceback.
    decisions.parent.chmod(0o600)
    try:
        assert vm.main(["start", "--site-env", str(site)]) == 2
    finally:
        decisions.parent.chmod(0o755)
    assert capsys.readouterr().err == ("agents-vm: the agents user cannot reach MFR_VM_DECISIONS; the admin keeps it "
                                       "in a directory agents can search\n")
    assert not [line for line in ctx["log"].read_text().splitlines() if line.startswith("podman run")]


@pytest.mark.parametrize("value, message", [
    ("standing-decisions.md", "MFR_VM_DECISIONS is not an absolute path of letters, digits and ._/- only"),
    ("/etc/mfr-agents/a,b.md", "MFR_VM_DECISIONS is not an absolute path of letters, digits and ._/- only"),
    ("/etc/mfr-agents/a:b.md", "MFR_VM_DECISIONS is not an absolute path of letters, digits and ._/- only"),
    ("/home/agents/work/../x.md", "MFR_VM_DECISIONS is not an absolute path of letters, digits and ._/- only"),
    ("/home/agents/work/decisions.md", "MFR_VM_DECISIONS lies inside MFR_VM_WORK, where the workers can write"),
    ("/home/agents/side/run/decisions.md", "MFR_VM_DECISIONS lies inside MFR_VM_SIDE, where the containers can write"),
])
def test_site_env_refuses_a_decisions_path_podman_could_misread_or_workers_could_write(tmp_path, value, message):
    with pytest.raises(vm.Refused) as refused:
        vm.load_site(_site(tmp_path, MFR_VM_DECISIONS=value))
    assert str(refused.value).startswith(message)
    assert vm.load_site(_site(tmp_path)).decisions == Path("/etc/mfr-agents/standing-decisions.md")


def _flag_values(argv, prefix):
    return [a[len(prefix):] for a in argv if a.startswith(prefix)]


def test_the_gitlab_token_is_mounted_only_in_the_broker_container(tmp_path):
    """Worker code can read any file of mfr-agents (mfr-test runs arbitrary Python), so the
    token and the credential-helper wiring live only in the broker container."""
    site = vm.load_site(_site(tmp_path))
    agents = vm.run_args(site)
    assert _flag_values(agents, "--secret=") == ["mfr-dev-litellm"]
    assert not [a for a in agents if "GIT_CONFIG" in a or "gitlab-credentials" in a or "credential" in a]
    assert "--volume=/home/agents/side/run:/run/mfr:z" in agents
    broker = vm.broker_args(site)
    assert broker[:6] == ["podman", "run", "-d", "--name", "mfr-gitlab-broker", "--init"]
    assert broker[-2:] == ["localhost/qdrant-pdf-rag-devkit:testkey", "mfr-gitlab-broker"]
    assert _flag_values(broker, "--secret=") == ["mfr-gitlab-credentials"]
    assert {"--pull=never", "--restart=on-failure", "--cap-drop=all", "--security-opt=no-new-privileges",
            "--userns=keep-id:uid=1000770000,gid=0", "--user=1000770000:0", "--env=KUBECONFIG=/dev/null"} <= set(broker)
    # No /work, no LiteLLM key, no GIT_CONFIG_* in its container environment (the broker sets
    # git's configuration for its own git processes only).
    assert _flag_values(broker, "--volume=") == ["/home/agents/side/run:/run/mfr:z",
                                                 "/home/agents/side/broker:/srv/mfr-broker:Z"]
    assert not [a for a in broker if "/work" in a or "litellm" in a or "GIT_CONFIG" in a]
    assert dict(v.split("=", 1) for v in _flag_values(broker, "--env=") if v.startswith("MFR_GL_")) == {
        "MFR_GL_REPO_URL": "https://gitlab.site.example/group/project.git",
        "MFR_GL_API": "https://gitlab.site.example/api/v4", "MFR_GL_PROJECT": "group/project",
        "MFR_GL_TARGET": "main", "MFR_GL_HOST": "gitlab.site.example"}
    assert {"--cpus=1", "--memory=512m", "--memory-swap=512m", "--pids-limit=256"} <= set(broker)


@pytest.mark.parametrize("label, shared, private", [("Z", ":z", ":Z"), ("z", ":z", ":z"), ("none", "", "")])
def test_the_socket_directory_two_containers_share_takes_the_shared_label(tmp_path, label, shared, private):
    site = vm.load_site(_site(tmp_path, MFR_VM_VOLUME_LABEL=label))
    assert f"--volume=/home/agents/side/run:/run/mfr{shared}" in vm.run_args(site)
    assert f"--volume=/home/agents/work:/work{shared}" in vm.run_args(site)  # the advisor reads it too
    assert _flag_values(vm.broker_args(site), "--volume=") == [f"/home/agents/side/run:/run/mfr{shared}",
                                                               f"/home/agents/side/broker:/srv/mfr-broker{private}"]


def test_start_runs_the_broker_first_and_the_worker_container_without_the_token(start_host):
    assert vm.main(["start", "--site-env", str(start_host["site"])]) == 0
    lines = start_host["log"].read_text().splitlines()
    probe = [line for line in lines if line.startswith("podman run --rm")]
    # The model stage is off by default: no relay probe and no relay.
    assert len(probe) == 2 and all("--network=none" in p for p in probe)
    assert "command -v mfr-gitlab-broker" in probe[0] and "command -v mfr-advisor" in probe[1]
    assert not [line for line in lines if "mfr-advisor-llm" in line]
    runs = [line for line in lines if line.startswith("podman run -d")]
    broker, _advisor, agents, controller = runs
    assert "--secret=mfr-gitlab-credentials" in broker and "mfr-gitlab" not in agents.replace("--name mfr-agents", "")
    assert "GIT_CONFIG" not in agents and "credential" not in agents
    # The controller holds no GitLab token either; it reaches the broker through the socket.
    assert "mfr-gitlab-credentials" not in controller and "credential" not in controller
    assert lines.index(probe[0]) < lines.index(broker) < lines.index(agents) < lines.index(controller)
    side = Path(vm.load_site(start_host["site"]).side)
    assert (side / "run").is_dir() and (side / "broker/home").is_dir()


def test_start_without_the_gitlab_secret_runs_the_agents_alone_and_says_so(start_host, capsys, monkeypatch):
    monkeypatch.setenv("FAKE_NO_GITLAB_SECRET", "1")
    assert vm.main(["start", "--site-env", str(start_host["site"])]) == 0
    runs = [line for line in start_host["log"].read_text().splitlines() if line.startswith("podman run -d")]
    assert [line.split("--name ", 1)[1].split()[0] for line in runs] == ["mfr-advisor", "mfr-agents", "mfr-controller"]
    assert not [line for line in runs if "mfr-gitlab-credentials" in line]
    assert capsys.readouterr().err == (
        "agents-vm: the Podman secret mfr-gitlab-credentials does not exist: the GitLab broker does not start "
        "and mfr-gitlab answers GL020 (docs/agents-vm.md#gitlab-broker)\n")


def test_start_refuses_a_kit_image_without_the_broker_before_any_container(start_host, capsys, monkeypatch):
    monkeypatch.setenv("FAKE_NO_SIDE_TOOLS", "1")
    assert vm.main(["start", "--site-env", str(start_host["site"])]) == 2
    assert capsys.readouterr().err == ("agents-vm: the kit image lacks mfr-gitlab-broker or mfr-gitlab; load a kit "
                                       "built from this release (docs/agents-vm.md#load-the-kit-image)\n")
    assert not [line for line in start_host["log"].read_text().splitlines() if line.startswith("podman run -d")]


@pytest.mark.parametrize("override, message", [
    ({"MFR_VM_SIDE": "side"}, "MFR_VM_SIDE is not an absolute path"),
    ({"MFR_VM_SIDE": "/home/agents/work/side"}, "MFR_VM_SIDE must lie outside MFR_VM_WORK"),
    ({"MFR_VM_SIDE": "/home/agents"}, "MFR_VM_SIDE must lie outside MFR_VM_WORK"),
    ({"MFR_VM_SIDE": "/home/agents/work/"}, "MFR_VM_SIDE must lie outside MFR_VM_WORK"),
    ({"MFR_VM_GITLAB_REPO_URL": "http://gitlab.site.example/g/p.git"}, "MFR_VM_GITLAB_REPO_URL is not an https URL"),
    ({"MFR_VM_GITLAB_REPO_URL": "https://other.example/g/p.git"}, "MFR_VM_GITLAB_REPO_URL is not an https URL"),
    ({"MFR_VM_GITLAB_REPO_URL": "https://bot:t@gitlab.site.example/g/p.git"},
     "MFR_VM_GITLAB_REPO_URL is not an https URL"),
    ({"MFR_VM_GITLAB_REPO_URL": "ssh://gitlab.site.example/g/p.git"}, "MFR_VM_GITLAB_REPO_URL is not an https URL"),
    ({"MFR_VM_GITLAB_API": "https://gitlab.site.example/api/v4?x=1"}, "MFR_VM_GITLAB_API is not an https URL"),
    ({"MFR_VM_GITLAB_PROJECT": "group/../other"}, "MFR_VM_GITLAB_PROJECT is not"),
    ({"MFR_VM_GITLAB_PROJECT": "-1"}, "MFR_VM_GITLAB_PROJECT is not"),
    ({"MFR_VM_GITLAB_TARGET": "agents/x"}, "MFR_VM_GITLAB_TARGET is not"),
    ({"MFR_VM_GITLAB_TARGET": "main --force"}, "MFR_VM_GITLAB_TARGET is not"),
])
def test_site_refuses_a_side_directory_or_gitlab_target_the_broker_cannot_keep_apart(tmp_path, capsys, override,
                                                                                     message):
    assert vm.main(["render-fence", "--site-env", str(_site(tmp_path, **override)), "--uid", "1500",
                    "--out", str(tmp_path / "out")]) == 2
    assert capsys.readouterr().err.startswith("agents-vm: " + message)


@pytest.mark.parametrize("label, suffix", [("Z", ":ro,z"), ("z", ":ro,z"), ("none", ":ro")])
def test_a_site_gitlab_ca_is_mounted_read_only_in_the_broker_container_only(tmp_path, label, suffix):
    site = vm.load_site(_site(tmp_path, MFR_VM_GITLAB_CA_FILE="/etc/mfr-agents/gitlab-ca.pem",
                              MFR_VM_VOLUME_LABEL=label))
    broker = vm.broker_args(site)
    assert f"--volume=/etc/mfr-agents/gitlab-ca.pem:/etc/mfr-broker/gitlab-ca.pem{suffix}" in broker
    assert "--env=MFR_GL_CA_FILE=/etc/mfr-broker/gitlab-ca.pem" in broker
    assert not [a for a in vm.run_args(site) if "gitlab-ca" in a or "CA_FILE" in a]
    plain = vm.broker_args(vm.load_site(_site(tmp_path)))
    assert not [a for a in plain if "gitlab-ca" in a or "CA_FILE" in a]


@pytest.mark.parametrize("value", ["gitlab-ca.pem", "/home/agents/work/ca.pem", "/home/agents/work",
                                   "//home/agents/work/ca.pem"])
def test_site_refuses_a_gitlab_ca_path_that_is_relative_or_under_work(tmp_path, capsys, value):
    assert vm.main(["render-fence", "--site-env", str(_site(tmp_path, MFR_VM_GITLAB_CA_FILE=value)), "--uid",
                    "1500", "--out", str(tmp_path / "out")]) == 2
    assert capsys.readouterr().err == ("agents-vm: MFR_VM_GITLAB_CA_FILE is not an absolute path outside "
                                       "MFR_VM_WORK\n")


@pytest.mark.parametrize("value", ["/home/agents/side/run/ca.pem", "/home/agents/side/broker/ca.pem",
                                   "/home/agents/side", "/home/agents/side/run/../run/ca.pem",
                                   "//home/agents/side/run/ca.pem"])
def test_site_refuses_a_gitlab_ca_path_under_the_side_directory(tmp_path, capsys, value):
    """MFR_VM_SIDE/run is mounted in mfr-agents, so worker code could swap the broker's CA there."""
    assert vm.main(["render-fence", "--site-env", str(_site(tmp_path, MFR_VM_GITLAB_CA_FILE=value)), "--uid",
                    "1500", "--out", str(tmp_path / "out")]) == 2
    assert capsys.readouterr().err == "agents-vm: MFR_VM_GITLAB_CA_FILE must lie outside MFR_VM_SIDE\n"


@pytest.mark.parametrize("kind", ["missing", "directory", "unreadable"])
def test_start_refuses_a_gitlab_ca_file_it_cannot_read_before_any_container(start_host, capsys, tmp_path, kind):
    ca = tmp_path / "ca" / "gitlab-ca.pem"
    if kind == "directory":
        ca.mkdir(parents=True)
    elif kind == "unreadable":
        ca.parent.mkdir()
        ca.write_text("pem\n")
        ca.chmod(0)
        if os.access(ca, os.R_OK):
            pytest.skip("running as a user that reads mode-0 files (root)")
    text = start_host["site"].read_text() + f"MFR_VM_GITLAB_CA_FILE={ca}\n"
    start_host["site"].write_text(text)
    assert vm.main(["start", "--site-env", str(start_host["site"])]) == 2
    assert capsys.readouterr().err == (
        "agents-vm: MFR_VM_GITLAB_CA_FILE is missing, unreadable or not a regular file; give the PEM bundle of "
        "the site GitLab's CA (docs/agents-vm.md#site-inputs)\n")
    assert not [line for line in start_host["log"].read_text().splitlines() if line.startswith("podman run")]


def test_start_mounts_a_readable_gitlab_ca_into_the_broker(start_host, tmp_path):
    ca = tmp_path / "gitlab-ca.pem"
    ca.write_text("pem\n")
    start_host["site"].write_text(start_host["site"].read_text() + f"MFR_VM_GITLAB_CA_FILE={ca}\n")
    assert vm.main(["start", "--site-env", str(start_host["site"])]) == 0
    broker, advisor, agents, controller = [line for line in start_host["log"].read_text().splitlines()
                                           if line.startswith("podman run -d")]
    assert f"--volume={ca}:/etc/mfr-broker/gitlab-ca.pem:ro,z" in broker
    assert not [line for line in (advisor, agents, controller) if "gitlab-ca" in line]


@pytest.mark.parametrize("requested, expected", [
    ("", ["exec", "mfr-controller", "mfr-agent-workers", "observe"]),
    ("w-1", ["exec", "-it", "mfr-controller", "mfr-agent-workers", "observe", "w-1"]),
    ("dev/t7", ["exec", "-it", "mfr-controller", "mfr-agent-workers", "observe", "dev/t7"]),
    ("controller/ctl", ["exec", "-it", "mfr-controller", "mfr-agent-workers", "observe", "controller/ctl"]),
    ("w-1; sh", None), ("--help", None), ("../x", None), ("controller/dev/t1", None), ("controller/", None),
])
def test_view_only_ssh_command_attaches_observe_only_or_refuses(tmp_path, requested, expected):
    fake = tmp_path / "podman"
    fake.write_text('#!/bin/sh\nprintf "%s\\n" "$@" "xdg=$XDG_RUNTIME_DIR"\n')
    fake.chmod(0o755)
    done = subprocess.run([sys.executable, str(REPO / "scripts/devkit/agents_vm.py"), "observe"],
                          env={"PATH": f"{tmp_path}:{os.environ['PATH']}", "SSH_ORIGINAL_COMMAND": requested},
                          capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL)
    if expected is None:
        assert done.returncode == 2 and done.stdout == ""
    else:
        # Podman's own runtime dir, so podman exec finds the container.
        assert done.returncode == 0 and done.stdout.splitlines() == [*expected, f"xdg=/run/user/{os.getuid()}"]


def test_view_only_ssh_command_needs_no_passwd_entry(tmp_path):
    fake = tmp_path / "podman"
    fake.write_text('#!/bin/sh\nprintf "%s\\n" "$@" "xdg=$XDG_RUNTIME_DIR" "home=${HOME-unset}"\n')
    fake.chmod(0o755)
    passwdless = ("import pwd, runpy, sys\n"
                  "def missing(uid):\n    raise KeyError(uid)\n"
                  "pwd.getpwuid = missing\n"
                  "sys.argv = [sys.argv[1], 'observe']\n"
                  "runpy.run_path(sys.argv[0], run_name='__main__')\n")
    done = subprocess.run([sys.executable, "-c", passwdless, str(REPO / "scripts/devkit/agents_vm.py")],
                          env={"PATH": f"{tmp_path}:{os.environ['PATH']}", "SSH_ORIGINAL_COMMAND": ""},
                          capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL)
    assert (done.returncode, done.stderr) == (0, "")
    assert done.stdout.splitlines() == ["exec", "mfr-controller", "mfr-agent-workers", "observe",
                                        f"xdg=/run/user/{os.getuid()}", "home=unset"]


# A podman that records what it was run with: its argv, the environment exactly as exec gave it (read from
# /proc, which Python's own locale coercion does not change) and what reached its stdin.
FAKE_PODMAN_RECORDER = """#!{python} -I
import json, sys
env = dict(item.split("=", 1) for item in open("/proc/self/environ", "rb").read().decode().split("\\0") if item)
json.dump({{"argv": sys.argv[1:], "env": env, "stdin": sys.stdin.read()}}, sys.stdout)
"""


def _connect(tmp_path, args, env, stdin="hello frames"):
    fake = tmp_path / "bin" / "podman"
    fake.parent.mkdir(exist_ok=True)
    fake.write_text(FAKE_PODMAN_RECORDER.format(python=sys.executable))
    fake.chmod(0o755)
    return subprocess.run([sys.executable, "-I", str(REPO / "scripts/devkit/agents_vm.py"), "connect", *args],
                          env={"PATH": str(fake.parent), **env}, input=stdin,
                          capture_output=True, text=True, check=False)


HOSTILE_LOGIN = {"SSH_ORIGINAL_COMMAND": "sh -c 'p=$(command -v herdr-core); exec \"$p\" connect'; rm -rf ~; ctl",
                 "CONTAINER_HOST": "unix:///tmp/elsewhere.sock", "CONTAINERS_CONF": "/tmp/evil.conf",
                 "PODMAN_USERNS": "host", "SSH_CONNECTION": "192.0.2.1 50000 192.0.2.2 22", "LANG": "C.UTF-8"}


@pytest.mark.parametrize("role, container", [("workers", "mfr-agents"), ("ctl", "mfr-controller")])
@pytest.mark.parametrize("appended", [
    [],
    ["sh -c 'p=$(command -v herdr-core) || p=$HOME/.local/bin/herdr-core; exec \"$p\" connect'"],
    ["cmd", "/d", "/c", "herdr-core connect & calc"],
    ["--help"], ["ctl", "--session", "other"], ["$(touch /tmp/pwned)", "`id`", "a; b | c"],
])
def test_connect_key_runs_exactly_hc_connect_in_its_own_container_whatever_the_client_asks(
        tmp_path, role, container, appended):
    done = _connect(tmp_path, [role, *appended], {"HOME": "/home/agents", "XDG_RUNTIME_DIR": "/run/user/4242",
                                                  **HOSTILE_LOGIN})
    assert (done.returncode, done.stderr) == (0, "")
    seen = json.loads(done.stdout)
    assert seen["argv"] == ["exec", "-i", container, "hc", "connect"]
    # The login's three variables and nothing the client or its ssh session carried.
    assert seen["env"] == {"HOME": "/home/agents", "XDG_RUNTIME_DIR": "/run/user/4242", "PATH": str(tmp_path / "bin")}
    assert seen["stdin"] == "hello frames"  # the protocol stream passes through untouched


def test_connect_fills_in_the_login_home_and_runtime_dir_when_sshd_gave_none(tmp_path):
    done = _connect(tmp_path, ["workers"], {})
    assert (done.returncode, done.stderr) == (0, "")
    assert json.loads(done.stdout)["env"] == {"HOME": pwd.getpwuid(os.getuid()).pw_dir,
                                              "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}",
                                              "PATH": str(tmp_path / "bin")}


def test_connect_needs_no_passwd_entry_and_then_passes_no_home(tmp_path):
    fake = tmp_path / "bin" / "podman"
    fake.parent.mkdir()
    fake.write_text(FAKE_PODMAN_RECORDER.format(python=sys.executable))
    fake.chmod(0o755)
    passwdless = ("import pwd, runpy, sys\n"
                  "def missing(uid):\n    raise KeyError(uid)\n"
                  "pwd.getpwuid = missing\n"
                  "sys.argv = [sys.argv[1], 'connect', 'ctl']\n"
                  "runpy.run_path(sys.argv[0], run_name='__main__')\n")
    done = subprocess.run([sys.executable, "-c", passwdless, str(REPO / "scripts/devkit/agents_vm.py")],
                          env={"PATH": str(fake.parent)}, input="", capture_output=True, text=True, check=False)
    assert (done.returncode, done.stderr) == (0, "")
    seen = json.loads(done.stdout)
    assert seen["argv"] == ["exec", "-i", "mfr-controller", "hc", "connect"]
    assert seen["env"] == {"XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}", "PATH": str(fake.parent)}


@pytest.mark.parametrize("args", [
    [], [""], ["observe"], ["worker"], ["Workers"], ["workers;sh"], ["ctl "], ["mfr-agents"], ["mfr-controller"],
    ["--help"], ["-h"], ["../workers"], ["controller/ctl"], ["$(id)", "workers"],
])
def test_connect_refuses_any_other_role_with_one_fixed_message(tmp_path, args):
    done = _connect(tmp_path, args, {"HOME": "/home/agents", **HOSTILE_LOGIN, "SSH_ORIGINAL_COMMAND": "workers"})
    # Nothing on stdout (the client reads it as protocol), the role never echoed, and podman never ran.
    assert (done.returncode, done.stdout, done.stderr) == (2, "", "connect: name workers or ctl\n")


def test_connect_without_podman_says_so_in_fixed_words(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    done = subprocess.run([sys.executable, "-I", str(REPO / "scripts/devkit/agents_vm.py"), "connect", "workers"],
                          env={"PATH": str(empty), "HOME": "/home/agents"}, capture_output=True, text=True,
                          check=False, stdin=subprocess.DEVNULL)
    assert (done.returncode, done.stdout, done.stderr) == (127, "", "connect: podman could not be started\n")


HOSTILE = (b"\x1b]52;c;ZWNobyBQV05FRAo=\x07A \x1b]8;;http://evil.example/\x07LINK\x1b]8;;\x07 "
           b"\x1b]7;file://h/tmp\x1b\\B \x1b]1337;SetUserVar=x=eQ==\x07C \x1b]0;TITLE\x07\x1b]2;TWO\x07"
           b"\x1bP+q544e\x1b\\\x1b_apc\x1b\\\x1b^pm\x1b\\\x1bXsos\x1b\\"
           b"\x1b[31mRED\x1b[0m caf\xc3\xa9 \xe2\x80\xa6 \xf0\x9f\x98\x80 \x1b[6n done\n")
KEPT = b"A LINK B C \x1b[31mRED\x1b[0m caf\xc3\xa9 \xe2\x80\xa6 \xf0\x9f\x98\x80 \x1b[6n done\n"


@pytest.mark.parametrize("size", [1, 2, 3, 7, 64, len(HOSTILE)])
def test_observe_filter_removes_control_strings_across_any_chunk_split_and_keeps_csi_sgr_and_utf8(size):
    keep = _load_workers().ControlStringFilter()
    out = b"".join(keep.feed(HOSTILE[i:i + size]) for i in range(0, len(HOSTILE), size))
    assert out == KEPT


def test_observe_filter_removes_the_c1_forms_raw_and_utf8_encoded():
    workers = _load_workers()
    for intro in (0x9D, 0x90, 0x9F, 0x9E, 0x98):
        for prefix in (bytes((intro,)), bytes((0xC2, intro))):
            for end in (b"\x07", b"\x9c", b"\xc2\x9c", b"\x1b\\", b"\x18"):
                keep = workers.ControlStringFilter()
                assert keep.feed(b"a" + prefix + b"52;c;eA==" + end + b"b") == b"ab", (prefix, end)
    # A C1 byte that is a UTF-8 continuation byte is text: U+0450 is D1 90, U+1F61D is F0 9F 98 9D.
    keep = workers.ControlStringFilter()
    assert keep.feed("ѐ \U0001F61D x".encode()) == "ѐ \U0001F61D x".encode()


def test_observe_filter_gives_up_an_unterminated_string_at_its_bound():
    workers = _load_workers()
    keep = workers.ControlStringFilter(limit=16)
    # Dropped up to the bound, then output resumes: a lost terminator cannot blank the view.
    assert keep.feed(b"x\x1b]52;c;" + b"A" * 10) == b"x"
    assert keep.feed(b"BB") == b""  # the 16th and 17th bytes: the bound passed, the string is given up
    assert keep.feed(b"after") == b"after"
    assert workers.STRING_LIMIT == 4096
    # ESC then anything but a backslash ends the string and is a new sequence: kept when it is CSI.
    keep = workers.ControlStringFilter()
    assert keep.feed(b"\x1b]0;t\x1b[1mbold") == b"\x1b[1mbold"
    # A held ESC or 0xC2 at a chunk's end is decided by the next chunk.
    assert keep.feed(b"x\x1b") == b"x" and keep.feed(b"]0;y\x07z\xc2") == b"z" and keep.feed(b"\xa9") == b"\xc2\xa9"


REJOIN = {  # text after a removed string must not complete a sequence with a byte held before it
    "esc-esc": b"\x1b\x1b]junk\x07]52;c;PAYLOAD\x07",
    "esc-esc-in-string": b"\x1b]a\x1b\x1b]junk\x07]52;c;PAYLOAD\x07",
    "esc-esc-dcs": b"\x1b\x1b_junk\x07Pq PAYLOAD\x1b\\",
    "c2-c2": b"\xc2\xc2\x9djunk\x07\x9d52;c;PAYLOAD\x07",
    "c2-esc": b"\xc2\x1b]junk\x07\x9d52;c;PAYLOAD\x07",
    "esc-other": b"\x1bZ\x1b]junk\x07]52;c;PAYLOAD\x07",
}


@pytest.mark.parametrize("name", sorted(REJOIN))
def test_observe_filter_never_emits_a_held_esc_or_lead_byte_alone(name):
    data = REJOIN[name]
    workers = _load_workers()
    for size in range(1, len(data) + 1):
        keep = workers.ControlStringFilter()
        out = b"".join(keep.feed(data[i:i + size]) for i in range(0, len(data), size)) + keep.feed(b" END")
        assert not re.search(rb"\x1b[\]P_^X]|\xc2[\x90\x98\x9d\x9e\x9f]", out), (size, out)
        assert out.endswith(b" END") and b"\xc2" not in out and b"\x1b" not in out.replace(b"\x1b[", b""), (size, out)


def test_observe_runs_hc_attach_observe_on_a_pty_and_filters_what_it_shows(tmp_path):
    fake = tmp_path / "hc"
    fake.write_text("#!/bin/sh\nprintf '%s|%s|' \"$*\" \"${HC_SOCKET-own}\"\n"
                    "[ -t 1 ] && printf 'tty|'\nprintf '\\033]52;c;eA==\\007\\033[31mRED\\033[0m\\n'\n")
    fake.chmod(0o755)
    env = {**os.environ, "MFR_HC_BIN": str(fake), "MFR_WORKERS_HC_SOCKET": "/run/mfr-hc/hc.sock",
           "HC_SOCKET": "/elsewhere"}
    script = str(REPO / "images/devkit/bin/mfr-agent-workers")

    def observe(*args):
        return subprocess.run([sys.executable, script, "observe", *args], env=env, capture_output=True,
                              stdin=subprocess.DEVNULL, check=False, timeout=30)
    worker = observe("w-1")
    assert (worker.returncode, worker.stdout) == (0, b"attach --observe w-1|/run/mfr-hc/hc.sock|tty|\x1b[31mRED\x1b[0m\r\n")
    ctl = observe("controller/ctl")
    assert ctl.stdout == b"attach --observe ctl|own|tty|\x1b[31mRED\x1b[0m\r\n"
    listed = observe()
    assert listed.stdout == (b"workers:\nls|/run/mfr-hc/hc.sock|\x1b[31mRED\x1b[0m\n"
                             b"controller (attach as controller/<name>):\nls|own|\x1b[31mRED\x1b[0m\n")
    for bad in ("../x", "controller/dev/t1", "w-1; sh", "controller/"):
        refused = observe(bad)
        assert (refused.returncode, refused.stderr) == (
            2, b"mfr-agent-workers: name one terminal (for example w-1) or nothing to list them\n"), bad


def test_the_example_site_env_renders_once_its_kit_placeholders_are_filled(tmp_path):
    example = (REPO / "scripts/devkit/agents-vm.env.example").read_text()
    # Only documentation addresses (RFC 5737) in the committed example.
    for address in re.findall(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", example):
        assert address.startswith(("192.0.2.", "198.51.100.", "203.0.113.")) or address == "127.0.0.1", address
    filled = example.replace("<kit key>", "testkey").replace("<64 hex from devkit-pin.txt>", "cd" * 32)
    path = tmp_path / "site.env"
    path.write_text(filled)
    assert vm.main(["render-fence", "--site-env", str(path), "--uid", "1500", "--out", str(tmp_path / "f")]) == 0


def _preflight_root(tmp_path, *, subuid="agents:100000:65536\n", controllers="cpuset cpu io memory pids\n",
                    linger=True):
    root = tmp_path / "root"
    (root / "etc").mkdir(parents=True)
    (root / "etc/subuid").write_text(subuid)
    (root / "etc/subgid").write_text("agents:100000:65536\n")
    (root / "sys/fs/cgroup").mkdir(parents=True)
    (root / "sys/fs/cgroup/cgroup.controllers").write_text("cpu memory pids\n")
    service = root / "sys/fs/cgroup/user.slice/user-1500.slice/user@1500.service"
    service.mkdir(parents=True)
    (service / "cgroup.controllers").write_text(controllers)
    (root / "var/lib/systemd/linger").mkdir(parents=True)
    if linger:
        (root / "var/lib/systemd/linger/agents").touch()
    return root


@pytest.mark.parametrize("knobs, message", [
    ({}, None),
    ({"controllers": "cpu pids\n"}, ("user@1500.service does not delegate memory: --memory, --cpus and the pids "
                                    "limit would be silently unenforced")),
    ({"linger": False}, "linger is off for agents"),
    ({"subuid": "agents:100000:1000\n"}, "/etc/subuid gives agents no range of at least 65536 ids"),
])
def test_preflight_fails_clearly_without_delegation_linger_or_subids(tmp_path, capsys, knobs, message):
    root = _preflight_root(tmp_path, **knobs)
    rc = vm.main(["preflight", "--site-env", str(_site(tmp_path)), "--uid", "1500", "--root", str(root)])
    err = capsys.readouterr().err
    if message is None:
        assert rc == 0 and err == ""
    else:
        assert rc == 2 and err.startswith("agents-vm: preflight failed: ") and message in err

def test_the_advisor_container_reads_work_read_only_and_holds_no_gitlab_secret(tmp_path):
    site = vm.load_site(_site(tmp_path, MFR_VM_ADVISOR_MODEL="off"))
    decisions = ["--volume=/etc/mfr-agents/standing-decisions.md:/etc/mfr-agents/standing-decisions.md:ro",
                 "--env=MFR_DECISIONS_FILE=/etc/mfr-agents/standing-decisions.md"]
    argv = vm.advisor_args(site, decisions)
    assert argv[:6] == ["podman", "run", "-d", "--name", "mfr-advisor", "--init"]
    assert argv[-3:] == ["localhost/qdrant-pdf-rag-devkit:testkey", "mfr-advisor", "watch"]
    assert {"--pull=never", "--restart=on-failure", "--cap-drop=all", "--security-opt=no-new-privileges",
            "--userns=keep-id:uid=1000770000,gid=0", "--user=1000770000:0", "--network=none",
            "--cpus=1", "--memory=1024m", "--memory-swap=1024m", "--pids-limit=256"} <= set(argv)
    assert _flag_values(argv, "--volume=") == [
        "/home/agents/work:/work:ro,z", "/home/agents/side/notes:/srv/mfr-notes:z",
        "/home/agents/side/advisor:/srv/mfr-advisor:Z", "/home/agents/side/hc:/run/mfr-hc:ro,z",
        "/home/agents/side/acks:/srv/mfr-acks:ro,z",
        "/etc/mfr-agents/standing-decisions.md:/etc/mfr-agents/standing-decisions.md:ro"]
    # The controller's acknowledgements, read-only here and in mfr-agents, whose mfr-gitlab mr-draft counts
    # only the notes still open; no worker can write one.
    assert "--env=MFR_ADVISOR_ACKS=/srv/mfr-acks/acks.jsonl" in argv
    assert [a for a in vm.run_args(site) if "acks" in a] == [
        "--volume=/home/agents/side/acks:/srv/mfr-acks:ro,z", "--env=MFR_NOTES_ACKS=/srv/mfr-acks/acks.jsonl"]
    assert [a for a in vm.run_args(vm.load_site(_site(tmp_path, MFR_VM_VOLUME_LABEL="none"))) if "acks" in a] == [
        "--volume=/home/agents/side/acks:/srv/mfr-acks:ro", "--env=MFR_NOTES_ACKS=/srv/mfr-acks/acks.jsonl"]
    assert not [a for a in vm.run_args(vm.load_site(_site(tmp_path, MFR_VM_ADVISOR="off"))) if "acks" in a.lower()]
    # The model stage is off: no key, no network, no LiteLLM address, and never a GitLab secret.
    assert _flag_values(argv, "--secret=") == [] and not [a for a in argv if "LLM" in a or "gitlab" in a.lower()]
    # The advisor reaches only the workers' hc core (labels); it never types into the controller.
    assert {"--env=MFR_ADVISOR_MODEL=off", "--env=MFR_ADVISOR_SEND=off",
            "--env=MFR_ADVISOR_HC_SOCKET=/run/mfr-hc/hc.sock"} <= set(argv)
    assert not [a for a in argv if "ADVISOR_CONTROLLER" in a or "/home/agents/side/controller" in a]
    # mfr-agents sees the notes read-only inside its /work.
    assert "--volume=/home/agents/side/notes:/work/.mfr/notes:ro,z" in vm.run_args(site)
    # The model stage is off by default (until the site's gate record exists); on, the parser still has no
    # network and no key: it shares only the relay's spool and is told the model's name for the gate record.
    default = vm.load_site(_site(tmp_path))
    assert default.advisor_model is False and "--env=MFR_ADVISOR_MODEL=off" in vm.advisor_args(default, [])
    on = vm.advisor_args(vm.load_site(_site(tmp_path, MFR_VM_ADVISOR_MODEL="on")), [])
    assert _flag_values(on, "--secret=") == [] and "--network=none" in on
    assert [a for a in on if a.startswith("--network")] == ["--network=none"]
    assert not [a for a in on if "LLM_BASE_URL" in a or "KEY" in a or "litellm" in a]
    assert {"--env=MFR_ADVISOR_MODEL=on", "--env=MFR_ADVISOR_SEND=off", "--env=MFR_LLM_MODEL=site-reasoning",
            "--env=MFR_ADVISOR_LLM_SPOOL=/srv/mfr-advisor-llm"} <= set(on)
    assert _flag_values(on, "--volume=")[-1] == "/home/agents/side/advisor-llm:/srv/mfr-advisor-llm:z"
    assert not [a for a in on if "GATE" in a]  # no gate record on this host: none is mounted
    # By default no line about a new note is typed: the controller reads the digest each collect prints.
    assert default.advisor_send == "off" and "--env=MFR_ADVISOR_SEND=off" in vm.controller_args(default)
    # With controller, the line is the controller's own: its keeper relays into its terminal.
    relay_site = vm.load_site(_site(tmp_path, MFR_VM_ADVISOR_SEND="controller", MFR_VM_ADVISOR_CONTROLLER="w-ctl"))
    ctl = vm.controller_args(relay_site)
    assert "--volume=/home/agents/side/notes:/work/.mfr/notes:ro,z" in ctl
    assert {"--env=MFR_ADVISOR_SEND=controller", "--env=MFR_ADVISOR_CONTROLLER=w-ctl"} <= set(ctl)
    assert "mfr-notes relay" in vm.keeper("022", relay=True)[-1] and "relay" not in vm.keeper("022")[-1]
    plain = vm.advisor_args(vm.load_site(_site(tmp_path, MFR_VM_VOLUME_LABEL="none", MFR_VM_ADVISOR_MODEL="off")), [])
    assert _flag_values(plain, "--volume=") == ["/home/agents/work:/work:ro", "/home/agents/side/notes:/srv/mfr-notes",
                                                "/home/agents/side/advisor:/srv/mfr-advisor",
                                                "/home/agents/side/hc:/run/mfr-hc:ro", "/home/agents/side/acks:/srv/mfr-acks:ro"]
    off = vm.load_site(_site(tmp_path, MFR_VM_ADVISOR="off"))
    assert [name for name, _ in vm.side_containers(off, True)] == ["mfr-gitlab-broker"]
    assert [name for name, _ in vm.side_containers(site, False)] == ["mfr-advisor"]


def test_the_model_stage_is_off_by_default_until_a_calibration_gate_record_exists(tmp_path):
    """Off unless the site says on: in the kit's site defaults, its example, and the advisor itself. A gate
    record alone does not turn it on (the admin sets MFR_VM_ADVISOR_MODEL=on with it)."""
    gate = tmp_path / "advisor-gate.json"
    gate.write_text(json.dumps(_gate(C1={"seeded_cases": 3, "seeded_found": [3, 3, 3], "clean_false": 0})))
    site = vm.load_site(_site(tmp_path, MFR_VM_ADVISOR_GATE=str(gate)))
    assert site.advisor_model is False and site.advisor is True
    assert [name for name, _ in vm.side_containers(site, True)] == ["mfr-gitlab-broker", "mfr-advisor"]
    assert "--env=MFR_ADVISOR_MODEL=off" in vm.advisor_args(site, [])
    assert adv.Config({"MFR_ADVISOR_GATE_FILE": str(gate)}).model == "off"
    assert adv.Config({"MFR_ADVISOR_MODEL": "on"}).model == "on"
    example = (REPO / "scripts/devkit/agents-vm.env.example").read_text()
    assert "\nMFR_VM_ADVISOR_MODEL=off\n" in example and "\nMFR_VM_ADVISOR_MODEL=on\n" not in example
    assert vm.load_site(_site(tmp_path, MFR_VM_ADVISOR_MODEL="on")).advisor_model is True


def test_the_model_relay_alone_holds_the_key_and_mounts_only_the_spool(tmp_path):
    """mfr-advisor-llm: the LiteLLM key, the site's URL and model and a network, and of the files only
    the spool it shares with the advisor; no /work, notes, decisions or GitLab secret."""
    site = vm.load_site(_site(tmp_path, MFR_VM_ADVISOR_MODEL="on"))
    argv = vm.relay_args(site)
    assert argv[:6] == ["podman", "run", "-d", "--name", "mfr-advisor-llm", "--init"]
    assert argv[-2:] == ["localhost/qdrant-pdf-rag-devkit:testkey", "mfr-advisor-llm"]
    assert {"--pull=never", "--restart=on-failure", "--cap-drop=all", "--security-opt=no-new-privileges",
            "--userns=keep-id:uid=1000770000,gid=0", "--user=1000770000:0", "--read-only",
            f"--security-opt=seccomp={site.side / 'seccomp-no-userns.json'}",
            "--cpus=1", "--memory=256m", "--memory-swap=256m", "--pids-limit=64"} <= set(argv)
    assert _flag_values(argv, "--volume=") == ["/home/agents/side/advisor-llm:/srv/mfr-advisor-llm:z"]
    assert not [a for a in argv if a.startswith("--network")]  # the default network, under the egress fence
    # Today the workers' dev key (no second key exists); a key of its own is one site line.
    assert _flag_values(argv, "--secret=") == ["mfr-dev-litellm"]
    assert {"--env=MFR_LLM_BASE_URL=https://litellm.site.example/v1", "--env=MFR_LLM_MODEL=site-reasoning",
            "--env=MFR_ADVISOR_LLM_KEY_FILE=/run/secrets/mfr-dev-litellm",
            "--env=MFR_ADVISOR_LLM_SPOOL=/srv/mfr-advisor-llm", "--env=KUBECONFIG=/dev/null"} <= set(argv)
    assert not [a for a in argv if "/work" in a or "notes" in a or "decisions" in a.lower() or "gitlab" in a.lower()]
    own = vm.relay_args(vm.load_site(_site(tmp_path, MFR_VM_ADVISOR_MODEL="on",
                                           MFR_VM_ADVISOR_LLM_SECRET="mfr-advisor-litellm")))
    assert _flag_values(own, "--secret=") == ["mfr-advisor-litellm"]
    assert "--env=MFR_ADVISOR_LLM_KEY_FILE=/run/secrets/mfr-advisor-litellm" in own
    # The relay starts before the advisor, and only with the model stage on and its secret present.
    assert [name for name, _ in vm.side_containers(site, True)] == ["mfr-gitlab-broker", "mfr-advisor-llm",
                                                                   "mfr-advisor"]
    unkeyed = vm.side_containers(site, False, relay_secret=False)
    assert [name for name, _ in unkeyed] == ["mfr-advisor"] and "--env=MFR_ADVISOR_MODEL=off" in unkeyed[0][1]
    # The model stage is off by default, and off the advisor runs alone.
    assert [name for name, _ in vm.side_containers(vm.load_site(_site(tmp_path)), False)] == ["mfr-advisor"]
    off = vm.load_site(_site(tmp_path, MFR_VM_ADVISOR_MODEL="off"))
    assert [name for name, _ in vm.side_containers(off, False)] == ["mfr-advisor"]


def test_start_with_the_model_stage_runs_the_relay_before_the_advisor_or_says_the_stage_is_unconfigured(
        start_host, capsys, monkeypatch):
    text = start_host["site"].read_text()
    start_host["site"].write_text(text + "MFR_VM_ADVISOR_MODEL=on\nMFR_VM_ADVISOR_LLM_SECRET=mfr-advisor-litellm\n")
    assert vm.main(["start", "--site-env", str(start_host["site"])]) == 0
    site = vm.load_site(start_host["site"])
    lines = start_host["log"].read_text().splitlines()
    assert "podman secret exists mfr-advisor-litellm" in lines
    assert [line for line in lines if line.startswith("podman run --rm") and "mfr-advisor-llm" in line]
    runs = [line for line in lines if line.startswith("podman run -d")]
    assert [line.split("--name ", 1)[1].split()[0] for line in runs] == [
        "mfr-gitlab-broker", "mfr-advisor-llm", "mfr-advisor", "mfr-agents", "mfr-controller"]
    relay, advisor = runs[1].split(), runs[2].split()
    assert "--secret=mfr-advisor-litellm" in relay and "--network=none" in advisor
    assert not [a for a in advisor if a.startswith("--secret")]
    assert (site.side / "advisor-llm").is_dir()
    # Without the relay's secret: no relay, the advisor's model stage off, and start says so.
    capsys.readouterr()
    start_host["log"].unlink()
    monkeypatch.setenv("FAKE_NO_RELAY_SECRET", "1")
    assert vm.main(["start", "--site-env", str(start_host["site"])]) == 0
    assert ("start: advisor-model=unconfigured (no Podman secret mfr-advisor-litellm, MFR_VM_ADVISOR_LLM_SECRET); "
            "the advisor runs its mechanical checks only") in capsys.readouterr().out.splitlines()
    runs = [line for line in start_host["log"].read_text().splitlines() if line.startswith("podman run -d")]
    assert [line.split("--name ", 1)[1].split()[0] for line in runs] == [
        "mfr-gitlab-broker", "mfr-advisor", "mfr-agents", "mfr-controller"]
    assert "--env=MFR_ADVISOR_MODEL=off" in runs[1] and "--network=none" in runs[1]
    # A kit without the relay: a fixed refusal before any container.
    monkeypatch.delenv("FAKE_NO_RELAY_SECRET")
    monkeypatch.setenv("FAKE_NO_RELAY_TOOL", "1")
    start_host["log"].unlink()
    assert vm.main(["start", "--site-env", str(start_host["site"])]) == 2
    assert capsys.readouterr().err == ("agents-vm: the kit image lacks mfr-advisor-llm; load a kit built from this "
                                       "release, or set MFR_VM_ADVISOR_MODEL=off "
                                       "(docs/agents-vm.md#load-the-kit-image)\n")
    assert not [line for line in start_host["log"].read_text().splitlines() if line.startswith("podman run -d")]


def test_controller_container_runs_as_its_own_uid_with_work_and_the_workers_core_read_only(tmp_path):
    site = vm.load_site(_site(tmp_path))
    argv = vm.controller_args(site)
    assert argv[:6] == ["podman", "run", "-d", "--name", "mfr-controller", "--init"]
    assert {"--pull=never", "--cap-drop=all", "--security-opt=no-new-privileges",
            "--userns=keep-id:uid=1000770000,gid=0", "--user=2000:2000", "--group-add=0",
            "--cpus=2", "--memory=2048m", "--memory-swap=2048m", "--pids-limit=1024"} <= set(argv)
    # Its own HOME (chowned to its uid), nothing of the workers' writable.
    assert _flag_values(argv, "--volume=") == [
        "/home/agents/side/controller:/home/ctl:U,Z", "/home/agents/work:/work:ro,z",
        "/home/agents/side/hc:/run/mfr-hc:ro,z", "/home/agents/side/run:/run/mfr:z",
        "/home/agents/side/notes:/work/.mfr/notes:ro,z", "/home/agents/side/acks:/srv/mfr-acks:U,z"]
    assert "--env=MFR_NOTES_ACKS=/srv/mfr-acks/acks.jsonl" in argv
    assert {"--env=HOME=/home/ctl", "--env=KUBECONFIG=/dev/null", "--env=MFR_WORKERS_HC_SOCKET=/run/mfr-hc/hc.sock",
            "--env=MFR_LEDGER_DIR=/home/ctl/ledger", "--env=MFR_LLM_MODEL=site-reasoning"} <= set(argv)
    assert not [a for a in argv if a.startswith("--env=HC_")]
    # The dev LiteLLM key only; never the GitLab token (the broker's socket is enough).
    assert _flag_values(argv, "--secret=") == ["mfr-dev-litellm"] and "gitlab" not in " ".join(argv).lower()
    plain = vm.controller_args(vm.load_site(_site(tmp_path, MFR_VM_VOLUME_LABEL="none", MFR_VM_ADVISOR="off")))
    assert _flag_values(plain, "--volume=") == ["/home/agents/side/controller:/home/ctl:U", "/home/agents/work:/work:ro",
                                                "/home/agents/side/hc:/run/mfr-hc:ro", "/home/agents/side/run:/run/mfr"]
    # mfr-agents shares its hc core's socket (group-writable, umask 002); the controller's core stays private.
    run = vm.run_args(site)
    assert "--volume=/home/agents/side/hc:/run/mfr-hc:z" in run and "--env=HC_SOCKET=/run/mfr-hc/hc.sock" in run
    assert not [a for a in run if "/home/ctl" in a or "side/controller" in a]
    assert vm.keeper("002")[-1].startswith("umask 002;") and vm.keeper("022")[-1].startswith("umask 022;")


def test_start_runs_the_controller_last_with_its_keeper_and_a_private_hc_directory(start_host):
    assert vm.main(["start", "--site-env", str(start_host["site"])]) == 0
    site = vm.load_site(start_host["site"])
    runs = [line for line in start_host["log"].read_text().splitlines() if line.startswith("podman run -d")]
    agents, controller = runs[-2], runs[-1]
    assert "--name mfr-controller " in controller and "--name mfr-agents " in agents
    assert agents.split(site.image, 1)[1].startswith(" sh -c umask 002;")
    assert controller.split(site.image, 1)[1].startswith(" sh -c umask 022;")
    assert "mfr-notes relay" not in controller  # the per-note line is off by default: the digest replaces it
    assert (site.side / "hc").stat().st_mode & 0o777 == 0o770 and (site.side / "controller").is_dir()


@pytest.mark.parametrize("override, message", [
    ({"MFR_VM_ADVISOR": "yes"}, "MFR_VM_ADVISOR is on or off"),
    ({"MFR_VM_ADVISOR_MODEL": "1"}, "MFR_VM_ADVISOR_MODEL is on or off"),
    ({"MFR_VM_ADVISOR_SEND": "workers"}, "MFR_VM_ADVISOR_SEND is off or controller"),
    ({"MFR_VM_ADVISOR_CONTROLLER": "a b"}, "MFR_VM_ADVISOR_CONTROLLER is not an hc terminal name"),
    ({"MFR_VM_ADVISOR_CONTROLLER": "dev/t1"}, "MFR_VM_ADVISOR_CONTROLLER is not an hc terminal name"),
    ({"MFR_VM_ADVISOR_LLM_SECRET": "a,target=/x"}, "MFR_VM_ADVISOR_LLM_SECRET is not a Podman secret name"),
    ({"MFR_VM_ADVISOR_LLM_SECRET": "../key"}, "MFR_VM_ADVISOR_LLM_SECRET is not a Podman secret name"),
    ({"MFR_VM_ADVISOR_LLM_SECRET": "mfr-gitlab-credentials"},
     "MFR_VM_ADVISOR_LLM_SECRET names the GitLab token; it names a LiteLLM key"),
])
def test_site_refuses_advisor_keys_it_cannot_pass_on_safely(tmp_path, override, message):
    with pytest.raises(vm.Refused, match=f"^{re.escape(message)}$"):
        vm.load_site(_site(tmp_path, **override))


def test_the_advisor_mounts_the_sites_gate_record_read_only_when_it_exists(tmp_path):
    gate = tmp_path / "gate/advisor-gate.json"
    site = vm.load_site(_site(tmp_path, MFR_VM_ADVISOR_GATE=str(gate)))
    assert not [a for a in vm.advisor_args(site, []) if "gate" in a.lower()]  # absent: notes stay UNVALIDATED
    gate.parent.mkdir()
    gate.write_text("{}")
    argv = vm.advisor_args(site, [])
    assert [a for a in argv if "gate" in a.lower()] == [f"--volume={gate}:{gate}:ro",
                                                        f"--env=MFR_ADVISOR_GATE_FILE={gate}"]
    # Only the advisor reads it.
    assert not [a for a in vm.run_args(site) + vm.controller_args(site) if "gate" in a.lower()]
    gate.unlink()
    gate.mkdir()
    with pytest.raises(vm.Refused, match="^MFR_VM_ADVISOR_GATE is not a regular file"):
        vm.advisor_args(site, [])
    for inside in ("/home/agents/work/gate.json", "/home/agents/side/gate.json"):
        with pytest.raises(vm.Refused, match="^MFR_VM_ADVISOR_GATE lies inside MFR_VM_WORK or MFR_VM_SIDE"):
            vm.load_site(_site(tmp_path, MFR_VM_ADVISOR_GATE=inside))
    with pytest.raises(vm.Refused, match="^MFR_VM_ADVISOR_GATE is not an absolute path"):
        vm.load_site(_site(tmp_path, MFR_VM_ADVISOR_GATE="gate.json"))


def test_start_runs_the_advisor_and_creates_the_notes_mount_point_without_following_links(start_host, capsys,
                                                                                            monkeypatch):
    assert vm.main(["start", "--site-env", str(start_host["site"])]) == 0
    site = vm.load_site(start_host["site"])
    assert (site.work / ".mfr/notes").is_dir() and (site.side / "notes").is_dir()
    assert (site.side / "advisor/home").is_dir()
    # A kit without the advisor's tools: a fixed refusal before any container, unless the site turns it off.
    start_host["log"].unlink()
    monkeypatch.setenv("FAKE_NO_ADVISOR_TOOLS", "1")
    assert vm.main(["start", "--site-env", str(start_host["site"])]) == 2
    assert capsys.readouterr().err == ("agents-vm: the kit image lacks mfr-advisor or mfr-notes; load a kit built "
                                       "from this release, or set MFR_VM_ADVISOR=off "
                                       "(docs/agents-vm.md#load-the-kit-image)\n")
    assert not [line for line in start_host["log"].read_text().splitlines() if line.startswith("podman run -d")]
    text = start_host["site"].read_text()
    start_host["site"].write_text(text + "MFR_VM_ADVISOR=off\n")
    assert vm.main(["start", "--site-env", str(start_host["site"])]) == 0
    runs = [line for line in start_host["log"].read_text().splitlines() if line.startswith("podman run -d")]
    assert [line.split("--name ", 1)[1].split()[0] for line in runs] == ["mfr-gitlab-broker", "mfr-agents",
                                                                          "mfr-controller"]
    # A link the workers left at the mount point is refused, never followed.
    monkeypatch.delenv("FAKE_NO_ADVISOR_TOOLS")
    start_host["site"].write_text(text)
    shutil.rmtree(site.work / ".mfr")
    elsewhere = start_host["site"].parent / "elsewhere"
    elsewhere.mkdir()
    (site.work / ".mfr").symlink_to(elsewhere, target_is_directory=True)
    start_host["log"].unlink()
    assert vm.main(["start", "--site-env", str(start_host["site"])]) == 2
    assert capsys.readouterr().err == ("agents-vm: the notes mount point MFR_VM_WORK/.mfr/notes is not a plain "
                                       "directory; remove it (docs/agents-vm.md#advisor)\n")
    assert list(elsewhere.iterdir()) == []
    assert not [line for line in start_host["log"].read_text().splitlines() if line.startswith("podman run -d")]
