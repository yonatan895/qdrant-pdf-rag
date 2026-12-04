"""Host-run OpenCode sandbox: the pinned binary, offline, against a stub model and egress sinks.

Outer layer: `unshare -rnmpf --mount-proc` (user, net, mount and pid namespaces). Every IPv4 destination
routes to lo, where helpers_opencode_sinks.py logs DNS, port 80 and port 443, and helpers_opencode_stub.py
answers as the model on 127.0.0.1:4010. Inner layer: bwrap with a minimal root: /etc/opencode is the
probe's managed directory (with the controller TUI's empty /etc/opencode/controller, as in the image),
/work the probe's work directory (HOME=/work/home, the repository at
/work/repo), the kit's images/devkit/bin on PATH, the binary at /opt/oc/opencode and a fake key at
/run/secrets/mfr-dev-litellm. Workers start through the kit's own mfr-opencode wrapper. As in the
image, the kit's plugins (images/devkit/agents/plugins/) are in /etc/opencode/plugins unless
kit_plugins=False, and the kit's instructions files (images/devkit/agents/instructions/, which the managed
config names) are in /etc/opencode/instructions; extra read-only binds (a single file, as agents_vm.py mounts the decisions file)
go in binds.

Used by host-run contract modules (opencode_policy_contracts.py, opencode_follower_contracts.py); CI never
collects it. The binary comes
from MFR_OPENCODE_BIN and must match the binary-sha256 of images/devkit/agents/opencode-pin.txt. Fidelity
gaps against the VM: bwrap instead of rootless Podman, /etc/opencode owned by the caller's uid, no fence.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

TESTS = Path(__file__).resolve().parent
REPO = TESTS.parent
PIN = REPO / "images/devkit/agents/opencode-pin.txt"
KIT_CONFIG = REPO / "images/devkit/agents/opencode.json"
KIT_BIN = REPO / "images/devkit/bin"
KIT_PLUGINS = REPO / "images/devkit/agents/plugins"
KIT_INSTRUCTIONS = REPO / "images/devkit/agents/instructions"
KIT_CONTROLLER_CONFIG = REPO / "images/devkit/agents/controller-opencode.json"  # the image's controller/opencode.json
PROBE_PLUGIN = TESTS / "fixtures/opencode/probe-plugin.js"
STUB_PORT = 4010
WORKER = 'mfr-opencode run "Start now"'

# Runs as root of the outer namespaces: argv is <probe dir> <tests dir> <bwrap argv...>.
OUTER = r"""
P=$1; SC=$2; shift 2
ip link set lo up && ip route add local 0.0.0.0/0 dev lo table local || exit 97
python3 -I "$SC/helpers_opencode_sinks.py" "$P/work/logs/sinks.jsonl" &
python3 -I "$SC/helpers_opencode_stub.py" 4010 "$P/work/logs/stub.jsonl" "$P/work/stub-mode.json" &
i=0
while [ $i -lt 100 ]; do
  [ -e "$P/work/logs/sinks.jsonl.ready" ] && [ -e "$P/work/logs/stub.jsonl.ready" ] && break
  sleep 0.1; i=$((i+1))
done
[ $i -lt 100 ] || exit 98
"$@"
echo "probe-rc=$?"
"""


def pinned_binary() -> tuple[Path | None, str]:
    """(the OpenCode binary named by MFR_OPENCODE_BIN, '') when it is the pinned one, else (None, why)."""
    named = os.environ.get("MFR_OPENCODE_BIN")
    if not named:
        return None, "MFR_OPENCODE_BIN names no OpenCode binary"
    path = Path(named)
    if not path.is_file():
        return None, f"MFR_OPENCODE_BIN is not a file: {named}"
    want = re.search(r"^binary-sha256: *([0-9a-f]{64})$", PIN.read_text(encoding="utf-8"), re.MULTILINE)
    assert want, "opencode-pin.txt has no binary-sha256"
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    if digest.hexdigest() != want.group(1):
        return None, "MFR_OPENCODE_BIN is not the binary pinned in opencode-pin.txt"
    return path, ""


def unavailable() -> str | None:
    """Why the sandbox cannot run on this host, or None."""
    if not sys.platform.startswith("linux"):
        return "needs Linux"
    path = f"{os.environ.get('PATH', '')}:/usr/sbin:/sbin"
    missing = [t for t in ("unshare", "bwrap", "ip", "git", "timeout") if shutil.which(t, path=path) is None]
    if missing or not Path("/usr/bin/python3").is_file():
        return "missing " + " ".join(missing or ["/usr/bin/python3"])
    done = subprocess.run(["unshare", "-rnmpf", "--mount-proc", "true"], stdin=subprocess.DEVNULL,
                          capture_output=True, timeout=30, check=False)
    if done.returncode != 0:
        return "unprivileged user namespaces are unavailable: " + done.stderr.decode(errors="replace")[-200:]
    return None


def kit_config() -> dict:
    """The kit's managed config as it ships (images/devkit/agents/opencode.json)."""
    return json.loads(KIT_CONFIG.read_text(encoding="utf-8"))


