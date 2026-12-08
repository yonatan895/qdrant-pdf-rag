"""Agent tools in the dev kit image: pins, OpenCode profiles, mfr-opencode, follower plugin, mfr-test, habits."""

import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import time
import zipfile
from pathlib import Path

import pytest
from scripts import license_inventory as li

from tests import helpers_devkit_kit as kit
from tests.helpers_airgap import REPO
from tests.helpers_devkit_kit import (
    AGENTS,
    INSTALLER,
    PAYLOADS,
    REFUSAL_STEPS,
    _agent_permission,
    _base_repo,
    _context,
    _git,
    _gone,
    _load_workers,
    _mfr_test_base,
    _mfr_test_in_shell,
)
from tests.helpers_opencode_shell_table import (
    CONTROLLER_TABLE,
    GIT_DENIED,
    RULE,
    decide,
)
from tests.helpers_opencode_shell_table import TABLE as SHELL_TABLE

follower, js_runtime = kit.follower, kit.js_runtime


ISSUE_PINS = {
    "herdr-core-pin.txt": {
        "version": "0.1.22",
        "sha256": "3054ec3992ce80c5715d721caa9dcefa6056721d15dc113f4750afce763ba5df",
        "binary-sha256": "b8a6ed378e1c8be04452aa23cf12ddec87f1479627d6b4f9ed7ab65abe8f619f",
        "license": "Apache-2.0",
    },
    "opencode-pin.txt": {
        "version": "2.4.4",
        "sha256": "c70a43cb2fbbf9724aaba2c7fa47124f5af434f382083fab01508e08ed51c93c",
        "binary-sha256": "fcd03c183ab007679b84b4d0ade27cc8d71c009db5a1f5f306c87b2380c0bb40",
        "license": "MIT",
    },
    # The archive OpenCode 2.4.4 itself downloads when no rg is on PATH (its embedded sha256).
    "rg-pin.txt": {
        "version": "15.2.0",
        "sha256": "33e15bcf1624b25cdd2a55813a47a2f95dbe126268203e76aa6a585d1e7b149c",
        "binary-sha256": "e62198eb19b136b88c330af83647b5a962cb99b6b1f066758568f12de1974849",
        "license": "MIT OR Unlicense",
    },
    "fd-pin.txt": {
        "version": "10.5.2",
        "sha256": "7e2d07fa2b8807642aaec67b7e2972a9fbe4db26fcb340a7372392db42b26694",
        "binary-sha256": "bd664fa3c5c4919234adf2b489c4b7ec47282e8e926c012e3f67112cf9f8c182",
        "license": "MIT OR Apache-2.0",
    },
    "ast-grep-pin.txt": {
        "version": "0.51.3",
        "sha256": "22803eb0c5bf83164fb7fd76d4721d355ecf0c8466ef47342c1ec7d80897ca47",
        "binary-sha256": "9abc33cdb0e75c909bead3cefb94deccb1e4d71751392ff5f5bff7d1d09d6861",
        "license": "MIT",
    },
    "uv-pin.txt": {
        "version": "0.13.12",
        "sha256": "0161ae6528adaf5e9d4520bdbe8d55f88de35a3ee6e1ec2db6da9b0358e859f1",
        "binary-sha256": "56bcc7c9a7ad3675665d490a366916f8154b408a60eaccf271c907cbf253b872",
        "license": "MIT OR Apache-2.0",
    },
}
# Each dual licence's second text, committed beside the first and pinned in license-also.
SECOND_LICENCES = {"rg": "UNLICENSE", "fd": "LICENSE-APACHE", "uv": "LICENSE-APACHE"}


def test_agent_tool_pins_are_the_issue_digests_and_their_licences_are_pinned():
    for name, expected in ISSUE_PINS.items():
        pin = li.read_pin(REPO, f"images/devkit/agents/{name}")
        assert {k: pin[k] for k in expected} == expected, name
        assert pin["origin"].startswith("https://") and pin["origin"].endswith("/" + pin["asset"])
        tool = name.removesuffix("-pin.txt")
        licence = (AGENTS / f"{tool}-LICENSE").read_bytes()
        assert hashlib.sha256(licence).hexdigest() == pin["license-sha256"]
    # OpenCode's archive holds no licence: the tag's LICENSE is the source, by commit.
    assert "5b84793faccfc258d866080ae3d9bdc3586c6ae9/LICENSE" in li.read_pin(
        REPO, "images/devkit/agents/opencode-pin.txt")["license-source"]
    assert (AGENTS / "opencode-LICENSE").read_text().startswith("MIT License\n")
    assert "Apache License" in (AGENTS / "herdr-core-LICENSE").read_text()
    for tool, name in SECOND_LICENCES.items():
        also = dict(item.split("=") for item in li.read_pin(REPO, f"images/devkit/agents/{tool}-pin.txt")[
            "license-also"].split())
        assert hashlib.sha256((AGENTS / f"{tool}-{name}").read_bytes()).hexdigest() == also[name], tool
    assert "Apache License" in (AGENTS / "uv-LICENSE-APACHE").read_text()
    assert "unencumbered software released into the public domain" in (AGENTS / "rg-UNLICENSE").read_text()


def _fake_tool_archive(path: Path, members: dict[str, bytes], *, link: str | None = None) -> None:
    with tarfile.open(path, "w:gz") as handle:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o755
            handle.addfile(info, io.BytesIO(data))
        if link:
            info = tarfile.TarInfo(link)
            info.type, info.linkname = tarfile.SYMTYPE, "/etc/passwd"
            handle.addfile(info)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _fake_zip(path: Path, members: dict[str, bytes], *, link: str | None = None) -> None:
    with zipfile.ZipFile(path, "w") as handle:
        for name, data in members.items():
            info = zipfile.ZipInfo(name)
            info.external_attr = 0o100755 << 16
            handle.writestr(info, data)
        if link:
            info = zipfile.ZipInfo(link)
            info.external_attr = 0o120777 << 16
            handle.writestr(info, "/etc/passwd")


def _search_tool_fakes(pins: Path, archives: Path) -> dict[str, dict[str, bytes]]:
    """Stand-ins for the search tools' assets in each shape: a tar under one directory with
    two licence texts (rg, fd), a zip with an extra binary not installed
    (ast-grep), and a tar holding two binaries and no licence (uv)."""
    rg = {"rg": b"#!/bin/sh\necho 'ripgrep 15.2.0 (rev x)'\n", "LICENSE-MIT": b"MIT (rg test copy)\n",
          "UNLICENSE": b"Unlicense (test copy)\n", "COPYING": b"dual (test copy)\n"}
    fd = {"fd": b"#!/bin/sh\necho 'fd 10.5.2'\n", "LICENSE-MIT": b"MIT (fd test copy)\n",
          "LICENSE-APACHE": b"Apache (fd test copy)\n"}
    ast_grep = {"ast-grep": b"#!/bin/sh\necho 'ast-grep 0.51.3'\n", "sg": b"#!/bin/sh\necho sg\n",
                "LICENSE": b"MIT (ast-grep test copy)\n"}
    uv = {"uv": b"#!/bin/sh\necho 'uv 0.13.12 (x)'\n", "uvx": b"#!/bin/sh\necho uvx\n",
          "LICENSE": b"MIT (uv test copy)\n", "LICENSE-APACHE": b"Apache (uv test copy)\n"}
    _fake_tool_archive(archives / "rg.tar.gz", {f"rg-x/{k}": v for k, v in rg.items()})
    _fake_tool_archive(archives / "fd.tar.gz", {f"fd-x/{k}": v for k, v in fd.items()})
    _fake_zip(archives / "ast-grep.zip", {k: v for k, v in ast_grep.items() if k != "LICENSE"})
    _fake_tool_archive(archives / "uv.tar.gz", {f"uv-x/{k}": uv[k] for k in ("uv", "uvx")})
    for name, data in (("ast-grep-LICENSE", ast_grep["LICENSE"]), ("uv-LICENSE", uv["LICENSE"]),
                       ("uv-LICENSE-APACHE", uv["LICENSE-APACHE"])):
        (pins / name).write_bytes(data)

    def pin(tool: str, version: str, asset: str, binary: bytes, lines: str) -> None:
        (pins / f"{tool}-pin.txt").write_text(
            f"version: {version}\nasset: {asset}\nsha256: {_sha((archives / asset).read_bytes())}\n"
            f"binary-sha256: {_sha(binary)}\norigin: https://github.example/download/{asset}\n{lines}")

    pin("rg", "15.2.0", "rg.tar.gz", rg["rg"],
        f"archive-dir: rg-x\nbinary: rg\nlicense: MIT OR Unlicense\nlicense-member: LICENSE-MIT\n"
        f"license-sha256: {_sha(rg['LICENSE-MIT'])}\n"
        f"license-also: UNLICENSE={_sha(rg['UNLICENSE'])} COPYING={_sha(rg['COPYING'])}\n")
    pin("fd", "10.5.2", "fd.tar.gz", fd["fd"],
        f"archive-dir: fd-x\nbinary: fd\nlicense: MIT OR Apache-2.0\nlicense-member: LICENSE-MIT\n"
        f"license-sha256: {_sha(fd['LICENSE-MIT'])}\nlicense-also: LICENSE-APACHE={_sha(fd['LICENSE-APACHE'])}\n")
    pin("ast-grep", "0.51.3", "ast-grep.zip", ast_grep["ast-grep"],
        f"format: zip\nbinary: ast-grep\nlicense: MIT\nlicense-sha256: {_sha(ast_grep['LICENSE'])}\n")
    pin("uv", "0.13.12", "uv.tar.gz", uv["uv"],
        f"archive-dir: uv-x\nbinary: uv\nbinaries-also: uvx={_sha(uv['uvx'])}\nlicense: MIT OR Apache-2.0\n"
        f"license-sha256: {_sha(uv['LICENSE'])}\nlicense-also: LICENSE-APACHE={_sha(uv['LICENSE-APACHE'])}\n")
    return {"rg": rg, "fd": fd, "ast-grep": ast_grep, "uv": uv}


@pytest.fixture
def agent_archives(tmp_path):
    """Generated stand-ins for both release archives and pins naming their digests."""
    pins, archives = tmp_path / "pins", tmp_path / "archives"
    pins.mkdir()
    archives.mkdir()
    herdr = {"herdr-core": b"#!/bin/sh\necho 'hc 0.1.22'\n", "LICENSE": b"Apache License (test copy)\n",
             "THIRD-PARTY-NOTICES": b"notices (test copy)\n"}
    opencode = {"opencode": b"#!/bin/sh\necho v2.2.5 >&2\n"}  # a "v" prefix, on stderr
    oc_licence = b"MIT License (test copy)\n"
    _fake_tool_archive(archives / "herdr-core-linux-x86_64.tar.gz", herdr)
    _fake_tool_archive(archives / "opencode-linux-x64.tar.gz", opencode)
    (pins / "opencode-LICENSE").write_bytes(oc_licence)
    (pins / "herdr-core-LICENSE").write_bytes(herdr["LICENSE"])
    (pins / "herdr-core-pin.txt").write_text(
        "# test pin\nversion: 0.1.22\nasset: herdr-core-linux-x86_64.tar.gz\n"
        f"sha256: {_sha((archives / 'herdr-core-linux-x86_64.tar.gz').read_bytes())}\n"
        f"binary: herdr-core\nbinary-sha256: {_sha(herdr['herdr-core'])}\n"
        "origin: https://releases.example/core/0.1.22/herdr-core-linux-x86_64.tar.gz\nlicense: Apache-2.0\n"
        f"license-member: LICENSE\nlicense-sha256: {_sha(herdr['LICENSE'])}\n"
        f"notices-member: THIRD-PARTY-NOTICES\nnotices-sha256: {_sha(herdr['THIRD-PARTY-NOTICES'])}\n")
    (pins / "opencode-pin.txt").write_text(
        "version: 2.2.5\nasset: opencode-linux-x64.tar.gz\n"
        f"sha256: {_sha((archives / 'opencode-linux-x64.tar.gz').read_bytes())}\n"
        f"binary: opencode\nbinary-sha256: {_sha(opencode['opencode'])}\n"
        "origin: https://github.example/releases/download/v2.2.5/opencode-linux-x64.tar.gz\nlicense: MIT\n"
        f"license-sha256: {_sha(oc_licence)}\n")
    return {"pins": pins, "archives": archives, "out": tmp_path / "out", "herdr": herdr, "opencode": opencode,
            "oc_licence": oc_licence, **_search_tool_fakes(pins, archives)}


