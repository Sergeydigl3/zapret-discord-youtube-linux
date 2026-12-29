"""Observer v1: independence of the Observer slot cycle and the zapret generation cycle.

TASK.md sections 1, 3 and 5: the Observer slot (O1/O2) is owned by the launcher
(``paths.observer_state``: ``observer-current``, ``self.json``, ``slots/``), the
zapret generation (Z1/Z2) is owned by the engine state store (``paths.root``:
``current``, ``previous``, ``state/current.json``, ``generations/``).  Neither
cycle may change the other's files or pointers:

  * launcher: ``self_select`` / ``self_rollback`` never touch ``/var/lib/zapret``
    (current/previous/generations/state), even when a zapret generation is active;
  * engine: ``activate`` / ``rollback`` / ``confirm`` never touch launcher slots,
    ``observer-current`` or ``self.json``; Observer slot O2 survives a zapret
    rollback to Z1;
  * a repeated notification of the already active Observer slot is a no-op;
  * status is read-only (no recovery, no journal append, no file creation).
"""
from __future__ import annotations

import json
import os
import unittest

from observer.tests._harness import ObserverTestCase, read_text, snapshot_tree

from observer.core.adapter import CandidateRef, FakeAdapter
from observer.core.engine import Observer
from observer.core.health import ProbeResult, ScriptedHealthProbe
from observer.core.launcher import ObserverLauncher


class IndependenceTestCase(ObserverTestCase):
    def setUp(self):
        super().setUp()
        self._old_env = dict(os.environ)
        os.environ["OBSERVER_NO_SERVICE"] = "1"
        os.environ["OBSERVER_LAUNCHER_STATE_ROOT"] = os.path.join(self.tmp, "launcher")
        self.launcher = ObserverLauncher(self.paths)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._old_env)
        super().tearDown()

    # -- launcher slot helpers -------------------------------------------
    def make_slot(self, name, version=None, exit_code=0):
        path = os.path.join(self.tmp, "build-" + name)
        os.makedirs(os.path.join(path, "cli"), exist_ok=True)
        entry = os.path.join(path, "observer")
        with open(entry, "w", encoding="utf-8") as fh:
            fh.write("#!/usr/bin/env python3\nimport sys\nsys.exit(%d)\n" % exit_code)
        os.chmod(entry, 0o755)
        with open(os.path.join(path, "meta.json"), "w", encoding="utf-8") as fh:
            json.dump({"api": 1, "version": version or name, "entrypoint": entry}, fh)
        return self.launcher.self_candidate(path, name)

    def select_observer_slot(self, name, version=None, exit_code=0):
        return self.launcher.self_select(self.make_slot(name, version, exit_code)["candidate"])

    # -- zapret generation helpers ---------------------------------------
    def stage_source(self, name="fake"):
        src = os.path.join(self.paths.sources, name)
        os.makedirs(os.path.join(src, "bin"), exist_ok=True)
        os.makedirs(os.path.join(src, "adapter"), exist_ok=True)
        with open(os.path.join(src, "bin", "nfqws"), "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\necho Z1\n")
        with open(os.path.join(src, "adapter", "launch"), "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\necho launch\n")
        with open(os.path.join(src, "strategy.bat"), "w", encoding="utf-8") as fh:
            fh.write("--filter-tcp=443 --hostlist=lists/base.txt\n")
        return src

    def make_candidate_tree(self, marker):
        tree = os.path.join(self.tmp, "candidate-tree-" + marker)
        os.makedirs(os.path.join(tree, "bin"), exist_ok=True)
        os.makedirs(os.path.join(tree, "adapter"), exist_ok=True)
        with open(os.path.join(tree, "bin", "nfqws"), "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\necho %s\n" % marker)
        with open(os.path.join(tree, "adapter", "launch"), "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\necho launch\n")
        return tree

    def make_engine(self, *, probe=None, binding=None):
        self.stage_source()
        adapter = FakeAdapter(active=None)
        for version, marker in (("1.0.0", "Z1"), ("2.0.0", "Z2")):
            adapter.register(CandidateRef(id="fake-" + version, source="fake", version=version,
                                          digest="b" * 64, path=self.make_candidate_tree(marker),
                                          slot="fake"))
        binding = dict(binding or {})
        binding.setdefault("service_active", lambda: True)
        binding.setdefault("worker", lambda active: "running")
        binding.setdefault("rules", lambda active: "ok")
        observer = Observer(self.paths, adapter=adapter, probe=probe, binding=binding)
        return observer, adapter

    def add_confirmed_generation(self, observer, version="1.0.0"):
        added = observer.add_candidate("fake", version)
        report = observer.test_candidate(added["id"])
        self.assertTrue(report["ok"], report)
        observer.activate(added["id"])
        # Activation is a trial until ready; the bound worker/rules are ready,
        # so promote explicitly if the revision leaves it pending.
        if observer.state.pending_id() == added["id"]:
            observer.confirm(added["id"], reason="test confirmed")
        self.assertTrue(observer.state.is_confirmed(added["id"]))
        return added["id"]

    def zapret_snapshot(self):
        return snapshot_tree(self.paths.root)

    def launcher_snapshot(self):
        return snapshot_tree(self.launcher.state_root)


