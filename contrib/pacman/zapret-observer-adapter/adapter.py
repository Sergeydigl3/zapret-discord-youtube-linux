#!/usr/bin/env python3
"""zapret-observer pacman delivery adapter (Observer v1).

Contract (delivery adapter, see contrib/pacman/README.md):
    discover() -> CandidateRef
    retain(ref)
    prepare(ref) -> LaunchRef
    select(ref, expectedActive)
    restore(previous)
    release(ref)

Usable in two ways:
  1. CLI (shell wrappers / pacman hook / launcher):
       adapter.py [--json] <command> ...
     Exit codes follow Observer v1: 0 success, 2 bad request, 3 busy,
     4 policy refusal, 5 insufficient data, 6 candidate rejected / rolled back,
     7 recovery failed.
  2. In-process Python object implementing the observer core DeliveryAdapter
     protocol (observer/core/adapter.py):
       from adapter import PacmanAdapter
       adapter = PacmanAdapter()            # name == "pacman"
       ref = adapter.discover()             # CandidateRef | None
       launch = adapter.prepare(ref)        # LaunchRef(path=staged dir)
     When the observer core is importable, its CandidateRef/LaunchRef and
     exception classes are used so errors map onto the core exit codes.

The adapter never writes /var/lib/zapret/{current,previous,state} and never
starts/stops/restarts any process. It only manages adapter-owned metadata in
/var/lib/zapret-observer and the read-only candidate payload shipped by the
package in /usr/share/zapret-observer/candidate.
"""

from __future__ import annotations

import datetime as _dt
import fcntl
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Iterable

API_VERSION = 1
PKG_VERSION = "1.0.0"
ADAPTER_NAME = "pacman"
PAYLOAD_FORMAT = 1

EXIT_OK = 0
EXIT_BAD_REQUEST = 2
EXIT_BUSY = 3
EXIT_POLICY = 4
EXIT_NO_DATA = 5
EXIT_REJECTED = 6
EXIT_RECOVERY = 7

_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$")

# ---------------------------------------------------------------------------
# Error mapping.  The observer core defines its own exception classes; when
# it is importable we raise those so the core exit codes line up.  Otherwise
# a local AdapterError with the same exit_code attribute is used.
# ---------------------------------------------------------------------------
try:  # pragma: no cover - exercised through the observer test suite
    from observer.core import errors as _core_errors  # type: ignore
except Exception:  # noqa: BLE001 - standalone / CLI mode
    _core_errors = None  # type: ignore


class AdapterError(Exception):
    """Fallback error carrying an Observer v1 exit code."""

    exit_code = EXIT_RECOVERY
    reason = "internal_error"

    def __init__(self, code: int, message: str, *, reason: str | None = None):
        super().__init__(message)
        self.exit_code = code
        self.message = message
        if reason is not None:
            self.reason = reason


def _raise(code: int, message: str, *, reason: str | None = None) -> None:
    """Raise the core exception for *code* when available, else AdapterError."""
    if _core_errors is not None:
        table = {
            EXIT_BAD_REQUEST: _core_errors.InvalidRequest,
            EXIT_BUSY: _core_errors.OpBusy,
            EXIT_POLICY: _core_errors.PolicyDenied,
            EXIT_NO_DATA: _core_errors.InsufficientData,
            EXIT_REJECTED: _core_errors.CandidateRejected,
            EXIT_RECOVERY: _core_errors.RecoveryFailed,
        }
        cls = table.get(code)
        if cls is not None:
            raise cls(message, reason=reason)
    raise AdapterError(code, message, reason=reason)


def _error_code(exc: BaseException) -> int:
    return int(getattr(exc, "exit_code", EXIT_RECOVERY) or EXIT_RECOVERY)


def _error_message(exc: BaseException) -> str:
    return str(getattr(exc, "message", None) or exc)


