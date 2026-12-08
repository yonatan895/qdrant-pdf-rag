"""Gap release pipeline (ADR-0009 §5): scripts/gap/release.py and release.sh.

End-to-end classify -> pack -> external Vault sign -> assemble -> verify -> bootstrap.sh,
write-once crash recovery, and every refusal with the next ordinary run after it.
"""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
from scripts.gap import allowlist, release, sign_vault

from tests import helpers_gap_images as gi
from tests.helpers_airgap import (
    REPO,
    reference_docs_member,
    sha256_bytes,
    sign_sums,
)
from tests.helpers_task_artifact import copy_task_tools, task_manifest, task_members

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Gap Tester",
        "GIT_AUTHOR_EMAIL": "gap@example.invalid",
        "GIT_COMMITTER_NAME": "Gap Tester",
        "GIT_COMMITTER_EMAIL": "gap@example.invalid",
        "GIT_AUTHOR_DATE": "2026-11-21T12:00:00Z",
        "GIT_COMMITTER_DATE": "2026-11-21T12:00:00Z",
    }
    return subprocess.run(["git", "-C", str(cwd), *args], env=env, capture_output=True, text=True, check=check)


def _gen_rsa3072(dest: Path, prefix: str) -> tuple[Path, Path]:
    dest.mkdir(parents=True, exist_ok=True)
    priv = dest / f"{prefix}.pem"
    pub = dest / f"{prefix}.pub"
    subprocess.run(
        ["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:3072", "-out", str(priv)],
        check=True,
        capture_output=True,
    )
    subprocess.run(["openssl", "pkey", "-in", str(priv), "-pubout", "-out", str(pub)], check=True, capture_output=True)
    return priv, pub


def _make_oci_archive(path: Path, label: str, *, corrupt_diff_id: bool = False, bad_history: bool = False) -> tuple[str, str]:
    """Create a valid single-image OCI archive (gzip layer) and return (manifest_digest, config_digest)."""
    layer_tar_buf = io.BytesIO()
    with tarfile.open(fileobj=layer_tar_buf, mode="w:") as lt:
        data = f"layer-content-{label}\n".encode()
        info = tarfile.TarInfo(name=f"app/{label}.txt")
        info.size = len(data)
        info.mtime = 1700000000
        lt.addfile(info, io.BytesIO(data))
    raw_layer = layer_tar_buf.getvalue()
    diff_id = "sha256:" + hashlib.sha256(raw_layer).hexdigest()
    if corrupt_diff_id:
        diff_id = "sha256:" + "f" * 64

    gz_buf = io.BytesIO()
    with gzip.GzipFile(fileobj=gz_buf, mode="wb", mtime=0) as gz:
        gz.write(raw_layer)
    gz_bytes = gz_buf.getvalue()
    layer_digest = "sha256:" + hashlib.sha256(gz_bytes).hexdigest()

    history = [{"created_by": f"COPY {label}", "empty_layer": False}]
    if bad_history:
        history.append({"created_by": "EXTRA", "empty_layer": False})

    config_obj = {
        "architecture": "amd64",
        "os": "linux",
        "rootfs": {"type": "layers", "diff_ids": [diff_id]},
        "history": history,
    }
    config_raw = json.dumps(config_obj, sort_keys=True).encode("utf-8")
    config_digest = "sha256:" + hashlib.sha256(config_raw).hexdigest()

    manifest_obj = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "config": {
            "mediaType": "application/vnd.oci.image.config.v1+json",
            "digest": config_digest,
            "size": len(config_raw),
        },
        "layers": [
            {
                "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
                "digest": layer_digest,
                "size": len(gz_bytes),
            }
        ],
    }
    manifest_raw = json.dumps(manifest_obj, sort_keys=True).encode("utf-8")
    manifest_digest = "sha256:" + hashlib.sha256(manifest_raw).hexdigest()

    index_raw = json.dumps({
        "schemaVersion": 2,
        "manifests": [
            {
                "mediaType": "application/vnd.oci.image.manifest.v1+json",
                "digest": manifest_digest,
                "size": len(manifest_raw),
            }
        ],
    }).encode("utf-8")
    layout_raw = json.dumps({"imageLayoutVersion": "1.0.0"}).encode("utf-8")

    blobs = {
        "oci-layout": layout_raw,
        "index.json": index_raw,
        f"blobs/sha256/{manifest_digest[7:]}": manifest_raw,
        f"blobs/sha256/{config_digest[7:]}": config_raw,
        f"blobs/sha256/{layer_digest[7:]}": gz_bytes,
    }
    with tarfile.open(path, "w:") as tf:
        for name, content in blobs.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(content)
            info.mtime = 1700000000
            tf.addfile(info, io.BytesIO(content))
    return manifest_digest, config_digest


