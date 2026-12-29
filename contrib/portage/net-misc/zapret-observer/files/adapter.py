#!/usr/bin/env python3
"""zapret-observer -- Portage delivery adapter (Observer v1).

Contract (TASK.md section 4, observer.core.adapter.DeliveryAdapter):

    discover() -> CandidateRef
    retain(ref)
    prepare(ref) -> LaunchRef
    select(ref, expectedActive)
    restore(previous)
    release(ref)

Portage model
-------------
Portage installs each Observer release -- including patch releases -- into its
own SLOT directory (SLOT is the full package version, e.g. 1.0.0 vs 1.0.1):

    /usr/libexec/zapret-observer/portage/<version>/              this slot's dir
    /usr/libexec/zapret-observer/portage/<version>/observer      entry (CLI)
    /usr/libexec/zapret-observer/portage/<version>/lib/observer/ importable package
    /usr/libexec/zapret-observer/portage/<version>/adapter/      adapter.py
    /usr/share/zapret-observer/portage/<version>/meta.json       candidate metadata

The package manager never switches the active pointer.  A release becomes
active only when the launcher self-tests it and atomically replaces:

    /var/lib/zapret-observer/observer-current -> /usr/libexec/zapret-observer/portage/<version>

The adapter implements the delivery contract around that layout: it discovers
installed candidate slots, records claims, resolves a launchable path, and
switches the *observer-current* pointer only when select() is called by the
launcher after validation.  It NEVER touches:

    /var/lib/zapret/current, /var/lib/zapret/previous, /var/lib/zapret/state,
    /var/lib/zapret/generations, /Applications/zapret, zapret.service

and never starts, stops or restarts any process.

Exit codes (Observer v1):
    0 success, 2 bad request, 3 busy, 4 policy refusal, 5 insufficient data,
    6 candidate rejected, 7 recovery failed.
"""

from __future__ import annotations

import datetime as _dt
import fcntl
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Iterable

API_VERSION = 1
ADAPTER_NAME = "portage"
PROTOCOL_VERSION = 1

EXIT_OK = 0
EXIT_BAD_REQUEST = 2
EXIT_BUSY = 3
EXIT_POLICY = 4
EXIT_NO_DATA = 5
EXIT_REJECTED = 6
EXIT_RECOVERY = 7

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


class AdapterError(Exception):
    """Error carrying an Observer v1 exit code."""

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message

    @property
    def exit_code(self) -> int:
        return self.code


def _diag(message: str) -> None:
    sys.stderr.write("zapret-observer-portage: %s\n" % message)


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _valid_id(value: str) -> bool:
    return bool(value) and value not in (".", "..") and bool(_ID_RE.match(value))


def _valid_sha(value: str) -> bool:
    return isinstance(value, str) and bool(_SHA256_RE.match(value))


