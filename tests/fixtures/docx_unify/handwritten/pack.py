#!/usr/bin/python3
"""Zip every docNN/ directory beside this script into docNN.docx.

Rules followed: [Content_Types].xml is the first entry, then _rels/.rels,
then the remaining parts in sorted order; every entry is deflated; entry
timestamps are fixed (1980-01-01, which is also what Word writes) so that the
packed bytes are reproducible. Python standard library only.
"""
import os
import re
import sys
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
FIXED = (1980, 1, 1, 0, 0, 0)


def parts(root):
    found = []
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            full = os.path.join(dirpath, name)
            found.append(os.path.relpath(full, root).replace(os.sep, "/"))
    first = ["[Content_Types].xml", "_rels/.rels"]
    for name in first:
        if name not in found:
            raise SystemExit(f"{root}: missing {name}")
    rest = sorted(p for p in found if p not in first)
    return first + rest


def pack(name):
    root = os.path.join(HERE, name)
    out = os.path.join(HERE, name + ".docx")
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for part in parts(root):
            info = zipfile.ZipInfo(part, FIXED)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0
            with open(os.path.join(root, part), "rb") as fh:
                zf.writestr(info, fh.read())
    return out


def main():
    names = sorted(d for d in os.listdir(HERE)
                   if re.fullmatch(r"doc\d\d", d) and os.path.isdir(os.path.join(HERE, d)))
    if len(sys.argv) > 1:
        names = [n for n in names if n in sys.argv[1:]]
    for name in names:
        print(pack(name))


if __name__ == "__main__":
    main()
