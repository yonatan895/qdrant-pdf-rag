"""scripts/airgap/retire_legacy.sh + legacy_layout.py: going back to a retained generation.

`--rollback --confirm mainframe_manuals --to <generation>` points the alias, in one atomic call, at a
generation it published; the guards refuse before any cluster or Qdrant call. The stages that migrated
release d53595e's plain collection are retired (docs/adr/0021-retire-flat-collection-migration.md) and
refuse with one fixed message. kubectl's `exec -i deploy/rag-agent` arm runs the real in-pod program
against a fake Qdrant.
"""

from __future__ import annotations

import base64
import json
import subprocess

import pytest

from tests.helpers_airgap import (
    FakeQdrant,
    connected_checkout,
    make_bin_tree,
    system_path,
    write_stub,
)

L, LC = "mainframe_manuals", "mainframe_manuals__completions"
K, KC = "mainframe_manuals_d53595e_keep", "mainframe_manuals_d53595e_keep__completions"
GEN_A, GEN_B = "mainframe_manuals__genA", "mainframe_manuals__genB"
GEN_X = "mainframe_manuals__genX"  # never created

KUBECTL = r"""#!/bin/sh
printf '%s\n' "$*" >> "$KC_LOG"
case "$*" in
  *'get statefulset/'*)
    [ "${STS_FAIL:-}" != 1 ] || { echo 'dial tcp: i/o timeout' >&2; exit 1; }
    case "$*" in *jsonpath*) printf '%s' "${STS_REPLICAS:-1}" ;; *) [ "${STS_ABSENT:-}" = 1 ] || echo statefulset.apps/qdrant ;; esac ;;
  *'get secret '*'-apikey '*)
    printf '%s' "${WRITER_KEY_B64:-}" ;;
  *'exec -i deploy/rag-agent -- python3 -c '*)
    [ "${EXEC_FAIL:-}" != 1 ] || { echo 'error: unable to upgrade connection: container not found' >&2; exit 1; }
    while [ "$1" != "--" ]; do shift; done; shift
    exec env QDRANT_URL="$FAKE_QDRANT_URL" QDRANT_API_KEY="$FAKE_READ_KEY" "$@" ;;
esac
exit 0
"""

# The fixed remedy every flat-collection refusal ends with (common.sh FLAT_MIGRATION).
FLAT_MIGRATION = ("This release cannot migrate it: the last release with the flat-collection migration "
                  "(airgap:retire-legacy --stage copy, then --stage retire) is 5bdf0ece; run it from that "
                  "release's workspace by its runbook, then upgrade from there "
                  "(docs/install_and_ops.md#upgrade-from-a-legacy-flat-collection-issue-1070).")


def _points(n, *, size=4, prefix=""):
    return [{"id": i, "vector": {"dense": [0.25 * (i % 4)] * size,
                                 "bm25": {"indices": [i % 7], "values": [0.5]}},
             "payload": {"doc_id": f"{prefix}doc-{i % 3}"}} for i in range(1, n + 1)]


def _legacy_site(qdrant: FakeQdrant, n: int = 600) -> None:
    """The d53595e layout: L, LC with its manifest and completion markers."""
    from mainframe_rag.ingest.representation import manifest_point_id

    qdrant.add_collection(L, _points(n), schema={"doc_id": {"data_type": "keyword"}})
    markers = [{"id": 900 + i, "vector": {"dense": [0.0] * 4}, "payload": {"doc_id": f"doc-{i}"}}
               for i in range(3)]
    manifest = {"id": manifest_point_id(LC), "vector": {"dense": [1.0, 0.0, 0.0, 0.0]},
                "payload": {"record_type": "representation-manifest", "state": "committed",
                            "target_collection": LC, "manifest_digest": "m1"}}
    qdrant.add_collection(LC, [*markers, manifest])


@pytest.fixture
def qdrant():
    fake = FakeQdrant()
    yield fake
    fake.close()


@pytest.fixture
def tree(tmp_path):
    make_bin_tree(tmp_path, ["common.sh", "retire_legacy.sh", "legacy_layout.py"])
    for name in ("kubectl", "oc", "helm"):
        write_stub(tmp_path / "bin" / name, KUBECTL)
    return tmp_path


