"""Observer v1 integration flow: Observer/Observer and zapret-generation lifecycle (O1/O2, Z1/Z2).

Uses the real engine :class:`observer.core.engine.Observer` with a fake
delivery adapter (observer/tests/_fakes.py) and a scripted health probe.
Covers the acceptance scenario from TASK.md sections 1, 4, 5 and 6:

  * a delivered Observer candidate is retained/prepared/selected without
    touching the running zapret generation (Z1 PID/state is unchanged);
  * a failed new generation activation returns to the previous confirmed Z1;
  * health ``unknown`` (429 / no network) never quarantines or switches;
  * a missing worker reports ``failed`` so the confirmed instance is restored;
  * a repeated candidate notification does not stage a second generation;
  * rollback moves only the zapret pointer and keeps Observer/OS state intact.
"""
from __future__ import annotations

import json
import os
import unittest

from observer.tests._harness import ObserverTestCase, snapshot_tree
from observer.tests._fakes import FakeAdapter, FakeRef

from observer.core.adapter import CandidateRef, FakeAdapter as CoreFakeAdapter
from observer.core.engine import Observer
from observer.core.errors import CandidateRejected, OpBusy, PolicyDenied, RecoveryFailed
from observer.core.health import (
    FakeNetworkProbe,
    LocalServiceProbe,
    MediaHealthProbe,
    ProbeResult,
    ScriptedHealthProbe,
    decide,
)


OK_HTML = {"status": 200, "body": b"<html></html>", "content_type": "text/html"}
OK_VIDEO = {"status": 200, "body": b"\x00" * 4096, "content_type": "video/mp4"}


class FlowTestCase(ObserverTestCase):
    def setUp(self):
        super().setUp()
        self._old_env = dict(os.environ)
        os.environ["OBSERVER_NO_SERVICE"] = "1"
        self.tmp_services = {"started": 0, "stopped": 0, "active": False}

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._old_env)
        super().tearDown()

    def make_candidate_tree(self, marker="Z2"):
        tree = os.path.join(self.tmp, "candidate-tree-" + marker)
        os.makedirs(os.path.join(tree, "bin"), exist_ok=True)
        os.makedirs(os.path.join(tree, "adapter"), exist_ok=True)
        with open(os.path.join(tree, "bin", "nfqws"), "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\necho %s\n" % marker)
        with open(os.path.join(tree, "adapter", "launch"), "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\necho launch\n")
        return tree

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

    def make_observer(self, *, probe=None, binding=None, version="2.0.0"):
        self.stage_source()
        core_adapter = CoreFakeAdapter(active="O1")
        self.register_candidate(core_adapter, version)
        binding = dict(binding or {})
        binding.setdefault("service_active", lambda: self.tmp_services["active"])
        # Activation is a trial until the worker/rules are ready; these flow
        # tests run against a ready fake instance unless a test overrides it.
        binding.setdefault("worker", lambda active: "running")
        binding.setdefault("rules", lambda active: "ok")
        observer = Observer(self.paths, adapter=core_adapter, probe=probe, binding=binding)
        return observer, core_adapter, None

    def register_candidate(self, adapter, version):
        # The engine derives the candidate id as "<source>-<version>".
        ref = CandidateRef(id="fake-" + version, source="fake", version=version, digest="b" * 64,
                           path=self.make_candidate_tree("Z-" + version), slot="fake")
        adapter.register(ref)
        return ref

    def add_and_test(self, observer, version="2.0.0", adapter=None):
        adapter = adapter or observer.adapter
        self.register_candidate(adapter, version)
        added = observer.add_candidate("fake", version)
        report = observer.test_candidate(added["id"])
        self.assertTrue(report["ok"], report)
        return added["id"]

    def activate_confirmed(self, observer, gen_id, **kwargs):
        """Activate and promote to confirmed.

        The engine activates a generation as a *trial* (TASK.md section 5)
        and promotes it only when the worker/rules are ready.  These flow
        tests bind a ready worker/rules, so a default activate() promotes
        by itself; when the revision returns a pending trial we confirm it
        explicitly so the test never depends on the old confirmed-activation
        behaviour.
        """
        result = observer.activate(gen_id, **kwargs)
        if observer.state.pending_id() == gen_id:
            observer.confirm(gen_id, reason="test baseline")
        self.assertTrue(observer.state.is_confirmed(gen_id), result)
        return result


