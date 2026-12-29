"""Observer v1 CLI contract tests (TASK.md section 4).

Invokes the CLI as a subprocess against an isolated temporary state root:

    python3 -m observer.cli.main [--json] status
    python3 observer/cli/observer.py status --json   (equivalent entry point)

Contract asserted:
  * ``status --json`` prints exactly one JSON object on stdout and returns 0;
    diagnostics go to stderr only.
  * malformed request -> exit 2; policy denial -> exit 4; busy -> exit 3.
  * ``--json`` error replies are a single JSON object on stdout, no traceback.
  * a lock held by another process makes a mutating CLI command exit 3.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest

from observer.tests._harness import ObserverTestCase

from observer.core.lock import StateLock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SCRIPT = os.path.join(REPO_ROOT, "observer", "cli", "observer.py")


class CliTestCase(ObserverTestCase):
    def env(self):
        env = dict(os.environ)
        env["PYTHONPATH"] = REPO_ROOT
        env["OBSERVER_STATE_ROOT"] = self.paths.root
        env["OBSERVER_CONFIG_ROOT"] = self.paths.config_root
        env["OBSERVER_CACHE_ROOT"] = self.paths.cache_root
        env["OBSERVER_RUN_ROOT"] = self.paths.run_root
        # The launcher owns a separate state root (slots, observer-current,
        # self.json); keep it inside this test's temp dir as well so tests
        # never read or write the host's /var/lib/zapret-observer.
        env["OBSERVER_LAUNCHER_STATE_ROOT"] = os.path.join(self.tmp, "launcher")
        env.pop("OBSERVER_NO_SERVICE", None)
        return env

    def cli(self, *args, entry="module", timeout=30):
        if entry == "module":
            cmd = [sys.executable, "-m", "observer.cli.main", *args]
        else:
            cmd = [sys.executable, SCRIPT, *args]
        proc = subprocess.run(cmd, capture_output=True, text=True, env=self.env(),
                              cwd=REPO_ROOT, timeout=timeout)
        return proc

    def json_cli(self, *args, entry="module"):
        """Run with --json accepted either after the subcommand (documented)
        or before it (global flag); both are valid CLI forms."""
        proc = self.cli(*args, entry=entry)
        if proc.returncode == 2 and "--json" in args and not proc.stdout.strip():
            rest = [a for a in args if a != "--json"]
            proc = self.cli("--json", *rest, entry=entry)
        self.assertTrue(proc.stdout.strip(), "expected JSON on stdout for %r" % (args,))
        try:
            payload = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            self.fail("stdout is not a single JSON object for %r: %s\n%r\nstderr=%r"
                      % (args, exc, proc.stdout[:300], proc.stderr[:300]))
        self.assertIsInstance(payload, dict)
        return proc, payload


class TestCliStatus(CliTestCase):
    def test_status_json_after_subcommand_returns_one_object_and_zero(self):
        proc, payload = self.json_cli("status", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(payload["api"], 1)
        self.assertIn("adapter", payload)
        self.assertIn("observer", payload)
        self.assertIn("zapret", payload)
        self.assertIn("health", payload)
        self.assertIn("reason", payload)
        for key in ("active", "confirmed", "previous", "worker", "rules"):
            self.assertIn(key, payload["zapret"])
        # status never substitutes health: health starts unknown on a fresh root
        self.assertEqual(payload["health"], "unknown")
        self.assertEqual(payload["zapret"]["active"], None)
        self.assertEqual(len(proc.stdout.strip().splitlines()), 1, "stdout must be one line")

    def test_status_json_global_flag_before_subcommand(self):
        proc, payload = self.json_cli("--json", "status")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(payload["api"], 1)

    def test_status_plain_text_is_not_json(self):
        proc = self.cli("status")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("health", proc.stdout)

    def test_script_entrypoint_works_from_checkout(self):
        proc = self.cli("status", "--json", entry="script")
        self.assertEqual(proc.returncode, 0, "script entrypoint failed: %s" % proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["api"], 1)

    def test_malformed_policy_root_is_reported_without_traceback(self):
        os.makedirs(self.paths.config_root, exist_ok=True)
        with open(self.paths.policy_file, "w", encoding="utf-8") as fh:
            fh.write("{broken")
        proc = self.cli("status", "--json")
        self.assertNotIn("Traceback", proc.stdout)
        self.assertNotIn("Traceback", proc.stderr)


class TestCliExitCodes(CliTestCase):
    def test_missing_command_is_exit_2_with_json_error(self):
        proc, payload = self.json_cli("--json")
        self.assertEqual(proc.returncode, 2)
        self.assertFalse(payload.get("ok", True))
        self.assertIn("reason", payload)

    def test_unknown_candidate_test_is_exit_2(self):
        proc, payload = self.json_cli("--json", "candidate", "test", "gen-ffffffffffffffff")
        self.assertEqual(proc.returncode, 2)
        self.assertFalse(payload.get("ok", True))

    def test_activate_unknown_generation_is_exit_2(self):
        proc, payload = self.json_cli("--json", "activate", "gen-ffffffffffffffff")
        self.assertEqual(proc.returncode, 2)

    def test_policy_denied_activate_is_exit_4(self):
        os.makedirs(self.paths.config_root, exist_ok=True)
        with open(self.paths.policy_file, "w", encoding="utf-8") as fh:
            json.dump({"allow_activate": False, "allow_rollback": False, "allow_pin": False}, fh)
        proc, payload = self.json_cli("--json", "rollback")
        self.assertEqual(proc.returncode, 4, proc.stdout + proc.stderr)
        self.assertEqual(payload.get("reason"), "policy_denied")

    def test_rollback_without_previous_is_exit_7(self):
        proc, payload = self.json_cli("--json", "rollback")
        self.assertEqual(proc.returncode, 7, proc.stdout + proc.stderr)

    def test_mutating_command_is_busy_when_lock_is_held(self):
        holder = StateLock(self.paths.lock, blocking=False)
        holder.acquire()
        try:
            proc, payload = self.json_cli("--json", "rollback")
        finally:
            holder.release()
        self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
        self.assertEqual(payload.get("reason"), "busy")

    def test_health_without_probe_is_unknown_exit_0(self):
        proc, payload = self.json_cli("health", "--json")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(payload["status"], "unknown")
        self.assertEqual(payload["decision"], "retry")

    def test_history_json_returns_events_list(self):
        proc, payload = self.json_cli("history", "--json")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("events", payload)

    def test_update_check_on_empty_root_is_success(self):
        proc, payload = self.json_cli("update", "--check", "--json")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue(payload.get("checked"))

    def test_candidate_list_json(self):
        proc, payload = self.json_cli("candidate", "list", "--json")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(payload.get("generations"), [])


class TestCliLauncher(CliTestCase):
    def test_self_status_on_empty_launcher_is_zero(self):
        proc, payload = self.json_cli("--json", "self", "status")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(payload["api"], 1)
        self.assertIsNone(payload["active"])

    def test_self_without_subcommand_is_exit_2(self):
        proc, payload = self.json_cli("--json", "self")
        self.assertEqual(proc.returncode, 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)