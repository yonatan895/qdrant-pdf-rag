"""scripts/openwebui/adfs_claims_check.py against a fake AD FS (TLS http.server, openssl CA).

Tests needing the fake skip without openssl. The script runs as ``python3 -I`` as on the
bastion; the test plays the browser.
"""

from __future__ import annotations

import ast
import base64
import hashlib
import importlib.util
import json
import re
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "openwebui" / "adfs_claims_check.py"
_spec = importlib.util.spec_from_file_location("adfs_claims_check", SCRIPT)
assert _spec and _spec.loader
chk = importlib.util.module_from_spec(_spec)
sys.modules["adfs_claims_check"] = chk
_spec.loader.exec_module(chk)

CLIENT_ID = "canary-client-id"
SECRET = "CANARY-SECRET-9f3a"
GROUP = "CANARY-GROUP-docs-user"
ADMIN_GROUP = "CANARY-GROUP-docs-admin"
UPN = "canary.person@canary-realm.example"
DISPLAY = "CANARY Display Name"
BASELINE = "signed-in"
UPN_ARG = ("--email-claim", "upn")  # the chart default is email; AD FS sites use upn


def b64(obj: Any) -> str:
    return chk.b64url_nopad(json.dumps(obj).encode())


def make_jwt(claims: dict[str, Any]) -> str:
    return f"{b64({'alg': 'RS256'})}.{b64(claims)}.{chk.b64url_nopad(b'CANARY-SIGNATURE')}"


def test_pkce_pair_is_s256():
    verifier, challenge = chk.pkce_pair()
    digest = hashlib.sha256(verifier.encode()).digest()
    assert challenge == base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    assert 43 <= len(verifier) <= 128


def test_authorize_url_carries_every_parameter():
    url = chk.build_authorize_url(
        "https://h/adfs/oauth2/authorize",
        "cid",
        "http://localhost:8400/callback",
        "openid profile email allatclaims",
        "st",
        "no",
        "ch",
    )
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    assert q["scope"] == ["openid profile email allatclaims"]
    assert q["redirect_uri"] == ["http://localhost:8400/callback"]
    assert q["code_challenge_method"] == ["S256"]
    assert (q["state"], q["nonce"], q["code_challenge"]) == (["st"], ["no"], ["ch"])
    assert q["response_type"] == ["code"] and q["client_id"] == ["cid"]


def test_decode_jwt_payload_handles_padding_and_rejects_garbage():
    claims = {"a": "é", "b": [1]}
    assert chk.decode_jwt_payload(make_jwt(claims) + "\n") == claims
    for bad in ("", "a.b", "a.!!!.c", f"a.{chk.b64url_nopad(b'[1]')}.c"):
        with pytest.raises(chk.CheckError):
            chk.decode_jwt_payload(bad)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (["a", "b"], ("list", 2)),
        ("a,b", ("string", 2)),
        ("a;b", ("string", 1)),
        ("", ("string", 0)),
        (5, ("number", 0)),
        (None, ("null", 0)),
        ({"x": 1}, ("object", 0)),
    ],
)
def test_role_values_type_and_count(value, expected):
    kind, count, _ = chk.role_values(value)
    assert (kind, count) == expected


def test_validate_claims_each_check():
    now = 1000.0
    good = {"iss": "I", "aud": ["x", "C"], "nonce": "N", "exp": 2000}
    assert chk.validate_claims(good, issuer="I", client_id="C", nonce="N", now=now) == []
    for key, val in (("iss", "Z"), ("aud", "Z"), ("nonce", "Z"), ("exp", 999), ("exp", "9")):
        bad = good | {key: val}
        got = chk.validate_claims(bad, issuer="I", client_id="C", nonce="N", now=now)
        assert len(got) == 1 and got[0].startswith(key)
    assert chk.validate_claims({}, issuer=None, client_id=None, nonce=None, now=None) == []


def _analyse(claims, **kw):
    base = {
        "roles_claim": "roles",
        "email_claim": "upn",
        "username_claim": "name",
        "baseline": BASELINE,
        "expect_baseline_only": False,
    }
    return chk.analyse(claims, **(base | kw))


def test_analyse_reports_names_counts_and_no_values():
    claims = {"roles": [BASELINE, GROUP], "upn": UPN, "name": DISPLAY}
    lines, failures = _analyse(claims)
    text = "\n".join(lines)
    assert failures == []
    assert "type=list, count=2" in text and "baseline role present: yes" in text
    for canary in (GROUP, UPN, DISPLAY):
        assert canary not in text


def test_analyse_failures():
    assert "absent" in _analyse({"upn": UPN, "name": "n"})[1][0]
    assert "only the baseline" in _analyse({"roles": [BASELINE], "upn": UPN, "name": "n"})[1][0]
    assert (
        _analyse({"roles": [BASELINE], "upn": UPN, "name": "n"}, expect_baseline_only=True)[1] == []
    )
    assert "baseline role is missing" in _analyse({"roles": [GROUP], "upn": "u", "name": "n"})[1][0]
    assert "email claim" in _analyse({"roles": [BASELINE, GROUP], "name": "n"})[1][0]


def test_main_rejects_missing_inputs_and_http_issuer(capsys):
    assert chk.main(["--issuer", "http://x/adfs", "--client-id", "c", "--ca-bundle", "ca"]) == 2
    assert "FAIL:" in capsys.readouterr().out