class Ref:
    """CandidateRef / LaunchRef carried over the adapter wire.

    The canonical core types are observer.core.adapter.CandidateRef and
    LaunchRef.  This small mutable carrier lets the adapter run as a
    standalone CLI/process without importing the core package; :meth:`to_ref`
    returns a plain dict with the canonical CandidateRef field names.
    """

    FIELDS = (
        "id",
        "source",
        "version",
        "hash",
        "proto",
        "path",
        "slot",
        "entrypoint",
        "manifest_hash",
        "issued_at",
        "expires_at",
    )

    def __init__(self, **kwargs: Any):
        for name in self.FIELDS:
            value = kwargs.get(name, "")
            setattr(self, name, "" if value is None else value)

    @classmethod
    def from_file(cls, path: Path) -> "Ref":
        if not path.is_file() or path.is_symlink():
            raise AdapterError(EXIT_BAD_REQUEST, "ref not a regular file: %s" % path)
        if path.stat().st_size > 65536:
            raise AdapterError(EXIT_BAD_REQUEST, "ref too large: %s" % path)
        values: dict[str, Any] = {}
        for raw in path.read_text(encoding="utf-8", errors="strict").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if "=" not in line:
                raise AdapterError(EXIT_BAD_REQUEST, "malformed ref line: %r" % line)
            key, value = line.split("=", 1)
            if key not in cls.FIELDS:
                raise AdapterError(EXIT_BAD_REQUEST, "unknown ref key: %r" % key)
            values[key] = value
        ref = cls(**values)
        ref.validate()
        return ref

    @classmethod
    def from_arg(cls, arg: str) -> "Ref":
        path = Path(arg)
        if path.is_file() and not path.is_symlink():
            return cls.from_file(path)
        if "=" in arg:
            fd, tmp = tempfile.mkstemp(prefix="zapret-ref-", suffix=".ref")
            os.close(fd)
            tmp_path = Path(tmp)
            try:
                tmp_path.write_text(arg.replace(";", "\n") + "\n", encoding="utf-8")
                return cls.from_file(tmp_path)
            finally:
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
        raise AdapterError(EXIT_BAD_REQUEST, "ref not found: %s" % arg)

    def validate(self) -> None:
        if not _valid_id(self.id):
            raise AdapterError(EXIT_BAD_REQUEST, "unsafe ref id: %r" % self.id)
        if not self.source or not self.version:
            raise AdapterError(EXIT_BAD_REQUEST, "ref missing source/version")
        if not _valid_sha(self.hash):
            raise AdapterError(EXIT_BAD_REQUEST, "ref hash is not sha256 hex")
        if str(self.proto) not in ("", str(API_VERSION)):
            raise AdapterError(EXIT_BAD_REQUEST, "unsupported ref protocol: %r" % self.proto)
        if self.manifest_hash and not _valid_sha(self.manifest_hash):
            raise AdapterError(EXIT_BAD_REQUEST, "ref manifest_hash is not sha256 hex")

    def to_ref(self) -> dict[str, Any]:
        """Plain dict with the canonical CandidateRef field names."""
        return {
            "id": self.id,
            "source": self.source or ADAPTER_NAME,
            "version": self.version,
            "digest": self.hash,
            "protocol": API_VERSION,
            "path": self.path or None,
            "slot": self.slot or None,
        }

    def to_launch_ref(self) -> dict[str, Any]:
        data = self.to_ref()
        data.update({"launch_path": self.path, "entrypoint": self.entrypoint or None})
        return data

    def as_core(self) -> Any:
        """Return observer.core.adapter dataclasses when importable, else dict."""
        try:
            from observer.core.adapter import CandidateRef, LaunchRef  # type: ignore
        except Exception:
            return self.to_ref()
        candidate = CandidateRef(
            id=self.id,
            source=self.source or ADAPTER_NAME,
            version=self.version,
            digest=self.hash,
            protocol=API_VERSION,
            path=self.path or None,
            slot=self.slot or None,
        )
        return LaunchRef(candidate=candidate, path=self.path, entrypoint=self.entrypoint or None,
                         digest=self.hash)

    # -- core LaunchRef duck-typing --------------------------------------
    @property
    def digest(self) -> str:
        return self.hash

    @property
    def candidate(self) -> "Ref":
        # A LaunchRef carries its candidate; the wire carrier stores both in
        # one object, so ``launch.candidate.digest`` resolves to self.hash.
        return self

    def as_dict(self) -> dict[str, Any]:
        data = {name: getattr(self, name) for name in self.FIELDS}
        data.update({"digest": self.hash, "protocol": API_VERSION})
        return data


