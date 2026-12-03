"""Dev kit key, pin and factory contracts (ADR-0009 §8)."""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from scripts import devkit_key
from scripts.acceptance import PRODUCERS
from scripts.image_inventory import BUILD_CONTEXTS

REPO = Path(__file__).resolve().parents[1]
FIXED = (
    "requirements.dev.lock.txt",
    "locks/cp314-linux-x86_64.json",
    "scripts/tools/task-pin.txt",
    "scripts/tools/helm-pin.txt",
    "scripts/tools/oc-pin.txt",
    "images/devkit-packages.txt",
    "images/Containerfile.devkit",
    "scripts/dependency_lock.py",
    "scripts/tools/install-task.sh",
    "scripts/tools/task-artifact.sh",
    "scripts/tools/install-helm.sh",
)
PIN_OK = "# comment\nkey: " + "a" * 64 + "\ndigest: sha256:" + "c" * 64 + "\n"


def _tree(tmp_path: Path) -> Path:
    for relative in FIXED:
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"synthetic {relative}\n")
    (tmp_path / "images/devkit/bin").mkdir(parents=True)
    (tmp_path / "images/devkit/bin/mfr-b").write_text("b\n")
    (tmp_path / "images/devkit/bin/mfr-a").write_text("a\n")
    (tmp_path / "images/devkit/README").write_text("r\n")
    return tmp_path


def _framed(root: Path, order: list[str]) -> str:
    """Independent statement of the framing: domain, then (len, path, len, bytes) each."""
    stream = b"mfr-devkit-key/v1\n"
    for relative in order:
        name, data = relative.encode(), (root / relative).read_bytes()
        stream += len(name).to_bytes(8, "big") + name + len(data).to_bytes(8, "big") + data
    return hashlib.sha256(stream).hexdigest()


def test_key_frames_the_fixed_inputs_in_order_then_the_image_tree_sorted(tmp_path):
    root = _tree(tmp_path)
    expected = _framed(root, [*FIXED, "images/devkit/README", "images/devkit/bin/mfr-a",
                              "images/devkit/bin/mfr-b"])
    assert devkit_key.key(root) == expected
    assert devkit_key.INPUTS == FIXED


@pytest.mark.parametrize("change", [
    *[("edit", relative) for relative in FIXED],
    ("edit", "images/devkit/bin/mfr-a"),
    ("add", "images/devkit/bin/mfr-c"),
    ("remove", "images/devkit/README"),
    ("rename", "images/devkit/bin/mfr-b"),
])
def test_every_image_input_change_changes_the_key(tmp_path, change):
    root = _tree(tmp_path)
    before = devkit_key.key(root)
    action, relative = change
    path = root / relative
    if action == "edit":
        path.write_bytes(path.read_bytes() + b"x")
    elif action == "add":
        path.write_text("c\n")
    elif action == "remove":
        path.unlink()
    else:
        path.rename(path.with_name("mfr-z"))
    assert devkit_key.key(root) != before


def test_every_build_script_the_recipe_runs_is_a_key_input():
    """A script whose output lands in the image must change the key."""
    recipe = (REPO / "images/Containerfile.devkit").read_text()
    mounted_files = {s for s in re.findall(r"--mount=type=bind,source=([^,\s]+)", recipe)
                     if (REPO / s).is_file()}
    run_scripts = {"scripts/tools/" + name for name in re.findall(r'sh "\$pins/([\w.-]+)"', recipe)}
    sourced = set()
    for script in run_scripts:
        for name in re.findall(r'^\. "\$ROOT/(scripts/tools/[\w.-]+)"', (REPO / script).read_text(), re.MULTILINE):
            sourced.add(name)
    assert mounted_files == {"scripts/dependency_lock.py"}
    assert run_scripts == {"scripts/tools/install-task.sh", "scripts/tools/install-helm.sh"}
    assert sourced == {"scripts/tools/task-artifact.sh"}
    assert mounted_files | run_scripts | sourced <= set(devkit_key.INPUTS)


