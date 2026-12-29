"""Transaction marker for crash recovery around the atomic symlink switch."""

from __future__ import annotations

import json
import os

from .errors import RecoveryFailed
from .util import atomic_write_text, pretty, utcnow


class Transaction:
    """Durable intent record in ``state/transaction.json``.

    Written before ``current`` changes and removed once the switch is
    confirmed (or rolled back). On a cold start an existing marker means the
    process died in the middle of a switch, so the store replays the journal.

    For a trial activation the marker records ``confirmed: false`` and
    ``kind: "switch"``; recovery never promotes a trial generation, it
    reverts to the last confirmed one. ``kind: "abort_trial"`` covers a
    failed trial that is being reverted.
    """

    def __init__(self, path):
        self.path = os.fspath(path)

    def exists(self):
        return os.path.exists(self.path)

    def read(self):
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except FileNotFoundError:
            return None
        except (OSError, json.JSONDecodeError) as exc:
            raise RecoveryFailed("cannot read transaction marker: %s" % exc, reason="corrupt_transaction")
        if not isinstance(data, dict):
            raise RecoveryFailed("transaction marker is not an object", reason="corrupt_transaction")
        return data

    def write(self, **fields):
        record = {"ts": utcnow()}
        record.update(fields)
        record.setdefault("confirmed", not bool(record.get("trial", False)))
        atomic_write_text(self.path, pretty(record))
        return record

    def is_trial(self):
        """True when the pending transaction targets an unconfirmed generation."""
        try:
            marker = self.read()
        except RecoveryFailed:
            return False
        if not marker:
            return False
        if marker.get("kind") == "abort_trial":
            return False
        return bool(marker.get("trial")) or marker.get("confirmed") is False

    def describe(self):
        """Non-mutating snapshot of the pending marker for ``status``."""
        try:
            marker = self.read()
        except RecoveryFailed as exc:
            return {"present": True, "corrupt": True, "detail": exc.message}
        if marker is None:
            return {"present": False, "corrupt": False}
        return {
            "present": True,
            "corrupt": False,
            "kind": marker.get("kind"),
            "new": marker.get("new"),
            "old": marker.get("old"),
            "trial": bool(marker.get("trial")),
            "reason": marker.get("reason"),
        }

    def clear(self):
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass
        directory = os.path.dirname(self.path) or "."
        try:
            fd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError:
            pass