def test_decode_only_prints_names_only_and_never_the_token(tmp_path, capsys):
    claims = {"roles": [BASELINE, GROUP], "upn": UPN, "name": DISPLAY, "aud": CLIENT_ID}
    token = make_jwt(claims)
    f = tmp_path / "id.jwt"
    f.write_text(token)
    rc = chk.main(
        [
            "--decode-only",
            str(f),
            "--baseline-role",
            BASELINE,
            "--client-id",
            CLIENT_ID,
            "--email-claim",
            "upn",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "NOT verified" in out and "count=2" in out
    for canary in (token, GROUP, UPN, DISPLAY, "CANARY-SIGNATURE"):
        assert canary not in out
    f.write_text(make_jwt({"upn": UPN, "name": "n"}))
    assert chk.main(["--decode-only", str(f)]) == 8


needs_openssl = pytest.mark.skipif(
    shutil.which("openssl") is None, reason="openssl is not installed; cannot generate test CA"
)


def _openssl(*args: str, cwd: Path) -> None:
    subprocess.run(["openssl", *args], cwd=cwd, check=True, capture_output=True)


def make_ca(d: Path, name: str) -> None:
    _openssl(
        "req",
        "-x509",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-keyout",
        f"{name}-ca.key",
        "-out",
        f"{name}-ca.pem",
        "-days",
        "2",
        "-subj",
        f"/CN=test-{name}-ca",
        "-addext",
        "basicConstraints=critical,CA:TRUE",
        "-addext",
        "keyUsage=critical,keyCertSign,cRLSign",
        cwd=d,
    )


def make_server_cert(d: Path) -> None:
    (d / "ext.cnf").write_text("subjectAltName=IP:127.0.0.1,DNS:localhost\n")
    _openssl(
        "req",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-keyout",
        "srv.key",
        "-out",
        "srv.csr",
        "-subj",
        "/CN=localhost",
        cwd=d,
    )
    _openssl(
        "x509",
        "-req",
        "-in",
        "srv.csr",
        "-CA",
        "good-ca.pem",
        "-CAkey",
        "good-ca.key",
        "-CAcreateserial",
        "-out",
        "srv.pem",
        "-days",
        "2",
        "-extfile",
        "ext.cnf",
        cwd=d,
    )


class FakeAdfs:
    def __init__(self, d: Path) -> None:
        self.discovery_sleep = 0.0
        self.garbage_discovery = False
        self.claims_fn = lambda nonce: {
            "roles": [BASELINE, GROUP],
            "upn": UPN,
            "name": DISPLAY,
        }
        self.aud: Any = CLIENT_ID
        self.token_extra: dict[str, Any] = {}
        self.discovery_extra: dict[str, Any] = {}
        self.bad_state = False
        self.codes: dict[str, dict[str, str]] = {}
        self.token_requests: list[dict[str, str]] = []
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a: Any) -> None:
                pass

            def _send(
                self,
                code: int,
                body: bytes = b"",
                ctype: str = "application/json",
                loc: str | None = None,
            ) -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                if loc:
                    self.send_header("Location", loc)
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                u = urllib.parse.urlsplit(self.path)
                if u.path == "/adfs/.well-known/openid-configuration" and fake.garbage_discovery:
                    self.wfile.write(b"CANARY-GARBAGE not http\r\n\r\n")
                elif u.path == "/adfs/.well-known/openid-configuration":
                    time.sleep(fake.discovery_sleep)
                    self._send(
                        200,
                        json.dumps(
                            {
                                "issuer": fake.issuer,
                                "authorization_endpoint": fake.issuer + "/oauth2/authorize",
                                "token_endpoint": fake.issuer + "/oauth2/token",
                            }
                            | fake.discovery_extra
                        ).encode(),
                    )
                elif u.path == "/adfs/oauth2/authorize":
                    q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
                    code = "code-" + q["nonce"][:6]
                    fake.codes[code] = q
                    state = "WRONG" if fake.bad_state else q["state"]
                    loc = (
                        q["redirect_uri"]
                        + "?"
                        + urllib.parse.urlencode({"code": code, "state": state})
                    )
                    self._send(302, loc=loc)
                else:
                    self._send(404)

            def do_POST(self) -> None:
                n = int(self.headers["Content-Length"])
                form = {
                    k: v[0] for k, v in urllib.parse.parse_qs(self.rfile.read(n).decode()).items()
                }
                fake.token_requests.append(form)
                req = fake.codes.get(form.get("code", ""))
                ok = req is not None and form.get("client_secret") == SECRET
                if ok:
                    digest = hashlib.sha256(form["code_verifier"].encode()).digest()
                    ok = chk.b64url_nopad(digest) == req["code_challenge"]
                if not ok:
                    self._send(400, b'{"error":"invalid_grant"}')
                    return
                claims = fake.claims_fn(req["nonce"]) | {
                    "iss": fake.issuer,
                    "aud": fake.aud,
                    "nonce": req["nonce"],
                    "exp": int(time.time()) + 600,
                }
                self._send(
                    200,
                    json.dumps(
                        {
                            "access_token": "CANARY-ACCESS-TOKEN",
                            "token_type": "bearer",
                            "id_token": make_jwt(claims),
                        }
                        | fake.token_extra
                    ).encode(),
                )

        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(d / "srv.pem", d / "srv.key")
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.httpd.socket = ctx.wrap_socket(self.httpd.socket, server_side=True)
        self.issuer = f"https://127.0.0.1:{self.httpd.server_address[1]}/adfs"
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()


@pytest.fixture
def adfs(tmp_path: Path):
    make_ca(tmp_path, "good")
    make_ca(tmp_path, "other")
    make_server_cert(tmp_path)
    fake = FakeAdfs(tmp_path)
    fake.dir = tmp_path
    yield fake
    fake.httpd.shutdown()
    fake.httpd.server_close()


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def run_check(adfs: FakeAdfs, *extra: str, ca: str = "good-ca.pem", browse: bool = True):
    """Run the script as `python3 -I`, act as the browser, return (rc, output)."""
    secret = adfs.dir / "secret.txt"
    secret.write_text(SECRET + "\n")
    port = free_port()
    cmd = [
        sys.executable,
        "-I",
        str(SCRIPT),
        "--issuer",
        adfs.issuer,
        "--client-id",
        CLIENT_ID,
        "--client-secret-file",
        str(secret),
        "--ca-bundle",
        str(adfs.dir / ca),
        "--baseline-role",
        BASELINE,
        "--email-claim",
        "upn",
        "--port",
        str(port),
        "--redirect-host",
        "127.0.0.1",
        "--timeout",
        "20",
        *extra,
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    out_lines: list[str] = []
    try:
        if browse:
            ctx = ssl.create_default_context(cafile=str(adfs.dir / "good-ca.pem"))
            assert proc.stdout
            for line in proc.stdout:
                out_lines.append(line)
                if line.startswith("https://"):
                    browser_visit(line.strip(), ctx, port)
                    break
        rest, _ = proc.communicate(timeout=30)
    except Exception:
        proc.kill()
        raise
    return proc.returncode, "".join(out_lines) + rest


def browser_visit(url: str, ctx: ssl.SSLContext, port: int) -> None:
    class NoRedir(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a: Any, **k: Any) -> None:  # type: ignore[override]
            return None

    opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx), NoRedir)
    try:
        opener.open(url, timeout=10)
    except urllib.error.HTTPError as e:
        assert e.code == 302
        loc = e.headers["Location"]
    for _ in range(50):
        try:
            urllib.request.urlopen(loc, timeout=5).read()
            return
        except urllib.error.URLError:
            time.sleep(0.1)
    raise AssertionError("callback listener never came up")


CANARIES = (
    SECRET,
    GROUP,
    ADMIN_GROUP,
    UPN,
    DISPLAY,
    "CANARY-ACCESS-TOKEN",
    "CANARY-SIGNATURE",
)
# Two "eyJ" segments joined by a dot: a bare "eyJ" also turns up by chance in the random
# state/nonce/code_challenge of the printed authorization URL.
JWT_SHAPE = re.compile(r"eyJ[A-Za-z0-9_-]*\.eyJ[A-Za-z0-9_-]*")


def assert_no_leak(out: str) -> None:
    for c in CANARIES:
        assert c not in out, f"output leaked {c[:8]}..."
    assert not JWT_SHAPE.search(out), "output leaked a JWT"
    assert "code-" not in out.split("https://", 1)[-1].split("\n", 1)[-1]


def test_leak_check_flags_a_jwt_but_not_random_url_parameters():
    url_line = ("https://adfs.example/adfs/oauth2/authorize?state=tddZzdtIeyJ2eyYTPWR8ZDLrtuo09gGo"
                "&nonce=YnZR6_rywj16TQZq6EJpuJCr6JLWdlam&code_challenge_method=S256\n")
    assert_no_leak("discovery: ok\n" + url_line)
    header = base64.urlsafe_b64encode(b'{"alg":"RS256"}').rstrip(b"=").decode()
    payload = base64.urlsafe_b64encode(b'{"upn":"x"}').rstrip(b"=").decode()
    with pytest.raises(AssertionError, match="leaked a JWT"):
        assert_no_leak(f"token: {header}.{payload}.sig\n")


@needs_openssl
def test_happy_path(adfs):
    rc, out = run_check(adfs)
    assert rc == 0, out
    assert "discovery: ok" in out and "callback: state ok" in out
    for check in ("iss", "aud", "nonce", "exp"):
        assert f"{check} check: ok" in out
    assert "claim names: aud, exp, iss, name, nonce, roles, upn" in out
    assert "roles claim 'roles': present, type=list, count=2" in out
    assert "baseline role present: yes" in out
    assert "email claim 'upn': present" in out and "NOT verified" in out
    assert out.rstrip().endswith("RESULT: ok - the ID token meets every expectation")
    assert_no_leak(out)
    form = adfs.token_requests[0]
    assert form["grant_type"] == "authorization_code" and form["client_id"] == CLIENT_ID


@needs_openssl
def test_missing_roles_claim(adfs):
    adfs.claims_fn = lambda n: {"upn": UPN, "name": DISPLAY}
    rc, out = run_check(adfs)
    assert rc == 8
    assert "roles claim 'roles': absent" in out
    assert "FAIL: roles claim is absent from the ID token" in out
    assert_no_leak(out)


@needs_openssl
def test_baseline_only_fails_unless_expected(adfs):
    adfs.claims_fn = lambda n: {"roles": [BASELINE], "upn": UPN, "name": DISPLAY}
    rc, out = run_check(adfs)
    assert rc == 8 and "FAIL: roles claim carries only the baseline value" in out
    assert "count=1" in out
    assert_no_leak(out)
    rc, out = run_check(adfs, "--expect-baseline-only")
    assert rc == 0, out
    assert_no_leak(out)