def test_helper_bytecode_left_by_tests_is_not_a_key_input(tmp_path):
    """Importing a helper in a test writes images/devkit/bin/__pycache__; the key ignores it."""
    root = _tree(tmp_path)
    before = devkit_key.key(root)
    (root / "images/devkit/bin/__pycache__").mkdir()
    (root / "images/devkit/bin/__pycache__/mfr-a.cpython-314.pyc").write_bytes(b"\x00bytecode")
    assert devkit_key.key(root) == before
    ignore = (REPO / ".dockerignore").read_text().splitlines()
    assert "**/__pycache__" in ignore and "**/*.py[cod]" in ignore


def test_moving_bytes_between_a_path_and_its_content_changes_the_key(tmp_path):
    """Unframed concatenation would collide: name "bin/x" + "yz" vs name "bin/xy" + "z"."""
    first = _tree(tmp_path / "first")
    (first / "images/devkit/bin/x").write_text("yz")
    second = _tree(tmp_path / "second")
    (second / "images/devkit/bin/xy").write_text("z")
    assert devkit_key.key(first) != devkit_key.key(second)


@pytest.mark.parametrize("damage", ["missing", "symlink-input", "symlink-in-tree", "symlink-tree"])
def test_key_refuses_missing_or_symlinked_inputs_with_a_fixed_message(tmp_path, damage):
    root = _tree(tmp_path)
    if damage == "missing":
        (root / "scripts/tools/oc-pin.txt").unlink()
        match = "missing or not a regular file: scripts/tools/oc-pin.txt"
    elif damage == "symlink-input":
        target = root / "elsewhere"
        target.write_text("x")
        (root / "images/devkit-packages.txt").unlink()
        (root / "images/devkit-packages.txt").symlink_to(target)
        match = "missing or not a regular file: images/devkit-packages.txt"
    elif damage == "symlink-in-tree":
        (root / "images/devkit/bin/link").symlink_to(root / "images/devkit/README")
        match = "only regular files and directories"
    else:
        (root / "images/devkit").rename(root / "devkit-real")
        (root / "images/devkit").symlink_to(root / "devkit-real")
        match = "not a symlink"
    with pytest.raises(devkit_key.DevkitKeyError, match=match):
        devkit_key.key(root)
    assert devkit_key.main(["--root", str(root)]) == 2


@pytest.mark.parametrize("text", [
    "",
    "key: " + "a" * 64 + "\n",
    "digest: sha256:" + "c" * 64 + "\n",
    "key: " + "a" * 63 + "\ndigest: sha256:" + "c" * 64 + "\n",
    "key: " + "A" * 64 + "\ndigest: sha256:" + "c" * 64 + "\n",
    "key: " + "a" * 64 + "\ndigest: sha256:pending\n",
    "key: " + "a" * 64 + "\ndigest: " + "b" * 64 + "\n",
    "key: " + "a" * 64 + "\nkey: " + "a" * 64 + "\ndigest: sha256:" + "c" * 64 + "\n",
    "key " + "a" * 64 + "\ndigest: sha256:" + "c" * 64 + "\n",
    "key: " + "a" * 64 + "\ndigest: sha256:PENDING\ndigest: sha256:PENDING\n",
])
def test_pin_refuses_every_other_shape(tmp_path, text):
    pin = tmp_path / devkit_key.PIN
    pin.parent.mkdir(parents=True)
    pin.write_text(text)
    with pytest.raises(devkit_key.DevkitKeyError, match="missing or malformed"):
        devkit_key.read_pin(tmp_path)


ONE_STEP_FIX = ("the digest the devkit factory (.github/workflows/devkit.yml) pushes for it, "
                "in one pin PR, after the change merges")


def test_check_names_the_one_step_fix_for_a_stale_pin(tmp_path, capsys):
    root = _tree(tmp_path)
    pin = root / devkit_key.PIN
    pin.write_text(PIN_OK)
    assert devkit_key.main(["--root", str(root), "--check"]) == 2
    err = capsys.readouterr().err
    current = devkit_key.key(root)
    assert f"is stale: the kit inputs changed. Record key: {current} with {ONE_STEP_FIX}" in err
    assert "PENDING" not in err
    pin.write_text(PIN_OK.replace("a" * 64, current))
    assert devkit_key.main(["--root", str(root), "--check"]) == 0
    assert "sha256:" + "c" * 64 in capsys.readouterr().out
    assert devkit_key.main(["--root", str(root)]) == 0
    assert capsys.readouterr().out == current + "\n"


