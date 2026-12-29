"""State directory, current/previous pointers and crash recovery.

Owns:
  state/current.json     - last confirmed (active) generation pointer
  state/previous.json    - reserved rollback generation pointer
  state/history.json     - switch reasons for ``observer history``
  state/journal.jsonl    - append-only transaction log
  state/history.jsonl    - alias-free; history reads the journal events
  state/transaction.json - crash marker around the symlink switch

The compatibility symlinks ``current`` and ``previous`` live directly in the
state root and point at ``generations/<id>``.
"""

from __future__ import annotations

import json
import os

from .errors import InvalidRequest, OpBusy, RecoveryFailed
from .generations import Generation, GenerationStore, normalize_gen_id
from .lock import Journal, StateLock
from .tx import Transaction
from .util import atomic_write_text, fsync_dir, pretty, utcnow


def _read_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


class StateStore:
    def __init__(self, paths, *, lock_timeout=5.0, blocking_lock=False):
        self.paths = paths
        self.journal = Journal(paths.journal)
        self.tx = Transaction(paths.transaction)
        self.generations = GenerationStore(paths, self.journal)
        self._lock = StateLock(paths.lock, blocking=blocking_lock, timeout=lock_timeout)

    # -- locking ---------------------------------------------------------
    def lock(self):
        return self._lock

    # -- pointer files ---------------------------------------------------
    @property
    def current_file(self):
        return self.paths.state_file("current.json")

    @property
    def previous_file(self):
        return self.paths.state_file("previous.json")

    def read_current(self):
        data = _read_json(self.current_file)
        if not isinstance(data, dict) and os.path.lexists(self.paths.current):
            # Fall back to the symlink if the JSON pointer is missing.
            target = os.readlink(self.paths.current)
            data = {"id": os.path.basename(target.rstrip("/")), "confirmed": True}
        if not isinstance(data, dict):
            return None
        return data

    def read_previous(self):
        data = _read_json(self.previous_file)
        if not isinstance(data, dict) and os.path.lexists(self.paths.previous):
            target = os.readlink(self.paths.previous)
            data = {"id": os.path.basename(target.rstrip("/"))}
        if not isinstance(data, dict):
            return None
        return data

    def active_id(self):
        data = self.read_current()
        return data.get("id") if data else None

    def previous_id(self):
        data = self.read_previous()
        return data.get("id") if data else None

    # -- atomic symlink switch -------------------------------------------
    def _set_link(self, link_path, gen_id):
        target = "generations/" + gen_id
        directory = os.path.dirname(link_path) or "."
        temp = os.path.join(directory, ".%s.tmp-%s" % (os.path.basename(link_path), os.urandom(4).hex()))
        try:
            os.symlink(target, temp)
        except FileExistsError:
            os.unlink(temp)
            os.symlink(target, temp)
        os.replace(temp, link_path)
        fsync_dir(directory)

    def _write_pointers(self, current_id, previous_id, *, confirmed=True):
        if current_id is not None:
            self._set_link(self.paths.current, current_id)
            atomic_write_text(
                self.current_file,
                pretty({"id": current_id, "confirmed": confirmed, "updated_at": utcnow()}),
            )
        if previous_id is not None:
            self._set_link(self.paths.previous, previous_id)
            atomic_write_text(
                self.previous_file,
                pretty({"id": previous_id, "updated_at": utcnow()}),
            )

    def _remove_pointers(self, remove_current=False):
        if remove_current:
            for path in (self.paths.current, self.current_file):
                try:
                    os.unlink(path)
                except FileNotFoundError:
                    pass
        for path in (self.paths.previous, self.previous_file):
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass

    def _require_generation(self, gen_id):
        gen = self.generations.get(gen_id)
        gen.require_valid()
        return gen

    def switch_current(self, new_id, *, expected_active=None, reason="activate",
                       previous_id=None, mode="switch"):
        """Atomically point ``current`` at *new_id*.

        *expected_active* is checked while holding the lock: if the active
        generation changed after the caller validated *new_id*, the switch is
        refused. The transaction marker is written before the symlink and
        removed after the pointers are durable; a crash in between is
        replayed by :meth:`recover`.
        """
        new_id = normalize_gen_id(new_id)
        with self._lock:
            current = self.active_id()
            if expected_active is not None and current != expected_active:
                raise OpBusy(
                    "active generation changed: expected %s, found %s" % (expected_active, current),
                    reason="active_changed",
                )
            gen = self._require_generation(new_id)
            if current == new_id and mode == "switch":
                return gen
            if previous_id is None:
                if mode == "rollback":
                    previous_id = None  # caller decides what becomes previous
                elif current is not None and current != new_id:
                    previous_id = current
            self.tx.write(
                kind="switch",
                new=new_id,
                old=current,
                previous=previous_id,
                expected_active=expected_active,
                reason=reason,
                started_at=utcnow(),
            )
            self.journal.append(
                "transaction.begin",
                kind="switch",
                new=new_id,
                old=current,
                expected_active=expected_active,
                reason=reason,
            )
            try:
                self._write_pointers(new_id, previous_id, confirmed=True)
            except BaseException:
                self._restore_after_failed_switch(current)
                raise
            self.tx.clear()
            self.journal.append("transaction.commit", kind="switch", new=new_id, old=current,
                                previous=previous_id, reason=reason)
            self._record_history("switch", current, new_id, reason)
            return gen

    def _restore_after_failed_switch(self, old_id):
        """Best effort undo when writing the new pointers failed."""
        try:
            if old_id is not None:
                self._set_link(self.paths.current, old_id)
                atomic_write_text(
                    self.current_file,
                    pretty({"id": old_id, "confirmed": True, "updated_at": utcnow()}),
                )
            else:
                self._remove_pointers(remove_current=True)
            self.tx.clear()
        except OSError:
            pass

    def record_confirmation(self, gen_id, *, reason="confirmed"):
        gen_id = normalize_gen_id(gen_id)
        with self._lock:
            current = self.active_id()
            if current != gen_id:
                raise InvalidRequest("generation %s is not active" % gen_id, reason="not_active")
            atomic_write_text(
                self.current_file,
                pretty({"id": gen_id, "confirmed": True, "updated_at": utcnow(), "reason": reason}),
            )
            self.journal.append("generation.confirmed", generation=gen_id, reason=reason)
            self._record_history("confirm", gen_id, gen_id, reason)

    def rollback(self, *, reason="rollback"):
        """Switch ``current`` back to the reserved previous generation.

        Observer and OS are untouched; only the zapret generation pointer
        moves. The demoted generation becomes the new previous so a second
        rollback can return to it.
        """
        with self._lock:
            previous = self.previous_id()
            if not previous:
                raise RecoveryFailed("no previous generation is reserved", reason="no_previous")
            gen = self.generations.get(previous)
            problems = gen.verify()
            if problems:
                raise RecoveryFailed(
                    "previous generation %s is damaged: %s" % (previous, "; ".join(problems[:3])),
                    reason="previous_corrupt",
                )
            current = self.active_id()
            self.tx.write(
                kind="rollback",
                new=previous,
                old=current,
                previous=current,
                reason=reason,
                started_at=utcnow(),
            )
            self.journal.append("transaction.begin", kind="rollback", new=previous, old=current, reason=reason)
            try:
                self._write_pointers(previous, current, confirmed=True)
            except BaseException:
                self._restore_after_failed_switch(current)
                raise
            self.tx.clear()
            self.journal.append("transaction.commit", kind="rollback", new=previous, old=current, reason=reason)
            self._record_history("rollback", current, previous, reason)
            return gen

    def recover(self):
        """Replay an interrupted transaction after a crash or power loss.

        If the marker exists, the generation pointers are re-derived from the
        last committed state recorded in the journal. Returns a dict describing
        what happened so ``status`` and ``health`` can report it.
        """
        report = {"recovered": False, "action": None, "generation": None}
        try:
            marker = self.tx.read()
        except RecoveryFailed as exc:
            report.update({"recovered": True, "action": "corrupt_marker", "detail": exc.message})
            return report
        if marker is None:
            return report
        kind = marker.get("kind")
        new_id = marker.get("new")
        old_id = marker.get("old")
        try:
            if kind == "rollback":
                # An interrupted rollback: if the link already moved, finish
                # the rollback; otherwise abort and stay on the old generation.
                current = self.active_id()
                old_ok = old_id and self.generations.exists(old_id) and not self.generations.get(old_id).verify()
                if current == new_id and new_id:
                    self._write_pointers(new_id, old_id, confirmed=True)
                    report.update({"recovered": True, "action": "completed_rollback", "generation": new_id})
                elif old_ok:
                    self._write_pointers(old_id, new_id, confirmed=True)
                    report.update({"recovered": True, "action": "aborted_rollback", "generation": old_id})
                else:
                    raise RecoveryFailed("cannot recover interrupted rollback", reason="recovery_failed")
            else:
                # An interrupted switch: if current already points at the new
                # generation it is complete once its content is intact.
                # Otherwise the switch had not happened; stay on old.
                current = self.active_id()
                new_ok = new_id and self.generations.exists(new_id) and not self.generations.get(new_id).verify()
                old_ok = old_id and self.generations.exists(old_id) and not self.generations.get(old_id).verify()
                if current == new_id and new_ok:
                    self._write_pointers(new_id, old_id, confirmed=True)
                    report.update({"recovered": True, "action": "completed_switch", "generation": new_id})
                elif old_ok:
                    self._write_pointers(old_id, None, confirmed=True)
                    report.update({"recovered": True, "action": "restored_old", "generation": old_id})
                elif new_ok:
                    self._write_pointers(new_id, old_id, confirmed=True)
                    report.update({"recovered": True, "action": "completed_switch", "generation": new_id})
                else:
                    raise RecoveryFailed("cannot recover interrupted transaction", reason="recovery_failed")
            self.tx.clear()
            self.journal.append("transaction.recovered", **report)
            self._record_history("recover", old_id, report.get("generation"), report.get("action") or "")
        except RecoveryFailed:
            self.journal.append("transaction.recovery_failed", marker=kind, new=new_id, old=old_id)
            raise
        return report

    # -- history ---------------------------------------------------------
    @property
    def history_file(self):
        return self.paths.history

    def _read_history(self):
        data = _read_json(self.history_file, [])
        return data if isinstance(data, list) else []

    def _record_history(self, action, old, new, reason):
        entries = self._read_history()
        entries.append({
            "ts": utcnow(),
            "action": action,
            "old": old,
            "new": new,
            "reason": reason,
        })
        atomic_write_text(self.history_file, pretty(entries))

    def history(self, limit=50):
        entries = self._read_history()
        if limit is not None:
            entries = entries[-limit:]
        return list(entries)

    # -- snapshot for status ---------------------------------------------
    def snapshot(self):
        current = self.read_current()
        previous = self.read_previous()
        return {
            "current": current.get("id") if current else None,
            "confirmed": current.get("id") if current and current.get("confirmed", True) else None,
            "previous": previous.get("id") if previous else None,
        }