class TestObserverCycleLeavesZapretAlone(IndependenceTestCase):
    def test_launcher_switch_and_rollback_do_not_touch_zapret_state(self):
        observer, _adapter = self.make_engine()
        z1 = self.add_confirmed_generation(observer, "1.0.0")
        before = self.zapret_snapshot()
        first = self.select_observer_slot("1.0.0")
        self.assertEqual(first["action"], "switched")
        self.assertEqual(self.zapret_snapshot(), before,
                         "selecting an Observer slot must not change zapret state")
        second = self.select_observer_slot("2.0.0")
        self.assertEqual(second["action"], "switched")
        self.assertEqual(self.launcher.self_status()["active"], "2.0.0")
        self.assertEqual(self.zapret_snapshot(), before)
        rolled = self.launcher.self_rollback()
        self.assertEqual(rolled["active"], "1.0.0")
        self.assertEqual(self.zapret_snapshot(), before)
        self.assertEqual(observer.state.active_id(), z1)

    def test_launcher_failed_self_test_keeps_pointer_and_never_touches_zapret(self):
        observer, _adapter = self.make_engine()
        z1 = self.add_confirmed_generation(observer, "1.0.0")
        self.select_observer_slot("1.0.0")
        zapret_before = self.zapret_snapshot()
        launcher_before = self.launcher_snapshot()
        bad_slot_path = self.make_slot("2.0.0", exit_code=6)["path"]
        with self.assertRaises(Exception):
            self.launcher.self_select(bad_slot_path)
        self.assertEqual(self.launcher.self_status()["active"], "1.0.0")
        self.assertEqual(self.zapret_snapshot(), zapret_before)
        # Staging the rejected slot adds its directory; the pointer and the
        # launcher state file must be byte-identical to before the attempt.
        after = self.launcher_snapshot()
        for name, value in launcher_before.items():
            self.assertEqual(after.get(name), value, "launcher entry changed: %s" % name)
        self.assertEqual(observer.state.active_id(), z1)

    def test_repeated_observer_notification_is_a_noop(self):
        self.select_observer_slot("1.0.0")
        self.select_observer_slot("2.0.0")
        # Re-delivering the already active slot must not move pointers or write state.
        before_status = self.launcher.self_status()
        before_links = {n: os.readlink(os.path.join(self.launcher.state_root, n))
                        for n in ("observer-current",)}
        self.launcher.self_select(self.launcher.self_status()["active"])
        after_status = self.launcher.self_status()
        self.assertEqual(after_status["active"], before_status["active"])
        self.assertEqual(after_status["previous"], before_status["previous"])
        for name, target in before_links.items():
            self.assertEqual(os.readlink(os.path.join(self.launcher.state_root, name)), target)