def _run(tree, qdrant, *args, **env):
    base = {
        "PATH": system_path(tree / 'bin'),
        "KC_LOG": str(tree / "kc.log"),
        "AIRGAP_ENV": str(tree / "empty.env"),
        "NAMESPACE": "ns",
        "FAKE_QDRANT_URL": qdrant.url,
        "FAKE_READ_KEY": FakeQdrant.READ_KEY,
        "WRITER_KEY_B64": base64.b64encode(FakeQdrant.WRITE_KEY.encode()).decode(),
    }
    (tree / "empty.env").write_text("")
    base.update(env)
    connected_checkout(base, explicit=tuple(env))
    base = {key: value for key, value in base.items() if value is not None}
    script = tree / "scripts" / "airgap" / "retire_legacy.sh"
    return subprocess.run(["sh", str(script), *args], capture_output=True, text=True,
                          env=base, cwd=tree, check=False)


def _go_back(tree, qdrant, *extra, to=GEN_A, **env):
    return _run(tree, qdrant, "--rollback", "--confirm", L, "--to", to, *extra, **env)


def _log(tree):
    path = tree / "kc.log"
    return path.read_text() if path.exists() else ""


def _assert_no_secret(tree, result):
    for text in (result.stdout, result.stderr, _log(tree)):
        assert FakeQdrant.WRITE_KEY not in text
        assert FakeQdrant.READ_KEY not in text
        assert base64.b64encode(FakeQdrant.WRITE_KEY.encode()).decode() not in text


HELD = "mainframe_manuals__genC"


def _two_generations(qdrant):
    """Two generations published under L, each with its publication record, manifest and immutable
    build aliases (an upgrade across an extraction-rules change: A, then B, live), and a third, C,
    built and sealed but never switched to (a held build): its record and manifest, no build aliases."""
    from mainframe_rag.ingest.build import build_aliases
    from mainframe_rag.ingest.publish import publication_metadata_point_id
    from mainframe_rag.ingest.representation import manifest_point_id

    for gen, rules, build_id, published in (
            (GEN_A, "a" * 16, "0a6e5c6e-0000-4000-8000-00000000000a", True),
            (GEN_B, "b" * 16, "0a6e5c6e-0000-4000-8000-00000000000b", True),
            (HELD, "b" * 16, "0a6e5c6e-0000-4000-8000-00000000000c", False)):
        control = gen + "__completions"
        qdrant.add_collection(gen, _points(5))
        qdrant.add_collection(control, [
            {"id": publication_metadata_point_id(control), "vector": {"dense": [0.0] * 4},
             "payload": {"record_type": "publication-metadata", "build_schema": 3, "build_id": build_id,
                         "logical_alias": L, "data_collection": gen}},
            {"id": manifest_point_id(control), "vector": {"dense": [0.0] * 4},
             "payload": {"record_type": "representation-manifest", "state": "committed",
                         "manifest": {"extraction_rules": rules}}}])
        if published:
            data, controls = build_aliases(L, build_id)
            qdrant.aliases[data], qdrant.aliases[controls] = gen, control
    qdrant.aliases[L] = GEN_B


# --- arguments ----------------------------------------------------------------


@pytest.mark.parametrize("args", [
    ("--confirm", L, "--to", GEN_A), ("--rollback", "--to", GEN_A), ("--rollback", "--to", GEN_A, "--confirm"),
    ("--rollback", "--confirm", "other", "--to", GEN_A),
    ("--rollback", "--confirm", L, "--to", GEN_A, "--qdrant-url", "http://qdrant:6333"),
    ("--rollback", "--rollback", "--confirm", L, "--to", GEN_A),
], ids=["no-mode", "no-confirm", "value-missing", "confirm-other", "non-loopback-url", "rollback-twice"])
def test_without_the_rollback_mode_and_confirmation_nothing_is_called(tree, qdrant, args):
    _two_generations(qdrant)
    result = _run(tree, qdrant, *args)
    assert result.returncode != 0
    assert "E_RETIRE_" in result.stderr
    assert _log(tree) == ""
    assert qdrant.ops == []