def _install_tools(ctx):
    return subprocess.run([sys.executable, "-I", str(INSTALLER), "--pins", str(ctx["pins"]), "--archives",
                           str(ctx["archives"]), "--bin-dir", str(ctx["out"] / "bin"),
                           "--license-dir", str(ctx["out"] / "licenses")],
                          capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL)


def test_agent_tools_install_only_verified_bytes_with_the_hc_link(agent_archives):
    ctx = agent_archives
    done = _install_tools(ctx)
    assert done.returncode == 0, done.stderr
    out = ctx["out"]
    assert (out / "bin/herdr-core").read_bytes() == ctx["herdr"]["herdr-core"]
    assert os.readlink(out / "bin/hc") == "herdr-core"
    assert (out / "bin/opencode").read_bytes() == ctx["opencode"]["opencode"]
    assert os.access(out / "bin/opencode", os.X_OK)
    assert (out / "licenses/herdr-core/LICENSE").read_bytes() == ctx["herdr"]["LICENSE"]
    assert (out / "licenses/herdr-core/THIRD-PARTY-NOTICES").read_bytes() == ctx["herdr"]["THIRD-PARTY-NOTICES"]
    assert (out / "licenses/opencode/LICENSE").read_bytes() == ctx["oc_licence"]
    # The search tools: binaries from each asset shape, never ast-grep's sg (a system command).
    assert sorted(p.name for p in (out / "bin").iterdir()) == [
        "ast-grep", "fd", "hc", "herdr-core", "opencode", "rg", "uv", "uvx"]
    for name, data in (("rg", ctx["rg"]["rg"]), ("fd", ctx["fd"]["fd"]), ("ast-grep", ctx["ast-grep"]["ast-grep"]), ("uv", ctx["uv"]["uv"]), ("uvx", ctx["uv"]["uvx"])):
        assert (out / "bin" / name).read_bytes() == data and os.access(out / "bin" / name, os.X_OK), name
    licences = {p.relative_to(out / "licenses").as_posix(): p.read_bytes()
                for p in (out / "licenses").rglob("*") if p.is_file()}
    assert {k: v for k, v in licences.items() if not k.startswith(("herdr-core/", "opencode/"))} == {
        "rg/LICENSE": ctx["rg"]["LICENSE-MIT"], "rg/UNLICENSE": ctx["rg"]["UNLICENSE"],
        "rg/COPYING": ctx["rg"]["COPYING"], "fd/LICENSE": ctx["fd"]["LICENSE-MIT"],
        "fd/LICENSE-APACHE": ctx["fd"]["LICENSE-APACHE"], "ast-grep/LICENSE": ctx["ast-grep"]["LICENSE"],
        "uv/LICENSE": ctx["uv"]["LICENSE"], "uv/LICENSE-APACHE": ctx["uv"]["LICENSE-APACHE"]}


def _swap_archive(ctx, asset: str, members: dict[str, bytes], **kw) -> None:
    _fake_tool_archive(ctx["archives"] / asset, members, **kw)


def _repin(ctx, name: str, field: str, value: str) -> None:
    path = ctx["pins"] / name
    lines = [f"{field}: {value}" if line.startswith(f"{field}:") else line for line in path.read_text().splitlines()]
    path.write_text("\n".join(lines) + "\n")


def _refit_archive(ctx, asset: str, pin: str, members: dict[str, bytes], **kw) -> None:
    """Replace an archive and re-pin its archive digest only, so a later check must refuse."""
    _swap_archive(ctx, asset, members, **kw)
    _repin(ctx, pin, "sha256", _sha((ctx["archives"] / asset).read_bytes()))


HERDR_ASSET, OC_ASSET = "herdr-core-linux-x86_64.tar.gz", "opencode-linux-x64.tar.gz"


@pytest.mark.parametrize("damage, message", [
    # The archive itself is not the pinned one (a re-uploaded release, a mirror).
    (lambda c: _swap_archive(c, OC_ASSET, {"opencode": b"#!/bin/sh\necho 2.2.5 tampered\n"}),
     "opencode-linux-x64.tar.gz does not match the sha256 in opencode-pin.txt"),
    (lambda c: _refit_archive(c, OC_ASSET, "opencode-pin.txt", {"opencode": b"#!/bin/sh\necho 2.2.5 # other\n"}),
     "opencode does not match the binary-sha256 in opencode-pin.txt"),
    (lambda c: _refit_archive(c, HERDR_ASSET, "herdr-core-pin.txt", {**c["herdr"], "LICENSE": b"changed\n"}),
     "the herdr-core licence does not match the license-sha256 in herdr-core-pin.txt"),
    (lambda c: _refit_archive(c, HERDR_ASSET, "herdr-core-pin.txt",
                              {**c["herdr"], "THIRD-PARTY-NOTICES": b"changed\n"}),
     "the herdr-core notices do not match the notices-sha256 in herdr-core-pin.txt"),
    (lambda c: (c["pins"] / "opencode-LICENSE").write_bytes(b"MIT License (edited)\n"),
     "the opencode licence does not match the license-sha256 in opencode-pin.txt"),
    # A member that is a link, or missing, is never followed or invented.
    (lambda c: _refit_archive(c, OC_ASSET, "opencode-pin.txt", {}, link="opencode"),
     "opencode-linux-x64.tar.gz holds opencode more than once or not as a regular file"),
    (lambda c: _refit_archive(c, OC_ASSET, "opencode-pin.txt", {"other": b"x"}),
     "opencode-linux-x64.tar.gz has no member opencode"),
    (lambda c: (_refit_archive(c, OC_ASSET, "opencode-pin.txt", {"opencode": b"#!/bin/sh\necho 2.2.50\n"}),
                _repin(c, "opencode-pin.txt", "binary-sha256", _sha(b"#!/bin/sh\necho 2.2.50\n"))),
     "opencode --version does not name the pinned version 2.2.5 (rc 0)"),
    # A pin whose origin is not https, or does not name its asset, is refused unread.
    (lambda c: _repin(c, "herdr-core-pin.txt", "origin", "http://releases.example/herdr-core-linux-x86_64.tar.gz"),
     "herdr-core-pin.txt origin is not an https URL that names its asset"),
    (lambda c: _repin(c, "opencode-pin.txt", "sha256", "PENDING"),
     "opencode-pin.txt sha256 is not 64 lowercase hex"),
    # The search tools' shapes: members under one directory, a second licence text, a second
    # binary, and a zip.
    (lambda c: _refit_archive(c, "rg.tar.gz", "rg-pin.txt", {**{f"rg-x/{k}": v for k, v in c["rg"].items()},
                                                             "rg-x/UNLICENSE": b"changed\n"}),
     "the rg licence UNLICENSE does not match its digest in the license-also of rg-pin.txt"),
    (lambda c: _refit_archive(c, "rg.tar.gz", "rg-pin.txt", {k: v for k, v in c["rg"].items()}),
     "rg.tar.gz has no member rg-x/rg"),
    (lambda c: (c["pins"] / "uv-LICENSE-APACHE").unlink(), "uv-LICENSE-APACHE is missing"),
    (lambda c: (c["pins"] / "uv-LICENSE-APACHE").write_bytes(b"changed\n"),
     "the uv licence LICENSE-APACHE does not match its digest in the license-also of uv-pin.txt"),
    (lambda c: _refit_archive(c, "uv.tar.gz", "uv-pin.txt", {"uv-x/uv": c["uv"]["uv"], "uv-x/uvx": b"other\n"}),
     "uvx does not match its digest in the binaries-also of uv-pin.txt"),
    (lambda c: _repin(c, "uv-pin.txt", "license-also", "LICENSE-APACHE"),
     "uv-pin.txt license-also is not a list of NAME=sha256"),
    (lambda c: (_fake_zip(c["archives"] / "ast-grep.zip", {"sg": b"x"}, link="ast-grep"),
                _repin(c, "ast-grep-pin.txt", "sha256", _sha((c["archives"] / "ast-grep.zip").read_bytes()))),
     "ast-grep.zip holds ast-grep more than once or not as a regular file"),
    (lambda c: (_fake_zip(c["archives"] / "ast-grep.zip", {"sg": b"x"}),
                _repin(c, "ast-grep-pin.txt", "sha256", _sha((c["archives"] / "ast-grep.zip").read_bytes()))),
     "ast-grep.zip has no member ast-grep"),
    (lambda c: _repin(c, "ast-grep-pin.txt", "format", "raw"), "ast-grep-pin.txt format is not one of tar, zip"),
])
def test_agent_tools_refuse_any_digest_mismatch_and_install_nothing(agent_archives, damage, message):
    damage(agent_archives)
    done = _install_tools(agent_archives)
    assert done.returncode == 1
    assert done.stderr == f"agent-tools: {message}; nothing was installed\n"
    assert not (agent_archives["out"] / "bin").exists() and not (agent_archives["out"] / "licenses").exists()


def test_the_image_recipe_installs_the_agent_tools_through_the_verifier():
    recipe = (REPO / "images/Containerfile.devkit").read_text()
    stage = recipe.split("FROM rpms AS agent-tools", 1)[1].split("\nFROM ", 1)[0]
    assert "install_agent_tools.py --pins /opt/devkit-build/agents" in stage
    assert "source=images/devkit/agents" in stage
    # Nothing fetched by a shell tool and nothing piped to a shell: Python verifies, then installs.
    assert not re.search(r"\b(curl|wget)\b|\|\s*(sh|bash)\b", stage)
    assert "COPY --from=agent-tools /out/bin/ /usr/local/bin/" in recipe
    assert "COPY --from=agent-tools /out/licenses/ /usr/share/licenses/" in recipe
    assert "COPY --chmod=0644 images/devkit/agents/opencode.json /etc/opencode/opencode.json" in recipe
    # That COPY also creates /etc/opencode as 0644, which the runtime uid cannot search, so OpenCode
    # would silently run without the managed config; the next line restores the directory mode first.
    after_config = recipe.split("/etc/opencode/opencode.json\n", 1)[1]
    assert re.match(r"(?:#[^\n]*\n)*RUN chmod 0755 /etc/opencode(?:\n| && )", after_config)
    # Setting 1 holds for any invocation in the image, not only through the wrapper.
    assert "OPENCODE_DISABLE_MODELS_FETCH=1" in re.search(r"(?m)^ENV OPENCODE_.*$", recipe)[0]
    # uv never fetches a Python in the image (the host-run search contract proves the control).
    assert re.search(r"(?m)^ENV UV_PYTHON_DOWNLOADS=never$", recipe)
    # PATH names only directories no runtime uid can write: none under /opt/app-root/src (group 0, writable).
    path = re.findall(r"(?m)^ENV PATH=(\S+)$", recipe)
    assert path == ["/opt/app-root/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"]


