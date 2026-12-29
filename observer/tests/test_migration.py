"""Tests for the safe trial migration (observer.core.migration).

Run:  python3 -m unittest observer.tests.test_migration -v
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import sys
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from observer.core.errors import InvalidRequest, RecoveryFailed
from observer.core.migration import (
    LEGACY_USER_LIST_FILES,
    export_migration,
    plan_migration,
)


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def _snapshot(root):
    """Content + link + mode snapshot used to prove the source stayed untouched."""
    state = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in dirnames:
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root)
            if os.path.islink(full):
                state[rel] = ("link", os.readlink(full))
            else:
                state[rel] = ("dir", stat.S_IMODE(os.lstat(full).st_mode))
        for name in filenames:
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root)
            if os.path.islink(full):
                state[rel] = ("link", os.readlink(full))
            else:
                with open(full, "rb") as fh:
                    state[rel] = ("file", fh.read(), stat.S_IMODE(os.lstat(full).st_mode))
    return state


class MigrationTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="observer-migration-")
        self.source = os.path.join(self.tmp, "Applications", "zapret")
        self._make_source(self.source)
        self._old_env = dict(os.environ)
        os.environ["OBSERVER_NO_SERVICE"] = "1"

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._old_env)
        shutil.rmtree(self.tmp, ignore_errors=True)
        super().tearDown()

    def _make_source(self, root):
        _write(os.path.join(root, "conf.env"),
               "# legacy config\n"
               "interface=eth0\n"
               "gamefiltertcp=true\n"
               "gamefilterudp=false\n"
               "strategy=general.bat\n"
               "firewall_backend=nftables\n")
        _write(os.path.join(root, "custom-strategies", "general.bat"),
               "--filter-tcp=80,443,%GameFilterTCP% --new\n")
        _write(os.path.join(root, "custom-strategies", "general_nix1.bat"),
               "--filter-udp=443 --new\n")
        _write(os.path.join(root, "zapret-latest", "general.bat"),
               "--filter-tcp=443 --new\n")
        _write(os.path.join(root, "zapret-latest", "lists", "list-general.txt"),
               "youtube.com\n")
        for name in LEGACY_USER_LIST_FILES:
            _write(os.path.join(root, "user-lists", name), "youtube.com\n# manual note\n")
        _write(os.path.join(root, "etc", "systemd", "system", "zapret_discord_youtube.service"),
               "[Service]\nExecStart=/usr/bin/env bash /Applications/zapret/service.sh daemon\n")


class PlanMigrationTests(MigrationTestCase):
    def test_plan_parses_config_without_executing_shell(self):
        # A command substitution in the config must not run and must not become
        # an accepted value.
        marker = os.path.join(self.tmp, "pwned")
        _write(os.path.join(self.source, "conf.env"),
               "interface=eth0\n"
               "gamefiltertcp=true\n"
               "gamefilterudp=false\n"
               "strategy=$(touch %s)\n" % marker)
        plan = plan_migration(self.source)
        self.assertFalse(os.path.exists(marker), "conf.env was executed")
        # Invalid strategy value is a problem, and the raw value is not accepted.
        self.assertTrue(any("invalid strategy" in item for item in plan["problems"]))
        self.assertEqual(plan["conf"]["values"].get("strategy"), "$(touch %s)" % marker)

    def test_plan_rejects_duplicate_and_unknown_keys(self):
        _write(os.path.join(self.source, "conf.env"),
               "interface=eth0\n"
               "interface=eth1\n"
               "gamefiltertcp=true\n"
               "gamefilterudp=false\n"
               "strategy=general.bat\n"
               "PATH=/tmp\n")
        plan = plan_migration(self.source)
        self.assertFalse(plan["ok"])
        self.assertTrue(any("duplicate key: interface" in item for item in plan["problems"]))
        self.assertEqual(plan["config"]["interface"], "eth0")

    def test_plan_reports_unknown_strategy_and_strategy_markers(self):
        _write(os.path.join(self.source, "conf.env"),
               "interface=eth0\n"
               "gamefiltertcp=true\n"
               "gamefilterudp=true\n"
               "strategy=missing.bat\n")
        plan = plan_migration(self.source)
        self.assertTrue(any("configured strategy file is absent" in w for w in plan["warnings"]))
        self.assertIsNone(plan["selected_strategy"])
        self.assertTrue(plan["gamefilter"]["strategy_has_gamefilter"] is False)

    def test_plan_does_not_follow_symlink_outside_source(self):
        outside = os.path.join(self.tmp, "outside")
        os.makedirs(outside)
        with open(os.path.join(outside, "secret.bat"), "w", encoding="utf-8") as fh:
            fh.write("--evil\n")
        os.symlink(outside, os.path.join(self.source, "custom-strategies", "evil-dir"))
        plan = plan_migration(self.source)
        self.assertNotIn("secret.bat", {e["name"] for e in plan["strategies"]})

    def test_plan_returns_json_serialisable_dict(self):
        plan = plan_migration(self.source)
        self.assertEqual(plan["api"], 1)
        self.assertTrue(plan["ok"], plan["problems"])
        self.assertTrue(plan["read_only"])
        self.assertFalse(plan["executed"])
        json.dumps(plan)
        self.assertEqual(plan["config"], {
            "interface": "eth0",
            "gamefiltertcp": True,
            "gamefilterudp": False,
            "strategy": "general.bat",
            "firewall_backend": "nftables",
        })
        self.assertEqual(plan["selected_strategy"]["name"], "general.bat")
        self.assertEqual(plan["selected_strategy"]["folder"], "custom-strategies")
        self.assertTrue(plan["selected_strategy"]["gamefilter"])
        names = {entry["name"] for entry in plan["lists"]}
        self.assertEqual(names, set(LEGACY_USER_LIST_FILES))
        # Base lists are not copied as user lists.
        self.assertNotIn("list-general.txt", names)
        self.assertEqual(plan["service"]["backend"], "systemd")
        self.assertIn("service.sh daemon", plan["service"]["exec_start"])

    def test_plan_reports_missing_config_and_required_fields(self):
        empty = os.path.join(self.tmp, "empty")
        os.makedirs(empty)
        plan = plan_migration(empty)
        self.assertFalse(plan["ok"])
        self.assertTrue(any("conf.env is missing" in item for item in plan["problems"]))
        _write(os.path.join(empty, "conf.env"), "interface=eth0\n")
        plan = plan_migration(empty)
        self.assertFalse(plan["ok"])
        self.assertTrue(any("missing required field: gamefiltertcp" in item for item in plan["problems"]))
        self.assertTrue(any("missing required field: strategy" in item for item in plan["problems"]))

    def test_plan_rejects_symlinked_config_and_source(self):
        link_source = os.path.join(self.tmp, "linked-source")
        os.symlink(self.source, link_source)
        with self.assertRaises(InvalidRequest) as ctx:
            plan_migration(link_source)
        self.assertEqual(ctx.exception.reason, "symlink_rejected")

        real = os.path.join(self.tmp, "real.conf")
        _write(real, "interface=eth0\n")
        bad = os.path.join(self.tmp, "bad-source")
        os.makedirs(bad)
        os.symlink(real, os.path.join(bad, "conf.env"))
        with self.assertRaises(InvalidRequest) as ctx:
            plan_migration(bad)
        self.assertEqual(ctx.exception.reason, "symlink_rejected")

    def test_plan_rejects_symlinked_list_and_strategy(self):
        outside = os.path.join(self.tmp, "outside.txt")
        _write(outside, "evil.example\n")
        os.unlink(os.path.join(self.source, "user-lists", "list-general-user.txt"))
        os.symlink(outside, os.path.join(self.source, "user-lists", "list-general-user.txt"))
        plan = plan_migration(self.source)
        self.assertTrue(plan["ok"])
        self.assertTrue(any("skipped symlinked user list" in w for w in plan["warnings"]))
        self.assertNotIn("list-general-user.txt", {e["name"] for e in plan["lists"]})

        os.symlink(outside, os.path.join(self.source, "custom-strategies", "evil.bat"))
        plan = plan_migration(self.source)
        self.assertTrue(any("skipped symlinked strategy" in w for w in plan["warnings"]))
        self.assertNotIn("evil.bat", {e["name"] for e in plan["strategies"]})

    def test_plan_rejects_symlinked_directory_in_tree(self):
        real_dir = os.path.join(self.tmp, "elsewhere")
        os.makedirs(real_dir)
        shutil.rmtree(os.path.join(self.source, "user-lists"))
        os.symlink(real_dir, os.path.join(self.source, "user-lists"))
        plan = plan_migration(self.source)
        self.assertTrue(any("user-lists is a symlink" in w for w in plan["warnings"]))
        self.assertEqual(plan["lists"], [])

    def test_plan_rejects_hardlinked_config(self):
        link = os.path.join(self.tmp, "other-link.conf")
        os.link(os.path.join(self.source, "conf.env"), link)
        with self.assertRaises(InvalidRequest) as ctx:
            plan_migration(self.source)
        self.assertEqual(ctx.exception.reason, "hardlink_rejected")

    def test_plan_rejects_fifo_config(self):
        os.unlink(os.path.join(self.source, "conf.env"))
        os.mkfifo(os.path.join(self.source, "conf.env"))
        with self.assertRaises(InvalidRequest) as ctx:
            plan_migration(self.source)
        self.assertEqual(ctx.exception.reason, "unsafe_source_path")

    def test_plan_does_not_modify_source(self):
        before = _snapshot(self.source)
        plan_migration(self.source)
        self.assertEqual(before, _snapshot(self.source))

    def test_plan_ignores_unknown_keys(self):
        with open(os.path.join(self.source, "conf.env"), "a", encoding="utf-8") as fh:
            fh.write("PATH=/tmp\n")
        plan = plan_migration(self.source)
        self.assertEqual(plan["conf"]["ignored_keys"][0]["key"], "PATH")
        self.assertNotIn("PATH", plan["conf"]["values"])


class ExportMigrationTests(MigrationTestCase):
    def test_export_writes_new_directory_and_leaves_source_untouched(self):
        before = _snapshot(self.source)
        dest = os.path.join(self.tmp, "export")
        result = export_migration(self.source, dest)
        self.assertTrue(result["ok"])
        self.assertTrue(result["read_only"])
        self.assertEqual(result["destination"], os.path.abspath(dest))
        self.assertEqual(before, _snapshot(self.source))
        json.dumps(result)
        self.assertTrue(os.path.isfile(os.path.join(dest, "manifest.json")))
        self.assertTrue(os.path.isfile(os.path.join(dest, "config", "config.json")))
        self.assertTrue(os.path.isfile(os.path.join(dest, "report", "migration.json")))
        self.assertTrue(os.path.isfile(os.path.join(dest, "service", "legacy-systemd.unit")))
        for name in LEGACY_USER_LIST_FILES:
            self.assertTrue(os.path.isfile(os.path.join(dest, "user-lists", name)))
        self.assertTrue(os.path.isfile(os.path.join(dest, "custom-strategies", "general.bat")))
        # Base lists are intentionally not copied.
        self.assertFalse(os.path.exists(os.path.join(dest, "zapret-latest", "lists", "list-general.txt")))
        with open(os.path.join(dest, "config", "config.json"), encoding="utf-8") as fh:
            config = json.load(fh)
        self.assertEqual(config["config"]["interface"], "eth0")
        self.assertTrue(config["config"]["gamefiltertcp"])
        self.assertFalse(config["config"]["gamefilterudp"])
        self.assertEqual(config["gamefilter"]["legacy_fields"]["gamefiltertcp"], True)
        self.assertEqual(config["gamefilter"]["new_fields"]["ports_tcp"], "1024-65535")
        self.assertEqual(config["gamefilter"]["new_fields"]["ports_udp"], "12")
        with open(os.path.join(dest, "manifest.json"), encoding="utf-8") as fh:
            manifest = json.load(fh)
        self.assertEqual(manifest["kind"], "legacy-migration-export")
        self.assertTrue(manifest["files"])
        for entry in manifest["files"]:
            self.assertTrue(os.path.isfile(os.path.join(dest, entry["path"])), entry["path"])
        with open(os.path.join(dest, "manifest.json"), "rb") as fh:
            manifest_bytes = fh.read()
        import hashlib
        self.assertEqual(result["manifest"]["sha256"], hashlib.sha256(manifest_bytes).hexdigest())

    def test_export_refuses_non_empty_destination(self):
        dest = os.path.join(self.tmp, "export")
        os.makedirs(dest)
        _write(os.path.join(dest, "keep.txt"), "keep\n")
        with self.assertRaises(InvalidRequest) as ctx:
            export_migration(self.source, dest)
        self.assertEqual(ctx.exception.reason, "destination_not_empty")
        self.assertTrue(os.path.isfile(os.path.join(dest, "keep.txt")))

    def test_export_refuses_destination_inside_source(self):
        dest = os.path.join(self.source, "export")
        with self.assertRaises(InvalidRequest) as ctx:
            export_migration(self.source, dest)
        self.assertEqual(ctx.exception.reason, "destination_inside_source")
        self.assertFalse(os.path.exists(dest))

    def test_export_refuses_symlink_destination(self):
        real = os.path.join(self.tmp, "real-dest")
        os.makedirs(real)
        dest = os.path.join(self.tmp, "link-dest")
        os.symlink(real, dest)
        with self.assertRaises(InvalidRequest) as ctx:
            export_migration(self.source, dest)
        self.assertEqual(ctx.exception.reason, "symlink_rejected")
        self.assertEqual(os.listdir(real), [])

    def test_export_refuses_plan_with_problems(self):
        os.unlink(os.path.join(self.source, "conf.env"))
        dest = os.path.join(self.tmp, "export")
        with self.assertRaises(InvalidRequest) as ctx:
            export_migration(self.source, dest)
        self.assertEqual(ctx.exception.reason, "migration_plan_invalid")
        self.assertFalse(os.path.exists(dest))
        self.assertFalse(any(name.startswith(".migration-export-") for name in os.listdir(self.tmp)))

    def test_export_cleans_staging_on_failure(self):
        dest = os.path.join(self.tmp, "export")
        # Make a strategy unreadable after planning so the copy phase fails.
        plan = plan_migration(self.source)
        strategy = os.path.join(self.source, plan["selected_strategy"]["relative_path"])
        os.chmod(strategy, 0o000)
        try:
            with self.assertRaises((InvalidRequest, OSError, RecoveryFailed)):
                export_migration(self.source, dest)
        finally:
            os.chmod(strategy, 0o644)
        self.assertFalse(os.path.exists(dest))
        self.assertFalse(any(name.startswith(".migration-export-") for name in os.listdir(self.tmp)))

    def test_export_into_existing_empty_directory(self):
        dest = os.path.join(self.tmp, "export")
        os.makedirs(dest)
        result = export_migration(self.source, dest)
        self.assertTrue(result["ok"])
        self.assertTrue(os.path.isfile(os.path.join(dest, "manifest.json")))

    def test_export_is_isolated_and_repeatable(self):
        first = export_migration(self.source, os.path.join(self.tmp, "export-1"))
        second = export_migration(self.source, os.path.join(self.tmp, "export-2"))
        self.assertEqual(first["manifest"]["sha256"], second["manifest"]["sha256"])

    def test_export_survives_missing_service_definition(self):
        shutil.rmtree(os.path.join(self.source, "etc"))
        result = export_migration(self.source, os.path.join(self.tmp, "export"))
        self.assertTrue(result["ok"])
        self.assertTrue(any("legacy service definition was not found" in w for w in result["warnings"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
