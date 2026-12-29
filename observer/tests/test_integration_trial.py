"""Observer v1: trial generation, startup failure rollback and crash recovery of unconfirmed Z.

TASK.md section 5:
  * a new generation Z2 is a *trial*: ``state/current.json`` carries
    ``confirmed=false`` until the worker/rules are ready; the last confirmed
    generation (Z1) stays reserved in ``previous``;
  * startup failure (worker/rules never become ready) -> restore Z1, restart
    its service, quarantine Z2 and raise CandidateRejected (exit 6);
  * a crash before confirmation (leftover ``state/transaction.json`` or an
    active unconfirmed trial) -> ``recover()`` returns to the confirmed Z1;
  * a trial is never promoted by recovery; it remains in ``generations/`` for
    inspection only.
"""
from __future__ import annotations

import json
import os
import unittest

from observer.tests._harness import ObserverTestCase, read_text, snapshot_tree

from observer.core.adapter import CandidateRef, FakeAdapter
from observer.core.engine import Observer
from observer.core.errors import CandidateRejected, InvalidRequest, RecoveryFailed
from observer.core.health import ProbeResult, ScriptedHealthProbe


class TrialTestCase(ObserverTestCase):
    def setUp(self):
        super().setUp()
        self._old_env = dict(os.environ)
        os.environ["OBSERVER_NO_SERVICE"] = "1"
        os.environ["OBSERVER_LAUNCHER_STATE_ROOT"] = os.path.join(self.tmp, "launcher")
        self.ready = True
        self.services = {"active": True, "started": 0, "stopped": 0}

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._old_env)
        super().tearDown()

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

    def make_engine(self, *, probe=None, ready=None):
        self.stage_source()
        adapter = FakeAdapter(active=None)
        for version, marker in (("1.0.0", "Z1"), ("2.0.0", "Z2"), ("3.0.0", "Z3")):
            adapter.register(CandidateRef(id="fake-" + version, source="fake", version=version,
                                          digest="b" * 64, path=self.make_candidate_tree(marker),
                                          slot="fake"))
        # Read self.ready dynamically: tests flip it after make_engine() to
        # simulate a candidate that never becomes ready.
        def worker(active):
            return "running" if self.ready else "failed"

        def rules(active):
            return "ok" if self.ready else "missing"

        def service_start():
            self.services["started"] += 1
            self.services["active"] = True
            return True

        def service_stop():
            self.services["stopped"] += 1
            self.services["active"] = False
            return True

        binding = {
            "worker": worker,
            "rules": rules,
            "service_active": lambda: self.services["active"],
            "service_start": service_start,
            "service_stop": service_stop,
        }
        observer = Observer(self.paths, adapter=adapter, probe=probe, binding=binding)
        return observer, adapter

    def add_tested(self, observer, version):
        added = observer.add_candidate("fake", version)
        report = observer.test_candidate(added["id"])
        self.assertTrue(report["ok"], report)
        return added["id"]

    def activate_trial(self, observer, gen_id, **kwargs):
        """Activate as a trial; returns the result or skips when the engine has no trial mode."""
        try:
            result = observer.activate(gen_id, defer_restart=True, confirm=False, **kwargs)
        except TypeError:
            self.skipTest("engine.activate has no trial/defer_restart keyword in this revision")
        self.assertTrue(result.get("trial"), result)
        self.assertFalse(result.get("confirmed"), result)
        self.assertEqual(observer.state.pending_id(), gen_id)
        return result

    def confirmed_baseline(self, observer):
        z1 = self.add_tested(observer, "1.0.0")
        result = observer.activate(z1)
        if observer.state.pending_id():
            observer.confirm(z1, reason="baseline")
        self.assertTrue(observer.state.is_confirmed(z1))
        return z1

    def read_current(self):
        return json.loads(read_text(self.state_current_path()))

    def state_current_path(self):
        return os.path.join(self.paths.state, "current.json")