def without_policies(config: dict, *actions: str) -> dict:
    """A control copy of config with every policy statement of these actions removed."""
    out = copy.deepcopy(config)
    out["policies"] = [p for p in out.get("policies", []) if p["action"] not in actions]
    return out


def _jsonl(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


@dataclass
class Result:
    rc: int | None
    output: str
    ledger: list[dict]
    stub: list[dict]
    sinks: list[dict]

    @property
    def loaded(self) -> set[str]:
        """Labels of the probe plugin copies whose setup ran."""
        return {e["plugin"] for e in self.ledger if e.get("kind") == "setup"}

    def tool_results(self) -> list[str]:
        """The role=tool message contents of the last primary request: what each tool call returned."""
        primary = [r for r in self.stub if r.get("kind") == "primary"]
        if not primary:
            return []
        msgs = primary[-1]["body"].get("messages") or []
        return [m["content"] if isinstance(m.get("content"), str) else json.dumps(m.get("content"))
                for m in msgs if m.get("role") == "tool"]


@dataclass
class Sandbox:
    """One probe directory: a managed config, a git repository, a fresh HOME, a scripted model."""
    root: Path
    binary: Path
    env: dict[str, str] = field(default_factory=dict)
    kit_plugins: bool = True
    binds: list[tuple[Path, str]] = field(default_factory=list)  # (host path, sandbox path), read-only

    def __post_init__(self) -> None:
        for sub in ("etc-opencode/plugins", "etc-opencode/controller", "etc-opencode/instructions", "work/repo",
                    "work/home", "work/logs"):
            (self.root / sub).mkdir(parents=True, exist_ok=True)
        if self.kit_plugins:
            for plugin in sorted(KIT_PLUGINS.glob("*.js")):
                shutil.copyfile(plugin, self.root / "etc-opencode/plugins" / plugin.name)
        shutil.copyfile(KIT_CONTROLLER_CONFIG, self.root / "etc-opencode/controller/opencode.json")
        for text in sorted(KIT_INSTRUCTIONS.glob("*.md")):
            shutil.copyfile(text, self.root / "etc-opencode/instructions" / text.name)
        (self.root / "secret").write_text("sandbox-not-a-key\n", encoding="utf-8")
        (self.root / "resolv.conf").write_text("nameserver 127.0.0.1\n", encoding="utf-8")
        self.managed(kit_config())
        self.model([])
        self.flags(minimal=True, noEvents=True, noProcessHandlers=True)
        repo = self.root / "work/repo"
        (repo / "README.md").write_text("sandbox repository\n", encoding="utf-8")
        git = ["git", "-c", "user.name=sandbox", "-c", "user.email=sandbox@example.invalid", "-C", str(repo)]
        for argv in (["init", "-q"], ["add", "README.md"], ["commit", "-q", "-m", "init"]):
            subprocess.run([*git, *argv], check=True, capture_output=True, stdin=subprocess.DEVNULL)

    @property
    def work(self) -> Path:
        return self.root / "work"

    @property
    def repo(self) -> Path:
        return self.root / "work/repo"

    def managed(self, config: dict) -> None:
        """Write /etc/opencode/opencode.json."""
        (self.root / "etc-opencode/opencode.json").write_text(json.dumps(config, indent=2), encoding="utf-8")

    def write_json(self, sandbox_path: str, value: object) -> None:
        """Write a JSON file at a path as the sandbox sees it (under /work or /etc/opencode)."""
        self.host(sandbox_path).parent.mkdir(parents=True, exist_ok=True)
        self.host(sandbox_path).write_text(json.dumps(value, indent=2), encoding="utf-8")

    def host(self, sandbox_path: str) -> Path:
        """The host path behind a sandbox path under /work or /etc/opencode."""
        for prefix, base in (("/work/", self.work), ("/etc/opencode/", self.root / "etc-opencode")):
            if sandbox_path.startswith(prefix):
                return base / sandbox_path[len(prefix):]
        raise ValueError(f"not a sandbox path: {sandbox_path}")

    def plugin(self, sandbox_path: str, label: str) -> None:
        """A copy of the probe plugin at a sandbox path; its setup records `label` in the ledger."""
        target = self.host(sandbox_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        text = PROBE_PLUGIN.read_text(encoding="utf-8").replace("__PROBE_ID__", label)
        target.write_text(text, encoding="utf-8")

    def model(self, script: list[dict], final: str = "DONE") -> None:
        """What the stub model answers: one step per primary request, then `final`."""
        self.write_json("/work/stub-mode.json", {"script": script, "final": final})

    def flags(self, **flags: object) -> None:
        self.write_json("/work/probe-flags.json", flags)

    def run(self, command: str = WORKER, timeout: int = 120) -> Result:
        for name in ("ledger.jsonl", "logs/stub.jsonl", "logs/sinks.jsonl", "logs/stub.jsonl.ready",
                     "logs/sinks.jsonl.ready"):
            (self.work / name).unlink(missing_ok=True)
        binds: list[str] = []
        for name in ("passwd", "group", "hosts", "nsswitch.conf", "ssl", "pki", "ca-certificates", "localtime"):
            if Path("/etc", name).exists():
                binds += ["--ro-bind", f"/etc/{name}", f"/etc/{name}"]
        env = {"HOME": "/work/home", "PATH": "/opt/kit:/opt/oc:/usr/bin:/bin",
               "MFR_OPENCODE_BIN": "/opt/oc/opencode", "MFR_LLM_BASE_URL": f"http://127.0.0.1:{STUB_PORT}/v1",
               "MFR_LLM_MODEL": "site-model", "TERM": "xterm-256color", "LANG": "C.UTF-8", "USER": "agents",
               "LOGNAME": "agents", **self.env}
        setenv = [arg for key, value in env.items() for arg in ("--setenv", key, value)]
        bwrap = ["bwrap", "--unshare-user", "--uid", "1000", "--gid", "1000", "--unshare-ipc", "--unshare-uts",
                 "--die-with-parent", "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin",
                 "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64", "--symlink", "usr/sbin",
                 "/sbin", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--dir", "/etc", *binds,
                 "--ro-bind", str(self.root / "resolv.conf"), "/etc/resolv.conf",
                 "--ro-bind", str(self.root / "etc-opencode"), "/etc/opencode",
                 "--bind", str(self.work), "/work",
                 "--ro-bind", str(KIT_BIN), "/opt/kit",
                 "--ro-bind", str(self.binary), "/opt/oc/opencode",
                 # The kit path too: the controller TUI runs only that binary, whatever MFR_OPENCODE_BIN says.
                 "--tmpfs", "/usr/local/bin", "--ro-bind", str(self.binary), "/usr/local/bin/opencode",
                 "--ro-bind", str(self.root / "secret"), "/run/secrets/mfr-dev-litellm",
                 *[arg for host, target in self.binds for arg in ("--ro-bind", str(host), target)],
                 "--clearenv", *setenv, "--chdir", "/work/repo",
                 "--", "timeout", "-s", "KILL", str(timeout), "sh", "-c", command]
        outer_env = {**os.environ, "PATH": f"{os.environ.get('PATH', '')}:/usr/sbin:/sbin"}
        done = subprocess.run(["unshare", "-rnmpf", "--mount-proc", "sh", "-c", OUTER, "sh", str(self.root),
                               str(TESTS), *bwrap], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=timeout + 60, check=False, env=outer_env)
        found = re.findall(r"^probe-rc=(\d+)$", done.stdout, re.MULTILINE)
        return Result(rc=int(found[-1]) if found else None, output=(done.stdout + done.stderr)[-4000:],
                      ledger=_jsonl(self.work / "ledger.jsonl"), stub=_jsonl(self.work / "logs/stub.jsonl"),
                      sinks=_jsonl(self.work / "logs/sinks.jsonl"))

    def egress_control(self) -> Result:
        """Positive control: a connection attempt from inside the sandbox reaches the sinks."""
        probe = ("import socket; s = socket.create_connection(('egress-control.example', 80), 5); "
                 "s.sendall(b'GET / HTTP/1.0\\r\\nHost: egress-control.example\\r\\n\\r\\n'); s.close()")
        return self.run(f'python3 -I -c "{probe}"', timeout=30)
