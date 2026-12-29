"""Tiny stdlib test runner plus helpers shared by the Observer integration tests.

Run with:  python3 observer/tests/test_integration.py -v
           python3 -m unittest discover -s observer/tests -p 'test_integration*.py'

The harness avoids pytest on purpose: CI images only guarantee CPython 3.9+.
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
OBSERVER_ROOT = os.path.dirname(TESTS_DIR)
REPO_ROOT = os.path.dirname(OBSERVER_ROOT)

for _p in (REPO_ROOT,):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def make_paths(base):
    """Return an isolated Paths instance rooted under *base*."""
    from observer.core.paths import Paths

    return Paths(
        os.path.join(base, "var-lib-zapret"),
        config_root=os.path.join(base, "etc-zapret"),
        cache_root=os.path.join(base, "var-cache-zapret"),
        run_root=os.path.join(base, "run-zapret"),
    )


class ObserverTestCase(unittest.TestCase):
    """Base class that creates a disposable, fully isolated state store."""

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.mkdtemp(prefix="observer-it-")
        self.paths = make_paths(self.tmp)
        self.paths.ensure_base()
        # Atomic publish renames a staging dir into generations/; keep both on
        # one filesystem so EXDEV is impossible and the rename is truly atomic.
        os.makedirs(self.paths.staging, exist_ok=True)

    def tearDown(self):
        _rmtree_force(self.tmp)
        super().tearDown()


def read_jsonl(path):
    import json

    records = []
    if not os.path.exists(path):
        return records
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                records.append(json.loads(line))
    return records


def snapshot_tree(root):
    """Content + link snapshot used to prove an operation left paths untouched."""
    state = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in dirnames:
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root)
            if os.path.islink(full):
                state[rel] = ("link", os.readlink(full))
            else:
                state[rel] = ("dir", None)
        for name in filenames:
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root)
            if os.path.islink(full):
                state[rel] = ("link", os.readlink(full))
            else:
                with open(full, "rb") as fh:
                    state[rel] = ("file", fh.read())
    return state


def _rmtree_force(root):
    """Remove a tree that may contain read-only generation directories."""
    if not os.path.exists(root):
        return
    for dirpath, dirnames, filenames in os.walk(root):
        try:
            os.chmod(dirpath, 0o755)
        except OSError:
            pass
        for name in filenames:
            full = os.path.join(dirpath, name)
            if not os.path.islink(full):
                try:
                    os.chmod(full, 0o644)
                except OSError:
                    pass
    shutil.rmtree(root, ignore_errors=True)


def read_text(path, encoding="utf-8"):
    with open(path, "r", encoding=encoding) as fh:
        return fh.read()


def read_bytes(path):
    with open(path, "rb") as fh:
        return fh.read()