@needs_openssl
def test_tls_failure_with_wrong_ca(adfs):
    rc, out = run_check(adfs, ca="other-ca.pem", browse=False)
    assert rc == 3
    assert out.strip().splitlines()[-1] == "FAIL: CA bundle does not validate the AD FS certificate"
    assert_no_leak(out)
    assert "Traceback" not in out and not adfs.token_requests


@needs_openssl
def test_state_mismatch_stops_before_token_exchange(adfs):
    adfs.bad_state = True
    rc, out = run_check(adfs)
    assert rc == 5 and "FAIL: callback state does not match the request" in out
    assert adfs.token_requests == []
    assert_no_leak(out)


@needs_openssl
def test_aud_mismatch(adfs):
    adfs.aud = "someone-else"
    rc, out = run_check(adfs)
    assert rc == 7 and "FAIL: aud does not match the client ID" in out
    assert "aud check: FAILED" in out
    assert_no_leak(out)


@needs_openssl
def test_wrong_secret_is_a_fixed_token_error(adfs):
    (adfs.dir / "bad.txt").write_text("not-the-secret")
    rc, out = run_check(adfs, "--client-secret-file", str(adfs.dir / "bad.txt"))
    assert rc == 6 and "FAIL: token endpoint returned an HTTP error status" in out
    assert_no_leak(out)
    assert "invalid_grant" not in out


@needs_openssl
def test_secret_never_on_argv_and_callback_listens_on_loopback_only(adfs):
    src = SCRIPT.read_text()
    assert '("127.0.0.1", port)' in src
    assert "--client-secret " not in src and '"--client-secret"' not in src


def test_script_parses_as_python_39_with_parenthesised_excepts():
    src = SCRIPT.read_text()
    tree = ast.parse(src, feature_version=(3, 9))  # no match, except*, 3.10+ syntax
    assert "from __future__ import annotations" in src
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler) and isinstance(node.type, ast.Tuple):
            # `except A, B:` (PEP 758) parses on 3.14 only
            seg = ast.get_source_segment(src, node.type) or ""
            assert (
                src.splitlines()[node.lineno - 1].split("except", 1)[1].lstrip().startswith("(")
            ), f"unparenthesised except at line {node.lineno}: {seg}"


def test_expect_baseline_only_requires_the_baseline_by_default(tmp_path, capsys):
    f = tmp_path / "id.jwt"
    f.write_text(make_jwt({"roles": ["docs-user"], "upn": "u", "name": "n"}))
    assert chk.main(["--decode-only", str(f), "--expect-baseline-only", *UPN_ARG]) == 8
    out = capsys.readouterr().out
    assert "baseline role present: no" in out
    assert "FAIL: baseline role is missing from the roles claim" in out
    assert "RESULT: ok" not in out
    f.write_text(make_jwt({"roles": [BASELINE, "docs-user"], "upn": "u", "name": "n"}))
    assert chk.main(["--decode-only", str(f), "--expect-baseline-only", *UPN_ARG]) == 8
    assert "more than the baseline" in capsys.readouterr().out
    f.write_text(make_jwt({"roles": [BASELINE], "upn": "u", "name": "n"}))
    assert chk.main(["--decode-only", str(f), "--expect-baseline-only", *UPN_ARG]) == 0


def test_empty_baseline_role_is_a_usage_error(capsys):
    argv = ["--issuer", "https://x/adfs", "--client-id", "c", "--ca-bundle", "ca"]
    assert chk.main([*argv, "--baseline-role", ""]) == 2


def test_roles_string_is_split_on_comma_only():
    # Open WebUI splits a single roles string on ','; ';' does not separate roles.
    assert chk.role_values(f"{BASELINE};docs-user")[1:] == (1, [f"{BASELINE};docs-user"])
    assert chk.role_values(f"{BASELINE},docs-user")[1:] == (2, [BASELINE, "docs-user"])
    _, failures = _analyse({"roles": f"{BASELINE};docs-user", "upn": "u", "name": "n"})
    assert any("baseline role is missing" in f for f in failures)
    assert _analyse({"roles": f"{BASELINE},docs-user", "upn": "u", "name": "n"})[1] == []
    assert any(
        "not a string" in f for f in _analyse({"roles": [BASELINE, 5], "upn": "u", "name": "n"})[1]
    )


def test_internal_error_prints_a_fixed_line_without_exception_text(monkeypatch, capsys):
    def boom(args):
        raise RuntimeError("CANARY-EXCEPTION-TEXT")

    monkeypatch.setattr(chk, "run_flow", boom)
    rc = chk.main(["--issuer", "https://x/adfs", "--client-id", "c", "--ca-bundle", "ca"])
    out = capsys.readouterr().out
    assert rc == 9 and "CANARY" not in out and "Traceback" not in out


@needs_openssl
def test_bad_status_line_is_a_fixed_error_without_server_text(adfs):
    adfs.garbage_discovery = True
    rc, out = run_check(adfs, browse=False)
    assert rc == 4 and "Traceback" not in out and "CANARY" not in out
    assert out.strip().splitlines()[-1] == "FAIL: discovery request failed (network or TLS)"


@needs_openssl
def test_slow_discovery_hits_the_overall_time_limit(adfs):
    adfs.discovery_sleep = 8
    started = time.monotonic()
    rc, out = run_check(adfs, "--http-timeout", "60", "--total-timeout", "2", browse=False)
    assert rc == 4 and "FAIL: the run exceeded the overall time limit" in out
    assert time.monotonic() - started < 7


@needs_openssl
def test_idle_connection_does_not_outlive_the_callback_timeout(adfs):
    secret = adfs.dir / "secret.txt"
    secret.write_text(SECRET)
    port = free_port()
    cmd = [
        sys.executable,
        "-I",
        str(SCRIPT),
        "--issuer",
        adfs.issuer,
        "--client-id",
        CLIENT_ID,
        "--client-secret-file",
        str(secret),
        "--ca-bundle",
        str(adfs.dir / "good-ca.pem"),
        "--port",
        str(port),
        "--timeout",
        "4",
    ]
    started = time.monotonic()
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    assert proc.stdout
    for line in proc.stdout:
        if line.startswith("Waiting"):
            break
    idle = None
    for _ in range(50):
        try:
            idle = socket.create_connection(("127.0.0.1", port), timeout=5)
            break
        except OSError:
            time.sleep(0.1)
    assert idle is not None
    try:
        rest, _ = proc.communicate(timeout=20)
    finally:
        idle.close()
        proc.kill()
    assert proc.returncode == 5 and "no callback arrived before the timeout" in rest
    assert time.monotonic() - started < 12 and "Traceback" not in rest


REG_URI = "https://openwebui.example.test/oauth/oidc/callback"


def run_paste(adfs: FakeAdfs, mutate=lambda loc: loc, *extra: str):
    """Run in --paste mode; the test plays the browser and pastes `mutate(redirect)`."""
    secret = adfs.dir / "secret.txt"
    secret.write_text(SECRET)
    cmd = [
        sys.executable,
        "-I",
        str(SCRIPT),
        "--issuer",
        adfs.issuer,
        "--client-id",
        CLIENT_ID,
        "--client-secret-file",
        str(secret),
        "--ca-bundle",
        str(adfs.dir / "good-ca.pem"),
        "--paste",
        "--redirect-uri",
        REG_URI,
        "--email-claim",
        "upn",
        "--total-timeout",
        "30",
        *extra,
    ]
    proc = subprocess.Popen(
        cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
    )
    assert proc.stdin and proc.stdout
    seen: list[str] = []
    pasted = ""
    ctx = ssl.create_default_context(cafile=str(adfs.dir / "good-ca.pem"))
    for line in proc.stdout:
        seen.append(line)
        if line.startswith("https://"):

            class NoRedir(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, *a: Any, **k: Any) -> None:  # type: ignore[override]
                    return None

            opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx), NoRedir)
            try:
                opener.open(line.strip(), timeout=10)
            except urllib.error.HTTPError as e:
                pasted = mutate(e.headers["Location"])
            break
    proc.stdin.write(pasted + "\n")
    proc.stdin.close()
    rest, _ = proc.communicate(timeout=30)
    return proc.returncode, "".join(seen) + rest, pasted


