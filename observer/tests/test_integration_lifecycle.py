"""Observer v1 integration: lifecycle, atomic switch, rollback, crash recovery, lock.

Exercises the real Observer state store under an isolated temporary root and
never touches /var/lib/zapret or /etc/zapret.  Expected Observer API (TASK.md
section 4, observer/core):

    paths.Paths(root, config_root=, cache_root=, run_root=)
    lock.Journal(path), lock.StateLock(path, blocking=, timeout=)
    tx.Transaction(path)
    generations.GenerationStore(paths, journal)
        .publish(gen_id, staging_dir, manifest_extra) -> Generation
        .build(gen_id, populate) -> Generation
        .get(gen_id) -> Generation, .list(), .remove(gen_id, protected=())
    state.StateStore(paths)
        .lock(), .switch_current(new, expected_active=, reason=, previous_id=, mode=)
        .rollback(reason=), .recover(), .snapshot(), .history(), .active_id(),
        .previous_id(), .record_confirmation(gen_id)

Each test is self-contained and cleans up its temporary directory in tearDown.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import unittest

from observer.tests._harness import ObserverTestCase, read_text, snapshot_tree

from observer.core.errors import (
    CandidateRejected,
    IntegrityError,
    InvalidRequest,
    NotFound,
    OpBusy,
    RecoveryFailed,
)
from observer.core.generations import GenerationStore, make_gen_id
from observer.core.hashing import manifest_digest, validate_manifest_hashes
from observer.core.lock import Journal, StateLock
from observer.core.paths import Paths
from observer.core.state import StateStore
from observer.core.tx import Transaction
from observer.core.util import sha256_file, utcnow


GEN1 = "gen-1111111111111111"
GEN2 = "gen-2222222222222222"
GEN3 = "gen-3333333333333333"


def _stage_generation(base, gen_id, *, version="v1", marker="Z1", extra=None):
    """Populate a staging directory with a tiny valid generation tree."""
    staging = os.path.join(base, "var-lib-zapret", "staging", "staging-" + gen_id)
    if os.path.exists(staging):
        shutil.rmtree(staging)
    os.makedirs(os.path.join(staging, "bin"))
    os.makedirs(os.path.join(staging, "strategies"))
    os.makedirs(os.path.join(staging, "lists"))
    os.makedirs(os.path.join(staging, "meta"))
    with open(os.path.join(staging, "bin", "nfqws"), "w", encoding="utf-8") as fh:
        fh.write("#!/bin/sh\necho %s\n" % marker)
    with open(os.path.join(staging, "strategies", "default.bat"), "w", encoding="utf-8") as fh:
        fh.write("--filter-tcp=443 --hostlist=lists/base.txt\n")
    with open(os.path.join(staging, "lists", "base.txt"), "w", encoding="utf-8") as fh:
        fh.write("youtube.com\n")
    manifest_extra = {
        "version": version,
        "source": "fake",
        "engine": {"version": version},
        "compatibility": {"strategy_format": "1", "list_format": "1", "config_format": "1"},
    }
    if extra:
        manifest_extra.update(extra)
    return staging, manifest_extra


class LifecycleMixin:
    def make_store(self):
        return StateStore(self.paths)

    def publish(self, gen_id, version="v1", marker="Z1", extra=None):
        staging, manifest_extra = _stage_generation(self.tmp, gen_id, version=version, marker=marker, extra=extra)
        store = GenerationStore(self.paths, Journal(self.paths.journal))
        gen = store.publish(gen_id, staging, manifest_extra)
        return gen


class TestGenerationLifecycle(LifecycleMixin, ObserverTestCase):
    def test_publish_creates_immutable_generation_with_valid_manifest(self):
        gen = self.publish(GEN1, version="1.0.0", marker="Z1")
        self.assertTrue(os.path.isdir(gen.path))
        self.assertEqual(gen.id, GEN1)
        self.assertTrue(gen.exists())
        manifest = gen.manifest()
        self.assertEqual(manifest["id"], GEN1)
        self.assertEqual(manifest["version"], "1.0.0")
        self.assertEqual(manifest["source"], "fake")
        self.assertEqual(manifest["digest"], manifest_digest(manifest))
        self.assertEqual(validate_manifest_hashes(manifest), [])
        self.assertEqual(gen.verify(), [])
        self.assertTrue(gen.is_readonly(), "published generation must be read-only")
        self.assertIn("bin/nfqws", [f["path"] for f in manifest["files"]])
        self.assertEqual(gen.file_sha256("bin/nfqws"), sha256_file(os.path.join(gen.path, "bin", "nfqws")))

    def test_staging_directory_is_consumed_and_never_left_behind(self):
        staging, extra = _stage_generation(self.tmp, GEN1, version="1.0.0")
        store = GenerationStore(self.paths, Journal(self.paths.journal))
        gen = store.publish(GEN1, staging, extra)
        self.assertFalse(os.path.exists(staging), "staging dir must be renamed into generations/")
        self.assertEqual(os.path.realpath(gen.path), os.path.realpath(os.path.join(self.paths.generations, GEN1)))
        self.assertEqual(os.listdir(self.paths.staging), [])

    def test_duplicate_generation_id_is_rejected(self):
        self.publish(GEN1, version="1.0.0")
        staging, extra = _stage_generation(self.tmp, GEN1, version="1.0.0")
        store = GenerationStore(self.paths, Journal(self.paths.journal))
        with self.assertRaises(CandidateRejected):
            store.publish(GEN1, staging, extra)
        # The existing generation must be untouched.
        self.assertEqual(store.get(GEN1).verify(), [])

    def test_tampered_generation_fails_integrity_verification(self):
        gen = self.publish(GEN1, version="1.0.0")
        target = os.path.join(gen.path, "bin", "nfqws")
        os.chmod(target, 0o644)
        with open(target, "a", encoding="utf-8") as fh:
            fh.write("tampered\n")
        problems = gen.verify()
        self.assertTrue(any("hash mismatch" in p or "content changed" in p for p in problems), problems)
        with self.assertRaises(IntegrityError):
            gen.require_valid()

    def test_invalid_generation_id_is_rejected(self):
        store = GenerationStore(self.paths, Journal(self.paths.journal))
        for bad in ("", "../evil", "a/b", "..", "gen-xyz", "x" * 100):
            with self.assertRaises(InvalidRequest):
                store.get(bad)

    def test_make_gen_id_is_deterministic_and_content_addressed(self):
        parts = {"source": "fake", "version": "1.0.0", "digest": "abc"}
        a = make_gen_id(parts)
        b = make_gen_id(dict(reversed(list(parts.items()))))
        self.assertEqual(a, b)
        self.assertRegex(a, r"^gen-[0-9a-f]{16}$")
        self.assertNotEqual(a, make_gen_id({"source": "fake", "version": "1.0.1", "digest": "abc"}))

    def test_remove_refuses_protected_generation(self):
        self.publish(GEN1, version="1.0.0")
        self.publish(GEN2, version="1.1.0")
        store = GenerationStore(self.paths, Journal(self.paths.journal))
        with self.assertRaises(CandidateRejected):
            store.remove(GEN1, protected=(GEN1,))
        self.assertTrue(store.exists(GEN1))
        store.remove(GEN2, protected=(GEN1,))
        self.assertFalse(store.exists(GEN2))
        self.assertTrue(store.exists(GEN1))


class TestAtomicSwitch(LifecycleMixin, ObserverTestCase):
    def setUp(self):
        super().setUp()
        self.store = self.make_store()
        self.publish(GEN1, version="1.0.0", marker="Z1")
        self.publish(GEN2, version="2.0.0", marker="Z2")
        self.publish(GEN3, version="3.0.0", marker="Z3")
        self.store.switch_current(GEN1, reason="initial")
        self.assertEqual(self.store.active_id(), GEN1)
        self.assertEqual(os.readlink(self.paths.current), "generations/" + GEN1)

    def test_switch_moves_current_and_keeps_previous(self):
        self.store.switch_current(GEN2, expected_active=GEN1, reason="upgrade")
        self.assertEqual(self.store.active_id(), GEN2)
        self.assertEqual(self.store.previous_id(), GEN1)
        self.assertEqual(os.readlink(self.paths.current), "generations/" + GEN2)
        self.assertEqual(os.readlink(self.paths.previous), "generations/" + GEN1)
        snap = self.store.snapshot()
        self.assertEqual(snap["current"], GEN2)
        self.assertEqual(snap["confirmed"], GEN2)
        self.assertEqual(snap["previous"], GEN1)
        # Intent recorded before the switch, commit recorded after it.
        events = [r["event"] for r in self.store.journal.read()]
        self.assertIn("transaction.begin", events)
        self.assertIn("transaction.commit", events)
        begin = next(r for r in self.store.journal.read() if r["event"] == "transaction.begin" and r.get("new") == GEN2)
        self.assertEqual(begin["old"], GEN1)
        self.assertEqual(begin["reason"], "upgrade")
        self.assertFalse(self.store.tx.exists(), "transaction marker must be cleared after commit")
        self.assertIn({"action": "switch", "old": GEN1, "new": GEN2, "reason": "upgrade"},
                      [{k: h[k] for k in ("action", "old", "new", "reason")} for h in self.store.history()])

    def test_switch_is_atomic_and_never_leaves_a_dangling_current(self):
        # A concurrent reader must always observe either the old or the new target.
        seen = []
        for i in range(30):
            target = GEN2 if i % 2 == 0 else GEN1
            self.store.switch_current(target, expected_active=self.store.active_id())
            link = os.readlink(self.paths.current)
            self.assertIn(link, ("generations/" + GEN1, "generations/" + GEN2))
            self.assertTrue(os.path.isdir(os.path.join(self.paths.root, link)))
            seen.append(link)
        self.assertIn("generations/" + GEN1, seen)
        self.assertIn("generations/" + GEN2, seen)
        leftovers = [n for n in os.listdir(self.paths.root) if ".tmp-" in n]
        self.assertEqual(leftovers, [], "temporary symlinks must not be left behind")

    def test_stale_expected_active_refuses_switch(self):
        self.store.switch_current(GEN2, expected_active=GEN1, reason="upgrade")
        # A second actor that validated against GEN1 must not win.
        with self.assertRaises(OpBusy) as ctx:
            self.store.switch_current(GEN3, expected_active=GEN1, reason="stale")
        self.assertEqual(ctx.exception.exit_code, 3)
        self.assertEqual(self.store.active_id(), GEN2)
        self.assertEqual(self.store.previous_id(), GEN1)
        self.assertFalse(self.store.tx.exists())

    def test_switch_to_missing_or_damaged_generation_is_refused(self):
        with self.assertRaises(NotFound):
            self.store.switch_current("gen-ffffffffffffffff", expected_active=GEN1)
        self.assertEqual(self.store.active_id(), GEN1)
        self.assertFalse(self.store.tx.exists())
        gen2 = self.store.generations.get(GEN2)
        target = os.path.join(gen2.path, "bin", "nfqws")
        os.chmod(target, 0o644)
        with open(target, "a", encoding="utf-8") as fh:
            fh.write("x\n")
        with self.assertRaises(IntegrityError):
            self.store.switch_current(GEN2, expected_active=GEN1)
        self.assertEqual(self.store.active_id(), GEN1)
        self.assertFalse(self.store.tx.exists())

    def test_repeated_switch_to_active_is_a_noop(self):
        before = snapshot_tree(self.paths.generations)
        self.store.switch_current(GEN1, expected_active=GEN1)
        self.assertEqual(self.store.active_id(), GEN1)
        self.assertEqual(self.store.previous_id(), None)
        self.assertEqual(before, snapshot_tree(self.paths.generations))
        self.assertEqual(self.store.tx.exists(), False)

    def test_confirmation_records_reason_and_is_durable(self):
        self.store.switch_current(GEN2, expected_active=GEN1)
        self.store.record_confirmation(GEN2, reason="observation window passed")
        data = json.loads(read_text(self.store.current_file))
        self.assertTrue(data["confirmed"])
        self.assertEqual(data["reason"], "observation window passed")
        self.assertEqual(self.store.active_id(), GEN2)
        self.assertEqual(self.store.previous_id(), GEN1)
        with self.assertRaises(InvalidRequest):
            self.store.record_confirmation(GEN1)


class TestRollback(LifecycleMixin, ObserverTestCase):
    def setUp(self):
        super().setUp()
        self.store = self.make_store()
        self.publish(GEN1, version="1.0.0", marker="Z1")
        self.publish(GEN2, version="2.0.0", marker="Z2")
        self.store.switch_current(GEN1, reason="initial")
        self.store.switch_current(GEN2, expected_active=GEN1, reason="upgrade")
        self.assertEqual(self.store.active_id(), GEN2)
        self.assertEqual(self.store.previous_id(), GEN1)

    def test_rollback_returns_previous_and_keeps_it_reserved(self):
        gen = self.store.rollback(reason="Z2 failed health")
        self.assertEqual(gen.id, GEN1)
        self.assertEqual(self.store.active_id(), GEN1)
        self.assertEqual(self.store.previous_id(), GEN2)
        self.assertEqual(os.readlink(self.paths.current), "generations/" + GEN1)
        self.assertEqual(os.readlink(self.paths.previous), "generations/" + GEN2)
        self.assertFalse(self.store.tx.exists())
        events = [r["event"] for r in self.store.journal.read()]
        self.assertIn("transaction.commit", events)
        kinds = [(h["action"], h["old"], h["new"]) for h in self.store.history()]
        self.assertIn(("rollback", GEN2, GEN1), kinds)
        # Both generations remain intact; nothing is deleted by rollback.
        self.assertEqual(self.store.generations.get(GEN1).verify(), [])
        self.assertEqual(self.store.generations.get(GEN2).verify(), [])

    def test_second_rollback_returns_to_demoted_generation(self):
        self.store.rollback()
        self.store.rollback()
        self.assertEqual(self.store.active_id(), GEN2)
        self.assertEqual(self.store.previous_id(), GEN1)

    def test_rollback_without_previous_fails_with_recovery_failed(self):
        fresh = StateStore(self.paths)
        fresh._remove_pointers(remove_current=True)
        with self.assertRaises(RecoveryFailed) as ctx:
            fresh.rollback()
        self.assertEqual(ctx.exception.exit_code, 7)

    def test_rollback_refuses_damaged_previous_generation(self):
        gen1 = self.store.generations.get(GEN1)
        target = os.path.join(gen1.path, "bin", "nfqws")
        os.chmod(target, 0o644)
        with open(target, "a", encoding="utf-8") as fh:
            fh.write("corrupt\n")
        with self.assertRaises(RecoveryFailed) as ctx:
            self.store.rollback(reason="rollback after damage")
        self.assertEqual(ctx.exception.exit_code, 7)
        self.assertEqual(self.store.active_id(), GEN2)
        self.assertEqual(self.store.previous_id(), GEN1)

    def test_rollback_does_not_touch_observer_or_os_state(self):
        # Rollback moves only zapret pointers.  The Observer slot marker and an
        # unrelated file outside the state root must remain byte-identical.
        observer_marker = os.path.join(self.tmp, "observer-slot-O2")
        with open(observer_marker, "w", encoding="utf-8") as fh:
            fh.write("O2")
        before = snapshot_tree(os.path.join(self.paths.root, "generations"))
        self.store.rollback()
        self.assertEqual(before, snapshot_tree(os.path.join(self.paths.root, "generations")))
        self.assertEqual(read_text(observer_marker), "O2")


class TestInterruptedTransaction(LifecycleMixin, ObserverTestCase):
    def setUp(self):
        super().setUp()
        self.store = self.make_store()
        self.publish(GEN1, version="1.0.0", marker="Z1")
        self.publish(GEN2, version="2.0.0", marker="Z2")
        self.store.switch_current(GEN1, reason="initial")

    def test_crash_after_intent_before_switch_restores_old(self):
        # Simulate power loss after the intent marker was written, before current moved.
        self.store.tx.write(kind="switch", new=GEN2, old=GEN1, previous=GEN1, reason="upgrade",
                            started_at=utcnow())
        report = self.store.recover()
        self.assertTrue(report["recovered"])
        self.assertEqual(self.store.active_id(), GEN1)
        self.assertEqual(self.store.previous_id(), None)
        self.assertEqual(os.readlink(self.paths.current), "generations/" + GEN1)
        self.assertFalse(self.store.tx.exists())
        self.assertTrue(self.store.journal.last("transaction.recovered"))

    def test_crash_after_switch_before_commit_completes_switch(self):
        # current already points at the intact new generation; only the marker remains.
        self.store._write_pointers(GEN2, GEN1, confirmed=True)
        self.store.tx.write(kind="switch", new=GEN2, old=GEN1, previous=GEN1, reason="upgrade",
                            started_at=utcnow())
        report = self.store.recover()
        self.assertTrue(report["recovered"])
        self.assertEqual(report["action"], "completed_switch")
        self.assertEqual(self.store.active_id(), GEN2)
        self.assertEqual(self.store.previous_id(), GEN1)
        self.assertFalse(self.store.tx.exists())

    def test_crash_with_damaged_new_generation_falls_back_to_old(self):
        gen2 = self.store.generations.get(GEN2)
        target = os.path.join(gen2.path, "bin", "nfqws")
        os.chmod(target, 0o644)
        with open(target, "a", encoding="utf-8") as fh:
            fh.write("broken\n")
        self.store._write_pointers(GEN2, GEN1, confirmed=True)
        self.store.tx.write(kind="switch", new=GEN2, old=GEN1, previous=GEN1, started_at=utcnow())
        report = self.store.recover()
        self.assertTrue(report["recovered"])
        self.assertEqual(report["action"], "restored_old")
        self.assertEqual(self.store.active_id(), GEN1)
        self.assertFalse(self.store.tx.exists())

    def test_crash_mid_rollback_prefers_confirmed_old_generation(self):
        self.store.switch_current(GEN2, expected_active=GEN1, reason="upgrade")
        # Rollback intent written, current still points at GEN2.
        self.store.tx.write(kind="rollback", new=GEN1, old=GEN2, previous=GEN2, reason="rollback",
                            started_at=utcnow())
        report = self.store.recover()
        self.assertTrue(report["recovered"])
        self.assertEqual(report["action"], "aborted_rollback")
        self.assertEqual(self.store.active_id(), GEN2)
        self.assertEqual(self.store.previous_id(), GEN1)
        self.assertFalse(self.store.tx.exists())

    def test_crash_mid_rollback_after_link_completes_rollback(self):
        self.store.switch_current(GEN2, expected_active=GEN1, reason="upgrade")
        self.store._write_pointers(GEN1, GEN2, confirmed=True)
        self.store.tx.write(kind="rollback", new=GEN1, old=GEN2, previous=GEN2, started_at=utcnow())
        report = self.store.recover()
        self.assertTrue(report["recovered"])
        self.assertEqual(self.store.active_id(), GEN1)
        self.assertEqual(self.store.previous_id(), GEN2)
        self.assertFalse(self.store.tx.exists())

    def test_corrupt_transaction_marker_is_reported_not_crashed(self):
        with open(self.paths.transaction, "w", encoding="utf-8") as fh:
            fh.write("{not json")
        report = self.store.recover()
        self.assertTrue(report["recovered"])
        self.assertEqual(report["action"], "corrupt_marker")
        # Active generation is unchanged and readable.
        self.assertEqual(self.store.active_id(), GEN1)

    def test_recover_without_marker_is_a_noop(self):
        report = self.store.recover()
        self.assertFalse(report["recovered"])
        self.assertIsNone(report["action"])
        self.assertEqual(self.store.active_id(), GEN1)
        self.assertFalse(self.store.tx.exists())

    def test_recover_refuses_when_neither_generation_is_usable(self):
        gen1 = self.store.generations.get(GEN1)
        target = os.path.join(gen1.path, "bin", "nfqws")
        os.chmod(target, 0o644)
        with open(target, "a", encoding="utf-8") as fh:
            fh.write("broken\n")
        self.store.tx.write(kind="switch", new="gen-ffffffffffffffff", old=GEN1, started_at=utcnow())
        with self.assertRaises(RecoveryFailed) as ctx:
            self.store.recover()
        self.assertEqual(ctx.exception.exit_code, 7)
        self.assertTrue(self.store.journal.last("transaction.recovery_failed"))

    def test_journal_ignores_torn_tail_line_after_power_loss(self):
        self.store.journal.append("marker", value=1)
        with open(self.paths.journal, "a", encoding="utf-8") as fh:
            fh.write('{"event":"torn", "val')
        records = self.store.journal.read()
        self.assertTrue(any(r.get("event") == "marker" for r in records))
        self.assertTrue(all(isinstance(r, dict) for r in records))


class TestLock(LifecycleMixin, ObserverTestCase):
    def test_second_writer_is_refused_with_exit_code_3(self):
        first = StateLock(self.paths.lock, blocking=False)
        first.acquire()
        try:
            second = StateLock(self.paths.lock, blocking=False)
            with self.assertRaises(OpBusy) as ctx:
                second.acquire()
            self.assertEqual(ctx.exception.exit_code, 3)
            self.assertFalse(second.held)
        finally:
            first.release()
        # After release the lock is acquirable again.
        third = StateLock(self.paths.lock, blocking=False)
        third.acquire()
        self.assertTrue(third.held)
        third.release()
        self.assertFalse(third.held)

    def test_lock_file_records_pid_and_is_released_on_context_exit(self):
        with StateLock(self.paths.lock, blocking=False) as held:
            self.assertTrue(held.held)
            self.assertTrue(os.path.exists(self.paths.lock))
            text = read_text(self.paths.lock, encoding="ascii")
            self.assertTrue(text.startswith(str(os.getpid())))
        self.assertFalse(held.held)
        # A fresh non-blocking acquire succeeds after the context manager exits.
        with StateLock(self.paths.lock, blocking=False) as again:
            self.assertTrue(again.held)

    def test_state_store_mutation_is_refused_while_lock_is_held(self):
        self.publish(GEN1, version="1.0.0")
        self.publish(GEN2, version="2.0.0")
        store = self.make_store()
        store.switch_current(GEN1, reason="initial")
        holder = StateLock(self.paths.lock, blocking=False)
        holder.acquire()
        try:
            with self.assertRaises(OpBusy):
                store.switch_current(GEN2, expected_active=GEN1)
            with self.assertRaises(OpBusy):
                store.rollback()
            self.assertEqual(store.active_id(), GEN1)
            self.assertFalse(store.tx.exists())
        finally:
            holder.release()
        store.switch_current(GEN2, expected_active=GEN1)
        self.assertEqual(store.active_id(), GEN2)

    def test_blocking_lock_waits_for_release(self):
        import threading

        first = StateLock(self.paths.lock, blocking=False)
        first.acquire()
        acquired = threading.Event()
        errors = []

        def contender():
            try:
                second = StateLock(self.paths.lock, blocking=True, timeout=2.0, poll=0.01)
                second.acquire()
                acquired.set()
                second.release()
            except BaseException as exc:  # pragma: no cover - surfaced below
                errors.append(exc)

        t = threading.Thread(target=contender)
        t.start()
        time.sleep(0.15)
        self.assertFalse(acquired.is_set(), "blocking contender must wait while lock is held")
        first.release()
        t.join(timeout=3.0)
        self.assertFalse(t.is_alive())
        self.assertEqual(errors, [])
        self.assertTrue(acquired.is_set())

    def test_blocking_lock_times_out_with_busy(self):
        holder = StateLock(self.paths.lock, blocking=False)
        holder.acquire()
        try:
            contender = StateLock(self.paths.lock, blocking=True, timeout=0.15, poll=0.02)
            started = time.monotonic()
            with self.assertRaises(OpBusy):
                contender.acquire()
            self.assertGreaterEqual(time.monotonic() - started, 0.1)
        finally:
            holder.release()

    def test_two_concurrent_processes_cannot_both_mutate(self):
        self.publish(GEN1, version="1.0.0")
        self.publish(GEN2, version="2.0.0")
        store = self.make_store()
        store.switch_current(GEN1, reason="initial")
        script = (
            "import sys, time\n"
            "from observer.core.lock import StateLock\n"
            "from observer.core.errors import OpBusy\n"
            "lock = StateLock(sys.argv[1], blocking=False)\n"
            "try:\n"
            "    lock.acquire()\n"
            "    print('ACQUIRED', flush=True)\n"
            "    time.sleep(float(sys.argv[2]))\n"
            "    lock.release()\n"
            "except OpBusy:\n"
            "    print('BUSY', flush=True)\n"
        )
        env = dict(os.environ)
        env["PYTHONPATH"] = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        p1 = subprocess.Popen([sys.executable, "-c", script, self.paths.lock, "0.6"],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
        self.assertEqual(p1.stdout.readline().strip(), "ACQUIRED")
        p2 = subprocess.run([sys.executable, "-c", script, self.paths.lock, "0.01"],
                            capture_output=True, text=True, env=env, timeout=10)
        self.assertEqual(p2.stdout.strip(), "BUSY")
        p1.stdout.close()
        p1.wait(timeout=10)
        self.assertEqual(p1.returncode, 0)
        if p1.stderr is not None:
            p1.stderr.close()
        # Store remains usable once the subprocess released its lock.
        store.switch_current(GEN2, expected_active=GEN1)
        self.assertEqual(store.active_id(), GEN2)


class TestAtomicPointerDetails(LifecycleMixin, ObserverTestCase):
    def test_current_and_previous_are_relative_links_in_same_filesystem(self):
        self.publish(GEN1, version="1.0.0")
        self.publish(GEN2, version="2.0.0")
        store = self.make_store()
        store.switch_current(GEN1)
        store.switch_current(GEN2, expected_active=GEN1)
        for link in (self.paths.current, self.paths.previous):
            target = os.readlink(link)
            self.assertFalse(os.path.isabs(target), "link must be relative: %r" % target)
            self.assertTrue(target.startswith("generations/"))
            self.assertTrue(os.path.isdir(os.path.join(self.paths.root, target)))
        # Same filesystem check: the link and its target resolve to one st_dev.
        st_link = os.lstat(self.paths.current)
        st_target = os.stat(os.path.realpath(self.paths.current))
        self.assertEqual(st_link.st_dev, st_target.st_dev)

    def test_pointer_json_matches_symlink_after_each_operation(self):
        self.publish(GEN1, version="1.0.0")
        self.publish(GEN2, version="2.0.0")
        store = self.make_store()
        store.switch_current(GEN1)
        store.switch_current(GEN2, expected_active=GEN1)
        store.rollback()
        current_json = json.loads(read_text(store.current_file))
        previous_json = json.loads(read_text(store.previous_file))
        self.assertEqual(current_json["id"], os.path.basename(os.readlink(self.paths.current)))
        self.assertEqual(previous_json["id"], os.path.basename(os.readlink(self.paths.previous)))
        self.assertTrue(current_json["confirmed"])


if __name__ == "__main__":
    unittest.main(verbosity=2)