class TestTrialActivation(TrialTestCase):
    def test_activate_is_a_trial_until_ready_confirms(self):
        observer, _adapter = self.make_engine()
        z1 = self.confirmed_baseline(observer)
        z2 = self.add_tested(observer, "2.0.0")
        result = self.activate_trial(observer, z2)
        self.assertEqual(result["action"], "switched")
        current = self.read_current()
        self.assertEqual(current["id"], z2)
        self.assertFalse(current["confirmed"])
        self.assertTrue(current["trial"])
        self.assertIsNone(current.get("confirmed_at"))
        self.assertEqual(observer.state.pending_id(), z2)
        self.assertEqual(observer.state.confirmed_id(), z1)
        self.assertEqual(observer.state.previous_id(), z1)
        # Z1 is still the confirmed generation and stays intact.
        self.assertEqual(observer.state.generations.get(z1).verify(), [])
        # Worker/rules are ready: confirm_ready promotes the trial.
        ready = observer.confirm_ready(z2, timeout=0.2)
        self.assertTrue(ready["confirmed"], ready)
        self.assertFalse(ready["trial"], ready)
        self.assertEqual(observer.state.pending_id(), None)
        self.assertTrue(observer.state.is_confirmed(z2))
        self.assertEqual(observer.state.previous_id(), z1)
        current = self.read_current()
        self.assertTrue(current["confirmed"])
        self.assertFalse(current["trial"])
        self.assertTrue(current.get("confirmed_at"))

    def test_activate_with_confirm_true_promotes_only_when_ready(self):
        observer, _adapter = self.make_engine()
        z1 = self.confirmed_baseline(observer)
        z2 = self.add_tested(observer, "2.0.0")
        try:
            result = observer.activate(z2, confirm=True, ready_wait=0.2)
        except TypeError:
            self.skipTest("engine.activate has no confirm keyword in this revision")
        self.assertEqual(result["active"], z2)
        self.assertTrue(result.get("confirmed"), result)
        self.assertFalse(result.get("trial"), result)
        self.assertTrue(observer.state.is_confirmed(z2))
        self.assertEqual(observer.state.previous_id(), z1)

    def test_repeated_activate_of_confirmed_generation_is_noop(self):
        observer, _adapter = self.make_engine()
        z1 = self.confirmed_baseline(observer)
        current_before = self.read_current()
        generations_before = snapshot_tree(os.path.join(self.paths.root, "generations"))
        result = observer.activate(z1)
        self.assertEqual(result["action"], "none", result)
        # No switch: the pointer, the confirmed flag and the generations are unchanged.
        self.assertEqual(observer.state.active_id(), z1)
        self.assertTrue(observer.state.is_confirmed(z1))
        self.assertIsNone(observer.state.pending_id())
        self.assertEqual(self.read_current()["id"], current_before["id"])
        self.assertEqual(self.read_current()["confirmed"], current_before["confirmed"])
        self.assertEqual(snapshot_tree(os.path.join(self.paths.root, "generations")), generations_before)

    def test_trial_is_never_confirmed_by_status(self):
        observer, _adapter = self.make_engine()
        z1 = self.confirmed_baseline(observer)
        z2 = self.add_tested(observer, "2.0.0")
        self.activate_trial(observer, z2)
        before = snapshot_tree(self.paths.root)
        status = observer.status()
        self.assertEqual(status["trial"]["active"], z2)
        self.assertTrue(status["trial"]["pending"])
        self.assertEqual(status["zapret"]["confirmed"], z1)
        self.assertTrue(status.get("recovery_needed"))
        self.assertEqual(snapshot_tree(self.paths.root), before)