# ---------------------------------------------------------------------------
# Ref model.  Mirrors observer.core.adapter.CandidateRef / LaunchRef fields
# (id, source, version, digest, protocol) while also carrying the adapter
# extras (manifest_hash, provenance, issued_at, expires_at).  ``hash`` and
# ``proto`` are aliases kept for the CLI KEY=VALUE form.
# ---------------------------------------------------------------------------
class Ref:
    """CandidateRef / LaunchRef: id, source, version, hash/digest, proto."""

    FIELDS = (
        "id",
        "source",
        "version",
        "hash",
        "proto",
        "manifest_hash",
        "provenance",
        "issued_at",
        "expires_at",
    )

    def __init__(self, **kwargs: Any):
        for name in self.FIELDS:
            setattr(self, name, kwargs.get(name, ""))
        # Aliases used by the observer core.
        digest = kwargs.get("digest")
        if digest is not None:
            self.hash = digest
        protocol = kwargs.get("protocol")
        if protocol is not None:
            self.proto = str(protocol)
        # Optional metadata carried by CandidateRef.
        self.path = kwargs.get("path")
        self.slot = kwargs.get("slot")

    def __getattr__(self, name: str) -> Any:
        # digest/protocol are read-mostly aliases.
        if name == "digest":
            return self.hash
        if name == "protocol":
            try:
                return int(self.proto or API_VERSION)
            except ValueError:
                return API_VERSION
        raise AttributeError(name)

    @property
    def hash_value(self) -> str:
        return self.hash

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "source": self.source,
            "version": self.version,
            "digest": self.hash,
            "protocol": int(self.proto or API_VERSION),
            "path": self.path,
            "slot": self.slot,
        }

    # -- construction from CLI/ref file ----------------------------------
    @classmethod
    def from_file(cls, path: Path) -> "Ref":
        if not path.is_file() or path.is_symlink():
            raise AdapterError(EXIT_BAD_REQUEST, f"ref not a regular file: {path}")
        if path.stat().st_size > 65536:
            raise AdapterError(EXIT_BAD_REQUEST, f"ref too large: {path}")
        values: dict[str, str] = {}
        for raw in path.read_text(encoding="utf-8", errors="strict").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if "=" not in line:
                raise AdapterError(EXIT_BAD_REQUEST, f"malformed ref line: {line!r}")
            key, value = line.split("=", 1)
            if key in ("digest",):
                key = "hash"
            elif key in ("protocol",):
                key = "proto"
            if key not in cls.FIELDS:
                raise AdapterError(EXIT_BAD_REQUEST, f"unknown ref key: {key!r}")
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
            with tempfile.NamedTemporaryFile(
                "w", prefix="zapret-ref-", suffix=".ref", delete=False, encoding="utf-8"
            ) as fh:
                fh.write(arg.replace(";", "\n") + "\n")
                tmp = Path(fh.name)
            try:
                return cls.from_file(tmp)
            finally:
                try:
                    tmp.unlink()
                except OSError:
                    pass
        raise AdapterError(EXIT_BAD_REQUEST, f"ref not found: {arg}")

    @classmethod
    def from_object(cls, obj: Any) -> "Ref":
        """Build from an observer-core CandidateRef/LaunchRef or dict."""
        if isinstance(obj, Ref):
            return obj
        if isinstance(obj, dict):
            return cls(**obj)
        digest = getattr(obj, "digest", None)
        if digest is None:
            digest = getattr(obj, "hash", "")
        protocol = getattr(obj, "protocol", None)
        if protocol is None:
            protocol = getattr(obj, "proto", API_VERSION)
        return cls(
            id=getattr(obj, "id", ""),
            source=getattr(obj, "source", ""),
            version=getattr(obj, "version", ""),
            hash=digest or "",
            proto=str(protocol),
            manifest_hash=getattr(obj, "manifest_hash", ""),
            provenance=getattr(obj, "provenance", ""),
            issued_at=getattr(obj, "issued_at", ""),
            expires_at=getattr(obj, "expires_at", ""),
            path=getattr(obj, "path", None),
            slot=getattr(obj, "slot", None),
        )

    def validate(self) -> None:
        if not _valid_id(self.id):
            raise AdapterError(EXIT_BAD_REQUEST, f"unsafe ref id: {self.id!r}")
        if not self.source or not self.version:
            raise AdapterError(EXIT_BAD_REQUEST, "ref missing source/version")
        if not _SHA256_RE.match(str(self.hash)):
            raise AdapterError(EXIT_BAD_REQUEST, "ref hash is not sha256 hex")
        if str(self.proto) != str(API_VERSION):
            raise AdapterError(EXIT_BAD_REQUEST, f"unsupported ref protocol: {self.proto!r}")
        if self.manifest_hash and not _SHA256_RE.match(self.manifest_hash):
            raise AdapterError(EXIT_BAD_REQUEST, "ref manifest_hash is not sha256 hex")
        for name in ("issued_at", "expires_at"):
            value = getattr(self, name)
            if value and not _valid_date(value):
                raise AdapterError(EXIT_BAD_REQUEST, f"invalid {name}: {value!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "source": self.source,
            "version": self.version,
            "hash": self.hash,
            "proto": int(self.proto or API_VERSION),
        }


