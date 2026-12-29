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
        atomic_write_text(self.path, pretty(record))
        return record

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