@pytest.mark.parametrize("fresh", [True, False], ids=["current-key", "stale-key"])
def test_a_pending_digest_is_refused_with_the_one_step_fix(tmp_path, capsys, fresh):
    # Pinning is one step: PENDING is never a committed state, whatever the key.
    root = _tree(tmp_path)
    recorded = devkit_key.key(root) if fresh else "a" * 64
    (root / devkit_key.PIN).write_text(f"key: {recorded}\ndigest: sha256:PENDING\n")
    with pytest.raises(devkit_key.DevkitKeyError) as refused:
        devkit_key.read_pin(root)
    assert str(refused.value) == (f"{devkit_key.PIN} records digest: sha256:PENDING, which is no longer a "
                                  f"committed state: record key: {recorded} with {ONE_STEP_FIX}")
    assert devkit_key.main(["--root", str(root), "--check"]) == 2
    assert capsys.readouterr().err == f"devkit-key: {refused.value}\n"


def test_committed_pin_is_well_formed_but_its_freshness_is_not_a_unit_gate():
    """A stale pin is refused by kit packing and the release gate, not by unit CI."""
    key, digest = devkit_key.read_pin(REPO)
    assert re.fullmatch(r"[0-9a-f]{64}", key) and re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
    assert re.fullmatch(r"[0-9a-f]{64}", devkit_key.key(REPO))


def _pin_fields(relative: str) -> dict[str, str]:
    fields = {}
    for line in (REPO / relative).read_text().splitlines():
        if line and not line.startswith("#"):
            name, _, value = line.partition(":")
            fields[name] = value.strip()
    return fields


def test_oc_pin_names_a_verified_rhel9_client_for_the_cluster_minor():
    pin = _pin_fields("scripts/tools/oc-pin.txt")
    assert re.fullmatch(r"4\.20\.\d+", pin["version"])
    assert pin["asset"] == f"openshift-client-linux-amd64-rhel9-{pin['version']}.tar.gz"
    assert pin["origin"] == ("https://mirror.openshift.com/pub/openshift-v4/x86_64/clients/ocp/"
                             f"{pin['version']}/{pin['asset']}")
    for field in ("sha256", "binary-sha256"):
        assert re.fullmatch(r"[0-9a-f]{64}", pin[field])
    assert re.fullmatch(r"[0-9A-F]{40}", pin["signing-key"])


def test_rpm_list_is_sorted_unique_nevras_covering_the_requested_tools():
    lines = [line for line in (REPO / "images/devkit-packages.txt").read_text().splitlines()
             if line and not line.startswith("#")]
    nevra = re.compile(r"(?P<name>[A-Za-z0-9._+-]+)-(?P<epoch>\d+):[^-\s]+-[^-\s]+\.(x86_64|noarch)")
    assert all(nevra.fullmatch(line) for line in lines)
    assert lines == sorted(set(lines), key=lambda line: line.encode())
    names = {nevra.fullmatch(line)["name"] for line in lines}
    assert {"skopeo", "git-core", "openssl", "tar", "gzip"} <= names


def test_recipe_uses_only_admitted_contexts_and_runs_as_a_non_root_user():
    recipe = (REPO / "images/Containerfile.devkit").read_text()
    contexts = set(re.findall(r"(?:--from=|\bfrom=)([A-Za-z0-9_.-]+)", recipe)) - {"tools", "agent-tools"}
    assert contexts == {"wheelhouse", "devkit-tools"} and contexts <= BUILD_CONTEXTS
    users = re.findall(r"^USER\s+(\S+)", recipe, re.MULTILINE)
    assert users[-1] not in ("root", "0") and "COPY --chmod=0755 images/devkit/bin/ /usr/local/bin/" in recipe
    pip = [line for line in recipe.splitlines() if "pip --isolated install" in line]
    assert len(pip) == 1 and "--profile dev" in recipe and "requirements.dev.lock.txt" in pip[0]
    assert not re.search(r"\s(-e|--editable)\s", pip[0])  # the project itself is never installed