@pytest.fixture(scope="module")
def keypairs(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    d = tmp_path_factory.mktemp("gap-keys")
    up_priv, up_pub = _gen_rsa3072(d, "upstream")
    gap_priv, gap_pub = _gen_rsa3072(d, "gap")
    return {"up_priv": up_priv, "up_pub": up_pub, "gap_priv": gap_priv, "gap_pub": gap_pub}


def _build_fixture(
    tmp_path: Path, keypairs: dict[str, Path], *, factory_images: bool = False,
    extra_files: dict[str, bytes] | None = None,
) -> dict[str, Path | str]:
    """An upstream base bundle and a GitLab fork remote tagged gap-release-1 on a gap merge.

    factory_images: base app archives have the factory's COPY src/ and scripts/ layers,
    so layer replacement can run. extra_files: more tracked files of the upstream release."""
    remote = tmp_path / "gitlab-remote"
    remote.mkdir()
    _git(remote, "init", "-b", "main")
    copy_task_tools(remote)
    (remote / "scripts/airgap").mkdir(parents=True, exist_ok=True)
    shutil.copy(REPO / "scripts/airgap/bootstrap.sh", remote / "scripts/airgap/bootstrap.sh")
    (remote / "Taskfile.yml").write_text("version: '3'\ntasks:\n  probe:\n    cmds: ['true']\n", encoding="utf-8")
    (remote / "airgap.env.example").write_text("INTERNAL_REGISTRY=example\n", encoding="utf-8")
    (remote / "docs").mkdir(exist_ok=True)
    (remote / "docs/deploy.md").write_text("# Deploy\nbase\n", encoding="utf-8")
    (remote / "charts/mainframe-rag").mkdir(parents=True, exist_ok=True)
    (remote / "charts/mainframe-rag/values.yaml").write_text("replicas: 2\n", encoding="utf-8")
    (remote / "src").mkdir(exist_ok=True)
    (remote / "src/app.py").write_text("X = 1\n", encoding="utf-8")
    (remote / "requirements.lock.txt").write_text("pkg==1.0\n", encoding="utf-8")
    for rel, data in (extra_files or {}).items():
        (remote / rel).parent.mkdir(parents=True, exist_ok=True)
        (remote / rel).write_bytes(data)
    _git(remote, "add", ".")
    _git(remote, "commit", "-m", "Upstream release 1")
    base_sha = _git(remote, "rev-parse", "HEAD").stdout.strip()

    base_dir = tmp_path / "base-bundle-dir"
    base_dir.mkdir()
    shutil.copy(remote / "scripts/airgap/bootstrap.sh", base_dir / "bootstrap.sh")
    _git(remote, "bundle", "create", str(base_dir / "repo.bundle"), "HEAD", "--all")
    (base_dir / "reference-docs.tar.gz").write_bytes(reference_docs_member())
    for m_name, m_bytes in task_members().items():
        (base_dir / m_name).write_bytes(m_bytes)

    qd, qcfg = _make_oci_archive(base_dir / "qdrant-image.tar", "qdrant")
    ood, oocfg = _make_oci_archive(base_dir / "openobserve-image.tar", "openobserve")
    otd, otcfg = _make_oci_archive(base_dir / "otelcol-image.tar", "otelcol")
    if factory_images:
        def _layer(directory: str, role_time: int) -> bytes:
            files = gi.tracked_files(remote, base_sha, directory)
            return gi.tree_layer(gi.layer_entries(
                f"app/{directory}", files, (),
                lambda name: gi.BUILD_TIME + role_time if name == "app" else gi.CONTEXT_TIMES[0] + role_time))

        ingd, ingcfg = gi.make_app_image(base_dir / f"app-ingest-{base_sha}.tar",
                                         src_layer=_layer("src", 0), scripts_layer=_layer("scripts", 0),
                                         workdir="/work")
        agd, agcfg = gi.make_app_image(base_dir / f"app-agent-{base_sha}.tar",
                                       src_layer=_layer("src", 5), scripts_layer=_layer("scripts", 5))
    else:
        ingd, ingcfg = _make_oci_archive(base_dir / f"app-ingest-{base_sha}.tar", "ingest")
        agd, agcfg = _make_oci_archive(base_dir / f"app-agent-{base_sha}.tar", "agent")

    refdocs_sha = sha256_bytes((base_dir / "reference-docs.tar.gz").read_bytes())
    manifest_lines = [
        f"sha: {base_sha}",
        *task_manifest().splitlines(),
        "date: 2026-11-20T00:00:00Z",
        "image_format: oci-archive",
        "qdrant: docker.io/qdrant/qdrant:v1.19.2-unprivileged",
        f"qdrant_digest: {qd}",
        f"qdrant_config_digest: {qcfg}",
        "openobserve: public.ecr.aws/zinclabs/openobserve:v1.1.2",
        f"openobserve_digest: {ood}",
        f"openobserve_config_digest: {oocfg}",
        "otelcol: ghcr.io/open-telemetry/otelcol:0.160.0",
        f"otelcol_digest: {otd}",
        f"otelcol_config_digest: {otcfg}",
        "chart: qdrant-1.19.2",
        "chart_sha256: " + "a" * 64,
        "reference_docs: reference-docs.tar.gz",
        f"reference_docs_sha256: {refdocs_sha}",
        "reference_docs_sets: 0",
        f"ingest: ghcr.io/example/qdrant-pdf-rag-ingest:{base_sha}",
        f"ingest_digest: {ingd}",
        f"ingest_config_digest: {ingcfg}",
        f"agent: ghcr.io/example/qdrant-pdf-rag-agent:{base_sha}",
        f"agent_digest: {agd}",
        f"agent_config_digest: {agcfg}",
        "app_registry: ghcr.io/example",
        "signed: true",
        "origin: upstream",
    ]
    (base_dir / "MANIFEST.txt").write_text("\n".join(manifest_lines) + "\n", encoding="utf-8")
    (base_dir / "PACKING_RECORD.txt").write_text("upstream packing record\n", encoding="utf-8")
    sbom_obj = {
        "generated": "2026-11-20T00:00:00Z",
        "image_sha": base_sha,
        "images": [
            {"name": "qdrant", "ref": "docker.io/qdrant/qdrant:v1.19.2-unprivileged", "digest": qd},
            {"name": "app-ingest", "ref": f"ghcr.io/example/qdrant-pdf-rag-ingest:{base_sha}", "digest": ingd},
            {"name": "app-agent", "ref": f"ghcr.io/example/qdrant-pdf-rag-agent:{base_sha}", "digest": agd},
        ],
    }
    if factory_images:
        sbom_obj["installed_python"] = {
            role: {"archive_sha256": sha256_bytes((base_dir / f"app-{role}-{base_sha}.tar").read_bytes()),
                   "config_sha256": cfg[len("sha256:"):], "lock_sha256": "0" * 64, "packages": {"pkg": "1.0"}}
            for role, cfg in (("agent", agcfg), ("ingest", ingcfg))
        }
    (base_dir / "sbom.json").write_text(json.dumps(sbom_obj, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    (base_dir / "THIRD-PARTY-NOTICES.txt").write_text("notices\n", encoding="utf-8")
    shutil.copy(keypairs["up_pub"], base_dir / "sneakernet-signing.pub")

    members = release._expected_members(base_sha, ())
    sums_lines = [f"{sha256_bytes((base_dir / m).read_bytes())}  {m}" for m in members]
    (base_dir / "SHA256SUMS").write_text("\n".join(sums_lines) + "\n", encoding="utf-8")
    sign_sums(base_dir, keypairs["up_priv"])

    base_tar = tmp_path / f"qdrant-pdf-rag-{base_sha}.tar"
    with tarfile.open(base_tar, "w:") as tf:
        for name in [*members, "SHA256SUMS", "SHA256SUMS.sig"]:
            tf.add(base_dir / name, arcname=name)
    Path(str(base_tar) + ".sha256").write_text(
        f"{sha256_bytes(base_tar.read_bytes())}  {base_tar.name}\n",
        encoding="utf-8",
    )

    (remote / "gap").mkdir(exist_ok=True)
    (remote / "gap/README.md").write_text("# Gap fork\n", encoding="utf-8")
    (remote / "gap/patches.md").write_text("# Gap patches\n", encoding="utf-8")
    _git(remote, "add", "gap")
    _git(remote, "commit", "-m", f"Create gap fork\n\nUpstream-Release: {base_sha}")

    # Create a feature branch with an allowed no-layer chart patch + ledger entry, then merge --no-ff!
    _git(remote, "checkout", "-b", "feat/chart-tuning")
    (remote / "charts/mainframe-rag/values.yaml").write_text("replicas: 3\n", encoding="utf-8")
    _git(remote, "add", "charts/mainframe-rag/values.yaml")
    _git(remote, "commit", "-m", "Tune replicas\n\nGap-Patch: GL#42")
    patch_sha = _git(remote, "rev-parse", "HEAD").stdout.strip()
    (remote / "gap/patches.md").write_text(
        f"# Gap patches\n\n## GL#42 {patch_sha}\n- path: charts/mainframe-rag/values.yaml\n",
        encoding="utf-8",
    )
    _git(remote, "add", "gap/patches.md")
    _git(remote, "commit", "-m", "Record GL#42 in ledger")
    _git(remote, "checkout", "main")
    _git(remote, "merge", "--no-ff", "feat/chart-tuning", "-m", "Merge branch 'feat/chart-tuning' (GL#42)")
    merge_sha = _git(remote, "rev-parse", "HEAD").stdout.strip()
    _git(remote, "tag", "-a", "gap-release-1", "-m", "Gap release 1\n\nGap-Release: GL#42", merge_sha)

    return {
        "remote": remote,
        "base_dir": base_dir,
        "base_tar": base_tar,
        "base_sha": base_sha,
        "merge_sha": merge_sha,
        "patch_sha": patch_sha,
        "session_dir": tmp_path / "empty-session",
    }


def _sign_external_vault_style(sums_path: Path, gap_priv: Path, out_sig: Path) -> None:
    """Simulate workstation Vault transit signing + vault:v1:<b64> conversion."""
    digest = hashlib.sha256(sums_path.read_bytes()).digest()
    raw_sig = subprocess.run(
        [
            "openssl",
            "pkeyutl",
            "-sign",
            "-inkey",
            str(gap_priv),
            "-pkeyopt",
            "digest:sha256",
            "-pkeyopt",
            "rsa_padding_mode:pkcs1",
        ],
        input=digest,
        capture_output=True,
        check=True,
    ).stdout
    vault_str = sign_vault.raw_sig_to_vault(raw_sig, version=1)
    converted = sign_vault.vault_sig_to_raw(vault_str)
    out_sig.write_bytes(converted)


def test_full_end_to_end_classify_pack_vault_sign_assemble_verify_and_bootstrap(
    tmp_path: Path, keypairs: dict[str, Path]
):
    fx = _build_fixture(tmp_path, keypairs)
    remote = Path(fx["remote"])
    base_tar = Path(fx["base_tar"])
    base_sha = str(fx["base_sha"])
    merge_sha = str(fx["merge_sha"])
    work_dir = tmp_path / "work" / "gap-release-1"
    session_dir = Path(fx["session_dir"])

    # 1. Classify
    rc, payload = release.cmd_classify(repo=str(remote), tag="gap-release-1", sha=None, base_sha=base_sha)
    assert rc == 0
    assert payload["all_allowed"] is True
    assert payload["needs_layer_replacement"] is False

    # 2. Pack (unsigned, in bastion)
    packed = release.cmd_pack(
        tag="gap-release-1",
        remote=str(remote),
        base_bundle=base_tar,
        work_dir=work_dir,
        upstream_pub=keypairs["up_pub"],
        gap_pub=keypairs["gap_pub"],
        repo_root=REPO,
        session_dir=session_dir,
        require_gap_rsa3072=True,
    )
    assert packed["sha"] == merge_sha
    assert packed["gap_base"] == base_sha
    assert packed["gap_issue"] == "GL#42"
    assert not (work_dir / "scratch").exists()
    # reference-docs.tar.gz is copied unchanged from base
    assert (work_dir / "out" / "reference-docs.tar.gz").read_bytes() == (
        Path(fx["base_dir"]) / "reference-docs.tar.gz"
    ).read_bytes()

    # 3. External Vault-style signing (outside bastion) + assemble
    sig_file = tmp_path / "workstation-SHA256SUMS.sig"
    _sign_external_vault_style(work_dir / "out" / "SHA256SUMS", keypairs["gap_priv"], sig_file)
    assembled = release.cmd_assemble(
        work_dir=work_dir,
        signature_path=sig_file,
        upstream_pub=keypairs["up_pub"],
        gap_pub=keypairs["gap_pub"],
        repo_root=REPO,
    )
    assert assembled["release_identity"] == packed["release_identity"]
    gap_tar = Path(assembled["tarball"])
    assert gap_tar.is_file() and Path(str(gap_tar) + ".sha256").is_file()

    # 4. Trusted verify (6-step order)
    verified = release.cmd_verify(
        bundle=gap_tar,
        base_bundle=base_tar,
        upstream_pub=keypairs["up_pub"],
        gap_pub=keypairs["gap_pub"],
        repo_root=REPO,
        remote=str(remote),
    )
    assert verified["sha"] == merge_sha
    assert verified["release_identity"] == packed["release_identity"]
    assert verified["changed_upstream_paths"] == ["charts/mainframe-rag/values.yaml"]

    # 5. Unchanged bootstrap.sh accepts the assembled gap bundle with both anchors!
    boot_dir = tmp_path / "boot"
    boot_dir.mkdir()
    with tarfile.open(gap_tar, "r:") as tf:
        tf.extractall(boot_dir, filter="data")
    boot_env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "SNEAKERNET_TRUSTED_PUB": str(keypairs["up_pub"]),
        "SNEAKERNET_GAP_TRUSTED_PUB": str(keypairs["gap_pub"]),
    }
    proc = subprocess.run(["sh", "bootstrap.sh"], cwd=boot_dir, env=boot_env, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert (boot_dir / "qdrant-pdf-rag" / "charts/mainframe-rag/values.yaml").read_text() == "replicas: 3\n"


def test_crash_recovery_rerun_converges_to_identical_release_identity(tmp_path: Path, keypairs: dict[str, Path]):
    fx = _build_fixture(tmp_path, keypairs)
    work_dir = tmp_path / "work" / "crash"
    kwargs = {
        "tag": "gap-release-1",
        "remote": str(fx["remote"]),
        "base_bundle": Path(fx["base_tar"]),
        "work_dir": work_dir,
        "upstream_pub": keypairs["up_pub"],
        "gap_pub": keypairs["gap_pub"],
        "repo_root": REPO,
        "session_dir": Path(fx["session_dir"]),
    }
    first = release.cmd_pack(**kwargs)
    # Simulate a mid-pack crash: remove half the written members and leave a partial dir.
    for victim in ("MANIFEST.txt", "PACKING_RECORD.txt", "sbom.json", "SHA256SUMS", "qdrant-image.tar"):
        (work_dir / "out" / victim).unlink()
    (work_dir / "out.partial").mkdir(exist_ok=True)
    (work_dir / "out.partial" / "leftover.tmp").write_text("partial\n", encoding="utf-8")
    (work_dir / "scratch" / "base-bundle").mkdir(parents=True)

    second = release.cmd_pack(**kwargs)
    assert second["release_identity"] == first["release_identity"]
    assert not (work_dir / "out.partial").exists()
    assert not (work_dir / "scratch").exists()


def test_two_separate_packs_with_different_repo_bundle_bytes_both_pass_verify(
    tmp_path: Path, keypairs: dict[str, Path]
):
    fx = _build_fixture(tmp_path, keypairs)
    base_tar = Path(fx["base_tar"])
    merge_sha = str(fx["merge_sha"])
    tarballs: list[Path] = []
    bundle_hashes: list[str] = []

    for idx in (1, 2):
        work_dir = tmp_path / f"work-{idx}"
        release.cmd_pack(
            tag="gap-release-1",
            remote=str(fx["remote"]),
            base_bundle=base_tar,
            work_dir=work_dir,
            upstream_pub=keypairs["up_pub"],
            gap_pub=keypairs["gap_pub"],
            repo_root=REPO,
            session_dir=Path(fx["session_dir"]),
        )
        if idx == 2:
            # A different valid pack encoding (compression level 0) of the same commit history.
            alt_bare = tmp_path / "alt-bare.git"
            alt_bare.mkdir()
            _git(alt_bare, "init", "--bare", "-q")
            _git(alt_bare, "fetch", "-q", "--no-tags", str(fx["remote"]), f"{merge_sha}:refs/heads/_p")
            _git(alt_bare, "update-ref", "HEAD", merge_sha)
            _git(alt_bare, "update-ref", "-d", "refs/heads/_p")
            _git(alt_bare, "-c", "pack.compression=0", "bundle", "create", str(work_dir / "out" / "repo.bundle"), "HEAD")
            members = release._expected_members(merge_sha, ())
            sums_bytes = release._format_sha256sums(work_dir / "out", members)
            (work_dir / "out" / "SHA256SUMS").write_bytes(sums_bytes)
            new_id = release._sha256_bytes(sums_bytes)
            req = work_dir / "request.txt"
            req.write_text(
                "\n".join(
                    f"release_identity={new_id}" if line.startswith("release_identity=") else line
                    for line in req.read_text().splitlines()
                ) + "\n",
                encoding="utf-8",
            )
        bundle_hashes.append(sha256_bytes((work_dir / "out" / "repo.bundle").read_bytes()))
        sig = tmp_path / f"sig-{idx}"
        _sign_external_vault_style(work_dir / "out" / "SHA256SUMS", keypairs["gap_priv"], sig)
        asm = release.cmd_assemble(
            work_dir=work_dir,
            signature_path=sig,
            upstream_pub=keypairs["up_pub"],
            gap_pub=keypairs["gap_pub"],
            repo_root=REPO,
        )
        tarballs.append(Path(asm["tarball"]))

    assert bundle_hashes[0] != bundle_hashes[1]
    for tb in tarballs:
        res = release.cmd_verify(
            bundle=tb,
            base_bundle=base_tar,
            upstream_pub=keypairs["up_pub"],
            gap_pub=keypairs["gap_pub"],
            repo_root=REPO,
        )
        assert res["sha"] == merge_sha


def test_pack_refuses_bastion_session_credentials_and_succeeds_once_cleared(tmp_path: Path):
    session_dir = tmp_path / "session"
    priv_dir = session_dir / "private"
    priv_dir.mkdir(parents=True)

    (priv_dir / "kubeconfig").write_text("apiVersion: v1\n", encoding="utf-8")
    with pytest.raises(release.ReleaseStop, match="kubeconfig"):
        release.check_pack_session(session_dir, env={})
    (priv_dir / "kubeconfig").unlink()

    (priv_dir / "auth.json").write_text("{}\n", encoding="utf-8")
    with pytest.raises(release.ReleaseStop, match="auth.json"):
        release.check_pack_session(session_dir, env={})
    (priv_dir / "auth.json").unlink()

    with pytest.raises(release.ReleaseStop, match="never holds a signing key"):
        release.check_pack_session(session_dir, env={"SNEAKERNET_SIGNING_KEY": "/tmp/key.pem"})

    release.check_pack_session(session_dir, env={})


def test_tag_binding_merge_commit_allowlist_and_ledger_refusals(tmp_path: Path, keypairs: dict[str, Path]):
    fx = _build_fixture(tmp_path, keypairs)
    remote = Path(fx["remote"])
    base_tar = Path(fx["base_tar"])
    merge_sha = str(fx["merge_sha"])
    patch_sha = str(fx["patch_sha"])
    session_dir = Path(fx["session_dir"])

    def _pack(tag: str, wd: Path) -> dict[str, str]:
        return release.cmd_pack(
            tag=tag,
            remote=str(remote),
            base_bundle=base_tar,
            work_dir=wd,
            upstream_pub=keypairs["up_pub"],
            gap_pub=keypairs["gap_pub"],
            repo_root=REPO,
            session_dir=session_dir,
        )

    _git(remote, "tag", "gap-light", merge_sha)
    with pytest.raises(release.ReleaseStop, match="annotated tag"):
        _pack("gap-light", tmp_path / "w-light")

    _git(remote, "tag", "-a", "gap-no-issue", "-m", "missing trailer", merge_sha)
    with pytest.raises(release.ReleaseStop, match="Gap-Release: GL#"):
        _pack("gap-no-issue", tmp_path / "w-no-issue")

    # An interior branch commit (not on the origin/main first-parent chain) is refused.
    _git(remote, "tag", "-a", "gap-interior", "-m", "Gap-Release: GL#42", patch_sha)
    with pytest.raises(release.ReleaseStop, match="first-parent chain"):
        _pack("gap-interior", tmp_path / "w-interior")

    (remote / "gap/README.md").write_text("# Direct edit\n", encoding="utf-8")
    _git(remote, "add", "gap/README.md")
    _git(remote, "commit", "-m", "Direct non-merge commit on main")
    direct_sha = _git(remote, "rev-parse", "HEAD").stdout.strip()
    _git(remote, "tag", "-a", "gap-non-merge", "-m", "Gap-Release: GL#43", direct_sha)
    with pytest.raises(release.ReleaseStop, match="not a merge commit"):
        _pack("gap-non-merge", tmp_path / "w-non-merge")

    _git(remote, "checkout", "-b", "feat/bad-lock")
    (remote / "requirements.lock.txt").write_text("pkg==2.0\n", encoding="utf-8")
    _git(remote, "add", "requirements.lock.txt")
    _git(remote, "commit", "-m", "Bump lock")
    _git(remote, "checkout", "main")
    _git(remote, "merge", "--no-ff", "feat/bad-lock", "-m", "Merge bad lock")
    bad_lock_sha = _git(remote, "rev-parse", "HEAD").stdout.strip()
    _git(remote, "tag", "-a", "gap-bad-lock", "-m", "Gap-Release: GL#44", bad_lock_sha)
    with pytest.raises(release.ReleaseStop) as exc:
        _pack("gap-bad-lock", tmp_path / "w-bad-lock")
    assert str(exc.value) == allowlist.REFUSAL_MESSAGE

    # A src/ change needs layer replacement, and these base app archives (one layer,
    # no COPY src/ step) are not factory-shaped, so the layer tool refuses them before
    # anything is written.
    _git(remote, "reset", "--hard", merge_sha)
    _git(remote, "checkout", "-b", "feat/src-change")
    (remote / "src/app.py").write_text("X = 2\n", encoding="utf-8")
    _git(remote, "add", "src/app.py")
    _git(remote, "commit", "-m", "Edit src\n\nGap-Patch: GL#45")
    src_patch = _git(remote, "rev-parse", "HEAD").stdout.strip()
    ledger = (remote / "gap/patches.md").read_text(encoding="utf-8")
    (remote / "gap/patches.md").write_text(ledger + f"\n## GL#45 {src_patch}\n- path: src/app.py\n", encoding="utf-8")
    _git(remote, "add", "gap/patches.md")
    _git(remote, "commit", "-m", "Record GL#45 in ledger")
    _git(remote, "checkout", "main")
    _git(remote, "merge", "--no-ff", "feat/src-change", "-m", "Merge src change")
    src_sha = _git(remote, "rev-parse", "HEAD").stdout.strip()
    _git(remote, "tag", "-a", "gap-src", "-m", "Gap-Release: GL#45", src_sha)
    with pytest.raises(release.ReleaseStop, match="exactly one layer for each COPY step"):
        _pack("gap-src", tmp_path / "w-src")
    assert not (tmp_path / "w-src" / "out").exists()

    # An unledgered upstream-owned change (no gap/patches.md entry) is refused.
    _git(remote, "reset", "--hard", merge_sha)
    _git(remote, "checkout", "-b", "feat/unledgered")
    (remote / "docs/deploy.md").write_text("# Deploy\nchanged\n", encoding="utf-8")
    _git(remote, "add", "docs/deploy.md")
    _git(remote, "commit", "-m", "Edit docs without ledger")
    _git(remote, "checkout", "main")
    _git(remote, "merge", "--no-ff", "feat/unledgered", "-m", "Merge unledgered")
    unled_sha = _git(remote, "rev-parse", "HEAD").stdout.strip()
    _git(remote, "tag", "-a", "gap-unled", "-m", "Gap-Release: GL#46", unled_sha)
    with pytest.raises(release.ReleaseStop, match="gap/patches.md"):
        _pack("gap-unled", tmp_path / "w-unled")

    # The next ordinary pack of the valid tag succeeds.
    _git(remote, "reset", "--hard", merge_sha)
    ok = _pack("gap-release-1", tmp_path / "w-ok")
    assert ok["sha"] == merge_sha

    # A tag moved on the remote (to another merge on main) is refused in the work
    # directory that pinned the first sha.
    _git(remote, "checkout", "-b", "feat/site-note")
    (remote / "gap/README.md").write_text("# Gap fork\nsite note\n", encoding="utf-8")
    _git(remote, "add", "gap/README.md")
    _git(remote, "commit", "-m", "Site note")
    _git(remote, "checkout", "main")
    _git(remote, "merge", "--no-ff", "feat/site-note", "-m", "Merge site note")
    moved_sha = _git(remote, "rev-parse", "HEAD").stdout.strip()
    _git(remote, "tag", "-f", "-a", "gap-release-1", "-m", "Gap release 1\n\nGap-Release: GL#42", moved_sha)
    with pytest.raises(release.ReleaseStop, match="moved"):
        _pack("gap-release-1", tmp_path / "w-ok")
    assert (tmp_path / "w-ok" / "request.txt").read_text().count(f"sha={merge_sha}") == 1

    # A work directory belongs to one tag.
    _git(remote, "tag", "-a", "gap-release-2", "-m", "Gap release 2\n\nGap-Release: GL#47", moved_sha)
    with pytest.raises(release.ReleaseStop, match="one work directory per tag"):
        _pack("gap-release-2", tmp_path / "w-ok")

    # The next ordinary pack, in a fresh work directory, packs the commit the tag names now.
    assert _pack("gap-release-1", tmp_path / "w-moved")["sha"] == moved_sha
    assert _pack("gap-release-2", tmp_path / "w-two")["sha"] == moved_sha


def test_verify_tamper_and_bundle_identity_refusals(tmp_path: Path, keypairs: dict[str, Path]):
    fx = _build_fixture(tmp_path, keypairs)
    base_tar = Path(fx["base_tar"])
    merge_sha = str(fx["merge_sha"])
    work_dir = tmp_path / "work-base"
    release.cmd_pack(
        tag="gap-release-1",
        remote=str(fx["remote"]),
        base_bundle=base_tar,
        work_dir=work_dir,
        upstream_pub=keypairs["up_pub"],
        gap_pub=keypairs["gap_pub"],
        repo_root=REPO,
        session_dir=Path(fx["session_dir"]),
    )

    def _resign_dir(d: Path, *, key: Path | None = None, pss: bool = False) -> None:
        members = release._expected_members(merge_sha, ())
        sums_bytes = release._format_sha256sums(d, members)
        (d / "SHA256SUMS").write_bytes(sums_bytes)
        priv = key or keypairs["gap_priv"]
        if pss:
            digest = hashlib.sha256(sums_bytes).digest()
            sig = subprocess.run(
                [
                    "openssl", "pkeyutl", "-sign", "-inkey", str(priv),
                    "-pkeyopt", "digest:sha256", "-pkeyopt", "rsa_padding_mode:pss",
                    "-pkeyopt", "rsa_pss_saltlen:digest",
                ],
                input=digest,
                capture_output=True,
                check=True,
            ).stdout
            (d / "SHA256SUMS.sig").write_bytes(sig)
        else:
            _sign_external_vault_style(d / "SHA256SUMS", priv, d / "SHA256SUMS.sig")

    def _clone_out(name: str) -> Path:
        dst = tmp_path / name
        shutil.copytree(work_dir / "out", dst)
        _resign_dir(dst)
        return dst

    # Control: untouched signed dir verifies cleanly
    valid = _clone_out("valid")
    assert release.cmd_verify(
        bundle=valid, base_bundle=base_tar,
        upstream_pub=keypairs["up_pub"], gap_pub=keypairs["gap_pub"], repo_root=REPO,
    )["sha"] == merge_sha

    d_pss = _clone_out("tamper-pss")
    _resign_dir(d_pss, pss=True)
    with pytest.raises(release.ReleaseStop, match="PSS padding"):
        release.cmd_verify(bundle=d_pss, base_bundle=base_tar, upstream_pub=keypairs["up_pub"], gap_pub=keypairs["gap_pub"], repo_root=REPO)

    d_up = _clone_out("tamper-up-key")
    _resign_dir(d_up, key=keypairs["up_priv"])
    with pytest.raises(release.ReleaseStop, match="verification failed"):
        release.cmd_verify(bundle=d_up, base_bundle=base_tar, upstream_pub=keypairs["up_pub"], gap_pub=keypairs["gap_pub"], repo_root=REPO)

    # What the release reader refuses reaches this tool's own lines: a second sha line
    # (the last one used to win) and a list with carriage returns.
    d_sha = _clone_out("tamper-second-sha")
    with (d_sha / "MANIFEST.txt").open("a", encoding="utf-8") as handle:
        handle.write(f"sha: {merge_sha}\n")
    _resign_dir(d_sha)
    with pytest.raises(release.ReleaseStop) as second_sha:
        release.cmd_verify(bundle=d_sha, base_bundle=base_tar, upstream_pub=keypairs["up_pub"], gap_pub=keypairs["gap_pub"], repo_root=REPO)
    assert str(second_sha.value) == "STOP: MANIFEST.txt sha is not a 40-hex commit SHA"

    # A signed MANIFEST value with a carriage return and more text is a malformed line again.
    d_cr = _clone_out("tamper-value-carriage-return")
    with (d_cr / "MANIFEST.txt").open("ab") as handle:
        handle.write(b"note: a\rjunk\n")
    _resign_dir(d_cr)
    with pytest.raises(release.ReleaseStop) as value_cr:
        release.cmd_verify(bundle=d_cr, base_bundle=base_tar, upstream_pub=keypairs["up_pub"], gap_pub=keypairs["gap_pub"], repo_root=REPO)
    assert str(value_cr.value) == "STOP: MANIFEST.txt contains a malformed line"

    d_crlf = _clone_out("tamper-crlf-list")
    (d_crlf / "SHA256SUMS").write_bytes((d_crlf / "SHA256SUMS").read_bytes().replace(b"\n", b"\r\n"))
    _sign_external_vault_style(d_crlf / "SHA256SUMS", keypairs["gap_priv"], d_crlf / "SHA256SUMS.sig")
    with pytest.raises(release.ReleaseStop) as crlf_list:
        release.cmd_verify(bundle=d_crlf, base_bundle=base_tar, upstream_pub=keypairs["up_pub"], gap_pub=keypairs["gap_pub"], repo_root=REPO)
    assert str(crlf_list.value) == "STOP: SHA256SUMS contains a malformed line"

    d_ref = _clone_out("tamper-refdocs")
    (d_ref / "reference-docs.tar.gz").write_bytes(b"tampered-docs")
    _resign_dir(d_ref)
    with pytest.raises(release.ReleaseStop, match="reference-docs.tar.gz differs from verified base"):
        release.cmd_verify(bundle=d_ref, base_bundle=base_tar, upstream_pub=keypairs["up_pub"], gap_pub=keypairs["gap_pub"], repo_root=REPO)

    d_tree = _clone_out("tamper-tree")
    m = (d_tree / "MANIFEST.txt").read_text()
    old_tree = next(line.split(": ")[1] for line in m.splitlines() if line.startswith("gap_tree: "))
    (d_tree / "MANIFEST.txt").write_text(m.replace(f"gap_tree: {old_tree}", f"gap_tree: {'0' * 40}"))
    _resign_dir(d_tree)
    with pytest.raises(release.ReleaseStop, match="gap_tree"):
        release.cmd_verify(bundle=d_tree, base_bundle=base_tar, upstream_pub=keypairs["up_pub"], gap_pub=keypairs["gap_pub"], repo_root=REPO)

    d_extra_ref = _clone_out("tamper-extra-ref")
    _git(Path(fx["remote"]), "bundle", "create", str(d_extra_ref / "repo.bundle"), "HEAD", "--all")
    _resign_dir(d_extra_ref)
    with pytest.raises(release.ReleaseStop, match="only HEAD"):
        release.cmd_verify(bundle=d_extra_ref, base_bundle=base_tar, upstream_pub=keypairs["up_pub"], gap_pub=keypairs["gap_pub"], repo_root=REPO)

    # A gap MANIFEST missing one gap field is refused even when signed.
    d_field = _clone_out("tamper-missing-field")
    m = (d_field / "MANIFEST.txt").read_text()
    (d_field / "MANIFEST.txt").write_text("".join(
        line for line in m.splitlines(keepends=True) if not line.startswith("gap_issue: ")))
    _resign_dir(d_field)
    with pytest.raises(release.ReleaseStop, match="missing or duplicates gap_issue"):
        release.cmd_verify(bundle=d_field, base_bundle=base_tar, upstream_pub=keypairs["up_pub"], gap_pub=keypairs["gap_pub"], repo_root=REPO)

    # An upstream bundle offered as the gap candidate is refused: it does not
    # verify with the gap anchor (its key is the upstream one).
    with pytest.raises(release.ReleaseStop, match="does not match the release trust anchor for origin: gap"):
        release.cmd_verify(bundle=base_tar, base_bundle=base_tar, upstream_pub=keypairs["up_pub"], gap_pub=keypairs["gap_pub"], repo_root=REPO)

    # A repo.bundle with a smuggled unreachable object is refused.
    d_unreach = _clone_out("tamper-unreachable")
    smuggle = tmp_path / "smuggle.git"
    smuggle.mkdir()
    _git(smuggle, "init", "--bare", "-q")
    _git(smuggle, "fetch", "-q", "--no-tags", str(fx["remote"]), f"{merge_sha}:refs/heads/_p")
    _git(smuggle, "update-ref", "HEAD", merge_sha)
    _git(smuggle, "update-ref", "-d", "refs/heads/_p")
    # Write a stray blob and pack all objects (including the unreachable blob) into a custom bundle.
    blob_oid = subprocess.run(
        ["git", "-C", str(smuggle), "hash-object", "-w", "--stdin"],
        input=b"smuggled-unreachable-payload\n",
        capture_output=True,
        check=True,
    ).stdout.decode().strip()
    reach_oids = _git(smuggle, "rev-list", "--objects", merge_sha).stdout.splitlines()
    all_oids = [line.split()[0] for line in reach_oids] + [blob_oid]
    pack_bytes = subprocess.run(
        ["git", "-C", str(smuggle), "pack-objects", "--stdout", "-q"],
        input=("\n".join(all_oids) + "\n").encode(),
        capture_output=True,
        check=True,
    ).stdout
    (d_unreach / "repo.bundle").write_bytes(f"# v2 git bundle\n{merge_sha} HEAD\n\n".encode() + pack_bytes)
    _resign_dir(d_unreach)
    with pytest.raises(release.ReleaseStop, match="unreachable objects"):
        release.cmd_verify(bundle=d_unreach, base_bundle=base_tar, upstream_pub=keypairs["up_pub"], gap_pub=keypairs["gap_pub"], repo_root=REPO)


def test_inconsistent_oci_archive_is_refused(tmp_path: Path):
    bad_diff = tmp_path / "bad-diff.tar"
    _make_oci_archive(bad_diff, "agent", corrupt_diff_id=True)
    with pytest.raises(release.ReleaseStop, match="diff_id"):
        release.verify_oci_archive_consistency(bad_diff)

    bad_hist = tmp_path / "bad-hist.tar"
    _make_oci_archive(bad_hist, "agent", bad_history=True)
    with pytest.raises(release.ReleaseStop, match="history"):
        release.verify_oci_archive_consistency(bad_hist)


def test_release_sh_cli_contracts(tmp_path: Path, keypairs: dict[str, Path]):
    """CLI contracts for scripts/gap/release.sh: bastion never signs, unverified checkout refused."""
    proc_sign = subprocess.run(
        ["sh", str(REPO / "scripts/gap/release.sh"), "sign"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_sign.returncode == 1
    assert "STOP: signing never runs in the bastion" in proc_sign.stderr

    # `release.sh verify` refuses an unverified checkout without CI_REHEARSAL opt-out
    fx = _build_fixture(tmp_path, keypairs)
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "SNEAKERNET_TRUSTED_PUB": str(keypairs["up_pub"]),
        "SNEAKERNET_GAP_TRUSTED_PUB": str(keypairs["gap_pub"]),
    }
    proc_unver = subprocess.run(
        [
            "sh", str(REPO / "scripts/gap/release.sh"), "verify",
            "--bundle", str(fx["base_tar"]),
            "--base-bundle", str(fx["base_tar"]),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_unver.returncode == 1
    assert "executing workspace is not a verified signed release" in proc_unver.stderr

    # `release.sh classify` works via python3 -I.
    proc_cls = subprocess.run(
        [
            "sh", str(REPO / "scripts/gap/release.sh"), "classify",
            "--repo", str(fx["remote"]),
            "--tag", "gap-release-1",
            "--base-sha", str(fx["base_sha"]),
            "--json",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_cls.returncode == 0, proc_cls.stderr
    assert json.loads(proc_cls.stdout)["all_allowed"] is True


def test_one_release_identity_per_tag_refuses_a_second_signed_bundle(tmp_path: Path, keypairs: dict[str, Path]):
    """Write-once: once a tag's SHA256SUMS is signed, a different
    SHA256SUMS for that tag (here a second, differently encoded repo.bundle of
    the same commit) is refused; the signed release stays assemblable."""
    fx = _build_fixture(tmp_path, keypairs)
    merge_sha = str(fx["merge_sha"])
    work_dir = tmp_path / "work"
    release.cmd_pack(
        tag="gap-release-1", remote=str(fx["remote"]), base_bundle=Path(fx["base_tar"]), work_dir=work_dir,
        upstream_pub=keypairs["up_pub"], gap_pub=keypairs["gap_pub"], repo_root=REPO,
        session_dir=Path(fx["session_dir"]),
    )
    first_sig = tmp_path / "first.sig"
    _sign_external_vault_style(work_dir / "out" / "SHA256SUMS", keypairs["gap_priv"], first_sig)
    first = release.cmd_assemble(work_dir=work_dir, signature_path=first_sig, upstream_pub=keypairs["up_pub"],
                                 gap_pub=keypairs["gap_pub"], repo_root=REPO)
    kept = tmp_path / "kept-out"
    shutil.copytree(work_dir / "out", kept)

    # A second encoding of the same history gives a different SHA256SUMS.
    alt = tmp_path / "alt.git"
    alt.mkdir()
    _git(alt, "init", "--bare", "-q")
    _git(alt, "fetch", "-q", "--no-tags", str(fx["remote"]), f"{merge_sha}:refs/heads/_p")
    _git(alt, "update-ref", "HEAD", merge_sha)
    _git(alt, "update-ref", "-d", "refs/heads/_p")
    (work_dir / "out" / "SHA256SUMS.sig").unlink()
    _git(alt, "-c", "pack.compression=0", "bundle", "create", str(work_dir / "out" / "repo.bundle"), "HEAD")
    sums = release._format_sha256sums(work_dir / "out", release._expected_members(merge_sha, ()))
    (work_dir / "out" / "SHA256SUMS").write_bytes(sums)
    second_id = release._sha256_bytes(sums)
    assert second_id != first["release_identity"]
    req = work_dir / "request.txt"
    req.write_text(req.read_text().replace(first["release_identity"], second_id), encoding="utf-8")
    second_sig = tmp_path / "second.sig"
    _sign_external_vault_style(work_dir / "out" / "SHA256SUMS", keypairs["gap_priv"], second_sig)
    with pytest.raises(release.ReleaseStop, match="already signed for this tag"):
        release.cmd_assemble(work_dir=work_dir, signature_path=second_sig, upstream_pub=keypairs["up_pub"],
                             gap_pub=keypairs["gap_pub"], repo_root=REPO)
    assert (work_dir / "signed.sha256").read_text().strip() == first["release_identity"]
    assert not (work_dir / "out" / "SHA256SUMS.sig").exists()

    # The next ordinary run with the signed members assembles the same release again.
    shutil.rmtree(work_dir / "out")
    shutil.copytree(kept, work_dir / "out")
    req.write_text(req.read_text().replace(second_id, first["release_identity"]), encoding="utf-8")
    again = release.cmd_assemble(work_dir=work_dir, signature_path=first_sig, upstream_pub=keypairs["up_pub"],
                                 gap_pub=keypairs["gap_pub"], repo_root=REPO)
    assert again["release_identity"] == first["release_identity"]
    assert again["tarball_sha256"] == first["tarball_sha256"]


def test_vendored_subchart_in_candidate_is_refused_by_pack_and_by_verify(
    tmp_path: Path, keypairs: dict[str, Path], monkeypatch: pytest.MonkeyPatch
):
    """A ledgered .tgz under charts/mainframe-rag/charts/ is refused by pack,
    and verify refuses a signed bundle whose repo.bundle carries one."""
    fx = _build_fixture(tmp_path, keypairs)
    remote = Path(fx["remote"])
    base_tar = Path(fx["base_tar"])
    _git(remote, "checkout", "-b", "feat/subchart")
    (remote / "charts/mainframe-rag/charts").mkdir()
    (remote / "charts/mainframe-rag/charts/thirdparty-1.0.0.tgz").write_bytes(b"not-a-real-chart")
    _git(remote, "add", "charts/mainframe-rag/charts/thirdparty-1.0.0.tgz")
    _git(remote, "commit", "-m", "Vendor subchart\n\nGap-Patch: GL#50")
    patch_sha = _git(remote, "rev-parse", "HEAD").stdout.strip()
    ledger = (remote / "gap/patches.md").read_text(encoding="utf-8")
    (remote / "gap/patches.md").write_text(
        ledger + f"\n## GL#50 {patch_sha}\n- path: charts/mainframe-rag/charts/thirdparty-1.0.0.tgz\n",
        encoding="utf-8",
    )
    _git(remote, "add", "gap/patches.md")
    _git(remote, "commit", "-m", "Record GL#50 in ledger")
    _git(remote, "checkout", "main")
    _git(remote, "merge", "--no-ff", "feat/subchart", "-m", "Merge subchart (GL#50)")
    sha = _git(remote, "rev-parse", "HEAD").stdout.strip()
    _git(remote, "tag", "-a", "gap-subchart", "-m", "Gap-Release: GL#50", sha)

    def _pack(wd: Path) -> dict[str, str]:
        return release.cmd_pack(
            tag="gap-subchart",
            remote=str(remote),
            base_bundle=base_tar,
            work_dir=wd,
            upstream_pub=keypairs["up_pub"],
            gap_pub=keypairs["gap_pub"],
            repo_root=REPO,
            session_dir=Path(fx["session_dir"]),
        )

    with pytest.raises(release.ReleaseStop) as exc:
        _pack(tmp_path / "w-refused")
    assert str(exc.value) == allowlist.REFUSAL_MESSAGE

    # Force a bundle through pack as a weaker allow-list would have, then verify
    # it under the real allow-list: verify must refuse on its own.
    real = allowlist.classify_paths
    monkeypatch.setattr(allowlist, "classify_paths", lambda paths: real(["docs/deploy.md"]))
    work_dir = tmp_path / "w-forced"
    _pack(work_dir)
    monkeypatch.setattr(allowlist, "classify_paths", real)
    out = work_dir / "out"
    (out / "SHA256SUMS").write_bytes(release._format_sha256sums(out, release._expected_members(sha, ())))
    _sign_external_vault_style(out / "SHA256SUMS", keypairs["gap_priv"], out / "SHA256SUMS.sig")
    with pytest.raises(release.ReleaseStop) as exc:
        release.cmd_verify(
            bundle=out, base_bundle=base_tar,
            upstream_pub=keypairs["up_pub"], gap_pub=keypairs["gap_pub"], repo_root=REPO,
        )
    assert str(exc.value) == allowlist.REFUSAL_MESSAGE


def _installed_release(root: Path, up_priv: Path) -> Path:
    """A verified signed release workspace as bootstrap leaves it: a git checkout
    of the release scripts whose HEAD equals the signed dist/MANIFEST.txt sha."""
    from tests.helpers_airgap import write_signed_manifest

    for rel in ("scripts/airgap/common.sh", "scripts/airgap/image_manifest.py",
                "scripts/airgap/release_facts.py", "scripts/gap/release.sh",
                "scripts/gap/release.py", "scripts/gap/allowlist.py", "scripts/gap/sign_vault.py",
                "scripts/gap/image_layers.py"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO / rel, root / rel)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "installed release")
    head = _git(root, "rev-parse", "HEAD").stdout.strip()
    write_signed_manifest(root / "dist", f"sha: {head}\n", key=up_priv)
    return root


def test_release_sh_verify_runs_from_a_verified_installed_release_only(tmp_path: Path, keypairs: dict[str, Path]):
    """release.sh runs the release guard on its own
    workspace first, from any working directory; an edited installed release
    is refused before release.py runs, and the restored one verifies again."""
    fx = _build_fixture(tmp_path, keypairs)
    work_dir = tmp_path / "work"
    release.cmd_pack(
        tag="gap-release-1", remote=str(fx["remote"]), base_bundle=Path(fx["base_tar"]), work_dir=work_dir,
        upstream_pub=keypairs["up_pub"], gap_pub=keypairs["gap_pub"], repo_root=REPO,
        session_dir=Path(fx["session_dir"]),
    )
    sig = tmp_path / "SHA256SUMS.sig"
    _sign_external_vault_style(work_dir / "out" / "SHA256SUMS", keypairs["gap_priv"], sig)
    gap_tar = Path(release.cmd_assemble(work_dir=work_dir, signature_path=sig, upstream_pub=keypairs["up_pub"],
                                        gap_pub=keypairs["gap_pub"], repo_root=REPO)["tarball"])
    installed = _installed_release(tmp_path / "installed", keypairs["up_priv"])
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path),
           "SNEAKERNET_TRUSTED_PUB": str(keypairs["up_pub"]),
           "SNEAKERNET_GAP_TRUSTED_PUB": str(keypairs["gap_pub"])}

    def verify() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["sh", str(installed / "scripts/gap/release.sh"), "verify",
             "--bundle", str(gap_tar), "--base-bundle", str(fx["base_tar"])],
            env=env, cwd=tmp_path, capture_output=True, text=True, check=False,
        )

    ok = verify()
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert f"VERIFIED {fx['merge_sha']} " in ok.stdout

    with (installed / "scripts/gap/release.py").open("a", encoding="utf-8") as fh:
        fh.write("\n# edited after install\n")
    edited = verify()
    assert edited.returncode == 1
    assert "executing workspace is not a verified signed release" in edited.stderr
    assert "VERIFIED" not in edited.stdout

    _git(installed, "checkout", "--", "scripts/gap/release.py")
    assert verify().returncode == 0


# --- rehearse-check: the target the deploy will use ----------
#
# Each workspace is a bare tree holding a copy of the shipped common.sh and an
# untracked airgap.env, so the check resolves NAMESPACE, INTERNAL_REGISTRY, KC
# and the kube context through the deploy's own code. The fake kubectl answers
# `config current-context` from a file and lists objects per namespace, logging
# every namespace it is asked about.

_FAKE_KUBECTL = """#!/bin/sh
ctx=${KUBECONFIG:-$FAKE_KUBE_CTX}
if [ "$1" = config ] && [ "$2" = current-context ]; then
    [ -s "$ctx" ] || exit 1
    cat "$ctx"
    exit 0
fi
printf '%s %s %s\n' "$2" "$4" "$(cat "$ctx")" >> "$FAKE_KUBE_LOG"
if [ -n "${FAKE_KUBE_RAW:-}" ]; then
    cat "$FAKE_KUBE_RAW"
    exit 0
fi
if [ -f "$FAKE_KUBE_DIR/$2.json" ]; then cat "$FAKE_KUBE_DIR/$2.json"; else echo '{"items": []}'; fi
"""
_DIGEST_A = "sha256:" + "a" * 64
_DIGEST_C = "sha256:" + "c" * 64
LIVE_NS, REH_NS = "mfr-prod", "mfr-reh"
LIVE_REG, REH_REG = "reg.example/mfr", "reg.example/mfr-reh"
CTX = "mfr/api-site-example:6443/operator"


class RehearsalSites:
    """An installed (live) workspace, a rehearsal workspace and a fake cluster."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.bin = root / "bin"
        self.bin.mkdir()
        self.kubectl = self.bin / "kubectl"
        self.kubectl.write_text(_FAKE_KUBECTL, encoding="utf-8")
        self.kubectl.chmod(0o755)
        self.ctx = root / "context"
        self.ctx.write_text(CTX + "\n", encoding="utf-8")
        self.kube_dir = root / "cluster"
        self.kube_dir.mkdir()
        self.log = root / "kubectl.log"
        self.installed = self.workspace("installed", NAMESPACE=LIVE_NS, INTERNAL_REGISTRY=LIVE_REG)
        self.rehearsal = self.workspace("rehearsal", NAMESPACE=REH_NS, INTERNAL_REGISTRY=REH_REG)
        self.candidate = root / "cand-MANIFEST.txt"
        self.inst_manifest = root / "inst-MANIFEST.txt"
        self.inst_manifest.write_text(f"qdrant_digest: {_DIGEST_A}\n", encoding="utf-8")
        self.candidate.write_text(f"qdrant_digest: {_DIGEST_A}\n", encoding="utf-8")
        self.env: dict[str, str] = {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "HOME": str(root),
            "FAKE_KUBE_CTX": str(self.ctx),
            "FAKE_KUBE_DIR": str(self.kube_dir),
            "FAKE_KUBE_LOG": str(self.log),
        }

    def workspace(self, name: str, **values: str) -> Path:
        ws = self.root / name
        (ws / "scripts" / "airgap").mkdir(parents=True)
        shutil.copy2(REPO / "scripts/airgap/common.sh", ws / "scripts/airgap/common.sh")
        self.write_env(ws, **values)
        return ws

    def write_env(self, ws: Path, **values: str) -> None:
        values.setdefault("KC", str(self.kubectl))
        (ws / "airgap.env").write_text(
            "".join(f"{k}='{v}'\n" for k, v in values.items()), encoding="utf-8"
        )

    def args(self, **typed: str) -> list[str]:
        flags = {
            "rehearsal-workspace": str(self.rehearsal),
            "installed-workspace": str(self.installed),
            "rehearsal-namespace": REH_NS,
            "prod-namespace": LIVE_NS,
            "rehearsal-registry": REH_REG,
            "prod-registry": LIVE_REG,
            "kube-context": CTX,
            "candidate-manifest": str(self.candidate),
            "installed-manifest": str(self.inst_manifest),
        }
        flags.update({k.replace("_", "-"): v for k, v in typed.items()})
        out: list[str] = []
        for key, value in flags.items():
            out += [f"--{key}", value]
        return out

    def run(self, extra_env: dict[str, str] | None = None, **typed: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["sh", str(REPO / "scripts/gap/release.sh"), "rehearse-check", *self.args(**typed)],
            env={**self.env, **(extra_env or {})},
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )

    def queried(self) -> list[str]:
        if not self.log.exists():
            return []
        return [line.split(" ", 1)[0] for line in self.log.read_text(encoding="utf-8").splitlines()]

    def listing_contexts(self) -> set[str]:
        """The kube context each emptiness listing ran against."""
        if not self.log.exists():
            return set()
        return {line.split(" ", 2)[2] for line in self.log.read_text(encoding="utf-8").splitlines()}


@pytest.fixture
def sites(tmp_path: Path) -> RehearsalSites:
    return RehearsalSites(tmp_path)


def _refused(proc: subprocess.CompletedProcess[str], fragment: str) -> None:
    assert proc.returncode != 0, proc.stdout + proc.stderr
    assert "REHEARSE READY" not in proc.stdout
    assert "Traceback" not in proc.stderr
    assert fragment in proc.stderr, proc.stderr


def test_rehearse_check_ready_reports_the_effective_target(sites: RehearsalSites):
    proc = sites.run()
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == (
        f"REHEARSE READY namespace={REH_NS} registry={REH_REG} context={CTX} "
        "qdrant_release=qdrant app_release=mainframe-rag"
    )
    # The emptiness check asked the deploy's KC about the effective namespace only.
    assert set(sites.queried()) == {REH_NS}


def test_rehearse_check_refuses_process_env_namespace_pointing_at_live(sites: RehearsalSites):
    """NAMESPACE=live in the environment wins over the
    rehearsal workspace's airgap.env in the deploy, whatever the operator typed."""
    proc = sites.run(extra_env={"NAMESPACE": LIVE_NS, "INTERNAL_REGISTRY": LIVE_REG})
    _refused(proc, "the rehearsal deploy would target the installed release's namespace")
    assert sites.queried() == []


def test_rehearse_check_refuses_airgap_env_namespace_pointing_at_live(sites: RehearsalSites):
    sites.write_env(sites.rehearsal, NAMESPACE=LIVE_NS, INTERNAL_REGISTRY=REH_REG)
    _refused(sites.run(), "the rehearsal deploy would target the installed release's namespace")


def test_rehearse_check_refuses_selected_env_file_pointing_at_live(sites: RehearsalSites):
    # AIRGAP_ENV selects a file (here the live one) over ./airgap.env in both workspaces.
    proc = sites.run(extra_env={"AIRGAP_ENV": str(sites.installed / "airgap.env")})
    _refused(proc, "the rehearsal deploy would target the installed release's namespace")


def test_rehearse_check_refuses_an_unset_namespace_that_deploy_would_default(sites: RehearsalSites):
    # deploy.sh defaults NAMESPACE to mainframe-rag; the check never accepts the default.
    sites.write_env(sites.rehearsal, INTERNAL_REGISTRY=REH_REG)
    _refused(sites.run(rehearsal_namespace="mainframe-rag"), "NAMESPACE is not set for the rehearsal workspace")
    sites.write_env(sites.rehearsal, NAMESPACE="", INTERNAL_REGISTRY=REH_REG)
    _refused(sites.run(rehearsal_namespace="mainframe-rag"), "NAMESPACE is not set for the rehearsal workspace")


def test_rehearse_check_refuses_typed_values_that_disagree_with_effective_ones(sites: RehearsalSites):
    sites.write_env(sites.rehearsal, NAMESPACE="mfr-reh-2", INTERNAL_REGISTRY=REH_REG)
    _refused(sites.run(), "--rehearsal-namespace does not match")
    sites.write_env(sites.rehearsal, NAMESPACE=REH_NS, INTERNAL_REGISTRY=REH_REG)
    _refused(sites.run(prod_namespace="mfr-other"), "--prod-namespace does not match")
    _refused(sites.run(rehearsal_registry="reg.example/other"), "--rehearsal-registry does not match")
    _refused(sites.run(prod_registry="reg.example/other"), "--prod-registry does not match")
    _refused(sites.run(kube_context="other-context"), "--kube-context does not match")
    _refused(sites.run(rehearsal_namespace=f" {REH_NS}"), "--rehearsal-namespace does not match")


def test_rehearse_check_refuses_an_unresolvable_context_or_registry(sites: RehearsalSites):
    sites.ctx.write_text("", encoding="utf-8")
    _refused(sites.run(), "no current kube context")
    sites.ctx.write_text(CTX + "\n", encoding="utf-8")
    # Helm reads HELM_KUBECONTEXT; kubectl does not: the deploy would split clusters.
    _refused(sites.run(extra_env={"HELM_KUBECONTEXT": "other"}), "HELM_KUBECONTEXT")
    sites.write_env(sites.rehearsal, NAMESPACE=REH_NS)
    _refused(sites.run(), "INTERNAL_REGISTRY is not set for the rehearsal workspace")
    sites.write_env(sites.rehearsal, NAMESPACE=REH_NS, INTERNAL_REGISTRY=REH_REG, KC="kubectl --context x")
    _refused(sites.run(), "KC must name one command")


def test_rehearse_check_honours_helm_kubecontext_exported_from_airgap_env(sites: RehearsalSites):
    """Helm reads HELM_KUBECONTEXT from what airgap.env
    exports, so the check must too, not only the process environment."""
    with (sites.rehearsal / "airgap.env").open("a", encoding="utf-8") as env_file:
        env_file.write("export HELM_KUBECONTEXT='live-ctx'\n")
    _refused(sites.run(), "HELM_KUBECONTEXT")
    assert sites.queried() == []


def test_rehearse_check_lists_with_the_kubeconfig_exported_from_airgap_env(sites: RehearsalSites):
    """KUBECONFIG exported from the rehearsal airgap.env
    selects the deploy's cluster; the emptiness listing runs on that cluster,
    never on the one the operator's shell happens to use."""
    live = sites.root / "live.kubeconfig"
    live.write_text("live-ctx\n", encoding="utf-8")
    with (sites.rehearsal / "airgap.env").open("a", encoding="utf-8") as env_file:
        env_file.write(f"export KUBECONFIG='{live}'\n")
    _refused(sites.run(), "--kube-context does not match")
    proc = sites.run(kube_context="live-ctx")
    assert proc.returncode == 0, proc.stderr
    assert "context=live-ctx" in proc.stdout
    assert sites.listing_contexts() == {"live-ctx"}


@pytest.mark.parametrize(
    "rehearsal_registry", [LIVE_REG, "REG.example/mfr", "reg.example:443/mfr", "reg.example/mfr/"]
)
def test_rehearse_check_refuses_a_shared_registry_when_a_fixed_tag_changes(
    sites: RehearsalSites, rehearsal_registry: str
):
    sites.candidate.write_text(f"qdrant_digest: {_DIGEST_C}\n", encoding="utf-8")
    sites.write_env(sites.rehearsal, NAMESPACE=REH_NS, INTERNAL_REGISTRY=rehearsal_registry)
    _refused(sites.run(rehearsal_registry=rehearsal_registry), "fixed-tag third-party image")
    # The same registry is allowed while every fixed-tag digest is unchanged.
    sites.candidate.write_text(f"qdrant_digest: {_DIGEST_A}\n", encoding="utf-8")
    assert sites.run(rehearsal_registry=rehearsal_registry).returncode == 0


def test_rehearse_check_reads_the_fixed_tag_digests_as_the_release_reader_does(sites: RehearsalSites):
    """A digest a MANIFEST names twice is no fact for any stage, so the rehearsal check does not
    pick one of the two lines (the last one used to win), and a MANIFEST with a carriage return or
    form feed inside a line is refused as malformed."""
    sites.write_env(sites.rehearsal, NAMESPACE=REH_NS, INTERNAL_REGISTRY=LIVE_REG)
    shared = {"rehearsal_registry": LIVE_REG}
    assert sites.run(**shared).returncode == 0
    sites.candidate.write_text(f"qdrant_digest: {_DIGEST_C}\nqdrant_digest: {_DIGEST_A}\n", encoding="utf-8")
    _refused(sites.run(**shared), "STOP: rehearsal refused: the candidate MANIFEST is unreadable")
    sites.candidate.write_text(f"qdrant_digest: {_DIGEST_A}\n", encoding="utf-8")
    sites.inst_manifest.write_text(f"qdrant_digest: {_DIGEST_A}\nqdrant_digest: {_DIGEST_A}\n", encoding="utf-8")
    _refused(sites.run(**shared), "STOP: rehearsal refused: the installed MANIFEST is unreadable")
    sites.inst_manifest.write_text(f"qdrant_digest: {_DIGEST_A}\n", encoding="utf-8")
    for text in (f"qdrant_digest: {_DIGEST_A}\r\n", f"qdrant_digest: {_DIGEST_A}\nnote: a\rjunk\n",
                 f"qdrant_digest: {_DIGEST_A}\nnote: a\x0cjunk\n"):
        sites.candidate.write_bytes(text.encode())
        _refused(sites.run(**shared), "STOP: MANIFEST.txt contains a malformed line")
    sites.candidate.write_text(f"qdrant_digest: {_DIGEST_A}\n", encoding="utf-8")
    assert sites.run(**shared).returncode == 0


def test_rehearse_check_refuses_the_installed_workspace_itself(sites: RehearsalSites):
    _refused(
        sites.run(rehearsal_workspace=str(sites.installed), rehearsal_namespace=LIVE_NS,
                  rehearsal_registry=LIVE_REG),
        "the rehearsal workspace is the installed workspace",
    )


def test_rehearse_check_refuses_a_non_empty_effective_namespace(sites: RehearsalSites):
    (sites.kube_dir / f"{REH_NS}.json").write_text(
        '{"items": [{"kind": "Deployment", "metadata": {"name": "rag-agent"}}]}', encoding="utf-8"
    )
    _refused(sites.run(), f"target namespace {REH_NS} is not empty")


@pytest.mark.parametrize(
    "raw",
    ["", "not json", "[]", '{"items": {}}', '{"items": ["rag-agent"]}', '{"items": [{"metadata": []}]}'],
)
def test_rehearse_check_refuses_unreadable_cluster_output_with_a_fixed_message(
    sites: RehearsalSites, raw: str
):
    out = sites.root / "raw.json"
    out.write_text(raw, encoding="utf-8")
    _refused(sites.run(extra_env={"FAKE_KUBE_RAW": str(out)}), "STOP:")


def test_rehearse_check_refuses_a_rehearsal_workspace_without_the_deploy_scripts(sites: RehearsalSites):
    _refused(sites.run(rehearsal_workspace=str(sites.root / "cluster")), "not a release workspace")
    # A workspace whose airgap.env makes common.sh die is refused, not trusted.
    (sites.rehearsal / "airgap.env").write_text("AIRGAP_DRYRUN=maybe\n", encoding="utf-8")
    _refused(sites.run(), "cannot resolve the deploy target of the rehearsal workspace")


def test_rehearse_check_resolver_is_the_deploys_only_target_resolution():
    """The resolver sources common.sh and repeats one deploy.sh line (KC). Pin that
    nothing else in scripts/airgap assigns the target variables, so a new override
    in the deploy path cannot leave rehearse-check resolving something else."""
    assigns = re.compile(r"^\s*(?:export\s+)?(NAMESPACE|INTERNAL_REGISTRY|QDRANT_RELEASE|KC)=(.*)$")
    found = set()
    for path in sorted((REPO / "scripts/airgap").glob("*.sh")):
        for line in path.read_text(encoding="utf-8").splitlines():
            match = assigns.match(line)
            if match:
                found.add((path.name, match.group(1), match.group(2).strip()))
    deploy_side = {(n, v, a) for n, v, a in found if n in ("common.sh", "deploy.sh", "load.sh", "pipeline.sh")}
    assert deploy_side == {
        ("common.sh", "INTERNAL_REGISTRY", "${INTERNAL_REGISTRY:-}"),
        ("common.sh", "NAMESPACE", "${NAMESPACE:-mainframe-rag}"),
        ("common.sh", "QDRANT_RELEASE", "${QDRANT_RELEASE:-qdrant}"),
        ("deploy.sh", "KC", "${KC:-$(kc)}"),
        ("pipeline.sh", "KC", "${KC:-$(kc)}"),
    }
    assert "KC=${KC:-$(kc)}" in release._RESOLVE_DEPLOY_TARGET_SH
    assert "resolve_aliases" in release._RESOLVE_DEPLOY_TARGET_SH


def test_member_set_and_manifest_fields_match_pack_sh(tmp_path: Path, keypairs: dict[str, Path]):
    """The member inventory and MANIFEST fields here are pinned to what pack.sh
    signs (derived independently from pack.sh by scripts/extension_surface.py),
    so a real upstream base bundle is not refused and the fixture stays faithful."""
    from scripts import extension_surface

    layout = extension_surface.bundle_layout(REPO)
    asset = next(line.split(":", 1)[1].strip()
                 for line in (REPO / "scripts/tools/task-pin.txt").read_text(encoding="utf-8").splitlines()
                 if line.startswith("asset:"))
    sha = "a" * 40
    packed = {item.split(" ", 1)[1].replace("{IMAGE_SHA}", sha).replace("{TASK_ASSET}", asset)
              for item in layout if item.startswith("member ")}
    assert set(release._expected_members(sha, release.OPTIONAL_IMAGE_MEMBERS)) == packed - {
        "SHA256SUMS", "SHA256SUMS.sig"}
    assert set(release.OPTIONAL_IMAGE_MEMBERS) <= packed

    fields = {item.split(" ", 1)[1] for item in layout if item.startswith("manifest ")}
    rendered = release.render_gap_manifest(
        "", sha=sha, commit_date="d", gap_base=sha, gap_issue="GL#1", gap_tag="t", gap_tree=sha,
        ingest_digest="x", ingest_config_digest="x", agent_digest="x", agent_config_digest="x")
    assert {line.split(": ", 1)[0] for line in rendered.splitlines()} <= fields

    fx = _build_fixture(tmp_path, keypairs)
    base_keys = set(release.parse_manifest((Path(fx["base_dir"]) / "MANIFEST.txt").read_text())[0])
    optional = {f for f in fields if f.startswith(("oauth_proxy", "openwebui"))}
    assert base_keys == fields - optional - set(release.GAP_MANIFEST_FIELDS)


# --- layer replacement ----------------------------------------------------------


def _tag_src_change(remote: Path, tag: str = "gap-src-1", issue: str = "GL#60") -> str:
    """Merge a ledgered src/ change on main and tag it; return the merge commit."""
    _git(remote, "checkout", "-q", "-b", f"feat/{tag}")
    (remote / "src/app.py").write_text("X = 2\n", encoding="utf-8")
    _git(remote, "add", "src/app.py")
    _git(remote, "commit", "-m", f"Change src\n\nGap-Patch: {issue}")
    patch_sha = _git(remote, "rev-parse", "HEAD").stdout.strip()
    ledger = (remote / "gap/patches.md").read_text(encoding="utf-8")
    (remote / "gap/patches.md").write_text(ledger + f"\n## {issue} {patch_sha}\n- path: src/app.py\n", encoding="utf-8")
    _git(remote, "add", "gap/patches.md")
    _git(remote, "commit", "-m", f"Record {issue} in ledger")
    _git(remote, "checkout", "-q", "main")
    _git(remote, "merge", "--no-ff", f"feat/{tag}", "-m", f"Merge src change ({issue})")
    sha = _git(remote, "rev-parse", "HEAD").stdout.strip()
    _git(remote, "tag", "-a", tag, "-m", f"Gap-Release: {issue}", sha)
    return sha


def _stop(call, *args) -> str:
    with pytest.raises(release.ReleaseStop) as stop:
        call(*args)
    return str(stop.value)


def test_release_tool_prints_its_own_lines_for_what_the_release_reader_refuses():
    """release.py reads MANIFEST.txt and SHA256SUMS through the release reader; each refusal
    keeps the line this tool printed before, and the strictest reading applies."""
    entry = "ab" * 32 + "  repo.bundle\n"
    assert release.parse_sha256sums(entry + "cd" * 32 + "  sbom.json\n") == {"repo.bundle": "ab" * 32, "sbom.json": "cd" * 32}
    malformed = "STOP: SHA256SUMS contains a malformed line"
    for text, line in [
        (entry.replace("\n", "\r\n"), malformed),
        (entry.replace("  ", " "), malformed),
        (entry.replace("  ", "\t"), malformed),
        (entry.replace("  ", " *"), malformed),
        (entry.replace("\n", " x\n"), malformed),
        (entry.upper().replace("REPO.BUNDLE", "repo.bundle"), malformed),
        ("# checksums\n" + entry, malformed),
        (entry + "\n", "STOP: SHA256SUMS contains a blank line"),
        (entry + entry, "STOP: SHA256SUMS lists repo.bundle more than once"),
    ]:
        assert _stop(release.parse_sha256sums, text) == line, text

    sha = "a" * 40
    upstream = f"sha: {sha}\norigin: upstream\n"
    gap = f"sha: {sha}\norigin: gap\ngap_base: {sha}\ngap_issue: GL#1\ngap_tag: gap-release-1\ngap_tree: {sha}\n"
    assert release.check_manifest_gap_consistency(upstream + "date: 1\ndate: 2\n", "upstream") == {
        "sha": sha, "origin": "upstream", "date": "2"}
    assert release.check_manifest_gap_consistency(gap, "gap")["gap_tag"] == "gap-release-1"
    one_origin = "STOP: MANIFEST.txt must declare exactly one origin: "
    carries = "STOP: MANIFEST.txt declares origin: upstream but carries gap release metadata (gap_base/gap_issue/gap_tag/gap_tree)"
    for text, origin, line in [
        (upstream + "note\n", "upstream", "STOP: MANIFEST.txt contains a malformed line"),
        (upstream + "\x1c\n", "upstream", "STOP: MANIFEST.txt contains a malformed line"),
        (upstream.replace("\n", "\r\n"), "upstream", "STOP: MANIFEST.txt contains a malformed line"),
        # A value that holds a character at which another reader ends a line, then more text.
        (upstream + "note: a\rjunk\n", "upstream", "STOP: MANIFEST.txt contains a malformed line"),
        (upstream + "note: a\x0cjunk\n", "upstream", "STOP: MANIFEST.txt contains a malformed line"),
        (upstream + "note: a\rsha: " + "f" * 40 + "\n", "upstream", "STOP: MANIFEST.txt contains a malformed line"),
        (upstream + "note: a\N{LINE SEPARATOR}sha: " + "f" * 40 + "\n", "upstream",
         "STOP: MANIFEST.txt contains a malformed line"),
        (upstream + "note: a\x0corigin: gap\n", "upstream", "STOP: MANIFEST.txt contains a malformed line"),
        (upstream + "note: a\x00b\n", "upstream", "STOP: MANIFEST.txt contains a malformed line"),
        (upstream + "note: a\tb\n", "upstream", "STOP: MANIFEST.txt contains a malformed line"),
        (upstream + "origin: upstream\n", "upstream", one_origin + "upstream"),
        (upstream + "origin:x: y\n", "upstream", one_origin + "upstream"),
        (upstream, "gap", one_origin + "gap"),
        (gap, "upstream", one_origin + "upstream"),
        (upstream + "gap_tag: gap-release-1\n", "upstream", carries),
        (upstream + "gap_base:x: y\n", "upstream", carries),
        (gap.replace("gap_issue: GL#1\n", ""), "gap", "STOP: MANIFEST.txt declares origin: gap but is missing or duplicates gap_issue"),
        (gap + "gap_tag: gap-release-1\n", "gap", "STOP: MANIFEST.txt declares origin: gap but is missing or duplicates gap_tag"),
        (gap + "gap_tree:x: y\n", "gap", "STOP: MANIFEST.txt declares origin: gap but is missing or duplicates gap_tree"),
        (gap.replace(f"gap_base: {sha}", "gap_base: main"), "gap", "STOP: MANIFEST.txt gap_base is not a 40-hex commit SHA"),
        (gap.replace(f"gap_tree: {sha}", f"gap_tree: {sha}0"), "gap", "STOP: MANIFEST.txt gap_tree is not a 40-hex tree ID"),
        (gap.replace("GL#1", "#1"), "gap", "STOP: MANIFEST.txt gap_issue must match GL#<digits>"),
        (gap.replace("gap-release-1", "gap release"), "gap", "STOP: MANIFEST.txt gap_tag has invalid characters"),
    ]:
        assert _stop(release.check_manifest_gap_consistency, text, origin) == line, text


def _resign(bundle_dir: Path, sha: str, gap_priv: Path) -> None:
    sums = release._format_sha256sums(bundle_dir, release._expected_members(sha, ()))
    (bundle_dir / "SHA256SUMS").write_bytes(sums)
    _sign_external_vault_style(bundle_dir / "SHA256SUMS", gap_priv, bundle_dir / "SHA256SUMS.sig")


def test_src_change_replaces_the_app_layers_end_to_end(tmp_path: Path, keypairs: dict[str, Path]):
    fx = _build_fixture(tmp_path, keypairs, factory_images=True)
    remote, base_dir, base_sha = Path(fx["remote"]), Path(fx["base_dir"]), str(fx["base_sha"])
    sha = _tag_src_change(remote)

    rc, payload = release.cmd_classify(repo=str(remote), tag="gap-src-1", sha=None, base_sha=base_sha)
    assert rc == 0 and payload["needs_layer_replacement"] is True

    work_dir = tmp_path / "work"
    packed = release.cmd_pack(
        tag="gap-src-1", remote=str(remote), base_bundle=Path(fx["base_tar"]), work_dir=work_dir,
        upstream_pub=keypairs["up_pub"], gap_pub=keypairs["gap_pub"], repo_root=REPO,
        session_dir=Path(fx["session_dir"]),
    )
    out = work_dir / "out"
    manifest = release.parse_manifest((out / "MANIFEST.txt").read_text(encoding="utf-8"))[0]
    base_manifest = release.parse_manifest((base_dir / "MANIFEST.txt").read_text(encoding="utf-8"))[0]
    sbom = json.loads((out / "sbom.json").read_text(encoding="utf-8"))
    src_layers = {}
    for role in ("agent", "ingest"):
        member = out / f"app-{role}-{sha}.tar"
        digest, cfg_digest, count = release.verify_oci_archive_consistency(member)
        assert (digest, cfg_digest) == (manifest[f"{role}_digest"], manifest[f"{role}_config_digest"])
        assert digest != base_manifest[f"{role}_digest"] and count == 6
        new, _, _, blobs = gi.read_image(member)
        base_image = gi.read_image(base_dir / f"app-{role}-{base_sha}.tar")[0]
        # Only the COPY src/ layer differs; it is uncompressed and holds the tagged file.
        assert [d for k, d in enumerate(new["layers"]) if k != 2] == [
            d for k, d in enumerate(base_image["layers"]) if k != 2]
        assert new["layers"][2]["mediaType"] == "application/vnd.oci.image.layer.v1.tar"
        src_layers[role] = blobs[new["layers"][2]["digest"]]
        with tarfile.open(fileobj=io.BytesIO(src_layers[role])) as tf:
            app_py = tf.extractfile("app/src/app.py")
            assert app_py is not None and app_py.read() == b"X = 2\n"
        inventory = sbom["installed_python"][role]
        assert inventory["archive_sha256"] == sha256_bytes(member.read_bytes())
        assert inventory["config_sha256"] == cfg_digest[len("sha256:"):]
        assert inventory["packages"] == {"pkg": "1.0"}
    assert src_layers["agent"] == src_layers["ingest"]
    record = (out / "PACKING_RECORD.txt").read_text(encoding="utf-8")
    assert "Replaced Layers:  2" in record
    assert "agent layer 2 (COPY src/ /app/src/ # buildkit): sha256:" in record
    assert "STALE IMAGE TIMESTAMPS" in record and "(layer 2 rebuilt from the tagged commit" in record

    sig = tmp_path / "sig"
    _sign_external_vault_style(out / "SHA256SUMS", keypairs["gap_priv"], sig)
    assembled = release.cmd_assemble(work_dir=work_dir, signature_path=sig, upstream_pub=keypairs["up_pub"],
                                     gap_pub=keypairs["gap_pub"], repo_root=REPO)
    verified = release.cmd_verify(bundle=Path(assembled["tarball"]), base_bundle=Path(fx["base_tar"]),
                                  upstream_pub=keypairs["up_pub"], gap_pub=keypairs["gap_pub"],
                                  repo_root=REPO, remote=str(remote))
    assert verified["sha"] == sha and verified["release_identity"] == packed["release_identity"]

    boot_dir = tmp_path / "boot"
    boot_dir.mkdir()
    with tarfile.open(Path(assembled["tarball"]), "r:") as tf:
        tf.extractall(boot_dir, filter="data")
    proc = subprocess.run(["sh", "bootstrap.sh"], cwd=boot_dir, capture_output=True, text=True, check=False, env={
        "PATH": os.environ["PATH"], "HOME": str(tmp_path), "SNEAKERNET_TRUSTED_PUB": str(keypairs["up_pub"]),
        "SNEAKERNET_GAP_TRUSTED_PUB": str(keypairs["gap_pub"])})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert (boot_dir / "qdrant-pdf-rag" / "src/app.py").read_text() == "X = 2\n"


def test_layer_replacement_rerun_converges_and_foreign_archives_are_refused(
    tmp_path: Path, keypairs: dict[str, Path], monkeypatch: pytest.MonkeyPatch
):
    fx = _build_fixture(tmp_path, keypairs, factory_images=True)
    remote, base_dir, base_sha = Path(fx["remote"]), Path(fx["base_dir"]), str(fx["base_sha"])
    sha = _tag_src_change(remote)
    work_dir = tmp_path / "work"
    kwargs = {
        "tag": "gap-src-1", "remote": str(remote), "base_bundle": Path(fx["base_tar"]), "work_dir": work_dir,
        "upstream_pub": keypairs["up_pub"], "gap_pub": keypairs["gap_pub"], "repo_root": REPO,
        "session_dir": Path(fx["session_dir"]),
    }
    first = release.cmd_pack(**kwargs)
    out = work_dir / "out"

    # Crash after writing some members: the rerun rebuilds the same bytes.
    for victim in (f"app-agent-{sha}.tar", "MANIFEST.txt", "sbom.json", "SHA256SUMS"):
        (out / victim).unlink()
    (work_dir / "out.partial").mkdir()
    (work_dir / "out.partial" / f"app-agent-{sha}.tar.tmp.1").write_bytes(b"torn")
    assert release.cmd_pack(**kwargs)["release_identity"] == first["release_identity"]
    assert not (work_dir / "out.partial").exists()

    # An existing app member that is not the rebuilt image is refused, never overwritten.
    member = out / f"app-ingest-{sha}.tar"
    kept = member.read_bytes()
    shutil.copy(base_dir / f"app-ingest-{base_sha}.tar", member)
    with pytest.raises(release.ReleaseStop, match="already exists with different content"):
        release.cmd_pack(**kwargs)
    assert member.read_bytes() == (base_dir / f"app-ingest-{base_sha}.tar").read_bytes()
    member.write_bytes(kept)
    assert release.cmd_pack(**kwargs)["release_identity"] == first["release_identity"]

    # Verify: the signed member set verifies; a consistent, signed but foreign app
    # archive (the base's, under the new name) does not.
    valid = tmp_path / "valid"
    shutil.copytree(out, valid)
    _resign(valid, sha, keypairs["gap_priv"])
    verify_kwargs = {"base_bundle": Path(fx["base_tar"]), "upstream_pub": keypairs["up_pub"],
                     "gap_pub": keypairs["gap_pub"], "repo_root": REPO}
    assert release.cmd_verify(bundle=valid, **verify_kwargs)["sha"] == sha
    foreign = tmp_path / "foreign"
    shutil.copytree(out, foreign)
    shutil.copy(base_dir / f"app-agent-{base_sha}.tar", foreign / f"app-agent-{sha}.tar")
    _resign(foreign, sha, keypairs["gap_priv"])
    with pytest.raises(release.ReleaseStop, match="does not hold the layers rebuilt from the tagged commit"):
        release.cmd_verify(bundle=foreign, **verify_kwargs)

    # A layer the tool would replace while the allow-list flags no path entering it is refused.
    real = allowlist.classify_paths
    monkeypatch.setattr(allowlist, "classify_paths", lambda paths: real([p for p in paths if not p.startswith("src/")]))
    with pytest.raises(release.ReleaseStop) as exc:
        release.cmd_pack(**{**kwargs, "work_dir": tmp_path / "w-model"})
    assert str(exc.value) == release.LAYER_MODEL_DISAGREES
    assert not (tmp_path / "w-model" / "out").exists()


def test_pack_and_verify_refuse_the_same_image_in_other_archive_bytes(tmp_path: Path, keypairs: dict[str, Path]):
    """A replaced app archive is bound byte for byte: an archive that
    holds the same image (manifest, config, blobs) but differs as bytes is neither kept
    by pack when pre-planted in out/ nor accepted by verify after re-signing."""
    fx = _build_fixture(tmp_path, keypairs, factory_images=True)
    remote = Path(fx["remote"])
    sha = _tag_src_change(remote)
    work_dir = tmp_path / "work"
    kwargs = {
        "tag": "gap-src-1", "remote": str(remote), "base_bundle": Path(fx["base_tar"]), "work_dir": work_dir,
        "upstream_pub": keypairs["up_pub"], "gap_pub": keypairs["gap_pub"], "repo_root": REPO,
        "session_dir": Path(fx["session_dir"]),
    }
    first = release.cmd_pack(**kwargs)
    out = work_dir / "out"
    member = out / f"app-agent-{sha}.tar"
    kept = member.read_bytes()
    variants_dir = tmp_path / "variants"
    variants_dir.mkdir()
    variants = gi.archive_variants(member, variants_dir)
    verify_kwargs = {"base_bundle": Path(fx["base_tar"]), "upstream_pub": keypairs["up_pub"],
                     "gap_pub": keypairs["gap_pub"], "repo_root": REPO}
    refused = {}
    for name, variant in variants.items():
        assert release.verify_oci_archive_consistency(variant)[:2] == release.verify_oci_archive_consistency(member)[:2]
        # Pack: a variant pre-planted in a fresh out/ is refused and left as it is, never kept.
        planted = tmp_path / f"work-{name}"
        (planted / "out").mkdir(parents=True)
        shutil.copy(variant, planted / "out" / member.name)
        try:
            release.cmd_pack(**{**kwargs, "work_dir": planted})
            pack_outcome = "kept"
        except release.ReleaseStop as exc:
            pack_outcome = str(exc)
        assert (planted / "out" / member.name).read_bytes() == variant.read_bytes(), name
        # Verify: the variant in a re-signed bundle is refused.
        bundle = tmp_path / f"bundle-{name}"
        shutil.copytree(out, bundle)
        shutil.copy(variant, bundle / member.name)
        _resign(bundle, sha, keypairs["gap_priv"])
        try:
            release.cmd_verify(bundle=bundle, **verify_kwargs)
            verify_outcome = "accepted"
        except release.ReleaseStop as exc:
            verify_outcome = str(exc)
        refused[name] = ("already exists with different content" in pack_outcome,
                         "does not hold the layers rebuilt from the tagged commit" in verify_outcome)
    assert refused == dict.fromkeys(variants, (True, True))
    assert member.read_bytes() == kept
    assert release.cmd_pack(**kwargs)["release_identity"] == first["release_identity"]


def test_verify_refuses_a_class_a_release_whose_app_archive_is_not_the_base_bytes(
    tmp_path: Path, keypairs: dict[str, Path], monkeypatch: pytest.MonkeyPatch
):
    """The bundle is otherwise self-consistent (pack derived MANIFEST, sbom and packing
    record from the foreign member, re-signed), so this guard is the only refusal."""
    fx = _build_fixture(tmp_path, keypairs, factory_images=True)
    base_dir, base_sha = Path(fx["base_dir"]), str(fx["base_sha"])
    rc, payload = release.cmd_classify(repo=str(fx["remote"]), tag="gap-release-1", sha=None, base_sha=base_sha)
    assert rc == 0 and payload["needs_layer_replacement"] is False
    foreign = base_dir / f"app-ingest-{base_sha}.tar"
    real_copy = release._write_once_copy

    def copy_foreign_agent(out_dir: Path, name: str, src: Path, expected_sha256: str) -> None:
        if name.startswith("app-agent-"):
            src, expected_sha256 = foreign, sha256_bytes(foreign.read_bytes())
        real_copy(out_dir, name, src, expected_sha256)

    monkeypatch.setattr(release, "_write_once_copy", copy_foreign_agent)
    work_dir = tmp_path / "work"
    release.cmd_pack(tag="gap-release-1", remote=str(fx["remote"]), base_bundle=Path(fx["base_tar"]),
                     work_dir=work_dir, upstream_pub=keypairs["up_pub"], gap_pub=keypairs["gap_pub"],
                     repo_root=REPO, session_dir=Path(fx["session_dir"]))
    monkeypatch.undo()
    out = work_dir / "out"
    sha = str(fx["merge_sha"])
    assert (out / f"app-agent-{sha}.tar").read_bytes() == foreign.read_bytes()
    _resign(out, sha, keypairs["gap_priv"])
    with pytest.raises(release.ReleaseStop) as exc:
        release.cmd_verify(bundle=out, base_bundle=Path(fx["base_tar"]), upstream_pub=keypairs["up_pub"],
                           gap_pub=keypairs["gap_pub"], repo_root=REPO)
    assert str(exc.value) == "STOP: app-agent archive differs from base bundle although the tagged tree replaces no layer"


# --- the ledger proof by content ---------------------------------------------


def _ledger_repo(tmp_path: Path) -> tuple[Path, str]:
    """A fork stand-in: an upstream base commit, then the site layer."""
    repo = tmp_path / "ledger"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("".join(f"a {n}\n" for n in range(1, 21)), encoding="utf-8")
    (repo / "b.txt").write_text("b\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "Upstream base")
    base = _git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / "gap").mkdir()
    (repo / "gap/patches.md").write_text("# Gap patches\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", f"Create the gap fork\n\nUpstream-Release: {base}")
    return repo, base


def _edit_line(repo: Path, name: str, number: int, text: str, message: str) -> str:
    rows = (repo / name).read_text(encoding="utf-8").splitlines(keepends=True)
    rows[number - 1] = text + "\n"
    (repo / name).write_text("".join(rows), encoding="utf-8")
    _git(repo, "commit", "-q", "-am", message)
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _ledger(repo: Path, section: bytes) -> str:
    path = repo / "gap/patches.md"
    path.write_bytes(path.read_bytes() + section)
    _git(repo, "commit", "-q", "-am", "Ledger")
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def test_ledger_proof_refuses_an_unledgered_line_on_a_ledgered_path_until_main_reverts_it(tmp_path: Path):
    repo, base = _ledger_repo(tmp_path)
    patch = _edit_line(repo, "a.txt", 3, "gap 3", "Gap patch\n\nGap-Patch: GL#7")
    _ledger(repo, f"## GL#7 {patch}\n- path: a.txt\n".encode())
    stray = _edit_line(repo, "a.txt", 15, "unledgered", "Unledgered")

    with pytest.raises(release.ReleaseStop) as refused:
        release.verify_ledger_proof(repo, base, stray)

    assert str(refused.value) == ("STOP: upstream-owned content differs from gap_base plus the ledgered patches in: a.txt "
                                  "— ledger every upstream-owned change or revert it on main")
    _git(repo, "revert", "--no-edit", stray)
    assert release.verify_ledger_proof(repo, base, _git(repo, "rev-parse", "HEAD").stdout.strip()) == ["a.txt"]


def test_ledger_proof_accepts_patches_merged_from_one_base_and_a_site_layer_only_entry(tmp_path: Path):
    """Two patches branched from the same commit change nearby lines of one
    file and merge cleanly; replayed in ledger order they still compose."""
    repo, base = _ledger_repo(tmp_path)
    fork = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "switch", "-q", "-c", "one", fork)
    one = _edit_line(repo, "a.txt", 5, "gap 5", "One\n\nGap-Patch: GL#8")
    _git(repo, "switch", "-q", "-c", "two", fork)
    two = _edit_line(repo, "a.txt", 7, "gap 7", "Two\n\nGap-Patch: GL#9")
    _git(repo, "switch", "-q", "main")
    _git(repo, "merge", "-q", "--no-ff", "-m", "Merge one", "one")
    _git(repo, "merge", "-q", "--no-ff", "-m", "Merge two", "two")
    (repo / "gap/README.md").write_text("site\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "Site layer only")
    site = _git(repo, "rev-parse", "HEAD").stdout.strip()
    target = _ledger(repo, f"## GL#8 {one}\n- path: a.txt\n## GL#9 {two}\n- path: a.txt\n"
                           f"## GL#10 {site}\n".encode())

    assert release.verify_ledger_proof(repo, base, target) == ["a.txt"]


def test_ledger_proof_refuses_a_patch_that_needs_an_unledgered_change_until_main_ledgers_it(tmp_path: Path):
    repo, base = _ledger_repo(tmp_path)
    first = _edit_line(repo, "a.txt", 5, "unledgered 5", "Unledgered")
    patch = _edit_line(repo, "a.txt", 5, "gap 5", "Gap patch\n\nGap-Patch: GL#12")
    target = _ledger(repo, f"## GL#12 {patch}\n- path: a.txt\n".encode())

    with pytest.raises(release.ReleaseStop) as refused:
        release.verify_ledger_proof(repo, base, target)

    assert str(refused.value) == (f"STOP: gap patch {patch} does not apply to gap_base plus the ledgered patches "
                                  "before it — an unledgered change on main touches its paths: a.txt")
    (repo / "gap/patches.md").write_text(f"# Gap patches\n## GL#11 {first}\n- path: a.txt\n"
                                         f"## GL#12 {patch}\n- path: a.txt\n", encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "Ledger GL#11")
    assert release.verify_ledger_proof(repo, base, _git(repo, "rev-parse", "HEAD").stdout.strip()) == ["a.txt"]


STANZA = "- name: x\n  a: 1\n  b: 2\n  c: 3\n"


def _commit_file(repo: Path, name: str, text: str, message: str) -> str:
    (repo / name).write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def test_ledger_proof_replays_patches_from_one_base_as_git_merged_them(tmp_path: Path):
    """A file of identical stanzas: one patch adds a stanza at the top, another,
    branched from the same commit, edits stanza 2. git's merge puts that edit on
    stanza 2; the replay must put it there too, not at the old line numbers."""
    repo, _ = _ledger_repo(tmp_path)
    base = _commit_file(repo, "s.yaml", "title: base\n" + STANZA * 3, "Upstream stanzas")
    _git(repo, "switch", "-q", "-c", "one", base)
    top = STANZA.replace("name: x", "name: y")
    one = _commit_file(repo, "s.yaml", "title: gap\n" + top + STANZA * 3, "One\n\nGap-Patch: GL#61")
    _git(repo, "switch", "-q", "-c", "two", base)
    edited = STANZA.replace("b: 2", "b: 20")
    two = _commit_file(repo, "s.yaml", "title: base\n" + STANZA + edited + STANZA, "Two\n\nGap-Patch: GL#62")
    _git(repo, "switch", "-q", "main")
    _git(repo, "merge", "-q", "--no-ff", "-m", "Merge one", "one")
    _git(repo, "merge", "-q", "--no-ff", "-m", "Merge two", "two")
    assert (repo / "s.yaml").read_text(encoding="utf-8") == "title: gap\n" + top + STANZA + edited + STANZA
    target = _ledger(repo, f"## GL#61 {one}\n- path: s.yaml\n## GL#62 {two}\n- path: s.yaml\n".encode())

    assert release.verify_ledger_proof(repo, base, target) == ["s.yaml"]


def test_ledger_proof_refuses_a_ledgered_merge_commit(tmp_path: Path):
    """A gap patch is one non-merge commit (ADR-0009 §3); a merge sha is refused."""
    repo, base = _ledger_repo(tmp_path)
    fork = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "switch", "-q", "-c", "feat", fork)
    patch = _edit_line(repo, "a.txt", 4, "gap 4", "Gap patch\n\nGap-Patch: GL#13")
    _git(repo, "switch", "-q", "main")
    _git(repo, "merge", "-q", "--no-ff", "-m", "Merge feat", "feat")
    merge = _git(repo, "rev-parse", "HEAD").stdout.strip()
    target = _ledger(repo, f"## GL#13 {merge}\n- path: a.txt\n".encode())

    with pytest.raises(release.ReleaseStop) as refused:
        release.verify_ledger_proof(repo, base, target)

    assert str(refused.value) == f"STOP: gap/patches.md names {merge}, which is a merge commit, not a gap patch commit"
    (repo / "gap/patches.md").write_text(f"# Gap patches\n## GL#13 {patch}\n- path: a.txt\n", encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "Ledger the patch commit")
    assert release.verify_ledger_proof(repo, base, _git(repo, "rev-parse", "HEAD").stdout.strip()) == ["a.txt"]


def test_ledger_proof_reads_the_ledger_as_bytes(tmp_path: Path):
    """Free text that is not UTF-8 is free text, never a traceback."""
    repo, base = _ledger_repo(tmp_path)
    patch = _edit_line(repo, "b.txt", 1, "gap b", "Gap patch\n\nGap-Patch: GL#11")
    target = _ledger(repo, f"## GL#11 {patch}\n- path: b.txt\nNotes: ".encode() + b"caf\xe9\n")

    assert release.verify_ledger_proof(repo, base, target) == ["b.txt"]


# --- the Kind rehearsal lane (scripts/ci/gap_rehearsal.sh and gap_rehearsal_checks.py) --------
# What the lane does without a cluster runs here on the fixture release; its cluster steps
# are judged by the pure functions below.

LANE = REPO / "scripts/ci/gap_rehearsal.sh"
_LANE_RELEASE_FILES = ("scripts/airgap/common.sh", "scripts/airgap/image_identity.sh", "scripts/airgap/image_manifest.py",
                       "scripts/airgap/map_values.py", "scripts/airgap/tunables.py",
                       "scripts/airgap/release_facts.py",
                       "scripts/airgap/model_config.py", "scripts/airgap/collection-policy.env", "scripts/gap/release.sh",
                       "scripts/gap/release.py", "scripts/gap/allowlist.py", "scripts/gap/sign_vault.py",
                       "scripts/gap/image_layers.py")
_AGENT_APP = "src/mainframe_rag/agent/app.py"
# The fixture release's runner: a stage proves its checkout and passes the release's own stage
# guard, as load.sh and deploy.sh do before any write, and then only records itself; a deploy
# ends as deploy.sh ends, by recording a declared promotion (FAKE_UNRECORDED_PROMOTION: as a
# deploy that did not complete its rollout). The smoke has no stage guard, as smoke.sh has
# none: it prints what the cluster's agent answers.
_STAGE_RUNNER = """#!/bin/sh
set -eu
cd "$(CDPATH='' cd -- "$(dirname -- "$0")/../.." && pwd)"
if [ "$1" = artifacts:image ]; then  # the factory build: recorded, built by the test
    printf '["build", "%s", "%s"]\\n' "$(git rev-parse HEAD)" "$*" >> "$FAKE_CLUSTER/calls.log"
    exit 0
fi
printf '["stage", "%s", "asked"]\\n' "$1" >> "$FAKE_CLUSTER/calls.log"
. scripts/airgap/common.sh
if [ "$1" = airgap:smoke ]; then
    exec "$KC" -n "$NAMESPACE" exec -i deploy/rag-agent -- smoke-report
fi
MANIFEST=dist/MANIFEST.txt
check_checkout_sha
check_gap_release_stage "$MANIFEST"
printf '["stage", "%s", "%s", "%s"]\\n' "$1" "$NAMESPACE" "$IMAGE_SHA" >> "$FAKE_CLUSTER/calls.log"
[ "$1" != airgap:deploy ] || [ -n "${FAKE_UNRECORDED_PROMOTION:-}" ] || record_gap_promotion
"""
# A cluster for the lane: answers from cluster.json and records every call but the context read.
# A namespace runs the commit of the last airgap:deploy recorded into it (cluster.json "running"
# before any), with one rag-agent pod per rollout: its image id and served version are that
# commit's ("releases"). "faults" break it: "lost" (deploys the cluster does not apply), "state"
# (what a namespace reports after its n-th deploy), "moved" (the first pod replaced unasked).
_LANE_KUBECTL = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

root = Path(os.environ["FAKE_CLUSTER"])
args = sys.argv[1:]
cluster = json.loads((root / "cluster.json").read_text())
if args == ["config", "current-context"]:
    print(cluster["context"])
    sys.exit(0)
with (root / "calls.log").open("a") as log:
    log.write(json.dumps(args) + "\n")
if args[:2] == ["create", "namespace"]:
    sys.exit(0)
if args[0] != "-n" or len(args) < 4:
    sys.exit(64)
ns, verb, rest = args[1], args[2], args[3:]
faults = cluster.get("faults", {})


def state():
    """(commit the namespace runs, deploys into it, workload listings since the last one, fault)."""
    sha, deploys, listed = cluster["running"].get(ns), 0, 0
    for line in (root / "calls.log").read_text().splitlines():
        call = json.loads(line)
        if call[:2] == ["stage", "airgap:deploy"] and call[2:3] == [ns]:
            deploys, listed = deploys + 1, 0
            if deploys not in faults.get("lost", {}).get(ns, []):
                sha = call[3]
        elif call[:4] == ["-n", ns, "get", "deployments,statefulsets,pods"]:
            listed += 1
    return sha, deploys, listed, faults.get("state", {}).get(f"{ns}#{deploys}", {})


def pod_name(sha, deploys):
    return "rag-agent-abc" if deploys == 0 else f"rag-agent-{sha[:7]}-{deploys}"


def pod(name, uid, image, ready=True, leaving=False):
    meta = {"name": name, "uid": uid, "labels": {"app": "rag-agent"}}
    if leaving:
        meta["deletionTimestamp"] = "2026-12-08T00:00:00Z"
    return {"kind": "Pod", "metadata": meta, "status": {"phase": "Running", "containerStatuses": [
        {"name": "agent", "ready": ready, "imageID": image}]}}


if verb == "get" and rest[0] in ("secret", "configmap", "networkpolicy") and rest[2:] == ["-o", "json"]:
    held = cluster["objects"].get(f"{ns}/{rest[0]}/{rest[1]}")
    if held is None:
        sys.exit(1)
    print(json.dumps(held))
elif verb == "get" and rest[0] == "service" and rest[2:] == ["-o", "name"]:
    if f"{ns}/{rest[1]}" not in cluster["services"]:
        sys.exit(1)
    print(f"service/{rest[1]}")
elif verb in ("create", "apply") and rest[0] == "-f":
    with (root / "written.jsonl").open("a") as out:
        out.write(json.dumps({"verb": verb, "namespace": ns, "document": json.loads(Path(rest[1]).read_text())}) + "\n")
elif verb == "get" and rest[0] == "deployments,statefulsets,pods":
    sha, deploys, listed, fault = state()
    items = []
    if sha is not None:
        image = cluster["releases"][sha]["image"]
        uid = "p-2" if faults.get("moved") and deploys == 0 and listed > 1 else f"p-{deploys + 1}"
        items = [
            {"kind": "Deployment", "metadata": {"name": "rag-agent", "uid": "d-1", "generation": 3 + deploys},
             "spec": {"replicas": 1, "selector": {"matchLabels": {"app": "rag-agent"}}}},
            pod(pod_name(sha, deploys), uid, fault.get("image", image), fault.get("ready", True))]
        if listed <= fault.get("leaving", 0):
            items.append(pod("rag-agent-leaving", "p-0", image, leaving=True))
    print(json.dumps({"kind": "List", "items": items}))
elif verb == "get" and rest[1:3] == ["-o", "json"]:
    print(json.dumps({"kind": "List", "items": cluster["rehearsal"].get(rest[0], [])}))
elif verb == "exec" and rest[-1] == "smoke-report":
    print("\n".join(cluster["smoke"]))
    sys.exit(cluster.get("smoke_rc", 0))
elif verb == "exec":
    sha, deploys, _, fault = state()
    if rest[0] not in ("deploy/rag-agent", "pod/" + pod_name(sha, deploys)):
        sys.exit(1)
    version = cluster.get("versions", {}).get(ns) or fault.get("version") or cluster["releases"][sha]["version"]
    print(json.dumps({"info": {"version": version}}))
elif verb in ("get", "patch", "logs"):
    print("state of", ns)
else:
    sys.exit(64)
'''
# The registry for the lane: the manifest stored under a digest, or nothing.
_LANE_SKOPEO = """#!/bin/sh
set -eu
[ "$1 $2" = "inspect --raw" ]
for ref in "$@"; do :; done
ref=${ref#docker://}
printf '["registry", "%s"]\\n' "$ref" >> "$FAKE_CLUSTER/calls.log"
cat "$FAKE_REGISTRY/${ref##*@sha256:}"
"""
# What scripts/airgap/smoke.sh prints for a search with hits, and with nothing ingested.
_SMOKE_REPORT = (
    "hits=3", "================", "                  AIR-GAP PRODUCTION ACCEPTANCE REPORT", "================",
    "Namespace:       {namespace}", "Agent /healthz:  OK (Qdrant, embedding, and representation gate operational)",
    'Smoke Search:    OK (Query: "IEA500I operator message")', "Tracing:       OFF (disabled)",
    "Status:          ACCEPTANCE CRITERIA PASSED", "================")
_SMOKE_NOTHING_INGESTED = (
    "hits=0", "SKIP: nothing ingested yet — run sh scripts/tools/run-task.sh airgap:ingest CORPUS_PVC=<pvc> first",
    "Namespace:       {namespace}", "Agent /healthz:  OK (Qdrant, embedding, and representation gate operational)",
    "Smoke Search:    SKIPPED (Collection empty — nothing ingested yet)", "Tracing:       OFF (disabled)",
    "Status:          INFRASTRUCTURE READY (Corpus not yet ingested)")


def _lane(*args: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["sh", str(LANE), *args], capture_output=True, text=True, check=False,
                          env={"PATH": os.environ["PATH"], **env})


def _lane_release(tmp_path: Path, keypairs: dict[str, Path]) -> tuple[dict[str, Path | str], Path, Path]:
    """An upstream release that ships the release tools and the agent's version line, its
    bundle in a handoff directory, and that release installed from it: the Kind job's shape."""
    from tests.helpers_airgap import write_signed_manifest

    checks = gi.rehearsal_checks()
    line = checks.MARKER_LINE.search((REPO / _AGENT_APP).read_text(encoding="utf-8"))
    assert line is not None
    extra = {rel: (REPO / rel).read_bytes() for rel in _LANE_RELEASE_FILES}
    extra[_AGENT_APP] = b"lifespan = None\n" + line.group(0).encode() + b"\n"
    extra["scripts/tools/run-task.sh"] = _STAGE_RUNNER.encode()
    extra["scripts/tools/install-task.sh"] = b'#!/bin/sh\n[ "$1" = --archive ] && [ -f "$2" ] && [ "$#" -eq 2 ]\n'
    fx = _build_fixture(tmp_path, keypairs, factory_images=True, extra_files=extra)
    handoff = tmp_path / "handoff"
    handoff.mkdir()
    base_tar = handoff / Path(fx["base_tar"]).name
    shutil.move(str(fx["base_tar"]), base_tar)
    installed = tmp_path / "installed" / "qdrant-pdf-rag"
    installed.parent.mkdir()
    _git(tmp_path, "clone", "-q", str(fx["remote"]), str(installed))
    _git(installed, "checkout", "-q", "--detach", str(fx["base_sha"]))
    # Installed, the workspace holds the bundle's own MANIFEST: a rehearsal is judged against it.
    with tarfile.open(base_tar) as tf:
        member = tf.extractfile("MANIFEST.txt")
        assert member is not None
        manifest = member.read().decode()
    assert f"sha: {fx['base_sha']}\n" in manifest and "origin: upstream\n" in manifest
    write_signed_manifest(installed / "dist", manifest, origin=None, key=keypairs["up_priv"])
    # Bootstrap copies every member into dist/: the base release's own agent archive is there.
    with tarfile.open(base_tar) as tf:
        agent = tf.extractfile(f"app-agent-{fx['base_sha']}.tar")
        assert agent is not None
        (installed / f"dist/app-agent-{fx['base_sha']}.tar").write_bytes(agent.read())
    return fx, base_tar, installed


def _factory_image(path: Path, repo: Path, commit: str, role: str = "agent") -> Path:
    """What the fixture's factory builds for one role from one commit (the ingest image's
    config is its own, as in the fixture release)."""
    def layer(directory: str) -> bytes:
        return gi.tree_layer(gi.layer_entries(f"app/{directory}", gi.tracked_files(repo, commit, directory)))

    gi.make_app_image(path, src_layer=layer("src"), scripts_layer=layer("scripts"),
                      workdir="/work" if role == "ingest" else "/app")
    return path


def test_rehearsal_lane_prepare_runs_the_release_path_with_a_visible_src_change(
    tmp_path: Path, keypairs: dict[str, Path]
):
    checks = gi.rehearsal_checks()
    fx, base_tar, installed = _lane_release(tmp_path, keypairs)
    base_sha = str(fx["base_sha"])
    # The Kind job's environment names live registry and cluster credentials; the pack runs
    # in a process without them.
    credential = tmp_path / "live-credential"
    credential.write_text("{}", encoding="utf-8")
    env = {"HOME": str(tmp_path), "SNEAKERNET_TRUSTED_PUB": str(keypairs["up_pub"]),
           "KUBECONFIG": str(credential), "REGISTRY_AUTH_FILE": str(credential)}
    state = tmp_path / "state"

    proc = _lane("prepare", str(installed), str(base_tar), str(state), env=env)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    values = dict(line.split("=", 1) for line in (state / "state.env").read_text().splitlines())
    sha, version = values["FORK_SHA"], values["MARKER_VERSION"]
    assert values["BASE_SHA"] == base_sha and values["MARKER_BASE"] == "0.1.0"
    assert re.fullmatch(r"0\.1\.0\+gap-rehearsal\.[0-9a-f]{12}", version)
    assert f"prepared: commit {sha}, release identity {values['IDENTITY']}, marked version {version}" in proc.stdout

    # The second workspace is the tagged commit, bootstrapped from the signed gap bundle.
    workspace = state / "gapbox/qdrant-pdf-rag"
    assert _git(workspace, "rev-parse", "HEAD").stdout.strip() == sha
    # A second fresh workspace holds the same signed members, for the promotion.
    promoted = state / "gapbox/qdrant-pdf-rag-promoted"
    assert sorted(p.name for p in (state / "gapbox").iterdir()) == ["qdrant-pdf-rag", "qdrant-pdf-rag-promoted"]
    assert _git(promoted, "rev-parse", "HEAD").stdout.strip() == sha
    assert (promoted / "dist/SHA256SUMS").read_bytes() == (workspace / "dist/SHA256SUMS").read_bytes()
    assert (promoted / f"dist/app-agent-{sha}.tar").read_bytes() == (workspace / f"dist/app-agent-{sha}.tar").read_bytes()
    assert not (promoted / "dist/gap-promotion.txt").exists()
    changed = _git(workspace, "diff", "--name-only", base_sha, sha).stdout.split()
    assert changed == ["gap/README.md", "gap/patches.md", _AGENT_APP]
    marked = (workspace / _AGENT_APP).read_bytes()
    assert f'version="{version}"'.encode() in marked and hashlib.sha256(marked).hexdigest() == values["MARKER_SHA256"]
    manifest = release.parse_manifest((workspace / "dist/MANIFEST.txt").read_text(encoding="utf-8"))[0]
    assert (manifest["origin"], manifest["signed"], manifest["gap_base"], manifest["sha"]) == (
        "gap", "ephemeral", base_sha, sha)
    assert sha256_bytes((workspace / "dist/SHA256SUMS").read_bytes()) == values["IDENTITY"]

    # The release path's own verdict lines, and both controls.
    evidence = state / "evidence"
    assert f"VERIFIED {sha} {values['IDENTITY']}" in (evidence / "verify.log").read_text()
    control = (evidence / "control-classify.log").read_text()
    assert "refused\trequirements.lock.txt\t" in control and allowlist.REFUSAL_MESSAGE in control
    tamper = (evidence / "control-tamper-verify.log").read_text()
    assert f"STOP: OCI image archive app-agent-{sha}.tar failed structural or digest verification" in tamper
    assert "VERIFIED" not in tamper
    assert "classify: refused requirements.lock.txt" in proc.stdout and "refused as expected (exit 1)" in proc.stdout
    proved = [
        "control: classify refused a tagged commit that changes requirements.lock.txt (exit 1)",
        f"verify: VERIFIED {sha} {values['IDENTITY']} (src change carried by layer replacement: {_AGENT_APP})",
        ("control: verify refused a re-signed bundle whose replaced layer was changed: "
         f"STOP: OCI image archive app-agent-{sha}.tar failed structural or digest verification"),
    ]
    assert (evidence / "proved.txt").read_text().splitlines() == proved
    assert [line for line in proc.stdout.splitlines() if line.startswith("gap rehearsal proved: ")] == [
        f"gap rehearsal proved: {line}" for line in proved]

    # The key is encrypted and private, its anchor is outside every bundle and workspace, and
    # neither the key nor its passphrase reaches the evidence; the spent copies are gone.
    assert (state / "signer").stat().st_mode & 0o777 == 0o700
    assert (state / "signer/gap.key").read_text().startswith("-----BEGIN ENCRYPTED PRIVATE KEY-----")
    passphrase = (state / "signer/passphrase").read_text()
    assert len(passphrase) == 64
    for item in evidence.iterdir():
        text = item.read_text()
        assert passphrase not in text and "PRIVATE KEY" not in text, item.name
    assert not any((state / name).exists() for name in ("work", "tampered", "scratch"))

    # The differential on what the lane packed: equal to a factory build of the tagged commit,
    # and not to one of the base commit.
    replaced = workspace / f"dist/app-agent-{sha}.tar"
    expect = {f"app/{_AGENT_APP}": values["MARKER_SHA256"]}
    same = checks.compare_images(replaced, _factory_image(tmp_path / "factory.tar", state / "fork", sha), expect)
    assert same.differences == []
    stale = checks.compare_images(replaced, _factory_image(tmp_path / "stale.tar", state / "fork", base_sha), expect)
    assert stale.differences == [f"layer 2: app/{_AGENT_APP}: size, sha256 differ"]

    # One state directory per rehearsal: a second prepare changes nothing.
    again = _lane("prepare", str(installed), str(base_tar), str(state), env=env)
    assert again.returncode == 1 and "already exists; one directory per rehearsal" in again.stderr
    assert (state / "state.env").read_text().count(sha) == 1


def _kind_airgap_env(tmp_path: Path, lane: str) -> str:
    """airgap.env as the Kind job writes it for one lane: the example file bootstrap copies, then
    the job's own steps (run here as written, with the lane name filled in)."""
    import yaml

    text = (REPO / ".github/workflows/e2e.yml").read_text(encoding="utf-8")
    steps = yaml.safe_load(text)["jobs"]["kind-live-rehearsal"]["steps"]
    step = next(s for s in steps if s.get("name") == "Operator airgap.env (Kind stand-ins, never prod values)")
    script = step["run"].replace("${{ matrix.lane }}", lane)
    assert "${{" not in script
    box = tmp_path / f"kind-{lane}"
    workspace = box / "gapbox/qdrant-pdf-rag"
    workspace.mkdir(parents=True)
    shutil.copy2(REPO / "airgap.env.example", workspace / "airgap.env")
    subprocess.run(["bash", "-e", "-c", script], cwd=box, check=True, capture_output=True, env={
        "PATH": os.environ["PATH"], "SHA": "0123456789ab" + "c" * 28, "GITHUB_ENV": str(box / "github-env")})
    pull = "s|^PULL_SECRET=.*|PULL_SECRET=rehearsal-pull|"
    assert f"sed -i '{pull}' gapbox/qdrant-pdf-rag/airgap.env" in text
    subprocess.run(["sed", "-i", pull, str(workspace / "airgap.env")], check=True)
    return (workspace / "airgap.env").read_text(encoding="utf-8")


def _lane_calls(cluster: Path) -> list[str]:
    """The cluster and stage calls of one rehearse run, in order, one word or two each."""
    out: list[str] = []
    for line in (cluster / "calls.log").read_text().splitlines():
        call = json.loads(line)
        if call[0] == "stage":
            label = f"{call[1]} asked" if call[2] == "asked" else f"{call[1]} ran in {call[2]} at {call[3][:7]}"
        elif call[0] == "registry":
            label = f"registry manifest {call[1].rpartition('@sha256:')[2][:12]}"
        elif call[:2] == ["create", "namespace"]:
            label = f"namespace {call[2]}"
        else:
            ns, verb, rest = call[1], call[2], call[3:]
            if verb == "get" and rest[0] in ("secret", "configmap", "networkpolicy") and "-o" in rest:
                label = f"read {rest[0]}/{rest[1]} of {ns}"
            elif verb == "get" and rest[0] == "service":
                label = f"service {rest[1]} of {ns}?"
            elif verb in ("create", "apply"):
                label = f"{verb} in {ns}"
            elif verb == "get" and rest[0] == "deployments,statefulsets,pods":
                label = f"workloads of {ns}"
            elif verb == "get" and rest[1:3] == ["-o", "json"]:
                label = f"emptiness of {ns}"
            elif verb == "exec" and rest[-1] == "smoke-report":
                label = f"smoke in {ns}"
            elif verb == "exec":
                label = f"served by {ns}" if rest[0] == "deploy/rag-agent" else f"served by {rest[0]} of {ns}"
            elif verb == "patch":
                label = f"pull secret of {ns}"
            elif rest[0] == "serviceaccount":
                label = f"service account of {ns}"
            else:
                label = f"state of {ns}"
        if not out or out[-1] != label:
            out.append(label)
    return out


def test_rehearsal_lane_rehearses_then_promotes_rolls_back_to_the_base_and_deploys_again(
    tmp_path: Path, keypairs: dict[str, Path]
):
    checks = gi.rehearsal_checks()
    fx, base_tar, installed = _lane_release(tmp_path, keypairs)
    base_sha = str(fx["base_sha"])
    state = tmp_path / "state"
    env = {"HOME": str(tmp_path), "SNEAKERNET_TRUSTED_PUB": str(keypairs["up_pub"])}
    prepared = _lane("prepare", str(installed), str(base_tar), str(state), env=env)
    assert prepared.returncode == 0, prepared.stdout + prepared.stderr
    values = dict(line.split("=", 1) for line in (state / "state.env").read_text().splitlines())
    sha, version, identity = values["FORK_SHA"], values["MARKER_VERSION"], values["IDENTITY"]
    live, rehearsal, canary = "rag-kind-0123456789ab", "rag-kind-0123456789ab-gap", "Y2FuYXJ5LXNlY3JldA=="
    tools = tmp_path / "tools"
    tools.mkdir()
    kubectl = tmp_path / "kubectl"
    for path, text in ((kubectl, _LANE_KUBECTL), (tools / "skopeo", _LANE_SKOPEO)):
        path.write_text(text, encoding="utf-8")
        path.chmod(0o755)
    # The job's own file for this lane: the example's commented, empty and defaulted lines included.
    # Its IMAGE_SHA is the installed commit, as in the job.
    layouts = {lane: _kind_airgap_env(tmp_path, lane).replace("IMAGE_SHA=0123456789ab" + "c" * 28, f"IMAGE_SHA={base_sha}")
               + f"KC={kubectl}\n" for lane in ("gap-rehearsal", "shared-gateway")}
    assert "\nGATEWAY_BASE_URL=   " in layouts["gap-rehearsal"] and "# shared API base" in layouts["gap-rehearsal"]
    assert "\nEMBED_BASE_URL=https://test-gateway:4000/v1\n" in layouts["gap-rehearsal"]
    assert "\nGATEWAY_BASE_URL=https://test-gateway:4000/v1\n" in layouts["shared-gateway"]
    assert "\nEMBED_BASE_URL=" not in layouts["shared-gateway"]
    assert f"\nIMAGE_SHA={base_sha}\n" in layouts["gap-rehearsal"]
    (installed / "airgap.env").write_text(layouts["gap-rehearsal"], encoding="utf-8")
    copied = [("secret", "test-gateway-keys"), ("secret", "rehearsal-pull"), ("configmap", "test-gateway-ca"),
              ("secret", "openobserve-credentials")]
    objects = {f"{live}/{kind}/{name}": {
        "apiVersion": "v1", "kind": kind.capitalize().replace("map", "Map"), "data": {"value": canary},
        "metadata": {"name": name, "namespace": live, "uid": "u-3", "resourceVersion": "9"}}
        for kind, name in copied}
    objects[f"{live}/networkpolicy/rehearsal-default-deny-egress"] = _INSTALLED_POLICY
    # The registry holds one manifest per release: it names the config of that release's agent
    # archive (a push recompresses layers, so the registry's manifest is not the archive's own),
    # and a pod's image id is that manifest's digest.
    registry = tmp_path / "registry"
    registry.mkdir()
    archives = {base_sha: installed / f"dist/app-agent-{base_sha}.tar",
                sha: state / f"gapbox/qdrant-pdf-rag/dist/app-agent-{sha}.tar"}
    configs = {commit: checks.archive_config_digest(path) for commit, path in archives.items()}
    assert configs[base_sha] != configs[sha]
    digests, images = {}, {}
    for commit, config in configs.items():
        manifest = json.dumps({"schemaVersion": 2, "mediaType": gi.OCI_MANIFEST, "config": {"digest": config},
                               "layers": [{"digest": "sha256:" + "5" * 64}]}).encode()
        digests[commit] = hashlib.sha256(manifest).hexdigest()
        (registry / digests[commit]).write_bytes(manifest)
        images[commit] = f"kind-registry:5000/qdrant-pdf-rag-agent@sha256:{digests[commit]}"
    releases = {base_sha: {"image": images[base_sha], "version": "0.1.0"}, sha: {"image": images[sha], "version": version}}
    smoke = [line.format(namespace=live) for line in _SMOKE_REPORT]

    def rehearse(name: str, lane_env: dict[str, str] | None = None, **changes: object,
                 ) -> tuple[subprocess.CompletedProcess[str], Path]:
        cluster = tmp_path / name
        cluster.mkdir()
        (cluster / "cluster.json").write_text(json.dumps({
            "context": "kind-rehearsal", "objects": objects, "rehearsal": {}, "services": [f"{live}/test-gateway"],
            "running": {live: base_sha}, "releases": releases, "smoke": smoke, **changes}), encoding="utf-8")
        proc = _lane("rehearse", str(installed), str(state), rehearsal, env={
            **env, "PATH": f"{tools}:{os.environ['PATH']}", "KUBECTL": str(kubectl), "FAKE_CLUSTER": str(cluster),
            "FAKE_REGISTRY": str(registry), "GITHUB_STEP_SUMMARY": str(cluster / "summary"), **(lane_env or {})})
        return proc, cluster

    # After the rollback one pod of the promoted release is still being deleted when the lane
    # first lists the pods: it lists again instead of judging, or reading, a pod that is leaving.
    short, base_short = sha[:7], base_sha[:7]
    proc, cluster = rehearse("green", faults={"state": {f"{live}#2": {"leaving": 1}}})

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert proc.stderr.count("not settled yet: 1 agent pod(s) of an earlier rollout are still being deleted") == 1
    assert _lane_calls(cluster) == [
        # Undeclared, the stage is refused by the release's own guard before it does anything.
        "airgap:load asked",
        f"namespace {rehearsal}",
        *[step for kind, name in copied for step in (f"read {kind}/{name} of {live}", f"create in {rehearsal}")],
        f"service account of {rehearsal}", f"pull secret of {rehearsal}",
        f"read networkpolicy/rehearsal-default-deny-egress of {live}",
        f"service test-gateway of {live}?", f"apply in {rehearsal}",
        f"emptiness of {rehearsal}",
        f"workloads of {live}",
        "airgap:load asked", f"airgap:load ran in {rehearsal} at {short}",
        "airgap:deploy asked", f"airgap:deploy ran in {rehearsal} at {short}",
        f"served by {rehearsal}", f"served by {live}", f"workloads of {live}",
        # The rehearsal pods' image, through the registry, against the gap bundle's archive.
        f"workloads of {rehearsal}", f"registry manifest {digests[sha][:12]}",
        # Promotion: the same release from its second workspace, into the installed namespace.
        "airgap:load asked", f"airgap:load ran in {live} at {short}",
        "airgap:deploy asked", f"airgap:deploy ran in {live} at {short}",
        f"workloads of {live}", f"registry manifest {digests[sha][:12]}", f"served by pod/rag-agent-{short}-1 of {live}",
        # Rollback: the base release's own workspace deploys, and its pods, version and smoke are read.
        "airgap:deploy asked", f"airgap:deploy ran in {live} at {base_short}",
        f"workloads of {live}", f"registry manifest {digests[base_sha][:12]}",
        f"served by pod/rag-agent-{base_short}-2 of {live}", "airgap:smoke asked", f"smoke in {live}",
        # The next ordinary operation: the gap release again.
        "airgap:deploy asked", f"airgap:deploy ran in {live} at {short}",
        f"workloads of {live}", f"registry manifest {digests[sha][:12]}", f"served by pod/rag-agent-{short}-3 of {live}",
    ]
    evidence = state / "evidence"
    refused = (evidence / "control-undeclared-load.log").read_text()
    assert "FAIL: this checkout is a gap release (origin: gap): it runs only as a declared rehearsal" in refused
    assert f"REHEARSE READY namespace={rehearsal} registry=kind-registry:5000 context=kind-rehearsal " in (
        evidence / "rehearse-check.log").read_text()
    assert (evidence / "marker-rehearsal.txt").read_text() == f"marker: the agent serves OpenAPI version {version}\n"
    assert (evidence / "marker-installed.txt").read_text() == "marker: the agent serves OpenAPI version 0.1.0\n"
    assert f"==> Gap release rehearsal: namespace={rehearsal} registry=kind-registry:5000" in proc.stdout
    # The copies of the platform's objects went to the rehearsal namespace only, and what was
    # read from its Secrets is nowhere under the state directory afterwards.
    written = [json.loads(line) for line in (cluster / "written.jsonl").read_text().splitlines()]
    assert {item["namespace"] for item in written} == {rehearsal}
    assert [item["document"]["metadata"] for item in written[:4]] == [{"name": name} for _, name in copied]
    assert written[4]["document"]["items"][0] == {
        "apiVersion": "v1", "kind": "Service", "metadata": {"name": "test-gateway"},
        "spec": {"type": "ExternalName", "externalName": f"test-gateway.{live}.svc.cluster.local"}}
    assert not (state / "private").exists()
    for item in state.rglob("*"):
        if item.is_file() and ".git" not in item.parts and item.suffix != ".tar":
            assert canary.encode() not in item.read_bytes(), item
    # Each stage ran under its own declaration: the promotion with the release identity, the
    # rollback from the upstream workspace with none, the redeploy on the promotion's record.
    promoted = state / "gapbox/qdrant-pdf-rag-promoted"
    marker = (promoted / "dist/gap-promotion.txt").read_text().splitlines()
    assert marker[:2] == ["gap_promotion: 1", f"release_identity: {identity}"] and f"namespace: {live}" in marker
    assert f"==> Gap release promotion: release identity {identity} (the record must show its rehearsal passed)" in proc.stdout
    assert f"==> Gap release promotion: release identity {identity} (recorded at promotion in dist/gap-promotion.txt)" in (
        proc.stdout)
    assert not (installed / "dist/gap-promotion.txt").exists()
    # The ids and digests the lane compared are in the retained evidence, stage by stage.
    expected = {"rehearsal": (rehearsal, sha, base_sha, "rag-agent-" + short + "-1", None),
                "promotion": (live, sha, base_sha, "rag-agent-" + short + "-1", None),
                "rollback": (live, base_sha, sha, "rag-agent-" + base_short + "-2", "the base release ran before the rehearsal"),
                "redeploy": (live, sha, base_sha, "rag-agent-" + short + "-3", "the promotion's pods ran")}
    for stage, (namespace, commit, other, pod, compared) in expected.items():
        record = json.loads((evidence / f"images-{stage}.json").read_text())
        wanted = {
            "stage": stage, "namespace": namespace, "workload": "Deployment/rag-agent", "replicas": 1,
            "pods": [{"pod": pod, "image_id": images[commit]}],
            "registry_manifest_digest": "sha256:" + digests[commit], "registry_manifest_config_digest": configs[commit],
            "archive": f"app-agent-{commit}.tar", "archive_config_digest": configs[commit],
            "other_archive": f"app-agent-{other}.tar", "other_archive_config_digest": configs[other],
            "equal": True, "problems": []}
        if compared:
            wanted.update(image_ids_compared_with=compared, image_ids_compared=[images[commit]])
        assert record == wanted, stage
    for item in evidence.iterdir():
        text = item.read_text()
        assert "PRIVATE KEY" not in text and canary not in text and (state / "signer/passphrase").read_text() not in text, item
    # The verdicts the run observed are in its log, its evidence and the job summary alike.

    def image_line(commit: str) -> str:
        return (f"agent image: 1 of 1 rag-agent pods are ready and run {images[commit]}; the registry manifest under "
                f"that digest has the config {configs[commit]}, the config of app-agent-{commit}.tar")

    manifest_sha256 = hashlib.sha256((installed / "dist/MANIFEST.txt").read_bytes()).hexdigest()
    sums_sha256 = hashlib.sha256((installed / "dist/SHA256SUMS").read_bytes()).hexdigest()
    proved = [
        "control: an undeclared airgap:load from the gap workspace was refused by the stage guard (exit 1)",
        (f"rehearse-check: REHEARSE READY namespace={rehearsal} registry=kind-registry:5000 context=kind-rehearsal "
         "qdrant_release=qdrant app_release=mainframe-rag"),
        f"declared rehearsal: airgap:load and airgap:deploy of {sha} into {rehearsal} succeeded",
        (f"rehearsal namespace {rehearsal}, read inside the running agent pod: "
         f"marker: the agent serves OpenAPI version {version}"),
        f"installed namespace {live}, read inside the running agent pod: marker: the agent serves OpenAPI version 0.1.0",
        f"installed namespace {live}: installed release unchanged: 2 workloads and pods",
        (f"promotion: airgap:load and airgap:deploy of {sha} into {live}, declared with the release identity {identity}, "
         "succeeded"),
        f"installed namespace {live} after the promotion: {image_line(sha)}",
        (f"installed namespace {live} after the promotion, read inside each of its 1 running agent pods: "
         f"marker: the agent serves OpenAPI version {version}"),
        f"rollback: airgap:deploy of {base_sha} from the base release's own workspace into {live} succeeded",
        (f"installed namespace {live} after the rollback: {image_line(base_sha)}; the same image id as the base "
         "release ran before the rehearsal"),
        (f"installed namespace {live} after the rollback, read inside each of its 1 running agent pods: "
         "marker: the agent serves OpenAPI version 0.1.0"),
        (f"installed namespace {live} after the rollback: smoke: /healthz ok and the search returned hits "
         "(airgap:smoke reported ACCEPTANCE CRITERIA PASSED)"),
        (f"installed workspace after the rollback: installed release facts: commit {base_sha} with no tracked change, "
         f"MANIFEST sha256 {manifest_sha256} (origin: upstream, sha: {base_sha}), SHA256SUMS sha256 {sums_sha256}, "
         f"no promotion marker, NAMESPACE={live} INTERNAL_REGISTRY=kind-registry:5000 IMAGE_SHA={base_sha}; "
         "all as before the promotion"),
        (f"redeploy after the rollback: airgap:deploy of {sha} from the promoted workspace into {live}, with no "
         "declaration, succeeded"),
        f"installed namespace {live} after the redeploy: {image_line(sha)}; the same image id as the promotion's pods ran",
        (f"installed namespace {live} after the redeploy, read inside each of its 1 running agent pods: "
         f"marker: the agent serves OpenAPI version {version}"),
    ]
    assert (evidence / "proved.txt").read_text().splitlines()[-len(proved):] == proved
    assert (cluster / "summary").read_text().splitlines() == [f"- gap rehearsal proved: {line}" for line in proved]
    assert [line for line in proc.stdout.splitlines() if line.startswith("gap rehearsal proved: ")] == [
        f"gap rehearsal proved: {line}" for line in proved]

    # The shared-gateway layout names no per-operation URL: the tooling's own fallback gives the
    # same endpoints, so the same objects and the same alias. A bare host that is no Service of
    # the installed namespace gets no alias.
    (installed / "airgap.env").write_text(layouts["shared-gateway"], encoding="utf-8")
    proc, cluster = rehearse("shared")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _lane_calls(cluster)[1:13] == _lane_calls(tmp_path / "green")[1:13]
    proc, cluster = rehearse("elsewhere", services=[])
    assert proc.returncode == 0, proc.stdout + proc.stderr
    applied = [json.loads(line) for line in (cluster / "written.jsonl").read_text().splitlines()][4]["document"]
    assert [item["kind"] for item in applied["items"]] == ["NetworkPolicy"]
    (installed / "airgap.env").write_text(layouts["gap-rehearsal"], encoding="utf-8")

    # Each of these stops the lane, and the stopped lane leaves no Secret copy behind either.
    rolled_back = f"rollback: airgap:deploy of {base_sha} from the base release's own workspace into {live} succeeded"
    redeployed = f"redeploy after the rollback: airgap:deploy of {sha} from the promoted workspace into {live}"
    for name, changes, message, last, last_proved in (
        ("stale", {"versions": {rehearsal: "0.1.0"}},
         "the agent does not serve the expected OpenAPI version", f"served by {rehearsal}", "declared rehearsal: "),
        ("moved", {"faults": {"moved": True}},
         "the rehearsal changed the installed release: Pod/rag-agent-abc", f"workloads of {live}", "installed namespace "),
        ("occupied", {"rehearsal": {"pods": [{"kind": "Pod", "metadata": {"name": "left-over"}}]}},
         f"target namespace {rehearsal} is not empty (1 existing object(s))", f"emptiness of {rehearsal}", "control: "),
        # The rollback deploy succeeds, yet the pods still run the gap release's image.
        ("not-restored", {"faults": {"lost": {live: [2]}}},
         (f"the running image is not app-agent-{base_sha}.tar: the config digests differ; the image ids are not the ones "
          "the base release ran before the rehearsal"), f"registry manifest {digests[sha][:12]}", rolled_back),
        # The base images run, yet the agent still serves the marked version.
        ("still-served", {"faults": {"state": {f"{live}#2": {"version": version}}}},
         "the agent does not serve the expected OpenAPI version", f"served by pod/rag-agent-{base_short}-2 of {live}",
         f"installed namespace {live} after the rollback: agent image: "),
        ("not-ready", {"faults": {"state": {f"{live}#2": {"ready": False}}}},
         f"the agent container of pod rag-agent-{base_short}-2 is not ready", f"workloads of {live}", rolled_back),
        # A smoke that found nothing ingested exits 0 and proves nothing.
        ("no-hits", {"smoke": [line.format(namespace=live) for line in _SMOKE_NOTHING_INGESTED]},
         "the smoke found nothing ingested: its search proved nothing", f"smoke in {live}",
         f"installed namespace {live} after the rollback, read inside each of its 1 running agent pods: "),
        ("smoke-fails", {"smoke_rc": 1},
         "airgap:smoke from the base release's workspace failed after the rollback", f"smoke in {live}",
         f"installed namespace {live} after the rollback, read inside each of its 1 running agent pods: "),
        # After the rollback the same release must deploy again: a redeploy the cluster does not apply.
        ("not-redeployed", {"faults": {"lost": {live: [3]}}},
         f"the running image is not app-agent-{sha}.tar: the config digests differ",
         f"registry manifest {digests[base_sha][:12]}", redeployed),
    ):
        proc, cluster = rehearse(name, **changes)
        calls = _lane_calls(cluster)
        assert proc.returncode == 1 and message in proc.stderr, (name, proc.stderr)
        assert calls[-2:] == [last, f"state of {rehearsal}"], (name, calls)
        assert not (state / "private").exists(), name
        # The last verdict in the job summary is the last fact the run observed, never a later one.
        assert (cluster / "summary").read_text().splitlines()[-1].startswith(f"- gap rehearsal proved: {last_proved}"), name
    # What a failed comparison saw is retained too.
    record = json.loads((evidence / "images-redeploy.json").read_text())
    assert record["equal"] is False and record["pods"][0]["image_id"] == images[base_sha]
    assert record["archive_config_digest"] == configs[sha] and record["registry_manifest_config_digest"] == configs[base_sha]
    assert "airgap:load ran" not in " ".join(_lane_calls(tmp_path / "occupied"))  # an occupied namespace is never loaded into

    # The redeploy declares nothing: with no record of the promotion in its workspace, the release's
    # own stage guard refuses it, so the lane's promotion declaration did not reach that stage.
    (promoted / "dist/gap-promotion.txt").unlink()
    proc, cluster = rehearse("unrecorded", lane_env={"FAKE_UNRECORDED_PROMOTION": "1"})
    assert proc.returncode == 1 and checks.STAGE_GUARD_REFUSAL in proc.stderr, proc.stderr
    assert _lane_calls(cluster)[-2:] == ["airgap:deploy asked", f"state of {rehearsal}"]
    assert (cluster / "summary").read_text().splitlines()[-1].startswith(
        "- gap rehearsal proved: installed workspace after the rollback: installed release facts: ")
    assert not (promoted / "dist/gap-promotion.txt").exists()


_FAKE_SKOPEO = """#!/bin/sh
set -eu
[ "$1 $2" = "copy --quiet" ] && [ "$#" -eq 4 ]
printf '["export", "%s"]\\n' "$3" >> "$FAKE_CLUSTER/calls.log"
role=${3#docker-daemon:gap-rehearsal/}
cp "$FAKE_BUILT/${role%%:*}.tar" "${4#oci-archive:}"
"""


def test_rehearsal_lane_differential_builds_each_role_from_the_tagged_commit_and_compares_it(
    tmp_path: Path, keypairs: dict[str, Path]
):
    """The factory build and the image export are stood in for (a recorded build, an archive
    the test made); the checkout, the build's inputs, the comparison and the verdicts are the lane's."""
    _, base_tar, installed = _lane_release(tmp_path, keypairs)
    state = tmp_path / "state"
    env = {"HOME": str(tmp_path), "SNEAKERNET_TRUSTED_PUB": str(keypairs["up_pub"])}
    prepared = _lane("prepare", str(installed), str(base_tar), str(state), env=env)
    assert prepared.returncode == 0, prepared.stdout + prepared.stderr
    values = dict(line.split("=", 1) for line in (state / "state.env").read_text().splitlines())
    sha = values["FORK_SHA"]
    inputs, tools, built = tmp_path / "inputs", tmp_path / "tools", tmp_path / "built"
    for directory in (inputs / "wheelhouse", inputs / "bm25-weights", tools, built):
        directory.mkdir(parents=True)
    (tools / "skopeo").write_text(_FAKE_SKOPEO, encoding="utf-8")
    (tools / "skopeo").chmod(0o755)
    run_env = {**env, "PATH": f"{tools}:{os.environ['PATH']}", "FAKE_CLUSTER": str(tmp_path), "FAKE_BUILT": str(built),
               "GITHUB_STEP_SUMMARY": str(tmp_path / "summary")}
    for role in ("agent", "ingest"):
        _factory_image(built / f"{role}.tar", state / "fork", sha, role)

    proc = _lane("differential", str(state), str(inputs / "wheelhouse"), sys.executable, env=run_env)
    assert proc.returncode == 1 and "does not hold the build's wheelhouse and bm25-weights" in proc.stderr
    proc = _lane("differential", str(state), str(inputs), sys.executable, env=run_env)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    calls = [json.loads(line) for line in (tmp_path / "calls.log").read_text().splitlines()]
    assert calls == [step for role in ("agent", "ingest") for step in (
        ["build", sha, (f"artifacts:image ROLE={role} IMAGE_NAME=gap-rehearsal/{role} IMAGE_TAG={sha} "
                        f"BUNDLE_DIR={inputs} PY={sys.executable}")],
        ["export", f"docker-daemon:gap-rehearsal/{role}:{sha}"])]
    # The build ran in a clean checkout of the tagged commit, not in either workspace.
    assert _git(state / "factory", "status", "--porcelain").stdout == ""
    evidence = state / "evidence"
    proved = (evidence / "proved.txt").read_text().splitlines()[-2:]
    for role, line in zip(("agent", "ingest"), proved, strict=True):
        report = json.loads((evidence / f"differential-{role}.json").read_text())
        assert (report["equal"], report["differences"], report["shown"]) == (True, 0, [])
        assert line.startswith(f"{role} image of {sha}, layer-replaced against a factory build: differential: equal over ")
    assert (tmp_path / "summary").read_text().splitlines() == [f"- gap rehearsal proved: {line}" for line in proved]
    assert not list(state.glob("factory-*.tar"))

    # A factory build of another tree is a red lane that names the file, and proves nothing.
    shutil.rmtree(state / "factory")
    _factory_image(built / "agent.tar", state / "fork", values["BASE_SHA"])
    proc = _lane("differential", str(state), str(inputs), sys.executable, env=run_env)
    assert proc.returncode == 1
    assert f"layer 2: app/{_AGENT_APP}: size, sha256 differ" in proc.stderr
    assert "differs from the factory build in 1 place(s)" in proc.stderr
    assert json.loads((evidence / "differential-agent.json").read_text())["equal"] is False
    assert (evidence / "proved.txt").read_text().splitlines()[-2:] == proved


def test_rehearsal_lane_stops_before_packing_when_the_agent_has_no_single_version_line(
    tmp_path: Path, keypairs: dict[str, Path]
):
    _, base_tar, installed = _lane_release(tmp_path, keypairs)
    app = installed / _AGENT_APP
    app.write_text(app.read_text() * 2, encoding="utf-8")
    _git(installed, "commit", "-q", "-am", "two version lines")
    state = tmp_path / "state"

    proc = _lane("prepare", str(installed), str(base_tar), str(state),
                 env={"HOME": str(tmp_path), "SNEAKERNET_TRUSTED_PUB": str(keypairs["up_pub"])})

    assert proc.returncode == 1
    assert "holds 2 lines that set the agent's OpenAPI version; exactly one is expected" in proc.stderr
    assert not (state / "work").exists() and not (state / "state.env").exists()
    assert _git(state / "fork", "tag", "--list", "gap-rehearsal-*").stdout == ""


def test_rehearsal_lane_arguments_and_missing_inputs(tmp_path: Path):
    env = {"HOME": str(tmp_path)}
    for args in ((), ("promote",), ("prepare", "a"), ("rehearse", "a", "b"), ("differential", "a")):
        proc = _lane(*args, env=env)
        assert proc.returncode == 2 and proc.stderr.startswith("gap_rehearsal.sh prepare <installed-workspace>"), args
    workspace, state = tmp_path / "workspace", tmp_path / "state"
    workspace.mkdir()
    state.mkdir()
    bundle = tmp_path / "bundle.tar"
    bundle.write_bytes(b"")
    cases = [
        (("prepare", str(workspace), str(bundle), str(tmp_path / "new")), {}, "SNEAKERNET_TRUSTED_PUB"),
        (("prepare", str(workspace), str(bundle), str(tmp_path / "new")),
         {"SNEAKERNET_TRUSTED_PUB": str(bundle)}, "is not an installed release workspace"),
        (("prepare", str(workspace), str(tmp_path / "absent.tar"), str(tmp_path / "new")),
         {"SNEAKERNET_TRUSTED_PUB": str(bundle)}, "is not a file"),
        (("rehearse", str(workspace), str(state), "rehearsal"),
         {"SNEAKERNET_TRUSTED_PUB": str(bundle)}, "state.env is missing (did prepare finish?)"),
        (("differential", str(state), str(workspace), "python3"), {}, "state.env is missing (did prepare finish?)"),
    ]
    for args, extra, message in cases:
        proc = _lane(*args, env={**env, **extra})
        assert proc.returncode == 1 and message in proc.stderr, (args, proc.stderr)
    assert not (tmp_path / "new").exists()


def test_rehearsal_lane_marker_changes_exactly_the_agents_served_version():
    checks = gi.rehearsal_checks()
    source = (REPO / _AGENT_APP).read_text(encoding="utf-8")

    marked, base, version = checks.apply_marker(source, "0123456789ab")

    assert version == f"{base}+gap-rehearsal.0123456789ab"
    changed = [(a, b) for a, b in zip(source.splitlines(), marked.splitlines(), strict=True) if a != b]
    assert changed == [(f'app = FastAPI(title="mainframe-rag agent", version="{base}", lifespan=lifespan)',
                        f'app = FastAPI(title="mainframe-rag agent", version="{version}", lifespan=lifespan)')]
    assert checks.openapi_version({"info": {"version": version}}) == version
    for nonce in ("", "0123456789AB", "0123456789abc", "../../etc"):
        with pytest.raises(checks.CheckFailed, match="12 lowercase hex"):
            checks.apply_marker(source, nonce)
    with pytest.raises(checks.CheckFailed, match="holds 0 lines"):
        checks.apply_marker("app = FastAPI()\n", "0123456789ab")
    for document in ({}, {"info": {}}, {"info": {"version": 1}}, []):
        with pytest.raises(checks.CheckFailed, match="no info.version"):
            checks.openapi_version(document)


def test_rehearsal_lane_refusal_checks_follow_the_release_tools_own_lines():
    checks = gi.rehearsal_checks()
    # The fixed lines the lane waits for are the tools' own.
    assert allowlist.REFUSAL_MESSAGE.startswith(checks.CLASSIFY_REFUSAL)
    assert f'die "{checks.STAGE_GUARD_REFUSAL} — export GAP_REHEARSAL_INSTALLED_WORKSPACE' in (
        REPO / "scripts/airgap/common.sh").read_text(encoding="utf-8")
    assert f"{{archive_path.name}} {checks.LAYER_DIGEST_REFUSAL}" in (
        REPO / "scripts/gap/release.py").read_text(encoding="utf-8")

    refused = f"base_sha: a\ntarget_sha: b\nrefused\trequirements.lock.txt\tlock\n{allowlist.REFUSAL_MESSAGE}\n"
    checks.classify_refused(1, refused, "requirements.lock.txt")
    for rc, log, message in (
        (0, refused, "it must exit 1"),
        (2, refused, "it must exit 1"),
        (1, refused.replace("refused\t", "allowed-no-layer\t"), "did not list requirements.lock.txt as refused"),
        (1, refused.replace("requirements.lock.txt", "locks/x.json"), "did not list requirements.lock.txt as refused"),
        (1, "refused\trequirements.lock.txt\tlock\n", "fixed refusal line"),
    ):
        with pytest.raises(checks.CheckFailed, match=message):
            checks.classify_refused(rc, log, "requirements.lock.txt")

    report = allowlist.classify_paths([_AGENT_APP, "gap/patches.md"]).to_dict()
    checks.classify_layer(report, _AGENT_APP)
    for paths, message in (
        (["gap/patches.md"], "exactly"),
        ([_AGENT_APP, "scripts/ingest.sh"], "exactly"),
        ([_AGENT_APP, "requirements.lock.txt"], "did not allow"),
    ):
        with pytest.raises(checks.CheckFailed, match=message):
            checks.classify_layer(allowlist.classify_paths(paths).to_dict(), _AGENT_APP)

    guard = checks.refusal_line("stage-guard", None)
    assert guard == checks.STAGE_GUARD_REFUSAL
    checks.expect_refusal(201, f"FAIL: {guard} — export ...", guard, None)
    for rc, log, forbid, message in (
        (0, guard, None, "it must be refused"),
        (1, "FAIL: skopeo is not installed", None, "not with the expected refusal"),
        (1, f"{guard}\nVERIFIED x y", "VERIFIED", "still printed its success line"),
    ):
        with pytest.raises(checks.CheckFailed, match=message):
            checks.expect_refusal(rc, log, guard, forbid)
    # A control that was given nothing to wait for has shown nothing.
    for nothing in ("", " \n"):
        with pytest.raises(checks.CheckFailed, match="no refusal line was given"):
            checks.expect_refusal(1, "any failure at all", nothing, None)
    # The layer control waits for the whole line, with the archive it changed.
    layer = checks.refusal_line("layer-digest", "app-agent-abc.tar")
    assert layer == "STOP: OCI image archive app-agent-abc.tar failed structural or digest verification"
    checks.expect_refusal(1, layer + "\n", layer, "VERIFIED")
    with pytest.raises(checks.CheckFailed, match="not with the expected refusal"):
        checks.expect_refusal(1, layer.replace("app-agent-", "app-ingest-"), layer, "VERIFIED")
    for name, archive in (("layer-digest", None), ("layer-digest", ""), ("stage-guard", "x.tar"), ("other", None)):
        with pytest.raises(checks.CheckFailed, match="no such refusal line"):
            checks.refusal_line(name, archive)


_INSTALLED_POLICY = {
    "apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
    "metadata": {"name": "rehearsal-default-deny-egress", "namespace": "rag-kind-0123456789ab", "uid": "u-1"},
    "spec": {
        "podSelector": {"matchExpressions": [{"key": "app", "operator": "NotIn", "values": ["rag-openwebui"]}]},
        "policyTypes": ["Egress"],
        "egress": [
            {"to": [{"podSelector": {}}]},
            {"to": [{"ipBlock": {"cidr": "172.18.0.0/16"}}], "ports": [{"port": 6443, "protocol": "TCP"}]},
        ],
    },
}


def test_rehearsal_lane_settings_are_the_workspaces_own_resolution(tmp_path: Path):
    """The lane reads a workspace's settings through that workspace's common.sh, so the Kind
    job's airgap.env (the example file with its commented, empty lines) means what it means to
    the deploy; the records it gets back are read exactly."""
    checks = gi.rehearsal_checks()
    assert checks.settings_values(b"NAMESPACE=a\0EMBED_BASE_URL=https://h/v1?x=1 # not a comment\0PULL_SECRET=\0") == {
        "NAMESPACE": "a", "EMBED_BASE_URL": "https://h/v1?x=1 # not a comment", "PULL_SECRET": ""}
    for cut in (b"", b"NAMESPACE=a", b"NAMESPACE\0", b"=a\0"):
        with pytest.raises(checks.CheckFailed, match="resolved settings"):
            checks.settings_values(cut)
    with pytest.raises(checks.CheckFailed, match="IMAGE_SHA was not resolved"):
        checks.setting({"NAMESPACE": "a"}, "IMAGE_SHA")

    # An empty optional URL, a platform host name, an address and a value no URL reader accepts
    # are the deploy's to judge: none is refused here and none gets an alias.
    assert checks.gateway_hosts({
        "EMBED_BASE_URL": "https://test-gateway:4000/v1", "LLM_BASE_URL": "", "GATEWAY_BASE_URL": "# a comment",
        "RERANK_BASE_URL": "https://rerank.platform.example:8443/v1", "CONTEXT_LLM_BASE_URL": "http://[::1]:8000/v1",
    }) == ["test-gateway"]
    assert checks.gateway_hosts({"EMBED_BASE_URL": "https://Bad_Host:4000/v1", "LLM_BASE_URL": "http://[::1"}) == []
    assert checks.gateway_hosts({}) == []
    named = {"GATEWAY_API_KEY_SECRET": "test-gateway-keys", "PULL_SECRET": "rehearsal-pull",
             "GATEWAY_CA_CONFIGMAP": "test-gateway-ca"}
    assert checks.stand_in_objects({**named, "OTEL_BUNDLED": "1"}) == [
        ("secret", "test-gateway-keys"), ("secret", "rehearsal-pull"), ("configmap", "test-gateway-ca"),
        ("secret", "openobserve-credentials")]
    # Tracing not bundled, no pull secret: the deploy reads neither, so neither is copied.
    assert checks.stand_in_objects({**named, "PULL_SECRET": "", "OTEL_BUNDLED": "0"}) == [
        ("secret", "test-gateway-keys"), ("configmap", "test-gateway-ca")]


def test_rehearsal_namespace_gets_the_platforms_objects_and_no_workload():
    """What the lane creates before rehearse-check is of kinds that check does not count, and
    leaves the rehearsal namespace behind the installed namespace's egress boundary."""
    checks = gi.rehearsal_checks()

    listed = checks.stand_in_manifests(["test-gateway"], "rag-kind-0123456789ab", _INSTALLED_POLICY)

    kinds = [item["kind"] for item in listed["items"]]
    assert kinds == ["Service", "NetworkPolicy"]
    assert not {kind.lower() + "s" for kind in kinds} & {k.split(".")[0] for k in release._REHEARSAL_KINDS}
    # A bare Service name resolves only in its own namespace: the same name (the TLS name)
    # points at the installed namespace's stand-in. A platform host name needs no alias.
    assert listed["items"][0] == {
        "apiVersion": "v1", "kind": "Service", "metadata": {"name": "test-gateway"},
        "spec": {"type": "ExternalName",
                 "externalName": "test-gateway.rag-kind-0123456789ab.svc.cluster.local"}}
    policy = listed["items"][1]
    assert policy["metadata"] == {"name": "gap-rehearsal-default-deny-egress"}
    assert policy["spec"]["podSelector"] == _INSTALLED_POLICY["spec"]["podSelector"]
    assert policy["spec"]["policyTypes"] == ["Egress"]
    assert policy["spec"]["egress"] == [*_INSTALLED_POLICY["spec"]["egress"], {"to": [{
        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "rag-kind-0123456789ab"}},
        "podSelector": {}}]}]
    assert release.check_rendered_egress({"items": [policy]}) == [policy]

    # No boundary to copy means no rehearsal, not a rehearsal without one.
    for broken, message in (
        ({**_INSTALLED_POLICY, "kind": "ConfigMap"}, "is not a NetworkPolicy"),
        ({**_INSTALLED_POLICY, "spec": {"podSelector": {}, "policyTypes": ["Ingress"]}}, "does not restrict egress"),
        ({**_INSTALLED_POLICY, "spec": {"policyTypes": ["Egress"], "egress": [{"ports": [{"port": 443}]}]}},
         "allows every destination"),
        ({**_INSTALLED_POLICY, "spec": {"policyTypes": ["Egress"], "egress": [{"to": []}]}},
         "allows every destination"),
    ):
        with pytest.raises(checks.CheckFailed, match=message):
            checks.stand_in_manifests(["test-gateway"], "rag-kind-0123456789ab", broken)
    with pytest.raises(checks.CheckFailed, match="not a namespace name"):
        checks.stand_in_manifests([], "Not_A_Namespace", _INSTALLED_POLICY)
    with pytest.raises(checks.CheckFailed, match="not a Service name"):
        checks.stand_in_manifests(["a.b"], "rag-kind-0123456789ab", _INSTALLED_POLICY)
    assert [i["kind"] for i in checks.stand_in_manifests([], "rag-kind-0123456789ab", _INSTALLED_POLICY)["items"]] == [
        "NetworkPolicy"]

    secret = {"apiVersion": "v1", "kind": "Secret", "type": "Opaque", "data": {"api-key": "c2VjcmV0"},
              "metadata": {"name": "test-gateway-keys", "namespace": "rag-kind-0123456789ab", "uid": "u-2",
                           "resourceVersion": "7", "ownerReferences": [{"name": "x"}],
                           "annotations": {"kubectl.kubernetes.io/last-applied-configuration": "{}"}}}
    # A copy carries no label, so it can never read as a Helm release Secret to rehearse-check.
    assert checks.portable_object(secret) == {
        "apiVersion": "v1", "kind": "Secret", "type": "Opaque", "data": {"api-key": "c2VjcmV0"},
        "metadata": {"name": "test-gateway-keys"}}
    with pytest.raises(checks.CheckFailed, match="only a Secret or a ConfigMap"):
        checks.portable_object({"kind": "Deployment", "metadata": {"name": "rag-agent"}})


def test_rehearsal_lane_detects_any_change_to_the_installed_release():
    checks = gi.rehearsal_checks()

    def listing(generation=3, pod_uid="p-1", image="kind-registry:5000/agent@sha256:" + "a" * 64, extra=()):
        return {"kind": "List", "items": [
            {"kind": "Deployment", "metadata": {"name": "rag-agent", "uid": "d-1", "generation": generation}},
            {"kind": "StatefulSet", "metadata": {"name": "qdrant", "uid": "s-1", "generation": 1}},
            {"kind": "Pod", "metadata": {"name": "rag-agent-abc", "uid": pod_uid},
             "status": {"containerStatuses": [{"name": "agent", "imageID": image, "restartCount": 0}]}},
            *extra]}

    assert checks.unchanged(listing(), listing()) == 3
    restarted = listing()
    restarted["items"][2]["status"]["containerStatuses"][0]["restartCount"] = 1
    assert checks.unchanged(listing(), restarted) == 3  # a restart is not a change of release
    for after, name in (
        (listing(generation=4), "Deployment/rag-agent"),
        (listing(pod_uid="p-2"), "Pod/rag-agent-abc"),
        (listing(image="kind-registry:5000/agent@sha256:" + "b" * 64), "Pod/rag-agent-abc"),
        (listing(extra=({"kind": "Pod", "metadata": {"name": "new", "uid": "p-9"}},)), "Pod/new"),
    ):
        with pytest.raises(checks.CheckFailed, match=f"changed the installed release: {name}"):
            checks.unchanged(listing(), after)
    with pytest.raises(checks.CheckFailed, match="listed no workload"):
        checks.unchanged({"kind": "List", "items": []}, {"kind": "List", "items": []})
    with pytest.raises(checks.CheckFailed, match="not a Kubernetes List"):
        checks.unchanged({"kind": "Status"}, listing())


def _agent_listing(*pods: dict, replicas: int = 3, selector: dict | None = None) -> dict:
    return {"kind": "List", "items": [
        {"kind": "Deployment", "metadata": {"name": "rag-agent", "uid": "d-1", "generation": 4},
         "spec": {"replicas": replicas, "selector": {"matchLabels": selector or {"app": "rag-agent"}}}},
        {"kind": "StatefulSet", "metadata": {"name": "qdrant", "uid": "s-1", "generation": 1}},
        # Another workload on the agent image (the job's model stand-in is one) is not an agent pod.
        {"kind": "Pod", "metadata": {"name": "vllm-mock-1", "uid": "m-1", "labels": {"app": "vllm-mock"}},
         "status": {"phase": "Running", "containerStatuses": [
             {"name": "mock", "ready": True, "imageID": "kind-registry:5000/qdrant-pdf-rag-agent@sha256:" + "9" * 64}]}},
        *pods]}


def _agent_pod(name: str, image: str, **changes: object) -> dict:
    status = {"name": "agent", "ready": changes.get("ready", True), "imageID": image}
    meta: dict = {"name": name, "uid": f"u-{name}", "labels": changes.get("labels", {"app": "rag-agent"})}
    if changes.get("leaving"):
        meta["deletionTimestamp"] = "2026-12-08T00:00:00Z"
    return {"kind": "Pod", "metadata": meta, "status": {
        "phase": changes.get("phase", "Running"),
        "containerStatuses": [{"name": "oauth-proxy", "ready": True, "imageID": "r/proxy@sha256:" + "8" * 64}, status]}}


_BASE_IMAGE = "kind-registry:5000/qdrant-pdf-rag-agent@sha256:" + "a" * 64
_GAP_IMAGE = "kind-registry:5000/qdrant-pdf-rag-agent@sha256:" + "b" * 64


def test_rehearsal_lane_judges_only_the_ready_pods_of_one_settled_agent_rollout():
    checks = gi.rehearsal_checks()
    three = [_agent_pod(f"rag-agent-{i}", _BASE_IMAGE) for i in (2, 0, 1)]

    assert checks.agent_pods(_agent_listing(*three)) == (3, [(f"rag-agent-{i}", _BASE_IMAGE) for i in (0, 1, 2)])
    assert checks.one_image_digest(checks.agent_pods(_agent_listing(*three))[1]) == "sha256:" + "a" * 64

    # A rollout that has not settled is not judged yet: the lane lists again.
    for pods, message in (
        ([*three, _agent_pod("rag-agent-old", _GAP_IMAGE, leaving=True)], "1 agent pod\\(s\\) of an earlier rollout"),
        ([*three, _agent_pod("rag-agent-old", _GAP_IMAGE)], "wants 3 pod\\(s\\) and 4 are listed"),
        (three[:2], "wants 3 pod\\(s\\) and 2 are listed"),
    ):
        with pytest.raises(checks.NotSettled, match=message):
            checks.agent_pods(_agent_listing(*pods))
    # Everything else is a failure of the deploy it follows.
    for pods, message in (
        ([*three[:2], _agent_pod("rag-agent-1", _BASE_IMAGE, ready=False)], "agent container of pod rag-agent-1 is not ready"),
        ([*three[:2], _agent_pod("rag-agent-1", _BASE_IMAGE, phase="Pending")], "agent pod rag-agent-1 is not Running"),
        ([*three[:2], _agent_pod("rag-agent-1", "")], "pod rag-agent-1 reports no image id"),
        ([*three[:2], _agent_pod("rag-agent-1", "kind-registry:5000/qdrant-pdf-rag-agent:tag")], "reports no image id"),
        ([*three[:2], _agent_pod("Not A Name", _BASE_IMAGE)], "no usable name"),
    ):
        with pytest.raises(checks.CheckFailed, match=message) as failed:
            checks.agent_pods(_agent_listing(*pods))
        assert not isinstance(failed.value, checks.NotSettled), message
    without_container = _agent_pod("rag-agent-1", _BASE_IMAGE)
    without_container["status"]["containerStatuses"].pop()
    with pytest.raises(checks.CheckFailed, match="agent container of pod rag-agent-1 is not ready"):
        checks.agent_pods(_agent_listing(*three[:2], without_container))
    for document, message in (
        ({"kind": "Status"}, "not a Kubernetes List"),
        ({"kind": "List", "items": three}, "lists 0 Deployments named rag-agent"),
        (_agent_listing(*three, replicas=0), "replicas and selector of Deployment rag-agent cannot be read"),
        ({"kind": "List", "items": [{"kind": "Deployment", "metadata": {"name": "rag-agent"},
                                     "spec": {"replicas": 1, "selector": {}}}]}, "replicas and selector"),
    ):
        with pytest.raises(checks.CheckFailed, match=message):
            checks.agent_pods(document)
    # One rollout runs one image: a pod left on the other release is not averaged away.
    mixed = checks.agent_pods(_agent_listing(*three[:2], _agent_pod("rag-agent-1", _GAP_IMAGE)))[1]
    with pytest.raises(checks.CheckFailed, match="run 2 different images"):
        checks.one_image_digest(mixed)

    # The command the lane loops on: exit 3 asks for another listing, exit 1 stops the lane.
    def run(listing: dict, tmp: Path) -> subprocess.CompletedProcess[str]:
        (tmp / "listing.json").write_text(json.dumps(listing), encoding="utf-8")
        return subprocess.run(
            [sys.executable, "-I", str(REPO / "scripts/ci/gap_rehearsal_checks.py"), "agent-pods",
             "--workloads", str(tmp / "listing.json"), "--pods-out", str(tmp / "pods.txt")],
            capture_output=True, text=True, check=False)

    import tempfile

    with tempfile.TemporaryDirectory() as scratch:
        tmp = Path(scratch)
        done = run(_agent_listing(*three), tmp)
        assert (done.returncode, done.stdout) == (0, "sha256:" + "a" * 64 + "\n")
        assert (tmp / "pods.txt").read_text() == "".join(f"rag-agent-{i} {_BASE_IMAGE}\n" for i in (0, 1, 2))
        (tmp / "pods.txt").unlink()
        for listing, code in (
            (_agent_listing(*three, _agent_pod("rag-agent-old", _GAP_IMAGE, leaving=True)), 3),
            (_agent_listing(*three[:2], _agent_pod("rag-agent-1", _BASE_IMAGE, ready=False)), 1),
            (_agent_listing(*three[:2], _agent_pod("rag-agent-1", _GAP_IMAGE)), 1),
        ):
            done = run(listing, tmp)
            assert (done.returncode, done.stdout) == (code, "") and not (tmp / "pods.txt").exists(), done.stderr


def test_rehearsal_lane_binds_the_running_agent_image_to_the_releases_own_archive(tmp_path: Path):
    """The pod's image id names a registry manifest; that manifest's config is the archive's.
    Fed: the release that should run, the other release still running, a registry answer that is
    not the manifest asked for, two releases that cannot be told apart, other ids than before."""
    checks = gi.rehearsal_checks()

    def layer(marker: bytes) -> bytes:
        return gi.tree_layer(gi.layer_entries("app/src", {"a.py": (0o644, marker)}))

    base, gap = tmp_path / "app-agent-base.tar", tmp_path / "app-agent-gap.tar"
    gi.make_app_image(base, src_layer=layer(b"X = 1\n"), scripts_layer=layer(b"S = 1\n"))
    gi.make_app_image(gap, src_layer=layer(b"X = 2\n"), scripts_layer=layer(b"S = 1\n"))
    configs = {path: checks.archive_config_digest(path) for path in (base, gap)}
    assert configs[base] != configs[gap]

    def pushed(path: Path) -> tuple[bytes, str]:
        manifest = json.dumps({"schemaVersion": 2, "config": {"digest": configs[path]}, "layers": []}).encode()
        return manifest, "kind-registry:5000/qdrant-pdf-rag-agent@sha256:" + hashlib.sha256(manifest).hexdigest()

    (base_manifest, base_image), (gap_manifest, gap_image) = pushed(base), pushed(gap)
    before = _agent_listing(*[_agent_pod(f"rag-agent-old-{i}", base_image) for i in range(3)])
    restored = _agent_listing(*[_agent_pod(f"rag-agent-{i}", base_image) for i in range(3)])
    kept = _agent_listing(*[_agent_pod(f"rag-agent-{i}", gap_image) for i in range(3)])

    record, verdict = checks.pod_images("rollback", "ns", restored, base_manifest, base, gap, before, "the base ran before")

    assert record == {
        "stage": "rollback", "namespace": "ns", "workload": "Deployment/rag-agent", "replicas": 3,
        "pods": [{"pod": f"rag-agent-{i}", "image_id": base_image} for i in range(3)],
        "registry_manifest_digest": base_image.rpartition("@")[2], "registry_manifest_config_digest": configs[base],
        "archive": "app-agent-base.tar", "archive_config_digest": configs[base],
        "other_archive": "app-agent-gap.tar", "other_archive_config_digest": configs[gap],
        "image_ids_compared_with": "the base ran before", "image_ids_compared": [base_image],
        "equal": True, "problems": []}
    assert verdict == (
        f"agent image: 3 of 3 rag-agent pods are ready and run {base_image}; the registry manifest under that digest "
        f"has the config {configs[base]}, the config of app-agent-base.tar; the same image id as the base ran before")
    plain = checks.pod_images("rehearsal", "ns", kept, gap_manifest, gap)
    assert plain[0]["equal"] is True and "other_archive" not in plain[0] and "image_ids_compared" not in plain[0]
    assert plain[1].endswith(f"the config {configs[gap]}, the config of app-agent-gap.tar")

    for name, args, problems in (
        # The base images were not restored: the pods still run the gap release's image.
        ("gap image still running", (kept, gap_manifest, base, gap, before, "the base ran before"),
         ["the running image is not app-agent-base.tar: the config digests differ",
          "the image ids are not the ones the base ran before"]),
        # The registry answered with another manifest than the one the pods' image id names.
        ("another manifest", (restored, gap_manifest, base, gap, before, "the base ran before"),
         ["the manifest fetched from the registry is not the one the pods' image id names",
          "the running image is not app-agent-base.tar: the config digests differ"]),
        # Comparing a release with itself proves nothing about which of two releases runs.
        ("same archive twice", (restored, base_manifest, base, base, before, "the base ran before"),
         [("app-agent-base.tar and app-agent-base.tar hold the same image config, so this comparison cannot tell the "
           "two releases apart")]),
        # The right release, but not the image ids of the listing it is compared with.
        ("other ids than before", (restored, base_manifest, base, gap, kept, "the base ran before"),
         ["the image ids are not the ones the base ran before"]),
    ):
        record, _ = checks.pod_images("rollback", "ns", *args)
        assert (record["equal"], record["problems"]) == (False, problems), name
        assert record["pods"] and record["archive_config_digest"] == configs[base], name
    with pytest.raises(checks.CheckFailed, match="did not return a single-image manifest"):
        checks.pod_images("rollback", "ns", _agent_listing(*[_agent_pod(f"rag-agent-{i}", gap_image) for i in range(3)]),
                          json.dumps({"schemaVersion": 2, "manifests": []}).encode(), base)
    with pytest.raises(checks.CheckFailed, match="did not return a single-image manifest"):
        checks.pod_images("rollback", "ns", restored, b"not json", base)
    with pytest.raises(checks.CheckFailed, match="names no image config digest"):
        checks.pod_images("rollback", "ns", restored, b'{"config": {"digest": "latest"}}', base)
    with pytest.raises(checks.CheckFailed, match="has no description"):
        checks.pod_images("rollback", "ns", restored, base_manifest, base, gap, before, " ")
    with pytest.raises(checks.CheckFailed, match="not ready"):
        checks.pod_images("rollback", "ns", _agent_listing(
            *[_agent_pod(f"rag-agent-{i}", base_image, ready=i != 1) for i in range(3)]), base_manifest, base)

    # The command: the record is written before the verdict, and a failed comparison keeps it.
    files = {"restored": restored, "kept": kept, "before": before}
    for name, listing in files.items():
        (tmp_path / f"{name}.json").write_text(json.dumps(listing), encoding="utf-8")
    (tmp_path / "base-manifest.json").write_bytes(base_manifest)
    (tmp_path / "gap-manifest.json").write_bytes(gap_manifest)

    def run(workloads: str, manifest: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-I", str(REPO / "scripts/ci/gap_rehearsal_checks.py"), "pod-images", "--stage", "rollback",
             "--namespace", "ns", "--workloads", str(tmp_path / f"{workloads}.json"), "--manifest",
             str(tmp_path / f"{manifest}-manifest.json"), "--archive", str(base), "--other-archive", str(gap),
             "--same-as", str(tmp_path / "before.json"), "--same-as-label", "the base ran before",
             "--out", str(tmp_path / "images.json")], capture_output=True, text=True, check=False)

    done = run("restored", "base")
    assert (done.returncode, done.stdout) == (0, verdict + "\n")
    assert json.loads((tmp_path / "images.json").read_text())["equal"] is True
    done = run("kept", "gap")
    assert (done.returncode, done.stdout) == (1, "")
    assert "gap rehearsal check failed: the running image is not app-agent-base.tar: the config digests differ; the " in (
        done.stderr)
    kept_record = json.loads((tmp_path / "images.json").read_text())
    assert kept_record["equal"] is False and {pod["image_id"] for pod in kept_record["pods"]} == {gap_image}


def test_rehearsal_lane_smoke_verdict_needs_the_smokes_own_report_of_a_search_with_hits():
    checks = gi.rehearsal_checks()
    # The lines the lane waits for are smoke.sh's own.
    source = (REPO / "scripts/airgap/smoke.sh").read_text(encoding="utf-8")
    assert f'echo "{checks.SMOKE_NAMESPACE}$NAMESPACE"' in source
    assert f'echo "{checks.SMOKE_HEALTH}"' in source
    assert f'echo "{checks.SMOKE_SEARCH}\\"$QUERY\\")"' in source
    assert f'echo "{checks.SMOKE_PASSED}"' in source
    assert f'echo "{checks.SMOKE_NOT_INGESTED}"' in source

    passed = "\n".join(_SMOKE_REPORT).format(namespace="rag-kind-0123456789ab")
    checks.smoke_passed(passed, "rag-kind-0123456789ab")
    for log, message in (
        ("\n".join(_SMOKE_NOTHING_INGESTED).format(namespace="rag-kind-0123456789ab"), "found nothing ingested"),
        (passed, "did not report on the installed release's namespace"),
        (passed.replace("Smoke Search:    OK", "Smoke Search:    SKIPPED"), "did not report /healthz ok and a search"),
        (passed.replace("Agent /healthz:  OK", "Agent /healthz:  FAIL"), "did not report /healthz ok and a search"),
        (passed.replace("Status:          ACCEPTANCE CRITERIA PASSED", ""), "did not report its acceptance criteria"),
        # The lane's own words about a smoke are not the smoke's report.
        ("gap rehearsal proved: smoke: ACCEPTANCE CRITERIA PASSED in rag-kind-0123456789ab", "did not report on"),
        ("", "did not report on"),
    ):
        namespace = "rag-kind-0123456789ab-gap" if log is passed else "rag-kind-0123456789ab"
        with pytest.raises(checks.CheckFailed, match=message):
            checks.smoke_passed(log, namespace)


def test_rehearsal_lane_requires_the_installed_releases_facts_to_be_the_bases_after_the_rollback():
    checks = gi.rehearsal_checks()
    base = "1" * 40
    manifest = f"sha: {base}\ndate: 2026-11-20T00:00:00Z\nsigned: true\norigin: upstream\n".encode()
    facts = {"head": base, "tracked_changes": "0", "manifest_sha256": hashlib.sha256(manifest).hexdigest(),
             "sums_sha256": "2" * 64, "promotion_marker": "absent"}
    settings = {"NAMESPACE": "rag-kind-0123456789ab", "INTERNAL_REGISTRY": "kind-registry:5000", "IMAGE_SHA": base,
                "PULL_SECRET": ""}

    def text(**changes: str) -> str:
        return "".join(f"{key}={value}\n" for key, value in {**facts, **changes}.items())

    def judge(before: str | None = None, after: str | None = None, settings_after: dict | None = None,
              document: bytes = manifest, namespace: str = "rag-kind-0123456789ab") -> str:
        return checks.installed_facts(text() if before is None else before, text() if after is None else after,
                                      settings, settings if settings_after is None else settings_after,
                                      document, base, namespace)

    assert judge() == (
        f"installed release facts: commit {base} with no tracked change, MANIFEST sha256 {facts['manifest_sha256']} "
        f"(origin: upstream, sha: {base}), SHA256SUMS sha256 {'2' * 64}, no promotion marker, "
        f"NAMESPACE=rag-kind-0123456789ab INTERNAL_REGISTRY=kind-registry:5000 IMAGE_SHA={base}; all as before the promotion")

    gap_manifest = manifest.replace(b"origin: upstream", b"origin: gap") + b"gap_base: x\n"
    other = f"sha: {'3' * 40}\norigin: upstream\n".encode()
    for name, kwargs, message in (
        ("another commit", {"after": text(head="3" * 40)}, "not at the base release's commit"),
        ("a tracked change", {"after": text(tracked_changes="1")}, "has tracked changes"),
        ("a promotion marker", {"after": text(promotion_marker="present")}, "holds a gap promotion marker"),
        ("another MANIFEST", {"after": text(manifest_sha256=hashlib.sha256(other).hexdigest()), "document": other},
         "does not name the base release's commit"),
        ("a gap MANIFEST", {"after": text(manifest_sha256=hashlib.sha256(gap_manifest).hexdigest()),
                            "document": gap_manifest}, "is not an upstream release's"),
        ("the MANIFEST read is not the one hashed", {"document": manifest + b"\n"}, "changed while it was read"),
        ("another checksum list", {"after": text(sums_sha256="4" * 64)}, "changed since before the promotion: sums_sha256"),
        ("another namespace", {"settings_after": {**settings, "NAMESPACE": "elsewhere"}},
         "changed since before the promotion: NAMESPACE"),
        ("another registry", {"settings_after": {**settings, "INTERNAL_REGISTRY": "other:5000"}},
         "changed since before the promotion: INTERNAL_REGISTRY"),
        ("a fact that was not read", {"after": text(head="")}, "were not all read"),
        ("facts cut short", {"after": "head=" + base + "\n"}, "were not all read"),
        ("not this namespace", {"namespace": "rag-kind-0123456789ab-gap"}, "does not resolve to its namespace"),
    ):
        with pytest.raises(checks.CheckFailed, match=message):
            judge(**kwargs)
            pytest.fail(name)
    # The base was another commit all along: unchanged, and still not the base release's.
    with pytest.raises(checks.CheckFailed, match="does not resolve to its namespace and the base release's commit"):
        checks.installed_facts(text(), text(), {**settings, "IMAGE_SHA": "5" * 40}, {**settings, "IMAGE_SHA": "5" * 40},
                               manifest, base, "rag-kind-0123456789ab")
    with pytest.raises(checks.CheckFailed, match="IMAGE_SHA was not resolved"):
        judge(settings_after={"NAMESPACE": "rag-kind-0123456789ab", "INTERNAL_REGISTRY": "kind-registry:5000"})
