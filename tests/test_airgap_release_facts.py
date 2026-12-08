"""The release reader (scripts/airgap/release_facts.py) and the one other reading, bootstrap.sh.

Every verdict below is written by hand beside the literal file text; none is computed by calling
the reader. The differential test gives the reader and bootstrap.sh the same MANIFEST.txt and
SHA256SUMS and requires that verdict from both.
"""

import hashlib
import re
import subprocess
import sys

import pytest
from scripts.airgap import release_facts
from scripts.gap import release

from tests.helpers_airgap import REPO, gap_release_key, sign_sums
from tests.helpers_task_artifact import task_manifest
from tests.test_airgap_bootstrap_sh import (  # noqa: F401  (bundle_dir is a fixture)
    _anchors,
    _bootstrap,
    _offline_env,
    _repack,
    _resign,
    bundle_dir,
)

READER = REPO / "scripts" / "airgap" / "release_facts.py"
SHA = "0123456789abcdef0123456789abcdef01234567"
GAP = "gap_base: " + "1" * 40 + "\ngap_issue: GL#1\ngap_tag: gap-release-1\ngap_tree: " + "2" * 40 + "\n"

# What a bundle holds, in the order pack.sh signs it. app-* carry the commit id.
MEMBERS = (
    "bootstrap.sh", "repo.bundle", "reference-docs.tar.gz", "task_linux_amd64.tar.gz", "task-pin.txt",
    "task-LICENSE", "qdrant-image.tar", "openobserve-image.tar", "otelcol-image.tar",
    "app-ingest-{sha}.tar", "app-agent-{sha}.tar",
    "oauth-proxy-image.tar", "openwebui-image.tar", "openwebui-proxy-image.tar",
    "MANIFEST.txt", "PACKING_RECORD.txt", "sbom.json", "THIRD-PARTY-NOTICES.txt", "sneakernet-signing.pub",
)
OPTIONAL = ("oauth-proxy-image.tar", "openwebui-image.tar", "openwebui-proxy-image.tar")


def _sums(names):
    return "".join(f"{hashlib.sha256(name.encode()).hexdigest()}  {name}\n" for name in names)


# The fixture bundle's shape: every required member and the OAuth proxy image.
LISTED = [name.format(sha=SHA) for name in MEMBERS if name not in OPTIONAL[1:]]
VALID_SUMS = _sums(LISTED)

