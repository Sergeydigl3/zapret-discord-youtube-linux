"""Small shared helpers: JSON, hashing, byte-size formatting, logging."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import time
from datetime import datetime, timezone


def utcnow() -> str:
    """Return an ISO-8601 UTC timestamp with seconds precision."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def json_default(obj):
    if isinstance(obj, (set, frozenset)):
        return sorted(obj)
    if isinstance(obj, bytes):
        return obj.hex()
    if isinstance(obj, os.PathLike):
        return os.fspath(obj)
    raise TypeError("not JSON serialisable: %r" % (type(obj),))


def dumps(obj) -> str:
    """Deterministic, compact JSON used for hashing and state files."""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=json_default)


def pretty(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, indent=2, default=json_default) + "\n"


def sha256_file(path, chunk_size=1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            block = fh.read(chunk_size)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


def sha256_text(text) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_json(obj) -> str:
    return sha256_text(dumps(obj))


def fmt_bytes(n: int) -> str:
    value = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(value) < 1024.0 or unit == "TiB":
            return ("%d %s" % (value, unit)) if unit == "B" else ("%.1f %s" % (value, unit))
        value /= 1024.0
    return "%d B" % n


def atomic_write_bytes(path, data: bytes, *, mode: int = 0o640) -> None:
    """Write data to a temporary sibling, fsync it, then rename over path."""
    path = os.fspath(path)
    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=directory)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
        fsync_dir(directory)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def atomic_write_text(path, text: str, *, mode: int = 0o640) -> None:
    atomic_write_bytes(path, text.encode("utf-8"), mode=mode)


def write_durable(path, data: bytes, *, mode: int = 0o640) -> None:
    """Write without atomic rename (immutable trees reject sibling creates).

    The caller is normally inside a freshly created directory nobody else
    reads yet, or already passed through an atomic publish.
    """
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
    except BaseException:
        raise


def fsync_dir(path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def safe_join(base: str, *parts: str) -> str:
    """Join and verify the result stays below base (archive traversal guard)."""
    base_abs = os.path.abspath(base)
    candidate = os.path.abspath(os.path.join(base_abs, *parts))
    if candidate != base_abs and not candidate.startswith(base_abs + os.sep):
        raise ValueError("path escapes base directory: %r" % (candidate,))
    return candidate


def format_age(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    if seconds < 60:
        return "%ds" % int(seconds)
    if seconds < 3600:
        return "%dm" % int(seconds // 60)
    if seconds < 86400:
        return "%dh" % int(seconds // 3600)
    return "%dd" % int(seconds // 86400)


class Diagnostics:
    """Operator-facing diagnostic channel that never pollutes stdout in --json mode."""

    def __init__(self, stream=None, prefix="observer: "):
        self._stream = stream if stream is not None else sys.stderr
        self.prefix = prefix

    def __call__(self, message, *args):
        if args:
            message = message % args
        self._stream.write("%s%s\n" % (self.prefix, message))
        self._stream.flush()

    def warn(self, message, *args):
        self("warning: " + (message % args if args else message))

    def error(self, message, *args):
        self("error: " + (message % args if args else message))


def now_epoch() -> float:
    return time.time()
