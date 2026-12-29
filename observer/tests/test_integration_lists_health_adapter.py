"""Observer v1 integration: list merge, health unknown vs failure, adapter contract.

Expected Observer API (observer/core, TASK.md sections 4 and 6):

    lists.merge_managed_text(user_text, desired, source=, excluded_deleted=, provenance=)
        -> (merged_text, added, skipped_excluded, skipped_present)
    lists.merge_user_list_file(path, desired, source=, excluded_deleted=, provenance=, dry_run=)
    lists.validate_list_text(text, required=, min_entries=, max_entries=, max_growth=, previous_count=)
    lists.diff_lists(old_text, new_text), lists.managed_entries(text), lists.parse_list_text(text)
    health.ProbeResult(status, reason, details)
    health.MediaHealthProbe(fetcher, targets=, service_probe=).check(context)
    health.ScriptedHealthProbe, health.FakeNetworkProbe, health.LocalServiceProbe
    health.HealthChecker(paths, probe).run(context), .last()
    health.decide(result) -> healthy | retry | autotune_candidate | restore
    adapter.CandidateRef, adapter.LaunchRef, adapter.DeliveryAdapter, adapter.FakeAdapter
    Policy.load(paths), Policy(data).allow/source_allowed
"""
from __future__ import annotations

import json
import os
import unittest

from observer.tests._harness import ObserverTestCase, read_bytes, read_text

from observer.core import lists as lists_mod
from observer.core.errors import CandidateRejected, OpBusy, PolicyDenied
from observer.core.health import (
    FakeNetworkProbe,
    HealthChecker,
    LocalServiceProbe,
    MediaHealthProbe,
    ProbeResult,
    ScriptedHealthProbe,
    decide,
)
from observer.core.adapter import CandidateRef, DeliveryAdapter, FakeAdapter, LaunchRef, Policy


OK_VIDEO = {"status": 200, "body": b"\x00" * 4096, "content_type": "video/mp4"}
OK_HTML = {"status": 200, "body": b"<html></html>", "content_type": "text/html"}


def make_probe(**overrides):
    responses = {
        "control": OK_HTML,
        "discord": OK_HTML,
        "video_fragment": OK_VIDEO,
    }
    responses.update(overrides)
    return MediaHealthProbe(FakeNetworkProbe(responses))