def test_unknown_argument_refuses(tree, qdrant):
    result = _go_back(tree, qdrant, "--force")
    assert result.returncode != 0
    assert "unknown argument" in result.stderr
    assert qdrant.ops == []


def test_a_retired_operator_key_refuses_before_any_call(tree, qdrant):
    """A d53595e-era key (NAMESPACE's old alias) is refused, not ignored."""
    _two_generations(qdrant)
    result = _go_back(tree, qdrant, OPENSHIFT_NAMESPACE="site-ns")
    assert result.returncode != 0
    assert "OPENSHIFT_NAMESPACE" in result.stderr
    assert "site-ns" not in result.stdout + result.stderr
    assert _log(tree) == "" and qdrant.ops == []


# --- the retired flat-collection stages -----------------------------------------


@pytest.mark.parametrize("retired", [("--stage", "copy"), ("--space-verified",), ("--no-keep-ok",)],
                         ids=["stage", "space-verified", "no-keep-ok"])
def test_the_retired_stages_refuse_naming_the_last_release_that_has_them(tree, qdrant, retired):
    """--stage, --space-verified and --no-keep-ok share one refusing arm (ADR-0021): fixed text,
    before any cluster or Qdrant call, on a site that still holds the plain collection."""
    _legacy_site(qdrant)
    result = _go_back(tree, qdrant, *retired)
    assert result.returncode == 1
    assert result.stderr == (
        "FAIL: E_LEGACY_RETIRED: --stage, --space-verified and --no-keep-ok migrated the plain collection "
        "mainframe_manuals of release d53595e; they are retired (ADR-0021). Nothing was changed. "
        + FLAT_MIGRATION + "\n")
    assert _log(tree) == "" and qdrant.ops == []


def test_a_rollback_without_a_generation_refuses_naming_the_last_release_that_has_it(tree, qdrant):
    """Plain --rollback went to the kept d53595e copy; it is retired with the stages."""
    qdrant.add_collection(K, _points(3))
    qdrant.add_collection(KC, [])
    _two_generations(qdrant)
    result = _run(tree, qdrant, "--rollback", "--confirm", L)
    assert result.returncode == 1
    assert result.stderr == (
        "FAIL: E_LEGACY_RETIRED: --rollback without --to pointed the alias at the kept copy of release "
        "d53595e's plain collection and is retired (ADR-0021); going back to a generation takes --to "
        "<physical>. Nothing was changed. " + FLAT_MIGRATION + "\n")
    assert _log(tree) == "" and qdrant.ops == []
    assert qdrant.aliases[L] == GEN_B


@pytest.mark.parametrize(("seed", "env", "needle"), [
    (False, {"STS_ABSENT": "1"}, "E_RETIRE_NO_QDRANT"),
    (True, {"WRITER_KEY_B64": ""}, "E_RETIRE_NO_WRITER_KEY"),
], ids=["no-qdrant-release", "no-writer-key"])
def test_prerequisites_refuse_before_any_write(tree, qdrant, seed, env, needle):
    if seed:
        _two_generations(qdrant)
    result = _go_back(tree, qdrant, **env)
    assert result.returncode != 0
    assert needle in result.stderr
    assert [op for op in qdrant.ops if op.split(":")[0] in FakeQdrant.WRITE_OPS] == []


def test_dry_run_reads_and_writes_nothing(tree, qdrant):
    _two_generations(qdrant)
    result = _go_back(tree, qdrant, AIRGAP_DRYRUN="1")
    assert result.returncode == 0, result.stderr
    assert "[dryrun]" in result.stdout
    assert _log(tree) == "" and qdrant.ops == []


# --- going back ---------------------------------------------------------------------