# (id, MANIFEST text, signer, verdict, reader's reason, the line bootstrap.sh prints).
# {sha} is the bundle's commit id and {task} its Task lines.
NO_SHA = "FAIL: MANIFEST must name a full commit SHA."
NO_ORIGIN = "FAIL: MANIFEST.txt must declare exactly one release origin (origin: upstream or origin: gap)"
GAP_ON_UPSTREAM = "FAIL: packed MANIFEST declares origin: upstream but carries gap release metadata"
GAP_BROKEN = "FAIL: packed MANIFEST declares origin: gap but is missing or has malformed gap metadata"
MANIFESTS = [
    ("upstream", "sha: {sha}\n{task}origin: upstream\n", "upstream", "accept", "", ""),
    ("gap", "sha: {sha}\n{task}origin: gap\n" + GAP, "gap", "accept", "", ""),
    ("blank-line", "sha: {sha}\n\n{task}origin: upstream\n", "upstream", "accept", "", ""),
    ("line-of-blanks", "sha: {sha}\n \t\n{task}origin: upstream\n", "upstream", "accept", "", ""),
    ("no-final-newline", "sha: {sha}\n{task}origin: upstream", "upstream", "accept", "", ""),
    ("value-with-separator", "sha: {sha}\n{task}note: a: b\norigin: upstream\n", "upstream", "accept", "", ""),
    ("another-key-twice", "sha: {sha}\n{task}date: 1\ndate: 2\norigin: upstream\n", "upstream", "accept", "", ""),
    ("sha-missing", "{task}origin: upstream\n", "upstream", "refuse", "absent", NO_SHA),
    ("sha-twice", "sha: {sha}\nsha: {sha}\n{task}origin: upstream\n", "upstream", "refuse", "repeated", NO_SHA),
    ("sha-then-a-word", "sha: {sha} x\n{task}origin: upstream\n", "upstream", "refuse", "sha", NO_SHA),
    ("sha-two-spaces", "sha:  {sha}\n{task}origin: upstream\n", "upstream", "refuse", "sha", NO_SHA),
    ("sha-trailing-space", "sha: {sha} \n{task}origin: upstream\n", "upstream", "refuse", "sha", NO_SHA),
    ("sha-39-hex", "sha: {sha39}\n{task}origin: upstream\n", "upstream", "refuse", "sha", NO_SHA),
    ("sha-upper-case", "sha: {SHA}\n{task}origin: upstream\n", "upstream", "refuse", "sha",
     "FAIL: invalid MANIFEST SHA."),
    ("sha-carriage-return", "sha: {sha}\r\n{task}origin: upstream\n", "upstream", "refuse", "sha", NO_SHA),
    ("sha-tab-separator", "sha:\t{sha}\n{task}origin: upstream\n", "upstream", "refuse", "manifest-line", NO_SHA),
    ("line-without-separator", "sha: {sha}\n{task}note\norigin: upstream\n", "upstream", "refuse",
     "manifest-line", NO_SHA),
    ("separator-without-space", "sha: {sha}\n{task}note:1\norigin: upstream\n", "upstream", "refuse",
     "manifest-line", NO_SHA),
    ("carriage-return-line", "sha: {sha}\n\r\n{task}origin: upstream\n", "upstream", "accept", "", ""),
    ("origin-missing", "sha: {sha}\n{task}", "upstream", "refuse", "absent", NO_ORIGIN),
    ("origin-twice", "sha: {sha}\n{task}origin: upstream\norigin: upstream\n", "upstream", "refuse", "origin",
     NO_ORIGIN),
    ("origin-both", "sha: {sha}\n{task}origin: upstream\norigin: gap\n" + GAP, "gap", "refuse", "origin",
     NO_ORIGIN),
    ("origin-unknown", "sha: {sha}\n{task}origin: elsewhere\n", "upstream", "refuse", "origin", NO_ORIGIN),
    ("origin-capitalised", "sha: {sha}\n{task}origin: Upstream\n", "upstream", "refuse", "origin", NO_ORIGIN),
    ("origin-trailing-space", "sha: {sha}\n{task}origin: upstream \n", "upstream", "refuse", "origin", NO_ORIGIN),
    ("origin-carriage-return", "sha: {sha}\n{task}origin: upstream\r\n", "upstream", "refuse", "origin",
     NO_ORIGIN),
    ("origin-second-colon-line", "sha: {sha}\n{task}origin: upstream\norigin:x: y\n", "upstream", "refuse",
     "origin", NO_ORIGIN),
    ("gap-field-on-upstream", "sha: {sha}\n{task}origin: upstream\ngap_tag: gap-release-1\n", "upstream",
     "refuse", "gap-on-upstream", GAP_ON_UPSTREAM),
    ("gap-colon-line-on-upstream", "sha: {sha}\n{task}origin: upstream\ngap_base:x: y\n", "upstream",
     "refuse", "gap-on-upstream", GAP_ON_UPSTREAM),
    ("gap-all-fields-on-upstream", "sha: {sha}\n{task}origin: upstream\n" + GAP, "upstream", "refuse",
     "gap-on-upstream", GAP_ON_UPSTREAM),
    ("gap-without-fields", "sha: {sha}\n{task}origin: gap\n", "gap", "refuse", "gap-count", GAP_BROKEN),
    ("gap-field-missing", "sha: {sha}\n{task}origin: gap\n" + GAP.replace("gap_issue: GL#1\n", ""), "gap",
     "refuse", "gap-count", GAP_BROKEN),
    ("gap-field-twice", "sha: {sha}\n{task}origin: gap\n" + GAP + "gap_issue: GL#1\n", "gap", "refuse",
     "gap-count", GAP_BROKEN),
    ("gap-colon-line", "sha: {sha}\n{task}origin: gap\n" + GAP + "gap_tag:x: y\n", "gap", "refuse",
     "gap-count", GAP_BROKEN),
    ("gap-base-not-hex", "sha: {sha}\n{task}origin: gap\n" + GAP.replace("1" * 40, "g" * 40), "gap", "refuse",
     "gap-value", GAP_BROKEN),
    ("gap-tree-short", "sha: {sha}\n{task}origin: gap\n" + GAP.replace("2" * 40, "2" * 39), "gap", "refuse",
     "gap-value", GAP_BROKEN),
    ("gap-issue-form", "sha: {sha}\n{task}origin: gap\n" + GAP.replace("GL#1", "GL-1"), "gap", "refuse",
     "gap-value", GAP_BROKEN),
    ("gap-tag-characters", "sha: {sha}\n{task}origin: gap\n" + GAP.replace("gap-release-1", "gap release"),
     "gap", "refuse", "gap-value", GAP_BROKEN),
    ("gap-value-trailing-space", "sha: {sha}\n{task}origin: gap\n" + GAP.replace("GL#1\n", "GL#1 \n"), "gap",
     "refuse", "gap-value", GAP_BROKEN),
]

