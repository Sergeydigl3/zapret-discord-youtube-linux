"""Observer v1: generation recovery and trial lifecycle (task-1).

Covers the parts owned by core:
  * activation never touches the Observer delivery adapter (no select/restore);
  * a new generation is an unconfirmed trial until ready;
  * a failed/not-ready trial rolls back to the last confirmed generation;
  * crash of an unconfirmed trial reverts to the confirmed one on recovery;
  * ``status`` is read-only and reports pending recovery/trial;
  * lists-only snapshots stay complete and become trials;
  * pin state lives outside the immutable snapshot.

Run:  python3 -m unittest observer.tests.test_generation_recovery -v
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from observer.core.adapter import CandidateRef, FakeAdapter
from observer.core.engine import Observer
from observer.core.errors import CandidateRejected, InvalidRequest, RecoveryFailed
from observer.core.paths import Paths


def _write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data if isinstance(data, bytes) else data.encode("utf-8"))


def _tree(root):
    state = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in dirnames:
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root)
            state[rel] = ("link", os.readlink(full)) if os.path.islink(full) else ("dir", None)
        for name in filenames:
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root)
            if os.path.islink(full):
                state[rel] = ("link", os.readlink(full))
            else:
                with open(full, "rb") as fh:
                    state[rel] = ("file", fh.read())
    return state


def _force_rmtree(root):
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


class RecoveryTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="observer-recovery-")
        self.paths = Paths(
            os.path.join(self.tmp, "var-lib-zapret"),
            config_root=os.path.join(self.tmp, "etc-zapret"),
            cache_root=os.path.join(self.tmp, "cache"),
            run_root=os.path.join(self.tmp, "run"),
        )
        self.paths.ensure_base()
        self._old_env = dict(os.environ)
        os.environ["OBSERVER_NO_SERVICE"] = "1"
        os.environ["OBSERVER_LAUNCHER_STATE_ROOT"] = os.path.join(self.tmp, "launcher")
        self.ready = True
        self.services = {"active": True, "started": 0, "stopped": 0}

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._old_env)
        _force_rmtree(self.tmp)
        super().tearDown()

    def stage_source(self):
        src = os.path.join(self.paths.sources, "fake")
        _write(os.path.join(src, "bin", "nfqws"), "#!/bin/sh\necho Z1\n")
        _write(os.path.join(src, "adapter", "launch"), "#!/bin/sh\necho launch\n")
        _write(os.path.join(src, "strategy.bat"),
               "--filter-tcp=443 --hostlist=lists/base.txt\n")

    def candidate_tree(self, marker):
        tree = os.path.join(self.tmp, "cand-" + marker)
        _write(os.path.join(tree, "bin", "nfqws"), "#!/bin/sh\necho %s\n" % marker)
        _write(os.path.join(tree, "adapter", "launch"), "#!/bin/sh\necho launch\n")
        return tree

    def make_observer(self):
        self.stage_source()
        adapter = FakeAdapter(active="O1")
        for version, marker in (("1.0.0", "Z1"), ("2.0.0", "Z2"), ("3.0.0", "Z3")):
            adapter.register(CandidateRef(id="fake-" + version, source="fake", version=version,
                                          digest="b" * 64, path=self.candidate_tree(marker),
                                          slot="fake"))
        binding = {
            "worker": lambda active: "running" if self.ready else "failed",
            "rules": lambda active: "ok" if self.ready else "missing",
            "service_active": lambda: self.services["active"],
            "service_start": lambda: self._start(),
            "service_stop": lambda: self._stop(),
        }
        return Observer(self.paths, adapter=adapter, binding=binding), adapter

    def _start(self):
        self.services["started"] += 1
        self.services["active"] = True
        return True

    def _stop(self):
        self.services["stopped"] += 1
        self.services["active"] = False
        return True

    def add_tested(self, observer, version):
        added = observer.add_candidate("fake", version)
        report = observer.test_candidate(added["id"])
        self.assertTrue(report["ok"], report)
        return added["id"]

    def baseline(self, observer, version="1.0.0"):
        gen_id = self.add_tested(observer, version)
        result = observer.activate(gen_id)
        self.assertTrue(result.get("confirmed"), result)
        self.assertTrue(observer.state.is_confirmed(gen_id))
        return gen_id

    def current_json(self):
        with open(os.path.join(self.paths.state, "current.json"), "r", encoding="utf-8") as fh:
            return json.load(fh)


class TestDeliveryIsSeparatedFromGenerationSwitch(RecoveryTestCase):
    def test_activate_and_rollback_never_call_adapter_select_or_restore(self):
        observer, adapter = self.make_observer()
        z1 = self.baseline(observer)
        z2 = self.add_tested(observer, "2.0.0")
        adapter.calls.clear()
        observer.activate(z2)
        observer.rollback()
        names = [call[0] for call in adapter.calls]
        self.assertNotIn("select", names)
        self.assertNotIn("restore", names)
        self.assertNotIn("release", names)
        # The Observer slot stayed where the delivery cycle left it.
        self.assertEqual(adapter.active, "O1")
        self.assertEqual(observer.state.active_id(), z1)

    def test_activation_does_not_change_observer_slot_state(self):
        observer, adapter = self.make_observer()
        z1 = self.baseline(observer)
        z2 = self.add_tested(observer, "2.0.0")
        observer.activate(z2)
        self.assertEqual(adapter.active, "O1")
        self.assertEqual(adapter.previous, None)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "launcher")))


class TestTrialLifecycle(RecoveryTestCase):
    def test_trial_is_not_confirmed_before_ready(self):
        observer, _ = self.make_observer()
        z1 = self.baseline(observer)
        z2 = self.add_tested(observer, "2.0.0")
        result = observer.activate(z2, defer_restart=True, confirm=False)
        self.assertEqual(result["action"], "switched")
        self.assertFalse(result["confirmed"])
        self.assertTrue(result["trial"])
        current = self.current_json()
        self.assertEqual(current["id"], z2)
        self.assertFalse(current["confirmed"])
        self.assertTrue(current["trial"])
        self.assertEqual(current["previous_confirmed"], z1)
        self.assertIsNone(current["confirmed_at"])
        self.assertEqual(observer.state.pending_id(), z2)
        self.assertEqual(observer.state.confirmed_id(), z1)
        self.assertEqual(observer.state.previous_id(), z1)

    def test_confirm_ready_promotes_and_records_confirmed_at(self):
        observer, _ = self.make_observer()
        z1 = self.baseline(observer)
        z2 = self.add_tested(observer, "2.0.0")
        observer.activate(z2, defer_restart=True, confirm=False)
        ready = observer.confirm_ready(z2, timeout=0.2)
        self.assertTrue(ready["confirmed"])
        self.assertFalse(ready["trial"])
        self.assertEqual(observer.state.active_id(), z2)
        self.assertTrue(observer.state.is_confirmed(z2))
        self.assertIsNone(observer.state.pending_id())
        self.assertEqual(observer.state.previous_id(), z1)
        current = self.current_json()
        self.assertTrue(current["confirmed"])
        self.assertFalse(current["trial"])
        self.assertTrue(current["confirmed_at"])

    def test_not_ready_trial_rolls_back_to_confirmed_and_quarantines(self):
        observer, _ = self.make_observer()
        z1 = self.baseline(observer)
        z2 = self.add_tested(observer, "2.0.0")
        observer.activate(z2, defer_restart=True, confirm=False)
        self.ready = False
        with self.assertRaises(CandidateRejected) as ctx:
            observer.confirm_ready(z2, timeout=0.15)
        self.assertEqual(ctx.exception.exit_code, 6)
        self.assertEqual(ctx.exception.reason, "not_ready")
        self.assertEqual(observer.state.active_id(), z1)
        self.assertTrue(observer.state.is_confirmed(z1))
        self.assertIsNone(observer.state.pending_id())
        self.assertEqual(observer.state.previous_id(), z2)
        self.assertEqual(os.readlink(self.paths.current), "generations/" + z1)
        info = observer.quarantine_info(z2)
        self.assertIsNotNone(info)
        self.assertEqual(info["reason"], "not_ready")
        self.assertEqual(observer.state.generations.get(z2).verify(), [])
        events = [r["event"] for r in observer.state.journal.read()]
        self.assertIn("generation.not_ready", events)
        self.assertTrue(any(e in events for e in ("trial.aborted", "generation.rollback_failed")))

    def test_activate_default_rolls_back_when_not_ready(self):
        observer, _ = self.make_observer()
        z1 = self.baseline(observer)
        z2 = self.add_tested(observer, "2.0.0")
        self.ready = False
        with self.assertRaises(CandidateRejected) as ctx:
            observer.activate(z2, ready_wait=0.1)
        self.assertEqual(ctx.exception.exit_code, 6)
        self.assertEqual(observer.state.active_id(), z1)
        self.assertTrue(observer.state.is_confirmed(z1))
        self.assertIsNotNone(observer.quarantine_info(z2))
        # A quarantined candidate cannot be activated again.
        self.ready = True
        with self.assertRaises(CandidateRejected):
            observer.activate(z2)

    def test_abort_trial_returns_to_confirmed(self):
        observer, _ = self.make_observer()
        z1 = self.baseline(observer)
        z2 = self.add_tested(observer, "2.0.0")
        observer.activate(z2, defer_restart=True, confirm=False)
        result = observer.abort_trial(z2, reason="operator aborted")
        self.assertEqual(result["action"], "rolled_back")
        self.assertEqual(result["active"], z1)
        self.assertEqual(result["trial"], z2)
        self.assertEqual(observer.state.active_id(), z1)
        self.assertTrue(observer.state.is_confirmed(z1))
        self.assertIsNone(observer.state.pending_id())
        self.assertEqual(observer.state.previous_id(), z2)

    def test_abort_trial_without_trial_is_exit_2(self):
        observer, _ = self.make_observer()
        self.baseline(observer)
        with self.assertRaises(InvalidRequest) as ctx:
            observer.abort_trial()
        self.assertEqual(ctx.exception.exit_code, 2)

    def test_rollback_of_unconfirmed_trial_returns_confirmed(self):
        observer, _ = self.make_observer()
        z1 = self.baseline(observer)
        z2 = self.add_tested(observer, "2.0.0")
        observer.activate(z2, defer_restart=True, confirm=False)
        result = observer.rollback(reason="manual")
        self.assertEqual(result["active"], z1)
        self.assertEqual(observer.state.active_id(), z1)
        self.assertTrue(observer.state.is_confirmed(z1))
        self.assertIsNone(observer.state.pending_id())

    def test_second_trial_supersedes_first_trial(self):
        observer, _ = self.make_observer()
        z1 = self.baseline(observer)
        z2 = self.add_tested(observer, "2.0.0")
        z3 = self.add_tested(observer, "3.0.0")
        observer.activate(z2, defer_restart=True, confirm=False)
        observer.activate(z3, defer_restart=True, confirm=False)
        self.assertEqual(observer.state.active_id(), z3)
        self.assertEqual(observer.state.pending_id(), z3)
        self.assertEqual(observer.state.confirmed_id(), z1)
        self.assertEqual(observer.state.previous_id(), z1)
        self.assertEqual(self.current_json()["previous_confirmed"], z1)


class TestCrashRecoveryOfTrial(RecoveryTestCase):
    def test_crash_with_unconfirmed_trial_reverts_to_confirmed(self):
        observer, _ = self.make_observer()
        z1 = self.baseline(observer)
        z2 = self.add_tested(observer, "2.0.0")
        observer.activate(z2, defer_restart=True, confirm=False)
        report = observer.state.recover()
        self.assertTrue(report["recovered"])
        self.assertEqual(report["action"], "reverted_trial")
        self.assertEqual(report["generation"], z1)
        self.assertEqual(observer.state.active_id(), z1)
        self.assertTrue(observer.state.is_confirmed(z1))
        self.assertIsNone(observer.state.pending_id())
        self.assertEqual(os.readlink(self.paths.current), "generations/" + z1)
        self.assertEqual(observer.state.generations.get(z2).verify(), [])
        self.assertIn("trial.reverted", [r["event"] for r in observer.state.journal.read()])

    def test_leftover_switch_marker_for_trial_reverts_to_confirmed(self):
        observer, _ = self.make_observer()
        z1 = self.baseline(observer)
        z2 = self.add_tested(observer, "2.0.0")
        observer.state.switch_current(z2, expected_active=z1, reason="activate",
                                      confirmed=False, trial=True, previous_confirmed=z1)
        with open(self.paths.transaction, "w", encoding="utf-8") as fh:
            json.dump({"kind": "switch", "new": z2, "old": z1, "previous": z1,
                       "trial": True, "reason": "activate"}, fh)
        report = observer.state.recover()
        self.assertTrue(report["recovered"])
        self.assertEqual(report["action"], "reverted_trial")
        self.assertEqual(observer.state.active_id(), z1)
        self.assertTrue(observer.state.is_confirmed(z1))
        self.assertFalse(os.path.exists(self.paths.transaction))

    def test_crash_before_pointer_moved_keeps_confirmed(self):
        observer, _ = self.make_observer()
        z1 = self.baseline(observer)
        z2 = self.add_tested(observer, "2.0.0")
        with open(self.paths.transaction, "w", encoding="utf-8") as fh:
            json.dump({"kind": "switch", "new": z2, "old": z1, "previous": z1,
                       "trial": True, "reason": "activate"}, fh)
        report = observer.state.recover()
        self.assertTrue(report["recovered"])
        self.assertIn(report["action"], ("restored_old", "reverted_trial"))
        self.assertEqual(observer.state.active_id(), z1)
        self.assertTrue(observer.state.is_confirmed(z1))
        self.assertFalse(os.path.exists(self.paths.transaction))

    def test_mutating_command_does_not_revert_live_trial(self):
        observer, _ = self.make_observer()
        z1 = self.baseline(observer)
        z2 = self.add_tested(observer, "2.0.0")
        observer.activate(z2, defer_restart=True, confirm=False)
        # A second operation must see the live trial, not revert it first.
        result = observer.confirm_ready(z2, timeout=0.2)
        self.assertTrue(result["confirmed"])
        self.assertEqual(observer.state.active_id(), z2)
        self.assertTrue(observer.state.is_confirmed(z2))

    def test_first_ever_trial_without_confirmed_previous_is_dropped(self):
        observer, _ = self.make_observer()
        z2 = self.add_tested(observer, "2.0.0")
        observer.activate(z2, defer_restart=True, confirm=False)
        report = observer.state.recover()
        self.assertTrue(report["recovered"])
        self.assertIn(report["action"], ("dropped_trial", "reverted_trial"))
        self.assertIsNone(observer.state.active_id())
        self.assertIsNone(observer.state.pending_id())
        self.assertFalse(os.path.exists(self.paths.current))

    def test_recover_fails_when_confirmed_previous_is_damaged(self):
        observer, _ = self.make_observer()
        z1 = self.baseline(observer)
        z2 = self.add_tested(observer, "2.0.0")
        observer.activate(z2, defer_restart=True, confirm=False)
        target = os.path.join(observer.state.generations.get(z1).path, "bin", "nfqws")
        os.chmod(target, 0o644)
        with open(target, "a", encoding="utf-8") as fh:
            fh.write("corrupt\n")
        with self.assertRaises(RecoveryFailed) as ctx:
            observer.state.recover()
        self.assertEqual(ctx.exception.exit_code, 7)
        self.assertEqual(observer.state.active_id(), z2)
        self.assertEqual(observer.state.pending_id(), z2)


class TestStatusIsReadOnly(RecoveryTestCase):
    def test_status_does_not_change_existing_store_files(self):
        observer, _ = self.make_observer()
        z1 = self.baseline(observer)
        before = _tree(self.paths.root)
        status = observer.status()
        self.assertEqual(status["zapret"]["active"], z1)
        self.assertEqual(status["zapret"]["confirmed"], z1)
        self.assertEqual(_tree(self.paths.root), before)

    def test_status_reports_trial_without_reverting_it(self):
        observer, _ = self.make_observer()
        z1 = self.baseline(observer)
        z2 = self.add_tested(observer, "2.0.0")
        observer.activate(z2, defer_restart=True, confirm=False)
        before = _tree(self.paths.root)
        status = observer.status()
        self.assertEqual(status["trial"]["active"], z2)
        self.assertTrue(status["trial"]["pending"])
        self.assertEqual(status["zapret"]["confirmed"], z1)
        self.assertTrue(status.get("recovery_needed"))
        self.assertEqual(status["recovery"]["action"], "reverted_trial")
        self.assertEqual(_tree(self.paths.root), before)
        self.assertEqual(observer.state.pending_id(), z2)

    def test_status_reports_pending_transaction_without_clearing_it(self):
        observer, _ = self.make_observer()
        z1 = self.baseline(observer)
        with open(self.paths.transaction, "w", encoding="utf-8") as fh:
            json.dump({"kind": "switch", "new": z1, "old": z1}, fh)
        before = _tree(self.paths.root)
        status = observer.status()
        self.assertTrue(status.get("interrupted"))
        self.assertTrue(os.path.exists(self.paths.transaction))
        self.assertEqual(_tree(self.paths.root), before)


class TestListsOnlyAndPin(RecoveryTestCase):
    def test_lists_only_snapshot_is_complete_and_becomes_trial(self):
        observer, _ = self.make_observer()
        gen_id = self.baseline(observer)
        effective = os.path.join(self.paths.user_lists, "effective.txt")
        _write(effective, "# my comment\nyoutube.com\n")
        result = observer.update(lists_only=True)
        self.assertEqual(result["action"], "switched")
        new_id = result["active"]
        self.assertTrue(result["trial"])
        self.assertFalse(result["confirmed"])
        new_gen = observer.state.generations.get(new_id)
        self.assertEqual(new_gen.missing_parts(), [])
        self.assertEqual(new_gen.verify(), [])
        self.assertIn("bin/nfqws", [f["path"] for f in new_gen.manifest()["files"]])
        self.assertIn("strategies/strategy.bat", [f["path"] for f in new_gen.manifest()["files"]])
        self.assertEqual(observer.state.pending_id(), new_id)
        self.assertEqual(observer.state.confirmed_id(), gen_id)
        # The base snapshot is untouched and still verified.
        self.assertEqual(observer.state.generations.get(gen_id).verify(), [])
        # Confirming the trial promotes it; the base stays reserved.
        observer.confirm_ready(new_id, timeout=0.1)
        self.assertTrue(observer.state.is_confirmed(new_id))
        self.assertEqual(observer.state.previous_id(), gen_id)
        # A further lists-only run has nothing left to merge.
        self.assertEqual(observer.update(lists_only=True)["action"], "none")

    def test_incomplete_base_generation_is_refused_for_lists_only(self):
        observer, _ = self.make_observer()
        gen_id = self.baseline(observer)
        gen = observer.state.generations.get(gen_id)
        # Simulate a legacy partial snapshot that only contains lists/.
        # Generation files are read-only; make them writable before removal.
        for dirpath, dirnames, filenames in os.walk(gen.path):
            os.chmod(dirpath, os.stat(dirpath).st_mode | 0o200)
            for name in filenames:
                full = os.path.join(dirpath, name)
                if not os.path.islink(full):
                    os.chmod(full, os.stat(full).st_mode | 0o200)
        for name in ("bin", "adapter", "strategies", "config", "meta"):
            shutil.rmtree(os.path.join(gen.path, name))
        self.assertTrue(gen.missing_parts())
        _write(os.path.join(self.paths.user_lists, "effective.txt"), "youtube.com\n")
        with self.assertRaises(CandidateRejected) as ctx:
            observer.update(lists_only=True)
        self.assertEqual(ctx.exception.reason, "incomplete_generation")
        self.assertEqual(observer.state.active_id(), gen_id)

    def test_pin_state_lives_outside_snapshot(self):
        observer, _ = self.make_observer()
        gen_id = self.baseline(observer)
        gen = observer.state.generations.get(gen_id)
        before = _tree(gen.path)
        mtime = os.stat(os.path.join(gen.path, "manifest.json")).st_mtime_ns
        result = observer.pin(gen_id)
        self.assertTrue(result["pinned"])
        self.assertEqual(_tree(gen.path), before, "pin must not modify the immutable snapshot")
        self.assertEqual(os.stat(os.path.join(gen.path, "manifest.json")).st_mtime_ns, mtime)
        self.assertEqual(gen.verify(), [])
        self.assertTrue(gen.is_readonly())
        self.assertTrue(observer.status()["pin"]["pinned"])
        self.assertEqual(observer.status()["pin"]["generation"], gen_id)
        self.assertTrue(os.path.exists(os.path.join(self.paths.state, "pins", gen_id + ".json")))
        observer.unpin()
        self.assertFalse(observer.status()["pin"]["pinned"])
        self.assertEqual(_tree(gen.path), before)


if __name__ == "__main__":
    unittest.main(verbosity=2)