def assert_paste_no_leak(out: str, pasted: str) -> None:
    assert pasted and pasted not in out
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(pasted).query)
    for v in query.get("code", []) + query.get("state", []):
        assert v not in out.split("https://", 1)[-1].split("\n", 1)[-1], "code or state echoed"
    assert_no_leak(out)


@needs_openssl
def test_paste_happy_path_with_extra_params_and_no_listener(adfs):
    rc, out, pasted = run_paste(adfs, lambda loc: loc + "&session_state=X&client-request-id=Y")
    assert rc == 0, out
    assert pasted.startswith(REG_URI + "?code=")
    assert "callback: state ok" in out and "Waiting up to" not in out
    assert "roles claim 'roles': present, type=list, count=2" in out
    assert adfs.token_requests[0]["redirect_uri"] == REG_URI  # exchanged with the same URI
    assert_paste_no_leak(out, pasted)


@pytest.mark.parametrize(
    ("mutate", "rc", "reason"),
    [
        (
            lambda loc: loc.replace("openwebui.example.test", "evil.example.test"),
            5,
            "pasted URL does not match the redirect URI",
        ),
        (
            lambda loc: loc.replace("/oauth/oidc/callback", "/oauth/other"),
            5,
            "pasted URL does not match the redirect URI",
        ),
        (
            lambda loc: loc.replace("https://", "http://"),
            5,
            "pasted URL does not match the redirect URI",
        ),
        (
            lambda loc: loc.replace("state=", "state=WRONG"),
            5,
            "callback state does not match the request",
        ),
        (
            lambda loc: REG_URI + "?error=access_denied&error_description=CANARY-ADFS-TEXT",
            5,
            "AD FS returned an authorization error",
        ),
        (
            lambda loc: (
                REG_URI
                + "?state="
                + urllib.parse.parse_qs(urllib.parse.urlsplit(loc).query)["state"][0]
            ),
            5,
            "pasted URL carries no single authorization code",
        ),
        (lambda loc: "not a url CANARY-PASTE", 5, "pasted URL does not match the redirect URI"),
    ],
)
@needs_openssl
def test_paste_rejections_are_fixed_and_skip_the_token_exchange(adfs, mutate, rc, reason):
    got, out, pasted = run_paste(adfs, mutate)
    assert got == rc and out.strip().splitlines()[-1] == f"FAIL: {reason}"
    assert adfs.token_requests == []
    assert "CANARY-ADFS-TEXT" not in out and "CANARY-PASTE" not in out
    assert_paste_no_leak(out, pasted)


def test_parse_pasted_redirect_unit():
    ok = REG_URI + "?code=c1&state=s1&session_state=z"
    assert chk.parse_pasted_redirect("  " + ok + "\n", REG_URI, "s1") == "c1"
    assert chk.parse_pasted_redirect(ok.replace("openwebui", "OpenWebUI"), REG_URI, "s1") == "c1"
    for bad in (
        REG_URI + "?code=c1&code=c2&state=s1",
        REG_URI + "?code=c1&state=s1&state=s1",
        REG_URI + "x?code=c1&state=s1",
        REG_URI + "?code=&state=s1",
    ):
        with pytest.raises(chk.CheckError):
            chk.parse_pasted_redirect(bad, REG_URI, "s1")


def test_paste_flag_combinations(capsys):
    base = ["--issuer", "https://x/adfs", "--client-id", "c", "--ca-bundle", "ca"]
    assert chk.main([*base, "--paste"]) == 2
    assert chk.main([*base, "--redirect-uri", REG_URI]) == 2


# Role-list mode (an LDAP-attribute-only rule form issues no constant): roles claim = tokenGroups
# (always carries the primary group); predicts Open WebUI v0.13.4 utils/oauth.py get_user_role.

DOCS_USERS = "docs-users"
DOCS_ADMINS = "docs-admins"
PRIMARY = "CANARY-GROUP-primary"
OTHER = "CANARY-GROUP-other"
ROLE_ARGS = [
    "--roles-claim",
    "groups",
    "--allowed-roles",
    DOCS_USERS,
    "--admin-roles",
    DOCS_ADMINS,
    "--email-claim",
    "upn",
]


def _decode(tmp_path, claims, *extra):
    f = tmp_path / "id.jwt"
    token = make_jwt(claims)
    f.write_text(token)
    return chk.main(["--decode-only", str(f), *ROLE_ARGS, *extra]), token


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (["a", "b"], ["a", "b"]),
        ("a,b", ["a", "b"]),
        ("a;b", ["a;b"]),
        ("a", ["a"]),
        (7, ["7"]),
        (None, []),
        ({"x": 1}, []),
        ([], []),
    ],
)
def test_openwebui_roles_reads_the_claim_like_open_webui(value, expected):
    assert chk.openwebui_roles(value) == expected


@pytest.mark.parametrize(
    ("roles", "outcome"),
    [
        ([PRIMARY, DOCS_USERS], "user"),
        ([PRIMARY, DOCS_ADMINS], "admin"),
        ([PRIMARY, DOCS_USERS, DOCS_ADMINS], "admin"),
        ([PRIMARY, OTHER], "refused"),
        (["*"], "refused"),  # a group literally named * is not a wildcard in the claim
        ([PRIMARY, "DOCS-USERS"], "refused"),  # exact, case-sensitive match
        ([PRIMARY, "CORP\\docs-users"], "refused"),  # a domain prefix is a different value
        ([], "unchanged"),
    ],
)
def test_predict_outcome_matches_open_webui(roles, outcome):
    assert chk.predict_outcome(roles, [DOCS_USERS], [DOCS_ADMINS]) == outcome


@pytest.mark.parametrize("bad", ["*", "a,*", "signed-in", "a,,b", "a b", ",a", "a,"])
def test_role_lists_are_refused_like_the_chart(bad, capsys):
    rc = chk.main(["--decode-only", "x", "--allowed-roles", bad, "--admin-roles", DOCS_ADMINS])
    assert rc == 2 and "FAIL: role lists" in capsys.readouterr().out


@pytest.mark.parametrize(
    "argv",
    [
        ["--allowed-roles", DOCS_USERS],
        ["--admin-roles", DOCS_ADMINS],
        ["--expect-refused"],
        [*ROLE_ARGS, "--expect-baseline-only"],
    ],
)
def test_role_list_mode_usage_errors(argv, capsys):
    assert chk.main(["--decode-only", "x", *argv]) == 2
    assert "FAIL:" in capsys.readouterr().out


def test_parse_role_list_keeps_a_domain_qualified_name_verbatim():
    assert chk.parse_role_list("CORP\\docs-users,docs-admins") == [
        "CORP\\docs-users",
        "docs-admins",
    ]


@pytest.mark.parametrize(
    ("groups", "matched_allowed", "matched_admin", "outcome"),
    [
        ([PRIMARY, OTHER, DOCS_USERS], DOCS_USERS, "(none)", "user"),
        ([PRIMARY, DOCS_ADMINS], "(none)", DOCS_ADMINS, "admin"),
        ([PRIMARY, DOCS_USERS, DOCS_ADMINS], DOCS_USERS, DOCS_ADMINS, "admin"),
    ],
)
def test_role_list_mode_reports_matches_and_outcome_without_other_values(
    tmp_path, capsys, groups, matched_allowed, matched_admin, outcome
):
    claims = {"groups": groups, "upn": UPN, "name": DISPLAY, "aud": CLIENT_ID}
    rc, token = _decode(tmp_path, claims)
    out = capsys.readouterr().out
    assert rc == 0, out
    assert f"roles claim 'groups': present, type=list, form=list, count={len(groups)}" in out
    assert f"configured allowed roles matched: {matched_allowed}" in out
    assert f"configured admin roles matched: {matched_admin}" in out
    assert f"predicted Open WebUI v0.13.4 outcome: {outcome}\n" in out
    assert f"ID token size: {len(token)} bytes" in out
    assert "baseline role" not in out and "RESULT: ok" in out
    for canary in (PRIMARY, OTHER, UPN, DISPLAY, token, "CANARY-SIGNATURE", "eyJ"):
        assert canary not in out