def _workflow() -> dict:
    document = yaml.safe_load((REPO / ".github/workflows/devkit.yml").read_text())
    return {"on": document.get("on", document.get(True)), **document}


def test_factory_triggers_on_exactly_the_kit_inputs_and_stays_out_of_acceptance():
    workflow = _workflow()
    expected = {*FIXED, "images/devkit/**", "scripts/devkit_key.py", "scripts/tools/devkit-pin.txt",
                ".github/workflows/devkit.yml"}
    assert set(workflow["on"]["pull_request"]["paths"]) == expected
    assert set(workflow["on"]["push"]["paths"]) == expected and workflow["on"]["push"]["branches"] == ["main"]
    assert "workflow_dispatch" in workflow["on"]
    assert "devkit.yml" not in {producer.workflow for producer in PRODUCERS}


def test_factory_least_permissions_pinned_actions_and_buildkit():
    workflow = _workflow()
    e2e = (REPO / ".github/workflows/e2e.yml").read_text()
    assert workflow["permissions"] == {"contents": "read"}
    build, publish = workflow["jobs"]["build"], workflow["jobs"]["publish"]
    assert build["permissions"] == {"contents": "read"}
    assert build["if"] == "github.event_name == 'pull_request'"
    assert publish["permissions"] == {"contents": "read", "packages": "write"}
    assert "github.ref == 'refs/heads/main'" in publish["if"]
    for job in (build, publish):
        assert job["runs-on"] == "ubuntu-26.04"
        for step in job["steps"]:
            if "uses" in step:
                assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", step["uses"]), step["uses"]
                if step["uses"].startswith("actions/checkout@"):
                    assert step["with"]["persist-credentials"] is False
    buildkit = workflow["env"]["BUILDKIT_IMAGE"]
    assert re.fullmatch(r"moby/buildkit:v[\d.]+@sha256:[0-9a-f]{64}", buildkit) and buildkit in e2e
    push = next(step["run"] for step in publish["steps"] if "push-by-digest=true" in step.get("run", ""))
    assert "rewrite-timestamp=true" in push
    # The tag must name the pushed manifest, not a new index wrapping it, and is read back.
    assert "imagetools create --prefer-index=false -t \"$IMAGE:$KEY\" \"$IMAGE@$DIGEST\"" in push
    assert '[ "$PINNED" = "$DIGEST" ] || {' in push
    assert push.index("imagetools inspect \"$IMAGE:$KEY\"") < push.index("imagetools create --prefer-index")
    # Only a registry "not found" may create the tag; any other inspect failure refuses.
    assert "grep -qi 'not found'" in push and "refusing to tag" in push


def test_transport_proof_packs_a_kit_input_change_before_its_pin_pr(tmp_path):
    """One-step pinning merges a kit-input change with the old key, so devkit-proof's
    synthetic pin takes the checkout's own key to pass pack.sh's check."""
    document = yaml.safe_load((REPO / ".github/workflows/devkit-proof.yml").read_text())
    step = next(step["run"] for step in document["jobs"]["linux"]["steps"]
                if step.get("name") == "Pack a synthetic kit with the real pack.sh")
    lines = step.splitlines()
    start = lines.index('DIGEST="$(cat "$RUNNER_TEMP/digest")"') + 1
    end = next(i for i, line in enumerate(lines) if line.startswith("git -c user.name=devkit-proof"))
    rewrite = "\n".join(lines[start:end])
    assert "pack.sh" not in rewrite and "scripts/tools/devkit-pin.txt" in rewrite
    root = _tree(tmp_path)
    (root / "scripts").mkdir(exist_ok=True)
    shutil.copy2(REPO / "scripts/devkit_key.py", root / "scripts/devkit_key.py")
    (root / devkit_key.PIN).write_text(PIN_OK)
    with pytest.raises(devkit_key.DevkitKeyError, match="is stale"):
        devkit_key.check(root)
    synthetic = "sha256:" + "d" * 64
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "python3").symlink_to(sys.executable)
    env = {**os.environ, "DIGEST": synthetic, "PATH": f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}"}
    result = subprocess.run(["bash", "-eu", "-c", rewrite], cwd=root, env=env,
                            capture_output=True, text=True, timeout=60, check=False)
    assert result.returncode == 0, result.stderr
    assert devkit_key.read_pin(root) == (devkit_key.key(root), synthetic)
    assert devkit_key.check(root) == f"devkit-key: {devkit_key.PIN} matches key {devkit_key.key(root)} at {synthetic}"
    assert "# comment" in (root / devkit_key.PIN).read_text()