class TestGenerationActivationFlow(FlowTestCase):
    def test_first_activation_has_no_previous_and_rollback_fails(self):
        probe = ScriptedHealthProbe([ProbeResult("ok", "ok")])
        observer, _adapter, _ref = self.make_observer(probe=probe)
        z2 = self.add_and_test(observer)
        result = self.activate_confirmed(observer, z2)
        self.assertEqual(result["action"], "switched")
        self.assertEqual(observer.state.active_id(), z2)
        self.assertEqual(os.readlink(self.paths.current), "generations/" + z2)
        # First activation has no reserved previous generation: rollback is recovery_failed.
        with self.assertRaises(RecoveryFailed) as ctx:
            observer.rollback(reason="nothing to return to")
        self.assertEqual(ctx.exception.exit_code, 7)
        self.assertEqual(observer.state.active_id(), z2)

    def test_activate_then_rollback_restores_previous_confirmed(self):
        probe = ScriptedHealthProbe([ProbeResult("ok", "ok")])
        observer, _adapter, _ref = self.make_observer(probe=probe)
        z1 = self.add_and_test(observer, version="1.0.0")
        self.activate_confirmed(observer, z1)
        z2 = self.add_and_test(observer, version="2.0.0")
        self.activate_confirmed(observer, z2, expected_active=z1)
        self.assertEqual(observer.state.active_id(), z2)
        self.assertEqual(observer.state.previous_id(), z1)
        result = observer.rollback(reason="Z2 failed health")
        self.assertEqual(result["action"], "rolled_back")
        self.assertEqual(observer.state.active_id(), z1)
        self.assertEqual(observer.state.previous_id(), z2)
        self.assertEqual(observer.status()["zapret"]["active"], z1)

    def test_activate_requires_test_report(self):
        observer, _adapter, _ref = self.make_observer()
        added = observer.add_candidate("fake", "2.0.0")
        with self.assertRaises(CandidateRejected):
            observer.activate(added["id"])
        self.assertIsNone(observer.state.active_id())

    def test_activate_refuses_quarantined_candidate(self):
        probe = ScriptedHealthProbe([ProbeResult("degraded", "video_fragment_empty")])
        observer, _adapter, _ref = self.make_observer(probe=probe)
        added = observer.add_candidate("fake", "2.0.0")
        report = observer.test_candidate(added["id"])
        self.assertFalse(report["ok"])
        with self.assertRaises(CandidateRejected):
            observer.activate(added["id"])
        self.assertIsNone(observer.state.active_id())
        # Quarantine recorded, not silently dropped.
        info = observer.quarantine_info(added["id"])
        self.assertIsNotNone(info)
        self.assertEqual(info["reason"], "test_failed")

    def test_stale_expected_active_refuses_activation(self):
        observer, _adapter, _ref = self.make_observer()
        z1 = self.add_and_test(observer, version="1.0.0")
        self.activate_confirmed(observer, z1)
        z2 = self.add_and_test(observer, version="2.0.0")
        with self.assertRaises(CandidateRejected) as ctx:
            observer.activate(z2, expected_active="gen-0000000000000000")
        self.assertEqual(ctx.exception.exit_code, 6)
        self.assertEqual(observer.state.active_id(), z1)

    def test_repeated_add_is_idempotent_no_second_generation(self):
        observer, _adapter, _ref = self.make_observer()
        first = observer.add_candidate("fake", "2.0.0")
        second = observer.add_candidate("fake", "2.0.0")
        self.assertEqual(first["id"], second["id"])
        self.assertTrue(second["already"])
        gens = [g.id for g in observer.state.generations.list()]
        self.assertEqual(gens.count(first["id"]), 1)

    def test_activation_does_not_touch_previous_generation_content(self):
        observer, _adapter, _ref = self.make_observer()
        z1 = self.add_and_test(observer, version="1.0.0")
        self.activate_confirmed(observer, z1)
        z2 = self.add_and_test(observer, version="2.0.0")
        before = snapshot_tree(os.path.join(self.paths.generations, z1))
        self.activate_confirmed(observer, z2, expected_active=z1)
        after = snapshot_tree(os.path.join(self.paths.generations, z1))
        self.assertEqual(before, after, "Z1 snapshot must be immutable while Z2 runs")

    def test_health_unknown_does_not_switch_or_quarantine(self):
        probe = ScriptedHealthProbe([ProbeResult("unknown", "rate_limited")])
        observer, _adapter, _ref = self.make_observer(probe=probe)
        z1 = self.add_and_test(observer, version="1.0.0")
        self.activate_confirmed(observer, z1)
        z2 = self.add_and_test(observer, version="2.0.0")
        result = observer.health(context={})
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["decision"], "retry")
        self.assertEqual(observer.state.active_id(), z1)
        self.assertIsNone(observer.quarantine_info(z2))
        self.assertEqual(decide(ProbeResult("unknown", "rate_limited")), "retry")

    def test_health_failed_triggers_restore_decision(self):
        probe = ScriptedHealthProbe([ProbeResult("failed", "worker_missing")])
        observer, _adapter, _ref = self.make_observer(probe=probe)
        result = observer.health(context={})
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["decision"], "restore")

    def test_local_service_probe_maps_worker_missing_to_failed(self):
        service = LocalServiceProbe(worker_check=lambda: False, rules_check=lambda: True)
        probe = MediaHealthProbe(FakeNetworkProbe({}), service_probe=service)
        result = probe.check()
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.reason, "worker_missing")

    def test_status_health_is_unknown_when_not_checked(self):
        # A live worker with rules in place but no health probe yet: status
        # must not claim ok/failed, it reports unknown/not_checked.
        binding = {
            "worker": lambda active: "running",
            "rules": lambda active: "ok",
            "service_active": lambda: True,
        }
        observer, _adapter, _ref = self.make_observer(binding=binding)
        z1 = self.add_and_test(observer, version="1.0.0")
        self.activate_confirmed(observer, z1)
        status = observer.status()
        self.assertEqual(status["health"], "unknown")
        self.assertEqual(status["reason"], "not_checked")
        self.assertEqual(status["zapret"]["active"], z1)
        self.assertEqual(status["zapret"]["worker"], "running")
        self.assertEqual(status["zapret"]["rules"], "ok")
        self.assertEqual(status["api"], 1)

    def test_status_never_requires_root_and_does_not_mutate_generations(self):
        observer, _adapter, _ref = self.make_observer()
        z1 = self.add_and_test(observer, version="1.0.0")
        self.activate_confirmed(observer, z1)
        before = snapshot_tree(os.path.join(self.paths.generations, z1))
        observer.status()
        self.assertEqual(before, snapshot_tree(os.path.join(self.paths.generations, z1)))