def test_role_list_mode_no_docs_group_is_refused_and_expect_refused_passes(tmp_path, capsys):
    claims = {"groups": [PRIMARY, OTHER], "upn": UPN, "name": DISPLAY}
    rc, _ = _decode(tmp_path, claims)
    out = capsys.readouterr().out
    assert rc == 8 and "outcome: refused (redirect to /auth?error=..., no session cookie)" in out
    assert "FAIL: the account matches no configured role; Open WebUI would refuse it" in out
    rc, _ = _decode(tmp_path, claims, "--expect-refused")
    out = capsys.readouterr().out
    assert rc == 0 and "outcome: refused" in out and PRIMARY not in out and OTHER not in out


def test_role_list_mode_expect_refused_fails_for_a_docs_group_member(tmp_path, capsys):
    rc, _ = _decode(
        tmp_path, {"groups": [PRIMARY, DOCS_USERS], "upn": UPN, "name": "n"}, "--expect-refused"
    )
    assert rc == 8
    assert (
        "FAIL: the account matches a configured role; expected a refusal" in capsys.readouterr().out
    )


@pytest.mark.parametrize(
    "claims", [{"upn": UPN, "name": "n"}, {"groups": [], "upn": UPN, "name": "n"}]
)
def test_role_list_mode_absent_claim_fails_even_when_a_refusal_is_expected(
    tmp_path, capsys, claims
):
    # Without the claim Open WebUI keeps the stored role, so revocation needs it every sign-in.
    for extra in ((), ("--expect-refused",)):
        rc, _ = _decode(tmp_path, claims, *extra)
        out = capsys.readouterr().out
        assert rc == 8 and "no role decision" in out
        assert (
            "FAIL: roles claim is absent or empty: Open WebUI would not recompute the role" in out
        )


@pytest.mark.parametrize(
    ("value", "form", "count", "outcome"),
    [
        (f"{PRIMARY},{DOCS_USERS}", "string split on ','", 2, "user"),
        (PRIMARY, "single string", 1, "refused"),
        (f"{PRIMARY};{DOCS_USERS}", "single string", 1, "refused"),  # ';' is not a role separator
    ],
)
def test_role_list_mode_string_claim_forms(tmp_path, capsys, value, form, count, outcome):
    rc, _ = _decode(tmp_path, {"groups": value, "upn": UPN, "name": "n"})
    out = capsys.readouterr().out
    assert f"type=string, form={form}, count={count}" in out
    assert f"predicted Open WebUI v0.13.4 outcome: {outcome}" in out
    assert rc == (0 if outcome == "user" else 8)
    assert PRIMARY not in out


@pytest.mark.parametrize(
    ("claim_value", "allowed", "hint"),
    [
        ("Docs-Users", DOCS_USERS, "ignoring letter case"),
        ("CORP\\docs-users", DOCS_USERS, "with a domain prefix"),
        ("docs-users", "CORP\\docs-users", "without the domain prefix"),
        # sh removed an unquoted backslash from airgap.env: CORP\docs-users -> CORPdocs-users
        ("CORP\\docs-users", "CORPdocs-users", "an unquoted backslash was removed"),
    ],
)
def test_role_list_mode_near_miss_hints_fail_and_name_only_the_configured_role(
    tmp_path, capsys, claim_value, allowed, hint
):
    f = tmp_path / "id.jwt"
    f.write_text(make_jwt({"groups": [PRIMARY, claim_value], "upn": UPN, "name": "n"}))
    rc = chk.main(
        [
            "--decode-only",
            str(f),
            "--roles-claim",
            "groups",
            "--allowed-roles",
            allowed,
            "--admin-roles",
            DOCS_ADMINS,
        ]
    )
    out = capsys.readouterr().out
    assert rc == 8 and hint in out and f"configured role '{allowed}'" in out
    assert out.strip().splitlines()[-1] in (
        "FAIL: a configured role differs from a claim value only by form (see hint)",
        "FAIL: the configured role form does not match the claim's value form",
    )
    assert PRIMARY not in out
    if claim_value != allowed:
        assert f"'{claim_value}'" not in out


@pytest.mark.parametrize(
    ("size", "warn"),
    [(100, False), (chk.ID_TOKEN_WARN_BYTES, False), (chk.ID_TOKEN_WARN_BYTES + 1, True)],
)
def test_id_token_size_lines(size, warn):
    lines = chk.id_token_size_lines(size)
    assert lines[0] == f"ID token size: {size} bytes"
    if not warn:
        assert len(lines) == 1
    else:
        assert len(lines) == 2 and lines[1].startswith("WARN:")
        assert "sign-out" in lines[1] and "id_token_hint" in lines[1] and "16384" in lines[1]


def test_id_token_size_threshold_leaves_room_in_the_idp_request_limit():
    # The sign-out URL carries the whole token; the IdP's own cookies share the
    # 16384-byte http.sys default with it.
    assert chk.ID_TOKEN_WARN_BYTES <= 16384 // 2


def test_large_id_token_warns_without_failing_and_prints_no_values(tmp_path, capsys):
    groups = [PRIMARY, DOCS_USERS] + [f"{OTHER}-{i:04d}" for i in range(400)]
    rc, token = _decode(tmp_path, {"groups": groups, "upn": UPN, "name": "n"})
    out = capsys.readouterr().out
    assert len(token) > chk.ID_TOKEN_WARN_BYTES
    assert rc == 0 and f"ID token size: {len(token)} bytes" in out
    assert "WARN: the ID token is above 8000 bytes: sign-out sends it" in out
    assert OTHER not in out and PRIMARY not in out


def test_baseline_mode_also_reports_the_id_token_size(tmp_path, capsys):
    f = tmp_path / "id.jwt"
    token = make_jwt({"roles": [BASELINE, GROUP], "upn": UPN, "name": DISPLAY})
    f.write_text(token + "\n")
    assert chk.main(["--decode-only", str(f), *UPN_ARG]) == 0
    assert f"ID token size: {len(token)} bytes" in capsys.readouterr().out


@needs_openssl
def test_paste_role_list_mode_against_the_fake_adfs(adfs):
    adfs.claims_fn = lambda n: {
        "groups": [PRIMARY, OTHER, DOCS_ADMINS],
        "upn": UPN,
        "name": DISPLAY,
    }
    rc, out, pasted = run_paste(adfs, lambda loc: loc, *ROLE_ARGS)
    assert rc == 0, out
    assert "roles claim 'groups': present, type=list, form=list, count=3" in out
    assert f"configured admin roles matched: {DOCS_ADMINS}" in out
    assert "predicted Open WebUI v0.13.4 outcome: admin" in out and "ID token size: " in out
    assert PRIMARY not in out and OTHER not in out
    assert_paste_no_leak(out, pasted)


@needs_openssl
def test_listener_role_list_mode_expect_refused_against_the_fake_adfs(adfs):
    adfs.claims_fn = lambda n: {"groups": PRIMARY, "upn": UPN, "name": DISPLAY}
    rc, out = run_check(adfs, *ROLE_ARGS, "--expect-refused")
    assert rc == 0, out
    assert (
        "form=single string, count=1" in out and "outcome: refused (redirect to /auth?error=" in out
    )
    assert PRIMARY not in out
    assert_no_leak(out)


# Domain-qualified names are the default: tokenGroups spans the forest, so a bare name also
# matches any trusted domain's same-named group (fails open); a lost backslash fails closed.
Q_USERS = "CORP\\docs-users"
Q_ADMINS = "CORP\\docs-admins"
Q_PRIMARY = "CANARYDOM\\CANARY-GROUP-primary"
Q_ARGS = [*ROLE_ARGS[:2], "--allowed-roles", Q_USERS, "--admin-roles", Q_ADMINS, *ROLE_ARGS[6:]]


def _decode_q(tmp_path, groups, *extra):
    f = tmp_path / "id.jwt"
    f.write_text(make_jwt({"groups": groups, "upn": UPN, "name": DISPLAY}))
    return chk.main(["--decode-only", str(f), *extra])