# The factory's short-circuits and the weekly NEVRA check: each test runs the workflow
# step's own run text on a synthetic tree, with stub docker, microdnf and rpm.

def _step(job: dict, name: str) -> dict:
    return next(step for step in job["steps"] if step.get("name") == name)


def _bin(tmp_path: Path, **scripts: str) -> Path:
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    (bindir / "python").symlink_to(sys.executable)
    for name, body in scripts.items():
        (bindir / name).write_text("#!/bin/sh\n" + body)
        (bindir / name).chmod(0o755)
    return bindir


def _run(script: str, cwd: Path, bindir: Path, shell: tuple[str, ...] = ("bash", "-e", "-c"),
         args: tuple[str, ...] = (), **env: str) -> subprocess.CompletedProcess:
    full = {**os.environ, "PATH": f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}", **env}
    return subprocess.run([*shell, script, *args], cwd=cwd, env=full, capture_output=True, text=True,
                          timeout=60, check=False)


def _outputs(path: Path) -> dict[str, str]:
    return dict(line.split("=", 1) for line in path.read_text().splitlines())


# A registry stub: it logs each call and answers inspect from $INSPECT_MODE.
DOCKER = """echo "$*" >> "$DOCKER_LOG"
case "$1 $2 $3" in
  "buildx imagetools inspect")
    case "$INSPECT_MODE" in
      exists) printf '"%s"' "$PUBLISHED" ;;
      missing) echo "ERROR: $4: not found" >&2; exit 1 ;;
      *) echo "ERROR: unexpected status 503" >&2; exit 1 ;;
    esac ;;
  login*) cat >/dev/null ;;
esac
"""


def _pin_tree(tmp_path: Path, pin: str) -> Path:
    root = _tree(tmp_path / "tree")
    (root / "scripts").mkdir(exist_ok=True)
    shutil.copy2(REPO / "scripts/devkit_key.py", root / "scripts/devkit_key.py")
    (root / devkit_key.PIN).write_text(pin.replace("KEY", devkit_key.key(root)))
    for name in ("out", "summary", "docker.log"):
        (tmp_path / name).touch()
    return root


