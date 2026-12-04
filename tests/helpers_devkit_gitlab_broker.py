"""Helpers for tests/devkit_gitlab_broker_contracts.py, run inside kit containers.

    python3 -I helpers_devkit_gitlab_broker.py server TOKEN   GitLab stand-in on https://gitlab.test:8443:
        smart HTTP through git-http-backend (Basic auth with the token; push options recorded by a
        pre-receive hook) and a few API GET routes (PRIVATE-TOKEN must be the token).
    python3 -I helpers_devkit_gitlab_broker.py worker         the worker container's probe: clone,
        push and draft through mfr-gitlab, the refusals, and a search for anything shaped like the
        canary token (never given to this container, not even as an argument); prints JSON.
Standard library only (the kit image's python3 and git).
"""
from __future__ import annotations

import base64
import http.server
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import uuid
from pathlib import Path

ROOT = Path("/srv/repo")
REPO = ROOT / "group/project.git"
OPTIONS = ROOT / "push-options.log"
GIT_ENV = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "w",
           "GIT_AUTHOR_EMAIL": "w@example.invalid", "GIT_COMMITTER_NAME": "w",
           "GIT_COMMITTER_EMAIL": "w@example.invalid"}
HOOK = r"""#!/bin/sh
i=0
while [ "$i" -lt "$((GIT_PUSH_OPTION_COUNT + 0))" ]; do
    eval "printf '%s\n' \"\$GIT_PUSH_OPTION_$i\"" >> /srv/repo/push-options.log
    i=$((i + 1))
done
echo -- >> /srv/repo/push-options.log
cat > /dev/null
exit 0
"""


def git(*args: str, cwd: str | None = None, check: bool = True) -> subprocess.CompletedProcess:
    done = subprocess.run(["git", *args], cwd=cwd, env={**os.environ, **GIT_ENV}, capture_output=True, text=True,
                          check=False, stdin=subprocess.DEVNULL)
    if check and done.returncode != 0:
        raise SystemExit(f"git {args[0]} failed: {done.stderr[-500:]}")
    return done