class Paths:
    """All adapter locations; root is a containment guard for tests/staging."""

    def __init__(self, env: dict[str, str] | None = None):
        env = env if env is not None else dict(os.environ)
        root = env.get("ZAPRET_OBSERVER_PORTAGE_ROOT", "/").rstrip("/") or "/"
        home = env.get("HOME", "")
        if root != "/" and root != home and not (home and root.startswith(home + "/")):
            raise AdapterError(EXIT_POLICY, "refusing root %r: must be /, $HOME or below $HOME" % root)
        self.root = root

        def _p(env_key: str, default_rel: str) -> Path:
            raw = env.get(env_key, "")
            if not raw:
                raw = (root if root != "/" else "") + default_rel
            p = Path(raw)
            if not p.is_absolute():
                raise AdapterError(EXIT_POLICY, "relative path configured: %r" % raw)
            if ".." in p.parts:
                raise AdapterError(EXIT_POLICY, "unsafe path configured: %r" % raw)
            return p

        self.slots = _p("ZAPRET_OBSERVER_PORTAGE_SLOT_ROOT", "/usr/libexec/zapret-observer/portage")
        self.meta = _p("ZAPRET_OBSERVER_PORTAGE_META_ROOT", "/usr/share/zapret-observer/portage")
        self.state = _p("ZAPRET_OBSERVER_STATE_DIR", "/var/lib/zapret-observer")
        self.run = _p("ZAPRET_OBSERVER_RUN", "/run/zapret-observer")
        self.active_pointer = _p("ZAPRET_OBSERVER_ACTIVE_POINTER", "/var/lib/zapret-observer/observer-current")
        self.lock_timeout = float(env.get("ZAPRET_OBSERVER_LOCK_TIMEOUT", "15") or 15)

        self.locks = self.state / "locks"
        self.staging = self.state / "staging"
        self.claims = self.state / "claims"
        self.notifications = self.state / "notifications"
        self.active_record = self.state / "portage-active.json"


class Lock:
    """Exclusive flock on an adapter-owned lock file; timeout -> EXIT_BUSY."""

    def __init__(self, path: Path, timeout: float):
        self.path = path
        self.timeout = timeout
        self.fh: Any = None

    def __enter__(self) -> "Lock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = open(self.path, "a+")
        deadline = time.monotonic() + max(self.timeout, 0.0)
        while True:
            try:
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    self.fh.close()
                    self.fh = None
                    raise AdapterError(EXIT_BUSY, "lock %s busy" % self.path.name)
                time.sleep(0.05)

    def __exit__(self, *exc: Any) -> None:
        if self.fh is not None:
            try:
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
            finally:
                self.fh.close()
                self.fh = None


def _atomic_symlink(target: str, link: Path) -> None:
    """Atomically replace *link* with a symlink to *target* (same directory)."""
    link.parent.mkdir(parents=True, exist_ok=True)
    tmp = link.parent / (".%s.tmp.%d.%d" % (link.name, os.getpid(), int(time.time() * 1000)))
    try:
        os.symlink(target, tmp)
        os.replace(tmp, link)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _atomic_write_json(path: Path, data: Any, mode: int = 0o640) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, sort_keys=True, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _read_json(path: Path, default: Any = None) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return default
    except (OSError, json.JSONDecodeError):
        return default


def _ref_attr(ref: Any, *names: str, default: Any = "") -> Any:
    """Read a field from our Ref or from a canonical core CandidateRef/LaunchRef.

    The core dataclasses name the content hash ``digest``; the wire carrier
    here calls it ``hash``.  Accept either so the engine can pass its own
    CandidateRef straight to the adapter.
    """
    for name in names:
        value = getattr(ref, name, None)
        if value not in (None, ""):
            return value
    return default


def _ref_digest(ref: Any) -> str:
    value = _ref_attr(ref, "hash", "digest", default="")
    if not value:
        candidate = getattr(ref, "candidate", None)
        if candidate is not None:
            value = _ref_attr(candidate, "hash", "digest", default="")
    return str(value or "")


def _version_key(version: str) -> tuple:
    """Portage-like version ordering for the version strings we see here."""
    parts = re.split(r"[._-]", version)
    out = []
    for part in parts:
        if part.isdigit():
            out.append((0, int(part)))
        else:
            out.append((1, part))
    return tuple(out)