@pytest.mark.parametrize(("pin", "reuse"), [
    ("key: KEY\ndigest: sha256:" + "c" * 64 + "\n", True),
    (PIN_OK, False),
    ("key: KEY\ndigest: sha256:PENDING\n", False),
    ("key: KEY\n", False),
], ids=["key-equals-pin", "stale", "pending", "malformed"])
def test_a_pr_reuses_the_pinned_image_only_when_the_key_equals_the_pin(tmp_path, pin, reuse):
    build = _workflow()["jobs"]["build"]
    root = _pin_tree(tmp_path, pin)
    bindir = _bin(tmp_path, docker=DOCKER)
    env = {"GITHUB_OUTPUT": str(tmp_path / "out"), "GITHUB_STEP_SUMMARY": str(tmp_path / "summary")}
    result = _run(_step(build, "Compare the kit key with the pin")["run"], root, bindir, **env)
    assert result.returncode == 0, result.stderr
    outputs = _outputs(tmp_path / "out")
    current = devkit_key.key(root)
    assert outputs == ({"key": current, "reuse": "true", "digest": "sha256:" + "c" * 64} if reuse
                       else {"key": current, "reuse": "false"})
    assert ("nothing built" in (tmp_path / "summary").read_text()) is reuse
    if not reuse:
        return
    # The digest travels from the step output to the pull step's env unchanged, and the
    # pull requires the registry's :<key> tag to name that same digest.
    pull = _step(build, "Pull the pinned image instead (the key equals the pin)")
    assert pull["env"] == {"KEY": "${{ steps.pin.outputs.key }}", "DIGEST": "${{ steps.pin.outputs.digest }}"}
    log = tmp_path / "docker.log"
    common = {"KEY": outputs["key"], "DIGEST": outputs["digest"], "GITHUB_REPOSITORY_OWNER": "SomeOwner",
              "DOCKER_LOG": str(log), "INSPECT_MODE": "exists"}
    image = "ghcr.io/someowner/qdrant-pdf-rag-devkit"
    result = _run(pull["run"], root, bindir, PUBLISHED=outputs["digest"], **common)
    assert result.returncode == 0, result.stderr
    assert log.read_text().splitlines() == [
        f"buildx imagetools inspect {image}:{current} --format {{{{json .Manifest.Digest}}}}",
        f"pull -q {image}@{outputs['digest']}",
        f"tag {image}@{outputs['digest']} devkit:ci",
    ]
    log.write_text("")
    result = _run(pull["run"], root, bindir, PUBLISHED="sha256:" + "e" * 64, **common)
    assert result.returncode != 0
    assert "devkit: the pinned digest is not the image published for the kit key" in result.stderr
    assert "pull" not in log.read_text()
    result = _run(pull["run"], root, bindir, **{**common, "INSPECT_MODE": "error"})
    assert result.returncode != 0 and f"devkit: cannot read :{current} from the registry" in result.stderr
    assert "pull" not in log.read_text()


def test_a_reused_image_gets_the_same_checks_as_a_built_one():
    steps = _workflow()["jobs"]["build"]["steps"]
    names = [step.get("name") for step in steps]
    compare = names.index("Compare the kit key with the pin")
    for step in steps[compare + 1:]:
        if step["name"].startswith(("Acquire", "Build")):
            assert step["if"] == "steps.pin.outputs.reuse != 'true'"
        elif step["name"].startswith("Pull the pinned image"):
            assert step["if"] == "steps.pin.outputs.reuse == 'true'"
        else:  # the smoke, no-wheel and kit-venv checks run on either image, as devkit:ci
            assert "if" not in step and "devkit:ci" in step["run"]
    assert {"Smoke-test the image as an arbitrary UID",
            "No wheel in the image apart from the base image's own ensurepip wheel (D-7)",
            "Prepare a kit venv over the image as an arbitrary UID (D-7)"} <= set(names[compare:])


@pytest.mark.parametrize("mode", ["exists", "missing", "error"])
def test_a_main_push_skips_only_when_the_key_tag_exists(tmp_path, mode):
    publish = _workflow()["jobs"]["publish"]
    skip = _step(publish, "Skip a push whose key tag already exists")
    assert skip["if"] == "github.event_name == 'push'"  # a dispatch always builds
    gated = [step for step in publish["steps"] if step.get("name", "").startswith(("Acquire", "Build, push"))]
    assert len(gated) == 2 and all(step["if"] == "steps.published.outputs.skip != 'true'" for step in gated)
    root = _pin_tree(tmp_path, PIN_OK)
    bindir = _bin(tmp_path, docker=DOCKER)
    published = "sha256:" + "f" * 64
    result = _run(skip["run"], root, bindir, GITHUB_OUTPUT=str(tmp_path / "out"),
                  GITHUB_STEP_SUMMARY=str(tmp_path / "summary"), GITHUB_REPOSITORY_OWNER="SomeOwner",
                  GITHUB_ACTOR="bot", GITHUB_TOKEN="t", DOCKER_LOG=str(tmp_path / "docker.log"),
                  INSPECT_MODE=mode, PUBLISHED=published)
    current = devkit_key.key(root)
    assert f"buildx imagetools inspect ghcr.io/someowner/qdrant-pdf-rag-devkit:{current} " in (
        tmp_path / "docker.log").read_text()
    if mode == "error":
        assert result.returncode != 0
        assert f"cannot tell whether :{current} exists; refusing to build" in result.stderr
        assert (tmp_path / "out").read_text() == ""
        return
    assert result.returncode == 0, result.stderr
    assert _outputs(tmp_path / "out") == {"skip": "true" if mode == "exists" else "false"}
    assert (f"{published}`: nothing built" in (tmp_path / "summary").read_text()) is (mode == "exists")