# (id, the change to a valid SHA256SUMS, verdict, reader's reason). bootstrap.sh prints one line
# for every refused list.
BAD_LIST = "FAIL: SHA256SUMS must contain exactly the required bundle members, including Task."
SUMS = [
    ("valid", lambda text: text, "accept", ""),
    ("no-final-newline", lambda text: text[:-1], "accept", ""),
    ("one-space", lambda text: text.replace("  repo.bundle\n", " repo.bundle\n"), "refuse", "sums-line"),
    ("three-spaces", lambda text: text.replace("  repo.bundle\n", "   repo.bundle\n"), "refuse", "sums-line"),
    ("tab", lambda text: text.replace("  repo.bundle\n", "\trepo.bundle\n"), "refuse", "sums-line"),
    ("third-field", lambda text: text.replace("  repo.bundle\n", "  repo.bundle x\n"), "refuse", "sums-line"),
    ("trailing-space", lambda text: text.replace("  repo.bundle\n", "  repo.bundle \n"), "refuse", "sums-line"),
    ("leading-space", lambda text: " " + text, "refuse", "sums-line"),
    ("binary-marker", lambda text: text.replace("  repo.bundle\n", " *repo.bundle\n"), "refuse", "sums-line"),
    ("comment-line", lambda text: "# checksums\n" + text, "refuse", "sums-line"),
    ("blank-line", lambda text: text.replace("  repo.bundle\n", "  repo.bundle\n\n"), "refuse", "sums-blank"),
    ("blank-last-line", lambda text: text + "\n", "refuse", "sums-blank"),
    ("line-of-blanks", lambda text: text + " \n", "refuse", "sums-line"),
    ("member-twice", lambda text: text + text.split("\n")[1] + "\n", "refuse", "sums-repeated"),
    ("carriage-returns", lambda text: text.replace("\n", "\r\n"), "refuse", "sums-line"),
    ("one-carriage-return", lambda text: text.replace("  repo.bundle\n", "  repo.bundle\r\n"), "refuse",
     "sums-line"),
    ("upper-case-hex", lambda text: re.sub(r"(?m)^([0-9a-f]{64})(  repo\.bundle)$",
                                           lambda found: found[1].upper() + found[2], text), "refuse", "sums-line"),
    ("63-hex", lambda text: re.sub(r"(?m)^.(.{63}  repo\.bundle)$", r"\1", text), "refuse", "sums-line"),
    ("65-hex", lambda text: re.sub(r"(?m)^(.{64})(  repo\.bundle)$", r"\g<1>0\2", text), "refuse", "sums-line"),
    ("name-with-a-slash", lambda text: text.replace("  repo.bundle\n", "  ./repo.bundle\n"), "refuse", "sums-line"),
    ("member-missing", lambda text: re.sub(r"(?m)^.{64}  THIRD-PARTY-NOTICES\.txt\n", "", text), "refuse",
     "members"),
    ("member-not-of-a-bundle", lambda text: text + "0" * 64 + "  injected\n", "refuse", "members"),
    ("another-commit's-image", lambda text: text + "0" * 64 + "  app-agent-" + "f" * 40 + ".tar\n", "refuse",
     "members"),
    ("empty", lambda text: "", "refuse", "members"),
    ("another-order", lambda text: "".join(reversed(text.splitlines(keepends=True))), "accept", ""),
]


def _manifest(template, sha=SHA, task="task_version: v3.53.1\n"):
    return template.format(sha=sha, sha39=sha[:39], SHA=sha.upper(), task=task)


def _first_refusal(manifest, sums):
    """What a stage asks of a bundle, in order: its members, its origin, the origin's gap fields."""
    try:
        release_facts.members(manifest, sums)
        release_facts.gap_fields(manifest, release_facts.origin(manifest))
    except release_facts.Refused as refusal:
        return refusal.reason
    return ""


