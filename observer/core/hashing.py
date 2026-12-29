"""Hash validation for generations, files and list sets."""

from __future__ import annotations

import os

from .errors import IntegrityError
from .util import sha256_file, sha256_json


def hash_tree(root, *, follow_symlinks=False):
    """Return ``{relative_posix_path: {...}}`` for *root*.

    Symlinks are recorded by target and never followed by default: a published
    generation must not contain links pointing outside its own directory.
    """
    root = os.path.abspath(root)
    entries = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        filenames.sort()
        rel_dir = os.path.relpath(dirpath, root)
        if rel_dir == ".":
            rel_dir = ""
        for name in list(dirnames) + list(filenames):
            full = os.path.join(dirpath, name)
            rel = os.path.join(rel_dir, name).replace(os.sep, "/")
            if rel.startswith("../") or rel == "..":
                raise IntegrityError("tree entry escapes root: %r" % rel)
            if os.path.islink(full):
                entries[rel] = {"type": "symlink", "target": os.readlink(full)}
            elif os.path.isdir(full):
                entries[rel] = {"type": "dir"}
            else:
                st = os.lstat(full)
                entries[rel] = {
                    "type": "file",
                    "sha256": sha256_file(full),
                    "size": st.st_size,
                    "mode": st.st_mode & 0o777,
                }
    return entries


def compare_tree(root, expected, *, ignore=("manifest.json",)):
    """Return a list of human readable differences between *root* and *expected*.

    *expected* is the map produced by :func:`hash_tree`. An empty list means
    the tree still matches the recorded manifest. The manifest itself is
    excluded because its hashes cover the tree; it is validated by digest.
    """
    actual = hash_tree(root)
    for name in ignore:
        actual.pop(name, None)
        expected = {k: v for k, v in expected.items() if k != name}
    problems = []
    for rel in sorted(set(actual) | set(expected)):
        if rel not in actual:
            problems.append("missing: %s" % rel)
            continue
        if rel not in expected:
            problems.append("unexpected: %s" % rel)
            continue
        exp = expected[rel]
        act = actual[rel]
        if exp.get("type") != act.get("type"):
            problems.append("type changed: %s" % rel)
            continue
        if act.get("type") == "file":
            if exp.get("sha256") != act.get("sha256"):
                problems.append("content changed: %s" % rel)
            elif exp.get("size") != act.get("size"):
                problems.append("size changed: %s" % rel)
        elif act.get("type") == "symlink":
            if exp.get("target") != act.get("target"):
                problems.append("link target changed: %s" % rel)
    return problems


def manifest_digest(manifest):
    """Digest of the manifest body without its own ``digest`` field."""
    body = {k: v for k, v in manifest.items() if k != "digest"}
    return sha256_json(body)


def validate_manifest_hashes(manifest):
    """Check every ``files`` entry of a candidate manifest is internally sane."""
    problems = []
    files = manifest.get("files") or []
    if not isinstance(files, list):
        return ["manifest.files must be a list"]
    seen = set()
    for index, entry in enumerate(files):
        if not isinstance(entry, dict):
            problems.append("files[%d]: not an object" % index)
            continue
        path = entry.get("path")
        digest = entry.get("sha256")
        if not isinstance(path, str) or not path:
            problems.append("files[%d]: missing path" % index)
            continue
        norm = path.replace("\\", "/")
        if norm.startswith("/") or ".." in norm.split("/"):
            problems.append("files[%d]: path escapes root: %s" % (index, path))
            continue
        if norm in seen:
            problems.append("files[%d]: duplicate path: %s" % (index, path))
            continue
        seen.add(norm)
        if not isinstance(digest, str) or len(digest) != 64:
            problems.append("files[%d]: invalid sha256 for %s" % (index, path))
            continue
        try:
            int(digest, 16)
        except ValueError:
            problems.append("files[%d]: non-hex sha256 for %s" % (index, path))
    return problems
