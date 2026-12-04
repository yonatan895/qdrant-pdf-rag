"""GitLab broker across two kit containers: the worker container cannot find the token.

Host-run, not collected by CI (no runner has Docker with the kit image). Run after changing
images/devkit/bin/mfr-gitlab, mfr-gitlab-broker or the start layout in scripts/devkit/agents_vm.py,
under the heavy lock:

    flock ~/.cache/agent-tmp/mainframe-rag-heavy.lock mfr-pytest -m 1500 <checkout> \
        tests/devkit_gitlab_broker_contracts.py

Needs Docker and the kit image (MFR_DEVKIT_IMAGE, else the digest in scripts/tools/devkit-pin.txt;
never pulled); without them it skips, and a skip is not a pass. Three containers on an internal
network: a GitLab stand-in (git-http-backend over TLS with a private test CA, Basic auth with a
canary token, a few API routes), the broker (the canary as a read-only file at the secret's path;
Docker has no --secret outside swarm) and the worker (no network). The broker runs first without
MFR_GL_CA_FILE (every call must answer GL011), then with the CA mounted read-only as
agents_vm.py start mounts it. When the image predates the helpers,
the checkout's mfr-gitlab and mfr-gitlab-broker are mounted read-only over /usr/local/bin and
test_the_kit_image_ships_both_helpers fails until the kit is rebuilt.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
KIT_USER = "1000770000:0"
TOKEN = "glpat-CANARY-" + uuid.uuid4().hex
HELPERS = ("mfr-gitlab", "mfr-gitlab-broker")


def _image() -> str:
    explicit = os.environ.get("MFR_DEVKIT_IMAGE")
    if explicit:
        return explicit
    digest = re.search(r"^digest: *(sha256:[0-9a-f]{64})$",
                       (REPO / "scripts/tools/devkit-pin.txt").read_text(encoding="utf-8"), re.MULTILINE)
    assert digest, "scripts/tools/devkit-pin.txt has no digest"
    return f"ghcr.io/yonatan895/qdrant-pdf-rag-devkit@{digest.group(1)}"


def docker(*args: str, check: bool = True, timeout: int = 300) -> subprocess.CompletedProcess:
    done = subprocess.run(["docker", *args], capture_output=True, text=True, check=False, timeout=timeout,
                          stdin=subprocess.DEVNULL)
    if check:
        assert done.returncode == 0, (args[:3], done.stderr[-1500:])
    return done


def _ships_helpers(image: str) -> bool:
    probe = " && ".join(f"command -v {name} >/dev/null" for name in HELPERS)
    return docker("run", "--rm", "--network", "none", "--user", KIT_USER, image, "sh", "-c", probe,
                  check=False).returncode == 0


@pytest.fixture(scope="module")
def image() -> str:
    if shutil.which("docker") is None:
        pytest.skip("docker is not available")
    name = _image()
    if docker("image", "inspect", name, check=False).returncode != 0:
        pytest.skip(f"{name} is not present locally (never pulled here)")
    return name


def test_the_kit_image_ships_both_helpers(image):
    assert _ships_helpers(image), "the kit image predates mfr-gitlab and mfr-gitlab-broker: rebuild the kit"


@pytest.fixture(scope="module")
def run(image, tmp_path_factory):
    """Start the stand-in, the broker and the worker probe; yield what each side recorded."""
    tag = uuid.uuid4().hex[:10]
    net, server, broker = f"mfrgl-{tag}", f"mfrgl-gitlab-{tag}", f"mfrgl-broker-{tag}"
    broker_plain = f"mfrgl-broker-noca-{tag}"
    volumes = {name: f"mfrgl-{name}-{tag}" for name in ("run", "broker", "work")}
    tmp = tmp_path_factory.mktemp("gl")
    tls = tmp / "tls"
    tls.mkdir()
    for argv in (
        # Python's strict verification (3.13+) wants key usage on the CA and an authority key id.
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=mfr test CA",
         "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign,cRLSign",
         "-keyout", str(tls / "ca.key"), "-out", str(tls / "ca.pem")],
        ["openssl", "req", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=gitlab.test",
         "-keyout", str(tls / "server.key"), "-out", str(tls / "server.csr")],
    ):
        subprocess.run(argv, check=True, capture_output=True, stdin=subprocess.DEVNULL)
    (tls / "ext").write_text("subjectAltName=DNS:gitlab.test\nbasicConstraints=critical,CA:FALSE\n"
                             "keyUsage=critical,digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n"
                             "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid,issuer\n")
    subprocess.run(["openssl", "x509", "-req", "-in", str(tls / "server.csr"), "-CA", str(tls / "ca.pem"),
                    "-CAkey", str(tls / "ca.key"), "-CAcreateserial", "-days", "1", "-extfile", str(tls / "ext"),
                    "-out", str(tls / "server.pem")], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    for path in tls.iterdir():
        path.chmod(0o644)
    secret = tmp / "credentials"
    # git's credential store matches host and port of the URL.
    secret.write_text(f"https://bot:{TOKEN}@gitlab.test:8443\n")
    secret.chmod(0o644)
    helper = REPO / "tests/helpers_devkit_gitlab_broker.py"
    mounts = [] if _ships_helpers(image) else [
        f"--volume={REPO / 'images/devkit/bin' / name}:/usr/local/bin/{name}:ro" for name in HELPERS]
    common = ["--init", "--cap-drop=all", "--security-opt=no-new-privileges", "--user", KIT_USER,
              "--memory=512m", "--pids-limit=256"]
    try:
        docker("network", "create", "--internal", net)
        for volume in volumes.values():
            docker("volume", "create", volume)
            docker("run", "--rm", "--user", "0", "--volume", f"{volume}:/v", image, "chown", "1000770000:0", "/v")
        docker("run", "-d", "--name", server, "--network", net, "--network-alias", "gitlab.test", *common,
               f"--volume={tls}:/opt/mfr-test/tls:ro", f"--volume={helper}:/opt/mfr-test/helper.py:ro",
               "--tmpfs", "/srv:exec,uid=1000770000,gid=0,mode=0770", "--env", "HOME=/srv",
               image, "python3", "-I", "/opt/mfr-test/helper.py", "server", TOKEN)
        def start_broker(name: str, ca: list[str]) -> None:
            docker("run", "-d", "--name", name, "--network", net, *common, *mounts,
                   f"--volume={volumes['run']}:/run/mfr", f"--volume={volumes['broker']}:/srv/mfr-broker",
                   f"--volume={secret}:/run/secrets/mfr-gitlab-credentials:ro", *ca,
                   "--env", "HOME=/srv/mfr-broker/home", "--env", "MFR_GL_HOST=gitlab.test",
                   "--env", "MFR_GL_REPO_URL=https://gitlab.test:8443/group/project.git",
                   "--env", "MFR_GL_API=https://gitlab.test:8443/api/v4", "--env", "MFR_GL_PROJECT=group/project",
                   "--env", "MFR_GL_TARGET=main", image, "mfr-gitlab-broker")
            for _ in range(100):
                if "mfr-gitlab-broker: listening" in docker("logs", name, check=False).stderr:
                    return
                time.sleep(0.2)
            raise AssertionError(docker("logs", name, check=False).stderr[-1500:])

        # The stand-in's CA is private: without MFR_GL_CA_FILE every call fails, git and API alike.
        start_broker(broker_plain, [])
        plain = docker("run", "--rm", "--network", "none", *common, *mounts,
                       f"--volume={volumes['run']}:/run/mfr", f"--volume={volumes['work']}:/work", "--env",
                       "HOME=/work", image, "sh", "-c",
                       "cd /work; for op in 'clone /work/plain' 'issue-show 1' 'pipeline --sha " + "a" * 40 + "'; "
                       "do mfr-gitlab $op >/dev/null 2>/work/err; echo \"$? $(cat /work/err)\"; done",
                       check=False)
        docker("rm", "-f", broker_plain, check=False)
        start_broker(broker, [f"--volume={tls / 'ca.pem'}:/etc/mfr-broker/gitlab-ca.pem:ro",
                              "--env", "MFR_GL_CA_FILE=/etc/mfr-broker/gitlab-ca.pem"])
        probe = docker("run", "--rm", "--network", "none", *common, *mounts,
                       f"--volume={volumes['run']}:/run/mfr", f"--volume={volumes['work']}:/work",
                       f"--volume={helper}:/opt/mfr-test/helper.py:ro", "--env", "HOME=/work",
                       image, "python3", "-I", "/opt/mfr-test/helper.py", "worker", check=False, timeout=900)
        assert probe.returncode == 0, probe.stdout[-1500:] + probe.stderr[-1500:]
        remote = {}
        for name in ("main", "agents/probe-1"):
            remote[name] = docker("exec", server, "git", "--git-dir", "/srv/repo/group/project.git", "rev-parse",
                                  "--verify", "--quiet", f"refs/heads/{name}", check=False).stdout.strip()
        yield {"worker": json.loads(probe.stdout), "remote": remote, "without_ca": plain.stdout.splitlines(),
               "options": docker("exec", server, "cat", "/srv/repo/push-options.log").stdout,
               "audit": docker("exec", broker, "cat", "/srv/mfr-broker/audit.jsonl").stdout,
               "broker_logs": docker("logs", broker, check=False).stdout + docker("logs", broker, check=False).stderr,
               "broker_inspect": docker("inspect", broker).stdout}
    finally:
        docker("rm", "-f", server, broker, broker_plain, check=False)
        for volume in volumes.values():
            docker("volume", "rm", "-f", volume, check=False)
        docker("network", "rm", net, check=False)


def test_without_the_site_ca_every_call_answers_gl011(run):
    assert run["without_ca"] == ["3 mfr-gitlab: GL011 the GitLab request failed"] * 3
    assert run["remote"]["main"]  # the stand-in itself was up


def test_the_worker_container_cannot_read_the_token(run):
    worker = run["worker"]
    assert worker["cat_secret_rc"] != 0 and worker["cat_secret_has_token"] is False
    assert worker["broker_state_visible"] is False
    assert worker["token_found"] == []


def test_a_push_and_a_draft_reach_the_remote_through_the_broker(run):
    worker = run["worker"]
    assert worker["clone"]["rc"] == 0, worker["clone"]
    assert worker["push"]["rc"] == 0, worker["push"]
    assert json.loads(worker["push"]["out"])["new"] == worker["first_sha"]
    assert worker["mr_draft"]["rc"] == 0, worker["mr_draft"]
    assert run["remote"]["agents/probe-1"] == worker["second_sha"]
    blocks = [block.splitlines() for block in run["options"].split("--\n")]
    assert blocks == [[], ["merge_request.create", "merge_request.draft", "merge_request.target=main",
                           "merge_request.title=Draft: Probe -o ci.skip",
                           # The client's suffix (docs/agents-vm.md#advisor): no advisor runs in this probe.
                           "merge_request.description=one line, see a/b and /tmp Open advisor notes: unknown"],
                      ["merge_request.create", "merge_request.draft", "merge_request.target=main",
                       "merge_request.title=Draft: Probe two",
                       "merge_request.description=Open advisor notes: unknown"], []]
    assert worker["mr_draft_default"]["rc"] == 0, worker["mr_draft_default"]
    assert worker["pipeline"]["rc"] == 0 and worker["issue"]["rc"] == 0, (worker["pipeline"], worker["issue"])
    assert json.loads(worker["pipeline"]["out"])["pipeline"]["jobs"][0]["name"] == "unit"
    assert json.loads(worker["issue"]["out"])["untrusted"] is True


def test_refusals_hold_across_the_container_boundary(run):
    worker = run["worker"]
    assert worker["refuse_symlink"]["code"] == "GL003"
    assert worker["refuse_traversal"]["code"] == "GL003"
    assert worker["refuse_main"]["code"] == "GL001"
    assert worker["refuse_title"]["code"] == "GL005"
    assert worker["refuse_quick_actions"] == ["GL006"] * 5
    assert (worker["refuse_non_fast_forward"]["rc"], worker["refuse_non_fast_forward"]["err"]) == (
        2, "mfr-gitlab: GL002 refused: the push would not fast-forward the remote branch\n")


def test_the_token_stays_out_of_the_audit_log_and_the_broker_output(run):
    entries = [json.loads(line) for line in run["audit"].splitlines()]
    assert {e["op"] for e in entries} >= {"clone", "push", "mr-draft", "pipeline", "issue-show"}
    assert TOKEN not in run["audit"] and TOKEN not in run["broker_logs"]
    assert TOKEN not in json.dumps(run["worker"])
    # Docker shows the container's environment: the token is not in it.
    assert TOKEN not in run["broker_inspect"]
