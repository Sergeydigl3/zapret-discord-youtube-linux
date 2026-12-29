"""Stable Observer launcher helpers.

The launcher owns the Observer slot pointer and trial state. It never changes
the active zapret generation; that remains owned by the Observer state store.
A new Observer candidate is selected only after the launcher can verify its
slot and run its self-test.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess

from . import API_VERSION
from .errors import CandidateRejected, InsufficientData, InvalidRequest, RecoveryFailed
from .paths import Paths
from .util import atomic_write_text, pretty, utcnow


def _read_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if default is None or isinstance(data, type(default)) else default
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def _slot_manifest(path):
    path = os.path.abspath(path)
    for name in ("meta.json", os.path.join("meta", "manifest.json"), "manifest.json"):
        candidate = os.path.join(path, name) if name != "manifest.json" else os.path.join(path, name)
        if os.path.isfile(candidate):
            data = _read_json(candidate, {})
            if isinstance(data, dict):
                return data
    return {}


def _slot_version(path, manifest):
    for key in ("version", "slot", "observer_version"):
        value = manifest.get(key)
        if isinstance(value, str) and value:
            return value
    try:
        return os.path.basename(os.path.realpath(path))
    except OSError:
        return ""


class ObserverLauncher:
    """Launcher-owned state and slot switching; never touches zapret state."""

    def __init__(self, paths=None):
        self.paths = paths if isinstance(paths, Paths) else Paths(paths)

    @property
    def state_root(self):
        return self.paths.observer_state

    def _ensure(self):
        os.makedirs(self.state_root, exist_ok=True)
        os.makedirs(self.paths.notifications, exist_ok=True)
        os.makedirs(self.paths.observer_slots, exist_ok=True)

    def _pointer_target(self):
        try:
            return os.readlink(self.paths.observer_current)
        except OSError:
            return None

    def _active_path(self):
        target = self._pointer_target()
        if not target:
            return None
        if not os.path.isabs(target):
            target = os.path.join(os.path.dirname(self.paths.observer_current), target)
        return os.path.abspath(target)

    def _slots(self):
        if not os.path.isdir(self.paths.observer_slots):
            return []
        slots = []
        for name in sorted(os.listdir(self.paths.observer_slots)):
            path = os.path.join(self.paths.observer_slots, name)
            if os.path.isdir(path):
                manifest = _slot_manifest(path)
                if manifest or os.path.isfile(os.path.join(path, "observer")):
                    slots.append({"id": name, "path": path, "version": _slot_version(path, manifest)})
        return slots

    def _choose_candidate(self, explicit=None):
        slots = self._slots()
        if explicit:
            for slot in slots:
                if explicit in (slot["id"], slot["version"], slot["path"]):
                    return slot
            if os.path.isdir(explicit):
                return {"id": os.path.basename(explicit), "path": os.path.abspath(explicit),
                        "version": _slot_version(explicit, _slot_manifest(explicit))}
            raise InvalidRequest("Observer slot not found: %s" % explicit, reason="slot_not_found")
        if not slots:
            raise InsufficientData("no Observer candidate slot is available", reason="no_observer_candidate")
        return sorted(slots, key=lambda item: (item["version"], item["id"]))[-1]

    def _self_test(self, slot):
        manifest = _slot_manifest(slot["path"])
        protocol = manifest.get("protocol", manifest.get("api"))
        if protocol is not None and str(protocol) not in ("1", str(API_VERSION)):
            return False, "unsupported protocol %s" % protocol
        entry = manifest.get("entrypoint") or os.path.join(slot["path"], "observer")
        if not os.path.isfile(entry):
            return False, "Observer entrypoint missing: %s" % entry
        if not os.access(entry, os.X_OK):
            return False, "Observer entrypoint is not executable"
        try:
            proc = subprocess.run([entry, "--version"], capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError) as exc:
            return False, "self-test failed to start: %s" % exc
        if proc.returncode != 0:
            return False, "self-test exited %s: %s" % (proc.returncode, (proc.stderr or proc.stdout).strip()[:160])
        return True, "ok"

    def _write_state(self, active, previous, slot):
        atomic_write_text(self.paths.observer_self_file, pretty({
            "api": API_VERSION,
            "active": active,
            "previous": previous,
            "slot": slot,
            "updated_at": utcnow(),
        }))

    def self_status(self):
        self._ensure()
        current = self._active_path()
        state = _read_json(self.paths.observer_self_file, {})
        current_manifest = _slot_manifest(current) if current and os.path.isdir(current) else {}
        return {
            "api": API_VERSION,
            "active": state.get("active") if state.get("active") else (os.path.basename(current) if current else None),
            "previous": state.get("previous"),
            "path": current,
            "version": _slot_version(current, current_manifest) if current and os.path.isdir(current) else None,
            "candidate": state.get("candidate"),
            "state_root": self.state_root,
        }

    def self_select(self, candidate):
        self._ensure()
        slot = self._choose_candidate(candidate)
        old_path = self._active_path()
        old_id = os.path.basename(old_path) if old_path else None
        state = _read_json(self.paths.observer_self_file, {})
        if old_id == slot["id"]:
            # Repeated notification for the already active slot is a no-op:
            # no self-test restart, no pointer move, no state rewrite.
            return {"api": API_VERSION, "action": "none", "active": slot["id"],
                    "previous": state.get("previous"), "path": slot["path"],
                    "version": slot["version"], "reason": "already_active"}
        ok, reason = self._self_test(slot)
        if not ok:
            raise CandidateRejected("Observer candidate failed self-test: %s" % reason,
                                    reason="observer_self_test_failed")
        temp = os.path.join(self.state_root, ".observer-current.tmp-%s" % os.urandom(4).hex())
        try:
            os.symlink(os.path.relpath(slot["path"], self.state_root), temp)
        except FileExistsError:
            os.unlink(temp)
            os.symlink(os.path.relpath(slot["path"], self.state_root), temp)
        os.replace(temp, self.paths.observer_current)
        self._write_state(slot["id"], old_id, slot)
        return {"api": API_VERSION, "action": "switched", "active": slot["id"], "previous": old_id,
                "path": slot["path"], "version": slot["version"]}

    def self_rollback(self):
        self._ensure()
        state = _read_json(self.paths.observer_self_file, {})
        previous = state.get("previous")
        if previous:
            slots = self._slots()
            match = next((slot for slot in slots if previous in (slot["id"], slot["version"])), None)
            if match is not None:
                return self.self_select(match["id"])
        raise RecoveryFailed("no previous Observer slot is available", reason="no_previous_observer")

    def self_candidate(self, slot_path, version=""):
        self._ensure()
        slot_path = os.path.abspath(slot_path)
        if not os.path.isdir(slot_path):
            raise InvalidRequest("candidate slot directory not found: %s" % slot_path, reason="slot_not_found")
        name = version or os.path.basename(slot_path)
        target = os.path.join(self.paths.observer_slots, name)
        if os.path.abspath(target) == os.path.abspath(slot_path):
            raise InvalidRequest("candidate slot must not be the live slot", reason="same_slot")
        if os.path.islink(slot_path):
            raise CandidateRejected("candidate slot must be a real directory, not a symlink",
                                    reason="unsafe_candidate")
        if os.path.exists(target):
            shutil.rmtree(target)
        shutil.copytree(slot_path, target, symlinks=False)
        manifest = _slot_manifest(target)
        return {"api": API_VERSION, "candidate": name, "path": target,
                "version": _slot_version(target, manifest)}