MANIFEST_FORMS = [pytest.param(text, signer, verdict, reason, line, id=name)
                  for name, text, signer, verdict, reason, line in MANIFESTS]
SUMS_FORMS = [pytest.param(name, change, verdict, reason, id=name) for name, change, verdict, reason in SUMS]
UNCHANGED = ("valid",)


@pytest.mark.parametrize(("template", "signer", "verdict", "reason", "line"), MANIFEST_FORMS)
def test_reader_verdict_on_each_manifest_form(template, signer, verdict, reason, line):
    assert (verdict == "accept") == (reason == "") == (line == "")
    assert _first_refusal(_manifest(template), VALID_SUMS) == reason


@pytest.mark.parametrize(("name", "change", "verdict", "reason"), SUMS_FORMS)
def test_reader_verdict_on_each_checksum_list_form(name, change, verdict, reason):
    assert (verdict == "accept") == (reason == "")
    changed = change(VALID_SUMS)
    assert (changed == VALID_SUMS) == (name in UNCHANGED)
    assert _first_refusal(_manifest(MANIFESTS[0][1]), changed) == reason


# --- bootstrap.sh, the one other reading -------------------------------------------------------

def _both_verdicts(bundle, verdict, line):
    """Run bootstrap.sh with both anchors set (it reads the origin only then) and ask the reader
    about the same two files."""
    manifest = (bundle / "MANIFEST.txt").read_bytes().decode("latin-1")
    sums = (bundle / "SHA256SUMS").read_bytes().decode("latin-1")
    ran = _bootstrap(bundle, {**_offline_env(bundle), **_anchors(bundle)})
    workspace = bundle / "operator workspace"
    if verdict == "accept":
        assert ran.returncode == 0, ran.stdout + ran.stderr
        assert (workspace / ".git").is_dir()
    else:
        # The signature and every member checksum hold, so the reading alone refuses.
        assert (ran.returncode, ran.stderr.count("\n")) == (1, 1), ran.stdout + ran.stderr
        assert ran.stderr.startswith(line)
        assert not workspace.exists()
    assert ("refuse" if _first_refusal(manifest, sums) else "accept") == verdict


@pytest.mark.parametrize(("template", "signer", "verdict", "reason", "line"), MANIFEST_FORMS)
def test_bootstrap_and_the_reader_agree_on_each_manifest_form(bundle_dir, template, signer, verdict, reason, line):  # noqa: F811
    head = (bundle_dir / "MANIFEST.txt").read_text().split()[1]
    _repack(bundle_dir, origin=signer, key=gap_release_key() if signer == "gap" else None)
    (bundle_dir / "MANIFEST.txt").write_bytes(_manifest(template, head, task_manifest()).encode())
    _resign(bundle_dir)
    _both_verdicts(bundle_dir, verdict, line)


@pytest.mark.parametrize(("name", "change", "verdict", "reason"), SUMS_FORMS)
def test_bootstrap_and_the_reader_agree_on_each_checksum_list_form(bundle_dir, name, change, verdict, reason):  # noqa: F811
    listed = bundle_dir / "SHA256SUMS"
    valid = listed.read_bytes().decode("latin-1")
    changed = change(valid)
    assert (changed == valid) == (name in UNCHANGED)
    listed.write_bytes(changed.encode("latin-1"))
    sign_sums(bundle_dir)
    _both_verdicts(bundle_dir, verdict, BAD_LIST)


# --- the reader's answers ----------------------------------------------------------------------

def _refusal(call, *args):
    with pytest.raises(release_facts.Refused) as caught:
        call(*args)
    return (caught.value.reason, caught.value.detail)