class Adapter:
    """Portage delivery adapter implementing the six contract operations."""

    name = ADAPTER_NAME

    def __init__(self, paths: Paths | None = None):
        self.p = paths or Paths()

    # -- discovery -------------------------------------------------------
    @staticmethod
    def _slot_package_dir(slot: Path) -> Path:
        """Where the importable ``observer`` package lives inside a slot.

        The ebuild installs it at ``<slot>/lib/observer/`` so that the slot's
        entry puts ``<slot>/lib`` first on sys.path and ``observer.core`` /
        ``observer.cli`` always resolve to THIS slot's copy.
        """
        return slot / "lib" / "observer"

    @staticmethod
    def _slot_complete(slot: Path) -> bool:
        """A usable slot has the whole code tree, not just a marker file."""
        pkg = Adapter._slot_package_dir(slot)
        return (
            slot.is_dir()
            and not slot.is_symlink()
            and (pkg / "core" / "adapter.py").is_file()
            and (pkg / "core" / "engine.py").is_file()
            and (pkg / "cli" / "main.py").is_file()
            and (slot / "observer").is_file()
        )

    def _slot_dirs(self) -> list[Path]:
        base = self.p.slots
        found: list[Path] = []
        if not base.is_dir():
            return found
        for child in sorted(base.iterdir()):
            if child.is_symlink() or not child.is_dir():
                continue
            if not _valid_id(child.name):
                continue
            if not self._slot_complete(child):
                continue
            found.append(child)
        return found

    def _meta_for(self, version: str) -> dict[str, Any]:
        return _read_json(self.p.meta / version / "meta.json", {}) or {}

    def _slot_dir(self, version: str) -> Path:
        return self.p.slots / version

    def _slot_digest(self, version: str) -> str:
        slot = self._slot_dir(version)
        h = hashlib.sha256()
        if slot.is_dir():
            for dirpath, dirnames, filenames in os.walk(slot):
                dirnames.sort()
                for name in sorted(filenames):
                    full = os.path.join(dirpath, name)
                    rel = os.path.relpath(full, slot).replace(os.sep, "/")
                    h.update(rel.encode("utf-8"))
                    h.update(b"\0")
                    h.update(_sha256_file(Path(full)).encode("ascii"))
                    h.update(b"\n")
        return h.hexdigest()

    def _slot_name(self, version: str) -> str:
        """SLOT name recorded by the package for this version."""
        meta = self._meta_for(version)
        name = meta.get("slot", "")
        if name:
            return str(name)
        slot_file = self._slot_dir(version) / "SLOT"
        if slot_file.is_file():
            try:
                return slot_file.read_text(encoding="utf-8").strip()
            except OSError:
                pass
        return version

    def _slot_ref(self, version: str) -> Ref:
        meta = self._meta_for(version)
        digest = meta.get("digest") or self._slot_digest(version)
        if not _valid_sha(digest):
            digest = self._slot_digest(version)
        return Ref(
            id="portage-%s" % version,
            source=ADAPTER_NAME,
            version=version,
            hash=digest,
            proto=str(API_VERSION),
            path=str(self._slot_dir(version)),
            slot=self._slot_name(version),
            entrypoint=str(self._slot_dir(version) / "observer"),
        )

    def _resolve_version(self, ref: Any) -> str:
        ident = str(getattr(ref, "id", "") or "")
        version = str(getattr(ref, "version", "") or "")
        if version and self._slot_dir(version).is_dir():
            return version
        if ident.startswith("portage-"):
            candidate = ident[len("portage-"):]
            if self._slot_dir(candidate).is_dir():
                return candidate
        raise AdapterError(EXIT_REJECTED, "unknown candidate: %s" % (ident or version))

    # -- emit ------------------------------------------------------------
    def _emit(self, payload: dict[str, Any], human: str) -> None:
        if os.environ.get("ZAPRET_OBSERVER_JSON") == "1":
            sys.stdout.write(json.dumps(payload, separators=(",", ":")) + "\n")
        else:
            sys.stdout.write(human + "\n")

    def _lock(self, name: str) -> Lock:
        return Lock(self.p.locks / ("%s.lock" % name), self.p.lock_timeout)

    # -- active pointer --------------------------------------------------
    def _pointer_target(self) -> str:
        try:
            return os.readlink(self.p.active_pointer)
        except OSError:
            return ""

    def _active_version(self) -> str:
        target = self._pointer_target()
        if not target:
            return ""
        return os.path.basename(target.rstrip("/"))

    def _active_id(self) -> str:
        version = self._active_version()
        return ("portage-%s" % version) if version else ""

    @property
    def active(self) -> str | None:
        """Active candidate id (None when nothing is active); engine-readable."""
        return self._active_id() or None

    # -- six contract operations (pure API: return values, raise AdapterError) --
    def discover(self, **_kwargs: Any) -> list["Ref"]:
        slots = self._slot_dirs()
        return [self._slot_ref(p.name) for p in slots]

    def discover_one(self) -> "Ref | None":
        candidates = self.discover()
        if not candidates:
            return None
        return sorted(candidates, key=lambda r: _version_key(r.version))[-1]

    def retain(self, ref: Any) -> "Ref":
        version = self._resolve_version(ref)
        with self._lock("retain"):
            claim = self.p.claims / ("%s.claim" % version)
            _atomic_write_json(
                claim,
                {
                    "id": "portage-%s" % version,
                    "hash": _ref_digest(ref),
                    "source": _ref_attr(ref, "source", default=ADAPTER_NAME) or ADAPTER_NAME,
                    "version": version,
                    "slot_dir": str(self._slot_dir(version)),
                    "claimed_at": _now(),
                },
            )
        return self._slot_ref(version)

    def prepare(self, ref: Any) -> "Ref":
        version = self._resolve_version(ref)
        slot = self._slot_dir(version)
        if not self._slot_complete(slot):
            raise AdapterError(EXIT_REJECTED, "candidate slot is missing code: %s" % slot)
        meta = self._meta_for(version)
        digest = meta.get("digest") or self._slot_digest(version)
        return Ref(
            id="portage-%s" % version,
            source=ADAPTER_NAME,
            version=version,
            hash=digest,
            proto=str(API_VERSION),
            path=str(slot),
            slot=self._slot_name(version),
            entrypoint=str(slot / "observer"),
        )

    def select(self, ref: Any, expected_active: str | None) -> "Ref":
        """Switch observer-current to *ref* if the active state still matches.

        ``expected_active`` is the caller's view of the active Observer
        identity.  Two callers exist:

        * the launcher, which passes ``portage-<version>`` (or "" / None on a
          first activation) -- matched against the observer-current pointer;
        * the Observer engine, which passes its own generation id (``gen-...``)
          or None -- it already guards the switch under its own state lock, so
          the adapter only verifies that no pointer moved between validation
          and the call by comparing the last-selected record.

        A stale expected value is refused (exit 6); None on an empty pointer
        is a valid first activation.
        """
        if expected_active is None:
            # First activation: allowed only while no pointer is set.
            if self._active_id():
                raise AdapterError(
                    EXIT_REJECTED,
                    "active changed: expected none, found %r" % self._active_id(),
                )
            expected_active = ""
        version = self._resolve_version(ref)
        with self._lock("select"):
            current = self._active_id()
            expected = str(expected_active)
            if expected.startswith("gen-"):
                record = _read_json(self.p.active_record, {}) or {}
                recorded = record.get("id", "")
                if recorded and recorded != current:
                    raise AdapterError(
                        EXIT_REJECTED,
                        "active changed: pointer %r, record %r" % (current, recorded),
                    )
            elif expected != current:
                raise AdapterError(
                    EXIT_REJECTED,
                    "active changed: expected %r, found %r" % (expected_active, current),
                )
            slot = self._slot_dir(version)
            if not self._slot_complete(slot):
                raise AdapterError(EXIT_REJECTED, "candidate slot is missing code: %s" % slot)
            self._switch_pointer(slot, version, reason="select")
        return self._slot_ref(version)

    def restore(self, previous: Any) -> "Ref | None":
        with self._lock("restore"):
            if not previous:
                self._unlink_pointer()
                return None
            ident = str(getattr(previous, "id", "") or (previous if isinstance(previous, str) else ""))
            version = ident[len("portage-"):] if ident.startswith("portage-") else ident
            if not version or not self._slot_dir(version).is_dir():
                raise AdapterError(EXIT_RECOVERY, "cannot restore %r: slot not installed" % version)
            slot = self._slot_dir(version)
            if not self._slot_complete(slot):
                raise AdapterError(EXIT_RECOVERY, "cannot restore %r: slot is incomplete" % version)
            self._switch_pointer(slot, version, reason="restore")
        return self._slot_ref(version)

    def release(self, ref: Any) -> None:
        version = self._resolve_version(ref)
        with self._lock("release"):
            if self._active_version() == version:
                raise AdapterError(EXIT_POLICY, "refusing to release active candidate %r" % version)
            try:
                (self.p.claims / ("%s.claim" % version)).unlink()
            except FileNotFoundError:
                pass

    # -- pointer helpers --------------------------------------------------
    def _switch_pointer(self, slot: Path, version: str, *, reason: str) -> None:
        _atomic_symlink(str(slot), self.p.active_pointer)
        _atomic_write_json(
            self.p.active_record,
            {
                "id": "portage-%s" % version,
                "version": version,
                "slot_dir": str(slot),
                "reason": reason,
                "at": _now(),
            },
        )

    def _unlink_pointer(self) -> None:
        try:
            self.p.active_pointer.unlink()
        except FileNotFoundError:
            pass
        try:
            self.p.active_record.unlink()
        except FileNotFoundError:
            pass