def _make_candidate_ref(ref: Ref) -> Any:
    """Return a core CandidateRef when available, else the local Ref."""
    try:
        from observer.core.adapter import CandidateRef as _CoreRef  # type: ignore
    except Exception:  # noqa: BLE001
        return ref
    return _CoreRef(
        id=ref.id,
        source=ref.source,
        version=ref.version,
        digest=ref.hash,
        protocol=int(ref.proto or API_VERSION),
        path=ref.path,
        slot=ref.slot,
    )


def _make_launch_ref(ref: Ref, staged_dir: Path, entrypoint: str | None = None) -> Any:
    """Return a core LaunchRef when available, else a local LaunchRef-ish."""
    try:
        from observer.core.adapter import CandidateRef as _CoreRef  # type: ignore
        from observer.core.adapter import LaunchRef as _CoreLaunch  # type: ignore
    except Exception:  # noqa: BLE001
        return _LocalLaunchRef(candidate=ref, path=str(staged_dir), entrypoint=entrypoint, digest=ref.hash)
    candidate = _CoreRef(
        id=ref.id,
        source=ref.source,
        version=ref.version,
        digest=ref.hash,
        protocol=int(ref.proto or API_VERSION),
        path=str(staged_dir),
        slot=ref.slot,
    )
    return _CoreLaunch(candidate=candidate, path=str(staged_dir), entrypoint=entrypoint, digest=ref.hash)


class _LocalLaunchRef:
    """LaunchRef-shaped object used when the observer core is not importable."""

    def __init__(self, candidate: Ref, path: str, entrypoint: str | None = None, digest: str | None = None):
        self.candidate = candidate
        self.path = path
        self.entrypoint = entrypoint
        self.digest = digest

    @property
    def id(self) -> str:
        return self.candidate.id

    def as_dict(self) -> dict[str, Any]:
        data = self.candidate.as_dict()
        data.update({"launch_path": self.path, "entrypoint": self.entrypoint})
        return data


def _diag(message: str) -> None:
    sys.stderr.write(f"zapret-observer-pacman: {message}\n")


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _safe_rel_path(value: str) -> bool:
    """Relative, no traversal, no absolute, no backslashes."""
    if not value or value.startswith("/") or "\\" in value:
        return False
    for part in value.split("/"):
        if part in ("", ".", ".."):
            return False
    return True


def _valid_id(value: str) -> bool:
    return bool(value) and value not in (".", "..") and bool(_ID_RE.match(value))


def _valid_date(value: str) -> bool:
    if not _DATE_RE.match(value):
        return False
    try:
        parsed = _dt.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=_dt.timezone.utc
        )
    except ValueError:
        return False
    return parsed.strftime("%Y-%m-%dT%H:%M:%SZ") == value


class Paths:
    """All adapter paths. Root is a containment prefix for tests/staging."""

    def __init__(self, env: dict[str, str] | None = None):
        env = env if env is not None else dict(os.environ)
        root = env.get("ZAPRET_OBSERVER_PACMAN_ROOT", "/").rstrip("/") or "/"
        if not root.startswith("/") or ".." in Path(root).parts:
            raise AdapterError(EXIT_POLICY, f"unsafe root configured: {root!r}")
        self.root = root

        def _p(env_key: str, default_rel: str) -> Path:
            raw = env.get(env_key, "")
            if not raw:
                raw = (root if root != "/" else "") + default_rel
            p = Path(raw)
            if not p.is_absolute():
                raise AdapterError(EXIT_POLICY, f"relative path configured: {raw!r}")
            if ".." in p.parts:
                raise AdapterError(EXIT_POLICY, f"unsafe path configured: {raw!r}")
            return p

        self.etc = _p("ZAPRET_OBSERVER_ETC", "/etc/zapret-observer")
        self.state = _p("ZAPRET_OBSERVER_STATE", "/var/lib/zapret-observer")
        self.zapret_state = _p("ZAPRET_OBSERVER_ZAPRET_STATE", "/var/lib/zapret")
        self.run = _p("ZAPRET_OBSERVER_RUN", "/run/zapret-observer")
        self.pkg = _p("ZAPRET_OBSERVER_PACKAGE", "/usr/share/zapret-observer")
        self.lock_timeout = float(env.get("ZAPRET_OBSERVER_LOCK_TIMEOUT", "15") or 15)

        self.active = self.state / "active"
        self.locks = self.state / "locks"
        self.staging = self.state / "staging"
        self.claims = self.state / "claims"
        self.candidate_dir = self.pkg / "candidate"


