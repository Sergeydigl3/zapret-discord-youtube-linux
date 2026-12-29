"""State directory, current/previous pointers and crash recovery.

Owns:
  state/current.json     - active generation pointer: confirmed or trial
  state/previous.json    - reserved rollback generation pointer (last confirmed)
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
        data.setdefault("confirmed", True)
        data.setdefault("trial", not bool(data.get("confirmed")))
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

    def _write_pointers(self, current_id, previous_id, *, confirmed=True,
                        trial=False, reason=None, previous_confirmed=None):
        if current_id is not None:
            self._set_link(self.paths.current, current_id)
            record = {
                "id": current_id,
                "confirmed": bool(confirmed),
                "trial": bool(trial or not confirmed),
                "updated_at": utcnow(),
            }
            if reason:
                record["reason"] = reason
            if not confirmed:
                record["confirmed_at"] = None
                record["previous_confirmed"] = previous_confirmed
            atomic_write_text(self.current_file, pretty(record))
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
                       previous_id=None, mode="switch", confirmed=True, trial=None,
                       previous_confirmed=None):
        """Atomically point ``current`` at *new_id*.

        With ``confirmed=False`` the new generation becomes the active
        *trial*: it is recorded in ``state/current.json`` as
        ``{"confirmed": false, "trial": true}`` and is NOT promoted to the
        confirmed slot until :meth:`record_confirmation`. The previous
        confirmed generation stays reserved in ``previous``.
        """
        new_id = normalize_gen_id(new_id)
        if trial is None:
            trial = not confirmed
        with self._lock:
            current = self.active_id()
            if expected_active is not None and current != expected_active:
                raise OpBusy(
                    "active generation changed: expected %s, found %s" % (expected_active, current),
                    reason="active_changed",
                )
            gen = self._require_generation(new_id)
            if current == new_id and mode == "switch" and confirmed:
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
                confirmed=bool(confirmed) and not trial,
                started_at=utcnow(),
            )
            self.journal.append(
                "transaction.begin",
                kind="switch",
                new=new_id,
                old=current,
                expected_active=expected_active,
                reason=reason,
                trial=bool(trial),
            )
            try:
                self._write_pointers(new_id, previous_id, confirmed=not trial,
                                     trial=trial, reason=reason,
                                     previous_confirmed=previous_confirmed or previous_id)
            except BaseException:
                self._restore_after_failed_switch(current)
                raise
            self.tx.clear()
            self.journal.append("transaction.commit", kind="switch", new=new_id, old=current,
                                previous=previous_id, reason=reason, trial=bool(trial))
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
        """Promote the active trial generation to the confirmed slot.

        Only the generation currently pointed to by ``current`` can be
        confirmed; a trial that was already rolled back cannot be confirmed.
        """
        gen_id = normalize_gen_id(gen_id)
        with self._lock:
            current = self.active_id()
            if current != gen_id:
                raise InvalidRequest("generation %s is not active" % gen_id, reason="not_active")
            gen = self.generations.get(gen_id)
            problems = gen.verify()
            if problems:
                raise InvalidRequest(
                    "active generation %s failed verification" % gen_id,
                    reason="integrity_error",
                )
            atomic_write_text(
                self.current_file,
                pretty({
                    "id": gen_id,
                    "confirmed": True,
                    "trial": False,
                    "updated_at": utcnow(),
                    "confirmed_at": utcnow(),
                    "reason": reason,
                }),
            )
            self.journal.append("generation.confirmed", generation=gen_id, reason=reason)
            self._record_history("confirm", gen_id, gen_id, reason)
        return gen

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

    # -- trial helpers ---------------------------------------------------
    def is_confirmed(self, gen_id=None):
        """True when the active generation is in the confirmed slot."""
        current = self.read_current()
        if not current:
            return False
        if gen_id is not None and current.get("id") != gen_id:
            return False
        return bool(current.get("confirmed", True)) and not bool(current.get("trial", False))

    def pending_id(self):
        """Id of the active *trial* (unconfirmed) generation, or None."""
        current = self.read_current()
        if not current:
            return None
        if current.get("trial") or not current.get("confirmed", True):
            return current.get("id")
        return None

    def confirmed_id(self):
        """Id of the last confirmed generation (current if confirmed, else previous)."""
        current = self.read_current()
        if current and current.get("confirmed", True) and not current.get("trial"):
            return current.get("id")
        previous = self.read_previous()
        if previous:
            return previous.get("id")
        if current:
            return current.get("previous_confirmed") or current.get("previous")
        return None

    def confirm_current(self, reason="confirmed"):
        gen_id = self.active_id()
        if not gen_id:
            raise RecoveryFailed("no active generation to confirm", reason="no_active")
        self.record_confirmation(gen_id, reason=reason)
        return gen_id

    def abort_trial(self, reason="trial_failed"):
        """Return the pointer to the last confirmed generation without promoting the trial."""
        with self._lock:
            current = self.read_current()
            if not current or not (current.get("trial") or not current.get("confirmed", True)):
                raise InvalidRequest("there is no active trial generation", reason="no_trial")
            trial_id = current.get("id")
            target = current.get("previous_confirmed") or current.get("previous")
            if not target:
                previous = self.read_previous()
                target = previous.get("id") if previous else None
            if not target:
                self._remove_pointers(remove_current=True)
                self.journal.append("trial.aborted", trial=trial_id, restored=None, reason=reason)
                self._record_history("abort_trial", trial_id, None, reason)
                return None
            gen = self.generations.get(target)
            problems = gen.verify()
            if problems:
                raise RecoveryFailed(
                    "cannot abort trial: confirmed generation %s is damaged: %s"
                    % (target, "; ".join(problems[:3])),
                    reason="previous_corrupt",
                )
            self.tx.write(kind="abort_trial", new=target, old=trial_id, previous=trial_id,
                          reason=reason, started_at=utcnow())
            self.journal.append("transaction.begin", kind="abort_trial", new=target, old=trial_id,
                                reason=reason)
            self._write_pointers(target, trial_id, confirmed=True, reason=reason)
            self.tx.clear()
            self.journal.append("transaction.commit", kind="abort_trial", new=target, old=trial_id,
                                reason=reason)
            self.journal.append("trial.aborted", trial=trial_id, restored=target, reason=reason)
            self._record_history("abort_trial", trial_id, target, reason)
            return target

    def recover(self, *, dry_run=False, revert_trial=True):
        """Replay an interrupted transaction or revert an unconfirmed trial.

        ``revert_trial=False`` leaves a live trial alone (no transaction
        marker): mutating engine operations call recovery that way so a
        trial being confirmed or aborted is not reverted under their feet.
        Cold start / explicit recovery keeps the default ``True``.

        With ``dry_run=True`` nothing is written: the method only reports
        what would happen. This is what ``status`` uses so a read never
        mutates the state store.

        Semantics:
          * a leftover transaction marker means the process died inside a
            switch/rollback; the switch is completed only when the link
            already moved and the new generation is intact, otherwise the last
            confirmed generation is restored;
          * an active *trial* generation (``confirmed=false``) that is not
            confirmed before a crash is always reverted to the previous
            confirmed generation.
        """
        report = {"recovered": False, "action": None, "generation": None, "dry_run": bool(dry_run)}
        try:
            marker = self.tx.read()
        except RecoveryFailed as exc:
            report.update({"recovered": True, "action": "corrupt_marker", "detail": exc.message})
            return report
        if marker is None:
            current = self.read_current()
            if not revert_trial:
                return report
            if current and (current.get("trial") or not current.get("confirmed", True)):
                trial_id = current.get("id")
                target = current.get("previous_confirmed") or current.get("previous") or self._previous_id_safe()
                if target and self._is_usable(target):
                    report.update({"recovered": True, "action": "reverted_trial",
                                   "generation": target, "trial": trial_id, "previous": trial_id})
                    if dry_run:
                        return report
                    self._write_pointers(target, trial_id, confirmed=True, reason="trial_reverted")
                    self.journal.append("trial.reverted", trial=trial_id, restored=target)
                    self._record_history("revert_trial", trial_id, target, "unconfirmed_trial")
                    return report
                if not target:
                    report.update({"recovered": True, "action": "dropped_trial",
                                   "generation": None, "trial": trial_id})
                    if dry_run:
                        return report
                    self._remove_pointers(remove_current=True)
                    self.journal.append("trial.dropped", trial=trial_id, reason="no_confirmed_previous")
                    return report
                raise RecoveryFailed(
                    "trial %s cannot be reverted: previous confirmed %s is not usable" % (trial_id, target),
                    reason="recovery_failed",
                )
            return report
        kind = marker.get("kind")
        new_id = marker.get("new")
        old_id = marker.get("old")
        try:
            current = self.active_id()
            new_ok = bool(new_id) and self.generations.exists(new_id) and not self.generations.get(new_id).verify()
            old_ok = bool(old_id) and self.generations.exists(old_id) and not self.generations.get(old_id).verify()
            trial_marker = marker.get("trial") or (
                current == new_id and not self.is_confirmed(new_id)
            )
            if kind == "abort_trial":
                if old_ok:
                    report.update({"recovered": True, "action": "completed_abort_trial",
                                   "generation": old_id})
                    if dry_run:
                        return report
                    self._write_pointers(old_id, new_id, confirmed=True, reason="trial_failed")
                elif new_ok and self.is_confirmed(new_id):
                    report.update({"recovered": True, "action": "restored_old", "generation": new_id})
                else:
                    raise RecoveryFailed("cannot recover interrupted trial abort", reason="recovery_failed")
            elif kind == "rollback":
                # An interrupted rollback: if the link already moved, finish
                # the rollback; otherwise abort and stay on the old generation.
                if current == new_id and new_id and new_ok:
                    report.update({"recovered": True, "action": "completed_rollback",
                                   "generation": new_id})
                    if dry_run:
                        return report
                    self._write_pointers(new_id, old_id, confirmed=True, reason=marker.get("reason"))
                elif old_ok:
                    report.update({"recovered": True, "action": "aborted_rollback",
                                   "generation": old_id})
                    if dry_run:
                        return report
                    self._write_pointers(old_id, new_id, confirmed=True, reason=marker.get("reason"))
                else:
                    raise RecoveryFailed("cannot recover interrupted rollback", reason="recovery_failed")
            else:
                # An interrupted switch: a trial (unconfirmed) generation is
                # never promoted on recovery; the last confirmed one returns.
                if trial_marker and old_ok:
                    report.update({"recovered": True, "action": "reverted_trial",
                                   "generation": old_id, "trial": new_id})
                    if dry_run:
                        return report
                    self._write_pointers(old_id, None, confirmed=True, reason="trial_reverted")
                elif current == new_id and new_ok and self.is_confirmed(new_id):
                    report.update({"recovered": True, "action": "completed_switch",
                                   "generation": new_id})
                    if dry_run:
                        return report
                    self._write_pointers(new_id, old_id, confirmed=True, reason=marker.get("reason"))
                elif old_ok:
                    report.update({"recovered": True, "action": "restored_old",
                                   "generation": old_id})
                    if dry_run:
                        return report
                    self._write_pointers(old_id, None, confirmed=True, reason=marker.get("reason"))
                elif new_ok:
                    report.update({"recovered": True, "action": "completed_switch",
                                   "generation": new_id})
                    if dry_run:
                        return report
                    self._write_pointers(new_id, old_id, confirmed=True, reason=marker.get("reason"))
                else:
                    raise RecoveryFailed("cannot recover interrupted transaction",
                                         reason="recovery_failed")
            if dry_run:
                return report
            self.tx.clear()
            self.journal.append("transaction.recovered", **report)
            self._record_history("recover", old_id, report.get("generation"),
                                 report.get("action") or "")
        except RecoveryFailed:
            if not dry_run:
                self.journal.append("transaction.recovery_failed", marker=kind,
                                    new=new_id, old=old_id)
            raise
        return report

    def _previous_id_safe(self):
        try:
            previous = self.read_previous()
            return previous.get("id") if previous else None
        except Exception:
            return None

    def _is_usable(self, gen_id):
        try:
            if not self.generations.exists(gen_id):
                return False
            return not self.generations.get(gen_id).verify()
        except Exception:
            return False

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
        confirmed = None
        if current and current.get("confirmed", True) and not current.get("trial"):
            confirmed = current.get("id")
        elif previous:
            confirmed = previous.get("id")
        return {
            "current": current.get("id") if current else None,
            "confirmed": confirmed,
            "trial": current.get("id") if current and (current.get("trial") or not current.get("confirmed", True)) else None,
            "previous": previous.get("id") if previous else None,
        }