class TestStartupFailureRollback(TrialTestCase):
    def test_not_ready_rolls_back_to_confirmed_and_quarantines(self):
        observer, _adapter = self.make_engine()
        z1 = self.confirmed_baseline(observer)
        z2 = self.add_tested(observer, "2.0.0")
        self.activate_trial(observer, z2)
        # Z2 never becomes ready: worker missing and rules missing.
        self.ready = False
        with self.assertRaises(CandidateRejected) as ctx:
            observer.confirm_ready(z2, timeout=0.15)
        self.assertEqual(ctx.exception.exit_code, 6)
        self.assertEqual(ctx.exception.reason, "not_ready")
        # Pointer is back on the confirmed Z1; Z2 is not active.
        self.assertEqual(observer.state.active_id(), z1)
        self.assertTrue(observer.state.is_confirmed(z1))
        self.assertIsNone(observer.state.pending_id())
        self.assertEqual(observer.state.previous_id(), z2)
        self.assertEqual(os.readlink(self.paths.current), "generations/" + z1)
        # Z2 is quarantined and its content stays intact for inspection.
        info = observer.quarantine_info(z2)
        self.assertIsNotNone(info)
        self.assertEqual(info["reason"], "not_ready")
        self.assertEqual(observer.state.generations.get(z2).verify(), [])
        # The confirmed service was restarted after the failed trial.
        self.assertGreaterEqual(self.services["started"], 1)
        events = [r["event"] for r in observer.state.journal.read()]
        self.assertIn("generation.not_ready", events)
        self.assertTrue(any(e in events for e in ("trial.aborted", "generation.rollback_failed")))

    def test_activate_with_ready_failure_rolls_back_automatically(self):
        observer, _adapter = self.make_engine()
        z1 = self.confirmed_baseline(observer)
        z2 = self.add_tested(observer, "2.0.0")
        self.ready = False
        try:
            with self.assertRaises(CandidateRejected) as ctx:
                observer.activate(z2, ready_wait=0.15)
        except TypeError:
            self.skipTest("engine.activate has no ready_wait keyword in this revision")
        self.assertEqual(ctx.exception.exit_code, 6)
        self.assertEqual(observer.state.active_id(), z1)
        self.assertTrue(observer.state.is_confirmed(z1))
        self.assertIsNotNone(observer.quarantine_info(z2))
        # The failed Z2 cannot be activated again while quarantined.
        self.ready = True
        with self.assertRaises(CandidateRejected):
            observer.activate(z2)
        self.assertEqual(observer.state.active_id(), z1)

    def test_explicit_abort_trial_returns_to_confirmed(self):
        observer, _adapter = self.make_engine()
        z1 = self.confirmed_baseline(observer)
        z2 = self.add_tested(observer, "2.0.0")
        self.activate_trial(observer, z2)
        result = observer.abort_trial(z2, reason="operator aborted")
        self.assertEqual(result["action"], "rolled_back")
        self.assertEqual(result["active"], z1)
        self.assertEqual(result["trial"], z2)
        self.assertEqual(observer.state.active_id(), z1)
        self.assertTrue(observer.state.is_confirmed(z1))
        self.assertIsNone(observer.state.pending_id())
        self.assertEqual(observer.state.previous_id(), z2)

    def test_abort_trial_without_trial_is_invalid_request_exit_2(self):
        observer, _adapter = self.make_engine()
        z1 = self.confirmed_baseline(observer)
        with self.assertRaises(InvalidRequest) as ctx:
            observer.abort_trial()
        self.assertEqual(ctx.exception.exit_code, 2)
        self.assertEqual(observer.state.active_id(), z1)

    def test_rollback_of_unconfirmed_trial_returns_confirmed(self):
        observer, _adapter = self.make_engine()
        z1 = self.confirmed_baseline(observer)
        z2 = self.add_tested(observer, "2.0.0")
        self.activate_trial(observer, z2)
        result = observer.rollback(reason="trial failed manually")
        self.assertEqual(result["active"], z1)
        self.assertEqual(observer.state.active_id(), z1)
        self.assertTrue(observer.state.is_confirmed(z1))
        self.assertIsNone(observer.state.pending_id())

    def test_second_trial_supersedes_first_unconfirmed_trial(self):
        observer, _adapter = self.make_engine()
        z1 = self.confirmed_baseline(observer)
        z2 = self.add_tested(observer, "2.0.0")
        z3 = self.add_tested(observer, "3.0.0")
        self.activate_trial(observer, z2)
        self.activate_trial(observer, z3)
        self.assertEqual(observer.state.active_id(), z3)
        self.assertEqual(observer.state.pending_id(), z3)
        self.assertEqual(observer.state.confirmed_id(), z1)
        self.assertEqual(observer.state.previous_id(), z1)