def test_hardened_opencode_config_carries_the_required_settings_and_no_secret():
    raw = (AGENTS / "opencode.json").read_text()
    config = json.loads(raw)
    assert config["autoupdate"] is False and config["share"] == "disabled"
    assert config["enabled_providers"] == ["site-litellm"] and "$schema" not in config
    provider = config["provider"]["site-litellm"]
    # Setting 3: header and chunk timeouts, 30 s each (a silently dropped LiteLLM path hung
    # > 300 s without). No total `timeout`: it cut a healthy 45 s stream on every attempt.
    assert {k: provider["options"][k] for k in ("headerTimeout", "chunkTimeout")} == {
        "headerTimeout": 30000, "chunkTimeout": 30000}
    assert "timeout" not in provider["options"]
    assert provider["options"]["baseURL"] == "{env:MFR_LLM_BASE_URL}"
    assert provider["options"]["apiKey"] == "{file:/run/secrets/mfr-dev-litellm}"
    assert config["model"] == "site-litellm/{env:MFR_LLM_MODEL}"
    assert list(provider["models"]) == ["{env:MFR_LLM_MODEL}"]
    # 4,096 and 8,192 were too small for OpenCode's own compaction summary; with the
    # roughly 18,000-token prompts it sends, 12,000 still fits the 32,000 context.
    assert provider["models"]["{env:MFR_LLM_MODEL}"]["limit"] == {"context": 262144, "output": 12000}
    # Setting 4: an explicit shell policy (v2 renamed bash to shell; both are set alike).
    shell = config["permission"]["shell"]
    assert config["permission"]["bash"] == shell
    rules = list(shell.items())
    assert rules[0] == ("*", "ask")  # last match wins: anything unlisted asks, and a headless run rejects it
    # Tests run only through the time-limited wrapper: bare pytest is denied, and test-running tasks
    # fall to "*": ask, which a headless worker cannot answer.
    assert shell["mfr-test *"] == "allow" and shell["mfr-test"] == "allow"
    tasks = {rule.removeprefix("sh scripts/tools/run-task.sh ") for rule, action in shell.items()
             if rule.startswith("sh scripts/tools/run-task.sh ") and action == "allow"}
    assert tasks == {"--list*", "qa:context*", "check-context*", "qa:lint*", "lint*", "qa:typecheck*", "typecheck*"}
    for denied in ("git push*", "curl*", "wget*", "ssh*", "oc *", "kubectl*", "podman*", "pip *",
                   "pytest*", "python3 -m pytest*", "python -m pytest*"):
        assert shell[denied] == "deny", denied
        assert all(action != "allow" for _, action in rules[rules.index((denied, "deny")) + 1:])
    assert config["permission"]["webfetch"] == "deny" and config["permission"]["websearch"] == "deny"
    assert not re.search(r"sk-[A-Za-z0-9]|Bearer|https?://(?!opencode)", raw)


def test_the_shell_profile_gives_every_single_rule_row_its_tabled_decision():
    """Setting 4. Rows decided by one rule, through a port of OpenCode's matcher;
    opencode_shell_permission_contracts.py issues every row on the pinned binary, which proves the port."""
    permission = json.loads((AGENTS / "opencode.json").read_text())["permission"]
    assert permission["bash"] == permission["shell"]
    wrong = {command: (expected, decide(permission["shell"], command))
             for command, expected, how in SHELL_TABLE if how == RULE
             and decide(permission["shell"], command) != expected}
    assert wrong == {}
    # Every denied git verb has its -C and -c form in the table, and the broker and advisor commands are allowed.
    for verb in GIT_DENIED:
        assert {(f"git -C . {verb} log", "deny"), (f"git -c a=b {verb} status", "deny")} <= {
            (c, e) for c, e, _ in SHELL_TABLE}
    assert permission["shell"]["mfr-gitlab *"] == permission["shell"]["mfr-notes *"] == "allow"


def test_every_shell_deny_follows_every_allow():
    """The last matching rule wins, so a deny placed before an allow it must beat would be dead."""
    rules = list(json.loads((AGENTS / "opencode.json").read_text())["permission"]["shell"].items())
    assert rules[0] == ("*", "ask")
    actions = [action for _, action in rules[1:]]
    assert set(actions) == {"allow", "deny"}
    first_deny = actions.index("deny")
    assert "allow" not in actions[first_deny:]
    assert len({rule for rule, _ in rules}) == len(rules)


def test_no_shell_allow_has_a_star_before_a_later_word():
    """A * spans words, so an allow such as `git -C * log*` matches a line that runs any git subcommand
    and ends in log; an allow's only * is its last character."""
    permission = json.loads((AGENTS / "opencode.json").read_text())["permission"]
    for tool in ("shell", "bash"):
        assert [rule for rule, action in permission[tool].items()
                if action == "allow" and "*" in rule[:-1]] == [], tool


def test_the_build_agent_restates_the_whole_profile():
    """Agent rules follow the global ones and a project or HOME config's agent.build block merges into them,
    so the managed config pins the agent workers run (mfr-opencode run --agent build) to the same profile."""
    config = json.loads((AGENTS / "opencode.json").read_text())
    assert list(config["agent"]["build"]) == ["permission"]
    build = config["agent"]["build"]["permission"]
    assert {action: rule for action, rule in build.items() if action in config["permission"]} == config["permission"]
    assert "default_agent" not in config


def test_the_build_agent_alone_withholds_the_tools_a_worker_turn_does_not_need():
    """The worker's tool catalogue (docs/agents-vm/kit-and-settings.md#worker-tools): a managed agent-level
    deny is the one rule no project, HOME or brief config outranks, and it leaves the controller agent's
    catalogue whole. OpenCode reads flags from the highest config that sets them, so the managed one does;
    opencode_policy_contracts.py proves each on the pinned binary."""
    config = json.loads((AGENTS / "opencode.json").read_text())
    build = config["agent"]["build"]["permission"]
    assert {action: rule for action, rule in build.items() if action not in config["permission"]} == {
        "execute": "deny", "question": "deny", "subagent": "deny", "task": "deny",
        "automation_*": "deny", "opencode_*": "deny"}
    assert config["experimental"] == {"all_flags": False}
    assert set(_agent_permission("controller")) == {"task", "external_directory", "shell", "bash"}
    assert "automations" not in config and "tools" not in config


def test_the_controller_profile_gives_every_row_its_tabled_decision():
    """The controller agent's map decides alone: it starts with "*" and follows the global rules."""
    permission = _agent_permission("controller")
    assert permission["bash"] == permission["shell"]
    assert next(iter(permission["shell"].items())) == ("*", "ask")
    wrong = {command: (expected, decide(permission["shell"], command))
             for command, expected in CONTROLLER_TABLE if decide(permission["shell"], command) != expected}
    assert wrong == {}
    # Every worker deny is restated after the controller's allows.
    workers = json.loads((AGENTS / "opencode.json").read_text())["permission"]["shell"]
    rules = list(permission["shell"].items())
    denies = [rule for rule, action in workers.items() if action == "deny"]
    assert all((rule, "deny") in rules for rule in denies)
    actions = [action for _, action in rules[1:]]
    assert "allow" not in actions[actions.index("deny"):] and len({rule for rule, _ in rules}) == len(rules)
    assert [rule for rule, action in rules if action == "allow" and "*" in rule[:-1]] == []
    assert permission["external_directory"] == {"*": "ask", "/work": "allow", "/work/*": "allow"}
    assert permission["task"] == "deny"
    # The controller's allows are exactly its own commands, the reads, lint and a tool lookup (ruff, command
    # -v); nothing wider. No test runner: a test imports worker-written code (a conftest.py) under its uid.
    assert [rule for rule, action in rules if action == "allow"] == [
        "mfr-agent-workers *", "mfr-notes *", "mfr-gitlab mr-draft *", "mfr-gitlab pipeline *",
        "mfr-gitlab job-log *", "mfr-gitlab failures *", "mfr-gitlab mr-list *", "mfr-gitlab mr-show *",
        "mfr-gitlab mr-notes *", "mfr-gitlab issue-show *", "cat *", "head *", "tail *", "sed -n *", "wc *", "ls",
        "ls *", "find *", "rg *", "grep *", "fd *", "pwd", "cd *", "echo *", "ruff *", "command -v *"]


def test_the_controller_tui_selects_the_controller_agent_and_workers_cannot():
    assert json.loads((AGENTS / "controller-opencode.json").read_text()) == {"default_agent": "controller"}
    recipe = (REPO / "images/Containerfile.devkit").read_text()
    assert ("COPY --chmod=0644 images/devkit/agents/controller-opencode.json /etc/opencode/controller/opencode.json"
            in recipe)
    assert json.loads((AGENTS / "opencode.json").read_text())["agent"]["controller"]["mode"] == "primary"


def test_the_controller_tui_needs_its_profile_file(tmp_path):
    controller = tmp_path / "controller"
    controller.mkdir()
    controller.chmod(0o555)
    if os.access(controller, os.W_OK):
        pytest.skip("running as root: a directory this user cannot write cannot be made")
    wrapper = tmp_path / "mfr-opencode"
    wrapper.write_text((REPO / "images/devkit/bin/mfr-opencode").read_text()
                       .replace("CONTROLLER=/etc/opencode/controller\n", f"CONTROLLER={controller}\n"))
    done = subprocess.run(["sh", str(wrapper), "--prompt", "go"], capture_output=True, text=True, check=False,
                          env={"PATH": os.environ["PATH"]}, stdin=subprocess.DEVNULL)
    assert (done.returncode, done.stdout) == (2, "")
    assert done.stderr == (f"mfr-opencode: {controller}/opencode.json is missing; it selects the controller's "
                           "permission profile (docs/agents-vm.md#controller-profile)\n")


@pytest.mark.parametrize("args", [("log", "--output=/tmp/x"), ("diff", "--ext-diff"), ("show", "--textconv"),
                                  ("diff", "--no-index", "/etc/passwd", "/dev/null"), ("log", "--show-signature"),
                                  ("diff", "-O/tmp/order"), ("log", "--output", "/tmp/x")])
def test_the_git_read_refuses_options_that_write_or_run(tmp_path, args, capsys):
    workers = _load_workers()
    code = workers.main(["git", "--repo", str(tmp_path / "repo"), "--into", str(tmp_path / "into"), *args])
    assert code != 0 and not (tmp_path / "into").exists()
    assert "git takes log, show or diff and no option that writes a file or runs a program" in capsys.readouterr().err


def test_the_git_read_runs_in_the_review_clone(tmp_path, capsys):
    repo = tmp_path / "repo"
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", str(repo)]
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / "a.txt").write_text("one\n")
    subprocess.run([*git, "add", "a.txt"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "first"], check=True)
    workers = _load_workers()
    into = tmp_path / "into"
    assert workers.main(["git", "--repo", str(repo), "--into", str(into), "log", "--format=%s", "worker/main"]) == 0
    assert capsys.readouterr().out == ""  # git wrote to the inherited stdout, not through the capture
    done = subprocess.run([sys.executable, str(REPO / "images/devkit/bin/mfr-agent-workers"), "git", "--repo",
                           str(repo), "--into", str(into), "show", "--format=%s", "--stat", "worker/main"],
                          capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL)
    assert done.returncode == 0 and done.stdout.startswith("first\n") and "a.txt" in done.stdout, done


def test_external_directories_ask_except_the_notes_mount():
    permission = json.loads((AGENTS / "opencode.json").read_text())["permission"]
    assert permission["external_directory"] == {
        "*": "ask", "/work/.mfr/notes": "allow", "/work/.mfr/notes/*": "allow"}


def test_no_project_opencode_config_is_tracked():
    """The managed file is the one source of truth: a tracked project opencode.json or .opencode/
    would reach every worker's checkout (the managed policies cover one a worker writes)."""
    listed = subprocess.run(["git", "-C", str(REPO), "ls-files", "-z"], capture_output=True, check=True,
                            stdin=subprocess.DEVNULL).stdout.decode().split("\0")
    found = [p for p in listed if re.search(r"(^|/)\.opencode/|(^|/)opencode\.jsonc?$", p)]
    assert found == ["images/devkit/agents/opencode.json"]


def test_managed_policies_load_only_kit_plugins_and_no_mcp_server():
    """Setting 6. The last matching statement wins and managed statements outrank every other
    config, so order is the contract; opencode_policy_contracts.py executes it on the pinned binary."""
    policies = json.loads((AGENTS / "opencode.json").read_text())["policies"]
    assert policies == [
        {"action": "plugin.use", "resource": "*", "effect": "deny"},
        {"action": "plugin.use", "resource": "/etc/opencode/plugins/*", "effect": "allow"},
        # The policy matches the raw target, so a path that leaves the kit directory is denied after the allow.
        {"action": "plugin.use", "resource": "*..*", "effect": "deny"},
        {"action": "mcp.use", "resource": "*", "effect": "deny"},
        {"action": "tool.use", "resource": "edit:*.opencode/*", "effect": "deny"},
        {"action": "tool.use", "resource": "edit:*opencode.json", "effect": "deny"},
        {"action": "tool.use", "resource": "edit:*opencode.jsonc", "effect": "deny"},
    ]
    # No other plugin or MCP allow can creep in, and tool.use only ever denies.
    assert [p["resource"] for p in policies if p["effect"] == "allow"] == ["/etc/opencode/plugins/*"]
    assert {p["effect"] for p in policies if p["action"] == "tool.use"} == {"deny"}