class TestListMerge(ObserverTestCase):
    def test_merge_appends_managed_block_and_preserves_user_text(self):
        user = "# my comment\nyoutube.com\n\n# keep me\n"
        merged, added, skipped_excluded, skipped_present = lists_mod.merge_managed_text(
            user, ["youtube.com", "googlevideo.com", "discord.com"], source="base-v2",
            provenance="lists 2026-12-29",
        )
        self.assertEqual(added, ["googlevideo.com", "discord.com"])
        self.assertEqual(skipped_present, ["youtube.com"])
        self.assertEqual(skipped_excluded, [])
        self.assertTrue(merged.startswith("# my comment\nyoutube.com\n\n# keep me\n"))
        self.assertIn("# >>> observer:managed (source=base-v2; reason=managed-additions)", merged)
        self.assertIn("# source=lists 2026-12-29", merged)
        self.assertIn("# <<< observer:managed", merged)
        self.assertEqual(lists_mod.managed_entries(merged), ["googlevideo.com", "discord.com"])
        # User content and comments survive byte-for-byte.
        self.assertIn("# keep me", merged)

    def test_merge_is_idempotent_no_duplicate_entries(self):
        user = "youtube.com\n"
        desired = ["youtube.com", "googlevideo.com", "discord.com"]
        first, added1, _, _ = lists_mod.merge_managed_text(user, desired, source="base")
        second, added2, _, skipped = lists_mod.merge_managed_text(first, desired, source="base")
        self.assertEqual(added1, ["googlevideo.com", "discord.com"])
        self.assertEqual(added2, [])
        self.assertEqual(second.count("googlevideo.com"), 1)
        self.assertEqual(second.count("discord.com"), 1)
        self.assertEqual(second.count("# >>> observer:managed"), 1)
        entries, _, _ = lists_mod.parse_list_text(second)
        self.assertEqual(len(entries), len(set(entries)), "merged list must not contain duplicates")

    def test_manual_exclusion_has_priority_over_desired(self):
        user = "!googlevideo.com\nyoutube.com\n"
        merged, added, skipped_excluded, _ = lists_mod.merge_managed_text(
            user, ["googlevideo.com", "discord.com"], source="base")
        self.assertEqual(added, ["discord.com"])
        self.assertEqual(skipped_excluded, ["googlevideo.com"])
        self.assertNotIn("googlevideo.com\n# <<<", merged)
        self.assertNotIn("\ngooglevideo.com\n", merged)
        self.assertIn("discord.com", merged)

    def test_previously_deleted_entry_is_not_re_added_without_consent(self):
        user = "youtube.com\n"
        desired = ["youtube.com", "deleted.example.com"]
        merged, added, skipped_excluded, _ = lists_mod.merge_managed_text(
            user, desired, source="base", excluded_deleted=["deleted.example.com"])
        self.assertEqual(added, [])
        self.assertEqual(skipped_excluded, ["deleted.example.com"])
        self.assertNotIn("deleted.example.com", merged)

    def test_existing_managed_entries_stay_stable_across_runs(self):
        user = "youtube.com\n"
        first, _, _, _ = lists_mod.merge_managed_text(user, ["a.example.com", "b.example.com"], source="s1")
        second, added, _, _ = lists_mod.merge_managed_text(first, ["a.example.com", "b.example.com", "c.example.com"], source="s1")
        self.assertEqual(added, ["c.example.com"])
        self.assertEqual(lists_mod.managed_entries(second), ["a.example.com", "b.example.com", "c.example.com"])
        entries, _, _ = lists_mod.parse_list_text(second)
        self.assertEqual(entries, ["youtube.com", "a.example.com", "b.example.com", "c.example.com"])

    def test_merge_user_list_file_writes_atomically_and_supports_dry_run(self):
        path = os.path.join(self.paths.user_lists, "effective.txt")
        os.makedirs(self.paths.user_lists, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("youtube.com\n")
        dry = lists_mod.merge_user_list_file(path, ["youtube.com", "googlevideo.com"], source="base", dry_run=True)
        self.assertTrue(dry["changed"])
        self.assertEqual(read_text(path), "youtube.com\n", "dry run must not write")
        real = lists_mod.merge_user_list_file(path, ["youtube.com", "googlevideo.com"], source="base")
        self.assertTrue(real["changed"])
        self.assertEqual(real["added"], ["googlevideo.com"])
        self.assertEqual(read_text(path), real["after"])
        again = lists_mod.merge_user_list_file(path, ["youtube.com", "googlevideo.com"], source="base")
        self.assertFalse(again["changed"])
        self.assertEqual(again["added"], [])

    def test_validate_list_text_detects_syntax_duplicates_and_empty(self):
        good = "youtube.com\ngooglevideo.com\n# comment\n"
        self.assertEqual(lists_mod.validate_list_text(good), [])
        self.assertTrue(lists_mod.validate_list_text("youtube.com\nyoutube.com\n"))
        self.assertTrue(lists_mod.validate_list_text("not a domain\n"))
        self.assertTrue(lists_mod.validate_list_text("http://youtube.com/\n"))
        self.assertTrue(lists_mod.validate_list_text("", required=True))
        self.assertTrue(lists_mod.validate_list_text("# only comments\n", required=True))
        self.assertEqual(lists_mod.validate_list_text("*.youtube.com\n"), [], "wildcard entries are valid")

    def test_validate_list_detects_unexpected_scale_change(self):
        text = "\n".join("host%d.example.com" % i for i in range(200)) + "\n"
        problems = lists_mod.validate_list_text(text, max_growth=0.5, previous_count=10, name="base.txt")
        self.assertTrue(any("growth" in p for p in problems), problems)
        self.assertEqual(lists_mod.validate_list_text(text, max_growth=0.5, previous_count=10,
                                                      name="base.txt", max_entries=500), problems)

    def test_validate_rejects_invalid_ipv4(self):
        self.assertEqual(lists_mod.validate_list_text("1.2.3.4\n"), [])
        self.assertTrue(lists_mod.validate_list_text("999.1.2.3\n"))

    def test_diff_lists_reports_added_removed_and_exclusions(self):
        old = "youtube.com\ngooglevideo.com\n"
        new = "youtube.com\ndiscord.com\n!bad.example.com\n"
        diff = lists_mod.diff_lists(old, new)
        self.assertEqual(diff["added"], ["discord.com"])
        self.assertEqual(diff["removed"], ["googlevideo.com"])
        self.assertEqual(diff["exclusions_added"], ["bad.example.com"])
        self.assertEqual(diff["exclusions_removed"], [])

    def test_merge_never_drops_user_body_when_desired_is_empty(self):
        user = "# mine\nyoutube.com\n"
        merged, added, _, _ = lists_mod.merge_managed_text(user, [], source="base")
        self.assertEqual(added, [])
        self.assertEqual(merged, user)


class TestHealthUnknownVsFailure(ObserverTestCase):
    def test_probe_ok_when_control_discord_and_video_fragment_are_good(self):
        result = make_probe().check()
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.reason, "ok")
        self.assertEqual(decide(result), "healthy")

    def test_network_error_is_unknown_not_failed(self):
        probe = make_probe(control=ConnectionError("no route to host"))
        result = probe.check()
        self.assertEqual(result.status, "unknown")
        self.assertEqual(result.reason, "network_unreachable")
        self.assertEqual(decide(result), "retry")

    def test_http_429_is_unknown_and_never_quarantines(self):
        probe = make_probe(control={"status": 429, "body": b"slow down", "content_type": "text/html"})
        result = probe.check()
        self.assertEqual(result.status, "unknown")
        self.assertEqual(result.reason, "rate_limited")
        self.assertEqual(decide(result), "retry")

    def test_auth_required_is_unknown(self):
        probe = make_probe(discord={"status": 401, "body": b"", "content_type": "text/html"})
        result = probe.check()
        self.assertEqual(result.status, "unknown")
        self.assertEqual(result.reason, "auth_required")
        self.assertEqual(decide(result), "retry")

    def test_redirector_200_without_media_fragment_is_degraded(self):
        probe = make_probe(video_fragment={"status": 200, "body": b"<html>redirector</html>",
                                           "content_type": "text/html"})
        result = probe.check()
        self.assertEqual(result.status, "degraded")
        self.assertEqual(decide(result), "autotune_candidate")

    def test_empty_video_fragment_is_degraded_not_ok(self):
        probe = make_probe(video_fragment={"status": 200, "body": b"", "content_type": "video/mp4"})
        result = probe.check()
        self.assertEqual(result.status, "degraded")
        self.assertEqual(result.reason, "video_fragment_empty")

    def test_wrong_content_type_is_degraded(self):
        probe = make_probe(video_fragment={"status": 200, "body": b"x" * 4096,
                                           "content_type": "text/html"})
        result = probe.check()
        self.assertEqual(result.status, "degraded")
        self.assertEqual(result.reason, "video_fragment_wrong_type")

    def test_missing_worker_is_failed_not_unknown(self):
        service = LocalServiceProbe(worker_check=lambda: False, rules_check=lambda: True)
        probe = MediaHealthProbe(FakeNetworkProbe({}), service_probe=service)
        result = probe.check()
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.reason, "worker_missing")
        self.assertEqual(decide(result), "restore")

    def test_missing_rules_is_failed(self):
        service = LocalServiceProbe(worker_check=lambda: True, rules_check=lambda: False)
        probe = MediaHealthProbe(FakeNetworkProbe({}), service_probe=service)
        result = probe.check()
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.reason, "rules_missing")

    def test_health_checker_persists_last_result_and_unknown_stays_unknown(self):
        probe = ScriptedHealthProbe([ProbeResult("unknown", "rate_limited")])
        checker = HealthChecker(self.paths, probe)
        result = checker.run({})
        self.assertEqual(result.status, "unknown")
        last = checker.last()
        self.assertEqual(last.status, "unknown")
        self.assertEqual(last.reason, "rate_limited")
        self.assertTrue(os.path.exists(self.paths.health))
        data = json.loads(read_text(self.paths.health))
        self.assertEqual(data["status"], "unknown")

    def test_health_checker_catches_probe_exception_as_unknown(self):
        class Exploding:
            def check(self, context=None):
                raise RuntimeError("boom")

        checker = HealthChecker(self.paths, Exploding())
        result = checker.run()
        self.assertEqual(result.status, "unknown")
        self.assertEqual(result.reason, "probe_error")

    def test_health_checker_without_result_reports_unknown(self):
        checker = HealthChecker(self.paths, ScriptedHealthProbe())
        self.assertEqual(checker.last().status, "unknown")

    def test_unknown_result_does_not_change_strategy_or_quarantine(self):
        # The decision table is the contract that keeps a rate-limited probe
        # from triggering autotune, restore, or release quarantine.
        unknown = ProbeResult("unknown", "rate_limited")
        self.assertEqual(decide(unknown), "retry")
        failed = ProbeResult("failed", "worker_missing")
        self.assertEqual(decide(failed), "restore")
        degraded = ProbeResult("degraded", "video_fragment_empty")
        self.assertEqual(decide(degraded), "autotune_candidate")
        ok = ProbeResult("ok", "ok")
        self.assertEqual(decide(ok), "healthy")

    def test_media_probe_429_on_video_fragment_is_unknown(self):
        probe = make_probe(video_fragment={"status": 429, "body": b"", "content_type": "text/plain"})
        result = probe.check()
        self.assertEqual(result.status, "unknown")
        self.assertEqual(result.reason, "rate_limited")