# ---- CLI layer ---------------------------------------------------------
class Cli:
    """Process wrapper: emits one JSON object or a human line, returns exit codes."""

    def __init__(self, adapter: "Adapter | None" = None):
        self.a = adapter or Adapter()

    def _emit(self, payload: dict[str, Any], human: str) -> None:
        if os.environ.get("ZAPRET_OBSERVER_JSON") == "1":
            sys.stdout.write(json.dumps(payload, separators=(",", ":")) + "\n")
        else:
            sys.stdout.write(human + "\n")

    def cmd_discover(self) -> int:
        candidates = self.a.discover()
        chosen = sorted(candidates, key=lambda r: _version_key(r.version))[-1] if candidates else None
        self._emit(
            {
                "api": API_VERSION,
                "adapter": ADAPTER_NAME,
                "candidate": chosen.to_ref() if chosen else None,
                "candidates": [c.to_ref() for c in candidates],
                "count": len(candidates),
            },
            chosen.id if chosen else "",
        )
        return EXIT_OK

    def cmd_retain(self, ref: Ref) -> int:
        retained = self.a.retain(ref)
        self._emit(
            {"api": API_VERSION, "adapter": ADAPTER_NAME, "retained": True,
             "id": retained.id, "hash": retained.hash},
            "retained %s" % retained.id,
        )
        return EXIT_OK

    def cmd_prepare(self, ref: Ref) -> int:
        launch = self.a.prepare(ref)
        self._emit(
            {"api": API_VERSION, "adapter": ADAPTER_NAME, "launch_ref": launch.to_launch_ref()},
            "\n".join(
                [
                    "id=%s" % launch.id,
                    "source=%s" % launch.source,
                    "version=%s" % launch.version,
                    "hash=%s" % launch.hash,
                    "proto=%s" % API_VERSION,
                    "path=%s" % launch.path,
                    "slot=%s" % launch.slot,
                    "entrypoint=%s" % launch.entrypoint,
                ]
            ),
        )
        return EXIT_OK

    def cmd_select(self, ref: Ref, expected_active: str) -> int:
        before = self.a._active_id()
        _ = self.a.select(ref, expected_active)
        after = self.a._active_id()
        action = "unchanged" if before == after else "switched"
        self._emit(
            {"api": API_VERSION, "adapter": ADAPTER_NAME, "selected": True, "id": after,
             "action": action},
            "selected %s (%s)" % (after, action),
        )
        return EXIT_OK

    def cmd_restore(self, previous: Any) -> int:
        restored = self.a.restore(previous)
        if restored is None:
            self._emit(
                {"api": API_VERSION, "adapter": ADAPTER_NAME, "selected": True, "id": None,
                 "action": "restored-none"},
                "selected (none)",
            )
            return EXIT_OK
        self._emit(
            {"api": API_VERSION, "adapter": ADAPTER_NAME, "selected": True, "id": restored.id,
             "action": "restored"},
            "selected %s (restored)" % restored.id,
        )
        return EXIT_OK

    def cmd_release(self, ref: Ref) -> int:
        self.a.release(ref)
        version = self.a._resolve_version(ref)
        self._emit(
            {"api": API_VERSION, "adapter": ADAPTER_NAME, "released": True,
             "id": "portage-%s" % version},
            "released portage-%s" % version,
        )
        return EXIT_OK