class Lock:
    """Exclusive flock on an adapter-owned lock file; timeout -> EXIT_BUSY."""

    def __init__(self, path: Path, timeout: float):
        self.path = path
        self.timeout = timeout
        self.fh: Any = None

    def __enter__(self) -> "Lock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = open(self.path, "a+")
        import time as _time

        deadline = _time.monotonic() + max(self.timeout, 0.0)
        while True:
            try:
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except BlockingIOError:
                if _time.monotonic() >= deadline:
                    self.fh.close()
                    self.fh = None
                    raise AdapterError(EXIT_BUSY, f"lock {self.path.name} busy")
                _time.sleep(0.05)

    def __exit__(self, *exc: Any) -> None:
        if self.fh is not None:
            try:
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
            finally:
                self.fh.close()
                self.fh = None


def _atomic_write_bytes(dest: Path, data: bytes, mode: int = 0o644) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp.", dir=str(dest.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, dest)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _write_kv(dest: Path, pairs: dict[str, str]) -> None:
    body = "".join(f"{k}={v}\n" for k, v in pairs.items()).encode("utf-8")
    _atomic_write_bytes(dest, body)


def _read_kv(path: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    if not path.is_file():
        return result
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if "=" in raw and not raw.lstrip().startswith("#"):
            key, value = raw.split("=", 1)
            result[key] = value
    return result


class _CliAdapter:
    def __init__(self, paths: Paths):
        self.p = paths

    # ---- candidate payload verification ---------------------------------
    def _candidate_dir(self, candidate_id: str) -> Path:
        if not _valid_id(candidate_id):
            raise AdapterError(EXIT_BAD_REQUEST, f"unsafe candidate id: {candidate_id!r}")
        return self.p.candidate_dir / candidate_id

    def _parse_manifest(self, path: Path) -> list[tuple[str, str, str, str]]:
        if not path.is_file() or path.is_symlink():
            raise AdapterError(EXIT_POLICY, f"manifest missing: {path}")
        rows: list[tuple[str, str, str, str]] = []
        for raw in path.read_text(encoding="utf-8", errors="strict").splitlines():
            line = raw.rstrip("\r")
            if not line or line.startswith("#") or line.startswith("format "):
                continue
            parts = line.split("\t")
            if len(parts) < 3:
                raise AdapterError(EXIT_POLICY, f"malformed manifest row: {line!r}")
            kind, rel, digest = parts[0], parts[1], parts[2]
            size = parts[3] if len(parts) > 3 else ""
            if kind not in ("file", "dir", "exec"):
                raise AdapterError(EXIT_POLICY, f"unknown manifest kind: {kind!r}")
            if not _safe_rel_path(rel):
                raise AdapterError(EXIT_POLICY, f"unsafe manifest path: {rel!r}")
            if not _SHA256_RE.match(digest):
                raise AdapterError(EXIT_POLICY, f"bad hash for {rel!r}")
            rows.append((kind, rel, digest, size))
        if not rows:
            raise AdapterError(EXIT_POLICY, "manifest has no entries")
        return rows

    def _link_ok(self, link: Path, base: Path) -> bool:
        """A payload symlink must resolve to a regular file inside *base*."""
        if not link.is_symlink():
            return False
        try:
            target = os.readlink(link)
        except OSError:
            return False
        if target.startswith("/") or ".." in target:
            return False
        try:
            resolved = link.resolve(strict=True)
            base_resolved = base.resolve()
        except OSError:
            return False
        if not resolved.is_file():
            return False
        try:
            resolved.relative_to(base_resolved)
        except ValueError:
            return False
        return True

    def _verify_tree(self, base: Path, manifest: Path) -> None:
        rows = self._parse_manifest(manifest)
        files_dir = base / "files"
        if not files_dir.is_dir() or files_dir.is_symlink():
            raise AdapterError(EXIT_POLICY, "payload files/ directory missing")
        for kind, rel, digest, size in rows:
            src = files_dir / rel
            if src.is_symlink():
                if not self._link_ok(src, files_dir):
                    raise AdapterError(EXIT_POLICY, f"invalid symlink: {rel!r}")
            elif src.is_file():
                try:
                    src.resolve().relative_to(files_dir.resolve())
                except (OSError, ValueError):
                    raise AdapterError(EXIT_POLICY, f"path escapes payload: {rel!r}")
            else:
                raise AdapterError(EXIT_POLICY, f"manifest entry missing in payload: {rel!r}")
            actual = _sha256_file(src)
            if actual.lower() != digest.lower():
                raise AdapterError(EXIT_POLICY, f"hash mismatch for {rel!r}")
            if size and not src.is_symlink():
                if src.stat().st_size != int(size):
                    raise AdapterError(EXIT_POLICY, f"size mismatch for {rel!r}")
        # No unexpected extra files.
        expected = {row[1] for row in rows}
        for found in files_dir.rglob("*"):
            rel = str(found.relative_to(files_dir))
            if found.is_symlink() or found.is_file():
                if rel not in expected:
                    raise AdapterError(EXIT_POLICY, f"unexpected payload file: {rel!r}")
            elif found.is_dir():
                continue

    def _verify_candidate(self, ref: Ref) -> Path:
        cdir = self._candidate_dir(ref.id)
        if not cdir.is_dir() or cdir.is_symlink():
            raise AdapterError(EXIT_POLICY, f"candidate dir missing: {cdir}")
        manifest = cdir / "manifest"
        if not manifest.is_file() or manifest.is_symlink():
            raise AdapterError(EXIT_POLICY, "candidate manifest missing")
        mhash = _sha256_file(manifest)
        if ref.manifest_hash and mhash.lower() != ref.manifest_hash.lower():
            raise AdapterError(EXIT_POLICY, "manifest hash mismatch")
        declared = cdir / "manifest.sha256"
        if declared.is_file():
            want = declared.read_text(encoding="utf-8").split()[0].strip()
            if want and want.lower() != mhash.lower():
                raise AdapterError(EXIT_POLICY, "manifest.sha256 mismatch")
        self._verify_tree(cdir, manifest)
        archive = cdir / "payload.tar.zst"
        if archive.is_file():
            if _sha256_file(archive).lower() != ref.hash.lower():
                raise AdapterError(EXIT_POLICY, "payload archive hash mismatch")
        return cdir

    # ---- state ----------------------------------------------------------
    def _active(self) -> dict[str, str]:
        return _read_kv(self.p.active)

    def _emit(self, payload: dict[str, Any], human: str) -> None:
        if os.environ.get("ZAPRET_OBSERVER_JSON") == "1":
            sys.stdout.write(json.dumps(payload, separators=(",", ":")) + "\n")
        else:
            sys.stdout.write(human + "\n")

    def _lock(self, name: str) -> Lock:
        return Lock(self.p.locks / f"{name}.lock", self.p.lock_timeout)

    # ---- contract operations -------------------------------------------
    def discover(self, **_kwargs: Any) -> int:
        base = self.p.candidate_dir
        found: list[dict[str, Any]] = []
        if base.is_dir():
            for child in sorted(base.iterdir()):
                if not child.is_dir() or child.is_symlink():
                    continue
                if not _valid_id(child.name) or not (child / "manifest").is_file():
                    continue
                found.append(
                    {
                        "id": child.name,
                        "manifest_hash": _sha256_file(child / "manifest"),
                        "candidate_dir": str(child),
                    }
                )
        self._emit(
            {"api": API_VERSION, "adapter": ADAPTER_NAME, "candidates": found, "count": len(found)},
            "\n".join(item["id"] for item in found),
        )
        return EXIT_OK

    def retain(self, ref: Ref) -> int:
        self._verify_candidate(ref)
        with self._lock("retain"):
            claim = self.p.claims / f"{ref.id}.claim"
            _write_kv(
                claim,
                {
                    "id": ref.id,
                    "hash": ref.hash,
                    "source": ref.source,
                    "version": ref.version,
                    "manifest_hash": ref.manifest_hash,
                    "proto": str(API_VERSION),
                    "claimed_at": _now(),
                },
            )
        self._emit(
            {"api": API_VERSION, "adapter": ADAPTER_NAME, "retained": True, "id": ref.id, "hash": ref.hash},
            f"retained {ref.id}",
        )
        return EXIT_OK

    def prepare(self, ref: Ref) -> int:
        cdir = self._verify_candidate(ref)
        with self._lock("prepare"):
            self.p.staging.mkdir(parents=True, exist_ok=True)
            target = self.p.staging / ref.id
            meta = self.p.staging / f"{ref.id}.meta"
            current_meta = _read_kv(meta)
            if (
                target.is_dir()
                and not target.is_symlink()
                and current_meta.get("payload_hash") == ref.hash
                and (target / "manifest").is_file()
                and (target / "meta.json").is_file()
            ):
                self._emit_launch_ref(ref, target)
                return EXIT_OK
            tmp = Path(tempfile.mkdtemp(prefix=".prep.", dir=str(self.p.staging)))
            try:
                shutil.copytree(cdir / "files", tmp / "files", symlinks=True)
                shutil.copy2(cdir / "manifest", tmp / "manifest")
                if (cdir / "manifest.sha256").is_file():
                    shutil.copy2(cdir / "manifest.sha256", tmp / "manifest.sha256")
                self._verify_tree(tmp, tmp / "manifest")
                self._materialize_slot(tmp, ref)
                old = self.p.staging / f"{ref.id}.old"
                if old.exists():
                    shutil.rmtree(old, ignore_errors=True)
                if target.exists():
                    os.replace(target, old)
                os.replace(tmp, target)
                shutil.rmtree(old, ignore_errors=True)
                _write_kv(
                    meta,
                    {
                        "id": ref.id,
                        "payload_hash": ref.hash,
                        "source": ref.source,
                        "version": ref.version,
                        "manifest_hash": ref.manifest_hash,
                        "proto": str(API_VERSION),
                        "prepared_at": _now(),
                        "state": "staged",
                    },
                )
            except BaseException:
                shutil.rmtree(tmp, ignore_errors=True)
                raise
        self._emit_launch_ref(ref, target)
        return EXIT_OK

    def _materialize_slot(self, staged: Path, ref: Ref) -> None:
        """Make the staged copy a launcher-visible Observer slot.

        The payload ships the real Observer CLI snapshot and an entrypoint
        (files/observer + files/observer-pkg/observer/...).  A copy is placed
        at the slot root so the candidate is a self-contained directory that
        keeps running after the package (or its candidate dir) is upgraded or
        removed: the launcher self-test runs <slot>/observer --version, and
        meta.json carries api/version/entrypoint.
        """
        files = staged / "files"
        entry = files / "observer"
        if not entry.is_file():
            raise AdapterError(EXIT_POLICY, "candidate payload has no observer CLI entrypoint")
        shutil.copy2(entry, staged / "observer")
        os.chmod(staged / "observer", 0o755)
        pkg = files / "observer-pkg"
        if pkg.is_dir():
            shutil.copytree(pkg, staged / "observer-pkg", symlinks=True)
        # Do NOT write an absolute entrypoint here: the launcher copies the slot
        # to its own observer_slots/ directory (observer self candidate) and
        # its self-test falls back to <slot>/observer when meta.json has none.
        meta = {
            "api": API_VERSION,
            "protocol": API_VERSION,
            "adapter": ADAPTER_NAME,
            "id": ref.id,
            "source": ref.source,
            "version": ref.version,
            "digest": ref.hash,
            "slot": ADAPTER_NAME,
        }
        _atomic_write_bytes(
            staged / "meta.json",
            json.dumps(meta, ensure_ascii=False, sort_keys=True).encode("utf-8") + b"\n",
        )

    def _emit_launch_ref(self, ref: Ref, target: Path) -> None:
        self._emit(
            {
                "api": API_VERSION,
                "adapter": ADAPTER_NAME,
                "launch_ref": {
                    "id": ref.id,
                    "source": ref.source,
                    "version": ref.version,
                    "hash": ref.hash,
                    "proto": API_VERSION,
                    "staged_dir": str(target),
                    "path": str(target),
                    "entrypoint": str(target / "observer"),
                },
            },
            "\n".join(
                [
                    f"id={ref.id}",
                    f"source={ref.source}",
                    f"version={ref.version}",
                    f"hash={ref.hash}",
                    f"proto={API_VERSION}",
                    f"staged_dir={target}",
                    f"entrypoint={target / 'observer'}",
                ]
            ),
        )

    def select(self, ref: Ref, expected_active: str) -> int:
        if expected_active is None:
            raise AdapterError(EXIT_BAD_REQUEST, "select requires expectedActive")
        with self._lock("select"):
            active = self._active()
            current_id = active.get("id", "")
            current_hash = active.get("hash", "")
            if expected_active != current_id:
                raise AdapterError(
                    EXIT_REJECTED,
                    f"active changed: expected {expected_active!r}, found {current_id!r}",
                )
            if current_id == ref.id and current_hash == ref.hash:
                self._emit(
                    {
                        "api": API_VERSION,
                        "adapter": ADAPTER_NAME,
                        "selected": True,
                        "id": ref.id,
                        "hash": ref.hash,
                        "action": "unchanged",
                    },
                    f"selected {ref.id} (unchanged)",
                )
                return EXIT_OK
            target = self.p.staging / ref.id
            meta = _read_kv(self.p.staging / f"{ref.id}.meta")
            if (
                not target.is_dir()
                or target.is_symlink()
                or meta.get("payload_hash") != ref.hash
            ):
                raise AdapterError(EXIT_POLICY, f"candidate {ref.id!r} is not staged")
            self._verify_tree(target, target / "manifest")
            _write_kv(
                self.p.active,
                {
                    "id": ref.id,
                    "hash": ref.hash,
                    "source": ref.source,
                    "version": ref.version,
                    "active_at": _now(),
                },
            )
        self._emit(
            {
                "api": API_VERSION,
                "adapter": ADAPTER_NAME,
                "selected": True,
                "id": ref.id,
                "hash": ref.hash,
                "action": "switched",
            },
            f"selected {ref.id} (switched)",
        )
        return EXIT_OK

    def restore(self, previous: str | None) -> int:
        with self._lock("restore"):
            if not previous:
                _write_kv(self.p.active, {"id": "", "hash": "", "source": "", "version": "", "active_at": _now()})
                self._emit(
                    {"api": API_VERSION, "adapter": ADAPTER_NAME, "selected": True, "id": None, "action": "restored-none"},
                    "selected (none)",
                )
                return EXIT_OK
            if not _valid_id(previous):
                raise AdapterError(EXIT_BAD_REQUEST, f"unsafe previous id: {previous!r}")
            target = self.p.staging / previous
            meta_path = self.p.staging / f"{previous}.meta"
            if not target.is_dir() or target.is_symlink() or not meta_path.is_file():
                raise AdapterError(EXIT_RECOVERY, f"cannot restore {previous!r}: not staged")
            meta = _read_kv(meta_path)
            phash = meta.get("payload_hash", "")
            if not _SHA256_RE.match(phash):
                raise AdapterError(EXIT_RECOVERY, f"cannot restore {previous!r}: bad metadata")
            try:
                self._verify_tree(target, target / "manifest")
            except AdapterError as exc:
                raise AdapterError(EXIT_RECOVERY, f"cannot restore {previous!r}: {exc.message}") from exc
            _write_kv(
                self.p.active,
                {
                    "id": previous,
                    "hash": phash,
                    "source": meta.get("source", ""),
                    "version": meta.get("version", ""),
                    "active_at": _now(),
                },
            )
        self._emit(
            {
                "api": API_VERSION,
                "adapter": ADAPTER_NAME,
                "selected": True,
                "id": previous,
                "hash": phash,
                "action": "restored",
            },
            f"selected {previous} (restored)",
        )
        return EXIT_OK

    def release(self, ref: Ref) -> int:
        with self._lock("release"):
            active = self._active()
            if active.get("id") == ref.id and active.get("hash") == ref.hash:
                raise AdapterError(EXIT_POLICY, f"refusing to release active candidate {ref.id!r}")
            for path in (
                self.p.claims / f"{ref.id}.claim",
                self.p.staging / f"{ref.id}.meta",
            ):
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
            target = self.p.staging / ref.id
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target, ignore_errors=True)
            elif target.exists() or target.is_symlink():
                try:
                    target.unlink()
                except OSError:
                    pass
        self._emit(
            {"api": API_VERSION, "adapter": ADAPTER_NAME, "released": True, "id": ref.id},
            f"released {ref.id}",
        )
        return EXIT_OK