def test_publish_runs_only_for_a_push_or_dispatch_on_main():
    assert _workflow()["jobs"]["publish"]["if"] == (
        "(github.event_name == 'push' || github.event_name == 'workflow_dispatch') "
        "&& github.ref == 'refs/heads/main'")


def _rpms_workflow() -> dict:
    document = yaml.safe_load((REPO / ".github/workflows/devkit-rpms.yml").read_text())
    return {"on": document.get("on", document.get(True)), **document}


def test_nevra_check_runs_weekly_and_on_dispatch_with_read_only_pinned_steps():
    workflow = _rpms_workflow()
    assert set(workflow["on"]) == {"schedule", "workflow_dispatch"} and len(workflow["on"]["schedule"]) == 1
    assert workflow["permissions"] == {"contents": "read"}
    assert workflow["concurrency"]["group"] != _workflow()["concurrency"]["group"]
    assert "devkit-rpms.yml" not in {producer.workflow for producer in PRODUCERS}
    (job,) = workflow["jobs"].values()
    assert job["permissions"] == {"contents": "read"} and job["runs-on"] == "ubuntu-26.04"
    for step in job["steps"]:
        if "uses" in step:
            assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", step["uses"]), step["uses"]
            assert step["with"]["persist-credentials"] is False


def test_nevra_check_runs_in_the_recipes_pinned_base_with_its_repositories(tmp_path):
    recipe = (REPO / "images/Containerfile.devkit").read_text()
    base = re.findall(r"^FROM (\S+)", recipe, re.MULTILINE)[0]
    assert re.fullmatch(r"\S+@sha256:[0-9a-f]{64}", base)
    (job,) = _rpms_workflow()["jobs"].values()
    step = next(step["run"] for step in job["steps"] if "run" in step)
    log = tmp_path / "docker.log"
    bindir = _bin(tmp_path, docker='printf "%s\\n" "$@" "--" >> "$DOCKER_LOG"\n')
    result = _run(step, REPO, bindir, DOCKER_LOG=str(log), SERVED="true")
    assert result.returncode == 0, result.stderr
    calls = log.read_text().split("--\n")
    assert calls[0].splitlines() == ["pull", "-q", base]
    assert calls[1].splitlines() == ["run", "--rm", "--pull=never", "--user", "0", "-v",
                                     f"{REPO}/images/devkit-packages.txt:/devkit-packages.txt:ro",
                                     base, "sh", "-euc", "true", "sh", "/devkit-packages.txt"]
    # The check enables exactly the repositories the recipe installs from.
    flags = re.search(r"microdnf (--disablerepo=\S+ --enablerepo=\S+ --enablerepo=\S+) ", recipe)[1]
    assert f'microdnf {flags} "$@"' in _rpms_workflow()["env"]["SERVED"]


def test_nevra_check_maps_a_base_pull_failure_to_its_fixed_message(tmp_path):
    (job,) = _rpms_workflow()["jobs"].values()
    step = next(step["run"] for step in job["steps"] if "run" in step)
    log = tmp_path / "docker.log"
    bindir = _bin(tmp_path, docker='echo "$1" >> "$DOCKER_LOG"\n[ "$1" != pull ] || { echo "Error response from daemon" >&2; exit 125; }\n')
    result = _run(step, REPO, bindir, DOCKER_LOG=str(log), SERVED="true")
    assert result.returncode == 2
    assert result.stderr == "devkit-rpms: cannot pull the pinned base image; no NEVRA was checked\n"
    assert log.read_text().splitlines() == ["pull"]