def test_the_managed_config_is_searchable_and_its_plugin_directory_root_owned():
    """COPY --chmod=0644 also made /etc/opencode 0644, so the runtime uid could not read the managed
    config and OpenCode ran without it; devkit_image_contracts.py checks the built image."""
    recipe = (REPO / "images/Containerfile.devkit").read_text()
    final = recipe.rsplit("\nFROM ", 1)[1]
    line = ("RUN chmod 0755 /etc/opencode && mkdir -m 0755 /etc/opencode/plugins /etc/opencode/controller "
            "/etc/opencode/instructions \\\n"
            "    && chown 0:0 /etc/opencode/plugins /etc/opencode/controller /etc/opencode/instructions")
    assert line in final
    # After the managed config's COPY, as root, before the runtime user; nothing later changes /etc/opencode.
    before, after = final.split(line, 1)
    assert "COPY --chmod=0644 images/devkit/agents/opencode.json /etc/opencode/opencode.json" in before
    assert re.findall(r"(?m)^USER (\S+)", before)[-1] == "root"
    assert "USER 1001" in after
    # Later lines may only add kit plugins, the controller's AGENTS.md and opencode.json, and the managed
    # instructions, as files of mode 0644; nothing changes the modes or the config.
    later = [ln for ln in after.splitlines() if "/etc/opencode" in ln and not ln.startswith("#")]
    notes = "COPY --chmod=0644 images/devkit/agents/controller-notes.md /etc/opencode/controller/AGENTS.md"
    profile = "COPY --chmod=0644 images/devkit/agents/controller-opencode.json /etc/opencode/controller/opencode.json"
    guidance = [f"COPY --chmod=0644 images/devkit/agents/instructions/{name} /etc/opencode/instructions/{name}"
                for name in ("search.md", "habits.md")]
    assert later[-4:] == [notes, profile, *guidance]
    later = later[:-4]
    assert all(re.fullmatch(r"COPY --chmod=0644 \S+ /etc/opencode/plugins/\S*", ln) for ln in later), later
    # Every kit plugin is copied in as a single file of its own name, never as a directory (whose COPY
    # --chmod would make /etc/opencode/plugins unsearchable).
    plugins = sorted(p.name for p in (AGENTS / "plugins").iterdir())
    assert plugins == ["mfr-follower.js"]
    assert later == [f"COPY --chmod=0644 images/devkit/agents/plugins/{name} /etc/opencode/plugins/{name}"
                     for name in plugins]


def _run_wrapper(tmp_path, *args, **env):
    fake = tmp_path / "opencode"
    fake.write_text('#!/bin/sh\nprintf "%s\\n" "fetch=$OPENCODE_DISABLE_MODELS_FETCH" "$@"\n')
    fake.chmod(0o755)
    full = {"PATH": os.environ["PATH"], "MFR_OPENCODE_BIN": str(fake), **env}
    return subprocess.run(["sh", str(REPO / "images/devkit/bin/mfr-opencode"), *args], capture_output=True,
                          text=True, env=full, check=False, stdin=subprocess.DEVNULL)


def test_wrapper_runs_every_worker_standalone_with_the_catalogue_fetch_off(tmp_path):
    # Setting 2 (--standalone) and setting 1 (the env switch), even against the caller's env.
    done = _run_wrapper(tmp_path, "run", "Write RESULT.txt", OPENCODE_DISABLE_MODELS_FETCH="0")
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines() == ["fetch=1", "run", "--standalone", "--agent", "build", "Write RESULT.txt"]


def test_wrapper_deletes_one_session_offline_in_a_private_server_and_nothing_else(tmp_path):
    done = _run_wrapper(tmp_path, "session", "delete", "ses_ab12", OPENCODE_DISABLE_MODELS_FETCH="0")
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines() == ["fetch=1", "session", "delete", "ses_ab12", "--standalone"]
    for args in (("session", "list"), ("session", "delete", "x"), ("session", "delete", "ses_a;b"),
                 ("session", "delete", "ses_a", "ses_b"), ("session", "export", "ses_a")):
        refused = _run_wrapper(tmp_path, *args)
        assert refused.returncode == 2 and refused.stdout == "", args


TUI_ONLY = ("mfr-opencode: the controller TUI takes only --continue, --session and --prompt; it starts in "
            "/etc/opencode/controller (docs/agents-vm.md#controller-plugins)\n")


@pytest.mark.parametrize("args", [("/work/repo",), (".",), ("--server", "http://127.0.0.1:4096"),
                                  ("--server=http://127.0.0.1:4096",), ("--session",), ("-c", "--prompt"),
                                  ("--session", "s1", "/work/repo"), ("mini",), ("plugin", "list"), ("--", "/work")])
def test_the_controller_tui_refuses_a_directory_a_server_and_other_arguments(tmp_path, args):
    # A directory argument moves the TUI into a worker-writable tree before it looks for plugins, and
    # --server hands it another server's plugin list (docs/agents-vm.md#controller-plugins).
    done = _run_wrapper(tmp_path, *args)
    assert (done.returncode, done.stdout, done.stderr) == (2, "", TUI_ONLY)


# Variables that name native code, assets or startup code the TUI, its runtime or its shell would load.
CONTROLLER_DROPPED = {"OTUI_ASSET_ROOT": "/work/otui", "OPENTUI_LIBC": "/work/e.so", "OPENTUI_LIB_PATH": "/work/l",
                      "BUN_OPTIONS": "--preload /work/p.js", "BUN_FFI_IMPORT": "/work/f", "FFF_BINARY_PATH": "/work/e",
                      "NODE_OPTIONS": "--require /work/p.js", "LD_PRELOAD": "/work/e.so", "BASH_ENV": "/work/rc",
                      "ENV": "/work/rc", "ZDOTDIR": "/work/z", "CLAUDE_CONFIG_DIR": "/work/c"}


def test_the_controller_tui_starts_in_its_root_owned_directory_without_the_callers_opencode_settings(tmp_path):
    # Only the kit's binary runs: a caller's MFR_OPENCODE_BIN names one the TUI never execs.
    fake, other = tmp_path / "opencode", tmp_path / "other"
    fake.write_text('#!/bin/sh\npwd\nenv | grep -E "^(OPENCODE_|SHELL=)" | sort\n'
                    'env | grep -E "^(OTUI|OPENTUI|BUN|FFF|NODE|LD|BASH_ENV|ENV|ZDOTDIR|CLAUDE|MFR_OPENCODE)" | sort\n'
                    'printf "%s\\n" "$@"\n')
    other.write_text("#!/bin/sh\necho other\n")
    for path in (fake, other):
        path.chmod(0o755)
    controller = tmp_path / "controller"
    controller.mkdir()
    (controller / "opencode.json").write_text('{"default_agent": "controller"}\n')
    controller.chmod(0o555)  # not writable by this user: the stand-in for the root-owned directory
    if os.access(controller, os.W_OK):
        pytest.skip("running as root: a directory this user cannot write cannot be made")
    wrapper = tmp_path / "mfr-opencode"
    text = (REPO / "images/devkit/bin/mfr-opencode").read_text()
    assert text.count("KIT_OPENCODE=/usr/local/bin/opencode\n") == 1 and text.count("CONTROLLER=/etc/opencode/controller\n") == 1
    wrapper.write_text(text.replace("KIT_OPENCODE=/usr/local/bin/opencode\n", f"KIT_OPENCODE={fake}\n")
                       .replace("CONTROLLER=/etc/opencode/controller\n", f"CONTROLLER={controller}\n"))
    env = {"PATH": os.environ["PATH"], "MFR_OPENCODE_BIN": str(other), "OPENCODE_CONFIG_DIR": "/work/cfg",
           "OPENCODE_CLI_CONFIG_CONTENT": "{}", "OPENCODE_CONFIG": "/work/x.json", "OPENCODE_NODE_PTY_PATH": "/x",
           "OPENCODE_DISABLE_MODELS_FETCH": "0", "OPENCODE_DISABLE_PROJECT_CONFIG": "0", "SHELL": "/work/evilsh",
           "XDG_CONFIG_HOME": "/work/xdg", **CONTROLLER_DROPPED}
    done = subprocess.run(["sh", str(wrapper), "-c", "--session", "s 1", "--prompt=go", "--print-logs"],
                          capture_output=True, text=True, env=env, check=False, stdin=subprocess.DEVNULL)
    assert done.returncode == 0, done.stderr
    shell = "/bin/bash" if os.access("/bin/bash", os.X_OK) else "/bin/sh"
    assert done.stdout.splitlines() == [
        str(controller), f"OPENCODE_CONFIG_DIR={controller}", "OPENCODE_DISABLE_AUTOUPDATE=1",
        "OPENCODE_DISABLE_CLAUDE_CODE=1", "OPENCODE_DISABLE_LSP_DOWNLOAD=1", "OPENCODE_DISABLE_MODELS_FETCH=1",
        "OPENCODE_DISABLE_PROJECT_CONFIG=1", f"SHELL={shell}",
        "--standalone", "-c", "--session", "s 1", "--prompt=go", "--print-logs"]


def test_the_controller_tui_needs_its_root_owned_directory(tmp_path):
    controller = Path("/etc/opencode/controller")
    if controller.is_dir() and not os.access(controller, os.W_OK):
        pytest.skip("in the kit image: the directory is there and root-owned")
    done = _run_wrapper(tmp_path, "--prompt", "go")
    assert (done.returncode, done.stdout) == (2, "")
    assert done.stderr == ("mfr-opencode: /etc/opencode/controller is missing or writable; the controller "
                           "TUI starts only in that root-owned directory (docs/agents-vm.md#controller-plugins)\n")


def test_only_run_honours_mfr_opencode_bin(tmp_path):
    # Workers run the binary MFR_OPENCODE_BIN names (the sandbox proofs need it); the TUI, --version and
    # --help run the kit's.
    assert _run_wrapper(tmp_path, "run", "x").stdout.splitlines() == ["fetch=1", "run", "--standalone", "--agent", "build", "x"]
    for args in (("--version",), ("-h",)):
        done = _run_wrapper(tmp_path, *args)
        assert "fetch=1" not in done.stdout, done.stdout


@pytest.mark.parametrize("args", [("run", "--auto", "x"), ("--yolo",), ("run", "--dangerously-skip-permissions"),
                                  ("serve",), ("service", "start"), ("upgrade",), ("run", "--agent", "controller", "x"),
                                  ("run", "--mfr-worker", "w-1", "--agent=controller", "x")])
def test_wrapper_refuses_permission_skips_and_the_shared_service(tmp_path, args):
    done = _run_wrapper(tmp_path, *args)
    assert done.returncode == 2 and done.stdout == ""
    assert done.stderr.startswith("mfr-opencode: ")


@pytest.mark.parametrize(("args", "env"), [
    (("run", "--mfr-config", "/b/w-one.json", "--mfr-worker", "w-one", "Start now"),
     ["config=/b/w-one.json", "worker=w-one", "run", "--standalone", "--agent", "build", "Start now"]),
    (("run", "--mfr-worker", "w-one", "Start now"), ["config=", "worker=w-one", "run", "--standalone", "--agent", "build", "Start now"]),
    # A path with spaces and a task with a tab arrive exactly as given.
    (("run", "--mfr-config", "/b r/w one.json", "--mfr-worker", "w-one", "a  b\tc"),
     ["config=/b r/w one.json", "worker=w-one", "run", "--standalone", "--agent", "build", "a  b\tc"]),
])
def test_wrapper_exports_the_worker_config_and_name_it_takes_as_flags(tmp_path, args, env):
    # hc run passes no environment, so the launch line carries both as flags of the wrapper itself.
    fake = tmp_path / "opencode"
    fake.write_text('#!/bin/sh\nprintf "%s\\n" "config=$OPENCODE_CONFIG" "worker=$MFR_WORKER" "$@"\n')
    fake.chmod(0o755)
    done = subprocess.run(["sh", str(REPO / "images/devkit/bin/mfr-opencode"), *args], capture_output=True,
                          text=True, env={"PATH": os.environ["PATH"], "MFR_OPENCODE_BIN": str(fake)}, check=False,
                          stdin=subprocess.DEVNULL)
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines() == env