def test_rollback_without_an_agent_pod_runs_through_a_port_forward(tree, qdrant):
    """With no running agent the rollback runs on the bastion against the port-forwarded
    Service, writer key on stdin only, never via exec."""
    _two_generations(qdrant)
    refused = _go_back(tree, qdrant, EXEC_FAIL="1")
    assert refused.returncode != 0
    assert "port-forward svc/qdrant 16333:6333" in refused.stderr
    assert "--qdrant-url http://127.0.0.1:16333" in refused.stderr
    assert qdrant.aliases[L] == GEN_B
    (tree / "kc.log").unlink()
    result = _go_back(tree, qdrant, "--qdrant-url", qdrant.url, EXEC_FAIL="1")
    assert result.returncode == 0, result.stderr
    assert qdrant.aliases[L] == GEN_A
    assert "exec" not in _log(tree)
    _assert_no_secret(tree, result)


def test_going_back_re_points_the_alias_at_a_retained_generation_atomically(tree, qdrant):
    _two_generations(qdrant)
    before = {name: dict(c["points"]) for name, c in qdrant.collections.items()}
    result = _run(tree, qdrant, "--rollback", "--confirm", L, "--to", "mainframe_manuals__genA")
    assert result.returncode == 0, result.stderr
    assert qdrant.aliases[L] == "mainframe_manuals__genA"
    assert ("STATE re-pointed: alias mainframe_manuals -> mainframe_manuals__genA "
            "(was mainframe_manuals__genB, kept)") in result.stdout
    assert "airgap:deploy from the workspace of the release that built mainframe_manuals__genA" in result.stdout
    assert {name: dict(c["points"]) for name, c in qdrant.collections.items()} == before
    assert qdrant.ops.count("aliases_update") == 1
    again = _run(tree, qdrant, "--rollback", "--confirm", L, "--to", "mainframe_manuals__genA")
    assert again.returncode == 0 and "already" in again.stdout
    assert qdrant.ops.count("aliases_update") == 1
    _assert_no_secret(tree, result)


@pytest.mark.parametrize(("target", "message"), [
    (GEN_X, f"E_REPOINT_TARGET: {GEN_X} is not a generation published under mainframe_manuals; nothing changed"),
    (K, f"E_REPOINT_TARGET: {K} is not a generation published under mainframe_manuals; nothing changed"),
    (L, "E_REPOINT_TARGET: mainframe_manuals is an alias, not a generation; nothing changed"),
], ids=["absent", "not-published-under-the-alias", "the-alias-itself"])
def test_going_back_refuses_anything_but_a_generation_of_the_alias(tree, qdrant, target, message):
    _two_generations(qdrant)
    qdrant.add_collection(K, _points(3))
    qdrant.add_collection(KC, [])
    result = _run(tree, qdrant, "--rollback", "--confirm", L, "--to", target)
    assert result.returncode != 0
    assert f"FAIL: {message}\n" in result.stderr
    assert qdrant.aliases[L] == "mainframe_manuals__genB"
    assert "aliases_update" not in qdrant.ops


def test_going_back_refuses_a_generation_that_was_never_published(tree, qdrant):
    """A held or interrupted build carries its publication record but was never switched to (no
    immutable build aliases): the re-point refuses it before any write and names the short step."""
    _two_generations(qdrant)
    before = {name: dict(c["points"]) for name, c in qdrant.collections.items()}
    result = _run(tree, qdrant, "--rollback", "--confirm", L, "--to", HELD)
    assert result.returncode != 0
    assert (f"E_REPOINT_NOT_PUBLISHED: {HELD} was built but never switched to (a held or interrupted "
            "build): going back takes a generation that served. Nothing changed. To switch to it, run the "
            "ingest of the release that built it again without INGEST_HOLD_BEFORE_SWITCH") in result.stderr
    assert qdrant.aliases[L] == "mainframe_manuals__genB"
    assert "aliases_update" not in qdrant.ops
    assert {name: dict(c["points"]) for name, c in qdrant.collections.items()} == before
    # The generation that served before still takes the re-point.
    back = _run(tree, qdrant, "--rollback", "--confirm", L, "--to", "mainframe_manuals__genA")
    assert back.returncode == 0, back.stderr
    assert qdrant.aliases[L] == "mainframe_manuals__genA"