# ---- argument parsing ---------------------------------------------------
# ---------------------------------------------------------------------------
# Observer core DeliveryAdapter protocol (observer/core/adapter.py):
#   discover() -> CandidateRef | None
#   retain(ref)
#   prepare(ref) -> LaunchRef
#   select(ref, expectedActive) -> LaunchRef
#   restore(previous)
#   release(ref)
# Errors are raised as the core exception classes when the core is importable
# (PolicyDenied=4, OpBusy=3, CandidateRejected=6, RecoveryFailed=7, ...),
# otherwise as AdapterError carrying the same exit_code.
# ---------------------------------------------------------------------------
class PacmanAdapter:
    """Pacman delivery adapter usable in-process by the observer core."""

    name = ADAPTER_NAME
    protocol = API_VERSION

    def __init__(self, paths: Paths | None = None, env: dict[str, str] | None = None):
        if paths is None:
            try:
                paths = Paths(env)
            except AdapterError as exc:
                _raise(exc.exit_code, exc.message, reason=exc.reason)
        self.paths = paths
        self._cli = _CliAdapter(paths)

    # ---- helpers -------------------------------------------------------
    def _ref(self, ref: Any) -> Ref:
        try:
            parsed = Ref.from_object(ref)
        except AdapterError as exc:
            _raise(exc.exit_code, exc.message, reason=exc.reason)
            raise  # unreachable
        try:
            parsed.validate()
        except AdapterError as exc:
            _raise(exc.exit_code, exc.message, reason=exc.reason)
        return parsed

    def _call(self, fn: Any, *args: Any) -> Any:
        # The CLI helpers emit to stdout; in-process callers must stay quiet.
        import contextlib
        import io

        try:
            with contextlib.redirect_stdout(io.StringIO()):
                return fn(*args)
        except AdapterError as exc:
            _raise(exc.exit_code, exc.message, reason=exc.reason)
            raise  # unreachable

    # ---- contract ------------------------------------------------------
    def discover(self) -> Any:
        base = self.paths.candidate_dir
        ids: list[str] = []
        if base.is_dir():
            for child in sorted(base.iterdir()):
                if child.is_dir() and not child.is_symlink() and _valid_id(child.name) and (child / "manifest").is_file():
                    ids.append(child.name)
        if not ids:
            return None
        # Deterministic: newest version/id first is the launcher choice; we
        # expose the first candidate dir (sorted) as the single CandidateRef.
        cid = ids[-1]
        cdir = base / cid
        manifest_hash = _sha256_file(cdir / "manifest")
        # Payload digest: archive hash if present, else manifest hash.
        archive = cdir / "payload.tar.zst"
        digest = _sha256_file(archive) if archive.is_file() else manifest_hash
        ref = Ref(
            id=cid,
            source=ADAPTER_NAME,
            version=self._read_version(cdir) or cid,
            hash=digest,
            proto=str(API_VERSION),
            manifest_hash=manifest_hash,
            path=str(cdir),
            slot=ADAPTER_NAME,
        )
        return _make_candidate_ref(ref)

    def _read_version(self, cdir: Path) -> str:
        meta = cdir / "files" / "candidate-metadata"
        if meta.is_file():
            for line in meta.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("version="):
                    return line.split("=", 1)[1].strip()
        return ""

    def retain(self, ref: Any) -> None:
        parsed = self._ref(ref)
        self._call(self._cli.retain, parsed)

    def prepare(self, ref: Any) -> Any:
        parsed = self._ref(ref)
        self._call(self._cli.prepare, parsed)
        target = self.paths.staging / parsed.id
        return _make_launch_ref(parsed, target, entrypoint=str(target / "observer"))

    def select(self, ref: Any, expected_active: str | None = None) -> Any:
        parsed = self._ref(ref)
        self._call(self._cli.select, parsed, expected_active or "")
        target = self.paths.staging / parsed.id
        return _make_launch_ref(parsed, target, entrypoint=str(target / "observer"))

    def restore(self, previous: Any) -> None:
        if previous is None:
            prev_id = None
        elif isinstance(previous, str):
            prev_id = previous
        elif isinstance(previous, Ref):
            prev_id = previous.id
        elif isinstance(previous, dict):
            prev_id = previous.get("id")
        else:
            cand = getattr(previous, "candidate", None)
            prev_id = getattr(cand, "id", None) if cand is not None else getattr(previous, "id", None)
        self._call(self._cli.restore, prev_id)

    def release(self, ref: Any) -> None:
        parsed = self._ref(ref)
        self._call(self._cli.release, parsed)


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
    if positional:
        return Ref.from_arg(positional[0])
    raise AdapterError(EXIT_BAD_REQUEST, "missing ref (--ref-file, --ref-text or path)")