def test_a_fact_is_the_whole_value_of_a_key_that_occurs_once():
    text = ("sha: " + SHA + "\nqdrant: registry.internal:5000/team/qdrant@sha256:" + "a" * 64 + "\n"
            "note: a: b \ndate: 1\ndate: 2\nempty: \n")
    assert release_facts.fact(text, "sha") == SHA
    assert release_facts.fact(text, "qdrant") == "registry.internal:5000/team/qdrant@sha256:" + "a" * 64
    assert release_facts.fact(text, "note") == "a: b "
    assert release_facts.fact(text, "empty") == ""
    assert _refusal(release_facts.fact, text, "date") == ("repeated", "date")
    assert _refusal(release_facts.fact, text, "agent_digest") == ("absent", "agent_digest")
    assert _refusal(release_facts.fact, text + "broken\n", "sha") == ("manifest-line", "")
    assert release_facts.facts(text) == {
        "sha": SHA, "qdrant": "registry.internal:5000/team/qdrant@sha256:" + "a" * 64, "note": "a: b ", "empty": ""}
    # Every line in file order, for a writer that carries a MANIFEST over.
    assert release_facts.manifest_pairs("b: 1\n\na: 2\nb: 3\n") == [("b", "1"), ("a", "2"), ("b", "3")]
    assert release_facts.parse_manifest("b: 1\n\na: 2\nb: 3\n") == ({"b": "3", "a": "2"}, {"b": 2, "a": 1})


def test_a_line_ends_at_a_newline_and_nowhere_else():
    """A carriage return, form feed or Unicode line separator never starts a new line, so no
    stage can see a sha or origin line that another stage reads as part of a value."""
    for separator in ("\r", "\x0b", "\x0c", "\x1c", "\x85", "\u2028"):
        text = "note: x" + separator + "sha: " + "f" * 40 + "\nsha: " + SHA + "\norigin: upstream\n"
        assert release_facts.fact(text, "sha") == SHA
        assert release_facts.fact(text, "note") == "x" + separator + "sha: " + "f" * 40
        assert _refusal(release_facts.parse_sums, VALID_SUMS.replace("\n", separator, 1))[0] == "sums-line"
    # Only the ASCII blanks make a blank line.
    assert release_facts.fact("sha: " + SHA + "\n \t\r\x0b\x0c\n", "sha") == SHA
    for not_blank in ("\x1c", "\x85", "\xa0", "\u2028"):
        assert _refusal(release_facts.fact, "sha: " + SHA + "\n" + not_blank + "\n", "sha") == ("manifest-line", "")


def test_image_facts_of_one_role():
    text = ("agent: registry.internal:5000/team/agent:" + SHA + "\nagent_digest: sha256:" + "a" * 64 + "\n"
            "agent_config_digest: sha256:" + "b" * 64 + "\ningest_digest: sha256:" + "c" * 64 + "\n"
            "qdrant_digest: sha256:" + "d" * 64 + "\nqdrant_digest: sha256:" + "e" * 64 + "\n")
    assert release_facts.image(text, "agent") == (
        "registry.internal:5000/team/agent:" + SHA, "sha256:" + "a" * 64, "sha256:" + "b" * 64)
    assert release_facts.image(text, "ingest") == (None, "sha256:" + "c" * 64, None)
    assert release_facts.image(text, "qdrant") == (None, None, None)  # named twice: no fact
    assert release_facts.image(text, "openwebui") == (None, None, None)


def test_origin_and_gap_fields():
    upstream = "sha: " + SHA + "\norigin: upstream\n"
    gap = "sha: " + SHA + "\norigin: gap\n" + GAP
    assert release_facts.origin(upstream) == "upstream"
    assert release_facts.gap_fields(upstream, "upstream") == {}
    assert release_facts.origin(gap) == "gap"
    assert release_facts.gap_fields(gap, "gap") == {
        "gap_base": "1" * 40, "gap_issue": "GL#1", "gap_tag": "gap-release-1", "gap_tree": "2" * 40}
    assert _refusal(release_facts.origin, "sha: " + SHA + "\n") == ("absent", "origin")
    # The fields are judged against the origin the caller expects, whatever the file declares.
    assert _refusal(release_facts.gap_fields, gap, "upstream") == ("gap-on-upstream", "")
    assert _refusal(release_facts.gap_fields, upstream, "gap") == ("gap-count", "gap_base")
    assert _refusal(release_facts.gap_fields, gap.replace("gap_tag: gap-release-1\n", ""), "gap") == (
        "gap-count", "gap_tag")
    assert _refusal(release_facts.gap_fields, gap.replace("2" * 40, "2" * 41), "gap") == ("gap-value", "gap_tree")
    assert _refusal(release_facts.gap_fields, gap, "elsewhere") == ("origin", "")
    assert release_facts.GAP_FIELDS == release.GAP_MANIFEST_FIELDS == ("gap_base", "gap_issue", "gap_tag", "gap_tree")