@pytest.mark.parametrize(("args", "message"), [
    (("run", "--mfr-worker", "W_1", "x"), "--mfr-worker needs a worker name of a-z, 0-9 and -"),
    (("run", "--mfr-worker", "../w", "x"), "--mfr-worker needs a worker name of a-z, 0-9 and -"),
    (("run", "--mfr-worker", "-w", "x"), "--mfr-worker needs a worker name of a-z, 0-9 and -"),
    (("run", "--mfr-worker", "w" * 66, "x"), "--mfr-worker needs a worker name of a-z, 0-9 and -"),
    (("run", "--mfr-worker"), "--mfr-worker needs a worker name of a-z, 0-9 and -"),
    (("run", "--mfr-config", "brief.json", "x"), "--mfr-config needs an absolute path to a config file"),
    (("run", "--mfr-config"), "--mfr-config needs an absolute path to a config file"),
])
def test_wrapper_refuses_a_worker_name_that_is_not_a_ledger_file_name(tmp_path, args, message):
    done = _run_wrapper(tmp_path, *args)
    assert (done.returncode, done.stdout, done.stderr) == (2, "", f"mfr-opencode: {message}\n")
DECISIONS_HEAD = "STANDING DECISIONS sha256:{} (newest last; a decision newer than your brief wins over it)\n"


def _tool(phase: str, index: int) -> dict:
    return {"hook": f"tool.execute.{phase}", "payload": PAYLOADS[phase][index]}


def _event(name: str) -> dict:
    return {"event": PAYLOADS["events"][name]}


def _before_cleanup(records: list[dict]) -> list[dict]:
    """The records before the end the plugin's cleanup writes for a run that reported no outcome."""
    assert records and records[-1]["k"] == "end" and records[-1]["outcome"] == "failed"
    return records[:-1]


def test_follower_ledger_holds_start_tool_step_and_end_records_from_recorded_payloads(follower):
    repo = follower["repo"]
    steps = [_event("started"), _context()]
    for i in range(len(PAYLOADS["before"])):
        steps.append(_tool("before", i))
        if PAYLOADS["before"][i]["tool"] == "write":  # the tool's own effect, between its two hooks
            steps.append({"write": {"path": str(repo / "src/new.txt"), "content": "x"}})
            (repo / "src").mkdir()
        if PAYLOADS["before"][i]["tool"] == "edit":
            steps.append({"write": {"path": str(repo / "a.txt"), "content": "bye\n"}})
        steps.append(_tool("after", i))
    steps += [_event("step"), _event("succeeded")]
    out, records, _ = follower["run"](steps)
    assert out["setup"] == "ok" and out["cleanup"] == "ok"
    assert all(r == {**r, "returned": "undefined", "threw": False} for r in out["results"])
    head = _git(repo, "rev-parse", "HEAD").strip()
    assert [r["n"] for r in records] == list(range(len(records)))
    assert all({r["v"], r["w"], r["s"]} == {1, "w-one", "ses_follower"} and isinstance(r["t"], int) for r in records)
    strip = [{k: v for k, v in r.items() if k not in ("v", "t", "w", "s", "n", "ms")} for r in records]
    assert strip[0] == {"k": "start", "cwd": str(repo), "branch": "agents/w-one", "head": head,
                        "brief_sha256": _sha((follower["briefs"] / "w-one.md").read_bytes()),
                        "decisions_sha256": _sha(b"- 2026-12-01 first\n"), "opencode": "2.4.4", "plugin": "3"}
    tool = lambda phase, call, name, **f: {"k": "tool", "phase": phase, "call": call, "tool": name, **f}
    done = {"status": "completed"}
    assert strip[1:] == [
        tool("before", "call_1", "shell", cmd="git status --short"),
        tool("after", "call_1", "shell", **done, cmd="git status --short", exit=0, out_bytes=9),
        tool("before", "call_3", "write", op="write", path="src/new.txt", existed=False),
        tool("after", "call_3", "write", **done, op="write", path="src/new.txt", bytes=1),
        tool("before", "call_4", "edit", op="edit", path="a.txt", existed=True),
        tool("after", "call_4", "edit", **done, op="edit", path="a.txt", bytes=4),
        tool("before", "call_5", "read", path="a.txt"),
        tool("after", "call_5", "read", **done, path="a.txt"),
        tool("before", "call_6", "grep", pattern_len=3),
        tool("after", "call_6", "grep", **done, pattern_len=3),
        tool("before", "call_7", "shell", cmd="ls nonexist"),
        tool("after", "call_7", "shell", **done, cmd="ls nonexist", exit=2,
             out_bytes=len("ls: cannot access 'nonexist': No such file or directory\n")),
        tool("before", "call_8", "shell", cmd="curl http://x"),
        tool("after", "call_8", "shell", status="error", cmd="curl http://x", exit=None, out_bytes=None),
        {"k": "step", "tokens_in": 100, "tokens_out": 10, "retry": 0},
        {"k": "end", "outcome": "succeeded", "head": head, "commits_ahead": None, "dirty_files": None, "retry": 0,
         "retry_total": 0, "refusals": 0},
    ]
    assert all(isinstance(r["ms"], int) for r in records if r.get("phase") == "after")


def _refusal(call: str, tool: str | None, kind: str, permission: str | None, subject: str | None,
             pattern: str | None = None) -> dict:
    record = {"k": "refusal", "call": call, "tool": tool, "kind": kind, "permission": permission,
              "pattern": pattern, "subject": subject}
    return {**record, "untrusted": True} if subject is not None else record


# The recorded run's refusals: an allowed command and invalid arguments add none.
RECORDED_REFUSALS = [
    _refusal("call_3", "shell", "deny", "shell", "git push origin main", pattern="git push*"),
    _refusal("call_4", "shell", "ask-rejected", "shell", "make build"),
    _refusal("call_5", "read", "external-directory", "external_directory", "/etc/*"),
    _refusal("call_6", "write", "policy", "edit", ".opencode/x"),
    _refusal("call_8", "webfetch", "unavailable", None, None),
    _refusal("call_11", "write", "external-directory", "external_directory", "/work/home/*"),
]


def _refusals(records: list[dict]) -> list[dict]:
    return [{k: v for k, v in r.items() if k not in ("v", "t", "w", "s", "n")} for r in records if r["k"] == "refusal"]


def test_follower_records_each_refused_call_once_with_its_kind_from_a_recorded_headless_run(follower):
    out, records, ledger = follower["run"]([_context(), *REFUSAL_STEPS])
    assert all(r == {**r, "returned": "undefined", "threw": False} for r in out["results"])
    assert _refusals(records) == RECORDED_REFUSALS
    assert all(r["s"] == "ses_follower" for r in records if r["k"] == "refusal")
    # Each refusal follows its call's after record (or, for a tool that never ran, its before record).
    order = [(r["k"], r.get("call")) for r in records if r["k"] in ("tool", "refusal")]
    assert order.index(("refusal", "call_3")) == order.index(("tool", "call_3")) + 2
    assert records[-1]["k"] == "end" and records[-1]["refusals"] == len(RECORDED_REFUSALS)
    raw = ledger.read_text()
    for absent in ('"rules"', "hostname", "non-interactive", "Blocked by", "example.invalid"):
        assert absent not in raw, absent


def _moved(steps: list[dict], match, after) -> list[dict]:
    """steps with the first step matching `match` moved to just after the first step matching `after`."""
    out = list(steps)
    step = out.pop(next(i for i, s in enumerate(out) if match(s)))
    out.insert(next(i for i, s in enumerate(out) if after(s)) + 1, step)
    return out


def _is(kind: str, call: str):
    def match(step: dict) -> bool:
        if "hook" in step:
            return step["hook"] == kind and step["payload"]["id"] == call
        data = step["event"]["data"]
        return step["event"]["type"] == kind and call in (data.get("id"), (data.get("source") or {}).get("id"))
    return match


def test_follower_records_a_refusal_once_whatever_order_its_events_arrive_in(follower):
    # permission.asked delivered after the after hook (events lag hooks), and a failed event delivered twice.
    late = _moved(REFUSAL_STEPS, _is("permission.asked", "call_5"), _is("tool.execute.after", "call_5"))
    again = [s for s in REFUSAL_STEPS if _is("session.tool.failed", "call_3")(s)]
    late = _moved(late + again, _is("session.tool.failed", "call_3"), _is("session.tool.failed", "call_4"))
    _, records, ledger = follower["run"]([_context(), *late])
    assert _refusals(records) == [RECORDED_REFUSALS[1], RECORDED_REFUSALS[0], *RECORDED_REFUSALS[2:]]
    ledger.unlink()
    # No session.tool.failed events at all (the stream stopped): the end writes the permission refusals
    # once, before itself; a disabled tool is known only from its failed event.
    quiet = [s for s in REFUSAL_STEPS if not ("event" in s and s["event"]["type"] == "session.tool.failed")]
    _, records, _ = follower["run"]([_context(), *quiet])
    assert _refusals(records) == [r for r in RECORDED_REFUSALS if r["kind"] != "unavailable"]
    assert records[-1]["k"] == "end" and records[-1]["refusals"] == len(RECORDED_REFUSALS) - 1
    assert [r["k"] for r in records[-6:]] == ["refusal"] * 5 + ["end"]


def test_follower_refusal_subject_is_cut_at_300_characters_and_never_holds_contents(follower):
    long = "git push " + "x" * 400
    steps = []
    for step in REFUSAL_STEPS:
        step = json.loads(json.dumps(step))
        if "hook" in step and step["payload"]["id"] == "call_3":
            step["payload"]["input"]["command"] = long
            if step["hook"] == "tool.execute.after":
                step["payload"]["error"]["error"]["resources"] = [long]
        if "hook" in step and step["payload"]["id"] == "call_6":
            step["payload"]["input"]["content"] = "CONTENT-MARKER"
        if "hook" in step and step["payload"]["id"] == "call_5":
            step["payload"]["input"]["path"] = "/run/secrets/mfr-dev-litellm"
        steps.append(step)
    _, records, ledger = follower["run"]([_context(), *steps])
    by_call = {r["call"]: r for r in records if r["k"] == "refusal"}
    assert by_call["call_3"]["subject"] == long[:300] and by_call["call_3"]["cut"] is True
    assert by_call["call_3"]["pattern"] == "git push*"
    raw = ledger.read_text()
    assert "CONTENT-MARKER" not in raw and "mfr-dev-litellm" not in raw


def test_follower_refusals_lose_records_not_the_run_when_the_ledger_is_unwritable(follower):
    out, records, _ = follower["run"]([_context(), *REFUSAL_STEPS], fs="throw")
    assert (out["setup"], out["cleanup"]) == ("ok", "ok")
    assert all((r["returned"], r["threw"]) == ("undefined", False) for r in out["results"]) and records == []


def test_follower_records_a_reused_call_id_once_per_call(follower):
    # A provider may reuse a tool call id across steps: each refused call still gets its record.
    call_3 = [s for s in REFUSAL_STEPS if "hook" in s and s["payload"]["id"] == "call_3"
              or "event" in s and s["event"]["data"].get("id") == "call_3"]
    _, records, _ = follower["run"]([_context(), *call_3, *call_3, PAYLOADS["refusals"]["steps"][-1]])
    assert _refusals(records) == [RECORDED_REFUSALS[0]] * 2 and records[-1]["refusals"] == 2