def test_domain_qualified_roles_match_exactly_without_the_bare_name_warning(tmp_path, capsys):
    rc = _decode_q(tmp_path, [Q_PRIMARY, Q_ADMINS], *Q_ARGS)
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "configured role form: domain-qualified" in out
    assert "claim value form: domain-qualified" in out
    assert f"configured admin roles matched: {Q_ADMINS}" in out
    assert "predicted Open WebUI v0.13.4 outcome: admin" in out
    assert "WARN: a bare configured role" not in out and "MISMATCH" not in out
    assert Q_PRIMARY not in out and "CANARYDOM" not in out


@pytest.mark.parametrize(
    ("groups", "args", "config_form", "claim_form"),
    [
        ([Q_PRIMARY, Q_USERS], ROLE_ARGS, "bare", "domain-qualified"),
        ([PRIMARY, DOCS_USERS], Q_ARGS, "domain-qualified", "bare"),
    ],
)
def test_form_mismatch_is_reported_and_fails(
    tmp_path, capsys, groups, args, config_form, claim_form
):
    for extra in ((), ("--expect-refused",)):
        rc = _decode_q(tmp_path, groups, *args, *extra)
        out = capsys.readouterr().out
        assert rc == 8
        assert (
            f"MISMATCH: the configured roles are {config_form} names but the claim's values "
            f"are {claim_form}; no configured role can match"
        ) in out
        assert "FAIL: the configured role form does not match the claim's value form" in out
        assert PRIMARY not in out


def test_bare_configured_roles_warn_and_name_the_multi_domain_count_only(tmp_path, capsys):
    groups = [PRIMARY, DOCS_USERS, "CANARYDOM\\docs-admins", "OTHERDOM\\docs-admins"]
    rc = _decode_q(tmp_path, groups, *ROLE_ARGS)
    out = capsys.readouterr().out
    # bare docs-users matches, but the account holds docs-admins only domain-qualified
    assert rc == 8 and "predicted Open WebUI v0.13.4 outcome: user" in out
    assert "claim value form: mixed" in out
    assert "WARN: a bare configured role also matches a same-named group" in out
    assert (
        "WARN: configured role 'docs-admins' is a bare name and the claim holds a group of "
        "that name from 2 domains"
    ) in out
    assert "CANARYDOM" not in out and "OTHERDOM" not in out and PRIMARY not in out


# A rule form may emit its rule names (role-upn, role-name, role-groups) or URIs as claim
# names instead of the plain names; confirmed only on the site.

RULE_NAMED = {"role-upn": UPN, "role-name": DISPLAY, "role-groups": [Q_PRIMARY, Q_USERS]}


def test_claim_flags_default_to_the_chart_defaults():
    args = chk.parse_args([])
    assert (args.email_claim, args.username_claim, args.group_claim, args.roles_claim) == (
        "email",
        "name",
        "groups",
        "roles",
    )


def test_missing_claims_suggest_the_rule_named_claims_and_print_env_lines(tmp_path, capsys):
    f = tmp_path / "id.jwt"
    token = make_jwt(RULE_NAMED)
    f.write_text(token)
    rc = chk.main(["--decode-only", str(f), "--allowed-roles", Q_USERS, "--admin-roles", Q_ADMINS])
    out = capsys.readouterr().out
    assert rc == 8  # the configured roles claim is absent
    assert "claim names: role-groups, role-name, role-upn" in out
    for label, wanted, guess in (
        ("email", "email", "role-upn"),
        ("username", "name", "role-name"),
        ("group", "groups", "role-groups"),
        ("roles", "roles", "role-groups"),  # role-list mode: roles claim = group claim
    ):
        assert (
            f"{label} claim name '{wanted}': absent; closest claim name in the token: '{guess}'"
        ) in out
    env_block = out.split("airgap.env lines for what this token carries (review, then paste):\n")[1]
    assert env_block.splitlines()[:6] == [
        "OPENWEBUI_OIDC_EMAIL_CLAIM=role-upn",
        "OPENWEBUI_OIDC_USERNAME_CLAIM=role-name",
        "OPENWEBUI_OIDC_GROUP_CLAIM=role-groups",
        "OPENWEBUI_OIDC_ROLES_CLAIM=role-groups",
        "OPENWEBUI_OIDC_ALLOWED_ROLES='CORP\\docs-users'",
        "OPENWEBUI_OIDC_ADMIN_ROLES='CORP\\docs-admins'",
    ]
    for canary in (UPN, DISPLAY, Q_PRIMARY, "CANARYDOM", token):
        assert canary not in out


def test_rule_named_claims_pass_when_configured(tmp_path, capsys):
    f = tmp_path / "id.jwt"
    f.write_text(make_jwt(RULE_NAMED))
    argv = ["--decode-only", str(f), "--allowed-roles", Q_USERS, "--admin-roles", Q_ADMINS]
    argv += ["--email-claim", "role-upn", "--username-claim", "role-name"]
    argv += ["--group-claim", "role-groups", "--roles-claim", "role-groups"]
    assert chk.main(argv) == 0
    out = capsys.readouterr().out
    assert "roles claim name 'role-groups': present" in out
    assert "predicted Open WebUI v0.13.4 outcome: user" in out


def test_uri_claim_names_and_no_match_are_reported(tmp_path, capsys):
    uri = "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/upn"
    f = tmp_path / "id.jwt"
    f.write_text(make_jwt({uri: UPN, "unrelated": "x", "roles": [BASELINE, GROUP]}))
    assert chk.main(["--decode-only", str(f)]) == 8
    out = capsys.readouterr().out
    assert f"email claim name 'email': absent; closest claim name in the token: '{uri}'" in out
    assert f"OPENWEBUI_OIDC_EMAIL_CLAIM={uri}\n" in out
    assert "group claim name 'groups': absent; closest claim name in the token: (none)" in out
    assert "# OPENWEBUI_OIDC_GROUP_CLAIM=  (no matching claim found)" in out
    assert UPN not in out