def test_one_checksum_entry_is_judged_alone():
    """The signed chain asks for the MANIFEST.txt entry only: another line's form does not
    decide it, and every line that names MANIFEST.txt does."""
    entry = "ab" * 32 + "  MANIFEST.txt\n"
    assert release_facts.checksum(entry, "MANIFEST.txt") == "ab" * 32
    assert release_facts.checksum("# note\n\n" + "cd" * 32 + " *repo.bundle\n" + entry, "MANIFEST.txt") == "ab" * 32
    assert _refusal(release_facts.checksum, "cd" * 32 + "  repo.bundle\n", "MANIFEST.txt") == ("absent", "MANIFEST.txt")
    assert _refusal(release_facts.checksum, "", "MANIFEST.txt") == ("absent", "MANIFEST.txt")
    for broken in (entry + entry, entry + "cd" * 32 + "  MANIFEST.txt\n", "ab" * 32 + " MANIFEST.txt\n",
                   "ab" * 32 + "\tMANIFEST.txt\n", "ab" * 32 + "  MANIFEST.txt x\n", " " + entry,
                   "AB" * 32 + "  MANIFEST.txt\n", "ab" * 31 + "  MANIFEST.txt\n", entry + "x MANIFEST.txt\n"):
        assert _refusal(release_facts.checksum, broken, "MANIFEST.txt") == ("sums-entry", "MANIFEST.txt"), broken


def test_the_member_list_exists_once_and_matches_what_pack_and_bootstrap_name():
    required = [name.format(sha=SHA) for name in MEMBERS if name not in OPTIONAL]
    assert release_facts.member_names(SHA) == required
    assert release_facts.member_names(SHA, OPTIONAL) == [name.format(sha=SHA) for name in MEMBERS]
    assert release_facts.member_names(SHA, ("openwebui-image.tar",)) == [
        name.format(sha=SHA) for name in MEMBERS if name not in ("oauth-proxy-image.tar", "openwebui-proxy-image.tar")]
    assert release_facts.OPTIONAL_IMAGE_MEMBERS == release.OPTIONAL_IMAGE_MEMBERS == OPTIONAL
    assert release._expected_members(SHA, OPTIONAL) == [name.format(sha=SHA) for name in MEMBERS]
    # pack.sh signs this list, in this order; bootstrap.sh requires the same names.
    pack = (REPO / "scripts" / "airgap" / "pack.sh").read_text()
    signed = re.search(r"\n    sha256sum (bootstrap\.sh [^>]*)> SHA256SUMS\n", pack)[1].replace("\\\n", " ").split()
    in_pack = {'"$TASK_ASSET"': "task_linux_amd64.tar.gz", 'app-ingest-"$IMAGE_SHA".tar': "app-ingest-{sha}.tar",
               'app-agent-"$IMAGE_SHA".tar': "app-agent-{sha}.tar", "$OAUTH_TAR": "oauth-proxy-image.tar",
               "$OPENWEBUI_TAR": "openwebui-image.tar", "$OPENWEBUI_PROXY_TAR": "openwebui-proxy-image.tar"}
    assert tuple(in_pack.get(word, word) for word in signed) == MEMBERS
    bootstrap = (REPO / "scripts" / "airgap" / "bootstrap.sh").read_text()
    wanted = re.search(r'\nMEMBERS="([^"]*)"\n', bootstrap)[1].replace("$PACKED_SHA", "{sha}").split()
    wanted += re.findall(r'\[ ! -f (\S+) \] \|\| MEMBERS="\$MEMBERS \1"', bootstrap)
    assert sorted(wanted) == sorted(MEMBERS)


def test_the_optional_images_a_list_names():
    sums = release_facts.parse_sums(VALID_SUMS)
    assert list(sums) == LISTED
    assert sums["repo.bundle"] == hashlib.sha256(b"repo.bundle").hexdigest()
    assert release_facts.optional_members(sums, SHA) == ("oauth-proxy-image.tar",)
    assert release_facts.members("sha: " + SHA + "\n", VALID_SUMS) == sums
    for optional in ((), OPTIONAL, ("openwebui-image.tar", "openwebui-proxy-image.tar")):
        names = [name.format(sha=SHA) for name in MEMBERS if name not in OPTIONAL or name in optional]
        assert release_facts.optional_members(release_facts.parse_sums(_sums(names)), SHA) == optional
    assert _refusal(release_facts.members, "sha: " + "f" * 40 + "\n", VALID_SUMS) == ("members", "")


