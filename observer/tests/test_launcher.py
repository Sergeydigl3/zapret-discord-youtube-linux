"""Launcher-owned Observer slot selection and rollback tests."""
from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest

from observer.core.launcher import ObserverLauncher
from observer.core.paths import Paths


class TestObserverLauncher(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="observer-launcher-")
        self.paths = Paths(os.path.join(self.tmp, "var-lib-zapret"),
                           config_root=os.path.join(self.tmp, "etc-zapret"),
                           cache_root=os.path.join(self.tmp, "cache"),
                           run_root=os.path.join(self.tmp, "run"))
        os.environ["OBSERVER_LAUNCHER_STATE_ROOT"] = os.path.join(self.tmp, "launcher")
        self.launcher = ObserverLauncher(self.paths)

    def _slot(self, name, version, exit_code=0):
        path = os.path.join(self.tmp, "build-" + name)
        os.makedirs(os.path.join(path, "cli"), exist_ok=True)
        entry = os.path.join(path, "observer")
        with open(entry, "w", encoding="utf-8") as fh:
            fh.write("#!/usr/bin/env python3\nimport sys\nsys.exit(%d)\n" % exit_code)
        os.chmod(entry, 0o755)
        with open(os.path.join(path, "meta.json"), "w", encoding="utf-8") as fh:
            json.dump({"api": 1, "version": version, "entrypoint": entry}, fh)
        return self.launcher.self_candidate(path, name)

    def test_select_self_tests_and_rolls_back_previous_slot(self):
        a = self._slot("1.0.0", "1.0.0")
        b = self._slot("2.0.0", "2.0.0")
        self.assertEqual(self.launcher.self_select(a["candidate"])["action"], "switched")
        self.assertEqual(self.launcher.self_status()["active"], "1.0.0")
        self.assertEqual(self.launcher.self_select(b["candidate"])["action"], "switched")
        self.assertEqual(self.launcher.self_status()["active"], "2.0.0")
        self.assertEqual(self.launcher.self_rollback()["active"], "1.0.0")
        self.assertEqual(self.launcher.self_status()["active"], "1.0.0")

    def test_failed_self_test_does_not_switch_pointer(self):
        good = self._slot("1.0.0", "1.0.0")
        bad = self._slot("2.0.0", "2.0.0", exit_code=6)
        self.launcher.self_select(good["candidate"])
        from observer.core.errors import CandidateRejected
        with self.assertRaises(CandidateRejected):
            self.launcher.self_select(bad["candidate"])
        self.assertEqual(self.launcher.self_status()["active"], "1.0.0")

    def test_launcher_never_touches_zapret_pointer(self):
        self.paths.ensure_base()
        with open(self.paths.current, "w", encoding="utf-8") as fh:
            fh.write("sentinel")
        a = self._slot("1.0.0", "1.0.0")
        self.launcher.self_select(a["candidate"])
        self.assertTrue(os.path.exists(self.paths.current))


if __name__ == "__main__":
    unittest.main(verbosity=2)