USAGE = """usage: adapter.py [--json] <command> [options]

commands:
  discover
  retain  --ref-file FILE | --ref-text TEXT
  prepare --ref-file FILE | --ref-text TEXT
  select  --ref-file FILE | --ref-text TEXT --expected-active ID
  restore [--previous ID]
  release --ref-file FILE | --ref-text TEXT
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
        adapter = _CliAdapter(Paths())
        if command == "discover":
            return adapter.discover()
        if command == "retain":
            return adapter.retain(_ref_from(flags, positional))
        if command == "prepare":
            return adapter.prepare(_ref_from(flags, positional))
        if command == "select":
            ref = _ref_from(flags, positional)
            expected = flags.get("expected-active", flags.get("expectedActive"))
            if expected is None:
                raise AdapterError(EXIT_BAD_REQUEST, "select requires --expected-active")
            return adapter.select(ref, expected)
        if command == "restore":
            previous = flags.get("previous", positional[0] if positional else None)
            return adapter.restore(previous)
        if command == "release":
            return adapter.release(_ref_from(flags, positional))
        raise AdapterError(EXIT_BAD_REQUEST, f"unknown command: {command}")
    except AdapterError as exc:
        _diag(exc.message)
        return int(exc.exit_code)
    except Exception as exc:  # core-mapped exceptions carry exit_code
        code = getattr(exc, "exit_code", None)
        if code is None:
            if isinstance(exc, OSError):
                _diag(f"os error: {exc}")
                return EXIT_RECOVERY
            raise
        _diag(_error_message(exc))
        return int(code)


if __name__ == "__main__":
    sys.exit(main())