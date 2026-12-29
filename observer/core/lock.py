"""Single-writer lock and durable journal for the state store."""

from __future__ import annotations

import errno
import fcntl
import json
import os
import time

from .errors import OpBusy
from .util import atomic_write_text, fsync_dir, json_default, utcnow


class StateLock:
    """Exclusive advisory lock on ``state/lock``.

    Default mode is non-blocking so a scheduled run never queues behind a
    second scheduled run: the second one reports "busy" (exit 3) and exits.
    """

    def __init__(self, path, *, blocking=False, timeout=5.0, poll=0.05):
        self.path = os.fspath(path)
        self.blocking = blocking
        self.timeout = timeout
        self.poll = poll
        self._fd = None

    @property
    def held(self):
        return self._fd is not None

    def acquire(self):
        if self._fd is not None:
            return self
        directory = os.path.dirname(self.path) or "."
        os.makedirs(directory, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o640)
        deadline = time.monotonic() + (self.timeout if self.blocking else 0.0)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                    os.close(fd)
                    raise
                if not self.blocking or time.monotonic() >= deadline:
                    os.close(fd)
                    raise OpBusy("another observer operation holds %s" % self.path)
                time.sleep(self.poll)
        try:
            os.ftruncate(fd, 0)
            os.write(fd, ("%d %s\n" % (os.getpid(), utcnow())).encode("ascii"))
            os.fsync(fd)
        except OSError:
            pass
        self._fd = fd
        return self

    def release(self):
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def __enter__(self):
        return self.acquire()

    def __exit__(self, exc_type, exc, tb):
        self.release()
        return False


class Journal:
    """Append-only JSONL event log: ``state/journal.jsonl``.

    Every mutation records intent before acting and the outcome after, so a
    cold start after power loss can replay the unfinished transaction.
    """

    def __init__(self, path):
        self.path = os.fspath(path)

    def append(self, event, **fields):
        record = {"ts": utcnow(), "event": event}
        record.update(fields)
        directory = os.path.dirname(self.path) or "."
        os.makedirs(directory, exist_ok=True)
        line = json.dumps(record, ensure_ascii=False, sort_keys=True, default=json_default) + "\n"
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o640)
        try:
            os.write(fd, line.encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        fsync_dir(directory)
        return record

    def read(self, limit=None):
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                lines = fh.read().splitlines()
        except FileNotFoundError:
            return []
        records = []
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                # A torn tail line from a crash is not a reason to lose history.
                continue
        if limit is not None:
            records = records[-limit:]
        return records

    def last(self, event=None):
        for record in reversed(self.read()):
            if event is None or record.get("event") == event:
                return record
        return None
