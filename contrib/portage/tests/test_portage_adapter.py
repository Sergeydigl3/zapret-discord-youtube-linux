#!/usr/bin/env python3
"""Tests for the zapret-observer Portage delivery adapter (Observer v1).

Run from the repository root:

    python3 -m unittest discover -s contrib/portage/tests -p 'test_*.py' -v
or:
    python3 contrib/portage/tests/test_portage_adapter.py -v

The tests use an isolated root (ZAPRET_OBSERVER_PORTAGE_ROOT) and never touch
/var/lib/zapret, /var/lib/zapret-observer, /Applications or the host package
database.
"""
from __future__ import annotations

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
ADAPTER_PATH = os.path.join(PORTAGE_DIR, "net-misc", "zapret-observer", "files", "adapter.py")
NOTIFY_PATH = os.path.join(PORTAGE_DIR, "net-misc", "zapret-observer", "files", "notify.sh")
EBUILD_DIR = os.path.join(PORTAGE_DIR, "net-misc", "zapret-observer")

if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
if os.path.dirname(ADAPTER_PATH) not in sys.path:
    sys.path.insert(0, os.path.dirname(ADAPTER_PATH))

import importlib.util


def _load_adapter():
    spec = importlib.util.spec_from_file_location("portage_adapter_under_test", ADAPTER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


adapter_mod = _load_adapter()


def _make_slot(root: Path, version: str, slot: str, *, code=True) -> Path:
    slot_dir = root / "usr" / "libexec" / "zapret-observer" / "portage" / version
    (slot_dir / "core").mkdir(parents=True, exist_ok=True)
    (slot_dir / "cli").mkdir(parents=True, exist_ok=True)
    (slot_dir / "adapter").mkdir(parents=True, exist_ok=True)
    if code:
        (slot_dir / "core" / "adapter.py").write_text("# stub %s\n" % version, encoding="utf-8")
        (slot_dir / "core" / "engine.py").write_text("# engine %s\n" % version, encoding="utf-8")
        (slot_dir / "adapter" / "adapter.py").write_text("# adapter %s\n" % version, encoding="utf-8")
    (slot_dir / "observer").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    meta_dir = root / "usr" / "share" / "zapret-observer" / "portage" / version
    meta_dir.mkdir(parents=True, exist_ok=True)
    (meta_dir / "meta.json").write_text(
        json.dumps({"api": 1, "adapter": "portage", "version": version, "slot": slot, "source": "portage"}),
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
        proc = subprocess.run(
            [sys.executable, ADAPTER_PATH, *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        return proc

    # -- discovery -----------------------------------------------------
    def test_discover_returns_candidate_ref_with_required_fields(self):
        _make_slot(self.root, "1.0.0", "1.0")
        _make_slot(self.root, "2.0.0", "2.0")
        found = self.adapter.discover()
        # discover() returns an exit code and emits; for direct API convenience
        # check via the CLI which emits one JSON object on stdout.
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
        _make_slot(self.root, "1.0.0", "1.0")
        # Incomplete slot (no code) must be ignored.
        bad = self.root / "usr" / "libexec" / "zapret-observer" / "portage" / "9.9.9"
        (bad / "core").mkdir(parents=True)
        (bad / "core" / "adapter.py").write_text("", encoding="utf-8")
        # Symlink slot must be ignored.
        link = self.root / "usr" / "libexec" / "zapret-observer" / "portage" / "8.8.8"
        link.symlink_to(self.root / "usr" / "libexec" / "zapret-observer" / "portage" / "1.0.0")
        proc = self._run_cli("discover")
        data = json.loads(proc.stdout)
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["candidate"]["version"], "1.0.0")

    # -- retain / prepare ----------------------------------------------
    def test_retain_records_claim(self):
        _make_slot(self.root, "2.0.0", "2.0")
        ref = self.adapter._slot_ref("2.0.0")
        retained = self.adapter.retain(ref)
        self.assertEqual(retained.id, "portage-2.0.0")
        claim = self.paths.claims / "2.0.0.claim"
        self.assertTrue(claim.is_file())
        data = json.loads(claim.read_text(encoding="utf-8"))
        self.assertEqual(data["version"], "2.0.0")
        self.assertEqual(data["hash"], ref.hash)

    def test_prepare_returns_launch_ref_with_path_and_entrypoint(self):
        slot_dir = _make_slot(self.root, "2.0.0", "2.0")
        ref = self.adapter._slot_ref("2.0.0")
        proc = self._run_cli("prepare", "--ref-text", "id=portage-2.0.0;source=portage;version=2.0.0;hash=%s;proto=1" % ref.hash)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        launch = data["launch_ref"]
        self.assertEqual(launch["version"], "2.0.0")
        self.assertEqual(launch["launch_path"], str(slot_dir))
        self.assertEqual(launch["entrypoint"], str(slot_dir / "observer"))

    def test_prepare_unknown_candidate_rejected(self):
        proc = self._run_cli("prepare", "--version", "7.7.7")
        self.assertEqual(proc.returncode, adapter_mod.EXIT_REJECTED)

    # -- select / pointer ----------------------------------------------
    def test_select_switches_observer_pointer_atomically(self):
        slot1 = _make_slot(self.root, "1.0.0", "1.0")
        slot2 = _make_slot(self.root, "2.0.0", "2.0")
        # First activation: expected active is empty (none active yet).
        r1 = self.adapter.select(self.adapter._slot_ref("1.0.0"), "")
        self.assertEqual(r1.id, "portage-1.0.0")
        self.assertEqual(os.readlink(self.paths.active_pointer), str(slot1))
        # Second activation requires the current active id.
        r2 = self.adapter.select(self.adapter._slot_ref("2.0.0"), "portage-1.0.0")
        self.assertEqual(r2.id, "portage-2.0.0")
        self.assertEqual(os.readlink(self.paths.active_pointer), str(slot2))
        record = json.loads(self.paths.active_record.read_text(encoding="utf-8"))
        self.assertEqual(record["version"], "2.0.0")

    def test_select_refuses_when_active_changed_since_validation(self):
        _make_slot(self.root, "1.0.0", "1.0")
        _make_slot(self.root, "2.0.0", "2.0")
        self.adapter.select(self.adapter._slot_ref("1.0.0"), "")
        proc = self._run_cli("select", "--version", "2.0.0", "--expected-active", "portage-0.0.1")
        self.assertEqual(proc.returncode, adapter_mod.EXIT_REJECTED)
        self.assertEqual(os.readlink(self.paths.active_pointer),
                         str(self.root / "usr" / "libexec" / "zapret-observer" / "portage" / "1.0.0"))

    def test_repeated_select_is_idempotent(self):
        _make_slot(self.root, "2.0.0", "2.0")
        self.adapter.select(self.adapter._slot_ref("2.0.0"), "")
        again = self.adapter.select(self.adapter._slot_ref("2.0.0"), "portage-2.0.0")
        self.assertEqual(again.id, "portage-2.0.0")

    def test_restore_switches_back_to_previous_slot(self):
        slot1 = _make_slot(self.root, "1.0.0", "1.0")
        slot2 = _make_slot(self.root, "2.0.0", "2.0")
        self.adapter.select(self.adapter._slot_ref("1.0.0"), "")
        self.adapter.select(self.adapter._slot_ref("2.0.0"), "portage-1.0.0")
        proc = self._run_cli("restore", "--previous", "portage-1.0.0")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(os.readlink(self.paths.active_pointer), str(slot1))

    def test_restore_missing_slot_fails_recovery(self):
        proc = self._run_cli("restore", "--previous", "portage-0.0.1")
        self.assertEqual(proc.returncode, adapter_mod.EXIT_RECOVERY)

    def test_release_refuses_active_candidate(self):
        _make_slot(self.root, "2.0.0", "2.0")
        self.adapter.select(self.adapter._slot_ref("2.0.0"), "")
        proc = self._run_cli("release", "--version", "2.0.0")
        self.assertEqual(proc.returncode, adapter_mod.EXIT_POLICY)

    # -- safety invariants ---------------------------------------------
    def test_adapter_never_touches_zapret_state_or_applications(self):
        # Create the protected trees inside the isolated root to prove the
        # adapter leaves them byte-identical.
        protected = [
            self.root / "var" / "lib" / "zapret" / "current",
            self.root / "var" / "lib" / "zapret" / "state" / "journal.jsonl",
            self.root / "Applications" / "zapret" / "nfqws",
        ]
        for path in protected:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("Z1", encoding="utf-8")
        before = {str(p): p.read_bytes() for p in protected}
        _make_slot(self.root, "1.0.0", "1.0")
        _make_slot(self.root, "2.0.0", "2.0")
        self.adapter.retain(self.adapter._slot_ref("2.0.0"))
        self.adapter.prepare(self.adapter._slot_ref("2.0.0"))
        self.adapter.select(self.adapter._slot_ref("2.0.0"), "")
        after = {str(p): p.read_bytes() for p in protected}
        self.assertEqual(before, after)
        # The adapter must not create /var/lib/zapret/current at all.
        self.assertEqual(protected[0].read_text(encoding="utf-8"), "Z1")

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
        _make_slot(self.root, "2.0.0", "2.0")
        ref = self.adapter._slot_ref("2.0.0")
        core = ref.as_core()
        self.assertIsInstance(core, LaunchRef)
        self.assertIsInstance(core.candidate, CandidateRef)
        self.assertEqual(core.candidate.source, "portage")
        self.assertEqual(core.candidate.id, "portage-2.0.0")
        self.assertEqual(ref.to_ref()["digest"], ref.hash)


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

    def test_engine_uses_portage_adapter_to_add_and_activate(self):
        try:
            from observer.core.engine import Observer
            from observer.core.paths import Paths
        except Exception as exc:
            self.skipTest("observer.core not importable: %s" % exc)
        # Observer state store lives in its own isolated root.
        paths = Paths(
            os.path.join(self.tmp, "var-lib-zapret"),
            config_root=os.path.join(self.tmp, "etc-zapret"),
            cache_root=os.path.join(self.tmp, "var-cache-zapret"),
            run_root=os.path.join(self.tmp, "run-zapret"),
        )
        paths.ensure_base()
        # Stage the source descriptor directory the engine reads for `portage`.
        src = Path(paths.sources) / "portage"
        (src / "bin").mkdir(parents=True, exist_ok=True)
        (src / "adapter").mkdir(parents=True, exist_ok=True)
        (src / "bin" / "nfqws").write_text("#!/bin/sh\necho Z2\n", encoding="utf-8")
        (src / "adapter" / "launch").write_text("#!/bin/sh\necho launch\n", encoding="utf-8")
        (src / "strategy.bat").write_text("--filter-tcp=443 --hostlist=lists/base.txt\n", encoding="utf-8")
        # Installed Portage slots (the candidate releases).
        _make_slot(self.root, "1.0.0", "1.0")
        _make_slot(self.root, "2.0.0", "2.0")
        observer = Observer(paths, adapter=self._adapter)
        # discover() -> candidate 2.0.0; add_candidate stages a generation.
        added = observer.add_candidate("portage", "2.0.0")
        self.assertFalse(added.get("already"))
        gen_id = added["id"]
        report = observer.test_candidate(gen_id)
        self.assertTrue(report["ok"], report)
        # Activate: the engine calls adapter.select(ref, current).
        activated = observer.activate(gen_id)
        self.assertEqual(activated["action"], "switched")
        # The observer-current pointer now names the 2.0.0 slot.
        target = os.readlink(self._paths.active_pointer)
        self.assertTrue(target.endswith("/2.0.0"), target)
        # Zapret generations remain under the observer state store and were not
        # touched by the adapter.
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
        # No pointer/state was switched by the notification.
        self.assertFalse((self.state / "observer-current").exists())

    def test_notify_refuses_unsafe_state_dir(self):
        env = dict(self.env)
        env["ZAPRET_OBSERVER_STATE_DIR"] = "relative/path"
        proc = subprocess.run(["bash", NOTIFY_PATH, "install", "2.0.0"], env=env,
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 4)


class EbuildOverlayTest(unittest.TestCase):
    """Static checks and, when host Portage is usable, real metadata evaluation."""

    def test_ebuild_exists_and_slot_is_per_release(self):
        ebuild = Path(EBUILD_DIR) / "zapret-observer-1.0.0.ebuild"
        self.assertTrue(ebuild.is_file())
        text = ebuild.read_text(encoding="utf-8")
        self.assertIn("EAPI=8", text)
        self.assertIn("SLOT=", text)
        self.assertNotIn("SLOT=0", text)
        # install must not switch the active observer pointer: the ebuild body
        # (outside comments) must never write observer-current or /var/lib/zapret.
        code_lines = [l for l in text.splitlines() if l.strip() and not l.lstrip().startswith("#")]
        body = "\n".join(code_lines)
        self.assertNotIn("observer-current", body)
        self.assertNotIn("ln -s", body)
        self.assertNotIn("/var/lib/zapret/current", body)
        self.assertNotIn("systemctl", body)
        self.assertNotIn("doins \"${ROOT}/var", body)
        self.assertIn("notify.sh", text)
        self.assertIn("/usr/libexec/zapret-observer/portage", text)
        # The notifier must be installed where pkg_postinst/pkg_postrm look for it.
        self.assertIn("doexe \"${FILESDIR}/notify.sh\"", text)
        self.assertIn("${EROOT}/usr/libexec/zapret-observer/portage/notify.sh", text)

    def test_overlay_layout(self):
        self.assertTrue((Path(PORTAGE_DIR) / "profiles" / "repo_name").is_file())
        self.assertTrue((Path(PORTAGE_DIR) / "metadata" / "layout.conf").is_file())
        self.assertEqual((Path(PORTAGE_DIR) / "profiles" / "repo_name").read_text(encoding="utf-8").strip(),
                         "zapret-observer")

    def test_real_portage_resolves_slot_when_available(self):
        try:
            import portage  # type: ignore  # noqa: F401
        except Exception as exc:
            self.skipTest("host portage not available: %s" % exc)
        # Only run where the portage module can be imported (Gentoo hosts).
        import tempfile as _tf
        tmp = _tf.mkdtemp(prefix="zapret-portage-meta-")
        try:
            etc = Path(tmp) / "etc" / "portage"
            etc.mkdir(parents=True)
            profile_src = Path("/var/db/repos/gentoo/profiles/default/linux/amd64/23.0")
            if not profile_src.exists():
                self.skipTest("gentoo profile not present")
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
                "import portage\n"
                "db = portage.db['/']['porttree'].dbapi\n"
                "print(','.join(db.cp_list('net-misc/zapret-observer')))\n"
            )
            proc = subprocess.run([sys.executable, "-c", code], env=env,
                                  capture_output=True, text=True, timeout=60)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("net-misc/zapret-observer-1.0.0", proc.stdout)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