class TestEngineCycleLeavesObserverAlone(IndependenceTestCase):
    def test_delivering_new_observer_slot_does_not_restart_or_switch_zapret(self):
        observer, _adapter = self.make_engine()
        z1 = self.add_confirmed_generation(observer, "1.0.0")
        zapret_before = self.zapret_snapshot()
        self.select_observer_slot("1.0.0")
        # System delivers O2 (new Observer slot): select it while Z1 runs.
        self.select_observer_slot("2.0.0")
        self.assertEqual(self.launcher.self_status()["active"], "2.0.0")
        self.assertEqual(self.zapret_snapshot(), zapret_before,
                         "Observer slot change must not change zapret pointers or generations")
        self.assertEqual(observer.state.active_id(), z1)

    def test_engine_activate_and_rollback_do_not_touch_launcher_state(self):
        observer, _adapter = self.make_engine()
        self.select_observer_slot("1.0.0")
        self.select_observer_slot("2.0.0")
        launcher_before = self.launcher_snapshot()
        z1 = self.add_confirmed_generation(observer, "1.0.0")
        z2 = self.add_confirmed_generation(observer, "2.0.0")
        self.assertEqual(observer.state.active_id(), z2)
        observer.rollback(reason="Z2 failed health")
        self.assertEqual(observer.state.active_id(), z1)
        self.assertEqual(observer.state.previous_id(), z2)
        self.assertEqual(self.launcher_snapshot(), launcher_before,
                         "zapret activate/rollback must not modify Observer launcher state")
        self.assertEqual(self.launcher.self_status()["active"], "2.0.0",
                         "Observer O2 stays active after zapret rolls back to Z1")

    def test_zapret_rollback_keeps_newer_observer_slot_active(self):
        self.select_observer_slot("1.0.0")
        self.select_observer_slot("2.0.0")
        observer, _adapter = self.make_engine()
        z1 = self.add_confirmed_generation(observer, "1.0.0")
        z2 = self.add_confirmed_generation(observer, "2.0.0")
        self.assertEqual(observer.state.active_id(), z2)
        observer.rollback()
        self.assertEqual(observer.state.active_id(), z1)
        self.assertEqual(self.launcher.self_status()["active"], "2.0.0")
        self.assertEqual(self.launcher.self_status()["previous"], "1.0.0")

    def test_engine_never_creates_launcher_files_when_absent(self):
        launcher_root = self.launcher.state_root
        self.assertFalse(os.path.exists(launcher_root))
        observer, _adapter = self.make_engine()
        z1 = self.add_confirmed_generation(observer, "1.0.0")
        z2 = self.add_confirmed_generation(observer, "2.0.0")
        observer.rollback()
        self.assertEqual(observer.state.active_id(), z1)
        self.assertFalse(os.path.exists(launcher_root),
                         "engine activate/rollback must not create launcher state root")

    def test_observer_self_file_content_mentions_no_zapret_generation(self):
        self.select_observer_slot("1.0.0")
        self.select_observer_slot("2.0.0")
        text = read_text(self.paths.observer_self_file)
        data = json.loads(text)
        self.assertEqual(data["active"], "2.0.0")
        self.assertEqual(data["previous"], "1.0.0")
        self.assertNotIn("gen-", text)


class TestStatusIsReadOnly(IndependenceTestCase):
    def test_status_does_not_create_or_modify_store_files(self):
        observer, _adapter = self.make_engine()
        z1 = self.add_confirmed_generation(observer, "1.0.0")
        before = self.zapret_snapshot()
        status = observer.status()
        self.assertEqual(status["zapret"]["active"], z1)
        self.assertEqual(self.zapret_snapshot(), before,
                         "status must be read-only: no recovery, no journal append, no new files")

    def test_status_is_read_only_with_pending_transaction_marker(self):
        observer, _adapter = self.make_engine()
        z1 = self.add_confirmed_generation(observer, "1.0.0")
        with open(self.paths.transaction, "w", encoding="utf-8") as fh:
            json.dump({"kind": "switch", "new": z1, "old": z1}, fh)
        before = self.zapret_snapshot()
        status = observer.status()
        self.assertTrue(status.get("interrupted") or status.get("recovery_needed"), status)
        self.assertEqual(self.zapret_snapshot(), before,
                         "status must report an interrupted transaction without recovering it")
        self.assertTrue(os.path.exists(self.paths.transaction),
                        "status must not clear state/transaction.json")

    def test_status_is_read_only_for_unconfirmed_trial_generation(self):
        state = Observer(self.paths, adapter=FakeAdapter(active=None)).state
        observer, _adapter = self.make_engine()
        z1 = self.add_confirmed_generation(observer, "1.0.0")
        z2 = observer.add_candidate("fake", "2.0.0")["id"]
        report = observer.test_candidate(z2)
        self.assertTrue(report["ok"], report)
        try:
            observer.state.switch_current(z2, expected_active=z1, reason="activate",
                                          confirmed=False, trial=True, previous_confirmed=z1)
        except TypeError:
            self.skipTest("state.switch_current has no trial keyword in this revision")
        self.assertEqual(observer.state.pending_id(), z2)
        before = self.zapret_snapshot()
        status = observer.status()
        self.assertEqual(self.zapret_snapshot(), before,
                         "status must not revert an unconfirmed trial; that is recover()")
        self.assertTrue(status.get("trial", {}).get("pending") or status.get("recovery_needed"),
                        "status must report the unconfirmed trial: %r" % (status,))
        self.assertEqual(observer.state.pending_id(), z2)


if __name__ == "__main__":
    unittest.main(verbosity=2)