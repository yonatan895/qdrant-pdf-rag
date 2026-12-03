#!/usr/bin/env python3
"""Dev kit key (#1118, ADR-0009 §8): one SHA-256 over the dev workspace image's inputs.

The key names the dev workspace image (`qdrant-pdf-rag-devkit:<key>`) and its kit
(`mfr-devkit-<key>`). It covers a fixed, ordered list of upstream-owned pin files, the
build scripts the recipe runs (their output lands in the image), and every file under
images/devkit/ in sorted order, because the image copies them. Each
file contributes its repository path and its bytes, both length-prefixed, after a
versioned domain prefix, so no two different input sets frame to the same stream.

  python3 scripts/devkit_key.py           print the key
  python3 scripts/devkit_key.py --rpms    print the RPM image key
  python3 scripts/devkit_key.py --check   compare it with scripts/tools/devkit-pin.txt, and
                                          the RPM image pin with its inputs

The RPM image (images/Containerfile.devkit-rpms: the pinned UBI base plus the exact
RPM set) has its own key over that recipe and images/devkit-packages.txt, under its own
domain prefix. Once images/Containerfile.devkit starts FROM that image by digest,
images/devkit-rpms-pin.txt records the RPM key and the image reference, and
--check refuses a stale pin or a recipe that starts from another image. Without that
pin the recipe resolves its RPMs itself and there is nothing to check.

A stale pin is refused only by kit packing and the release gate (D-8), never by
ordinary unit CI. Pinning is one step: a change to the kit inputs merges with the pin
untouched, the devkit factory publishes the image for the new key on main, and one pin
PR records the key and that digest together. A `sha256:PENDING` digest is refused.
Standard library only: agent_doctor will import it.
"""
from __future__ import annotations

import argparse
import hashlib
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PIN = 'scripts/tools/devkit-pin.txt'
DOMAIN = b'mfr-devkit-key/v1\n'
INPUTS = (
    'requirements.dev.lock.txt',
    'locks/cp314-linux-x86_64.json',
    'scripts/tools/task-pin.txt',
    'scripts/tools/helm-pin.txt',
    'scripts/tools/oc-pin.txt',
    'images/devkit-packages.txt',
    'images/Containerfile.devkit',
    # Bind-mounted build scripts whose output lands in the image: a change to any of
    # them changes the key.
    'scripts/dependency_lock.py',
    'scripts/tools/install-task.sh',
    'scripts/tools/task-artifact.sh',
    'scripts/tools/install-helm.sh',
)
IMAGE_TREE = 'images/devkit'
KEY = re.compile(r'[0-9a-f]{64}')
DIGEST = re.compile(r'sha256:[0-9a-f]{64}')
PENDING = 'sha256:PENDING'
ONE_STEP = ('the digest the devkit factory (.github/workflows/devkit.yml) pushes for it, '
            'in one pin PR, after the change merges')
RECIPE = 'images/Containerfile.devkit'
RPM_RECIPE = 'images/Containerfile.devkit-rpms'
RPM_INPUTS = (RPM_RECIPE, 'images/devkit-packages.txt')
RPM_DOMAIN = b'mfr-devkit-rpms-key/v1\n'
RPM_PIN = 'images/devkit-rpms-pin.txt'
# registry/repository@sha256:<64 hex>, lower case, no tag: the only form a pin may name.
RPM_IMAGE = re.compile(r'[a-z0-9.-]+(?::[0-9]+)?(?:/[a-z0-9._-]+)+@sha256:[0-9a-f]{64}')
RPM_ONE_STEP = ('the image the RPM image factory (.github/workflows/devkit-rpm-image.yml) pushes for it, '
                f'and start {RECIPE} FROM that image, in one pin PR, after the change merges')
FROM_LINE = re.compile(r'^\s*FROM\s+(?:--\S+\s+)*(\S+)', re.IGNORECASE)


class DevkitKeyError(Exception):
    """A fixed, operator-facing refusal."""


def inputs(root: Path) -> list[str]:
    """The fixed inputs, then every file under images/devkit/ by sorted path, minus __pycache__."""
    tree = root / IMAGE_TREE
    if tree.is_symlink():
        raise DevkitKeyError(f'{IMAGE_TREE} must be a directory, not a symlink')
    extra: list[str] = []
    if tree.exists():
        for path in tree.rglob('*'):
            # Bytecode that running the helpers' tests leaves behind is not an input
            # (.dockerignore keeps it out of the build context too).
            if '__pycache__' in path.relative_to(tree).parts:
                continue
            if path.is_symlink() or not (path.is_dir() or path.is_file()):
                raise DevkitKeyError(f'{IMAGE_TREE} may hold only regular files and directories')
            if path.is_file():
                extra.append(path.relative_to(root).as_posix())
    return [*INPUTS, *sorted(extra)]


def _framed(root: Path, domain: bytes, relatives: list[str] | tuple[str, ...]) -> str:
    digest = hashlib.sha256(domain)
    for relative in relatives:
        path = root / relative
        if path.is_symlink() or not path.is_file():
            raise DevkitKeyError(f'kit key input is missing or not a regular file: {relative}')
        name = relative.encode('utf-8')
        data = path.read_bytes()
        digest.update(len(name).to_bytes(8, 'big'))
        digest.update(name)
        digest.update(len(data).to_bytes(8, 'big'))
        digest.update(data)
    return digest.hexdigest()