class TestAdapterContract(ObserverTestCase):
    def test_fake_adapter_satisfies_delivery_protocol(self):
        self.assertIsInstance(FakeAdapter(), DeliveryAdapter)

    def test_discover_returns_candidate_ref_with_required_fields(self):
        ref = CandidateRef(id="O2", source="pacman", version="2.0.0", digest="a" * 64, protocol=1)
        fake = FakeAdapter(candidates=[ref], active="O1")
        found = fake.discover()
        self.assertIsNotNone(found)
        self.assertEqual(found.id, "O2")
        self.assertEqual(found.source, "pacman")
        self.assertEqual(found.version, "2.0.0")
        self.assertEqual(found.digest, "a" * 64)
        self.assertEqual(found.protocol, 1)
        data = found.as_dict()
        for key in ("id", "source", "version", "digest", "protocol"):
            self.assertIn(key, data)

    def test_full_delivery_lifecycle_order_and_state(self):
        ref = CandidateRef(id="O2", source="portage", version="2.0.0", digest="b" * 64)
        fake = FakeAdapter(candidates=[ref], active="O1")
        candidate = fake.discover()
        fake.retain(candidate)
        launch = fake.prepare(candidate)
        self.assertIsInstance(launch, LaunchRef)
        self.assertEqual(launch.id, "O2")
        fake.select(candidate, expected_active="O1")
        self.assertEqual(fake.active, "O2")
        self.assertEqual(fake.previous, "O1")
        self.assertEqual([c[0] for c in fake.calls],
                         ["discover", "retain", "prepare", "select"])
        fake.restore(LaunchRef(candidate=CandidateRef("O1", "portage", "1.0.0", "c" * 64), path="/o1"))
        self.assertEqual(fake.active, "O1")
        fake.release(candidate)
        self.assertEqual(fake.released, ["O2"])
        self.assertIn("O2", [c[1] for c in fake.calls if c[0] == "release"])

    def test_repeated_notification_does_not_create_second_run(self):
        ref = CandidateRef(id="O2", source="pacman", version="2.0.0", digest="b" * 64)
        fake = FakeAdapter(candidates=[ref], active="O1")
        fake.select(ref, expected_active="O1")
        launches_before = len(fake.calls)
        self.assertEqual(fake.active, "O2")
        previous_before = fake.previous
        # A duplicate notification for an already active candidate must be a no-op:
        # the active slot stays O2 and the reserved previous slot is not overwritten.
        fake.select(ref, expected_active="O1")
        self.assertEqual(fake.active, "O2")
        self.assertEqual(fake.previous, previous_before)
        self.assertEqual(len(fake.calls), launches_before + 1,
                         "second select must be recorded but not launch a second instance")
        # The second delivery must not re-run discovery/retain: only select is repeated.
        tail = [c[0] for c in fake.calls[launches_before:]]
        self.assertEqual(tail, ["select"])

    def test_select_refuses_when_active_changed_since_validation(self):
        ref = CandidateRef(id="O2", source="pacman", version="2.0.0", digest="b" * 64)
        fake = FakeAdapter(candidates=[ref], active="O1")
        with self.assertRaises(OpBusy) as ctx:
            fake.select(ref, expected_active="O0")
        self.assertEqual(ctx.exception.exit_code, 3)
        self.assertEqual(fake.active, "O1")
        self.assertEqual(fake.previous, None)

    def test_unknown_candidate_is_rejected_by_adapter(self):
        fake = FakeAdapter(active="O1")
        stray = CandidateRef(id="missing", source="pacman", version="9", digest="d" * 64)
        with self.assertRaises(CandidateRejected):
            fake.prepare(stray)
        with self.assertRaises(CandidateRejected):
            fake.retain(stray)
        with self.assertRaises(CandidateRejected):
            fake.release(stray)

    def test_prepare_and_select_use_candidate_path_and_digest(self):
        ref = CandidateRef(id="O2", source="nix", version="2.0.0", digest="e" * 64,
                           path=self.tmp, slot="observer-b")
        fake = FakeAdapter(candidates=[ref], active="O1")
        launch = fake.prepare(ref)
        self.assertEqual(launch.path, self.tmp)
        self.assertEqual(launch.digest, "e" * 64)
        launch2 = fake.select(ref, expected_active="O1")
        self.assertEqual(launch2.id, "O2")
        self.assertEqual(launch2.candidate.slot, "observer-b")

    def test_adapter_never_touches_zapret_generation(self):
        # The adapter only moves Observer slots; a zapret generation marker
        # elsewhere in the state tree must be identical before and after.
        z1 = os.path.join(self.tmp, "zapret-Z1")
        os.makedirs(z1)
        with open(os.path.join(z1, "nfqws"), "w", encoding="utf-8") as fh:
            fh.write("Z1")
        before = read_bytes(os.path.join(z1, "nfqws"))
        ref = CandidateRef(id="O2", source="pacman", version="2.0.0", digest="f" * 64)
        fake = FakeAdapter(candidates=[ref], active="O1")
        launch = fake.prepare(ref)
        fake.select(ref, expected_active="O1")
        self.assertEqual(read_bytes(os.path.join(z1, "nfqws")), before)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "generations")))
        self.assertEqual(launch.path, "/nonexistent/O2")

    def test_policy_defaults_and_source_filter(self):
        policy = Policy.load(self.paths)
        self.assertTrue(policy.source_allowed("pacman"))
        self.assertTrue(policy.data["allow_activate"])
        policy.allow("allow_activate")  # does not raise
        restricted = Policy({"allow_activate": False, "allow_rollback": False, "allowed_sources": ["portage"]})
        with self.assertRaises(PolicyDenied) as ctx:
            restricted.allow("allow_activate")
        self.assertEqual(ctx.exception.exit_code, 4)
        self.assertTrue(restricted.source_allowed("portage"))
        # source_allowed is a predicate; a denied source is either False or
        # raises PolicyDenied (exit 4) depending on the adapter revision.
        for denied in ("pacman", "nix"):
            try:
                allowed = restricted.source_allowed(denied)
            except PolicyDenied as exc:
                self.assertEqual(exc.exit_code, 4)
            else:
                self.assertFalse(allowed)
        with self.assertRaises(PolicyDenied) as ctx:
            restricted.allow("allow_rollback")
        self.assertEqual(ctx.exception.exit_code, 4)

    def test_malformed_policy_denies_mutations(self):
        os.makedirs(self.paths.config_root, exist_ok=True)
        with open(self.paths.policy_file, "w", encoding="utf-8") as fh:
            fh.write("{broken")
        policy = Policy.load(self.paths)
        for key in ("allow_activate", "allow_rollback", "allow_update", "allow_pin"):
            with self.assertRaises(PolicyDenied):
                policy.allow(key)

    def test_policy_file_round_trip(self):
        os.makedirs(self.paths.config_root, exist_ok=True)
        with open(self.paths.policy_file, "w", encoding="utf-8") as fh:
            json.dump({"allow_activate": False, "allowed_sources": ["nix"]}, fh)
        policy = Policy.load(self.paths)
        self.assertFalse(policy.data["allow_activate"])
        self.assertEqual(policy.data["allowed_sources"], ["nix"])
        self.assertTrue(policy.source_allowed("nix"))
        try:
            allowed = policy.source_allowed("pacman")
        except PolicyDenied as exc:
            self.assertEqual(exc.exit_code, 4)
        else:
            self.assertFalse(allowed)


if __name__ == "__main__":
    unittest.main(verbosity=2)