# --- the command line the shell stages run ------------------------------------------------------

def _ask(tmp_path, *words, manifest="", sums=""):
    (tmp_path / "MANIFEST.txt").write_bytes(manifest.encode("latin-1"))
    (tmp_path / "SHA256SUMS").write_bytes(sums.encode("latin-1"))
    ran = subprocess.run([sys.executable, "-I", str(READER), *words], cwd=tmp_path, capture_output=True, check=False)
    return (ran.returncode, ran.stdout, ran.stderr)


def test_command_line_answers_absent_and_refused(tmp_path):
    """0 with the answer, 3 for an absent fact or entry, 2 for a refusal; a refusal prints nothing."""
    manifest = "sha: " + SHA + "\norigin: gap\n" + GAP + "date: 1\ndate: 2\nnote: caf\xe9 \n"
    assert _ask(tmp_path, "fact", "MANIFEST.txt", "sha", manifest=manifest) == (0, SHA.encode() + b"\n", b"")
    assert _ask(tmp_path, "fact", "MANIFEST.txt", "note", manifest=manifest) == (0, b"caf\xe9 \n", b"")
    assert _ask(tmp_path, "fact", "MANIFEST.txt", "agent_digest", manifest=manifest) == (3, b"", b"")
    assert _ask(tmp_path, "fact", "MANIFEST.txt", "date", manifest=manifest) == (2, b"", b"")
    assert _ask(tmp_path, "fact", "MANIFEST.txt", "sha", manifest="sha: " + SHA + " x\n") == (2, b"", b"")
    assert _ask(tmp_path, "fact", "MANIFEST.txt", "sha", manifest=manifest + "broken\n") == (2, b"", b"")
    assert _ask(tmp_path, "origin", "MANIFEST.txt", manifest=manifest) == (0, b"gap\n", b"")
    assert _ask(tmp_path, "origin", "MANIFEST.txt", manifest="sha: " + SHA + "\n") == (3, b"", b"")
    assert _ask(tmp_path, "origin", "MANIFEST.txt", manifest="origin: gap\norigin: gap\n") == (2, b"", b"")
    assert _ask(tmp_path, "gap-fields", "MANIFEST.txt", "gap", manifest=manifest) == (
        0, ("1" * 40 + "\nGL#1\ngap-release-1\n" + "2" * 40 + "\n").encode(), b"")
    assert _ask(tmp_path, "gap-fields", "MANIFEST.txt", "upstream", manifest=manifest) == (2, b"", b"")
    assert _ask(tmp_path, "gap-fields", "MANIFEST.txt", "upstream", manifest="origin: upstream\n") == (0, b"", b"")
    assert _ask(tmp_path, "checksum", "SHA256SUMS", "repo.bundle", sums=VALID_SUMS) == (
        0, hashlib.sha256(b"repo.bundle").hexdigest().encode() + b"\n", b"")
    assert _ask(tmp_path, "checksum", "SHA256SUMS", "injected", sums=VALID_SUMS) == (3, b"", b"")
    assert _ask(tmp_path, "checksum", "SHA256SUMS", "repo.bundle", sums=VALID_SUMS + VALID_SUMS) == (2, b"", b"")
    assert _ask(tmp_path, "names", "SHA256SUMS", sums=VALID_SUMS) == (0, "".join(f"{n}\n" for n in LISTED).encode(), b"")
    assert _ask(tmp_path, "names", "SHA256SUMS", sums=VALID_SUMS + "\n") == (2, b"", b"")
    # Not a question, or no file: a refusal, never "absent" (absent reads as no release fact).
    for words in ((), ("fact",), ("fact", "MANIFEST.txt"), ("fact", "MANIFEST.txt", "sha", "x"), ("names",),
                  ("names", "SHA256SUMS", "x"), ("members", "MANIFEST.txt"), ("fact", "missing.txt", "sha"),
                  ("fact", ".", "sha")):
        assert _ask(tmp_path, *words, manifest=manifest, sums=VALID_SUMS) == (2, b"", b""), words


# --- no stage reads the two files another way ----------------------------------------------------