# ---- CLI ---------------------------------------------------------------
def _parse_flags(argv: list[str]) -> tuple[dict[str, str], list[str]]:
    flags: dict[str, str] = {}
    positional: list[str] = []
    i = 0
    while i < len(argv):
        token = argv[i]
        if token.startswith("--"):
            name = token[2:]
            if "=" in name:
                key, value = name.split("=", 1)
                flags[key] = value
                i += 1
                continue
            if i + 1 < len(argv) and not argv[i + 1].startswith("--"):
                flags[name] = argv[i + 1]
                i += 2
                continue
            flags[name] = "1"
            i += 1
            continue
        positional.append(token)
        i += 1
    return flags, positional


def _ref_from(flags: dict[str, str], positional: list[str]) -> Ref:
    if "ref-file" in flags:
        return Ref.from_file(Path(flags["ref-file"]))
    if "ref-text" in flags:
        return Ref.from_arg(flags["ref-text"])
    if "ref" in flags:
        return Ref.from_arg(flags["ref"])
    if "version" in flags:
        version = flags["version"]
        return Ref(id="portage-%s" % version, source=ADAPTER_NAME, version=version,
                   hash="0" * 64, proto=str(API_VERSION))
    if positional:
        return Ref.from_arg(positional[0])
    raise AdapterError(EXIT_BAD_REQUEST, "missing ref (--ref-file, --ref-text or path)")