@pytest.mark.parametrize(("rules", "resources", "pattern"), [
    ([{"action": "shell", "resource": "git push*", "effect": "deny"}], ["git push"], "git push*"),
    # Last match wins: a later allow overrides an earlier deny.
    ([{"action": "shell", "resource": "rm *", "effect": "deny"},
      {"action": "shell", "resource": "rm *", "effect": "allow"}], ["rm x"], None),
    # A trailing " *" also matches the bare command; ? is one character.
    ([{"action": "shell", "resource": "gh *", "effect": "deny"}], ["gh"], "gh *"),
    ([{"action": "*", "resource": "c?rl*", "effect": "deny"}], ["curl x"], "c?rl*"),
    # Compound commands: the first resource a deny matched.
    ([{"action": "shell", "resource": "*", "effect": "allow"},
      {"action": "shell", "resource": "git push*", "effect": "deny"}], ["echo a", "git push origin main"],
     "git push*"),
    ([{"action": "shell", "resource": "a.b(c)", "effect": "deny"}], ["aXb(c)"], None),
], ids=["deny", "last-match", "bare-command", "any-action", "compound", "literal-regex-characters"])
def test_follower_names_the_deny_rule_as_opencode_matches_it(follower, rules, resources, pattern):
    steps = [{"hook": "tool.execute.before", "payload": {"tool": "shell", "sessionID": "ses_follower", "id": "c1",
                                                          "input": {"command": " && ".join(resources)}}},
             {"hook": "tool.execute.after", "payload": {
                 "tool": "shell", "sessionID": "ses_follower", "id": "c1", "input": {"command": " && ".join(resources)},
                 "status": "error", "error": {"_tag": "Tool.Error", "error": {
                     "_tag": "Permission.BlockedError", "rules": rules, "permission": "shell", "resources": resources}}}},
             {"event": {"type": "session.tool.failed", "data": {
                 "sessionID": "ses_follower", "id": "c1", "error": {"type": "permission.rejected"}}}}]
    _, records, _ = follower["run"](steps)
    assert [(r["kind"], r["pattern"]) for r in records if r["k"] == "refusal"] == [("deny", pattern)]


def test_follower_never_records_contents_output_prompts_env_values_or_outside_paths(follower):
    secret = "/run/secrets/mfr-dev-litellm"
    steps = [
        _context(messages=[{"role": "user", "content": "PROMPT-MARKER"}]),
        {"hook": "tool.execute.before", "payload": {"tool": "write", "sessionID": "ses_follower", "id": "c1",
                                                     "input": {"path": "w.txt", "content": "CONTENT-MARKER"}}},
        {"hook": "tool.execute.before", "payload": {"tool": "read", "sessionID": "ses_follower", "id": "c2",
                                                     "input": {"path": secret}}},
        {"hook": "tool.execute.after", "payload": {
            "tool": "read", "sessionID": "ses_follower", "id": "c2", "input": {"path": secret}, "status": "completed",
            "result": {"output": {"type": "text", "content": "KEY-MARKER"}}}},
        {"hook": "tool.execute.before", "payload": {"tool": "grep", "sessionID": "ses_follower", "id": "c3",
                                                     "input": {"pattern": "PATTERN-MARKER", "path": "../../.."}}},
        {"hook": "tool.execute.after", "payload": {
            "tool": "shell", "sessionID": "ses_follower", "id": "c4", "input": {"command": "x" * 600},
            "status": "completed", "result": {"output": {"exitCode": 0, "output": "OUTPUT-MARKER"}}}},
    ]
    _, records, ledger = follower["run"](steps, env={"MFR_LLM_MODEL": "ENV-MARKER"})
    raw = ledger.read_text()
    for marker in ("PROMPT-MARKER", "CONTENT-MARKER", "KEY-MARKER", "PATTERN-MARKER", "OUTPUT-MARKER",
                   "ENV-MARKER", "/run/secrets", str(follower["tmp"] / "standing")):
        assert marker not in raw, marker
    by_call = {r.get("call"): r for r in records if r["k"] == "tool"}
    assert by_call["c2"]["path"] is None and by_call["c3"]["path"] is None and by_call["c3"]["pattern_len"] == 14
    assert by_call["c4"]["cmd"] == "x" * 512 and by_call["c4"]["cut"] is True and by_call["c4"]["out_bytes"] == 13


def test_follower_caps_a_line_at_4_kib_and_the_ledger_at_16_mib_then_stops(follower):
    long_path = "d/" * 2100 + "f.txt"
    _, records, ledger = follower["run"]([
        {"hook": "tool.execute.before", "payload": {"tool": "read", "sessionID": "ses_follower", "id": "c1",
                                                     "input": {"path": long_path}}}])
    assert [r["k"] for r in _before_cleanup(records)] == ["start", "error"] and records[1]["where"] == "line-cap"
    assert all(len(line.encode()) <= 4096 for line in ledger.read_text().splitlines())
    # A ledger 40 bytes short of the cap: one cap record, then nothing more.
    with ledger.open("r+b") as handle:
        handle.truncate(16 * 1024 * 1024 - 40)
    follower["run"]([_tool("before", 0), _tool("after", 0), _event("succeeded")])
    tail = ledger.read_bytes()[16 * 1024 * 1024 - 40:].decode().splitlines()
    assert len(tail) == 1 and json.loads(tail[0])["k"] == "cap"


def test_follower_injects_the_decisions_with_their_hash_and_a_rewrite_reaches_the_next_request(follower):
    decisions = follower["decisions"]
    second = "- 2026-12-01 first\n- 2026-12-04 second\n"
    out, records, _ = follower["run"]([_context(), {"write": {"path": str(decisions), "content": second}},
                                       _context(), _context()])
    first = "- 2026-12-01 first\n"
    assert [r["system"] for r in out["results"]] == [
        [{"type": "text", "text": DECISIONS_HEAD.format(_sha(first.encode())[:12]) + first}],
        [{"type": "text", "text": DECISIONS_HEAD.format(_sha(second.encode())[:12]) + second}],
        [{"type": "text", "text": DECISIONS_HEAD.format(_sha(second.encode())[:12]) + second}],
    ]
    # One decisions record per change of hash, none for an unchanged file.
    assert [(r["k"], r.get("decisions_sha256", r.get("sha256"))) for r in _before_cleanup(records)] == [
        ("start", _sha(first.encode())), ("decisions", _sha(second.encode()))]


@pytest.mark.parametrize(("content", "fs", "where"), [
    (b"- 2026-12-01 x\n" + b"y" * 8192, "real", "decisions-oversize"),
    (b"- 2026-12-01 \xff\xfe\n", "real", "decisions-encoding"),
    (None, "real", "decisions-unreadable"),  # a directory where the file should be
    (b"- 2026-12-01 replaced on the host\n", "unlinked", "decisions-replaced"),
], ids=["oversize", "not-utf8", "directory", "replaced-on-host"])
def test_follower_injects_the_fixed_unavailable_line_and_one_error_record_never_stale_text(
        follower, content, fs, where):
    decisions = follower["decisions"]
    if content is None:
        decisions.unlink()
        decisions.mkdir()
    else:
        decisions.write_bytes(content)
    out, records, _ = follower["run"]([_context(), _context()], fs=fs)
    records = _before_cleanup(records)
    assert [r["system"] for r in out["results"]] == [[{"type": "text", "text": "STANDING DECISIONS unavailable"}]] * 2
    assert [(r["k"], r.get("where")) for r in records] == [("start", None), ("error", where)]
    assert records[0]["decisions_sha256"] is None
    assert set(records[1]) == {"v", "t", "w", "s", "n", "k", "where"}  # a fixed code, never a message


def test_follower_takes_a_file_of_exactly_8_kib_and_adds_nothing_without_a_file(follower):
    decisions = follower["decisions"]
    decisions.write_bytes(b"- 2026-12-01 " + b"z" * (8192 - 14) + b"\n")
    out, _, _ = follower["run"]([_context()])
    assert out["results"][0]["system"][0]["text"].endswith("z\n")
    decisions.unlink()  # mfr-agent-workers' "absent": the dev pod has no file
    out, records, _ = follower["run"]([_context()])
    assert out["results"][0]["system"] == [] and "error" not in {r["k"] for r in records}
    out, _, _ = follower["run"]([_context()], env={"MFR_DECISIONS_FILE": ""})
    assert out["results"][0]["system"] == []


def test_a_throwing_fs_never_escapes_a_hook_or_setup(follower):
    steps = [_event("started"), _context(), *[_tool(p, i) for i in range(3) for p in ("before", "after")],
             _event("step"), _event("failed")]
    out, records, _ = follower["run"](steps, fs="throw")
    assert (out["setup"], out["cleanup"]) == ("ok", "ok")
    assert [(r["returned"], r["threw"]) for r in out["results"]] == [("undefined", False)] * 7
    assert out["results"][0]["system"] == [{"type": "text", "text": "STANDING DECISIONS unavailable"}]
    assert records == []


def test_a_read_only_ledger_directory_loses_records_not_the_run(follower):
    ledger_dir = follower["work"] / ".mfr/ledger"
    ledger_dir.mkdir(parents=True)
    ledger_dir.chmod(0o555)
    try:
        out, records, _ = follower["run"]([_event("started"), _context(), _tool("before", 0), _tool("after", 0),
                                           _event("succeeded")])
    finally:
        ledger_dir.chmod(0o755)
    assert [(r["returned"], r["threw"]) for r in out["results"]] == [("undefined", False)] * 3
    assert records == [] and out["results"][0]["system"]  # the decisions still reach the prompt


@pytest.mark.parametrize(("env", "ledger", "errors"), [
    ({"MFR_WORKER": ""}, "ctl-4242", []),  # the controller TUI: no --mfr-worker
    ({"MFR_WORKER": "../w"}, "ctl-4242", ["worker-name"]),
])
def test_without_a_valid_worker_name_the_ledger_is_named_after_the_process(follower, env, ledger, errors):
    _, records, path = follower["run"]([_context()], env=env, ledger_name=ledger)
    assert path.name == f"{ledger}.jsonl" and records[0]["w"] == ledger
    assert [r["where"] for r in records if r["k"] == "error"] == errors


def test_failed_interrupted_and_unreported_runs_end_failed_with_their_retries(follower):
    _, records, _ = follower["run"]([_event("started"), _event("retry"), _event("retry"), _event("failed")])
    assert [(r["k"], r.get("outcome"), r.get("retry"), r.get("retry_total")) for r in records] == [
        ("start", None, None, None), ("end", "failed", 2, 2)]
    _, records, _ = follower["run"]([_event("started"), _event("interrupted")])
    assert records[-1]["outcome"] == "failed"
    # Killed before any terminal event: cleanup still writes the end.
    _, records, _ = follower["run"]([_event("started"), _tool("before", 0)])
    assert records[-1]["k"] == "end" and records[-1]["outcome"] == "failed"


def test_the_end_record_counts_every_retry_of_its_execution_while_each_step_counts_its_own(follower):
    """A step's retry is the provider retries before that step, and resets; the end's retry_total is every
    retry the execution met, and a new execution of the session starts it again at 0."""
    first = [_event("started"), _event("retry"), _event("retry"), _event("step"), _event("retry"), _event("step"),
             _event("retry"), _event("succeeded")]
    second = [_event("started"), _event("retry"), _event("succeeded")]
    _, records, _ = follower["run"]([*first, *second])
    assert [(r["k"], r.get("retry"), r.get("retry_total")) for r in records] == [
        ("start", None, None), ("step", 2, None), ("step", 1, None), ("end", 1, 4), ("end", 1, 1)]


def _run_mfr_test(tmp_path, body, *args, **env):
    fake = tmp_path / "fake-python"  # stands in for `python3`; receives "-m pytest <args>"
    fake.write_text("#!/bin/sh\n" + body)
    fake.chmod(0o755)
    full = {"PATH": os.environ["PATH"], "MFR_TEST_PYTHON": str(fake), **env}
    return subprocess.run([sys.executable, str(REPO / "images/devkit/bin/mfr-test"), *args], capture_output=True,
                          text=True, env=full, check=False, stdin=subprocess.DEVNULL, timeout=60)


def test_mfr_test_passes_pytest_arguments_and_its_exit_code_through(tmp_path):
    done = _run_mfr_test(tmp_path, 'printf "%s\\n" "$@"; exit 5\n', "tests/test_x.py", "-q", "-k", "a b")
    assert done.returncode == 5 and done.stderr == ""
    assert done.stdout.splitlines() == ["-m", "pytest", "tests/test_x.py", "-q", "-k", "a b"]


def test_mfr_test_stops_a_run_that_never_returns_and_its_children(tmp_path):
    marker = tmp_path / "child.pid"
    # The "test" starts a child and both sleep far past the limit, like a test awaiting forever.
    body = f'sleep 300 &\necho $! > {marker}\nsleep 300\n'
    done = _run_mfr_test(tmp_path, body, "tests/test_hang.py", MFR_TEST_LIMIT_S="1")
    assert done.returncode == 124
    assert done.stderr == "mfr-test: stopped at the 1 s limit; a test did not return\n"
    child = int(marker.read_text())
    # The whole process group is ended, not only the runner.
    assert _gone(child), "the hung test's child process survived the limit"