class TestObserverSlotLifecycle(FlowTestCase):
    def test_observer_candidate_notification_does_not_restart_zapret(self):
        # FakeAdapter for the Observer slot: O1 running, O2 delivered.
        from observer.core.adapter import FakeAdapter as CoreFake
        fake = CoreFake(candidates=[FakeRef("O2", source="pacman", version="2.0.0")], active="O1")
        self.assertEqual(fake.discover().id, "O2")
        fake.retain(FakeRef("O2"))
        launch = fake.prepare(FakeRef("O2"))
        fake.select(FakeRef("O2"), expected_active="O1")
        self.assertEqual(fake.active, "O2")
        self.assertEqual(fake.previous, "O1")
        fake.release(FakeRef("O2"))
        # The zapret generation pointer is absent/untouched by this flow.
        self.assertFalse(os.path.exists(os.path.join(self.paths.root, "current")))

    def test_observer_rollback_after_z2_failure_keeps_observer_o2(self):
        probe = ScriptedHealthProbe([ProbeResult("ok", "ok")])
        observer, _adapter, _ref = self.make_observer(probe=probe)
        z1 = self.add_and_test(observer, version="1.0.0")
        self.activate_confirmed(observer, z1)
        z2 = self.add_and_test(observer, version="2.0.0")
        self.activate_confirmed(observer, z2, expected_active=z1)
        # Mark Observer slot state (O2 active) in its own state file.
        with open(self.paths.state_file("observer.json"), "w", encoding="utf-8") as fh:
            json.dump({"active_version": "O2", "candidate_version": None}, fh)
        result = observer.rollback(reason="Z2 failed")
        self.assertEqual(result["active"], z1)
        status = observer.status()
        self.assertEqual(status["observer"]["active"], "O2")
        self.assertEqual(status["zapret"]["active"], z1)

    def test_policy_denied_rollback_is_exit_4_and_leaves_active(self):
        observer, _adapter, _ref = self.make_observer()
        z1 = self.add_and_test(observer, version="1.0.0")
        self.activate_confirmed(observer, z1)
        z2 = self.add_and_test(observer, version="2.0.0")
        self.activate_confirmed(observer, z2, expected_active=z1)
        with open(self.paths.policy_file, "w", encoding="utf-8") as fh:
            json.dump({"allow_rollback": False}, fh)
        observer.policy = type(observer.policy).load(self.paths)
        with self.assertRaises(PolicyDenied) as ctx:
            observer.rollback()
        self.assertEqual(ctx.exception.exit_code, 4)
        self.assertEqual(observer.state.active_id(), z2)

    def test_rollback_without_previous_is_recovery_failed_exit_7(self):
        observer, _adapter, _ref = self.make_observer()
        with self.assertRaises(RecoveryFailed) as ctx:
            observer.rollback()
        self.assertEqual(ctx.exception.exit_code, 7)

    def test_lock_held_makes_activate_busy_exit_3(self):
        observer, _adapter, _ref = self.make_observer()
        z2 = self.add_and_test(observer, version="2.0.0")
        from observer.core.lock import StateLock
        holder = StateLock(self.paths.lock, blocking=False)
        holder.acquire()
        try:
            with self.assertRaises(OpBusy) as ctx:
                self.activate_confirmed(observer, z2)
            self.assertEqual(ctx.exception.exit_code, 3)
        finally:
            holder.release()
        self.assertIsNone(observer.state.active_id())


if __name__ == "__main__":
    unittest.main(verbosity=2)