def key(root: Path = ROOT) -> str:
    return _framed(root, DOMAIN, inputs(root))


def rpm_key(root: Path = ROOT) -> str:
    """The RPM image key: its recipe and the package list, framed like the kit key."""
    return _framed(root, RPM_DOMAIN, RPM_INPUTS)


def first_from(root: Path, relative: str) -> str:
    """The image reference of a recipe's first FROM line (continuations joined)."""
    try:
        text = (root / relative).read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError):
        raise DevkitKeyError(f'{relative} is missing or unreadable') from None
    for line in text.replace('\\\n', ' ').splitlines():
        match = FROM_LINE.match(line)
        if match:
            return match[1]
    raise DevkitKeyError(f'{relative} has no FROM line')


def read_rpm_pin(root: Path = ROOT) -> tuple[str, str] | None:
    """(key, image) from devkit-rpms-pin.txt, or None while there is no such pin."""
    path = root / RPM_PIN
    if not path.exists() and not path.is_symlink():
        return None
    malformed = DevkitKeyError(
        f'{RPM_PIN} is malformed: it needs exactly one "key: <64 hex>" line and one '
        '"image: <registry>/<repository>@sha256:<64 hex>" line')
    if path.is_symlink() or not path.is_file():
        raise malformed
    try:
        lines = path.read_text(encoding='utf-8').splitlines()
    except (OSError, UnicodeDecodeError):
        raise malformed from None
    fields: dict[str, list[str]] = {}
    for line in lines:
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        name, sep, value = line.partition(':')
        if not sep:
            raise malformed
        fields.setdefault(name.strip(), []).append(value.strip())
    keys, images = fields.get('key', []), fields.get('image', [])
    if (set(fields) != {'key', 'image'} or len(keys) != 1 or len(images) != 1
            or not KEY.fullmatch(keys[0]) or not RPM_IMAGE.fullmatch(images[0])):
        raise malformed
    return keys[0], images[0]


def kit_base(root: Path = ROOT) -> str:
    """The base image the kit's RPMs and Python sit on.

    The recipe's own first FROM, or, when that is the pinned RPM image, the first FROM
    of the RPM image's recipe. That the pinned digest was built from that recipe rests on
    the factory's set-once :<RPM key> tag, which this function does not read. Any other
    reference is returned as it is, for the base-pin and licence checks to refuse."""
    reference = first_from(root, RECIPE)
    pin = read_rpm_pin(root)
    if pin is not None and reference == pin[1]:
        return first_from(root, RPM_RECIPE)
    return reference


def check_rpms(root: Path = ROOT) -> str | None:
    """Refuse a stale RPM image pin or a recipe that does not start FROM it."""
    pin = read_rpm_pin(root)
    if pin is None:
        return None
    pinned, image = pin
    if first_from(root, RECIPE) != image:
        raise DevkitKeyError(f'{RECIPE} does not start FROM the image {RPM_PIN} records')
    current = rpm_key(root)
    if pinned != current:
        raise DevkitKeyError(
            f'{RPM_PIN} is stale: the RPM image inputs changed. Record key: {current} with {RPM_ONE_STEP}')
    return image


def read_pin(root: Path = ROOT) -> tuple[str, str]:
    """Return (key, digest) from devkit-pin.txt; refuse any other shape."""
    malformed = DevkitKeyError(
        f'{PIN} is missing or malformed: it needs exactly one "key: <64 hex>" line and one '
        '"digest: sha256:<64 hex>" line')
    try:
        lines = (root / PIN).read_text(encoding='utf-8').splitlines()
    except (OSError, UnicodeDecodeError):
        raise malformed from None
    fields: dict[str, list[str]] = {}
    for line in lines:
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        name, sep, value = line.partition(':')
        if not sep:
            raise malformed
        fields.setdefault(name.strip(), []).append(value.strip())
    keys, digests = fields.get('key', []), fields.get('digest', [])
    if len(keys) == 1 and KEY.fullmatch(keys[0]) and digests == [PENDING]:
        raise DevkitKeyError(f'{PIN} records digest: {PENDING}, which is no longer a committed state: '
                             f'record key: {keys[0]} with {ONE_STEP}')
    if (len(keys) != 1 or len(digests) != 1 or not KEY.fullmatch(keys[0])
            or not DIGEST.fullmatch(digests[0])):
        raise malformed
    return keys[0], digests[0]


def check(root: Path = ROOT) -> str:
    current = key(root)
    pinned, digest = read_pin(root)
    if pinned != current:
        raise DevkitKeyError(
            f'{PIN} is stale: the kit inputs changed. Record key: {current} with {ONE_STEP}')
    image = check_rpms(root)
    rpms = f'; RPMs from {image}' if image else ''
    return f'devkit-key: {PIN} matches key {current} at {digest}{rpms}'


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--root', type=Path, default=ROOT)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--check', action='store_true', help=f'compare the key with {PIN} (and {RPM_PIN})')
    mode.add_argument('--rpms', action='store_true', help='print the RPM image key')
    args = parser.parse_args(argv)
    try:
        print(check(args.root) if args.check else rpm_key(args.root) if args.rpms else key(args.root))
        return 0
    except DevkitKeyError as exc:
        print(f'devkit-key: {exc}', file=sys.stderr)
    except (OSError, UnicodeDecodeError):
        print('devkit-key: a kit key input could not be read', file=sys.stderr)
    return 2


if __name__ == '__main__':
    raise SystemExit(main())