@pytest.mark.parametrize("value", ["0", "3601", "ten", "-5", ""])
def test_mfr_test_refuses_a_limit_outside_its_range_before_running_anything(tmp_path, value):
    ran = tmp_path / "ran"
    done = _run_mfr_test(tmp_path, f": > {ran}\n", MFR_TEST_LIMIT_S=value)
    assert done.returncode == 2 and not ran.exists()
    assert done.stderr == "mfr-test: MFR_TEST_LIMIT_S must be a whole number of seconds from 1 to 3600\n"


@pytest.mark.parametrize("flag", [["--limit", "1"], ["--limit=1"]])
def test_mfr_test_limit_flag_sets_the_limit_ahead_of_the_environment(tmp_path, flag):
    # The flag is how a headless worker sets the limit: an environment prefix is not allowed to it.
    done = _run_mfr_test(tmp_path, 'printf "%s\\n" "$@"\nsleep 300\n', *flag, "tests/test_x.py", "-q",
                         MFR_TEST_LIMIT_S="3600")
    assert done.returncode == 124
    assert done.stdout.splitlines() == ["-m", "pytest", "tests/test_x.py", "-q"]
    assert done.stderr == "mfr-test: stopped at the 1 s limit; a test did not return\n"


def test_mfr_test_accepts_limit_in_any_position_before_double_dash_separator(tmp_path):
    done = _run_mfr_test(tmp_path, 'printf "%s\\n" "$@"\n', "tests/test_x.py", "-q", "--limit", "5")
    assert (done.returncode, done.stderr) == (0, "")
    assert done.stdout.splitlines() == ["-m", "pytest", "tests/test_x.py", "-q"]
    done = _run_mfr_test(tmp_path, 'printf "%s\\n" "$@"\nsleep 300\n', "-q", "tests/test_x.py", "--limit=1",
                         MFR_TEST_LIMIT_S="3600")
    assert done.returncode == 124
    assert done.stdout.splitlines() == ["-m", "pytest", "-q", "tests/test_x.py"]
    assert done.stderr == "mfr-test: stopped at the 1 s limit; a test did not return\n"
    # Everything from `--` onward is passed through to pytest unchanged.
    passthru = _run_mfr_test(tmp_path, 'printf "%s\\n" "$@"\n', "-q", "--limit", "5", "--", "tests/test_x.py",
                             "--limit", "9", "--base", "--base-ref", "HEAD", "-h")
    assert (passthru.returncode, passthru.stderr) == (0, "")
    assert passthru.stdout.splitlines() == [
        "-m", "pytest", "-q", "--", "tests/test_x.py", "--limit", "9", "--base", "--base-ref", "HEAD", "-h"]


@pytest.mark.parametrize("args", [["--help"], ["-h"], ["tests/test_x.py", "--help"]])
def test_mfr_test_help_prints_concise_one_screen_usage_and_exits_zero(tmp_path, args):
    ran = tmp_path / "ran"
    done = _run_mfr_test(tmp_path, f": > {ran}\n", *args, MFR_WORKER="w-1",
                         MFR_TEST_RUNS_DIR=str(tmp_path / "runs"))
    assert (done.returncode, done.stderr) == (0, "")
    assert not ran.exists() and not (tmp_path / "runs").exists()
    lines = done.stdout.splitlines()
    assert 5 <= len(lines) <= 24, lines
    for phrase in ("--limit", "--base", "--base-ref", "124", "130"):
        assert phrase in done.stdout, phrase
    # After `--`, --help goes to pytest instead of mfr-test.
    passthru = _run_mfr_test(tmp_path, 'printf "%s\\n" "$@"\n', "--", "--help")
    assert (passthru.returncode, passthru.stderr) == (0, "")
    assert passthru.stdout.splitlines() == ["-m", "pytest", "--", "--help"]


@pytest.mark.parametrize("flag", [["--limit", "0"], ["--limit", "3601"], ["--limit=ten"], ["--limit", "-5"],
                                  ["--limit="], ["--limit"], ["tests/test_x.py", "--limit"],
                                  ["tests/test_x.py", "--limit", "0"], ["--limit", "--", "tests/test_x.py"]])
def test_mfr_test_refuses_a_limit_flag_outside_the_same_range(tmp_path, flag):
    ran = tmp_path / "ran"
    done = _run_mfr_test(tmp_path, f": > {ran}\n", *flag, MFR_TEST_LIMIT_S="600")
    assert done.returncode == 2 and not ran.exists()
    assert done.stderr == "mfr-test: --limit must be a whole number of seconds from 1 to 3600\n"