def test_printed_env_lines_survive_sh_sourcing_verbatim(tmp_path, capsys):
    f = tmp_path / "id.jwt"
    f.write_text(make_jwt(RULE_NAMED))
    allowed, admin = "CORP\\docs-users,CORP\\docs-readers", "CORP\\docs-admins"
    chk.main(["--decode-only", str(f), "--allowed-roles", allowed, "--admin-roles", admin])
    out = capsys.readouterr().out
    lines = [ln for ln in out.splitlines() if ln.startswith("OPENWEBUI_OIDC_")]
    env_file = tmp_path / "airgap.env"
    env_file.write_text("\n".join(lines) + "\n")
    got = subprocess.run(
        [
            "sh",
            "-c",
            (
                '. "$1"; printf "%s|%s|%s" "$OPENWEBUI_OIDC_ALLOWED_ROLES" '
                '"$OPENWEBUI_OIDC_ADMIN_ROLES" "$OPENWEBUI_OIDC_ROLES_CLAIM"'
            ),
            "sh",
            str(env_file),
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert got == f"{allowed}|{admin}|role-groups"


# Access-token mode: AD FS issues for urn:microsoft:userinfo when the authorize request names
# no resource, which every gateway refuses. Values below are canaries: none may be printed.

TEAM = "CORP\\team-mainframe"  # configured by the operator: printed when it matches
GW_AUD = "urn:team-tools:splunk"  # configured: printed when it matches
AT_SUB = "CANARY-AT-SUB-77"
AT_ISS = "http://CANARY-ISS.example/adfs/services/trust"
AT_OTHER_AUD = "CANARY-AUD-other"
AT_OTHER_GROUP = "CORP\\CANARY-GROUP-other"
AT_CANARIES = (AT_SUB, AT_ISS, AT_OTHER_AUD, AT_OTHER_GROUP, "CANARY-GROUP", "CANARY-SIGNATURE")


def make_access(claims: dict[str, Any] | None = None, header: dict[str, Any] | None = None,
                drop: tuple[str, ...] = ()) -> str:
    now = int(time.time())
    body = {
        "iss": AT_ISS,
        "aud": [GW_AUD, AT_OTHER_AUD],
        "sub": AT_SUB,
        "iat": now,
        "exp": now + 3600,
        "groups": [TEAM, AT_OTHER_GROUP],
    } | (claims or {})
    body = {k: v for k, v in body.items() if k not in drop}
    head = header if header is not None else {"alg": "RS256", "kid": "CANARY-KID"}
    return f"{b64(head)}.{b64(body)}.{chk.b64url_nopad(b'CANARY-SIGNATURE')}"


def assert_no_at_leak(out: str) -> None:
    for canary in AT_CANARIES:
        assert canary not in out, f"output leaked {canary[:12]}..."
    assert not JWT_SHAPE.search(out), "output leaked a JWT"


def _access(tmp_path, token: str, *extra: str) -> tuple[int, str]:
    f = tmp_path / "at.jwt"
    f.write_text(token)
    return chk.main(["--decode-only", str(f), "--access-token", *extra]), f.name


GOOD_ARGS = ("--team-group", TEAM, "--gateway-audience", GW_AUD, "--expect-iss", AT_ISS)


def _verdict(out: str) -> str:
    lines = [ln for ln in out.splitlines() if ln.startswith("access token verdict: ")]
    assert len(lines) == 1, out
    return lines[0].removeprefix("access token verdict: ")


def test_access_token_that_a_gateway_accepts_is_ok(tmp_path, capsys):
    rc, _ = _access(tmp_path, make_access(), *GOOD_ARGS)
    out = capsys.readouterr().out
    assert rc == 0, out
    assert _verdict(out) == "ok"
    assert "aud: count=2, urn:microsoft:userinfo: no, the client ID: not checked" in out
    assert f"configured gateway audiences matched: {GW_AUD}" in out
    assert "group claim 'groups': present, type=list, count=2, form=domain-qualified" in out
    assert f"configured team group '{TEAM}': present" in out
    assert "iss: equals the --expect-iss value; set the gateway issuer to that value" in out
    assert "sub: present" in out
    assert "lifetime: 3600 s" in out and "refresh token issued: not checked offline" in out
    assert "access token alg: RS256, key id present: yes" in out
    assert "claim names: aud, exp, groups, iat, iss, sub" in out
    assert out.rstrip().endswith("RESULT: ok - the access token meets every gateway expectation")
    assert_no_at_leak(out)


# One case per verdict code; the expected code is written out, not derived.
VERDICT_CASES = [
    ("userinfo_audience", make_access({"aud": "urn:microsoft:userinfo"})),
    ("userinfo_audience", make_access({"aud": ["urn:microsoft:userinfo", GW_AUD]}, drop=("groups",))),
    ("opaque", "CANARY-GROUP-opaque-reference-token"),
    ("opaque", "a.b.c"),
    ("unsupported_alg", make_access(header={"alg": "HS256", "kid": "k"})),
    ("unsupported_alg", make_access(header={"alg": "RS256"})),
    ("unsupported_alg", make_access(header={"alg": "ES256", "kid": "k"})),  # gateway default RS256
    ("too_large", make_access({"groups": [TEAM] + [f"CORP\\CANARY-GROUP-{i:05d}" for i in range(2000)]})),
    ("issuer_mismatch", make_access({"iss": "http://CANARY-ISS.example/other"})),
    ("claims_missing", make_access({"aud": [GW_AUD, 5]})),  # PyJWT refuses a non-string member
    ("claims_missing", make_access({"iat": "yesterday"})),
    ("claims_missing", make_access({"exp": float("nan")})),
    ("claims_missing", make_access(drop=("sub",))),
    ("claims_missing", make_access(drop=("exp",))),
    ("claims_missing", make_access({"aud": []})),
    ("no_groups", make_access(drop=("groups",))),
    ("no_groups", make_access({"groups": []})),
    ("team_group_missing", make_access({"groups": [AT_OTHER_GROUP]})),
    ("gateway_audience_missing", make_access({"aud": AT_OTHER_AUD})),
]


# Explicit ids: make_access() stamps iat/exp from the clock, so token-derived ids
# would differ between the CI shard-selection and run collections.
@pytest.mark.parametrize(("code", "token"), VERDICT_CASES,
                         ids=[f"{code}-{n}" for n, (code, _) in enumerate(VERDICT_CASES)])
def test_access_token_verdicts_are_fixed_and_print_no_token_value(request, tmp_path, capsys, code, token):
    assert token not in request.node.nodeid  # nor in the test id that CI logs print
    rc, _ = _access(tmp_path, token, *GOOD_ARGS)
    out = capsys.readouterr().out
    assert rc == 10, out
    assert _verdict(out) == code
    assert out.rstrip().splitlines()[-1] == f"FAIL: {chk.ACCESS_VERDICTS[code]}"
    assert_no_at_leak(out)
    assert "Traceback" not in out


# tool_auth.verify_token refuses every token below, so the probe must not say "ok";
# nbf/iat/exp follow PyJWT's rules with the gateway's 30 s leeway.
_T = int(time.time())
_NO_TEAM = ("--gateway-audience", GW_AUD, "--expect-iss", AT_ISS)
_NO_ISS = ("--team-group", TEAM, "--gateway-audience", GW_AUD)
SKIPPED_CHECK_CASES = [
    ("team_group_unchecked", make_access({"groups": [AT_OTHER_GROUP]}), _NO_TEAM),
    ("team_group_unchecked", make_access(), _NO_TEAM),
    ("no_groups", make_access({"groups": ["", ""]}), _NO_TEAM),  # tool_auth._groups drops ""
    ("no_groups", make_access({"groups": ["", 7, None]}), GOOD_ARGS),
    ("issuer_unchecked", make_access({"iss": "http://CANARY-ISS.example/other"}), _NO_ISS),
    ("issuer_unchecked", make_access(), _NO_ISS),
    ("not_yet_valid", make_access({"nbf": _T + 3600}), GOOD_ARGS),
    ("not_yet_valid", make_access({"iat": _T + 3600, "exp": _T + 7200}), GOOD_ARGS),
    ("claims_missing", make_access({"nbf": "CANARY-GROUP-soon"}), GOOD_ARGS),  # PyJWT DecodeError
    ("claims_missing", make_access({"nbf": None}), GOOD_ARGS),
    ("claims_missing", make_access({"nbf": float("inf")}), GOOD_ARGS),
    ("expired", make_access({"iat": _T - 7200, "exp": _T - 3600}), GOOD_ARGS),  # offline too
]


@pytest.mark.parametrize(("code", "token", "args"), SKIPPED_CHECK_CASES,
                         ids=[f"{code}-{n}" for n, (code, _, _) in enumerate(SKIPPED_CHECK_CASES)])
def test_access_token_is_never_ok_where_the_gateway_refuses(request, tmp_path, capsys, code, token,
                                                           args):
    assert token not in request.node.nodeid
    rc, _ = _access(tmp_path, token, *args)
    out = capsys.readouterr().out
    assert rc == 10, out
    assert _verdict(out) == code
    assert out.rstrip().splitlines()[-1] == f"FAIL: {chk.ACCESS_VERDICTS[code]}"
    assert "RESULT: ok" not in out and "Traceback" not in out
    assert_no_at_leak(out)


# PyJWT 2.15 (the gateway's verifier): int(nbf) or int(iat) > now + leeway is not
# yet valid; int(exp) <= now - leeway is expired. Expected codes are written out.
_NOW = 1_000_000.0
TIME_CASES = [
    ("ok", {"nbf": 1_000_030}),
    ("ok", {"nbf": 1_000_030.9}),  # int() truncates
    ("not_yet_valid", {"nbf": 1_000_031}),
    ("ok", {"iat": 1_000_030, "exp": 1_003_600}),
    ("not_yet_valid", {"iat": 1_000_031, "exp": 1_003_600}),
    ("ok", {"iat": 999_000, "exp": 999_971}),
    ("expired", {"iat": 999_000, "exp": 999_970}),
    ("expired", {"iat": 999_000, "exp": 999_970.9}),
]


@pytest.mark.parametrize(("code", "claims"), TIME_CASES,
                         ids=[f"{code}-{n}" for n, (code, _) in enumerate(TIME_CASES)])
def test_access_token_time_rules_mirror_the_gateway_leeway(code, claims):
    body = {"iat": 999_000, "exp": 1_003_600} | claims
    _, verdict = chk.analyse_access_token(
        make_access(body), issuers=[("--expect-iss value", AT_ISS)], client_id=None,
        group_claim="groups", team_group=TEAM, gateway_audiences=[GW_AUD], refresh_issued=None,
        now=_NOW,
    )
    assert verdict == code


def test_access_token_leeway_is_the_gateway_default():
    import dataclasses

    from mainframe_rag.mcp.tool_auth import GatewayAuthConfig

    (field,) = [f for f in dataclasses.fields(GatewayAuthConfig) if f.name == "leeway_s"]
    assert chk.GATEWAY_LEEWAY_S == field.default == 30.0


def test_access_token_lifetime_survives_huge_times(tmp_path, capsys):
    rc, _ = _access(tmp_path, make_access({"iat": -1e308, "exp": 1e308}), *GOOD_ARGS)
    out = capsys.readouterr().out
    assert rc == 0, out  # PyJWT accepts both; the lifetime is not finite
    assert "lifetime: unknown" in out and "Traceback" not in out


def test_every_verdict_code_is_exercised_and_fixed():
    covered = ({code for code, _ in VERDICT_CASES} | {code for code, _, _ in SKIPPED_CHECK_CASES}
               | {"ok", "absent", "audience_unchecked"})
    assert covered == set(chk.ACCESS_VERDICTS)
    expired = make_access({"exp": int(time.time()) - 60})
    common = {"issuers": [("--expect-iss value", AT_ISS)], "client_id": None, "group_claim": "groups",
              "team_group": TEAM, "gateway_audiences": [GW_AUD], "refresh_issued": None}
    assert chk.analyse_access_token(expired, now=time.time(), **common)[1] == "expired"
    assert chk.analyse_access_token(None, now=time.time(), **common) == (["access token: absent"], "absent")


def test_access_token_group_claim_and_team_group_hints(tmp_path, capsys):
    rc, _ = _access(tmp_path, make_access({"groups": ["corp\\TEAM-MAINFRAME"]}), *GOOD_ARGS)
    out = capsys.readouterr().out
    assert rc == 10 and _verdict(out) == "team_group_missing"
    assert "equals it ignoring letter case" in out
    # A single string is one group for the gateway library, not a ','-split list.
    rc, _ = _access(tmp_path, make_access({"role": TEAM}, drop=("groups",)),
                    "--group-claim", "role", "--team-group", TEAM, "--gateway-audience", GW_AUD,
                    "--expect-iss", AT_ISS)
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "group claim 'role': present, type=string, count=1, form=domain-qualified" in out
    # Without --gateway-audience the token fits only a token exchange: never "ok".
    rc, _ = _access(tmp_path, make_access({"aud": AT_OTHER_AUD}), "--team-group", TEAM,
                    "--expect-iss", AT_ISS)
    out = capsys.readouterr().out
    assert rc == 10 and _verdict(out) == "audience_unchecked", out
    assert "configured gateway audiences matched" not in out
    assert_no_at_leak(out)


def test_access_token_mode_flag_rules(tmp_path, capsys, monkeypatch):
    token = make_access()
    assert _access(tmp_path, token, "--allowed-roles", "a", "--admin-roles", "b")[0] == 2
    assert _access(tmp_path, token, "--expect-baseline-only")[0] == 2
    assert _access(tmp_path, token, "--team-group", "")[0] == 2
    assert _access(tmp_path, token, "--gateway-audience", "")[0] == 2
    live = ["--access-token", "--expect-iss", AT_ISS, "--issuer", "https://adfs.invalid/adfs",
            "--client-id", CLIENT_ID, "--ca-bundle", str(tmp_path / "none.pem")]
    assert chk.main(live) == 2
    assert "FAIL: --expect-iss is for --decode-only" in capsys.readouterr().out
    f = tmp_path / "id.jwt"
    f.write_text(make_jwt({"roles": [BASELINE, GROUP], "upn": UPN, "name": DISPLAY}))
    assert chk.main(["--decode-only", str(f), "--team-group", TEAM, *UPN_ARG]) == 2
    assert chk.main(["--decode-only", str(f), "--gateway-audience", GW_AUD, *UPN_ARG]) == 2
    capsys.readouterr()
    # ADFS_TEAM_GROUP in the environment is read only in access-token mode.
    monkeypatch.setenv("ADFS_TEAM_GROUP", "CORP\\nobody")
    assert chk.main(["--decode-only", str(f), *UPN_ARG]) == 0
    assert _access(tmp_path, token)[0] == 10
    assert "configured team group 'CORP\\nobody': absent" in capsys.readouterr().out


def test_lifetime_and_refresh_warnings(tmp_path, capsys):
    now = int(time.time())
    rc, _ = _access(tmp_path, make_access({"iat": now, "exp": now + 300}), *GOOD_ARGS)
    out = capsys.readouterr().out
    assert rc == 0 and "lifetime: 300 s" in out and "WARN: the lifetime is under 600 s" in out
    lines, _ = chk.analyse_access_token(
        make_access(), issuers=None, client_id=None, group_claim="groups", team_group=None,
        gateway_audiences=[], refresh_issued=False, now=time.time(),
    )
    assert "refresh token issued: no" in lines
    assert any(ln.startswith("WARN: no refresh token") for ln in lines)


@needs_openssl
def test_access_token_flow_reports_the_forwarded_token(adfs):
    adfs.discovery_extra = {"access_token_issuer": AT_ISS}
    adfs.token_extra = {"access_token": make_access(), "refresh_token": "CANARY-REFRESH-TOKEN"}
    rc, out = run_check(adfs, "--access-token", "--team-group", TEAM, "--gateway-audience", GW_AUD)
    assert rc == 0, out
    assert "discovery: ok" in out and "callback: state ok" in out
    assert "iss: equals the discovery access_token_issuer; set the gateway issuer" in out
    assert "the client ID: no" in out and "refresh token issued: yes" in out
    assert _verdict(out) == "ok"
    assert_no_at_leak(out)
    assert_no_leak(out)
    assert "CANARY-REFRESH-TOKEN" not in out


@needs_openssl
def test_access_token_flow_refuses_a_future_token_and_an_unchecked_team_group(adfs):
    adfs.discovery_extra = {"access_token_issuer": AT_ISS}
    now = int(time.time())
    adfs.token_extra = {"access_token": make_access({"nbf": now + 3600, "iat": now + 3600,
                                                     "exp": now + 7200})}
    rc, out = run_check(adfs, "--access-token", "--team-group", TEAM, "--gateway-audience", GW_AUD)
    assert rc == 10 and _verdict(out) == "not_yet_valid", out
    adfs.token_extra = {"access_token": make_access()}
    rc, out = run_check(adfs, "--access-token", "--gateway-audience", GW_AUD)
    assert rc == 10 and _verdict(out) == "team_group_unchecked", out
    assert out.rstrip().splitlines()[-1] == f"FAIL: {chk.ACCESS_VERDICTS['team_group_unchecked']}"
    assert_no_at_leak(out)
    assert_no_leak(out)


@needs_openssl
@pytest.mark.parametrize(
    ("token_extra", "code"),
    [
        ({}, "opaque"),  # the fake's default access token is a reference string
        ({"access_token": make_access({"aud": "urn:microsoft:userinfo"})}, "userinfo_audience"),
        ({"access_token": None}, "absent"),
    ],
)
def test_access_token_flow_refusals(adfs, token_extra, code):
    adfs.token_extra = token_extra
    rc, out = run_check(adfs, "--access-token")
    assert rc == 10, out
    assert _verdict(out) == code
    assert "WARN: no refresh token" in out or code in ("opaque", "absent")
    assert out.rstrip().splitlines()[-1] == f"FAIL: {chk.ACCESS_VERDICTS[code]}"
    assert_no_at_leak(out)
    assert_no_leak(out)