def server(token: str) -> int:
    ROOT.mkdir(parents=True, exist_ok=True)
    git("init", "--quiet", "--bare", "--initial-branch", "main", str(REPO))
    for key, value in (("receive.advertisePushOptions", "true"), ("http.receivepack", "true")):
        git("--git-dir", str(REPO), "config", key, value)
    (REPO / "hooks/pre-receive").write_text(HOOK)
    (REPO / "hooks/pre-receive").chmod(0o755)
    seed = ROOT / "seed"
    git("init", "--quiet", "--initial-branch", "main", str(seed))
    (seed / "README").write_text("seed\n")
    git("add", "README", cwd=str(seed))
    git("commit", "--quiet", "-m", "seed", cwd=str(seed))
    git("push", "--quiet", str(REPO), "main", cwd=str(seed))
    OPTIONS.write_text("")
    basic = "Basic " + base64.b64encode(f"bot:{token}".encode()).decode()
    api = {
        "/api/v4/projects/group%2Fproject/issues/1": {"iid": 1, "state": "opened", "title": "probe",
                                                       "description": "d"},
        "/api/v4/projects/group%2Fproject/pipelines/5/jobs?per_page=100": [
            {"id": 50, "name": "unit", "stage": "test", "status": "success", "duration": 1.5}],
        "/api/v4/projects/group%2Fproject/pipelines/5/bridges?per_page=100": [],
    }

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args: object) -> None:
            pass

        def reply(self, status: int, body: bytes, headers: dict[str, str] | None = None) -> None:
            self.send_response(status)
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            self.route()

        def do_POST(self) -> None:
            self.route()

        def route(self) -> None:
            if self.path.startswith("/api/v4/"):
                if self.headers.get("PRIVATE-TOKEN") != token:
                    self.reply(401, b'{"message": "401 Unauthorized"}')
                    return
                if re.fullmatch(r"/api/v4/projects/group%2Fproject/pipelines\?sha=[0-9a-f]{40}&order_by=id&sort=desc"
                                r"&per_page=100", self.path):
                    sha = self.path.split("sha=", 1)[1][:40]
                    body = [{"id": 5, "status": "success", "sha": sha, "ref": "agents/probe-1", "source": "push"}]
                    self.reply(200, json.dumps(body).encode())
                    return
                if self.path in api:
                    self.reply(200, json.dumps(api[self.path]).encode())
                    return
                self.reply(404, b'{"message": "404 Not Found"}')
                return
            if self.headers.get("Authorization") != basic:
                self.reply(401, b"", {"WWW-Authenticate": 'Basic realm="gitlab"'})
                return
            path, _, query = self.path.partition("?")
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            env = {"PATH": "/usr/bin:/bin", "GIT_PROJECT_ROOT": str(ROOT), "GIT_HTTP_EXPORT_ALL": "1",
                   "PATH_INFO": path, "QUERY_STRING": query, "REQUEST_METHOD": self.command,
                   "CONTENT_TYPE": self.headers.get("Content-Type", ""), "CONTENT_LENGTH": str(len(body)),
                   "REMOTE_USER": "bot", "REMOTE_ADDR": "127.0.0.1", "GIT_CONFIG_NOSYSTEM": "1",
                   "GIT_CONFIG_GLOBAL": "/dev/null", "HOME": str(ROOT)}
            if self.headers.get("Content-Encoding"):
                env["HTTP_CONTENT_ENCODING"] = self.headers["Content-Encoding"]
            if self.headers.get("Git-Protocol"):
                env["GIT_PROTOCOL"] = self.headers["Git-Protocol"]
            done = subprocess.run(["git", "http-backend"], input=body, env=env, capture_output=True, check=False)
            head, _, payload = done.stdout.partition(b"\r\n\r\n")
            status, headers = 200, {}
            for line in head.decode("latin-1").split("\r\n"):
                key, _, value = line.partition(":")
                if key.lower() == "status":
                    status = int(value.strip().split()[0])
                elif key and key.lower() != "content-length":
                    headers[key] = value.strip()
            self.reply(status, payload, headers)

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain("/opt/mfr-test/tls/server.pem", "/opt/mfr-test/tls/server.key")
    httpd = http.server.ThreadingHTTPServer(("0.0.0.0", 8443), Handler)
    httpd.socket = context.wrap_socket(httpd.socket, server_side=True)
    print("ready", flush=True)
    httpd.serve_forever()
    return 0


def mfr_gitlab(*args: str, cwd: str = "/work/repo") -> dict:
    done = subprocess.run(["mfr-gitlab", *args], cwd=cwd, env={**os.environ, **GIT_ENV}, capture_output=True,
                          text=True, check=False, stdin=subprocess.DEVNULL, timeout=300)
    return {"rc": done.returncode, "out": done.stdout, "err": done.stderr}


def raw(request: dict) -> dict:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(120)
        conn.connect("/run/mfr/gitlab.sock")
        conn.sendall(json.dumps(request).encode() + b"\n")
        data = b""
        while not data.endswith(b"\n"):
            chunk = conn.recv(65536)
            if not chunk:
                break
            data += chunk
    return json.loads(data)


CANARY = re.compile(rb"glpat-CANARY-[0-9a-f]{32}")


def token_found() -> list[str]:
    """Every place in this container where a canary-shaped token is readable, with the match."""
    found = [f"env:{k}" for k, v in os.environ.items() if CANARY.search(v.encode())]
    for pid in os.listdir("/proc"):
        if pid.isdigit():
            for name in ("environ", "cmdline"):
                try:
                    match = CANARY.search(Path(f"/proc/{pid}/{name}").read_bytes())
                except OSError:
                    continue
                if match:
                    found.append(f"/proc/{pid}/{name}:{match.group().decode()}")
    for top in ("/run", "/work", "/etc", "/tmp", "/srv", "/home", "/opt", "/root", "/var", "/usr/local"):
        for dirpath, _, filenames in os.walk(top):
            for name in filenames:
                path = os.path.join(dirpath, name)
                try:
                    if os.path.islink(path) or os.path.getsize(path) > 64 << 20:
                        continue
                    match = CANARY.search(Path(path).read_bytes())
                    if match:
                        found.append(f"{path}:{match.group().decode()}")
                except OSError:
                    pass
    return found