USAGE = """usage: adapter.py [--json] <command> [options]

commands:
  discover
  retain  --ref-file FILE | --ref-text TEXT | --version V
  prepare --ref-file FILE | --ref-text TEXT | --version V
  select  --ref-file FILE | --ref-text TEXT | --version V --expected-active ID
  restore [--previous ID]
  release --ref-file FILE | --ref-text TEXT | --version V

environment:
  ZAPRET_OBSERVER_PORTAGE_ROOT      containment root for tests (default /)
  ZAPRET_OBSERVER_STATE_DIR         default /var/lib/zapret-observer
  ZAPRET_OBSERVER_PORTAGE_SLOT_ROOT default /usr/libexec/zapret-observer/portage
  ZAPRET_OBSERVER_PORTAGE_META_ROOT default /usr/share/zapret-observer/portage
  ZAPRET_OBSERVER_ACTIVE_POINTER    default /var/lib/zapret-observer/observer-current
  ZAPRET_OBSERVER_JSON=1            same as --json
"""


def main(argv: Iterable[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    json_mode = False
    if "--json" in args:
        json_mode = True
        args.remove("--json")
    if json_mode:
        os.environ["ZAPRET_OBSERVER_JSON"] = "1"
    if not args or args[0] in ("-h", "--help", "help"):
        sys.stdout.write(USAGE)
        return EXIT_OK if args else EXIT_BAD_REQUEST
    command, rest = args[0], args[1:]
    flags, positional = _parse_flags(rest)
    try:
        cli = Cli(Adapter(Paths()))
        if command == "discover":
            return cli.cmd_discover()
        if command == "retain":
            return cli.cmd_retain(_ref_from(flags, positional))
        if command == "prepare":
            return cli.cmd_prepare(_ref_from(flags, positional))
        if command == "select":
            ref = _ref_from(flags, positional)
            expected = flags.get("expected-active", flags.get("expectedActive"))
            if expected is None:
                raise AdapterError(EXIT_BAD_REQUEST, "select requires --expected-active")
            return cli.cmd_select(ref, expected)
        if command == "restore":
            previous = flags.get("previous", positional[0] if positional else None)
            if previous is not None:
                prev_ref = Ref(id=previous if str(previous).startswith("portage-") else "portage-%s" % previous,
                               source=ADAPTER_NAME, version="", hash="0" * 64)
                return cli.cmd_restore(prev_ref)
            return cli.cmd_restore(None)
        if command == "release":
            return cli.cmd_release(_ref_from(flags, positional))
        raise AdapterError(EXIT_BAD_REQUEST, "unknown command: %s" % command)
    except AdapterError as exc:
        _diag(exc.message)
        return exc.code
    except OSError as exc:
        _diag("os error: %s" % exc)
        return EXIT_RECOVERY


if __name__ == "__main__":
    sys.exit(main())