def test_going_back_refuses_a_generation_whose_build_aliases_name_another(tree, qdrant):
    from mainframe_rag.ingest.build import build_aliases

    _two_generations(qdrant)
    data, _ = build_aliases(L, "0a6e5c6e-0000-4000-8000-00000000000a")
    qdrant.aliases[data] = "mainframe_manuals__genB"
    result = _run(tree, qdrant, "--rollback", "--confirm", L, "--to", "mainframe_manuals__genA")
    assert result.returncode != 0 and "E_REPOINT_TARGET" in result.stderr
    assert qdrant.aliases[L] == "mainframe_manuals__genB" and "aliases_update" not in qdrant.ops


def test_going_back_needs_a_collection_name(tree, qdrant):
    result = _go_back(tree, qdrant, to="bad name")
    assert result.returncode != 0 and "E_RETIRE_ARGS" in result.stderr
    assert qdrant.ops == []


@pytest.mark.parametrize(("release", "name"), [
    ("qdrant", "qdrant"), ("rag-qdrant", "rag-qdrant"), ("vectors", "vectors-qdrant"),
])
def test_qdrant_resource_names_follow_the_chart_fullname(tree, qdrant, release, name):
    """The vendored chart names its StatefulSet, Service and Secret after the release alone when it
    contains "qdrant", else `<release>-qdrant`; the rollback reads exactly those."""
    _two_generations(qdrant)
    rollback = _go_back(tree, qdrant, QDRANT_RELEASE=release, STS_REPLICAS="3", EXEC_FAIL="1")
    log = _log(tree)
    assert f"get statefulset/{name} " in log and f"get secret {name}-apikey " in log
    assert f"port-forward svc/{name} " in rollback.stderr


# --- the in-pod program's own contracts --------------------------------------