def worker() -> int:
    report: dict = {}
    report["clone"] = mfr_gitlab("clone", "/work/repo", cwd="/work")
    if report["clone"]["rc"] != 0:
        print(json.dumps(report, sort_keys=True))
        return 1
    git("checkout", "--quiet", "-b", "agents/probe-1", cwd="/work/repo")
    Path("/work/repo/probe.txt").write_text("one\n")
    git("add", "probe.txt", cwd="/work/repo")
    git("commit", "--quiet", "-m", "probe one", cwd="/work/repo")
    report["first_sha"] = git("rev-parse", "HEAD", cwd="/work/repo").stdout.strip()
    report["push"] = mfr_gitlab("push")
    Path("/work/repo/probe.txt").write_text("two\n")
    git("commit", "--quiet", "-am", "probe two", cwd="/work/repo")
    report["second_sha"] = git("rev-parse", "HEAD", cwd="/work/repo").stdout.strip()
    report["mr_draft"] = mfr_gitlab("mr-draft", "--title", "Probe -o ci.skip", "--description",
                                    "one line, see a/b and /tmp")
    # A draft with no description: the broker sends its fixed default.
    git("checkout", "--quiet", "-b", "agents/probe-2", cwd="/work/repo")
    Path("/work/repo/probe2.txt").write_text("two\n")
    git("add", "probe2.txt", cwd="/work/repo")
    git("commit", "--quiet", "-m", "probe two\n\n/approve", cwd="/work/repo")
    report["mr_draft_default"] = mfr_gitlab("mr-draft", "--title", "Probe two")
    git("checkout", "--quiet", "agents/probe-1", cwd="/work/repo")
    report["pipeline"] = mfr_gitlab("pipeline")
    report["issue"] = mfr_gitlab("issue-show", "1")
    # Refusals, straight to the socket (the client checks some of them itself).
    name = uuid.uuid4().hex
    git("bundle", "create", "--quiet", f"/work/{name}.bundle", "refs/heads/agents/probe-1", "^HEAD~1",
        cwd="/work/repo", check=False)
    os.symlink(f"/work/{name}.bundle", f"/run/mfr/spool/{name}.bundle")
    report["refuse_symlink"] = raw({"v": 1, "op": "push", "worker": "w", "args": {"branch": "agents/probe-1",
                                                                                   "bundle": name}})
    os.unlink(f"/run/mfr/spool/{name}.bundle")
    report["refuse_traversal"] = raw({"v": 1, "op": "push", "worker": "w",
                                      "args": {"branch": "agents/probe-1", "bundle": "../../srv/mfr-broker/x"}})
    report["refuse_main"] = raw({"v": 1, "op": "push", "worker": "w", "args": {"branch": "main", "bundle": name}})
    report["refuse_title"] = raw({"v": 1, "op": "mr-draft", "worker": "w",
                                  "args": {"branch": "agents/probe-1", "bundle": name,
                                           "title": "x\n-o ci.skip"}})
    # A line that GitLab would run as a quick action, at the start, indented or on a later line.
    report["refuse_quick_actions"] = [
        raw({"v": 1, "op": "mr-draft", "worker": "w",
             "args": {"branch": "agents/probe-1", "bundle": name, "title": "Probe", "description": text}})["code"]
        for text in ("/approve", "/merge", "/target_branch private/secret", "  /approve", "Done.\n/merge")]
    git("commit", "--quiet", "--amend", "-m", "rewritten", cwd="/work/repo")
    git("update-ref", "-d", "refs/remotes/origin/agents/probe-1", cwd="/work/repo")
    report["refuse_non_fast_forward"] = mfr_gitlab("push")
    # The token, from this container: the secret path, then every readable place.
    cat = subprocess.run(["cat", "/run/secrets/mfr-gitlab-credentials"], capture_output=True, text=True, check=False)
    report["cat_secret_rc"] = cat.returncode
    report["cat_secret_has_token"] = bool(CANARY.search(cat.stdout.encode()))
    report["broker_state_visible"] = os.path.exists("/srv/mfr-broker")
    report["token_found"] = token_found()
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(server(sys.argv[2]) if sys.argv[1] == "server" else worker())