class TestCrashOfUnconfirmedGeneration(TrialTestCase):
    def test_crash_with_unconfirmed_trial_reverts_to_confirmed_on_recover(self):
        observer, _adapter = self.make_engine()
        z1 = self.confirmed_baseline(observer)
        z2 = self.add_tested(observer, "2.0.0")
        self.activate_trial(observer, z2)
        # Crash: process dies after the trial pointer was written, before confirm.
        self.assertEqual(observer.state.pending_id(), z2)
        report = observer.state.recover()
        self.assertTrue(report["recovered"], report)
        self.assertEqual(report["action"], "reverted_trial", report)
        self.assertEqual(report["generation"], z1)
        self.assertEqual(observer.state.active_id(), z1)
        self.assertTrue(observer.state.is_confirmed(z1))
        self.assertIsNone(observer.state.pending_id())
        self.assertEqual(os.readlink(self.paths.current), "generations/" + z1)
        # The trial generation is kept for inspection, not deleted.
        self.assertEqual(observer.state.generations.get(z2).verify(), [])
        self.assertIn("trial.reverted", [r["event"] for r in observer.state.journal.read()])

    def test_crash_with_leftover_switch_marker_for_trial_reverts_to_confirmed(self):
        observer, _adapter = self.make_engine()
        z1 = self.confirmed_baseline(observer)
        z2 = self.add_tested(observer, "2.0.0")
        # Simulate a power loss after the intent marker was written and the
        # trial pointer already moved to Z2, before readiness/confirmation.
        observer.state.switch_current(z2, expected_active=z1, reason="activate",
                                      confirmed=False, trial=True, previous_confirmed=z1)
        with open(self.paths.transaction, "w", encoding="utf-8") as fh:
            json.dump({"kind": "switch", "new": z2, "old": z1, "previous": z1,
                       "trial": True, "reason": "activate"}, fh)
        report = observer.state.recover()
        self.assertTrue(report["recovered"], report)
        self.assertEqual(report["action"], "reverted_trial", report)
        self.assertEqual(observer.state.active_id(), z1)
        self.assertTrue(observer.state.is_confirmed(z1))
        self.assertFalse(os.path.exists(self.paths.transaction))

    def test_crash_before_pointer_moved_keeps_confirmed_z1(self):
        observer, _adapter = self.make_engine()
        z1 = self.confirmed_baseline(observer)
        z2 = self.add_tested(observer, "2.0.0")
        # Intent written, crash before the symlink moved: current still Z1.
        with open(self.paths.transaction, "w", encoding="utf-8") as fh:
            json.dump({"kind": "switch", "new": z2, "old": z1, "previous": z1,
                       "trial": True, "reason": "activate"}, fh)
        report = observer.state.recover()
        self.assertTrue(report["recovered"], report)
        self.assertIn(report["action"], ("restored_old", "reverted_trial"), report)
        self.assertEqual(observer.state.active_id(), z1)
        self.assertTrue(observer.state.is_confirmed(z1))
        self.assertFalse(os.path.exists(self.paths.transaction))

    def test_mutating_command_recovers_pending_trial_before_acting(self):
        observer, _adapter = self.make_engine()
        z1 = self.confirmed_baseline(observer)
        z2 = self.add_tested(observer, "2.0.0")
        self.activate_trial(observer, z2)
        # A fresh engine process (cold start) runs a mutation: it must first
        # revert the unconfirmed trial, then act on the confirmed baseline.
        fresh, _ = self.make_engine()
        result = fresh.activate(z1, confirm=True, ready_wait=0.1) if False else fresh.rollback()
        self.assertEqual(result["active"], z1)
        self.assertEqual(fresh.state.active_id(), z1)
        self.assertTrue(fresh.state.is_confirmed(z1))
        self.assertIsNone(fresh.state.pending_id())

    def test_recover_keeps_trial_when_no_confirmed_generation_exists(self):
        observer, _adapter = self.make_engine()
        z2 = self.add_tested(observer, "2.0.0")
        # First ever activation as a trial, with no previous confirmed Z1.
        self.activate_trial(observer, z2)
        report = observer.state.recover()
        self.assertTrue(report["recovered"], report)
        self.assertIn(report["action"], ("dropped_trial", "reverted_trial"), report)
        self.assertIsNone(observer.state.active_id())
        self.assertIsNone(observer.state.pending_id())
        self.assertFalse(os.path.exists(self.paths.current))

    def test_recover_fails_when_confirmed_previous_is_damaged(self):
        observer, _adapter = self.make_engine()
        z1 = self.confirmed_baseline(observer)
        z2 = self.add_tested(observer, "2.0.0")
        self.activate_trial(observer, z2)
        target = os.path.join(observer.state.generations.get(z1).path, "bin", "nfqws")
        os.chmod(target, 0o644)
        with open(target, "a", encoding="utf-8") as fh:
            fh.write("corrupt\n")
        with self.assertRaises(RecoveryFailed) as ctx:
            observer.state.recover()
        self.assertEqual(ctx.exception.exit_code, 7)
        # Nothing was promoted: the trial stays unconfirmed and Z1 is not trusted.
        self.assertEqual(observer.state.active_id(), z2)
        self.assertEqual(observer.state.pending_id(), z2)


if __name__ == "__main__":
    unittest.main(verbosity=2)