def test_in_pod_ids_match_the_package_derivations():
    """The old agent cannot import this release: the program repeats two id
    derivations, pinned here to the package owners."""
    import importlib.util

    from mainframe_rag.ingest.publish import publication_metadata_point_id
    from mainframe_rag.ingest.representation import manifest_point_id
    from tests.helpers_airgap import REPO

    spec = importlib.util.spec_from_file_location("legacy_layout", REPO / "scripts/airgap/legacy_layout.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for name in (LC, KC, "mainframe_manuals__gen1__completions"):
        assert module.manifest_point_id(name) == manifest_point_id(name)
        assert module.publication_point_id(name) == publication_metadata_point_id(name)
    assert json.dumps(module.BUILD_FIELDS)  # the binding fields stay a fixed tuple
    from mainframe_rag.ingest.build import build_aliases

    for build_id in ("0a6e5c6e-0000-4000-8000-00000000000a", "7f3c2b9e-1d4a-4c8b-9e0f-123456789abc"):
        assert module.build_alias_names(L, build_id) == build_aliases(L, build_id)


# --- the verified-release guard (ADR-0009 §1) ----------------------------------

_RELEASE = {"AIRGAP_UNVERIFIED_CHECKOUT": None, "CI_REHEARSAL": None}
_NO_MANIFEST = ("FAIL: checkout is not a verified signed release (no packed MANIFEST) — run from the "
                "checkout that bootstrap.sh creates from the signed bundle, with SNEAKERNET_TRUSTED_PUB set; "
                "only a connected developer or CI lane may set AIRGAP_UNVERIFIED_CHECKOUT=1 with "
                "CI_REHEARSAL=1 instead\n")
_OPT_OUT_REFUSED = ("FAIL: AIRGAP_UNVERIFIED_CHECKOUT=1 is refused without CI_REHEARSAL=1 in the process "
                    "environment — the unverified-checkout opt-out is for connected development and the "
                    "connected CI and Kind lanes only, never the air gap; run from a verified signed release "
                    "instead\n")
_HEAD_DIFFERS = ("FAIL: executing checkout HEAD does not match the packed MANIFEST sha — run from the approved "
                 "bundle checkout (git rev-parse HEAD and the MANIFEST sha: line must agree); overriding "
                 "IMAGE_SHA alone never changes which code executes\n")


def _anchor():
    from tests.helpers_airgap import release_anchor

    return str(release_anchor())


def _git_release(tree, manifest_sha=None):
    """Commit the fixture tree and pack a signed MANIFEST naming `manifest_sha`
    (default: the commit itself, i.e. a verified signed release)."""
    from tests.helpers_airgap import write_signed_manifest

    for args in (("init", "-q", "-b", "main"), ("add", "."),
                 ("-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "release")):
        subprocess.run(["git", *args], cwd=tree, check=True, capture_output=True)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tree, text=True).strip()
    write_signed_manifest(tree / "dist", f"sha: {manifest_sha or head}\n")
    return head


def _refused_untouched(tree, qdrant, result, message):
    assert result.returncode == 1
    assert result.stderr.endswith(message), result.stderr
    assert result.stderr.count("FAIL:") == 1
    assert _log(tree) == "", "kubectl/oc was invoked before the guard"
    assert qdrant.ops == [], "Qdrant was contacted before the guard"


def test_an_unverified_clone_is_refused_before_any_cluster_or_qdrant_call(tree, qdrant):
    _two_generations(qdrant)
    result = _go_back(tree, qdrant, SNEAKERNET_TRUSTED_PUB=_anchor(), **_RELEASE)
    _refused_untouched(tree, qdrant, result, _NO_MANIFEST)


def test_the_port_forward_rollback_is_guarded_too(tree, qdrant):
    _two_generations(qdrant)
    result = _go_back(tree, qdrant, "--qdrant-url", qdrant.url, SNEAKERNET_TRUSTED_PUB=_anchor(), **_RELEASE)
    _refused_untouched(tree, qdrant, result, _NO_MANIFEST)
    assert qdrant.aliases[L] == GEN_B


def test_a_clone_at_another_head_than_its_manifest_is_refused_even_with_the_opt_out(tree, qdrant):
    _two_generations(qdrant)
    _git_release(tree, manifest_sha="0" * 40)
    for env in (_RELEASE, {"AIRGAP_UNVERIFIED_CHECKOUT": "1", "CI_REHEARSAL": "1"}):
        result = _go_back(tree, qdrant, SNEAKERNET_TRUSTED_PUB=_anchor(), **env)
        _refused_untouched(tree, qdrant, result, _HEAD_DIFFERS)


@pytest.mark.parametrize("env, message", [
    ({"AIRGAP_UNVERIFIED_CHECKOUT": "1", "CI_REHEARSAL": None}, _OPT_OUT_REFUSED),
    ({"AIRGAP_UNVERIFIED_CHECKOUT": "1", "CI_REHEARSAL": "0"}, _OPT_OUT_REFUSED),
    ({"AIRGAP_UNVERIFIED_CHECKOUT": "true", "CI_REHEARSAL": "1"},
     ("FAIL: AIRGAP_UNVERIFIED_CHECKOUT must be 1 (connected opt-out, with CI_REHEARSAL=1) or unset; "
      "refusing to guess\n")),
], ids=["no-rehearsal", "rehearsal-0", "unknown-value"])
def test_the_opt_out_is_accepted_only_with_ci_rehearsal(tree, qdrant, env, message):
    _two_generations(qdrant)
    result = _go_back(tree, qdrant, **env)
    _refused_untouched(tree, qdrant, result, message)


def test_the_opt_out_cannot_come_from_the_operator_file(tree, qdrant):
    _two_generations(qdrant)
    env_file = tree / "site.env"
    env_file.write_text("AIRGAP_UNVERIFIED_CHECKOUT=1\nCI_REHEARSAL=1\n")
    result = _go_back(tree, qdrant, AIRGAP_ENV=str(env_file), SNEAKERNET_TRUSTED_PUB=_anchor(), **_RELEASE)
    assert result.returncode != 0
    assert _log(tree) == "" and qdrant.ops == []


def test_the_connected_opt_out_runs_with_a_notice(tree, qdrant):
    _two_generations(qdrant)
    result = _go_back(tree, qdrant, AIRGAP_UNVERIFIED_CHECKOUT="1", CI_REHEARSAL="1")
    assert result.returncode == 0, result.stderr
    assert "Notice: no packed MANIFEST — checkout not release-verified" in result.stderr
    assert qdrant.aliases[L] == GEN_A


def test_a_verified_signed_release_runs_the_rollback(tree, qdrant):
    _two_generations(qdrant)
    _git_release(tree)
    rolled = _go_back(tree, qdrant, SNEAKERNET_TRUSTED_PUB=_anchor(), **_RELEASE)
    assert rolled.returncode == 0, rolled.stderr
    assert "not release-verified" not in rolled.stderr
    assert qdrant.aliases[L] == GEN_A


def test_a_verified_release_without_the_anchor_is_refused_before_any_call(tree, qdrant):
    _two_generations(qdrant)
    _git_release(tree)
    result = _go_back(tree, qdrant, SNEAKERNET_TRUSTED_PUB=None, **_RELEASE)
    _refused_untouched(tree, qdrant, result,
                       "FAIL: no release trust anchor is configured for the bundle's origin (upstream) — set "
                       "SNEAKERNET_TRUSTED_PUB to the upstream release signing public key obtained out of band "
                       "(docs/release-verification.md); trust on first use never establishes a release\n")


def test_dry_run_needs_no_verified_release(tree, qdrant):
    _two_generations(qdrant)
    result = _go_back(tree, qdrant, AIRGAP_DRYRUN="1", **_RELEASE)
    assert result.returncode == 0, result.stderr
    assert _log(tree) == "" and qdrant.ops == []


# --- a gap bundle runs only in a declared stage --------------------------


def test_a_gap_release_without_a_declared_stage_is_refused_before_any_cluster_or_qdrant_call(tree, qdrant):
    """A gap bundle is a rehearsal or a promotion; retire_legacy from it with
    neither declared would act on whatever NAMESPACE resolves to."""
    from tests.helpers_airgap import gap_release_anchor, gap_release_key, write_signed_manifest

    _two_generations(qdrant)
    head = _git_release(tree)
    write_signed_manifest(tree / "dist", f"sha: {head}\n", origin="gap", key=gap_release_key())
    result = _go_back(tree, qdrant, SNEAKERNET_TRUSTED_PUB=_anchor(),
                      SNEAKERNET_GAP_TRUSTED_PUB=str(gap_release_anchor()), **_RELEASE)
    assert result.returncode == 1
    assert "this checkout is a gap release (origin: gap)" in result.stderr
    assert _log(tree) == "", "kubectl/oc was invoked before the guard"
    assert qdrant.ops == [], "Qdrant was contacted before the guard"


def test_a_recorded_gap_promotion_runs_the_next_retire_legacy_without_the_export(tree, qdrant):
    """A non-promotion declared stage records nothing, so the next undeclared one is refused;
    a promotion recorded in untracked dist/gap-promotion.txt keeps the checkout guard passing."""
    from tests.helpers_airgap import (
        gap_release_anchor,
        gap_release_key,
        record_gap_promotion,
        release_identity,
        write_signed_manifest,
    )

    _two_generations(qdrant)
    head = _git_release(tree)
    write_signed_manifest(tree / "dist", f"sha: {head}\n", origin="gap", key=gap_release_key())
    anchors = {"SNEAKERNET_TRUSTED_PUB": _anchor(), "SNEAKERNET_GAP_TRUSTED_PUB": str(gap_release_anchor()),
               **_RELEASE}
    identity = release_identity(tree / "dist")
    declared = _go_back(tree, qdrant, GAP_PROMOTE_IDENTITY=identity, **anchors)
    assert declared.returncode == 0, declared.stderr
    assert not (tree / "dist" / "gap-promotion.txt").exists()
    ops = list(qdrant.ops)
    refused = _go_back(tree, qdrant, to=GEN_B, **anchors)
    assert refused.returncode == 1
    assert "this checkout is a gap release (origin: gap)" in refused.stderr
    assert qdrant.ops == ops, "Qdrant was contacted before the guard"
    record_gap_promotion(tree, identity, "ns", "")
    nxt = _go_back(tree, qdrant, to=GEN_B, **anchors)
    assert nxt.returncode == 0, nxt.stderr
    assert "(recorded at promotion in dist/gap-promotion.txt)" in nxt.stdout
    assert qdrant.aliases[L] == GEN_B
