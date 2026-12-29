"""Core unit tests for the Observer v1 engine and CLI (stdlib unittest).

These tests cover the parts not exercised by the integration harness:
candidate add/test/activate, lists-only updates, pin/unpin, autotune dry-run,
health decisions, CLI JSON contract and exit codes.

Run:  python3 -m unittest observer.tests.test_core -v
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from observer.core.adapter import CandidateRef, FakeAdapter, Policy
from observer.core.engine import Observer
from observer.core.errors import CandidateRejected, InvalidRequest, PolicyDenied
from observer.core.health import (
    FakeNetworkProbe,
    MediaHealthProbe,
    ProbeResult,
    ScriptedHealthProbe,
    decide,
)
from observer.core.lists import managed_entries, merge_managed_text, validate_list_text
from observer.core.paths import Paths


def _write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data if isinstance(data, bytes) else data.encode("utf-8"))


def _make_candidate_tree(base, marker="Z2"):
    cand = os.path.join(base, "candidate-tree")
    _write(os.path.join(cand, "bin", "nfqws"), "#!/bin/sh\necho %s\n" % marker)
    _write(os.path.join(cand, "adapter", "launch"), "#!/bin/sh\necho launch\n")
    return cand


class CoreTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="observer-core-")
        self.paths = Paths(
            os.path.join(self.tmp, "var-lib-zapret"),
            config_root=os.path.join(self.tmp, "etc-zapret"),
            cache_root=os.path.join(self.tmp, "var-cache-zapret"),
            run_root=os.path.join(self.tmp, "run-zapret"),
        )
        self.paths.ensure_base()
        self._old_env = dict(os.environ)
        os.environ["OBSERVER_NO_SERVICE"] = "1"

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._old_env)
        _force_rmtree(self.tmp)
        super().tearDown()

    def stage_source(self, name="fake"):
        src = os.path.join(self.paths.sources, name)
        _write(os.path.join(src, "bin", "nfqws"), "#!/bin/sh\necho Z1\n")
        _write(os.path.join(src, "adapter", "launch"), "#!/bin/sh\necho launch\n")
        _write(os.path.join(src, "strategy.bat"),
               "--filter-tcp=443 --hostlist=lists/base.txt\n")
        return src

    def make_observer(self, candidate_path=None, version="2.0.0", active=None):
        self.stage_source()
        ref = CandidateRef(id="O2", source="fake", version=version, digest="b" * 64,
                           path=candidate_path or _make_candidate_tree(self.tmp), slot="fake")
        adapter = FakeAdapter(candidates=[ref], active=active)
        return Observer(self.paths, adapter=adapter), adapter, ref

    def add_and_test(self, observer):
        added = observer.add_candidate("fake", "2.0.0")
        report = observer.test_candidate(added["id"])
        self.assertTrue(report["ok"], report)
        return added["id"]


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


class TestCandidateLifecycle(CoreTestCase):
    def test_add_creates_readonly_verified_generation(self):
        observer, _, _ = self.make_observer()
        added = observer.add_candidate("fake", "2.0.0")
        gen = observer.state.generations.get(added["id"])
        self.assertEqual(gen.verify(), [])
        self.assertTrue(gen.is_readonly())
        self.assertEqual(gen.manifest()["version"], "2.0.0")
        self.assertIn("bin/nfqws", [f["path"] for f in gen.manifest()["files"]])
        self.assertEqual(os.listdir(self.paths.staging), [])

    def test_duplicate_add_is_idempotent(self):
        observer, _, _ = self.make_observer()
        first = observer.add_candidate("fake", "2.0.0")
        second = observer.add_candidate("fake", "2.0.0")
        self.assertEqual(first["id"], second["id"])
        self.assertTrue(second["already"])

    def test_activate_requires_test_report(self):
        observer, _, _ = self.make_observer()
        added = observer.add_candidate("fake", "2.0.0")
        with self.assertRaises(CandidateRejected):
            observer.activate(added["id"])

    def test_activate_after_test_switches_and_records_previous(self):
        observer, _, _ = self.make_observer()
        first = self.add_and_test(observer)
        result = observer.activate(first)
        self.assertEqual(result["action"], "switched")
        self.assertEqual(observer.state.active_id(), first)
        self.assertEqual(os.readlink(self.paths.current), "generations/" + first)
        status = observer.status()
        self.assertEqual(status["zapret"]["active"], first)
        self.assertEqual(status["zapret"]["confirmed"], first)
        self.assertEqual(status["api"], 1)

    def test_activate_refuses_damaged_generation(self):
        observer, _, _ = self.make_observer()
        gen_id = self.add_and_test(observer)
        gen = observer.state.generations.get(gen_id)
        target = os.path.join(gen.path, "bin", "nfqws")
        os.chmod(target, 0o644)
        with open(target, "a", encoding="utf-8") as fh:
            fh.write("tampered\n")
        with self.assertRaises(CandidateRejected):
            observer.activate(gen_id)
        self.assertIsNone(observer.state.active_id())

    def test_activate_refuses_stale_expected_active(self):
        observer, _, _ = self.make_observer()
        gen_id = self.add_and_test(observer)
        with self.assertRaises(CandidateRejected):
            observer.activate(gen_id, expected_active="gen-0000000000000000")

    def test_test_candidate_reports_structured_protocol(self):
        observer, _, _ = self.make_observer()
        added = observer.add_candidate("fake", "2.0.0")
        report = observer.test_candidate(added["id"], network_profile="home")
        names = [t["name"] for t in report["tests"]]
        self.assertIn("hashes", names)
        self.assertIn("lists", names)
        self.assertIn("schema", names)
        self.assertIn("selftest", names)
        self.assertEqual(report["network_profile"], "home")
        self.assertTrue(report["ok"])

    def test_failed_health_probe_quarantines_candidate(self):
        probe = ScriptedHealthProbe([ProbeResult("failed", "worker_missing")])
        self.stage_source()
        ref = CandidateRef(id="O2", source="fake", version="2.0.0", digest="b" * 64,
                           path=_make_candidate_tree(self.tmp), slot="fake")
        observer = Observer(self.paths, adapter=FakeAdapter(candidates=[ref]), probe=probe)
        added = observer.add_candidate("fake", "2.0.0")
        report = observer.test_candidate(added["id"])
        self.assertFalse(report["ok"])
        self.assertIsNotNone(observer.quarantine_info(added["id"]))
        with self.assertRaises(CandidateRejected):
            observer.activate(added["id"])


class TestRollbackAndPin(CoreTestCase):
    def test_rollback_restores_previous_generation(self):
        observer, _, _ = self.make_observer()
        first = self.add_and_test(observer)
        observer.activate(first)
        # second candidate
        ref2 = CandidateRef(id="O3", source="fake", version="3.0.0", digest="c" * 64,
                            path=_make_candidate_tree(self.tmp, "Z3"), slot="fake")
        observer.adapter.register(ref2)
        observer.adapter._candidates["fake-3.0.0"] = ref2
        added2 = observer.add_candidate("fake", "3.0.0")
        observer.test_candidate(added2["id"])
        observer.activate(added2["id"])
        self.assertEqual(observer.state.active_id(), added2["id"])
        self.assertEqual(observer.state.previous_id(), first)
        result = observer.rollback()
        self.assertEqual(result["action"], "rolled_back")
        self.assertEqual(observer.state.active_id(), first)
        self.assertEqual(observer.state.previous_id(), added2["id"])

    def test_pin_and_unpin(self):
        observer, _, _ = self.make_observer()
        gen_id = self.add_and_test(observer)
        observer.activate(gen_id)
        self.assertFalse(observer.status()["pin"]["pinned"])
        observer.pin(gen_id)
        self.assertTrue(observer.status()["pin"]["pinned"])
        self.assertEqual(observer.status()["pin"]["generation"], gen_id)
        observer.unpin()
        self.assertFalse(observer.status()["pin"]["pinned"])
        self.assertEqual(observer.status()["pin"]["generation"], None)


class TestListsOnlyUpdate(CoreTestCase):
    def test_lists_only_merge_is_idempotent_and_keeps_generation_verified(self):
        observer, _, _ = self.make_observer()
        gen_id = self.add_and_test(observer)
        observer.activate(gen_id)
        effective = os.path.join(self.paths.user_lists, "effective.txt")
        # The candidate build already merged the base lists; drop the managed
        # block to simulate a list the user has not merged yet.
        _write(effective, "# my comment\nyoutube.com\n")
        first = observer.update(lists_only=True)
        self.assertEqual(first["action"], "switched")
        new_id = first["active"]
        self.assertNotEqual(new_id, gen_id)
        with open(effective, encoding="utf-8") as fh:
            text = fh.read()
        self.assertTrue(text.startswith("# my comment\nyoutube.com\n"))
        self.assertIn("googlevideo.com", text)
        self.assertEqual(managed_entries(text),
                         ["googlevideo.com", "ytimg.com", "discord.com", "discord.gg"])
        self.assertEqual(observer.state.generations.get(new_id).verify(), [])
        self.assertEqual(observer.state.generations.get(gen_id).verify(), [])
        # The lists-only snapshot is a trial until the worker/rules are ready.
        self.assertTrue(first["trial"])
        self.assertFalse(first["confirmed"])
        self.assertEqual(observer.state.pending_id(), new_id)
        self.assertEqual(observer.state.confirmed_id(), gen_id)
        observer.confirm_ready(new_id, timeout=0.1)
        self.assertTrue(observer.state.is_confirmed(new_id))
        # A second lists-only run has nothing left to merge.
        second = observer.update(lists_only=True)
        self.assertEqual(second["action"], "none")
        self.assertEqual(observer.state.active_id(), new_id)


class TestHealthAndAutotune(CoreTestCase):
    def test_health_unknown_is_retry_and_degraded_is_autotune_candidate(self):
        self.assertEqual(decide(ProbeResult("unknown", "rate_limited")), "retry")
        self.assertEqual(decide(ProbeResult("degraded", "video_fragment_empty")), "autotune_candidate")
        self.assertEqual(decide(ProbeResult("failed", "worker_missing")), "restore")
        self.assertEqual(decide(ProbeResult("ok", "ok")), "healthy")

    def test_health_command_without_probe_is_unknown_exit_zero(self):
        observer, _, _ = self.make_observer()
        result = observer.health()
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["decision"], "retry")

    def test_media_probe_uses_control_discord_and_video_fragment(self):
        probe = MediaHealthProbe(FakeNetworkProbe({
            "control": {"status": 200, "body": b"<html>", "content_type": "text/html"},
            "discord": {"status": 200, "body": b"<html>", "content_type": "text/html"},
            "video_fragment": {"status": 200, "body": b"\x00" * 4096, "content_type": "video/mp4"},
        }))
        self.assertEqual(probe.check().status, "ok")
        probe = MediaHealthProbe(FakeNetworkProbe({
            "control": {"status": 429, "body": b"", "content_type": "text/html"},
            "discord": {"status": 200, "body": b"", "content_type": "text/html"},
            "video_fragment": {"status": 200, "body": b"", "content_type": "video/mp4"},
        }))
        self.assertEqual(probe.check().status, "unknown")

    def test_autotune_dry_run_does_not_switch(self):
        observer, _, _ = self.make_observer()
        gen_id = self.add_and_test(observer)
        observer.activate(gen_id)
        result = observer.autotune(dry_run=True, strategy_health=lambda gid: 1.0)
        self.assertTrue(result["dry_run"])
        self.assertFalse(result["switch"])
        self.assertEqual(observer.state.active_id(), gen_id)
        self.assertEqual(result["recommended"], gen_id)

    def test_autotune_requires_active_generation(self):
        observer, _, _ = self.make_observer()
        with self.assertRaises(Exception) as ctx:
            observer.autotune(dry_run=True)
        self.assertEqual(ctx.exception.exit_code, 5)


class TestPolicyAndErrors(CoreTestCase):
    def test_disallowed_source_is_exit_4(self):
        os.makedirs(self.paths.config_root, exist_ok=True)
        _write(self.paths.policy_file, json.dumps({"allowed_sources": ["portage"]}))
        observer, _, _ = self.make_observer()
        observer.policy = Policy.load(self.paths)
        with self.assertRaises(PolicyDenied) as ctx:
            observer.add_candidate("fake", "2.0.0")
        self.assertEqual(ctx.exception.exit_code, 4)

    def test_invalid_generation_id_is_exit_2(self):
        observer, _, _ = self.make_observer()
        with self.assertRaises(InvalidRequest) as ctx:
            observer.state.generations.get("../evil")
        self.assertEqual(ctx.exception.exit_code, 2)


class TestCli(CoreTestCase):
    def run_cli(self, *args):
        env = dict(os.environ)
        env["OBSERVER_STATE_ROOT"] = self.paths.root
        env["OBSERVER_CONFIG_ROOT"] = self.paths.config_root
        env["OBSERVER_CACHE_ROOT"] = self.paths.cache_root
        env["OBSERVER_RUN_ROOT"] = self.paths.run_root
        env["OBSERVER_NO_SERVICE"] = "1"
        env["PYTHONPATH"] = REPO_ROOT
        script = os.path.join(REPO_ROOT, "observer", "cli", "observer.py")
        return subprocess.run([sys.executable, script, *args], capture_output=True, text=True,
                              env=env, timeout=30)

    def test_status_json_after_subcommand_is_one_object_exit_0(self):
        proc = self.run_cli("status", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        for key in ("api", "adapter", "observer", "zapret", "health", "reason"):
            self.assertIn(key, data)
        self.assertEqual(proc.stdout.count("\n"), 1)

    def test_json_flag_before_subcommand_also_works(self):
        proc = self.run_cli("--json", "status")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("zapret", json.loads(proc.stdout))

    def test_unknown_generation_is_exit_2_json(self):
        proc = self.run_cli("activate", "gen-ffffffffffffffff", "--json")
        self.assertEqual(proc.returncode, 2)
        data = json.loads(proc.stdout)
        self.assertFalse(data["ok"])
        self.assertNotIn("Traceback", proc.stdout)

    def test_rollback_without_previous_is_exit_7(self):
        proc = self.run_cli("rollback", "--json")
        self.assertEqual(proc.returncode, 7)
        data = json.loads(proc.stdout)
        self.assertEqual(data["reason"], "no_previous")

    def test_lock_busy_is_exit_3(self):
        from observer.core.lock import StateLock
        holder = StateLock(self.paths.lock, blocking=False)
        holder.acquire()
        try:
            proc = self.run_cli("update", "--json")
            self.assertEqual(proc.returncode, 3)
            data = json.loads(proc.stdout)
            self.assertEqual(data["reason"], "busy")
        finally:
            holder.release()

    def test_policy_denial_is_exit_4(self):
        os.makedirs(self.paths.config_root, exist_ok=True)
        _write(self.paths.policy_file, json.dumps({"allow_update": False}))
        proc = self.run_cli("update", "--json")
        self.assertEqual(proc.returncode, 4)
        self.assertEqual(json.loads(proc.stdout)["reason"], "policy_denied")

    def test_no_command_is_exit_2(self):
        proc = self.run_cli("--json")
        self.assertEqual(proc.returncode, 2)

    def test_missing_source_on_candidate_add_is_exit_2(self):
        proc = self.run_cli("candidate", "add", "--json")
        self.assertEqual(proc.returncode, 2)

    def test_module_invocation_works(self):
        env = dict(os.environ)
        env["OBSERVER_STATE_ROOT"] = self.paths.root
        env["OBSERVER_CONFIG_ROOT"] = self.paths.config_root
        env["OBSERVER_CACHE_ROOT"] = self.paths.cache_root
        env["OBSERVER_RUN_ROOT"] = self.paths.run_root
        env["OBSERVER_NO_SERVICE"] = "1"
        env["PYTHONPATH"] = REPO_ROOT
        proc = subprocess.run([sys.executable, "-m", "observer.cli.main", "status", "--json"],
                              capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["api"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