MOVED = ("scripts/airgap/common.sh", "scripts/airgap/load.sh", "scripts/airgap/validate.sh",
         "scripts/airgap/image_identity.sh", "scripts/gap/import_release.sh")
TEXT_TOOL = re.compile(r"(?<![\w.$/-])(awk|sed|grep)(?![\w.-])")
# A text tool applied to the output of a hash, never to a release file.
HASHES_THE_FILE = (
    '''_grs_identity=$(sha256sum "$(dirname -- "$1")/SHA256SUMS" 2>/dev/null | awk '{print $1}') || _grs_identity=""''',
)


# The packed pin lookups keep their own reading for now: their lines sit in a region that other
# branches rewrite, so they move in a change of their own.
PIN_LOOKUPS = (
    '''_packed_ref=$(awk -F': ' '$1 == "oauth_proxy" {print $2}' "$MANIFEST")''',
    '''_packed_ref=$(awk -F': ' '$1 == "openwebui" {print $2}' "$MANIFEST")''',
    '''_packed_proxy=$(awk -F': ' '$1 == "openwebui_proxy" {print $2}' "$MANIFEST")''',
)


def _commands(script):
    """A script's command lines: here-documents and comments dropped, and a line break inside
    quotes or after a backslash kept inside its command."""
    code = re.sub(r"(<<-?'?(\w+)'?[^\n]*\n).*?\n\2\n", r"\1", script, flags=re.DOTALL)
    code = "\n".join(line for line in code.splitlines() if not line.lstrip().startswith("#"))
    commands, current, quote, skip = [], "", "", False
    for char in code.replace("\\\n", " "):
        if skip:
            skip = False
        elif char == "\\" and quote != "'":
            skip = True
        elif quote:
            quote = "" if char == quote else quote
        elif char in "'\"":
            quote = char
        elif char == "\n":
            commands.append(current.strip())
            current = ""
            continue
        current += char
    return [*commands, current.strip()]


def _text_tool_reads(script):
    """The commands that run awk, sed or grep and name a release file."""
    return [command for command in _commands(script)
            if TEXT_TOOL.search(command) and re.search(r"MANIFEST|SHA256SUMS", command)
            and command not in HASHES_THE_FILE + PIN_LOOKUPS]


@pytest.mark.parametrize("reading", [
    '''packed_sha=$(awk '/^sha: /{print $2}' "$MANIFEST")''',
    '''if ! grep -qx 'origin: upstream' "$UNPACKED/MANIFEST.txt"; then''',
    '''if [ "$(sed -n 's/^sha: *//p' "$UNPACKED/MANIFEST.txt")" != "$SHA" ]; then''',
    '''[ -f ../SHA256SUMS ] && awk '$2 == "MANIFEST.txt" { f=1 } END { exit !f }' ../SHA256SUMS''',
    '''die "the bundle's list is refused"\nawk -v origin="$2" '\n    /^gap_/ { c++ }\n    END { exit c }\n' \\\n    "$ARTDIR/MANIFEST.txt" || die "refused"''',
    '''cut -d' ' -f1 SHA256SUMS | grep -c .''',
    '''cat <<'EOF'\nthe import's usage text\nEOF\ngrep -c . \\\n    "$ARTDIR/SHA256SUMS"''',
])
def test_the_scan_sees_a_text_tool_on_a_release_file(reading):
    assert len(_text_tool_reads("# a comment\n    x=1\n" + reading + "\ny=2\n")) == 1


def test_no_moved_stage_applies_awk_sed_or_grep_to_the_manifest_or_the_checksum_list():
    """The moved stages ask release_fact. The functions that are handed the file as an argument
    hold no text tool at all, apart from taking the first word of a hash."""
    for path in MOVED:
        assert _text_tool_reads((REPO / path).read_text()) == [], path
    common = (REPO / "scripts" / "airgap" / "common.sh").read_text()
    for name in ("release_fact", "has_bundle_evidence", "manifest_origin", "read_release_origin",
                 "check_manifest_gap_fields", "check_manifest_chain"):
        body = re.search(rf"^{name}\(\) \{{\n(.*?)^\}}\n", common, re.MULTILINE | re.DOTALL)[1]
        body = body.replace('''_chain_have=$(sha256sum "$1" | awk '{print $1}')''', "")
        assert not TEXT_TOOL.search(body), name
    assert 'python3 -I "$REPO_ROOT/scripts/airgap/release_facts.py" "$@"' in common
