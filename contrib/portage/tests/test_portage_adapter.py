#!/usr/bin/env python3
"""Tests for the zapret-observer Portage delivery adapter (Observer v1).

Run from the repository root:

    python3 -m unittest discover -s contrib/portage/tests -p 'test_*.py' -v
or:
    python3 contrib/portage/tests/test_portage_adapter.py -v

The tests use an isolated root (ZAPRET_OBSERVER_PORTAGE_ROOT) and never touch
/var/lib/zapret, /var/lib/zapret-observer, /Applications or the host package
database.  The ebuild build test runs `ebuild ... install` in a temporary
ROOT/DESTDIR (no system install, no root).
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PORTAGE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO_ROOT = os.path.dirname(os.path.dirname(PORTAGE_DIR))
EBUILD_DIR = os.path.join(PORTAGE_DIR, "net-misc", "zapret-observer")
FILES_DIR = os.path.join(EBUILD_DIR, "files")
ADAPTER_PATH = os.path.join(FILES_DIR, "adapter.py")
NOTIFY_PATH = os.path.join(FILES_DIR, "notify.sh")

if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
if FILES_DIR not in sys.path:
    sys.path.insert(0, FILES_DIR)


def _load_adapter():
    spec = importlib.util.spec_from_file_location("portage_adapter_under_test", ADAPTER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


adapter_mod = _load_adapter()


def _make_slot(root: Path, version: str, slot: str, *, code=True, complete=True) -> Path:
    """Build a slot exactly like the ebuild image layout for a given version."""
    slot_dir = root / "usr" / "libexec" / "zapret-observer" / "portage" / version
    pkg = slot_dir / "lib" / "observer"
    (pkg / "core").mkdir(parents=True, exist_ok=True)
    (pkg / "cli").mkdir(parents=True, exist_ok=True)
    (slot_dir / "adapter").mkdir(parents=True, exist_ok=True)
    if code:
        (pkg / "__init__.py").write_text("# observer %s\n" % version, encoding="utf-8")
        (pkg / "core" / "__init__.py").write_text("API_VERSION = 1\n", encoding="utf-8")
        (pkg / "core" / "adapter.py").write_text("# stub %s\n" % version, encoding="utf-8")
        (pkg / "core" / "engine.py").write_text("# engine %s\n" % version, encoding="utf-8")
        (pkg / "cli" / "__init__.py").write_text("\n", encoding="utf-8")
        (pkg / "cli" / "main.py").write_text(
            "def main(argv=None):\n    return 0\n", encoding="utf-8")
        (slot_dir / "adapter" / "adapter.py").write_text("# adapter %s\n" % version, encoding="utf-8")
    entry = slot_dir / "observer"
    entry.write_text("#!/usr/bin/env python3\nimport sys\nsys.exit(0)\n", encoding="utf-8")
    entry.chmod(0o755)
    (slot_dir / "SLOT").write_text("%s\n" % slot, encoding="utf-8")
    meta_dir = root / "usr" / "share" / "zapret-observer" / "portage" / version
    meta_dir.mkdir(parents=True, exist_ok=True)
    (meta_dir / "meta.json").write_text(
        json.dumps({"api": 1, "protocol": 1, "adapter": "portage", "version": version,
                    "slot": slot, "slot_dir": str(slot_dir),
                    "entrypoint": str(entry), "source": "portage"}),
        encoding="utf-8",
    )
    return slot_dir


class PortageAdapterTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="zapret-portage-test-"))
        self.root = self.tmp / "root"
        self.env = {
            "HOME": str(self.tmp),
            "ZAPRET_OBSERVER_PORTAGE_ROOT": str(self.root),
            "ZAPRET_OBSERVER_STATE_DIR": str(self.root / "var" / "lib" / "zapret-observer"),
            "ZAPRET_OBSERVER_PORTAGE_SLOT_ROOT": str(self.root / "usr" / "libexec" / "zapret-observer" / "portage"),
            "ZAPRET_OBSERVER_PORTAGE_META_ROOT": str(self.root / "usr" / "share" / "zapret-observer" / "portage"),
            "ZAPRET_OBSERVER_ACTIVE_POINTER": str(self.root / "var" / "lib" / "zapret-observer" / "observer-current"),
            "ZAPRET_OBSERVER_LOCK_TIMEOUT": "2",
        }
        self.paths = adapter_mod.Paths(self.env)
        self.adapter = adapter_mod.Adapter(self.paths)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_cli(self, *args, env_extra=None):
        env = dict(os.environ)
        env.update(self.env)
        env["ZAPRET_OBSERVER_JSON"] = "1"
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            [sys.executable, ADAPTER_PATH, *args],
            env=env, capture_output=True, text=True, timeout=30,
        )

    # -- discovery -----------------------------------------------------
    def test_discover_returns_candidate_ref_with_required_fields(self):
        _make_slot(self.root, "1.0.0", "1.0.0")
        _make_slot(self.root, "2.0.0", "2.0.0")
        proc = self._run_cli("discover")
        self.assertEqual(proc.returncode, adapter_mod.EXIT_OK, proc.stderr)
        data = json.loads(proc.stdout)
        candidate = data["candidate"]
        for key in ("id", "source", "version", "digest", "protocol"):
            self.assertIn(key, candidate)
        self.assertEqual(candidate["version"], "2.0.0")
        self.assertEqual(candidate["source"], "portage")
        self.assertEqual(candidate["id"], "portage-2.0.0")
        self.assertEqual(data["count"], 2)

    def test_discover_without_slots_returns_none(self):
        proc = self._run_cli("discover")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertIsNone(data["candidate"])
        self.assertEqual(data["count"], 0)

    def test_discover_ignores_incomplete_or_symlink_slots(self):
        _make_slot(self.root, "1.0.0", "1.0.0")
        # Incomplete slot (no cli/main.py) must be ignored.
        bad = self.root / "usr" / "libexec" / "zapret-observer" / "portage" / "9.9.9"
        (bad / "lib" / "observer" / "core").mkdir(parents=True)
        (bad / "lib" / "observer" / "core" / "adapter.py").write_text("", encoding="utf-8")
        (bad / "lib" / "observer" / "core" / "engine.py").write_text("", encoding="utf-8")
        (bad / "observer").write_text("#!/bin/sh\n", encoding="utf-8")
        # Symlink slot must be ignored.
        link = self.root / "usr" / "libexec" / "zapret-observer" / "portage" / "8.8.8"
        link.symlink_to(self.root / "usr" / "libexec" / "zapret-observer" / "portage" / "1.0.0")
        proc = self._run_cli("discover")
        data = json.loads(proc.stdout)
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["candidate"]["version"], "1.0.0")

    # -- patch releases get their own SLOT and path ---------------------
    def test_patch_releases_have_distinct_slots_and_paths(self):
        s100 = _make_slot(self.root, "1.0.0", "1.0.0")
        s101 = _make_slot(self.root, "1.0.1", "1.0.1")
        self.assertNotEqual(s100, s101)
        ref100 = self.adapter._slot_ref("1.0.0")
        ref101 = self.adapter._slot_ref("1.0.1")
        self.assertEqual(ref100.slot, "1.0.0")
        self.assertEqual(ref101.slot, "1.0.1")
        self.assertEqual(ref100.path, str(s100))
        self.assertEqual(ref101.path, str(s101))
        # Both patch versions coexist and discover prefers the newest.
        found = self.adapter.discover_one()
        self.assertEqual(found.version, "1.0.1")
        self.assertEqual(len(self.adapter.discover()), 2)
        # Switching between patch slots keeps separate paths and is reversible.
        self.adapter.select(ref100, "")
        self.assertEqual(os.readlink(self.paths.active_pointer), str(s100))
        self.adapter.select(ref101, "portage-1.0.0")
        self.assertEqual(os.readlink(self.paths.active_pointer), str(s101))
        self.adapter.restore(ref100)
        self.assertEqual(os.readlink(self.paths.active_pointer), str(s100))

    # -- retain / prepare ----------------------------------------------
    def test_retain_records_claim(self):
        _make_slot(self.root, "2.0.0", "2.0.0")
        ref = self.adapter._slot_ref("2.0.0")
        retained = self.adapter.retain(ref)
        self.assertEqual(retained.id, "portage-2.0.0")
        claim = self.paths.claims / "2.0.0.claim"
        self.assertTrue(claim.is_file())
        data = json.loads(claim.read_text(encoding="utf-8"))
        self.assertEqual(data["version"], "2.0.0")
        self.assertEqual(data["hash"], ref.hash)

    def test_prepare_returns_launch_ref_with_path_and_entrypoint(self):
        slot_dir = _make_slot(self.root, "2.0.0", "2.0.0")
        ref = self.adapter._slot_ref("2.0.0")
        proc = self._run_cli("prepare", "--ref-text",
                             "id=portage-2.0.0;source=portage;version=2.0.0;hash=%s;proto=1" % ref.hash)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        launch = data["launch_ref"]
        self.assertEqual(launch["version"], "2.0.0")
        self.assertEqual(launch["launch_path"], str(slot_dir))
        self.assertEqual(launch["entrypoint"], str(slot_dir / "observer"))
        self.assertEqual(launch["slot"], "2.0.0")

    def test_prepare_unknown_candidate_rejected(self):
        proc = self._run_cli("prepare", "--version", "7.7.7")
        self.assertEqual(proc.returncode, adapter_mod.EXIT_REJECTED)

    # -- select / pointer ----------------------------------------------
    def test_select_switches_observer_pointer_atomically(self):
        slot1 = _make_slot(self.root, "1.0.0", "1.0.0")
        slot2 = _make_slot(self.root, "2.0.0", "2.0.0")
        r1 = self.adapter.select(self.adapter._slot_ref("1.0.0"), "")
        self.assertEqual(r1.id, "portage-1.0.0")
        self.assertEqual(os.readlink(self.paths.active_pointer), str(slot1))
        r2 = self.adapter.select(self.adapter._slot_ref("2.0.0"), "portage-1.0.0")
        self.assertEqual(r2.id, "portage-2.0.0")
        self.assertEqual(os.readlink(self.paths.active_pointer), str(slot2))
        record = json.loads(self.paths.active_record.read_text(encoding="utf-8"))
        self.assertEqual(record["version"], "2.0.0")

    def test_select_refuses_when_active_changed_since_validation(self):
        _make_slot(self.root, "1.0.0", "1.0.0")
        _make_slot(self.root, "2.0.0", "2.0.0")
        self.adapter.select(self.adapter._slot_ref("1.0.0"), "")
        proc = self._run_cli("select", "--version", "2.0.0", "--expected-active", "portage-0.0.1")
        self.assertEqual(proc.returncode, adapter_mod.EXIT_REJECTED)
        self.assertEqual(os.readlink(self.paths.active_pointer),
                         str(self.root / "usr" / "libexec" / "zapret-observer" / "portage" / "1.0.0"))

    def test_repeated_select_is_idempotent(self):
        _make_slot(self.root, "2.0.0", "2.0.0")
        self.adapter.select(self.adapter._slot_ref("2.0.0"), "")
        again = self.adapter.select(self.adapter._slot_ref("2.0.0"), "portage-2.0.0")
        self.assertEqual(again.id, "portage-2.0.0")

    def test_restore_switches_back_to_previous_slot(self):
        slot1 = _make_slot(self.root, "1.0.0", "1.0.0")
        _make_slot(self.root, "2.0.0", "2.0.0")
        self.adapter.select(self.adapter._slot_ref("1.0.0"), "")
        self.adapter.select(self.adapter._slot_ref("2.0.0"), "portage-1.0.0")
        proc = self._run_cli("restore", "--previous", "portage-1.0.0")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(os.readlink(self.paths.active_pointer), str(slot1))

    def test_restore_missing_slot_fails_recovery(self):
        proc = self._run_cli("restore", "--previous", "portage-0.0.1")
        self.assertEqual(proc.returncode, adapter_mod.EXIT_RECOVERY)

    def test_release_refuses_active_candidate(self):
        _make_slot(self.root, "2.0.0", "2.0.0")
        self.adapter.select(self.adapter._slot_ref("2.0.0"), "")
        proc = self._run_cli("release", "--version", "2.0.0")
        self.assertEqual(proc.returncode, adapter_mod.EXIT_POLICY)

    # -- observer-only delivery ----------------------------------------
    def test_adapter_delivers_only_observer_slot(self):
        """Delivering Observer O2 touches only Observer-owned paths."""
        _make_slot(self.root, "1.0.0", "1.0.0")
        _make_slot(self.root, "2.0.0", "2.0.0")
        self.adapter.retain(self.adapter._slot_ref("2.0.0"))
        self.adapter.prepare(self.adapter._slot_ref("2.0.0"))
        self.adapter.select(self.adapter._slot_ref("2.0.0"), "")
        # Everything the adapter wrote lives under the Observer-owned state dir
        # or is the observer-current pointer.  Nothing zapret-related exists.
        touched = {
            str(self.paths.active_pointer),
            str(self.paths.active_record),
            str(self.paths.claims / "2.0.0.claim"),
        }
        for path in touched:
            self.assertTrue(os.path.lexists(path), path)
        self.assertFalse((self.root / "var" / "lib" / "zapret").exists())
        self.assertFalse((self.root / "Applications").exists())
        # The selected target is the O2 slot, not any zapret generation store.
        self.assertEqual(os.readlink(self.paths.active_pointer),
                         str(self.root / "usr" / "libexec" / "zapret-observer" / "portage" / "2.0.0"))

    def test_unsafe_root_refused(self):
        with self.assertRaises(adapter_mod.AdapterError) as ctx:
            adapter_mod.Paths({"ZAPRET_OBSERVER_PORTAGE_ROOT": "/etc", "HOME": "/home/nobody"})
        self.assertEqual(ctx.exception.code, adapter_mod.EXIT_POLICY)

    # -- core contract interop -----------------------------------------
    def test_adapter_satisfies_canonical_delivery_protocol(self):
        try:
            from observer.core.adapter import DeliveryAdapter, CandidateRef, LaunchRef  # noqa: F401
        except Exception as exc:  # pragma: no cover
            self.skipTest("observer.core not importable: %s" % exc)
        self.assertIsInstance(self.adapter, DeliveryAdapter)
        _make_slot(self.root, "2.0.0", "2.0.0")
        ref = self.adapter._slot_ref("2.0.0")
        core = ref.as_core()
        self.assertIsInstance(core, LaunchRef)
        self.assertIsInstance(core.candidate, CandidateRef)
        self.assertEqual(core.candidate.source, "portage")
        self.assertEqual(core.candidate.id, "portage-2.0.0")
        self.assertEqual(ref.to_ref()["digest"], ref.hash)


class InstalledImageCliTest(unittest.TestCase):
    """The installed image must run the real Observer CLI, not just stubs."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="zapret-portage-image-"))
        self.root = self.tmp / "root"
        self.slot = _make_slot(self.root, "1.0.0", "1.0.0")
        # Replace the stub package with the real observer package tree.
        src_pkg = Path(REPO_ROOT) / "observer"
        if not (src_pkg / "core" / "engine.py").is_file():
            self.skipTest("observer package tree not present")
        shutil.rmtree(self.slot / "lib" / "observer", ignore_errors=True)
        shutil.copytree(src_pkg, self.slot / "lib" / "observer",
                        ignore=shutil.ignore_patterns("__pycache__", "tests", "*.pyc"))
        # Install the real per-slot entry (same content the ebuild installs).
        entry_src = Path(FILES_DIR) / "observer-entry"
        shutil.copy2(entry_src, self.slot / "observer")
        (self.slot / "observer").chmod(0o755)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, *args, env_extra=None):
        env = dict(os.environ)
        env.update({
            "HOME": str(self.tmp),
            "OBSERVER_STATE_ROOT": str(self.tmp / "var-lib-zapret"),
            "OBSERVER_CONFIG_ROOT": str(self.tmp / "etc-zapret"),
            "OBSERVER_CACHE_ROOT": str(self.tmp / "var-cache-zapret"),
            "OBSERVER_RUN_ROOT": str(self.tmp / "run-zapret"),
            "OBSERVER_NO_SERVICE": "1",
        })
        env.pop("PYTHONPATH", None)
        if env_extra:
            env.update(env_extra)
        return subprocess.run([str(self.slot / "observer"), *args], env=env,
                              capture_output=True, text=True, timeout=60)

    def test_entry_version_supports_launcher_self_test(self):
        proc = self._run("--version")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("1.0.0", proc.stdout)

    def test_entry_imports_observer_cli_from_the_slot(self):
        proc = self._run("--help")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("Observer v1", proc.stdout)
        self.assertIn("status", proc.stdout)

    def test_entry_status_json_from_isolated_roots(self):
        proc = self._run("status", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["api"], 1)
        for key in ("adapter", "observer", "zapret", "health", "reason"):
            self.assertIn(key, payload)
        # Running status must not create or modify the zapret store.
        self.assertFalse((self.tmp / "var-lib-zapret" / "current").exists())

    def test_entry_does_not_use_pythonpath_observer(self):
        # Even if PYTHONPATH points at the checkout, the slot must use its own copy.
        proc = self._run("--version", env_extra={"PYTHONPATH": str(REPO_ROOT)})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("1.0.0", proc.stdout)