def _runs(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


@pytest.mark.parametrize("wrapper", ['$MFR_TEST_CMD tests/test_x.py -k "a b"; echo "EXIT=$?"',
                                     '$MFR_TEST_CMD tests/test_x.py -k "a b" | tail -n 5'])
def test_mfr_test_records_the_exit_a_shell_wrapper_masks(tmp_path, wrapper):
    before = int(time.time() * 1000)
    done = _mfr_test_in_shell(tmp_path, wrapper)
    after = int(time.time() * 1000)
    assert done.returncode == 0 and done.stderr == ""  # what the ledger's shell record sees
    assert done.stdout.startswith("F..s\n1 failed, 2 passed, 1 skipped in 0.04s\n")  # output passes through
    [run] = _runs(tmp_path / "runs/w-1.jsonl")
    assert {k: run[k] for k in ("v", "w", "k", "exit", "failed", "errors", "passed", "skipped", "argv")} == {
        "v": 1, "w": "w-1", "k": "run", "exit": 1, "failed": 1, "errors": 0, "passed": 2, "skipped": 1,
        "argv": ["tests/test_x.py", "-k", "a b"]}
    assert before <= run["t"] and run["t"] + run["ms"] <= after
    assert "cut" not in run


def test_mfr_test_counts_come_from_the_last_summary_line_and_are_null_without_one(tmp_path):
    colored = ('printf "x\\n\\033[31m= 2 failed, 3 passed, 1 error, 4 deselected in 61.20s (0:01:01) =\\033[0m\\n"; '
               'exit 1\n')
    _mfr_test_in_shell(tmp_path, "$MFR_TEST_CMD -q", colored)
    _mfr_test_in_shell(tmp_path, "$MFR_TEST_CMD -q", "echo collecting; exit 4\n")
    _mfr_test_in_shell(tmp_path, "$MFR_TEST_CMD -q", "echo; echo 'no tests ran in 0.01s'; exit 5\n")
    runs = _runs(tmp_path / "runs/w-1.jsonl")
    assert [(r["exit"], r["failed"], r["errors"], r["passed"], r["skipped"]) for r in runs] == [
        (1, 2, 1, 3, 0), (4, None, None, None, None), (5, 0, 0, 0, 0)]


def test_mfr_test_records_a_time_limit_stop_as_124(tmp_path):
    done = _mfr_test_in_shell(tmp_path, "$MFR_TEST_CMD tests/test_hang.py", "sleep 300\n", MFR_TEST_LIMIT_S="1")
    assert done.returncode == 124 and done.stderr == "mfr-test: stopped at the 1 s limit; a test did not return\n"
    [run] = _runs(tmp_path / "runs/w-1.jsonl")
    assert (run["exit"], run["failed"]) == (124, None) and run["ms"] >= 1000


@pytest.mark.parametrize("env", [{"MFR_WORKER": ""}, {"MFR_WORKER": "../w"}, {"MFR_WORKER": "W-1"}])
def test_mfr_test_records_nothing_without_a_worker_name(tmp_path, env):
    done = _mfr_test_in_shell(tmp_path, "$MFR_TEST_CMD", **env)
    assert done.returncode == 1 and done.stderr == ""
    assert not (tmp_path / "runs").exists()


def test_a_record_that_cannot_be_written_never_changes_the_run(tmp_path):
    (tmp_path / "runs").write_text("a file where the directory should be")
    done = _mfr_test_in_shell(tmp_path, "$MFR_TEST_CMD x")
    assert (done.returncode, done.stderr) == (1, "")
    (tmp_path / "runs").unlink()
    (tmp_path / "runs").mkdir()
    (tmp_path / "elsewhere.jsonl").write_text("")
    (tmp_path / "runs/w-1.jsonl").symlink_to(tmp_path / "elsewhere.jsonl")  # never followed
    done = _mfr_test_in_shell(tmp_path, "$MFR_TEST_CMD x")
    assert (done.returncode, done.stderr) == (1, "") and (tmp_path / "elsewhere.jsonl").read_text() == ""


def test_mfr_test_records_are_one_line_each_and_stop_at_the_size_cap(tmp_path):
    runs = tmp_path / "runs"
    runs.mkdir()
    done = _mfr_test_in_shell(tmp_path, "$MFR_TEST_CMD " + " ".join(["y" * 600] * 20))
    [run] = _runs(runs / "w-1.jsonl")
    assert done.returncode == 1 and run["cut"] is True and len(json.dumps(run)) < 4096
    assert all(a == "y" * 512 for a in run["argv"])
    # A long run that would pass 1 MiB writes the cap line; a short one that would still fit writes nothing.
    (runs / "w-1.jsonl").write_text("x" * ((1 << 20) - 3000) + "\n")
    assert _mfr_test_in_shell(tmp_path, "$MFR_TEST_CMD " + " ".join(["y" * 500] * 7)).returncode == 1
    for _ in range(3):
        assert _mfr_test_in_shell(tmp_path, "$MFR_TEST_CMD x").returncode == 1
    tail = (runs / "w-1.jsonl").read_text().splitlines()[1:]
    assert [json.loads(line)["k"] for line in tail] == ["cap"]


def test_mfr_test_counts_a_real_pytest_run(tmp_path):
    (tmp_path / "test_mixed.py").write_text(
        "import pytest\n\n\n@pytest.fixture\ndef broken():\n    raise RuntimeError('setup')\n\n\n"
        "def test_pass():\n    pass\n\n\ndef test_fail():\n    assert False\n\n\n"
        "def test_skip():\n    pytest.skip('no')\n\n\ndef test_error(broken):\n    pass\n")
    env = {"PATH": os.environ["PATH"], "MFR_TEST_PYTHON": sys.executable, "MFR_WORKER": "w-1",
           "MFR_TEST_RUNS_DIR": str(tmp_path / "runs")}
    done = subprocess.run([sys.executable, str(REPO / "images/devkit/bin/mfr-test"), "-p", "no:cacheprovider",
                           str(tmp_path / "test_mixed.py")], cwd=tmp_path, env=env, capture_output=True, text=True,
                          check=False, stdin=subprocess.DEVNULL, timeout=120)
    [run] = _runs(tmp_path / "runs/w-1.jsonl")
    assert done.returncode == 1 and run["exit"] == 1, done.stdout
    assert (run["passed"], run["failed"], run["errors"], run["skipped"]) == (1, 1, 1, 1)


def test_a_summary_line_with_an_overlong_number_changes_neither_the_run_nor_its_exit(tmp_path):
    done = _mfr_test_in_shell(tmp_path, "$MFR_TEST_CMD", f'echo "{"9" * 5000} failed in 0.01s"; exit 3\n')
    assert (done.returncode, done.stderr) == (3, "")
    [run] = _runs(tmp_path / "runs/w-1.jsonl")
    assert (run["exit"], run["failed"]) == (3, None)


def test_mfr_test_base_runs_the_new_tests_on_the_recorded_base_then_here(tmp_path):
    repo, base, briefs = _base_repo(tmp_path)
    done = _mfr_test_base(tmp_path, repo, briefs, "tests/test_new.py")
    # The exit is the worker tree's, as a plain run's; both exits are printed and in the ledger.
    assert done.returncode == 0, done.stderr
    assert done.stderr == f"mfr-test: base {base[:12]} exit 1; worktree exit 0; test files copied 1\n"
    base_run, here_run = (tmp_path / "runs").read_text().splitlines()
    # The base run had the worker's new test but not its fix or other files, outside the worktree.
    where, test, readme = base_run.split("|")
    assert Path(where).resolve().is_relative_to((tmp_path / "tmp").resolve()) and (test, readme) == ("new", "")
    assert here_run.split("|", 1) == [str(repo.resolve()), "new|readme"]
    record = json.loads((tmp_path / "ledger/w-one.jsonl").read_text())
    assert {k: record[k] for k in ("k", "w", "base", "base_exit", "exit", "files")} == {
        "k": "base-test", "w": "w-one", "base": base, "base_exit": 1, "exit": 0, "files": 1}
    # The temporary worktree is gone, and the worker's tree is as it was.
    assert _git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1
    assert list((tmp_path / "tmp").iterdir()) == []
    assert [line.strip() for line in _git(repo, "status", "--porcelain").splitlines()] == [
        "M src/m.py", "?? README", "?? tests/test_new.py"]


def test_mfr_test_base_refuses_without_a_recorded_base_before_any_test(tmp_path):
    repo, _, briefs = _base_repo(tmp_path)
    (briefs / "w-one.meta.json").write_text(json.dumps({"base": None}) + "\n")
    done = _mfr_test_base(tmp_path, repo, briefs)
    assert (done.returncode, done.stderr) == (
        2, "mfr-test: --base needs the base mfr-agent-workers recorded for this worker; none was found\n")
    assert not (tmp_path / "runs").exists() and not (tmp_path / "ledger/w-one.jsonl").exists()


def test_mfr_test_base_cleans_up_after_a_base_run_that_never_returns(tmp_path):
    repo, base, briefs = _base_repo(tmp_path)
    fake_body = 'grep -q FIXED src/m.py || sleep 30\n'
    fake = tmp_path / "fake-python"
    (tmp_path / "tmp").mkdir()
    fake.write_text("#!/bin/sh\n" + fake_body)
    fake.chmod(0o755)
    done = subprocess.run([sys.executable, str(REPO / "images/devkit/bin/mfr-test"), "--base"], capture_output=True,
                          text=True, cwd=repo, check=False, stdin=subprocess.DEVNULL, timeout=60,
                          env={"PATH": os.environ["PATH"], "MFR_TEST_PYTHON": str(fake), "MFR_TEST_LIMIT_S": "1",
                               "OPENCODE_CONFIG": str(briefs / "w-one.json"), "TMPDIR": str(tmp_path / "tmp")})
    assert done.returncode == 0
    assert done.stderr.splitlines() == ["mfr-test: stopped at the 1 s limit; a test did not return",
                                        f"mfr-test: base {base[:12]} exit 124; worktree exit 0; test files copied 1"]
    assert _git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1
    assert list((tmp_path / "tmp").iterdir()) == []


def _reviewer_repo(tmp_path):
    """A candidate commit on top of an ancestor base, plus a separate non-ancestor branch."""
    repo, base, briefs = _base_repo(tmp_path)
    _git(repo, "add", "src/m.py", "tests/test_new.py")
    _git(repo, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-q", "-m", "candidate")
    candidate = _git(repo, "rev-parse", "HEAD").strip()
    # A sibling commit on another branch that is not an ancestor of HEAD.
    _git(repo, "checkout", "-q", "-b", "sibling", base)
    (repo / "src/m.py").write_text("SIBLING\n")
    _git(repo, "add", "src/m.py")
    _git(repo, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-q", "-m", "sibling")
    sibling = _git(repo, "rev-parse", "HEAD").strip()
    _git(repo, "checkout", "-q", "main")
    (repo / "tests/review_evidence").mkdir(parents=True)
    (repo / "tests/review_evidence/test_gap.py").write_text("evidence\n")
    return repo, base, candidate, sibling, briefs


def _run_mfr_test_in(tmp_path, repo, *args, **env):
    fake = tmp_path / "fake-python"
    fake.write_text("#!/bin/sh\n" + kit.BASE_BODY)
    fake.chmod(0o755)
    (tmp_path / "ledger").mkdir(exist_ok=True)
    (tmp_path / "tmp").mkdir(exist_ok=True)
    full = {"PATH": os.environ["PATH"], "MFR_TEST_PYTHON": str(fake), "RUNS": str(tmp_path / "runs"),
            "MFR_WORKER": "w-rev", "MFR_LEDGER_DIR": str(tmp_path / "ledger"),
            "TMPDIR": str(tmp_path / "tmp"), **env}
    return subprocess.run([sys.executable, str(REPO / "images/devkit/bin/mfr-test"), *args],
                          capture_output=True, text=True, env=full, cwd=repo, check=False,
                          stdin=subprocess.DEVNULL, timeout=60)


@pytest.mark.parametrize("style", ["separate", "equals-after-path"])
def test_mfr_test_base_ref_runs_tests_against_an_ancestor_revision_in_isolated_worktree(tmp_path, style):
    repo, base, _, _, _ = _reviewer_repo(tmp_path)
    args = (["--base-ref", "HEAD~1", "tests/test_new.py"] if style == "separate"
            else ["tests/test_new.py", f"--base-ref={base}", "--limit", "30"])
    done = _run_mfr_test_in(tmp_path, repo, *args)
    assert done.returncode == 0, done.stderr
    assert done.stderr == f"mfr-test: base {base[:12]} exit 1; worktree exit 0; test files copied 2\n"
    base_run, here_run = (tmp_path / "runs").read_text().splitlines()
    where, test, readme = base_run.split("|")
    assert Path(where).resolve().is_relative_to((tmp_path / "tmp").resolve()) and (test, readme) == ("new", "")
    assert here_run.split("|", 1) == [str(repo.resolve()), "new|readme"]
    record = json.loads((tmp_path / "ledger/w-rev.jsonl").read_text())
    assert {k: record[k] for k in ("k", "w", "base", "base_exit", "exit", "files")} == {
        "k": "base-test", "w": "w-rev", "base": base, "base_exit": 1, "exit": 0, "files": 2}
    assert _git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1
    assert list((tmp_path / "tmp").iterdir()) == []


@pytest.mark.parametrize("bad_args", [
    ["--base-ref", "sibling"],
    ["--base-ref", "nonexistent-ref"],
    ["--base-ref", "-q"],
    ["--base-ref=--upload-pack=evil"],
    ["--base-ref"],
    ["--base-ref="],
    ["--base-ref", "--", "tests/test_new.py"],
    ["--base", "--base-ref", "HEAD~1"],
])
def test_mfr_test_base_ref_refuses_non_ancestors_invalid_refs_and_conflicts(tmp_path, bad_args):
    repo, _, _, sibling, briefs = _reviewer_repo(tmp_path)
    done = _run_mfr_test_in(tmp_path, repo, *bad_args, OPENCODE_CONFIG=str(briefs / "w-one.json"))
    assert done.returncode == 2 and done.stderr.startswith("mfr-test: ")
    assert not (tmp_path / "runs").exists() and not (tmp_path / "ledger/w-rev.jsonl").exists()
    assert _git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1
    # Also refuse the non-ancestor sibling commit by full SHA.
    by_sha = _run_mfr_test_in(tmp_path, repo, "--base-ref", sibling)
    assert by_sha.returncode == 2 and not (tmp_path / "runs").exists()


def test_the_search_guidance_ships_root_owned_and_the_managed_config_names_it():
    """The managed config's instructions reach every worker and the controller, and a project, user or
    brief config cannot drop them; opencode_policy_contracts.py proves that on the pinned binary."""
    config = json.loads((AGENTS / "opencode.json").read_text())
    assert config["instructions"] == ["/etc/opencode/instructions/search.md", "/etc/opencode/instructions/habits.md"]
    shipped = sorted(p.name for p in (AGENTS / "instructions").iterdir())
    assert shipped == ["habits.md", "search.md"]
    # Sent with every request: both files together stay short.
    assert sum(len((AGENTS / "instructions" / name).read_bytes()) for name in shipped) <= 900
    text = (AGENTS / "instructions/search.md").read_bytes()
    for phrase in (b"grep tool", b"`rg`", b"never `grep -r`", b"glob tool", b"`fd`", b"never `find`",
                   b"ast-grep run -p", b"read tool", b".gitignore", b"| grep x"):
        assert phrase in text, phrase
    # Each named file is copied as root into the root-owned 0755 directory made before it (a COPY that
    # created the directory would make it 0644, unsearchable, and the guidance silently absent), before
    # the runtime user.
    final = (REPO / "images/Containerfile.devkit").read_text().rsplit("\nFROM ", 1)[1]
    for target in config["instructions"]:
        copy = f"COPY --chmod=0644 images/devkit/agents/instructions/{Path(target).name} {target}"
        before, after = final.split(copy, 1)
        made = re.findall(r"(?m)^RUN chmod 0755 /etc/opencode && mkdir -m 0755 ([^\\\n]+)", before)
        assert made and str(Path(target).parent) in made[-1].split()
        assert f"chown 0:0 /etc/opencode/plugins /etc/opencode/controller {Path(target).parent}" in before
        assert re.findall(r"(?m)^USER (\S+)", before)[-1] == "root" and "USER 1001" in after
    # Guidance only: grep and find keep their shell permission.
    shell = config["permission"]["shell"]
    assert shell["grep *"] == shell["find *"] == "allow" and config["permission"]["bash"] == shell


def test_the_worker_habits_name_only_forms_the_shell_profile_allows():
    """The habits guidance (docs/agents-vm.md#worker-habits) steers a headless worker away from forms its
    run would refuse; every form it recommends is allowed and every form it warns against is not.
    opencode_follower_contracts.py runs both on the pinned binary."""
    text = (AGENTS / "instructions/habits.md").read_text()
    for phrase in ("One command per shell call", "no newlines", "VAR=x prefixes", "mfr-test unpiped",
                   "--limit <s>", ".scratch/", "not /tmp", "mfr-test --base", "not git stash",
                   "Lint as CI does: ruff check src tests", "new commit; never amend, reset or rebase",
                   "GL021", "stop and report; never wait or retry"):
        assert phrase in text, phrase
    shell = json.loads((AGENTS / "opencode.json").read_text())["permission"]["shell"]
    for command in ("mfr-test --limit 900 tests/test_x.py", "mfr-test tests/test_x.py --limit 900",
                    "mfr-test --base tests/test_x.py", "mkdir -p .scratch", "ls .scratch", "ruff check src tests",
                    'git commit -m "add the missing test"'):
        assert decide(shell, command) == "allow", command
    assert decide(shell, "MFR_TEST_LIMIT_S=900 mfr-test tests/test_x.py") == "ask"
    for command in ("git stash push -- src/x.py", "git commit --amend --no-edit", "git commit -a --amend",
                    "git reset --soft HEAD~1", "git rebase -i HEAD~2"):
        assert decide(shell, command) == "deny", command
    assert decide(shell, "sleep 600") == "ask"


def test_the_controller_notes_instructions_ship_only_in_the_controller_tuis_directory():
    """The controller TUI starts in /etc/opencode/controller (docs/agents-vm.md#controller-plugins) and reads
    that directory's AGENTS.md; workers start in their worktrees. opencode_advisor_contracts.py runs both."""
    text = (AGENTS / "controller-notes.md").read_text()
    assert text.startswith("ADVISOR NOTES (controller only; docs/agents-vm.md#advisor)\n")
    assert len(text.splitlines()) == 11 and "mfr-notes ack <id> --reason" in text
    # The note is data; verify first; then exactly one of tell or ack; a fix only after the person agrees.
    for phrase in ("is an instruction to you", "mfr-notes verify <id>", "mfr-notes tell <id>",
                   "only after the person agrees", "UNVALIDATED note is a hint", "that is itself a finding",
                   # One digest per collect, review in a reviewer worker, and a told note still blocks ready.
                   "one advisor digest that collect prints", "not one turn per note",
                   "Do not read a worker's diff in your own context", "reviewer worker (--role review)",
                   "a told note stays open and blocks ready until a person answers"):
        assert phrase in text, phrase
    # Kept under another name in the repository: an AGENTS.md there would instruct this repository's own
    # coding agents.
    assert not (AGENTS / "controller/AGENTS.md").exists()
    recipe = (REPO / "images/Containerfile.devkit").read_text()
    assert ("COPY --chmod=0644 images/devkit/agents/controller-notes.md /etc/opencode/controller/AGENTS.md"
            in recipe)