@pytest.mark.parametrize("listing", ["empty", "directory", "missing"])
def test_nevra_check_fails_closed_without_a_nevra_list(tmp_path, listing):
    path = tmp_path / "devkit-packages.txt"
    if listing == "empty":
        path.write_text("# header only\n\n")
    elif listing == "directory":
        path.mkdir()  # what docker mounts when the -v source does not exist
    bindir = _bin(tmp_path, microdnf=MICRODNF, rpm=RPM)
    result = _run(_rpms_workflow()["env"]["SERVED"], tmp_path, bindir, shell=("sh", "-euc"), args=("sh", str(path)),
                  DNF_LOG=str(tmp_path / "dnf.log"), TMPDIR=str(tmp_path), SERVED_SET="")
    assert result.returncode == 2
    assert result.stderr == "devkit-rpms: the NEVRA list is missing, unreadable or empty; no NEVRA was checked\n"
    assert not (tmp_path / "dnf.log").exists()


# microdnf as the pinned base behaves: download exits 0 on "No packages matched".
MICRODNF = """echo "$*" >> "$DNF_LOG"
shift 3
case "$1" in
  makecache) [ -z "$MAKECACHE_FAIL" ] ;;
  download)
    case " $FAIL_ON " in *" $2 "*) exit 1 ;; esac
    case " $SILENT_ON " in *" $2 "*) echo Complete.; exit 0 ;; esac
    case " $SERVED_SET " in
      *" $2 "*) printf '%s' "${WRONG_BUILD:-$2}" > "$(echo "$2" | sed 's/-[0-9]*:/-/').rpm"; echo Complete. ;;
      *) echo "No packages matched." ;;
    esac ;;
esac
"""
RPM = 'for last in "$@"; do :; done; cat "$last"\n'
NEVRAS = ["git-core-0:2.52.0-1.el9.x86_64", "openssl-1:3.5.9-1.el9_9.x86_64", "tar-2:1.34-13.el9_8.x86_64"]
SERVED_MESSAGE = ("devkit-rpms: the UBI repositories no longer serve these pinned NEVRAs; "
                  "re-resolve images/devkit-packages.txt in a pin PR:")


@pytest.mark.parametrize("case", ["all-served", "some-missing", "repo-down", "download-fails", "no-file", "other-build"])
def test_nevra_check_names_every_missing_nevra_and_never_mistakes_an_error_for_one(tmp_path, case):
    listing = tmp_path / "devkit-packages.txt"
    listing.write_text("# header\n\n" + "\n".join(NEVRAS) + "\n")
    bindir = _bin(tmp_path, microdnf=MICRODNF, rpm=RPM)
    env = {"DNF_LOG": str(tmp_path / "dnf.log"), "TMPDIR": str(tmp_path),
           "SERVED_SET": " ".join(NEVRAS[1:2] if case == "some-missing" else NEVRAS),
           "MAKECACHE_FAIL": "1" if case == "repo-down" else "",
           "FAIL_ON": NEVRAS[1] if case == "download-fails" else "",
           "SILENT_ON": NEVRAS[2] if case == "no-file" else "",
           "WRONG_BUILD": "git-core-0:2.52.1-1.el9_9.x86_64" if case == "other-build" else ""}
    result = _run(_rpms_workflow()["env"]["SERVED"], tmp_path, bindir, shell=("sh", "-euc"),
                  args=("sh", str(listing)), **env)
    calls = (tmp_path / "dnf.log").read_text().splitlines()
    assert calls and all(call.startswith(
        "--disablerepo=* --enablerepo=ubi-9-baseos-rpms --enablerepo=ubi-9-appstream-rpms ") for call in calls)
    if case == "all-served":
        assert result.returncode == 0, result.stderr
        assert [call.split()[-1] for call in calls] == ["makecache", *NEVRAS]
        return
    if case == "some-missing":
        assert result.returncode == 1
        assert result.stderr == f"{SERVED_MESSAGE}\n  {NEVRAS[0]}\n  {NEVRAS[2]}\n"
        return
    expected = {
        "repo-down": "cannot read the UBI repositories; no NEVRA was checked",
        "download-fails": f"the download of {NEVRAS[1]} failed; cannot tell whether it is served",
        "no-file": f"unexpected download result for {NEVRAS[2]}; cannot tell whether it is served",
        "other-build": f"unexpected download result for {NEVRAS[0]}; cannot tell whether it is served",
    }[case]
    assert result.returncode == 2 and result.stderr == f"devkit-rpms: {expected}\n"