class EngineIntegrationTest(unittest.TestCase):
    """Wire the real Observer engine to the real Portage adapter."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="zapret-portage-engine-"))
        self.root = self.tmp / "root"
        self.env = {
            "HOME": str(self.tmp),
            "ZAPRET_OBSERVER_PORTAGE_ROOT": str(self.root),
            "ZAPRET_OBSERVER_STATE_DIR": str(self.root / "var" / "lib" / "zapret-observer"),
            "ZAPRET_OBSERVER_PORTAGE_SLOT_ROOT": str(self.root / "usr" / "libexec" / "zapret-observer" / "portage"),
            "ZAPRET_OBSERVER_PORTAGE_META_ROOT": str(self.root / "usr" / "share" / "zapret-observer" / "portage"),
            "ZAPRET_OBSERVER_ACTIVE_POINTER": str(self.root / "var" / "lib" / "zapret-observer" / "observer-current"),
            "ZAPRET_OBSERVER_LOCK_TIMEOUT": "2",
        }
        self._saved = {k: os.environ.get(k) for k in self.env}
        self._saved_no_service = os.environ.get("OBSERVER_NO_SERVICE")
        os.environ.update(self.env)
        os.environ["OBSERVER_NO_SERVICE"] = "1"
        self._paths = adapter_mod.Paths(self.env)
        self._adapter = adapter_mod.Adapter(self._paths)

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        if self._saved_no_service is None:
            os.environ.pop("OBSERVER_NO_SERVICE", None)
        else:
            os.environ["OBSERVER_NO_SERVICE"] = self._saved_no_service
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_engine_adapter_delivery_is_separate_from_zapret_activation(self):
        """Observer delivery (Portage slot) and zapret generation switch are separate cycles."""
        try:
            from observer.core.engine import Observer
            from observer.core.paths import Paths
        except Exception as exc:
            self.skipTest("observer.core not importable: %s" % exc)
        paths = Paths(
            os.path.join(self.tmp, "var-lib-zapret"),
            config_root=os.path.join(self.tmp, "etc-zapret"),
            cache_root=os.path.join(self.tmp, "var-cache-zapret"),
            run_root=os.path.join(self.tmp, "run-zapret"),
        )
        paths.ensure_base()
        src = Path(paths.sources) / "portage"
        (src / "bin").mkdir(parents=True, exist_ok=True)
        (src / "adapter").mkdir(parents=True, exist_ok=True)
        (src / "bin" / "nfqws").write_text("#!/bin/sh\necho Z2\n", encoding="utf-8")
        (src / "adapter" / "launch").write_text("#!/bin/sh\necho launch\n", encoding="utf-8")
        (src / "strategy.bat").write_text("--filter-tcp=443 --hostlist=lists/base.txt\n", encoding="utf-8")
        _make_slot(self.root, "1.0.0", "1.0.0")
        _make_slot(self.root, "2.0.0", "2.0.0")
        observer = Observer(paths, adapter=self._adapter)
        added = observer.add_candidate("portage", "2.0.0")
        self.assertFalse(added.get("already"))
        gen_id = added["id"]
        report = observer.test_candidate(gen_id)
        self.assertTrue(report["ok"], report)
        activated = observer.activate(gen_id)
        self.assertEqual(activated["action"], "switched")
        # Zapret activation must not select the Observer package slot: the
        # observer-current pointer is still absent after a zapret switch.
        self.assertFalse(os.path.lexists(self._paths.active_pointer))
        # Observer delivery is a separate step, driven by the launcher: select()
        # points observer-current at O2 and never touches the zapret generation.
        self._adapter.select(self._adapter._slot_ref("2.0.0"), "")
        target = os.readlink(self._paths.active_pointer)
        self.assertTrue(target.endswith("/2.0.0"), target)
        self.assertEqual(observer.state.active_id(), gen_id)
        self.assertTrue(os.path.isdir(os.path.join(paths.generations, gen_id)))


class NotifyHelperTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="zapret-notify-test-"))
        self.state = self.tmp / "state"
        self.env = dict(os.environ)
        self.env["ZAPRET_OBSERVER_STATE_DIR"] = str(self.state)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_notify_writes_notification_and_no_pointer(self):
        proc = subprocess.run(["bash", NOTIFY_PATH, "install", "2.0.0"], env=self.env,
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        files = list((self.state / "notifications").glob("*.json"))
        self.assertEqual(len(files), 1)
        data = json.loads(files[0].read_text(encoding="utf-8"))
        self.assertEqual(data["reason"], "install")
        self.assertEqual(data["new_version"], "2.0.0")
        self.assertEqual(data["adapter"], "portage")
        self.assertFalse((self.state / "observer-current").exists())

    def test_notify_refuses_unsafe_state_dir(self):
        env = dict(self.env)
        env["ZAPRET_OBSERVER_STATE_DIR"] = "relative/path"
        proc = subprocess.run(["bash", NOTIFY_PATH, "install", "2.0.0"], env=env,
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 4)


class EbuildOverlayTest(unittest.TestCase):
    """Static checks, real Portage metadata, and a build without system install."""

    def _ebuild_text(self):
        return (Path(EBUILD_DIR) / "zapret-observer-1.0.0.ebuild").read_text(encoding="utf-8")

    def _body(self, text):
        return "\n".join(l for l in text.splitlines() if l.strip() and not l.lstrip().startswith("#"))

    def test_ebuild_has_full_version_slot_and_per_slot_paths(self):
        text = self._ebuild_text()
        self.assertIn("EAPI=8", text)
        self.assertIn('SLOT="${PV}"', text)
        self.assertNotIn("SLOT=0", text)
        self.assertNotIn("ver_cut 1-2", text)
        body = self._body(text)
        self.assertNotIn("observer-current", body)
        self.assertNotIn("ln -s", body)
        self.assertNotIn("/var/lib/zapret/current", body)
        self.assertNotIn("systemctl", body)
        self.assertIn("notify.sh", text)
        self.assertIn("/usr/libexec/zapret-observer/portage", text)
        self.assertIn('doexe "${FILESDIR}/notify.sh"', text)
        self.assertIn("${EROOT}/usr/libexec/zapret-observer/portage/notify.sh", text)
        # package is installed as <slot>/lib/observer so the slot entry can import it
        self.assertIn('doins "${S}/__init__.py"', text)
        self.assertIn('doins "${S}/core/"*.py', text)
        self.assertIn('doins "${S}/cli/"*.py', text)

    def test_patch_release_ebuild_exists(self):
        # A patch release is a separate ebuild with its own (full-version) SLOT.
        self.assertTrue((Path(EBUILD_DIR) / "zapret-observer-1.0.1.ebuild").is_file())
        self.assertEqual((Path(EBUILD_DIR) / "zapret-observer-1.0.0.ebuild").read_text(encoding="utf-8"),
                         (Path(EBUILD_DIR) / "zapret-observer-1.0.1.ebuild").read_text(encoding="utf-8"))

    def test_overlay_layout(self):
        self.assertTrue((Path(PORTAGE_DIR) / "profiles" / "repo_name").is_file())
        self.assertTrue((Path(PORTAGE_DIR) / "metadata" / "layout.conf").is_file())
        self.assertEqual((Path(PORTAGE_DIR) / "profiles" / "repo_name").read_text(encoding="utf-8").strip(),
                         "zapret-observer")

    def _enter_portage_env(self):
        import portage  # noqa: F401
        profile_src = Path("/var/db/repos/gentoo/profiles/default/linux/amd64/23.0")
        if not profile_src.exists():
            self.skipTest("gentoo profile not present")

    def test_real_portage_resolves_distinct_slots_for_patch_releases(self):
        try:
            import portage  # noqa: F401
        except Exception as exc:
            self.skipTest("host portage not available: %s" % exc)
        self._enter_portage_env()
        tmp = tempfile.mkdtemp(prefix="zapret-portage-meta-")
        try:
            etc = Path(tmp) / "etc" / "portage"
            etc.mkdir(parents=True)
            profile_src = Path("/var/db/repos/gentoo/profiles/default/linux/amd64/23.0")
            (etc / "make.profile").symlink_to(profile_src)
            (etc / "repos.conf").write_text(
                "[DEFAULT]\nmain-repo = gentoo\n[zapret-observer]\n"
                "location = %s\nmasters = gentoo\nauto-sync = no\n" % PORTAGE_DIR,
                encoding="utf-8",
            )
            env = dict(os.environ)
            env["PORTAGE_CONFIGROOT"] = tmp
            env["PORTAGE_REPOS"] = str(etc / "repos.conf")
            code = (
                "import json, portage\n"
                "db = portage.db['/']['porttree'].dbapi\n"
                "out = {}\n"
                "for cpv in sorted(db.cp_list('net-misc/zapret-observer')):\n"
                "    out[cpv] = db.aux_get(cpv, ['SLOT'])[0]\n"
                "print(json.dumps(out))\n"
            )
            proc = subprocess.run([sys.executable, "-c", code], env=env,
                                  capture_output=True, text=True, timeout=60)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertEqual(data.get("net-misc/zapret-observer-1.0.0"), "1.0.0")
            self.assertEqual(data.get("net-misc/zapret-observer-1.0.1"), "1.0.1")
            self.assertNotEqual(data["net-misc/zapret-observer-1.0.0"],
                                data["net-misc/zapret-observer-1.0.1"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_ebuild_builds_image_in_temp_root_without_system_install(self):
        ebuild_bin = shutil.which("ebuild")
        if not ebuild_bin:
            self.skipTest("ebuild(1) not available")
        profile_src = Path("/var/db/repos/gentoo/profiles/default/linux/amd64/23.0")
        if not profile_src.exists():
            self.skipTest("gentoo profile not present")
        tmp = tempfile.mkdtemp(prefix="zapret-portage-build-")
        try:
            t = Path(tmp)
            (t / "etc" / "portage").mkdir(parents=True)
            (t / "etc" / "portage" / "make.profile").symlink_to(profile_src)
            (t / "etc" / "portage" / "repos.conf").write_text(
                "[DEFAULT]\nmain-repo = gentoo\n[zapret-observer]\n"
                "location = %s\nmasters = gentoo\nauto-sync = no\n" % PORTAGE_DIR,
                encoding="utf-8",
            )
            (t / "root").mkdir()
            (t / "work").mkdir()
            env = dict(os.environ)
            env.update({
                "PORTAGE_CONFIGROOT": str(t),
                "PORTAGE_REPOS": str(t / "etc" / "portage" / "repos.conf"),
                "ROOT": str(t / "root"),
                "PORTAGE_TMPDIR": str(t / "work"),
                "PORTAGE_OVERLAY": PORTAGE_DIR,
                "EPYTHON": "python3",
            })
            proc = subprocess.run(
                [ebuild_bin, "zapret-observer-1.0.0.ebuild", "clean", "unpack", "install"],
                cwd=EBUILD_DIR, env=env, capture_output=True, text=True, timeout=180,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout[-2000:] + proc.stderr[-2000:])
            image = t / "work" / "portage" / "net-misc" / "zapret-observer-1.0.0" / "image"
            slot = image / "usr" / "libexec" / "zapret-observer" / "portage" / "1.0.0"
            self.assertTrue((slot / "observer").is_file(), sorted(image.rglob("*"))[:20])
            self.assertTrue((slot / "lib" / "observer" / "core" / "engine.py").is_file())
            self.assertTrue((slot / "lib" / "observer" / "cli" / "main.py").is_file())
            self.assertTrue((slot / "adapter" / "adapter.py").is_file())
            self.assertEqual((slot / "SLOT").read_text(encoding="utf-8").strip(), "1.0.0")
            meta = image / "usr" / "share" / "zapret-observer" / "portage" / "1.0.0" / "meta.json"
            self.assertTrue(meta.is_file())
            # No zapret/observer pointer is created by the build.
            self.assertFalse((image / "var").exists())
            self.assertFalse((image / "etc").exists())
            # The built entry must import the CLI from the image and pass --version.
            run_env = dict(os.environ)
            run_env.update({"HOME": str(t), "OBSERVER_STATE_ROOT": str(t / "state"),
                            "OBSERVER_NO_SERVICE": "1"})
            run_env.pop("PYTHONPATH", None)
            ver = subprocess.run([str(slot / "observer"), "--version"], env=run_env,
                                 capture_output=True, text=True, timeout=60)
            self.assertEqual(ver.returncode, 0, ver.stderr)
            self.assertIn("1.0.0", ver.stdout)
            hel = subprocess.run([str(slot / "observer"), "--help"], env=run_env,
                                 capture_output=True, text=True, timeout=60)
            self.assertEqual(hel.returncode, 0, hel.stderr)
            self.assertIn("Observer v1", hel.stdout)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
